"""标准包资产命令的真实入口、离线续作与缺件传输；不执行合成工具或访问远端。"""

from __future__ import annotations

import hashlib
import io
import json
import os
import runpy
import shutil
import subprocess
import sys
import tarfile
import zipfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from agent_contracts.deployment.package import DeploymentPackage
from scripts.assets import __main__ as cli
from scripts.assets import distribution, locked_inputs, package_inputs, project_images
from scripts.assets.locked_inputs import read_catalog, regular_digest
from scripts.assets.planning import plan_tool_group
from scripts.assets.runtime import host_target
from scripts.common.stable_file_input import consume_stable_regular_file
from tests.repository_test_support import REPOSITORY_ROOT
from tests.unit.deployment.artifacts.asset_test_support import (
    _dataset_source,
    _file_group,
    _index,
    _json,
    _lock_dataset_source,
    _package,
    _Registry,
    _write,
    project_package,
)


def _bind_index(document: dict[str, Any], package: DeploymentPackage) -> None:
    document.update(source_commit=package.source["commit"], release_version=package.release_version)
    document["artifacts"][0].update(sha256=package.description_digest, size_bytes=len(package.canonical_bytes()))
    document["artifacts"][1].update(description_sha256=package.description_digest,
                                   platform=dict(package.platform), modules=list(package.modules))


@pytest.mark.parametrize("origin", ("media", "published", "published_metadata_drift"))
def test_package_prepare_retains_index_and_resumes_without_source_or_host_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], origin: str,
) -> None:
    root, media, assets = tmp_path / "installed-release", tmp_path / "media", tmp_path / "assets"
    package, group, members, document, _layer = project_package(root)
    index = media / "index.json"
    _write(media, "index.json", _json(document))
    arguments = ["--package-root", str(root), "--asset-root", str(assets)]

    def unavailable(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("包的只读观察及本地导入不需要宿主平台、Git、规划器或凭据")

    for name in ("host_target", "plan_groups"):
        monkeypatch.setattr(cli, name, unavailable)
    for name in ("source_identity", "repository_identity", "selected_release", "credential"):
        monkeypatch.setattr(distribution, name, unavailable)
    monkeypatch.setattr(project_images, "verify_project_context", unavailable)
    assert cli.main(["status", *arguments, "--index", str(index)]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["groups"][0]["assets"][0]["status"] == "metadata_missing"
    assert not assets.exists()
    verified_layers: list[Path] = []
    if origin == "media":
        for relative, raw in members.items():
            _write(media / "group", relative, raw)
        extra = ["--source-group", f"{group.module}={media / 'group'}"]
    else:
        registry = _Registry(group, members)
        digest = document["groups"][0]["artifact"].rpartition(":")[2]
        registry.manifest_bytes = members[f"blobs/sha256/{digest}"]
        assert registry.reference == document["groups"][0]["artifact"]

        def network(preparation: cli.Preparation) -> tuple[dict[str, Any], distribution.Oras]:
            assert preparation.index == document
            return document, registry

        monkeypatch.setattr(cli.Preparation, "network", network)
        extra = ["--online"]
        original = regular_digest
        consume = consume_stable_regular_file

        def counted(path: Path, **kwargs: Any) -> Any:
            result = consume(path, **kwargs)
            if path == assets / group.relative_root / _layer:
                verified_layers.append(path)
            return result

        def changed(path: Path, **kwargs: Any) -> str:
            result = original(path, **kwargs)
            if (origin == "published_metadata_drift" and path.is_relative_to(assets / ".staging")
                    and path.name == Path(_layer).name):
                temporary_index = path.parents[2] / "index.json"
                temporary_index.write_bytes(temporary_index.read_bytes() + b"\n")
            return result

        monkeypatch.setattr(project_images, "regular_digest", changed)
        monkeypatch.setattr(locked_inputs, "consume_stable_regular_file", counted)
        if origin == "published_metadata_drift":
            assert cli.main(["prepare", *arguments, "--index", str(index), *extra]) == 1
            assert json.loads(capsys.readouterr().out)["reason"] == "project_image_metadata_changed"
            assert not (assets / group.relative_root).exists()
            return
    assert cli.main(["prepare", *arguments, "--index", str(index), *extra]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "ready"
    if origin == "published":
        assert verified_layers.count(assets / group.relative_root / _layer) == 1
    assert package_inputs.load_package_index(package, assets) == document
    shutil.rmtree(media)
    assert cli.main(["status", *arguments]) == 0
    report = json.loads(capsys.readouterr().out)
    assert {item["status"] for item in report["groups"][0]["assets"]} == {"ready"}
    assert not (root / ".git").exists()


def test_import_preserves_caller_python_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """导入资产命令时，宿主和后续子进程沿用调用方的导入路径与字节码策略。"""
    paths = tuple(sys.path)
    monkeypatch.setattr(sys, "path", list(paths))
    monkeypatch.setattr(sys, "dont_write_bytecode", False)
    monkeypatch.setattr(sys, "pycache_prefix", str(tmp_path))
    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    runpy.run_path(cli.__file__, run_name=cli.__name__)
    assert tuple(sys.path) == paths
    assert not sys.dont_write_bytecode and "PYTHONDONTWRITEBYTECODE" not in os.environ


def test_package_direct_script_uses_isolated_imports_and_keeps_status_read_only(tmp_path: Path) -> None:
    """执行随包脚本源码；解释器由测试宿主提供，不把静态 management 样本冒充官方运行时。"""
    repository = REPOSITORY_ROOT
    root, assets = tmp_path / "package", tmp_path / "absent-assets"
    for relative in ("scripts", "src/agent_contracts"):
        shutil.copytree(repository / relative, root / relative,
                        ignore=shutil.ignore_patterns("__pycache__", "node_modules"))
    group = _file_group()
    _package(root, (group,))
    environment = {**os.environ, "PATH": "", "PYTHONPATH": str(tmp_path / "unrelated")}
    for name in ("GITHUB_TOKEN", "GH_TOKEN", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT"):
        environment.pop(name, None)
    result = subprocess.run(
        [sys.executable, "-IBS", str(root / "scripts/assets/__main__.py"), "status",
         "--package-root", str(root), "--asset-root", str(assets)],
        cwd=tmp_path, env=environment, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 1, result.stderr
    report = json.loads(result.stdout)
    assert report["status"] == "incomplete"
    assert report["groups"][0]["assets"][0]["status"] == "missing"
    assert not assets.exists() and not tuple(root.rglob("__pycache__"))


@pytest.mark.parametrize("case", ("partial_manifest", "partial_payload", "partial_extra", "published_extra"))
def test_package_preparation_preserves_snapshot_target_qualification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str,
) -> None:
    """明确来源补齐不完整目标；本地或发行补件都保留最终成员资格与未知现场文件。"""

    root, originals, manifest = _dataset_source(tmp_path)
    group = _lock_dataset_source(root, originals, manifest)
    package = _package(root, (group,))
    members = {path.relative_to(originals).as_posix(): path.read_bytes()
               for path in originals.rglob("*") if path.is_file()}
    registry = _Registry(group, members)
    document = _index(group)
    _bind_index(document, package)
    document["groups"][0]["artifact"] = registry.reference
    assets, index = tmp_path / "assets", tmp_path / "index.json"
    index.write_bytes(_json(document))
    target = assets / group.relative_root
    first_payload = manifest["files"][0]["path"]
    if case == "partial_manifest":
        _write(target, first_payload, members[first_payload])
    elif case != "published_extra":
        for relative, raw in members.items():
            if relative != first_payload:
                _write(target, relative, raw)
    if case.endswith("extra"):
        _write(target, "unrelated.txt", b"unrelated retained input")

    def network(_preparation: cli.Preparation) -> tuple[dict[str, Any], distribution.Oras]:
        assert case == "published_extra", "本地来源补缺不建立网络会话"
        return document, registry

    monkeypatch.setattr(cli.Preparation, "network", network)
    origin = ["--online"] if case == "published_extra" else ["--source-group", f"{group.module}={originals}"]
    arguments = ["prepare", "--package-root", str(root), "--asset-root", str(assets), "--index", str(index), *origin]
    status = cli.main(arguments)
    report = json.loads(capsys.readouterr().out)
    if case.endswith("extra"):
        assert status == 1 and report["reason"] == "native_tree_member_invalid"
        assert (target / "unrelated.txt").read_bytes() == b"unrelated retained input"
    else:
        assert status == 0 and report["status"] == "ready"
        assert all((target / relative).read_bytes() == raw for relative, raw in members.items())
    if case == "partial_payload":
        damaged = b"X" + members[first_payload][1:]
        (target / first_payload).write_bytes(damaged)
        assert cli.main(arguments) == 1
        assert json.loads(capsys.readouterr().out)["reason"] == "hash_mismatch"
        assert (target / first_payload).read_bytes() == damaged
    if case != "published_extra":
        assert not registry.calls


@pytest.mark.parametrize("mode", (
    "package", "missing_bootstrap", "unknown_state", "wrong_tag",
))
def test_package_online_bootstraps_locked_oras_only_for_missing_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], mode: str,
) -> None:
    root, assets = tmp_path / "package", tmp_path / "assets"
    repository = REPOSITORY_ROOT
    for relative in ("scripts/assets/catalog.toml", "release/supply-chain.lock.json", "release/current.json"):
        _write(root, relative, (repository / relative).read_bytes())
    platform = host_target()
    spec = read_catalog(root)["modules"]["toolchain/oras"]
    entry = spec["entrypoints"][platform]["oras"]
    lock = json.loads((root / "release/supply-chain.lock.json").read_bytes())
    record = lock["tool_archives"]["oras"]["platforms"][platform]
    content = io.BytesIO()
    if record["filename"].endswith(".zip"):
        with zipfile.ZipFile(content, "w") as zip_archive:
            zip_archive.writestr(entry, b"static oras fixture")
    else:
        with tarfile.open(fileobj=content, mode="w:gz") as tar_archive:
            header = tarfile.TarInfo(entry)
            header.size, header.mode = len(b"static oras fixture"), 0o755
            tar_archive.addfile(header, io.BytesIO(b"static oras fixture"))
    original = content.getvalue()
    record.update(sha256=hashlib.sha256(original).hexdigest(), size=len(original))
    (root / "release/supply-chain.lock.json").write_bytes(_json(lock))
    group = _file_group()
    package = _package(root, (group,))
    bootstrap = plan_tool_group(root, platform, "toolchain/oras", spec)
    registry = _Registry(group, {"model.bin": b"model"})
    document = _index(group)
    _bind_index(document, package)
    document["groups"][0]["artifact"] = registry.reference
    if mode != "missing_bootstrap":
        document["artifacts"].append({"name": record["filename"], "kind": "bootstrap",
                                      "sha256": bootstrap.files[0].digest, "size_bytes": len(original)})
    index = tmp_path / "index.json"
    index.write_bytes(_json(document))
    calls: list[str] = []

    class GitHub(distribution.GitHub):
        def __init__(self, selected_repository: str, token: str) -> None:
            assert selected_repository == document["repository"] and token == "synthetic"

        def json(self, path: str, **_kwargs: Any) -> Any:
            calls.append(path)
            if path.startswith("/commits/"):
                return {"sha": package.source["commit"]}
            tag = f"v{package.release_version}"
            assert path == f"/releases/tags/{tag}"
            metadata = {"id": 9, "tag_name": tag, "draft": False, "prerelease": False,
                        "assets": [{"id": 8, "name": record["filename"]}]}
            if mode == "unknown_state":
                del metadata["draft"]
            elif mode == "wrong_tag":
                metadata["tag_name"] = "v0.0.0"
            return metadata

        def request(self, path: str, **kwargs: Any) -> bytes:
            calls.append(path)
            if path == "/releases/9/assets?per_page=100&page=1":
                return json.dumps([{"id": 8, "name": record["filename"], "state": "uploaded",
                                    "size": len(original), "label": bootstrap.files[0].digest}]).encode()
            assert path == "/releases/assets/8" and kwargs["binary"]
            return original

    @contextmanager
    def authenticated(binary: Path, *_args: Any, **_kwargs: Any) -> Any:
        assert binary.read_bytes() == b"static oras fixture"
        calls.append("authenticated")
        yield registry

    def credential() -> str:
        calls.append("credential")
        return "synthetic"

    monkeypatch.setattr(distribution, "GitHub", GitHub)
    monkeypatch.setattr(distribution, "credential", credential)
    monkeypatch.setattr(distribution, "authenticated_oras", authenticated)
    arguments = ["prepare", "--package-root", str(root), "--asset-root", str(assets), "--online"]
    result = cli.main([*arguments, "--index", str(index)])
    report = json.loads(capsys.readouterr().out)
    if mode == "missing_bootstrap":
        assert result == 1 and report["reason"] == "oras_bootstrap_index_mismatch"
        assert not calls and not registry.calls
        return
    if mode in {"unknown_state", "wrong_tag"}:
        assert result == 1 and report["reason"] == "release_not_published"
        assert not any(path.startswith("/releases/assets/") for path in calls)
        assert not (assets / bootstrap.relative_root).exists()
        return
    assert result == 0 and report["status"] == "ready"
    assert (assets / bootstrap.relative_root / record["filename"]).read_bytes() == original
    assert calls.count("credential") == calls.count("authenticated") == 1
    completed = tuple(calls), tuple(registry.calls)
    index.unlink()
    assert cli.main(arguments) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "ready"
    assert (tuple(calls), tuple(registry.calls)) == completed
    (assets / group.relative_root / "model.bin").write_bytes(b"wrong")
    assert cli.main(arguments) == 1
    assert json.loads(capsys.readouterr().out)["groups"][0]["assets"][0]["status"] == "hash_mismatch"
    assert (tuple(calls), tuple(registry.calls)) == completed


def test_package_cli_rejects_selection_overrides_before_reading_inputs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    arguments = ["status", "--package-root", str(tmp_path / "absent")]
    assert cli.main([*arguments, "--module", "backend/runtime"]) == 1
    assert json.loads(capsys.readouterr().out)["reason"] == "package_selection_is_fixed"
    with pytest.raises(SystemExit) as error:
        cli.main([*arguments, "--source-root", str(tmp_path)])
    assert error.value.code == 2
    root = tmp_path / "package"
    _package(root, (_file_group(),))
    inside = root / "asset-cache"
    assert cli.main(["prepare", "--package-root", str(root), "--asset-root", str(inside)]) == 1
    assert json.loads(capsys.readouterr().out)["reason"] == "package_asset_root_overlap"
    assert not inside.exists()


@pytest.mark.skipif(os.name != "posix", reason="固定读句柄持有时的同文件改写反例只适用于 POSIX")
@pytest.mark.parametrize("operation", ("status", "prepare"))
def test_package_cli_closes_metadata_before_reporting_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], operation: str,
) -> None:
    root, assets = tmp_path / "package", tmp_path / "assets"
    package, group, members, document, layer = project_package(root)
    for relative, raw in members.items():
        _write(assets, f"{group.relative_root}/{relative}", raw)
    index = tmp_path / "index.json"
    index.write_bytes(_json(document))
    cached = package_inputs.package_index_path(package, assets)
    changed_index = cached if operation == "prepare" else index
    original = regular_digest

    def changed(path: Path, **kwargs: Any) -> str:
        digest = original(path, **kwargs)
        if path == assets / group.relative_root / layer:
            before = changed_index.stat()
            changed_index.write_bytes(changed_index.read_bytes().replace(b'"example/project"', b'"example/changed"'))
            os.utime(changed_index, ns=(before.st_atime_ns, before.st_mtime_ns))
        return digest

    monkeypatch.setattr(project_images, "regular_digest", changed)
    assert cli.main([operation, "--package-root", str(root), "--asset-root", str(assets),
                     "--index", str(index)]) == 1
    assert json.loads(capsys.readouterr().out) == {"status": "failed", "reason": "package_resource_inputs_changed"}
    assert cached.exists() == (operation == "prepare")
