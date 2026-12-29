"""工作台 Web、账户命令与宿主准备操作共用安装目录中的唯一停写锁。"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from agent_contracts.deployment.runtime_layout import OPERATION_LOCK_FILE_NAME
from app.filesystem.runtime_volume_locks import OperationLockMode, hold_bound_operation_lock


def operation_lock_path(config_path: Path) -> Path:
    """锁位于受管配置旁，业务数据目录的写权限不能替换锁 inode。"""
    return config_path.with_name(OPERATION_LOCK_FILE_NAME)


@contextmanager
def workbench_writer_lease(config_path: Path, *, account_gid: int | None = None) -> Iterator[None]:
    """在任何账户或业务写入前持共享租约，进程结束或操作关闭后释放。"""
    with hold_bound_operation_lock(
        operation_lock_path(config_path),
        mode=OperationLockMode.SHARED_RUNTIME,
        owner_uid=config_path.stat(follow_symlinks=False).st_uid,
        owner_gid=os.getegid() if account_gid is None else account_gid,
        expected_effective_uid=os.geteuid(),
    ):
        yield
