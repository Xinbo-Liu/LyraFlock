"""在知识控制库保存评测定义、观察及结构化正文；目录读取与逐次授权的正文读取分开。"""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal, Protocol

from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1
from knowledge_base.domain.evaluation.evaluation_target import EvaluationTargetBindingV1
from knowledge_base.evaluation.dataset_assets import (
    EvaluationDatasetDefinitionV1,
    EvaluationObjectKindV1,
    EvaluationObjectReferenceV1,
    PreparedEvaluationDatasetV1,
)
from knowledge_base.evaluation.ending import EvaluationExecutionReceiptV1, EvaluationRunResourceObservationV1
from knowledge_base.evaluation.records import EvaluationRecordedAxisV1
from knowledge_base.evaluation.review import EvaluationReviewV1

EVALUATION_RECORD_PAGE_SIZE_V1 = 50


@dataclass(frozen=True, slots=True, repr=False)
class EvaluationRunRecordV1:
    """开发评测的运行身份和实际执行结束时间；不承载知识版本启用结论。"""

    run_ref: str
    dataset_ref: str
    definition_digest: str
    target: EvaluationTargetBindingV1
    policy_canonical_bytes: bytes
    authority_source: Literal["application", "workbench"]
    created_by: str
    created_by_identity_source: Literal["workbench"] = field(kw_only=True)
    created_at: datetime
    execution_finished_at: datetime | None
    failure_code: str | None
    resources: EvaluationRunResourceObservationV1 | None = None


@dataclass(frozen=True, slots=True)
class EvaluationAxisSummaryV1:
    """分页列表只含位置和评阅进度，不承载答案、标准或内部观察载荷。"""

    sample_ref: str
    axis_code: str
    review_required: bool
    review_revision: int
    retired: bool


@dataclass(frozen=True, slots=True, repr=False)
class EvaluationAuthorizedAxisV1:
    """本次通过授权读取的原观察和最新内容评阅，不能作为以后访问的授权缓存。"""

    record: EvaluationRecordedAxisV1
    review: EvaluationReviewV1 | None
    review_revision: int
    access_revision: int
    access_expires_at: datetime


@dataclass(frozen=True, slots=True, repr=False)
class EvaluationDefinitionStateV1:
    """原定义及实际保存、确认事实；当前头部用于提示并发修订，不替换指定定义。"""

    definition: EvaluationDatasetDefinitionV1
    predecessor_digest: str | None
    created_by: str
    created_by_identity_source: Literal["workbench"] = field(kw_only=True)
    created_at: datetime
    confirmed_by: str | None
    confirmed_by_identity_source: Literal["workbench"] | None = field(kw_only=True)
    published_at: datetime | None
    current_definition_digest: str | None
    current_draft_digest: str | None
    content_ready: bool


@dataclass(frozen=True, slots=True, repr=False)
class EvaluationContentAccessV1:
    """单个不可变内容的当前授权，不读取正文；摘要只绑定对象，不能替代本次权限核对。"""

    content_digest: str
    access_revision: int
    access_expires_at: datetime


@dataclass(frozen=True, slots=True, repr=False)
class EvaluationAxisAccessV1:
    """原轴观察及所采用评阅的当前授权，不在权限续查时装载模型回答。"""

    content_digest: str
    sample_digest: str
    review_revision: int
    access_revision: int
    access_expires_at: datetime


@dataclass(frozen=True, slots=True, repr=False)
class EvaluationAuthorizedContentV1:
    """原对象正文及本次数据库授权的修订和最早失效时间，不授予下一次读取权限。"""

    canonical_bytes: bytes
    access_revision: int
    access_expires_at: datetime


class EvaluationDefinitionRepositoryPortV1(Protocol):
    """与资料治理共用知识控制库；目录查询与需当前账户授权的正文读取分开。"""

    async def stage(self, prepared: PreparedEvaluationDatasetV1, *, organization_context_ref: str,
                   predecessor_digest: str | None, created_by: str,
                   created_by_identity_source: Literal["workbench"]) -> str:
        """登记清单并分批保存草稿；保存成功不代表标准真值已确认，也不推进当前定义。"""
        ...

    async def confirm(self, *, space_ref: str, dataset_ref: str, definition_digest: str,
                      actor: CurrentUserAccessSnapshotV1) -> str:
        """操作者确认指定内容身份；同事务核对当前权限及前驱，记录责任人后推进当前定义。"""
        ...

    async def read_definition(self, *, space_ref: str, organization_context_ref: str,
                              dataset_ref: str, definition_digest: str) -> EvaluationDatasetDefinitionV1:
        """只按本次冻结修订读取有界清单，不默取当前头部。"""
        ...

    async def read_state(self, *, space_ref: str, organization_context_ref: str,
                         dataset_ref: str, definition_digest: str) -> EvaluationDefinitionStateV1:
        """返回同一修订的实际确认事实，供页面对账；无须展开样本正文。"""
        ...

    async def read_current(self, *, space_ref: str, organization_context_ref: str,
                           dataset_ref: str) -> EvaluationDefinitionStateV1 | None:
        """管理页面读取当前草稿或已确认头部；不存在返回空，不替代独立评测的冻结定义读取。"""
        ...

    async def read_object(
        self, *, space_ref: str, organization_context_ref: str, dataset_ref: str,
        definition_digest: str, reference: EvaluationObjectReferenceV1,
    ) -> EvaluationObjectReferenceV1:
        """返回未永久清理对象的实际来源关联；调用方随后以当前账户授权，再取正文。"""
        ...

    async def read_content(self, *, space_ref: str, dataset_ref: str, definition_digest: str,
                           reference: EvaluationObjectReferenceV1,
                           actor: CurrentUserAccessSnapshotV1) -> EvaluationAuthorizedContentV1:
        """调用方每次重新读取账户状态；存储同事务核对来源权利和材料 ACL 后返回单个对象。"""
        ...

    async def authorize_content(self, *, space_ref: str, dataset_ref: str, definition_digest: str,
                                kind: EvaluationObjectKindV1, object_ref: str,
                                actor: CurrentUserAccessSnapshotV1) -> EvaluationContentAccessV1:
        """重核原对象的当前权限与期限，供评测执行和页面继续使用内容身份相同的已读正文。"""
        ...


class EvaluationRunWriterPortV1(Protocol):
    """知识控制库持久保存逐项观察；与模型生命周期分离，复用原待办运行身份。"""

    async def begin(self, *, run_ref: str, definition: EvaluationDatasetDefinitionV1,
                    target: EvaluationTargetBindingV1, policy_canonical_bytes: bytes,
                    authority_source: Literal["application", "workbench"],
                    actor: CurrentUserAccessSnapshotV1) -> bool:
        """当前受理者登记固定输入；返回是否首次登记，旧运行只能沿原记录对账。"""
        ...

    async def save_axis(self, *, run_ref: str, space_ref: str, record: EvaluationRecordedAxisV1,
                        actor: CurrentUserAccessSnapshotV1) -> str:
        """原观察和实际来源在同一事务保存；同项重传不能覆盖不同输出或复活已删除正文。"""
        ...

    async def finish(self, *, run_ref: str, space_ref: str, organization_context_ref: str,
                     failure_code: str | None, resources: EvaluationRunResourceObservationV1 | None = None) -> None:
        """进程资源退出后保存执行完成事实，缺少计划轴时只能保存失败。"""
        ...

    async def read_run(self, *, run_ref: str, space_ref: str,
                       organization_context_ref: str) -> EvaluationRunRecordV1:
        """读取同一运行的固定输入，不取当前定义替代。"""
        ...


class EvaluationRunRepositoryPortV1(EvaluationRunWriterPortV1, Protocol):
    """账户界面按当前授权读取观察及追加评阅；一次性执行者不取得评阅写能力。"""

    async def read_execution_receipt(self, *, run_ref: str, space_ref: str,
                                     organization_context_ref: str) -> EvaluationExecutionReceiptV1 | None:
        """读取经独立观察采纳的退出回执；缺少回执时不能继续质量采纳。"""
        ...

    async def read_decision(self, *, run_ref: str, space_ref: str,
                            organization_context_ref: str) -> bytes | None:
        """读取原已采纳的紧凑结论；重传不按后来的评阅重写历史结果。"""
        ...

    async def adopt_decision(self, *, run_ref: str, space_ref: str, decision_canonical_bytes: bytes,
                             actor: CurrentUserAccessSnapshotV1) -> bytes:
        """同事务核对回执、评阅身份及当前权限，写唯一结论并完成原独立评测操作。"""
        ...

    async def read_review_input_digest(self, *, run_ref: str, space_ref: str,
                                       organization_context_ref: str) -> str:
        """数据库统一标识实际观察及最新评阅；用于跨页读取和最终采纳，普通轮询不调用。"""
        ...

    async def read_page(self, *, run_ref: str, space_ref: str, organization_context_ref: str,
                        after: tuple[str, str] | None,
                        ) -> tuple[tuple[EvaluationAxisSummaryV1, ...], tuple[str, str] | None]:
        """有界返回实际保存项，列表本身不授予正文读取权限。"""
        ...

    async def read_axis(self, *, run_ref: str, space_ref: str, sample_ref: str, axis_code: str,
                        actor: CurrentUserAccessSnapshotV1) -> EvaluationAuthorizedAxisV1:
        """按当前来源、权利和 ACL 读取单项，历史评阅仅在内容身份未变时复用。"""
        ...

    async def authorize_axis(self, *, run_ref: str, space_ref: str, sample_ref: str, axis_code: str,
                             actor: CurrentUserAccessSnapshotV1) -> EvaluationAxisAccessV1:
        """读取原观察及所采用评阅的内容身份与当前期限，不展开模型输入输出。"""
        ...

    async def save_review(self, *, run_ref: str, space_ref: str, request_ref: str,
                          review: EvaluationReviewV1, expected_revision: int,
                          actor: CurrentUserAccessSnapshotV1) -> tuple[EvaluationReviewV1, int]:
        """责任人取当前账户；沿请求身份对账，旧页不能覆盖其他评阅。"""
        ...
