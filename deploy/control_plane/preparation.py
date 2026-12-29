"""标准包的稳定材料准备；冻结选择后仍由原计划、候选和发布事务执行部署。"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, Final

from agent_contracts.deployment.configuration import deployment_input_specs_by_role
from agent_contracts.deployment.instance import DEPLOYMENT_INSTANCE_BINDING_SCHEMA, DeploymentInstanceIdentity
from agent_contracts.deployment.layout import DeploymentLayout, InstallationLayout
from agent_contracts.deployment.package import DeploymentPackage, decode_deployment_package
from agent_contracts.deployment.release import DEPLOYMENT_IDENTITY_POLICY
from agent_contracts.foundation.strict_json import loads_strict_json
from deploy.control_plane.attempts import (
    utc_now,
)
from deploy.control_plane.contracts import PACKAGE_PLAN_SCHEMA, PREPARATION_SCHEMA, RUN_SCHEMA
from deploy.control_plane.diagnostics import (
    control_error,
)
from deploy.control_plane.local_io import (
    atomic_write,
    atomic_write_temporary_path,
    deployment_lock,
    ensure_control_layout,
    ensure_private_directory_chain,
    parse_env_file,
    parse_env_text,
    path_entry_exists,
    render_env,
    safe_remove_tree,
    sha256_bytes,
)
from deploy.control_plane.management_runtime import verify_package_management_runtime
from deploy.control_plane.planning import (
    load_profile,
    package_profile_values,
    profile_contract,
    require_profile_protected_instances,
)
from deploy.control_plane.state_store import (
    copy_package_payload,
)
from deploy.instance_entry import require_entry_available
from deploy.json_contract import canonical_json_bytes
from deploy.path_dependencies import deployment_path_dependencies
from host_filesystem.durability import fsync_directory
from scripts.assets.locked_inputs import AssetPreparationError, safe_relative_path
from scripts.assets.runtime import host_target
from scripts.common.deployment_package import (
    description_bytes,
    package_snapshot_digest,
    package_snapshot_files,
    validate_package_path_budget,
    verify_package_management,
)

_PHASES: Final[tuple[str, ...]] = ("package_stored", "runtime_verified")
_INPUT_FIELDS: Final[frozenset[str]] = frozenset({
    "deployment_root", "description_sha256", "snapshot_digest", "profile_sha256", "protected_instances_sha256",
})


@dataclass(frozen=True)
class PackagePreparation:
    """原准备意图及其规范路径；资源就绪只表示资产状态，不代替候选或生产验收。"""

    preparation_id: str
    deployment_layout: DeploymentLayout
    package_root: Path
    profile_path: Path
    package: DeploymentPackage
    record: Mapping[str, Any]
    unverified_resources: tuple[tuple[str, str, str], ...] = ()

    @property
    def resources_ready(self) -> bool:
        """依据准备阶段和资源观察记录判断齐备，不重新读取资源原件。"""

        expected = {(item["platform"], item["module"], item["input_id"]) for item in self.package.resources}
        observed = {(item["platform"], item["module"], item["input_id"]) for item in self.record["resources"]}
        return (not self.unverified_resources and self.record["completed_phases"] == list(_PHASES)
                and expected == observed and all(
            group["files"] for group in self.record["resources"]
        ) and all(
            item["status"] == "ready" for group in self.record["resources"] for item in group["files"]
        ))

    @property
    def document(self) -> Mapping[str, Any]:
        """只投影路径、固定身份和已取得的准备事实，不含 Profile 值或凭据正文。"""

        python = self.package_root / self.package.management.python
        mode = self.package.platform["runtime_mode"]
        return {
            **self.record,
            "status": "prepared" if self.record["completed_phases"] == list(_PHASES) else "preparing",
            "resources_ready": self.resources_ready,
            "resource_observation": "recorded",
            "resource_verification": {
                "status": ("unavailable" if self.unverified_resources else
                           "checked" if self.record["completed_phases"] == list(_PHASES) else "not_evaluated"),
                "scope": "recorded_members",
                "unavailable_groups": [dict(zip(("platform", "module", "input_id"), identity, strict=True))
                                       for identity in self.unverified_resources],
            },
            "runtime_mode": mode,
            "deployment_status": "not_evaluated" if mode == "container" else "not_applicable",
            "product": {"release_version": self.package.release_version,
                        "source_commit": self.package.source["commit"]},
            "instance_id": DeploymentInstanceIdentity(self.deployment_layout.root).instance_id,
            "locations": {
                "deployment_root": str(self.deployment_layout.root), "package_root": str(self.package_root),
                "profile": str(self.profile_path),
                "record": str(self.deployment_layout.preparation_file(self.preparation_id)),
                "python": str(python), "management_entry": str(self.package_root / self.package.management.entry),
            },
            "continue_argv": [str(python), "-IBS", str(self.package_root / self.package.management.entry),
                              "--operator", "deploy" if mode == "container" else "deployment-export",
                              "--deployment-root", str(self.deployment_layout.root),
                              "--preparation", self.preparation_id],
        }


def _preparation_release(layout: DeploymentLayout, package: DeploymentPackage, preparation_id: str) -> Path:
    release_id = DEPLOYMENT_IDENTITY_POLICY.release_id(
        package.source["commit"], package.source["tree_digest"], preparation_id,
    )
    return layout.release_layout(release_id).root


def _validate_resource_observation(
    preparation: PackagePreparation, profile_bytes: bytes, *, read_bytes: Callable[[Path], bytes],
) -> tuple[tuple[str, str, str], ...]:
    """按冻结需求和必要的小型元数据核对记录闭集；不把历史缺件观察改写成当前就绪。"""

    observations = preparation.record["resources"]
    if not observations and preparation.record["completed_phases"] != list(_PHASES):
        return ()
    if not observations and not preparation.package.resources:
        return ()
    from scripts.assets.files import ASSET_OBSERVATION_STATUSES, group_files
    from scripts.assets.package_inputs import package_resource_groups

    profile = parse_env_text(profile_bytes.decode("utf-8"), label="prepared profile")
    groups = package_resource_groups(
        preparation.package_root, expected_description_sha256=preparation.package.description_digest,
        read_bytes=read_bytes,
    )
    expected = {(group.platform, group.module, group.input_id): group for group in groups}
    expanded = None
    expansion_attempted = False
    observed: set[tuple[str, str, str]] = set()
    unavailable: list[tuple[str, str, str]] = []
    for group in observations:
        if not isinstance(group, dict) or set(group) != {"platform", "module", "input_id", "files"}:
            raise ValueError("preparation_resource_group_invalid")
        identity = (group["platform"], group["module"], group["input_id"])
        if identity not in expected or identity in observed or not isinstance(group["files"], list):
            raise ValueError("preparation_resource_identity_invalid")
        observed.add(identity)
        declared = expected[identity]
        rows = group["files"]
        if not declared.files and rows == [{"relative_path": declared.relative_root, "status": "metadata_missing"}]:
            continue
        paths: set[str] = set()
        for item in rows:
            if (not isinstance(item, dict) or set(item) != {"relative_path", "status"}
                    or not isinstance(item["relative_path"], str) or item["relative_path"] in paths
                    or not safe_relative_path(item["relative_path"])
                    or not PurePosixPath(item["relative_path"]).is_relative_to(declared.relative_root)
                    or item["relative_path"] == declared.relative_root
                    or not isinstance(item["status"], str) or item["status"] not in ASSET_OBSERVATION_STATUSES
                    or item["status"] == "metadata_missing"):
                raise ValueError("preparation_resource_member_invalid")
            paths.add(item["relative_path"])
        if not paths:
            raise ValueError("preparation_resource_members_incomplete")
        if not declared.files:
            if not expansion_attempted:
                expansion_attempted = True
                try:
                    expanded = {
                        (item.platform, item.module, item.input_id): item for item in package_resource_groups(
                            preparation.package_root,
                            expected_description_sha256=preparation.package.description_digest,
                            asset_root=Path(profile["OFFLINE_ASSET_ROOT"]), read_bytes=read_bytes,
                        )
                    }
                except (AssetPreparationError, OSError, ValueError):
                    expanded = None
            if expanded is None or not expanded[identity].files:
                unavailable.append(identity)
                continue
            declared = expanded[identity]
        if paths != {item.relative_path for item in group_files(declared)}:
            raise ValueError("preparation_resource_members_incomplete")
    if observed != set(expected):
        raise ValueError("preparation_resource_groups_incomplete")
    return tuple(unavailable)


def load_package_preparation(
    layout: DeploymentLayout, preparation_id: str, *, read_bytes: Callable[[Path], bytes] | None = None,
) -> PackagePreparation:
    """有界读取准备记录、描述及 Profile 摘要；不扫描大载荷、不探测服务、不取得写锁。"""

    reader = read_bytes or description_bytes
    inputs_read: dict[Path, bytes] = {}

    def read(path: Path) -> bytes:
        if path not in inputs_read:
            inputs_read[path] = reader(path)
        return inputs_read[path]

    try:
        if re.fullmatch(r"[0-9a-f]{64}", preparation_id) is None:
            raise ValueError("preparation_id_invalid")
        raw = read(layout.preparation_file(preparation_id))
        record = loads_strict_json(raw.decode("utf-8"))
        if (isinstance(record, dict) and isinstance(record.get("schema"), str)
                and record["schema"] != PREPARATION_SCHEMA):
            raise control_error(
                "PREPARATION_SCHEMA_UNSUPPORTED", "package preparation", "准备记录格式不在当前读取范围内",
                "使用明确支持该格式的原管理入口读取，不重写历史记录",
            )
        if (not isinstance(record, dict) or set(record) != {
            "schema", "preparation_id", "inputs", "completed_phases", "resources", "updated_at",
        } or record["schema"] != PREPARATION_SCHEMA or record["preparation_id"] != preparation_id):
            raise ValueError("preparation_record_invalid")
        inputs = record["inputs"]
        if (not isinstance(inputs, dict) or set(inputs) != _INPUT_FIELDS
                or inputs["deployment_root"] != str(layout.root)
                or sha256_bytes(canonical_json_bytes(inputs)) != preparation_id
                or any(not isinstance(inputs[name], str) or re.fullmatch(r"[0-9a-f]{64}", inputs[name]) is None
                       for name in _INPUT_FIELDS - {"deployment_root"})):
            raise ValueError("preparation_inputs_invalid")
        phases = record["completed_phases"]
        if (not isinstance(phases, list) or phases != list(_PHASES[:len(phases)])
                or not isinstance(record["resources"], list)):
            raise ValueError("preparation_state_invalid")
        updated_at = record["updated_at"]
        if (not isinstance(updated_at, str) or len(updated_at) > 64
                or any(ord(character) < 32 or ord(character) == 127 for character in updated_at)
                or datetime.fromisoformat(updated_at).utcoffset() is None):
            raise ValueError("preparation_timestamp_invalid")
        descriptor = read(layout.preparation_description(preparation_id))
        package = decode_deployment_package(descriptor)
        profile_bytes = read(layout.preparation_profile(preparation_id))
        profile_digest = sha256_bytes(profile_bytes)
        if (descriptor != package.canonical_bytes() or sha256_bytes(descriptor) != inputs["description_sha256"]
                or package_snapshot_digest(package) != inputs["snapshot_digest"]
                or profile_digest != inputs["profile_sha256"]):
            raise ValueError("preparation_material_changed")
        result = PackagePreparation(preparation_id, layout, _preparation_release(layout, package, preparation_id),
                                    layout.preparation_profile(preparation_id), package, record)
        unavailable = _validate_resource_observation(result, profile_bytes, read_bytes=read)
        return replace(result, unverified_resources=unavailable)
    except (AssetPreparationError, OSError, ValueError, KeyError, TypeError) as exc:
        raise control_error(
            "PREPARATION_RECORD_INVALID", "package preparation", "准备记录、归属或冻结材料无法核对",
            "使用该实例原准备 ID 并恢复对应的小型记录与描述，不修改活动入口",
        ) from exc


def _write_fixed(path: Path, content: bytes) -> None:
    if path_entry_exists(path):
        if description_bytes(path) != content:
            raise control_error(
                "PREPARATION_INPUT_CHANGED", path.name, "准备意图的固定材料已有不同内容", "明确新输入后重新准备",
            )
        return
    atomic_write(path, content, mode=0o600, replace_existing=False)


def _save_record(layout: DeploymentLayout, record: dict[str, Any]) -> PackagePreparation:
    record["updated_at"] = utc_now()
    atomic_write(layout.preparation_file(record["preparation_id"]), canonical_json_bytes(record) + b"\n", mode=0o600)
    return load_package_preparation(layout, record["preparation_id"])


def _refresh_resources(preparation: PackagePreparation) -> PackagePreparation:
    from scripts.assets.package_inputs import status_package_resources

    profile = load_profile(preparation.profile_path, profile_contract(preparation.package_root))
    require_profile_protected_instances(profile, plan={"inputs": {
        "protected_instances_digest": preparation.record["inputs"]["protected_instances_sha256"],
    }})
    try:
        groups = status_package_resources(
            preparation.package_root, Path(profile["OFFLINE_ASSET_ROOT"]),
            expected_description_sha256=preparation.package.description_digest,
        )
    except (AssetPreparationError, OSError, ValueError) as exc:
        raise control_error(
            "PREPARATION_RESOURCE_INVALID", "package resources", "原资源需求或本地清单无法验证",
            "保留准备记录并按固定需求修复资源；管理材料和原活动入口保持不变",
        ) from exc
    record = dict(preparation.record)
    record["completed_phases"] = list(_PHASES)
    record["resources"] = [
        {"platform": group.platform, "module": group.module, "input_id": group.input_id,
         "files": [asdict(item) for item in results]}
        for group, results in groups
    ]
    return _save_record(preparation.deployment_layout, record)


def prepare_package_installation(
    *, package_root: Path, target: InstallationLayout | DeploymentLayout, profile_source: Path,
) -> PackagePreparation:
    """一次解析目标根和稀疏配置，稳定保存包及管理运行时；缺少业务资源不产生生产成功记录。"""

    package = verify_package_management(package_root)
    if (f"{package.platform['os']}/{package.platform['architecture']}" != host_target()
            or PACKAGE_PLAN_SCHEMA not in package.management.plan_schemas
            or RUN_SCHEMA not in package.management.run_schemas
            or DEPLOYMENT_INSTANCE_BINDING_SCHEMA not in package.management.instance_binding_schemas):
        raise control_error(
            "PACKAGE_INPUT_INVALID", "package", "包平台或管理格式能力不支持当前准备操作", "选择匹配平台的完整包",
        )
    layout = target.deployment if isinstance(target, InstallationLayout) else target
    if layout.root.is_relative_to(package_root) or package_root.is_relative_to(layout.root):
        raise control_error(
            "PREPARATION_PATH_OVERLAP", "package-root", "交付输入与部署控制目录互相包含", "使用独立介质目录准备",
        )
    values = parse_env_file(profile_source, label="installation profile")
    roles = deployment_input_specs_by_role()
    defaults = target.profile_paths() if isinstance(target, InstallationLayout) else {}
    for role in ("deployment_root", "instance_root"):
        name = roles[role].name
        expected = defaults.get(name, str(layout.root) if role == "deployment_root" else values.get(name))
        if name in values and values[name] != expected:
            raise control_error(
                "INSTANCE_TARGET_MISMATCH", name, "配置目标与选定安装根不一致", "保留原配置并明确正确目标",
            )
    values = {**defaults, **values}
    values[roles["deployment_root"].name] = str(layout.root)
    profile = package_profile_values(
        values, profile_contract(package_root),
        asset_root=target.resources if isinstance(target, InstallationLayout) else None,
    )
    # 随包管理程序会复制到稳定目录，外部配置和资源仍按原路径读取；在产生准备记录前拒绝介质依赖。
    dependencies = deployment_path_dependencies(profile)
    for dependency in dependencies["paths"]:
        path = Path(dependency["path"])
        if path.resolve().is_relative_to(package_root.resolve()):
            raise control_error(
                "PREPARATION_DEPENDENCY_IN_PACKAGE", dependency["name"],
                "长期依赖仍指向原安装介质，移走介质后部署或维护会失效",
                "将该配置或资源放入稳定目录并更新 Profile；凭据和外部安装记录不会由包准备自动搬迁",
            )
    protection_digest = require_profile_protected_instances(profile)
    require_entry_available(DeploymentInstanceIdentity(layout.root), profile[roles["command_name"].name])
    profile_bytes = render_env(profile)
    inputs = {"deployment_root": str(layout.root), "description_sha256": package.description_digest,
              "snapshot_digest": package_snapshot_digest(package), "profile_sha256": sha256_bytes(profile_bytes),
              "protected_instances_sha256": protection_digest}
    preparation_id = sha256_bytes(canonical_json_bytes(inputs))
    destination = _preparation_release(layout, package, preparation_id)
    staging = destination.with_name(f".{destination.name}.partial")
    generated = (layout.preparation_file(preparation_id), layout.preparation_profile(preparation_id),
                 layout.preparation_description(preparation_id))
    validate_package_path_budget(
        roots=(destination, staging), relative_paths=package_snapshot_files(package),
        generated_paths=(*generated, layout.deployment_lock_file,
                         *(atomic_write_temporary_path(path) for path in generated)),
    )
    ancestor = layout.root.parent
    while not path_entry_exists(ancestor):
        ancestor = ancestor.parent
    ensure_private_directory_chain(ancestor, layout.root.parent)
    ensure_control_layout(layout)
    with deployment_lock(layout):
        ensure_private_directory_chain(layout.deployments, layout.preparations)
        _write_fixed(layout.preparation_profile(preparation_id), profile_bytes)
        _write_fixed(layout.preparation_description(preparation_id), package.canonical_bytes())
        if path_entry_exists(layout.preparation_file(preparation_id)):
            preparation = load_package_preparation(layout, preparation_id)
            record = dict(preparation.record)
        else:
            record = {"schema": PREPARATION_SCHEMA, "preparation_id": preparation_id, "inputs": inputs,
                      "completed_phases": [], "resources": [], "updated_at": utc_now()}
            preparation = _save_record(layout, record)
        destination = preparation.package_root
        if path_entry_exists(destination):
            verify_package_management(destination, expected_description_sha256=package.description_digest)
            if not record["completed_phases"]:
                fsync_directory(layout.releases)
        else:
            if path_entry_exists(staging):
                safe_remove_tree(staging, layout.releases)
            ensure_private_directory_chain(layout.releases, staging)
            try:
                copy_package_payload(package_root, staging, package)
                os.replace(staging, destination)
                fsync_directory(layout.releases)
            except BaseException:
                if path_entry_exists(staging):
                    safe_remove_tree(staging, layout.releases)
                raise
        record["completed_phases"] = ["package_stored"]
        preparation = _save_record(layout, record)
        verify_package_management_runtime(destination, package)
        return _refresh_resources(preparation)


def resume_package_preparation(layout: DeploymentLayout, preparation_id: str) -> PackagePreparation:
    """复核同一准备意图并更新原资源观察；返回后由调用方进入原部署链，不跨入口持有实例锁。"""

    with deployment_lock(layout):
        preparation = load_package_preparation(layout, preparation_id)
        verify_package_management(
            preparation.package_root, expected_description_sha256=preparation.package.description_digest,
        )
        if not preparation.record["completed_phases"]:
            fsync_directory(layout.releases)
            record = {**preparation.record, "completed_phases": ["package_stored"]}
            preparation = _save_record(layout, record)
        verify_package_management_runtime(preparation.package_root, preparation.package)
        return _refresh_resources(preparation)
