"""外部 Schema 的有界隔离计算与成功证明缓存；进程回收完成后释放共享许可。"""

import asyncio
import logging
import sys
import threading
from collections import OrderedDict, deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import asdict, dataclass, field
from hashlib import sha256
from pathlib import Path

from agent_contracts.foundation.exceptions import await_owned_task, create_boundary_task, preserve_boundary_control_flow
from agent_contracts.foundation.strict_json import canonical_json_bytes, dumps_canonical_json, loads_strict_json
from agent_contracts.runtime.tool_catalog import (
    SCHEMA_WORKER_ERROR_CODES,
    ToolArgumentIssue,
    ToolCatalogError,
    ToolParameterValidation,
)

_INSTANCE_MAX_BYTES = 4 * 1024 * 1024
_OUTPUT_MAX_BYTES = 64 * 1024
_CACHE_MAX_ITEMS = 128

_READY = b"READY\n"
_BLOCKED = b"BLOCK\n"
_QUEUE_SECONDS = 0.5
_STARTUP_SECONDS = 3.0
_EXIT_SECONDS = 1.0
_LOGGER = logging.getLogger(__name__)
_TIMEOUTS = {
    "queue": ("schema_queue_timeout", "Schema 校验排队超时"),
    "startup": ("schema_startup_timeout", "Schema 校验进程启动超时"),
    "validation": ("schema_timeout", "Schema 校验超过计算预算"),
    "exit": ("schema_exit_timeout", "Schema 校验进程退出超时"),
}


@dataclass(slots=True)
class _Run:
    """一次隔离请求的阶段时限。调用方的启动或调用截止仍可随时取消整个请求。"""

    reference: str
    stage: str = "queue"
    elapsed: dict[str, float] = field(default_factory=dict)

    @asynccontextmanager
    async def limit(self, stage: str, seconds: float) -> AsyncIterator[None]:
        """记录该阶段的墙钟时间，阻止事件循环来不及送达超时时接收迟到结果。"""
        self.stage = stage
        loop = asyncio.get_running_loop()
        start = loop.time()
        deadline = start + seconds
        try:
            async with asyncio.timeout_at(deadline):
                yield
                if loop.time() >= deadline:
                    raise TimeoutError
        except TimeoutError:
            raise ToolCatalogError(self.reference, *_TIMEOUTS[stage]) from None
        finally:
            self.elapsed[stage] = (loop.time() - start) * 1000

    def report(self, outcome: str) -> None:
        """仅记录固定阶段、受控结果码和耗时，不记录引用、请求或响应。"""
        _LOGGER.log(logging.INFO if outcome in {"ok", "issues", "cancelled"} else logging.WARNING,
                    "schema_worker stage=%s outcome=%s queue_ms=%.2f startup_ms=%.2f validation_ms=%.2f exit_ms=%.2f",
                    self.stage, outcome, self.elapsed.get("queue", 0), self.elapsed.get("startup", 0),
                    self.elapsed.get("validation", 0), self.elapsed.get("exit", 0))


@dataclass(slots=True)
class _Waiting:
    loop: asyncio.AbstractEventLoop
    future: asyncio.Future[None]
    granted: bool = False


class _Workers:
    """同一宿主进程共享两份计算许可和十六个等待位，跨事件循环也不叠加额度。"""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.active = 0
        self.waiting: deque[_Waiting] = deque()
        self.proofs: OrderedDict[str, None] = OrderedDict()

    async def acquire(self, reference: str) -> None:
        loop = asyncio.get_running_loop()
        ticket = _Waiting(loop, loop.create_future())
        with self.lock:
            if self.active < 2:
                self.active += 1
                return
            if len(self.waiting) >= 16:
                raise ToolCatalogError(reference, "schema_queue_full", "Schema 校验等待队列已满")
            self.waiting.append(ticket)
        try:
            await ticket.future
        except BaseException:
            with self.lock:
                if ticket in self.waiting:
                    self.waiting.remove(ticket)
                elif ticket.granted:
                    self._release_locked()
            raise

    def _release_locked(self) -> None:
        self.active -= 1
        while self.waiting:
            ticket = self.waiting.popleft()
            if ticket.future.done() or ticket.loop.is_closed():
                continue
            try:
                ticket.loop.call_soon_threadsafe(self._grant, ticket)
            except RuntimeError:
                continue
            ticket.granted = True
            self.active += 1
            break

    @staticmethod
    def _grant(ticket: _Waiting) -> None:
        if not ticket.future.done():
            ticket.future.set_result(None)

    @asynccontextmanager
    async def slot(self, run: _Run) -> AsyncIterator[None]:
        acquired = False
        try:
            async with run.limit("queue", _QUEUE_SECONDS):
                await self.acquire(run.reference)
                acquired = True
            yield
        finally:
            if acquired:
                with self.lock:
                    self._release_locked()

    def contains(self, key: str) -> bool:
        with self.lock:
            if key not in self.proofs:
                return False
            self.proofs.move_to_end(key)
            return True

    def remember(self, key: str) -> None:
        with self.lock:
            self.proofs[key] = None
            self.proofs.move_to_end(key)
            while len(self.proofs) > _CACHE_MAX_ITEMS:
                self.proofs.popitem(last=False)


_WORKERS = _Workers()


def _request(schema_json: str, instance_json: str | None, policy: ToolParameterValidation,
             require_object: bool, reference: str) -> tuple[bytes, str]:
    if policy.mode != "isolated":
        raise ToolCatalogError(reference, "schema_policy_invalid", "外部 Schema 必须使用隔离校验策略")
    if len(schema_json.encode("utf-8")) > policy.schema_bytes:
        raise ToolCatalogError(reference, "schema_budget_exceeded", "Schema 超过结构预算")
    if instance_json is not None and len(instance_json.encode("utf-8")) > _INSTANCE_MAX_BYTES:
        raise ToolCatalogError(reference, "schema_instance_too_large", "Schema 校验实例超过大小限制")
    identity = dumps_canonical_json({"schema": schema_json, "policy": asdict(policy),
                                     "require_object": require_object})
    payload = canonical_json_bytes({"schema": schema_json, "instance": instance_json,
                                    "policy": asdict(policy), "require_object": require_object})
    return payload, "schema:" + sha256(identity.encode("utf-8")).hexdigest()


async def _cached(key: str) -> bool:
    """缓存仅复用已完成的证明，仍向调用方交付取消。"""
    if not _WORKERS.contains(key):
        return False
    await asyncio.sleep(0)
    return True


async def _handshake(reader: asyncio.StreamReader, reference: str) -> None:
    """只有成功限权的本地工作进程才会发出固定长度的就绪帧。"""
    try:
        status = await reader.readexactly(len(_READY))
    except asyncio.IncompleteReadError:
        raise ToolCatalogError(reference, "schema_handshake_invalid", "Schema 校验进程未返回完整就绪帧") from None
    if status == _BLOCKED:
        raise ToolCatalogError(reference, "schema_isolation_unavailable", "Schema 校验隔离不可用")
    if status != _READY:
        raise ToolCatalogError(reference, "schema_handshake_invalid", "Schema 校验进程就绪帧无效")


async def _exchange(writer: asyncio.StreamWriter, reader: asyncio.StreamReader, payload: bytes,
                    reference: str) -> tuple[ToolArgumentIssue, ...]:
    """请求下发、编译、实例校验、响应读取和解析共用一次计算截止。"""
    writer.write(payload)
    await writer.drain()
    writer.close()
    try:
        raw = await reader.readuntil(b"\n")
    except asyncio.LimitOverrunError:
        raise ToolCatalogError(reference, "schema_response_too_large", "Schema 校验响应超过限制") from None
    response = loads_strict_json(raw[:-1].decode("utf-8"))
    if (isinstance(response, dict) and set(response) == {"error"}
            and isinstance(response["error"], str) and response["error"] in SCHEMA_WORKER_ERROR_CODES):
        raise ToolCatalogError(reference, response["error"], "Schema 不满足校验合同")
    if (not isinstance(response, dict) or set(response) != {"issues"}
            or not isinstance(response["issues"], list) or len(response["issues"]) > 32):
        raise ValueError("schema_worker_response_invalid")
    return tuple(ToolArgumentIssue.from_document(item) for item in response["issues"])


async def _reap(process: asyncio.subprocess.Process, failure: BaseException) -> None:
    """异常或取消时终止子进程并排空管道。重复取消也要等到确实回收后再交还许可。"""
    if process.returncode is None:
        with suppress(ProcessLookupError):
            process.kill()
    cleanup = create_boundary_task(process.communicate())
    try:
        await await_owned_task(cleanup)
    except asyncio.CancelledError:
        cleanup.result()
        if preserve_boundary_control_flow(failure) is None:
            raise


async def _isolated(payload: bytes, seconds: float, run: _Run) -> tuple[ToolArgumentIssue, ...]:
    """启动并握手后才发送外部内容，收到一帧响应后核对管道结束和退出状态。"""
    creation: asyncio.Task[asyncio.subprocess.Process] | None = None
    try:
        async with run.limit("startup", _STARTUP_SECONDS):
            # -I 忽略环境中的禁写设置，-B 在解释器启动时禁止生成字节码。
            creation = create_boundary_task(asyncio.create_subprocess_exec(
                sys.executable, "-I", "-B", str(Path(__file__).with_name("_schema_worker.py")),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                env={}, cwd="/", close_fds=True, limit=_OUTPUT_MAX_BYTES,
            ))
            process = await await_owned_task(creation)
            assert process.stdout is not None and process.stdin is not None
            await _handshake(process.stdout, run.reference)
        async with run.limit("validation", seconds):
            issues = await _exchange(process.stdin, process.stdout, payload, run.reference)
        async with run.limit("exit", _EXIT_SECONDS):
            if await process.stdout.read(1) or await process.wait() != 0:
                raise ToolCatalogError(run.reference, "schema_worker_failed", "Schema 校验进程未正常完成")
            await asyncio.sleep(0)
        return issues
    except BaseException as failure:
        if creation is not None and not creation.cancelled() and creation.exception() is None:
            await _reap(creation.result(), failure)
        raise


async def _execute(payload: bytes, seconds: float, reference: str) -> tuple[ToolArgumentIssue, ...]:
    run = _Run(reference)
    outcome = "schema_worker_failed"
    try:
        async with _WORKERS.slot(run):
            issues = await _isolated(payload, seconds, run)
        outcome = "issues" if issues else "ok"
        return issues
    except asyncio.CancelledError:
        outcome = "cancelled"
        raise
    except ToolCatalogError as error:
        outcome = error.code
        raise
    except (OSError, ValueError, asyncio.IncompleteReadError):
        raise ToolCatalogError(reference, "schema_worker_failed", "Schema 校验进程不可用") from None
    finally:
        run.report(outcome)


async def prepare_schema(schema_json: str, policy: ToolParameterValidation, *, require_object: bool = False,
                         reference: str = "schema") -> None:
    """发布前完整编译外部合同；有界缓存仅复用相同 Schema、方言、预算和根类型的成功证明。"""
    payload, key = _request(schema_json, None, policy, require_object, reference)
    if not await _cached(key):
        if await _execute(payload, policy.timeout_ms / 1000, reference):
            raise ToolCatalogError(reference, "schema_worker_failed", "Schema 编译返回了意外的实例校验结果")
        _WORKERS.remember(key)


async def schema_issues(schema_json: str, instance_json: str, policy: ToolParameterValidation, *,
                        require_object: bool = False, reference: str = "schema") -> tuple[ToolArgumentIssue, ...]:
    """编译和实例校验共享一次截止；任意 JSON 输出根均可独立验证，参数入口显式要求对象。"""
    payload, key = _request(schema_json, instance_json, policy, require_object, reference)
    instance_key = "instance:" + sha256(payload).hexdigest()
    if await _cached(instance_key):
        return ()
    issues = await _execute(payload, policy.timeout_ms / 1000, reference)
    _WORKERS.remember(key)
    if not issues:
        _WORKERS.remember(instance_key)
    return issues
