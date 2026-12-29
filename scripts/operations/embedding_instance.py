"""离线验证本机嵌入实例，只生成新的实例文件，不修改发布候选或现有索引。"""

import argparse
import json
import os
from pathlib import Path

from agent_contracts.foundation.strict_json import canonical_json_bytes, loads_strict_json
from knowledge_base.adapters.embedding_instance import compile_embedding_instance_v1, verify_local_files_v1
from knowledge_base.adapters.embedding_profile import EmbeddingProfileV1, packaged_embedding_profile_v1
from knowledge_base.adapters.query.locked_tokenizer import LockedTokenizerV1
from knowledge_base.adapters.query.tokenizer_runtime_binding import tokenizer_binding_from_candidate_v1
from scripts.common.repository_layout import REPOSITORY_ROOT


def prepare_instance(settings: Path, executable: Path, model_root: Path, output: Path) -> dict[str, object]:
    """核验发布基线、运行程序和模型文件，只向新文件写入可重现的绑定。"""
    if not all(p.is_absolute() and p.resolve() == p for p in (settings, executable, model_root, output)):
        raise ValueError("embedding_absolute_paths_required")
    if os.name != "posix" or not settings.is_file() or settings.stat().st_size > 65536:
        raise ValueError("embedding_instance_input_invalid")
    raw = settings.read_bytes()
    if len(raw) > 65536 or output.is_relative_to(model_root):
        raise ValueError("embedding_instance_input_invalid")
    lock = REPOSITORY_ROOT / "docs/knowledge_base/contract/candidate-lock.json"
    candidate = loads_strict_json(lock.read_text(encoding="utf-8"))
    base = packaged_embedding_profile_v1()
    if not isinstance(candidate, dict) or EmbeddingProfileV1.from_candidate(candidate) != base:
        raise ValueError("embedding_instance_release_mismatch")
    selection = loads_strict_json(raw.decode("utf-8"))
    if not isinstance(selection, dict) or set(selection) != {"model", "runtime"}:
        raise ValueError("embedding_instance_input_invalid")
    record = {"schema_version": 1, "base_vector_digest": base.vector_profile_digest, **selection}
    active = compile_embedding_instance_v1(candidate, record)
    profile = EmbeddingProfileV1.from_candidate(active)
    verify_local_files_v1(active, executable, model_root)
    tokenizer = LockedTokenizerV1(model_root=model_root, binding=tokenizer_binding_from_candidate_v1(active),
                                 embedding_profile=profile)
    profile.require_binding(tokenizer.identity)
    params = active["components"][profile.runtime_component]["fixed_parameters"]
    payload = canonical_json_bytes(record) + b"\n"
    if len(payload) > 65536:
        raise ValueError("embedding_instance_input_invalid")
    with output.open("xb") as stream:
        stream.write(payload)
        stream.flush()
        os.fchmod(stream.fileno(), 0o444)
        os.fsync(stream.fileno())
    return {"profile": profile.as_document(), "prose_capacity": tokenizer.prose_capacity,
            "startup_argv": [*params["startup_argv"], "--served-model-name=" + profile.vector_profile_digest]}


def main() -> None:
    """输出已核验的向量摘要和固定启动参数，监听地址由隔离环境管理。"""
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("settings", "executable", "model-root", "output"):
        parser.add_argument("--" + flag, type=Path, required=True)
    options = parser.parse_args()
    result = prepare_instance(options.settings, options.executable, options.model_root, options.output)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
