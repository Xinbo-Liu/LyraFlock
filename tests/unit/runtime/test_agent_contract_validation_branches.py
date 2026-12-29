"""中立契约通用配置、凭证、不可变对象与公开文本的失败关闭测试。"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from ipaddress import ip_network

import pytest

import agent_contracts.runtime.model as model_contracts
from agent_contracts.foundation.configuration import duplicated_text_items, parse_unique_text_items
from agent_contracts.foundation.safety import (
    normalize_for_safety_detection,
    validate_public_contract_text,
    validate_safe_reference_text,
)
from agent_contracts.runtime.credentials import SensitiveCredential
from agent_contracts.runtime.frozen import require_deeply_immutable_dataclass
from agent_contracts.runtime.model import (
    ModelFinishReason,
    ModelProviderInvocationContext,
    ModelProviderRequest,
    ModelProviderResponse,
)
from agent_contracts.runtime.native_model import MessageRole, ModelMessage, ModelRequest, ModelTurn
from agent_contracts.runtime.readiness import NetworkReachabilitySpec, validate_readiness_check_ref
from tests.negative_boundary_test_support import construct_untrusted as _construct_untrusted


@dataclass(frozen=True, slots=True)
class _RecursiveProfile:
    """仅用于证明 compiled profile 循环引用会失败关闭的合成值对象。"""

    value: object


_MODEL_PROVIDER_INVOCATION = ModelProviderInvocationContext(
    "trc_contract_branch",
    "minv_" + "b" * 32,
)
_MODEL_REQUEST_HASH = "mreqh_contract_branch"
_MODEL_PROVIDER_INPUT_HASH = "mpinh_contract_branch"
_MODEL_CONFIG_REF = "model_config_contract_branch"


@pytest.mark.parametrize("field_name", ["", " profile", object()])
def test_unique_text_items_reject_invalid_field_references(field_name: object) -> None:
    """配置集合解析不得用空白或非文本字段引用形成含糊错误边界。"""

    with pytest.raises(ValueError, match="配置字段引用"):
        parse_unique_text_items("alpha", field_name)


def test_duplicated_text_items_preserve_first_duplicate_order_once() -> None:
    """共享重复项投影必须稳定排序，且同一文本只报告一次。"""

    assert duplicated_text_items(("alpha", "beta", "beta", "alpha", "beta")) == (
        "beta",
        "alpha",
    )


@pytest.mark.parametrize("raw_value", [object(), ["alpha", 1]])
def test_unique_text_items_reject_unknown_container_and_item_types(raw_value: object) -> None:
    """未声明容器和非文本条目不得进入具体 provider 或 adapter compiler。"""

    with pytest.raises(ValueError):
        parse_unique_text_items(raw_value, "targets")


@pytest.mark.parametrize("value", ["", " padded ", object()])
def test_sensitive_credential_rejects_empty_padded_or_non_text_values(value: object) -> None:
    """中立凭证必须在具体实现看到内容前拒绝空值、空白和类型伪造。"""

    with pytest.raises(ValueError, match="上游凭证"):
        _construct_untrusted(SensitiveCredential, value)


def test_sensitive_credential_rejects_control_characters_and_oversized_utf8() -> None:
    """凭证控制字符与 UTF-8 超限必须分别触发稳定失败，而非在传输层截断。"""

    with pytest.raises(ValueError, match="控制字符"):
        SensitiveCredential("credential\nvalue")
    with pytest.raises(ValueError, match="大小上限"):
        SensitiveCredential("密" * 3_000)


@pytest.mark.parametrize("field_name", ["", " profile", object()])
def test_immutable_profile_gate_rejects_invalid_field_references(field_name: object) -> None:
    """深度不可变门禁的诊断字段本身也必须是稳定非空文本。"""

    with pytest.raises(ValueError, match="字段定位"):
        require_deeply_immutable_dataclass(_RecursiveProfile("value"), field_name)


def test_immutable_profile_gate_rejects_tuple_and_dataclass_cycles() -> None:
    """扩展 compiler 不能借冻结外壳中的循环图制造准备后 TOCTOU。"""

    tuple_child = _RecursiveProfile(None)
    tuple_cycle = (tuple_child,)
    object.__setattr__(tuple_child, "value", tuple_cycle)
    tuple_root = _RecursiveProfile(tuple_cycle)

    dataclass_root = _RecursiveProfile(None)
    dataclass_child = _RecursiveProfile(dataclass_root)
    object.__setattr__(dataclass_root, "value", dataclass_child)

    with pytest.raises(ValueError, match="循环引用"):
        require_deeply_immutable_dataclass(tuple_root, "profile")
    with pytest.raises(ValueError, match="循环引用"):
        require_deeply_immutable_dataclass(dataclass_root, "profile")


@pytest.mark.parametrize("max_length", [0, -1, True, 1.5])
def test_readiness_reference_rejects_invalid_length_contract(max_length: object) -> None:
    """Provider 不能用布尔、非整数或非正长度弱化 readiness 引用上限。"""

    with pytest.raises(ValueError, match="最大长度"):
        validate_readiness_check_ref("upstream", max_length=max_length)


def test_network_readiness_rejects_global_network_and_non_boolean_tls() -> None:
    """中立网络规格必须拒绝含糊 host、`/0` 与可被真值化的非布尔 TLS 配置。"""

    with pytest.raises(ValueError, match="host"):
        NetworkReachabilitySpec(" service.invalid", 443, (), True)
    with pytest.raises(ValueError, match="/0"):
        NetworkReachabilitySpec("service.invalid", 443, (ip_network("0.0.0.0/0"),), True)
    with pytest.raises(ValueError, match="use_tls"):
        _construct_untrusted(
            NetworkReachabilitySpec,
            "service.invalid",
            443,
            (ip_network("192.0.2.0/24"),),
            1,
        )


@pytest.mark.parametrize("value", [object(), "", "   "])
def test_safe_reference_rejects_wrong_type_and_empty_text(value: object) -> None:
    """安全引用不得在模式匹配前接受类型伪造或纯空白文本。"""

    with pytest.raises(ValueError):
        validate_safe_reference_text(value, "reference")


def test_safety_normalization_preserves_ascii_and_reveals_unicode_disguises() -> None:
    """ASCII 省略恒等转换后仍执行拒绝规则；全角、四类零宽字符及伪报 ASCII 的子类仍完整规范化。"""
    ascii_text = "".join(chr(index) for index in range(128))
    assert normalize_for_safety_detection(ascii_text) == ascii_text

    class ClaimedAscii(str):
        """不可信字符串子类不能靠自报 ASCII 绕过非 ASCII 规范化。"""

        def isascii(self) -> bool:
            """故意谎报字符类别，验证检测器不依赖子类覆盖。"""
            return True

    disguised = "ｈ\u200bｔ\u200cｔ\u200dｐ\ufeff：／／example。invalid"
    for text in ("http://example.invalid", disguised, ClaimedAscii(disguised)):
        assert normalize_for_safety_detection(text) == "http://example.invalid"
        with pytest.raises(ValueError):
            validate_safe_reference_text(text, "reference")


def test_safe_reference_rejects_all_unicode_whitespace_and_keeps_subclass_iteration() -> None:
    """引用空白扫描保留控制分隔符、Unicode 空格和行分隔符拒绝，以及字符串子类的原迭代行为。"""
    spaces = "\t\n\v\f\r\x1c\x1d\x1e\x1f \x85\xa0\u1680\u2028\u2029\u202f\u205f\u3000"
    spaces += "".join(chr(index) for index in range(0x2000, 0x200B))
    for separator in spaces:
        with pytest.raises(ValueError, match="不得包含空白"):
            validate_safe_reference_text(f"alpha{separator}beta", "reference")
    assert validate_safe_reference_text("alpha\u200bbeta", "reference") == "alpha\u200bbeta"

    class CustomIteration(str):
        """通过自定义迭代显式暴露空白，验证子类未被原生字符串扫描替代。"""

        def strip(self, chars: str | None = None) -> str:
            """保留当前子类对象，覆盖其后续迭代分支。"""
            return self

        def __iter__(self) -> Iterator[str]:
            """沿子类原有行为提供待检查字符。"""
            yield from "alpha beta"

    with pytest.raises(ValueError, match="不得包含空白"):
        validate_safe_reference_text(CustomIteration("alphabeta"), "reference")


@pytest.mark.parametrize("value", [object(), "", "   "])
def test_public_contract_text_rejects_wrong_type_and_empty_text(value: object) -> None:
    """公开业务文本不得用错误类型或空值绕过内部信息与环境引用检查。"""

    with pytest.raises(ValueError):
        validate_public_contract_text(value, "summary")


def test_public_contract_text_accepts_ordinary_terms_and_rejects_disclosure_shapes() -> None:
    """公开摘要允许普通 draw/deployment 语义，但拒绝赋值、原始响应、位置与凭据形态。"""

    assert validate_public_contract_text("chart draw completed", "summary") == "chart draw completed"
    assert validate_public_contract_text("deployment completed", "summary") == "deployment completed"
    for value in (
        "prompt=synthetic-test-credential-prompt-invalid",
        "raw response: private",
        "https://example.invalid/private",
        "token: synthetic-test-credential-token-invalid",
        "Bearer A.~+/=--",
        "Basic A.~+/=--",
        "eyJ" + "A" * 10 + "." + "B" * 10 + "." + "C" + "-" * 9,
    ):
        with pytest.raises(ValueError):
            validate_public_contract_text(value, "summary")


def test_public_contract_text_rejects_environment_hidden_by_string_subclass() -> None:
    """保留自身的字符串子类不能用自定义包含检查隐藏环境位置。"""

    class DetectionText(str):
        """在文本规范化后保留子类，并伪报所有结构字符均不存在。"""

        def strip(self, chars: str | None = None) -> str:
            """保留子类身份。"""
            return self

        def translate(self, table: object, /) -> str:
            """保留经过规范化流程的子类对象。"""
            return self

        def __contains__(self, part: object, /) -> bool:
            """故意隐藏结构字符，验证正则仍检查实际文本。"""
            return False

    for text in ("http://private.invalid", "localhost:8000", "/etc/app/config"):
        value = DetectionText(text)
        assert normalize_for_safety_detection(value) is value
        with pytest.raises(ValueError, match="不得包含 URL"):
            validate_public_contract_text(value, "summary")


@pytest.mark.parametrize("temperature", (
    float("nan"), True, None, pytest.param(10**400, id="temperature-large-int"),
))
def test_model_provider_request_rejects_invalid_temperature(temperature: object) -> None:
    """温度必须是 0 到 2 的有限数值，布尔值和空值不能冒充采样参数。"""
    native_request = ModelRequest(trace_id=_MODEL_PROVIDER_INVOCATION.trace_id,
        messages=(ModelMessage(role=MessageRole.USER, content_text="文本"),))
    with pytest.raises(ValueError, match="temperature"):
        _construct_untrusted(ModelProviderRequest, temperature, _MODEL_PROVIDER_INVOCATION,
            request_hash=_MODEL_REQUEST_HASH,
            model_config_ref=_MODEL_CONFIG_REF, native_request=native_request)


def test_model_reference_helper_rejects_environment_location() -> None:
    """模型提供方引用不得携带环境位置。"""

    with pytest.raises(ValueError, match="环境引用或凭据"):
        model_contracts._validate_safe_reference_text("https://upstream.example", "reference")


def test_model_provider_response_rejects_non_text_output_before_encoding() -> None:
    """provider 响应必须先验证输出类型，不能依赖对象的字符串转换。"""
    turn = ModelTurn(message=ModelMessage(role=MessageRole.ASSISTANT, content_text="文本"))
    with pytest.raises(ValueError, match="output_text 必须是字符串"):
        _construct_untrusted(ModelProviderResponse, 1, ModelFinishReason.STOP, "provider_adapter_v1",
            request_hash=_MODEL_REQUEST_HASH, provider_input_hash=_MODEL_PROVIDER_INPUT_HASH,
            native_turn=turn)
