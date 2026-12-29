"""以实际数据文件系统的稳定目录句柄绑定、删除并独立回读一个固定清理目标。"""

from __future__ import annotations

import os
import stat
import time
from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path, PurePosixPath
from types import MappingProxyType

from agent_contracts.deployment.runtime_layout import (
    KNOWLEDGE_CANONICAL_ROOT_PATH,
    KNOWLEDGE_CAS_ROOT_PATH,
    KNOWLEDGE_DATA_ROOT_PATH,
    KNOWLEDGE_SECRET_TMPFS_ROOT_PATH,
    KNOWLEDGE_SNAPSHOT_STAGING_BUILD_ROOT_PATH,
    KNOWLEDGE_TASK_INPUT_ROOT_PATH,
)
from agent_contracts.knowledge.primitives import KnowledgeContractError, canonical_json_bytes_v1
from host_filesystem.trusted_posix_path import open_trusted_root_parent_v1
from knowledge_base.adapters.execution.deployment_paths import DeploymentPathsV1
from knowledge_base.domain.build.build_broker import IMPORT_BUILD_WORKER_GID_V1, IMPORT_BUILD_WORKER_UID_V1
from knowledge_base.domain.foundation.cas_space import canonical_space_cas_leaf_v1
from knowledge_base.domain.governance.cas_reclaim import CasPublicationDeletionBindingV1
from knowledge_base.domain.governance.deletion import LocalDeletionBindingV1
from knowledge_base.domain.governance.governed_deletion import (
    GovernedContentDeletionBindingV1,
    parse_governed_evidence_target_ref_v1,
)

LOCAL_DELETION_TARGET_BINDINGS_V1 = MappingProxyType(
    {
        "build_workspace": f"{KNOWLEDGE_SNAPSHOT_STAGING_BUILD_ROOT_PATH}/<attempt_ref>",
        "snapshot_staging": f"{KNOWLEDGE_SNAPSHOT_STAGING_BUILD_ROOT_PATH}/<attempt_ref>",
        "evidence_content": (
            f"{KNOWLEDGE_CANONICAL_ROOT_PATH}/<space_ref>/<knowledge_version_ref>"
            "/<attempt_ref>/sha256/<first2>/<next2>/<digest_hex>"
        ),
        "writer_credential": (f"{KNOWLEDGE_SECRET_TMPFS_ROOT_PATH}/<build_operation_ref>/qdrant_writer_jwt"),
        "cache": "managed_build_parent_private_tmpfs",
        "task_workspace": f"{KNOWLEDGE_TASK_INPUT_ROOT_PATH}/<build_operation_ref>",
        "canonical_content": f"{KNOWLEDGE_CANONICAL_ROOT_PATH}/<space_ref>/<knowledge_version_ref>",
    }
)
CAS_PUBLICATION_TARGET_BINDINGS_V1 = MappingProxyType(
    {
        "publication_cas": f"{KNOWLEDGE_CAS_ROOT_PATH}/<space_ref_hex>/sha256/<first2>/<next2>/<digest_hex>",
    }
)
GOVERNED_CONTENT_TARGET_BINDINGS_V1 = MappingProxyType(
    {
        "source_cas": (f"{KNOWLEDGE_CAS_ROOT_PATH}/<space_ref_hex>/sha256/<first2>/<next2>/<digest_hex>"),
        "canonical_content": (f"{KNOWLEDGE_CAS_ROOT_PATH}/<space_ref_hex>/sha256/<first2>/<next2>/<digest_hex>"),
        "evidence_content": (
            f"{KNOWLEDGE_CANONICAL_ROOT_PATH}/<space_ref>/<knowledge_version_ref>"
            "/<attempt_ref>/sha256/<first2>/<next2>/<digest_hex>"
        ),
    }
)


class LocalDeletionTargetError(RuntimeError):
    """目标身份、所属目录或当前删除状态不能得到独立证明。"""


@dataclass(frozen=True, slots=True)
class LocalDeletionTargetSnapshotV1:
    """宿主创建前固定的父目录与目标 inode；缺失时保留首个不存在的精确组件。"""

    parent_device: int
    parent_inode: int
    leaf: str
    target_device: int | None
    target_inode: int | None

    def __post_init__(self) -> None:
        """拒绝路径穿越、布尔数值和不完整的存在性身份。"""
        if (
            not isinstance(self.leaf, str)
            or self.leaf in {"", ".", ".."}
            or "/" in self.leaf
            or "\\" in self.leaf
            or "\x00" in self.leaf
            or any(type(value) is not int or value < 0 for value in (self.parent_device, self.parent_inode))
            or (self.target_device is None) != (self.target_inode is None)
            or any(
                value is not None and (type(value) is not int or value < 0)
                for value in (self.target_device, self.target_inode)
            )
        ):
            raise LocalDeletionTargetError("local_deletion_snapshot_invalid")

    def to_object(self) -> dict[str, object]:
        """输出只交给固定清理工作器的宿主文件身份，不包含自由路径。

        返回:
            dict[str, object]: 父目录、leaf 与可空目标 inode 的五字段对象。
        """
        return {
            "parent_device": self.parent_device,
            "parent_inode": self.parent_inode,
            "leaf": self.leaf,
            "target_device": self.target_device,
            "target_inode": self.target_inode,
        }

    @classmethod
    def from_object(cls, value: object) -> LocalDeletionTargetSnapshotV1:
        """严格读取宿主上下文中的五字段身份。

        参数:
            value（object）表示宿主上下文内尚未信任的文件身份字段。

        返回:
            LocalDeletionTargetSnapshotV1: 不含路径穿越及模糊存在性的固定身份。
        """
        if not isinstance(value, Mapping) or set(value) != {
            "parent_device",
            "parent_inode",
            "leaf",
            "target_device",
            "target_inode",
        }:
            raise LocalDeletionTargetError("local_deletion_snapshot_invalid")
        return cls(**dict(value))


def resolve_local_deletion_target_path_v1(
    binding: LocalDeletionBindingV1 | GovernedContentDeletionBindingV1 | CasPublicationDeletionBindingV1,
) -> PurePosixPath:
    """把已验证删除身份投影为唯一宿主路径；路径布局只属于 filesystem adapter。"""

    if isinstance(binding, GovernedContentDeletionBindingV1 | CasPublicationDeletionBindingV1):
        if binding.target_kind == "evidence_content":
            version_ref, attempt_ref, digest = parse_governed_evidence_target_ref_v1(binding.target_ref)
            root = KNOWLEDGE_CANONICAL_ROOT_PATH / binding.space_ref / version_ref / attempt_ref
        else:
            root = KNOWLEDGE_CAS_ROOT_PATH / canonical_space_cas_leaf_v1(binding.space_ref)
            digest = binding.target_ref
        hexadecimal = digest.removeprefix("sha256:")
        return root / "sha256" / hexadecimal[:2] / hexadecimal[2:4] / hexadecimal

    if not isinstance(binding, LocalDeletionBindingV1):
        raise TypeError("local_deletion_binding_invalid")
    if binding.target_kind in {"build_workspace", "snapshot_staging"}:
        return KNOWLEDGE_SNAPSHOT_STAGING_BUILD_ROOT_PATH / binding.attempt_ref
    if binding.target_kind == "writer_credential":
        return KNOWLEDGE_SECRET_TMPFS_ROOT_PATH / binding.build_operation_ref / "qdrant_writer_jwt"
    if binding.target_kind == "task_workspace":
        return KNOWLEDGE_TASK_INPUT_ROOT_PATH / binding.build_operation_ref
    if binding.target_kind == "cache":
        raise KnowledgeContractError("local_deletion_cache_has_no_host_path")
    if binding.target_kind == "canonical_content":
        return KNOWLEDGE_CANONICAL_ROOT_PATH / binding.space_ref / binding.knowledge_version_ref
    digest = binding.target_ref.removeprefix("sha256:")
    return (
        KNOWLEDGE_CANONICAL_ROOT_PATH
        / binding.space_ref
        / binding.knowledge_version_ref
        / binding.attempt_ref
        / "sha256"
        / digest[:2]
        / digest[2:4]
        / digest
    )


def _local_deletion_root_path_v1(
    binding: LocalDeletionBindingV1 | GovernedContentDeletionBindingV1 | CasPublicationDeletionBindingV1,
) -> PurePosixPath:
    """返回 dirfd 打开的受控根，不从目标路径父级反推权限边界。"""

    if isinstance(binding, LocalDeletionBindingV1):
        if binding.target_kind == "writer_credential":
            return KNOWLEDGE_SECRET_TMPFS_ROOT_PATH
        if binding.target_kind == "task_workspace":
            return KNOWLEDGE_TASK_INPUT_ROOT_PATH
    return KNOWLEDGE_DATA_ROOT_PATH


@contextmanager
def open_local_deletion_target_v1(
    binding: LocalDeletionBindingV1 | GovernedContentDeletionBindingV1 | CasPublicationDeletionBindingV1,
    *,
    deployment_paths: DeploymentPathsV1,
) -> Iterator[tuple[Path, int, LocalDeletionTargetSnapshotV1]]:
    """从实际 data 根逐层打开固定位置；缺失父层只形成只读缺失证明，不创建目录。

    参数:
        binding（LocalDeletionBindingV1 | GovernedContentDeletionBindingV1 | CasPublicationDeletionBindingV1）
            表示已验证的构建、治理或未采用发布义务。
        deployment_paths（DeploymentPathsV1）表示本次部署持有的稳定根能力。

    产出:
        tuple[Path, int, LocalDeletionTargetSnapshotV1]: 最近现存父路径、稳定 FD 和原目标身份。
    """
    target = deployment_paths.host_path(Path(resolve_local_deletion_target_path_v1(binding)))
    root = deployment_paths.host_path(Path(_local_deletion_root_path_v1(binding)))
    relative = target.relative_to(root)
    is_cas = (
        isinstance(binding, CasPublicationDeletionBindingV1)
        or isinstance(binding, GovernedContentDeletionBindingV1)
        and binding.is_space_cas
    )
    opened: list[tuple[int, str, int, os.stat_result]] = []
    deployment_paths.require_unchanged()
    capabilities = ExitStack()
    try:
        trusted, _ = capabilities.enter_context(
            open_trusted_root_parent_v1(root / "sentinel", approved_root=deployment_paths.approved_root)
        )
        root_fd = trusted.descriptor
        descriptor, parent_path = root_fd, root
        root_identity = os.fstat(root_fd)
        _require_root_directory(root_identity)
    except BaseException:
        capabilities.close()
        raise
    try:
        for depth, part in enumerate(relative.parts[:-1]):
            try:
                named = os.stat(part, dir_fd=descriptor, follow_symlinks=False)
            except FileNotFoundError:
                parent = os.fstat(descriptor)
                yield (
                    parent_path,
                    descriptor,
                    LocalDeletionTargetSnapshotV1(parent.st_dev, parent.st_ino, part, None, None),
                )
                return
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=descriptor)
            capabilities.callback(os.close, child)
            snapshot = os.fstat(child)
            opened.append((descriptor, part, child, snapshot))
            _require_deletion_directory(snapshot, cas_directory=is_cas and depth >= 1)
            if not os.path.samestat(named, snapshot) or snapshot.st_dev != root_identity.st_dev:
                raise LocalDeletionTargetError("local_deletion_parent_changed")
            descriptor, parent_path = child, parent_path / part
        parent = os.fstat(descriptor)
        try:
            leaf = os.stat(relative.name, dir_fd=descriptor, follow_symlinks=False)
        except FileNotFoundError:
            leaf = None
        if leaf is not None and (
            leaf.st_dev != root_identity.st_dev
            or (
                not stat.S_ISDIR(leaf.st_mode)
                if isinstance(binding, LocalDeletionBindingV1)
                and binding.target_kind
                in {
                    "build_workspace",
                    "snapshot_staging",
                    "task_workspace",
                    "canonical_content",
                }
                else not stat.S_ISREG(leaf.st_mode)
                or leaf.st_nlink != 1
                or (binding.target_kind == "evidence_content" and (leaf.st_uid != 0 or leaf.st_gid != 0))
            )
        ):
            raise LocalDeletionTargetError("local_deletion_target_invalid")
        if (
            leaf is not None
            and is_cas
            and (
                leaf.st_uid != IMPORT_BUILD_WORKER_UID_V1
                or leaf.st_gid != IMPORT_BUILD_WORKER_GID_V1
                or stat.S_IMODE(leaf.st_mode) != 0o400
            )
        ):
            raise LocalDeletionTargetError("local_deletion_cas_target_untrusted")
        if (
            leaf is not None
            and isinstance(binding, LocalDeletionBindingV1)
            and binding.target_kind == "canonical_content"
        ):
            _require_root_directory(leaf)
            version_fd = os.open(
                relative.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=descriptor
            )
            capabilities.callback(os.close, version_fd)
            if not os.path.samestat(leaf, os.fstat(version_fd)) or set(os.listdir(version_fd)) - {binding.attempt_ref}:
                raise LocalDeletionTargetError("local_deletion_other_attempt_protected")
        yield (
            parent_path,
            descriptor,
            LocalDeletionTargetSnapshotV1(
                parent.st_dev,
                parent.st_ino,
                relative.name,
                None if leaf is None else leaf.st_dev,
                None if leaf is None else leaf.st_ino,
            ),
        )
    finally:
        try:
            deployment_paths.require_unchanged()
            current_root = os.stat(root, follow_symlinks=False)
            _require_root_directory(current_root)
            if not os.path.samestat(root_identity, current_root):
                raise LocalDeletionTargetError("local_deletion_data_root_changed")
            for depth, (ancestor_fd, name, child, snapshot) in enumerate(opened):
                named = os.stat(name, dir_fd=ancestor_fd, follow_symlinks=False)
                current = os.fstat(child)
                _require_deletion_directory(current, cas_directory=is_cas and depth >= 1)
                if not os.path.samestat(snapshot, named) or not os.path.samestat(snapshot, current):
                    raise LocalDeletionTargetError("local_deletion_parent_changed")
        finally:
            capabilities.close()


def remove_bound_local_target_v1(
    parent_fd: int,
    snapshot: LocalDeletionTargetSnapshotV1,
    *,
    deadline: float,
    only_directory_member: str | None = None,
    binding: LocalDeletionBindingV1 | GovernedContentDeletionBindingV1 | CasPublicationDeletionBindingV1 | None = None,
) -> None:
    """在第一次写前比对固定 leaf；缺失不能被后出现的同名对象替代。

    参数:
        parent_fd（int）表示独占当前固定父目录的已打开描述符。
        snapshot（LocalDeletionTargetSnapshotV1）表示宿主启动前固定的父与目标身份。
        deadline（float）表示本轮不可延长的单调时钟截止值。
        only_directory_member（str | None）表示失败版本根仅允许含有的尝试名；普通叶为空。
        binding（LocalDeletionBindingV1 | GovernedContentDeletionBindingV1 | CasPublicationDeletionBindingV1 | None）
            表示固定 owner 来源；
            为空只接受 root 父。
    """
    _require_parent(parent_fd, snapshot, binding=binding)
    try:
        named = os.stat(snapshot.leaf, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    if (named.st_dev, named.st_ino) != (snapshot.target_device, snapshot.target_inode):
        raise LocalDeletionTargetError("local_deletion_target_rebound")
    _remove_entry(
        parent_fd,
        snapshot.leaf,
        named,
        device=snapshot.parent_device,
        deadline=deadline,
        depth=0,
        only_directory_member=only_directory_member,
    )


def observe_bound_local_target_absence_v1(
    parent_fd: int | None,
    snapshot: LocalDeletionTargetSnapshotV1 | None,
    binding: LocalDeletionBindingV1 | GovernedContentDeletionBindingV1 | CasPublicationDeletionBindingV1,
    *,
    host_lifecycle: Mapping[str, object],
) -> dict[str, object]:
    """经同一父 FD 同步并复核缺失；任何同名对象或同步失败都拒绝成功。

    参数:
        parent_fd（int | None）表示稳定父目录 FD；无宿主位置的缓存为空。
        snapshot（LocalDeletionTargetSnapshotV1 | None）表示原文件身份；缓存为空。
        binding（LocalDeletionBindingV1 | GovernedContentDeletionBindingV1 | CasPublicationDeletionBindingV1）
            表示唯一义务及对应生命周期依据。
        host_lifecycle（Mapping[str, object]）表示本次 root 独立回读的父生命周期证明。

    返回:
        dict[str, object]: 五个登记结果字段，摘要同时覆盖实际观察和完整义务身份。
    """
    if binding.target_kind == "cache":
        if parent_fd is not None or snapshot is not None:
            raise LocalDeletionTargetError("local_deletion_cache_has_no_host_path")
    else:
        if parent_fd is None or snapshot is None:
            raise LocalDeletionTargetError("local_deletion_target_binding_missing")
        _require_parent(parent_fd, snapshot, binding=binding)
        _require_target_absent(parent_fd, snapshot.leaf)
        os.fsync(parent_fd)
        _require_target_absent(parent_fd, snapshot.leaf)
    body = {
        "obligation_ref": binding.obligation_ref,
        "target_kind": binding.target_kind,
        "target_ref": binding.target_ref,
        "target_absent": True,
    }
    proof: dict[str, object] = {
        **body,
        "snapshot": None if snapshot is None else snapshot.to_object(),
        "space_ref": binding.space_ref,
        "host_lifecycle": dict(host_lifecycle),
    }
    if isinstance(binding, CasPublicationDeletionBindingV1):
        proof.update({"producer": binding.producer.to_object(), "slot": binding.slot.to_object()})
    elif isinstance(binding, GovernedContentDeletionBindingV1):
        proof.update(
            {
                "governance_operation_ref": binding.governance_operation_ref,
                "trigger_object_kind": binding.trigger_object_kind,
                "trigger_object_ref": binding.trigger_object_ref,
                "effect_kind": binding.effect_kind,
                "effect_ref": binding.effect_ref,
                "effect_digest": binding.effect_digest,
                "effect_revision": binding.effect_revision,
                "cas_slot": None if binding.cas_slot is None else binding.cas_slot.to_object(),
            }
        )
    else:
        proof.update(
            {
                "knowledge_version_ref": binding.knowledge_version_ref,
                "attempt_ref": binding.attempt_ref,
                "writer_revoke_outbox_ref": binding.writer_revoke_outbox_ref,
                "writer_revoke_result_digest": binding.writer_revoke_result_digest,
            }
        )
    return {"absence_probe_digest": "sha256:" + sha256(canonical_json_bytes_v1(proof)).hexdigest(), **body}


def _require_target_absent(parent_fd: int, leaf: str) -> None:
    """沿固定父 FD 回查精确叶，任何同名对象都阻断缺失证明。"""
    try:
        os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    raise LocalDeletionTargetError("local_deletion_target_still_present")


def _require_root_directory(snapshot: os.stat_result) -> None:
    """清理父链只能属于 root 且不能被组或其他用户重命名目标。"""
    if not stat.S_ISDIR(snapshot.st_mode) or snapshot.st_uid != 0 or snapshot.st_gid != 0 or snapshot.st_mode & 0o022:
        raise LocalDeletionTargetError("local_deletion_parent_untrusted")


def _require_deletion_directory(snapshot: os.stat_result, *, cas_directory: bool) -> None:
    """只有已无写入父任务的空间 CAS 子链使用登记工作器 UID/GID 与 0700，其余均为 root。"""
    if not cas_directory:
        _require_root_directory(snapshot)
    elif (
        not stat.S_ISDIR(snapshot.st_mode)
        or snapshot.st_uid != IMPORT_BUILD_WORKER_UID_V1
        or snapshot.st_gid != IMPORT_BUILD_WORKER_GID_V1
        or stat.S_IMODE(snapshot.st_mode) != 0o700
    ):
        raise LocalDeletionTargetError("local_deletion_cas_parent_untrusted")


def _require_parent(
    descriptor: int,
    snapshot: LocalDeletionTargetSnapshotV1,
    *,
    binding: LocalDeletionBindingV1 | GovernedContentDeletionBindingV1 | CasPublicationDeletionBindingV1 | None = None,
) -> None:
    """复核容器实际挂载的父 inode，与宿主启动前取得的身份相同。"""
    current = os.fstat(descriptor)
    cas_parent = (
        isinstance(binding, CasPublicationDeletionBindingV1)
        or isinstance(binding, GovernedContentDeletionBindingV1)
        and binding.is_space_cas
    ) and snapshot.leaf not in {"cas", binding.space_ref.replace("-", "")}
    _require_deletion_directory(current, cas_directory=cas_parent)
    if (current.st_dev, current.st_ino) != (snapshot.parent_device, snapshot.parent_inode):
        raise LocalDeletionTargetError("local_deletion_parent_changed")


def _remove_entry(
    parent: int,
    name: str,
    expected: os.stat_result,
    *,
    device: int,
    deadline: float,
    depth: int,
    only_directory_member: str | None = None,
) -> None:
    """只经同设备 dirfd 删除常规文件和目录；每步核名，遇特殊文件或深度异常立即失败。"""
    if time.monotonic() >= deadline or depth > 32:
        raise LocalDeletionTargetError("local_deletion_budget_exhausted")
    named = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if not os.path.samestat(named, expected) or named.st_dev != device:
        raise LocalDeletionTargetError("local_deletion_target_rebound")
    if stat.S_ISDIR(named.st_mode):
        child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
        try:
            if not os.path.samestat(named, os.fstat(child)):
                raise LocalDeletionTargetError("local_deletion_target_rebound")
            if only_directory_member is not None and set(os.listdir(child)) - {only_directory_member}:
                raise LocalDeletionTargetError("local_deletion_other_attempt_protected")
            with os.scandir(child) as entries:
                for entry in entries:
                    if only_directory_member is not None and entry.name != only_directory_member:
                        raise LocalDeletionTargetError("local_deletion_other_attempt_protected")
                    _remove_entry(
                        child,
                        entry.name,
                        entry.stat(follow_symlinks=False),
                        device=device,
                        deadline=deadline,
                        depth=depth + 1,
                    )
            if not os.path.samestat(named, os.stat(name, dir_fd=parent, follow_symlinks=False)):
                raise LocalDeletionTargetError("local_deletion_target_rebound")
            os.rmdir(name, dir_fd=parent)
        finally:
            os.close(child)
    elif stat.S_ISREG(named.st_mode) and named.st_nlink == 1:
        os.unlink(name, dir_fd=parent)
    else:
        raise LocalDeletionTargetError("local_deletion_special_file_forbidden")
