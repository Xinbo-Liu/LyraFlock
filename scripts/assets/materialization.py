"""按模块声明展开资产组，核对资料快照、Go 缓存及原生 OCI 的清单和文件。"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from scripts.assets.files import asset_path, snapshot_group_files
from scripts.assets.groups import AssetGroup
from scripts.assets.locked_inputs import (
    AssetPreparationError,
    canonical_digest,
    decode_json,
    read_bytes,
    read_catalog,
    safe_relative_path,
)
from scripts.assets.planning import plan_dataset_group
from scripts.common.source_urls import parse_https_source

if TYPE_CHECKING:
    from scripts.assets.project_images import ProjectContext


def _materialize_dataset_group(
    group: AssetGroup, source_root: Path, source_group_root: Path, spec: Mapping[str, Any], *, verify_payload: bool,
    reader: Callable[[Path], bytes] | None = None,
) -> AssetGroup:
    """核对准备资料原清单及原生文件，只形成共享文件集，不赋予业务或评测资格。

    参数:
        group（AssetGroup）表示由供应链资料清单摘要规划的共享组。
        source_root（Path）表示唯一 catalog 和供应链锁所在仓库。
        source_group_root（Path）表示 dataset-manifest.json 与原资料附件的实际根。
        verify_payload（bool）为假时仅核固定原清单及语义，不读取资料正文。
        spec 表示该资料组在当次模块目录中的声明。
        reader 表示供应链锁和资料清单的固定字节读取器。
    返回:
        AssetGroup: 保留共享组身份和原清单的精确成员，载荷资格由 verify_payload 决定。
    """
    expected = plan_dataset_group(source_root, group.module, spec, reader=reader)
    if (group.platform, group.input_id, group.references) != (
        expected.platform, expected.input_id, expected.references,
    ):
        raise AssetPreparationError("dataset_reference_mismatch")
    raw = read_bytes(asset_path(source_group_root, "dataset-manifest.json"), max_bytes=4 * 1024**2, reader=reader)
    if canonical_digest(hashlib.sha256(raw).hexdigest()) != expected.references[0].digest:
        raise AssetPreparationError("dataset_manifest_hash_mismatch")
    manifest = decode_json(raw)
    if (
        set(manifest) != {
            "schema", "dataset", "state", "source_inventory_sha256", "business_adoption_asserted",
            "evaluation_qualification_asserted", "objects", "files",
        }
        or manifest["schema"] != "lyraflockPreparedDatasetSnapshot/v1"
        or manifest["dataset"] != spec["dataset"]
        or manifest["state"] != "prepared"
        or manifest["business_adoption_asserted"] is not False
        or manifest["evaluation_qualification_asserted"] is not False
        or not isinstance(manifest["source_inventory_sha256"], str)
        or re.fullmatch(r"[0-9a-f]{64}", manifest["source_inventory_sha256"]) is None
        or not isinstance(manifest["objects"], list) or not manifest["objects"]
        or not isinstance(manifest["files"], list) or not manifest["files"]
    ):
        raise AssetPreparationError("dataset_manifest_invalid")
    actual = snapshot_group_files(
        group, source_group_root, "dataset-manifest.json", raw, manifest["files"],
        verify_payload=verify_payload, reader=reader,
    )
    if any(item.executable for item in actual.files):
        raise AssetPreparationError("dataset_executable_forbidden")
    names = {item.relative_path for item in actual.files if item.relative_path != "dataset-manifest.json"}
    objects: set[str] = set()
    for row in manifest["objects"]:
        if not isinstance(row, dict) or set(row) != {
            "asset_id", "content_family", "coordinate_map", "excerpt", "format", "frozen_split",
            "rights_attachment", "rights_preparation_status", "upstream_sha256", "upstream_url",
        } or any(not isinstance(value, str) or not value for value in row.values()):
            raise AssetPreparationError("dataset_object_invalid")
        if (
            not safe_relative_path(row["asset_id"]) or "/" in row["asset_id"]
            or row["asset_id"].casefold() in objects
            or row["format"] not in {"pdf", "docx", "xlsx"}
            or row["frozen_split"] not in {"development", "acceptance"}
            or re.fullmatch(r"[0-9a-f]{64}", row["upstream_sha256"]) is None
            or any(row[key] not in names for key in ("excerpt", "coordinate_map", "rights_attachment"))
        ):
            raise AssetPreparationError("dataset_object_reference_invalid")
        if parse_https_source(row["upstream_url"]) is None:
            raise AssetPreparationError("dataset_upstream_url_invalid")
        objects.add(row["asset_id"].casefold())
    return actual


def materialize_group(
    group: AssetGroup, source_root: Path, source_group_root: Path, *, project_context: ProjectContext | None = None,
    verify_payload: bool = True, reader: Callable[[Path], bytes] | None = None,
    published_manifest: str | None = None, catalog: Mapping[str, Any] | None = None,
) -> AssetGroup:
    """按唯一模块声明分派需要清单展开的资产，不把分发成员清单当依赖真源。

    参数:
        group（AssetGroup）表示当前原锁规划的组。
        source_root（Path）表示唯一模块声明与原锁所在仓库。
        source_group_root（Path）表示需要独立回核的组内实际文件根。
        project_context（ProjectContext | None）仅项目镜像使用，表示 verify_project_context 当次完整回核结果。
        verify_payload（bool）为假时只展开已核小型清单，结果不构成载荷准备证明。
        reader 表示用于 catalog 与小型原件的固定字节读取器；为空时稳定读取对应文件。
        catalog 表示本次来源已读取的模块目录，独立展开时通过 reader 取得。
        published_manifest（str | None）仅离线包使用，表示已绑定产品索引给出的原输出摘要。
    返回:
        AssetGroup: 经原 OCI 或快照解析器展开的精确文件集；轻量模式不授予载荷准备资格。
    """
    if catalog is None:
        catalog = read_catalog(source_root, reader=reader)
    spec = catalog["modules"].get(group.module, {})
    kind = spec.get("kind")
    if kind == "project-image":
        from scripts.assets.project_images import verify_project_image, verify_published_project_image

        if published_manifest is not None:
            if project_context is not None:
                raise AssetPreparationError("project_image_identity_ambiguous")
            return verify_published_project_image(
                group, source_root, source_group_root, published_manifest, spec=spec, verify_payload=verify_payload,
                reader=reader,
            ).group
        if project_context is None or not verify_payload:
            raise FileNotFoundError("project_build_context_missing")
        return verify_project_image(group, source_root, source_group_root, project_context, spec=spec).group
    if kind in {"components", "supply-components", "build-components"}:
        from scripts.assets.oci_components import materialize_component_group

        return materialize_component_group(
            group, source_root, source_group_root, verify_payload=verify_payload, reader=reader,
        )
    if kind == "dataset":
        return _materialize_dataset_group(
            group, source_root, source_group_root, spec, verify_payload=verify_payload, reader=reader,
        )
    if kind == "go-cache":
        from scripts.assets.go_modules import materialize_go_cache_group

        return materialize_go_cache_group(
            group, source_root, source_group_root, catalog=catalog, verify_payload=verify_payload, reader=reader,
        )
    raise AssetPreparationError("asset_group_does_not_require_materialization")
