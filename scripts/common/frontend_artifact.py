"""核验工作台独立构建的静态文件闭包；安装过程不调用 npm。"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

from scripts.common.candidate_wheel import read_stable_bytes
from scripts.common.file_identity import is_filesystem_link_or_reparse_point

_MANIFEST_NAME = "frontend-build-manifest.json"
_MAX_MANIFEST_BYTES = 1_048_576
_MAX_MEMBER_BYTES = 16 * 1024 * 1024
_MAX_TOTAL_BYTES = 64 * 1024 * 1024


class FrontendArtifactError(ValueError):
    """静态前端制品未绑定当前干净源码，或闭包完整性无法证明。"""


@dataclass(frozen=True, slots=True)
class FrontendBuildArtifact:
    """经过稳定读取的静态文件集合；调用者可复用同一字节快照执行预检和发布。"""

    source_commit: str
    artifact_digest: str
    manifest_bytes: bytes
    files: Mapping[str, bytes]


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """拒绝重复键，防止不同 JSON 消费者解释出不同的文件闭包。"""
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise FrontendArtifactError("candidate_frontend_manifest_invalid")
        result[key] = value
    return result


def _canonical(value: object) -> bytes:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                          allow_nan=False).encode("utf-8")
    except (TypeError, ValueError) as error:
        raise FrontendArtifactError("candidate_frontend_manifest_invalid") from error


def _allowed_member(value: object) -> str:
    if not isinstance(value, str):
        raise FrontendArtifactError("candidate_frontend_member_invalid")
    parts = value.split("/")
    if (not value or "\\" in value or value.startswith("/") or any(
            part in {"", ".", ".."} for part in parts
    ) or value != "/".join(parts) or not (value == "index.html" or value.startswith("assets/"))):
        raise FrontendArtifactError("candidate_frontend_member_invalid")
    return value


def _inventory(
    root: Path, *, files_directory: Path, ignore_root_manifest: bool,
) -> dict[str, Path]:
    """仅接受 index.html、assets 下的普通文件和真实目录，下钻前拒绝链接、重解析点及跨文件系统。"""
    try:
        root_info = root.lstat()
        files_info = files_directory.lstat()
    except OSError as error:
        raise FrontendArtifactError("candidate_frontend_artifact_unavailable") from error
    if (not stat.S_ISDIR(root_info.st_mode) or is_filesystem_link_or_reparse_point(root, metadata=root_info)
            or not stat.S_ISDIR(files_info.st_mode)
            or is_filesystem_link_or_reparse_point(files_directory, metadata=files_info)
            or files_directory.resolve() != files_directory or root.resolve() != root):
        raise FrontendArtifactError("candidate_frontend_artifact_invalid")
    root_device = files_info.st_dev
    found: dict[str, Path] = {}
    directories: list[Path] = [files_directory]
    while directories:
        directory = directories.pop()
        try:
            children = sorted(directory.iterdir(), key=lambda path: path.name)
        except OSError as error:
            raise FrontendArtifactError("candidate_frontend_artifact_unavailable") from error
        for path in children:
            try:
                # Path.lstat 在 Windows 返回完整文件系统身份；DirEntry.stat 可能省略 st_dev。
                info = path.lstat()
            except OSError as error:
                raise FrontendArtifactError("candidate_frontend_artifact_unavailable") from error
            if is_filesystem_link_or_reparse_point(path, metadata=info) or info.st_dev != root_device:
                raise FrontendArtifactError("candidate_frontend_member_invalid")
            if stat.S_ISDIR(info.st_mode):
                relative_directory = path.relative_to(files_directory).as_posix()
                if relative_directory != "assets" and not relative_directory.startswith("assets/"):
                    raise FrontendArtifactError("candidate_frontend_member_invalid")
                directories.append(path)
                continue
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_size < 0 or info.st_size > _MAX_MEMBER_BYTES):
                raise FrontendArtifactError("candidate_frontend_member_invalid")
            relative = path.relative_to(files_directory).as_posix()
            if ignore_root_manifest and relative == _MANIFEST_NAME:
                # 清单自身由独立稳定读取并做规范摘要校验，不属于浏览器静态闭包。
                continue
            name = _allowed_member(relative)
            if name in found:
                raise FrontendArtifactError("candidate_frontend_member_invalid")
            found[name] = path
    # Vite must publish the HTML entry and its asset directory as one exact browser closure.
    if "index.html" not in found or not any(name.startswith("assets/") for name in found):
        raise FrontendArtifactError("candidate_frontend_artifact_incomplete")
    return found


def read_frontend_artifact(
    root: Path,
    *,
    expected_source_commit: str,
    files_subdirectory: str | None = None,
) -> FrontendBuildArtifact:
    """稳定读取 npm build 产生的 manifest 与文件闭包，并绑定选定 wheel 的源码提交。"""
    if not isinstance(root, Path) or not root.is_absolute() or root.resolve() != root:
        raise FrontendArtifactError("candidate_frontend_artifact_invalid")
    files_directory = root if files_subdirectory is None else root / files_subdirectory
    if files_subdirectory not in {None, "site"}:
        raise FrontendArtifactError("candidate_frontend_artifact_invalid")
    manifest_path = root / _MANIFEST_NAME
    try:
        manifest_raw = read_stable_bytes(manifest_path, maximum=_MAX_MANIFEST_BYTES)
        manifest_value = json.loads(manifest_raw, object_pairs_hook=_reject_duplicate_keys)
    except FrontendArtifactError:
        raise
    except (OSError, ValueError) as error:
        raise FrontendArtifactError("candidate_frontend_manifest_invalid") from error
    if not isinstance(manifest_value, dict) or set(manifest_value) != {
        "schema_version", "project", "source_commit", "source_dirty", "files", "artifact_digest",
    }:
        raise FrontendArtifactError("candidate_frontend_manifest_invalid")
    body = {name: value for name, value in manifest_value.items() if name != "artifact_digest"}
    artifact_digest = manifest_value.get("artifact_digest")
    if (manifest_value.get("schema_version") != 1 or type(manifest_value.get("schema_version")) is not int
            or manifest_value.get("project") != "business-workbench"
            or manifest_value.get("source_commit") != expected_source_commit
            or manifest_value.get("source_dirty") is not False
            or not isinstance(artifact_digest, str)
            or artifact_digest != "sha256:" + hashlib.sha256(_canonical(body)).hexdigest()
            or manifest_raw != _canonical(manifest_value)):
        raise FrontendArtifactError("candidate_frontend_candidate_identity_mismatch")
    rows = manifest_value.get("files")
    if not isinstance(rows, list) or not rows:
        raise FrontendArtifactError("candidate_frontend_manifest_invalid")
    expected: dict[str, tuple[int, str]] = {}
    previous = ""
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"path", "size", "sha256"}:
            raise FrontendArtifactError("candidate_frontend_manifest_invalid")
        name = _allowed_member(row.get("path"))
        size, digest = row.get("size"), row.get("sha256")
        if (name <= previous or type(size) is not int or size < 0 or size > _MAX_MEMBER_BYTES
                or not isinstance(digest, str) or len(digest) != 71 or not digest.startswith("sha256:")
                or any(character not in "0123456789abcdef" for character in digest[7:])):
            raise FrontendArtifactError("candidate_frontend_manifest_invalid")
        previous = name
        expected[name] = size, digest
    if sum(size for size, _digest in expected.values()) > _MAX_TOTAL_BYTES:
        raise FrontendArtifactError("candidate_frontend_artifact_too_large")
    actual = _inventory(
        root, files_directory=files_directory, ignore_root_manifest=files_subdirectory is None,
    )
    if set(actual) != set(expected):
        raise FrontendArtifactError("candidate_frontend_inventory_mismatch")
    if read_stable_bytes(manifest_path, maximum=_MAX_MANIFEST_BYTES) != manifest_raw:
        raise FrontendArtifactError("candidate_frontend_manifest_changed")
    contents: dict[str, bytes] = {}
    for name, path in actual.items():
        raw = read_stable_bytes(path, maximum=_MAX_MEMBER_BYTES, allow_empty=True)
        size, digest = expected[name]
        if len(raw) != size or "sha256:" + hashlib.sha256(raw).hexdigest() != digest:
            raise FrontendArtifactError("candidate_frontend_file_digest_mismatch")
        contents[name] = raw
    return FrontendBuildArtifact(
        expected_source_commit, artifact_digest, manifest_raw, MappingProxyType(contents),
    )


def materialize_frontend_artifact(
    artifact: FrontendBuildArtifact, destination: Path, *, files_subdirectory: str | None = None,
) -> None:
    """把已冻结闭包写入一次性 root 私有目录，供同一维护动作的预检和安装复用。"""
    if destination.exists() or destination.is_symlink() or destination.resolve() != destination:
        raise FrontendArtifactError("candidate_frontend_snapshot_target_invalid")
    destination.mkdir(mode=0o700)
    if files_subdirectory not in {None, "site"}:
        raise FrontendArtifactError("candidate_frontend_snapshot_target_invalid")
    files_root = destination if files_subdirectory is None else destination / files_subdirectory
    if files_root != destination:
        files_root.mkdir(mode=0o700)
    for name, raw in artifact.files.items():
        path = files_root.joinpath(*name.split("/"))
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(path, 0o644)
    manifest = destination / _MANIFEST_NAME
    descriptor = os.open(manifest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(artifact.manifest_bytes)
        stream.flush()
        os.fsync(stream.fileno())
    os.chmod(manifest, 0o644)


__all__ = (
    "FrontendArtifactError", "FrontendBuildArtifact", "materialize_frontend_artifact", "read_frontend_artifact",
)
