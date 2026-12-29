"""应用与知识库共享的规范 JSON、Unicode 和 UUID 原语；只依赖标准库。"""

from __future__ import annotations

import json
import re
import secrets
import time
import uuid
from collections.abc import Mapping, Sequence
from json.encoder import encode_basestring
from operator import itemgetter
from typing import Final, NoReturn

__all__ = [
    "KnowledgeContractError",
    "canonical_json_bytes_v1",
    "decode_canonical_json_object_v1",
    "decode_json_object_v1",
    "new_uuidv7_v1",
    "UUIDV7_SCHEMA_PATTERN",
    "require_uuidv7_v1",
    "require_scalar_unicode_v1",
]


_UTF16_SURROGATE_PATTERN: Final[re.Pattern[str]] = re.compile(r"[\ud800-\udfff]")
_CANONICAL_UUIDV7_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
)
UUIDV7_SCHEMA_PATTERN: Final = "^" + _CANONICAL_UUIDV7_PATTERN.pattern + "$"
_ASCII_OBJECT_KEY_SORT: Final = itemgetter(0)


class KnowledgeContractError(ValueError):
    """值不满足知识库冻结合同，不能进入所属领域或应用端口。"""


class KnowledgeReadUnavailable(KnowledgeContractError):
    """读取资源暂时不可用；与不允许重试的身份、绑定和完整性错误分开。"""

    def __init__(self, *, timed_out: bool = False) -> None:
        """只保存固定资源失败类别，不将驱动异常或连接信息交给应用层。"""
        self.timed_out = timed_out
        super().__init__("knowledge_read_scope_deadline_exhausted" if timed_out else "knowledge_read_scope_unavailable")


def new_uuidv7_v1() -> str:
    """用当前毫秒与密码学随机数生成不包含业务内容的 RFC 9562 引用。"""
    milliseconds = time.time_ns() // 1_000_000
    if not 0 <= milliseconds < (1 << 48):
        raise ValueError("knowledge_reference_clock_invalid")
    random = secrets.randbits(74)
    return str(uuid.UUID(int=(milliseconds << 80) | (7 << 76) | ((random >> 62) << 64)
                         | (2 << 62) | (random & ((1 << 62) - 1))))


def require_uuidv7_v1(value: object, *, field_name: str) -> str:
    """返回规范小写 UUIDv7 文本。

    参数:
        value（object）表示需要收窄为 UUIDv7 的未知领域值。
        field_name（str）表示失败诊断使用的稳定字段名称。

    返回:
        str: 与输入逐字一致的规范小写 UUIDv7 文本。
    """

    # 原生文本的正则校验覆盖大小写、分组、版本和变体；子类交由 UUID 解析。
    if type(value) is str and _CANONICAL_UUIDV7_PATTERN.fullmatch(value) is not None:
        return value
    if not isinstance(value, str):
        raise KnowledgeContractError(f"{field_name} 必须为 UUIDv7 文本")
    try:
        parsed = uuid.UUID(value)
    except (AttributeError, ValueError):
        raise KnowledgeContractError(f"{field_name} 必须为 UUIDv7 文本") from None
    if parsed.version != 7 or parsed.variant != uuid.RFC_4122 or str(parsed) != value:
        raise KnowledgeContractError(f"{field_name} 必须为规范小写 UUIDv7")
    return value


def canonical_json_bytes_v1(value: Mapping[str, object]) -> bytes:
    """按 RFC 8785 规范化知识库内部固定类型值并返回 UTF-8 字节。

    参数:
        value（Mapping[str, object]）表示由知识库内部固定值域构成的字符串键对象。

    返回:
        bytes: 按 RFC 8785 键序和最小转义形成的 UTF-8 JSON 字节。
    """

    try:
        return _canonical_json_bytes(value)
    except RecursionError as error:
        raise KnowledgeContractError("规范 JSON 嵌套超过可处理深度") from error


def decode_json_object_v1(raw: bytes, *, field_name: str) -> Mapping[str, object]:
    """严格解码 UTF-8 JSON 对象，拒绝重复键、BOM、浮点数和非有限数。

    本入口只验证 JSON 语法与整数类型；安全整数范围和 Unicode 标量约束由
    规范编码入口核对。解释器的整数转换与递归限额统一映射为合同错误。

    参数:
        raw（bytes）表示来自跨进程或持久化边界的完整 JSON 字节。
        field_name（str）表示失败诊断使用的稳定输入名称。

    返回:
        Mapping[str, object]: 字符串键的已解码对象；根对象为新字典，嵌套容器仍可变。
    """

    if not isinstance(raw, bytes):
        raise KnowledgeContractError(f"{field_name} 必须是不可变字节")
    if raw.startswith(b"\xef\xbb\xbf"):
        raise KnowledgeContractError(f"{field_name} 不得包含 UTF-8 BOM")
    try:
        text = raw.decode("utf-8", errors="strict")
        decoded: object = json.loads(
            text,
            object_pairs_hook=lambda pairs: _decode_unique_object(pairs, field_name=field_name),
            parse_float=lambda _value: _reject_json_number(field_name=field_name),
            parse_constant=lambda _value: _reject_json_number(field_name=field_name),
        )
    except KnowledgeContractError:
        raise
    except (ValueError, RecursionError) as error:
        raise KnowledgeContractError(f"{field_name} 不是严格 UTF-8 JSON 对象") from error
    if not isinstance(decoded, Mapping):
        raise KnowledgeContractError(f"{field_name} 必须是 JSON 对象")
    for key in decoded:
        if not isinstance(key, str):
            raise KnowledgeContractError(f"{field_name} 必须是 JSON 对象")
    # object_pairs_hook 已创建新 dict；原生字典直接返回，其他映射复制为字典。
    return decoded if type(decoded) is dict else dict(decoded.items())


def decode_canonical_json_object_v1(raw: bytes, *, field_name: str) -> Mapping[str, object]:
    """严格解码一份原样 RFC 8785 对象，并拒绝任何等价但非规范的字节表示。

    参数:
        raw（bytes）表示必须已经采用规范编码的完整 JSON 对象字节。
        field_name（str）表示失败诊断使用的稳定输入名称。

    返回:
        Mapping[str, object]: 重新编码后与输入逐字一致的字符串键 JSON 对象。
    """

    document = decode_json_object_v1(raw, field_name=field_name)
    if canonical_json_bytes_v1(document) != raw:
        raise KnowledgeContractError(f"{field_name} 不是原样 RFC 8785 规范字节")
    return document


def _decode_unique_object(
    pairs: list[tuple[str, object]],
    *,
    field_name: str,
) -> dict[str, object]:
    """在 JSON 解码阶段拒绝重复键，避免后写值覆盖合同身份。"""

    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise KnowledgeContractError(f"{field_name} 包含重复键")
        result[key] = value
    return result


def _reject_json_number(*, field_name: str) -> NoReturn:
    """拒绝浮点数和非有限数；整数的安全范围由规范编码入口核对。"""

    raise KnowledgeContractError(f"{field_name} 包含不允许的浮点数或非有限数")


def _canonical_json_bytes(value: object) -> bytes:
    """规范化本模块自产生的冻结 JSON 值，不提供通用外部 JSON 入口。"""

    return _canonical_json_text(value).encode("utf-8")


def _canonical_json_text(value: object) -> str:
    """按 RFC 8785 键序与最小转义递归编码受限值域。"""

    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, str):
        # 字符串进入 JSON 转义前检查 Unicode 标量；ASCII 文本不含代理码点。
        if not str.isascii(value) and _UTF16_SURROGATE_PATTERN.search(value) is not None:
            raise KnowledgeContractError("canonical JSON string 不得包含孤立代理项")
        return encode_basestring(value)
    if type(value) is int:
        if not -(1 << 53) + 1 <= value <= (1 << 53) - 1:
            raise KnowledgeContractError("规范 JSON 数字超出安全整数范围")
        return str(value)
    # 精确内建容器直接分派，子类及其他实现按 Mapping/Sequence 协议识别；每次校验完整内容。
    if type(value) is dict or isinstance(value, Mapping):
        entries: list[tuple[str, object]] = []
        ascii_exact_keys = True
        for key, nested in value.items():
            if not isinstance(key, str):
                raise KnowledgeContractError("规范 JSON 对象键必须是字符串")
            key_is_ascii = str.isascii(key)
            if type(key) is not str or not key_is_ascii:
                ascii_exact_keys = False
            if not key_is_ascii and _UTF16_SURROGATE_PATTERN.search(key) is not None:
                raise KnowledgeContractError("canonical JSON key 不得包含孤立代理项")
            entries.append((key, nested))
        if ascii_exact_keys:
            entries.sort(key=_ASCII_OBJECT_KEY_SORT)
        else:
            entries.sort(key=lambda item: item[0].encode("utf-16-be", "surrogatepass"))
        return (
            "{"
            + ",".join([
                f"{encode_basestring(key)}:{_canonical_json_text(nested)}"
                for key, nested in entries
            ])
            + "}"
        )
    if type(value) is list or type(value) is tuple or (
        isinstance(value, Sequence) and not isinstance(value, bytes | bytearray | memoryview)
    ):
        return "[" + ",".join([_canonical_json_text(item) for item in value]) + "]"
    raise KnowledgeContractError("规范请求包含冻结值域以外的类型")


def require_scalar_unicode_v1(value: str, *, field_name: str) -> None:
    """拒绝 RFC 8785 不接受的 UTF-16 代理码点，不改写输入文本。

    ASCII 文本不含代理码点；其他文本按代理码点区间检查。代理码点即使成对出现也拒绝，
    不合并或改写；规范 JSON 编码器负责键序、转义及字节身份。

    参数:
        value（str）表示需要进入规范 JSON 身份的 Unicode 文本。
        field_name（str）表示失败诊断使用的稳定字段名称。
    """

    if not str.isascii(value) and _UTF16_SURROGATE_PATTERN.search(value) is not None:
        raise KnowledgeContractError(f"{field_name} 不得包含孤立代理项")
