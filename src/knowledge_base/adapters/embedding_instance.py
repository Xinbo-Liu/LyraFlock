"""在受信任的部署边界选取嵌入实例，保留发布候选的网络、隔离和分段策略。"""

from __future__ import annotations

import copy
import os
import re
from collections.abc import Mapping
from functools import cache
from hashlib import file_digest, sha256
from pathlib import Path
from typing import TYPE_CHECKING, Any

from agent_contracts.deployment.runtime_layout import (
    KNOWLEDGE_CANDIDATE_LOCK_PATH,
    KNOWLEDGE_EMBEDDING_INSTANCE_PATH,
    KNOWLEDGE_MODEL_ROOT_PATH,
)
from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.knowledge.primitives import KnowledgeContractError
from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1
from knowledge_base.adapters.embedding_profile import EmbeddingProfileV1, packaged_embedding_profile_v1
from knowledge_base.adapters.query.tokenizer_runtime_binding import tokenizer_binding_from_candidate_v1

if TYPE_CHECKING:
    from knowledge_base.adapters.execution.deployment_paths import DeploymentPathsV1

INSTANCE_FILE = Path(KNOWLEDGE_EMBEDDING_INSTANCE_PATH)
_RUNTIME = frozenset({"component", "protocol", "executable_sha256", "dtype", "pooling", "max_batch_requests"})
_MODEL = frozenset({
    "component", "repository", "revision", "tokenizer_layout", "files", "dimension", "distance",
    "document_instruction", "query_instruction", "document_max_tokens", "query_max_tokens",
})
_FILE_ROLES = {
    "config.json": "model_architecture_config", "model.safetensors": "embedding_weights",
    "tokenizer_config.json": "tokenizer_runtime_config", "tokenizer.json": "tokenizer_graph",
    "vocab.json": "tokenizer_vocabulary", "vocab.txt": "tokenizer_vocabulary", "merges.txt": "tokenizer_merge_ranks",
    "1_Pooling/config.json": "pooling_config", "special_tokens_map.json": "special_tokens_map",
    "config_sentence_transformers.json": "sentence_transformers_config",
    "generation_config.json": "transformers_loader_config",
    "sentence_bert_config.json": "sentence_transformers_limits", "modules.json": "sentence_transformers_module_graph",
}


def _digest(value: object) -> str:
    """文件与运行程序必须使用完整 SHA-256。"""
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value):
        raise KnowledgeContractError("embedding_artifact_digest_invalid")
    return value


def _name(value: object) -> str:
    """组件名只能是单段规范标识。"""
    if not isinstance(value, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,126}", value):
        raise KnowledgeContractError("embedding_component_name_invalid")
    return value


def _model_files(model: dict[str, Any]) -> dict[str, dict[str, str]]:
    """仅接收已支持的本地分词器和安全张量文件，拒绝路径、脚本和动态加载。"""
    layout, entries = model["tokenizer_layout"], model["files"]
    if (layout not in ("BPE", "WordPiece") or not isinstance(entries, dict)
            or not set(entries) <= _FILE_ROLES.keys()
            or not {"model.safetensors", "config.json", "tokenizer_config.json", "tokenizer.json",
                    "sentence_bert_config.json"}.issubset(entries)
            or set(entries).intersection({"merges.txt", "vocab.json", "vocab.txt"})
            != ({"merges.txt", "vocab.json"} if layout == "BPE" else {"vocab.txt"})):
        raise KnowledgeContractError("embedding_instance_model_files_invalid")
    result = {}
    for filename, digest in entries.items():
        component = _name(model["component"])
        key = component + "--" + filename.replace("/", "-").replace(".", "-").lower()
        result[key] = {
            "component_id": component, "model_file_id": key, "sha256": _digest(digest),
            "repository_path": filename, "mount_path": component + "/" + filename,
            "repository": model["repository"], "revision": model["revision"], "purpose_code": _FILE_ROLES[filename],
        }
    return result


def _select_model(document: dict[str, Any], previous: EmbeddingProfileV1, model: dict[str, Any]) -> str:
    """在副本中建立本地模型与分词器、工作进程、只读卷和稠密索引的一致绑定。"""
    component = _name(model["component"])
    repository, revision = model["repository"], model["revision"]
    if (not isinstance(repository, str) or not re.fullmatch(r"[\w][\w.-]{0,126}/[\w][\w.-]{0,126}", repository)
            or not isinstance(revision, str) or not re.fullmatch("[0-9a-f]{40}", revision)):
        raise KnowledgeContractError("embedding_instance_model_identity_invalid")
    components = document["components"]
    spec = components.pop(previous.model_component)
    if component in components or component == previous.runtime_component:
        raise KnowledgeContractError("embedding_instance_component_conflict")
    components[component] = spec
    spec["failure_code"] = "component_identity_mismatch:" + component
    spec["artifact"] = {"kind": "huggingface_model", "repository": repository, "revision": revision}
    spec["fixed_parameters"] = {k: model[k] for k in (
        "dimension", "tokenizer_layout", "query_instruction", "document_instruction", "query_max_tokens",
        "document_max_tokens",
    )}
    locked = {key: entry for key, entry in document["model_files"].items()
              if entry["component_id"] != previous.model_component}
    selected = _model_files(model)
    if locked.keys() & selected.keys():
        raise KnowledgeContractError("embedding_instance_component_conflict")
    document["model_files"] = locked | selected
    policies = document["fixed_policies"]
    policies["chunking"]["tokenizer_component_id"] = component
    dense = policies["retrieval"]["qdrant"]["dense_vector"]
    dense.update(dimension=model["dimension"], distance=model["distance"])
    services = policies["deployment"]["services"]
    mount = services["kb-tei"]["mounts"][0]
    mount.update(host_source=str(KNOWLEDGE_MODEL_ROOT_PATH / component / revision),
                 container_target="/data/" + component)
    for item in services["kb-import-build-worker"]["mounts"]:
        if item.get("mount_code") == "embedding_tokenizer_model":
            item.update(mount)
    return component


def _bind_runtime(document: dict[str, Any], previous: EmbeddingProfileV1, component: str,
                  runtime: dict[str, Any]) -> None:
    """推理进程只接收协议允许的值，网络、截断和归一化约束不开放配置。"""
    components = document["components"]
    key = _name(runtime["component"])
    dtype, pooling, batch = runtime["dtype"], runtime["pooling"], runtime["max_batch_requests"]
    serving = components.pop(previous.runtime_component)
    params = serving["fixed_parameters"]
    if (key in components or runtime["protocol"] != "tei_internal_http_v1"
            or dtype not in ("float16", "float32") or pooling not in ("last-token", "cls", "mean")
            or type(batch) is not int or not 1 <= batch <= params["max_batch_requests"]):
        raise KnowledgeContractError("embedding_instance_runtime_invalid")
    components[key] = serving
    serving["failure_code"] = "component_identity_mismatch:" + key
    serving["artifact"] = {"kind": "local_executable", "sha256": _digest(runtime["executable_sha256"])}
    model = components[component]
    model["enabled_feature_codes"] = [pooling.replace("-", "_") + "_pooling", dtype, "l2_normalization"]
    model["fixed_parameters"]["dtype"] = dtype
    serving["enabled_feature_codes"] = ["local_model_mount", dtype, "batch_embedding"]
    params.pop("minimum_nvidia_driver", None)
    params.update(dtype=dtype, max_batch_requests=batch, pooling=pooling, model_id="/data/" + component,
                  served_max_input_tokens=model["fixed_parameters"]["document_max_tokens"])
    flags = {"--model-id": params["model_id"], "--dtype": dtype, "--max-batch-requests": str(batch)}
    params["startup_argv"] = [
        f"{name}={flags[name]}" if (name := arg.split("=")[0]) in flags else arg for arg in params["startup_argv"]
    ] + ["--pooling=" + pooling]
    document["fixed_policies"]["deployment"]["services"]["kb-tei"]["component_ids"] = [component, key]


def compile_embedding_instance_v1(candidate: Mapping[str, Any], record: object) -> dict[str, Any]:
    """依照发布基线编译独立实例配置，任何不一致均在访问服务前终止。"""
    previous = EmbeddingProfileV1.from_candidate(candidate)
    if (not isinstance(record, dict)
            or set(record) - {"service"} != {"schema_version", "base_vector_digest", "model", "runtime"}
            or type(record["schema_version"]) is not int or record["schema_version"] != 1
            or record["base_vector_digest"] != previous.vector_profile_digest):
        raise KnowledgeContractError("embedding_instance_baseline_invalid")
    runtime, model = record["runtime"], record["model"]
    if (not isinstance(runtime, dict) or runtime.keys() != _RUNTIME
            or model is not None and (not isinstance(model, dict) or model.keys() != _MODEL)):
        raise KnowledgeContractError("embedding_instance_fields_invalid")
    document = copy.deepcopy(dict(candidate))
    component = previous.model_component if model is None else _select_model(document, previous, model)
    _bind_runtime(document, previous, component, runtime)
    profile = EmbeddingProfileV1.from_candidate(document)
    profile.require_binding(tokenizer_binding_from_candidate_v1(document).identity)
    if "service" in record:
        service = record["service"]
        if (not isinstance(service, dict) or set(service) != {"owner", "endpoint", "model_id", "vector_profile_digest"}
                or service["owner"] not in ("managed", "external")
                or not isinstance(service["endpoint"], str) or not service["endpoint"]
                or not isinstance(service["model_id"], str) or not 1 <= len(service["model_id"]) <= 512
                or not service["model_id"].isprintable() or not service["model_id"].strip()
                or service["owner"] == "managed" and service["model_id"] != "/data/" + profile.model_component):
            raise KnowledgeContractError("embedding_service_binding_invalid")
        profile.require_index(service)
    return document


def _read_instance() -> bytes | None:
    """实例为可选的管理员只读文件，禁止将权限错误和悬空链接当成未配置。"""
    if os.name != "posix":
        return None
    try:
        INSTANCE_FILE.lstat()
    except FileNotFoundError:
        return None
    return read_trusted_root_regular_v1(INSTANCE_FILE, mode=0o444, maximum_bytes=65536)


@cache
def pinned_instance_v1() -> bytes | None:
    """本进程启动后固定一份实例，所有活动操作沿用同一语义。"""
    return _read_instance()


def instance_digest_v1(raw: bytes | None) -> str | None:
    """区分未覆盖的发布配置与显式选择。丢失或替换已确认的实例必须重新核验挂载。"""
    return None if raw is None else "sha256:" + sha256(raw).hexdigest()


def deployment_record_v1(paths: DeploymentPathsV1) -> bytes | None:
    """以目标实例为边界读取嵌入登记，管理程序不借用宿主的活动选择。"""
    path = paths.host_path(INSTANCE_FILE)
    try:
        path.lstat()
    except FileNotFoundError:
        return None
    return read_trusted_root_regular_v1(path, mode=0o444, maximum_bytes=65536, approved_root=paths.approved_root)


def effective_candidate_v1(
    candidate: Mapping[str, Any], *, paths: DeploymentPathsV1 | None = None,
) -> dict[str, Any]:
    """校验实例未在运行中变更；原始合同和清单始终保留。"""
    if paths is not None and paths.approved_root is not None:
        raw = deployment_record_v1(paths)
    else:
        raw = pinned_instance_v1()
        if raw != _read_instance():
            raise KnowledgeContractError("embedding_instance_changed")
    if raw is None:
        return dict(candidate)

    if EmbeddingProfileV1.from_candidate(candidate) != packaged_embedding_profile_v1():
        raise KnowledgeContractError("embedding_instance_release_mismatch")
    return compile_embedding_instance_v1(candidate, loads_strict_json(raw.decode("utf-8")))


@cache
def installed_embedding_profile_v1() -> EmbeddingProfileV1:
    """读取管理员安装的实例；没有独立选择时沿用随包发布的默认向量空间。"""
    if pinned_instance_v1() is None:
        return packaged_embedding_profile_v1()
    raw = read_trusted_root_regular_v1(Path(KNOWLEDGE_CANDIDATE_LOCK_PATH), mode=0o444, maximum_bytes=1_048_576)
    candidate = loads_strict_json(raw.decode("utf-8"))
    if not isinstance(candidate, dict):
        raise KnowledgeContractError("embedding_candidate_invalid")
    return EmbeddingProfileV1.from_candidate(effective_candidate_v1(candidate))


def verify_local_files_v1(candidate: Mapping[str, Any], executable: Path, model_root: Path) -> None:
    """核对运行文件、完整的模型文件集合和分词上限，防止错误实例复用索引。"""
    profile = EmbeddingProfileV1.from_candidate(candidate)
    components = candidate["components"]
    runtime = components[profile.runtime_component]["artifact"]
    if runtime.get("kind") != "local_executable" or not model_root.is_dir() or model_root.is_symlink():
        raise KnowledgeContractError("embedding_local_artifact_invalid")
    expected = {entry["repository_path"]: entry["sha256"] for entry in candidate["model_files"].values()
                if entry["component_id"] == profile.model_component}
    overlay = components[profile.model_component]["fixed_parameters"].get("sentence_transformers_overlay")
    if overlay is not None:
        expected[overlay["relative_path"]] = overlay["sha256"]
    entries = list(model_root.rglob("*"))
    if (any(item.is_symlink() or not (item.is_dir() or item.is_file()) for item in entries)
            or {item.relative_to(model_root).as_posix() for item in entries if item.is_file()} != expected.keys()):
        raise KnowledgeContractError("embedding_local_inventory_mismatch")
    for item, digest in [(executable, runtime["sha256"]), *((model_root / k, v) for k, v in expected.items())]:
        if item.is_symlink() or not item.is_file():
            raise KnowledgeContractError("embedding_local_artifact_invalid")
        with item.open("rb") as stream:
            if file_digest(stream, "sha256").hexdigest() != _digest(digest):
                raise KnowledgeContractError("embedding_local_digest_mismatch")
    limits = loads_strict_json((model_root / "sentence_bert_config.json").read_text(encoding="utf-8"))
    config = loads_strict_json((model_root / "config.json").read_text(encoding="utf-8"))
    if (not isinstance(limits, dict) or limits.get("max_seq_length") != profile.document_max_tokens
            or not isinstance(config, dict) or config.get("hidden_size") != profile.dimension):
        raise KnowledgeContractError("embedding_local_shape_mismatch")


def require_serving_identity_v1(raw: bytes, *, endpoint: str | None = None) -> None:
    """派发前核对固定地址返回的运行身份，拒绝同维度的其他模型、截断和不同精度。"""

    profile = installed_embedding_profile_v1()
    selected = pinned_instance_v1()
    if selected is None or selected != _read_instance():
        raise KnowledgeContractError("embedding_instance_changed")
    record = loads_strict_json(selected.decode("utf-8"))
    info = loads_strict_json(raw.decode("utf-8"))
    if not isinstance(record, dict) or not isinstance(record["runtime"], dict) or not isinstance(info, dict):
        raise KnowledgeContractError("embedding_instance_info_invalid")
    runtime = record["runtime"]
    service = record.get("service")
    if (service is not None and (
        service["endpoint"] != endpoint or info.get("served_model_name") != profile.vector_profile_digest
    )) or info.get("model_sha") not in (None, profile.revision):
        raise KnowledgeContractError("embedding_instance_identity_mismatch")
    # 上游报告的标识只用于精确比对。它可以是服务端路径，不能用作本机目录或向量身份。
    model_id = service["model_id"] if service is not None else "/data/" + profile.model_component
    kinds = info.get("model_type")
    features = kinds.get("embedding") if isinstance(kinds, dict) else None
    pooling = runtime["pooling"]
    if (not isinstance(features, dict) or not isinstance(pooling, str)
            or info.get("model_id") != model_id
            or info.get("model_dtype") != runtime["dtype"]
            or info.get("auto_truncate") is not False
            or info.get("max_input_length") != profile.document_max_tokens
            or info.get("max_batch_requests") != runtime["max_batch_requests"]
            or features.get("pooling") != pooling.replace("-", "_")):
        raise KnowledgeContractError("embedding_instance_info_mismatch")
