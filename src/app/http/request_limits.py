"""按正式路由的请求体声明验证传输格式并限制 JSON 解析的内存开销。"""

from collections.abc import Callable, Coroutine
from typing import Any

from fastapi import HTTPException, Request, Response
from fastapi.routing import APIRoute
from starlette.types import Message

from agent_contracts.foundation.strict_json import loads_strict_json

HTTP_REQUEST_BODY_MAX_BYTES = 256 * 1024


def _check_framing(request: Request) -> int | None:
    """长度、传输编码与内容编码只允许一种无歧义的解释。"""
    lengths = request.headers.getlist("content-length")
    transfer = [item.lower().strip() for item in request.headers.getlist("transfer-encoding")]
    if transfer and (transfer != ["chunked"] or lengths or request.scope.get("http_version") != "1.1"):
        raise HTTPException(400)
    if lengths and (
        len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdecimal() or len(lengths[0]) > 20
    ):
        raise HTTPException(400)
    encodings = [item.lower().strip() for item in request.headers.getlist("content-encoding")]
    if encodings and encodings != ["identity"]:
        raise HTTPException(415)
    if len(request.headers.getlist("content-type")) > 1:
        raise HTTPException(400)
    return int(lengths[0]) if lengths else None


class _StrictJsonRequest(Request):
    """FastAPI 完成长度检查后只解析一次正文，拒绝重复键、非法 UTF-8 与非有限数值。"""

    async def json(self) -> object:
        try:
            return loads_strict_json((await self.body()).decode("utf-8"))
        except (ValueError, RecursionError):
            raise HTTPException(400) from None


class BoundedJsonRoute(APIRoute):
    """文件从流式入口消费并遵守各自的容量上限，结构化输入统一执行字节预算。"""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        """在路由处理和数据写入之前拦截有歧义或超限的请求。"""
        handler = super().get_route_handler()
        document = (self.openapi_extra or {}).get("requestBody", {})
        binary = "application/octet-stream" in document.get("content", {})
        structured = self.body_field is not None

        async def bounded(request: Request) -> Response:
            declared = _check_framing(request)
            if not (binary or structured):
                if declared or "transfer-encoding" in request.headers:
                    raise HTTPException(400)
                return await handler(request)
            if not binary and declared is not None and declared > HTTP_REQUEST_BODY_MAX_BYTES:
                raise HTTPException(413)
            media = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if binary and media != "application/octet-stream":
                raise HTTPException(415)
            total = 0

            async def receive() -> Message:
                nonlocal total
                message = await request.receive()
                if message["type"] == "http.request":
                    total += len(message.get("body", b""))
                    if not binary and total > HTTP_REQUEST_BODY_MAX_BYTES:
                        raise HTTPException(413)
                    if declared is not None and (
                        total > declared or not message.get("more_body") and total != declared
                    ):
                        raise HTTPException(400)
                return message

            return await handler(_StrictJsonRequest(request.scope, receive=receive))

        return bounded
