"""重算并核验只读运行绑定记录；仅持有文件读取能力，不引入宿主任务或网络执行器。"""

from __future__ import annotations

import hmac
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Final

from agent_contracts.knowledge.primitives import canonical_json_bytes_v1, decode_json_object_v1
from host_filesystem.file_identity import is_host_absolute_path_v1, read_exact_regular_file_v1
from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1
from knowledge_base.adapters.execution.deployment_paths import PRODUCTION_DEPLOYMENT_PATHS_V1, DeploymentPathsV1
from knowledge_base.domain.execution.local_launcher import (
    RUNTIME_BINDING_VERIFICATION_RECORD_FIELDS_V1,
    LocalLauncherFailure,
    VerifiedRuntimeBindingRecordV1,
)
from knowledge_base.domain.foundation.version import KnowledgeContractBaselineV1
from knowledge_base.domain.governance.binding_identity import BindingEvidenceMismatch

_BINDING_RECORD_ROOT: Final[Path] = Path("/var/lib/lyraflock-kb/binding-validation-records")
_BINDING_RECORD_MODE: Final[int] = 0o440
_MAX_BINDING_RECORD_BYTES: Final[int] = 1_048_576
_SAFE_BINDING_ID: Final[re.Pattern[str]] = re.compile(r"[a-z0-9][a-z0-9-]{0,127}")
_SHA256_TEXT: Final[re.Pattern[str]] = re.compile(r"sha256:[0-9a-f]{64}")
_ROOT_UID: Final[int] = 0
_ROOT_GID: Final[int] = 0


@dataclass(frozen=True, slots=True)
class RegisteredBindingProofV1:
    """注册探针从当前候选输入和真实环境独立重算的验证记录接受依据。"""

    procedure_id: str
    resolved_input_digest: str
    verifier_identity_digest: str
    evidence: Mapping[str, object]
    validation_record_ttl_seconds: int | None

    def __post_init__(self) -> None:
        """拒绝探针把无身份结果或无界 TTL 交给验证记录核验器。"""

        if not isinstance(self.procedure_id, str) or not self.procedure_id:
            raise ValueError("procedure_id 无效")
        _require_sha256(self.resolved_input_digest)
        _require_sha256(self.verifier_identity_digest)
        if not isinstance(self.evidence, Mapping) or not self.evidence:
            raise ValueError("evidence 无效")
        ttl = self.validation_record_ttl_seconds
        if ttl is not None and (type(ttl) is not int or not 0 < ttl <= 86_400):
            raise ValueError("validation_record_ttl_seconds 无效")


class RootRuntimeBindingRecordVerifierV1:
    """只接受与注册探针当前重算结果逐字段一致的 root 只读结果。"""

    def __init__(
        self,
        proof_factories: Mapping[
            str,
            Callable[[KnowledgeContractBaselineV1, datetime], RegisteredBindingProofV1],
        ],
        *,
        binding_record_root: Path = _BINDING_RECORD_ROOT,
        deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
        clock: Callable[[], datetime] | None = None,
        record_reader: Callable[[Path], bytes] | None = None,
    ) -> None:
        """绑定固定探针集合、固定验证记录根与当前检查完成时钟。

        参数:
            proof_factories（Mapping[str, Callable[[KnowledgeContractBaselineV1, datetime], RegisteredBindingProofV1]]）
                表示按 binding 类型登记的证明工厂。
            binding_record_root（Path）表示 root 拥有的固定验证记录目录。
            deployment_paths（DeploymentPathsV1）表示启动前批准的宿主根与实际 probe 共用的路径绑定。
            clock（Callable[[], datetime] | None）表示仅供测试替换的完成时钟。
            record_reader（Callable[[Path], bytes] | None）表示组合根固定注入的 backend 精确只读 ACL 文件端；
                只替换已固定记录路径的稳定字节读取，所有记录、证据与 TTL 验证仍在本类执行。
        """

        if not isinstance(binding_record_root, Path) or not is_host_absolute_path_v1(binding_record_root):
            raise ValueError("binding_record_root 必须是绝对 Path")
        self._proof_factories = dict(proof_factories)
        self._deployment_paths = deployment_paths
        self._binding_record_root = deployment_paths.host_path(binding_record_root)
        self._clock = clock or (lambda: datetime.now(UTC))
        self._record_reader = record_reader

    def verify(
        self,
        binding_id: str,
        *,
        baseline: KnowledgeContractBaselineV1,
        observed_at: datetime,
    ) -> VerifiedRuntimeBindingRecordV1:
        """重跑注册探针，再复核版本、输入、证据、有效期和记录摘要。

        参数:
            binding_id（str）表示待核验记录的精确标识。
            baseline（KnowledgeContractBaselineV1）表示当前唯一知识合同基线。
            observed_at（datetime）表示调用方观察绑定的 UTC 时刻。

        返回:
            VerifiedRuntimeBindingRecordV1: 探针和落盘记录一致后的验证结果。
        """

        if _SAFE_BINDING_ID.fullmatch(binding_id) is None:
            raise LocalLauncherFailure("launcher_binding_unavailable")
        proof_factory = self._proof_factories.get(binding_id)
        if proof_factory is None:
            raise LocalLauncherFailure("launcher_binding_unavailable")
        self._deployment_paths.require_unchanged()
        proof = proof_factory(baseline, observed_at)
        record_path = self._binding_record_root / f"{binding_id}.json"
        try:
            if self._record_reader is not None:
                raw = self._record_reader(record_path)
            elif self._deployment_paths.approved_root is None:
                raw = read_exact_regular_file_v1(
                    record_path,
                    owner_uid=_ROOT_UID,
                    owner_gid=_ROOT_GID,
                    mode=_BINDING_RECORD_MODE,
                    maximum_bytes=_MAX_BINDING_RECORD_BYTES,
                )
            else:
                raw = read_trusted_root_regular_v1(
                    record_path,
                    mode=_BINDING_RECORD_MODE,
                    maximum_bytes=_MAX_BINDING_RECORD_BYTES,
                    approved_root=self._deployment_paths.approved_root,
                )
            self._deployment_paths.require_unchanged()
            document = decode_json_object_v1(raw, field_name="binding validation record")
            if (set(document) != RUNTIME_BINDING_VERIFICATION_RECORD_FIELDS_V1
                    or type(document.get("schema_version")) is not int or document.get("schema_version") != 1):
                raise ValueError("binding validation record fields")
            if document.get("binding_id") != binding_id or document.get("procedure_id") != proof.procedure_id:
                raise ValueError("binding validation record identity")
            if document.get("outcome") != "passed":
                raise ValueError("binding validation record outcome")
            for field_name, expected in (
                ("candidate_lock_digest", baseline.candidate_lock_digest),
                ("version_manifest_digest", baseline.version_manifest_digest),
                ("resolved_input_digest", proof.resolved_input_digest),
                ("verifier_identity_digest", proof.verifier_identity_digest),
            ):
                actual = _required_sha256(document, field_name)
                if not hmac.compare_digest(actual, expected):
                    raise ValueError("binding validation record digest")
            evidence = document.get("evidence")
            if not isinstance(evidence, Mapping):
                raise ValueError("binding validation record evidence")
            checked_at = _parse_checked_at(document.get("checked_at"))
            completion_observed_at = self._clock()
            if (
                not isinstance(completion_observed_at, datetime)
                or completion_observed_at.tzinfo is None
                or completion_observed_at.utcoffset() != UTC.utcoffset(completion_observed_at)
                or completion_observed_at < observed_at
            ):
                raise ValueError("binding validation record completion clock")
            age = (completion_observed_at - checked_at).total_seconds()
            if age < 0 or (
                proof.validation_record_ttl_seconds is not None and age >= proof.validation_record_ttl_seconds
            ):
                raise ValueError("binding validation record ttl")
            record_digest = _required_sha256(document, "record_digest")
            body = dict(document)
            del body["record_digest"]
            expected_record_digest = "sha256:" + sha256(canonical_json_bytes_v1(body)).hexdigest()
            if not hmac.compare_digest(record_digest, expected_record_digest):
                raise ValueError("binding validation record digest")
            if not hmac.compare_digest(raw, canonical_json_bytes_v1(document)):
                raise ValueError("binding validation record noncanonical")
            if not hmac.compare_digest(canonical_json_bytes_v1(evidence), canonical_json_bytes_v1(proof.evidence)):
                raise BindingEvidenceMismatch("binding_evidence_mismatch")
            return VerifiedRuntimeBindingRecordV1(
                binding_id=binding_id,
                record_digest=record_digest,
                evidence=evidence,
            )
        except BindingEvidenceMismatch as error:
            raise LocalLauncherFailure("launcher_binding_unavailable") from error
        except (OSError, ValueError, TypeError):
            raise LocalLauncherFailure("launcher_binding_unavailable") from None


def _required_sha256(document: Mapping[str, object], field_name: str) -> str:
    """读取严格 SHA-256 字段。"""

    value = document.get(field_name)
    return _require_sha256(value)


def _require_sha256(value: object) -> str:
    """返回固定小写 SHA-256 文本。"""

    if not isinstance(value, str) or _SHA256_TEXT.fullmatch(value) is None:
        raise ValueError("invalid sha256")
    return value


def _parse_checked_at(value: object) -> datetime:
    """解析带六位小数的 UTC 绑定验证时间。"""

    if not isinstance(value, str) or not value.endswith("Z"):
        raise ValueError("checked_at")
    parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
    return parsed


__all__ = ["RegisteredBindingProofV1", "RootRuntimeBindingRecordVerifierV1"]
