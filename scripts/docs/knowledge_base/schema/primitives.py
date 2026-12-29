"""提供知识库治理检查器的通用数据类型与无业务常量算法。

本模块负责严格 JSON 解码、RFC 6901 指针、稳定键序、摘要与 URL 等通用
语法；不负责决定候选组件、状态值、拒绝执行条件数量或任何批准参数。
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, NoReturn

from scripts.common.source_urls import parse_https_source


class KnowledgeContractError(ValueError):
    """表示知识库机器锁或文档合同未形成唯一、可验证的完整结果。"""


class KnowledgePackageError(ValueError):
    """表示知识库固定合同无法形成安全、完整且可复现的文件集。"""


@dataclass(frozen=True, slots=True)
class ContractOwnerRecord:
    """保存合同注册表的一行，并保留原文行号用于稳定诊断。"""

    contract_id: str
    protected_terms: tuple[str, ...]
    owner_anchors: tuple[str, ...]
    consumers: tuple[str, ...]
    machine_bindings: tuple[str, ...]
    line: int


_SURROGATE = re.compile(r"[\ud800-\udfff]")
_PLAIN_SHA256 = re.compile(r"[0-9a-f]{64}")
_PREFIXED_SHA256 = re.compile(r"sha256:[0-9a-f]{64}")
_STABLE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/+-]*")
_CONTRACT_ID = re.compile(r"KB-[A-Z0-9]+-[0-9]{3}")
_HAN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
_VERSION_RANGE_TOKEN = re.compile(r"latest|\|\||[*<>]", re.IGNORECASE)


def decode_json_object(payload: bytes, *, label: str) -> dict[str, Any]:
    """严格解码无 BOM、重复键、非有限数或孤立代理项的 UTF-8 JSON 对象。

    有限小数与整数保持各自 JSON 类型；解析器数值转换和递归限制统一转换为
    合同错误，不让不完整对象进入后续策略、引用与摘要检查。

    参数:
        payload（bytes）表示调用方从稳定输入取得的完整 JSON 原始字节。
        label（str）表示失败诊断中标识该输入的安全名称。

    返回:
        dict[str, Any]: 保持输入成员顺序且已确认顶层为对象的 JSON 值。
    """

    if payload.startswith(b"\xef\xbb\xbf"):
        raise KnowledgeContractError(f"{label} 禁止 UTF-8 BOM")
    try:
        source = payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise KnowledgeContractError(f"{label} 不是严格 UTF-8") from exc

    def collect(pairs: Sequence[tuple[str, Any]]) -> dict[str, Any]:
        """按输入顺序收集对象成员，并在第一次重复键处失败。"""

        result: dict[str, Any] = {}
        for key, value in pairs:
            if _SURROGATE.search(key) is not None:
                raise KnowledgeContractError(f"{label} 包含不可编码的 Unicode 对象键")
            if key in result:
                raise KnowledgeContractError(f"{label} 包含重复 JSON 键: {key}")
            result[key] = value
        return result

    def reject_constant(_text: str) -> NoReturn:
        """拒绝标准 JSON 不支持的 NaN 和正负 Infinity。"""

        raise KnowledgeContractError(f"{label} 包含非有限 JSON 数值")

    def finite_float(text: str) -> float:
        """保留有限浮点值，拒绝合法指数文本在运行类型中溢出为无穷。"""

        number = float(text)
        if not math.isfinite(number):
            raise KnowledgeContractError(f"{label} 的 JSON 数值超出有限浮点范围")
        return number

    try:
        value = json.loads(
            source,
            object_pairs_hook=collect,
            parse_constant=reject_constant,
            parse_float=finite_float,
        )
    except KnowledgeContractError:
        raise
    except json.JSONDecodeError as exc:
        raise KnowledgeContractError(f"{label} 不是合法 JSON: {exc.msg}") from exc
    except (ValueError, RecursionError) as exc:
        raise KnowledgeContractError(f"{label} 超过 JSON 解析器数值或嵌套限制") from exc
    if not isinstance(value, dict):
        raise KnowledgeContractError(f"{label} 顶层必须是 JSON 对象")
    pending: list[Any] = [value]
    while pending:
        node = pending.pop()
        if isinstance(node, str) and _SURROGATE.search(node) is not None:
            raise KnowledgeContractError(f"{label} 包含不可编码的 Unicode 字符串")
        if isinstance(node, dict):
            pending.extend(node.values())
        elif isinstance(node, list):
            pending.extend(node)
    return value


def encode_json_object(document: Mapping[str, Any]) -> bytes:
    """把 JSON 对象编码为仓库候选使用的稳定 UTF-8 展示字节。

    参数:
        document（Mapping[str, Any]）表示需要按仓库格式序列化的 JSON 对象。

    返回:
        bytes: 保留非 ASCII 字符、使用两空格缩进并以单个换行结尾的 UTF-8 字节。
    """

    try:
        return (json.dumps(document, ensure_ascii=False, allow_nan=False, indent=2) + "\n").encode("utf-8")
    except (ValueError, TypeError, RecursionError) as exc:
        raise KnowledgeContractError("JSON 对象不能编码为有限数值与 Unicode 标量组成的 UTF-8 字节") from exc


def require_mapping(value: Any, *, label: str) -> Mapping[str, Any]:
    """要求值是字符串键对象，并返回只读语义视图。

    参数:
        value（Any）表示需要收窄为 JSON 对象的未知节点。
        label（str）表示失败诊断中定位该节点的安全名称。

    返回:
        Mapping[str, Any]: 已确认全部键均为字符串的原对象视图。
    """

    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise KnowledgeContractError(f"{label} 必须是字符串键 JSON 对象")
    return value


def require_sequence(value: Any, *, label: str) -> Sequence[Any]:
    """要求值是 JSON 数组，拒绝把字符串误当序列。

    参数:
        value（Any）表示需要收窄为 JSON 数组的未知节点。
        label（str）表示失败诊断中定位该节点的安全名称。

    返回:
        Sequence[Any]: 已确认来自 JSON 数组的原顺序视图。
    """

    if not isinstance(value, list):
        raise KnowledgeContractError(f"{label} 必须是 JSON 数组")
    return value


def require_unique_strings(value: Any, *, label: str, allow_empty: bool = False) -> tuple[str, ...]:
    """读取无重复且保持声明顺序的字符串数组。

    参数:
        value（Any）表示待验证的 JSON 节点。
        label（str）表示失败诊断中的节点名称。
        allow_empty（bool）表示是否允许空数组；成员始终须为非空字符串。

    返回:
        tuple[str, ...]: 保持声明顺序的唯一字符串。
    """

    items = require_sequence(value, label=label)
    if (
        (not items and not allow_empty)
        or any(not isinstance(item, str) or not item for item in items)
        or len(items) != len(set(items))
    ):
        qualifier = "可为空" if allow_empty else "非空"
        raise KnowledgeContractError(f"{label} 必须是{qualifier}、无重复字符串数组")
    return tuple(items)


def require_unique_string_set(value: Any, *, label: str) -> frozenset[str]:
    """读取非空且无重复的字符串数组，保留成员原文。

    参数:
        value（Any）表示待验证的 JSON 节点。
        label（str）表示失败诊断中的节点名称。

    返回:
        frozenset[str]: 已确认成员均为非空字符串的唯一集合。
    """

    items = require_sequence(value, label=label)
    if not items or any(not isinstance(item, str) or not item for item in items) or len(items) != len(set(items)):
        raise KnowledgeContractError(f"{label} 必须是非空唯一字符串固定集合")
    return frozenset(items)


def require_positive_integer(value: Any, *, label: str) -> int:
    """读取拒绝布尔值的正 JSON 整数。

    参数:
        value（Any）表示待验证的 JSON 节点。
        label（str）表示失败诊断中的节点名称。

    返回:
        int: 已确认大于零且不含布尔语义的整数值。
    """

    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise KnowledgeContractError(f"{label} 必须是正 JSON 整数")
    return int(value)


def json_values_equal_exact_type(actual: Any, expected: Any) -> bool:
    """递归比较两个 JSON 值，并拒绝 Python 的跨类型数值相等。

    Python 会把 ``True`` 与 ``1``、``300`` 与 ``300.0`` 判为相等；机器锁
    必须同时固定 JSON 值和 JSON 类型。对象与数组继续递归比较，确保深层
    字段也不能利用这种相等语义绕过校验。

    参数:
        actual（Any）表示候选文档中的实际 JSON 节点。
        expected（Any）表示校验器拥有的冻结 JSON 节点。

    返回:
        bool: 两个节点的类型、容器成员和叶值均严格一致时为真。
    """

    if type(actual) is not type(expected):
        return False
    if isinstance(expected, dict):
        return actual.keys() == expected.keys() and all(
            json_values_equal_exact_type(actual[key], expected_value) for key, expected_value in expected.items()
        )
    if isinstance(expected, list):
        return len(actual) == len(expected) and all(
            json_values_equal_exact_type(actual_item, expected_item)
            for actual_item, expected_item in zip(actual, expected, strict=True)
        )
    return bool(actual == expected)


def json_difference_paths(left: Any, right: Any, *, pointer: str = "#") -> tuple[str, ...]:
    """返回两个 JSON 值之间类型敏感、顺序稳定的叶路径差异。

    对象键按 UTF-8 字节序比较，数组按下标比较；缺失成员、容器类型变化与
    叶值变化均定位到最窄 RFC 6901 指针。该函数只描述差异，不决定哪些差异
    可以被某个文档版本接受。

    参数:
        left（Any）表示被比较的基线 JSON 值。
        right（Any）表示被比较的目标 JSON 值。
        pointer（str）表示当前节点的 RFC 6901 指针。

    返回:
        tuple[str, ...]: 按稳定顺序排列的差异叶路径。
    """

    if type(left) is not type(right):
        return (pointer,)
    if isinstance(left, dict):
        differences: list[str] = []
        keys = sorted(set(left) | set(right), key=lambda item: str(item).encode("utf-8"))
        for key in keys:
            escaped = str(key).replace("~", "~0").replace("/", "~1")
            child_pointer = f"{pointer}/{escaped}"
            if key not in left or key not in right:
                differences.append(child_pointer)
                continue
            differences.extend(json_difference_paths(left[key], right[key], pointer=child_pointer))
        return tuple(differences)
    if isinstance(left, list):
        differences = []
        for index in range(max(len(left), len(right))):
            child_pointer = f"{pointer}/{index}"
            if index >= len(left) or index >= len(right):
                differences.append(child_pointer)
                continue
            differences.extend(json_difference_paths(left[index], right[index], pointer=child_pointer))
        return tuple(differences)
    return () if left == right else (pointer,)


def require_nonempty_string(value: Any, *, label: str) -> str:
    """要求值为去除首尾空白后仍非空的字符串。

    参数:
        value（Any）表示需要收窄为非空字符串的未知节点。
        label（str）表示失败诊断中定位该节点的安全名称。

    返回:
        str: 已确认无首尾空白且至少含一个字符的原字符串。
    """

    if not isinstance(value, str) or not value or value != value.strip():
        raise KnowledgeContractError(f"{label} 必须是无首尾空白的非空字符串")
    return value


def require_stable_id(value: Any, *, label: str) -> str:
    """要求值满足通用稳定机器标识语法。

    参数:
        value（Any）表示需要验证的候选机器标识节点。
        label（str）表示失败诊断中定位该标识的安全名称。

    返回:
        str: 已通过稳定字符固定集合校验的机器标识。
    """

    text = require_nonempty_string(value, label=label)
    if _STABLE_ID.fullmatch(text) is None:
        raise KnowledgeContractError(f"{label} 不是稳定机器标识: {text}")
    return text


def require_contract_id(value: Any, *, label: str) -> str:
    """要求值满足知识库合同编号语法。

    参数:
        value（Any）表示需要验证的合同编号节点。
        label（str）表示失败诊断中定位该编号的安全名称。

    返回:
        str: 已符合知识库合同编号格式的原字符串。
    """

    text = require_nonempty_string(value, label=label)
    if _CONTRACT_ID.fullmatch(text) is None:
        raise KnowledgeContractError(f"{label} 不是合法合同编号: {text}")
    return text


def require_plain_sha256(value: Any, *, label: str) -> str:
    """要求值是无前缀小写 SHA-256 十六进制。

    参数:
        value（Any）表示需要验证的摘要节点。
        label（str）表示失败诊断中定位该摘要的安全名称。

    返回:
        str: 已确认由六十四位小写十六进制组成的摘要。
    """

    text = require_nonempty_string(value, label=label)
    if _PLAIN_SHA256.fullmatch(text) is None:
        raise KnowledgeContractError(f"{label} 必须是 64 位小写 SHA-256")
    return text


def require_prefixed_sha256(value: Any, *, label: str) -> str:
    """要求值是带 ``sha256:`` 前缀的小写摘要。

    参数:
        value（Any）表示需要验证的语义摘要节点。
        label（str）表示失败诊断中定位该摘要的安全名称。

    返回:
        str: 已确认前缀和六十四位小写十六进制正文的摘要。
    """

    text = require_nonempty_string(value, label=label)
    if _PREFIXED_SHA256.fullmatch(text) is None:
        raise KnowledgeContractError(f"{label} 必须是 sha256: 加 64 位小写摘要")
    return text


def require_exact_version(value: Any, *, label: str) -> str:
    """拒绝 latest、通配符和比较范围，保留候选自己拥有的精确版本字面量。

    参数:
        value（Any）表示需要验证为固定版本的未知节点。
        label（str）表示失败诊断中定位该版本的安全名称。

    返回:
        str: 未包含浮动选择或比较运算符的精确版本字面量。
    """

    text = require_nonempty_string(value, label=label)
    if (
        _VERSION_RANGE_TOKEN.search(text) is not None
        or text.startswith(("~", "^"))
        or any(token in text for token in ("!=", "=="))
    ):
        raise KnowledgeContractError(f"{label} 必须是精确版本，不得使用 latest、范围或通配符")
    return text


def require_http_url(value: Any, *, label: str) -> str:
    """要求来源 URL 使用含主机、无凭据的 HTTPS，显式端口须可用，空白与控制字符须编码。

    参数:
        value（Any）表示需要验证的官方来源 URL 节点。
        label（str）表示失败诊断中定位该 URL 的安全名称。

    返回:
        str: 已确认使用 HTTPS、具有主机且不嵌入凭据的 URL。
    """

    text = require_nonempty_string(value, label=label)
    if parse_https_source(text) is None:
        raise KnowledgeContractError(f"{label} 必须是无凭据 HTTPS URL")
    return text


def contains_han(value: str) -> bool:
    """判断字符串是否含中文汉字，供 Markdown 中文表头识别使用。

    参数:
        value（str）表示待识别的可见表头文本。

    返回:
        bool: 至少发现一个中文汉字时为真，否则为假。
    """

    return _HAN.search(value) is not None


def require_utf8_sorted_keys(mapping: Mapping[str, Any], *, label: str) -> None:
    """要求对象键按 UTF-8 字节严格升序，避免 Python 复制批准顺序。

    参数:
        mapping（Mapping[str, Any]）表示需要验证登记顺序的字符串键对象。
        label（str）表示失败诊断中定位该对象的安全名称。
    """

    keys = list(mapping)
    expected = sorted(keys, key=lambda item: item.encode("utf-8"))
    if keys != expected:
        raise KnowledgeContractError(f"{label} 的键未按 UTF-8 字节升序")
    if len(keys) != len(set(keys)):
        raise KnowledgeContractError(f"{label} 包含重复键")


def iter_nodes(value: Any, *, pointer: str = "#") -> Iterator[tuple[str, Any]]:
    """按文档顺序遍历全部 JSON 节点并给出对应 RFC 6901 指针。

    原生字符串叶子直接产出，其他类型与子类递归遍历。返回原节点对象，
    访问容器时读取其当前内容，并按 RFC 6901 转义指针。

    参数:
        value（Any）表示当前遍历根的任意 JSON 节点。
        pointer（str）表示该遍历根在原文档中的 RFC 6901 指针。

    产出:
        tuple[str, Any]: 依次给出每个节点的稳定指针与原始值。
    """

    yield pointer, value
    if isinstance(value, dict):
        for key, child in value.items():
            escaped = key.replace("~", "~0").replace("/", "~1")
            child_pointer = f"{pointer}/{escaped}"
            if type(child) is str:
                yield child_pointer, child
            else:
                yield from iter_nodes(child, pointer=child_pointer)
    elif isinstance(value, list):
        for index, child in enumerate(value):
            child_pointer = f"{pointer}/{index}"
            if type(child) is str:
                yield child_pointer, child
            else:
                yield from iter_nodes(child, pointer=child_pointer)


def resolve_json_pointer(document: Any, pointer: str, *, label: str = "JSON Pointer") -> Any:
    """解析同一文档内 RFC 6901 指针，并拒绝非法转义、数组越界和缺失键。

    参数:
        document（Any）表示指针解析所针对的完整 JSON 文档。
        pointer（str）表示以井号开头的同文档 RFC 6901 指针。
        label（str）表示失败诊断中区分该指针用途的安全名称。

    返回:
        Any: 指针唯一命中的原始 JSON 节点。
    """

    if pointer == "#":
        return document
    if not pointer.startswith("#/"):
        raise KnowledgeContractError(f"{label} 必须是同文件 RFC 6901 指针: {pointer}")
    current = document
    for raw_segment in pointer[2:].split("/"):
        if re.search(r"~(?:[^01]|$)", raw_segment):
            raise KnowledgeContractError(f"{label} 含非法 RFC 6901 转义: {pointer}")
        segment = raw_segment.replace("~1", "/").replace("~0", "~")
        if isinstance(current, dict):
            if segment not in current:
                raise KnowledgeContractError(f"{label} 指向不存在的键: {pointer}")
            current = current[segment]
            continue
        if isinstance(current, list):
            # RFC 6901 数组下标只允许 ASCII 十进制且不能带前导零；对象键不受此规则影响。
            if not segment.isascii() or not segment.isdecimal() or (len(segment) > 1 and segment[0] == "0"):
                raise KnowledgeContractError(f"{label} 数组下标格式非法: {pointer}")
            # 先按真实数组容量约束位数，避免对明显越界的长输入执行整数转换。
            maximum = len(current) - 1
            if maximum < 0 or len(segment) > len(str(maximum)):
                raise KnowledgeContractError(f"{label} 数组下标越界: {pointer}")
            index = int(segment)
            if index > maximum:
                raise KnowledgeContractError(f"{label} 数组下标越界: {pointer}")
            current = current[index]
            continue
        raise KnowledgeContractError(f"{label} 穿越了非容器节点: {pointer}")
    return current


def has_numeric_identity_segment(pointer: str) -> bool:
    """判断指针是否用数组序号承担机器身份，稳定注册引用不得如此。

    参数:
        pointer（str）表示需要检查稳定性的同文档 JSON 指针。

    返回:
        bool: 任一指针段仅由十进制数字组成时为真，否则为假。
    """

    if not pointer.startswith("#/"):
        return False
    return any(segment.isdecimal() for segment in pointer[2:].split("/"))
