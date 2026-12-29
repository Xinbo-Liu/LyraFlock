"""验证离线制品的来源绑定、索引、成员传输和发布核验。"""

from __future__ import annotations

import concurrent.futures
import hashlib
import http.client
import io
import json
import os
import subprocess
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from threading import Barrier, Event, Lock, Thread
from types import SimpleNamespace
from typing import Any

import pytest

from scripts.assets import __main__ as cli
from scripts.assets import distribution, package_inputs, runtime
from scripts.assets import files as asset_files
from scripts.assets.groups import AssetFile, AssetGroup, AssetReference
from scripts.assets.locked_inputs import AssetPreparationError
from scripts.common.repository_layout import REPOSITORY_ROOT
from scripts.common.stable_file_input import consume_stable_regular_file
from tests.unit.deployment.artifacts.asset_test_support import _PRODUCT_VERSION, _group, _index, _Registry, _write


@pytest.mark.parametrize("index_flag", ["assume-unchanged", "skip-worktree"])
def test_source_identity_checks_hidden_worktree_without_changing_index_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, index_flag: str,
) -> None:
    """同一索引标记下依次核对未变、修改和删除的文件，普通读取始终返回原提交。"""
    for name in tuple(os.environ):
        if name.upper().startswith("GIT_"):
            monkeypatch.delenv(name)
    git_home = tmp_path.parent / (tmp_path.name + "-git-home")
    git_home.mkdir()
    monkeypatch.setenv("HOME", str(git_home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(git_home))

    def git(*arguments: str) -> bytes:
        """运行本例实际断言的 Git 协议，保留路径字节与 NUL 分隔符。"""
        return subprocess.run(
            ["git", "-C", str(tmp_path), *arguments], check=True, capture_output=True,
        ).stdout

    git("init", "--quiet")
    git("config", "core.autocrlf", "false")
    filename = "inputs/lock file.txt" if os.name == "nt" else "inputs/lock\r\nfile\t.txt"
    tracked = _write(tmp_path, filename, b"committed\n")
    git("add", "--", filename)
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false",
        "commit", "--quiet", "-m", "source")
    commit = git("rev-parse", "HEAD").decode("utf-8").removesuffix("\n")
    git("update-index", f"--{index_flag}", "--", filename)
    initial_flags = git("ls-files", "-v", "-z")

    def check_identity(*, clean: bool) -> None:
        assert distribution.source_identity(tmp_path, clean=False) == commit
        if clean:
            assert distribution.source_identity(tmp_path, clean=True) == commit
        else:
            with pytest.raises(package_inputs.DistributionError, match="^source_not_clean$"):
                distribution.source_identity(tmp_path, clean=True)
        assert git("ls-files", "-v", "-z") == initial_flags

    check_identity(clean=True)
    tracked.write_bytes(b"uncommitted\n")
    check_identity(clean=False)
    tracked.unlink()
    check_identity(clean=False)


@pytest.mark.parametrize("redirect", ("environment", "configuration", "worktree", "replace"))
def test_source_identity_stays_bound_to_requested_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, redirect: str,
) -> None:
    """来源、标签及干净状态绑定请求检出的原始对象，环境、工作树配置和替换引用不能换绑它。"""
    for name in tuple(os.environ):
        if name.upper().startswith("GIT_"):
            monkeypatch.delenv(name)
    git_home = tmp_path / "git-home"
    git_home.mkdir()
    monkeypatch.setenv("HOME", str(git_home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(git_home))
    environment = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}

    def git(root: Path, *arguments: str) -> str:
        return subprocess.run(
            ("git", "-C", str(root), *arguments), env=environment,
            check=True, capture_output=True, text=True,
        ).stdout.strip()

    requested, other = (tmp_path / name for name in ("requested", "other"))
    commits: dict[Path, str] = {}
    for root in (requested, other) if redirect in {"environment", "worktree"} else (requested,):
        root.mkdir()
        git(root, "init", "--quiet")
        git(root, "config", "core.autocrlf", "false")
        git(root, "config", "remote.origin.url", f"https://github.com/example/{root.name}.git")
        _write(root, "lock", b"committed\n")
        git(root, "add", "lock")
        git(root, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false",
            "commit", "--quiet", "-m", root.name)
        commits[root] = git(root, "rev-parse", "HEAD")
        git(root, "tag", f"v{_PRODUCT_VERSION}")
    linked = tmp_path / "linked"
    git(requested, "worktree", "add", "--quiet", "--detach", str(linked), commits[requested])
    if redirect == "environment":
        monkeypatch.setenv("GIT_DIR", str(other / ".git"))
        monkeypatch.setenv("GIT_WORK_TREE", str(other))
    elif redirect == "configuration":
        monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
        monkeypatch.setenv("GIT_CONFIG_KEY_0", "url.https://github.com/other/.insteadOf")
        monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://github.com/example/")
    elif redirect == "worktree":
        git(requested, "config", "core.worktree", str(other))
    elif redirect == "replace":
        (requested / "lock").write_bytes(b"replacement\n")
        git(requested, "add", "lock")
        git(requested, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false",
            "commit", "--quiet", "-m", "replacement")
        replacement = git(requested, "rev-parse", "HEAD")
        git(requested, "update-ref", "HEAD", commits[requested])
        git(requested, "replace", commits[requested], replacement)
    if redirect != "replace":
        (requested / "lock").write_bytes(b"uncommitted\n")
    alias = requested / ".." / requested.name

    with pytest.raises(package_inputs.DistributionError, match="^source_not_clean$"):
        distribution.source_identity(alias, clean=True)
    assert distribution.source_identity(alias) == commits[requested]
    assert distribution.repository_identity(alias) == "example/requested"
    assert distribution.selected_release(alias, f"v{_PRODUCT_VERSION}") == (
        f"v{_PRODUCT_VERSION}", commits[requested],
    )
    assert distribution.source_identity(linked / ".." / linked.name, clean=True) == commits[requested]
    if redirect == "replace":
        assert git(requested, "replace", "--list") == commits[requested]


@pytest.mark.parametrize(
    ("remote", "explicit"),
    (
        ("https://github.com/example/project.git", None),
        ("git@github.com:example/project.git", "EXAMPLE/PROJECT"),
    ),
)
def test_repository_identity_uses_current_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, remote: str, explicit: str | None,
) -> None:
    """发布归属来自当前检出的 origin，大小写不同的同一显式身份可规范化。"""
    monkeypatch.setattr(distribution, "_git", lambda root, *args: remote)
    assert distribution.repository_identity(tmp_path, explicit) == "example/project"


@pytest.mark.parametrize(
    ("remote", "explicit", "error"),
    (
        ("https://github.com/example/project.git", "other/project", "repository_mismatch"),
        ("https://user:token@github.com/example/project.git", None, "repository_invalid"),
        ("https://github.com/example/project.git", "invalid", "repository_invalid"),
    ),
)
def test_repository_identity_rejects_other_target_or_invalid_origin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, remote: str, explicit: str | None, error: str,
) -> None:
    """显式参数不能把索引和私有包指向与源码 origin 不同的仓库。"""
    monkeypatch.setattr(distribution, "_git", lambda root, *args: remote)
    with pytest.raises(package_inputs.DistributionError, match=f"^{error}$"):
        distribution.repository_identity(tmp_path, explicit)


@pytest.mark.parametrize("explicit", (False, True))
def test_product_release_selection_uses_one_product_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, explicit: bool,
) -> None:
    """默认产品标签来自所选源码身份，显式标签同样不搜索最近的资源发行。"""
    identity = json.loads((REPOSITORY_ROOT / "release/current.json").read_text(encoding="utf-8"))
    identity["release_version"] = _PRODUCT_VERSION
    _write(tmp_path, "release/current.json", distribution.canonical_bytes(identity))
    calls: list[tuple[str, ...]] = []

    def git(root: Path, *arguments: str) -> str:
        assert root == tmp_path
        calls.append(arguments)
        assert arguments == ("rev-parse", f"refs/tags/v{_PRODUCT_VERSION}^{{commit}}")
        return "a" * 40

    monkeypatch.setattr(distribution, "_git", git)
    assert distribution.selected_release(tmp_path, f"v{_PRODUCT_VERSION}" if explicit else None) == (
        f"v{_PRODUCT_VERSION}", "a" * 40,
    )
    assert len(calls) == 1
    with pytest.raises(package_inputs.DistributionError, match="^release_tag_invalid$"):
        distribution.selected_release(tmp_path, "assets-" + "a" * 40)
    assert len(calls) == 1


def test_local_release_index_is_bound_without_git_or_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """显式本地索引在无源码检出和网络时仍按固定产品、提交和成员身份解析。"""
    document = _index(_group())
    index = _write(tmp_path, "medium/index.json", distribution.canonical_bytes(document))

    def unavailable(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("本地固定描述不得查 Git、凭据或网络")

    monkeypatch.setattr(distribution, "_git", unavailable)
    monkeypatch.setattr(distribution, "credential", unavailable)
    monkeypatch.setattr(distribution.GitHub, "request", unavailable)
    assert package_inputs.load_local_index(index) == document
    assert cli.main(["status", "--source-root", str(tmp_path / "absent"), "--index", str(index)]) == 0
    assert json.loads(capsys.readouterr().out) == {"status": "available", "index": document}
    for source, repository in (("c" * 40, None), (None, "another/project")):
        with pytest.raises(package_inputs.DistributionError, match="release_index_invalid"):
            package_inputs.load_local_index(index, source=source, repository=repository)


def test_product_index_requires_product_identity_and_installation_records(tmp_path: Path) -> None:
    """固定产品索引必须包含产品版本与安装制品，缺失字段不能由当前源码补猜。"""
    document = _index(_group())
    document["schema"] = "lyraflockOfflineDistribution/v1"
    del document["release_version"], document["artifacts"]
    index = _write(tmp_path, "legacy/index.json", distribution.canonical_bytes(document))
    with pytest.raises(package_inputs.DistributionError, match="release_index_invalid"):
        package_inputs.load_local_index(index)


@pytest.mark.parametrize("mutation", (
    "field", "schema", "version", "source", "artifact", "self", "reference", "repository_type", "source_type",
))
def test_product_index_rejects_unknown_fields_and_unbound_artifacts(mutation: str) -> None:
    """版本化索引拒绝未知扩展、坏身份及无法闭合或自引用的附件描述。"""
    document = _index(_group())
    if mutation == "field":
        document["site"] = {"hostname": "site-fixture.invalid"}
    elif mutation == "schema":
        document["schema"] = "lyraflockOfflineDistribution/v999"
    elif mutation == "version":
        document["release_version"] = "latest"
    elif mutation == "source":
        document["source_commit"] = "a" * 39
    elif mutation == "repository_type":
        document["repository"] = ["example/project"]
    elif mutation == "source_type":
        document["source_commit"] = None
    elif mutation == "reference":
        document["groups"][0]["artifact"] = "ghcr.io/example/project-assets@sha256:invalid:sha256:" + "b" * 64
    else:
        document["artifacts"] = [{
            "name": "index.json" if mutation == "self" else "runtime.tar.gz",
            "kind": "bootstrap", "size_bytes": True if mutation == "artifact" else 4,
            "sha256": "b" * 64,
        }]
    with pytest.raises(package_inputs.DistributionError, match="release_index_invalid"):
        package_inputs.validate_index(distribution.canonical_bytes(document))


def test_product_package_index_requires_a_frozen_description_member() -> None:
    """包归档与其独立描述按摘要闭合，描述字段不能夹带现场扩展。"""
    document = _index(_group())
    document["artifacts"] = [
        {"name": "package.json", "kind": "package-description", "size_bytes": 4, "sha256": "c" * 64},
        {"name": "runtime.tar.gz", "kind": "runtime-package", "size_bytes": 8, "sha256": "d" * 64,
         "description_sha256": "c" * 64, "modules": ["backend/runtime"],
         "platform": {"os": "linux", "architecture": "amd64", "runtime_mode": "container"}},
    ]
    assert package_inputs.validate_index(
        distribution.canonical_bytes(document), repository="example/project", source="a" * 40,
    ) == document
    document["artifacts"][1]["description_sha256"] = "e" * 64
    with pytest.raises(package_inputs.DistributionError, match="release_index_invalid"):
        package_inputs.validate_index(
            distribution.canonical_bytes(document), repository="example/project", source="a" * 40,
        )
    document["artifacts"][1]["description_sha256"] = "c" * 64
    document["artifacts"][1]["platform"]["hostname"] = "site-fixture.invalid"
    with pytest.raises(package_inputs.DistributionError, match="release_index_invalid"):
        package_inputs.validate_index(
            distribution.canonical_bytes(document), repository="example/project", source="a" * 40,
        )


@pytest.mark.parametrize("mutation", ("empty", "orphan", "variant", "platform", "summaries"))
def test_product_index_closes_package_variants_and_supported_platforms(mutation: str) -> None:
    """产品索引必须有标准包，描述一一对应，不接受同变体多份内容或未知平台模式。"""

    document = _index(_group())
    artifacts = document["artifacts"]
    if mutation == "empty":
        document["artifacts"] = []
    elif mutation == "orphan":
        artifacts.append({"name": "orphan.json", "kind": "package-description", "size_bytes": 4, "sha256": "e" * 64})
    elif mutation == "variant":
        artifacts.extend([
            {"name": "other.json", "kind": "package-description", "size_bytes": 4, "sha256": "e" * 64},
            {**artifacts[1], "name": "other.tar.gz", "description_sha256": "e" * 64},
        ])
    elif mutation == "platform":
        artifacts[1]["platform"]["architecture"] = "arm64"
    else:
        artifacts.extend({"name": f"summary-{index}.json", "kind": "verification-summary",
                          "size_bytes": 4, "sha256": "e" * 64} for index in range(2))
    with pytest.raises(package_inputs.DistributionError, match="release_index_invalid"):
        package_inputs.validate_index(
            distribution.canonical_bytes(document), repository="example/project", source="a" * 40,
        )


@pytest.mark.parametrize(
    ("item_count", "average_bytes", "cpu_count", "expected"),
    (
        (0, None, 64, 1),
        (7, 8 * 1024**3, 64, 1),
        (8, None, 64, 1),
        (8, 767 * 1024, 64, 1),
        (8, 768 * 1024, 1, 1),
        (8, 768 * 1024, 2, 2),
        (8, 768 * 1024, 64, 4),
        (64, 8 * 1024**3, None, 1),
    ),
)
def test_asset_status_worker_count_is_bounded_and_skips_small_batches(
    monkeypatch: pytest.MonkeyPatch,
    item_count: int,
    average_bytes: int | None,
    cpu_count: int | None,
    expected: int,
) -> None:
    """小文件批次保持串行；实际大文件只按可见 CPU 在固定上限内并发。"""

    monkeypatch.setattr(os, "cpu_count", lambda: cpu_count)
    assert asset_files._status_file_worker_count(item_count, average_bytes=average_bytes) == expected


def test_asset_status_parallel_read_preserves_input_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """大批次确实并发执行独立只读核验，但结果仍严格保持规划输入顺序。"""

    files = tuple(
        AssetFile(f"member-{index}.bin", hashlib.sha256(str(index).encode()).hexdigest())
        for index in range(8)
    )
    rendezvous = Barrier(2, timeout=2)
    calls: list[str] = []
    lock = Lock()

    def observe(item: AssetFile, *, asset_root: Path, enforce_non_executable: bool) -> asset_files.AssetResult:
        assert asset_root == tmp_path
        assert not enforce_non_executable
        with lock:
            calls.append(item.relative_path)
        if item.relative_path in {"member-0.bin", "member-1.bin"}:
            rendezvous.wait()
        return asset_files.AssetResult(item.relative_path, "ready")

    monkeypatch.setattr(os, "cpu_count", lambda: 2)
    monkeypatch.setattr(asset_files, "_status_batch_average_bytes", lambda *_args, **_kwargs: 768 * 1024)
    monkeypatch.setattr(asset_files, "_status_file_result", observe)

    results = asset_files.status_files(files, asset_root=tmp_path)

    assert len(calls) == len(files)
    assert [result.relative_path for result in results] == [item.relative_path for item in files]
    assert all(result.status == "ready" for result in results)


def test_asset_status_small_files_do_not_open_thread_pool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """大量小文件仍走原串行路径，避免线程调度使 npm 类缓存回读更慢。"""

    files = tuple(
        AssetFile(f"member-{index}.bin", hashlib.sha256(b"x").hexdigest(), maximum_bytes=1)
        for index in range(16)
    )
    for item in files:
        _write(tmp_path, item.relative_path, b"x")
    path_calls = 0
    real_path = asset_files.asset_path

    def observe_path(root: Path, relative: str, *, create_parent: bool = False) -> Path:
        nonlocal path_calls
        path_calls += 1
        return real_path(root, relative, create_parent=create_parent)

    def unexpected_executor(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("small file batch must stay sequential")

    monkeypatch.setattr(asset_files, "asset_path", observe_path)
    monkeypatch.setattr(concurrent.futures, "ThreadPoolExecutor", unexpected_executor)

    results = asset_files.status_files(files, asset_root=tmp_path)

    assert path_calls == len(files)
    assert all(result.status == "ready" for result in results)


def test_asset_status_coarse_bounds_do_not_add_size_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """npm 类粗粒度容量上界不触发第二轮路径扫描，完整校验仍只执行一次。"""

    files = tuple(
        AssetFile(f"member-{index}.bin", hashlib.sha256(b"x").hexdigest(), maximum_bytes=256 * 1024**2)
        for index in range(8)
    )
    for item in files:
        _write(tmp_path, item.relative_path, b"x")
    path_calls = 0
    real_path = asset_files.asset_path

    def observe_path(root: Path, relative: str, *, create_parent: bool = False) -> Path:
        nonlocal path_calls
        path_calls += 1
        return real_path(root, relative, create_parent=create_parent)

    monkeypatch.setattr(asset_files, "asset_path", observe_path)

    results = asset_files.status_files(files, asset_root=tmp_path)

    assert path_calls == len(files)
    assert all(result.status == "ready" for result in results)


class _GitHub(distribution.GitHub):
    """仅提供当前 Release 的内存响应，并记录是否重复取得索引。"""

    def __init__(self, raw: bytes) -> None:
        """保留 raw 索引原字节，不创建真实网络连接。"""
        self.raw = raw
        self.calls: list[str] = []

    def json(self, path: str, *, method: str = "GET", document: Any = None) -> Any:
        """按 path 提供来源提交或已发布附件登记，其余请求直接失败。"""
        self.calls.append(path)
        if path.startswith("/commits/"):
            return {"sha": "a" * 40}
        assert path.startswith("/releases/tags/")
        return {"tag_name": f"v{_PRODUCT_VERSION}", "draft": False, "prerelease": False,
                "assets": [{"name": "index.json", "id": 1}]}

    def request(self, path: str, **kwargs: Any) -> bytes:
        """记录附件 path 读取并返回原字节，不执行认证或下载。"""
        self.calls.append(path)
        assert path == "/releases/assets/1"
        return self.raw


def _component_fixture(source: Path, *, mutation: str) -> tuple[AssetGroup, dict[str, bytes]]:
    """生成一个带原锁的五文件 OCI 闭包；mutation 仅用于破坏内层摘要或平台。"""
    _write(source, "scripts/assets/catalog.toml", b'[modules."knowledge-base/components"]\nkind = "components"\n')
    layer = b"data"
    config = distribution.canonical_bytes({
        "os": "linux", "architecture": "arm64" if mutation == "platform" else "amd64",
    })

    def descriptor(payload: bytes, kind: str) -> dict[str, Any]:
        return {"mediaType": "application/vnd.oci.image." + kind, "size": len(payload),
                "digest": "sha256:" + hashlib.sha256(payload).hexdigest()}

    manifest = distribution.canonical_bytes({
        "schemaVersion": 2, "config": descriptor(config, "config.v1+json"),
        "layers": [descriptor(layer, "layer.v1.tar")],
    })
    manifest_descriptor = descriptor(manifest, "manifest.v1+json")
    index = distribution.canonical_bytes({
        "schemaVersion": 2,
        "manifests": [{**manifest_descriptor, "platform": {"os": "linux", "architecture": "amd64"}}],
    })
    artifact = {
        "kind": "oci_image", "oci_index_digest": "sha256:" + hashlib.sha256(index).hexdigest(),
        "reference": "example.invalid/fixtures/tiny:1",
        "linux_amd64_manifest_digest": manifest_descriptor["digest"],
    }
    candidate = distribution.canonical_bytes({
        "document_version": "fixture", "components": {"tiny": {"artifact": artifact}},
    })
    _write(source, "docs/knowledge_base/contract/candidate-lock.json", candidate)
    _write(source, "docs/knowledge_base/contract/SHA256SUMS.txt",
           (hashlib.sha256(candidate).hexdigest() + "  candidate-lock.json\n").encode())
    _write(source, "release/current.json", b'{"module_versions":{"knowledge_base_contract":"fixture"}}')
    reference = AssetReference(
        "docs/knowledge_base/contract/candidate-lock.json", "components/tiny/artifact",
        hashlib.sha256(distribution.canonical_bytes(artifact)).hexdigest(),
    )
    group = AssetGroup.from_inputs("linux/amd64", "knowledge-base/components", (), [reference])
    members = {
        "tiny/index.json": index, "tiny/oci-layout": b'{"imageLayoutVersion":"1.0.0"}',
        "tiny/blobs/sha256/" + hashlib.sha256(manifest).hexdigest(): manifest,
        "tiny/blobs/sha256/" + hashlib.sha256(config).hexdigest(): config,
        "tiny/blobs/sha256/" + hashlib.sha256(layer).hexdigest(): b"evil" if mutation == "layer" else layer,
    }
    return group, members


@pytest.mark.parametrize("mutation", ["none", "layer", "platform"])
def test_cold_component_pull_derives_closure_from_original_oci_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mutation: str,
) -> None:
    """冷缓存先从原 OCI 锁展开闭包；传输摘要正确也不能授权内层损坏或错误平台。"""
    source, assets = tmp_path / "source", tmp_path / "assets"
    assets.mkdir()
    group, members = _component_fixture(source, mutation=mutation)
    registry = _Registry(group, members)
    args = cli._parser().parse_args([
        "prepare", "--source-root", str(source), "--asset-root", str(assets), "--online",
    ])
    monkeypatch.setattr(cli.Preparation, "network", lambda self: (_index(group), registry))
    monkeypatch.setattr(cli, "select_artifact", lambda index, selected: registry.reference)
    with ExitStack() as stack:
        preparation = cli.Preparation(args, stack)
        if mutation == "none":
            materialized, statuses = preparation.prepare(group)
            assert statuses and all(item["status"] == "ready" for item in statuses)
            assert materialized.input_id == group.input_id
            assert {item.relative_path for item in materialized.files} == set(members)
            for name, raw in members.items():
                assert (assets / group.relative_root / name).read_bytes() == raw
            assert preparation.prepare(group)[1] == statuses
        else:
            with pytest.raises((package_inputs.DistributionError, AssetPreparationError)):
                preparation.prepare(group)
            assert not (assets / group.relative_root).exists()
    assert sum("--output" in call for call in registry.calls) == len(registry.blobs) - 1


def test_release_index_reuses_bytes_and_rejects_corruption(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """索引只首次取得；重复在线调用与本地损坏都不得重新传输。"""
    monkeypatch.setattr(distribution, "selected_release", lambda *args: (f"v{_PRODUCT_VERSION}", "a" * 40))
    client = _GitHub(distribution.canonical_bytes(_index(_group())))

    def load() -> dict[str, Any]:
        return distribution.load_index(
            tmp_path, tmp_path, repository="example/project", release=None, online=True, github=client,
        )

    first = load()
    calls = client.calls.copy()
    assert load() == first
    assert client.calls == calls
    cached = next(tmp_path.rglob("index.json"))
    cached.write_bytes(b"corrupt")
    with pytest.raises(package_inputs.DistributionError, match="release_index_invalid"):
        load()
    assert cached.read_bytes() == b"corrupt"
    assert client.calls == calls


@pytest.mark.parametrize("field, value", (("draft", None), ("prerelease", 0), ("tag_name", "v0.0.0")))
def test_release_index_requires_explicit_formal_state_before_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str, value: object,
) -> None:
    """未知状态、伪布尔值和错误标签不能被当作正式发行下载或缓存。"""
    monkeypatch.setattr(distribution, "selected_release", lambda *args: (f"v{_PRODUCT_VERSION}", "a" * 40))
    client = _GitHub(distribution.canonical_bytes(_index(_group())))
    original = client.json

    def metadata(path: str, **kwargs: Any) -> Any:
        result = original(path, **kwargs)
        if path.startswith("/releases/tags/"):
            result[field] = value
        return result

    monkeypatch.setattr(client, "json", metadata)
    with pytest.raises(package_inputs.DistributionError, match="^release_not_published$"):
        distribution.load_index(
            tmp_path, tmp_path, repository="example/project", release=None, online=True, github=client,
        )
    assert not any(path.startswith("/releases/assets/") for path in client.calls)
    assert not (tmp_path / ".releases").exists()


def test_product_index_cache_preserves_the_current_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """产品索引只消费其合同目录中的固定字节，其他缓存位置不替代当前输入。"""
    product = _index(_group())
    source = "a" * 40
    tag = f"v{_PRODUCT_VERSION}"
    unrelated = _write(tmp_path, f".releases/example/project/{source}/index.json", b"unrelated cached data")
    monkeypatch.setattr(distribution, "selected_release", lambda root, explicit: (tag, source))
    client = _GitHub(distribution.canonical_bytes(product))
    assert distribution.load_index(
        tmp_path, tmp_path, repository="example/project", release=tag, online=True, github=client,
    ) == product
    assert unrelated.read_bytes() == b"unrelated cached data"
    assert sum(path.startswith("/releases/assets/") for path in client.calls) == 1


@pytest.mark.parametrize("field", ["source_commit", "repository", "module", "platform", "lock"])
def test_index_cannot_substitute_source_or_selected_group(field: str) -> None:
    """替换来源、平台、用途或原锁片段不能沿用原组的固定发布引用。"""
    group = _group()
    document = _index(group)
    if field in {"source_commit", "repository"}:
        document[field] = "c" * 40 if field == "source_commit" else "example/other"
    elif field == "lock":
        group = AssetGroup.from_inputs(
            group.platform, group.module, group.files, [replace(group.references[0], digest="c" * 64)],
        )
    else:
        document["groups"][0][field] = "other"
    with pytest.raises(package_inputs.DistributionError):
        validated = package_inputs.validate_index(
            distribution.canonical_bytes(document), repository="example/project", source="a" * 40,
        )
        package_inputs.select_artifact(validated, group)


def test_same_group_never_retransfers_or_repairs_corrupt_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同组先下载一次，后续仅核字节；损坏目标原样保留且不再次请求 registry。"""
    group = _group()
    registry = _Registry(group, {"member.dat": b"original"})
    assets = tmp_path / "assets"
    assets.mkdir()
    args = cli._parser().parse_args(["prepare", "--asset-root", str(assets), "--online"])
    monkeypatch.setattr(cli.Preparation, "network", lambda self: (_index(group), registry))
    monkeypatch.setattr(cli, "select_artifact", lambda index, selected: registry.reference)
    with ExitStack() as stack:
        preparation = cli.Preparation(args, stack)
        assert preparation.prepare(group)[1][0]["status"] == "ready"
        target = assets / group.relative_root / "member.dat"
        first = target.stat()
        assert preparation.prepare(group)[1][0]["status"] == "ready"
        assert target.stat().st_mtime_ns == first.st_mtime_ns
        target.write_bytes(b"changed!")
        assert preparation.prepare(group)[1][0]["status"] == "hash_mismatch"
        assert target.read_bytes() == b"changed!"
    assert sum("--output" in call for call in registry.calls) == 1
    with pytest.raises(package_inputs.DistributionError, match="asset_hash_mismatch"):
        distribution.push_group(registry, "example/project", group, assets)
    target.write_bytes(b"original")
    assert distribution.push_group(registry, "example/project", group, assets) == registry.reference
    assert all(call[1] == "fetch" for call in registry.calls)


@pytest.mark.parametrize("url", [
    "http://api.github.com/a", "https://other.example/a", "https://api.github.com:444/a",
    "https://api.github.com:0/a", "https://release-assets.githubusercontent.com:0/a",
    "https://api.github.com:invalid/a", "https://api.github.com:65536/a", "https://[invalid/a",
])
def test_release_redirect_rejects_downgrade_and_other_hosts(url: str) -> None:
    """响应不能改变授权来源；拒绝跳转时也关闭本次响应。"""
    request = urllib.request.Request("https://api.github.com/a", headers={"Authorization": "Bearer synthetic"})
    response = io.BytesIO()
    with pytest.raises(package_inputs.DistributionError, match="release_redirect_rejected"):
        distribution._ReleaseRedirect().redirect_request(request, response, 302, "redirect", {}, url)
    assert response.closed


@pytest.mark.parametrize("linked,expected", [
    ({"full_name": "EXAMPLE/PROJECT"}, None),
    ({"full_name": "example/other"}, "package_repository_mismatch"),
    (None, "package_repository_unlinked"),
])
def test_private_package_requires_actual_repository_association(
    monkeypatch: pytest.MonkeyPatch, linked: dict[str, str] | None, expected: str | None,
) -> None:
    """私有包还须真实关联当前源仓库；仅读已有元数据，不增加授权或配置请求。"""
    calls: list[str] = []
    repository_url = "https://api.github.com/repos/example/project"
    package_url = "https://api.github.com/users/example/packages/container/project-assets"

    def open_request(request: urllib.request.Request, *, timeout: int) -> io.BytesIO:
        calls.append(request.full_url)
        assert request.full_url in {repository_url, package_url}
        assert request.get_method() == "GET" and timeout == 30
        return io.BytesIO(distribution.canonical_bytes(
            {"visibility": "private", "repository": linked} if request.full_url == package_url
            else {"private": True, "owner": {"type": "User"}}
        ))

    client = distribution.GitHub("example/project", "synthetic")
    monkeypatch.setattr(client._opener, "open", open_request)
    if expected is None:
        assert client.require_private()
    else:
        with pytest.raises(package_inputs.DistributionError, match=expected):
            client.require_private()
    assert calls == [repository_url, repository_url, package_url]


def test_release_redirect_does_not_forward_authorization() -> None:
    """GitHub CDN 跨主机接收附件请求时不接收原 Authorization。"""
    request = urllib.request.Request("https://api.github.com/a", headers={"Authorization": "Bearer synthetic"})
    redirected = distribution._ReleaseRedirect().redirect_request(
        request, None, 302, "redirect", {}, "https://release-assets.githubusercontent.com/a",
    )
    assert redirected is not None
    assert redirected.get_header("Authorization") is None


@pytest.mark.parametrize("attachment", (False, True))
@pytest.mark.parametrize(("headers", "body", "limit", "error"), (
    pytest.param(b"Transfer-Encoding: chunked\r\n", b"4\r\nab", 4, "release_network_failed", id="chunked-truncated"),
    pytest.param(b"Content-Length: 4\r\n", b"ab", 2, "release_network_failed", id="length-truncated-matching-size"),
    pytest.param(b"Content-Length: 2\r\n", b"ab", 4, "release_size_mismatch", id="complete-short-content"),
    pytest.param(b"", b"abcd", 4, None, id="close-delimited"),
    pytest.param(b"Content-Length: 4\r\n", b"abcd", 2, "release_size_exceeded", id="consumer-budget"),
))
def test_release_response_framing_preserves_failure_categories(
    monkeypatch: pytest.MonkeyPatch, attachment: bool, headers: bytes, body: bytes, limit: int, error: str | None,
) -> None:
    """小响应与流式附件区分传输截断、完整正文大小不符和预算超限，并关闭响应。"""
    wire = b"HTTP/1.1 200 OK\r\n" + headers + b"\r\n" + body
    connection: Any = SimpleNamespace(makefile=lambda _mode: io.BytesIO(wire))
    response = http.client.HTTPResponse(connection)
    response.begin()
    client = distribution.GitHub("example/project", "synthetic")
    monkeypatch.setattr(client._opener, "open", lambda *_args, **_kwargs: response)

    def read_response() -> bytes | str:
        """让两个消费入口读取同一真实 HTTP 响应。"""

        if attachment:
            return client.download_digest("/releases/assets/1", expected_size=limit)
        return client.request("/releases/assets/1", binary=True, maximum_bytes=limit)

    expected_error = None if not attachment and error == "release_size_mismatch" else error
    if expected_error is None:
        assert read_response() == (hashlib.sha256(body).hexdigest() if attachment else body)
    else:
        with pytest.raises(package_inputs.DistributionError, match=f"^{expected_error}$") as raised:
            read_response()
        if headers.startswith(b"Transfer-Encoding:"):
            assert isinstance(raised.value.__cause__, http.client.IncompleteRead)
    assert response.closed


@pytest.mark.parametrize("timed_out", (False, True))
def test_registry_failure_does_not_echo_credentials(monkeypatch: pytest.MonkeyPatch, timed_out: bool) -> None:
    """工具拒绝或超过单次传输预算均不重试、不回显凭据；密码只经 stdin 传入。

    参数:
        monkeypatch（pytest.MonkeyPatch）表示只替换本次工具执行边界。
        timed_out（bool）表示工具是否超过显式预算而非返回认证拒绝。
    """
    calls: list[dict[str, Any]] = []

    def fail(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        calls.append({"command": command, **kwargs})
        if timed_out:
            raise subprocess.TimeoutExpired(command, kwargs["timeout"], stderr=b"synthetic-private-value")
        return subprocess.CompletedProcess(command, 1, b"", b"UNAUTHORIZED: synthetic-private-value")

    monkeypatch.setattr(subprocess, "run", fail)
    reason = "registry_transfer_timeout" if timed_out else "registry_authentication_denied"
    with pytest.raises(package_inputs.DistributionError, match=f"^{reason}$"):
        distribution.Oras(Path("oras"), transfer_timeout=17).run(
            ["login", "ghcr.io", "--password-stdin"], stdin="synthetic-private-value"
        )
    assert len(calls) == 1 and calls[0]["timeout"] == 17
    assert calls[0]["input"] == b"synthetic-private-value"
    assert all("synthetic-private-value" not in arg for arg in calls[0]["command"])


@pytest.mark.parametrize(("kind", "descriptor", "method"), [
    ("blob", True, "Head"), ("manifest", True, "Head"),
    ("manifest", False, "Head"), ("manifest", False, "Get"),
])
def test_registry_readonly_eof_recovers_once_with_remaining_budget(
    monkeypatch: pytest.MonkeyPatch, kind: str, descriptor: bool, method: str,
) -> None:
    """固定 ORAS 的只读错误恢复使用原命令和剩余预算；失败的部分 stdout 不混入返回原件。"""
    selector = "input-" + "4" * 64 if method == "Get" else "sha256:" + "4" * 64
    reference = "ghcr.io/example/project-assets" + (":" if method == "Get" else "@") + selector
    arguments = [kind, "fetch", *(["--descriptor"] if descriptor else []), reference]
    prefix = "Error: "
    if kind == "manifest":
        action = "find" if descriptor else "fetch the content of"
        prefix += f'failed to {action} "{reference}": '
    error = f'{prefix}{method} "https://ghcr.io/v2/example/project-assets/{kind}s/{selector}": EOF\n'
    calls: list[dict[str, Any]] = []
    ticks = iter((100.0, 103.0))

    def invoke(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append({"command": list(command), **kwargs})
        if len(calls) == 1:
            return subprocess.CompletedProcess(command, 1, b"incomplete", error.encode())
        return subprocess.CompletedProcess(command, 0, b"\r\n{\"original\":true}\n", b"")

    monkeypatch.setattr(subprocess, "run", invoke)
    monkeypatch.setattr(distribution, "monotonic", lambda: next(ticks))
    result = distribution.Oras(Path("oras"), configuration=Path("private-config"), transfer_timeout=17).raw(arguments)
    assert result == b"\r\n{\"original\":true}\n"
    assert [call["timeout"] for call in calls] == [17, 14]
    assert all(call["command"] == ["oras", *arguments, "--registry-config", "private-config"] for call in calls)
    assert all(call["input"] is None and call["capture_output"] and not call["check"] for call in calls)


@pytest.mark.parametrize("case", [
    "generic", "wrong_reference", "wrong_endpoint", "wrong_method", "http", "auth_endpoint",
    "local_prefix", "extra_error", "output", "local_layout", "push", "copy", "login", "stdin",
    "denied", "missing", "timeout", "other_exit",
])
def test_registry_eof_requires_exact_remote_readonly_request(monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    """EOF 文字不赋予重试资格；认证、缺失和超时仍优先分类，文件输出及写入始终只执行一次。"""
    reference = "ghcr.io/example/project-assets@sha256:" + "4" * 64
    arguments = ["manifest", "fetch", "--descriptor", reference]
    endpoint = "https://ghcr.io/v2/example/project-assets/manifests/sha256:" + "4" * 64
    error = f'Error: failed to find "{reference}": Head "{endpoint}": EOF\n'
    reason = "registry_operation_failed"
    if case == "generic":
        error = "Error: EOF\n"
    elif case == "wrong_reference":
        error = error.replace(f'"{reference}"', f'"{reference[:-1]}5"')
    elif case == "wrong_endpoint":
        error = error.replace(endpoint, endpoint[:-1] + "5")
    elif case == "wrong_method":
        error = error.replace("Head ", "Get ")
    elif case == "http":
        error = error.replace("https://", "http://")
    elif case == "auth_endpoint":
        error = error.replace(endpoint, "https://ghcr.io/token")
    elif case == "local_prefix":
        error = "open local cache: " + error
    elif case == "extra_error":
        error += "open local config: permission denied\n"
    elif case == "output":
        arguments.extend(["--output", "member.dat"])
    elif case == "local_layout":
        arguments.append("--oci-layout")
    elif case == "push":
        arguments[1] = "push"
    elif case == "copy":
        arguments = ["copy", reference, "local-layout:copied", "--to-oci-layout"]
    elif case == "login":
        arguments = ["login", "ghcr.io", "--password-stdin"]
    elif case == "denied":
        error += "HTTP status 403: Forbidden\n"
        reason = "registry_authentication_denied"
    elif case == "missing":
        error += "BLOB_UNKNOWN: absent\n"
        reason = "registry_artifact_missing"
    elif case == "timeout":
        reason = "registry_transfer_timeout"
    calls: list[list[str]] = []

    def invoke(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append(list(command))
        if case == "timeout":
            raise subprocess.TimeoutExpired(command, kwargs["timeout"], stderr=error.encode())
        return subprocess.CompletedProcess(command, 2 if case == "other_exit" else 1, b"", error.encode())

    monkeypatch.setattr(subprocess, "run", invoke)
    with pytest.raises(package_inputs.DistributionError, match=f"^{reason}$"):
        distribution.Oras(Path("oras")).raw(
            arguments, stdin="synthetic-private-value" if case in {"stdin", "login"} else None,
        )
    assert calls == [["oras", *arguments]]


@pytest.mark.parametrize(("failure", "reason", "expected_calls"), [
    ("eof", "registry_operation_failed", 2), ("budget", "registry_transfer_timeout", 1),
    ("timeout", "registry_transfer_timeout", 2), ("denied", "registry_authentication_denied", 2),
    ("missing", "registry_artifact_missing", 2),
])
def test_registry_eof_recovery_does_not_restart_budget_or_hide_final_error(
    monkeypatch: pytest.MonkeyPatch, failure: str, reason: str, expected_calls: int,
) -> None:
    """第二次真实错误直接返回原分类；首次耗尽预算不再启动进程，连续 EOF 也没有第三次请求。"""
    reference = "ghcr.io/example/project-assets@sha256:" + "4" * 64
    arguments = ["blob", "fetch", "--descriptor", reference]
    error = f'Error: Head "https://ghcr.io/v2/example/project-assets/blobs/sha256:{"4" * 64}": EOF\n'
    ticks = iter((100.0, 117.0 if failure == "budget" else 103.0))
    timeouts: list[float] = []

    def invoke(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        timeouts.append(kwargs["timeout"])
        stderr = error.encode()
        if len(timeouts) == 2:
            if failure == "timeout":
                raise subprocess.TimeoutExpired(command, kwargs["timeout"], stderr=b"synthetic-private-value")
            if failure == "denied":
                stderr = b"UNAUTHORIZED: authentication required"
            elif failure == "missing":
                stderr = f"Error response from registry: {reference}: not found\n".encode()
        return subprocess.CompletedProcess(command, 1, b"incomplete", stderr)

    monkeypatch.setattr(subprocess, "run", invoke)
    monkeypatch.setattr(distribution, "monotonic", lambda: next(ticks))
    with pytest.raises(package_inputs.DistributionError, match=f"^{reason}$"):
        distribution.Oras(Path("oras"), transfer_timeout=17).raw(arguments)
    assert len(timeouts) == expected_calls
    assert timeouts == [17, 14][:expected_calls]


@pytest.mark.parametrize(("stderr", "reason"), [
    (b"sha256:abcd403abcd unavailable", "registry_operation_failed"),
    (b"open local manifest.json: file not found", "registry_operation_failed"),
    (b"open local config.json: permission denied", "registry_operation_failed"),
    (b"open config: permission denied: /private/config.json", "registry_operation_failed"),
    (b"code=denied: authorization rejected", "registry_authentication_denied"),
    (b"HTTP status 401: Unauthorized", "registry_authentication_denied"),
    (b"response status code 403: Forbidden", "registry_authentication_denied"),
    (b"response status code 404: Not Found", "registry_artifact_missing"),
    (b'code=MANIFEST_UNKNOWN: manifest missing', "registry_artifact_missing"),
    (b'{"code":"BLOB_UNKNOWN","message":"missing"}', "registry_artifact_missing"),
])
def test_registry_failure_requires_explicit_remote_status(
    monkeypatch: pytest.MonkeyPatch, stderr: bytes, reason: str,
) -> None:
    """摘要片段及本地缺件不触发远端缺失补上传，原 registry 错误码和 HTTP 状态仍按原分类处理。"""
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess(args, 1, b"", stderr))
    with pytest.raises(package_inputs.DistributionError, match=f"^{reason}$"):
        distribution.Oras(Path("oras")).raw(["manifest", "fetch", "example@sha256:" + "4" * 64])


@pytest.mark.parametrize("kind", ["manifest", "blob"])
@pytest.mark.parametrize("case", [
    "missing", "wrong_reference", "wrong_inner_reference", "local_prefix", "local_layout",
    "push", "non_descriptor", "extra_error", "denied", "http_denied",
])
def test_registry_descriptor_missing_requires_exact_locked_oras_error(
    monkeypatch: pytest.MonkeyPatch, kind: str, case: str,
) -> None:
    """锁定工具的两种远端缺失格式只匹配同次描述符查询；本地错误、错引用和认证失败不能补上传。"""
    reference = "ghcr.io/example/project-assets@sha256:" + "4" * 64
    arguments = [kind, "fetch", "--descriptor", reference]
    # 原 ORAS 1.3.4 实测：manifest 包装查找上下文，blob 直接保留远端引用与 not found。
    error = f"Error response from registry: {reference}: not found\n"
    if kind == "manifest":
        error = f'Error response from registry: failed to find "{reference}": {reference}: not found\n'
    if case == "wrong_reference":
        error = error.replace(reference, reference[:-1] + "5")
    elif case == "wrong_inner_reference":
        error = error.replace(f"{reference}: not found", f"{reference[:-1]}5: not found")
    elif case == "local_prefix":
        error = error.replace("Error response from registry:", "Error:")
    elif case == "local_layout":
        arguments.append("--oci-layout")
    elif case == "push":
        arguments[1] = "push"
    elif case == "non_descriptor":
        arguments.remove("--descriptor")
    elif case == "extra_error":
        error += "open local config.json: permission denied\n"
    elif case == "denied":
        error += "UNAUTHORIZED: authentication required\n"
    elif case == "http_denied":
        error += "HTTP status 403: Forbidden\n"
    calls: list[list[str]] = []

    def invoke(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append(command)
        return subprocess.CompletedProcess(command, 1, b"", error.encode())

    monkeypatch.setattr(subprocess, "run", invoke)
    reason = "registry_operation_failed"
    if case == "missing":
        reason = "registry_artifact_missing"
    elif case in {"denied", "http_denied"}:
        reason = "registry_authentication_denied"
    with pytest.raises(package_inputs.DistributionError, match=f"^{reason}$"):
        distribution.Oras(Path("oras")).raw(arguments)
    assert calls == [["oras", *arguments]]


def test_first_publish_handles_locked_oras_missing_manifest_and_blobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """空 registry 的实际工具错误经同一分类器进入逐摘要上传，原件和空配置完成后才提交 manifest。"""
    group = _group()
    _write(tmp_path, group.relative_root + "/member.dat", b"original")
    registry = _Registry(group, {"member.dat": b"original"}, available=False)
    registry.blobs.clear()

    def invoke(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        arguments = command[1:]
        try:
            return subprocess.CompletedProcess(command, 0, registry.raw(arguments), b"")
        except package_inputs.DistributionError as error:
            assert str(error) == "registry_artifact_missing"
            assert arguments[1:3] == ["fetch", "--descriptor"]
            reference = arguments[-1]
            stderr = f"Error response from registry: {reference}: not found\n"
            if arguments[0] == "manifest":
                stderr = f'Error response from registry: failed to find "{reference}": {reference}: not found\n'
            return subprocess.CompletedProcess(command, 1, b"", stderr.encode())

    monkeypatch.setattr(subprocess, "run", invoke)
    result = distribution.push_group(distribution.Oras(Path("oras")), "example/project", group, tmp_path)
    assert result == registry.reference
    uploads = [call for call in registry.calls if call[1] == "push"]
    assert [call[0] for call in uploads] == ["blob", "blob", "manifest"]
    assert {call[-2].rpartition("@")[2] for call in uploads[:-1]} == set(registry.blobs)


@pytest.mark.parametrize("remote_size", (True, 1.0), ids=("boolean", "float"))
@pytest.mark.parametrize("missing", (False, True), ids=("existing-blob", "uploaded-blob"))
def test_blob_publication_requires_integer_remote_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, remote_size: object, missing: bool,
) -> None:
    """远端已有或刚上传的 blob 都必须返回整数尺寸；非法描述不能提交组 manifest。"""
    group = _group(b"x")
    original = _write(tmp_path, group.relative_root + "/member.dat", b"x")
    registry = _Registry(group, {"member.dat": b"x"}, available=False)
    digest = "sha256:" + hashlib.sha256(b"x").hexdigest()
    if missing:
        del registry.blobs[digest]
    read = registry.raw

    def malformed(arguments: Sequence[str], **kwargs: Any) -> bytes:
        raw = read(arguments, **kwargs)
        if arguments[0] == "blob":
            descriptor = json.loads(raw)
            if descriptor["digest"] == digest:
                descriptor["size"] = remote_size
                return distribution.canonical_bytes(descriptor)
        return raw

    monkeypatch.setattr(registry, "raw", malformed)
    with pytest.raises(package_inputs.DistributionError, match="^registry_blob_identity_mismatch$"):
        distribution.push_group(registry, "example/project", group, tmp_path)
    assert not any(call[:2] == ("manifest", "push") for call in registry.calls)
    assert original.read_bytes() == registry.blobs[digest] == b"x"


def test_registry_authentication_file_is_removed_after_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """一次认证会话异常结束后移除临时凭据文件，不把它留在原制品目录。"""
    configurations: list[Path] = []

    def login(client: distribution.Oras, arguments: Sequence[str], **kwargs: Any) -> str:
        assert arguments[:2] == ["login", "ghcr.io"]
        assert kwargs["stdin"] == "synthetic-private-value"
        assert client.configuration is not None
        configurations.append(client.configuration)
        client.configuration.write_text("synthetic-private-value")
        return ""

    monkeypatch.setattr(distribution, "credential", lambda: "synthetic-private-value")
    monkeypatch.setattr(distribution.Oras, "run", login)
    with (
        pytest.raises(RuntimeError, match="consumer_failed"),
        distribution.authenticated_oras(Path("oras"), tmp_path, "example/project"),
    ):
        assert configurations[0].is_file()
        raise RuntimeError("consumer_failed")
    assert not configurations[0].parent.exists()


def test_manifest_digest_uses_exact_subprocess_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    """合法 JSON 的空白属于 OCI 摘要，子进程输出不能先 strip 或换行转换。"""
    group = _group()
    registry = _Registry(group, {"member.dat": b"original"})
    raw = b"\r\n" + registry.manifest_bytes + b"\n"

    def emit(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        return subprocess.CompletedProcess(command, 0, raw.decode() if kwargs.get("text") else raw, b"")

    monkeypatch.setattr(subprocess, "run", emit)
    reference = "ghcr.io/example/project-assets@sha256:" + hashlib.sha256(raw).hexdigest()
    manifest = distribution.verify_manifest(distribution.Oras(Path("oras")), reference, group)
    assert manifest["annotations"]["io.lyraflock.asset.input"] == group.input_id


@pytest.mark.parametrize("kind", ["path", "symlink", "hardlink", "duplicate", "size", "case", "source"])
def test_raw_manifest_rejects_escape_or_unbounded_members(tmp_path: Path, kind: str) -> None:
    """逐文件映射不能逃逸、制造链接、重名或超出当前锁边界。"""
    group = _group(b"x", "safe")
    client = _Registry(group, {"safe": b"x"})
    manifest = json.loads(client.manifest_bytes)
    layer = manifest["layers"][0]
    if kind == "path":
        layer["annotations"]["org.opencontainers.image.title"] = "../outside"
    elif kind in {"symlink", "hardlink"}:
        layer["annotations"][kind] = "../../outside"
    elif kind == "duplicate":
        manifest["layers"].append(layer)
    elif kind == "size":
        layer["size"] = 2
    elif kind == "source":
        manifest["annotations"]["org.opencontainers.image.source"] = "https://github.com/unbound/other"
    elif kind == "case":
        second = json.loads(json.dumps(layer))
        second["annotations"]["org.opencontainers.image.title"] = "SAFE"
        manifest["layers"].append(second)
    client.manifest_bytes = distribution.canonical_bytes(manifest)
    with pytest.raises(package_inputs.DistributionError):
        distribution.pull_group(client, client.reference, group, tmp_path)
    assert not any("--output" in call for call in client.calls)
    assert not (tmp_path / "outside").exists()


def test_raw_files_reuse_old_input_and_only_transfer_changed_member(tmp_path: Path) -> None:
    """一个成员改变时仅取得及上传该成员；零字节和同摘要不同位置均保留。"""
    stable, changed = b"unchanged payload", b"new payload"
    members = {"stable": stable, "stable-again": stable, "changed": changed, "empty": b""}
    items = [AssetFile(name, hashlib.sha256(raw).hexdigest(), maximum_bytes=max(1, len(raw)))
             for name, raw in members.items()]
    group = AssetGroup.from_inputs(runtime.host_target(), "sample", items, ())
    previous = tmp_path / group.platform / group.module / ("a" * 64)
    for name, raw in {"stable": stable, "changed": b"old payload", "empty": b""}.items():
        _write(previous, name, raw)
    client = _Registry(group, members)
    distribution.pull_group(client, client.reference, group, tmp_path)
    transfers = [call for call in client.calls if "--output" in call]
    assert len(transfers) == 1 and transfers[0][-1].endswith(hashlib.sha256(changed).hexdigest())
    assert (previous / "changed").read_bytes() == b"old payload"
    assert all((tmp_path / group.relative_root / name).read_bytes() == raw for name, raw in members.items())
    publishing = _Registry(group, members, available=False)
    del publishing.blobs["sha256:" + hashlib.sha256(changed).hexdigest()]
    result = distribution.push_group(publishing, "example/project", group, tmp_path)
    uploads = [call for call in publishing.calls if call[:2] == ("blob", "push")]
    assert len(uploads) == 1 and uploads[0][-2].endswith(hashlib.sha256(changed).hexdigest())
    assert result == publishing.reference
    calls = publishing.calls.copy()
    assert distribution.push_group(publishing, "example/project", group, tmp_path) == result
    assert all(call[1] == "fetch" and "--output" not in call for call in publishing.calls[len(calls):])


@pytest.mark.parametrize("operation", ["push", "readback", "pull", "verify"])
@pytest.mark.parametrize("fail", [False, True], ids=["complete", "first-error"])
def test_blob_transfers_are_bounded_and_join_before_return(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str, fail: bool,
) -> None:
    """真实四槽并行保持逐摘要去重；首错停止待办且等待已开始的操作退出。"""
    members = {f"nested/member-{index}": str(index).encode() for index in range(8)}
    members["same-digest"] = members["nested/member-0"]
    files = [AssetFile(name, hashlib.sha256(raw).hexdigest(), maximum_bytes=len(raw))
             for name, raw in members.items()]
    group = AssetGroup.from_inputs(runtime.host_target(), "sample", files, ())
    payload_digests = {"sha256:" + item.digest for item in files}
    if operation != "pull":
        for name, raw in members.items():
            _write(tmp_path, group.relative_root + "/" + name, raw)
    four_started, release, trigger_error, worker_returned, finished = (Event() for _ in range(5))
    lock = Lock()
    active = peak = started = 0
    original_error = package_inputs.DistributionError("observed_first_blob_error")
    failures: list[BaseException] = []

    class ObservedPool(ThreadPoolExecutor):
        """沿真实执行器观察 worker 结束，不替换其调度或等待行为。"""

        def submit(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Future[Any]:
            """记录原 Future 已结束，作为首错被调度器接纳后的确定性交接点。"""
            future = super().submit(fn, *args, **kwargs)
            future.add_done_callback(lambda _future: worker_returned.set())
            return future

    class BlockingRegistry(_Registry):
        """只在实际 payload 操作设事件屏障，manifest/config 仍走原测试适配器。"""

        def raw(self, arguments: Sequence[str], **kwargs: Any) -> bytes:
            """观察实际并行请求及退出，原文件读写仍由父适配器执行。"""
            nonlocal active, peak, started
            reference = arguments[-2] if arguments[:2] == ["blob", "push"] else arguments[-1]
            payload = arguments[0] == "blob" and reference.rpartition("@")[2] in payload_digests
            selected = payload and (
                (operation == "push" and arguments[1] == "push")
                or (operation in {"readback", "verify"} and "--descriptor" in arguments)
                or (operation == "pull" and "--output" in arguments)
            )
            if not selected:
                return super().raw(arguments, **kwargs)
            with lock:
                active += 1
                started += 1
                ordinal = started
                peak = max(peak, active)
                if active == 4:
                    four_started.set()
            try:
                if fail and ordinal == 1:
                    assert trigger_error.wait(2), "first error was not released"
                    raise original_error
                assert release.wait(2), "in-flight operations were not released"
                return super().raw(arguments, **kwargs)
            finally:
                with lock:
                    active -= 1

    client = BlockingRegistry(group, members, available=operation != "push")
    if operation == "push":
        for digest in payload_digests:
            del client.blobs[digest]
    # 保留真实 ThreadPoolExecutor，只加 Future 完成观察，避免依赖 sleep 猜首错处理时点。
    monkeypatch.setattr(distribution, "ThreadPoolExecutor", ObservedPool)

    def invoke() -> None:
        """从独立调用线程运行公开入口，让测试观察在途操作退出前不会提前返回。"""
        try:
            if operation == "verify":
                verification = distribution.BlobVerification(client, "ghcr.io/example/project-assets")
                verification.require_many({"sha256:" + item.digest: len(members[item.relative_path]) for item in files})
            elif operation == "pull":
                distribution.pull_group(client, client.reference, group, tmp_path)
            else:
                assert distribution.push_group(client, "example/project", group, tmp_path) == client.reference
        except BaseException as error:
            failures.append(error)
        finally:
            finished.set()

    caller = Thread(target=invoke)
    caller.start()
    try:
        assert four_started.wait(2), "four independent payload operations did not start"
        if fail:
            trigger_error.set()
            assert worker_returned.wait(2), "failed worker did not finish"
        assert not finished.is_set(), "public entry returned while payload operations were still in flight"
    finally:
        trigger_error.set()
        release.set()
        caller.join(2)
    assert not caller.is_alive()
    assert active == 0 and peak == 4
    assert started == (4 if fail else len(payload_digests))
    if fail:
        assert failures == [original_error]
        assert not any(call[:2] == ("manifest", "push") for call in client.calls)
        if operation == "pull":
            assert not (tmp_path / group.relative_root).exists()
    else:
        assert not failures
        if operation == "pull":
            transfers = [call for call in client.calls if "--output" in call]
            assert len(transfers) == len(payload_digests)
            assert all((tmp_path / group.relative_root / name).read_bytes() == raw for name, raw in members.items())
        elif operation == "push":
            uploads = [index for index, call in enumerate(client.calls) if call[:2] == ("blob", "push")]
            manifest = next(index for index, call in enumerate(client.calls) if call[:2] == ("manifest", "push"))
            assert len(uploads) == len(payload_digests) and max(uploads) < manifest


@pytest.mark.parametrize("existing", (True, False))
def test_group_publication_reuses_blob_checks_only_in_the_selected_preparation(tmp_path: Path, existing: bool) -> None:
    """普通复用和新上传都交付成功检查；新的调用范围必须重新访问远端。"""
    group = _group()
    _write(tmp_path, group.relative_root + "/member.dat", b"original")
    client = _Registry(group, {"member.dat": b"original"}, available=existing)
    if not existing:
        client.blobs.clear()
    verification = distribution.BlobVerification(client, "ghcr.io/example/project-assets")
    for _ in range(2):
        assert distribution.push_group(client, "example/project", group, tmp_path,
                                       verification=verification) == client.reference
    reads = [call for call in client.calls if call[:3] == ("blob", "fetch", "--descriptor")]
    assert len(reads) == 2  # 一个原件和一个 config，共用结果不产生第二轮请求。
    assert distribution.push_group(client, "example/project", group, tmp_path) == client.reference
    assert len([call for call in client.calls if call[:3] == ("blob", "fetch", "--descriptor")]) == 4
    with pytest.raises(package_inputs.DistributionError, match="^registry_blob_identity_mismatch$"):
        verification.require("sha256:" + hashlib.sha256(b"original").hexdigest(), len(b"original") + 1)


def test_cached_remote_blob_does_not_skip_local_input_drift_check(tmp_path: Path) -> None:
    """远端已有正确 blob 不能授权上传阶段接受改变的本地原件。"""
    group = _group()
    path = _write(tmp_path, group.relative_root + "/member.dat", b"original")
    client = _Registry(group, {"member.dat": b"original"}, available=False)
    frozen = distribution.freeze_group_manifest("example/project", group, tmp_path)
    verification = distribution.BlobVerification(client, "ghcr.io/example/project-assets")
    verification.require_many({digest: len(raw) for digest, raw in client.blobs.items()})
    path.write_bytes(b"modified")
    with pytest.raises(package_inputs.DistributionError, match="registry_layer_hash_mismatch"):
        distribution.push_group(client, "example/project", group, tmp_path, frozen=frozen, verification=verification)
    assert not any(call[1] == "push" for call in client.calls)


@pytest.mark.parametrize("scope", ("client", "registry"))
def test_blob_verification_rejects_different_client_or_registry_before_remote_use(tmp_path: Path, scope: str) -> None:
    """同摘要也不能跨认证客户端或仓库复用；公开上传入口先核对范围。"""
    group = _group()
    client = _Registry(group, {"member.dat": b"original"})
    verification = distribution.BlobVerification(
        _Registry(group, {"member.dat": b"original"}) if scope == "client" else client,
        "ghcr.io/another/project-assets" if scope == "registry" else "ghcr.io/example/project-assets",
    )
    with pytest.raises(package_inputs.DistributionError, match="^registry_publication_input_mismatch$"):
        distribution.push_group(client, "example/project", group, tmp_path, verification=verification)
    assert client.calls == []


@pytest.mark.parametrize("fault", ("missing", "authentication", "size"))
def test_failed_blob_check_is_not_reused_after_recovery(monkeypatch: pytest.MonkeyPatch, fault: str) -> None:
    """缺件、权限和身份失败都不进入成功记录，恢复后仍需实际检查一次。"""
    client = _Registry(_group(), {"member.dat": b"original"})
    original = client.raw
    attempts = 0

    def read(arguments: Sequence[str], **kwargs: Any) -> bytes:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            if fault == "size":
                return distribution.canonical_bytes({"digest": arguments[-1].rpartition("@")[2], "size": False})
            reason = "registry_artifact_missing" if fault == "missing" else "registry_authentication_denied"
            raise package_inputs.DistributionError(reason)
        return original(arguments, **kwargs)

    monkeypatch.setattr(client, "raw", read)
    verification = distribution.BlobVerification(client, "ghcr.io/example/project-assets")
    digest = "sha256:" + hashlib.sha256(b"original").hexdigest()
    with pytest.raises(package_inputs.DistributionError):
        verification.require(digest, len(b"original"))
    verification.require(digest, len(b"original"))
    verification.require(digest, len(b"original"))
    assert attempts == 2


@pytest.mark.parametrize("late", [False, True])
def test_partial_current_target_corruption_precedes_any_payload_download(tmp_path: Path, late: bool) -> None:
    """迟物化组的已有坏件也必须在其它缺件联网之前拒绝，并保留原字节。"""
    members = {"a-missing": b"new", "z-existing": b"valid"}
    files = [AssetFile(name, hashlib.sha256(raw).hexdigest()) for name, raw in members.items()]
    group = AssetGroup.from_inputs(runtime.host_target(), "sample", files, ())
    target = _write(tmp_path, group.relative_root + "/z-existing", b"wrong")
    if late:
        group = replace(group, files=())
    client = _Registry(group, members)
    with pytest.raises(package_inputs.DistributionError, match="registry_layer_hash_mismatch"):
        distribution.pull_group(client, client.reference, group, tmp_path)
    assert target.read_bytes() == b"wrong"
    assert not any("--output" in call for call in client.calls)


def test_npm_transport_sha256_does_not_replace_original_sha512(tmp_path: Path) -> None:
    """运输字节即使通过 SHA256，仍必须符合当前 npm 锁中的 SHA512 才能发布。"""
    item = AssetFile("package.tgz", hashlib.sha512(b"original").hexdigest(), hash_algorithm="sha512")
    group = AssetGroup.from_inputs(runtime.host_target(), "sample", [item], ())
    client = _Registry(group, {"package.tgz": b"different"})
    with pytest.raises(package_inputs.DistributionError, match="asset_hash_mismatch"):
        distribution.pull_group(client, client.reference, group, tmp_path)
    assert not (tmp_path / group.relative_root).exists()


@pytest.mark.parametrize("missing", ["member", "config"])
def test_existing_manifest_requires_all_blobs_without_implicit_repair(tmp_path: Path, missing: str) -> None:
    """原 manifest 仍在但任一原文件或 config 丢失时不能返回可分发，也不隐式补上传。"""
    group = _group()
    _write(tmp_path, group.relative_root + "/member.dat", b"original")
    client = _Registry(group, {"member.dat": b"original"})
    payload = b"original" if missing == "member" else b"{}"
    del client.blobs["sha256:" + hashlib.sha256(payload).hexdigest()]
    with pytest.raises(package_inputs.DistributionError, match="registry_artifact_missing"):
        distribution.push_group(client, "example/project", group, tmp_path)
    assert all(call[1] == "fetch" for call in client.calls)


@pytest.mark.parametrize(("existing", "fault"), (
    (True, "reencoded"), (True, "size"), (False, "size"),
    (False, "size-type"), (False, "readback"),
))
def test_published_manifest_matches_frozen_bytes_and_descriptor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing: bool, fault: str,
) -> None:
    """复用与上传都绑定冻结 manifest 的摘要、整数尺寸和原字节，不能改用语义等价清单。"""
    group = _group()
    original = _write(tmp_path, group.relative_root + "/member.dat", b"original")
    frozen = distribution.freeze_group_manifest("example/project", group, tmp_path)
    client = _Registry(group, {"member.dat": b"original"}, available=existing)
    if fault == "reencoded":
        client.manifest_bytes = b"\n" + client.manifest_bytes
    read = client.raw

    def malformed(arguments: Sequence[str], **kwargs: Any) -> bytes:
        raw = read(arguments, **kwargs)
        if arguments[0] != "manifest":
            return raw
        if "--descriptor" in arguments and fault in {"size", "size-type"}:
            descriptor = json.loads(raw)
            descriptor["size"] = float(descriptor["size"]) if fault == "size-type" else descriptor["size"] + 1
            return distribution.canonical_bytes(descriptor)
        return b"\n" + raw if fault == "readback" and "--descriptor" not in arguments else raw

    monkeypatch.setattr(client, "raw", malformed)
    with pytest.raises(package_inputs.DistributionError, match="^registry_manifest_hash_mismatch$"):
        distribution.push_group(client, "example/project", group, tmp_path, frozen=frozen)
    if existing:
        assert all(call[1] == "fetch" for call in client.calls)
    assert original.read_bytes() == b"original"


def test_npm_previous_content_named_corruption_is_not_a_download_candidate(tmp_path: Path) -> None:
    """npm 摘要路径按原 SHA512 核验，损坏旧叶不能降成普通不匹配并联网。"""
    raw = b"original"
    digest = hashlib.sha512(raw).hexdigest()
    name = "content/" + digest[:2] + "/" + digest[2:]
    item = AssetFile(name, digest, hash_algorithm="sha512")
    group = AssetGroup.from_inputs(runtime.host_target(), "frontend/sample", [item], ())
    old = tmp_path / group.platform / group.module / ("a" * 64)
    target = _write(old, name, b"corrupt!")
    client = _Registry(group, {name: raw})
    with pytest.raises(AssetPreparationError, match="previous_asset_hash_mismatch"):
        distribution.pull_group(client, client.reference, group, tmp_path)
    assert target.read_bytes() == b"corrupt!"
    assert not any("--output" in call for call in client.calls)


def test_npm_current_target_checks_original_lock_before_other_payload_download(tmp_path: Path) -> None:
    """公开 pull 也先核当前原 SHA512；远端同样描述错误字节不能延后拒绝。"""
    items = [AssetFile(name, hashlib.sha512(b"original").hexdigest(), hash_algorithm="sha512")
             for name in ("a-missing.tgz", "z-existing.tgz")]
    group = AssetGroup.from_inputs(runtime.host_target(), "frontend/sample", items, ())
    target = _write(tmp_path, group.relative_root + "/z-existing.tgz", b"corrupt!")
    client = _Registry(group, {"a-missing.tgz": b"original", "z-existing.tgz": b"corrupt!"})
    with pytest.raises(package_inputs.DistributionError, match="asset_hash_mismatch"):
        distribution.pull_group(client, client.reference, group, tmp_path)
    assert target.read_bytes() == b"corrupt!"
    assert not any("--output" in call for call in client.calls)


@pytest.mark.skipif(os.name != "posix", reason="POSIX 原生模式边界")
@pytest.mark.parametrize("operation,replace_after_read,mode", [
    ("pull", False, 0o644), ("pull", True, 0o644), ("freeze", False, 0o644), ("freeze", True, 0o644),
    pytest.param("freeze", False, 0o4755, id="freeze-setuid"),
])
def test_executable_target_mode_fails_before_missing_member_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str, replace_after_read: bool, mode: int,
) -> None:
    """补件和发布都按原文件模式裁决，不能在摘要读取后借另一文件的执行位放行。"""
    names = ("a-missing", "z-exec") if operation == "pull" else ("z-exec",)
    items = [AssetFile(name, hashlib.sha256(b"x").hexdigest(), executable=(name == "z-exec"))
             for name in names]
    group = AssetGroup.from_inputs(runtime.host_target(), "sample", items, ())
    target = _write(tmp_path, group.relative_root + "/z-exec", b"x")
    target.chmod(mode)
    client = _Registry(group, {item.relative_path: b"x" for item in items})
    manifest = json.loads(client.manifest_bytes)
    manifest["layers"][-1]["annotations"]["io.lyraflock.asset.mode"] = "0755"
    client.manifest_bytes = distribution.canonical_bytes(manifest)
    replacements: list[Path] = []

    def consume(path: Path, **kwargs: Any) -> Any:
        observed = consume_stable_regular_file(path, **kwargs)
        if replace_after_read and path == target:
            replacement = tmp_path / "replacement"
            replacement.write_bytes(b"y")
            replacement.chmod(0o755)
            replacement.replace(path)
            replacements.append(path)
        return observed

    monkeypatch.setattr(distribution, "consume_stable_regular_file", consume)
    with pytest.raises(package_inputs.DistributionError, match="asset_mode_mismatch"):
        if operation == "pull":
            distribution.pull_group(client, client.reference, group, tmp_path)
        else:
            distribution.freeze_group_manifest("example/project", group, tmp_path)
    assert not any("--output" in call for call in client.calls)
    assert len(replacements) == int(replace_after_read)
    assert target.read_bytes() == (b"y" if replace_after_read else b"x")


def test_native_copy_uses_separate_source_and_target_registry_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ORAS copy 要求两端配置参数，不能把普通 fetch 的 registry-config 传给不同命令。"""
    calls: list[list[str]] = []

    def run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, b"", b"")

    monkeypatch.setattr(subprocess, "run", run)
    config = tmp_path / "anonymous.json"
    distribution.Oras(Path("oras"), configuration=config).raw(("copy", "--from-oci-layout", "layout:tag", "target:tag"))
    assert calls[0][-4:] == ["--from-registry-config", str(config), "--to-registry-config", str(config)]
    assert "--registry-config" not in calls[0]
