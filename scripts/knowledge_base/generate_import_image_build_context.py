#!/usr/bin/env python3
"""在调用方指定根生成或复核复用两个受 binding 管理镜像的确定性构建上下文。"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import hmac
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tomllib
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import Final
from urllib.parse import unquote

from agent_contracts.deployment.repository_path import is_canonical_deployment_repository_path
from host_filesystem.durability import fsync_directory
from scripts.assets.locked_inputs import AssetPreparationError, python_dependency_selection, python_target_platform
from scripts.assets.system_packages import system_package_context
from scripts.common.descriptor_io import write_all_bytes
from scripts.common.install_source_identity import git_hidden_entries_match_commit, git_source_environment
from scripts.common.release_identity import parse_release_identity_payload
from scripts.common.source_archive import SourceArchive, is_source_archive, verify_source_archive
from scripts.common.source_urls import parse_https_source
from scripts.knowledge_base._build_input_primitives import (
    canonical_json_bytes,
    canonical_json_digest,
    stable_file_identity,
)
from scripts.knowledge_base.import_worker_image_build_inputs import (
    ImportWorkerImageBuildInputsError,
    ImportWorkerImageBuildInputsV1,
    LockedFileV1,
    read_import_worker_image_build_inputs_v1,
)
from scripts.knowledge_base.project_runtime_tools import RuntimeToolsInputError, read_runtime_tool_files_v1

_NOFOLLOW: Final[int] = int(getattr(os, "O_NOFOLLOW", 0))
_CLOEXEC: Final[int] = int(getattr(os, "O_CLOEXEC", 0))
_BINARY: Final[int] = int(getattr(os, "O_BINARY", 0))
_NONBLOCK: Final[int] = int(getattr(os, "O_NONBLOCK", 0))
_BUILD_SUPPORT_PATHS: Final[tuple[str, ...]] = (
    "deploy/install_system_packages.py",
    "deploy/system-packages.lock.json",
    "start.py",
    "scripts/knowledge_base/evaluation/run_version_evaluation.py",
    "deploy/knowledge_base/kb-one-shot-runner-v1",
    "deploy/knowledge_base/ssh-restic-v1",
    "deploy/knowledge_base/precompile_docling_pdf.py",
    "deploy/knowledge_base/verify_docling_build_inputs.py",
    "deploy/knowledge_base/verify_project_build_inputs.py",
)
_PROJECT_REQUIREMENTS_PATH: Final[str] = "build-inputs/project-locked-requirements.txt"
_PROJECT_TOOL_IDENTITY_PATH: Final[str] = "build-inputs/project-build-tool-identity.json"
_VERSION: Final[re.Pattern[str]] = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
_DIGEST: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{64}")
_UV_VERSION_OUTPUT: Final[re.Pattern[str]] = re.compile(
    r"uv (?P<version>(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*))"
    r"(?: \([0-9A-Za-z._:+/-]+(?: [0-9A-Za-z._:+/-]+)*\))?"
)


class BuildContextGenerationError(RuntimeError):
    """源码快照、离线输入或两次项目 wheel 构建无法形成同一不可变身份。"""


class _BuildContextExecutableV1(StrEnum):
    GIT = "git"
    UV = "uv"


class _GitOperationV1(StrEnum):
    ARCHIVE = "archive"
    CONFIG = "config"
    HASH_OBJECT = "hash-object"
    LS_FILES = "ls-files"
    LS_TREE = "ls-tree"
    SHOW = "show"
    STATUS = "status"


class _UvOperationV1(StrEnum):
    BUILD = "build"
    EXPORT = "export"
    PIP_INSTALL = "pip_install"
    VERSION = "version"


@dataclass(frozen=True, slots=True)
class BuildContextCommandV1:
    """构建上下文只允许的本机 Git 或锁定 uv 命令。"""

    executable: _BuildContextExecutableV1
    operation: _GitOperationV1 | _UvOperationV1
    argv: tuple[str, ...]

    def __post_init__(self) -> None:
        """拒绝空分段、控制字符、非绝对 uv 路径及未登记的命令前缀。"""

        if (
            type(self.argv) is not tuple
            or len(self.argv) < 2
            or any(not isinstance(item, str) or not item or _has_control_character_v1(item) for item in self.argv)
        ):
            raise BuildContextGenerationError("build_context_command_invalid")
        if self.executable is _BuildContextExecutableV1.GIT:
            if not isinstance(self.operation, _GitOperationV1) or self.argv[:2] != ("git", self.operation.value):
                raise BuildContextGenerationError("build_context_command_invalid")
            return
        if not isinstance(self.operation, _UvOperationV1) or not Path(self.argv[0]).is_absolute():
            raise BuildContextGenerationError("build_context_command_invalid")
        expected_prefix = {
            _UvOperationV1.BUILD: ("build",),
            _UvOperationV1.EXPORT: ("export",),
            _UvOperationV1.PIP_INSTALL: ("pip", "install"),
            _UvOperationV1.VERSION: ("--version",),
        }[self.operation]
        if self.argv[1 : 1 + len(expected_prefix)] != expected_prefix:
            raise BuildContextGenerationError("build_context_command_invalid")


def _git_command_v1(operation: _GitOperationV1, *arguments: str) -> BuildContextCommandV1:
    """构造固定本地 Git 读取命令。"""

    if not isinstance(operation, _GitOperationV1):
        raise BuildContextGenerationError("build_context_command_invalid")
    if (
        operation is _GitOperationV1.LS_FILES and arguments != ("-v", "-z", "--", ".")
        or operation is _GitOperationV1.CONFIG and arguments not in {
            ("--type=bool", "--default=true", "--get", "core.symlinks"),
            ("--type=bool", "--default=true", "--get", "core.filemode"),
        }
        or operation is _GitOperationV1.HASH_OBJECT and not (
            len(arguments) == 3 and arguments[1] == "--"
            and (arguments[0] == "--no-filters" or arguments[0].startswith("--path="))
        )
    ):
        raise BuildContextGenerationError("build_context_command_invalid")
    return BuildContextCommandV1(_BuildContextExecutableV1.GIT, operation, ("git", operation.value, *arguments))


def _uv_command_v1(
    uv_binary: Path,
    operation: _UvOperationV1,
    *arguments: str,
) -> BuildContextCommandV1:
    """构造固定绝对 uv 路径与封闭操作命令。"""

    if not isinstance(uv_binary, Path) or not uv_binary.is_absolute() or not isinstance(operation, _UvOperationV1):
        raise BuildContextGenerationError("build_context_command_invalid")
    prefix = {
        _UvOperationV1.BUILD: ("build",),
        _UvOperationV1.EXPORT: ("export",),
        _UvOperationV1.PIP_INSTALL: ("pip", "install"),
        _UvOperationV1.VERSION: ("--version",),
    }[operation]
    return BuildContextCommandV1(
        _BuildContextExecutableV1.UV,
        operation,
        (os.fspath(uv_binary), *prefix, *arguments),
    )


def _has_control_character_v1(value: str) -> bool:
    """拒绝命令分段中的 ASCII 控制字符。"""

    return any(ord(character) < 0x20 or ord(character) == 0x7F for character in value)


@dataclass(frozen=True, slots=True)
class ProjectToolchainIdentityV1:
    """发布真源锁定的项目镜像构建工具身份。"""

    python_version: str
    target_python_platform: str
    uv_version: str
    uv_binary_sha256: str

    def as_record(self) -> dict[str, object]:
        """投影发布版本与本次实际 uv 二进制摘要，不另建工具版本真源。

        返回:
            dict[str, object]: 原完整 build-input-manifest 使用的固定工具身份对象。
        """

        return {
            "schema_version": 1,
            "python_version": self.python_version,
            "target_python_platform": self.target_python_platform,
            "uv_version": self.uv_version,
            "uv_binary_sha256": self.uv_binary_sha256,
        }


@dataclass(frozen=True, slots=True)
class _LockedWheelIdentityV1:
    """uv.lock 中一个可下载 wheel 的精确制品与发行包身份。"""

    digest: str
    package_name: str
    package_version: str


def main(argv: Sequence[str] | None = None) -> int:
    """解析离线构建上下文参数并把稳定失败映射为命令行退出码。

    参数:
        argv（Sequence[str] | None）表示显式命令参数；为空时读取当前进程参数。

    返回:
        int: 上下文生成成功返回零，候选输入或制品身份失败返回一。
    """

    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--source-root", required=True, type=Path)
    parser.add_argument("--output-root", required=True, type=Path)
    parser.add_argument("--candidate-lock", required=True, type=Path)
    parser.add_argument("--version-manifest", required=True, type=Path)
    parser.add_argument("--project-dependency-wheelhouse", required=True, type=Path)
    parser.add_argument("--docling-wheelhouse", required=True, type=Path)
    parser.add_argument("--docling-model-root", required=True, type=Path)
    parser.add_argument("--component-oci-root", required=True, type=Path)
    parser.add_argument("--system-package-root", required=True, type=Path)
    parser.add_argument("--uv-binary", type=Path, default=Path("/usr/local/bin/uv"))
    arguments = parser.parse_args(argv)
    try:
        generate_build_context_v1(
            source_root=arguments.source_root,
            output_root=arguments.output_root,
            candidate_lock=arguments.candidate_lock,
            version_manifest=arguments.version_manifest,
            project_dependency_wheelhouse=arguments.project_dependency_wheelhouse,
            docling_wheelhouse=arguments.docling_wheelhouse,
            docling_model_root=arguments.docling_model_root,
            component_oci_root=arguments.component_oci_root,
            system_package_root=arguments.system_package_root,
            uv_binary=arguments.uv_binary,
        )
    except BuildContextGenerationError as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0


def generate_build_context_v1(
    *,
    source_root: Path,
    output_root: Path,
    candidate_lock: Path,
    version_manifest: Path,
    project_dependency_wheelhouse: Path,
    docling_wheelhouse: Path,
    docling_model_root: Path,
    component_oci_root: Path,
    system_package_root: Path,
    uv_binary: Path,
) -> Path:
    """首次双构建生成 context/manifest；已有输出须完整复核当前输入与制品后才可复用。

    参数:
        source_root（Path）表示必须干净且可解析唯一提交的源码仓库根。
        output_root（Path）表示新建输出或待只读复核的现有输出；已有目录失败时不修改。
        candidate_lock（Path）表示登记镜像、工具和离线制品身份的候选锁。
        version_manifest（Path）表示与候选锁联合核对的冻结版本清单。
        project_dependency_wheelhouse（Path）表示项目锁定依赖 wheel 的离线来源。
        docling_wheelhouse（Path）表示 Docling 运行依赖 wheel 的离线来源。
        docling_model_root（Path）表示解析器模型文件的只读离线来源。
        component_oci_root（Path）表示含锁定 Restic 组件完整 OCI 的离线来源。
        system_package_root（Path）表示知识库 Debian 系统包原件的完整离线资产组。
        uv_binary（Path）表示版本受发布真源锁定的绝对 uv 可执行文件。

    返回:
        Path: 生成并冻结的 ``build-input-manifest.json`` 绝对路径。
    """

    paths = (
        source_root,
        output_root,
        candidate_lock,
        version_manifest,
        project_dependency_wheelhouse,
        docling_wheelhouse,
        docling_model_root,
        component_oci_root,
        system_package_root,
        uv_binary,
    )
    if any(not isinstance(path, Path) or not path.is_absolute() for path in paths):
        raise BuildContextGenerationError("build_context_argument_invalid")
    try:
        locked = read_import_worker_image_build_inputs_v1(
            candidate_lock=candidate_lock,
            version_manifest=version_manifest,
        )
    except ImportWorkerImageBuildInputsError as error:
        raise BuildContextGenerationError(str(error)) from error
    source_revision, source_date_epoch = require_clean_revision_v1(source_root)
    toolchain_identity = read_project_toolchain_identity_v1(
        source_root=source_root,
        source_revision=source_revision,
        uv_binary_sha256="sha256:" + _sha256(uv_binary),
        base_image_reference=locked.project.base_image_reference,
    )
    _require_uv_version_v1(uv_binary, expected_version=toolchain_identity.uv_version)
    if os.path.lexists(output_root):
        try:
            manifest_path = verify_build_context_v1(
                source_root=source_root,
                output_root=output_root,
                locked=locked,
                source_revision=source_revision,
                toolchain_identity=toolchain_identity,
                project_dependency_wheelhouse=project_dependency_wheelhouse,
                docling_wheelhouse=docling_wheelhouse,
                docling_model_root=docling_model_root,
                component_oci_root=component_oci_root,
                system_package_root=system_package_root,
            )
            if "sha256:" + _sha256(uv_binary) != toolchain_identity.uv_binary_sha256:
                raise BuildContextGenerationError("uv_binary_changed_during_build")
            return manifest_path
        except OSError as error:
            raise BuildContextGenerationError("build_context_existing_output_invalid") from error
    try:
        output_root.mkdir(mode=0o700, parents=False, exist_ok=False)
    except OSError as error:
        raise BuildContextGenerationError("build_context_output_create_failed") from error
    context_root = output_root / "context"
    source_snapshot_root = output_root / ".source-snapshot"
    first_wheel_root = output_root / ".wheel-build-a"
    second_wheel_root = output_root / ".wheel-build-b"
    dependency_validation_root = output_root / ".project-dependency-validation"
    uv_temporary_root = output_root / ".uv-temporary"
    try:
        context_root.mkdir(mode=0o700)
        first_wheel_root.mkdir(mode=0o700)
        second_wheel_root.mkdir(mode=0o700)
        _export_revision_snapshot(source_root, source_revision, source_snapshot_root)
        context_digests: dict[str, str] = {}
        source_inventory = _tracked_source_inventory(
            source_root,
            snapshot_root=source_snapshot_root,
            source_revision=source_revision,
            include_patterns=locked.project.source_include_patterns,
            exact_paths=(),
        )
        dependency_inventory = [
            {
                "path": relative,
                "sha256": "sha256:" + _sha256(source_snapshot_root / relative),
            }
            for relative in locked.project.dependency_lock_paths
        ]
        context_paths = tuple(
            dict.fromkeys(
                (
                    locked.project.containerfile_path,
                    locked.parser.containerfile_path,
                    *_BUILD_SUPPORT_PATHS,
                )
            )
        )
        for relative in context_paths:
            context_digests[relative] = "sha256:" + _copy_stable_regular(
                source_snapshot_root / relative,
                context_root / relative,
                mode=0o444,
            )
        build_inputs = context_root / "build-inputs"
        build_inputs.mkdir(mode=0o700)
        context_digests.update(_runtime_tool_context_v1(component_oci_root, locked, build_inputs))
        context_digests.update(_system_package_context_v1(source_snapshot_root, system_package_root, build_inputs))
        uv_temporary_root.mkdir(mode=0o700)
        uv_temporaries = {
            name: uv_temporary_root / name
            for name in ("dependency-check", "export", "wheel-a", "wheel-b")
        }
        for temporary in uv_temporaries.values():
            temporary.mkdir(mode=0o700)
        locked_requirements = _export_locked_project_requirements_v1(
            source_snapshot_root,
            uv_binary=uv_binary,
            expected_uv_version=toolchain_identity.uv_version,
            temporary_root=uv_temporaries["export"],
        )
        requirements_path = context_root / _PROJECT_REQUIREMENTS_PATH
        requirements_digest = _write_new_bytes(requirements_path, locked_requirements)
        context_digests[_PROJECT_REQUIREMENTS_PATH] = requirements_digest
        tool_identity_path = context_root / _PROJECT_TOOL_IDENTITY_PATH
        tool_identity_digest = _write_new_json(tool_identity_path, toolchain_identity.as_record())
        context_digests[_PROJECT_TOOL_IDENTITY_PATH] = tool_identity_digest
        project_wheel_a = _build_project_wheel(
            source_snapshot_root,
            destination=first_wheel_root,
            uv_binary=uv_binary,
            expected_uv_version=toolchain_identity.uv_version,
            temporary_root=uv_temporaries["wheel-a"],
            source_date_epoch=source_date_epoch,
        )
        project_wheel_b = _build_project_wheel(
            source_snapshot_root,
            destination=second_wheel_root,
            uv_binary=uv_binary,
            expected_uv_version=toolchain_identity.uv_version,
            temporary_root=uv_temporaries["wheel-b"],
            source_date_epoch=source_date_epoch,
        )
        if (
            project_wheel_a.name != project_wheel_b.name
            or _sha256(project_wheel_a) != _sha256(project_wheel_b)
        ):
            raise BuildContextGenerationError("project_runtime_wheel_not_reproducible")
        runtime_wheel_root = build_inputs / "project-runtime-wheel"
        runtime_wheel_root.mkdir(parents=True, mode=0o700)
        runtime_wheel = runtime_wheel_root / project_wheel_a.name
        runtime_wheel_digest = _copy_stable_regular(project_wheel_a, runtime_wheel, mode=0o444)
        runtime_inventory = [{"filename": runtime_wheel.name, "sha256": runtime_wheel_digest}]
        context_digests[runtime_wheel.relative_to(context_root).as_posix()] = (
            "sha256:" + runtime_wheel_digest
        )
        runtime_inventory_path = build_inputs / "project-runtime-wheel-inventory.json"
        context_digests[runtime_inventory_path.relative_to(context_root).as_posix()] = _write_new_json(
            runtime_inventory_path,
            {"schema_version": 1, "wheel_count": 1, "wheels": runtime_inventory},
        )
        dependency_root = build_inputs / "project-dependency-wheelhouse"
        project_dependency_inventory, project_dependency_identities = _copy_locked_project_wheelhouse_v1(
            project_dependency_wheelhouse,
            dependency_root,
            lock_path=source_snapshot_root / "uv.lock",
            python_version=toolchain_identity.python_version,
        )
        _verify_project_dependency_closure_v1(
            uv_binary=uv_binary,
            expected_uv_version=toolchain_identity.uv_version,
            python_version=toolchain_identity.python_version,
            target_python_platform=toolchain_identity.target_python_platform,
            requirements_path=requirements_path,
            wheelhouse=dependency_root,
            validation_root=dependency_validation_root,
            temporary_root=uv_temporaries["dependency-check"],
            expected_identities=project_dependency_identities,
        )
        _remove_owned_output_root(dependency_validation_root)
        _remove_owned_output_root(uv_temporary_root)
        _record_wheel_context_digests_v1(
            context_root=context_root,
            wheel_root=dependency_root,
            inventory=project_dependency_inventory,
            context_digests=context_digests,
        )
        dependency_inventory_path = build_inputs / "project-dependency-wheel-inventory.json"
        context_digests[dependency_inventory_path.relative_to(context_root).as_posix()] = _write_new_json(
            dependency_inventory_path,
            {
                "schema_version": 1,
                "wheel_count": len(project_dependency_inventory),
                "wheels": project_dependency_inventory,
            },
        )
        docling_root = build_inputs / "docling-wheelhouse"
        docling_inventory = _copy_flat_wheelhouse(docling_wheelhouse, docling_root, locked=locked.parser.wheels)
        _require_locked_inventory(docling_inventory, locked.parser.wheels)
        _record_wheel_context_digests_v1(
            context_root=context_root,
            wheel_root=docling_root,
            inventory=docling_inventory,
            context_digests=context_digests,
        )
        docling_inventory_path = build_inputs / "docling-wheel-inventory.json"
        context_digests[docling_inventory_path.relative_to(context_root).as_posix()] = _write_new_json(
            docling_inventory_path,
            {
                "schema_version": 1,
                "wheel_count": len(docling_inventory),
                "wheels": docling_inventory,
            },
        )
        model_root = build_inputs / "docling-models"
        model_inventory = _copy_model_tree(docling_model_root, model_root)
        _require_locked_model_inventory(model_inventory, locked.parser.model_files)
        for row in model_inventory:
            relative_path = row["relative_path"]
            digest = row["sha256"]
            if not isinstance(relative_path, str) or not isinstance(digest, str):
                raise BuildContextGenerationError("docling_model_identity_mismatch")
            path = (model_root / PurePosixPath(relative_path)).relative_to(context_root).as_posix()
            context_digests[path] = "sha256:" + digest
        model_inventory_path = build_inputs / "docling-model-inventory.json"
        context_digests[model_inventory_path.relative_to(context_root).as_posix()] = _write_new_json(
            model_inventory_path,
            {
                "schema_version": 1,
                "file_count": len(model_inventory),
                "files": model_inventory,
            },
        )
        if "sha256:" + _sha256(uv_binary) != toolchain_identity.uv_binary_sha256:
            raise BuildContextGenerationError("uv_binary_changed_during_build")
        manifest = _build_manifest_v1(
            locked=locked,
            source_revision=source_revision,
            source_inventory=source_inventory,
            dependency_inventory=dependency_inventory,
            tool_identity_digest=tool_identity_digest,
            requirements_digest=requirements_digest,
            runtime_wheel_digest=runtime_wheel_digest,
            docling_inventory=docling_inventory,
            model_inventory=model_inventory,
            context_digests=context_digests,
        )
        _require_exact_context_file_set_v1(context_root, frozenset(context_digests))
        _freeze_context_tree(context_root)
        _write_new_json(output_root / "build-input-manifest.json", manifest)
        fsync_directory(output_root)
        return output_root / "build-input-manifest.json"
    except (BuildContextGenerationError, OSError, subprocess.SubprocessError, UnicodeError) as error:
        _remove_owned_output_root(output_root)
        if isinstance(error, BuildContextGenerationError):
            raise
        raise BuildContextGenerationError("build_context_generation_failed") from error
    finally:
        _remove_owned_output_root(source_snapshot_root)
        _remove_owned_output_root(dependency_validation_root)
        _remove_owned_output_root(uv_temporary_root)
        shutil.rmtree(first_wheel_root, ignore_errors=True)
        shutil.rmtree(second_wheel_root, ignore_errors=True)


def _build_manifest_v1(
    *,
    locked: ImportWorkerImageBuildInputsV1,
    source_revision: str,
    source_inventory: list[dict[str, str]],
    dependency_inventory: list[dict[str, str]],
    tool_identity_digest: str,
    requirements_digest: str,
    runtime_wheel_digest: str,
    docling_inventory: list[dict[str, str]],
    model_inventory: list[dict[str, object]],
    context_digests: Mapping[str, str],
) -> dict[str, object]:
    """生成与复用共用同一个 manifest 投影，输入和实际文件摘要均由调用方核对。"""

    manifest_body = {
        "schema_version": 1,
        "candidate_lock_digest": locked.candidate_lock_digest,
        "version_manifest_digest": locked.version_manifest_digest,
        "source_commit": source_revision,
        "source_inventory_digest": canonical_json_digest({"files": source_inventory}),
        "dependency_lock_digest": canonical_json_digest({"files": dependency_inventory}),
        "project_build_tool_identity_digest": tool_identity_digest,
        "project_locked_requirements_sha256": requirements_digest,
        "project_runtime_wheel_sha256": "sha256:" + runtime_wheel_digest,
        "docling_wheel_inventory_digest": canonical_json_digest({"wheels": docling_inventory}),
        "docling_model_inventory_digest": canonical_json_digest({"files": model_inventory}),
        "context_file_inventory": [
            {"path": relative, "sha256": context_digests[relative]}
            for relative in sorted(context_digests, key=lambda value: value.encode("utf-8"))
        ],
    }
    return {**manifest_body, "record_digest": canonical_json_digest(manifest_body)}


def _system_package_context_v1(source_root: Path, input_root: Path, destination: Path | None) -> dict[str, str]:
    """让已锁 Debian 原件进入完整构建身份；复核已有上下文时保持只读。"""
    try:
        files = system_package_context(
            source_root, input_root, None if destination is None else destination / "system-packages", profile="debian",
        )
    except (OSError, ValueError, AssetPreparationError) as error:
        raise BuildContextGenerationError("system_package_inputs_invalid") from error
    return {"build-inputs/system-packages/" + path: digest for path, digest in files.items()}


def _runtime_tool_context_v1(
    component_oci_root: Path, locked: ImportWorkerImageBuildInputsV1, destination: Path | None,
) -> dict[str, str]:
    """运行工具进入既有完整 context 身份；复用时只核对资产，不复制或执行。"""

    try:
        files = read_runtime_tool_files_v1(component_oci_root, locked.project.runtime_tools)
    except (RuntimeToolsInputError, ValueError) as error:
        raise BuildContextGenerationError(str(error)) from error
    result = {}
    for relative, raw in files.items():
        digest = "sha256:" + hashlib.sha256(raw).hexdigest()
        if destination is not None:
            path = destination / "project-runtime-tools" / relative
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if _write_new_bytes(path, raw) != digest:
                raise BuildContextGenerationError("project_runtime_tool_digest_mismatch")
        result[f"build-inputs/project-runtime-tools/{relative}"] = digest
    return result


def verify_build_context_v1(
    *,
    source_root: Path,
    output_root: Path,
    locked: ImportWorkerImageBuildInputsV1,
    source_revision: str,
    toolchain_identity: ProjectToolchainIdentityV1,
    project_dependency_wheelhouse: Path,
    docling_wheelhouse: Path,
    docling_model_root: Path,
    component_oci_root: Path,
    system_package_root: Path,
) -> Path:
    """只读回核现有 context 与完整输入；差异需新输出，失败不触碰已有产物。

    相同提交与工具二进制绑定既有 requirements 和项目 wheel；当前外部资产与全部
    context 文件仍逐次计算摘要。这里复用构建产物，不代表测试或镜像验收已通过。

    参数:
        source_root（Path）表示当前完整源码检出。
        output_root（Path）表示 generate_build_context_v1 的输出根，包含 context 和 manifest。
        locked（ImportWorkerImageBuildInputsV1）表示由原候选与版本清单共同绑定的输入声明。
        source_revision（str）表示当前干净 Git 提交的完整身份。
        toolchain_identity（ProjectToolchainIdentityV1）表示同一提交版本及已独立核验的原 uv 字节身份。
        project_dependency_wheelhouse（Path）表示实际项目依赖原件目录。
        docling_wheelhouse（Path）表示实际解析依赖原件目录。
        docling_model_root（Path）表示实际已锁模型文件树。
        component_oci_root（Path）表示包含固定运行工具的原组件 OCI 根。
        system_package_root（Path）表示同一 Debian 原锁对应的完整系统包原件。
    返回:
        Path: 当次完整回核通过的原 manifest 路径，未创建或修改文件。
    """

    _require_input_directory_v1(output_root)
    if {path.name for path in output_root.iterdir()} != {"context", "build-input-manifest.json"}:
        raise BuildContextGenerationError("build_context_existing_output_invalid")
    manifest_path = output_root / "build-input-manifest.json"
    raw = _read_small_regular_v1(manifest_path, maximum_bytes=1_048_576)
    try:
        manifest = json.loads(raw)
    except ValueError as error:
        raise BuildContextGenerationError("build_context_manifest_invalid") from error
    if not isinstance(manifest, dict) or raw != canonical_json_bytes(manifest):
        raise BuildContextGenerationError("build_context_manifest_invalid")
    body = {key: value for key, value in manifest.items() if key != "record_digest"}
    if manifest.get("record_digest") != canonical_json_digest(body):
        raise BuildContextGenerationError("build_context_manifest_digest_mismatch")
    tool_digest = canonical_json_digest(toolchain_identity.as_record())
    for field, expected in (
        ("source_commit", source_revision),
        ("candidate_lock_digest", locked.candidate_lock_digest),
        ("version_manifest_digest", locked.version_manifest_digest),
        ("project_build_tool_identity_digest", tool_digest),
    ):
        if manifest.get(field) != expected:
            raise BuildContextGenerationError(f"build_context_{field}_changed_requires_new_output")
    rows = manifest.get("context_file_inventory")
    if not isinstance(rows, list) or not rows:
        raise BuildContextGenerationError("build_context_manifest_inventory_invalid")
    declared: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"path", "sha256"}:
            raise BuildContextGenerationError("build_context_manifest_inventory_invalid")
        relative, digest = row["path"], row["sha256"]
        if (
            not is_canonical_deployment_repository_path(relative)
            or relative in declared
            or not isinstance(digest, str)
            or re.fullmatch(r"sha256:[0-9a-f]{64}", digest) is None
        ):
            raise BuildContextGenerationError("build_context_manifest_inventory_invalid")
        declared[relative] = digest
    context_root = output_root / "context"
    _require_exact_context_file_set_v1(context_root, frozenset(declared))
    context_identities: dict[Path, tuple[int, int, int, int, int, int, int]] = {}
    for relative, digest in declared.items():
        path = context_root / relative
        before = stable_file_identity(os.lstat(path))
        if "sha256:" + _sha256(path) != digest:
            raise BuildContextGenerationError(f"build_context_file_digest_mismatch:{relative}")
        if stable_file_identity(os.lstat(path)) != before:
            raise BuildContextGenerationError("build_input_changed_during_read")
        context_identities[path] = before
    snapshots = _export_revision_snapshot(source_root, source_revision, None)
    source_inventory = _tracked_source_inventory(
        source_root,
        snapshot_root=source_root,
        source_revision=source_revision,
        include_patterns=locked.project.source_include_patterns,
        exact_paths=(),
        snapshot_digests=snapshots,
    )
    dependency_inventory = [
        {"path": relative, "sha256": snapshots[relative]}
        for relative in locked.project.dependency_lock_paths
    ]
    context_digests = {
        relative: snapshots[relative]
        for relative in (
            locked.project.containerfile_path, locked.parser.containerfile_path, *_BUILD_SUPPORT_PATHS,
        )
    }
    context_digests.update(_runtime_tool_context_v1(component_oci_root, locked, None))
    context_digests.update(_system_package_context_v1(source_root, system_package_root, None))
    requirements = _read_small_regular_v1(context_root / _PROJECT_REQUIREMENTS_PATH, maximum_bytes=4_194_304)
    _require_hashed_requirements_v1(requirements)
    requirements_digest = "sha256:" + hashlib.sha256(requirements).hexdigest()
    context_digests[_PROJECT_REQUIREMENTS_PATH] = requirements_digest
    context_digests[_PROJECT_TOOL_IDENTITY_PATH] = tool_digest
    runtime_prefix = "build-inputs/project-runtime-wheel/"
    runtime_rows = [
        {"filename": path.removeprefix(runtime_prefix), "sha256": digest.removeprefix("sha256:")}
        for path, digest in declared.items() if path.startswith(runtime_prefix)
    ]
    if (
        len(runtime_rows) != 1
        or "/" in runtime_rows[0]["filename"]
        or not runtime_rows[0]["filename"].endswith(".whl")
    ):
        raise BuildContextGenerationError("project_runtime_wheel_invalid")
    lock_payload = _revision_bytes(source_root, source_revision, "uv.lock")
    dependency_rows, _ = _copy_locked_project_wheelhouse_v1(
        project_dependency_wheelhouse,
        None,
        lock_path=source_root / "uv.lock",
        python_version=toolchain_identity.python_version,
        lock_payload=lock_payload,
    )
    docling_rows = _copy_flat_wheelhouse(docling_wheelhouse, None, locked=locked.parser.wheels)
    _require_locked_inventory(docling_rows, locked.parser.wheels)
    model_rows = _copy_model_tree(docling_model_root, None)
    _require_locked_model_inventory(model_rows, locked.parser.model_files)
    for directory, inventory_name, inventory in (
        ("project-runtime-wheel", "project-runtime-wheel-inventory.json", runtime_rows),
        ("project-dependency-wheelhouse", "project-dependency-wheel-inventory.json", dependency_rows),
        ("docling-wheelhouse", "docling-wheel-inventory.json", docling_rows),
    ):
        _record_wheel_context_digests_v1(
            context_root=context_root,
            wheel_root=context_root / "build-inputs" / directory,
            inventory=inventory,
            context_digests=context_digests,
        )
        context_digests[f"build-inputs/{inventory_name}"] = canonical_json_digest(
            {"schema_version": 1, "wheel_count": len(inventory), "wheels": inventory},
        )
    for model in model_rows:
        context_digests[f"build-inputs/docling-models/{model['relative_path']}"] = f"sha256:{model['sha256']}"
    context_digests["build-inputs/docling-model-inventory.json"] = canonical_json_digest(
        {"schema_version": 1, "file_count": len(model_rows), "files": model_rows},
    )
    if declared != context_digests:
        raise BuildContextGenerationError("build_context_inputs_changed_requires_new_output")
    expected_manifest = _build_manifest_v1(
        locked=locked,
        source_revision=source_revision,
        source_inventory=source_inventory,
        dependency_inventory=dependency_inventory,
        tool_identity_digest=tool_digest,
        requirements_digest=requirements_digest,
        runtime_wheel_digest=runtime_rows[0]["sha256"],
        docling_inventory=docling_rows,
        model_inventory=model_rows,
        context_digests=context_digests,
    )
    if raw != canonical_json_bytes(expected_manifest):
        raise BuildContextGenerationError("build_context_manifest_inputs_mismatch")
    _require_exact_context_file_set_v1(context_root, frozenset(declared))
    if any(stable_file_identity(os.lstat(path)) != before for path, before in context_identities.items()):
        raise BuildContextGenerationError("build_input_changed_during_read")
    if raw != _read_small_regular_v1(manifest_path, maximum_bytes=1_048_576):
        raise BuildContextGenerationError("build_context_manifest_changed_during_read")
    return manifest_path


def _archive(root: Path, revision: str | None = None) -> SourceArchive:
    """按已校验的清单读取无 Git 源码包，禁止混入另一提交。"""

    try:
        identity = verify_source_archive(root)
    except (OSError, ValueError) as error:
        raise BuildContextGenerationError("source_revision_not_clean") from error
    if revision is not None and revision != identity.commit:
        raise BuildContextGenerationError("source_revision_not_clean")
    return identity


def _revision_bytes(root: Path, revision: str, name: str) -> bytes:
    """从选定提交或源包读取清单绑定的单个构建输入。"""

    if not is_source_archive(root):
        return _run_bytes(_git_command_v1(_GitOperationV1.SHOW, f"{revision}:{name}"), cwd=root)
    identity = _archive(root, revision)
    payload = (root / name).read_bytes()
    if hashlib.sha256(payload).hexdigest() != dict(identity.files).get(name):
        raise BuildContextGenerationError("source_revision_not_clean")
    return payload


def require_clean_revision_v1(source_root: Path) -> tuple[str, int]:
    """返回无工作树差异的 HEAD 与提交时间；索引隐藏位不豁免内容核验。

    参数:
        source_root（Path）表示需要只读核验的完整 Git 检出。
    返回:
        tuple[str, int]: 当前干净提交及其真实提交时间。
    """

    if is_source_archive(source_root):
        archive = _archive(source_root)
        epoch = int(datetime.fromisoformat(archive.commit_time).timestamp())
        if epoch <= 0:
            raise BuildContextGenerationError("source_revision_not_clean")
        return archive.commit, epoch
    commit = _run_text(_git_command_v1(_GitOperationV1.SHOW, "-s", "--format=%H %ct", "HEAD", "--"), cwd=source_root)
    head, _, timestamp = commit.strip().partition(" ")
    dirty = _run_text(
        _git_command_v1(_GitOperationV1.STATUS, "--porcelain=v1", "--untracked-files=all"),
        cwd=source_root,
    )
    if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head) is None or not timestamp.isdecimal() or dirty:
        raise BuildContextGenerationError("source_revision_not_clean")
    epoch = int(timestamp)
    if not 0 < epoch <= (1 << 63) - 1:
        raise BuildContextGenerationError("source_revision_not_clean")
    if not git_hidden_entries_match_commit(
        source_root.absolute(), head,
        read_git=lambda arguments: _run_text(
            _git_command_v1(_GitOperationV1(arguments[0]), *arguments[1:]), cwd=source_root,
        ),
    ):
        raise BuildContextGenerationError("source_revision_not_clean")
    return head, epoch


def read_project_toolchain_identity_v1(
    *,
    source_root: Path,
    source_revision: str,
    uv_binary_sha256: str,
    base_image_reference: str,
) -> ProjectToolchainIdentityV1:
    """从 exact revision 的发布真源取版本与 ABI，绑定调用方独立核验的 uv 原字节摘要；不执行工具。

    参数:
        source_root（Path）表示完整 Git 源码根。
        source_revision（str）表示已核验的当前提交。
        uv_binary_sha256（str）表示实际二进制或已锁原归档成员的完整 SHA-256。
        base_image_reference（str）表示原候选登记的 Python 基础镜像版本引用。
    返回:
        ProjectToolchainIdentityV1: 原版本、用途 ABI 与实际 uv 字节的共同身份。
    """

    raw = _revision_bytes(source_root, source_revision, "release/current.json")
    try:
        identity = parse_release_identity_payload(Path("release/current.json"), raw)
    except (TypeError, ValueError) as error:
        raise BuildContextGenerationError("release_toolchain_identity_invalid") from error
    python_version = identity.toolchain_versions.python
    uv_version = identity.toolchain_versions.uv
    if (
        not isinstance(python_version, str)
        or _VERSION.fullmatch(python_version) is None
        or not isinstance(uv_version, str)
        or _VERSION.fullmatch(uv_version) is None
        or base_image_reference != f"python:{python_version}-slim-bookworm"
    ):
        raise BuildContextGenerationError("release_toolchain_identity_invalid")
    if re.fullmatch(r"sha256:[0-9a-f]{64}", uv_binary_sha256) is None:
        raise BuildContextGenerationError("uv_binary_digest_invalid")
    try:
        catalog = tomllib.loads(
            _revision_bytes(source_root, source_revision, "scripts/assets/catalog.toml").decode("utf-8")
        )
        target_python_platform = python_target_platform(catalog, "knowledge-base/import-build", "linux/amd64")
    except (AssetPreparationError, UnicodeError, tomllib.TOMLDecodeError) as error:
        raise BuildContextGenerationError("release_toolchain_identity_invalid") from error
    return ProjectToolchainIdentityV1(
        python_version=python_version,
        target_python_platform=target_python_platform,
        uv_version=uv_version,
        uv_binary_sha256=uv_binary_sha256,
    )


def _tracked_source_inventory(
    source_root: Path,
    *,
    snapshot_root: Path,
    source_revision: str,
    include_patterns: tuple[str, ...],
    exact_paths: tuple[str, ...],
    snapshot_digests: Mapping[str, str] | None = None,
) -> list[dict[str, str]]:
    """按锁定模式投影提交文件；复用时可消费同一提交 archive 的摘要而无需落盘快照。"""

    if is_source_archive(source_root):
        raw = _archive(source_root, source_revision).names().encode("utf-8")
    else:
        raw = _run_bytes(
            _git_command_v1(_GitOperationV1.LS_TREE, "-r", "-z", "--name-only", source_revision),
            cwd=source_root,
        )
    names = raw.split(b"\0")
    inventory: list[dict[str, str]] = []
    for encoded in names:
        if not encoded:
            continue
        try:
            relative = encoded.decode("utf-8", "strict")
        except UnicodeError as error:
            raise BuildContextGenerationError("source_inventory_path_invalid") from error
        if not is_canonical_deployment_repository_path(relative):
            raise BuildContextGenerationError("source_inventory_path_invalid")
        if relative in exact_paths or any(fnmatch.fnmatchcase(relative, pattern) for pattern in include_patterns):
            digest = (
                "sha256:" + _sha256(snapshot_root / PurePosixPath(relative))
                if snapshot_digests is None
                else snapshot_digests[relative]
            )
            inventory.append({"path": relative, "sha256": digest})
    if not inventory or [row["path"] for row in inventory] != sorted(row["path"] for row in inventory):
        raise BuildContextGenerationError("source_inventory_invalid")
    return inventory


def _export_revision_snapshot(
    source_root: Path,
    source_revision: str,
    destination: Path | None,
) -> dict[str, str]:
    """流式读取提交；destination 为空时只返回文件摘要，否则导出冻结快照并返回空映射。"""

    if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", source_revision) is None:
        raise BuildContextGenerationError("source_revision_unavailable")
    if destination is not None:
        destination.mkdir(mode=0o700)
    if is_source_archive(source_root):
        identity = _archive(source_root, source_revision)
        if destination is None:
            return {name: "sha256:" + digest for name, digest in identity.files}
        for name, expected in identity.files:
            if not is_canonical_deployment_repository_path(name):
                raise BuildContextGenerationError("source_snapshot_member_invalid")
            if _copy_stable_regular(source_root / name, destination / name, mode=0o444) != expected:
                raise BuildContextGenerationError("source_revision_not_clean")
        if _archive(source_root, source_revision) != identity:
            raise BuildContextGenerationError("source_revision_not_clean")
        _freeze_context_tree(destination)
        return {}
    digests: dict[str, str] = {}
    process: subprocess.Popen[bytes] | None = None
    try:
        command = _git_command_v1(_GitOperationV1.ARCHIVE, "--format=tar", source_revision)
        process = subprocess.Popen(
            command.argv,
            cwd=source_root,
            env=git_source_environment(source_root, os.environ),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        if process.stdout is None:
            raise BuildContextGenerationError("source_revision_unavailable")
        seen: set[str] = set()
        with process.stdout, tarfile.open(fileobj=process.stdout, mode="r|") as archive:
            for member in archive:
                relative = member.name.rstrip("/")
                if not is_canonical_deployment_repository_path(relative) or relative in seen:
                    raise BuildContextGenerationError("source_snapshot_member_invalid")
                seen.add(relative)
                target = None if destination is None else destination / PurePosixPath(relative)
                if member.isdir():
                    if target is not None:
                        target.mkdir(parents=True, exist_ok=True, mode=0o700)
                    continue
                if not member.isfile() or member.size < 0:
                    raise BuildContextGenerationError("source_snapshot_member_invalid")
                if target is not None:
                    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                source = archive.extractfile(member)
                if source is None:
                    raise BuildContextGenerationError("source_snapshot_member_invalid")
                descriptor = -1 if target is None else os.open(
                    target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW | _CLOEXEC | _BINARY, 0o600,
                )
                try:
                    digest = hashlib.sha256() if destination is None else None
                    remaining = member.size
                    while remaining:
                        chunk = source.read(min(1_048_576, remaining))
                        if not chunk:
                            raise BuildContextGenerationError("source_snapshot_short_read")
                        if digest is not None:
                            digest.update(chunk)
                        if descriptor >= 0:
                            _write_all(descriptor, chunk)
                        remaining -= len(chunk)
                    if source.read(1):
                        raise BuildContextGenerationError("source_snapshot_member_invalid")
                    if digest is not None:
                        digests[relative] = "sha256:" + digest.hexdigest()
                    if descriptor >= 0:
                        os.fsync(descriptor)
                finally:
                    if descriptor >= 0:
                        os.close(descriptor)
                    source.close()
        if process.wait() != 0:
            raise BuildContextGenerationError("source_revision_unavailable")
        if destination is not None:
            _freeze_context_tree(destination)
        return digests
    except (OSError, subprocess.SubprocessError, tarfile.TarError) as error:
        raise BuildContextGenerationError("source_revision_unavailable") from error
    finally:
        if process is not None and process.poll() is None:
            process.kill()
            process.wait()


def _build_project_wheel(
    source_root: Path,
    *,
    destination: Path,
    uv_binary: Path,
    expected_uv_version: str,
    temporary_root: Path,
    source_date_epoch: int,
) -> Path:
    _require_uv_version_v1(uv_binary, expected_version=expected_uv_version)
    environment = {
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "SOURCE_DATE_EPOCH": str(source_date_epoch),
        "TZ": "UTC",
        "UV_OFFLINE": "1",
        "UV_PYTHON_DOWNLOADS": "never",
    }
    command = _uv_command_v1(
        uv_binary,
        _UvOperationV1.BUILD,
            "--wheel",
            "--offline",
            "--no-cache",
            "--no-python-downloads",
            "--no-build-logs",
            "--no-create-gitignore",
            "--no-config",
            "--out-dir",
            os.fspath(destination),
            os.fspath(source_root),
    )
    subprocess.run(
        command.argv,
        check=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env={**environment, **_uv_environment_v1(temporary_root)},
    )
    wheels = tuple(destination.iterdir())
    if len(wheels) != 1 or not wheels[0].name.endswith(".whl"):
        raise BuildContextGenerationError("project_runtime_wheel_invalid")
    _require_stable_regular(wheels[0])
    return wheels[0]


def _export_locked_project_requirements_v1(
    source_root: Path,
    *,
    uv_binary: Path,
    expected_uv_version: str,
    temporary_root: Path,
    include_development: bool = False,
) -> bytes:
    """用锁定 uv 导出带哈希依赖；默认仅项目运行 extras，显式请求时同时包含开发组。"""

    _require_uv_version_v1(uv_binary, expected_version=expected_uv_version)
    arguments: list[str] = [
        "--project",
        ".",
        "--locked",
        "--no-sources",
        "--no-config",
        "--dev" if include_development else "--no-dev",
        "--no-emit-project",
    ]
    try:
        extras, _ = python_dependency_selection(source_root, "knowledge-base/import-build")
    except AssetPreparationError as error:
        raise BuildContextGenerationError("project_dependency_selection_invalid") from error
    for extra in extras:
        arguments.extend(("--extra", extra))
    arguments.extend(
        (
            "--format",
            "requirements.txt",
            "--no-header",
            "--no-annotate",
            "--offline",
            "--no-cache",
            "--no-progress",
            "--color",
            "never",
        )
    )
    command = _uv_command_v1(uv_binary, _UvOperationV1.EXPORT, *arguments)
    try:
        result = subprocess.run(
            command.argv,
            cwd=source_root,
            check=True,
            timeout=30,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=_uv_environment_v1(temporary_root),
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise BuildContextGenerationError("project_dependency_lock_mismatch") from error
    _require_hashed_requirements_v1(result.stdout)
    return result.stdout


def _copy_locked_project_wheelhouse_v1(
    source: Path,
    destination: Path | None,
    *,
    lock_path: Path,
    python_version: str,
    lock_payload: bytes | None = None,
) -> tuple[list[dict[str, str]], frozenset[tuple[str, str]]]:
    """核对锁定 wheel 与发行包闭集；destination 为空时只读，lock_payload 可绑定已选提交字节。"""

    _require_input_directory_v1(source)
    locked_wheels = _load_locked_wheels_v1(lock_path, python_version=python_version, payload=lock_payload)
    entries = tuple(sorted(source.iterdir(), key=lambda path: path.name.encode("utf-8")))
    if not entries:
        raise BuildContextGenerationError("wheelhouse_empty")
    selected: list[tuple[Path, _LockedWheelIdentityV1]] = []
    identities: set[tuple[str, str]] = set()
    for path in entries:
        if not path.name.endswith(".whl") or not is_canonical_deployment_repository_path(path.name):
            raise BuildContextGenerationError("wheelhouse_member_invalid")
        locked = locked_wheels.get(path.name)
        if locked is None:
            raise BuildContextGenerationError("project_dependency_not_locked")
        identity = (locked.package_name, locked.package_version)
        if identity in identities:
            raise BuildContextGenerationError("project_dependency_distribution_duplicate")
        identities.add(identity)
        selected.append((path, locked))
    if destination is not None:
        destination.mkdir(parents=True, mode=0o700)
    inventory: list[dict[str, str]] = []
    for path, locked in selected:
        digest = _sha256(path) if destination is None else _copy_stable_regular(
            path, destination / path.name, mode=0o444,
        )
        if not hmac.compare_digest(digest, locked.digest):
            raise BuildContextGenerationError("project_dependency_digest_mismatch")
        inventory.append({"filename": path.name, "sha256": digest})
    return inventory, frozenset(identities)


def _verify_project_dependency_closure_v1(
    *,
    uv_binary: Path,
    expected_uv_version: str,
    python_version: str,
    target_python_platform: str,
    requirements_path: Path,
    wheelhouse: Path,
    validation_root: Path,
    temporary_root: Path,
    expected_identities: frozenset[tuple[str, str]],
) -> None:
    """让 uv 针对最终 Debian amd64 目标安装一次，证明 wheelhouse 无缺件也无额外包。"""

    _require_uv_version_v1(uv_binary, expected_version=expected_uv_version)
    validation_root.mkdir(mode=0o700, parents=False, exist_ok=False)
    try:
        command = _uv_command_v1(
            uv_binary,
            _UvOperationV1.PIP_INSTALL,
                "--target",
                os.fspath(validation_root),
                "--offline",
                "--no-cache",
                "--no-index",
                "--find-links",
                os.fspath(wheelhouse),
                "--require-hashes",
                "--only-binary",
                ":all:",
                "--python-version",
                python_version,
                "--python-platform",
                target_python_platform,
                "--no-python-downloads",
                "--no-progress",
                "--color",
                "never",
                "--no-config",
                "-r",
                os.fspath(requirements_path),
        )
        subprocess.run(
            command.argv,
            check=True,
            timeout=120,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=_uv_environment_v1(temporary_root),
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise BuildContextGenerationError("project_dependency_lock_mismatch") from error
    if _installed_distribution_identities_v1(validation_root) != expected_identities:
        raise BuildContextGenerationError("project_dependency_closure_mismatch")


def _load_locked_wheels_v1(
    lock_path: Path,
    *,
    python_version: str,
    payload: bytes | None = None,
) -> dict[str, _LockedWheelIdentityV1]:
    """解释锁定 wheel URL/摘要；payload 可复用调用方的稳定字节，不另行求解 marker 或平台。"""

    raw = _read_small_regular_v1(lock_path, maximum_bytes=16 * 1024 * 1024) if payload is None else payload
    try:
        document = tomllib.loads(raw.decode("utf-8", "strict"))
    except (UnicodeError, tomllib.TOMLDecodeError) as error:
        raise BuildContextGenerationError("project_dependency_lock_invalid") from error
    packages = document.get("package")
    if document.get("requires-python") != f"=={python_version}" or not isinstance(packages, list):
        raise BuildContextGenerationError("project_dependency_lock_invalid")
    result: dict[str, _LockedWheelIdentityV1] = {}
    for package in packages:
        if not isinstance(package, dict):
            raise BuildContextGenerationError("project_dependency_lock_invalid")
        name = package.get("name")
        version = package.get("version")
        wheels = package.get("wheels", [])
        if not isinstance(name, str) or not name or not isinstance(version, str) or not version:
            raise BuildContextGenerationError("project_dependency_lock_invalid")
        if not isinstance(wheels, list):
            raise BuildContextGenerationError("project_dependency_lock_invalid")
        canonical_name = _canonical_distribution_name_v1(name)
        for wheel in wheels:
            if not isinstance(wheel, dict):
                raise BuildContextGenerationError("project_dependency_lock_invalid")
            url = wheel.get("url")
            raw_digest = wheel.get("hash")
            if not isinstance(url, str) or not isinstance(raw_digest, str):
                raise BuildContextGenerationError("project_dependency_lock_invalid")
            parsed = parse_https_source(url)
            if parsed is None or parsed.query or parsed.fragment:
                raise BuildContextGenerationError("project_dependency_lock_invalid")
            filename = unquote(PurePosixPath(parsed.path).name)
            if (
                not is_canonical_deployment_repository_path(filename)
                or not filename.endswith(".whl")
                or not raw_digest.startswith("sha256:")
                or _DIGEST.fullmatch(raw_digest.removeprefix("sha256:")) is None
                or filename in result
            ):
                raise BuildContextGenerationError("project_dependency_lock_invalid")
            result[filename] = _LockedWheelIdentityV1(
                digest=raw_digest.removeprefix("sha256:"),
                package_name=canonical_name,
                package_version=version,
            )
    if not result:
        raise BuildContextGenerationError("project_dependency_lock_invalid")
    return result


def _installed_distribution_identities_v1(root: Path) -> frozenset[tuple[str, str]]:
    """从 uv 私有 target 的 dist-info 元数据回读实际目标闭集。"""

    identities: set[tuple[str, str]] = set()
    metadata_paths = tuple(sorted(root.glob("*.dist-info/METADATA"), key=lambda path: path.as_posix()))
    if not metadata_paths:
        raise BuildContextGenerationError("project_dependency_closure_mismatch")
    for path in metadata_paths:
        raw = _read_small_regular_v1(path, maximum_bytes=1_048_576)
        name_matches = re.findall(rb"(?m)^Name: ([^\r\n]+)$", raw)
        version_matches = re.findall(rb"(?m)^Version: ([^\r\n]+)$", raw)
        if len(name_matches) != 1 or len(version_matches) != 1:
            raise BuildContextGenerationError("project_dependency_closure_mismatch")
        try:
            name = _canonical_distribution_name_v1(name_matches[0].decode("ascii", "strict"))
            version = version_matches[0].decode("ascii", "strict")
        except UnicodeError as error:
            raise BuildContextGenerationError("project_dependency_closure_mismatch") from error
        identity = (name, version)
        if identity in identities:
            raise BuildContextGenerationError("project_dependency_closure_mismatch")
        identities.add(identity)
    return frozenset(identities)


def _require_hashed_requirements_v1(raw: bytes) -> None:
    """拒绝 URL/path/VCS 与无哈希导出，只接受 uv 的规范锁定 requirements。"""

    if not raw or len(raw) > 4 * 1024 * 1024 or not raw.endswith(b"\n") or b"\r" in raw or b"\0" in raw:
        raise BuildContextGenerationError("project_locked_requirements_invalid")
    try:
        text = raw.decode("ascii", "strict")
    except UnicodeError as error:
        raise BuildContextGenerationError("project_locked_requirements_invalid") from error
    requirement_count = 0
    hash_count = 0
    for line in text.splitlines():
        if line.startswith("    --hash=sha256:"):
            digest = line.removeprefix("    --hash=sha256:").removesuffix(" \\")
            if _DIGEST.fullmatch(digest) is None:
                raise BuildContextGenerationError("project_locked_requirements_invalid")
            hash_count += 1
            continue
        if line.startswith((" ", "-")) or "==" not in line or not line.endswith(" \\"):
            raise BuildContextGenerationError("project_locked_requirements_invalid")
        expression = line[:-2]
        if any(token in expression for token in (" @ ", "://", "../", "\\")):
            raise BuildContextGenerationError("project_locked_requirements_invalid")
        requirement_count += 1
    if requirement_count == 0 or hash_count < requirement_count:
        raise BuildContextGenerationError("project_locked_requirements_invalid")


def _require_uv_version_v1(uv_binary: Path, *, expected_version: str) -> None:
    value = os.lstat(uv_binary)
    if (
        not stat.S_ISREG(value.st_mode)
        or value.st_nlink != 1
        or value.st_mode & 0o022
        or not value.st_mode & 0o111
    ):
        raise BuildContextGenerationError("uv_binary_identity_invalid")
    try:
        command = _uv_command_v1(uv_binary, _UvOperationV1.VERSION)
        result = subprocess.run(
            command.argv,
            check=True,
            timeout=10,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            env=_uv_environment_v1(None),
        )
        raw = result.stdout
        if b"\r" in raw or b"\0" in raw or raw.count(b"\n") > 1 or (b"\n" in raw and not raw.endswith(b"\n")):
            raise BuildContextGenerationError("uv_binary_identity_invalid")
        output = raw.removesuffix(b"\n").decode("ascii", "strict")
    except (OSError, subprocess.SubprocessError, UnicodeError) as error:
        raise BuildContextGenerationError("uv_binary_identity_invalid") from error
    matched = _UV_VERSION_OUTPUT.fullmatch(output)
    if result.stderr or matched is None or matched.group("version") != expected_version:
        raise BuildContextGenerationError("uv_version_mismatch")


def _uv_environment_v1(temporary_root: Path | None) -> dict[str, str]:
    environment = {
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "TZ": "UTC",
        "UV_OFFLINE": "1",
        "UV_NO_CONFIG": "1",
        "UV_PYTHON": os.path.abspath(sys.executable),
        "UV_PYTHON_DOWNLOADS": "never",
    }
    if temporary_root is not None:
        temporary = os.fspath(temporary_root)
        environment.update(
            {
                "TEMP": temporary,
                "TMP": temporary,
                "TMPDIR": temporary,
                "UV_CACHE_DIR": os.fspath(temporary_root / "cache"),
            }
        )
    for name in ("SYSTEMROOT", "WINDIR"):
        value = os.environ.get(name)
        if value:
            environment[name] = value
    return environment


def _read_small_regular_v1(path: Path, *, maximum_bytes: int) -> bytes:
    """在同一普通文件 FD 上有界读取小型锁和清单，并回核路径绑定。"""

    descriptor = os.open(path, os.O_RDONLY | _NOFOLLOW | _CLOEXEC | _BINARY)
    try:
        before = _require_open_regular_identity(descriptor, path)
        if not 0 < before.st_size <= maximum_bytes:
            raise BuildContextGenerationError("project_dependency_lock_invalid")
        chunks: list[bytes] = []
        offset = 0
        while offset < before.st_size:
            chunk = _pread(descriptor, min(1_048_576, before.st_size - offset), offset)
            if not chunk:
                raise BuildContextGenerationError("build_input_short_read")
            chunks.append(chunk)
            offset += len(chunk)
        if _pread(descriptor, 1, offset):
            raise BuildContextGenerationError("build_input_changed_during_read")
        _require_unchanged_open_regular(descriptor, path, before)
        return b"".join(chunks)
    finally:
        os.close(descriptor)


def _canonical_distribution_name_v1(value: str) -> str:
    result = re.sub(r"[-_.]+", "-", value).lower()
    if re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", result) is None:
        raise BuildContextGenerationError("project_dependency_lock_invalid")
    return result


def _copy_flat_wheelhouse(
    source: Path,
    destination: Path | None,
    *,
    locked: tuple[LockedFileV1, ...],
) -> list[dict[str, str]]:
    """按已核 Docling 清单读取源池，历史 wheel 不参与构建或复用核验。

    参数:
        source（Path）表示允许保留历史 wheel 的离线源池。
        destination（Path | None）表示新 context 的闭集目录；为空时只读核验相同来源。
        locked（tuple[LockedFileV1, ...]）表示真源读者已核定顺序、唯一文件名和摘要的当前清单。

    返回:
        list[dict[str, str]]: 与锁定顺序一致且经过稳定 FD 核验的文件名、摘要清单。
    """

    _require_input_directory_v1(source)
    if not locked:
        raise BuildContextGenerationError("wheelhouse_empty")
    if destination is not None:
        destination.mkdir(parents=True, mode=0o700)
    inventory: list[dict[str, str]] = []
    for item in locked:
        name = item.relative_path
        if "/" in name or not name.endswith(".whl") or not is_canonical_deployment_repository_path(name):
            raise BuildContextGenerationError("wheelhouse_member_invalid")
        path = source / name
        try:
            _require_stable_regular(path)
        except FileNotFoundError as error:
            raise BuildContextGenerationError("wheelhouse_required_wheel_missing") from error
        digest = _sha256(path) if destination is None else _copy_stable_regular(
            path, destination / name, mode=0o444,
        )
        if not hmac.compare_digest(digest, item.sha256.removeprefix("sha256:")):
            raise BuildContextGenerationError("wheelhouse_identity_mismatch")
        inventory.append({"filename": name, "sha256": digest})
    return inventory


def _copy_model_tree(source: Path, destination: Path | None) -> list[dict[str, object]]:
    """核对模型树普通文件；destination 为空时只读计算清单，不复制大模型。"""

    _require_input_directory_v1(source)
    if destination is not None:
        destination.mkdir(parents=True, mode=0o700)
    inventory: list[dict[str, object]] = []
    for path in sorted(source.rglob("*"), key=lambda item: item.relative_to(source).as_posix().encode()):
        relative = path.relative_to(source).as_posix()
        value = os.lstat(path)
        if stat.S_ISDIR(value.st_mode):
            _require_input_directory_v1(path)
            if destination is not None:
                (destination / relative).mkdir(mode=0o700)
            continue
        if (
            not stat.S_ISREG(value.st_mode)
            or value.st_nlink != 1
            or not is_canonical_deployment_repository_path(relative)
        ):
            raise BuildContextGenerationError("docling_model_member_invalid")
        digest = _sha256(path) if destination is None else _copy_stable_regular(
            path, destination / relative, mode=0o444,
        )
        inventory.append(
            {
                "relative_path": relative,
                "sha256": digest,
            }
        )
    if not inventory:
        raise BuildContextGenerationError("docling_model_tree_empty")
    return inventory


def _record_wheel_context_digests_v1(
    *,
    context_root: Path,
    wheel_root: Path,
    inventory: list[dict[str, str]],
    context_digests: dict[str, str],
) -> None:
    """把复制时已得出的 wheel 摘要写入完整上下文闭集，避免重复读取大文件。"""

    for row in inventory:
        filename = row.get("filename")
        digest = row.get("sha256")
        if (
            not is_canonical_deployment_repository_path(filename)
            or not isinstance(digest, str)
            or re.fullmatch(r"[0-9a-f]{64}", digest) is None
        ):
            raise BuildContextGenerationError("wheelhouse_identity_mismatch")
        relative = (wheel_root / PurePosixPath(filename)).relative_to(context_root).as_posix()
        if relative in context_digests:
            raise BuildContextGenerationError("build_context_member_duplicate")
        context_digests[relative] = "sha256:" + digest


def _require_exact_context_file_set_v1(root: Path, expected_paths: frozenset[str]) -> None:
    """只枚举成员身份并核对闭集；摘要沿用稳定复制结果，避免再次读取大制品。"""

    observed: list[str] = []
    for directory, names, files in os.walk(root, topdown=True, followlinks=False):
        names.sort()
        files.sort()
        directory_path = Path(directory)
        _require_input_directory_v1(directory_path)
        for name in names:
            _require_input_directory_v1(directory_path / name)
        for name in files:
            path = directory_path / name
            value = os.lstat(path)
            relative = path.relative_to(root).as_posix()
            if (
                not stat.S_ISREG(value.st_mode)
                or value.st_nlink != 1
                or not is_canonical_deployment_repository_path(relative)
            ):
                raise BuildContextGenerationError("build_context_member_identity_invalid")
            observed.append(relative)
    if len(observed) != len(set(observed)) or frozenset(observed) != expected_paths:
        raise BuildContextGenerationError("build_context_file_set_mismatch")


def _require_input_directory_v1(path: Path) -> None:
    """拒绝输入目录自身及父链的软链接、junction 和其他 reparse 跳转。"""

    for directory in (path, *path.parents):
        value = os.lstat(directory)
        if not stat.S_ISDIR(value.st_mode) or getattr(value, "st_file_attributes", 0) & 0x400:
            raise BuildContextGenerationError("build_context_member_identity_invalid")


def _copy_stable_regular(source: Path, destination: Path, *, mode: int) -> str:
    """非阻塞打开并核定普通文件后，从稳定只读 FD 复制并返回完整来源摘要。"""

    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    source_descriptor = os.open(source, os.O_RDONLY | _NOFOLLOW | _CLOEXEC | _BINARY | _NONBLOCK)
    target_descriptor = -1
    try:
        before = _require_open_regular_identity(source_descriptor, source)
        target_descriptor = os.open(
            destination,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW | _CLOEXEC | _BINARY,
            mode,
        )
        digest = hashlib.sha256()
        offset = 0
        while offset < before.st_size:
            chunk = _pread(source_descriptor, min(1_048_576, before.st_size - offset), offset)
            if not chunk:
                raise BuildContextGenerationError("build_input_short_read")
            digest.update(chunk)
            _write_all(target_descriptor, chunk)
            offset += len(chunk)
        if _pread(source_descriptor, 1, before.st_size):
            raise BuildContextGenerationError("build_input_changed_during_read")
        _require_unchanged_open_regular(source_descriptor, source, before)
        if hasattr(os, "fchmod"):
            os.fchmod(target_descriptor, mode)
        else:
            os.chmod(destination, mode)
        os.fsync(target_descriptor)
    finally:
        if target_descriptor >= 0:
            os.close(target_descriptor)
        os.close(source_descriptor)
    fsync_directory(destination.parent)
    return digest.hexdigest()


def _require_locked_inventory(
    observed: list[dict[str, str]],
    locked: tuple[LockedFileV1, ...],
) -> None:
    expected = [{"filename": item.relative_path, "sha256": item.sha256.removeprefix("sha256:")} for item in locked]
    if observed != expected:
        raise BuildContextGenerationError("wheelhouse_identity_mismatch")


def _require_locked_model_inventory(
    observed: list[dict[str, object]],
    locked: tuple[LockedFileV1, ...],
) -> None:
    expected = [
        {
            "relative_path": item.relative_path,
            "sha256": item.sha256.removeprefix("sha256:"),
        }
        for item in locked
    ]
    comparable = [
        {
            "relative_path": row["relative_path"],
            "sha256": row["sha256"],
        }
        for row in observed
    ]
    if comparable != expected:
        raise BuildContextGenerationError("docling_model_identity_mismatch")


def _require_stable_regular(path: Path) -> None:
    value = os.lstat(path)
    if not stat.S_ISREG(value.st_mode) or value.st_nlink != 1 or value.st_size <= 0:
        raise BuildContextGenerationError("build_input_identity_invalid")


def _sha256(path: Path) -> str:
    descriptor = os.open(path, os.O_RDONLY | _NOFOLLOW | _CLOEXEC | _BINARY | _NONBLOCK)
    try:
        before = _require_open_regular_identity(descriptor, path)
        digest = hashlib.sha256()
        offset = 0
        while offset < before.st_size:
            chunk = _pread(descriptor, min(1_048_576, before.st_size - offset), offset)
            if not chunk:
                raise BuildContextGenerationError("build_input_short_read")
            digest.update(chunk)
            offset += len(chunk)
        if _pread(descriptor, 1, before.st_size):
            raise BuildContextGenerationError("build_input_changed_during_read")
        _require_unchanged_open_regular(descriptor, path, before)
        return digest.hexdigest()
    finally:
        os.close(descriptor)


def _require_open_regular_identity(descriptor: int, path: Path) -> os.stat_result:
    """绑定打开 FD 与当前路径名，并拒绝链接或不稳定普通文件。"""

    before = os.fstat(descriptor)
    named = os.lstat(path)
    if (
        not stat.S_ISREG(before.st_mode)
        or before.st_nlink != 1
        or before.st_size < 0
        or _path_binding_identity(before) != _path_binding_identity(named)
    ):
        raise BuildContextGenerationError("build_input_identity_invalid")
    return before


def _require_unchanged_open_regular(
    descriptor: int,
    path: Path,
    before: os.stat_result,
) -> None:
    """读取后同时复核 FD 元数据和路径名仍绑定同一快照。"""

    after = os.fstat(descriptor)
    try:
        named_after = os.lstat(path)
    except OSError as error:
        raise BuildContextGenerationError("build_input_changed_during_read") from error
    expected = stable_file_identity(before)
    if expected != stable_file_identity(after) or _path_binding_identity(before) != _path_binding_identity(
        named_after
    ):
        raise BuildContextGenerationError("build_input_changed_during_read")


def _path_binding_identity(value: os.stat_result) -> tuple[int, int, int, int, int, int]:
    """核对路径与 FD；Windows 排除 creation-time 差异及仅由文件扩展名推导的执行位。"""

    return (
        value.st_dev,
        value.st_ino,
        value.st_mode & ~0o111 if os.name == "nt" else value.st_mode,
        value.st_nlink,
        value.st_size,
        value.st_mtime_ns,
    )


def _write_new_json(path: Path, value: Mapping[str, object]) -> str:
    return _write_new_bytes(path, canonical_json_bytes(value))


def _write_new_bytes(path: Path, payload: bytes) -> str:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(
        path,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW | _CLOEXEC | _BINARY,
        0o444,
    )
    try:
        _write_all(descriptor, payload)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    fsync_directory(path.parent)
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def _write_all(descriptor: int, payload: bytes) -> None:
    """写完构建输入，写入停滞时报告固定的构建故障码。"""
    write_all_bytes(
        descriptor, payload, no_progress_error="build_input_short_write", error_type=BuildContextGenerationError,
    )


def _pread(descriptor: int, size: int, offset: int) -> bytes:
    if hasattr(os, "pread"):
        return os.pread(descriptor, size, offset)
    os.lseek(descriptor, offset, os.SEEK_SET)
    return os.read(descriptor, size)


def _set_member_mode(path: Path, mode: int, *, directory: bool) -> None:
    """在 POSIX 对已打开的成员设置权限，也适用于缺少不跟随链接 chmod 的宿主。"""
    if os.name == "nt":
        path.chmod(mode)
        return
    flags = os.O_RDONLY | _NOFOLLOW | _CLOEXEC | _NONBLOCK
    if directory:
        flags |= os.O_DIRECTORY
    fd = os.open(path, flags)
    try:
        info = os.fstat(fd)
        if not directory and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
            raise BuildContextGenerationError("build_context_member_identity_invalid")
        os.fchmod(fd, mode)
    finally:
        os.close(fd)


def _freeze_context_tree(root: Path) -> None:
    """核对普通文件与目录后自底向上冻结，不遍历链接或 reparse 目标。"""

    root_identity = os.lstat(root)
    if not stat.S_ISDIR(root_identity.st_mode) or getattr(root_identity, "st_file_attributes", 0) & 0x400:
        raise BuildContextGenerationError("build_context_member_identity_invalid")
    pending = list(root.iterdir())
    directories = [root]
    files: list[Path] = []
    while pending:
        path = pending.pop()
        identity = os.lstat(path)
        if getattr(identity, "st_file_attributes", 0) & 0x400:
            raise BuildContextGenerationError("build_context_member_identity_invalid")
        if stat.S_ISDIR(identity.st_mode):
            directories.append(path)
            pending.extend(path.iterdir())
        elif stat.S_ISREG(identity.st_mode) and identity.st_nlink == 1:
            files.append(path)
        else:
            raise BuildContextGenerationError("build_context_member_identity_invalid")
    for path in files:
        _set_member_mode(path, 0o444, directory=False)
    for path in reversed(directories):
        fsync_directory(path)
        _set_member_mode(path, 0o555, directory=True)
    fsync_directory(root.parent)


def _remove_owned_output_root(path: Path) -> None:
    """清理本次 create-new 根，只恢复树内普通成员的必要写位，不修改链接目标。"""

    try:
        root_identity = os.lstat(path)
    except OSError:
        return
    if not stat.S_ISDIR(root_identity.st_mode) or getattr(root_identity, "st_file_attributes", 0) & 0x400:
        return
    pending = [path]
    while pending:
        member = pending.pop()
        with suppress(OSError):
            identity = os.lstat(member)
            if getattr(identity, "st_file_attributes", 0) & 0x400:
                continue
            if stat.S_ISDIR(identity.st_mode):
                _set_member_mode(member, 0o700, directory=True)
                pending.extend(member.iterdir())
            elif os.name == "nt" and stat.S_ISREG(identity.st_mode) and identity.st_nlink == 1:
                # Windows 删除只读文件须恢复写位；POSIX 只需父目录可写。
                member.chmod(0o600)
    shutil.rmtree(path, ignore_errors=True)


def _run_bytes(command: BuildContextCommandV1, *, cwd: Path) -> bytes:
    """执行一个已封闭的本地 Git 读取命令并返回原始输出。"""

    if not isinstance(command, BuildContextCommandV1) or command.executable is not _BuildContextExecutableV1.GIT:
        raise BuildContextGenerationError("source_revision_unavailable")
    try:
        operation = _GitOperationV1(command.argv[1])
    except (IndexError, ValueError):
        raise BuildContextGenerationError("source_revision_unavailable") from None
    verified_command = _git_command_v1(operation, *command.argv[2:])
    try:
        return subprocess.run(
            verified_command.argv,
            cwd=cwd,
            env=git_source_environment(cwd, os.environ),
            check=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ).stdout
    except (OSError, subprocess.SubprocessError) as error:
        raise BuildContextGenerationError("source_revision_unavailable") from error


def _run_text(command: BuildContextCommandV1, *, cwd: Path) -> str:
    try:
        return _run_bytes(command, cwd=cwd).decode("utf-8", "strict")
    except UnicodeError as error:
        raise BuildContextGenerationError("source_revision_unavailable") from error


if __name__ == "__main__":
    raise SystemExit(main())
