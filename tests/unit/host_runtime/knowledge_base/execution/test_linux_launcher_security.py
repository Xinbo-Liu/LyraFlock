"""验证 Linux launcher 的短时上下文与 systemd 最小提权边界。"""

from __future__ import annotations

import array
import json
import os
import socket
import subprocess
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from types import MappingProxyType, SimpleNamespace
from typing import Literal, Never, cast
from unittest.mock import Mock

import pytest

from agent_contracts.deployment.knowledge_instance import KnowledgeInstanceResourcesV1
from agent_contracts.deployment.runtime_layout import (
    HOST_CONTROL_SECURE_PATH_V1,
    HOST_PYTHON312_EXECUTABLE_PATH,
    KNOWLEDGE_CONTROL_BINDING_FILE_MODE_V1,
    KNOWLEDGE_HOST_PYTHON_ISOLATION_ARGUMENT_V1,
    KNOWLEDGE_KBCTL_CONTAINER_USER_V1,
    KNOWLEDGE_KBCTL_UID_V1,
    KNOWLEDGE_MAINTENANCE_ACCOUNT_NAME_V1,
    KNOWLEDGE_MAINTENANCE_UID_V1,
    KNOWLEDGE_MANAGED_UNIT_PREFIX_V1,
    KNOWLEDGE_OPERATOR_GID_V1,
    KNOWLEDGE_OPERATOR_GROUP_NAME_V1,
    KNOWLEDGE_SERVICE_GID_V1,
    KNOWLEDGE_SERVICE_GROUP_NAME_V1,
    SYSTEMD_UNIT_ROOT_PATH,
)
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from knowledge_base.adapters.execution import linux_launcher as linux_launcher_adapter
from knowledge_base.adapters.execution import linux_task_engine as task_engine_adapter
from knowledge_base.adapters.execution import task_records as _records
from knowledge_base.adapters.execution import task_runtime_files as _task_files
from knowledge_base.adapters.execution.container_policy import (
    LYRAFLOCK_KB_EXCLUSIVE_LABEL_NAMESPACES_V1,
    LYRAFLOCK_KB_IMMUTABLE_IMAGE_LABEL_FIELDS_V1,
)
from knowledge_base.adapters.execution.deployment_paths import PRODUCTION_DEPLOYMENT_PATHS_V1, DeploymentPathsV1
from knowledge_base.adapters.execution.linux_task_engine import PosixDockerOneShotHostTaskEngineV1
from knowledge_base.adapters.execution.one_shot_docker_drivers import (
    registered_one_shot_docker_drivers_v1,
)
from knowledge_base.adapters.governance.binding_record_verifier import RootRuntimeBindingRecordVerifierV1
from knowledge_base.application.control.local_launcher import LinuxLocalLauncherV1, build_local_command_plan_v1
from knowledge_base.domain.build.build_broker import (
    ImportBuildOperationKindV1,
    ImportBuildWorkerInputV1,
    ImportPackageIdentityContextBindingV1,
    KnowledgeBuildIdentityContextBindingV1,
)
from knowledge_base.domain.execution.execution_output import AttachedControlOutputV1, KbctlExecutionEnvelopeV1
from knowledge_base.domain.execution.local_launcher import (
    LauncherContextV1,
    LauncherTerminationRequestedV1,
    LocalCommandFamilyV1,
    LocalCommandPlanV1,
    LocalLauncherFailure,
    ManagementFollowUpV1,
    OneShotBrokerActionV1,
    OneShotBrokerRequestV1,
    OneShotContainerLifecycleV1,
    OneShotDeadlineStateV1,
    OneShotDirectTaskTypeV1,
    OneShotDispatchModeV1,
    OneShotPreflightResultV1,
    OneShotProducerResultStateV1,
    OneShotRuntimeObservationV1,
    OneShotTaskInputV1,
    VerifiedRuntimeBindingRecordV1,
    one_shot_dispatch_ref_v1,
)
from knowledge_base.domain.execution.one_shot_observation import (
    task_result_field_names_digest_v1,
)
from knowledge_base.domain.execution.service_endpoints import ImportProcessingSlotV1
from knowledge_base.domain.foundation.version import (
    KnowledgeContractBaselineV1,
    selected_knowledge_base_contract_version_v1,
)
from knowledge_base.domain.governance.control import AdministrativeProcessingKindV1, InternalDueTaskSetV1
from knowledge_base.domain.governance.deletion_claim import DeletionClaimInspectionV1
from knowledge_base.domain.governance.outbox import OutboxTaskTypeV1
from knowledge_base.ports.local_launcher import (
    DIRECT_ONE_SHOT_SERVER_LABEL_FIELDS_V1,
    ONE_SHOT_SERVER_LABEL_FIELDS_V1,
    AuthenticatedLocalCallerV1,
    FrozenOneShotProducerRegistryPort,
    KbctlContainerSpecV1,
    LauncherWorkspaceV1,
    LocalCallerSourceV1,
    OneShotAuthoritativeObservationResultV1,
    OneShotAuthoritativeObservationSpecV1,
    OneShotDirectHostLaunchSpecV1,
    OneShotHostLaunchSpecV1,
    OneShotHostObservationQueryV1,
    OneShotHostObservationResultV1,
    OneShotHostTaskEnginePort,
    OneShotProducerProfileV1,
)
from runtime_control.docker import (
    DockerClientEnvironmentV1,
    DockerContainerSpecV1,
    DockerEntrypointResolutionV1,
    DockerExecutionGuardV1,
    DockerExecutorFailure,
    DockerNetworkPlanV1,
    DockerTmpfsModeV1,
    DockerTmpfsOptionV1,
    DockerTmpfsTargetV1,
    PosixBoundedDockerExecutorV1,
)
from tests.repository_test_support import REPOSITORY_ROOT
from tests.unit.host_runtime.knowledge_base.execution._linux_launcher_security_test_support import (
    _DIGEST_A,
    _DIGEST_B,
    _INVOCATION_REF,
    _VERSION_BASELINE,
    _engine_profile_v1,
)
from tests.unit.knowledge_base._version_test_support import (
    GENERIC_DOCUMENT_VERSION,
)

_NOW = datetime(2026, 8, 30, 8, 0, tzinfo=UTC)
_CONTAINER_ID = "c" * 64
_OUTBOX_REF = "018f0a12-3458-7abc-8123-456789abcdef"
_OPERATION_REF = "018f0a12-3456-7abc-8123-456789abcdef"
_HOST_BOOT_ID = "12345678-1234-4234-8234-123456789abc"


def test_launcher_identity_separates_service_and_operator_roles() -> None:
    """服务账户、维护账户与操作组保持独立，容器身份和绑定文件权限遵守部署合同。"""

    assert f"{KNOWLEDGE_KBCTL_UID_V1}:{KNOWLEDGE_SERVICE_GID_V1}" == KNOWLEDGE_KBCTL_CONTAINER_USER_V1
    assert KNOWLEDGE_CONTROL_BINDING_FILE_MODE_V1 == 0o440
    assert KNOWLEDGE_KBCTL_UID_V1 != KNOWLEDGE_MAINTENANCE_UID_V1
    assert KNOWLEDGE_SERVICE_GID_V1 != KNOWLEDGE_OPERATOR_GID_V1
    assert KNOWLEDGE_MAINTENANCE_ACCOUNT_NAME_V1 == "lyraflock_kb_maintenance"
    assert KNOWLEDGE_SERVICE_GROUP_NAME_V1 == "lyraflock_kb_service"
    assert KNOWLEDGE_OPERATOR_GROUP_NAME_V1 == "lyraflock_kb_operator"


def test_management_followup_units_are_selected_from_typed_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """维护与操作处理单元只由冻结类型和值生成，不接受自由 kind 字符串。"""

    units: list[str] = []
    monkeypatch.setattr(linux_launcher_adapter, "_require_physical_root_v1", lambda: None)
    monkeypatch.setattr(
        linux_launcher_adapter, "_start_followup_unit_v1", lambda unit, **_kwargs: units.append(unit),
    )

    monkeypatch.setattr(linux_launcher_adapter, "_require_followup_service_v1", lambda _task, **_kwargs: None)
    linux_launcher_adapter.start_task_followup_v1(OutboxTaskTypeV1.QDRANT_CONTROL)
    operation_ref = "018f0a12-3456-7abc-8123-456789abcdef"
    for kind in AdministrativeProcessingKindV1:
        linux_launcher_adapter.start_processing_followup_v1(
            ManagementFollowUpV1(operation_ref, kind)
        )

    assert units == [
        KNOWLEDGE_MANAGED_UNIT_PREFIX_V1 + InternalDueTaskSetV1.QDRANT_CONTROL.unit_code + ".service",
        *(
            KNOWLEDGE_MANAGED_UNIT_PREFIX_V1 + kind.template_unit_code + operation_ref + ".service"
            for kind in AdministrativeProcessingKindV1
        ),
    ]
    with pytest.raises(LocalLauncherFailure, match="management_followup_invalid"):
        # 负向类型测试：将非处理计划对象送入启动入口验证拒绝。
        linux_launcher_adapter.start_processing_followup_v1(object())  # type: ignore[arg-type]


_ARGUMENTS = (
    "space.close.v1",
    "--operation-ref",
    _OPERATION_REF,
    "--space-ref",
    _OUTBOX_REF,
    "--expected-access-revision",
    "1",
)


class _LauncherImageProbe:
    """提供主 launcher 镜像选择所需的两次只读 Docker 结果。"""

    def __init__(
        self,
        inspection: object,
        *,
        repositories: tuple[str, ...] = ("example.invalid/lyraflock-kb/project",),
    ) -> None:
        self._inspection = inspection
        self._repositories = repositories
        self.calls: list[tuple[str, ...]] = []

    def __call__(
        self,
        arguments: linux_launcher_adapter.HostLauncherCommandV1,
        *,
        timeout_seconds: int,
    ) -> subprocess.CompletedProcess[str]:
        command = arguments.argv
        self.calls.append(command)
        assert timeout_seconds == 30
        if command[1:3] == ("image", "ls"):
            # 按摘要导入且没有 tag 的真实镜像只在 --all 清单出现。
            stdout = (
                "\n".join(json.dumps({"Digest": _DIGEST_A, "Repository": name}) for name in self._repositories)
                if "--all" in command else ""
            )
        else:
            assert command[1:3] == ("image", "inspect")
            stdout = json.dumps(self._inspection)
        return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")


def _launcher_runtime_v1() -> linux_launcher_adapter.PosixDockerLauncherRuntimeV1:
    """构造只调用镜像选择方法的真实 launcher runtime。"""

    return linux_launcher_adapter.PosixDockerLauncherRuntimeV1(
        binding_verifier=RootRuntimeBindingRecordVerifierV1({}),
    )


class _RecordingDockerExecutorV1(PosixBoundedDockerExecutorV1):
    """只记录 launcher 到共享执行器的边界，不复制 Docker 命令行为。"""

    def __init__(self) -> None:
        super().__init__(
            docker_binary=Path("/usr/bin/docker"),
            client_environment=DockerClientEnvironmentV1.LOCAL_UNIX_SOCKET,
        )
        self.created_spec: DockerContainerSpecV1 | None = None
        self.preflighted_spec: DockerContainerSpecV1 | None = None
        self.verified_spec: DockerContainerSpecV1 | None = None
        self.attached: list[tuple[str, int]] = []
        self.removed: list[str] = []
        self.owner_lookups: list[tuple[str, Mapping[str, str]]] = []
        self.create_failure_code: str | None = None
        self.preflight_failure_code: str | None = None
        self.verification_failure: BaseException | None = None
        self.owned_ids: tuple[str, ...] = ()
        self.remove_result = True

    def require_image_volume_targets_covered(
        self,
        spec: DockerContainerSpecV1,
        *,
        guard: DockerExecutionGuardV1 | None = None,
    ) -> None:
        assert guard is None
        self.preflighted_spec = spec
        if self.preflight_failure_code is not None:
            raise DockerExecutorFailure(self.preflight_failure_code)

    def create(
        self,
        spec: DockerContainerSpecV1,
        *,
        guard: DockerExecutionGuardV1 | None = None,
    ) -> str:
        assert guard is None
        self.created_spec = spec
        if self.create_failure_code is not None:
            raise DockerExecutorFailure(self.create_failure_code)
        return _CONTAINER_ID

    def verify_created(
        self,
        container_id: str,
        spec: DockerContainerSpecV1,
        *,
        expected_network_plan: DockerNetworkPlanV1 | None = None,
        guard: DockerExecutionGuardV1 | None = None,
    ) -> None:
        assert container_id == _CONTAINER_ID
        assert expected_network_plan is None
        assert guard is None
        self.verified_spec = spec
        if self.verification_failure is not None:
            raise self.verification_failure

    def start_attached(self, container_id: str, *, timeout_seconds: int) -> subprocess.CompletedProcess[str]:
        self.attached.append((container_id, timeout_seconds))
        return subprocess.CompletedProcess((), 23, "", "")

    def remove_and_require_absent(self, container_id: str) -> bool:
        self.removed.append(container_id)
        return self.remove_result

    def find_owned_container_ids(
        self,
        *,
        image_reference: str,
        labels: Mapping[str, str],
    ) -> tuple[str, ...]:
        self.owner_lookups.append((image_reference, labels))
        return self.owned_ids


def _kbctl_container_spec_v1(*, with_broker: bool = False) -> KbctlContainerSpecV1:
    workspace = LauncherWorkspaceV1(
        invocation_ref=_INVOCATION_REF,
        request_file=Path("/run/lyraflock-kb/kbctl-request") / _INVOCATION_REF / "request.json",
        context_file=Path("/run/lyraflock-kb/kbctl-context") / _INVOCATION_REF / "launcher-context.json",
        baseline_file=Path("/run/lyraflock-kb/version-baseline.json"),
        secret_file=Path("/run/lyraflock-kb/secrets") / _INVOCATION_REF / "postgres_control_service_credentials",
        secret_target=PurePosixPath("/run/secrets/postgres_control_service_credentials"),
    )
    return KbctlContainerSpecV1(
        invocation_ref=_INVOCATION_REF,
        image_reference="example.invalid/lyraflock-kb/project@" + _DIGEST_A,
        image_manifest_digest=_DIGEST_A,
        plan=build_local_command_plan_v1(_ARGUMENTS),
        workspace=workspace,
        container_name="lyraflock-kb-kbctl-" + _INVOCATION_REF.replace("-", ""),
        network_name="knowledge_data",
        network_address="172.30.1.80",
        broker_socket=(
            Path("/run/lyraflock-kb/task-broker") / _INVOCATION_REF / "broker.sock" if with_broker else None
        ),
    )


@pytest.mark.parametrize(
    "arguments",
    [
        pytest.param(
            ("internal", "process-import-package", "--operation-ref", _OPERATION_REF), id="import",
        ),
        pytest.param(InternalDueTaskSetV1.EVALUATION.arguments, id="evaluation"),
        pytest.param(_ARGUMENTS, id="administrative"),
    ],
)
@pytest.mark.parametrize("times_out", [False, True], ids=["exit-code", "timeout"])
def test_launcher_runtime_passes_command_budget_through_real_docker_executor(
    arguments: tuple[str, ...], times_out: bool,
) -> None:
    """实际命令预算必须穿过真实执行器；仅替换 Docker 进程，检查退出码及超时仍能到达上层。"""
    calls: list[tuple[tuple[str, ...], int, bool]] = []

    def run(argv: Sequence[str], timeout_seconds: int, check: bool) -> subprocess.CompletedProcess[str]:
        calls.append((tuple(argv), timeout_seconds, check))
        if times_out:
            raise subprocess.TimeoutExpired(argv, timeout_seconds)
        return subprocess.CompletedProcess(argv, 17, "", "")

    plan = build_local_command_plan_v1(arguments)
    endpoints = PRODUCTION_DEPLOYMENT_PATHS_V1.service_endpoints
    network = (endpoints.import_network_addresses(ImportProcessingSlotV1.FIRST)[0]
               if plan.uses_import_control_slot else endpoints.control_container_network_address)
    spec = replace(_kbctl_container_spec_v1(), plan=plan, network_name=network[0], network_address=network[1])
    runtime = linux_launcher_adapter.PosixDockerLauncherRuntimeV1(
        binding_verifier=RootRuntimeBindingRecordVerifierV1({}),
        docker_executor=PosixBoundedDockerExecutorV1(docker_binary=Path("/usr/bin/docker"), command_runner=run),
    )

    if times_out:
        with pytest.raises(LocalLauncherFailure, match="^launcher_timeout$"):
            runtime.start_container(_CONTAINER_ID, spec=spec)
    else:
        assert runtime.start_container(_CONTAINER_ID, spec=spec) == AttachedControlOutputV1(17, b"")

    assert calls == [((str(Path("/usr/bin/docker")), "start", "--attach", _CONTAINER_ID),
                      plan.maximum_runtime_seconds, False)]


@pytest.mark.parametrize("canonical_digest", (True, False), ids=("canonical-digest", "missing-digest-prefix"))
def test_main_launcher_delegates_one_typed_docker_lifecycle(
    monkeypatch: pytest.MonkeyPatch, *, canonical_digest: bool,
) -> None:
    """主启动器只委托规范规格的 Docker 生命周期，裸摘要在检查镜像前拒绝。"""
    executor = _RecordingDockerExecutorV1()
    runtime = linux_launcher_adapter.PosixDockerLauncherRuntimeV1(
        binding_verifier=RootRuntimeBindingRecordVerifierV1({}),
        docker_executor=executor,
    )
    broker_probes: list[Path] = []
    monkeypatch.setattr(linux_launcher_adapter, "_require_broker_socket_v1", broker_probes.append)
    launcher_spec = _kbctl_container_spec_v1(with_broker=True)

    if not canonical_digest:
        raw_digest = launcher_spec.image_manifest_digest.removeprefix("sha256:")
        launcher_spec = replace(launcher_spec, image_manifest_digest=raw_digest,
                                image_reference=launcher_spec.image_reference.rpartition("@")[0] + "@" + raw_digest)
        with pytest.raises(LocalLauncherFailure, match="^launcher_container_profile_mismatch$"):
            runtime.create_container(launcher_spec)
        assert broker_probes == []
        assert executor.preflighted_spec is None
        assert executor.created_spec is None
        return

    assert runtime.create_container(launcher_spec) == _CONTAINER_ID
    assert runtime.start_container(_CONTAINER_ID, spec=launcher_spec) == AttachedControlOutputV1(23, b"")
    runtime.remove_container(_CONTAINER_ID)

    docker_spec = executor.created_spec
    assert docker_spec is executor.verified_spec
    assert docker_spec is executor.preflighted_spec
    assert docker_spec is not None
    assert docker_spec.container_name == launcher_spec.container_name
    assert docker_spec.entrypoint == ("kbctl", *_ARGUMENTS)
    assert docker_spec.entrypoint_resolution is DockerEntrypointResolutionV1.IMAGE_PATH
    assert (docker_spec.uid, docker_spec.gid) == (KNOWLEDGE_KBCTL_UID_V1, KNOWLEDGE_SERVICE_GID_V1)
    assert (docker_spec.cpu_limit, docker_spec.memory_limit, docker_spec.pids_limit) == ("1", "1GiB", 128)
    assert docker_spec.labels == {
        "com.lyraflock-kb.invocation-ref": _INVOCATION_REF,
        "com.lyraflock-kb.resource-owner": "kbctl-launcher-v1",
    }
    assert docker_spec.exclusive_label_namespaces == LYRAFLOCK_KB_EXCLUSIVE_LABEL_NAMESPACES_V1
    assert docker_spec.inherited_image_label_fields == LYRAFLOCK_KB_IMMUTABLE_IMAGE_LABEL_FIELDS_V1
    assert LYRAFLOCK_KB_EXCLUSIVE_LABEL_NAMESPACES_V1 == ("com.lyraflock-kb.",)
    assert frozenset(
        {
            "com.lyraflock-kb.build-input-manifest-digest",
            "com.lyraflock-kb.image-code",
            "com.lyraflock-kb.project-runtime-wheel-sha256",
        }
    ) == LYRAFLOCK_KB_IMMUTABLE_IMAGE_LABEL_FIELDS_V1
    assert docker_spec.network_plan.network_addresses == (("knowledge_data", "172.30.1.80"),)
    assert len(docker_spec.tmpfs_mounts) == 1
    tmpfs = docker_spec.tmpfs_mounts[0]
    assert (tmpfs.target, tmpfs.size_mib, tmpfs.uid, tmpfs.gid, tmpfs.mode) == (
        DockerTmpfsTargetV1.TEMPORARY,
        256,
        KNOWLEDGE_KBCTL_UID_V1,
        KNOWLEDGE_SERVICE_GID_V1,
        DockerTmpfsModeV1.OWNER_ONLY,
    )
    assert tmpfs.options == (
        DockerTmpfsOptionV1.NODEV,
        DockerTmpfsOptionV1.NOEXEC,
        DockerTmpfsOptionV1.NOSUID,
    )
    assert {(mount.target, mount.writable) for mount in docker_spec.mounts} == {
        ("/run/lyraflock-kb/request.json", False),
        ("/run/lyraflock-kb/launcher-context.json", False),
        ("/run/lyraflock-kb/knowledge-service-endpoints.json", False),
        ("/run/lyraflock-kb/version-baseline.json", False),
        ("/run/secrets/postgres_control_service_credentials", False),
        ("/run/lyraflock-kb/host-broker.sock", True),
    }
    assert broker_probes == [launcher_spec.broker_socket]
    assert executor.attached == [(_CONTAINER_ID, 900)]
    assert executor.removed == [_CONTAINER_ID]


def test_kb_container_policy_allows_only_declared_image_labels() -> None:
    """KB 策略允许三项受证明镜像标签继承，并拒绝独占前缀内的其他标签。"""

    image_reference = "registry.invalid/project@sha256:" + "a" * 64
    owner_labels = {
        "com.lyraflock-kb.invocation-ref": "018f0a12-3457-7abc-8123-456789abcdef",
        "com.lyraflock-kb.resource-owner": "kbctl-launcher-v1",
    }
    image_labels = {
        "com.lyraflock-kb.build-input-manifest-digest": "sha256:" + "b" * 64,
        "com.lyraflock-kb.image-code": "project-service",
        "com.lyraflock-kb.project-runtime-wheel-sha256": "sha256:" + "c" * 64,
    }
    observed_labels = {**owner_labels, **image_labels}

    def run(arguments: Sequence[str], _timeout: int, _check: bool) -> subprocess.CompletedProcess[str]:
        document = {
            "Id": _CONTAINER_ID,
            "Config": {"Image": image_reference, "Labels": observed_labels.copy()},
        }
        return subprocess.CompletedProcess(arguments, 0, json.dumps([document]), "")

    executor = PosixBoundedDockerExecutorV1(
        docker_binary=Path("/usr/bin/docker"),
        command_runner=run,
    )
    executor.verify_owned_container_identity(
        _CONTAINER_ID,
        image_reference=image_reference,
        labels=owner_labels,
        exclusive_label_namespaces=LYRAFLOCK_KB_EXCLUSIVE_LABEL_NAMESPACES_V1,
        inherited_image_label_fields=LYRAFLOCK_KB_IMMUTABLE_IMAGE_LABEL_FIELDS_V1,
    )

    observed_labels["com.lyraflock-kb.unowned"] = "must-be-rejected"
    with pytest.raises(DockerExecutorFailure, match="container_owner_lookup_unavailable"):
        executor.verify_owned_container_identity(
            _CONTAINER_ID,
            image_reference=image_reference,
            labels=owner_labels,
            exclusive_label_namespaces=LYRAFLOCK_KB_EXCLUSIVE_LABEL_NAMESPACES_V1,
            inherited_image_label_fields=LYRAFLOCK_KB_IMMUTABLE_IMAGE_LABEL_FIELDS_V1,
        )


def test_main_launcher_cleans_exact_id_after_shared_profile_rejection() -> None:
    """验证共享 profile 回读失败后仅清理精确容器 ID。"""
    executor = _RecordingDockerExecutorV1()
    executor.verification_failure = DockerExecutorFailure("container_profile_mismatch")
    runtime = linux_launcher_adapter.PosixDockerLauncherRuntimeV1(
        binding_verifier=RootRuntimeBindingRecordVerifierV1({}),
        docker_executor=executor,
    )

    with pytest.raises(LocalLauncherFailure) as failure:
        runtime.create_container(_kbctl_container_spec_v1())

    assert failure.value.failure_code == "launcher_container_profile_mismatch"
    assert executor.removed == [_CONTAINER_ID]


def test_main_launcher_rejects_uncovered_image_volume_before_create_or_cleanup() -> None:
    """镜像声明卷预检失败时 daemon 尚未接收 create，也不得误删旧 owner。"""

    executor = _RecordingDockerExecutorV1()
    executor.preflight_failure_code = "container_profile_mismatch"
    runtime = linux_launcher_adapter.PosixDockerLauncherRuntimeV1(
        binding_verifier=RootRuntimeBindingRecordVerifierV1({}),
        docker_executor=executor,
    )

    with pytest.raises(LocalLauncherFailure) as failure:
        runtime.create_container(_kbctl_container_spec_v1())

    assert failure.value.failure_code == "launcher_container_profile_mismatch"
    assert executor.preflighted_spec is not None
    assert executor.created_spec is None
    assert executor.owner_lookups == []
    assert executor.removed == []


def test_main_launcher_recovers_owned_container_after_unknown_create_result() -> None:
    """验证创建结果未知时按独占标签找回并清理本次容器。"""
    executor = _RecordingDockerExecutorV1()
    executor.create_failure_code = "container_create_result_invalid"
    executor.owned_ids = (_CONTAINER_ID,)
    runtime = linux_launcher_adapter.PosixDockerLauncherRuntimeV1(
        binding_verifier=RootRuntimeBindingRecordVerifierV1({}),
        docker_executor=executor,
    )

    with pytest.raises(LocalLauncherFailure) as failure:
        runtime.create_container(_kbctl_container_spec_v1())

    assert failure.value.failure_code == "launcher_container_create_failed"
    assert executor.owner_lookups == [
        (
            "example.invalid/lyraflock-kb/project@" + _DIGEST_A,
            {
                "com.lyraflock-kb.invocation-ref": _INVOCATION_REF,
                "com.lyraflock-kb.resource-owner": "kbctl-launcher-v1",
            },
        )
    ]
    assert executor.removed == [_CONTAINER_ID]


@pytest.mark.parametrize("cleanup_succeeds", (True, False))
def test_main_launcher_recovers_exact_create_owner_on_termination(cleanup_succeeds: bool) -> None:
    """create 回执未知的停止仍核对原镜像及两项独占标签，不把未知资源留给泛化回收。"""
    stop = LauncherTerminationRequestedV1(15)

    class Executor(_RecordingDockerExecutorV1):
        def create(self, spec: DockerContainerSpecV1, *, guard: DockerExecutionGuardV1 | None = None) -> str:
            super().create(spec, guard=guard)
            raise stop

    executor = Executor()
    executor.owned_ids = (_CONTAINER_ID,)
    executor.remove_result = cleanup_succeeds
    runtime = linux_launcher_adapter.PosixDockerLauncherRuntimeV1(
        binding_verifier=RootRuntimeBindingRecordVerifierV1({}), docker_executor=executor,
    )
    if cleanup_succeeds:
        with pytest.raises(LauncherTerminationRequestedV1) as stopped:
            runtime.create_container(_kbctl_container_spec_v1())
        assert stopped.value is stop
    else:
        with pytest.raises(LocalLauncherFailure, match="launcher_cleanup_failed"):
            runtime.create_container(_kbctl_container_spec_v1())
    assert executor.owner_lookups == [("example.invalid/lyraflock-kb/project@" + _DIGEST_A, {
        "com.lyraflock-kb.invocation-ref": _INVOCATION_REF, "com.lyraflock-kb.resource-owner": "kbctl-launcher-v1",
    })]
    assert executor.removed == [_CONTAINER_ID]


def test_main_launcher_cleans_known_id_before_reraising_unexpected_verify_failure() -> None:
    """验证验证器意外失败时先清理已知容器再重新抛出。"""
    executor = _RecordingDockerExecutorV1()
    executor.verification_failure = RuntimeError("unexpected verifier defect")
    runtime = linux_launcher_adapter.PosixDockerLauncherRuntimeV1(
        binding_verifier=RootRuntimeBindingRecordVerifierV1({}),
        docker_executor=executor,
    )

    with pytest.raises(RuntimeError, match="unexpected verifier defect"):
        runtime.create_container(_kbctl_container_spec_v1())

    assert executor.removed == [_CONTAINER_ID]


def test_main_launcher_surfaces_cleanup_debt_over_profile_failure() -> None:
    """验证清理未完成时优先暴露清理债务而非 profile 原始失败。"""
    executor = _RecordingDockerExecutorV1()
    executor.verification_failure = DockerExecutorFailure("container_profile_mismatch")
    executor.remove_result = False
    runtime = linux_launcher_adapter.PosixDockerLauncherRuntimeV1(
        binding_verifier=RootRuntimeBindingRecordVerifierV1({}),
        docker_executor=executor,
    )

    with pytest.raises(LocalLauncherFailure) as failure:
        runtime.create_container(_kbctl_container_spec_v1())

    assert failure.value.failure_code == "launcher_cleanup_failed"
    assert executor.removed == [_CONTAINER_ID]


@pytest.mark.parametrize(
    "repositories",
    [
        ("example.invalid/lyraflock-kb/project",),
        (
            "mirror.invalid/lyraflock-kb/project",
            "example.invalid/lyraflock-kb/project",
            "mirror.invalid/lyraflock-kb/project",
        ),
        (
            "example.invalid/lyraflock-kb/project",
            "mirror.invalid/lyraflock-kb/project",
            "example.invalid/lyraflock-kb/project",
        ),
    ],
)
def test_main_launcher_resolves_image_through_complete_shared_inspection(
    monkeypatch: pytest.MonkeyPatch,
    repositories: tuple[str, ...],
) -> None:
    """同摘要多别名稳定选择后仍对所选引用执行 inspect，核对 ID、平台与精确 RepoDigest。"""

    reference = "example.invalid/lyraflock-kb/project@" + _DIGEST_A
    probe = _LauncherImageProbe(
        [
            {
                "Architecture": "amd64",
                "Id": _DIGEST_B,
                "Os": "linux",
                "RepoDigests": [f"{repository}@{_DIGEST_A}" for repository in dict.fromkeys(repositories)],
            }
        ],
        repositories=repositories,
    )
    monkeypatch.setattr(linux_launcher_adapter, "_run_checked", probe)

    assert _launcher_runtime_v1().resolve_image_reference(_DIGEST_A) == reference
    assert probe.calls == [
        (
            str(Path("/usr/bin/docker")),
            "image",
            "ls",
            "--all",
            "--digests",
            "--no-trunc",
            "--format",
            "{{json .}}",
        ),
        (str(Path("/usr/bin/docker")), "image", "inspect", reference),
    ]


@pytest.mark.parametrize(
    "inspection",
    [
        [{"Architecture": "amd64", "Os": "linux", "RepoDigests": []}],
        [
            {
                "Architecture": "arm64",
                "Id": _DIGEST_B,
                "Os": "linux",
                "RepoDigests": ["example.invalid/lyraflock-kb/project@" + _DIGEST_A],
            }
        ],
        [
            {
                "Architecture": "amd64",
                "Id": _DIGEST_B,
                "Os": "linux",
                "RepoDigests": ["mirror.invalid/lyraflock-kb/project@" + _DIGEST_A],
            }
        ],
    ],
    ids=["missing-image-id-and-repo-digest", "wrong-architecture", "only-unselected-alias-remains"],
)
def test_main_launcher_maps_shared_image_identity_failure_to_existing_code(
    monkeypatch: pytest.MonkeyPatch,
    inspection: object,
) -> None:
    """共享验证任一失败仍映射为既有 launcher 镜像不可用码。"""

    probe = _LauncherImageProbe(
        inspection,
        repositories=("mirror.invalid/lyraflock-kb/project", "example.invalid/lyraflock-kb/project"),
    )
    monkeypatch.setattr(linux_launcher_adapter, "_run_checked", probe)

    with pytest.raises(LocalLauncherFailure) as failure:
        _launcher_runtime_v1().resolve_image_reference(_DIGEST_A)

    assert failure.value.failure_code == "launcher_image_unavailable"
    assert len(probe.calls) == 2
    assert probe.calls[-1] == (
        str(Path("/usr/bin/docker")), "image", "inspect", "example.invalid/lyraflock-kb/project@" + _DIGEST_A,
    )


def test_broker_transport_never_reconnects_a_closed_invocation() -> None:
    """已连接后关闭的 invocation 立即失败，不进入宿主无人 accept 的第二连接。"""
    transport = linux_launcher_adapter.PosixOneShotBrokerClientTransportV1()
    transport._connected_once = True
    transport.close()
    with pytest.raises(LocalLauncherFailure, match="broker_connection_closed"):
        transport._connect_v1()


@pytest.mark.skipif(sys.platform != "linux", reason="需要 Linux SCM_RIGHTS 与 /proc/self/fd")
def test_malformed_scm_rights_frames_do_not_leak_installed_descriptors() -> None:
    """recvmsg 已安装 FD 后即使 frame 非法，循环拒绝也不得增加进程 FD 数。"""

    before = len(os.listdir("/proc/self/fd"))
    for _index in range(32):
        sender, receiver = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        source, writer = os.pipe()
        try:
            rights = array.array("i", [source]).tobytes()
            sender.sendmsg(
                [b"\x00\x00\x00\x00{}"],
                [(socket.SOL_SOCKET, socket.SCM_RIGHTS, rights)],
            )
            with pytest.raises(LocalLauncherFailure):
                linux_launcher_adapter._receive_broker_frame_v1(receiver)  # noqa: SLF001
        finally:
            sender.close()
            receiver.close()
            os.close(source)
            os.close(writer)
    assert len(os.listdir("/proc/self/fd")) == before


@pytest.mark.skipif(os.name != "posix", reason="需要 AF_UNIX 描述符发送与 ACK")
def test_broker_descriptor_ack_wait_has_a_short_deadline(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """真实 socket 无 ACK 时有界失败并关闭发送 FD，不依赖尚未进入的 seal 复核。"""

    request = OneShotBrokerRequestV1(
        launcher_invocation_ref=_INVOCATION_REF,
        sequence=1,
        action_code=OneShotBrokerActionV1.PREFLIGHT,
        arguments={
            "dispatch_mode": OneShotDispatchModeV1.LAUNCH_ONCE.value,
            "task_code": OutboxTaskTypeV1.QDRANT_CONTROL.value,
        },
    )
    monkeypatch.setattr(linux_launcher_adapter, "_BROKER_ACK_TIMEOUT_SECONDS", 0.05)
    payload = tmp_path / "observation.json"
    payload.write_bytes(b"{}")
    server, client = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    with server, client, payload.open("rb") as source:
        descriptor = linux_launcher_adapter._SealedObservationDescriptorV1(  # noqa: SLF001
            descriptor=os.dup(source.fileno()), snapshot=os.fstat(source.fileno()),
        )
        with pytest.raises(LocalLauncherFailure, match="^broker_response_descriptor_ack_missing$"):
            linux_launcher_adapter._send_broker_response_v1(  # noqa: SLF001
                server,
                request=request,
                result={},
                response_descriptor=descriptor,
            )
        with pytest.raises(OSError):
            os.fstat(descriptor.descriptor)


def _caller_handoff_payload(kind: str) -> bytes:
    """构造精确 caller handoff schema v1 sealed record，供纯解析负向测试复用。"""

    is_sudo = kind == "sudo_operator"
    body: dict[str, object] = {
        "schema_version": 1,
        "caller_kind": kind,
        "launcher_pid": 123,
        "launcher_starttime_ticks": "456",
        "parent_pid": 1,
        "parent_starttime_ticks": "2",
        "parent_executable_device": "8",
        "parent_executable_inode": "9",
        "parent_executable_digest": _DIGEST_A,
        "boot_id": _HOST_BOOT_ID,
        "launcher_digest": _DIGEST_B,
        "sudo_uid": 20001 if is_sudo else None,
        "sudo_gid": 20001 if is_sudo else None,
        "sudo_user": "operator" if is_sudo else None,
        "launcher_argv_digest": _DIGEST_A,
    }
    body["record_digest"] = linux_launcher_adapter._canonical_digest_v1(body)  # noqa: SLF001
    return canonical_json_bytes_v1(body)


@pytest.mark.parametrize("kind", tuple(source.value for source in LocalCallerSourceV1))
def test_caller_handoff_parser_accepts_only_exact_schema_v1_record(kind: str) -> None:
    """FD3 载荷只接受十六字段、规范字节、摘要和来源对应的 sudo 可空规则。"""

    source = LocalCallerSourceV1(kind)
    parsed = linux_launcher_adapter._parse_caller_handoff_record_v1(  # noqa: SLF001
        _caller_handoff_payload(kind),
        expected_source=source,
    )

    assert set(parsed) == linux_launcher_adapter._CALLER_HANDOFF_FIELDS  # noqa: SLF001
    assert linux_launcher_adapter._HANDOFF_FD == 3  # noqa: SLF001
    assert linux_launcher_adapter._MAX_HANDOFF_BYTES == 4096  # noqa: SLF001


@pytest.mark.parametrize("environment_files", [[], [["/tmp/unsafe.env", False]], None])
@pytest.mark.parametrize("instance_id", [None, "acceptance"])
def test_omitted_systemd_environment_files_requires_actual_empty_property(
    environment_files: object, instance_id: str | None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """实际执行器始终查询所属实例；省略空属性时仍需原生数组证明，不能查询默认单元补位。"""
    paths = DeploymentPathsV1(instance_resources=None if instance_id is None else KnowledgeInstanceResourcesV1.create(
        instance_id=instance_id, endpoint_profile="production", source_commit="a" * 40, operator_gid=10270,
    ))
    properties = {name: "" for name in linux_launcher_adapter._SYSTEMD_PROPERTY_FIELDS_V1}
    properties.pop("EnvironmentFiles")
    observed_commands: list[tuple[str, ...]] = []

    def observe(
        arguments: tuple[str, ...], **kwargs: object,
    ) -> subprocess.CompletedProcess[str]:
        assert kwargs["timeout"] == 5
        observed_commands.append(arguments)
        if Path(arguments[0]).name == "systemctl":
            output = "\n".join(f"{key}={value}" for key, value in properties.items())
        else:
            output = json.dumps({"type": "a(sb)", "data": environment_files})
        return subprocess.CompletedProcess(arguments, 0, output, "")

    monkeypatch.setattr(subprocess, "run", observe)
    if environment_files == []:
        result = linux_launcher_adapter._read_systemd_properties_v1(deployment_paths=paths)
        assert result == {**properties, "EnvironmentFiles": ""}
    else:
        with pytest.raises(ValueError, match="systemd environment files"):
            linux_launcher_adapter._read_systemd_properties_v1(deployment_paths=paths)
    assert len(observed_commands) == 2
    unit = paths.systemd_unit(KNOWLEDGE_MANAGED_UNIT_PREFIX_V1 + "maintenance.service")
    assert observed_commands[0][2] == unit
    escaped = "".join(char if char.isascii() and char.isalnum() else f"_{ord(char):02x}" for char in unit)
    assert observed_commands[1][4] == "/org/freedesktop/systemd1/unit/" + escaped
    assert observed_commands[1][-2:] == ("org.freedesktop.systemd1.Service", "EnvironmentFiles")


def test_launcher_read_commands_reject_other_instance_before_execution(monkeypatch: pytest.MonkeyPatch) -> None:
    """命令和执行身份换绑时立即拒绝，不能静默改查默认实例或执行外来单元。"""
    paths = DeploymentPathsV1(instance_resources=KnowledgeInstanceResourcesV1.create(
        instance_id="acceptance", endpoint_profile="production", source_commit="a" * 40, operator_gid=10270,
    ))
    monkeypatch.setattr(subprocess, "run", lambda *_args, **_kwargs: pytest.fail("must reject before execution"))
    for factory in (linux_launcher_adapter._launcher_systemctl_command_v1,
                    linux_launcher_adapter._launcher_environment_files_command_v1):
        with pytest.raises(LocalLauncherFailure, match="launcher_runtime_failed"):
            linux_launcher_adapter._run_checked(factory(deployment_paths=paths), timeout_seconds=5)


@pytest.mark.parametrize(
    "mismatch",
    (
        "extra",
        "digest",
        "sudo_nullability",
        "schema_bool",
        "uint64_number",
        "uint64_leading_zero",
        "uint64_overflow",
    ),
)
def test_caller_handoff_parser_rejects_field_digest_and_nullable_mismatch(
    mismatch: str,
) -> None:
    """任一扩展字段、传输字节变化或 SUDO 三元组错位都在 OS 副作用前拒绝。"""

    document = dict(
        linux_launcher_adapter._decode_unique_object(  # noqa: SLF001
            _caller_handoff_payload("direct_root")
        )
    )
    if mismatch == "extra":
        document["unexpected"] = True
    elif mismatch == "digest":
        document["launcher_pid"] = 124
    elif mismatch == "sudo_nullability":
        document["sudo_uid"] = 20001
    elif mismatch == "schema_bool":
        document["schema_version"] = True
    elif mismatch == "uint64_number":
        document["parent_executable_inode"] = 9
    elif mismatch == "uint64_leading_zero":
        document["parent_executable_inode"] = "09"
    else:
        document["parent_executable_inode"] = "18446744073709551616"
    if mismatch != "digest":
        body = {key: value for key, value in document.items() if key != "record_digest"}
        document["record_digest"] = linux_launcher_adapter._canonical_digest_v1(body)  # noqa: SLF001
    payload = canonical_json_bytes_v1(document)

    with pytest.raises(ValueError):
        linux_launcher_adapter._parse_caller_handoff_record_v1(  # noqa: SLF001
            payload,
            expected_source=LocalCallerSourceV1.DIRECT_ROOT,
        )


def test_preexisting_handoff_failure_never_falls_back_to_first_stage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """固定 FD 已存在即只能消费；无效记录不能关闭后重做未密封身份识别。"""

    monkeypatch.setattr(os, "name", "posix")
    monkeypatch.setattr(linux_launcher_adapter, "_require_launcher_argv_v1", lambda _argv, **_kwargs: None)
    monkeypatch.setattr(linux_launcher_adapter, "_handoff_fd_present_v1", lambda: True)
    monkeypatch.setattr(
        linux_launcher_adapter,
        "_consume_caller_handoff_v1",
        lambda **_kwargs: (_ for _ in ()).throw(LocalLauncherFailure("caller_not_permitted")),
    )
    monkeypatch.setattr(
        linux_launcher_adapter,
        "_build_caller_handoff_v1",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("must not fall back")),
    )

    with pytest.raises(LocalLauncherFailure, match="caller_not_permitted"):
        linux_launcher_adapter.PosixSealedCallerAuthenticatorV1().authenticate_or_exec(
            command_family=LocalCommandFamilyV1.ADMINISTRATIVE_OBSERVATION,
            arguments=("operation", "status", "--operation-ref", _OPERATION_REF),
        )


def test_second_stage_closes_fixed_descriptor_when_cloexec_update_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FD3 一旦被识别为第二阶段能力，即使首个 fcntl 失败也必须尝试关闭。"""

    events: list[tuple[str, int]] = []

    def fail_inheritable(descriptor: int, _inheritable: bool) -> None:
        events.append(("set_inheritable", descriptor))
        raise OSError("fcntl failed")

    monkeypatch.setattr(os, "set_inheritable", fail_inheritable)
    monkeypatch.setattr(os, "close", lambda descriptor: events.append(("close", descriptor)))

    with pytest.raises(OSError, match="fcntl failed"):
        linux_launcher_adapter._consume_caller_handoff_v1(  # noqa: SLF001
            expected_source=LocalCallerSourceV1.DIRECT_ROOT,
            exact_argv=(os.fspath(linux_launcher_adapter._LAUNCHER_PATH),),  # noqa: SLF001
        )

    assert events == [("set_inheritable", 3), ("close", 3)]


def test_first_stage_delegates_only_fixed_sealed_exec_kernel_action(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Windows 纯单测可替换同 PID exec，但不能注入 FD、路径、环境或身份观察。"""

    calls: list[tuple[dict[str, object], tuple[str, ...]]] = []
    handoff = {"schema_version": 1, "caller_kind": "sudo_operator"}

    class _Kernel:
        def exec_same_process_with_sealed_record(
            self,
            *,
            record: Mapping[str, object],
            launcher_argv: tuple[str, ...],
        ) -> Never:
            calls.append((dict(record), launcher_argv))
            raise LocalLauncherFailure("exec_sentinel")

    monkeypatch.setattr(os, "name", "posix")
    monkeypatch.setattr(linux_launcher_adapter, "_require_launcher_argv_v1", lambda _argv, **_kwargs: None)
    monkeypatch.setattr(linux_launcher_adapter, "_handoff_fd_present_v1", lambda: False)
    monkeypatch.setattr(
        linux_launcher_adapter,
        "_build_caller_handoff_v1",
        lambda **_kwargs: handoff,
    )

    with pytest.raises(LocalLauncherFailure, match="exec_sentinel"):
        linux_launcher_adapter.PosixSealedCallerAuthenticatorV1(
            exec_kernel=_Kernel(),
        ).authenticate_or_exec(
            command_family=LocalCommandFamilyV1.ADMINISTRATIVE_OBSERVATION,
            arguments=("operation", "status", "--operation-ref", _OPERATION_REF),
        )

    assert calls == [
        (
            handoff,
            (
                os.fspath(linux_launcher_adapter._LAUNCHER_PATH),  # noqa: SLF001
                "operation",
                "status",
                "--operation-ref",
                _OPERATION_REF,
            ),
        )
    ]


@pytest.mark.skipif(
    os.name != "posix" or not hasattr(os, "memfd_create") or not hasattr(os, "geteuid") or os.geteuid() != 0,
    reason="需要 root Linux 与 Python memfd_create、seals 支持",
)
@pytest.mark.requires_root
@pytest.mark.release
def test_real_linux_memfd_enforces_owner_mode_nlink_capacity_and_four_seals() -> None:
    """真实 Linux 内核对象满足 FD3 读取器要求，少一项 seal 都不能伪装记录。"""

    import fcntl

    payload = _caller_handoff_payload("direct_root")
    descriptor = os.memfd_create(
        "lyraflock-kb-launcher-handoff-v1",
        os.MFD_ALLOW_SEALING | os.MFD_CLOEXEC,
    )
    try:
        os.write(descriptor, payload)
        os.fchown(descriptor, 0, 0)
        os.fchmod(descriptor, 0o400)
        seals = linux_launcher_adapter._required_memfd_seals_v1()  # noqa: SLF001
        fcntl.fcntl(descriptor, fcntl.F_ADD_SEALS, seals)

        assert linux_launcher_adapter._read_sealed_handoff_v1(descriptor) == payload  # noqa: SLF001
    finally:
        os.close(descriptor)


@pytest.mark.skipif(
    os.name != "posix" or not hasattr(os, "memfd_create") or not hasattr(os, "geteuid") or os.geteuid() != 0,
    reason="需要 root Linux 与 Python memfd_create、seals 支持",
)
@pytest.mark.parametrize("mismatch", ("missing_seal", "wrong_mode", "wrong_owner"))
@pytest.mark.requires_root
@pytest.mark.release
def test_real_linux_memfd_rejects_seal_mode_or_owner_mismatch(mismatch: str) -> None:
    """真实内核对象任一权限或密封状态偏离都不能被 FD3 读取器接受。"""

    import fcntl

    payload = _caller_handoff_payload("direct_root")
    descriptor = os.memfd_create(
        "lyraflock-kb-launcher-handoff-v1",
        os.MFD_ALLOW_SEALING | os.MFD_CLOEXEC,
    )
    try:
        os.write(descriptor, payload)
        os.fchown(descriptor, 1 if mismatch == "wrong_owner" else 0, 0)
        os.fchmod(descriptor, 0o600 if mismatch == "wrong_mode" else 0o400)
        seals = linux_launcher_adapter._required_memfd_seals_v1()  # noqa: SLF001
        if mismatch == "missing_seal":
            seals &= ~fcntl.F_SEAL_WRITE
        fcntl.fcntl(descriptor, fcntl.F_ADD_SEALS, seals)

        with pytest.raises(OSError):
            linux_launcher_adapter._read_sealed_handoff_v1(descriptor)  # noqa: SLF001
    finally:
        os.close(descriptor)


@pytest.mark.skipif(sys.platform != "linux", reason="核对真实 Linux /proc 进程参数")
@pytest.mark.parametrize("options,accepted", ((KNOWLEDGE_HOST_PYTHON_ISOLATION_ARGUMENT_V1, True), ("-IBS", False)))
def test_real_process_arguments_require_current_cache_isolation(tmp_path: Path, options: str, accepted: bool) -> None:
    """宿主路径替换到隔离测试目录；原 argv 校验必须接受新参数并拒绝旧参数。"""
    script = tmp_path / "process-identity.py"
    script.write_text(
        "import sys\nfrom pathlib import Path\n"
        f"sys.path.insert(0, {str(REPOSITORY_ROOT / 'src')!r})\n"
        "from knowledge_base.adapters.execution import linux_launcher as launcher\n"
        "launcher._PYTHON_INTERPRETER = Path(sys.executable)\n"
        "launcher._LAUNCHER_PATH = Path(sys.argv[0])\n"
        "try:\n    launcher._require_launcher_argv_v1(tuple(sys.argv))\n"
        "except ValueError:\n    raise SystemExit(78)\n",
        encoding="utf-8",
    )
    completed = subprocess.run(
        (sys.executable, options, str(script), *InternalDueTaskSetV1.DELETION.arguments),
        capture_output=True, check=False, timeout=10,
    )
    assert completed.returncode == (0 if accepted else 78), completed.stderr
    assert completed.stdout == completed.stderr == b""


@pytest.mark.requires_root
@pytest.mark.release
@pytest.mark.skipif(
    os.name != "posix"
    or not hasattr(os, "fork")
    or not hasattr(os, "geteuid")
    or os.geteuid() != 0
    or not Path(HOST_PYTHON312_EXECUTABLE_PATH).is_file(),
    reason="需要 root Linux 与冻结 Python shebang 解释器",
)
def test_real_linux_sealed_handoff_exec_round_trip(tmp_path: Path) -> None:
    """用冻结系统解释器验证 FD3 密封、额外 FD 关闭、仅 PATH 同 PID exec 与二阶段一次消费。"""

    result_path = tmp_path / "sealed-exec-result.json"
    script = tmp_path / "sealed-exec-probe"
    script.write_text(
        f"#!{HOST_PYTHON312_EXECUTABLE_PATH} {KNOWLEDGE_HOST_PYTHON_ISOLATION_ARGUMENT_V1}\n"
        "import fcntl, json, os, stat, sys\n"
        "from pathlib import Path\n"
        "raw = os.pread(3, 4097, 0)\n"
        "record = json.loads(raw)\n"
        "metadata = os.fstat(3)\n"
        "required = fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL\n"
        "assert record == {'expected_pid': os.getpid()}\n"
        "assert stat.S_ISREG(metadata.st_mode) and stat.S_IMODE(metadata.st_mode) == 0o400\n"
        "assert metadata.st_uid == 0 and metadata.st_gid == 0 and metadata.st_nlink == 0\n"
        "assert fcntl.fcntl(3, fcntl.F_GET_SEALS) == required\n"
        f"assert Path('/proc/self/environ').read_bytes() == b'PATH={HOST_CONTROL_SECURE_PATH_V1}\\0'\n"
        "cmdline = Path('/proc/self/cmdline').read_bytes().split(b'\\0')[:-1]\n"
        "assert [item.decode() for item in cmdline] == "
        f"[{str(HOST_PYTHON312_EXECUTABLE_PATH)!r}, {KNOWLEDGE_HOST_PYTHON_ISOLATION_ARGUMENT_V1!r}, "
        "sys.argv[0], sys.argv[1]]\n"
        "try:\n"
        "    os.fstat(9)\n"
        "except OSError:\n"
        "    pass\n"
        "else:\n"
        "    raise AssertionError('extra fd survived')\n"
        "os.set_inheritable(3, False)\n"
        "os.close(3)\n"
        "try:\n"
        "    os.fstat(3)\n"
        "except OSError:\n"
        "    pass\n"
        "else:\n"
        "    raise AssertionError('handoff fd remained open')\n"
        "Path(sys.argv[1]).write_text(json.dumps({'pid': os.getpid(), 'ok': True}), encoding='utf-8')\n",
        encoding="utf-8",
    )
    script.chmod(0o750)

    # 离线测试解释器可能未编译 memfd；真实宿主 launcher 固定由系统解释器执行。
    source_root = REPOSITORY_ROOT / "src"
    driver = (
        "import os, sys\n"
        "from contextlib import suppress\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {os.fspath(source_root)!r})\n"
        "import knowledge_base.adapters.execution.linux_launcher as launcher\n"
        "launcher._LAUNCHER_PATH = Path(sys.argv[1])\n"
        "child_pid = os.fork()\n"
        "if child_pid == 0:\n"
        "    try:\n"
        "        with suppress(OSError):\n"
        "            os.close(3)\n"
        "        temporary = os.open('/dev/null', os.O_RDONLY | os.O_CLOEXEC)\n"
        "        os.dup2(temporary, 9, inheritable=True)\n"
        "        if temporary != 9:\n"
        "            os.close(temporary)\n"
        "        launcher._exec_with_caller_handoff_v1(\n"
        "            handoff={'expected_pid': os.getpid()},\n"
        "            exact_argv=(sys.argv[1], sys.argv[2]),\n"
        "        )\n"
        "    except BaseException as error:\n"
        "        diagnostic = f'{type(error).__name__}: {str(error)[:160]}\\n'\n"
        "        os.write(2, diagnostic.encode('utf-8', errors='backslashreplace'))\n"
        "        os._exit(121)\n"
        "    os._exit(122)\n"
        "waited_pid, status = os.waitpid(child_pid, 0)\n"
        "if waited_pid != child_pid or os.waitstatus_to_exitcode(status) != 0:\n"
        "    raise SystemExit(f'child exit={os.waitstatus_to_exitcode(status)}')\n"
        "print(child_pid)\n"
    )
    completed = subprocess.run(
        (str(HOST_PYTHON312_EXECUTABLE_PATH), "-IBS", "-c", driver, os.fspath(script), os.fspath(result_path)),
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="strict",
        timeout=10,
        env={"PATH": HOST_CONTROL_SECURE_PATH_V1},
    )

    assert completed.returncode == 0, completed.stderr
    assert json.loads(result_path.read_bytes()) == {"pid": int(completed.stdout.strip()), "ok": True}


def test_raw_sudo_environment_rejects_duplicate_identity_key() -> None:
    """SUDO 身份只允许来自原始 proc 环境中各自唯一的一项。"""

    with pytest.raises(ValueError, match="multiplicity"):
        linux_launcher_adapter._unique_environment_value_v1(  # noqa: SLF001
            ("SUDO_UID=20001", "SUDO_UID=20002", "SUDO_GID=20001", "SUDO_USER=operator"),
            "SUDO_UID",
        )


@pytest.mark.parametrize(
    "mismatch",
    (
        "valid",
        "passwd_name",
        "passwd_gid",
        "operator_missing",
        "service_member",
        "docker_member",
        "service_gid",
        "operator_gid",
    ),
)
def test_sudo_account_group_cross_check_accepts_exact_and_rejects_each_mismatch(
    mismatch: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """精确 NSS 账号与组记录通过；passwd、operator、service/docker 任一偏离都失败关闭。"""

    caller_uid = 20001
    caller_gid = 20001
    caller_user = "operator"
    passwd_name = "other" if mismatch == "passwd_name" else caller_user
    passwd_gid = 20002 if mismatch == "passwd_gid" else caller_gid
    passwd_record = SimpleNamespace(pw_name=passwd_name, pw_uid=caller_uid, pw_gid=passwd_gid)
    monkeypatch.setattr(
        linux_launcher_adapter,
        "pwd",
        SimpleNamespace(
            getpwuid=lambda _uid: passwd_record,
            getpwnam=lambda _name: passwd_record,
        ),
        raising=False,
    )

    operator_gid = 30001 if mismatch == "operator_gid" else KNOWLEDGE_OPERATOR_GID_V1
    service_gid = 30002 if mismatch == "service_gid" else KNOWLEDGE_SERVICE_GID_V1
    docker_gid = 999
    groups_by_name = {
        KNOWLEDGE_OPERATOR_GROUP_NAME_V1: SimpleNamespace(
            gr_name=KNOWLEDGE_OPERATOR_GROUP_NAME_V1, gr_gid=operator_gid,
        ),
        KNOWLEDGE_SERVICE_GROUP_NAME_V1: SimpleNamespace(
            gr_name=KNOWLEDGE_SERVICE_GROUP_NAME_V1, gr_gid=service_gid,
        ),
        "docker": SimpleNamespace(gr_name="docker", gr_gid=docker_gid),
    }
    groups_by_gid = {group.gr_gid: group for group in groups_by_name.values()}
    monkeypatch.setattr(
        linux_launcher_adapter,
        "grp",
        SimpleNamespace(
            getgrnam=lambda name: groups_by_name[name],
            getgrgid=lambda gid: groups_by_gid[gid],
        ),
        raising=False,
    )
    memberships = {caller_gid, operator_gid}
    if mismatch == "operator_missing":
        memberships.remove(operator_gid)
    elif mismatch == "service_member":
        memberships.add(service_gid)
    elif mismatch == "docker_member":
        memberships.add(docker_gid)
    monkeypatch.setattr(
        os,
        "getgrouplist",
        lambda _user, _gid: sorted(memberships),
        raising=False,
    )

    if mismatch == "valid":
        assert linux_launcher_adapter._sudo_account_group_digest_v1(  # noqa: SLF001
            caller_uid=caller_uid,
            caller_gid=caller_gid,
            caller_user=caller_user,
        ).startswith("sha256:")
    else:
        with pytest.raises((KeyError, ValueError)):
            linux_launcher_adapter._sudo_account_group_digest_v1(  # noqa: SLF001
                caller_uid=caller_uid,
                caller_gid=caller_gid,
                caller_user=caller_user,
            )


@pytest.mark.parametrize(
    "mismatch",
    ("main_pid", "cgroup", "no_new_privileges", "unit_environment", "systemd_environment"),
)
def test_systemd_caller_observation_rejects_each_runtime_mismatch(
    mismatch: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MainPID、cgroup、NNP 与两类环境证据任一值不一致均不能映射逻辑 UID。"""

    pid = 321
    properties = {
        "MainPID": "322" if mismatch == "main_pid" else str(pid),
        "ControlGroup": "/system.slice/lyraflock-kb-maintenance.service",
        "User": "root",
        "Group": "root",
        "SupplementaryGroups": "",
        "NoNewPrivileges": "yes",
        "Environment": "UNSAFE=1" if mismatch == "systemd_environment" else "",
        "EnvironmentFiles": "",
        "FragmentPath": str(SYSTEMD_UNIT_ROOT_PATH / linux_launcher_adapter._MAINTENANCE_UNIT),  # noqa: SLF001
        "DropInPaths": "",
    }
    current_status = {
        "Uid": "0 0 0 0",
        "Gid": "0 0 0 0",
        "Groups": "",
        "NoNewPrivs": "0" if mismatch == "no_new_privileges" else "1",
    }
    parent_status = {"Uid": "0 0 0 0"}
    monkeypatch.setattr(os, "getpid", lambda: pid)
    monkeypatch.setattr(os, "getppid", lambda: 1)
    monkeypatch.setattr(linux_launcher_adapter, "_read_process_starttime_v1", lambda value: value + 100)
    monkeypatch.setattr(linux_launcher_adapter, "_read_systemd_properties_v1", lambda **_kwargs: properties)
    monkeypatch.setattr(
        linux_launcher_adapter,
        "_read_unit_environment_assignments_v1",
        lambda **_kwargs: ("Environment=UNSAFE=1",) if mismatch == "unit_environment" else (),
    )
    monkeypatch.setattr(
        linux_launcher_adapter,
        "_read_process_status_v1",
        lambda value: parent_status if value == 1 else current_status,
    )
    monkeypatch.setattr(
        linux_launcher_adapter,
        "_read_cgroup_paths_v1",
        lambda _pid: ("/wrong.slice/service",)
        if mismatch == "cgroup"
        else ("/system.slice/lyraflock-kb-maintenance.service",),
    )
    monkeypatch.setattr(linux_launcher_adapter, "_require_launcher_argv_v1", lambda _argv, **_kwargs: None)

    with pytest.raises(ValueError):
        linux_launcher_adapter._verify_systemd_launcher_invocation_v1(  # noqa: SLF001
            exact_argv=(os.fspath(linux_launcher_adapter._LAUNCHER_PATH),),  # noqa: SLF001
        )


def test_systemd_host_facts_reject_additional_outer_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """干净 exec 后除唯一 PATH 外的任一环境项都在 systemd 映射前拒绝。"""

    monkeypatch.setattr(
        linux_launcher_adapter,
        "_read_initial_environment_entries_v1",
        lambda: (f"PATH={HOST_CONTROL_SECURE_PATH_V1}", "UNSAFE=1"),
    )
    monkeypatch.setattr(
        linux_launcher_adapter,
        "_verify_systemd_launcher_invocation_v1",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("must reject environment first")),
    )

    with pytest.raises(ValueError, match="outer environment"):
        linux_launcher_adapter._read_systemd_host_caller_facts_v1(  # noqa: SLF001
            exact_argv=(os.fspath(linux_launcher_adapter._LAUNCHER_PATH),),  # noqa: SLF001
        )


def test_docker_engine_rejects_unregistered_task_driver_before_any_docker_call() -> None:
    """已登记 Qdrant 驱动保持绝对入口；其余未实现任务仍在 Docker 前拒绝。"""

    calls: list[tuple[str, ...]] = []

    def forbidden_command(
        arguments: Sequence[str],
        _timeout_seconds: int,
        _check: bool,
    ) -> subprocess.CompletedProcess[str]:
        calls.append(tuple(arguments))
        raise AssertionError("缺 driver 必须在 Docker 调用前拒绝启动")

    drivers = registered_one_shot_docker_drivers_v1()
    assert drivers[OutboxTaskTypeV1.QDRANT_CONTROL].entrypoint == (
        "/usr/local/libexec/lyraflock-kb/kb-one-shot-runner-v1",
        "kb-qdrant-control-once",
    )
    assert drivers[OutboxTaskTypeV1.QDRANT_CONTROL].allowed_action_codes == {
        "build_collection_create",
        "collection_delete",
        "snapshot_credential_issue",
        "writer_credential_issue",
        "writer_credential_revoke",
    }
    assert drivers[OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER].entrypoint == (
        "/usr/local/libexec/lyraflock-kb/kb-one-shot-runner-v1",
        "kb-import-build-worker",
    )
    engine = PosixDockerOneShotHostTaskEngineV1(
        launcher_invocation_ref=_INVOCATION_REF,
        version_baseline=_VERSION_BASELINE,
        project_image_reference="example.invalid/lyraflock-kb/project@" + _DIGEST_A,
        project_image_manifest_digest=_DIGEST_A,
        command_runner=forbidden_command,
    )
    profile = OneShotProducerProfileV1(
        task_type=OutboxTaskTypeV1.BACKUP,
        producer_artifact_digest=_DIGEST_A,
        producer_profile_digest=_DIGEST_B,
        task_result_profile_id="restic-offhost-backup",
        maximum_runtime_seconds=14_400,
        locked_profile_canonical_bytes=b"{}",
    )

    with pytest.raises(
        LocalLauncherFailure,
        match="task_producer_driver_unregistered:kb-backup-once",
    ):
        engine.preflight(profile)
    assert calls == []


def test_docker_inspect_failure_is_ambiguous_not_absent() -> None:
    """inspect 与精确清单均不可用时，不能据非零状态推断容器已消失。"""

    calls: list[tuple[str, ...]] = []

    def unavailable_docker(
        arguments: Sequence[str],
        _timeout_seconds: int,
        _check: bool,
    ) -> subprocess.CompletedProcess[str]:
        calls.append(tuple(arguments))
        return subprocess.CompletedProcess(
            arguments,
            1,
            stdout="",
            stderr="Cannot connect to the Docker daemon",
        )

    engine = PosixDockerOneShotHostTaskEngineV1(
        launcher_invocation_ref=_INVOCATION_REF,
        version_baseline=_VERSION_BASELINE,
        project_image_reference="example.invalid/lyraflock-kb/project@" + _DIGEST_A,
        project_image_manifest_digest=_DIGEST_A,
        command_runner=unavailable_docker,
    )

    lifecycle, started_at, completed_at, exit_code = engine._inspect_lifecycle_v1(  # noqa: SLF001
        _CONTAINER_ID
    )

    assert lifecycle is OneShotContainerLifecycleV1.AMBIGUOUS
    assert (started_at, completed_at, exit_code) == (None, None, None)
    assert calls == [  # noqa: SLF001
        (str(engine._docker), "inspect", _CONTAINER_ID),
        (str(engine._docker), "ps", "--all", "--no-trunc", "--filter", f"id={_CONTAINER_ID}",
         "--format", "{{.ID}}"),
    ]


def test_docker_exact_empty_full_id_listing_proves_original_container_absent() -> None:
    """仅同一完整 ID 的成功空清单把 inspect 失败收敛为 ABSENT。"""

    calls: list[tuple[str, ...]] = []

    def absent_docker(
        arguments: Sequence[str], _timeout_seconds: int, _check: bool,
    ) -> subprocess.CompletedProcess[str]:
        command = tuple(arguments)
        calls.append(command)
        if command[1] == "inspect":
            return subprocess.CompletedProcess(command, 1, "", "No such object")
        if command[1] == "ps":
            return subprocess.CompletedProcess(command, 0, "", "")
        raise AssertionError(command)

    engine = PosixDockerOneShotHostTaskEngineV1(
        launcher_invocation_ref=_INVOCATION_REF,
        version_baseline=_VERSION_BASELINE,
        project_image_reference="example.invalid/lyraflock-kb/project@" + _DIGEST_A,
        project_image_manifest_digest=_DIGEST_A,
        command_runner=absent_docker,
    )

    assert engine._inspect_lifecycle_v1(_CONTAINER_ID) == (  # noqa: SLF001
        OneShotContainerLifecycleV1.ABSENT, None, None, None,
    )
    assert calls == [  # noqa: SLF001
        (str(engine._docker), "inspect", _CONTAINER_ID),
        (str(engine._docker), "ps", "--all", "--no-trunc", "--filter", f"id={_CONTAINER_ID}",
         "--format", "{{.ID}}"),
    ]


@pytest.mark.parametrize("deadline_exhausted", (False, True))
def test_docker_absence_proof_uses_the_same_application_execution_window(deadline_exhausted: bool) -> None:
    """应用原窗口限制 inspect 与随后的 full-ID 清单；到期时不得回退到无界执行器。"""

    bounded_calls: list[str] = []

    def unbounded_run(_arguments: Sequence[str], _timeout: int, _check: bool) -> Never:
        raise AssertionError("原窗口观察不得调用无界 Docker 执行器")

    def bounded_run(
        arguments: Sequence[str], _timeout: int, _check: bool,
    ) -> subprocess.CompletedProcess[str]:
        bounded_calls.append(arguments[1])
        if arguments[1] == "inspect":
            return subprocess.CompletedProcess(arguments, 1, "", "No such object")
        assert arguments[1] == "ps"
        if deadline_exhausted:
            raise LocalLauncherFailure("application_maintenance_original_deadline_exhausted")
        return subprocess.CompletedProcess(arguments, 0, "", "")

    engine = PosixDockerOneShotHostTaskEngineV1(
        launcher_invocation_ref=_INVOCATION_REF,
        version_baseline=_VERSION_BASELINE,
        project_image_reference="example.invalid/lyraflock-kb/project@" + _DIGEST_A,
        project_image_manifest_digest=_DIGEST_A,
        command_runner=unbounded_run,
    )
    bounded_docker = PosixBoundedDockerExecutorV1(
        docker_binary=engine._docker, command_runner=bounded_run,  # noqa: SLF001
    )
    if deadline_exhausted:
        with pytest.raises(LocalLauncherFailure, match="application_maintenance_original_deadline_exhausted"):
            engine._inspect_lifecycle_v1(_CONTAINER_ID, execution_docker=bounded_docker)  # noqa: SLF001
    else:
        assert engine._inspect_lifecycle_v1(  # noqa: SLF001
            _CONTAINER_ID, execution_docker=bounded_docker,
        ) == (OneShotContainerLifecycleV1.ABSENT, None, None, None)
    assert bounded_calls == ["inspect", "ps"]


def test_reconcile_binds_original_full_id_when_container_is_confirmed_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """已核 sidecar 的原 ID 仍能绑定对账；无结果文件不产生成功读回。"""

    profile = OneShotProducerProfileV1(
        task_type=OutboxTaskTypeV1.DELETION,
        producer_artifact_digest=_DIGEST_A,
        producer_profile_digest=_DIGEST_B,
        task_result_profile_id="governed-deletion",
        maximum_runtime_seconds=900,
        locked_profile_canonical_bytes=b"{}",
    )
    observation = OneShotRuntimeObservationV1(
        dispatch_ref=one_shot_dispatch_ref_v1(_OUTBOX_REF, 1, _DIGEST_B),
        task_code=OutboxTaskTypeV1.DELETION.value,
        outbox_ref=_OUTBOX_REF,
        attempt_count=1,
        container_id=_CONTAINER_ID,
        producer_artifact_digest=_DIGEST_A,
        producer_profile_digest=_DIGEST_B,
        candidate_lock_digest=_DIGEST_A,
        version_manifest_digest=_DIGEST_B,
        input_digest=_DIGEST_A,
        container_lifecycle_state=OneShotContainerLifecycleV1.ABSENT,
        database_claimed_at=_NOW,
        host_boot_id=_HOST_BOOT_ID,
        preclaim_boottime_ns=100,
        started_boottime_ns=None,
        profile_deadline_boottime_ns=1_200_000_000_100,
        deadline_state=OneShotDeadlineStateV1.REACHED,
        started_at=None,
        completed_at=None,
        exit_code=None,
        producer_result_state=OneShotProducerResultStateV1.ABSENT,
        observed_at=_NOW + timedelta(seconds=900),
    )

    class RecoveredEngine:
        def observe(self, query: OneShotHostObservationQueryV1) -> OneShotHostObservationResultV1:
            assert query.dispatch_mode is OneShotDispatchModeV1.RECONCILE_ONLY
            assert query.bound_container_id is None
            return OneShotHostObservationResultV1(observation, _INVOCATION_REF)

    broker = object.__new__(linux_launcher_adapter.PosixInvocationScopedTaskBrokerV1)
    broker._launcher_invocation_ref = _INVOCATION_REF  # noqa: SLF001
    monkeypatch.setattr(broker, "_engine", RecoveredEngine(), raising=False)
    broker._peer_pid = 4321  # noqa: SLF001
    broker._boottime_ns = lambda: 10  # noqa: SLF001
    broker._task_result_root = Path("/run/lyraflock-kb/task-result")  # noqa: SLF001
    ticket_ref = "A" * 43
    preflight = OneShotPreflightResultV1(
        dispatch_ticket=ticket_ref,
        task_code=OutboxTaskTypeV1.DELETION.value,
        dispatch_mode=OneShotDispatchModeV1.RECONCILE_ONLY,
        authenticated_peer_pid=4321,
        next_sequence=2,
        producer_artifact_digest=_DIGEST_A,
        producer_profile_digest=_DIGEST_B,
        task_result_profile_id="governed-deletion",
        candidate_lock_digest=_DIGEST_A,
        version_manifest_digest=_DIGEST_B,
        profile_runtime_seconds=900,
        host_boot_id=None,
        preclaim_boottime_ns=None,
        profile_deadline_boottime_ns=None,
    )
    ticket = linux_launcher_adapter._BrokerTicketStateV1(  # noqa: SLF001
        preflight=preflight, profile=profile, expires_boottime_ns=100,
    )
    broker._tickets = {ticket_ref: ticket}  # noqa: SLF001
    request = OneShotBrokerRequestV1(
        launcher_invocation_ref=_INVOCATION_REF,
        sequence=2,
        action_code=OneShotBrokerActionV1.OBSERVE,
        arguments={"attempt_count": 1, "dispatch_ticket": ticket_ref, "outbox_ref": _OUTBOX_REF},
    )

    result, producer_result = broker._observe_v1(request)  # noqa: SLF001

    broker_observation = result["observation"]
    assert isinstance(broker_observation, dict)
    assert broker_observation["container_lifecycle_state"] == "absent"
    assert broker_observation["container_id"] == _CONTAINER_ID
    assert ticket.bound_container_id == _CONTAINER_ID
    assert ticket.bound_launcher_invocation_ref == _INVOCATION_REF
    assert producer_result is None
    assert ticket.terminal_readback_observed is False


def test_docker_rm_success_without_absence_readback_is_cleanup_failure() -> None:
    """`docker rm=0` 不是消失证明；完整 ID 仍被 ps 回读时必须保留清理债务。"""

    calls: list[tuple[str, ...]] = []

    def lingering_container(
        arguments: Sequence[str],
        _timeout_seconds: int,
        _check: bool,
    ) -> subprocess.CompletedProcess[str]:
        command = tuple(arguments)
        calls.append(command)
        stdout = _CONTAINER_ID if command[1] == "ps" else ""
        return subprocess.CompletedProcess(arguments, 0, stdout=stdout, stderr="")

    engine = PosixDockerOneShotHostTaskEngineV1(
        launcher_invocation_ref=_INVOCATION_REF,
        version_baseline=_VERSION_BASELINE,
        project_image_reference="example.invalid/lyraflock-kb/project@" + _DIGEST_A,
        project_image_manifest_digest=_DIGEST_A,
        command_runner=lingering_container,
    )

    assert engine._remove_container_and_require_absent_v1(_CONTAINER_ID) is False  # noqa: SLF001
    assert calls[0] == (str(engine._docker), "rm", "--force", "--volumes", _CONTAINER_ID)  # noqa: SLF001
    assert calls[1][1:4] == ("ps", "--all", "--no-trunc")




@pytest.mark.parametrize(
    ("task_type", "profile_id"),
    [
        (OutboxTaskTypeV1.DELETION, "deletion"),
        (OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH, "access-change-publish"),
    ],
)
def test_authoritative_result_fields_follow_registered_task_profile(
    task_type: OutboxTaskTypeV1, profile_id: str
) -> None:
    """删除与访问发布第五动作采用各自画像，不能落入旧 Qdrant 专用拒绝分支。"""

    candidate = json.loads((REPOSITORY_ROOT
                            / "docs/knowledge_base/contract/candidate-lock.json").read_bytes())
    result_profile = candidate["fixed_policies"]["task_result"]["profiles"][profile_id]
    fields = result_profile["result_fields"]
    profile = replace(
        _engine_profile_v1(),
        task_type=task_type,
        task_result_profile_id=profile_id,
        locked_profile_canonical_bytes=canonical_json_bytes_v1(
            {"producer_result_profile": result_profile}
        ),
    )
    task_input = OneShotTaskInputV1(
        outbox_ref=_OUTBOX_REF,
        operation_ref=_OPERATION_REF,
        attempt_count=1,
        task_code=task_type.value,
        candidate_lock_digest=_DIGEST_A,
        version_manifest_digest=_DIGEST_B,
        database_claimed_at=datetime(2026, 8, 30, 8, tzinfo=UTC),
        host_boot_id=_HOST_BOOT_ID,
        preclaim_boottime_ns=100,
        profile_deadline_boottime_ns=1_200_000_000_100,
        task_input={"action_code": "writer_credential_revoke"},
    )
    assert linux_launcher_adapter._registered_result_field_names_v1(  # noqa: SLF001
        profile, task_input
    ) == tuple(sorted(fields))
    with pytest.raises(LocalLauncherFailure, match="task_authoritative_observation_profile_invalid"):
        linux_launcher_adapter._registered_result_field_names_v1(  # noqa: SLF001
            replace(profile, task_result_profile_id="qdrant-control"), task_input
        )


def _recovery_record_v1() -> dict[str, object]:
    """构造不含业务结果的闭集 root 恢复记录。"""

    return {
        "schema_version": 1,
        "attempt_count": 1,
        "candidate_lock_digest": _DIGEST_A,
        "version_manifest_digest": _DIGEST_B,
        "input_digest": _DIGEST_A,
        "launcher_invocation_ref": _INVOCATION_REF,
        "operation_ref": _OPERATION_REF,
        "outbox_ref": _OUTBOX_REF,
        "producer_container_id": None,
        "producer_artifact_digest": _DIGEST_A,
        "producer_profile_digest": _DIGEST_B,
        "image_reference": "example.invalid/lyraflock-kb/project@" + _DIGEST_A,
        "producer_uid": 10033,
        "producer_gid": 10100,
        "has_request_file": False,
        "task_code": OutboxTaskTypeV1.QDRANT_CONTROL.value,
        "task_result_profile_id": "qdrant-control",
        "host_boot_id": _HOST_BOOT_ID,
        "database_claimed_at": "2026-08-30T08:00:00.000000Z",
        "preclaim_boottime_ns": "100",
        "started_boottime_ns": None,
        "profile_deadline_boottime_ns": "1200000000100",
        "action_code": "build_collection_create",
        "secret_ids": [],
        "produced_secret_ids": [],
        "has_produced_secret_directory": False,
    }


@pytest.mark.parametrize("result_present", [True, False])
def test_reconcile_terminal_result_reloads_persistent_input_before_authoritative_readback(
    monkeypatch: pytest.MonkeyPatch, result_present: bool,
) -> None:
    """宿主重启后的 ticket 不含 task_input，也必须从引擎持久身份重读后执行第五动作。"""

    candidate = json.loads((REPOSITORY_ROOT
                            / "docs/knowledge_base/contract/candidate-lock.json").read_bytes())
    result_profile = candidate["fixed_policies"]["task_result"]["profiles"]["qdrant-control"]
    result_fields = tuple(sorted(result_profile["result_fields"]))
    locked_profile = canonical_json_bytes_v1(
        {
            "producer_result_profile": result_profile,
        }
    )
    profile = OneShotProducerProfileV1(
        task_type=OutboxTaskTypeV1.QDRANT_CONTROL,
        producer_artifact_digest=_DIGEST_A,
        producer_profile_digest=_DIGEST_B,
        task_result_profile_id="qdrant-control",
        maximum_runtime_seconds=900,
        locked_profile_canonical_bytes=locked_profile,
    )
    collection_ref = "kb_" + "1" * 32 + "_" + "2" * 32
    task_input = OneShotTaskInputV1(
        outbox_ref=_OUTBOX_REF,
        operation_ref=_OPERATION_REF,
        attempt_count=1,
        task_code=OutboxTaskTypeV1.QDRANT_CONTROL.value,
        candidate_lock_digest=_DIGEST_A,
        version_manifest_digest=_DIGEST_B,
        database_claimed_at=_NOW,
        host_boot_id=_HOST_BOOT_ID,
        preclaim_boottime_ns=100,
        profile_deadline_boottime_ns=1_200_000_000_100,
        task_input={
            "action_code": "collection_delete",
            "collection_ref": collection_ref,
            "target_ref": collection_ref,
        },
    )

    class _RecoveredEngine:
        """模拟新 root 进程通过恢复记录取得实例，再从稳定 input 重读任务。"""

        exited = False
        schema_version = 1
        loaded_queries: list[OneShotHostObservationQueryV1] = []
        authoritative_specs: list[OneShotAuthoritativeObservationSpecV1] = []
        record_digests: list[str] = []

        def observe(
            self,
            query: OneShotHostObservationQueryV1,
        ) -> OneShotHostObservationResultV1:
            assert query.dispatch_mode is OneShotDispatchModeV1.RECONCILE_ONLY
            observation = OneShotRuntimeObservationV1(
                dispatch_ref=one_shot_dispatch_ref_v1(_OUTBOX_REF, 1, _DIGEST_B),
                task_code=OutboxTaskTypeV1.QDRANT_CONTROL.value,
                outbox_ref=_OUTBOX_REF,
                attempt_count=1,
                container_id=_CONTAINER_ID,
                producer_artifact_digest=_DIGEST_A,
                producer_profile_digest=_DIGEST_B,
                container_lifecycle_state=(OneShotContainerLifecycleV1.EXITED if self.exited
                                           else OneShotContainerLifecycleV1.RUNNING),
                candidate_lock_digest=task_input.candidate_lock_digest,
                version_manifest_digest=task_input.version_manifest_digest,
                input_digest=task_input.input_digest,
                database_claimed_at=_NOW,
                host_boot_id=_HOST_BOOT_ID,
                preclaim_boottime_ns=100,
                started_boottime_ns=200,
                profile_deadline_boottime_ns=1_200_000_000_100,
                deadline_state=OneShotDeadlineStateV1.BEFORE_DEADLINE,
                started_at=_NOW,
                completed_at=_NOW + timedelta(seconds=1) if self.exited else None,
                exit_code=(0 if result_present else 78) if self.exited else None,
                producer_result_state=(
                    OneShotProducerResultStateV1.PRESENT if result_present else OneShotProducerResultStateV1.ABSENT
                ),
                observed_at=_NOW + timedelta(seconds=2),
            )
            return OneShotHostObservationResultV1(
                observation=observation,
                recovered_launcher_invocation_ref=_INVOCATION_REF,
            )

        def load_verified_task_input(
            self,
            query: OneShotHostObservationQueryV1,
        ) -> OneShotTaskInputV1:
            self.loaded_queries.append(query)
            assert query.dispatch_mode is OneShotDispatchModeV1.RECONCILE_ONLY
            assert query.bound_container_id == _CONTAINER_ID
            return task_input

        def authoritative_observe(
            self,
            spec: OneShotAuthoritativeObservationSpecV1,
        ) -> OneShotAuthoritativeObservationResultV1:
            self.authoritative_specs.append(spec)
            result: dict[str, object] = {
                "action_code": "collection_delete",
                "observed_postcondition_digest": _DIGEST_A,
                "requested_postcondition_matches": True,
                "target_ref": collection_ref,
            }
            body: dict[str, object] = {
                "schema_version": self.schema_version,
                "outbox_ref": _OUTBOX_REF,
                "operation_ref": _OPERATION_REF,
                "attempt_count": 1,
                "task_code": OutboxTaskTypeV1.QDRANT_CONTROL.value,
                "task_input_digest": task_input.input_digest,
                "producer_profile_digest": _DIGEST_B,
                "task_result_profile_id": "qdrant-control",
                "result_fields": result,
                "observed_at": "2026-08-30T08:00:02.000000Z",
            }
            body["record_digest"] = linux_launcher_adapter._canonical_digest_v1(body)  # noqa: SLF001
            self.record_digests.append(str(body["record_digest"]))
            return OneShotAuthoritativeObservationResultV1(canonical_record_bytes=canonical_json_bytes_v1(body))

    engine = _RecoveredEngine()
    broker = object.__new__(linux_launcher_adapter.PosixInvocationScopedTaskBrokerV1)
    broker._launcher_invocation_ref = _INVOCATION_REF  # noqa: SLF001
    # 负向类型测试：刻意注入不满足静态接口的运行时输入以验证拒绝边界。
    broker._engine = engine  # type: ignore[assignment]
    broker._peer_pid = 4321  # noqa: SLF001
    broker._boottime_ns = lambda: 10  # noqa: SLF001
    broker._task_result_root = Path("/run/lyraflock-kb/task-result")  # noqa: SLF001
    ticket_text = "A" * 43
    preflight = OneShotPreflightResultV1(
        dispatch_ticket=ticket_text,
        task_code=OutboxTaskTypeV1.QDRANT_CONTROL.value,
        dispatch_mode=OneShotDispatchModeV1.RECONCILE_ONLY,
        authenticated_peer_pid=4321,
        next_sequence=2,
        producer_artifact_digest=_DIGEST_A,
        producer_profile_digest=_DIGEST_B,
        task_result_profile_id="qdrant-control",
        candidate_lock_digest=_DIGEST_A,
        version_manifest_digest=_DIGEST_B,
        profile_runtime_seconds=900,
        host_boot_id=None,
        preclaim_boottime_ns=None,
        profile_deadline_boottime_ns=None,
    )
    ticket = linux_launcher_adapter._BrokerTicketStateV1(  # noqa: SLF001
        preflight=preflight,
        profile=profile,
        expires_boottime_ns=100,
    )
    broker._tickets = {ticket_text: ticket}  # noqa: SLF001
    def open_verified(_root: Path, _outbox_ref: str, *, verify_directory: Callable[[], None]) -> object:
        """保留现有 FD 替身，但实际执行新回调确认采用原回绑 query 重读输入。"""
        verify_directory()
        return object()

    monkeypatch.setattr(
        linux_launcher_adapter,
        "_open_broker_producer_result_v1",
        open_verified,
    )
    sentinel_descriptor = object()
    monkeypatch.setattr(
        linux_launcher_adapter,
        "_create_sealed_observation_descriptor_v1",
        lambda _raw: sentinel_descriptor,
    )

    observe_request = OneShotBrokerRequestV1(
        launcher_invocation_ref=_INVOCATION_REF,
        sequence=2,
        action_code=OneShotBrokerActionV1.OBSERVE,
        arguments={
            "attempt_count": 1,
            "dispatch_ticket": ticket_text,
            "outbox_ref": _OUTBOX_REF,
        },
    )
    # 即使结果文件已出现，运行中的原生产者仍只能被观察；退出后才交接和验证结果。
    running, pending_result = broker._observe_v1(observe_request)  # noqa: SLF001
    running_observation = running["observation"]
    assert isinstance(running_observation, Mapping)
    assert running_observation["container_lifecycle_state"] == "running"
    assert pending_result is None and not bool(ticket.terminal_readback_observed)
    assert engine.loaded_queries == []
    engine.exited = True
    _observed, producer_result = broker._observe_v1(observe_request)  # noqa: SLF001
    assert (producer_result is not None) is result_present
    assert ticket.task_input is None
    assert ticket.terminal_readback_observed is True
    authoritative_request = OneShotBrokerRequestV1(
        launcher_invocation_ref=_INVOCATION_REF,
        sequence=3,
        action_code=OneShotBrokerActionV1.AUTHORITATIVE_OBSERVE,
        arguments={
            "outbox_ref": _OUTBOX_REF,
            "operation_ref": _OPERATION_REF,
            "attempt_count": 1,
            "task_code": OutboxTaskTypeV1.QDRANT_CONTROL.value,
            "task_input_digest": task_input.input_digest,
            "producer_profile_digest": _DIGEST_B,
            "task_result_profile_id": "qdrant-control",
            "result_field_names_digest": task_result_field_names_digest_v1(result_fields),
        },
    )
    response, descriptor = broker._authoritative_observe_v1(  # noqa: SLF001
        authoritative_request
    )

    assert descriptor is sentinel_descriptor
    assert response["record_digest"] == engine.record_digests[0]
    assert engine.loaded_queries[0].dispatch_mode is OneShotDispatchModeV1.RECONCILE_ONLY
    assert engine.authoritative_specs[0].task_input is task_input
    assert engine.authoritative_specs[0].dispatch_mode is OneShotDispatchModeV1.RECONCILE_ONLY
    engine.schema_version = True
    with pytest.raises(LocalLauncherFailure, match="^task_authoritative_observation_failed$"):
        broker._authoritative_observe_v1(authoritative_request)  # noqa: SLF001


@pytest.mark.parametrize("mutation", ("missing", "extra", "boolean-version"))
def test_recovery_record_requires_exact_closed_fields_before_docker(
    mutation: str,
) -> None:
    """根记录字段或版本类型无效时，不得用 Docker 自述补齐。"""

    calls: list[tuple[str, ...]] = []

    def forbidden_command(
        arguments: Sequence[str],
        _timeout_seconds: int,
        _check: bool,
    ) -> subprocess.CompletedProcess[str]:
        calls.append(tuple(arguments))
        raise AssertionError("非精确 root record 不得触发 Docker")

    engine = PosixDockerOneShotHostTaskEngineV1(
        launcher_invocation_ref=_INVOCATION_REF,
        version_baseline=_VERSION_BASELINE,
        project_image_reference="example.invalid/lyraflock-kb/project@" + _DIGEST_A,
        project_image_manifest_digest=_DIGEST_A,
        command_runner=forbidden_command,
    )
    record = _recovery_record_v1()
    if mutation == "missing":
        del record["input_digest"]
    elif mutation == "extra":
        record["business_result"] = "forbidden"
    else:
        record["schema_version"] = True
    query = OneShotHostObservationQueryV1(
        profile=_engine_profile_v1(),
        launcher_invocation_ref=_INVOCATION_REF,
        dispatch_ticket="launch_once:1:ticket",
        dispatch_mode=OneShotDispatchModeV1.RECONCILE_ONLY,
        outbox_ref=_OUTBOX_REF,
        attempt_count=1,
        bound_container_id=None,
    )

    with pytest.raises(LocalLauncherFailure, match="broker_reconcile_identity_ambiguous"):
        engine._instance_from_record_v1(  # noqa: SLF001 - 验证 root 恢复记录边界
            MappingProxyType(record),
            query,
            container_id=_CONTAINER_ID,
        )
    assert calls == []


def test_engine_cleanup_rejects_any_container_id_other_than_bound_full_id(
    tmp_path: Path,
) -> None:
    """清理在 Docker 之前精确绑定完整 ID，不接受另一完整 ID。"""

    calls: list[tuple[str, ...]] = []

    def forbidden_command(
        arguments: Sequence[str],
        _timeout_seconds: int,
        _check: bool,
    ) -> subprocess.CompletedProcess[str]:
        calls.append(tuple(arguments))
        raise AssertionError("身份不一致不得调用 Docker")

    engine = PosixDockerOneShotHostTaskEngineV1(
        launcher_invocation_ref=_INVOCATION_REF,
        version_baseline=_VERSION_BASELINE,
        project_image_reference="example.invalid/lyraflock-kb/project@" + _DIGEST_A,
        project_image_manifest_digest=_DIGEST_A,
        command_runner=forbidden_command,
    )
    task_input = OneShotTaskInputV1(
        outbox_ref=_OUTBOX_REF,
        operation_ref=_OPERATION_REF,
        attempt_count=1,
        task_code=OutboxTaskTypeV1.QDRANT_CONTROL.value,
        candidate_lock_digest=_DIGEST_A,
        version_manifest_digest=_DIGEST_B,
        database_claimed_at=_NOW,
        host_boot_id=_HOST_BOOT_ID,
        preclaim_boottime_ns=100,
        profile_deadline_boottime_ns=1_200_000_000_100,
        task_input={"action_code": "build_collection_create"},
    )
    engine._instances[_OUTBOX_REF] = task_engine_adapter._EngineInstanceV1(  # noqa: SLF001
        task_identity=_records.EngineTaskIdentityV1.from_task_input(task_input),
        profile=_engine_profile_v1(),
        launcher_invocation_ref=_INVOCATION_REF,
        container_id=_CONTAINER_ID,
        image_reference="example.invalid/lyraflock-kb/project@" + _DIGEST_A,
        started_boottime_ns=200,
        started_at=_NOW,
        input_path=tmp_path / "input.json",
        input_directory=tmp_path / "input",
        result_directory=tmp_path / "result",
        request_path=None,
        secret_ids=(),
    )
    query = OneShotHostObservationQueryV1(
        profile=_engine_profile_v1(),
        launcher_invocation_ref=_INVOCATION_REF,
        dispatch_ticket="launch_once:1:ticket",
        dispatch_mode=OneShotDispatchModeV1.LAUNCH_ONCE,
        outbox_ref=_OUTBOX_REF,
        attempt_count=1,
        bound_container_id="d" * 64,
    )

    with pytest.raises(LocalLauncherFailure, match="broker_cleanup_identity_missing"):
        engine.cleanup(query, result_adopted=True)
    assert calls == []


def test_deadline_remove_failure_preserves_instance_and_material(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """deadline 强制删除失败时保留内存实例和对账材料。"""

    calls: list[tuple[str, ...]] = []

    def failed_remove(
        arguments: Sequence[str],
        _timeout_seconds: int,
        _check: bool,
    ) -> subprocess.CompletedProcess[str]:
        calls.append(tuple(arguments))
        return subprocess.CompletedProcess(arguments, 1, stdout="", stderr="remove failed")

    engine = PosixDockerOneShotHostTaskEngineV1(
        launcher_invocation_ref=_INVOCATION_REF,
        version_baseline=_VERSION_BASELINE,
        project_image_reference="example.invalid/lyraflock-kb/project@" + _DIGEST_A,
        project_image_manifest_digest=_DIGEST_A,
        command_runner=failed_remove,
    )
    input_directory = tmp_path / "input"
    input_directory.mkdir()
    input_path = input_directory / "input.json"
    input_path.write_bytes(b"input")
    result_directory = tmp_path / "result"
    result_directory.mkdir()
    result_path = result_directory / "result.json"
    result_path.write_bytes(b"result")
    task_input = OneShotTaskInputV1(
        outbox_ref=_OUTBOX_REF,
        operation_ref=_OPERATION_REF,
        attempt_count=1,
        task_code=OutboxTaskTypeV1.QDRANT_CONTROL.value,
        candidate_lock_digest=_DIGEST_A,
        version_manifest_digest=_DIGEST_B,
        database_claimed_at=_NOW,
        host_boot_id=_HOST_BOOT_ID,
        preclaim_boottime_ns=100,
        profile_deadline_boottime_ns=1_200_000_000_100,
        task_input={"action_code": "create_collection"},
    )
    instance = task_engine_adapter._EngineInstanceV1(
        task_identity=_records.EngineTaskIdentityV1.from_task_input(task_input),
        profile=_engine_profile_v1(),
        launcher_invocation_ref=_INVOCATION_REF,
        container_id=_CONTAINER_ID,
        image_reference="example.invalid/lyraflock-kb/project@" + _DIGEST_A,
        started_boottime_ns=200,
        started_at=_NOW,
        input_path=input_path,
        input_directory=input_directory,
        result_directory=result_directory,
        request_path=None,
        secret_ids=(),
    )
    engine._instances[_OUTBOX_REF] = instance  # noqa: SLF001 - 验证失败后保留运行态
    monkeypatch.setattr(
        engine,
        "_inspect_lifecycle_v1",
        lambda _container_id: (OneShotContainerLifecycleV1.RUNNING, None, None, None),
    )
    monkeypatch.setattr(
        engine,
        "_deadline_state_v1",
        lambda _task_identity: OneShotDeadlineStateV1.REACHED,
    )
    owner_checks: list[bool] = []

    def require_recovery_owner(_instance: object, *, allow_absent: bool) -> None:
        owner_checks.append(allow_absent)

    monkeypatch.setattr(
        engine,
        "_require_producer_recovery_owner_v1",
        require_recovery_owner,
    )

    with pytest.raises(LocalLauncherFailure, match="broker_cleanup_failed"):
        engine.supervise_after_client_exit()

    assert engine._instances[_OUTBOX_REF] is instance  # noqa: SLF001
    assert input_path.read_bytes() == b"input"
    assert result_path.read_bytes() == b"result"
    assert owner_checks == [False]
    assert calls == [  # noqa: SLF001
        (str(engine._docker), "rm", "--force", "--volumes", _CONTAINER_ID),
        (
            str(engine._docker),
            "ps",
            "--all",
            "--no-trunc",
            "--filter",
            f"id={_CONTAINER_ID}",
            "--format",
            "{{.ID}}",
        ),
    ]


@pytest.mark.parametrize("failed_operation", ("write", "fchmod", "fsync"))
def test_create_new_failure_removes_only_the_created_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failed_operation: str,
) -> None:
    """写入、权限或同步失败均删除本次 O_EXCL 创建的命名文件。"""

    path = tmp_path / "recovery.json"

    def fail(*_arguments: object) -> Never:
        raise OSError("injected create-new failure")

    monkeypatch.setattr(os, "O_CLOEXEC", 0, raising=False)
    monkeypatch.setattr(os, "fchmod", lambda _descriptor, _mode: None, raising=False)
    monkeypatch.setattr(os, failed_operation, fail)

    with pytest.raises(OSError, match="injected create-new failure"):
        _task_files._write_create_new_v1(path, b"recovery", 0o600)  # noqa: SLF001

    assert not path.exists()


def test_create_new_failure_preserves_replacement_inode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """失败关闭后路径若已换绑，回滚不得误删替换文件。"""

    path = tmp_path / "recovery.json"
    replacement = tmp_path / "replacement.json"
    replacement.write_bytes(b"replacement")
    real_close = os.close

    def fail_fsync(_descriptor: int) -> Never:
        raise OSError("injected fsync failure")

    def close_and_replace(descriptor: int) -> None:
        real_close(descriptor)
        replacement.replace(path)

    monkeypatch.setattr(os, "O_CLOEXEC", 0, raising=False)
    monkeypatch.setattr(os, "fchmod", lambda _descriptor, _mode: None, raising=False)
    monkeypatch.setattr(os, "fsync", fail_fsync)
    monkeypatch.setattr(os, "close", close_and_replace)

    with pytest.raises(OSError, match="injected fsync failure"):
        _task_files._write_create_new_v1(path, b"partial", 0o600)  # noqa: SLF001

    assert path.read_bytes() == b"replacement"


def test_launcher_create_new_post_validation_failure_removes_created_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """关闭后的精确校验失败时删除本次创建的敏感文件。"""

    path = tmp_path / "launcher-context.json"

    def fail_validation(*_arguments: object, **_keywords: object) -> Never:
        raise OSError("injected post-close validation failure")

    monkeypatch.setattr(os, "fchown", lambda _descriptor, _uid, _gid: None, raising=False)
    monkeypatch.setattr(os, "fchmod", lambda _descriptor, _mode: None, raising=False)
    monkeypatch.setattr(linux_launcher_adapter, "_require_exact_file", fail_validation)

    with pytest.raises(OSError, match="injected post-close validation failure"):
        linux_launcher_adapter._write_create_new(  # noqa: SLF001
            path,
            b"sensitive context",
            owner_uid=0,
            owner_gid=0,
            mode=0o600,
        )

    assert not path.exists()


def test_launcher_create_new_post_validation_failure_preserves_replacement_inode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """关闭后路径换绑时，失败回滚不得删除替换文件。"""

    path = tmp_path / "launcher-context.json"
    replacement = tmp_path / "replacement.json"
    replacement.write_bytes(b"replacement")

    def replace_and_fail(selected: Path, **_keywords: object) -> Never:
        replacement.replace(selected)
        raise OSError("injected replacement validation failure")

    monkeypatch.setattr(os, "fchown", lambda _descriptor, _uid, _gid: None, raising=False)
    monkeypatch.setattr(os, "fchmod", lambda _descriptor, _mode: None, raising=False)
    monkeypatch.setattr(linux_launcher_adapter, "_require_exact_file", replace_and_fail)

    with pytest.raises(OSError, match="injected replacement validation failure"):
        linux_launcher_adapter._write_create_new(  # noqa: SLF001
            path,
            b"sensitive context",
            owner_uid=0,
            owner_gid=0,
            mode=0o600,
        )

    assert path.read_bytes() == b"replacement"


class _Clock:
    """按调用顺序返回时间并记录安全边界。"""

    def __init__(self, values: tuple[datetime, ...], events: list[str]) -> None:
        self._values = values
        self._events = events
        self.calls: list[datetime] = []

    def __call__(self) -> datetime:
        value = self._values[len(self.calls)]
        self.calls.append(value)
        self._events.append("clock")
        return value


class _Baseline:
    """返回固定基线并暴露调用顺序。"""

    def __init__(self, events: list[str]) -> None:
        self._events = events

    def resolve_and_publish(self) -> KnowledgeContractBaselineV1:
        self._events.append("baseline")
        return KnowledgeContractBaselineV1(
            selected_knowledge_base_contract_version_v1(),
            _DIGEST_A,
            _DIGEST_B,
        )


class _Runtime:
    """记录 Docker 与 workspace 边界，不模拟额外宿主能力。"""

    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.binding_observed_at: list[datetime] = []
        self.context: LauncherContextV1 | None = None
        self.created = False
        self.started = False
        self.removed: list[str] = []
        self.cleaned: list[LauncherWorkspaceV1] = []

    def require_import_capacity(self) -> None:
        raise AssertionError("管理命令不得占用导入资源")

    def identify_caller(self) -> AuthenticatedLocalCallerV1:
        self.events.append("identify")
        return AuthenticatedLocalCallerV1(
            source_code=LocalCallerSourceV1.SUDO_OPERATOR,
            caller_uid=20001,
            caller_gid=20001,
            identity_code="verified_sudo_parent_and_sudo_environment_posix_uid",
            facts_digest=_DIGEST_A,
        )

    def verify_binding(
        self,
        binding_id: str,
        *,
        baseline: KnowledgeContractBaselineV1,
        observed_at: datetime,
    ) -> VerifiedRuntimeBindingRecordV1:
        assert baseline.document_version == selected_knowledge_base_contract_version_v1()
        self.events.append("verify:" + binding_id)
        self.binding_observed_at.append(observed_at)
        evidence = {"final_linux_amd64_manifest_digest": _DIGEST_A} if "image" in binding_id else {}
        return VerifiedRuntimeBindingRecordV1(binding_id, _DIGEST_B, evidence)

    def stage_workspace(
        self,
        *,
        plan: LocalCommandPlanV1,
        context: LauncherContextV1,
        secret_id: str,
    ) -> LauncherWorkspaceV1:
        del plan, secret_id
        self.events.append("stage")
        self.context = context
        return LauncherWorkspaceV1(
            invocation_ref=context.invocation_ref,
            request_file=Path("/run/lyraflock-kb/request.json"),
            context_file=Path("/run/lyraflock-kb/launcher-context.json"),
            baseline_file=Path("/run/lyraflock-kb/version-baseline.json"),
            secret_file=Path("/run/lyraflock-kb/secret"),
            secret_target=PurePosixPath("/run/secrets/postgres_control_service_credentials"),
        )

    def resolve_image_reference(self, manifest_digest: str) -> str:
        self.events.append("resolve-image")
        return "lyraflock-kb/project-service@" + manifest_digest

    def create_container(self, spec: KbctlContainerSpecV1) -> str:
        del spec
        self.events.append("create")
        self.created = True
        return _CONTAINER_ID

    def start_container(self, container_id: str, *, spec: KbctlContainerSpecV1) -> AttachedControlOutputV1:
        assert container_id == _CONTAINER_ID
        assert spec.maximum_runtime_seconds > 0
        self.events.append("start")
        self.started = True
        return AttachedControlOutputV1(0, KbctlExecutionEnvelopeV1(
            spec.invocation_ref, spec.plan.invocation_digest, "",
        ).encode())

    def remove_container(self, container_id: str) -> None:
        self.events.append("remove")
        self.removed.append(container_id)

    def cleanup_workspace(self, workspace: LauncherWorkspaceV1) -> None:
        self.events.append("cleanup")
        self.cleaned.append(workspace)


class _ProducerRegistry:
    """只返回一个已冻结 profile，供 broker 状态机测试使用。"""

    def __init__(self, profile: OneShotProducerProfileV1) -> None:
        self._profile = profile

    def resolve(
        self,
        task_type: OutboxTaskTypeV1 | OneShotDirectTaskTypeV1,
        *,
        baseline: KnowledgeContractBaselineV1,
    ) -> OneShotProducerProfileV1:
        assert task_type is self._profile.task_type
        assert baseline.document_version == GENERIC_DOCUMENT_VERSION
        return self._profile


class _HostTaskEngine:
    """记录 broker 交付的服务器 labels 与精确 cleanup query。"""

    def __init__(self) -> None:
        self.launch_spec: OneShotHostLaunchSpecV1 | None = None
        self.cleanup_query: OneShotHostObservationQueryV1 | None = None
        self.preflight_modes: list[OneShotDispatchModeV1] = []

    def preflight(self, profile: OneShotProducerProfileV1, *, dispatch_mode: OneShotDispatchModeV1) -> None:
        assert profile.task_type is OutboxTaskTypeV1.QDRANT_CONTROL
        self.preflight_modes.append(dispatch_mode)

    def launch(self, spec: OneShotHostLaunchSpecV1) -> str:
        self.launch_spec = spec
        return _CONTAINER_ID

    @staticmethod
    def verify_deletion_claim(inspection: DeletionClaimInspectionV1, *, profile: OneShotProducerProfileV1) -> None:
        assert profile.task_type.value == inspection.task_code
        assert inspection.task_code == OutboxTaskTypeV1.QDRANT_CONTROL.value
        assert inspection.requires_space_parent_absence is False

    def cleanup(self, query: OneShotHostObservationQueryV1, *, result_adopted: bool) -> None:
        assert result_adopted is True
        self.cleanup_query = query


class _DirectHostTaskEngine:
    """记录 direct broker 交付的显式输入，不提供 outbox 观察接口。"""

    def __init__(self) -> None:
        self.launch_spec: OneShotDirectHostLaunchSpecV1 | None = None

    @staticmethod
    def preflight(profile: OneShotProducerProfileV1, *, dispatch_mode: OneShotDispatchModeV1) -> None:
        assert profile.task_type is OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER
        assert dispatch_mode is OneShotDispatchModeV1.LAUNCH_ONCE

    def launch_direct(self, spec: OneShotDirectHostLaunchSpecV1) -> str:
        self.launch_spec = spec
        return _CONTAINER_ID


@pytest.mark.parametrize("direct_ticket", (False, True))
def test_broker_rejects_launch_argument_schema_mismatched_with_preflight_task(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    direct_ticket: bool,
) -> None:
    """LAUNCH 字段集必须与 preflight 锁定的 direct/outbox 语义一致。"""

    profile = OneShotProducerProfileV1(
        task_type=(OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER if direct_ticket else OutboxTaskTypeV1.QDRANT_CONTROL),
        producer_artifact_digest=_DIGEST_A,
        producer_profile_digest=_DIGEST_B,
        task_result_profile_id=("direct-worker-host-supervision-v1" if direct_ticket else "postgres-backup-v1"),
        maximum_runtime_seconds=691_200 if direct_ticket else 7_200,
        locked_profile_canonical_bytes=b"{}",
    )
    engine = _DirectHostTaskEngine() if direct_ticket else _HostTaskEngine()
    broker = linux_launcher_adapter.PosixInvocationScopedTaskBrokerV1(
        maintenance_task_set=(None if direct_ticket else InternalDueTaskSetV1.QDRANT_CONTROL),
        launcher_invocation_ref=_INVOCATION_REF,
        command_family=(
            LocalCommandFamilyV1.IMPORT_PACKAGE_PROCESSING
            if direct_ticket
            else LocalCommandFamilyV1.INTERNAL_MAINTENANCE
        ),
        baseline=_VERSION_BASELINE,
        registry=_ProducerRegistry(profile),
        # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
        engine=cast(OneShotHostTaskEnginePort, engine),
        socket_root=tmp_path.resolve(),
        task_result_root=tmp_path.resolve(),
        boot_id_file=(tmp_path / "boot_id").resolve(),
        boottime_ns=lambda: 100,
    )
    broker._peer_pid = 123  # noqa: SLF001
    monkeypatch.setattr(linux_launcher_adapter, "_read_host_boot_id_v1", lambda _path: _HOST_BOOT_ID)
    preflight = broker._preflight_v1(  # noqa: SLF001
        OneShotBrokerRequestV1(
            launcher_invocation_ref=_INVOCATION_REF,
            sequence=1,
            action_code=OneShotBrokerActionV1.PREFLIGHT,
            arguments={"dispatch_mode": "launch_once", "task_code": profile.task_type.value},
        )
    )
    mismatched_arguments = (
        {
            "attempt_count": 1,
            "dispatch_ticket": preflight["dispatch_ticket"],
            "input_digest": _DIGEST_A,
            "operation_ref": _OPERATION_REF,
            "outbox_ref": _OUTBOX_REF,
        }
        if direct_ticket
        else {
            "dispatch_ticket": preflight["dispatch_ticket"],
            "input_digest": _DIGEST_A,
            "operation_ref": _OPERATION_REF,
        }
    )

    with pytest.raises(LocalLauncherFailure, match="broker_contract_invalid"):
        broker._launch_v1(  # noqa: SLF001
            OneShotBrokerRequestV1(
                launcher_invocation_ref=_INVOCATION_REF,
                sequence=2,
                action_code=OneShotBrokerActionV1.LAUNCH,
                arguments=mismatched_arguments,
            ),
            99,
        )


def test_maintenance_broker_rejects_direct_task_before_registry_or_engine(
    tmp_path: Path,
) -> None:
    """maintenance invocation 不能借全局 registry 取得 direct worker 的 Secret 与挂载能力。"""

    class ForbiddenRegistry:
        @staticmethod
        def resolve(*_args: object, **_kwargs: object) -> Never:
            raise AssertionError("family 拒绝前不得解析 profile")

    class ForbiddenEngine:
        @staticmethod
        def preflight(*_args: object, **_kwargs: object) -> Never:
            raise AssertionError("family 拒绝前不得进入宿主能力")

    broker = linux_launcher_adapter.PosixInvocationScopedTaskBrokerV1(
        maintenance_task_set=InternalDueTaskSetV1.QDRANT_CONTROL,
        launcher_invocation_ref=_INVOCATION_REF,
        command_family=LocalCommandFamilyV1.INTERNAL_MAINTENANCE,
        baseline=_VERSION_BASELINE,
        # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
        registry=cast(FrozenOneShotProducerRegistryPort, ForbiddenRegistry()),
        # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
        engine=cast(OneShotHostTaskEnginePort, ForbiddenEngine()),
        socket_root=tmp_path.resolve(),
        task_result_root=tmp_path.resolve(),
        boot_id_file=(tmp_path / "boot_id").resolve(),
        boottime_ns=lambda: 100,
    )

    with pytest.raises(LocalLauncherFailure, match="broker_task_not_permitted"):
        broker._preflight_v1(  # noqa: SLF001
            OneShotBrokerRequestV1(
                launcher_invocation_ref=_INVOCATION_REF,
                sequence=1,
                action_code=OneShotBrokerActionV1.PREFLIGHT,
                arguments={
                    "dispatch_mode": OneShotDispatchModeV1.LAUNCH_ONCE.value,
                    "task_code": OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER.value,
                },
            )
        )

    assert broker._tickets == {}  # noqa: SLF001


def test_broker_exit_waits_for_active_launch_before_host_supervision(tmp_path: Path) -> None:
    """客户端断开不得让宿主监督越过仍在 create/start 的 broker 线程。"""

    launch_started = threading.Event()
    release_launch = threading.Event()
    exit_returned = threading.Event()
    events: list[str] = []

    class BarrierEngine:
        @staticmethod
        def supervise_after_client_exit() -> None:
            events.append("supervise")

    broker = linux_launcher_adapter.PosixInvocationScopedTaskBrokerV1(
        maintenance_task_set=InternalDueTaskSetV1.QDRANT_CONTROL,
        launcher_invocation_ref=_INVOCATION_REF,
        command_family=LocalCommandFamilyV1.INTERNAL_MAINTENANCE,
        baseline=_VERSION_BASELINE,
        # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
        registry=cast(FrozenOneShotProducerRegistryPort, object()),
        # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
        engine=cast(OneShotHostTaskEnginePort, BarrierEngine()),
        socket_root=tmp_path.resolve(),
        task_result_root=tmp_path.resolve(),
        boot_id_file=(tmp_path / "boot_id").resolve(),
        boottime_ns=lambda: 100,
    )

    def active_launch() -> None:
        launch_started.set()
        release_launch.wait()
        events.append("launch-complete")

    def close_broker() -> None:
        broker.__exit__(None, None, None)
        exit_returned.set()

    broker._thread = threading.Thread(target=active_launch)  # noqa: SLF001
    broker._thread.start()  # noqa: SLF001
    assert launch_started.wait(1)
    closer = threading.Thread(target=close_broker)
    closer.start()

    assert not exit_returned.wait(0.05)
    assert events == []
    release_launch.set()
    closer.join(timeout=1)

    assert not closer.is_alive()
    assert exit_returned.is_set()
    assert events == ["launch-complete", "supervise"]


@pytest.mark.parametrize(("family", "task_set", "include_direct"), (
    (LocalCommandFamilyV1.INTERNAL_MAINTENANCE, InternalDueTaskSetV1.DELETION, False),
    (LocalCommandFamilyV1.INTERNAL_MAINTENANCE, InternalDueTaskSetV1.QDRANT_CONTROL, False),
    (LocalCommandFamilyV1.IMPORT_PACKAGE_PROCESSING, None, None),
    (LocalCommandFamilyV1.KNOWLEDGE_VERSION_BUILD_PROCESSING, None, None),
))
def test_broker_reconciles_orphans_before_publishing_rpc_socket(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    family: Literal[
        LocalCommandFamilyV1.INTERNAL_MAINTENANCE,
        LocalCommandFamilyV1.IMPORT_PACKAGE_PROCESSING,
        LocalCommandFamilyV1.KNOWLEDGE_VERSION_BUILD_PROCESSING,
    ],
    task_set: InternalDueTaskSetV1 | None,
    include_direct: bool | None,
) -> None:
    """独占维护先恢复全部资源。并行控制只对账 outbox，文件处理在取得密封输入后核对资源。"""

    events: list[str] = []
    expected = include_direct

    def reconcile_startup(*, include_direct: bool) -> Never:
        assert include_direct is expected
        events.append("startup-reconcile")
        raise LocalLauncherFailure("broker_reconcile_identity_ambiguous")

    engine = Mock(spec_set=OneShotHostTaskEnginePort)
    engine.reconcile_startup.side_effect = reconcile_startup
    broker = linux_launcher_adapter.PosixInvocationScopedTaskBrokerV1(
        maintenance_task_set=task_set,
        launcher_invocation_ref=_INVOCATION_REF,
        command_family=family,
        baseline=_VERSION_BASELINE,
        registry=Mock(spec_set=FrozenOneShotProducerRegistryPort),
        engine=engine,
        socket_root=tmp_path.resolve(),
        task_result_root=tmp_path.resolve(),
        boot_id_file=(tmp_path / "boot_id").resolve(),
        boottime_ns=lambda: 100,
    )
    monkeypatch.setattr(broker, "_remove_socket_tree_v1", lambda: events.append("rollback"))
    monkeypatch.setattr(os, "name", "posix")
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(socket, "SO_PEERCRED", 17, raising=False)
    monkeypatch.setattr(linux_launcher_adapter, "_require_exact_directory", lambda *_args, **_kwargs: None)

    if expected is None:
        def reach_new_socket(_path: Path, _mode: int) -> Never:
            events.append("own-directory")
            raise OSError("test socket boundary")
        monkeypatch.setattr(os, "mkdir", reach_new_socket)

    with pytest.raises(LocalLauncherFailure, match="^launcher_broker_unavailable$") as raised:
        broker.__enter__()

    if expected is None:
        assert isinstance(raised.value.__cause__, OSError)
        assert events == ["own-directory", "rollback"]
    else:
        assert isinstance(raised.value.__cause__, LocalLauncherFailure)
        assert raised.value.__cause__.failure_code == "broker_reconcile_identity_ambiguous"
        assert events == ["startup-reconcile", "rollback"]
    engine.reconcile_direct_operation.assert_not_called()
    assert not broker._directory.exists()  # noqa: SLF001


def _launcher(clock_values: tuple[datetime, ...]) -> tuple[LinuxLocalLauncherV1, _Runtime, _Clock, list[str]]:
    events: list[str] = []
    runtime = _Runtime(events)
    clock = _Clock(clock_values, events)
    launcher = LinuxLocalLauncherV1(
        baseline=_Baseline(events),
        runtime=runtime,
        clock=clock,
        invocation_ref_factory=lambda: _INVOCATION_REF,
    )
    return launcher, runtime, clock, events


def test_context_ttl_starts_after_both_binding_probes() -> None:
    """慢探针耗时不消耗 context 的 30 秒有效窗口。"""

    created_at = _NOW + timedelta(seconds=20)
    launcher, runtime, clock, events = _launcher(
        (_NOW, created_at, created_at + timedelta(seconds=1), created_at + timedelta(seconds=2))
    )

    assert launcher.execute(_ARGUMENTS) == 0

    assert runtime.binding_observed_at == [_NOW, _NOW]
    assert runtime.context is not None
    assert runtime.context.created_at == created_at
    assert runtime.context.expires_at == created_at + timedelta(seconds=30)
    assert events.index("verify:knowledge-project-service-image-digest") < events.index("clock", 2)
    assert len(clock.calls) == 4


def test_expiry_before_create_cleans_only_workspace_and_fails_closed() -> None:
    """create 边界已到期时不创建容器，只清理本次 workspace。"""

    created_at = _NOW + timedelta(seconds=10)
    launcher, runtime, _clock, _events = _launcher((_NOW, created_at, created_at + timedelta(seconds=30)))

    with pytest.raises(LocalLauncherFailure, match="launcher_binding_unavailable"):
        launcher.execute(_ARGUMENTS)

    assert not runtime.created
    assert not runtime.started
    assert runtime.removed == []
    assert len(runtime.cleaned) == 1


def test_expiry_before_start_removes_exact_container_and_workspace() -> None:
    """create 后、start 前到期时不启动，并按记录 ID 清理两类资源。"""

    created_at = _NOW + timedelta(seconds=10)
    launcher, runtime, _clock, _events = _launcher(
        (_NOW, created_at, created_at + timedelta(seconds=1), created_at + timedelta(seconds=30))
    )

    with pytest.raises(LocalLauncherFailure, match="launcher_binding_unavailable"):
        launcher.execute(_ARGUMENTS)

    assert runtime.created
    assert not runtime.started
    assert runtime.removed == [_CONTAINER_ID]
    assert len(runtime.cleaned) == 1


@pytest.mark.parametrize("mode", tuple(OneShotDispatchModeV1))
def test_broker_preflight_preserves_dispatch_purpose(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: OneShotDispatchModeV1,
) -> None:
    """原 RPC 的对账用途必须到达宿主，不能由默认启动预检阻断旧运行的读取。"""
    profile = OneShotProducerProfileV1(
        task_type=OutboxTaskTypeV1.QDRANT_CONTROL, producer_artifact_digest=_DIGEST_A,
        producer_profile_digest=_DIGEST_B, task_result_profile_id="postgres-backup-v1",
        maximum_runtime_seconds=7_200, locked_profile_canonical_bytes=b"{}",
    )
    engine = _HostTaskEngine()
    broker = linux_launcher_adapter.PosixInvocationScopedTaskBrokerV1(
        maintenance_task_set=InternalDueTaskSetV1.QDRANT_CONTROL,
        launcher_invocation_ref=_INVOCATION_REF, command_family=LocalCommandFamilyV1.INTERNAL_MAINTENANCE,
        baseline=_VERSION_BASELINE, registry=_ProducerRegistry(profile),
        # 故障注入替身：仅实现本用例调用的宿主预检接口，记录对账与启动用途。
        engine=cast(OneShotHostTaskEnginePort, engine), socket_root=tmp_path.resolve(),
        task_result_root=tmp_path.resolve(), boot_id_file=(tmp_path / "boot_id").resolve(), boottime_ns=lambda: 100,
    )
    broker._peer_pid = 123  # noqa: SLF001
    monkeypatch.setattr(linux_launcher_adapter, "_read_host_boot_id_v1", lambda _path: _HOST_BOOT_ID)
    preflight = broker._preflight_v1(OneShotBrokerRequestV1(  # noqa: SLF001
        launcher_invocation_ref=_INVOCATION_REF, sequence=1, action_code=OneShotBrokerActionV1.PREFLIGHT,
        arguments={"dispatch_mode": mode.value, "task_code": profile.task_type.value},
    ))
    assert engine.preflight_modes == [mode]
    assert preflight["host_boot_id"] == (_HOST_BOOT_ID if mode is OneShotDispatchModeV1.LAUNCH_ONCE else None)


@pytest.mark.parametrize("launch_error", (False, True))
def test_broker_launch_sets_cleanup_debt_and_generates_only_server_labels(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    launch_error: bool,
) -> None:
    """create 尝试保留诊断因果与清理债务；只有同 ticket 精确 cleanup 可解除。"""

    profile = OneShotProducerProfileV1(
        task_type=OutboxTaskTypeV1.QDRANT_CONTROL,
        producer_artifact_digest=_DIGEST_A,
        producer_profile_digest=_DIGEST_B,
        task_result_profile_id="postgres-backup-v1",
        maximum_runtime_seconds=7_200,
        locked_profile_canonical_bytes=b"{}",
    )
    baseline = _VERSION_BASELINE
    engine = _HostTaskEngine()
    broker = linux_launcher_adapter.PosixInvocationScopedTaskBrokerV1(
        maintenance_task_set=InternalDueTaskSetV1.QDRANT_CONTROL,
        launcher_invocation_ref=_INVOCATION_REF,
        command_family=LocalCommandFamilyV1.INTERNAL_MAINTENANCE,
        baseline=baseline,
        registry=_ProducerRegistry(profile),
        # 本测试进入 preflight、原候选核验、launch 与 cleanup 的真实端口。
        # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
        engine=cast(OneShotHostTaskEnginePort, engine),
        socket_root=tmp_path.resolve(),
        task_result_root=tmp_path.resolve(),
        boot_id_file=(tmp_path / "boot_id").resolve(),
        boottime_ns=lambda: 100,
    )
    broker._peer_pid = 123  # noqa: SLF001 - 直接测试认证后的 broker 状态机
    monkeypatch.setattr(linux_launcher_adapter, "_read_host_boot_id_v1", lambda _path: _HOST_BOOT_ID)
    preflight_request = OneShotBrokerRequestV1(
        launcher_invocation_ref=_INVOCATION_REF,
        sequence=1,
        action_code=OneShotBrokerActionV1.PREFLIGHT,
        arguments={
            "dispatch_mode": OneShotDispatchModeV1.LAUNCH_ONCE.value,
            "task_code": profile.task_type.value,
        },
    )
    preflight = broker._preflight_v1(preflight_request)  # noqa: SLF001
    deadline = 100 + (profile.maximum_runtime_seconds + 300) * 1_000_000_000
    task_input = OneShotTaskInputV1(
        outbox_ref=_OUTBOX_REF,
        operation_ref=_OPERATION_REF,
        attempt_count=1,
        task_code=profile.task_type.value,
        candidate_lock_digest=_DIGEST_A,
        version_manifest_digest=_DIGEST_B,
        database_claimed_at=_NOW,
        host_boot_id=_HOST_BOOT_ID,
        preclaim_boottime_ns=100,
        profile_deadline_boottime_ns=deadline,
        task_input={"backup_ref": _OPERATION_REF},
    )
    monkeypatch.setattr(
        linux_launcher_adapter,
        "_read_broker_input_descriptor_v1",
        lambda _descriptor: task_input.canonical_bytes,
    )
    launch_request = OneShotBrokerRequestV1(
        launcher_invocation_ref=_INVOCATION_REF,
        sequence=2,
        action_code=OneShotBrokerActionV1.LAUNCH,
        arguments={
            "attempt_count": 1,
            "dispatch_ticket": preflight["dispatch_ticket"],
            "input_digest": task_input.input_digest,
            "operation_ref": _OPERATION_REF,
            "outbox_ref": _OUTBOX_REF,
        },
    )

    inspection = DeletionClaimInspectionV1(
        _OUTBOX_REF, _OPERATION_REF, None, profile.task_type.value, 0, _NOW,
        canonical_json_bytes_v1(task_input.task_input_object()),
    )
    monkeypatch.setattr(
        linux_launcher_adapter, "_read_broker_input_descriptor_v1", lambda _fd: inspection.canonical_bytes,
    )
    broker._verify_deletion_claim_v1(  # noqa: SLF001
        OneShotBrokerRequestV1(
            launcher_invocation_ref=_INVOCATION_REF, sequence=2,
            action_code=OneShotBrokerActionV1.VERIFY_DELETION_CLAIM,
            arguments={
                "dispatch_ticket": preflight["dispatch_ticket"], "outbox_ref": _OUTBOX_REF,
                "operation_ref": _OPERATION_REF, "attempt_count": 0, "input_digest": inspection.input_digest,
            },
        ), 99,
    )
    monkeypatch.setattr(
        linux_launcher_adapter, "_read_broker_input_descriptor_v1", lambda _fd: task_input.canonical_bytes,
    )
    if launch_error:
        original_launch = engine.launch
        cause = PermissionError(13, "private runtime path")

        def fail_launch(spec: OneShotHostLaunchSpecV1) -> str:
            """模拟引擎已接收规格后发生的宿主异常。"""
            original_launch(spec)
            raise cause

        monkeypatch.setattr(engine, "launch", fail_launch)
        with pytest.raises(LocalLauncherFailure, match="^broker_launch_result_unknown$") as failure:
            broker._launch_v1(launch_request, 99)  # noqa: SLF001
        assert failure.value.__cause__ is cause
        assert str(failure.value) == "broker_launch_result_unknown"
    else:
        broker._launch_v1(launch_request, 99)  # noqa: SLF001
    assert engine.launch_spec is not None
    assert set(engine.launch_spec.server_labels) == ONE_SHOT_SERVER_LABEL_FIELDS_V1
    assert not ({"image", "argv", "environment", "host_path", "container_id"} & engine.launch_spec.server_labels.keys())
    with pytest.raises(LocalLauncherFailure, match="broker_cleanup_debt"):
        broker._preflight_v1(  # noqa: SLF001
            OneShotBrokerRequestV1(
                launcher_invocation_ref=_INVOCATION_REF,
                sequence=3,
                action_code=OneShotBrokerActionV1.PREFLIGHT,
                arguments={
                    "dispatch_mode": OneShotDispatchModeV1.LAUNCH_ONCE.value,
                    "task_code": profile.task_type.value,
                },
            )
        )

    cleanup_request = OneShotBrokerRequestV1(
        launcher_invocation_ref=_INVOCATION_REF,
        sequence=3,
        action_code=OneShotBrokerActionV1.CLEANUP,
        arguments={
            "attempt_count": 1,
            "dispatch_ticket": preflight["dispatch_ticket"],
            "outbox_ref": _OUTBOX_REF,
        },
    )
    if launch_error:
        with pytest.raises(LocalLauncherFailure, match="^broker_cleanup_identity_missing$"):
            broker._cleanup_v1(cleanup_request)  # noqa: SLF001
        assert engine.cleanup_query is None
        return
    assert broker._cleanup_v1(cleanup_request) == {"cleaned": True}  # noqa: SLF001
    assert engine.cleanup_query is not None
    assert engine.cleanup_query.bound_container_id == _CONTAINER_ID
    broker._preflight_v1(  # noqa: SLF001
        OneShotBrokerRequestV1(
            launcher_invocation_ref=_INVOCATION_REF,
            sequence=4,
            action_code=OneShotBrokerActionV1.PREFLIGHT,
            arguments={
                "dispatch_mode": OneShotDispatchModeV1.LAUNCH_ONCE.value,
                "task_code": profile.task_type.value,
            },
        )
    )


def test_broker_routes_direct_worker_without_fabricating_outbox_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """direct task_code 选择父工作 parser；标签与 LAUNCH 参数均不伪造 outbox 字段。"""

    profile = OneShotProducerProfileV1(
        task_type=OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER,
        producer_artifact_digest=_DIGEST_A,
        producer_profile_digest=_DIGEST_B,
        task_result_profile_id="direct-worker-host-supervision-v1",
        maximum_runtime_seconds=691_200,
        locked_profile_canonical_bytes=b"{}",
    )
    engine = _DirectHostTaskEngine()
    broker = linux_launcher_adapter.PosixInvocationScopedTaskBrokerV1(
        maintenance_task_set=None,
        launcher_invocation_ref=_INVOCATION_REF,
        command_family=LocalCommandFamilyV1.IMPORT_PACKAGE_PROCESSING,
        baseline=_VERSION_BASELINE,
        registry=_ProducerRegistry(profile),
        # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
        engine=cast(OneShotHostTaskEnginePort, engine),
        socket_root=tmp_path.resolve(),
        task_result_root=tmp_path.resolve(),
        boot_id_file=(tmp_path / "boot_id").resolve(),
        boottime_ns=lambda: 100,
    )
    broker._peer_pid = 123  # noqa: SLF001
    monkeypatch.setattr(linux_launcher_adapter, "_read_host_boot_id_v1", lambda _path: _HOST_BOOT_ID)
    preflight = broker._preflight_v1(  # noqa: SLF001
        OneShotBrokerRequestV1(
            launcher_invocation_ref=_INVOCATION_REF,
            sequence=1,
            action_code=OneShotBrokerActionV1.PREFLIGHT,
            arguments={"dispatch_mode": "launch_once", "task_code": "kb-import-build-worker"},
        )
    )
    profile_deadline = 100 + (691_200 + 300) * 1_000_000_000
    task_input = ImportBuildWorkerInputV1(
        launcher_invocation_ref=_INVOCATION_REF,
        task_code=OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER,
        candidate_lock_digest=_DIGEST_A,
        version_manifest_digest=_DIGEST_B,
        host_boot_id=_HOST_BOOT_ID,
        preclaim_boottime_ns=100,
        profile_deadline_boottime_ns=profile_deadline,
        operation_deadline_boottime_ns=100 + 691_200 * 1_000_000_000,
        operation_kind=ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING,
        authority_binding=ImportPackageIdentityContextBindingV1(
            operation_ref=_OPERATION_REF,
            space_ref="018f0a12-3459-7abc-8123-456789abcdef",
            manifest_digest=_DIGEST_A,
        ),
    )
    monkeypatch.setattr(
        linux_launcher_adapter,
        "_read_broker_input_descriptor_v1",
        lambda _descriptor: task_input.canonical_bytes,
    )
    request = OneShotBrokerRequestV1(
        launcher_invocation_ref=_INVOCATION_REF,
        sequence=2,
        action_code=OneShotBrokerActionV1.LAUNCH,
        arguments={
            "dispatch_ticket": preflight["dispatch_ticket"],
            "input_digest": task_input.input_digest,
            "operation_ref": _OPERATION_REF,
        },
    )

    broker._launch_v1(request, 99)  # noqa: SLF001

    assert engine.launch_spec is not None
    assert set(engine.launch_spec.server_labels) == DIRECT_ONE_SHOT_SERVER_LABEL_FIELDS_V1
    assert not {"outbox_ref", "attempt_count", "database_claimed_at"}.intersection(engine.launch_spec.server_labels)


@pytest.mark.parametrize("case", ("import", "wrong_operation", "completed", "supervision_failed", "cleanup_failed"))
def test_build_completion_notice_requires_original_identity_and_complete_host_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    """原命令族与操作绑定先于启动核对；只有成功监督并清理的实际构建产生完成通知。"""

    profile = OneShotProducerProfileV1(
        task_type=OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER,
        producer_artifact_digest=_DIGEST_A,
        producer_profile_digest=_DIGEST_B,
        task_result_profile_id="direct-worker-host-supervision-v1",
        maximum_runtime_seconds=691_200,
        locked_profile_canonical_bytes=b"{}",
    )
    engine = _DirectHostTaskEngine()
    monkeypatch.setattr(engine, "read_build_wake_generation", lambda _ref: None, raising=False)
    broker = linux_launcher_adapter.PosixInvocationScopedTaskBrokerV1(
        maintenance_task_set=None,
        launcher_invocation_ref=_INVOCATION_REF,
        command_family=(LocalCommandFamilyV1.IMPORT_PACKAGE_PROCESSING if case == "import"
                        else LocalCommandFamilyV1.KNOWLEDGE_VERSION_BUILD_PROCESSING),
        processing_operation_ref=("018f0a12-345f-7abc-8123-456789abcdef" if case == "wrong_operation"
                                  else _OPERATION_REF if case != "import" else None),
        baseline=_VERSION_BASELINE,
        registry=_ProducerRegistry(profile),
        # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
        engine=cast(OneShotHostTaskEnginePort, engine),
        socket_root=tmp_path.resolve(),
        task_result_root=tmp_path.resolve(),
        boot_id_file=(tmp_path / "boot_id").resolve(),
        boottime_ns=lambda: 100,
    )
    broker._peer_pid = 123  # noqa: SLF001
    monkeypatch.setattr(linux_launcher_adapter, "_read_host_boot_id_v1", lambda _path: _HOST_BOOT_ID)
    preflight = broker._preflight_v1(  # noqa: SLF001
        OneShotBrokerRequestV1(
            launcher_invocation_ref=_INVOCATION_REF,
            sequence=1,
            action_code=OneShotBrokerActionV1.PREFLIGHT,
            arguments={"dispatch_mode": "launch_once", "task_code": profile.task_type.value},
        )
    )
    space_ref = "018f0a12-3459-7abc-8123-456789abcdef"
    attempt_ref = "018f0a12-345a-7abc-8123-456789abcdef"
    task_input = ImportBuildWorkerInputV1(
        launcher_invocation_ref=_INVOCATION_REF,
        task_code=OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER,
        candidate_lock_digest=_DIGEST_A,
        version_manifest_digest=_DIGEST_B,
        host_boot_id=_HOST_BOOT_ID,
        preclaim_boottime_ns=100,
        profile_deadline_boottime_ns=100 + (691_200 + 300) * 1_000_000_000,
        operation_deadline_boottime_ns=100 + 72_000 * 1_000_000_000,
        operation_kind=ImportBuildOperationKindV1.KNOWLEDGE_VERSION_BUILD,
        authority_binding=KnowledgeBuildIdentityContextBindingV1(
            operation_ref=_OPERATION_REF,
            space_ref=space_ref,
            knowledge_version_ref="018f0a12-345b-7abc-8123-456789abcdef",
            attempt_ref=attempt_ref,
            source_snapshot_ref=_DIGEST_A,
            build_input_digest=_DIGEST_B,
            built_access_revision=7,
            collection_ref="kb_" + space_ref.replace("-", "") + "_" + attempt_ref.replace("-", ""),
            writer_credential_ref="018f0a12-345c-7abc-8123-456789abcdef",
            credential_expires_at=_NOW + timedelta(days=1),
            qdrant_setup_tasks={
                "build_collection_create": "018f0a12-345d-7abc-8123-456789abcdef",
                "writer_credential_issue": "018f0a12-345e-7abc-8123-456789abcdef",
            },
        ),
    )
    monkeypatch.setattr(
        linux_launcher_adapter,
        "_read_broker_input_descriptor_v1",
        lambda _descriptor: task_input.canonical_bytes,
    )

    request = OneShotBrokerRequestV1(
        launcher_invocation_ref=_INVOCATION_REF,
        sequence=2,
        action_code=OneShotBrokerActionV1.LAUNCH,
        arguments={
            "dispatch_ticket": preflight["dispatch_ticket"],
            "input_digest": task_input.input_digest,
            "operation_ref": _OPERATION_REF,
        },
    )
    assert broker.completed_build_operation_ref is None
    if case in {"import", "wrong_operation"}:
        code = "broker_direct_operation_not_permitted" if case == "import" else "broker_task_input_identity_mismatch"
        with pytest.raises(LocalLauncherFailure, match=code):
            broker._launch_v1(request, 99)  # noqa: SLF001
        assert engine.launch_spec is None
        return
    broker._launch_v1(request, 99)  # noqa: SLF001
    assert engine.launch_spec is not None
    assert broker.completed_build_operation_ref is None
    events: list[str] = []

    def supervise() -> None:
        """在监督完成之前拒绝提前提供完成通知。"""
        assert broker.completed_build_operation_ref is None
        events.append("supervise")
        if case == "supervision_failed":
            raise LocalLauncherFailure("direct_worker_failed")

    def cleanup() -> None:
        """让清理故障与真实工作器完成分别被观察。"""
        assert broker.completed_build_operation_ref is None
        events.append("cleanup")
        if case == "cleanup_failed":
            raise LocalLauncherFailure("broker_cleanup_failed")

    monkeypatch.setattr(engine, "supervise_after_client_exit", supervise, raising=False)
    monkeypatch.setattr(broker, "_remove_socket_tree_v1", cleanup)
    if case == "completed":
        broker.__exit__(None, None, None)
        assert broker.completed_build_operation_ref == _OPERATION_REF
    else:
        with pytest.raises(LocalLauncherFailure):
            broker.__exit__(None, None, None)
        assert broker.completed_build_operation_ref is None
    assert events == ["supervise", "cleanup"]
