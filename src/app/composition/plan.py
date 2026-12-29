"""定义工作台实例的应用运行计划。

宿主从已校验的设置中提取会话、存储、上游、工具和就绪检查所需的不可变值。
本模块不持有完整的 ``Settings`` 实例。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from agent_contracts.foundation.references import is_managed_storage_reference
from agent_runtime.configuration import RuntimeConfiguration
from app.application.auth.catalog import AuthorizationCatalogState
from app.application.conversation.limits import ConversationServiceLimits
from app.application.conversation.message_execution import MessageExecutionConfig
from app.application.request_governance import LocalRequestGovernanceConfig
from app.application.tasks.policy import DEFAULT_RUNTIME_CONFIGURATION
from app.infrastructure.model_deployment import ModelDeploymentBinding
from app.infrastructure.storage.governance import StorageGovernancePolicy
from host_filesystem.path_safety import normalize_absolute_path


@dataclass(frozen=True, slots=True)
class RuntimeStoragePlan:
    """声明当前实例会话任务 PostgreSQL 角色与维护边界。

    ``conversation_postgres_secret_file`` 和 ``backup_key_file`` 在构造时冻结为规范绝对路径；策略对象同时供
    Store、readiness 与维护任务使用，避免各消费者重复投影阈值。
    """

    conversation_postgres_secret_file: str
    storage_generation: str
    governance_policy: StorageGovernancePolicy
    backup_key_file: str
    managed_artifact_retention_days: int
    local_postgres_volume: Path | None = None

    def __post_init__(self) -> None:
        """拒绝相对路径、非法策略和无效产物保留期。"""

        object.__setattr__(
            self,
            "conversation_postgres_secret_file",
            str(normalize_absolute_path(
                self.conversation_postgres_secret_file, field_name="conversation_postgres_secret_file"
            )),
        )
        object.__setattr__(
            self,
            "backup_key_file",
            str(normalize_absolute_path(self.backup_key_file, field_name="storage_backup_key_file")),
        )
        if not is_managed_storage_reference(self.storage_generation):
            raise ValueError("storage_generation 不是安全控制面引用")
        if not isinstance(self.governance_policy, StorageGovernancePolicy):
            raise TypeError("RuntimeStoragePlan 必须使用 StorageGovernancePolicy")
        if (
            isinstance(self.managed_artifact_retention_days, bool)
            or not isinstance(self.managed_artifact_retention_days, int)
            or self.managed_artifact_retention_days < 1
        ):
            raise ValueError("managed_artifact_retention_days 必须是正整数")


@dataclass(frozen=True, slots=True)
class RuntimeConversationPlan:
    """声明会话时区和限制；不携带 HTTP 或认证配置。"""

    display_timezone: str
    limits: ConversationServiceLimits
    workbench_agents_enabled: bool = True
    workbench_collaboration_mode: Literal["paused", "manual", "auto"] = "auto"

    def __post_init__(self) -> None:
        """保证会话计划只接收已校验的不可变限制。"""

        if not isinstance(self.display_timezone, str) or not self.display_timezone:
            raise ValueError("display_timezone 必须是非空文本")
        if not isinstance(self.limits, ConversationServiceLimits):
            raise TypeError("RuntimeConversationPlan 必须使用 ConversationServiceLimits")
        if type(self.workbench_agents_enabled) is not bool:
            raise TypeError("workbench_agents_enabled 必须是布尔值")
        if self.workbench_collaboration_mode not in {"paused", "manual", "auto"}:
            raise ValueError("工作台协作模式无效")


@dataclass(frozen=True, slots=True)
class RuntimeUpstreamSettings:
    """同一实例所有登记绑定与物理资源容量；首个绑定也承载禁用模型时的运行设置。"""

    models: tuple[ModelDeploymentBinding, ...]
    model_resource_lock_directory: str = ""
    model_gateway_max_concurrency: int = 1

    @property
    def provider_refs(self) -> tuple[str, ...]:
        """实例工具目录须能由每种已登记的提供方编译。"""
        return tuple(
            dict.fromkeys(item.settings.provider_ref for item in self.models if item.settings.provider_enabled)
        )

    def __post_init__(self) -> None:
        if not self.models:
            raise ValueError("缺少模型用途的部署设置")
        if type(self.model_gateway_max_concurrency) is not int or not 1 <= self.model_gateway_max_concurrency <= 64:
            raise ValueError("模型资源并发容量必须为 1 到 64 的整数")
        if self.model_resource_lock_directory:
            object.__setattr__(self, "model_resource_lock_directory", str(normalize_absolute_path(
                self.model_resource_lock_directory, field_name="model_resource_lock_directory")))


@dataclass(frozen=True, slots=True)
class ApplicationRuntimePlan:
    """组合正式运行和本地业务工作台共用的完整非认证运行计划。"""

    runtime_root: Path
    storage: RuntimeStoragePlan
    conversation: RuntimeConversationPlan
    request_governance: LocalRequestGovernanceConfig
    message_execution: MessageExecutionConfig
    upstreams: RuntimeUpstreamSettings
    authorization_catalog: AuthorizationCatalogState
    runtime_configuration: RuntimeConfiguration = DEFAULT_RUNTIME_CONFIGURATION
    build_commit: str = "local"
    direct_tls: bool = False
    plugin_configuration_file: str = ""

    def __post_init__(self) -> None:
        """保证运行根、组件 DTO 与 readiness 来源闭集均已冻结。"""

        object.__setattr__(
            self,
            "runtime_root",
            normalize_absolute_path(self.runtime_root, field_name="runtime_root"),
        )
        if not isinstance(self.storage, RuntimeStoragePlan):
            raise TypeError("ApplicationRuntimePlan.storage 类型非法")
        if not isinstance(self.conversation, RuntimeConversationPlan):
            raise TypeError("ApplicationRuntimePlan.conversation 类型非法")
        if not isinstance(self.request_governance, LocalRequestGovernanceConfig):
            raise TypeError("ApplicationRuntimePlan.request_governance 类型非法")
        if not isinstance(self.message_execution, MessageExecutionConfig):
            raise TypeError("ApplicationRuntimePlan.message_execution 类型非法")
        if not isinstance(self.upstreams, RuntimeUpstreamSettings):
            raise TypeError("ApplicationRuntimePlan.upstreams 类型非法")
        if not isinstance(self.authorization_catalog, AuthorizationCatalogState):
            raise TypeError("ApplicationRuntimePlan.authorization_catalog 类型非法")
        if self.plugin_configuration_file:
            object.__setattr__(self, "plugin_configuration_file", str(normalize_absolute_path(
                self.plugin_configuration_file, field_name="plugin_configuration_file")))


__all__ = (
    "ApplicationRuntimePlan",
    "RuntimeConversationPlan",
    "RuntimeStoragePlan",
    "RuntimeUpstreamSettings",
)
