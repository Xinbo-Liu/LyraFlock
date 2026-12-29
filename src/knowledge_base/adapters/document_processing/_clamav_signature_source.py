"""稳定观察宿主固定 ClamAV 特征库，不承载 broker 业务流程。"""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from agent_contracts.deployment.clamav import CLAMAV_SIGNATURE_MEMBER_NAMES_V1
from host_filesystem.file_identity import same_file_snapshot_v1
from knowledge_base.adapters.execution.deployment_paths import PRODUCTION_DEPLOYMENT_PATHS_V1, DeploymentPathsV1

CLAMAV_SIGNATURE_SOURCE_PATH_V1: Final[Path] = Path("/srv/lyraflock-kb/signatures/clamav")
CLAMAV_VERIFICATION_RECORD_PATH_V1: Final[Path] = CLAMAV_SIGNATURE_SOURCE_PATH_V1.with_name("clamav-verified.json")
_MAXIMUM_SIGNATURE_MEMBER_BYTES: Final[int] = 1 << 30


@dataclass(frozen=True, slots=True)
class ClamavSignatureSourceSnapshotV1:
    """一次稳定观察到的固定目录身份和三份成员的文件元数据。"""

    directory: os.stat_result
    files: tuple[tuple[str, os.stat_result], ...]

    def verification_record(
        self, candidate_digest: str, scanner_manifest: str, digests: Mapping[str, object],
    ) -> dict[str, object]:
        """把安装验签的字节摘要绑定到当前只读目录、文件 inode、ctime 和锁定镜像。"""
        if (
            stat.S_IMODE(self.directory.st_mode) != 0o555
            or set(digests) != set(CLAMAV_SIGNATURE_MEMBER_NAMES_V1)
            or any(stat.S_IMODE(value.st_mode) != 0o444 for _, value in self.files)
            or any(not isinstance(value, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", value)
                   for value in (candidate_digest, scanner_manifest, *digests.values()))
        ):
            raise ValueError("invalid sealed ClamAV installation")
        return {
            "schema_version": 1,
            "candidate_lock_digest": candidate_digest,
            "scanner_manifest": scanner_manifest,
            "sha256": dict(digests),
            "directory": [str(self.directory.st_dev), str(self.directory.st_ino), str(self.directory.st_ctime_ns)],
            "files": {name: [str(value.st_dev), str(value.st_ino), str(value.st_ctime_ns),
                             str(value.st_mtime_ns), value.st_size] for name, value in self.files},
        }


def observe_clamav_signature_source_v1(
    *,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> ClamavSignatureSourceSnapshotV1:
    """通过稳定目录句柄验证三份普通文件，并复核固定来源名字仍绑定同一目录。

    本入口核对类型、权限、成员集合和稳定元数据，不读取正文或验证 CVD 签名、新鲜度，
    也不持有阻止其他进程修改来源的文件系统锁。

    参数:
        deployment_paths（DeploymentPathsV1）表示当前安装已绑定的固定路径和稳定隔离根能力。

    返回:
        ClamavSignatureSourceSnapshotV1: 已绑定目录身份、成员顺序和文件元数据的快照。
    """

    with ExitStack() as guard:
        source_path = deployment_paths.host_path(CLAMAV_SIGNATURE_SOURCE_PATH_V1)
        if deployment_paths.approved_root is None:
            descriptor = os.open(source_path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW)
        else:
            bound_directory, _leaf = guard.enter_context(deployment_paths.open_host_parent(source_path / "sentinel"))
            descriptor = os.dup(bound_directory)
        guard.callback(os.close, descriptor)
        return observe_clamav_signature_directory_v1(source_path, descriptor)


def observe_clamav_signature_directory_v1(source_path: Path, descriptor: int) -> ClamavSignatureSourceSnapshotV1:
    """从调用方已核对的目录句柄读取三份签名，并复查它与原路径及全部成员的绑定。"""
    directory = os.fstat(descriptor)
    names = tuple(sorted(os.listdir(descriptor)))
    if (
        not stat.S_ISDIR(directory.st_mode)
        or directory.st_uid != 0
        or directory.st_gid != 0
        or stat.S_IMODE(directory.st_mode) & 0o022
        or names != CLAMAV_SIGNATURE_MEMBER_NAMES_V1
    ):
        raise OSError("signature source identity")
    files: list[tuple[str, os.stat_result]] = []
    for name in CLAMAV_SIGNATURE_MEMBER_NAMES_V1:
        # 非阻塞打开避免等待 FIFO 写端；后续类型检查仍只接受普通文件。
        file_descriptor = os.open(
            name,
            os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=descriptor,
        )
        try:
            value = os.fstat(file_descriptor)
            named = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
            if (
                not stat.S_ISREG(value.st_mode)
                or value.st_nlink != 1
                or value.st_uid != 0
                or value.st_gid != 0
                or stat.S_IMODE(value.st_mode) & 0o022
                or not 0 < value.st_size <= _MAXIMUM_SIGNATURE_MEMBER_BYTES
                or not os.path.samestat(value, named)
            ):
                raise OSError("signature file identity")
            files.append((name, value))
        finally:
            os.close(file_descriptor)
    current_directory = os.fstat(descriptor)
    current_names = tuple(sorted(os.listdir(descriptor)))
    if (
        not _same_directory_identity_v1(directory, current_directory)
        or current_names != CLAMAV_SIGNATURE_MEMBER_NAMES_V1
    ):
        raise OSError("signature source changed")
    for name, expected in files:
        current = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
        if not same_file_snapshot_v1(expected, current):
            raise OSError("signature source changed")
    # 旧句柄可能仍可读取已被移走的目录；成员稳定不能替代固定来源名字绑定。
    named_directory = os.stat(source_path, follow_symlinks=False)
    if not _same_directory_identity_v1(directory, named_directory):
        raise OSError("signature source changed")
    return ClamavSignatureSourceSnapshotV1(directory, tuple(files))


def require_clamav_signature_source_unchanged_v1(
    expected: ClamavSignatureSourceSnapshotV1,
    *,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> None:
    """重新观察固定来源，比较登记的目录身份字段与成员稳定元数据，不比较访问时间或重读正文。

    参数:
        expected（ClamavSignatureSourceSnapshotV1）表示先前稳定观察得到的来源目录与成员身份快照。
        deployment_paths（DeploymentPathsV1）表示与原快照同一安装的固定路径和稳定隔离根能力。
    """

    if not isinstance(expected, ClamavSignatureSourceSnapshotV1):
        raise OSError("signature source snapshot invalid")
    current = (
        observe_clamav_signature_source_v1()
        if deployment_paths.approved_root is None
        else observe_clamav_signature_source_v1(deployment_paths=deployment_paths)
    )
    if (
        tuple(name for name, _value in expected.files) != CLAMAV_SIGNATURE_MEMBER_NAMES_V1
        or tuple(name for name, _value in current.files) != CLAMAV_SIGNATURE_MEMBER_NAMES_V1
        or not _same_directory_identity_v1(expected.directory, current.directory)
        or any(
            left_name != right_name or not same_file_snapshot_v1(left, right)
            for (left_name, left), (right_name, right) in zip(
                expected.files,
                current.files,
                strict=True,
            )
        )
    ):
        raise OSError("signature source changed")


def _same_directory_identity_v1(left: os.stat_result, right: os.stat_result) -> bool:
    return all(
        getattr(left, field) == getattr(right, field) for field in ("st_dev", "st_ino", "st_mode", "st_uid", "st_gid")
    )


__all__ = [
    "CLAMAV_SIGNATURE_SOURCE_PATH_V1",
    "ClamavSignatureSourceSnapshotV1",
    "CLAMAV_VERIFICATION_RECORD_PATH_V1",
    "observe_clamav_signature_directory_v1",
    "observe_clamav_signature_source_v1",
    "require_clamav_signature_source_unchanged_v1",
]
