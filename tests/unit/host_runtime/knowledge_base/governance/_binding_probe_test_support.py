"""共享候选探针请求、宿主观测与构建身份替身。"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from hashlib import sha256

from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from knowledge_base.adapters.execution.linux_launcher_proofs import (
    _launcher_digest_input_v1 as _launcher_digest_input_v1,
)
from knowledge_base.adapters.governance.binding_probe import _resolve_procedure_v1
from knowledge_base.adapters.governance.binding_probe_contract import (
    BindingProbeFailure,
    BindingProcedureObservationV1,
    BindingValidationRecordPublicationV1,
)
from knowledge_base.domain.foundation.version import (
    KnowledgeContractBaselineV1,
    selected_knowledge_base_contract_version_v1,
)
from knowledge_base.evaluation.execution_input import CalibrationSelectionV1
from tests.repository_test_support import REPOSITORY_ROOT
from tests.unit.knowledge_base._version_test_support import make_knowledge_contract_baseline

ROOT = REPOSITORY_ROOT

_CANDIDATE_LOCK = ROOT / "docs/knowledge_base/contract/candidate-lock.json"

_SOURCE_COMMIT = "c" * 40

_SHA_A = "sha256:" + "a" * 64

_SHA_B = "sha256:" + "b" * 64

_NOW = datetime(2026, 8, 30, 9, 10, 11, 123456, tzinfo=UTC)


class _Host:
    """记录纯编排层是否只使用宿主自产生证据与固定发布边界。"""

    def __init__(self, candidate: bytes) -> None:
        self.candidate = candidate
        self.baseline = make_knowledge_contract_baseline(
            "sha256:" + sha256(candidate).hexdigest(),
            _SHA_B,
            document_version=selected_knowledge_base_contract_version_v1(),
        )
        self.entrypoint_digests = [_SHA_A, _SHA_A, _SHA_A]
        self.publish_entrypoint_digest = _SHA_A
        self.published: list[tuple[str, bytes]] = []
        self.retracted: list[BindingValidationRecordPublicationV1] = []
        self.launcher_calls = 0
        self.launcher_evidence_overrides: dict[str, object] = {}
        self.image_calls = 0
        self.docling_calls = 0

    def resolve_baseline(self) -> KnowledgeContractBaselineV1:
        """返回与测试 candidate 完整字节摘要一致的基线。"""

        return self.baseline

    def read_candidate_lock(self) -> bytes:
        """返回 provider 固定来源的 candidate bytes。"""

        return self.candidate

    def read_provider_entrypoint_digest(self) -> str:
        """按调用顺序模拟 provider before/after 摘要。"""

        return self.entrypoint_digests.pop(0)

    def probe_launcher(
        self,
        *,
        launcher_contract: object,
        image_build_inputs: object,
        image_frozen_input_digest: str,
        source_commit: str,
        expected_launcher_digest: str,
        candidate_lock_digest: str,
        version_manifest_digest: str,
        installed_project_image: object = None,
        runtime_check: bool = False,
    ) -> BindingProcedureObservationV1:
        """返回 launcher 的固定宿主证据与运行镜像摘要，并核对候选身份参数。"""

        assert isinstance(launcher_contract, dict)
        assert isinstance(image_build_inputs, dict)
        assert image_frozen_input_digest.startswith("sha256:")
        assert source_commit == _SOURCE_COMMIT
        assert expected_launcher_digest == _SHA_B
        assert candidate_lock_digest == self.baseline.candidate_lock_digest
        assert version_manifest_digest == self.baseline.version_manifest_digest
        self.launcher_calls += 1
        fields = (
            "direct_container_invocation_blocked",
            "effective_authorization_digest",
            "installation_dependency_digest",
            "launcher_digest",
            "maintenance_account_stat_digest",
            "maintenance_service_unit_digest",
            "maintenance_timer_unit_digest",
            "maintenance_uid_command_probe",
            "operator_internal_command_negative_probe",
            "sudoers_digest",
        )
        evidence = {name: _SHA_A if name.endswith("digest") else True for name in fields}
        return BindingProcedureObservationV1(
            evidence={**evidence, **self.launcher_evidence_overrides}, runtime_image_manifest_digest=_SHA_B,
        )

    def read_artifact_validation_record(self, binding_id: str) -> bytes:
        """模拟读取先前安装核验保存的原始记录。"""
        return next(raw for name, raw in reversed(self.published) if name == binding_id)

    def probe_project_image(
        self,
        *,
        build_inputs: object,
        frozen_input_digest: str,
        source_commit: str,
        candidate_lock_digest: str,
        version_manifest_digest: str,
    ) -> BindingProcedureObservationV1:
        """返回项目镜像的固定构建证据与运行镜像摘要。"""

        assert isinstance(build_inputs, dict)
        assert frozen_input_digest.startswith("sha256:")
        assert source_commit == _SOURCE_COMMIT
        assert candidate_lock_digest == self.baseline.candidate_lock_digest
        assert version_manifest_digest == self.baseline.version_manifest_digest
        self.image_calls += 1
        evidence = {
            "base_image_linux_amd64_manifest_digest": _SHA_A,
            "containerfile_sha256": _SHA_A,
            "dependency_lock_digest": _SHA_A,
            "final_linux_amd64_manifest_digest": _SHA_B,
            "final_oci_index_digest": _SHA_A,
            "source_commit": _SOURCE_COMMIT,
            "source_inventory_digest": _SHA_A,
        }
        return BindingProcedureObservationV1(
            evidence=evidence,
            runtime_image_manifest_digest=_SHA_B,
        )

    def probe_docling_image(
        self,
        *,
        build_inputs: object,
        frozen_input_digest: str,
        parser_policy: object,
        locked_component: object,
        locked_models: object,
        source_commit: str,
        candidate_lock_digest: str,
        version_manifest_digest: str,
    ) -> BindingProcedureObservationV1:
        """返回 Docling 八项离线制品证据。"""

        assert isinstance(build_inputs, dict)
        assert frozen_input_digest.startswith("sha256:")
        assert isinstance(parser_policy, dict)
        assert isinstance(locked_component, dict)
        assert isinstance(locked_models, tuple) and len(locked_models) == 5
        assert source_commit == _SOURCE_COMMIT
        assert candidate_lock_digest == self.baseline.candidate_lock_digest
        assert version_manifest_digest == self.baseline.version_manifest_digest
        self.docling_calls += 1
        evidence = {
            "base_image_linux_amd64_manifest_digest": _SHA_A,
            "containerfile_sha256": _SHA_A,
            "final_linux_amd64_manifest_digest": _SHA_B,
            "final_oci_index_digest": _SHA_A,
            "model_inventory_digest": _SHA_A,
            "offline_build_proof_digest": _SHA_A,
            "parser_policy_digest": _SHA_A,
            "wheel_inventory_digest": _SHA_A,
        }
        return BindingProcedureObservationV1(
            evidence=evidence,
            runtime_image_manifest_digest=_SHA_B,
        )

    def calibrate_sufficiency(
        self, *, document: Mapping[str, object], selection: CalibrationSelectionV1,
        image_build_inputs: Mapping[str, object], image_frozen_input_digest: str,
        source_commit: str, candidate_lock_digest: str, version_manifest_digest: str,
    ) -> BindingProcedureObservationV1:
        """制品探针替身不执行真实校准，误调用不能生成校准证据。"""
        raise AssertionError("fixture does not execute calibration")

    def publish_calibration(
        self, *, policy: bytes, record: bytes, expected_provider_entrypoint_sha256: str,
    ) -> BindingValidationRecordPublicationV1:
        """制品探针替身没有最终策略发布能力。"""
        raise AssertionError("fixture does not publish calibration")

    def publish_validation_record(
        self,
        *,
        binding_id: str,
        payload: bytes,
        expected_provider_entrypoint_sha256: str,
    ) -> BindingValidationRecordPublicationV1:
        """仅在发布边界入口摘要仍一致时记录规范 validation_record。"""

        if expected_provider_entrypoint_sha256 != self.publish_entrypoint_digest:
            raise BindingProbeFailure("provider 在 binding validation record 发布前发生变化")
        self.published.append((binding_id, payload))
        return BindingValidationRecordPublicationV1(
            binding_id=binding_id,
            device=1,
            inode=len(self.published),
            size=len(payload),
            mtime_ns=1,
            ctime_ns=1,
            payload_sha256="sha256:" + sha256(payload).hexdigest(),
        )

    def retract_validation_record(
        self,
        publication: BindingValidationRecordPublicationV1,
    ) -> None:
        """模拟最终入口复核失败后只删除本次发布的绑定验证记录。"""

        assert self.published
        binding_id, payload = self.published[-1]
        assert publication.binding_id == binding_id
        assert publication.payload_sha256 == "sha256:" + sha256(payload).hexdigest()
        self.published.pop()
        self.retracted.append(publication)

    def utc_now(self) -> datetime:
        """返回稳定的 probe 完成 UTC。"""

        return _NOW

def _request(candidate: bytes, procedure_id: str) -> bytes:
    """用 provider 同一提取与规范编码函数构造测试请求，不传 evidence 或路径。"""

    document = json.loads(candidate)
    selected = _resolve_procedure_v1(document, procedure_id)
    return canonical_json_bytes_v1(
        {
            "procedure_id": procedure_id,
            "frozen_input_digest": selected.frozen_input_digest,
        }
    )

def _candidate_bytes() -> bytes:
    """读取固定合同候选锁，避免测试另造版本生成链。"""

    return _CANDIDATE_LOCK.read_bytes()
