"""任务轮次交付的消息、文档及其原始输出地址。"""

from dataclasses import dataclass, field
from hashlib import sha256
from typing import Final, Literal
from unicodedata import category

from agent_contracts.foundation.references import (
    WIRE_SAFE_REFERENCE_MAX_LENGTH,
    WIRE_SAFE_REFERENCE_PATTERN_TEXT,
    is_wire_safe_reference,
)

PUBLIC_ANSWER_TEXT_MAX_CHARS: Final = 64_000
MAX_TASK_OUTPUTS: Final = 32
DOCUMENT_COUNT_SOURCE_MAX_CHARS: Final = 256
_DOCUMENT_TITLE_MAX_CHARS: Final = 256
_REFERENCE_RULES = {"min_length": 1, "max_length": WIRE_SAFE_REFERENCE_MAX_LENGTH,
                    "pattern": WIRE_SAFE_REFERENCE_PATTERN_TEXT}
_TITLE_RULES = {"min_length": 1, "max_length": _DOCUMENT_TITLE_MAX_CHARS}
_MARKDOWN_RULES = {"min_length": 1, "max_length": PUBLIC_ANSWER_TEXT_MAX_CHARS}


@dataclass(frozen=True, slots=True, kw_only=True)
class OutputAddress:
    """在所属任务的指定轮次内定位一项输出。"""

    task_ref: str = field(metadata=_REFERENCE_RULES)
    round_number: int = field(metadata={"ge": 1})
    output_ref: str = field(metadata=_REFERENCE_RULES)

    def __post_init__(self) -> None:
        if (not is_wire_safe_reference(self.task_ref) or not is_wire_safe_reference(self.output_ref)
                or type(self.round_number) is not int or self.round_number < 1):
            raise ValueError("任务输出地址无效")


def _valid_title(value: str) -> bool:
    """允许单行标题的 Unicode 空格与字形连接符，发布时保留原始文字。"""
    if len(value) > _DOCUMENT_TITLE_MAX_CHARS:
        return False
    visible = value.replace("\u200c", "").replace("\u200d", "")
    return bool(visible.strip()) and all(char.isprintable() or category(char) == "Zs" for char in visible)


@dataclass(frozen=True, slots=True, kw_only=True)
class DocumentCount:
    """智能体解释数量的用途。用户原句和提交后的实际数量分别由平台复核。"""

    kind: Literal["sections", "paragraphs_per_section", "paragraphs"] = field(metadata={
        "description": "sections 为主节数。paragraphs_per_section 为每一主节各自的段数。"
                       "paragraphs 为全文总段数，限定单节时须同时提供 heading。"
    })
    value: int = field(metadata={"ge": 1, "le": 64000})
    source: str = field(metadata={"min_length": 1, "max_length": DOCUMENT_COUNT_SOURCE_MAX_CHARS,
                                  "description": "原样摘录包含确定数量和对应结构单位的用户原话。"
                                                 "篇幅、风格和近似目标留在原请求，不填作结构数量。"})
    heading: str | None = field(default=None, metadata={
        "description": "仅在统计指定单节时填该节标题。"})

    def __post_init__(self) -> None:
        if (type(self.value) is not int or not 1 <= self.value <= PUBLIC_ANSWER_TEXT_MAX_CHARS
                or self.kind == "sections" and self.value > 64
                or not self.source.strip() or len(self.source) > DOCUMENT_COUNT_SOURCE_MAX_CHARS
                or self.heading is not None and (self.kind != "paragraphs" or not _valid_title(self.heading))):
            raise ValueError("文档数量要求无效")


@dataclass(frozen=True, slots=True, kw_only=True)
class DocumentPlan:
    """定稿标题、按顺序呈现的 Markdown 标题和独立的会话说明。"""

    title: str = field(metadata=_TITLE_RULES)
    headings: tuple[str, ...] = field(metadata={"max_length": 64})
    message: str | None = None
    counts: tuple[DocumentCount, ...] = field(default=(), metadata={
        "max_length": 32, "description": "只填用户明确规定的节数或正文自然段数。"
                                         "无确定结构数量填 []。"})

    def __post_init__(self) -> None:
        if len(self.counts) > 32 or len({(c.kind, c.heading) for c in self.counts}) != len(self.counts):
            raise ValueError("文档数量要求重复或超出容量")
        labels = (self.title, *self.headings)
        if len(self.headings) > 64 or not all(_valid_title(value) for value in labels):
            raise ValueError("文档标题或章节无效")
        if self.message is not None and (not self.message.strip() or len(self.message) > 1000):
            raise ValueError("文档说明为空或超过容量")


@dataclass(frozen=True, slots=True, kw_only=True)
class MessageOutput:
    """可独立显示和保存的会话正文。"""

    output_ref: str = field(metadata=_REFERENCE_RULES)
    markdown: str = field(metadata=_MARKDOWN_RULES)
    kind: Literal["message"]


@dataclass(frozen=True, slots=True, kw_only=True)
class DocumentOutput:
    """标题与源稿分开保存，源稿中的代码围栏属于文档内容。"""

    output_ref: str = field(metadata=_REFERENCE_RULES)
    title: str = field(metadata=_TITLE_RULES)
    markdown: str = field(metadata=_MARKDOWN_RULES)
    source_format: Literal["markdown"] = "markdown"
    citation_ids: tuple[str, ...] = ()
    limitation_indexes: tuple[int, ...] = ()
    kind: Literal["document"]


@dataclass(frozen=True, slots=True, kw_only=True)
class DocumentReference:
    """指向已发布原文档；下载时重新核验原轮资料。"""

    output_ref: str = field(metadata=_REFERENCE_RULES)
    title: str = field(metadata=_TITLE_RULES)
    source: OutputAddress
    kind: Literal["document_reference"]


type TaskOutput = MessageOutput | DocumentOutput | DocumentReference


class OutputTextTooLong(ValueError):
    """本轮实际公开的正文、标题和说明合计超过字符容量。"""


def normalize_markdown(markdown: str) -> str:
    """文档与消息源稿统一以 LF 表示换行。"""
    return markdown.replace("\r\n", "\n").replace("\r", "\n")


def markdown_output(markdown: str, *, title: str | None = None) -> MessageOutput | DocumentOutput:
    """从确定的标题和正文取得可重放的轮内身份。"""
    markdown = normalize_markdown(markdown)
    identity = sha256(((title or "") + "\0" + markdown).encode("utf-8")).hexdigest()
    ref = f"out_{identity[:32]}"
    if title is None:
        return MessageOutput(kind="message", output_ref=ref, markdown=markdown)
    return DocumentOutput(kind="document", output_ref=ref, title=title, markdown=markdown)


def validate_outputs(outputs: tuple[TaskOutput, ...]) -> None:
    """核验轮内身份、标题以及整组公开内容的容量。"""
    if not outputs or len(outputs) > MAX_TASK_OUTPUTS or len({item.output_ref for item in outputs}) != len(outputs):
        raise ValueError("任务输出为空、重复或超过数量限制")
    size = 0
    for item in outputs:
        if not is_wire_safe_reference(item.output_ref):
            raise ValueError("任务输出标识无效")
        if isinstance(item, (DocumentOutput, DocumentReference)):
            if not _valid_title(item.title):
                raise ValueError("文档标题为空、过长或含控制字符")
            size += len(item.title)
        if isinstance(item, DocumentOutput) and (
            len(set(item.citation_ids)) != len(item.citation_ids)
            or len(set(item.limitation_indexes)) != len(item.limitation_indexes)
            or any(type(index) is not int or index < 0 for index in item.limitation_indexes)
        ):
            raise ValueError("文档证据定位无效")
        if isinstance(item, (DocumentOutput, MessageOutput)):
            if not item.markdown.strip():
                raise ValueError("任务输出正文为空")
            size += len(item.markdown)
    if size > PUBLIC_ANSWER_TEXT_MAX_CHARS:
        raise OutputTextTooLong("任务输出总长度超过限制")


@dataclass(frozen=True, slots=True)
class OutputFormat:
    """工作台据此展示该结果实际可下载的格式。"""

    extension: str
    label: str


def validate_output_evidence(outputs: tuple[TaskOutput, ...], citation_ids: set[str], limitation_count: int) -> None:
    """文档引用的每一项披露均须属于本轮已经核验的证据。"""
    for item in outputs:
        if isinstance(item, DocumentOutput) and (
            not citation_ids.issuperset(item.citation_ids)
            or any(index >= limitation_count for index in item.limitation_indexes)
        ):
            raise ValueError("文档采用的证据不属于本轮")


def output_text(outputs: tuple[TaskOutput, ...]) -> str:
    """依发布顺序投影会话上下文；原文档引用仅贡献标题。"""
    return "\n\n".join(item.title if isinstance(item, DocumentReference) else item.markdown for item in outputs)
