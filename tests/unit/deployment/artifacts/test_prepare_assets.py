"""验证离线资产复用、缺件补齐与输入身份拒绝，不连接网络或启动服务。"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import replace
from http.client import HTTPMessage, HTTPResponse, IncompleteRead
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal
from urllib.request import Request

import pytest

from scripts.assets import download, locked_inputs, materialization, oci_components, oci_prepare, planning
from scripts.assets import files as module
from scripts.assets.distribution import Oras
from scripts.assets.groups import AssetFile, AssetGroup, AssetReference
from scripts.assets.locked_inputs import AssetPreparationError, regular_digest
from scripts.assets.package_inputs import DistributionError
from scripts.common.stable_file_input import StableFileReader, consume_stable_regular_file
from tests.repository_test_support import REPOSITORY_ROOT
from tests.unit.deployment.artifacts.asset_test_support import _dataset_source, _lock_dataset_source, _write


def _asset(payload: bytes = b"locked", relative: str = "project-wheels/a.whl") -> AssetFile:
    """以合成字节建立一项锁定输入，不复制真实批准值。"""
    return AssetFile(relative, hashlib.sha256(payload).hexdigest(), "https://files.example.test/a.whl", 1024)


def _roots(tmp_path: Path) -> tuple[Path, Path, Path]:
    """提供互相隔离的目标、来源和运行目录。"""
    roots = tuple(tmp_path / name for name in ("assets", "source", "runs"))
    for root in roots:
        root.mkdir()
    return roots[0], roots[1], roots[2]


def test_asset_files_occupy_distinct_paths_before_preparation(tmp_path: Path) -> None:
    """平台规划、实际写入和状态查询均按对应文件系统识别重名与目录冲突。"""
    assets, source, runs = _roots(tmp_path)
    first, alternate = _asset(relative="Report.txt"), _asset(relative="report.txt")
    with pytest.raises(AssetPreparationError, match="asset_lock_invalid"):
        _asset(relative=".")
    alias = _asset(relative="Report.")
    for platform in ("windows/amd64", "shared/noarch"):
        with pytest.raises(AssetPreparationError, match="asset_path_duplicate"):
            AssetGroup.from_inputs(platform, "reports", (first, alternate), ())
        with pytest.raises(AssetPreparationError, match="asset_path_invalid"):
            AssetGroup.from_inputs(platform, "reports", (alias,), ())
    linux_group = AssetGroup.from_inputs("linux/amd64", "reports", (first, alternate), ())
    _write(source, first.relative_path, b"locked")
    _write(source, alternate.relative_path, b"locked")
    overlapping = (first, _asset(relative="Report.txt/page.txt"))
    with pytest.raises(AssetPreparationError, match="asset_path_duplicate"):
        AssetGroup.from_inputs("linux/amd64", "reports", overlapping, ())
    with pytest.raises(AssetPreparationError, match="asset_path_duplicate"):
        module.prepare_files(
            overlapping, asset_root=assets, source_roots=(source,), run_root=runs, allow_download=False,
        )
    assert not tuple(assets.iterdir())
    if os.name == "nt":
        with pytest.raises(AssetPreparationError, match="asset_path_duplicate"):
            module.status_files(linux_group.files, asset_root=source)
        with pytest.raises(AssetPreparationError, match="asset_path_invalid"):
            module.prepare_files(
                (alias,), asset_root=assets, source_roots=(source,), run_root=runs, allow_download=False,
            )
    else:
        assert [item.status for item in module.status_files(linux_group.files, asset_root=source)] == ["ready", "ready"]


def test_signature_versions_update_only_changed_member_without_business_inputs(tmp_path: Path) -> None:
    """独立三库只读原供应锁；daily 变化保持另外两库身份，跨平台只共享一份字节。

    参数:
        tmp_path（Path）表示不含候选、业务数据或工具环境的最小源码根。
    """
    _write(tmp_path, "scripts/assets/catalog.toml", (
        b'[platforms."linux/amd64"]\n[platforms."windows/amd64"]\n'
        b'[modules."knowledge-base/clamav-signatures"]\nkind="signature-database"\ndatabase="clamav"\n'
    ))
    members = {
        f"{name}.cvd": {
            "url": f"https://database.example/{name}.cvd", "sha256": hashlib.sha256(name.encode()).hexdigest(),
            "size": len(name), "version": 1, "build_epoch": 1,
        }
        for name in ("main", "daily", "bytecode")
    }
    path = "release/supply-chain.lock.json"
    _write(tmp_path, path, json.dumps({"signature_databases": {"clamav": members}}).encode())
    before = planning.plan_groups(tmp_path, platform="linux/amd64", modules=["knowledge-base/clamav-signatures"])
    windows = planning.plan_groups(tmp_path, platform="windows/amd64", modules=["knowledge-base/clamav-signatures"])
    assert before == windows
    assert len(before) == 3 and all(group.platform == "shared/noarch" and len(group.files) == 1 for group in before)
    for member in members.values():
        member["url"] = str(member["url"]).replace("database.example", "mirror.example")
    _write(tmp_path, path, json.dumps({"signature_databases": {"clamav": members}}).encode())
    relocated = planning.plan_groups(tmp_path, platform="linux/amd64", modules=["knowledge-base/clamav-signatures"])
    assert [group.input_id for group in before] == [group.input_id for group in relocated]
    members["daily.cvd"].update(sha256="d" * 64, version=2, build_epoch=2)
    _write(tmp_path, path, json.dumps({"signature_databases": {"clamav": members}}).encode())
    after = planning.plan_groups(tmp_path, platform="linux/amd64", modules=["knowledge-base/clamav-signatures"])
    changed = [
        left.files[0].relative_path for left, right in zip(before, after, strict=True)
        if left.input_id != right.input_id
    ]
    assert changed == ["daily.cvd"]
    removed = members.pop("main.cvd")
    _write(tmp_path, path, json.dumps({"signature_databases": {"clamav": members}}).encode())
    with pytest.raises(AssetPreparationError, match="signature_database_lock_invalid"):
        planning.plan_groups(tmp_path, platform="linux/amd64", modules=["knowledge-base/clamav-signatures"])
    members["main.cvd"] = removed
    members["daily.cvd"]["version"] = True
    _write(tmp_path, path, json.dumps({"signature_databases": {"clamav": members}}).encode())
    with pytest.raises(AssetPreparationError, match="signature_database_lock_invalid"):
        planning.plan_groups(tmp_path, platform="linux/amd64", modules=["knowledge-base/clamav-signatures"])


@pytest.mark.parametrize("algorithm,kind,mode,replace_after_read,first_status", [
    ("sha256", "ordinary", 0o755, False, "ready"),
    ("sha512", "ordinary", 0o755, False, "ready"),
    ("sha256", "executable", 0o755, False, "ready"),
    ("sha256", "executable", 0o600, False, "mode_mismatch"),
    ("sha256", "executable", 0o600, True, "mode_mismatch"),
    ("sha256", "native", 0o600, False, "ready"),
    ("sha256", "native", 0o755, False, "mode_mismatch"),
    ("sha256", "native", 0o755, True, "mode_mismatch"),
])
def test_existing_asset_is_rechecked_without_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, algorithm: Literal["sha256", "sha512"],
    kind: str, mode: int, replace_after_read: bool, first_status: str,
) -> None:
    """字节和模式属于同一稳定原件；后续变化重新发现，坏件不得触发下载。"""
    if kind != "ordinary" and os.name != "posix":
        pytest.skip("POSIX 执行权限")
    assets, source, runs = _roots(tmp_path)
    item = AssetFile(
        "project-wheels/a.whl", hashlib.new(algorithm, b"locked").hexdigest(),
        hash_algorithm=algorithm, executable=kind == "executable",
    )
    group = AssetGroup.from_inputs("linux/amd64", "toolchain/fixture", (item,), (
        AssetReference.from_value("release/supply-chain.lock.json", "native_tools/fixture", "fixed"),
    )) if kind == "native" else None
    relative = f"{group.relative_root}/{item.relative_path}" if group else item.relative_path
    _write(assets, relative, b"locked")
    target = assets / relative
    target.chmod(mode)
    original = consume_stable_regular_file
    replacements: list[Path] = []

    def consume(path: Path, **kwargs: Any) -> Any:
        observed = original(path, **kwargs)
        if replace_after_read and path == target and not replacements:
            replacement = tmp_path / "replacement"
            replacement.write_bytes(b"changed")
            replacement.chmod(0o600 if kind == "native" else 0o755)
            replacement.replace(path)
            replacements.append(path)
        return observed

    monkeypatch.setattr(module, "consume_stable_regular_file", consume)
    monkeypatch.setattr(locked_inputs, "consume_stable_regular_file", consume)
    calls: list[str] = []
    monkeypatch.setattr(download, "download_locked_file", lambda *args, **kwargs: calls.append("network"))
    for expected, payload in ((first_status, b"locked"), ("hash_mismatch", b"changed")):
        target.write_bytes(payload)
        result = module.status_group(group, asset_root=assets) if group else module.prepare_files(
            [item], asset_root=assets, source_roots=[source], run_root=runs, allow_download=True
        )
        assert result[0].status == expected
    assert calls == []
    assert len(replacements) == int(replace_after_read)


@pytest.mark.parametrize("collision", [
    None, "same", "different", "symlink", "hardlink",
    pytest.param("mode", marks=pytest.mark.skipif(os.name != "posix", reason="POSIX 执行权限")),
])
def test_missing_asset_imports_once_and_keeps_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, collision: str | None, symlink_path: Callable[..., None],
) -> None:
    """补缺时重新核验争用目标，保留来源和对方原件，并回收临时文件。"""
    assets, source, runs = _roots(tmp_path)
    item = replace(_asset(), executable=collision == "mode")
    _write(source, item.relative_path, b"locked")
    target = assets / item.relative_path
    original = module._publish
    retained: list[os.stat_result] = []

    def publish(staged: Path, root: Path, relative: str) -> None:
        if collision is not None:
            target.parent.mkdir(parents=True)
            if collision in {"symlink", "hardlink"}:
                other = tmp_path / "competitor"
                other.write_bytes(b"locked")
                if collision == "symlink":
                    symlink_path(target, other)
                else:
                    os.link(other, target)
            else:
                target.write_bytes(b"changed" if collision == "different" else b"locked")
                if collision == "mode":
                    target.chmod(0o600)
            retained.append(target.lstat())
        original(staged, root, relative)

    monkeypatch.setattr(module, "_publish", publish)
    result = module.prepare_files([item], asset_root=assets, source_roots=[source], run_root=runs, allow_download=False)
    assert result[0].status == {
        None: "imported", "same": "ready", "different": "hash_mismatch",
        "symlink": "invalid_file", "hardlink": "invalid_file", "mode": "mode_mismatch",
    }[collision]
    assert (source / item.relative_path).read_bytes() == b"locked"
    assert target.read_bytes() == (b"changed" if collision == "different" else b"locked")
    assert list(runs.iterdir()) == []
    assert target.stat().st_nlink == (2 if collision == "hardlink" else 1)
    if retained:
        after = target.lstat()
        before = retained[0]
        assert (after.st_ino, after.st_mode, after.st_mtime_ns) == (
            before.st_ino, before.st_mode, before.st_mtime_ns,
        )


@pytest.mark.parametrize("failure", ["source_hash_mismatch", "invalid_source", "publish_failed"])
def test_local_import_failure_preserves_cause_and_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    """区分原件摘要、来源读取和暂存写入失败；每类错误都保留来源且不触发下载。"""
    assets, source, runs = _roots(tmp_path)
    item = _asset()
    payload = b"corrupt" if failure == "source_hash_mismatch" else b"locked"
    _write(source, item.relative_path, payload)

    def fail(*args: object) -> None:
        raise OSError("fixture I/O failure")

    if failure == "invalid_source":
        monkeypatch.setattr(StableFileReader, "read", fail)
    elif failure == "publish_failed":
        monkeypatch.setattr(os, "fsync", fail)
    calls: list[str] = []
    monkeypatch.setattr(download, "download_locked_file", lambda *args, **kwargs: calls.append("network"))
    result = module.prepare_files([item], asset_root=assets, source_roots=[source], run_root=runs, allow_download=True)
    assert result[0].status == failure
    assert calls == []
    assert (source / item.relative_path).read_bytes() == payload
    assert not (assets / item.relative_path).exists()
    assert not list(runs.iterdir())


@pytest.mark.parametrize("algorithm", ["sha256", "sha512"])
def test_changed_group_reuses_current_hash_from_old_input_and_downloads_only_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, algorithm: Literal["sha256", "sha512"],
) -> None:
    """自动旧组复用按当前原摘要逐件核验；同名旧内容不兼容，更新仅取得变化成员。"""
    assets, _, runs = _roots(tmp_path)

    def member(name: str, payload: bytes) -> AssetFile:
        return AssetFile(name, hashlib.new(algorithm, payload).hexdigest(),
                                f"https://files.example.test/{name}", hash_algorithm=algorithm)

    stable, old, new = member("stable", b"stable"), member("changed", b"old"), member("changed", b"new")
    before = AssetGroup.from_inputs("linux/amd64", "backend/development", [stable, old], [])
    after = AssetGroup.from_inputs(before.platform, before.module, [stable, new], [])
    for item, payload in ((stable, b"stable"), (old, b"old")):
        _write(assets, f"{before.relative_root}/{item.relative_path}", payload)
    original = assets / before.relative_root / "stable"
    identity = original.stat()
    calls = []

    def fetch(url: str, target: Path, **kwargs: object) -> None:
        assert url == new.url and kwargs["digest"] == new.digest
        calls.append(url)
        target.write_bytes(b"new")

    monkeypatch.setattr(download, "download_locked_file", fetch)
    result = module.prepare_group(after, asset_root=assets, source_roots=(), run_root=runs, allow_download=True)
    assert {row.relative_path.rsplit("/", 1)[-1]: row.status for row in result} == {
        "stable": "imported", "changed": "downloaded",
    }
    assert (assets / before.relative_root / "changed").read_bytes() == b"old"
    assert (original.stat().st_ino, original.stat().st_mtime_ns) == (identity.st_ino, identity.st_mtime_ns)
    assert all(row.status == "ready" for row in module.prepare_group(
        after, asset_root=assets, source_roots=(), run_root=runs, allow_download=True,
    ))
    assert calls == [new.url]


@pytest.mark.parametrize("fault", ["digest_name", "hardlink", "foreign_module"])
def test_old_group_lookup_keeps_identity_damage_and_module_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    """摘要命名坏件和链接失败且零联网；无关模块的同名文件不会进入本模块准备。"""
    assets, _, runs = _roots(tmp_path)
    expected = b"expected"
    digest = hashlib.sha256(expected).hexdigest()
    relative = f"blobs/sha256/{digest}" if fault == "digest_name" else "member"
    item = _asset(expected, relative)
    group = AssetGroup.from_inputs("linux/amd64", "backend/development", [item], [])
    module_name = "other/module" if fault == "foreign_module" else group.module
    old_root = assets / group.platform / module_name / ("b" * 64)
    _write(old_root, relative, b"damaged" if fault == "digest_name" else expected)
    if fault == "hardlink":
        os.link(old_root / relative, old_root / "alias")
    calls = []
    monkeypatch.setattr(download, "download_locked_file", lambda *args, **kwargs: calls.append("network"))
    result = module.prepare_group(group, asset_root=assets, source_roots=(), run_root=runs,
                                  allow_download=fault != "foreign_module")
    assert result[0].status == {
        "digest_name": "previous_asset_hash_mismatch", "hardlink": "previous_asset_invalid",
        "foreign_module": "missing",
    }[fault]
    assert calls == [] and not (assets / group.relative_root / relative).exists()


@pytest.mark.parametrize("allow_download", [False, True])
def test_download_only_occurs_with_explicit_authorization(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    allow_download: bool,
) -> None:
    """同一个缺件只有在明确允许下载时才能走网络补齐。"""
    assets, source, runs = _roots(tmp_path)
    item = _asset()
    calls: list[str] = []

    def fetch(url: str, target: Path, **kwargs: object) -> None:
        calls.append(url)
        assert kwargs["digest"] == item.digest
        target.write_bytes(b"locked")

    monkeypatch.setattr(download, "download_locked_file", fetch)
    result = module.prepare_files(
        [item], asset_root=assets, source_roots=[source], run_root=runs, allow_download=allow_download
    )
    assert result[0].status == ("downloaded" if allow_download else "missing")
    assert len(calls) == int(allow_download)
    assert list(runs.iterdir()) == []


def test_unknown_download_source_stays_missing(tmp_path: Path) -> None:
    """没有锁定下载地址的 Docling 缺件必须保留缺失状态。"""
    assets, source, runs = _roots(tmp_path)
    item = AssetFile("docling-wheels/a.whl", _asset().digest)
    result = module.prepare_files([item], asset_root=assets, source_roots=[source], run_root=runs, allow_download=True)
    assert result[0].status == "missing"


def test_npm_assets_follow_current_locks_and_target_without_installing(tmp_path: Path) -> None:
    """单模块仅读取自己的锁，排除异平台可选包，并拒绝无摘要或必需异平台项。"""
    toolchain = {"node": "24.14.0", "npm": "11.16.0"}
    _write(tmp_path, "release/current.json", json.dumps({"toolchain_versions": toolchain}).encode())
    package: dict[str, object] = {
        "resolved": "https://registry.npmjs.org/example/-/example-1.0.tgz",
        "integrity": "sha512-" + base64.b64encode(hashlib.sha512(b"npm tarball").digest()).decode("ascii"),
    }
    packages: dict[str, dict[str, object]] = {
        "": {"engines": toolchain},
        "node_modules/example": package,
        "node_modules/foreign": {**package, "os": ["!linux"], "optional": True},
        "node_modules/musl": {**package, "libc": ["musl"], "optional": True},
    }
    lock = {"lockfileVersion": 3, "packages": packages}
    path = "workbench/package-lock.json"
    _write(tmp_path, path, json.dumps(lock).encode())
    target = {"npm_os": "linux", "npm_cpu": "x64", "npm_libc": "glibc"}
    files, _ = planning._npm_files(tmp_path, path, target)
    assert len(files) == 1 and files[0].hash_algorithm == "sha512"
    assert files[0].relative_path.startswith("npm-cache/_cacache/content-v2/sha512/")
    assert not (tmp_path / "demo").exists()
    packages["node_modules/foreign"]["optional"] = False
    _write(tmp_path, path, json.dumps(lock).encode())
    with pytest.raises(AssetPreparationError, match="platform_mismatch"):
        planning._npm_files(tmp_path, path, target)
    del packages["node_modules/foreign"]
    packages["node_modules/example"]["integrity"] = "sha512-broken"
    _write(tmp_path, path, json.dumps(lock).encode())
    with pytest.raises(AssetPreparationError, match="npm_integrity_invalid"):
        planning._npm_files(tmp_path, path, target)


@pytest.fixture
def wheel_project(tmp_path: Path) -> Path:
    """一个带跨平台依赖和四种 wheel 的独立项目，三个用途共用同一份锁。"""
    names = [
        "demo_pkg-1.0-py3-none-any.whl",
        "demo_pkg-1.0-cp312-cp312-win_amd64.whl",
        "demo_pkg-1.0-cp312-cp312-manylinux_2_36_x86_64.whl",
        "demo_pkg-1.0-cp312-cp312-musllinux_1_2_x86_64.whl",
    ]
    rows = "\n".join(
        '{ url = "https://files.example.test/' + name + '", hash = "sha256:' + "a" * 64 + '", size = 12 },'
        for name in names
    )
    _write(
        tmp_path,
        "uv.lock",
        (
            'requires-python = "==3.12.10"\n'
            '[[package]]\nname="example"\nversion="1.0"\nsource={editable="."}\n'
            'dependencies=[{name="demo-pkg"}, {name="absent-other-platform",'
            'marker="sys_platform == \'darwin\' or implementation_name == \'platform_version\'"}]\n'
            '[package.optional-dependencies]\nchosen-group=[{name="demo-pkg",extra=["review-feature"]}]\n'
            '[package.metadata]\nrequires-dist=[{name="demo-pkg",specifier="==1.0"},'
            '{name="demo-pkg",extras=["review-feature"],specifier="==1.0",marker="extra == \'chosen-group\'"}]\n'
            '[package.metadata.requires-dev]\ndev-check=[{name="demo-pkg",specifier=">=1"},'
            '{name="only-in-extra",marker="extra == \'chosen-group\'"}]\n'
            '[[package]]\nname="demo-pkg"\nversion="1.0"\nsource={registry="https://pypi.org/simple"}\nwheels=[\n'
            + rows
            + "\n]\n[package.optional-dependencies]\nreview-feature=[]\n"
        ).encode(),
    )
    _write(
        tmp_path,
        "pyproject.toml",
        b'[project]\nname="example"\nrequires-python="==3.12.10"\ndependencies=["demo-pkg==1.0"]\n'
        b'[project.optional-dependencies]\nChosen_Group=["demo-pkg[Review_Feature]==1.0; extra == \'chosen-group\'"]\n'
        b'[dependency-groups]\nCommon_Base=["demo-pkg>=1", "only-in-extra; extra == \'chosen-group\'"]\n'
        b'Dev_Check=[{include-group="common.base"}]\n',
    )
    _write(tmp_path, "release/current.json", b'{"toolchain_versions":{"python":"3.12.10"}}')
    _write(
        tmp_path,
        "scripts/assets/catalog.toml",
        b'[platforms."linux/amd64"]\npython_platform="x86_64-manylinux_2_35"\n'
        b'builder_python_platform="x86_64-manylinux_2_36"\n'
        b'backend_python_platform="x86_64-musllinux_1_2"\n'
        b'[platforms."windows/amd64"]\npython_platform="x86_64-pc-windows-msvc"\n'
        b'[modules.host]\nkind="python"\n'
        b'[modules.builder]\nkind="python"\npython_purpose="builder"\nextras=["CHOSEN.group"]\ndependency_groups=["dev-check"]\n'
        b'[modules.backend]\nkind="python"\npython_purpose="backend"\n',
    )
    return tmp_path


def test_project_selection_uses_locked_versions_target_markers_and_wheel_tags(wheel_project: Path) -> None:
    """三个 Linux 用途和 Windows 宿主分别选取一个兼容 wheel。"""
    linux = planning.plan_groups(wheel_project, platform="linux/amd64", modules=("host", "builder", "backend"))
    windows, = planning.plan_groups(wheel_project, platform="windows/amd64", modules=("host",))
    assert [[item.relative_path for item in group.files] for group in (*linux, windows)] == [
        ["demo_pkg-1.0-py3-none-any.whl"],
        ["demo_pkg-1.0-cp312-cp312-manylinux_2_36_x86_64.whl"],
        ["demo_pkg-1.0-cp312-cp312-musllinux_1_2_x86_64.whl"],
        ["demo_pkg-1.0-cp312-cp312-win_amd64.whl"],
    ]


def test_project_lock_requires_one_matching_dependency_record(wheel_project: Path) -> None:
    """无关包不改变资产身份；依赖缺失、版本不符或同时选中不同来源均无法形成资产组。"""
    def select() -> AssetGroup:
        group, = planning.plan_groups(wheel_project, platform="linux/amd64", modules=("host",))
        return group

    initial = select()
    lock = wheel_project / "uv.lock"
    with lock.open("a", encoding="utf-8") as writer:
        writer.write('\n[[package]]\nname="unrelated"\nversion="9.9"\nwheels=[]\n')
    assert select().input_id == initial.input_id
    assert initial.relative_root == f"linux/amd64/host/{initial.input_id}"
    assert not (wheel_project / "runs").exists()
    original = lock.read_text(encoding="utf-8")
    for changed in (
        original.replace('{name="demo-pkg"}, ', ""),
        original.replace('name="demo-pkg"\nversion="1.0"', 'name="demo-pkg"\nversion="2.0"'),
    ):
        lock.write_text(changed, encoding="utf-8")
        with pytest.raises(AssetPreparationError, match="project_dependency_lock_stale"):
            select()
    sources = ('{registry="https://pypi.org/simple"}', '{registry="https://mirror.example.test/simple"}')
    other = '\n[[package]]\nname="demo-pkg"\nversion="1.0"\nsource=' + sources[1] + '\nwheels=[]\n'
    for order in (sources, sources[::-1]):
        edges = ", ".join('{name="demo-pkg",source=' + source + "}" for source in order)
        lock.write_text(original.replace('{name="demo-pkg"}', edges) + other, encoding="utf-8")
        with pytest.raises(AssetPreparationError, match="project_dependency_lock_ambiguous"):
            select()
    lock.write_text(original.replace("implementation_name ==", "platform.version =="), encoding="utf-8")
    with pytest.raises(AssetPreparationError, match="unsupported_target_marker"):
        select()


def test_stdlib_bootstrap_and_module_selection_are_read_only(tmp_path: Path) -> None:
    """工具规划无第三方导入或业务根；模块必要依赖拓扑展开且重复引用只保留一次。"""
    _write(
        tmp_path,
        "uv.lock",
        b'[[package]]\nname="packaging"\nversion="1.0"\nwheels=[{url="https://example.test/packaging-1.0-py3-none-any.whl",hash="sha256:'
        + b"a" * 64
        + b'",size=8}]\n',
    )
    _write(
        tmp_path,
        "scripts/assets/catalog.toml",
        b'[platforms."windows/amd64"]\n'
        b'[modules."toolchain/packaging"]\nkind="packaging"\n'
        b'[modules."backend/development"]\nkind="python"\nrequires=["toolchain/packaging"]\n',
    )
    script = """
import builtins,sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
original=builtins.__import__
def guarded(name,*args,**kwargs):
    if name.split('.')[0] in {'packaging','knowledge_base'} or name in {'urllib.request','concurrent.futures'}:
        raise AssertionError('unrelated import: '+name)
    return original(name,*args,**kwargs)
builtins.__import__=guarded
from scripts.assets.planning import plan_groups,selected_modules
root=Path(sys.argv[2])
assert selected_modules(root,['backend/development','toolchain/packaging'],'windows/amd64') == (
    'toolchain/packaging','backend/development')
group,=plan_groups(root,platform='windows/amd64',modules=['toolchain/packaging'])
assert len(group.files)==1
"""
    repository = REPOSITORY_ROOT
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c", script, str(repository), str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=2,
    )
    assert result.returncode == 0, result.stderr
    assert sorted(path.name for path in tmp_path.iterdir()) == ["scripts", "uv.lock"]


def test_planner_bootstrap_rechecks_wheel_and_restores_import_state(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    """首次导入如实报告；加载器核对原锁、执行固定的内存字节，退出恢复环境。"""
    from scripts.assets.__main__ import main

    wheel = io.BytesIO()
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("packaging/__init__.py", "__version__='fixture'\n")
    payload = wheel.getvalue()
    raw = (
        '[[package]]\nname="packaging"\nversion="1.0"\nwheels=[{url="https://example.test/packaging-1.0-py3-none-any.whl",hash="sha256:'
        + hashlib.sha256(payload).hexdigest()
        + '",size='
        + str(len(payload))
        + "}]\n"
    ).encode()
    _write(tmp_path, "uv.lock", raw)
    _write(tmp_path, "scripts/assets/catalog.toml", b'[platforms."windows/amd64"]\n'
           b'[modules."toolchain/packaging"]\nkind="packaging"\n')
    group, = planning.plan_groups(tmp_path, platform="windows/amd64", modules=("toolchain/packaging",))
    relative = group.relative_root + "/" + group.files[0].relative_path
    source, assets = tmp_path / "offline", tmp_path / "assets"
    _write(source, group.files[0].relative_path, payload)
    assert main(["prepare", "--source-root", str(tmp_path), "--asset-root", str(assets),
                 "--platform", group.platform, "--module", group.module,
                 "--source-group", f"{group.module}={source}"]) == 0
    report, = json.loads(capsys.readouterr().out)["groups"]
    assert [item["status"] for item in report["assets"]] == ["imported"]
    before = list(sys.path)
    existing = sys.modules.get("packaging")
    with planning.enable_planner_dependencies(assets, tmp_path, "windows/amd64"):
        (assets / relative).write_bytes(b"changed after verification")
        import packaging

        assert packaging.__version__ == "fixture"
    assert sys.path == before and sys.modules.get("packaging") is existing
    (assets / relative).write_bytes(b"changed")
    with (
        pytest.raises(AssetPreparationError, match="planner_dependency_hash_mismatch"),
        planning.enable_planner_dependencies(assets, tmp_path, "windows/amd64"),
    ):
        pytest.fail("unverified code executed")


def _oci(root: Path, relative: str = "example") -> dict[str, Any]:
    """创建包含一个 Linux 平台的完整合成 OCI 内容闭包。"""
    _write(root, relative + "/oci-layout", b'{"imageLayoutVersion":"1.0.0"}')

    def blob(payload: bytes, media: str) -> dict[str, object]:
        digest = hashlib.sha256(payload).hexdigest()
        _write(root, f"{relative}/blobs/sha256/{digest}", payload)
        return {"digest": f"sha256:{digest}", "size": len(payload), "mediaType": media}

    config = blob(b'{"os":"linux","architecture":"amd64"}', "application/vnd.oci.image.config.v1+json")
    layer = blob(b"layer", "application/vnd.oci.image.layer.v1.tar+gzip")
    manifest = json.dumps({"schemaVersion": 2, "config": config, "layers": [layer, layer]}).encode()
    descriptor = blob(manifest, "application/vnd.oci.image.manifest.v1+json")
    descriptor["platform"] = {"os": "linux", "architecture": "amd64"}
    index = json.dumps({"schemaVersion": 2, "manifests": [descriptor]}).encode()
    _write(root, f"{relative}/index.json", index)
    return {
        "components": {
            "example": {
                "artifact": {
                    "kind": "oci_image",
                    "reference": "example/image:1",
                    "oci_index_digest": "sha256:" + hashlib.sha256(index).hexdigest(),
                    "linux_amd64_manifest_digest": descriptor["digest"],
                }
            }
        }
    }


def test_oci_rechecks_layers_and_distinguishes_missing_from_corruption(tmp_path: Path) -> None:
    """空引用组不算就绪，物化只按原OCI闭包；层变化或缺件拒绝复用。"""
    candidate = _oci(tmp_path)
    candidate["document_version"] = "example"
    raw = json.dumps(candidate).encode()
    _write(tmp_path, "docs/knowledge_base/contract/candidate-lock.json", raw)
    _write(
        tmp_path,
        "docs/knowledge_base/contract/SHA256SUMS.txt",
        (hashlib.sha256(raw).hexdigest() + "  candidate-lock.json\n").encode(),
    )
    _write(tmp_path, "release/current.json", b'{"module_versions":{"knowledge_base_contract":"example"}}')
    artifact = candidate["components"]["example"]["artifact"]
    group = AssetGroup.from_inputs(
        "linux/amd64",
        "knowledge-base/components",
        (),
        [
            AssetReference.from_value(
                "docs/knowledge_base/contract/candidate-lock.json", "components/example/artifact", artifact
            )
        ],
    )
    assert module.status_group(group, asset_root=tmp_path)[0].status == "metadata_missing"
    actual = oci_components.materialize_component_group(group, tmp_path, tmp_path)
    assert len(actual.files) == 5 and actual.input_id == group.input_id
    source = oci_components.component_sources(group, tmp_path)[0]
    lock, _ = oci_components.component_index(source, (tmp_path / "example/index.json").read_bytes())
    manifest = tmp_path / "example/blobs/sha256" / lock.linux_amd64_manifest_digest[7:]
    _, layers = oci_components.component_blobs(lock, manifest.read_bytes())
    assert layers == (oci_components.ComponentBlob("sha256:" + hashlib.sha256(b"layer").hexdigest(), 5),)
    path = tmp_path / "example/blobs/sha256" / hashlib.sha256(b"layer").hexdigest()
    path.write_bytes(b"other")
    with pytest.raises(AssetPreparationError, match="hash_mismatch"):
        oci_components.materialize_component_group(group, tmp_path, tmp_path)
    path.unlink()
    with pytest.raises(FileNotFoundError):
        oci_components.materialize_component_group(group, tmp_path, tmp_path)


def test_backend_components_and_buildx_use_original_supply_inputs(tmp_path: Path) -> None:
    """后台镜像从原索引选择平台闭包，Buildx 复用原锁；无KB目录或工具重复锁也可规划。"""
    candidate = _oci(tmp_path)
    _oci(tmp_path, "buildkit")
    digest = candidate["components"]["example"]["artifact"]["oci_index_digest"]
    supply = {
        "container_images": {"example": "example/image:1@" + digest},
        "deployment_tools": {
            "buildkit_image": "moby/buildkit:1@" + digest,
            "buildx_version": "1.2.3",
            "buildx_linux_amd64_sha256": "a" * 64,
        },
    }
    _write(tmp_path, "release/supply-chain.lock.json", json.dumps(supply).encode())
    _write(tmp_path, "scripts/assets/catalog.toml", (
        b'[platforms."linux/amd64"]\n[modules."backend/components"]\nkind="supply-components"\n'
        b'[modules."toolchain/buildx"]\nkind="buildx"\n'
    ))
    group, buildx = planning.plan_groups(
        tmp_path, platform="linux/amd64", modules=("backend/components", "toolchain/buildx"),
    )
    actual = oci_components.materialize_component_group(group, tmp_path, tmp_path)
    assert len(actual.files) == 10 and actual.input_id == group.input_id
    assert {Path(item.relative_path).parts[0] for item in actual.files} == {"example", "buildkit"}
    assert buildx.files[0].digest == "a" * 64
    assert buildx.files[0].url == "https://github.com/docker/buildx/releases/download/v1.2.3/buildx-v1.2.3.linux-amd64"
    assert not (tmp_path / "docs").exists()

    from scripts.assets.dependency_inputs import base_image_contexts

    assets = tmp_path / "assets"
    for item in actual.files:
        _write(assets, group.relative_root + "/" + item.relative_path, (tmp_path / item.relative_path).read_bytes())
    expected = assets / group.relative_root / "example"
    manifest = candidate["components"]["example"]["artifact"]["linux_amd64_manifest_digest"]
    assert base_image_contexts(tmp_path, assets, ("example",)) == {
        "example": f"oci-layout://{expected.as_posix()}@{manifest}",
    }
    unrelated_layer = assets / group.relative_root / "buildkit/blobs/sha256" / hashlib.sha256(b"layer").hexdigest()
    unrelated_layer.write_bytes(b"wrong")
    assert base_image_contexts(tmp_path, assets, ("example",)) == {
        "example": f"oci-layout://{expected.as_posix()}@{manifest}",
    }
    with pytest.raises(AssetPreparationError, match="hash_mismatch"):
        base_image_contexts(tmp_path, assets, ("buildkit",))
    with pytest.raises(AssetPreparationError, match="hash_mismatch"):
        oci_components.materialize_component_group(group, tmp_path, assets / group.relative_root)
    unrelated_layer.unlink()
    assert base_image_contexts(tmp_path, assets, ("example",)) == {
        "example": f"oci-layout://{expected.as_posix()}@{manifest}",
    }
    with pytest.raises(FileNotFoundError):
        oci_components.materialize_component_group(group, tmp_path, assets / group.relative_root)
    with pytest.raises(AssetPreparationError, match="base_image_selection_invalid"):
        base_image_contexts(tmp_path, assets, ("unknown",))
    (expected / "blobs/sha256" / hashlib.sha256(b"layer").hexdigest()).write_bytes(b"wrong")
    with pytest.raises(AssetPreparationError, match="hash_mismatch"):
        base_image_contexts(tmp_path, assets, ("example",))


class _Response(io.BytesIO):
    """提供 urllib 流式响应的最小替身，不打开真实连接。"""

    status = 200
    headers: dict[str, str] = {}

    def __init__(self, payload: bytes = b"") -> None:
        """记录 TLS socket 超时设置，同时由 BytesIO 提供内存流。"""
        super().__init__(payload)
        self.fp = SimpleNamespace(raw=SimpleNamespace(_sock=SimpleNamespace(settimeout=lambda value: None)))


@pytest.mark.parametrize(
    "payload,expected,late_stage",
    [
        (b"locked", None, None),
        (b"wrong", "download_hash_mismatch", None),
        (b"x" * 20, "download_size_exceeded", None),
        (b"locked", "download_timeout", "eof"),
        (b"locked", "download_timeout", "fsync"),
        (b"locked", "download_timeout", "response_close"),
    ],
)
def test_download_verifies_and_cleans_failed_temporary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    payload: bytes,
    expected: str | None,
    late_stage: str | None,
) -> None:
    """下载须在同一总截止内完成大小、摘要与资源收尾，失败全部清理。"""

    clock = SimpleNamespace(now=0.0)

    class Response(_Response):
        """用可控时钟覆盖最后读取及响应关闭跨期，不实际等待。"""

        def read1(self, size: int | None = -1) -> bytes:
            block = super().read1(size)
            if not block and late_stage == "eof":
                clock.now = 300.0
            return block

        def close(self) -> None:
            super().close()
            if late_stage == "response_close":
                clock.now = 300.0

    response = Response(payload)
    if late_stage == "fsync":
        fsync = os.fsync

        def complete_fsync(descriptor: int) -> None:
            fsync(descriptor)
            clock.now = 300.0

        monkeypatch.setattr(os, "fsync", complete_fsync)

    class Opener:
        """返回当前参数指定的内存响应。"""

        addheaders: list[tuple[str, str]]

        def open(self, url: str, timeout: int) -> _Response:
            assert url == "https://files.example.test/a.whl" and timeout == 30
            assert self.addheaders == [("User-Agent", "lyraflock-assets/1")]
            return response

    monkeypatch.setattr(time, "monotonic", lambda: clock.now)
    monkeypatch.setattr(urllib.request, "build_opener", lambda *args: Opener())
    target = tmp_path / "payload"
    if expected is None:
        download.download_locked_file(_asset().url or "", target, digest=_asset().digest, maximum_bytes=10)
        assert target.read_bytes() == payload
    else:
        with pytest.raises(download.AssetDownloadError, match=expected):
            download.download_locked_file(_asset().url or "", target, digest=_asset().digest, maximum_bytes=10)
        assert not target.exists()
    assert response.closed


@pytest.mark.parametrize("url", [
    "https://different.example.test/file", "https://files.example.test:0/file",
    "https://files.example.test:invalid/file", "https://files.example.test:65536/file", "https://[invalid/file",
])
def test_unsafe_source_redirect_is_rejected(url: str) -> None:
    """来源、端口或地址语法不合规的跳转关闭响应，不能取得下载授权。"""
    response = io.BytesIO()
    with pytest.raises(download.AssetDownloadError, match="download_redirect_rejected"):
        download._LockedSourceRedirect("files.example.test").redirect_request(
            Request("https://files.example.test/file"),
            response,
            302,
            "redirect",
            HTTPMessage(),
            url,
        )
    assert response.closed


@pytest.mark.parametrize(
    "source,target",
    [
        ("github.com", "release-assets.githubusercontent.com"),
        ("huggingface.co", "cas-bridge.xethub.hf.co"),
        ("huggingface.co", "us.aws.cdn.hf.co"),
        ("huggingface.co", "us.gcp.cdn.hf.co"),
    ],
)
def test_locked_source_cdn_redirect_keeps_https(source: str, target: str) -> None:
    """官方大文件的精确 CDN 跳转可用，同时拒绝协议降级。"""
    handler = download._LockedSourceRedirect(source)
    request = Request(f"https://{source}/file")
    result = handler.redirect_request(request, io.BytesIO(), 302, "redirect", HTTPMessage(), f"https://{target}/file")
    assert result is not None and result.full_url == f"https://{target}/file"
    with pytest.raises(download.AssetDownloadError, match="download_redirect_rejected"):
        handler.redirect_request(request, io.BytesIO(), 302, "redirect", HTTPMessage(), f"http://{target}/file")


def test_dripping_download_obeys_total_deadline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """持续有字节但不结束的响应必须服从总截止并删除未完成临时文件。"""

    class DrippingResponse(_Response):
        """每次只返回一个字节，模拟不会触发闲置超时的滴流。"""

        def read1(self, size: int | None = -1) -> bytes:
            return b"x"

    class Opener:
        """提供始终未完成的响应。"""

        def open(self, url: str, timeout: int) -> DrippingResponse:
            return DrippingResponse()

    times = iter((0.0, 0.0, 301.0))
    monkeypatch.setattr(time, "monotonic", lambda: next(times))
    monkeypatch.setattr(urllib.request, "build_opener", lambda *args: Opener())
    target = tmp_path / "payload"
    with pytest.raises(download.AssetDownloadError, match="download_timeout"):
        download.download_locked_file("https://files.example.test/file", target, digest="a" * 64, maximum_bytes=100)
    assert not target.exists()


def test_development_group_reuses_explicit_runtime_wheelhouse(tmp_path: Path) -> None:
    """开发依赖的公共 wheel 可以直接从显式运行 wheelhouse 复制，无需重排已有资产。"""
    assets, source, runs = _roots(tmp_path)
    (source / "a.whl").write_bytes(b"locked")
    item = _asset(relative="dev-wheels/a.whl")
    result = module.prepare_files(
        [item],
        asset_root=assets,
        source_roots=[],
        run_root=runs,
        allow_download=False,
        source_group_roots={"dev-wheels": [source]},
    )
    assert result[0].status == "imported"


def test_http_error_closes_response_and_leaves_no_partial(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """HTTP 失败响应也必须关闭，不留下下载临时文件。"""
    response = io.BytesIO(b"server unavailable")

    class Opener:
        """用携带响应流的 HTTPError 模拟下载前失败。"""

        def open(self, url: str, timeout: int) -> None:
            raise urllib.error.HTTPError(url, 503, "unavailable", HTTPMessage(), response)

    monkeypatch.setattr(urllib.request, "build_opener", lambda *args: Opener())
    target = tmp_path / "partial"
    with pytest.raises(download.AssetDownloadError, match="download_http_error"):
        download.download_locked_file("https://files.example.test/file", target, digest="a" * 64, maximum_bytes=100)
    assert response.closed and not target.exists()


@pytest.mark.parametrize(("headers", "payload", "locked", "limit", "error"), (
    pytest.param(b"Transfer-Encoding: chunked\r\n", b"4\r\nab", b"abcd", 4, "download_failed", id="chunked-truncated"),
    pytest.param(b"Content-Length: 4\r\n", b"ab", b"ab", 4, "download_failed", id="length-truncated-matching-hash"),
    pytest.param(b"Content-Length: 2\r\n", b"ab", b"abcd", 4, "download_hash_mismatch", id="complete-short-content"),
    pytest.param(b"Content-Length: 4\r\n", b"abce", b"abcd", 4, "download_hash_mismatch", id="complete-wrong-hash"),
    pytest.param(b"", b"abcd", b"abcd", 4, None, id="close-delimited"),
    pytest.param(b"Content-Length: 4\r\n", b"abcd", b"abcd", 2, "download_size_exceeded", id="consumer-budget"),
))
def test_download_response_framing_preserves_failure_categories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, headers: bytes, payload: bytes, locked: bytes,
    limit: int, error: str | None,
) -> None:
    """截断不能因前缀摘要匹配而成功；完整正文仍按锁核验，失败只移除本次暂存。"""

    class Body(io.BytesIO):
        raw = SimpleNamespace(_sock=SimpleNamespace(settimeout=lambda _value: None))

    body = Body(b"HTTP/1.1 200 OK\r\n" + headers + b"\r\n" + payload)
    connection: Any = SimpleNamespace(makefile=lambda _mode: body)
    response = HTTPResponse(connection)
    response.begin()
    opener = SimpleNamespace(open=lambda *_args, **_kwargs: response)
    monkeypatch.setattr(urllib.request, "build_opener", lambda *_args: opener)
    target = tmp_path / "partial"

    def fetch() -> None:
        """按本例锁定摘要和预算读取同一真实响应。"""

        download.download_locked_file(
            "https://files.example.test/file", target, digest=hashlib.sha256(locked).hexdigest(), maximum_bytes=limit,
        )

    if error is None:
        fetch()
        assert target.read_bytes() == locked
    else:
        with pytest.raises(download.AssetDownloadError, match=f"^{error}$") as failure:
            fetch()
        if headers.startswith(b"Transfer-Encoding:"):
            assert isinstance(failure.value.__cause__, IncompleteRead)
        assert not target.exists()
    assert response.closed


@pytest.mark.parametrize("url", [
    "https://files.example.test:8443/file", "https://files.example.test:0/file",
    "https://files.example.test:invalid/file", "https://files.example.test:65536/file", "https://[invalid/file",
])
def test_initial_download_source_is_restricted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    """初始来源与重定向采用相同 HTTPS/443 限制，非法地址不得启动下载。"""
    monkeypatch.setattr(urllib.request, "build_opener", lambda *args: pytest.fail("非法来源不得创建网络客户端"))
    with pytest.raises(download.AssetDownloadError, match="download_source_invalid"):
        download.download_locked_file(
            url, tmp_path / "partial", digest="a" * 64, maximum_bytes=100
        )


def test_dataset_snapshot_reuses_shared_files_without_business_initialization(tmp_path: Path) -> None:
    """两平台共享同一资料身份；缺清单不就绪，原字节只复制一次且 prepared 声明保持。"""
    repository, source, manifest = _dataset_source(tmp_path)
    group = _lock_dataset_source(repository, source, manifest)
    other = planning.plan_groups(repository, platform="windows/amd64", modules=["datasets/sample"])[0]
    assert group == other and group.platform == "shared/noarch"
    assert not (repository / "docs").exists()
    assets, runs = tmp_path / "assets", tmp_path / "runs"
    assets.mkdir()
    runs.mkdir()
    assert module.status_group(group, asset_root=assets)[0].status == "metadata_missing"
    actual = materialization.materialize_group(group, repository, source)
    assert actual.input_id == group.input_id
    assert {item.relative_path for item in actual.files} == {
        "dataset-manifest.json", *(row["path"] for row in manifest["files"]),
    }
    for expected in ("imported", "ready"):
        results = module.prepare_group(actual, asset_root=assets, source_roots=(), run_root=runs,
                                       allow_download=False, source_group_roots={group.module: [source]})
        assert {result.status for result in results} == {expected}
    target = assets / actual.relative_root
    reread = materialization.materialize_group(group, repository, target)
    assert actual == reread
    for item in actual.files:
        assert (target / item.relative_path).read_bytes() == (source / item.relative_path).read_bytes()
    assert json.loads((target / "dataset-manifest.json").read_bytes())["state"] == "prepared"


@pytest.mark.parametrize(
    "fault", ["manifest_hash", "state", "business_zero", "evaluation", "reference", "upstream_port", "file", "extra"],
)
def test_dataset_snapshot_rejects_changed_identity_or_qualification_claim(tmp_path: Path, fault: str) -> None:
    """原摘要、prepared 资格和来源文件引用逐项拒绝漂移，不修补或覆盖已有现场。"""
    repository, source, manifest = _dataset_source(tmp_path)
    if fault == "state":
        manifest["state"] = "verified"
    elif fault == "business_zero":
        manifest["business_adoption_asserted"] = 0
    elif fault == "evaluation":
        manifest["evaluation_qualification_asserted"] = True
    elif fault == "reference":
        manifest["objects"][0]["rights_attachment"] = "unlisted-rights.json"
    elif fault == "upstream_port":
        manifest["objects"][0]["upstream_url"] = "https://example.test:65536/public.pdf"
    group = _lock_dataset_source(repository, source, manifest)
    if fault == "manifest_hash":
        with (source / "dataset-manifest.json").open("ab") as writer:
            writer.write(b"\n")
    elif fault == "file":
        (source / "objects/sample/excerpt.pdf").write_bytes(b"corrupt")
    elif fault == "extra":
        (source / "unlisted").mkdir()
    before = {p.relative_to(source).as_posix(): p.read_bytes() for p in source.rglob("*") if p.is_file()}
    with pytest.raises(AssetPreparationError):
        materialization.materialize_group(group, repository, source)
    assert before == {p.relative_to(source).as_posix(): p.read_bytes() for p in source.rglob("*") if p.is_file()}


def _component_preparation(tmp_path: Path) -> tuple[AssetGroup, Path, Path, Path, Path]:
    """用既有 OCI 夹具和原供管引用准备一组可独立改坏的来源。"""
    source, repository, assets, runs = (tmp_path / name for name in ("source", "repository", "assets", "runs"))
    for path in (source, repository, assets, runs):
        path.mkdir()
    candidate = _oci(source)
    index_digest = candidate["components"]["example"]["artifact"]["oci_index_digest"]
    reference = "example/image:1@" + index_digest
    _write(
        repository, "release/supply-chain.lock.json",
        json.dumps({"container_images": {"example": reference}}).encode(),
    )
    group = AssetGroup.from_inputs("linux/amd64", "backend/components", (), [
        AssetReference.from_value("release/supply-chain.lock.json", "container_images/example", reference)
    ])
    return group, repository, assets, runs, source


def test_build_components_project_original_bases_and_runtime_tools_without_application_components() -> None:
    """真实构建 owner 的两基础镜像去重，并只带构建所需 Restic；不读取 Git 提交。"""
    from scripts.knowledge_base.import_worker_image_build_inputs import read_import_worker_image_build_inputs_v1

    repository = REPOSITORY_ROOT
    locked = read_import_worker_image_build_inputs_v1(
        candidate_lock=repository / "docs/knowledge_base/contract/candidate-lock.json",
        version_manifest=repository / "docs/knowledge_base/contract/SHA256SUMS.txt",
    )
    group = planning.plan_groups(repository, platform="linux/amd64", modules=["knowledge-base/build-components"])[0]
    sources = oci_components.component_sources(group, repository)
    bases = [item for item in sources if item.index_digest is None]
    expected = {
        (image.base_image_reference, image.base_image_manifest_digest)
        for image in (locked.project, locked.parser)
    }
    assert len(bases) == len(expected)
    assert {item.manifest_digest for item in bases} == {digest for _, digest in expected}
    assert [item.component for item in sources if item.index_digest is not None] == [
        locked.project.runtime_tools.component_id,
    ]
    assert sources[-1].index_digest == locked.project.runtime_tools.oci_index_digest
    assert all(item.source_lock == "docs/knowledge_base/contract/candidate-lock.json" for item in group.references)
    assert not group.files


@pytest.mark.parametrize("fault", [
    "none", "manifest", "index", "competing_index", "competing_invalid", "competing_link",
])
def test_fixed_manifest_preparation_keeps_original_bytes_without_an_upstream_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str, symlink_path: Callable[..., None],
) -> None:
    """固定平台按原 manifest 核验；争用的本地 index 可格式不同，但指向和文件身份必须合法。"""
    group, repository, assets, runs, source = _component_preparation(tmp_path)
    descriptor = json.loads((source / "example/index.json").read_bytes())["manifests"][0]
    manifest_digest = descriptor["digest"]
    original = oci_components.ComponentSource(
        "example", "registry.example/image@" + manifest_digest, None, manifest_digest,
    )
    monkeypatch.setattr(oci_components, "component_sources", lambda *_args, **_kwargs: (original,))
    monkeypatch.setattr(oci_prepare, "component_sources", lambda *_args, **_kwargs: (original,))
    (source / "example/index.json").unlink()
    manifest_path = source / "example/blobs/sha256" / manifest_digest[7:]
    manifest_bytes = manifest_path.read_bytes()
    if fault == "manifest":
        manifest_path.write_bytes(b"damaged")
    elif fault == "index":
        descriptor["platform"]["architecture"] = "arm64"
        _write(assets / group.relative_root, "example/index.json", json.dumps({
            "schemaVersion": 2, "manifests": [descriptor],
        }).encode())
        manifest_path.unlink()
    target = assets / group.relative_root
    published: list[tuple[bytes, os.stat_result]] = []
    publish_original = module._publish

    def publish(staged: Path, root: Path, relative: str) -> None:
        if fault.startswith("competing_") and relative.endswith("/example/index.json"):
            document = json.loads(staged.read_bytes())
            if fault == "competing_invalid":
                document["manifests"][0]["platform"]["architecture"] = "arm64"
            raw = json.dumps(document, indent=2).encode()
            path = root / relative
            if fault == "competing_link":
                other = tmp_path / "competing-index"
                other.write_bytes(raw)
                symlink_path(path, other)
            else:
                path.write_bytes(raw)
            published.append((raw, path.lstat()))
        publish_original(staged, root, relative)

    monkeypatch.setattr(oci_prepare, "_publish", publish)
    expected_error = {
        "manifest": "hash_mismatch", "index": "oci_platform_ambiguous",
        "competing_invalid": "oci_platform_ambiguous", "competing_link": "asset_file_invalid",
    }.get(fault)
    with pytest.raises(AssetPreparationError, match=expected_error) if expected_error else nullcontext():
        actual = oci_prepare.prepare_component_group(
            group, repository, assets, runs, source_group_roots=[source], allow_download=expected_error is not None,
            oras_binary=lambda: pytest.fail("local fixed manifest preparation loaded ORAS"),
        )
    assert list(runs.iterdir()) == []
    if published:
        raw, before = published[0]
        path = target / "example/index.json"
        assert path.read_bytes() == raw
        assert os.path.samestat(path.lstat(), before)
    if expected_error:
        return
    assert (target / "example/blobs/sha256" / manifest_digest[7:]).read_bytes() == manifest_bytes
    index = json.loads((target / "example/index.json").read_bytes())
    assert index["manifests"][0]["digest"] == manifest_digest
    assert index["manifests"][0]["size"] == len(manifest_bytes)
    assert all(item.status == "ready" for item in module.status_group(actual, asset_root=assets))
    assert oci_prepare.prepare_component_group(group, repository, assets, runs) == actual


@pytest.mark.parametrize("member,collision", [
    (None, None), ("index.json", "same"), ("layer", "same"), ("oci-layout", "equivalent"),
    ("index.json", "different"), ("layer", "different"), ("oci-layout", "different"),
    ("layer", "symlink"), ("oci-layout", "hardlink"),
])
def test_oci_prepare_offline_reuses_layout_and_exact_raw_blobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, member: str | None, collision: str | None,
    symlink_path: Callable[..., None],
) -> None:
    """离线补层保留原 index；发布争用复核原摘要或布局语义，不覆盖同名坏件。"""
    group, repository, assets, runs, source = _component_preparation(tmp_path)
    digest = hashlib.sha256(b"layer").hexdigest()
    blob = source / f"example/blobs/sha256/{digest}"
    raw_root = tmp_path / "registry"
    _write(raw_root, f"{digest[:2]}/{digest}/data", blob.read_bytes())
    blob.unlink()
    selected = None if member is None else (
        f"{group.relative_root}/example/" + (f"blobs/sha256/{digest}" if member == "layer" else member)
    )
    original = module._publish
    published: list[tuple[Path, bytes, os.stat_result]] = []

    def publish(staged: Path, root: Path, relative: str) -> None:
        if relative == selected:
            raw = staged.read_bytes()
            if collision == "equivalent":
                raw = json.dumps(json.loads(raw), indent=2).encode()
            elif collision == "different":
                raw = b'{"imageLayoutVersion":"2.0.0"}' if member == "oci-layout" else b"x" + raw[1:]
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            if collision in {"symlink", "hardlink"}:
                other = tmp_path / "competitor"
                other.write_bytes(raw)
                if collision == "symlink":
                    symlink_path(path, other)
                else:
                    os.link(other, path)
            else:
                path.write_bytes(raw)
            published.append((path, raw, path.lstat()))
        original(staged, root, relative)

    monkeypatch.setattr(oci_prepare, "_publish", publish)
    expected_error = None if collision is None else {
        "different": "oci_layout_invalid" if member == "oci-layout" else "hash_mismatch",
        "symlink": "asset_file_invalid", "hardlink": "asset_file_invalid",
    }.get(collision)
    with pytest.raises(AssetPreparationError, match=expected_error) if expected_error else nullcontext():
        actual = oci_prepare.prepare_component_group(
            group, repository, assets, runs, source_group_roots=[source], source_blob_roots=[raw_root],
            oras_binary=lambda: pytest.fail("offline reuse loaded ORAS"),
        )
    assert list(runs.iterdir()) == []
    for path, raw, before in published:
        assert path.read_bytes() == raw and os.path.samestat(path.lstat(), before)
    if expected_error:
        return
    assert len(actual.files) == 5 and actual.input_id == group.input_id
    target = assets / group.relative_root
    assert (target / "example/index.json").read_bytes() == (source / "example/index.json").read_bytes()
    assert (target / f"example/blobs/sha256/{digest}").read_bytes() == b"layer"
    assert all(row.status == "ready" for row in module.status_group(actual, asset_root=assets))
    # 完整目标再次消费不需要此前来源存在，也不需要工具或网络。
    assert oci_prepare.prepare_component_group(group, repository, assets, runs) == actual


def test_oci_prepare_downloads_only_missing_blob_with_anonymous_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """两个组件的同一缺层只按原 digest 下载一次；已核原件复用且不使用用户认证配置。"""
    group, repository, assets, runs, source = _component_preparation(tmp_path)
    digest = hashlib.sha256(b"layer").hexdigest()
    (source / f"example/blobs/sha256/{digest}").unlink()
    _oci(source, "second")
    (source / f"second/blobs/sha256/{digest}").unlink()
    original = oci_components.component_sources(group, repository)[0]
    assert original.index_digest is not None
    values = {
        "example": "example/image:1@" + original.index_digest,
        "second": "example/other:1@" + original.index_digest,
    }
    _write(repository, "release/supply-chain.lock.json", json.dumps({"container_images": values}).encode())
    group = AssetGroup.from_inputs(group.platform, group.module, (), [
        AssetReference.from_value("release/supply-chain.lock.json", "container_images/" + name, value)
        for name, value in values.items()
    ])
    calls: list[tuple[str, ...]] = []
    configs: list[Path] = []

    def raw(client: Oras, arguments: list[str]) -> bytes:
        assert client.configuration is not None
        configs.append(client.configuration)
        assert json.loads(client.configuration.read_bytes()) == {"auths": {}}
        calls.append(tuple(arguments))
        assert arguments[:3] == ["blob", "fetch", "--output"]
        assert arguments[-1] == "registry-1.docker.io/example/image@sha256:" + digest
        Path(arguments[3]).write_bytes(b"layer")
        return b""

    monkeypatch.setattr(Oras, "raw", raw)
    actual = oci_prepare.prepare_component_group(
        group, repository, assets, runs, source_group_roots=[source], allow_download=True,
        oras_binary=lambda: Path("verified-oras"),
    )
    assert len(calls) == 1 and len(actual.files) == 10
    assert configs and all(not path.exists() for path in configs)
    assert list(runs.iterdir()) == []


@pytest.mark.parametrize("target_corrupt", [False, True])
def test_oci_prepare_never_downloads_over_corrupt_existing_bytes(tmp_path: Path, target_corrupt: bool) -> None:
    """损坏来源与损坏目标都拒绝；allow-download 不能把损坏解释为可替换缺件。"""
    group, repository, assets, runs, source = _component_preparation(tmp_path)
    digest = hashlib.sha256(b"layer").hexdigest()
    relative = f"example/blobs/sha256/{digest}"
    bad_root = assets / group.relative_root if target_corrupt else source
    _write(bad_root, relative, b"other")
    with pytest.raises(AssetPreparationError, match="hash_mismatch"):
        oci_prepare.prepare_component_group(
            group, repository, assets, runs, source_group_roots=[source], allow_download=True,
            oras_binary=lambda: pytest.fail("corrupt byte triggered download"),
        )
    assert (bad_root / relative).read_bytes() == b"other"
    assert list(runs.iterdir()) == []


@pytest.mark.parametrize("failure,expected", [
    ("registry_artifact_missing", "oci_source_missing"),
    ("registry_authentication_denied", "oci_source_permission_denied"),
    ("registry_operation_failed", "oci_source_transport_failed"),
])
def test_oci_prepare_preserves_registry_failure_kind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str, expected: str,
) -> None:
    """传输无法确证时不猜缺件，认证失败不会触发新的凭据或替代来源。"""
    group, repository, assets, runs, _ = _component_preparation(tmp_path)

    def raw(client: Oras, arguments: list[str]) -> bytes:
        assert arguments[:3] == ["manifest", "fetch", "--output"]
        assert client.configuration is not None
        raise DistributionError(failure)

    monkeypatch.setattr(Oras, "raw", raw)
    with pytest.raises(AssetPreparationError, match=expected):
        oci_prepare.prepare_component_group(
            group, repository, assets, runs, allow_download=True, oras_binary=lambda: Path("verified-oras"),
        )
    assert list(runs.iterdir()) == []


def test_oci_prepare_offline_missing_and_local_permission_are_distinct(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """缺件保持离线；本地打开无权限不退到网络。"""
    group, repository, assets, runs, source = _component_preparation(tmp_path)
    with pytest.raises(AssetPreparationError, match="oci_source_missing"):
        oci_prepare.prepare_component_group(
            group, repository, assets, runs, oras_binary=lambda: pytest.fail("offline started tool"),
        )
    original = regular_digest

    def denied(path: Path, **kwargs: Any) -> str:
        if path == source / "example/index.json":
            raise PermissionError("fixture denied")
        return original(path, **kwargs)

    monkeypatch.setattr(oci_prepare, "regular_digest", denied)
    with pytest.raises(AssetPreparationError, match="oci_source_permission_denied"):
        oci_prepare.prepare_component_group(
            group, repository, assets, runs, source_group_roots=[source], allow_download=True,
            oras_binary=lambda: pytest.fail("permission failure started tool"),
        )


def test_oci_prepare_rejects_wrong_platform_before_blob_fetch(tmp_path: Path) -> None:
    """原 index 本身锁定其它平台时保持失败，不能猜测或下载 Linux 镜像替代原身份。"""
    group, repository, assets, runs, source = _component_preparation(tmp_path)
    index_path = source / "example/index.json"
    document = json.loads(index_path.read_bytes())
    document["manifests"][0]["platform"]["architecture"] = "arm64"
    raw = json.dumps(document).encode()
    index_path.write_bytes(raw)
    reference = "example/image:1@sha256:" + hashlib.sha256(raw).hexdigest()
    _write(
        repository, "release/supply-chain.lock.json",
        json.dumps({"container_images": {"example": reference}}).encode(),
    )
    group = AssetGroup.from_inputs(group.platform, group.module, (), [
        AssetReference.from_value("release/supply-chain.lock.json", "container_images/example", reference)
    ])
    with pytest.raises(AssetPreparationError, match="oci_platform_ambiguous"):
        oci_prepare.prepare_component_group(
            group, repository, assets, runs, source_group_roots=[source], allow_download=True,
            oras_binary=lambda: pytest.fail("wrong platform started download"),
        )


def test_application_postgres_assets_use_locked_platform_manifest(tmp_path: Path) -> None:
    """应用数据库直接锁平台 manifest；离线准备不要求虚构 tag 或上游多平台 index。"""
    candidate = _oci(tmp_path, "application_postgres")
    digest = candidate["components"]["example"]["artifact"]["linux_amd64_manifest_digest"]
    reference = "127.0.0.1:18506/example/postgres@" + digest
    _write(tmp_path, "release/supply-chain.lock.json", json.dumps({
        "container_images": {"application_postgres": reference},
    }).encode())
    group = AssetGroup.from_inputs("linux/amd64", "backend/components", (), [
        AssetReference.from_value("release/supply-chain.lock.json", "container_images/application_postgres", reference),
    ])
    source, = oci_components.component_sources(group, tmp_path)
    assert source.reference == reference
    assert source.index_digest is None and source.manifest_digest == digest
    actual = oci_components.materialize_component_group(group, tmp_path, tmp_path)
    assert len(actual.files) == 5
    manifest = tmp_path / "application_postgres/blobs/sha256" / digest.removeprefix("sha256:")
    manifest.write_bytes(b"tampered manifest")
    with pytest.raises(AssetPreparationError, match="hash_mismatch"):
        oci_components.materialize_component_group(group, tmp_path, tmp_path)


def test_component_sources_apply_docker_default_namespace_once(tmp_path: Path) -> None:
    """短名、官方单名及显式 registry 都沿 Docker 标准规则，原 index 摘要不变。"""
    group, repository, _, _, _ = _component_preparation(tmp_path)
    digest = oci_components.component_sources(group, repository)[0].index_digest
    assert digest is not None
    for original, expected in (
        ("postgres:18.6-bookworm", "registry-1.docker.io/library/postgres"),
        ("restic/restic:0.19.1", "registry-1.docker.io/restic/restic"),
        ("docker.io/postgres:18.6-bookworm", "registry-1.docker.io/library/postgres"),
        ("ghcr.io/huggingface/text-embeddings-inference:1.9.3", "ghcr.io/huggingface/text-embeddings-inference"),
    ):
        reference = original + "@" + digest
        _write(repository, "release/supply-chain.lock.json", json.dumps({
            "container_images": {"example": reference}
        }).encode())
        selected = AssetGroup.from_inputs(group.platform, group.module, (), [
            AssetReference.from_value("release/supply-chain.lock.json", "container_images/example", reference)
        ])
        source = oci_components.component_sources(selected, repository)[0]
        assert source.reference == expected + "@" + digest
        assert source.index_digest == digest


@pytest.mark.parametrize(
    "fault", [
        "none", "manifest", "version", "builder", "state", "module", "file", "lock", "extra",
        "pointer", "main_module_missing", "main_module_mismatch",
        pytest.param("mode", marks=pytest.mark.skipif(os.name != "posix", reason="POSIX 执行权限")),
        pytest.param("mode_swap", marks=pytest.mark.skipif(os.name != "posix", reason="POSIX 执行权限")),
    ],
)
def test_go_cache_snapshot_keeps_source_lock_and_prepared_file_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    """Go 缓存只由原工具、镜像和清单物化，不能覆盖坏字节或宣称原生构建已通过。

    参数:
        tmp_path（Path）表示本节点独立的小型源码与缓存根。
        fault（str）表示原锁、清单或缓存成员的单点变化。
    """
    from scripts.assets.go_modules import materialize_go_cache_group, plan_go_cache_group

    repository, source = tmp_path / "repository", tmp_path / "source"
    spec = {
        "kind": "go-cache", "tool": "caddy", "builder_image": "gateway_builder",
        "build_module": "deploy/gateway", "platforms": ["linux/amd64"],
    }
    _write(repository, "scripts/assets/catalog.toml", (
        b'[platforms."linux/amd64"]\n[modules."backend/gateway-build"]\nkind = "go-cache"\n'
        b'tool = "caddy"\nbuilder_image = "gateway_builder"\nbuild_module = "deploy/gateway"\n'
        b'platforms = ["linux/amd64"]\n'
    ))
    _write(repository, "deploy/gateway/go.mod", b"module lyraflock.gateway.build\n")
    _write(repository, "deploy/gateway/go.sum", b"example.test/tool v2.11.4 h1:build-input\n")
    payloads = {
        "source/go.mod": b"module example.test/tool\n\ngo 1.26.0\n",
        "source/go.sum": b"example.test/dependency v1.0.0 h1:original-synthetic-fixture\n",
        "cache/download/example.test/dependency/@v/v1.0.0.mod": b"module example.test/dependency\n",
    }
    if fault != "main_module_missing":
        payloads["cache/download/example.test/tool/@v/v2.11.4.mod"] = (
            b"module example.test/tool\n\ngo 1.26.1\n" if fault == "main_module_mismatch"
            else payloads["source/go.mod"]
        )
    if fault == "lock":
        payloads["cache/download/example.test/dependency/@v/v1.0.0.lock"] = b""
    for name, content in payloads.items():
        _write(source, name, content)
    image = "golang:1.26.5@sha256:" + "a" * 64
    manifest = {
        "schema": "itsGoModuleCacheSnapshot/v1", "tool": "caddy", "platform": "linux/amd64",
        "state": "verified" if fault == "state" else "prepared", "builder_image": image,
        "upstream": {"module": "other.test/tool" if fault == "module" else "example.test/tool",
                     "version": "v2.11.4", "go_mod": "source/go.mod", "go_sum": "source/go.sum"},
        "files": [{"path": name, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data), "executable": False}
                  for name, data in payloads.items()],
    }
    raw = json.dumps(manifest).encode()
    _write(source, "go-cache-manifest.json", raw)
    source_tools = {"caddy": "2.11.4"}
    container_images = {"gateway_builder": image}
    supply = {
        "source_tools": source_tools, "container_images": container_images,
        "native_tools": {"caddy": {"version_source": "release/supply-chain.lock.json#/source_tools/caddy",
            "platforms": {"linux/amd64": {"manifest_sha256": hashlib.sha256(raw).hexdigest()}}}},
    }
    if fault == "pointer":
        native = supply["native_tools"]
        assert isinstance(native, dict)
        native["caddy"]["version_source"] = "release/supply-chain.lock.json#/other/caddy"
        supply["other"] = {"caddy": "2.11.4"}
    _write(repository, "release/supply-chain.lock.json", json.dumps(supply).encode())
    if fault == "pointer":
        with pytest.raises(AssetPreparationError, match="go_cache_lock_invalid"):
            plan_go_cache_group(repository, "linux/amd64", "backend/gateway-build", spec)
        return
    group = plan_go_cache_group(repository, "linux/amd64", "backend/gateway-build", spec)
    assert not group.files and len(group.references) == 5
    assert group == plan_go_cache_group(repository, "linux/amd64", "backend/gateway-build", spec)
    if fault == "version":
        source_tools["caddy"] = "2.11.5"
    elif fault == "builder":
        container_images["gateway_builder"] = "golang:1.26.5@sha256:" + "b" * 64
    if fault in {"version", "builder"}:
        _write(repository, "release/supply-chain.lock.json", json.dumps(supply).encode())
        assert plan_go_cache_group(repository, "linux/amd64", "backend/gateway-build", spec).input_id != group.input_id
    elif fault == "manifest":
        _write(source, "go-cache-manifest.json", raw + b"\n")
    elif fault == "file":
        _write(source, "source/go.mod", b"corrupted")
    elif fault == "extra":
        _write(source, "unlisted.txt", b"extra")
    if fault in {"mode", "mode_swap"}:
        target = source / "cache/download/example.test/dependency/@v/v1.0.0.mod"
        target.chmod(0o755)
        original = consume_stable_regular_file

        def consume(path: Path, **kwargs: Any) -> Any:
            observed = original(path, **kwargs)
            if fault == "mode_swap" and path == target:
                replacement = tmp_path / "replacement"
                replacement.write_bytes(b"changed")
                replacement.chmod(0o600)
                replacement.replace(path)
            return observed

        monkeypatch.setattr(module, "consume_stable_regular_file", consume)
        monkeypatch.setattr(locked_inputs, "consume_stable_regular_file", consume)
    if fault == "none":
        actual = materialize_go_cache_group(group, repository, source)
        assert actual.input_id == group.input_id
        assert {item.relative_path for item in actual.files} == {*payloads, "go-cache-manifest.json"}
        assert materialization.materialize_group(group, repository, source) == actual
        from scripts.assets.dependency_inputs import source_dependency_context

        assets = tmp_path / "assets"
        selected = assets / group.relative_root
        selected.parent.mkdir(parents=True)
        original_identity = (source.stat().st_dev, source.stat().st_ino)
        source.rename(selected)
        assert source_dependency_context(
            repository, assets, ("caddy",), builder_images=("gateway_builder",),
        ) == selected
        assert (selected.stat().st_dev, selected.stat().st_ino) == original_identity
        with pytest.raises(AssetPreparationError, match="source_dependency_selection_invalid"):
            source_dependency_context(repository, assets, ("other-tool",), builder_images=("gateway_builder",))
        with pytest.raises(AssetPreparationError, match="source_dependency_selection_invalid"):
            source_dependency_context(repository, assets, ("caddy",), builder_images=("other-builder",))
    else:
        before = {p.relative_to(source).as_posix(): p.read_bytes() for p in source.rglob("*") if p.is_file()}
        reason = "native_source_mode_mismatch" if fault in {"mode", "mode_swap"} else None
        with pytest.raises(AssetPreparationError, match=reason):
            materialize_go_cache_group(group, repository, source)
        if fault == "mode_swap":
            before[target.relative_to(source).as_posix()] = b"changed"
        assert before == {p.relative_to(source).as_posix(): p.read_bytes() for p in source.rglob("*") if p.is_file()}
