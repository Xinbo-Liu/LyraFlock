"""标准包与固定产品索引的离线接缝；不依赖原 Git 检出、构建 context 或远端服务。"""

from __future__ import annotations

import os
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from scripts.assets import distribution, package_inputs, project_images
from scripts.assets.locked_inputs import AssetPreparationError, decode_json, regular_digest
from scripts.assets.package_inputs import package_resource_groups, status_package_resources
from tests.unit.deployment.artifacts.asset_test_support import _json, _write, project_package


@pytest.mark.parametrize("mutation", ("source", "version", "description", "variant", "resource", "size", "legacy"))
def test_package_index_requires_the_exact_product_and_package(
    tmp_path: Path, mutation: str,
) -> None:
    package, _group, _members, document, _layer = project_package(tmp_path / "package")
    if mutation == "source":
        document["source_commit"] = "b" * 40
    elif mutation == "version":
        document["release_version"] = "9.8.7"
    elif mutation == "description":
        document["artifacts"][0]["sha256"] = document["artifacts"][1]["description_sha256"] = "f" * 64
    elif mutation == "variant":
        document["artifacts"][1]["modules"] = ["toolchain/python", "toolchain/uv"]
    elif mutation == "resource":
        document["groups"][0]["input_id"] = "f" * 64
    elif mutation == "size":
        document["artifacts"][0]["size_bytes"] += 1
    else:
        document["schema"] = "lyraflockOfflineDistribution/v1"
    path = tmp_path / "index.json"
    path.write_bytes(_json(document))
    with pytest.raises(package_inputs.DistributionError, match="release_(index|package)_"):
        package_inputs.load_package_index(package, tmp_path / "assets", path=path)
    assert not (tmp_path / "assets").exists()


def test_retained_package_index_survives_media_removal_and_never_overwrites_another_original(tmp_path: Path) -> None:
    package, _group, _members, document, _layer = project_package(tmp_path / "package")
    media, assets = tmp_path / "index.json", tmp_path / "assets"
    raw = _json(document)
    media.write_bytes(raw)
    assert package_inputs.load_package_index(package, assets, path=media) == document
    assert not assets.exists()
    assets.mkdir()
    assert distribution.retain_package_index(package, assets, media) == document
    cached = package_inputs.package_index_path(package, assets)
    identity = cached.stat()
    assert distribution.retain_package_index(package, assets, media) == document
    assert os.path.samestat(identity, cached.stat())
    media.unlink()
    assert package_inputs.load_package_index(package, assets) == document
    assert cached.stat().st_mtime_ns == identity.st_mtime_ns
    media.write_bytes(raw + b"\n")
    with pytest.raises(package_inputs.DistributionError, match="release_package_index_conflict"):
        distribution.retain_package_index(package, assets, media)
    assert cached.read_bytes() == raw


def test_package_project_query_reads_only_metadata_and_resume_verifies_payload_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, assets = tmp_path / "package", tmp_path / "assets"
    package, group, members, document, layer = project_package(root)
    for relative, raw in members.items():
        _write(assets, f"{group.relative_root}/{relative}", raw)
    before = status_package_resources(root, assets, expected_description_sha256=package.description_digest)
    assert before[0][1][0].status == "metadata_missing"
    media = tmp_path / "index.json"
    media.write_bytes(_json(document))
    distribution.retain_package_index(package, assets, media)
    media.unlink()
    reads: Counter[Path] = Counter()
    payload = assets / group.relative_root / layer

    def metadata(path: Path) -> bytes:
        assert path != payload
        reads[path] += 1
        return path.read_bytes()

    def no_source(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("离线包不得查询 Git 或生成/验证当前构建 context")

    monkeypatch.setattr(project_images, "plan_project_image_group", no_source)
    monkeypatch.setattr(project_images, "verify_project_context", no_source)
    observed = package_resource_groups(root, expected_description_sha256=package.description_digest,
                                       asset_root=assets, read_bytes=metadata)
    assert {item.relative_path for item in observed[0].files} == set(members)
    assert reads and all(count == 1 for count in reads.values())
    hashes: Counter[Path] = Counter()

    def digest(path: Path, **kwargs: Any) -> str:
        hashes[path] += 1
        return regular_digest(path, **kwargs)

    monkeypatch.setattr(project_images, "regular_digest", digest)
    states = status_package_resources(root, assets, expected_description_sha256=package.description_digest)
    assert {item.status for item in states[0][1]} == {"ready"}
    assert hashes == {payload: 1}


@pytest.mark.parametrize("mutation", ("different_output", "index_during_payload"))
def test_package_project_output_and_retained_metadata_cannot_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mutation: str,
) -> None:
    """POSIX 校验读取期间的漂移；Windows 的共享读句柄须在写入发生前拒绝它。"""

    root, assets = tmp_path / "package", tmp_path / "assets"
    package, group, members, document, _layer = project_package(root)
    for relative, raw in members.items():
        _write(assets, f"{group.relative_root}/{relative}", raw)
    media = tmp_path / "index.json"
    media.write_bytes(_json(document))
    distribution.retain_package_index(package, assets, media)
    if mutation == "different_output":
        local = decode_json(members["index.json"])
        local["manifests"][0]["digest"] = "sha256:" + "f" * 64
        _write(assets, f"{group.relative_root}/index.json", _json(local))
        reason = "project_image_manifest_mismatch"
    else:
        cached = package_inputs.package_index_path(package, assets)
        original = cached.read_bytes()
        attempts: list[Path] = []

        def digest(path: Path, **kwargs: Any) -> str:
            result = regular_digest(path, **kwargs)
            attempts.append(path)
            information = cached.stat()
            if os.name == "nt":
                with pytest.raises(PermissionError):
                    cached.write_bytes(original[:-1] + b" ")
            else:
                cached.write_bytes(original[:-1] + b" ")
                os.utime(cached, ns=(information.st_atime_ns, information.st_mtime_ns))
            return result

        monkeypatch.setattr(project_images, "regular_digest", digest)
        reason = "package_resource_inputs_changed"
        if os.name == "nt":
            states = status_package_resources(root, assets, expected_description_sha256=package.description_digest)
            assert attempts and cached.read_bytes() == original
            assert {item.status for item in states[0][1]} == {"ready"}
            return
    with pytest.raises(AssetPreparationError, match=reason):
        status_package_resources(root, assets, expected_description_sha256=package.description_digest)
