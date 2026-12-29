"""定义模型提供方请求、响应与失败的中立 DTO，校验完整原生输入与请求身份。

本模块只保存应用层与模型 Gateway 共同理解的枚举和不可变 DTO。它不读取环境、
不创建客户端，也不依赖 Pydantic、应用 Schema 或任何具体 adapter。DTO 内部校验只用于
守住契约自身的安全引用、请求身份与原生轮次一致性。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from hashlib import sha256
from typing import Final, Protocol, runtime_checkable

from agent_contracts.foundation.references import is_safe_trace_reference, is_structured_log_reference
from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.foundation.upstream import SafeUpstreamErrorReason
from agent_contracts.observability.diagnostics import ExceptionDiagnostic
from agent_contracts.runtime.model_configuration import ModelGeneration
from agent_contracts.runtime.native_model import (
    ModelInputCapacity as ModelInputCapacity,
)
from agent_contracts.runtime.native_model import (
    ModelRequest,
    ModelTurn,
    ModelUsage,
    StructuredModelRequest,
    native_request_fields,
)

MODEL_REGISTRY_REF_PATTERN_TEXT: Final[str] = r"^[a-z][a-z0-9_]*$"
MODEL_ADAPTER_REF_PATTERN_TEXT: Final[str] = r"^[a-z][a-z0-9_]*_v[1-9][0-9]*$"
MODEL_PROVIDER_INPUT_HASH_PREFIX: Final[str] = "mpinh_"
MODEL_PROVIDER_RESPONSE_MAX_BYTES: Final[int] = 1024 * 1024
_MODEL_REGISTRY_REF_PATTERN: Final[re.Pattern[str]] = re.compile(MODEL_REGISTRY_REF_PATTERN_TEXT)
_MODEL_ADAPTER_REF_PATTERN: Final[re.Pattern[str]] = re.compile(MODEL_ADAPTER_REF_PATTERN_TEXT)


_UNSAFE_REFERENCE_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"://|\b\d{1,3}(?:\.\d{1,3}){3}\b|[a-z]:[\\/]|\\\\|[\\/]",
    re.IGNORECASE,
)
_REFERENCE_CREDENTIAL_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"(?:密码|口令|密钥)\s*[是为:：=]\s*[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{12,}\b", re.IGNORECASE),
    re.compile(r"\bsk-[A-Za-z0-9]{20,}\b", re.IGNORECASE),
)
_ZERO_WIDTH_DELETE_TRANSLATION: Final[dict[int, None]] = {ord(char): None for char in "\u200b\u200c\u200d\ufeff"}


class ModelFinishReason(StrEnum):
    """模型调用结束原因枚举。"""

    STOP = "stop"
    LENGTH_LIMIT = "length_limit"
    SAFETY_BLOCKED = "safety_blocked"
    TIMEOUT = "timeout"
    TASK_HANDOFF = "task_handoff"
    ERROR = "error"


class ModelResponseIssue(StrEnum):
    """已收到的模型响应无法采用时可公开记录的协议错误类别。"""

    ENVELOPE = "response_envelope_invalid"
    IDENTITY = "response_identity_invalid"
    DELTA = "response_delta_invalid"
    USAGE = "response_usage_invalid"
    FINISH = "response_finish_invalid"
    INCOMPLETE = "response_terminal_missing"
    TOOL_CALL = "response_tool_call_invalid"
    UNREQUESTED_TOOL = "response_tool_not_requested"
    EMPTY = "response_content_empty"
    OUTPUT_LIMIT = "response_output_limit_exceeded"
    TURN = "response_turn_invalid"


class ModelProviderFailureReason(StrEnum):
    """模型 provider 边界允许向 Gateway 传播的稳定失败类别。"""

    UPSTREAM_FAILED = "upstream_failed"
    CALL_ISOLATED = "call_isolated"
    CALL_SETUP_FAILED = "call_setup_failed"
    DEADLINE_EXCEEDED = "deadline_exceeded"
    PROVIDER_EXCEPTION = "provider_exception"
    RESPONSE_CONTRACT_INVALID = "response_contract_invalid"
    INPUT_CAPACITY_EXCEEDED = "input_capacity_exceeded"
    INPUT_PRECHECK_FAILED = "input_precheck_failed"
    OUTPUT_REJECTED = "output_rejected"
    MATERIAL_BLOCKED = "material_blocked"


MODEL_PROVIDER_IMPLEMENTATION_FAILURE_REASONS: Final[frozenset[ModelProviderFailureReason]] = frozenset(
    {
        ModelProviderFailureReason.UPSTREAM_FAILED,
        ModelProviderFailureReason.RESPONSE_CONTRACT_INVALID,
        ModelProviderFailureReason.INPUT_CAPACITY_EXCEEDED,
        ModelProviderFailureReason.INPUT_PRECHECK_FAILED,
    }
)
"""具体 provider 已开始执行后可以自行报告的失败原因闭集。

隔离、任务创建、deadline 与实现异常只能由运行包装器观察；材料阻断和输出拒绝只能由 Gateway
裁决。输入预检失败表示 provider 已执行但生成尚未派发，不代表 provider 的尝试次数为零。
具体实现不得借用这些原因伪造调用阶段或尝试次数。
"""


_MODEL_PROVIDER_ZERO_ATTEMPT_FAILURE_REASONS: Final[frozenset[ModelProviderFailureReason]] = frozenset(
    {
        ModelProviderFailureReason.CALL_ISOLATED,
        ModelProviderFailureReason.CALL_SETUP_FAILED,
        ModelProviderFailureReason.MATERIAL_BLOCKED,
    }
)


@dataclass(frozen=True, slots=True)
class ModelProviderInvocationContext:
    """一次真实 provider 尝试跨应用、Gateway 与出站客户端共享的关联上下文。

    字段:
        trace_id（str）表示经入站或后台边界验证的链路关联标识，不进入 prompt 或响应正文。
        invocation_ref（str）表示本次 provider 尝试的不可预测调用引用，供请求、结果与日志关联。
    """

    trace_id: str
    invocation_ref: str

    def __post_init__(self) -> None:
        """校验链路引用和模型调用引用使用各自的中央格式。"""

        if not is_safe_trace_reference(self.trace_id):
            raise ValueError("trace_id 不符合安全关联契约")
        if not is_structured_log_reference("invocation_ref", self.invocation_ref):
            raise ValueError("invocation_ref 不符合模型调用引用契约")


@dataclass(frozen=True, slots=True)
class ModelProviderRequest:
    """绑定完整原生输入、冻结配置和单次调用身份的提供方请求。

    ``native_request`` 保留消息、工具、私有续接和输入容量，其 Trace 与调用关联一致。
    ``provider_input_hash`` 自动从上层请求身份、完整原生输入、配置引用和采样温度的规范 JSON
    派生，值为 ``mpinh_`` 加 SHA-256 十六进制摘要前 24 个字符。Trace 随原生输入参与身份，
    适配器引用仍由注册包装器独立核对，结果须绑定同一输入身份。
    传输可以逐片交付正文；成功响应携带完整轮次，失败返回安全原因。
    """

    temperature: float
    request_hash: str = field(kw_only=True)
    provider_input_hash: str = field(init=False)
    model_config_ref: str = field(kw_only=True)
    invocation: ModelProviderInvocationContext
    native_request: ModelRequest = field(kw_only=True, repr=False)
    generation: ModelGeneration | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        """核验原生请求、Trace 与有限温度并派生输入身份；容量由 Gateway 和协议适配器核验。"""
        if not isinstance(self.invocation, ModelProviderInvocationContext):
            raise ValueError("invocation 必须是 ModelProviderInvocationContext")
        if self.generation is not None and (
            not isinstance(self.generation, ModelGeneration) or self.temperature != self.generation.temperature
        ):
            raise ValueError("生成快照与调用温度不一致")
        _validate_safe_reference_text(self.request_hash, "request_hash")
        validate_model_registry_ref_text(self.model_config_ref, "model_config_ref")
        if (type(self.native_request) not in {ModelRequest, StructuredModelRequest}
                or self.native_request.trace_id != self.invocation.trace_id):
            raise ValueError("native_tools 必须携带同一 Trace 的完整中立模型请求")
        if (isinstance(self.temperature, bool) or not isinstance(self.temperature, int | float)
                or not 0.0 <= self.temperature <= 2.0):
            raise ValueError("temperature 必须是 0 到 2 之间的有限数值")
        payload = {
            "request_hash": self.request_hash, "model_config_ref": self.model_config_ref,
            "temperature": float(self.temperature),
            "native_request": asdict(self.native_request, dict_factory=native_request_fields),
        }
        canonical = dumps_canonical_json(payload)
        object.__setattr__(
            self, "provider_input_hash",
            MODEL_PROVIDER_INPUT_HASH_PREFIX + sha256(canonical.encode("utf-8")).hexdigest()[:24],
        )


@dataclass(frozen=True, slots=True)
class ModelProviderResponse:
    """具体模型提供方返回的中立成功结果。

    字段:
        output_text（str）表示供上层校验和采用的模型正文，是 ``native_turn`` 的正文投影，可为空。
        request_hash（str）表示从 ``ModelProviderRequest`` 原样投影的上层请求身份。
        provider_input_hash（str）表示从 ``ModelProviderRequest`` 原样投影的 provider 输入身份。
        finish_reason（ModelFinishReason）表示提供方结束原因的稳定映射。
        adapter_ref（str）表示实际执行的已登记 provider 实现引用。
        native_turn（ModelTurn）表示完整助手轮次，保留工具调用、用量与
            适配器续接状态；正文和结束原因必须分别与 ``output_text``、``finish_reason`` 一致。
            携带工具调用时须为 ``stop`` 终态。
    """

    output_text: str
    request_hash: str = field(kw_only=True)
    provider_input_hash: str = field(kw_only=True)
    finish_reason: ModelFinishReason
    adapter_ref: str
    native_turn: ModelTurn = field(kw_only=True, repr=False)

    def __post_init__(self) -> None:
        """校验成功终态、UTF-8 正文的 1 MiB 上限、请求与适配器引用，以及原生轮次的形状和一致性。"""

        if not isinstance(self.finish_reason, ModelFinishReason):
            raise ValueError("finish_reason 必须是 ModelFinishReason")
        if not isinstance(self.output_text, str):
            raise ValueError("output_text 必须是字符串")
        _validate_safe_reference_text(self.request_hash, "request_hash")
        _validate_safe_reference_text(self.provider_input_hash, "provider_input_hash")
        if self.finish_reason not in {ModelFinishReason.STOP, ModelFinishReason.LENGTH_LIMIT}:
            raise ValueError("provider 成功响应只允许 stop 或 length_limit 结束原因")
        try:
            output_bytes = self.output_text.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("output_text 必须是有效 UTF-8 文本") from exc
        if len(output_bytes) > MODEL_PROVIDER_RESPONSE_MAX_BYTES:
            raise ValueError("output_text 超过 1 MiB 上限")
        validate_model_adapter_ref_text(self.adapter_ref, "adapter_ref")
        if (type(self.native_turn) is not ModelTurn or self.native_turn.message.content_text != self.output_text
                or self.native_turn.finish_reason != self.finish_reason.value):
            raise ValueError("原生工具响应缺少完整 assistant 轮次")
        if self.finish_reason is ModelFinishReason.LENGTH_LIMIT and self.native_turn.message.tool_calls:
            raise ValueError("截断模型轮次不能包含工具调用")


@dataclass(frozen=True, slots=True)
class ModelProviderFailure:
    """模型 provider 或其运行包装器返回的安全失败结果。

    字段:
        reason（ModelProviderFailureReason）表示失败所在的稳定类别。
        request_hash（str）表示从上层请求原样投影的完整请求身份。
        provider_input_hash（str | None）表示从 ``ModelProviderRequest`` 原样投影的 provider 输入身份；
            材料门禁在 provider 请求形成前阻断时明确为 ``None``。
        upstream_reason（SafeUpstreamErrorReason | None）表示确实进入安全网络边界后观察到的原因；
            未发起上游调用时为空。
        upstream_http_status（int | None）表示实际上游 HTTP 状态；连接前失败时为空。
        attempt_count（int）表示具体 provider 的 ``generate`` 协程实际开始执行的次数；材料阻断、隔离拒绝
            和任务创建失败均为 ``0``，每次独立调用的 provider 一旦开始执行即为 ``1``。
        exception（ExceptionDiagnostic | None）表示 provider 实现普通异常在被吞掉前生成的不含正文的异常位置，
            位置与指纹；网络、协议和策略失败为空。
        input_capacity（ModelInputCapacity | None）仅在生成前实测容量不足时携带计数，供运行器整理上下文；
            未实测容量、分词失败或已经开始生成时为空。
        response_issue（ModelResponseIssue | None）表示本次请求的响应中确认的协议错误类别。
        response_usage（ModelUsage | None）表示响应无效时仍可核实的输入与输出 token 计数。

    安全不变量:
        该 DTO 不携带 endpoint、模型名、prompt、响应正文、异常消息或调用栈。失败不能再压缩为
        ``None``，否则调用链无法区分网络、deadline、隔离熔断与响应合同错误。
    """

    reason: ModelProviderFailureReason
    request_hash: str = field(kw_only=True)
    provider_input_hash: str | None = field(kw_only=True)
    upstream_reason: SafeUpstreamErrorReason | None = None
    upstream_http_status: int | None = None
    attempt_count: int = 1
    exception: ExceptionDiagnostic | None = None
    input_capacity: ModelInputCapacity | None = None
    response_issue: ModelResponseIssue | None = field(default=None, kw_only=True)
    response_usage: ModelUsage | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        """校验闭集原因、真实 HTTP 状态与单次调用尝试计数。"""

        if not isinstance(self.reason, ModelProviderFailureReason):
            raise ValueError("reason 必须是 ModelProviderFailureReason")
        if self.response_issue is not None and (
            not isinstance(self.response_issue, ModelResponseIssue)
            or self.reason is not ModelProviderFailureReason.RESPONSE_CONTRACT_INVALID
        ):
            raise ValueError("model_response_issue_invalid")
        if self.response_usage is not None and (
            self.response_issue is None or type(self.response_usage) is not ModelUsage
            or (self.response_usage.input_tokens is None and self.response_usage.output_tokens is None)
        ):
            raise ValueError("model_response_usage_invalid")
        if self.input_capacity is not None and (
            not isinstance(self.input_capacity, ModelInputCapacity)
            or self.reason is not ModelProviderFailureReason.INPUT_CAPACITY_EXCEEDED
            or (self.input_capacity.input_tokens + self.input_capacity.output_tokens
                <= self.input_capacity.context_tokens)
        ):
            raise ValueError("model_input_capacity_failure_invalid")
        _validate_safe_reference_text(self.request_hash, "request_hash")
        if self.provider_input_hash is None:
            if self.reason is not ModelProviderFailureReason.MATERIAL_BLOCKED:
                raise ValueError("只有 material_blocked 可以缺少 provider_input_hash")
        else:
            _validate_safe_reference_text(
                self.provider_input_hash,
                "provider_input_hash",
            )
            if self.reason is ModelProviderFailureReason.MATERIAL_BLOCKED:
                raise ValueError("material_blocked 不得伪造 provider_input_hash")
        if self.upstream_reason is not None and not isinstance(self.upstream_reason, SafeUpstreamErrorReason):
            raise ValueError("upstream_reason 必须是 SafeUpstreamErrorReason")
        if self.upstream_http_status is not None and (
            type(self.upstream_http_status) is not int or not 100 <= self.upstream_http_status <= 599
        ):
            raise ValueError("upstream_http_status 必须位于 100..599")
        if self.upstream_http_status is not None and self.upstream_reason is None:
            raise ValueError("upstream_http_status 必须伴随 upstream_reason")
        if type(self.attempt_count) is not int or self.attempt_count not in {0, 1}:
            raise ValueError("当前 provider 禁止自动重试，attempt_count 必须为 0 或 1")
        if self.exception is not None and not isinstance(self.exception, ExceptionDiagnostic):
            raise ValueError("exception 必须是 ExceptionDiagnostic")
        if self.exception is not None and self.reason is not ModelProviderFailureReason.PROVIDER_EXCEPTION:
            raise ValueError("只有 provider 实现异常可以携带异常位置诊断")
        expected_attempt_count = 0 if self.reason in _MODEL_PROVIDER_ZERO_ATTEMPT_FAILURE_REASONS else 1
        if self.attempt_count != expected_attempt_count:
            raise ValueError("attempt_count 必须与 provider 是否实际开始执行一致")
        if expected_attempt_count == 0 and self.upstream_reason is not None:
            raise ValueError("provider 未执行时不得声明上游原因或 HTTP 状态")
        if self.upstream_reason is not None and self.reason is not ModelProviderFailureReason.UPSTREAM_FAILED:
            raise ValueError("只有 upstream_failed 可以携带上游原因或 HTTP 状态")


@runtime_checkable
class ModelProviderPort(Protocol):
    """模型协议实现向 Gateway 提供的中立端口。

    职责:
        把中立请求映射为某一种模型协议，并在成功和失败结果中原样投影 ``request_hash`` 与
        ``provider_input_hash``，返回完整原生轮次及结束原因，失败时返回安全原因。

    边界:
        连接地址、模型标识、原始 HTTP 载荷、响应头及 SDK 对象不作为通用合同字段暴露。
        原生消息的 ``continuation_state`` 可随完整消息进入私有执行 journal，仅由所属适配器解释并用于
        后续原生调用，不得进入公开结果或诊断日志。

    实现约束:
        实现必须在 ``astart`` 完成异步资源初始化，持有 lifespan 级客户端、禁止隐式一次性连接和自动
        重试，并在关闭时释放自身资源；无启动资源的实现提供确定性空启动。
    """

    async def astart(self) -> None:
        """在入口开放前完成 provider 自有异步资源初始化与启动校验。"""

    async def generate(
        self,
        request: ModelProviderRequest,
    ) -> ModelProviderResponse | ModelProviderFailure:
        """执行一次模型调用。

        参数:
            request（ModelProviderRequest）表示已绑定两级请求身份、完整原生输入、冻结配置与采样温度的请求。

        返回:
            ModelProviderResponse | ModelProviderFailure: 成功或失败均原样投影两级请求身份；成功时返回
            中立结果，失败时返回不含原始上游数据的强类型安全原因，禁止用 ``None`` 压缩失败语义。
        """

    async def aclose(self) -> None:
        """幂等关闭提供方持有的 lifespan 异步资源。"""


def validate_model_registry_ref_text(value: str, field_name: str) -> str:
    """校验模型配置、资源或提供方引用只能使用稳定小写 token。

    参数:
        value（str）表示待登记的模型配置、资源或提供方引用。
        field_name（str）表示校验失败时使用的稳定字段定位名称。

    返回:
        str: 返回经安全格式校验且保持原样的引用文本。

    异常:
        ValueError: 引用为空、包含环境或凭据形态，或不符合小写字母开头的 token 规则时抛出。
    """

    normalized = _validate_safe_reference_text(value, field_name)
    if not _MODEL_REGISTRY_REF_PATTERN.fullmatch(normalized):
        raise ValueError(f"{field_name} 只能使用小写字母、数字和下划线，并以小写字母开头")
    return normalized


def validate_model_adapter_ref_text(value: str, field_name: str = "adapter_ref") -> str:
    """校验模型适配器引用包含不可省略的正整数契约版本。

    参数:
        value（str）表示待登记或待审计的模型适配器引用。
        field_name（str）表示错误定位字段名。

    返回:
        str: 以 ``_v<正整数>`` 结尾的稳定版本化引用。

    异常:
        ValueError: 引用不安全或缺少 ``_v<正整数>`` 版本后缀时抛出。
    """

    normalized = validate_model_registry_ref_text(value, field_name)
    if not _MODEL_ADAPTER_REF_PATTERN.fullmatch(normalized):
        raise ValueError(f"{field_name} 必须以 _v<正整数> 结尾")
    return normalized


def _validate_safe_reference_text(value: str, field_name: str) -> str:
    """校验契约引用不含空白、环境位置或凭据形态。

    参数:
        value（str）表示待写入模型中立契约的安全引用文本。
        field_name（str）表示校验失败时使用的稳定字段定位名称。

    返回:
        str: 返回保持原内容的非空安全引用文本。

    异常:
        ValueError: 值不是字符串，引用为空、含首尾或内部空白，或包含环境与凭据形态时抛出。
    """

    if not isinstance(value, str):
        raise ValueError(f"{field_name} 必须是字符串")
    normalized = value.strip()
    if not normalized:
        raise ValueError(f"{field_name} 不能为空")
    if normalized != value or any(char.isspace() for char in normalized):
        raise ValueError(f"{field_name} 不得包含空白")
    detection_text = unicodedata.normalize("NFKC", normalized).translate(_ZERO_WIDTH_DELETE_TRANSLATION)
    if _UNSAFE_REFERENCE_PATTERN.search(detection_text) or any(
        pattern.search(detection_text) for pattern in _REFERENCE_CREDENTIAL_PATTERNS
    ):
        raise ValueError(f"{field_name} 不得包含环境引用或凭据形态")
    return normalized
