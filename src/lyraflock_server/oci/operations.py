"""以原操作号接续本实例资料任务。接收回执和数据库业务结果各自保有自己的身份。"""

import fcntl
import json
import os
import stat
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Literal

from agent_contracts.observability.failure_location import write_failure_location_v1
from business_workbench.operation_contracts import OperationExecution
from knowledge_base.adapters.build.build_wake import recover_build_wake_markers_v1
from knowledge_base.adapters.execution.deployment_paths import DeploymentPathsV1
from knowledge_base.domain.execution.local_launcher import LocalLauncherFailure, ManagementFollowUpV1
from knowledge_base.domain.governance.control import AdministrativeProcessingKindV1, InternalDueTaskSetV1
from knowledge_base.domain.governance.operation_continuation import (
    OperationBackgroundActionV1,
    OperationContinuationActionV1,
    OperationProcessingActionV1,
)
from knowledge_base.domain.governance.outbox import OutboxTaskTypeV1
from lyraflock_server.oci.unix_http import PortRequest, read_json, serve_port

OPERATIONS_STATE = Path("/var/lib/lyraflock/operations")


def decode_action(body: object) -> OperationContinuationActionV1:
    if not isinstance(body, dict):
        raise ValueError("operation_action_invalid")
    if set(body) == {"task_type"}:
        return OperationBackgroundActionV1(OutboxTaskTypeV1(body["task_type"]))
    if set(body) == {"kind", "operation_ref"}:
        kind = body["kind"]
        return OperationProcessingActionV1(
            kind if kind == "evaluation_preparation" else AdministrativeProcessingKindV1(kind),
            body["operation_ref"],
        )
    raise ValueError("operation_action_invalid")


def _open_receipt(ref: str, *, create: bool) -> int:
    directory = os.open(OPERATIONS_STATE, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(directory)
        if info.st_uid or stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError("operation_state_directory_invalid")
        fd = os.open(ref, os.O_RDWR | os.O_NOFOLLOW | (os.O_CREAT if create else 0), 0o600, dir_fd=directory)
        info = os.fstat(fd)
        if (info.st_uid or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600
                or not stat.S_ISREG(info.st_mode)):
            os.close(fd)
            raise ValueError("operation_receipt_invalid")
        return fd
    finally:
        os.close(directory)


def write_receipt(fd: int, state: bytes) -> None:
    if os.pwrite(fd, state, 0) != len(state):
        raise OSError("operation_receipt_incomplete")
    os.ftruncate(fd, len(state))
    os.fsync(fd)


def execution_arguments(action: OperationContinuationActionV1) -> tuple[str, ...] | None:
    """由领域动作选择已安装的控制命令，参数和队列名称均来自原合同。"""
    if isinstance(action, OperationProcessingActionV1) and isinstance(action.kind, AdministrativeProcessingKindV1):
        return ("internal", action.kind.internal_command.value, "--operation-ref", action.operation_ref)
    if isinstance(action, OperationBackgroundActionV1):
        for task_set in (InternalDueTaskSetV1.QDRANT_CONTROL, InternalDueTaskSetV1.DELETION):
            if task_set.task_type is action.task_type:
                return task_set.arguments
    return None


def _exchange(wake: bool, action: OperationContinuationActionV1) -> OperationExecution | None:
    operation = isinstance(action, OperationProcessingActionV1)
    scope: Literal["operation", "maintenance"] = "operation" if operation else "maintenance"
    if execution_arguments(action) is None:
        if wake:
            raise ValueError("operation_executor_unavailable")
        return OperationExecution(scope=scope, state="unknown", reason="background_observation_unavailable")
    try:
        ref = action.operation_ref if isinstance(action, OperationProcessingActionV1) else action.task_type.value
        fd = _open_receipt(ref, create=wake)
    except FileNotFoundError:
        if wake:
            raise
        return OperationExecution(scope=scope, state="not_started")
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return None if wake else OperationExecution(scope=scope, state="active")
        if wake:
            write_receipt(fd, b"starting")
            # 子进程继承同一打开文件的锁，HTTP 断开或重复唤醒都不会产生第二个并发执行者。
            subprocess.Popen(
                [sys.executable, "-B", "-m", "lyraflock_server.oci.task_executor",
                 json.dumps(asdict(action)), str(fd)], pass_fds=(fd,), start_new_session=True,
                stdin=subprocess.DEVNULL,
            )
            return None
        receipt = os.pread(fd, 32, 0)
        if receipt == b"stopped":
            return OperationExecution(scope=scope, state="stopped")
        return OperationExecution(scope=scope, state="failed", reason="background_execution_failed")
    finally:
        os.close(fd)


def wake_due_builds(paths: DeploymentPathsV1) -> None:
    """接回宿主记录的到期构建，由同一接收端锁定原操作并复核授权。"""
    def wake(follow_up: ManagementFollowUpV1) -> None:
        try:
            _exchange(True, OperationProcessingActionV1(follow_up.processing_kind, follow_up.operation_ref))
        except (OSError, ValueError) as error:
            raise LocalLauncherFailure("management_followup_unavailable") from error

    try:
        if recover_build_wake_markers_v1(wake, deployment_paths=paths):
            raise LocalLauncherFailure("management_followup_unavailable")
    except (LocalLauncherFailure, OSError) as error:
        # 唤醒失败保留原标记及执行回执，由后续清理周期重试。
        write_failure_location_v1(error)


class _OperationsRequest(PortRequest):
    def do_POST(self) -> None:
        if self.path not in {"/inspect", "/wake"}:
            self.send_error(404)
            return
        try:
            action = decode_action(read_json(self, maximum=512))
        except (TypeError, ValueError):
            self.send_error(400)
            return
        try:
            result = _exchange(self.path == "/wake", action)
            body = json.dumps(result.model_dump(mode="json") if result is not None else None).encode("ascii")
        except Exception as error:
            write_failure_location_v1(error)
            self.send_error(503)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main() -> int:
    from agent_contracts.deployment.runtime_layout import KNOWLEDGE_SECRET_TMPFS_ROOT_PATH
    from knowledge_base.adapters.execution.root_tmpfs import require_root_tmpfs_directory_v1
    from lyraflock_server.oci.task_installation import execution_paths

    with execution_paths() as paths:
        root = paths.host_path(Path(KNOWLEDGE_SECRET_TMPFS_ROOT_PATH))
        require_root_tmpfs_directory_v1(root)
        for name in ("contexts", "requests"):
            directory = root / name
            directory.mkdir(mode=0o700, exist_ok=True)
            require_root_tmpfs_directory_v1(directory)
        wake_due_builds(paths)
    return serve_port("operations", _OperationsRequest, owner_uid=0)


if __name__ == "__main__":
    raise SystemExit(main())
