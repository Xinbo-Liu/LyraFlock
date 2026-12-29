"""在原任务目录锁内协调应用安装切换与清理，核对持久任务账本中的未完成维护。"""

from __future__ import annotations

import os
import stat
from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager
from pathlib import Path

from agent_contracts.deployment.runtime_layout import (
    KNOWLEDGE_PERSISTENT_TASK_RUNTIME_BINDINGS_V1,
    KNOWLEDGE_TASK_BROKER_STATE_ROOT_PATH,
)
from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1, require_uuidv7_v1
from host_filesystem.trusted_posix_path import (
    ApprovedIsolatedRootV1,
    open_trusted_root_parent_v1,
    read_trusted_root_regular_v1,
    verify_trusted_root_directory_v1,
)
from knowledge_base.adapters.execution import task_runtime_files as _task_files
from knowledge_base.adapters.execution.deployment_paths import DeploymentPathsV1
from knowledge_base.adapters.execution.task_records import parse_adopted_cleanup_v1, require_producer_owner_envelope_v1
from knowledge_base.domain.execution.local_launcher import LocalLauncherFailure
from knowledge_base.domain.governance.outbox import OutboxTaskTypeV1


def open_application_maintenance_lock_v1(
    directory: Path, deployment_paths: DeploymentPathsV1,
) -> _task_files.OwnedFileDescriptorV1 | None:
    """取得固定目录 flock，父链退出复核成功后交付；争用返回 None，换绑拒绝。"""
    deployment_paths.require_unchanged()
    owned = _task_files.OwnedFileDescriptorV1(None)
    try:
        with open_trusted_root_parent_v1(directory, approved_root=deployment_paths.approved_root) as (parent, leaf):
            named = os.stat(leaf, dir_fd=parent.descriptor, follow_symlinks=False)
            owned.value = os.open(
                leaf, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent.descriptor,
            )
            descriptor = owned.value
            info = os.fstat(descriptor)
            if (not os.path.samestat(named, info) or (info.st_uid, info.st_gid) != (0, 0)
                    or stat.S_IMODE(info.st_mode) != 0o700):
                raise LocalLauncherFailure("application_deletion_lock_identity_invalid")
            if not _task_files._try_lock_descriptor_v1(descriptor):
                owned.close()
                return None
            require_application_maintenance_lock_v1(owned, directory, deployment_paths)
        return owned
    except BaseException:
        owned.close()
        raise


def require_application_maintenance_lock_v1(
    held: _task_files.OwnedFileDescriptorV1, directory: Path, deployment_paths: DeploymentPathsV1,
) -> None:
    """每次任务边界核原目录 inode；目录内容变化是正常账本写入，不作为 inode 身份。"""
    deployment_paths.require_unchanged()
    if held.value is None:
        raise LocalLauncherFailure("application_deletion_lock_missing")
    with open_trusted_root_parent_v1(directory, approved_root=deployment_paths.approved_root) as (parent, leaf):
        named = os.stat(leaf, dir_fd=parent.descriptor, follow_symlinks=False)
        opened = os.fstat(held.value)
        if (not stat.S_ISDIR(named.st_mode) or not os.path.samestat(named, opened)
                or (opened.st_uid, opened.st_gid) != (0, 0) or stat.S_IMODE(opened.st_mode) != 0o700):
            raise LocalLauncherFailure("application_deletion_lock_identity_invalid")


def require_application_reconciliation_complete_v1(
    owners: Path, *, approved_root: ApprovedIsolatedRootV1 | None = None,
) -> None:
    """读取原持久账本并拒绝未完成对账；已退役的运行目录不必重新成为部署能力。

    只在可信祖先链中确实缺失目录时放行，不创建目录，也不把非法路径当作空账本。
    存在的账本持续持有目录句柄；部署和维护锁仍由调用方按各自生命周期持有。
    """
    with ExitStack() as stack:
        try:
            directory, _ = stack.enter_context(open_trusted_root_parent_v1(
                owners / "sentinel", approved_root=approved_root,
            ))
        except FileNotFoundError:
            return
        except OSError:
            raise ValueError("maintenance_owner_invalid") from None
        _require_application_owner_records_v1(owners, approved_root=approved_root)
        verify_trusted_root_directory_v1(directory)


def _require_application_owner_records_v1(
    owners: Path, *, approved_root: ApprovedIsolatedRootV1 | None,
) -> None:
    """在调用方持有的可信目录内核验原 producer 与 adopted cleanup 记录。"""
    try:
        owner_paths = sorted(path for path in owners.iterdir() if path.name.endswith(".json"))
    except OSError:
        raise ValueError("maintenance_owner_invalid") from None
    for path in owner_paths:
        adopted = path.name.endswith(".cleanup.json")
        if not adopted:
            try:
                require_uuidv7_v1(path.stem, field_name="outbox_ref")
            except ValueError:
                # 此目录也有构建唤醒标记；同执行引擎只枚举 producer owner 的名字闭集。
                continue
        try:
            raw = read_trusted_root_regular_v1(
                path, mode=0o400, maximum_bytes=2_097_152 if adopted else 65_536,
                approved_root=approved_root,
            )
            if adopted:
                receipt = parse_adopted_cleanup_v1(
                    raw, outbox_ref=path.name.removesuffix(".cleanup.json"),
                )
                value, task_code = receipt.producer_record, receipt.task_input.task_code
            else:
                decoded = loads_strict_json(raw.decode("utf-8"))
                if not isinstance(decoded, Mapping):
                    raise ValueError("owner envelope")
                value = decoded
                identity = require_producer_owner_envelope_v1(value)
                task_code = identity.task_code
                if canonical_json_bytes_v1(value) != raw or identity.outbox_ref != path.stem:
                    raise ValueError("owner identity")
        except (OSError, ValueError, LocalLauncherFailure):
            raise ValueError("maintenance_owner_invalid") from None
        if (task_code == OutboxTaskTypeV1.DELETION.value
                and value.get("producer_uid", 0) != 0 and value.get("secret_ids") == []):
            raise ValueError("maintenance_application_reconciliation_required")

@contextmanager
def hold_application_transition_v1(paths: DeploymentPathsV1, *, runtime_owners: bool = False) -> Iterator[None]:
    """锁定监督器实际保存 owner 的目录。OCI 工作台直接在实例盘上持久化运行目录。"""
    persistent = dict(KNOWLEDGE_PERSISTENT_TASK_RUNTIME_BINDINGS_V1)[KNOWLEDGE_TASK_BROKER_STATE_ROOT_PATH]
    directory = paths.host_path(Path(KNOWLEDGE_TASK_BROKER_STATE_ROOT_PATH if runtime_owners else persistent))
    held = open_application_maintenance_lock_v1(directory, paths)
    if held is None:
        raise LocalLauncherFailure("application_deletion_runtime_busy")
    try:
        require_application_reconciliation_complete_v1(directory, approved_root=paths.approved_root)
        yield
        require_application_maintenance_lock_v1(held, directory, paths)
    finally:
        held.close()
