"""采集各域 PostgreSQL 结构与实例绑定的代次证据。"""

from collections.abc import Sequence
from typing import Literal

from agent_contracts.deployment.postgres_roles import application_domains
from app.infrastructure.postgres import PostgresDatabase
from app.infrastructure.postgres.catalog import SCHEMA_REGISTRATIONS, catalog_fingerprint
from app.infrastructure.postgres.migration import PostgresSchemaBundle
from scripts.operations.application_schema import application_schema_bundles as application_schema_bundles
from scripts.operations.storage_generation.models import GenerationBinding, SchemaEvidence


async def collect_generation_binding(
    database: PostgresDatabase, *, deployment_kind: Literal["production", "workbench"],
    bundles: Sequence[PostgresSchemaBundle], source: Literal["empty", "restored"],
    source_digest: str | None, state: Literal["unpublished", "ready"],
) -> GenerationBinding:
    """从候选身份、完整域登记和实际目录生成恢复与发布共用的结构证据。"""
    expected = {item.domain: (item.version, item.fingerprint) for item in bundles}
    evidence: dict[str, SchemaEvidence] = {}
    profile = database.profile
    async with database.transaction(read_only=True) as connection:
        identity = await connection.fetch_one("SELECT * FROM app_ops.database_identity WHERE singleton=1")
        if identity is None or tuple(identity[key] for key in (
            "instance_id", "database_id", "storage_generation", "deployment_kind", "state",
        )) != (profile.instance_id, profile.database_id, profile.storage_generation, deployment_kind, state):
            raise ValueError("postgres_generation_database_state_mismatch")
        namespaces = await connection.fetch_all(
            "SELECT nspname FROM pg_catalog.pg_namespace WHERE nspname=ANY(%s)",
            (list(application_domains("workbench")),),
        )
        if {row["nspname"] for row in namespaces} != set(application_domains(deployment_kind)):
            raise ValueError("postgres_generation_schema_set_mismatch")
        rows = await connection.fetch_all(SCHEMA_REGISTRATIONS + " ORDER BY domain")
        if len(rows) != len(expected) or {row["domain"] for row in rows} != set(expected):
            raise ValueError("postgres_generation_schema_set_mismatch")
        for row in rows:
            domain = row["domain"]
            if (row["schema_version"], row["schema_fingerprint"], row["storage_generation"]) != (
                *expected[domain], profile.storage_generation,
            ):
                raise ValueError(f"postgres_generation_schema_identity_mismatch:{domain}")
            await connection.execute(f"SET LOCAL search_path={domain},app_ops,pg_catalog")
            if await catalog_fingerprint(connection, domain) != row["catalog_fingerprint"]:
                raise ValueError(f"postgres_generation_catalog_mismatch:{domain}")
            evidence[domain] = SchemaEvidence(
                schema_version=row["schema_version"], schema_fingerprint=row["schema_fingerprint"],
                catalog_fingerprint=row["catalog_fingerprint"],
            )
    return GenerationBinding(
        generation_ref=profile.storage_generation, instance_ref=profile.instance_id, database_id=profile.database_id,
        deployment_kind=deployment_kind, source=source, source_digest=source_digest, schemas=evidence,
    )
