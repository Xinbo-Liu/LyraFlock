"""从已锁定 Restic OCI 离线导出项目任务所需的最小 ELF 文件闭包。"""

from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import tarfile
from pathlib import Path, PurePosixPath

from agent_contracts.deployment.oci import (
    LinuxAmd64OciLockV1,
    verify_oci_index_v1,
    verify_oci_manifest_v1,
)
from scripts.knowledge_base.import_worker_image_build_inputs import LockedRuntimeToolsV1


class RuntimeToolsInputError(RuntimeError):
    """离线 OCI 缺失、损坏、平台或固定文件闭包不符。"""


def read_runtime_tool_files_v1(root: Path, locked: LockedRuntimeToolsV1) -> dict[str, bytes]:
    """按完整 OCI 身份读取固定文件；无下载、安装、执行或向任意路径解包。

    参数:
        root（Path）表示已准备的 component-oci 目录。
        locked（LockedRuntimeToolsV1）表示候选唯一组件身份和所需文件映射。

    返回:
        dict[str, bytes]: 以镜像内工具相对路径为键的独立文件内容。
    """

    component_root = root / locked.component_id
    lock = LinuxAmd64OciLockV1(locked.oci_index_digest, locked.manifest_digest)
    index = _read(component_root / "index.json", lock.oci_index_digest, maximum=4 * 1024 * 1024)
    size = verify_oci_index_v1(lock, index)
    manifest_raw = _blob(component_root, lock.linux_amd64_manifest_digest, size)
    verify_oci_manifest_v1(lock, manifest_raw)
    manifest = json.loads(manifest_raw)
    config = json.loads(_blob(component_root, manifest["config"]["digest"], manifest["config"]["size"]))
    if config.get("os") != "linux" or config.get("architecture") != "amd64":
        raise RuntimeToolsInputError("runtime_tools_platform_mismatch")
    wanted = {source for source, _target in locked.files}
    selected: dict[str, bytes] = {}
    try:
        for layer in manifest["layers"]:
            raw = _blob(component_root, layer["digest"], layer["size"])
            with tarfile.open(fileobj=io.BytesIO(raw), mode="r:*") as archive:
                seen: set[str] = set()
                layer_files: dict[str, bytes] = {}
                for member in archive:
                    name = member.name.removeprefix("./")
                    path = PurePosixPath(name)
                    if path.name.startswith(".wh."):
                        parent = path.parent
                        deleted = parent / path.name.removeprefix(".wh.")
                        for source in tuple(selected):
                            source_path = PurePosixPath(source)
                            if (path.name == ".wh..wh..opq" and source_path.is_relative_to(parent)) or (
                                source_path == deleted or source_path.is_relative_to(deleted)
                            ):
                                del selected[source]
                    elif name in wanted:
                        if name in seen or not member.isfile() or not 0 < member.size <= 64 * 1024 * 1024:
                            raise RuntimeToolsInputError("runtime_tools_file_identity_invalid")
                        seen.add(name)
                        stream = archive.extractfile(member)
                        if stream is None:
                            raise RuntimeToolsInputError("runtime_tools_file_identity_invalid")
                        with stream:
                            payload = stream.read(member.size + 1)
                        if len(payload) != member.size:
                            raise RuntimeToolsInputError("runtime_tools_file_truncated")
                        layer_files[name] = payload
                selected.update(layer_files)
    except (tarfile.TarError, EOFError, OSError) as error:
        raise RuntimeToolsInputError("runtime_tools_archive_corrupt") from error
    missing = wanted - selected.keys()
    if missing:
        raise RuntimeToolsInputError("runtime_tools_file_missing:" + ",".join(sorted(missing)))
    for payload in selected.values():
        if payload[:6] != b"\x7fELF\x02\x01" or payload[18:20] != b"\x3e\x00":
            raise RuntimeToolsInputError("runtime_tools_elf_platform_mismatch")
    return {target: selected[source] for source, target in locked.files}


def _blob(root: Path, digest: str, expected_size: int) -> bytes:
    """只接受已经由 OCI 验证器收窄的描述符，并复核完整 blob 大小和摘要。"""

    if type(expected_size) is not int or not 0 < expected_size <= 128 * 1024 * 1024:
        raise RuntimeToolsInputError("runtime_tools_blob_size_invalid")
    raw = _read(root / "blobs" / "sha256" / digest.removeprefix("sha256:"), digest, maximum=expected_size)
    if len(raw) != expected_size:
        raise RuntimeToolsInputError("runtime_tools_blob_size_mismatch")
    return raw


def _read(path: Path, digest: str, *, maximum: int) -> bytes:
    """固定 FD 读取无符号链接普通文件，损坏不解释为普通未命中。"""

    try:
        descriptor = os.open(
            path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0),
        )
    except FileNotFoundError as error:
        raise RuntimeToolsInputError(f"runtime_tools_asset_missing:{path.name}") from error
    except OSError as error:
        raise RuntimeToolsInputError("runtime_tools_asset_unavailable") from error
    try:
        before = os.fstat(descriptor)
        if (
            not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= maximum
            or path.is_symlink() or not os.path.samestat(before, path.stat(follow_symlinks=False))
        ):
            raise RuntimeToolsInputError("runtime_tools_asset_identity_invalid")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            raw = stream.read(maximum + 1)
        after = os.fstat(descriptor)
        if (
            len(raw) != before.st_size
            or (before.st_size, before.st_mtime_ns, before.st_ctime_ns)
            != (after.st_size, after.st_mtime_ns, after.st_ctime_ns)
            or not os.path.samestat(after, path.stat(follow_symlinks=False))
        ):
            raise RuntimeToolsInputError("runtime_tools_asset_changed")
        if "sha256:" + hashlib.sha256(raw).hexdigest() != digest:
            raise RuntimeToolsInputError("runtime_tools_asset_digest_mismatch")
        return raw
    finally:
        os.close(descriptor)
