"""为工作台和后台任务构造一致的存储、任务与模型配置。"""

from __future__ import annotations

from pydantic import ValidationInfo, field_validator, model_validator

from agent_contracts.deployment.configuration import parse_runtime_config_integer_text
from agent_contracts.runtime.model import validate_model_adapter_ref_text
from agent_contracts.runtime.options import ImplementationOptions
from app.settings.field_metadata import (
    ConfigPathPolicy,
    ConfigReferenceKind,
    ConfigValueNormalizer,
    config_field_value_policy,
)
from app.settings.invariants import validate_runtime_config_schema_invariants
from app.settings.sections.audit import AuditSettingsSection


class Settings(AuditSettingsSection):
    """工作台、任务执行器和维护命令使用的应用配置。"""

    @field_validator(
        "audit_retention_seconds",
        mode="before",
        check_fields=False,
    )
    @classmethod
    def _parse_evidence_retention_text(cls, value: object) -> object:
        """让运行配置与 evidence 以同一纯合同解释 PostgreSQL 保留期文本。

        参数:
            value（object）表示 Pydantic 前置阶段收到的保留期候选；环境来源为字符串，代码默认或
                显式模型输入也可能已经是整数。

        返回:
            object: 字符串按中央整数文本合同转为 ``int``；其他类型原样交给字段类型与范围约束。

        异常:
            ValueError: 字符串不符合 Settings 与 evidence 共用的十进制整数语法时抛出。
        """

        return parse_runtime_config_integer_text(value) if isinstance(value, str) else value

    @field_validator("*")
    @classmethod
    def _apply_config_value_policy(cls, value: object, info: ValidationInfo) -> object:
        """按字段 Schema 元数据执行统一的值规范化和安全校验。

        参数:
            value（object）表示 Pydantic 已完成字段类型解析的候选值。
            info（ValidationInfo）表示当前字段上下文；分派器只使用字段名读取同字段元数据。

        返回:
            object: 未声明策略时返回原值；字符串策略返回已规范化并通过引用或路径约束的值。

        异常:
            RuntimeError: 字段策略元数据缺失、非法或与投影语义矛盾时抛出并阻断配置装载。
            ValueError: 扩展参数、版本化实现引用或本地路径文本不符合声明策略时抛出。

        安全不变量:
            分派器覆盖全部 Settings 字段且只消费 :func:`config_field` 元数据，不维护 provider、adapter、
            target、options 或 credential 字段名清单。具体实现参数仍由注册项 compiler 二次解释。
        """

        field_name = info.field_name
        if field_name is None:
            raise RuntimeError("运行配置值策略缺少字段上下文")
        field_info = cls.model_fields.get(field_name)
        if field_info is None:
            raise RuntimeError(f"运行配置值策略引用未知字段: {field_name}")
        policy = config_field_value_policy(field_info, field_name=field_name)
        if (
            policy.normalizer is ConfigValueNormalizer.NONE
            and policy.reference_kind is ConfigReferenceKind.NONE
            and policy.path_policy is ConfigPathPolicy.NONE
        ):
            return value
        if not isinstance(value, str):
            raise ValueError(f"{field_name} 的声明值策略只接受字符串")
        normalized = value
        if policy.normalizer is ConfigValueNormalizer.STRIP_TEXT:
            normalized = normalized.strip()
        elif policy.normalizer is ConfigValueNormalizer.IMPLEMENTATION_OPTIONS:
            options = ImplementationOptions.parse(normalized.strip())
            normalized = ";".join(f"{key}={options[key]}" for key in options)
        if policy.path_policy is ConfigPathPolicy.OPTIONAL_LOCAL_FILE and (
            "://" in normalized or any(character in normalized for character in "\x00\r\n")
        ):
            raise ValueError(f"{field_name} 必须是本地文件路径")
        if normalized and policy.reference_kind is ConfigReferenceKind.MODEL_PROVIDER:
            normalized = validate_model_adapter_ref_text(normalized, field_name)
        return normalized

    @field_validator("storage_backup_key_file")
    @classmethod
    def _validate_storage_paths(cls, value: str, info: ValidationInfo) -> str:
        """校验备份密钥文件路径文本。

        参数:
            value（str）表示备份密钥文件路径。
            info（ValidationInfo）表示 Pydantic 字段上下文，用于定位具体配置键。

        返回:
            str: 非空且不是 URL 的路径文本。

        异常:
            ValueError: 路径为空或被配置成 URL 时抛出。
        """

        normalized = value.strip()
        if not normalized or "://" in normalized:
            raise ValueError(f"{info.field_name} 必须是非空本地路径")
        return normalized

    @model_validator(mode="after")
    def _validate_runtime_limits(self) -> Settings:
        """工作台仅装配应用运行域，逐项验证该域的全部组合约束。"""
        validate_runtime_config_schema_invariants(self, type(self).model_fields)
        return self
