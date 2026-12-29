"""按原受理主体与当前账号权限的交集授权后台操作，保留原组织和职责上限。"""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

from agent_contracts.knowledge.analysis import AcceptedKnowledgeActorV1
from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1
from agent_contracts.knowledge.primitives import require_uuidv7_v1
from app.schemas.common import validate_safe_reference_text
from business_workbench.account_contracts import AccountRole
from business_workbench.accounts import AccountError, AccountOperationReader, OperationActor
from business_workbench.context import workbench_scope_refs
from knowledge_base.domain.governance.management_access_context import ManagementAccessContextV1
from knowledge_base.domain.governance.outbox import require_sha256_text_v1


class WorkbenchOperationAuthority:
    """从受理记录与发布父关系取得原主体，按账户现状回答知识库的授权核验。"""

    def __init__(
        self, accounts: AccountOperationReader,
        publication_parent: Callable[[str, bytes], Awaitable[tuple[str, bytes] | None]],
    ) -> None:
        self._accounts = accounts
        self._publication_parent = publication_parent

    async def read_actor(self, operation_ref: str, request_digest: bytes) -> tuple[str, OperationActor]:
        """直属工作台操作使用原记录，发布子操作沿数据库核准的父引用回读。"""
        try:
            actor = await self._accounts.read_operation_actor(
                operation_ref=operation_ref, request_digest=request_digest,
            )
        except AccountError as error:
            if error.reason != "operation_origin_unavailable":
                raise
            parent = await self._publication_parent(operation_ref, request_digest)
            if parent is None:
                raise
            operation_ref, request_digest = parent
            actor = await self._accounts.read_operation_actor(
                operation_ref=operation_ref, request_digest=request_digest,
            )
        return operation_ref, actor

    async def resolve(self, *, operation_ref: str, request_digest: str) -> ManagementAccessContextV1 | None:
        """按知识库给出的原请求摘要核验当前权限，账户服务故障由调用方区别处理。"""
        require_uuidv7_v1(operation_ref, field_name="operation_ref")
        digest = require_sha256_text_v1(request_digest, field_name="request_digest")
        try:
            origin, actor = await self.read_actor(operation_ref, bytes.fromhex(digest[7:]))
            return await WorkbenchOperationAccess(
                self._accounts, operation_ref=origin, actor=actor,
            ).current_management_access_context()
        except AccountError as error:
            if error.reason in {"operation_actor_unavailable", "operation_origin_unavailable"}:
                return None
            raise


class WorkbenchOperationAccess:
    """后台没有浏览器会话或身份模拟能力；构造者须先核对原操作的账户关联。"""

    def __init__(
        self, accounts: AccountOperationReader, *, operation_ref: str, actor: OperationActor
    ) -> None:
        require_uuidv7_v1(operation_ref, field_name="operation_ref")
        for ref in (actor.account_ref, actor.organization_context_ref):
            validate_safe_reference_text(ref, "operation_authority_reference")
        self._accounts, self._operation = accounts, operation_ref
        self._actor = actor

    async def current_management_access_context(self) -> ManagementAccessContextV1:
        """保留原主体、部门和范围上限；升职不能扩大已受理操作的职责。"""
        current = await self._accounts.require_operation_actor(self._actor)
        department = current.department_ref if current.department_ref == self._actor.department_ref else None
        roles = (AccountRole.MEMBER, AccountRole.ORGANIZATION_ADMIN, AccountRole.PLATFORM_ADMIN)
        role = roles[min(roles.index(current.role), roles.index(self._actor.role))]
        return ManagementAccessContextV1(
            AcceptedKnowledgeActorV1(
                "workbench", self._actor.account_ref, self._actor.organization_context_ref,
                (department,) if department is not None else (), (),
                tuple(sorted(self._actor.scope_refs & workbench_scope_refs(role))),
            ),
            role,
        )

    async def current_snapshot(self) -> CurrentUserAccessSnapshotV1:
        """按原主体与当前身份交集读评测资料，保留原管理范围上限。"""
        authority = await self.current_management_access_context()
        if authority.role is AccountRole.MEMBER:
            raise AccountError("operation_actor_unavailable", 403)
        return self._snapshot(authority)

    async def current_preview_snapshot(self) -> CurrentUserAccessSnapshotV1:
        """上传成员和管理员均可按当前账户与原授权的交集核验预览。"""
        return self._snapshot(await self.current_management_access_context())

    def _snapshot(self, authority: ManagementAccessContextV1) -> CurrentUserAccessSnapshotV1:
        """为一次受控读取签发短时效的当前权限事实。"""
        now = datetime.fromtimestamp(self._accounts.clock(), UTC)
        return CurrentUserAccessSnapshotV1(
            identity_source="workbench",
            user_account_ref=self._actor.account_ref,
            organization_context_ref=self._actor.organization_context_ref,
            department_refs=authority.actor.department_refs,
            position_refs=authority.actor.position_refs,
            effective_scope_refs=authority.actor.effective_scope_refs,
            auth_session_ref=self._operation,
            created_at=now,
            expires_at=now + timedelta(seconds=60),
        )
