"""文件目录选择的中立结果；选择不替代冻结授权，不保存正文。"""

import re
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum

from agent_contracts.knowledge.analysis import FrozenKnowledgeAnalysisAccessSnapshotV1
from agent_contracts.knowledge.primitives import require_uuidv7_v1


def normalized_document_name(value: str) -> str:
    """保留文件名的标点和内部空格，只规范 Unicode、大小写和外围空白。"""
    return unicodedata.normalize("NFC", value).strip().lower()


class DocumentSelectionReason(StrEnum):
    """目录解析的真实结果，不能由聊天模型声明。"""

    MATCHED = "matched"
    AMBIGUOUS = "ambiguous"
    NOT_FOUND = "not_found"
    NOT_PUBLISHED = "not_published"
    PERMISSION_DENIED = "permission_denied"
    SELECTION_CONFLICT = "selection_conflict"
    TARGET_REQUIRED = "target_required"
    TOO_BROAD = "too_broad"
    VERSION_CHANGED = "version_changed"
    FILE_IDENTITY_AMBIGUOUS = "file_identity_ambiguous"


@dataclass(frozen=True, slots=True)
class DocumentSourceChoice:
    """目录版本、名称和业务时间；readable 是来源访问状态，published 表示该资料版本是否被本次目录绑定的知识版本收录。

    应用另核目录 ACL 并附实际材料及修订；目录可见性不授予正文访问权。
    """

    source_ref: str
    source_version_ref: str
    source_label: str
    original_filename: str | None = None
    readable: bool = True
    published: bool = False
    canonical_document_refs: tuple[str, ...] = ()
    original_filenames: tuple[str, ...] = ()
    version_label: str | None = None
    business_effective_at: str | None = None
    business_timezone: str | None = None
    material_refs: tuple[str, ...] | None = None
    access_revision: int | None = None
    knowledge_version_ref: str | None = None

    def __post_init__(self) -> None:
        if type(self.readable) is not bool or type(self.published) is not bool:
            raise ValueError("来源访问状态非法")
        require_uuidv7_v1(self.source_ref, field_name="source_ref")
        require_uuidv7_v1(self.source_version_ref, field_name="source_version_ref")
        if not isinstance(self.source_label, str) or not self.source_label.strip():
            raise ValueError("文件选择缺少公开名称")
        if self.version_label is not None and (
            not isinstance(self.version_label, str) or not self.version_label.strip() or len(self.version_label) > 120
        ):
            raise ValueError("文件版本标签非法")
        if self.business_effective_at is not None:
            if not isinstance(self.business_effective_at, str) or re.fullmatch(
                r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|\+00:00)",
                self.business_effective_at,
            ) is None:
                raise ValueError("文件业务日期必须为明确 UTC 时间")
            value = datetime.fromisoformat(self.business_effective_at)
            if value.utcoffset() != UTC.utcoffset(value) or self.business_timezone is None:
                raise ValueError("文件业务日期必须有原时区事实")
        if self.business_timezone is not None and (
            not isinstance(self.business_timezone, str) or len(self.business_timezone) > 128
            or re.fullmatch(r"[A-Za-z0-9_.+-]+(?:/[A-Za-z0-9_.+-]+)*", self.business_timezone) is None
            or any(part in {".", ".."} for part in self.business_timezone.split("/"))
        ):
            raise ValueError("文件业务时区必须为注册键")
        if self.original_filename is not None and (
            not isinstance(self.original_filename, str) or not self.original_filename.strip()
        ):
            raise ValueError("文件原名非法")
        if type(self.canonical_document_refs) is not tuple or self.canonical_document_refs != tuple(
            sorted(set(self.canonical_document_refs))
        ):
            raise ValueError("文档身份集合必须唯一有序")
        for ref in self.canonical_document_refs:
            require_uuidv7_v1(ref, field_name="canonical_document_ref")
        if self.material_refs is not None:
            if type(self.access_revision) is not int or self.access_revision < 1:
                raise ValueError("已授权目录材料缺少原访问修订")
            if type(self.material_refs) is not tuple or self.material_refs != tuple(sorted(set(self.material_refs))):
                raise ValueError("目录材料身份必须唯一有序")
            for ref in self.material_refs:
                require_uuidv7_v1(ref, field_name="material_ref")
        elif self.access_revision is not None:
            raise ValueError("目录访问修订缺少实际材料身份")
        if self.knowledge_version_ref is not None:
            if self.material_refs is None:
                raise ValueError("目录知识版本缺少实际材料身份")
            require_uuidv7_v1(self.knowledge_version_ref, field_name="knowledge_version_ref")
        if (
            type(self.original_filenames) is not tuple
            or any(not isinstance(name, str) or not name.strip() for name in self.original_filenames)
            or self.original_filenames != tuple(sorted(set(self.original_filenames)))
        ):
            raise ValueError("文件原名集合必须唯一有序")


@dataclass(frozen=True, slots=True)
class DocumentSelection:
    """唯一选择带完整冻结授权，消歧结果仅携带当前授权的有限目录。"""

    reason: DocumentSelectionReason
    choices: tuple[DocumentSourceChoice, ...] = ()
    authority: FrozenKnowledgeAnalysisAccessSnapshotV1 | None = None

    def __post_init__(self) -> None:
        maximum = 50 if self.reason is DocumentSelectionReason.MATCHED else 20
        if (len(self.choices) > maximum
                or len({(item.source_ref, item.source_version_ref) for item in self.choices}) != len(self.choices)):
            raise ValueError("文档选择重复或超过上限")
        if self.reason is DocumentSelectionReason.MATCHED:
            if not self.choices or self.authority is None:
                raise ValueError("文档选择缺少冻结授权")
            expected = {
                (item.source_ref, item.source_version_ref, document)
                for item in self.choices
                for document in item.canonical_document_refs
            }
            actual = {
                (item.source_ref, item.source_version_ref, item.canonical_document_ref)
                for item in self.authority.materials
            }
            if expected != actual:
                raise ValueError("文档选择与冻结版本或完整文档范围不一致")
        elif self.authority is not None:
            raise ValueError("未完成文档选择不能携带读取授权")
