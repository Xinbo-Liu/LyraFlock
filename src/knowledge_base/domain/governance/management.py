"""定义管理目录的有界读取请求；不接收 SQL、文件路径或任意筛选表达式。"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from agent_contracts.knowledge.primitives import require_scalar_unicode_v1, require_uuidv7_v1
from knowledge_base.domain.governance.outbox import require_sha256_text_v1

if TYPE_CHECKING:
    from knowledge_base.domain.governance.management_access_context import ManagementAccessContextV1


class ManagementViewV1(StrEnum):
    """管理入口可以读取的现有业务目录。"""

    SPACES = "spaces"
    SPACE = "space"
    SOURCES = "sources"
    PENDING_USE = "pending_use"
    SOURCE = "source"
    SOURCE_ACCESS = "source_access"
    RECYCLE = "recycle"
    SOURCE_VERSIONS = "source_versions"
    IMPORTS = "imports"
    VERSIONS = "versions"
    SOURCE_RELEASE_CANDIDATES = "source_release_candidates"
    BUILD_PREPARATION = "build_preparation"
    EVALUATION_DATASETS = "evaluation_datasets"
    EVALUATION_SOURCES = "evaluation_sources"
    OPERATIONS = "operations"
    OPERATION_TASKS = "operation_tasks"
    ANALYSIS = "analysis"
    CONTENT_MATCH = "content_match"


@dataclass(frozen=True, slots=True)
class ManagementQueryV1:
    """以当前组织及明确空间限定列表，游标只表示上一页末项身份。"""

    view: ManagementViewV1
    organization_context_ref: str
    space_ref: str | None = None
    subject_ref: str | None = None
    after_ref: str | None = None
    limit: int = 50
    content_digest: str | None = None
    authority: ManagementAccessContextV1 | None = None

    def __post_init__(self) -> None:
        """限制目录种类、组织文本、对象引用和单页大小。"""
        from knowledge_base.domain.governance.management_access_context import ManagementAccessContextV1

        if not isinstance(self.view, ManagementViewV1):
            raise ValueError("management_view_invalid")
        require_scalar_unicode_v1(self.organization_context_ref, field_name="organization_context_ref")
        if not 1 <= len(self.organization_context_ref) <= 256 or any(
            ord(c) < 32 for c in self.organization_context_ref
        ):
            raise ValueError("management_organization_invalid")
        for name in ("space_ref", "subject_ref", "after_ref"):
            value = getattr(self, name)
            if value is not None:
                require_uuidv7_v1(value, field_name=name)
        if (self.view is ManagementViewV1.SPACES) != (self.space_ref is None):
            raise ValueError("management_space_required")
        subject_required = self.view in {
            ManagementViewV1.SOURCE, ManagementViewV1.SOURCE_VERSIONS, ManagementViewV1.SOURCE_ACCESS,
            ManagementViewV1.ANALYSIS, ManagementViewV1.OPERATION_TASKS,
            ManagementViewV1.SOURCE_RELEASE_CANDIDATES,
        }
        subject_optional = self.view in {ManagementViewV1.BUILD_PREPARATION, ManagementViewV1.VERSIONS,
                                         ManagementViewV1.PENDING_USE, ManagementViewV1.CONTENT_MATCH,
                                         ManagementViewV1.EVALUATION_DATASETS, ManagementViewV1.EVALUATION_SOURCES}
        if (subject_required and self.subject_ref is None) or (
            not subject_required and not subject_optional and self.subject_ref is not None
        ):
            raise ValueError("management_subject_invalid")
        if type(self.limit) is not int or not 1 <= self.limit <= 50:
            raise ValueError("management_page_limit_invalid")
        if (self.view is ManagementViewV1.CONTENT_MATCH) != (self.content_digest is not None):
            raise ValueError("management_content_digest_invalid")
        if self.content_digest is not None:
            require_sha256_text_v1(self.content_digest, field_name="content_digest")
        if self.authority is not None and (
            type(self.authority) is not ManagementAccessContextV1
            or self.authority.actor.organization_context_ref != self.organization_context_ref
        ):
            raise ValueError("management_access_context_scope_invalid")

    def to_json_object(self) -> dict[str, object]:
        """序列化目录条件；可信主体由认证入口单独传递，不能从启动器 JSON 自报。"""
        return {
            "view": self.view.value,
            "organization_context_ref": self.organization_context_ref,
            "space_ref": self.space_ref,
            "subject_ref": self.subject_ref,
            "after_ref": self.after_ref,
            "limit": self.limit,
            "content_digest": self.content_digest,
        }
