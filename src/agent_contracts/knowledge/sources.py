"""活动版本和可见来源的目录快照；目录事实不授予后续正文读取权限。"""

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, slots=True)
class SourceDirectorySummaryV1:
    """一份来源的目录摘要；活动使用状态只汇总本次可见的封存成员。"""

    source_ref: str
    source_label: str
    current_source_version_ref: str | None
    state: str
    rights_state: str | None
    active_rights_state: str | None = None
    active_rights_valid: bool = False


@dataclass(frozen=True, slots=True)
class VisibleSourceVersionV1:
    """当前目录 ACL 可见的来源版本；使用条件是否有效仍单独核对。"""

    source_ref: str
    source_version_ref: str
    rights_state: str
    rights_valid: bool


@dataclass(frozen=True, slots=True)
class ActiveSourceSnapshotV1:
    """同次观察的活动版本及逐来源使用状态，不授予后续正文访问权限。"""

    space_ref: str
    knowledge_version_ref: str | None
    observed_at: datetime
    source_versions: tuple[VisibleSourceVersionV1, ...]
    selected_sources: tuple[SourceDirectorySummaryV1, ...] = ()
