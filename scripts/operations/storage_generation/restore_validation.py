"""恢复候选的当前格式校验与绑定证据，供物理恢复、接纳和发布共同使用。"""

from dataclasses import fields
from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from agent_contracts.deployment.storage.backup import is_backup_reference
from agent_contracts.foundation.strict_json import loads_strict_json
from app.infrastructure.conversation_store.validation import validate_durable_records
from app.infrastructure.postgres import PostgresTransaction
from app.infrastructure.storage.recovery.postgres_governance import RecoveryGovernanceReceipt
from business_workbench.storage_validation import WorkbenchRestoreSanitizationReport, validate_workbench_records
from scripts.operations.storage_generation.models import GenerationBinding, SafeReference, Sha256Hex, StrictFrozenModel


class RestoreValidationEvidence(StrictFrozenModel):
    """本次恢复实际产生的候选、来源、结构及治理与业务校验证据。"""

    format: Literal["lyraflockPostgresRestoreValidation/v3"] = "lyraflockPostgresRestoreValidation/v3"
    binding: GenerationBinding
    backup_ref: SafeReference
    source_instance_ref: SafeReference
    manifest_sha256: Sha256Hex
    governance: RecoveryGovernanceReceipt
    workbench: dict[str, Annotated[int, Field(ge=0)]]
    uploads_validated: Annotated[int, Field(ge=0)]

    @model_validator(mode="after")
    def validate_bindings(self) -> Self:
        """证据字段须完整并来自同一恢复；两种安装都需要完整的工作台与上传记录校验。"""
        if (self.binding.source != "restored" or not is_backup_reference(self.backup_ref)
                or self.binding.source_digest != "sha256:" + self.manifest_sha256
                or self.source_instance_ref == self.binding.instance_ref):
            raise ValueError("postgres_restore_evidence_source_invalid")
        for value in (self.governance.deletion_revision,
                      self.governance.revocation_revision, self.governance.replayed_deletions,
                      self.governance.replayed_revocations):
            if type(value) is not int or value < 0:
                raise ValueError("postgres_restore_evidence_count_invalid")
        for digest in (self.governance.deletion_digest, self.governance.revocation_digest):
            if (not isinstance(digest, str) or not digest.startswith("sha256:")
                    or len(digest) != 71 or any(c not in "0123456789abcdef" for c in digest[7:])):
                raise ValueError("postgres_restore_evidence_governance_invalid")
        if set(self.workbench) != {field.name for field in fields(WorkbenchRestoreSanitizationReport)}:
            raise ValueError("postgres_restore_evidence_workbench_missing")
        return self


async def validate_current_records(
    connection: PostgresTransaction, deployment_kind: Literal["production", "workbench"],
) -> None:
    """只读当前持久格式；删除重放或凭据处置不能先行抹去不受支持的输入。"""
    if deployment_kind not in {"production", "workbench"}:
        raise ValueError("postgres_restore_deployment_kind_invalid")
    await connection.execute("SET LOCAL search_path=app_core,app_ops,pg_catalog")
    await validate_durable_records(connection)
    await validate_workbench_records(connection)


async def require_restore_evidence(connection: PostgresTransaction, binding: GenerationBinding) -> None:
    """接纳和发布均须读取本候选的完整恢复回执，拒绝同一备份的其他候选回执。"""
    row = await connection.fetch_one(
        "SELECT backup_manifest_sha256,governance_high_watermark,started_at_us,verified_at_us,evidence_manifest "
        "FROM app_ops.recovery_runs WHERE recovery_ref=%s", (binding.instance_ref,),
    )
    if row is None or not isinstance(row["evidence_manifest"], bytes):
        raise ValueError("postgres_generation_source_receipt_missing")
    raw = row["evidence_manifest"]
    document = loads_strict_json(raw.decode("utf-8"))
    receipt = RestoreValidationEvidence.model_validate_json(raw)
    if (receipt.model_dump(mode="json") != document or receipt.binding != binding
            or row["backup_manifest_sha256"] != receipt.manifest_sha256
            or row["governance_high_watermark"] != receipt.governance.deletion_revision
            or type(row["started_at_us"]) is not int or type(row["verified_at_us"]) is not int
            or not 0 <= row["started_at_us"] <= row["verified_at_us"]):
        raise ValueError("postgres_generation_source_receipt_mismatch")
