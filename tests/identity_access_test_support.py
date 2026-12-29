"""创建本地账户与工作台分区的可信请求上下文。"""

from __future__ import annotations

from collections.abc import Sequence

from agent_contracts.foundation.context import PrincipalType
from app.schemas.context import (
    EffectiveScope,
    TrustedContext,
    TrustedIdentityContext,
    TrustedOrganizationContext,
    conversation_owner_partition_ref,
)

TEST_AUTHORIZATION_SPACE_REF = "A" * 22


def build_test_trusted_context(
    *,
    scope_refs: Sequence[str],
    visible_tool_refs: Sequence[str] = (),
    authorization_space_ref: str = TEST_AUTHORIZATION_SPACE_REF,
    principal_id: str = "principal_unit",
    trace_id: str = "trace_unit",
) -> TrustedContext:
    """按工作台的账号分区构造测试会话的可信上下文。

    ``authorization_space_ref`` 输入保存为 ``identity_partition_ref``，并与工作台来源一起派生
    输出的会话归属 ``authorization_space_ref``；输入分区与输出归属不能直接混用。
    ``scope_refs`` 显式指定有效 Scope，``visible_tool_refs`` 缺省为空且与 Scope 独立裁决；
    ``principal_id`` 指定合成成员，其余身份字段使用固定样例。归属派生和 Schema 校验均在内存完成。
    """
    return TrustedContext(
        identity_source="workbench",
        identity_partition_ref=authorization_space_ref,
        authorization_space_ref=conversation_owner_partition_ref("workbench", authorization_space_ref),
        trace_id=trace_id,
        credential_ref="session_unit",
        auth_session_ref="J" * 43,
        org_context_ref="org_context_unit",
        permission_snapshot_ref="permission_snapshot_unit",
        permission_epoch="permission_epoch_unit",
        visible_tool_refs=tuple(visible_tool_refs),
        tool_catalog_version="tool_catalog_v1",
        tool_catalog_hash="T" * 43,
        identity=TrustedIdentityContext(
            principal_id=principal_id,
            principal_type=PrincipalType.USER,
        ),
        organization=TrustedOrganizationContext(
            department_id="department_unit",
            position_ref="position_unit",
        ),
        effective_scope=EffectiveScope(scope_refs=list(scope_refs)),
    )


def build_test_workbench_context(partition: str) -> TrustedContext:
    """构造与其他账号隔离的工作台身份，复用公共授权字段。"""
    return build_test_trusted_context(scope_refs=("ai.conversations.write",), authorization_space_ref=partition)
