"""工作台 OCR HTTP 适配；每个读取和变更均限定当前账号及原授权分区。"""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Literal

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from pydantic import TypeAdapter

from agent_contracts.plugins.ocr import OcrDocument, ocr_html, ocr_text
from business_workbench.accounts import OperationActor
from business_workbench.context import workbench_scope_refs
from business_workbench.http_types import Uuid7
from business_workbench.ocr.contracts import (
    AttemptPage,
    BatchPage,
    BatchRequest,
    BatchView,
    OcrError,
    OcrSelectionRequest,
    QuotaView,
)
from business_workbench.ocr.service import OcrService
from business_workbench.security import request_session
from business_workbench.transport import BUSINESS_WORKBENCH_API_VERSION_ROOT
from internal_plugins.ocr.models import OcrModelOptions

_ROOT = BUSINESS_WORKBENCH_API_VERSION_ROOT + "/ocr"
_BATCH = _ROOT + "/batches/{batch_ref}"
_IMAGE = _BATCH + "/images/{image_ref}"
_RESULT = _IMAGE + "/attempts/{attempt_ref}/result"
_DOCUMENT = TypeAdapter(OcrDocument)


def register_ocr_routes(app: FastAPI, *, service: OcrService | None,
                        revalidate_session: Callable[[Request], Awaitable[None]]) -> None:
    """合同生成与运行注册同一路由；没有运行资源时明确报告不可用。"""

    @app.exception_handler(OcrError)
    async def ocr_error(_request: Request, error: OcrError) -> JSONResponse:
        return JSONResponse({"reason": error.code}, status_code=error.status)

    def runtime() -> OcrService:
        if service is None or not service.accepting:
            raise OcrError("ocr_service_unavailable", 503)
        return service

    def actor(request: Request) -> OperationActor:
        session = request_session(request)
        return OperationActor(session.account_ref, session.organization_context_ref, session.authorization_space_ref,
                              session.department_ref, session.role, workbench_scope_refs(session.role))

    @app.get(_ROOT + "/quota", response_model=QuotaView, operation_id="businessWorkbenchOcrQuota")
    async def quota(request: Request) -> QuotaView:
        current, who = runtime(), actor(request)
        async with current.authorized(who):
            return await current.store.quota(who)

    @app.post(_ROOT + "/batches", response_model=BatchView, status_code=201,
              operation_id="businessWorkbenchCreateOcrBatch")
    async def create(request: Request, body: BatchRequest) -> BatchView:
        current, who = runtime(), actor(request)
        async with current.authorized(who):
            return await current.store.create(body, who, lambda: current.execution(body))

    @app.get(_ROOT + "/models", response_model=OcrModelOptions, operation_id="businessWorkbenchOcrModels")
    async def models(request: Request) -> OcrModelOptions:
        """成员仅查看当前实例允许选择的模型及真实支持模式。"""
        current, who = runtime(), actor(request)
        async with current.authorized(who):
            return await current.models()

    @app.get(_ROOT + "/batches", response_model=BatchPage, operation_id="businessWorkbenchOcrBatches")
    async def batches(request: Request, recycle: bool = False, after_ref: Uuid7 | None = None) -> BatchPage:
        current, who = runtime(), actor(request)
        async with current.authorized(who):
            return await current.store.list_batches(who, recycle=recycle, after=after_ref)

    @app.get(_BATCH, response_model=BatchView, operation_id="businessWorkbenchOcrBatch")
    async def batch(request: Request, batch_ref: Uuid7, recycle: bool = False) -> BatchView:
        current, who = runtime(), actor(request)
        async with current.authorized(who):
            return await current.store.read_batch(batch_ref, who, recycle=recycle)

    @app.put(_IMAGE + "/content", status_code=204, response_class=Response,
             operation_id="businessWorkbenchUploadOcrImage",
             openapi_extra={"requestBody": {"required": True, "content": {
                 "application/octet-stream": {"schema": {"type": "string", "format": "binary"}}}}})
    async def upload(request: Request, batch_ref: Uuid7, image_ref: Uuid7) -> Response:
        current, who = runtime(), actor(request)
        async with current.authorized(who):
            view = await current.store.read_batch(batch_ref, who)
            image = next((item for item in view.images if item.image_ref == image_ref), None)
            if image is None:
                raise OcrError("ocr_not_found", 404)
            if view.submitted_at is not None or image.state == "failed":
                raise OcrError("ocr_upload_closed")
        content = bytearray()
        try:
            if request.headers.get("content-type", "").split(";", 1)[0] != "application/octet-stream":
                raise OcrError("ocr_content_type_invalid", 415)
            async with asyncio.timeout(30):
                async for chunk in request.stream():
                    if len(content) + len(chunk) > min(image.size_bytes, current.store.limits.max_image_bytes):
                        raise OcrError("ocr_image_too_large", 413)
                    content.extend(chunk)
            await revalidate_session(request)
            async with current.authorized(who):
                await current.store.upload(batch_ref, image_ref, bytes(content), who)
        except (OcrError, TimeoutError) as error:
            code = error.code if isinstance(error, OcrError) else "ocr_upload_timeout"
            # 只释放尚未接受的图片；重复上传不能破坏已保存原图或成功历史。
            async with current.authorized(who):
                await current.store.reject_upload(batch_ref, image_ref, who, code)
            if isinstance(error, TimeoutError):
                raise OcrError(code, 408) from None
            raise
        return Response(status_code=204)

    @app.post(_BATCH + "/submit", response_model=BatchView, operation_id="businessWorkbenchSubmitOcrBatch")
    async def submit(request: Request, batch_ref: Uuid7) -> BatchView:
        current, who = runtime(), actor(request)
        async with current.authorized(who):
            await current.store.submit(batch_ref, who)
            current.notify()
            return await current.store.read_batch(batch_ref, who)

    @app.post(_IMAGE + "/retry", response_model=BatchView, operation_id="businessWorkbenchRetryOcrImage")
    async def retry(request: Request, batch_ref: Uuid7, image_ref: Uuid7) -> BatchView:
        current, who = runtime(), actor(request)
        async with current.authorized(who):
            await current.store.retry(batch_ref, image_ref, who)
            current.notify()
            return await current.store.read_batch(batch_ref, who)

    @app.post(_IMAGE + "/recognize", response_model=BatchView, operation_id="businessWorkbenchRecognizeOcrImage")
    async def recognize(request: Request, batch_ref: Uuid7, image_ref: Uuid7,
                        body: OcrSelectionRequest) -> BatchView:
        """明确使用新配置识别，追加尝试而不覆盖旧模型、结果或失败记录。"""
        current, who = runtime(), actor(request)
        async with current.authorized(who):
            await current.store.retry(batch_ref, image_ref, who, lambda: current.execution(body))
            current.notify()
            return await current.store.read_batch(batch_ref, who)

    @app.post(_BATCH + "/cancel", status_code=204, response_class=Response,
              operation_id="businessWorkbenchCancelOcrBatch")
    async def cancel(request: Request, batch_ref: Uuid7) -> Response:
        await runtime().cancel(batch_ref, actor(request), request_trace_id=request.state.trace_id)
        return Response(status_code=204)

    @app.delete(_BATCH, status_code=204, response_class=Response, operation_id="businessWorkbenchDeleteOcrBatch")
    async def delete(request: Request, batch_ref: Uuid7) -> Response:
        await runtime().delete(batch_ref, actor(request), request_trace_id=request.state.trace_id)
        return Response(status_code=204)

    @app.post(_BATCH + "/restore", response_model=BatchView, operation_id="businessWorkbenchRestoreOcrBatch")
    async def restore(request: Request, batch_ref: Uuid7) -> BatchView:
        current, who = runtime(), actor(request)
        async with current.authorized(who):
            await current.store.restore(batch_ref, who)
            return await current.store.read_batch(batch_ref, who)

    @app.get(_IMAGE + "/content", response_class=Response, operation_id="businessWorkbenchOcrOriginal",
             responses={200: {"content": {"image/png": {}, "image/jpeg": {}}}})
    async def original(request: Request, batch_ref: Uuid7, image_ref: Uuid7) -> Response:
        current, who = runtime(), actor(request)
        async with current.authorized(who):
            content, media_type = await current.store.image_content(batch_ref, image_ref, who)
            return Response(content, media_type=media_type, headers={"Cache-Control": "no-store"})

    @app.get(_IMAGE + "/attempts", response_model=AttemptPage, operation_id="businessWorkbenchOcrAttempts")
    async def attempts(request: Request, batch_ref: Uuid7, image_ref: Uuid7,
                       after_ref: Uuid7 | None = None) -> AttemptPage:
        current, who = runtime(), actor(request)
        async with current.authorized(who):
            return await current.store.attempts(batch_ref, image_ref, who, after=after_ref)

    @app.get(_RESULT, response_model=OcrDocument, operation_id="businessWorkbenchOcrResult")
    async def result(request: Request, batch_ref: Uuid7, image_ref: Uuid7, attempt_ref: Uuid7) -> OcrDocument:
        current, who = runtime(), actor(request)
        async with current.authorized(who):
            raw = await current.store.result(batch_ref, image_ref, attempt_ref, who)
            return _DOCUMENT.validate_json(raw, strict=True)

    @app.get(_RESULT + "/export", response_class=Response, operation_id="businessWorkbenchExportOcrResult")
    async def export(request: Request, batch_ref: Uuid7, image_ref: Uuid7, attempt_ref: Uuid7,
                     format: Literal["text", "html", "json"]) -> Response:
        current, who = runtime(), actor(request)
        async with current.authorized(who):
            raw = await current.store.result(batch_ref, image_ref, attempt_ref, who)
            document = _DOCUMENT.validate_json(raw, strict=True)
            if format == "json":
                content, media, extension = raw, "application/json", "json"
            elif format == "html":
                content, media, extension = ocr_html(document).encode("utf-8"), "text/html", "html"
            else:
                content, media, extension = ocr_text(document).encode("utf-8"), "text/plain", "txt"
            return Response(content, media_type=media, headers={"Cache-Control": "no-store",
                "Content-Disposition": f'attachment; filename="ocr-{attempt_ref}.{extension}"'})
