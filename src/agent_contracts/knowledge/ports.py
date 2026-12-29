"""会话、agent 知识工具与知识库共用的授权查询和原文读取边界。"""

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from typing import Protocol, runtime_checkable

from agent_contracts.knowledge.analysis import (
    FrozenKnowledgeAnalysisAccessSnapshotV1,
    KnowledgeAnalysisRangeV1,
    KnowledgeDocumentWindowV1,
)
from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1, KnowledgeCallerDeadlineV1, KnowledgeScopeV1
from agent_contracts.knowledge.documents import DocumentSelection, DocumentSourceChoice
from agent_contracts.knowledge.query_request import KnowledgeQueryRequest
from agent_contracts.knowledge.query_result import KnowledgeQueryEnvelopeV1
from agent_contracts.knowledge.reauthorization import (
    CommitRecoveryReauthorizationRequestV1,
    FinalizationReauthorizationRequestV1,
    HistoryReauthorizationRequestV1,
    KnowledgeReauthorizationResultV1,
)
from agent_contracts.knowledge.selection import KnowledgeScopeResolutionV1, KnowledgeSpaceResolutionV1
from agent_contracts.knowledge.sources import ActiveSourceSnapshotV1


class KnowledgeActiveSourcesPort(Protocol):
    """读取活动版本与所选资料的可见目录，不提供正文或可复用的授权。"""

    async def inspect_active_sources(
        self, scope: KnowledgeScopeV1, selected_refs: tuple[str, ...] = (),
        *, snapshot: CurrentUserAccessSnapshotV1, selected_members_only: bool = False,
    ) -> ActiveSourceSnapshotV1:
        """在本次目录读取的三秒预算内取得同次快照，交付前重核原访问快照时效。

        所选资料须为排序去重的 UUIDv7 元组，至多五十项；尚无活动版本仍可返回获准展示的资料。
        仅选件模式须显式指定来源，核完整封存身份后只查询这些来源的当前权限。
        此调用独立计时，不接收查询的原调用截止；
        目录快照不参与查询准入计数，也不能作为后续正文读取许可。
        """


class KnowledgeReadScopePort(Protocol):
    """一次来源重核的资源生命期，不提供授权结论，也不共享事务或账户状态。"""

    def scope(self, *, deadline_boottime_ns: int) -> AbstractAsyncContextManager[None]:
        """沿来源重核的原单调截止借用资源，调用结束、失败或取消时关闭。

        资源范围只管理生命期，不含许可或资料事实。
        """
        ...


@runtime_checkable
class KnowledgeHistoryBatchPort(Protocol):
    """同次来源核验可合读连续原组。只返回经过完整核验的前缀，空前缀使用单组入口。"""

    async def reauthorize_related_history(
        self, requests: tuple[HistoryReauthorizationRequestV1, ...],
    ) -> tuple[KnowledgeReauthorizationResultV1, ...]:
        """沿原请求和截止逐组返回结果，合读无法确定拒绝归属时交还单组入口。"""
        ...


class KnowledgeQueryPort(Protocol):
    """知识库唯一应用查询边界；返回本次结果与提交核对依据，不返回可复用授权。"""

    async def resolve_default_scope(
        self,
        *,
        organization_context_ref: str,
        deadline: KnowledgeCallerDeadlineV1,
        preferred_scope: KnowledgeScopeV1 | None = None,
        effective_scope_refs: tuple[str, ...] = (),
    ) -> KnowledgeSpaceResolutionV1:
        """默认单一空间由知识域解析；映射结果不授予成员读取许可。"""

    async def resolve_message_scope(
        self,
        *,
        space_ref: str,
        organization_context_ref: str,
        deadline: KnowledgeCallerDeadlineV1,
        effective_scope_refs: tuple[str, ...] = (),
    ) -> KnowledgeScopeResolutionV1:
        """按原消息选定空间和真实组织解析唯一范围；不授予资料读取权限。"""

    async def query(self, request: KnowledgeQueryRequest) -> KnowledgeQueryEnvelopeV1:
        """在原请求范围与截止内完成检索、授权及装包，不调用生成模型或写会话。

        稠密检索通过索引端口调用嵌入模型。结果与本次范围、访问快照和截止绑定，
        包含六值查询状态及可空的最终核对依据。
        """

    async def reauthorize(
        self,
        request: FinalizationReauthorizationRequestV1
        | HistoryReauthorizationRequestV1
        | CommitRecoveryReauthorizationRequestV1,
    ) -> KnowledgeReauthorizationResultV1:
        """用新认证快照重新核对完整原始关联，不检索、不读取正文、不调用模型。

        原查询依据、原历史绑定和原计划完整恢复元数据使用各自的明确字段闭集，不能互相替代。
        结果区分整批允许、当前成员无权读取、永久撤权及核验失败。
        """


class KnowledgeAnalysisPort(Protocol):
    """授权目录与原文读取；冻结执行和当前成员读取分别核验授权。"""

    async def list_documents(
        self,
        *,
        scope: KnowledgeScopeV1,
        snapshot: CurrentUserAccessSnapshotV1,
        source_refs: tuple[str, ...],
        deadline_boottime_ns: int,
        expected_space_ref: str | None = None,
        name: str = "",
    ) -> tuple[DocumentSourceChoice, ...]:
        """有限枚举当前授权目录；空选件不能扩大正文或未来任务的授权范围。"""

    async def describe_documents(
        self,
        *,
        scope: KnowledgeScopeV1,
        snapshot: CurrentUserAccessSnapshotV1,
        source_refs: tuple[str, ...],
        deadline_boottime_ns: int,
        expected_space_ref: str | None = None,
        canonical_document_refs: tuple[str, ...] = (),
        source_version_refs: tuple[str, ...] = (),
    ) -> tuple[DocumentSourceChoice, ...]:
        """按原文件身份重核当前目录；空文件集合保持来源级范围，不冻结正文或按名称重新选择。"""

    async def resolve_documents(
        self,
        *,
        scope: KnowledgeScopeV1,
        snapshot: CurrentUserAccessSnapshotV1,
        names: tuple[str, ...],
        source_refs: tuple[str, ...],
        deadline_boottime_ns: int,
    ) -> DocumentSelection:
        """从目录匹配来源并冻结原范围；模型不能提供授权事实。"""

    async def freeze_analysis(
        self,
        *,
        scope: KnowledgeScopeV1,
        snapshot: CurrentUserAccessSnapshotV1,
        source_refs: tuple[str, ...],
        deadline_boottime_ns: int,
    ) -> FrozenKnowledgeAnalysisAccessSnapshotV1:
        """当前身份核验后冻结完整解析材料目录；空选择不能表示整个空间。"""

    def analysis_ranges(
        self,
        *,
        authority: FrozenKnowledgeAnalysisAccessSnapshotV1,
        deadline_boottime_ns: int,
    ) -> AsyncIterator[KnowledgeAnalysisRangeV1]:
        """遍历并核验原解析节点范围；元数据不含正文，也不依赖检索片段。"""

    async def read_document_window(
        self, *, authority: FrozenKnowledgeAnalysisAccessSnapshotV1, original_range: KnowledgeAnalysisRangeV1,
        character_start: int, character_limit: int, deadline_boottime_ns: int,
        content_anchor: tuple[int, int, str] | None = None,
    ) -> KnowledgeDocumentWindowV1:
        """按完整数值边界返回有界窗口和实际字符位置；数值身份仍绑定原字节和当前权限。"""

    async def read_document_windows(
        self, *, authority: FrozenKnowledgeAnalysisAccessSnapshotV1,
        original_ranges: tuple[KnowledgeAnalysisRangeV1, ...],
        character_start: int, character_limit: int, deadline_boottime_ns: int,
        current_access: Callable[[], Awaitable[CurrentUserAccessSnapshotV1]] | None = None,
        content_anchor: tuple[int, int, str] | None = None,
    ) -> tuple[KnowledgeDocumentWindowV1, ...]:
        """交付最多二十个原范围的完整有界窗口，读前与交付前重新核权，正文 I/O 不持锁。"""

    def guard_analysis_adoption(
        self,
        *,
        authority: FrozenKnowledgeAnalysisAccessSnapshotV1,
        deadline_boottime_ns: int,
    ) -> AbstractAsyncContextManager[KnowledgeCallerDeadlineV1]:
        """核原版本、冻结授权与撤回事实，交付短时保护及截止时间；不消费当前登录快照。"""

    def guard_analysis_report(
        self,
        *,
        authority: FrozenKnowledgeAnalysisAccessSnapshotV1,
        snapshot: CurrentUserAccessSnapshotV1,
        material_refs: tuple[str, ...],
        deadline_boottime_ns: int,
    ) -> AbstractAsyncContextManager[KnowledgeCallerDeadlineV1]:
        """在短时保护内核对当前主体和指定原材料的访问许可；正文读取在保护外执行。"""
