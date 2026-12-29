"""模型管理请求的大小限制、回执格式与任务生成参数。"""

import re
from dataclasses import asdict, dataclass, fields
from decimal import Decimal
from enum import StrEnum
from hashlib import sha256
from math import isfinite
from typing import TypeGuard
from urllib.parse import urlsplit

TEXT_CHECK_MAX_SECONDS = 60


class TextCheckResult(StrEnum):
    """一次合成文本请求的脱敏结果。不会据此推断工具、视觉或结构化生成能力。"""

    VERIFIED = "verified"
    ACCESS = "authorization_failed"
    CONNECTION = "connection_failed"
    CAPACITY = "capacity_unavailable"
    DEADLINE = "timeout"
    PROTOCOL = "protocol_invalid"
    INFERENCE = "inference_failed"
    EMPTY = "empty_response"
    INCOMPLETE = "stream_incomplete"


VLLM_CHAT_HTTP_PROVIDER_REF = "vllm_chat_http_v1"
OLLAMA_NATIVE_HTTP_PROVIDER_REF = "ollama_native_http_v2"
MAX_REGISTERED_MODEL_ID_LENGTH = 256
MAX_CHAT_CONTEXT_LENGTH = 262144
REGISTRATION_OPERATION_PATTERN = r"^register-[a-f0-9]{40}$"
MAX_MODEL_RESOURCE_SLOTS = 64
MODEL_CONFIGURATION_SCHEMA = "lyraflockModelConfiguration/v1"
MODEL_CONFIGURATION_ACTIONS = ("list", "show", "update", "history", "restore", "activate", "prepare")
MODEL_CONFIGURATION_MAX_REQUEST_BYTES = 16 * 1024
MODEL_CONFIGURATION_MAX_INTEGER = 2**53 - 1
MODEL_CONFIGURATION_MAX_REVISION = MODEL_CONFIGURATION_MAX_INTEGER


def is_registered_model_id(value: object) -> TypeGuard[str]:
    """候选目录与宿主接受相同的可打印模型名，排除空白和参数分隔符。"""
    return (isinstance(value, str) and 0 < len(value) <= MAX_REGISTERED_MODEL_ID_LENGTH
            and value.isprintable() and ";" not in value and " " not in value)


def model_resource_ref(endpoint_url: str, resource_identity: str | None = None, *, namespace: str = "") -> str:
    """不同地址别名通过部署身份绑定同一物理服务，适配器名称不产生额外容量。"""
    if resource_identity is not None:
        if re.fullmatch(r"[a-z][a-z0-9_.-]{0,127}", resource_identity) is None:
            raise ValueError("model_resource_identity_invalid")
        identity = resource_identity
    else:
        parsed = urlsplit(endpoint_url)
        identity = "\n".join(filter(None, (namespace, parsed.scheme, parsed.netloc)))
    return "model_resource_" + sha256(identity.encode("utf-8")).hexdigest()[:24]


def chat_model_ref(provider_ref: str, name: str) -> str:
    """对话模型沿用提供方和服务模型名共同确定的持久身份。"""
    return "model-" + sha256((provider_ref + "\0" + name).encode()).hexdigest()[:32]


def is_model_configuration_receipt(value: object, action: str) -> TypeGuard[dict[str, object]]:
    """核对模型管理回执所属的动作、格式和业务退出码。"""
    if not isinstance(value, dict):
        return False
    code = value.get("exit_code")
    return (value.get("schema") == MODEL_CONFIGURATION_SCHEMA and value.get("action") == action
            and type(code) is int and code in (0, 1, 2))


class ReasoningMode(StrEnum):
    """平台认识的思考选项，各模型只开放已经声明的子集。"""

    OFF = "off"
    LOW = "low"
    MEDIUM = "medium"
    XHIGH = "xhigh"


@dataclass(frozen=True, slots=True)
class ModelGeneration:
    """完整生成策略；思考与正文共用总输出额度，超时包含调用排队。"""

    mode: ReasoningMode
    max_output_tokens: int
    timeout_seconds: float
    temperature: float
    top_p: float
    presence_penalty: float
    top_k: int
    min_p: float
    repetition_penalty: float
    frequency_penalty: float
    seed: int
    preserve_thinking: bool

    def __post_init__(self) -> None:
        """先验证通用数值；实际上下文容量由服务绑定的编译器验证。"""
        if not isinstance(self.mode, ReasoningMode) or type(self.preserve_thinking) is not bool:
            raise ValueError("模型思考档位或续推设置无效")
        for name, lower, upper, exclusive in _GENERATION_DECIMAL_BOUNDS:
            value = _finite_number(getattr(self, name))
            if value > upper or value < lower or exclusive and value == lower:
                raise ValueError("模型生成参数超出允许范围")
            object.__setattr__(self, name, value)
        if type(self.max_output_tokens) is not int or not 1 <= self.max_output_tokens < MAX_CHAT_CONTEXT_LENGTH:
            raise ValueError("模型输出预算无效")
        if (type(self.top_k) is not int
                or self.top_k != -1 and not 1 <= self.top_k <= MODEL_CONFIGURATION_MAX_INTEGER):
            raise ValueError("top_k 必须为浏览器可无损表示的正整数或 -1")
        if type(self.seed) is not int or not 0 <= self.seed <= MODEL_CONFIGURATION_MAX_INTEGER:
            raise ValueError("模型随机种子须为 0 到 9007199254740991 的整数")

    @classmethod
    def from_object(cls, value: object) -> "ModelGeneration":
        """在传输层转换前核对原始类型，不把布尔值或数字文本静默转换为采样参数。"""
        if isinstance(value, cls):
            return value
        if not isinstance(value, dict) or set(value) != {item.name for item in fields(cls)}:
            raise ValueError("模型生成参数字段无效")
        try:
            return cls(**{**value, "mode": ReasoningMode(value["mode"])})
        except (TypeError, KeyError):
            raise ValueError("模型生成参数不完整") from None


_GENERATION_DECIMAL_BOUNDS = (
    ("timeout_seconds", 0, 600, True), ("temperature", 0, 2, False), ("top_p", 0, 1, True),
    ("min_p", 0, 1, False), ("repetition_penalty", 0, float("inf"), True),
    ("presence_penalty", -2, 2, False), ("frequency_penalty", -2, 2, False),
)
_DECIMAL_GENERATION_FIELDS = tuple(item[0] for item in _GENERATION_DECIMAL_BOUNDS)


def _finite_number(value: int | float) -> float:
    """数值必须可表示为有限浮点数；巨大 JSON 整数也按参数错误拒绝。"""
    if type(value) not in (int, float):
        raise ValueError("模型参数必须为数值")
    try:
        number = float(value)
    except OverflowError:
        raise ValueError("模型参数超过浮点表示范围") from None
    if not isfinite(number):
        raise ValueError("模型参数必须为有限数值")
    return number


def _decimal(value: float) -> str:
    """知识制品的规范 JSON 用十进制文本保存浮点数，避免平台编码差异。"""
    return format(Decimal(str(value)).normalize(), "f")


@dataclass(frozen=True, slots=True)
class TaskModelBinding:
    """受理时冻结的脱敏模型身份与实际参数；任务和评测共用，不依赖应用或数据库。"""

    model_ref: str
    provider_ref: str
    model_config_ref: str
    resource_ref: str
    timeout_seconds: float
    temperature: float
    revision: int | None = None
    generation: ModelGeneration | None = None
    structured_output: bool = False
    tools: bool = False

    def __post_init__(self) -> None:
        if type(self.structured_output) is not bool or type(self.tools) is not bool:
            raise ValueError("任务模型能力无效")
        for value in (self.model_ref, self.provider_ref, self.model_config_ref, self.resource_ref):
            if type(value) is not str or not 0 < len(value) <= 256 or any(ord(char) < 32 for char in value):
                raise ValueError("任务模型服务标识无效")
        for name, maximum in (("timeout_seconds", 600), ("temperature", 2)):
            number = _finite_number(getattr(self, name))
            if not 0 <= number <= maximum:
                raise ValueError("任务模型预算无效")
            object.__setattr__(self, name, number)
        if self.timeout_seconds == 0 or (self.generation is None) != (self.revision is None):
            raise ValueError("模型档位与配置修订必须同时存在")
        if self.generation is not None and (
            not isinstance(self.generation, ModelGeneration) or type(self.revision) is not int
            or not 1 <= self.revision <= MODEL_CONFIGURATION_MAX_REVISION
            or self.timeout_seconds != self.generation.timeout_seconds
            or self.temperature != self.generation.temperature
        ):
            raise ValueError("任务模型预算与生成快照不一致")

    def to_canonical_object(self) -> dict[str, object]:
        """完整快照随现有输入制品传递；端点、凭据和私有思考均不进入制品。"""
        result = asdict(self)
        result.update(timeout_seconds=_decimal(self.timeout_seconds), temperature=_decimal(self.temperature))
        if self.generation is not None:
            result["generation"] = {**asdict(self.generation), **{
                name: _decimal(getattr(self.generation, name)) for name in _DECIMAL_GENERATION_FIELDS
            }}
        return result

    @classmethod
    def from_canonical_object(cls, value: object) -> "TaskModelBinding":
        """只读取完整快照；拒绝额外字段、非规范数值或部分策略。"""
        if not isinstance(value, dict) or set(value) != {item.name for item in fields(cls)}:
            raise ValueError("任务模型快照字段无效")
        try:
            generation = value["generation"]
            if generation is not None:
                if (not isinstance(generation, dict)
                        or set(generation) != {item.name for item in fields(ModelGeneration)}):
                    raise ValueError("模型生成快照不完整")
                generation = ModelGeneration.from_object({**generation, **{
                    name: float(generation[name]) for name in _DECIMAL_GENERATION_FIELDS
                }})
            result = cls(**{**value, "generation": generation,
                            "timeout_seconds": float(value["timeout_seconds"]),
                            "temperature": float(value["temperature"])})
        except (TypeError, KeyError, OverflowError):
            raise ValueError("任务模型快照无效") from None
        if result.to_canonical_object() != value:
            raise ValueError("任务模型快照数值不规范")
        return result


@dataclass(frozen=True, slots=True)
class GenerationCapabilities:
    """模板支持的模式和续推能力，由协议提供方声明，供展示、准备及调用共用。"""

    modes: tuple[ReasoningMode, ...] = (ReasoningMode.OFF,)
    preserve_thinking: bool = False
    tools: bool = False
    structured_output: bool = False

    def __post_init__(self) -> None:
        """模式必须唯一且有序，避免相同能力产生多个快照身份。"""
        if not all(type(flag) is bool for flag in (self.preserve_thinking, self.tools, self.structured_output)):
            raise ValueError("模型能力须为布尔值")
        if not self.modes or self.modes != tuple(mode for mode in ReasoningMode if mode in self.modes):
            raise ValueError("模型支持的思考模式无效")

    @property
    def default_mode(self) -> ReasoningMode:
        """优先常规推理模式，没有推理能力时沿用首个可用模式。"""
        return ReasoningMode.MEDIUM if ReasoningMode.MEDIUM in self.modes else self.modes[0]

    def validate(self, generation: ModelGeneration) -> None:
        """不静默忽略用户选择的推理或历史保留参数。"""
        if generation.mode not in self.modes:
            raise ValueError("该服务不支持所选思考模式")
        if generation.preserve_thinking and not self.preserve_thinking:
            raise ValueError("该服务不支持保留内部续推材料")


ALL_GENERATION_CAPABILITIES = GenerationCapabilities(tuple(ReasoningMode), True, tools=True, structured_output=True)
type ModelRegistration = tuple[str, int | None, GenerationCapabilities | None]


def initial_model_generations(
    context_length: int | None = None, capabilities: GenerationCapabilities = ALL_GENERATION_CAPABILITIES,
) -> tuple[ModelGeneration, ...]:
    """常规窗口沿用原档位，短窗口按原比例分配输出，最高档保留一半容量给输入。"""
    defaults = (
        (ReasoningMode.OFF, 8192, 180.0),
        (ReasoningMode.LOW, 16384, 240.0),
        (ReasoningMode.MEDIUM, 24576, 300.0),
        (ReasoningMode.XHIGH, 32768, 480.0),
    )
    standard_window = 2 * defaults[-1][1]
    window = standard_window if context_length is None else min(context_length, standard_window)
    if window < 2:
        raise ValueError("模型窗口至少须容纳一个输入和一个输出 Token")
    return tuple(ModelGeneration(
        mode=mode, max_output_tokens=max(1, window * tokens // standard_window), timeout_seconds=timeout,
        temperature=0.7 if mode is ReasoningMode.OFF else 1.0,
        top_p=0.8 if mode is ReasoningMode.OFF else 0.95,
        presence_penalty=1.5 if mode is ReasoningMode.OFF else 0.0,
        top_k=20, min_p=0.0, repetition_penalty=1.0, frequency_penalty=0.0, seed=0,
        preserve_thinking=capabilities.preserve_thinking,
    ) for mode, tokens, timeout in defaults if mode in capabilities.modes)
