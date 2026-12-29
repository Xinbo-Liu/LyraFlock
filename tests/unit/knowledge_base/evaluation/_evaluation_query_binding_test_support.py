"""共享评测查询部署目标与密封文件构造器。"""

from __future__ import annotations

import hashlib

from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from knowledge_base.domain.evaluation.evaluation_target import EvaluationTargetBindingV1


def _seal(value: dict[str, object], field: str) -> bytes:
    """生成明确测试规范身份，不签发任何环境记录。

    参数:
        value（dict[str, object]）表示不含自摘要的测试原对象。
        field（str）表示该规范对象原有的自摘要字段。

    返回:
        bytes: 包含自摘要的完整规范测试输入。
    """
    digest = "sha256:" + hashlib.sha256(canonical_json_bytes_v1(value)).hexdigest()
    return canonical_json_bytes_v1({**value, field: digest})

def _target() -> EvaluationTargetBindingV1:
    """构造测试专用固定目标；真实角色读取另由隔离 PostgreSQL 节点证明。

    返回:
        EvaluationTargetBindingV1: 尚无任何实际数据库或镜像证明的测试身份。
    """
    value: dict[str, object] = {
        "schema_version": "kb.evaluation-target-binding/1",
        "space_ref": "019f0000-0000-7000-8000-000000000001",
        "knowledge_version_ref": "019f0000-0000-7000-8000-000000000002",
        "built_access_revision": str((1 << 64) - 1),
        **dict.fromkeys(("build_input_digest", "retrieval_manifest_digest", "implementation_artifact_digest",
                        "implementation_lock_digest"), "sha256:" + "a" * 64),
    }
    return EvaluationTargetBindingV1.from_canonical_bytes(_seal(value, "evaluation_target_identity_digest"))
