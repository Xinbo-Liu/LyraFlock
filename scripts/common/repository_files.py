"""仓库候选文件发现与文本类型判定。

本模块集中维护治理脚本共同使用的 Git 候选文件读取和受控文本文件识别规则，避免各脚本各自维护
扩展名、特殊文件名和忽略目录清单导致覆盖面漂移。
"""

from __future__ import annotations

import os
import stat
import subprocess
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Final, Literal, overload

from scripts.common.file_identity import (
    is_filesystem_link_or_reparse_point,
)
from scripts.common.generated_documents import is_fully_generated_artifact_path
from scripts.common.install_source_identity import git_source_environment
from scripts.common.repository_layout import REPOSITORY_ROOT as ROOT
from scripts.common.source_archive import is_source_archive, verify_source_archive
from scripts.common.stable_file_input import StableFileInputError
from scripts.common.stable_file_input import (
    open_stable_regular_file_descriptor as _open_stable_regular_file_descriptor,
)
from scripts.common.text_identity import contains_unsafe_visible_text

type HeaderStyle = Literal["batch", "c", "hash", "html", "markdown", "python", "sql"]
type TextGovernanceCategory = Literal[
    "derived",
    "frozen_archive",
    "header",
    "machine",
]

HEADER_STYLE_BY_EXTENSION: Final[MappingProxyType[str, HeaderStyle]] = MappingProxyType(
    {
        ".bat": "batch",
        ".cfg": "hash",
        ".cjs": "c",
        ".cmd": "batch",
        ".css": "c",
        ".cts": "c",
        ".dockerfile": "hash",
        ".dockerignore": "hash",
        ".html": "html",
        ".svg": "html",
        ".ini": "hash",
        ".js": "c",
        ".jsx": "c",
        ".md": "markdown",
        ".mjs": "c",
        ".mts": "c",
        ".ps1": "hash",
        ".psm1": "hash",
        ".py": "python",
        ".service": "hash",
        ".sh": "hash",
        ".sql": "sql",
        ".template": "hash",
        ".toml": "hash",
        ".ts": "c",
        ".tsx": "c",
        ".yaml": "hash",
        ".yml": "hash",
    }
)
HEADER_STYLE_BY_FILE_NAME: Final[MappingProxyType[str, HeaderStyle]] = MappingProxyType(
    {
        ".dockerignore": "hash",
        ".editorconfig": "hash",
        ".gitattributes": "hash",
        ".gitignore": "hash",
        ".importlinter": "hash",
        ".npmrc": "hash",
        "Caddyfile": "hash",
        "Dockerfile": "hash",
        "Makefile": "hash",
        "lyfk": "hash",
        "oci-content-broker": "python",
        "kb-one-shot-runner-v1": "hash",
        "kb-postgres-init-once": "hash",
        "ssh-restic-v1": "hash",
    }
)
MACHINE_TEXT_EXTENSIONS: Final[frozenset[str]] = frozenset(
    {
        ".csv",
        ".json",
        ".jsonl",
        ".lock",
        ".sha256",
        ".txt",
        ".version",
    }
)
MACHINE_TEXT_FILE_NAMES: Final[frozenset[str]] = frozenset(
    {
        "LICENSE",
        ".node-version",
        ".nvmrc",
        ".python-version",
        "go.mod",
        "go.sum",
    }
)
GOVERNED_TEXT_EXTENSIONS: Final[frozenset[str]] = frozenset({*HEADER_STYLE_BY_EXTENSION, *MACHINE_TEXT_EXTENSIONS})


@dataclass(frozen=True, slots=True)
class TextFileClassification:
    """一个受治理文本的唯一职责头治理类别。"""

    category: TextGovernanceCategory
    header_style: HeaderStyle | None = None

    def __post_init__(self) -> None:
        """拒绝类别与注释语法互相矛盾的分类。

        异常:
            ValueError: ``header`` 类别没有声明文件头语法，或其他类别错误声明文件头语法时抛出。
        """

        if (self.category == "header") != (self.header_style is not None):
            raise ValueError("只有 header 类别必须且只能声明一种文件头语法")


@dataclass(frozen=True, slots=True)
class _ValidatedRepositoryRoot:
    """保存一次解析后的仓库根及其文件系统身份。"""

    path: Path
    resolved_path: Path
    identity: tuple[int, int]


def _same_stable_candidate_file(
    left: os.stat_result,
    right: os.stat_result,
) -> bool:
    """判断候选仍是同一个内容和安全元数据均未漂移的普通文件。

    参数:
        left（os.stat_result）表示批次建立或读取开始时冻结的元数据。
        right（os.stat_result）表示打开前后通过路径或描述符取得的后续元数据。

    返回:
        bool: 对象身份、类型、链接数、长度与修改时间均稳定时为真；POSIX 还要求 mode、owner 与
            ``ctime`` 稳定。

    平台边界:
        Windows 的 ``st_ctime_ns`` 是创建时间兼容字段，路径 stat 与句柄 fstat 可能呈现不同精度，
        因此不把它作为跨访问方式的稳定依据；读取窗口由统一稳定输入入口的不共享写句柄闭合。
    """

    stable_identity = (
        left.st_dev == right.st_dev
        and left.st_ino == right.st_ino
        and stat.S_ISREG(right.st_mode)
        and right.st_nlink == 1
        and left.st_size == right.st_size
        and left.st_mtime_ns == right.st_mtime_ns
    )
    if not stable_identity or os.name == "nt":
        return stable_identity
    return (
        left.st_mode == right.st_mode
        and left.st_uid == right.st_uid
        and left.st_gid == right.st_gid
        and left.st_ctime_ns == right.st_ctime_ns
    )


@dataclass(frozen=True, slots=True)
class ValidatedCandidateBatch:
    """保存同一仓库根下已验证候选闭集，并提供竞态安全读取。

    实例只能由 :func:`validated_candidate_batch` 或 :func:`git_candidate_batch`
    构造。每次读取都复核根身份、逐级父链、候选内容状态、打开描述符和读取后的路径闭包。
    调用方在接受派生结果前通过 :meth:`require_unchanged` 复核完整输入。
    """

    _repository_root: _ValidatedRepositoryRoot
    paths: tuple[Path, ...]
    _members: Mapping[str, tuple[Path, os.stat_result]]

    def _member(self, relative_path: Path) -> tuple[Path, os.stat_result]:
        """按原始拼写取回已登记的路径及元数据，批次外路径引发 ValueError。"""
        key = relative_path.as_posix()
        try:
            return self._members[key]
        except KeyError:
            raise ValueError(f"读取路径未纳入已验证候选闭集: {key}") from None

    def read_bytes(self, relative_path: Path) -> bytes:
        """从批次中读取一个候选，并复核打开前后内容状态、身份与父链。

        参数:
            relative_path（Path）表示已经属于本批次的仓库相对路径。

        返回:
            bytes: 同一个单链接普通文件描述符中的完整内容。

        异常:
            FileNotFoundError: 候选在批次建立后消失。
            ValueError: 路径不属于批次、父链、文件内容状态或身份变化，候选不再是单链接普通文件，
                或 Windows 无法取得稳定只读句柄。
            OSError: 元数据或文件读取失败时原样传播。
        """

        relative_path, initial_status = self._member(relative_path)
        before = _validate_existing_candidate(
            self._repository_root,
            relative_path,
            allow_missing=False,
            resolve_path=False,
        )
        if not _same_stable_candidate_file(initial_status, before):
            raise ValueError("Git 候选在批次建立后内容或身份变化: " f"{relative_path.as_posix()}")
        target = self._repository_root.path / relative_path
        descriptor = -1
        try:
            descriptor = _open_stable_regular_file_descriptor(target)
        except StableFileInputError as exc:
            raise ValueError(f"Git 候选读取期间内容或身份变化: {relative_path.as_posix()}") from exc
        try:
            # 阶段二在唯一 fd 存活期冻结打开状态；Windows 句柄同时拒绝共享写入与删除。
            opened_before = os.fstat(descriptor)
            if not _same_stable_candidate_file(
                initial_status,
                opened_before,
            ) or not _same_stable_candidate_file(before, opened_before):
                raise ValueError(f"Git 候选读取期间内容或身份变化: {relative_path.as_posix()}")

            chunks: list[bytes] = []
            while chunk := os.read(descriptor, 1024 * 1024):
                chunks.append(chunk)
            payload = b"".join(chunks)

            # 阶段三在关闭 fd 前同时复核描述符和最终路径；POSIX 的 owner/ctime 证明同 inode
            # 原地写入，Windows 则依赖仍持有的不共享写句柄。
            opened_after = os.fstat(descriptor)
            after = _validate_existing_candidate(
                self._repository_root,
                relative_path,
                allow_missing=False,
                resolve_path=False,
            )
            if (
                len(payload) != initial_status.st_size
                or not _same_stable_candidate_file(initial_status, opened_after)
                or not _same_stable_candidate_file(opened_before, opened_after)
                or not _same_stable_candidate_file(opened_after, after)
            ):
                raise ValueError(f"Git 候选读取期间内容或身份变化: {relative_path.as_posix()}")
            return payload
        finally:
            os.close(descriptor)

    def read_text(
        self,
        relative_path: Path,
        *,
        encoding: str = "utf-8",
    ) -> str:
        """按指定编码读取批次候选，并统一文本换行形式。

        参数:
            relative_path（Path）表示已经属于本批次的仓库相对路径。
            encoding（str）表示严格解码所用字符集。

        返回:
            str: CRLF 与单独 CR 已统一为 LF 的候选文本。
        """

        decoded = self.read_bytes(relative_path).decode(encoding)
        return decoded.replace("\r\n", "\n").replace("\r", "\n")

    def require_unchanged(self, paths: Iterable[Path] | None = None) -> None:
        """复核指定候选仍保持批次建立时的存在状态、身份和内容元数据。

        本方法用于调用方完成全部读取与派生计算后的最终收口。它不会重新执行 Git 枚举，也不会
        读取文件正文，而是以批次建立时冻结的候选闭集和元数据逐项复核。调用方可在受控写入后
        只复核未由自身改写的子集。

        参数:
            paths（Iterable[Path] | None）表示待复核的批次成员；未提供或为 ``None`` 时检查全部候选，
                显式空集合不检查任何成员。

        异常:
            ValueError: 路径不属于批次，或仓库根、候选存在状态、父链、身份或内容元数据变化。
            OSError: 仓库根、候选父链或目标元数据无法读取时原样传播。
        """

        members = self._members.values() if paths is None else tuple(self._member(path) for path in paths)
        for relative_path, initial in members:
            current = _validate_existing_candidate(
                self._repository_root,
                relative_path,
                allow_missing=True,
                resolve_path=False,
            )
            if current is None or not _same_stable_candidate_file(initial, current):
                raise ValueError(
                    "Git 候选在批次建立后内容、身份或存在状态变化: "
                    f"{relative_path.as_posix()}"
                )


@dataclass(frozen=True, slots=True)
class RepositoryInputSnapshot:
    """保存一批仓库输入的精确字节及稳定文件身份。

    字段:
        paths（tuple[Path, ...]）表示建立快照时真实存在的安全候选闭集。
        payloads（Mapping[Path, bytes]）表示与 ``paths`` 一一对应的原始字节。

    本类型不解析任何业务格式，只负责让上层生成器从同一份字节完成校验与派生，并在物化前、
    提交前或写后继续复核这些输入没有被替换或改写。
    """

    paths: tuple[Path, ...]
    payloads: Mapping[Path, bytes]
    _candidate_batch: ValidatedCandidateBatch

    def read_bytes(self, relative_path: Path) -> bytes:
        """返回建立快照时已经稳定读取的原始字节。

        参数:
            relative_path（Path）表示必须已纳入当前快照的仓库相对路径。

        返回:
            bytes: 快照建立时读取并保存在内存中的精确文件字节。
        """

        try:
            return self.payloads[relative_path]
        except KeyError as exc:
            raise ValueError(
                "读取路径未纳入仓库输入快照: " f"{relative_path.as_posix()}"
            ) from exc

    def read_text(
        self,
        relative_path: Path,
        *,
        encoding: str = "utf-8",
    ) -> str:
        """严格解码快照字节，并统一文本换行形式。

        参数:
            relative_path（Path）表示必须已纳入当前快照的仓库相对路径。
            encoding（str）表示解码快照字节时使用的字符编码。

        返回:
            str: 已将 CRLF 和单独 CR 统一为 LF 的快照文本。
        """

        decoded = self.read_bytes(relative_path).decode(encoding)
        return decoded.replace("\r\n", "\n").replace("\r", "\n")

    def require_unchanged(self) -> None:
        """复核候选闭集、文件身份和精确字节仍与快照一致。"""

        self._candidate_batch.require_unchanged()
        for relative_path, expected_payload in self.payloads.items():
            if self._candidate_batch.read_bytes(relative_path) != expected_payload:
                raise ValueError(
                    "仓库输入在快照建立后发生字节变化: "
                    f"{relative_path.as_posix()}"
                )
        self._candidate_batch.require_unchanged()


def _validate_repository_root(root: Path) -> _ValidatedRepositoryRoot:
    """严格解析一次无链接仓库根并保存稳定身份。

    参数:
        root（Path）表示候选文件所在的可信仓库根目录。

    返回:
        _ValidatedRepositoryRoot: 词法路径、严格解析路径与初始文件系统身份的快照。

    异常:
        ValueError: 仓库根缺失、不是目录、含链接或 reparse point，或解析期间身份发生变化。
        OSError: 仓库根元数据读取或严格路径解析失败时原样传播。
    """

    try:
        before = os.lstat(root)
    except FileNotFoundError as exc:
        raise ValueError("Git 候选仓库根必须是无链接真实目录") from exc
    if not stat.S_ISDIR(before.st_mode) or is_filesystem_link_or_reparse_point(root, metadata=before):
        raise ValueError("Git 候选仓库根必须是无链接真实目录")
    resolved_root = root.resolve(strict=True)
    after = os.lstat(root)
    if (
        not stat.S_ISDIR(after.st_mode)
        or is_filesystem_link_or_reparse_point(root, metadata=after)
        or not os.path.samestat(before, after)
    ):
        raise ValueError("Git 候选仓库根在解析期间发生变化")
    return _ValidatedRepositoryRoot(
        path=root,
        resolved_path=resolved_root,
        identity=(after.st_dev, after.st_ino),
    )


def _require_stable_repository_root(
    repository_root: _ValidatedRepositoryRoot,
) -> None:
    """复核批次仓库根仍指向初始无链接目录。

    参数:
        repository_root（_ValidatedRepositoryRoot）表示批次建立时保存的仓库根身份快照。

    异常:
        ValueError: 仓库根在批次读取期间消失、变成链接或非目录，或不再指向初始文件系统对象。
        OSError: 仓库根元数据读取失败时原样传播。
    """

    root = repository_root.path
    try:
        current = os.lstat(root)
    except FileNotFoundError as exc:
        raise ValueError("Git 候选仓库根在批次读取期间发生变化") from exc
    if (
        not stat.S_ISDIR(current.st_mode)
        or is_filesystem_link_or_reparse_point(root, metadata=current)
        or (current.st_dev, current.st_ino) != repository_root.identity
    ):
        raise ValueError("Git 候选仓库根在批次读取期间发生变化")


def _validate_candidate_shape(relative_path: Path) -> str:
    """校验仓库相对路径的形态及可显示字符，返回保留原始大小写的登记键。"""
    key = relative_path.as_posix()
    if (
        relative_path.is_absolute()
        or not relative_path.parts
        or any(part in {"", ".", ".."} for part in relative_path.parts)
        or "\\" in key
        or contains_unsafe_visible_text(key)
    ):
        raise ValueError("Git 候选路径不安全")
    return key


@overload
def _validate_existing_candidate(
    repository_root: _ValidatedRepositoryRoot,
    relative_path: Path,
    *,
    allow_missing: Literal[False],
    resolve_path: bool = True,
) -> os.stat_result: ...


@overload
def _validate_existing_candidate(
    repository_root: _ValidatedRepositoryRoot,
    relative_path: Path,
    *,
    allow_missing: Literal[True],
    resolve_path: bool = True,
) -> os.stat_result | None: ...


def _validate_existing_candidate(
    repository_root: _ValidatedRepositoryRoot,
    relative_path: Path,
    *,
    allow_missing: bool,
    resolve_path: bool = True,
) -> os.stat_result | None:
    """相对已解析根复核一个候选的父链、类型、链接数与边界。

    参数:
        repository_root（_ValidatedRepositoryRoot）表示已锁定身份的仓库根。
        relative_path（Path）表示已完成形态校验的仓库相对路径。
        allow_missing（bool）表示候选不存在时是否返回空值而非抛错。
        resolve_path（bool）表示是否执行初次批次登记所需的最终路径解析；批次读取已由初始文件
            身份、逐级链接检查和打开前后身份复核闭合时可关闭。

    返回:
        os.stat_result | None: 现存单链接普通文件的元数据；允许缺失且目标不存在时为空。

    异常:
        FileNotFoundError: ``allow_missing`` 为假且候选不存在。
        ValueError: 仓库根不稳定、父链含链接、候选不是单链接普通文件，或解析后逃逸仓库根。
        OSError: 仓库根、候选父链或目标的元数据读取与严格路径解析失败时原样传播。
    """

    _require_stable_repository_root(repository_root)
    target = repository_root.path / relative_path
    current = repository_root.path
    linked_parent = False
    try:
        for part in relative_path.parts[:-1]:
            current /= part
            if is_filesystem_link_or_reparse_point(current):
                linked_parent = True
                break
        target_status = os.lstat(target)
    except (FileNotFoundError, NotADirectoryError) as exc:
        if allow_missing:
            return None
        raise FileNotFoundError(target) from exc
    if linked_parent or is_filesystem_link_or_reparse_point(target, metadata=target_status):
        raise ValueError(f"Git 候选路径包含链接: {relative_path.as_posix()}")
    if not stat.S_ISREG(target_status.st_mode) or target_status.st_nlink != 1:
        raise ValueError("Git 候选不是普通文件或存在多个硬链接: " f"{relative_path.as_posix()}")
    resolved_target = target.resolve(strict=True) if resolve_path else None
    _require_stable_repository_root(repository_root)
    if resolved_target is not None and not resolved_target.is_relative_to(repository_root.resolved_path):
        raise ValueError(f"Git 候选解析后逃逸仓库根: {relative_path.as_posix()}")
    return target_status


def validated_candidate_batch(
    root: Path,
    candidate_files: Iterable[Path],
) -> ValidatedCandidateBatch:
    """一次解析仓库根并建立现存安全候选闭集。

    参数:
        root（Path）表示候选路径的仓库根。
        candidate_files（Iterable[Path]）表示 Git 或测试注入的仓库相对路径。

    返回:
        ValidatedCandidateBatch: 保持输入顺序的候选路径与批量安全读取入口。

    异常:
        ValueError: 根或候选路径不安全、含链接、硬链接、大小写冲突或解析后越界。
        OSError: 根目录或候选元数据无法读取时原样传播。
    """

    repository_root = _validate_repository_root(root)
    validated: list[Path] = []
    portable_owners: dict[str, str] = {}
    members: dict[str, tuple[Path, os.stat_result]] = {}
    for relative_path in candidate_files:
        key = _validate_candidate_shape(relative_path)
        target_status = _validate_existing_candidate(
            repository_root,
            relative_path,
            allow_missing=True,
        )
        if target_status is None:
            continue
        _record_portable_path_prefixes(relative_path, portable_owners)
        validated.append(relative_path)
        members[key] = (relative_path, target_status)
    return ValidatedCandidateBatch(
        _repository_root=repository_root,
        paths=tuple(validated),
        _members=MappingProxyType(members),
    )


def snapshot_repository_inputs(
    root: Path,
    candidate_files: Iterable[Path],
) -> RepositoryInputSnapshot:
    """稳定读取一批现存仓库输入并保留后续精确复核能力。

    参数:
        root（Path）表示候选路径共同所属的可信仓库根。
        candidate_files（Iterable[Path]）表示需要建立快照的仓库相对路径；不存在的路径与
            :func:`validated_candidate_batch` 一致，不进入返回闭集，由了解业务必需项的调用方判定。

    返回:
        RepositoryInputSnapshot: 同时持有安全候选批次与每个现存输入原始字节的快照。

    异常:
        ValueError: 仓库根、候选路径、父链、文件身份或读取稳定性不符合安全边界。
        OSError: 元数据或文件读取失败时原样传播。
    """

    candidate_batch = validated_candidate_batch(root, candidate_files)
    payloads = MappingProxyType(
        {
            relative_path: candidate_batch.read_bytes(relative_path)
            for relative_path in candidate_batch.paths
        }
    )
    snapshot = RepositoryInputSnapshot(
        paths=candidate_batch.paths,
        payloads=payloads,
        _candidate_batch=candidate_batch,
    )
    snapshot.require_unchanged()
    return snapshot


def _record_portable_path_prefixes(
    relative_path: Path,
    portable_owners: dict[str, str],
) -> None:
    """登记路径每一级前缀并拒绝跨平台大小写冲突。

    参数:
        relative_path（Path）表示已经通过形态与文件系统校验的仓库相对文件。
        portable_owners（dict[str, str]）保存 casefold 前缀到原始拼写的映射。

    异常:
        ValueError: 任一目录前缀或完整文件路径已有不同大小写拼写时抛出。
    """

    for length in range(1, len(relative_path.parts) + 1):
        portable_path = Path(*relative_path.parts[:length]).as_posix()
        portable_key = portable_path.casefold()
        previous_owner = portable_owners.get(portable_key)
        if previous_owner is not None and previous_owner != portable_path:
            raise ValueError("Git 候选目录或文件路径存在跨平台大小写冲突: " f"{previous_owner} / {portable_path}")
        portable_owners[portable_key] = portable_path


def read_validated_candidate_text(
    root: Path,
    relative_path: Path,
    *,
    encoding: str = "utf-8",
) -> str:
    """按指定编码读取并身份复核一个仓库候选文本。

    与 ``Path.read_text`` 的默认文本模式一致，CRLF 和单独 CR 在解码后统一转换为 LF，避免扫描规则
    因宿主 checkout 换行形式不同而产生平台差异。

    参数:
        root（Path）表示候选所属的可信仓库根。
        relative_path（Path）表示已经来自 Git 视图或测试注入的仓库相对路径。
        encoding（str）表示严格解码候选字节所用的字符集。

    返回:
        str: 经身份复核、严格解码并统一为 LF 换行的完整文本。

    异常:
        FileNotFoundError: 候选在验证或读取前后不存在。
        ValueError: 仓库根、候选路径或文件身份无法通过安全校验。
        OSError: 元数据查询、打开或读取候选失败时原样传播。
        UnicodeError: 候选字节无法按 ``encoding`` 严格解码。
    """

    batch = validated_candidate_batch(root, (relative_path,))
    if batch.paths != (relative_path,):
        raise FileNotFoundError(root / relative_path)
    return batch.read_text(relative_path, encoding=encoding)


def classify_governed_text_file(relative_path: Path) -> TextFileClassification | None:
    """从统一扩展名、文件名和路径责任边界分类一个候选文本。

    参数:
        relative_path（Path）表示仓库相对候选路径。

    返回:
        TextFileClassification | None: 非受治理文本返回空；已登记文本返回唯一分类。

    异常:
        RuntimeError: 受治理文本集合与分类映射发生内部漂移时失败关闭。
    """

    if not is_governed_text_file(relative_path):
        return None
    if is_fully_generated_artifact_path(relative_path):
        return TextFileClassification("derived")
    style = _named_header_style(relative_path)
    if style is None:
        style = HEADER_STYLE_BY_EXTENSION.get(relative_path.suffix.casefold())
    if style is not None:
        return TextFileClassification("header", style)
    if relative_path.name in MACHINE_TEXT_FILE_NAMES or relative_path.suffix.casefold() in MACHINE_TEXT_EXTENSIONS:
        return TextFileClassification("machine")
    raise RuntimeError(f"受治理文本缺少唯一分类: {relative_path.as_posix()}")


def git_candidate_batch(
    root: Path = ROOT,
) -> ValidatedCandidateBatch:
    """读取 Git 已跟踪和未忽略文件并建立安全读取批次。

    参数:
        root（Path）表示仓库根目录或具备 Git 元数据的测试根目录。

    返回:
        ValidatedCandidateBatch: 相对 ``root`` 的现存候选闭集及共享根解析的安全读取入口。

    异常:
        subprocess.CalledProcessError: 当 `root` 不是有效 Git 工作区或 Git 文件清单命令失败时抛出。

    副作用:
        启动只读 ``git ls-files`` 子进程读取候选清单，不修改索引或工作树。
    """

    if is_source_archive(root):
        archive = verify_source_archive(root)
        return validated_candidate_batch(root, [Path(name) for name, _ in archive.files])
    result = subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "core.quotePath=false",
            "ls-files",
            "-z",
            "--cached",
            "--others",
            "--exclude-standard",
        ],
        check=True,
        capture_output=True,
        encoding="utf-8",
        env=git_source_environment(root, os.environ),
    )
    candidates = [Path(item) for item in result.stdout.split("\0") if item]
    return validated_candidate_batch(
        root,
        candidates,
    )


def git_candidate_files(root: Path = ROOT) -> list[Path]:
    """读取 Git 已跟踪和未忽略的现存安全候选路径。

    参数:
        root（Path）表示仓库根目录或具备 Git 元数据的测试根目录。

    返回:
        list[Path]: 保持 Git 顺序的候选路径；需要连续读取内容时应使用
            :func:`git_candidate_batch`，避免重复解析仓库根。

    异常:
        subprocess.CalledProcessError: Git 文件清单命令失败时抛出。
        ValueError: 仓库根或任一现存候选不满足安全边界时抛出。
    """

    return list(git_candidate_batch(root).paths)


def is_governed_text_file(relative_path: Path) -> bool:
    """判断候选文件是否属于治理脚本应按 UTF-8 文本读取的文件。

    参数:
        relative_path（Path）表示相对仓库根目录的候选文件路径。

    返回:
        bool: 文件名或扩展名属于统一受控文本集合时返回 `True`，否则返回 `False`。
    """

    return (
        _named_header_style(relative_path) is not None
        or relative_path.name in MACHINE_TEXT_FILE_NAMES
        or relative_path.suffix.lower() in GOVERNED_TEXT_EXTENSIONS
    )


def _named_header_style(path: Path) -> HeaderStyle | None:
    if is_dockerfile_path(path) or path.name.startswith("Caddyfile."):
        return "hash"
    return HEADER_STYLE_BY_FILE_NAME.get(path.name)


def is_dockerfile_path(relative_path: Path) -> bool:
    """判断路径是否使用受支持的 Dockerfile 命名形式。

    参数:
        relative_path（Path）表示仓库相对候选路径。

    返回:
        bool: ``Dockerfile``、``Dockerfile.<variant>`` 或 ``<name>.Dockerfile`` 返回真。
    """

    name = relative_path.name
    return name == "Dockerfile" or name.startswith("Dockerfile.") or relative_path.suffix.casefold() == ".dockerfile"


def content_looks_like_unclassified_text(data: bytes) -> bool:
    """判断未知文件类型的内容是否仍应被视为文本。

    参数:
        data（bytes）表示 Git 候选文件的原始字节。

    返回:
        bool: UTF-8 文本、空文件或带 UTF-16 BOM 的文本返回 ``True``；含 NUL 的普通二进制或无法
        解码的字节返回 ``False``。

    治理:
        该判定只用于决定未知格式候选应进入敏感内容扫描还是按普通二进制跳过，不会把未知文件
        自动加入类型或职责允许清单；带 UTF-16 BOM 的候选会进入扫描入口并按不支持的编码失败关闭。
    """

    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return True
    if b"\0" in data:
        return False
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True
