"""将一个已授权轮次中的公开输出编码为用户文件。"""

import re
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import PureWindowsPath

from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.runtime.spreadsheet_coordinates import xlsx_cell_origin_v1
from agent_contracts.tasks.models import TaskAnswer
from agent_contracts.tasks.outputs import DocumentOutput, MessageOutput, OutputFormat, TaskOutput
from app.policies.assistant_output import PublicAssistantOutputError, validate_public_assistant_content_security
from app.policies.markdown_output import markdown_append_separator, markdown_literal, markdown_paragraph_texts


@dataclass(frozen=True, slots=True)
class OutputFile:
    filename: str
    media_type: str
    content: bytes


@dataclass(frozen=True, slots=True)
class OutputExporter:
    format: OutputFormat
    media_type: str
    accepts: tuple[type[MessageOutput] | type[DocumentOutput], ...]
    encode: Callable[[MessageOutput | DocumentOutput, TaskAnswer], bytes]


@dataclass(frozen=True, slots=True)
class OutputEvidenceSelection:
    """引用沿答案的一基编号，限制沿答案的零基位置；两者均不重新排序。"""

    citation_numbers: tuple[int, ...]
    limitation_indexes: tuple[int, ...]


def select_output_evidence(
    output: MessageOutput | DocumentOutput,
    *,
    outputs: Sequence[TaskOutput],
    citation_ids: Sequence[str],
    limitations: Sequence[str],
) -> OutputEvidenceSelection:
    """文件与阅读投影共用输出的披露范围，附言不继承同轮直接文档的来源。"""
    if isinstance(output, MessageOutput) and any(isinstance(item, DocumentOutput) for item in outputs):
        return OutputEvidenceSelection((), ())
    # 保留原始披露与编号。独立段落或列表项已展示的限制无需再列一次。
    visible = markdown_paragraph_texts(output.markdown) if limitations else set()
    return OutputEvidenceSelection(
        tuple(number for number, identity in enumerate(citation_ids, start=1)
              if not isinstance(output, DocumentOutput) or identity in output.citation_ids),
        tuple(index for index, value in enumerate(limitations)
              if (not isinstance(output, DocumentOutput) or index in output.limitation_indexes)
              and markdown_literal(value) not in visible),
    )


def _ordinal(value: object) -> str | None:
    """结构定位的整数或十进制序号。"""
    if type(value) not in (int, str):
        return None
    text = str(value)
    return text if re.fullmatch(r"(?:0|[1-9][0-9]{0,19})", text) else None


def _source_position(locator: str) -> str | None:
    """只将可读页码、单元格或片段位置写入脚注，源系统的结构路径留在引用记录中。"""
    text = locator.strip()
    if not text.startswith(("{", "[")):
        return text or None
    try:
        location = loads_strict_json(text)
    except ValueError:
        return None
    if not isinstance(location, dict):
        return None
    kind = location.get("locator_kind")
    if kind == "attachment":
        parts = []
        sheet, cell = location.get("sheet"), location.get("cell")
        if isinstance(sheet, str) and sheet.strip():
            with suppress(PublicAssistantOutputError):
                parts.append("工作表 " + validate_public_assistant_content_security(sheet, "citation.sheet"))
        if isinstance(cell, str) and xlsx_cell_origin_v1(cell) is not None:
            parts.append(cell)
        for field, label in (("page", "第 {} 页"), ("paragraph", "第 {} 段"), ("image", "第 {} 幅图"),
                             ("series", "图表系列 {}"), ("block", "识别结果 {}")):
            if value := _ordinal(location.get(field)):
                parts.append(label.format(value))
        return " · ".join(parts) or None
    if kind == "canonical_node":
        path = location.get("node_path")
        if (isinstance(path, list) and len(path) >= 4 and path[:2] == ["document", "pdf-page"]
                and (page := _ordinal(path[2])) and page != "0"):
            return f"第 {page} 页"
        if node := _ordinal(location.get("node_ordinal")):
            return f"第 {node} 个内容片段"
    if kind == "plugin_result":
        start, end = _ordinal(location.get("byte_start")), _ordinal(location.get("byte_end"))
        if start is not None and end is not None:
            return f"结果快照 · UTF-8 字节 {start}–{end}"
    return None


def _markdown(output: MessageOutput | DocumentOutput, result: TaskAnswer) -> bytes:
    """保留正文空白，在文件末尾列出该输出实际采用的来源与限制。"""
    selected = select_output_evidence(output, outputs=result.outputs,
        citation_ids=tuple(item.citation_id for item in result.citations), limitations=result.limitations)
    citations = [(number, result.citations[number - 1]) for number in selected.citation_numbers]
    limits = [result.limitations[index] for index in selected.limitation_indexes]
    sections = []
    if citations:
        lines = []
        for number, item in citations:
            label = item.source_label or f"资料 {number}"
            position = _source_position(item.locator)
            location = " · ".join(str(part) for part in (label, item.version_label, item.sheet, item.row, position)
                                  if part is not None)
            location = " ".join(location.splitlines())
            lines.append(f"[^{number}]: {markdown_literal(location)}")
        sections.append("\n".join(lines))
    if limits:
        sections.append("## 限制说明\n\n" + "\n".join("- " + markdown_literal(item) for item in limits))
    text = output.markdown
    if sections:
        text += markdown_append_separator(text) + "\n\n".join(sections)
    return text.replace("\r\n", "\n").replace("\r", "\n").encode("utf-8")


_EXPORTERS = (
    OutputExporter(OutputFormat("md", "Markdown"), "text/markdown", (MessageOutput, DocumentOutput), _markdown),
)


def available_formats(output: TaskOutput) -> tuple[OutputFormat, ...]:
    """每种编码器同时决定文件在菜单中的可见性及请求时的适用范围。"""
    return tuple(exporter.format for exporter in _EXPORTERS if isinstance(output, exporter.accepts))


class UnsupportedOutputFormat(ValueError):
    """请求的格式未在文件编码器中登记。"""


def export_output(output: MessageOutput | DocumentOutput, result: TaskAnswer, extension: str) -> OutputFile:
    """按公开格式编码，生成可跨平台保存的单文件名称。"""
    exporter = next((item for item in _EXPORTERS
                     if item.format.extension == extension and isinstance(output, item.accepts)), None)
    if exporter is None:
        raise UnsupportedOutputFormat(extension)
    title = output.title if isinstance(output, DocumentOutput) else "回答"
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "_", title).strip(" .")
    stem = stem.encode("utf-8")[:230].decode("utf-8", "ignore").rstrip(" .") or "文档"
    if PureWindowsPath(stem).is_reserved():
        stem = "_" + stem
    return OutputFile(f"{stem}.{extension}", exporter.media_type, exporter.encode(output, result))
