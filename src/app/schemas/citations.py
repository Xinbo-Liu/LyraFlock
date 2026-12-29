"""公开来源引用只投影冻结字段，任务内部阅读要求不进入 HTTP 合同。"""

import json
import re
from dataclasses import asdict
from typing import NoReturn

from pydantic import BaseModel, ConfigDict, Field, model_validator

from agent_contracts.runtime.spreadsheet_coordinates import XLSX_MAXIMUM_COLUMN_V1
from agent_contracts.tasks.models import CITATION_INTERPRETATION_MAX_CHARS
from agent_contracts.tasks.models import SourceCitation as TaskSourceCitation
from app.policies.assistant_output import (
    validate_public_assistant_content_fields,
    validate_public_assistant_content_security,
)

_LOCATOR_TRIM_CHARACTERS = (
    "\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000\ufeff"
)


def _reject_json_constant(_value: str) -> NoReturn:
    """浏览器 JSON.parse 不接受 NaN、Infinity 等非 JSON 字面量。"""
    raise ValueError("引用定位不是 JSON")


def _embedded_location_texts(locator: str) -> tuple[tuple[str, str], ...]:
    """仅提取实际可展示的嵌入工作簿文字；检测副本沿用浏览器的 JSON 与数值语义。"""
    # sourceLocation 使用 ECMAScript trim；BOM 可去除，U+0085 等额外 Python 空白不在其中。
    text = locator.strip(_LOCATOR_TRIM_CHARACTERS)
    if not text.startswith("{"):
        return ()
    try:
        location = json.loads(text, parse_int=float, parse_constant=_reject_json_constant)
    except (ValueError, RecursionError):
        return ()
    if not isinstance(location, dict) or location.get("locator_kind") != "canonical_node":
        return ()
    origin = location.get("embedded_workbook")
    if not isinstance(origin, dict):
        return ()
    texts: list[tuple[str, str]] = []
    for name in ("part", "source_part", "sheet"):
        value = origin.get(name)
        if not isinstance(value, str):
            return ()
        texts.append((name, value))
    if not all(
        isinstance(value, float) and 1 <= value <= XLSX_MAXIMUM_COLUMN_V1 and value.is_integer()
        for value in (origin.get("column_start"), origin.get("column_end"))
    ):
        return ()
    if not all(
        (isinstance(value, float) and 0 <= value <= 2**53 - 1 and value.is_integer())
        or (isinstance(value, str) and re.fullmatch(r"(?:0|[1-9][0-9]{0,19})", value) is not None)
        for value in (origin.get("row_start"), origin.get("row_end"), origin.get("reference_ordinal"))
    ):
        return ()
    return tuple(texts)


def validate_source_citation_content(source: TaskSourceCitation, field_name: str = "citation_content") -> None:
    """生成反馈与公开读取共用单条来源检查；保留原身份、定位及可读摘录，只检查展示副本。"""
    values = asdict(source)
    visible = tuple((f"{field_name}.{name}", values.pop(name))
                    for name in ("source_label", "version_label", "locator", "quote", "interpretation"))
    validate_public_assistant_content_fields(
        ((name, value) for name, value in visible if isinstance(value, str)), field_name)
    for name, value in values.items():
        if isinstance(value, str) and value.strip():
            validate_public_assistant_content_security(value, f"{field_name}.{name}")
    validate_public_assistant_content_fields(
        ((f"{field_name}.locator.{name}", value) for name, value in _embedded_location_texts(source.locator)),
        field_name, join=False)


class SourceCitation(BaseModel):
    """工具分配的原始来源位置；模型只选择 citation_id，不创建来源身份。"""

    model_config = ConfigDict(frozen=True, from_attributes=True)

    citation_id: str
    source_ref: str
    source_version_ref: str
    locator: str
    quote: str | None = None
    interpretation: str | None = Field(
        default=None, max_length=CITATION_INTERPRETATION_MAX_CHARS,
        description="工具当次产生并保存的模型视觉解读，不是原件逐字引文。",
    )
    content_digest: str | None = None
    source_label: str | None = None
    space_ref: str | None = None
    version_label: str | None = None
    business_effective_at: str | None = None
    business_timezone: str | None = None
    sheet: str | None = None
    row: int | None = None

    @model_validator(mode="after")
    def validate_source_identity(self) -> "SourceCitation":
        """沿用中立身份与时间合同，并核对公开引用的真实展示文本。"""
        validate_source_citation_content(TaskSourceCitation(**self.model_dump()))
        return self
