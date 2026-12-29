"""将系统包原件投影到既有离线资产组，供镜像构建消费同一冻结闭包。"""

from __future__ import annotations

from pathlib import Path, PurePosixPath

from deploy.install_system_packages import validate_system_package_lock
from scripts.assets.files import asset_path, checked_root, prepare_files
from scripts.assets.groups import AssetFile, AssetGroup, AssetReference
from scripts.assets.locked_inputs import AssetPreparationError, read_json, regular_digest

SYSTEM_PACKAGE_LOCK = "deploy/system-packages.lock.json"


def plan_system_package_group(source_root: Path, platform: str, module: str, profile: str) -> AssetGroup:
    """由单一系统包锁选择平台、发行版原件及 Python 安装工具，不下载或执行包。"""

    lock = read_json(source_root / SYSTEM_PACKAGE_LOCK)
    try:
        validate_system_package_lock(lock)
    except ValueError as error:
        raise AssetPreparationError("system_package_lock_invalid") from error
    if platform != "linux/amd64":
        raise AssetPreparationError("system_package_lock_invalid")
    try:
        selected = lock["profiles"][profile]
    except (KeyError, TypeError) as error:
        raise AssetPreparationError("system_package_profile_invalid") from error
    installer = lock["python_installer"]
    files = [AssetFile(row["path"], row["sha256"], row["url"], row["size_bytes"])
             for row in [*selected["files"], installer]]
    return AssetGroup.from_inputs(platform, module, files, (
        AssetReference.from_value(SYSTEM_PACKAGE_LOCK, f"profiles/{profile}", selected),
        AssetReference.from_value(SYSTEM_PACKAGE_LOCK, "python_installer", installer),
    ))


def system_package_context(
    source_root: Path, input_root: Path, destination: Path | None, *, profile: str,
) -> dict[str, str]:
    """逐件核验或复制一个发行版的冻结输入，拒绝额外文件、链接及摘要漂移。

    参数:
        source_root（Path）表示当前源码及唯一系统包锁所在根。
        input_root（Path）表示已准备的所选系统包资产组，不含其他用途。
        destination（Path | None）表示新构建上下文目录；为空时只读核验。
        profile（str）表示当前镜像使用的发行版输入选择。
    返回:
        dict[str, str]: 组内相对路径到带算法前缀摘要的映射。
    """
    checked_root(input_root)
    group = plan_system_package_group(source_root, "linux/amd64", "system-packages", profile)
    expected = {item.relative_path for item in group.files}
    allowed = expected | {parent.as_posix() for name in expected for parent in PurePosixPath(name).parents
                          if parent != PurePosixPath(".")}
    entries = tuple(input_root.rglob("*"))
    observed = {path.relative_to(input_root).as_posix() for path in entries if not path.is_dir()}
    if observed != expected or any(path.is_symlink() or path.relative_to(input_root).as_posix() not in allowed
                                   for path in entries):
        raise AssetPreparationError("system_package_members_invalid")
    for item in group.files:
        if regular_digest(
            asset_path(input_root, item.relative_path), maximum_bytes=item.maximum_bytes,
            expected_bytes=item.maximum_bytes,
        ) != item.digest:
            raise AssetPreparationError("system_package_digest_mismatch")
    if destination is not None:
        destination.mkdir(mode=0o700, parents=False, exist_ok=False)
        results = prepare_files(
            group.files, asset_root=destination, source_roots=(input_root,), source_group_roots={},
            run_root=destination, allow_download=False,
        )
        if any(result.status not in {"ready", "imported"} for result in results):
            raise AssetPreparationError("system_package_inputs_unavailable")
    return {item.relative_path: "sha256:" + item.digest for item in group.files}
