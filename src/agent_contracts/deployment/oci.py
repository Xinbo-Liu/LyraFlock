"""共享 OCI layout 与本机 Docker 镜像身份的纯只读验证器。

本模块只消费调用方已经有界读取的 OCI JSON 字节，以及 ``docker image inspect`` 与 ``docker image ls``
的 JSON 输出；它不持有命令执行器、网络客户端或镜像仓库凭据，因此不能 pull、tag 或修改本机镜像。
"""

from __future__ import annotations

import hashlib
import hmac
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from agent_contracts.foundation.strict_json import StrictJsonError, loads_strict_json

_SHA256: Final[re.Pattern[str]] = re.compile(r"sha256:[0-9a-f]{64}")
_REPOSITORY: Final[re.Pattern[str]] = re.compile(
    r"[a-z0-9]+(?:[._-][a-z0-9]+)*(?::[0-9]{1,5})?" r"(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)*"
)
_TAG: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
_OCI_MANIFEST_MEDIA_TYPE: Final[str] = "application/vnd.oci.image.manifest.v1+json"
_OCI_INDEX_MEDIA_TYPE: Final[str] = "application/vnd.oci.image.index.v1+json"
_OCI_CONFIG_MEDIA_TYPE: Final[str] = "application/vnd.oci.image.config.v1+json"
_MAXIMUM_OCI_JSON_BYTES: Final[int] = 16 * 1024 * 1024
_MAXIMUM_OCI_LAYER_BYTES: Final[int] = 8 * 1024 * 1024 * 1024
_OCI_LAYER_MEDIA_TYPES: Final[frozenset[str]] = frozenset(
    {
        "application/vnd.oci.image.layer.v1.tar",
        "application/vnd.oci.image.layer.v1.tar+gzip",
        "application/vnd.oci.image.layer.v1.tar+zstd",
    }
)


class ContainerImageIdentityFailureCodeV1(StrEnum):
    """供窄调用方稳定转换为自身失败码的镜像身份失败分类。"""

    LOCK_INVALID = "container_image_lock_invalid"
    OCI_INDEX_DIGEST_MISMATCH = "oci_index_digest_mismatch"
    OCI_INDEX_INVALID = "oci_index_invalid"
    OCI_LINUX_AMD64_MANIFEST_NOT_UNIQUE = "oci_linux_amd64_manifest_not_unique"
    OCI_MANIFEST_DIGEST_MISMATCH = "oci_manifest_digest_mismatch"
    OCI_MANIFEST_INVALID = "oci_manifest_invalid"
    LOCAL_INSPECTION_INVALID = "local_image_inspection_invalid"
    LOCAL_IMAGE_ID_INVALID = "local_image_id_invalid"
    LOCAL_PLATFORM_MISMATCH = "local_image_platform_mismatch"
    LOCAL_REPO_DIGEST_MISMATCH = "local_image_repo_digest_mismatch"


class ContainerImageIdentityError(ValueError):
    """表示 OCI 或本机镜像事实不符合调用方提供的不可变锁。"""

    def __init__(self, code: ContainerImageIdentityFailureCodeV1) -> None:
        """保存稳定失败分类并把分类值作为异常文本。

        参数:
            code（ContainerImageIdentityFailureCodeV1）表示调用方可安全映射的镜像身份失败分类。
        """

        super().__init__(code.value)
        self.code = code


@dataclass(frozen=True, slots=True)
class LinuxAmd64OciLockV1:
    """锁定一个 OCI index 及其唯一 linux/amd64 manifest。"""

    oci_index_digest: str
    linux_amd64_manifest_digest: str

    def __post_init__(self) -> None:
        """拒绝格式无效的 OCI index 或 linux/amd64 manifest 摘要。"""

        if not (_is_sha256(self.oci_index_digest) and _is_sha256(self.linux_amd64_manifest_digest)):
            raise ContainerImageIdentityError(ContainerImageIdentityFailureCodeV1.LOCK_INVALID)


@dataclass(frozen=True, slots=True)
class LinuxAmd64ManifestLockV1:
    """原来源直接锁定单平台 manifest，不声明不存在的上游 index 身份。"""

    linux_amd64_manifest_digest: str

    def __post_init__(self) -> None:
        """固定平台来源只接受完整 SHA256；平台仍须由 config 实际回核。"""
        if not _is_sha256(self.linux_amd64_manifest_digest):
            raise ContainerImageIdentityError(ContainerImageIdentityFailureCodeV1.LOCK_INVALID)


@dataclass(frozen=True, slots=True)
class LocalLinuxAmd64ImageLockV1:
    """锁定本机 Docker 必须已存在且匹配的 repository@platform-manifest。"""

    immutable_reference: str
    linux_amd64_manifest_digest: str

    def __post_init__(self) -> None:
        """拒绝未与 linux/amd64 manifest 摘要精确绑定的本机镜像引用。"""

        if not _is_sha256(self.linux_amd64_manifest_digest):
            raise ContainerImageIdentityError(ContainerImageIdentityFailureCodeV1.LOCK_INVALID)
        repository, separator, digest = self.immutable_reference.rpartition("@")
        if (
            separator != "@"
            or not repository
            or _REPOSITORY.fullmatch(repository) is None
            or not hmac.compare_digest(digest, self.linux_amd64_manifest_digest)
        ):
            raise ContainerImageIdentityError(ContainerImageIdentityFailureCodeV1.LOCK_INVALID)


def immutable_reference_from_tag_v1(tagged_reference: str, *, manifest_digest: str) -> str:
    """把候选 tag 规范化为 Docker RepoDigests 使用的 repository@manifest。

    参数:
        tagged_reference（str）表示包含合法仓库名与显式 tag 的候选镜像引用。
        manifest_digest（str）表示需要替换 tag 并锁定的 linux/amd64 manifest 摘要。

    返回:
        str: 与 Docker ``RepoDigests`` 逐字可比的 ``repository@sha256`` 引用。
    """

    if not isinstance(tagged_reference, str) or not _is_sha256(manifest_digest) or "@" in tagged_reference:
        raise ContainerImageIdentityError(ContainerImageIdentityFailureCodeV1.LOCK_INVALID)
    slash = tagged_reference.rfind("/")
    colon = tagged_reference.rfind(":")
    if colon <= slash:
        raise ContainerImageIdentityError(ContainerImageIdentityFailureCodeV1.LOCK_INVALID)
    repository = tagged_reference[:colon]
    tag = tagged_reference[colon + 1 :]
    if _REPOSITORY.fullmatch(repository) is None or _TAG.fullmatch(tag) is None:
        raise ContainerImageIdentityError(ContainerImageIdentityFailureCodeV1.LOCK_INVALID)
    return f"{repository}@{manifest_digest}"


def select_local_immutable_reference_v1(manifest_digest: str, image_listing: str | bytes) -> str:
    """从本机有界镜像清单稳定选择匹配引用；同一摘要允许多个下载仓库别名。"""
    if not _is_sha256(manifest_digest):
        raise ContainerImageIdentityError(ContainerImageIdentityFailureCodeV1.LOCK_INVALID)
    references: set[str] = set()
    for line in image_listing.splitlines():
        row = _decode_json(line, code=ContainerImageIdentityFailureCodeV1.LOCAL_INSPECTION_INVALID)
        if not isinstance(row, dict) or row.get("Digest") != manifest_digest:
            continue
        repository = row.get("Repository")
        if isinstance(repository, str) and _REPOSITORY.fullmatch(repository) is not None:
            references.add(f"{repository}@{manifest_digest}")
    if not references:
        raise ContainerImageIdentityError(ContainerImageIdentityFailureCodeV1.LOCAL_REPO_DIGEST_MISMATCH)
    return min(references)


def resolve_linux_amd64_oci_export_v1(
    raw_export_index: bytes,
    *,
    read_index_blob: Callable[[str, int], bytes],
) -> tuple[LinuxAmd64OciLockV1, bytes, int]:
    """从直接索引或 Buildx 单层包装索引选出实际的 linux/amd64 索引。

    读取嵌套 blob 的权限仍归调用方；这里核对 descriptor、字节数、摘要与唯一平台。
    """

    code = ContainerImageIdentityFailureCodeV1.OCI_INDEX_INVALID
    if not isinstance(raw_export_index, bytes) or not 0 < len(raw_export_index) <= _MAXIMUM_OCI_JSON_BYTES:
        raise ContainerImageIdentityError(code)
    outer = _mapping(_decode_json(raw_export_index, code=code), code)
    descriptors = outer.get("manifests")
    if outer.get("schemaVersion") != 2 or not isinstance(descriptors, list) or not descriptors:
        raise ContainerImageIdentityError(code)
    selected = raw_export_index
    if len(descriptors) == 1:
        descriptor = _mapping(descriptors[0], code)
        if descriptor.get("mediaType") == _OCI_INDEX_MEDIA_TYPE:
            if "platform" in descriptor or not _valid_descriptor(
                descriptor,
                allowed_media_types=frozenset({_OCI_INDEX_MEDIA_TYPE}),
                maximum_size=_MAXIMUM_OCI_JSON_BYTES,
            ):
                raise ContainerImageIdentityError(code)
            digest = descriptor["digest"]
            size = descriptor["size"]
            if not isinstance(digest, str) or not isinstance(size, int):  # pragma: no cover - descriptor 已收窄
                raise ContainerImageIdentityError(code)
            selected = read_index_blob(digest, size)
            if (
                not isinstance(selected, bytes)
                or len(selected) != size
                or not hmac.compare_digest(_digest(selected), digest)
            ):
                raise ContainerImageIdentityError(ContainerImageIdentityFailureCodeV1.OCI_INDEX_DIGEST_MISMATCH)
    if selected is raw_export_index and any(
        _mapping(item, code).get("mediaType") == _OCI_INDEX_MEDIA_TYPE for item in descriptors
    ):
        raise ContainerImageIdentityError(code)
    index = _mapping(_decode_json(selected, code=code), code)
    manifests = index.get("manifests")
    if index.get("schemaVersion") != 2 or not isinstance(manifests, list):
        raise ContainerImageIdentityError(code)
    candidates: list[str] = []
    for item in manifests:
        row = _mapping(item, code)
        platform = _mapping(row.get("platform"), code)
        if platform.get("os") == "linux" and platform.get("architecture") == "amd64":
            digest = row.get("digest")
            if not isinstance(digest, str):
                raise ContainerImageIdentityError(code)
            candidates.append(digest)
    if len(candidates) != 1:
        raise ContainerImageIdentityError(ContainerImageIdentityFailureCodeV1.OCI_LINUX_AMD64_MANIFEST_NOT_UNIQUE)
    lock = LinuxAmd64OciLockV1(
        oci_index_digest=_digest(selected),
        linux_amd64_manifest_digest=candidates[0],
    )
    return lock, selected, verify_oci_index_v1(lock, selected)


def verify_oci_index_v1(lock: LinuxAmd64OciLockV1, raw_index: bytes) -> int:
    """重算 index，返回唯一锁定 linux/amd64 manifest 的正字节数。

    参数:
        lock（LinuxAmd64OciLockV1）表示预先冻结的 index 与平台 manifest 摘要。
        raw_index（bytes）表示从离线 OCI layout 有界读取的完整 index 字节。

    返回:
        int: index 内唯一匹配 linux/amd64 平台 manifest 描述符声明的正字节数。
    """

    _require_oci_lock(lock)
    if not isinstance(raw_index, bytes) or not hmac.compare_digest(_digest(raw_index), lock.oci_index_digest):
        raise ContainerImageIdentityError(ContainerImageIdentityFailureCodeV1.OCI_INDEX_DIGEST_MISMATCH)
    index = _mapping(
        _decode_json(raw_index, code=ContainerImageIdentityFailureCodeV1.OCI_INDEX_INVALID),
        ContainerImageIdentityFailureCodeV1.OCI_INDEX_INVALID,
    )
    manifests = index.get("manifests")
    if index.get("schemaVersion") != 2 or not isinstance(manifests, list):
        raise ContainerImageIdentityError(ContainerImageIdentityFailureCodeV1.OCI_INDEX_INVALID)

    linux_amd64: list[Mapping[str, object]] = []
    for item in manifests:
        descriptor = _mapping(item, ContainerImageIdentityFailureCodeV1.OCI_INDEX_INVALID)
        platform = _mapping(
            descriptor.get("platform"),
            ContainerImageIdentityFailureCodeV1.OCI_INDEX_INVALID,
        )
        if platform.get("os") == "linux" and platform.get("architecture") == "amd64":
            if not _valid_descriptor(
                descriptor,
                allowed_media_types=frozenset({_OCI_MANIFEST_MEDIA_TYPE}),
                maximum_size=_MAXIMUM_OCI_JSON_BYTES,
            ):
                raise ContainerImageIdentityError(ContainerImageIdentityFailureCodeV1.OCI_INDEX_INVALID)
            linux_amd64.append(descriptor)
    if len(linux_amd64) != 1 or linux_amd64[0].get("digest") != lock.linux_amd64_manifest_digest:
        raise ContainerImageIdentityError(ContainerImageIdentityFailureCodeV1.OCI_LINUX_AMD64_MANIFEST_NOT_UNIQUE)
    size = linux_amd64[0].get("size")
    if not isinstance(size, int) or isinstance(size, bool):  # pragma: no cover - descriptor 已收窄
        raise ContainerImageIdentityError(ContainerImageIdentityFailureCodeV1.OCI_INDEX_INVALID)
    return size


def verify_oci_manifest_v1(lock: LinuxAmd64OciLockV1 | LinuxAmd64ManifestLockV1, raw_manifest: bytes) -> None:
    """重算锁定 platform manifest，并校验其最小 OCI JSON 结构。

    参数:
        lock（LinuxAmd64OciLockV1 | LinuxAmd64ManifestLockV1）表示经原 index 选中或直接锁定的平台摘要。
        raw_manifest（bytes）表示从离线 OCI layout 有界读取的平台 manifest 完整字节。
    """

    if isinstance(lock, LinuxAmd64ManifestLockV1):
        lock.__post_init__()
    else:
        _require_oci_lock(lock)
    if not isinstance(raw_manifest, bytes) or not hmac.compare_digest(
        _digest(raw_manifest),
        lock.linux_amd64_manifest_digest,
    ):
        raise ContainerImageIdentityError(ContainerImageIdentityFailureCodeV1.OCI_MANIFEST_DIGEST_MISMATCH)
    manifest = _mapping(
        _decode_json(raw_manifest, code=ContainerImageIdentityFailureCodeV1.OCI_MANIFEST_INVALID),
        ContainerImageIdentityFailureCodeV1.OCI_MANIFEST_INVALID,
    )
    config = _mapping(
        manifest.get("config"),
        ContainerImageIdentityFailureCodeV1.OCI_MANIFEST_INVALID,
    )
    layers = manifest.get("layers")
    if (
        manifest.get("schemaVersion") != 2
        or not _valid_descriptor(
            config,
            allowed_media_types=frozenset({_OCI_CONFIG_MEDIA_TYPE}),
            maximum_size=_MAXIMUM_OCI_JSON_BYTES,
        )
        or not isinstance(layers, list)
        or not layers
        or len(layers) > 256
    ):
        raise ContainerImageIdentityError(ContainerImageIdentityFailureCodeV1.OCI_MANIFEST_INVALID)
    # OCI manifest 的 layers 是有序应用序列，允许重复同一空层等内容；仅物理 blob 尺寸必须一致。
    layer_sizes: dict[str, int] = {}
    for value in layers:
        descriptor = _mapping(value, ContainerImageIdentityFailureCodeV1.OCI_MANIFEST_INVALID)
        if not _valid_descriptor(
            descriptor,
            allowed_media_types=_OCI_LAYER_MEDIA_TYPES,
            maximum_size=_MAXIMUM_OCI_LAYER_BYTES,
        ):
            raise ContainerImageIdentityError(ContainerImageIdentityFailureCodeV1.OCI_MANIFEST_INVALID)
        digest, size = descriptor["digest"], descriptor["size"]
        if not isinstance(digest, str) or not isinstance(size, int):  # pragma: no cover - _valid_descriptor 已收窄
            raise ContainerImageIdentityError(ContainerImageIdentityFailureCodeV1.OCI_MANIFEST_INVALID)
        if layer_sizes.setdefault(digest, size) != size:
            raise ContainerImageIdentityError(ContainerImageIdentityFailureCodeV1.OCI_MANIFEST_INVALID)
    if config.get("digest") in layer_sizes:
        raise ContainerImageIdentityError(ContainerImageIdentityFailureCodeV1.OCI_MANIFEST_INVALID)


def verify_local_linux_amd64_image_v1(
    lock: LocalLinuxAmd64ImageLockV1,
    raw_inspection: str | bytes,
) -> None:
    """只读解析单项 image inspect，核对 ID、OS、架构与精确 RepoDigest。

    参数:
        lock（LocalLinuxAmd64ImageLockV1）表示候选合同冻结的本机镜像引用和平台摘要。
        raw_inspection（str | bytes）表示 Docker ``image inspect`` 返回的完整单项 JSON。
    """

    if not isinstance(lock, LocalLinuxAmd64ImageLockV1):
        raise ContainerImageIdentityError(ContainerImageIdentityFailureCodeV1.LOCK_INVALID)
    inspection = _decode_json(
        raw_inspection,
        code=ContainerImageIdentityFailureCodeV1.LOCAL_INSPECTION_INVALID,
    )
    if not isinstance(inspection, list) or len(inspection) != 1:
        raise ContainerImageIdentityError(ContainerImageIdentityFailureCodeV1.LOCAL_INSPECTION_INVALID)
    row = _mapping(inspection[0], ContainerImageIdentityFailureCodeV1.LOCAL_INSPECTION_INVALID)
    image_id = row.get("Id")
    if not isinstance(image_id, str) or not _is_sha256(image_id):
        raise ContainerImageIdentityError(ContainerImageIdentityFailureCodeV1.LOCAL_IMAGE_ID_INVALID)
    operating_system = row.get("Os")
    architecture = row.get("Architecture")
    if operating_system != "linux" or architecture != "amd64":
        raise ContainerImageIdentityError(ContainerImageIdentityFailureCodeV1.LOCAL_PLATFORM_MISMATCH)
    repo_digests = row.get("RepoDigests")
    if (
        not isinstance(repo_digests, list)
        or not repo_digests
        or any(not _is_repository_digest(value) for value in repo_digests)
    ):
        raise ContainerImageIdentityError(ContainerImageIdentityFailureCodeV1.LOCAL_INSPECTION_INVALID)
    normalized = tuple(sorted(repo_digests))
    if len(set(normalized)) != len(normalized) or lock.immutable_reference not in normalized:
        raise ContainerImageIdentityError(ContainerImageIdentityFailureCodeV1.LOCAL_REPO_DIGEST_MISMATCH)


def _require_oci_lock(value: object) -> LinuxAmd64OciLockV1:
    if not isinstance(value, LinuxAmd64OciLockV1):
        raise ContainerImageIdentityError(ContainerImageIdentityFailureCodeV1.LOCK_INVALID)
    return value


def _decode_json(raw: str | bytes, *, code: ContainerImageIdentityFailureCodeV1) -> object:
    if not isinstance(raw, str | bytes):
        raise ContainerImageIdentityError(code)

    try:
        text = raw.decode("utf-8", errors="strict") if isinstance(raw, bytes) else raw
        return loads_strict_json(text)
    except (UnicodeError, StrictJsonError):
        raise ContainerImageIdentityError(code) from None


def _mapping(value: object, code: ContainerImageIdentityFailureCodeV1) -> Mapping[str, object]:
    if not isinstance(value, Mapping) or any(not isinstance(key, str) or not key for key in value):
        raise ContainerImageIdentityError(code)
    return value


def _valid_descriptor(
    value: Mapping[str, object],
    *,
    allowed_media_types: frozenset[str],
    maximum_size: int,
) -> bool:
    """要求 OCI descriptor 具备可回读的媒体类型、摘要和正字节数。"""

    size = value.get("size")
    return (
        value.get("mediaType") in allowed_media_types
        and _is_sha256(value.get("digest"))
        and isinstance(size, int)
        and not isinstance(size, bool)
        and 0 < size <= maximum_size
    )


def _digest(value: bytes) -> str:
    return "sha256:" + hashlib.sha256(value).hexdigest()


def _is_sha256(value: object) -> bool:
    return isinstance(value, str) and _SHA256.fullmatch(value) is not None


def _is_repository_digest(value: object) -> bool:
    if not isinstance(value, str):
        return False
    repository, separator, digest = value.rpartition("@")
    return separator == "@" and _REPOSITORY.fullmatch(repository) is not None and _is_sha256(digest)


__all__ = [
    "ContainerImageIdentityError",
    "ContainerImageIdentityFailureCodeV1",
    "LinuxAmd64OciLockV1",
    "LinuxAmd64ManifestLockV1",
    "LocalLinuxAmd64ImageLockV1",
    "immutable_reference_from_tag_v1",
    "resolve_linux_amd64_oci_export_v1",
    "verify_local_linux_amd64_image_v1",
    "verify_oci_index_v1",
    "verify_oci_manifest_v1",
]
