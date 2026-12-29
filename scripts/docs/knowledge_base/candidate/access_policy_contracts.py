"""校验知识空间、材料访问与构建写入凭据的运行约束。

本模块只负责访问隔离和构建尝试生命周期；生成、公共种子、管理命令及运行单元编排
仍由各自校验模块负责。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from agent_contracts.knowledge.purpose import GENERAL_KNOWLEDGE_POLICY_V1
from scripts.docs.knowledge_base.schema.primitives import (
    KnowledgeContractError,
    json_values_equal_exact_type,
    require_mapping,
    require_positive_integer,
)


def validate_knowledge_space_contract(fixed_policies: Mapping[str, Any]) -> None:
    """核验空间隔离、受众与组织映射的固定合同。

    参数:
        fixed_policies（Mapping[str, Any]）表示候选锁中的固定策略对象。
    """

    policy = require_mapping(fixed_policies.get("knowledge_space"), label="fixed_policies/knowledge_space")
    expected = {
        "hard_partition": "space_ref",
        "initial_use_context": GENERAL_KNOWLEDGE_POLICY_V1.default_use_context,
        "audience_codes": ["organization_private", "platform_public"],
        "private_organization_context_required": True,
        "public_organization_context_required": False,
        "mapping_key_fields": ["audience_kind", "organization_context_ref", "use_context"],
        "cross_space_sharing": False,
        "attempt_collection_ownership": "exclusive",
        "collection_reuse_across_attempts": False,
    }
    if not json_values_equal_exact_type(policy, expected):
        raise KnowledgeContractError("知识库分区必须是唯一隔离对象并直接绑定受众与组织上下文")


def validate_acl_contract(fixed_policies: Mapping[str, Any]) -> None:
    """冻结材料访问策略的允许值、用户选择字段和不可修改版本绑定。

    参数:
        fixed_policies（Mapping[str, Any]）表示候选锁中的固定策略对象。
    """

    acl = require_mapping(fixed_policies.get("acl"), label="fixed_policies/acl")
    if acl.get("default") != "deny" or acl.get("deny_precedence") is not True:
        raise KnowledgeContractError("ACL 必须默认拒绝且 deny 优先")
    if acl.get("policy_schema_id") != "AclPolicyV1" or acl.get("selector_schema_id") != "AclSelectorSetV1":
        raise KnowledgeContractError("ACL 策略与主体选择结构版本不一致")
    if list(acl.get("policy_kind_codes", ())) != ["restricted", "space_authenticated"]:
        raise KnowledgeContractError("ACL policy_kind 只允许 restricted 与 space_authenticated")
    if list(acl.get("selector_fields", ())) != ["user_account_refs", "department_refs", "position_refs"]:
        raise KnowledgeContractError("ACL 必须完整表达成员、部门和岗位的 allow/deny 选择条件")
    if acl.get("required_scope_code") != "all_required_scopes_must_match":
        raise KnowledgeContractError("ACL 必须要求全部 required scopes 命中")
    persistence = require_mapping(acl.get("persistence"), label="acl/persistence")
    expected_assignment = {
        "assignment_command_code": "material_access.assign.v1",
        "assignment_payload_fields": ["material_ref", "acl_policy_ref", "acl_policy_version"],
        "assignment_code": "same_space_immutable_policy_atomic_rebind",
        "permission_reduction_publish_code": (
            "local_block_and_deletion_obligations_before_remote_publish_then_final_commit"
        ),
    }
    if any(persistence.get(key) != value for key, value in expected_assignment.items()):
        raise KnowledgeContractError("材料策略分配必须同空间原子改绑，并在权限减少时先完成异机发布")


def validate_writer_attempt_runtime_contract(fixed_policies: Mapping[str, Any]) -> None:
    """冻结构建任务的超时、心跳与重启处理，避免短期 JWT 变成长生命周期任务。

    参数:
        fixed_policies（Mapping[str, Any]）表示候选锁中的固定策略对象。
    """

    retrieval = require_mapping(fixed_policies.get("retrieval"), label="fixed_policies/retrieval")
    qdrant = require_mapping(retrieval.get("qdrant"), label="retrieval/qdrant")
    authorization = require_mapping(qdrant.get("writer_authorization"), label="qdrant/writer_authorization")
    runtime = require_mapping(
        authorization.get("attempt_runtime_contract"),
        label="qdrant/writer_authorization/attempt_runtime_contract",
    )
    expected_runtime = {
        "credential_time_basis": "kb_control.build_attempt.started_at",
        "maximum_runtime_seconds": 72000,
        "heartbeat_interval_seconds": 30,
        "heartbeat_stale_after_seconds": 300,
        "stale_transition_code": "running_to_revoking_by_cas_then_orphaned_after_verified_cleanup",
        "restart_transition_code": "controlled_cancel_and_verified_cleanup_before_new_work_on_restart",
        "resume_running_attempt_after_restart_forbidden": True,
        "retry_requires_new_attempt_collection_and_jwt": True,
    }
    if not json_values_equal_exact_type(runtime, expected_runtime):
        raise KnowledgeContractError("构建任务必须在 20 小时内完成；失联或重启后先撤权，再经清理核验终结原尝试")
    jwt = require_mapping(authorization.get("jwt"), label="qdrant/writer_authorization/jwt")
    if jwt.get("credential_expires_at_formula") != "kb_control.build_attempt.started_at+86400s":
        raise KnowledgeContractError("构建 JWT 的 24 小时硬到期必须使用数据库 started_at 作为唯一基点")
    if jwt.get("token_exp_formula") != "credential_expires_at-30s":
        raise KnowledgeContractError("构建 JWT 必须在数据库凭据到期前 30 秒失效")
    maximum_runtime = require_positive_integer(runtime.get("maximum_runtime_seconds"), label="attempt maximum runtime")
    hard_lifetime = 86400
    if maximum_runtime >= hard_lifetime:
        raise KnowledgeContractError("构建任务最大运行时间必须严格短于凭据硬到期")
