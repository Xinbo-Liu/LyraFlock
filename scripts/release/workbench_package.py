"""从锁定的 Linux 工具、源码与工作台清单生成单机标准包的文件树。"""

from __future__ import annotations

import csv
import hashlib
import importlib.metadata
import io
import os
import shutil
import subprocess
import tarfile
from collections.abc import Sequence
from pathlib import Path

from agent_contracts.deployment.supply_chain import locked_tool_archive
from agent_contracts.foundation.strict_json import canonical_json_bytes
from agent_contracts.release_identity import APPLICATION_VERSION
from scripts.assets.locked_inputs import read_bytes
from scripts.common.frontend_artifact import materialize_frontend_artifact, read_frontend_artifact
from scripts.release.supply_chain import SUPPLY_CHAIN_LOCK_PATH, load_supply_chain_lock

_LAUNCHER = b"""#!/bin/sh
set -eu
PATH=/usr/bin:/bin
export PATH
cd -P -- "$(dirname -- "$0")"
exec "$PWD/python/bin/python3.12" -IBS "$PWD/entry.py" "$@"
"""
WORKBENCH_GUIDES = (
    "deploy/quickstart.md", "docs/examples/README.md",
    "docs/examples/guide.pdf", "docs/examples/visits.xlsx", "docs/examples/notice.png",
)
_OPERATIONS = (
    "scripts/__init__.py", "scripts/common/__init__.py", "scripts/common/cli_arguments.py",
    "scripts/operations/__init__.py", "scripts/operations/application_schema.py",
    "scripts/operations/edge_security/__init__.py", "scripts/operations/edge_security/local_bind.py",
    "scripts/operations/runtime/__init__.py", "scripts/operations/runtime/application_postgres.py",
    "scripts/operations/runtime/application_postgres_roles.py",
)


def _extract_tools(source: Path, assets: Path, stage: Path) -> Path:
    """只使用锁文件中的原件。先对稳定读取的字节核验，再解包同一份内容。"""
    tools = load_supply_chain_lock(source / SUPPLY_CHAIN_LOCK_PATH)
    for name in ("cpython", "uv", "uv-build", "postgresql"):
        row = locked_tool_archive(tools, name, "linux/amd64")
        filename = row.filename
        raw = read_bytes(assets / "archives" / filename, max_bytes=100 * 1024**2)
        if len(raw) != row.size or hashlib.sha256(raw).hexdigest() != row.sha256:
            raise ValueError(f"锁定原件不匹配 {name}")
        target = stage / name
        target.mkdir()
        if name == "uv-build":
            (target / filename).write_bytes(raw)
            continue
        with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
            archive.extractall(target, filter="data")
    return stage / "uv/uv-x86_64-unknown-linux-gnu/uv"


def _command(cwd: Path, *args: str | Path) -> None:
    """构建完全离线，子进程不继承模型、数据库、代理和包源凭据。"""
    # 仅接受本次构建树内的原件、离线 uv 和刚构建的隔离解释器。
    if (not args or not (
        (args[0] in ("./configure", "make") and cwd.parent.name in ("cpython", "postgresql"))
        or (args[0] == cwd.parent / "uv/uv-x86_64-unknown-linux-gnu/uv"
            and args[1:4] == ("--offline", "--no-config", "--no-cache"))
        or (args[0] == cwd / "payload/python/bin/python3.12" and args[1:3] == ("-IBS", "-c"))
    )):
        raise ValueError("workbench_build_command_invalid")
    env = {key: os.environ[key] for key in ("PATH", "CPATH", "LIBRARY_PATH",
                                                    "BISON_PKGDATADIR", "M4")
           if key in os.environ}
    env.update(HOME=str(cwd), TMPDIR=str(cwd), LANG="C.UTF-8", UV_NO_PROGRESS="1", UV_LINK_MODE="copy",
               UV_PYTHON_DOWNLOADS="never", SOURCE_DATE_EPOCH="0")
    if cwd.name.startswith("Python-"):
        # 模块的诊断位置保留相对源码路径。构建宿主的绝对地址不应进入二进制。
        env["CFLAGS"] = f"-O2 -g0 -ffile-prefix-map={cwd}=/usr/src/python"
    subprocess.run(args, cwd=cwd, env=env, check=True, timeout=1800, stdout=subprocess.DEVNULL)


def _postgres(stage: Path, payload: Path) -> None:
    """编译可移动的 PostgreSQL，采用发行宿主的 OpenSSL 与 zlib，保留上游授权。"""
    tree, = (stage / "postgresql").iterdir()
    source = tree.resolve(strict=True)
    if source != tree or not source.is_dir():
        raise ValueError("postgres_source_invalid")
    _command(tree, "./configure", "--prefix=/opt/lyraflock/postgres", "--without-readline", "--without-icu",
             "--with-ssl=openssl", "--disable-rpath", "--without-llvm")
    _command(tree, "make", "-s", f"-j{min(os.cpu_count() or 1, 10)}")
    _command(tree, "make", "-s", f"DESTDIR={stage / 'install'}", "install")
    installed = stage / "install/opt/lyraflock/postgres"
    target = payload / "postgres"
    (target / "bin").mkdir(parents=True)
    for tool in ("initdb", "postgres", "pg_ctl", "pg_controldata"):
        shutil.copy(installed / "bin" / tool, target / "bin")
    for directory in ("lib", "share"):
        shutil.copytree(installed / directory, target / directory,
                        ignore=shutil.ignore_patterns("*.a", "*.pc", "pgxs", "pkgconfig"))
    shutil.copyfile(source / "COPYRIGHT", target / "COPYRIGHT")


def _interpreter(stage: Path, target: Path) -> Path:
    """用本机内核头文件构建 CPython，缺失任务隔离能力时拒绝出包。"""
    tree, = (stage / "cpython").iterdir()
    if tree.resolve(strict=True) != tree or not tree.is_dir():
        raise ValueError("python_source_invalid")
    _command(tree, "./configure", "--prefix=/opt/lyraflock/python", "--without-ensurepip", "--disable-test-modules")
    _command(tree, "make", "-s", f"-j{min(os.cpu_count() or 1, 10)}")
    _command(tree, "make", "-s", "-j4", f"DESTDIR={stage / 'install'}", "install")
    built = stage / "install/opt/lyraflock/python"
    binary = target / "bin/python3.12"
    binary.parent.mkdir(parents=True)
    shutil.copy(built / "bin/python3.12", binary)
    stdlib = target / "lib/python3.12"
    shutil.copytree(built / "lib/python3.12", stdlib, ignore=shutil.ignore_patterns(
        "site-packages", "__pycache__", "*.pyc", "config-3.12-*", "ensurepip", "idlelib", "tkinter", "turtledemo",
    ))
    # 运行时只需解释器安装配置。编译期 sysconfig 记录含临时构建目录。
    metadata, = stdlib.glob("_sysconfigdata_*.py")
    metadata.write_text(metadata.read_text(encoding="utf-8").replace(str(tree), "/usr/src/python"), encoding="utf-8")
    _command(stage, binary, "-IBS", "-c", (
        "import _ctypes, _hashlib, bz2, fcntl, lzma, os, ssl, zlib;"
        "os.pidfd_open; os.memfd_create; os.MFD_ALLOW_SEALING; fcntl.F_ADD_SEALS"
    ))
    return binary


def _remove_console_scripts(site: Path) -> None:
    """单机包只用模块入口。删除 uv 生成的命令及其依赖构建路径的摘要。"""
    commands = site / "bin"
    if commands.is_symlink():
        raise ValueError("workbench_package_special_file")
    if not commands.is_dir():
        return
    removed = set()
    for script in commands.iterdir():
        script.unlink()
        removed.add(script.relative_to(site).as_posix())
    for record in site.glob("*.dist-info/RECORD"):
        if record.resolve(strict=True) != record:
            raise ValueError("workbench_package_special_file")
        with record.open(encoding="utf-8", newline="") as source:
            rows = list(csv.reader(source))
        retained = [row for row in rows if row[0] not in removed]
        if len(retained) != len(rows):
            with record.open("w", encoding="utf-8", newline="") as target:
                csv.writer(target, lineterminator="\n").writerows(retained)


def _runtime(stage: Path, assets: Path, uv: Path, payload: Path) -> None:
    """依赖只从随版 wheel 安装，应用仅取同一源码快照产生的单个 wheel。"""
    target = payload / "python"
    binary = _interpreter(stage, target)
    site = target / "lib/python3.12/site-packages"
    project = stage / "project"
    requirements = stage / "requirements.txt"
    flags = (uv, "--offline", "--no-config", "--no-cache")
    _command(project, *flags, "export", "--locked", "--no-emit-project", "--no-dev", "--python", binary,
             "--output-file", requirements)
    _command(project, *flags, "build", "--python", binary, "--no-index", "--find-links", stage / "uv-build",
             "--wheel", "--out-dir", stage / "wheel")
    wheel, = (stage / "wheel").glob("lyraflock-*.whl")
    install = (*flags, "pip", "install", "--no-index", "--no-build", "--no-installer-metadata",
               "--target", site, "--python", binary)
    _command(project, *install, "--require-hashes", "--find-links", assets / "wheels", "-r", requirements)
    _command(project, *install, "--no-deps", wheel)
    _remove_console_scripts(site)
    dependencies = sorted(f"{dist.name} {dist.version}" for dist in importlib.metadata.distributions(path=[str(site)]))
    if f"lyraflock {APPLICATION_VERSION}" not in dependencies:
        raise ValueError("wheel_version_mismatch")
    (payload / "DEPENDENCIES.txt").write_text(
        "Bundled components and license locations\n"
        "Python — python/lib/python3.12/LICENSE.txt\nPostgreSQL — postgres/COPYRIGHT\n"
        "Frontend — site/assets/dependency-licenses.txt\n"
        "Getting started — deploy/quickstart.md\n"
        "Python distributions — python/lib/python3.12/site-packages/*.dist-info\n\n"
        + "\n".join(dependencies) + "\n", encoding="utf-8",
    )


def prepare_workbench(
    source: Path, assets: Path, stage: Path, frontend: Path, commit: str, tracked: Sequence[str],
) -> tuple[str, ...]:
    """组装和核对发行内容，不访问开发虚拟环境、运行数据或模型权重。"""
    site = read_frontend_artifact(frontend, expected_source_commit=commit)
    payload = stage / "payload"
    payload.mkdir()
    materialize_frontend_artifact(site, payload / "site")
    if not (payload / "site/assets/dependency-licenses.txt").is_file():
        raise ValueError("workbench_frontend_licenses_missing")
    if not set(WORKBENCH_GUIDES).issubset(tracked):
        raise ValueError("workbench_guide_missing")
    project = stage / "project"
    for name in tracked:
        if name in ("pyproject.toml", "uv.lock", ".python-version", "LICENSE", "PACKAGE.md") or name.startswith("src/"):
            to = project / name
        elif (name in WORKBENCH_GUIDES or name in _OPERATIONS
              or (name.startswith("scripts/operations/workbench/") and name.endswith(".py"))):
            to = payload / ("entry.py" if name.endswith("/entry.py") else name)
        else:
            continue
        to.parent.mkdir(parents=True, exist_ok=True)
        to.write_bytes(read_bytes(source / name, max_bytes=100 * 1024**2))
    (payload / "lyfk").write_bytes(_LAUNCHER)
    (payload / "lyfk").chmod(0o755)
    shutil.copyfile(project / "LICENSE", payload / "LICENSE")
    uv = _extract_tools(source, assets, stage)
    _runtime(stage, assets, uv, payload)
    _postgres(stage, payload)
    files: dict[str, str] = {}
    for path in sorted(payload.rglob("*")):
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            raise ValueError("workbench_package_special_file")
        if path.is_file():
            with path.open("rb") as stream:
                files[path.relative_to(payload).as_posix()] = hashlib.file_digest(stream, "sha256").hexdigest()
    manifest = {"version": APPLICATION_VERSION, "commit": commit, "files": files}
    (payload / "manifest.json").write_bytes(canonical_json_bytes(manifest))
    return ("manifest.json", *files)
