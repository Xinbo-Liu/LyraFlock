"""使用固定摘要的短寿命客户端容器执行备份，不向命令参数暴露密码。"""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import signal
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from typing import Literal

from agent_contracts.deployment.storage.backup import POSTGRES_BACKUP_CONTAINER_SSLMODE
from agent_contracts.foundation.exceptions import await_owned_task, create_boundary_task, preserve_boundary_control_flow
from app.infrastructure.postgres import PostgresProfile
from app.infrastructure.storage.postgres_backup.archive import private_directory, write_private
from app.infrastructure.storage.postgres_backup.contracts import PostgresBackupCleanupUnconfirmed, PostgresBackupError
from runtime_control.container_identity import is_full_docker_container_id_v1

_TOOL_NAMES = {"pg_basebackup", "pg_verifybackup"}


def _password_line(value: str) -> str:
    """libpq密码文件转义冒号和反斜杠，拒绝换行注入另一连接记录。"""
    if any(char in value for char in "\r\n\x00"):
        raise PostgresBackupError("postgres_backup_password_file_value_invalid")
    return value.replace("\\", "\\\\").replace(":", "\\:")


async def _bounded_output(stream: asyncio.StreamReader | None) -> bytes:
    """工具输出只允许有界诊断，超过预算立即走子进程回收。"""
    if stream is None:
        return b""
    chunks = bytearray()
    while chunk := await stream.read(8192):
        chunks.extend(chunk)
        if len(chunks) > 65_536:
            raise PostgresBackupError("postgres_backup_tool_output_limit")
    return bytes(chunks)


async def _command(arguments: tuple[str, ...], environment: dict[str, str], timeout: float) -> str:
    """持有创建任务；失败时终止进程组、结束输出读取并分块丢弃余量，再确认直属进程退出。"""
    creation = create_boundary_task(asyncio.create_subprocess_exec(
        *arguments,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=environment,
        start_new_session=True,
    ))
    readers: tuple[asyncio.Task[bytes], ...] = ()
    try:
        process = await await_owned_task(creation)
        output, errors = readers = (
            asyncio.create_task(_bounded_output(process.stdout)),
            asyncio.create_task(_bounded_output(process.stderr)),
        )
        async with asyncio.timeout(timeout):
            stdout, _stderr, result = await asyncio.gather(output, errors, process.wait())
    except BaseException as failure:
        if creation.cancelled() or creation.exception() is not None:
            raise
        process = creation.result()

        async def reap() -> None:
            """先停止写入并收束原读取者，再排空管道，避免暂停的 StreamReader 阻塞退出通知。"""
            try:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
            finally:
                for task in readers:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*readers, return_exceptions=True)
            try:
                for stream in (process.stdout, process.stderr):
                    if stream is not None:
                        while await stream.read(8192):
                            pass
            finally:
                await process.wait()

        cleanup = create_boundary_task(reap())
        try:
            await await_owned_task(cleanup)
        except BaseException as cleanup_error:
            cleanup_failure = cleanup_error if cleanup.cancelled() else cleanup.exception()
            if preserve_boundary_control_flow(failure) is not None:
                raise failure from cleanup_failure
            if cleanup_failure is not cleanup_error:
                raise cleanup_error from cleanup_failure
            raise
        raise
    if result:
        raise PostgresBackupError("postgres_backup_tool_failed")
    return stdout.decode("utf-8", errors="strict")


async def _reconcile_client(
    docker: Path, image: str, labels: dict[str, str], environment: dict[str, str],
) -> str:
    """只读找回本次唯一创建身份；零匹配不能证明 Docker 守护进程不会完成迟到创建。"""
    query = [str(docker), "ps", "--all", "--no-trunc", "--filter", "ancestor=" + image]
    for key, value in labels.items():
        query.extend(("--filter", f"label={key}={value}"))
    query.extend(("--format", "{{.ID}}"))
    identifiers = (await _command(tuple(query), environment, 30)).splitlines()
    if len(identifiers) != 1 or not is_full_docker_container_id_v1(identifiers[0]):
        raise ValueError("postgres_backup_client_owner_unconfirmed")
    identifier = identifiers[0]
    documents = json.loads(await _command((str(docker), "inspect", identifier), environment, 30))
    if not isinstance(documents, list) or len(documents) != 1 or not isinstance(documents[0], dict):
        raise ValueError("postgres_backup_client_owner_unconfirmed")
    document = documents[0]
    config = document.get("Config")
    if (
        document.get("Id") != identifier or not isinstance(config, dict) or config.get("Image") != image
        or not isinstance(config.get("Labels"), dict)
        or any(config["Labels"].get(key) != value for key, value in labels.items())
    ):
        raise ValueError("postgres_backup_client_owner_unconfirmed")
    return identifier


@dataclass(frozen=True, slots=True)
class ContainerPostgresBackupTools:
    """仅运行显式摘要、网络和内部端点的临时客户端，不安装宿主工具或复用活动容器。"""

    docker_executable: Path
    image: str
    network: str
    client_host: str
    client_hostaddr: str
    client_port: int
    container_prefix: str
    container_user: str = "0:0"
    pg_basebackup: str = "/usr/bin/pg_basebackup"
    pg_verifybackup: str = "/usr/lib/postgresql/18/bin/pg_verifybackup"

    async def run(
        self,
        tool: Literal["pg_basebackup", "pg_verifybackup"],
        arguments: tuple[str, ...],
        *,
        workspace: Path,
        source: PostgresProfile | None,
        timeout_seconds: int,
    ) -> str:
        """工作根只挂到 /work，取得完整 ID 后才启动；工具成功退出或失败清理确认后才删除密码文件。"""
        private_directory(workspace)
        if (
            not self.docker_executable.is_absolute()
            or re.fullmatch(r"[^\s]+@sha256:[0-9a-f]{64}", self.image) is None
            or re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", self.network) is None
            or tool not in _TOOL_NAMES
            or re.fullmatch(r"[a-z][a-z0-9-]{7,39}", self.container_prefix) is None
            or re.fullmatch(r"(?:0|[1-9][0-9]{0,9}):(?:0|[1-9][0-9]{0,9})", self.container_user) is None
            or not 1 <= self.client_port <= 65535
        ):
            raise PostgresBackupError("postgres_backup_client_container_binding_invalid")
        name = self.container_prefix + secrets.token_hex(12)
        labels = {"com.lyraflock.app-operation": "postgres-full-backup", "com.lyraflock.backup-attempt": name}
        password_file = workspace / (".pgpass-" + secrets.token_hex(8))
        environment = {"PATH": "/usr/bin:/bin", "LANG": "C", "LC_ALL": "C"}
        command = [
            str(self.docker_executable),
            "create",
            "--rm",
            "--name",
            name,
            *(argument for key, value in labels.items() for argument in ("--label", f"{key}={value}")),
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--pids-limit",
            "64",
            "--memory",
            "512m",
            "--cpus",
            "2",
            "--user",
            self.container_user,
            "--network",
            self.network,
            "--mount",
            f"type=bind,src={workspace},dst=/work",
        ]
        release_inputs = True
        try:
            if source is not None:
                if source.purpose != "backup" or source.sslmode != POSTGRES_BACKUP_CONTAINER_SSLMODE:
                    # 客户端只连接登记的容器网络，不隐式挂载未登记的证书路径。
                    raise PostgresBackupError("postgres_backup_container_transport_binding_invalid")
                write_private(
                    password_file,
                    (
                        ":".join(
                            _password_line(value)
                            for value in (
                                self.client_host,
                                str(self.client_port),
                                "replication",
                                source.user,
                                source.password,
                            )
                        )
                        + "\n"
                    ).encode(),
                )
                values = {
                    "PGHOST": self.client_host,
                    "PGHOSTADDR": self.client_hostaddr,
                    "PGPORT": str(self.client_port),
                    "PGUSER": source.user,
                    "PGSSLMODE": POSTGRES_BACKUP_CONTAINER_SSLMODE,
                    "PGPASSFILE": "/work/" + password_file.name,
                }
                for key, value in values.items():
                    command.extend(("--env", key + "=" + value))
            translated = tuple(value.replace(str(workspace), "/work") for value in arguments)
            command.extend((self.image, getattr(self, tool), *translated))
            deadline = monotonic() + timeout_seconds
            container_id: str | None = None
            try:
                created = (await _command(tuple(command), environment, timeout_seconds)).removesuffix("\n")
                if not is_full_docker_container_id_v1(created):
                    raise PostgresBackupError("postgres_backup_client_container_identity_invalid")
                container_id = created
                remaining_seconds = deadline - monotonic()
                if remaining_seconds <= 0:
                    raise TimeoutError
                return await _command(
                    (str(self.docker_executable), "start", "--attach", container_id),
                    environment,
                    remaining_seconds,
                )
            except BaseException as failure:
                release_inputs = False

                async def remove_client() -> None:
                    nonlocal release_inputs
                    try:
                        async with asyncio.timeout(30):
                            identifier = container_id or await _reconcile_client(
                                self.docker_executable, self.image, labels, environment,
                            )
                            try:
                                await _command(
                                    (str(self.docker_executable), "rm", "--force", "--volumes", identifier),
                                    environment, 30,
                                )
                            except (PostgresBackupError, OSError) as removal_error:
                                # --rm 可能已回收原容器；缺席确认只能使用不可复用的完整 ID。
                                remaining = await _command(
                                    (str(self.docker_executable), "ps", "--all", "--no-trunc",
                                     "--filter", "id=" + identifier, "--format", "{{.ID}}"),
                                    environment, 30,
                                )
                                if remaining:
                                    raise ValueError("postgres_backup_client_still_present") from removal_error
                            release_inputs = True
                    except BaseException as cleanup_error:
                        unconfirmed = PostgresBackupCleanupUnconfirmed("postgres_backup_client_cleanup_unconfirmed")
                        if isinstance(cleanup_error, Exception):
                            raise unconfirmed from cleanup_error
                        raise BaseExceptionGroup(
                            "postgres_backup_client_cleanup_unconfirmed", [unconfirmed, cleanup_error]
                        ) from None

                cleanup = asyncio.create_task(remove_client())
                try:
                    await await_owned_task(cleanup)
                except BaseException as cleanup_wait_error:
                    cleanup.result()
                    protected_control = isinstance(
                        failure, asyncio.CancelledError | KeyboardInterrupt | SystemExit,
                    ) or (
                        isinstance(failure, BaseExceptionGroup)
                        and failure.subgroup((asyncio.CancelledError, KeyboardInterrupt, SystemExit)) is not None
                    )
                    if not isinstance(cleanup_wait_error, asyncio.CancelledError) or not protected_control:
                        raise
                raise
        finally:
            if release_inputs:
                password_file.unlink(missing_ok=True)
