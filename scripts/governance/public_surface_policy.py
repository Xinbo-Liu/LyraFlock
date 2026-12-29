"""Caddy 反代前缀与禁止公开前缀策略的无框架严格加载边界。

工作台路径由传输常量约束。反向代理与应用分别验证匹配规则及实际注册的路由。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from business_workbench.transport import BUSINESS_WORKBENCH_API_ROOT, BUSINESS_WORKBENCH_ASSETS_PATH
from scripts.common.repository_files import read_validated_candidate_text
from scripts.common.repository_layout import PUBLIC_SURFACE_POLICY_PATH

_ROOT_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "gateway_proxy_prefixes",
        "forbidden_http_route_prefixes",
    }
)
_GATEWAY_PROXY_PREFIX_FIELDS: Final[frozenset[str]] = frozenset({"assets", "api"})
_FORBIDDEN_PREFIX_FIELDS: Final[frozenset[str]] = frozenset({"path_prefix", "reason"})
_SAFE_REFERENCE_PATTERN: Final[re.Pattern[str]] = re.compile(r"[a-z][a-z0-9_]{0,127}")


@dataclass(frozen=True, slots=True)
class GatewayProxyPrefixes:
    """描述工作台同源 API 与静态资源子树。"""

    assets: str
    api: str

    @property
    def all_patterns(self) -> tuple[str, str, str, str]:
        """按 Caddy 实际登记顺序投影页面、资源和 API 路由。"""
        return "/", f"{self.assets}/*", self.api, f"{self.api}/*"


@dataclass(frozen=True, slots=True)
class ForbiddenHttpRoutePrefixPolicy:
    """描述不得出现在后端公开路由闭包中的 URL 前缀。

    字段:
        path_prefix（str）表示禁止公开的规范 URL 前缀。
        reason（str）表示脱敏、稳定的策略原因引用。
    """

    path_prefix: str
    reason: str


@dataclass(frozen=True, slots=True)
class PublicSurfacePolicy:
    """保存公开面意图策略的不可变类型化快照。

    字段:
        gateway_proxy_prefixes（GatewayProxyPrefixes）表示 Caddy 两类反代前缀。
        forbidden_http_route_prefixes（tuple[ForbiddenHttpRoutePrefixPolicy, ...]）表示后端禁止公开前缀。
    """

    gateway_proxy_prefixes: GatewayProxyPrefixes
    forbidden_http_route_prefixes: tuple[ForbiddenHttpRoutePrefixPolicy, ...]


def _strict_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """把 JSON object pairs 转为字典并拒绝重复键。

    参数:
        pairs（list[tuple[str, object]]）表示 JSON decoder 为当前 object 保留顺序产出的键值对。

    返回:
        dict[str, object]: 所有键唯一时返回保持原声明顺序的普通字典。

    异常:
        ValueError: 当前 object 出现任一重复键时抛出，避免标准 decoder 静默覆盖安全字段。
    """

    result: dict[str, object] = {}
    duplicate_keys: set[str] = set()
    for key, value in pairs:
        if key in result:
            duplicate_keys.add(key)
        result[key] = value
    if duplicate_keys:
        raise ValueError("公开面策略 JSON object 包含重复键: " + ", ".join(sorted(duplicate_keys)))
    return result


def path_matches_policy_pattern(path: str, pattern: str) -> bool:
    """判断 URL path 是否命中精确或末尾 ``/*`` 策略模式。

    参数:
        path（str）表示待判断的规范 URL path。
        pattern（str）表示精确路径或只在末尾使用 ``/*`` 的 matcher 模式。

    返回:
        bool: 精确相等，或 path 位于通配前缀自身及其子路径下时返回 ``True``。
    """

    if not pattern.endswith("/*"):
        return path == pattern
    prefix = pattern[:-2].rstrip("/") or "/"
    return path == prefix or path.startswith(prefix.rstrip("/") + "/")


def _require_object(value: object, label: str) -> dict[str, object]:
    """把 JSON 节点严格收窄为字符串键 object。

    参数:
        value（object）表示待验证的 JSON 节点。
        label（str）表示错误消息中的脱敏结构位置。

    返回:
        dict[str, object]: 节点为字符串键 object 时返回浅复制。

    异常:
        ValueError: 节点不是 object 或含非字符串键时抛出。
    """

    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ValueError(f"{label} 必须是 JSON object")
    return dict(value)


def _reject_unknown_fields(raw: dict[str, object], allowed_fields: frozenset[str], label: str) -> None:
    """拒绝策略 object 中未声明的字段。

    参数:
        raw（dict[str, object]）表示已确认形状的策略 object。
        allowed_fields（frozenset[str]）表示当前结构允许出现的完整字段集合。
        label（str）表示错误消息中的脱敏结构位置。

    异常:
        ValueError: 发现任一未知字段时抛出，避免拼写错误静默失效。
    """

    unknown_fields = sorted(set(raw) - allowed_fields)
    if unknown_fields:
        raise ValueError(f"{label} 包含未知字段: {', '.join(unknown_fields)}")
    missing_fields = sorted(allowed_fields - set(raw))
    if missing_fields:
        raise ValueError(f"{label} 缺少必需字段: {', '.join(missing_fields)}")


def _require_text(raw: dict[str, object], field_name: str, label: str) -> str:
    """读取不含首尾空白的非空策略文本。

    参数:
        raw（dict[str, object]）表示字段所属的策略 object。
        field_name（str）表示需要读取的字段名。
        label（str）表示错误消息中的脱敏结构位置。

    返回:
        str: 保持原文的非空文本；加载阶段不自动改写策略意图。

    异常:
        ValueError: 字段不是字符串、为空或含首尾空白时抛出。
    """

    value = raw.get(field_name)
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{label}.{field_name} 必须是无首尾空白的非空字符串")
    return value


def _require_safe_reference(raw: dict[str, object], field_name: str, label: str) -> str:
    """读取只含小写字母、数字和下划线的稳定策略引用。

    参数:
        raw（dict[str, object]）表示字段所属的策略 object。
        field_name（str）表示需要读取的用途或原因字段名。
        label（str）表示错误消息中的脱敏结构位置。

    返回:
        str: 以小写字母开头、最长 128 字符的安全引用。

    异常:
        ValueError: 字段为空、含 URL/控制字符/大写字母/其他符号，或超过长度上限时抛出。

    安全:
        策略元数据只承载稳定引用，禁止借用途或原因字段夹带地址、凭据或自由说明文本。
    """

    value = _require_text(raw, field_name, label)
    if _SAFE_REFERENCE_PATTERN.fullmatch(value) is None:
        raise ValueError(f"{label}.{field_name} 必须是以小写字母开头、最长 128 字符且只含 a-z、0-9、_ 的安全引用")
    return value


def _require_array(
    raw: dict[str, object],
    field_name: str,
    label: str,
) -> list[object]:
    """读取策略中的非空 JSON array。

    参数:
        raw（dict[str, object]）表示字段所属的策略 object。
        field_name（str）表示需要读取的数组字段名。
        label（str）表示错误消息中的脱敏结构位置。
    返回:
        list[object]: 保持声明顺序的数组浅复制。

    异常:
        ValueError: 字段不是数组或为空时抛出。
    """

    value = raw.get(field_name)
    if not isinstance(value, list):
        raise ValueError(f"{label}.{field_name} 必须是数组")
    if not value:
        raise ValueError(f"{label}.{field_name} 必须是非空数组")
    return list(value)


def _validate_url_path(path: str, label: str) -> str:
    """校验策略 URL path 的基础形状。

    参数:
        path（str）表示待验证的 URL path。
        label（str）表示错误消息中的脱敏字段位置。

    返回:
        str: 通过绝对路径、点段、查询片段和通配检查的原始 path。

    异常:
        ValueError: path 不是规范绝对 URL path，或使用不受支持通配形式时抛出。
    """

    if (
        not path.startswith("/")
        or "\\" in path
        or "?" in path
        or "#" in path
        or "//" in path
        or any(character.isspace() for character in path)
        or any(ord(character) < 32 or ord(character) == 127 for character in path)
    ):
        raise ValueError(f"{label} 必须是无空白、控制字符、重复斜杠、query、fragment 和反斜杠的绝对 URL path")
    if any(part in {".", ".."} for part in path.split("/")):
        raise ValueError(f"{label} 不得包含点段")
    if "*" in path:
        raise ValueError(f"{label} 不得包含通配符")
    return path


def _load_gateway_proxy_prefixes(raw: dict[str, object]) -> GatewayProxyPrefixes:
    """解析 Caddy 工作台静态目录和 API 前缀。

    参数:
        raw（dict[str, object]）表示完整策略根 object。

    返回:
        GatewayProxyPrefixes: 两个互不覆盖的规范 URL 前缀。

    异常:
        ValueError: object 缺字段、含未知字段、路径非法或两个前缀相互覆盖时抛出。
    """

    prefix_object = _require_object(
        raw.get("gateway_proxy_prefixes"),
        "gateway_proxy_prefixes",
    )
    _reject_unknown_fields(
        prefix_object,
        _GATEWAY_PROXY_PREFIX_FIELDS,
        "gateway_proxy_prefixes",
    )
    prefixes = GatewayProxyPrefixes(
        assets=_validate_url_path(
            _require_text(prefix_object, "assets", "gateway_proxy_prefixes"),
            "gateway_proxy_prefixes.assets",
        ),
        api=_validate_url_path(
            _require_text(prefix_object, "api", "gateway_proxy_prefixes"),
            "gateway_proxy_prefixes.api",
        ),
    )
    if prefixes.api != BUSINESS_WORKBENCH_API_ROOT or prefixes.assets != BUSINESS_WORKBENCH_ASSETS_PATH:
        raise ValueError("gateway_proxy_prefixes 必须与工作台实际 API 和静态目录一致")
    return prefixes


def _load_forbidden_prefixes(raw: dict[str, object]) -> tuple[ForbiddenHttpRoutePrefixPolicy, ...]:
    """解析后端禁止公开前缀并拒绝重复登记。

    参数:
        raw（dict[str, object]）表示完整策略根 object。

    返回:
        tuple[ForbiddenHttpRoutePrefixPolicy, ...]: 保持声明顺序的禁止前缀集合。

    异常:
        ValueError: 字段、路径或前缀唯一性不符合策略结构时抛出。
    """

    prefixes: list[ForbiddenHttpRoutePrefixPolicy] = []
    for index, item in enumerate(_require_array(raw, "forbidden_http_route_prefixes", "公开面策略")):
        label = f"forbidden_http_route_prefixes[{index}]"
        item_object = _require_object(item, label)
        _reject_unknown_fields(item_object, _FORBIDDEN_PREFIX_FIELDS, label)
        path_prefix = _validate_url_path(
            _require_text(item_object, "path_prefix", label),
            f"{label}.path_prefix",
        )
        if path_prefix != "/" and path_prefix.endswith("/"):
            raise ValueError(f"{label}.path_prefix 除根路径外不得以 / 结尾")
        prefixes.append(
            ForbiddenHttpRoutePrefixPolicy(
                path_prefix=path_prefix,
                reason=_require_safe_reference(item_object, "reason", label),
            )
        )
    values = [item.path_prefix for item in prefixes]
    if len(values) != len(set(values)):
        raise ValueError("forbidden_http_route_prefixes 不得重复登记 path_prefix")
    return tuple(prefixes)


def load_public_surface_policy(path: Path = PUBLIC_SURFACE_POLICY_PATH) -> PublicSurfacePolicy:
    """严格加载公开面 JSON 策略并返回不可变快照。

    参数:
        path（Path）表示公开面策略文件；默认读取仓库唯一规范路径。

    返回:
        PublicSurfacePolicy: 已完成未知字段、类型、路径和唯一性校验的不可变策略。

    异常:
        OSError: 策略文件无法读取时抛出。
        json.JSONDecodeError: 文件不是合法 JSON 时抛出。
        ValueError: 根结构、字段类型、路径规则或重复项不合法时抛出。

    副作用:
        只读取指定文件，不导入或创建应用，不读取环境变量，也不解析 Caddyfile。
    """

    raw = _require_object(
        json.loads(
            read_validated_candidate_text(path.parent, Path(path.name)),
            object_pairs_hook=_strict_json_object,
        ),
        "公开面策略",
    )
    _reject_unknown_fields(raw, _ROOT_FIELDS, "公开面策略")
    policy = PublicSurfacePolicy(
        gateway_proxy_prefixes=_load_gateway_proxy_prefixes(raw),
        forbidden_http_route_prefixes=_load_forbidden_prefixes(raw),
    )
    return policy
