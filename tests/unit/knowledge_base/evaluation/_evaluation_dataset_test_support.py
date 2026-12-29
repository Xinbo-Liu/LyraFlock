"""共享冻结评测资料、清单与样本构造器。"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import replace
from functools import cache, lru_cache

from agent_contracts.knowledge.primitives import canonical_json_bytes_v1, decode_canonical_json_object_v1
from agent_contracts.runtime.model_configuration import TaskModelBinding
from knowledge_base.evaluation.dataset import (
    EvaluationDatasetContextV1,
    EvaluationSourceObjectV1,
    EvaluationSourcePreparationV1,
    FrozenEvaluationDatasetV1,
    load_evaluation_dataset_v1,
)
from knowledge_base.evaluation.dataset_assets import (
    EvaluationDatasetDefinitionV1,
    prepare_evaluation_dataset_definition_v1,
)
from knowledge_base.evaluation.policy import EVALUATION_AXES_V1, build_evaluation_policy_v1

_TIME = "2026-09-08T00:00:00.000000Z"


def _ref(index: int) -> str:
    """不同测试业务对象使用不同有效 UUIDv7，不从待测代码生成身份。"""
    return f"01a07ab7-4ae4-799a-bec1-{index:012d}"

def _signed(value: Mapping[str, object], field: str) -> bytes:
    """以规范 JSON 独立计算合成对象的自摘要，不调用 loader 的私有摘要函数。"""
    body = {key: item for key, item in value.items() if key != field}
    digest = "sha256:" + hashlib.sha256(canonical_json_bytes_v1(body)).hexdigest()
    return canonical_json_bytes_v1({**body, field: digest})

def _object(raw: bytes) -> dict[str, object]:
    """读取独立副本供单次故障注入，保留未被注入字段的原字节语义。"""
    return dict(decode_canonical_json_object_v1(raw, field_name="test dataset"))

def _rules() -> dict[str, object]:
    """显式冻结五维分组和阈值；测试不宣称运行了真实语义去重。"""
    return {"group_dimensions": sorted([
        "source_event", "adjacent_table_rows", "near_duplicate_paragraph", "question_paraphrase", "answer_template",
    ]), "near_duplicate_method": "fixture_exact_frozen_groups", "threshold": "0.9"}

@cache
def _sample() -> bytes:
    """复用固定成功样本的不可变字节；原定位、支持和模型轴标准输入全部显式。"""
    cohort_values = {
        "audience_kind": "platform_public", "authorization_state": "authorized", "query_route": "hybrid",
        "file_format": "pdf", "content_shape": "prose", "result_status": "sufficient", "numeric_type": "non_numeric",
        "source_state": "current", "query_complexity": "single_fact",
    }
    return _signed({
        "sample_ref": _ref(10), "query_text": "原资料的合成问题", "user_replies": [], "scope_binding": {
            "space_ref": _ref(1), "audience_kind": "platform_public", "use_context": "general_assistance",
            "user_access_scenario_ref": _ref(60), "authorization_expectation": "allow",
            "selected_source_refs": [_ref(2)],
            "space_expectation": {"allowed_space_refs": [_ref(1)], "rejected_space_refs": []},
        }, "expected_route": "hybrid", "expected_time_intent": "current",
        "expected_retrieval_status": "sufficient",
        "expected_retrieval_reason_code": "acceptable_evidence_bundle",
        "expected_answer_status": "sufficient",
        "expected_answer_reason_code": "acceptable_evidence_bundle",
        "acceptable_evidence_bundles": [{
            "bundle_ref": _ref(20), "required_groups": [{"group_ref": _ref(21),
                "acceptable_atom_refs": [_ref(5)], "minimum_match_count": 1}],
            "required_evidence_atom_refs": [], "optional_evidence_atom_refs": [], "prohibited_evidence_atom_refs": [],
        }], "claims": [{"claim_ref": _ref(22), "normalized_claim": "原资料中的完整合成声明",
            "required_evidence_atom_refs": [_ref(5)], "prohibited_evidence_atom_refs": [],
            "numeric_tuple_ordinals": []}],
        "conflict_groups": [], "numeric_tuples": [], "refusal_basis": None,
        "gold_generation_fixture": {"evidence_atom_refs": [_ref(5)]}, "axis_codes": sorted(EVALUATION_AXES_V1),
        "cohort_codes": sorted(f"{key}:{value}" for key, value in cohort_values.items()),
        "relevance_grades": {_ref(5): 3},
    }, "sample_digest")

@cache
def _atom() -> bytes:
    """复用固定证据字节；规范节点定位保留完整字符串 uint64 范围，仍能发现 adapter 范围键拼错。"""
    return _signed({
        "evidence_atom_ref": _ref(5), "space_ref": _ref(1), "source_ref": _ref(2),
        "source_version_ref": _ref(3), "material_ref": _ref(4), "locator_kind": "canonical_node",
        "locator_value": {"node_ordinal": 1, "node_path": ["document", "pdf-page", "1", "text-000001"],
                          "byte_range": {"start_byte": "0", "end_byte_exclusive": "10"}},
        "content_identity_digest": "sha256:" + "a" * 64, "acl_policy_digest": "sha256:" + "b" * 64,
        "business_time": {"business_effective_at": None, "business_timezone": "Australia/Sydney",
                          "valid_through": "2030-01-01T00:00:00.000000Z"},
    }, "evidence_atom_digest")

def _source_context() -> EvaluationDatasetContextV1:
    """从独立准备的两个原文件形成依赖，不使用某次知识版本的总体快照。"""
    return EvaluationDatasetContextV1(
        _ref(1), "platform_public", "version_evaluation", (_ref(8),),
        (EvaluationSourceObjectV1(_ref(6), _ref(2), _ref(3), (_ref(4),), "pdf", _ref(9), None,
                                  "version_evaluation", "sha256:" + "7" * 64, ("prose",)),
         EvaluationSourceObjectV1(_ref(106), _ref(102), _ref(103), (_ref(104),), "pdf", _ref(109), None,
                                  "internal_development", "sha256:" + "8" * 64, ("prose",))), (),
        use_context="general_assistance",
    )


def _context() -> EvaluationDatasetContextV1:
    """对照清单绑定保留真实独立样本身份，不参与本集合的来源摘要。"""
    return replace(_source_context(), counterpart_dataset_bindings=(
        (_ref(101), str(_object(_manifest(_sample(), _atom(), counterpart=True))["dataset_identity_digest"])),
    ))


@lru_cache(maxsize=16)
def _manifest(sample: bytes, atom: bytes, *, counterpart: bool = False, basis: str = "synthetic") -> bytes:
    """按完整样本、证据字节和家族/资料变体缓存清单；维度来自父 Policy，变异使用独立解码副本。"""
    policy = _object(build_evaluation_policy_v1(
        candidate_sufficiency={"frozen_fixture": True}, threshold_values={
            "best_dense_cosine": "-1",
        }, evaluator_artifact_digest="sha256:" + "e" * 64, reference_environment={"test": "fixture"},
    ))
    cohorts = policy["required_cohorts"]
    assert isinstance(cohorts, dict)
    obj = _object(sample)
    atom_obj = _object(atom)
    if counterpart:
        # 对照集确有不同的原对象身份与问题，不能只替清单 ref 却沿用当前样本摘要。
        obj["sample_ref"] = _ref(110)
        obj["query_text"] = "另一原始来源的不同开发问题"
        scope = obj["scope_binding"]
        assert isinstance(scope, dict)
        scope["selected_source_refs"] = [_ref(102)]
        obj["relevance_grades"] = {_ref(105): 2}
        bundles = obj["acceptable_evidence_bundles"]
        claims = obj["claims"]
        assert isinstance(bundles, list) and isinstance(claims, list)
        groups = bundles[0]["required_groups"]
        groups[0]["acceptable_atom_refs"] = [_ref(105)]
        claims[0]["required_evidence_atom_refs"] = [_ref(105)]
        claims[0]["normalized_claim"] = "另一原始来源的不同合成声明"
        obj["gold_generation_fixture"] = {"evidence_atom_refs": [_ref(105)]}
        obj = _object(_signed(obj, "sample_digest"))
        atom_obj.update({"evidence_atom_ref": _ref(105), "source_ref": _ref(102),
                         "source_version_ref": _ref(103), "material_ref": _ref(104)})
        atom_obj = _object(_signed(atom_obj, "evidence_atom_digest"))
    codes = obj["cohort_codes"]
    assert isinstance(codes, list)
    ref = _ref(110) if counterpart else _ref(10)
    inventory = {dimension: {member: [ref] if f"{dimension}:{member}" in codes else [] for member in members}
                 for dimension, members in cohorts.items()}
    role = "internal_development" if counterpart else "version_evaluation"
    dimensions = _rules()["group_dimensions"]
    assert isinstance(dimensions, list)
    return _signed({
        "schema_version": "kb.evaluation-dataset-manifest/2", "dataset_ref": _ref(101 if counterpart else 100),
        "dataset_role": role, "space_ref": _ref(1), "audience_kind": "platform_public", "data_basis": basis,
        "governance_record_refs": [_ref(8)], "source_dependencies_digest": _source_context().source_dependencies_digest,
        "user_access_scenarios": [{"user_access_scenario_ref": _ref(60),
                                   "expected_identity_source": "workbench",
                                   "expected_principal_ref": "test_user", "org_context_ref": "test_org"}],
        "samples": [{"sample_ref": ref, "sample_digest": obj["sample_digest"]}],
        "evidence_atoms": [{"evidence_atom_ref": _ref(105 if counterpart else 5),
                            "evidence_atom_digest": atom_obj["evidence_atom_digest"]}],
        "cohort_inventory": inventory, "split_and_near_duplicate_result": {
            "rules": _rules(), "assignments": [{"sample_ref": ref, "dataset_role": role,
                "source_object_refs": [_ref(106 if counterpart else 6)],
                "source_family_refs": [_ref(109 if counterpart else 9)],
                "group_refs": {dimension: [_ref(200 + index + (100 if counterpart else 0))]
                               for index, dimension in enumerate(dimensions)}}],
        }, "created_at": _TIME,
    }, "dataset_identity_digest")

def _load(
    *, manifest: bytes | None = None, sample: bytes | None = None, atom: bytes | None = None,
    context: EvaluationDatasetContextV1 | None = None, counterpart: bytes | None = None,
    qualification: bytes | None = None,
) -> FrozenEvaluationDatasetV1:
    """组合合成夹具字节并执行真实完整加载校验，不复用数据集或资格结论。"""
    original_sample, original_atom = _sample(), _atom()
    return load_evaluation_dataset_v1(
        manifest or _manifest(original_sample, original_atom), sample_objects={_ref(10): sample or original_sample},
        evidence_atom_objects={_ref(5): atom or original_atom}, qualification_canonical_bytes=qualification,
        expected_context=context or _context(),
        counterpart_manifests=(counterpart or _manifest(original_sample, original_atom, counterpart=True),),
    )


def _stored_definition(objects: dict[str, bytes]) -> EvaluationDatasetDefinitionV1:
    """将加载器样例组织为独立对象，分别保存内容与定义，不构造整包输入。"""
    sample, atom = _sample(), _atom()
    prepared = prepare_evaluation_dataset_definition_v1(
        manifest_canonical_bytes=_manifest(sample, atom), sample_objects={_ref(10): sample},
        evidence_atom_objects={_ref(5): atom}, qualification_canonical_bytes=None,
        source_preparations=tuple(EvaluationSourcePreparationV1(
            item.source_object_ref, item.source_version_ref, item.source_family_ref,
            item.source_object_digest, item.frozen_dataset_role,
        ) for item in _context().source_objects),
        counterpart_manifests=(_manifest(sample, atom, counterpart=True),),
        counterpart_dataset_bindings=_context().counterpart_dataset_bindings,
        expected_context=_context(),
    )
    objects.update(prepared.objects)
    return prepared.definition


def _model_binding() -> TaskModelBinding:
    """协议用例的固定脱敏参数，不代表真实模型验收。"""
    return TaskModelBinding("test-model", "model_unit", "model_config_unit", "model_resource_unit", 30.0, 0.2)
