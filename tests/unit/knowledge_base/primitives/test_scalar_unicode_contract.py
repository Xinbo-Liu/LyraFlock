"""验证规范 JSON 的 Unicode 标量边界、拒绝诊断与逐字节身份。"""

from __future__ import annotations

from collections import UserDict, UserList
from types import MappingProxyType

import pytest

from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    require_scalar_unicode_v1,
)


@pytest.mark.parametrize(
    "text",
    ("", "正文", "\x00\b\t\n\f\r", '"\\/', "\ud7ff", "\ue000", "\uffff", "\U00010000", "\U0010ffff"),
    ids=["empty", "han", "controls", "escapes", "before", "after", "bmp-end", "astral", "unicode-end"],
)
def test_scalar_unicode_accepts_every_representative_valid_boundary(text: str) -> None:
    """控制字符由 JSON 层转义，合法标量及非字符不应被代理项检查误拒。"""

    require_scalar_unicode_v1(text, field_name="正文")


@pytest.mark.parametrize(
    "surrogate",
    ("\ud800", "\udbff", "\udc00", "\udfff", "\ud800\udc00"),
    ids=["high-start", "high-end", "low-start", "low-end", "pair"],
)
@pytest.mark.parametrize("prefix", ("", "正文\n", "x" * 524_288), ids=["start", "middle", "long-prefix"])
def test_scalar_unicode_rejects_surrogates_at_each_position(surrogate: str, prefix: str) -> None:
    """完整输入中的代理码点始终使用原合同异常，不因前缀长度或成对出现而遗漏。"""

    with pytest.raises(KnowledgeContractError, match="^正文 不得包含孤立代理项$"):
        require_scalar_unicode_v1(prefix + surrogate + "尾部", field_name="正文")


@pytest.mark.parametrize("as_key", (False, True), ids=["value", "key"])
def test_canonical_json_rejects_surrogates_without_silent_replacement(as_key: bool) -> None:
    """JSON 对象键和值均不得通过替换字符绕过既有严格标量边界。"""

    document = {"\ud800": "正文"} if as_key else {"正文": "\ud800"}
    with pytest.raises(KnowledgeContractError, match="不得包含孤立代理项"):
        canonical_json_bytes_v1(document)


def test_canonical_json_keeps_utf16_key_order_and_minimal_escapes() -> None:
    """标量检查的实现方式不能改变补充平面键序、中文及控制字符的规范字节。"""

    document = {"\ue000": "正文", "\U00010000": "\n\x00", "a": '"\\/'}
    expected = '{"a":"\\"\\\\/","\U00010000":"\\n\\u0000","\ue000":"正文"}'
    assert canonical_json_bytes_v1(document) == expected.encode("utf-8")


def test_canonical_json_reads_builtin_and_protocol_containers_fresh() -> None:
    """内建容器和通用容器使用相同规范字节，每次编码仍读取当前嵌套值。"""
    builtin = {"a": 1}
    wrapped = {"a": 2}
    document = {
        "builtins": [builtin, (True, None)],
        "wrapped": UserDict({"rows": UserList([MappingProxyType(wrapped)])}),
    }
    assert canonical_json_bytes_v1(document) == (
        b'{"builtins":[{"a":1},[true,null]],"wrapped":{"rows":[{"a":2}]}}'
    )
    builtin["a"] = 4
    wrapped["a"] = 3
    assert canonical_json_bytes_v1(document) == (
        b'{"builtins":[{"a":4},[true,null]],"wrapped":{"rows":[{"a":3}]}}'
    )
