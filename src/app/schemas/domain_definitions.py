"""知识空间业务口径。资料身份由入口绑定，字段和适用条件不作为模型指令。"""

from datetime import date
from typing import Annotated, Literal, Self

from pydantic import Field, field_validator, model_validator

from app.schemas.common import StrictSchema

Label = Annotated[str, Field(min_length=1, max_length=80, pattern=r"^[\p{L}\p{N} _./（）()·%-]+$")]
Revision = Annotated[int, Field(ge=0, le=9007199254740991)]
Change = Literal["enable", "disable", "submit", "revise", "publish", "reject", "withdraw"]


class DomainDefinition(StrictSchema):
    """经管理员核对的业务概念和表头。时间窗口采用资料业务日期，首尾均包含。"""

    term: Label
    column: Label
    sheet: Label
    basis: str = Field(min_length=1, max_length=200)
    aliases: list[Label] = Field(default_factory=list, max_length=8)
    excluded: list[Label] = Field(default_factory=list, max_length=8)
    valid_from: date | None = None
    valid_until: date | None = None

    @field_validator("basis")
    @classmethod
    def check_basis(cls, value: str) -> str:
        if not value.strip() or not value.isprintable():
            raise ValueError("需要单行定义出处")
        return value

    @model_validator(mode="after")
    def check_scope(self) -> Self:
        names = [self.term, self.column, self.sheet, *self.aliases, *self.excluded]
        if any(name != name.strip() or not name for name in names):
            raise ValueError("业务字段须保留明确边界")
        for group in ([self.term, *self.aliases], [self.column, *self.excluded]):
            if len(set(name.casefold() for name in group)) < len(group):
                raise ValueError("别名重复或排除字段与目标字段冲突")
        if self.valid_from and self.valid_until and self.valid_from > self.valid_until:
            raise ValueError("适用期间无效")
        return self


class DefinitionCommand(StrictSchema):
    """提交和修订只生成候选。审批、撤销和试点开关不能夹带新定义。"""

    operation_ref: str = Field(pattern=r"^[A-Za-z0-9_-]{16,80}$")
    action: Change
    expected_revision: Revision
    entry_id: Revision = 0
    definition: DomainDefinition | None = None
    origin: Literal["user", "agent"] = "user"

    @model_validator(mode="after")
    def check_payload(self) -> Self:
        if (self.action in {"submit", "revise"}) != (self.definition is not None):
            raise ValueError("仅提交或修订时可以填写定义")
        if (self.action in {"revise", "publish", "reject", "withdraw"}) != bool(self.entry_id):
            raise ValueError("操作与待处理定义不匹配")
        if self.origin == "agent" and self.action != "submit":
            raise ValueError("智能体建议只能作为候选提交")
        return self


class DefinitionEntry(StrictSchema):
    """当前用户在所选版本内可见的口径修订。"""

    entry_id: Revision
    revision: Revision
    state: Literal["pending", "published", "rejected", "withdrawn"]
    definition: DomainDefinition
    origin: Literal["user", "agent"]
    mine: bool = False


class DefinitionEvent(StrictSchema):
    """公开变更摘要，不携带账号、对话内容或原始正文。"""

    revision: Revision
    entry_id: Revision
    action: Change
    recorded_at: str


class DefinitionView(StrictSchema):
    """试点状态、可见候选及当前版本发布记录。"""

    revision: Revision
    enabled: bool
    entries: list[DefinitionEntry]
    events: list[DefinitionEvent]
