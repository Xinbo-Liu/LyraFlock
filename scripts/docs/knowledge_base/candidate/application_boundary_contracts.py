"""校验任务执行、知识读取与结果归属的安全边界，不规定模型的语义调用顺序。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from scripts.docs.knowledge_base.schema.primitives import (
    KnowledgeContractError,
    json_values_equal_exact_type,
    require_mapping,
    require_nonempty_string,
    require_sequence,
)


def application_query_boundary_contract_v1(query_entrypoint_id: str) -> dict[str, Any]:
    """返回实际应用职责；检索参数、模型配置和执行预算分别由各自所有者维护。"""
    return {
        "query_entrypoint_id": query_entrypoint_id,
        "query_gate_enforcement_stage_code": "knowledge_query_port_entry_before_plan",
        "knowledge_route": {
            "port_code": "KnowledgeQueryPort",
            "method_code": "query",
            "request_code": "KnowledgeQueryRequest",
            "result_code": "KnowledgeQueryResult",
            "envelope_code": "KnowledgeQueryEnvelopeV1",
            "envelope_field_codes": ["result", "finalization_basis"],
            "basis_code": "KnowledgeFinalizationBasisV1",
            "basis_field_codes": ["query_plan", "checked_material_refs", "content_bindings",
                                  "disambiguation_bindings"],
            "content_binding_code": "KnowledgeContentBindingV1",
            "disambiguation_binding_code": "KnowledgeDisambiguationBindingV1",
            "basis_authorizes_later_reads": False,
            "result_digest_scope_code": "result_only_including_nulls",
            "reader_port_code": "KnowledgeAnalysisPort",
        },
        "execution_owner": {
            "conversation_flow_code": "ConversationTaskFlow",
            "service_code": "TaskService",
            "runner_code": "TaskRunner",
            "model_port_code": "agent_runtime.ports.ModelPort",
            "model_method_code": "generate_turn",
            "model_request_code": "agent_contracts.runtime.native_model.ModelRequest",
            "model_turn_code": "agent_contracts.runtime.native_model.ModelTurn",
            "native_gateway_code": "model_gateway.native.NativeModelGateway",
            "runtime_engine_code": "agent_runtime.engine.RuntimeEngine",
            "model_contract_path": "#/fixed_policies/generation",
            "tool_factory_code": "TaskToolFactory",
            "separate_knowledge_executor_allowed": False,
        },
        "result_ownership": {
            "store_code": "PostgresTaskStore",
            "answer_code": "TaskAnswer",
            "public_use_cases_code": "TaskUserUseCases",
            "public_result_code": "TaskResultData",
            "message_content_code": "authorized_round_answer_or_question_or_status_with_task_round_ref",
            "message_finalizer_code": "AssistantResponseFinalizer",
            "message_commit_method_code": "commit",
        },
        "reauthorization_contract": {
            "authorizer_code": "TaskKnowledgeAuthorization",
            "method_code": "authorize",
            "identity_source_code": "current_authenticated_owner_snapshot",
            "source_binding_kind_codes": ["dependency", "catalog", "document"],
            "query_binding_code": "KnowledgeDependencyGroupV1",
            "document_binding_code": "FrozenKnowledgeAnalysisAccessSnapshotV1",
            "metadata_before_body": True,
            "all_original_and_inherited_sources_required": True,
            "authorization_checked_before_result_adoption": True,
            "read_requires_current_task_identity_scope_sources_and_round": True,
            "cached_allow_decision_allowed": False,
        },
    }


def _runtime_query_rule(fixed_policies: Mapping[str, Any]) -> Mapping[str, Any]:
    """从统一入口门禁表中取得唯一知识查询规则。"""
    enforcement = require_mapping(fixed_policies.get("gate_enforcement"), label="gate_enforcement")
    rules = require_sequence(enforcement.get("entrypoint_rules"), label="gate_enforcement/entrypoint_rules")
    matches = [item for item in rules if isinstance(item, Mapping) and item.get("rule_id") == "runtime_query"]
    if len(matches) != 1:
        raise KnowledgeContractError("应用查询边界必须命中唯一 runtime_query 门禁规则")
    return matches[0]


def validate_application_query_boundary(fixed_policies: Mapping[str, Any]) -> None:
    """校验唯一任务所有者及来源重授权边界；正式读取不得依赖开发评测门禁。"""
    boundary = require_mapping(fixed_policies.get("application_query_boundary"), label="application_query_boundary")
    entrypoint_id = require_nonempty_string(boundary.get("query_entrypoint_id"), label="query_entrypoint_id")
    if not json_values_equal_exact_type(boundary, application_query_boundary_contract_v1(entrypoint_id)):
        raise KnowledgeContractError("应用必须使用统一任务执行、唯一结果存储和当前来源授权")
    query_rule = _runtime_query_rule(fixed_policies)
    if (query_rule.get("entrypoint_ids") != [entrypoint_id]
            or query_rule.get("always_operation_codes") != []
            or query_rule.get("required_gate_ids") != []
            or query_rule.get("conditional_operation_rules") != []):
        raise KnowledgeContractError("正式查询入口不得依赖开发评测门禁")
