"""把已认证工作台会话交付为管理主体和原操作来源登记能力。"""

from agent_contracts.knowledge.analysis import AcceptedKnowledgeActorV1
from business_workbench.accounts import AccountSession, AccountStore
from business_workbench.context import workbench_scope_refs
from knowledge_base.domain.governance.management_access_context import ManagementAccessContextV1


def management_access_context(session: AccountSession) -> ManagementAccessContextV1:
    """主体、组织和职责只取已认证账号，不接收请求声明的身份。"""
    return ManagementAccessContextV1(
        AcceptedKnowledgeActorV1(
            "workbench", session.account_ref, session.organization_context_ref,
            (session.department_ref,), (), tuple(sorted(workbench_scope_refs(session.role))),
        ),
        session.role,
    )


class SessionOperationOrigin:
    """绑定本次入口会话；登记时仍由账户事务重新核对身份与摘要候选。"""

    def __init__(self, accounts: AccountStore, session: AccountSession) -> None:
        self._accounts, self._session = accounts, session
        self._authority = management_access_context(session)

    @property
    def authority(self) -> ManagementAccessContextV1:
        """返回本次可信会话转换的主体快照；实际登记仍在事务内复核当前身份。"""
        return self._authority

    async def bind(self, operation_ref: str, request_digest: bytes) -> None:
        """同候选重放不改绑定时间；不同摘要只追加，不能替换原成员或组织。"""
        await self._accounts.bind_operation_origin(
            operation_ref=operation_ref,
            request_digest=request_digest,
            session=self._session,
            organization_context_ref=self._authority.actor.organization_context_ref,
            scope_refs=frozenset(self._authority.actor.effective_scope_refs),
        )
