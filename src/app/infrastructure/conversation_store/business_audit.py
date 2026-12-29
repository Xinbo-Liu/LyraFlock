"""PostgreSQL 业务审计记录的单一编码、插入与严格解码边界。

本模块处理 ``BusinessAuditRecord`` 与 ``business_audit_events`` 行之间的确定性映射，并实现独立审计写入。
``insert_business_audit`` 使用调用方的连接和事务；``append_business_audit`` 在共享 Store 锁内打开连接，
以短事务写入独立记录，由连接上下文提交或回滚。审计字段不在此处投影到 HTTP、日志和 SSE。
"""

from __future__ import annotations

from app.application.business_audit import (
    BusinessAuditEventType,
    BusinessAuditRecord,
    BusinessAuditResult,
    RequestedScopeComparison,
)
from app.infrastructure.conversation_store.json_codec import dump_datetime as _dump_datetime
from app.infrastructure.conversation_store.json_codec import load_datetime as _load_datetime
from app.infrastructure.conversation_store.runtime_host import ConversationStoreRuntimeHost
from app.infrastructure.postgres import PostgresRow, PostgresTransaction
from app.infrastructure.postgres.values import (
    optional_record_integer,
    required_record_integer,
    required_record_text,
)
from app.infrastructure.task_locks import lock_knowledge_projection
from app.schemas.context import IdentitySource
from app.schemas.response import ErrorCode


class ConversationBusinessAuditMixin(ConversationStoreRuntimeHost):
    """实现不依赖会话对象存在的独立业务审计写入端口。

    职责:
        保存授权门禁在业务对象创建前产生的拒绝审计；成功创建和删除审计由对应工作单元原子写入。

    边界:
        不读取或返回审计明细，不写会话、消息或任务正文事件，也不把 数据库事务拆出调用方异步边界。
    """

    async def append_business_audit(self, record: BusinessAuditRecord) -> None:
        """以单一短事务写入一条独立业务审计。

        参数:
            record（BusinessAuditRecord）表示已完成全字段归因和脱敏裁决的业务审计记录。

        返回:
            None: 记录成功提交时不产生额外值。

        事务:
            在共享 Store 锁内使用 会话身份与行锁；唯一性或 Schema 校验失败时完整回滚。
        """
        async with self._connect() as connection:
            await lock_knowledge_projection(connection, shared=True)
            await insert_business_audit(connection, record)


async def insert_business_audit(connection: PostgresTransaction, record: BusinessAuditRecord) -> None:
    """在调用方当前事务插入一条完整业务审计记录。

    参数:
        connection（PostgresTransaction）表示调用方已经打开并拥有事务的 PostgreSQL 连接。
        record（BusinessAuditRecord）表示通过应用层不变量校验的脱敏业务审计记录。

    返回:
        None: 插入成功时不产生额外值。

    副作用:
        只向 ``business_audit_events`` 插入一行；唯一性、闭集和非空约束失败时让 PostgreSQL 异常传播，
        由外层完整工作单元回滚。
    """
    await connection.execute(
        """
        INSERT INTO business_audit_events (
            authorization_space_ref, audit_ref, event_type, result, operation_id, trace_id,
            identity_source, identity_partition_ref, credential_ref, auth_session_ref,
            principal_id, org_context_ref, department_id, permission_epoch, object_ref,
            error_code, http_status, requested_scope_state, created_at, retention_expires_at
        ) VALUES (
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
        )
        """,
        (
            record.authorization_space_ref,
            record.audit_ref,
            record.event_type.value,
            record.result.value,
            record.operation_id,
            record.trace_id,
            record.identity_source,
            record.identity_partition_ref,
            record.credential_ref,
            record.auth_session_ref,
            record.principal_id,
            record.org_context_ref,
            record.department_id,
            record.permission_epoch,
            record.object_ref,
            None if record.error_code is None else record.error_code.value,
            record.http_status,
            None if record.requested_scope_state is None else record.requested_scope_state.value,
            _dump_datetime(record.created_at),
            _dump_datetime(record.retention_expires_at),
        ),
    )


def row_to_business_audit(row: PostgresRow) -> BusinessAuditRecord:
    """严格解码一条 PostgreSQL 业务审计行。

    参数:
        row（PostgresRow）表示包含 ``business_audit_events`` 全部列的 PostgreSQL 行。

    返回:
        BusinessAuditRecord: 重新执行全部应用不变量后的不可变审计记录。

    异常:
        ValueError: 枚举、权限范围、时间、引用或事件组合损坏时抛出，离线复核据此拒绝恢复候选。
    """
    event_type = BusinessAuditEventType(required_record_text(row["event_type"], "business_audit_events.event_type"))
    requested_scope_state = None
    if row["requested_scope_state"] is not None:
        requested_scope_state = RequestedScopeComparison(
            required_record_text(row["requested_scope_state"], "business_audit_events.requested_scope_state")
        )
    source = required_record_text(row["identity_source"], "business_audit_events.identity_source")
    identity_source: IdentitySource
    if source == "workbench":
        identity_source = "workbench"
    else:
        raise ValueError("业务审计认证来源无效")
    return BusinessAuditRecord(
        audit_ref=required_record_text(row["audit_ref"], "business_audit_events.audit_ref"),
        event_type=event_type,
        result=BusinessAuditResult(required_record_text(row["result"], "business_audit_events.result")),
        operation_id=required_record_text(row["operation_id"], "business_audit_events.operation_id"),
        authorization_space_ref=required_record_text(
            row["authorization_space_ref"], "business_audit_events.authorization_space_ref"
        ),
        trace_id=required_record_text(row["trace_id"], "business_audit_events.trace_id"),
        identity_source=identity_source,
        identity_partition_ref=required_record_text(
            row["identity_partition_ref"], "business_audit_events.identity_partition_ref"
        ),
        credential_ref=required_record_text(row["credential_ref"], "business_audit_events.credential_ref"),
        auth_session_ref=required_record_text(row["auth_session_ref"], "business_audit_events.auth_session_ref"),
        principal_id=required_record_text(row["principal_id"], "business_audit_events.principal_id"),
        org_context_ref=required_record_text(row["org_context_ref"], "business_audit_events.org_context_ref"),
        department_id=required_record_text(row["department_id"], "business_audit_events.department_id"),
        permission_epoch=required_record_text(row["permission_epoch"], "business_audit_events.permission_epoch"),
        object_ref=required_record_text(row["object_ref"], "business_audit_events.object_ref"),
        error_code=None
        if row["error_code"] is None
        else ErrorCode(required_record_text(row["error_code"], "business_audit_events.error_code")),
        http_status=optional_record_integer(row["http_status"], "business_audit_events.http_status"),
        requested_scope_state=requested_scope_state,
        created_at=_load_datetime(
            required_record_integer(row["created_at"], "business_audit_events.created_at"),
            field_name="business_audit_events.created_at",
        ),
        retention_expires_at=_load_datetime(
            required_record_integer(row["retention_expires_at"], "business_audit_events.retention_expires_at"),
            field_name="business_audit_events.retention_expires_at",
        ),
    )
