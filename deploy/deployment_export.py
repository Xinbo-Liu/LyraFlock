"""在明确实例内采集有界部署清单；静态事实、运行观察与文件交付分别表达。"""

from __future__ import annotations

import hashlib
import math
import os
import re
import stat
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from agent_contracts.deployment.configuration import (
    DEPLOYMENT_INPUT_SPECS,
    DEPLOYMENT_PROFILE_SCHEMA,
    deployment_input_specs_by_role,
    parse_runtime_config_boolean_text,
    parse_runtime_config_integer_text,
    parse_runtime_configuration_deployment,
)
from agent_contracts.deployment.container import DEPLOYMENT_SERVICE_ROLES, deployment_image_specs_by_role
from agent_contracts.deployment.instance import DEPLOYMENT_INSTANCE_BINDING_SCHEMA, DeploymentInstanceIdentity
from agent_contracts.deployment.knowledge_query import validate_knowledge_query_binding
from agent_contracts.deployment.layout import DeploymentLayout, DeploymentReleaseLayout
from agent_contracts.deployment.package import (
    DEPLOYMENT_PACKAGE_DESCRIPTION,
    decode_deployment_package,
)
from agent_contracts.deployment.python_runtime import RELEASE_IDENTITY_PATH, RELEASE_IDENTITY_SCHEMA
from agent_contracts.deployment.release import (
    DEPLOYMENT_IDENTITY_POLICY,
    deployment_file_tree_digest,
    deployment_release_input_specs_by_digest_key,
)
from agent_contracts.deployment.repository_path import is_canonical_deployment_repository_path
from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.release_identity import APPLICATION_VERSION
from deploy.control_plane.contracts import (
    _SAFE_REF_PATTERN,
    DEPLOYMENT_EXPORT_RECEIPT_SCHEMA,
    DEPLOYMENT_EXPORT_SCHEMA,
    RUN_SCHEMA,
    SUPPORTED_PLAN_SCHEMAS,
    CommandRunner,
    DeploymentControlError,
    DeploymentRunStatus,
    plan_package_input,
    plan_snapshot_digest,
)
from deploy.control_plane.diagnostics import (
    control_error,
)
from deploy.control_plane.instance import instance_materials
from deploy.control_plane.local_io import (
    PLAN_ID_HEX_LENGTH,
    PLAN_ID_PATTERN,
    atomic_write,
    ensure_private_directory_chain,
    parse_env_text,
)
from deploy.control_plane.state_store import (
    INDEX_SCHEMA,
    RELEASE_SNAPSHOT_SCHEMA,
    DeploymentIndexSnapshot,
    require_index_registration,
    require_plan_instance_identity,
)
from deploy.host_file_security import canonical_directory_metadata, read_stable_bytes, same_stable_file_identity
from deploy.json_contract import canonical_json_bytes
from deploy.path_dependencies import deployment_path_dependencies
from scripts.common.deployment_package import MAX_DESCRIPTION_BYTES, package_snapshot_digest
from scripts.common.release_identity import parse_release_identity_payload
from scripts.operations.edge_security.runtime import EdgeSecurityError

if TYPE_CHECKING:
    from deploy.control_plane.preparation import PackagePreparation


_MAX_INPUT_BYTES: Final[int] = 3 * 1024 * 1024
_MAX_COLLECTION_BYTES: Final[int] = 64 * 1024 * 1024
_MAX_REPORT_BYTES: Final[int] = 1024 * 1024
_MAX_ENTRIES: Final[int] = 16_384
_MAX_DEPTH: Final[int] = 16
_REFERENCE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_COMMIT: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{40}")
_SHA256: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{64}")


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _directory(path: Path) -> None:
    """核对可读目录的真实父链；只读查询不要求切换到 root 身份。"""

    if sys.platform != "linux" or not path.is_absolute() or ".." in path.parts:
        raise OSError("export_directory_unsupported")
    uid = os.geteuid()
    for current in reversed((path, *path.parents)):
        metadata = canonical_directory_metadata(current)
        if metadata.st_uid not in {0, uid}:
            raise PermissionError("export_directory_owner")
        writable = metadata.st_mode & 0o022
        protected_parent = current != path and metadata.st_uid == 0 and metadata.st_mode & stat.S_ISVTX
        if writable and not protected_parent:
            raise PermissionError("export_directory_writable")


def _bounded_document(raw: bytes) -> dict[str, Any]:
    """按输入字节、结构深度和条目限制解析 JSON，拒绝重复键及非有限数。"""

    value = loads_strict_json(raw.decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError("export_document_invalid")
    pending: list[tuple[object, int]] = [(value, 0)]
    count = 0
    while pending:
        item, depth = pending.pop()
        count += 1
        if count > _MAX_ENTRIES or depth > _MAX_DEPTH:
            raise ValueError("export_document_limit")
        if isinstance(item, dict):
            pending.extend((child, depth + 1) for child in item.values())
        elif isinstance(item, list):
            pending.extend((child, depth + 1) for child in item)
    return value


@dataclass
class _Collection:
    """一次读取的来源与缺口；文件变化不会被拼接成新的已确认快照。"""

    sources: dict[str, dict[str, object]] = field(default_factory=dict)
    gaps: list[dict[str, str]] = field(default_factory=list)
    snapshots: dict[Path, os.stat_result | None] = field(default_factory=dict)
    digests: dict[str, str] = field(default_factory=dict)
    changed: bool = False
    directories: dict[Path, os.stat_result] = field(default_factory=dict)
    contents: dict[Path, tuple[bytes, str]] = field(default_factory=dict)
    reserved_bytes: int = 0

    def gap(self, section: str, code: str, status: str = "unavailable") -> None:
        item = {"section": section, "status": status, "code": code}
        if item not in self.gaps:
            self.gaps.append(item)

    def read(
        self, section: str, path: Path, *, maximum: int = _MAX_INPUT_BYTES, optional: bool = False,
    ) -> bytes | None:
        """只读明确文件并复用首次捕获时间；权限、缺失、超限及损坏分别保留为有来源的缺口。"""

        captured = self.contents.get(path)
        observed_at = _now() if captured is None else captured[1]
        self.sources[section] = {"path": str(path), "observed_at": observed_at}
        if captured is not None:
            raw = captured[0]
            metadata = self.snapshots[path]
            if len(raw) > maximum or metadata is None:
                self.gap(section, "EXPORT_INPUT_TOO_LARGE", "not_collected")
                return None
            self.digests[section] = hashlib.sha256(raw).hexdigest()
            self.sources[section].update({"size_bytes": len(raw), "modified_ns": metadata.st_mtime_ns})
            return raw
        before = None
        try:
            _directory(path.parent)
            before = path.lstat()
            if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                self.gap(section, "EXPORT_INPUT_REFUSED", "refused")
                return None
            if before.st_uid not in {0, os.geteuid()} or before.st_mode & 0o022:
                raise PermissionError("export_file_owner")
            if before.st_size > maximum:
                self.gap(section, "EXPORT_INPUT_TOO_LARGE", "not_collected")
                return None
            # 预留实际文件及 EOF 检查的读取额度，失败读取也占预算；已缓存内容不重复计入。
            reservation = before.st_size + 1
            if reservation > _MAX_COLLECTION_BYTES - self.reserved_bytes:
                self.gap(section, "EXPORT_COLLECTION_LIMIT", "not_collected")
                return None
            self.reserved_bytes += reservation
            raw = read_stable_bytes(path, maximum_bytes=before.st_size)
            _directory(path.parent)
            after = path.lstat()
            if not same_stable_file_identity(before, after):
                self.changed = True
                raise OSError("export_file_changed")
            self.snapshots[path] = after
            self.contents[path] = raw, observed_at
            self.digests[section] = hashlib.sha256(raw).hexdigest()
            self.sources[section].update({"size_bytes": len(raw), "modified_ns": after.st_mtime_ns})
            return raw
        except FileNotFoundError:
            self.snapshots[path] = None
            self.sources[section]["status"] = "missing"
            if before is not None:
                self.changed = True
                self.gap(section, "EXPORT_INPUT_CHANGED", "changed_during_collection")
            elif not optional:
                self.gap(section, "EXPORT_INPUT_MISSING", "missing")
        except OSError as error:
            changed = False
            if before is not None:
                try:
                    _directory(path.parent)
                    changed = not same_stable_file_identity(before, path.lstat())
                except OSError:
                    changed = True
            self.changed |= changed
            if isinstance(error, PermissionError):
                self.gap(section, "EXPORT_INPUT_PERMISSION_DENIED", "permission_denied")
            else:
                self.gap(section, "EXPORT_INPUT_CHANGED" if changed else "EXPORT_INPUT_UNAVAILABLE",
                         "changed_during_collection" if changed else "unavailable")
        return None

    def document(
        self, section: str, path: Path, *, schema: str | frozenset[str] | None = None,
    ) -> dict[str, Any] | None:
        raw = self.read(section, path)
        if raw is None:
            return None
        try:
            document = _bounded_document(raw)
        except (UnicodeError, ValueError, RecursionError):
            self.gap(section, "EXPORT_INPUT_INVALID", "invalid")
            return None
        supported = frozenset({schema}) if isinstance(schema, str) else schema
        if supported is not None and (
            not isinstance(document.get("schema"), str) or document["schema"] not in supported
        ):
            self.gap(section, "EXPORT_INPUT_SCHEMA_UNSUPPORTED", "unsupported")
            return None
        return document

    def matches_plan(self, section: str, plan: Mapping[str, Any] | None, digest_key: str) -> bool:
        """只核本次已读材料的原输入摘要，不重新读取文件或扫描资源。"""

        expected = plan.get("inputs", {}).get(digest_key) if plan is not None else None
        if not isinstance(expected, str) or _SHA256.fullmatch(expected) is None:
            self.gap(section, "EXPORT_FROZEN_SOURCE_UNCONFIRMED", "unconfirmed")
            return False
        if self.digests.get(section) != expected:
            self.gap(section, "EXPORT_FROZEN_INPUT_CHANGED", "changed")
            return False
        self.sources[section]["verification"] = "matches_registered_plan"
        return True

    def environment(self, section: str, path: Path) -> dict[str, str] | None:
        raw = self.read(section, path, maximum=256 * 1024)
        if raw is None:
            return None
        try:
            return parse_env_text(raw.decode("utf-8"), label=section)
        except (UnicodeError, DeploymentControlError):
            self.gap(section, "EXPORT_INPUT_INVALID", "invalid")
            return None

    def unchanged(self) -> bool:
        """只重查本次实际读取的少量文件，不遍历历史、模型或业务数据。"""

        if self.changed:
            return False
        for path, directory_before in self.directories.items():
            try:
                _directory(path)
                after = path.lstat()
            except OSError:
                return False
            if (directory_before.st_dev, directory_before.st_ino,
                directory_before.st_mtime_ns, directory_before.st_ctime_ns) != (
                after.st_dev, after.st_ino, after.st_mtime_ns, after.st_ctime_ns,
            ):
                return False
        for path, before in self.snapshots.items():
            try:
                _directory(path.parent)
                after = path.lstat()
            except FileNotFoundError:
                if before is None:
                    continue
                return False
            except OSError:
                return False
            if before is None or not same_stable_file_identity(before, after):
                return False
        return True


def _target(
    collection: _Collection,
    deployment_root: Path | None,
    profile_path: Path | None,
) -> tuple[DeploymentLayout, dict[str, str] | None]:
    """只从显式根或显式 Profile 选择实例，不以活动 Profile 或工作目录为前提。"""

    profile = None
    if profile_path is not None:
        if not profile_path.is_absolute():
            raise control_error("EXPORT_TARGET_INVALID", "profile", "Profile 必须是显式绝对路径", "指定原 Profile 位置")
        profile = collection.environment("declared_configuration", profile_path)
        roles = deployment_input_specs_by_role()
        if profile is not None and profile.get(roles["profile_schema"].name) != DEPLOYMENT_PROFILE_SCHEMA:
            collection.gap("declared_configuration", "EXPORT_INPUT_SCHEMA_UNSUPPORTED", "unsupported")
            profile = None
        if profile is not None:
            value = profile.get(roles["deployment_root"].name)
            if not value or not Path(value).is_absolute():
                raise control_error("EXPORT_TARGET_INVALID", "profile", "Profile 未声明绝对部署根", "核对原部署记录")
            if deployment_root is not None and deployment_root != Path(value):
                raise control_error("INSTANCE_TARGET_MISMATCH", "profile", "Profile 与明确实例根不一致", "选择同一实例")
            deployment_root = Path(value)
    if deployment_root is None:
        raise control_error("INSTANCE_TARGET_REQUIRED", "deployment root", "缺少明确实例目标", "指定 --deployment-root")
    try:
        _directory(deployment_root)
        if any(ord(character) < 32 for character in str(deployment_root)):
            raise OSError("export_root_control_character")
    except OSError as exc:
        raise control_error(
            "EXPORT_TARGET_UNTRUSTED",
            "deployment root",
            "实例根不存在、归属不明或不具备读取权限",
            "核对明确目标、目录归属和读取权限；当前受控导出支持 Linux",
        ) from exc
    return DeploymentLayout(deployment_root), profile


def _reference(value: object) -> str | None:
    return value if isinstance(value, str) and _REFERENCE.fullmatch(value) else None


def _release_selection(collection: _Collection, layout: DeploymentLayout) -> DeploymentReleaseLayout | None:
    raw = collection.read("active_selection", layout.active_release_pointer, maximum=16 * 1024, optional=True)
    if raw is None:
        return None
    try:
        value = raw.decode("utf-8").strip()
        selected = Path(value)
        layout.release_id_from_root(selected)
    except (UnicodeError, ValueError) as exc:
        raise control_error(
            "EXPORT_ACTIVE_TARGET_INVALID",
            "active selection",
            "活动选择不属于明确实例的受控 release",
            "保持现有服务并核对原活动指针及目录归属",
        ) from exc
    return DeploymentReleaseLayout(selected)


def _selected_binding(
    collection: _Collection,
    layout: DeploymentLayout,
    release: DeploymentReleaseLayout,
    plan: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    binding = collection.document(
        "instance_binding", release.instance_binding, schema=DEPLOYMENT_INSTANCE_BINDING_SCHEMA
    )
    if binding is None:
        return None
    identity = DeploymentInstanceIdentity(layout.root)
    if not isinstance(binding.get("deployment_root"), str) or not isinstance(binding.get("instance_id"), str):
        collection.gap("instance_binding", "EXPORT_INPUT_INVALID", "invalid")
        return None
    if binding.get("deployment_root") != str(layout.root) or binding.get("instance_id") != identity.instance_id:
        raise control_error("INSTANCE_TARGET_MISMATCH", "instance binding", "冻结绑定不属于明确实例", "核对原实例材料")
    try:
        materials = instance_materials(binding, release)
        canonical = materials[release.instance_binding]
    except (KeyError, TypeError, ValueError, EdgeSecurityError):
        collection.gap("instance_binding", "EXPORT_INPUT_INVALID", "invalid")
        return None
    collection.digests["instance_binding"] = hashlib.sha256(canonical).hexdigest()
    if (plan is not None
            and {key: binding[key] for key in ("instance_id", "command_name", "network_cidr")} != plan["instance"]):
        collection.gap("instance_binding", "EXPORT_FROZEN_IDENTITY_CHANGED", "changed")
    else:
        collection.matches_plan("instance_binding", plan, "instance_binding_digest")
    for path, expected in materials.items():
        if path == release.instance_binding:
            continue
        section = "instance_material:" + path.relative_to(release.root).as_posix()
        raw = collection.read(section, path)
        if raw is not None:
            if raw != expected:
                collection.gap(section, "EXPORT_FROZEN_INPUT_CHANGED", "changed")
            else:
                collection.sources[section]["verification"] = "matches_instance_binding"
    return binding


def _configuration_value(value: str, descriptor: Mapping[str, object]) -> tuple[str, object]:
    """按随版字段语义选择值；未知、凭据和不透明结构均不输出原文。"""

    kind = descriptor.get("value_kind")
    if descriptor.get("input_kind") == "secret_value" or kind == "omitted":
        return "policy_omitted", None
    if len(value) > 4096 or any(ord(character) < 32 or ord(character) == 127 for character in value):
        return "invalid", None
    try:
        if kind == "boolean":
            return "available", parse_runtime_config_boolean_text(value)
        elif kind == "integer" and len(value) <= 128:
            return "available", parse_runtime_config_integer_text(value)
        elif kind == "number" and len(value) <= 128:
            number = float(value)
            if math.isfinite(number):
                return "available", number
        elif kind == "literal":
            allowed = descriptor.get("allowed_values")
            if isinstance(allowed, list):
                for item in allowed:
                    if type(item) in {str, int, bool} and value == str(item):
                        return "available", item
        elif kind == "path_reference" and descriptor.get("local_path") is True and "://" not in value:
            return "reference_only", value
    except (ValueError, OverflowError):
        pass
    return "invalid", None


def _configuration(
    collection: _Collection,
    layout: DeploymentLayout,
    release: DeploymentReleaseLayout,
    declared: Mapping[str, str] | None,
    plan: Mapping[str, Any] | None,
    *,
    preparation: PackagePreparation | None = None,
) -> tuple[dict[str, object], dict[str, str] | None, dict[str, str] | None]:
    result: dict[str, object] = {"declared": [], "frozen": [], "actual": {"status": "not_confirmed"}}
    profile_path = preparation.profile_path if preparation is not None else release.profile_snapshot
    frozen_profile = collection.environment("frozen_profile", profile_path)
    roles = deployment_input_specs_by_role()
    if frozen_profile is not None:
        if frozen_profile.get(roles["profile_schema"].name) != DEPLOYMENT_PROFILE_SCHEMA:
            collection.gap("frozen_profile", "EXPORT_INPUT_SCHEMA_UNSUPPORTED", "unsupported")
            frozen_profile = None
        elif not frozen_profile.get(roles["deployment_root"].name):
            collection.gap("frozen_profile", "EXPORT_INPUT_INVALID", "invalid")
            frozen_profile = None
        elif frozen_profile.get(roles["deployment_root"].name) != str(layout.root):
            raise control_error(
                "INSTANCE_TARGET_MISMATCH", "frozen profile", "冻结 Profile 不属于明确实例", "核对原实例材料",
            )
        elif preparation is not None:
            if collection.digests["frozen_profile"] != preparation.record["inputs"]["profile_sha256"]:
                collection.gap("frozen_profile", "EXPORT_FROZEN_INPUT_CHANGED", "changed")
                frozen_profile = None
            else:
                collection.sources["frozen_profile"]["verification"] = "matches_preparation"
        elif not collection.matches_plan("frozen_profile", plan, "profile_digest"):
            frozen_profile = None
    paths: dict[str, dict[str, str]] = {}
    for layer, values in (("declared", declared), ("frozen", frozen_profile)):
        if values is None:
            continue
        paths[layer] = {}
        for spec in DEPLOYMENT_INPUT_SPECS:
            if spec.role is None or spec.value_kind != "absolute_path" or not values.get(spec.name):
                continue
            try:
                value = spec.parse(values[spec.name])
                if len(value) > 4096 or any(ord(char) < 32 or ord(char) == 127 for char in value):
                    raise ValueError("path_reference_invalid")
                paths[layer][spec.role] = value
            except ValueError:
                collection.gap(layer + "_profile", "EXPORT_PATH_REFERENCE_INVALID", "invalid")
    result["deployment_paths"] = paths
    result["path_dependencies"] = {
        layer: deployment_path_dependencies(values)
        for layer, values in (("declared", declared), ("frozen", frozen_profile)) if values is not None
    }
    frozen = (frozen_profile if preparation is not None
              else collection.environment("frozen_configuration", release.resolved_environment))
    if preparation is not None:
        result["frozen_phase"] = "preparation_profile"
        result["resolved_environment"] = "not_created"
    elif frozen is not None:
        inputs = plan["inputs"] if plan is not None else {}
        phase = next((phase for phase in ("production", "candidate")
                      if inputs.get(phase + "_resolved_env_digest")
                      == collection.digests["frozen_configuration"]), None)
        if phase is None:
            collection.gap("frozen_configuration", "EXPORT_FROZEN_INPUT_CHANGED", "changed")
            frozen = None
        else:
            result["frozen_phase"] = phase
            collection.sources["frozen_configuration"]["verification"] = "matches_registered_plan"
            result["plan_id"] = plan["plan_id"] if plan is not None else None
    projection_path = (
        release.root
        / deployment_release_input_specs_by_digest_key()["runtime_configuration_deployment_digest"].relative_path
    )
    projection = collection.document("configuration_definition", projection_path)
    if projection is None:
        return result, frozen_profile, frozen
    try:
        _defaults, fields = parse_runtime_configuration_deployment(projection)
    except ValueError as exc:
        status = "unsupported" if str(exc).endswith("unsupported") else "invalid"
        collection.gap("configuration_definition", "EXPORT_FIELDS_" + status.upper(), status)
        return result, frozen_profile, frozen
    if preparation is not None:
        relative = projection_path.relative_to(release.root).as_posix()
        member = next((item for item in preparation.package.files if item.path == relative), None)
        if member is None or collection.digests["configuration_definition"] != member.sha256:
            collection.gap("configuration_definition", "EXPORT_FROZEN_INPUT_CHANGED", "changed")
            return result, frozen_profile, frozen
        collection.sources["configuration_definition"]["verification"] = "matches_package_description"
    elif not collection.matches_plan("configuration_definition", plan, "runtime_configuration_deployment_digest"):
        return result, frozen_profile, frozen
    unprojected: dict[str, int] = {}
    for layer, values in (("declared", declared), ("frozen", frozen)):
        rows: list[dict[str, object]] = []
        if values is None:
            continue
        for name, descriptor in fields.items():
            if name not in values:
                continue
            status, projected_value = _configuration_value(values[name], descriptor)
            row: dict[str, object] = {
                "name": name, "group": descriptor["group"], "input_kind": descriptor["input_kind"],
                "value_status": status,
                "source": ("frozen_profile" if preparation is not None and layer == "frozen"
                           else layer + "_configuration"),
            }
            if status in {"available", "reference_only"}:
                row["value"] = projected_value
            if status == "invalid":
                collection.gap(layer + "_configuration", "EXPORT_CONFIGURATION_VALUE_UNCONFIRMED", "invalid")
            rows.append(row)
        result[layer] = rows
        unprojected[layer] = len(values.keys() - fields.keys())
    result["unprojected_key_count"] = unprojected
    return result, frozen_profile, frozen


def _management(
    collection: _Collection,
    layout: DeploymentLayout,
    release: DeploymentReleaseLayout | None,
) -> tuple[dict[str, object], DeploymentReleaseLayout | None, dict[str, Any] | None, dict[str, Any] | None]:
    """只读选定 release 的登记；无活动选择时只接受唯一已登记准备记录。"""

    index = collection.document("deployment_index", layout.deployment_index_file, schema=INDEX_SCHEMA)
    result: dict[str, object] = {"status": "unconfirmed"}
    if index is None:
        return result, release, None, None
    entries = index.get("deployments")
    if (set(index) != {"schema", "deployments"} or not isinstance(entries, dict) or len(entries) > 4096
            or any(PLAN_ID_PATTERN.fullmatch(key) is None or not isinstance(item, dict)
                   or set(item) != {"release_id", "candidate_ref"}
                   or any(not isinstance(value, str) or _SAFE_REF_PATTERN.fullmatch(value) is None
                          for value in item.values()) for key, item in entries.items())):
        collection.gap("deployment_index", "EXPORT_INDEX_INVALID", "invalid")
        return result, release, None, None
    result["registered_operations"] = len(entries)
    if release is None and collection.sources["active_selection"].get("status") != "missing":
        return result, None, None, None
    matches = [
        plan for plan, item in entries.items() if release is None or item["release_id"] == release.root.name
    ]
    if len(matches) != 1:
        collection.gap("deployment_index", "EXPORT_RELEASE_REGISTRATION_UNCONFIRMED", "unconfirmed")
        return result, release, None, None
    plan_id = matches[0]
    plan = collection.document("deployment_plan", layout.plan_file(plan_id), schema=SUPPORTED_PLAN_SCHEMAS)
    if plan is None:
        return result, release, None, None
    try:
        identity = {key: value for key, value in plan.items() if key != "plan_id"}
        if (plan.get("plan_id") != plan_id
                or hashlib.sha256(canonical_json_bytes(identity)).hexdigest()[:PLAN_ID_HEX_LENGTH] != plan_id):
            raise ValueError("plan_identity_changed")
        plan_package_input(plan)
        require_plan_instance_identity(plan, layout)
        require_index_registration(layout, plan, require_registered=True,
                                    index_snapshot=DeploymentIndexSnapshot(layout, entries))
        source = plan.get("source")
        if (plan.get("deployment_kind") != "install" or not isinstance(source, dict)
                or set(source) != {"commit", "tree_digest"}
                or not isinstance(source["commit"], str) or _COMMIT.fullmatch(source["commit"]) is None
                or not isinstance(source["tree_digest"], str) or _SHA256.fullmatch(source["tree_digest"]) is None):
            raise ValueError("plan_source_invalid")
    except (DeploymentControlError, KeyError, TypeError, ValueError):
        collection.gap("deployment_plan", "EXPORT_REGISTRATION_INVALID", "invalid")
        return result, release, None, None
    release = layout.release_layout(entries[plan_id]["release_id"])
    result.update({"plan_id": plan_id, "deployment_kind": plan["deployment_kind"], "source": dict(source)})
    collection.sources["deployment_plan"]["verification"] = "registered_content_identity"
    run = collection.document("deployment_run", layout.run_file(plan_id), schema=RUN_SCHEMA)
    if run is None:
        return result, release, plan, None
    try:
        if run.get("plan_id") != plan_id:
            raise ValueError("run_identity_changed")
        run_status = run.get("status")
        if not isinstance(run_status, str):
            raise ValueError("run_status_invalid")
        status = DeploymentRunStatus(run_status)
        value = run.get("updated_at")
        if not isinstance(value, str) or len(value) > 64:
            raise ValueError("run_timestamp_invalid")
        parsed = datetime.fromisoformat(value)
        if parsed.utcoffset() is None:
            raise ValueError("run_timestamp_invalid")
        updated_at = parsed.isoformat()
    except (TypeError, ValueError):
        collection.gap("deployment_run", "EXPORT_RUN_INVALID", "invalid")
        return result, release, plan, None
    result.update({"status": status.value, "updated_at": updated_at})
    if collection.sources["active_selection"].get("status") == "missing" and status is DeploymentRunStatus.PROMOTED:
        collection.gap("active_selection", "EXPORT_ACTIVE_SELECTION_MISSING", "missing")
    return result, release, plan, {**run, "updated_at": updated_at}


def _source_snapshot(
    collection: _Collection, release: DeploymentReleaseLayout, plan: Mapping[str, Any] | None,
) -> dict[str, object]:
    """核清单自身内容身份及原计划，不重读清单列举的源码或资源文件。"""

    # 包快照逐项记录已交付成员，尺寸不超过原包描述；其扁平字段由下方快照合同校验。
    raw = collection.read("release_snapshot", release.snapshot_manifest, maximum=MAX_DESCRIPTION_BYTES)
    if raw is None:
        return {"status": "unconfirmed"}
    try:
        document = loads_strict_json(raw.decode("utf-8"))
        if not isinstance(document, dict):
            raise ValueError("snapshot_document_invalid")
        if document.get("schema") != RELEASE_SNAPSHOT_SCHEMA:
            collection.gap("release_snapshot", "EXPORT_INPUT_SCHEMA_UNSUPPORTED", "unsupported")
            return {"status": "unconfirmed"}
        files = document.get("files")
        inputs = plan["inputs"] if plan is not None else {}
        checked_inputs = ("release_identity_digest", "runtime_configuration_deployment_digest")
        input_specs = deployment_release_input_specs_by_digest_key()
        if (set(document) != {"schema", "commit", "tree_digest", "files"}
                or not isinstance(document["commit"], str) or _COMMIT.fullmatch(document["commit"]) is None
                or not isinstance(files, dict)
                or any(not is_canonical_deployment_repository_path(name) or not isinstance(digest, str)
                       or _SHA256.fullmatch(digest) is None for name, digest in files.items())
                or deployment_file_tree_digest(sorted(files.items())) != document["tree_digest"]
                or (plan is not None and (plan["source"]["commit"] != document["commit"]
                                          or plan_snapshot_digest(plan) != document["tree_digest"]
                                          or any(files.get(input_specs[key].relative_path)
                                                 != inputs.get(key) for key in checked_inputs)))):
            raise ValueError("snapshot_identity_changed")
    except (DeploymentControlError, UnicodeError, KeyError, TypeError, ValueError, RecursionError):
        collection.gap("release_snapshot", "EXPORT_SNAPSHOT_INVALID", "invalid")
        return {"status": "unconfirmed"}
    return {"commit": document["commit"], "snapshot_digest": document["tree_digest"],
            "git_tree_digest": plan["source"]["tree_digest"] if plan is not None else None,
            "source": "release_snapshot", "verification": "manifest_only",
            "registered_plan_match": plan is not None, "file_count": len(files)}


def _product(
    collection: _Collection, release: DeploymentReleaseLayout, plan: Mapping[str, Any] | None,
) -> dict[str, object]:
    document = collection.document("product_identity", release.root / RELEASE_IDENTITY_PATH,
                                   schema=RELEASE_IDENTITY_SCHEMA)
    if document is None:
        return {"status": "unconfirmed"}
    try:
        identity = parse_release_identity_payload(RELEASE_IDENTITY_PATH, canonical_json_bytes(document))
    except ValueError:
        collection.gap("product_identity", "EXPORT_PRODUCT_IDENTITY_INVALID", "invalid")
        return {"status": "unconfirmed"}
    verified = collection.matches_plan("product_identity", plan, "release_identity_digest")
    return {"release_version": identity.release_version, "source": "product_identity",
            "verification": "matches_registered_plan" if verified else "recorded_descriptor",
            "module_versions": asdict(identity.module_versions),
            "toolchain_versions": asdict(identity.toolchain_versions)}


def _package(
    collection: _Collection, release: DeploymentReleaseLayout, plan: Mapping[str, Any], product: Mapping[str, object],
) -> dict[str, object]:
    """读取 v7 原包描述并分开表达源码、载荷和快照摘要，不打开任何载荷成员。"""

    expected = plan_package_input(plan)
    if expected is None:
        return {"status": "not_applicable", "input_kind": "source"}
    raw = collection.read("package_description", release.root / DEPLOYMENT_PACKAGE_DESCRIPTION,
                          maximum=MAX_DESCRIPTION_BYTES)
    if raw is None:
        return {"status": "unconfirmed"}
    try:
        package = decode_deployment_package(raw)
    except (UnicodeError, ValueError, RecursionError) as exc:
        unsupported = str(exc) == "package_schema_unsupported"
        collection.gap("package_description", "EXPORT_INPUT_SCHEMA_UNSUPPORTED" if unsupported
                       else "EXPORT_PACKAGE_IDENTITY_INVALID", "unsupported" if unsupported else "invalid")
        return {"status": "unconfirmed"}
    try:
        description_digest = package.description_digest
        if (collection.digests["package_description"] != description_digest
                or description_digest != expected["description_sha256"]
                or package.payload_digest != expected["payload_digest"]
                or package_snapshot_digest(package) != expected["snapshot_digest"]
                or package.source["commit"] != plan["source"]["commit"]
                or package.source["tree_digest"] != plan["source"]["tree_digest"]
                or package.source["commit_time"] != plan["build"]["build_time"]
                or package.recipe_digest != plan["build"]["recipe_digest"]
                or package.images != plan["build"]["prebuilt"]
                or ("release_version" in product and product["release_version"] != package.release_version)):
            raise ValueError("package_identity_changed")
        if not collection.matches_plan("package_description", plan, "package_description_digest"):
            return {"status": "unconfirmed"}
    except (KeyError, TypeError, ValueError):
        collection.gap("package_description", "EXPORT_PACKAGE_IDENTITY_INVALID", "invalid")
        return {"status": "unconfirmed"}
    return {"source": "package_description", "input_kind": "prebuilt_package", "verification": "manifest_only",
            **dict(expected), "release_version": package.release_version, "platform": dict(package.platform),
            "modules": list(package.modules), "management": {
                "python_version": package.management.python_version, "uv_version": package.management.uv_version,
            }, "resource_requirements": [dict(item) for item in package.resources],
            "images": {role: dict(value) for role, value in package.images.items()}}


def _resources(
    collection: _Collection, release: DeploymentReleaseLayout, plan: Mapping[str, Any] | None,
    run: Mapping[str, Any] | None,
) -> dict[str, object]:
    """投影既有镜像与查询资源登记；路径只作引用，凭据摘要与正文均不输出。"""

    result: dict[str, object] = {"declared": {}, "frozen": {}, "actual": {"status": "not_confirmed"}}
    if plan is None:
        return result
    images = deployment_image_specs_by_role()
    try:
        build = plan["build"]
        tag = DEPLOYMENT_IDENTITY_POLICY.image_tag(plan["source"]["commit"], build["recipe_digest"],
                                                 instance_id=plan["instance"]["instance_id"])
        expected = {role: f"{spec.repository}:{tag}" for role, spec in images.items()}
        if build.get("image_tag") != tag or build.get("images") != expected:
            raise ValueError("image_plan_changed")
        result["declared"] = {"source": "deployment_plan", "images": expected}
    except (KeyError, TypeError, ValueError):
        collection.gap("deployment_plan", "EXPORT_IMAGE_REQUIREMENTS_INVALID", "invalid")
    frozen: dict[str, object] = {"plan_id": plan["plan_id"]}
    if run is not None:
        recorded_images = run.get("image_ids")
        package_input = plan_package_input(plan)
        packaged_ids = ({role: value["image_id"] for role, value in plan["build"]["prebuilt"].items()}
                        if package_input is not None else None)
        if (not isinstance(recorded_images, dict) or not recorded_images.keys() <= images.keys()
                or any(not isinstance(value, str)
                or not value.startswith("sha256:") or _SHA256.fullmatch(value[7:]) is None
                for value in recorded_images.values())
                or (packaged_ids is not None
                    and any(packaged_ids[role] != value for role, value in recorded_images.items()))):
            collection.gap("deployment_run", "EXPORT_IMAGE_BINDING_INVALID", "invalid")
        else:
            image_bindings: dict[str, object] = {"source": "deployment_run", "recorded_at": run["updated_at"],
                                               "image_ids": dict(recorded_images)}
            frozen["images"] = image_bindings
            unrecorded = sorted(images.keys() - recorded_images.keys())
            if unrecorded:
                image_bindings["unrecorded_roles"] = unrecorded
                if DeploymentRunStatus(run["status"]).requires_complete_candidate:
                    collection.gap("deployment_run", "EXPORT_IMAGE_BINDING_INVALID", "invalid")
                else:
                    collection.gap("deployment_run", "EXPORT_IMAGE_BINDING_INCOMPLETE", "incomplete")
    binding = collection.document("knowledge_binding", release.knowledge_query_binding)
    if binding is not None:
        if binding.get("schema_version") != 3:
            collection.gap("knowledge_binding", "EXPORT_INPUT_SCHEMA_UNSUPPORTED", "unsupported")
        else:
            try:
                checked = validate_knowledge_query_binding(binding)
                paths = [fact["source"] for group in ("mounts", "query_secrets") for fact in checked[group].values()]
                if any(len(path) > 4096 or any(ord(char) < 32 or ord(char) == 127 for char in path) for path in paths):
                    raise ValueError("binding_path_invalid")
                canonical = canonical_json_bytes(binding) + b"\n"
                collection.digests["knowledge_binding"] = hashlib.sha256(canonical).hexdigest()
                if collection.matches_plan("knowledge_binding", plan, "knowledge_query_binding_digest"):
                    frozen["knowledge"] = {
                        "source": "knowledge_binding", "instance_id": checked["instance_id"],
                        "source_commit": checked["source_commit"],
                        "installation_record_sha256": checked["installation_record_sha256"],
                        "mounts": [{"host_path": fact["source"], "container_path": target, "kind": fact["kind"],
                                    **{key: fact[key] for key in ("device", "inode", "uid", "gid", "mode", "sha256")
                                       if key in fact}} for target, fact in checked["mounts"].items()],
                        "networks": [{"role": role, **{key: fact[key] for key in ("name", "id", "production_address")}}
                                     for role, fact in checked["networks"].items()],
                        "secret_references": [{"name": name, "host_path": fact["source"],
                                               "release_path": str(release.knowledge_query_secret_root / name),
                                               "status": "reference_only"}
                                              for name, fact in checked["query_secrets"].items()],
                    }
            except (KeyError, TypeError, ValueError):
                collection.gap("knowledge_binding", "EXPORT_RESOURCE_BINDING_INVALID", "invalid")
    result["frozen"] = frozen
    return result


def _observations(
    collection: _Collection,
    *,
    layout: DeploymentLayout,
    release: DeploymentReleaseLayout | None,
    binding: Mapping[str, Any] | None,
    profile: Mapping[str, str] | None,
    environment: Mapping[str, str] | None,
    runner_factory: Callable[[], CommandRunner],
) -> dict[str, object]:
    """复用服务与 systemd 的快速采集及五秒协作预算，不调用会读取凭据的存储检查。"""

    if (release is None or binding is None or profile is None or environment is None
            or collection.sources["instance_binding"].get("verification") != "matches_registered_plan"):
        collection.gap("observations", "EXPORT_OBSERVATION_CONTEXT_UNAVAILABLE", "not_collected")
        return {"status": "not_collected", "code": "EXPORT_OBSERVATION_CONTEXT_UNAVAILABLE"}
    if not collection.unchanged():
        collection.changed = True
        return {"status": "changed_during_collection"}
    from agent_contracts.runtime_topology import parse_runtime_topology_document
    from deploy.control_plane.runtime_evidence import RegisteredReleaseQuery
    from deploy.operator_control import OperatorContext, _quick_services, _StatusQuery, _systemd_status
    from scripts.operations.edge_security.runtime import parse_edge_runtime_policy_document

    started = _now()
    try:
        policy = parse_edge_runtime_policy_document(binding["runtime_policy"])
        topology = parse_runtime_topology_document(canonical_json_bytes(binding["runtime_topology"]).decode("utf-8"))
        root_spec = deployment_input_specs_by_role()["instance_root"]
        instance_root = Path(root_spec.parse(profile[root_spec.name]))
        query = _StatusQuery(runner_factory(), time.monotonic() + 5)
        query.policies[release.root] = policy
        query.releases[release.root] = RegisteredReleaseQuery(
            release.root, policy, topology.projection, environment, str(binding["instance_id"]),
        )
        context = OperatorContext(release.root, release.profile_snapshot, profile, layout, instance_root, release.root,
                                  query=query)
    except (DeploymentControlError, EdgeSecurityError, OSError, ValueError, KeyError, TypeError):
        collection.gap("observations", "EXPORT_OBSERVATION_UNAVAILABLE")
        return {"status": "unavailable"}
    checks: dict[str, object] = {}
    complete = True
    for component, action in (("services", _quick_services), ("systemd", _systemd_status)):
        try:
            value = query.collect(component, action, context, query)
        except (DeploymentControlError, EdgeSecurityError, OSError, ValueError, KeyError, TypeError) as exc:
            code = (exc.diagnostics[0].code if isinstance(exc, DeploymentControlError)
                    else "EXPORT_OBSERVATION_UNAVAILABLE")
            value = {"collection_status": "not_collected", "code": code}
        if value.get("collection_status") == "not_collected":
            code = _reference(value.get("code")) or "EXPORT_OBSERVATION_UNAVAILABLE"
            checks[component] = {"collection_status": "not_collected", "code": code}
            collection.gap("observations." + component, code, "not_collected")
            complete = False
        elif component == "systemd" and type(value.get("compliant")) is bool:
            checks[component] = {"compliant": value["compliant"]}
        elif component == "services":
            services: dict[str, object] = {}
            image_specs = deployment_image_specs_by_role()
            for role in DEPLOYMENT_SERVICE_ROLES:
                state = value.get(role)
                if not isinstance(state, Mapping) or state.get("collection_status") == "not_collected":
                    reason = _reference(state.get("code")) if isinstance(state, Mapping) else None
                    code = reason or "EXPORT_OBSERVATION_UNAVAILABLE"
                    services[role] = {"collection_status": "not_collected", "code": code}
                    collection.gap("observations.services." + role, code, "not_collected")
                    complete = False
                    continue
                if (any(type(state.get(key)) is not bool for key in ("present", "running"))
                        or (state["running"] and not state["present"])):
                    services[role] = {"collection_status": "not_collected", "code": "EXPORT_OBSERVATION_INVALID"}
                    collection.gap("observations.services." + role, "EXPORT_OBSERVATION_INVALID", "invalid")
                    complete = False
                    continue
                row = {key: state[key] for key in ("present", "running")}
                health = state.get("health")
                runtime = image_specs[role].compose_runtime
                if isinstance(health, str) and health in {"healthy", "unhealthy", "starting", "unknown"}:
                    row["health"] = health
                elif state["present"] and runtime is not None and runtime.healthcheck is not None:
                    collection.gap("observations.services." + role, "EXPORT_OBSERVATION_INVALID", "invalid")
                    complete = False
                if type(state.get("restart_count")) is int and 0 <= state["restart_count"] <= 2**53 - 1:
                    row["restart_count"] = state["restart_count"]
                services[role] = row
            checks[component] = services
        else:
            collection.gap("observations." + component, "EXPORT_OBSERVATION_INVALID", "invalid")
            complete = False
    return {"started_at": started, "finished_at": _now(), "budget_seconds": 5, "budget_kind": "cooperative",
            "release_id": release.root.name, "status": "complete" if complete else "partial", "checks": checks}


def _preparation_choice(
    collection: _Collection, layout: DeploymentLayout, requested: str | None,
) -> tuple[str | None, bool]:
    """明确选择优先；没有活动版本时只从有界目录读取中选取唯一准备记录。"""

    if requested is not None:
        if _SHA256.fullmatch(requested) is None:
            raise control_error(
                "EXPORT_PREPARATION_INVALID", "preparation", "准备 ID 格式无效", "使用原准备回执中的完整 ID",
            )
        return requested, True
    try:
        _directory(layout.preparations)
        collection.directories[layout.preparations] = layout.preparations.lstat()
        selected = None
        with os.scandir(layout.preparations) as entries:
            for index, entry in enumerate(entries):
                if index >= 256:
                    collection.gap("preparation_selection", "EXPORT_PREPARATION_SELECTION_REQUIRED", "unconfirmed")
                    return None, True
                match = re.fullmatch(r"([0-9a-f]{64})\.json", entry.name)
                if match is None:
                    continue
                if selected is not None:
                    collection.gap("preparation_selection", "EXPORT_PREPARATION_SELECTION_REQUIRED", "unconfirmed")
                    return None, True
                selected = match[1]
        return selected, selected is not None
    except FileNotFoundError:
        return None, False
    except OSError:
        collection.gap("preparation_selection", "EXPORT_PREPARATION_UNAVAILABLE")
        return None, True


def _prepared_export(
    collection: _Collection, layout: DeploymentLayout, preparation_id: str | None,
    declared: Mapping[str, str] | None, report: dict[str, object],
) -> None:
    """消费原准备解析器及同次小材料快照，不读取大载荷或生成计划、绑定和运行成功状态。"""

    from deploy.control_plane.preparation import load_package_preparation

    report["management"] = {"status": "unconfirmed", "preparation_id": preparation_id}
    report["release"] = {"selected_release_id": None, "registered_release_id": None,
                         "running_release": {"status": "not_confirmed"}}
    if preparation_id is None:
        return

    def read_preparation_input(path: Path) -> bytes:
        section = "preparation_input:" + str(path)
        release_relative = path.relative_to(layout.releases) if path.is_relative_to(layout.releases) else None
        descriptor = path == layout.preparation_description(preparation_id) or (
            release_relative is not None and release_relative.parts[1:] == DEPLOYMENT_PACKAGE_DESCRIPTION.parts
        )
        maximum = MAX_DESCRIPTION_BYTES if descriptor else (
            256 * 1024 if path == layout.preparation_profile(preparation_id) else _MAX_INPUT_BYTES
        )
        raw = collection.read(section, path, maximum=maximum)
        if raw is None:
            raise OSError("preparation_input_unavailable")
        if path.suffix == ".json" and not descriptor:
            _bounded_document(raw)
        return raw

    try:
        preparation = load_package_preparation(layout, preparation_id, read_bytes=read_preparation_input)
    except DeploymentControlError as error:
        unsupported = any(item.code == "PREPARATION_SCHEMA_UNSUPPORTED" for item in error.diagnostics)
        collection.gap("preparation", "EXPORT_PREPARATION_UNSUPPORTED" if unsupported else "EXPORT_PREPARATION_INVALID",
                       "unsupported" if unsupported else "invalid")
        return
    except (OSError, ValueError, RecursionError):
        collection.gap("preparation", "EXPORT_PREPARATION_INVALID", "invalid")
        return
    package = preparation.package
    record = preparation.document
    # 准备读取已核对规范描述及快照身份；本次只读投影复用该记录中的已验证摘要。
    inputs = record["inputs"]
    report["preparation"] = dict(record)
    report["management"] = {"status": record["status"], "preparation_id": preparation_id,
                            "deployment_status": record["deployment_status"], "source": "preparation"}
    report["release"] = {"selected_release_id": None, "registered_release_id": None,
                         "prepared_release_id": preparation.package_root.name,
                         "running_release": {"status": "not_confirmed"}}
    report["source"] = {"commit": package.source["commit"], "git_tree_digest": package.source["tree_digest"],
                        "snapshot_digest": inputs["snapshot_digest"], "verification": "recorded_descriptor"}
    report["product"] = {"release_version": package.release_version, "source": "package_description"}
    report["package"] = {
        "input_kind": "prebuilt_package", "verification": "manifest_only",
        "description_sha256": inputs["description_sha256"], "payload_digest": package.payload_digest,
        "platform": dict(package.platform), "modules": list(package.modules),
        "management": {"python_version": package.management.python_version,
                       "uv_version": package.management.uv_version},
        "resource_requirements": [dict(item) for item in package.resources],
    }
    report["configuration"], _profile, _environment = _configuration(
        collection, layout, DeploymentReleaseLayout(preparation.package_root), declared, None,
        preparation=preparation,
    )
    report["resources"] = {
        "declared": {"source": "package_description", "requirements": [dict(item) for item in package.resources]},
        "frozen": {"source": "preparation", "recorded_at": record["updated_at"],
                   "observation": "recorded", "groups": record["resources"],
                   "verification": record["resource_verification"]},
        "actual": {"status": "not_confirmed"},
    }
    if record["resource_verification"]["status"] == "unavailable":
        collection.gap("resources", "EXPORT_RESOURCE_METADATA_UNAVAILABLE")


def collect_deployment_export(
    *,
    deployment_root: Path | None,
    profile_path: Path | None = None,
    preparation_id: str | None = None,
    observe: bool = False,
    runner_factory: Callable[[], CommandRunner],
) -> tuple[DeploymentLayout, dict[str, object]]:
    """收集一个现场用途报告；没有活动 Profile 时仍保留可确认的静态事实。"""

    started = _now()
    collection = _Collection()
    layout, declared = _target(collection, deployment_root, profile_path)
    identity = DeploymentInstanceIdentity(layout.root)
    report: dict[str, object] = {
        "schema": DEPLOYMENT_EXPORT_SCHEMA,
        "purpose": "deployment_inventory",
        "generator_version": APPLICATION_VERSION,
        "started_at": started,
        "instance": {
            "deployment_root": str(layout.root),
            "derived_instance_id": identity.instance_id,
            "identity_status": "declared",
        },
        "scope": {
            "platform": "linux",
            "static": ["registration", "release_descriptors", "configuration", "recorded_resource_bindings"],
            "observations": observe,
            "observation_components": ["services", "systemd"] if observe else [],
            "excluded": ["credential_contents", "opaque_configuration_values", "deep_diagnostics", "resource_rehash",
                         "source_rehash", "storage_credential_verification"],
        },
        "directories": {
            key: str(value)
            for key, value in {
                "deployment": layout.root,
                "releases": layout.releases,
                "control": layout.control,
                "candidates": layout.candidates,
                "evidence": layout.evidence,
                "exports": layout.exports,
            }.items()
        },
        "configuration": {"declared": [], "frozen": [], "actual": {"status": "not_confirmed"}},
        "resources": {"declared": {}, "frozen": {}, "actual": {"status": "not_confirmed"}},
    }
    active = None if preparation_id is not None else _release_selection(collection, layout)
    preparation_selected = False
    if preparation_id is not None or (
        active is None and collection.sources.get("active_selection", {}).get("status") == "missing"
    ):
        preparation_id, preparation_selected = _preparation_choice(collection, layout, preparation_id)
    if preparation_selected:
        _prepared_export(collection, layout, preparation_id, declared, report)
        report["observations"] = {"status": "not_applicable" if observe else "not_requested"}
        return layout, _finish_export(collection, report)
    management, release, plan, run = _management(collection, layout, active)
    report["management"] = management
    report["release"] = {"selected_release_id": active.root.name if active is not None else None,
                         "registered_release_id": release.root.name if release is not None else None,
                         "running_release": {"status": "not_confirmed"}}
    binding = None
    frozen_profile = None
    environment = None
    if release is not None:
        binding = _selected_binding(collection, layout, release, plan)
        if binding is not None:
            verified = collection.sources["instance_binding"].get("verification") == "matches_registered_plan"
            report["instance"] = {
                "deployment_root": str(layout.root),
                "instance_id": identity.instance_id,
                "command_name": binding["command_name"],
                "network_cidr": binding["network_cidr"],
                "identity_status": "frozen_binding" if verified else "recorded_binding",
                "source": "instance_binding",
            }
        report["source"] = _source_snapshot(collection, release, plan)
        product = _product(collection, release, plan)
        report["product"] = product
        if plan is not None:
            report["package"] = _package(collection, release, plan, product)
        report["configuration"], frozen_profile, environment = _configuration(
            collection, layout, release, declared, plan,
        )
        report["resources"] = _resources(collection, release, plan, run)
    report["observations"] = (
        _observations(
            collection,
            layout=layout,
            release=active,
            binding=binding,
            profile=frozen_profile,
            environment=environment,
            runner_factory=runner_factory,
        )
        if observe
        else {"status": "not_requested"}
    )
    return layout, _finish_export(collection, report)


def _finish_export(collection: _Collection, report: dict[str, object]) -> dict[str, object]:
    """统一核对采集一致性与交付预算；准备记录和已登记部署使用同一结果语义。"""

    consistent = collection.unchanged()
    if not consistent:
        collection.gap("consistency", "EXPORT_INPUT_CHANGED", "changed_during_collection")
        report["observations"] = {"status": "changed_during_collection"}
    report.update(
        {
            "finished_at": _now(),
            "consistency": "stable" if consistent else "changed_during_collection",
            "sources": collection.sources,
            "gaps": collection.gaps,
            "collection_status": "partial" if collection.gaps else "complete",
        }
    )
    if len(canonical_json_bytes(report)) + 1 > _MAX_REPORT_BYTES:
        raise control_error("EXPORT_REPORT_TOO_LARGE", "report", "部署清单超过输出上限", "核对输入规模和格式")
    return report


def write_deployment_export(
    layout: DeploymentLayout, report: Mapping[str, object], output: Path | None
) -> dict[str, object]:
    """以 0600 原子交付单份 JSON；保存结果与采集完整性互不替代。"""

    if output is None:
        ensure_private_directory_chain(layout.root, layout.exports)
        timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
        output = layout.exports / f"deployment-{timestamp}.json"
    if not output.is_absolute():
        raise control_error("EXPORT_OUTPUT_INVALID", "output", "输出必须是显式绝对路径", "选择受控目录中的新文件")
    try:
        _directory(output.parent)
    except OSError as exc:
        raise control_error(
            "EXPORT_OUTPUT_UNTRUSTED", "output", "输出父目录不存在或归属不明", "选择可写的受控目录"
        ) from exc
    content = canonical_json_bytes(report) + b"\n"
    if len(content) > _MAX_REPORT_BYTES:
        raise control_error("EXPORT_REPORT_TOO_LARGE", "report", "部署清单超过输出上限", "核对输入规模和格式")
    atomic_write(output, content, mode=0o600, replace_existing=False)
    return {
        "schema": DEPLOYMENT_EXPORT_RECEIPT_SCHEMA,
        "purpose": "deployment_inventory",
        "saved": True,
        "output": str(output),
        "size_bytes": len(content),
        "sha256": hashlib.sha256(content).hexdigest(),
        "collection_status": report["collection_status"],
        "health_assessment": "not_inferred_from_export",
    }
