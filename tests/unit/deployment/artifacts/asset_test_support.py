"""资产与标准包测试共用的静态原件、索引和内存 Registry，不连接外部服务。"""

from __future__ import annotations

import hashlib
import io
import json
import os
import tarfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from agent_contracts.deployment.package import DeploymentPackage, PackageFile, PackageManagement
from agent_contracts.foundation.strict_json import dumps_canonical_json
from scripts.assets import distribution, package_inputs, planning
from scripts.assets.groups import AssetFile, AssetGroup, AssetReference

_PRODUCT_VERSION = ".".join(("7", "8", "9"))


def _json(value: object) -> bytes:
    return (dumps_canonical_json(value) + "\n").encode()


def _write(root: Path, relative: str, raw: bytes) -> Path:
    """在测试根写入原件并返回实际路径。"""
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return path


def _tar(path: Path, members: Sequence[tuple[str, bytes, bytes]]) -> Path:
    """将名称、内容及 tar 类型三元组写入微型原包，返回路径。"""
    with tarfile.open(path, "w", format=tarfile.USTAR_FORMAT) as archive:
        for name, data, kind in members:
            member = tarfile.TarInfo(name)
            member.type = kind
            member.size = len(data) if kind == tarfile.REGTYPE else 0
            member.mode = 0o755
            if kind in {tarfile.SYMTYPE, tarfile.LNKTYPE}:
                member.linkname = "../../outside"
            archive.addfile(member, io.BytesIO(data) if member.isfile() else None)
    return path


def _package(root: Path, groups: tuple[AssetGroup, ...]) -> DeploymentPackage:
    """从临时目录的原件字节生成期望描述，管理成员只作静态样本。"""

    from scripts.release.standard_package import _resource_inputs

    management = ("management/python", "management/uv")
    for relative in ("deploy/deploy.py", *management):
        _write(root, relative, relative.encode())
        (root / relative).chmod(0o755 if relative in management else 0o644)
    # 静态包夹具使用纯需求投影，不执行只支持 Linux 的正式发布落盘流程。
    inputs = _resource_inputs(groups, {"python": "management/python", "uv": "management/uv"})
    for resource, raw in inputs:
        _write(root, resource["requirements"], raw)
    resources = tuple(resource for resource, _raw in inputs)
    files = []
    for path in root.rglob("*"):
        if path.is_file():
            relative = path.relative_to(root).as_posix()
            content = path.read_bytes()
            files.append(PackageFile(
                relative, hashlib.sha256(content).hexdigest(), len(content), executable=relative in management,
            ))
    package = DeploymentPackage(
        _PRODUCT_VERSION,
        {"commit": "a" * 40, "tree_digest": "b" * 64, "commit_time": "2026-11-08T00:00:00Z"},
        {"os": "linux", "architecture": "amd64", "runtime_mode": "management"},
        ("toolchain/python", "toolchain/uv", *(group.module for group in groups)),
        tuple(sorted(files, key=lambda member: member.path)),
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
        resources,
    )
    _write(root, "deploy/package.json", package.canonical_bytes())
    return package


def _group(payload: bytes = b"original", name: str = "member.dat", *, module: str = "sample") -> AssetGroup:
    """以 payload、成员名称和用途构造小型真实锁组，返回正式规划 DTO。"""
    from scripts.assets.runtime import host_target

    item = AssetFile(name, hashlib.sha256(payload).hexdigest(), maximum_bytes=max(1, len(payload)))
    reference = AssetReference("sample.lock", module, hashlib.sha256(b"lock selection").hexdigest())
    return AssetGroup.from_inputs(host_target(), module, [item], [reference])


def _file_group() -> AssetGroup:
    return AssetGroup.from_inputs(
        "shared/noarch", "models/example", (AssetFile("model.bin", hashlib.sha256(b"model").hexdigest()),),
        (AssetReference.from_value("release/supply-chain.lock.json", "models/example", "original"),),
    )


def _index(group: AssetGroup) -> dict[str, Any]:
    """将指定组放进合成 Release；摘要绑定由正式校验器消费。"""
    return {
        "schema": package_inputs.INDEX_SCHEMA,
        "repository": "example/project",
        "source_commit": "a" * 40,
        "release_version": _PRODUCT_VERSION,
        "artifacts": [
            {"name": "package.json", "kind": "package-description", "size_bytes": 4, "sha256": "c" * 64},
            {"name": "runtime.tar.gz", "kind": "runtime-package", "size_bytes": 8, "sha256": "d" * 64,
             "description_sha256": "c" * 64, "modules": ["backend/runtime"],
             "platform": {"os": "linux", "architecture": "amd64", "runtime_mode": "container"}},
        ],
        "groups": [{
            "platform": group.platform,
            "module": group.module,
            "input_id": group.input_id,
            "artifact": "ghcr.io/example/project-assets@sha256:" + "b" * 64,
        }],
    }


class _Registry(distribution.Oras):
    """以内存原文件模拟逐 blob 传输，实际文件校验仍由生产实现完成。"""

    def __init__(self, group: AssetGroup, members: dict[str, bytes], *, available: bool = True) -> None:
        """为微型原件建立运输清单；可模拟新组尚未发布。"""
        self.calls: list[tuple[str, ...]] = []
        self.available = available
        self.blobs = {"sha256:" + hashlib.sha256(raw).hexdigest(): raw for raw in members.values()}
        self.blobs["sha256:" + hashlib.sha256(b"{}").hexdigest()] = b"{}"
        self.manifest_bytes = distribution.canonical_bytes({
            "schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "artifactType": distribution.ARTIFACT_TYPE,
            "config": {"mediaType": "application/vnd.oci.empty.v1+json",
                       "digest": "sha256:" + hashlib.sha256(b"{}").hexdigest(), "size": 2},
            "annotations": {"io.lyraflock.asset.input": group.input_id, "io.lyraflock.asset.platform": group.platform,
                            "io.lyraflock.asset.module": group.module,
                            "org.opencontainers.image.source": "https://github.com/example/project"},
            "layers": [{"mediaType": distribution.LAYER_TYPE,
                        "digest": "sha256:" + hashlib.sha256(raw).hexdigest(), "size": len(raw),
                        "annotations": {"org.opencontainers.image.title": name, "io.lyraflock.asset.mode": "0644"}}
                       for name, raw in sorted(members.items())],
        })

    @property
    def reference(self) -> str:
        """返回当前原 manifest 字节的固定引用。"""
        return "ghcr.io/example/project-assets@sha256:" + hashlib.sha256(self.manifest_bytes).hexdigest()

    def raw(self, arguments: Sequence[str], **kwargs: Any) -> bytes:
        """只实现正式 manifest/blob 命令，不提供整组 pull 或 tar 包装行为。"""
        self.calls.append(tuple(arguments))
        if arguments[:2] == ["manifest", "push"]:
            self.manifest_bytes = Path(arguments[-1]).read_bytes()
            self.available = True
        if arguments[0] == "manifest":
            if not self.available:
                raise package_inputs.DistributionError("registry_artifact_missing")
            if "--descriptor" in arguments:
                return json.dumps({"digest": self.reference.rpartition("@")[2],
                                   "size": len(self.manifest_bytes)}).encode()
            return self.manifest_bytes
        assert arguments[0] == "blob"
        reference = arguments[-2] if arguments[1] == "push" else arguments[-1]
        digest = reference.rpartition("@")[2]
        if arguments[1] == "push":
            data = Path(arguments[-1]).read_bytes()
            assert digest == "sha256:" + hashlib.sha256(data).hexdigest()
            self.blobs[digest] = data
        if digest not in self.blobs:
            raise package_inputs.DistributionError("registry_artifact_missing")
        data = self.blobs[digest]
        if "--output" in arguments:
            Path(arguments[arguments.index("--output") + 1]).write_bytes(data)
            return b""
        return json.dumps({"digest": digest, "size": len(data)}).encode()


def project_package(
    root: Path,
) -> tuple[DeploymentPackage, AssetGroup, dict[str, bytes], dict[str, Any], str]:
    """静态原生 OCI 与包合同样本；固定输出摘要代替消费端不具备的源码检出。"""
    module = "knowledge-base/project-service"
    spec = {"kind": "project-image", "image_code": "project-service", "build_input": "project"}
    _write(root, "scripts/assets/catalog.toml", (
        b'[modules."knowledge-base/project-service"]\nkind="project-image"\n'
        b'image_code="project-service"\nbuild_input="project"\n'
    ))
    group = AssetGroup.from_inputs("linux/amd64", module, (), (
        AssetReference.from_value("git", "source_commit", "a" * 40),
        AssetReference.from_value("docs/knowledge_base/contract/candidate-lock.json", "project", "fixed-input"),
        AssetReference.from_value("scripts/assets/catalog.toml", f"modules/{module}", spec),
    ))
    layer = b"project layer fixture"
    config = _json({"os": "linux", "architecture": "amd64", "config": {"Labels": {
        "com.lyraflock-kb.image-code": "project-service",
        "com.lyraflock-kb.build-input-manifest-digest": "sha256:" + "c" * 64,
        "com.lyraflock-kb.project-runtime-wheel-sha256": "d" * 64,
    }}})

    def descriptor(raw: bytes, kind: str) -> dict[str, Any]:
        return {"mediaType": "application/vnd.oci.image." + kind,
                "digest": "sha256:" + hashlib.sha256(raw).hexdigest(), "size": len(raw)}

    manifest = _json({"schemaVersion": 2, "config": descriptor(config, "config.v1+json"),
                      "layers": [descriptor(layer, "layer.v1.tar")]})
    digest = "sha256:" + hashlib.sha256(manifest).hexdigest()
    oci_index = _json({"schemaVersion": 2, "manifests": [
        {**descriptor(manifest, "manifest.v1+json"), "platform": {"os": "linux", "architecture": "amd64"}},
    ]})
    members = {"index.json": oci_index, "oci-layout": _json({"imageLayoutVersion": "1.0.0"})}
    for raw in (config, manifest, layer):
        members["blobs/sha256/" + hashlib.sha256(raw).hexdigest()] = raw
    package = _package(root, (group,))
    index = {
        "schema": package_inputs.INDEX_SCHEMA, "repository": "example/project",
        "source_commit": package.source["commit"], "release_version": package.release_version,
        "groups": [{"platform": group.platform, "module": group.module, "input_id": group.input_id,
                    "artifact": "ghcr.io/example/project-assets@" + digest}],
        "artifacts": [
            {"name": "runtime.json", "kind": "package-description", "sha256": package.description_digest,
             "size_bytes": len(package.canonical_bytes())},
            {"name": "runtime.tar.gz", "kind": "runtime-package", "sha256": "e" * 64, "size_bytes": 1,
             "description_sha256": package.description_digest, "platform": dict(package.platform),
             "modules": list(package.modules)},
        ],
    }
    return package, group, members, index, "blobs/sha256/" + hashlib.sha256(layer).hexdigest()


def _dataset_source(tmp_path: Path) -> tuple[Path, Path, dict[str, Any]]:
    """准备无业务引用的小型资料摘录及其原附件，返回仓库、实际根和外部清单。"""
    repository, source = tmp_path / "repository", tmp_path / "originals"
    _write(repository, "scripts/assets/catalog.toml", (
        b'[platforms."linux/amd64"]\n[platforms."windows/amd64"]\n'
        b'[modules."datasets/sample"]\nkind="dataset"\ndataset="sample"\n'
    ))
    rows = []
    for name, payload in (
        ("objects/sample/excerpt.pdf", b"public excerpt"),
        ("objects/sample/authored-map.json", b'{"original_page":2}'),
        ("objects/sample/rights.json", b'{"status":"prepared","attribution":"Public publisher"}'),
        ("licenses/notice.txt", b"Keep publisher attribution"),
    ):
        _write(source, name, payload)
        if os.name == "posix":
            (source / name).chmod(0o644)
        rows.append({"path": name, "sha256": hashlib.sha256(payload).hexdigest(),
                     "size": len(payload), "executable": False})
    return repository, source, {
        "schema": "lyraflockPreparedDatasetSnapshot/v1", "dataset": "sample", "state": "prepared",
        "source_inventory_sha256": hashlib.sha256(b"original inventory").hexdigest(),
        "business_adoption_asserted": False, "evaluation_qualification_asserted": False,
        "files": rows,
        "objects": [{
            "asset_id": "sample", "content_family": "PublicReport", "format": "pdf",
            "frozen_split": "development", "excerpt": "objects/sample/excerpt.pdf",
            "coordinate_map": "objects/sample/authored-map.json", "rights_attachment": "objects/sample/rights.json",
            "rights_preparation_status": "prepared", "upstream_url": "https://example.test/public.pdf",
            "upstream_sha256": hashlib.sha256(b"upstream report").hexdigest(),
        }],
    }


def _lock_dataset_source(repository: Path, source: Path, manifest: dict[str, Any]) -> AssetGroup:
    """将本用例资料清单的原字节摘要写入供应链片段，返回正式只读规划的组。"""
    raw = json.dumps(manifest).encode()
    _write(source, "dataset-manifest.json", raw)
    _write(repository, "release/supply-chain.lock.json", json.dumps({
        "dataset_snapshots": {"sample": {"manifest_sha256": hashlib.sha256(raw).hexdigest()}},
    }).encode())
    return planning.plan_groups(repository, platform="linux/amd64", modules=["datasets/sample"])[0]
