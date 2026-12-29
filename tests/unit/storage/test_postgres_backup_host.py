"""备份宿主编排的关闭与恢复边界；命令执行替身不创建或停止真实服务。"""

import asyncio
import io
import json
import shlex
import stat
import subprocess
import sys
import threading
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager, nullcontext
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Literal, cast
from unittest.mock import AsyncMock

import pytest

from agent_contracts.deployment.container import APPLICATION_POSTGRES_DATA_DIRECTORY
from app.infrastructure.postgres import PostgresProfile
from app.infrastructure.storage.postgres_backup import PostgresBackupArtifact, PostgresBackupError, PostgresRestoreSpec
from app.infrastructure.storage.postgres_backup import governance as backup_governance
from deploy import postgres_backup
from scripts.common.repository_layout import REPOSITORY_ROOT
from scripts.postgres_backup import host
from scripts.postgres_backup.config import ManagedBackupBinding
from scripts.postgres_backup.schedule import render_schedule


@pytest.mark.parametrize(("transport", "mismatch"), (
    ("maintenance_local", None), ("maintenance_local", "host"),
    ("maintenance_local", "filesystem"), ("maintenance_local", "mount"),
    ("mounted_filesystem", None), ("mounted_filesystem", "mount"),
))
def test_backup_destination_requires_local_host_or_registered_remote_mount(
    tmp_path: Path, transport: Literal["maintenance_local", "mounted_filesystem"], mismatch: str | None,
    monkeypatch: pytest.MonkeyPatch, prevalidated_windows_private_acl: None,
) -> None:
    """同机副本与远端挂载分别核对登记；挂载输入替身只验证决策，不形成异机备份证据。"""
    from app.infrastructure.storage.postgres_backup.contracts import BackupDestination, PostgresBackupSpec
    from app.infrastructure.storage.postgres_backup.destination import registered_destination

    source = PostgresProfile(
        instance_id="example-workbench", database_id="fixture-database", storage_generation="fixture-generation",
        domain="app_ops", purpose="backup", host="localhost", hostaddr="127.0.0.1", port=5432,
        dbname="fixture_test", user="fixture_backup", password="synthetic-password", sslmode="disable",
    )
    remote = transport == "mounted_filesystem"
    destination = BackupDestination(
        "foreign-host" if remote or mismatch == "host" else "fixture-host", "fixture-destination",
        tmp_path / "backup destination", tmp_path / "registration.json", transport,
    )
    destination.registration_file.write_text(json.dumps({
        "schema": "lyraflockPostgresBackupDestination/v1", "registration_ref": destination.registration_ref,
        "source_host_id": "fixture-host", "destination_host_id": destination.host_id,
        "root": str(destination.root), "transport": destination.transport,
        "filesystem_type": "nfs" if remote or mismatch == "filesystem" else None,
        "mount_source": "remote:/backup" if remote or mismatch == "mount" else None,
    }), encoding="utf-8")
    destination.registration_file.chmod(0o600)
    read_text = Path.read_text

    def mountinfo(path: Path, encoding: str | None = None) -> str:
        """仅替换 Linux 挂载观察；登记文件仍从真实私密文件读取。"""
        if path == Path("/proc/self/mountinfo"):
            observed_source = "other:/backup" if mismatch == "mount" else "remote:/backup"
            escapes = str.maketrans({" ": r"\040", "\t": r"\011", "\n": r"\012", "\\": r"\134"})
            mount_point = destination.root.as_posix().translate(escapes)
            return f"42 24 0:17 / {mount_point} rw - nfs {observed_source} rw\n"
        return read_text(path, encoding=encoding)

    monkeypatch.setattr(Path, "read_text", mountinfo)
    spec = PostgresBackupSpec(source, "fixture-host", "fixture-backup", tmp_path / "work", destination, (), 1024**2)
    if mismatch is None:
        assert registered_destination(spec) is not remote
    else:
        error = "registered_remote_mount_missing" if remote else "local_maintenance_binding_invalid"
        with pytest.raises(PostgresBackupError, match=error):
            registered_destination(spec)


@pytest.mark.platform_linux
@pytest.mark.skipif(sys.platform != "linux", reason="备份宿主锁使用真实 Linux flock")
@pytest.mark.parametrize("failure", ("contention", "operation"))
def test_backup_operation_lock_distinguishes_contention_from_body_io_failure(tmp_path: Path, failure: str) -> None:
    """只有取得锁时的竞争报告占用，锁内业务失败保留原异常且释放文件描述符。"""
    lock = tmp_path / "operation.lock"
    original = BlockingIOError("synthetic_operation_io_failure")
    expected = PostgresBackupError if failure == "contention" else BlockingIOError
    with pytest.raises(expected) as caught, host.operation_lock(lock):
        if failure == "contention":
            with host.operation_lock(lock):
                pytest.fail("competing backup acquired the lock")
        else:
            raise original
    if failure == "contention":
        assert str(caught.value) == "postgres_backup_operation_busy"
    else:
        assert caught.value is original
    with host.operation_lock(lock):
        pass


@pytest.mark.platform_linux
@pytest.mark.skipif(sys.platform != "linux", reason="容器备份客户端使用真实 Linux 私有目录和凭据文件")
@pytest.mark.parametrize("outcome", (
    "reconciled", "absent", "multiple", "invalid-id", "foreign-image", "foreign-owner",
    "lookup-failed", "remove-failed",
    "reconciled-repeated", "remove-failed-repeated", "cleanup-cancelled",
))
def test_backup_client_reconciles_unknown_create_without_replaying(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    """创建回执丢失时只回收本次完整身份，无法证明清理完成则保留挂载输入。"""
    from app.infrastructure.storage.postgres_backup import ContainerPostgresBackupTools
    from app.infrastructure.storage.postgres_backup import tools as backup_tools

    source = PostgresProfile(
        instance_id="fixture-source", database_id="fixture-database", storage_generation="fixture-generation",
        domain="app_ops", purpose="backup", host="localhost", hostaddr="127.0.0.1", port=5432,
        dbname="fixture_test", user="fixture_backup", password="synthetic-password", sslmode="disable",
    )
    tools = ContainerPostgresBackupTools(
        Path("/usr/bin/docker"), "postgres@sha256:" + "a" * 64, "fixture-network",
        "localhost", "127.0.0.1", 5432, "fixture-backup-",
    )
    workspace = tmp_path / "work"
    workspace.mkdir(mode=0o700)
    identifier, attempt = "a" * 64, ""
    actions: list[tuple[str, ...]] = []
    original = asyncio.CancelledError("create_response_lost")
    cleanup_entered, cleanup_allowed = asyncio.Event(), asyncio.Event()

    async def command(arguments: tuple[str, ...], _environment: dict[str, str], _timeout: float) -> str:
        nonlocal attempt
        actions.append(arguments)
        if arguments[1] == "create":
            attempt = arguments[arguments.index("--name") + 1]
            raise original
        if arguments[1] == "ps":
            if "id=" + identifier in arguments:
                return identifier + "\n"
            if outcome == "lookup-failed":
                raise PostgresBackupError("synthetic_lookup_failure")
            if outcome == "absent":
                return ""
            if outcome == "multiple":
                return identifier + "\n" + "b" * 64 + "\n"
            return "truncated-id\n" if outcome == "invalid-id" else identifier + "\n"
        if arguments[1] == "inspect":
            return json.dumps([{"Id": identifier, "Config": {
                "Image": "foreign-image" if outcome == "foreign-image" else tools.image,
                "Labels": {"com.lyraflock.app-operation": "postgres-full-backup",
                           "com.lyraflock.backup-attempt": "foreign-owner" if outcome == "foreign-owner" else attempt},
            }}])
        assert arguments[1:] == ("rm", "--force", "--volumes", identifier)
        assert list(workspace.glob(".pgpass-*"))
        if outcome.endswith("-repeated"):
            cleanup_entered.set()
            await cleanup_allowed.wait()
        if outcome.startswith("remove-failed"):
            raise PostgresBackupError("synthetic_remove_failure")
        if outcome == "cleanup-cancelled":
            raise asyncio.CancelledError("cleanup_interrupted")
        return ""

    monkeypatch.setattr(backup_tools, "_command", command)

    async def scenario() -> None:
        operation = asyncio.create_task(tools.run(
            "pg_basebackup", ("--version",), workspace=workspace, source=source, timeout_seconds=30,
        ))
        if outcome.endswith("-repeated"):
            try:
                await asyncio.wait_for(cleanup_entered.wait(), 1)
                operation.cancel("later_cancel_1")
                await asyncio.sleep(0)
                operation.cancel("later_cancel_2")
                await asyncio.sleep(0)
                assert not operation.done() and list(workspace.glob(".pgpass-*"))
            finally:
                cleanup_allowed.set()
        await operation

    reconciled = outcome.startswith("reconciled")
    expected = BaseExceptionGroup if outcome == "cleanup-cancelled" else (
        asyncio.CancelledError if reconciled else PostgresBackupError
    )
    with pytest.raises(expected) as captured:
        asyncio.run(scenario())
    assert sum(arguments[1] == "create" for arguments in actions) == 1
    assert not any(arguments[1] == "start" for arguments in actions)
    removed = [arguments for arguments in actions if arguments[1] == "rm"]
    assert bool(removed) is (reconciled or outcome.startswith("remove-failed") or outcome == "cleanup-cancelled")
    assert bool(list(workspace.glob(".pgpass-*"))) is not reconciled
    if reconciled:
        assert captured.value is original
    elif isinstance(captured.value, BaseExceptionGroup):
        assert captured.value.subgroup(asyncio.CancelledError) is not None
        assert captured.value.subgroup(PostgresBackupError) is not None
    else:
        assert str(captured.value) == "postgres_backup_client_cleanup_unconfirmed"
        context = captured.value.__context__
        if outcome.endswith("-repeated"):
            assert isinstance(context, asyncio.CancelledError) and context.args == ("later_cancel_1",)
            context = context.__context__
        assert context is original


@pytest.mark.parametrize("failure_kind", ("ordinary", "unconfirmed", "freeze-error", "grouped"))
def test_backup_work_directory_retains_unconfirmed_inputs_after_outer_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_kind: str,
) -> None:
    """真实备份入口只保留未确认清理的输入；写方恢复错误不能解除该保留责任。"""
    from app.infrastructure.storage.postgres_backup import service
    from app.infrastructure.storage.postgres_backup.contracts import (
        BackupDestination,
        BackupFreezeReceipt,
        PostgresBackupCleanupUnconfirmed,
        PostgresBackupSpec,
        PostgresBackupTools,
    )

    source = PostgresProfile(
        instance_id="fixture-source", database_id="fixture-database", storage_generation="fixture-generation",
        domain="app_ops", purpose="backup", host="localhost", hostaddr="127.0.0.1", port=5432,
        dbname="fixture_test", user="fixture_backup", password="synthetic-password", sslmode="disable",
    )
    workspace = tmp_path / "work"
    workspace.mkdir(mode=0o700)
    spec = PostgresBackupSpec(
        source, "fixture-host", "fixture-backup", workspace,
        BackupDestination("remote-host", "fixture-registration", tmp_path / "destination", tmp_path / "registration"),
        (), 1024 * 1024,
    )
    unconfirmed = PostgresBackupCleanupUnconfirmed("postgres_backup_client_cleanup_unconfirmed")
    failure = PostgresBackupError("synthetic_tool_failure") if failure_kind == "ordinary" else (
        ExceptionGroup("cleanup_group", [ValueError("other_failure"), unconfirmed])
        if failure_kind == "grouped" else unconfirmed
    )
    inputs: list[Path] = []

    async def run(_tool: str, _arguments: tuple[str, ...], *, workspace: Path, **_kwargs: object) -> str:
        marker = workspace / "owned-input"
        marker.write_bytes(b"unconfirmed input")
        inputs.append(marker)
        raise failure

    @asynccontextmanager
    async def freeze() -> AsyncIterator[BackupFreezeReceipt]:
        try:
            yield BackupFreezeReceipt(
                source.instance_id, source.database_id, source.storage_generation, "fixture-freeze",
                1, "a" * 64, 1, "b" * 64,
            )
        finally:
            if failure_kind == "freeze-error":
                raise OSError("synthetic_writer_restart_failure") from None

    # 目录所有权不依赖真实挂载、容量或数据库；冻结回执及入口中的工作目录管理使用实际实现。
    monkeypatch.setattr(service, "_spec", lambda _spec: None)
    monkeypatch.setattr(service, "_source_identity", AsyncMock(return_value={
        "deployment_kind": "production", "server_major": 18,
    }))
    expected = OSError if failure_kind == "freeze-error" else type(failure)
    with pytest.raises(expected) as captured:
        asyncio.run(service.create_postgres_full_backup(
            spec, b"k" * 32, tools=cast(PostgresBackupTools, SimpleNamespace(run=run)), freeze=freeze,
        ))
    assert len(inputs) == 1 and inputs[0].exists() is (failure_kind != "ordinary")
    if failure_kind == "freeze-error":
        assert captured.value.__context__ is unconfirmed
    else:
        assert captured.value is failure


@pytest.mark.parametrize("failure", ("usage", "unknown-command", "abbreviated-binding", "operation", "write", None))
def test_backup_cli_preserves_usage_operation_and_result_failure_boundaries(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], failure: str | None,
) -> None:
    """用法错误不读私密绑定，操作失败保留分类，已完成操作的输出失败不会伪装成重新执行的理由。"""
    from scripts.postgres_backup import __main__ as cli

    calls: list[str] = []
    # 绑定端口替身只提供 CLI 使用的锁路径；操作替身不读取凭据或启动数据库。
    binding = cast(ManagedBackupBinding, SimpleNamespace(operation_lock=Path("/fixture/operation.lock")))
    document = {"backup_set_ref": "fixture-backup", "verified": True}

    def load(_path: Path) -> ManagedBackupBinding:
        calls.append("binding")
        return binding

    async def create(selected: ManagedBackupBinding, *, backup_ref: str | None = None) -> dict[str, object]:
        assert selected is binding and backup_ref == "fixture-backup"
        calls.append("operation")
        if failure == "operation":
            raise PostgresBackupError("fixture_backup_operation_failed")
        return document

    class OutputFailure(io.StringIO):
        """结果写入立即失败；缓冲刷新失败由真实管道用例覆盖。"""

        def write(self, text: str) -> int:
            raise OSError("private output detail")

    argv = ["postgres-backup", "--binding", "/fixture/PRIVATE_SENTINEL/private.json",
            "create", "--backup-set-ref", "fixture-backup"]
    usage_failure = failure in {"usage", "unknown-command", "abbreviated-binding"}
    if failure == "usage":
        argv.extend(("--catalog-digest", "PRIVATE_SENTINEL"))
    elif failure == "unknown-command":
        argv[3] = "PRIVATE_SENTINEL"
    elif failure == "abbreviated-binding":
        argv[1] = "--bind"
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(cli, "load_binding", load)
    monkeypatch.setattr(cli, "operation_lock", lambda _path: nullcontext())
    monkeypatch.setattr(cli, "create", create)
    with monkeypatch.context() as output_patch:
        if failure == "write":
            output_patch.setattr(sys, "stdout", OutputFailure())
        if failure is None:
            cli.main()
        else:
            with pytest.raises(SystemExit) as captured:
                cli.main()
            assert captured.value.code == (2 if usage_failure else 1)

    output = capsys.readouterr()
    assert calls == ([] if usage_failure else ["binding", "operation"])
    if failure is None:
        assert json.loads(output.out) == document
        assert output.err == ""
    elif usage_failure:
        assert output.out == "" and output.err.startswith("postgres-backup: ")
        assert "PRIVATE_SENTINEL" not in output.err
        if failure == "usage":
            assert "只有 prune 需要 --catalog-digest" in output.err
    else:
        assert output.out == ""
        assert json.loads(output.err) == {"schema": "lyraflockPostgresBackupFailure/v1", "code": (
            "fixture_backup_operation_failed" if failure == "operation" else "postgres_backup_result_emission_failed"
        )}


def test_backup_cli_closed_output_pipe_keeps_classified_failure_exit() -> None:
    """真实管道提前关闭后正确退出；绑定和备份端口替身避免把无关冷导入计入退出预算。"""
    program = (
        "import sys\n"
        "sys.stdin.read(1)\n"
        f"sys.path[:] = {sys.path!r}\n"
        "from types import ModuleType\n"
        "for name, exports in {\n"
        "    'catalog': ('preview', 'prune'),\n"
        "    'config': ('load_binding',),\n"
        "    'host': ('operation_lock',),\n"
        "    'schedule': ('render_schedule',),\n"
        "    'service': ('create', 'restore', 'verify'),\n"
        "}.items():\n"
        "    module = ModuleType('scripts.postgres_backup.' + name)\n"
        "    for export in exports:\n"
        "        setattr(module, export, lambda *args, **kwargs: {})\n"
        "    sys.modules[module.__name__] = module\n"
        "from scripts.postgres_backup import __main__ as cli\n"
        "cli.main()\n"
    )
    with subprocess.Popen(
        [sys.executable, "-c", program, "--binding", "/unused", "render-schedule"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as process:
        assert process.stdout is not None
        process.stdout.close()
        process.stdout = None
        try:
            _stdout, stderr = process.communicate(input=b"x", timeout=5)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
    assert process.returncode == 1
    assert json.loads(stderr) == {
        "schema": "lyraflockPostgresBackupFailure/v1", "code": "postgres_backup_result_emission_failed",
    }


@pytest.mark.parametrize("resources", (None, [], 0, "invalid", True))
def test_host_backup_rejects_non_object_resource_registration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resources: object,
) -> None:
    """登记清单必须是 JSON 对象；其他合法 JSON 值统一返回可诊断的登记错误。"""
    binding, manifest, python = (tmp_path / name for name in ("backup.json", "resources.json", "python"))
    documents = {
        binding: json.dumps({
            "format": "lyraflockManagedPostgresBackup/v1", "instance_id": "synthetic-instance",
            "python_executable": str(python), "code_root": str(tmp_path),
            "resources_manifest": str(manifest), "writers": {"systemd_units": [], "containers": []},
        }).encode(),
        manifest: json.dumps(resources).encode(),
    }
    # 文件身份替身隔离宿主权限；登记内容仍经过真实 JSON 解析与命令构造边界。
    monkeypatch.setattr(postgres_backup, "validate_root_exclusive_directory_chain", lambda *_args: None)
    monkeypatch.setattr(postgres_backup, "read_stable_bytes", lambda path, **_kwargs: documents[path])
    original_stat = Path.stat
    monkeypatch.setattr(Path, "stat", lambda path, **kwargs: (
        SimpleNamespace(st_uid=0, st_mode=stat.S_IFREG | 0o600, st_nlink=1)
        if path in {binding, manifest, python, tmp_path} else original_stat(path, **kwargs)
    ))
    with pytest.raises(ValueError, match="^postgres_backup_host_registration_invalid$"):
        postgres_backup.managed_backup_command(binding, "create")


@pytest.mark.parametrize("failure", ["stop_error", "cancelled"])
def test_freeze_restores_original_writer_even_if_stop_outcome_is_unknown(
    monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    """停止回执错误或取消不能漏重启原先运行的写者，也不能误启动原先停止的写者。"""
    # 故障注入替身：仅固定两个写者的原状态，命令端口注入停止错误与取消。
    binding = cast(ManagedBackupBinding, SimpleNamespace(
        source=lambda: object(), writers=SimpleNamespace(systemd_units=("already-stopped", "running-writer"),
                                                       containers=())))
    actions: list[tuple[str, str]] = []

    async def running(selected: ManagedBackupBinding, kind: str, name: str) -> bool:
        assert selected is binding and kind == "systemd"
        return name == "running-writer"

    async def action(selected: ManagedBackupBinding, kind: str, name: str, verb: str) -> None:
        assert selected is binding and kind == "systemd"
        actions.append((name, verb))
        if verb == "stop":
            if failure == "cancelled":
                raise asyncio.CancelledError()
            raise PostgresBackupError("synthetic_stop_outcome_unknown")

    monkeypatch.setattr(host, "_running", running)
    monkeypatch.setattr(host, "_writer_action", action)

    async def scenario() -> None:
        with pytest.raises(asyncio.CancelledError if failure == "cancelled" else PostgresBackupError):
            async with host.freeze_writers(binding, "synthetic-freeze"):
                pytest.fail("停止尚未确认，不得进入备份窗口")
        assert actions == [("running-writer", "stop"), ("running-writer", "start")]

    asyncio.run(scenario())


def test_missing_systemd_writer_is_not_treated_as_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    async def command(arguments: tuple[str, ...], timeout: int = 60) -> str:
        assert "--property=LoadState" in arguments
        return "LoadState=not-found\n"

    monkeypatch.setattr(host, "command", command)
    with pytest.raises(PostgresBackupError, match="writer_not_loaded"):
        # 故障注入替身：systemd 缺失分支不读取绑定，替换命令回执验证不得视为正常停止。
        asyncio.run(host._running(cast(ManagedBackupBinding, object()), "systemd", "missing.service"))


@pytest.mark.parametrize("failure", (
    pytest.param(PostgresBackupError("synthetic_stop_outcome_unknown"), id="operation-failed"),
    pytest.param(asyncio.CancelledError("operation_control"), id="original-cancelled"),
    pytest.param(KeyboardInterrupt("operation_control"), id="original-interrupt"),
    pytest.param(SystemExit("operation_control"), id="original-exit"),
    pytest.param(BaseExceptionGroup("operation_group", [ValueError("ordinary"), BaseExceptionGroup(
        "nested", [asyncio.CancelledError("operation_control"), KeyboardInterrupt("operation_control")],
    )]), id="original-group"),
))
def test_repeated_cancellation_waits_for_original_writer_restart(
    monkeypatch: pytest.MonkeyPatch, failure: BaseException,
) -> None:
    """重复取消仍完成原写方恢复；原控制异常及异常组按原对象交付。"""
    source = SimpleNamespace(instance_id="source", database_id="database", storage_generation="generation")
    binding = cast(ManagedBackupBinding, SimpleNamespace(
        source=lambda: source, writers=SimpleNamespace(systemd_units=("running-writer",), containers=()),
        maintenance_profile_files={}, ledger_path=Path("/unused-ledger"), key_file=Path("/unused-key"),
        revocation_path=Path("/unused-revocations"),
    ))
    entered, allowed = asyncio.Event(), asyncio.Event()
    restarted: list[str] = []
    cause = ValueError("synthetic_cause")
    failure.__cause__ = cause

    @asynccontextmanager
    async def checkpoint(**_kwargs: object) -> AsyncIterator[dict[str, object]]:
        # 治理端口替身仅让实际上下文进入 yield，控制异常由备份调用体抛出。
        yield {"deletion_revision": 0, "deletion_digest": "a" * 64,
               "revocation_revision": 0, "revocation_digest": "b" * 64}

    async def action(_binding: ManagedBackupBinding, _kind: str, name: str, verb: str) -> None:
        # 故障注入在真实 finally 内暂停恢复命令；没有 PG 或 systemd 环境前提。
        if verb == "stop":
            if isinstance(failure, PostgresBackupError):
                raise failure
            return
        entered.set()
        await allowed.wait()
        restarted.append(name)

    monkeypatch.setattr(host, "_running", AsyncMock(side_effect=(True, False)))
    monkeypatch.setattr(host, "_writer_action", action)
    monkeypatch.setattr(host, "backup_governance_checkpoint", checkpoint)

    async def scenario() -> None:
        async def freeze() -> BaseException:
            try:
                async with host.freeze_writers(binding, "synthetic-freeze"):
                    raise failure
            except BaseException as error:
                # 将控制流作为结果观察，避免 KeyboardInterrupt/SystemExit 逃出 asyncio.Task。
                return error

        parent = asyncio.create_task(freeze())
        try:
            await asyncio.wait_for(entered.wait(), 1)
            parent.cancel("first")
            await asyncio.sleep(0)
            parent.cancel("second")
            await asyncio.sleep(0)
            still_waiting = not parent.done()
        finally:
            allowed.set()
        delivered = await parent
        if isinstance(failure, PostgresBackupError):
            assert isinstance(delivered, asyncio.CancelledError) and delivered.args == ("first",)
        else:
            assert delivered is failure and delivered.__cause__ is cause
        assert still_waiting and restarted == ["running-writer"]

    asyncio.run(scenario())


@pytest.mark.parametrize("exit_fails", (False, True), ids=("original-control-group", "exit-failure"))
def test_freeze_keeps_control_and_cleanup_failures_through_governance_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exit_fails: bool,
) -> None:
    """真实宿主、治理上下文和线程 runner 串联；仅在文件锁退出边界控制取消时序。"""
    original = BaseExceptionGroup("operation_group", [ValueError("ordinary"), BaseExceptionGroup(
        "nested", [asyncio.CancelledError("operation_cancel"), KeyboardInterrupt("operation_interrupt")],
    )])
    cause = ValueError("operation_cause")
    cleanup_failure = OSError("synthetic_lock_exit_failure")
    source = SimpleNamespace(instance_id="source", database_id="database", storage_generation="generation")
    binding = cast(ManagedBackupBinding, SimpleNamespace(
        source=lambda: source, writers=SimpleNamespace(systemd_units=(), containers=()),
        maintenance_profile_files={}, ledger_path=tmp_path / "ledger", key_file=tmp_path / "key",
        revocation_path=tmp_path / "revocations",
    ))
    monkeypatch.setattr(backup_governance, "load_backup_key", lambda _path: b"k" * 32)
    monkeypatch.setattr(backup_governance, "read_tombstone_ledger", lambda *_args, **_kwargs: SimpleNamespace(
        updated_at=datetime(2026, 1, 1, tzinfo=UTC),
    ))
    monkeypatch.setattr(backup_governance, "deletion_ledger_digest", lambda _data: "a" * 64)

    @asynccontextmanager
    async def revocations(*_args: object, **_kwargs: object) -> AsyncIterator[SimpleNamespace]:
        yield SimpleNamespace(facts=SimpleNamespace(revision=1, digest="b" * 64))

    monkeypatch.setattr(backup_governance, "revocation_checkpoint", revocations)

    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        closing, release = asyncio.Event(), threading.Event()
        closed: list[Path] = []

        @contextmanager
        def ledger_lock(path: Path, **_kwargs: object) -> Iterator[Path]:
            try:
                yield path
            finally:
                loop.call_soon_threadsafe(closing.set)
                assert release.wait(2), "test did not release lock cleanup"
                closed.append(path)
                if exit_fails:
                    raise cleanup_failure

        monkeypatch.setattr(backup_governance, "exclusive_tombstone_ledger_update", ledger_lock)

        async def observe() -> BaseException:
            try:
                async with host.freeze_writers(binding, "synthetic-freeze"):
                    raise original from cause
            except BaseException as error:
                return error

        parent = asyncio.create_task(observe())
        try:
            await asyncio.wait_for(closing.wait(), 1)
            parent.cancel("first_cleanup_cancel")
            await asyncio.sleep(0)
            parent.cancel("second_cleanup_cancel")
            await asyncio.sleep(0)
            still_waiting = not parent.done()
        finally:
            release.set()
        delivered = await parent
        assert delivered is (cleanup_failure if exit_fails else original)
        if not exit_fails:
            assert delivered.__cause__ is cause
        assert still_waiting and closed == [binding.ledger_path]

    asyncio.run(scenario())


@pytest.mark.parametrize(("outcome", "control_failure"), (
    *(pytest.param(outcome, None, id=outcome) for outcome in (
        "ready", "deadline", "create-failed", "create-cancelled", "identity-invalid", "start-cancelled", "replaced",
        "cleanup-cancelled", "cleanup-failed", "cleanup-pool-group", "launch-budget", "launch-exhausted",
    )),
    pytest.param("body-control", asyncio.CancelledError("operation_control"), id="original-cancelled"),
    pytest.param("body-control", KeyboardInterrupt("operation_control"), id="original-interrupt"),
    pytest.param("body-control", SystemExit("operation_control"), id="original-exit"),
    pytest.param("body-control", BaseExceptionGroup("operation_group", [ValueError("ordinary"), BaseExceptionGroup(
        "nested", [asyncio.CancelledError("operation_control"), SystemExit("operation_control")],
    )]), id="original-group"),
))
def test_restore_candidate_keeps_its_identity_through_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str, control_failure: BaseException | None,
) -> None:
    """只有本轮已取得 ID 的候选可启动和停止；取消不扩大清理归属，关闭失败完整交付。"""
    source = PostgresProfile(
        instance_id="fixture-source", database_id="fixture-database", storage_generation="fixture-generation",
        domain="app_ops", purpose="migration", host="localhost", hostaddr="127.0.0.1", port=5432,
        dbname="fixture_test", user="fixture_migration", password="synthetic-password", sslmode="disable",
    )
    artifact = PostgresBackupArtifact(
        tmp_path / "backup", "fixture-backup", source.instance_id, source.database_id, source.storage_generation,
        18, "123", "a" * 64, "b" * 64, 1, "c" * 64, 1,
    )
    spec = PostgresRestoreSpec(artifact, "fixture-restore", tmp_path / "candidate")
    binding = cast(ManagedBackupBinding, SimpleNamespace(
        source_admin_profile_file=tmp_path / "admin.json",
        restore=SimpleNamespace(port=5433, image="postgres@sha256:" + "a" * 64),
        tools=SimpleNamespace(docker_executable=Path("/usr/bin/docker")),
    ))
    database = SimpleNamespace(astart=AsyncMock(), aclose=AsyncMock())
    bind = AsyncMock()
    monkeypatch.setattr(host, "load_postgres_profile", lambda _path: source)
    monkeypatch.setattr(host, "PostgresDatabase", lambda _profile: database)
    monkeypatch.setattr(host, "bind_restored_database", bind)
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(host, "time", SimpleNamespace(monotonic=lambda: clock.now))
    identifier = "a" * 64
    state = {"created": False}
    actions: list[tuple[str, ...]] = []
    stopped: list[str] = []
    cleanup_entered, cleanup_allowed = asyncio.Event(), asyncio.Event()
    cause = ValueError("synthetic_cause")
    if control_failure is not None:
        control_failure.__cause__ = cause
    pool_failure = BaseExceptionGroup("pool_close_group", [OSError("ordinary_close"), BaseExceptionGroup(
        "nested", [KeyboardInterrupt("close_control")],
    )])
    if outcome == "cleanup-pool-group":
        async def close_database() -> None:
            cleanup_entered.set()
            await cleanup_allowed.wait()
            raise pool_failure from cause

        database.aclose.side_effect = close_database

    async def command(arguments: tuple[str, ...], timeout: float = 60) -> str:
        # 命令边界替身只按完整 ID 控制原对象，同名替换不授予清理权。
        action = arguments[1]
        actions.append(arguments)
        if action == "ps":
            selector = arguments[arguments.index("--filter") + 1]
            assert selector == "id=" + identifier
            return identifier + "\n" if state["created"] else ""
        if action == "create":
            if outcome == "create-failed":
                raise PostgresBackupError("synthetic_create_failed")
            state["created"] = True
            if outcome == "create-cancelled":
                raise asyncio.CancelledError()
            if outcome in {"launch-budget", "launch-exhausted"}:
                clock.now = 59.5 if outcome == "launch-budget" else 60.0
            return identifier + (" \n" if outcome == "identity-invalid" else "\n")
        if action == "start" and outcome == "launch-budget":
            assert timeout == pytest.approx(0.5)
        if action == "start" and outcome == "start-cancelled":
            raise asyncio.CancelledError()
        if action == "stop":
            if outcome.startswith("cleanup-") or control_failure is not None:
                cleanup_entered.set()
                await cleanup_allowed.wait()
                if outcome == "cleanup-failed":
                    raise PostgresBackupError("synthetic_cleanup_failed")
            assert arguments[-1] == identifier
            stopped.append(identifier)
        if action == "exec":
            assert arguments[3:] == ("pg_isready", "-h", "127.0.0.1", "-p", "5432")
            assert timeout == 3
            if outcome == "deadline":
                clock.now = 29.9
                raise PostgresBackupError("postgres_backup_tool_failed")
        return ""

    async def backoff(delay: float) -> None:
        assert delay == 0.2
        clock.now += delay

    monkeypatch.setattr(host, "command", command)
    if outcome == "deadline":
        monkeypatch.setattr(asyncio, "sleep", backoff)

    async def scenario() -> None:
        async with host.start_restore_candidate(binding, spec, "fixture-container") as candidate:
            assert cast(object, candidate) is database
            if control_failure is not None:
                raise control_failure
            if outcome == "replaced":
                state["created"] = False

    async def cancel_cleanup() -> None:
        async def observe() -> BaseException:
            try:
                await scenario()
            except BaseException as error:
                return error
            raise AssertionError("取消后必须交付失败")

        parent = asyncio.create_task(observe())
        try:
            await asyncio.wait_for(cleanup_entered.wait(), 1)
            parent.cancel("first")
            await asyncio.sleep(0)
            parent.cancel("second")
            await asyncio.sleep(0)
            still_waiting = not parent.done()
        finally:
            cleanup_allowed.set()
        delivered = await parent
        assert still_waiting
        if control_failure is not None:
            assert delivered is control_failure and delivered.__cause__ is cause
        elif outcome == "cleanup-pool-group":
            assert delivered is pool_failure and delivered.__cause__ is cause
        elif outcome == "cleanup-failed":
            assert isinstance(delivered, PostgresBackupError) and str(delivered) == "synthetic_cleanup_failed"
        else:
            assert isinstance(delivered, asyncio.CancelledError) and delivered.args == ("first",)

    if outcome.startswith("cleanup-") or control_failure is not None:
        asyncio.run(cancel_cleanup())
    elif outcome in {"create-cancelled", "start-cancelled"}:
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(scenario())
    elif outcome in {"create-failed", "deadline", "identity-invalid", "launch-exhausted"}:
        code = {
            "create-failed": "synthetic_create_failed",
            "deadline": "postgres_restore_start_deadline_exceeded",
            "identity-invalid": "postgres_restore_container_identity_invalid",
            "launch-exhausted": "postgres_restore_start_deadline_exceeded",
        }[outcome]
        with pytest.raises(PostgresBackupError, match="^" + code + "$"):
            asyncio.run(scenario())
    else:
        asyncio.run(scenario())
    assert stopped == ([identifier] if outcome in {
        "ready", "deadline", "start-cancelled", "cleanup-cancelled", "cleanup-pool-group", "body-control",
        "launch-budget", "launch-exhausted",
    } else [])
    if outcome == "launch-exhausted":
        assert not any(arguments[1] == "start" for arguments in actions)
    for arguments in actions:
        if arguments[1] == "create":
            assert arguments[arguments.index("--env") + 1] == f"PGDATA={APPLICATION_POSTGRES_DATA_DIRECTORY}"
            assert arguments[arguments.index("--mount") + 1] == (
                f"type=bind,src={spec.target_root / 'postgres'},dst={APPLICATION_POSTGRES_DATA_DIRECTORY}"
            )
        elif arguments[1] in {"start", "exec"}:
            assert arguments[2] == identifier
        elif arguments[1] == "stop":
            assert arguments[2:] == ("--timeout", "15", identifier)
    assert sum(arguments[1] == "exec" for arguments in actions) == int(outcome in {
        "ready", "deadline", "replaced", "cleanup-cancelled", "cleanup-failed", "cleanup-pool-group", "body-control",
        "launch-budget",
    })
    assert bind.await_count == database.astart.await_count == int(outcome in {
        "ready", "replaced", "cleanup-cancelled", "cleanup-failed", "cleanup-pool-group", "body-control",
        "launch-budget",
    })
    assert database.aclose.await_count == int(outcome in {
        "ready", "deadline", "start-cancelled", "replaced", "cleanup-cancelled", "cleanup-failed", "cleanup-pool-group",
        "body-control", "launch-budget", "launch-exhausted",
    })


@pytest.mark.parametrize("deployment_kind", ("production", "workbench"))
def test_schedule_binds_daily_backup_and_weekly_restore_without_running_them(
    tmp_path: Path, deployment_kind: str,
) -> None:
    python = tmp_path / "python${BACKUP_PYTHON} binary"
    binding_file = tmp_path / "private-${BACKUP_BINDING}.json"
    # 故障注入替身：仅投影调度渲染需要的固定身份和路径，禁止执行服务或读取真实凭据。
    binding = cast(ManagedBackupBinding, SimpleNamespace(
        instance_id="synthetic-instance", python_executable=python, code_root=REPOSITORY_ROOT,
        command_timeout_seconds=30, deployment_kind=deployment_kind))
    units = render_schedule(binding, binding_file)
    assert len(units) == 4 and not tuple(tmp_path.iterdir())
    timers = "".join(value for name, value in units.items() if name.endswith(".timer"))
    services = "".join(value for name, value in units.items() if name.endswith(".service"))
    assert "OnCalendar=*-*-* 02:00:00 UTC" in timers and "OnCalendar=Sun *-*-* 03:00:00 UTC" in timers
    # 本样例只含双引号与反斜杠转义，解码后核对字面参数。
    commands = [
        shlex.split(line.removeprefix("ExecStart=:"))
        for line in services.splitlines() if line.startswith("ExecStart=:")
    ]
    assert len(commands) == 2
    assert {command[-1] for command in commands} == {"create", "restore-rehearsal"}
    for command in commands:
        assert command[0] == str(python)
        assert command[-3:-1] == ["--binding", str(binding_file)]
        module_roots = json.loads(command[5])
        assert str(REPOSITORY_ROOT / "src") in module_roots
        assert str(REPOSITORY_ROOT / "devtools/src") not in module_roots
    assert "User=root\nUMask=0077" in services and "KillMode=control-group" in services
    with pytest.raises(ValueError):
        render_schedule(binding, Path("relative-binding.json"))
