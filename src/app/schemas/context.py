"""计算稳定会话归属并校验可信主体、组织和权限结构。"""

from __future__ import annotations

import base64
import hashlib
from typing import Literal

from pydantic import Field, field_validator, model_validator

from agent_contracts.foundation.context import PrincipalType
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from app.schemas.common import (
    StrictSchema,
    WireSafeRef,
    validate_safe_reference_text,
)

type IdentitySource = Literal["workbench"]


def conversation_owner_partition_ref(identity_source: IdentitySource, identity_partition_ref: str) -> str:
    """以来源和原认证分区生成稳定的会话归属，显示名称不参与计算。"""
    if identity_source != "workbench":
        raise ValueError("认证来源无效")
    validate_safe_reference_text(identity_partition_ref, "identity_partition_ref")
    payload = canonical_json_bytes_v1({
        "domain": "conversation-owner-v1",
        "identity_source": identity_source,
        "identity_partition_ref": identity_partition_ref,
    })
    return base64.urlsafe_b64encode(hashlib.sha256(payload).digest()).decode("ascii").rstrip("=")


class RequestedScope(StrictSchema):
    """当前会话的权限上限。

    字段:
        scope_refs（list[str]）是用户选择的权限子集。包含未授予的权限时拒绝创建会话。
    """

    scope_refs: list[WireSafeRef] = Field(min_length=0, max_length=64, description="会话所需的权限子集")

    @field_validator("scope_refs")
    @classmethod
    def _validate_scope_refs(cls, value: list[str]) -> list[str]:
        """校验会话权限集合。

        参数:
            value（list[str]）表示调用方声明希望使用的范围引用列表。

        返回:
            list[str]: 保持原顺序的唯一范围引用列表；元素安全语义由引用类型校验。
        """

        if len(value) != len(set(value)):
            raise ValueError("scope_refs 不得重复")
        return value


class TrustedIdentityContext(StrictSchema):
    """服务端可信身份上下文。

    字段:
        principal_id（str）表示实际认证源绑定的可信主体标识。
        principal_type（PrincipalType）表示受中立契约枚举约束的主体类型。
    """

    principal_id: str = Field(min_length=1, description="可信主体标识")
    principal_type: PrincipalType = Field(description="可信主体类型")

    @field_validator("principal_id")
    @classmethod
    def _validate_refs(cls, value: str, info: object) -> str:
        """校验可信身份字段。

        参数:
            value（str）表示实际认证源绑定的主体标识。
            info（object）表示 Pydantic 字段上下文，用于读取当前字段名并生成错误定位。

        返回:
            str: 通过安全引用校验后的可信身份字段值。
        """

        field_name = getattr(info, "field_name", "field")
        return validate_safe_reference_text(value, field_name)


class TrustedOrganizationContext(StrictSchema):
    """服务端可信组织上下文。

    字段:
        department_id（str）表示实际认证源确认的部门标识。
        position_ref（str | None）表示实际认证源确认的岗位引用。
    """

    department_id: str = Field(min_length=1, description="可信部门标识")
    position_ref: str | None = Field(default=None, description="可信岗位引用")

    @field_validator("department_id", "position_ref")
    @classmethod
    def _validate_refs(cls, value: str | None, info: object) -> str | None:
        """校验可信组织字段。

        参数:
            value（str | None）表示认证源确认的部门标识或岗位引用。
            info（object）表示 Pydantic 字段上下文，用于读取当前字段名并生成错误定位。

        返回:
            str | None: 空值保持为 `None`；非空值返回通过安全引用校验后的可信组织字段值。
        """

        if value is None:
            return None
        field_name = getattr(info, "field_name", "field")
        return validate_safe_reference_text(value, field_name)


class EffectiveScope(StrictSchema):
    """服务端裁决后的有效范围。

    字段:
        scope_refs（list[str]）表示当前认证源的权威 Scope，或由合法 ``requested_scope`` 进一步缩小后的
            当前请求有效范围。会话权限不能超出账号的当前授权。
    """

    scope_refs: list[str] = Field(default_factory=list, description="有效范围")

    @field_validator("scope_refs")
    @classmethod
    def _validate_scope_refs(cls, value: list[str]) -> list[str]:
        """校验服务端裁决后的有效范围集合。

        参数:
            value（list[str]）表示当前请求经认证与可选缩小后得到的有效范围引用列表。

        返回:
            list[str]: 每个元素均通过安全引用校验后的有效范围引用列表。
        """

        return [validate_safe_reference_text(item, "scope_refs") for item in value]


class TrustedContext(StrictSchema):
    """平台账户或持久任务委托的可信上下文，原认证分区参与会话归属校验。"""

    identity_source: Literal["workbench"] = Field(description="认证来源")
    identity_partition_ref: str = Field(min_length=1, max_length=256, description="原认证分区")
    authorization_space_ref: str = Field(min_length=43, max_length=43, description="共享会话归属分区")
    trace_id: str = Field(min_length=1, max_length=128, description="请求关联引用")
    credential_ref: str = Field(min_length=1, max_length=256, description="当前认证凭据或任务委托的非秘密引用")
    auth_session_ref: str = Field(min_length=1, max_length=256, description="当前认证会话或任务委托引用")
    org_context_ref: str = Field(min_length=1, max_length=256, description="组织上下文引用")
    permission_snapshot_ref: str = Field(min_length=1, max_length=256, description="权限快照引用")
    permission_epoch: str = Field(min_length=1, max_length=128, description="权限版本引用")
    visible_tool_refs: tuple[str, ...] = Field(description="可见工具闭集")
    tool_catalog_version: str = Field(min_length=1, max_length=128, description="工具目录版本")
    tool_catalog_hash: str = Field(min_length=43, max_length=128, description="工具目录摘要")
    identity: TrustedIdentityContext = Field(description="可信身份")
    organization: TrustedOrganizationContext = Field(description="可信组织")
    effective_scope: EffectiveScope = Field(description="有效访问范围")

    @field_validator("authorization_space_ref")
    @classmethod
    def _validate_authorization_space_ref(cls, value: str) -> str:
        """校验共享会话库的固定长度归属引用。

        参数:
            value（str）表示从认证来源与原分区投影得到的引用。

        返回:
            str: 通过安全引用校验的授权空间引用。
        """

        return validate_safe_reference_text(value, "authorization_space_ref")

    @model_validator(mode="after")
    def _validate_source_binding(self) -> TrustedContext:
        """核对会话归属与服务器签发的身份分区。"""
        if self.authorization_space_ref != conversation_owner_partition_ref(
            self.identity_source,
            self.identity_partition_ref,
        ):
            raise ValueError("会话归属分区与认证来源不一致")
        return self

    @field_validator(
        "identity_partition_ref",
        "trace_id",
        "credential_ref",
        "auth_session_ref",
        "org_context_ref",
        "permission_snapshot_ref",
        "permission_epoch",
        "tool_catalog_version",
        "tool_catalog_hash",
    )
    @classmethod
    def _validate_binding_refs(cls, value: str | None, info: object) -> str | None:
        """校验请求级认证、会话、组织、权限与目录引用。

        参数:
            value（str）表示当前绑定字段值。
            info（object）表示 Pydantic 字段上下文，用于取得字段名。

        返回:
            str: 通过安全引用校验的绑定字段值。
        """

        field_name = getattr(info, "field_name", "field")
        return None if value is None else validate_safe_reference_text(value, field_name)

    @field_validator("visible_tool_refs")
    @classmethod
    def _validate_visible_tool_refs(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """校验可见工具闭集的顺序、唯一性与引用形态。

        参数:
            value（tuple[str, ...]）表示身份与授权快照按本地目录顺序返回的可见工具引用。

        返回:
            tuple[str, ...]: 校验后的原有序闭集。

        异常:
            ValueError: 集合重复或引用不安全时抛出。
        """

        if len(value) != len(set(value)):
            raise ValueError("visible_tool_refs 不得重复")
        return tuple(validate_safe_reference_text(item, "visible_tool_refs") for item in value)
