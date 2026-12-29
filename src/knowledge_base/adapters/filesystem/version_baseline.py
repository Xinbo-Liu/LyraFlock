"""按发布身份选定版本，并从两份 root 管理文件验证知识合同基线。

生产入口不接受版本、摘要或来源路径。测试可以实例化 resolver 并替换完整的两份绝对来源路径；
解析仍执行与生产相同的版本一致性、普通文件、所有权、权限、稳定句柄、大小和摘要校验。
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import stat
import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING or os.name == "posix":
    import fcntl

from agent_contracts.deployment.runtime_layout import (
    KNOWLEDGE_CANDIDATE_LOCK_PATH,
    KNOWLEDGE_VERSION_BASELINE_RUNTIME_PATH,
    KNOWLEDGE_VERSION_MANIFEST_SOURCE_PATH,
)
from agent_contracts.foundation.strict_json import StrictJsonError, loads_strict_json
from agent_contracts.knowledge.primitives import KnowledgeContractError
from host_filesystem.trusted_posix_path import (
    ApprovedIsolatedRootV1,
    TrustedRootDirectoryV1,
    open_trusted_root_parent_v1,
    read_trusted_root_regular_at_v1,
    read_trusted_root_regular_v1,
    verify_trusted_root_directory_v1,
)
from knowledge_base.adapters.embedding_instance import effective_candidate_v1
from knowledge_base.adapters.execution.deployment_paths import PRODUCTION_DEPLOYMENT_PATHS_V1, DeploymentPathsV1
from knowledge_base.domain.build.build_reuse import file_index_inputs_digest
from knowledge_base.domain.foundation.version import (
    KnowledgeContractBaselineV1,
    selected_knowledge_base_contract_version_v1,
)

_CANDIDATE_LOCK_SOURCE: Final[Path] = Path(KNOWLEDGE_CANDIDATE_LOCK_PATH)
_VERSION_MANIFEST_SOURCE: Final[Path] = Path(KNOWLEDGE_VERSION_MANIFEST_SOURCE_PATH)
_RUNTIME_VERSION_BASELINE_RECORD_PATH: Path = Path(KNOWLEDGE_VERSION_BASELINE_RUNTIME_PATH)

_CANDIDATE_LOCK_MAX_BYTES: Final[int] = 1_048_576
_VERSION_MANIFEST_MAX_BYTES: Final[int] = 262_144
_RUNTIME_VERSION_BASELINE_RECORD_MAX_BYTES: Final[int] = 4_096
_SOURCE_MODE: Final[int] = 0o444
_SOURCE_OWNER_UID: Final[int] = 0
_SOURCE_OWNER_GID: Final[int] = 0

_SHA256SUM_LINE: Final[re.Pattern[str]] = re.compile(r"(?P<digest>[0-9a-f]{64})  (?P<name>[A-Za-z0-9][A-Za-z0-9._/-]*)")
_DOCUMENT_VERSION: Final[re.Pattern[str]] = re.compile(r"v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")
_CANDIDATE_LOCK_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "schema_version",
        "document_version",
        "reviewed_at",
        "target_platform",
        "components",
        "model_files",
        "fixed_policies",
        "derived_bindings",
        "forbidden_alternatives",
        "official_sources",
    }
)
_RUNTIME_VERSION_BASELINE_RECORD_FIELDS: Final[frozenset[str]] = frozenset(
    {"document_version", "candidate_lock_digest", "version_manifest_digest", "vector_profile_digest"}
)
_RUNTIME_VERSION_BASELINE_RECORD_THREAD_LOCK: Final = threading.Lock()


class KnowledgeContractBaselineError(RuntimeError):
    """知识合同来源或只读运行记录未满足固定失败合同。"""

    def __init__(self, failure_code: str) -> None:
        """保存不泄露版本文件内容或主机路径的稳定失败分类。

        参数:
            failure_code（str）表示合同来源读取、身份核对或运行记录发布的固定失败码。
        """

        super().__init__(failure_code)
        self.failure_code = failure_code


@dataclass(frozen=True, slots=True)
class _SourceSpecV1:
    """一份固定来源的路径、容量和稳定失败码。"""

    path: Path
    maximum_bytes: int
    failure_code: str
    approved_root: ApprovedIsolatedRootV1 | None = None


class KnowledgeContractBaselineResolverV1:
    """只接受发布身份选版，并用固定两份来源验证，不接受调用方预选结果。"""

    def __init__(
        self,
        *,
        candidate_lock_source: Path = _CANDIDATE_LOCK_SOURCE,
        version_manifest_source: Path = _VERSION_MANIFEST_SOURCE,
        deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
    ) -> None:
        """绑定两份绝对来源；生产零参数构造只会得到合同路径。

        参数:
            candidate_lock_source（Path）表示当前发布候选锁文件的 root 管理绝对路径。
            version_manifest_source（Path）表示当前合同文件 SHA-256 清单的 root 管理绝对路径。
            deployment_paths（DeploymentPathsV1）表示启动前已绑定的宿主路径与批准根能力。
        """

        sources = (candidate_lock_source, version_manifest_source)
        if any(not isinstance(path, Path) or not _is_absolute_source_path_v1(path) for path in sources):
            raise ValueError("知识合同来源必须是两份绝对 Path")
        self._deployment_paths = deployment_paths
        self._candidate_lock = _SourceSpecV1(
            deployment_paths.host_path(candidate_lock_source),
            _CANDIDATE_LOCK_MAX_BYTES,
            "candidate_lock_unreadable",
            deployment_paths.approved_root,
        )
        self._version_manifest = _SourceSpecV1(
            deployment_paths.host_path(version_manifest_source),
            _VERSION_MANIFEST_MAX_BYTES,
            "version_manifest_unreadable",
            deployment_paths.approved_root,
        )

    @property
    def input_paths(self) -> tuple[Path, Path]:
        """公开本读者绑定的两份来源位置，安装变更检测复用它们，不另写路径清单。"""
        return self._candidate_lock.path, self._version_manifest.path

    def resolve(self) -> KnowledgeContractBaselineV1:
        """由发布身份选择版本，再核对两份来源及 exact-bytes 摘要链。

        返回:
            KnowledgeContractBaselineV1: 包含发布身份与文件索引身份的已核验基线。
        """

        candidate_bytes = _read_root_owned_file_v1(self._candidate_lock)
        candidate = _parse_candidate_v1(candidate_bytes)
        candidate_version = _required_text_v1(candidate, "document_version")
        try:
            document_version = selected_knowledge_base_contract_version_v1()
        except ValueError:
            raise KnowledgeContractBaselineError("selected_contract_candidate_version_mismatch") from None
        if not hmac.compare_digest(candidate_version, document_version):
            raise KnowledgeContractBaselineError("selected_contract_candidate_version_mismatch")

        manifest_bytes = _read_root_owned_file_v1(self._version_manifest)
        actual_manifest_digest = _sha256_text(manifest_bytes)
        manifest_entries = _parse_sha256sums_v1(manifest_bytes)
        actual_candidate_digest = _sha256_text(candidate_bytes)
        registered_candidate_digest = manifest_entries.get("candidate-lock.json")
        if registered_candidate_digest is None or not hmac.compare_digest(
            registered_candidate_digest,
            actual_candidate_digest.removeprefix("sha256:"),
        ):
            raise KnowledgeContractBaselineError("candidate_lock_digest_mismatch")

        try:
            profile = file_index_inputs_digest(effective_candidate_v1(candidate, paths=self._deployment_paths))
        except (KeyError, TypeError, ValueError) as error:
            raise KnowledgeContractBaselineError("candidate_lock_unreadable") from error
        return KnowledgeContractBaselineV1(
            document_version=document_version,
            candidate_lock_digest=actual_candidate_digest,
            version_manifest_digest=actual_manifest_digest,
            vector_profile_digest=profile,
        )

    def resolve_and_publish(self) -> KnowledgeContractBaselineV1:
        """重算基线及索引身份；完整一致的现有记录可直接复用。

        返回:
            KnowledgeContractBaselineV1: 已与固定运行记录原子发布或精确复用的当前知识合同基线。
        """

        baseline = self.resolve()
        _adopt_or_publish_runtime_version_baseline_record_v1(baseline, deployment_paths=self._deployment_paths)
        return baseline


def resolve_knowledge_contract_baseline_v1() -> KnowledgeContractBaselineV1:
    """使用唯一生产路径解析版本；函数不接受调用方版本、摘要或路径。

    返回:
        KnowledgeContractBaselineV1: 从两份合同路径和发布真源独立核验得到的知识合同基线。
    """

    return KnowledgeContractBaselineResolverV1().resolve()


def read_runtime_version_baseline_record_v1(
    *,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> KnowledgeContractBaselineV1:
    """从固定运行路径读取规范且 root 只读的发布身份与文件索引身份。

    参数:
        deployment_paths（DeploymentPathsV1）表示部署方预先绑定的宿主映射；生产调用与容器内调用使用默认路径。

    返回:
        KnowledgeContractBaselineV1: 通过权限、普通文件和规范字节检查的运行基线记录。
    """

    raw = _read_root_owned_file_v1(
        _SourceSpecV1(
            deployment_paths.host_path(_RUNTIME_VERSION_BASELINE_RECORD_PATH),
            _RUNTIME_VERSION_BASELINE_RECORD_MAX_BYTES,
            "runtime_version_baseline_record_unavailable_or_invalid",
            deployment_paths.approved_root,
        )
    )
    return _parse_runtime_version_baseline_record_v1(raw)


def _parse_runtime_version_baseline_record_v1(raw: bytes) -> KnowledgeContractBaselineV1:
    """把已可信读取的字节解析为字段完整且已规范化的运行版本记录。"""

    try:
        document = _decode_json_object_v1(raw)
        _require_exact_fields_v1(document, _RUNTIME_VERSION_BASELINE_RECORD_FIELDS)
        baseline = KnowledgeContractBaselineV1(
            document_version=_required_text_v1(document, "document_version"),
            candidate_lock_digest=_required_text_v1(document, "candidate_lock_digest"),
            version_manifest_digest=_required_text_v1(document, "version_manifest_digest"),
            vector_profile_digest=_required_text_v1(document, "vector_profile_digest"),
        )
        if not hmac.compare_digest(baseline.runtime_bytes, raw):
            raise ValueError("运行版本记录不是 RFC 8785 exact bytes")
    except (KnowledgeContractError, TypeError, ValueError):
        raise KnowledgeContractBaselineError("runtime_version_baseline_record_unavailable_or_invalid") from None
    return baseline


def _adopt_or_publish_runtime_version_baseline_record_v1(
    baseline: KnowledgeContractBaselineV1,
    *,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> None:
    """串行复用完整运行记录；仅在路径确实不存在时执行一次 create-new。"""

    with _runtime_version_baseline_record_publish_lock_v1(deployment_paths=deployment_paths) as (parent, leaf):
        if _adopt_existing_runtime_version_baseline_record_v1(baseline, parent=parent, leaf=leaf):
            return
        _write_runtime_version_baseline_record_v1(
            baseline.runtime_bytes,
            parent=parent,
            leaf=leaf,
        )


def _adopt_existing_runtime_version_baseline_record_v1(
    baseline: KnowledgeContractBaselineV1,
    *,
    parent: TrustedRootDirectoryV1,
    leaf: str,
) -> bool:
    """稳定读取完整运行记录，并与本次两份直接来源的结果逐字节比较一致。"""

    try:
        raw = read_trusted_root_regular_at_v1(
            parent,
            leaf,
            mode=_SOURCE_MODE,
            maximum_bytes=_RUNTIME_VERSION_BASELINE_RECORD_MAX_BYTES,
        )
        existing = _parse_runtime_version_baseline_record_v1(raw)
    except (KnowledgeContractBaselineError, OSError):
        try:
            os.stat(leaf, dir_fd=parent.descriptor, follow_symlinks=False)
        except FileNotFoundError:
            return False
        except OSError:
            pass
        raise
    if not hmac.compare_digest(existing.runtime_bytes, baseline.runtime_bytes):
        raise KnowledgeContractBaselineError("runtime_version_baseline_record_unavailable_or_invalid")
    return True


@contextmanager
def _runtime_version_baseline_record_publish_lock_v1(
    *,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> Iterator[tuple[TrustedRootDirectoryV1, str]]:
    """同进程串行发布，并在 POSIX 上锁定固定父目录覆盖并发 launcher。"""

    with _RUNTIME_VERSION_BASELINE_RECORD_THREAD_LOCK:
        failure_code = "runtime_version_baseline_record_unavailable_or_invalid"
        try:
            with open_trusted_root_parent_v1(
                deployment_paths.host_path(_RUNTIME_VERSION_BASELINE_RECORD_PATH),
                **({"approved_root": deployment_paths.approved_root} if deployment_paths.approved_root else {}),
            ) as (parent, leaf):
                if os.name == "posix":
                    fcntl.flock(parent.descriptor, fcntl.LOCK_EX)
                try:
                    verify_trusted_root_directory_v1(parent)
                    yield parent, leaf
                    verify_trusted_root_directory_v1(parent)
                finally:
                    if os.name == "posix":
                        with suppress(OSError):
                            fcntl.flock(parent.descriptor, fcntl.LOCK_UN)
        except KnowledgeContractBaselineError:
            raise
        except OSError:
            raise KnowledgeContractBaselineError(failure_code) from None


def _read_root_owned_file_v1(spec: _SourceSpecV1) -> bytes:
    """复用逐层可信父目录原语读取一份 root 只读普通文件。"""

    try:
        if spec.approved_root is None:
            return read_trusted_root_regular_v1(spec.path, mode=_SOURCE_MODE, maximum_bytes=spec.maximum_bytes)
        return read_trusted_root_regular_v1(
            spec.path,
            mode=_SOURCE_MODE,
            maximum_bytes=spec.maximum_bytes,
            approved_root=spec.approved_root,
        )
    except (OSError, OverflowError, TypeError, ValueError):
        raise KnowledgeContractBaselineError(spec.failure_code) from None


def _parse_candidate_v1(raw: bytes) -> dict[str, object]:
    """校验候选锁外层与文档版本，供身份及索引配置共用一次解码。"""

    try:
        document = _decode_json_object_v1(raw)
        _require_exact_fields_v1(document, _CANDIDATE_LOCK_FIELDS)
        if type(document["schema_version"]) is not int or document["schema_version"] != 1:
            raise ValueError("候选锁 schema_version 无效")
        version = _required_text_v1(document, "document_version")
        if _DOCUMENT_VERSION.fullmatch(version) is None:
            raise ValueError("候选锁 document_version 无效")
    except (TypeError, ValueError):
        raise KnowledgeContractBaselineError("candidate_lock_unreadable") from None
    return document


def _parse_sha256sums_v1(raw: bytes) -> dict[str, str]:
    """解析严格小写双空格 SHA256SUMS，并拒绝别名与重复条目。"""

    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError:
        raise KnowledgeContractBaselineError("version_manifest_unreadable") from None
    if not text.endswith("\n") or "\r" in text:
        raise KnowledgeContractBaselineError("version_manifest_unreadable")
    entries: dict[str, str] = {}
    for line in text[:-1].split("\n"):
        match = _SHA256SUM_LINE.fullmatch(line)
        if match is None:
            raise KnowledgeContractBaselineError("version_manifest_unreadable")
        name = match.group("name")
        path = PurePosixPath(name)
        if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts) or name in entries:
            raise KnowledgeContractBaselineError("version_manifest_unreadable")
        entries[name] = match.group("digest")
    if not entries:
        raise KnowledgeContractBaselineError("version_manifest_unreadable")
    return entries


def _decode_json_object_v1(raw: bytes) -> dict[str, object]:
    """在字节入口严格解码 UTF-8，并将严格 JSON 失败映射为本边界异常。"""

    try:
        value = loads_strict_json(raw.decode("utf-8", errors="strict"))
    except (UnicodeError, StrictJsonError):
        raise ValueError("JSON 无法严格解码") from None
    if not isinstance(value, dict):
        raise ValueError("JSON 顶层必须是对象")
    return value


def _require_exact_fields_v1(document: Mapping[str, object], expected: frozenset[str]) -> None:
    """拒绝缺字段、兼容别名和未登记扩展字段。"""

    if set(document) != expected:
        raise ValueError("JSON 字段不等于固定字段集合")


def _required_text_v1(document: Mapping[str, object], field_name: str) -> str:
    """读取必需非空文本，不执行字符串化兼容。"""

    value = document.get(field_name)
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field_name} 必须为非空文本")
    return value


def _sha256_text(raw: bytes) -> str:
    """返回 exact bytes 的小写带算法前缀 SHA-256。"""

    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _write_runtime_version_baseline_record_v1(
    payload: bytes,
    *,
    parent: TrustedRootDirectoryV1,
    leaf: str,
) -> None:
    """在已锁定可信父句柄下 create-new、单写并重新读取运行版本记录。"""

    failure_code = "runtime_version_baseline_record_unavailable_or_invalid"
    _require_posix_version_baseline_record_write_primitives_v1(failure_code)
    if not payload or len(payload) > _RUNTIME_VERSION_BASELINE_RECORD_MAX_BYTES:
        raise KnowledgeContractBaselineError(failure_code)

    descriptor: int | None = None
    created_identity: os.stat_result | None = None
    write_failed = False
    try:
        flags = (
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | int(getattr(os, "O_NOFOLLOW", 0)) | int(getattr(os, "O_CLOEXEC", 0))
        )
        verify_trusted_root_directory_v1(parent)
        descriptor = os.open(leaf, flags, _SOURCE_MODE, dir_fd=parent.descriptor)
        created_identity = os.fstat(descriptor)
        fchown = vars(os)["fchown"]
        fchmod = vars(os)["fchmod"]
        fchown(descriptor, _SOURCE_OWNER_UID, _SOURCE_OWNER_GID)
        fchmod(descriptor, _SOURCE_MODE)
        if os.write(descriptor, payload) != len(payload):
            raise OSError("运行版本记录未完成单次写入")
        os.fsync(descriptor)
        final_identity = os.fstat(descriptor)
        _validate_runtime_version_baseline_record_metadata_v1(final_identity)
        if final_identity.st_size != len(payload):
            raise OSError("运行版本记录大小不一致")
        created_identity = final_identity
    except (OSError, OverflowError, TypeError, ValueError):
        write_failed = True
    finally:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                write_failed = True
    if write_failed:
        _remove_created_version_baseline_record_v1(parent, leaf, created_identity)
        raise KnowledgeContractBaselineError(failure_code)
    try:
        os.fsync(parent.descriptor)
        verify_trusted_root_directory_v1(parent)
        named = os.stat(leaf, dir_fd=parent.descriptor, follow_symlinks=False)
        if created_identity is None or not os.path.samestat(created_identity, named):
            raise OSError("运行版本记录路径换绑")
        _validate_runtime_version_baseline_record_metadata_v1(named)
        readback = read_trusted_root_regular_at_v1(
            parent,
            leaf,
            mode=_SOURCE_MODE,
            maximum_bytes=_RUNTIME_VERSION_BASELINE_RECORD_MAX_BYTES,
        )
        if not hmac.compare_digest(readback, payload):
            raise OSError("重新读取的运行版本记录字节不一致")
        verify_trusted_root_directory_v1(parent)
    except (OSError, TypeError, ValueError):
        _remove_created_version_baseline_record_v1(parent, leaf, created_identity)
        raise KnowledgeContractBaselineError(failure_code) from None


def _remove_created_version_baseline_record_v1(
    parent: TrustedRootDirectoryV1,
    leaf: str,
    created_identity: os.stat_result | None,
) -> None:
    """只按同一可信父句柄清理由本次 O_EXCL 创建且 inode 一致的记录。"""

    if created_identity is None:
        return
    with suppress(OSError):
        verify_trusted_root_directory_v1(parent)
        named = os.stat(leaf, dir_fd=parent.descriptor, follow_symlinks=False)
        if os.path.samestat(created_identity, named):
            os.unlink(leaf, dir_fd=parent.descriptor)
            os.fsync(parent.descriptor)
            verify_trusted_root_directory_v1(parent)


def _validate_runtime_version_baseline_record_metadata_v1(metadata: os.stat_result) -> None:
    """要求新运行版本记录为 root:root、0444、单链接且容量非空有界。"""

    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_nlink != 1
        or metadata.st_uid != _SOURCE_OWNER_UID
        or metadata.st_gid != _SOURCE_OWNER_GID
        or stat.S_IMODE(metadata.st_mode) != _SOURCE_MODE
        or not 0 < metadata.st_size <= _RUNTIME_VERSION_BASELINE_RECORD_MAX_BYTES
    ):
        raise OSError("运行版本记录元数据无效")


def _require_posix_version_baseline_record_write_primitives_v1(failure_code: str) -> None:
    """缺少运行记录 create-new 所需描述符原语或 root 身份时失败关闭。"""

    names = ("O_NOFOLLOW", "O_CLOEXEC", "fchown", "fchmod", "geteuid")
    if os.name != "posix" or any(not hasattr(os, name) for name in names):
        raise KnowledgeContractBaselineError(failure_code)
    geteuid = vars(os)["geteuid"]
    if geteuid() != _SOURCE_OWNER_UID:
        raise KnowledgeContractBaselineError(failure_code)


def _is_absolute_source_path_v1(path: Path) -> bool:
    """同时识别宿主绝对路径和测试进程中的合同 POSIX 绝对路径。"""

    return path.is_absolute() or path.as_posix().startswith("/")
