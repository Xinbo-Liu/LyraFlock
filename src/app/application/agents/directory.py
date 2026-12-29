"""智能体目录的主体投影、权限和持久化端口。工作台外部的服务令牌不能充当管理身份。"""

from dataclasses import dataclass
from typing import Protocol

from app.schemas.agents import (
    AgentCard,
    AgentChange,
    AgentChoice,
    AgentConfiguration,
    AgentCreate,
    AgentEditor,
    AgentScope,
    ConversationAgent,
    ConversationAgentChange,
)
from app.schemas.context import TrustedContext

PLATFORM_SCOPE = "workbench.agents.platform"
ORGANIZATION_SCOPE = "workbench.agents.organization"


class AgentError(ValueError):
    """固定原因用于界面纠错，不把配置、数据库异常及账号枚举结果写入响应。"""

    def __init__(self, reason: str, status: int = 409) -> None:
        """未获权和不存在使用相同状态。"""
        self.reason, self.status = reason, status
        super().__init__(reason)


@dataclass(frozen=True, slots=True)
class AgentActor:
    """账号的个人分区、当前组织和管理范围均由经过认证的请求给出。"""

    account: str
    organization: str
    partition: str
    platform_admin: bool = False
    organization_admin: bool = False

    @classmethod
    def from_context(cls, trusted: TrustedContext) -> "AgentActor":
        """外部令牌不能使用工作台私有接口，组织管理员不继承其他组织的范围。"""
        if trusted.identity_source != "workbench":
            raise AgentError("agent_access_denied", 403)
        scopes = trusted.effective_scope.scope_refs
        return cls(trusted.identity.principal_id, trusted.org_context_ref, trusted.authorization_space_ref,
                   PLATFORM_SCOPE in scopes, ORGANIZATION_SCOPE in scopes)

    @property
    def scopes(self) -> list[AgentScope]:
        """创建权限与使用授权分开计算。"""
        scopes: list[AgentScope] = ["personal"]
        if self.platform_admin or self.organization_admin:
            scopes.append("organization")
        if self.platform_admin:
            scopes.append("platform")
        return scopes


@dataclass(frozen=True, slots=True)
class AgentOwner:
    """个人资产跟随原账号分区。组织资产归组织，即使创建者离开也由该组织管理。"""

    scope: AgentScope
    organization: str | None
    creator: str
    partition: str | None

    @classmethod
    def assign(cls, actor: AgentActor, command: AgentCreate) -> "AgentOwner":
        """个人与平台不能私带另一个组织，只有平台管理员可为其他组织创建。"""
        if command.scope not in actor.scopes or command.scope != "organization" and command.organization_ref:
            raise AgentError("agent_scope_denied", 403)
        org = command.organization_ref or actor.organization
        if org != actor.organization and not actor.platform_admin:
            raise AgentError("agent_scope_denied", 403)
        return cls(command.scope, None if command.scope == "platform" else org, actor.account,
                   actor.partition if command.scope == "personal" else None)

    def manages(self, actor: AgentActor) -> bool:
        """管理者不能读取或修改其他账号的私有草稿。"""
        if self.scope == "personal":
            return self.creator == actor.account and self.partition == actor.partition
        return actor.platform_admin or (self.scope == "organization" and actor.organization_admin
                                        and actor.organization == self.organization)

    def permits(self, actor: AgentActor, configuration: AgentConfiguration) -> bool:
        """组织范围和指定账号取交集，管理配置不带来跨组织使用权。"""
        if self.scope == "personal":
            return self.manages(actor)
        if self.scope == "organization" and self.organization != actor.organization:
            return False
        return not configuration.permitted_accounts or actor.account in configuration.permitted_accounts

    def validate(self, configuration: AgentConfiguration) -> None:
        """个人智能体不能被编辑为可以分享的公共智能体。"""
        if self.scope == "personal" and configuration.permitted_accounts:
            raise AgentError("agent_personal_sharing_denied", 422)


class AgentDirectoryPort(Protocol):
    """业务目录、选择和授权核验共用一份配置事实，调用者不能传入未保存的执行配置。"""

    async def catalog(self, actor: AgentActor, *, services: frozenset[str] = frozenset()) -> list[AgentCard]:
        """本人可用或可管理的条目。"""
        ...

    async def create(self, actor: AgentActor, command: AgentCreate) -> AgentEditor:
        """幂等创建首个草稿。"""
        ...

    async def editor(self, actor: AgentActor, agent_id: str, version: int | None = None) -> AgentEditor:
        """返回可管理的版本与审计历史。"""
        ...

    async def change(self, actor: AgentActor, agent_id: str, command: AgentChange) -> AgentEditor:
        """受修订保护的保存、发布、停用与恢复。"""
        ...

    async def favorite(self, actor: AgentActor, agent_id: str, favorite: bool) -> AgentCard:
        """收藏归个人，不更改发布修订。"""
        ...

    async def resolve(
        self, actor: AgentActor, choice: AgentChoice, *, accepted: bool = False
    ) -> AgentConfiguration:
        """新受理必须命中当前版本；已受理的任务保留历史指令并重新检查授权。"""
        ...

    async def selection(
        self, actor: AgentActor, conversation_id: str, change: ConversationAgentChange | None = None
    ) -> ConversationAgent:
        """读写经过归属核验的会话选择。"""
        ...
