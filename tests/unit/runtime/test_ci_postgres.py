"""验证 CI 数据库与物理集群隔离、备份客户端身份及本轮资源回收边界。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.infrastructure.postgres import PostgresProfile
from app.infrastructure.storage.postgres_backup import (
    ContainerPostgresBackupTools,
    PostgresBackupError,
)
from app.infrastructure.storage.postgres_backup import tools as backup_tools


def test_ci_uses_the_application_image_without_a_knowledge_candidate(tmp_path: Path) -> None:
    """应用数据库可独立升级，同摘要的其他仓库和同仓库的其他摘要都不能替代。"""
    from agent_contracts.deployment.container import APPLICATION_POSTGRES_IMAGE, APPLICATION_POSTGRES_IMAGE_KEY
    from scripts.common.repository_layout import REPOSITORY_ROOT
    from scripts.release.supply_chain import SUPPLY_CHAIN_LOCK_PATH
    from tests.ci_postgres import locked_postgres_image

    path = tmp_path / SUPPLY_CHAIN_LOCK_PATH
    path.parent.mkdir()
    shutil.copyfile(REPOSITORY_ROOT / SUPPLY_CHAIN_LOCK_PATH, path)
    assert locked_postgres_image(tmp_path) == APPLICATION_POSTGRES_IMAGE
    document = json.loads(path.read_bytes())
    for ref in ("other/" + APPLICATION_POSTGRES_IMAGE, "postgres@sha256:" + "0" * 64):
        document["container_images"][APPLICATION_POSTGRES_IMAGE_KEY] = ref
        path.write_text(json.dumps(document), encoding="utf-8")
        with pytest.raises(ValueError):
            locked_postgres_image(tmp_path)


@pytest.mark.parametrize("container_user", ["0:0", "1001:1001"])
def test_backup_client_uses_explicit_numeric_container_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, container_user: str,
) -> None:
    captured: list[tuple[str, ...]] = []
    timeouts: list[float] = []
    clock = iter((100.0, 103.0))
    monkeypatch.setattr(backup_tools, "private_directory", lambda path: path)
    monkeypatch.setattr(backup_tools, "monotonic", lambda: next(clock))

    async def command(args: tuple[str, ...], _environment: dict[str, str], timeout: float) -> str:
        captured.append(args)
        timeouts.append(timeout)
        return "a" * 64 + "\n" if args[1] == "create" else "ok"

    monkeypatch.setattr(backup_tools, "_command", command)
    client = ContainerPostgresBackupTools(
        docker_executable=tmp_path / "docker", image="postgres@sha256:" + "a" * 64,
        network="ci-network", client_host="postgres", client_hostaddr="172.18.0.2", client_port=5432,
        container_prefix="cipg-42-1-", container_user=container_user,
    )
    assert asyncio.run(client.run(
        "pg_verifybackup", (), workspace=tmp_path, source=None, timeout_seconds=10,
    )) == "ok"
    assert captured[0][captured[0].index("--user") + 1] == container_user
    assert captured[1] == (str(client.docker_executable), "start", "--attach", "a" * 64)
    assert timeouts == [10, 7.0]


def test_backup_client_rejects_non_numeric_container_user(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(backup_tools, "private_directory", lambda path: path)
    client = ContainerPostgresBackupTools(
        docker_executable=tmp_path / "docker", image="postgres@sha256:" + "a" * 64,
        network="ci-network", client_host="postgres", client_hostaddr="172.18.0.2", client_port=5432,
        container_prefix="cipg-42-1-", container_user="root",
    )
    with pytest.raises(PostgresBackupError, match="postgres_backup_client_container_binding_invalid"):
        asyncio.run(client.run("pg_verifybackup", (), workspace=tmp_path, source=None, timeout_seconds=10))


def test_backup_client_cleanup_preserves_same_name_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """原容器已消失且名称被复用后，失败清理仍只触及原 ID，保留同名替换对象。"""
    identifier = "a" * 64
    foreign_exists = False
    name = ""
    commands: list[tuple[str, ...]] = []
    monkeypatch.setattr(backup_tools, "private_directory", lambda path: path)

    async def command(args: tuple[str, ...], _environment: dict[str, str], _timeout: float) -> str:
        nonlocal name, foreign_exists
        commands.append(args)
        if args[1] == "create":
            name = args[args.index("--name") + 1]
            return identifier + "\n"
        if args[1] == "start":
            foreign_exists = True
            raise PostgresBackupError("postgres_backup_tool_failed")
        if args[1] == "rm":
            if args[-1] == name:
                foreign_exists = False
                return ""
            raise PostgresBackupError("original_container_already_removed")
        assert args[1] == "ps"
        return "b" * 64 + "\n" if foreign_exists and any(arg.startswith("name=") for arg in args) else ""

    monkeypatch.setattr(backup_tools, "_command", command)
    client = ContainerPostgresBackupTools(
        tmp_path / "docker", "postgres@sha256:" + "a" * 64, "ci-network",
        "postgres", "172.18.0.2", 5432, "cipg-42-1-",
    )
    with pytest.raises(PostgresBackupError, match="postgres_backup_tool_failed"):
        asyncio.run(client.run("pg_verifybackup", (), workspace=tmp_path, source=None, timeout_seconds=10))
    assert foreign_exists
    assert [args[-1] for args in commands if args[1] == "rm"] == [identifier]
    assert commands[-1][commands[-1].index("--filter") + 1] == "id=" + identifier


def test_backup_client_retains_password_until_cleanup_survives_repeated_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """取消不会让清理脱离所有者，也不会提前删除仍挂载给客户端的密码文件。"""
    monkeypatch.setattr(backup_tools, "private_directory", lambda path: path)
    source = PostgresProfile(
        "fixture", "fixture", "fixture", "app_ops", "postgres", "172.18.0.2", 5432,
        "app_ops", "backup_role", "synthetic-password", sslmode="disable", purpose="backup",
    )
    client = ContainerPostgresBackupTools(
        tmp_path / "docker", "postgres@sha256:" + "a" * 64, "ci-network",
        "postgres", "172.18.0.2", 5432, "cipg-42-1-",
    )

    async def scenario() -> None:
        entered, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
        password_present_at_removal = False
        removed: list[str] = []

        async def command(args: tuple[str, ...], _environment: dict[str, str], _timeout: float) -> str:
            nonlocal password_present_at_removal
            if args[1] == "create":
                return "a" * 64 + "\n"
            if args[1] == "start":
                raise asyncio.CancelledError("operation_cancelled")
            assert args[1] == "rm"
            entered.set()
            try:
                await release.wait()
                password_present_at_removal = bool(tuple(tmp_path.glob(".pgpass-*")))
                removed.append(args[-1])
                return ""
            finally:
                finished.set()

        monkeypatch.setattr(backup_tools, "_command", command)
        task = asyncio.create_task(client.run(
            "pg_basebackup", (), workspace=tmp_path, source=source, timeout_seconds=10,
        ))
        await entered.wait()
        task.cancel("second_cancel")
        await asyncio.sleep(0)
        task.cancel("third_cancel")
        await asyncio.sleep(0)
        still_waiting = not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError) as captured:
            await task
        await finished.wait()
        assert still_waiting and password_present_at_removal
        assert removed == ["a" * 64]
        assert captured.value.args == ("operation_cancelled",)
        assert not tuple(tmp_path.glob(".pgpass-*"))

    asyncio.run(scenario())


@pytest.mark.parametrize("cancel_phase", ["creation", "cleanup"])
def test_backup_command_reaps_its_process_before_repeated_cancellation_returns(
    monkeypatch: pytest.MonkeyPatch, cancel_phase: str,
) -> None:
    """创建与退出均持有到终态，重复取消不遗弃命令进程；不启动 Docker。"""
    async def scenario() -> None:
        started, reaping, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        creating, created = asyncio.Event(), asyncio.Event()
        waits = 0
        killed: list[int] = []
        process = SimpleNamespace(pid=42, returncode=None, stdout=None, stderr=None)

        async def wait() -> int:
            nonlocal waits
            waits += 1
            (started if waits == 1 and cancel_phase == "cleanup" else reaping).set()
            await release.wait()
            process.returncode = -9
            return -9

        process.wait = wait

        async def create(*_args: object, **_kwargs: object) -> SimpleNamespace:
            creating.set()
            if cancel_phase == "creation":
                await created.wait()
            return process

        monkeypatch.setattr(asyncio, "create_subprocess_exec", create)
        monkeypatch.setattr(os, "killpg", lambda pid, _signal: killed.append(pid), raising=False)
        monkeypatch.setattr(signal, "SIGKILL", 9, raising=False)
        task = asyncio.create_task(backup_tools._command(("fixture",), {}, 10))
        await (creating if cancel_phase == "creation" else started).wait()
        task.cancel("first_cancel")
        try:
            if cancel_phase == "creation":
                await asyncio.sleep(0)
                task.cancel("second_cancel")
                await asyncio.sleep(0)
                assert not task.done()
                created.set()
            await reaping.wait()
            task.cancel("cleanup_cancel")
            await asyncio.sleep(0)
            task.cancel("repeated_cleanup_cancel")
            await asyncio.sleep(0)
            still_waiting = not task.done()
            release.set()
            with pytest.raises(asyncio.CancelledError) as captured:
                await task
        finally:
            created.set()
            release.set()
        assert still_waiting and process.returncode == -9
        assert killed == [42]
        assert captured.value.args == ("first_cancel",)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("result", "payload", "failure"),
    [(0, None, TimeoutError), (1, b"", PostgresBackupError), (0, b"\xff", UnicodeDecodeError)],
    ids=("open-output", "nonzero-exit", "invalid-utf8"),
)
def test_backup_command_terminates_group_only_while_output_is_unfinished(
    monkeypatch: pytest.MonkeyPatch, result: int, payload: bytes | None, failure: type[BaseException],
) -> None:
    """直属进程退出后，未关闭的输出仍需终止进程组；完整输出的判定失败不再操作组号。"""
    async def scenario() -> None:
        stdout, stderr = asyncio.StreamReader(), asyncio.StreamReader()
        if payload is not None:
            stdout.feed_data(payload)
            stdout.feed_eof()
            stderr.feed_eof()
        killed: list[int] = []

        async def wait() -> int:
            return result

        async def create(*_args: object, **_kwargs: object) -> SimpleNamespace:
            return SimpleNamespace(pid=42, returncode=result, stdout=stdout, stderr=stderr, wait=wait)

        monkeypatch.setattr(asyncio, "create_subprocess_exec", create)
        def kill(pid: int, _signal: int) -> None:
            """终止写入者后，实际管道会交付 EOF；替身同步该生命周期事实。"""
            killed.append(pid)
            stdout.feed_eof()
            stderr.feed_eof()

        monkeypatch.setattr(os, "killpg", kill, raising=False)
        monkeypatch.setattr(signal, "SIGKILL", 9, raising=False)
        with pytest.raises(failure):
            await backup_tools._command(("fixture",), {}, 0 if payload is None else 1)
        assert killed == ([42] if payload is None else [])

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", [None, "database", "exclusive_cluster"])
def test_ci_provisioner_separates_resources_and_cleans_only_created_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str | None,
) -> None:
    """两个用途使用独立容器、PGDATA 和客户端；第二个准备失败也回收已取得的两个精确 ID。"""
    from tests import ci_postgres

    root = tmp_path / "owned"
    image = "postgres@sha256:" + "e" * 64
    network = "f" * 64
    identifiers = {"database": "a" * 64, "exclusive_cluster": "b" * 64}
    removed: list[tuple[str, ...]] = []
    configurations: dict[str, tuple[str, ...]] = {}
    permissions: dict[str, list[dict[str, bool]]] = {}
    monkeypatch.setattr(ci_postgres, "_root_and_identity", lambda path: (path, "42", "1"))
    monkeypatch.setattr(shutil, "which", lambda _name: "docker-fixture")
    monkeypatch.setattr(os, "getuid", lambda: 1234, raising=False)
    monkeypatch.setattr(os, "getgid", lambda: 1234, raising=False)
    monkeypatch.setattr(ci_postgres, "locked_postgres_image", lambda _root: image)
    monkeypatch.setattr(subprocess, "run", lambda *_args, **_kwargs: SimpleNamespace(returncode=0))

    def docker(_docker: str, *arguments: str, sql: str | None = None, timeout: int = 60) -> str:
        """只替代 Docker 外部执行，真实准备器仍创建私密输入并选择资源范围。"""
        if arguments[0] == "pull":
            assert arguments[1] == image
            return ""
        if arguments[:2] == ("network", "create"):
            return network
        if arguments[0] == "run":
            name = arguments[arguments.index("--name") + 1]
            scope = next(scope for scope in identifiers if name.endswith("-" + scope))
            configurations[scope] = arguments
            return identifiers[scope]
        if arguments[0] in {"rm", "network"}:
            removed.append(arguments)
            return ""
        identifier = next(value for value in identifiers.values() if value in arguments)
        scope = next(scope for scope, value in identifiers.items() if value == identifier)
        if arguments[0] == "port":
            if failure == scope:
                raise RuntimeError("synthetic_port_probe_failed")
            return "127.0.0.1:" + ("15432" if scope == "database" else "15433")
        if arguments[0] == "inspect":
            return json.dumps({"owned": {"IPAddress": "172.30.75.2", "IPPrefixLen": 24}})
        assert arguments[0] == "exec"
        if sql is not None:
            permissions.setdefault(scope, []).append({
                "wal": "pg_switch_wal" in sql, "revoked_physical": "REVOKE pg_checkpoint" in sql,
                "no_replication": "NOREPLICATION" in sql,
            })
            return ""
        if "pg_reload_conf" in arguments[-1]:
            return "t"
        assert "pg_control_system" in arguments[-1]
        return "123456789" if scope == "database" else "987654321"

    monkeypatch.setattr(ci_postgres, "_docker", docker)
    if failure is not None:
        with pytest.raises(RuntimeError, match="synthetic_port_probe_failed"):
            ci_postgres.start(root, tmp_path)
        expected = [identifiers["database"]]
        if failure == "exclusive_cluster":
            expected.insert(0, identifiers["exclusive_cluster"])
        assert removed == [("rm", "--force", "--volumes", value) for value in expected] + [("network", "rm", network)]
        assert not (root / "test-bindings.json").exists()
        return
    ci_postgres.start(root, tmp_path)
    document = json.loads((root / "test-bindings.json").read_text())
    assert document["format"] == "lyraflock-postgres-tests-v2"
    database = document["resources"]["database"]["main"]
    cluster = document["resources"]["exclusive_cluster"]["main"]
    assert database["system_identifier"] != cluster["system_identifier"]
    assert database["template_container"] == identifiers["database"] and "template_container" not in cluster
    assert "pgdata_volume" not in database and "backup_tools_file" not in database
    assert "backup" in database["profiles"]
    assert Path(cluster["pgdata_volume"]) == root / "exclusive_cluster/pgdata"
    tools = json.loads(Path(cluster["backup_tools_file"]).read_text())
    assert tools["client_host"] == "postgres-exclusive-cluster"
    assert not any(row["wal"] for row in permissions["database"])
    assert any(row["revoked_physical"] for row in permissions["database"])
    assert any(row["no_replication"] for row in permissions["database"])
    assert any(row["wal"] for row in permissions["exclusive_cluster"])
    assert "--tmpfs" in configurations["database"]
    disk_mount = f"type=bind,src={cluster['pgdata_volume']},dst=/var/lib/postgresql/data"
    assert disk_mount in configurations["exclusive_cluster"]
    ci_postgres.stop(root)
    assert removed == [
        ("rm", "--force", "--volumes", identifiers["exclusive_cluster"]),
        ("rm", "--force", "--volumes", identifiers["database"]),
        ("network", "rm", network),
    ]
