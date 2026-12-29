"""组合根与运行治理关键失败分支回归测试。

本模块覆盖组合与运行边界的关键安全分支：组合依赖缺失或重复绑定必须失败关闭，
模型配置漂移不得绕过注册表，运行容器启动失败必须完成脱敏回滚。测试不通过排除项
或私有覆盖率标记改变统计口径。
"""

from __future__ import annotations

import asyncio
import gc
from collections.abc import Callable, Coroutine
from dataclasses import replace
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

import app.composition.runtime as composition_runtime
import app.infrastructure.model_registration as model_registration
import app.runtime_lifecycle as lifecycle_module
import model_gateway.providers.runtime_wrapper as provider_runtime_module
from agent_contracts.runtime.materials import MaterialDomain
from agent_contracts.runtime.native_model import ModelRequest, ModelTurn
from app.application.capabilities import CapabilityCatalogService
from app.application.conversation.memory_store import InMemoryConversationStore
from app.application.conversation.service import ConversationService
from app.application.request_governance import LocalRequestGovernor
from app.application.runtime_resources import AsyncClosePort
from app.composition.paths import freeze_runtime_local_paths
from app.composition.plan import ApplicationRuntimePlan
from app.composition.runtime import (
    LazyCapabilityCatalogService,
    LazyConversationService,
    LazyReadinessService,
    LazyRequestGovernor,
    RuntimeApplicationContainer,
    RuntimeDependencyUnavailableError,
)
from app.composition.services import (
    build_application_conversation_store,
    build_application_readiness_service,
    build_application_request_governor,
    build_application_storage_bundle,
    build_conversation_services,
    build_in_memory_request_governor,
)
from app.composition.settings_plan import project_application_runtime_plan
from app.composition.tool_catalog import build_authorization_catalog
from app.composition.upstream import _ProbeSpec
from app.infrastructure.async_io import InlineBlockingIoRunner
from app.infrastructure.conversation_store.store import PostgresConversationStore
from app.infrastructure.model_registration import (
    credential_file_setting_binding,
    model_provider_setting_bindings,
    registered_model_bindings,
)
from app.infrastructure.postgres import PostgresDatabase
from app.runtime_lifecycle import HardLifecycleDeadlineExceeded, LifecycleTaskSupervisor
from app.schemas.capabilities import CapabilityCatalogData
from app.schemas.context import TrustedContext
from app.schemas.health import ReadinessData, ReadinessStatus
from app.schemas.material_readiness import (
    MaterialReadinessItem,
    MaterialReadinessRegistry,
)
from app.settings.config import (
    ConfigProjectionNamespace,
    ConfigProjectionSourceKind,
    Settings,
    config_projection_binding,
)
from model_gateway.providers.registry import ModelProviderRegistry
from model_gateway.runtime import ConfiguredChatModelGateway
from tests.identity_access_test_support import build_test_trusted_context
from tests.negative_boundary_test_support import construct_untrusted as _construct_untrusted
from tests.settings_test_support import build_test_settings
from tests.unit.composition.postgres_support import bind_test_postgres
from tests.unit.model_gateway.model_gateway_test_support import (
    _FakeProvider,
    _material_gate,
    _provider_plan,
    _provider_registration,
)
from tests.unit.model_gateway.model_gateway_test_support import (
    _settings as _model_settings,
)

pytestmark = pytest.mark.usefixtures("prevalidated_windows_private_acl")


def _material_registry(*, allowed: bool = False) -> MaterialReadinessRegistry:
    """构造同时登记模型与 Recognition 材料域的不可变测试快照。

    参数:
        allowed（bool）表示两个真实集成材料域是否均已准入。

    返回:
        MaterialReadinessRegistry: 每个必需域均有明确状态与证据边界的测试登记。
    """

    return MaterialReadinessRegistry(
        items=tuple(
            MaterialReadinessItem(
                domain=domain,
                real_integration_allowed=allowed,
                block_reason_code=None if allowed else f"{domain.value.upper()}_EVIDENCE_MISSING",
            )
            for domain in (MaterialDomain.MODEL_SERVICE,)
        ),
    )


def _capability_context() -> TrustedContext:
    """构造拥有完整 Catalog 工具与 Scope 的能力查询上下文。

    返回:
        TrustedContext: 供延迟能力端口验证请求级裁剪的严格可信上下文。
    """

    catalog = build_authorization_catalog().snapshot()
    return build_test_trusted_context(
        scope_refs=catalog.required_scope_refs,
        visible_tool_refs=catalog.supported_tool_refs,
    )


def _settings() -> Settings:
    """构造没有真实上游与文件凭证的最小统一配置。

    返回:
        Settings: 已通过统一配置模型校验的测试快照。
    """

    return build_test_settings()


def _application_plan(
    settings: Settings | None = None,
    *,
    runtime_root: Path | None = None,
) -> ApplicationRuntimePlan:
    """经正式唯一路径把测试 Settings 投影为中立运行计划。"""

    root = (runtime_root or Path.cwd()).resolve()
    frozen = freeze_runtime_local_paths(settings or _settings(), application_root=root)
    return project_application_runtime_plan(frozen, runtime_root=root)


class _NoopModelGateway:
    """只验证显式注入与生命周期登记、不执行生成的模型网关。"""

    def validate_request(self, request: ModelRequest) -> None:
        """此组合测试没有模型请求；任何实际下一步调用仍由下面的断言阻止。"""

    async def generate_turn(self, request: ModelRequest) -> ModelTurn:
        """组合与资源登记用例不得实际生成模型轮次。"""
        raise AssertionError("组合测试不得执行模型任务步骤")

    async def aclose(self) -> None:
        """完成无资源关闭，使组合根能够登记该显式端口。"""


class _CloseOnlyResource:
    """供关闭超时映射测试登记的最小异步资源。"""

    async def aclose(self) -> None:
        """正常返回；测试 supervisor 会在调用前注入稳定超时。"""


class _ReadyDelegate:
    """Lazy readiness 正常绑定分支使用的固定就绪委托。"""

    @staticmethod
    async def check_readiness() -> ReadinessData:
        """返回没有外部检查的 ready 结果。

        返回:
            ReadinessData: 状态为 ready 且检查集合为空的确定性结果。
        """

        return ReadinessData(status=ReadinessStatus.READY, checks=())


def _runtime_container(
    tmp_path: Path,
    *,
    databases: dict[str, PostgresDatabase] | None = None,
) -> RuntimeApplicationContainer:
    """构造路径已冻结、尚未启动的正式 PostgreSQL 运行容器。

    参数:
        tmp_path（Path）表示运行根与前端日志安全边界的隔离目录。

    返回:
        RuntimeApplicationContainer: 所有请求代理均未绑定的正式 lifespan 容器。
    """

    key_file = tmp_path / "backup.key"
    key_file.write_bytes(b"k" * 32)
    key_file.chmod(0o600)
    settings = _settings().model_copy(
        update={
            "conversation_postgres_secret_file": str(tmp_path / "state" / "core-profile.json"),
            "storage_backup_key_file": str(key_file),
        }
    )
    if databases is not None:
        settings = bind_test_postgres(settings, tmp_path, databases)
    registry = _material_registry()
    plan = project_application_runtime_plan(settings, runtime_root=tmp_path)
    return RuntimeApplicationContainer(
        plan=plan,
        material_registry=registry,
        startup_timeout_seconds=5.0,
        resource_close_timeout_seconds=1.0,
    )


def test_conversation_composition_rejects_missing_material_and_postgres_runner() -> None:
    """会话组合根显式接收材料快照；PostgreSQL 组合沿用外层持有的文件 I/O runner。"""

    plan = _application_plan()
    with pytest.raises(ValueError, match="显式注入材料"):
        _construct_untrusted(
            build_conversation_services,
            plan=plan,
            material_registry=None,
            runtime_resources=[],
        )

    with pytest.raises(ValueError, match="PostgreSQL 会话服务"):
        _construct_untrusted(
            build_conversation_services,
            plan=plan,
            material_registry=_material_registry(),
            store=object(),
            runtime_resources=[],
        )


def test_conversation_composition_requires_lifespan_plan_for_credential_and_registers_explicit_gateway() -> None:
    """凭证文件必须由 lifespan 编译计划；显式网关必须进入同一资源所有权集合。"""

    credential_settings = _settings().model_copy(update={"model_gateway_credential_file": "synthetic-provider.secret"})
    credential_plan = _application_plan(credential_settings)
    rejected_resources: list[AsyncClosePort] = []
    with pytest.raises(ValueError, match="必须由 lifespan 注入"):
        build_conversation_services(
            plan=credential_plan,
            material_registry=_material_registry(),
            store=InMemoryConversationStore(),
            runtime_resources=rejected_resources,
        )
    assert rejected_resources == []

    explicit_gateway = _NoopModelGateway()
    accepted_resources: list[AsyncClosePort] = []
    service = build_conversation_services(
        plan=_application_plan(),
        material_registry=_material_registry(),
        store=InMemoryConversationStore(),
        model_gateway=explicit_gateway,
        runtime_resources=accepted_resources,
    )
    assert isinstance(service.conversation, ConversationService)
    assert service.tasks is None and service.collaboration is None
    assert explicit_gateway in accepted_resources


def test_runtime_storage_is_always_postgres_and_memory_governance_requires_explicit_factory(tmp_path: Path) -> None:
    """正式存储固定装配当前会话 PostgreSQL；测试内存治理只能经命名明确的工厂创建。

    参数:
        tmp_path（Path）表示正式 PostgreSQL 文件和测试无文件副作用断言的隔离根。
    """

    database = tmp_path / "governance.json.enc"
    runtime_settings = _settings().model_copy(
        update={
            "conversation_postgres_secret_file": str(database),
            "storage_backup_key_file": str(tmp_path / "backup.key"),
        }
    )
    plan = _application_plan(runtime_settings, runtime_root=tmp_path)
    store = build_application_conversation_store(
        plan.storage, application_root=plan.runtime_root, blocking_io_runner=InlineBlockingIoRunner(),
    )
    bundle = build_application_storage_bundle(
        plan.storage,
        InlineBlockingIoRunner(),
        application_root=tmp_path,
    )

    assert isinstance(store, PostgresConversationStore)
    assert bundle.store is not store
    assert isinstance(bundle.store, PostgresConversationStore)
    assert len(bundle.readiness_components) == 1
    assert len(bundle.runtime_resources) == 3
    assert not database.exists()
    assert bundle.store.database.pool_statistics() == {}

    governor = build_application_request_governor(plan, database=bundle.store.database)
    assert isinstance(governor, LocalRequestGovernor)

    memory_governor = build_in_memory_request_governor(plan.request_governance)
    assert isinstance(memory_governor, LocalRequestGovernor)


@pytest.mark.anyio
async def test_runtime_readiness_builder_owns_one_observability_projection() -> None:
    """组合根必须唯一装配非阻断观测健康检查，并保留组件 tuple 边界。"""

    plan = _application_plan()
    service = build_application_readiness_service(plan, _material_registry())
    data = await service.check_readiness()
    observability_checks = tuple(check for check in data.checks if check.check_ref == "observability")

    assert len(observability_checks) == 1
    assert observability_checks[0].required is False
    assert observability_checks[0].reason_code in {
        "OBSERVABILITY_HEALTHY",
        "OBSERVABILITY_DEGRADED",
    }
    with pytest.raises(ValueError, match="不可变 tuple"):
        _construct_untrusted(
            build_application_readiness_service,
            plan,
            _material_registry(),
            components=[],
        )


def test_model_projection_rejects_invalid_namespace_and_credential_source_drift(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """模型字段闭包必须拒绝未知命名空间和把凭证读取授权漂移到非凭证字段。

    参数:
        monkeypatch（pytest.MonkeyPatch）表示仅在本用例交换两个投影字段的来源类别。
    """

    with pytest.raises(RuntimeError, match="命名空间非法"):
        model_provider_setting_bindings("unknown_namespace")

    real_binding = config_projection_binding
    changed_fields: set[str] = set()

    def drifted_binding(field_name: str) -> object:
        """交换日常模型 provider_options 与 credential 的来源类别，模拟元数据错误。

        参数:
            field_name（str）表示当前由 Settings 真源枚举的字段名。

        返回:
            object: 未相关字段保持原绑定，两个目标字段只交换来源类别。
        """

        binding = real_binding(field_name)
        if binding is None or binding.namespace is not ConfigProjectionNamespace.MODEL_DAILY:
            return binding
        if binding.field_ref == "credential":
            changed_fields.add(binding.field_ref)
            return replace(binding, source_kind=ConfigProjectionSourceKind.DIRECT)
        if binding.field_ref == "provider_options":
            changed_fields.add(binding.field_ref)
            return replace(binding, source_kind=ConfigProjectionSourceKind.CREDENTIAL_FILE)
        return binding

    monkeypatch.setattr(model_registration, "config_projection_binding", drifted_binding)
    with pytest.raises(RuntimeError, match="^模型凭证文件投影必须唯一绑定 credential$"):
        model_provider_setting_bindings(ConfigProjectionNamespace.MODEL_DAILY)
    assert changed_fields == {"credential", "provider_options"}


def test_upstream_projection_rejects_invalid_credential_namespace_probe_and_path_type() -> None:
    """凭证读取授权、readiness 目标和文件路径的防御性类型检查必须失败关闭。"""

    with pytest.raises(RuntimeError, match="命名空间非法"):
        credential_file_setting_binding("unknown_namespace")
    with pytest.raises(ValueError, match="网络目标类型非法"):
        _construct_untrusted(_ProbeSpec, "probe_unit", object())

    invalid_path_settings = _settings().model_copy(update={"model_gateway_credential_file": 123})
    with pytest.raises(ValueError, match="路径类型非法"):
        registered_model_bindings(invalid_path_settings)


def test_credential_binding_fails_when_projection_loses_file_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """凭证字段失去 ``CREDENTIAL_FILE`` 授权时不得按名称后缀继续读取文件。

    参数:
        monkeypatch（pytest.MonkeyPatch）表示把日常模型唯一凭证绑定降为普通直接值。
    """

    real_binding = config_projection_binding

    def binding_without_file_source(field_name: str) -> object:
        """移除日常模型 credential 的私密文件来源类别。

        参数:
            field_name（str）表示由 Settings 真源枚举的当前字段名。

        返回:
            object: credential 字段变为直接值，其余字段保持原绑定。
        """

        binding = real_binding(field_name)
        if (
            binding is not None
            and binding.namespace is ConfigProjectionNamespace.MODEL_DAILY
            and binding.field_ref == "credential"
        ):
            return replace(binding, source_kind=ConfigProjectionSourceKind.DIRECT)
        return binding

    monkeypatch.setattr(model_registration, "config_projection_binding", binding_without_file_source)
    with pytest.raises(RuntimeError, match="唯一以 CREDENTIAL_FILE"):
        credential_file_setting_binding(ConfigProjectionNamespace.MODEL_DAILY)


@pytest.mark.anyio
async def test_lazy_runtime_ports_reject_duplicate_binding_and_unavailable_call() -> None:
    """五个稳定请求代理不得被替换，未绑定能力与前端端口必须失败关闭。"""

    conversation = LazyConversationService()
    conversation_delegate = object()
    _construct_untrusted(conversation.bind, conversation_delegate)
    with pytest.raises(RuntimeError, match="不得重复绑定"):
        _construct_untrusted(conversation.bind, conversation_delegate)

    governor = LazyRequestGovernor()
    governor_delegate = build_in_memory_request_governor(_application_plan().request_governance)
    governor.bind(governor_delegate)
    with pytest.raises(RuntimeError, match="不得重复绑定"):
        governor.bind(governor_delegate)

    readiness = LazyReadinessService()
    readiness_delegate = _ReadyDelegate()
    readiness.bind(readiness_delegate)
    with pytest.raises(RuntimeError, match="不得重复绑定"):
        readiness.bind(readiness_delegate)

    capability = LazyCapabilityCatalogService()
    with pytest.raises(RuntimeDependencyUnavailableError):
        capability.get_catalog(_capability_context())
    capability_delegate = CapabilityCatalogService()
    capability.bind(capability_delegate)
    assert capability.get_catalog(_capability_context()).catalog_ref == "capability_catalog_current"
    with pytest.raises(RuntimeError, match="不得重复绑定"):
        capability.bind(capability_delegate)


def test_capability_proxy_accepts_directory_reader_without_message_routing() -> None:
    """目录端口只负责读取；缺少旧消息匹配器不能阻断合法绑定，生命周期仍失败关闭。"""
    service = CapabilityCatalogService()

    class Reader:
        """提供产品消费者实际需要的唯一目录方法，记录原可信上下文。"""

        def __init__(self) -> None:
            self.contexts: list[TrustedContext] = []

        def get_catalog(self, trusted_context: TrustedContext) -> CapabilityCatalogData:
            self.contexts.append(trusted_context)
            return service.get_catalog(trusted_context)

    proxy = LazyCapabilityCatalogService()
    with pytest.raises(ValueError, match="完整 CapabilityCatalogPort"):
        _construct_untrusted(proxy.bind, object())
    reader = Reader()
    proxy.bind(reader)
    context = _capability_context()
    assert proxy.get_catalog(context).catalog_ref == "capability_catalog_current"
    assert reader.contexts == [context]
    proxy.unbind()
    with pytest.raises(RuntimeDependencyUnavailableError):
        proxy.get_catalog(context)


def test_runtime_container_rejects_non_positive_or_non_finite_lifecycle_budgets(tmp_path: Path) -> None:
    """正式容器构造时必须拒绝布尔、非有限和非正生命周期秒数。

    参数:
        tmp_path（Path）表示显式运行根。
    """

    registry = _material_registry()
    settings = _settings().model_copy(
        update={
            "conversation_postgres_secret_file": str(tmp_path / "state" / "core-profile.json"),
            "storage_backup_key_file": str(tmp_path / "backup.key"),
        }
    )
    plan = project_application_runtime_plan(settings, runtime_root=tmp_path)
    for startup_timeout, close_timeout in ((True, 1.0), (1.0, float("inf")), (0.0, 1.0)):
        with pytest.raises(ValueError, match="有限正秒数"):
            RuntimeApplicationContainer(
                plan=plan,
                material_registry=registry,
                startup_timeout_seconds=startup_timeout,
                resource_close_timeout_seconds=close_timeout,
            )


@pytest.mark.anyio
async def test_runtime_container_startup_helper_closes_unstarted_coroutine_after_budget_expires(
    tmp_path: Path,
) -> None:
    """总预算已耗尽时必须关闭尚未 await 的协程并返回稳定超时。

    参数:
        tmp_path（Path）表示显式运行根。
    """

    runtime = _runtime_container(tmp_path)

    async def operation() -> int:
        """返回不会实际执行的合成值。

        返回:
            int: 若被错误执行则返回 1。
        """

        return 1

    expired_deadline = asyncio.get_running_loop().time() - 1.0
    with pytest.raises(HardLifecycleDeadlineExceeded, match="RUNTIME_STARTUP_TIMEOUT"):
        await runtime._await_startup_operation(operation(), startup_deadline=expired_deadline)


@pytest.mark.anyio
async def test_runtime_container_enforces_resource_loop_deadline(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """装配步骤结束后总预算耗尽时不得启动后续异步资源。

    参数:
        monkeypatch（pytest.MonkeyPatch）表示让装配步骤完成后在资源循环观察到过期总预算。
        tmp_path（Path）表示显式运行根。
    """

    async def await_without_budget(
        self: RuntimeApplicationContainer,
        operation: Coroutine[Any, Any, Any],
        *,
        startup_deadline: float,
    ) -> Any:
        """只执行装配步骤，把预算裁决留给资源启动循环。

        参数:
            self（RuntimeApplicationContainer）表示当前测试容器。
            operation（Coroutine[Any, Any, Any]）表示待执行的装配协程。
            startup_deadline（float）表示故意不在本替身中裁决的截止时点。

        返回:
            Any: 原装配协程的返回对象。
        """

        _ = (self, startup_deadline)
        return await operation

    monkeypatch.setattr(RuntimeApplicationContainer, "_await_startup_operation", await_without_budget)
    runtime = _runtime_container(tmp_path)
    runtime._startup_timeout_seconds = -1.0

    with pytest.raises(HardLifecycleDeadlineExceeded, match="RUNTIME_STARTUP_TIMEOUT"):
        await runtime.astart()
    assert runtime.lifecycle_state == "failed"


@pytest.mark.anyio
@pytest.mark.parametrize(("start_error_type", "rollback_stage"), [
    pytest.param(RuntimeError, "close", id="ordinary-close"),
    pytest.param(RuntimeError, "schedule", id="ordinary-schedule"),
    pytest.param(asyncio.CancelledError, "schedule", id="cancelled-schedule"),
])
async def test_runtime_container_aggregates_startup_and_sanitized_rollback_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    start_error_type: type[BaseException],
    rollback_stage: str,
) -> None:
    """关闭执行或调度失败均保留原启动错误；未调度资源由后续关闭释放一次。"""
    start_error = start_error_type("STARTUP_FAILURE")
    scheduling_error = RuntimeError("sensitive-close-scheduling-detail")
    close_count = 0

    class FailingRunner:
        """首个工作单元失败，不创建线程；关闭可报告合成敏感文本。"""

        def __init__(
            self,
            *,
            max_workers: int,
            max_pending_operations: int,
            thread_name_prefix: str,
        ) -> None:
            """接受正式构造参数，资源行为由本例控制。"""
            _ = (max_workers, max_pending_operations, thread_name_prefix)

        async def __aenter__(self) -> FailingRunner:
            """由组合关闭栈持有同一个替身。"""
            return self

        async def __aexit__(self, *_errors: object) -> None:
            """关闭栈退出时调用原关闭断言边界。"""
            await self.aclose()

        @staticmethod
        async def run(operation: Callable[[], object]) -> object:
            """在执行传入工作前交付原启动错误。"""
            _ = operation
            raise start_error

        async def aclose(self) -> None:
            """记录关闭次数，仅在关闭执行故障场景抛错。"""
            nonlocal close_count
            close_count += 1
            if rollback_stage == "close":
                raise RuntimeError("sensitive-runner-close-detail")

    def reject_close_task(operation: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        """关闭工厂尚未接管的协程，资源仍须由原容器保存。"""
        operation.close()
        raise scheduling_error

    monkeypatch.setattr(composition_runtime, "BoundedBlockingIoRunner", FailingRunner)
    runtime = _runtime_container(tmp_path)
    with monkeypatch.context() as scoped_patch:
        if rollback_stage == "schedule":
            scoped_patch.setattr(composition_runtime, "create_boundary_task", reject_close_task)
        with pytest.raises(BaseExceptionGroup) as captured:
            await runtime.astart()

    rendered = repr(captured.value)
    assert "RUNTIME_RESOURCE_CLOSE_FAILED" in rendered
    assert "sensitive-runner-close-detail" not in rendered
    assert "sensitive-close-scheduling-detail" not in rendered
    assert len(captured.value.exceptions) == 2 and captured.value.exceptions[0] is start_error
    close_failure = captured.value.exceptions[1]
    assert isinstance(close_failure.__cause__, RuntimeError)
    failed_state = runtime.lifecycle_state
    assert failed_state == "failed"
    if rollback_stage == "close":
        assert str(close_failure.__cause__) == "sensitive-runner-close-detail" and close_count == 1
    else:
        assert close_failure.__cause__ is scheduling_error and close_count == 0
        pending_cleanup = runtime.has_deferred_cleanup
        assert pending_cleanup
        for _ in range(2):
            with pytest.raises(BaseExceptionGroup) as closing:
                await runtime.aclose()
            snapshot_failure = closing.value.exceptions[0]
            if start_error_type is asyncio.CancelledError:
                assert isinstance(snapshot_failure, asyncio.CancelledError)
            else:
                assert snapshot_failure.__cause__ is start_error
            assert close_count == 1 and runtime.lifecycle_state == "closed" and not runtime.has_deferred_cleanup


@pytest.mark.anyio
async def test_runtime_container_reports_late_cleanup_and_close_timeout(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """关闭超时和已关闭状态下的迟到补偿失败必须使用稳定聚合语义。

    参数:
        monkeypatch（pytest.MonkeyPatch）表示注入 supervisor 的确定性关闭超时与迟到失败。
        tmp_path（Path）表示显式运行根。
    """

    runtime = _runtime_container(tmp_path)
    runtime._resources.append(_CloseOnlyResource())

    async def fail_close(
        self: LifecycleTaskSupervisor,
        resource: AsyncClosePort,
        *,
        timeout_seconds: float,
        timeout_reason: str,
    ) -> None:
        """把单资源关闭固定转换为 hard deadline。

        参数:
            self（LifecycleTaskSupervisor）表示当前容器的生命周期 supervisor。
            resource（AsyncClosePort）表示本用例不调用的关闭资源。
            timeout_seconds（float）表示已验证的单资源关闭预算。
            timeout_reason（str）表示应保留到公开聚合中的稳定原因码。

        异常:
            HardLifecycleDeadlineExceeded: 固定携带传入原因码。
        """

        _ = (self, resource, timeout_seconds)
        raise HardLifecycleDeadlineExceeded(timeout_reason)

    monkeypatch.setattr(LifecycleTaskSupervisor, "close", fail_close)
    failures = await runtime._close_resources()
    assert [str(failure) for failure in failures] == ["RUNTIME_RESOURCE_CLOSE_TIMEOUT"]

    async def late_failures(self: RuntimeApplicationContainer) -> list[BaseException]:
        """返回一个稳定延迟资源清理失败。

        参数:
            self（RuntimeApplicationContainer）表示已经处于 closed 的容器。

        返回:
            list[BaseException]: 包含一个固定 RuntimeError 的列表。
        """

        _ = self
        return [RuntimeError("RUNTIME_DEFERRED_CLEANUP_FAILED")]

    monkeypatch.setattr(RuntimeApplicationContainer, "_observe_deferred_cleanup", late_failures)
    runtime._state = "closed"
    with pytest.raises(BaseExceptionGroup, match="延迟资源清理失败"):
        await runtime.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize(("owner", "creation_boundary"), (
    ("model", provider_runtime_module),
    ("application", lifecycle_module), ("application", composition_runtime),
))
async def test_close_task_rejection_retains_owner_until_explicit_retry(
    owner: str, creation_boundary: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    recwarn: pytest.WarningsRecorder,
) -> None:
    """关闭尚未调度时保留资源；两条生产包装链由最外层观察推进，底层资源的关闭方法只调用一次。"""
    runtime: Any
    resource: Any = _LifecycleResource()
    if owner == "model":
        resource = _FakeProvider(None)
        settings = replace(_model_settings(), timeout_seconds=0.05, temperature=0.0)
        registry = ModelProviderRegistry((_provider_registration(settings.provider_ref, lambda _profile: resource),))
        runtime = ConfiguredChatModelGateway(
            _provider_plan(settings, registry=registry),
            lambda prefix: prefix + "-close-test", _material_gate(allowed=True),
        )
    else:
        runtime = _runtime_container(tmp_path)
        runtime._resources.append(resource)
        runtime._state = "ready"
    if owner != "application":
        await runtime.astart()
    if owner == "model":
        container = _runtime_container(tmp_path)
        container._resources.append(runtime)
        container._state = "ready"
        runtime = container
    supervisor = LifecycleTaskSupervisor()
    first_close = True

    async def close() -> None:
        nonlocal first_close
        if owner != "model":
            await runtime.aclose()
        elif first_close:
            first_close = False
            await supervisor.close(runtime, timeout_seconds=1, timeout_reason="HTTP_CLOSE_TIMEOUT")
        else:
            failures = await supervisor.observe_deferred_cleanup(
                timeout_seconds=1, timeout_reason="HTTP_CLEANUP_TIMEOUT", failure_reason="HTTP_CLEANUP_FAILED",
            )
            if failures:
                raise BaseExceptionGroup("HTTP cleanup failed", failures)

    rejected = 0

    def reject_selected(operation: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        """在所属资源的创建边界拒绝接收并关闭协程，外层观察仍使用真实工厂。"""
        nonlocal rejected
        rejected += 1
        operation.close()
        raise RuntimeError("synthetic-normal-close-scheduling-rejection")

    with monkeypatch.context() as scoped_patch:
        scoped_patch.setattr(creation_boundary, "create_boundary_task", reject_selected)
        for _ in range(2):
            with pytest.raises((RuntimeError, BaseExceptionGroup)):
                await close()
            assert resource.close_count == 0
    assert rejected >= 2
    for attempt in range(2):
        cached_failure = owner == "application" and creation_boundary is lifecycle_module
        if cached_failure or owner == "model" and attempt == 0:
            with pytest.raises(BaseExceptionGroup):
                await close()
        else:
            await close()
        assert resource.close_count == 1
    assert not runtime.has_deferred_cleanup and not supervisor.has_deferred_cleanup
    gc.collect()
    assert not [warning for warning in recwarn if issubclass(warning.category, RuntimeWarning)]


@pytest.mark.anyio
@pytest.mark.parametrize("initial_observation", (True, False), ids=("initial_shutdown", "deferred_cleanup"))
async def test_cancelled_close_observer_retains_unreported_shared_result(
    initial_observation: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """取消观察者不丢共享任务迟到产生的失败；结果送达后已完成清理不再列为待办。"""
    entered, release = asyncio.Event(), asyncio.Event()
    source_failure = RuntimeError("synthetic-unreported-close-failure")
    resource = _LifecycleResource()

    async def delayed_close() -> None:
        resource.close_count += 1
        entered.set()
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                continue
        raise source_failure

    monkeypatch.setattr(resource, "aclose", delayed_close)
    runtime = _runtime_container(tmp_path)
    runtime._resources.append(resource)
    runtime._state = "ready"
    runtime._resource_close_timeout_seconds = 1 if initial_observation else 0.01
    supervisor = LifecycleTaskSupervisor()
    observer: asyncio.Task[None] | asyncio.Task[list[BaseException]]
    if initial_observation:
        observer = asyncio.create_task(supervisor.close(runtime, timeout_seconds=1, timeout_reason="CLOSE_TIMEOUT"))
        await entered.wait()
        result_task = runtime._shutdown_task
    else:
        with pytest.raises(BaseExceptionGroup):
            await supervisor.close(runtime, timeout_seconds=1, timeout_reason="CLOSE_TIMEOUT")
        runtime._resource_close_timeout_seconds = 1
        observer = asyncio.create_task(supervisor.observe_deferred_cleanup(
            timeout_seconds=1, timeout_reason="CLEANUP_TIMEOUT", failure_reason="CLEANUP_FAILED",
        ))
        while runtime._deferred_cleanup_task is None:
            await asyncio.sleep(0)
        result_task = runtime._deferred_cleanup_task
    assert result_task is not None
    observer.cancel()
    await asyncio.gather(observer, return_exceptions=True)
    release.set()
    await asyncio.wait((result_task,), timeout=1)
    assert result_task.done()

    failures = await supervisor.observe_deferred_cleanup(
        timeout_seconds=1, timeout_reason="CLEANUP_TIMEOUT", failure_reason="CLEANUP_FAILED",
    )

    def contains_source(error: BaseException) -> bool:
        return (
            error is source_failure
            or isinstance(error, BaseExceptionGroup) and any(contains_source(child) for child in error.exceptions)
            or error.__cause__ is not None and contains_source(error.__cause__)
        )

    assert any(contains_source(error) for error in failures)
    assert resource.close_count == 1
    assert not supervisor.has_deferred_cleanup


@pytest.mark.anyio
@pytest.mark.parametrize("cancel_count", (0, 2), ids=("uninterrupted", "repeated_cancellation"))
@pytest.mark.parametrize("failure_type", (RuntimeError, asyncio.CancelledError, KeyboardInterrupt, SystemExit))
async def test_multi_resource_observation_retains_collected_failure_until_delivery(
    cancel_count: int, failure_type: type[BaseException], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """子容器已交出的失败在等待其他资源及连续取消后仍只交付一次，且不重复调用资源关闭方法。"""
    source_failure = failure_type("synthetic-unreported-close-failure")
    second_observed = asyncio.Event()

    class Resource:
        """用事件控制关闭调用及观察顺序，不依赖固定睡眠或替换等待原语。"""

        def __init__(self, failure: BaseException | None = None) -> None:
            """保存待抛失败，并为本资源建立独立关闭事件。"""
            self.failure = failure
            self.entered = asyncio.Event()
            self.release = asyncio.Event()
            self.closed = asyncio.Event()
            self.close_count = 0

        @property
        def has_deferred_cleanup(self) -> bool:
            """第二个资源由外层持有原关闭任务；记录观察已越过前一个子容器。"""
            if self.failure is None:
                second_observed.set()
            return False

        async def aclose(self) -> None:
            """收到释放信号前保持关闭调用挂起，结束时保留原失败对象。"""
            self.close_count += 1
            self.entered.set()
            while not self.release.is_set():
                try:
                    await self.release.wait()
                except asyncio.CancelledError:
                    continue
            self.closed.set()
            if self.failure is not None:
                raise self.failure

    first, second = Resource(source_failure), Resource()
    runtime = _runtime_container(tmp_path)
    runtime._resources.append(first)
    runtime._state = "ready"
    supervisor = LifecycleTaskSupervisor()
    observers: list[asyncio.Task[Any]] = []
    failures: list[BaseException] = []
    try:
        # 取消首轮外层观察；子容器仍持有共享关闭结果，尚未向上交付。
        initial = asyncio.create_task(supervisor.close(runtime, timeout_seconds=1, timeout_reason="CLOSE_TIMEOUT"))
        observers.append(initial)
        await asyncio.wait_for(first.entered.wait(), timeout=1)
        initial.cancel()
        with pytest.raises(asyncio.CancelledError):
            await initial
        first.release.set()
        shutdown = runtime._shutdown_task
        assert shutdown is not None
        await asyncio.wait_for(asyncio.shield(shutdown), timeout=1)
        assert shutdown.result()

        closing = asyncio.create_task(supervisor.close(second, timeout_seconds=1, timeout_reason="CLOSE_TIMEOUT"))
        observers.append(closing)
        await asyncio.wait_for(second.entered.wait(), timeout=1)
        closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closing

        for _ in range(max(1, cancel_count)):
            second_observed.clear()
            observation = asyncio.create_task(supervisor.observe_deferred_cleanup(
                timeout_seconds=1, timeout_reason="CLEANUP_TIMEOUT", failure_reason="CLEANUP_FAILED",
            ))
            observers.append(observation)
            await asyncio.wait_for(second_observed.wait(), timeout=1)
            assert runtime._shutdown_result_delivered and not runtime.has_deferred_cleanup
            assert not observation.done()
            if cancel_count:
                observation.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await observation
            else:
                second.release.set()
                failures = await observation

        second.release.set()
        await asyncio.wait_for(second.closed.wait(), timeout=1)
        if cancel_count:
            # 其他资源已经结束，待办必须仍反映尚未交给调用方的失败。
            assert supervisor.has_deferred_cleanup
            failures = await supervisor.observe_deferred_cleanup(
                timeout_seconds=1, timeout_reason="CLEANUP_TIMEOUT", failure_reason="CLEANUP_FAILED",
            )

        def source_count(error: BaseException) -> int:
            """按对象身份核对原异常在分组与 cause 链中恰好出现一次。"""
            children = error.exceptions if isinstance(error, BaseExceptionGroup) else ()
            return (
                int(error is source_failure)
                + sum(source_count(child) for child in children)
                + (source_count(error.__cause__) if error.__cause__ is not None else 0)
            )

        assert len(failures) == 1 and source_count(failures[0]) == 1
        if failure_type is RuntimeError:
            assert str(failures[0]) == "CLEANUP_FAILED"
        else:
            assert failures[0] is source_failure
        assert first.close_count == second.close_count == 1
        assert not supervisor.has_deferred_cleanup
        assert await supervisor.observe_deferred_cleanup(
            timeout_seconds=1, timeout_reason="CLEANUP_TIMEOUT", failure_reason="CLEANUP_FAILED",
        ) == []
        assert first.close_count == second.close_count == 1
    finally:
        first.release.set()
        second.release.set()
        for observer in observers:
            if not observer.done():
                observer.cancel()
        await asyncio.gather(*observers, return_exceptions=True)
        if runtime._shutdown_task is not None:
            await asyncio.wait_for(asyncio.shield(runtime._shutdown_task), timeout=1)
        if second.entered.is_set():
            await asyncio.wait_for(second.closed.wait(), timeout=1)


class _LifecycleResource:
    """可配置启停失败的通用异步资源替身。"""

    def __init__(self, *, start_error: BaseException | None = None, close_error: BaseException | None = None) -> None:
        """初始化可分别注入启动和关闭错误的生命周期资源替身。

        参数:
            start_error（BaseException | None）表示调用对应阶段时原样抛出的预设异常；为空时不注入失败。
            close_error（BaseException | None）表示调用对应阶段时原样抛出的预设异常；为空时不注入失败。
        """

        self.start_error = start_error
        self.close_error = close_error
        self.start_count = 0
        self.close_count = 0

    async def astart(self) -> None:
        """记录启动并按需抛出预设错误。"""

        self.start_count += 1
        if self.start_error is not None:
            raise self.start_error

    async def aclose(self) -> None:
        """记录关闭并按需抛出预设错误。"""

        self.close_count += 1
        if self.close_error is not None:
            raise self.close_error
