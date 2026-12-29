"""在镜像构建期只读验证正式 distribution 与角色 ``scripts`` 源码闭包。"""

from __future__ import annotations

import argparse
import base64
import errno
import hashlib
import importlib.metadata
import json
import os
import re
import stat
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Final

from agent_contracts.deployment.runtime_modules import (
    RUNTIME_MODULE_CONTRACT_VERSION,
    RUNTIME_SCRIPTS_DIRECTORY_MODE,
    RUNTIME_SCRIPTS_FILE_MODE,
    is_canonical_runtime_module_name,
    parse_runtime_module_contract_document,
)

_MANIFEST_MAX_BYTES: Final[int] = 4 * 1024 * 1024
_SHA256_PATTERN: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{64}")
if not __package__:
    raise RuntimeError("runtime source verifier 必须作为 package module 加载")
_DISTRIBUTION_ANCHOR_IMPORT: Final[str] = __package__.partition(".")[0]


class RuntimeSourceVerificationError(RuntimeError):
    """表示正式 distribution 或角色源码闭包与冻结清单不一致。"""


@dataclass(frozen=True, slots=True)
class RuntimeSourceManifestFile:
    """保存角色源码根内一个普通文件的相对路径与摘要。"""

    path: PurePosixPath
    sha256: str


@dataclass(frozen=True, slots=True)
class RuntimeSourceManifest:
    """保存严格解析后的角色源码闭包清单。"""

    version: int
    staging_modules: tuple[str, ...]
    files: tuple[RuntimeSourceManifestFile, ...]


def _strict_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """构造拒绝重复键的 JSON object。"""

    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise RuntimeSourceVerificationError("runtime source manifest 包含重复键")
        result[key] = value
    return result


def _is_link_or_reparse(path: Path, metadata: os.stat_result) -> bool:
    """判断路径是否为符号链接或 Windows reparse point。"""

    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    attributes = getattr(metadata, "st_file_attributes", 0)
    return path.is_symlink() or bool(reparse_flag and attributes & reparse_flag)


def _read_bounded_regular_file(path: Path, *, maximum_bytes: int) -> bytes:
    """从无链接普通文件读取受限字节，避免按路径跟随替换目标。"""

    try:
        metadata = path.lstat()
        if (
            not stat.S_ISREG(metadata.st_mode)
            or _is_link_or_reparse(path, metadata)
            or metadata.st_size > maximum_bytes
        ):
            raise RuntimeSourceVerificationError("runtime verifier 输入必须是受限普通文件")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags)
        with os.fdopen(descriptor, "rb", closefd=True) as stream:
            opened = os.fstat(stream.fileno())
            if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(metadata, opened):
                raise RuntimeSourceVerificationError("runtime verifier 输入身份在读取前漂移")
            content = stream.read(maximum_bytes + 1)
    except RuntimeSourceVerificationError:
        raise
    except OSError as exc:
        raise RuntimeSourceVerificationError("无法读取 runtime verifier 输入") from exc
    if len(content) > maximum_bytes:
        raise RuntimeSourceVerificationError("runtime verifier 输入超过大小上限")
    return content


def load_runtime_source_manifest(path: Path) -> RuntimeSourceManifest:
    """严格读取 stager 生成的角色源码闭包清单。

    参数:
        path（Path）表示绝对 manifest 路径。

    返回:
        RuntimeSourceManifest: 版本、staging 根和文件摘要均已闭合的清单。

    异常:
        RuntimeSourceVerificationError: 路径、JSON、字段或文件条目非法时抛出。
    """

    if not path.is_absolute():
        raise RuntimeSourceVerificationError("runtime source manifest 必须使用绝对路径")
    try:
        text = _read_bounded_regular_file(path, maximum_bytes=_MANIFEST_MAX_BYTES).decode("utf-8")
        payload: object = json.loads(
            text,
            object_pairs_hook=_strict_object,
            parse_constant=lambda value: (_ for _ in ()).throw(
                RuntimeSourceVerificationError(
                    f"runtime source manifest 包含非标准常量: {value}"
                )
            ),
        )
    except UnicodeError as exc:
        raise RuntimeSourceVerificationError("runtime source manifest 不是 UTF-8") from exc
    except json.JSONDecodeError as exc:
        raise RuntimeSourceVerificationError("runtime source manifest 不是合法 JSON") from exc
    if not isinstance(payload, Mapping) or set(payload) != {
        "version",
        "staging_modules",
        "files",
    }:
        raise RuntimeSourceVerificationError("runtime source manifest 字段闭集非法")
    version = payload["version"]
    if type(version) is not int or version != RUNTIME_MODULE_CONTRACT_VERSION:
        raise RuntimeSourceVerificationError("runtime source manifest 版本非法")
    try:
        module_contract = parse_runtime_module_contract_document(
            {"version": version, "entry_modules": payload["staging_modules"]}
        )
    except ValueError as exc:
        raise RuntimeSourceVerificationError("runtime source manifest staging 模块非法") from exc
    raw_files = payload["files"]
    if not isinstance(raw_files, list) or not raw_files:
        raise RuntimeSourceVerificationError("runtime source manifest 文件闭集必须非空")
    files: list[RuntimeSourceManifestFile] = []
    for raw_file in raw_files:
        if not isinstance(raw_file, Mapping) or set(raw_file) != {"path", "sha256"}:
            raise RuntimeSourceVerificationError("runtime source manifest 文件字段非法")
        raw_path = raw_file["path"]
        digest = raw_file["sha256"]
        if not isinstance(raw_path, str) or not isinstance(digest, str):
            raise RuntimeSourceVerificationError("runtime source manifest 文件值非法")
        relative = PurePosixPath(raw_path)
        if (
            not relative.parts
            or relative.is_absolute()
            or relative.as_posix() != raw_path
            or relative.suffix != ".py"
            or any(part in {"", ".", ".."} for part in relative.parts)
            or any(marker in raw_path for marker in ("$", "*", "?", "[", "]", "\\"))
            or _SHA256_PATTERN.fullmatch(digest) is None
        ):
            raise RuntimeSourceVerificationError("runtime source manifest 文件路径或摘要非法")
        files.append(RuntimeSourceManifestFile(relative, digest))
    paths = tuple(item.path.as_posix() for item in files)
    if paths != tuple(sorted(paths)) or len(paths) != len(set(paths)):
        raise RuntimeSourceVerificationError("runtime source manifest 文件必须排序且唯一")
    return RuntimeSourceManifest(
        version=version,
        staging_modules=module_contract.entry_modules,
        files=tuple(files),
    )


def _runtime_entry_metadata_matches(
    metadata: os.stat_result,
    *,
    directory: bool,
    expected_uid: int,
    expected_gid: int,
) -> bool:
    """判断一个运行文件面项目是否符合容器所有权与模式合同。"""

    expected_mode = (
        RUNTIME_SCRIPTS_DIRECTORY_MODE
        if directory
        else RUNTIME_SCRIPTS_FILE_MODE
    )
    return (
        metadata.st_uid == expected_uid
        and metadata.st_gid == expected_gid
        and stat.S_IMODE(metadata.st_mode) == expected_mode
    )


def _walk_regular_files(
    root: Path,
    *,
    runtime_owner: tuple[int, int] | None = None,
) -> dict[PurePosixPath, Path]:
    """递归枚举无链接目录中的普通文件闭集，并可验证容器 scripts 元数据。"""

    if not root.is_absolute():
        raise RuntimeSourceVerificationError("runtime verifier 源码根必须使用绝对路径")
    try:
        root_metadata = root.lstat()
    except OSError as exc:
        raise RuntimeSourceVerificationError("runtime verifier 源码根不存在") from exc
    if not stat.S_ISDIR(root_metadata.st_mode) or _is_link_or_reparse(root, root_metadata):
        raise RuntimeSourceVerificationError("runtime verifier 源码根必须是无链接目录")
    if runtime_owner is not None and not _runtime_entry_metadata_matches(
        root_metadata,
        directory=True,
        expected_uid=runtime_owner[0],
        expected_gid=runtime_owner[1],
    ):
        raise RuntimeSourceVerificationError("runtime scripts 根所有权或模式非法")
    files: dict[PurePosixPath, Path] = {}

    def visit(directory: Path, relative_directory: PurePosixPath) -> None:
        """按名称顺序遍历一个已经验证的目录。"""

        try:
            with os.scandir(directory) as iterator:
                entries = sorted(iterator, key=lambda entry: entry.name)
        except OSError as exc:
            raise RuntimeSourceVerificationError("无法枚举 runtime verifier 源码根") from exc
        for entry in entries:
            path = Path(entry.path)
            try:
                metadata = entry.stat(follow_symlinks=False)
            except OSError as exc:
                raise RuntimeSourceVerificationError("无法读取 runtime verifier 文件身份") from exc
            if _is_link_or_reparse(path, metadata):
                raise RuntimeSourceVerificationError("runtime verifier 源码闭集不得包含链接")
            relative = relative_directory / entry.name
            if stat.S_ISDIR(metadata.st_mode):
                if runtime_owner is not None and not _runtime_entry_metadata_matches(
                    metadata,
                    directory=True,
                    expected_uid=runtime_owner[0],
                    expected_gid=runtime_owner[1],
                ):
                    raise RuntimeSourceVerificationError(
                        "runtime scripts 目录所有权或模式非法"
                    )
                visit(path, relative)
            elif stat.S_ISREG(metadata.st_mode):
                if runtime_owner is not None and not _runtime_entry_metadata_matches(
                    metadata,
                    directory=False,
                    expected_uid=runtime_owner[0],
                    expected_gid=runtime_owner[1],
                ):
                    raise RuntimeSourceVerificationError(
                        "runtime scripts 文件所有权或模式非法"
                    )
                files[relative] = path
            else:
                raise RuntimeSourceVerificationError("runtime verifier 源码闭集只能包含普通文件")

    visit(root, PurePosixPath())
    return files


def _sha256_regular_file(path: Path) -> bytes:
    """从无链接普通文件描述符计算 SHA-256，返回原始摘要字节。"""

    try:
        metadata = path.lstat()
        if not stat.S_ISREG(metadata.st_mode) or _is_link_or_reparse(path, metadata):
            raise RuntimeSourceVerificationError("runtime verifier 摘要目标不是普通文件")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags)
        digest = hashlib.sha256()
        with os.fdopen(descriptor, "rb", closefd=True) as stream:
            opened = os.fstat(stream.fileno())
            if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(metadata, opened):
                raise RuntimeSourceVerificationError("runtime verifier 摘要目标身份漂移")
            while block := stream.read(1024 * 1024):
                digest.update(block)
    except RuntimeSourceVerificationError:
        raise
    except OSError as exc:
        raise RuntimeSourceVerificationError("无法计算 runtime verifier 文件摘要") from exc
    return digest.digest()


def verify_runtime_source_tree(
    source_root: Path,
    manifest_path: Path,
) -> RuntimeSourceManifest:
    """验证角色 ``scripts`` 普通文件闭集与 stager 摘要。

    参数:
        source_root（Path）表示镜像内绝对 ``scripts`` 根。
        manifest_path（Path）表示同一角色的绝对 stager manifest 路径。

    返回:
        RuntimeSourceManifest: 完整闭集和所有摘要一致时返回已解析清单。

    异常:
        RuntimeSourceVerificationError: 路径、文件类型、闭集或摘要漂移时抛出。
    """

    manifest = load_runtime_source_manifest(manifest_path)
    runtime_owner = (
        (os.geteuid(), os.getegid())
        if os.name == "posix"
        else None
    )
    actual_files = _walk_regular_files(
        source_root,
        runtime_owner=runtime_owner,
    )
    expected_files = {item.path: item for item in manifest.files}
    if set(actual_files) != set(expected_files):
        raise RuntimeSourceVerificationError("runtime scripts 普通文件闭集与 manifest 不一致")
    for relative, item in expected_files.items():
        if _sha256_regular_file(actual_files[relative]).hex() != item.sha256:
            raise RuntimeSourceVerificationError("runtime scripts 文件摘要与 manifest 不一致")
    return manifest


def _runtime_module_source_candidates(module: str) -> tuple[PurePosixPath, PurePosixPath]:
    """把规范 ``scripts.*`` 模块投影为文件模块或 package initializer 两种候选。"""

    if not is_canonical_runtime_module_name(module):
        raise RuntimeSourceVerificationError("runtime staging 模块引用非法")
    relative = PurePosixPath(*module.split(".")[1:])
    return relative.with_suffix(".py"), relative / "__init__.py"


def _application_relative_path(path: Path, *, application_root: Path) -> Path:
    """把宿主派生的绝对应用文件投影为 ``/app`` 内规范相对路径。"""

    if not path.is_absolute():
        raise RuntimeSourceVerificationError("runtime 应用文件投影必须使用绝对路径")
    try:
        relative = path.relative_to(application_root)
    except ValueError as exc:
        raise RuntimeSourceVerificationError("runtime 应用文件投影逃逸应用根") from exc
    if (
        not relative.parts
        or any(part in {"", ".", ".."} for part in relative.parts)
        or relative.parts[0] in {".venv", "scripts"}
    ):
        raise RuntimeSourceVerificationError("runtime 应用文件投影与受管目录重叠")
    return relative


def _application_parent_directories(paths: Sequence[Path]) -> set[Path]:
    """从必需文件唯一派生其应用根内的目录闭集。"""

    parents: set[Path] = set()
    for path in paths:
        parent = path.parent
        while parent != Path("."):
            parents.add(parent)
            parent = parent.parent
    return parents


def _walk_application_side_files(
    application_root: Path,
    *,
    expected_uid: int,
    expected_gid: int,
) -> tuple[dict[Path, Path], set[Path]]:
    """枚举 ``.venv`` 与 ``scripts`` 之外的真实普通文件和目录闭集及元数据。"""

    try:
        root_metadata = application_root.lstat()
    except OSError as exc:
        raise RuntimeSourceVerificationError("runtime 应用根不可读取") from exc
    if (
        not stat.S_ISDIR(root_metadata.st_mode)
        or _is_link_or_reparse(application_root, root_metadata)
    ):
        raise RuntimeSourceVerificationError("runtime 应用根必须是真实目录")

    files: dict[Path, Path] = {}
    directories: set[Path] = set()
    managed_directories: set[str] = set()
    pending = [application_root]
    while pending:
        directory = pending.pop()
        try:
            entries = tuple(sorted(directory.iterdir(), key=lambda item: item.name))
        except OSError as exc:
            raise RuntimeSourceVerificationError("runtime 应用文件面不可稳定枚举") from exc
        for path in entries:
            relative = path.relative_to(application_root)
            try:
                metadata = path.lstat()
            except OSError as exc:
                raise RuntimeSourceVerificationError("runtime 应用文件面读取失败") from exc
            if _is_link_or_reparse(path, metadata):
                raise RuntimeSourceVerificationError("runtime 应用文件面包含链接或 reparse point")
            if len(relative.parts) == 1 and relative.name in {".venv", "scripts"}:
                if not stat.S_ISDIR(metadata.st_mode):
                    raise RuntimeSourceVerificationError("runtime 受管根必须是真实目录")
                managed_directories.add(relative.name)
                continue
            if stat.S_ISDIR(metadata.st_mode):
                if not _runtime_entry_metadata_matches(
                    metadata,
                    directory=True,
                    expected_uid=expected_uid,
                    expected_gid=expected_gid,
                ):
                    raise RuntimeSourceVerificationError(
                        "runtime 应用目录所有权或模式非法"
                    )
                directories.add(relative)
                pending.append(path)
            elif stat.S_ISREG(metadata.st_mode):
                files[relative] = path
            else:
                raise RuntimeSourceVerificationError("runtime 应用文件面包含特殊文件")
    if managed_directories != {".venv", "scripts"}:
        raise RuntimeSourceVerificationError("runtime 应用根缺少 wheel 或 scripts 受管目录")
    return files, directories


def _verify_application_file_surface(
    source_root: Path,
    *,
    required_application_files: Sequence[Path],
    excluded_application_files: Sequence[Path],
    expected_uid: int,
    expected_gid: int,
) -> None:
    """验证角色侧文件、sibling 负面路径及 ``/app`` 非 wheel 文件闭集。"""

    if not source_root.is_absolute() or source_root.name != "scripts":
        raise RuntimeSourceVerificationError("runtime scripts 根必须是绝对应用子目录")
    application_root = source_root.parent
    required = tuple(
        _application_relative_path(path, application_root=application_root)
        for path in required_application_files
    )
    excluded = tuple(
        _application_relative_path(path, application_root=application_root)
        for path in excluded_application_files
    )
    if (
        len(required) != len(set(required))
        or len(excluded) != len(set(excluded))
        or set(required) & set(excluded)
    ):
        raise RuntimeSourceVerificationError("runtime 角色应用文件投影非法")

    actual_files, actual_directories = _walk_application_side_files(
        application_root,
        expected_uid=expected_uid,
        expected_gid=expected_gid,
    )
    for relative in excluded:
        if relative in actual_files or relative in actual_directories:
            raise RuntimeSourceVerificationError("角色镜像包含 sibling 专属应用路径")
    if set(actual_files) != set(required) or actual_directories != _application_parent_directories(required):
        raise RuntimeSourceVerificationError("runtime 应用文件闭集与角色投影不一致")
    for relative, path in actual_files.items():
        metadata = path.lstat()
        if (
            relative not in required
            or not stat.S_ISREG(metadata.st_mode)
            or _is_link_or_reparse(path, metadata)
            or not _runtime_entry_metadata_matches(
                metadata,
                directory=False,
                expected_uid=expected_uid,
                expected_gid=expected_gid,
            )
        ):
            raise RuntimeSourceVerificationError("runtime 必需应用文件所有权或模式非法")


def verify_runtime_container_filesystem(
    source_root: Path,
    *,
    expected_package_roots: Sequence[str],
    staging_modules: Sequence[str],
    excluded_staging_modules: Sequence[str],
    required_application_files: Sequence[Path],
    excluded_application_files: Sequence[Path],
    expected_uid: int,
    expected_gid: int,
) -> tuple[str, ...]:
    """验证真实运行容器中的 wheel、角色源码、sibling 隔离及 POSIX 元数据。

    参数:
        source_root（Path）表示容器内绝对 ``scripts`` 源码根，也是应用根文件面校验的锚点。
        expected_package_roots（Sequence[str]）表示 repository-layout 派生且排序去重的正式 import 根。
        staging_modules（Sequence[str]）表示当前角色必须唯一落入 ``scripts`` 闭包的规范模块集合。
        excluded_staging_modules（Sequence[str]）表示 sibling 角色专属且当前闭包不得包含的模块集合。
        required_application_files（Sequence[Path]）表示当前角色必须保留的绝对应用侧文件闭集。
        excluded_application_files（Sequence[Path]）表示 sibling 角色专属且应用根不得出现的绝对路径。
        expected_uid（int）表示容器运行用户及受管文件应具有的 POSIX UID。
        expected_gid（int）表示容器运行组及受管文件应具有的 POSIX GID。

    返回:
        tuple[str, ...]: 依次包含已验证的正式包根和当前角色 staging 模块，供后续只读 smoke 导入。

    异常:
        RuntimeSourceVerificationError: 平台、身份、distribution、角色闭包、路径隔离或文件元数据漂移时抛出。

    安全:
        参数均由宿主合同和中央验收命令派生；本函数不读取 Docker 标签或宿主路径，也不执行
        staging 模块。
    """

    if (
        os.name != "posix"
        or type(expected_uid) is not int
        or expected_uid < 0
        or type(expected_gid) is not int
        or expected_gid < 0
    ):
        raise RuntimeSourceVerificationError("runtime 容器身份必须是 POSIX 数值 UID/GID")
    expected_roots = tuple(expected_package_roots)
    if (
        not expected_roots
        or expected_roots != tuple(sorted(set(expected_roots)))
        or any(not root.isidentifier() for root in expected_roots)
    ):
        raise RuntimeSourceVerificationError("repository-layout 正式包根投影非法")
    staging = tuple(staging_modules)
    excluded = tuple(excluded_staging_modules)
    if (
        not staging
        or len(staging) != len(set(staging))
        or len(excluded) != len(set(excluded))
        or set(staging) & set(excluded)
    ):
        raise RuntimeSourceVerificationError("runtime staging 与 sibling 排除投影非法")
    for module in (*staging, *excluded):
        if not is_canonical_runtime_module_name(module):
            raise RuntimeSourceVerificationError("runtime staging 模块引用非法")

    package_roots = verify_installed_project_distribution()
    if package_roots != expected_roots:
        raise RuntimeSourceVerificationError("正式 distribution 根与 repository-layout 不一致")
    actual_files = _walk_regular_files(
        source_root,
        runtime_owner=(expected_uid, expected_gid),
    )
    for module in staging:
        candidates = _runtime_module_source_candidates(module)
        if sum(candidate in actual_files for candidate in candidates) != 1:
            raise RuntimeSourceVerificationError("runtime staging 根源码身份不唯一")
    for module in excluded:
        if any(candidate in actual_files for candidate in _runtime_module_source_candidates(module)):
            raise RuntimeSourceVerificationError("角色镜像包含 sibling 专属 staging 根")
    _verify_application_file_surface(
        source_root,
        required_application_files=required_application_files,
        excluded_application_files=excluded_application_files,
        expected_uid=expected_uid,
        expected_gid=expected_gid,
    )
    return (*package_roots, *staging)


def verify_read_only_runtime_root(source_root: Path) -> None:
    """证明真实容器根挂载为只读，且角色拥有的 scripts 根也无法创建文件。

    参数:
        source_root（Path）表示用于尝试创建探针文件的容器内绝对 ``scripts`` 根。

    异常:
        RuntimeSourceVerificationError: 非 POSIX 输入、根挂载证据不唯一或写入拒绝并非 ``EROFS`` 时抛出。

    副作用:
        尝试以排他方式创建固定探针；只读挂载应在创建前拒绝，意外成功时会先删除探针再失败。
    """

    if os.name != "posix" or not source_root.is_absolute():
        raise RuntimeSourceVerificationError("只读 rootfs 验收只支持绝对 POSIX 源码根")
    try:
        mount_lines = Path("/proc/self/mountinfo").read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as exc:
        raise RuntimeSourceVerificationError("无法读取容器根挂载证据") from exc
    root_options = [
        fields[5].split(",")
        for line in mount_lines
        if len(fields := line.split()) >= 6 and fields[4] == "/"
    ]
    if len(root_options) != 1 or "ro" not in root_options[0]:
        raise RuntimeSourceVerificationError("容器根挂载不是唯一只读挂载")

    probe_path = source_root / ".lyraflock-runtime-write-probe"
    descriptor: int | None = None
    try:
        descriptor = os.open(
            probe_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            RUNTIME_SCRIPTS_FILE_MODE,
        )
    except OSError as exc:
        if exc.errno != errno.EROFS:
            raise RuntimeSourceVerificationError("应用根写入失败并非只读文件系统拒绝") from exc
    else:
        os.close(descriptor)
        descriptor = None
        probe_path.unlink()
        raise RuntimeSourceVerificationError("只读 rootfs 验收意外写入成功")
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _canonical_distribution_path(value: object) -> PurePosixPath:
    """把 RECORD 路径约束为规范相对路径，允许安装器生成的前导父级段。"""

    text = str(value)
    path = PurePosixPath(text)
    leading_parent_count = 0
    for part in path.parts:
        if part != "..":
            break
        leading_parent_count += 1
    if (
        not path.parts
        or path.is_absolute()
        or path.as_posix() != text
        or leading_parent_count == len(path.parts)
        or any(part in {"", "."} for part in path.parts)
        or ".." in path.parts[leading_parent_count:]
        or any(marker in text for marker in ("$", "*", "?", "[", "]", "\\"))
    ):
        raise RuntimeSourceVerificationError("distribution RECORD 包含越界或动态路径")
    return path


def _distribution_record_location(
    distribution: importlib.metadata.Distribution,
    raw_file: importlib.metadata.PackagePath,
    record_path: PurePosixPath,
    *,
    site_root: Path,
    script_root: Path,
    console_script_names: frozenset[str],
) -> tuple[Path, PurePosixPath | None]:
    """把 RECORD 条目绑定到 site-packages 或当前解释器的精确脚本目录。"""

    located = Path(os.path.abspath(_distribution_filesystem_path(distribution.locate_file(raw_file))))
    try:
        relative = located.relative_to(site_root)
    except ValueError:
        relative = None
    if relative is not None:
        canonical_relative = PurePosixPath(relative.as_posix())
        if ".." in record_path.parts or canonical_relative != record_path:
            raise RuntimeSourceVerificationError("distribution RECORD 包含越界或动态路径")
        return located, canonical_relative

    try:
        script_relative = located.relative_to(script_root)
    except ValueError as exc:
        raise RuntimeSourceVerificationError("distribution RECORD 包含越界或动态路径") from exc
    allowed_file_names = console_script_names | frozenset(
        f"{name}.exe" for name in console_script_names
    )
    parent_prefix = record_path.parts[:-2]
    if (
        len(script_relative.parts) != 1
        or not parent_prefix
        or any(part != ".." for part in parent_prefix)
        or record_path.parts[-2] != script_root.name
        or record_path.parts[-1] != script_relative.name
        or script_relative.name not in allowed_file_names
    ):
        raise RuntimeSourceVerificationError("distribution RECORD 包含越界或动态路径")
    return located, None


def _distribution_filesystem_path(value: object) -> Path:
    """把 metadata backend 的抽象路径收窄为 verifier 可审计的本地字符串路径。

    参数:
        value（object）表示 ``importlib.metadata`` 返回的定位结果或其他待验证路径对象。

    返回:
        Path: 仅由字符串或返回字符串的 ``os.PathLike`` 构造的本地文件系统路径。

    异常:
        RuntimeSourceVerificationError: 输入不具备本地路径协议，或协议结果不是字符串时抛出。
    """

    if isinstance(value, str):
        return Path(value)
    if not isinstance(value, os.PathLike):
        raise RuntimeSourceVerificationError("正式 distribution 文件不是本地文件系统路径")
    raw_path = os.fspath(value)
    if not isinstance(raw_path, str):
        raise RuntimeSourceVerificationError("正式 distribution 文件路径必须是字符串")
    return Path(raw_path)


def verify_installed_project_distribution() -> tuple[str, ...]:
    """验证 verifier 所属 distribution 的 RECORD 与完整包闭集。

    返回:
        tuple[str, ...]: 从受信 RECORD 派生并排序的完整正式 import 根。

    异常:
        RuntimeSourceVerificationError: distribution 身份、RECORD 或项目包闭集漂移时抛出。

    性能:
        只哈希当前项目 RECORD 登记的文件，不扫描或建立第三方依赖与 venv seed allowlist。
    """

    owners = importlib.metadata.packages_distributions().get(
        _DISTRIBUTION_ANCHOR_IMPORT,
        [],
    )
    if len(owners) != 1:
        raise RuntimeSourceVerificationError("正式 import 根必须由唯一 distribution 拥有")
    try:
        distribution = importlib.metadata.distribution(owners[0])
    except importlib.metadata.PackageNotFoundError as exc:
        raise RuntimeSourceVerificationError("正式 distribution 元数据不存在") from exc
    raw_files = distribution.files
    if raw_files is None or not raw_files:
        raise RuntimeSourceVerificationError("正式 distribution 缺少 RECORD")
    site_root = Path(
        os.path.abspath(
            _distribution_filesystem_path(
                distribution.locate_file(importlib.metadata.PackagePath(""))
            )
        )
    )
    if not site_root.is_absolute():
        raise RuntimeSourceVerificationError("site-packages 根必须是绝对路径")
    script_root = Path(os.path.abspath(Path(sys.executable).parent))
    console_script_names = frozenset(
        entry_point.name
        for entry_point in distribution.entry_points
        if entry_point.group == "console_scripts"
    )
    record_entries: list[
        tuple[PurePosixPath, importlib.metadata.PackagePath, Path, PurePosixPath | None]
    ] = []
    for raw_file in raw_files:
        record_path = _canonical_distribution_path(raw_file)
        located, site_relative = _distribution_record_location(
            distribution,
            raw_file,
            record_path,
            site_root=site_root,
            script_root=script_root,
            console_script_names=console_script_names,
        )
        record_entries.append((record_path, raw_file, located, site_relative))
    record_paths = tuple(path for path, _raw, _located, _site_relative in record_entries)
    if len(record_paths) != len(set(record_paths)):
        raise RuntimeSourceVerificationError("正式 distribution RECORD 路径重复")
    site_record_paths = tuple(
        site_relative
        for _path, _raw, _located, site_relative in record_entries
        if site_relative is not None
    )
    dist_info_roots = {
        path.parts[0]
        for path in site_record_paths
        if path.parts[0].endswith(".dist-info")
    }
    if len(dist_info_roots) != 1:
        raise RuntimeSourceVerificationError("正式 distribution dist-info 根不唯一")
    dist_info_root = next(iter(dist_info_roots))
    package_roots = tuple(
        sorted(
            {
                path.parts[0]
                for path in site_record_paths
                if len(path.parts) > 1 and path.parts[0] != dist_info_root
            }
        )
    )
    if (
        not package_roots
        or _DISTRIBUTION_ANCHOR_IMPORT not in package_roots
        or any(not root.isidentifier() for root in package_roots)
    ):
        raise RuntimeSourceVerificationError("正式 distribution 未形成完整 Python 包闭集")
    protected_roots = {*package_roots, dist_info_root}
    expected_protected_files = {
        path
        for path in site_record_paths
        if path.parts[0] in protected_roots
    }
    actual_protected_files: set[PurePosixPath] = set()
    for root_name in sorted(protected_roots):
        root = site_root / root_name
        for relative in _walk_regular_files(root):
            actual_protected_files.add(PurePosixPath(root_name) / relative)
    if actual_protected_files != expected_protected_files:
        raise RuntimeSourceVerificationError("正式 distribution 包目录与 RECORD 文件闭集不一致")
    unhashed: list[PurePosixPath] = []
    for relative, raw_file, located, _site_relative in record_entries:
        file_hash = getattr(raw_file, "hash", None)
        file_size = getattr(raw_file, "size", None)
        if file_hash is None:
            unhashed.append(relative)
            continue
        if file_hash.mode != "sha256":
            raise RuntimeSourceVerificationError("正式 distribution RECORD 摘要算法非法")
        digest = base64.urlsafe_b64encode(_sha256_regular_file(located)).rstrip(b"=").decode("ascii")
        if digest != file_hash.value:
            raise RuntimeSourceVerificationError("正式 distribution 文件与 RECORD 摘要不一致")
        if file_size is not None and located.stat().st_size != file_size:
            raise RuntimeSourceVerificationError("正式 distribution 文件与 RECORD 大小不一致")
    if unhashed != [PurePosixPath(dist_info_root) / "RECORD"]:
        raise RuntimeSourceVerificationError("正式 distribution 仅允许 RECORD 自身无摘要")

    return package_roots


def verify_runtime_image_sources(
    source_root: Path,
    manifest_path: Path,
) -> tuple[str, ...]:
    """只读验证 distribution 与角色源码并返回待由隔离 smoke 导入的模块。

    参数:
        source_root（Path）表示镜像内绝对 ``scripts`` 根。
        manifest_path（Path）表示对应角色 stager manifest 的绝对路径。

    返回:
        tuple[str, ...]: 正式包根与 staging 模块的联合验证投影；本函数不执行其中代码。

    安全:
        镜像构建层仍可写，若在摘要验证后导入项目模块，模块顶层 I/O 可以污染已通过验证的
        最终层。因此这里只返回静态模块投影；真实 import 由只读根容器 smoke 独立执行。
    """

    package_roots = verify_installed_project_distribution()
    manifest = verify_runtime_source_tree(source_root, manifest_path)
    return (*package_roots, *manifest.staging_modules)


def build_parser() -> argparse.ArgumentParser:
    """构造只接受显式源码根与 manifest 的只读命令行解析器。"""

    parser = argparse.ArgumentParser(description="验证镜像 runtime Python 源码闭包")
    parser.add_argument("--source-root", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """运行只读镜像源码校验并输出不含路径的稳定摘要。

    参数:
        argv（Sequence[str] | None）表示显式命令行参数；为空时由 ``argparse`` 读取当前进程参数。

    返回:
        int: 校验成功并输出稳定 JSON 摘要后返回退出码 ``0``。

    异常:
        SystemExit: 参数非法或源码闭包校验失败时由 ``argparse`` 以退出码 ``2`` 终止。

    输出:
        向标准输出写入仅含状态和已验证模块数量的单行 JSON，不披露仓库或容器路径。
    """

    parser = build_parser()
    arguments = parser.parse_args(argv)
    try:
        verified_modules = verify_runtime_image_sources(
            arguments.source_root,
            arguments.manifest,
        )
    except RuntimeSourceVerificationError as exc:
        parser.error(str(exc))
    print(
        json.dumps(
            {"status": "verified", "module_count": len(verified_modules)},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "RuntimeSourceManifest",
    "RuntimeSourceManifestFile",
    "RuntimeSourceVerificationError",
    "load_runtime_source_manifest",
    "verify_installed_project_distribution",
    "verify_read_only_runtime_root",
    "verify_runtime_container_filesystem",
    "verify_runtime_image_sources",
    "verify_runtime_source_tree",
]
