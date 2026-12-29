"""声明日常问答模型 provider 引用、私密凭证文件和实现专属目标，并登记到中立运行 DTO 的投影关系。"""

from __future__ import annotations

from agent_contracts.runtime.model_configuration import MAX_MODEL_RESOURCE_SLOTS
from app.settings.field_metadata import (
    ConfigActivationRole,
    ConfigDeploymentExposure,
    ConfigInputKind,
    ConfigPathPolicy,
    ConfigProjectionSourceKind,
    ConfigReferenceKind,
    ConfigValueNormalizer,
    RuntimeConfigGroup,
    config_field,
)
from app.settings.sections._shared import (
    _IMPLEMENTATION_OPTIONS_VALUE_CONTRACT,
    _MODEL_PROVIDER_REF_VALUE_CONTRACT,
    _OPTIONAL_CREDENTIAL_PATH_VALUE_CONTRACT,
)
from app.settings.sections.conversation_storage import ConversationStorageSettingsSection


class ModelSettingsSection(ConversationStorageSettingsSection):
    """向 Settings 追加日常问答模型的启用引用、凭证文件及由所选 compiler 解释的专属参数。"""

    model_gateway_additional_models: str = config_field(
        RuntimeConfigGroup.MODEL, default="", repr=False,
        value_contract="空值或最多 31 个额外模型的 JSON 数组，编码上限 64 KiB；同一提供方及模型名只能登记一次",
        description="其他已登记的对话模型 JSON 数组，每项包含 provider_ref、provider_options 和可选凭据文件或静态参数",
    )

    model_gateway_max_concurrency: int = config_field(
        RuntimeConfigGroup.MODEL,
        default=1,
        ge=1,
        le=MAX_MODEL_RESOURCE_SLOTS,
        value_unit="个调用",
        description="同一模型资源的实际并发槽位数；应用、评测与受管容量清单必须一致，变更前排空服务",
    )

    model_resource_lock_directory: str = config_field(
        RuntimeConfigGroup.MODEL,
        local_path=True,
        value_normalizer=ConfigValueNormalizer.STRIP_TEXT,
        default="",
        value_contract=(
            "未配置模型时可留空；已配置模型仅在容量为 1 且无独立评测进程的本地运行中可留空；"
            "受管部署提供 root 持有的绝对资源锁目录"
        ),
        description="工作台、正式应用与评测共用的模型资源锁目录；无秘密内容，调用方不能创建或替换文件",
    )

    model_gateway_provider_ref: str = config_field(
        RuntimeConfigGroup.MODEL,
        projection_ref="model_daily.provider_ref",
        activation_role=ConfigActivationRole.TRIGGER,
        value_normalizer=ConfigValueNormalizer.STRIP_TEXT,
        reference_kind=ConfigReferenceKind.MODEL_PROVIDER,
        default="",
        value_contract=_MODEL_PROVIDER_REF_VALUE_CONTRACT,
        description="日常问答模型的版本化 provider 实现引用；空值禁用真实模型",
    )

    model_gateway_credential_file: str = config_field(
        RuntimeConfigGroup.MODEL,
        local_path=True,
        input_kind=ConfigInputKind.SECRET_FILE_REFERENCE,
        deployment_exposure=ConfigDeploymentExposure.COMPOSE_MANAGED,
        deployment_reason="模型 provider 凭证路径由 Compose Secret 挂载点固定，env.template 只保存宿主文件路径",
        projection_ref="model_daily.credential",
        projection_source_kind=ConfigProjectionSourceKind.CREDENTIAL_FILE,
        activation_role=ConfigActivationRole.INERT,
        value_normalizer=ConfigValueNormalizer.STRIP_TEXT,
        path_policy=ConfigPathPolicy.OPTIONAL_LOCAL_FILE,
        default="",
        value_contract=_OPTIONAL_CREDENTIAL_PATH_VALUE_CONTRACT,
        description="日常问答 provider 私密凭证文件；是否允许或必需由注册项声明，只接受文件引用",
    )

    model_gateway_provider_options: str = config_field(
        RuntimeConfigGroup.MODEL,
        projection_ref="model_daily.provider_options",
        activation_role=ConfigActivationRole.DEPENDENT,
        value_normalizer=ConfigValueNormalizer.IMPLEMENTATION_OPTIONS,
        default="",
        repr=False,
        value_contract=_IMPLEMENTATION_OPTIONS_VALUE_CONTRACT,
        description="提供方部署参数；vLLM 仅接受服务和容量绑定，生成策略由实例模型档位管理",
    )

    model_gateway_timeout_seconds: float = config_field(
        RuntimeConfigGroup.MODEL,
        projection_ref="model_daily.timeout_seconds",
        activation_role=ConfigActivationRole.BASELINE,
        default=30.0,
        gt=0.0,
        le=600.0,
        value_unit="秒",
        description=(
            "静态提供方（Ollama）的单次模型生成截止；vLLM 使用实例档位，此字段仅可保留默认值；"
            "启动与清理的每个等待阶段最多 min(配置值, 30 秒)"
        ),
    )

    model_gateway_temperature: float = config_field(
        RuntimeConfigGroup.MODEL,
        projection_ref="model_daily.temperature",
        activation_role=ConfigActivationRole.BASELINE,
        default=0.2,
        ge=0.0,
        le=2.0,
        value_unit="无量纲采样参数",
        description="静态提供方（Ollama）的采样温度；vLLM 使用实例档位，此字段仅可保留默认值",
    )
