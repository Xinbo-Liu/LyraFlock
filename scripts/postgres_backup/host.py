"""受管宿主冻结与隔离容器控制；所有命令来自固定动作和已登记实例资源。"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from dataclasses import replace
from ipaddress import IPv4Address
from pathlib import Path

from agent_contracts.deployment.container import APPLICATION_POSTGRES_DATA_DIRECTORY
from agent_contracts.foundation.exceptions import await_owned_task
from app.infrastructure.async_io import BoundedBlockingIoRunner
from app.infrastructure.postgres import (
    PostgresDatabase,
    PostgresProfile,
    load_postgres_profile,
    open_maintenance_connection,
)
from app.infrastructure.storage.postgres_backup import (
    BackupFreezeReceipt,
    PostgresRestoreSpec,
    backup_governance_checkpoint,
    bind_restored_database,
)
from app.infrastructure.storage.postgres_backup.archive import canonical, write_private
from app.infrastructure.storage.postgres_backup.contracts import PostgresBackupError
from app.infrastructure.storage.postgres_backup.tools import _command
from host_filesystem.durability import fsync_directory
from runtime_control.container_identity import is_full_docker_container_id_v1
from scripts.common.systemd_properties import systemd_property_value
from scripts.operations.edge_security.local_bind import assert_tcp_endpoint_bindable
from scripts.postgres_backup.config import ManagedBackupBinding

_COMMAND_TIMEOUT_SECONDS = 60


async def command(arguments: tuple[str, ...], timeout: float = _COMMAND_TIMEOUT_SECONDS) -> str:
    """不继承凭据或Docker端点环境，取消时回收所属子进程组，失败不输出原始内容。"""
    return await _command(arguments, {"PATH": "/usr/bin:/bin", "LANG": "C", "LC_ALL": "C"}, timeout)


@contextmanager
def operation_lock(path: Path) -> Iterator[None]:
    """同实例备份与恢复串行，已有运维方持锁时失败而非绕过或等待无限期。"""
    import fcntl
    import stat

    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600
        ):
            raise PostgresBackupError("postgres_backup_operation_lock_invalid")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise PostgresBackupError("postgres_backup_operation_busy") from None
        yield
    finally:
        os.close(descriptor)


async def _running(binding: ManagedBackupBinding, kind: str, name: str) -> bool:
    """未知、删除或过渡状态不能解释为已安全停止。"""
    if kind == "systemd":
        loaded = await command(("/usr/bin/systemctl", "show", "--property=LoadState", name))
        if systemd_property_value(loaded, "LoadState") != "loaded":
            raise PostgresBackupError("postgres_backup_writer_not_loaded")
        output = await command(("/usr/bin/systemctl", "show", "--property=ActiveState", name))
        value = systemd_property_value(output, "ActiveState")
        if value not in {"active", "inactive", "failed"}:
            raise PostgresBackupError("postgres_backup_writer_state_unsettled")
        return value == "active"
    value = (
        await command((str(binding.tools.docker_executable), "inspect", "--format", "{{.State.Running}}", name))
    ).strip()
    if value not in {"true", "false"}:
        raise PostgresBackupError("postgres_backup_writer_state_unsettled")
    return value == "true"


async def _writer_action(binding: ManagedBackupBinding, kind: str, name: str, action: str) -> None:
    """只接受已经过清单核验的单个写方，不接受shell、通配符或自由动作。"""
    if action not in {"start", "stop"}:
        raise PostgresBackupError("postgres_backup_writer_action_invalid")
    args = (
        ("/usr/bin/systemctl", action, name)
        if kind == "systemd"
        else (str(binding.tools.docker_executable), action, name)
    )
    await command(args)
    if await _running(binding, kind, name) != (action == "start"):
        raise PostgresBackupError("postgres_backup_writer_action_unconfirmed")


@asynccontextmanager
async def freeze_writers(binding: ManagedBackupBinding, operation_ref: str) -> AsyncIterator[BackupFreezeReceipt]:
    """原先运行的写方才会重启；锁覆盖物理维护与最新双账本，不声称在线PG快照包含同刻文件。"""
    source = binding.source()
    stopped: list[tuple[str, str]] = []
    writers = [("systemd", name) for name in binding.writers.systemd_units] + [
        ("docker", name) for name in binding.writers.containers
    ]
    runner = BoundedBlockingIoRunner(max_workers=1)
    protected_control_flow = False
    try:
        for kind, name in writers:
            if await _running(binding, kind, name):
                # stop回执丢失也按原先运行状态尝试恢复，不把未知结果当作未执行。
                stopped.append((kind, name))
                await _writer_action(binding, kind, name, "stop")
        if any([await _running(binding, kind, name) for kind, name in writers]):
            raise PostgresBackupError("postgres_backup_writers_not_frozen")
        async with AsyncExitStack() as stack:
            for domain in sorted(binding.maintenance_profile_files):
                profile = load_postgres_profile(binding.maintenance_profile_files[domain])
                if (
                    profile.purpose != "maintenance"
                    or profile.domain != domain
                    or (profile.instance_id, profile.database_id, profile.storage_generation)
                    != (source.instance_id, source.database_id, source.storage_generation)
                ):
                    raise PostgresBackupError("postgres_backup_maintenance_profile_mismatch")
                connection = await stack.enter_async_context(
                    open_maintenance_connection(
                        profile,
                        deadline=time.monotonic() + binding.command_timeout_seconds * 4,
                    )
                )
                await connection.fetch_all(
                    "SELECT pg_catalog.pg_advisory_lock(hashtextextended(%s,0))",
                    ("physical-erasure:" + domain,),
                )
            current = await stack.enter_async_context(
                backup_governance_checkpoint(
                    ledger_path=binding.ledger_path,
                    key_file=binding.key_file,
                    revocation_path=binding.revocation_path,
                    database_id=source.database_id,
                    storage_generation=source.storage_generation,
                    runner=runner,
                )
            )
            yield BackupFreezeReceipt(
                source.instance_id,
                source.database_id,
                source.storage_generation,
                operation_ref,
                int(str(current["deletion_revision"])),
                str(current["deletion_digest"]),
                int(str(current["revocation_revision"])),
                str(current["revocation_digest"]),
            )
    except BaseException as error:
        protected_control_flow = isinstance(error, asyncio.CancelledError | KeyboardInterrupt | SystemExit) or (
            isinstance(error, BaseExceptionGroup)
            and error.subgroup((asyncio.CancelledError, KeyboardInterrupt, SystemExit)) is not None
        )
        raise
    finally:

        async def resume() -> None:
            failures = []
            for kind, name in reversed(stopped):
                try:
                    await _writer_action(binding, kind, name, "start")
                except Exception:
                    failures.append(name)
            await runner.aclose()
            if failures:
                raise PostgresBackupError("postgres_backup_writer_restart_unconfirmed")

        task = asyncio.create_task(resume())
        try:
            await await_owned_task(task)
        except asyncio.CancelledError:
            # 任务已到终态；恢复失败仍先于等待者取消交付。
            task.result()
            if not protected_control_flow:
                raise


def register_restore(
    binding: ManagedBackupBinding,
    source: PostgresProfile,
    *,
    target_instance_id: str,
    target_root: Path,
    container: str,
) -> None:
    """按已登记源谱系先登记候选资源；配置中的前缀、端口、镜像和隔离根不能扩大。"""
    if not target_root.is_relative_to(binding.restore.root) or target_root.parent != binding.restore.root:
        raise PostgresBackupError("postgres_restore_registration_root_invalid")
    assert_tcp_endpoint_bindable(IPv4Address("127.0.0.1"), binding.restore.port)
    manifest = json.loads(binding.resources_manifest.read_text(encoding="utf-8"))
    records = manifest.setdefault("postgres_restore_rehearsals", [])
    if any(item["instance_id"] == target_instance_id or item["root"] == str(target_root) for item in records):
        raise PostgresBackupError("postgres_restore_registration_exists")
    records.append(
        {
            "instance_id": target_instance_id,
            "database_id": source.database_id,
            "storage_generation": source.storage_generation,
            "root": str(target_root),
            "container": container,
            "bind": "127.0.0.1:" + str(binding.restore.port),
            "image": binding.restore.image,
            "limits": {"cpus": 2, "memory_bytes": 4294967296, "pids": 64, "max_connections": 64},
            "state": "registered_unpublished",
        }
    )
    temporary = binding.resources_manifest.with_name(".restore-registration-" + secrets.token_hex(8))
    write_private(temporary, canonical(manifest))
    os.replace(temporary, binding.resources_manifest)
    fsync_directory(binding.resources_manifest.parent)


@asynccontextmanager
async def start_restore_candidate(
    binding: ManagedBackupBinding, spec: PostgresRestoreSpec, container: str
) -> AsyncIterator[PostgresDatabase]:
    """先取得新容器的完整 ID 再启动；探测与退出清理均绑定该 ID，不接管同名对象。"""
    original = load_postgres_profile(binding.source_admin_profile_file)
    if (
        original.purpose != "migration"
        or original.domain != "app_ops"
        or (original.instance_id, original.database_id, original.storage_generation)
        != (spec.artifact.instance_id, spec.artifact.database_id, spec.artifact.storage_generation)
    ):
        raise PostgresBackupError("postgres_restore_admin_profile_mismatch")
    target = replace(
        original,
        instance_id=spec.target_instance_id,
        host="localhost",
        hostaddr="127.0.0.1",
        port=binding.restore.port,
        sslmode="disable",
        sslrootcert="",
    )
    # 创建结果未知时容器尚未启动；只有收到完整身份后，才承担启动及停止该对象的职责。
    launch_deadline = time.monotonic() + _COMMAND_TIMEOUT_SECONDS
    container_id = (await command(
        (
            str(binding.tools.docker_executable),
            "create",
            "--name",
            container,
            "--label",
            "com.lyraflock.app-operation=postgres-restore-rehearsal",
            "--cpus",
            "2",
            "--memory",
            "4g",
            "--pids-limit",
            "64",
            "--network",
            "bridge",
            "--publish",
            f"127.0.0.1:{binding.restore.port}:5432",
            "--env",
            f"PGDATA={APPLICATION_POSTGRES_DATA_DIRECTORY}",
            "--mount",
            f"type=bind,src={spec.target_root / 'postgres'},dst={APPLICATION_POSTGRES_DATA_DIRECTORY}",
            binding.restore.image,
            "postgres",
            "-c",
            "max_connections=64",
            "-c",
            "listen_addresses=*",
            "-c",
            "port=5432",
        )
    )).removesuffix("\n")
    if not is_full_docker_container_id_v1(container_id):
        raise PostgresBackupError("postgres_restore_container_identity_invalid")
    database = PostgresDatabase(target)
    protected_control_flow = False
    try:
        remaining_seconds = launch_deadline - time.monotonic()
        if remaining_seconds <= 0:
            raise PostgresBackupError("postgres_restore_start_deadline_exceeded")
        await command((str(binding.tools.docker_executable), "start", container_id), remaining_seconds)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                await command(
                    (
                        str(binding.tools.docker_executable),
                        "exec",
                        container_id,
                        "pg_isready",
                        "-h",
                        "127.0.0.1",
                        "-p",
                        "5432",
                    ),
                    3,
                )
                break
            except PostgresBackupError:
                await asyncio.sleep(0.2)
        else:
            raise PostgresBackupError("postgres_restore_start_deadline_exceeded")
        await bind_restored_database(spec, target)
        await database.astart()
        yield database
    except BaseException as error:
        protected_control_flow = isinstance(error, asyncio.CancelledError | KeyboardInterrupt | SystemExit) or (
            isinstance(error, BaseExceptionGroup)
            and error.subgroup((asyncio.CancelledError, KeyboardInterrupt, SystemExit)) is not None
        )
        raise
    finally:

        async def close_candidate() -> BaseException | None:
            try:
                try:
                    await database.aclose()
                finally:
                    remaining = await command(
                        (
                            str(binding.tools.docker_executable),
                            "ps",
                            "--all",
                            "--no-trunc",
                            "--filter",
                            "id=" + container_id,
                            "--format",
                            "{{.ID}}",
                        )
                    )
                    if remaining.removesuffix("\n") == container_id:
                        await command((str(binding.tools.docker_executable), "stop", "--timeout", "15", container_id))
                    elif remaining:
                        raise PostgresBackupError("postgres_restore_container_stop_unconfirmed")
            except BaseException as error:
                return error
            return None

        task = asyncio.create_task(close_candidate())
        cancellation = None
        try:
            failure = await await_owned_task(task)
        except asyncio.CancelledError as error:
            failure = task.result()
            cancellation = error
        if failure is not None:
            raise failure
        if cancellation is not None and not protected_control_flow:
            raise cancellation
