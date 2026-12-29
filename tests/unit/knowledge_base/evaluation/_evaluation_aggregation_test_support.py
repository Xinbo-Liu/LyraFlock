"""共享评测聚合策略与版本目标构造器。"""

from __future__ import annotations

from functools import cache

from knowledge_base.domain.evaluation.evaluation_target import EvaluationTargetBindingV1
from knowledge_base.evaluation.policy import build_evaluation_policy_v1
from tests.unit.knowledge_base.evaluation import _evaluation_dataset_test_support as fixtures


@cache
def _policy() -> bytes:
    """调用 build_evaluation_policy_v1；测试输入为合成数据，fixture 不重复实现公式或阈值。"""
    return build_evaluation_policy_v1(
        candidate_sufficiency={"frozen_fixture": True},
        threshold_values={
            "best_dense_cosine": "-1",
        },
        evaluator_artifact_digest="sha256:" + "e" * 64,
        reference_environment={"test": "fixture"},
    )

@cache
def _target() -> EvaluationTargetBindingV1:
    """构造同空间/同测试制品的原目标，不代表数据库已接受或真实环境通过。"""
    value = {
        "schema_version": "kb.evaluation-target-binding/1",
        "space_ref": fixtures._ref(1),
        "knowledge_version_ref": fixtures._ref(2),
        "built_access_revision": "1",
        "build_input_digest": "sha256:" + "a" * 64,
        "retrieval_manifest_digest": "sha256:" + "b" * 64,
        "implementation_artifact_digest": "sha256:" + "e" * 64,
        "implementation_lock_digest": "sha256:" + "d" * 64,
    }
    return EvaluationTargetBindingV1.from_canonical_bytes(fixtures._signed(value, "evaluation_target_identity_digest"))
