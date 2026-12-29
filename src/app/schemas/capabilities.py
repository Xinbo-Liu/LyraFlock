"""定义能力目录公开项、限制说明和展示卡片 Schema，并约束公开文本不得泄露运行配置或内部目标。

本模块定义能力查询 API 与工作台展示使用的 `data` 结构。能力目录只公开当前可用能力、
当前受限边界、前端展示卡片和安全示例或边界示例文本，不返回模型配置、prompt、真实地址、token、adapter
原始响应或内部策略引用。
"""

from enum import StrEnum
from typing import Literal

from pydantic import Field, field_validator, model_validator

from app.schemas.common import (
    StrictSchema,
    WireSafeRef,
    validate_public_text_no_environment_ref,
    validate_safe_reference_text,
)
from app.schemas.conversation import ConversationMessageDisplay


class CapabilityStatus(StrEnum):
    """能力公开状态枚举，与当前冻结 wire 的可用/受限两态保持一致。"""

    AVAILABLE = "available"
    LIMITED = "limited"


class CapabilityCategory(StrEnum):
    """能力类别枚举。"""

    CHAT = "chat"
    BUSINESS = "business"
    MATERIAL = "material"
    SYSTEM = "system"


class CapabilityItem(StrictSchema):
    """能力目录项。

    字段:
        capability_id（str）表示能力目录中的稳定公开引用。
        category（CapabilityCategory）表示能力所属类别。
        title（str）表示用户可见能力名称。
        summary（str）表示当前能力范围摘要。
        status（CapabilityStatus）表示能力当前可用或受限状态。
        entrypoint（str）表示能力的公开入口引用，不暴露真实 URL、系统路径、代码路径或内部实现。
        limitations（list[str]）表示关联的公开限制项引用。
        example_messages（list[str]）表示安全示例或受限边界示例文本。
    """

    capability_id: str = Field(min_length=1, description="能力引用")
    category: CapabilityCategory = Field(description="能力类别")
    plugin_id: str | None = Field(default=None, min_length=1, max_length=96, description="所属插件；内置能力为空")
    kind: Literal["conversation", "tool", "material", "system"] = Field(default="system", description="能力类型")
    title: str = Field(min_length=1, max_length=120, description="能力名称")
    summary: str = Field(min_length=1, max_length=500, description="能力摘要")
    status: CapabilityStatus = Field(description="能力状态")
    entrypoint: str = Field(min_length=1, description="入口引用")
    limitations: list[str] = Field(default_factory=list, max_length=32, description="限制引用")
    example_messages: list[str] = Field(default_factory=list, max_length=6, description="示例文本")

    @field_validator("capability_id", "entrypoint", "limitations")
    @classmethod
    def _validate_refs(cls, value: str | list[str], info: object) -> str | list[str]:
        """校验能力目录中的公开引用。

        参数:
            value（str | list[str]）表示能力引用、入口引用或限制引用集合。
            info（object）表示 Pydantic 字段上下文，用于读取字段名。

        返回:
            str | list[str]: 通过安全引用校验后的原字符串或字符串列表。
        """

        field_name = getattr(info, "field_name", "field")
        if isinstance(value, list):
            return [validate_safe_reference_text(item, field_name) for item in value]
        return validate_safe_reference_text(value, field_name)

    @field_validator("title", "summary", "example_messages")
    @classmethod
    def _validate_public_text(cls, value: str | list[str], info: object) -> str | list[str]:
        """校验能力目录中的公开文本。

        参数:
            value（str | list[str]）表示能力名称、能力摘要或示例文本集合。
            info（object）表示 Pydantic 字段上下文，用于读取字段名。

        返回:
            str | list[str]: 不包含环境引用、路径、连接串或内部地址的公开文本。
        """

        field_name = getattr(info, "field_name", "field")
        if isinstance(value, list):
            if field_name == "example_messages" and any(not 1 <= len(item) <= 300 for item in value):
                raise ValueError("example_messages 每项必须是 1～300 字符")
            return [validate_public_text_no_environment_ref(item, field_name) for item in value]
        return validate_public_text_no_environment_ref(value, field_name)

    @model_validator(mode="after")
    def validate_limited_items_have_limitation(self) -> "CapabilityItem":
        """校验能力状态与限制引用一致。

        返回:
            CapabilityItem: 已通过能力状态一致性校验的目录项。

        异常:
            ValueError: 受限能力缺少限制引用或限制引用重复时抛出。
        """

        if self.status is CapabilityStatus.LIMITED and not self.limitations:
            raise ValueError("受限能力必须关联限制引用")
        if len(self.limitations) != len(set(self.limitations)):
            raise ValueError("能力限制引用不得重复")
        return self


class CapabilityLimitation(StrictSchema):
    """能力受限边界。

    字段:
        limitation_id（str）表示限制项稳定公开引用。
        title（str）表示用户可见限制名称。
        reason（str）表示当前受限原因。
        user_guidance（str）表示用户下一步可执行的补充方式。
        blocked_by（list[str]）表示阻断该能力的公开来源引用。
    """

    limitation_id: WireSafeRef = Field(description="限制引用")
    title: str = Field(min_length=1, max_length=120, description="限制名称")
    reason: str = Field(min_length=1, max_length=500, description="受限原因")
    user_guidance: str = Field(min_length=1, max_length=500, description="用户指引")
    blocked_by: list[WireSafeRef] = Field(default_factory=list, max_length=32, description="阻断引用")

    @field_validator("title", "reason", "user_guidance")
    @classmethod
    def _validate_public_text(cls, value: str, info: object) -> str:
        """校验能力限制中的公开文本。

        参数:
            value（str）表示限制名称、受限原因或用户指引。
            info（object）表示 Pydantic 字段上下文，用于读取字段名。

        返回:
            str: 不包含环境引用、路径、连接串或内部地址的公开文本。
        """

        field_name = getattr(info, "field_name", "field")
        return validate_public_text_no_environment_ref(value, field_name)


class CapabilityCatalogData(StrictSchema):
    """能力目录响应 `data`。

    字段:
        catalog_ref（str）表示能力目录版本引用。
        summary（str）表示用户可见能力摘要。
        items（list[CapabilityItem]）表示当前可公开的能力目录项。
        limitations（list[CapabilityLimitation]）表示当前公开受限边界。
        display（ConversationMessageDisplay）表示可复用于会话消息的展示卡片。
    """

    catalog_ref: WireSafeRef = Field(description="能力目录引用")
    summary: str = Field(min_length=1, max_length=1000, description="能力摘要")
    items: list[CapabilityItem] = Field(min_length=1, max_length=512, description="能力目录项")
    limitations: list[CapabilityLimitation] = Field(default_factory=list, max_length=100, description="受限边界")
    display: ConversationMessageDisplay = Field(default_factory=ConversationMessageDisplay, description="展示模型")

    @field_validator("summary")
    @classmethod
    def _validate_summary(cls, value: str) -> str:
        """校验能力目录摘要。

        参数:
            value（str）表示准备公开给用户的能力摘要。

        返回:
            str: 不包含环境引用、路径、连接串或内部地址的能力摘要。
        """

        return validate_public_text_no_environment_ref(value, "summary")

    @model_validator(mode="after")
    def validate_unique_catalog_refs(self) -> "CapabilityCatalogData":
        """校验能力和限制引用完整性。

        返回:
            CapabilityCatalogData: 所有能力引用唯一、限制引用唯一且能力限制引用均存在的目录数据。

        异常:
            ValueError: 任一能力引用重复、限制引用重复或能力引用不存在的限制项时抛出。
        """

        capability_refs = [item.capability_id for item in self.items]
        limitation_refs = [item.limitation_id for item in self.limitations]
        limitation_ref_set = set(limitation_refs)
        if len(capability_refs) != len(set(capability_refs)):
            raise ValueError("capability_id 不得重复")
        if len(limitation_refs) != len(set(limitation_refs)):
            raise ValueError("limitation_id 不得重复")
        if any(len(item.limitations) != len(set(item.limitations)) for item in self.items):
            raise ValueError("能力限制引用不得重复")
        dangling_refs = sorted(
            {
                limitation_ref
                for item in self.items
                for limitation_ref in item.limitations
                if limitation_ref not in limitation_ref_set
            }
        )
        if dangling_refs:
            raise ValueError("能力限制引用必须存在于 limitations")
        return self
