"""真实自有子进程验证取消回收；不启动 CUDA，也不把 GPU 评测塞入单元测试。"""

import asyncio
import importlib
import multiprocessing
import threading
from multiprocessing.connection import Connection
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastapi import HTTPException

from deploy.ocr import server
from deploy.ocr import worker as ocr_worker


def waiting_worker(connection: Connection, _model: str,
                   _pixels: int, _memory: float) -> None:
    """独立进程仅模拟不可中断推理等待，用于证明父进程的实际终止和回收行为。"""
    connection.send_bytes(b'{"ready":true}')
    connection.recv_bytes()
    multiprocessing.Event().wait()


def failed_worker(connection: Connection, _model: str,
                  _pixels: int, _memory: float) -> None:
    connection.send_bytes(b'{"error":"model_load_failed"}')


def loading_worker(connection: Connection, _model: str,
                   _pixels: int, _memory: float) -> None:
    """停在加载阶段，直到父进程因请求断连而终止。"""
    connection.recv_bytes()


def responding_worker(connection: Connection, _model: str, _pixels: int, _memory: float) -> None:
    """发送完整结果后保留原进程，使父进程能检验接收线程与进程的回收顺序。"""
    connection.send_bytes(b'{"ready":true}')
    connection.recv_bytes()
    connection.recv_bytes()
    connection.send_bytes(b'{"text":"synthetic"}')
    multiprocessing.Event().wait()


def _configuration() -> server.RuntimeConfiguration:
    return server.RuntimeConfiguration(model_revision="a" * 40, runtime_revision="b" * 64,
        preprocessing_revision="unlimited-single-image-rgb-exif-v1",
        parameters_json='{"max_crops":16,"max_new_tokens":16384,"max_page_tokens":0}')


def _pid(worker: server.NativeWorker) -> int | None:
    return worker.process.pid if worker.process is not None else None


def test_client_disconnect_reaps_owned_process_and_next_request_can_reload(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """断开后旧进程实际退出、串行名额释放，下一次显式请求可以创建新的进程。"""
    monkeypatch.setattr(server, "run_worker", waiting_worker)
    class Client:
        disconnected = False

        async def is_disconnected(self) -> bool:
            return self.disconnected

    async def scenario() -> None:
        worker = server.NativeWorker(_configuration(), tmp_path)
        await worker.start()
        try:
            assert worker.process is not None
            previous = worker.process.pid
            request = Client()
            receive = worker.receive

            async def disconnect_after_dispatch(seconds: float, current_request: Any = None) -> dict[str, Any]:
                request.disconnected = True
                return await receive(seconds, current_request)

            monkeypatch.setattr(worker, "receive", disconnect_after_dispatch)
            with pytest.raises(asyncio.CancelledError):
                await worker.recognize(b"synthetic", cast("Any", request), _configuration().parameters_json)
            assert request.disconnected
            assert _pid(worker) is None and worker.connection is None and not worker.lock.locked()
            assert previous not in {process.pid for process in multiprocessing.active_children()}
            monkeypatch.setattr(worker, "receive", receive)
            await worker.start()
            assert worker.process is not None and worker.process.pid != previous
        finally:
            await worker.stop()
    asyncio.run(scenario())


def test_failed_model_initialization_does_not_leave_worker_or_pipe(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """启动失败关闭同一自有资源，不能把加载错误当成就绪。"""
    monkeypatch.setattr(server, "run_worker", failed_worker)
    async def scenario() -> None:
        worker = server.NativeWorker(_configuration(), tmp_path)
        with pytest.raises(RuntimeError, match="ocr_model_load_failed"):
            await worker.start()
        assert worker.process is None and worker.connection is None
    asyncio.run(scenario())


def test_client_disconnect_during_model_reload_reaps_owned_process(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """上一图回收后的冷重载也遵守请求断连，不能等满模型加载预算才释放。"""
    monkeypatch.setattr(server, "run_worker", loading_worker)

    async def scenario() -> None:
        worker = server.NativeWorker(_configuration(), tmp_path)
        observed: list[int] = []

        class Disconnected:
            async def is_disconnected(self) -> bool:
                pid = _pid(worker)
                if pid is None:
                    return False
                observed.append(pid)
                return True

        with pytest.raises(asyncio.CancelledError):
            await worker.recognize(b"synthetic", cast("Any", Disconnected()), _configuration().parameters_json)
        assert worker.process is None and worker.connection is None and not worker.lock.locked()
        assert observed and all(pid not in {child.pid for child in multiprocessing.active_children()}
                                for pid in observed)

    asyncio.run(scenario())


def test_queued_request_rechecks_closing_after_acquiring_worker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """排队期间关闭或断连的请求不再派发；未开始工作时取消保留空闲暖进程。"""
    sent: list[bytes] = []

    class ConnectionStub:
        def send_bytes(self, content: bytes) -> None:
            sent.append(content)

    class Client:
        disconnected = False

        async def is_disconnected(self) -> bool:
            return self.disconnected

    async def ready_response(_seconds: float, _request: Any = None) -> dict[str, Any]:
        return {"text": "synthetic"}

    async def scenario() -> None:
        worker = server.NativeWorker(_configuration(), tmp_path)
        worker.process = cast("Any", object())
        worker.connection = cast("Connection", ConnectionStub())
        process, connection = worker.process, worker.connection
        request = Client()
        monkeypatch.setattr(worker, "receive", ready_response)
        await worker.lock.acquire()
        pending = asyncio.create_task(
            worker.recognize(b"synthetic", cast("Any", request), _configuration().parameters_json)
        )
        await asyncio.sleep(0)
        worker.closing = True
        worker.lock.release()
        with pytest.raises(HTTPException) as caught:
            await pending
        assert caught.value.status_code == 409 and caught.value.detail == "ocr_engine_busy"
        assert not sent and not worker.lock.locked()
        with pytest.raises(RuntimeError, match="ocr_service_stopping"):
            await worker.start()

        worker.closing = False
        await worker.lock.acquire()
        pending = asyncio.create_task(
            worker.recognize(b"synthetic", cast("Any", request), _configuration().parameters_json)
        )
        await asyncio.sleep(0)
        request.disconnected = True
        worker.lock.release()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert not sent and not worker.lock.locked()
        assert worker.process is process and worker.connection is connection
        request.disconnected = False
        response = await worker.recognize(b"synthetic", cast("Any", request), _configuration().parameters_json)
        assert response["text"] == "synthetic" and sent == [_configuration().parameters_json.encode(), b"synthetic"]
        assert worker.process is process and worker.connection is connection

    asyncio.run(scenario())


@pytest.mark.parametrize("phase", ["loading", "send", "receive"])
def test_repeated_cancellation_waits_for_owned_threads_before_closing_handles(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, phase: str,
) -> None:
    """真实 join、发送与接收线程结束前，重复取消不能关闭其句柄或交还串行名额。"""
    monkeypatch.setattr(server, "run_worker", loading_worker if phase == "loading" else responding_worker)

    class Client:
        async def is_disconnected(self) -> bool:
            return False

    async def scenario() -> None:
        worker = server.NativeWorker(_configuration(), tmp_path)
        started, entered, joined = asyncio.Event(), asyncio.Event(), asyncio.Event()
        release, finished = threading.Event(), threading.Event()
        loop = asyncio.get_running_loop()
        receive = worker.receive

        async def observed_receive(seconds: float, request: Any = None) -> dict[str, Any]:
            started.set()
            return await receive(seconds, request)

        monkeypatch.setattr(worker, "receive", observed_receive)
        pending: asyncio.Task[Any]
        if phase == "loading":
            pending = asyncio.create_task(worker.start())
            await asyncio.wait_for(started.wait(), 3)
        else:
            await worker.start()
            pending = asyncio.create_task(worker.recognize(b"synthetic", cast("Any", Client()),
                                                          _configuration().parameters_json))
        process, connection = worker.process, worker.connection
        assert process is not None and connection is not None
        pid = process.pid
        target, method = ((process, "join") if phase == "loading" else
                          (connection, "send_bytes" if phase == "send" else "recv_bytes"))
        operation = getattr(target, method)

        def delayed(*arguments: Any) -> Any:
            loop.call_soon_threadsafe(entered.set)
            try:
                if not release.wait(5):
                    raise TimeoutError("owned_thread_gate_expired")
                return operation(*arguments)
            finally:
                finished.set()

        monkeypatch.setattr(target, method, delayed)
        join = process.join

        def observed_join(*arguments: Any) -> None:
            join(*arguments)
            loop.call_soon_threadsafe(joined.set)

        if phase != "loading":
            monkeypatch.setattr(process, "join", observed_join)
        try:
            if phase != "loading":
                await asyncio.wait_for(entered.wait(), 3)
            pending.cancel("first cancellation")
            await asyncio.wait_for((entered if phase == "loading" else joined).wait(), 3)
            pending.cancel("second cancellation")
            await asyncio.sleep(0)
            assert not pending.done() and connection.fileno() >= 0 and not finished.is_set()
            if phase != "loading":
                assert worker.lock.locked()
            release.set()
            with pytest.raises(asyncio.CancelledError, match="^first cancellation$"):
                await pending
            assert finished.is_set() and connection.closed
            assert worker.process is None and worker.connection is None and not worker.lock.locked()
            assert pid not in {child.pid for child in multiprocessing.active_children()}
        finally:
            release.set()
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
            await worker.stop()

    asyncio.run(scenario())


def test_decoder_assembly_rejects_foreign_model_before_import(monkeypatch: pytest.MonkeyPatch) -> None:
    """只从已加载的固定模型同包装配一次；错误身份不能触发动态加载。"""
    package = "transformers_modules.synthetic"
    calls: list[tuple[str, str]] = []

    def score(*_arguments: object) -> None:
        pass

    score.__module__ = package + ".modeling_deepseekv2"
    decoder = SimpleNamespace(__name__=score.__module__, _block_scores_infer=score,
                              _ACT_CLAMP=10000.0, _SCORE_NEG=-1e9)

    def load(name: str, *, package: str) -> SimpleNamespace:
        calls.append((name, package))
        return decoder

    monkeypatch.setattr(importlib, "import_module", load)
    for name, module in (("OtherModel", package + ".modeling_unlimitedocr"),
                         ("UnlimitedOCRForCausalLM", "untrusted.modeling_unlimitedocr"),
                         ("UnlimitedOCRForCausalLM", package + ".other")):
        model = type(name, (), {"__module__": module})()
        with pytest.raises(ValueError, match="ocr_model_class_invalid"):
            ocr_worker._load_decoder_module(model)
    assert calls == []
    model = type("UnlimitedOCRForCausalLM", (), {"__module__": package + ".modeling_unlimitedocr"})()
    assert ocr_worker._load_decoder_module(model) is decoder
    assert calls == [(".modeling_deepseekv2", package)]
