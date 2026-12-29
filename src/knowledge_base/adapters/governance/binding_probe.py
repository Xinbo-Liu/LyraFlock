"""执行已实现的宿主 binding，并由同一 root owner 发布绑定验证记录。

模块只解释固定入口的步骤、输入摘要及可选运行核对用途。候选、版本基线、宿主路径、工具和证据均由
provider 自行读取；调用方不能传入 evidence、路径、argv、环境或工具覆盖。
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Final

from agent_contracts.deployment.knowledge_instance import KnowledgeInstanceResourcesV1
from agent_contracts.deployment.runtime_layout import KNOWLEDGE_BINDING_PROBE_PATH
from agent_contracts.foundation.strict_json import StrictJsonError, loads_strict_json
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from agent_contracts.observability.failure_location import write_failure_location_v1
from knowledge_base.adapters.execution.deployment_paths import (
    PRODUCTION_DEPLOYMENT_PATHS_V1,
    DeploymentPathsV1,
    bind_isolated_deployment_paths_v1,
)
from knowledge_base.adapters.governance.binding_probe_contract import (
    BINDING_DIGEST,
    BindingProbeFailure,
    BindingProbeHostV1,
    BindingProcedureObservationV1,
    BindingValidationRecordPublicationV1,
)
from knowledge_base.adapters.governance.binding_record_verifier import (
    RegisteredBindingProofV1,
    RootRuntimeBindingRecordVerifierV1,
)
from knowledge_base.domain.execution.local_launcher import LocalLauncherFailure
from knowledge_base.domain.governance.binding_identity import (
    binding_candidate_input_digest_v1,
    binding_runner_identity_v1,
    binding_verifier_identity_v1,
    resolve_binding_object_ref_v1,
)

if TYPE_CHECKING:
    from knowledge_base.domain.foundation.version import KnowledgeContractBaselineV1

_ENTRYPOINT: Final[str] = str(KNOWLEDGE_BINDING_PROBE_PATH)
_LAUNCHER_BINDING_ID: Final[str] = "knowledge-local-command-launcher"
_PROJECT_IMAGE_BINDING_ID: Final[str] = "knowledge-project-service-image-digest"
_DOCLING_IMAGE_BINDING_ID: Final[str] = "docling-worker-image-digest"
_LAUNCHER_PROCEDURE_ID: Final[str] = "bind:knowledge-local-command-launcher:v1"
_PROJECT_IMAGE_PROCEDURE_ID: Final[str] = "bind:knowledge-project-service-image-digest:v1"
_DOCLING_IMAGE_PROCEDURE_ID: Final[str] = "bind:docling-worker-image-digest:v1"
_LAUNCHER_PROBE_FUNCTION: Final[str] = "probe_knowledge_local_command_launcher"
_PROJECT_IMAGE_PROBE_FUNCTION: Final[str] = "probe_knowledge_project_service_image"
_DOCLING_IMAGE_PROBE_FUNCTION: Final[str] = "probe_docling_worker_image"
_CALIBRATION_PROCEDURE_ID: Final[str] = "bind:first-release-sufficiency-thresholds:v1"
_RUNTIME_PROCEDURES: Final[frozenset[str]] = frozenset({
    _LAUNCHER_PROCEDURE_ID, _PROJECT_IMAGE_PROCEDURE_ID, _DOCLING_IMAGE_PROCEDURE_ID,
})
_CALIBRATION_EVIDENCE_FIELDS: Final[tuple[str, ...]] = (
    "calibration_dataset_digest", "cohort_results_digest", "evaluation_policy_digest",
    "safety_hard_failure_count", "threshold_values",
)
_MAX_REQUEST_BYTES: Final[int] = 4_096
_MAX_CANDIDATE_BYTES: Final[int] = 1_048_576
_SOURCE_COMMIT: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_REQUEST_FIELDS: Final[frozenset[str]] = frozenset({"procedure_id", "frozen_input_digest"})
_RESULT_FIELD_ORDER: Final[tuple[str, ...]] = (
    "schema_version",
    "procedure_id",
    "frozen_input_digest",
    "provider_entrypoint_sha256",
    "source_commit",
    "runner_artifact_digest",
    "procedure_result",
    "inventory_digest",
)
_RESULT_FIELDS: Final[frozenset[str]] = frozenset(_RESULT_FIELD_ORDER)
_LAUNCHER_EVIDENCE_FIELDS: Final[tuple[str, ...]] = (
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
_PROJECT_IMAGE_EVIDENCE_FIELDS: Final[tuple[str, ...]] = (
    "base_image_linux_amd64_manifest_digest",
    "containerfile_sha256",
    "dependency_lock_digest",
    "final_linux_amd64_manifest_digest",
    "final_oci_index_digest",
    "source_commit",
    "source_inventory_digest",
)
_DOCLING_IMAGE_EVIDENCE_FIELDS: Final[tuple[str, ...]] = (
    "base_image_linux_amd64_manifest_digest",
    "containerfile_sha256",
    "final_linux_amd64_manifest_digest",
    "final_oci_index_digest",
    "model_inventory_digest",
    "offline_build_proof_digest",
    "parser_policy_digest",
    "wheel_inventory_digest",
)


@dataclass(frozen=True, slots=True)
class _ResolvedProcedureV1:
    """从同一 candidate 解析的一项固定 procedure 及输入摘要。"""

    binding_id: str
    procedure_id: str
    probe_function: str
    runner_code: str
    frozen_input_digest: str
    required_evidence_fields: tuple[str, ...]
    binding: Mapping[str, object]


class _BindingProbeApplicationV1:
    """在固定宿主 owner 上重算请求、证据、runner identity 和持久验证记录。"""

    def __init__(
        self,
        *,
        host: BindingProbeHostV1,
        source_commit: str,
        expected_launcher_digest: str,
        deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
    ) -> None:
        """绑定同次 release 构建身份和真实宿主，共用部署输入摘要。

        参数:
            host（BindingProbeHostV1）表示实际读写、制品及权限探针，隔离时必须持有同一 deployment_paths。
            source_commit（str）表示 zipapp 内嵌的发布提交。
            expected_launcher_digest（str）表示同次发布所构建 launcher 的精确摘要。
            deployment_paths（DeploymentPathsV1）表示部署方预先批准的路径能力，不从 stdin 解析。
        """

        if (
            _SOURCE_COMMIT.fullmatch(source_commit) is None
            or BINDING_DIGEST.fullmatch(expected_launcher_digest) is None
        ):
            raise ValueError("binding probe release 构建身份无效")
        self._host = host
        if (
            deployment_paths.approved_root is not None
            and getattr(host, "deployment_paths", None) is not deployment_paths
        ):
            raise ValueError("隔离 probe 应用和真实宿主必须持有同一部署路径绑定")
        self._deployment_paths = deployment_paths
        self._source_commit = source_commit
        self._expected_launcher_digest = expected_launcher_digest

    def execute(self, raw_request: bytes) -> bytes:
        """单项安装或有界组合运行核验共用原证明过程；组合不能发布安装记录。"""

        if not isinstance(raw_request, bytes) or not 0 < len(raw_request) <= _MAX_REQUEST_BYTES:
            raise BindingProbeFailure("binding probe request 容量无效")
        value = _require_mapping_v1(_decode_json_v1(raw_request), label="binding probe request")
        if "requests" not in value:
            return self._execute_one_v1(raw_request)
        requests = value["requests"]
        if (set(value) != {"requests"} or not isinstance(requests, list)
                or not 1 <= len(requests) <= len(_RUNTIME_PROCEDURES)
                or not hmac.compare_digest(raw_request, canonical_json_bytes_v1(value))):
            raise BindingProbeFailure("binding probe batch 无效")
        seen: set[str] = set()
        prepared: list[bytes] = []
        for item in requests:
            raw = canonical_json_bytes_v1(item)
            request = _parse_request_v1(raw)
            procedure = _required_text_v1(request, "procedure_id")
            if (request.get("verification_scope") != "runtime"
                    or procedure not in _RUNTIME_PROCEDURES or procedure in seen):
                raise BindingProbeFailure("binding probe batch 只允许不重复的运行核验")
            seen.add(procedure)
            prepared.append(raw)
        return canonical_json_bytes_v1({
            "results": [_decode_json_v1(self._execute_one_v1(raw)) for raw in prepared],
        })

    def _execute_one_v1(self, raw_request: bytes) -> bytes:
        """安装核对完整资产；运行核对复用同次安装证据，并继续实时检查宿主权限。"""

        request = _parse_request_v1(raw_request)
        baseline = self._host.resolve_baseline()
        candidate_bytes = self._host.read_candidate_lock()
        if not 0 < len(candidate_bytes) <= _MAX_CANDIDATE_BYTES:
            raise BindingProbeFailure("candidate-lock 容量无效")
        if not hmac.compare_digest(_digest_v1(candidate_bytes), baseline.candidate_lock_digest):
            raise BindingProbeFailure("candidate-lock 摘要与基线登记值不一致")
        document = _require_mapping_v1(_decode_json_v1(candidate_bytes), label="candidate-lock")
        if document.get("document_version") != baseline.document_version:
            raise BindingProbeFailure("candidate-lock 版本与基线登记值不一致")

        procedure_id = _required_text_v1(request, "procedure_id")
        selected = _resolve_procedure_v1(document, procedure_id)
        expected_input_digest = self._deployment_paths.bind_input_digest(selected.frozen_input_digest)
        frozen_input_digest = (expected_input_digest if procedure_id == _CALIBRATION_PROCEDURE_ID
                               else _required_sha256_v1(request, "frozen_input_digest"))
        runtime_check = request.get("verification_scope") == "runtime"
        if runtime_check and procedure_id not in _RUNTIME_PROCEDURES:
            raise BindingProbeFailure("该 procedure 不支持运行观察")
        if not hmac.compare_digest(
            expected_input_digest,
            frozen_input_digest,
        ):
            raise BindingProbeFailure("调用方输入摘要不等于 provider 重算值")

        before_digest = self._host.read_provider_entrypoint_digest()
        artifact_reuse = runtime_check and procedure_id in {_PROJECT_IMAGE_PROCEDURE_ID, _DOCLING_IMAGE_PROCEDURE_ID}
        if procedure_id == _LAUNCHER_PROCEDURE_ID:
            image_binding = _resolve_procedure_v1(document, _PROJECT_IMAGE_PROCEDURE_ID)
            image_build_inputs = _require_mapping_v1(
                image_binding.binding.get("build_inputs"),
                label="build_inputs",
            )
            launcher_contract = _require_mapping_v1(
                selected.binding.get("binding_contract"),
                label="launcher binding contract",
            )
            observation = self._host.probe_launcher(
                launcher_contract=launcher_contract,
                image_build_inputs=image_build_inputs,
                image_frozen_input_digest=image_binding.frozen_input_digest,
                source_commit=self._source_commit,
                expected_launcher_digest=self._expected_launcher_digest,
                candidate_lock_digest=baseline.candidate_lock_digest,
                version_manifest_digest=baseline.version_manifest_digest,
                installed_project_image=(
                    self._installed_artifact_observation(image_binding, baseline, before_digest).evidence
                ),
                runtime_check=runtime_check,
            )
            runner_artifact_digest = binding_runner_identity_v1(
                project_service_image_digest=observation.runtime_image_manifest_digest,
                provider_entrypoint_sha256=before_digest,
            )
        elif procedure_id == _CALIBRATION_PROCEDURE_ID:
            from knowledge_base.evaluation.execution_input import CalibrationSelectionV1

            image_binding = _resolve_procedure_v1(document, _PROJECT_IMAGE_PROCEDURE_ID)
            inputs = _require_mapping_v1(image_binding.binding.get("build_inputs"), label="build_inputs")
            observation = self._host.calibrate_sufficiency(
                selection=CalibrationSelectionV1.from_object(request["calibration"]), document=document,
                image_build_inputs=inputs, image_frozen_input_digest=image_binding.frozen_input_digest,
                source_commit=self._source_commit,
                candidate_lock_digest=baseline.candidate_lock_digest,
                version_manifest_digest=baseline.version_manifest_digest)
            runner_artifact_digest = binding_runner_identity_v1(
                project_service_image_digest=observation.runtime_image_manifest_digest,
                provider_entrypoint_sha256=before_digest)
        elif artifact_reuse:
            observation = self._installed_artifact_observation(selected, baseline, before_digest)
            runner_artifact_digest = binding_runner_identity_v1(
                source_commit=self._source_commit, provider_entrypoint_sha256=before_digest
            )
        elif procedure_id == _PROJECT_IMAGE_PROCEDURE_ID:
            observation = self._host.probe_project_image(
                build_inputs=_require_mapping_v1(selected.binding.get("build_inputs"), label="build_inputs"),
                frozen_input_digest=selected.frozen_input_digest,
                source_commit=self._source_commit,
                candidate_lock_digest=baseline.candidate_lock_digest,
                version_manifest_digest=baseline.version_manifest_digest,
            )
            runner_artifact_digest = binding_runner_identity_v1(
                source_commit=self._source_commit, provider_entrypoint_sha256=before_digest
            )
        elif procedure_id == _DOCLING_IMAGE_PROCEDURE_ID:
            policies = _require_mapping_v1(document.get("fixed_policies"), label="fixed_policies")
            locked_component, locked_models = _docling_locked_inputs_v1(document, selected.binding)
            observation = self._host.probe_docling_image(
                build_inputs=_require_mapping_v1(selected.binding.get("build_inputs"), label="build_inputs"),
                frozen_input_digest=selected.frozen_input_digest,
                parser_policy=_require_mapping_v1(policies.get("parser"), label="parser"),
                locked_component=locked_component,
                locked_models=locked_models,
                source_commit=self._source_commit,
                candidate_lock_digest=baseline.candidate_lock_digest,
                version_manifest_digest=baseline.version_manifest_digest,
            )
            runner_artifact_digest = binding_runner_identity_v1(
                source_commit=self._source_commit, provider_entrypoint_sha256=before_digest
            )
        else:  # pragma: no cover - _resolve_procedure_v1 已拒绝未知 procedure
            raise BindingProbeFailure("procedure 未实现")

        evidence = dict(observation.evidence)
        if tuple(sorted(evidence)) != selected.required_evidence_fields:
            raise BindingProbeFailure("procedure evidence 字段集合不等于候选登记")
        _validate_evidence_v1(evidence)
        if runtime_check and procedure_id == _LAUNCHER_PROCEDURE_ID:
            self._verify_installed_launcher(selected, baseline, before_digest, runner_artifact_digest, evidence)
        if not hmac.compare_digest(before_digest, self._host.read_provider_entrypoint_digest()):
            raise BindingProbeFailure("provider 在 procedure 执行期间变化")

        result: dict[str, object] = {
            "schema_version": 1,
            "procedure_id": procedure_id,
            "frozen_input_digest": frozen_input_digest,
            "provider_entrypoint_sha256": before_digest,
            "source_commit": self._source_commit,
            "runner_artifact_digest": runner_artifact_digest,
            "procedure_result": evidence,
        }
        if set(result) | {"inventory_digest"} != _RESULT_FIELDS:
            raise BindingProbeFailure("provider result 字段与登记值不一致")
        result["inventory_digest"] = _canonical_digest_v1(result)

        if runtime_check:
            # 使用安装事实不构成重新安装或重新核验资产，不改写原记录和 checked_at。
            self._deployment_paths.require_unchanged()
            return canonical_json_bytes_v1(result)

        checked_at = self._host.utc_now()
        validation_record = _build_validation_record_v1(
            selected=replace(selected, frozen_input_digest=frozen_input_digest),
            baseline=baseline,
            evidence=evidence,
            runner_artifact_digest=runner_artifact_digest,
            provider_entrypoint_sha256=before_digest,
            checked_at=checked_at,
        )
        if procedure_id == _CALIBRATION_PROCEDURE_ID:
            if observation.policy_canonical_bytes is None:
                raise BindingProbeFailure("校准缺少最终策略")
            publication = self._host.publish_calibration(policy=observation.policy_canonical_bytes,
                record=canonical_json_bytes_v1(validation_record), expected_provider_entrypoint_sha256=before_digest)
        else:
            publication = self._host.publish_validation_record(
                binding_id=selected.binding_id,
                payload=canonical_json_bytes_v1(validation_record),
                expected_provider_entrypoint_sha256=before_digest,
            )
        try:
            published_provider_digest = self._host.read_provider_entrypoint_digest()
        except (BindingProbeFailure, OSError):
            self._retract_failed_publication_v1(publication)
            raise BindingProbeFailure("provider 在绑定验证记录发布期间不可复核") from None
        if not hmac.compare_digest(before_digest, published_provider_digest):
            self._retract_failed_publication_v1(publication)
            raise BindingProbeFailure("provider 在绑定验证记录发布期间变化")
        self._deployment_paths.require_unchanged()
        return canonical_json_bytes_v1(result)

    def _installed_artifact_observation(
        self, selected: _ResolvedProcedureV1, baseline: KnowledgeContractBaselineV1, provider_digest: str,
    ) -> BindingProcedureObservationV1:
        """按当前候选、发布代码和实际探针身份验证 root 安装记录；不接受调用方提供的证据。"""
        if selected.procedure_id not in {_PROJECT_IMAGE_PROCEDURE_ID, _DOCLING_IMAGE_PROCEDURE_ID}:
            raise BindingProbeFailure("仅不变镜像资产可以复用安装核对")
        raw = self._host.read_artifact_validation_record(selected.binding_id)
        record = _require_mapping_v1(_decode_json_v1(raw), label="installed artifact record")
        evidence = _require_mapping_v1(record.get("evidence"), label="installed artifact evidence")
        if (tuple(sorted(evidence)) != selected.required_evidence_fields
                or selected.procedure_id == _PROJECT_IMAGE_PROCEDURE_ID
                and evidence.get("source_commit") != self._source_commit):
            raise BindingProbeFailure("安装证据不属于当前发布")
        _validate_evidence_v1(evidence)
        runner = binding_runner_identity_v1(
            source_commit=self._source_commit, provider_entrypoint_sha256=provider_digest
        )
        proof = RegisteredBindingProofV1(
            procedure_id=selected.procedure_id,
            resolved_input_digest=self._deployment_paths.bind_input_digest(selected.frozen_input_digest),
            verifier_identity_digest=binding_verifier_identity_v1(
                runner_artifact_digest=runner, provider_entrypoint=_ENTRYPOINT,
                provider_entrypoint_sha256=provider_digest, procedure_id=selected.procedure_id,
                probe_function=selected.probe_function,
            ),
            evidence=evidence, validation_record_ttl_seconds=None,
        )
        verifier = RootRuntimeBindingRecordVerifierV1(
            {selected.binding_id: lambda _baseline, _observed: proof}, deployment_paths=self._deployment_paths,
            clock=self._host.utc_now, record_reader=lambda _path: raw,
        )
        try:
            verified = verifier.verify(selected.binding_id, baseline=baseline, observed_at=self._host.utc_now())
        except LocalLauncherFailure as error:
            raise BindingProbeFailure("安装记录与当前运行输入不一致") from error
        return BindingProcedureObservationV1(
            evidence=verified.evidence,
            runtime_image_manifest_digest=_required_sha256_v1(evidence, "final_linux_amd64_manifest_digest"),
        )

    def _verify_installed_launcher(
        self, selected: _ResolvedProcedureV1, baseline: KnowledgeContractBaselineV1,
        provider_digest: str, runner_digest: str, evidence: Mapping[str, object],
    ) -> None:
        """当前事实必须仍符合原安装记录；只读比较，不刷新安装时间或发布新证明。"""
        raw = self._host.read_artifact_validation_record(selected.binding_id)
        proof = RegisteredBindingProofV1(
            procedure_id=selected.procedure_id,
            resolved_input_digest=self._deployment_paths.bind_input_digest(selected.frozen_input_digest),
            verifier_identity_digest=binding_verifier_identity_v1(
                runner_artifact_digest=runner_digest, provider_entrypoint=_ENTRYPOINT,
                provider_entrypoint_sha256=provider_digest, procedure_id=selected.procedure_id,
                probe_function=selected.probe_function,
            ),
            evidence=evidence, validation_record_ttl_seconds=None,
        )
        verifier = RootRuntimeBindingRecordVerifierV1(
            {selected.binding_id: lambda _baseline, _observed: proof}, deployment_paths=self._deployment_paths,
            clock=self._host.utc_now, record_reader=lambda _path: raw,
        )
        try:
            verifier.verify(selected.binding_id, baseline=baseline, observed_at=self._host.utc_now())
        except LocalLauncherFailure as error:
            raise BindingProbeFailure("launcher 安装依赖或实际权限变化，需要完整重验") from error

    def _retract_failed_publication_v1(
        self,
        publication: BindingValidationRecordPublicationV1,
    ) -> None:
        """最终入口复核失败后，要求宿主删除本次精确正式文件。"""

        try:
            self._host.retract_validation_record(publication)
        except (BindingProbeFailure, OSError):
            raise BindingProbeFailure("provider 变化后无法删除本次绑定验证记录") from None


def _resolve_procedure_v1(document: Mapping[str, object], procedure_id: str) -> _ResolvedProcedureV1:
    """只解析本制品明确实现的 launcher、镜像与受管充分性校准。"""

    if procedure_id == _LAUNCHER_PROCEDURE_ID:
        binding_id = _LAUNCHER_BINDING_ID
        probe_function = _LAUNCHER_PROBE_FUNCTION
        runner_code = "live_environment"
        evidence_fields = _LAUNCHER_EVIDENCE_FIELDS
    elif procedure_id == _PROJECT_IMAGE_PROCEDURE_ID:
        binding_id = _PROJECT_IMAGE_BINDING_ID
        probe_function = _PROJECT_IMAGE_PROBE_FUNCTION
        runner_code = "artifact_build"
        evidence_fields = _PROJECT_IMAGE_EVIDENCE_FIELDS
    elif procedure_id == _DOCLING_IMAGE_PROCEDURE_ID:
        binding_id = _DOCLING_IMAGE_BINDING_ID
        probe_function = _DOCLING_IMAGE_PROBE_FUNCTION
        runner_code = "artifact_build"
        evidence_fields = _DOCLING_IMAGE_EVIDENCE_FIELDS
    elif procedure_id == _CALIBRATION_PROCEDURE_ID:
        binding_id = "first-release-sufficiency-thresholds"
        probe_function = "calibrate_first_release_sufficiency_thresholds"
        runner_code = "controlled_calibration"
        evidence_fields = _CALIBRATION_EVIDENCE_FIELDS
    else:
        raise BindingProbeFailure("procedure 未由当前 provider 实现")

    policies = _require_mapping_v1(document.get("fixed_policies"), label="fixed_policies")
    registry = _require_mapping_v1(policies.get("binding_probe_registry"), label="binding_probe_registry")
    if (
        registry.get("entrypoint") != _ENTRYPOINT
        or registry.get("input_source_code") != "candidate_lock_binding_input_identity_refs_and_binding_contract_only"
    ):
        raise BindingProbeFailure("binding probe registry 与实现不一致")
    profiles = _require_mapping_v1(registry.get("procedure_profiles"), label="procedure_profiles")
    if _require_mapping_v1(profiles.get(procedure_id), label="procedure profile") != {
        "probe_function": probe_function,
        "runner_code": runner_code,
    }:
        raise BindingProbeFailure("procedure profile 与登记值不一致")

    bindings = _require_mapping_v1(document.get("derived_bindings"), label="derived_bindings")
    binding = _require_mapping_v1(bindings.get(binding_id), label=binding_id)
    if (
        binding.get("binding_id") != binding_id
        or binding.get("procedure_id") != procedure_id
        or binding.get("required_evidence_fields") != list(evidence_fields)
    ):
        raise BindingProbeFailure("derived binding 身份或 evidence 字段集合与登记值不一致")
    if procedure_id == _LAUNCHER_PROCEDURE_ID:
        digest_input = _launcher_digest_input_v1(document, binding)
    elif procedure_id == _CALIBRATION_PROCEDURE_ID:
        digest_input = {"input_identity_refs": _resolved_identity_refs_v1(document, binding)}
    else:
        digest_input = _artifact_image_digest_input_v1(document, binding)
    return _ResolvedProcedureV1(
        binding_id=binding_id,
        procedure_id=procedure_id,
        probe_function=probe_function,
        runner_code=runner_code,
        frozen_input_digest=_canonical_digest_v1(digest_input),
        required_evidence_fields=tuple(sorted(evidence_fields)),
        binding=binding,
    )


def _build_validation_record_v1(
    *,
    selected: _ResolvedProcedureV1,
    baseline: KnowledgeContractBaselineV1,
    evidence: Mapping[str, object],
    runner_artifact_digest: str,
    provider_entrypoint_sha256: str,
    checked_at: datetime,
) -> dict[str, object]:
    """按冻结 `EnvironmentBindingValidationRecordV1` 计算唯一规范记录。"""

    if (
        not isinstance(checked_at, datetime)
        or checked_at.tzinfo is None
        or checked_at.utcoffset() != UTC.utcoffset(checked_at)
    ):
        raise BindingProbeFailure("checked_at 不是 UTC")
    verifier_identity_digest = binding_verifier_identity_v1(
        runner_artifact_digest=runner_artifact_digest,
        provider_entrypoint=_ENTRYPOINT,
        provider_entrypoint_sha256=provider_entrypoint_sha256,
        procedure_id=selected.procedure_id,
        probe_function=selected.probe_function,
    )
    validation_record: dict[str, object] = {
        "schema_version": 1,
        "binding_id": selected.binding_id,
        "candidate_lock_digest": baseline.candidate_lock_digest,
        "version_manifest_digest": baseline.version_manifest_digest,
        "resolved_input_digest": selected.frozen_input_digest,
        "procedure_id": selected.procedure_id,
        "verifier_identity_digest": verifier_identity_digest,
        "evidence": dict(evidence),
        "checked_at": checked_at.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "outcome": "passed",
    }
    validation_record["record_digest"] = _canonical_digest_v1(validation_record)
    return validation_record


def _launcher_digest_input_v1(
    document: Mapping[str, object],
    binding: Mapping[str, object],
) -> Mapping[str, object]:
    """重算 launcher 登记的 local command 与 target platform 两项输入。"""

    if binding.get("input_identity_refs") != ["#/fixed_policies/local_command_access", "#/target_platform"]:
        raise BindingProbeFailure("launcher input refs 与登记值不一致")
    policies = _require_mapping_v1(document.get("fixed_policies"), label="fixed_policies")
    return {
        "local_command_access": _require_mapping_v1(
            policies.get("local_command_access"),
            label="local_command_access",
        ),
        "target_platform": _require_mapping_v1(document.get("target_platform"), label="target_platform"),
    }


def _artifact_image_digest_input_v1(
    document: Mapping[str, object],
    binding: Mapping[str, object],
) -> Mapping[str, object]:
    """重算 artifact image build_inputs 与全部 identity ref 的实际候选值。"""

    return {"build_inputs": _require_mapping_v1(binding.get("build_inputs"), label="build_inputs"),
            "input_identity_refs": _resolved_identity_refs_v1(document, binding)}


def _resolved_identity_refs_v1(
    document: Mapping[str, object], binding: Mapping[str, object]
) -> list[dict[str, object]]:
    """镜像与校准均按原声明解析完整引用集合，不另抄输入清单。"""
    refs = binding.get("input_identity_refs")
    if (
        not isinstance(refs, list)
        or not refs
        or any(not isinstance(item, str) for item in refs)
        or refs != sorted(set(refs))
    ):
        raise BindingProbeFailure("项目镜像 input refs 无效")
    try:
        resolved = [
            {"identity_ref": item, "value": resolve_binding_object_ref_v1(document, item)}
            for item in refs
            if isinstance(item, str)
        ]
    except ValueError:
        raise BindingProbeFailure("项目镜像 identity ref 无效") from None
    return resolved


def _docling_locked_inputs_v1(
    document: Mapping[str, object],
    binding: Mapping[str, object],
) -> tuple[Mapping[str, object], tuple[Mapping[str, object], ...]]:
    """从已参与冻结摘要的 refs 提取 Docling 组件和五个模型 owner。"""

    refs = binding.get("input_identity_refs")
    if (
        not isinstance(refs, list)
        or len(refs) != 6
        or refs[0] != "#/components/docling-parser-2.146.0"
        or any(
            not isinstance(ref, str) or not ref.startswith("#/model_files/docling-parser-2.146.0--") for ref in refs[1:]
        )
    ):
        raise BindingProbeFailure("Docling image identity refs 与登记值不一致")
    try:
        component = _require_mapping_v1(resolve_binding_object_ref_v1(document, refs[0]), label="Docling component")
        models = tuple(
            _require_mapping_v1(resolve_binding_object_ref_v1(document, ref), label="Docling model file")
            for ref in refs[1:]
            if isinstance(ref, str)
        )
    except ValueError:
        raise BindingProbeFailure("Docling identity ref 无效") from None
    if len(models) != 5:
        raise BindingProbeFailure("Docling model owner 数量无效")
    return component, models


def _parse_request_v1(raw: bytes) -> Mapping[str, object]:
    """只允许已登记的运行用途；拒绝路径、证据、任意字段和非规范字节。"""

    if not isinstance(raw, bytes) or not 0 < len(raw) <= _MAX_REQUEST_BYTES:
        raise BindingProbeFailure("binding probe request 容量无效")
    request = _require_mapping_v1(_decode_json_v1(raw), label="binding probe request")
    calibration = request.get("procedure_id") == _CALIBRATION_PROCEDURE_ID
    allowed = (frozenset({"procedure_id", "calibration"}),) if calibration else (
        _REQUEST_FIELDS, _REQUEST_FIELDS | {"verification_scope"})
    if (frozenset(request) not in allowed
            or not hmac.compare_digest(raw, canonical_json_bytes_v1(request))
            or "verification_scope" in request and request["verification_scope"] != "runtime"):
        raise BindingProbeFailure("binding probe request 非规范或字段越界")
    _required_text_v1(request, "procedure_id")
    if calibration:
        from knowledge_base.evaluation.execution_input import CalibrationSelectionV1

        CalibrationSelectionV1.from_object(request["calibration"])
    else:
        _required_sha256_v1(request, "frozen_input_digest")
    return request


def _validate_evidence_v1(evidence: Mapping[str, object]) -> None:
    """限制 procedure 证据为冻结标量，摘要字段必须为真实 SHA 文本。"""

    for name, value in evidence.items():
        if name == "threshold_values":
            from knowledge_base.domain.query.models import QuerySufficiencyThresholdsV1

            if set(evidence) != set(_CALIBRATION_EVIDENCE_FIELDS) or not isinstance(value, dict):
                raise BindingProbeFailure("校准阈值字段不完整")
            QuerySufficiencyThresholdsV1.from_verified_evidence(value)
        elif name == "safety_hard_failure_count":
            if type(value) is not int or value != 0:
                raise BindingProbeFailure("校准存在安全失败")
        elif name.endswith("digest") or name.endswith("_sha256"):
            if not isinstance(value, str) or BINDING_DIGEST.fullmatch(value) is None:
                raise BindingProbeFailure(f"{name} 不是 SHA-256")
        elif name == "source_commit":
            if not isinstance(value, str) or _SOURCE_COMMIT.fullmatch(value) is None:
                raise BindingProbeFailure("source_commit 无效")
        elif not isinstance(value, bool | int | str) or isinstance(value, str) and not value:
            raise BindingProbeFailure(f"{name} 不是允许的标量证据")


def _load_build_identity_v1() -> tuple[str, str]:
    """只从探针归档读取同次构建的提交和 launcher 摘要。"""

    try:
        from knowledge_base.adapters.governance._binding_probe_build_identity import (
            EXPECTED_KBCTL_LAUNCH_SHA256,
            SOURCE_COMMIT,
        )

        source_commit = SOURCE_COMMIT
        launcher_digest = EXPECTED_KBCTL_LAUNCH_SHA256
    except (ImportError, ValueError):
        raise BindingProbeFailure("binding probe 缺少内嵌 build identity") from None
    if (
        not isinstance(source_commit, str)
        or _SOURCE_COMMIT.fullmatch(source_commit) is None
        or not isinstance(launcher_digest, str)
        or BINDING_DIGEST.fullmatch(launcher_digest) is None
    ):
        raise BindingProbeFailure("binding probe build identity 无效")
    return source_commit, launcher_digest


def _decode_json_v1(raw: bytes) -> object:
    """在字节入口严格解码 UTF-8，并将严格 JSON 失败映射为本边界异常。"""

    try:
        return loads_strict_json(raw.decode("utf-8", errors="strict"))
    except (UnicodeError, StrictJsonError):
        raise BindingProbeFailure("JSON 无效") from None


def _require_mapping_v1(value: object, *, label: str) -> Mapping[str, object]:
    """要求 JSON 对象且全部键为非空字符串。"""

    if not isinstance(value, Mapping) or any(not isinstance(key, str) or not key for key in value):
        raise BindingProbeFailure(f"{label} 不是有效对象")
    return value


def _required_text_v1(value: Mapping[str, object], field_name: str) -> str:
    """读取一个非空文本字段。"""

    item = value.get(field_name)
    if not isinstance(item, str) or not item:
        raise BindingProbeFailure(f"{field_name} 不是非空文本")
    return item


def _required_sha256_v1(value: Mapping[str, object], field_name: str) -> str:
    """读取一个小写 SHA-256 文本字段。"""

    item = value.get(field_name)
    if not isinstance(item, str) or BINDING_DIGEST.fullmatch(item) is None:
        raise BindingProbeFailure(f"{field_name} 不是 SHA-256")
    return item


def _canonical_digest_v1(value: Mapping[str, object]) -> str:
    """委托候选输入编码器计算 SHA-256，并将编码失败映射为探针失败。

    candidate-lock 可含 RFC 8785 支持的有限小数，使用候选输入编码规则；领域请求原语
    只接受整数，两类输入由各自编码边界核验。
    """

    try:
        return binding_candidate_input_digest_v1(value)
    except (TypeError, ValueError):
        raise BindingProbeFailure("binding 值无法规范化") from None


def _digest_v1(value: bytes) -> str:
    """返回 exact bytes 的小写 SHA-256 文本。"""

    return "sha256:" + hashlib.sha256(value).hexdigest()


def main(
    argv: Sequence[str] | None = None,
    *,
    approved_test_root: str | None = None,
    run_ref: str | None = None,
    instance_resources: object = None,
) -> int:
    """在固定安装入口持续持有构建时冻结的运行根，不从 argv/stdin/env 读取路径。

    参数:
        argv（Sequence[str] | None）表示无业务参数的正式入口；为空时核对实际进程参数。
        approved_test_root（str | None）表示制品冻结的批准根；与 run_ref 同时为空时使用生产路径。
        run_ref（str | None）表示同一制品冻结的运行引用，不从外部请求读取。

    返回:
        int: 对应安装或运行核验成功为 0，路径或身份拒绝为 78。
    """

    if (approved_test_root is None) != (instance_resources is None):
        return 78
    if approved_test_root is None:
        return _run_main_v1(argv) if run_ref is None else 78
    try:
        if run_ref is None:
            return 78
        with bind_isolated_deployment_paths_v1(
            approved_test_root=Path(approved_test_root), run_ref=run_ref,
            instance_resources=(None if instance_resources is None
                                else KnowledgeInstanceResourcesV1.from_object(instance_resources)),
        ) as paths:
            return _run_main_v1(argv, deployment_paths=paths)
    except (OSError, ValueError):
        return 78


def _run_main_v1(
    argv: Sequence[str] | None = None,
    *,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> int:
    """固定 root 入口：无 argv、只读有界 stdin，失败不输出部分证明。

    参数:
        argv（Sequence[str] | None）表示测试可注入的入口参数；为空时读取当前进程参数。

    返回:
        int: 完整响应输出成功返回零；仅安装核验发布记录，运行核验只消费原记录。
    """

    arguments = tuple(sys.argv[1:] if argv is None else argv)
    if arguments or os.name != "posix" or not hasattr(os, "geteuid") or os.geteuid() != 0:
        return 78
    try:
        from knowledge_base.adapters.governance.binding_probe_linux import LinuxBindingProbeHostV1

        raw = sys.stdin.buffer.read(_MAX_REQUEST_BYTES + 1)
        source_commit, launcher_digest = _load_build_identity_v1()
        host = (
            LinuxBindingProbeHostV1()
            if deployment_paths.approved_root is None
            else LinuxBindingProbeHostV1(deployment_paths=deployment_paths)
        )
        application = _BindingProbeApplicationV1(
            host=host,
            source_commit=source_commit,
            expected_launcher_digest=launcher_digest,
            deployment_paths=deployment_paths,
        )
        result = application.execute(raw)
        if sys.stdin.buffer.read(1):
            raise BindingProbeFailure("stdin 在有界读取后仍增长")
        sys.stdout.buffer.write(result)
        sys.stdout.buffer.flush()
        return 0
    except Exception as error:
        write_failure_location_v1(error)
        return 78


__all__ = [
    "BindingProbeFailure",
    "BindingProcedureObservationV1",
    "BindingValidationRecordPublicationV1",
    "main",
]
