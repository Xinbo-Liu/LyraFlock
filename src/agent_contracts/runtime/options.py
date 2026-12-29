"""可替换运行实现使用的非敏感扩展参数值对象。

模型提供方的公共配置只包含稳定共性字段；具体实现需要的 region、project、queue、socket 或协议版本等
非敏感参数通过本不可变对象传入 profile compiler。环境读取仍只
发生在应用 Settings，注册项声明 key 闭集并由注册表在 compiler 前统一拒绝未知或敏感语义 key，不能把
扩展参数当作无校验透传字典或 Secret 旁路。
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import Final

_OPTION_KEY_PATTERN: Final[re.Pattern[str]] = re.compile(r"[a-z][a-z0-9_]{0,63}")
_IMPLEMENTATION_REF_PATTERN: Final[re.Pattern[str]] = re.compile(r"[a-z][a-z0-9_]{0,127}")
_MAX_OPTION_COUNT: Final[int] = 32
_MAX_OPTION_VALUE_LENGTH: Final[int] = 1_024
_SENSITIVE_OPTION_TOKENS: Final[frozenset[str]] = frozenset(
    {
        "apikey",
        "auth",
        "authorization",
        "bearer",
        "cookie",
        "credential",
        "passwd",
        "password",
        "secret",
        "session",
        "signature",
        "token",
    }
)
_SENSITIVE_OPTION_TOKEN_SEQUENCES: Final[frozenset[tuple[str, ...]]] = frozenset(
    {
        ("access", "key"),
        ("api", "key"),
        ("client", "secret"),
        ("private", "key"),
    }
)
_SENSITIVE_COMPACT_KEY_EDGES: Final[frozenset[str]] = frozenset(
    {
        "accesskey",
        "apikey",
        "auth",
        "authorization",
        "bearer",
        "clientsecret",
        "cookie",
        "credential",
        "password",
        "passwd",
        "privatekey",
        "secret",
        "session",
        "signature",
        "token",
    }
)


@dataclass(frozen=True, slots=True)
class ImplementationOptions(Mapping[str, str]):
    """一组已规范化、不可变且顺序稳定的实现专属非敏感参数。

    字段:
        _items（tuple[tuple[str, str], ...]）表示按 key 排序的不可变键值对；字段不参与 ``repr``，避免
            诊断或异常无意回显部署目标。调用方只能通过 ``Mapping`` 只读接口访问。

    安全边界:
        本对象不是 Secret 通道。凭证只能使用独立私密文件和强类型凭证对象；Settings 诊断原样展示这些
        非 Secret 参数。敏感语义 key 的词法拒绝仅是纵深防御，不能证明任意 value 天然非敏感；组合根
        不得从 Secret 来源构造本对象，注册项还必须通过 :meth:`require_known_keys` 拒绝未知参数。
    """

    _items: tuple[tuple[str, str], ...] = field(default=(), repr=False)

    def __post_init__(self) -> None:
        """校验数量、key、value、排序和去重不变量。

        异常:
            ValueError: 参数不是至多 32 项的不可变二元文本元组，key 不安全、涉及敏感语义、
                未严格排序或重复，或 value 为空、含控制字符/分号或超过 1024 字符时抛出。
        """

        if not isinstance(self._items, tuple) or len(self._items) > _MAX_OPTION_COUNT:
            raise ValueError("实现扩展参数必须是不超过 32 项的不可变元组")
        previous_key = ""
        for item in self._items:
            if not isinstance(item, tuple) or len(item) != 2:
                raise ValueError("实现扩展参数项必须是二元字符串元组")
            key, value = item
            if not isinstance(key, str) or _OPTION_KEY_PATTERN.fullmatch(key) is None:
                raise ValueError("实现扩展参数 key 必须是小写字母开头的安全 token")
            if _has_sensitive_option_key_semantics(key):
                raise ValueError("实现扩展参数 key 不得表达凭证或 Secret")
            if key <= previous_key:
                raise ValueError("实现扩展参数必须按 key 严格排序且不得重复")
            if (
                not isinstance(value, str)
                or not value
                or value != value.strip()
                or len(value) > _MAX_OPTION_VALUE_LENGTH
                or ";" in value
                or any(ord(character) < 32 or ord(character) == 127 for character in value)
            ):
                raise ValueError("实现扩展参数 value 必须非空、不含分号或控制字符且不超过 1024 字符")
            previous_key = key

    @classmethod
    def parse(cls, raw_value: object) -> ImplementationOptions:
        """把分号分隔文本或字符串 mapping 冻结为扩展参数。

        参数:
            raw_value（object）表示空值、``key=value;key2=value2`` 文本、字符串 mapping，或已经冻结的
                ``ImplementationOptions``。value 可包含 ``=``，但不得包含分号或控制字符。

        返回:
            ImplementationOptions: key 排序、去重且不可变的参数集合。

        异常:
            ValueError: 输入类型、分隔结构、key、value、重复项或数量不满足边界时抛出。
        """

        if isinstance(raw_value, cls):
            return raw_value
        if raw_value is None or raw_value == "":
            return cls()
        raw_items: list[tuple[object, object]]
        if isinstance(raw_value, str):
            raw_items = []
            for part in raw_value.split(";"):
                if not part or "=" not in part:
                    raise ValueError("实现扩展参数必须使用 key=value 并以分号分隔")
                key, value = part.split("=", 1)
                raw_items.append((key.strip(), value.strip()))
        elif isinstance(raw_value, Mapping):
            raw_items = list(raw_value.items())
        else:
            raise ValueError("实现扩展参数必须是分号文本或字符串 mapping")
        normalized: dict[str, str] = {}
        for raw_key, raw_option_value in raw_items:
            if not isinstance(raw_key, str) or not isinstance(raw_option_value, str):
                raise ValueError("实现扩展参数只能包含字符串 key 和 value")
            key = raw_key.strip()
            value = raw_option_value.strip()
            if key in normalized:
                raise ValueError("实现扩展参数 key 不得重复")
            normalized[key] = value
        return cls(tuple(sorted(normalized.items())))

    def require_known_keys(self, allowed_keys: frozenset[str], *, implementation_ref: str) -> None:
        """拒绝具体实现未声明的扩展参数。

        参数:
            allowed_keys（frozenset[str]）表示当前 profile compiler 明确拥有语义的 key 闭集。
            implementation_ref（str）表示固定版本化实现引用，只用于稳定错误定位。

        异常:
            ValueError: allowlist 类型非法，或配置含任一未知 key 时抛出；异常不回显 value。
        """

        if not isinstance(allowed_keys, frozenset) or any(
            not isinstance(key, str)
            or _OPTION_KEY_PATTERN.fullmatch(key) is None
            or _has_sensitive_option_key_semantics(key)
            for key in allowed_keys
        ):
            raise ValueError("实现扩展参数 allowlist 非法")
        if not isinstance(implementation_ref, str) or _IMPLEMENTATION_REF_PATTERN.fullmatch(implementation_ref) is None:
            raise ValueError("实现扩展参数 implementation_ref 非法")
        unknown_keys = tuple(key for key in self if key not in allowed_keys)
        if unknown_keys:
            raise ValueError(f"{implementation_ref} 收到未声明的实现扩展参数: {', '.join(unknown_keys)}")

    def __getitem__(self, key: str) -> str:
        """读取规范化扩展参数中的指定值。

        参数:
            key（str）表示要在冻结参数集中精确匹配的参数名。

        返回:
            str: 与参数名关联的已验证文本值。

        异常:
            KeyError: 参数名不存在时遵守 ``Mapping`` 语义抛出。
        """

        for candidate_key, value in self._items:
            if candidate_key == key:
                return value
        raise KeyError(key)

    def __iter__(self) -> Iterator[str]:
        """返回按规范化顺序产出参数名的迭代器（Iterator[str]）。"""

        return (key for key, _value in self._items)

    def __len__(self) -> int:
        """返回冻结扩展参数的键值对数量（int）。"""

        return len(self._items)


def _has_sensitive_option_key_semantics(key: str) -> bool:
    """判断扩展参数名是否试图承载凭证或 Secret。

    参数:
        key（str）表示已通过小写 token 形状校验的参数名。

    返回:
        bool: 包含稳定敏感词或 ``api_key`` 等敏感词组时返回 ``True``。

    边界:
        仅按下划线分词，不扫描或记录 value；认证模式、cookie/session、token、密码、私钥和凭证值都
        必须走具体注册契约及独立 Secret 文件，不能借 options 传递。
    """

    tokens = tuple(key.split("_"))
    if any(token in _SENSITIVE_OPTION_TOKENS for token in tokens):
        return True
    if any(
        tokens[index : index + len(sequence)] == sequence
        for sequence in _SENSITIVE_OPTION_TOKEN_SEQUENCES
        for index in range(len(tokens) - len(sequence) + 1)
    ):
        return True
    compact_key = "".join(tokens)
    return any(
        compact_key.startswith(edge) or compact_key.endswith(edge)
        for edge in _SENSITIVE_COMPACT_KEY_EDGES
    )
