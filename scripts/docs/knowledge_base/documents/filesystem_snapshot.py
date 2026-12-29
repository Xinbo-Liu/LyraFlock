"""安全读取固定知识库合同目录与发布身份。

本模块负责链接/reparse/hardlink/特殊文件拒绝、目录身份绑定、发布版本核对与读取期变化复核；
不解析 Markdown 合同，也不写摘要清单。历史状态只由 Git 保存，不参与根快照。
"""

from __future__ import annotations

import os
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

from scripts.common.file_identity import is_filesystem_link_or_reparse_point
from scripts.common.generated_documents import RELEASE_MANIFEST_PATH
from scripts.common.release_identity import (
    ReleaseIdentitySnapshot,
    require_document_contract_version,
    snapshot_release_identity,
)
from scripts.common.repository_files import ValidatedCandidateBatch, validated_candidate_batch
from scripts.docs.knowledge_base.documents.checksum_manifest import (
    parse_checksum_manifest,
    verify_manifest_payloads,
)
from scripts.docs.knowledge_base.documents.checksum_manifest import (
    render_checksum_manifest as render_manifest_payload,
)
from scripts.docs.knowledge_base.documents.paths import (
    CANDIDATE_LOCK_PATH,
    CHECKSUM_RELATIVE_PATH,
    CONTRACT_RELATIVE_PATH,
    FROZEN_DOCUMENT_MARKER,
    GOVERNED_CONTRACT_CONTENT_FILES,
    KNOWLEDGE_ROOT_RELATIVE_PATH,
)
from scripts.docs.knowledge_base.schema.primitives import KnowledgePackageError, decode_json_object

_REQUIRED_ROOT_FILES = frozenset({Path("README.md"), Path("architecture_and_selection.md")})
_UTF8_TEXT_SUFFIXES = frozenset({".json", ".md", ".txt"})
_UTF8_BOM = b"\xef\xbb\xbf"


def require_knowledge_version_name(value: object, *, label: str) -> str:
    """返回规范的带 v 三段版本，否则以调用方标签失败关闭。

    参数:
        value（object）表示需要收窄为知识库文档版本的未知值。
        label（str）表示版本格式错误时使用的字段定位名称。

    返回:
        str: 已验证为 ``v主.次.修订`` 形式的规范版本文本。
    """

    try:
        return require_document_contract_version(value, field_name=label)
    except ValueError as exc:
        raise KnowledgePackageError(str(exc)) from exc


@dataclass(frozen=True, slots=True)
class _DirectoryBinding:
    """保存一个无链接真实目录的文件系统身份。"""

    path: Path
    metadata: os.stat_result


@dataclass(frozen=True, slots=True)
class KnowledgeContractSnapshot:
    """保存一次稳定读取形成的内容字节、摘要声明和身份快照。"""

    contract_root: Path
    document_version: str
    content_files: tuple[Path, ...]
    payloads: Mapping[Path, bytes]
    declared_checksums: Mapping[Path, str]
    _candidate_batch: ValidatedCandidateBatch
    _directory_bindings: tuple[_DirectoryBinding, ...]

    def require_unchanged(self) -> None:
        """复核文件字节、目录身份和文件固定集合均未发生变化。"""

        self._candidate_batch.require_unchanged()
        _require_unchanged_directories(self._directory_bindings)
        for relative_path, expected_payload in self.payloads.items():
            if self._candidate_batch.read_bytes(relative_path) != expected_payload:
                raise KnowledgePackageError(f"固定知识库合同文件在读取后发生字节变化: {relative_path.as_posix()}")
        self._candidate_batch.require_unchanged()
        _require_unchanged_directories(self._directory_bindings)
        current_files, _bindings = _discover_contract_files(self.contract_root)
        if current_files != tuple(self.payloads):
            raise KnowledgePackageError("固定知识库合同文件固定集合在读取后发生变化")


@dataclass(frozen=True, slots=True)
class KnowledgeRootSnapshot:
    """保存一次根验证形成的发布身份与固定合同快照。"""

    release_identity: ReleaseIdentitySnapshot
    selected_snapshot: KnowledgeContractSnapshot
    _parent_directory_bindings: tuple[_DirectoryBinding, ...]

    def require_unchanged(self) -> None:
        """统一复核发布身份、固定合同目录和合同字节仍是原快照。"""

        require_knowledge_release_identity_unchanged(self.release_identity)
        require_unchanged_directory_identities(self._parent_directory_bindings)
        _require_unchanged_directories(self._parent_directory_bindings[-1:])
        self.selected_snapshot.require_unchanged()
        if self.selected_snapshot.document_version != self.release_selected_version:
            raise KnowledgePackageError("固定合同版本与发布身份不一致")
        require_knowledge_release_identity_unchanged(self.release_identity)
        require_unchanged_directory_identities(self._parent_directory_bindings)
        _require_unchanged_directories(self._parent_directory_bindings[-1:])
        self.selected_snapshot.require_unchanged()

    @property
    def release_selected_version(self) -> str:
        """返回公共发布身份快照选择的知识库合同版本。

        返回:
            str: ``release/current.json`` 模块版本映射中已验证的知识库合同版本。
        """

        return selected_knowledge_version(self.release_identity)


def selected_knowledge_version(release_identity: ReleaseIdentitySnapshot) -> str:
    """从公共发布身份快照投影唯一知识库合同版本。

    参数:
        release_identity（ReleaseIdentitySnapshot）表示已稳定读取并解析的公共发布身份快照。

    返回:
        str: 发布身份唯一选择且格式有效的知识库合同版本。
    """

    return require_knowledge_version_name(
        release_identity.identity.module_versions.knowledge_base_contract,
        label="module_versions.knowledge_base_contract",
    )


def require_knowledge_release_identity_unchanged(
    release_identity: ReleaseIdentitySnapshot,
) -> None:
    """复用公共快照协议，并把读取期漂移统一转换为知识库领域异常。

    参数:
        release_identity（ReleaseIdentitySnapshot）表示需要复核原始字节和文件身份的发布快照。
    """

    try:
        release_identity.require_unchanged()
    except (OSError, ValueError) as exc:
        raise KnowledgePackageError("知识库发布身份在检查期间发生变化或不可读取") from exc


def snapshot_knowledge_release_identity(repository_root: Path) -> ReleaseIdentitySnapshot:
    """以公共发布身份快照读取知识库版本选择，并转换领域边界异常。

    参数:
        repository_root（Path）表示包含 ``release/current.json`` 的可信仓库根。

    返回:
        ReleaseIdentitySnapshot: 公共发布身份解析结果、原始字节和稳定文件身份快照。

    异常:
        KnowledgePackageError: 发布身份缺失、结构无效或无法形成稳定输入快照。
    """

    try:
        snapshot = snapshot_release_identity(
            repository_root / RELEASE_MANIFEST_PATH,
            repository_root=repository_root,
        )
    except FileNotFoundError as exc:
        raise KnowledgePackageError("仓库缺少 release/current.json 发布身份文件") from exc
    except (OSError, ValueError) as exc:
        raise KnowledgePackageError("知识库发布身份无法形成稳定有效快照") from exc
    selected_knowledge_version(snapshot)
    require_knowledge_release_identity_unchanged(snapshot)
    return snapshot


def _require_safe_directory(path: Path, *, label: str) -> os.stat_result:
    """读取真实目录身份并拒绝缺失、链接或非目录对象。"""

    try:
        metadata = os.lstat(path)
    except OSError as exc:
        raise KnowledgePackageError(f"{label}不可读取") from exc
    if is_filesystem_link_or_reparse_point(path, metadata=metadata) or not stat.S_ISDIR(metadata.st_mode):
        raise KnowledgePackageError(f"{label}必须是无链接真实目录")
    return metadata


def bind_safe_directory_chain(repository_root: Path, relative_directory: Path) -> tuple[_DirectoryBinding, ...]:
    """绑定仓库根到目标相对目录的逐级真实身份。

    参数:
        repository_root（Path）表示调用方信任且必须是真实目录的仓库根。
        relative_directory（Path）表示从仓库根向下解析的安全相对目录。

    返回:
        tuple[_DirectoryBinding, ...]: 从仓库根到目标目录逐级冻结的文件系统身份。
    """

    if relative_directory.is_absolute() or any(part in {"", ".", ".."} for part in relative_directory.parts):
        raise KnowledgePackageError("知识库目录父链必须是安全仓库相对路径")
    current = repository_root
    bindings = [_DirectoryBinding(current, _require_safe_directory(current, label="可信仓库根"))]
    for part in relative_directory.parts:
        current /= part
        bindings.append(_DirectoryBinding(current, _require_safe_directory(current, label="知识库目录父链")))
    return tuple(bindings)


def _discover_contract_files(contract_root: Path) -> tuple[tuple[Path, ...], tuple[_DirectoryBinding, ...]]:
    """递归发现普通单链接文件，并冻结目录身份。"""

    root_metadata = _require_safe_directory(contract_root, label="固定知识库合同根")
    pending = [contract_root]
    directories = [_DirectoryBinding(contract_root, root_metadata)]
    discovered: list[Path] = []
    portable_owners: dict[str, str] = {}
    while pending:
        current = pending.pop()
        with os.scandir(current) as entries:
            frozen_entries = sorted(entries, key=lambda entry: (entry.name.casefold(), entry.name))
        for entry in frozen_entries:
            path = Path(entry.path)
            relative_path = path.relative_to(contract_root)
            for length in range(1, len(relative_path.parts) + 1):
                prefix = Path(*relative_path.parts[:length]).as_posix()
                previous = portable_owners.setdefault(prefix.casefold(), prefix)
                if previous != prefix:
                    raise KnowledgePackageError(f"固定知识库合同路径存在跨平台大小写冲突: {previous} / {prefix}")
            metadata = os.lstat(path)
            if is_filesystem_link_or_reparse_point(path, metadata=metadata):
                raise KnowledgePackageError(f"固定知识库合同禁止链接或 reparse point: {relative_path.as_posix()}")
            if stat.S_ISDIR(metadata.st_mode):
                pending.append(path)
                directories.append(_DirectoryBinding(path, metadata))
            elif not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                raise KnowledgePackageError(f"固定知识库合同只允许单链接普通文件和真实目录: {relative_path.as_posix()}")
            else:
                discovered.append(relative_path)
    return tuple(sorted(discovered, key=lambda path: path.as_posix())), tuple(directories)


def _require_unchanged_directories(bindings: Sequence[_DirectoryBinding]) -> None:
    """复核递归发现目录没有身份或目录时间变化。"""

    for binding in bindings:
        try:
            current = os.lstat(binding.path)
        except OSError as exc:
            raise KnowledgePackageError("固定知识库合同目录在读取期间不可复核") from exc
        if (
            is_filesystem_link_or_reparse_point(binding.path, metadata=current)
            or not stat.S_ISDIR(current.st_mode)
            or not os.path.samestat(binding.metadata, current)
            or binding.metadata.st_mtime_ns != current.st_mtime_ns
        ):
            raise KnowledgePackageError("固定知识库合同目录在读取期间发生身份变化")


def require_unchanged_directory_identities(bindings: Sequence[_DirectoryBinding]) -> None:
    """只复核父链身份，允许受控发布改变目录时间。

    参数:
        bindings（Sequence[_DirectoryBinding]）表示操作开始前冻结的逐级真实目录身份。
    """

    for binding in bindings:
        try:
            current = os.lstat(binding.path)
        except OSError as exc:
            raise KnowledgePackageError("知识库目录父链在操作期间不可复核") from exc
        if (
            is_filesystem_link_or_reparse_point(binding.path, metadata=current)
            or not stat.S_ISDIR(current.st_mode)
            or not os.path.samestat(binding.metadata, current)
        ):
            raise KnowledgePackageError("知识库目录父链在操作期间发生身份变化")


def _decode_contract_text(relative_path: Path, payload: bytes) -> str:
    """严格解码受治理文本，拒绝 BOM 或会被 Git 改写的非 LF 字节。"""

    if payload.startswith(_UTF8_BOM):
        raise KnowledgePackageError(f"固定知识库合同文本禁止 UTF-8 BOM: {relative_path.as_posix()}")
    if b"\r" in payload:
        raise KnowledgePackageError(
            f"固定知识库合同文本必须使用 LF 换行，避免提交后摘要失效: {relative_path.as_posix()}")
    try:
        return payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise KnowledgePackageError(f"固定知识库合同文本不是严格 UTF-8: {relative_path.as_posix()}") from exc


def _validate_contract_shape(
    contract_root: Path,
    package_files: tuple[Path, ...],
    payloads: Mapping[Path, bytes],
    *,
    require_checksum: bool,
    strict_contract: bool,
    expected_document_version: str | None,
) -> tuple[Path, ...]:
    """检查入口文件、子目录 README、固定合同固定集合、编码和冻结标记。"""

    package_set = frozenset(package_files)
    if require_checksum and CHECKSUM_RELATIVE_PATH not in package_set:
        raise KnowledgePackageError("固定知识库合同缺少 SHA256SUMS.txt")
    content_files = tuple(path for path in package_files if path != CHECKSUM_RELATIVE_PATH)
    content_set = frozenset(content_files)
    if not _REQUIRED_ROOT_FILES.issubset(content_set):
        raise KnowledgePackageError("固定知识库合同缺少 README.md 或 architecture_and_selection.md")
    if strict_contract and content_set != GOVERNED_CONTRACT_CONTENT_FILES:
        missing = sorted(GOVERNED_CONTRACT_CONTENT_FILES - content_set, key=lambda path: path.as_posix())
        extra = sorted(content_set - GOVERNED_CONTRACT_CONTENT_FILES, key=lambda path: path.as_posix())
        details = []
        if missing:
            details.append("缺失 " + ", ".join(path.as_posix() for path in missing))
        if extra:
            details.append("多余 " + ", ".join(path.as_posix() for path in extra))
        raise KnowledgePackageError(f"固定合同 {contract_root.name} 文件固定集合不一致：" + "；".join(details))
    nested = {parent for path in content_files for parent in path.parents if parent != Path(".")}
    for directory in sorted(nested, key=lambda path: path.as_posix()):
        if directory / "README.md" not in content_set:
            raise KnowledgePackageError(f"固定知识库合同子目录缺少职责 README: {directory.as_posix()}")
    for relative_path in package_files:
        if relative_path.suffix.casefold() not in _UTF8_TEXT_SUFFIXES:
            continue
        source = _decode_contract_text(relative_path, payloads[relative_path])
        if relative_path.suffix.casefold() == ".md" and source.count(FROZEN_DOCUMENT_MARKER) != 1:
            raise KnowledgePackageError(
                f"冻结 Markdown 必须且只能声明一次 lifecycle marker: {relative_path.as_posix()}"
            )
    if CANDIDATE_LOCK_PATH in payloads:
        try:
            candidate = decode_json_object(payloads[CANDIDATE_LOCK_PATH], label=CANDIDATE_LOCK_PATH.as_posix())
        except ValueError as exc:
            raise KnowledgePackageError(str(exc)) from exc
        expected = contract_root.name if expected_document_version is None else expected_document_version
        if candidate.get("document_version") != expected:
            raise KnowledgePackageError("候选锁 document_version 必须逐字等于发布身份版本")
    return content_files


def snapshot_contract(
    contract_root: Path,
    *,
    require_checksum: bool = True,
    strict_contract: bool = False,
    expected_document_version: str | None = None,
) -> KnowledgeContractSnapshot:
    """稳定读取并验证固定合同的文件身份、结构与可选摘要。
    参数:
        contract_root（Path）表示待读取的固定合同真实目录。
        require_checksum（bool）表示是否要求并逐项验证 SHA256SUMS.txt。
        strict_contract（bool）表示是否应用固定合同固定文件集合。
        expected_document_version（str | None）表示固定合同必须匹配的发布身份版本。
    返回:
        KnowledgeContractSnapshot: 含稳定原始字节、内容固定集合、摘要声明和后续变化复核能力的快照。
    """
    package_files, directory_bindings = _discover_contract_files(contract_root)
    try:
        batch = validated_candidate_batch(contract_root, package_files)
    except ValueError as exc:
        raise KnowledgePackageError(str(exc)) from exc
    if batch.paths != package_files:
        raise KnowledgePackageError("固定知识库合同文件在发现与稳定读取之间发生变化")
    payloads = {relative_path: batch.read_bytes(relative_path) for relative_path in package_files}
    batch.require_unchanged()
    _require_unchanged_directories(directory_bindings)
    content_files = _validate_contract_shape(
        contract_root,
        package_files,
        payloads,
        require_checksum=require_checksum,
        strict_contract=strict_contract,
        expected_document_version=expected_document_version,
    )
    declared: Mapping[Path, str] = MappingProxyType({})
    if require_checksum:
        checksum_source = _decode_contract_text(CHECKSUM_RELATIVE_PATH, payloads[CHECKSUM_RELATIVE_PATH])
        declared = parse_checksum_manifest(checksum_source)
        verify_manifest_payloads(declared, payloads, content_files)
    batch.require_unchanged()
    _require_unchanged_directories(directory_bindings)
    snapshot = KnowledgeContractSnapshot(
        contract_root=contract_root,
        document_version=(
            expected_document_version if expected_document_version is not None else contract_root.name
        ),
        content_files=content_files,
        payloads=MappingProxyType(payloads),
        declared_checksums=declared,
        _candidate_batch=batch,
        _directory_bindings=directory_bindings,
    )
    snapshot.require_unchanged()
    return snapshot


def render_checksum_manifest(
    contract_root: Path,
    *,
    expected_document_version: str | None = None,
) -> tuple[str, KnowledgeContractSnapshot]:
    """从同一稳定快照渲染固定合同摘要清单。
    参数:
        contract_root（Path）表示固定合同固定文件集合所在的真实目录。
        expected_document_version（str | None）表示固定合同必须匹配的发布身份版本。
    返回:
        tuple[str, KnowledgeContractSnapshot]: 新摘要文本及其唯一输入字节快照。
    """
    snapshot = snapshot_contract(
        contract_root,
        require_checksum=False,
        strict_contract=True,
        expected_document_version=expected_document_version,
    )
    return render_manifest_payload(snapshot.payloads, snapshot.content_files), snapshot


def validate_knowledge_root(
    knowledge_root: Path,
    *,
    repository_root: Path | None = None,
) -> KnowledgeRootSnapshot:
    """按发布身份检查唯一固定合同目录。

    参数:
        knowledge_root（Path）表示需要验证的 docs/knowledge_base 精确路径。
        repository_root（Path | None）表示显式可信仓库根；为空时从知识库路径推导。
    返回:
        KnowledgeRootSnapshot: 保留发布身份与固定合同字节的不可拆分快照。
    """
    trusted_root = knowledge_root.parent.parent if repository_root is None else repository_root
    if knowledge_root != trusted_root / KNOWLEDGE_ROOT_RELATIVE_PATH:
        raise KnowledgePackageError("知识库检查根必须精确位于可信仓库 docs/knowledge_base")
    parent_bindings = bind_safe_directory_chain(trusted_root, CONTRACT_RELATIVE_PATH)
    release_identity = snapshot_knowledge_release_identity(trusted_root)
    release_selected_version = selected_knowledge_version(release_identity)
    contract_snapshot = snapshot_contract(
        trusted_root / CONTRACT_RELATIVE_PATH,
        strict_contract=True,
        expected_document_version=release_selected_version,
    )
    root_snapshot = KnowledgeRootSnapshot(
        release_identity=release_identity,
        selected_snapshot=contract_snapshot,
        _parent_directory_bindings=parent_bindings,
    )
    root_snapshot.require_unchanged()
    require_unchanged_directory_identities(parent_bindings)
    return root_snapshot
