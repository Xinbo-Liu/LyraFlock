"""以标准库读取构建 manifest 选定的 wheel，核验制品成员、身份与安装字节。"""

from __future__ import annotations

import base64
import csv
import hashlib
import importlib.metadata
import importlib.util
import io
import json
import re
import zipfile
import zlib
from collections.abc import Mapping
from dataclasses import dataclass
from email.parser import BytesParser
from functools import lru_cache
from pathlib import Path, PurePosixPath
from types import MappingProxyType

from scripts.common.stable_file_input import StableFileReader, consume_stable_regular_file

_MAX_WHEEL_BYTES = 64 * 1024 * 1024
_MAX_MEMBER_BYTES = 16 * 1024 * 1024
_MAX_EXPANDED_BYTES = 128 * 1024 * 1024

# ZIP_LZMA 是标准库的可选能力；普通 wheel 不应因此要求解释器具备 _lzma。
try:
    from lzma import LZMAError
except ImportError:
    _LZMA_READ_ERRORS: tuple[type[Exception], ...] = ()
else:
    _LZMA_READ_ERRORS = (LZMAError,)
_ARCHIVE_READ_ERRORS: tuple[type[Exception], ...] = (
    RuntimeError, OSError, EOFError, zlib.error, UnicodeError, *_LZMA_READ_ERRORS,
)


class CandidateWheelError(ValueError):
    """选定制品、构建身份或安装文件不一致，或无法完成核验。"""


def read_stable_bytes(path: Path, *, maximum: int = _MAX_MEMBER_BYTES, allow_empty: bool = False) -> bytes:
    """复用文件基础设施读取完整、有界且无换绑的输入。"""
    return consume_stable_regular_file(
        path, max_bytes=maximum, allow_empty=allow_empty, consumer=StableFileReader.read_all,
    )


def _object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """拒绝重复键，防止 manifest 在不同消费者间产生歧义。"""
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise CandidateWheelError("candidate_duplicate_key")
        result[key] = value
    return result


def read_candidate_object(path: Path) -> dict[str, object]:
    """标准库 bootstrap 使用的严格 JSON 对象读取入口。"""
    return decode_candidate_object(read_stable_bytes(path))


def decode_candidate_object(raw: bytes) -> dict[str, object]:
    """解释一次已取得的原始对象字节，不重新打开文件。"""
    value = json.loads(raw, object_pairs_hook=_object,
                       parse_constant=lambda _value: _reject_json_constant())
    if not isinstance(value, dict):
        raise CandidateWheelError("candidate_object_required")
    return value


def _reject_json_constant() -> None:
    raise CandidateWheelError("candidate_json_constant_invalid")


def _sha256(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _relative(value: object) -> str:
    """要求规范 POSIX 相对路径；wheel 和 manifest 不得选择父目录或动态路径。"""
    if not isinstance(value, str):
        raise CandidateWheelError("candidate_path_invalid")
    path = PurePosixPath(value)
    if (not path.parts or path.is_absolute() or path.as_posix() != value
            or any(part in {"", ".", ".."} for part in path.parts)
            or any(character in value for character in "\\\x00\r\n")):
        raise CandidateWheelError("candidate_path_invalid")
    return value


@dataclass(frozen=True, slots=True)
class CandidateWheel:
    """一份稳定 wheel 快照，供安装核验和自包含宿主制品共用。"""

    path: Path
    content: bytes
    members: Mapping[str, bytes]
    distribution_name: str
    version: str
    context_root: Path
    manifest_path: Path
    manifest_digest: str
    source_commit: str
    context_inventory: Mapping[str, str]
    candidate_lock_digest: str
    version_manifest_digest: str
    build_tool_identity_digest: str
    locked_requirements_digest: str

    def read_member(self, name: str) -> bytes:
        """从已冻结快照读取成员，不回退检出源码或已安装包。"""
        try:
            return self.members[name]
        except KeyError as error:
            raise CandidateWheelError("candidate_wheel_member_missing:" + name) from error

    def verify_context_file(self, relative: str) -> bytes:
        """仅核验本次消费的既有 manifest 成员，避免重复扫描完整构建目录。"""
        name = _relative(relative)
        raw = read_stable_bytes(self.context_root / name, maximum=_MAX_WHEEL_BYTES)
        if self.context_inventory.get(name) != _sha256(raw):
            raise CandidateWheelError("candidate_context_member_mismatch")
        return raw


def read_candidate_wheel(context_root: Path, *, manifest_path: Path | None = None) -> CandidateWheel:
    """核对现有 manifest、唯一 wheel inventory 与 wheel RECORD，形成不可变成员快照。"""
    if not context_root.is_absolute() or context_root.resolve() != context_root:
        raise CandidateWheelError("candidate_context_root_invalid")
    manifest_file = manifest_path or context_root.parent / "build-input-manifest.json"
    manifest_raw = read_stable_bytes(manifest_file)
    manifest = decode_candidate_object(manifest_raw)
    body = {key: value for key, value in manifest.items() if key != "record_digest"}
    canonical = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    if (type(manifest.get("schema_version")) is not int or manifest["schema_version"] != 1
            or manifest.get("record_digest") != _sha256(canonical)):
        raise CandidateWheelError("candidate_manifest_identity_invalid")
    source_commit = manifest.get("source_commit")
    if not isinstance(source_commit, str) or re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", source_commit) is None:
        raise CandidateWheelError("candidate_source_commit_invalid")
    rows = manifest.get("context_file_inventory")
    if not isinstance(rows, list) or not rows:
        raise CandidateWheelError("candidate_context_inventory_invalid")
    inventory: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"path", "sha256"}:
            raise CandidateWheelError("candidate_context_inventory_invalid")
        name, digest = _relative(row["path"]), row["sha256"]
        if name in inventory or not isinstance(digest, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", digest) is None:
            raise CandidateWheelError("candidate_context_inventory_invalid")
        inventory[name] = digest
    inventory_name = "build-inputs/project-runtime-wheel-inventory.json"
    wheel_inventory_raw = read_stable_bytes(context_root / inventory_name)
    if inventory.get(inventory_name) != _sha256(wheel_inventory_raw):
        raise CandidateWheelError("candidate_wheel_inventory_mismatch")
    wheel_inventory = json.loads(wheel_inventory_raw, object_pairs_hook=_object)
    if (not isinstance(wheel_inventory, dict) or set(wheel_inventory) != {"schema_version", "wheel_count", "wheels"}
            or type(wheel_inventory["schema_version"]) is not int or wheel_inventory["schema_version"] != 1
            or type(wheel_inventory["wheel_count"]) is not int or wheel_inventory["wheel_count"] != 1
            or not isinstance(wheel_inventory["wheels"], list) or len(wheel_inventory["wheels"]) != 1):
        raise CandidateWheelError("candidate_wheel_inventory_invalid")
    row = wheel_inventory["wheels"][0]
    if not isinstance(row, dict) or set(row) != {"filename", "sha256"}:
        raise CandidateWheelError("candidate_wheel_inventory_invalid")
    filename = _relative(row["filename"])
    if "/" in filename or not filename.startswith("lyraflock-") or not filename.endswith(".whl"):
        raise CandidateWheelError("candidate_wheel_filename_invalid")
    wheel_relative = "build-inputs/project-runtime-wheel/" + filename
    wheel_path = context_root / wheel_relative
    raw = read_stable_bytes(wheel_path, maximum=_MAX_WHEEL_BYTES)
    wheel_sha256 = hashlib.sha256(raw).hexdigest()
    if (row["sha256"] != wheel_sha256
            or inventory.get(wheel_relative) != "sha256:" + wheel_sha256
            or manifest.get("project_runtime_wheel_sha256") != "sha256:" + wheel_sha256):
        raise CandidateWheelError("candidate_wheel_digest_mismatch")
    members, name, version = _decode_wheel(raw)
    identities: list[str] = []
    for key in ("candidate_lock_digest", "version_manifest_digest", "project_build_tool_identity_digest",
                "project_locked_requirements_sha256"):
        value = manifest.get(key)
        if not isinstance(value, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", value) is None:
            raise CandidateWheelError("candidate_manifest_identity_invalid")
        identities.append(value)
    return CandidateWheel(wheel_path, raw, members, name, version, context_root,
                          manifest_file, _sha256(manifest_raw), source_commit, MappingProxyType(inventory), *identities)


def _decode_wheel(raw: bytes) -> tuple[Mapping[str, bytes], str, str]:
    """仅按完整原始字节及当前解包限额复用不可变成员，不缓存路径、manifest 或文件信任。"""
    return _decode_wheel_bytes(raw, _MAX_MEMBER_BYTES, _MAX_EXPANDED_BYTES)


@lru_cache(maxsize=1)
def _decode_wheel_bytes(
    raw: bytes, maximum_member_bytes: int, maximum_expanded_bytes: int,
) -> tuple[Mapping[str, bytes], str, str]:
    """逐项核验路径、膨胀限额和 RECORD，最多保留一份成功的只读解包；失败不进入缓存。"""
    members: dict[str, bytes] = {}
    entries: set[str] = set()
    expanded = 0
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            for entry in archive.infolist():
                directory = entry.is_dir()
                name = _relative(entry.filename[:-1] if directory else entry.filename)
                expanded += entry.file_size
                if (name in entries or directory and entry.file_size != 0 or entry.file_size > maximum_member_bytes
                        or expanded > maximum_expanded_bytes or entry.external_attr >> 16 & 0o170000 == 0o120000):
                    raise CandidateWheelError("candidate_wheel_member_invalid")
                entries.add(name)
                try:
                    payload = archive.read(entry)
                except _ARCHIVE_READ_ERRORS as error:
                    raise CandidateWheelError("candidate_wheel_archive_invalid") from error
                if directory:
                    # 构建器可显式登记空目录；安装字节与 RECORD 闭集只由普通文件组成。
                    if payload:
                        raise CandidateWheelError("candidate_wheel_member_invalid")
                    continue
                members[name] = payload
    except (zipfile.BadZipFile, UnicodeError) as error:
        raise CandidateWheelError("candidate_wheel_archive_invalid") from error
    for name in entries:
        parents = name.split("/")[:-1]
        if any("/".join(parents[:index]) in members for index in range(1, len(parents) + 1)):
            raise CandidateWheelError("candidate_wheel_member_invalid")
    roots = {name.split("/", 1)[0] for name in members if name.split("/", 1)[0].endswith(".dist-info")}
    if len(roots) != 1:
        raise CandidateWheelError("candidate_wheel_metadata_invalid")
    metadata_root = roots.pop()
    try:
        record_name = metadata_root + "/RECORD"
        record_rows = list(csv.reader(io.StringIO(members[record_name].decode("utf-8"))))
        metadata = BytesParser().parsebytes(members[metadata_root + "/METADATA"])
    except (KeyError, UnicodeError, csv.Error) as error:
        raise CandidateWheelError("candidate_wheel_metadata_invalid") from error
    seen: set[str] = set()
    for row in record_rows:
        if len(row) != 3 or row[0] in seen or row[0] not in members:
            raise CandidateWheelError("candidate_wheel_record_invalid")
        seen.add(row[0])
        if row[0] == record_name:
            if row[1:] != ["", ""]:
                raise CandidateWheelError("candidate_wheel_record_invalid")
            continue
        payload = members[row[0]]
        digest = base64.urlsafe_b64encode(hashlib.sha256(payload).digest()).rstrip(b"=").decode("ascii")
        if row[1] != "sha256=" + digest or row[2] != str(len(payload)):
            raise CandidateWheelError("candidate_wheel_record_mismatch")
    distribution_name, version = metadata.get("Name"), metadata.get("Version")
    if (seen != set(members) or distribution_name != "lyraflock"
            or not isinstance(version, str) or not version):
        raise CandidateWheelError("candidate_wheel_metadata_invalid")
    return MappingProxyType(members), distribution_name, version


def verify_installed_candidate(wheel: CandidateWheel) -> None:
    """在安装后的新进程中比较选定 wheel 与实际 distribution；不用于请求处理。"""
    distribution = importlib.metadata.distribution(wheel.distribution_name)
    if distribution.version != wheel.version:
        raise CandidateWheelError("candidate_installed_version_mismatch")
    roots = {name.partition("/")[0] for name in wheel.members if name.count("/") == 1 and name.endswith("/__init__.py")}
    for root in roots:
        spec = importlib.util.find_spec(root)
        expected_origin = distribution.locate_file(root + "/__init__.py")
        if not isinstance(expected_origin, Path):
            raise CandidateWheelError("candidate_installed_path_invalid")
        if spec is None or spec.origin is None or Path(spec.origin) != expected_origin:
            raise CandidateWheelError("candidate_import_origin_mismatch:" + root)
    for name, expected in wheel.members.items():
        if name.endswith(".dist-info/RECORD"):
            continue
        actual_path = distribution.locate_file(name)
        if not isinstance(actual_path, Path):
            raise CandidateWheelError("candidate_installed_path_invalid")
        if read_stable_bytes(actual_path, allow_empty=True) != expected:
            raise CandidateWheelError("candidate_installed_member_mismatch:" + name)
    # RECORD 的安装后内容由安装器生成，另核对其自洽与正式包闭集。
    from app.filesystem.runtime_source_verifier import verify_installed_project_distribution

    verify_installed_project_distribution()
