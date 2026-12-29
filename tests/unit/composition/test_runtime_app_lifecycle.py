"""正式 Uvicorn factory 与 lifespan 懒装配边界的回归测试。"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator, Iterator, Sequence
from contextlib import asynccontextmanager
from contextvars import Context, copy_context
from pathlib import Path
from types import MethodType
from unittest.mock import Mock

import pytest
from fastapi import FastAPI

import app.composition.knowledge as composition_knowledge
import app.composition.runtime as composition_runtime
import app.main as main_module
from app.application.knowledge_access import CurrentKnowledgeAccessReaderPort
from app.application.request_governance import LocalRequestGovernor
from app.application.runtime_resources import AsyncClosePort
from app.composition.paths import freeze_runtime_local_paths
from app.composition.plan import ApplicationRuntimePlan, RuntimeStoragePlan
from app.composition.runtime import RuntimeApplicationContainer, RuntimeDependencyUnavailableError
from app.composition.services import (
    RuntimeStorageBundle,
    build_in_memory_request_governor,
)
from app.composition.settings_plan import project_application_runtime_plan
from app.composition.tool_catalog import supported_tool_catalog
from app.infrastructure.async_io import BlockingIoRunnerPort
from app.infrastructure.conversation_store.store import PostgresConversationStore
from app.infrastructure.postgres import PostgresDatabase
from app.infrastructure.storage.governance import (
    SystemArtifactPurger,
)
from app.infrastructure.tools.instance_snapshot import read_tool_status
from app.runtime_lifecycle import LifecycleTaskSupervisor
from app.schemas.context import TrustedContext
from app.schemas.health import ReadinessCheck, ReadinessCheckStatus, ReadinessData, ReadinessStatus
from app.schemas.material_readiness import (
    MaterialDomain,
    MaterialReadinessItem,
    MaterialReadinessRegistry,
)
from app.settings.config import Settings
from business_workbench.accounts import AccountStore
from business_workbench.context import BusinessWorkbenchRequestContextProvider
from tests.identity_access_test_support import build_test_trusted_context
from tests.postgres_store_fixtures import postgres_test_deployment_kind as postgres_test_deployment_kind
from tests.settings_test_support import build_test_settings
from tests.unit.composition.postgres_support import bind_test_postgres, initialize_test_deletion_ledger

pytestmark = [
    pytest.mark.integration,
    pytest.mark.usefixtures("prevalidated_windows_private_acl"),
]


@pytest.fixture
def started_postgres_pools(monkeypatch: pytest.MonkeyPatch) -> list[PostgresDatabase]:
    """记录应用实际启动的数据库池，验证关闭完成后没有连接资源遗留。"""
    pools: list[PostgresDatabase] = []
    original = PostgresDatabase.astart

    async def record_start(database: PostgresDatabase) -> None:
        """保留真实 Secret 加载、身份检查和网络连接；只记录生命周期所有者。"""
        if database not in pools:
            pools.append(database)
        await original(database)

    monkeypatch.setattr(PostgresDatabase, "astart", record_start)
    return pools


@pytest.fixture
def isolated_knowledge_infrastructure(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """隔离本组不验证的 Linux 知识部署资产，保留真实认证、PostgreSQL 与资源监督流程。

    参数:
        monkeypatch（pytest.MonkeyPatch）表示仅本用例替代外部安装读取、知识资源上下文与平台时钟。

    产出:
        不声明知识部署可用；生命周期用例使用显式替身，不访问实际知识服务。
    """
    events: list[str] = []

    def load_dates() -> None:
        """记录部署时区读取位置，不为普通生命周期测试初始化候选或时区制品。"""
        events.append("dates")

    @asynccontextmanager
    async def knowledge_resources(
        authenticator: CurrentKnowledgeAccessReaderPort,
        dates: None,
        *,
        startup_remaining_seconds: float,
        blocking_io_runner: BlockingIoRunnerPort,
    ) -> AsyncIterator[None]:
        """接收当前权限端口，借用共享 runner 观察资源进出；不提供知识查询或伪造授权结果。"""
        assert authenticator is not None and dates is None
        assert startup_remaining_seconds > 0
        assert await blocking_io_runner.run(threading.current_thread) is not threading.current_thread()
        events.append("entered")
        try:
            yield None
        finally:
            assert await blocking_io_runner.run(threading.current_thread) is not threading.current_thread()
            events.append("closed")

    monkeypatch.setattr(composition_runtime, "load_production_knowledge_dates_v1", load_dates)
    monkeypatch.setattr(composition_knowledge, "production_knowledge_conversation_runtime_v1", knowledge_resources)
    yield
    assert events == ["dates", "entered", "closed"]


def _runtime_app(
    *, settings: Settings, application_root: Path, material_registry: MaterialReadinessRegistry,
) -> FastAPI:
    """在只有生命周期的宿主上验证运行时端口绑定，隔离知识资源与用户会话。"""
    frozen = freeze_runtime_local_paths(settings, application_root=application_root)
    plan = project_application_runtime_plan(frozen, runtime_root=application_root)
    contexts = BusinessWorkbenchRequestContextProvider(Mock(spec=AccountStore), plan.authorization_catalog)
    runtime = RuntimeApplicationContainer(
        plan=plan, material_registry=material_registry, knowledge_authenticator=contexts,
        knowledge_runtime_factory=composition_knowledge.production_knowledge_conversation_runtime_v1,
        workbench_execution_identity=contexts, startup_timeout_seconds=5, resource_close_timeout_seconds=5,
    )
    app = FastAPI(lifespan=main_module.build_runtime_lifespan((runtime,)))
    app.state.runtime_container = runtime
    return app


def _blocked_material_registry() -> MaterialReadinessRegistry:
    """构造真实集成均未获材料准入的确定性注册表。

    返回:
        MaterialReadinessRegistry: 构造真实集成均未获材料准入的确定性注册表。
    """

    return MaterialReadinessRegistry(
        items=tuple(
            MaterialReadinessItem(
                domain=domain,
                real_integration_allowed=False,
                block_reason_code=f"{domain.value.upper()}_RUNTIME_LIFECYCLE_BLOCKED",
            )
            for domain in (MaterialDomain.MODEL_SERVICE,)
        ),
    )


def _runtime_settings(tmp_path: Path, databases: dict[str, PostgresDatabase]) -> tuple[Settings, Path]:
    """预写受控 Secret；应用 factory 不得因此打开池或创建本地产物目录。"""
    key_file = tmp_path / "backup.key"
    key_file.write_bytes(b"l" * 32)
    key_file.chmod(0o600)
    settings = build_test_settings(storage_backup_key_file=str(key_file))
    return bind_test_postgres(settings, tmp_path, databases), tmp_path / ".local_state"


def _runtime_container(app: FastAPI) -> RuntimeApplicationContainer:
    """从 FastAPI 私有 state 读取仅供进程内验证的运行容器。

    参数:
        app（FastAPI）表示注册异常处理器或装配运行容器的 FastAPI 应用。

    返回:
        RuntimeApplicationContainer: 从 FastAPI 私有 state 读取仅供进程内验证的运行容器。
    """

    container = app.state.runtime_container
    assert isinstance(container, RuntimeApplicationContainer)
    return container


def _trusted_context() -> TrustedContext:
    """返回覆盖会话读写路径的请求级测试授权上下文。

    返回:
        TrustedContext: 返回覆盖会话读写路径的请求级测试授权上下文。
    """

    return build_test_trusted_context(
        scope_refs=("ai.conversations.read", "ai.conversations.write"),
    )


def _assert_lifecycle_state(runtime: RuntimeApplicationContainer, expected: str) -> None:
    """比较生命周期状态而不让静态分析把可变容器属性错误收窄为常量。

    参数:
        runtime（RuntimeApplicationContainer）表示生命周期测试正在观察的可变运行容器。
        expected（str）表示当前阶段应呈现的生命周期状态文本。
    """

    assert str(runtime.lifecycle_state) == expected


class _ReentrantFailingReadinessResource:
    """模拟 shutdown 重入并失败的可选 readiness 资源。"""

    def __init__(self) -> None:
        """创建尚未关联运行容器的测试资源。"""

        self.runtime: RuntimeApplicationContainer | None = None
        self.close_calls = 0
        self.close_context: Context | None = None

    @property
    def check_refs(self) -> tuple[str, ...]:
        """声明与运行结果一致的可选上游检查身份。

        返回:
            tuple[str, ...]: 声明与运行结果一致的可选上游检查身份。
        """

        return ("optional_test_upstream",)

    @staticmethod
    async def check_readiness() -> ReadinessData:
        """返回固定非必需 ready 检查。

        返回:
            ReadinessData: 返回固定非必需 ready 检查。
        """

        return ReadinessData(
            status=ReadinessStatus.READY,
            checks=(
                ReadinessCheck(
                    check_ref="optional_test_upstream",
                    status=ReadinessCheckStatus.READY,
                    required=False,
                    reason_code="OPTIONAL_UPSTREAM_REACHABLE",
                ),
            ),
        )

    async def aclose(self) -> None:
        """重入容器关闭后抛出，验证其仍继续收口剩余资源。"""

        self.close_calls += 1
        if self.runtime is None:
            raise RuntimeError("测试 readiness 资源缺少运行容器")
        await self.runtime.aclose()
        self.close_context = copy_context()
        raise RuntimeError("injected-optional-close-failure")


@pytest.mark.anyio
async def test_runtime_factory_defers_all_provider_credential_io_and_lifespan_rejects_stale_file(
    tmp_path: Path,
    postgres_test_databases: dict[str, PostgresDatabase],
    started_postgres_pools: list[PostgresDatabase],
) -> None:
    """关闭模型功能时仍在 lifespan 拒绝残留凭证，并关闭先行启动的认证池。"""

    base_settings, state_root = _runtime_settings(tmp_path, postgres_test_databases)
    missing_credential = tmp_path / "missing-provider-credential"
    settings = base_settings.model_copy(update={"model_gateway_credential_file": str(missing_credential)})
    app = _runtime_app(
        settings=settings,
        application_root=tmp_path.resolve(),
        material_registry=_blocked_material_registry(),
    )
    runtime = _runtime_container(app)
    _assert_lifecycle_state(runtime, "new")
    assert not state_root.exists()

    with pytest.raises(ValueError, match="model_gateway_credential_file"):
        async with app.router.lifespan_context(app):
            pytest.fail("残留 provider 凭证文件必须在 lifespan 开放前失败关闭")

    _assert_lifecycle_state(runtime, "closed")
    assert not started_postgres_pools
    assert all(not pool.pool_statistics() for pool in started_postgres_pools)


@pytest.mark.anyio
@pytest.mark.usefixtures("isolated_knowledge_infrastructure")
async def test_runtime_relative_paths_remain_bound_to_application_root_after_cwd_changes(
    tmp_path: Path,
    postgres_test_databases: dict[str, PostgresDatabase],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """factory 与 lifespan 之间切换 CWD 时，PostgreSQL、治理、备份和审计仍只归属 application_root。"""

    application_root = tmp_path / "application"
    key_file = application_root / ".local_secrets" / "storage_backup.key"
    key_file.parent.mkdir(parents=True)
    key_file.write_bytes(b"p" * 32)
    key_file.chmod(0o600)
    first_cwd = tmp_path / "foreign-cwd-first"
    second_cwd = tmp_path / "foreign-cwd-second"
    first_cwd.mkdir()
    second_cwd.mkdir()
    settings = bind_test_postgres(build_test_settings(), application_root, postgres_test_databases)
    settings = settings.model_copy(
        update={
            "conversation_postgres_secret_file": Path(settings.conversation_postgres_secret_file)
            .relative_to(application_root)
            .as_posix(),
            "wb_identity_postgres_secret_file": Path(settings.wb_identity_postgres_secret_file)
            .relative_to(application_root)
            .as_posix(),
        }
    )

    monkeypatch.chdir(first_cwd)
    app = _runtime_app(
        settings=settings,
        application_root=application_root,
        material_registry=_blocked_material_registry(),
    )
    monkeypatch.chdir(second_cwd)
    assert not (application_root / ".local_state").exists()
    assert not (first_cwd / ".local_state").exists()
    assert not (second_cwd / ".local_state").exists()

    await initialize_test_deletion_ledger(application_root, key_file.read_bytes(), postgres_test_databases)
    async with app.router.lifespan_context(app):
        runtime = _runtime_container(app)
        _assert_lifecycle_state(runtime, "ready")
        assert runtime._plan.storage.conversation_postgres_secret_file == str(
            application_root / ".local_secrets" / "conversation-postgres.json"
        )
        assert not (first_cwd / ".local_state").exists()
        assert not (second_cwd / ".local_state").exists()


@pytest.mark.anyio
@pytest.mark.usefixtures("isolated_knowledge_infrastructure")
async def test_runtime_factory_defers_postgres_pools_until_lifespan_and_closes(
    tmp_path: Path, postgres_test_databases: dict[str, PostgresDatabase],
    started_postgres_pools: list[PostgresDatabase],
) -> None:
    """资源只在启动后可见，关闭后不保留连接，也不允许继续领取任务。"""
    settings, _ = _runtime_settings(tmp_path, postgres_test_databases)
    app = _runtime_app(settings=settings, application_root=tmp_path.resolve(),
                       material_registry=_blocked_material_registry())
    runtime = _runtime_container(app)
    assert not started_postgres_pools
    _assert_lifecycle_state(runtime, "new")
    await initialize_test_deletion_ledger(
        tmp_path, Path(settings.storage_backup_key_file).read_bytes(), postgres_test_databases
    )
    async with app.router.lifespan_context(app):
        _assert_lifecycle_state(runtime, "ready")
        assert {db.profile.domain for db in started_postgres_pools} == {"app_core"}
        assert runtime.capability_service.get_catalog(_trusted_context()).items
    _assert_lifecycle_state(runtime, "closed")
    assert all(not pool.pool_statistics() for pool in started_postgres_pools)
    with pytest.raises(RuntimeDependencyUnavailableError, match="尚未完成"):
        await runtime.readiness_service.check_readiness()
    with pytest.raises(RuntimeDependencyUnavailableError, match="尚未完成"):
        await runtime.request_governor.acquire_message_send(
            account_key="workbench_account:closed", conversation_id="governance_after_close",
        )

@pytest.mark.anyio
async def test_runtime_start_failure_never_binds_request_ports_and_rolls_back_runner(
    tmp_path: Path,
    postgres_test_databases: dict[str, PostgresDatabase],
    started_postgres_pools: list[PostgresDatabase],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """后端校验失败必须中止 lifespan，关闭已启动数据库池和 runner，保持请求代理未绑定。"""

    settings, state_root = _runtime_settings(tmp_path, postgres_test_databases)
    material_registry = _blocked_material_registry()

    def fail_storage_build(
        _storage: RuntimeStoragePlan,
        _runner: BlockingIoRunnerPort,
        artifact_purgers: Sequence[SystemArtifactPurger] = (),
        *,
        application_root: Path,
    ) -> RuntimeStorageBundle:
        """模拟 PostgreSQL 精确结构或固定 owner 校验失败。

        参数:
            _storage（RuntimeStoragePlan）表示不会被读取的测试存储计划。
            _runner（BlockingIoRunnerPort）表示不会收到工作的共享 runner。
            artifact_purgers（Sequence[SystemArtifactPurger]）表示已完成装配但不会执行的清理器集合。
            application_root（Path）表示组合根显式下传但本替身不会访问的应用工作根。

        返回:
            RuntimeStorageBundle: 本替身固定抛出异常，不返回 bundle。
        """

        assert not artifact_purgers
        assert application_root == tmp_path.resolve()
        raise RuntimeError("injected-storage-validation-failure")

    monkeypatch.setattr(composition_runtime, "build_application_storage_bundle", fail_storage_build)

    app = _runtime_app(
        settings=settings,
        application_root=tmp_path.resolve(),
        material_registry=material_registry,
    )
    runtime = _runtime_container(app)
    with pytest.raises(RuntimeError, match="injected-storage-validation-failure"):
        async with app.router.lifespan_context(app):
            pytest.fail("启动校验失败后 lifespan 不得让出并开放 HTTP")

    _assert_lifecycle_state(runtime, "closed")
    assert not started_postgres_pools
    assert all(not pool.pool_statistics() for pool in started_postgres_pools)
    assert (
        read_tool_status(
            tmp_path, software_definition_hash=str(supported_tool_catalog().document()["definition_hash"])
        ).status
        == "unverifiable"
    )
    with pytest.raises(RuntimeDependencyUnavailableError, match="尚未完成"):
        await runtime.conversation_service.list_conversations(
            1,
            None,
            trusted_context=_trusted_context(),
        )
    with pytest.raises(RuntimeDependencyUnavailableError, match="尚未完成"):
        runtime.capability_service.get_catalog(_trusted_context())


@pytest.mark.anyio
@pytest.mark.usefixtures("isolated_knowledge_infrastructure")
async def test_runtime_container_compensates_handle_created_after_failed_start_close(
    tmp_path: Path,
    postgres_test_databases: dict[str, PostgresDatabase],
    started_postgres_pools: list[PostgresDatabase],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """内部资源在首次回滚关闭后才建句柄时，容器必须二次关闭且永不绑定请求代理。"""

    class _LateHandleResource:
        """模拟 ``astart`` 吞掉取消并在首次 ``aclose`` 后才创建真实句柄的资源。"""

        def __init__(self) -> None:
            self.release = asyncio.Event()
            self.start_count = 0
            self.close_count = 0
            self.handle_open = False
            self.handle_open_after_failed_start = False

        async def astart(self) -> None:
            """持续吞掉取消；首次关闭释放后再模拟创建句柄。"""

            self.start_count += 1
            while not self.release.is_set():
                try:
                    await self.release.wait()
                except asyncio.CancelledError:
                    continue
            self.handle_open = True
            if self.close_count > 0:
                self.handle_open_after_failed_start = True

        async def aclose(self) -> None:
            """正常回滚与迟到补偿均重入容器，再幂等释放句柄并让迟到启动继续。"""

            self.close_count += 1
            await runtime.aclose()
            self.handle_open = False
            self.release.set()

    settings, state_root = _runtime_settings(tmp_path, postgres_test_databases)
    resource = _LateHandleResource()

    def build_memory_storage(
        _storage: RuntimeStoragePlan,
        _runner: BlockingIoRunnerPort,
        artifact_purgers: Sequence[SystemArtifactPurger] = (),
        *,
        application_root: Path,
    ) -> RuntimeStorageBundle:
        """返回原生仓储形态但只注册迟到资源；失败前不得启动会话池。"""

        assert not artifact_purgers
        assert application_root == tmp_path.resolve()
        pool = PostgresDatabase.from_secret(
            Path(_storage.conversation_postgres_secret_file),
            domain="app_core",
            storage_generation=_storage.storage_generation,
        )
        return RuntimeStorageBundle(
            store=PostgresConversationStore(pool, storage_generation=_storage.storage_generation),
            readiness_components=(),
            runtime_resources=(resource,),
        )

    def build_memory_governor(
        active_plan: ApplicationRuntimePlan,
        *,
        database: PostgresDatabase,
    ) -> LocalRequestGovernor:
        """以显式内存治理器隔离迟到资源补偿，不改变本例的关闭顺序。

        参数:
            active_plan（ApplicationRuntimePlan）表示无认证运行计划；本替身只验证类型并复用测试阈值。
            database（PostgresDatabase）表示尚未启动的会话和任务共享数据库池。

        返回:
            LocalRequestGovernor: 不启动 PostgreSQL 池、但保留相同业务阈值的请求治理器。
        """

        assert not database.pool_statistics()
        assert isinstance(active_plan, ApplicationRuntimePlan)
        return build_in_memory_request_governor(active_plan.request_governance)

    monkeypatch.setattr(composition_runtime, "build_application_storage_bundle", build_memory_storage)
    monkeypatch.setattr(composition_runtime, "build_application_request_governor", build_memory_governor)
    app = _runtime_app(
        settings=settings,
        application_root=tmp_path.resolve(),
        material_registry=_blocked_material_registry(),
    )
    runtime = _runtime_container(app)
    original_supervised_start = runtime._lifecycle_supervisor.start

    async def start_with_isolated_timeout(
        self: LifecycleTaskSupervisor,
        active_resource: AsyncClosePort,
        *,
        timeout_seconds: float,
        timeout_reason: str,
    ) -> None:
        """保留真实 supervisor，只把目标资源的 deadline 与前置装配耗时解耦。

        参数:
            self（LifecycleTaskSupervisor）表示运行容器拥有的真实生命周期 supervisor。
            active_resource（AsyncClosePort）表示当前唯一需要异步启动的迟到句柄资源。
            timeout_seconds（float）表示容器完成前置装配后剩余的真实总预算。
            timeout_reason（str）表示容器要求保留的稳定启动超时原因码。

        返回:
            None: 真实 supervisor 在隔离的 0.2 秒资源预算内完成或抛出固定超时。
        """

        assert self is runtime._lifecycle_supervisor
        assert timeout_seconds > 0.2
        await original_supervised_start(
            active_resource,
            timeout_seconds=0.2,
            timeout_reason=timeout_reason,
        )

    monkeypatch.setattr(
        runtime._lifecycle_supervisor,
        "start",
        MethodType(start_with_isolated_timeout, runtime._lifecycle_supervisor),
    )

    with pytest.raises(RuntimeError, match="RUNTIME_STARTUP_TIMEOUT"):
        async with app.router.lifespan_context(app):
            pytest.fail("迟到启动资源不得让正式请求代理可用")

    _assert_lifecycle_state(runtime, "closed")
    assert resource.start_count == 1
    assert resource.close_count == 2
    assert resource.handle_open_after_failed_start is True
    assert resource.handle_open is False
    assert all(not pool.pool_statistics() for pool in started_postgres_pools)
    with pytest.raises(RuntimeDependencyUnavailableError, match="尚未完成"):
        await runtime.conversation_service.list_conversations(
            1,
            None,
            trusted_context=_trusted_context(),
        )


@pytest.mark.anyio
async def test_runtime_close_before_start_is_idempotent_and_has_no_filesystem_side_effect(
    tmp_path: Path,
    started_postgres_pools: list[PostgresDatabase],
) -> None:
    """尚未进入 lifespan 的容器也可安全关闭，且重复关闭不得创建状态路径。"""

    runtime = _runtime_container(
        _runtime_app(
            settings=build_test_settings(),
            application_root=tmp_path.resolve(),
            material_registry=_blocked_material_registry(),
        )
    )

    await runtime.aclose()
    await runtime.aclose()

    _assert_lifecycle_state(runtime, "closed")
    assert started_postgres_pools == []
    assert not (tmp_path / ".local_state").exists()


@pytest.mark.anyio
@pytest.mark.usefixtures("isolated_knowledge_infrastructure")
async def test_runtime_shutdown_continues_after_reentrant_resource_close_failure(
    tmp_path: Path,
    postgres_test_databases: dict[str, PostgresDatabase],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """单个资源关闭失败不得跳过维护器和 runner；重入关闭也不得死锁或重复释放。"""

    settings, _state_root = _runtime_settings(tmp_path, postgres_test_databases)
    material_registry = _blocked_material_registry()
    optional_resource = _ReentrantFailingReadinessResource()
    monkeypatch.setattr(
        composition_runtime,
        "build_optional_upstream_readiness",
        lambda _registry, **_kwargs: optional_resource,
    )
    app = _runtime_app(
        settings=settings,
        application_root=tmp_path.resolve(),
        material_registry=material_registry,
    )
    runtime = _runtime_container(app)
    optional_resource.runtime = runtime

    await initialize_test_deletion_ledger(
        tmp_path, Path(settings.storage_backup_key_file).read_bytes(), postgres_test_databases,
    )
    with pytest.raises(BaseExceptionGroup, match="HTTP 应用运行资源关闭失败"):
        async with app.router.lifespan_context(app):
            _assert_lifecycle_state(runtime, "ready")

    _assert_lifecycle_state(runtime, "closed")
    assert optional_resource.close_calls == 1
    assert optional_resource.close_context is not None
    with pytest.raises(BaseExceptionGroup, match="正式运行时资源关闭失败"):
        await asyncio.create_task(runtime.aclose(), context=optional_resource.close_context)
    assert optional_resource.close_calls == 1
    with pytest.raises(RuntimeDependencyUnavailableError, match="尚未完成"):
        await runtime.conversation_service.list_conversations(
            1,
            None,
            trusted_context=_trusted_context(),
        )
