"""构建并核验标准离线包；文件清单来自布局、原锁和实际随版工具。"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import os
import re
import shlex
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import nullcontext
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from agent_contracts.deployment.configuration import DEPLOYMENT_INPUT_SPECS
from agent_contracts.deployment.container import (
    DEPLOYMENT_BUILD_RECIPE_SPEC,
    DEPLOYMENT_IMAGE_BUILD_COMMIT_LABEL,
    DEPLOYMENT_IMAGE_BUILD_TIME_LABEL,
    DEPLOYMENT_IMAGE_RECIPE_DIGEST_LABEL,
    DEPLOYMENT_IMAGE_ROLE_LABEL,
    DEPLOYMENT_IMAGE_SPECS,
    OPERATOR_ENTRY_ARGUMENT,
)
from agent_contracts.deployment.instance import DEPLOYMENT_INSTANCE_BINDING_SCHEMA
from agent_contracts.deployment.layout import DeploymentReleaseLayout
from agent_contracts.deployment.package import (
    DEPLOYMENT_PACKAGE_DESCRIPTION,
    DEPLOYMENT_PACKAGE_IMAGE_DIRECTORY,
    DeploymentPackage,
    PackageFile,
    PackageManagement,
    image_archive_path,
    package_relative_path,
    parse_deployment_package,
    parse_package_image,
)
from agent_contracts.deployment.release import DEPLOYMENT_RELEASE_INPUT_SPECS, deployment_file_tree_digest
from agent_contracts.foundation.strict_json import canonical_json_bytes, dumps_canonical_json, loads_strict_json
from agent_contracts.runtime.tool_management import TOOL_CATALOG_RELATIVE_PATH
from scripts.assets.groups import AssetGroup
from scripts.common.deployment_package import (
    _MAX_MEMBER_BYTES,
    _ArchiveReader,
    _inventory,
    package_file_identity,
    package_snapshot_files,
    validate_package_path_budget,
    verify_image_archive,
    verify_package,
)
from scripts.common.generated_documents import (
    BUSINESS_WORKBENCH_OPENAPI_PATH,
    BUSINESS_WORKBENCH_PACKAGE_LOCK_PATH,
    CONFIGURATION_REFERENCE_PATH,
    DATABASE_DESCRIPTION_INDEX_PATH,
    DATABASE_DESCRIPTION_REFERENCE_PATHS,
    OPERATOR_CLI_COMMAND_REFERENCE_PATH,
)
from scripts.common.repository_outputs import (
    _bind_repository_mutation_parent,
    _remove_owned_entry_from_bound_parent,
    validate_repository_output_path,
)
from scripts.common.stable_file_input import StableFileReader, consume_stable_regular_file

if TYPE_CHECKING:
    from deploy.control_plane.contracts import CommandRunner
    from deploy.control_plane.planning import CleanSourceGitIdentity
    from scripts.common.python_layout import RepositoryPackage
    from scripts.common.release_identity import ReleaseIdentity


def _image_inputs(value: object, runtime_mode: str) -> dict[str, Mapping[str, str]]:
    """在执行源码或 Docker 操作前收窄外部 JSON，并复用包合同核对不可变镜像身份。"""

    if runtime_mode not in {"management", "container"}:
        raise ValueError("package_runtime_mode_invalid")
    if value is None:
        value = {}
    if not isinstance(value, Mapping):
        raise ValueError("package_image_input_invalid")
    if runtime_mode == "management":
        if value:
            raise ValueError("package_management_images_forbidden")
        return {}
    if set(value) != {spec.role for spec in DEPLOYMENT_IMAGE_SPECS}:
        raise ValueError("package_image_roles_incomplete")
    result = {}
    for spec in DEPLOYMENT_IMAGE_SPECS:
        image = value[spec.role]
        if not isinstance(image, Mapping) or set(image) != {"reference", "image_id"}:
            raise ValueError("package_image_input_invalid")
        result[spec.role] = parse_package_image({
            "reference": image["reference"], "image_id": image["image_id"], "archive": image_archive_path(spec.role),
        })
    return result


def _linux_launcher(python: str) -> bytes:
    """相对包根调用已展开解释器；目录名和参数保持原样，不查询全局工具 PATH。"""

    executable = shlex.quote(package_relative_path(python))
    return (
        '#!/bin/sh\nset -eu\nroot=${0%/*}\n[ "$root" != "$0" ] || root=.\n'
        'CDPATH= cd -P -- "$root"\nroot=$PWD\n'
        f'exec "$root"/{executable} -IBS "$root/deploy/deploy.py" {shlex.quote(OPERATOR_ENTRY_ARGUMENT)} "$@"\n'
    ).encode()


def _resource_inputs(
    groups: Sequence[AssetGroup], embedded_tools: Mapping[str, str],
) -> tuple[tuple[Mapping[str, str], bytes], ...]:
    """从原锁组正向生成需求原件；内嵌工具已由管理成员摘要覆盖。"""
    embedded_modules = {f"toolchain/{tool}" for tool in embedded_tools}
    resources = []
    for group in groups:
        if group.module in embedded_modules:
            continue
        path = f"deploy/requirements/{group.input_id}.json"
        resources.append(({
            "platform": group.platform, "module": group.module, "input_id": group.input_id, "requirements": path,
        }, canonical_json_bytes(asdict(group)) + b"\n"))
    return tuple(resources)


def _package_groups(
    source_root: Path, asset_root: Path, platform: str, modules: Sequence[str], *, catalog: Mapping[str, object],
) -> tuple[tuple[str, ...], tuple[AssetGroup, ...]]:
    """从原用途声明展开包需求，仅在需要时临时启用原锁解析器。"""

    from scripts.assets.planning import enable_planner_dependencies, plan_groups, selected_modules

    selection = selected_modules(source_root, ("toolchain/python", "toolchain/uv", *modules), platform, catalog=catalog)
    with (enable_planner_dependencies(asset_root, source_root, platform)
          if "toolchain/packaging" in selection else nullcontext()):
        groups = plan_groups(source_root, platform=platform, modules=selection, catalog=catalog)
    return selection, groups


def _resource_requirements(
    payload: Path, groups: Sequence[AssetGroup], embedded_tools: Mapping[str, str],
) -> tuple[Mapping[str, str], ...]:
    """落盘同一原锁需求投影，保持构建与发布验真使用完全相同的字节。"""
    inputs = _resource_inputs(groups, embedded_tools)
    for resource, raw in inputs:
        path = resource["requirements"]
        target = payload / path
        validate_package_path_budget(roots=(), relative_paths=(), generated_paths=(target,))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
        target.chmod(0o644)
    return tuple(resource for resource, _raw in inputs)


def _file_identity(path: Path, relative: str, *, destination: Path | None = None) -> PackageFile:
    """复制与身份计算消费同一稳定文件句柄，不重复读取原始源码。"""

    if destination is None:
        return package_file_identity(path, relative)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("xb") as output:
        result = package_file_identity(path, relative, on_chunk=output.write)
    destination.chmod(0o755 if result.executable else 0o644)
    return result


def _package_resource_inputs(source_root: Path, declarations: Sequence[RepositoryPackage]) -> set[str]:
    """按生产资源所有者及原基线 manifest 选材，不加载业务配置或存储驱动。"""

    from agent_contracts.deployment.storage.descriptions import (
        DATABASE_DESCRIPTION_RESOURCES,
        POSTGRES_DESCRIPTION_QUERY_RESOURCE,
    )
    from app import policies
    from knowledge_base.adapters.postgres import baseline_resources as baseline

    roots = {item.import_name: item.source_path for item in declarations if item.distribution == "wheel"}

    def resource_path(package: str, filename: str) -> str:
        """把资源所有者映射到同一布局声明中的源码路径。"""
        name, *parts = package.split(".")
        return (Path(roots[name]).joinpath(*parts, filename)).as_posix()

    postgres_package = DATABASE_DESCRIPTION_RESOURCES["postgres"].package
    resources = (
        *((item.package, item.filename) for item in DATABASE_DESCRIPTION_RESOURCES.values()),
        (postgres_package, POSTGRES_DESCRIPTION_QUERY_RESOURCE),
        (policies.__name__, policies.MATERIAL_READINESS_POLICY_RESOURCE),
    )
    paths = {resource_path(package, filename) for package, filename in resources if package.split(".")[0] in roots}
    if postgres_package.split(".")[0] in roots:
        manifest_path = resource_path(
            postgres_package, f"{baseline.BASELINE_DIRECTORY_NAME}/{baseline.BASELINE_MANIFEST_NAME}",
        )
        manifest = consume_stable_regular_file(
            source_root / manifest_path, max_bytes=1024 * 1024, allow_empty=False,
            consumer=lambda reader: baseline.parse_postgres_baseline_manifest_bytes_v2(
                reader.read_all(),
            ),
        )
        paths.update(
            resource_path(postgres_package, f"{baseline.BASELINE_DIRECTORY_NAME}/{name}")
            for name in manifest.resource_names
        )
    return paths


def _required_source_inputs(
    source_root: Path, declarations: Sequence[RepositoryPackage], groups: Sequence[AssetGroup],
) -> set[str]:
    """汇总所选资源组、发布布局和运行手册要求 Git 提供的文件。"""

    from scripts.assets.planning import group_input_paths
    from scripts.common.python_layout import ROOT_PRODUCTION_PYTHON_MODULES
    from scripts.docs.knowledge_base.documents.paths import (
        CHECKSUM_RELATIVE_PATH,
        CONTRACT_RELATIVE_PATH,
        GOVERNED_CONTRACT_CONTENT_FILES,
    )
    from scripts.release.workbench_package import WORKBENCH_GUIDES

    return {
        "pyproject.toml", "uv.lock", ".python-version", "PACKAGE.md", "LICENSE", *ROOT_PRODUCTION_PYTHON_MODULES,
        # 首页和入门手册连同图片逐项准入，不从文档链接递归收集部署文件。
        *WORKBENCH_GUIDES, "docs/governance/capabilities.md", "docs/development/workbench_package.md",
        "README.md", "THIRD_PARTY_NOTICES.md", BUSINESS_WORKBENCH_PACKAGE_LOCK_PATH.as_posix(),
        BUSINESS_WORKBENCH_OPENAPI_PATH.as_posix(), "deploy/system-packages.lock.json",
        "docs/getting_started.md", "docs/frontend/workbench.png", "docs/frontend/citation.png", "docs/README.md",
        "docs/development/first_change.md", "docs/development/changes.md", "docs/frontend/workbench.md",
        "src/README.md", "contracts/README.md", "tests/README.md", "tests/unit/knowledge_base/README.md",
        *(f"{item.source_path}/README.md" for item in declarations if item.distribution == "wheel"),
        "src/app/application/conversation/README.md", "src/app/composition/README.md", "src/app/settings/README.md",
        "src/app/infrastructure/conversation_store/README.md", "src/app/infrastructure/storage/README.md",
        "src/business_workbench/interaction.md", "src/business_workbench/demo.md",
        "deploy/workbench_host/README.md", "deploy/workbench_host/installation_inputs.md",
        "docs/governance/instance-configuration.md",
        "docs/governance/operator_cli/architecture.md", "docs/governance/evaluation_postgres_staging.md",
        "docs/plugins/README.md", "docs/plugins/ocr/README.md",
        "docs/tools/README.md", "docs/architecture/decisions.md", "docs/architecture/execution_flow.md",
        "docs/governance/control_verification_matrix.md", "docs/governance/data_lifecycle.md",
        "docs/governance/identity_scope_material_flow.md", "docs/governance/source_bundle_delivery.md",
        "docs/governance/system_architecture.md", "docs/governance/writing_conventions.md",
        "docs/knowledge_base/README.md", (CONTRACT_RELATIVE_PATH / CHECKSUM_RELATIVE_PATH).as_posix(),
        *((CONTRACT_RELATIVE_PATH / path).as_posix() for path in GOVERNED_CONTRACT_CONTENT_FILES),
        *(f"docs/module_design/{name}.md" for name in (
            "agent_management", "collaboration", "conversation", "identity", "knowledge", "model_gateway",
            "ocr", "operations", "planning", "storage", "task_execution", "tools",
        )),
        *(f"docs/database_design/{name}.md" for name in (
            "accounts", "agents", "collaboration", "conversations", "files_and_ocr", "json_contracts", "knowledge",
            "knowledge_control", "operations", "overview", "tasks", "vector_storage",
        )),
        *(spec.relative_path for spec in DEPLOYMENT_RELEASE_INPUT_SPECS),
        *DEPLOYMENT_BUILD_RECIPE_SPEC.input_paths(DEPLOYMENT_IMAGE_SPECS, DEPLOYMENT_RELEASE_INPUT_SPECS),
        *(path for group in groups for path in group_input_paths(group)),
        DeploymentReleaseLayout(source_root).environment_template.relative_to(source_root).as_posix(),
        "deploy/README.md", "deploy/OPERATIONS.md", "deploy/GOVERNANCE.md", "deploy/APPLICATION_POSTGRES.md",
        "deploy/knowledge_base/external-embedding-images.json",
        "deploy/edge_security/README.md", "deploy/edge_security/CLIENT_TLS.md",
        "release/README.md", "scripts/README.md",
        "scripts/postgres_backup/README.md", "scripts/operations/storage_generation/README.md",
        CONFIGURATION_REFERENCE_PATH.as_posix(), OPERATOR_CLI_COMMAND_REFERENCE_PATH.as_posix(),
        DATABASE_DESCRIPTION_INDEX_PATH.as_posix(),
        *(path.as_posix() for path in DATABASE_DESCRIPTION_REFERENCE_PATHS),
        "docs/governance/model_configuration.md", "docs/governance/credential_rotation.md",
        "docs/governance/postgres_operations.md", "docs/governance/storage_generation_operations.md",
        "docs/governance/readiness_and_errors.md", "docs/governance/message_execution_recovery.md",
        "docs/governance/residual_risks.md", "docs/plugins/mcp-operations.md",
        TOOL_CATALOG_RELATIVE_PATH,
        *_package_resource_inputs(source_root, declarations),
    }


def _source_members(source_root: Path, tracked: Sequence[str], groups: Sequence[AssetGroup]) -> tuple[str, ...]:
    """从已跟踪源码选出部署成员，缺少必需输入时指出对应仓库路径。"""

    from scripts.common.python_layout import PYTHON_SOURCE_SUFFIXES, repository_layout_declarations

    declarations = repository_layout_declarations(source_root / "pyproject.toml", repository_root=source_root)
    roots = tuple(item.source_path + "/" for item in declarations if item.distribution != "none")
    required = _required_source_inputs(source_root, declarations, groups)
    missing = required.difference(tracked)
    if missing:
        raise ValueError(f"package_source_input_missing: {', '.join(sorted(missing))}")
    return tuple(
        path for path in tracked
        if path in required or (path.startswith(roots) and Path(path).suffix in PYTHON_SOURCE_SUFFIXES)
    )


def _move_native_tree(tree: Path, destination: Path) -> None:
    """移动本次私有暂存内已核工具树；仅树内文件别名复制字节，普通成员不重复全量读写。"""

    links = []
    members = []
    for path in tree.rglob("*"):
        members.append(path.relative_to(tree).as_posix())
        resolved = path.resolve(strict=True)
        if not resolved.is_relative_to(tree) or (path.is_symlink() and resolved.is_dir()):
            raise ValueError("package_native_tree_invalid")
        if path.is_symlink():
            links.append((path, resolved))
    validate_package_path_budget(roots=(destination,), relative_paths=members)
    for path, resolved in links:
        # 原件已经在本次 0700 暂存中解包，绝不复用外部可变的 .native 树。
        with tempfile.TemporaryDirectory(prefix=".link-", dir=tree.parent) as temporary:
            copied = Path(temporary) / "member"
            _file_identity(resolved, path.relative_to(tree).as_posix(), destination=copied)
            os.replace(copied, path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    tree.rename(destination)


def _prepare_native_tools(
    payload: Path, private_assets: Path, asset_root: Path, groups: Sequence[AssetGroup], catalog: Mapping[str, object],
) -> dict[str, str]:
    """从原锁归档形成本次私有工具树，不接收外部 .native 目录作为来源证明。"""
    from scripts.assets.files import _copy_source
    from scripts.assets.runtime import native_tool

    modules = catalog["modules"]
    if not isinstance(modules, Mapping):
        raise ValueError("package_catalog_invalid")
    entries = {}
    for tool in ("python", "uv"):
        group = next(group for group in groups if group.module == f"toolchain/{tool}")
        spec = modules[group.module]
        item = group.files[0]
        original = Path(group.relative_root) / item.relative_path
        staged_original = private_assets / original
        staged_original.parent.mkdir(parents=True)
        _copy_source(asset_root / original, staged_original, maximum_bytes=item.maximum_bytes)
        tree, executables = native_tool(group, private_assets, spec)
        relative_root = Path("management") / tool
        entries[tool] = (relative_root / executables[tool].relative_to(tree)).as_posix()
        _move_native_tree(tree, payload / relative_root)
    return entries


def _recipe_identity(source_root: Path) -> str:
    """由当前模板和唯一镜像配方定义派生源码侧构建身份。"""
    from deploy.control_plane.planning import build_recipe_digest, profile_contract

    profile = profile_contract(source_root)
    build_sources = {
        name: profile.template_values.get(name, "")
        for name in DEPLOYMENT_BUILD_RECIPE_SPEC.build_source_environment_names(
            DEPLOYMENT_IMAGE_SPECS, DEPLOYMENT_INPUT_SPECS,
        )
    }
    return build_recipe_digest(source_root, build_sources=build_sources)


def _management(entries: Mapping[str, str], release: ReleaseIdentity) -> PackageManagement:
    """管理能力与版本只取现行部署合同及发布真源。"""
    from deploy.control_plane.contracts import RUN_SCHEMA, SUPPORTED_PLAN_SCHEMAS

    return PackageManagement(
        entries["python"], entries["uv"], "deploy/deploy.py", release.toolchain_versions.python,
        release.toolchain_versions.uv, tuple(sorted(SUPPORTED_PLAN_SCHEMAS)), (RUN_SCHEMA,),
        (DEPLOYMENT_INSTANCE_BINDING_SCHEMA,),
    )


def _require_image_sources(
    images: Mapping[str, Mapping[str, str]], identity: CleanSourceGitIdentity,
    recipe_digest: str, runner: CommandRunner,
) -> None:
    """核对 Docker 固定内容 ID 与构建标签，确认镜像来源身份。"""
    if not images:
        return
    if set(images) != {spec.role for spec in DEPLOYMENT_IMAGE_SPECS}:
        raise ValueError("package_image_roles_incomplete")
    from deploy.control_plane.build import inspect_image_identity

    for spec in DEPLOYMENT_IMAGE_SPECS:
        image = images[spec.role]
        labels = {
            DEPLOYMENT_IMAGE_BUILD_COMMIT_LABEL: identity.commit,
            DEPLOYMENT_IMAGE_BUILD_TIME_LABEL: identity.commit_time,
            DEPLOYMENT_IMAGE_RECIPE_DIGEST_LABEL: recipe_digest,
            DEPLOYMENT_IMAGE_ROLE_LABEL: spec.role,
        }
        if spec.build_family_root_role is not None and spec.build_family_root_image_id_label is not None:
            labels[spec.build_family_root_image_id_label] = images[spec.build_family_root_role]["image_id"]
        if inspect_image_identity(runner, image=image["reference"], role=spec.role,
                                   expected_labels=labels, allow_absent=False) != image["image_id"]:
            raise ValueError("package_image_input_identity_mismatch")


def verify_package_sources(
    packages: Sequence[DeploymentPackage], *, source_root: Path, asset_root: Path, runner: CommandRunner | None = None,
) -> None:
    """以选定 Git、原锁工具及生成规则核对包成员来源；只在私有临时目录展开工具。

    包描述的自报摘要不能代替来源事实。镜像归档的内部内容仍由同流归档核验闭合到已核 Docker ID。
    此处不复制全部源码、不重新压缩包，也不执行构建或部署验收。
    """
    from deploy.control_plane.planning import (
        clean_source_git_identity,
        load_release_runtime_policy,
        tracked_source_names,
    )
    from scripts.assets.locked_inputs import read_catalog
    from scripts.assets.planning import plan_groups
    from scripts.assets.runtime import host_target
    from scripts.common.release_identity import snapshot_release_identity

    if runner is None:
        from deploy.control_plane.local_io import SubprocessCommandRunner
        from scripts.operations.edge_security.runtime import host_control_environment

        policy = load_release_runtime_policy(source_root).policy
        runner = SubprocessCommandRunner(control_environment=host_control_environment(policy.systemd.control_path))
    platform = host_target()
    if (not packages or platform != "linux/amd64"
            or any(f"{package.platform['os']}/{package.platform['architecture']}" != platform for package in packages)):
        raise ValueError("package_native_platform_mismatch")
    identity = clean_source_git_identity(source_root, runner)
    names = tracked_source_names(source_root, runner)
    tracked = tuple(sorted(package_relative_path(path) for path in names.split("\0") if path))
    release = snapshot_release_identity(source_root / "release/current.json", repository_root=source_root)
    source_files = {relative: _file_identity(source_root / relative, relative) for relative in tracked}
    source = {"commit": identity.commit,
              "tree_digest": deployment_file_tree_digest([(path, item.sha256) for path, item in source_files.items()]),
              "commit_time": identity.commit_time}
    recipe = _recipe_identity(source_root)
    with tempfile.TemporaryDirectory(prefix="lyraflock-package-inputs-") as temporary:
        stage = Path(temporary)
        payload = stage / "payload"
        payload.mkdir()
        catalog = read_catalog(source_root)
        tool_groups = plan_groups(
            source_root, platform=platform, modules=("toolchain/python", "toolchain/uv"), catalog=catalog,
        )
        entries = _prepare_native_tools(payload, stage / "tools", asset_root, tool_groups, catalog)
        native = tuple(_file_identity(payload / relative, relative) for relative in _inventory(payload))
        for package in packages:
            selection, groups = _package_groups(source_root, asset_root, platform, package.modules, catalog=catalog)
            if (package.source != source or package.release_version != release.identity.release_version
                    or package.modules != selection or package.recipe_digest != recipe):
                raise ValueError("package_origin_identity_mismatch")
            _require_image_sources(package.images, identity, recipe, runner)
            expected = [*(source_files[path] for path in _source_members(source_root, tracked, groups)), *native]
            generated = {"lyfk": _linux_launcher(entries["python"])}
            requirements = _resource_inputs(groups, entries)
            generated.update((resource["requirements"], raw) for resource, raw in requirements)
            expected.extend(PackageFile(path, hashlib.sha256(raw).hexdigest(), len(raw), path == "lyfk")
                            for path, raw in generated.items())
            image_paths = {image["archive"] for image in package.images.values()}
            observed = tuple(item for item in package.files if item.path not in image_paths)
            if (observed != tuple(sorted(expected, key=lambda item: item.path))
                    or package.management != _management(entries, release.identity)
                    or package.resources != tuple(resource for resource, _raw in requirements)):
                raise ValueError("package_origin_members_mismatch")
    release.require_unchanged()
    if (clean_source_git_identity(source_root, runner) != identity
            or tracked_source_names(source_root, runner) != names):
        raise ValueError("package_source_changed")


def _write_archive(root: Path, package: DeploymentPackage, output: Path) -> None:
    """只写普通文件，固定排序、权限和时间；归档路径不会写入自身内容。"""
    _write_members(root, (DEPLOYMENT_PACKAGE_DESCRIPTION.as_posix(), *(item.path for item in package.files)), output)


def _write_members(root: Path, members: Sequence[str], output: Path) -> None:

    with (
        output.open("xb") as destination,
        gzip.GzipFile(filename="", fileobj=destination, mode="wb", mtime=0) as compressed,
        tarfile.open(fileobj=compressed, mode="w|", format=tarfile.PAX_FORMAT) as archive,
    ):
        for relative in members:
            path = root / relative

            def append(reader: StableFileReader, *, name: str = relative) -> None:
                info = tarfile.TarInfo(name)
                info.size = reader.metadata.st_size
                info.mode = 0o755 if reader.metadata.st_mode & 0o111 else 0o644
                archive.addfile(info, _ArchiveReader(reader))
                if reader.read(1):
                    raise ValueError("package_member_changed")

            consume_stable_regular_file(path, max_bytes=_MAX_MEMBER_BYTES, allow_empty=True, consumer=append)


def _publish_package(archive: Path, description: Path, output: Path, description_output: Path) -> None:
    """在固定父目录内不覆盖发布；失败只撤回本次仍持有的 inode。"""

    anchor = Path(output.anchor)
    with _bind_repository_mutation_parent(anchor, output.relative_to(anchor)) as parent:
        if parent.directory_fd is not None:
            os.link(description, description_output.name, dst_dir_fd=parent.directory_fd)
        else:
            os.link(description, description_output)
        try:
            parent.require_current()
            if parent.directory_fd is not None:
                os.link(archive, output.name, dst_dir_fd=parent.directory_fd)
            else:
                os.link(archive, output)
            parent.require_current()
        except BaseException:
            _remove_owned_entry_from_bound_parent(parent, description_output.name, description.stat())
            _remove_owned_entry_from_bound_parent(parent, output.name, archive.stat())
            raise


def _canonicalize_docker_export(source: Path, destination: Path, image_id: str) -> None:
    """将本次私有 docker save 投影为单镜像闭包，随后按分发合同验真。

    Docker 可附带旧层配置和 LayerSources；它们不参与当前镜像运行，不能进入标准包。
    只复制清单引用的配置与层，不展开层文件，也不使用导出中的标签或外部来源。
    """
    if source.stat().st_size > _MAX_MEMBER_BYTES:
        raise ValueError("package_image_archive_size_exceeded")
    with tarfile.open(source, "r:") as original:
        members: dict[str, tarfile.TarInfo] = {}
        total = 0
        for member in original:
            name = package_relative_path(member.name.removesuffix("/") if member.isdir() else member.name)
            if (name in members or len(members) >= 16_384 or not (member.isfile() or member.isdir())
                    or member.linkname or member.size < 0):
                raise ValueError("package_image_archive_member_invalid")
            total += member.size
            if total > _MAX_MEMBER_BYTES:
                raise ValueError("package_image_archive_size_exceeded")
            members[name] = member
        manifest = members.get("manifest.json")
        if manifest is None or not manifest.isfile() or not 0 < manifest.size <= 16 * 1024**2:
            raise ValueError("package_image_archive_manifest_invalid")
        stream = original.extractfile(manifest)
        assert stream is not None
        with stream:
            entries = loads_strict_json(stream.read(manifest.size).decode("utf-8"))
        if not isinstance(entries, list) or len(entries) != 1 or not isinstance(entries[0], dict):
            raise ValueError("package_image_archive_manifest_invalid")
        entry = entries[0]
        config, layers = entry.get("Config"), entry.get("Layers")
        if (entry.get("RepoTags") not in (None, [])
                or not isinstance(config, str)
                or config not in {image_id[7:] + ".json", "blobs/sha256/" + image_id[7:]}
                or not isinstance(layers, list) or len(layers) > 256
                or any(not isinstance(layer, str) or layer == config for layer in layers)):
            raise ValueError("package_image_archive_identity_mismatch")
        selected = {config, *layers}
        if "index.json" in members or "oci-layout" in members:
            # 保留 OCI 引用链供归档校验器核对压缩层与 diff_id；不携带未引用的旧配置。
            selected.update(("index.json", "oci-layout"))
            pending, visited, metadata_bytes = ["index.json"], set(), 0
            while pending:
                name = pending.pop()
                if name in visited:
                    continue
                visited.add(name)
                referenced_member = members.get(name)
                if (referenced_member is None or not referenced_member.isfile()
                        or not 0 < referenced_member.size <= 16 * 1024**2):
                    raise ValueError("package_image_archive_oci_invalid")
                metadata_bytes += referenced_member.size
                if metadata_bytes > 16 * 1024**2:
                    raise ValueError("package_image_archive_metadata_too_large")
                stream = original.extractfile(referenced_member)
                assert stream is not None
                with stream:
                    document = loads_strict_json(stream.read(referenced_member.size).decode("utf-8"))
                if not isinstance(document, dict):
                    raise ValueError("package_image_archive_oci_invalid")
                if "manifests" in document:
                    descriptors = document["manifests"]
                else:
                    referenced_layers = document.get("layers")
                    if not isinstance(referenced_layers, list):
                        raise ValueError("package_image_archive_oci_invalid")
                    descriptors = [document.get("config"), *referenced_layers]
                if not isinstance(descriptors, list):
                    raise ValueError("package_image_archive_oci_invalid")
                for descriptor in descriptors:
                    digest = descriptor.get("digest") if isinstance(descriptor, dict) else None
                    if (not isinstance(digest, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", digest) is None
                            or not isinstance(descriptor.get("mediaType"), str)):
                        raise ValueError("package_image_archive_oci_invalid")
                    path = "blobs/sha256/" + digest[7:]
                    selected.add(path)
                    if descriptor.get("mediaType") in {
                        "application/vnd.oci.image.index.v1+json", "application/vnd.oci.image.manifest.v1+json",
                        "application/vnd.docker.distribution.manifest.list.v2+json",
                        "application/vnd.docker.distribution.manifest.v2+json",
                    }:
                        pending.append(path)
        if any(name not in members or not members[name].isfile() for name in selected):
            raise ValueError("package_image_archive_layer_identity_mismatch")
        raw = canonical_json_bytes([{"Config": config, "RepoTags": None, "Layers": layers}])
        with tarfile.open(destination, "x", format=tarfile.PAX_FORMAT) as archive:
            info = tarfile.TarInfo("manifest.json")
            info.size, info.mode = len(raw), 0o644
            archive.addfile(info, io.BytesIO(raw))
            for name in sorted(selected):
                info = tarfile.TarInfo(name)
                info.size, info.mode = members[name].size, 0o644
                stream = original.extractfile(members[name])
                assert stream is not None
                with stream:
                    archive.addfile(info, stream)
    destination.chmod(0o644)
    verify_image_archive(destination, image_id)


def build_package(
    *, source_root: Path, asset_root: Path, output: Path, platform: str, modules: Sequence[str],
    runtime_mode: str, runner: CommandRunner, images: object = None, frontend: Path | None = None,
) -> dict[str, object]:
    """从干净源码及已准备的锁定工具原件生成独立归档和描述，不下载或安装依赖。"""

    if runtime_mode == "workbench":
        if frontend is None or modules or images is not None:
            raise ValueError("单机包需要 --frontend-artifact 且不接收 --module 或 --images")
        selected_images = {}
    else:
        if frontend is not None:
            raise ValueError("仅单机包接收 --frontend-artifact")
        selected_images = _image_inputs(images, runtime_mode)

    from deploy.control_plane.planning import clean_source_git_identity, tracked_source_names
    from scripts.assets.locked_inputs import read_catalog
    from scripts.assets.runtime import host_target
    from scripts.common.release_identity import snapshot_release_identity

    if platform != "linux/amd64" or platform != host_target():
        raise ValueError("package_native_platform_mismatch")
    if (output.suffixes[-2:] != [".tar", ".gz"] or not output.is_absolute()
            or output.resolve() != output or source_root.resolve(strict=True) != source_root
            or output.is_relative_to(source_root)):
        raise ValueError("package_output_invalid")
    description_output = output.with_name(output.name.removesuffix(".tar.gz") + ".json")
    validate_package_path_budget(roots=(), relative_paths=(), generated_paths=(output, description_output))
    if output.exists() or output.is_symlink() or description_output.exists() or description_output.is_symlink():
        raise FileExistsError("package_output_exists")
    identity = clean_source_git_identity(source_root, runner)
    names = tracked_source_names(source_root, runner)
    tracked = tuple(sorted(package_relative_path(path) for path in names.split("\0") if path))
    if frontend is not None:
        from scripts.release.workbench_package import prepare_workbench

        validate_repository_output_path(Path(output.anchor), output.relative_to(output.anchor), create_parents=True)
        with tempfile.TemporaryDirectory(prefix=".lyraflock-package-", dir=output.parent) as temporary:
            stage = Path(temporary)
            contents = prepare_workbench(source_root, asset_root, stage, frontend, identity.commit, tracked)
            if clean_source_git_identity(source_root, runner) != identity:
                raise ValueError("package_source_changed")
            archive = stage / "package.tar.gz"
            _write_members(stage / "payload", contents, archive)
            archive_identity = _file_identity(archive, output.name)
            receipt: dict[str, object] = {
                "schema": "lyraflockWorkbenchPackage/v1", "source_commit": identity.commit,
                "archive": output.name, "sha256": archive_identity.sha256, "size_bytes": archive_identity.size_bytes,
                "manifest_sha256": hashlib.sha256((stage / "payload/manifest.json").read_bytes()).hexdigest(),
            }
            description = stage / "description.json"
            description.write_bytes(canonical_json_bytes(receipt))
            _publish_package(archive, description, output, description_output)
            return receipt
    catalog = read_catalog(source_root)
    selection, groups = _package_groups(source_root, asset_root, platform, modules, catalog=catalog)
    members = set(_source_members(source_root, tracked, groups))
    release = snapshot_release_identity(source_root / "release/current.json", repository_root=source_root)
    output_anchor = Path(output.anchor)
    output_relative = output.relative_to(output_anchor)
    validate_repository_output_path(output_anchor, output_relative, create_parents=True)
    with tempfile.TemporaryDirectory(prefix=".lyraflock-package-", dir=output.parent) as temporary:
        stage = Path(temporary)
        payload = stage / "payload"
        validate_package_path_budget(
            roots=(payload,), relative_paths=tuple(members),
            generated_paths=(payload / "lyfk", stage / "package.tar.gz", stage / "description.json"),
        )
        payload.mkdir()
        source_digests = []
        for path in tracked:
            member = _file_identity(source_root / path, path, destination=payload / path if path in members else None)
            source_digests.append((path, member.sha256))
        entries = _prepare_native_tools(payload, stage / "tools", asset_root, groups, catalog)
        (payload / "lyfk").write_bytes(_linux_launcher(entries["python"]))
        (payload / "lyfk").chmod(0o755)
        resources = _resource_requirements(payload, groups, entries)
        recipe_digest = _recipe_identity(source_root)
        _require_image_sources(selected_images, identity, recipe_digest, runner)
        packaged_images: dict[str, Mapping[str, str]] = {}
        if runtime_mode == "container":
            (payload / DEPLOYMENT_PACKAGE_IMAGE_DIRECTORY).mkdir()
            for spec in DEPLOYMENT_IMAGE_SPECS:
                image = selected_images[spec.role]
                archive_path = image["archive"]
                validate_package_path_budget(roots=(payload,), relative_paths=(archive_path,))
                original = stage / f"{spec.role}-docker-export.tar"
                runner.run(("docker", "image", "save", "--output", str(original), image["image_id"]))
                _canonicalize_docker_export(original, payload / archive_path, image["image_id"])
                original.unlink()
                packaged_images[spec.role] = image
        package = DeploymentPackage(
            release.identity.release_version,
            {"commit": identity.commit, "tree_digest": deployment_file_tree_digest(source_digests),
             "commit_time": identity.commit_time},
            {"os": platform.split("/")[0], "architecture": platform.split("/")[1], "runtime_mode": runtime_mode},
            selection, tuple(_file_identity(payload / path, path) for path in _inventory(payload)),
            _management(entries, release.identity),
            recipe_digest, packaged_images, tuple(resources),
        )
        package = parse_deployment_package(package.document())
        if sum(item.size_bytes for item in package.files) > _MAX_MEMBER_BYTES:
            raise ValueError("package_archive_payload_size_exceeded")
        validate_package_path_budget(roots=(payload,), relative_paths=package_snapshot_files(package))
        description_bytes = package.canonical_bytes()
        (payload / DEPLOYMENT_PACKAGE_DESCRIPTION).write_bytes(description_bytes)
        verify_package(payload)
        release.require_unchanged()
        if (clean_source_git_identity(source_root, runner) != identity
                or tracked_source_names(source_root, runner) != names):
            raise ValueError("package_source_changed")
        archive = stage / "package.tar.gz"
        _write_archive(payload, package, archive)
        archive_identity = _file_identity(archive, output.name)
        staged_description = stage / "description.json"
        staged_description.write_bytes(description_bytes)
        _publish_package(archive, staged_description, output, description_output)
    return {
        "schema": "lyraflockDeploymentPackageBuild/v1",
        "archive": str(output),
        "description": str(description_output),
        "sha256": archive_identity.sha256,
        "size_bytes": archive_identity.size_bytes,
        "description_sha256": hashlib.sha256(description_bytes).hexdigest(),
        "source_commit": identity.commit,
        "release_version": package.release_version,
    }


def main(argv: Sequence[str] | None = None) -> int:
    """Linux 发行宿主的单一打包入口；原工具归档和待发布镜像必须已经准备。"""

    from deploy.control_plane.contracts import DeploymentControlError
    from deploy.control_plane.local_io import SubprocessCommandRunner
    from deploy.control_plane.planning import load_release_runtime_policy
    from scripts.assets.locked_inputs import AssetPreparationError, read_bytes
    from scripts.assets.runtime import host_target
    from scripts.common.repository_layout import REPOSITORY_ROOT
    from scripts.operations.edge_security.runtime import host_control_environment

    parser = argparse.ArgumentParser(description="从锁定原件构建标准离线包（Linux amd64 发行宿主）")
    parser.add_argument("--source-root", type=Path, default=REPOSITORY_ROOT)
    parser.add_argument("--asset-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True, help="不存在的 .tar.gz 目标；同时生成同名 .json 描述")
    parser.add_argument("--platform", default="linux/amd64")
    parser.add_argument("--module", dest="modules", action="append", default=[])
    parser.add_argument("--runtime-mode", choices=("management", "container", "workbench"), default="management")
    parser.add_argument("--frontend-artifact", type=Path, help="本提交的正式工作台前端制品根目录")
    parser.add_argument("--images", type=Path, help="容器角色到固定 reference/image_id 的 JSON 对象")
    arguments = parser.parse_args(argv)
    try:
        if host_target() != "linux/amd64":
            parser.error("该发行构建入口要求 Linux amd64")
        source_root = arguments.source_root.resolve(strict=True)
        policy = load_release_runtime_policy(source_root).policy
        images = (loads_strict_json(read_bytes(arguments.images, max_bytes=16 * 1024**2).decode("utf-8"))
                  if arguments.images is not None else None)
        receipt = build_package(
            source_root=source_root, asset_root=arguments.asset_root.absolute(), output=arguments.output.absolute(),
            platform=arguments.platform, modules=arguments.modules, runtime_mode=arguments.runtime_mode,
            runner=SubprocessCommandRunner(control_environment=host_control_environment(policy.systemd.control_path)),
            images=images, frontend=arguments.frontend_artifact.absolute() if arguments.frontend_artifact else None,
        )
    except (AssetPreparationError, DeploymentControlError, OSError, ValueError, tarfile.TarError,
            subprocess.SubprocessError) as exc:
        parser.error(str(exc))
    print(dumps_canonical_json(receipt))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
