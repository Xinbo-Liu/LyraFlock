"""标准安装包的固定身份与文件清单；描述不含现场路径、凭据或自身归档摘要。"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from pathlib import PurePosixPath, PureWindowsPath
from types import MappingProxyType
from typing import Final

from agent_contracts.deployment.oci import LocalLinuxAmd64ImageLockV1
from agent_contracts.deployment.release import DEPLOYMENT_IDENTITY_POLICY, deployment_file_tree_digest
from agent_contracts.foundation.strict_json import canonical_json_bytes, loads_strict_json
from agent_contracts.foundation.versions import APPLICATION_VERSION_PATTERN, EXACT_VERSION_PATTERN

DEPLOYMENT_PACKAGE_SCHEMA: Final[str] = "lyraflockDeploymentPackage/v1"
DEPLOYMENT_PACKAGE_DESCRIPTION: Final[PurePosixPath] = PurePosixPath("deploy/package.json")
DEPLOYMENT_PACKAGE_IMAGE_DIRECTORY: Final[PurePosixPath] = PurePosixPath("images")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_CONTROL_CHARACTERS = re.compile(r"[\x00-\x1f\x7f]")


def package_relative_path(value: object) -> str:
    """接受规范相对包成员；同时拒绝 POSIX 越界与 Windows 驱动器、流及分隔符。"""

    if (
        not isinstance(value, str) or not value or "\\" in value
        or _CONTROL_CHARACTERS.search(value) is not None
    ):
        raise ValueError("package_path_invalid")
    path = PurePosixPath(value)
    if (
        path.is_absolute() or path.as_posix() != value or not path.parts
        or any(part in {".", ".."} or ":" in part for part in path.parts)
        or PureWindowsPath(value).drive
    ):
        raise ValueError("package_path_invalid")
    return value


def image_archive_path(role: str) -> str:
    """镜像原件使用独立载荷区；该区域不容纳管理代码、运行时或配置成员。"""

    name = package_relative_path(role)
    if len(PurePosixPath(name).parts) != 1:
        raise ValueError("package_image_role_invalid")
    return (DEPLOYMENT_PACKAGE_IMAGE_DIRECTORY / f"{name}.tar").as_posix()


def _object(value: object, fields: set[str], label: str) -> Mapping[str, object]:
    if not isinstance(value, dict) or set(value) != fields:
        raise ValueError(f"package_{label}_fields_invalid")
    return value


def _text(value: object, label: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip() or any(ord(char) < 32 for char in value):
        raise ValueError(f"package_{label}_invalid")
    return value


def _digest(value: object) -> str:
    if not isinstance(value, str) or _SHA256.fullmatch(value) is None:
        raise ValueError("package_digest_invalid")
    return value


def _texts(value: object, label: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ValueError(f"package_{label}_invalid")
    values = tuple(_text(item, label) for item in value)
    if len(values) != len(set(values)):
        raise ValueError(f"package_{label}_duplicate")
    return values


def parse_package_image(value: object) -> Mapping[str, str]:
    """共用既有 OCI 引用合同解析固定镜像与包内原件路径。"""

    item = _object(value, {"reference", "image_id", "archive"}, "image")
    reference = _text(item["reference"], "image_reference")
    image_id = _text(item["image_id"], "image_id")
    try:
        LocalLinuxAmd64ImageLockV1(reference, reference.rpartition("@")[2])
        if re.fullmatch(r"sha256:[0-9a-f]{64}", image_id) is None:
            raise ValueError("package_image_id_invalid")
    except ValueError as exc:
        raise ValueError("package_image_identity_invalid") from exc
    return MappingProxyType({
        "reference": reference, "image_id": image_id, "archive": package_relative_path(item["archive"]),
    })


def parse_package_platform(value: object) -> Mapping[str, str]:
    """包描述与发行索引共用平台、架构和运行方式的唯一支持范围。"""

    platform = _object(value, {"os", "architecture", "runtime_mode"}, "platform")
    result = {key: _text(item, "platform") for key, item in platform.items()}
    if result["architecture"] != "amd64" or (
        result["os"], result["runtime_mode"]
    ) not in {("linux", "container"), ("linux", "management"), ("windows", "management")}:
        raise ValueError("package_platform_unsupported")
    return MappingProxyType(result)


@dataclass(frozen=True, slots=True)
class PackageFile:
    """一个普通载荷成员；执行权限与内容身份共同冻结。"""

    path: str
    sha256: str
    size_bytes: int
    executable: bool


@dataclass(frozen=True, slots=True)
class PackageManagement:
    """包内入口、随版解释器及明确可读取的既有管理格式。"""

    python: str
    uv: str
    entry: str
    python_version: str
    uv_version: str
    plan_schemas: tuple[str, ...]
    run_schemas: tuple[str, ...]
    instance_binding_schemas: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class DeploymentPackage:
    """由固定来源和打包选择生成的只读发行投影，不作为第二份依赖定义。"""

    release_version: str
    source: Mapping[str, str]
    platform: Mapping[str, str]
    modules: tuple[str, ...]
    files: tuple[PackageFile, ...]
    management: PackageManagement
    recipe_digest: str
    images: Mapping[str, Mapping[str, str]]
    resources: tuple[Mapping[str, str], ...]

    @property
    def payload_digest(self) -> str:
        """返回包载荷摘要；原始源码树身份保留在 source.tree_digest。"""

        return deployment_file_tree_digest([(item.path, item.sha256) for item in self.files])

    @property
    def path_requirements(self) -> dict[str, int]:
        """从实际成员派生路径长度，不推断未声明的运行时子路径上界。"""

        paths = [item.path for item in self.files] + [DEPLOYMENT_PACKAGE_DESCRIPTION.as_posix()]
        components = [part for path in paths for part in PurePosixPath(path).parts]
        return {
            "relative_utf8_bytes": max(len(path.encode("utf-8")) for path in paths),
            "component_utf8_bytes": max(len(part.encode("utf-8")) for part in components),
            "relative_utf16_units": max(len(path.encode("utf-16-le")) // 2 for path in paths),
            "component_utf16_units": max(len(part.encode("utf-16-le")) // 2 for part in components),
        }

    def document(self) -> dict[str, object]:
        """生成稳定描述；外层归档摘要只由产品根索引或现场收据记录。"""

        return {
            "schema": DEPLOYMENT_PACKAGE_SCHEMA,
            "release_version": self.release_version,
            "source": dict(self.source),
            "platform": dict(self.platform),
            "modules": list(self.modules),
            "files": [{"path": item.path, "sha256": item.sha256, "size_bytes": item.size_bytes,
                       "executable": item.executable} for item in self.files],
            "management": {
                **asdict(self.management),
                "plan_schemas": list(self.management.plan_schemas),
                "run_schemas": list(self.management.run_schemas),
                "instance_binding_schemas": list(self.management.instance_binding_schemas),
            },
            "recipe_digest": self.recipe_digest,
            "images": {role: dict(value) for role, value in self.images.items()},
            "resources": [dict(value) for value in self.resources],
            "path_requirements": self.path_requirements,
        }

    def canonical_bytes(self) -> bytes:
        """返回根索引引用的规范 UTF-8 描述字节。"""

        return canonical_json_bytes(self.document()) + b"\n"

    @property
    def description_digest(self) -> str:
        """返回规范描述摘要，与载荷树及原始源码树分别记录。"""

        return hashlib.sha256(self.canonical_bytes()).hexdigest()


def parse_deployment_package(value: object) -> DeploymentPackage:
    """严格解析包描述并核对成员、入口、平台与派生路径需求的闭合关系。"""

    root = _object(value, {
        "schema", "release_version", "source", "platform", "modules", "files", "management",
        "recipe_digest", "images", "resources", "path_requirements",
    }, "description")
    if root["schema"] != DEPLOYMENT_PACKAGE_SCHEMA:
        raise ValueError("package_schema_unsupported")
    version = _text(root["release_version"], "release_version")
    if APPLICATION_VERSION_PATTERN.fullmatch(version) is None:
        raise ValueError("package_release_version_invalid")
    source = _object(root["source"], {"commit", "tree_digest", "commit_time"}, "source")
    commit = _text(source["commit"], "source_commit")
    if re.fullmatch(r"[0-9a-f]{40}", commit) is None:
        raise ValueError("package_source_commit_invalid")
    commit_time = DEPLOYMENT_IDENTITY_POLICY.build_time(_text(source["commit_time"], "commit_time"))
    platform_values = parse_package_platform(root["platform"])
    modules = _texts(root["modules"], "modules")
    if not modules or any(package_relative_path(module) != module for module in modules):
        raise ValueError("package_modules_invalid")
    raw_files = root["files"]
    if not isinstance(raw_files, list) or not raw_files:
        raise ValueError("package_files_invalid")
    files: list[PackageFile] = []
    file_fields = set(PackageFile.__dataclass_fields__)
    for raw_file in raw_files:
        item = _object(raw_file, file_fields, "file")
        path = package_relative_path(item["path"])
        size, executable = item["size_bytes"], item["executable"]
        if type(size) is not int or size < 0 or type(executable) is not bool:
            raise ValueError("package_file_metadata_invalid")
        files.append(PackageFile(path, _digest(item["sha256"]), size, executable))
    paths = [item.path for item in files]
    path_set = set(paths)
    if paths != sorted(path_set) or DEPLOYMENT_PACKAGE_DESCRIPTION.as_posix() in path_set:
        raise ValueError("package_file_inventory_invalid")
    snapshot_paths = path_set | {DEPLOYMENT_PACKAGE_DESCRIPTION.as_posix()}
    if any(parent.as_posix() in snapshot_paths for path in snapshot_paths for parent in PurePosixPath(path).parents):
        raise ValueError("package_file_directory_collision")
    if platform_values["os"] == "windows":
        folded = [path.casefold() for path in snapshot_paths]
        folded_set = set(folded)
        if (
            len(folded) != len(folded_set)
            or any(parent.as_posix() in folded_set for path in folded for parent in PurePosixPath(path).parents)
            or any(
            part.endswith((" ", ".")) or PureWindowsPath(part).is_reserved() or any(char in part for char in '<>"|?*')
            for path in paths for part in PurePosixPath(path).parts
            )
        ):
            raise ValueError("package_windows_path_invalid")
    management = _object(root["management"], set(PackageManagement.__dataclass_fields__), "management")
    entry_paths = {key: package_relative_path(management[key]) for key in ("python", "uv", "entry")}
    file_map = {item.path: item for item in files}
    if any(path not in file_map for path in entry_paths.values()) or any(
        not file_map[entry_paths[key]].executable for key in ("python", "uv")
    ):
        raise ValueError("package_management_entry_missing")
    versions = {key: _text(management[key], key) for key in ("python_version", "uv_version")}
    if any(EXACT_VERSION_PATTERN.fullmatch(version) is None for version in versions.values()):
        raise ValueError("package_management_version_invalid")
    schemas = {
        key: _texts(management[key], key)
        for key in ("plan_schemas", "run_schemas", "instance_binding_schemas")
    }
    if any(not items for items in schemas.values()):
        raise ValueError("package_management_capability_missing")
    raw_images = root["images"]
    if not isinstance(raw_images, dict):
        raise ValueError("package_images_invalid")
    images: dict[str, Mapping[str, str]] = {}
    for role, raw_image in raw_images.items():
        role = _text(role, "image_role")
        item = parse_package_image(raw_image)
        archive = item["archive"]
        if archive != image_archive_path(role) or archive not in file_map or file_map[archive].executable:
            raise ValueError("package_image_archive_invalid")
        images[role] = item
    image_directory = DEPLOYMENT_PACKAGE_IMAGE_DIRECTORY.as_posix()

    def in_image_directory(path: str) -> bool:
        normalized = path.casefold() if platform_values["os"] == "windows" else path
        return PurePosixPath(normalized).is_relative_to(image_directory)

    if (any(in_image_directory(path) for path in entry_paths.values())
            or {path for path in paths if in_image_directory(path)} != {item["archive"] for item in images.values()}):
        raise ValueError("package_image_management_overlap")
    if (platform_values["runtime_mode"] == "container") != bool(images):
        raise ValueError("package_runtime_images_invalid")
    raw_resources = root["resources"]
    if not isinstance(raw_resources, list):
        raise ValueError("package_resources_invalid")
    resources: list[Mapping[str, str]] = []
    selected_inputs: dict[tuple[str, str], str] = {}
    requirement_paths: set[str] = set()
    for raw_resource in raw_resources:
        item = _object(raw_resource, {"platform", "module", "input_id", "requirements"}, "resource")
        resource = {key: _text(value, "resource") for key, value in item.items()}
        package_relative_path(resource["platform"])
        package_relative_path(resource["module"])
        _digest(resource["input_id"])
        requirements = package_relative_path(resource["requirements"])
        if resource["platform"] not in {
            f"{platform_values['os']}/{platform_values['architecture']}", "shared/noarch",
        }:
            raise ValueError("package_resource_selection_mismatch")
        if requirements not in file_map or file_map[requirements].executable:
            raise ValueError("package_resource_requirements_missing")
        selection = (resource["platform"], resource["module"])
        if selection in selected_inputs:
            if selected_inputs[selection] == resource["input_id"]:
                raise ValueError("package_resource_duplicate")
            raise ValueError("package_resource_selection_duplicate")
        if requirements in requirement_paths:
            raise ValueError("package_resource_requirements_duplicate")
        selected_inputs[selection] = resource["input_id"]
        requirement_paths.add(requirements)
        resources.append(MappingProxyType(resource))
    result = DeploymentPackage(
        version, MappingProxyType({
            "commit": commit, "tree_digest": _digest(source["tree_digest"]), "commit_time": commit_time,
        }),
        MappingProxyType(platform_values), modules, tuple(files),
        PackageManagement(
            entry_paths["python"], entry_paths["uv"], entry_paths["entry"],
            versions["python_version"], versions["uv_version"],
            schemas["plan_schemas"], schemas["run_schemas"], schemas["instance_binding_schemas"],
        ),
        _digest(root["recipe_digest"]), MappingProxyType(images), tuple(resources),
    )
    expected_path_budget = result.path_requirements
    path_budget = _object(root["path_requirements"], set(expected_path_budget), "path_requirements")
    if any(type(value) is not int for value in path_budget.values()) or path_budget != expected_path_budget:
        raise ValueError("package_path_requirements_mismatch")
    return result


def decode_deployment_package(raw: bytes) -> DeploymentPackage:
    """从严格 JSON 读取包描述；重复字段及非有限数不会进入后续解析。"""

    return parse_deployment_package(loads_strict_json(raw.decode("utf-8")))
