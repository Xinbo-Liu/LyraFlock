"""校验任务结果读取授权和 PostgreSQL 永久清理，不编码回答模板或语义结束规则。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from scripts.docs.knowledge_base.candidate.application_boundary_contracts import validate_application_query_boundary
from scripts.docs.knowledge_base.schema.primitives import (
    KnowledgeContractError,
    json_values_equal_exact_type,
    require_mapping,
)


def task_result_authorization_contract_v1() -> dict[str, Any]:
    """返回公开正文和模型历史共用的当前授权边界。"""
    return {
        "surfaces": ["task_detail", "task_result", "task_events", "message_citations", "model_history"],
        "owner_code": "TaskKnowledgeAuthorization",
        "reauthorize_on_every_read": True,
        "required_inputs": [
            "authenticated_task_owner",
            "current_identity_snapshot",
            "all_original_source_bindings",
            "all_inherited_source_bindings",
            "authorized_task_round",
        ],
        "metadata_before_body": True,
        "list_projection_code": "owner_metadata_without_model_content",
        "permission_denied": {"http_status": 403, "error_code": "PERMISSION_DENIED"},
        "authorization_unavailable": {"http_status": 503, "error_code": "SERVICE_NOT_READY"},
        "task_not_visible": {"http_status": 404, "error_code": "TASK_NOT_FOUND"},
        "message_not_visible": {"http_status": 404, "error_code": "CONVERSATION_NOT_FOUND"},
        "denied_response_contains_task_content": False,
        "read_denial_mutates_persistent_result": False,
    }


def task_result_revocation_contract_v1() -> dict[str, Any]:
    """区分当前读取拒绝、任务撤销状态与永久治理擦除。"""
    return {
        "state_code": "revoked",
        "cleared_result_fields": ["result", "question", "claim_ref", "runtime_state"],
        "late_result_adoption_code": "revision_and_claim_compare_and_swap",
        "automatic_resurrection_allowed": False,
        "direct_read_policy_path": "#/fixed_policies/api/task_result_authorization",
        "permanent_deletion": {
            "scope_code": "all_affected_tasks_original_and_inherited_source_bindings",
            "cleared_content_codes": ["result", "question", "history", "runtime_state", "step_input", "step_result"],
            "transaction_code": "read_committed_revocation_row_lock_and_fencing",
            "independent_readback_required": True,
            "postgres_controls_path": "#/fixed_policies/deletion/application_postgres_deletion_controls",
        },
    }


def _validate_postgres_deletion(fixed_policies: Mapping[str, Any]) -> None:
    """核对线上安全擦除及 WAL 检查点，禁止扩展成原始块取证擦除保证。"""
    deletion = require_mapping(fixed_policies.get("deletion"), label="fixed_policies/deletion")
    controls = require_mapping(
        deletion.get("application_postgres_deletion_controls"),
        label="application_postgres_deletion_controls",
    )
    expected = {
        "logical_transaction_code": "read_committed_fenced_revocation_and_content_cleanup",
        "relation_rewrite_code": "vacuum_full_then_original_relation_paths_absent",
        "wal_retirement_code": "checkpoint_switch_then_online_segments_through_fence_absent",
        "external_ledger_replay_before_read": True,
        "online_proof_scope_codes": [
            "current_database_identity",
            "rewritten_relation_files",
            "retired_online_wal",
            "recovery_result",
        ],
        "raw_block_forensic_erasure_claim_allowed": False,
    }
    if not json_values_equal_exact_type(controls, expected):
        raise KnowledgeContractError("PostgreSQL 永久清理必须逐项证明关系重写、WAL 退休和恢复前治理重放")


def _validate_task_result_authorization(fixed_policies: Mapping[str, Any]) -> None:
    """核对公开读取、模型历史和永久撤权共同依赖的实际授权所有者。"""
    api = require_mapping(fixed_policies.get("api"), label="fixed_policies/api")
    for name, expected in (
        ("task_result_authorization", task_result_authorization_contract_v1()),
        ("task_result_revocation", task_result_revocation_contract_v1()),
    ):
        actual = require_mapping(api.get(name), label=f"api/{name}")
        if not json_values_equal_exact_type(actual, expected):
            raise KnowledgeContractError(f"{name} 必须保持当前 owner 授权及任务结果撤权边界")
    if {"historical_knowledge_message_authorization", "grounded_answer_revocation", "citation_view"}.intersection(api):
        raise KnowledgeContractError("任务结果合同不得保留旧消息正文继承和固定撤权渲染合同")
    if not json_values_equal_exact_type(
        api.get("authorization_status_codes"), [403, 404, 503]
    ) or not json_values_equal_exact_type(api.get("new_public_capabilities"), ["tasks", "citations"]):
        raise KnowledgeContractError("公开能力及授权状态须与当前任务和原始引用合同一致")


def validate_application_relations(root: Mapping[str, Any]) -> None:
    """执行应用任务职责、逐次授权与 PostgreSQL 擦除的跨策略检查。"""
    fixed = require_mapping(root.get("fixed_policies"), label="fixed_policies")
    validate_application_query_boundary(fixed)
    _validate_postgres_deletion(fixed)
    _validate_task_result_authorization(fixed)
