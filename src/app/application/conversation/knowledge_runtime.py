"""知识会话共用的显式运行依赖；不保存授权结论、连接配置或阶段完成状态。"""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime

from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1, KnowledgeCallerDeadlineV1
from agent_contracts.knowledge.dependencies import KnowledgeDependencyGroupV1
from agent_contracts.knowledge.ports import (
    KnowledgeActiveSourcesPort,
    KnowledgeAnalysisPort,
    KnowledgeHistoryBatchPort,
    KnowledgeQueryPort,
    KnowledgeReadScopePort,
)
from agent_contracts.knowledge.purpose import KnowledgeUsePolicyV1
from agent_contracts.knowledge.reauthorization import KnowledgeMaterialAuthorizationV1, KnowledgeReauthorizationStatus
from agent_contracts.observability.knowledge_read import measure_knowledge_read
from app.application.conversation.knowledge_dependencies import (
    KnowledgeDependencyCheckV1,
    KnowledgeDependencyObservationV1,
)
from app.application.knowledge_access import CurrentKnowledgeAccessReaderPort


def require_knowledge_deadline_v1(
    deadline: KnowledgeCallerDeadlineV1,
    clock: Callable[[], tuple[datetime, int]],
) -> tuple[datetime, int]:
    """应用与离线组合根以同一规则核原双截止，不创建或延长预算。

    参数:
        deadline（KnowledgeCallerDeadlineV1）表示原调用固定截止。
        clock（Callable[[], tuple[datetime, int]]）表示本次 UTC 与 CLOCK_BOOTTIME 采样函数。

    返回:
        tuple[datetime, int]: 尚在两个截止之前的实际时钟点。
    """
    now, boottime_ns = clock()
    deadline.verify_at(now, boottime_ns)
    return now, boottime_ns


@dataclass(frozen=True, slots=True)
class KnowledgeConversationRuntime:
    """由组合根装配的知识读取、当前认证、双时钟和冻结时区呈现能力。

    字段:
        query（KnowledgeQueryPort）表示知识检索、范围解析与原来源重新授权端口。
        authenticator（CurrentKnowledgeAccessReaderPort | None）表示原请求身份所对应的当前访问状态读取者。
        clock（Callable[[], tuple[datetime, int]]）表示同次 UTC 与 CLOCK_BOOTTIME 纳秒采样。
        new_uuidv7（Callable[[], str]）表示内部查询与验证记录的 UUIDv7 工厂。
        as_of_label（Callable[[KnowledgeMaterialAuthorizationV1], str | None]）表示冻结 TZif 资产的公开日期转换。
        use_policy（KnowledgeUsePolicyV1）表示组合根固定的默认用途及产品支持集合。
        analysis（KnowledgeAnalysisPort | None）表示授权目录、原文读取与原范围核验端口。
        read_scope（KnowledgeReadScopePort | None）表示单次来源重核的资源范围；未提供的适配器独立管理每次资源。
        active_sources（KnowledgeActiveSourcesPort | None）表示独立的活动来源目录能力，不授予正文许可。
    """

    query: KnowledgeQueryPort
    authenticator: CurrentKnowledgeAccessReaderPort | None
    clock: Callable[[], tuple[datetime, int]]
    new_uuidv7: Callable[[], str]
    as_of_label: Callable[[KnowledgeMaterialAuthorizationV1], str | None]
    use_policy: KnowledgeUsePolicyV1 = field(kw_only=True)
    analysis: KnowledgeAnalysisPort | None = None
    read_scope: KnowledgeReadScopePort | None = None
    active_sources: KnowledgeActiveSourcesPort | None = None

    async def authorize_dependencies(
        self,
        groups: tuple[KnowledgeDependencyGroupV1, ...],
        snapshot: CurrentUserAccessSnapshotV1,
        deadline: KnowledgeCallerDeadlineV1,
    ) -> KnowledgeDependencyCheckV1:
        """沿原快照和预算检查来源；确定拒绝后停止读取，只保留实际核验的结果前缀。"""
        observations: list[KnowledgeDependencyObservationV1] = []
        requests = tuple(group.request(snapshot, deadline) for group in groups)
        pending_statuses = {KnowledgeReauthorizationStatus.ALLOWED, KnowledgeReauthorizationStatus.UNAVAILABLE}
        while len(observations) < len(requests):
            self.require_deadline(deadline)
            remaining = requests[len(observations):]
            with measure_knowledge_read("dependency"):
                results = (
                    await self.query.reauthorize_related_history(remaining)
                    if len(remaining) > 1 and isinstance(self.query, KnowledgeHistoryBatchPort) else ()
                )
                if not results:
                    results = (await self.query.reauthorize(remaining[0]),)
            for request, result in zip(remaining[:len(results)], results, strict=True):
                observation = KnowledgeDependencyObservationV1(request, result)
                observation.verify_at(*self.clock())
                observations.append(observation)
                if result.status not in pending_statuses:
                    break
            if observations[-1].result.status not in pending_statuses:
                break
        check = KnowledgeDependencyCheckV1(groups, tuple(observations))
        check.verify_at(*self.clock())
        return check

    def require_deadline(self, deadline: KnowledgeCallerDeadlineV1) -> tuple[datetime, int]:
        """同时比较原 UTC 和 BOOTTIME 截止，不能重新创建或放宽执行预算。

        参数:
            deadline（KnowledgeCallerDeadlineV1）表示调用入口一次形成的完整截止。

        返回:
            tuple[datetime, int]: 尚在原预算内的本次时钟观测。
        """
        return require_knowledge_deadline_v1(deadline, self.clock)
