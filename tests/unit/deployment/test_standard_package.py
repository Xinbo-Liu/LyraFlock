"""标准包身份、纯输入边界与安装路径投影的行为验证。"""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import zipfile
from collections.abc import Callable, MutableMapping
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, cast

import pytest

from agent_contracts.deployment.container import DEPLOYMENT_IMAGE_SPECS, OPERATOR_ENTRY_ARGUMENT
from agent_contracts.deployment.layout import InstallationLayout
from agent_contracts.deployment.package import (
    DeploymentPackage,
    PackageFile,
    PackageManagement,
    decode_deployment_package,
    package_relative_path,
    parse_deployment_package,
)
from agent_contracts.deployment.release import deployment_file_tree_digest
from agent_contracts.release_identity import APPLICATION_VERSION
from deploy.control_plane.contracts import (
    PACKAGE_PLAN_SCHEMA,
    PLAN_SCHEMA,
    CompletedCommand,
    DeploymentControlError,
    plan_package_input,
    plan_snapshot_digest,
)
from deploy.control_plane.local_io import atomic_write_temporary_path
from scripts.assets.groups import AssetFile, AssetGroup
from scripts.assets.locked_inputs import AssetPreparationError
from scripts.common.deployment_package import (
    package_snapshot_digest,
    validate_package_path_budget,
    verify_image_archive,
    verify_package,
)
from scripts.common.repository_layout import REPOSITORY_ROOT
from scripts.release.standard_package import (
    _canonicalize_docker_export,
    _image_inputs,
    _linux_launcher,
    _publish_package,
    _resource_inputs,
    _resource_requirements,
    _write_archive,
    build_package,
)
from scripts.release.standard_package import (
    main as package_main,
)
from tests.unit.deployment.package_test_support import image_archive_members


def package_document() -> dict[str, Any]:
    """仅构造静态合同样本，不作为可执行解释器或正式发行物。"""

    files = tuple(
        PackageFile(path, hashlib.sha256(path.encode()).hexdigest(), len(path), executable)
        for path, executable in (
            ("deploy/deploy.py", False),
            ("management/python/bin/python3.12", True),
            ("management/uv", True),
            ("release/current.json", False),
        )
    )
    return DeploymentPackage(
        APPLICATION_VERSION,
        {"commit": "a" * 40, "tree_digest": "b" * 64, "commit_time": "2026-11-08T00:00:00Z"},
        {"os": "linux", "architecture": "amd64", "runtime_mode": "management"},
        ("toolchain/python", "toolchain/uv"), files,
        PackageManagement(
            files[1].path, files[2].path, files[0].path, "3.12.10", "0.13.7",
            ("lyraflockDeploymentPlan/v6",), ("lyraflockDeploymentRun/v4",), ("lyraflockDeploymentInstanceBinding/v1",),
        ),
        "c" * 64, {}, (),
    ).document()


def test_package_roundtrip_keeps_source_and_payload_identities_separate() -> None:
    package = parse_deployment_package(package_document())
    decoded = decode_deployment_package(package.canonical_bytes())
    assert decoded == package
    assert package.payload_digest == deployment_file_tree_digest([(item.path, item.sha256) for item in package.files])
    assert package.payload_digest != package.source["tree_digest"]
    assert package.description_digest != package.payload_digest
    assert package.path_requirements["relative_utf8_bytes"] == len(package.management.python)
    with pytest.raises(TypeError):
        cast(MutableMapping[str, str], package.source)["commit"] = "d" * 40


@pytest.mark.platform_linux
@pytest.mark.skipif(sys.platform != "linux", reason="目标路径预算来自 Linux 文件系统")
def test_package_path_budget_counts_utf8_and_actual_atomic_suffix(tmp_path: Path) -> None:
    root = tmp_path / "部署 空间"
    name_limit = os.pathconf(tmp_path, "PC_NAME_MAX")
    filename = "汉" * (name_limit // 3)
    target = root / filename
    validate_package_path_budget(roots=(root,), relative_paths=(filename,))
    temporary = atomic_write_temporary_path(target)
    assert len(temporary.name) < name_limit < len(temporary.name.encode())
    with pytest.raises(ValueError, match="package_path_component_limit"):
        validate_package_path_budget(roots=(root,), relative_paths=(filename,), generated_paths=(temporary,))
    assert not root.exists()


@pytest.mark.platform_linux
@pytest.mark.skipif(sys.platform != "linux", reason="目标路径预算来自 Linux 文件系统")
def test_package_path_budget_rejects_staging_when_final_path_fits(tmp_path: Path) -> None:
    relative = "management/python/bin/python3.12"
    path_limit = os.pathconf(tmp_path, "PC_PATH_MAX")
    parent_size = path_limit - 1 - len(f"/release/{relative}".encode())
    parent = tmp_path
    step = min(160, os.pathconf(tmp_path, "PC_NAME_MAX") - 1)
    while parent_size - len(str(parent).encode()) > step + 1:
        parent /= "a" * step
    remaining = parent_size - len(str(parent).encode())
    if remaining == 1:
        parent = parent.with_name(parent.name + "a")
    elif remaining:
        parent /= "a" * (remaining - 1)
    final = parent / "release"
    staging = final.with_name(f".{final.name}.partial")
    assert len(str(final / relative).encode()) + 1 == path_limit
    validate_package_path_budget(roots=(final,), relative_paths=(relative,))
    with pytest.raises(ValueError, match="package_path_full_limit") as error:
        validate_package_path_budget(roots=(final, staging), relative_paths=(relative,))
    assert str(staging) in str(error.value)
    assert not tuple(tmp_path.iterdir())


@pytest.mark.parametrize("path", ("../file", "/file", "C:/file", "a/../file", "a//file", "a\\file", "a/stream:x"))
def test_package_members_reject_cross_platform_escape(path: str) -> None:
    with pytest.raises(ValueError, match="package_path_invalid"):
        package_relative_path(path)


@pytest.mark.parametrize("mutation", (
    "duplicate", "parent", "descriptor", "descriptor_child", "entry", "server", "budget", "version",
))
def test_package_rejects_ambiguous_inventory_or_undeclared_data(mutation: str) -> None:
    document = package_document()
    if mutation == "duplicate":
        document["files"].append(document["files"][0])
    elif mutation == "parent":
        document["files"].append({**document["files"][0], "path": "management"})
        document["files"].sort(key=lambda item: item["path"])
    elif mutation in {"descriptor", "descriptor_child"}:
        path = "deploy/package.json" + ("/child" if mutation == "descriptor_child" else "")
        document["files"].append({**document["files"][0], "path": path})
        document["files"].sort(key=lambda item: item["path"])
    elif mutation == "entry":
        document["management"]["python"] = "missing/python"
    elif mutation == "server":
        document["server_details"] = {"hostname": "private-host"}
    elif mutation == "version":
        document["release_version"] += "-rc1"
    else:
        document["path_requirements"]["relative_utf8_bytes"] -= 1
    with pytest.raises(ValueError, match="package_"):
        parse_deployment_package(document)


@pytest.mark.parametrize(("second_module", "second_path", "error"), [
    ("backend/runtime", "deploy/deploy.py", "package_resource_selection_duplicate"),
    ("models/other", "release/current.json", "package_resource_requirements_duplicate"),
])
def test_package_resources_require_unique_selection_and_file(second_module: str, second_path: str, error: str) -> None:
    document = package_document()
    first = {"platform": "shared/noarch", "module": "backend/runtime", "input_id": "a" * 64,
             "requirements": "release/current.json"}
    second = {**first, "module": second_module, "requirements": second_path, "input_id": "b" * 64}
    document["resources"] = [first, second]
    with pytest.raises(ValueError, match=f"^{error}$"):
        parse_deployment_package(document)


def test_package_json_rejects_duplicate_keys() -> None:
    with pytest.raises(ValueError):
        decode_deployment_package(b'{"schema":"one","schema":"two"}')


@pytest.mark.parametrize("paths", (
    ("Foo", "foo/bar"), ("DEPLOY/package.json",), ("DEPLOY/package.json/child",),
    ("deploy/PACKAGE.JSON/child",), ("a?.txt",), ("con",),
))
def test_windows_package_rejects_casefold_parent_and_reserved_aliases(paths: tuple[str, ...]) -> None:
    document = package_document()
    document["platform"]["os"] = "windows"
    for path in paths:
        document["files"].append({**document["files"][0], "path": path})
    document["files"].sort(key=lambda item: item["path"])
    with pytest.raises(ValueError, match="package_windows_path_invalid"):
        parse_deployment_package(document)


def test_installation_layout_preserves_runtime_meaning_with_unicode_and_spaces(tmp_path: Path) -> None:
    layout = InstallationLayout(tmp_path / "部署 根", "生产 一")
    values = layout.profile_paths()
    assert Path(values["DEPLOYMENT_ROOT"]).parent == Path(values["AI_INSTANCE_ROOT"]).parent
    assert values["AI_INSTANCE_ROOT"] == str(layout.runtime)
    assert values["DEPLOY_SECRET_ROOT"] == str(layout.configuration / "secrets")
    assert layout.deployment.exports == layout.deployment.evidence / "exports"
    assert layout.exports == layout.deployment.exports
    assert not layout.runtime.is_relative_to(layout.deployment.root)
    assert not layout.deployment.root.exists()


@pytest.fixture
def package_tree(tmp_path: Path) -> tuple[Path, DeploymentPackage]:
    """落盘静态合同样本，只验证成员与归档，不把测试文本当作可运行工具。"""

    root = tmp_path / "安装 介质"
    package = parse_deployment_package(package_document())
    for item in package.files:
        path = root / item.path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(item.path.encode())
        path.chmod(0o755 if item.executable else 0o644)
    (root / "deploy/package.json").write_bytes(package.canonical_bytes())
    return root, package


def test_package_verification_and_archive_keep_complete_content_identity(
    package_tree: tuple[Path, DeploymentPackage], tmp_path: Path,
) -> None:
    root, package = package_tree
    assert verify_package(root, expected_description_sha256=package.description_digest) == package
    archives = [tmp_path / name for name in ("first.tar.gz", "second.tar.gz")]
    for path in archives:
        _write_archive(root, package, path)
    assert archives[0].read_bytes() == archives[1].read_bytes()
    with tarfile.open(archives[0]) as archive:
        assert tuple(archive.getnames()) == ("deploy/package.json", *(item.path for item in package.files))
        copied = []
        for member in archive:
            assert member.isfile()
            content = archive.extractfile(member)
            assert content is not None
            with content:
                copied.append((member.name, hashlib.sha256(content.read()).hexdigest()))
    assert deployment_file_tree_digest(sorted(copied)) == package_snapshot_digest(package)
    assert package_snapshot_digest(package) not in {package.payload_digest, package.source["tree_digest"]}


@pytest.mark.parametrize("mutation", (
    "extra", "missing", "content",
    pytest.param("mode", marks=pytest.mark.skipif(os.name != "posix", reason="执行位检查使用 POSIX 模式语义")),
    "symlink", "description",
))
def test_package_directory_verification_rejects_drift(
    package_tree: tuple[Path, DeploymentPackage], mutation: str, symlink_path: Callable[[Path, Path], None],
) -> None:
    root, package = package_tree
    member = root / package.management.uv
    if mutation == "extra":
        (root / "extra.txt").write_bytes(b"unexpected")
    elif mutation == "missing":
        member.unlink()
    elif mutation == "content":
        member.write_bytes(b"changed")
    elif mutation == "mode":
        member.chmod(0o644)
    elif mutation == "symlink":
        member.unlink()
        symlink_path(member, root / package.management.python)
    else:
        (root / "deploy/package.json").write_bytes(package.canonical_bytes() + b"\n")
    with pytest.raises(ValueError, match="package_"):
        verify_package(root)


@pytest.mark.parametrize("mutation", (None, "named_tag", "layer_content"))
def test_image_archive_cannot_overwrite_named_references(tmp_path: Path, mutation: str | None) -> None:
    layer = b"layer-content"
    config = json.dumps({"architecture": "amd64", "os": "linux", "rootfs": {
        "type": "layers", "diff_ids": ["sha256:" + hashlib.sha256(layer).hexdigest()],
    }}).encode()
    digest = hashlib.sha256(config).hexdigest()
    archive_path = tmp_path / "image.tar"
    layer_path = "a" * 64 + "/layer.tar"
    members = {
        f"{digest}.json": config,
        layer_path: b"X" + layer[1:] if mutation == "layer_content" else layer,
        "manifest.json": json.dumps([{
            "Config": f"{digest}.json", "Layers": [layer_path],
            "RepoTags": ["unrelated-instance:active"] if mutation == "named_tag" else None,
        }]).encode(),
    }
    with tarfile.open(archive_path, "w") as archive:
        for name, content in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
    if mutation is not None:
        reason = "layer_identity_mismatch" if mutation == "layer_content" else "identity_mismatch"
        with pytest.raises(ValueError, match="package_image_archive_" + reason):
            verify_image_archive(archive_path, f"sha256:{digest}")
    else:
        verify_image_archive(archive_path, f"sha256:{digest}")
        with pytest.raises(ValueError, match="package_image_archive_identity_mismatch"):
            verify_image_archive(archive_path, "sha256:" + "a" * 64)


@pytest.mark.parametrize("mutation", (
    None, "gzip", "extra_blob", "descriptor", "descriptor_type", "metadata", "trailing", "expanded",
))
def test_image_archive_closes_oci_members_and_bounded_layer_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mutation: str | None,
) -> None:
    members, image_id = image_archive_members(compressed=mutation in {"gzip", "expanded"})
    if mutation == "extra_blob":
        extra = b"synthetic-private-host-canary"
        members["blobs/sha256/" + hashlib.sha256(extra).hexdigest()] = extra
    elif mutation in {"descriptor", "descriptor_type", "metadata"}:
        index = json.loads(members["index.json"])
        if mutation == "descriptor":
            index["manifests"][0]["size"] += 1
        elif mutation == "descriptor_type":
            index["manifests"][0]["mediaType"] = []
        else:
            index["host"] = "synthetic-private-host-canary"
        members["index.json"] = json.dumps(index).encode()
    archive_path = tmp_path / "oci-image.tar"
    with tarfile.open(archive_path, "w") as archive:
        for name, raw in sorted(members.items()):
            info = tarfile.TarInfo(name)
            info.size = len(raw)
            archive.addfile(info, io.BytesIO(raw))
    if mutation == "trailing":
        with archive_path.open("ab") as stream:
            stream.write(b"synthetic-private-host-canary")
    elif mutation == "expanded":
        monkeypatch.setattr("scripts.common.deployment_package._MAX_MEMBER_BYTES", archive_path.stat().st_size)
    if mutation in {None, "gzip"}:
        verify_image_archive(archive_path, image_id)
    else:
        with pytest.raises(ValueError, match="package_image_archive_"):
            verify_image_archive(archive_path, image_id)


@pytest.mark.parametrize("mutation", (
    None, "gzip", "missing", "layer", "config", "named_tag", "descriptor", "descriptor_type",
))
def test_docker_export_projects_only_verified_image_closure(tmp_path: Path, mutation: str | None) -> None:
    """Docker 附属旧配置不进入包，配置和层的缺失、篡改、命名标签仍无法通过。"""
    members, image_id = image_archive_members(compressed=mutation == "gzip")
    manifest = json.loads(members["manifest.json"])
    configuration = json.loads(members[manifest[0]["Config"]])
    index = json.loads(members["index.json"])
    oci = json.loads(members["blobs/sha256/" + index["manifests"][0]["digest"][7:]])
    diff_id = configuration["rootfs"]["diff_ids"][0]
    sources = {diff_id: dict(oci["layers"][0])}
    extra = b'{"legacy_config":"private-host-canary"}'
    extra_path = "blobs/sha256/" + hashlib.sha256(extra).hexdigest()
    members[extra_path] = extra
    if mutation == "missing":
        del members[manifest[0]["Layers"][0]]
    elif mutation == "layer":
        path = manifest[0]["Layers"][0]
        members[path] = b"X" + members[path][1:]
    elif mutation == "config":
        members[manifest[0]["Config"]] = b'{}'
    elif mutation == "named_tag":
        manifest[0]["RepoTags"] = ["unrelated-instance:active"]
    elif mutation in {"descriptor", "descriptor_type"}:
        if mutation == "descriptor":
            index["manifests"][0]["size"] += 1
        else:
            index["manifests"][0]["mediaType"] = []
        members["index.json"] = json.dumps(index).encode()
    manifest[0]["LayerSources"] = sources
    members["manifest.json"] = json.dumps(manifest).encode()
    archive_path = tmp_path / "docker-image.tar"
    with tarfile.open(archive_path, "w") as archive:
        for name, raw in sorted(members.items()):
            info = tarfile.TarInfo(name)
            info.size = len(raw)
            archive.addfile(info, io.BytesIO(raw))
    if mutation in (None, "gzip"):
        with pytest.raises(ValueError, match="package_image_archive_"):
            verify_image_archive(archive_path, image_id)
        output = tmp_path / "canonical.tar"
        _canonicalize_docker_export(archive_path, output, image_id)
        verify_image_archive(output, image_id)
        with tarfile.open(output) as archive:
            assert extra_path not in archive.getnames()
            stream = archive.extractfile("manifest.json")
            assert stream is not None
            with stream:
                assert "LayerSources" not in json.load(stream)[0]
    else:
        with pytest.raises(ValueError, match="package_image_archive_"):
            _canonicalize_docker_export(archive_path, tmp_path / "canonical.tar", image_id)


@pytest.mark.skipif(os.name != "posix", reason="验证 POSIX umask 与归档成员权限")
def test_generated_resource_requirements_ignore_restrictive_umask(tmp_path: Path) -> None:
    """私有构建暂存可以使用 077，公开包成员仍按合同生成 0644。"""
    from scripts.assets.planning import plan_groups

    groups = plan_groups(REPOSITORY_ROOT, platform="linux/amd64", modules=("knowledge-base/clamav-signatures",))
    previous = os.umask(0o077)
    try:
        resources = _resource_requirements(tmp_path, groups, {})
    finally:
        os.umask(previous)
    assert resources
    for resource in resources:
        assert (tmp_path / resource["requirements"]).stat().st_mode & 0o777 == 0o644


def test_package_output_rejects_directory_alias_into_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, symlink_path: Callable[[Path, Path], None],
) -> None:
    monkeypatch.setattr("scripts.assets.runtime.host_target", lambda: "linux/amd64")
    source = tmp_path / "source"
    source.mkdir()
    alias = tmp_path / "output-alias"
    symlink_path(alias, source)
    with pytest.raises(ValueError, match="package_output_invalid"):
        build_package(source_root=source, asset_root=tmp_path, output=alias / "package.tar.gz",
                      platform="linux/amd64", modules=(), runtime_mode="management", runner=cast(Any, object()))
    assert list(source.iterdir()) == []


def test_image_inputs_are_validated_before_source_or_docker_access(tmp_path: Path) -> None:
    """未知 JSON 形态、角色和可变镜像引用均在任何发行副作用前拒绝。"""

    images = {spec.role: {"reference": "registry.example/project@sha256:" + "a" * 64,
                          "image_id": "sha256:" + "b" * 64} for spec in DEPLOYMENT_IMAGE_SPECS}
    normalized = _image_inputs(images, "container")
    assert all(item["archive"] == f"images/{role}.tar" for role, item in normalized.items())
    assert all(set(item) == {"reference", "image_id"} for item in images.values())
    invalid: list[object] = [[], {}, {**images, "unknown": {}},
                             {role: {**item, "image_id": 1} for role, item in images.items()},
                             {role: {**item, "reference": "registry.example/project:latest"}
                              for role, item in images.items()}]
    for value in invalid:
        with pytest.raises(ValueError, match="package_image_"):
            build_package(source_root=tmp_path / "absent", asset_root=tmp_path,
                          output=tmp_path / "new.tar.gz", platform="linux/amd64", modules=(),
                          runtime_mode="container", runner=cast(Any, object()), images=value)
    assert list(tmp_path.iterdir()) == []


def test_package_cli_help_uses_only_source_and_standard_library() -> None:
    """模块入口不依赖已安装项目、site-packages 或继承的 Python 搜索路径。"""

    completed = subprocess.run(
        [sys.executable, "-B", "-E", "-S", "-m", "scripts.release.standard_package", "--help"],
        cwd=REPOSITORY_ROOT, capture_output=True, text=True, encoding="utf-8", timeout=10, check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert "--runtime-mode" in completed.stdout and not completed.stderr


@pytest.mark.parametrize("phase", ["platform", "build", "archive"])
def test_package_cli_reports_input_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], phase: str,
) -> None:
    def fail(*_args: object, **_kwargs: object) -> None:
        if phase == "archive":
            source = tmp_path / "invalid.tar"
            source.write_bytes(b"not a tar")
            _canonicalize_docker_export(source, tmp_path / "canonical.tar", "sha256:" + "a" * 64)
            return
        raise AssetPreparationError("asset_group_not_ready:toolchain/python")

    monkeypatch.setattr("scripts.assets.runtime.host_target", lambda: "linux/amd64")
    target = ("scripts.assets.runtime.host_target" if phase == "platform"
              else "scripts.release.standard_package.build_package")
    monkeypatch.setattr(target, fail)
    with pytest.raises(SystemExit) as error:
        package_main(["--asset-root", str(tmp_path), "--output", str(tmp_path / "package.tar.gz")])
    assert error.value.code == 2
    reason = "truncated header" if phase == "archive" else "asset_group_not_ready:toolchain/python"
    assert capsys.readouterr().err.endswith(f"error: {reason}\n")


@pytest.mark.platform_linux
@pytest.mark.skipif(sys.platform != "linux", reason="包构建和来源复核均要求真实 Linux 宿主")
@pytest.mark.parametrize("operation", ["build", "verify"])
def test_package_planning_consumes_the_locked_parser(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str,
) -> None:
    """真实用途规划读取选中原件的解析器；无需制备完整工具和镜像。"""

    from deploy.control_plane import planning as deployment_planning
    from scripts.assets import planning
    from scripts.release import standard_package

    wheel = io.BytesIO()
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("packaging/__init__.py", "")
        archive.writestr("packaging/utils.py", "def parse_wheel_filename(value):\n"
                          "    raise RuntimeError('locked parser fixture reached')\n")
    raw = wheel.getvalue()
    group = AssetGroup.from_inputs("linux/amd64", "toolchain/packaging", (
        AssetFile("packaging-1.0-py3-none-any.whl", hashlib.sha256(raw).hexdigest(), maximum_bytes=len(raw)),
    ), ())
    asset = tmp_path / group.relative_root / group.files[0].relative_path
    asset.parent.mkdir(parents=True)
    asset.write_bytes(raw)
    monkeypatch.setattr(planning, "_packaging_group", lambda *_args: group)
    monkeypatch.setattr("scripts.assets.runtime.host_target", lambda: "linux/amd64")
    monkeypatch.setattr(deployment_planning, "clean_source_git_identity", lambda *_args:
                        deployment_planning.CleanSourceGitIdentity("a" * 40, "2026-11-08T00:00:00Z"))
    monkeypatch.setattr(deployment_planning, "_git", lambda *_args: CompletedCommand((), 0, "", ""))
    with pytest.raises(RuntimeError, match="^locked parser fixture reached$"):
        if operation == "build":
            build_package(source_root=REPOSITORY_ROOT, asset_root=tmp_path, output=tmp_path / "package.tar.gz",
                          platform="linux/amd64", modules=("backend/runtime",), runtime_mode="management",
                          runner=cast(Any, object()))
        else:
            monkeypatch.setattr(standard_package, "_prepare_native_tools", lambda *_args: {})
            package = replace(parse_deployment_package(package_document()), modules=("backend/runtime",))
            standard_package.verify_package_sources(
                (package,), source_root=REPOSITORY_ROOT, asset_root=tmp_path, runner=cast(Any, object()),
            )


def test_embedded_tools_do_not_hide_external_resource_requirements() -> None:
    """内嵌工具不要求再次交付原归档，其他选中资源仍保留原组字段与成员身份。"""

    from scripts.assets.planning import plan_groups

    modules = ("toolchain/python", "toolchain/uv", "knowledge-base/models", "knowledge-base/clamav-signatures")
    groups = plan_groups(Path(__file__).resolve().parents[3], platform="linux/amd64", modules=modules)
    embedded = {"python": "management/python", "uv": "management/uv"}
    inputs = _resource_inputs(groups, embedded)
    resources = tuple(resource for resource, _raw in inputs)
    external = groups[2:]
    assert {group.platform for group in external} == {"shared/noarch"}
    assert {group.module for group in external}.isdisjoint(modules)
    assert [item["module"] for item in resources] == [group.module for group in external]
    members = []
    for (resource, raw), group in zip(inputs, external, strict=True):
        requirements = resource["requirements"]
        assert json.loads(raw) == json.loads(json.dumps(asdict(group)))
        members.append(PackageFile(requirements, hashlib.sha256(raw).hexdigest(), len(raw), False))
    assert _resource_inputs(groups[:2], embedded) == ()
    package = parse_deployment_package(package_document())
    package = replace(package, modules=modules,
                      files=tuple(sorted((*package.files, *members), key=lambda item: item.path)), resources=resources)
    assert parse_deployment_package(package.document()) == package
    for key, value in (("platform", "windows/amd64"), ("requirements", package.management.python)):
        document = package.document()
        document["resources"] = [{**resources[0], key: value}]
        with pytest.raises(ValueError, match="package_resource_"):
            parse_deployment_package(document)


@pytest.mark.skipif(sys.platform != "linux", reason="包启动器使用 Linux /bin/sh 执行边界")
def test_package_launcher_preserves_long_unicode_paths_and_arguments(tmp_path: Path) -> None:
    """只验证 shell 适配；解释器链接是测试样本，不充当官方工具归档或发行物。"""

    root = tmp_path / ("部署 根" * 15) / ("目录 " * 15)
    python = root / "management" / "python '$(false)"
    python.parent.mkdir(parents=True)
    python.symlink_to(Path(sys.executable).resolve())
    assert len(str(python).encode("utf-8")) > 255
    entry = root / "deploy" / "deploy.py"
    entry.parent.mkdir()
    entry.write_text("import json,sys\nprint(json.dumps([sys.flags.isolated,sys.flags.no_site,"
                     "sys.flags.dont_write_bytecode,sys.argv[1:]]))\n", encoding="utf-8")
    launcher = root / "lyfk"
    launcher.write_bytes(_linux_launcher(python.relative_to(root).as_posix()))
    launcher.chmod(0o755)
    arguments = ["参数 A", "$literal", "--choice=空 值"]
    completed = subprocess.run((str(launcher), *arguments), env={"PATH": ""}, cwd=tmp_path,
                               capture_output=True, text=True, timeout=10, check=True)
    assert json.loads(completed.stdout) == [1, 1, 1, [OPERATOR_ENTRY_ARGUMENT, *arguments]]
    assert not completed.stderr
    entry.unlink()
    entry.symlink_to(Path(__file__).resolve().parents[3] / "deploy/deploy.py")
    route = subprocess.run((str(launcher), "package", "prepare", "--help"), env={"PATH": ""}, cwd=tmp_path,
                           capture_output=True, text=True, timeout=10, check=False)
    assert route.returncode == 0, route.stderr
    assert "--package-root" in route.stdout


def test_package_failed_publication_keeps_concurrent_description(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive, description = tmp_path / "archive", tmp_path / "description"
    archive.write_bytes(b"archive")
    description.write_bytes(b"description")
    output, descriptor_output = tmp_path / "package.tar.gz", tmp_path / "package.json"
    original_link = os.link

    def publish(source: Any, destination: Any, **kwargs: Any) -> None:
        if source == archive:
            descriptor_output.unlink()
            descriptor_output.write_bytes(b"concurrent publication")
            raise FileExistsError("archive occupied")
        original_link(source, destination, **kwargs)

    monkeypatch.setattr(os, "link", publish)
    with pytest.raises(FileExistsError, match="archive occupied"):
        _publish_package(archive, description, output, descriptor_output)
    assert descriptor_output.read_bytes() == b"concurrent publication"
    assert not output.exists()


def test_plan_input_contract_preserves_original_git_and_package_snapshot_separately() -> None:
    source = {"schema": PLAN_SCHEMA, "source": {"tree_digest": "a" * 64}, "build": {"builder": {}}}
    assert plan_package_input(source) is None
    assert plan_snapshot_digest(source) == "a" * 64
    package: dict[str, Any] = {
        "schema": PACKAGE_PLAN_SCHEMA, "source": source["source"],
        "package": {"description_sha256": "b" * 64, "payload_digest": "c" * 64, "snapshot_digest": "d" * 64},
        "build": {"prebuilt": {
            spec.role: {"reference": "registry.example:5000/project@sha256:" + "e" * 64,
                        "image_id": "sha256:" + "f" * 64, "archive": f"images/{spec.role}.tar"}
            for spec in DEPLOYMENT_IMAGE_SPECS
        }},
    }
    assert plan_package_input(package) == package["package"]
    assert plan_snapshot_digest(package) == "d" * 64
    assert package["source"] == source["source"]
    for invalid in (
        {**package, "schema": PLAN_SCHEMA}, {**package, "schema": "lyraflockDeploymentPlan/v999"},
        {**package, "package": {"description_sha256": "b" * 64}},
        {**package, "build": {"builder": {}, **package["build"]}},
    ):
        with pytest.raises(DeploymentControlError) as failure:
            plan_package_input(invalid)
        assert failure.value.diagnostics[0].code == "PLAN_PACKAGE_INPUT_INVALID"
