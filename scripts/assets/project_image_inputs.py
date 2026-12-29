"""从干净源码提交、候选构建锁与模块声明派生项目镜像输入组。"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import fields, is_dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from scripts.assets.groups import AssetGroup, AssetReference
from scripts.assets.locked_inputs import CANDIDATE_LOCK_PATH, AssetPreparationError, read_catalog

if TYPE_CHECKING:
    from scripts.knowledge_base.import_worker_image_build_inputs import (
        ImportWorkerImageBuildInputsV1,
        LockedParserImageV1,
        LockedProjectImageV1,
    )


def read_project_image_lock(source_root: Path) -> ImportWorkerImageBuildInputsV1:
    """按同一候选目录的原锁和摘要清单读取项目镜像构建输入。"""
    from scripts.knowledge_base.import_worker_image_build_inputs import read_import_worker_image_build_inputs_v1

    candidate = source_root / CANDIDATE_LOCK_PATH
    return read_import_worker_image_build_inputs_v1(
        candidate_lock=candidate, version_manifest=candidate.with_name("SHA256SUMS.txt"),
    )


def read_project_image_snapshot(source_root: Path) -> tuple[str, ImportWorkerImageBuildInputsV1]:
    """读取同一源码规划操作所用的干净提交及构建锁。"""
    from scripts.knowledge_base.generate_import_image_build_context import require_clean_revision_v1

    source, _ = require_clean_revision_v1(source_root)
    return source, read_project_image_lock(source_root)


def _image_input_record(value: object) -> object:
    """逐字段投影原镜像锁输入，不对冻结映射执行深拷贝或写入。

    参数:
        value（object）表示原镜像输入的 dataclass、映射、序列或 JSON 标量。
    返回:
        object: 保留全部字段与序列次序、供原引用摘要编码的 JSON 值。
    """
    if is_dataclass(value) and not isinstance(value, type):
        return {field.name: _image_input_record(getattr(value, field.name)) for field in fields(value)}
    if isinstance(value, Mapping):
        return {key: _image_input_record(item) for key, item in value.items()}
    if isinstance(value, tuple | list):
        return [_image_input_record(item) for item in value]
    return value


def plan_project_image_group(
    source_root: Path, platform: str, module: str, *, spec: Mapping[str, object] | None = None,
    read_snapshot: Callable[[Path], tuple[str, ImportWorkerImageBuildInputsV1]] = read_project_image_snapshot,
) -> AssetGroup:
    """按干净源码提交和构建锁派生项目镜像组，输入身份独立于生成的 OCI 摘要。

    参数:
        source_root（Path）表示当前完整 Git 检出。
        platform（str）表示所选目标平台，项目镜像仅支持 Linux amd64。
        module（str）表示 catalog 中独立镜像用途。
        spec 表示已选择的模块声明。read_snapshot 为同次规划取得源码提交与镜像锁。
    返回:
        AssetGroup: 尚未读取输出 OCI 的项目输入组。
    """
    if spec is None:
        spec = read_catalog(source_root)["modules"][module]
    if platform != "linux/amd64" or spec.get("kind") != "project-image":
        raise AssetPreparationError("project_image_selection_invalid")
    source, locked = read_snapshot(source_root)
    selected: LockedProjectImageV1 | LockedParserImageV1
    if spec.get("build_input") == "project":
        selected = locked.project
    elif spec.get("build_input") == "parser":
        selected = locked.parser
    else:
        raise AssetPreparationError("project_image_selection_invalid")
    return AssetGroup.from_inputs(platform, module, (), (
        AssetReference.from_value("git", "source_commit", source),
        AssetReference.from_value(
            CANDIDATE_LOCK_PATH, selected.binding_id, _image_input_record(selected),
        ),
        AssetReference.from_value("scripts/assets/catalog.toml", f"modules/{module}", spec),
    ))
