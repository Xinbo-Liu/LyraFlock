"""Word 派生表格的原包、实际引用与原格定位；不表示独立来源或访问权限。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass

from agent_contracts.knowledge._validation import _nfc_text, _require_digest
from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.knowledge.table import iter_table_row_frames_v1
from agent_contracts.runtime.spreadsheet_coordinates import XLSX_MAXIMUM_COLUMN_V1, XLSX_MAXIMUM_ROW_V1


@dataclass(frozen=True, slots=True)
class EmbeddedWorkbookOriginV1:
    """同一原 Word 中一个嵌入工作簿行组的闭集位置，包含子包原字节摘要。"""

    source_part: str
    relationship_ref: str
    reference_ordinal: int
    part: str
    source_digest: str
    sheet: str
    sheet_ordinal: int
    row_start: int
    row_end: int
    column_start: int
    column_end: int

    def __post_init__(self) -> None:
        """仅接受包内相对部件和有界原格坐标，不接收宿主路径。"""
        for name in ("source_part", "part", "relationship_ref", "sheet"):
            value = getattr(self, name)
            _nfc_text(value, field_name="embedded_workbook_" + name, forbid_controls=True)
            if len(value) > 1024:
                raise KnowledgeContractError("embedded_workbook_location_invalid")
        for value in (self.source_part, self.part):
            if ("\\" in value or ":" in value or any(segment in {"", ".", ".."} for segment in value.split("/"))):
                raise KnowledgeContractError("embedded_workbook_part_invalid")
        _require_digest(self.source_digest)
        for name, maximum in (
            ("reference_ordinal", (1 << 32) - 1), ("sheet_ordinal", 200),
            ("row_start", XLSX_MAXIMUM_ROW_V1), ("row_end", XLSX_MAXIMUM_ROW_V1),
            ("column_start", XLSX_MAXIMUM_COLUMN_V1), ("column_end", XLSX_MAXIMUM_COLUMN_V1),
        ):
            value = getattr(self, name)
            if type(value) is not int or not 1 <= value <= maximum:
                raise KnowledgeContractError("embedded_workbook_range_invalid")
        if self.row_start > self.row_end or self.column_start > self.column_end:
            raise KnowledgeContractError("embedded_workbook_range_invalid")

    def to_object(self) -> dict[str, object]:
        """返回可序列化的完整定位副本。"""
        return asdict(self)

    @classmethod
    def from_table(
        cls, text: str, *, source_part: str, relationship_ref: str, reference_ordinal: int, part: str,
    ) -> EmbeddedWorkbookOriginV1:
        """由完整规范行组派生单元格范围，不另存可漂移的工作表计数。"""
        return cls.from_object({
            "source_part": source_part, "relationship_ref": relationship_ref,
            "reference_ordinal": reference_ordinal, "part": part, **_table_location(text),
        })

    def require_table(self, text: str) -> None:
        """父进程核对全部行组的子包摘要、工作表与范围，拒绝伪造或过期定位。"""
        if any(getattr(self, key) != value for key, value in _table_location(text).items()):
            raise KnowledgeContractError("embedded_workbook_table_mismatch")

    @classmethod
    def from_object(cls, value: object) -> EmbeddedWorkbookOriginV1:
        """从持久定位恢复，未知字段、空字段与类型不符均拒绝。"""
        if not isinstance(value, Mapping) or set(value) != set(cls.__dataclass_fields__):
            raise KnowledgeContractError("embedded_workbook_fields_invalid")
        # 构造器逐字段核验类型；输入不能通过宽松字符串化改变位置身份。
        try:
            return cls(**dict(value))
        except (TypeError, AttributeError) as error:
            raise KnowledgeContractError("embedded_workbook_location_invalid") from error


def _table_location(text: str) -> dict[str, object]:
    """共享行组解码器已保证同一工作表及原件；此处只聚合已验证的范围。"""
    rows = [row for _start, _end, row in iter_table_row_frames_v1(text)]
    location = {name: rows[0][name] for name in ("source_digest", "sheet", "sheet_ordinal")}
    for name, aggregate in (("row_start", min), ("row_end", max), ("column_start", min), ("column_end", max)):
        coordinates: list[int] = []
        for row in rows:
            value = row[name]
            if type(value) is not int:
                raise KnowledgeContractError("embedded_workbook_range_invalid")
            coordinates.append(value)
        location[name] = aggregate(coordinates)
    return location
