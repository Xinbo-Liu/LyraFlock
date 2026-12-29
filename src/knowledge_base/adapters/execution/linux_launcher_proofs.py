"""选择 root launcher 的绑定工厂，通过固定独立 probe 复核安装证据与当前调用事实。"""

from __future__ import annotations

import hashlib
import hmac
import re
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import MappingProxyType
from typing import Final

from agent_contracts.deployment.runtime_layout import (
    HOST_CONTROL_SECURE_PATH_V1,
    KNOWLEDGE_BINDING_PROBE_PATH,
    KNOWLEDGE_BUILD_FINALIZATION_TOKENIZER_BINDING_PATH,
    KNOWLEDGE_CANDIDATE_LOCK_PATH,
    KNOWLEDGE_CANONICAL_ROOT_PATH,
    KNOWLEDGE_CONTROL_BINDING_FILE_MODE_V1,
    KNOWLEDGE_KBCTL_CONTEXT_ROOT_PATH,
    KNOWLEDGE_KBCTL_UID_V1,
    KNOWLEDGE_MODEL_ROOT_PATH,
    KNOWLEDGE_SERVICE_GID_V1,
)
from agent_contracts.foundation.strict_json import StrictJsonError, loads_strict_json
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from agent_contracts.observability.failure_location import is_failure_location_record_v1
from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1
from knowledge_base.adapters.embedding_instance import effective_candidate_v1
from knowledge_base.adapters.execution.deployment_paths import PRODUCTION_DEPLOYMENT_PATHS_V1, DeploymentPathsV1
from knowledge_base.adapters.execution.one_shot_docker_drivers import (
    registered_one_shot_docker_drivers_v1,
)
from knowledge_base.adapters.governance.binding_record_verifier import RegisteredBindingProofV1
from knowledge_base.adapters.query.tokenizer_runtime_binding import tokenizer_binding_from_candidate_v1
from knowledge_base.domain.build.build_reuse import file_index_inputs_digest
from knowledge_base.domain.execution.local_launcher import (
    LocalLauncherFailure,
    OneShotDirectTaskTypeV1,
    OneShotProducerTaskTypeV1,
)
from knowledge_base.domain.foundation.content import TokenizerRuntimeBindingV1
from knowledge_base.domain.foundation.version import KnowledgeContractBaselineV1
from knowledge_base.domain.governance.binding_identity import (
    KNOWLEDGE_DOCLING_WORKER_IMAGE_BINDING_ID_V1,
    KNOWLEDGE_DOCLING_WORKER_IMAGE_PROCEDURE_ID_V1,
    KNOWLEDGE_LOCAL_COMMAND_LAUNCHER_BINDING_ID_V1,
    KNOWLEDGE_LOCAL_COMMAND_LAUNCHER_PROCEDURE_ID_V1,
    KNOWLEDGE_PROJECT_SERVICE_IMAGE_BINDING_ID_V1,
    KNOWLEDGE_PROJECT_SERVICE_IMAGE_PROCEDURE_ID_V1,
    BindingEvidenceMismatch,
    binding_candidate_input_digest_v1,
    binding_verifier_identity_v1,
    resolve_binding_object_ref_v1,
)
from knowledge_base.domain.governance.control import InternalDueTaskSetV1, KnowledgeVersionBuildProcessingRequestV1
from knowledge_base.domain.governance.outbox import OutboxTaskTypeV1
from knowledge_base.domain.import_processing.import_operation_identity import IMPORT_OPERATION_DEADLINE_SECONDS_V1
from knowledge_base.ports.local_launcher import OneShotProducerProfileV1

_CANDIDATE_LOCK: Final[Path] = Path(KNOWLEDGE_CANDIDATE_LOCK_PATH)
_BINDING_PROBE_ENTRYPOINT: Final[str] = str(KNOWLEDGE_BINDING_PROBE_PATH)
_LAUNCHER_PROBE_FUNCTION: Final[str] = "probe_knowledge_local_command_launcher"
_IMAGE_PROBE_FUNCTION: Final[str] = "probe_knowledge_project_service_image"
_PARSER_IMAGE_PROBE_FUNCTION: Final[str] = "probe_docling_worker_image"
_DIRECT_WORKER_RESULT_PROFILE_ID: Final[str] = "direct-worker-host-supervision-v1"
_DIRECT_WORKER_CPU_LIMIT: Final[str] = "2"
_DIRECT_WORKER_MEMORY_LIMIT: Final[str] = "4GiB"
_DIRECT_WORKER_PIDS_LIMIT: Final[int] = 256
_DIRECT_WORKER_TMPFS_SIZE_MIB: Final[int] = 256
_MAX_CANDIDATE_BYTES: Final[int] = 1_048_576
_MAX_PROBE_BYTES: Final[int] = 1_048_576
_MAX_PROBE_EXECUTABLE_BYTES: Final[int] = 8_388_608
_PROBE_EXECUTABLE_MODE: Final[int] = 0o750
_PROBE_RESULT_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "schema_version",
        "procedure_id",
        "frozen_input_digest",
        "provider_entrypoint_sha256",
        "source_commit",
        "runner_artifact_digest",
        "procedure_result",
        "inventory_digest",
    }
)


class BindingProbeExecutionFailure(ValueError):
    """固定探针未完成有效响应；不把执行故障解释成缓存或权限变化。"""


@dataclass(frozen=True, slots=True)
class _BindingProbeCommandV1:
    """固定 binding probe 可执行文件的无参数命令。"""

    argv: tuple[str, ...]
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1

    def __post_init__(self) -> None:
        if self.argv != (str(self.deployment_paths.host_path(Path(_BINDING_PROBE_ENTRYPOINT))),):
            raise ValueError("binding probe 命令无效")


def _binding_probe_command_v1(
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> _BindingProbeCommandV1:
    """构造唯一允许的独立 binding probe 命令。"""

    return _BindingProbeCommandV1(
        (str(deployment_paths.host_path(Path(_BINDING_PROBE_ENTRYPOINT))),), deployment_paths,
    )


_LAUNCHER_MINIMUM_EVIDENCE_FIELDS: Final[frozenset[str]] = frozenset(
    {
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
    }
)
_IMAGE_MINIMUM_EVIDENCE_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "base_image_linux_amd64_manifest_digest",
        "containerfile_sha256",
        "dependency_lock_digest",
        "final_linux_amd64_manifest_digest",
        "final_oci_index_digest",
        "source_commit",
        "source_inventory_digest",
    }
)
_PARSER_IMAGE_MINIMUM_EVIDENCE_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "base_image_linux_amd64_manifest_digest",
        "containerfile_sha256",
        "final_linux_amd64_manifest_digest",
        "final_oci_index_digest",
        "model_inventory_digest",
        "offline_build_proof_digest",
        "parser_policy_digest",
        "wheel_inventory_digest",
    }
)


class _CandidateDocumentSnapshotCacheV1:
    """在一个 launcher 组合对象内按完整知识合同基线保存候选快照。"""

    __slots__ = ("_baseline", "_document", "_deployment_paths")

    def __init__(self, deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1) -> None:
        self._deployment_paths = deployment_paths
        self._baseline: KnowledgeContractBaselineV1 | None = None
        self._document: Mapping[str, object] | None = None

    def effective(self, baseline: KnowledgeContractBaselineV1) -> Mapping[str, object]:
        """运行材料只按绑定实例选取，并与启动时核验的索引身份逐次对照。"""
        active = effective_candidate_v1(self.load(baseline), paths=self._deployment_paths)
        if baseline.vector_profile_digest is not None and (
            file_index_inputs_digest(active) != baseline.vector_profile_digest
        ):
            raise ValueError("当前分词或向量配置与运行基线不一致")
        return active

    def load(self, baseline: KnowledgeContractBaselineV1) -> Mapping[str, object]:
        """同一三元基线复用快照；身份变化必须重新稳定读取。"""

        self._deployment_paths.require_unchanged()
        if baseline == self._baseline and self._document is not None:
            return self._document
        document = MappingProxyType(
            dict(_read_candidate_document_v1(baseline, deployment_paths=self._deployment_paths))
        )
        self._baseline = baseline
        self._document = document
        return document


class CandidateLockedLauncherProofsV1:
    """固定选择 launcher、项目镜像与按需 Docling 宿主 proof factory。"""

    def __init__(
        self,
        *,
        probe_runner: Callable[[bytes], tuple[bytes, str]] | None = None,
        deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
    ) -> None:
        """注入可测试的固定 probe 执行边界；生产只使用 root-owned 固定入口。

        参数:
            probe_runner（Callable[[bytes], tuple[bytes, str]] | None）表示仅供测试替换的探针执行边界。
            deployment_paths（DeploymentPathsV1）表示部署方已绑定且与真实 probe 共用的宿主路径。
        """

        self._probe_runner = probe_runner or (
            lambda request: run_binding_probe_v1(request, deployment_paths=deployment_paths)
        )
        self._deployment_paths = deployment_paths
        self._candidate_cache = _CandidateDocumentSnapshotCacheV1(deployment_paths)
        self._paired_project_image: tuple[
            KnowledgeContractBaselineV1, datetime, RegisteredBindingProofV1,
        ] | None = None

    def _candidate_document_for_v1(
        self,
        baseline: KnowledgeContractBaselineV1,
    ) -> Mapping[str, object]:
        """在本次 launcher proof 组合内按完整冻结身份复用候选快照。"""

        return self._candidate_cache.load(baseline)

    def resolve_tokenizer_binding_v1(self, baseline: KnowledgeContractBaselineV1) -> TokenizerRuntimeBindingV1:
        """从同一受信候选快照解析构建分词器，不增加文件读取入口或独立登记。

        参数:
            baseline（KnowledgeContractBaselineV1）表示宿主已选择的唯一合同身份。

        返回:
            TokenizerRuntimeBindingV1: 与该候选的模型、文件、wheel 和挂载逐项相符的绑定。
        """

        try:
            document = self._candidate_cache.effective(baseline)
            return tokenizer_binding_from_candidate_v1(document)
        except (KeyError, TypeError, ValueError):
            raise LocalLauncherFailure("tokenizer_runtime_identity_unavailable") from None

    def resolve_control_tokenizer_binding_v1(self, baseline: KnowledgeContractBaselineV1) -> TokenizerRuntimeBindingV1:
        """核准构建结果采用命令的模型读取权限，并复用候选缓存与分词器解析器。

        参数:
            baseline（KnowledgeContractBaselineV1）表示当前 launcher 已核定的完整候选身份。

        返回:
            TokenizerRuntimeBindingV1: 仅固定构建结果采用命令可读挂载的原分词器绑定。
        """
        document = self._candidate_document_for_v1(baseline)
        _require_internal_maintenance_mount_profiles_v1(document)
        return self.resolve_tokenizer_binding_v1(baseline)

    @property
    def factories(
        self,
    ) -> Mapping[
        str,
        Callable[[KnowledgeContractBaselineV1, datetime], RegisteredBindingProofV1],
    ]:
        """登记本机 launcher 可验证的闭集；调用路径仍按职责惰性选择。

        返回:
            Mapping[str, Callable[[KnowledgeContractBaselineV1, datetime], RegisteredBindingProofV1]]:
                绑定类型到唯一证明工厂的只读映射。
        """

        return {
            KNOWLEDGE_LOCAL_COMMAND_LAUNCHER_BINDING_ID_V1: self.prove_launcher,
            KNOWLEDGE_PROJECT_SERVICE_IMAGE_BINDING_ID_V1: self.prove_project_image,
            KNOWLEDGE_DOCLING_WORKER_IMAGE_BINDING_ID_V1: self.prove_parser_image,
        }

    def prove_launcher(
        self,
        baseline: KnowledgeContractBaselineV1,
        observed_at: datetime,
    ) -> RegisteredBindingProofV1:
        """重绑 launcher candidate 输入，核当前实际权限并只读比较原安装证据。

        参数:
            baseline（KnowledgeContractBaselineV1）表示待证明的知识合同基线。
            observed_at（datetime）限定同次 launcher 核验的组合结果；不刷新原安装记录时间。

        返回:
            RegisteredBindingProofV1: 经当前输入和实际权限复核、与原安装记录一致的绑定证明。
        """

        self._paired_project_image = None
        try:
            document = self._candidate_document_for_v1(baseline)
            _require_internal_maintenance_mount_profiles_v1(document)
            binding = _require_binding_v1(
                document,
                binding_id=KNOWLEDGE_LOCAL_COMMAND_LAUNCHER_BINDING_ID_V1,
                procedure_id=KNOWLEDGE_LOCAL_COMMAND_LAUNCHER_PROCEDURE_ID_V1,
                verification_mode="installation_observation",
                validation_record_ttl_seconds=None,
                minimum_evidence_fields=_LAUNCHER_MINIMUM_EVIDENCE_FIELDS,
                probe_function=_LAUNCHER_PROBE_FUNCTION,
                runner_code="live_environment",
            )
            resolved_input_digest = self._deployment_paths.bind_input_digest(
                _canonical_digest_v1(_launcher_digest_input_v1(document, binding))
            )
            image_binding, image_digest = self._project_image_binding_v1(baseline)
            raw_batch, entrypoint_digest = self._probe_runner(canonical_json_bytes_v1({
                "requests": [
                    _runtime_probe_request_v1(KNOWLEDGE_LOCAL_COMMAND_LAUNCHER_PROCEDURE_ID_V1, resolved_input_digest),
                    _runtime_probe_request_v1(KNOWLEDGE_PROJECT_SERVICE_IMAGE_PROCEDURE_ID_V1, image_digest),
                ],
            }))
            if not isinstance(raw_batch, bytes) or not 0 < len(raw_batch) <= _MAX_PROBE_BYTES:
                raise ValueError("binding probe 输出容量无效")
            batch = _require_mapping_v1(_decode_json_v1(raw_batch), label="binding probe batch")
            results = batch.get("results")
            if (set(batch) != {"results"}
                    or not isinstance(results, list) or len(results) != 2
                    or not hmac.compare_digest(raw_batch, canonical_json_bytes_v1(batch))):
                raise ValueError("binding probe batch 无效")
            launcher_proof = self._run_registered_probe_v1(
                procedure_id=KNOWLEDGE_LOCAL_COMMAND_LAUNCHER_PROCEDURE_ID_V1,
                probe_function=_LAUNCHER_PROBE_FUNCTION,
                resolved_input_digest=resolved_input_digest,
                required_evidence_fields=_required_evidence_fields_v1(binding),
                validation_record_ttl_seconds=None,
                exchange=(canonical_json_bytes_v1(results[0]), entrypoint_digest),
            )
            image_proof = self._run_registered_probe_v1(
                procedure_id=KNOWLEDGE_PROJECT_SERVICE_IMAGE_PROCEDURE_ID_V1,
                probe_function=_IMAGE_PROBE_FUNCTION,
                resolved_input_digest=image_digest,
                required_evidence_fields=_required_evidence_fields_v1(image_binding),
                validation_record_ttl_seconds=None,
                exchange=(canonical_json_bytes_v1(results[1]), entrypoint_digest),
            )
            self._paired_project_image = baseline, observed_at, image_proof
            return launcher_proof
        except LocalLauncherFailure:
            raise
        except (OSError, TypeError, ValueError) as error:
            raise LocalLauncherFailure("launcher_binding_unavailable") from error

    def prove_project_image(
        self,
        baseline: KnowledgeContractBaselineV1,
        observed_at: datetime,
    ) -> RegisteredBindingProofV1:
        """重绑当前输入和探针身份，复用安装阶段完整核验的镜像记录。

        参数:
            baseline（KnowledgeContractBaselineV1）表示待证明的知识合同基线。
            observed_at（datetime）用于一次性领取同次组合的镜像结果；其他观察时刻重新执行核验。

        返回:
            RegisteredBindingProofV1: 经当前输入和探针身份复核、与原镜像安装记录一致的绑定证明。
        """

        paired, self._paired_project_image = self._paired_project_image, None
        try:
            self._deployment_paths.require_unchanged()
            if paired is not None and paired[:2] == (baseline, observed_at):
                return paired[2]
            binding, resolved_input_digest = self._project_image_binding_v1(baseline)
            return self._run_registered_probe_v1(
                procedure_id=KNOWLEDGE_PROJECT_SERVICE_IMAGE_PROCEDURE_ID_V1,
                probe_function=_IMAGE_PROBE_FUNCTION,
                resolved_input_digest=resolved_input_digest,
                required_evidence_fields=_required_evidence_fields_v1(binding),
                validation_record_ttl_seconds=None,
            )
        except LocalLauncherFailure:
            raise
        except (OSError, TypeError, ValueError) as error:
            raise LocalLauncherFailure("launcher_binding_unavailable") from error

    def _project_image_binding_v1(
        self, baseline: KnowledgeContractBaselineV1,
    ) -> tuple[Mapping[str, object], str]:
        """组合及单项核验共享当前候选的项目镜像输入，不复用过去调用的证明。"""
        document = self._candidate_document_for_v1(baseline)
        binding = _require_binding_v1(
            document,
            binding_id=KNOWLEDGE_PROJECT_SERVICE_IMAGE_BINDING_ID_V1,
            procedure_id=KNOWLEDGE_PROJECT_SERVICE_IMAGE_PROCEDURE_ID_V1,
            verification_mode="content_digest",
            validation_record_ttl_seconds=None,
            minimum_evidence_fields=_IMAGE_MINIMUM_EVIDENCE_FIELDS,
            probe_function=_IMAGE_PROBE_FUNCTION,
            runner_code="artifact_build",
        )
        digest = self._deployment_paths.bind_input_digest(
            _canonical_digest_v1(_artifact_image_digest_input_v1(document, binding)),
        )
        return binding, digest

    def prove_parser_image(
        self,
        baseline: KnowledgeContractBaselineV1,
        observed_at: datetime,
    ) -> RegisteredBindingProofV1:
        """在资料导入启动时复核 Docling 安装记录与当前镜像、模型、wheel 和解析策略绑定。

        参数:
            baseline（KnowledgeContractBaselineV1）表示待证明的知识合同基线。
            observed_at（datetime）表示统一工厂协议传入的观察时刻；本方法不消费此值，runtime probe
                只读核对原安装记录，不刷新安装时间。

        返回:
            RegisteredBindingProofV1: 经当前解析制品输入和探针身份复核、与原安装记录一致的绑定证明。
        """

        del observed_at
        try:
            document = self._candidate_document_for_v1(baseline)
            binding = _require_binding_v1(
                document,
                binding_id=KNOWLEDGE_DOCLING_WORKER_IMAGE_BINDING_ID_V1,
                procedure_id=KNOWLEDGE_DOCLING_WORKER_IMAGE_PROCEDURE_ID_V1,
                verification_mode="content_digest",
                validation_record_ttl_seconds=None,
                minimum_evidence_fields=_PARSER_IMAGE_MINIMUM_EVIDENCE_FIELDS,
                probe_function=_PARSER_IMAGE_PROBE_FUNCTION,
                runner_code="artifact_build",
            )
            resolved_input_digest = self._deployment_paths.bind_input_digest(
                _canonical_digest_v1(_artifact_image_digest_input_v1(document, binding))
            )
            return self._run_registered_probe_v1(
                procedure_id=KNOWLEDGE_DOCLING_WORKER_IMAGE_PROCEDURE_ID_V1,
                probe_function=_PARSER_IMAGE_PROBE_FUNCTION,
                resolved_input_digest=resolved_input_digest,
                required_evidence_fields=_required_evidence_fields_v1(binding),
                validation_record_ttl_seconds=None,
            )
        except LocalLauncherFailure:
            raise
        except (OSError, TypeError, ValueError) as error:
            raise LocalLauncherFailure("launcher_binding_unavailable") from error

    def _run_registered_probe_v1(
        self,
        *,
        procedure_id: str,
        probe_function: str,
        resolved_input_digest: str,
        required_evidence_fields: tuple[str, ...],
        validation_record_ttl_seconds: int | None,
        exchange: tuple[bytes, str] | None = None,
    ) -> RegisteredBindingProofV1:
        """执行固定入口并独立验证 typed result 与 verifier 身份。"""

        raw_result, observed_entrypoint_digest = (
            self._probe_runner(canonical_json_bytes_v1(_runtime_probe_request_v1(procedure_id, resolved_input_digest)))
            if exchange is None else exchange
        )
        if not isinstance(raw_result, bytes) or not 0 < len(raw_result) <= _MAX_PROBE_BYTES:
            raise ValueError("binding probe 输出容量无效")
        result = _require_mapping_v1(_decode_json_v1(raw_result), label="binding probe result")
        if (
            set(result) != _PROBE_RESULT_FIELDS
            or type(result.get("schema_version")) is not int
            or result.get("schema_version") != 1
            or result.get("procedure_id") != procedure_id
            or result.get("frozen_input_digest") != resolved_input_digest
            or result.get("provider_entrypoint_sha256") != observed_entrypoint_digest
            or not hmac.compare_digest(raw_result, canonical_json_bytes_v1(result))
        ):
            raise ValueError("binding probe 结果身份无效")
        source_commit = result.get("source_commit")
        if not isinstance(source_commit, str) or re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", source_commit) is None:
            raise ValueError("binding probe source commit 无效")
        runner_artifact_digest = _require_sha256_text_v1(
            result.get("runner_artifact_digest"),
            label="runner_artifact_digest",
        )
        inventory_digest = _require_sha256_text_v1(result.get("inventory_digest"), label="inventory_digest")
        inventory_body = dict(result)
        del inventory_body["inventory_digest"]
        if not hmac.compare_digest(inventory_digest, _digest_v1(canonical_json_bytes_v1(inventory_body))):
            raise ValueError("binding probe inventory digest 无效")
        evidence = _require_mapping_v1(result.get("procedure_result"), label="procedure_result")
        expected_evidence_fields = tuple(sorted(required_evidence_fields))
        if (
            any(not isinstance(item, str) or not item for item in required_evidence_fields)
            or tuple(sorted(evidence)) != expected_evidence_fields
        ):
            raise ValueError("binding probe evidence 字段缺失或包含未登记字段")
        _validate_probe_evidence_v1(evidence)
        verifier_identity_digest = binding_verifier_identity_v1(
            runner_artifact_digest=runner_artifact_digest,
            provider_entrypoint=_BINDING_PROBE_ENTRYPOINT,
            provider_entrypoint_sha256=observed_entrypoint_digest,
            procedure_id=procedure_id,
            probe_function=probe_function,
        )
        return RegisteredBindingProofV1(
            procedure_id=procedure_id,
            resolved_input_digest=resolved_input_digest,
            verifier_identity_digest=verifier_identity_digest,
            evidence=evidence,
            validation_record_ttl_seconds=validation_record_ttl_seconds,
        )


def _runtime_probe_request_v1(procedure_id: str, input_digest: str) -> dict[str, str]:
    """形成同一只读核验的固定请求字段，单项与组合调用不各自拼接协议。"""
    return {
        "procedure_id": procedure_id, "frozen_input_digest": input_digest, "verification_scope": "runtime",
    }


class CandidateLockedOneShotProducerRegistryV1:
    """只从当前冻结候选的任务配置解析已实现的 root-only producer。"""

    def __init__(self, *, deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1) -> None:
        """建立只从当前冻结候选与启动前宿主路径解析一次性任务 profile 的注册表。

        参数:
            deployment_paths（DeploymentPathsV1）表示启动时已经固定的部署路径能力。
        """

        self._candidate_cache = _CandidateDocumentSnapshotCacheV1(deployment_paths)
        self._deployment_paths = deployment_paths

    def resolve(
        self,
        task_type: OneShotProducerTaskTypeV1,
        *,
        baseline: KnowledgeContractBaselineV1,
    ) -> OneShotProducerProfileV1:
        """解析已登记的宿主 producer；未实现的任务代码一律不可调用。

        参数:
            task_type（OneShotProducerTaskTypeV1）表示待解析的一次性任务类型。
            baseline（KnowledgeContractBaselineV1）表示当前知识合同基线。

        返回:
            OneShotProducerProfileV1: 与任务类型和基线精确绑定的生产者 profile。
        """

        if not isinstance(baseline, KnowledgeContractBaselineV1):
            raise LocalLauncherFailure("task_profile_unavailable")
        if task_type is OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER:
            return self._resolve_import_build_worker_v1(baseline)
        if task_type not in {
            OutboxTaskTypeV1.QDRANT_CONTROL,
            OutboxTaskTypeV1.DELETION,
            OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH,
            OutboxTaskTypeV1.RELEASE_EVALUATION,
        }:
            raise LocalLauncherFailure("task_profile_unavailable")
        try:
            document = self._candidate_cache.load(baseline)
            policies = _require_mapping_v1(document.get("fixed_policies"), label="fixed_policies")
            deployment = _require_mapping_v1(policies.get("deployment"), label="deployment")
            profiles = _require_mapping_v1(
                deployment.get("operation_task_profiles"),
                label="operation_task_profiles",
            )
            task_profile = _require_mapping_v1(
                resolve_binding_object_ref_v1(document, "#/fixed_policies/recovery/access_change_publish/task_profile")
                if task_type is OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH
                else resolve_binding_object_ref_v1(
                    document, "#/fixed_policies/version_evaluation/execution/task_profile",
                ) if task_type is OutboxTaskTypeV1.RELEASE_EVALUATION
                else profiles.get(task_type.value),
                label=task_type.value,
            )
            if task_profile.get("task_code") != task_type.value:
                raise ValueError("producer 任务代码不一致")
            driver = registered_one_shot_docker_drivers_v1().get(task_type)
            if driver is None:
                raise ValueError("producer driver 未登记")
            absolute_entrypoint = driver.entrypoint
            evaluation_configuration = None
            if task_type is OutboxTaskTypeV1.RELEASE_EVALUATION:
                from knowledge_base.adapters.evaluation.execution_configuration import (
                    evaluation_installed_configuration_v1,
                )
                from knowledge_base.domain.evaluation.evaluation_target import EvaluationExecutionPurposeV1

                evaluation_configuration = evaluation_installed_configuration_v1(
                    document, self._deployment_paths, EvaluationExecutionPurposeV1.VERSION_EVALUATION,
                )
            _validate_secondary_task_entrypoint_v1(task_type=task_type, task_profile=task_profile)
            if task_type is OutboxTaskTypeV1.DELETION:
                leaves = _require_mapping_v1(task_profile.get("target_profiles"), label="deletion.target_profiles")
                if set(leaves) != {"local", "postgres", "application"}:
                    raise ValueError("deletion profile leaf set")
                secret_file_profiles: dict[str, object] = {
                    "target_profiles": {
                        leaf: _resolve_task_secret_profiles_v1(
                            document=document,
                            task_type=task_type,
                            task_profile=_require_mapping_v1(leaves[leaf], label=leaf),
                        )
                        for leaf in ("local", "postgres", "application")
                    }
                }
            else:
                secret_file_profiles = _resolve_task_secret_profiles_v1(
                    document=document,
                    task_type=task_type,
                    task_profile=task_profile,
                )
            artifact_identity_code = task_profile.get("artifact_binding_id")
            artifact_identity = _resolve_producer_artifact_identity_v1(
                document,
                artifact_identity_code,
            )
            result_contract = _require_mapping_v1(policies.get("task_result"), label="task_result")
            result_profiles = _require_mapping_v1(result_contract.get("profiles"), label="task_result.profiles")
            result_profile_id = task_profile.get("task_result_profile_id")
            if not isinstance(result_profile_id, str) or not result_profile_id:
                raise ValueError("任务结果 profile ID 无效")
            result_profile = _require_mapping_v1(
                result_profiles.get(result_profile_id),
                label=f"task_result.profiles.{result_profile_id}",
            )
            resource_profile = None
            runtime_profile = task_profile
            if task_type is OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH:
                runtime_profile = _require_mapping_v1(task_profile.get("runtime"), label="access_change.runtime")
                if (
                    runtime_profile.get("resource_profile_ref")
                    != "#/fixed_policies/recovery/restic_task_resource_profiles/metadata"
                ):
                    raise ValueError("访问变化任务资源配置引用不一致")
                resource_profile = _require_mapping_v1(
                    resolve_binding_object_ref_v1(
                        document, "#/fixed_policies/recovery/restic_task_resource_profiles/metadata"
                    ),
                    label="restic.metadata",
                )
            runtime = runtime_profile.get("maximum_runtime_seconds")
            if type(runtime) is not int or not 0 < runtime <= 86_400:
                raise ValueError("producer 最长运行时间无效")
            locked_profile = {
                "task_profile": task_profile,
                "producer_artifact_identity": artifact_identity,
                "producer_registry_entry": {
                    "absolute_entrypoint_argv": list(absolute_entrypoint),
                },
                "secret_file_profiles": secret_file_profiles,
                "producer_result_profile": result_profile,
                "runtime_resource_profile": resource_profile,
                **(
                    {"evaluation_configuration": evaluation_configuration}
                    if evaluation_configuration is not None
                    else {}
                ),
            }
            locked_bytes = canonical_json_bytes_v1(locked_profile)
            return OneShotProducerProfileV1(
                task_type=task_type,
                producer_artifact_digest=_canonical_digest_v1(artifact_identity),
                producer_profile_digest=_digest_v1(locked_bytes),
                task_result_profile_id=result_profile_id,
                maximum_runtime_seconds=runtime,
                locked_profile_canonical_bytes=locked_bytes,
            )
        except LocalLauncherFailure:
            raise
        except (OSError, TypeError, ValueError):
            raise LocalLauncherFailure("task_profile_unavailable") from None

    def _resolve_import_build_worker_v1(
        self,
        baseline: KnowledgeContractBaselineV1,
    ) -> OneShotProducerProfileV1:
        """从 service、Secret registry 和两类工作时限形成直接 producer profile。"""

        task_type = OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER
        try:
            document = self._candidate_cache.effective(baseline)
            policies = _require_mapping_v1(document.get("fixed_policies"), label="fixed_policies")
            deployment = _require_mapping_v1(policies.get("deployment"), label="deployment")
            services = _require_mapping_v1(deployment.get("services"), label="deployment.services")
            service = _require_mapping_v1(services.get(task_type.value), label=task_type.value)
            if service.get("artifact_binding_id") != KNOWLEDGE_PROJECT_SERVICE_IMAGE_BINDING_ID_V1:
                raise ValueError("资料处理 worker 制品绑定无效")
            import_policy = _require_mapping_v1(
                policies.get("import_package_processing"),
                label="import_package_processing",
            )
            parent_deadline = _require_mapping_v1(import_policy.get("parent_deadline"), label="parent_deadline")
            maximum_runtime_seconds = parent_deadline.get("seconds")
            if (
                type(maximum_runtime_seconds) is not int
                or maximum_runtime_seconds != IMPORT_OPERATION_DEADLINE_SECONDS_V1
            ):
                raise ValueError("资料处理 worker 时限无效")
            retrieval = _require_mapping_v1(policies.get("retrieval"), label="retrieval")
            qdrant = _require_mapping_v1(retrieval.get("qdrant"), label="retrieval.qdrant")
            writer_authorization = _require_mapping_v1(
                qdrant.get("writer_authorization"),
                label="retrieval.qdrant.writer_authorization",
            )
            attempt_runtime = _require_mapping_v1(
                writer_authorization.get("attempt_runtime_contract"),
                label="retrieval.qdrant.writer_authorization.attempt_runtime_contract",
            )
            if (
                attempt_runtime.get("maximum_runtime_seconds")
                != KnowledgeVersionBuildProcessingRequestV1.MAXIMUM_RUNTIME_SECONDS
                or maximum_runtime_seconds < KnowledgeVersionBuildProcessingRequestV1.MAXIMUM_RUNTIME_SECONDS
            ):
                raise ValueError("索引构建尝试时限与直接 worker 不一致")
            secret_file_profiles = _resolve_task_secret_profiles_v1(
                document=document,
                task_type=task_type,
                task_profile=service,
            )
            artifact_identity = _resolve_producer_artifact_identity_v1(
                document,
                KNOWLEDGE_PROJECT_SERVICE_IMAGE_BINDING_ID_V1,
            )
            driver = registered_one_shot_docker_drivers_v1()[task_type]
            locked_profile = {
                "task_profile": service,
                "producer_artifact_identity": artifact_identity,
                "producer_registry_entry": {
                    "driver_code": driver.driver_code,
                    "absolute_entrypoint_argv": list(driver.entrypoint),
                    "allowed_action_codes": sorted(driver.allowed_action_codes),
                },
                "secret_file_profiles": secret_file_profiles,
                "producer_result_profile": {
                    "profile_id": _DIRECT_WORKER_RESULT_PROFILE_ID,
                    "result_mode": "container_exit_only",
                },
                "runtime_resource_profile": {
                    "cpu_limit": _DIRECT_WORKER_CPU_LIMIT,
                    "memory_limit": _DIRECT_WORKER_MEMORY_LIMIT,
                    "pids_limit": _DIRECT_WORKER_PIDS_LIMIT,
                    "tmpfs_mounts": [
                        {
                            "path": "/tmp",
                            "size_mib": _DIRECT_WORKER_TMPFS_SIZE_MIB,
                            "uid": service.get("uid"),
                            "gid": service.get("gid"),
                            "mode": "0700",
                            "mount_options": ["nodev", "noexec", "nosuid"],
                        }
                    ],
                },
                "runtime": {
                    "uid": service.get("uid"),
                    "gid": service.get("gid"),
                    "maximum_runtime_seconds": maximum_runtime_seconds,
                },
            }
            locked_bytes = canonical_json_bytes_v1(locked_profile)
            return OneShotProducerProfileV1(
                task_type=task_type,
                producer_artifact_digest=_canonical_digest_v1(artifact_identity),
                producer_profile_digest=_digest_v1(locked_bytes),
                task_result_profile_id=_DIRECT_WORKER_RESULT_PROFILE_ID,
                maximum_runtime_seconds=maximum_runtime_seconds,
                locked_profile_canonical_bytes=locked_bytes,
            )
        except LocalLauncherFailure:
            raise
        except (OSError, TypeError, ValueError):
            raise LocalLauncherFailure("task_profile_unavailable") from None


def _validate_secondary_task_entrypoint_v1(
    *,
    task_type: OutboxTaskTypeV1,
    task_profile: Mapping[str, object],
) -> None:
    """核对候选 entrypoint 的固定动作声明；实际 Docker argv 由 producer registry 生成。"""

    if task_type is OutboxTaskTypeV1.DELETION:
        if task_profile.get("entrypoint") != "kb-one-shot-runner-v1 kb-deletion-once":
            raise ValueError("deletion entrypoint 与 producer registry 不一致")
        return
    if task_type is not OutboxTaskTypeV1.QDRANT_CONTROL:
        return
    if task_profile.get("entrypoint") != "kbctl internal qdrant-control-once":
        raise ValueError("Qdrant 控制动作声明与 producer registry 不一致")


def _resolve_task_secret_profiles_v1(
    *,
    document: Mapping[str, object],
    task_type: OneShotProducerTaskTypeV1,
    task_profile: Mapping[str, object],
) -> dict[str, object]:
    """把本任务消费和产出的 Secret 精确条目写入锁定 profile。"""

    policies = _require_mapping_v1(document.get("fixed_policies"), label="fixed_policies")
    registry = _require_mapping_v1(policies.get("secret_files"), label="secret_files")
    entries = _require_mapping_v1(registry.get("entries"), label="secret_files.entries")
    # 候选合同只在任务实际消费或产出文件 Secret 时登记对应字段；缺省即空集，
    # 不能把不产出 Secret 的既有 producer 错判为 profile 不可用。
    consumed = task_profile.get("file_secret_ids", [])
    produced = task_profile.get("produced_secret_ids", [])
    if (
        not isinstance(consumed, list)
        or not isinstance(produced, list)
        or any(not isinstance(item, str) or not item for item in [*consumed, *produced])
        or len(consumed) != len(set(consumed))
        or len(produced) != len(set(produced))
        or set(consumed) & set(produced)
    ):
        raise ValueError("task secret id 集合无效")

    def select(secret_id: str, *, produced_by_task: bool) -> dict[str, object]:
        profile = _require_mapping_v1(entries.get(secret_id), label=f"secret_files.entries.{secret_id}")
        host_path = profile.get("host_path")
        container_path = profile.get("container_path")
        expected_mode = "0444" if secret_id == "sftp_known_hosts" else "0400"
        if (
            not isinstance(host_path, str)
            or not host_path.startswith("/")
            or not isinstance(container_path, str)
            or not container_path.startswith("/")
            or profile.get("host_mode") != expected_mode
            or profile.get("container_mode") != expected_mode
        ):
            raise ValueError("task secret path 或 mode 无效")
        if produced_by_task:
            if (
                profile.get("storage_class") != "operation_scoped_tmpfs"
                or profile.get("producer_service_code") != task_type.value
                or profile.get("scope_field") not in {"operation_ref", "attempt_ref", "backup_set_ref"}
                or profile.get("persistence_forbidden") is not True
            ):
                raise ValueError("task produced secret 合同无效")
        else:
            consumers = profile.get("consumers")
            if not isinstance(consumers, list) or task_type.value not in consumers:
                raise ValueError("task consumed secret 合同无效")
        return dict(profile)

    return {
        "operation_scoped_tmpfs": _require_mapping_v1(
            registry.get("operation_scoped_tmpfs"),
            label="secret_files.operation_scoped_tmpfs",
        ),
        "runtime_token_handoff": _require_mapping_v1(
            registry.get("runtime_token_handoff"),
            label="secret_files.runtime_token_handoff",
        ),
        "consumer_profiles": _require_mapping_v1(
            registry.get("consumer_profiles"),
            label="secret_files.consumer_profiles",
        ),
        "consumed": {secret_id: select(secret_id, produced_by_task=False) for secret_id in consumed},
        "produced": {secret_id: select(secret_id, produced_by_task=True) for secret_id in produced},
    }


def run_binding_probe_v1(
    request: bytes, *, deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
    timeout_seconds: int = 120,
) -> tuple[bytes, str]:
    """安装器与 launcher 共用已核路径的 probe；入口双向核验，输出读取共用 1 MiB 上限。

    参数:
        request（bytes）表示调用方按已核合同生成的探针请求。
        deployment_paths（DeploymentPathsV1）表示所属实例的受管路径。
        timeout_seconds（int）表示该调用阶段既有的执行预算，安装阶段保持 30 秒。
    返回:
        tuple[bytes, str]: 成功响应字节与调用前后未变的入口摘要。
    """

    from knowledge_base.adapters.execution.launcher_host_observation import communicate_host_process_v1

    entrypoint = deployment_paths.host_path(Path(_BINDING_PROBE_ENTRYPOINT))
    before = read_trusted_root_regular_v1(
        entrypoint,
        mode=_PROBE_EXECUTABLE_MODE,
        maximum_bytes=_MAX_PROBE_EXECUTABLE_BYTES,
    )
    before_digest = _digest_v1(before)
    command = _binding_probe_command_v1(deployment_paths)
    try:
        with subprocess.Popen(
            command.argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd="/",
            env={
                "LANG": "C.UTF-8",
                "LC_ALL": "C.UTF-8",
                "PATH": HOST_CONTROL_SECURE_PATH_V1,
                "TZ": "UTC",
            },
        ) as process:
            completed = communicate_host_process_v1(
                process, input_bytes=request, timeout_seconds=timeout_seconds, maximum_output_bytes=_MAX_PROBE_BYTES,
            )
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise BindingProbeExecutionFailure("binding_probe_execution_failed") from error
    after = read_trusted_root_regular_v1(
        entrypoint,
        mode=_PROBE_EXECUTABLE_MODE,
        maximum_bytes=_MAX_PROBE_EXECUTABLE_BYTES,
    )
    if not hmac.compare_digest(before_digest, _digest_v1(after)):
        raise BindingProbeExecutionFailure("binding_probe_identity_changed")
    if completed.returncode == 78 and completed.stdout == b"" and 0 < len(completed.stderr) <= 4096:
        try:
            diagnostic = loads_strict_json(completed.stderr.decode("utf-8"))
        except (UnicodeError, ValueError):
            diagnostic = None
        if is_failure_location_record_v1(diagnostic) and isinstance(diagnostic, dict):
            causes = diagnostic["causes"]
            if any(item["exception_type"] == "BindingEvidenceMismatch" for item in causes):
                raise BindingEvidenceMismatch("binding_evidence_mismatch")
    if (
        completed.returncode != 0 or completed.stderr
        or not isinstance(completed.stdout, bytes)
        or not 0 < len(completed.stdout) <= _MAX_PROBE_BYTES
    ):
        raise BindingProbeExecutionFailure("binding_probe_response_invalid")
    return completed.stdout, before_digest


def _required_evidence_fields_v1(binding: Mapping[str, object]) -> tuple[str, ...]:
    """把已验证 binding 的证据字段收窄为稳定字符串元组。"""

    value = binding.get("required_evidence_fields")
    if not isinstance(value, list):
        raise ValueError("binding required_evidence_fields 不是数组")
    fields: list[str] = []
    for field_name in value:
        if not isinstance(field_name, str) or not field_name:
            raise ValueError("binding required_evidence_fields 含无效字段")
        fields.append(field_name)
    return tuple(fields)


def _validate_probe_evidence_v1(evidence: Mapping[str, object]) -> None:
    """拒绝 probe 以路径、任意对象或非 SHA 摘要冒充证据。"""

    for field_name, value in evidence.items():
        if field_name.endswith("digest") or field_name.endswith("_sha256"):
            _require_sha256_text_v1(value, label=field_name)
        elif field_name == "source_commit":
            if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", value) is None:
                raise ValueError("source_commit 无效")
        elif not isinstance(value, bool | int | str) or isinstance(value, str) and not value:
            raise ValueError(f"{field_name} 不是允许的标量证据")


def _require_sha256_text_v1(value: object, *, label: str) -> str:
    """读取小写 SHA-256 文本。"""

    if not isinstance(value, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", value) is None:
        raise ValueError(f"{label} 不是 SHA-256")
    return value


def _read_candidate_document_v1(
    baseline: KnowledgeContractBaselineV1,
    *,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> Mapping[str, object]:
    """稳定读取 candidate-lock，并与 resolver 的 exact-bytes 摘要重绑。"""

    if not isinstance(baseline, KnowledgeContractBaselineV1):
        raise ValueError("baseline 类型无效")
    path = deployment_paths.host_path(_CANDIDATE_LOCK)
    if deployment_paths.approved_root is None:
        raw = read_trusted_root_regular_v1(path, mode=0o444, maximum_bytes=_MAX_CANDIDATE_BYTES)
    else:
        raw = read_trusted_root_regular_v1(
            path, mode=0o444, maximum_bytes=_MAX_CANDIDATE_BYTES, approved_root=deployment_paths.approved_root,
        )
    if not hmac.compare_digest(_digest_v1(raw), baseline.candidate_lock_digest):
        raise ValueError("candidate-lock 在基线解析后值不一致")
    document = _require_mapping_v1(
        _decode_json_v1(raw),
        label="candidate-lock",
    )
    if document.get("document_version") != baseline.document_version:
        raise ValueError("candidate-lock 版本与基线不一致")
    return document


def _resolve_producer_artifact_identity_v1(
    document: Mapping[str, object],
    identity_code: object,
) -> Mapping[str, object]:
    """把 component ID 解析到完整 OCI 身份；binding ID 保留受管引用而不伪造摘要。"""

    if not isinstance(identity_code, str) or not identity_code:
        raise ValueError("producer artifact identity 无效")
    components = _require_mapping_v1(document.get("components"), label="components")
    if identity_code in components:
        component = _require_mapping_v1(components.get(identity_code), label=identity_code)
        artifact = _require_mapping_v1(component.get("artifact"), label=f"{identity_code}.artifact")
        if (
            artifact.get("kind") != "oci_image"
            or not isinstance(artifact.get("reference"), str)
            or not isinstance(artifact.get("linux_amd64_manifest_digest"), str)
        ):
            raise ValueError("producer component 不是锁定 OCI image")
        return {
            "identity_kind": "component",
            "identity_code": identity_code,
            "artifact": artifact,
        }
    bindings = _require_mapping_v1(document.get("derived_bindings"), label="derived_bindings")
    binding = _require_mapping_v1(bindings.get(identity_code), label=identity_code)
    if binding.get("binding_id") != identity_code:
        raise ValueError("producer binding identity 值不一致")
    return {
        "identity_kind": "derived_binding",
        "identity_code": identity_code,
        "binding_contract": binding,
    }


def _require_binding_v1(
    document: Mapping[str, object],
    *,
    binding_id: str,
    procedure_id: str,
    verification_mode: str,
    validation_record_ttl_seconds: int | None,
    minimum_evidence_fields: frozenset[str],
    probe_function: str,
    runner_code: str,
) -> Mapping[str, object]:
    """核对 binding、固定 probe 入口与 procedure profile 没有换绑。"""

    bindings = _require_mapping_v1(document.get("derived_bindings"), label="derived_bindings")
    binding = _require_mapping_v1(bindings.get(binding_id), label=binding_id)
    evidence_fields = binding.get("required_evidence_fields")
    if (
        not isinstance(evidence_fields, list)
        or evidence_fields != sorted(set(evidence_fields))
        or any(not isinstance(item, str) or not item for item in evidence_fields)
        or not minimum_evidence_fields.issubset(evidence_fields)
    ):
        raise ValueError("required_evidence_fields 值不一致")
    if (
        binding.get("binding_id") != binding_id
        or binding.get("procedure_id") != procedure_id
        or binding.get("verification_mode") != verification_mode
        or binding.get("verification_record_ttl_seconds") != validation_record_ttl_seconds
    ):
        raise ValueError("binding profile 值不一致")
    policies = _require_mapping_v1(document.get("fixed_policies"), label="fixed_policies")
    registry = _require_mapping_v1(
        policies.get("binding_probe_registry"),
        label="binding_probe_registry",
    )
    if (
        registry.get("entrypoint") != _BINDING_PROBE_ENTRYPOINT
        or registry.get("verifier_identity_digest_code")
        != "sha256_rfc8785_runner_artifact_identity_entrypoint_procedure_id_probe_function"
    ):
        raise ValueError("binding probe registry 值不一致")
    profiles = _require_mapping_v1(registry.get("procedure_profiles"), label="procedure_profiles")
    profile = _require_mapping_v1(profiles.get(procedure_id), label=procedure_id)
    if profile != {"probe_function": probe_function, "runner_code": runner_code}:
        raise ValueError("probe profile 值不一致")
    return binding


def _require_internal_maintenance_mount_profiles_v1(document: Mapping[str, object]) -> None:
    """核对三个内部命令的封闭权限叶，只有构建最终采用者能够读取规范正文。"""

    from knowledge_base.adapters.execution.knowledge_service_endpoints_runtime import (
        CONTROL_SERVICE_ENDPOINTS_BINDING_PROFILE_V1,
    )

    binding_ref = "#/fixed_policies/local_command_access/service_endpoints_binding"
    binding = _require_mapping_v1(resolve_binding_object_ref_v1(document, binding_ref), label=binding_ref)
    if (
        resolve_binding_object_ref_v1(
            document, "#/fixed_policies/deployment/services/kbctl/service_endpoints_binding_ref"
        )
        != binding_ref
        or canonical_json_bytes_v1(binding) != canonical_json_bytes_v1(CONTROL_SERVICE_ENDPOINTS_BINDING_PROFILE_V1)
    ):
        raise ValueError("控制端点只读绑定与冻结 profile 不一致")
    profile = resolve_binding_object_ref_v1(
        document, "#/fixed_policies/deployment/services/kbctl/mount_profiles/internal_maintenance"
    )
    leaves: dict[str, object] = {}
    for key, command in (
        ("run_due", "run-due"),
        ("import_processing", "process-import-package"),
        ("knowledge_build_finalization", "process-knowledge-version-build"),
    ):
        leaf: dict[str, object] = {
            "command_code": command,
            "content_volume_mounts": [],
            "read_write_mounts": [],
            "allowed_flow_codes": ["kbctl->kb-postgres:5432:control"],
            "file_secret_ids": ["postgres_control_service_credentials"],
            "external_security_credential_input_forbidden": True,
            "schedule_source": "database_due_rows",
        }
        if key == "run_due":
            leaf["allowed_task_codes"] = [item.value for item in InternalDueTaskSetV1]
        elif key == "knowledge_build_finalization":
            # 比对原合同中声明的挂载。实际运行时绑定另由已核验的实例和索引身份确定。
            tokenizer = tokenizer_binding_from_candidate_v1(document)
            leaf["content_volume_mounts"] = [
                {
                    "host_source": str(KNOWLEDGE_CANONICAL_ROOT_PATH),
                    "container_target": str(KNOWLEDGE_CANONICAL_ROOT_PATH),
                    "read_only": True,
                },
                {
                    "host_source": str(
                        KNOWLEDGE_MODEL_ROOT_PATH / tokenizer.identity.component_id / tokenizer.identity.revision
                    ),
                    "container_target": tokenizer.container_root,
                    "read_only": True,
                },
            ]
            leaf["runtime_binding_mounts"] = [{
                "host_source": str(
                    KNOWLEDGE_KBCTL_CONTEXT_ROOT_PATH
                    / "<invocation_ref>"
                    / KNOWLEDGE_BUILD_FINALIZATION_TOKENIZER_BINDING_PATH.name
                ),
                "container_target": str(KNOWLEDGE_BUILD_FINALIZATION_TOKENIZER_BINDING_PATH),
                "read_only": True,
                "owner_uid": KNOWLEDGE_KBCTL_UID_V1,
                "owner_gid": KNOWLEDGE_SERVICE_GID_V1,
                "mode": f"{KNOWLEDGE_CONTROL_BINDING_FILE_MODE_V1:04o}",
                "context_binding_code": "sha256_complete_launcher_context_canonical_bytes",
                "cleanup_code": "same_invocation_context_directory_exact_file",
            }]
        leaves[key] = leaf
    if profile != {
        "command_family_code": "internal_maintenance",
        "intent_selector_code": "exact_registered_internal_command_code_fail_closed",
        "intent_bindings": leaves,
    }:
        raise ValueError("内部命令正文挂载权限与冻结 profile 不一致")


def _launcher_digest_input_v1(
    document: Mapping[str, object],
    binding: Mapping[str, object],
) -> Mapping[str, object]:
    """只规范化 launcher 登记的 local_command_access 与 target_platform 输入。"""

    refs = binding.get("input_identity_refs")
    expected_refs = ["#/fixed_policies/local_command_access", "#/target_platform"]
    if refs != expected_refs:
        raise ValueError("launcher input refs 值不一致")
    policies = _require_mapping_v1(document.get("fixed_policies"), label="fixed_policies")
    return {
        "local_command_access": _require_mapping_v1(
            policies.get("local_command_access"),
            label="local_command_access",
        ),
        "target_platform": _require_mapping_v1(
            document.get("target_platform"),
            label="target_platform",
        ),
    }


def _artifact_image_digest_input_v1(
    document: Mapping[str, object],
    binding: Mapping[str, object],
) -> Mapping[str, object]:
    """规范化制品镜像 build_inputs 与每个 candidate identity ref 当前值。"""

    build_inputs = _require_mapping_v1(binding.get("build_inputs"), label="build_inputs")
    raw_refs = binding.get("input_identity_refs")
    if (
        not isinstance(raw_refs, list)
        or not raw_refs
        or any(not isinstance(item, str) for item in raw_refs)
        or raw_refs != sorted(set(raw_refs))
    ):
        raise ValueError("制品镜像 input refs 无效")
    resolved: list[object] = []
    for item in raw_refs:
        if not isinstance(item, str):
            raise ValueError("制品镜像 input ref 类型无效")
        resolved.append({"identity_ref": item, "value": resolve_binding_object_ref_v1(document, item)})
    return {
        "build_inputs": build_inputs,
        "input_identity_refs": resolved,
    }


def _decode_json_v1(raw: bytes) -> object:
    """在字节入口严格解码 UTF-8，并将严格 JSON 失败映射为本边界异常。"""

    try:
        return loads_strict_json(raw.decode("utf-8", errors="strict"))
    except (UnicodeError, StrictJsonError):
        raise ValueError("JSON 无效") from None


def _require_mapping_v1(value: object, *, label: str) -> Mapping[str, object]:
    """要求 JSON 对象且所有键均为非空字符串。"""

    if not isinstance(value, Mapping) or any(not isinstance(key, str) or not key for key in value):
        raise ValueError(f"{label} 不是有效对象")
    return value


def _canonical_digest_v1(value: Mapping[str, object]) -> str:
    """返回候选 JSON 值确定性规范固定字段集的 SHA-256 文本。"""

    try:
        return binding_candidate_input_digest_v1(value)
    except (TypeError, ValueError):
        raise ValueError("binding 输入固定字段集无法规范化") from None


def _digest_v1(value: bytes) -> str:
    """返回 exact bytes 的 SHA-256 文本。"""

    return "sha256:" + hashlib.sha256(value).hexdigest()


__all__ = [
    "CandidateLockedLauncherProofsV1",
    "CandidateLockedOneShotProducerRegistryV1",
]
