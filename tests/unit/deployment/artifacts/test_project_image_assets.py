"""核对项目镜像的源码身份、构建上下文、OCI 层和发布标签。"""

from __future__ import annotations

import gzip
import hashlib
import json
import subprocess
import tarfile
from collections.abc import Sequence
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

import pytest

from scripts.assets import distribution, package_inputs
from scripts.assets.groups import AssetFile, AssetGroup, AssetReference
from scripts.assets.locked_inputs import AssetPreparationError
from scripts.common.repository_layout import REPOSITORY_ROOT
from tests.unit.deployment.artifacts.asset_test_support import _index, _tar, _write


@pytest.mark.parametrize("image_code", ("project-service", "docling-worker"))
def test_project_image_planner_preserves_real_locked_inputs_and_frozen_policy(
    image_code: str,
) -> None:
    """镜像输入组保留真实锁中的全部字段，冻结策略的嵌套变动会改变输入身份。"""
    from types import MappingProxyType

    from scripts.assets import project_image_inputs

    source = REPOSITORY_ROOT
    locked = project_image_inputs.read_project_image_lock(source)
    original_policy = locked.parser.parser_policy
    assert isinstance(original_policy, MappingProxyType)
    source_commit = "c" * 40
    module = f"knowledge-base/{image_code}"

    if image_code == "project-service":
        selected = locked.project
        previous_record = asdict(selected)
        changed = replace(locked, project=replace(
            selected, runtime_tools=replace(selected.runtime_tools, oci_index_digest="sha256:" + "e" * 64),
        ))
    else:
        # 独立用原字段和普通 JSON 映射得到期望记录；不调用生产投影生成期望。
        previous_record = asdict(replace(locked.parser, parser_policy=dict(original_policy)))
        resources = original_policy["resources"]
        assert isinstance(resources, dict) and isinstance(resources["cpu_count"], int)
        changed_policy = MappingProxyType({**original_policy, "resources": MappingProxyType({
            **resources, "cpu_count": resources["cpu_count"] + 1,
        })})
        changed = replace(locked, parser=replace(locked.parser, parser_policy=changed_policy))
    original_json = json.dumps(
        previous_record, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False,
    )
    first = project_image_inputs.plan_project_image_group(
        source, "linux/amd64", module, read_snapshot=lambda _: (source_commit, locked),
    )
    reference = next(
        item for item in first.references if item.source_lock == "docs/knowledge_base/contract/candidate-lock.json"
    )
    assert reference.digest == hashlib.sha256(original_json.encode()).hexdigest()
    updated = project_image_inputs.plan_project_image_group(
        source, "linux/amd64", module, read_snapshot=lambda _: (source_commit, changed),
    )
    assert updated.input_id != first.input_id
    assert locked.parser.parser_policy is original_policy
    assert isinstance(changed.parser.parser_policy, MappingProxyType)


@pytest.mark.parametrize("image_code", ("project-service", "docling-worker"))
def test_project_image_copy_preserves_native_layers_and_rejects_stale_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, image_code: str,
) -> None:
    """两个镜像独立绑定当前 S/context，原生 cp 保留层摘要；旧 context 和旧 Release 均拒绝。"""
    from scripts.assets import project_images

    source = tmp_path / "source"
    source.mkdir()
    module = f"knowledge-base/{image_code}"
    source_commit = "c" * 40
    group = AssetGroup.from_inputs(
        "linux/amd64", module, (), [AssetReference.from_value("git", "source_commit", source_commit)],
    )
    context = project_images.ProjectContext(source_commit, "sha256:" + "b" * 64, "sha256:" + "d" * 64)
    monkeypatch.setattr(project_images, "plan_project_image_group", lambda *_args, **_kwargs: group)
    _write(source, "scripts/assets/catalog.toml", (
        f'[modules."{module}"]\nkind="project-image"\nimage_code="{image_code}"\n'
    ).encode())
    assets = tmp_path / "assets"
    layout = assets / group.relative_root
    layer = b"same reusable dependency layer"
    layer_digest = "sha256:" + hashlib.sha256(layer).hexdigest()
    config = json.dumps({"architecture": "amd64", "os": "linux", "config": {"Labels": {
        "com.lyraflock-kb.image-code": image_code,
        "com.lyraflock-kb.build-input-manifest-digest": context.manifest_digest,
        "com.lyraflock-kb.project-runtime-wheel-sha256": context.runtime_wheel_digest,
    }}}).encode()
    config_digest = "sha256:" + hashlib.sha256(config).hexdigest()
    manifest = json.dumps({
        "schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "config": {
            "mediaType": "application/vnd.oci.image.config.v1+json", "digest": config_digest, "size": len(config),
        },
        "layers": [{
            "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip", "digest": layer_digest, "size": len(layer),
        }],
    }).encode()
    manifest_digest = "sha256:" + hashlib.sha256(manifest).hexdigest()
    descriptor = {
        "mediaType": "application/vnd.oci.image.manifest.v1+json", "digest": manifest_digest, "size": len(manifest),
    }
    _write(layout, "index.json", json.dumps({"schemaVersion": 2, "manifests": [descriptor]}).encode())
    _write(layout, "oci-layout", b'{"imageLayoutVersion":"1.0.0"}')
    for digest, raw in ((manifest_digest, manifest), (config_digest, config), (layer_digest, layer)):
        _write(layout, f"blobs/sha256/{digest[7:]}", raw)

    class NativeRegistry(distribution.Oras):
        def __init__(self) -> None:
            self.calls: list[list[str]] = []
            self.available = False
            self.invalid_size = False

        def raw(self, arguments: Sequence[str], **_kwargs: Any) -> bytes:
            self.calls.append(list(arguments))
            if list(arguments[:3]) == ["manifest", "fetch", "--descriptor"]:
                if not self.available:
                    raise package_inputs.DistributionError("registry_artifact_missing")
                return json.dumps(descriptor).encode()
            if arguments[0] == "copy":
                assert "--from-oci-layout" in arguments
                self.available = True
                return b""
            if arguments[0] == "blob":
                digest = arguments[-1].rpartition("@")[2]
                if "--output" in arguments:
                    Path(arguments[arguments.index("--output") + 1]).write_bytes(
                        config if digest == config_digest else layer
                    )
                    return b""
                size = len(config) if digest == config_digest else len(layer)
                return json.dumps({"digest": digest, "size": float(size) if self.invalid_size else size}).encode()
            return manifest

    client = NativeRegistry()
    materialized = project_images.verify_project_image(group, source, layout, context)
    immutable = distribution.push_group(
        client, "example/project", materialized.group, assets, source_root=source, project_context=context,
    )
    assert immutable.endswith("@" + manifest_digest)
    destination = tmp_path / "receiver"
    destination.mkdir()
    old = destination / group.platform / group.module / ("f" * 64)
    _write(old, f"blobs/sha256/{layer_digest[7:]}", layer)
    original_index = (layout / "index.json").read_bytes()
    _write(destination / group.relative_root, "index.json", original_index)
    distribution.pull_group(client, immutable, group, destination, source_root=source, project_context=context)
    recovered = project_images.verify_project_image(group, source, destination / group.relative_root, context)
    assert recovered.manifest == manifest and recovered.manifest_digest == manifest_digest
    assert (destination / group.relative_root / "index.json").read_bytes() == original_index
    downloads = [call for call in client.calls if "--output" in call]
    assert len(downloads) == 1 and downloads[0][-1].endswith(config_digest)
    assert not any("--to-oci-layout" in call for call in client.calls)
    assert all(call[0] not in {"push", "pull"} for call in client.calls)
    assert (destination / group.relative_root / f"blobs/sha256/{layer_digest[7:]}").read_bytes() == layer
    with pytest.raises(AssetPreparationError, match="project_image_context_mismatch"):
        project_images.verify_project_image(
            group, source, layout, replace(context, manifest_digest="sha256:" + "e" * 64),
        )
    with pytest.raises(AssetPreparationError, match="project_image_source_changed"):
        project_images.verify_project_image(group, source, layout, replace(context, source_commit="a" * 40))
    index = _index(group)
    with pytest.raises(package_inputs.DistributionError, match="project_image_release_source_mismatch"):
        package_inputs.select_artifact(index, group)
    with pytest.raises(package_inputs.DistributionError, match="project_build_context_missing"):
        distribution.push_group(client, "example/project", group, assets, source_root=source)
    descriptor["size"] = len(manifest) + 1
    with pytest.raises(package_inputs.DistributionError, match="^project_image_output_conflict$"):
        distribution.push_group(
            client, "example/project", materialized.group, assets, source_root=source,
            project_context=context, frozen=materialized,
        )
    descriptor["size"] = len(manifest)
    client.invalid_size = True
    with pytest.raises(package_inputs.DistributionError, match="^registry_blob_identity_mismatch$"):
        distribution.push_group(
            client, "example/project", materialized.group, assets, source_root=source,
            project_context=context, frozen=materialized,
        )
    (layout / f"blobs/sha256/{layer_digest[7:]}").write_bytes(b"corrupted")
    with pytest.raises(AssetPreparationError):
        project_images.verify_project_image(group, source, layout, context)


def test_project_uv_identity_reads_locked_linux_member_without_extracting_or_executing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Windows 发布者只读已锁 Linux 原包成员身份，不创建 native 树或执行 Linux 二进制。"""
    from scripts.assets import project_images

    payload = b"\x7fELF\x02\x01" + b"\x00" * 12 + b"\x3e\x00" + b"fixture"
    archive_name = "uv-linux.tar.gz"
    tar = _tar(tmp_path / "tool.tar", [("uv-linux/uv", payload, tarfile.REGTYPE)])
    raw = gzip.compress(tar.read_bytes(), mtime=0)
    group = AssetGroup.from_inputs("linux/amd64", "toolchain/uv", [
        AssetFile(archive_name, hashlib.sha256(raw).hexdigest(), maximum_bytes=len(raw)),
    ], ())
    locked = _write(tmp_path / group.relative_root, archive_name, raw)
    monkeypatch.setattr(project_images, "plan_groups", lambda *_args, **_kwargs: (group,))
    catalog = {"modules": {"toolchain/uv": {
        "entrypoints": {"linux/amd64": {"uv": "{archive_stem}/uv"}},
    }}}
    monkeypatch.setattr(subprocess, "run", lambda *_args, **_kwargs: pytest.fail("readonly must not execute"))
    before = {path.relative_to(tmp_path).as_posix() for path in tmp_path.rglob("*")}
    digest = project_images._uv_member_digest(tmp_path, tmp_path, catalog)
    assert digest == "sha256:" + hashlib.sha256(payload).hexdigest()
    assert {path.relative_to(tmp_path).as_posix() for path in tmp_path.rglob("*")} == before
    locked.write_bytes(raw + b"\0")
    with pytest.raises(AssetPreparationError, match="^asset_file_invalid$"):
        project_images._uv_member_digest(tmp_path, tmp_path, catalog)
    with pytest.raises(FileNotFoundError, match="project_build_context_missing"):
        project_images.verify_project_context(tmp_path, tmp_path, None)


def test_project_context_uses_builder_complete_manifest_digest_for_native_image_labels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """构建输入清单的自摘要不同于文件摘要；原生镜像标签绑定完整文件原始字节的 SHA-256。"""
    from scripts.assets import project_image_inputs, project_images
    from scripts.knowledge_base import generate_import_image_build_context as builder
    from scripts.knowledge_base._build_input_primitives import canonical_json_bytes

    locked = project_image_inputs.read_project_image_lock(REPOSITORY_ROOT)
    source_commit, wheel = "c" * 40, "d" * 64
    body = builder._build_manifest_v1(
        locked=locked, source_revision=source_commit, source_inventory=[], dependency_inventory=[],
        tool_identity_digest="sha256:" + "1" * 64, requirements_digest="sha256:" + "2" * 64,
        runtime_wheel_digest=wheel, docling_inventory=[], model_inventory=[], context_digests={},
    )
    raw = canonical_json_bytes(body)
    digest = "sha256:" + hashlib.sha256(raw).hexdigest()
    record_digest = body["record_digest"]
    assert isinstance(record_digest, str) and record_digest != digest
    output = tmp_path / "build"
    manifest_path = _write(output, "build-input-manifest.json", raw)
    component = AssetGroup.from_inputs("linux/amd64", "knowledge-base/build-components", (), ())
    tool = builder.ProjectToolchainIdentityV1("3.12.10", "x86_64-manylinux_2_36", "0.11.33", "sha256:" + "3" * 64)
    monkeypatch.setattr(project_images, "require_clean_revision_v1", lambda _root: (source_commit, 0))
    monkeypatch.setattr(project_images, "read_project_image_lock", lambda _root: locked)
    monkeypatch.setattr(project_images, "_uv_member_digest", lambda *_args: tool.uv_binary_sha256)
    monkeypatch.setattr(project_images, "read_project_toolchain_identity_v1", lambda **_kwargs: tool)
    def component_plan(
        _root: Path, *, platform: str, modules: list[str], catalog: dict[str, Any],
    ) -> tuple[AssetGroup, ...]:
        assert platform == "linux/amd64" and modules == ["knowledge-base/build-components"]
        assert modules[0] in catalog["modules"]
        return (component,)

    monkeypatch.setattr(project_images, "plan_groups", component_plan)
    verified: list[dict[str, Any]] = []

    def verified_context(**kwargs: Any) -> Path:
        verified.append(kwargs)
        return manifest_path

    monkeypatch.setattr(project_images, "verify_build_context_v1", verified_context)
    context = project_images.verify_project_context(REPOSITORY_ROOT, tmp_path, output)
    assert context.manifest_digest == digest and context.runtime_wheel_digest == "sha256:" + wheel
    assert len(verified) == 1 and verified[0]["locked"] is locked
    assert verified[0]["source_revision"] == source_commit and verified[0]["toolchain_identity"] is tool
    assert verified[0]["component_oci_root"] == tmp_path / component.relative_root

    module = "knowledge-base/project-service"
    group = AssetGroup.from_inputs(
        "linux/amd64", module, (), [AssetReference.from_value("git", "source_commit", source_commit)],
    )
    monkeypatch.setattr(project_images, "plan_project_image_group", lambda *_args, **_kwargs: group)
    _write(tmp_path, "scripts/assets/catalog.toml", (
        f'[modules."{module}"]\nkind="project-image"\nimage_code="project-service"\n'
    ).encode())
    config = canonical_json_bytes({"architecture": "amd64", "os": "linux", "config": {"Labels": {
        "com.lyraflock-kb.image-code": "project-service", "com.lyraflock-kb.build-input-manifest-digest": digest,
        "com.lyraflock-kb.project-runtime-wheel-sha256": "sha256:" + wheel,
    }}})
    layer = b"same original layer"

    def descriptor(payload: bytes, media_type: str) -> dict[str, object]:
        return {"digest": "sha256:" + hashlib.sha256(payload).hexdigest(), "size": len(payload),
                "mediaType": "application/vnd.oci.image." + media_type}

    image_manifest = canonical_json_bytes({"schemaVersion": 2,
        "config": descriptor(config, "config.v1+json"), "layers": [descriptor(layer, "layer.v1.tar")]})
    layout = tmp_path / "image"
    _write(layout, "index.json", canonical_json_bytes({"schemaVersion": 2,
        "manifests": [descriptor(image_manifest, "manifest.v1+json")]}))
    _write(layout, "oci-layout", b'{"imageLayoutVersion":"1.0.0"}')
    for payload in (config, layer, image_manifest):
        _write(layout, "blobs/sha256/" + hashlib.sha256(payload).hexdigest(), payload)
    assert project_images.verify_project_image(group, tmp_path, layout, context).manifest == image_manifest
    with pytest.raises(AssetPreparationError, match="project_image_context_mismatch"):
        project_images.verify_project_image(group, tmp_path, layout, replace(context, manifest_digest=record_digest))
