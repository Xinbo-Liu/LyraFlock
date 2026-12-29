"""绑定探测的宿主协议、实测结果与可撤回的发布身份。"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Final, Protocol

if TYPE_CHECKING:
    from knowledge_base.domain.foundation.version import KnowledgeContractBaselineV1
    from knowledge_base.evaluation.execution_input import CalibrationSelectionV1

BINDING_DIGEST: Final = re.compile(r"sha256:[0-9a-f]{64}")


class BindingProbeFailure(RuntimeError):
    """固定 probe 无法形成可确认并写入正式结果的证明；入口只返回稳定失败退出码。"""


@dataclass(frozen=True, slots=True)
class BindingProcedureObservationV1:
    """保存一项 procedure 实际执行所得证据及其运行镜像身份。"""

    evidence: Mapping[str, object]
    runtime_image_manifest_digest: str
    policy_canonical_bytes: bytes | None = None

    def __post_init__(self) -> None:
        """阻止 procedure 以空证据或非摘要镜像身份返回成功。"""

        if not isinstance(self.evidence, Mapping) or not self.evidence:
            raise ValueError("binding procedure evidence 无效")
        if BINDING_DIGEST.fullmatch(self.runtime_image_manifest_digest) is None:
            raise ValueError("runtime image manifest digest 无效")
        if self.policy_canonical_bytes is not None:
            from knowledge_base.evaluation.policy import require_frozen_evaluation_policy_v1

            policy = require_frozen_evaluation_policy_v1(self.policy_canonical_bytes)
            if self.evidence.get("evaluation_policy_digest") != policy["evaluation_policy_digest"]:
                raise ValueError("calibration policy evidence mismatch")


@dataclass(frozen=True, slots=True)
class BindingValidationRecordPublicationV1:
    """标识本次正式绑定验证记录，供失败路径只删除同一 inode。"""

    binding_id: str
    device: int
    inode: int
    size: int
    mtime_ns: int
    ctime_ns: int
    payload_sha256: str

    def __post_init__(self) -> None:
        """拒绝无法唯一核对正式文件或内容的发布身份。"""

        if (
            not self.binding_id
            or type(self.device) is not int
            or self.device < 0
            or type(self.inode) is not int
            or self.inode <= 0
            or type(self.size) is not int
            or self.size <= 0
            or type(self.mtime_ns) is not int
            or self.mtime_ns < 0
            or type(self.ctime_ns) is not int
            or self.ctime_ns < 0
            or BINDING_DIGEST.fullmatch(self.payload_sha256) is None
        ):
            raise ValueError("binding validation record 发布身份无效")


class BindingProbeHostV1(Protocol):
    """向候选核验流程提供固定且最小的 Linux 宿主读取能力。"""

    def resolve_baseline(self) -> KnowledgeContractBaselineV1:
        """从 candidate-lock.json、SHA256SUMS.txt 及运行提取结果重算唯一基线。"""

    def read_candidate_lock(self) -> bytes:
        """稳定读取固定 candidate-lock 原始字节。"""

    def read_provider_entrypoint_digest(self) -> str:
        """稳定读取 root-owned provider 及全部祖先后返回文件摘要。"""

    def read_artifact_validation_record(self, binding_id: str) -> bytes:
        """只读取安装阶段发布的镜像或 launcher 记录，保持原始核验时间。"""

    def probe_launcher(
        self,
        *,
        launcher_contract: Mapping[str, object],
        image_build_inputs: Mapping[str, object],
        image_frozen_input_digest: str,
        source_commit: str,
        expected_launcher_digest: str,
        candidate_lock_digest: str,
        version_manifest_digest: str,
        installed_project_image: Mapping[str, object] | None = None,
        runtime_check: bool = False,
    ) -> BindingProcedureObservationV1:
        """复核实际权限；只有安装核验执行语法和负向进程检查。"""

    def probe_project_image(
        self,
        *,
        build_inputs: Mapping[str, object],
        frozen_input_digest: str,
        source_commit: str,
        candidate_lock_digest: str,
        version_manifest_digest: str,
    ) -> BindingProcedureObservationV1:
        """重验固定构建验证记录、源码成员列表、工具与 OCI layout。"""

    def probe_docling_image(
        self,
        *,
        build_inputs: Mapping[str, object],
        frozen_input_digest: str,
        parser_policy: Mapping[str, object],
        locked_component: Mapping[str, object],
        locked_models: tuple[Mapping[str, object], ...],
        source_commit: str,
        candidate_lock_digest: str,
        version_manifest_digest: str,
    ) -> BindingProcedureObservationV1:
        """重验 Docling 离线构建记录、wheel/模型输入与 OCI layout。"""

    def publish_validation_record(
        self,
        *,
        binding_id: str,
        payload: bytes,
        expected_provider_entrypoint_sha256: str,
    ) -> BindingValidationRecordPublicationV1:
        """入口摘要仍等于预期值时，发布绑定验证记录并返回正式文件身份。"""

    def calibrate_sufficiency(
        self, *, document: Mapping[str, object], selection: CalibrationSelectionV1,
        image_build_inputs: Mapping[str, object], image_frozen_input_digest: str,
        source_commit: str, candidate_lock_digest: str, version_manifest_digest: str,
    ) -> BindingProcedureObservationV1:
        """在原项目镜像中完成开发采集与重放，返回已清理的实际证据。"""

    def publish_calibration(
        self, *, policy: bytes, record: bytes, expected_provider_entrypoint_sha256: str,
    ) -> BindingValidationRecordPublicationV1:
        """共同发布最终策略与校准记录；失败时不得留下能够通过验证的半发布状态。"""

    def retract_validation_record(
        self,
        publication: BindingValidationRecordPublicationV1,
    ) -> None:
        """入口最终复核失败时，只删除本次发布且尚未被替换的正式文件。"""

    def utc_now(self) -> datetime:
        """返回 probe 完成后的 UTC checked_at。"""
