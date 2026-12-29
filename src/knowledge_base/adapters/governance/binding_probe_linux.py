"""`kb-binding-probe` 的固定 Linux 取证、构建验证记录重验与原子发布。"""

from __future__ import annotations

import fcntl
import grp
import hashlib
import hmac
import os
import pwd
import re
import stat
import subprocess
from collections.abc import Mapping
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Final, NoReturn

from agent_contracts.deployment.managed_sudo import render_managed_sudo_rules_v1
from agent_contracts.deployment.oci import (
    ContainerImageIdentityError,
    ContainerImageIdentityFailureCodeV1,
    LinuxAmd64OciLockV1,
    verify_oci_index_v1,
    verify_oci_manifest_v1,
)
from agent_contracts.deployment.runtime_layout import (
    HOST_CONTROL_SECURE_PATH_V1,
    HOST_DOCKER_EXECUTABLE_PATH,
    HOST_SETPRIV_EXECUTABLE_PATH,
    HOST_VISUDO_EXECUTABLE_PATH,
    KNOWLEDGE_BINDING_PROBE_PATH,
    KNOWLEDGE_BINDING_RECORD_ROOT_PATH,
    KNOWLEDGE_CANDIDATE_LOCK_PATH,
    KNOWLEDGE_DOCLING_RUNTIME_VERIFICATION_RECORD_PATH,
    KNOWLEDGE_EVALUATION_POLICY_PATH,
    KNOWLEDGE_KBCTL_LAUNCH_PATH,
    KNOWLEDGE_KBCTL_SUDOERS_PATH,
    KNOWLEDGE_MAINTENANCE_ACCOUNT_NAME_V1,
    KNOWLEDGE_MAINTENANCE_UID_V1,
    KNOWLEDGE_MANAGED_UNIT_PREFIX_V1,
    KNOWLEDGE_OPERATOR_GROUP_NAME_V1,
    KNOWLEDGE_SERVICE_GID_V1,
    KNOWLEDGE_SERVICE_GROUP_NAME_V1,
    KNOWLEDGE_STATE_ROOT_PATH,
    SYSTEMD_UNIT_ROOT_PATH,
)
from agent_contracts.foundation.strict_json import StrictJsonError, loads_strict_json
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from host_filesystem.trusted_posix_path import (
    ApprovedIsolatedRootV1,
    digest_trusted_root_executable_v1,
    open_trusted_root_parent_v1,
    read_trusted_root_regular_v1,
    verify_trusted_root_directory_v1,
)
from knowledge_base.adapters.execution.deployment_paths import PRODUCTION_DEPLOYMENT_PATHS_V1, DeploymentPathsV1
from knowledge_base.adapters.execution.launcher_host_observation import (
    HostProbeCommandV1,
    observe_loaded_control_units_v1,
    observe_managed_authorizations_v1,
    read_host_query_v1,
    require_docker_socket_inaccessible_v1,
)
from knowledge_base.adapters.execution.launcher_host_observation import (
    installation_maintenance_probe_command_v1 as _setpriv_command_v1,
)
from knowledge_base.adapters.execution.launcher_host_observation import (
    installation_visudo_command_v1 as _visudo_command_v1,
)
from knowledge_base.adapters.filesystem.backend_binding_files import (
    read_application_reader_uid_v1,
    require_backend_binding_acl_v1,
    set_backend_record_acl_v1,
)
from knowledge_base.adapters.filesystem.version_baseline import (
    KnowledgeContractBaselineResolverV1,
    read_runtime_version_baseline_record_v1,
)
from knowledge_base.adapters.governance.binding_probe_contract import (
    BindingProbeFailure,
    BindingProcedureObservationV1,
    BindingValidationRecordPublicationV1,
)
from knowledge_base.domain.build.build_broker import IMPORT_BUILD_WORKER_GID_V1, IMPORT_BUILD_WORKER_UID_V1
from knowledge_base.domain.governance.control import InternalDueTaskSetV1
from knowledge_base.domain.import_processing.document_parser import DOCUMENT_PARSER_GID_V1, DOCUMENT_PARSER_UID_V1

if TYPE_CHECKING:
    from knowledge_base.domain.foundation.version import KnowledgeContractBaselineV1
    from knowledge_base.evaluation.execution_input import CalibrationSelectionV1

_ENTRYPOINT: Final[Path] = Path(KNOWLEDGE_BINDING_PROBE_PATH)
_CANDIDATE_LOCK: Final[Path] = Path(KNOWLEDGE_CANDIDATE_LOCK_PATH)
_BINDING_RECORD_ROOT: Final[Path] = Path(KNOWLEDGE_BINDING_RECORD_ROOT_PATH)
_EVALUATION_POLICY: Final[Path] = Path(KNOWLEDGE_EVALUATION_POLICY_PATH)
_BACKEND_READABLE_BINDINGS: Final[frozenset[str]] = frozenset({
    "knowledge-project-service-image-digest",
    "first-release-sufficiency-thresholds",
})
_BUILD_VERIFICATION_ROOT: Final[Path] = Path(KNOWLEDGE_STATE_ROOT_PATH / "image-build-verification-records")
_PROJECT_BUILD_VERIFICATION_RECORD: Final[Path] = _BUILD_VERIFICATION_ROOT / "project-service-image.json"
_DOCLING_BUILD_VERIFICATION_RECORD: Final[Path] = _BUILD_VERIFICATION_ROOT / "docling-worker-image.json"
_DOCLING_RUNTIME_CHECK: Final[Path] = Path(KNOWLEDGE_DOCLING_RUNTIME_VERIFICATION_RECORD_PATH)
_BUILD_INPUT_MANIFEST_RECORD: Final[Path] = _BUILD_VERIFICATION_ROOT / "build-input-manifest.json"
_BUILD_INPUT_ROOT: Final[Path] = Path(KNOWLEDGE_STATE_ROOT_PATH / "build-inputs/project-service")
_PROJECT_OCI_LAYOUT_ROOT: Final[Path] = Path(KNOWLEDGE_STATE_ROOT_PATH / "oci/project-service")
_DOCLING_OCI_LAYOUT_ROOT: Final[Path] = Path(KNOWLEDGE_STATE_ROOT_PATH / "oci/docling-worker")
_LAUNCHER: Final[Path] = Path(KNOWLEDGE_KBCTL_LAUNCH_PATH)
_SUDOERS: Final[Path] = Path(KNOWLEDGE_KBCTL_SUDOERS_PATH)
_MAINTENANCE_UNIT_CODE: Final[str] = InternalDueTaskSetV1.QDRANT_CONTROL.unit_code
_SERVICE_UNIT: Final[Path] = Path(SYSTEMD_UNIT_ROOT_PATH / (
    KNOWLEDGE_MANAGED_UNIT_PREFIX_V1 + _MAINTENANCE_UNIT_CODE + ".service"
))
_TIMER_UNIT: Final[Path] = _SERVICE_UNIT.with_suffix(".timer")
_VISUDO: Final[Path] = Path(HOST_VISUDO_EXECUTABLE_PATH)
_SETPRIV: Final[Path] = Path(HOST_SETPRIV_EXECUTABLE_PATH)
_DOCKER_CLIENT: Final[Path] = Path(HOST_DOCKER_EXECUTABLE_PATH)

_ENTRYPOINT_MODE: Final[int] = 0o750
_CANDIDATE_MODE: Final[int] = 0o444
_BINDING_RECORD_MODE: Final[int] = 0o440
_BINDING_RECORD_ROOT_MODE: Final[int] = 0o750
_BUILD_VERIFICATION_RECORD_MODE: Final[int] = 0o440
_BUILD_INPUT_FILE_MODE: Final[int] = 0o444
_LAUNCHER_MODE: Final[int] = 0o750
_SUDOERS_MODE: Final[int] = 0o440
_UNIT_MODE: Final[int] = 0o644
_MAX_ENTRYPOINT_BYTES: Final[int] = 8_388_608
_MAX_CANDIDATE_BYTES: Final[int] = 1_048_576
_MAX_LAUNCHER_BYTES: Final[int] = 16_777_216
_MAX_POLICY_FILE_BYTES: Final[int] = 1_048_576
_MAX_BINDING_RECORD_BYTES: Final[int] = 1_048_576
_MAX_BUILD_VERIFICATION_RECORD_BYTES: Final[int] = 1_048_576
_MAX_BUILD_INPUT_FILE_BYTES: Final[int] = 33_554_432
_MAX_BUILD_INPUT_FILES: Final[int] = 50_000
_MAX_TOOL_BYTES: Final[int] = 268_435_456
_MAX_OCI_JSON_BYTES: Final[int] = 16_777_216
_MAX_OCI_BLOB_BYTES: Final[int] = 8_589_934_592
_MAX_BUILD_INPUT_TOTAL_BYTES: Final[int] = 17_179_869_184
_READ_CHUNK_BYTES: Final[int] = 65_536

_MAINTENANCE_ACCOUNT: Final[str] = KNOWLEDGE_MAINTENANCE_ACCOUNT_NAME_V1
_MAINTENANCE_UID: Final[int] = KNOWLEDGE_MAINTENANCE_UID_V1
_SERVICE_GROUP: Final[str] = KNOWLEDGE_SERVICE_GROUP_NAME_V1
_SERVICE_GID: Final[int] = KNOWLEDGE_SERVICE_GID_V1
_OPERATOR_GROUP: Final[str] = KNOWLEDGE_OPERATOR_GROUP_NAME_V1
_MAINTENANCE_ARGV: Final[tuple[str, ...]] = (
    str(_LAUNCHER),
    *InternalDueTaskSetV1.QDRANT_CONTROL.arguments,
)


_LOCKED_SOURCE_PATTERNS: Final[tuple[str, ...]] = (
    "scripts/knowledge_base/**",
    "scripts/operations/**",
    "src/**",
    "start.py",
)
_LOCKED_DEPENDENCY_PATHS: Final[tuple[str, ...]] = (
    "deploy/system-packages.lock.json",
    "pyproject.toml",
    "uv.lock",
)
_LOCKED_INTERNAL_MODULE_CODES: Final[tuple[str, ...]] = (
    "database_migration",
    "linux_controlled_cli",
    "file_format_classifier",
    "numeric_fact_extractor",
    "content_safety_rule_compiler",
    "restore_workflow",
    "version_evaluation_runner",
)
_LOCKED_PROJECT_CONTAINERFILE: Final[str] = "deploy/knowledge_base/Dockerfile.project-service"
_LOCKED_DOCLING_CONTAINERFILE: Final[str] = "deploy/knowledge_base/Dockerfile.docling-worker"
_LOCKED_DOCLING_WHEEL_INVENTORY: Final[str] = "build-inputs/docling-wheel-inventory.json"
_LOCKED_DOCLING_MODEL_INVENTORY: Final[str] = "build-inputs/docling-model-inventory.json"
_LOCKED_DOCLING_WHEEL_ROOT: Final[str] = "build-inputs/docling-wheelhouse"
_LOCKED_DOCLING_MODEL_ROOT: Final[str] = "build-inputs/docling-models"
_SHA256_TEXT: Final[re.Pattern[str]] = re.compile(r"sha256:[0-9a-f]{64}")
_SHA256_HEX: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{64}")
_CONTAINER_ID: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{64}")
_VERIFICATION_REF: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{32}")
# buildx 指定目标平台，OCI 和实际镜像另行核对 linux/amd64。单阶段 FROM 只接受锁定的引用和摘要。
_LOCKED_FROM_LINE: Final[re.Pattern[str]] = re.compile(
    r"FROM (?P<reference>[a-z0-9][a-z0-9._/:\-]*)@(?P<digest>sha256:[0-9a-f]{64})"
)
_SAFE_BINDING_ID: Final[re.Pattern[str]] = re.compile(r"[a-z][a-z0-9-]{0,95}")
_PROJECT_BUILD_VERIFICATION_RECORD_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "schema_version",
        "frozen_input_digest",
        "source_commit",
        "base_image_linux_amd64_manifest_digest",
        "containerfile_sha256",
        "dependency_lock_digest",
        "final_linux_amd64_manifest_digest",
        "final_oci_index_digest",
        "source_inventory_digest",
        "record_digest",
    }
)
_DOCLING_BUILD_VERIFICATION_RECORD_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "schema_version",
        "frozen_input_digest",
        "base_image_linux_amd64_manifest_digest",
        "containerfile_sha256",
        "final_linux_amd64_manifest_digest",
        "final_oci_index_digest",
        "model_inventory_digest",
        "offline_build_proof_digest",
        "parser_policy_digest",
        "wheel_inventory_digest",
        "record_digest",
    }
)
_BUILD_INPUT_MANIFEST_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "schema_version",
        "candidate_lock_digest",
        "version_manifest_digest",
        "source_commit",
        "source_inventory_digest",
        "dependency_lock_digest",
        "project_build_tool_identity_digest",
        "project_locked_requirements_sha256",
        "project_runtime_wheel_sha256",
        "docling_wheel_inventory_digest",
        "docling_model_inventory_digest",
        "context_file_inventory",
        "record_digest",
    }
)


class LinuxBindingProbeHostV1:
    """仅使用固定 root 路径和固定命令的生产 binding probe 宿主端口。"""

    def __init__(self, *, deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1) -> None:
        """绑定启动前批准的宿主路径；不放宽任何实际 probe 事实。

        参数:
            deployment_paths（DeploymentPathsV1）表示部署持有的活目录能力；
                默认生产仅在构造器签名明确允许时使用，隔离值必须保持批准根身份。
        """

        self._deployment_paths = deployment_paths

    @property
    def deployment_paths(self) -> DeploymentPathsV1:
        """供入口核对同一预先绑定对象，不接收运行请求修改。

        返回:
            DeploymentPathsV1: 本宿主实例持有的同一部署路径能力，不新建或扩大批准根。
        """

        return self._deployment_paths

    def resolve_baseline(self) -> KnowledgeContractBaselineV1:
        """重算两份知识合同文件，并核对同字节运行提取结果。

        两份文件为 candidate-lock.json、SHA256SUMS.txt。

        返回:
            KnowledgeContractBaselineV1: 与运行提取记录逐字段一致的知识合同基线。
        """

        resolved = KnowledgeContractBaselineResolverV1(deployment_paths=self._deployment_paths).resolve()
        published_baseline = read_runtime_version_baseline_record_v1(deployment_paths=self._deployment_paths)
        if resolved.runtime_bytes != published_baseline.runtime_bytes:
            raise BindingProbeFailure("candidate-lock.json、SHA256SUMS.txt 与运行提取结果不一致")
        return resolved

    def read_candidate_lock(self) -> bytes:
        """从 candidate-lock 逐级核对到根目录后稳定读取文件。

        返回:
            bytes: 祖先、owner、mode 与容量均通过核对的候选锁原始字节。
        """

        return _read_deployment_regular_v1(
            _CANDIDATE_LOCK,
            mode=_CANDIDATE_MODE,
            maximum_bytes=_MAX_CANDIDATE_BYTES,
            deployment_paths=self._deployment_paths,
        )

    def read_provider_entrypoint_digest(self) -> str:
        """独立流式复核 provider 文件及 `/usr/local/libexec/lyraflock-kb` 全祖先。

        返回:
            str: 当前 root-owned provider 入口完整字节的 SHA-256 文本。
        """

        payload = _read_deployment_regular_v1(
            _ENTRYPOINT,
            mode=_ENTRYPOINT_MODE,
            maximum_bytes=_MAX_ENTRYPOINT_BYTES,
            deployment_paths=self._deployment_paths,
        )
        return _digest_v1(payload)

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
        """验证安装依赖、实际授权和已加载单元；安装用途另执行语法及负向进程探针。

        参数:
            launcher_contract（Mapping[str, object]）表示候选锁登记的 launcher 主机合同。
            image_build_inputs（Mapping[str, object]）表示项目镜像冻结构建输入。
            image_frozen_input_digest（str）表示项目镜像输入集合的登记摘要。
            source_commit（str）表示本次 probe 制品内嵌的发布提交。
            expected_launcher_digest（str）表示同次发布构建所得 launcher 摘要。
            candidate_lock_digest（str）表示当前候选锁的稳定摘要。
            version_manifest_digest（str）表示当前冻结版本清单的稳定摘要。
            installed_project_image（Mapping[str, object] | None）表示编排端已验证的同次安装镜像证据。
            runtime_check（bool）表示只观察当前事实，不重复执行安装负向探针。

        返回:
            BindingProcedureObservationV1: launcher、宿主权限和运行镜像联合核对后的证据。
        """

        _validate_launcher_contract_v1(launcher_contract)
        if installed_project_image is None:
            raise BindingProbeFailure("launcher 核验需要同次已核项目镜像记录")
        image = installed_project_image
        launcher_bytes = _read_deployment_regular_v1(
            _LAUNCHER,
            mode=_LAUNCHER_MODE,
            maximum_bytes=_MAX_LAUNCHER_BYTES,
            deployment_paths=self._deployment_paths,
        )
        launcher_digest = _digest_v1(launcher_bytes)
        if not hmac.compare_digest(launcher_digest, expected_launcher_digest):
            raise BindingProbeFailure("已安装 launcher 不等于同次 release 构建制品")
        sudoers_bytes = _read_deployment_regular_v1(
            _SUDOERS,
            mode=_SUDOERS_MODE,
            maximum_bytes=_MAX_POLICY_FILE_BYTES,
            deployment_paths=self._deployment_paths,
        )
        service_bytes = _read_deployment_regular_v1(
            _SERVICE_UNIT,
            mode=_UNIT_MODE,
            maximum_bytes=_MAX_POLICY_FILE_BYTES,
            deployment_paths=self._deployment_paths,
        )
        timer_bytes = _read_deployment_regular_v1(
            _TIMER_UNIT,
            mode=_UNIT_MODE,
            maximum_bytes=_MAX_POLICY_FILE_BYTES,
            deployment_paths=self._deployment_paths,
        )
        account_evidence, operator_users, service_users = _probe_account_and_group_v1(
            deployment_paths=self._deployment_paths,
        )
        effective_lines = tuple(line.strip() for line in sudoers_bytes.decode("utf-8").splitlines()
                                if line.strip() and not line.lstrip().startswith("#"))
        expected_lines = tuple(render_managed_sudo_rules_v1(
            "knowledge_operator", denied_arguments=InternalDueTaskSetV1.QDRANT_CONTROL.arguments,
            instance_resources=self._deployment_paths.instance_resources,
        ).splitlines())
        if effective_lines != expected_lines:
            raise BindingProbeFailure("受管 sudoers 不等于已登记入口")
        if not runtime_check:
            digest_trusted_root_executable_v1(_VISUDO, maximum_bytes=_MAX_TOOL_BYTES)
            _run_fixed_v1(
                _visudo_command_v1(deployment_paths=self._deployment_paths),
                accepted_codes=frozenset({0}), deployment_paths=self._deployment_paths,
            )
        authorizations = observe_managed_authorizations_v1(
            operator_users, deployment_paths=self._deployment_paths,
        )
        require_docker_socket_inaccessible_v1(tuple(dict.fromkeys(
            (*authorizations.protected_accounts, *service_users),
        )))
        unit_dependency = observe_loaded_control_units_v1(deployment_paths=self._deployment_paths)
        dependency_digest = _canonical_digest_v1({
            "tools_and_roles": authorizations.installation_dependency_digest, "control_units": unit_dependency,
        })
        _probe_unit_file_v1(service_bytes, deployment_paths=self._deployment_paths)
        _probe_timer_unit_v1(timer_bytes, deployment_paths=self._deployment_paths)
        if runtime_check:
            installed = _require_mapping_object_v1(
                _decode_json_v1(self.read_artifact_validation_record("knowledge-local-command-launcher")),
                label="launcher installation",
            )
            original_evidence = _required_mapping_v1(installed, "evidence")
            maintenance_command_blocked = original_evidence.get("maintenance_uid_command_probe") is True
            docker_negative = original_evidence.get("direct_container_invocation_blocked") is True
        else:
            maintenance_command_blocked = _run_as_maintenance_v1(
                (str(self._deployment_paths.host_path(_LAUNCHER)), *_MAINTENANCE_ARGV[1:]),
                deployment_paths=self._deployment_paths,
            ) != 0
            docker_negative = (
                _run_as_maintenance_v1(
                    (str(_DOCKER_CLIENT), "version", "--format", "{{json .}}"),
                    deployment_paths=self._deployment_paths,
                ) != 0
            )
        if not maintenance_command_blocked:
            raise BindingProbeFailure("maintenance 逻辑 UID 实际执行了冻结 launcher 命令")
        if not docker_negative:
            raise BindingProbeFailure("maintenance 逻辑 UID 实际执行了 docker version")
        if _probe_account_and_group_v1(deployment_paths=self._deployment_paths)[0] != account_evidence:
            raise BindingProbeFailure("受管账号与组在同次核验期间变化")
        evidence: dict[str, object] = {
            "direct_container_invocation_blocked": docker_negative,
            "effective_authorization_digest": authorizations.authorization_digest,
            "installation_dependency_digest": dependency_digest,
            "launcher_digest": launcher_digest,
            "maintenance_account_stat_digest": account_evidence,
            "maintenance_service_unit_digest": _digest_v1(service_bytes),
            "maintenance_timer_unit_digest": _digest_v1(timer_bytes),
            "maintenance_uid_command_probe": maintenance_command_blocked,
            "operator_internal_command_negative_probe": True,
            "sudoers_digest": _digest_v1(sudoers_bytes),
        }
        return BindingProcedureObservationV1(
            evidence=evidence,
            runtime_image_manifest_digest=_required_sha256_v1(
                image,
                "final_linux_amd64_manifest_digest",
            ),
        )

    def probe_project_image(
        self,
        *,
        build_inputs: Mapping[str, object],
        frozen_input_digest: str,
        source_commit: str,
        candidate_lock_digest: str,
        version_manifest_digest: str,
    ) -> BindingProcedureObservationV1:
        """重验固定构建记录的源码、候选输入与 OCI 结果，绝不现场伪造构建。

        参数:
            build_inputs（Mapping[str, object]）表示候选登记的项目镜像构建输入。
            frozen_input_digest（str）表示构建记录必须回绑的输入摘要。
            source_commit（str）表示构建记录必须回绑的发布提交。
            candidate_lock_digest（str）表示构建输入使用的候选锁摘要。
            version_manifest_digest（str）表示构建输入使用的冻结清单摘要。

        返回:
            BindingProcedureObservationV1: 通过源码、输入和 OCI layout 重验的项目镜像证据。
        """

        image = _verify_project_image_v1(
            build_inputs=build_inputs,
            frozen_input_digest=frozen_input_digest,
            source_commit=source_commit,
            candidate_lock_digest=candidate_lock_digest,
            version_manifest_digest=version_manifest_digest,
            deployment_paths=self._deployment_paths,
        )
        evidence = {
            field: image[field]
            for field in (
                "base_image_linux_amd64_manifest_digest",
                "containerfile_sha256",
                "dependency_lock_digest",
                "final_linux_amd64_manifest_digest",
                "final_oci_index_digest",
                "source_commit",
                "source_inventory_digest",
            )
        }
        return BindingProcedureObservationV1(
            evidence=evidence,
            runtime_image_manifest_digest=_required_sha256_v1(
                image,
                "final_linux_amd64_manifest_digest",
            ),
        )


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
        """重验 Docling 离线输入、构建记录、解析政策与 OCI layout。

        参数:
            build_inputs（Mapping[str, object]）表示候选登记的 Docling 镜像构建输入。
            frozen_input_digest（str）表示构建记录必须回绑的输入摘要。
            parser_policy（Mapping[str, object]）表示解析资源及安全开关的冻结政策。
            locked_component（Mapping[str, object]）表示 Docling 组件及 wheel 身份登记。
            locked_models（tuple[Mapping[str, object], ...]）表示离线模型文件身份闭集。
            source_commit（str）表示构建记录对应的发布提交。
            candidate_lock_digest（str）表示本次候选锁摘要。
            version_manifest_digest（str）表示本次冻结版本清单摘要。

        返回:
            BindingProcedureObservationV1: 离线输入、政策和 OCI 结果全部一致的解析器镜像证据。
        """

        image = _verify_docling_image_v1(
            build_inputs=build_inputs,
            frozen_input_digest=frozen_input_digest,
            parser_policy=parser_policy,
            locked_component=locked_component,
            locked_models=locked_models,
            source_commit=source_commit,
            candidate_lock_digest=candidate_lock_digest,
            version_manifest_digest=version_manifest_digest,
            deployment_paths=self._deployment_paths,
        )
        internal_fields = {"schema_version", "frozen_input_digest", "record_digest"}
        evidence = {
            field: image[field]
            for field in sorted(_DOCLING_BUILD_VERIFICATION_RECORD_FIELDS - internal_fields)
        }
        return BindingProcedureObservationV1(
            evidence=evidence,
            runtime_image_manifest_digest=_required_sha256_v1(
                image,
                "final_linux_amd64_manifest_digest",
            ),
        )

    def calibrate_sufficiency(
        self, *, document: Mapping[str, object], selection: CalibrationSelectionV1,
        image_build_inputs: Mapping[str, object], image_frozen_input_digest: str,
        source_commit: str, candidate_lock_digest: str, version_manifest_digest: str,
    ) -> BindingProcedureObservationV1:
        """原 OCI 验证通过后复用评测任务镜像与受控管道，不接受用户传入执行证据。"""
        import asyncio

        from knowledge_base.adapters.evaluation.calibration_host import execute_calibration_in_project_v1

        image = _verify_project_image_v1(build_inputs=image_build_inputs, frozen_input_digest=image_frozen_input_digest,
            source_commit=source_commit, candidate_lock_digest=candidate_lock_digest,
            version_manifest_digest=version_manifest_digest, deployment_paths=self._deployment_paths)
        platform = _required_sha256_v1(image, "final_linux_amd64_manifest_digest")
        raw = _read_deployment_regular_v1(_PROJECT_OCI_LAYOUT_ROOT / "blobs/sha256" / platform.removeprefix("sha256:"),
            mode=0o444, maximum_bytes=_MAX_OCI_JSON_BYTES, deployment_paths=self._deployment_paths)
        if _digest_v1(raw) != platform:
            raise BindingProbeFailure("校准镜像 manifest 变化")
        manifest = _require_mapping_object_v1(_decode_json_v1(raw), label="calibration image manifest")
        config, _size = _oci_descriptor_identity_v1(_required_mapping_v1(manifest, "config"))
        result = asyncio.run(execute_calibration_in_project_v1(document=document, paths=self._deployment_paths,
            selection=selection, platform_digest=platform, config_digest=config))
        return BindingProcedureObservationV1(result.evidence, platform, result.policy_canonical_bytes)

    def publish_calibration(
        self, *, policy: bytes, record: bytes, expected_provider_entrypoint_sha256: str,
    ) -> BindingValidationRecordPublicationV1:
        """先发布已重放的策略，再发布匹配记录；中断期间旧记录与新策略不匹配，查询不会误判为通过。"""
        from knowledge_base.evaluation.policy import require_frozen_evaluation_policy_v1

        value = require_frozen_evaluation_policy_v1(policy)
        metadata = _require_mapping_object_v1(_decode_json_v1(record), label="calibration record")
        if (
            metadata.get("binding_id") != "first-release-sufficiency-thresholds"
            or _required_mapping_v1(metadata, "evidence").get("evaluation_policy_digest")
            != value["evaluation_policy_digest"]
        ):
            raise BindingProbeFailure("校准策略与发布记录不一致")
        _publish_root_binding_document_v1(
            binding_id="evaluation-policy",
            logical_path=_EVALUATION_POLICY,
            payload=policy,
            backend_readable=True,
            expected_provider_entrypoint_sha256=expected_provider_entrypoint_sha256,
            deployment_paths=self._deployment_paths,
        )
        publication = self.publish_validation_record(binding_id="first-release-sufficiency-thresholds", payload=record,
            expected_provider_entrypoint_sha256=expected_provider_entrypoint_sha256)
        try:
            if _read_deployment_regular_v1(_EVALUATION_POLICY, mode=0o440, maximum_bytes=65_536,
                    deployment_paths=self._deployment_paths) != policy:
                raise BindingProbeFailure("校准策略在发布期间变化")
        except BaseException:
            self.retract_validation_record(publication)
            raise
        return publication

    def publish_validation_record(
        self,
        *,
        binding_id: str,
        payload: bytes,
        expected_provider_entrypoint_sha256: str,
    ) -> BindingValidationRecordPublicationV1:
        """在入口仍为预期文件时，于固定 root 目录锁内发布并返回文件身份。

        参数:
            binding_id（str）表示正式记录文件名所绑定的登记能力标识。
            payload（bytes）表示已经规范化且完成摘要的验证记录正文。
            expected_provider_entrypoint_sha256（str）表示发布瞬间必须仍匹配的 provider 摘要。

        返回:
            BindingValidationRecordPublicationV1: 本次正式文件的 inode、时间和内容身份。
        """

        return _publish_validation_record_v1(
            binding_id=binding_id,
            payload=payload,
            expected_provider_entrypoint_sha256=expected_provider_entrypoint_sha256,
            deployment_paths=self._deployment_paths,
        )

    def read_artifact_validation_record(self, binding_id: str) -> bytes:
        """复用原 root 安装记录的稳定字节；调用方不能选择其他路径或绑定。"""
        if binding_id not in {
            "knowledge-local-command-launcher", "knowledge-project-service-image-digest", "docling-worker-image-digest",
        }:
            raise BindingProbeFailure("未登记的安装记录")
        return _read_deployment_regular_v1(
            _BINDING_RECORD_ROOT / (binding_id + ".json"), mode=_BINDING_RECORD_MODE,
            maximum_bytes=_MAX_BINDING_RECORD_BYTES, deployment_paths=self._deployment_paths,
        )

    def retract_validation_record(
        self,
        publication: BindingValidationRecordPublicationV1,
    ) -> None:
        """只删除本次发布且路径身份和内容均未变化的正式绑定验证记录。

        参数:
            publication（BindingValidationRecordPublicationV1）表示待撤回文件的完整发布身份。
        """

        _retract_validation_record_v1(
            publication,
            deployment_paths=self._deployment_paths,
        )

    def utc_now(self) -> datetime:
        """读取宿主 UTC，仅用于成功检查完成时的验证记录 checked_at。

        返回:
            datetime: 带 UTC 时区的当前宿主时间。
        """

        return datetime.now(UTC)


def _validate_launcher_contract_v1(contract: Mapping[str, object]) -> None:
    """要求 provider 实现理解的固定路径、身份与 systemd argv 等于登记值。"""

    service = _required_mapping_v1(contract, "systemd_maintenance_contract")
    group = _required_mapping_v1(contract, "service_group_contract")
    direct_root = _required_mapping_v1(contract, "direct_root_internal_contract")
    expected = {
        "launcher_path": str(_LAUNCHER),
        "launcher_owner_uid": 0,
        "launcher_owner_gid": 0,
        "launcher_mode": "0750",
        "sudoers_path": str(_SUDOERS),
        "sudoers_owner_uid": 0,
        "sudoers_owner_gid": 0,
        "sudoers_mode": "0440",
        "sudoers_env_reset_required": True,
        "sudoers_secure_path": HOST_CONTROL_SECURE_PATH_V1,
        "operator_group": _OPERATOR_GROUP,
        "direct_container_invocation_forbidden": True,
    }
    if any(contract.get(name) != value for name, value in expected.items()):
        raise BindingProbeFailure("launcher binding 固定路径或权限与登记值不一致")
    if group != {
        "group_name": _SERVICE_GROUP,
        "gid": _SERVICE_GID,
        "login_members_forbidden": True,
        "shared_members_with_operator_group_forbidden": True,
    }:
        raise BindingProbeFailure("launcher service group 合同与登记值不一致")
    service_expected = {
        "account_name": _MAINTENANCE_ACCOUNT,
        "uid": _MAINTENANCE_UID,
        "gid": _SERVICE_GID,
        "login_shell": "/usr/sbin/nologin",
        "service_unit_path": str(_SERVICE_UNIT),
        "timer_unit_path": str(_TIMER_UNIT),
        "service_user": "root",
        "service_group": "root",
        "unit_supplementary_group_assignments": [],
        "effective_process_supplementary_gids": [],
        "no_new_privileges": True,
        "systemd_environment_property": "",
        "unit_environment_assignments": [],
        "exact_exec_argv": list(_MAINTENANCE_ARGV),
        "sudo_invocation_forbidden": True,
        "docker_group_membership_forbidden": True,
        "operator_group_invocation_forbidden": True,
        "other_internal_command_forbidden": True,
    }
    if any(service.get(name) != value for name, value in service_expected.items()):
        raise BindingProbeFailure("launcher systemd maintenance 合同与登记值不一致")
    if direct_root.get("exact_access_change_argument_sets") != [
        ["internal", "access-change-publish-due"],
    ]:
        raise BindingProbeFailure("launcher root 访问变化命令集合与登记值不一致")


def _probe_account_and_group_v1(
    *, deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    """从 passwd/group 全表重新读取并核对 maintenance、service、operator 与 docker 分离。"""

    try:
        maintenance = pwd.getpwnam(_MAINTENANCE_ACCOUNT)
        service = grp.getgrnam(_SERVICE_GROUP)
        operator = grp.getgrnam(deployment_paths.operator_group)
        accounts = tuple(pwd.getpwall())
        groups = tuple(grp.getgrall())
    except KeyError:
        raise BindingProbeFailure("launcher 账号或组尚未实际生成并安装") from None
    if (
        maintenance.pw_uid != _MAINTENANCE_UID
        or maintenance.pw_gid != _SERVICE_GID
        or maintenance.pw_shell != "/usr/sbin/nologin"
        or service.gr_gid != _SERVICE_GID
        or operator.gr_gid != deployment_paths.operator_gid
    ):
        raise BindingProbeFailure("maintenance 账号或 service group 与登记值不一致")

    login_shells = _login_shells_v1()
    service_members = {
        account.pw_name for account in accounts if account.pw_gid == service.gr_gid or account.pw_name in service.gr_mem
    }
    if any(account.pw_name in service_members and account.pw_shell in login_shells for account in accounts):
        raise BindingProbeFailure("service group 含可登录账号")
    operator_members = {
        account.pw_name
        for account in accounts
        if account.pw_gid == operator.gr_gid or account.pw_name in operator.gr_mem
    }
    operator_users = tuple(sorted(name for name in operator_members if pwd.getpwnam(name).pw_uid != 0))
    if operator_members.intersection(service_members):
        raise BindingProbeFailure("operator/service 组成员未分离")
    docker_groups = {group.gr_gid for group in groups if group.gr_name == "docker"}
    if docker_groups and any(
        docker_groups.intersection(os.getgrouplist(name, pwd.getpwnam(name).pw_gid))
        for name in (*operator_users, *service_members)
    ):
        raise BindingProbeFailure("operator 或 maintenance 进入 docker group")
    facts = {
        "maintenance": {
            "name": maintenance.pw_name,
            "uid": maintenance.pw_uid,
            "gid": maintenance.pw_gid,
            "shell": maintenance.pw_shell,
            "groups": sorted(os.getgrouplist(maintenance.pw_name, maintenance.pw_gid)),
        },
        "service_group": {
            "name": service.gr_name,
            "gid": service.gr_gid,
            "members": [{"name": name, "uid": pwd.getpwnam(name).pw_uid, "gid": pwd.getpwnam(name).pw_gid,
                         "groups": sorted(os.getgrouplist(name, pwd.getpwnam(name).pw_gid))}
                        for name in sorted(service_members)],
        },
        "operator_group": {
            "name": operator.gr_name,
            "gid": operator.gr_gid,
            "members": [{"name": name, "uid": pwd.getpwnam(name).pw_uid, "gid": pwd.getpwnam(name).pw_gid,
                         "groups": sorted(os.getgrouplist(name, pwd.getpwnam(name).pw_gid))}
                        for name in operator_users],
        },
    }
    return _canonical_digest_v1(facts), operator_users, tuple(sorted(service_members))


def _login_shells_v1() -> frozenset[str]:
    """从固定 `/etc/shells` 读取宿主认可的可登录 shell 集合。"""

    raw = read_trusted_root_regular_v1(Path("/etc/shells"), mode=0o644, maximum_bytes=65_536)
    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeError:
        raise BindingProbeFailure("/etc/shells 无效") from None
    return frozenset(line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#"))


def _probe_unit_file_v1(
    raw: bytes, *, deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> None:
    """解析 service 文件精确职责项，拒绝环境注入、补充组和 shell ExecStart。"""

    directives = _parse_systemd_unit_v1(raw)
    service = directives.get("Service", {})
    if (
        service.get("Type") != ["oneshot"]
        or service.get("RemainAfterExit") != ["no"]
        or service.get("User") != ["root"]
        or service.get("Group") != ["root"]
        or service.get("NoNewPrivileges") != ["true"]
        or service.get("ExecStart") != [" ".join((str(deployment_paths.host_path(_LAUNCHER)), *_MAINTENANCE_ARGV[1:]))]
        or service.get("SupplementaryGroups") not in (None, [])
        or service.get("Environment") not in (None, [])
        or service.get("EnvironmentFile") not in (None, [])
    ):
        raise BindingProbeFailure("maintenance service unit 职责项与登记值不一致")


def _probe_timer_unit_v1(
    raw: bytes, *, deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> None:
    """核对服务结束后的恢复定时器，拒绝额外触发源、重复指令和恢复间隔漂移。"""

    directives = _parse_systemd_unit_v1(raw)
    timer = directives.get("Timer", {})
    if (
        set(timer) - {"OnActiveSec", "OnUnitInactiveSec", "AccuracySec", "RandomizedDelaySec", "Unit"}
        or timer.get("OnActiveSec") != ["1s"]
        or timer.get("OnUnitInactiveSec") != ["60s"]
        or timer.get("AccuracySec") != ["1s"]
        or timer.get("RandomizedDelaySec") != ["0"]
        or timer.get("Unit") not in (None, [deployment_paths.systemd_unit(_SERVICE_UNIT.name)])
    ):
        raise BindingProbeFailure("maintenance timer unit 职责项与登记值不一致")


def _parse_systemd_unit_v1(raw: bytes) -> dict[str, dict[str, list[str]]]:
    """解析本合同使用的无续行 systemd INI 子集并保留重复 directive。"""

    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeError:
        raise BindingProbeFailure("systemd unit 不是 UTF-8") from None
    result: dict[str, dict[str, list[str]]] = {}
    section: str | None = None
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", ";")):
            continue
        if stripped.endswith("\\"):
            raise BindingProbeFailure("systemd unit 不得使用续行")
        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped[1:-1]
            if not section or section in result:
                raise BindingProbeFailure("systemd unit section 无效或重复")
            result[section] = {}
            continue
        if section is None or "=" not in stripped:
            raise BindingProbeFailure("systemd unit directive 无效")
        name, value = stripped.split("=", 1)
        if not name:
            raise BindingProbeFailure("systemd unit directive 名称无效")
        result[section].setdefault(name, []).append(value)
    return result


def _run_as_maintenance_v1(
    command: tuple[str, ...], *, deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> int:
    """由 root 通过固定 setpriv 清空附加组后实际运行一条冻结负向 argv。"""

    digest_trusted_root_executable_v1(_SETPRIV, maximum_bytes=_MAX_TOOL_BYTES)
    if command and Path(command[0]) == _DOCKER_CLIENT:
        digest_trusted_root_executable_v1(_DOCKER_CLIENT, maximum_bytes=_MAX_TOOL_BYTES)
    result = _run_fixed_v1(
        _setpriv_command_v1(command, deployment_paths=deployment_paths),
        accepted_codes=frozenset(range(0, 256)), deployment_paths=deployment_paths,
    )
    return result.returncode


def _verify_project_image_v1(
    *,
    build_inputs: Mapping[str, object],
    frozen_input_digest: str,
    source_commit: str,
    candidate_lock_digest: str,
    version_manifest_digest: str,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> Mapping[str, object]:
    """把独立构建验证记录逐项重绑到实际不可变构建输入与 OCI layout。"""

    containerfile = _read_build_input_v1(
        _LOCKED_PROJECT_CONTAINERFILE,
        deployment_paths=deployment_paths,
    )
    base_image = _containerfile_base_image_v1(containerfile)
    _validate_project_build_inputs_v1(build_inputs, expected_base_image=base_image)
    (
        build_manifest_digest,
        _context_digests,
        runtime_wheel_digest,
        source_inventory_digest,
        dependency_lock_digest,
    ) = _verify_build_input_manifest_v1(
        source_commit=source_commit,
        candidate_lock_digest=candidate_lock_digest,
        version_manifest_digest=version_manifest_digest,
        deployment_paths=deployment_paths,
    )
    raw = _read_deployment_regular_v1(
        _PROJECT_BUILD_VERIFICATION_RECORD,
        mode=_BUILD_VERIFICATION_RECORD_MODE,
        maximum_bytes=_MAX_BUILD_VERIFICATION_RECORD_BYTES,
        deployment_paths=deployment_paths,
    )
    record = _require_mapping_object_v1(
        _decode_json_v1(raw),
        label="project image build verification record",
    )
    if (set(record) != _PROJECT_BUILD_VERIFICATION_RECORD_FIELDS
            or type(record.get("schema_version")) is not int or record.get("schema_version") != 1):
        raise BindingProbeFailure("project image build verification record 字段与登记值不一致")
    body = dict(record)
    record_digest = _required_sha256_v1(body, "record_digest")
    del body["record_digest"]
    if (
        not hmac.compare_digest(raw, canonical_json_bytes_v1(record))
        or not hmac.compare_digest(record_digest, _canonical_digest_v1(body))
        or record.get("frozen_input_digest") != frozen_input_digest
        or record.get("source_commit") != source_commit
        or record.get("base_image_linux_amd64_manifest_digest") != base_image["linux_amd64_manifest_digest"]
    ):
        raise BindingProbeFailure("project image build verification record 身份无效")

    comparisons = {
        "containerfile_sha256": _digest_v1(containerfile),
        "dependency_lock_digest": dependency_lock_digest,
        "source_inventory_digest": source_inventory_digest,
    }
    if any(record.get(name) != value for name, value in comparisons.items()):
        raise BindingProbeFailure("project image 源码、依赖或 Containerfile 与登记值不一致")
    _verify_oci_layout_v1(
        record,
        root=deployment_paths.host_path(_PROJECT_OCI_LAYOUT_ROOT),
        image_code="project-service",
        expected_build_input_manifest_digest=build_manifest_digest,
        expected_runtime_wheel_digest=runtime_wheel_digest,
        deployment_paths=deployment_paths,
    )
    return record


def _verify_docling_image_v1(
    *,
    build_inputs: Mapping[str, object],
    frozen_input_digest: str,
    parser_policy: Mapping[str, object],
    locked_component: Mapping[str, object],
    locked_models: tuple[Mapping[str, object], ...],
    source_commit: str,
    candidate_lock_digest: str,
    version_manifest_digest: str,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> Mapping[str, object]:
    """把 Docling 构建记录重绑到实际离线输入、解析政策与 OCI layout。"""

    containerfile = _read_build_input_v1(
        _LOCKED_DOCLING_CONTAINERFILE,
        deployment_paths=deployment_paths,
    )
    base_image = _containerfile_base_image_v1(containerfile)
    _validate_docling_build_inputs_v1(build_inputs, expected_base_image=base_image)
    (
        build_manifest_digest,
        context_digests,
        runtime_wheel_digest,
        _source_inventory_digest,
        _dependency_lock_digest,
    ) = _verify_build_input_manifest_v1(
        source_commit=source_commit,
        candidate_lock_digest=candidate_lock_digest,
        version_manifest_digest=version_manifest_digest,
        deployment_paths=deployment_paths,
    )
    raw = _read_deployment_regular_v1(
        _DOCLING_BUILD_VERIFICATION_RECORD,
        mode=_BUILD_VERIFICATION_RECORD_MODE,
        maximum_bytes=_MAX_BUILD_VERIFICATION_RECORD_BYTES,
        deployment_paths=deployment_paths,
    )
    record = _require_mapping_object_v1(
        _decode_json_v1(raw),
        label="docling image build verification record",
    )
    if (set(record) != _DOCLING_BUILD_VERIFICATION_RECORD_FIELDS
            or type(record.get("schema_version")) is not int or record.get("schema_version") != 1):
        raise BindingProbeFailure("docling image build verification record 字段与登记值不一致")
    body = dict(record)
    record_digest = _required_sha256_v1(body, "record_digest")
    del body["record_digest"]
    if (
        not hmac.compare_digest(raw, canonical_json_bytes_v1(record))
        or not hmac.compare_digest(record_digest, _canonical_digest_v1(body))
        or record.get("frozen_input_digest") != frozen_input_digest
        or record.get("base_image_linux_amd64_manifest_digest")
        != base_image["linux_amd64_manifest_digest"]
    ):
        raise BindingProbeFailure("docling image build verification record 身份无效")

    locked_wheels, component_version = _locked_docling_wheels_v1(locked_component)
    locked_model_rows = _locked_docling_models_v1(locked_models)
    runtime_check = _read_deployment_regular_v1(
        _DOCLING_RUNTIME_CHECK,
        mode=_BUILD_VERIFICATION_RECORD_MODE,
        maximum_bytes=_MAX_BUILD_VERIFICATION_RECORD_BYTES,
        deployment_paths=deployment_paths,
    )
    _validate_docling_runtime_check_v1(
        runtime_check,
        component_version=component_version,
        locked_wheels=locked_wheels,
        expected_manifest_digest=_required_sha256_v1(
            record,
            "final_linux_amd64_manifest_digest",
        ),
    )
    comparisons = {
        "containerfile_sha256": _digest_v1(containerfile),
        "model_inventory_digest": _verify_docling_inventory_v1(
            inventory_path=_LOCKED_DOCLING_MODEL_INVENTORY,
            root_path=_LOCKED_DOCLING_MODEL_ROOT,
            collection_field="files",
            count_field="file_count",
            path_field="relative_path",
            require_wheel=False,
            locked_rows=locked_model_rows,
            context_digests=context_digests,
            deployment_paths=deployment_paths,
        ),
        "offline_build_proof_digest": _digest_v1(runtime_check),
        "parser_policy_digest": _canonical_digest_v1(parser_policy),
        "wheel_inventory_digest": _verify_docling_inventory_v1(
            inventory_path=_LOCKED_DOCLING_WHEEL_INVENTORY,
            root_path=_LOCKED_DOCLING_WHEEL_ROOT,
            collection_field="wheels",
            count_field="wheel_count",
            path_field="filename",
            require_wheel=True,
            locked_rows=locked_wheels,
            context_digests=context_digests,
            deployment_paths=deployment_paths,
        ),
    }
    if any(record.get(name) != value for name, value in comparisons.items()):
        raise BindingProbeFailure("docling image 构建输入或解析政策与登记值不一致")
    _verify_oci_layout_v1(
        record,
        root=deployment_paths.host_path(_DOCLING_OCI_LAYOUT_ROOT),
        image_code="docling-worker",
        expected_build_input_manifest_digest=build_manifest_digest,
        expected_runtime_wheel_digest=runtime_wheel_digest,
        deployment_paths=deployment_paths,
    )
    return record


def _validate_project_build_inputs_v1(
    value: Mapping[str, object],
    *,
    expected_base_image: Mapping[str, str],
) -> None:
    """核对项目镜像构建输入与登记合同。"""

    base = _required_mapping_v1(value, "base_image")
    if (
        base != expected_base_image
        or value.get("containerfile_path") != _LOCKED_PROJECT_CONTAINERFILE
        or value.get("source_include_patterns") != list(_LOCKED_SOURCE_PATTERNS)
        or value.get("dependency_lock_paths") != list(_LOCKED_DEPENDENCY_PATHS)
        or value.get("internal_module_codes") != list(_LOCKED_INTERNAL_MODULE_CODES)
        or value.get("untracked_input_forbidden") is not True
        or value.get("out_of_scope_path_forbidden") is not True
        or value.get("network_download_during_build_forbidden") is not True
    ):
        raise BindingProbeFailure("project image build_inputs 与登记值不一致")


def _validate_docling_build_inputs_v1(
    value: Mapping[str, object],
    *,
    expected_base_image: Mapping[str, str],
) -> None:
    """要求 Docling 候选输入精确绑定实际基础镜像与固定离线清单。"""

    expected = {
        "base_image_linux_amd64_manifest_digest": expected_base_image["linux_amd64_manifest_digest"],
        "base_image_reference": expected_base_image["reference"],
        "containerfile_path": _LOCKED_DOCLING_CONTAINERFILE,
        "model_inventory_ref": "#/model_files",
        "network_download_during_build_forbidden": True,
        "package_inventory_ref": "#/components/docling-parser-2.146.0/artifact/wheel_resolution/wheels",
        "untracked_input_forbidden": True,
    }
    if dict(value) != expected:
        raise BindingProbeFailure("docling image build_inputs 与登记值不一致")


def _containerfile_base_image_v1(containerfile: bytes) -> Mapping[str, str]:
    """从实际单阶段 Containerfile 回读唯一 linux/amd64 基础镜像身份。"""

    try:
        text = containerfile.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BindingProbeFailure("image Containerfile 不是 UTF-8") from exc
    from_lines = [line.strip() for line in text.splitlines() if line.lstrip().upper().startswith("FROM ")]
    if len(from_lines) != 1:
        raise BindingProbeFailure("image Containerfile 必须只有一个 FROM")
    matched = _LOCKED_FROM_LINE.fullmatch(from_lines[0])
    if matched is None:
        raise BindingProbeFailure("image Containerfile 基础镜像身份无效")
    return {
        "reference": matched.group("reference"),
        "linux_amd64_manifest_digest": matched.group("digest"),
    }


def _verify_build_input_manifest_v1(
    *,
    source_commit: str,
    candidate_lock_digest: str,
    version_manifest_digest: str,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> tuple[str, Mapping[str, str], str, str, str]:
    """把保留的构建 manifest、发布基线和当前完整上下文重新绑定为同一摘要。"""

    raw = _read_deployment_regular_v1(
        _BUILD_INPUT_MANIFEST_RECORD,
        mode=_BUILD_VERIFICATION_RECORD_MODE,
        maximum_bytes=_MAX_OCI_JSON_BYTES,
        deployment_paths=deployment_paths,
    )
    manifest = _require_mapping_object_v1(
        _decode_json_v1(raw),
        label="build input manifest",
    )
    body = dict(manifest)
    record_digest = _required_sha256_v1(body, "record_digest")
    del body["record_digest"]
    if (
        set(manifest) != _BUILD_INPUT_MANIFEST_FIELDS
        or type(manifest.get("schema_version")) is not int
        or manifest.get("schema_version") != 1
        or manifest.get("source_commit") != source_commit
        or manifest.get("candidate_lock_digest") != candidate_lock_digest
        or manifest.get("version_manifest_digest") != version_manifest_digest
        or not hmac.compare_digest(raw, canonical_json_bytes_v1(manifest))
        or not hmac.compare_digest(record_digest, _canonical_digest_v1(body))
    ):
        raise BindingProbeFailure("build input manifest 身份无效")
    verified_digests = {
        field: _required_sha256_v1(manifest, field)
        for field in (
            "source_inventory_digest",
            "dependency_lock_digest",
            "project_build_tool_identity_digest",
            "project_locked_requirements_sha256",
            "project_runtime_wheel_sha256",
            "docling_wheel_inventory_digest",
            "docling_model_inventory_digest",
        )
    }

    actual_rows = _context_file_inventory_v1(
        deployment_paths=deployment_paths,
    )
    declared_rows = manifest.get("context_file_inventory")
    if declared_rows != actual_rows:
        raise BindingProbeFailure("build input manifest 文件闭集不等于当前构建上下文")
    context_digests = {
        row["path"]: row["sha256"]
        for row in actual_rows
    }
    runtime_wheel_digest = _project_runtime_wheel_digest_v1(context_digests, deployment_paths=deployment_paths)
    if verified_digests["project_runtime_wheel_sha256"] != runtime_wheel_digest:
        raise BindingProbeFailure("build input manifest 项目 wheel 摘要不等于当前构建上下文")
    project_proof_paths = {
        "project_build_tool_identity_digest": "build-inputs/project-build-tool-identity.json",
        "project_locked_requirements_sha256": "build-inputs/project-locked-requirements.txt",
    }
    if any(
        verified_digests[field] != context_digests.get(relative)
        for field, relative in project_proof_paths.items()
    ):
        raise BindingProbeFailure("build input manifest 项目依赖工具证明不等于当前构建上下文")
    return (
        _digest_v1(raw),
        context_digests,
        runtime_wheel_digest,
        verified_digests["source_inventory_digest"],
        verified_digests["dependency_lock_digest"],
    )


def _context_file_inventory_v1(
    *, deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1
) -> list[dict[str, str]]:
    """稳定枚举并流式摘要完整构建上下文，拒绝链接、特殊文件和超限输入。"""

    if not deployment_paths.host_path(_BUILD_INPUT_ROOT).is_dir():
        raise BindingProbeFailure("build input 根目录缺失")
    relative_files: list[str] = []
    for directory, names, files in os.walk(
        deployment_paths.host_path(_BUILD_INPUT_ROOT), topdown=True, followlinks=False
    ):
        names.sort()
        files.sort()
        directory_path = Path(directory)
        directory_stat = os.lstat(directory_path)
        if (
            not stat.S_ISDIR(directory_stat.st_mode)
            or directory_stat.st_uid != 0
            or directory_stat.st_gid != 0
            or stat.S_IMODE(directory_stat.st_mode) & 0o022
        ):
            raise BindingProbeFailure("build input 目录身份无效")
        for name in (*names, *files):
            value = os.lstat(directory_path / name)
            if stat.S_ISLNK(value.st_mode):
                raise BindingProbeFailure("build input 含 symlink")
        for name in files:
            relative = (directory_path / name).relative_to(deployment_paths.host_path(_BUILD_INPUT_ROOT)).as_posix()
            if not _is_safe_relative_path_v1(relative):
                raise BindingProbeFailure("build input 文件路径无效")
            relative_files.append(relative)
            if len(relative_files) > _MAX_BUILD_INPUT_FILES:
                raise BindingProbeFailure("build input 文件数超限")
    relative_files.sort(key=lambda value: value.encode("utf-8"))
    rows: list[dict[str, str]] = []
    total_bytes = 0
    for relative in relative_files:
        digest, size = _digest_trusted_regular_v1(
            deployment_paths.host_path(_BUILD_INPUT_ROOT) / PurePosixPath(relative),
            maximum_bytes=_MAX_OCI_BLOB_BYTES,
            deployment_paths=deployment_paths,
        )
        total_bytes += size
        if total_bytes > _MAX_BUILD_INPUT_TOTAL_BYTES:
            raise BindingProbeFailure("build input 总容量超限")
        rows.append({"path": relative, "sha256": digest})
    if not rows:
        raise BindingProbeFailure("build input 根目录为空")
    return rows


def _read_build_input_v1(
    relative: str, *, deployment_paths: DeploymentPathsV1
) -> bytes:
    """把固定相对成员收窄到 build input 根并按 0444 稳定读取。"""

    path = PurePosixPath(relative)
    if path.is_absolute() or path.as_posix() != relative or any(part in {"", ".", ".."} for part in path.parts):
        raise BindingProbeFailure("build input 相对路径无效")
    return _read_deployment_regular_v1(
        deployment_paths.host_path(_BUILD_INPUT_ROOT) / path,
        mode=_BUILD_INPUT_FILE_MODE,
        maximum_bytes=_MAX_BUILD_INPUT_FILE_BYTES,
        deployment_paths=deployment_paths,
    )


def _verify_docling_inventory_v1(
    *,
    inventory_path: str,
    root_path: str,
    collection_field: str,
    count_field: str,
    path_field: str,
    require_wheel: bool,
    locked_rows: tuple[dict[str, str], ...],
    context_digests: Mapping[str, str],
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> str:
    """重读一份 Docling 清单及其精确文件树，并返回冻结的成员摘要。"""

    document = _require_mapping_object_v1(
        _decode_json_v1(
            _read_build_input_v1(
                inventory_path,
                deployment_paths=deployment_paths,
            )
        ),
        label="docling build input inventory",
    )
    if (set(document) != {"schema_version", count_field, collection_field}
            or type(document.get("schema_version")) is not int or document.get("schema_version") != 1):
        raise BindingProbeFailure("docling build input inventory 字段无效")
    rows = document.get(collection_field)
    count = document.get(count_field)
    if not isinstance(rows, list) or not rows or type(count) is not int or count != len(rows):
        raise BindingProbeFailure("docling build input inventory 数量无效")
    expected: dict[str, str] = {}
    normalized: list[dict[str, str]] = []
    for value in rows:
        row = _require_mapping_object_v1(value, label="docling build input inventory row")
        if set(row) != {path_field, "sha256"}:
            raise BindingProbeFailure("docling build input inventory row 字段无效")
        relative = row.get(path_field)
        digest = row.get("sha256")
        if (
            not isinstance(relative, str)
            or not _is_safe_relative_path_v1(relative)
            or require_wheel
            and ("/" in relative or not relative.endswith(".whl"))
            or not isinstance(digest, str)
            or _SHA256_HEX.fullmatch(digest) is None
            or relative in expected
        ):
            raise BindingProbeFailure("docling build input inventory row 身份无效")
        expected[relative] = digest
        normalized.append({path_field: relative, "sha256": digest})
    if normalized != sorted(normalized, key=lambda row: row[path_field].encode("utf-8")):
        raise BindingProbeFailure("docling build input inventory 排序无效")
    if tuple(normalized) != locked_rows:
        raise BindingProbeFailure("docling build input inventory 不等于候选 owner")
    prefix = root_path + "/"
    observed = {
        relative.removeprefix(prefix): digest.removeprefix("sha256:")
        for relative, digest in context_digests.items()
        if relative.startswith(prefix)
    }
    _validate_docling_tree_shape_v1(
        root_path,
        expected_files=frozenset(observed),
        deployment_paths=deployment_paths,
    )
    if set(observed) != set(expected):
        raise BindingProbeFailure("docling build input tree 与清单不一致")
    for relative, digest in observed.items():
        if not hmac.compare_digest(digest, expected[relative]):
            raise BindingProbeFailure("docling build input 文件摘要与清单不一致")
    return _canonical_digest_v1({collection_field: normalized})


def _locked_docling_wheels_v1(
    component: Mapping[str, object],
) -> tuple[tuple[dict[str, str], ...], str]:
    """从冻结组件提取版本和按字节序登记的 wheel 成员。"""

    artifact = _required_mapping_v1(component, "artifact")
    resolution = _required_mapping_v1(artifact, "wheel_resolution")
    rows = resolution.get("wheels")
    count = resolution.get("wheel_count")
    if (
        artifact.get("package") != "docling-slim"
        or not isinstance(rows, list)
        or type(count) is not int
        or count != len(rows)
        or not rows
    ):
        raise BindingProbeFailure("Docling component wheel owner 无效")
    locked: list[dict[str, str]] = []
    for value in rows:
        row = _require_mapping_object_v1(value, label="Docling component wheel")
        if set(row) != {"filename", "sha256"}:
            raise BindingProbeFailure("Docling component wheel 字段无效")
        filename = row.get("filename")
        digest = row.get("sha256")
        if (
            not isinstance(filename, str)
            or not _is_safe_relative_path_v1(filename)
            or "/" in filename
            or not filename.endswith(".whl")
            or not isinstance(digest, str)
            or _SHA256_HEX.fullmatch(digest) is None
        ):
            raise BindingProbeFailure("Docling component wheel 身份无效")
        locked.append({"filename": filename, "sha256": digest})
    result = tuple(locked)
    if result != tuple(sorted(result, key=lambda row: row["filename"].encode("utf-8"))):
        raise BindingProbeFailure("Docling component wheel 排序无效")
    version = artifact.get("version")
    if not isinstance(version, str) or not version:
        raise BindingProbeFailure("Docling component version 无效")
    return result, version


def _locked_docling_models_v1(
    models: tuple[Mapping[str, object], ...],
) -> tuple[dict[str, str], ...]:
    """把五个冻结模型 owner 收窄为构建清单使用的路径和摘要。"""

    if len(models) != 5:
        raise BindingProbeFailure("Docling model owner 数量无效")
    locked: list[dict[str, str]] = []
    for model in models:
        path = model.get("mount_path")
        digest = model.get("sha256")
        if (
            model.get("component_id") != "docling-parser-2.146.0"
            or not isinstance(path, str)
            or not _is_safe_relative_path_v1(path)
            or not isinstance(digest, str)
            or _SHA256_HEX.fullmatch(digest) is None
        ):
            raise BindingProbeFailure("Docling model owner 身份无效")
        locked.append({"relative_path": path, "sha256": digest})
    result = tuple(locked)
    if result != tuple(sorted(result, key=lambda row: row["relative_path"].encode("utf-8"))):
        raise BindingProbeFailure("Docling model owner 排序无效")
    return result


def _validate_docling_runtime_check_v1(
    raw: bytes,
    *,
    component_version: str,
    locked_wheels: tuple[dict[str, str], ...],
    expected_manifest_digest: str,
) -> None:
    """验证实际保存的解析器运行检查，并绑定候选 Docling、pypdfium2 与 pikepdf 版本。"""

    document = _require_mapping_object_v1(
        _decode_json_v1(raw),
        label="Docling runtime check",
    )
    pypdfium_version = _locked_wheel_version_v1(locked_wheels, package="pypdfium2")
    pikepdf_version = _locked_wheel_version_v1(locked_wheels, package="pikepdf")
    expected_runtime_check = {
        "schema_version": 1,
        "worker_kind": "parser",
        "docling_version": component_version,
        "pypdfium2_version": pypdfium_version,
        "pikepdf_version": pikepdf_version,
    }
    image_reference = document.get("image_reference")
    container_id = document.get("container_id")
    verification_ref = document.get("verification_ref")
    expected_execution_contract = {
        "command_code": "docling_worker_self_test_v1",
        "entrypoint": [
            "/usr/local/bin/python",
            "-m",
            "knowledge_base.workers.document_parser_once",
            "--self-test",
            "parser",
        ],
        "network_mode": "none",
        "runtime": "runc",
        "user": f"{DOCUMENT_PARSER_UID_V1}:{DOCUMENT_PARSER_GID_V1}",
        "read_only_rootfs": True,
        "cpu_limit": "2",
        "memory_limit": "4GiB",
        "pids_limit": 256,
        "tmpfs_size_mib": 256,
    }
    expected = {
        "schema_version": 1,
        "container_id": container_id,
        "verification_ref": verification_ref,
        "image_reference": image_reference,
        "final_linux_amd64_manifest_digest": expected_manifest_digest,
        "execution_contract": expected_execution_contract,
        "runtime_check": expected_runtime_check,
    }
    if (
        not isinstance(container_id, str)
        or _CONTAINER_ID.fullmatch(container_id) is None
        or not isinstance(verification_ref, str)
        or _VERIFICATION_REF.fullmatch(verification_ref) is None
        or not isinstance(image_reference, str)
        or image_reference.count("@") != 1
        or image_reference.rsplit("@", 1)[1] != expected_manifest_digest
        or any(character.isspace() for character in image_reference)
        or not hmac.compare_digest(raw, canonical_json_bytes_v1(expected))
    ):
        raise BindingProbeFailure("Docling runtime check 与候选 owner 不一致")


def _locked_wheel_version_v1(
    locked_wheels: tuple[dict[str, str], ...],
    *,
    package: str,
) -> str:
    """从冻结 wheel 文件名精确取得一个包版本；缺失或重名均失败关闭。"""

    prefix = package + "-"
    matches = tuple(row["filename"] for row in locked_wheels if row["filename"].startswith(prefix))
    if len(matches) != 1:
        raise BindingProbeFailure(f"Docling {package} wheel owner 无效")
    version = matches[0][len(prefix) :].split("-", 1)[0]
    if not version:
        raise BindingProbeFailure(f"Docling {package} wheel owner 无效")
    return version


def _validate_docling_tree_shape_v1(
    root_relative: str,
    *,
    expected_files: frozenset[str],
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> None:
    """不跟随链接重枚举固定 Docling 输入根，确认 manifest 采样后的树闭集未变。"""

    root = deployment_paths.host_path(_BUILD_INPUT_ROOT) / PurePosixPath(root_relative)
    if not root.is_dir():
        raise BindingProbeFailure("docling build input 目录缺失")
    observed: set[str] = set()
    for directory, names, files in os.walk(root, topdown=True, followlinks=False):
        names.sort()
        files.sort()
        directory_path = Path(directory)
        directory_stat = os.lstat(directory_path)
        if (
            not stat.S_ISDIR(directory_stat.st_mode)
            or directory_stat.st_uid != 0
            or directory_stat.st_gid != 0
            or stat.S_IMODE(directory_stat.st_mode) & 0o022
        ):
            raise BindingProbeFailure("docling build input 目录身份无效")
        for name in (*names, *files):
            if stat.S_ISLNK(os.lstat(directory_path / name).st_mode):
                raise BindingProbeFailure("docling build input 含 symlink")
        for name in files:
            path = directory_path / name
            relative = path.relative_to(root).as_posix()
            if not _is_safe_relative_path_v1(relative) or relative in observed:
                raise BindingProbeFailure("docling build input 文件路径无效")
            observed.add(relative)
            if len(observed) > _MAX_BUILD_INPUT_FILES:
                raise BindingProbeFailure("docling build input 文件数超限")
    if not observed or observed != set(expected_files):
        raise BindingProbeFailure("docling build input 目录与 manifest 采样闭集不一致")


def _is_safe_relative_path_v1(value: str) -> bool:
    """只接受规范、非空且不含父级跳转的 POSIX 相对路径。"""

    path = PurePosixPath(value)
    return (
        not path.is_absolute()
        and path.as_posix() == value
        and bool(path.parts)
        and all(part not in {"", ".", ".."} for part in path.parts)
    )


def _verify_oci_layout_v1(
    record: Mapping[str, object],
    *,
    root: Path,
    image_code: str,
    expected_build_input_manifest_digest: str,
    expected_runtime_wheel_digest: str,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> None:
    """流式重验 OCI index、manifest、config 与全部 layer blob，并核对运行配置。"""

    index_bytes = _read_deployment_regular_v1(
        root / "index.json",
        mode=_BUILD_INPUT_FILE_MODE,
        maximum_bytes=_MAX_OCI_JSON_BYTES,
        deployment_paths=deployment_paths,
    )
    manifest_digest = _required_sha256_v1(record, "final_linux_amd64_manifest_digest")
    lock = LinuxAmd64OciLockV1(
        oci_index_digest=_required_sha256_v1(record, "final_oci_index_digest"),
        linux_amd64_manifest_digest=manifest_digest,
    )
    try:
        manifest_size = verify_oci_index_v1(lock, index_bytes)
    except ContainerImageIdentityError as error:
        _raise_oci_binding_failure_v1(error)
    blob = _read_deployment_regular_v1(
        root / "blobs/sha256" / manifest_digest.removeprefix("sha256:"),
        mode=_BUILD_INPUT_FILE_MODE,
        maximum_bytes=_MAX_OCI_JSON_BYTES,
        deployment_paths=deployment_paths,
    )
    if len(blob) != manifest_size:
        raise BindingProbeFailure("OCI manifest blob 与 index descriptor size 不一致")
    try:
        verify_oci_manifest_v1(lock, blob)
    except ContainerImageIdentityError as error:
        _raise_oci_binding_failure_v1(error)
    manifest = _require_mapping_object_v1(
        _decode_json_v1(blob),
        label="OCI manifest",
    )
    config_descriptor = _required_mapping_v1(manifest, "config")
    layers = manifest.get("layers")
    if not isinstance(layers, list) or not layers:
        raise BindingProbeFailure("OCI manifest layer descriptor 无效")
    config_digest, config_size = _oci_descriptor_identity_v1(config_descriptor)
    config_path = root / "blobs/sha256" / config_digest.removeprefix("sha256:")
    config_bytes = _read_deployment_regular_v1(
        config_path,
        mode=_BUILD_INPUT_FILE_MODE,
        maximum_bytes=_MAX_OCI_JSON_BYTES,
        deployment_paths=deployment_paths,
    )
    if len(config_bytes) != config_size or not hmac.compare_digest(_digest_v1(config_bytes), config_digest):
        raise BindingProbeFailure("OCI config blob 与 manifest descriptor 不一致")
    layer_count = 0
    for value in layers:
        descriptor = _require_mapping_object_v1(value, label="OCI layer descriptor")
        layer_digest, layer_size = _oci_descriptor_identity_v1(descriptor)
        _verify_oci_blob_v1(
            root / "blobs/sha256" / layer_digest.removeprefix("sha256:"),
            expected_digest=layer_digest,
            expected_size=layer_size,
            deployment_paths=deployment_paths,
        )
        layer_count += 1
    _validate_oci_runtime_config_v1(
        config_bytes,
        image_code=image_code,
        layer_count=layer_count,
        expected_build_input_manifest_digest=expected_build_input_manifest_digest,
        expected_runtime_wheel_digest=expected_runtime_wheel_digest,
    )


def _oci_descriptor_identity_v1(value: Mapping[str, object]) -> tuple[str, int]:
    """从已通过共享结构检查的 descriptor 读取摘要和有界正字节数。"""

    digest = _required_sha256_v1(value, "digest")
    size = value.get("size")
    if type(size) is not int or not 0 < size <= _MAX_OCI_BLOB_BYTES:
        raise BindingProbeFailure("OCI blob descriptor size 无效")
    return digest, size


def _verify_oci_blob_v1(
    path: Path,
    *,
    expected_digest: str,
    expected_size: int,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> None:
    """从可信父句柄流式重算一个 OCI layer，避免把最大 8 GiB blob 读入内存。"""

    actual_digest, actual_size = _digest_trusted_regular_v1(
        path,
        maximum_bytes=_MAX_OCI_BLOB_BYTES,
        deployment_paths=deployment_paths,
    )
    if actual_size != expected_size or not hmac.compare_digest(actual_digest, expected_digest):
        raise BindingProbeFailure("OCI layer blob 与 manifest descriptor 不一致")


def _digest_trusted_regular_v1(
    path: Path, *, maximum_bytes: int, deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1
) -> tuple[str, int]:
    """稳定流式摘要一个 root:root、0444、单链接普通文件并返回字节数。"""

    with open_trusted_root_parent_v1(
        deployment_paths.host_path(path),
        **_approved_read_kwargs_v1(deployment_paths),
    ) as (parent, leaf):
        verify_trusted_root_directory_v1(parent)
        named = os.stat(leaf, dir_fd=parent.descriptor, follow_symlinks=False)
        descriptor = os.open(
            leaf,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC,
            dir_fd=parent.descriptor,
        )
        try:
            before = os.fstat(descriptor)
            if (
                not os.path.samestat(named, before)
                or not stat.S_ISREG(before.st_mode)
                or before.st_uid != 0
                or before.st_gid != 0
                or before.st_nlink != 1
                or stat.S_IMODE(before.st_mode) != _BUILD_INPUT_FILE_MODE
                or not 0 < before.st_size <= maximum_bytes
            ):
                raise BindingProbeFailure("固定大文件身份无效")
            digest = hashlib.sha256()
            remaining = before.st_size
            while remaining:
                chunk = os.read(descriptor, min(_READ_CHUNK_BYTES, remaining))
                if not chunk:
                    raise BindingProbeFailure("固定大文件提前结束")
                digest.update(chunk)
                remaining -= len(chunk)
            if os.read(descriptor, 1):
                raise BindingProbeFailure("固定大文件在读取期间增长")
            after = os.fstat(descriptor)
            rebound = os.stat(leaf, dir_fd=parent.descriptor, follow_symlinks=False)
            stable = (
                before.st_dev,
                before.st_ino,
                before.st_mode,
                before.st_nlink,
                before.st_size,
                before.st_mtime_ns,
                before.st_ctime_ns,
            )
            if stable != (
                after.st_dev,
                after.st_ino,
                after.st_mode,
                after.st_nlink,
                after.st_size,
                after.st_mtime_ns,
                after.st_ctime_ns,
            ) or not os.path.samestat(after, rebound):
                raise BindingProbeFailure("固定大文件在读取期间变化")
            actual_digest = "sha256:" + digest.hexdigest()
            verify_trusted_root_directory_v1(parent)
            return actual_digest, before.st_size
        finally:
            os.close(descriptor)


def _validate_oci_runtime_config_v1(
    raw: bytes,
    *,
    image_code: str,
    layer_count: int,
    expected_build_input_manifest_digest: str,
    expected_runtime_wheel_digest: str,
) -> None:
    """核对最终镜像实际用户、入口、标签、平台和 rootfs 层闭集。"""

    document = _require_mapping_object_v1(_decode_json_v1(raw), label="OCI image config")
    config = _required_mapping_v1(document, "config")
    rootfs = _required_mapping_v1(document, "rootfs")
    diff_ids = rootfs.get("diff_ids")
    labels = config.get("Labels")
    expected = {
        "project-service": (
            f"{IMPORT_BUILD_WORKER_UID_V1}:{IMPORT_BUILD_WORKER_GID_V1}",
            ["/usr/local/libexec/lyraflock-kb/kb-import-build-worker-v1"],
        ),
        "docling-worker": (
            f"{DOCUMENT_PARSER_UID_V1}:{DOCUMENT_PARSER_GID_V1}",
            ["/usr/local/bin/python", "-m", "knowledge_base.workers.document_parser_once"],
        ),
    }
    if image_code not in expected:
        raise BindingProbeFailure("OCI image code 未实现")
    expected_user, expected_entrypoint = expected[image_code]
    if (
        document.get("architecture") != "amd64"
        or document.get("os") != "linux"
        or rootfs.get("type") != "layers"
        or not isinstance(diff_ids, list)
        or len(diff_ids) != layer_count
        or any(not isinstance(value, str) or _SHA256_TEXT.fullmatch(value) is None for value in diff_ids)
        or config.get("User") != expected_user
        or config.get("Entrypoint") != expected_entrypoint
        or (config.get("Cmd") or []) != []
        or not isinstance(labels, Mapping)
        or set(labels)
        != {
            "com.lyraflock-kb.image-code",
            "com.lyraflock-kb.build-input-manifest-digest",
            "com.lyraflock-kb.project-runtime-wheel-sha256",
        }
        or labels.get("com.lyraflock-kb.image-code") != image_code
        or labels.get("com.lyraflock-kb.build-input-manifest-digest")
        != expected_build_input_manifest_digest
        or labels.get("com.lyraflock-kb.project-runtime-wheel-sha256")
        != expected_runtime_wheel_digest
    ):
        raise BindingProbeFailure("OCI image config 与锁定运行身份不一致")


def _project_runtime_wheel_digest_v1(
    context_digests: Mapping[str, str], *, deployment_paths: DeploymentPathsV1,
) -> str:
    """重读唯一项目运行 wheel 清单和实际文件，返回镜像标签应携带的摘要。"""

    inventory = _require_mapping_object_v1(
        _decode_json_v1(_read_build_input_v1(
            "build-inputs/project-runtime-wheel-inventory.json", deployment_paths=deployment_paths,
        )),
        label="project runtime wheel inventory",
    )
    rows = inventory.get("wheels")
    if (type(inventory.get("schema_version")) is not int or inventory.get("schema_version") != 1
            or type(inventory.get("wheel_count")) is not int or inventory.get("wheel_count") != 1
            or not isinstance(rows, list)):
        raise BindingProbeFailure("project runtime wheel inventory 无效")
    row = _require_mapping_object_v1(rows[0], label="project runtime wheel") if len(rows) == 1 else {}
    filename = row.get("filename")
    digest = row.get("sha256")
    if (
        set(row) != {"filename", "sha256"}
        or not isinstance(filename, str)
        or "/" in filename
        or not filename.endswith(".whl")
        or not isinstance(digest, str)
        or _SHA256_HEX.fullmatch(digest) is None
    ):
        raise BindingProbeFailure("project runtime wheel inventory row 无效")
    actual = context_digests.get(f"build-inputs/project-runtime-wheel/{filename}")
    expected = "sha256:" + digest
    if not isinstance(actual, str) or not hmac.compare_digest(actual, expected):
        raise BindingProbeFailure("project runtime wheel 与 inventory 不一致")
    return expected


def _raise_oci_binding_failure_v1(error: ContainerImageIdentityError) -> NoReturn:
    """把共享只读验证失败转换为 binding probe 既有稳定错误语义。"""

    messages = {
        ContainerImageIdentityFailureCodeV1.LOCK_INVALID: "OCI 登记摘要无效",
        ContainerImageIdentityFailureCodeV1.OCI_INDEX_DIGEST_MISMATCH: "OCI index digest 与登记值不一致",
        ContainerImageIdentityFailureCodeV1.OCI_INDEX_INVALID: "OCI index 结构无效",
        ContainerImageIdentityFailureCodeV1.OCI_LINUX_AMD64_MANIFEST_NOT_UNIQUE: (
            "OCI index 未唯一绑定 linux/amd64 manifest"
        ),
        ContainerImageIdentityFailureCodeV1.OCI_MANIFEST_DIGEST_MISMATCH: (
            "OCI linux/amd64 manifest blob 与登记值不一致"
        ),
        ContainerImageIdentityFailureCodeV1.OCI_MANIFEST_INVALID: "OCI manifest 结构无效",
    }
    raise BindingProbeFailure(messages.get(error.code, "OCI 镜像身份无效")) from None


def _publish_validation_record_v1(
    *,
    binding_id: str,
    payload: bytes,
    expected_provider_entrypoint_sha256: str,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> BindingValidationRecordPublicationV1:
    """固定目录锁内重验入口，再以 O_EXCL staging、原子换名和双 fsync 发布。"""

    if (
        _SAFE_BINDING_ID.fullmatch(binding_id) is None
        or not 0 < len(payload) <= _MAX_BINDING_RECORD_BYTES
        or _SHA256_TEXT.fullmatch(expected_provider_entrypoint_sha256) is None
    ):
        raise BindingProbeFailure("binding validation record 发布输入无效")
    document = _require_mapping_object_v1(
        _decode_json_v1(payload),
        label="binding validation record",
    )
    if document.get("binding_id") != binding_id or not hmac.compare_digest(payload, canonical_json_bytes_v1(document)):
        raise BindingProbeFailure("binding validation record 非规范或身份不一致")
    return _publish_root_binding_document_v1(binding_id=binding_id,
        logical_path=_BINDING_RECORD_ROOT / f"{binding_id}.json", payload=payload,
        backend_readable=binding_id in _BACKEND_READABLE_BINDINGS,
        expected_provider_entrypoint_sha256=expected_provider_entrypoint_sha256, deployment_paths=deployment_paths)


def _publish_root_binding_document_v1(
    *, binding_id: str, logical_path: Path, payload: bytes, backend_readable: bool,
    expected_provider_entrypoint_sha256: str, deployment_paths: DeploymentPathsV1,
) -> BindingValidationRecordPublicationV1:
    """策略和验证记录共用单链接 staging、读者 ACL、入口核对及原子发布，不解释文档内容。"""
    publication: BindingValidationRecordPublicationV1 | None = None
    with open_trusted_root_parent_v1(
        deployment_paths.host_path(logical_path),
        **_approved_read_kwargs_v1(deployment_paths),
    ) as (parent, _leaf):
        directory = os.fstat(parent.descriptor)
        if logical_path.parent == _BINDING_RECORD_ROOT and stat.S_IMODE(directory.st_mode) != _BINDING_RECORD_ROOT_MODE:
            raise BindingProbeFailure("binding validation record 根权限与登记值不一致")
        fcntl.flock(parent.descriptor, fcntl.LOCK_EX)
        target = logical_path.name
        pending = f".{binding_id}.{os.getpid()}.pending"
        descriptor: int | None = None
        created: os.stat_result | None = None
        formal_created = False
        try:
            descriptor = os.open(
                pending,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
                dir_fd=parent.descriptor,
            )
            created = os.fstat(descriptor)
            os.fchown(descriptor, 0, 0)
            os.fchmod(descriptor, _BINDING_RECORD_MODE)
            if backend_readable:
                # ACL 属于本次新 inode，刷新不能依赖旧文件上已经存在的只读授权。
                set_backend_record_acl_v1(descriptor, application_uid=read_application_reader_uid_v1(deployment_paths))
            if os.write(descriptor, payload) != len(payload):
                raise OSError("binding validation record staging short write")
            os.fsync(descriptor)
            created = os.fstat(descriptor)
            os.close(descriptor)
            descriptor = None
            try:
                existing = os.stat(target, dir_fd=parent.descriptor, follow_symlinks=False)
            except FileNotFoundError:
                _require_current_provider_digest_v1(
                    expected_provider_entrypoint_sha256, deployment_paths=deployment_paths,
                )
                os.link(
                    pending,
                    target,
                    src_dir_fd=parent.descriptor,
                    dst_dir_fd=parent.descriptor,
                    follow_symlinks=False,
                )
                formal_created = True
                os.fsync(parent.descriptor)
                os.unlink(pending, dir_fd=parent.descriptor)
            else:
                _validate_binding_record_stat_v1(existing)
                _require_current_provider_digest_v1(
                    expected_provider_entrypoint_sha256, deployment_paths=deployment_paths,
                )
                os.replace(
                    pending,
                    target,
                    src_dir_fd=parent.descriptor,
                    dst_dir_fd=parent.descriptor,
                )
                formal_created = True
            os.fsync(parent.descriptor)
            final = os.stat(target, dir_fd=parent.descriptor, follow_symlinks=False)
            _validate_binding_record_stat_v1(final)
            if created is None or not os.path.samestat(created, final):
                raise OSError("binding validation record 原子发布身份无效")
            readback = _read_deployment_regular_v1(
                logical_path,
                mode=_BINDING_RECORD_MODE,
                maximum_bytes=_MAX_BINDING_RECORD_BYTES,
                deployment_paths=deployment_paths,
            )
            if not hmac.compare_digest(readback, payload):
                raise OSError("binding validation record 发布后从目标重新读取的内容不一致")
            if backend_readable:
                with os.fdopen(os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC,
                                       dir_fd=parent.descriptor), "rb") as published:
                    if not os.path.samestat(final, os.fstat(published.fileno())):
                        raise OSError("binding validation record ACL 回读身份变化")
                    require_backend_binding_acl_v1(published.fileno(), access=4,
                                                  application_uid=read_application_reader_uid_v1(deployment_paths))
            publication = BindingValidationRecordPublicationV1(
                binding_id=binding_id,
                device=final.st_dev,
                inode=final.st_ino,
                size=final.st_size,
                mtime_ns=final.st_mtime_ns,
                ctime_ns=final.st_ctime_ns,
                payload_sha256=_digest_v1(payload),
            )
        except (BindingProbeFailure, OSError, TypeError, ValueError) as exc:
            if formal_created and created is not None:
                with suppress(OSError):
                    named_target = os.stat(target, dir_fd=parent.descriptor, follow_symlinks=False)
                    if os.path.samestat(created, named_target):
                        os.unlink(target, dir_fd=parent.descriptor)
                        os.fsync(parent.descriptor)
            if created is not None:
                with suppress(OSError):
                    named = os.stat(pending, dir_fd=parent.descriptor, follow_symlinks=False)
                    if os.path.samestat(created, named):
                        os.unlink(pending, dir_fd=parent.descriptor)
            if isinstance(exc, BindingProbeFailure):
                raise
            raise BindingProbeFailure("binding validation record 原子发布失败") from None
        finally:
            if descriptor is not None:
                with suppress(OSError):
                    os.close(descriptor)
            fcntl.flock(parent.descriptor, fcntl.LOCK_UN)
    if publication is None:  # pragma: no cover - 所有失败分支均在目录锁内抛错
        raise BindingProbeFailure("binding validation record 未形成正式文件身份")
    return publication


def _retract_validation_record_v1(
    publication: BindingValidationRecordPublicationV1,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> None:
    """目录锁内核对路径、inode 与内容，只删除本次发布的正式文件。"""

    if _SAFE_BINDING_ID.fullmatch(publication.binding_id) is None:
        raise BindingProbeFailure("binding validation record 删除身份无效")
    target = f"{publication.binding_id}.json"
    with open_trusted_root_parent_v1(
        deployment_paths.host_path(_BINDING_RECORD_ROOT / "sentinel"),
        **_approved_read_kwargs_v1(deployment_paths),
    ) as (parent, _leaf):
        directory = os.fstat(parent.descriptor)
        if stat.S_IMODE(directory.st_mode) != _BINDING_RECORD_ROOT_MODE:
            raise BindingProbeFailure("binding validation record 根权限与登记值不一致")
        fcntl.flock(parent.descriptor, fcntl.LOCK_EX)
        descriptor: int | None = None
        try:
            descriptor = os.open(
                target,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC,
                dir_fd=parent.descriptor,
            )
            before = os.fstat(descriptor)
            _validate_binding_record_stat_v1(before)
            if not _publication_matches_stat_v1(publication, before):
                raise BindingProbeFailure("正式绑定验证记录已被替换，拒绝删除其他文件")
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = os.read(descriptor, min(_READ_CHUNK_BYTES, _MAX_BINDING_RECORD_BYTES + 1 - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
                if total > _MAX_BINDING_RECORD_BYTES:
                    raise BindingProbeFailure("正式绑定验证记录容量无效")
            after = os.fstat(descriptor)
            if not _publication_matches_stat_v1(publication, after) or not os.path.samestat(before, after):
                raise BindingProbeFailure("正式绑定验证记录读取期间发生变化")
            if not hmac.compare_digest(_digest_v1(b"".join(chunks)), publication.payload_sha256):
                raise BindingProbeFailure("正式绑定验证记录内容不等于本次发布内容")
            named = os.stat(target, dir_fd=parent.descriptor, follow_symlinks=False)
            if not _publication_matches_stat_v1(publication, named):
                raise BindingProbeFailure("正式绑定验证记录路径已指向其他文件")
            os.unlink(target, dir_fd=parent.descriptor)
            os.fsync(parent.descriptor)
        except FileNotFoundError:
            raise BindingProbeFailure("本次正式绑定验证记录已经不存在") from None
        except OSError:
            raise BindingProbeFailure("本次正式绑定验证记录无法安全删除") from None
        finally:
            if descriptor is not None:
                with suppress(OSError):
                    os.close(descriptor)
            fcntl.flock(parent.descriptor, fcntl.LOCK_UN)


def _publication_matches_stat_v1(
    publication: BindingValidationRecordPublicationV1,
    value: os.stat_result,
) -> bool:
    """比较本次发布记录与一个内核文件身份的全部稳定字段。"""

    return (
        value.st_dev == publication.device
        and value.st_ino == publication.inode
        and value.st_size == publication.size
        and value.st_mtime_ns == publication.mtime_ns
        and value.st_ctime_ns == publication.ctime_ns
    )


def _require_current_provider_digest_v1(expected: str, *, deployment_paths: DeploymentPathsV1) -> None:
    """在正式文件换名前复核同一实例入口；不能回读其他安装的全局入口。"""

    current = _digest_v1(
        _read_deployment_regular_v1(
            _ENTRYPOINT,
            mode=_ENTRYPOINT_MODE,
            maximum_bytes=_MAX_ENTRYPOINT_BYTES,
            deployment_paths=deployment_paths,
        )
    )
    if not hmac.compare_digest(current, expected):
        raise BindingProbeFailure("provider 在 binding validation record 发布前发生变化")


def _validate_binding_record_stat_v1(value: os.stat_result) -> None:
    """要求绑定验证记录为 root:root、0440、单链接普通文件。"""

    if (
        not stat.S_ISREG(value.st_mode)
        or value.st_nlink != 1
        or value.st_uid != 0
        or value.st_gid != 0
        or stat.S_IMODE(value.st_mode) != _BINDING_RECORD_MODE
    ):
        raise OSError("binding validation record 身份无效")


def _run_fixed_v1(
    command: HostProbeCommandV1,
    *,
    accepted_codes: frozenset[int],
    input_bytes: bytes = b"",
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> subprocess.CompletedProcess[bytes]:
    """以固定 cwd/env、无 shell、不向子进程提供 stdin 和有界输出执行 provider 内建 argv。"""

    if not isinstance(command, HostProbeCommandV1):
        raise BindingProbeFailure("固定宿主命令类型无效")
    if command.executable == str(_VISUDO):
        verified_command = _visudo_command_v1(deployment_paths=deployment_paths)
    elif command.executable == str(_SETPRIV):
        separator = command.argv.index("--")
        verified_command = _setpriv_command_v1(
            command.argv[separator + 1 :], deployment_paths=deployment_paths,
        )
    else:
        raise BindingProbeFailure("固定宿主命令类型无效")
    if input_bytes or command.argv != verified_command.argv:
        raise BindingProbeFailure("固定宿主命令输入无效")
    try:
        return read_host_query_v1(
            verified_command.argv, accepted_codes=accepted_codes, deployment_paths=deployment_paths,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        raise BindingProbeFailure("固定宿主命令不可执行或结果无效") from None


def _decode_json_v1(raw: bytes) -> object:
    """在字节入口严格解码 UTF-8，并将严格 JSON 失败映射为本边界异常。"""

    try:
        return loads_strict_json(raw.decode("utf-8", errors="strict"))
    except (UnicodeError, StrictJsonError):
        raise BindingProbeFailure("JSON 无效") from None


def _require_mapping_object_v1(value: object, *, label: str) -> Mapping[str, object]:
    """要求外部 JSON 对象且键均为非空字符串。"""

    if not isinstance(value, Mapping) or any(not isinstance(key, str) or not key for key in value):
        raise BindingProbeFailure(f"{label} 不是有效对象")
    return value


def _required_mapping_v1(value: Mapping[str, object], name: str) -> Mapping[str, object]:
    """从对象读取一个必需子对象。"""

    return _require_mapping_object_v1(value.get(name), label=name)


def _required_sha256_v1(value: Mapping[str, object], name: str) -> str:
    """读取一个小写 SHA-256 字段。"""

    item = value.get(name)
    if not isinstance(item, str) or _SHA256_TEXT.fullmatch(item) is None:
        raise BindingProbeFailure(f"{name} 不是 SHA-256")
    return item


def _canonical_digest_v1(value: Mapping[str, object]) -> str:
    """返回受限内部 JSON 值的 RFC 8785 SHA-256。"""

    return _digest_v1(canonical_json_bytes_v1(value))


def _digest_v1(value: bytes) -> str:
    """返回 exact bytes 的 SHA-256 文本。"""

    return "sha256:" + hashlib.sha256(value).hexdigest()


__all__ = ["LinuxBindingProbeHostV1"]


def _approved_read_kwargs_v1(deployment_paths: DeploymentPathsV1) -> dict[str, ApprovedIsolatedRootV1]:
    """只向隔离受管读写传递批准根能力；生产调用保持既有参数形状。"""

    return {"approved_root": deployment_paths.approved_root} if deployment_paths.approved_root else {}


def _read_deployment_regular_v1(
    path: Path,
    *,
    mode: int,
    maximum_bytes: int,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> bytes:
    """映射受管宿主文件并稳定读取，系统可执行物仍按原 root 父链核验。"""

    mapped = deployment_paths.host_path(path)
    root = deployment_paths.run_root
    if root is not None and mapped.is_relative_to(root):
        return read_trusted_root_regular_v1(
            mapped, mode=mode, maximum_bytes=maximum_bytes, approved_root=deployment_paths.approved_root)
    return read_trusted_root_regular_v1(mapped, mode=mode, maximum_bytes=maximum_bytes)
