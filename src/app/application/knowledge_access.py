"""知识会话读取当前身份状态的最小端口，不负责登录或材料授权。"""

from typing import Protocol

from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1, KnowledgeCallerDeadlineV1
from app.schemas.context import TrustedContext


class CurrentKnowledgeAccessReaderPort(Protocol):
    """按站内账号或后台委托重新核对当前权限。"""

    async def current_knowledge_access_snapshot(self, context: TrustedContext) -> CurrentUserAccessSnapshotV1:
        """读取当前状态与原始有效期，不从旧请求上下文续期或放宽权限。"""


class EvaluationKnowledgeAccessReaderPort(Protocol):
    """按本次评测绑定的合成主体读取当前状态，评测流程不访问账号登录接口。"""

    async def current_snapshot(
        self, scenario_ref: str, *, caller_deadline: KnowledgeCallerDeadlineV1,
    ) -> CurrentUserAccessSnapshotV1:
        """场景只选择已绑定主体，不能使用数据集的预期结果伪造权限或拒绝状态。"""
