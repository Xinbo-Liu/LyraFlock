"""唯一知识查询服务的内部依赖，不定义应用可调用的第二个查询端口。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1, KnowledgeScopeV1
from agent_contracts.knowledge.query_request import KnowledgeQueryPlan
from agent_contracts.knowledge.reauthorization import (
    CommitRecoveryReauthorizationRequestV1,
    FinalizationReauthorizationRequestV1,
    HistoryReauthorizationRequestV1,
)
from agent_contracts.knowledge.sources import SourceDirectorySummaryV1, VisibleSourceVersionV1
from knowledge_base.domain.query.models import QueryCatalogRecordV1, QueryIndexHitV1, QuerySufficiencyThresholdsV1


@dataclass(frozen=True, slots=True, repr=False)
class QueryPreflightV1:
    """同一只读事务内的空间、版本与清单事实，不包含授权结论。"""

    space_ref: str
    access_revision: int
    knowledge_version_ref: str
    freshness_snapshot_ref: str
    attempt_ref: str
    collection_ref: str
    observed_at: datetime
    records: tuple[QueryCatalogRecordV1, ...]


@dataclass(frozen=True, slots=True, repr=False)
class SpaceSourceInventoryV1:
    """同一只读事务中的空间、可选活动版本与所选文件目录事实。"""

    space_ref: str
    observed_at: datetime
    active_preflight: QueryPreflightV1 | None
    selected_sources: tuple[SourceDirectorySummaryV1, ...]


@dataclass(frozen=True, slots=True, repr=False)
class QueryChannelsV1:
    """两个原始窗口各自多读第 51 条只证明截断，该条不进入融合或授权。"""

    lexical: tuple[QueryIndexHitV1, ...]
    dense: tuple[QueryIndexHitV1, ...]
    lexical_truncated: bool
    dense_truncated: bool


class QueryCatalogSessionPort(Protocol):
    """一条只读可重复读连接持有本次固定空间，不跨查询复用事务状态。"""

    async def selected_scope(self, space_ref: str, organization_context_ref: str,
                             *, effective_scope_refs: tuple[str, ...] = ()) -> KnowledgeScopeV1:
        """按精确空间及真实组织读取受众映射，不轮查范围或返回管理目录。"""
        ...

    async def resolve_space(self, scope: KnowledgeScopeV1) -> str:
        """读取当前组织或公共范围的唯一空间；资料版本和 ACL 仍在每次执行时核验。"""
        ...

    async def preflight(self, scope: KnowledgeScopeV1) -> QueryPreflightV1:
        """唯一解析范围并核活动状态、采用身份与唯一时效记录。

        参数:
            scope（KnowledgeScopeV1）表示本次调用固定且不能被资料内容改写的组织或公共知识范围。

        返回:
            QueryPreflightV1: 唯一范围解析、当前启用版本和采用身份的事务观测。
        """
        ...

    async def source_inventory(
        self, scope: KnowledgeScopeV1, selected_refs: tuple[str, ...]
    ) -> SpaceSourceInventoryV1:
        """允许尚未启用版本的空间展示所选文件；活动版本仍须通过完整预检。"""
        ...

    async def visible_source_versions(
        self, source_version_refs: tuple[str, ...], snapshot: CurrentUserAccessSnapshotV1,
    ) -> tuple[VisibleSourceVersionV1, ...]:
        """同一事务读取至多 1000 个已收录资料版本及 50 个所选当前版本的目录 ACL 和使用条件。"""
        ...

    def reauthorization_records(
        self,
        request: FinalizationReauthorizationRequestV1
        | HistoryReauthorizationRequestV1
        | CommitRecoveryReauthorizationRequestV1,
        *, related: tuple[HistoryReauthorizationRequestV1, ...] = (),
    ) -> AsyncIterator[QueryCatalogRecordV1]:
        """固定用途只回读原完整材料与绑定元数据，不接旧查询计划或正文输入。

        参数:
            request（FinalizationReauthorizationRequestV1 | HistoryReauthorizationRequestV1 |
                CommitRecoveryReauthorizationRequestV1）表示同一端口闭集中的完整本次请求，身份和原截止不得重写。

        返回:
            AsyncIterator[QueryCatalogRecordV1]: 原材料及全部正文或选项绑定的元数据记录流。
        """
        ...

    def governance(self, plan: KnowledgeQueryPlan) -> AsyncIterator[QueryCatalogRecordV1]:
        """从已认证构建评审与当前关系图读取完整时效真源。

        参数:
            plan（KnowledgeQueryPlan）表示当前调用已经绑定空间、版本、访问修订和原单调截止的查询计划。

        返回:
            AsyncIterator[QueryCatalogRecordV1]: 原评审与当前来源关系的完整受控元数据流。
        """
        ...

    def aliases(
        self, plan: KnowledgeQueryPlan, identifier: str, snapshot: CurrentUserAccessSnapshotV1
    ) -> AsyncIterator[QueryCatalogRecordV1]:
        """只读取匹配当前版本的原别名元数据，不返回正文。

        参数:
            plan（KnowledgeQueryPlan）表示当前调用已经绑定空间、版本、访问修订和原单调截止的查询计划。
            identifier（str）表示固定规则规范化的唯一资料编号，不进行正文搜索或模糊回退。
            snapshot（CurrentUserAccessSnapshotV1）表示本次已核验的成员身份和组织关系快照，不能跨成员或调用复用。

        返回:
            AsyncIterator[QueryCatalogRecordV1]: 当前版本中满足同一 ACL 谓词的有限别名元数据流。
        """
        ...

    def relations(
        self, plan: KnowledgeQueryPlan, *, evidence_refs: tuple[str, ...], material_refs: tuple[str, ...]
    ) -> AsyncIterator[QueryCatalogRecordV1]:
        """取得精确候选所需的完整原始元数据关系，缺件不能当未命中。

        参数:
            plan（KnowledgeQueryPlan）表示当前调用已经绑定空间、版本、访问修订和原单调截止的查询计划。
            evidence_refs（tuple[str, ...]）表示本次需要回读原身份的证据单元引用集合。
            material_refs（tuple[str, ...]）表示本次必须整批检查的完整材料引用集合。

        返回:
            AsyncIterator[QueryCatalogRecordV1]: 原候选需要的完整元数据记录流，不含正文。
        """
        ...

    def material_evidence(self, plan: KnowledgeQueryPlan, material_ref: str) -> AsyncIterator[QueryCatalogRecordV1]:
        """离线 Gold 完成材料授权后，读取该材料当前版本的完整证据集合。

        参数:
            plan（KnowledgeQueryPlan）表示当前调用已经绑定空间、版本、访问修订和原单调截止的查询计划。
            material_ref（str）表示已唯一选定且待回读完整证据集合的原材料引用。

        返回:
            AsyncIterator[QueryCatalogRecordV1]: 当前采用尝试中该材料的全部证据原记录。
        """
        ...

    def document_members(
        self, plan: KnowledgeQueryPlan, selected_material_ref: str
    ) -> AsyncIterator[QueryCatalogRecordV1]:
        """以已授权别名材料为锚，限量读取同规范文档的材料和原证据元数据。

        参数:
            plan（KnowledgeQueryPlan）表示本次已绑定空间、活动知识版本和原截止的查询计划。
            selected_material_ref（str）表示所选文档中已独立授权的代表别名材料引用。

        返回:
            AsyncIterator[QueryCatalogRecordV1]: 同来源版本的至多 21 条材料和已采用尝试的至多
                21 条证据原记录；各类第 21 条只证明超出 20 条边界，不授予正文访问。
        """
        ...


class QueryCatalogPort(Protocol):
    """连接工厂与独立现态核验，授权逻辑仍只在查询服务内执行。"""

    def session(self, *, deadline_boottime_ns: int) -> AbstractAsyncContextManager[QueryCatalogSessionPort]:
        """创建独立只读事务，取消或失败退出并关闭连接，成功沿所属短资源范围归还或关闭。

        参数:
            deadline_boottime_ns（int）表示原调用在 BOOTTIME 时钟上的绝对截止，不在阶段切换时延长。

        返回:
            AbstractAsyncContextManager[QueryCatalogSessionPort]: 每次开启新事务并在退出时关闭事务和游标的查询会话。
        """
        ...

    async def require_unchanged(self, plan: KnowledgeQueryPlan) -> None:
        """另开事务回核访问版本、pending状态与活动知识版本。

        参数:
            plan（KnowledgeQueryPlan）表示当前调用已经绑定空间、版本、访问修订和原单调截止的查询计划。
        """
        ...


class QueryIndexPort(Protocol):
    """固定只读索引消费者，调用方不能改端点、模型、深度或排序参数。"""

    async def retrieve(self, plan: KnowledgeQueryPlan, *, collection_ref: str) -> QueryChannelsV1:
        """在原计划截止内调用两个冻结通道，不重试或降级。

        参数:
            plan（KnowledgeQueryPlan）表示当前调用已经绑定空间、版本、访问修订和原单调截止的查询计划。
            collection_ref（str）表示当前已采用知识版本绑定的唯一 Qdrant 集合引用。

        返回:
            QueryChannelsV1: 两个均已完成且负载完整的有限检索窗口。
        """
        ...


class QueryEntryVerificationPort(Protocol):
    """核验当前部署与只读查询环境；离线评测可另附开发阈值。"""

    async def verify(
        self, scope: KnowledgeScopeV1, *, deadline_boottime_ns: int,
    ) -> QuerySufficiencyThresholdsV1 | None:
        """先核部署身份；离线评测、校准和重放返回各自已核的固定阈值。

        参数:
            scope（KnowledgeScopeV1）表示本次调用固定且不能被资料内容改写的组织或公共知识范围。
            deadline_boottime_ns（int）表示原调用在 BOOTTIME 时钟上的绝对截止，不在阶段切换时延长。

        返回:
            QuerySufficiencyThresholdsV1 | None: 离线入口的固定阈值；正式查询为 ``None``。
        """
        ...


class QueryTokenizerPort(Protocol):
    """复用冻结本地 tokenizer 的计数能力，不接受用户模型名。"""

    def count_tokens(self, text: str) -> int:
        """不截断、不填充地计算实际输入令牌数。

        参数:
            text（str）表示未经裁剪或填充的实际待计数文本。

        返回:
            int: 冻结 tokenizer 实际得到的令牌数。
        """
        ...
