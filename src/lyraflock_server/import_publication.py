"""核对单个上传的原字节、数据库租约及目标归属，封存为不可变导入包。"""

from __future__ import annotations

import errno
import hashlib
import io
import os
import shutil
import signal
import stat
from collections.abc import Callable, Iterator
from contextlib import AbstractAsyncContextManager, contextmanager
from pathlib import Path
from typing import BinaryIO

from agent_contracts.knowledge.primitives import require_uuidv7_v1
from business_workbench.upload_contracts import parse_upload_manifest
from host_filesystem.durability import fsync_directory
from host_filesystem.path_safety import has_redirect_path_component
from knowledge_base.domain.import_processing.imports import PREPARED_SOURCE_FILENAMES, ImmutableImportPackageV1


class ImportPreparationError(RuntimeError):
    """交接失败只返回固定原因，原上传和已受理资料分别保留。"""


@contextmanager
def import_preparation_deadline() -> Iterator[None]:
    """由独立 root 准备进程持有 25 秒预算，客户端等待原进程完成清理与退出。

    到期在原 Python 栈抛出异常，使复制目录的 finally 能执行；客户端取消后，已经封存的资料仍可按原上传引用核对。
    """
    def expired(_signal: int, _frame: object) -> None:
        """中断当前交接并执行已有的临时目录清理。"""
        raise TimeoutError("upload_handoff_deadline_exhausted")

    if signal.getitimer(signal.ITIMER_REAL) != (0.0, 0.0):
        raise ImportPreparationError("upload_handoff_process_timer_in_use")
    previous = signal.signal(signal.SIGALRM, expired)
    try:
        signal.setitimer(signal.ITIMER_REAL, 25)
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


@contextmanager
def _open_source(path: Path, owner_uid: int, maximum: int) -> Iterator[io.BufferedReader]:
    """在同一作用域核对并读取文件；元数据、流包装或读取失败均由这里关闭原 FD。"""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != owner_uid
            or not 1 <= info.st_size <= maximum
        ):
            raise ImportPreparationError("upload_handoff_file_invalid")
        # FD 只有这一处所有者；流包装失败也不依赖调用方取得返回值后再关闭。
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            yield stream
    finally:
        os.close(descriptor)


def _seal_prepared_directory(
    directory: Path, files: tuple[BinaryIO, BinaryIO], import_group_gid: int,
) -> None:
    """封存调用方仍持有的清单和正文句柄；不重开路径，也不重新枚举包内文件。"""
    for stream in files:
        stream.flush()
        descriptor = stream.fileno()
        os.fchown(descriptor, 0, import_group_gid)
        os.fchmod(descriptor, 0o440)
        os.fsync(descriptor)
    os.chown(directory, 0, import_group_gid)
    os.chmod(directory, 0o750)
    fsync_directory(directory)


def _verify_prepared_directory(
    target: Path, package: ImmutableImportPackageV1, import_group_gid: int,
) -> None:
    """重放及发布竞争共用完整包核验；只封存已验证的原句柄，不覆盖或删除获胜副本。"""
    item = package.objects[0]
    expected_inventory = {"manifest.json", item.relative_path}
    if has_redirect_path_component(target) or not target.is_dir() or target.stat().st_uid != 0:
        raise ImportPreparationError("upload_handoff_target_invalid")
    if set(os.listdir(target)) != expected_inventory:
        raise ImportPreparationError("upload_handoff_inventory_invalid")
    with (
        _open_source(target / "manifest.json", 0, 16 * 1024 * 1024) as manifest,
        _open_source(target / item.relative_path, 0, item.size_bytes) as content,
    ):
        if manifest.read(16 * 1024 * 1024 + 1) != package.manifest_canonical_bytes:
            raise ImportPreparationError("upload_handoff_identity_conflict")
        if os.fstat(content.fileno()).st_size != item.size_bytes:
            raise ImportPreparationError("upload_handoff_target_size_invalid")
        digest = hashlib.sha256()
        while chunk := content.read(1024 * 1024):
            digest.update(chunk)
        if "sha256:" + digest.hexdigest() != item.sha256:
            raise ImportPreparationError("upload_handoff_target_digest_invalid")
        # 完整核验后在原句柄上封存，失败不替换已有副本，重放也不跳过同步。
        _seal_prepared_directory(target, (manifest, content), import_group_gid)


async def prepare_import_directory(
    *, staging_root: Path, inbox_root: Path, upload_ref: str, upload_owner_uid: int, import_group_gid: int,
    manifest_bytes: bytes, finalize: Callable[[], AbstractAsyncContextManager[None]],
) -> str:
    """固定目录内复制并核对摘要后原子发布；并发交接核验同一获胜副本。

    网页进程保留的文件描述符无法改写发布副本；目录冲突不替代完整身份与同步核验。
    """
    if os.geteuid() != 0:
        raise ImportPreparationError("import_preparation_requires_root")
    require_uuidv7_v1(upload_ref, field_name="upload_ref")
    source = staging_root / upload_ref
    for path in (source, inbox_root):
        if not path.is_absolute() or has_redirect_path_component(path) or not path.is_dir():
            raise ImportPreparationError("upload_handoff_directory_invalid")
    source_info, inbox_info = source.stat(), inbox_root.stat()
    if source_info.st_uid != upload_owner_uid or inbox_info.st_uid != 0 or stat.S_IMODE(inbox_info.st_mode) & 0o022:
        raise ImportPreparationError("upload_handoff_owner_invalid")
    with _open_source(source / "manifest.json", upload_owner_uid, 16 * 1024 * 1024) as stream:
        file_manifest = stream.read(16 * 1024 * 1024 + 1)
    if file_manifest != manifest_bytes:
        raise ImportPreparationError("upload_handoff_manifest_binding_changed")
    package = parse_upload_manifest(manifest_bytes, upload_ref=upload_ref)
    item = package.objects[0]
    if item.relative_path not in PREPARED_SOURCE_FILENAMES:
        raise ImportPreparationError("upload_handoff_object_path_invalid")
    expected_inventory = {"manifest.json", item.relative_path}
    if set(os.listdir(source)) != expected_inventory:
        raise ImportPreparationError("upload_handoff_inventory_invalid")
    target = inbox_root / upload_ref
    if target.exists():
        _verify_prepared_directory(target, package, import_group_gid)
        async with finalize():
            fsync_directory(inbox_root)
        return package.manifest_digest
    # 暂存包与最终包位于同一挂载内，发布时可以原子重命名。
    preparation = inbox_root / ".staging"
    if has_redirect_path_component(preparation):
        raise ImportPreparationError("upload_handoff_directory_invalid")
    preparation.mkdir(mode=0o700, exist_ok=True)
    if preparation.stat().st_uid != 0 or stat.S_IMODE(preparation.stat().st_mode) != 0o700:
        raise ImportPreparationError("upload_handoff_owner_invalid")
    if shutil.disk_usage(preparation).free < item.size_bytes + 64 * 1024**2:
        raise ImportPreparationError("upload_storage_insufficient")
    # 导入箱保留这个 root 私有暂存目录；读取器只发现原子发布到同级 UUID 目录的完整包。
    import tempfile

    temporary = Path(tempfile.mkdtemp(prefix=upload_ref + "-", dir=preparation))
    try:
        digest = hashlib.sha256()
        copied = 0
        with (
            _open_source(source / item.relative_path, upload_owner_uid, item.size_bytes) as incoming,
            (temporary / item.relative_path).open("xb") as outgoing,
            (temporary / "manifest.json").open("xb") as manifest,
        ):
            while chunk := incoming.read(1024 * 1024):
                copied += len(chunk)
                if copied > item.size_bytes:
                    raise ImportPreparationError("upload_handoff_size_changed")
                digest.update(chunk)
                outgoing.write(chunk)
            if copied != item.size_bytes or "sha256:" + digest.hexdigest() != item.sha256:
                raise ImportPreparationError("upload_handoff_digest_changed")
            manifest.write(package.manifest_canonical_bytes)
            _seal_prepared_directory(temporary, (manifest, outgoing), import_group_gid)
        collision = False
        async with finalize():
            try:
                os.rename(temporary, target)
            except OSError as error:
                if error.errno not in {errno.EEXIST, errno.ENOTEMPTY}:
                    raise
                collision = True
            if not collision:
                fsync_directory(inbox_root)
        if collision:
            # 竞争副本仍须完整读取核验；大文件回读发生在数据库事务之外。
            _verify_prepared_directory(target, package, import_group_gid)
            async with finalize():
                fsync_directory(inbox_root)
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)
    return package.manifest_digest
