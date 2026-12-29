"""文件处理的业务摘要与持久阶段投影；不以宿主进程状态推断业务结果。"""

from dataclasses import dataclass
from typing import Literal

from knowledge_base.domain.governance.control import OperationCommandTypeV1, OperationProgressV1, OperationStateV1
from knowledge_base.domain.governance.management_catalog import (
    CatalogReferenceV1,
    CatalogTimestampV1,
)


@dataclass(frozen=True, slots=True)
class ImportPreviewProbeV1:
    """后台只以成功操作的原受理身份核验对应资料包。"""

    operation_ref: str
    space_ref: str
    package_ref: str
    request_digest: bytes


type ProcessingBucketV1 = Literal["active", "attention", "history"]


@dataclass(frozen=True, slots=True)
class ProcessingStageV1:
    """阶段历史保留真实尝试和时间；心跳记录最近活跃，不生成完成事件。"""

    stage_ref: CatalogReferenceV1
    operation_ref: CatalogReferenceV1
    kind: Literal["import", "build", "outbox"]
    stage: str
    state: Literal["pending", "running", "succeeded", "failed", "result_unknown", "canceled"]
    attempt_ref: CatalogReferenceV1 | None
    attempt_count: int
    target_kind: str | None
    queued_at: CatalogTimestampV1 | None
    started_at: CatalogTimestampV1 | None
    completed_at: CatalogTimestampV1 | None
    heartbeat_at: CatalogTimestampV1 | None
    next_attempt_at: CatalogTimestampV1 | None
    failure_code: str | None


@dataclass(frozen=True, slots=True)
class CleanupProgressV1:
    """原操作同类清理义务在查询时刻的状态计数，覆盖全部明细页。"""

    target_kind: str
    pending: int
    running: int
    succeeded: int
    failed: int
    result_unknown: int


@dataclass(frozen=True, slots=True)
class ProcessingItemV1:
    """业务操作是列表身份，执行阶段只用于解释该操作的实际进展。"""

    operation_ref: CatalogReferenceV1
    space_ref: CatalogReferenceV1
    command_type: OperationCommandTypeV1
    state: OperationStateV1
    label: str
    source_refs: tuple[CatalogReferenceV1, ...]
    accepted_at: CatalogTimestampV1
    completed_at: CatalogTimestampV1 | None
    failure_code: str | None
    progress: OperationProgressV1
    last_progress_at: CatalogTimestampV1


@dataclass(frozen=True, slots=True)
class ProcessingPageV1:
    """活动、人工待办及历史分别分页，不让历史第一页掩盖仍在运行的操作。"""

    items: tuple[ProcessingItemV1, ...]
    next_after_ref: CatalogReferenceV1 | None
    observed_at: CatalogTimestampV1


@dataclass(frozen=True, slots=True)
class ProcessingStagesV1:
    """操作阶段按身份分页，聚合持久阶段与原 outbox 事实。"""

    items: tuple[ProcessingStageV1, ...]
    cleanup: tuple[CleanupProgressV1, ...]
    next_after_ref: CatalogReferenceV1 | None
    observed_at: CatalogTimestampV1
