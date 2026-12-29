"""目录按实际 SQL 形态解码；合法空值、独立容量结果与完整性失败分别验证。"""

from copy import deepcopy
from uuid import UUID

import pytest
from pydantic import TypeAdapter

from agent_contracts.knowledge.primitives import KnowledgeContractError
from knowledge_base.adapters.postgres.management_catalog import decode_management_page_v1
from knowledge_base.domain.governance.management import ManagementQueryV1, ManagementViewV1
from knowledge_base.domain.governance.management_catalog import (
    BuildPreparationV1,
    EvaluationDatasetChoiceV1,
    OperationTaskV1,
    catalog_payload_v1,
)
from knowledge_base.domain.governance.rights import SourceUseTermsV1


def _ref(value: int) -> str:
    return f"01940000-0000-7000-8000-{value:012d}"


_AT = "2026-09-01T00:00:00+00:00"
_SPACE: dict[str, object] = {
    "space_ref": _ref(100),
    "audience_kind": "organization_private",
    "organization_context_ref": "fixture-organization",
    "state": "active",
    "access_revision": "2",
    "pending_access_revision": None,
    "active_knowledge_version_ref": None,
    "use_context": "general_assistance",
    "usage_rule_revision": "0",
    "usage_rule": None,
    "needs_refresh": False,
}
_SOURCE: dict[str, object] = {
    "source_ref": _ref(100),
    "source_label": "内部资料",
    "classification": "internal",
    "state": "readable",
    "current_source_version_ref": _ref(101),
    "version_label": "v1",
    "rights_expires_at": None,
    "rights_state": "pending_confirmation",
    "content_retention_state": "retained",
    "recycled_at": None,
    "purge_after": None,
    "recycle_operation_ref": None,
    "version_count": 1,
    "size_bytes": 128,
    "owner": {"identity_source": "workbench", "ref": "fixture-owner"},
    "visibility": "owner_only",
    "owned": True,
    "content_visible": True,
    "restore_reason": None,
}
_ROWS: dict[str, dict[str, object]] = {
    "spaces": {**_SPACE, "needs_refresh": None},
    "space": _SPACE,
    "sources": _SOURCE,
    "pending_use": {
        "source_ref": _ref(99),
        "source_version_ref": _ref(100),
        "source_label": "内部资料",
        "version_label": "v1",
        "import_package_ref": _ref(101),
        "created_at": _AT,
    },
    "source": _SOURCE,
    "source_access": {
        "source_ref": _ref(100),
        "policy_count": 1,
        "policy": {
            "policy_kind": "restricted",
            "allow": {"department_refs": [], "position_refs": [],
                      "user_account_refs": [{"identity_source": "workbench", "ref": "fixture-owner"}]},
            "deny": {"department_refs": [], "position_refs": [], "user_account_refs": []},
            "required_scope_refs": [],
            "effective_at": _AT,
            "expires_at": None,
        },
    },
    "content_match": _SOURCE,
    "recycle": {
        **_SOURCE,
        "state": "recycled",
        "recycled_at": _AT,
        "purge_after": _AT,
        "recycle_operation_ref": _ref(102),
        "restore_reason": "available",
    },
    "source_versions": {
        "source_ref": _ref(99),
        "source_version_ref": _ref(100),
        "version_label": "v1",
        "rights_expires_at": None,
        "rights_state": "pending_confirmation",
        "content_retention_state": "retained",
        "import_package_ref": _ref(101),
        "created_at": _AT,
        "rights_confirmation": None,
    },
    "imports": {
        "import_package_ref": _ref(100),
        "manifest_digest": "sha256:" + "a" * 64,
        "state": "processing",
        "stage": "extract",
        "object_count": 1,
        "size_bytes": 128,
        "revision": "1",
        "failure_codes": None,
        "finished_at": None,
        "operation_ref": _ref(101),
    },
    "analysis": {
        "coverage_verified": False,
        "source_ref": _ref(99),
        "source_version_ref": _ref(98),
        "source_object_ref": _ref(97),
        "state": "complete",
        "termination_code": "completed",
        "structure_counts": {"ratio": 0.5},
        "locator_rebuild_failure_count": 0,
        "media_type": "application/pdf",
        "size_bytes": 128,
        "original_filename": None,
        "created_at": _AT,
    },
    "versions": {
        "knowledge_version_ref": _ref(100),
        "state": "ready",
        "revision": "1",
        "built_access_revision": "2",
        "operation_ref": _ref(101),
        "source_count": 1,
        "source_version_ref": _ref(102),
        "build_scope": "document",
        "development_evaluation_count": 0,
        "latest_evaluation": None,
        "created_at": _AT,
        "activated_at": None,
        "attempt_ref": None,
    },
    "source_release_candidates": {
        "knowledge_version_ref": _ref(100),
        "state": "ready",
        "revision": "1",
        "operation_ref": _ref(101),
        "source_count": 1,
        "member_source_version_refs": [],
        "current_source_version_refs": [],
        "membership_basis": None,
        "membership": "unverified",
    },
    "build_preparation": {
        "space_ref": _ref(100),
        "source_ref": None,
        "build_scope": "space",
        "expected_access_revision": "2",
        "active_knowledge_version_ref": None,
        "source_governance_review": [],
        "prior_conflict_groups": {},
        "counts": {"new": 0, "updated": 0, "kept": 0, "removed": 0, "pending": 0},
        "changes": [],
        "next_after_ref": _ref(90),
    },
    "evaluation_datasets": {
        "dataset_ref": _ref(100),
        "definition_digest": None,
        "draft_digest": "sha256:" + "a" * 64,
        "sample_count": 0,
        "available": False,
        "source_version_ref": None,
        "draft_sample_count": 0,
        "dataset_role": None,
        "source_version_refs": [],
        "draft_source_version_refs": [],
        "draft_content_ready": None,
        "created_at": None,
    },
    "evaluation_sources": {
        "source_ref": _ref(99),
        "source_version_ref": _ref(100),
        "source_label": "可读资料",
        "version_label": "v1",
    },
    "operations": {
        "operation_ref": _ref(100),
        "command_type": "import_package.accept.v1",
        "state": "accepted",
        "failure_code": None,
        "accepted_at": _AT,
        "completed_at": None,
        "progress": {
            "phase": "queued",
            "needs_refresh": True,
            "next_action": "wait",
            "next_attempt_at": None,
            "reason_code": None,
            "evaluation_run_ref": None,
            "task_types": [],
        },
    },
    "operation_tasks": {
        "outbox_ref": _ref(100),
        "task_type": "kb-qdrant-control-once",
        "action_code": None,
        "state": "pending",
        "next_attempt_at": None,
        "attempt_count": 0,
        "reconciliation_required": False,
        "created_at": "2026-09-13T00:00:00Z",
        "last_started_at": None,
        "completed_at": None,
        "attempt_ref": None,
        "failure_code": None,
    },
}


def _query(view: str, *, limit: int = 50) -> ManagementQueryV1:
    kind = ManagementViewV1(view)
    subject = (
        _ref(99)
        if kind
        in {
            ManagementViewV1.SOURCE,
            ManagementViewV1.SOURCE_ACCESS,
            ManagementViewV1.SOURCE_VERSIONS,
            ManagementViewV1.ANALYSIS,
            ManagementViewV1.OPERATION_TASKS,
            ManagementViewV1.EVALUATION_DATASETS,
            ManagementViewV1.SOURCE_RELEASE_CANDIDATES,
        }
        else None
    )
    return ManagementQueryV1(
        kind,
        "fixture-organization",
        None if view == "spaces" else _ref(100),
        subject,
        limit=limit,
        content_digest="sha256:" + "b" * 64 if view == "content_match" else None,
    )


@pytest.mark.parametrize("view", tuple(_ROWS))
def test_catalog_retains_legal_sql_projection(view: str) -> None:
    """UUID 驱动对象、显式 null、有限 JSON 数值及空成员集合都能贯通。"""
    page = decode_management_page_v1(_query(view), [(UUID(_ref(100)), deepcopy(_ROWS[view]))])
    assert page.view == view and len(page.items) == 1
    result = page.to_json_object()
    items = result["items"]
    assert isinstance(items, list)
    first = items[0]
    assert isinstance(first, dict)
    assert first["ref"] == _ref(100)
    if view == "recycle":
        assert first["restore_reason"] == "available"
    if view == "build_preparation":
        assert page.next_after_ref is None
        assert first["next_after_ref"] == _ref(90)


@pytest.mark.parametrize("view", tuple(_ROWS))
def test_missing_field_is_integrity_failure(view: str) -> None:
    row = deepcopy(_ROWS[view])
    row.pop(next(iter(row)))
    with pytest.raises(KnowledgeContractError):
        decode_management_page_v1(_query(view), [(_ref(100), row)])


@pytest.mark.parametrize(
    ("view", "field", "value"),
    [
        ("space", "needs_refresh", None),
        ("spaces", "needs_refresh", False),
        ("space", "access_revision", 2),
        ("space", "usage_rule_revision", "00"),
        ("source", "size_bytes", True),
        ("source", "size_bytes", -1),
        ("source", "content_retention_state", None),
        ("recycle", "restore_reason", "unknown_reason"),
        ("source_versions", "content_retention_state", "missing"),
        ("source", "source_ref", _ref(99)),
        ("pending_use", "source_version_ref", _ref(99)),
        ("imports", "operation_ref", None),
        ("source_release_candidates", "current_source_version_refs", ["invalid"]),
        ("evaluation_datasets", "draft_digest", None),
        ("analysis", "structure_counts", {"bad": float("nan")}),
        ("operation_tasks", "reconciliation_required", 1),
    ],
)
def test_malformed_field_and_reference_are_rejected(view: str, field: str, value: object) -> None:
    row = {**deepcopy(_ROWS[view]), field: value}
    with pytest.raises(KnowledgeContractError):
        decode_management_page_v1(_query(view), [(_ref(100), row)])


@pytest.mark.parametrize("view", ["source", "source_versions"])
@pytest.mark.parametrize("state", ["retained", "pending_deletion", "deleted", "unknown"])
def test_content_retention_keeps_expired_rights_and_unknown_size(view: str, state: str) -> None:
    """清退事实不覆盖来源生命周期或权利；未知占用与已知零占用分别保留。"""
    row = {**deepcopy(_ROWS[view]), "rights_state": "expired", "content_retention_state": state}
    if view == "source":
        row["size_bytes"] = None if state == "unknown" else 0
    page = decode_management_page_v1(_query(view), [(_ref(100), row)])
    assert page.to_json_object()["items"] == [{"ref": _ref(100), **row}]


def test_capacity_and_lookahead_have_independent_semantics() -> None:
    capacity = decode_management_page_v1(_query("build_preparation"), [(_ref(100), {"capacity_exceeded": True})])
    assert capacity.to_json_object()["items"] == [{"ref": _ref(100), "capacity_exceeded": True}]
    page = decode_management_page_v1(
        _query("sources", limit=1), [(_ref(100), _SOURCE), (_ref(90), {**_SOURCE, "source_ref": _ref(90)})]
    )
    assert len(page.items) == 1 and page.next_after_ref == _ref(100)
    with pytest.raises(KnowledgeContractError):
        decode_management_page_v1(
            _query("sources", limit=1), [(_ref(100), _SOURCE), (_ref(90), {**_SOURCE, "source_ref": "bad"})]
        )


def test_pending_use_paginates_versions_of_the_same_source() -> None:
    """同一资料的补充版本具有独立目录身份，续页不会按资料引用合并。"""
    row = _ROWS["pending_use"]
    page = decode_management_page_v1(
        _query("pending_use", limit=1),
        [(_ref(100), row), (_ref(90), {**row, "source_version_ref": _ref(90), "version_label": "v0"})],
    )
    assert page.next_after_ref == _ref(100)
    assert page.to_json_object()["items"] == [{"ref": _ref(100), **row}]
    with pytest.raises(KnowledgeContractError):
        decode_management_page_v1(_query("pending_use"), [(_ref(99), row)])
    with pytest.raises(KnowledgeContractError):
        decode_management_page_v1(_query("pending_use"), [(_ref(100), _SOURCE)])


@pytest.mark.parametrize(
    ("view", "payload_type"),
    [
        ("build_preparation", BuildPreparationV1),
        ("evaluation_datasets", EvaluationDatasetChoiceV1),
        ("operation_tasks", OperationTaskV1),
    ],
)
def test_specialized_http_payload_retains_values_without_catalog_ref[Payload](
    view: str,
    payload_type: type[Payload],
) -> None:
    """专用接口消费同一字段 Owner 的父载荷，HTTP 编码不带出外层排序身份。"""
    page = decode_management_page_v1(_query(view), [(_ref(100), deepcopy(_ROWS[view]))])
    assert isinstance(page.items[0], payload_type)
    payload = catalog_payload_v1(page.items[0], payload_type)
    assert TypeAdapter[Payload](payload_type).dump_python(payload, mode="json") == _ROWS[view]


def test_operation_catalog_rejects_command_outside_domain_enum() -> None:
    """操作目录不能把未知字符串投影成页面活动命令。"""
    raw = deepcopy(_ROWS["operations"])
    raw["command_type"] = "obsolete.command.v1"
    with pytest.raises(KnowledgeContractError):
        decode_management_page_v1(_query("operations"), [(_ref(100), raw)])


def test_perpetual_use_requires_explicit_null_and_preserves_pending_state() -> None:
    """长期使用必须明确声明；目录中的待确认空期限不能变成已授权。"""
    terms = SourceUseTermsV1("合成资料", "本次自测", "owner_permission", "合成资料自测声明", None,
                             "2026-01-01T00:00:00.000000Z", None)
    value = terms.to_canonical_object()
    assert value["expires_at"] is None
    assert SourceUseTermsV1.from_object(value) == terms
    for invalid in ({key: item for key, item in value.items() if key != "expires_at"},
                    {**value, "expires_at": ""}, {**value, "expires_at": "infinity"},
                    {**value, "valid_from": ""}):
        with pytest.raises(KnowledgeContractError):
            SourceUseTermsV1.from_object(invalid)
    for state in ("pending_confirmation", "confirmed"):
        row = {**_SOURCE, "rights_state": state}
        decoded = decode_management_page_v1(_query("source"), [(_ref(100), row)]).to_json_object()
        assert decoded["items"] == [{"ref": _ref(100), **row}]
