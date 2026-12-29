"""按已规划的文件身份复用或补齐资产；不解析业务锁、不安装运行环境。"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import tempfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Final

from scripts.assets.groups import MAX_ASSET_FILE_BYTES, AssetFile, AssetGroup, validate_file_paths
from scripts.assets.locked_inputs import AssetPreparationError
from scripts.assets.locked_inputs import read_bytes as read_bytes
from scripts.assets.locked_inputs import regular_digest as _regular_digest
from scripts.assets.locked_inputs import safe_relative_path as is_safe_posix_relative_path
from scripts.common.stable_file_input import StableFileInputError, StableFileReader, consume_stable_regular_file

ASSET_OBSERVATION_STATUSES: Final[frozenset[str]] = frozenset({
    "ready", "hash_mismatch", "mode_mismatch", "missing", "invalid_file", "metadata_missing",
})
_STATUS_FILE_PARALLEL_MIN_ITEMS: Final[int] = 8
_STATUS_FILE_PARALLEL_MIN_AVERAGE_BYTES: Final[int] = 768 * 1024
_STATUS_FILE_PARALLEL_MAX_PLANNED_BYTES: Final[int] = 1024**3
_STATUS_FILE_MAX_WORKERS: Final[int] = 4


@dataclass(frozen=True, slots=True)
class AssetResult:
    """报告当前调用实际观察到的资产状态，不表达测试或部署通过。"""

    relative_path: str
    status: str


def read_native_tool_bytes(path: Path, item: AssetFile) -> bytes:
    """按原锁的大小上限与摘要读取工具归档或独立可执行文件，返回同次核验的字节。"""
    chunks: list[bytes] = []
    digest = _regular_digest(path, maximum_bytes=min(item.maximum_bytes, 512 * 1024**2),
                             hash_algorithm=item.hash_algorithm, captured=chunks)
    if digest != item.digest:
        raise AssetPreparationError("native_archive_hash_mismatch")
    return b"".join(chunks)


def checked_root(path: Path, *, create: bool = False) -> Path:
    """核对资产根是无链接的绝对目录，准备操作可创建已选定的根。"""
    if create and not path.exists() and path.is_absolute() and path.resolve() == path:
        path.mkdir(parents=True, exist_ok=True)
    if not path.is_absolute() or not path.is_dir() or path.resolve() != path:
        raise AssetPreparationError("asset_root_invalid")
    return path


def asset_path(root: Path, relative: str, *, create_parent: bool = False) -> Path:
    """逐层检查资产相对目录；仅发布缺件时允许创建不存在的普通目录。"""
    if not is_safe_posix_relative_path(relative):
        raise AssetPreparationError("asset_path_invalid")
    path = root
    for part in Path(relative).parts[:-1]:
        path /= part
        if not path.exists() and create_parent:
            path.mkdir(mode=0o700)
        if path.is_symlink() or (
            path.exists()
            and (
                not path.is_dir() or getattr(path.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            )
        ):
            raise AssetPreparationError("asset_path_invalid")
    return root / relative


def _publish(staged: Path, root: Path, relative: str) -> None:
    """发布采用不覆盖的硬链接；POSIX 以可信根句柄逐层解析，Windows 复核无重解析点父链。"""
    if os.name != "posix":
        checked_root(root)
        target = asset_path(root, relative, create_parent=True)
        os.link(staged, target)
        staged.unlink()
        return
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    descriptor = os.open(root, flags)
    try:
        before = root.stat()
        opened = os.fstat(descriptor)
        if (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino):
            raise AssetPreparationError("asset_changed")
        parts = Path(relative).parts
        for part in parts[:-1]:
            with suppress(FileExistsError):
                os.mkdir(part, mode=0o700, dir_fd=descriptor)
            child = os.open(part, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        os.link(staged, parts[-1], dst_dir_fd=descriptor, follow_symlinks=False)
        staged.unlink()
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _copy_source(
    source: Path, destination: Path, *, maximum_bytes: int, explicit_item: AssetFile | None = None,
) -> None:
    """从稳定源句柄流式复制；显式来源同时核对当前锁摘要，发布前另行校验暂存件。"""

    source_error = "invalid_source" if explicit_item is not None else "source_changed"

    def blocks(reader: StableFileReader) -> Iterator[bytes]:
        try:
            while block := reader.read(1024 * 1024):
                yield block
        except OSError as error:
            raise AssetPreparationError(source_error) from error

    def copy(reader: StableFileReader) -> None:
        digest = hashlib.new(explicit_item.hash_algorithm) if explicit_item is not None else None
        try:
            with destination.open("xb") as writer:
                for block in blocks(reader):
                    if digest is not None:
                        digest.update(block)
                    writer.write(block)
                if explicit_item is not None and digest is not None and digest.hexdigest() != explicit_item.digest:
                    raise AssetPreparationError("source_hash_mismatch")
                writer.flush()
                os.fsync(writer.fileno())
        except OSError as error:
            raise AssetPreparationError("publish_failed") from error

    try:
        consume_stable_regular_file(source, max_bytes=maximum_bytes, allow_empty=True, consumer=copy)
    except StableFileInputError as error:
        raise AssetPreparationError(source_error) from error


def _file_status(path: Path, item: AssetFile, *, enforce_non_executable: bool = False) -> str:
    """核验原文件字节及显式可执行项的发布模式，普通资产不获得执行授权。"""

    def observe(reader: StableFileReader) -> str:
        digest = hashlib.new(item.hash_algorithm)
        while block := reader.read(1024 * 1024):
            digest.update(block)
        if digest.hexdigest() != item.digest:
            return "hash_mismatch"
        mode = reader.metadata.st_mode
        if os.name == "posix" and (
            (item.executable and stat.S_IMODE(mode) != 0o755)
            or (enforce_non_executable and not item.executable and mode & 0o111)
        ):
            return "mode_mismatch"
        return "ready"

    path.lstat()
    try:
        return consume_stable_regular_file(path, max_bytes=item.maximum_bytes, allow_empty=True, consumer=observe)
    except StableFileInputError as error:
        raise AssetPreparationError("asset_file_invalid") from error


def _native_tree_members(root: Path, expected: set[str]) -> None:
    """核对完整分发闭集，拒绝未登记的文件或目录。"""
    checked_root(root)
    directories = {str(parent) for name in expected for parent in PurePosixPath(name).parents if str(parent) != "."}
    seen: set[str] = set()
    pending = [root]
    while pending:
        directory = pending.pop()
        before = directory.lstat()
        if (
            not stat.S_ISDIR(before.st_mode)
            or getattr(before, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise AssetPreparationError("native_tree_member_invalid")
        with os.scandir(directory) as entries:
            for entry in entries:
                # Windows DirEntry 缓存不提供 inode/nlink，必须读取实际节点元数据。
                metadata = Path(entry.path).lstat()
                relative = Path(entry.path).relative_to(root).as_posix()
                if (
                    stat.S_ISLNK(metadata.st_mode)
                    or getattr(metadata, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                ):
                    raise AssetPreparationError("native_tree_member_invalid")
                if stat.S_ISDIR(metadata.st_mode) and relative in directories:
                    pending.append(Path(entry.path))
                elif stat.S_ISREG(metadata.st_mode) and metadata.st_nlink == 1 and relative in expected:
                    seen.add(relative)
                else:
                    raise AssetPreparationError("native_tree_member_invalid")
        after = directory.lstat()
        if (before.st_dev, before.st_ino, before.st_mtime_ns) != (after.st_dev, after.st_ino, after.st_mtime_ns):
            raise AssetPreparationError("native_tree_changed")
    if seen != expected:
        raise AssetPreparationError("native_tree_members_mismatch")


def snapshot_group_files(
    group: AssetGroup, source_group_root: Path, manifest_name: str, raw: bytes, rows: list[object],
    *, verify_payload: bool = True, reader: Callable[[Path], bytes] | None = None,
) -> AssetGroup:
    """从原清单派生成员，完整核验时同时检查字节、执行位及目录闭集。

    参数:
        group（AssetGroup）表示已核对原锁引用的组，展开文件不另造输入身份。
        source_group_root（Path）表示只含清单和原生文件的实际根。
        manifest_name（str）表示调用者固定的清单文件名。
        raw（bytes）表示已经比对原锁摘要的同次清单字节。
        rows（list[object]）表示该清单声明的文件行，仍需逐项验证。
        verify_payload（bool）为假时仅解析已核清单，不读取载荷或声称资产就绪。
        reader 表示原清单的固定字节读取器；为空时稳定读取清单，成员载荷仍单独流式核验。
    返回:
        AssetGroup: 保留原组身份、清单及精确成员；仅完整核验模式证明载荷已准备。
    """
    def consume_member(reader: StableFileReader) -> tuple[str, int, int]:
        digest, total = hashlib.sha256(), 0
        while block := reader.read(1024 * 1024):
            total += len(block)
            digest.update(block)
        return digest.hexdigest(), total, reader.metadata.st_mode

    files = [AssetFile(manifest_name, hashlib.sha256(raw).hexdigest(), maximum_bytes=len(raw))]
    names = {manifest_name}
    spelling = {manifest_name: manifest_name}
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"path", "sha256", "size", "executable"}:
            raise AssetPreparationError("native_manifest_invalid")
        name, size = row["path"], row["size"]
        if (
            not isinstance(name, str)
            or not is_safe_posix_relative_path(name)
            or any(part.endswith((" ", ".")) for part in PurePosixPath(name).parts)
            or name.casefold() in names
            or type(size) is not int
            or not 0 <= size <= MAX_ASSET_FILE_BYTES
        ):
            raise AssetPreparationError("native_manifest_member_invalid")
        names.add(name.casefold())
        for part in (PurePosixPath(name), *PurePosixPath(name).parents):
            text = part.as_posix()
            if spelling.setdefault(text.casefold(), text) != text:
                raise AssetPreparationError("native_manifest_member_invalid")
        item = AssetFile(name, row["sha256"], maximum_bytes=max(1, size), executable=row["executable"])
        if verify_payload:
            path = asset_path(source_group_root, name)
            path.lstat()
            try:
                digest, actual_size, mode = consume_stable_regular_file(
                    path, max_bytes=item.maximum_bytes, allow_empty=True, consumer=consume_member,
                )
            except StableFileInputError as error:
                raise AssetPreparationError("asset_file_invalid") from error
            if actual_size != size:
                raise AssetPreparationError("size_mismatch")
            if digest != item.digest:
                raise AssetPreparationError("hash_mismatch")
            if os.name == "posix" and bool(mode & 0o111) != item.executable:
                raise AssetPreparationError("native_source_mode_mismatch")
        files.append(item)
    if verify_payload:
        _native_tree_members(source_group_root, {item.relative_path for item in files})
    if read_bytes(asset_path(source_group_root, manifest_name), max_bytes=len(raw), reader=reader) != raw:
        raise AssetPreparationError("native_manifest_changed")
    return AssetGroup(
        group.platform,
        group.module,
        group.input_id,
        tuple(sorted(files, key=lambda item: item.relative_path)),
        group.references,
    )


def previous_group_roots(group: AssetGroup, asset_root: Path) -> tuple[Path, ...]:
    """只枚举同平台、同用途的旧输入目录作为位置提示，不读取旧锁或旧发布结论。

    参数:
        group（AssetGroup）表示由当前源锁决定的平台、用途与输入身份。
        asset_root（Path）表示本机或明确提供的统一布局资产根。
    返回:
        tuple[Path, ...]: 普通、无链接的旧输入目录；不存在的模块返回空序列。
    """
    checked_root(asset_root)
    parent = asset_path(asset_root, f"{group.platform}/{group.module}/entry").parent
    if not parent.exists():
        return ()
    roots = []
    for child in sorted(parent.iterdir()):
        if re.fullmatch(r"[0-9a-f]{64}", child.name) and child.name != group.input_id:
            # 目录名只限制查找范围，不能为文件内容授予任何资格。
            roots.append(checked_root(child))
    return tuple(roots)


def find_previous_file(item: AssetFile, roots: Sequence[Path]) -> Path | None:
    """按当前所需摘要找旧普通成员；旧版本不同内容不取得当前资格，也不被覆盖。

    当前摘要已嵌入路径的对象承诺了内容身份，错误字节必须报损坏。普通同名旧版本的摘要不同只表示
    输入不相容；链接、权限及读取漂移仍失败，不能作为联网补件依据。

    参数:
        item（AssetFile）表示当前原锁或固定传输描述符要求的组内相对成员。
        roots（Sequence[Path]）表示当前用途已明确限定的旧组位置。
    返回:
        Path | None: 当次稳定读取与当前摘要一致的原件路径，或没有匹配候选。
    """
    content_named = item.digest in "".join(Path(item.relative_path).parts)
    for root in roots:
        candidate = asset_path(checked_root(root), item.relative_path)
        try:
            metadata = candidate.lstat()
        except FileNotFoundError:
            continue
        if (
            not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1
            or getattr(metadata, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise AssetPreparationError("previous_asset_invalid")
        if metadata.st_size > item.maximum_bytes:
            if content_named:
                raise AssetPreparationError("previous_asset_hash_mismatch")
            continue
        actual = _regular_digest(candidate, maximum_bytes=item.maximum_bytes, hash_algorithm=item.hash_algorithm)
        if actual == item.digest:
            return candidate
        if content_named:
            raise AssetPreparationError("previous_asset_hash_mismatch")
    return None


def prepare_files(
    files: Sequence[AssetFile],
    *,
    asset_root: Path,
    source_roots: Sequence[Path],
    run_root: Path,
    allow_download: bool,
    source_group_roots: Mapping[str, Sequence[Path]] | None = None,
    previous_sources: Mapping[str, Sequence[Path]] | None = None,
) -> tuple[AssetResult, ...]:
    """复用有效目标，先从明确来源复制缺件，最后才按显式授权下载。

    参数:
        files（Sequence[AssetFile]）表示从当前锁派生且路径唯一的文件集合。
        asset_root（Path）表示最终资产根；已存在的错误文件不会被覆盖。
        source_roots（Sequence[Path]）表示与资产根采用相同组目录布局的既有来源。
        run_root（Path）表示临时复制与下载文件的独占运行根，必须与资产根同文件系统。
        allow_download（bool）仅在为真且锁内有明确 URL 时允许下载缺件。
        source_group_roots（Mapping[str, Sequence[Path]] | None）为既有组目录的显式映射；为空时只使用统一布局来源。
        previous_sources（Mapping[str, Sequence[Path]] | None）仅提供旧输入位置，同名成员仍须与当前摘要匹配。

    返回:
        tuple[AssetResult, ...]: 每项资产本次实际观察或补齐的状态，不代表安装或测试成功。
    """
    asset_root, run_root = checked_root(asset_root), checked_root(run_root)
    roots = tuple(checked_root(root) for root in source_roots)
    group_roots = {
        key: tuple(checked_root(path) for path in paths) for key, paths in (source_group_roots or {}).items()
    }
    previous = {key: tuple(checked_root(path) for path in paths) for key, paths in (previous_sources or {}).items()}
    if any(not is_safe_posix_relative_path(key) for key in (*group_roots, *previous)):
        raise AssetPreparationError("source_group_invalid")
    if asset_root.stat().st_dev != run_root.stat().st_dev:
        raise AssetPreparationError("asset_run_filesystem_mismatch")
    validate_file_paths(files, windows=os.name == "nt")
    results: list[AssetResult] = []
    for item in files:
        target = asset_path(asset_root, item.relative_path)
        try:
            status = _file_status(target, item)
        except FileNotFoundError:
            pass
        except (OSError, AssetPreparationError):
            results.append(AssetResult(item.relative_path, "invalid_file"))
            continue
        else:
            results.append(AssetResult(item.relative_path, status))
            continue
        source: Path | None = None
        source_error = False
        candidates = [(root, item.relative_path) for root in roots]
        candidates += [
            (root, item.relative_path[len(key) + 1 :])
            for key, paths in group_roots.items()
            if item.relative_path.startswith(key + "/")
            for root in paths
        ]
        for root, relative in candidates:
            candidate = asset_path(root, relative)
            try:
                candidate.lstat()
            except FileNotFoundError:
                continue
            except OSError:
                results.append(AssetResult(item.relative_path, "invalid_source"))
                source_error = True
                break
            source = candidate
            break
        if source_error:
            continue
        explicit_item = item if source is not None else None
        if source is None:
            try:
                for key, paths in previous.items():
                    if item.relative_path.startswith(key + "/"):
                        selected = replace(item, relative_path=item.relative_path[len(key) + 1 :])
                        source = find_previous_file(selected, paths)
                        if source is not None:
                            break
            except AssetPreparationError as error:
                results.append(AssetResult(item.relative_path, str(error)))
                continue
            except OSError:
                results.append(AssetResult(item.relative_path, "invalid_source"))
                continue
        if source is None and (not allow_download or item.url is None):
            results.append(AssetResult(item.relative_path, "missing"))
            continue
        with tempfile.TemporaryDirectory(prefix="asset-", dir=run_root) as temporary:
            staged = Path(temporary) / "payload"
            try:
                if source is None:
                    from scripts.assets.download import download_locked_file

                    assert item.url is not None
                    download_locked_file(
                        item.url,
                        staged,
                        digest=item.digest,
                        hash_algorithm=item.hash_algorithm,
                        maximum_bytes=item.maximum_bytes,
                    )
                else:
                    _copy_source(source, staged, maximum_bytes=item.maximum_bytes, explicit_item=explicit_item)
                if (
                    _regular_digest(staged, maximum_bytes=item.maximum_bytes, hash_algorithm=item.hash_algorithm)
                    != item.digest
                ):
                    raise AssetPreparationError("source_changed")
                if os.name == "posix" and item.executable:
                    staged.chmod(0o755)
                try:
                    _publish(staged, asset_root, item.relative_path)
                except FileExistsError:
                    results.append(_status_file_result(item, asset_root=asset_root))
                else:
                    results.append(AssetResult(item.relative_path, "downloaded" if source is None else "imported"))
            except AssetPreparationError as error:
                results.append(AssetResult(item.relative_path, str(error)))
            except OSError:
                results.append(AssetResult(item.relative_path, "publish_failed"))
    return tuple(results)


def _status_file_result(
    item: AssetFile, *, asset_root: Path, enforce_non_executable: bool = False,
) -> AssetResult:
    """只读核验一个规划文件；缺件映射为 missing，读取或校验异常映射为 invalid_file。"""

    try:
        path = asset_path(asset_root, item.relative_path)
        status = _file_status(path, item, enforce_non_executable=enforce_non_executable)
    except FileNotFoundError:
        status = "missing"
    except (OSError, AssetPreparationError):
        status = "invalid_file"
    return AssetResult(item.relative_path, status)


def _status_batch_average_bytes(files: Sequence[AssetFile], *, asset_root: Path) -> int | None:
    """读取当前叶节点的批次平均大小；规划门槛不满足或元数据检查失败时返回 None，供调用方串行校验。"""

    if len(files) < _STATUS_FILE_PARALLEL_MIN_ITEMS:
        return None
    planned_total = sum(item.maximum_bytes for item in files)
    if (
        planned_total > _STATUS_FILE_PARALLEL_MAX_PLANNED_BYTES
        or planned_total // len(files) < _STATUS_FILE_PARALLEL_MIN_AVERAGE_BYTES
    ):
        return None
    total_bytes = 0
    for item in files:
        try:
            metadata = asset_path(asset_root, item.relative_path).lstat()
        except (OSError, AssetPreparationError):
            return None
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_nlink != 1
            or getattr(metadata, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            return None
        total_bytes += metadata.st_size
    return total_bytes // len(files)


def _status_file_worker_count(item_count: int, *, average_bytes: int | None) -> int:
    """按文件数量与平均大小确定有界并发数；未满足门槛或大小不可用时返回 1，使用串行校验。"""

    if (
        item_count < _STATUS_FILE_PARALLEL_MIN_ITEMS
        or average_bytes is None
        or average_bytes < _STATUS_FILE_PARALLEL_MIN_AVERAGE_BYTES
    ):
        return 1
    return max(1, min(_STATUS_FILE_MAX_WORKERS, os.cpu_count() or 1, item_count))


def status_files(
    files: Sequence[AssetFile], *, asset_root: Path, enforce_non_executable: bool = False,
) -> tuple[AssetResult, ...]:
    """只读复核指定文件，不创建资产根、运行目录或安装环境。

    参数:
        files（Sequence[AssetFile]）表示已经规划的精确文件身份。
        asset_root（Path）表示待观察的资产根，允许尚未创建。
        enforce_non_executable（bool）表示原生工具清单中未授权执行的成员必须没有执行位。
    返回:
        tuple[AssetResult, ...]: 每个输入的当前完整性或缺件结果；输入顺序保持不变。
    """
    def observe(item: AssetFile) -> AssetResult:
        return _status_file_result(item, asset_root=asset_root, enforce_non_executable=enforce_non_executable)

    validate_file_paths(files, windows=os.name == "nt")
    average_bytes = _status_batch_average_bytes(files, asset_root=asset_root)
    worker_count = _status_file_worker_count(len(files), average_bytes=average_bytes)
    if worker_count == 1:
        return tuple(observe(item) for item in files)

    # 小批次和纯规划不加载线程池依赖；只有已判定的大文件批次使用它。
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        return tuple(executor.map(observe, files))


def group_files(group: AssetGroup) -> tuple[AssetFile, ...]:
    """将组内路径投影为平台、模块和输入摘要之下的实际路径。

    参数:
        group（AssetGroup）表示已经规划的单一模块输入。
    返回:
        tuple[AssetFile, ...]: 路径相对资产总根的文件身份序列。
    """
    return tuple(replace(item, relative_path=f"{group.relative_root}/{item.relative_path}") for item in group.files)


def prepare_group(
    group: AssetGroup,
    *,
    asset_root: Path,
    source_roots: Sequence[Path],
    run_root: Path,
    allow_download: bool,
    source_group_roots: Mapping[str, Sequence[Path]] | None = None,
) -> tuple[AssetResult, ...]:
    """准备一个明确模块；KEY=PATH 来源直接指向该模块的组内文件布局。

    参数:
        group（AssetGroup）表示本次选中的完整输入组。
        asset_root（Path）表示不覆盖既有对象的最终资产根。
        source_roots（Sequence[Path]）表示采用完整平台目录布局的现有来源。
        run_root（Path）表示与资产根同文件系统的独占暂存根。
        allow_download（bool）表示是否允许按原锁 URL 下载真实缺件。
        source_group_roots（Mapping[str, Sequence[Path]] | None）表示模块名到原组内文件根的映射。
    返回:
        tuple[AssetResult, ...]: 本次逐文件观察或补齐结果；缺 OCI 元数据时明确未就绪。
    """
    if not group.files:
        return (AssetResult(group.relative_root, "metadata_missing"),)
    sources = (source_group_roots or {}).get(group.module, ())
    previous = tuple(
        previous_root for root in (asset_root, *source_roots)
        for previous_root in previous_group_roots(group, root)
    )
    return prepare_files(
        group_files(group),
        asset_root=asset_root,
        source_roots=source_roots,
        run_root=run_root,
        allow_download=allow_download,
        source_group_roots={group.relative_root: sources},
        previous_sources={group.relative_root: previous},
    )


def status_group(group: AssetGroup, *, asset_root: Path) -> tuple[AssetResult, ...]:
    """只读观察一个组的真实文件状态，不用分发索引中的历史状态替代。

    参数:
        group（AssetGroup）表示原锁规划的单一模块输入。
        asset_root（Path）表示待回读的资产根，允许尚未存在。
    返回:
        tuple[AssetResult, ...]: 当前逐文件状态或明确的 OCI 元数据缺失结果。
    """
    if not group.files:
        return (AssetResult(group.relative_root, "metadata_missing"),)
    enforce_non_executable = any(
        reference.source_lock == "release/supply-chain.lock.json" and reference.selector.startswith("native_tools/")
        for reference in group.references
    )
    return status_files(group_files(group), asset_root=asset_root, enforce_non_executable=enforce_non_executable)
