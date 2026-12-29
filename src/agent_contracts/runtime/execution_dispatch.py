"""外呼前耐久登记的中立合同；执行者绑定登记能力，调用 owner 保留原调用身份。"""

import re
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from enum import StrEnum

from agent_contracts.foundation.references import validate_safe_reference_text
from agent_contracts.runtime.native_model import ModelUsage


class ExternalCallKind(StrEnum):
    """需要在派发前明确登记的执行边界。"""

    MODEL = "model"
    PLUGIN = "plugin"
    KNOWLEDGE_QUERY = "knowledge_query"


@dataclass(frozen=True, slots=True)
class ExternalCallDispatch:
    """原调用引用及完整请求摘要，不保存凭据、问题或模型正文。"""

    kind: ExternalCallKind
    invocation_ref: str
    request_digest: str
    attempt: int = 1

    def __post_init__(self) -> None:
        """拒绝空调用身份或不完整摘要。"""
        if not isinstance(self.kind, ExternalCallKind) or self.attempt != 1:
            raise ValueError("外呼登记必须绑定首次派发")
        validate_safe_reference_text(self.invocation_ref, "invocation_ref")
        if re.fullmatch(r"(?:sha256:)?[0-9a-f]{64}", self.request_digest) is None:
            raise ValueError("外呼登记请求摘要无效")


type DispatchRecorder = Callable[[ExternalCallDispatch], Awaitable[None]]
type ModelUsageRecorder = Callable[[str, ModelUsage], Awaitable[None]]
_RECORDER: ContextVar[DispatchRecorder | None] = ContextVar("execution_dispatch_recorder", default=None)
_USAGE_RECORDER: ContextVar[ModelUsageRecorder | None] = ContextVar("execution_model_usage_recorder", default=None)


@contextmanager
def bind_dispatch_recorder(recorder: DispatchRecorder, *,
                           model_usage_recorder: ModelUsageRecorder | None = None) -> Iterator[None]:
    """绑定本次消息的登记 owner，调用层不取得数据库或 HTTP 依赖。"""
    token = _RECORDER.set(recorder)
    usage_token = _USAGE_RECORDER.set(model_usage_recorder)
    try:
        yield
    finally:
        _RECORDER.reset(token)
        _USAGE_RECORDER.reset(usage_token)


async def record_external_dispatch(dispatch: ExternalCallDispatch) -> None:
    """确认登记完成后才能派发；未知或取消的登记结果不能被视为成功。"""
    recorder = _RECORDER.get()
    if recorder is not None:
        await recorder(dispatch)


async def record_model_usage(invocation_ref: str, usage: ModelUsage) -> None:
    """采用提供方实际返回的 token；缺失值保持缺失，重复回执由原步骤 owner 幂等处理。"""
    recorder = _USAGE_RECORDER.get()
    if recorder is not None:
        await recorder(invocation_ref, usage)
