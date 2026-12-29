"""隔离工作台为已受理评测读取真实账户；不进入正式应用制品或依赖浏览器 Cookie。"""

from __future__ import annotations

from dataclasses import replace

from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1, KnowledgeCallerDeadlineV1
from agent_contracts.knowledge.primitives import KnowledgeContractError, require_uuidv7_v1
from app.schemas.common import validate_safe_reference_text
from business_workbench.accounts import AccountOperationReader, OperationActor
from business_workbench.operation_access import WorkbenchOperationAccess, WorkbenchOperationAuthority
from knowledge_base.adapters.postgres.control import PostgresControlOperationRepository
from knowledge_base.adapters.postgres.publication import PostgresPublicationRepositoryV1


async def load_workbench_operation_actor_v1(
    accounts: AccountOperationReader, operations: PostgresControlOperationRepository,
    publications: PostgresPublicationRepositoryV1, *, operation_ref: str,
) -> OperationActor:
    """按知识控制库实际受理摘要核对工作台关联，再取得原账户；不得从当前登录成员猜测任务发起者。"""
    digest = await operations.read_operation_request_digest(operation_ref)
    _origin, actor = await WorkbenchOperationAuthority(accounts, publications.parent).read_actor(operation_ref, digest)
    return actor


class WorkbenchEvaluationAuthorityV1:
    """固定启动器从权威操作记录绑定原操作者，场景仅选择该真实账户，不模拟其他权限。"""

    def __init__(self, accounts: AccountOperationReader, *, operation_ref: str, actor: OperationActor,
                 scenario_refs: frozenset[str]) -> None:
        """身份与场景来自已受理操作和冻结定义；禁止用安装组织或样本预期结果装配身份。"""
        require_uuidv7_v1(operation_ref, field_name="operation_ref")
        for value in (actor.account_ref, *scenario_refs):
            validate_safe_reference_text(value, "evaluation_authority_reference")
        if not scenario_refs:
            raise KnowledgeContractError("evaluation_authority_scenarios_missing")
        self._scenarios = scenario_refs
        self._access = WorkbenchOperationAccess(accounts, operation_ref=operation_ref, actor=actor)

    async def current_snapshot(self, scenario_ref: str, *,
                               caller_deadline: KnowledgeCallerDeadlineV1) -> CurrentUserAccessSnapshotV1:
        """每次读取当前账户；退出或改密不取消已受理任务，账户移除、主体不符和过期请求仍拒绝。"""
        if scenario_ref not in self._scenarios:
            raise KnowledgeContractError("evaluation_authority_scenario_unbound")
        current = await self._access.current_snapshot()
        if current.created_at >= caller_deadline.expires_at:
            raise KnowledgeContractError("evaluation_authority_deadline_exhausted")
        return replace(current, expires_at=min(current.expires_at, caller_deadline.expires_at))
