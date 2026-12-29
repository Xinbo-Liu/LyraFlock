"""受信宿主封存构建暂存树，控制消费者独立验证版本只读正文。

所有叶子都是内容副本；版本、尝试和内容摘要决定路径，不读取工作器提供的路径清单。
发布只能由已经证明父容器退出且精确移除的宿主监督入口调用。
"""

from __future__ import annotations

import errno
import hashlib
import os
import re
import stat
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from pathlib import Path

from agent_contracts.deployment.runtime_layout import (
    KNOWLEDGE_CANONICAL_ROOT_PATH,
    KNOWLEDGE_SNAPSHOT_STAGING_BUILD_ROOT_PATH,
)
from agent_contracts.knowledge.primitives import require_uuidv7_v1
from host_filesystem.file_identity import rename_noreplace_at_v1, set_posix_access_permissions_v1
from knowledge_base.adapters.execution.deployment_paths import PRODUCTION_DEPLOYMENT_PATHS_V1, DeploymentPathsV1
from knowledge_base.adapters.filesystem.backend_binding_files import canonical_root_reader_acl_bytes_v1
from knowledge_base.domain.build.build_broker import KnowledgeBuildIdentityContextBindingV1
from knowledge_base.domain.build.build_input import CANONICAL_MATERIAL_MAXIMUM_BYTES_V1
from knowledge_base.ports.build_finalization import BuildFinalizationInvalidated

_CANONICAL = Path(KNOWLEDGE_CANONICAL_ROOT_PATH)
_BUILD = Path(KNOWLEDGE_SNAPSHOT_STAGING_BUILD_ROOT_PATH)
_HEX = re.compile(r"[0-9a-f]+")


class CanonicalEvidenceError(RuntimeError):
    """规范正文目录、摘要或原子发布身份不可信。"""


def read_canonical_object_v1(
    *, deployment_paths: DeploymentPathsV1, space_ref: str, knowledge_version_ref: str, attempt_ref: str,
    content_object_ref: str, expected_size_bytes: int, check: Callable[[], None],
) -> bytes:
    """按采用身份读取完整规范对象；持稳定句柄并在每次读取及返回前核调用许可。"""
    digest = _validated_object_digest(content_object_ref, expected_size_bytes)
    check()
    try:
        with _sealed_objects(deployment_paths, space_ref, knowledge_version_ref, attempt_ref) as directory:
            result = _read_sealed_object(directory, digest, expected_size_bytes, check)
        check()
        return result
    except (CanonicalEvidenceError, FileNotFoundError) as error:
        raise CanonicalEvidenceError("canonical_material_invalid") from error


@contextmanager
def _sealed_objects(paths: DeploymentPathsV1, space_ref: str, version_ref: str, attempt_ref: str) -> Iterator[int]:
    """持有一个封存尝试的目录链；释放前复核名称、inode、权限和挂载。"""
    for field, value in (("space_ref", space_ref), ("knowledge_version_ref", version_ref),
                         ("attempt_ref", attempt_ref)):
        require_uuidv7_v1(value, field_name=field)
    with _open_parent(paths, _CANONICAL / space_ref, traversal_only=True) as (parent, name), ExitStack() as opened:
        for component in (name, version_ref, attempt_ref, "sha256"):
            parent = opened.enter_context(_directory(parent, component, sealed=True))
        yield parent
    paths.require_unchanged()


def _validated_object_digest(content_object_ref: str, expected_size_bytes: int) -> str:
    """在打开对象前收窄其摘要与受支持的读取长度。"""
    if (not isinstance(content_object_ref, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", content_object_ref) is None
            or type(expected_size_bytes) is not int
            or not 0 < expected_size_bytes <= CANONICAL_MATERIAL_MAXIMUM_BYTES_V1):
        raise CanonicalEvidenceError("canonical_material_identity_invalid")
    return content_object_ref[7:]


def _read_sealed_object(directory: int, digest: str, expected_size_bytes: int, check: Callable[[], None]) -> bytes:
    """从固定尝试读取一个完整叶子，校验原长度、真实字节、挂载及单链接身份。"""
    with ExitStack() as lifetime:
        parent = directory
        for component in (digest[:2], digest[2:4]):
            parent = lifetime.enter_context(_directory(parent, component, sealed=True))
        descriptor = os.open(
            digest, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=parent,
        )
        lifetime.callback(os.close, descriptor)
        before = os.fstat(descriptor)
        mount_id = _mount_id(parent)
        if (
            not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
            or (before.st_uid, before.st_gid, stat.S_IMODE(before.st_mode)) != (0, 0, 0o444)
            or before.st_size != expected_size_bytes or before.st_blocks * 512 < before.st_size
            or _mount_id(descriptor) != mount_id
        ):
            raise CanonicalEvidenceError("canonical_material_file_identity_invalid")
        parts: list[bytes] = []
        count = 0
        while count < expected_size_bytes:
            check()
            part = os.read(descriptor, min(65536, expected_size_bytes - count))
            if not part:
                raise CanonicalEvidenceError("canonical_material_short_read")
            parts.append(part)
            count += len(part)
        check()
        if os.read(descriptor, 1):
            raise CanonicalEvidenceError("canonical_material_grew")
        result = b"".join(parts)
        after = os.fstat(descriptor)
        named = os.stat(digest, dir_fd=parent, follow_symlinks=False)
        if (
            _file_identity(before) != _file_identity(after)
            or _file_identity(after) != _file_identity(named)
            or _mount_id(descriptor) != mount_id or hashlib.sha256(result).hexdigest() != digest
        ):
            raise CanonicalEvidenceError("canonical_material_changed")
    return result


class PosixCanonicalEvidenceVerifierV1:
    """控制容器固定根的只读完整核验器。"""

    def verify(
        self, *, space_ref: str, knowledge_version_ref: str, attempt_ref: str, expected_objects: Mapping[str, int]
    ) -> None:
        """逐项核对同版本正文与数据库对象全集。

        参数:
            space_ref（str）表示当前独立知识库空间的 UUIDv7 引用。
            knowledge_version_ref（str）表示本次核验或累计所绑定的知识版本 UUIDv7 引用。
            attempt_ref（str）表示已领取并须完整匹配的构建尝试 UUIDv7 引用。
            expected_objects（Mapping[str, int]）表示数据库登记的完整对象摘要到字节长度映射，必须与版本树逐项相等。
        """

        try:
            verify_canonical_evidence_v1(
                space_ref=space_ref,
                knowledge_version_ref=knowledge_version_ref,
                attempt_ref=attempt_ref,
                expected_objects=expected_objects,
            )
        except (CanonicalEvidenceError, FileNotFoundError) as error:
            raise BuildFinalizationInvalidated("build_canonical_evidence_invalid") from error

    @contextmanager
    def open_materials(
        self, *, space_ref: str, knowledge_version_ref: str, attempt_ref: str,
    ) -> Iterator[Callable[[str, int], bytes]]:
        """一次覆盖复核共享已固定的尝试根；每个对象仍独立打开、完整读取并复核。"""
        try:
            with _sealed_objects(PRODUCTION_DEPLOYMENT_PATHS_V1, space_ref, knowledge_version_ref, attempt_ref) as root:
                directory: int | None = root

                def read_material(ref: str, size: int) -> bytes:
                    if directory is None:
                        raise CanonicalEvidenceError("canonical_material_reader_closed")
                    return _read_sealed_object(directory, _validated_object_digest(ref, size), size, lambda: None)

                try:
                    yield read_material
                finally:
                    directory = None
        except (CanonicalEvidenceError, FileNotFoundError) as error:
            raise BuildFinalizationInvalidated("build_canonical_material_invalid") from error


def install_canonical_root_reader_acl_v1(directory: Path, *, application_uid: int) -> None:
    """为已安装正文根授予应用、评测和固定控制读者遍历权限，禁止根目录枚举和写入。

    参数:
        directory（Path）表示安装器已经核验祖先的固定规范正文根，不接受业务请求路径。
        application_uid（int）表示安装配置指定的应用账户。评测与控制账户由运行布局合同指定。
    """
    expected = canonical_root_reader_acl_bytes_v1(application_uid=application_uid)
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        before = os.fstat(descriptor)
        if (before.st_uid, before.st_gid) != (0, 0) or before.st_mode & 0o022:
            raise CanonicalEvidenceError("canonical_root_reader_identity_invalid")
        set_posix_access_permissions_v1(descriptor, mode=0o750, acl=expected)
        if os.getxattr(descriptor, "system.posix_acl_access") != expected:
            raise CanonicalEvidenceError("canonical_root_reader_acl_invalid")
    finally:
        os.close(descriptor)


def canonical_evidence_mount_source_v1(*, deployment_paths: DeploymentPathsV1) -> Path:
    """从稳定父句柄核验唯一 root 管理的正文挂载根，不接受调用者路径。

    参数:
        deployment_paths（DeploymentPathsV1）表示受信部署持有的稳定宿主根映射能力，不由请求恢复。

    返回:
        Path: 唯一已验证的正文挂载根路径。
    """

    with _open_parent(deployment_paths, _CANONICAL / "mount-check") as (descriptor, _):
        before = os.fstat(descriptor)
        if (before.st_uid, before.st_gid) != (0, 0) or before.st_mode & 0o022:
            raise CanonicalEvidenceError("canonical_mount_root_identity_invalid")
        if _mount_id(descriptor) <= 0:
            raise CanonicalEvidenceError("canonical_mount_root_identity_invalid")
        deployment_paths.require_unchanged()
    return deployment_paths.host_path(_CANONICAL)


def publish_canonical_evidence_v1(
    *,
    binding: KnowledgeBuildIdentityContextBindingV1,
    worker_owner: tuple[int, int],
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> None:
    """父容器退出后封存同尝试目录，原子发布版本并从最终名字独立回读。

    已有版本只允许同一尝试与完整对象清单完全相同；不覆盖、不链接、不删除碰撞目标。
    发布后任何错误保留原目录，交给已有 direct owner 和删除义务继续对账。

    参数:
        binding（KnowledgeBuildIdentityContextBindingV1）表示已认证并绑定空间、版本及尝试的构建发布身份。
        worker_owner（tuple[int, int]）表示宿主已核验的实际工作器 UID/GID，不由资料输入指定。
        deployment_paths（DeploymentPathsV1）表示受信部署持有的稳定宿主根映射能力，不由请求恢复。
    """

    if (os.geteuid() != 0 or not isinstance(binding, KnowledgeBuildIdentityContextBindingV1)
            or type(worker_owner) is not tuple or len(worker_owner) != 2
            or any(type(value) is not int or not 0 < value < 2 ** 32 - 1 for value in worker_owner)):
        raise CanonicalEvidenceError("canonical_publisher_identity_invalid")
    source = _BUILD / binding.attempt_ref / "canonical"
    with (
        ExitStack() as source_lifetime,
        _open_parent(deployment_paths, source, parent_owner=worker_owner) as (stage_fd, stage_name),
        _open_parent(deployment_paths, _CANONICAL / binding.space_ref) as (canonical_fd, space_name),
        _directory(canonical_fd, space_name, create=True, sealed=True) as space_fd,
    ):
        source_exists = _exists(stage_fd, stage_name)
        retained_source: int | None = None
        if source_exists:
            with _directory(stage_fd, stage_name, sealed=False, worker_owner=worker_owner) as source_fd:
                expected = _scan_version(source_fd, binding.attempt_ref, seal=True, worker_owner=worker_owner)
                retained_source = os.dup(source_fd)
                source_lifetime.callback(os.close, retained_source)
        else:
            expected = None
        if not _exists(space_fd, binding.knowledge_version_ref):
            if expected is None:
                raise CanonicalEvidenceError("canonical_staging_missing")
            assert retained_source is not None
            if _file_identity(os.fstat(retained_source)) != _file_identity(
                os.stat(stage_name, dir_fd=stage_fd, follow_symlinks=False)
            ):
                raise CanonicalEvidenceError("canonical_staging_identity_changed")
            deployment_paths.require_unchanged()
            try:
                rename_noreplace_at_v1(stage_fd, stage_name, space_fd, binding.knowledge_version_ref)
            except OSError as error:
                if error.errno not in {errno.EEXIST, errno.ENOTEMPTY}:
                    raise CanonicalEvidenceError("canonical_publish_failed") from error
            else:
                if not os.path.samestat(
                    os.fstat(retained_source),
                    os.stat(binding.knowledge_version_ref, dir_fd=space_fd, follow_symlinks=False),
                ):
                    raise CanonicalEvidenceError("canonical_published_inode_changed")
                os.fsync(stage_fd)
                os.fsync(space_fd)
        with _directory(space_fd, binding.knowledge_version_ref, sealed=True) as version_fd:
            observed = _scan_version(version_fd, binding.attempt_ref, seal=False)
        if expected is not None and observed != expected:
            raise CanonicalEvidenceError("canonical_publish_inventory_mismatch")
        deployment_paths.require_unchanged()


def verify_canonical_evidence_v1(
    *,
    space_ref: str,
    knowledge_version_ref: str,
    attempt_ref: str,
    expected_objects: Mapping[str, int],
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> None:
    """只从指定版本只读树回读，要求数据库证据对象全集与实际文件全集完全相同。

    参数:
        space_ref（str）表示当前独立知识库空间的 UUIDv7 引用。
        knowledge_version_ref（str）表示本次核验或累计所绑定的知识版本 UUIDv7 引用。
        attempt_ref（str）表示已领取并须完整匹配的构建尝试 UUIDv7 引用。
        expected_objects（Mapping[str, int]）表示数据库登记的完整对象摘要到字节长度映射，必须与版本树逐项相等。
        deployment_paths（DeploymentPathsV1）表示受信部署持有的稳定宿主根映射能力，不由请求恢复。
    """

    for field, value in (
        ("space_ref", space_ref),
        ("knowledge_version_ref", knowledge_version_ref),
        ("attempt_ref", attempt_ref),
    ):
        require_uuidv7_v1(value, field_name=field)
    if not expected_objects:
        raise CanonicalEvidenceError("canonical_expected_inventory_empty")
    with (
        _open_parent(deployment_paths, _CANONICAL / space_ref, traversal_only=True) as (parent, name),
        _directory(parent, name, sealed=True) as space_fd,
        _directory(space_fd, knowledge_version_ref, sealed=True) as descriptor,
    ):
        observed = _scan_version(descriptor, attempt_ref, seal=False)
        if observed != dict(expected_objects):
            raise CanonicalEvidenceError("canonical_database_inventory_mismatch")


@contextmanager
def _open_parent(
    paths: DeploymentPathsV1, path: Path, *, parent_owner: tuple[int, int] = (0, 0), traversal_only: bool = False,
) -> Iterator[tuple[int, str]]:
    """隔离部署消费批准根能力；只读遍历用 O_PATH，发布仍持有可执行 fsync 的目录句柄。"""

    if paths.run_root is not None:
        with paths.open_host_parent(path, parent_owner_pairs=frozenset({parent_owner})) as bound_parent:
            yield bound_parent
        return
    descriptors: list[tuple[int, str, int, os.stat_result]] = []
    flags = (os.O_PATH if traversal_only else os.O_RDONLY) | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    root = os.open("/", flags)
    parent = root
    try:
        parts = path.parts[1:-1]
        for index, name in enumerate(parts):
            child = os.open(name, flags, dir_fd=parent)
            try:
                opened = os.fstat(child)
            except BaseException:
                os.close(child)
                raise
            descriptors.append((parent, name, child, opened))
            owner_invalid = (
                (opened.st_uid, opened.st_gid) != parent_owner if index == len(parts) - 1 else opened.st_uid != 0
            )
            if owner_invalid or opened.st_mode & 0o022:
                raise CanonicalEvidenceError("canonical_parent_identity_invalid")
            parent = child
        yield parent, path.name
        for ancestor, name, child, before in descriptors:
            after = os.fstat(child)
            named = os.stat(name, dir_fd=ancestor, follow_symlinks=False)
            if not os.path.samestat(before, after) or not os.path.samestat(after, named):
                raise CanonicalEvidenceError("canonical_parent_identity_changed")
            if (after.st_uid, after.st_gid, after.st_mode) != (before.st_uid, before.st_gid, before.st_mode):
                raise CanonicalEvidenceError("canonical_parent_permissions_changed")
    finally:
        for _, _, descriptor, _ in reversed(descriptors):
            os.close(descriptor)
        os.close(root)


@contextmanager
def _directory(parent: int, name: str, *, sealed: bool, create: bool = False,
               worker_owner: tuple[int, int] | None = None) -> Iterator[int]:
    """只打开精确目录，保持名字与句柄绑定；新空间目录由 root 持有。"""

    created = False
    if create:
        try:
            os.mkdir(name, 0o555, dir_fd=parent)
        except FileExistsError:
            pass
        else:
            created = True
            os.fsync(parent)
    descriptor = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
    try:
        if created:
            created_identity = os.fstat(descriptor)
            if (created_identity.st_uid, created_identity.st_gid) != (0, 0) or not os.path.samestat(
                created_identity, os.stat(name, dir_fd=parent, follow_symlinks=False)
            ):
                raise CanonicalEvidenceError("canonical_created_directory_changed")
            os.fchmod(descriptor, 0o555)
            os.fsync(descriptor)
        before = os.fstat(descriptor)
        named = os.stat(name, dir_fd=parent, follow_symlinks=False)
        mount_id = _mount_id(parent)
        allowed = {(0, 0, 0o555)}
        if not sealed and worker_owner is not None:
            allowed.add((*worker_owner, 0o700))
        if (
            _mount_id(descriptor) != mount_id
            or not os.path.samestat(before, named)
            or (before.st_uid, before.st_gid, stat.S_IMODE(before.st_mode)) not in allowed
        ):
            raise CanonicalEvidenceError("canonical_directory_identity_invalid")
        yield descriptor
        after = os.fstat(descriptor)
        named = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if not os.path.samestat(before, after) or not os.path.samestat(after, named):
            raise CanonicalEvidenceError("canonical_directory_identity_changed")
        if (
            (after.st_uid, after.st_gid, stat.S_IMODE(after.st_mode)) != (0, 0, 0o555)
            or _file_identity(after) != _file_identity(named)
            or _mount_id(descriptor) != mount_id
        ):
            raise CanonicalEvidenceError("canonical_directory_permissions_changed")
    finally:
        os.close(descriptor)


def _scan_version(descriptor: int, attempt_ref: str, *, seal: bool,
                  worker_owner: tuple[int, int] | None = None) -> dict[str, int]:
    """按唯一固定目录层级核对全部对象，封存时只改变已打开的同一 inode。"""

    inventory: dict[str, int] = {}

    def visit(parent: int, components: tuple[str, ...]) -> None:
        """最多五层固定目录深度，拒绝额外文件、空分支、链接与稀疏文件。"""

        names = sorted(os.listdir(parent))
        if not names:
            raise CanonicalEvidenceError("canonical_inventory_empty_branch")
        depth = len(components)
        if depth < 2 and names != [attempt_ref if depth == 0 else "sha256"]:
            raise CanonicalEvidenceError("canonical_attempt_identity_mismatch")
        for name in names:
            if depth in {2, 3} and (len(name) != 2 or _HEX.fullmatch(name) is None):
                raise CanonicalEvidenceError("canonical_digest_directory_invalid")
            if depth < 4:
                with _directory(parent, name, sealed=not seal, worker_owner=worker_owner) as child:
                    visit(child, (*components, name))
                continue
            if (
                len(name) != 64
                or _HEX.fullmatch(name) is None
                or name[:2] != components[2]
                or name[2:4] != components[3]
            ):
                raise CanonicalEvidenceError("canonical_digest_leaf_invalid")
            opened_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=parent)
            try:
                before = os.fstat(opened_fd)
                mount_id = _mount_id(parent)
                allowed = {(0, 0, 0o444)}
                if seal and worker_owner is not None:
                    allowed.add((*worker_owner, 0o400))
                if (
                    not stat.S_ISREG(before.st_mode)
                    or _mount_id(opened_fd) != mount_id
                    or before.st_nlink != 1
                    or before.st_size <= 0
                    or (before.st_uid, before.st_gid, stat.S_IMODE(before.st_mode)) not in allowed
                    or before.st_blocks * 512 < before.st_size
                ):
                    raise CanonicalEvidenceError("canonical_file_identity_invalid")
                digest = hashlib.sha256()
                count = 0
                while count < before.st_size:
                    chunk = os.read(opened_fd, min(65536, before.st_size - count))
                    if not chunk:
                        raise CanonicalEvidenceError("canonical_file_short_read")
                    digest.update(chunk)
                    count += len(chunk)
                if os.read(opened_fd, 1):
                    raise CanonicalEvidenceError("canonical_file_grew")
                after = os.fstat(opened_fd)
                named = os.stat(name, dir_fd=parent, follow_symlinks=False)
                if (
                    _file_identity(before) != _file_identity(after)
                    or _file_identity(after) != _file_identity(named)
                    or _mount_id(opened_fd) != mount_id
                    or count != before.st_size
                    or digest.hexdigest() != name
                ):
                    raise CanonicalEvidenceError("canonical_file_digest_or_identity_mismatch")
                inventory["sha256:" + name] = count
                if seal:
                    os.fchown(opened_fd, 0, 0)
                    os.fchmod(opened_fd, 0o444)
                    os.fsync(opened_fd)
            finally:
                os.close(opened_fd)
        if sorted(os.listdir(parent)) != names:
            raise CanonicalEvidenceError("canonical_inventory_changed")
        if seal:
            os.fchown(parent, 0, 0)
            os.fchmod(parent, 0o555)
            os.fsync(parent)

    visit(descriptor, ())
    return inventory


def _exists(parent: int, name: str) -> bool:
    """只把明确不存在作为缺件，其他错误继续传播。"""

    try:
        os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def _file_identity(value: os.stat_result) -> tuple[int, ...]:
    """只排除读取本身可改变的 atime，其他稳定文件字段全部比较。"""

    return (
        value.st_dev,
        value.st_ino,
        value.st_mode,
        value.st_uid,
        value.st_gid,
        value.st_nlink,
        value.st_size,
        value.st_mtime_ns,
        value.st_ctime_ns,
    )


def _mount_id(descriptor: int) -> int:
    """只读 Linux 对已持有 FD 的挂载身份，拒绝同设备 bind mount 跳转。"""

    with open(f"/proc/self/fdinfo/{descriptor}", "rb") as fdinfo:
        payload = fdinfo.read(4097)
    fields = [line.split(b":", 1)[1].strip() for line in payload.splitlines() if line.startswith(b"mnt_id:")]
    if len(payload) > 4096 or len(fields) != 1 or not fields[0].isdigit() or int(fields[0]) <= 0:
        raise CanonicalEvidenceError("canonical_mount_identity_unavailable")
    return int(fields[0])
