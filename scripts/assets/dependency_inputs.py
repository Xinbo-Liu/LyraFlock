"""核验原锁选出的 OCI、Python wheel 与源码工具缓存，作为宿主构建输入，不安装或联网。"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import asdict, replace
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from scripts.assets.locked_inputs import AssetPreparationError, read_bytes, read_catalog, regular_digest

if TYPE_CHECKING:
    from scripts.assets.groups import AssetFile, AssetGroup


def base_image_contexts(source_root: Path, asset_root: Path, image_keys: Sequence[str]) -> dict[str, str]:
    """核验所需基础镜像的完整原锁 OCI 闭包，并绑定同次验证的平台 manifest。

    参数:
        source_root（Path）表示当前发布源码及供应链锁所在根。
        asset_root（Path）表示调用方指定的持久资产根。
        image_keys（Sequence[str]）表示中央镜像规格要求的基础镜像键。
    返回:
        dict[str, str]: 原锁键到 Buildx OCI context 的映射；缺件或身份不符时拒绝，不回退远端解析。
    """
    from scripts.assets.files import asset_path, checked_root
    from scripts.assets.oci_components import component_sources, materialize_component_source
    from scripts.assets.planning import plan_groups

    checked_root(asset_root)
    modules = [name for name, spec in read_catalog(source_root)["modules"].items()
               if spec["kind"] == "supply-components"]
    if len(modules) != 1 or not image_keys or len(set(image_keys)) != len(image_keys):
        raise AssetPreparationError("base_image_selection_invalid")
    group = plan_groups(source_root, platform="linux/amd64", modules=modules)[0]
    sources = {source.component: source for source in component_sources(group, source_root)}
    if not set(image_keys) <= sources.keys():
        raise AssetPreparationError("base_image_selection_invalid")
    root = asset_path(asset_root, group.relative_root)
    contexts = {}
    for key in image_keys:
        lock, _files = materialize_component_source(sources[key], root)
        path = asset_path(root, key)
        contexts[key] = f"oci-layout://{path.as_posix()}@{lock.linux_amd64_manifest_digest}"
    return contexts


def source_dependency_context(
    source_root: Path, asset_root: Path, source_tools: Sequence[str], *, builder_images: Sequence[str],
) -> Path:
    """从实际源码工具绑定选择唯一原生缓存，逐字节核验后直接供 BuildKit 只读挂载。

    参数:
        source_root（Path）表示当前发布源码及原供应链锁所在根。
        asset_root（Path）表示调用方指定的持久资产根。
        source_tools（Sequence[str]）表示原镜像规格实际要求的源码工具键。
        builder_images（Sequence[str]）表示同一镜像规格实际绑定的原基础镜像键。
    返回:
        Path: 仅含已锁文件与原清单的缓存组根，不复制整个缓存到每次构建目录。
    """
    from scripts.assets.files import checked_root
    from scripts.assets.go_modules import materialize_go_cache_group
    from scripts.assets.planning import plan_groups

    checked_root(asset_root)
    catalog = read_catalog(source_root)
    modules = [
        name for name, spec in catalog["modules"].items()
        if spec["kind"] == "go-cache" and spec["tool"] in source_tools and spec["builder_image"] in builder_images
    ]
    if len(modules) != 1 or {catalog["modules"][name]["tool"] for name in modules} != set(source_tools):
        raise AssetPreparationError("source_dependency_selection_invalid")
    group = plan_groups(source_root, platform="linux/amd64", modules=modules, catalog=catalog)[0]
    path = asset_root / group.relative_root
    materialize_go_cache_group(group, source_root, path, catalog=catalog)
    return path


def backend_dependency_groups(source_root: Path) -> tuple[AssetGroup, ...]:
    """从唯一模块选择器读取 Linux 后端、构建后端及系统包的原锁投影。

    参数:
        source_root（Path）表示当前发布源码和锁所在的根。
    返回:
        tuple[AssetGroup, ...]: 正式运行依赖、项目构建后端与固定系统包文件组。
    """
    from scripts.assets.planning import plan_groups, selected_modules

    catalog = read_catalog(source_root)
    modules = selected_modules(source_root, ("backend/build",), platform="linux/amd64", catalog=catalog)
    return plan_groups(
        source_root, platform="linux/amd64",
        modules=tuple(name for name in modules
                      if catalog["modules"][name]["kind"] in {"python", "build-backend", "system-packages"}),
        catalog=catalog,
    )


def backend_dependency_identity(groups: Sequence[AssetGroup]) -> list[dict[str, object]]:
    """从已选资产组生成原锁引用及逐文件摘要；资产根路径不进入身份。

    参数:
        groups（Sequence[AssetGroup]）表示本次复制使用的同一批不可变资产组。
    返回:
        list[dict[str, object]]: 可直接进入既有配方摘要的确定性内容投影。
    """
    return [
        {
            "module": group.module,
            "platform": group.platform,
            "input_id": group.input_id,
            "references": [asdict(reference) for reference in group.references],
            "files": [
                {
                    "path": item.relative_path,
                    "digest": item.digest,
                    "size": item.maximum_bytes,
                    "hash_algorithm": item.hash_algorithm,
                }
                for item in group.files
            ],
        }
        for group in groups
    ]


def prepare_backend_dependency_context(
    source_root: Path, asset_root: Path, context_root: Path
) -> Path:
    """将已锁 wheel 和系统包复制到唯一 BuildKit 输入目录，缺件不下载。

    参数:
        source_root（Path）表示用于重新选择原锁输入的发布源码。
        asset_root（Path）表示调用方指定的既有资产根。
        context_root（Path）表示本轮候选或验收目录内专用的 BuildKit context。
    返回:
        Path: 仅含原 wheel、系统包和内容身份清单、可交给 named context 的目录。
    异常:
        AssetPreparationError: 原件缺失、摘要漂移或目录夹带额外内容时抛出。
    """
    from scripts.assets.files import asset_path, checked_root, prepare_files
    from scripts.assets.planning import enable_planner_dependencies

    checked_root(asset_root)
    with enable_planner_dependencies(asset_root, source_root, "linux/amd64"):
        groups = backend_dependency_groups(source_root)
        identity = backend_dependency_identity(groups)
    items: dict[str, AssetFile] = {}
    sources: dict[str, list[Path]] = {}
    for group in groups:
        prefix = "system" if group.module == "backend/system-packages" else "wheels"
        sources.setdefault(prefix, []).append(asset_root / group.relative_root)
        for item in group.files:
            if prefix == "wheels" and (
                Path(item.relative_path).name != item.relative_path or not item.relative_path.endswith(".whl")
            ):
                raise AssetPreparationError("backend_wheel_path_invalid")
            projected = replace(item, relative_path=prefix + "/" + item.relative_path)
            previous = items.setdefault(projected.relative_path, projected)
            if previous != projected:
                raise AssetPreparationError("backend_wheel_identity_conflict")
    if "wheels" not in sources or not items:
        raise AssetPreparationError("backend_wheel_inputs_empty")
    asset_path(checked_root(context_root.parent), context_root.name + "/entry", create_parent=True)
    context_root = checked_root(context_root)
    expected = {"input-manifest.json", *items}
    expected.update(parent.as_posix() for name in items for parent in PurePosixPath(name).parents
                    if parent != PurePosixPath("."))
    # 已有 context 不覆盖损坏文件，也不向 Docker 暴露锁外额外包。
    if any(path.relative_to(context_root).as_posix() not in expected for path in context_root.rglob("*")):
        raise AssetPreparationError("backend_context_members_invalid")
    results = prepare_files(
        tuple(item for _name, item in sorted(items.items())),
        asset_root=context_root,
        source_roots=(),
        source_group_roots=sources,
        run_root=context_root,
        allow_download=False,
    )
    if any(result.status not in {"ready", "imported"} for result in results):
        raise AssetPreparationError("backend_wheel_inputs_unavailable")
    # 这些组的文件预算来自原锁的精确 size，外部清单必须描述实际复制的同一字节数。
    for name, item in items.items():
        if regular_digest(
            context_root / name,
            maximum_bytes=item.maximum_bytes,
            expected_bytes=item.maximum_bytes,
            hash_algorithm=item.hash_algorithm,
        ) != item.digest:
            raise AssetPreparationError("backend_wheel_inputs_changed")
    payload = json.dumps(identity, sort_keys=True, separators=(",", ":")).encode("utf-8")
    manifest = context_root / "input-manifest.json"
    if manifest.exists():
        if read_bytes(manifest, max_bytes=1024 * 1024) != payload:
            raise AssetPreparationError("backend_context_identity_changed")
    else:
        with manifest.open("xb") as output:
            output.write(payload)
        manifest.chmod(0o600)
    return context_root
