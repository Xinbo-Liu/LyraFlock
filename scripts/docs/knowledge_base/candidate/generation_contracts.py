"""核对任务模型的唯一端口、配置及资源策略来源，不规定模型的语义调用顺序。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from scripts.docs.knowledge_base.schema.primitives import KnowledgeContractError, json_values_equal_exact_type


def task_generation_contract_v1() -> dict[str, Any]:
    """描述原生模型轮次边界；根预算由 RuntimeConfiguration 拥有，模型配置由受管 Settings 拥有。"""
    return {
        "executor_entrypoint": "app.application.tasks.runner:TaskRunner",
        "gateway_port_code": "agent_runtime.ports.ModelPort",
        "model_method_code": "generate_turn",
        "input_schema_id": "agent_contracts.runtime.native_model.ModelRequest",
        "result_schema_id": "agent_contracts.runtime.native_model.ModelTurn",
        "native_gateway_entrypoint": "model_gateway.native.NativeModelGateway",
        "runtime_engine_entrypoint": "agent_runtime.engine.RuntimeEngine",
        "turn_finish_reason_codes": ["stop", "length_limit"],
        "result_owner_code": "TaskService",
        "public_result_schema_id": "TaskAnswer",
        "policy_source_ref": "agent_runtime.configuration:RuntimeConfiguration",
        "configuration_source_code": "current_application_daily_chat_provider",
        "provider_specific_fields_in_neutral_contract_allowed": False,
        "management_tools_allowed": False,
        "delegation_limits_source_code": "agent_runtime.state.RuntimeLimits",
        "delegation_job_model_code": "independent_child_jobs_under_root_limits",
        "semantic_decision_owner_code": "model",
        "semantic_quality_owner_code": "independent_full_answer_review",
        "provider_continuation_owner_code": "selected_model_provider_adapter",
        "provider_continuation_storage_visibility_code": "private_runtime_snapshot_and_model_step",
        "provider_continuation_projection_code": "excluded_from_task_events_and_evaluation_trace",
        "reasoning_configuration_code": "explicit_verified_provider_configuration",
        "response_boundary_code": "provider_fields_without_think_string_stripping",
        "all_actual_calls_use_root_round_budget": True,
        "permit_lifetime_code": "one_actual_model_call",
        "unknown_submission_recovery_code": "original_submission_only",
    }


def validate_generation_contract(generation: Mapping[str, Any]) -> None:
    """机器合同核真实职责和边界，不复制提示词、provider字段或运行预算数值。"""
    if not json_values_equal_exact_type(generation, task_generation_contract_v1()):
        raise KnowledgeContractError("任务模型必须使用统一执行核心、受管配置与原轮预算")
