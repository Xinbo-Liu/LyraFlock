"""从原锁解释 OCI 组件来源、平台和唯一物理文件，回读本地布局与层内容。"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from scripts.assets.files import asset_path
from scripts.assets.groups import AssetFile, AssetGroup, AssetReference
from scripts.assets.locked_inputs import (
    CANDIDATE_LOCK_PATH,
    AssetPreparationError,
    KnowledgeCandidate,
    canonical_digest,
    decode_json,
    read_bytes,
    read_json,
    regular_digest,
    require_sha256,
    safe_relative_path,
)

if TYPE_CHECKING:
    from agent_contracts.deployment.oci import LinuxAmd64ManifestLockV1, LinuxAmd64OciLockV1


@dataclass(frozen=True, slots=True)
class ComponentSource:
    """原 index 或固定单平台 manifest 来源；可变 tag 只定位仓库。"""

    component: str
    reference: str
    index_digest: str | None
    manifest_digest: str | None

    def __post_init__(self) -> None:
        """无原 index 时必须已锁平台 manifest，不接受两种身份同时缺失。"""
        if self.index_digest is None and self.manifest_digest is None:
            raise AssetPreparationError("component_reference_mismatch")
        for digest in (self.index_digest, self.manifest_digest):
            if digest is not None:
                require_sha256(digest)


@dataclass(frozen=True, slots=True)
class ComponentBlob:
    """由已验证 manifest 唯一派生的原始 blob 摘要和精确尺寸。"""

    digest: str
    size: int


def _component_registry_reference(immutable: str) -> str:
    """按 Docker 引用规则展开默认仓库；ORAS 自身不会替短名选择 Docker Hub。"""
    repository, digest = immutable.rsplit("@", 1)
    first, separator, remainder = repository.partition("/")
    if not separator or ("." not in first and ":" not in first and first != "localhost"):
        repository = "registry-1.docker.io/" + (repository if separator else "library/" + repository)
    elif first in {"docker.io", "index.docker.io", "registry-1.docker.io"}:
        repository = "registry-1.docker.io/" + (remainder if "/" in remainder else "library/" + remainder)
    return repository + "@" + digest


def build_component_inputs(
    inputs: KnowledgeCandidate,
) -> tuple[tuple[AssetReference, ...], tuple[ComponentSource, ...]]:
    """原两镜像 owner 只投影基础镜像与实际 Restic 来源，不捎带全部知识组件。"""
    from agent_contracts.deployment.oci import immutable_reference_from_tag_v1
    from scripts.knowledge_base.import_worker_image_build_inputs import parse_import_worker_image_build_inputs_v1

    path = CANDIDATE_LOCK_PATH
    candidate = inputs.document
    locked = parse_import_worker_image_build_inputs_v1(inputs.raw, inputs.manifest)
    project_pointer = f"derived_bindings/{locked.project.binding_id}/build_inputs"
    parser_pointer = f"derived_bindings/{locked.parser.binding_id}/build_inputs"
    project = candidate["derived_bindings"][locked.project.binding_id]["build_inputs"]
    parser = candidate["derived_bindings"][locked.parser.binding_id]["build_inputs"]
    refs = [
        AssetReference.from_value(path, project_pointer + "/base_image", project["base_image"]),
        AssetReference.from_value(path, parser_pointer + "/base_image_reference", parser["base_image_reference"]),
        AssetReference.from_value(
            path, parser_pointer + "/base_image_linux_amd64_manifest_digest",
            parser["base_image_linux_amd64_manifest_digest"],
        ),
        AssetReference.from_value(
            path, project_pointer + "/runtime_tools/component_ref", project["runtime_tools"]["component_ref"],
        ),
    ]
    sources = []
    seen: set[tuple[str, str]] = set()
    for component, image in (("project-base", locked.project), ("parser-base", locked.parser)):
        identity = (image.base_image_reference, image.base_image_manifest_digest)
        if identity in seen:
            continue
        seen.add(identity)
        reference = immutable_reference_from_tag_v1(identity[0], manifest_digest=identity[1])
        sources.append(ComponentSource(component, _component_registry_reference(reference), None, identity[1]))
    tools = locked.project.runtime_tools
    artifact = candidate["components"][tools.component_id]["artifact"]
    if (artifact.get("kind") != "oci_image" or artifact["oci_index_digest"] != tools.oci_index_digest
            or artifact["linux_amd64_manifest_digest"] != tools.manifest_digest):
        raise AssetPreparationError("component_reference_mismatch")
    refs.append(AssetReference.from_value(path, f"components/{tools.component_id}/artifact", artifact))
    reference = immutable_reference_from_tag_v1(artifact["reference"], manifest_digest=tools.oci_index_digest)
    sources.append(ComponentSource(tools.component_id, _component_registry_reference(reference),
                                   tools.oci_index_digest, tools.manifest_digest))
    return tuple(refs), tuple(sources)


def component_sources(
    group: AssetGroup,
    source_root: Path,
    *,
    candidate_lock: Path | None = None,
    version_manifest: Path | None = None,
    reader: Callable[[Path], bytes] | None = None,
) -> tuple[ComponentSource, ...]:
    """统一解析准备与物化所需的原锁引用，不另存组件来源表。

    参数:
        group（AssetGroup）表示已规划的 Linux OCI 引用组。
        source_root（Path）表示仓库原锁根。
        candidate_lock（Path | None）表示可选的正式候选原件位置。
        version_manifest（Path | None）表示候选原件的版本摘要清单。
    返回:
        tuple[ComponentSource, ...]: 逐片段核验后的不可变来源元数据。
    """
    from agent_contracts.deployment.container import DEPLOYMENT_RUNTIME_EXTERNAL_IMAGE_KEYS
    from agent_contracts.deployment.oci import (
        ContainerImageIdentityError,
        LocalLinuxAmd64ImageLockV1,
        immutable_reference_from_tag_v1,
    )

    if not group.references or group.platform != "linux/amd64":
        raise AssetPreparationError("component_group_invalid")
    if any(reference.selector.startswith("derived_bindings/") for reference in group.references):
        inputs = KnowledgeCandidate.read(source_root, candidate_lock, version_manifest, reader=reader)
        refs, sources = build_component_inputs(inputs)
        expected = AssetGroup.from_inputs(group.platform, group.module, (), refs)
        if group.references != expected.references or group.input_id != expected.input_id:
            raise AssetPreparationError("component_reference_mismatch")
        return sources
    candidate: dict[str, Any] | None = None
    supply: dict[str, Any] | None = None
    result: list[ComponentSource] = []
    try:
        for reference in group.references:
            parts = reference.selector.split("/")
            if (
                reference.source_lock == "release/supply-chain.lock.json"
                and len(parts) == 2
                and (parts[0] == "container_images" or parts == ["deployment_tools", "buildkit_image"])
            ):
                if supply is None:
                    supply = read_json(source_root / reference.source_lock, reader=reader)
                value = supply[parts[0]][parts[1]]
                if not isinstance(value, str) or canonical_digest(value) != reference.digest:
                    raise AssetPreparationError("component_reference_mismatch")
                tagged, separator, index_digest = value.rpartition("@")
                if not separator:
                    raise AssetPreparationError("component_reference_mismatch")
                component = "buildkit" if parts[1] == "buildkit_image" else parts[1]
                manifest_digest = None
                if parts[0] == "container_images" and component in DEPLOYMENT_RUNTIME_EXTERNAL_IMAGE_KEYS:
                    lock = LocalLinuxAmd64ImageLockV1(value, index_digest)
                    result.append(ComponentSource(
                        component, _component_registry_reference(lock.immutable_reference),
                        None, lock.linux_amd64_manifest_digest,
                    ))
                    continue
            elif (
                reference.source_lock == CANDIDATE_LOCK_PATH
                and len(parts) == 3 and parts[0] == "components" and parts[2] == "artifact"
            ):
                if candidate is None:
                    candidate = KnowledgeCandidate.read(
                        source_root, candidate_lock, version_manifest, reader=reader,
                    ).document
                component = parts[1]
                artifact = candidate["components"][component]["artifact"]
                if artifact["kind"] != "oci_image" or canonical_digest(artifact) != reference.digest:
                    raise AssetPreparationError("component_reference_mismatch")
                tagged, index_digest = artifact["reference"], artifact["oci_index_digest"]
                manifest_digest = artifact["linux_amd64_manifest_digest"]
                require_sha256(manifest_digest)
            else:
                raise AssetPreparationError("component_group_invalid")
            if not safe_relative_path(component) or "/" in component:
                raise AssetPreparationError("component_group_invalid")
            immutable = immutable_reference_from_tag_v1(tagged, manifest_digest=index_digest)
            result.append(ComponentSource(
                component, _component_registry_reference(immutable), index_digest, manifest_digest
            ))
    except (KeyError, TypeError, ContainerImageIdentityError) as error:
        raise AssetPreparationError("component_reference_mismatch") from error
    if len({item.component for item in result}) != len(result):
        raise AssetPreparationError("component_group_invalid")
    return tuple(result)


def component_index(source: ComponentSource, raw: bytes) -> tuple[LinuxAmd64OciLockV1, int]:
    """从上游 index 或本地定位文件选择唯一 Linux 平台，并核原锁固定摘要。

    参数:
        source（ComponentSource）表示原锁投影的上游 index 或固定平台 manifest 摘要。
        raw（bytes）表示同次有界读取的上游 index 或本地定位文件字节。
    返回:
        tuple[LinuxAmd64OciLockV1, int]: 同一公共 OCI 验证器认可的平台锁与 manifest 大小。
    """
    from agent_contracts.deployment.oci import ContainerImageIdentityError, LinuxAmd64OciLockV1, verify_oci_index_v1

    if source.index_digest is not None and hashlib.sha256(raw).hexdigest() != require_sha256(source.index_digest):
        raise AssetPreparationError("hash_mismatch")
    try:
        document = decode_json(raw)
        if source.index_digest is None and len(document.get("manifests", ())) != 1:
            raise AssetPreparationError("oci_platform_ambiguous")
        choices = [
            item for item in document.get("manifests", ())
            if item.get("platform", {}).get("os") == "linux"
            and item.get("platform", {}).get("architecture") == "amd64"
        ]
        if len(choices) != 1:
            raise AssetPreparationError("oci_platform_ambiguous")
        # 无上游 index 锁时，此摘要只绑定当次本地定位文件；平台身份来自原 manifest 锁。
        lock = LinuxAmd64OciLockV1(source.index_digest or "sha256:" + hashlib.sha256(raw).hexdigest(),
                                  source.manifest_digest or choices[0]["digest"])
        return lock, verify_oci_index_v1(lock, raw)
    except ContainerImageIdentityError as error:
        raise AssetPreparationError(error.code.value) from error
    except (AttributeError, KeyError, TypeError) as error:
        raise AssetPreparationError("oci_index_invalid") from error


def component_blobs(
    lock: LinuxAmd64OciLockV1 | LinuxAmd64ManifestLockV1, raw: bytes,
) -> tuple[ComponentBlob, tuple[ComponentBlob, ...]]:
    """从已核验的 manifest 提取物理 blob，重复引用的层只需准备一份。

    参数:
        lock（LinuxAmd64OciLockV1 | LinuxAmd64ManifestLockV1）表示原 index 选中或直接锁定的平台 manifest。
        raw（bytes）表示完整有界 manifest 原字节。
    返回:
        tuple[ComponentBlob, tuple[ComponentBlob, ...]]: config 和按首次出现顺序排列的唯一层文件。
    """
    from agent_contracts.deployment.oci import ContainerImageIdentityError, verify_oci_manifest_v1

    try:
        verify_oci_manifest_v1(lock, raw)
    except ContainerImageIdentityError as error:
        raise AssetPreparationError(error.code.value) from error
    document = decode_json(raw)
    config = document["config"]
    layers = dict.fromkeys(ComponentBlob(item["digest"], item["size"]) for item in document["layers"])
    return ComponentBlob(config["digest"], config["size"]), tuple(layers)


def component_layout_index(source: ComponentSource, manifest: bytes) -> bytes:
    """仅为固定平台 manifest 生成本地 OCI 定位文件，不声明或伪造上游 index 字节。

    参数:
        source（ComponentSource）表示没有原 index、直接锁定平台 manifest 的来源。
        manifest（bytes）表示同摘要实际取得的原完整 manifest 字节。
    返回:
        bytes: 规范单平台布局 index，供本地 OCI 工具定位原 manifest。
    """
    from agent_contracts.deployment.oci import LinuxAmd64ManifestLockV1

    if source.index_digest is not None or source.manifest_digest is None:
        raise AssetPreparationError("component_reference_mismatch")
    component_blobs(LinuxAmd64ManifestLockV1(source.manifest_digest), manifest)
    media_type = decode_json(manifest).get("mediaType", "application/vnd.oci.image.manifest.v1+json")
    return json.dumps({"schemaVersion": 2, "manifests": [{
        "mediaType": media_type, "digest": source.manifest_digest,
        "size": len(manifest), "platform": {"os": "linux", "architecture": "amd64"},
    }]}, sort_keys=True, separators=(",", ":")).encode()


def materialize_component_source(
    source: ComponentSource,
    source_group_root: Path,
    *, verify_payload: bool = True, reader: Callable[[Path], bytes] | None = None,
) -> tuple[LinuxAmd64OciLockV1, tuple[AssetFile, ...]]:
    """解释原锁组件的 OCI 闭包；完整模式核验载荷，轻量模式仅核元数据。

    文件清单按相对路径排序，读取范围仅限当前组件。

    参数:
        source（ComponentSource）表示从原锁解析并校验的单个组件来源。
        source_group_root（Path）表示组内以组件名分目录的 OCI 原件根。
        verify_payload（bool）为假时仍核 index/manifest/config，只从原描述符展开层身份。
        reader 表示 OCI index、manifest、config 与布局文件的固定字节读取器；为空时稳定读取对应文件，层正文不经此读取器。
    """
    files: dict[str, AssetFile] = {}

    def consume(relative: str, digest: str | None = None, size: int | None = None) -> bytes:
        path = asset_path(source_group_root, relative)
        # index/config/layout 有界保留字节，layer 只流式计算摘要。
        captured: list[bytes] = []
        if reader is not None and size is None:
            captured.append(read_bytes(path, reader=reader))
            actual = hashlib.sha256(captured[0]).hexdigest()
        else:
            actual = regular_digest(
                path,
                maximum_bytes=size if size is not None else 16 * 1024**2,
                captured=captured if size is None else None,
                expected_bytes=size,
            )
        if digest is not None and actual != require_sha256(digest):
            raise AssetPreparationError("hash_mismatch")
        actual_size = size if size is not None else sum(map(len, captured))
        files[relative] = AssetFile(relative, actual, maximum_bytes=actual_size)
        return b"".join(captured)

    component = source.component
    index = consume(f"{component}/index.json", source.index_digest)
    lock, manifest_size = component_index(source, index)
    manifest_raw = consume(
        f"{component}/blobs/sha256/{lock.linux_amd64_manifest_digest[7:]}", lock.linux_amd64_manifest_digest
    )
    if len(manifest_raw) != manifest_size:
        raise AssetPreparationError("size_mismatch")
    config, layers = component_blobs(lock, manifest_raw)
    config_raw = consume(f"{component}/blobs/sha256/{config.digest[7:]}", config.digest)
    config_document = decode_json(config_raw)
    if (
        len(config_raw) != config.size
        or config_document.get("os") != "linux"
        or config_document.get("architecture") != "amd64"
    ):
        raise AssetPreparationError("platform_mismatch")
    for layer in layers:
        relative = f"{component}/blobs/sha256/{layer.digest[7:]}"
        if verify_payload:
            consume(relative, layer.digest, layer.size)
        else:
            files[relative] = AssetFile(relative, require_sha256(layer.digest), maximum_bytes=layer.size)
    if decode_json(consume(f"{component}/oci-layout")) != {"imageLayoutVersion": "1.0.0"}:
        raise AssetPreparationError("oci_layout_invalid")
    return lock, tuple(sorted(files.values(), key=lambda item: item.relative_path))


def materialize_component_group(
    group: AssetGroup,
    source_root: Path,
    source_group_root: Path,
    *,
    candidate_lock: Path | None = None,
    version_manifest: Path | None = None,
    verify_payload: bool = True,
    reader: Callable[[Path], bytes] | None = None,
) -> AssetGroup:
    """沿原供应链或候选展开全部 OCI 组件，保留资产组身份和精确文件闭包。

    参数:
        group（AssetGroup）表示仅含原锁 OCI 引用的已规划组。
        source_root（Path）表示原锁所在仓库，不能由远端成员清单代替。
        source_group_root（Path）表示组内以组件名分目录的 OCI 原件根。
        candidate_lock（Path | None）表示显式候选原件；为空时读取仓库正式位置。
        version_manifest（Path | None）表示绑定候选的原 SHA256SUMS。
        verify_payload（bool）为假时仅核小型 OCI 原件并派生层身份，不读取层正文。
        reader 表示组件来源锁与小型 OCI 原件的固定字节读取器；为空时稳定读取对应文件。
    返回:
        AssetGroup: 输入身份不变的精确资产组；只有完整模式已核验全部载荷。
    """
    files = [
        item
        for source in component_sources(
            group, source_root, candidate_lock=candidate_lock, version_manifest=version_manifest, reader=reader,
        )
        for item in materialize_component_source(
            source, source_group_root, verify_payload=verify_payload, reader=reader,
        )[1]
    ]
    return AssetGroup(
        group.platform,
        group.module,
        group.input_id,
        tuple(sorted(files, key=lambda item: item.relative_path)),
        group.references,
    )
