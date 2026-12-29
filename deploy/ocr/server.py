"""受控二进制入口与单工作进程生命周期；不接入账号、历史库或请求指定的文件路径。"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hmac
import json
import logging
import multiprocessing
import time
from collections.abc import AsyncIterator, Callable
from multiprocessing.connection import Connection
from pathlib import Path
from typing import Any, TypeVar
from uuid import UUID

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from deploy.ocr.worker import run_worker

# 服务阶段日志沿用 Uvicorn 处理器。
_LOGGER = logging.getLogger("uvicorn.error.ocr")
_REQUEST_BYTES = 10 * 1024 * 1024
_T = TypeVar("_T")


def _attempt_trace(request: Request | None) -> str:
    """仅从已认证的识别请求取得可写入服务日志的尝试引用。"""
    value = request.headers.get("x-trace-id", "") if request is not None else ""
    if len(value) == 36:
        try:
            parsed = UUID(value)
        except ValueError:
            pass
        else:
            if parsed.version == 7 and str(parsed) == value:
                return value
    return "-"


class RuntimeConfiguration(BaseModel):
    """部署时冻结模型身份与参数上限；请求参数由实例策略固定，token 使用独立 Secret。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    model_revision: str = Field(pattern=r"^[0-9a-f]{40}$")
    runtime_revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    preprocessing_revision: str = Field(pattern=r"^unlimited-single-image-rgb-exif-v1$")
    parameters_json: str
    max_pixels: int = Field(default=20000000, ge=1, le=20000000)
    memory_fraction: float = Field(default=0.5, gt=0, le=1)

    def identity(self, parameters_json: str | None = None) -> dict[str, str]:
        """识别响应返回实际参数；info 返回部署上限，路径和访问 Secret 不在协议中。"""
        return {"model_revision": self.model_revision, "runtime_revision": self.runtime_revision,
                "preprocessing_revision": self.preprocessing_revision,
                "parameters_json": self.parameters_json if parameters_json is None else parameters_json}

    def parameters(self) -> dict[str, int]:
        """校验单图推理资源上限，不能由请求提高服务端允许的预算。"""
        value = json.loads(self.parameters_json)
        if (not isinstance(value, dict) or set(value) != {"max_crops", "max_new_tokens", "max_page_tokens"}
                or any(type(item) is not int for item in value.values()) or value["max_page_tokens"] != 0
                or not 1 <= value["max_crops"] <= 16 or not 1 <= value["max_new_tokens"] <= 16384
                or json.dumps(value, sort_keys=True, ensure_ascii=False,
                              separators=(",", ":")) != self.parameters_json):
            raise ValueError("ocr_parameters_invalid")
        return value

    def request_parameters(self, encoded: str) -> dict[str, int]:
        """只接受完整有界的参数对象，不从部署上限猜测缺失的实际参数。"""
        if len(encoded) > 4096:
            raise ValueError("ocr_parameters_invalid")
        value = json.loads(encoded)
        limits = self.parameters()
        if (not isinstance(value, dict) or set(value) != set(limits)
                or any(type(item) is not int for item in value.values())
                or value["max_page_tokens"] != 0
                or any(not 1 <= value[key] <= limits[key] for key in ("max_crops", "max_new_tokens"))
                or json.dumps(value, sort_keys=True, separators=(",", ":")) != encoded):
            raise ValueError("ocr_parameters_invalid")
        return value


class NativeWorker:
    """只拥有本服务创建的进程；失败关闭期间不接收下一张图片。"""

    def __init__(self, configuration: RuntimeConfiguration, model_directory: Path) -> None:
        self.configuration, self.model_directory = configuration, model_directory
        configuration.parameters()
        self.process: multiprocessing.process.BaseProcess | None = None
        self.connection: Connection | None = None
        self.lock = asyncio.Lock()
        self.closing = False
        self._pipe_task: asyncio.Task[Any] | None = None

    async def _pipe_io(self, operation: Callable[..., _T], *arguments: object) -> _T:
        """持有实际管道线程；取消后由 stop 终止进程并等待线程退出，再关闭端口。"""
        pending = asyncio.create_task(asyncio.to_thread(operation, *arguments))
        self._pipe_task = pending
        result = await asyncio.shield(pending)
        self._pipe_task = None
        return result

    async def start(self, request: Request | None = None) -> None:
        """模型加载有独立预算；识别请求断连或加载失败时回收已启动进程。"""
        if self.closing:
            raise RuntimeError("ocr_service_stopping")
        if self.process is not None:
            return
        context = multiprocessing.get_context("spawn")
        parent, child = context.Pipe(duplex=True)
        process = context.Process(target=run_worker, args=(child, str(self.model_directory),
            self.configuration.max_pixels, self.configuration.memory_fraction), daemon=True)
        self.connection, self.process = parent, process
        started = time.monotonic()
        try:
            process.start()
            child.close()
            response = await self.receive(120, request)
            if response != {"ready": True}:
                raise RuntimeError("ocr_model_load_failed")
            _LOGGER.info("stage=loaded trace_id=%s elapsed_seconds=%.3f",
                         _attempt_trace(request), time.monotonic() - started)
        except BaseException as failure:
            child.close()
            await self.stop(failure)
            raise

    async def receive(self, seconds: float, request: Request | None = None) -> dict[str, Any]:
        """等待原进程的有界响应；连接断开和截止时间均触发拥有者回收该进程。"""
        connection = self.connection
        if connection is None or self.process is None:
            raise RuntimeError("ocr_worker_unavailable")
        async with asyncio.timeout(seconds):
            while not connection.poll():
                if not self.process.is_alive():
                    raise RuntimeError("ocr_worker_exited")
                if request is not None and await request.is_disconnected():
                    raise asyncio.CancelledError
                await asyncio.sleep(0.2)
            encoded = await self._pipe_io(connection.recv_bytes, 2 * 1024 * 1024)
            response = json.loads(encoded)
            if not isinstance(response, dict):
                raise ValueError("ocr_worker_response_invalid")
            return response

    async def stop(self, failure: BaseException | None = None) -> None:
        """终止进程并等待进程、管道线程全部退出，再关闭句柄；重复取消保留原控制异常。"""
        async def reap() -> None:
            process = self.process
            if process is not None and process.pid is not None:
                if process.is_alive():
                    process.terminate()
                await asyncio.to_thread(process.join, 5)
                if process.is_alive():
                    process.kill()
                    await asyncio.to_thread(process.join, 5)
                if process.is_alive():
                    self.closing = True
                    raise RuntimeError("ocr_worker_cleanup_pending")
            if self._pipe_task is not None:
                await asyncio.gather(self._pipe_task, return_exceptions=True)
                self._pipe_task = None
            if process is not None and process.pid is not None:
                process.close()
            if self.connection is not None:
                self.connection.close()
            self.process, self.connection = None, None

        cleanup = asyncio.create_task(reap())
        cancellation = None
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError as error:
                cancellation = cancellation or error
        cleanup.result()
        if isinstance(failure, BaseExceptionGroup):
            failure = failure.subgroup((asyncio.CancelledError, KeyboardInterrupt, SystemExit))
        if cancellation is not None and not isinstance(
            failure, (asyncio.CancelledError, KeyboardInterrupt, SystemExit, BaseExceptionGroup)
        ):
            raise cancellation

    async def recognize(self, content: bytes, request: Request, parameters_json: str) -> dict[str, Any]:
        """给前次断连清理一个有界交接窗口；清理未完成前绝不加载或执行下一张图片。"""
        if self.closing:
            raise HTTPException(409, "ocr_engine_busy")
        try:
            async with asyncio.timeout(12):
                await self.lock.acquire()
        except TimeoutError:
            raise HTTPException(409, "ocr_engine_busy") from None
        try:
            if self.closing:
                raise HTTPException(409, "ocr_engine_busy")
            if await request.is_disconnected():
                raise asyncio.CancelledError
            try:
                async with asyncio.timeout(600):
                    await self.start(request)
                    connection = self.connection
                    if connection is None:
                        raise RuntimeError("ocr_worker_unavailable")
                    await self._pipe_io(connection.send_bytes, parameters_json.encode("ascii"))
                    await self._pipe_io(connection.send_bytes, content)
                    response = await self.receive(600, request)
                    if "error" in response:
                        code = response["error"]
                        if code not in {"image_invalid", "output_too_large", "inference_failed"}:
                            code = "inference_failed"
                        if code == "inference_failed":
                            await self.stop()
                        raise HTTPException(422 if code == "image_invalid" else 502, code)
                    return {**response, "identity": self.configuration.identity(parameters_json)}
            except HTTPException:
                raise
            except BaseException as failure:
                await self.stop(failure)
                raise
        finally:
            self.lock.release()


def create_application(configuration: RuntimeConfiguration, model_directory: Path, token: str) -> FastAPI:
    """实例只绑定本地固定模型；认证先于正文读取，错误响应不包含模型输入或原始异常。"""
    if len(token) < 32 or token != token.strip() or not token.isascii():
        raise ValueError("ocr_service_token_invalid")
    worker = NativeWorker(configuration, model_directory)

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        await worker.start()
        try:
            yield
        finally:
            worker.closing = True
            async with worker.lock:
                await worker.stop()

    application = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    def authenticate(request: Request) -> None:
        value = request.headers.get("authorization", "")
        if not value.isascii() or not hmac.compare_digest(value, "Bearer " + token):
            raise HTTPException(401, "ocr_authentication_failed")

    @application.post("/v1/info")
    async def info(request: Request) -> dict[str, str]:
        authenticate(request)
        return configuration.identity()

    @application.post("/v1/recognize")
    async def recognize(request: Request) -> JSONResponse:
        authenticate(request)
        parameters_json = request.headers.get("x-ocr-parameters", "")
        try:
            configuration.request_parameters(parameters_json)
        except (ValueError, TypeError):
            raise HTTPException(422, "ocr_parameters_invalid") from None
        if request.headers.get("content-type") != "application/octet-stream":
            raise HTTPException(415, "ocr_media_type_invalid")
        content = bytearray()
        try:
            async with asyncio.timeout(30):
                async for chunk in request.stream():
                    if len(content) + len(chunk) > _REQUEST_BYTES:
                        raise HTTPException(413, "ocr_image_too_large")
                    content.extend(chunk)
        except TimeoutError:
            raise HTTPException(408, "ocr_upload_timeout") from None
        if not content:
            raise HTTPException(422, "ocr_image_empty")
        started = time.monotonic()
        outcome = "ocr_worker_failed"
        try:
            response = await worker.recognize(bytes(content), request, parameters_json)
            outcome = "succeeded"
        except asyncio.CancelledError:
            if await request.is_disconnected():
                outcome = "ocr_client_disconnected"
                return JSONResponse({"detail": "ocr_client_disconnected"}, status_code=499)
            outcome = "cancelled"
            raise
        except HTTPException as error:
            outcome = str(error.detail)
            raise
        except TimeoutError:
            outcome = "ocr_deadline_exceeded"
            raise HTTPException(504, "ocr_deadline_exceeded") from None
        except (RuntimeError, EOFError, OSError, ValueError):
            raise HTTPException(502, "ocr_worker_failed") from None
        finally:
            _LOGGER.info("stage=finished trace_id=%s outcome=%s elapsed_seconds=%.3f",
                         _attempt_trace(request), outcome, time.monotonic() - started)
        return JSONResponse(response)

    return application


def main() -> None:
    """显式提供受信配置、模型挂载和 Secret；不从请求或环境推测路径。"""
    parser = argparse.ArgumentParser(description="Unlimited-OCR-2 隔离单图推理服务")
    parser.add_argument("--configuration", type=Path, required=True)
    parser.add_argument("--model-directory", type=Path, required=True)
    parser.add_argument("--token-file", type=Path, required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    configuration = RuntimeConfiguration.model_validate_json(args.configuration.read_bytes())
    application = create_application(configuration, args.model_directory, args.token_file.read_text().strip())
    import uvicorn

    uvicorn.run(application, host=args.host, port=args.port, access_log=False, limit_concurrency=4,
                timeout_graceful_shutdown=10)


if __name__ == "__main__":
    main()
