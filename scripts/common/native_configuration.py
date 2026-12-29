"""核验原生工作台的冻结分片，按服务账户发布环境文件、插件声明和模型目录。"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_contracts.deployment.node_identity import local_node_identity
from agent_contracts.deployment.runtime_layout import MODEL_CATALOG_FILENAME, MODEL_GENERATION_FILENAME
from agent_contracts.foundation.strict_json import canonical_json_bytes
from host_filesystem.durability import fsync_directory
from host_filesystem.model_projection import model_projection_generation
from scripts.common.candidate_wheel import CandidateWheelError, decode_candidate_object, read_stable_bytes

NATIVE_INPUT_FILES = ("formal.env", "workbench.json", "plugins.json", "model-capacities.json", "model-catalog.json")
NATIVE_INPUT_SCHEMA = "lyraflockNativeInputs/v1"


@dataclass(frozen=True)
class NativeGeneration:
    environment: bytes
    files: list[tuple[Path, bytes, int, int, int]]
    capacities: dict[str, Any]


def require_native_directory(path: Path, *, create: bool = False) -> None:
    """沿 root 受控的实际目录链验明身份；安装时可逐层创建声明中的父目录。"""
    if not path.is_absolute() or path.resolve() != path:
        raise CandidateWheelError("candidate_native_directory_invalid")
    for parent in reversed((path, *path.parents)):
        try:
            info = parent.lstat()
        except FileNotFoundError:
            if not create:
                raise
            try:
                parent.mkdir(mode=0o755)
            except FileExistsError:
                pass
            else:
                parent.chmod(0o755)
            info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise CandidateWheelError("candidate_native_directory_invalid")


def read_native_generation(generation: Path, configuration: dict[str, Any]) -> NativeGeneration:
    """比对冻结文件、安装实例和本机身份，目标必须属于已选工作台配置根。"""
    if not generation.is_absolute() or generation.resolve() != generation:
        raise CandidateWheelError("candidate_native_generation_invalid")
    require_native_directory(generation)
    manifest_path = generation / "native-inputs.json"
    info = manifest_path.lstat()
    if info.st_uid != 0 or info.st_mode & 0o022:
        raise CandidateWheelError("candidate_native_input_owner_invalid")
    manifest = decode_candidate_object(read_stable_bytes(manifest_path, maximum=32768))
    resources = configuration["application_instance_resources"]
    files = manifest.get("files")
    identity = manifest.get("machine_id")
    if (manifest.get("schema") != NATIVE_INPUT_SCHEMA or manifest.get("instance") != resources["instance_id"]
            or not isinstance(identity, str) or not isinstance(files, dict) or set(files) != set(NATIVE_INPUT_FILES)):
        raise CandidateWheelError("candidate_native_generation_mismatch")
    try:
        local_node_identity((identity,))
    except (ValueError, OSError) as error:
        raise CandidateWheelError("candidate_native_generation_mismatch") from error
    payload = {}
    for name, expected in files.items():
        path = generation / name
        if path.lstat().st_uid != 0 or path.lstat().st_mode & 0o022:
            raise CandidateWheelError("candidate_native_input_owner_invalid")
        raw = read_stable_bytes(path, maximum=2 * 1024 * 1024)
        if hashlib.sha256(raw).hexdigest() != expected:
            raise CandidateWheelError("candidate_native_projection_changed")
        payload[name] = raw
    if json.loads(payload["workbench.json"]) != configuration or json.loads(payload["model-catalog.json"]).get(
        "configuration_digest"
    ) != manifest.get("configuration_digest"):
        raise CandidateWheelError("candidate_native_snapshot_changed")
    root = Path(resources["config_root"])
    env = Path(configuration["formal_environment_file"])
    plugin_rows = [line.split("=", 1)[1] for line in payload["formal.env"].decode().splitlines()
                   if line.startswith("LYRAFLOCK_AI_PLUGIN_CONFIGURATION_FILE=")]
    products = [(env, payload["formal.env"], 0o600, 0, 0)]
    if plugin_rows and plugin_rows != [""]:
        plugin = Path(plugin_rows[0])
        if len(plugin_rows) != 1 or not plugin.name:
            raise CandidateWheelError("candidate_native_plugin_path_invalid")
        try:
            configuration_digest = manifest["configuration_digest"]
            if not isinstance(configuration_digest, str):
                raise ValueError("candidate_native_configuration_digest_invalid")
            selected = model_projection_generation(payload[MODEL_CATALOG_FILENAME], configuration_digest)
        except (ValueError, KeyError) as error:
            raise CandidateWheelError("candidate_native_snapshot_changed") from error
        products.extend([(plugin, payload["plugins.json"], 0o400, resources["backend_uid"], resources["backend_gid"]),
                         (plugin.with_name(MODEL_CATALOG_FILENAME), payload[MODEL_CATALOG_FILENAME], 0o444, 0, 0),
                         (plugin.with_name(MODEL_GENERATION_FILENAME), canonical_json_bytes(selected) + b"\n",
                          0o444, 0, 0)])
    elif json.loads(payload["plugins.json"])["plugins"] or json.loads(payload["model-catalog.json"])["services"]:
        raise CandidateWheelError("candidate_native_plugin_directory_required")
    if len({p for p, *_ in products}) != len(products) or any(
            not p.is_absolute() or p.resolve() != p or not p.is_relative_to(root) or p == root for p, *_ in products):
        raise CandidateWheelError("candidate_native_projection_path_invalid")
    return NativeGeneration(payload["formal.env"], products, decode_candidate_object(payload["model-capacities.json"]))


def install_native_products(products: list[tuple[Path, bytes, int, int, int]]) -> None:
    """仅发布新实例的配置投影，任何不同的既有文件都不得替换。"""
    missing = []
    for target, raw, mode, uid, gid in products:
        require_native_directory(target.parent, create=True)
        if target.exists() or target.is_symlink():
            info = target.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != uid or info.st_mode & 0o022:
                raise CandidateWheelError("candidate_native_existing_projection_invalid")
            if (info.st_gid == gid and stat.S_IMODE(info.st_mode) == mode
                    and read_stable_bytes(target, maximum=2 * 1024 * 1024) == raw):
                fsync_directory(target.parent)
                continue
            raise CandidateWheelError("candidate_native_existing_projection_invalid")
        missing.append((target, raw, mode, uid, gid))
    for target, raw, mode, uid, gid in missing:
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
            pending = Path(stream.name)
            try:
                stream.write(raw)
                stream.flush()
                os.fchown(stream.fileno(), uid, gid)
                os.fchmod(stream.fileno(), mode)
                os.fsync(stream.fileno())
                # 同文件系统原子发布。名称在检查后被其他进程占用时保留对方的文件。
                os.link(pending, target, follow_symlinks=False)
            finally:
                pending.unlink(missing_ok=True)
        fsync_directory(target.parent)
