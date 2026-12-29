"""单图引擎端口及 Unlimited-OCR-2 受控 HTTP 适配器；引擎变化不泄露给宿主。"""

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.knowledge.primitives import require_uuidv7_v1
from agent_contracts.observability.diagnostics import DiagnosticEmitter, UpstreamDiagnosticContext
from agent_contracts.observability.ocr import emit_ocr_phase, ocr_finish_reason
from agent_contracts.plugins.models import PluginBinaryResource, PluginCallContext
from agent_contracts.plugins.ocr import OcrDocument
from agent_contracts.runtime.native_model import read_json_object
from internal_plugins.ocr.models import NativeOcrParameters, OcrExecutionSelection
from internal_plugins.ocr.parser import parse_blocks
from safe_upstream import (
    SafeUpstreamBinaryClientPort,
    SafeUpstreamHttpStatusError,
    SafeUpstreamPolicy,
    SensitiveRequestHeaders,
    UpstreamBinaryLimits,
)


class OcrEngineError(ValueError):
    """只有固定失败码可以穿过引擎边界，原生错误正文不得成为用户提示。"""

    def __init__(self, code: str, *, reason: str | None = None) -> None:
        super().__init__(code)
        self.code, self.reason = code, reason or code


class EngineIdentity(BaseModel):
    """每次尝试固定的远端身份；服务每次响应都必须提供相同的模型、运行和预处理修订。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    model_revision: str = Field(pattern=r"^[0-9a-f]{40}$")
    runtime_revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    preprocessing_revision: str = Field(min_length=1, max_length=128)
    parameters_json: str = Field(min_length=2, max_length=4096)


class NativeResponse(BaseModel):
    """原生服务仅返回必要文本和结束信息，不传回 token 列表或临时文件路径。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    identity: EngineIdentity
    text: str = Field(max_length=1024 * 1024)
    finish_reason: str = Field(min_length=1, max_length=64)
    num_pages_out: int = Field(ge=0, le=100)
    expected_pages: int = Field(ge=0, le=100)
    elapsed_seconds: float = Field(ge=0, le=600, allow_inf_nan=False)


class OcrEnginePort(Protocol):
    """替换实现时保留单图合同；授权、历史及排队不属于引擎。"""

    async def recognize(
        self, resource: PluginBinaryResource, context: PluginCallContext, selection: OcrExecutionSelection
    ) -> OcrDocument:
        """在本次预算内完成一次识别，不自行重试或读取路径。"""
        ...


@dataclass(frozen=True, slots=True)
class UnlimitedOcrEngine:
    """固定一个已授权端点和引擎身份；原生结果校验失败不能冒充正常结果。"""

    client: SafeUpstreamBinaryClientPort
    url: str
    policy: SafeUpstreamPolicy
    authorize_service: Callable[[], SensitiveRequestHeaders]
    diagnostic_emitter: DiagnosticEmitter | None = None

    async def recognize(
        self, resource: PluginBinaryResource, context: PluginCallContext, selection: OcrExecutionSelection
    ) -> OcrDocument:
        """复用受控客户端截止预算；连接取消由服务检测后释放其自有推理进程。"""
        parameters = selection.parameters
        if not isinstance(parameters, NativeOcrParameters):
            raise OcrEngineError("ocr_selection_invalid")
        native_parameters = parameters.model_dump(exclude={"adapter", "timeout_seconds"})
        identity = EngineIdentity(
            model_revision=selection.model.model_revision,
            runtime_revision=selection.model.runtime_revision,
            preprocessing_revision=selection.model.preprocessing_revision,
            parameters_json=dumps_canonical_json(native_parameters),
        )
        request_headers = dict(self.authorize_service().items())
        request_headers["X-Ocr-Parameters"] = identity.parameters_json
        try:
            trace = require_uuidv7_v1(context.trace_id, field_name="trace_id")
        except ValueError:
            # 对话等宿主保留自己的 trace；原生服务以规范尝试引用关联识别。
            trace = None
        if trace is not None:
            request_headers["X-Trace-Id"] = trace
        headers = SensitiveRequestHeaders(request_headers)
        remaining = min(parameters.timeout_seconds, context.deadline_monotonic - time.monotonic())
        if remaining <= 0:
            raise TimeoutError("ocr_deadline_exceeded")
        try:
            response = await self.client.post_binary_object(
                self.url,
                resource.content,
                policy=self.policy,
                limits=UpstreamBinaryLimits(total_deadline_seconds=remaining, success_response_bytes=2 * 1024 * 1024),
                sensitive_headers=headers,
                diagnostic_context=UpstreamDiagnosticContext(trace_id=context.trace_id, operation_id="ocr.recognize"),
            )
        except SafeUpstreamHttpStatusError as error:
            if error.http_status in (401, 403):
                raise OcrEngineError("ocr_service_access_denied") from None
            code = error.response_data.get("detail")
            # 原生服务的失败词汇只在适配器内转换，宿主不依赖某个引擎的错误命名。
            failures = {
                "image_invalid": "ocr_image_invalid",
                "output_too_large": "ocr_result_too_large",
                "inference_failed": "ocr_inference_failed",
                "ocr_deadline_exceeded": "ocr_deadline_exceeded",
                "ocr_engine_busy": "ocr_engine_busy",
                "ocr_worker_failed": "ocr_worker_failed",
            }
            reason = failures.get(code, "ocr_engine_failed") if isinstance(code, str) else "ocr_engine_failed"
            emit_ocr_phase(self.diagnostic_emitter, context.trace_id, "engine", "failed", reason=reason)
            raise OcrEngineError(reason) from None
        try:
            native = NativeResponse.model_validate(dict(response.data))
        except ValidationError:
            emit_ocr_phase(self.diagnostic_emitter, context.trace_id, "response", "failed",
                           reason="native_response_invalid")
            raise
        if native.identity != identity:
            emit_ocr_phase(self.diagnostic_emitter, context.trace_id, "response", "failed",
                           reason="ocr_engine_revision_changed")
            raise OcrEngineError("ocr_engine_revision_changed")
        emit_ocr_phase(self.diagnostic_emitter, context.trace_id, "engine", "completed",
                       finish_reason=ocr_finish_reason(native.finish_reason),
                       duration_ms=int(native.elapsed_seconds * 1000))
        checking = time.monotonic()
        parsed = parse_blocks(native.text)
        warnings = list(parsed.warnings)
        if native.finish_reason != "stop":
            warnings.append("output_truncated" if native.finish_reason == "length" else "abnormal_finish")
        if native.num_pages_out != 1 or native.expected_pages != 1:
            warnings.append("page_count_invalid")
        emit_ocr_phase(self.diagnostic_emitter, context.trace_id, "validation", "degraded" if warnings else "completed",
                       reason=warnings[0] if warnings else None, block_count=len(parsed.blocks),
                       unsupported_blocks=parsed.unsupported, equation_blocks=parsed.equations,
                       duration_ms=int((time.monotonic() - checking) * 1000))
        return OcrDocument(
            parsed.blocks,
            native.text,
            identity.model_revision,
            identity.runtime_revision,
            identity.preprocessing_revision,
            dumps_canonical_json(read_json_object(identity.parameters_json)),
            native.finish_reason,
            tuple(dict.fromkeys(warnings)),
            native.elapsed_seconds,
        )
