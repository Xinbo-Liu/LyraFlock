"""声明从登记外部系统独立读取一次性任务结果的通用端口。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol

from knowledge_base.domain.execution.task_observation import AuthoritativeTaskObservationV1
from knowledge_base.domain.governance.outbox import OutboxTaskV1


class IndependentTaskObservationPortV1(Protocol):
    """由各基础设施适配器实现的只读外部状态读取端口。"""

    def read_authoritative_observation(
        self,
        *,
        task: OutboxTaskV1,
        task_result_profile_id: str,
        result_field_names: tuple[str, ...],
    ) -> AuthoritativeTaskObservationV1:
        """按任务身份重新读取全部登记字段，不执行新的业务副作用。

        参数:
            task（OutboxTaskV1）表示已经认领、需要在当前期限内处理的任务。
            task_result_profile_id（str）表示冻结任务清单中声明结果字段和验证器的画像标识。
            result_field_names（tuple[str, ...]）表示任务结果画像按声明顺序要求完整读回的字段名。

        返回:
            AuthoritativeTaskObservationV1: 返回外部系统当前可证明的新鲜权威观测。
        """

        ...


@dataclass(frozen=True, slots=True)
class AuthoritativeObservationExchangeV1:
    """同一 broker 连接返回的身份回显和唯一 sealed observation FD。"""

    result: Mapping[str, object]
    observation_fd: int | None


class AuthoritativeObservationBrokerPortV1(Protocol):
    """复用当前已认证 broker 连接与递增序号执行一次独立读回。"""

    def exchange_authoritative_observation(
        self,
        arguments: Mapping[str, object],
    ) -> AuthoritativeObservationExchangeV1:
        """在 producer 结果记录已关闭并确认后请求独立外部状态读回。

        参数:
            arguments（Mapping[str, object]）表示已经按固定命令合同整理的启动参数。

        返回:
            AuthoritativeObservationExchangeV1: 返回经双方身份绑定的权威观测响应。
        """

        ...

    def acknowledge_authoritative_observation(self) -> None:
        """消费方关闭 sealed observation FD 后确认宿主可以释放该 FD。"""

        ...


__all__ = [
    "AuthoritativeObservationBrokerPortV1",
    "AuthoritativeObservationExchangeV1",
    "IndependentTaskObservationPortV1",
]
