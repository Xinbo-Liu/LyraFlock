"""运行时和宿主共享同一套中立合同，包含消息类型和调用上下文。"""

from agent_contracts.runtime.model_output import (
    ModelContentReceiver,
    ModelContentReceiverError,
    ModelStreamEvent,
    ModelStreamObserver,
    bind_model_content,
    emit_model_content,
    emit_model_stream_event,
    observe_model_stream,
)

__all__ = [
    "ModelContentReceiver",
    "ModelContentReceiverError",
    "ModelStreamEvent",
    "ModelStreamObserver",
    "bind_model_content",
    "emit_model_content",
    "emit_model_stream_event",
    "observe_model_stream",
]
