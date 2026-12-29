"""验证标准包压缩原件、静态描述与精确载荷的单遍闭合，不调用容器或网络。"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import tarfile
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from agent_contracts.deployment.package import DeploymentPackage, PackageFile, PackageManagement
from scripts.common.deployment_package import verify_package_archive
from scripts.common.stable_file_input import consume_stable_regular_file
from scripts.release.standard_package import _write_archive
from tests.unit.deployment.package_test_support import image_archive_members, package_archive_bytes


@pytest.fixture
def package_payloads() -> tuple[DeploymentPackage, dict[str, bytes]]:
    """微型工具字节仅用于静态归档协议验证，不把样本当作可执行运行环境。"""
    payloads = {
        "deploy/deploy.py": b"entry", "management/python": b"python", "management/uv": b"uv",
        "runtime/empty": b"", "runtime/" + "目录" * 35 + ".txt": "数据".encode(),
    }
    files = tuple(
        PackageFile(name, hashlib.sha256(raw).hexdigest(), len(raw), name.startswith("management/"))
        for name, raw in sorted(payloads.items())
    )
    package = DeploymentPackage(
        "7.8.9",
        {"commit": "a" * 40, "tree_digest": "b" * 64, "commit_time": "2026-11-08T00:00:00Z"},
        {"os": "linux", "architecture": "amd64", "runtime_mode": "management"},
        ("toolchain/python", "toolchain/uv"),
        files,
        PackageManagement(
            "management/python",
            "management/uv",
            "deploy/deploy.py",
            "3.12.10",
            "0.13.7",
            ("lyraflockDeploymentPlan/v6",),
            ("lyraflockDeploymentRun/v4",),
            ("lyraflockDeploymentInstanceBinding/v1",),
        ),
        "c" * 64,
        {},
        (),
    )
    return package, payloads


@pytest.mark.skipif(os.name != "posix", reason="本例核对 Linux 构建器投影的 POSIX 执行位")
def test_archive_verifier_consumes_actual_producer_output_without_extraction(
    tmp_path: Path, package_payloads: tuple[DeploymentPackage, dict[str, bytes]],
) -> None:
    package, payloads = package_payloads
    root, archive = tmp_path / "payload", tmp_path / "package.tar.gz"
    for item in package.files:
        path = root / item.path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payloads[item.path])
        path.chmod(0o755 if item.executable else 0o644)
    (root / "deploy/package.json").write_bytes(package.canonical_bytes())
    _write_archive(root, package, archive)
    observed, digest, size = verify_package_archive(archive, expected_description_sha256=package.description_digest)
    assert observed.canonical_bytes() == package.canonical_bytes()
    assert (digest, size) == (hashlib.sha256(archive.read_bytes()).hexdigest(), archive.stat().st_size)
    assert sorted(path.name for path in tmp_path.iterdir()) == ["package.tar.gz", "payload"]


@pytest.mark.parametrize("mutation", (
    "description_not_first", "missing", "extra", "reordered", "content", "mode", "owner", "pax_note", "link",
    "tar_tail", "gzip_name", "concatenated_gzip", "truncated", "gzip_crc",
))
def test_archive_rejects_payload_and_container_metadata_outside_fixed_description(
    tmp_path: Path, package_payloads: tuple[DeploymentPackage, dict[str, bytes]], mutation: str,
) -> None:
    package, payloads = package_payloads
    archive = tmp_path / "package.tar.gz"
    archive.write_bytes(package_archive_bytes(package, payloads, mutation))
    with pytest.raises(ValueError, match="package_archive_"):
        verify_package_archive(archive)
    assert [path.name for path in tmp_path.iterdir()] == [archive.name]


def test_archive_requires_selected_description_identity(
    tmp_path: Path, package_payloads: tuple[DeploymentPackage, dict[str, bytes]],
) -> None:
    package, payloads = package_payloads
    archive = tmp_path / "package.tar.gz"
    archive.write_bytes(package_archive_bytes(package, payloads))
    with pytest.raises(ValueError, match="package_description_digest_mismatch"):
        verify_package_archive(archive, expected_description_sha256="d" * 64)


@pytest.mark.parametrize("mutation", ("none", "extra", "layer"))
def test_outer_archive_binds_inner_image_content_in_the_same_source_stream(
    tmp_path: Path, package_payloads: tuple[DeploymentPackage, dict[str, bytes]],
    monkeypatch: pytest.MonkeyPatch, mutation: str,
) -> None:
    """外层重新计算全部摘要也不能掩盖未绑定镜像成员或与固定 config 不同的层。"""
    from scripts.common import deployment_package

    members, image_id = image_archive_members(compressed=True)
    if mutation == "extra":
        raw = b"synthetic-private-host"
        members["blobs/sha256/" + hashlib.sha256(raw).hexdigest()] = raw
    elif mutation == "layer":
        docker = json.loads(members["manifest.json"])
        old_layer = docker[0]["Layers"][0]
        layer = bytearray(gzip.decompress(members.pop(old_layer)))
        layer[512] ^= 1
        raw = gzip.compress(bytes(layer), mtime=0)
        digest = "sha256:" + hashlib.sha256(raw).hexdigest()
        path = "blobs/sha256/" + digest[7:]
        members[path] = raw
        docker[0]["Layers"] = [path]
        members["manifest.json"] = json.dumps(docker).encode()
        index = json.loads(members["index.json"])
        descriptor = index["manifests"][0]
        manifest = json.loads(members.pop("blobs/sha256/" + descriptor["digest"][7:]))
        manifest["layers"][0].update(digest=digest, size=len(raw))
        body = json.dumps(manifest).encode()
        manifest_digest = hashlib.sha256(body).hexdigest()
        members["blobs/sha256/" + manifest_digest] = body
        descriptor.update(digest="sha256:" + manifest_digest, size=len(body))
        members["index.json"] = json.dumps(index).encode()
    image_archive = io.BytesIO()
    with tarfile.open(fileobj=image_archive, mode="w") as contents:
        for name, raw in sorted(members.items()):
            header = tarfile.TarInfo(name)
            header.size = len(raw)
            contents.addfile(header, io.BytesIO(raw))
    package, payloads = package_payloads
    image_path = "images/backend.tar"
    raw_image = image_archive.getvalue()
    payloads = dict(sorted({**payloads, image_path: raw_image}.items()))
    package = replace(package, platform={**package.platform, "runtime_mode": "container"},
                      files=tuple(sorted((*package.files, PackageFile(
                          image_path, hashlib.sha256(raw_image).hexdigest(), len(raw_image), False,
                      )), key=lambda item: item.path)), images={"backend": {
                          "archive": image_path, "image_id": image_id,
                          "reference": "registry.example/image@sha256:" + "a" * 64,
                      }})
    archive = tmp_path / "runtime.tar.gz"
    archive.write_bytes(package_archive_bytes(package, payloads))
    calls = []

    def track(path: Path, **kwargs: Any) -> Any:
        calls.append(path)
        return consume_stable_regular_file(path, **kwargs)

    monkeypatch.setattr(deployment_package, "consume_stable_regular_file", track)
    if mutation == "none":
        observed, digest, size = verify_package_archive(archive)
        assert observed == package
        assert (digest, size) == (hashlib.sha256(archive.read_bytes()).hexdigest(), archive.stat().st_size)
    else:
        reason = "unbound_members" if mutation == "extra" else "layer_identity_mismatch"
        with pytest.raises(ValueError, match="package_image_archive_" + reason):
            verify_package_archive(archive)
    assert calls == [archive]
    assert list(tmp_path.iterdir()) == [archive]
