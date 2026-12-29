"""资料读取依赖的目录、当前授权核验与原版本正文端口；不读取应用任务数据库。"""

from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from agent_contracts.knowledge.analysis import FrozenKnowledgeAnalysisAccessSnapshotV1, KnowledgeAnalysisRangeV1
from agent_contracts.knowledge.context import KnowledgeScopeV1
from agent_contracts.knowledge.documents import DocumentSourceChoice
from knowledge_base.domain.query.models import QueryCatalogRecordV1


@dataclass(frozen=True, slots=True)
class DocumentPolicyPageV1:
    """同一目录只读快照中的完整材料身份和当前策略；空元组确认所选来源或文档没有材料。

    observed_at 为完整材料分页完成后的数据库时刻；空间、版本和访问修订仍来自同一可重复读快照。
    """

    space_ref: str
    observed_at: datetime
    records: tuple[QueryCatalogRecordV1, ...]
    material_refs: tuple[str, ...]
    access_revision: int
    knowledge_version_ref: str | None = None


@dataclass(frozen=True, slots=True)
class AnalysisMaterialCursorV1:
    """已采用版本中的原来源、文档与规范节点次序，不使用检索名次。"""

    source_ref: str
    source_version_ref: str
    canonical_document_ref: str
    node_ordinal: int
    material_ref: str


class AnalysisCatalogSessionPort(Protocol):
    """一个短只读事务中的目录页；页终止明确，超限不能当作完整遍历。"""

    async def document_candidates(
        self,
        *,
        scope: KnowledgeScopeV1,
        name: str | None,
        source_refs: tuple[str, ...],
        source_version_refs: tuple[str, ...] = (),
    ) -> tuple[DocumentSourceChoice, ...]:
        """按名称选当前候选，或按原版本身份重核；两者均须核当前 ACL，不授予正文读取权。"""
        ...

    async def document_policies(
        self,
        *,
        scope: KnowledgeScopeV1,
        source_version_ref: str,
        canonical_document_refs: tuple[str, ...] = (),
    ) -> DocumentPolicyPageV1:
        """读取选定完整文档的当前材料策略；空文档闭集表示整来源，未解析来源核导入默认策略。"""
        ...

    async def header(self, *, scope: KnowledgeScopeV1, source_refs: tuple[str, ...]) -> QueryCatalogRecordV1:
        """核对空间、已采用清单、完整来源集合与明确选择的文件。"""
        ...

    async def frozen_header(self, authority: FrozenKnowledgeAnalysisAccessSnapshotV1) -> QueryCatalogRecordV1:
        """回读并核冻结清单；不要求原版本仍是当前启用版本。"""
        ...

    async def report_materials(
        self,
        *,
        authority: FrozenKnowledgeAnalysisAccessSnapshotV1,
        material_refs: tuple[str, ...],
    ) -> tuple[QueryCatalogRecordV1, ...]:
        """按请求中的原材料主键读取当前 ACL 与目录，每次最多二十项，不截断请求集合。"""
        ...

    async def material_page(
        self,
        *,
        knowledge_version_ref: str,
        source_version_refs: tuple[str, ...],
        after: AnalysisMaterialCursorV1 | None,
    ) -> tuple[QueryCatalogRecordV1, ...]:
        """按原版本和节点顺序分页读取材料目录，包含没有检索证据的完整材料。"""
        ...


class AnalysisCatalogPort(Protocol):
    """固定 query-reader 连接；采用保护独立于正文 I/O 和模型执行。"""

    def session(self, *, deadline_boottime_ns: int) -> AbstractAsyncContextManager[AnalysisCatalogSessionPort]:
        """建立只读可重复读事务，离开即关闭。"""
        ...

    def adoption_guard(
        self,
        *,
        authority: FrozenKnowledgeAnalysisAccessSnapshotV1,
        deadline_boottime_ns: int,
        report_material_refs: tuple[str, ...] | None = None,
    ) -> AbstractAsyncContextManager[tuple[QueryCatalogRecordV1, ...]]:
        """单事务持空间 FOR SHARE；按需以每页二十项读取指定冻结材料的当前 ACL，完整汇总后返回。"""
        ...


class AnalysisContentReaderPort(Protocol):
    """只读取冻结版本的完整规范材料，不能读 CAS 或接受用户提供的路径。"""

    async def read_analysis_unit(
        self,
        *,
        authority: FrozenKnowledgeAnalysisAccessSnapshotV1,
        original_range: KnowledgeAnalysisRangeV1,
        deadline_boottime_ns: int,
    ) -> bytes:
        """按冻结原材料对象核稳定文件、完整长度与摘要；只读构建封存目录。"""
        ...
