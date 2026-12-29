"""验证通用 JSON、摘要、版本、URL 与 RFC 6901 原语的失败边界。"""

from __future__ import annotations

from collections.abc import Iterator
from typing import SupportsIndex

import pytest

from scripts.docs.knowledge_base.schema import primitives


@pytest.mark.parametrize(
    "payload",
    (
        b'\xef\xbb\xbf{"a":1}',
        b'{"a":1,"a":2}',
        b"[]",
    ),
)
def test_strict_json_rejects_bom_duplicate_keys_and_nonobject(payload: bytes) -> None:
    """候选入口不得让 BOM、重复键最后值或非对象顶层静默通过。"""

    with pytest.raises(primitives.KnowledgeContractError):
        primitives.decode_json_object(payload, label="fixture")


@pytest.mark.parametrize("value", ("latest", ">=1.2", "1.*", "^2.0"))
def test_exact_version_rejects_floating_or_range_values(value: str) -> None:
    """版本原语只判断精确性，不硬编码任何批准版本。"""

    with pytest.raises(primitives.KnowledgeContractError):
        primitives.require_exact_version(value, label="version")


def test_digest_and_https_url_formats_are_distinct() -> None:
    """无前缀文件摘要、带前缀 OCI 摘要和官方 URL 使用各自语法。"""

    plain = "a" * 64
    assert primitives.require_plain_sha256(plain, label="plain") == plain
    assert primitives.require_prefixed_sha256(f"sha256:{plain}", label="prefixed").endswith(plain)
    source = "https://example.invalid:8443/a%20b#artifact"
    assert primitives.require_http_url(source, label="url") == source
    for invalid in (
        "SHA256:" + plain, "http://example.invalid", "https://user@example.invalid", "https://:443", "https://[",
        "https://example.invalid:notes", "https://example.invalid:65536", "https://example.invalid:0",
        "https://exa mple.invalid/", "https://example.invalid/a\tb",
    ):
        with pytest.raises(primitives.KnowledgeContractError):
            if invalid.startswith("SHA"):
                primitives.require_prefixed_sha256(invalid, label="digest")
            else:
                primitives.require_http_url(invalid, label="url")


def test_json_pointer_resolves_escapes_and_identifies_numeric_identity_segments() -> None:
    """RFC 6901 转义可达，而稳定注册身份不得退回数组序号。"""

    document = {"a/b": {"~key": ["value"]}}
    assert primitives.resolve_json_pointer(document, "#/a~1b/~0key/0") == "value"
    assert primitives.has_numeric_identity_segment("#/registry/0") is True
    assert primitives.has_numeric_identity_segment("#/registry/by-id") is False
    with pytest.raises(primitives.KnowledgeContractError):
        primitives.resolve_json_pointer(document, "#/a~2b")


def test_utf8_key_order_is_computed_from_input_not_a_python_allow_list() -> None:
    """稳定顺序由 UTF-8 字节算法推导，不复制候选 ID 顺序。"""

    primitives.require_utf8_sorted_keys({"a": 1, "b": 2}, label="ordered")
    with pytest.raises(primitives.KnowledgeContractError, match="UTF-8"):
        primitives.require_utf8_sorted_keys({"b": 2, "a": 1}, label="drift")


@pytest.mark.parametrize("number", ("NaN", "Infinity", "-Infinity", "1e400", "-1e400"))
@pytest.mark.parametrize("nested", (False, True), ids=["root-value", "nested-value"])
def test_strict_json_rejects_nonfinite_values_at_every_depth(number: str, nested: bool) -> None:
    """解析器扩展和指数溢出都不能把非有限数送入候选策略比较。"""

    value = f'{{"items":[{{"value":{number}}}]}}' if nested else f'{{"value":{number}}}'
    with pytest.raises(primitives.KnowledgeContractError):
        primitives.decode_json_object(value.encode(), label="fixture")


@pytest.mark.parametrize(
    "payload",
    (b'{"value":"\\ud800"}', b'{"\\udfff":1}', b'{"items":["\\udc00"]}'),
    ids=["value", "key", "nested-value"],
)
def test_strict_json_rejects_unencodable_unicode_scalars(payload: bytes) -> None:
    """转义后的孤立代理项也必须在解码边界拒绝，不能留到摘要或日志编码时崩溃。"""

    with pytest.raises(primitives.KnowledgeContractError, match="Unicode"):
        primitives.decode_json_object(payload, label="fixture")


def test_json_decoder_maps_recursion_limit_to_contract_error() -> None:
    """深层输入只形成合同失败，不泄漏解释器递归异常。"""

    payload = b'{"value":' + b"[" * 10_000 + b"0" + b"]" * 10_000 + b"}"
    with pytest.raises(primitives.KnowledgeContractError):
        primitives.decode_json_object(payload, label="fixture")


def test_json_decoder_maps_integer_conversion_limit_to_contract_error() -> None:
    """临时固定解释器整数转换限制，验证失败映射并始终恢复原进程设置。"""

    import sys

    original = sys.get_int_max_str_digits()
    try:
        sys.set_int_max_str_digits(sys.int_info.str_digits_check_threshold)
        raw = b'{"value":' + b"9" * (sys.int_info.str_digits_check_threshold + 1) + b"}"
        with pytest.raises(primitives.KnowledgeContractError):
            primitives.decode_json_object(raw, label="fixture")
    finally:
        sys.set_int_max_str_digits(original)


@pytest.mark.parametrize(
    "value", (float("nan"), float("inf"), float("-inf"), "\ud800"),
    ids=["nan", "positive-infinity", "negative-infinity", "surrogate"],
)
def test_json_encoder_cannot_publish_values_rejected_by_the_decoder(value: object) -> None:
    """展示字节生成入口不能产出其严格解码入口拒绝的值。"""

    with pytest.raises(primitives.KnowledgeContractError):
        primitives.encode_json_object({"nested": [value]})


def test_strict_json_preserves_valid_numbers_key_order_and_surrogate_pair() -> None:
    """有限小数、整数、补充平面字符及合法代理对保持 JSON 类型与成员顺序。"""

    payload = b'{"z":1,"a":1.0,"b":-0.0,"c":true,"unicode":"\\ud800\\udc00"}'
    document = primitives.decode_json_object(payload, label="fixture")
    assert list(document) == ["z", "a", "b", "c", "unicode"]
    assert type(document["z"]) is int
    assert type(document["a"]) is float
    assert type(document["c"]) is bool
    assert document["unicode"] == "\U00010000"
    assert primitives.decode_json_object(primitives.encode_json_object(document), label="fixture") == document


@pytest.mark.parametrize("segment", ("00", "01", "000", "٠", "١", "０", "１"))
def test_json_pointer_rejects_noncanonical_array_indices(segment: str) -> None:
    """数组序号只能使用无前导零的 ASCII 十进制，不能把其他文本归一化为同一位置。"""
    with pytest.raises(primitives.KnowledgeContractError):
        primitives.resolve_json_pointer({"items": ["first", "second"]}, f"#/items/{segment}")


@pytest.mark.parametrize("segment", ("00", "01", "٠", "１", "-", "", "+1"))
def test_json_pointer_numeric_object_keys_remain_literal(segment: str) -> None:
    """数组语法约束不能传播到对象键；对象仍按原字符精确定位而不转换键。"""
    marker = {"value": "preserved"}
    document = {"items": {segment: marker}}
    assert primitives.resolve_json_pointer(document, f"#/items/{segment}") is marker


def test_json_pointer_rejects_oversized_index_before_integer_conversion() -> None:
    """超出真实数组容量的长序号形成合同错误，不能泄漏解释器整数转换限制。"""
    import sys

    previous = sys.get_int_max_str_digits()
    try:
        limit = sys.int_info.str_digits_check_threshold
        sys.set_int_max_str_digits(limit)
        with pytest.raises(primitives.KnowledgeContractError):
            primitives.resolve_json_pointer(["only"], "#/" + "9" * (limit + 1))
    finally:
        sys.set_int_max_str_digits(previous)


@pytest.mark.parametrize(("size", "index"), ((0, "0"), (2, "2"), (10, "10"), (10, "999")))
def test_json_pointer_keeps_real_array_bounds(size: int, index: str) -> None:
    """边界由实际数组长度决定，空数组、恰好越界和跨十进制位数均拒绝。"""
    with pytest.raises(primitives.KnowledgeContractError):
        primitives.resolve_json_pointer(list(range(size)), "#/" + index)


def test_json_pointer_preserves_last_index_and_escape_order() -> None:
    """实际末项可达；斜杠、波浪线和空键按原转义顺序解释，不产生二次解码。"""
    values = list(range(11))
    document = {"a/b": {"~1": {"": values}}}
    assert primitives.resolve_json_pointer(document, "#") is document
    assert primitives.resolve_json_pointer(document, "#/a~1b/~01//0") == 0
    assert primitives.resolve_json_pointer(document, "#/a~1b/~01//10") == 10


def test_json_traversal_preserves_order_escaped_paths_and_node_identity() -> None:
    """混合树保留全部容器与叶子，包括空键、中文、补充平面字符和字符串子类。"""

    class Text(str):
        """表示必须原样产出的字符串子类值。"""

    values: list[object] = ["正文\U00010000", None, True, 7, 0.5, Text("subclass"), {}, []]
    document = {"a/b": {"~1": {"": values}}, "last": "end"}
    nodes = list(primitives.iter_nodes(document))
    assert [pointer for pointer, _ in nodes] == [
        "#", "#/a~1b", "#/a~1b/~01", "#/a~1b/~01/",
        *(f"#/a~1b/~01//{index}" for index in range(len(values))), "#/last",
    ]
    assert all(primitives.resolve_json_pointer(document, pointer) is value for pointer, value in nodes)


def test_json_traversal_observes_mutation_when_resumed_and_restarted() -> None:
    """暂停后的数组追加和深层值修改在继续遍历及下次调用中均可见。"""

    nested = {"value": "before"}
    values: list[object] = ["first", nested]
    traversal = primitives.iter_nodes(values, pointer="#/rows")
    assert next(traversal) == ("#/rows", values)
    assert next(traversal) == ("#/rows/0", "first")
    nested["value"] = "after"
    values.append("appended")
    remaining = list(traversal)
    assert remaining == [
        ("#/rows/1", nested), ("#/rows/1/value", "after"), ("#/rows/2", "appended"),
    ]
    assert list(primitives.iter_nodes(values, pointer="#/rows"))[2:] == remaining


def test_json_traversal_preserves_custom_key_escape_and_list_iteration() -> None:
    """容器与键子类仍由其原方法提供成员和转义，不按原生类型直接拆解。"""

    class Key(str):
        """将键的第一次替换映射到含转义字符的实际路径片段。"""

        def replace(self, old: str, new: str, count: SupportsIndex = -1) -> str:
            """保留覆盖的替换调用，再由第二次斜杠转义形成最终片段。"""
            return "renamed~/" if old == "~" else super().replace(old, new, count)

    class Rows(list[object]):
        """提供与底层列表存储不同的当前成员。"""

        def __iter__(self) -> Iterator[object]:
            """返回调用方可见的动态数组成员。"""
            return iter(("visible", {"nested": "current"}))

    rows = Rows(["hidden"])
    document = {Key("source"): rows}
    assert list(primitives.iter_nodes(document)) == [
        ("#", document), ("#/renamed~~1", rows), ("#/renamed~~1/0", "visible"),
        ("#/renamed~~1/1", {"nested": "current"}), ("#/renamed~~1/1/nested", "current"),
    ]
