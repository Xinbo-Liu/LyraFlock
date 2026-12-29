"""从已校验的实例设置构造存储、会话和模型计划。"""

from __future__ import annotations

from pathlib import Path

from agent_contracts.runtime.timezone import PROJECT_DISPLAY_TIMEZONE
from app.application.conversation.limits import ConversationServiceLimits
from app.application.conversation.message_execution import MessageExecutionConfig
from app.application.request_governance import LocalRequestGovernanceConfig
from app.composition.agent_configuration import runtime_configuration_from_settings
from app.composition.plan import (
    ApplicationRuntimePlan,
    RuntimeConversationPlan,
    RuntimeStoragePlan,
    RuntimeUpstreamSettings,
)
from app.composition.tool_catalog import build_authorization_catalog
from app.infrastructure.model_registration import registered_model_bindings
from app.infrastructure.storage.governance import StorageGovernancePolicy
from app.settings.models import Settings


def project_application_runtime_plan(
    settings: Settings,
    *,
    runtime_root: Path,
) -> ApplicationRuntimePlan:
    """从已启用入口的设置投影本实例的运行计划。

    参数:
        settings（Settings）包含已校验的存储、任务、模型配置和所启用入口的策略。
        runtime_root（Path）表示当前实例本地产物和维护边界的绝对根目录。

    返回:
        ApplicationRuntimePlan: 仅保留会话运行所需的中立不可变值。

    安全不变量:
        逐项复制运行计划所需的字段，避免保留完整的 ``Settings`` 实例。
    """

    if not isinstance(settings, Settings):
        raise TypeError("应用运行计划必须接收已校验的应用配置")
    storage_policy = StorageGovernancePolicy(
        max_logical_bytes=settings.storage_max_bytes,
        logical_warning_ratio=settings.storage_warning_ratio,
        logical_block_ratio=settings.storage_block_ratio,
        disk_warning_bytes=settings.storage_disk_warning_free_bytes,
        disk_block_bytes=settings.storage_disk_block_free_bytes,
        disk_warning_ratio=settings.storage_disk_warning_free_ratio,
        disk_block_ratio=settings.storage_disk_block_free_ratio,
        conversation_max_messages=settings.conversation_max_messages,
        deleted_retention_seconds=settings.conversation_deleted_retention_seconds,
        idempotency_retention_seconds=settings.message_idempotency_retention_seconds,
        maintenance_interval_seconds=settings.storage_maintenance_interval_seconds,
        maintenance_batch_size=settings.storage_maintenance_batch_size,
        maintenance_max_batches=settings.storage_maintenance_max_batches,
    )
    conversation_limits = ConversationServiceLimits(
        workbench_conversation_active_tasks=settings.workbench_conversation_active_tasks,
        workbench_account_active_tasks=settings.workbench_account_active_tasks,
        conversation_list_max_limit=settings.conversation_list_max_limit,
        conversation_detail_max_message_limit=settings.conversation_detail_max_message_limit,
        message_idempotency_retention_seconds=settings.message_idempotency_retention_seconds,
        message_idempotency_in_progress_ttl_seconds=settings.message_idempotency_in_progress_ttl_seconds,
        message_execution_deadline_seconds=settings.message_execution_deadline_seconds,
        audit_retention_seconds=settings.audit_retention_seconds,
    )
    request_governance = LocalRequestGovernanceConfig(
        message_account_rate_limit_per_minute=settings.message_account_rate_limit_per_minute,
        message_conversation_rate_limit_per_minute=settings.message_conversation_rate_limit_per_minute,
        message_rate_window_seconds=settings.message_rate_window_seconds,
        message_global_concurrency_limit=settings.message_global_concurrency_limit,
        message_conversation_concurrency_limit=settings.message_conversation_concurrency_limit,
        message_concurrency_lease_seconds=settings.message_concurrency_lease_seconds,
    )
    return ApplicationRuntimePlan(
        runtime_root=runtime_root,
        build_commit=settings.build_commit,
        plugin_configuration_file=settings.plugin_configuration_file,
        runtime_configuration=runtime_configuration_from_settings(settings),
        storage=RuntimeStoragePlan(
            conversation_postgres_secret_file=settings.conversation_postgres_secret_file,
            storage_generation=settings.storage_generation,
            governance_policy=storage_policy,
            backup_key_file=settings.storage_backup_key_file,
            managed_artifact_retention_days=settings.managed_artifact_retention_days,
        ),
        conversation=RuntimeConversationPlan(
            display_timezone=PROJECT_DISPLAY_TIMEZONE,
            limits=conversation_limits,
            workbench_agents_enabled=settings.workbench_agents_enabled,
            workbench_collaboration_mode=settings.workbench_collaboration_mode,
        ),
        request_governance=request_governance,
        message_execution=MessageExecutionConfig(
            heartbeat_seconds=settings.message_lease_heartbeat_seconds,
            deadline_seconds=settings.message_execution_deadline_seconds,
        ),
        upstreams=RuntimeUpstreamSettings(
            models=registered_model_bindings(settings),
            model_resource_lock_directory=settings.model_resource_lock_directory,
            model_gateway_max_concurrency=settings.model_gateway_max_concurrency,
        ),
        authorization_catalog=build_authorization_catalog(),
    )


__all__ = ("project_application_runtime_plan",)
