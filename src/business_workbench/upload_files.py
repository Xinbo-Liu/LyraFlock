"""校验上传目录与登记的一致性，在调用方持有清理资格时删除并同步。"""

import asyncio
import os
import shutil
import stat
from collections.abc import Callable, Iterator
from pathlib import Path

from agent_contracts.foundation.exceptions import await_owned_task, create_boundary_task
from agent_contracts.knowledge.primitives import require_uuidv7_v1
from app.infrastructure.postgres import PostgresRow
from business_workbench import upload_contracts
from host_filesystem import durability
from host_filesystem.path_safety import has_redirect_path_component
from knowledge_base.domain.import_processing.imports import ImmutableImportPackageV1


class UploadError(RuntimeError):
    """上传存储的固定失败原因；HTTP 状态由入口适配器决定。"""

    def __init__(self, reason: str, *, size_limit_exceeded: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.size_limit_exceeded = size_limit_exceeded


async def complete_blocking[**P, T](function: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    """在线程内执行真实阻塞动作；取消所有权由统一异步边界处理。"""
    return await await_owned_task(create_boundary_task(asyncio.to_thread(function, *args, **kwargs)))


def discard_upload_directory(root: Path, upload_ref: str) -> None:
    """调用方在写事务内确认当前领取或到期归属后，删除目录并持久化父目录项。"""
    require_uuidv7_v1(upload_ref, field_name="upload_ref")
    directory = root / upload_ref
    if has_redirect_path_component(directory):
        raise UploadError("upload_cleanup_path_changed")
    if directory.exists():
        # 正文重命名或清单同步之后仍会失败；按领取目录回收，不维护第二份文件名清单。
        shutil.rmtree(directory)
    # 上次删除已发生但事务未提交时也必须补齐同步；同步失败不得提前释放登记。
    durability.fsync_directory(root)

def owned_upload_path(path: Path, owner: tuple[int, int], *, directory: bool) -> os.stat_result:
    """维护拒绝链接、多硬链接和其他账户拥有的暂存文件。"""
    info = path.stat(follow_symlinks=False)
    if (
        (not stat.S_ISDIR(info.st_mode) if directory else not stat.S_ISREG(info.st_mode) or info.st_nlink != 1)
        or (info.st_uid, info.st_gid) != owner
        or stat.S_IMODE(info.st_mode) != (0o700 if directory else 0o600)
    ):
        raise ValueError("upload_maintenance_file_identity_invalid")
    return info


def registered_upload_directories(root: Path, rows: list[PostgresRow]) -> Iterator[tuple[PostgresRow, Path | None]]:
    """拒绝未登记条目，按登记逐项给出已有目录或缺失状态。"""
    actual = set(os.listdir(root))
    if actual.difference(row["upload_ref"] for row in rows):
        raise ValueError("upload_maintenance_unregistered_entry")
    for row in rows:
        reference = require_uuidv7_v1(row["upload_ref"], field_name="upload_ref")
        yield row, root / reference if reference in actual else None


def validate_upload_entries(
    directory: Path | None, row: PostgresRow, manifest: ImmutableImportPackageV1 | None, owner: tuple[int, int],
) -> set[str]:
    """核验目录及文件的类型、权限和归属，返回实际存在的已登记文件名。"""
    if directory is None:
        return set()
    owned_upload_path(directory, owner, directory=True)
    expected: set[str] = set()
    if manifest is not None:
        expected = {"manifest.json", manifest.objects[0].relative_path}
    elif row["receiver_ref"] is not None:
        expected = {require_uuidv7_v1(row["receiver_ref"], field_name="receiver_ref")}
    names = set(os.listdir(directory))
    if names - expected:
        raise ValueError("upload_maintenance_unregistered_entry")
    for name in sorted(names):
        owned_upload_path(directory / name, owner, directory=False)
    return names


def validate_upload_files(root: Path, rows: list[PostgresRow], owner: tuple[int, int]) -> None:
    """清理前后核验所有登记及私有文件，允许已移除的同范围副本。"""
    for row, directory in registered_upload_directories(root, rows):
        manifest = upload_contracts.read_upload_manifest(row) if row["manifest_bytes"] is not None else None
        validate_upload_entries(directory, row, manifest, owner)
