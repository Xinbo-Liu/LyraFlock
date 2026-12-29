"""离线工具必须由完整 OCI 链证明，缺件和损坏不能触发联网替换。"""

from __future__ import annotations

import hashlib
import io
import json
import socket
import tarfile
from pathlib import Path

import pytest

from scripts.knowledge_base.import_worker_image_build_inputs import LockedRuntimeToolsV1
from scripts.knowledge_base.project_runtime_tools import RuntimeToolsInputError, read_runtime_tool_files_v1


def _oci(root: Path, *, architecture: str = "amd64") -> tuple[LockedRuntimeToolsV1, Path]:
    """用最小真实 OCI 字节闭包构造导出输入，测试不访问外部资产。"""

    component = root / "restic-backup-0.19.1"
    blobs = component / "blobs/sha256"
    blobs.mkdir(parents=True)
    elf = b"\x7fELF\x02\x01" + b"\0" * 12 + b"\x3e\0" + b"test ELF fixture"
    layer = io.BytesIO()
    with tarfile.open(fileobj=layer, mode="w:gz") as archive:
        item = tarfile.TarInfo("usr/bin/restic")
        item.size = len(elf)
        archive.addfile(item, io.BytesIO(elf))

    def blob(raw: bytes, media_type: str) -> dict[str, object]:
        digest = hashlib.sha256(raw).hexdigest()
        (blobs / digest).write_bytes(raw)
        return {"mediaType": f"application/vnd.oci.image.{media_type}", "digest": "sha256:" + digest, "size": len(raw)}

    layer_descriptor = blob(layer.getvalue(), "layer.v1.tar+gzip")
    config = blob(json.dumps({"architecture": architecture, "os": "linux"}).encode(), "config.v1+json")
    manifest = blob(json.dumps({
        "schemaVersion": 2, "config": config, "layers": [layer_descriptor],
    }).encode(), "manifest.v1+json")
    index = json.dumps({"schemaVersion": 2, "manifests": [
        {**manifest, "platform": {"os": "linux", "architecture": "amd64"}},
    ]}).encode()
    (component / "index.json").write_bytes(index)
    return LockedRuntimeToolsV1(
        component.name, "sha256:" + hashlib.sha256(index).hexdigest(), str(manifest["digest"]),
        (("usr/bin/restic", "restic"),),
    ), blobs / str(layer_descriptor["digest"])[7:]


def test_offline_tool_reads_do_not_download_or_modify_assets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """重复读取仍验证当前 OCI 字节，既不联网也不改变离线资产。"""

    def forbid_network(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("offline tools must not connect")

    monkeypatch.setattr(socket, "create_connection", forbid_network)
    lock, _layer = _oci(tmp_path)
    before = {p: p.stat().st_mtime_ns for p in tmp_path.rglob("*") if p.is_file()}
    first = read_runtime_tool_files_v1(tmp_path, lock)
    assert first == read_runtime_tool_files_v1(tmp_path, lock)
    assert set(first) == {"restic"}
    assert before == {p: p.stat().st_mtime_ns for p in before}


@pytest.mark.parametrize("damage", ["missing", "corrupt", "platform"])
def test_tool_asset_failures_remain_distinct(tmp_path: Path, damage: str) -> None:
    """缺失 blob、同长度损坏和错误 config 平台分别失败，资产不被修补。"""

    lock, layer = _oci(tmp_path, architecture="arm64" if damage == "platform" else "amd64")
    if damage == "missing":
        layer.unlink()
    elif damage == "corrupt":
        layer.write_bytes(b"X" * layer.stat().st_size)
    expected = {
        "missing": "runtime_tools_asset_missing",
        "corrupt": "runtime_tools_asset_digest_mismatch",
        "platform": "runtime_tools_platform_mismatch",
    }
    with pytest.raises(RuntimeToolsInputError, match=expected[damage]):
        read_runtime_tool_files_v1(tmp_path, lock)
    assert layer.exists() is (damage != "missing")
