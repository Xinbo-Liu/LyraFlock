"""单机同构建冷备份。停写后完整归档，先在私有目录验证再发布到空目标。"""

from __future__ import annotations

import os
import secrets
import stat
import subprocess
import tempfile
import time
from pathlib import Path

from agent_contracts.deployment.runtime_layout import OPERATION_LOCK_FILE_NAME, RUNTIME_LOCK_FILE_MODE
from app.infrastructure.storage.postgres_backup.archive import (
    MAXIMUM_GCM_PLAINTEXT_BYTES,
    create_archive,
    decrypt_archive,
    digest_file,
    encrypt_archive,
    extract_archive,
    open_regular_file,
    private_directory,
)
from app.infrastructure.storage.postgres_backup.contracts import PostgresBackupError
from host_filesystem.durability import fsync_directory
from host_filesystem.file_identity import rename_noreplace_at_v1
from scripts.operations.workbench.instance import (
    PACKAGE,
    Instance,
    absolute,
    private_file,
    require_free_uid,
    site_binding,
)
from scripts.operations.workbench.models import ChatService
from scripts.operations.workbench.services import running
from scripts.operations.workbench.setup import require_empty, verify_package


def _paths(root: Path, archive: Path, key_file: Path) -> None:
    for item in (archive, key_file):
        if absolute(item).is_relative_to(root) or item.is_relative_to(PACKAGE):
            raise ValueError("备份和密钥须位于数据及安装目录外")
        private_directory(item.parent)
        for directory in item.parents:
            if directory.stat().st_uid or directory.stat().st_mode & 0o022:
                raise ValueError("备份和密钥必须位于受保护的路径")
    if archive == key_file:
        raise ValueError("密钥和备份不能重名")


def _offline(root: Path, instance: Instance) -> None:
    if any(running(instance, role) for role in ("postgres", "web", "initdb")):
        raise ValueError("请先使用 instance stop 停止原实例")
    pg = root / "postgres/data"
    if (pg / "postmaster.pid").exists():
        raise ValueError("数据库未正常停机")
    for path in ("access/site.crt", "access/site.key", "access/app_core.json", "access/wb_identity.json",
                 "access/wb_upload.json", "access/wb_ocr.json", "owner", "system-id", "passwd", "group",
                 OPERATION_LOCK_FILE_NAME):
        if not (root / path).is_file():
            raise ValueError("实例缺少必要文件")
    profile = ChatService.read(root / "access")
    if profile is not None and profile.credential and not (root / "access/credential").is_file():
        raise ValueError("缺少模型凭据文件")
    result = subprocess.run(
        [PACKAGE / "postgres/bin/pg_controldata", pg], capture_output=True, text=True, timeout=20,
        env={"LC_ALL": "C", "LD_LIBRARY_PATH": str(PACKAGE / "postgres/lib")},
    )
    fields = {key: value.strip() for line in result.stdout.splitlines()
              for key, _, value in (line.partition(":"),)}
    if (result.returncode or fields.get("Database cluster state") != "shut down"
            or fields.get("Database system identifier") != (root / "system-id").read_text()):
        raise ValueError("数据库身份不匹配或没有完整的停机检查点")


def backup(root: Path, instance: Instance, archive: Path, key_file: Path) -> dict[str, object]:
    """归档包含账号、模型凭据、删除账本、上传目录和数据库。新密钥应移到独立保管位置。"""
    _paths(root, archive, key_file)
    if archive.exists() or key_file.exists() or verify_package() != instance.commit:
        raise ValueError("目标已存在或备份程序与实例构建不一致")
    _offline(root, instance)
    key = secrets.token_bytes(32)
    with tempfile.TemporaryDirectory(dir=archive.parent, prefix=".backup-") as temp:
        plain = Path(temp) / "snapshot"
        create_archive(root, plain, MAXIMUM_GCM_PLAINTEXT_BYTES)
        private_file(key_file, key)
        fsync_directory(key_file.parent)
        try:
            encrypt_archive(plain, archive, key, created_at_us=time.time_ns() // 1000)
        except BaseException:
            if not archive.exists() and key_file.read_bytes() == key:
                key_file.unlink()
            raise
    digest, size = digest_file(archive)
    return {"commit": instance.commit, "sha256": digest, "size_bytes": size,
            "state": "encrypted", "note": "请将密钥单独安全保管，恢复需要原构建和完整备份"}


def _restore_owners(root: Path, instance: Instance) -> None:
    """从已验证的身份恢复必要权限，绝不采用归档中指定的属主或特殊位。"""
    for name, uid in (("access", instance.web_uid), ("web", instance.web_uid), ("postgres", instance.pg_uid)):
        directory = root / name
        for path in (directory, *directory.rglob("*")):
            os.chown(path, uid, uid, follow_symlinks=False)
    for name in ("passwd", "group", "instance.json"):
        (root / name).chmod(0o644)
    lock = root / OPERATION_LOCK_FILE_NAME
    os.chown(lock, 0, instance.web_uid)
    lock.chmod(RUNTIME_LOCK_FILE_MODE)
    marker = root / "postgres/volume"
    os.chown(marker, 0, 0)
    marker.chmod(0o755)


def restore(root: Path, archive: Path, key_file: Path, expected: str | None) -> dict[str, object]:
    """先认证密文、版本、服务状态和物理库身份。只发布停止状态，不自动启动或覆盖运行实例。"""
    require_empty(root)
    _paths(root, archive, key_file)
    if root.is_mount():
        raise ValueError("恢复目标不能是挂载点")
    for file in (archive, key_file):
        info = file.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("备份和密钥必须是单链接普通文件")
        if info.st_uid or info.st_mode & 0o077:
            raise ValueError("备份和密钥应为 root 专有")
    commit = verify_package()
    with open_regular_file(key_file) as stream:
        key = stream.read(33)
    with tempfile.TemporaryDirectory(dir=root.parent, prefix=".restore-") as name:
        stage = Path(name)
        plain = stage / "snapshot"
        try:
            _, _, created = decrypt_archive(
                archive, plain, key, MAXIMUM_GCM_PLAINTEXT_BYTES, expected_sha256=expected,
            )
        except PostgresBackupError as error:
            raise ValueError("请核对备份文件、密文摘要和密钥") from error
        data = stage / "data"
        extract_archive(plain, data, MAXIMUM_GCM_PLAINTEXT_BYTES)
        original = Instance.model_validate_json((data / "instance.json").read_bytes())
        if original.commit != commit:
            raise ValueError("恢复要求与备份相同的程序构建")
        require_free_uid(original.pg_uid)
        require_free_uid(original.web_uid)
        _offline(data, original)
        restored = original.model_copy(update={"binding": site_binding(root)})
        (data / "instance.json").unlink()
        restored.record(data)
        _restore_owners(data, restored)
        fsync_directory(data)
        require_empty(root)
        if root.exists():
            os.replace(data, root)  # 内核拒绝替换非空目录。
        else:
            src = os.open(stage, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                dst = os.open(root.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    rename_noreplace_at_v1(src, data.name, dst, root.name)
                finally:
                    os.close(dst)
            finally:
                os.close(src)
        fsync_directory(root.parent)
    return {"commit": commit, "snapshot_created_at_us": created, "state": "verified_stopped",
            "note": "在新目录核对后使用 instance start 启动，原实例请保持停止"}
