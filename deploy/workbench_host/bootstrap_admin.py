"""首次安装后以专用账户创建管理员，凭据先持久保存供宿主管理器交付。"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import secrets
import stat
import sys
from pathlib import Path

from agent_contracts.deployment.application_data import ApplicationDataLayout
from agent_contracts.foundation.strict_json import loads_strict_json
from app.composition.workbench.installation import WorkbenchInstallation, load_bound_installation
from app.filesystem.runtime_volume_locks import OperationLockMode, hold_bound_operation_lock
from business_workbench.accounts import AccountError, validate_username
from host_filesystem.durability import fsync_directory
from host_filesystem.file_identity import same_file_snapshot_v1
from lyraflock_server.native.application_database import open_account_store
from lyraflock_server.native.runtime_lease import operation_lock_path

_PENDING_NAME = "workbench-credentials.json"
_PENDING_TEMP_NAME = ".workbench-credentials.json.tmp"


def _read_pending(path: Path, *, owner_uid: int, public_origin: str) -> tuple[str, str]:
    """只接受当前服务账户独占的完整待交付文件，不信任普通 JSON 或链接。"""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        before = os.fstat(descriptor)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_nlink != 1
            or before.st_uid != owner_uid
            or stat.S_IMODE(before.st_mode) != 0o600
            or not 1 <= before.st_size <= 4096
        ):
            raise ValueError("workbench_bootstrap_pending_invalid")
        raw = os.read(descriptor, 4097)
        if (
            len(raw) != before.st_size
            or not same_file_snapshot_v1(os.fstat(descriptor), before)
            or not same_file_snapshot_v1(path.lstat(), before)
        ):
            raise ValueError("workbench_bootstrap_pending_invalid")
    finally:
        os.close(descriptor)
    try:
        value = loads_strict_json(raw.decode("utf-8"))
    except ValueError as error:
        raise ValueError("workbench_bootstrap_pending_invalid") from error
    if (
        not isinstance(value, dict)
        or set(value) != {"username", "password", "url"}
        or not isinstance(value["username"], str)
        or not isinstance(value["password"], str)
        or value["url"] != public_origin
    ):
        raise ValueError("workbench_bootstrap_pending_invalid")
    return value["username"], value["password"]


def _write_pending(path: Path, *, username: str, password: str, public_origin: str) -> None:
    """同目录写满并同步临时文件，再以无覆盖硬链接原子发布完整凭据。"""
    temporary = path.with_name(_PENDING_TEMP_NAME)
    descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            descriptor = -1
            os.fchmod(stream.fileno(), 0o600)
            json.dump({"username": username, "password": password, "url": public_origin}, stream)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, path, follow_symlinks=False)
        temporary.unlink()
        fsync_directory(path.parent)
    finally:
        if descriptor != -1:
            os.close(descriptor)
        temporary.unlink(missing_ok=True)


def _recover_pending_temporary(path: Path, *, owner_uid: int, account_initialized: bool) -> None:
    """引导锁内处理发布中断：完整已发布文件复用，未发布残片只在空账户时移除。"""
    temporary = path.with_name(_PENDING_TEMP_NAME)
    try:
        temporary_info = temporary.lstat()
    except FileNotFoundError:
        return
    if (
        not stat.S_ISREG(temporary_info.st_mode)
        or temporary_info.st_uid != owner_uid
        or stat.S_IMODE(temporary_info.st_mode) != 0o600
        or temporary_info.st_size > 4096
    ):
        raise ValueError("workbench_bootstrap_pending_invalid")
    try:
        pending_info = path.lstat()
    except FileNotFoundError:
        if account_initialized or temporary_info.st_nlink != 1:
            raise ValueError("workbench_bootstrap_pending_invalid") from None
    else:
        if (
            not stat.S_ISREG(pending_info.st_mode)
            or temporary_info.st_nlink != 2
            or (temporary_info.st_dev, temporary_info.st_ino) != (pending_info.st_dev, pending_info.st_ino)
        ):
            raise ValueError("workbench_bootstrap_pending_invalid")
    temporary.unlink()
    fsync_directory(path.parent)


async def _bootstrap_locked(
    installation: WorkbenchInstallation,
    *,
    admin_username: str,
    public_origin: str,
    owner_uid: int,
    organization_context_ref: str,
    department_ref: str,
) -> None:
    """锁内复用待交付密码；缺账户时补建，已有不匹配账户时停下。"""
    layout = ApplicationDataLayout.from_root(installation.data_root)
    pending = layout.root / _PENDING_NAME
    async with open_account_store(installation) as store:
        initialized = await store.is_initialized()
        _recover_pending_temporary(pending, owner_uid=owner_uid, account_initialized=initialized)
        credentials = (
            _read_pending(pending, owner_uid=owner_uid, public_origin=public_origin)
            if pending.exists() or pending.is_symlink()
            else None
        )
        if credentials is None:
            if initialized:
                raise ValueError("workbench_bootstrap_account_exists")
            password = secrets.token_urlsafe(24)
            _write_pending(pending, username=admin_username, password=password, public_origin=public_origin)
        else:
            pending_username, password = credentials
            if pending_username != admin_username:
                raise ValueError("workbench_bootstrap_pending_identity_mismatch")
        if initialized:
            if not await store.matches_initial_credentials(
                admin_username,
                password,
                organization_context_ref=organization_context_ref,
                department_ref=department_ref,
            ):
                raise ValueError("workbench_bootstrap_account_mismatch")
        else:
            await store.initialize(
                admin_username,
                password,
                organization_context_ref=organization_context_ref,
                department_ref=department_ref,
            )
        fsync_directory(layout.durable_state_root)
        fsync_directory(layout.root)


def bootstrap_admin(*, installation_file: Path, admin_username: str, department_ref: str) -> None:
    """独占停写锁下创建或核对首次管理员；已有账户绝不覆盖。"""
    if sys.platform != "linux" or os.geteuid() == 0:
        raise ValueError("workbench_bootstrap_identity_invalid")
    validate_username(admin_username)
    installation = load_bound_installation(installation_file)
    layout = ApplicationDataLayout.from_root(installation.data_root)
    root = layout.root
    identity = root.lstat()
    if (
        not stat.S_ISDIR(identity.st_mode)
        or root.resolve() != root
        or identity.st_uid != os.geteuid()
        or stat.S_IMODE(identity.st_mode) != 0o700
    ):
        raise ValueError("workbench_bootstrap_root_invalid")
    with hold_bound_operation_lock(
        operation_lock_path(installation_file),
        mode=OperationLockMode.EXCLUSIVE_MAINTENANCE,
        owner_uid=0,
        owner_gid=os.getegid(),
        expected_effective_uid=os.geteuid(),
    ):
        asyncio.run(
            _bootstrap_locked(
                installation,
                admin_username=admin_username,
                public_origin=installation.public_origin,
                owner_uid=os.geteuid(),
                organization_context_ref=installation.organization_context_ref,
                department_ref=department_ref,
            )
        )


def main(*, installation_file: Path) -> int:
    """仅供受管 root 命令以工作台服务账户调用，不输出密码正文。"""
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--admin-username", required=True)
    parser.add_argument("--admin-department-ref", required=True)
    arguments = parser.parse_args()
    try:
        bootstrap_admin(
            installation_file=installation_file,
            admin_username=arguments.admin_username,
            department_ref=arguments.admin_department_ref,
        )
    except (AccountError, OSError, ValueError) as error:
        reason = str(error)
        if re.fullmatch(r"workbench_[a-z0-9_]{1,95}", reason) is None:
            reason = "workbench_bootstrap_failed"
        print(json.dumps({"reason": reason}, ensure_ascii=False), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(2)
