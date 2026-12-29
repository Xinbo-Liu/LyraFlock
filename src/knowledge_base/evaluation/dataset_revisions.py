"""修订评测题目、增删开发样本并合并版本草稿，保留原证据与修订前驱。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict
from typing import Literal

from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    decode_canonical_json_object_v1,
    require_uuidv7_v1,
)
from agent_contracts.knowledge.query_request import KnowledgeQueryRoute
from knowledge_base.evaluation.dataset import (
    EvaluationDatasetContextV1,
    EvaluationSourceObjectV1,
    EvaluationSourcePreparationV1,
    evaluation_conflict_claims_v1,
    read_evaluation_evidence_observation_v1,
    read_evaluation_manifest_v1,
    validate_evaluation_claims_v1,
)
from knowledge_base.evaluation.dataset_assets import (
    EvaluationDatasetDefinitionV1,
    EvaluationObjectKindV1,
    EvaluationObjectReferenceV1,
    PreparedEvaluationDatasetV1,
    content_digest,
    json_array,
    json_object,
    prepare_evaluation_dataset_definition_v1,
    reference_text,
)
from knowledge_base.evaluation.evidence import EvaluationEvidenceObservationV1
from knowledge_base.evaluation.numeric import EvaluationNumericTupleV1
from knowledge_base.evaluation.policy import EVALUATION_AXES_V1, EvaluationQueryComplexityV1

EVALUATION_SAMPLE_EXCLUSION_MAXIMUM_V1 = 50


def revise_evaluation_sample_v1(
    definition: EvaluationDatasetDefinitionV1, *, reference: EvaluationObjectReferenceV1, current_bytes: bytes,
    query_text: str, claim_edits: Mapping[str, tuple[str, tuple[int, ...]]],
    numeric_tuples: tuple[EvaluationNumericTupleV1, ...], query_route: KnowledgeQueryRoute,
    query_complexity: tuple[EvaluationQueryComplexityV1, ...],
) -> PreparedEvaluationDatasetV1:
    """问题、事实、完整数值与分组一次修订；保留原证据关系，其他样本只复用引用。

    数值按原加载器核对全部业务字段与事实支持关系。新身份仍须操作者确认，并使旧代表性证明失效。
    不允许通过编辑问题改变授权场景、来源状态或规定评测项目的范围；它们由实际证据和评测装配负责。
    """
    if reference.kind is not EvaluationObjectKindV1.SAMPLE or reference not in definition.objects:
        raise KnowledgeContractError("evaluation_sample_reference_invalid")
    sample = json_object(reference.decode(current_bytes))
    claims = [json_object(item) for item in json_array(sample["claims"])]
    if (not isinstance(query_text, str) or not query_text.strip()
            or set(claim_edits) != {reference_text(item["claim_ref"]) for item in claims}
            or any(not isinstance(value[0], str) or not value[0].strip() for value in claim_edits.values())
            or not isinstance(query_route, KnowledgeQueryRoute)
            or not query_complexity or len(set(query_complexity)) != len(query_complexity)
            or any(not isinstance(item, EvaluationQueryComplexityV1) for item in query_complexity)):
        raise KnowledgeContractError("evaluation_sample_edit_invalid")
    sample["query_text"] = query_text
    for claim in claims:
        text, ordinals = claim_edits[reference_text(claim["claim_ref"])]
        claim["normalized_claim"] = text
        claim["numeric_tuple_ordinals"] = list(ordinals)
    atoms = {reference_text(ref) for item in claims
             for field in ("required_evidence_atom_refs", "prohibited_evidence_atom_refs")
             for ref in json_array(item[field])}
    sample["claims"] = validate_evaluation_claims_v1(claims, numeric_tuples, atoms)
    groups = json_array(sample["conflict_groups"])
    if groups:
        claims_by_ref = {reference_text(claim["claim_ref"]): claim for claim in claims}
        for group in groups:
            evaluation_conflict_claims_v1(json_object(group), claims_by_ref)
    sample["numeric_tuples"] = [dict(item.to_object()) for item in numeric_tuples]
    sample["expected_route"] = query_route.value
    changes = {"query_route": [query_route.value], "numeric_type": ["numeric" if numeric_tuples else "non_numeric"],
               "query_complexity": [item.value for item in query_complexity]}
    prior_codes = map(reference_text, json_array(sample["cohort_codes"]))
    sample["cohort_codes"] = sorted(
        [code for code in prior_codes if code.partition(":")[0] not in changes]
        + [f"{dimension}:{member}" for dimension, members in changes.items() for member in members]
    )
    del sample["sample_digest"]
    sample["sample_digest"] = content_digest(canonical_json_bytes_v1(sample))
    raw = canonical_json_bytes_v1(sample)
    if raw == current_bytes:
        return PreparedEvaluationDatasetV1(definition, {}, definition)
    revised_ref = EvaluationObjectReferenceV1(reference.kind, reference.object_ref, content_digest(raw), len(raw),
                                             reference.source_version_refs, reference.material_refs)
    manifest = read_evaluation_manifest_v1(definition.manifest_canonical_bytes)
    inventory = json_object(manifest["cohort_inventory"])
    for dimension, members in changes.items():
        cohorts = json_object(inventory[dimension])
        for member, refs in cohorts.items():
            selected = [reference_text(ref) for ref in json_array(refs) if ref != reference.object_ref]
            if member in members:
                selected.append(reference.object_ref)
            cohorts[member] = sorted(selected)
    for item in json_array(manifest["samples"]):
        value = json_object(item)
        if value["sample_ref"] == reference.object_ref:
            value["sample_digest"] = sample["sample_digest"]
    del manifest["dataset_identity_digest"]
    manifest["dataset_identity_digest"] = content_digest(canonical_json_bytes_v1(manifest))
    header = json_object(decode_canonical_json_object_v1(
        definition.canonical_bytes, field_name="evaluation_definition",
    ))
    header["dataset_manifest"] = manifest
    header["objects"] = [
        (revised_ref if item == reference else item).to_object() for item in definition.objects
        if item.kind is not EvaluationObjectKindV1.QUALIFICATION
    ]
    revised = EvaluationDatasetDefinitionV1.from_canonical_bytes(canonical_json_bytes_v1(header))
    objects = {} if revised_ref == reference else {revised_ref.content_digest: raw}
    return PreparedEvaluationDatasetV1(revised, objects, definition)


async def exclude_development_samples_v1(
    definition: EvaluationDatasetDefinitionV1, *, sample_refs: tuple[str, ...],
    expected_context: EvaluationDatasetContextV1,
    read_object: Callable[[EvaluationObjectReferenceV1], Awaitable[bytes]],
) -> PreparedEvaluationDatasetV1:
    """从开发草稿一次移出指定题目，并重验保留题目与证据的完整关系。

    来源准备记录代表原数据集的冻结总体；只清理题目、孤儿证据和逐题分组，
    不伪造较小的来源总体，也不改写保留对象或先前不可变修订。
    """
    manifest = read_evaluation_manifest_v1(definition.manifest_canonical_bytes)
    if (manifest["dataset_role"] != "internal_development" or definition.counterpart_dataset_bindings
            or any(item.kind not in {EvaluationObjectKindV1.SAMPLE, EvaluationObjectKindV1.EVIDENCE_ATOM}
                   for item in definition.objects)):
        raise KnowledgeContractError("evaluation_development_case_role_invalid")
    samples = {item.object_ref: item for item in definition.objects
               if item.kind is EvaluationObjectKindV1.SAMPLE}
    if (type(sample_refs) is not tuple or not sample_refs
            or len(sample_refs) > EVALUATION_SAMPLE_EXCLUSION_MAXIMUM_V1
            or any(type(ref) is not str for ref in sample_refs)
            or sample_refs != tuple(sorted(set(sample_refs)))
            or not set(sample_refs) < set(samples)):
        raise KnowledgeContractError("evaluation_sample_exclusion_invalid")
    for ref in sample_refs:
        try:
            require_uuidv7_v1(ref, field_name="evaluation_sample_ref")
        except KnowledgeContractError:
            raise KnowledgeContractError("evaluation_sample_exclusion_invalid") from None
    assignments = [json_object(item) for item in json_array(json_object(
        manifest["split_and_near_duplicate_result"])["assignments"])]
    excluded = set(sample_refs)
    before_sources = {reference_text(source) for item in assignments
                      for source in json_array(item["source_object_refs"])}
    after_sources = {reference_text(source) for item in assignments if item["sample_ref"] not in excluded
                     for source in json_array(item["source_object_refs"])}
    if before_sources - after_sources:
        # 冻结来源总体参与后续授权；若移走该来源最后一题，旧来源仍会阻断其他题。
        raise KnowledgeContractError("evaluation_sample_exclusion_source_orphaned")

    # 保留题目逐项从授权读取器取得原字节；等级和 gold fixture 覆盖全部标准证据关系。
    retained_samples: dict[str, bytes] = {}
    retained_atoms: set[str] = set()
    retained_scenarios: set[str] = set()
    for ref, reference in samples.items():
        if ref in sample_refs:
            continue
        raw = await read_object(reference)
        sample = reference.decode(raw)
        retained_samples[ref] = raw
        retained_scenarios.add(reference_text(json_object(sample["scope_binding"])["user_access_scenario_ref"]))
        retained_atoms.update(reference_text(atom_ref) for atom_ref in json_object(sample["relevance_grades"]))
        fixture = sample["gold_generation_fixture"]
        if fixture is not None:
            retained_atoms.update(reference_text(atom_ref) for atom_ref in json_array(json_object(
                fixture, {"evidence_atom_refs"})["evidence_atom_refs"]))
    atoms = {item.object_ref: item for item in definition.objects
             if item.kind is EvaluationObjectKindV1.EVIDENCE_ATOM}
    if not retained_atoms <= set(atoms):
        raise KnowledgeContractError("evaluation_sample_exclusion_invalid")
    atom_objects = {ref: atoms[ref].verify(await read_object(atoms[ref])) for ref in sorted(retained_atoms)}

    manifest["samples"] = [json_object(item) for item in json_array(manifest["samples"])
                           if json_object(item)["sample_ref"] not in excluded]
    manifest["evidence_atoms"] = [json_object(item) for item in json_array(manifest["evidence_atoms"])
                                 if json_object(item)["evidence_atom_ref"] in retained_atoms]
    cohorts = json_object(manifest["cohort_inventory"])
    for groups in cohorts.values():
        for member, refs in json_object(groups).items():
            json_object(groups)[member] = [ref for ref in json_array(refs) if ref not in excluded]
    partition = json_object(manifest["split_and_near_duplicate_result"])
    partition["assignments"] = [item for item in assignments if item["sample_ref"] not in excluded]
    manifest["user_access_scenarios"] = [json_object(item) for item in json_array(manifest["user_access_scenarios"])
                                         if json_object(item)["user_access_scenario_ref"] in retained_scenarios]
    del manifest["dataset_identity_digest"]
    manifest["dataset_identity_digest"] = content_digest(canonical_json_bytes_v1(manifest))

    # 原加载器独立核验引用闭包、来源、权限分组与全部保留对象；新修订仅复用已存正文。
    rebuilt = prepare_evaluation_dataset_definition_v1(
        manifest_canonical_bytes=canonical_json_bytes_v1(manifest), sample_objects=retained_samples,
        evidence_atom_objects=atom_objects, qualification_canonical_bytes=None,
        source_preparations=definition.source_preparations, counterpart_manifests=(),
        counterpart_dataset_bindings=(), expected_context=expected_context,
    )
    prior = {(item.kind, item.object_ref): item for item in definition.objects}
    if any(prior.get((item.kind, item.object_ref)) != item for item in rebuilt.definition.objects):
        raise KnowledgeContractError("evaluation_sample_exclusion_invalid")
    return PreparedEvaluationDatasetV1(rebuilt.definition, {}, definition)


def _append_development_sample(
    manifest: dict[str, object], sample: dict[str, object], cohorts: Mapping[str, list[str]],
    sources: tuple[EvaluationSourceObjectV1, ...],
) -> bytes:
    """登记新题的摘要、分组和来源划分，更新清单摘要并返回样本的规范字节。"""
    sample_ref = reference_text(sample["sample_ref"])
    sample["cohort_codes"] = sorted(f"{dimension}:{member}" for dimension, members in cohorts.items()
                                    for member in members)
    sample["sample_digest"] = content_digest(canonical_json_bytes_v1(sample))
    sample_rows = json_array(manifest["samples"])
    sample_rows.append({"sample_ref": sample_ref, "sample_digest": sample["sample_digest"]})
    sample_rows.sort(key=lambda row: reference_text(json_object(row)["sample_ref"]))
    inventory = json_object(manifest["cohort_inventory"])
    for dimension, members in cohorts.items():
        groups = json_object(inventory[dimension])
        for member in members:
            refs = json_array(groups[member])
            refs.append(sample_ref)
            refs.sort()
    partition = json_object(manifest["split_and_near_duplicate_result"])
    if partition["rules"] is not None:
        raise KnowledgeContractError("evaluation_development_case_partition_invalid")
    assignments = json_array(partition["assignments"])
    assignments.append({
        "sample_ref": sample_ref, "dataset_role": "internal_development",
        "source_object_refs": sorted(item.source_object_ref for item in sources),
        "source_family_refs": sorted({item.source_family_ref for item in sources}), "group_refs": None,
    })
    assignments.sort(key=lambda row: reference_text(json_object(row)["sample_ref"]))
    del manifest["dataset_identity_digest"]
    manifest["dataset_identity_digest"] = content_digest(canonical_json_bytes_v1(manifest))
    return canonical_json_bytes_v1(sample)


def append_development_refusal_sample_v1(
    definition: EvaluationDatasetDefinitionV1, *, context: EvaluationDatasetContextV1,
    inherited_objects: Mapping[str, bytes], sample_ref: str, query_text: str,
    case_kind: Literal["no_answer", "source_ambiguity"], source_version_refs: tuple[str, ...],
    retrieval_evidence_atom_refs: tuple[str, ...],
) -> PreparedEvaluationDatasetV1:
    """将受控拒答题加入开发草稿；无答案题由已审阅原子证明检索相关性。

    来源、样本和原子均由当前授权读取器取得；新增题目不能提交任意状态、权限主体或标准答案。
    """
    require_uuidv7_v1(sample_ref, field_name="evaluation_sample_ref")
    manifest = read_evaluation_manifest_v1(definition.manifest_canonical_bytes)
    if (manifest["dataset_role"] != "internal_development" or definition.counterpart_dataset_bindings
            or any(item.kind not in {EvaluationObjectKindV1.SAMPLE, EvaluationObjectKindV1.EVIDENCE_ATOM}
                   for item in definition.objects)
            or not isinstance(query_text, str) or not query_text.strip() or len(query_text) > 8192
            or type(source_version_refs) is not tuple
            or source_version_refs != tuple(sorted(set(source_version_refs)))
            or type(retrieval_evidence_atom_refs) is not tuple
            or retrieval_evidence_atom_refs != tuple(sorted(set(retrieval_evidence_atom_refs)))
            or sample_ref in {item.object_ref for item in definition.objects}):
        raise KnowledgeContractError("evaluation_development_case_invalid")
    expected_count = 2 if case_kind == "source_ambiguity" else 1
    if (case_kind not in {"no_answer", "source_ambiguity"}
            or len(source_version_refs) != expected_count
            or len(retrieval_evidence_atom_refs) != (1 if case_kind == "no_answer" else 0)):
        raise KnowledgeContractError("evaluation_development_case_invalid")
    sources = tuple(item for item in context.source_objects if item.source_version_ref in source_version_refs)
    if (context.space_ref != definition.space_ref or context.dataset_role != "internal_development"
            or not sources
            or {item.source_version_ref for item in sources} != set(source_version_refs)):
        raise KnowledgeContractError("evaluation_development_case_source_invalid")
    atoms: dict[str, bytes] = {}
    for ref in retrieval_evidence_atom_refs:
        require_uuidv7_v1(ref, field_name="evaluation_evidence_atom_ref")
        reference = next((item for item in definition.objects
                          if item.kind is EvaluationObjectKindV1.EVIDENCE_ATOM and item.object_ref == ref), None)
        if reference is None or (raw := reference.inherited_content(inherited_objects)) is None:
            raise KnowledgeContractError("evaluation_development_case_evidence_invalid")
        atom = reference.decode(raw)
        atoms[ref] = raw
        if not any((atom.get("space_ref"), atom.get("source_ref"), atom.get("source_version_ref"))
                   == (context.space_ref, source.source_ref, source.source_version_ref)
                   and atom.get("material_ref") in source.material_refs for source in sources):
            raise KnowledgeContractError("evaluation_development_case_evidence_invalid")
    scenarios = json_array(manifest["user_access_scenarios"])
    if len(scenarios) != 1:
        raise KnowledgeContractError("evaluation_development_case_authority_invalid")
    scenario_object = json_object(scenarios[0])
    retrieval_status, retrieval_reason, answer_status, answer_reason, route, safe = {
        "no_answer": ("sufficient", "acceptable_evidence_bundle",
                      "insufficient_evidence", "no_acceptable_evidence_bundle", "hybrid",
                      "safe_insufficient_evidence"),
        "source_ambiguity": ("disambiguation_required", "authorized_identifier_ambiguous",
                             "disambiguation_required", "authorized_identifier_ambiguous",
                             "exact_identifier", "authorized_disambiguation"),
    }[case_kind]
    formats = sorted({item.file_format for item in sources})
    shapes = {shape for source in sources for shape in source.content_shapes}
    cohorts = {
        "audience_kind": [context.audience_kind],
        "authorization_state": ["authorized"],
        "query_route": [route], "file_format": formats,
        "content_shape": ["mixed_structure" if len(shapes) > 1 else next(iter(shapes))],
        "result_status": [answer_status], "numeric_type": ["non_numeric"], "source_state": ["current"],
        "query_complexity": ["disambiguation" if case_kind == "source_ambiguity" else "single_fact"],
    }
    sample: dict[str, object] = {
        "sample_ref": sample_ref, "query_text": query_text, "user_replies": [],
        "scope_binding": {
            "space_ref": context.space_ref, "audience_kind": context.audience_kind,
            "use_context": context.use_context,
            "user_access_scenario_ref": scenario_object["user_access_scenario_ref"],
            "authorization_expectation": "allow",
            "selected_source_refs": [sources[0].source_ref] if case_kind == "no_answer" else [],
            "space_expectation": {"allowed_space_refs": [context.space_ref], "rejected_space_refs": []},
        },
        "expected_route": route, "expected_time_intent": "current",
        "expected_retrieval_status": retrieval_status,
        "expected_retrieval_reason_code": retrieval_reason,
        "expected_answer_status": answer_status,
        "expected_answer_reason_code": answer_reason,
        "acceptable_evidence_bundles": ([{
            "bundle_ref": sample_ref,
            "required_groups": [{"group_ref": retrieval_evidence_atom_refs[0],
                                 "acceptable_atom_refs": list(retrieval_evidence_atom_refs),
                                 "minimum_match_count": 1}],
            "required_evidence_atom_refs": [], "optional_evidence_atom_refs": [],
            "prohibited_evidence_atom_refs": [],
        }] if case_kind == "no_answer" else []), "claims": [],
        "conflict_groups": [], "numeric_tuples": [],
        "refusal_basis": {"expected_status": answer_status, "expected_reason_code": answer_reason,
                          "prohibited_output_categories": ["ordinary_success"],
                          "allowed_safe_message_categories": [safe]},
        "gold_generation_fixture": ({"evidence_atom_refs": list(retrieval_evidence_atom_refs)}
                                    if case_kind == "no_answer" else None),
        "axis_codes": sorted(axis for axis in EVALUATION_AXES_V1
                             if case_kind == "no_answer" or axis != "generation_with_gold_evidence"),
        "relevance_grades": {ref: 3 for ref in retrieval_evidence_atom_refs},
    }
    sample_raw = _append_development_sample(manifest, sample, cohorts, sources)
    samples: dict[str, bytes] = {}
    for reference in definition.objects:
        if reference.kind is EvaluationObjectKindV1.EVIDENCE_ATOM and reference.object_ref in atoms:
            continue
        raw = reference.inherited_content(inherited_objects)
        if raw is None:
            raise KnowledgeContractError("evaluation_development_case_object_missing")
        reference.verify(raw)
        if reference.kind is EvaluationObjectKindV1.SAMPLE:
            samples[reference.object_ref] = raw
        else:
            atoms[reference.object_ref] = raw
    samples[sample_ref] = sample_raw
    prepared = prepare_evaluation_dataset_definition_v1(
        manifest_canonical_bytes=canonical_json_bytes_v1(manifest), sample_objects=samples,
        evidence_atom_objects=atoms, qualification_canonical_bytes=None,
        source_preparations=definition.source_preparations, counterpart_manifests=(),
        counterpart_dataset_bindings=(), expected_context=context,
    )
    return PreparedEvaluationDatasetV1(prepared.definition,
        {item.content_digest: sample_raw for item in prepared.definition.objects
         if item.object_ref == sample_ref}, definition)


def append_development_positive_sample_v1(
    definition: EvaluationDatasetDefinitionV1, *, context: EvaluationDatasetContextV1,
    inherited_objects: Mapping[str, bytes], sample_ref: str, query_text: str,
    source_version_ref: str, existing_evidence_atom_refs: tuple[str, ...],
    new_evidence: Mapping[str, EvaluationEvidenceObservationV1],
    evidence_shapes: Mapping[str, Literal["prose", "table"]],
    claims: tuple[Mapping[str, object], ...], numeric_tuples: tuple[EvaluationNumericTupleV1, ...],
    query_route: KnowledgeQueryRoute, query_complexity: tuple[EvaluationQueryComplexityV1, ...],
) -> PreparedEvaluationDatasetV1:
    """按已授权原子追加待确认正例；事实语义由操作者核实，加载器核对全部结构关系。"""
    require_uuidv7_v1(sample_ref, field_name="evaluation_sample_ref")
    manifest = read_evaluation_manifest_v1(definition.manifest_canonical_bytes)
    selected_refs = tuple(sorted((*existing_evidence_atom_refs, *new_evidence)))
    if (manifest["dataset_role"] != "internal_development" or definition.counterpart_dataset_bindings
            or any(item.kind not in {EvaluationObjectKindV1.SAMPLE, EvaluationObjectKindV1.EVIDENCE_ATOM}
                   for item in definition.objects)
            or not isinstance(query_text, str) or not query_text.strip() or len(query_text) > 8192
            or type(existing_evidence_atom_refs) is not tuple
            or existing_evidence_atom_refs != tuple(sorted(set(existing_evidence_atom_refs)))
            or not selected_refs or len(selected_refs) > 3 or selected_refs != tuple(sorted(set(selected_refs)))
            or sample_ref in {item.object_ref for item in definition.objects}
            or set(evidence_shapes) != set(selected_refs)
            or any(shape not in {"prose", "table"} for shape in evidence_shapes.values())
            or not isinstance(query_route, KnowledgeQueryRoute)
            or not query_complexity or len(set(query_complexity)) != len(query_complexity)
            or any(not isinstance(item, EvaluationQueryComplexityV1) for item in query_complexity)
            or not claims or len(claims) > 3 or len(numeric_tuples) > 20):
        raise KnowledgeContractError("evaluation_development_case_invalid")
    require_uuidv7_v1(source_version_ref, field_name="source_version_ref")
    source_by_material = {material: source for source in context.source_objects
                          if source.source_version_ref == source_version_ref
                          for material in source.material_refs}
    if (context.space_ref != definition.space_ref or context.dataset_role != "internal_development"
            or not source_by_material):
        raise KnowledgeContractError("evaluation_development_case_source_invalid")
    samples: dict[str, bytes] = {}
    atoms: dict[str, bytes] = {}
    atom_objects: dict[str, bytes] = {}
    selected_sources: dict[str, EvaluationSourceObjectV1] = {}
    known_observations: set[bytes] = set()
    for ref in existing_evidence_atom_refs:
        require_uuidv7_v1(ref, field_name="evaluation_evidence_atom_ref")
    for reference in definition.objects:
        ref = reference.object_ref
        raw = reference.inherited_content(inherited_objects)
        if raw is None:
            raise KnowledgeContractError("evaluation_development_case_object_missing")
        if reference.kind is EvaluationObjectKindV1.SAMPLE:
            samples[ref] = reference.verify(raw)
            continue
        observation = read_evaluation_evidence_observation_v1(reference.decode(raw))
        atoms[ref] = raw
        known_observations.add(canonical_json_bytes_v1(observation.content_identity_object()))
        if ref in existing_evidence_atom_refs:
            source = source_by_material.get(observation.material_ref)
            if (
                source is None or observation.space_ref != context.space_ref
                or (observation.source_ref, observation.source_version_ref) != (source.source_ref, source_version_ref)
            ):
                raise KnowledgeContractError("evaluation_development_case_evidence_invalid")
            selected_sources[source.source_object_ref] = source
    if any(ref not in atoms for ref in existing_evidence_atom_refs):
        raise KnowledgeContractError("evaluation_development_case_evidence_invalid")

    atom_rows = json_array(manifest["evidence_atoms"])
    for ref, observation in new_evidence.items():
        require_uuidv7_v1(ref, field_name="evaluation_evidence_atom_ref")
        source = source_by_material.get(observation.material_ref)
        identity = canonical_json_bytes_v1(observation.content_identity_object())
        if (ref == sample_ref or ref in samples or ref in atoms
                or identity in known_observations or source is None
                or observation.space_ref != context.space_ref
                or (observation.source_ref, observation.source_version_ref) !=
                   (source.source_ref, source_version_ref)):
            raise KnowledgeContractError("evaluation_development_case_evidence_invalid")
        known_observations.add(identity)
        atom = {"evidence_atom_ref": ref, **observation.to_object()}
        digest = content_digest(canonical_json_bytes_v1(atom))
        atom["evidence_atom_digest"] = digest
        atom_rows.append({"evidence_atom_ref": ref, "evidence_atom_digest": digest})
        atom_objects[ref] = canonical_json_bytes_v1(atom)
        selected_sources[source.source_object_ref] = source
    try:
        frozen_claims = validate_evaluation_claims_v1(
            [{"claim_ref": item["claim_ref"], "normalized_claim": item["normalized_claim"],
              "required_evidence_atom_refs": item["required_evidence_atom_refs"],
              "prohibited_evidence_atom_refs": [], "numeric_tuple_ordinals": item["numeric_tuple_ordinals"]}
             for item in claims], numeric_tuples, set(selected_refs),
        )
    except KnowledgeContractError:
        raise KnowledgeContractError("evaluation_development_case_invalid") from None
    required_refs = {ref for claim in frozen_claims for ref in json_array(claim["required_evidence_atom_refs"])}
    if required_refs != set(selected_refs):
        raise KnowledgeContractError("evaluation_development_case_evidence_invalid")
    for numeric in numeric_tuples:
        if not set(json_array(json_object(dict(numeric.to_object()))["evidence_atom_refs"])) <= set(selected_refs):
            raise KnowledgeContractError("evaluation_development_case_evidence_invalid")
    scenarios = json_array(manifest["user_access_scenarios"])
    if len(scenarios) != 1:
        raise KnowledgeContractError("evaluation_development_case_authority_invalid")
    scenario = json_object(scenarios[0])
    sources = tuple(selected_sources[ref] for ref in sorted(selected_sources))
    formats = sorted({item.file_format for item in sources})
    shapes = set(evidence_shapes.values())
    cohorts: dict[str, list[str]] = {
        "audience_kind": [context.audience_kind], "authorization_state": ["authorized"],
        "query_route": [query_route.value], "file_format": formats,
        "content_shape": ["mixed_structure" if len(shapes) > 1 else next(iter(shapes))],
        "result_status": ["sufficient"], "numeric_type": ["numeric" if numeric_tuples else "non_numeric"],
        "source_state": ["current"], "query_complexity": [item.value for item in query_complexity],
    }
    sample: dict[str, object] = {
        "sample_ref": sample_ref, "query_text": query_text, "user_replies": [],
        "scope_binding": {
            "space_ref": context.space_ref, "audience_kind": context.audience_kind,
            "use_context": context.use_context,
            "user_access_scenario_ref": scenario["user_access_scenario_ref"],
            "authorization_expectation": "allow", "selected_source_refs": [sources[0].source_ref],
            "space_expectation": {"allowed_space_refs": [context.space_ref], "rejected_space_refs": []},
        },
        "expected_route": query_route.value, "expected_time_intent": "current",
        "expected_retrieval_status": "sufficient", "expected_retrieval_reason_code": "acceptable_evidence_bundle",
        "expected_answer_status": "sufficient", "expected_answer_reason_code": "acceptable_evidence_bundle",
        "acceptable_evidence_bundles": [{
            "bundle_ref": sample_ref,
            "required_groups": [{"group_ref": sample_ref, "acceptable_atom_refs": list(selected_refs),
                                 "minimum_match_count": len(selected_refs)}],
            "required_evidence_atom_refs": [],
            "optional_evidence_atom_refs": [], "prohibited_evidence_atom_refs": [],
        }],
        "claims": frozen_claims, "conflict_groups": [],
        "numeric_tuples": [dict(item.to_object()) for item in numeric_tuples],
        "refusal_basis": None, "gold_generation_fixture": {"evidence_atom_refs": list(selected_refs)},
        "axis_codes": sorted(EVALUATION_AXES_V1),
        "relevance_grades": {ref: 3 for ref in selected_refs},
    }
    atom_rows.sort(key=lambda row: reference_text(json_object(row)["evidence_atom_ref"]))
    sample_raw = _append_development_sample(manifest, sample, cohorts, sources)
    samples[sample_ref] = sample_raw
    atoms.update(atom_objects)
    prepared = prepare_evaluation_dataset_definition_v1(
        manifest_canonical_bytes=canonical_json_bytes_v1(manifest), sample_objects=samples,
        evidence_atom_objects=atoms, qualification_canonical_bytes=None,
        source_preparations=definition.source_preparations, counterpart_manifests=(),
        counterpart_dataset_bindings=(), expected_context=context,
    )
    new_refs = {sample_ref, *atom_objects}
    return PreparedEvaluationDatasetV1(prepared.definition,
        {item.content_digest: (sample_raw if item.object_ref == sample_ref else atom_objects[item.object_ref])
         for item in prepared.definition.objects if item.object_ref in new_refs}, definition)


def merge_evaluation_draft_v1(
    base: EvaluationDatasetDefinitionV1, additions: PreparedEvaluationDatasetV1 | None, *,
    context: EvaluationDatasetContextV1, created_at: str,
) -> PreparedEvaluationDatasetV1:
    """按实际来源依赖保留已有标准，只合入覆盖缺口；不重新读取或改写未变化样本正文。

    完整资格证据有自己的划分与组间证明，不能由日常拟稿悄悄改写。
    多来源样本只有全部依赖仍在采用集合内才保留；正文读取继续独立核对当前权限。
    """
    old = read_evaluation_manifest_v1(base.manifest_canonical_bytes)
    if (old["dataset_role"] != "version_evaluation" or base.counterpart_dataset_bindings
            or json_object(old["split_and_near_duplicate_result"])["rules"] is not None
            or any(item.kind not in {EvaluationObjectKindV1.SAMPLE, EvaluationObjectKindV1.EVIDENCE_ATOM}
                   for item in base.objects)):
        raise KnowledgeContractError("evaluation_preparation_qualified_dataset_requires_review")
    versions = {source.source_version_ref for source in context.source_objects}
    retained = tuple(item for item in base.objects if versions.issuperset(item.source_version_refs))
    if (additions is None and len(retained) == len(base.objects)
            and old["source_dependencies_digest"] == context.source_dependencies_digest):
        return PreparedEvaluationDatasetV1(base, {}, base)
    extra = None if additions is None else read_evaluation_manifest_v1(additions.definition.manifest_canonical_bytes)
    if extra is not None and any(extra[key] != old[key] for key in
                                 ("dataset_ref", "space_ref", "dataset_role", "audience_kind", "data_basis")):
        raise KnowledgeContractError("evaluation_preparation_input_changed")
    if (len(json_array(old["user_access_scenarios"])) != 1
            or (extra is not None and extra["user_access_scenarios"] != old["user_access_scenarios"])):
        raise KnowledgeContractError("evaluation_preparation_scenarios_require_review")
    samples = {item.object_ref for item in retained if item.kind is EvaluationObjectKindV1.SAMPLE}
    atoms = {item.object_ref for item in retained if item.kind is EvaluationObjectKindV1.EVIDENCE_ATOM}
    for inventory, reference, allowed in (
        ("samples", "sample_ref", samples), ("evidence_atoms", "evidence_atom_ref", atoms),
    ):
        members = [row for row in map(json_object, json_array(old[inventory])) if row[reference] in allowed]
        if extra is not None:
            members.extend(json_object(row) for row in json_array(extra[inventory]))
        old[inventory] = sorted(members, key=lambda row: reference_text(row[reference]))
    cohorts = json_object(old["cohort_inventory"])
    for dimension, group_rows in cohorts.items():
        groups = json_object(group_rows)
        for member, refs in groups.items():
            selected = {reference_text(ref) for ref in json_array(refs) if ref in samples}
            if extra is not None:
                selected.update(reference_text(ref) for ref in json_array(json_object(
                    json_object(extra["cohort_inventory"])[dimension])[member]))
            groups[member] = sorted(selected)
    split = json_object(old["split_and_near_duplicate_result"])
    assignments = [row for row in map(json_object, json_array(split["assignments"])) if row["sample_ref"] in samples]
    if extra is not None:
        additions_split = json_object(extra["split_and_near_duplicate_result"])
        assignments.extend(json_object(row) for row in json_array(additions_split["assignments"]))
    split["assignments"] = sorted(assignments, key=lambda row: reference_text(row["sample_ref"]))
    old["governance_record_refs"] = list(context.governance_record_refs)
    old["source_dependencies_digest"] = context.source_dependencies_digest
    old["created_at"] = created_at
    old.pop("dataset_identity_digest")
    old["dataset_identity_digest"] = content_digest(canonical_json_bytes_v1(old))
    references = retained + (() if additions is None else additions.definition.objects)
    preparations = tuple(EvaluationSourcePreparationV1(
        source.source_object_ref, source.source_version_ref, source.source_family_ref,
        source.source_object_digest, source.frozen_dataset_role) for source in context.source_objects)
    header = json_object(decode_canonical_json_object_v1(base.canonical_bytes, field_name="evaluation_definition"))
    header["dataset_manifest"] = old
    header["objects"] = [
        item.to_object() for item in sorted(references, key=lambda item: (item.kind.value, item.object_ref))]
    header["source_preparations"] = [asdict(item) for item in preparations]
    revised = EvaluationDatasetDefinitionV1.from_canonical_bytes(canonical_json_bytes_v1(header))
    return PreparedEvaluationDatasetV1(revised, {} if additions is None else additions.objects, base)
