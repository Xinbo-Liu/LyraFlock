"""任务只保存非秘密身份引用；每次资料采用和结果读取均重新查询认证及资料授权。"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, nullcontext
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from pydantic import JsonValue

from agent_contracts.knowledge.analysis import (
    FrozenKnowledgeAnalysisAccessSnapshotV1,
    KnowledgeAnalysisFailure,
    KnowledgeAnalysisFailureCode,
)
from agent_contracts.knowledge.context import (
    CurrentUserAccessSnapshotV1,
    KnowledgeCallerDeadlineV1,
    KnowledgeScopeV1,
)
from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    KnowledgeReadUnavailable,
    canonical_json_bytes_v1,
)
from agent_contracts.knowledge.reauthorization import KnowledgeReauthorizationStatus
from agent_contracts.knowledge.sources import ActiveSourceSnapshotV1
from agent_contracts.observability.knowledge_read import collect_knowledge_read_metrics, measure_knowledge_read
from agent_contracts.tasks.sources import (
    AttachmentSourceBinding,
    CatalogSourceBinding,
    DocumentSourceBinding,
    EvidenceSourceBinding,
    PluginResultSourceBinding,
    TaskSourceBinding,
    unique_task_source_bindings,
)
from app.application.agents.directory import AgentActor, AgentDirectoryPort, AgentError
from app.application.agents.policy import AgentPolicy, agent_policy
from app.application.auth.session import SessionAuthorizationError
from app.application.auth.task_identity_models import (
    CurrentTaskIdentity,
    TaskExecutionIdentity,
    TaskIdentityDenied,
    TaskIdentityUnavailable,
    TaskWorkbenchExecutionGrant,
    TaskWorkbenchIdentityPort,
    TaskWorkbenchIdentityReference,
    TaskWorkbenchUploadGrant,
)
from app.application.conversation.knowledge_dependencies import KnowledgeDependencyCheckV1
from app.application.conversation.knowledge_runtime import KnowledgeConversationRuntime
from app.application.knowledge_access import CurrentKnowledgeAccessReaderPort
from app.application.storage_errors import StorageCommitOutcomeUnknown, StorageUnavailableError
from app.application.tasks.authorization_diagnostics import (
    _record_authorization_unavailable,
    record_authorization_measurement,
)
from app.application.tasks.errors import (
    TaskAuthorizationDenied,
    TaskAuthorizationUnavailable,
    TaskConflict,
    TaskDependencyUnavailable,
    TaskNotFound,
)
from app.application.tasks.models import ExecutionRound, TaskOrigin, TaskOwner, TaskRun, TaskState
from app.application.tasks.policy import TASK_POLICY
from app.application.tasks.ports import TaskStorePort, TaskToolAccess
from app.application.tasks.recovery import (
    knowledge_analysis_failure,
    knowledge_reauthorization_failure,
    knowledge_resource_failure,
    storage_authorization_failure,
)
from app.application.tasks.result_authorization import authorize_result_operation
from app.application.tasks.upload_questions import (
    UploadImportOutcomes,
    UploadQuestionReceiptPort,
    UploadQuestionSources,
    UploadQuestionState,
)
from app.observability.events import try_monotonic_start_ns
from app.schemas.context import TrustedContext
from app.schemas.response import ErrorCode


def task_owner(context: TrustedContext) -> TaskOwner:
    """账户来源、会话归属和主体共同确定任务归属，外部参数不能替换。"""
    return TaskOwner(
        source=context.identity_source,
        namespace=context.authorization_space_ref,
        principal_id=context.identity.principal_id,
    )


def task_identity_reference(context: TrustedContext) -> dict[str, JsonValue]:
    """显式选择可恢复认证的非秘密引用，不序列化 token 或整个可信请求 DTO。"""
    return {
        "source": context.identity_source,
        "partition": context.identity_partition_ref,
        "credential_ref": context.credential_ref,
        "session_ref": context.auth_session_ref,
        "organization_ref": context.org_context_ref,
        "permission_ref": context.permission_snapshot_ref,
        "permission_epoch": context.permission_epoch,
        "principal_type": context.identity.principal_type.value,
        "department_ref": context.organization.department_id,
        "position_ref": context.organization.position_ref,
        "scope_refs": list(context.effective_scope.scope_refs),
        "tool_refs": list(context.visible_tool_refs),
        "catalog_version": context.tool_catalog_version,
        "catalog_hash": context.tool_catalog_hash,
    }


def restore_task_identity(owner: TaskOwner, metadata: dict[str, JsonValue]) -> TrustedContext:
    """按任务归属和持久引用重建原身份上限；当前认证状态由授权端口另行核验。"""
    origin = TaskOrigin.read(metadata)
    value = origin.identity
    if (not isinstance(value, dict) or value.get("source") != owner.source
            or set(value) != {
                "source", "partition", "credential_ref", "session_ref", "organization_ref", "permission_ref",
                "permission_epoch", "principal_type", "department_ref", "position_ref", "scope_refs", "tool_refs",
                "catalog_version", "catalog_hash",
            }):
        raise TaskAuthorizationUnavailable("task_identity_invalid")
    try:
        return TrustedContext.model_validate(
            {
                "identity_source": owner.source,
                "identity_partition_ref": value["partition"],
                "authorization_space_ref": owner.namespace,
                "trace_id": origin.trace_id,
                "credential_ref": value["credential_ref"],
                "auth_session_ref": value["session_ref"],
                "org_context_ref": value["organization_ref"],
                "permission_snapshot_ref": value["permission_ref"],
                "permission_epoch": value["permission_epoch"],
                "visible_tool_refs": value["tool_refs"],
                "tool_catalog_version": value["catalog_version"],
                "tool_catalog_hash": value["catalog_hash"],
                "identity": {"principal_id": owner.principal_id, "principal_type": value["principal_type"]},
                "organization": {"department_id": value["department_ref"], "position_ref": value["position_ref"]},
                "effective_scope": {"scope_refs": value["scope_refs"]},
            }
        )
    except (KeyError, TypeError, ValueError) as error:
        raise TaskAuthorizationUnavailable("task_identity_invalid") from error


def knowledge_deadline(runtime: KnowledgeConversationRuntime, expires_at: datetime) -> KnowledgeCallerDeadlineV1:
    """把既有 UTC 截止投影到当前 BOOTTIME，已到期按知识读取超时处理。"""
    now, boot = runtime.clock()
    remaining = (expires_at - now).total_seconds()
    if remaining <= 0:
        raise KnowledgeReadUnavailable(timed_out=True)
    return KnowledgeCallerDeadlineV1(expires_at, boot + int(remaining * 1_000_000_000))


class TaskKnowledgeAuthorization:
    """按原认证来源重查权限；当前 HTTP 身份可更新读端会话，不能替换任务 owner。"""

    def __init__(
        self,
        runtime: KnowledgeConversationRuntime | None,
        *,
        identity_reader: CurrentKnowledgeAccessReaderPort | None = None,
        workbench_execution_identity: TaskWorkbenchIdentityPort | None = None,
        workbench_uploads: UploadQuestionReceiptPort | None = None,
        task_store: TaskStorePort | None = None,
        agents: AgentDirectoryPort | None = None,
        authorize_attachment: Callable[[TaskOwner, AttachmentSourceBinding], Awaitable[bool]] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """保存授权端口、边界时钟及有界的当前请求身份引用。"""
        self.runtime = runtime
        self._authorize_attachment = authorize_attachment
        self._clock = clock or (lambda: runtime.clock()[0] if runtime is not None else datetime.now(UTC))
        self._identity_reader = identity_reader or (None if runtime is None else runtime.authenticator)
        self._task_store = task_store
        self.agents = agents
        self._workbench_execution_identity = workbench_execution_identity
        self._workbench_uploads = workbench_uploads
        self._contexts: OrderedDict[TaskOwner, TrustedContext] = OrderedDict()
        self._request_identity: ContextVar[tuple[TaskOwner, TrustedContext] | None] = ContextVar(
            "task_request_identity", default=None
        )

    def bind(self, context: TrustedContext) -> None:
        """认证入口显式绑定当前登录身份，支持重登后读取原账户任务。"""
        owner = task_owner(context)
        self._request_identity.set((owner, context))
        self._contexts[owner] = context
        self._contexts.move_to_end(owner)
        while len(self._contexts) > TASK_POLICY.identity_cache_entries:
            self._contexts.popitem(last=False)

    def request_context(self, authorization_space_ref: str) -> TrustedContext:
        """消息最终计划只能使用当前请求显式绑定的身份，不能借用另一请求的缓存。"""
        request = self._request_identity.get()
        if request is None or request[0].namespace != authorization_space_ref:
            raise TaskAuthorizationUnavailable("task_projection_request_identity_missing")
        return request[1]

    def context(self, owner: TaskOwner, metadata: dict[str, JsonValue]) -> TrustedContext:
        """将当前请求或缓存身份的 scope_refs 收窄到原任务范围；认证由 snapshot 另行核验。"""
        original = restore_task_identity(owner, metadata)
        request = self._request_identity.get()
        current = request[1] if request is not None and request[0] == owner else self._contexts.get(owner)
        if current is not None:
            if (current.identity_partition_ref != original.identity_partition_ref
                    or current.org_context_ref != original.org_context_ref
                    or current.organization != original.organization):
                raise TaskAuthorizationDenied("task_membership_changed")
            if owner in self._contexts:
                self._contexts.move_to_end(owner)
            return current.model_copy(
                update={
                    "visible_tool_refs": tuple(
                        ref for ref in current.visible_tool_refs if ref in original.visible_tool_refs
                    ),
                    "effective_scope": current.effective_scope.model_copy(
                        update={
                            "scope_refs": [
                                scope
                                for scope in current.effective_scope.scope_refs
                                if scope in original.effective_scope.scope_refs
                            ],
                        }
                    ),
                }
            )
        return original

    async def bind_uploads(self, context: TrustedContext, operation_refs: tuple[str, ...]) -> UploadQuestionSources:
        """在新消息受理时读取原账户的字节回执；完成态幂等复读沿用已持久化的绑定。"""
        if context.identity_source != "workbench" or self._workbench_uploads is None:
            raise TaskAuthorizationUnavailable("workbench_uploads_unavailable")
        sources = await self._workbench_uploads.bind_received_uploads(context.identity.principal_id, operation_refs)
        if sources is None:
            raise TaskConflict("upload_question_receipt_unavailable")
        return sources

    async def prepare_round(self, run: TaskRun) -> ExecutionRound:
        """只在明确前台受理时创建原范围内的执行委托，后台恢复永不调用。"""
        original, current = restore_task_identity(run.owner, run.metadata), self.context(run.owner, run.metadata)
        scopes = tuple(sorted(set(original.effective_scope.scope_refs) & set(current.effective_scope.scope_refs)))
        tools = tuple(sorted(set(original.visible_tool_refs) & set(current.visible_tool_refs)))
        await self.snapshot(run.owner, run.metadata)
        if self._workbench_execution_identity is None:
            raise TaskAuthorizationUnavailable("task_execution_identity_not_available")
        reference = task_identity_reference(current)
        reference.update(scope_refs=list(scopes), tool_refs=list(tools))
        workbench = TaskWorkbenchExecutionGrant(
            delegation_ref="delegation_" + uuid4().hex,
            task_ref=run.task_ref,
            round_number=run.round.number,
            admitted_at=run.round.started_at,
            deadline_at=run.round.deadline_at,
            authorization_space_ref=run.owner.namespace,
            principal_id=run.owner.principal_id,
            identity_reference=TaskWorkbenchIdentityReference.model_validate({
                name: reference[name] for name in TaskWorkbenchIdentityReference.model_fields
            }),
        )
        if run.knowledge.upload:
            target = self._upload_sources(run)
            workbench = TaskWorkbenchUploadGrant(
                **workbench.model_dump(), kind="waiting_for_uploads" if run.round.number == 1 else "active_uploads",
                selection_digest=target.digest,
            )
        return run.round.model_copy(update={"execution_identity": workbench})

    @staticmethod
    def _upload_sources(run: TaskRun) -> UploadQuestionSources:
        """上传来源由服务器从原回执生成；快照、任务归属及所选文件必须一致。"""
        try:
            target = UploadQuestionSources.model_validate(run.metadata["upload_question"])
        except (KeyError, ValueError) as error:
            raise TaskAuthorizationUnavailable("upload_question_selection_invalid") from error
        grant = run.round.execution_identity
        if (run.owner.source != "workbench" or target.space_ref != run.knowledge.space_ref
                or target.source_refs != run.source_scope
                or (grant is not None and (not isinstance(grant, TaskWorkbenchUploadGrant)
                                           or target.digest != grant.selection_digest))):
            raise TaskAuthorizationDenied("upload_question_selection_changed")
        return target

    async def observe_uploads(self, run: TaskRun) -> UploadQuestionState:
        """以原有条件委托核当前账户与活动成员；单次短观察结束即释放资源。"""
        grant = run.round.execution_identity
        if (not isinstance(grant, TaskWorkbenchUploadGrant) or grant.kind != "waiting_for_uploads"
                or self._workbench_execution_identity is None or self._workbench_uploads is None
                or self._task_store is None):
            raise TaskAuthorizationUnavailable("upload_question_admission_unavailable")
        self._check_grant(run.owner, run.metadata, grant)
        target = self._upload_sources(run)
        current = await self._task_store.inspect(run.owner, run.task_ref)
        if (current.revision != run.revision or current.state is not TaskState.QUEUED
                or current.round.execution_identity != grant):
            raise TaskConflict("upload_question_state_changed")
        trace = run.origin.trace_id
        if trace is None:
            raise TaskAuthorizationUnavailable("task_execution_trace_invalid")
        try:
            identity = await self._workbench_execution_identity.current_upload_membership(grant, trace)
        except TaskIdentityDenied:
            return "access_revoked"
        except TaskIdentityUnavailable as error:
            raise TaskAuthorizationUnavailable("upload_question_membership_unavailable") from error
        self._verify_membership(run.owner, grant, identity)
        outcomes = await self._workbench_uploads.import_outcomes(run.owner.principal_id, target)
        if outcomes.failed:
            return "import_failed"
        # 先读导入结果，再核目录。刚完成的版本不能和导入前的空目录组合成撤权结论。
        active = await self._upload_snapshot(run, target, identity.snapshot)
        return target.status(active, outcomes)

    async def _upload_snapshot(
        self, run: TaskRun, target: UploadQuestionSources, snapshot: CurrentUserAccessSnapshotV1,
    ) -> ActiveSourceSnapshotV1:
        """在同一目录事务中核验全部版本；暂时不可读的快照保留待观察资格。"""
        runtime, scope = self.runtime, run.knowledge.scope
        if runtime is None or runtime.active_sources is None or scope is None:
            raise TaskAuthorizationUnavailable("upload_question_catalog_unavailable")
        try:
            active = await runtime.active_sources.inspect_active_sources(
                scope, target.source_refs, snapshot=snapshot, selected_members_only=True,
            )
            snapshot.verify_at(self._clock())
            return active
        except (RuntimeError, KnowledgeContractError) as error:
            raise TaskAuthorizationUnavailable("upload_question_catalog_unavailable") from error

    async def _current_execution(
        self, owner: TaskOwner, metadata: dict[str, JsonValue], grant: TaskExecutionIdentity
    ) -> CurrentTaskIdentity:
        """先核真实持久任务的同轮委托，再向源重核；同 owner 并发任务不共享执行身份缓存。"""
        if isinstance(grant, TaskWorkbenchUploadGrant) and grant.kind != "active_uploads":
            raise TaskAuthorizationDenied("upload_question_not_dispatched")
        if self._task_store is None or not isinstance(grant, TaskWorkbenchExecutionGrant):
            raise TaskAuthorizationUnavailable("task_execution_identity_not_available")
        self._check_grant(owner, metadata, grant)
        origin = TaskOrigin.read(metadata)
        trace = origin.trace_id
        if not isinstance(trace, str):
            raise TaskAuthorizationUnavailable("task_execution_trace_invalid")
        try:
            for after_source in (False, True):
                stored = await self._task_store.inspect(owner, grant.task_ref)
                if (stored.owner != owner or stored.task_ref != grant.task_ref
                        or stored.origin.identity != origin.identity
                        or stored.round.number != grant.round_number
                        or stored.round.started_at != grant.admitted_at or stored.round.deadline_at != grant.deadline_at
                        or stored.round.execution_identity != grant):
                    raise TaskAuthorizationUnavailable("task_execution_identity_changed")
                if stored.state not in {TaskState.QUEUED, TaskState.RUNNING}:
                    raise TaskConflict("task_execution_no_longer_active")
                if not after_source:
                    try:
                        with measure_knowledge_read("identity"):
                            if self._workbench_execution_identity is None:
                                raise TaskAuthorizationUnavailable("task_execution_identity_not_available")
                            identity = await self._workbench_execution_identity.current_task_identity(grant, trace)
                    except TaskIdentityDenied as error:
                        raise TaskAuthorizationDenied("task_execution_identity_revoked") from error
                    except TaskIdentityUnavailable as error:
                        raise TaskAuthorizationUnavailable("task_execution_identity_unavailable") from error
        except (StorageUnavailableError, StorageCommitOutcomeUnknown) as error:
            raise storage_authorization_failure(error) from error
        self._verify_membership(owner, grant, identity)
        return identity

    @staticmethod
    def _check_grant(
        owner: TaskOwner, metadata: dict[str, JsonValue], grant: TaskWorkbenchExecutionGrant,
    ) -> None:
        """比对持久任务的原始授权边界，拒绝错绑或扩权的轮次委托。"""
        original = restore_task_identity(owner, metadata)
        reference = grant.identity_reference
        if (grant.principal_id != owner.principal_id or grant.authorization_space_ref != owner.namespace
                or reference.partition != original.identity_partition_ref
                or reference.organization_ref != original.org_context_ref
                or reference.department_ref != original.organization.department_id
                or reference.position_ref != original.organization.position_ref
                or not set(reference.scope_refs).issubset(original.effective_scope.scope_refs)
                or not set(reference.tool_refs).issubset(original.visible_tool_refs)):
            raise TaskAuthorizationDenied("task_grant_changed")

    def _verify_membership(
        self, owner: TaskOwner, grant: TaskWorkbenchExecutionGrant, identity: CurrentTaskIdentity,
    ) -> None:
        """只接受绑定原委托、当前成员且权限不超过本轮上限的身份。"""
        current, reference = identity.context, grant.identity_reference
        if (task_owner(current) != owner or current.auth_session_ref != grant.delegation_ref
                or current.credential_ref != grant.delegation_ref
                or current.identity_partition_ref != reference.partition
                or current.org_context_ref != reference.organization_ref
                or current.organization.department_id != reference.department_ref
                or current.organization.position_ref != reference.position_ref
                or not set(current.effective_scope.scope_refs).issubset(reference.scope_refs)
                or not set(current.visible_tool_refs).issubset(reference.tool_refs)):
            raise TaskAuthorizationDenied("task_current_membership_changed")
        self._verify_snapshot(current, identity.snapshot)

    def _verify_snapshot(self, context: TrustedContext, snapshot: CurrentUserAccessSnapshotV1) -> None:
        """核对来源、当前会话、组织和有效范围，并在使用处重验时效。"""
        position = context.organization.position_ref
        if (snapshot.identity_source != context.identity_source
                or snapshot.user_account_ref != context.identity.principal_id
                or snapshot.auth_session_ref != context.auth_session_ref
                or snapshot.organization_context_ref != context.org_context_ref
                or snapshot.department_refs != (context.organization.department_id,)
                or snapshot.position_refs != ((position,) if position else ())
                or set(snapshot.effective_scope_refs) != set(context.effective_scope.scope_refs)):
            raise TaskAuthorizationUnavailable("task_identity_changed")
        try:
            snapshot.verify_at(self._clock())
        except KnowledgeContractError as error:
            raise TaskAuthorizationUnavailable("task_identity_unavailable") from error

    async def execution_context(
        self, owner: TaskOwner, metadata: dict[str, JsonValue], grant: TaskExecutionIdentity | None
    ) -> TrustedContext:
        """工具只采用其原执行轮实时身份；前台新登录 binder 不替换后台委托。"""
        started_at_ns = try_monotonic_start_ns()
        try:
            return await self._execution_context(owner, metadata, grant)
        except TaskAuthorizationUnavailable as error:
            _record_authorization_unavailable(
                error,
                metadata=metadata,
                task_ref=None if grant is None else grant.task_ref,
                round_number=None if grant is None else grant.round_number,
                phase="execution_identity",
                started_at_ns=started_at_ns,
            )
            raise

    async def _execution_context(
        self, owner: TaskOwner, metadata: dict[str, JsonValue], grant: TaskExecutionIdentity | None
    ) -> TrustedContext:
        """回读本轮持久委托；诊断 wrapper 不参与授权裁决。"""
        if grant is None:
            raise TaskAuthorizationUnavailable("task_execution_identity_missing")
        return (await self._current_execution(owner, metadata, grant)).context

    async def snapshot(
        self,
        owner: TaskOwner,
        metadata: dict[str, JsonValue],
        *,
        execution_identity: TaskExecutionIdentity | None = None,
        execution: bool = False,
    ) -> CurrentUserAccessSnapshotV1:
        """每次回读当前账户授权，后台任务仅按原始委托复核。"""
        if execution_identity is not None:
            return (await self._current_execution(owner, metadata, execution_identity)).snapshot
        if execution:
            raise TaskAuthorizationUnavailable("task_execution_identity_missing")
        if self._identity_reader is None:
            raise TaskAuthorizationUnavailable("knowledge_identity_reader_not_available")
        try:
            context = self.context(owner, metadata)
            with measure_knowledge_read("identity"):
                snapshot = await self._identity_reader.current_knowledge_access_snapshot(context)
            self._verify_snapshot(context, snapshot)
            return snapshot
        except SessionAuthorizationError as error:
            if error.code in {
                ErrorCode.AUTH_SESSION_REVOKED, ErrorCode.AUTH_SESSION_EXPIRED, ErrorCode.AUTH_SESSION_BINDING_MISMATCH,
            }:
                raise TaskAuthorizationDenied("task_identity_revoked") from error
            raise TaskAuthorizationUnavailable("task_identity_unavailable") from error
        except PermissionError as error:
            raise TaskAuthorizationDenied("task_identity_unavailable") from error
        except (StorageUnavailableError, StorageCommitOutcomeUnknown) as error:
            raise storage_authorization_failure(error) from error

    async def authorize(self, run: TaskRun, *, source_bindings: tuple[TaskSourceBinding, ...] = ()) -> TaskToolAccess:
        """在读取正文之前核全部来源；查询结果和读取冻结对象分别使用原端口。"""
        return await self._authorize_observed(run, source_bindings=source_bindings, execution=False)

    async def authorize_execution(
        self, run: TaskRun, *, source_bindings: tuple[TaskSourceBinding, ...] = (),
    ) -> TaskToolAccess:
        """执行端明确使用原轮委托，不依据任务 state 推断前台读取或后台身份。"""
        return await self._authorize_observed(run, source_bindings=source_bindings, execution=True)

    async def _authorize_observed(
        self, run: TaskRun, *, source_bindings: tuple[TaskSourceBinding, ...], execution: bool
    ) -> TaskToolAccess:
        """在授权不可用被任务或 HTTP 边界消费前，尽力记录原异常的安全位置。"""
        started_at_ns = try_monotonic_start_ns()
        phase = "execution_sources" if execution else "read_sources"
        completed: bool | None = None
        reason_code = None
        with collect_knowledge_read_metrics() as metrics:
            try:
                access = await self._authorize(run, source_bindings=source_bindings, execution=execution)
                completed = True
                return access
            except Exception as error:
                completed = False
                if isinstance(error, TaskDependencyUnavailable):
                    reason_code = error.reason_code
                    _record_authorization_unavailable(
                        error, metadata=run.metadata, task_ref=run.task_ref, round_number=run.round.number,
                        phase=phase, started_at_ns=started_at_ns,
                    )
                raise
            finally:
                # 取消没有授权结果；不把外层取消误记成依赖失败。
                if completed is not None:
                    record_authorization_measurement(
                        metadata=run.metadata, task_ref=run.task_ref, round_number=run.round.number,
                        phase=phase, started_at_ns=started_at_ns, metrics=metrics, completed=completed,
                        reason_code=reason_code,
                    )

    async def _authorize(
        self, run: TaskRun, *, source_bindings: tuple[TaskSourceBinding, ...], execution: bool
    ) -> TaskToolAccess:
        """共用原来源授权，身份事实明确来自当前前台凭据或原轮的实时执行委托。"""
        identity = None
        if execution and run.round.execution_identity is not None:
            identity = await self._current_execution(run.owner, run.metadata, run.round.execution_identity)
        elif execution:
            raise TaskAuthorizationUnavailable("task_execution_identity_missing")
        context = identity.context if identity is not None else self.context(run.owner, run.metadata)
        if task_owner(context) != run.owner:
            raise TaskAuthorizationDenied("task_owner_changed")
        await self._authorize_agent(context, run)
        if (receipt := run.receipt) is not None:
            if self._task_store is None:
                raise TaskAuthorizationUnavailable("collaboration_source_store_missing")
            for version in receipt.lineage:
                try:
                    origin = await self._task_store.inspect(run.owner, version.task_ref)
                except TaskNotFound as exc:
                    raise TaskAuthorizationDenied("collaboration_source_removed") from exc
                if (origin.conversation_id != run.conversation_id
                        or origin.revision != version.revision or origin.round.number != version.round_number
                        or origin.state != TaskState.COMPLETED):
                    raise TaskAuthorizationDenied("collaboration_source_changed")
                await self._authorize_agent(context, origin)
        return await self._authorize_bindings(run, source_bindings, execution, context, identity)

    async def _authorize_agent(self, context: TrustedContext, run: TaskRun) -> None:
        """原任务及协作来源均须满足原智能体的当前可见性和授权边界。"""
        policy = agent_policy(run.metadata)
        if policy is not None:
            if self.agents is None:
                raise TaskAuthorizationUnavailable("agent_directory_unavailable")
            try:
                original = await self.agents.resolve(AgentActor.from_context(context), policy.choice, accepted=True)
            except AgentError as exc:
                raise TaskAuthorizationDenied("agent_authority_changed") from exc
            except (StorageUnavailableError, StorageCommitOutcomeUnknown) as exc:
                raise storage_authorization_failure(exc) from exc
            if policy != AgentPolicy.bind(policy.choice, original):
                raise TaskAuthorizationDenied("agent_configuration_changed")

    async def _authorize_bindings(
        self, run: TaskRun, source_bindings: tuple[TaskSourceBinding, ...], execution: bool,
        context: TrustedContext, identity: CurrentTaskIdentity | None,
    ) -> TaskToolAccess:
        """授权用户已选择的当前资料和从所有上游继承的实际来源。"""
        inherited = run.inherited_bindings
        if any(
            type(item)
            not in {
                EvidenceSourceBinding,
                CatalogSourceBinding,
                DocumentSourceBinding,
                PluginResultSourceBinding,
                AttachmentSourceBinding,
            }
            for item in source_bindings
        ):
            raise TaskAuthorizationUnavailable("task_source_binding_invalid")
        bindings = unique_task_source_bindings((*inherited, *source_bindings))
        knowledge_bindings = tuple(
            item for item in bindings if not isinstance(item, (PluginResultSourceBinding, AttachmentSourceBinding))
        )
        for binding in bindings:
            if isinstance(binding, AttachmentSourceBinding):
                if (binding.conversation_id != run.conversation_id or self._authorize_attachment is None
                        or not await self._authorize_attachment(run.owner, binding)):
                    raise TaskAuthorizationDenied("attachment_unavailable")
                continue
            if not isinstance(binding, PluginResultSourceBinding):
                continue
            conversation_id = run.conversation_id
            if self._task_store is None or not isinstance(conversation_id, str):
                raise TaskAuthorizationUnavailable("plugin_result_source_store_missing")
            location = await self._task_store.find_tool_result(run.owner, conversation_id, binding.result_ref)
            authorize_result_operation(
                run, location, binding=binding, current_tool_refs=tuple(context.visible_tool_refs),
                current_scope_refs=tuple(context.effective_scope.scope_refs),
            )
        access = TaskToolAccess.from_context(context)
        snapshot = (
            identity.snapshot if identity is not None
            else await self.snapshot(run.owner, run.metadata, execution=execution)
            if self.runtime is not None or self._identity_reader is not None else None
        )
        if self.runtime is None:
            if run.source_scope or knowledge_bindings:
                raise TaskAuthorizationUnavailable("knowledge_not_available")
        elif run.knowledge.upload or isinstance(run.round.execution_identity, TaskWorkbenchUploadGrant):
            target = self._upload_sources(run)
            grant = run.round.execution_identity
            if grant is None or isinstance(grant, TaskWorkbenchUploadGrant) and grant.kind == "waiting_for_uploads":
                if execution or bindings:
                    raise TaskAuthorizationDenied("upload_question_not_dispatched")
                return access
            if any(not target.contains_evidence(item) for item in knowledge_bindings):
                raise TaskAuthorizationDenied("upload_question_evidence_version_changed")
        try:
            if self.runtime is not None and snapshot is not None:
                # 结果读取有独立的短授权期限，不会改变任务执行轮预算或截止。
                expires_at = self.runtime.clock()[0] + timedelta(seconds=3)
                if execution:
                    expires_at = min(expires_at, run.round.deadline_at)
                deadline = knowledge_deadline(self.runtime, expires_at)
                async with _knowledge_read_scope(self.runtime, deadline):
                    evidence = await _authorize_task_sources_in_scope(
                        self.runtime, snapshot, knowledge_bindings, deadline,
                    )
                    history = evidence if not execution and run.state is TaskState.COMPLETED else None
                    await self._authorize_selection(run, snapshot, deadline, history=history)
                if evidence is not None:
                    evidence.require_allowed(*self.runtime.require_deadline(deadline))
            if snapshot is not None:
                snapshot.verify_at(self._clock())
        except (KnowledgeContractError, TaskDependencyUnavailable) as error:
            if isinstance(error, KnowledgeReadUnavailable):
                raise knowledge_resource_failure(error) from error
            if isinstance(error, KnowledgeContractError):
                raise TaskAuthorizationUnavailable("task_source_check_invalid") from error
            raise

        return access

    async def _authorize_selection(
        self, run: TaskRun, snapshot: CurrentUserAccessSnapshotV1, deadline: KnowledgeCallerDeadlineV1,
        *, history: KnowledgeDependencyCheckV1 | None,
    ) -> None:
        """执行前核当前选件。读取已完成回答时，同空间原证据的本次授权可覆盖对应选件。"""
        if not run.source_scope:
            return
        raw_scope, space_ref = run.knowledge.scope_document, run.knowledge.space_ref
        if history is not None and isinstance(raw_scope, dict):
            # 上传问题已按原操作核过每个来源和版本。未被原证据覆盖的选件仍须查当前目录。
            scope_bytes = canonical_json_bytes_v1(raw_scope)
            covered = {
                item.material_binding.source_ref
                for group in history.groups
                if group.space_ref == space_ref and group.knowledge_scope.canonical_bytes() == scope_bytes
                for item in group.targets
            }
            if set(run.source_scope) <= covered:
                return
        if isinstance(run.round.execution_identity, TaskWorkbenchUploadGrant):
            target = self._upload_sources(run)
            active = await self._upload_snapshot(run, target, snapshot)
            if target.status(active, UploadImportOutcomes()) != "ready":
                raise TaskAuthorizationDenied("upload_question_source_changed")
            return
        runtime = self.runtime
        if (runtime is None or runtime.analysis is None or not isinstance(raw_scope, dict)
                or not isinstance(space_ref, str) or not space_ref):
            raise TaskAuthorizationUnavailable("task_selection_unavailable")
        try:
            scope = run.knowledge.scope
            assert scope is not None
            with measure_knowledge_read("selection"):
                choices = await runtime.analysis.describe_documents(
                    scope=scope, snapshot=snapshot, source_refs=tuple(sorted(set(run.source_scope))),
                    deadline_boottime_ns=deadline.deadline_boottime_ns, expected_space_ref=space_ref,
                )
            available = {item.source_ref for item in choices}
            if not available <= set(run.source_scope):
                raise TaskDependencyUnavailable("task_selection_invalid", reason_code="knowledge_integrity_failed")
            if available != set(run.source_scope):
                raise TaskAuthorizationDenied("task_selection_denied")
            runtime.require_deadline(deadline)
        except KnowledgeAnalysisFailure as error:
            if error.code in {KnowledgeAnalysisFailureCode.REVOKED, KnowledgeAnalysisFailureCode.PERMISSION_DENIED}:
                raise TaskAuthorizationDenied("task_selection_denied") from error
            raise knowledge_analysis_failure("task_selection_unavailable", error) from error
        except KnowledgeReadUnavailable as error:
            raise knowledge_resource_failure(error) from error
        except (KnowledgeContractError, ValueError) as error:
            raise TaskAuthorizationUnavailable("task_selection_invalid") from error


class TaskExecutionAuthorization:
    """执行器专用端口；前台任务读取继续持有独立的 TaskKnowledgeAuthorization。"""

    def __init__(self, authorization: TaskKnowledgeAuthorization) -> None:
        """只绑定执行方法，不共享任何临时允许缓存。"""
        self._authorization = authorization

    async def authorize(self, run: TaskRun, *, source_bindings: tuple[TaskSourceBinding, ...] = ()) -> TaskToolAccess:
        """后台和恢复统一核验持久委托与当前账户权限。"""
        return await self._authorization.authorize_execution(run, source_bindings=source_bindings)


@asynccontextmanager
async def _knowledge_read_scope(
    runtime: KnowledgeConversationRuntime, deadline: KnowledgeCallerDeadlineV1,
) -> AsyncIterator[None]:
    """原双截止覆盖整次来源重核及资源清理，空来源也不能越过调用期限。"""
    runtime.require_deadline(deadline)
    async with (
        runtime.read_scope.scope(deadline_boottime_ns=deadline.deadline_boottime_ns)
        if runtime.read_scope is not None else nullcontext()
    ):
        yield
    runtime.require_deadline(deadline)


async def authorize_task_sources(
    runtime: KnowledgeConversationRuntime,
    snapshot: CurrentUserAccessSnapshotV1,
    source_bindings: tuple[TaskSourceBinding, ...],
    deadline: KnowledgeCallerDeadlineV1,
) -> None:
    """业务任务与固定候选评测共用原来源核验，身份与调用期限由各自可信入口提供。"""
    try:
        async with _knowledge_read_scope(runtime, deadline):
            evidence = await _authorize_task_sources_in_scope(runtime, snapshot, source_bindings, deadline)
        now, boottime_ns = runtime.require_deadline(deadline)
        snapshot.verify_at(now)
        if evidence is not None:
            evidence.require_allowed(now, boottime_ns)
    except KnowledgeReadUnavailable as error:
        raise knowledge_resource_failure(error) from error
    except KnowledgeContractError as error:
        raise TaskAuthorizationUnavailable("task_source_check_invalid") from error


async def _authorize_task_sources_in_scope(
    runtime: KnowledgeConversationRuntime,
    snapshot: CurrentUserAccessSnapshotV1,
    source_bindings: tuple[TaskSourceBinding, ...],
    deadline: KnowledgeCallerDeadlineV1,
) -> KnowledgeDependencyCheckV1 | None:
    """逐组保留原版本和身份，返回覆盖全部证据的本次观察，供资源释放后在交付时核验。"""
    try:
        bindings = unique_task_source_bindings(source_bindings)
        groups = tuple(binding.group() for binding in bindings if isinstance(binding, EvidenceSourceBinding))
        evidence = await runtime.authorize_dependencies(groups, snapshot, deadline) if groups else None
        if evidence is not None:
            if evidence.status in {
                KnowledgeReauthorizationStatus.UNAVAILABLE, KnowledgeReauthorizationStatus.INTEGRITY_ERROR,
            }:
                raise knowledge_reauthorization_failure(
                    "task_source_check_unavailable", evidence.status, evidence.failure_reason,
                )
            if evidence.status is not KnowledgeReauthorizationStatus.ALLOWED:
                raise TaskAuthorizationDenied("task_source_denied")
        for binding in bindings:
            if isinstance(binding, EvidenceSourceBinding):
                continue
            runtime.require_deadline(deadline)
            if isinstance(binding, CatalogSourceBinding):
                if runtime.analysis is None:
                    raise TaskAuthorizationUnavailable("catalog_unavailable")
                pairs = set(binding.source_versions)
                documents = set(binding.documents)
                scope = KnowledgeScopeV1.from_canonical_bytes(binding.scope_json.encode("utf-8"))
                with measure_knowledge_read("selection"):
                    choices = await runtime.analysis.describe_documents(
                        scope=scope,
                        snapshot=snapshot,
                        source_refs=tuple(sorted({item[0] for item in pairs})),
                        deadline_boottime_ns=deadline.deadline_boottime_ns,
                        expected_space_ref=binding.space_ref,
                        canonical_document_refs=tuple(sorted({document for _source, _version, document in documents})),
                        source_version_refs=tuple(sorted({version for _source, version in pairs})),
                    )
                if {item.source_ref for item in choices} != {item[0] for item in pairs}:
                    raise TaskAuthorizationDenied("catalog_source_denied")
                if {(item.source_ref, item.source_version_ref) for item in choices} != pairs:
                    raise TaskDependencyUnavailable(
                        "catalog_version_changed", reason_code="knowledge_integrity_failed",
                    )
                if binding.material_refs is not None and (
                    any(item.material_refs is None for item in choices)
                    or tuple(sorted({ref for item in choices for ref in item.material_refs or ()}))
                    != binding.material_refs
                ):
                    raise TaskDependencyUnavailable(
                        "catalog_materials_changed", reason_code="knowledge_integrity_failed",
                    )
                if binding.access_revision is not None and any(
                    item.access_revision is None or item.access_revision < binding.access_revision for item in choices
                ):
                    raise TaskDependencyUnavailable(
                        "catalog_revision_changed", reason_code="knowledge_integrity_failed",
                    )
                if (
                    documents
                    and {
                        (item.source_ref, item.source_version_ref, document)
                        for item in choices
                        for document in item.canonical_document_refs
                    }
                    != documents
                ):
                    raise TaskDependencyUnavailable(
                        "catalog_document_changed", reason_code="knowledge_integrity_failed",
                    )
            elif isinstance(binding, DocumentSourceBinding):
                authority = FrozenKnowledgeAnalysisAccessSnapshotV1.from_canonical_bytes(
                    binding.authority_json.encode()
                )
                if runtime.analysis is None:
                    raise TaskAuthorizationUnavailable("document_read_not_available")
                material_refs = tuple(item.material_ref for item in authority.materials)
                async with runtime.analysis.guard_analysis_report(
                    authority=authority,
                    snapshot=snapshot,
                    material_refs=material_refs,
                    deadline_boottime_ns=deadline.deadline_boottime_ns,
                ):
                    runtime.require_deadline(deadline)
            else:
                raise TaskAuthorizationUnavailable("unknown_source_binding")
        return evidence
    except KnowledgeAnalysisFailure as error:
        if error.code in {KnowledgeAnalysisFailureCode.REVOKED, KnowledgeAnalysisFailureCode.PERMISSION_DENIED}:
            raise TaskAuthorizationDenied("task_source_unavailable") from error
        raise knowledge_analysis_failure("task_source_check_unavailable", error) from error
    except PermissionError as error:
        raise TaskAuthorizationDenied("task_source_unavailable") from error
