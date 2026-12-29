"""导入失败的有界业务诊断；只保存来源相对位置和稳定原因，不保存异常文本。"""

from __future__ import annotations

import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from agent_contracts.knowledge.primitives import KnowledgeContractError

DiagnosticCategoryV1 = Literal[
    "unsupported_format", "damaged_structure", "forbidden_capability", "resource_limit", "execution_failure"
]

# 展示解释不参与准入判定；分类器与解析器仍依据实际包、关系及原格决定失败。
_REASONS: dict[str, tuple[DiagnosticCategoryV1, str, str]] = {
    "unsupported_format": ("unsupported_format", "文件实际格式不受支持", "请导出标准 PNG、JPEG、PDF、DOCX 或 XLSX。"),
    "declared_detected_mismatch": (
        "unsupported_format",
        "文件内容与声明格式不一致",
        "请用原应用重新导出，勿仅修改扩展名。",
    ),
    "ooxml_embedding_detected": (
        "unsupported_format",
        "附件不是 Word 直接引用的标准 XLSX 包",
        "请将附件导出为标准 XLSX 后重新嵌入。",
    ),
    "ooxml_ole_detected": (
        "forbidden_capability",
        "包含 OLE 二进制对象或旧版工作簿",
        "请将对象转换为标准 XLSX 包；不支持 OLE 和旧 XLS。",
    ),
    "ooxml_macro_detected": ("forbidden_capability", "包含宏或启用宏的部件", "请另存为不含宏的标准 DOCX 或 XLSX。"),
    "ooxml_activex_detected": ("forbidden_capability", "包含 ActiveX 控件", "请移除控件并导出静态文档。"),
    "ooxml_external_relationship_detected": (
        "forbidden_capability",
        "包含外部数据连接或受限外链关系",
        "请将数据保存到工作簿并移除外部连接。",
    ),
    "source_link_protocol_restricted": (
        "forbidden_capability",
        "包含受限链接协议",
        "请移除可执行或本地文件链接，保留普通网页链接。",
    ),
    "pdf_encrypted": ("unsupported_format", "PDF 已加密", "请提供有权使用的未加密版本。"),
    "pdf_active_content": ("forbidden_capability", "PDF 包含活动内容", "请导出静态 PDF 并移除脚本或动作。"),
    "pdf_embedded_content": ("unsupported_format", "PDF 包含嵌入附件", "请将附件作为独立受支持资料上传。"),
    "workbook_hidden_sheet_unsupported": (
        "unsupported_format",
        "工作簿包含不能确认可见内容的隐藏工作表",
        "请确认所有工作表后导出可见工作表版本。",
    ),
    "workbook_structure_invalid": (
        "damaged_structure",
        "嵌入工作簿的结构或原格信息损坏",
        "请用 Excel 打开修复并另存为标准 XLSX，再重新嵌入。",
    ),
    "workbook_cell_value_invalid": (
        "damaged_structure",
        "工作簿的单元格值、类型或格式无效",
        "请修复相关工作表并保存有效单元格值后重新导入。",
    ),
    "workbook_cell_coordinate_invalid": (
        "damaged_structure", "工作簿含非法或重复的单元格坐标、合并范围",
        "请修复工作表的单元格地址和合并范围，再保存为标准 XLSX。",
    ),
    "workbook_shared_string_invalid": (
        "damaged_structure", "单元格引用的共享字符串不存在或损坏",
        "请用 Excel 修复工作簿并重新保存，勿直接修改压缩包内文件。",
    ),
    "workbook_number_format_invalid": (
        "damaged_structure", "单元格格式索引或格式声明无效",
        "请修复单元格显示格式并重新保存工作簿。",
    ),
    "workbook_numeric_value_invalid": (
        "damaged_structure", "单元格数值不是有效的有限数字",
        "请检查数值和公式保存值，修复无效数字后重新保存。",
    ),
    "workbook_cell_type_unsupported": (
        "unsupported_format", "工作簿包含不支持的单元格类型",
        "请将相关单元格转换为保存了值的普通文本或数字。",
    ),
    "document_scan_text_unavailable": (
        "execution_failure", "扫描页未取得可用文字",
        "请确认扫描页含有清晰文字，并检查图像识别服务和使用权限。也可以上传带文字层的 PDF。",
    ),
    "document_parser_task_failed": (
        "execution_failure",
        "文档解析任务未能完成",
        "请按操作引用查看运行诊断；重试仍失败时保留原件排查。",
    ),
    "document_parser_timeout": (
        "execution_failure",
        "文档解析超过本次任务期限",
        "请按操作引用检查具体解析等待或资源瓶颈。",
    ),
    "document_parser_output_invalid": (
        "execution_failure",
        "解析结果无法通过完整性核验",
        "请按操作引用查看解析任务诊断，不能采用不完整内容。",
    ),
}
for _code in (
    "ooxml_zip_invalid",
    "ooxml_path_invalid",
    "ooxml_content_types_invalid",
    "ooxml_main_part_invalid",
    "pdf_header_invalid",
    "pdf_structure_invalid",
    "polyglot_or_trailing_payload",
):
    _REASONS[_code] = (
        "damaged_structure",
        "文件容器、部件或结构不完整（" + _code + "）",
        "请用原应用打开修复并重新导出，检查嵌入部件是否完整。",
    )
for _code in ("archive_limit_exceeded", "document_resource_limit_exceeded"):
    _REASONS[_code] = (
        "resource_limit",
        "文件及子包的累计资源超过解析上限",
        "请减少附件、工作表或单元格数量，按独立资料拆分后导入。",
    )
for _code in (
    "classifier_error",
    "classifier_timeout",
    "source_size_mismatch",
    "source_digest_mismatch",
    "source_changed_before_classification",
    "source_changed_during_classification_read",
    "source_changed_during_pdf_structure_check",
    "document_parser_authentication_failed",
    "document_parser_input_invalid",
    "document_parser_protocol_invalid",
):
    _REASONS[_code] = (
        "execution_failure",
        "来源身份或执行边界无法核验（" + _code + "）",
        "请按操作引用检查来源完整性和任务运行状态后重试。",
    )


def _relative_location(value: object, *, nullable: bool = False) -> None:
    """只允许有界相对位置；部件层次用 ! 分隔，不接受宿主绝对路径和控制符。"""
    if nullable and value is None:
        return
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= 1024
        or "\\" in value
        or ":" in value
        or any(unicodedata.category(character) in {"Cc", "Cf"} for character in value)
        or any(segment in {"", ".", ".."} for part in value.split("!") for segment in part.split("/"))
    ):
        raise KnowledgeContractError("import_diagnostic_location_invalid")


@dataclass(frozen=True, slots=True)
class DocumentIssueV1:
    """跨解析进程传输的安全原因和部件位置；父进程负责绑定实际文件。"""

    reason_code: str
    part: str | None = None
    object_type: Literal["pdf", "docx", "xlsx", "embedded_workbook", "document"] = "document"

    def __post_init__(self) -> None:
        if self.reason_code not in _REASONS or self.object_type not in {
            "pdf",
            "docx",
            "xlsx",
            "embedded_workbook",
            "document",
        }:
            raise KnowledgeContractError("import_diagnostic_reason_invalid")
        _relative_location(self.part, nullable=True)

    @property
    def category(self) -> DiagnosticCategoryV1:
        """类别来自固定原因解释，不根据异常文本猜测。"""
        return _REASONS[self.reason_code][0]

    def to_object(self) -> dict[str, object]:
        """返回诊断线格式，不携带原始异常堆栈。"""
        return {"reason_code": self.reason_code, "part": self.part, "object_type": self.object_type}

    @classmethod
    def from_object(cls, value: object) -> DocumentIssueV1:
        """严格解析进程或数据库返回的诊断。"""
        if not isinstance(value, Mapping) or set(value) != {"reason_code", "part", "object_type"}:
            raise KnowledgeContractError("import_diagnostic_fields_invalid")
        try:
            return cls(**dict(value))
        except (TypeError, AttributeError) as error:
            raise KnowledgeContractError("import_diagnostic_invalid") from error


@dataclass(frozen=True, slots=True)
class ImportDiagnosticV1:
    """绑定导入清单文件的失败事实；操作引用由所属操作提供，不重复保存。"""

    stage: Literal["classifying", "parsing"]
    file: str
    issue: DocumentIssueV1

    def __post_init__(self) -> None:
        if self.stage not in {"classifying", "parsing"} or type(self.issue) is not DocumentIssueV1:
            raise KnowledgeContractError("import_diagnostic_stage_invalid")
        _relative_location(self.file)

    def to_object(self) -> dict[str, object]:
        """持久化只包含有界机器事实，展示文案由同一原因字典派生。"""
        return {"stage": self.stage, "file": self.file, **self.issue.to_object()}

    def display_object(self) -> dict[str, object]:
        """工作台提供具体原因和处理建议，不需要前端复制原因规则。"""
        category, reason, advice = _REASONS[self.issue.reason_code]
        return {**self.to_object(), "category": category, "reason": reason, "advice": advice}

    @classmethod
    def from_object(cls, value: object) -> ImportDiagnosticV1:
        """从固定持久字段重建，未知字段不能穿透到页面。"""
        if not isinstance(value, Mapping) or set(value) != {"stage", "file", "reason_code", "part", "object_type"}:
            raise KnowledgeContractError("import_diagnostic_fields_invalid")
        return cls(
            value["stage"],
            value["file"],
            DocumentIssueV1.from_object(
                {key: value[key] for key in ("reason_code", "part", "object_type")},
            ),
        )


def import_diagnostics_v1(value: object) -> tuple[ImportDiagnosticV1, ...]:
    """一个操作最多保存 16 项位置明细；缺失内容不得以截断成功替代。"""
    if not isinstance(value, Sequence) or isinstance(value, str | bytes) or len(value) > 16:
        raise KnowledgeContractError("import_diagnostics_limit")
    return tuple(ImportDiagnosticV1.from_object(item) for item in value)
