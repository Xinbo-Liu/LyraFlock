"""静态链接记录和字面量读取；动态表达式只记录限制，不执行、不访问目标。"""

from __future__ import annotations

import re
from dataclasses import dataclass

from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.knowledge.source_links import source_link_node_path_v1
from knowledge_base.application.import_processing.link_targets import static_link_target_allowed_v1


@dataclass(frozen=True, slots=True)
class SourceLinkV1:
    """来源格式、原显示文字、可直接读取的目标和实际位置组成独立正文节点。"""
    file_format: str
    display_text: str
    target: str | None
    location: tuple[tuple[str, str], ...]
    limitation: str | None = None

    def __post_init__(self) -> None:
        if self.file_format not in {"pdf", "docx", "xlsx"} or not self.location:
            raise KnowledgeContractError("source_link_location_invalid")
        if self.target is not None and not static_link_target_allowed_v1(self.target):
            raise KnowledgeContractError("source_link_protocol_restricted")
        if self.target is None and not self.limitation:
            raise KnowledgeContractError("source_link_target_unavailable")

    @property
    def node_path(self) -> tuple[str, ...]:
        """为数值处理和定位提供同源、可核验的元数据身份。"""
        return source_link_node_path_v1(self.file_format, self.location)

    def text(self) -> str:
        """生成转义前的普通文本；页面按文本展示，不把目标拼成 HTML 或主动链接。"""
        labels = {"part": "部件", "paragraph": "段落", "table": "表格", "row": "行", "column": "列",
                  "sheet": "工作表", "sheet_ordinal": "工作表序号", "cell": "单元格", "page": "页",
                  "embedded_workbook": "嵌入工作簿", "word_part": "Word 部件", "word_reference": "Word 引用位置",
                  "annotation": "注释序号", "link": "链接序号"}
        position = "；".join(f"{labels.get(key, key)}：{value}" for key, value in self.location)
        lines = [f"链接信息（{self.file_format.upper()}）", f"来源位置：{position}",
                 f"显示文字：{self.display_text}" if self.display_text else "显示文字：未取得可提取文字",
                 f"目标地址：{self.target}" if self.target is not None else "目标地址：未取得静态目标"]
        if self.limitation:
            lines.append(f"读取限制：{self.limitation}")
        lines.append("仅保留原文链接信息，未访问链接目标。")
        return "\n".join(lines)


def literal_hyperlink_formula_v1(expression: str) -> tuple[str | None, str | None] | None:
    """仅取 HYPERLINK 的首个完整字符串实参，拼接、引用、嵌套函数均不求值。"""
    match = re.match(r'\s*=?\s*(?:_xlfn\.)?HYPERLINK\s*\(', expression, re.IGNORECASE)
    if match is None:
        return None
    argument = expression[match.end():].lstrip()
    literal = re.match(r'"((?:[^"]|"")*)"\s*[,;)]', argument)
    if literal is None:
        return None, "动态公式未求值，无法直接读取链接目标"
    value = literal[1].replace('""', '"')
    return (None, "工作簿内部定位：" + value) if value.startswith("#") else (value, None)


def literal_hyperlink_formula_label_v1(expression: str) -> str:
    """缓存缺失时可读取完整字符串显示参数，不计算表达式或改写原格值。"""
    match = re.fullmatch(
        r'\s*=?\s*(?:_xlfn\.)?HYPERLINK\s*\(\s*"(?:[^"]|"")*"\s*[,;]\s*"((?:[^"]|"")*)"\s*\)\s*',
        expression, re.IGNORECASE,
    )
    return match[1].replace('""', '"') if match else ""


def literal_hyperlink_field_v1(instruction: str) -> tuple[str | None, str | None] | None:
    """读取 Word HYPERLINK 字段的字面量首参数；内部锚点及动态字段保留限制说明。"""
    match = re.match(r"\s*HYPERLINK\b", instruction, re.IGNORECASE)
    if match is None:
        return None
    argument = instruction[match.end():].strip()
    target = re.match(r'"((?:[^"\\]|\\.)*)"(?:\s|$)|([^\s"\\{}]+)(?:\s|$)', argument)
    if target is None:
        return None, "内部锚点或动态字段未求值，无法直接读取外部目标"
    value = target[1].replace(r'\"', '"') if target[1] is not None else target[2]
    return (None, "文档内部锚点：" + value) if value.startswith("#") else (value, None)
