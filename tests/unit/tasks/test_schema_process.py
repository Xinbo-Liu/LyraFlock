"""外部 Schema 子进程的就绪协议、分段时限和缓存边界。"""

import asyncio
import logging
import sys
from collections.abc import Callable
from typing import Any

import pytest

from agent_contracts.runtime.tool_catalog import ToolCatalogError, ToolParameterValidation
from app.application.tools import schema_worker

_POLICY = ToolParameterValidation(mode="isolated")
_SCHEMA = '{"type":"string","title":"private-schema-marker"}'
# 由真实子进程控制管道两端的时序，不加载平台相关的内核隔离模块。
_SCRIPT = """
import sys, time
mode = sys.argv[1]
def send(message):
    sys.stdout.buffer.write(message)
    sys.stdout.buffer.flush()
if mode == "stall":
    time.sleep(10)
if mode in ("bad", "denied"):
    send(b"WRONG\\n" if mode == "bad" else b"BLOCK\\n")
    sys.exit(0)
if mode == "cold":
    time.sleep(0.75)
send(b"READY\\n")
if not sys.stdin.buffer.read():
    sys.exit(1)
if mode == "late":
    time.sleep(0.75)
if mode == "short":
    send(b'{"issues":[]}')
elif mode == "long":
    send(b"x" * 65537 + b"\\n")
else:
    send(b'{"issues":[]}\\n')
if mode == "extra":
    send(b"x")
if mode == "cold":
    time.sleep(0.75)
if mode == "hang":
    time.sleep(10)
if mode == "crash":
    sys.exit(1)
"""


@pytest.fixture
def probe(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], list[int]]:
    """每次启动一个单用途解释器，记录父进程下发的字节数，隔离成功缓存。"""
    create = asyncio.create_subprocess_exec
    monkeypatch.setattr(schema_worker, "_WORKERS", schema_worker._Workers())
    sent: list[int] = []

    def select(mode: str) -> list[int]:
        async def start(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
            process = await create(sys.executable, "-I", "-B", "-c", _SCRIPT, mode, **kwargs)
            assert process.stdin is not None
            write = process.stdin.write

            def tracked(data: bytes) -> None:
                sent.append(len(data))
                write(data)

            monkeypatch.setattr(process.stdin, "write", tracked)
            return process

        monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
        return sent

    return select


def test_ready_and_response_separate_cold_start_and_exit(
    probe: Callable[[str], list[int]], caplog: pytest.LogCaptureFixture,
) -> None:
    """启动和退出各慢于 500 毫秒，实际校验很快，成功后只缓存同一份证明。"""
    sent = probe("cold")
    caplog.set_level(logging.INFO, logger=schema_worker.__name__)
    for _ in range(2):
        asyncio.run(schema_worker.prepare_schema(_SCHEMA, _POLICY, reference="private-reference-marker"))
    assert len(sent) == len(schema_worker._WORKERS.proofs) == 1
    for field in ("queue_ms=", "startup_ms=", "validation_ms=", "exit_ms=", "outcome=ok"):
        assert field in caplog.text
    assert "private-schema-marker" not in caplog.text and "private-reference-marker" not in caplog.text


@pytest.mark.parametrize(("mode", "code", "sent_request"), [
    ("stall", "schema_startup_timeout", False),
    ("bad", "schema_handshake_invalid", False),
    ("denied", "schema_isolation_unavailable", False),
    ("late", "schema_timeout", True),
    ("short", "schema_worker_failed", True),
    ("long", "schema_response_too_large", True),
    ("extra", "schema_worker_failed", True),
    ("crash", "schema_worker_failed", True),
    ("hang", "schema_exit_timeout", True),
])
def test_worker_failure_never_establishes_proof(
    probe: Callable[[str], list[int]], mode: str, code: str, sent_request: bool, caplog: pytest.LogCaptureFixture,
) -> None:
    """只向已确认就绪的进程写入。迟到、损坏的响应和异常退出均不得进入成功缓存。"""
    sent = probe(mode)
    with pytest.raises(ToolCatalogError) as error:
        asyncio.run(schema_worker.schema_issues(_SCHEMA, '"private-instance-marker"', _POLICY))
    assert error.value.code == code and bool(sent) is sent_request
    assert len(sent) <= 1 and not schema_worker._WORKERS.proofs and schema_worker._WORKERS.active == 0
    assert f"outcome={code}" in caplog.text and "private-" not in caplog.text


def test_queue_has_own_deadline_and_caller_cancellation_precedes_it(probe: Callable[[str], list[int]]) -> None:
    """用满两份许可时分别命中调用方和排队截止，两次都不启动校验。"""
    sent = probe("fast")

    async def run() -> None:
        workers = schema_worker._WORKERS
        await workers.acquire("first")
        await workers.acquire("second")
        try:
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0.05):
                    await schema_worker.prepare_schema(_SCHEMA, _POLICY)
            with pytest.raises(ToolCatalogError) as expired:
                await schema_worker.prepare_schema(_SCHEMA, _POLICY)
            assert expired.value.code == "schema_queue_timeout"
            assert not sent and not workers.proofs and workers.active == 2 and not workers.waiting
        finally:
            with workers.lock:
                workers._release_locked()
                workers._release_locked()

    asyncio.run(run())


def test_original_deadline_during_startup_prevents_send_and_cache(probe: Callable[[str], list[int]]) -> None:
    """外层剩余时间不足时不为就绪握手重开总预算，终止子进程后再归还许可。"""
    sent = probe("cold")

    async def run() -> None:
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.15):
                await schema_worker.prepare_schema(_SCHEMA, _POLICY)
        assert not sent and not schema_worker._WORKERS.proofs and schema_worker._WORKERS.active == 0

    asyncio.run(run())
