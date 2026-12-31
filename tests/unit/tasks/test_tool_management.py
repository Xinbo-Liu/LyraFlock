"""验证管理输出与生产目录同源、进程样本失效及只读 CLI 行为。"""

import asyncio
import json
import os
import threading
from contextlib import AsyncExitStack
from dataclasses import replace
from pathlib import Path
from typing import Literal
from unittest.mock import Mock

import pytest

from agent_contracts.release_identity import APPLICATION_RELEASE_IDENTITY_DIGEST
from agent_contracts.runtime.tool_documents import catalog_digest, diff_catalogs, read_catalog_document
from agent_contracts.runtime.tool_management import (
    TOOL_SNAPSHOT_RELATIVE_PATH,
    TOOL_STATUS_SCHEMA,
    TOOL_VALIDATION_SCHEMA,
)
from app.application.plugins.manager import PluginManager
from app.application.plugins.snapshots import decode_round_catalog
from app.application.plugins.task_bridge import PluginTaskTool
from app.application.tasks.attachment_tool import AttachmentTool
from app.application.tasks.authorization import TaskKnowledgeAuthorization
from app.application.tasks.calculator import CalculatorTool
from app.application.tasks.tools import TaskToolBindings
from app.application.tools.catalog import CompiledToolCatalog
from app.application.tools.management_models import (
    ToolCatalogDocument,
    ToolDescriptionDocument,
    ToolDiffDocument,
    ToolStatusDocument,
    ToolValidationDocument,
)
from app.composition.runtime import RuntimeApplicationContainer
from app.composition.tool_catalog import (
    builtin_tool_specs,
    installed_user_tools,
    instance_tool_entries,
    supported_tool_catalog,
)
from app.infrastructure.async_io import BoundedBlockingIoRunner, InlineBlockingIoRunner
from app.infrastructure.tools import instance_snapshot
from app.infrastructure.tools.instance_snapshot import ToolSnapshotPublisher, read_tool_status
from app.runtime_lifecycle import HardLifecycleDeadlineExceeded, LifecycleTaskSupervisor
from deploy import tool_management as host_tool_management
from deploy.bounded_subprocess import BoundedProcessResult
from deploy.control_plane import planning as deployment_planning
from deploy.control_plane.contracts import DeploymentControlError
from deploy.deploy import main
from scripts.operations.runtime import tool_management
from scripts.operations.runtime.tool_management import query_tools
from tests.plugin_test_support import Provider, configuration


def test_catalog_export_and_diff_follow_domain_contracts() -> None:
    """软件全集准确，操作策略变化分门别类，列表顺序不制造差异。"""
    catalog = supported_tool_catalog()
    original = catalog.document()
    assert catalog.definition_hash == original["definition_hash"]
    validation = query_tools("validate")
    assert validation["tool_count"] == len(catalog.specs)
    assert validation["operation_count"] == sum(len(spec.operations) for spec in catalog.specs)
    assert validation["authorization_ref_count"] == sum(
        op.authorization_ref is not None for spec in catalog.specs for op in spec.operations)
    tools = original["tools"]
    assert isinstance(tools, list)
    reordered = {**original, "tools": list(reversed(tools))}
    normalized = read_catalog_document(json.dumps(reordered))
    assert not diff_catalogs(original, normalized)["changes"]
    spec = catalog.get("calculator.compute")
    changed = replace(spec, description="调整说明", contract_version=2,
        operations=(replace(spec.operations[0], required_scopes=("new.scope",), recovery="block_unknown"),
                    *spec.operations[1:]))
    updated = CompiledToolCatalog(changed if item.tool_ref == spec.tool_ref else item for item in catalog.specs)
    result = ToolDiffDocument.model_validate_json(json.dumps(diff_catalogs(original, updated.document())))
    assert {change.kind for change in result.changes} == {"contract", "authorization", "policy", "description"}
    assert all(change.tool_ref == spec.tool_ref for change in result.changes)
    with pytest.raises(ValueError, match="digest"):
        read_catalog_document(json.dumps({**original, "definition_hash": "wrong"}))


def test_catalog_requires_current_schema_and_complete_parameter_policy() -> None:
    """导入目录使用当前格式，并显式携带完整参数验证策略。"""
    current = supported_tool_catalog().document()
    legacy = json.loads(json.dumps(current))
    legacy["schema"] = "lyraflockToolCatalog/v1"
    legacy["definition_hash"] = catalog_digest({key: value for key, value in legacy.items()
                                                 if key != "definition_hash"})
    with pytest.raises(ValueError, match="document_invalid"):
        read_catalog_document(json.dumps(legacy))
    incomplete = json.loads(json.dumps(current))
    del incomplete["tools"][0]["parameter_validation"]
    incomplete["definition_hash"] = catalog_digest({key: value for key, value in incomplete.items()
                                                     if key != "definition_hash"})
    with pytest.raises(ValueError, match="fields_invalid"):
        read_catalog_document(json.dumps(incomplete))


def test_adding_first_file_reopens_only_attachment_read_from_the_new_instance() -> None:
    """补交文件时原轮之外只开放附件读取，其他新绑定的能力不进入本轮。"""
    original = TaskToolBindings(()).capture({})
    available = TaskToolBindings((AttachmentTool(Mock(), Mock()), CalculatorTool()))
    continued = available.capture({"attachment_refs": ["file_a"]}, original_catalog=original, added_attachments=True)
    before = {tool.tool_ref for tool in decode_round_catalog(original).tools}
    after = {tool.tool_ref for tool in decode_round_catalog(continued).tools}
    assert after == before | {"attachment.read"} and "attachment.read" not in before
    replayed = available.capture({"attachment_refs": ["file_a"]}, original_catalog=continued, added_attachments=True)
    assert replayed == continued


def test_builtin_catalog_and_plugin_contribution_have_distinct_origins() -> None:
    """软件登记区分内建和插件；附件定义不以实例绑定或当前任务选件为前提。"""
    builtins = builtin_tool_specs()
    supported = supported_tool_catalog()
    builtin_refs = {spec.tool_ref for spec in builtins}
    callable_plugins = {item.spec.tool_ref for item in installed_user_tools()
                        if item.plugin_id and item.model_callable}
    assert callable_plugins == {"web.search"} and callable_plugins.isdisjoint(builtin_refs)
    assert all(not item.model_callable for item in installed_user_tools() if item.plugin_id == "ocr")
    assert {item.tool_ref for item in supported.specs} == builtin_refs
    assert {item.plugin_id for item in installed_user_tools() if item.plugin_id} == {"ocr", "lyra_web"}
    assert all(supported.get(spec.tool_ref) == spec for spec in builtins)
    attachment = AttachmentTool(Mock(), Mock())
    spec = attachment.definition
    assert spec.tool_ref in builtin_refs and supported.get(spec.tool_ref) == spec
    described = [item for item in installed_user_tools() if item.spec.tool_ref == spec.tool_ref]
    assert len(described) == 1 and described[0].spec == spec and described[0].model_callable
    unbound = next(item for item in instance_tool_entries(TaskToolBindings(())) if item.tool_ref == spec.tool_ref)
    assert unbound.supported and not unbound.enabled and not unbound.bound and not unbound.available_operations
    bindings = TaskToolBindings((attachment,))
    bound = next(item for item in instance_tool_entries(bindings) if item.tool_ref == spec.tool_ref)
    assert bound.supported and bound.enabled and bound.bound
    assert bound.available_operations == tuple(operation.operation_id for operation in spec.operations)
    assert bindings.definitions_for({}) == ()
    assert bindings.definitions_for({"attachment_refs": ["selected"]}) == (spec,)
    assert bindings.definitions_for({"recent_attachment_refs": ["recent"]}) == (spec,)


def _publish(root: Path, *, build_commit: str = "local",
             bindings: TaskToolBindings | None = None) -> tuple[ToolSnapshotPublisher, str]:
    """用同步写入内层生成实际业务绑定样本，供只读管理合同检查。"""
    if bindings is None:
        bindings = TaskToolBindings((CalculatorTool(),))
    digest = supported_tool_catalog().definition_hash
    publisher = ToolSnapshotPublisher(root, APPLICATION_RELEASE_IDENTITY_DIGEST + ":" + build_commit,
                                      runner=InlineBlockingIoRunner())
    publisher._write(state="ready", definition_hash=bindings.catalog.definition_hash,
                     software_definition_hash=digest, entries=instance_tool_entries(bindings))
    return publisher, digest


def test_dynamic_instance_validation_preserves_supported_and_binding_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """实际插件贡献可被诊断，未知启用项、缺失、额外及重复绑定仍各自失败。"""
    monkeypatch.delenv("LYRAFLOCK_AI_BUILD_COMMIT", raising=False)

    async def scenario() -> None:
        provider = Provider()
        manager = PluginManager((provider,))
        await manager.start((configuration(),))
        authorization = TaskKnowledgeAuthorization(None)
        bindings = TaskToolBindings((), plugins=manager,
            plugin_tool_factory=lambda item: PluginTaskTool(item, manager, authorization))
        try:
            publisher, digest = _publish(tmp_path, bindings=bindings)
            entries = instance_tool_entries(bindings)
            tool_ref = manager.snapshot()[0].spec.tool_ref
            assert tool_ref not in {spec.tool_ref for spec in supported_tool_catalog().specs}
            result = query_tools("validate", tmp_path)
            assert result["valid"] is True and result["binding_scope"] == "instance"
            assert result["definition_hash"] == digest
            assert result["tool_count"] == len(supported_tool_catalog().specs)
            for changes, code in (
                ({"supported": False}, "unknown_configuration_reference"),
                ({"bound": False}, "missing_binding"),
                ({"enabled": False}, "unexpected_binding"),
                ({}, "duplicate_binding"),
            ):
                changed = tuple(entry.model_copy(update=changes) if entry.tool_ref == tool_ref else entry
                                for entry in entries)
                if code == "duplicate_binding":
                    changed += tuple(entry for entry in entries if entry.tool_ref == tool_ref)
                publisher._write(state="ready", definition_hash=bindings.catalog.definition_hash,
                                 software_definition_hash=digest, entries=changed)
                rejected = query_tools("validate", tmp_path)
                assert rejected["valid"] is False and rejected["exit_code"] == 1
                assert rejected["issues"] == [{"reference": tool_ref, "code": code}]
            assert len(provider.resources) == 1 and not provider.resources[0].called.is_set()
            with monkeypatch.context() as patch:
                health = iter((None,))
                patch.setattr(type(provider.resources[0]), "health_code",
                              property(lambda _resource: next(health, "upstream_unavailable")))
                assert any(entry.tool_ref == tool_ref and entry.bound for entry in instance_tool_entries(bindings))
                assert all(entry.tool_ref != tool_ref for entry in instance_tool_entries(bindings))
        finally:
            await manager.aclose()

    asyncio.run(scenario())


@pytest.mark.anyio
async def test_actual_snapshot_is_verifiable_until_stopped_and_never_authorizes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """实际写入离开事件循环；终态保留最新装配，进程核验从不授予业务权限。"""
    digest = supported_tool_catalog().definition_hash
    bindings = TaskToolBindings((CalculatorTool(),))
    write_threads: list[int] = []
    async with AsyncExitStack() as resources:
        runner = await resources.enter_async_context(BoundedBlockingIoRunner())
        publisher = ToolSnapshotPublisher(tmp_path, APPLICATION_RELEASE_IDENTITY_DIGEST + ":local", runner=runner)
        resources.push_async_callback(publisher.aclose)
        replace_file = os.replace

        def record_replace(source: str, target: Path) -> None:
            """记录真实原子替换的执行线程，不替换文件写入。"""
            write_threads.append(threading.get_ident())
            replace_file(source, target)

        monkeypatch.setattr(os, "replace", record_replace)
        publisher.publish(state="ready", definition_hash=bindings.catalog.definition_hash,
                          software_definition_hash=digest, entries=instance_tool_entries(bindings))
        await publisher.flush()
        path = tmp_path / TOOL_SNAPSHOT_RELATIVE_PATH
        payload = json.loads(path.read_text(encoding="utf-8"))
        path.write_bytes(json.dumps(payload, indent=2).replace("\n", "\r\n").encode("utf-8"))
        status = read_tool_status(tmp_path, software_definition_hash=digest,
            software_identity=APPLICATION_RELEASE_IDENTITY_DIGEST + ":local")
        assert status.status == "verified" and status.snapshot is not None
        entries = {entry.tool_ref: entry for entry in status.snapshot.tools}
        assert entries["calculator.compute"].enabled and entries["calculator.compute"].bound
        assert set(entries) <= {item.tool_ref for item in supported_tool_catalog().specs}
        assert not entries["calendar.query"].enabled
        assert all(entry.authorization_state == entry.model_visibility == "not_evaluated" for entry in entries.values())
        assert status.snapshot.sampled_at.utcoffset() is not None
        unbound = TaskToolBindings(())
        pending_entries = instance_tool_entries(unbound)
        publisher.publish(state="ready", definition_hash=unbound.catalog.definition_hash,
                          software_definition_hash=digest, entries=pending_entries)
        publisher.publish(state="stopped")
        await publisher.flush()
        stopped = read_tool_status(tmp_path, software_definition_hash=digest)
        assert stopped.reason == "instance_not_ready" and stopped.snapshot is not None
        assert stopped.snapshot.tools == pending_entries
        assert len(write_threads) == 2 and threading.get_ident() not in write_threads
    publisher.publish(state="ready")
    assert read_tool_status(tmp_path, software_definition_hash=digest).snapshot == stopped.snapshot


@pytest.mark.anyio
@pytest.mark.parametrize("held_state", ("starting", "ready", "failed"))
async def test_snapshot_io_preserves_deadlines_terminal_order_and_failure_ownership(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held_state: Literal["starting", "ready", "failed"],
) -> None:
    """首写超时、就绪迟到与失败写入遇到取消均由原关闭栈持有，真实 I/O 不占事件循环。"""
    resources = AsyncExitStack()
    runner = await resources.enter_async_context(BoundedBlockingIoRunner())
    publisher = ToolSnapshotPublisher(tmp_path, APPLICATION_RELEASE_IDENTITY_DIGEST + ":local", runner=runner)
    resources.push_async_callback(publisher.aclose)
    bindings = TaskToolBindings((CalculatorTool(),))
    entries = instance_tool_entries(bindings)
    digest = supported_tool_catalog().definition_hash
    definition_hash = bindings.catalog.definition_hash
    if held_state == "failed":
        publisher.publish(state="ready", definition_hash=definition_hash,
                          software_definition_hash=digest, entries=entries)
        await publisher.flush()
    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), threading.Event()
    source_failure = RuntimeError("controlled-snapshot-write-failure")
    replace_file = os.replace

    def hold_replace(source: str, target: Path) -> None:
        """在原子替换边界停住工作线程；failed 场景在真实写入后交付原异常对象。"""
        held = json.loads(Path(source).read_text(encoding="utf-8"))["state"] == held_state
        if held:
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(2), "snapshot I/O barrier was not released"
        replace_file(source, target)
        if held and held_state == "failed":
            raise source_failure

    monkeypatch.setattr(os, "replace", hold_replace)
    publisher.publish(state=held_state, definition_hash=definition_hash,
                      software_definition_hash=digest, entries=entries)
    supervisor = LifecycleTaskSupervisor()
    closing: asyncio.Task[None] | None = None
    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
        if held_state != "failed":
            with pytest.raises(HardLifecycleDeadlineExceeded, match="RUNTIME_STARTUP_TIMEOUT"):
                await RuntimeApplicationContainer._await_startup_operation(
                    publisher.flush(), startup_deadline=loop.time() + 0.01,
                )
            publisher.publish(state="failed")
            with pytest.raises(HardLifecycleDeadlineExceeded, match="SNAPSHOT_CLOSE_TIMEOUT"):
                await supervisor.close(resources, timeout_seconds=0.01, timeout_reason="SNAPSHOT_CLOSE_TIMEOUT")
            assert supervisor.has_deferred_cleanup
        else:
            closing = asyncio.create_task(resources.aclose())
            await asyncio.sleep(0)
            assert publisher._closed
            closing.cancel()
            await asyncio.sleep(0)
            assert not closing.done()
        runner_closed_while_held = runner._closed
        assert not runner_closed_while_held
        publisher.publish(state="stopped")
        assert publisher._task is not None and not publisher._task.done()
    finally:
        release.set()
        if closing is not None:
            with pytest.raises(BaseExceptionGroup) as captured:
                await closing
            assert any(isinstance(error, asyncio.CancelledError) for error in captured.value.exceptions)
            assert source_failure in captured.value.exceptions
        else:
            failures = await supervisor.observe_deferred_cleanup(
                timeout_seconds=1, timeout_reason="SNAPSHOT_CLEANUP_TIMEOUT", failure_reason="SNAPSHOT_CLEANUP_FAILED",
            )
            assert not failures and not supervisor.has_deferred_cleanup
            await resources.aclose()
    assert runner._closed and publisher._task is not None and publisher._task.done()
    status = read_tool_status(tmp_path, software_definition_hash=digest)
    assert status.reason == "instance_not_ready" and status.snapshot is not None
    assert status.snapshot.state == "failed"
    if held_state != "starting":
        assert status.snapshot.tools == entries and status.snapshot.definition_hash == definition_hash


@pytest.mark.parametrize("failure", (
    "missing", "corrupt", "restarted", "instance", "software", "configuration", "oversized",
    pytest.param("fifo", marks=(pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFO 仅用于 POSIX"),
                               pytest.mark.timeout(2))),
))
def test_unverifiable_snapshot_is_not_reported_as_current(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    """缺失、损坏、旧启动身份和错实例样本不能被误当作当前装配事实。"""
    _, digest = _publish(tmp_path)
    path = tmp_path / TOOL_SNAPSHOT_RELATIVE_PATH
    if failure == "missing":
        path.unlink()
    elif failure == "fifo":
        path.unlink()
        os.mkfifo(path)
    elif failure == "oversized":
        with path.open("ab") as stream:
            stream.write(b" " * (2 * 1024 * 1024))
    elif failure == "corrupt":
        path.write_text("{", encoding="utf-8")
    elif failure == "restarted":
        monkeypatch.setattr(instance_snapshot, "process_identity", lambda pid: "different-start")
    elif failure == "software":
        digest = "different-software"
    else:
        sample = json.loads(path.read_text(encoding="utf-8"))
        sample["instance_ref" if failure == "instance" else "configuration_hash"] = "wrong"
        path.write_text(json.dumps(sample), encoding="utf-8")
    assert read_tool_status(tmp_path, software_definition_hash=digest).status == "unverifiable"


def test_snapshot_write_failure_preserves_existing_path(tmp_path: Path) -> None:
    """不可写管理目录不影响调用，原文件保留且没有半写样本。"""
    occupied = tmp_path / ".local_state"
    occupied.write_text("occupied", encoding="utf-8")
    _publish(tmp_path)
    assert occupied.read_text(encoding="utf-8") == "occupied"
    assert list(tmp_path.iterdir()) == [occupied]
    assert not (tmp_path / TOOL_SNAPSHOT_RELATIVE_PATH).exists()


def test_validate_reports_the_production_compiler_failure_location(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """编译错误保留具体工具与请求范围，操作和目标错误仍可独立诊断。"""
    spec = CalculatorTool().definition
    monkeypatch.setattr(tool_management, "supported_tool_catalog", lambda: CompiledToolCatalog((spec, spec)))
    for root, scope in ((None, "software"), (tmp_path, "instance")):
        result = ToolValidationDocument.model_validate_json(json.dumps(query_tools("validate", root)))
        assert not result.valid and result.exit_code == 1 and result.binding_scope == scope
        assert [(issue.reference, issue.code) for issue in result.issues] == [(spec.tool_ref, "duplicate_tool")]
    with pytest.raises(ValueError, match="tool_management_instance_required"):
        query_tools("status")
    with pytest.raises(ValueError, match="tool_management_operation_invalid"):
        query_tools("unknown")


@pytest.mark.parametrize("missing", (True, False))
def test_catalog_import_rejects_incomplete_result_contracts(missing: bool) -> None:
    """摘要正确也不能替代结果合同闭包；导入时拒绝，避免 describe 运行到一半才失败。"""
    document = supported_tool_catalog().document()
    schemas = document["result_schemas"]
    assert isinstance(schemas, dict)
    if missing:
        schemas.pop("task_observation")
    else:
        schemas["task_observation"] = None
    document["definition_hash"] = catalog_digest({key: value for key, value in document.items()
                                                if key != "definition_hash"})
    with pytest.raises(ValueError, match="result_contract"):
        read_catalog_document(json.dumps(document))


@pytest.mark.parametrize("case", ("regular", "limit", "unicode_oversized", "duplicate", "nonfinite"))
def test_runtime_receipt_requires_strict_json_within_byte_limit(case: str) -> None:
    """边界内回执可读；重复键、非有限数和字符数未超限的 UTF-8 超额回执均拒绝。"""
    limit = 2 * 1024 * 1024
    text = json.dumps({"schema": TOOL_STATUS_SCHEMA, "exit_code": 0})
    if case == "limit":
        text += " " * (limit - len(text.encode("utf-8")))
    elif case == "unicode_oversized":
        text = text[:-1] + ', "value": "' + "中" * (limit // 3 + 1) + '"}'
    elif case in {"duplicate", "nonfinite"}:
        text = text[:-1] + (', "exit_code": 0}' if case == "duplicate" else ', "value": NaN}')
    if case in {"regular", "limit"}:
        assert host_tool_management.runtime_document(text, "status", 0)["exit_code"] == 0
    else:
        with pytest.raises(DeploymentControlError) as captured:
            host_tool_management.runtime_document(text, "status", 0)
        assert captured.value.diagnostics[0].code == "TOOL_MANAGEMENT_INVALID"


def test_five_cli_commands_return_their_typed_contracts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实 CLI 与本地编译子进程不依赖部署策略、模型、上游或任务数据库。"""
    def unexpected_deployment_policy(*_args: object) -> None:
        """本地查询不得读取只属于部署宿主命令的运行策略。"""
        pytest.fail("local tool query loaded deployment policy")

    monkeypatch.setattr(deployment_planning, "load_release_runtime_policy", unexpected_deployment_policy)
    assert main(["tools-list"]) == 0
    catalog_text = capsys.readouterr().out
    catalog = ToolCatalogDocument.model_validate_json(catalog_text)
    assert main(["tools-describe", "calendar.query"]) == 0
    description = ToolDescriptionDocument.model_validate_json(capsys.readouterr().out)
    assert description.definition_hash == catalog.definition_hash
    assert [op.operation_id for op in description.tool.operations] == ["today"]
    comparison = json.loads(catalog_text)
    del comparison["definition_hash"]
    tool = next(item for item in comparison["tools"] if item["tool_ref"] == "calculator.compute")
    operation = tool["operations"][0]
    operation.update(required_scopes=["scope.a", "scope.b"], resources=["ledger", "file"])
    parameter = tool["parameters"]["properties"]["sample"] = {"const": 0}
    exported = tmp_path / "catalog.json"
    candidate = tmp_path / "candidate.json"

    def save_comparison(path: Path) -> None:
        """写入与当前合同内容相符的完整导出，供两次 CLI 读取。"""
        path.write_text(json.dumps({**comparison, "definition_hash": catalog_digest(comparison)}), encoding="utf-8")

    save_comparison(exported)
    parameter["const"] = False
    operation["required_scopes"].reverse()
    operation["resources"].reverse()
    save_comparison(candidate)
    assert main(["tools-diff", "--from", str(exported), "--to", str(candidate)]) == 0
    diff = ToolDiffDocument.model_validate_json(capsys.readouterr().out)
    assert [(change.tool_ref, change.kind) for change in diff.changes] == [(tool["tool_ref"], "contract")]
    # status 覆盖真实子进程、运行根与构建身份传递。软件 validate 在本进程使用同一生产编译器。
    with monkeypatch.context() as local:
        local.setattr(host_tool_management, "query_local",
                      lambda _source, operation, root: query_tools(operation, root))
        assert main(["tools-validate"]) == 0
    validation = ToolValidationDocument.model_validate_json(capsys.readouterr().out)
    assert validation.valid and validation.binding_scope == "software"
    assert validation.definition_hash == catalog.definition_hash
    monkeypatch.setenv("LYRAFLOCK_AI_BUILD_COMMIT", "review-build")
    _publish(tmp_path, build_commit="review-build")
    assert main(["tools-status", "--runtime-root", str(tmp_path)]) == 0
    assert ToolStatusDocument.model_validate_json(capsys.readouterr().out).status == "verified"
    assert main(["--operator", "tools", "list"]) == 0
    assert "calendar.query" in capsys.readouterr().out
    exported.write_text('{"tools": [123]}', encoding="utf-8")
    assert main(["tools-diff", "--from", str(exported), "--to", str(candidate)]) == 2
    assert "TOOL_MANAGEMENT_INVALID" in capsys.readouterr().err


@pytest.mark.parametrize("state", (
    "complete", "nonzero_result", "timeout", "incomplete", "stdout_truncated", "stderr_truncated",
    "stdout_encoding", "stderr_encoding", "exit_mismatch", "unavailable",
))
def test_local_query_requires_complete_process_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str,
) -> None:
    """有效非零回执仍可交付；超时、残缺输出、编码错误和启动失败不能冒充结果。"""
    code = 1 if state == "nonzero_result" else 0
    document = {"schema": TOOL_VALIDATION_SCHEMA, "exit_code": code, "valid": not code}
    result = BoundedProcessResult(
        returncode=code, stdout=json.dumps(document).encode("utf-8"), stderr=b"",
        stdout_truncated=False, stderr_truncated=False, timed_out=False, capture_complete=True,
    )
    if state == "timeout":
        result = replace(result, timed_out=True)
    elif state == "incomplete":
        result = replace(result, capture_complete=False)
    elif state in {"stdout_truncated", "stderr_truncated"}:
        result = replace(result, stdout_truncated=state == "stdout_truncated",
                         stderr_truncated=state == "stderr_truncated")
    elif state == "stdout_encoding":
        result = replace(result, stdout=b"\xff")
    elif state == "stderr_encoding":
        result = replace(result, stderr=b"\xff")
    elif state == "exit_mismatch":
        result = replace(result, returncode=1)

    def execute(*_args: object, **_kwargs: object) -> BoundedProcessResult:
        """只提供进程边界结果，不替代真实编译器和子进程的正向用例。"""
        if state == "unavailable":
            raise OSError("private process detail")
        return result

    monkeypatch.setattr(host_tool_management, "run_bounded_process", execute)
    if state in {"complete", "nonzero_result"}:
        assert host_tool_management.query_local(tmp_path, "validate", None) == document
    else:
        with pytest.raises(DeploymentControlError) as captured:
            host_tool_management.query_local(tmp_path, "validate", None)
        assert captured.value.diagnostics[0].code == "TOOL_MANAGEMENT_INVALID"
        assert "private process detail" not in str(captured.value)


@pytest.mark.parametrize("state", ("regular", "limit", "oversized", "growing", "directory"))
def test_catalog_file_requires_stable_bounded_regular_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str,
) -> None:
    """普通导出及限额内文件可读；超限、非普通文件和消费期间增长须返回固定诊断。"""
    catalog = supported_tool_catalog().document()
    payload = json.dumps(catalog).encode("utf-8")
    limit = 2 * 1024 * 1024
    source = tmp_path / "catalog.json"
    if state == "directory":
        source.mkdir()
    else:
        padding = limit + int(state == "oversized") - len(payload) if state in {"limit", "oversized"} else 0
        source.write_bytes(payload + b" " * padding)
        source.chmod(0o644)
    if state == "growing":
        def decode_while_file_grows(text: str) -> dict[str, object]:
            result = read_catalog_document(text)
            with source.open("ab") as stream:
                stream.write(b" " * limit)
            return result

        monkeypatch.setattr(host_tool_management, "read_catalog_document", decode_while_file_grows)
    if state in {"regular", "limit"}:
        assert host_tool_management.read_catalog(source)["definition_hash"] == catalog["definition_hash"]
    else:
        with pytest.raises(DeploymentControlError) as captured:
            host_tool_management.read_catalog(source)
        assert captured.value.diagnostics[0].code == "TOOL_MANAGEMENT_INVALID"
