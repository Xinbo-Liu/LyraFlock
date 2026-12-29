"""通过固定 Restic/SFTP 工具发布或独立读取一条访问变化，不连接业务数据库。"""

from __future__ import annotations

import json
import os
import re
import selectors
import shlex
import signal
import subprocess
import time
from contextlib import ExitStack, suppress

from agent_contracts.deployment.runtime_layout import CONTAINER_SECRET_ROOT_PATH, KNOWLEDGE_SSH_RESTIC_HELPER_PATH
from knowledge_base.domain.governance.access_change import AccessChangePublishRecordV1
from knowledge_base.domain.governance.sftp_binding import (
    SFTP_CONNECT_TIMEOUT_SECONDS_V1,
    SFTP_SERVER_ALIVE_COUNT_MAX_V1,
    SFTP_SERVER_ALIVE_INTERVAL_SECONDS_V1,
    KnowledgeSftpBindingV1,
)

_PASSWORD = str(CONTAINER_SECRET_ROOT_PATH / "access_change_restic_repository_password")
_KEY = str(CONTAINER_SECRET_ROOT_PATH / "access_change_sftp_private_key")
_HOSTS = str(CONTAINER_SECRET_ROOT_PATH / "sftp_known_hosts")
_MAX_OUTPUT = 1_048_576


class AccessChangeRepositoryError(RuntimeError):
    """仓库身份、加密对象或该次有界工具执行结果无法核验。"""


def publish_or_observe_access_change_v1(
    record: AccessChangePublishRecordV1,
    *,
    binding: KnowledgeSftpBindingV1,
    observation_only: bool,
    deadline: float,
) -> dict[str, object]:
    """先查唯一逻辑键，仅缺失时发布一次，再从完整快照身份解密回读原字节。

    参数:
        record（AccessChangePublishRecordV1）表示本次领取的不可变访问变化。
        binding（KnowledgeSftpBindingV1）表示宿主已核验的环境与 SFTP 身份。
        observation_only（bool）表示独立观察者禁止创建快照或远端锁。
        deadline（float）表示 producer 原截止对应的本进程单调时刻。

    返回:
        dict[str, object]: 仅含冻结六字段的实际解密回读结果。
    """
    if type(observation_only) is not bool:
        raise AccessChangeRepositoryError("access_change_observation_mode_invalid")
    snapshot = _find_snapshot(record, binding=binding, deadline=deadline)
    if snapshot is None:
        if observation_only:
            raise AccessChangeRepositoryError("access_change_record_missing")
        _run_restic(
            binding,
            (
                "backup",
                "--stdin",
                "--stdin-filename",
                record.repository_path,
                "--host",
                "lyraflock-kb-access-change",
                "--tag",
                "lyraflock-kb-access-change-v1",
                "--json",
            ),
            deadline=deadline,
            input_bytes=record.canonical_bytes,
        )
        # 不把命令退出或短 snapshot ID 当作上传证明，独立列举完整身份后重新取回。
        snapshot = _find_snapshot(record, binding=binding, deadline=deadline)
        if snapshot is None:
            raise AccessChangeRepositoryError("access_change_record_missing")
    return _read_access_change_snapshot_v1(record, snapshot, binding=binding, deadline=deadline)


def observe_access_change_record_v1(
    record: AccessChangePublishRecordV1,
    *,
    binding: KnowledgeSftpBindingV1,
    deadline: float,
) -> dict[str, object] | None:
    """从真实加密仓库证明原记录存在或不存在；读取失败与冲突都不返回不存在。

    参数:
        record（AccessChangePublishRecordV1）表示原 outbox 的规范记录与唯一逻辑键。
        binding（KnowledgeSftpBindingV1）表示固定 SFTP 仓库和主机密钥身份。
        deadline（float）表示本次只读诊断独立的有界单调截止。

    返回:
        dict[str, object] | None: 精确回读成功的六字段结果，或真实空快照清单证明的缺失。
    """
    snapshot = _find_snapshot(record, binding=binding, deadline=deadline)
    if snapshot is None:
        return None
    return _read_access_change_snapshot_v1(record, snapshot, binding=binding, deadline=deadline)


def _read_access_change_snapshot_v1(
    record: AccessChangePublishRecordV1,
    snapshot: str,
    *,
    binding: KnowledgeSftpBindingV1,
    deadline: float,
) -> dict[str, object]:
    """按已经独立列举的完整快照身份解密原对象，拒绝同键异字节。"""
    raw = _run_restic(binding, ("--no-lock", "dump", snapshot, record.repository_path), deadline=deadline)
    if raw != record.canonical_bytes:
        raise AccessChangeRepositoryError("access_change_existing_record_conflict")
    return {
        "access_revision": str(record.access_revision),
        "readback_digest": record.record_digest,
        "readback_matches": True,
        "record_digest": record.record_digest,
        "repository_snapshot_ref": snapshot,
        "space_ref": record.space_ref,
    }


def _find_snapshot(
    record: AccessChangePublishRecordV1,
    *,
    binding: KnowledgeSftpBindingV1,
    deadline: float,
) -> str | None:
    """只接受目标路径唯一完整快照；重复身份或同键多份快照均不猜测。"""
    raw = _run_restic(
        binding, ("--no-lock", "snapshots", "--json", "--path", record.repository_path), deadline=deadline
    )
    try:
        snapshots = json.loads(raw)
    except ValueError:
        raise AccessChangeRepositoryError("access_change_snapshot_inventory_invalid") from None
    if not isinstance(snapshots, list) or len(snapshots) > 1:
        raise AccessChangeRepositoryError("access_change_snapshot_identity_ambiguous")
    if not snapshots:
        return None
    item = snapshots[0]
    if (
        not isinstance(item, dict)
        or item.get("paths") != [record.repository_path]
        or not isinstance(item.get("id"), str)
    ):
        raise AccessChangeRepositoryError("access_change_snapshot_identity_invalid")
    snapshot = item["id"]
    if not isinstance(snapshot, str) or re.fullmatch(r"[0-9a-f]{64}", snapshot) is None:
        raise AccessChangeRepositoryError("access_change_snapshot_identity_invalid")
    return snapshot


def _run_restic(
    binding: KnowledgeSftpBindingV1,
    arguments: tuple[str, ...],
    *,
    deadline: float,
    input_bytes: bytes | None = None,
) -> bytes:
    """在同一边界构造固定 Restic/SSH 命令并执行有界管道、pidfd 与进程组回收。"""
    ssh = (
        str(KNOWLEDGE_SSH_RESTIC_HELPER_PATH),
        "-F",
        "/dev/null",
        "-i",
        _KEY,
        "-p",
        "22",
        "-o",
        "BatchMode=yes",
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "IdentityAgent=none",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        f"UserKnownHostsFile={_HOSTS}",
        "-o",
        "GlobalKnownHostsFile=/dev/null",
        "-o",
        "ProxyCommand=none",
        "-o",
        "ProxyJump=none",
        "-o",
        "ClearAllForwardings=yes",
        "-o",
        "PermitLocalCommand=no",
        "-o",
        "UpdateHostKeys=no",
        "-o",
        "VerifyHostKeyDNS=no",
        "-o",
        "HostKeyAlgorithms=ssh-ed25519",
        "-o",
        f"ConnectTimeout={SFTP_CONNECT_TIMEOUT_SECONDS_V1}",
        "-o",
        f"ServerAliveInterval={SFTP_SERVER_ALIVE_INTERVAL_SECONDS_V1}",
        "-o",
        f"ServerAliveCountMax={SFTP_SERVER_ALIVE_COUNT_MAX_V1}",
        "-o",
        f"HostKeyAlias={binding.remote_host}",
        "-s",
        "-l",
        "kb_access_change_repository_writer",
        binding.remote_ip,
        "sftp",
    )
    if os.name != "posix" or not hasattr(os, "pidfd_open") or deadline <= time.monotonic():
        raise AccessChangeRepositoryError("access_change_tool_deadline_or_platform_invalid")
    with ExitStack() as resources:
        process = subprocess.Popen(
            (
                "/opt/lyraflock-kb/runtime-tools/restic",
                "--repo",
                binding.access_change_repository,
                "--password-file",
                _PASSWORD,
                "--cache-dir",
                "/tmp/restic-cache",
                "-o",
                "sftp.command=" + shlex.join(ssh),
                *arguments,
            ),
            stdin=subprocess.PIPE if input_bytes is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
            close_fds=True,
            env={
                "PATH": "/usr/local/bin:/usr/bin:/bin",
                "LANG": "C.UTF-8",
                "LC_ALL": "C.UTF-8",
                "HOME": "/tmp/home",
                "XDG_CACHE_HOME": "/tmp/cache",
                "RESTIC_CACHE_DIR": "/tmp/restic-cache",
                "TMPDIR": "/tmp",
            },
        )
        # 先登记每条已取得管道，后续 pidfd/selector 取得失败也必须关闭全部句柄。
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                resources.callback(stream.close)
        try:
            if process.stdout is None or process.stderr is None:
                raise OSError("missing tool pipe")
            pidfd = os.pidfd_open(process.pid)
            resources.callback(os.close, pidfd)
            selector = resources.enter_context(selectors.DefaultSelector())
            selector.register(pidfd, selectors.EVENT_READ, "pid")
            buffers = {"stdout": bytearray(), "stderr": bytearray()}
            for name, stream in (("stdout", process.stdout), ("stderr", process.stderr)):
                os.set_blocking(stream.fileno(), False)
                selector.register(stream, selectors.EVENT_READ, name)
            pending = memoryview(input_bytes or b"")
            if process.stdin is not None:
                os.set_blocking(process.stdin.fileno(), False)
                if pending:
                    selector.register(process.stdin, selectors.EVENT_WRITE, "stdin")
                else:
                    process.stdin.close()
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AccessChangeRepositoryError("access_change_tool_deadline_exceeded")
                for key, _ in selector.select(remaining):
                    if key.data == "pid":
                        selector.unregister(key.fileobj)
                    elif key.data == "stdin":
                        try:
                            size = os.write(key.fd, pending[:65_536])
                        except BrokenPipeError:
                            size = 0
                        if size <= 0:
                            raise AccessChangeRepositoryError("access_change_tool_input_incomplete")
                        pending = pending[size:]
                        if not pending:
                            selector.unregister(key.fileobj)
                            assert process.stdin is not None
                            process.stdin.close()
                    else:
                        chunk = os.read(key.fd, 65_536)
                        if not chunk:
                            selector.unregister(key.fileobj)
                            continue
                        buffers[key.data].extend(chunk)
                        if len(buffers[key.data]) > _MAX_OUTPUT:
                            raise AccessChangeRepositoryError("access_change_tool_output_exceeded")
            if process.wait(timeout=max(0, deadline - time.monotonic())) != 0 or pending:
                raise AccessChangeRepositoryError("access_change_tool_failed")
            return bytes(buffers["stdout"])
        except BaseException:
            # Restic 会派生 SSH；只终止父 PID 不能证明 SFTP 会话已关闭。
            with suppress(OSError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=1)
            raise


__all__ = ["AccessChangeRepositoryError", "publish_or_observe_access_change_v1"]
