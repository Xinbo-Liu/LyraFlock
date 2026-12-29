"""核验项目原生 OCI 的源码 context 或已发行的固定摘要；不构建或重打包镜像层。

完整 context 由 ``generate_build_context_v1`` 结合当前源码、共享依赖和模型生成，不纳入分发集合。
发布前核对当前干净源码；离线包按产品索引消费相同输出摘要，依赖组仍按各自输入身份复用。
"""

from __future__ import annotations

import hashlib
import io
import stat
import tarfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_contracts.deployment.oci import LinuxAmd64OciLockV1
from scripts.assets.files import asset_path, read_native_tool_bytes
from scripts.assets.groups import AssetFile, AssetGroup, AssetManifest, AssetReference
from scripts.assets.locked_inputs import (
    AssetPreparationError,
    decode_json,
    read_bytes,
    read_catalog,
    regular_digest,
    require_sha256,
)
from scripts.assets.oci_components import component_blobs
from scripts.assets.planning import plan_groups
from scripts.assets.project_image_inputs import plan_project_image_group as plan_project_image_group
from scripts.assets.project_image_inputs import read_project_image_lock
from scripts.knowledge_base.generate_import_image_build_context import (
    BuildContextGenerationError,
    read_project_toolchain_identity_v1,
    require_clean_revision_v1,
    verify_build_context_v1,
)


@dataclass(frozen=True, slots=True)
class ProjectContext:
    """原完整 context 当次回核结果；不包含调用方自报的通过标记。"""

    source_commit: str
    manifest_digest: str
    runtime_wheel_digest: str


def _uv_member_digest(source_root: Path, asset_root: Path, catalog: Mapping[str, Any]) -> str:
    """同次读入已锁 Linux 原归档，按唯一 catalog 入口取实际成员摘要；不落盘也不执行。"""
    group = plan_groups(source_root, platform="linux/amd64", modules=["toolchain/uv"], catalog=catalog)[0]
    item = group.files[0]
    raw = read_native_tool_bytes(asset_root / group.relative_root / item.relative_path, item)
    spec = catalog["modules"][group.module]
    filename = item.relative_path
    suffix = next((suffix for suffix in (".tar.gz", ".tar.xz", ".tgz") if filename.endswith(suffix)), None)
    if suffix is None:
        raise AssetPreparationError("project_uv_archive_invalid")
    entry = spec["entrypoints"]["linux/amd64"]["uv"].replace("{archive_stem}", filename.removesuffix(suffix))
    member_digest = None
    linux_amd64 = False
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:*") as archive:
        for member in archive:
            if member.name != entry:
                continue
            if member_digest is not None or not member.isfile() or not 0 < member.size <= 128 * 1024**2:
                raise AssetPreparationError("project_uv_member_invalid")
            stream = archive.extractfile(member)
            if stream is None:
                raise AssetPreparationError("project_uv_member_invalid")
            with stream:
                header = stream.read(20)
                digest = hashlib.sha256(header)
                while block := stream.read(1024 * 1024):
                    digest.update(block)
                member_digest = digest.hexdigest()
                linux_amd64 = (stream.tell() == member.size and header[:6] == b"\x7fELF\x02\x01"
                              and header[18:20] == b"\x3e\x00")
    if member_digest is None:
        raise AssetPreparationError("project_uv_member_invalid")
    if not linux_amd64:
        raise AssetPreparationError("project_uv_platform_mismatch")
    return "sha256:" + member_digest


def verify_project_context(source_root: Path, asset_root: Path, build_context: Path | None) -> ProjectContext:
    """调用构建上下文验证器独立回核全部输入；未提供实物时明确缺失，不读取发布结论。

    参数:
        source_root（Path）表示当前干净源码检出。
        asset_root（Path）表示当前工具原包与组件 OCI 的持久资产根。
        build_context（Path | None）表示构建上下文生成入口的输出根，包含 context 与完整 manifest。
    返回:
        ProjectContext: 当前 S、完整 manifest 与实际 wheel 三个已核身份。
    """
    if build_context is None or not build_context.exists():
        raise FileNotFoundError("project_build_context_missing")
    source, _ = require_clean_revision_v1(source_root)
    locked = read_project_image_lock(source_root)
    catalog = read_catalog(source_root)
    tool = read_project_toolchain_identity_v1(
        source_root=source_root, source_revision=source,
        uv_binary_sha256=_uv_member_digest(source_root, asset_root, catalog),
        base_image_reference=locked.project.base_image_reference,
    )
    component = plan_groups(source_root, platform="linux/amd64", modules=["knowledge-base/build-components"],
                            catalog=catalog)[0]
    inputs = build_context / "context/build-inputs"
    manifest_path = verify_build_context_v1(
        source_root=source_root, output_root=build_context, locked=locked, source_revision=source,
        toolchain_identity=tool, project_dependency_wheelhouse=inputs / "project-dependency-wheelhouse",
        docling_wheelhouse=inputs / "docling-wheelhouse", docling_model_root=inputs / "docling-models",
        component_oci_root=asset_root / component.relative_root,
        system_package_root=inputs / "system-packages",
    )
    manifest_raw = read_bytes(manifest_path, max_bytes=1024**2)
    manifest = decode_json(manifest_raw)
    if require_clean_revision_v1(source_root)[0] != source:
        raise BuildContextGenerationError("source_changed")
    # 镜像标签绑定完整清单文件的原始字节摘要；record_digest 只覆盖去除该字段后的清单正文。
    return ProjectContext(source, "sha256:" + hashlib.sha256(manifest_raw).hexdigest(),
                          manifest["project_runtime_wheel_sha256"])


def verify_project_image(
    group: AssetGroup, source_root: Path, root: Path, context: ProjectContext, *, spec: Mapping[str, Any] | None = None,
) -> AssetManifest:
    """核原生单镜像 OCI 全部字节与当前 context 标签；拒旧 S、额外输出或缺层。

    参数:
        group（AssetGroup）表示当前源码及原锁派生的输入组。
        source_root（Path）表示唯一 catalog 与原输入所在检出。
        root（Path）表示一个原生 OCI layout；不能是 Docker image ID。
        spec 表示当次选中的项目镜像声明，独立核验时从源码目录读取。
        context（ProjectContext）表示 verify_project_context 当次完整回核结果。
    返回:
        AssetManifest: 精确输出 manifest 身份及全量已核成员。
    """
    if spec is None:
        spec = read_catalog(source_root)["modules"][group.module]
    expected = plan_project_image_group(source_root, group.platform, group.module, spec=spec)
    if expected.input_id != group.input_id or expected.references != group.references:
        raise AssetPreparationError("project_image_source_changed")
    if AssetReference.from_value("git", "source_commit", context.source_commit) not in group.references:
        raise AssetPreparationError("project_image_source_changed")
    return _verify_project_image_payload(group, root, expected_labels={
        "com.lyraflock-kb.image-code": spec["image_code"],
        "com.lyraflock-kb.build-input-manifest-digest": context.manifest_digest,
        "com.lyraflock-kb.project-runtime-wheel-sha256": context.runtime_wheel_digest,
    })


def verify_published_project_image(
    group: AssetGroup, source_root: Path, root: Path, manifest_digest: str, *,
    spec: Mapping[str, Any] | None = None,
    verify_payload: bool = True, reader: Callable[[Path], bytes] | None = None,
) -> AssetManifest:
    """消费已与包绑定的产品 manifest；不以伪造的 Git 或 context 替代发行端验证。

    轻量查询只读取布局、manifest 和 config，层身份来自同一已固定 manifest；完整验真才授予准备状态。
    """
    if spec is None:
        spec = read_catalog(source_root, reader=reader)["modules"].get(group.module, {})
    if (
        group.platform != "linux/amd64" or spec.get("kind") != "project-image"
        or not isinstance(spec.get("image_code"), str)
        or AssetReference.from_value(
            "scripts/assets/catalog.toml", f"modules/{group.module}", spec,
        ) not in group.references
    ):
        raise AssetPreparationError("project_image_selection_invalid")
    return _verify_project_image_payload(
        group, root, manifest_digest="sha256:" + require_sha256(manifest_digest),
        expected_labels={"com.lyraflock-kb.image-code": spec["image_code"]},
        verify_payload=verify_payload, reader=reader,
    )


def _verify_project_image_payload(
    group: AssetGroup, root: Path, *, expected_labels: Mapping[str, str], manifest_digest: str | None = None,
    verify_payload: bool = True, reader: Callable[[Path], bytes] | None = None,
) -> AssetManifest:
    """共用单镜像布局、配置、层与物理闭集校验；调用方只提供已固定的身份约束。"""
    files: dict[str, AssetFile] = {}
    metadata: dict[str, bytes] = {}

    def consume(relative: str, digest: str | None = None, size: int | None = None) -> bytes:
        if size is None:
            raw = read_bytes(asset_path(root, relative), max_bytes=16 * 1024**2, reader=reader)
            actual, count = hashlib.sha256(raw).hexdigest(), len(raw)
            metadata[relative] = raw
        else:
            raw, count = b"", size
            if verify_payload:
                actual = regular_digest(asset_path(root, relative), maximum_bytes=size, expected_bytes=size)
            else:
                actual = require_sha256(digest)
        if digest is not None and actual != require_sha256(digest):
            raise AssetPreparationError("project_image_hash_mismatch")
        files[relative] = AssetFile(relative, actual, maximum_bytes=count)
        return raw

    if decode_json(consume("oci-layout")) != {"imageLayoutVersion": "1.0.0"}:
        raise AssetPreparationError("oci_layout_invalid")
    index = consume("index.json")
    index_document = decode_json(index)
    descriptors = index_document.get("manifests")
    if index_document.get("schemaVersion") != 2 or not isinstance(descriptors, list) or len(descriptors) != 1:
        raise AssetPreparationError("project_image_manifest_not_unique")
    descriptor = descriptors[0]
    if not isinstance(descriptor, dict) or descriptor.get("mediaType") != "application/vnd.oci.image.manifest.v1+json":
        raise AssetPreparationError("project_image_manifest_invalid")
    platform = descriptor.get("platform")
    if platform is not None and (
        not isinstance(platform, dict) or platform.get("os") != "linux" or platform.get("architecture") != "amd64"
    ):
        raise AssetPreparationError("project_image_platform_mismatch")
    digest = "sha256:" + require_sha256(descriptor.get("digest"))
    if manifest_digest is not None and digest != manifest_digest:
        raise AssetPreparationError("project_image_manifest_mismatch")
    raw = consume(f"blobs/sha256/{digest[7:]}", digest)
    if type(descriptor.get("size")) is not int or len(raw) != descriptor["size"]:
        raise AssetPreparationError("project_image_size_mismatch")
    config, layers = component_blobs(LinuxAmd64OciLockV1("sha256:" + hashlib.sha256(index).hexdigest(), digest), raw)
    config_raw = consume(f"blobs/sha256/{config.digest[7:]}", config.digest)
    document = decode_json(config_raw)
    if len(config_raw) != config.size or document.get("os") != "linux" or document.get("architecture") != "amd64":
        raise AssetPreparationError("project_image_platform_mismatch")
    configuration = document.get("config")
    labels = configuration.get("Labels") if isinstance(configuration, dict) else None
    if not isinstance(labels, dict) or any(labels.get(key) != value for key, value in expected_labels.items()):
        raise AssetPreparationError("project_image_context_mismatch")
    for layer in layers:
        consume(f"blobs/sha256/{layer.digest[7:]}", layer.digest, layer.size)
    if verify_payload:
        # Native OCI copy 的物理闭包只有这一镜像；未知附件与 BuildKit 状态不能混入资产。
        actual_paths = set()
        for path in root.rglob("*"):
            information = path.lstat()
            if stat.S_ISLNK(information.st_mode) or getattr(information, "st_file_attributes", 0) & 0x400:
                raise AssetPreparationError("project_image_member_type_invalid")
            if not stat.S_ISDIR(information.st_mode):
                actual_paths.add(path.relative_to(root).as_posix())
        if actual_paths != files.keys():
            raise AssetPreparationError("project_image_members_mismatch")
    if any(read_bytes(asset_path(root, path), reader=reader) != raw for path, raw in metadata.items()):
        raise AssetPreparationError("project_image_metadata_changed")
    return AssetManifest(
        AssetGroup(
            group.platform, group.module, group.input_id,
            tuple(sorted(files.values(), key=lambda row: row.relative_path)), group.references,
        ),
        digest, raw,
    )
