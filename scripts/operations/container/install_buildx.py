"""从当前离线锁安装原版项目 Buildx，并显式建立调用身份的私有客户端。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import sys
import tempfile
from pathlib import Path

from deploy.buildx_client import (
    BUILDX_MAXIMUM_BYTES,
    project_buildx_identity,
    verify_project_buildx_client,
    verify_project_buildx_tool,
)
from deploy.host_file_security import validate_root_exclusive_directory_chain
from scripts.assets.locked_inputs import read_bytes
from scripts.assets.planning import plan_groups
from scripts.common.repository_layout import REPOSITORY_ROOT


def _create_root_directories(path: Path) -> None:
    """逐层建立 root 专用工具目录；现有目录必须已经满足父链保护。"""
    missing = []
    current = path
    while not os.path.lexists(current):
        missing.append(current)
        current = current.parent
    validate_root_exclusive_directory_chain(current, set())
    for directory in reversed(missing):
        directory.mkdir(mode=0o755)
        directory.chmod(0o755)
    validate_root_exclusive_directory_chain(path, set())


def _write_new_file(path: Path, content: bytes, *, mode: int, uid: int = 0, gid: int = 0) -> None:
    """只创建本次暂存文件，刷盘后设置精确权限及目标身份。"""
    with path.open("xb") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    path.chmod(mode)
    os.chown(path, uid, gid)


def install_project_buildx(source_root: Path, asset_root: Path, *, client_uid: int, client_gid: int) -> Path:
    """原子发布原版插件和指定身份的客户端；既有漂移只报错，不覆盖。

    参数:
        source_root（Path）表示当前源码及供应链锁根。
        asset_root（Path）表示已准备的离线资产根。
        client_uid（int）表示随后使用 Docker 的实际有效 UID。
        client_gid（int）表示该执行身份的主组。
    返回:
        Path: 已完整核验的私有 Docker 客户端目录。
    副作用:
        只在项目专用工具根创建原版插件及显式指定身份的客户端；失败的暂存目录保留供诊断。
    """
    if sys.platform != "linux" or platform.machine() != "x86_64" or os.geteuid() != 0:
        raise ValueError("buildx_install_requires_linux_amd64_root")
    if type(client_gid) is not int or not 0 <= client_gid <= 4_294_967_294:
        raise ValueError("buildx_client_gid_invalid")
    identity = project_buildx_identity(source_root)
    client_root = identity.client_root(client_uid)
    groups = plan_groups(source_root, platform="linux/amd64", modules=("toolchain/buildx",))
    if len(groups) != 1 or len(groups[0].files) != 1:
        raise ValueError("buildx_install_asset_invalid")
    group = groups[0]
    item = group.files[0]
    original = read_bytes(asset_root / group.relative_root / item.relative_path, max_bytes=BUILDX_MAXIMUM_BYTES)
    if hashlib.sha256(original).hexdigest() != identity.sha256 or item.digest != identity.sha256:
        raise ValueError("buildx_install_original_mismatch")
    _create_root_directories(identity.root.parent)
    if not os.path.lexists(identity.root):
        staging = Path(tempfile.mkdtemp(prefix=".install-", dir=identity.root.parent))
        staging.chmod(0o755)
        (staging / "cli-plugins").mkdir(mode=0o755)
        (staging / "clients").mkdir(mode=0o755)
        _write_new_file(staging / "cli-plugins/docker-buildx", original, mode=0o755)
        os.rename(staging, identity.root)
    verify_project_buildx_tool(identity)
    validate_root_exclusive_directory_chain(client_root.parent, set())
    if not os.path.lexists(client_root):
        staging = Path(tempfile.mkdtemp(prefix=".client-", dir=client_root.parent))
        _write_new_file(staging / "config.json", identity.configuration_bytes(), mode=0o600,
                        uid=client_uid, gid=client_gid)
        staging.chmod(0o700)
        os.chown(staging, client_uid, client_gid)
        os.rename(staging, client_root)
    return verify_project_buildx_client(identity, uid=client_uid)


def main() -> int:
    """安装当前锁定插件，并为指定执行身份建立独立客户端。"""
    parser = argparse.ArgumentParser(description="安装原版项目 Buildx，不修改宿主全局 Docker 插件")
    parser.add_argument("--asset-root", type=Path, required=True)
    parser.add_argument("--client-uid", type=int, default=0)
    parser.add_argument("--client-gid", type=int, default=0)
    args = parser.parse_args()
    try:
        root = install_project_buildx(REPOSITORY_ROOT, args.asset_root,
                                      client_uid=args.client_uid, client_gid=args.client_gid)
    except (OSError, ValueError, RuntimeError) as error:
        parser.error(str(error))
    identity = project_buildx_identity(REPOSITORY_ROOT)
    print(json.dumps({"version": identity.version, "sha256": identity.sha256, "client_root": str(root)},
                     sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
