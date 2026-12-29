"""自然答复评阅绑定完整正文和实际来源，内容或失败事实变化必须可见。"""

import asyncio
import json
import struct
from dataclasses import replace
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest

from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.tasks.models import SourceCitation, TaskAnswer
from agent_contracts.tasks.outputs import markdown_output
from knowledge_base.adapters.evaluation.control_channel import _read_frame, _write_frame
from knowledge_base.evaluation.axis_result import (
    EvaluationAxisResultV1,
    EvaluationClaimCountsV1,
    EvaluationNumericCountsV1,
)
from knowledge_base.evaluation.evidence import EvaluationEvidenceObservationV1
from knowledge_base.evaluation.records import (
    EvaluationRecordedAxisV1,
    read_evaluation_review_material_v1,
    read_evaluation_review_v1,
)
from knowledge_base.evaluation.review import (
    EvaluationReviewTargetV1,
    EvaluationReviewV1,
    EvaluationTaskEvidenceV1,
    evaluation_review_changes_v1,
    form_task_evaluation_review_v1,
)
from tests.unit.knowledge_base.agent_tools.query_support import _NOW, _uuid
from tests.unit.knowledge_base.evaluation._evaluation_dataset_test_support import _load
from tests.unit.knowledge_base.evaluation._evaluation_end_to_end_test_support import _GoldQuery


def test_review_method_requires_current_fields_and_binds_agent_identity() -> None:
    """持久评阅缺少方式或代理字段即拒绝，执行方式和代理身份参与幂等输入。"""
    target = EvaluationReviewTargetV1(_uuid(1), "end_to_end", *("sha256:" + "a" * 64,) * 4, 1, 1, 0)
    review = EvaluationReviewV1(target, "authorized_account", _NOW,
        EvaluationClaimCountsV1(1, 1, 0, 1, 1), EvaluationNumericCountsV1(0, 0),
        review_method="human", review_agent=None, reviewer_identity_source="workbench")
    current = review.to_object()
    assert current["review_method"] == "human" and "review_agent" in current
    assert read_evaluation_review_v1(current) == review
    for field in ("review_method", "review_agent"):
        with pytest.raises(KnowledgeContractError, match="evaluation_review_record_invalid"):
            read_evaluation_review_v1({key: value for key, value in current.items() if key != field})
    for method, agent in (("agent", None), ("human", "executor"), (None, "executor")):
        with pytest.raises(KnowledgeContractError):
            read_evaluation_review_v1({**current, "review_method": method, "review_agent": agent})
    agent_record = read_evaluation_review_v1({
        **current, "review_method": "agent", "review_agent": "independent_reviewer",
    })
    human_record = read_evaluation_review_v1({**current, "review_method": "human", "review_agent": None})
    assert agent_record.reviewer_ref == human_record.reviewer_ref == "authorized_account"
    assert agent_record.review_agent == "independent_reviewer" and human_record.review_agent is None
    assert agent_record.to_object() != human_record.to_object()


def test_task_review_identity_preserves_all_output_and_current_source_content() -> None:
    """自然回答与实际片段直接参与摘要；代理评阅盘点所有事实而非模型声明数。"""
    source, sample = _GoldQuery(deny=False).source, _load().samples[0]
    evidence = tuple(EvaluationTaskEvidenceV1(f"step:{index}", EvaluationEvidenceObservationV1(
        _uuid(1), item.source_ref, item.source_version_ref, item.material_ref, item.locator,
        item.content_digest, item.business_time, material.acl_policy.acl_policy_digest,
    ), item.content) for index, (item, material) in enumerate(
        zip(source.evidence, source.materials[:2], strict=True)))
    citations = tuple(SourceCitation(citation_id=item.citation_id, source_ref=item.identity.source_ref,
        source_version_ref=item.identity.source_version_ref, locator="真实定位", quote=item.content,
        content_digest=item.identity.content_identity_digest) for item in evidence)
    answer = TaskAnswer(outputs=(markdown_output("两份资料分别说明事实甲与事实乙。"),), citations=citations)
    before = form_task_evaluation_review_v1(sample, "end_to_end", answer, evidence)
    same = form_task_evaluation_review_v1(sample, "end_to_end", answer, evidence)
    assert before == same and before.target.declared_claim_count == 0
    assert read_evaluation_review_material_v1(before.to_object()) == before
    changed_answer = form_task_evaluation_review_v1(sample, "end_to_end",
        replace(answer, outputs=(markdown_output("事实已改变"),)), evidence)
    assert evaluation_review_changes_v1(before.target, changed_answer.target) == ("generated_output_changed",)
    changed_source = (replace(evidence[0], identity=replace(evidence[0].identity, source_version_ref=_uuid(3000))),
                      *evidence[1:])
    changed = form_task_evaluation_review_v1(sample, "end_to_end", answer, changed_source)
    assert evaluation_review_changes_v1(before.target, changed.target) == ("evaluation_evidence_changed",)
    renewed = tuple(replace(item, identity=replace(item.identity, acl_policy_digest="sha256:" + "9" * 64))
                    for item in evidence)
    assert form_task_evaluation_review_v1(sample, "end_to_end", answer, renewed).target == before.target
    review = EvaluationReviewV1(before.target, "reviewer", _NOW, EvaluationClaimCountsV1(2, 2, 0, 1, 1),
        EvaluationNumericCountsV1(0, 0), review_method="agent", review_agent="independent_reviewer",
        reviewer_identity_source="workbench")
    assert read_evaluation_review_v1(review.to_object()) == review
    tampered = before.to_object()
    evidence_object = tampered["evidence"]
    assert isinstance(evidence_object, dict)
    evidence_rows = evidence_object["evidence"]
    assert isinstance(evidence_rows, list) and isinstance(evidence_rows[0], dict)
    evidence_rows[0]["content"] = "替换正文"
    with pytest.raises(KnowledgeContractError):
        read_evaluation_review_material_v1(tampered)


@pytest.mark.parametrize("evidence_count", (0, 64, 961))
def test_task_record_and_control_channel_preserve_all_actual_evidence(evidence_count: int) -> None:
    """无来源答复与超过一次检索容量的实际资料均完整往返，不伪造或截掉证据。"""
    source, sample = _GoldQuery(deny=False).source, _load().samples[0]
    item, material = source.evidence[0], source.materials[0]
    identity = EvaluationEvidenceObservationV1(_uuid(1), item.source_ref, item.source_version_ref,
        item.material_ref, item.locator, item.content_digest, item.business_time, material.acl_policy.acl_policy_digest)
    excerpt = "真实片段" * (200 if evidence_count > 64 else 2000)
    evidence = tuple(EvaluationTaskEvidenceV1(f"step:{index}", identity, excerpt)
                     for index in range(evidence_count))
    answer = TaskAnswer(outputs=(markdown_output("资料不足，需要继续明确问题。"),))
    review = form_task_evaluation_review_v1(sample, "end_to_end", answer, evidence)
    row = EvaluationAxisResultV1(sample.sample_ref, "end_to_end", "completed", None, None, None, None,
                                (), None, None, None, None, True, (), ())
    record = EvaluationRecordedAxisV1(row, review)
    raw = record.canonical_bytes()
    assert (len(raw) > 1024 * 1024) == bool(evidence_count)
    assert EvaluationRecordedAxisV1.from_canonical_bytes(raw) == record

    async def roundtrip() -> None:
        """仅替换字节输送，实际帧长度、编码与记录读取保持真实。"""
        sent = bytearray()
        writer = SimpleNamespace(write=sent.extend, drain=AsyncMock())
        # 故障注入替身：内存 sink 只有 write/drain，没有 StreamWriter 的传输属性，用于构造真实帧字节。
        await _write_frame(cast(asyncio.StreamWriter, writer), {"action": "save_axis", "record": json.loads(raw)})
        reader = asyncio.StreamReader()
        reader.feed_data(sent)
        reader.feed_eof()
        decoded = await _read_frame(reader)
        assert decoded["record"] == json.loads(raw)
        oversized = asyncio.StreamReader()
        oversized.feed_data(struct.pack("!I", 33 * 1024 * 1024))
        with pytest.raises(KnowledgeContractError, match="evaluation_control_frame_invalid"):
            await _read_frame(oversized)

    asyncio.run(roundtrip())
