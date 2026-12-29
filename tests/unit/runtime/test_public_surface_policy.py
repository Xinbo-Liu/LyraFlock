"""核对公开操作、请求权限以及 OpenAPI 和 ASGI 注册路由的发布范围。"""

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import PlainTextResponse
from fastapi.routing import iter_route_contexts
from starlette.convertors import CONVERTOR_TYPES, StringConvertor
from starlette.routing import Host

from agent_contracts.workbench_operations import WORKBENCH_OPERATION_SCOPES
from scripts.common.repository_layout import PUBLIC_SURFACE_POLICY_PATH
from scripts.common.repository_layout import REPOSITORY_ROOT as ROOT
from scripts.contracts.sync_business_workbench_openapi import create_schema_application as create_app
from scripts.governance.check_public_surface import (
    find_forbidden_http_route_failures,
    find_forbidden_registered_api_route_failures,
    find_openapi_surface_failures,
    find_policy_operation_relation_failures,
    find_registered_api_mount_failures,
    find_registered_api_surface_failures,
)
from scripts.governance.public_surface_policy import load_public_surface_policy


def test_public_surface_policy_rejects_unregistered_api() -> None:
    """公开面门禁必须阻断策略未登记的所有 API 路由。"""

    policy = load_public_surface_policy()
    openapi: dict[str, object] = {"paths": {
        "/internal/tools/call": {"post": {}},
        "/metrics/export": {"post": {}},
        "/unregistered-surface": {"get": {}},
    }}

    route_failures = find_openapi_surface_failures(openapi)
    forbidden_route_failures = find_forbidden_http_route_failures(policy, openapi)

    assert any("POST /internal/tools/call" in failure for failure in route_failures)
    assert any("POST /internal/tools/call" in failure for failure in forbidden_route_failures)
    assert any("/metrics/export" in failure for failure in route_failures)
    assert any("/metrics/export" in failure for failure in forbidden_route_failures)
    assert any("GET /unregistered-surface" in failure for failure in route_failures)


def test_task_operations_require_local_conversation_scopes() -> None:
    """回复流和消息必须分别受本地会话读、写权限保护。"""
    assert WORKBENCH_OPERATION_SCOPES["businessWorkbenchReadTaskAnswerStream"] == "ai.conversations.read"
    assert WORKBENCH_OPERATION_SCOPES["businessWorkbenchSendMessage"] == "ai.conversations.write"


def test_task_public_surface_rejects_unregistered_actions_and_methods() -> None:
    """同一应用中的额外操作，无论出现在 OpenAPI 还是只注册在运行时，都必须逐项检出。"""
    extra_routes = (
        ("POST", "/business-workbench-api/v1/tasks/{task_ref}/publish"),
        ("POST", "/business-workbench-api/v1/tasks/{task_ref}/tools/call"),
        ("POST", "/business-workbench-api/v1/tasks/{task_ref}/answer-input"),
        ("POST", "/business-workbench-api/v1/analysis/tasks"),
        ("DELETE", "/business-workbench-api/v1/tasks/{task_ref}/result"),
    )
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    paths: dict[str, dict[str, object]] = {}

    async def unregistered_action() -> dict[str, str]:
        """只注册合成操作用于路由门禁，测试不调用该端点。"""
        return {"status": "unregistered"}

    for method, path in extra_routes:
        paths.setdefault(path, {})[method.casefold()] = {}
        app.add_api_route(path, unregistered_action, methods=[method], include_in_schema=False)
    for failures in (find_openapi_surface_failures({"paths": paths}), find_registered_api_surface_failures(app)):
        for method, path in extra_routes:
            assert any("未登记" in failure and f"{method} {path}" in failure for failure in failures)


def test_task_public_surface_rejects_a_missing_method_and_websocket_protocol() -> None:
    """相同路径的 GET 不能替代任务受理 POST，也不能使 WebSocket 协议成为公开操作。"""
    app = create_app(ROOT)
    openapi = app.openapi()
    del openapi["paths"]["/business-workbench-api/v1/tasks"]["get"]
    assert any("GET /business-workbench-api/v1/tasks" in failure for failure in find_openapi_surface_failures(openapi))
    incomplete_app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    incomplete_app.router.routes[:] = [
        context.route for context in iter_route_contexts(app.routes)
        if not (context.path == "/business-workbench-api/v1/tasks" and "GET" in (context.methods or set()))
    ]
    missing_failures = find_registered_api_surface_failures(incomplete_app)
    assert missing_failures == ["FastAPI 运行时缺少公开 API 路由: GET /business-workbench-api/v1/tasks"]

    async def unregistered_task_websocket(websocket: WebSocket) -> None:
        """注册协议负向样例；若执行则立即关闭，不创建业务任务。"""
        await websocket.close()

    app.add_api_websocket_route("/business-workbench-api/v1/tasks/{task_ref}/events", unregistered_task_websocket)
    assert any("WEBSOCKET /business-workbench-api/v1/tasks/{task_ref}/events" in failure
               for failure in find_registered_api_surface_failures(app))


def test_public_surface_policy_rejects_hidden_registered_api_routes() -> None:
    """公开面门禁必须阻断绕过 OpenAPI 的 FastAPI、Starlette 与 WebSocket 路由。"""

    policy = load_public_surface_policy()
    app = create_app(ROOT)

    async def hidden_tool_call() -> dict[str, str]:
        """构造不会进入 OpenAPI 的测试隐藏路由。

        返回:
            dict[str, str]: 固定测试状态。
        """

        return {"status": "hidden"}

    async def hidden_starlette_route(_request: Request) -> PlainTextResponse:
        """构造不进入 OpenAPI 的原生 Starlette HTTP 路由。

        参数:
            _request（Request）表示 Starlette 传入但本合成端点不读取的请求对象。

        返回:
            PlainTextResponse: 固定隐藏响应；测试只检查路由注册，不执行该响应。
        """

        return PlainTextResponse("hidden")

    async def hidden_websocket(websocket: WebSocket) -> None:
        """构造不进入 OpenAPI 且没有 HTTP methods 的 WebSocket 路由。

        参数:
            websocket（WebSocket）表示测试端点收到的升级连接；若被执行则立即关闭。
        """

        await websocket.close()

    app.add_api_route("/internal/tools/call", hidden_tool_call, methods=["POST"], include_in_schema=False)
    app.add_api_route(
        "/business-workbench-api/v1/internal-options", hidden_tool_call, methods=["OPTIONS"], include_in_schema=False
    )
    app.add_api_route(
        "/metrics/export",
        hidden_tool_call,
        methods=["POST"],
        include_in_schema=False,
    )
    app.add_route("/business-workbench-api/v1/hidden-starlette", hidden_starlette_route, methods=["GET"])
    app.add_route("/business-workbench-api/v1/hidden-connect", hidden_starlette_route, methods=["CONNECT"])
    app.add_route("/business-workbench-api/v1/bootstrap", hidden_starlette_route, methods=["GET"])
    app.add_route("/api", hidden_starlette_route, methods=["GET"])
    app.add_route("/{hidden_path:path}", hidden_starlette_route, methods=["TRACE"])
    app.add_route(
        "/{first}/{second}/{third}/{fourth}",
        hidden_starlette_route,
        methods=["POST"],
    )
    app.add_api_websocket_route("/business-workbench-api/v1/hidden-websocket", hidden_websocket)
    app.add_api_websocket_route("/internal/tools/hidden-websocket", hidden_websocket)

    registered_failures = find_registered_api_surface_failures(app)
    forbidden_failures = find_forbidden_registered_api_route_failures(policy, app)

    assert any("POST /internal/tools/call" in failure for failure in registered_failures)
    assert any("OPTIONS /business-workbench-api/v1/internal-options" in failure for failure in registered_failures)
    assert any("GET /business-workbench-api/v1/hidden-starlette" in failure for failure in registered_failures)
    assert any("CONNECT /business-workbench-api/v1/hidden-connect" in failure for failure in registered_failures)
    assert any("重复 API 路由: GET /business-workbench-api/v1/bootstrap" in failure for failure in registered_failures)
    assert any("GET /api" in failure for failure in registered_failures)
    assert any("TRACE /{hidden_path:path}" in failure for failure in registered_failures)
    assert any("WEBSOCKET /business-workbench-api/v1/hidden-websocket" in failure for failure in registered_failures)
    assert any("/metrics/export" in failure for failure in registered_failures)
    assert any("POST /internal/tools/call" in failure for failure in forbidden_failures)
    assert any("TRACE /{hidden_path:path}" in failure for failure in forbidden_failures)
    assert any(
        "POST /{first}/{second}/{third}/{fourth}" in failure
        for failure in forbidden_failures
    )
    assert any("WEBSOCKET /internal/tools/hidden-websocket" in failure for failure in forbidden_failures)
    assert any("/metrics/export" in failure for failure in forbidden_failures)


@pytest.mark.parametrize(
    ("path_prefix", "route_path", "should_intersect"),
    (
        (
            "/business-workbench-api/v1/tools",
            "/business-workbench-api/v1/{first:str}/{second}/{third}/{fourth}",
            True,
        ),
        ("/business-workbench-api/v1/tools", "/business-workbench-api/v1/{rest:path}/detail", True),
        ("/business-workbench-api/v1/123", "/business-workbench-api/v1/{identifier:int}/{tail}", True),
        ("/business-workbench-api/v1/tools", "/business-workbench-api/v1/{identifier:int}/{tail}", False),
        ("/business-workbench-api/v1/12.5", "/business-workbench-api/v1/{value:float}/{tail}", True),
        ("/business-workbench-api/v1/not-a-number", "/business-workbench-api/v1/{value:float}/{tail}", False),
        (
            "/business-workbench-api/v1/123e4567-e89b-12d3-a456-426614174000",
            "/business-workbench-api/v1/{value:uuid}/{tail}",
            True,
        ),
        ("/business-workbench-api/v1/tools", "/business-workbench-api/v1/{value:uuid}/{tail}", False),
        (
            "/business-workbench-api/v1/1.2",
            "/business-workbench-api/v1/{major:int}.{minor:int}/{name:str}/{identifier:uuid}/{tail}",
            True,
        ),
        ("/business-workbench-api/v1/tools", "/business-workbench-api/v1/public/{first}/{second}/{third}", False),
    ),
)
def test_public_surface_policy_compares_route_convertor_languages_with_forbidden_prefixes(
    path_prefix: str,
    route_path: str,
    should_intersect: bool,
) -> None:
    """禁止前缀必须按内建 convertor 的完整路由语言判定，而不是依赖固定长度试探路径。

    参数:
        path_prefix（str）表示本轮合成的禁止 URL 前缀。
        route_path（str）表示待审计的 OpenAPI 路由模板。
        should_intersect（bool）表示模板是否存在命中禁止前缀或其子路径的具体 path。
    """

    policy = load_public_surface_policy()
    forbidden = replace(
        policy.forbidden_http_route_prefixes[0],
        path_prefix=path_prefix,
    )
    probe_policy = replace(
        policy,
        forbidden_http_route_prefixes=(forbidden,),
    )
    openapi: dict[str, object] = {"paths": {route_path: {"post": {}}}}

    failures = find_forbidden_http_route_failures(probe_policy, openapi)

    assert bool(failures) is should_intersect


def test_public_surface_policy_rejects_unknown_route_convertor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """自定义 convertor 即使已向 Starlette 注册，也必须因门禁无法证明其语义而失败关闭。

    参数:
        monkeypatch（pytest.MonkeyPatch）表示临时登记自定义 convertor 名称并在测试后恢复。
    """

    monkeypatch.setitem(CONVERTOR_TYPES, "slug", StringConvertor())
    policy = load_public_surface_policy()
    openapi: dict[str, object] = {
        "paths": {"/business-workbench-api/v1/{value:slug}": {"post": {}}}
    }

    with pytest.raises(ValueError, match="无法证明的 path convertor: slug"):
        find_forbidden_http_route_failures(policy, openapi)


def test_public_surface_policy_does_not_trust_route_original_router_attribute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """隐藏路由伪造框架内部属性时仍必须作为当前注册对象进入闭包。

    参数:
        monkeypatch（pytest.MonkeyPatch）表示为合成路由伪造 ``original_router`` 属性的隔离补丁。
    """

    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)

    async def hidden_route() -> dict[str, str]:
        """返回只用于公开面负向测试的固定响应。

        返回:
            dict[str, str]: 标记隐藏端点被构造的合成对象。
        """

        return {"status": "hidden"}

    app.add_api_route("/hidden", hidden_route, methods=["GET"], include_in_schema=False)
    route = app.routes[-1]
    monkeypatch.setattr(route, "original_router", SimpleNamespace(routes=[]), raising=False)

    failures = find_registered_api_surface_failures(app)

    assert any("GET /hidden" in failure for failure in failures)


@pytest.mark.parametrize(
    "mount_path",
    ("/", "/unrelated", "/assets", "/internal", "/business-workbench-api", "/assets/internal"),
)
def test_public_surface_policy_rejects_api_subapp_mounts(mount_path: str) -> None:
    """公开面门禁必须阻断任何可隐藏未枚举路由的子应用挂载。

    参数:
        mount_path（str）表示本轮尝试注册的根、无关路径、父级 API 或禁止公开契约路径。
    """

    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    app.mount(mount_path, FastAPI(), name="internal_api")

    failures = find_registered_api_mount_failures(app)

    assert any("禁止子应用" in failure for failure in failures)


def test_public_surface_policy_rejects_unapproved_route_containers() -> None:
    """Host 等未知路由容器不得同时逃过普通 route 与 Mount 枚举。"""

    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    app.router.routes.append(Host("internal.invalid", app=FastAPI(), name="hidden_host_router"))

    failures = find_registered_api_mount_failures(app)

    assert any("starlette.routing.Host" in failure for failure in failures)
    assert all("internal.invalid" not in failure for failure in failures)


def test_public_surface_policy_rejects_inconsistent_policy(tmp_path: Path) -> None:
    """公开面策略必须拒绝非法路径，并与运行操作目录保持闭合。

    参数:
        tmp_path（Path）表示 pytest 提供的临时目录，用于写入临时策略文件。
    """

    raw_policy = json.loads(PUBLIC_SURFACE_POLICY_PATH.read_text(encoding="utf-8"))

    duplicate_key = tmp_path / "duplicate_key.json"
    duplicate_key.write_text(
        PUBLIC_SURFACE_POLICY_PATH.read_text(encoding="utf-8").replace(
            '"gateway_proxy_prefixes": {',
            '"gateway_proxy_prefixes": {},\n  "gateway_proxy_prefixes": {',
            1,
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="重复键: gateway_proxy_prefixes"):
        load_public_surface_policy(duplicate_key)

    control_path = tmp_path / "control_path.json"
    control_path_policy = json.loads(json.dumps(raw_policy))
    control_path_policy["gateway_proxy_prefixes"]["api"] = "/business-workbench-api/v1/\u0000hidden"
    control_path.write_text(json.dumps(control_path_policy), encoding="utf-8")
    with pytest.raises(ValueError, match="控制字符"):
        load_public_surface_policy(control_path)

    uncovered_route = tmp_path / "uncovered_route.json"
    uncovered_route_policy = json.loads(json.dumps(raw_policy))
    uncovered_route_policy["gateway_proxy_prefixes"]["api"] = "/different"
    uncovered_route.write_text(json.dumps(uncovered_route_policy), encoding="utf-8")
    with pytest.raises(ValueError, match="工作台实际 API"):
        load_public_surface_policy(uncovered_route)

    overlapping_prefixes = tmp_path / "overlapping_prefixes.json"
    overlapping_prefixes_policy = json.loads(json.dumps(raw_policy))
    overlapping_prefixes_policy["gateway_proxy_prefixes"]["api"] = "/internal/v1"
    overlapping_prefixes.write_text(json.dumps(overlapping_prefixes_policy), encoding="utf-8")
    with pytest.raises(ValueError, match="工作台实际 API"):
        load_public_surface_policy(overlapping_prefixes)

    forbidden_catalog_route = tmp_path / "forbidden_catalog_route.json"
    forbidden_catalog_route_policy = json.loads(json.dumps(raw_policy))
    forbidden_catalog_route_policy["forbidden_http_route_prefixes"][0][
        "path_prefix"
    ] = "/business-workbench-api/v1/conversations"
    forbidden_catalog_route.write_text(
        json.dumps(forbidden_catalog_route_policy),
        encoding="utf-8",
    )
    conflicting_policy = load_public_surface_policy(forbidden_catalog_route)
    assert any(
        "工作台接口契约命中禁止公开前缀" in failure
        for failure in find_policy_operation_relation_failures(conflicting_policy)
    )

    trailing_forbidden_prefix = tmp_path / "trailing_forbidden_prefix.json"
    trailing_forbidden_prefix_policy = json.loads(json.dumps(raw_policy))
    trailing_forbidden_prefix_policy["forbidden_http_route_prefixes"][0]["path_prefix"] += "/"
    trailing_forbidden_prefix.write_text(json.dumps(trailing_forbidden_prefix_policy), encoding="utf-8")
    with pytest.raises(ValueError, match="不得以 / 结尾"):
        load_public_surface_policy(trailing_forbidden_prefix)


@pytest.mark.parametrize(
    ("section_name", "field_name", "unsafe_value"),
    (
        ("forbidden_http_route_prefixes", "reason", "reason\nwith_control"),
        ("forbidden_http_route_prefixes", "reason", "a" * 129),
    ),
)
def test_public_surface_policy_rejects_unsafe_metadata_references(
    tmp_path: Path,
    section_name: str,
    field_name: str,
    unsafe_value: str,
) -> None:
    """禁止前缀原因只能承载长度受限的安全引用，不能夹带自由文本。

    参数:
        tmp_path（Path）表示保存合成策略的隔离目录。
        section_name（str）表示需要注入非法引用的策略数组。
        field_name（str）表示待替换的原因字段。
        unsafe_value（str）表示控制字符或超长引用样本。
    """

    raw_policy = json.loads(PUBLIC_SURFACE_POLICY_PATH.read_text(encoding="utf-8"))
    raw_policy[section_name][0][field_name] = unsafe_value
    policy_path = tmp_path / f"unsafe_{section_name}_{field_name}.json"
    policy_path.write_text(json.dumps(raw_policy), encoding="utf-8")

    with pytest.raises(ValueError, match="安全引用"):
        load_public_surface_policy(policy_path)


@pytest.mark.parametrize(
    "section_name",
    (
        None,
        "gateway_proxy_prefixes",
        "forbidden_http_route_prefixes",
    ),
)
def test_public_surface_policy_rejects_unknown_fields(
    tmp_path: Path,
    section_name: str | None,
) -> None:
    """策略根对象及每种结构化条目都必须拒绝未知字段。

    参数:
        tmp_path（Path）表示保存合成策略的隔离目录。
        section_name（str | None）表示注入未知字段的结构名；``None`` 表示策略根 object。
    """

    raw_policy = json.loads(PUBLIC_SURFACE_POLICY_PATH.read_text(encoding="utf-8"))
    if section_name is None:
        target = raw_policy
    elif section_name == "gateway_proxy_prefixes":
        target = raw_policy[section_name]
    else:
        target = raw_policy[section_name][0]
    target["typo_field"] = "must_fail_closed"
    policy_path = tmp_path / f"unknown_{section_name or 'root'}.json"
    policy_path.write_text(json.dumps(raw_policy), encoding="utf-8")

    with pytest.raises(ValueError, match="未知字段"):
        load_public_surface_policy(policy_path)


def test_public_surface_policy_rejects_duplicate_items(tmp_path: Path) -> None:
    """公开面策略不得重复登记禁止前缀。

    参数:
        tmp_path（Path）表示保存合成策略的隔离目录。
    """

    raw_policy = json.loads(PUBLIC_SURFACE_POLICY_PATH.read_text(encoding="utf-8"))
    values = raw_policy["forbidden_http_route_prefixes"]
    values.append(json.loads(json.dumps(values[0])))
    policy_path = tmp_path / "duplicate_forbidden_http_route_prefixes.json"
    policy_path.write_text(json.dumps(raw_policy), encoding="utf-8")

    with pytest.raises(ValueError, match="重复"):
        load_public_surface_policy(policy_path)
