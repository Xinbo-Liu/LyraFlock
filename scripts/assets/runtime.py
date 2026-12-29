"""把已准备的原生工具和缓存限定到一个子进程；不安装业务、不改宿主 PATH。"""

from __future__ import annotations

import hashlib
import io
import os
import platform as host_platform
import shutil
import stat
import subprocess
import tarfile
import tempfile
import zipfile
from collections.abc import Mapping, Sequence
from contextlib import nullcontext
from pathlib import Path, PurePosixPath
from typing import Any, Protocol

from scripts.assets.files import asset_path, read_native_tool_bytes, status_group
from scripts.assets.groups import AssetGroup
from scripts.assets.locked_inputs import AssetPreparationError, read_catalog, safe_relative_path
from scripts.assets.locked_inputs import default_asset_root as default_asset_root
from scripts.common.stable_file_input import StableFileInputError, StableFileReader, consume_stable_regular_file

_NativeToolBindingKey = tuple[str, str, str]
_NativeToolBinding = tuple[Path, Mapping[str, Path]]


def host_target() -> str:
    """只识别已支持的原生平台，不伪装 ARM 或 Windows 为 Linux。

    返回:
        str: 当前受支持宿主的 linux/amd64 或 windows/amd64 标识。
    """
    if host_platform.machine().lower() not in {"amd64", "x86_64"}:
        raise AssetPreparationError("platform_mismatch")
    system = host_platform.system().lower()
    if system not in {"windows", "linux"}:
        raise AssetPreparationError("platform_mismatch")
    return f"{system}/amd64"


def _native_member_key(name: str) -> str:
    """按实际宿主比较原生包成员：Windows 拒绝大小写别名，Linux 保留不同路径。

    参数:
        name（str）表示原归档成员的规范相对路径。
    返回:
        str: 当前宿主用于拒绝重名及核对完整成员库存的路径键。
    """
    return name.casefold() if os.name == "nt" else name


def _member_path(root: Path, name: str, seen: set[str], *, reuse: bool) -> Path:
    """归档成员只使用规范相对路径，拒绝当前宿主上的重名覆盖和重复叶。"""
    name = name.removesuffix("/")
    key = _native_member_key(name)
    if not safe_relative_path(name) or key in seen:
        raise AssetPreparationError("native_archive_path_invalid")
    seen.add(key)
    return asset_path(root, name, create_parent=not reuse)


class _MemberReader(Protocol):
    """归档和原始二进制共同提供的有界字节读取能力。"""

    def read(self, size: int = -1, /) -> bytes:
        """读取至多 size 字节；文件结束时返回空字节。"""
        ...


def _copy_member(reader: _MemberReader, target: Path, mode: int, *, reuse: bool) -> None:
    """完整消费锁定成员；复用时与稳定现存文件逐块比对，不重复计算两套成员摘要。"""

    maximum_bytes = 4 * 1024**3
    expected_mode = 0o755 if mode & 0o111 else 0o644
    if not reuse:
        size = 0
        with target.open("xb") as output:
            while block := reader.read(1024 * 1024):
                size += len(block)
                if size > maximum_bytes:
                    raise AssetPreparationError("native_member_size_exceeded")
                output.write(block)
        if os.name != "nt":
            target.chmod(expected_mode)
        return

    def compare(existing: StableFileReader) -> tuple[bool, bool]:
        """用同一文件句柄比较内容和权限；内容差异仍消费到双方 EOF 以完成稳定性复核。"""

        size = 0
        mismatched = False
        while block := reader.read(1024 * 1024):
            size += len(block)
            if size > maximum_bytes:
                raise AssetPreparationError("native_member_size_exceeded")
            if existing.read(len(block)) != block:
                mismatched = True
        while existing.read(1024 * 1024):
            mismatched = True
        return mismatched, os.name != "posix" or stat.S_IMODE(existing.metadata.st_mode) == expected_mode

    try:
        mismatched, mode_matches = consume_stable_regular_file(
            target,
            max_bytes=maximum_bytes,
            allow_empty=True,
            consumer=compare,
        )
    except StableFileInputError as error:
        raise AssetPreparationError("asset_file_invalid") from error
    if mismatched:
        raise AssetPreparationError("native_member_hash_mismatch")
    if not mode_matches:
        raise AssetPreparationError("native_member_mode_mismatch")


def native_tree(
    group: AssetGroup, asset_root: Path, *, native_format: str = "archive", binary_name: str | None = None,
    executable_paths: Sequence[str] = (),
) -> Path:
    """从锁定原包形成可复用原生目录；每次核对归档成员，不缓存成功结论。

    原始分发包仅允许普通文件及目标在树内的相对符号链接。解包在独占暂存中完成，既有原生树损坏
    时失败，不用覆盖解包隐藏问题。原生目录不进入 GHCR 传输集合。

    参数:
        group（AssetGroup）表示当前平台已锁定的单个原始分发文件。
        asset_root（Path）表示已经准备资产的持久根。
        native_format（str）来自工具声明，只允许归档或原始可执行文件。
        binary_name（str | None）仅在原始可执行文件模式下指定声明中的目标相对路径。
        executable_paths（Sequence[str]）来自该平台的精确入口声明，仅给对应普通成员投影执行位。

    返回:
        Path: 从同一次摘要核验的原始字节形成或复核的原生目录。
    """
    if group.platform != host_target() or len(group.files) != 1:
        raise AssetPreparationError("native_tool_platform_mismatch")
    if native_format not in {"archive", "executable"} or (
        native_format == "executable" and (binary_name is None or not safe_relative_path(binary_name))
    ) or (native_format == "archive" and binary_name is not None):
        raise AssetPreparationError("native_format_invalid")
    if any(not safe_relative_path(path) for path in executable_paths):
        raise AssetPreparationError("native_entrypoints_invalid")
    executable_members = {_native_member_key(path) for path in executable_paths}
    item = group.files[0]
    archive = asset_root / group.relative_root / item.relative_path
    raw = read_native_tool_bytes(archive, item)
    destination = archive.parent / ".native"
    reuse = destination.exists() or destination.is_symlink()
    if reuse and (destination.is_symlink() or not destination.is_dir()):
        raise AssetPreparationError("native_root_invalid")
    with (nullcontext("") if reuse else tempfile.TemporaryDirectory(prefix="native-", dir=archive.parent)) as temporary:
        root = destination if reuse else Path(temporary) / "tree"
        if not reuse:
            root.mkdir()
        seen: set[str] = set()
        links: list[tuple[Path, str]] = []
        if native_format == "executable":
            assert binary_name is not None
            target = _member_path(root, binary_name, seen, reuse=reuse)
            _copy_member(io.BytesIO(raw), target, 0o755, reuse=reuse)
        elif zipfile.is_zipfile(io.BytesIO(raw)):
            with zipfile.ZipFile(io.BytesIO(raw)) as source:
                for member in source.infolist():
                    target = _member_path(root, member.filename, seen, reuse=reuse)
                    mode = member.external_attr >> 16
                    if stat.S_ISLNK(mode):
                        raise AssetPreparationError("native_archive_link_invalid")
                    if member.is_dir():
                        if reuse:
                            if not target.is_dir() or target.is_symlink():
                                raise AssetPreparationError("native_directory_invalid")
                        else:
                            target.mkdir(exist_ok=True)
                    else:
                        with source.open(member) as reader:
                            effective_mode = mode | (
                                0o111 if _native_member_key(member.filename) in executable_members else 0
                            )
                            _copy_member(reader, target, effective_mode, reuse=reuse)
        else:
            with tarfile.open(fileobj=io.BytesIO(raw), mode="r|*") as tar_source:
                for tar_member in tar_source:
                    target = _member_path(root, tar_member.name, seen, reuse=reuse)
                    if tar_member.isdir():
                        if reuse:
                            if not target.is_dir() or target.is_symlink():
                                raise AssetPreparationError("native_directory_invalid")
                        else:
                            target.mkdir(exist_ok=True)
                    elif tar_member.isfile():
                        tar_reader = tar_source.extractfile(tar_member)
                        if tar_reader is None:
                            raise AssetPreparationError("native_archive_invalid")
                        with tar_reader:
                            effective_mode = tar_member.mode | (
                                0o111 if _native_member_key(tar_member.name) in executable_members else 0
                            )
                            _copy_member(tar_reader, target, effective_mode, reuse=reuse)
                    elif tar_member.issym():
                        if (
                            os.name == "nt"
                            or PurePosixPath(tar_member.linkname).is_absolute()
                            or "\\" in tar_member.linkname
                        ):
                            raise AssetPreparationError("native_archive_link_invalid")
                        links.append((target, tar_member.linkname))
                    else:
                        raise AssetPreparationError("native_archive_member_invalid")
        for target, link in links:
            if reuse:
                if not target.is_symlink() or os.readlink(target) != link:
                    raise AssetPreparationError("native_archive_link_mismatch")
            else:
                target.symlink_to(link)
        # 完整链接图的每一步都须留在树内，出根再回入的目标会随发布目录搬移而改变。
        resolved_root = root.resolve()
        for target, link in links:
            current = target.parent
            for part in PurePosixPath(link).parts:
                current /= part
                try:
                    resolved = current.resolve()
                except (OSError, RuntimeError) as error:
                    raise AssetPreparationError("native_archive_link_invalid") from error
                if not resolved.is_relative_to(resolved_root):
                    raise AssetPreparationError("native_archive_link_invalid")
        if reuse:
            expected = set(seen)
            for name in tuple(expected):
                expected.update(parent.as_posix() for parent in PurePosixPath(name).parents if parent.as_posix() != ".")
            actual = {_native_member_key(path.relative_to(root).as_posix()) for path in root.rglob("*")}
            if actual != expected:
                raise AssetPreparationError("native_tree_members_mismatch")
        if not reuse:
            # destination 已存在时不得覆盖；Windows rename 原生拒绝，POSIX 在本归属父目录下复核。
            if destination.exists() or destination.is_symlink():
                raise AssetPreparationError("native_publish_conflict")
            root.rename(destination)
    return destination


def executable(tree: Path, name: str, *, relative_path: str) -> Path:
    """只定位平台声明的入口，允许原包登记的树内链接，不扫描同名脚本或 venv 模板。

    参数:
        tree（Path）表示已经按完整原包核验的原生树。
        name（str）表示声明的命令名称，只用于受控错误分类。
        relative_path（str）表示该平台声明的精确树内路径。

    返回:
        Path: 已解析且仍位于原生树内的普通入口文件。
    """
    target = asset_path(tree, relative_path)
    try:
        resolved = target.resolve(strict=True)
        metadata = resolved.lstat()
    except (OSError, RuntimeError) as error:
        raise AssetPreparationError(f"native_entrypoint_missing:{name}") from error
    if not resolved.is_relative_to(tree.resolve()) or not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
        raise AssetPreparationError(f"native_entrypoint_invalid:{name}")
    if os.name == "posix" and not os.access(resolved, os.X_OK):
        raise AssetPreparationError(f"native_entrypoint_not_executable:{name}")
    return resolved


def native_tool(
    group: AssetGroup, asset_root: Path, spec: Mapping[str, object],
) -> tuple[Path, dict[str, Path]]:
    """沿唯一平台声明消费原包并返回实际入口，不以路径长度或搜索顺序选择程序。

    参数:
        group（AssetGroup）表示由原供应链锁派生的工具组。
        asset_root（Path）表示调用者已准备的资产根。
        spec（Mapping[str, object]）表示当前 catalog 中该工具的用途、格式和平台入口声明。

    返回:
        tuple[Path, dict[str, Path]]: 已核原生树与按命令名登记的精确入口。
    """
    platforms = spec.get("entrypoints")
    selected = platforms.get(group.platform) if isinstance(platforms, Mapping) else None
    if not isinstance(selected, Mapping) or not selected or len(group.files) != 1:
        raise AssetPreparationError("native_entrypoints_invalid")
    paths: dict[str, str] = {}
    for name, template in selected.items():
        if not isinstance(name, str) or not safe_relative_path(name) or "/" in name or not isinstance(template, str):
            raise AssetPreparationError("native_entrypoints_invalid")
        relative = template
        if "{archive_stem}" in relative:
            filename = group.files[0].relative_path
            suffix = next((value for value in (".tar.gz", ".tar.xz", ".tgz", ".zip") if filename.endswith(value)), None)
            if suffix is None:
                raise AssetPreparationError("native_archive_name_invalid")
            relative = relative.replace("{archive_stem}", filename.removesuffix(suffix))
        if "{" in relative or "}" in relative or not safe_relative_path(relative):
            raise AssetPreparationError("native_entrypoints_invalid")
        paths[name] = relative
    if len({name.casefold() for name in paths}) != len(paths):
        raise AssetPreparationError("native_entrypoints_invalid")
    native_format = spec.get("native_format", "archive")
    if not isinstance(native_format, str) or (native_format == "executable" and len(paths) != 1):
        raise AssetPreparationError("native_format_invalid")
    tree = native_tree(
        group, asset_root, native_format=native_format,
        binary_name=next(iter(paths.values())) if native_format == "executable" else None,
        executable_paths=tuple(paths.values()),
    )
    return tree, {name: executable(tree, name, relative_path=relative) for name, relative in paths.items()}


def child_environment(source_root: Path, asset_root: Path, groups: Sequence[AssetGroup]) -> dict[str, str]:
    """独立调用时先重新核验全部选中组，再构造严格离线的子进程环境。

    参数:
        source_root（Path）表示持有原依赖锁及选择声明的源码根。
        asset_root（Path）表示本机持久资产根，不含业务数据。
        groups（Sequence[AssetGroup]）表示本次明确选中的资产组，不展开无关模块。

    返回:
        dict[str, str]: 固定本次工具和离线缓存、移除资产凭据的子进程环境。
    """

    for group in groups:
        if any(item.status != "ready" for item in status_group(group, asset_root=asset_root)):
            raise AssetPreparationError(f"asset_group_not_ready:{group.module}")
    return _child_environment_from_verified_groups(source_root, asset_root, groups)


def _child_environment_from_verified_groups(
    source_root: Path,
    asset_root: Path,
    groups: Sequence[AssetGroup],
    *,
    verified_native_tools: Mapping[_NativeToolBindingKey, _NativeToolBinding] | None = None,
    catalog: Mapping[str, Any] | None = None,
) -> dict[str, str]:
    """从同进程已核资产构造子进程环境；原生工具可复用本次精确身份的验真绑定。

    本模块投影的工具与缓存变量先清除旧值，再按当前选择填入。
    verified_native_tools 只由资产 CLI 在同一调用中提供，键包含平台、模块与 input_id。
    独立 child_environment 不传该映射，仍先 status_group 并重新执行 native_tool。
    npm 启动入口按所选 Node 的绝对路径分别保存；复用时核对稳定字节和执行模式。
    同一 npm 原包可供多个工具选择共用。
    """

    import json

    if catalog is None:
        catalog = read_catalog(source_root)
    environment = os.environ.copy()
    for name in (
        "LYRAFLOCK_ASSET_TOKEN", "GH_TOKEN", "GITHUB_TOKEN", "PYTHONHOME", "UV_INDEX", "UV_DEFAULT_INDEX",
        "UV_FIND_LINKS", "PIP_FIND_LINKS", "LYRAFLOCK_ASSET_NPM_CACHES", "UV_PYTHON",
    ):
        environment.pop(name, None)
    # npm 会规范化环境配置名，先清除同义键，避免插入顺序覆盖本次选择。
    for name in tuple(environment):
        if name.lower().startswith("npm_config_") and name[len("npm_config_"):].lower().replace("_", "-") in {
            "cache", "offline", "fetch-retries",
        }:
            environment.pop(name)
    environment.update(
        {
            "UV_OFFLINE": "true",
            "UV_NO_INDEX": "true",
            "UV_PYTHON_DOWNLOADS": "never",
            "PIP_NO_INDEX": "1",
            "PIP_DISABLE_PIP_VERSION_CHECK": "1",
            "NPM_CONFIG_OFFLINE": "true",
            "NPM_CONFIG_FETCH_RETRIES": "0",
            "HF_HUB_OFFLINE": "1",
            "TRANSFORMERS_OFFLINE": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    paths: list[str] = []
    python_roots: list[str] = []
    frontend_roots: dict[str, str] = {}
    tools: dict[str, tuple[Path, dict[str, Path]]] = {}
    for group in groups:
        spec = catalog["modules"].get(group.module, {})
        root = asset_root / group.relative_root
        if spec.get("kind") in {"python", "build-backend"}:
            python_roots.append(str(root))
        elif spec.get("kind") == "npm":
            frontend_roots[str((source_root / spec["lock"]).parent)] = str(root / "npm-cache")
        elif spec.get("kind") in {"tool", "buildx"}:
            identity = (group.platform, group.module, group.input_id)
            binding = verified_native_tools.get(identity) if verified_native_tools is not None else None
            if binding is None:
                tree, entries = native_tool(group, asset_root, spec)
            else:
                tree, verified_entries = binding
                entries = dict(verified_entries)
            tools[str(spec["tool"])] = tree, entries
            for name, selected in entries.items():
                if spec["tool"] == "npm":
                    continue
                paths.append(str(selected.parent))
                if name == "python":
                    environment["UV_PYTHON"] = str(selected)
    if python_roots:
        # uv 的原生列表以逗号分隔，pip 使用空白；file URI 编码保护目录中的逗号和空格。
        wheelhouse_uris = tuple(Path(path).as_uri() for path in python_roots)
        environment["UV_FIND_LINKS"] = ",".join(wheelhouse_uris)
        environment["PIP_FIND_LINKS"] = " ".join(wheelhouse_uris)
    if frontend_roots:
        environment["LYRAFLOCK_ASSET_NPM_CACHES"] = json.dumps(frontend_roots, ensure_ascii=False)
        if len(frontend_roots) == 1:
            environment["NPM_CONFIG_CACHE"] = next(iter(frontend_roots.values()))
    if "npm" in tools:
        if "node" not in tools:
            raise AssetPreparationError("native_node_required")
        node = tools["node"][1]["node"]
        # Windows 的批处理启动仍受路径长度限制；入口置于资产根，身份同时绑定 npm 与 Node。
        shim_identity = hashlib.sha256(os.fsencode(tools["npm"][0]) + b"\0" + os.fsencode(node)).hexdigest()
        shim_root = asset_path(asset_root, f".bin/npm/{shim_identity}/entry", create_parent=True).parent
        for name, entry in tools["npm"][1].items():
            if os.name == "nt":
                content = f'@"{node}" "{entry}" %*\r\n'
                target = shim_root / f"{name}.cmd"
            else:
                import shlex

                content = f'#!/bin/sh\nexec {shlex.quote(str(node))} {shlex.quote(str(entry))} "$@"\n'
                target = shim_root / name
            if target.exists() or target.is_symlink():
                expected = content.encode("utf-8")

                def matches_shim(reader: StableFileReader, *, expected: bytes = expected) -> bool:
                    """在同一次稳定消费中比较启动字节与执行模式；返回后由读取边界复核文件身份。"""
                    actual = bytearray()
                    while block := reader.read(len(expected)):
                        actual.extend(block)
                    return actual == expected and (
                        os.name != "posix" or stat.S_IMODE(reader.metadata.st_mode) == 0o755
                    )

                try:
                    matches = consume_stable_regular_file(
                        target, max_bytes=len(expected), allow_empty=False, consumer=matches_shim,
                    )
                except StableFileInputError as error:
                    raise AssetPreparationError("asset_file_invalid") from error
                if not matches:
                    raise AssetPreparationError("native_npm_shim_mismatch")
            else:
                with target.open("x", encoding="utf-8", newline="") as writer:
                    writer.write(content)
                if os.name != "nt":
                    target.chmod(0o755)
        paths.insert(0, str(shim_root))
    environment["PATH"] = os.pathsep.join(dict.fromkeys([*paths, environment.get("PATH", "")]))
    return environment


def execute(command: Sequence[str], environment: dict[str, str], *, cwd: Path) -> int:
    """实际执行指定命令并返回其退出码，不同步依赖，也不复用历史测试结果。

    参数:
        command（Sequence[str]）表示用户明确指定、必须实际执行的命令及参数。
        environment（dict[str, str]）表示仅为当前子进程构造的工具路径和离线缓存环境。
        cwd（Path）表示本次子进程的工作目录。

    返回:
        int: 当前实际执行命令的退出码。
    """
    if not command:
        raise AssetPreparationError("command_required")
    selected = shutil.which(command[0], path=environment["PATH"])
    if selected is None:
        raise AssetPreparationError("command_unavailable")
    # 只按本次资产绑定识别 Python，不猜测文件名；-I/-E 不得绕开启动前的禁写约束。
    python_binding = environment.get("UV_PYTHON")
    python_flags = ("-B",) if python_binding and os.path.samefile(selected, python_binding) else ()
    arguments = [selected, *python_flags, *command[1:]]
    return subprocess.run(arguments, env=environment, cwd=cwd, check=False).returncode
