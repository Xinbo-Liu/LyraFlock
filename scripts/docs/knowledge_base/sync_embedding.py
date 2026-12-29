"""同步嵌入运行配置。候选与分词器均通过校验后才发布配套配置。"""

import argparse
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from agent_contracts.foundation.strict_json import loads_strict_json
from knowledge_base.adapters.embedding_profile import EmbeddingProfileV1
from knowledge_base.adapters.query.tokenizer_runtime_binding import tokenizer_binding_from_candidate_v1
from scripts.common.generated_documents import EMBEDDING_PROFILE_PATH
from scripts.common.repository_layout import REPOSITORY_ROOT


def projection(candidate_path: Path) -> str:
    """核对分词器文件、部署挂载和锁定的推理参数。"""
    candidate = loads_strict_json(candidate_path.read_text(encoding="utf-8"))
    if not isinstance(candidate, dict):
        raise ValueError("知识候选必须是对象")
    profile = EmbeddingProfileV1.from_candidate(candidate)
    profile.require_binding(tokenizer_binding_from_candidate_v1(candidate).identity)
    return json.dumps(profile.as_document(), ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def main() -> int:
    """检查漂移，或在同目录以原子替换更新生成物。"""
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true")
    mode.add_argument("--check", action="store_true")
    args = parser.parse_args()
    target = REPOSITORY_ROOT / EMBEDDING_PROFILE_PATH
    expected = projection(REPOSITORY_ROOT / "docs/knowledge_base/contract/candidate-lock.json")
    if args.write:
        with NamedTemporaryFile("w", dir=target.parent, encoding="utf-8", newline="\n", delete=False) as stream:
            stream.write(expected)
        try:
            os.replace(stream.name, target)
        finally:
            Path(stream.name).unlink(missing_ok=True)
    if not target.is_file() or target.read_bytes() != expected.encode("utf-8"):
        raise SystemExit("嵌入运行配置与当前候选不一致，请同步后重建索引")
    print("嵌入配置、模型与分词器身份一致")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
