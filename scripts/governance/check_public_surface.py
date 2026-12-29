"""校验公开面意图策略与后端实际路由闭包。

本模块比较无框架公开面 policy、FastAPI 生成的 OpenAPI，以及 FastAPI/Starlette 实际注册路由；
同时阻断隐藏路由、WebSocket、额外的子应用和未知路由容器。Caddy 的实际 matcher、认证、顺序、
限额与反代语义由 ``check_caddy_adapted_config`` 基于同一 policy 校验，本模块不解析 Caddyfile 文本。
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Final, Literal

from fastapi import FastAPI
from fastapi.routing import iter_route_contexts
from starlette.convertors import (
    FloatConvertor,
    IntegerConvertor,
    PathConvertor,
    StringConvertor,
    UUIDConvertor,
)
from starlette.routing import (
    PARAM_REGEX,
    Mount,
    Route,
    WebSocketRoute,
    compile_path,
)
from starlette.staticfiles import StaticFiles

from business_workbench.transport import (
    BUSINESS_WORKBENCH_API_VERSION_ROOT,
    BUSINESS_WORKBENCH_ASSETS_PATH,
    BUSINESS_WORKBENCH_OPENAPI_PATH,
    BUSINESS_WORKBENCH_UI_PATH,
)
from scripts.common.console import print_detail, print_fail, print_pass
from scripts.common.generated_documents import BUSINESS_WORKBENCH_OPENAPI_PATH as OPENAPI_FILE
from scripts.common.repository_layout import REPOSITORY_ROOT
from scripts.common.repository_outputs import read_repository_text_file
from scripts.contracts.sync_business_workbench_openapi import create_schema_application
from scripts.governance.public_surface_policy import (
    PublicSurfacePolicy,
    load_public_surface_policy,
    path_matches_policy_pattern,
)

KNOWN_HTTP_METHODS: Final[frozenset[str]] = frozenset(
    {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "TRACE"}
)
type _TransitionKind = Literal["any", "digit", "hex", "literal", "non_slash"]


@dataclass(frozen=True, slots=True)
class _RouteTransition:
    """保存路由模板自动机的一条字符转换。"""

    target: int
    kind: _TransitionKind
    literal: str | None = None

    def accepts(self, character: str) -> bool:
        """判断转换是否接受当前 URL path 字符。

        参数:
            character（str）表示自动机当前准备消费的单个 path 字符。

        返回:
            bool: 字符满足本转换的字面量、数字、十六进制或非斜杠约束时为真。
        """

        if self.kind == "literal":
            return character == self.literal
        if self.kind == "digit":
            return "0" <= character <= "9"
        if self.kind == "hex":
            return character.isascii() and character in "0123456789abcdefABCDEF"
        if self.kind == "non_slash":
            return character != "/"
        return True


@dataclass(frozen=True, slots=True)
class _RouteTemplateAutomaton:
    """保存一个受支持 Starlette 路由模板的 epsilon-NFA。"""

    accept_state: int
    epsilon_targets: tuple[tuple[int, ...], ...]
    transitions: tuple[tuple[_RouteTransition, ...], ...]

    def epsilon_closure(self, states: Iterable[int]) -> frozenset[int]:
        """展开一组状态可经 epsilon 转换到达的闭包。

        参数:
            states（Iterable[int]）表示消费字符前已经可达的自动机状态编号。

        返回:
            frozenset[int]: 输入状态及其经任意条 epsilon 转换可达的全部状态。
        """

        closure = set(states)
        pending = list(closure)
        while pending:
            state = pending.pop()
            for target in self.epsilon_targets[state]:
                if target not in closure:
                    closure.add(target)
                    pending.append(target)
        return frozenset(closure)

    def advance(self, states: Iterable[int], character: str) -> frozenset[int]:
        """让状态集合消费一个 URL path 字符并返回 epsilon 闭包。

        参数:
            states（Iterable[int]）表示消费字符前可能处于的自动机状态。
            character（str）表示本次需要匹配的单个 URL path 字符。

        返回:
            frozenset[int]: 所有匹配转换的目标状态及其 epsilon 闭包。
        """

        reached = {
            transition.target
            for state in self.epsilon_closure(states)
            for transition in self.transitions[state]
            if transition.accepts(character)
        }
        return self.epsilon_closure(reached)

    def can_finish(self, states: Iterable[int]) -> bool:
        """判断状态集合是否还存在任意可接受后缀。

        参数:
            states（Iterable[int]）表示已消费固定 path 前缀后可能处于的状态。

        返回:
            bool: 从任一状态沿 epsilon 或字符转换仍可到达接受状态时为真。
        """

        reachable = set(self.epsilon_closure(states))
        pending = list(reachable)
        while pending:
            state = pending.pop()
            if state == self.accept_state:
                return True
            targets = (
                *self.epsilon_targets[state],
                *(transition.target for transition in self.transitions[state]),
            )
            for target in targets:
                if target not in reachable:
                    reachable.add(target)
                    pending.append(target)
        return False


_SUPPORTED_ROUTE_CONVERTORS: Final[
    dict[str, tuple[type[object], str, Literal["float", "int", "path", "str", "uuid"]]]
] = {
    "str": (StringConvertor, "[^/]+", "str"),
    "path": (PathConvertor, ".*", "path"),
    "int": (IntegerConvertor, "[0-9]+", "int"),
    "float": (FloatConvertor, r"[0-9]+(\.[0-9]+)?", "float"),
    "uuid": (
        UUIDConvertor,
        "[0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?" "[0-9a-fA-F]{4}-?[0-9a-fA-F]{12}",
        "uuid",
    ),
}


def _create_current_contract_app() -> FastAPI:
    """返回登记全部工作台路由的离线结构检查实例。"""
    return create_schema_application()


def _route_template_automaton(path_template: str) -> _RouteTemplateAutomaton:
    """把 Starlette 路由模板转换为可判定前缀交集的有限自动机。

    只接受 FastAPI/Starlette 内建的 ``str``、``path``、``int``、``float`` 与 ``uuid``
    convertor，并同时核对当前依赖版本的 convertor 正则。自定义或语义漂移的 convertor 无法由
    门禁证明，必须失败关闭。

    参数:
        path_template（str）表示 FastAPI/Starlette 注册的绝对路由模板。

    返回:
        _RouteTemplateAutomaton: 与受支持 convertor 当前正则等价的 epsilon-NFA。

    异常:
        ValueError: 模板不是绝对 URL path、无法按 Starlette 语义解析，或使用未登记、类型或正则已漂移的
            path convertor。
    """

    if not path_template.startswith("/"):
        raise ValueError("公开面路由模板必须是绝对 URL path")
    try:
        _path_regex, _path_format, convertors = compile_path(path_template)
    except (AssertionError, ValueError) as exc:
        raise ValueError("公开面路由模板无法按 Starlette 语义解析") from exc

    epsilon_targets: list[list[int]] = [[]]
    transitions: list[list[_RouteTransition]] = [[]]

    def new_state() -> int:
        """追加空自动机状态并返回其状态编号（int）。"""

        epsilon_targets.append([])
        transitions.append([])
        return len(transitions) - 1

    def add_epsilon(source: int, target: int) -> None:
        """登记一条不消费字符的状态转换。

        参数:
            source（int）表示 epsilon 转换的起始状态编号。
            target（int）表示 epsilon 转换的目标状态编号。
        """

        epsilon_targets[source].append(target)

    def add_transition(
        source: int,
        target: int,
        kind: _TransitionKind,
        literal: str | None = None,
    ) -> None:
        """登记一条字符转换。

        参数:
            source（int）表示字符转换的起始状态编号。
            target（int）表示字符转换的目标状态编号。
            kind（_TransitionKind）表示字符匹配类别。
            literal（str | None）表示 ``literal`` 类别要求精确匹配的可选字符。
        """

        transitions[source].append(_RouteTransition(target, kind, literal))

    def append_literal(state: int, value: str) -> int:
        """把固定 path 文本追加到当前自动机尾部。

        参数:
            state（int）表示追加固定文本前的尾状态编号。
            value（str）表示按字符逐一追加的路由字面量片段。

        返回:
            int: 消费完整字面量片段后的新尾状态编号。
        """

        for character in value:
            target = new_state()
            add_transition(state, target, "literal", character)
            state = target
        return state

    def append_one_or_more(state: int, kind: _TransitionKind) -> int:
        """追加至少接受一个字符的同类重复转换。

        参数:
            state（int）表示追加重复转换前的尾状态编号。
            kind（_TransitionKind）表示每个重复字符必须满足的匹配类别。

        返回:
            int: 接受一个或多个同类字符后的新尾状态编号。
        """

        body = new_state()
        target = new_state()
        add_transition(state, body, kind)
        add_transition(body, body, kind)
        add_epsilon(body, target)
        return target

    def append_path(state: int) -> int:
        """追加可跨越零到多个 path 字符的 ``path`` convertor。

        参数:
            state（int）表示追加 ``path`` convertor 前的尾状态编号。

        返回:
            int: 零个或多个任意字符均可到达的新尾状态编号。
        """

        target = new_state()
        add_epsilon(state, target)
        add_transition(state, state, "any")
        return target

    def append_float(state: int) -> int:
        """追加 Starlette 非负整数或小数形式的 ``float`` convertor。

        参数:
            state（int）表示追加 ``float`` convertor 前的尾状态编号。

        返回:
            int: 消费合法非负整数或带小数部分文本后的新尾状态编号。
        """

        integer = new_state()
        target = new_state()
        add_transition(state, integer, "digit")
        add_transition(integer, integer, "digit")
        add_epsilon(integer, target)
        dot = new_state()
        fraction = new_state()
        add_transition(integer, dot, "literal", ".")
        add_transition(dot, fraction, "digit")
        add_transition(fraction, fraction, "digit")
        add_epsilon(fraction, target)
        return target

    def append_uuid(state: int) -> int:
        """追加 Starlette 接受带或不带分隔符的 UUID convertor。

        参数:
            state（int）表示追加 ``uuid`` convertor 前的尾状态编号。

        返回:
            int: 消费 32 个十六进制字符及可选标准连字符后的新尾状态编号。
        """

        for index in range(32):
            if index in {8, 12, 16, 20}:
                after_optional_hyphen = new_state()
                add_epsilon(state, after_optional_hyphen)
                add_transition(state, after_optional_hyphen, "literal", "-")
                state = after_optional_hyphen
            target = new_state()
            add_transition(state, target, "hex")
            state = target
        return state

    state = 0
    previous_end = 0
    for match in PARAM_REGEX.finditer(path_template):
        state = append_literal(state, path_template[previous_end : match.start()])
        parameter_name, raw_convertor_name = match.groups("str")
        convertor_name = raw_convertor_name.lstrip(":")
        specification = _SUPPORTED_ROUTE_CONVERTORS.get(convertor_name)
        convertor = convertors.get(parameter_name)
        if (
            specification is None
            or convertor is None
            or type(convertor) is not specification[0]
            or convertor.regex != specification[1]
        ):
            raise ValueError("公开面路由使用门禁无法证明的 path convertor: " f"{convertor_name}")
        match specification[2]:
            case "str":
                state = append_one_or_more(state, "non_slash")
            case "path":
                state = append_path(state)
            case "int":
                state = append_one_or_more(state, "digit")
            case "float":
                state = append_float(state)
            case "uuid":
                state = append_uuid(state)
        previous_end = match.end()
    state = append_literal(state, path_template[previous_end:])
    return _RouteTemplateAutomaton(
        accept_state=state,
        epsilon_targets=tuple(tuple(targets) for targets in epsilon_targets),
        transitions=tuple(tuple(items) for items in transitions),
    )


def _route_automaton_intersects_prefix(
    automaton: _RouteTemplateAutomaton,
    path_prefix: str,
) -> bool:
    """判断已编译路由自动机是否能匹配禁止前缀自身或任一子路径。

    参数:
        automaton（_RouteTemplateAutomaton）表示从受支持路由模板编译出的自动机。
        path_prefix（str）表示公开面策略禁止暴露的绝对 path 前缀。

    返回:
        bool: 自动机可接受前缀本身或以 ``前缀/`` 开头的任一路径时为真。
    """

    if path_prefix == "/":
        return True
    states: frozenset[int] = automaton.epsilon_closure({0})
    for character in path_prefix:
        states = automaton.advance(states, character)
        if not states:
            return False
    if automaton.accept_state in states:
        return True
    return automaton.can_finish(automaton.advance(states, "/"))


def expected_openapi_routes() -> set[tuple[str, str]]:
    """读取随前端客户端一起审查并冻结的工作台 OpenAPI 操作集。"""
    document = read_repository_text_file(REPOSITORY_ROOT, OPENAPI_FILE)
    if document is None:
        raise ValueError("工作台 OpenAPI 文件不可读")
    frozen = json.loads(document)
    routes = actual_openapi_routes(frozen)
    if not routes or any(not path.startswith(BUSINESS_WORKBENCH_API_VERSION_ROOT + "/") for _, path in routes):
        raise ValueError("工作台契约缺失或含意外的 API 命名空间")
    return routes


def actual_openapi_routes(openapi: dict[str, object] | None = None) -> set[tuple[str, str]]:
    """读取当前 FastAPI OpenAPI 路由集合。

    参数:
        openapi（dict[str, object] | None）表示可注入的 OpenAPI 文档；为空时从当前契约应用生成。

    返回:
        set[tuple[str, str]]: OpenAPI 中已知 HTTP 方法与 path 的去重集合。

    异常:
        ValueError: OpenAPI ``paths`` 不是字符串键 object 时抛出。
    """

    document = _create_current_contract_app().openapi() if openapi is None else openapi
    raw_paths = document.get("paths")
    if not isinstance(raw_paths, dict):
        raise ValueError("OpenAPI 缺少 paths object")
    routes: set[tuple[str, str]] = set()
    for path, methods in raw_paths.items():
        if not isinstance(path, str) or not isinstance(methods, dict):
            raise ValueError("OpenAPI paths 结构不合法")
        for method in methods:
            if not isinstance(method, str):
                raise ValueError("OpenAPI path 方法名必须是字符串")
            method_upper = method.upper()
            if method_upper in KNOWN_HTTP_METHODS:
                routes.add((method_upper, path))
    return routes


def _registered_api_route_entries(
    fastapi_app: FastAPI | None = None,
) -> list[tuple[str, str]]:
    """读取后端实际注册的全部 HTTP/WebSocket 路由项并保留重复记录。

    参数:
        fastapi_app（FastAPI | None）表示可注入的应用实例；为空时创建当前契约应用。

    返回:
        list[tuple[str, str]]: 按注册顺序保存的 ``(method, path)``；WebSocket 使用稳定伪方法
            ``WEBSOCKET``，重复 handler 不会在此阶段折叠。
    """

    app = _create_current_contract_app() if fastapi_app is None else fastapi_app
    routes: list[tuple[str, str]] = []
    for route_context in iter_route_contexts(app.routes):
        route_path = route_context.path
        if not isinstance(route_path, str):
            continue
        original_route = route_context.original_route
        if isinstance(original_route, WebSocketRoute):
            routes.append(("WEBSOCKET", route_path))
            continue
        if not isinstance(original_route, Route):
            continue
        routes.extend((method.upper(), route_path) for method in route_context.methods or set())
    return routes


def actual_registered_api_routes(
    fastapi_app: FastAPI | None = None,
) -> set[tuple[str, str]]:
    """读取实际注册且可能进入公开面的路由去重集合。

    参数:
        fastapi_app（FastAPI | None）表示可注入的应用实例；为空时创建当前契约应用。

    返回:
        set[tuple[str, str]]: 用于和 policy 比较的 ``(method, path)`` 集合；重复注册由上层单独判断。
    """

    return set(_registered_api_route_entries(fastapi_app))


def actual_registered_api_mounts(fastapi_app: FastAPI | None = None) -> set[str]:
    """读取 FastAPI 运行时全部 Mount 路径。

    参数:
        fastapi_app（FastAPI | None）表示可注入的应用实例；为空时创建当前契约应用。

    返回:
        set[str]: 所有 Mount path；Starlette 用空字符串保存的根挂载统一返回 ``/``。
    """

    app = _create_current_contract_app() if fastapi_app is None else fastapi_app
    return {
        route_context.path or "/"
        for route_context in iter_route_contexts(app.routes)
        if isinstance(route_context.original_route, Mount)
    }


def _unapproved_registered_route_container_types(fastapi_app: FastAPI | None = None) -> set[str]:
    """读取不能由公开面门禁完整解释的路由容器类型。

    参数:
        fastapi_app（FastAPI | None）表示可注入的应用实例；为空时创建当前契约应用。

    返回:
        set[str]: 非 ``Route``、``WebSocketRoute``、``Mount`` 的类型全名集合，不回显 host/path 配置。
    """

    app = _create_current_contract_app() if fastapi_app is None else fastapi_app
    approved_types = (Route, WebSocketRoute, Mount)
    return {
        f"{type(route_context.original_route).__module__}." f"{type(route_context.original_route).__qualname__}"
        for route_context in iter_route_contexts(app.routes)
        if not isinstance(route_context.original_route, approved_types)
    }


def find_openapi_surface_failures(
    openapi: dict[str, object] | None = None,
) -> list[str]:
    """查找 OpenAPI 与工作台接口契约的路由差异。

    参数:
        openapi（dict[str, object] | None）表示可注入的 OpenAPI 文档；为空时读取当前应用。

    返回:
        list[str]: 缺失或额外路由的脱敏描述；完全一致时为空列表。
    """

    expected_routes = expected_openapi_routes()
    actual_routes = actual_openapi_routes(openapi)
    failures: list[str] = []
    missing_routes = sorted(expected_routes - actual_routes)
    unexpected_routes = sorted(actual_routes - expected_routes)
    if missing_routes:
        failures.append("OpenAPI 缺少公开路由: " + ", ".join(f"{method} {path}" for method, path in missing_routes))
    if unexpected_routes:
        failures.append(
            "OpenAPI 存在未登记公开路由: " + ", ".join(f"{method} {path}" for method, path in unexpected_routes)
        )
    return failures


def find_registered_api_surface_failures(
    fastapi_app: FastAPI | None = None,
) -> list[str]:
    """查找 FastAPI/Starlette 实际注册路由与工作台接口契约的差异。

    参数:
        fastapi_app（FastAPI | None）表示可注入的应用实例；为空时读取当前应用。

    返回:
        list[str]: 重复、缺失、隐藏或额外路由的脱敏描述；完全一致时为空列表。
    """

    expected_routes = expected_openapi_routes() | {
        ("GET", BUSINESS_WORKBENCH_UI_PATH),
        ("GET", BUSINESS_WORKBENCH_OPENAPI_PATH),
        ("HEAD", BUSINESS_WORKBENCH_OPENAPI_PATH),
    }
    registered_entries = _registered_api_route_entries(fastapi_app)
    actual_routes = set(registered_entries)
    failures: list[str] = []
    duplicated_routes = sorted(route for route, count in Counter(registered_entries).items() if count > 1)
    if duplicated_routes:
        failures.append(
            "FastAPI 运行时存在重复 API 路由: " + ", ".join(f"{method} {path}" for method, path in duplicated_routes)
        )
    missing_routes = sorted(expected_routes - actual_routes)
    unexpected_routes = sorted(actual_routes - expected_routes)
    if missing_routes:
        failures.append(
            "FastAPI 运行时缺少公开 API 路由: " + ", ".join(f"{method} {path}" for method, path in missing_routes)
        )
    if unexpected_routes:
        failures.append(
            "FastAPI 运行时存在未登记 API 路由: " + ", ".join(f"{method} {path}" for method, path in unexpected_routes)
        )
    return failures


def find_registered_api_mount_failures(fastapi_app: FastAPI | None = None) -> list[str]:
    """查找可绕过普通 route/OpenAPI 枚举的 Mount 或未知路由容器。

    参数:
        fastapi_app（FastAPI | None）表示可注入的应用实例；为空时读取当前应用。

    返回:
        list[str]: Mount path 或未知容器类型的脱敏描述；不存在旁路时为空列表。
    """

    app = _create_current_contract_app() if fastapi_app is None else fastapi_app
    failures: list[str] = []
    mounts = [
        (route.path, route.original_route.app)
        for route in iter_route_contexts(app.routes)
        if isinstance(route.original_route, Mount)
    ]
    if (
        len(mounts) != 1 or mounts[0][0] != BUSINESS_WORKBENCH_ASSETS_PATH
        or type(mounts[0][1]) is not StaticFiles
        or mounts[0][1].follow_symlink or mounts[0][1].html
    ):
        failures.append("FastAPI 运行时只允许工作台的单个静态资源挂载，禁止子应用、HTML 回退和链接穿透")
    unapproved_types = sorted(_unapproved_registered_route_container_types(app))
    if unapproved_types:
        failures.append("FastAPI 运行时存在门禁无法解释的路由容器类型: " + ", ".join(unapproved_types))
    return failures


def _matching_forbidden_route_reason(path: str, policy: PublicSurfacePolicy) -> str | None:
    """查找运行时路由模板是否命中 policy 禁止公开前缀。

    参数:
        path（str）表示待检查的实际或参数化 URL path。
        policy（PublicSurfacePolicy）表示禁止公开前缀的唯一意图策略。

    返回:
        str | None: 直接命中或参数化模板可覆盖禁止前缀时返回原因引用；未命中时返回 ``None``。
    """

    automaton = _route_template_automaton(path)
    for item in policy.forbidden_http_route_prefixes:
        if _route_automaton_intersects_prefix(automaton, item.path_prefix):
            return item.reason
    return None


def find_forbidden_http_route_failures(
    policy: PublicSurfacePolicy,
    openapi: dict[str, object] | None = None,
) -> list[str]:
    """查找 OpenAPI 中命中禁止前缀的路由。

    参数:
        policy（PublicSurfacePolicy）表示禁止公开前缀的唯一意图策略。
        openapi（dict[str, object] | None）表示可注入的 OpenAPI 文档；为空时读取当前应用。

    返回:
        list[str]: 每个违规 method/path 与稳定原因引用；未发现时为空列表。
    """

    failures: list[str] = []
    for method, path in sorted(actual_openapi_routes(openapi)):
        forbidden_reason = _matching_forbidden_route_reason(path, policy)
        if forbidden_reason is not None:
            failures.append(f"OpenAPI 暴露禁止公开路由: {method} {path} ({forbidden_reason})")
    return failures


def find_forbidden_registered_api_route_failures(
    policy: PublicSurfacePolicy,
    fastapi_app: FastAPI | None = None,
) -> list[str]:
    """查找实际注册闭包中命中禁止前缀的 HTTP 或 WebSocket 路由。

    参数:
        policy（PublicSurfacePolicy）表示禁止公开前缀与受控路由面的唯一意图策略。
        fastapi_app（FastAPI | None）表示可注入的应用实例；为空时读取当前应用。

    返回:
        list[str]: 每个违规 method/path 与稳定原因引用；未发现时为空列表。
    """

    failures: list[str] = []
    for method, path in sorted(actual_registered_api_routes(fastapi_app)):
        forbidden_reason = _matching_forbidden_route_reason(path, policy)
        if forbidden_reason is not None:
            failures.append(f"FastAPI 运行时注册禁止公开路由: {method} {path} ({forbidden_reason})")
    return failures


def find_policy_operation_relation_failures(
    policy: PublicSurfacePolicy,
) -> list[str]:
    """检查工作台接口契约是否完整落在网关前缀内且避开禁止前缀。

    参数:
        policy（PublicSurfacePolicy）表示独立维护的网关和禁止前缀策略。

    返回:
        list[str]: 未被网关覆盖或命中禁止前缀的目录操作；关系闭合时为空列表。
    """

    failures: list[str] = []
    for method, path in sorted(expected_openapi_routes()):
        forbidden_reason = _matching_forbidden_route_reason(path, policy)
        if forbidden_reason is not None:
            failures.append(f"工作台接口契约命中禁止公开前缀: {method} {path} " f"({forbidden_reason})")
        if not any(
            path_matches_policy_pattern(path, pattern) for pattern in policy.gateway_proxy_prefixes.all_patterns
        ):
            failures.append(f"工作台接口契约未被网关反代前缀覆盖: {method} {path}")
    return failures


def find_public_surface_failures(policy: PublicSurfacePolicy) -> list[str]:
    """在同一契约应用上汇总 policy、OpenAPI 与 FastAPI/Starlette 实际闭包差异。

    参数:
        policy（PublicSurfacePolicy）表示本轮检查共用的不可变公开面意图快照。

    返回:
        list[str]: 所有后端公开面失败描述；Caddy adapt 语义由独立检查器基于同一 policy 汇总。
    """

    failures: list[str] = []
    failures.extend(find_policy_operation_relation_failures(policy))
    app = _create_current_contract_app()
    openapi = app.openapi()
    failures.extend(find_openapi_surface_failures(openapi))
    failures.extend(find_registered_api_surface_failures(app))
    failures.extend(find_forbidden_http_route_failures(policy, openapi))
    failures.extend(find_forbidden_registered_api_route_failures(policy, app))
    failures.extend(find_registered_api_mount_failures(app))
    return failures


def main() -> int:
    """执行公开面 policy、OpenAPI 与后端注册闭包门禁。

    返回:
        int: 策略、OpenAPI 与注册路由闭合时返回 ``0``；输入、应用装配或路由校验失败时返回 ``1``。
    """

    try:
        policy = load_public_surface_policy()
        failures = find_public_surface_failures(policy)
    except (OSError, ValueError) as exc:
        print_fail("公开面策略")
        print_detail(str(exc))
        return 1
    if failures:
        print_fail("公开面门禁")
        for failure in failures:
            print_detail(failure)
        return 1
    print_pass("公开面门禁")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
