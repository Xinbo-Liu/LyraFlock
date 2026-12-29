"""会话附件的共同 HTTP 适配；部署入口提供各自的认证上下文与路由前缀。"""

from collections.abc import AsyncIterator, Awaitable, Callable
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

from app.application.conversation.errors import ConversationServiceError
from app.application.conversation.use_case_ports import ConversationUseCasePort
from app.http.request_limits import BoundedJsonRoute
from app.request_contracts import validate_query_contract
from app.schemas.attachments import AttachmentCreate, AttachmentData
from app.schemas.common import WireSafeRef
from app.schemas.context import TrustedContext
from app.schemas.response import ErrorCode, ResponseEnvelope, success_envelope

type AttachmentEnvelope = ResponseEnvelope[AttachmentData]
_BINARY = {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}}


def create_attachment_router(
    service: ConversationUseCasePort,
    path: str,
    id_prefix: str,
    context: Callable[[Request, bool], TrustedContext],
    revalidate: Callable[[Request], Awaitable[None]] | None = None,
) -> APIRouter:
    """原件使用原始 HTTP 字节，前后端共用元数据合同及错误语义。"""
    router = APIRouter(prefix=path + "/attachments", tags=["conversations"], route_class=BoundedJsonRoute)

    def trusted(request: Request, write: bool) -> TrustedContext:
        validate_query_contract(request, frozenset(), ErrorCode.CONVERSATION_INVALID)
        return context(request, write)

    @router.post("", operation_id=id_prefix + "RegisterAttachment")
    async def register(request: Request, conversation_id: WireSafeRef, payload: AttachmentCreate) -> AttachmentEnvelope:
        actor = trusted(request, True)
        data = await service.attachments.register(actor, conversation_id, payload)
        return success_envelope(actor.trace_id, data)

    @router.get("/{attachment_ref}", operation_id=id_prefix + "ReadAttachment")
    async def status(request: Request, conversation_id: WireSafeRef, attachment_ref: WireSafeRef) -> AttachmentEnvelope:
        actor = trusted(request, False)
        data = await service.attachments.get(actor, conversation_id, attachment_ref)
        return success_envelope(actor.trace_id, data)

    @router.post(
        "/{attachment_ref}/content",
        operation_id=id_prefix + "UploadAttachment",
        openapi_extra={"requestBody": {"required": True, "content": _BINARY}},
    )
    async def upload(request: Request, conversation_id: WireSafeRef, attachment_ref: WireSafeRef) -> AttachmentEnvelope:
        actor = trusted(request, True)
        if [value.strip().lower() for value in request.headers.getlist("content-type")] != ["application/octet-stream"]:
            raise ConversationServiceError(ErrorCode.UNSUPPORTED_MEDIA_TYPE)
        lengths = request.headers.getlist("content-length")
        if lengths and (
            len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdecimal() or len(lengths[0]) > 20
        ):
            raise ConversationServiceError(ErrorCode.REQUEST_BODY_INVALID)

        async def body() -> AsyncIterator[bytes]:
            async for chunk in request.stream():
                yield chunk
            if revalidate is not None:
                await revalidate(request)

        data = await service.attachments.upload(
            actor, conversation_id, attachment_ref, body(), int(lengths[0]) if lengths else None
        )
        return success_envelope(actor.trace_id, data)

    @router.get(
        "/{attachment_ref}/content",
        operation_id=id_prefix + "DownloadAttachment",
        response_class=StreamingResponse,
        responses={200: {"content": _BINARY}},
    )
    async def download(
        request: Request, conversation_id: WireSafeRef, attachment_ref: WireSafeRef
    ) -> StreamingResponse:
        data, stream = await service.attachments.download(trusted(request, False), conversation_id, attachment_ref)
        return StreamingResponse(
            stream,
            media_type="application/octet-stream",
            headers={
                "Cache-Control": "no-store",
                "Content-Length": str(data.size_bytes),
                "X-Content-Type-Options": "nosniff",
                "Content-Disposition": "attachment; filename*=UTF-8''" + quote(data.filename, safe=""),
            },
        )

    return router
