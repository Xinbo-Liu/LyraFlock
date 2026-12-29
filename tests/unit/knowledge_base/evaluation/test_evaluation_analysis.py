"""固定候选的真实资料与重授权链回归；数据库、文件和时钟由明确外部 I/O fixture 提供。"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import timedelta

import pytest

from agent_contracts.knowledge.analysis import (
    FrozenKnowledgeAnalysisAccessSnapshotV1,
    KnowledgeAnalysisFailure,
    KnowledgeAnalysisFailureCode,
)
from agent_contracts.knowledge.documents import DocumentSelectionReason
from agent_contracts.knowledge.query_result import KnowledgeResultReason
from agent_contracts.knowledge.reauthorization import (
    CommitRecoveryReauthorizationRequestV1,
    FinalizationReauthorizationRequestV1,
    HistoryReauthorizationRequestV1,
    KnowledgeCommitAuthorizationBindingsV1,
    KnowledgeCommitContentBindingV1,
    KnowledgeHistoricalEvidenceBindingV1,
    KnowledgeHistoricalMaterialBindingV1,
    KnowledgeReauthorizationStatus,
)
from knowledge_base.domain.query.models import KnowledgeQueryFailure
from tests.unit.knowledge_base.evaluation._evaluation_analysis_test_support import _CandidateIO
from tests.unit.knowledge_base.query._knowledge_query_service_test_support import _BODY, _NOW, _ref, _request, _row


async def _freeze(io: _CandidateIO) -> FrozenKnowledgeAnalysisAccessSnapshotV1:
    request = _request()
    return await io.analysis.freeze_analysis(
        scope=request.knowledge_scope, snapshot=request.current_user_access_snapshot,
        source_refs=(_ref(100),), deadline_boottime_ns=20_000_000_000)


def test_candidate_scope_catalog_and_body_keep_original_version(monkeypatch: pytest.MonkeyPatch) -> None:
    """同名当前版本存在时，消息范围、目录、完整原文和读取前后 guard 仍只采用原候选。"""
    async def scenario() -> None:
        io = _CandidateIO(monkeypatch)
        await io.initialize()
        request = _request()
        resolved = await io.session.resolve_message_scope(
            space_ref=_ref(1), organization_context_ref="org-one", deadline=request.caller_deadline)
        assert resolved.scope == request.knowledge_scope
        choices = await io.session.analysis.list_documents(
            scope=request.knowledge_scope, snapshot=request.current_user_access_snapshot,
            source_refs=(), deadline_boottime_ns=20_000_000_000)
        assert [(choice.source_ref, choice.source_version_ref) for choice in choices] == [(_ref(100), _ref(101))]
        assert choices[0].material_refs == tuple(row.record_ref for row in io.world.materials)
        assert choices[0].access_revision == 1
        assert choices[0].knowledge_version_ref == io.target.knowledge_version_ref
        authority = await _freeze(io)
        assert authority.knowledge_version_ref == io.target.knowledge_version_ref
        assert authority.attempt_ref == _ref(3)
        assert authority.retrieval_manifest_digest == io.target.retrieval_manifest_digest
        ranges = tuple([item async for item in io.analysis.analysis_ranges(
            authority=authority, deadline_boottime_ns=20_000_000_000)])
        unit = await io.analysis.read_document_window(authority=authority, original_range=ranges[0],
                                                    character_start=0, character_limit=16000,
                                                    deadline_boottime_ns=20_000_000_000)
        assert unit.text == _BODY
        assert io.world.calls.count("body") == 1
        assert io.checked_under_guard >= 3
        assert io.guards == io.world.metadata_depth == 0
        catalog_call = next(args for sql, args in io.calls if sql.startswith("WITH members AS MATERIALIZED"))
        assert catalog_call[:2] == (_ref(4), _ref(2))

    asyncio.run(scenario())


@pytest.mark.parametrize("fault", ("valid", "wrong_source"))
def test_candidate_supplements_keep_exact_document_read(monkeypatch: pytest.MonkeyPatch, fault: str) -> None:
    """同源补充版本可共同封存；具名读取保持原文件，错误来源配对不能读取正文。"""
    async def scenario() -> None:
        io = _CandidateIO(monkeypatch, supplements=True)
        if fault == "wrong_source":
            io.directory_source = _ref(110)
        await io.initialize()
        request = _request()
        if fault == "wrong_source":
            with pytest.raises(KnowledgeAnalysisFailure) as failure:
                await io.session.analysis.list_documents(
                    scope=request.knowledge_scope, snapshot=request.current_user_access_snapshot,
                    source_refs=(), name="Wind_HPC_部署手册.docx", deadline_boottime_ns=20_000_000_000)
            assert failure.value.code is KnowledgeAnalysisFailureCode.INTEGRITY_FAILED
            assert "body" not in io.world.calls
        else:
            choices = await io.session.analysis.list_documents(
                scope=request.knowledge_scope, snapshot=request.current_user_access_snapshot,
                source_refs=(), name="Wind_HPC_部署手册.docx", deadline_boottime_ns=20_000_000_000)
            assert [(item.source_ref, item.source_version_ref) for item in choices] == [(_ref(100), _ref(101))]
            assert choices[0].material_refs == (_ref(1000),)
            rechecked = await io.session.analysis.describe_documents(
                scope=request.knowledge_scope, snapshot=request.current_user_access_snapshot,
                source_refs=(_ref(100),), source_version_refs=(_ref(101),),
                canonical_document_refs=(_ref(103),), deadline_boottime_ns=20_000_000_000)
            assert rechecked == choices
            version_queries = [args for sql, args in io.calls
                               if sql.startswith("WITH members AS MATERIALIZED") and args[4]]
            assert version_queries[-1][4:6] == ([_ref(101)], [_ref(101)])
            selected = await io.session.analysis.resolve_documents(
                scope=request.knowledge_scope, snapshot=request.current_user_access_snapshot,
                source_refs=(), names=("Wind_HPC_部署手册.docx",), deadline_boottime_ns=20_000_000_000)
            assert selected.reason is DocumentSelectionReason.MATCHED
            authority = selected.authority
            assert authority is not None
            assert [(item.source_ref, item.source_version_ref, item.canonical_document_ref)
                    for item in authority.materials] == [(_ref(100), _ref(101), _ref(103))]
            ranges = tuple([item async for item in io.analysis.analysis_ranges(
                authority=authority, deadline_boottime_ns=20_000_000_000)])
            assert len(ranges) == 1
            unit = await io.analysis.read_document_window(
                authority=authority, original_range=ranges[0], character_start=0, character_limit=16000,
                deadline_boottime_ns=20_000_000_000)
            assert unit.text == _BODY and io.world.calls.count("body") == 1
        assert io.guards == io.world.metadata_depth == 0

    asyncio.run(scenario())


@pytest.mark.parametrize("field", ("attempt_ref", "manifest_digest", "freshness_digest", "selected_source_versions"))
def test_candidate_header_drift_never_reads_body(monkeypatch: pytest.MonkeyPatch, field: str) -> None:
    """相同知识版本下的另一构建尝试、清单或时效快照也不是原候选。"""
    async def scenario() -> None:
        io = _CandidateIO(monkeypatch)
        await io.initialize()
        io.world.header_value[field] = (
            [{"source_ref": _ref(100), "source_version_ref": _ref(999)}] if field == "selected_source_versions"
            else _ref(999) if field == "attempt_ref" else "sha256:" + "f" * 64)
        with pytest.raises(KnowledgeAnalysisFailure) as failed:
            await _freeze(io)
        assert failed.value.code is KnowledgeAnalysisFailureCode.INTEGRITY_FAILED
        assert "body" not in io.world.calls

    asyncio.run(scenario())


def test_candidate_cannot_reuse_inherited_active_source_inventory(monkeypatch: pytest.MonkeyPatch) -> None:
    """共用 SQL 驱动不保留活动目录旁路；只有候选 analysis 目录可供评测选择来源。"""
    async def scenario() -> None:
        io = _CandidateIO(monkeypatch)
        await io.initialize()
        async with io.candidate.session(deadline_boottime_ns=20_000_000_000) as session:
            before = len(io.calls)
            with pytest.raises(KnowledgeQueryFailure):
                await session.source_inventory(_request().knowledge_scope, (_ref(100),))
            assert len(io.calls) == before

    asyncio.run(scenario())


@pytest.mark.parametrize("nodes", (1, 256, 257))
def test_candidate_catalog_rejects_current_version_and_respects_current_acl(
    monkeypatch: pytest.MonkeyPatch, nodes: int,
) -> None:
    """完整目录跨页核当前 ACL；错误版本、拒权与末材料坏绑定均不形成部分目录或读取正文。"""
    async def scenario() -> None:
        io = _CandidateIO(monkeypatch, nodes=nodes)
        await io.initialize()
        request = _request()
        choices = await io.analysis.list_documents(
            scope=request.knowledge_scope, snapshot=request.current_user_access_snapshot,
            source_refs=(), deadline_boottime_ns=20_000_000_000,
        )
        assert len(choices) == 1
        assert choices[0].material_refs == tuple(row.record_ref for row in io.world.materials)
        io.directory_version = _ref(999)
        with pytest.raises(KnowledgeAnalysisFailure) as failed:
            await io.analysis.list_documents(
                scope=request.knowledge_scope, snapshot=request.current_user_access_snapshot,
                source_refs=(), deadline_boottime_ns=20_000_000_000,
            )
        assert failed.value.code is KnowledgeAnalysisFailureCode.INTEGRITY_FAILED
        io.directory_version = _ref(101)
        io.deny_directory = True
        assert await io.analysis.list_documents(
            scope=request.knowledge_scope, snapshot=request.current_user_access_snapshot,
            source_refs=(), deadline_boottime_ns=20_000_000_000,
        ) == ()
        io.deny_directory = False
        last = io.world.materials[-1]
        value = last.to_object()
        binding = value["binding"]
        assert isinstance(binding, dict)
        binding["acl_policy_ref"] = _ref(999)
        io.world.materials[-1] = _row(last.record_kind, last.record_ref, value)
        with pytest.raises(KnowledgeAnalysisFailure) as failed:
            await io.analysis.list_documents(
                scope=request.knowledge_scope, snapshot=request.current_user_access_snapshot,
                source_refs=(), deadline_boottime_ns=20_000_000_000,
            )
        assert failed.value.code is KnowledgeAnalysisFailureCode.INTEGRITY_FAILED
        assert "body" not in io.world.calls
        assert io.guards == io.world.metadata_depth == 0

    asyncio.run(scenario())


@pytest.mark.parametrize("fault", ("target_changed", "revoked", "closed", "foreign_authority", "foreign_attempt"))
def test_candidate_frozen_read_fails_before_body(monkeypatch: pytest.MonkeyPatch, fault: str) -> None:
    """冻结对象不保留读取权；关闭、撤权或候选变化后不能继续读正文或回退活动版本。"""
    async def scenario() -> None:
        io = _CandidateIO(monkeypatch)
        await io.initialize()
        authority = await _freeze(io)
        if fault == "target_changed":
            io.context["state_revision"] = 2
        elif fault == "revoked":
            io.world.guard_status = "revoked"
        elif fault == "closed":
            io.session.close()
        elif fault == "foreign_authority":
            authority = replace(authority, knowledge_version_ref=_ref(999))
        else:
            authority = replace(authority, attempt_ref=_ref(999))
        with pytest.raises((KnowledgeAnalysisFailure, ValueError)) as failed:
            _ = [item async for item in io.analysis.analysis_ranges(
                authority=authority, deadline_boottime_ns=20_000_000_000)]
        if fault == "revoked":
            assert isinstance(failed.value, KnowledgeAnalysisFailure)
            assert failed.value.code is KnowledgeAnalysisFailureCode.REVOKED
        assert "body" not in io.world.calls

    asyncio.run(scenario())


async def _requests(
    io: _CandidateIO,
) -> dict[str, FinalizationReauthorizationRequestV1 | HistoryReauthorizationRequestV1
           | CommitRecoveryReauthorizationRequestV1]:
    """请求绑定来自同正式查询与重授权算法；测试不手填允许结论或派生身份。"""
    original = _request("本期公开说明")
    basis = (await io.world.service().query(original)).finalization_basis
    assert basis is not None
    final = FinalizationReauthorizationRequestV1(
        original.knowledge_scope, original.current_user_access_snapshot, original.caller_deadline, basis)
    fresh = await io.world.service().reauthorize(final)
    assert fresh.status is KnowledgeReauthorizationStatus.ALLOWED
    materials = tuple(KnowledgeHistoricalMaterialBindingV1(
        item.source_ref, item.source_version_ref, item.material_ref, item.acl_policy) for item in fresh.materials)
    by_material = {item.material_ref: item for item in materials}
    history = HistoryReauthorizationRequestV1(
        original.knowledge_scope, original.current_user_access_snapshot, original.caller_deadline,
        _ref(1), _ref(2), 1, tuple(KnowledgeHistoricalEvidenceBindingV1(
            by_material[item.material.material_ref], ordinal, f"CIT-{ordinal:02}",
            item.evidence_unit_ref, item.unit_identity_digest)
            for ordinal, item in enumerate(fresh.evidence_bindings, 1)))
    recovery = CommitRecoveryReauthorizationRequestV1(
        original.knowledge_scope, original.current_user_access_snapshot, original.caller_deadline,
        _ref(1), _ref(2), 1, _NOW - timedelta(seconds=1), KnowledgeCommitAuthorizationBindingsV1(
            materials, tuple(KnowledgeCommitContentBindingV1(
                item.material.material_ref, item.evidence_unit_ref, item.unit_identity_digest,
                item.content_digest, item.byte_range) for item in fresh.evidence_bindings), ()))
    return {"finalization": final, "history": history, "commit_recovery": recovery}


@pytest.mark.parametrize("purpose", ("finalization", "history", "commit_recovery"))
def test_candidate_reauthorization_preserves_purpose_and_source_bindings(
    monkeypatch: pytest.MonkeyPatch, purpose: str,
) -> None:
    """历史与提交恢复走原用途和原来源对，复用正式授权核心，不改写成提交新答案。"""
    async def scenario() -> None:
        io = _CandidateIO(monkeypatch)
        await io.initialize()
        request = (await _requests(io))[purpose]
        io.world.calls.clear()
        result = await io.session.reauthorize_candidate(request)
        assert result.status is KnowledgeReauthorizationStatus.ALLOWED
        result.verify_for(request)
        args = next(args for sql, args in io.calls if "read_evaluation_reauthorization_v1" in sql)
        assert len(args) == 7 and isinstance(args[0], str) and isinstance(args[4], str)
        assert json.loads(args[0]) == json.loads(io.target.canonical_bytes())
        assert args[2] == purpose
        assert args[3] == (request.basis.query_plan.access_revision
                           if isinstance(request, FinalizationReauthorizationRequestV1)
                           else request.access_revision_at_commit)
        materials = json.loads(args[4])
        assert [item["material_ref"] for item in materials] == [_ref(102), _ref(112)]
        assert [item["source_version_ref"] for item in materials] == (
            [None, None] if purpose == "finalization" else [_ref(101), _ref(111)])
        assert "body" not in io.world.calls

    asyncio.run(scenario())


@pytest.mark.parametrize("field", ("space_ref", "knowledge_version_ref", "access_revision_at_commit"))
def test_candidate_reauthorization_rejects_rebinding_before_metadata(
    monkeypatch: pytest.MonkeyPatch, field: str,
) -> None:
    """相同材料绑定不能授权另一个空间、版本或尚未发生的访问修订。"""
    async def scenario() -> None:
        io = _CandidateIO(monkeypatch)
        await io.initialize()
        request = (await _requests(io))["history"]
        assert isinstance(request, HistoryReauthorizationRequestV1)
        if field == "space_ref":
            request = replace(request, space_ref=_ref(999))
        elif field == "knowledge_version_ref":
            request = replace(request, knowledge_version_ref=_ref(999))
        else:
            assert field == "access_revision_at_commit"
            request = replace(request, access_revision_at_commit=2)
        result = await io.session.reauthorize_candidate(request)
        assert result.status is KnowledgeReauthorizationStatus.INTEGRITY_ERROR
        assert not any("read_evaluation_reauthorization_v1" in sql for sql, _args in io.calls)

    asyncio.run(scenario())


@pytest.mark.parametrize("fault", ("wrong_space", "unmapped", "expired"))
def test_candidate_message_scope_preserves_original_deadline_and_mapping(
    monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    """消息范围必须来自原组织映射；错误空间或已过期限不能查询候选正文。"""
    async def scenario() -> None:
        io = _CandidateIO(monkeypatch)
        await io.initialize()
        request = _request()
        io.calls.clear()
        io.scope_available = fault != "unmapped"
        deadline = (replace(request.caller_deadline, expires_at=_NOW)
                    if fault == "expired" else request.caller_deadline)
        result = await io.session.resolve_message_scope(
            space_ref=_ref(999) if fault == "wrong_space" else _ref(1),
            organization_context_ref="org-one", deadline=deadline)
        assert result.scope is None
        assert result.reason is {
            "wrong_space": KnowledgeResultReason.INTEGRITY_FAILED,
            "unmapped": KnowledgeResultReason.SPACE_UNCONFIGURED,
            "expired": KnowledgeResultReason.DEADLINE_EXHAUSTED,
        }[fault]
        assert not any("read_evaluation_target_v1" in sql for sql, _args in io.calls)

    asyncio.run(scenario())
