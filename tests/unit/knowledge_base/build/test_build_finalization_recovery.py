"""验证构建最终采用的失效收尾、未知连接结果及无输入副作用的时效投影。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from hashlib import sha256
from typing import cast

import pytest

from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.knowledge.table import TABLE_ROW_SCHEMA_V1, table_row_bytes_v1
from knowledge_base.application.build.coverage import BuildCoverageVerifierV1
from knowledge_base.application.build.finalization import KnowledgeBuildFinalizationServiceV1
from knowledge_base.domain.build.build_inventory import VectorInventoryAccumulatorV1
from knowledge_base.domain.query.source_freshness import build_freshness_projection_v1
from knowledge_base.ports.build_attempts import BuildAttemptCompletionPort
from knowledge_base.ports.build_finalization import (
    BuildFinalizationDeferred,
    BuildFinalizationInvalidated,
    BuildFinalizationReaderPort,
    BuildFinalizationSnapshotPort,
    CanonicalEvidenceVerifierPort,
)
from knowledge_base.ports.operation_authority import OperationAuthorityGuardPortV1

_SPACE = "01940000-0000-7000-8000-000000000001"
_VERSION = "01940000-0000-7000-8000-000000000002"
_ATTEMPT = "01940000-0000-7000-8000-000000000003"
_OPERATION = "01940000-0000-7000-8000-000000000004"
_WRITER = "01940000-0000-7000-8000-000000000005"
_START = "01940000-0000-7000-8000-000000000006"
_COLLECTION = "kb_" + _SPACE.replace("-", "") + "_" + _ATTEMPT.replace("-", "")


class _Reader:
    """上下文与事务退出标志用于证明写清理发生在只读快照关闭之后。"""

    def __init__(
        self, *, failure: str | None = None, source_error: bool = False, extra_target: str | None = None,
    ) -> None:
        self.opened = False
        self.source_error = source_error
        success_targets = ("build_workspace", "writer_credential")
        kinds = list(success_targets)
        if extra_target:
            kinds.append(extra_target)
        if failure:
            kinds += ["cache", "task_workspace", "qdrant_collection", "canonical_content"]
        obligations = []
        for index, kind in enumerate(kinds):
            target = (
                _VERSION
                if kind == "canonical_content"
                else _WRITER
                if kind == "writer_credential"
                else _COLLECTION
                if kind == "qdrant_collection"
                else _ATTEMPT
            )
            ref = f"01940000-0000-7000-8000-{index + 10:012d}"
            obligations.append(
                {
                    "obligation_ref": ref,
                    "target_kind": kind,
                    "target_ref": target,
                    "state": "succeeded",
                    "outbox_state": "succeeded",
                    "terminal_reason_code": (
                        failure if failure and kind not in success_targets else "successful_index_finalization"
                    ),
                    "server_verified_result": {
                        "obligation_ref": ref,
                        "target_kind": kind,
                        "target_ref": target,
                        "target_absent": True,
                    },
                }
            )
        self.context: Mapping[str, object] = {
            "attempt": {
                "attempt_ref": _ATTEMPT,
                "space_ref": _SPACE,
                "knowledge_version_ref": _VERSION,
                "created_operation_ref": _OPERATION,
                "state": "revoking",
                "collection_ref": _COLLECTION,
                "writer_credential_ref": _WRITER,
                "worker_start_ref": _START,
                "started_at": "2026-09-07T00:00:00Z",
                "credential_expires_at": "2026-09-08T00:00:00Z",
                "heartbeat_boottime_ns": 100,
            },
            "knowledge_version": {"knowledge_version_ref": _VERSION, "space_ref": _SPACE, "built_access_revision": 1},
            "space": {"state": "active" if source_error else "closing", "access_revision": 2},
            "writer_revoke_tasks": [
                {
                    "state": "succeeded",
                    "payload": {
                        "action_code": "writer_credential_revoke",
                        "attempt_ref": _ATTEMPT,
                        "collection_ref": _COLLECTION,
                        "writer_credential_ref": _WRITER,
                        "target_ref": _WRITER,
                        "terminal_reason_code": "successful_index_finalization",
                        "server_verified_result": {
                            "qdrant_record_count": "1",
                            "writer_credential_negative_probe_verified": True,
                            "attempt_ref": _ATTEMPT,
                            "collection_ref": _COLLECTION,
                        },
                    },
                }
            ],
            "cleanup_obligations": obligations,
        }

    @asynccontextmanager
    async def open_snapshot(self, **identity: str) -> AsyncIterator[BuildFinalizationSnapshotPort]:
        assert identity == {"operation_ref": _OPERATION, "attempt_ref": _ATTEMPT}
        self.opened = True
        try:
            # 故障注入替身：最小快照只支持早期失效分支，意外访问后续分页将直接失败。
            yield cast(BuildFinalizationSnapshotPort, self)
        finally:
            self.opened = False

    async def evidence(self) -> AsyncIterator[Mapping[str, object]]:
        if self.source_error:
            raise BuildFinalizationInvalidated("build_governance_review_universe_changed")
        yield {}


class _Completion:
    """记录正式写调用，并拒绝只读快照尚未退出时抢先写入。"""

    def __init__(self, reader: _Reader) -> None:
        self.reader = reader
        self.calls: list[tuple[str, Mapping[str, object]]] = []

    async def request_finalization_failure(self, **values: object) -> None:
        assert not self.reader.opened
        self.calls.append(("request", values))

    async def finalize_failure(self, **values: object) -> None:
        assert not self.reader.opened
        self.calls.append(("finalize", values))


def _service(reader: object, completion: _Completion) -> KnowledgeBuildFinalizationServiceV1:
    """仅本组早期失效场景不读取规范正文，意外读入即因无实现而失败。"""

    return KnowledgeBuildFinalizationServiceV1(
        # 故障注入替身：只读快照按用例注入治理变更，验证退出事务后才写失败结果。
        reader=cast(BuildFinalizationReaderPort, reader),
        # 故障注入替身：只记录失败写调用顺序，其他成功阶段方法缺失会立即暴露误调用。
        completion=cast(BuildAttemptCompletionPort, completion),
        # 故障注入替身：没有正文实现，确保早期失败分支绝不能继续读取正文。
        canonical=cast(CanonicalEvidenceVerifierPort, object()),
        # 故障注入替身：没有覆盖实现，确保清理恢复不加载分词器或伪造覆盖成功。
        coverage_factory=lambda: cast(BuildCoverageVerifierV1, object()),
        ref_factory=lambda: _START,
        # 故障注入替身：失败清理不依赖当前账号，意外启动身份探测会直接失败。
        operation_authority=cast(OperationAuthorityGuardPortV1, object()),
    )


@pytest.mark.parametrize(
    "source_error,code",
    [(False, "build_finalization_access_changed"), (True, "build_governance_review_universe_changed")],
)
def test_revoked_candidate_invalidation_requests_failure_after_snapshot(source_error: bool, code: str) -> None:
    """空间关闭或采用资料失效才转入清理；单独推进访问修订仍须读取资料检查。"""

    reader = _Reader(source_error=source_error)
    completion = _Completion(reader)
    asyncio.run(_service(reader, completion).finalize(operation_ref=_OPERATION, attempt_ref=_ATTEMPT))
    assert len(completion.calls) == 1 and completion.calls[0][0] == "request"
    assert completion.calls[0][1]["failure_code"] == code


def test_success_revoke_record_preserves_new_failure_cleanup_reason() -> None:
    """成功撤权回执保留原原因，失败清理的新增义务决定最终失败原因。"""

    reader = _Reader(failure="build_finalization_access_changed")
    completion = _Completion(reader)
    asyncio.run(_service(reader, completion).finalize(operation_ref=_OPERATION, attempt_ref=_ATTEMPT))
    assert len(completion.calls) == 1 and completion.calls[0][0] == "finalize"
    assert completion.calls[0][1]["failure_code"] == "build_finalization_access_changed"


@pytest.mark.parametrize(("target", "expected"), [
    ("writer_revoke", "build_finalization_revoke_pending"),
    ("cleanup", "build_finalization_retirement_pending"),
    ("claimed_cleanup", "build_finalization_cleanup_pending"),
])
def test_unfinished_finalization_task_without_result_remains_not_ready(target: str, expected: str) -> None:
    """未完成任务尚无服务端结果是可恢复状态，不得登记候选失败。"""

    reader = _Reader()
    context = reader.context
    assert isinstance(context, dict)
    if target == "writer_revoke":
        tasks = context["writer_revoke_tasks"]
        assert isinstance(tasks, list) and isinstance(tasks[0], dict)
        tasks[0]["state"] = "pending"
        payload = tasks[0]["payload"]
        assert isinstance(payload, dict)
        payload["server_verified_result"] = None
    else:
        obligations = context["cleanup_obligations"]
        assert isinstance(obligations, list) and isinstance(obligations[0], dict)
        item = obligations[0]
        state = "running" if target == "claimed_cleanup" else "pending"
        item.update(state=state, outbox_state=state, server_verified_result=None)
    completion = _Completion(reader)

    with pytest.raises(BuildFinalizationDeferred) as failed:
        asyncio.run(_service(reader, completion).finalize(operation_ref=_OPERATION, attempt_ref=_ATTEMPT))

    assert str(failed.value) == expected
    assert completion.calls == []


@pytest.mark.parametrize("damage", [
    "wrong_target", "missing", "duplicate", "unknown_kind", "cache", "snapshot_staging",
])
def test_pending_revoke_cannot_hide_wrong_cleanup_identity(damage: str) -> None:
    reader = _Reader(extra_target=damage if damage in {"cache", "snapshot_staging"} else None)
    context = reader.context
    assert isinstance(context, dict)
    tasks = context["writer_revoke_tasks"]
    obligations = context["cleanup_obligations"]
    assert isinstance(tasks, list) and isinstance(tasks[0], dict)
    assert isinstance(obligations, list) and isinstance(obligations[0], dict)
    tasks[0]["state"] = "pending"
    if damage == "wrong_target":
        obligations[0]["target_ref"] = _VERSION
    elif damage == "missing":
        obligations.pop()
    elif damage == "duplicate":
        obligations.append(dict(obligations[0]))
    elif damage == "unknown_kind":
        obligations[0]["target_kind"] = "unexpected"
    completion = _Completion(reader)
    with pytest.raises(KnowledgeContractError, match="build_finalization_cleanup_identity_mismatch"):
        asyncio.run(_service(reader, completion).finalize(operation_ref=_OPERATION, attempt_ref=_ATTEMPT))
    assert completion.calls == []


@pytest.mark.parametrize(("damage", "expected"), [
    ("failed_cleanup", "build_finalization_cleanup_failed"),
    ("missing_proof", "build_finalization_record_invalid"),
])
def test_pending_revoke_cannot_hide_broken_cleanup_result(damage: str, expected: str) -> None:
    """撤权在途仅允许未完成义务等待，不能遮蔽已经失败或缺证明的义务。"""

    reader = _Reader()
    context = reader.context
    assert isinstance(context, dict)
    tasks = context["writer_revoke_tasks"]
    obligations = context["cleanup_obligations"]
    assert isinstance(tasks, list) and isinstance(tasks[0], dict)
    assert isinstance(obligations, list) and isinstance(obligations[0], dict)
    tasks[0]["state"] = "pending"
    if damage == "failed_cleanup":
        obligations[0].update(state="failed", outbox_state="failed", server_verified_result=None)
    else:
        obligations[0]["server_verified_result"] = None
    completion = _Completion(reader)
    with pytest.raises(KnowledgeContractError, match=expected):
        asyncio.run(_service(reader, completion).finalize(operation_ref=_OPERATION, attempt_ref=_ATTEMPT))
    assert completion.calls == []


@pytest.mark.parametrize("target", ["writer_revoke", "cleanup"])
def test_succeeded_finalization_task_without_result_still_fails_closed(target: str) -> None:
    """任务已标成功却缺服务端核验结果是记录损坏，不能按未就绪继续等待。"""

    reader = _Reader()
    context = reader.context
    assert isinstance(context, dict)
    if target == "writer_revoke":
        tasks = context["writer_revoke_tasks"]
        assert isinstance(tasks, list) and isinstance(tasks[0], dict)
        payload = tasks[0]["payload"]
        assert isinstance(payload, dict)
        payload["server_verified_result"] = None
    else:
        obligations = context["cleanup_obligations"]
        assert isinstance(obligations, list) and isinstance(obligations[0], dict)
        obligations[0]["server_verified_result"] = None
    completion = _Completion(reader)

    with pytest.raises(KnowledgeContractError) as failed:
        asyncio.run(_service(reader, completion).finalize(operation_ref=_OPERATION, attempt_ref=_ATTEMPT))

    assert str(failed.value) == "build_finalization_record_invalid"
    assert completion.calls == []


@pytest.mark.parametrize(("observed_count", "table_mode"), [
    ("1", None), ("2", None), (1, None), ("1", "projected"), ("1", "raw"), ("1", "wrong_stored"),
])
def test_finalization_distinguishes_wire_count_from_real_inventory_mismatch(
    observed_count: object, table_mode: str | None,
) -> None:
    """规范文本计数进入正文核验；真实数量差异转失败；格式异常保留原候选待处理。"""
    row = {
        "evidence_unit_ref": "01940000-0000-7000-8000-000000000020",
        "material_ref": "01940000-0000-7000-8000-000000000021",
        "source_ref": "01940000-0000-7000-8000-000000000022",
        "attempt_ref": _ATTEMPT, "knowledge_version_ref": _VERSION,
        "unit_kind": "prose", "unit_ordinal": 0, "token_count": 1,
        "stable_locator_ref": "document:0", "parent_stable_locator_ref": "document",
        "token_range": {"start_token": 0, "end_token_exclusive": 1},
        "content_byte_range": {"start_byte": 0, "end_byte_exclusive": 3},
        "content_object_ref": "sha256:" + "a" * 64,
        **{name + "_hex": "a" * 64 for name in (
            "content_digest", "unit_identity_digest", "required_relations_digest", "point_write_digest",
            "retrieval_input_digest",
        )},
    }
    raw = b""
    input_digest = "sha256:" + "a" * 64
    if table_mode is not None:
        raw = table_row_bytes_v1({
            "schema": TABLE_ROW_SCHEMA_V1, "source_digest": "sha256:" + "a" * 64,
            "sheet": "Data", "sheet_ordinal": 1, "row_start": 1, "row_end": 1,
            "column_start": 1, "column_end": 1, "headers": [],
            "cells": [["A1", "value", None, "builtin:0", False, 1, 1]],
        })
        row.update(unit_kind="table", content_digest_hex=sha256(raw).hexdigest(),
                   content_object_ref="sha256:" + sha256(raw).hexdigest(),
                   content_byte_range={"start_byte": 0, "end_byte_exclusive": len(raw)})
        input_digest = "sha256:" + sha256(raw if table_mode == "raw" else b"Data\nvalue").hexdigest()
        row["retrieval_input_digest_hex"] = sha256(raw if table_mode == "wrong_stored" else b"Data\nvalue").hexdigest()
    points = VectorInventoryAccumulatorV1(_COLLECTION)
    points.append(
        point_ref=str(row["evidence_unit_ref"]), material_ref=str(row["material_ref"]),
        source_ref=str(row["source_ref"]), unit_identity_digest="sha256:" + "a" * 64,
        dense_input_digest=input_digest, lexical_input_digest=input_digest,
        required_relations_digest="sha256:" + "a" * 64, point_write_digest="sha256:" + "a" * 64,
    )
    _, projection, writes = points.result()

    class InventoryReader(_Reader):
        async def evidence(self) -> AsyncIterator[Mapping[str, object]]:
            yield row

    class CoverageReached:
        async def verify(self, **_inputs: object) -> bytes:
            raise RuntimeError("canonical verification reached")

    reader = InventoryReader()
    # 故障注入替身：测试直接改写夹具内部上下文，以制造三方库存不一致而不改变生产解析器。
    context = cast(dict[str, object], reader.context)
    context["space"] = {"state": "active", "access_revision": 2}
    # 故障注入替身：夹具中的撤销任务按本测试构造固定为对象列表，需要原位注入核验差异。
    tasks = cast(list[dict[str, object]], context["writer_revoke_tasks"])
    # 故障注入替身：当前首个任务 payload 是受控字典，测试需改写服务器观测结果。
    payload = cast(dict[str, object], tasks[0]["payload"])
    payload["non_retrievable_segments_canonical_bytes_hex"] = b'{"schema_version":1,"segments":[]}'.hex()
    # 故障注入替身：只篡改受控服务器观测字典，验证 finalize 的三方一致性拒绝分支。
    observed = cast(dict[str, object], payload["server_verified_result"])
    observed.update(qdrant_record_count=observed_count, point_evidence_inventory_digest=projection,
                    qdrant_record_inventory_digest=writes)
    completion = _Completion(reader)
    service = _service(reader, completion)
    # 故障注入替身：覆盖 verifier 只抛固定哨兵异常，用于证明前置库存校验是否已到达。
    service._coverage_factory = lambda: cast(BuildCoverageVerifierV1, CoverageReached())
    if table_mode == "wrong_stored":
        asyncio.run(service.finalize(operation_ref=_OPERATION, attempt_ref=_ATTEMPT))
        assert completion.calls[0][1]["failure_code"] == "build_three_way_inventory_mismatch"
    elif observed_count == "1" and table_mode != "raw":
        with pytest.raises(RuntimeError, match="canonical verification reached"):
            asyncio.run(service.finalize(operation_ref=_OPERATION, attempt_ref=_ATTEMPT))
        assert completion.calls == []
    elif observed_count == "2" or table_mode == "raw":
        asyncio.run(service.finalize(operation_ref=_OPERATION, attempt_ref=_ATTEMPT))
        assert completion.calls[0][1]["failure_code"] == "build_three_way_inventory_mismatch"
    else:
        with pytest.raises(KnowledgeContractError, match="task_result_uint64_invalid"):
            asyncio.run(service.finalize(operation_ref=_OPERATION, attempt_ref=_ATTEMPT))
        assert completion.calls == []


def test_connection_unavailable_does_not_request_failure() -> None:
    """数据库连接不可用没有确定业务结论，不能登记失败义务。"""

    class Unavailable:
        @asynccontextmanager
        async def open_snapshot(self, **identity: str) -> AsyncIterator[object]:
            if identity:
                raise ConnectionError("database unavailable")
            yield identity

    completion = _Completion(_Reader())
    with pytest.raises(ConnectionError):
        asyncio.run(_service(Unavailable(), completion).finalize(operation_ref=_OPERATION, attempt_ref=_ATTEMPT))
    assert completion.calls == []


@pytest.mark.parametrize("member_count", [1, 2])
def test_freshness_preserves_complete_explicit_conflict_group(member_count: int) -> None:
    """可信快照保留完整冲突事实，不能把单成员或缺失评审当作完整冲突组。"""

    sources: list[dict[str, object]] = [
        {
            "source_ref": _SPACE,
            "source_version_ref": f"01940000-0000-7000-8000-{index + 20:012d}",
            "current_source_version_ref": _VERSION,
            "currentness": "current",
            "access_state": "readable",
            "conflict_group_ref": _OPERATION,
            "rights_effective_at": "2026-09-06T00:00:00Z",
            "rights_expires_at": "2026-09-08T00:00:00Z",
            "business_effective_at": None,
            "business_timezone": "UTC",
        }
        for index in range(member_count)
    ]
    if member_count == 1:
        with pytest.raises(KnowledgeContractError, match="build_governance_review_shape_invalid"):
            build_freshness_projection_v1(
                space_ref=_SPACE, knowledge_version_ref=_VERSION,
                access_revision=1, evaluated_at="2026-09-07T00:00:00Z",
                sources=sources, lineages=[], snapshot_ref=_START,
            )
    else:
        result = build_freshness_projection_v1(
            space_ref=_SPACE, knowledge_version_ref=_VERSION,
            access_revision=1, evaluated_at="2026-09-07T00:00:00Z",
            sources=sources, lineages=[], snapshot_ref=_START,
        )
        assert result["source_items"] == [
            {key: value for key, value in row.items() if key != "current_source_version_ref"}
            for row in sources
        ]


@pytest.mark.parametrize("readable", (True, False))
def test_freshness_projection_preserves_input_order_on_success_and_failure(readable: bool) -> None:
    """规范化只排序投影；成功摘要与输入顺序无关，拒绝也不改变调用方事实。"""
    sources: list[dict[str, object]] = [
        {
            "source_ref": reference,
            "source_version_ref": reference,
            "current_source_version_ref": reference,
            "currentness": "current",
            "access_state": "readable" if readable else "revoked",
            "conflict_group_ref": None,
            "business_effective_at": None,
            "business_timezone": "UTC",
            "rights_effective_at": "2026-09-06T00:00:00Z",
            "rights_expires_at": "2026-09-08T00:00:00Z",
        }
        for reference in (_ATTEMPT, _VERSION)
    ]
    lineages: list[dict[str, object]] = [
        {"source_version_ref": reference, "source_lineage_ref": reference}
        for reference in (_ATTEMPT, _VERSION)
    ]
    original_sources, original_lineages = list(sources), list(lineages)

    def project(*, reversed_input: bool = False) -> dict[str, object]:
        """固定观察时刻和身份，仅改变来源与关系的输入排列。"""
        return build_freshness_projection_v1(
            space_ref=_SPACE, knowledge_version_ref=_VERSION, access_revision=1,
            evaluated_at="2026-09-07T00:00:00Z", snapshot_ref=_START,
            sources=list(reversed(sources)) if reversed_input else sources,
            lineages=list(reversed(lineages)) if reversed_input else lineages,
        )

    if readable:
        result = project()
        assert result == project(reversed_input=True)
    else:
        with pytest.raises(KnowledgeContractError, match="build_freshness_governance_missing"):
            project()
    assert sources == original_sources and lineages == original_lineages


@pytest.mark.parametrize("business_at", [None, "2024-01-01T00:00:00Z", "2028-01-01T00:00:00Z"])
def test_freshness_business_date_is_sealed_metadata_not_an_access_deadline(business_at: str | None) -> None:
    """业务时间参与快照摘要但不缩短访问期限；失效 rights 仍阻止构建。"""
    source: dict[str, object] = {
        "source_ref": _SPACE, "source_version_ref": _VERSION, "current_source_version_ref": _VERSION,
        "currentness": "current", "access_state": "readable", "conflict_group_ref": None,
        "business_effective_at": business_at, "business_timezone": "UTC",
        "rights_effective_at": "2026-09-06T00:00:00Z", "rights_expires_at": "2026-09-08T00:00:00Z",
    }

    def project(item: dict[str, object]) -> dict[str, object]:
        """冻结相同构建身份和观察时刻，单独改变来源事实。"""
        return build_freshness_projection_v1(
            space_ref=_SPACE, knowledge_version_ref=_VERSION, access_revision=1,
            evaluated_at="2026-09-07T00:00:00Z", snapshot_ref=_START, sources=[item], lineages=[],
        )

    result = project(source)
    source_items = result["source_items"]
    assert isinstance(source_items, list) and isinstance(source_items[0], dict)
    assert source_items[0]["business_effective_at"] == business_at
    assert result["valid_through"] == "2026-09-08T00:00:00.000000Z"
    perpetual = source | {"rights_expires_at": None, "next_transition_at": "2026-09-07T01:00:00Z"}
    assert project(perpetual)["valid_through"] is None
    with pytest.raises(KnowledgeContractError, match="build_finalization_time_missing"):
        project({key: value for key, value in source.items() if key != "rights_expires_at"})
    mixed = build_freshness_projection_v1(
        space_ref=_SPACE, knowledge_version_ref=_VERSION, access_revision=1,
        evaluated_at="2026-09-07T00:00:00Z", snapshot_ref=_START,
        sources=[source, perpetual | {"source_ref": _ATTEMPT, "source_version_ref": _ATTEMPT}], lineages=[],
    )
    assert mixed["valid_through"] == result["valid_through"]
    changed = project(source | {"business_effective_at": "2029-01-01T00:00:00Z"})
    assert changed["snapshot_digest_hex"] != result["snapshot_digest_hex"]
    for invalid in (
        {"rights_effective_at": "2026-09-08T00:00:00Z"},
        {"rights_expires_at": "2026-09-07T00:00:00Z"},
        {"business_effective_at": "2028-01-01"},
    ):
        with pytest.raises(KnowledgeContractError):
            project(source | invalid)
