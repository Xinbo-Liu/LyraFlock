"""声明各职责 PostgreSQL Secret、共同存储代次及会话、容量和灾备预算。"""

from __future__ import annotations

from typing import Literal

from pydantic import ValidationInfo, field_validator

from agent_contracts.deployment.runtime_layout import (
    STORAGE_BACKUP_KEY_PATH,
)
from agent_contracts.foundation.references import is_managed_storage_reference
from app.schemas.common import validate_safe_reference_text
from app.schemas.limits import (
    CONVERSATION_DETAIL_DEFAULT_MESSAGE_LIMIT,
    CONVERSATION_DETAIL_MAX_MESSAGE_LIMIT,
    CONVERSATION_LIST_DEFAULT_LIMIT,
    CONVERSATION_LIST_MAX_LIMIT,
    DEFAULT_MESSAGE_ACCOUNT_RATE_LIMIT_PER_MINUTE,
    DEFAULT_MESSAGE_CONCURRENCY_LEASE_SECONDS,
    DEFAULT_MESSAGE_CONVERSATION_CONCURRENCY_LIMIT,
    DEFAULT_MESSAGE_CONVERSATION_RATE_LIMIT_PER_MINUTE,
    DEFAULT_MESSAGE_GLOBAL_CONCURRENCY_LIMIT,
    MESSAGE_RATE_WINDOW_SECONDS,
)
from app.settings.field_metadata import (
    ConfigDeploymentExposure,
    ConfigInputKind,
    RuntimeConfigGroup,
    config_field,
)
from app.settings.sections._shared import (
    _GIB,
    _LOCAL_PATH_VALUE_CONTRACT,
    _MANAGED_STORAGE_REF_VALUE_CONTRACT,
    _MIB,
)
from app.settings.sections.runtime import RuntimeSettingsSection


class ConversationStorageSettingsSection(RuntimeSettingsSection):
    """向 Settings 追加会话预算、数据库 Secret 和代次、容量维护及备份恢复参数。"""

    conversation_postgres_secret_file: str = config_field(
        RuntimeConfigGroup.STORAGE,
        local_path=True,
        deployment_exposure=ConfigDeploymentExposure.COMPOSE_MANAGED,
        input_kind=ConfigInputKind.SECRET_FILE_REFERENCE,
        deployment_reason="应用数据库的会话任务职责角色与实例身份由可信安装配置绑定",
        default=".local_secrets/app_core_postgres",
        value_contract=_LOCAL_PATH_VALUE_CONTRACT,
        description="会话与任务 PostgreSQL 专用角色的私密配置文件",
    )

    wb_identity_postgres_secret_file: str = config_field(
        RuntimeConfigGroup.STORAGE,
        local_path=True,
        deployment_exposure=ConfigDeploymentExposure.COMPOSE_MANAGED,
        input_kind=ConfigInputKind.SECRET_FILE_REFERENCE,
        deployment_reason="应用数据库的账户和组织职责角色与实例身份由可信安装配置绑定",
        default=".local_secrets/wb_identity_postgres",
        value_contract=_LOCAL_PATH_VALUE_CONTRACT,
        description="账户和组织 PostgreSQL 专用角色的私密配置文件",
    )

    wb_upload_postgres_secret_file: str = config_field(
        RuntimeConfigGroup.STORAGE,
        local_path=True,
        deployment_exposure=ConfigDeploymentExposure.COMPOSE_MANAGED,
        input_kind=ConfigInputKind.SECRET_FILE_REFERENCE,
        deployment_reason="应用数据库的附件与上传职责角色与实例身份由可信安装配置绑定",
        default=".local_secrets/wb_upload_postgres",
        value_contract=_LOCAL_PATH_VALUE_CONTRACT,
        description="附件与上传 PostgreSQL 专用角色的私密配置文件",
    )

    wb_ocr_postgres_secret_file: str = config_field(
        RuntimeConfigGroup.STORAGE,
        local_path=True,
        deployment_exposure=ConfigDeploymentExposure.COMPOSE_MANAGED,
        input_kind=ConfigInputKind.SECRET_FILE_REFERENCE,
        deployment_reason="应用数据库的文字识别职责角色与实例身份由可信安装配置绑定",
        default=".local_secrets/wb_ocr_postgres",
        value_contract=_LOCAL_PATH_VALUE_CONTRACT,
        description="文字识别 PostgreSQL 专用角色的私密配置文件",
    )

    storage_generation: str = config_field(
        RuntimeConfigGroup.STORAGE,
        deployment_exposure=ConfigDeploymentExposure.COMPOSE_MANAGED,
        deployment_reason="应用数据库逻辑代次由部署 plan 与物理实例绑定，Profile 不得手工选择",
        default="storage_generation_local",
        value_contract=_MANAGED_STORAGE_REF_VALUE_CONTRACT,
        description="认证、会话等 Schema 共同绑定的受控存储代次引用",
    )

    conversation_list_default_limit: int = config_field(
        RuntimeConfigGroup.CONVERSATION,
        default=CONVERSATION_LIST_DEFAULT_LIMIT,
        ge=1,
        le=CONVERSATION_LIST_MAX_LIMIT,
        value_unit="会话条数",
        description="会话列表默认窗口大小",
    )

    conversation_list_max_limit: int = config_field(
        RuntimeConfigGroup.CONVERSATION,
        default=CONVERSATION_LIST_MAX_LIMIT,
        ge=1,
        le=CONVERSATION_LIST_MAX_LIMIT,
        value_unit="会话条数",
        description="会话列表最大窗口大小",
    )

    conversation_detail_default_message_limit: int = config_field(
        RuntimeConfigGroup.CONVERSATION,
        default=CONVERSATION_DETAIL_DEFAULT_MESSAGE_LIMIT,
        ge=1,
        le=CONVERSATION_DETAIL_MAX_MESSAGE_LIMIT,
        value_unit="消息条数",
        description="会话详情默认消息窗口大小",
    )

    conversation_detail_max_message_limit: int = config_field(
        RuntimeConfigGroup.CONVERSATION,
        default=CONVERSATION_DETAIL_MAX_MESSAGE_LIMIT,
        ge=1,
        le=CONVERSATION_DETAIL_MAX_MESSAGE_LIMIT,
        value_unit="消息条数",
        description="会话详情最大消息窗口大小",
    )



    message_account_rate_limit_per_minute: int = config_field(
        RuntimeConfigGroup.CONVERSATION,
        default=DEFAULT_MESSAGE_ACCOUNT_RATE_LIMIT_PER_MINUTE,
        ge=1,
        le=10_000,
        value_unit="请求/分钟",
        description="同一账号每分钟发送的消息总数，包含协作分支",
    )

    message_conversation_rate_limit_per_minute: int = config_field(
        RuntimeConfigGroup.CONVERSATION,
        default=DEFAULT_MESSAGE_CONVERSATION_RATE_LIMIT_PER_MINUTE,
        ge=1,
        le=10_000,
        value_unit="请求/分钟",
        description="单会话消息分钟限额",
    )

    message_rate_window_seconds: int = config_field(
        RuntimeConfigGroup.CONVERSATION,
        default=MESSAGE_RATE_WINDOW_SECONDS,
        ge=MESSAGE_RATE_WINDOW_SECONDS,
        le=MESSAGE_RATE_WINDOW_SECONDS,
        value_unit="秒",
        description="消息每分钟配额的固定统计窗口秒数",
    )

    workbench_agents_enabled: bool = config_field(
        RuntimeConfigGroup.CONVERSATION,
        default=True,
        description="工作台智能体目录及新智能体任务。关闭前须排空协作组，历史结果仍按原智能体权限核验",
    )

    workbench_collaboration_mode: Literal["paused", "manual", "auto"] = config_field(
        RuntimeConfigGroup.CONVERSATION,
        default="auto",
        description="新协作受理范围。paused 只处理已有组，manual 允许新手动任务，auto 同时允许自动规划",
    )

    workbench_conversation_active_tasks: int = config_field(
        RuntimeConfigGroup.CONVERSATION,
        default=4,
        ge=0,
        le=32,
        value_unit="任务数",
        description="工作台单会话活动任务上限，零表示关闭新并行受理",
    )

    workbench_account_active_tasks: int = config_field(
        RuntimeConfigGroup.CONVERSATION,
        default=6,
        ge=1,
        le=128,
        value_unit="任务数",
        description="工作台单账号活动任务上限，含排队、执行和等待补答的任务",
    )

    message_global_concurrency_limit: int = config_field(
        RuntimeConfigGroup.CONVERSATION,
        default=DEFAULT_MESSAGE_GLOBAL_CONCURRENCY_LIMIT,
        ge=1,
        le=1_000,
        value_unit="并发执行数",
        description="全服务消息并发上限",
    )

    message_conversation_concurrency_limit: int = config_field(
        RuntimeConfigGroup.CONVERSATION,
        default=DEFAULT_MESSAGE_CONVERSATION_CONCURRENCY_LIMIT,
        ge=1,
        le=1,
        value_unit="并发执行数",
        description="单会话消息并发上限",
    )

    message_concurrency_lease_seconds: int = config_field(
        RuntimeConfigGroup.CONVERSATION,
        default=DEFAULT_MESSAGE_CONCURRENCY_LEASE_SECONDS,
        ge=1,
        le=3_600,
        value_unit="秒",
        description="消息并发租约秒数",
    )

    message_idempotency_retention_seconds: int = config_field(
        RuntimeConfigGroup.CONVERSATION,
        default=604_800,
        ge=604_800,
        le=604_800,
        value_unit="秒",
        description="完成或失败消息幂等记录固定保留 7 天",
    )


    message_lease_heartbeat_seconds: int = config_field(
        RuntimeConfigGroup.CONVERSATION,
        default=30,
        ge=1,
        le=1_200,
        value_unit="秒",
        description="消息租约心跳秒数",
    )

    message_idempotency_in_progress_ttl_seconds: int = config_field(
        RuntimeConfigGroup.CONVERSATION,
        default=180,
        ge=30,
        le=7_200,
        value_unit="秒",
        description="处理中幂等记录失效秒数",
    )

    message_execution_deadline_seconds: int = config_field(
        RuntimeConfigGroup.CONVERSATION,
        default=45,
        ge=1,
        le=600,
        value_unit="秒",
        description="消息受理及回执提交的请求截止秒数",
    )

    conversation_deleted_retention_seconds: int = config_field(
        RuntimeConfigGroup.CONVERSATION,
        default=604_800,
        ge=604_800,
        le=604_800,
        value_unit="秒",
        description="软删除会话自动清理前固定保留 7 天；允许显式永久删除",
    )

    conversation_max_messages: int = config_field(
        RuntimeConfigGroup.CONVERSATION,
        default=2_000,
        ge=1,
        le=100_000,
        value_unit="消息条数",
        description="单会话消息数量上限",
    )


    storage_max_bytes: int = config_field(
        RuntimeConfigGroup.STORAGE,
        default=4 * _GIB,
        ge=256 * _MIB,
        value_unit="字节",
        description="PostgreSQL 当前应用数据库大小的配置上限，单位字节",
    )

    storage_warning_ratio: float = config_field(
        RuntimeConfigGroup.STORAGE,
        default=0.80,
        gt=0.0,
        lt=1.0,
        value_unit="比例（0–1）",
        description="存储容量告警比例",
    )

    storage_block_ratio: float = config_field(
        RuntimeConfigGroup.STORAGE,
        default=0.95,
        gt=0.0,
        le=1.0,
        value_unit="比例（0–1）",
        description="存储容量阻写比例",
    )

    storage_disk_warning_free_bytes: int = config_field(
        RuntimeConfigGroup.STORAGE,
        default=2 * _GIB,
        ge=128 * _MIB,
        value_unit="字节",
        description="宿主卷剩余空间告警字节数",
    )

    storage_disk_block_free_bytes: int = config_field(
        RuntimeConfigGroup.STORAGE,
        default=1 * _GIB,
        ge=64 * _MIB,
        value_unit="字节",
        description="宿主卷剩余空间阻写字节数",
    )

    storage_disk_warning_free_ratio: float = config_field(
        RuntimeConfigGroup.STORAGE,
        default=0.10,
        gt=0.0,
        lt=1.0,
        value_unit="比例（0–1）",
        description="宿主卷剩余空间告警比例",
    )

    storage_disk_block_free_ratio: float = config_field(
        RuntimeConfigGroup.STORAGE,
        default=0.05,
        gt=0.0,
        lt=1.0,
        value_unit="比例（0–1）",
        description="宿主卷剩余空间阻写比例",
    )

    storage_maintenance_interval_seconds: int = config_field(
        RuntimeConfigGroup.STORAGE,
        default=3_600,
        ge=60,
        le=86_400,
        value_unit="秒",
        description="存储维护任务执行间隔秒数",
    )

    storage_maintenance_batch_size: int = config_field(
        RuntimeConfigGroup.STORAGE,
        default=100,
        ge=1,
        le=100,
        value_unit="会话/批",
        description="单批清理会话数量",
    )

    storage_maintenance_max_batches: int = config_field(
        RuntimeConfigGroup.STORAGE,
        default=10,
        ge=1,
        le=10,
        value_unit="批/轮",
        description="单轮维护最大批次数",
    )

    storage_backup_key_file: str = config_field(
        RuntimeConfigGroup.STORAGE,
        local_path=True,
        input_kind=ConfigInputKind.SECRET_FILE_REFERENCE,
        deployment_exposure=ConfigDeploymentExposure.COMPOSE_MANAGED,
        deployment_reason="备份密钥路径由 Compose Secret 挂载点固定，env.template 只保存宿主 Secret 文件路径",
        default=STORAGE_BACKUP_KEY_PATH,
        value_contract=_LOCAL_PATH_VALUE_CONTRACT,
        description="32 字节 PostgreSQL 备份与会话删除墓碑账本共用的加密密钥文件路径",
    )

    @field_validator(
        "conversation_postgres_secret_file", "wb_identity_postgres_secret_file",
        "wb_upload_postgres_secret_file", "wb_ocr_postgres_secret_file",
    )
    @classmethod
    def _validate_postgres_secret_path(cls, value: str, info: ValidationInfo) -> str:
        """校验应用 PostgreSQL 会话存储的 Secret 文件路径。

        参数:
            value（str）表示统一配置入口提供的私密文件路径。
            info（ValidationInfo）表示当前会话存储的 Secret 路径字段。

        返回:
            str: 去除首尾空白后的路径文本。

        异常:
            ValueError: 路径为空或被写成 URL 时抛出。
        """

        normalized = value.strip()
        if not normalized:
            raise ValueError(f"{info.field_name} 不能为空")
        if "://" in normalized:
            raise ValueError(f"{info.field_name} 不得是 URL")
        return normalized

    @field_validator("storage_generation")
    @classmethod
    def _validate_storage_generation(cls, value: str, info: ValidationInfo) -> str:
        """校验应用 PostgreSQL 各域与部署状态共用的存储代次。

        参数:
            value（str）表示待规范化的存储代次引用。
            info（ValidationInfo）表示当前字段定位。

        返回:
            str: 去除首尾空白且符合控制面引用闭集的值。

        异常:
            ValueError: 引用首字符、ASCII 字符集、长度或公开安全语义不合法时抛出。
        """

        normalized = value.strip()
        field_name = info.field_name or "storage_generation"
        if not is_managed_storage_reference(normalized):
            raise ValueError(f"{field_name} 不符合存储控制面引用闭集")
        return validate_safe_reference_text(normalized, field_name)
