"""管理入口认证后交付的主体、职责及其知识访问能力。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from enum import StrEnum

from agent_contracts.knowledge.analysis import AcceptedKnowledgeActorV1
from agent_contracts.knowledge.context import KNOWLEDGE_ORGANIZATION_ADMIN_SCOPE_V1, KNOWLEDGE_PLATFORM_ADMIN_SCOPE_V1


class ManagementRoleV1(StrEnum):
    """共享管理核心的固定职责集合；认证方式及账号持久化属于各入口。"""

    PLATFORM_ADMIN = "platform_admin"
    ORGANIZATION_ADMIN = "organization_admin"
    MEMBER = "member"


def management_scope_refs_v1(role: ManagementRoleV1) -> frozenset[str]:
    """固定管理角色对应的知识能力，进入当前快照及原操作的权限上限。"""
    if role is ManagementRoleV1.PLATFORM_ADMIN:
        return frozenset({KNOWLEDGE_PLATFORM_ADMIN_SCOPE_V1, KNOWLEDGE_ORGANIZATION_ADMIN_SCOPE_V1})
    if role is ManagementRoleV1.ORGANIZATION_ADMIN:
        return frozenset({KNOWLEDGE_ORGANIZATION_ADMIN_SCOPE_V1})
    return frozenset()


@dataclass(frozen=True, slots=True)
class ManagementAccessContextV1:
    """仅接受服务端认证结果，不接受客户端在管理命令中指定身份或授权。

    主体事实用于所有权、组织和 ACL 核验；管理角色在对应范围内拥有全部资料权限。
    后台接续须以原主体及原权限上限重新取得当前事实，不能换成当前管理员。
    """

    actor: AcceptedKnowledgeActorV1
    role: ManagementRoleV1

    def __post_init__(self) -> None:
        if type(self.actor) is not AcceptedKnowledgeActorV1 or not isinstance(self.role, ManagementRoleV1):
            raise ValueError("management_access_context_invalid")

    def to_json_object(self) -> dict[str, object]:
        """产生数据库受控入口的具名参数；不混入业务请求摘要。"""
        return {"actor": asdict(self.actor), "role": self.role.value}

    @classmethod
    def from_object(cls, value: object) -> ManagementAccessContextV1:
        """仅恢复受信内部通道的当前主体与职责；不接受额外字段或客户端认证声明。"""
        if (not isinstance(value, Mapping) or set(value) != {"actor", "role"}
                or not isinstance(value["actor"], Mapping) or not isinstance(value["role"], str)):
            raise ValueError("management_access_context_invalid")
        return cls(AcceptedKnowledgeActorV1.from_object(value["actor"]), ManagementRoleV1(value["role"]))
