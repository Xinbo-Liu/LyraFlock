"""为真实 root 及降权边界复制独立测试运行环境，不改变 runner 缓存或普通测试环境。"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import subprocess
import sys
import sysconfig
from pathlib import Path


def prepare_privileged_runtime(root: Path) -> Path:
    """在已新建的 root 独占空目录安装原解释器及当前依赖，供降权进程只读消费。"""
    if sys.platform != "linux" or os.geteuid() != 0 or sys.prefix == sys.base_prefix:
        raise ValueError("privileged_test_runtime_identity_invalid")
    if not root.is_absolute() or root.resolve(strict=True) != root:
        raise ValueError("privileged_test_runtime_root_invalid")
    for parent in (root, *root.parents):
        metadata = parent.lstat()
        if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != 0 or metadata.st_mode & 0o022:
            raise ValueError("privileged_test_runtime_parent_unprotected")
    if stat.S_IMODE(root.stat().st_mode) != 0o700 or any(root.iterdir()):
        raise ValueError("privileged_test_runtime_root_not_new")
    source_base = Path(sys.base_prefix)
    source_packages = Path(sysconfig.get_path("purelib"))
    version = f"python{sys.version_info.major}.{sys.version_info.minor}"
    runtime = root / "python"
    environment = root / "venv"
    # 复制到独立消费目录；不对官方归档、原生缓存或当前 venv 进行 chmod、链接或写入。
    shutil.copytree(source_base, runtime, symlinks=False)
    child_environment = {
        "PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1",
        "PYTHONNOUSERSITE": "1",
    }
    subprocess.run(
        [str(runtime / "bin" / version), "-I", "-B", "-m", "venv", "--without-pip", "--copies", str(environment)],
        env=child_environment, check=True, timeout=30,
    )
    target_packages = environment / "lib" / version / "site-packages"
    # 保留当前项目 editable 映射，使测试和覆盖率仍绑定已验证的原源码检出。
    shutil.copytree(source_packages, target_packages, symlinks=False, dirs_exist_ok=True)
    # 新运行环境只含公开工具、依赖和项目映射。测试材料另由 pytest 在私有目录中建立。
    for directory, subdirectories, filenames in os.walk(root, followlinks=False):
        path = Path(directory)
        path.chmod(0o755)
        for name in (*subdirectories, *filenames):
            item = path / name
            metadata = item.lstat()
            if stat.S_ISLNK(metadata.st_mode):
                if item != environment / "lib64" or os.readlink(item) != "lib":
                    raise ValueError("privileged_test_runtime_link_unexpected")
                continue
            if stat.S_ISREG(metadata.st_mode):
                item.chmod(0o755 if metadata.st_mode & 0o111 else 0o644)
    executable = environment / "bin" / version
    subprocess.run(
        [str(executable), "-I", "-B", "-c", "import sys; assert sys.prefix != sys.base_prefix"],
        env=child_environment, check=True, timeout=10,
    )
    return executable


def main() -> int:
    """只准备显式临时根；测试选择、报告和源码身份继续由唯一验证入口负责。"""
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--root", required=True, type=Path)
    args = parser.parse_args()
    executable = prepare_privileged_runtime(args.root)
    print(json.dumps({"python": str(executable), "version": sys.version.split()[0]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
