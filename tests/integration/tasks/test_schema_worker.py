"""Linux 外部 Schema 的实际隔离、方言及资源截止；不以线程超时替代进程回收。"""

import asyncio
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from agent_contracts.foundation.strict_json import dumps_canonical_json, loads_strict_json
from agent_contracts.runtime.native_model import MessageRole, ModelMessage, ToolCall
from agent_contracts.runtime.tool_catalog import (
    ToolCatalogError,
    ToolParameterValidation,
    ToolSchemaDialect,
    define_tool,
)
from agent_runtime.state import CallRecord, RuntimeJob, ToolResult
from agent_runtime.tool_catalog import ToolBinding, ToolSpec
from agent_runtime.tool_dispatcher import ToolDispatcher
from app.application.plugins.snapshots import RoundPluginCatalog, decode_round_catalog
from app.application.tasks.runtime_catalog import RuntimeCatalog
from app.application.tools import schema_worker
from app.application.tools.catalog import CompiledToolCatalog

pytestmark = [
    pytest.mark.platform_linux,
    pytest.mark.skipif(sys.platform != "linux", reason="隔离 Schema 校验依赖 Linux seccomp 与资源限制"),
]


def test_worker_reports_each_missing_required_field_at_its_nested_location() -> None:
    """隔离验证沿用相同缺失字段定位，不把多项错误都退化为父对象。"""
    schema = {"type": "object", "properties": {"rows": {"type": "array", "items": {
        "type": "object", "required": ["value", "unit"]}}}}
    issues = asyncio.run(schema_worker.schema_issues(dumps_canonical_json(schema), '{"rows":[{}]}',
                                                    ToolParameterValidation(mode="isolated")))
    assert tuple(issue.path for issue in issues) == (("rows", 0, "value"), ("rows", 0, "unit"))


@pytest.mark.parametrize(("dialect", "declaration", "items"), [
    ("2020-12", "https://json-schema.org/draft/2020-12/schema", {"prefixItems": [{"type": "integer"}]}),
    ("2019-09", "https://json-schema.org/draft/2019-09/schema", {"items": [{"type": "integer"}]}),
    ("draft-07", "http://json-schema.org/draft-07/schema#", {"items": [{"type": "integer"}]}),
])
def test_worker_uses_declared_dialect_for_input_and_arbitrary_output(
    dialect: ToolSchemaDialect, declaration: str, items: dict[str, Any],
) -> None:
    """相同数组约束采用各自方言，输出根不会被宿主对象 envelope 改写。"""
    async def run() -> None:
        policy = ToolParameterValidation(mode="isolated", dialect=dialect)
        schema = dumps_canonical_json({"$schema": declaration, "type": "array", **items})
        assert await schema_worker.schema_issues(schema, "[3]", policy) == ()
        assert (await schema_worker.schema_issues(schema, '["3"]', policy))[0].path == (0,)
        with pytest.raises(ToolCatalogError) as error:
            await schema_worker.prepare_schema(schema, policy, require_object=True)
        assert error.value.code == "schema_root_invalid"
    asyncio.run(run())


def test_worker_bounds_reference_expansion_and_preserves_keyword_named_data() -> None:
    """引用图展开预算独立于原始大小；常量中的关键字仍属于业务数据。"""
    definitions: dict[str, object] = {"end": {"type": "string"}}
    previous = "end"
    for index in range(10):
        definitions[str(index)] = {"allOf": [{"$ref": f"#/$defs/{previous}"}] * 2}
        previous = str(index)
    policy = ToolParameterValidation(mode="isolated", schema_nodes=512)
    with pytest.raises(ToolCatalogError) as error:
        asyncio.run(schema_worker.prepare_schema(dumps_canonical_json({"$defs": definitions}), policy))
    assert error.value.code == "schema_expansion_exceeded"
    value = {"$ref": "https://example.invalid/data", "x-mcp-header": "literal"}
    schema = dumps_canonical_json({"const": value, "default": value})
    assert asyncio.run(schema_worker.schema_issues(schema, dumps_canonical_json(value), policy)) == ()
    assert asyncio.run(schema_worker.schema_issues('{"type":"null"}', "null", policy)) == ()


def test_worker_drains_bounded_output_across_pipe_chunks() -> None:
    """完整读取正常的多块错误位置响应，不把首块当成整个 JSON 文档。"""
    properties = {f"{index:02}-" + "x" * 1024: {"type": "integer"} for index in range(32)}
    issues = asyncio.run(schema_worker.schema_issues(
        dumps_canonical_json({"type": "object", "properties": properties}),
        dumps_canonical_json(dict.fromkeys(properties, "invalid")), ToolParameterValidation(mode="isolated")))
    assert {issue.path for issue in issues} == {(name,) for name in properties}


def test_regex_timeout_keeps_loop_responsive_and_reaps_workers(monkeypatch: pytest.MonkeyPatch) -> None:
    """真实灾难性正则不能阻塞宿主；等待许可与实际校验分别超时，并发和队列均有界。"""
    original = asyncio.create_subprocess_exec
    processes: list[asyncio.subprocess.Process] = []
    peak_live_processes = 0
    async def tracked(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        nonlocal peak_live_processes
        assert kwargs["env"] == {} and kwargs["close_fds"] is True and {"-I", "-B"} <= set(args)
        process = await original(*args, **kwargs)
        processes.append(process)
        peak_live_processes = max(peak_live_processes, sum(item.returncode is None for item in processes))
        return process
    monkeypatch.setattr(asyncio, "create_subprocess_exec", tracked)
    async def run() -> None:
        ticks = 0
        async def heartbeat() -> None:
            nonlocal ticks
            while True:
                ticks += 1
                await asyncio.sleep(0.01)
        task = asyncio.create_task(heartbeat())
        policy = ToolParameterValidation(mode="isolated")
        schema = '{"type":"string","pattern":"^(a+)+$"}'
        try:
            results = await asyncio.gather(*(schema_worker.schema_issues(
                schema, dumps_canonical_json("a" * 1000 + "!"), policy) for _ in range(22)), return_exceptions=True)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert ticks >= 3
        assert all(isinstance(item, ToolCatalogError) for item in results)
        codes = [item.code for item in results if isinstance(item, ToolCatalogError)]
        assert codes.count("schema_queue_full") == 4
        assert codes.count("schema_queue_timeout") == 16
        assert codes.count("schema_timeout") == len(processes) == peak_live_processes == 2
        assert all(process.returncode is not None for process in processes)
        assert schema_worker._WORKERS.active == 0 and not schema_worker._WORKERS.waiting
    asyncio.run(run())


def test_cancellation_reaps_child_and_compile_cache_includes_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    """取消请求释放实际子进程；成功编译证明不能跨计算策略复用。"""
    original = asyncio.create_subprocess_exec
    processes: list[asyncio.subprocess.Process] = []
    async def tracked(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        process = await original(*args, **kwargs)
        processes.append(process)
        return process
    monkeypatch.setattr(asyncio, "create_subprocess_exec", tracked)
    async def run() -> None:
        policy = ToolParameterValidation(mode="isolated")
        schema = '{"type":"object","title":"cache-policy"}'
        await schema_worker.prepare_schema(schema, policy)
        await schema_worker.prepare_schema(schema, policy)
        await schema_worker.prepare_schema(schema, replace(policy, schema_nodes=4000))
        assert len(processes) == 2
        task = asyncio.create_task(schema_worker.schema_issues(
            '{"pattern":"^(a+)+$"}', dumps_canonical_json("a" * 1000 + "!"), policy))
        while len(processes) < 3:
            await asyncio.sleep(0.001)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert processes[-1].returncode is not None and schema_worker._WORKERS.active == 0
    asyncio.run(run())


def test_success_cache_reuses_only_identical_pure_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    """派发器和插件边界复用相同成功证明，参数、策略、失败或超时结果不会借用证明。"""
    create = asyncio.create_subprocess_exec
    processes = 0
    async def tracked(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        nonlocal processes
        processes += 1
        return await create(*args, **kwargs)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", tracked)
    async def run() -> None:
        policy = ToolParameterValidation(mode="isolated")
        schema = '{"type":"integer","minimum":7,"title":"shared-success-proof"}'
        assert await schema_worker.schema_issues(schema, "7", policy) == ()
        assert await schema_worker.schema_issues(schema, "7", policy) == ()
        assert processes == 1
        assert await schema_worker.schema_issues(schema, "7", replace(policy, timeout_ms=600)) == ()
        assert processes == 2
        for _ in range(2):
            assert await schema_worker.schema_issues(schema, "6", policy)
        assert processes == 4
        loop = asyncio.get_running_loop()
        clock = loop.time
        offset = [0.0]

        def decode_after_budget(document: str) -> object:
            result = loads_strict_json(document)
            offset[0] += 1.0
            return result

        with monkeypatch.context() as delayed:
            delayed.setattr(loop, "time", lambda: clock() + offset[0])
            delayed.setattr(schema_worker, "loads_strict_json", decode_after_budget)
            with pytest.raises(ToolCatalogError) as expired:
                await schema_worker.schema_issues(schema, "8", policy)
            assert expired.value.code == "schema_timeout"
        assert await schema_worker.schema_issues(schema, "8", policy) == ()
        assert processes == 6
        assert len(schema_worker._WORKERS.proofs) <= 128
        assert all(value is None for value in schema_worker._WORKERS.proofs.values())
    asyncio.run(run())


@pytest.mark.parametrize("phase", ["creation", "handshake", "reading"])
def test_repeated_cancellation_holds_permit_until_child_is_reaped(
    monkeypatch: pytest.MonkeyPatch, phase: str,
) -> None:
    """创建、握手和读取响应期间重复取消保留首次取消；回收前不释放全局计算许可。"""
    create = asyncio.create_subprocess_exec
    async def run() -> None:
        opened, reading, deliver = asyncio.Event(), asyncio.Event(), asyncio.Event()
        reaping, release = asyncio.Event(), asyncio.Event()
        processes: list[asyncio.subprocess.Process] = []
        async def tracked(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
            process = await create(*args, **kwargs)
            processes.append(process)
            assert process.stdout is not None
            handshake, receive = process.stdout.readexactly, process.stdout.readuntil
            async def observed_handshake(size: int) -> bytes:
                if phase == "handshake":
                    reading.set()
                return await handshake(size)
            async def observed_response(separator: bytes) -> bytes:
                reading.set()
                return await receive(separator)
            monkeypatch.setattr(process.stdout, "readexactly", observed_handshake)
            monkeypatch.setattr(process.stdout, "readuntil", observed_response)
            wait = process.wait
            async def delayed_wait() -> int:
                reaping.set()
                await release.wait()
                return await wait()
            monkeypatch.setattr(process, "wait", delayed_wait)
            opened.set()
            if phase == "creation":
                await deliver.wait()
            return process
        monkeypatch.setattr(asyncio, "create_subprocess_exec", tracked)
        task = asyncio.create_task(schema_worker.schema_issues('{"pattern":"^(a+)+$"}',
            dumps_canonical_json("a" * 1001 + "!"), ToolParameterValidation(mode="isolated")))
        try:
            await asyncio.wait_for((opened if phase == "creation" else reading).wait(), timeout=2)
            task.cancel("first cancellation")
            if phase == "creation":
                await asyncio.sleep(0)
                task.cancel("creation cancellation")
                deliver.set()
            await asyncio.wait_for(reaping.wait(), timeout=2)
            task.cancel("cleanup cancellation")
            await asyncio.sleep(0)
            assert not task.done() and schema_worker._WORKERS.active == 1
            release.set()
            with pytest.raises(asyncio.CancelledError, match="^first cancellation$"):
                await task
            assert processes[0].returncode is not None and schema_worker._WORKERS.active == 0
            assert processes[0].stdout is not None and processes[0].stdout.at_eof()
            assert processes[0].stdin is not None and processes[0].stdin.is_closing()
        finally:
            deliver.set()
            release.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            for process in processes:
                if process.returncode is None:
                    process.kill()
                await process.communicate()
    asyncio.run(run())


def test_linux_worker_denies_network_files_and_new_processes(tmp_path: Path) -> None:
    """内核过滤器拒绝读取凭据文件、联网及创建子进程，不依赖 Schema 黑名单。"""
    credential = tmp_path / "synthetic-credential"
    credential.write_text("not-for-the-worker", encoding="utf-8")
    result = subprocess.run([sys.executable, "-I", "-B", "-c", """
import os, socket, subprocess, sys
sys.path.insert(0, sys.argv[1])
from host_filesystem.compute_isolation import restrict_process
assert not os.environ.get('SYNTHETIC_SECRET')
restrict_process(memory_bytes=256 * 1024**2, cpu_seconds=2)
for operation in (lambda: open(sys.argv[2]), socket.socket, lambda: subprocess.Popen([sys.executable, '-c', 'pass'])):
    try:
        operation()
    except PermissionError:
        continue
    raise AssertionError('sandbox permission was granted')
""", str(Path(schema_worker.__file__).resolve().parents[3]), str(credential)],
        capture_output=True, timeout=3, env={}, check=False)
    assert result.returncode == 0, result.stderr.decode()


def test_restored_external_catalog_defers_compilation_until_async_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    """同步恢复不启动进程；真实派发等待隔离参数校验后才进入处理器。"""
    spec = define_tool(tool_ref="external.read", description="读取外部对象", owner=__name__, category="business",
        parameters={"type": "object", "required": ["id"], "properties": {"id": {"type": "integer"}}},
        parameter_validation=ToolParameterValidation(mode="isolated"))
    started = 0
    create = asyncio.create_subprocess_exec
    async def start(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        nonlocal started
        started += 1
        return await create(*args, **kwargs)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
    restored = decode_round_catalog(RoundPluginCatalog((spec,), ()).encode())
    catalog = CompiledToolCatalog(restored.tools)
    assert started == 0 and restored.tools == (spec,)
    with pytest.raises(ToolCatalogError, match="异步隔离"):
        catalog.issues(spec.tool_ref, "{}")
    calls = 0
    async def execute(job: RuntimeJob, call: ToolCall) -> ToolResult:
        nonlocal calls
        calls += 1
        return ToolResult("accepted")
    runtime_catalog = RuntimeCatalog(catalog)

    async def select(job: RuntimeJob, record: CallRecord) -> ToolSpec:
        return runtime_catalog.get(record.call.tool_ref)

    dispatcher = ToolDispatcher(runtime_catalog, (ToolBinding(spec.tool_ref, execute),), select=select,
        unavailable_call=lambda job, call: ToolResult("unavailable"),
        invalid_arguments=lambda job, call, issues: ToolResult("invalid"),
        catalog_unavailable=lambda job, call, error: ToolResult("unavailable"))
    async def run() -> None:
        job = RuntimeJob("root", "读取对象", (ModelMessage(role=MessageRole.USER, content_text="读取对象"),))
        rejected = await dispatcher.execute(job, CallRecord(
            ToolCall(call_ref="bad", tool_ref=spec.tool_ref), operation_id="execute",
        ))
        accepted = await dispatcher.execute(job, CallRecord(
            ToolCall(call_ref="ok", tool_ref=spec.tool_ref, arguments_json='{"id":3}'), operation_id="execute",
        ))
        assert rejected.content_text == "invalid" and accepted.content_text == "accepted"
    asyncio.run(run())
    assert calls == 1 and started == 2
