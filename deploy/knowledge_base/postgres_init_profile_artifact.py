"""为 PostgreSQL 初始化生成只读安装网络制品；镜像模板不替代实例计划。"""

from __future__ import annotations

import argparse
import os
import stat
from pathlib import Path

from knowledge_base.adapters.postgres.init_profile import build_postgres_init_profile_bundle_v1
from knowledge_base.domain.execution.service_endpoints import (
    KnowledgeServiceEndpointProfileV1,
    KnowledgeServiceEndpointsV1,
)

__all__ = [
    "install_postgres_init_profile_artifacts_v1",
    "verify_postgres_init_profile_artifacts_v1",
    "main",
]


def _profile_members(
    candidate_baseline: str, *, endpoints: KnowledgeServiceEndpointsV1 | None = None,
) -> tuple[tuple[Path, bytes], ...]:
    """生成与复核共用唯一文件布局；初始化身份保持原创建基线。"""
    members = [(Path("candidate-baseline"), (candidate_baseline + "\n").encode("ascii"))]
    selected = (endpoints,) if endpoints is not None else tuple(
        KnowledgeServiceEndpointsV1(profile)
        for profile in (
            KnowledgeServiceEndpointProfileV1.PRODUCTION, KnowledgeServiceEndpointProfileV1.REMOTE_INTEGRATION,
        )
    )
    for endpoint in selected:
        profile = endpoint.profile
        bundle = build_postgres_init_profile_bundle_v1(endpoint, candidate_baseline=candidate_baseline)
        members.extend(
            (
                (Path(profile.value) / "pg_hba.conf", bundle.hba_bytes),
                (Path(profile.value) / "identity", bundle.identity_bytes),
            )
        )
    return tuple(members)


def _verify_profile_members(
    output_root: Path, members: tuple[tuple[Path, bytes], ...],
) -> None:
    """按当前实例网络计划校验完整创建快照。"""
    _require_real_directory(output_root, container_traversable=True)
    for relative, expected in members:
        path = output_root / relative
        _require_real_directory(path.parent, container_traversable=True)
        info = path.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or (os.name == "posix" and (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (0, 0, 0o444))
        ):
            raise ValueError("PostgreSQL init profile artifact changed")
        actual = path.read_bytes()
        if actual != expected:
            raise ValueError("PostgreSQL init profile artifact changed")


def verify_postgres_init_profile_artifacts_v1(
    output_root: Path, *, endpoints: KnowledgeServiceEndpointsV1 | None = None,
) -> None:
    """严格验证当前初始化策略；业务合同变化不触发数据库重新初始化。"""
    _require_real_directory(output_root, container_traversable=True)
    baseline = (output_root / "candidate-baseline").read_text(encoding="ascii").strip()
    _verify_profile_members(output_root, _profile_members(baseline, endpoints=endpoints))


def install_postgres_init_profile_artifacts_v1(
    output_root: Path,
    *,
    candidate_baseline: str,
    endpoints: KnowledgeServiceEndpointsV1 | None = None,
) -> tuple[Path, ...]:
    """在空目录写入安装计划的 HBA 与身份文件；省略端点时仅生成静态镜像模板。

    参数:
        output_root（Path）表示尚不存在或为空、由 root 拥有的绝对输出目录。
        candidate_baseline（str）表示两套 profile 共同绑定的候选基线身份。

    返回:
        tuple[Path, ...]: 按基线、各 profile HBA 与身份文件顺序排列的只读制品路径。
    """

    if not isinstance(output_root, Path) or not output_root.is_absolute():
        raise ValueError("PostgreSQL init profile output root must be an absolute Path")
    if output_root.exists():
        if output_root.is_symlink() or not output_root.is_dir() or any(output_root.iterdir()):
            raise ValueError("PostgreSQL init profile output root must be an empty real directory")
    else:
        output_root.mkdir(mode=0o755, parents=True)
    _require_real_directory(output_root)

    installed: list[Path] = []
    for relative, raw in _profile_members(candidate_baseline, endpoints=endpoints):
        path = output_root / relative
        path.parent.mkdir(mode=0o755, exist_ok=True)
        _require_real_directory(path.parent)
        _write_new_read_only_file(path, raw)
        installed.append(path)
    # mkdir 的 mode 会被调用方 umask 收窄；文件写完后显式封闭目录，供 UID 999 遍历。
    for profile_name in {path.parent.name for path in installed if path.parent != output_root}:
        _seal_profile_directory(output_root / profile_name)
    _seal_profile_directory(output_root)
    return tuple(installed)


def _require_real_directory(path: Path, *, container_traversable: bool = False) -> None:
    """拒绝目录重定向和非 root 身份；已封闭的目录须保持精确 0555 权限。"""

    metadata = path.stat(follow_symlinks=False)
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or path.is_symlink()
        or metadata.st_mode & 0o022
        or (
            os.name == "posix"
            and (
                metadata.st_uid != 0
                or (container_traversable and (metadata.st_gid != 0 or stat.S_IMODE(metadata.st_mode) != 0o555))
            )
        )
    ):
        raise ValueError("PostgreSQL init profile directory identity invalid")


def _seal_profile_directory(path: Path) -> None:
    """以固定 root 身份和 0555 权限封闭 profile 目录，不依赖进程 umask。"""

    _require_real_directory(path)
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if not os.path.samestat(os.fstat(fd), path.lstat()):
                raise ValueError("PostgreSQL init profile directory changed")
            os.fchown(fd, 0, 0)
            os.fchmod(fd, 0o555)
            os.fsync(fd)
        finally:
            os.close(fd)
    _require_real_directory(path, container_traversable=True)


def _write_new_read_only_file(path: Path, content: bytes) -> None:
    """从独占句柄写入并封存普通文件，再核对已发布的目录项。"""

    if not isinstance(content, bytes) or not content:
        raise ValueError("PostgreSQL init profile artifact bytes invalid")
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(descriptor, "wb", closefd=True) as stream:
            descriptor = -1
            stream.write(content)
            stream.flush()
            if os.name == "posix":
                os.fchmod(stream.fileno(), 0o444)
            os.fsync(stream.fileno())
            identity = os.fstat(stream.fileno())
    finally:
        if descriptor >= 0:
            os.close(descriptor)
    if os.name != "posix":
        path.chmod(0o444)
    metadata = path.stat(follow_symlinks=False)
    if (not os.path.samestat(identity, metadata) or not stat.S_ISREG(metadata.st_mode)
            or metadata.st_nlink != 1 or stat.S_IMODE(metadata.st_mode) != 0o444):
        raise ValueError("PostgreSQL init profile artifact identity invalid")


def main(argv: list[str] | None = None) -> int:
    """解析固定命令行位置参数并生成 PostgreSQL 初始化 profile。

    参数:
        argv（list[str] | None）表示待解析参数；为空时读取当前进程命令行。

    返回:
        int: 制品全部生成后返回零；输入或文件身份无效时由下层异常终止。
    """

    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("candidate_baseline")
    parser.add_argument("output_root", type=Path)
    arguments = parser.parse_args(argv)
    install_postgres_init_profile_artifacts_v1(
        arguments.output_root,
        candidate_baseline=arguments.candidate_baseline,
    )
    return 0


if __name__ == "__main__":  # pragma: no cover - 镜像构建入口。
    raise SystemExit(main())
