"""应用数据库的实例身份、Schema 版本和主机容量采样真源。"""

from collections.abc import Sequence
from hashlib import sha256


def ddl_fingerprint(statements: Sequence[str]) -> str:
    """按顺序换行连接 SQL 原文并计算 UTF-8 字节摘要；版本、现场目录和外部说明各自登记。"""
    return sha256("\n".join(statements).encode("utf-8")).hexdigest()


OPS_SCHEMA_VERSION = 3
OPS_DDL: tuple[str, ...] = (
    """CREATE TABLE app_ops.database_identity (
        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
        instance_id TEXT NOT NULL, database_id TEXT NOT NULL UNIQUE,
        storage_generation TEXT NOT NULL, deployment_kind TEXT NOT NULL
            CHECK (deployment_kind IN ('production','workbench')),
        state TEXT NOT NULL CHECK (state IN ('unpublished','ready','maintenance')),
        created_at_us BIGINT NOT NULL,
        preparation_digest TEXT CHECK (preparation_digest ~ '^sha256:[0-9a-f]{64}$'))""",
    """CREATE TABLE app_ops.schema_versions (
        domain TEXT PRIMARY KEY CHECK (domain IN ('app_core','wb_identity','wb_upload','wb_ocr','app_ops')),
        schema_version INTEGER NOT NULL CHECK (schema_version > 0), schema_fingerprint TEXT NOT NULL,
        storage_generation TEXT NOT NULL, installed_at_us BIGINT NOT NULL)""",
    """CREATE TABLE app_ops.schema_catalog (
        domain TEXT PRIMARY KEY REFERENCES app_ops.schema_versions(domain),
        catalog_fingerprint TEXT NOT NULL)""",
    """CREATE TABLE app_ops.capacity_sample (
        singleton INTEGER PRIMARY KEY CHECK (singleton = 1), instance_id TEXT NOT NULL,
        disk_total_bytes BIGINT NOT NULL CHECK (disk_total_bytes > 0),
        disk_free_bytes BIGINT NOT NULL CHECK (disk_free_bytes >= 0 AND disk_free_bytes <= disk_total_bytes),
        observed_at_us BIGINT NOT NULL)""",
    """CREATE TABLE app_ops.recovery_runs (
        recovery_ref TEXT PRIMARY KEY, backup_manifest_sha256 TEXT NOT NULL,
        governance_high_watermark BIGINT NOT NULL, started_at_us BIGINT NOT NULL,
        verified_at_us BIGINT, evidence_manifest BYTEA)""",
    """CREATE TABLE app_ops.publication_runs (
        publication_ref TEXT PRIMARY KEY, binding_digest TEXT NOT NULL,
        committed_at_us BIGINT NOT NULL, governance_receipt BYTEA NOT NULL)""",
    """CREATE TABLE app_ops.governance_receipts (
        kind TEXT PRIMARY KEY CHECK(kind IN ('conversation_deletion','knowledge_revocation')),
        revision BIGINT NOT NULL CHECK(revision>=0), record_digest TEXT NOT NULL,
        observed_at_us BIGINT NOT NULL)""",
    """CREATE TABLE app_ops.physical_erasure_runs (
        domain TEXT NOT NULL CHECK(domain IN ('app_core','wb_upload','wb_ocr')),
        operation_ref TEXT NOT NULL, cleanup_revision BIGINT NOT NULL CHECK(cleanup_revision>=1),
        database_identity_digest TEXT NOT NULL, relation_inventory BYTEA NOT NULL,
        wal_fence TEXT, completed_at_us BIGINT, evidence_manifest BYTEA,
        PRIMARY KEY(domain,operation_ref,database_identity_digest))""",
)
OPS_SCHEMA_FINGERPRINT = ddl_fingerprint(OPS_DDL)
