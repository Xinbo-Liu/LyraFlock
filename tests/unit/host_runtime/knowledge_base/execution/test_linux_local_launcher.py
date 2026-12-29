"""验证 Linux root 启动器的 UID 分流、上下文换绑和精确清理。"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from types import TracebackType

import pytest

import knowledge_base.domain.foundation.version as version_contract
from agent_contracts.deployment.runtime_layout import (
    KNOWLEDGE_KBCTL_UID_V1,
    KNOWLEDGE_MAINTENANCE_UID_V1,
    KNOWLEDGE_SERVICE_GID_V1,
)
from agent_contracts.knowledge.primitives import KnowledgeContractError
from knowledge_base.application.control.kbctl_runtime import (
    KbctlExecutionError,
    parse_kbctl_invocation_v1,
)
from knowledge_base.application.control.local_launcher import (
    ContainerLauncherRuntimeProviderV1,
    LinuxLocalLauncherV1,
    authorize_local_command_v1,
    build_local_command_plan_from_invocation_v1,
    build_local_command_plan_v1,
)
from knowledge_base.domain.execution.execution_output import (
    AccessPublicationHintV1,
    AttachedControlOutputV1,
    KbctlExecutionEnvelopeV1,
)
from knowledge_base.domain.execution.local_launcher import (
    LauncherContextV1,
    LauncherTerminationRequestedV1,
    LocalCommandFamilyV1,
    LocalCommandPlanV1,
    LocalLauncherContractError,
    LocalLauncherFailure,
    OneShotBrokerActionV1,
    OneShotBrokerRequestV1,
    OneShotDispatchModeV1,
    OneShotPreflightResultV1,
    OneShotTaskInputV1,
    VerifiedRuntimeBindingRecordV1,
    parse_one_shot_broker_request_v1,
    parse_one_shot_task_input_v1,
)
from knowledge_base.domain.execution.service_endpoints import (
    ImportProcessingSlotV1,
    KnowledgeServiceEndpointProfileV1,
    KnowledgeServiceEndpointsV1,
)
from knowledge_base.domain.foundation.version import KnowledgeContractBaselineV1
from knowledge_base.domain.governance.control import (
    DatabaseMigrationBindingV1,
    InternalControlCommandV1,
    InternalDueTaskSetV1,
    KbctlInvocationV1,
)
from knowledge_base.domain.governance.outbox import (
    ONE_SHOT_CLEANUP_WINDOW_SECONDS_V1,
    OutboxTaskTypeV1,
    task_profile_runtime_seconds_v1,
)
from knowledge_base.domain.import_processing.document_processing_runtime import DocumentProcessingArtifactIdentityV1
from knowledge_base.ports.local_launcher import (
    AuthenticatedLocalCallerV1,
    KbctlContainerSpecV1,
    LauncherWorkspaceV1,
    LocalCallerSourceV1,
)
from tests.unit.knowledge_base._version_test_support import (
    FOREIGN_DOCUMENT_VERSION,
    GENERIC_DOCUMENT_VERSION,
    make_knowledge_contract_baseline,
)

_OPERATION_REF = "018f0a12-3456-7abc-8123-456789abcdef"
_INVOCATION_REF = "018f0a12-3457-7abc-8123-456789abcdef"
_DIGEST = "sha256:" + "a" * 64
_OTHER_DIGEST = "sha256:" + "b" * 64
_CONTAINER_ID = "c" * 64
_OUTBOX_REF = "018f0a12-3458-7abc-8123-456789abcdef"
_HOST_BOOT_ID = "12345678-1234-4234-8234-123456789abc"
_NOW = datetime(2026, 8, 30, 8, 0, tzinfo=UTC)
_DDL_DIGEST = "sha256:" + "d" * 64
_VERSION_BASELINE = replace(make_knowledge_contract_baseline(_DIGEST, _OTHER_DIGEST), vector_profile_digest=_DDL_DIGEST)
_ACTIVE_ADMINISTRATIVE_ARGUMENTS = (
    "space.close.v1",
    "--operation-ref",
    _OPERATION_REF,
    "--space-ref",
    _OUTBOX_REF,
    "--expected-access-revision",
    "1",
)
_MAINTENANCE_ARGUMENTS = InternalDueTaskSetV1.QDRANT_CONTROL.arguments


@pytest.fixture(autouse=True)
def _select_test_contract_version(monkeypatch: pytest.MonkeyPatch) -> None:
    """使启动器用例不依赖工作树当时的发布选择。"""

    monkeypatch.setattr(
        version_contract,
        "selected_knowledge_base_contract_version_v1",
        lambda: GENERIC_DOCUMENT_VERSION,
    )


class _Baseline:
    """返回通用测试基线完整对象中的稳定固定字段。"""

    def __init__(self, document_version: str = GENERIC_DOCUMENT_VERSION) -> None:
        self.document_version = document_version

    def resolve_and_publish(self) -> KnowledgeContractBaselineV1:
        return replace(_VERSION_BASELINE, document_version=self.document_version)


class _Runtime:
    """记录 launcher 对宿主能力的精确调用。"""

    def __init__(self, caller: AuthenticatedLocalCallerV1) -> None:
        self.caller = caller
        self.binding_calls: list[str] = []
        self.spec: KbctlContainerSpecV1 | None = None
        self.staged_contexts: list[LauncherContextV1] = []
        self.removed: list[str] = []
        self.cleaned: list[LauncherWorkspaceV1] = []
        self.start_error: BaseException | None = None
        self.cleanup_error: BaseException | None = None
        self.import_capacity_error: LocalLauncherFailure | None = None

    def require_import_capacity(self) -> None:
        if self.import_capacity_error is not None:
            raise self.import_capacity_error

    def identify_caller(self) -> AuthenticatedLocalCallerV1:
        return self.caller

    def verify_binding(
        self,
        binding_id: str,
        *,
        baseline: KnowledgeContractBaselineV1,
        observed_at: datetime,
    ) -> VerifiedRuntimeBindingRecordV1:
        assert baseline.document_version == GENERIC_DOCUMENT_VERSION
        assert observed_at == _NOW
        self.binding_calls.append(binding_id)
        if binding_id == "knowledge-project-service-image-digest":
            evidence = {"final_linux_amd64_manifest_digest": _DIGEST}
        elif binding_id == "docling-worker-image-digest":
            evidence = {
                "final_linux_amd64_manifest_digest": _DIGEST,
                "parser_policy_digest": _OTHER_DIGEST,
            }
        else:
            evidence = {"launcher_digest": _OTHER_DIGEST}
        return VerifiedRuntimeBindingRecordV1(binding_id, _OTHER_DIGEST, evidence)

    def stage_workspace(
        self,
        *,
        plan: LocalCommandPlanV1,
        context: LauncherContextV1,
        secret_id: str,
    ) -> LauncherWorkspaceV1:
        self.staged_contexts.append(context)
        expected_secret_id = (
            "postgres_migrator_credentials"
            if plan.command_family is LocalCommandFamilyV1.DATABASE_MIGRATION
            else "postgres_control_service_credentials"
        )
        assert secret_id == expected_secret_id
        request_file = (
            Path("/run/lyraflock-kb/kbctl-request") / context.invocation_ref / "request.json"
            if plan.administrative_request_bytes is not None
            else None
        )
        return LauncherWorkspaceV1(
            invocation_ref=context.invocation_ref,
            request_file=request_file,
            context_file=(Path("/run/lyraflock-kb/kbctl-context") / context.invocation_ref / "launcher-context.json"),
            baseline_file=Path("/run/lyraflock-kb/version-baseline.json"),
            secret_file=Path("/run/lyraflock-kb/secrets") / context.invocation_ref / expected_secret_id,
            secret_target=PurePosixPath("/run/secrets") / expected_secret_id,
        )

    def resolve_image_reference(self, manifest_digest: str) -> str:
        return "lyraflock-kb/project-service@" + manifest_digest

    def create_container(self, spec: KbctlContainerSpecV1) -> str:
        self.spec = spec
        return _CONTAINER_ID

    def start_container(self, container_id: str, *, spec: KbctlContainerSpecV1) -> AttachedControlOutputV1:
        assert container_id == _CONTAINER_ID
        assert spec is self.spec
        if self.start_error is not None:
            raise self.start_error
        return AttachedControlOutputV1(0, KbctlExecutionEnvelopeV1(
            spec.invocation_ref, spec.plan.invocation_digest, "",
        ).encode())

    def remove_container(self, container_id: str) -> None:
        self.removed.append(container_id)

    def cleanup_workspace(self, workspace: LauncherWorkspaceV1) -> None:
        self.cleaned.append(workspace)
        if self.cleanup_error is not None:
            raise self.cleanup_error


class _MigrationBindingResolver:
    """从测试已接受的两项 proof 形成与生产字段完全相同的迁移绑定。"""

    def __init__(self, failure: LocalLauncherFailure | None = None) -> None:
        self.failure = failure
        self.calls: list[tuple[KnowledgeContractBaselineV1, str, str, str]] = []

    def resolve(
        self,
        *,
        baseline: KnowledgeContractBaselineV1,
        launcher_binding_record: VerifiedRuntimeBindingRecordV1,
        project_image_verification_record: VerifiedRuntimeBindingRecordV1,
        project_image_manifest_digest: str,
    ) -> DatabaseMigrationBindingV1:
        self.calls.append(
            (
                baseline,
                launcher_binding_record.record_digest,
                project_image_verification_record.record_digest,
                project_image_manifest_digest,
            )
        )
        if self.failure is not None:
            raise self.failure
        return _build_migration_binding(
            baseline=baseline,
            launcher_binding_record_digest=launcher_binding_record.record_digest,
            project_image_verification_record_digest=project_image_verification_record.record_digest,
            project_image_manifest_digest=project_image_manifest_digest,
        )


class _MigrationReleaseIdentity:
    """模拟容器从自身同一发布资源独立复算完整迁移绑定。"""

    def build(
        self,
        *,
        baseline: KnowledgeContractBaselineV1,
        launcher_binding_record_digest: str,
        project_image_verification_record_digest: str,
        project_image_manifest_digest: str,
    ) -> DatabaseMigrationBindingV1:
        return _build_migration_binding(
            baseline=baseline,
            launcher_binding_record_digest=launcher_binding_record_digest,
            project_image_verification_record_digest=project_image_verification_record_digest,
            project_image_manifest_digest=project_image_manifest_digest,
        )


def _build_migration_binding(
    *,
    baseline: KnowledgeContractBaselineV1,
    launcher_binding_record_digest: str,
    project_image_verification_record_digest: str,
    project_image_manifest_digest: str,
) -> DatabaseMigrationBindingV1:
    """构造宿主与容器测试共同复算、但不经 context 传输的完整绑定。"""

    return DatabaseMigrationBindingV1(
        version_baseline=baseline,
        migration_artifact_version="v0.0.3",
        migration_filename="baseline.sql",
        ddl_sha256=_DDL_DIGEST,
        locked_catalog_identity_digest=b"s" * 32,
        launcher_binding_record_digest=launcher_binding_record_digest,
        project_image_verification_record_digest=project_image_verification_record_digest,
        project_image_manifest_digest=project_image_manifest_digest,
    )


class _Broker:
    """记录 invocation broker 必须早于 workspace 启动并晚于 kbctl 退出。"""

    def __init__(self, events: list[str], *, completed_build_operation_ref: str | None = None) -> None:
        self._events = events
        self.socket_path = Path(f"/run/lyraflock-kb/task-broker/{_INVOCATION_REF}/broker.sock")
        self.completed_build_operation_ref: str | None = None
        self._completion_after_exit = completed_build_operation_ref

    def __enter__(self) -> _Broker:
        self._events.append("broker-enter")
        return self

    def bind_kbctl_container(self, container_id: str) -> None:
        assert container_id == _CONTAINER_ID
        self._events.append("broker-bind")

    def __exit__(
        self,
        exception_type: type[BaseException] | None,
        exception: BaseException | None,
        traceback: object | None,
    ) -> None:
        del exception_type, exception, traceback
        self._events.append("broker-exit")
        self.completed_build_operation_ref = self._completion_after_exit


class _BrokerFactory:
    """只为同一已验证 invocation 创建一个测试 broker。"""

    def __init__(self, events: list[str], *, completed_build_operation_ref: str | None = None) -> None:
        self._events = events
        self._completed_build_operation_ref = completed_build_operation_ref

    def create(
        self,
        *,
        launcher_invocation_ref: str,
        command_family: LocalCommandFamilyV1,
        baseline: KnowledgeContractBaselineV1,
        project_image_reference: str,
        project_image_manifest_digest: str,
        document_processing_artifacts: DocumentProcessingArtifactIdentityV1 | None,
        maintenance_task_set: InternalDueTaskSetV1 | None,
        processing_operation_ref: str | None,
    ) -> _Broker:
        assert processing_operation_ref == (
            _OPERATION_REF if command_family is LocalCommandFamilyV1.KNOWLEDGE_VERSION_BUILD_PROCESSING else None
        )
        assert isinstance(maintenance_task_set, InternalDueTaskSetV1) == (
            command_family is LocalCommandFamilyV1.INTERNAL_MAINTENANCE
        )
        assert launcher_invocation_ref == _INVOCATION_REF
        assert command_family in {
            LocalCommandFamilyV1.INTERNAL_MAINTENANCE,
            LocalCommandFamilyV1.IMPORT_PACKAGE_PROCESSING,
            LocalCommandFamilyV1.KNOWLEDGE_VERSION_BUILD_PROCESSING,
        }
        assert baseline.document_version == GENERIC_DOCUMENT_VERSION
        assert baseline.runtime_bytes == _VERSION_BASELINE.runtime_bytes
        assert project_image_reference == f"lyraflock-kb/project-service@{_DIGEST}"
        assert project_image_manifest_digest == _DIGEST
        if command_family is LocalCommandFamilyV1.IMPORT_PACKAGE_PROCESSING:
            assert document_processing_artifacts == DocumentProcessingArtifactIdentityV1(
                project_binding_record_digest=_OTHER_DIGEST,
                project_image_manifest_digest=_DIGEST,
                parser_binding_record_digest=_OTHER_DIGEST,
                parser_image_manifest_digest=_DIGEST,
                parser_policy_digest=_OTHER_DIGEST,
            )
        else:
            assert document_processing_artifacts is None
        self._events.append("broker-create")
        return _Broker(self._events, completed_build_operation_ref=self._completed_build_operation_ref)


class _BrokerRuntime(_Runtime):
    """在原宿主 fake 上记录 broker、容器和清理的精确先后关系。"""

    def __init__(self, events: list[str], *, caller: AuthenticatedLocalCallerV1) -> None:
        super().__init__(caller)
        self._events = events

    def verify_binding(
        self,
        binding_id: str,
        *,
        baseline: KnowledgeContractBaselineV1,
        observed_at: datetime,
    ) -> VerifiedRuntimeBindingRecordV1:
        assert baseline.document_version == GENERIC_DOCUMENT_VERSION
        assert observed_at == _NOW
        self.binding_calls.append(binding_id)
        if binding_id == "knowledge-project-service-image-digest":
            evidence = {"final_linux_amd64_manifest_digest": _DIGEST}
        elif binding_id == "docling-worker-image-digest":
            evidence = {
                "final_linux_amd64_manifest_digest": _DIGEST,
                "parser_policy_digest": _OTHER_DIGEST,
            }
        else:
            evidence = {"launcher_digest": _OTHER_DIGEST}
        return VerifiedRuntimeBindingRecordV1(binding_id, _OTHER_DIGEST, evidence)

    def stage_workspace(
        self,
        *,
        plan: LocalCommandPlanV1,
        context: LauncherContextV1,
        secret_id: str,
    ) -> LauncherWorkspaceV1:
        self._events.append("stage")
        return super().stage_workspace(plan=plan, context=context, secret_id=secret_id)

    def create_container(self, spec: KbctlContainerSpecV1) -> str:
        self._events.append("create")
        return super().create_container(spec)

    def start_container(self, container_id: str, *, spec: KbctlContainerSpecV1) -> AttachedControlOutputV1:
        self._events.append("start")
        return super().start_container(container_id, spec=spec)

    def remove_container(self, container_id: str) -> None:
        self._events.append("remove")
        super().remove_container(container_id)

    def cleanup_workspace(self, workspace: LauncherWorkspaceV1) -> None:
        self._events.append("workspace-cleanup")
        super().cleanup_workspace(workspace)


class _Reader:
    """模拟容器固定三文件 reader，并记录是否越权读取请求。"""

    def __init__(
        self,
        *,
        context: bytes,
        request: bytes,
        baseline: KnowledgeContractBaselineV1 | None = None,
    ) -> None:
        self.context = context
        self.request = request
        self.baseline = baseline or _VERSION_BASELINE
        self.request_reads = 0

    def read_context(self) -> bytes:
        return self.context

    def read_request(self) -> bytes:
        self.request_reads += 1
        return self.request

    def read_baseline(self) -> KnowledgeContractBaselineV1:
        return self.baseline


def _operator_caller() -> AuthenticatedLocalCallerV1:
    """构造已消费 sealed sudo handoff 的人工调用身份。"""

    return AuthenticatedLocalCallerV1(
        source_code=LocalCallerSourceV1.SUDO_OPERATOR,
        caller_uid=20001,
        caller_gid=20001,
        identity_code="verified_sudo_parent_and_sudo_environment_posix_uid",
        facts_digest=_DIGEST,
    )


def _root_caller() -> AuthenticatedLocalCallerV1:
    """构造经精确环境 handoff 的 root-owned one-shot 身份。"""

    return AuthenticatedLocalCallerV1(
        source_code=LocalCallerSourceV1.DIRECT_ROOT,
        caller_uid=0,
        caller_gid=0,
        identity_code="verified_direct_root_exact_environment",
        facts_digest=_DIGEST,
    )


def test_import_waits_before_binding_checks_or_workspace_when_capacity_is_low() -> None:
    runtime = _Runtime(_root_caller())
    runtime.import_capacity_error = LocalLauncherFailure("knowledge_import_gpu_capacity_pending")
    launcher = LinuxLocalLauncherV1(baseline=_Baseline(), runtime=runtime)
    with pytest.raises(LocalLauncherFailure, match="knowledge_import_gpu_capacity_pending"):
        launcher.execute(("internal", "process-import-package", "--operation-ref", _OPERATION_REF))
    assert not runtime.binding_calls and not runtime.staged_contexts


def _maintenance_caller() -> AuthenticatedLocalCallerV1:
    """构造物理 root 的 unit、MainPID、cgroup、argv 核对通过后映射出的逻辑 maintenance 身份。"""

    return AuthenticatedLocalCallerV1(
        source_code=LocalCallerSourceV1.SYSTEMD_MAINTENANCE,
        caller_uid=KNOWLEDGE_MAINTENANCE_UID_V1,
        caller_gid=KNOWLEDGE_SERVICE_GID_V1,
        identity_code="verified_host_caller_facts_then_uid_10034_gid_10100",
        facts_digest=_DIGEST,
    )


def test_catalog_content_match_plan_preserves_complete_query_identity() -> None:
    """目录调用重建完整摘要参数并保持 tuple，不覆盖调用方传入的命令变量。"""
    arguments = ("catalog", "content_match", "--organization-context-ref", "internal-development",
                 "--space-ref", _OUTBOX_REF, "--subject-ref", _INVOCATION_REF, "--content-digest", _DIGEST)
    invocation = parse_kbctl_invocation_v1(arguments)
    rebuilt = build_local_command_plan_from_invocation_v1(invocation)
    assert isinstance(rebuilt.arguments, tuple)
    assert parse_kbctl_invocation_v1(rebuilt.arguments) == invocation
    assert build_local_command_plan_v1(arguments).invocation_digest == rebuilt.invocation_digest


def test_operator_state_change_builds_exact_profile_without_task_broker() -> None:
    """人工命令只形成请求单文件和控制凭据，即使已注入 factory 也不创建 broker。"""

    runtime = _Runtime(_operator_caller())
    broker_events: list[str] = []
    launcher = LinuxLocalLauncherV1(
        baseline=_Baseline(),
        runtime=runtime,
        broker_factory=_BrokerFactory(broker_events),
        clock=lambda: _NOW,
        invocation_ref_factory=lambda: _INVOCATION_REF,
    )

    exit_code = launcher.execute(_ACTIVE_ADMINISTRATIVE_ARGUMENTS)

    assert exit_code == 0
    assert runtime.binding_calls == [
        "knowledge-local-command-launcher",
        "knowledge-project-service-image-digest",
    ]
    assert runtime.spec is not None
    assert runtime.spec.user == f"{KNOWLEDGE_KBCTL_UID_V1}:{KNOWLEDGE_SERVICE_GID_V1}"
    assert runtime.spec.network_name == "knowledge_data"
    assert runtime.spec.network_address == "172.30.1.80"
    assert runtime.spec.maximum_runtime_seconds == 900
    assert runtime.spec.workspace.request_file is not None
    assert runtime.spec.broker_socket is None
    assert broker_events == []
    assert runtime.removed == [_CONTAINER_ID]
    assert [item.invocation_ref for item in runtime.cleaned] == [_INVOCATION_REF]


@pytest.mark.parametrize("task_set", list(InternalDueTaskSetV1))
def test_internal_due_broker_is_mounted_bound_and_exits_before_cleanup(task_set: InternalDueTaskSetV1) -> None:
    """维护覆盖末次领取的完整期限，broker 随外层收尾；认证仍仅有 30 秒入场期限。"""

    events: list[str] = []
    caller = _maintenance_caller() if task_set is InternalDueTaskSetV1.QDRANT_CONTROL else _root_caller()
    runtime = _BrokerRuntime(events, caller=caller)
    arguments = ("internal", "run-due", "--task-set", task_set.value, "--reconcile-result-unknown")
    assert task_set.arguments == arguments
    plan = build_local_command_plan_v1(arguments)
    import_slot = ImportProcessingSlotV1.SECOND if plan.uses_import_control_slot else None
    endpoints = KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.REMOTE_INTEGRATION)

    class _ActiveBaseline:
        """返回 broker 当前已验证基线。"""

        @staticmethod
        def resolve_and_publish() -> KnowledgeContractBaselineV1:
            return _VERSION_BASELINE

    launcher = LinuxLocalLauncherV1(
        baseline=_ActiveBaseline(),
        runtime=runtime,
        broker_factory=_BrokerFactory(events),
        service_endpoints=endpoints,
        import_slot=import_slot,
        clock=lambda: _NOW,
        invocation_ref_factory=lambda: _INVOCATION_REF,
    )

    assert launcher.execute_plan(plan).exit_code == 0
    assert runtime.spec is not None
    if import_slot is not None:
        expected_network = endpoints.import_network_addresses(import_slot)[0]
    elif task_set is InternalDueTaskSetV1.QDRANT_CONTROL:
        expected_network = endpoints.postgres_deletion_network_address
    else:
        expected_network = endpoints.control_container_network_address
    assert (runtime.spec.network_name, runtime.spec.network_address) == expected_network
    assert runtime.spec.broker_socket == Path(f"/run/lyraflock-kb/task-broker/{_INVOCATION_REF}/broker.sock")
    assert runtime.spec.plan.internal_command is InternalControlCommandV1.RUN_DUE
    assert runtime.spec.plan.internal_task_set is task_set
    assert runtime.spec.maximum_runtime_seconds == 2 * (
        task_profile_runtime_seconds_v1(task_set.task_type) + ONE_SHOT_CLEANUP_WINDOW_SECONDS_V1
    )
    context = runtime.staged_contexts[0]
    assert (context.expires_at - context.created_at).total_seconds() == 30
    assert events == [
        "broker-create",
        "broker-enter",
        "stage",
        "create",
        "broker-bind",
        "start",
        "broker-exit",
        "remove",
        "workspace-cleanup",
    ]


@pytest.mark.parametrize("task_set", list(InternalDueTaskSetV1))
def test_internal_due_rejects_mismatched_control_slot_and_cleans_entered_resources(
    task_set: InternalDueTaskSetV1,
) -> None:
    """缺少必要槽位或误带槽位时不创建容器，已进入的 broker 和工作区仍完整结清。"""

    plan = build_local_command_plan_v1(task_set.arguments)
    events: list[str] = []
    caller = _maintenance_caller() if task_set is InternalDueTaskSetV1.QDRANT_CONTROL else _root_caller()
    runtime = _BrokerRuntime(events, caller=caller)
    launcher = LinuxLocalLauncherV1(
        baseline=_Baseline(),
        runtime=runtime,
        broker_factory=_BrokerFactory(events),
        import_slot=None if plan.uses_import_control_slot else ImportProcessingSlotV1.SECOND,
        clock=lambda: _NOW,
        invocation_ref_factory=lambda: _INVOCATION_REF,
    )
    error_code = ("launcher_import_slot_missing" if plan.uses_import_control_slot
                  else "launcher_container_profile_mismatch")

    with pytest.raises(LocalLauncherFailure, match=f"^{error_code}$"):
        launcher.execute_plan(plan)

    assert runtime.spec is None
    assert runtime.removed == []
    assert [item.invocation_ref for item in runtime.cleaned] == [_INVOCATION_REF]
    assert events == ["broker-create", "broker-enter", "stage", "broker-exit", "workspace-cleanup"]


def test_scheduled_plan_rejects_canonical_identity_and_argv_task_set_drift() -> None:
    """类型化调度语义必须与唯一 canonical identity 和规范 argv 同时闭合。"""

    plan = build_local_command_plan_v1(InternalDueTaskSetV1.DELETION.arguments)
    tampered_identity = plan.invocation_canonical_bytes.replace(
        b'"task_set":"deletion"',
        b'"task_set":"evaluation"',
    )
    assert tampered_identity != plan.invocation_canonical_bytes
    with pytest.raises(LocalLauncherContractError, match="argv 与规范 identity 不一致"):
        replace(plan, invocation_canonical_bytes=tampered_identity)


@pytest.mark.parametrize("stage", ("broker-enter", "stage", "create", "start", "broker-exit", "remove"))
def test_termination_preserves_resource_handoff_and_entire_cleanup(
    stage: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实信号覆盖身份交接和首次收尾窗口；停止后原 broker、容器及凭据各结清一次。"""
    import os
    import signal

    from knowledge_base.adapters.execution.launcher_termination import hold_launcher_termination_v1

    events: list[str] = []
    runtime = _BrokerRuntime(events, caller=_maintenance_caller())

    def stop() -> None:
        if os.name == "posix":
            os.kill(os.getpid(), signal.SIGTERM)
        else:
            signal.raise_signal(signal.SIGTERM)

    if stage.startswith("broker-"):
        method_name = "__enter__" if stage == "broker-enter" else "__exit__"
        original = getattr(_Broker, method_name)

        def broker_hook(self: _Broker, *args: object) -> object:
            result = original(self, *args)
            stop()
            return result

        monkeypatch.setattr(_Broker, method_name, broker_hook)
    else:
        method_name = {
            "stage": "stage_workspace", "create": "create_container",
            "start": "start_container", "remove": "remove_container",
        }[stage]
        original = getattr(runtime, method_name)

        def runtime_hook(*args: object, **kwargs: object) -> object:
            result = original(*args, **kwargs)
            stop()
            return result

        monkeypatch.setattr(runtime, method_name, runtime_hook)

    previous = signal.getsignal(signal.SIGTERM)
    with hold_launcher_termination_v1() as termination:
        launcher = LinuxLocalLauncherV1(
            baseline=_Baseline(), runtime=runtime, broker_factory=_BrokerFactory(events),
            clock=lambda: _NOW, invocation_ref_factory=lambda: _INVOCATION_REF,
            termination_control=termination,
        )
        with pytest.raises(LauncherTerminationRequestedV1) as stopped:
            launcher.execute(_MAINTENANCE_ARGUMENTS)
        assert stopped.value.signal_number == signal.SIGTERM
        # 首次请求已经交付，第二个真实停止信号不会中断原收尾或制造另一执行。
        stop()
    assert signal.getsignal(signal.SIGTERM) is previous
    assert events.count("broker-exit") == 1
    assert len(runtime.removed) == (0 if stage in {"broker-enter", "stage"} else 1)
    assert len(runtime.cleaned) == (0 if stage == "broker-enter" else 1)
    assert "start" not in events or stage in {"start", "broker-exit", "remove"}


@pytest.mark.parametrize("cleanup_owner", ("runtime", "broker"))
def test_pending_termination_does_not_hide_cleanup_failure(
    cleanup_owner: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """收尾首个停止请求只延期，真实清理失败保持优先且不重复关闭 broker。"""
    import signal

    from knowledge_base.adapters.execution.launcher_termination import hold_launcher_termination_v1

    events: list[str] = []

    class Runtime(_BrokerRuntime):
        def remove_container(self, container_id: str) -> None:
            signal.raise_signal(signal.SIGTERM)
            super().remove_container(container_id)

    runtime = Runtime(events, caller=_maintenance_caller())
    if cleanup_owner == "runtime":
        runtime.cleanup_error = OSError("synthetic cleanup failure")
    else:
        original_exit = _Broker.__exit__

        def failed_exit(
            self: _Broker, exc_type: type[BaseException] | None,
            exc_value: BaseException | None, traceback: TracebackType | None,
        ) -> None:
            signal.raise_signal(signal.SIGTERM)
            original_exit(self, exc_type, exc_value, traceback)
            raise OSError("synthetic broker cleanup failure")

        monkeypatch.setattr(_Broker, "__exit__", failed_exit)
    with (pytest.raises(LocalLauncherFailure, match="launcher_cleanup_failed"),
          hold_launcher_termination_v1() as termination):
        launcher = LinuxLocalLauncherV1(
            baseline=_Baseline(), runtime=runtime, broker_factory=_BrokerFactory(events),
            clock=lambda: _NOW, invocation_ref_factory=lambda: _INVOCATION_REF,
            termination_control=termination,
        )
        launcher.execute(_MAINTENANCE_ARGUMENTS)
    assert events.count("broker-exit") == 1
    assert runtime.removed == [_CONTAINER_ID]
    assert len(runtime.cleaned) == 1


def test_internal_due_fails_before_workspace_when_broker_factory_is_missing() -> None:
    """internal due 不得在 broker 能力缺失时启动一个无法消费 outbox 的容器。"""

    runtime = _Runtime(_maintenance_caller())
    launcher = LinuxLocalLauncherV1(
        baseline=_Baseline(),
        runtime=runtime,
        clock=lambda: _NOW,
        invocation_ref_factory=lambda: _INVOCATION_REF,
    )

    with pytest.raises(LocalLauncherFailure, match="launcher_broker_unavailable"):
        launcher.execute(_MAINTENANCE_ARGUMENTS)

    assert runtime.spec is None
    assert runtime.cleaned == []


@pytest.mark.parametrize("cleanup_fails", (False, True))
def test_verified_public_output_precedes_broker_cleanup_and_failure_does_not_publish_hint(cleanup_fails: bool) -> None:
    """公开输出逐字写回后才收尾；清理失败仍保留原输出，但不能把提示交给宿主唤醒。"""
    events: list[str] = []
    output = "{\"result\":\"合成资料\"}\r\n\n".encode()

    class Runtime(_BrokerRuntime):
        def start_container(self, container_id: str, *, spec: KbctlContainerSpecV1) -> AttachedControlOutputV1:
            assert container_id == _CONTAINER_ID
            events.append("start")
            return AttachedControlOutputV1(0, KbctlExecutionEnvelopeV1(
                spec.invocation_ref, spec.plan.invocation_digest, output.decode(),
                (OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH,), AccessPublicationHintV1.REQUIRED,
            ).encode())

    runtime = Runtime(events, caller=_maintenance_caller())
    if cleanup_fails:
        runtime.cleanup_error = OSError("synthetic cleanup failure")
    written: list[bytes] = []

    def write(raw: bytes) -> None:
        written.append(raw)
        events.append("public-output")

    launcher = LinuxLocalLauncherV1(
        baseline=_Baseline(), runtime=runtime, broker_factory=_BrokerFactory(events),
        clock=lambda: _NOW, invocation_ref_factory=lambda: _INVOCATION_REF, write_public_stdout=write,
    )
    plan = build_local_command_plan_v1(_MAINTENANCE_ARGUMENTS)
    if cleanup_fails:
        with pytest.raises(LocalLauncherFailure, match="launcher_cleanup_failed"):
            launcher.execute_plan(plan)
    else:
        result = launcher.execute_plan(plan)
        assert result.exit_code == 0 and result.envelope is not None
        assert result.envelope.access_publication is AccessPublicationHintV1.REQUIRED
    assert written == [output]
    assert events.index("public-output") < events.index("broker-exit") < events.index("remove")
    assert events.index("remove") < events.index("workspace-cleanup")


@pytest.mark.parametrize("fault", ("identity", "tail", "duplicate", "over-budget"))
def test_private_execution_envelope_rejects_other_calls_and_incomplete_framing(fault: str) -> None:
    """公开正文允许换行，但私有执行结果 JSON 必须是当前调用的一个完整、有界规范对象。"""
    envelope = KbctlExecutionEnvelopeV1(_INVOCATION_REF, _DIGEST, "{}\r\n")
    raw = envelope.encode()
    if fault == "identity":
        raw = raw.replace(_INVOCATION_REF.encode(), _OPERATION_REF.encode())
    elif fault == "tail":
        raw += b"{}\n"
    elif fault == "duplicate":
        raw = raw.replace(b'{"access_publication":', b'{"schema_version":1,"access_publication":')
    else:
        raw = b" " * 4_194_305
    with pytest.raises(ValueError):
        KbctlExecutionEnvelopeV1.decode(raw, invocation_ref=_INVOCATION_REF, invocation_digest=_DIGEST)


@pytest.mark.parametrize(
    ("arguments", "expected_bindings", "worker_seconds"),
    [
        (
            ("internal", InternalControlCommandV1.PROCESS_IMPORT_PACKAGE.value, "--operation-ref", _OPERATION_REF),
            [
                "knowledge-local-command-launcher",
                "knowledge-project-service-image-digest",
                "docling-worker-image-digest",
            ],
            691_200,
        ),
        (
            (
                "internal",
                InternalControlCommandV1.PROCESS_KNOWLEDGE_VERSION_BUILD.value,
                "--operation-ref",
                _OPERATION_REF,
            ),
            ["knowledge-local-command-launcher", "knowledge-project-service-image-digest"],
            72_000,
        ),
    ],
)
@pytest.mark.parametrize("completion", ("none", "completed", "control_failed"))
def test_parent_commands_enter_the_single_verified_broker_path(
    arguments: tuple[str, ...],
    expected_bindings: list[str],
    worker_seconds: int,
    completion: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """资料处理惰性加载解析器身份；两类父任务共用受控 broker，并清理运行容器。"""

    broker_events: list[str] = []
    runtime = _Runtime(_root_caller())
    completed_build = (_OPERATION_REF if completion != "none"
                       and arguments[1] == InternalControlCommandV1.PROCESS_KNOWLEDGE_VERSION_BUILD.value else None)
    if completion == "control_failed":
        monkeypatch.setattr(runtime, "start_container", lambda *_args, **_kwargs: AttachedControlOutputV1(65, b""))
    launcher = LinuxLocalLauncherV1(
        baseline=_Baseline(),
        runtime=runtime,
        broker_factory=_BrokerFactory(broker_events, completed_build_operation_ref=completed_build),
        import_slot=(ImportProcessingSlotV1.SECOND
                     if arguments[1] == InternalControlCommandV1.PROCESS_IMPORT_PACKAGE.value else None),
        clock=lambda: _NOW,
        invocation_ref_factory=lambda: _INVOCATION_REF,
    )

    result = launcher.execute_plan(build_local_command_plan_v1(arguments))
    assert result.exit_code == (65 if completion == "control_failed" else 0)
    assert result.completed_build_operation_ref == (None if completion == "control_failed" else completed_build)

    assert runtime.binding_calls == expected_bindings
    assert broker_events == ["broker-create", "broker-enter", "broker-bind", "broker-exit"]
    assert len(runtime.staged_contexts) == 1
    assert runtime.spec is not None
    assert runtime.spec.maximum_runtime_seconds == worker_seconds + ONE_SHOT_CLEANUP_WINDOW_SECONDS_V1
    assert runtime.removed == [_CONTAINER_ID]


def test_broker_request_and_task_input_require_exact_canonical_closed_schemas() -> None:
    """RPC 参数不携带宿主配置，FD 输入的任一固定字段变化都必须重算摘要。"""

    request = OneShotBrokerRequestV1(
        launcher_invocation_ref=_INVOCATION_REF,
        sequence=1,
        action_code=OneShotBrokerActionV1.PREFLIGHT,
        arguments={
            "dispatch_mode": OneShotDispatchModeV1.LAUNCH_ONCE.value,
            "task_code": "kb-postgres-backup-once",
        },
    )
    assert parse_one_shot_broker_request_v1(request.canonical_bytes) == request
    with pytest.raises(LocalLauncherContractError, match="broker 请求身份无效"):
        replace(request, schema_version=True)
    with pytest.raises(LocalLauncherContractError, match="字段不一致"):
        OneShotBrokerRequestV1(
            launcher_invocation_ref=_INVOCATION_REF,
            sequence=1,
            action_code=OneShotBrokerActionV1.PREFLIGHT,
            arguments={
                "dispatch_mode": "launch_once",
                "task_code": "kb-postgres-backup-once",
                "image": "forbidden",
            },
        )

    runtime_seconds = 7_200
    preclaim = 100
    deadline = preclaim + (runtime_seconds + 300) * 1_000_000_000
    def task_input_with_version(schema_version: int) -> OneShotTaskInputV1:
        return OneShotTaskInputV1(
            outbox_ref=_OUTBOX_REF,
            operation_ref=_OPERATION_REF,
            attempt_count=1,
            task_code="kb-postgres-backup-once",
            candidate_lock_digest=_DIGEST,
            version_manifest_digest=_OTHER_DIGEST,
            database_claimed_at=_NOW,
            host_boot_id=_HOST_BOOT_ID,
            preclaim_boottime_ns=preclaim,
            profile_deadline_boottime_ns=deadline,
            task_input={"backup_ref": _OPERATION_REF},
            schema_version=schema_version,
        )

    task_input = task_input_with_version(1)
    assert parse_one_shot_task_input_v1(task_input.canonical_bytes) == task_input
    with pytest.raises(LocalLauncherContractError, match="task_input 身份无效"):
        task_input_with_version(True)
    changed = json.loads(task_input.canonical_bytes)
    changed["task_input"]["backup_ref"] = _OUTBOX_REF
    with pytest.raises(LocalLauncherContractError, match="摘要不一致"):
        parse_one_shot_task_input_v1(json.dumps(changed, separators=(",", ":"), sort_keys=True).encode("utf-8"))


def test_preflight_runtime_anchors_are_mode_specific_and_use_original_deadline() -> None:
    """launch_once 固定 host_boot_id、preclaim_boottime_ns、profile_deadline_boottime_ns。

    reconcile_only 初始票据三项必须全空，不能重置等待窗口。
    """

    runtime_seconds = 900
    preclaim = 42

    def build_result(
        *,
        dispatch_mode: OneShotDispatchModeV1,
        host_boot_id: str | None,
        preclaim_boottime_ns: int | None,
        profile_deadline_boottime_ns: int | None,
    ) -> OneShotPreflightResultV1:
        """以显式类型化入参构造两种执行前检查结果。"""

        return OneShotPreflightResultV1(
            dispatch_ticket="A" * 43,
            task_code="kb-qdrant-control-once",
            authenticated_peer_pid=123,
            next_sequence=2,
            producer_artifact_digest=_DIGEST,
            producer_profile_digest=_OTHER_DIGEST,
            task_result_profile_id="qdrant-control-v1",
            candidate_lock_digest=_DIGEST,
            version_manifest_digest=_OTHER_DIGEST,
            profile_runtime_seconds=runtime_seconds,
            dispatch_mode=dispatch_mode,
            host_boot_id=host_boot_id,
            preclaim_boottime_ns=preclaim_boottime_ns,
            profile_deadline_boottime_ns=profile_deadline_boottime_ns,
        )

    launch = build_result(
        dispatch_mode=OneShotDispatchModeV1.LAUNCH_ONCE,
        host_boot_id=_HOST_BOOT_ID,
        preclaim_boottime_ns=preclaim,
        profile_deadline_boottime_ns=preclaim + (runtime_seconds + 300) * 1_000_000_000,
    )
    assert launch.host_boot_id == _HOST_BOOT_ID
    reconcile = build_result(
        dispatch_mode=OneShotDispatchModeV1.RECONCILE_ONLY,
        host_boot_id=None,
        preclaim_boottime_ns=None,
        profile_deadline_boottime_ns=None,
    )
    assert reconcile.to_json_object()["profile_deadline_boottime_ns"] is None
    with pytest.raises(
        LocalLauncherContractError,
        match="不得生成 host_boot_id、preclaim_boottime_ns 或 profile_deadline_boottime_ns",
    ):
        build_result(
            dispatch_mode=OneShotDispatchModeV1.RECONCILE_ONLY,
            host_boot_id=_HOST_BOOT_ID,
            preclaim_boottime_ns=preclaim,
            profile_deadline_boottime_ns=launch.profile_deadline_boottime_ns,
        )


def test_operator_cannot_enter_any_internal_command_before_binding_or_files() -> None:
    """sudo operator 即使传入合法 internal argv 也在副作用前拒绝。"""

    runtime = _Runtime(_operator_caller())
    launcher = LinuxLocalLauncherV1(
        baseline=_Baseline(),
        runtime=runtime,
        clock=lambda: _NOW,
        invocation_ref_factory=lambda: _INVOCATION_REF,
    )

    with pytest.raises(LocalLauncherFailure, match="caller_not_permitted"):
        launcher.execute(_MAINTENANCE_ARGUMENTS)

    assert runtime.binding_calls == []
    assert runtime.spec is None


def test_observation_does_not_create_or_read_administrative_request() -> None:
    """operation status 仍经 operator 认证，但宿主和容器均不产生请求文件。"""

    arguments = ("operation", "status", "--operation-ref", _OPERATION_REF)
    runtime = _Runtime(_operator_caller())
    broker_events: list[str] = []
    launcher = LinuxLocalLauncherV1(
        baseline=_Baseline(),
        runtime=runtime,
        broker_factory=_BrokerFactory(broker_events),
        clock=lambda: _NOW,
        invocation_ref_factory=lambda: _INVOCATION_REF,
    )

    assert launcher.execute(arguments) == 0
    assert runtime.spec is not None
    assert runtime.spec.workspace.request_file is None
    assert runtime.spec.broker_socket is None
    assert broker_events == []

    plan = build_local_command_plan_v1(arguments)
    context = LauncherContextV1(
        invocation_ref=_INVOCATION_REF,
        caller_uid=20001,
        command_family=plan.command_family,
        invocation_digest=plan.invocation_digest,
        request_digest=None,
        candidate_lock_digest=_DIGEST,
        version_manifest_digest=_OTHER_DIGEST,
        launcher_binding_record_digest=_DIGEST,
        image_build_verification_record_digest=_OTHER_DIGEST,
        image_manifest_digest=_DIGEST,
        database_migration_binding_digest=None,
        created_at=_NOW,
        expires_at=_NOW.replace(second=30),
    )
    reader = _Reader(context=context.canonical_bytes, request=b"must-not-read")
    provider = ContainerLauncherRuntimeProviderV1(
        reader=reader,
        database_migration_release_identity=_MigrationReleaseIdentity(),
        clock=lambda: _NOW,
    )

    trusted = asyncio.run(provider.resolve(parse_kbctl_invocation_v1(arguments)))

    assert trusted.administrative_request is None
    assert trusted.canonical_request_path is None
    assert reader.request_reads == 0


def test_database_migration_uses_migrator_secret_without_task_broker() -> None:
    """独立迁移只挂 migrator Secret；已注入的 broker factory 也必须保持零调用。"""

    runtime = _Runtime(_root_caller())
    binding_resolver = _MigrationBindingResolver()
    broker_events: list[str] = []
    launcher = LinuxLocalLauncherV1(
        baseline=_Baseline(),
        runtime=runtime,
        database_migration_binding=binding_resolver,
        broker_factory=_BrokerFactory(broker_events),
        clock=lambda: _NOW,
        invocation_ref_factory=lambda: _INVOCATION_REF,
    )

    assert launcher.execute(("internal", "database-migrate")) == 0
    assert runtime.spec is not None
    assert runtime.spec.workspace.secret_target == PurePosixPath("/run/secrets/postgres_migrator_credentials")
    assert runtime.spec.broker_socket is None
    assert len(runtime.staged_contexts) == 1
    assert runtime.staged_contexts[0].database_migration_binding_digest is not None
    assert binding_resolver.calls == [(_Baseline().resolve_and_publish(), _OTHER_DIGEST, _OTHER_DIGEST, _DIGEST)]
    assert broker_events == []


def test_database_migration_binding_failure_precedes_workspace_secret_and_container() -> None:
    """候选迁移身份不可用时，宿主不得暂存 workspace 或创建联网容器。"""

    runtime = _Runtime(_root_caller())
    binding_resolver = _MigrationBindingResolver(LocalLauncherFailure("launcher_binding_unavailable"))
    launcher = LinuxLocalLauncherV1(
        baseline=_Baseline(),
        runtime=runtime,
        database_migration_binding=binding_resolver,
        clock=lambda: _NOW,
        invocation_ref_factory=lambda: _INVOCATION_REF,
    )

    with pytest.raises(LocalLauncherFailure, match="launcher_binding_unavailable"):
        launcher.execute(("internal", "database-migrate"))

    assert runtime.binding_calls == [
        "knowledge-local-command-launcher",
        "knowledge-project-service-image-digest",
    ]
    assert len(binding_resolver.calls) == 1
    assert runtime.staged_contexts == []
    assert runtime.spec is None
    assert runtime.removed == []
    assert runtime.cleaned == []


def test_database_migration_rejects_unselected_baseline_before_workspace_or_secret() -> None:
    """未选基线即使来自 resolver，也不能进入 binding、workspace、Secret 或容器路径。"""

    runtime = _Runtime(_root_caller())
    launcher = LinuxLocalLauncherV1(
        baseline=_Baseline(FOREIGN_DOCUMENT_VERSION),
        runtime=runtime,
        clock=lambda: _NOW,
        invocation_ref_factory=lambda: _INVOCATION_REF,
    )

    with pytest.raises(LocalLauncherFailure, match="launcher_binding_unavailable"):
        launcher.execute(("internal", "database-migrate"))

    assert runtime.binding_calls == []
    assert runtime.spec is None
    assert runtime.removed == []
    assert runtime.cleaned == []


def test_maintenance_mapping_accepts_only_exact_run_due_and_rejects_physical_uid_path() -> None:
    """原生维护身份必须与 systemd 事实一致，同数值的 direct-root 身份仍被拒绝。"""

    plan = build_local_command_plan_v1(_MAINTENANCE_ARGUMENTS)
    assert authorize_local_command_v1(plan, _maintenance_caller()) == KNOWLEDGE_MAINTENANCE_UID_V1

    physical_uid = replace(
        _root_caller(),
        caller_uid=KNOWLEDGE_MAINTENANCE_UID_V1,
        caller_gid=KNOWLEDGE_SERVICE_GID_V1,
    )
    with pytest.raises(LocalLauncherFailure, match="caller_not_permitted"):
        authorize_local_command_v1(plan, physical_uid)

    with pytest.raises(KnowledgeContractError):
        build_local_command_plan_v1(("internal", "backup-due"))


def test_oci_executor_is_limited_to_its_registered_task_families() -> None:
    source = LocalCallerSourceV1.OCI_OPERATIONS
    caller = AuthenticatedLocalCallerV1(source, 0, 0, source.value, _DIGEST)
    plan = build_local_command_plan_v1(_MAINTENANCE_ARGUMENTS)
    assert authorize_local_command_v1(plan, caller) == KNOWLEDGE_MAINTENANCE_UID_V1
    build = build_local_command_plan_v1(
        ("internal", "process-knowledge-version-build", "--operation-ref", _OPERATION_REF)
    )
    assert authorize_local_command_v1(build, caller) == 0
    migration = build_local_command_plan_v1(("internal", "database-migrate"))
    with pytest.raises(LocalLauncherFailure, match="caller_not_permitted"):
        authorize_local_command_v1(migration, caller)


@pytest.mark.parametrize("arguments", [
    ("internal", "run-due", "--task-set", "deletion", "--reconcile-result-unknown"),
    ("internal", "process-import-package", "--operation-ref", _OPERATION_REF),
    ("internal", "process-knowledge-version-build", "--operation-ref", _OPERATION_REF),
])
def test_manual_internal_commands_preserve_real_root_identity(arguments: tuple[str, ...]) -> None:
    """手动三个入口只接受真实 root，不能把 systemd 或 operator 身份伪装为调用者。"""
    from knowledge_base.adapters.execution.linux_launcher import _caller_source_for_family_v1

    plan = build_local_command_plan_v1(arguments)
    assert authorize_local_command_v1(plan, _root_caller()) == 0
    assert _caller_source_for_family_v1(plan.command_family, arguments=arguments) is LocalCallerSourceV1.DIRECT_ROOT
    for caller in (_maintenance_caller(), _operator_caller()):
        with pytest.raises(LocalLauncherFailure, match="caller_not_permitted"):
            authorize_local_command_v1(plan, caller)
    with pytest.raises(LocalLauncherFailure, match="caller_not_permitted"):
        authorize_local_command_v1(build_local_command_plan_v1(_MAINTENANCE_ARGUMENTS), _root_caller())


def test_start_failure_still_removes_only_recorded_container_and_workspace() -> None:
    """任务异常不跳过精确 ID 和 invocation workspace 清理。"""

    runtime = _Runtime(_operator_caller())
    runtime.start_error = RuntimeError("worker failed")
    launcher = LinuxLocalLauncherV1(
        baseline=_Baseline(),
        runtime=runtime,
        clock=lambda: _NOW,
        invocation_ref_factory=lambda: _INVOCATION_REF,
    )

    with pytest.raises(LocalLauncherFailure, match="launcher_runtime_failed"):
        launcher.execute(_ACTIVE_ADMINISTRATIVE_ARGUMENTS)

    assert runtime.removed == [_CONTAINER_ID]
    assert len(runtime.cleaned) == 1


def test_cleanup_failure_overrides_success_and_is_not_silently_ignored() -> None:
    """残留无法证明时不能返回 kbctl 成功。"""

    runtime = _Runtime(_operator_caller())
    runtime.cleanup_error = OSError("not empty")
    launcher = LinuxLocalLauncherV1(
        baseline=_Baseline(),
        runtime=runtime,
        clock=lambda: _NOW,
        invocation_ref_factory=lambda: _INVOCATION_REF,
    )

    with pytest.raises(LocalLauncherFailure, match="launcher_cleanup_failed"):
        launcher.execute(_ACTIVE_ADMINISTRATIVE_ARGUMENTS)


def test_container_provider_rebinds_context_request_baseline_and_invocation() -> None:
    """容器只接受同一请求、版本和语义调用形成的短时 context。"""

    arguments = _ACTIVE_ADMINISTRATIVE_ARGUMENTS
    plan = build_local_command_plan_v1(arguments)
    context = LauncherContextV1(
        invocation_ref=_INVOCATION_REF,
        caller_uid=20001,
        command_family=plan.command_family,
        invocation_digest=plan.invocation_digest,
        request_digest=plan.request_digest,
        candidate_lock_digest=_DIGEST,
        version_manifest_digest=_OTHER_DIGEST,
        launcher_binding_record_digest=_DIGEST,
        image_build_verification_record_digest=_OTHER_DIGEST,
        image_manifest_digest=_DIGEST,
        database_migration_binding_digest=None,
        created_at=_NOW,
        expires_at=_NOW.replace(second=30),
    )
    with pytest.raises(LocalLauncherContractError, match="launcher context 身份无效"):
        replace(context, schema_version=True)
    assert plan.administrative_request_bytes is not None
    reader = _Reader(context=context.canonical_bytes, request=plan.administrative_request_bytes)
    provider = ContainerLauncherRuntimeProviderV1(
        reader=reader,
        database_migration_release_identity=_MigrationReleaseIdentity(),
        clock=lambda: _NOW,
    )

    trusted = asyncio.run(provider.resolve(build_local_command_plan_invocation(arguments)))

    assert trusted.caller_uid == 20001
    assert trusted.administrative_request is not None
    assert trusted.version_baseline.runtime_bytes == reader.baseline.runtime_bytes
    assert reader.request_reads == 1


def test_container_provider_rejects_unselected_baseline_before_request_read() -> None:
    """容器内未选基线在读取行政请求或构造应用前稳定失败。"""

    arguments = _ACTIVE_ADMINISTRATIVE_ARGUMENTS
    plan = build_local_command_plan_v1(arguments)
    context = LauncherContextV1(
        invocation_ref=_INVOCATION_REF,
        caller_uid=20001,
        command_family=plan.command_family,
        invocation_digest=plan.invocation_digest,
        request_digest=plan.request_digest,
        candidate_lock_digest=_DIGEST,
        version_manifest_digest=_OTHER_DIGEST,
        launcher_binding_record_digest=_DIGEST,
        image_build_verification_record_digest=_OTHER_DIGEST,
        image_manifest_digest=_DIGEST,
        database_migration_binding_digest=None,
        created_at=_NOW,
        expires_at=_NOW.replace(second=30),
    )
    assert plan.administrative_request_bytes is not None
    reader = _Reader(
        context=context.canonical_bytes,
        request=plan.administrative_request_bytes,
        baseline=make_knowledge_contract_baseline(
            _DIGEST,
            _OTHER_DIGEST,
            document_version=FOREIGN_DOCUMENT_VERSION,
        ),
    )
    provider = ContainerLauncherRuntimeProviderV1(
        reader=reader,
        database_migration_release_identity=_MigrationReleaseIdentity(),
        clock=lambda: _NOW,
    )

    with pytest.raises(KbctlExecutionError, match="launcher_binding_unavailable"):
        asyncio.run(provider.resolve(build_local_command_plan_invocation(arguments)))
    assert reader.request_reads == 0


@pytest.mark.parametrize("mismatch", ("field", "baseline", "invocation"))
def test_container_provider_rejects_context_field_and_rebinding_mismatch(
    mismatch: str,
) -> None:
    """额外字段、版本换绑或实际 argv 换绑均不能进入 kbctl 应用。"""

    arguments = _ACTIVE_ADMINISTRATIVE_ARGUMENTS
    plan = build_local_command_plan_v1(arguments)
    context = LauncherContextV1(
        invocation_ref=_INVOCATION_REF,
        caller_uid=20001,
        command_family=plan.command_family,
        invocation_digest=plan.invocation_digest,
        request_digest=plan.request_digest,
        candidate_lock_digest=_DIGEST,
        version_manifest_digest=_OTHER_DIGEST,
        launcher_binding_record_digest=_DIGEST,
        image_build_verification_record_digest=_OTHER_DIGEST,
        image_manifest_digest=_DIGEST,
        database_migration_binding_digest=None,
        created_at=_NOW,
        expires_at=_NOW.replace(second=30),
    )
    context_bytes = context.canonical_bytes
    baseline = _VERSION_BASELINE
    invocation_arguments = arguments
    if mismatch == "field":
        document = json.loads(context_bytes)
        document["unexpected"] = True
        context_bytes = json.dumps(document, separators=(",", ":"), sort_keys=True).encode()
    elif mismatch == "baseline":
        baseline = make_knowledge_contract_baseline(_OTHER_DIGEST, _OTHER_DIGEST)
    else:
        invocation_arguments = (
            "space.close.v1",
            "--operation-ref",
            _INVOCATION_REF,
            "--space-ref",
            _OUTBOX_REF,
            "--expected-access-revision",
            "1",
        )
    assert plan.administrative_request_bytes is not None
    reader = _Reader(
        context=context_bytes,
        request=plan.administrative_request_bytes,
        baseline=baseline,
    )
    provider = ContainerLauncherRuntimeProviderV1(
        reader=reader,
        database_migration_release_identity=_MigrationReleaseIdentity(),
        clock=lambda: _NOW,
    )

    with pytest.raises(KbctlExecutionError, match="launcher_binding_unavailable"):
        asyncio.run(provider.resolve(build_local_command_plan_invocation(invocation_arguments)))


def build_local_command_plan_invocation(arguments: tuple[str, ...]) -> KbctlInvocationV1:
    """通过公开解析器取得 provider 实际收到的 invocation。"""

    return parse_kbctl_invocation_v1(arguments)
