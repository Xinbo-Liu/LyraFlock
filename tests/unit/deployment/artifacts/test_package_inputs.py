"""标准包冻结需求、轻量查询与实际资源核验的接缝。"""

from __future__ import annotations

import hashlib
import os
from collections import Counter
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from agent_contracts.deployment.package import PackageFile
from agent_contracts.foundation.strict_json import loads_strict_json
from scripts.assets import oci_components, planning
from scripts.assets.files import ASSET_OBSERVATION_STATUSES
from scripts.assets.groups import AssetGroup, AssetReference
from scripts.assets.locked_inputs import AssetPreparationError, regular_digest
from scripts.assets.package_inputs import package_resource_groups, status_package_resources
from tests.repository_test_support import REPOSITORY_ROOT
from tests.unit.deployment.artifacts.asset_test_support import _file_group, _json, _package, _write


def _component(root: Path) -> tuple[AssetGroup, dict[str, bytes], str]:
    layer = b"large layer fixture"
    config = _json({"os": "linux", "architecture": "amd64"})

    def descriptor(raw: bytes, kind: str) -> dict[str, Any]:
        return {"mediaType": "application/vnd.oci.image." + kind,
                "digest": "sha256:" + hashlib.sha256(raw).hexdigest(), "size": len(raw)}

    manifest = _json({"schemaVersion": 2, "config": descriptor(config, "config.v1+json"),
                      "layers": [descriptor(layer, "layer.v1.tar")]})
    index = _json({"schemaVersion": 2, "manifests": [
        {**descriptor(manifest, "manifest.v1+json"), "platform": {"os": "linux", "architecture": "amd64"}},
    ]})
    locked = "registry.example/tiny:1@sha256:" + hashlib.sha256(index).hexdigest()
    _write(root, "release/supply-chain.lock.json", _json({"container_images": {"tiny": locked}}))
    _write(root, "scripts/assets/catalog.toml", b'[modules."supply-chain/components"]\nkind="supply-components"\n')
    group = AssetGroup.from_inputs("linux/amd64", "supply-chain/components", (), (
        AssetReference.from_value("release/supply-chain.lock.json", "container_images/tiny", locked),
    ))
    members = {"tiny/index.json": index, "tiny/oci-layout": _json({"imageLayoutVersion": "1.0.0"})}
    for raw in (config, manifest, layer):
        members["tiny/blobs/sha256/" + hashlib.sha256(raw).hexdigest()] = raw
    return group, members, "tiny/blobs/sha256/" + hashlib.sha256(layer).hexdigest()


def test_package_requirements_are_sufficient_without_source_or_tools(tmp_path: Path) -> None:
    root, assets = tmp_path / "package", tmp_path / "assets"
    group = _file_group()
    package = _package(root, (group,))
    seen: Counter[Path] = Counter()

    def read(path: Path) -> bytes:
        seen[path] += 1
        assert "management" not in path.parts
        return path.read_bytes()

    assert package_resource_groups(root, expected_description_sha256=package.description_digest,
                                   read_bytes=read) == (group,)
    assert set(seen) == {root / "deploy/package.json", root / package.resources[0]["requirements"]}
    assert all(count == 1 for count in seen.values())
    assert not assets.exists()
    missing = status_package_resources(root, assets, expected_description_sha256=package.description_digest)
    assert missing[0][1][0].status == "missing"
    _write(assets, f"{group.relative_root}/model.bin", b"model")
    observed = status_package_resources(root, assets, expected_description_sha256=package.description_digest)
    assert observed[0][0] == group
    assert observed[0][1][0].status == "ready"
    _write(assets, f"{group.relative_root}/model.bin", b"wrong")
    changed = status_package_resources(root, assets, expected_description_sha256=package.description_digest)
    assert changed[0][1][0].status == "hash_mismatch"


@pytest.mark.parametrize("mutation", ("bytes", "identity", "unknown", "url", "description"))
def test_package_requirements_bind_exact_members_and_original_group(tmp_path: Path, mutation: str) -> None:
    root = tmp_path / "package"
    package = _package(root, (_file_group(),))
    path = root / package.resources[0]["requirements"]
    if mutation == "description":
        expected = "d" * 64
    else:
        document = loads_strict_json(path.read_text())
        assert isinstance(document, dict)
        if mutation in {"bytes", "identity"}:
            document["files"][0]["digest"] = "e" * 64
        elif mutation == "unknown":
            document["ignore"] = "not allowed"
        else:
            document["files"][0]["url"] = "https://user:secret@example.invalid/file"
        raw = _json(document)
        path.write_bytes(raw)
        if mutation != "bytes":
            replacement = PackageFile(
                path.relative_to(root).as_posix(), hashlib.sha256(raw).hexdigest(), len(raw), False,
            )
            package = replace(package, files=tuple(replacement if member.path == replacement.path else member
                                                  for member in package.files))
            (root / "deploy/package.json").write_bytes(package.canonical_bytes())
        expected = package.description_digest
    with pytest.raises(AssetPreparationError, match="package_"):
        package_resource_groups(root, expected_description_sha256=expected)


def test_package_oci_query_reads_only_fixed_metadata_and_resume_verifies_layer_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, assets = tmp_path / "package", tmp_path / "assets"
    group, members, layer = _component(root)
    package = _package(root, (group,))
    for relative, raw in members.items():
        _write(assets, f"{group.relative_root}/{relative}", raw)
    reads: Counter[Path] = Counter()

    def metadata(path: Path) -> bytes:
        assert path != assets / group.relative_root / layer
        assert "management" not in path.parts
        reads[path] += 1
        return path.read_bytes()

    actual = package_resource_groups(root, expected_description_sha256=package.description_digest,
                                     asset_root=assets, read_bytes=metadata)
    assert {member.relative_path for member in actual[0].files} == set(members)
    assert all(count == 1 for count in reads.values())
    payload_reads: Counter[Path] = Counter()

    def counted(path: Path, **options: Any) -> str:
        payload_reads[path] += 1
        return regular_digest(path, **options)

    monkeypatch.setattr(oci_components, "regular_digest", counted)
    observed = status_package_resources(root, assets, expected_description_sha256=package.description_digest)
    assert observed[0][0] == actual[0]
    assert {item.status for item in observed[0][1]} == {"ready"}
    assert payload_reads[assets / group.relative_root / layer] == 1
    (assets / group.relative_root / layer).unlink()
    missing = status_package_resources(root, assets, expected_description_sha256=package.description_digest)
    assert {item.relative_path for item in missing[0][1] if item.status == "missing"} == {
        f"{group.relative_root}/{layer}",
    }
    assert {item.status for item in missing[0][1]} <= ASSET_OBSERVATION_STATUSES
    (assets / group.relative_root / "tiny/index.json").unlink()
    incomplete = status_package_resources(root, assets, expected_description_sha256=package.description_digest)
    assert incomplete[0][0] == group
    assert [(item.relative_path, item.status) for item in incomplete[0][1]] == [
        (group.relative_root, "metadata_missing"),
    ]


@pytest.mark.parametrize("mutation", ("changed", "missing", "undeclared"))
def test_package_oci_uses_declared_source_bytes_and_rejects_later_catalog(tmp_path: Path, mutation: str) -> None:
    root, assets = tmp_path / "package", tmp_path / "assets"
    group, members, _layer = _component(root)
    package = _package(root, (group,))
    for relative, raw in members.items():
        _write(assets, f"{group.relative_root}/{relative}", raw)
    catalog = root / "scripts/assets/catalog.toml"
    if mutation == "changed":
        catalog.write_bytes(b'[modules]\n')
    elif mutation == "missing":
        catalog.unlink()
    else:
        package = replace(package, files=tuple(item for item in package.files
                                              if item.path != "scripts/assets/catalog.toml"))
        (root / "deploy/package.json").write_bytes(package.canonical_bytes())
    with pytest.raises(AssetPreparationError, match="package_resource_(member|source)"):
        package_resource_groups(root, expected_description_sha256=package.description_digest, asset_root=assets)


def test_candidate_input_closure_reuses_one_original_capture(tmp_path: Path) -> None:
    source = REPOSITORY_ROOT
    candidate = tmp_path / "candidate-lock.json"
    raw = (source / "docs/knowledge_base/contract" / candidate.name).read_bytes() + b"\n"
    candidate.write_bytes(raw)
    candidate.with_name("SHA256SUMS.txt").write_text(hashlib.sha256(raw).hexdigest() + "  candidate-lock.json\n")
    group, = planning.plan_groups(
        source, platform="linux/amd64", modules=("knowledge-base/build-components",), candidate_lock=candidate,
    )
    reads: Counter[Path] = Counter()

    def fixed(path: Path) -> bytes:
        reads[path] += 1
        return path.read_bytes()

    assert oci_components.component_sources(group, source, reader=fixed)
    required = set(planning.group_input_paths(group))
    assert "docs/knowledge_base/contract/SHA256SUMS.txt" in required
    assert {path.relative_to(source).as_posix() for path in reads} <= required
    assert all(count == 1 for count in reads.values())


@pytest.mark.skipif(os.name != "posix", reason="该探针通过 POSIX 原地改写制造读取期漂移")
@pytest.mark.parametrize("changed", ("requirements", "catalog", "index"))
def test_package_status_rejects_small_input_drift_during_layer_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: str,
) -> None:
    root, assets = tmp_path / "package", tmp_path / "assets"
    group, members, layer = _component(root)
    package = _package(root, (group,))
    for relative, raw in members.items():
        _write(assets, f"{group.relative_root}/{relative}", raw)
    target = {
        "requirements": root / package.resources[0]["requirements"],
        "catalog": root / "scripts/assets/catalog.toml",
        "index": assets / group.relative_root / "tiny/index.json",
    }[changed]
    reads = 0

    def mutate(path: Path, **options: Any) -> str:
        nonlocal reads
        result = regular_digest(path, **options)
        if path == assets / group.relative_root / layer:
            reads += 1
            before = target.stat()
            raw = target.read_bytes()
            target.write_bytes(raw[:-1] + (b" " if raw[-1:] != b" " else b"\n"))
            os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
        return result

    monkeypatch.setattr(oci_components, "regular_digest", mutate)
    with pytest.raises(AssetPreparationError, match="package_resource_inputs_changed"):
        status_package_resources(root, assets, expected_description_sha256=package.description_digest)
    assert reads == 1
