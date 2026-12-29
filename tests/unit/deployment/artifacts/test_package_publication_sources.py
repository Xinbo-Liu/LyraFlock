"""以真实小型 Git 检出、原锁归档和标准包验证来源；不执行合成工具或发布远端内容。"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
from collections.abc import Iterator, Mapping
from dataclasses import replace
from pathlib import Path

import pytest

from agent_contracts.deployment.package import DeploymentPackage, PackageFile, decode_deployment_package
from deploy import bounded_subprocess, cli_handlers
from deploy import deploy as deploy_cli
from deploy.control_plane.local_io import SubprocessCommandRunner
from deploy.control_plane.planning import load_release_runtime_policy
from scripts.assets.planning import plan_groups
from scripts.assets.publication import freeze_product_artifacts
from scripts.common.generated_documents import DATABASE_DESCRIPTION_INDEX_PATH, DATABASE_DESCRIPTION_REFERENCE_PATHS
from scripts.common.python_layout import repository_layout_declarations
from scripts.operations.edge_security.runtime import host_control_environment
from scripts.release.standard_package import (
    _required_source_inputs,
    _source_members,
    _write_archive,
    build_package,
    verify_package_sources,
)
from tests.repository_test_support import REPOSITORY_ROOT

_PACKAGE_MODULES = ("toolchain/python", "toolchain/uv", "toolchain/oras")

_SITE_INPUTS = (
    "tests/private-example.json", "deploy/evidence/server.json", "deploy/resolved.env",
    "scripts/release/support.zip", "scripts/release/server.md", "src/app/policies/server.json",
    "docs/frontend/server.png", "docs/module_design/private.md", "src/business_workbench/notes.md",
)
_OPERATOR_MANUAL_REFERENCES = {
    "README.md": (
        "docs/frontend/workbench.png", "docs/getting_started.md",
        "deploy/workbench_host/README.md#安装与日常使用", "docs/development/first_change.md",
        "src/business_workbench/interaction.md#控件与输入区", "docs/README.md", "THIRD_PARTY_NOTICES.md",
    ),
    "docs/getting_started.md": (
        "frontend/citation.png",
        "governance/model_configuration.md#在工作台注册模型",
        "../src/business_workbench/interaction.md#消息附件",
    ),
    "deploy/workbench_host/README.md": ("installation_inputs.md",),
    "THIRD_PARTY_NOTICES.md": ("frontend/package-lock.json", "uv.lock"),
    "docs/development/first_change.md": ("../frontend/workbench.md#文字与阅读密度", "changes.md"),
    "docs/README.md": ("architecture/decisions.md", "module_design/identity.md", "database_design/overview.md"),
    "docs/knowledge_base/README.md": ("contract/README.md", "contract/SHA256SUMS.txt"),
    "deploy/README.md": ("docker-compose.yml", "Caddyfile", "../docs/plugins/mcp-operations.md"),
    "deploy/OPERATIONS.md": (
        "../scripts/README.md#标准包的资源查询与补充",
        "../docs/governance/operator_cli/command-reference.md",
        "../docs/governance/configuration_reference.md", "GOVERNANCE.md#实例归属",
        "edge_security/README.md", "APPLICATION_POSTGRES.md",
        "../docs/governance/model_configuration.md", "../scripts/postgres_backup/README.md",
        "../docs/governance/credential_rotation.md",
    ),
    "deploy/edge_security/README.md": ("CLIENT_TLS.md",),
    "docs/governance/configuration_reference.md": (
        "storage_generation_operations.md", "readiness_and_errors.md", "residual_risks.md",
    ),
    "docs/governance/readiness_and_errors.md": ("message_execution_recovery.md#消息交接与任务执行",),
    "docs/governance/storage_generation_operations.md": (
        "../../scripts/operations/storage_generation/README.md", "postgres_operations.md",
    ),
    "scripts/operations/storage_generation/README.md": ("../../../deploy/README.md",),
    "docs/plugins/mcp-operations.md": (
        "../../deploy/OPERATIONS.md#schema-与凭据维护边界",
        "../../deploy/OPERATIONS.md#可执行文件信任链",
        "../../src/app/schemas/mcp_configuration.py",
    ),
}


def _fixture_git(source: Path, *arguments: str) -> bytes:
    """对样本仓库执行 Git，配置和工作树由样本自身确定。"""
    environment = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    environment.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    return subprocess.run(
        ("git", "-C", str(source), *arguments), env=environment, capture_output=True, check=True,
    ).stdout


@pytest.fixture(scope="module")
def package_source_checkout(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """构造已登记输入与私有样本共存的 Git 检出，并准备两份可校验的工具原件。"""
    root = tmp_path_factory.mktemp("package-origins")
    source, assets = root / "source", root / "assets"
    source.mkdir()
    repository = REPOSITORY_ROOT
    declarations = repository_layout_declarations(repository / "pyproject.toml", repository_root=repository)
    groups = plan_groups(repository, platform="linux/amd64", modules=_PACKAGE_MODULES)
    required = _required_source_inputs(repository, declarations, groups)
    required.add("deploy/deploy.py")
    for document, references in _OPERATOR_MANUAL_REFERENCES.items():
        required.add(document)
        for reference in references:
            target = (repository / document).parent / reference.split("#", 1)[0]
            required.add(target.resolve().relative_to(repository).as_posix())
    for relative in required:
        destination = source / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(repository / relative, destination)
    for relative in _SITE_INPUTS:
        destination = source / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(b'{"host":"private-fixture-not-a-product"}')
    lock_path = source / "release/supply-chain.lock.json"
    lock = json.loads(lock_path.read_text())
    originals = {}
    for tool in ("python", "uv"):
        record = lock["tool_archives"][tool]["platforms"]["linux/amd64"]
        stem = record["filename"].removesuffix(".tar.gz")
        members = {"python/bin/python": b"static python fixture", "python/lib/stdlib.py": b"# static library\n"}
        if tool == "uv":
            members = {f"{stem}/uv": b"static uv fixture", f"{stem}/uvx": b"static uvx fixture"}
        content = io.BytesIO()
        with tarfile.open(fileobj=content, mode="w:gz") as archive:
            for name, raw in sorted(members.items()):
                header = tarfile.TarInfo(name)
                header.size, header.mode = len(raw), 0o644
                archive.addfile(header, io.BytesIO(raw))
        raw = content.getvalue()
        record["sha256"], record["size"] = hashlib.sha256(raw).hexdigest(), len(raw)
        record["url"] = f"https://fixture.invalid/{record['filename']}"
        originals[tool] = raw
    lock_path.write_text(json.dumps(lock), encoding="utf-8")
    for group in plan_groups(source, platform="linux/amd64", modules=("toolchain/python", "toolchain/uv")):
        target = assets / group.relative_root / group.files[0].relative_path
        target.parent.mkdir(parents=True)
        target.write_bytes(originals[group.module.removeprefix("toolchain/")])
    for arguments in (("init", "-q"), ("add", "."),
                      ("-c", "user.name=Package Fixture", "-c", "user.email=fixture@example.invalid",
                       "commit", "-qm", "Package source fixture", "--no-gpg-sign")):
        _fixture_git(source, *arguments)
    return source, assets


def test_package_source_selection_requires_official_deployment_files(
    package_source_checkout: tuple[Path, Path],
) -> None:
    """来源选择可在各平台核验，遗漏任一安装阶段文件时应报告实际缺项。"""
    source, _assets = package_source_checkout
    tracked = _fixture_git(source, "ls-files", "-z").decode().split("\0")[:-1]
    groups = plan_groups(source, platform="linux/amd64", modules=_PACKAGE_MODULES)
    members = _source_members(source, tracked, groups)
    entry_files = {"deploy/docker-compose.yml", "deploy/Caddyfile"}
    assert entry_files.issubset(members)
    assert not set(_SITE_INPUTS).intersection(members)
    for missing in entry_files:
        with pytest.raises(ValueError) as failure:
            _source_members(source, [path for path in tracked if path != missing], groups)
        assert str(failure.value) == f"package_source_input_missing: {missing}"


@pytest.fixture(scope="module")
def package_source_fixture(
    package_source_checkout: tuple[Path, Path],
) -> Iterator[tuple[Path, Path, Path, DeploymentPackage]]:
    """以 Linux 原生归档验证交付清单及其随版工具。"""
    if sys.platform != "linux":
        pytest.skip("标准包原生归档入口限定 Linux amd64")
    source, assets = package_source_checkout
    git = shutil.which("git")
    assert git is not None

    def resolve_source_git(_environment: Mapping[str, str], executable: str) -> Path:
        """来源断言执行真实 Git；宿主 root 所有权由控制命令边界用例负责。"""
        assert executable == "git"
        return Path(git)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(bounded_subprocess, "resolve_host_control_executable", resolve_source_git)
        policy = load_release_runtime_policy(source).policy
        runner = SubprocessCommandRunner(control_environment=host_control_environment(policy.systemd.control_path))
        archive_path = source.parent / "sample.tar.gz"
        build_package(source_root=source, asset_root=assets, output=archive_path, platform="linux/amd64",
                      modules=("toolchain/oras",), runtime_mode="management", runner=runner)
        package = decode_deployment_package(archive_path.with_name("sample.json").read_bytes())
        yield source, assets, archive_path, package


def test_package_selects_runtime_inputs_and_keeps_the_tool_catalog_readable(
    package_source_fixture: tuple[Path, Path, Path, DeploymentPackage], tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """排除已跟踪现场材料；包内工具目录和操作手册引用可独立读取。"""
    source, _assets, archive, package = package_source_fixture
    members = {member.path for member in package.files}
    assert (members.intersection(_SITE_INPUTS), "contracts/tools/model_catalog.json" in members) == (set(), True)
    baseline = "src/knowledge_base/adapters/postgres/baseline/"
    manifest = json.loads((source / baseline / "manifest.json").read_bytes())
    assert {baseline + name for name in ("manifest.json", *manifest["parts"])} <= members
    assert {DATABASE_DESCRIPTION_INDEX_PATH.as_posix(),
            *(path.as_posix() for path in DATABASE_DESCRIPTION_REFERENCE_PATHS)} <= members
    assert {
        "deploy/OPERATIONS.md", "release/README.md", "PACKAGE.md",
        "src/app/policies/material_readiness_policy.json", "src/app/infrastructure/postgres/descriptions.json",
        "src/app/infrastructure/conversation_store/descriptions.json",
        "src/knowledge_base/adapters/postgres/descriptions.json",
        "src/knowledge_base/adapters/postgres/description_catalog.sql",
        "src/knowledge_base/adapters/qdrant/descriptions.json",
    } <= members
    with tarfile.open(archive) as contents:
        contents.extractall(tmp_path, filter="data")
    for document, references in _OPERATOR_MANUAL_REFERENCES.items():
        manual = tmp_path / document
        content = manual.read_text(encoding="utf-8")
        for reference in references:
            assert f"]({reference})" in content
            target = (manual.parent / reference.split("#", 1)[0]).resolve()
            assert target.read_bytes() == (source / target.relative_to(tmp_path)).read_bytes()
    monkeypatch.setattr(cli_handlers, "REPOSITORY_ROOT", tmp_path)
    assert deploy_cli.main(("tools-list",)) == 0
    catalog = json.loads(capsys.readouterr().out)
    assert catalog == json.loads((tmp_path / "contracts/tools/model_catalog.json").read_bytes())


def test_publication_freezes_checked_archive_and_description(
    package_source_fixture: tuple[Path, Path, Path, DeploymentPackage],
) -> None:
    source, assets, archive, package = package_source_fixture
    frozen = freeze_product_artifacts(
        (archive,), source=package.source["commit"], release_version=package.release_version,
        source_root=source, asset_root=assets,
    )
    assert frozen.packages == (package,)
    assert {item["kind"] for item in frozen.records} == {"runtime-package", "package-description"}


@pytest.mark.parametrize("mutation", ("extra", "source", "native", "launcher", "requirement", "image_role"))
def test_publication_closes_each_member_to_original_source_facts(
    package_source_fixture: tuple[Path, Path, Path, DeploymentPackage], tmp_path: Path, mutation: str,
) -> None:
    """逐项核对 Git 与锁定工具来源，同时从发布入口拒绝内容和描述自洽的错误源码包。"""
    source, assets, original, package = package_source_fixture
    changed = {
        "extra": "site/host-configuration.json", "source": package.management.entry,
        "native": package.management.python, "launcher": "lyfk",
        "requirement": package.resources[0]["requirements"], "image_role": "images/unknown.tar",
    }[mutation]
    raw = b'{"private-host":"synthetic-canary"}'
    member = PackageFile(changed, hashlib.sha256(raw).hexdigest(), len(raw), mutation in {"native", "launcher"})
    package = replace(package, files=tuple(sorted((
        *(item for item in package.files if item.path != changed), member,
    ), key=lambda item: item.path)))
    if mutation == "image_role":
        package = replace(package, platform={**package.platform, "runtime_mode": "container"}, images={
            "unknown": {"archive": changed, "reference": "example.invalid/image@sha256:" + "a" * 64,
                        "image_id": "sha256:" + "b" * 64},
        })
    if mutation != "source":
        reason = "package_image_roles_incomplete" if mutation == "image_role" else "package_origin_members_mismatch"
        with pytest.raises(ValueError, match=reason):
            verify_package_sources((package,), source_root=source, asset_root=assets)
        return

    payload = tmp_path / "payload"
    with tarfile.open(original) as contents:
        contents.extractall(payload, filter="data")
    (payload / changed).write_bytes(raw)
    (payload / changed).chmod(0o644)
    description = package.canonical_bytes()
    (payload / "deploy/package.json").write_bytes(description)
    archive = tmp_path / "runtime.tar.gz"
    _write_archive(payload, package, archive)
    archive.with_name("runtime.json").write_bytes(description)
    with pytest.raises(ValueError, match="package_origin_members_mismatch"):
        freeze_product_artifacts(
            (archive,), source=package.source["commit"], release_version=package.release_version,
            source_root=source, asset_root=assets,
        )
