"""声明已登记一次性任务独立读回的上下文绑定端口。"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from knowledge_base.domain.execution.local_launcher import OneShotTaskInputV1
from knowledge_base.domain.governance.outbox import OutboxTaskV1
from knowledge_base.ports.task_observation import (
    AuthoritativeObservationBrokerPortV1,
    IndependentTaskObservationPortV1,
)


@runtime_checkable
class ContextualTaskObservationPortV1(Protocol):
    """在 verifier 调用前绑定其本身没有携带的 broker 输入与 profile 身份。"""

    def bind_context(
        self,
        *,
        task: OutboxTaskV1,
        task_input: OneShotTaskInputV1,
        producer_profile_digest: str,
        observation_broker: AuthoritativeObservationBrokerPortV1,
    ) -> IndependentTaskObservationPortV1:
        """返回仅能服务这一个已领取任务的不可变读回端口。

        参数:
            task（OutboxTaskV1）表示已经认领、需要在当前期限内处理的任务。
            task_input（OneShotTaskInputV1）表示经身份摘要绑定、交给一次性工作者的输入记录。
            producer_profile_digest（str）表示 ``producer_profile_digest`` 对应制品或记录的预期 SHA-256 摘要。
            observation_broker（AuthoritativeObservationBrokerPortV1）表示复用已认证连接执行独立后置条件读回的宿主代理。

        返回:
            IndependentTaskObservationPortV1: 返回仅绑定当前任务、画像和 broker 身份的不可变观察端口。
        """

        ...


__all__ = ["ContextualTaskObservationPortV1"]
