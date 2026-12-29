"""健康与就绪接口的响应、依赖诊断及 FastAPI 生命周期资源收放测试。"""

import asyncio
from types import SimpleNamespace

import httpx2 as httpx
import pytest
from fastapi import FastAPI

import app.main as main_module
from agent_contracts.release_identity import APPLICATION_VERSION
from agent_contracts.runtime.readiness import PROCESS_HEALTH_PATH as HEALTH
from agent_contracts.runtime.readiness import STORAGE_READINESS_PATH as READY
from app.application.readiness import ReadinessServicePort
from app.application.runtime_resources import AsyncClosePort
from app.main import build_runtime_lifespan
from app.runtime_lifecycle import LifecycleTaskSupervisor
from app.schemas.health import (
    ReadinessCheck,
    ReadinessCheckStatus,
    ReadinessData,
    ReadinessStatus,
)
from lyraflock_server.health import register_local_probes
from lyraflock_server.origin_dispatch import OriginDispatch
from tests.settings_test_support import build_test_settings


def _app(
    runtime_resources: tuple[AsyncClosePort, ...] = (),
    readiness: ReadinessServicePort | None = None,
) -> FastAPI:
    """只挂载正式生命周期及两个运维探针。"""
    app = FastAPI(lifespan=build_runtime_lifespan(runtime_resources), redirect_slashes=False,
                  openapi_url=None, docs_url=None, redoc_url=None)
    settings = build_test_settings(build_commit="b" * 40, build_time="2026-07-01T00:00:00Z")
    register_local_probes(app, settings, readiness or _UnexpectedReadinessService(), ())
    return app


def _client(application: FastAPI, *, host: str = "127.0.0.1", source: str = "127.0.0.1") -> httpx.AsyncClient:
    """走真实 ASGI 分流，确保客户端地址、监听地址及 Host 与调用方式一致。"""
    router = OriginDispatch(lifecycle=application, workbench=FastAPI(), workbench_host="example.test")
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=router, client=(source, 50000)), base_url=f"http://{host}:8000",
    )


class _NotReadyService:
    """返回必需存储未就绪状态的测试检查服务。"""

    @staticmethod
    async def check_readiness() -> ReadinessData:
        """构造不包含底层环境信息的必需检查失败结果。

        返回:
            ReadinessData: ``storage`` 必需检查为 ``not_ready`` 的聚合结果。
        """

        return ReadinessData(
            status=ReadinessStatus.NOT_READY,
            checks=(
                ReadinessCheck(
                    check_ref="storage",
                    status=ReadinessCheckStatus.NOT_READY,
                    required=True,
                    reason_code="STORAGE_UNAVAILABLE",
                ),
            ),
        )


class _UnexpectedReadinessService:
    """在 liveness 或请求已被拒绝时，阻止依赖检查被调用。"""

    @staticmethod
    async def check_readiness() -> ReadinessData:
        """依赖检查被调用即抛出 ``AssertionError``。"""

        raise AssertionError("此请求不得执行 readiness 检查")


class _ClosingRuntimeResource:
    """记录 FastAPI lifespan 是否关闭运行时资源。"""

    def __init__(self) -> None:
        """初始化未关闭状态。"""

        self.closed = False

    async def aclose(self) -> None:
        """记录异步关闭调用。"""

        self.closed = True


class _FailingClosingRuntimeResource(_ClosingRuntimeResource):
    """记录关闭后抛错的资源，用于验证后续资源仍获得关闭机会。"""

    async def aclose(self) -> None:
        """先记录关闭，再模拟资源释放失败。"""

        await super().aclose()
        raise RuntimeError("synthetic close failure")


class _CancellationSuppressingStartResource(_ClosingRuntimeResource):
    """启动阶段吞掉取消，关闭时释放迟到启动的测试资源。"""

    def __init__(self) -> None:
        """创建尚未进入启动协程的资源。"""

        super().__init__()
        self.release: asyncio.Event | None = None
        self.cancel_count = 0
        self.close_count = 0
        self.handle_open = False
        self.handle_open_after_failed_start = False

    async def astart(self) -> None:
        """持续吞掉取消，直到 lifespan 回滚调用 ``aclose``。"""

        release = asyncio.Event()
        self.release = release
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                self.cancel_count += 1
        self.handle_open = True
        if self.close_count > 0:
            self.handle_open_after_failed_start = True

    async def aclose(self) -> None:
        """释放迟到启动任务并记录关闭。"""

        if self.release is not None:
            self.release.set()
        self.close_count += 1
        self.handle_open = False
        await super().aclose()


class _CancellationSuppressingCloseResource(_ClosingRuntimeResource):
    """在有限测试窗口内吞掉关闭取消的资源。"""

    def __init__(self) -> None:
        """初始化关闭与取消计数。"""

        super().__init__()
        self.cancel_count = 0

    async def aclose(self) -> None:
        """超过 lifespan 单资源预算后仍短暂运行，随后自行释放以免遗留测试任务。"""

        await super().aclose()
        release = asyncio.Event()

        asyncio.get_running_loop().call_later(0.05, release.set)
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                self.cancel_count += 1


@pytest.mark.anyio
async def test_local_health_is_sanitized_and_independent_of_readiness() -> None:
    """存活探针只返回安全构建标识，不能探测存储或模型。"""
    async with _client(_app()) as client:
        response = await client.get(HEALTH)
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        data = response.json()
        assert set(data) == {"service", "version", "build_commit", "build_time", "status", "checked_at"}
        assert data["version"] == APPLICATION_VERSION
        assert data["build_commit"] == "b" * 12
        assert data["build_time"] == "2026-07-01T00:00:00Z"
        assert data["status"] == "ok"
        assert "set-cookie" not in response.headers


@pytest.mark.anyio
@pytest.mark.parametrize("path", (HEALTH, READY))
@pytest.mark.parametrize("method, suffix, header", [
    ("POST", "", None), ("HEAD", "", None), ("GET", "/", None), ("GET", "?a=1", None),
    *(("GET", "", name) for name in (
        "Origin", "Referer", "Cookie", "Forwarded", "X-Forwarded-For", "X-Forwarded-Host", "Sec-Fetch-Site",
        "X-Real-IP", "Authorization", "Host",
    )),
])
async def test_probe_rejects_browser_authority_forwarding_and_aliases(
    method: str, path: str, suffix: str, header: str | None,
) -> None:
    """本机维护接口不接受浏览器、用户会话、转发代理、路径别名和额外参数。"""
    async with _client(_app()) as client:
        response = await client.request(method, path + suffix, headers={header: "example.test"} if header else {})
        assert response.status_code == 404 and "set-cookie" not in response.headers


@pytest.mark.anyio
@pytest.mark.parametrize("path", (HEALTH, READY))
@pytest.mark.parametrize("host, source", [
    ("192.0.2.1", "127.0.0.1"), ("127.0.0.1", "192.0.2.1"), ("example.test", "127.0.0.1"),
])
async def test_local_probes_reject_non_loopback_peer_and_listeners(host: str, source: str, path: str) -> None:
    """即使伪造 Host，任一端点在回环之外也不能进入维护路由。"""
    async with _client(_app(), host=host, source=source) as client:
        assert (await client.get(path, headers={"Host": "127.0.0.1:8000"})).status_code == 404


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ("storage", "unexpected"))
async def test_readiness_fails_closed_with_bounded_reasons(failure: str) -> None:
    """存储故障或检查器内部异常只产生固定的未就绪摘要。"""
    runtime = _NotReadyService() if failure == "storage" else _UnexpectedReadinessService()
    async with _client(_app(readiness=runtime)) as client:
        response = await client.get(READY)
        assert response.status_code == 503
        assert response.headers["cache-control"] == "no-store"
        snapshot = ReadinessData.model_validate_json(response.content)
        assert snapshot.status is ReadinessStatus.NOT_READY
        assert snapshot.checks[0].reason_code == (
            "STORAGE_UNAVAILABLE" if failure == "storage" else "runtime_unavailable"
        )
        assert (await client.get(HEALTH)).status_code == 200


@pytest.mark.anyio
async def test_fastapi_lifespan_closes_registered_runtime_resources() -> None:
    """模型与识别连接池等组合根资源必须在应用 lifespan 结束时统一关闭。"""

    resource = _ClosingRuntimeResource()
    application = _app(runtime_resources=(resource,))
    async with application.router.lifespan_context(application), _client(application) as client:
        assert (await client.get(HEALTH)).status_code == 200
        assert resource.closed is False

    assert resource.closed is True


@pytest.mark.anyio
async def test_fastapi_lifespan_attempts_every_close_when_one_resource_fails() -> None:
    """一个嵌入式运行资源关闭失败时，其余资源仍必须按逆序全部尝试关闭。"""

    first = _ClosingRuntimeResource()
    failing_last = _FailingClosingRuntimeResource()
    application = _app(runtime_resources=(first, failing_last))
    with pytest.raises(BaseExceptionGroup, match="HTTP 应用运行资源关闭失败"):
        async with application.router.lifespan_context(application), _client(application) as client:
            assert (await client.get(HEALTH)).status_code == 200

    assert failing_last.closed is True
    assert first.closed is True


@pytest.mark.anyio
@pytest.mark.parametrize("preparation", ("ready", "blocked", "elapsed", "no_budget"))
async def test_runtime_factory_preparation_shares_http_startup_budget(
    preparation: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """正式权限预登记先于认证与容器启动，共用总预算；过期时不执行任何启动步骤。"""
    events: list[str] = []
    budgets: list[float] = []
    clock = 0.0

    class TestResource(_ClosingRuntimeResource):
        def __init__(self, name: str) -> None:
            super().__init__()
            self.name = name

        async def astart(self) -> None:
            events.append(self.name)

    identity, container = TestResource("identity"), TestResource("container")

    async def prepare() -> None:
        nonlocal clock
        events.append("prepare")
        if preparation == "blocked":
            await asyncio.Event().wait()
        if preparation == "elapsed":
            clock = 0.75

    original_start = LifecycleTaskSupervisor.start

    async def start_resource(supervisor: LifecycleTaskSupervisor,
                             resource: AsyncClosePort, *,
                             timeout_seconds: float, timeout_reason: str) -> None:
        budgets.append(timeout_seconds)
        await original_start(supervisor, resource, timeout_seconds=timeout_seconds, timeout_reason=timeout_reason)

    total_budget = 0.01 if preparation == "blocked" else 0.0 if preparation == "no_budget" else 1.0
    monkeypatch.setattr(main_module, "_HTTP_RUNTIME_STARTUP_TOTAL_TIMEOUT_SECONDS", total_budget)
    monkeypatch.setattr(main_module, "asyncio", SimpleNamespace(
        get_running_loop=lambda: SimpleNamespace(time=lambda: clock)))
    monkeypatch.setattr(LifecycleTaskSupervisor, "start", start_resource)
    application = FastAPI(lifespan=build_runtime_lifespan((identity, container), startup_preparation=prepare))

    async def enter() -> None:
        async with application.router.lifespan_context(application):
            assert events == ["prepare", "identity", "container"]

    if preparation in {"blocked", "no_budget"}:
        async with asyncio.timeout(0.2):
            with pytest.raises(RuntimeError, match="HTTP_RUNTIME_STARTUP_TIMEOUT"):
                await enter()
        assert events == (["prepare"] if preparation == "blocked" else [])
        assert budgets == []
    else:
        await enter()
        assert budgets == ([0.25, 0.25] if preparation == "elapsed" else [1.0, 1.0])
    assert identity.closed and container.closed


@pytest.mark.anyio
async def test_fastapi_lifespan_startup_total_budget_survives_cancellation_suppression(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """资源吞掉取消时，HTTP 启动总预算仍须失败关闭并执行回滚。"""

    resource = _CancellationSuppressingStartResource()
    monkeypatch.setattr(main_module, "_HTTP_RUNTIME_STARTUP_TOTAL_TIMEOUT_SECONDS", 0.01)
    application = _app(runtime_resources=(resource,))
    with pytest.raises(RuntimeError, match="HTTP_RUNTIME_STARTUP_TIMEOUT"):
        async with application.router.lifespan_context(application):
            pytest.fail("启动总预算耗尽时不得开放 HTTP 入口")

    assert resource.closed is True
    assert resource.cancel_count >= 1
    assert resource.close_count == 2
    assert resource.handle_open_after_failed_start is True
    assert resource.handle_open is False


@pytest.mark.anyio
async def test_fastapi_lifespan_close_timeout_continues_reverse_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    """最后登记资源吞掉关闭取消时，预算到期后仍须关闭更早资源。"""

    first = _ClosingRuntimeResource()
    blocked_last = _CancellationSuppressingCloseResource()
    monkeypatch.setattr(main_module, "_HTTP_RUNTIME_RESOURCE_CLOSE_TIMEOUT_SECONDS", 0.01)
    application = _app(runtime_resources=(first, blocked_last))
    with pytest.raises(BaseExceptionGroup, match="HTTP 应用运行资源关闭失败") as captured:
        async with application.router.lifespan_context(application), _client(application) as client:
            assert (await client.get(HEALTH)).status_code == 200

    reasons = " ".join(str(error) for error in captured.value.exceptions)
    assert "HTTP_RUNTIME_RESOURCE_CLOSE_TIMEOUT" in reasons
    assert blocked_last.closed is True
    assert blocked_last.cancel_count >= 1
    assert first.closed is True
