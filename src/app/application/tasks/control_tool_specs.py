"""从强类型输入生成任务观察、答复交付和补答请求的工具规格。"""

from dataclasses import dataclass, field, replace

from pydantic import TypeAdapter

from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.runtime.tool_catalog import ToolOperation, ToolSpec, define_tool
from agent_contracts.tasks.models import (
    TaskAnswerDeclaration,
    TaskAnswerEvidence,
    TaskAskUser,
    TaskDirectQuote,
    TaskObservation,
)
from agent_contracts.tasks.outputs import DocumentPlan, OutputAddress
from app.application.answers.citations import observed_source_citations
from app.application.answers.table_evidence import TableSelection, selected_cells
from app.application.tasks.observation_paging import ReadObservationArguments


@dataclass(frozen=True, slots=True, kw_only=True)
class TaskAnswerPreparation(TaskAnswerEvidence):
    """准备依据时声明同次响应正文是否完整；未完成的正文保留为本次答复开头。"""

    rows: tuple[TableSelection, ...] = field(default=(), metadata={
        "description": "原表取值时只填 rows。选择每个来源的对象格和答案格地址，由宿主逐格取回原值及同列参照。"
    })
    quotes_only: bool = field(default=False, metadata={
        "description": "仅摘录原文时设为 true。整条只选 citation_ids，节选只交 direct_quotes。"
                       "原文、脚注和出处由系统排版，不附正文。"
    })
    body_complete: bool = field(default=False, metadata={"description":
        "同次助手正文已独立回答原问题时为true；否则为false，已有正文作为答复开头保留并续写"})
    scope_revision: str = field(default="", metadata={"description":
        "仅在用户本轮要求缩小核查范围时，逐字填写本次补答全文，在 checks 保留其余事项。"
        "系统列出拟撤回项供用户选择。普通补充、已确认的调整不填。"})

    def declaration(self, observations: tuple[TaskObservation, ...] = ()) -> TaskAnswerDeclaration:
        """仅补全明确选用的原句和计算回执中的来源号。完整来源、数值与正文仍由宿主核验。"""
        selected = self.citation_ids
        quotes = self.direct_quotes
        if self.quotes_only:
            if (not (selected or quotes) or self.checks or self.rows or self.calculations or self.body_complete
                    or selected and quotes and set(selected) != {q.citation_id for q in quotes}):
                raise ValueError("quote_selection_mixed")
            if not quotes:
                originals, conflicts = observed_source_citations(observations)
                if len(set(selected)) != len(selected) or any(
                    key in conflicts or not (source := originals.get(key)) or not source.quote
                    or source.interpretation or source.requires_context or source.sheet for key in selected
                ):
                    raise ValueError("original_not_available")
                quotes = tuple(TaskDirectQuote(citation_id=key, text=originals[key].quote or "") for key in selected)
        if self.rows:
            if (self.direct_quotes or self.calculations or selected or self.checks or self.body_complete
                    or isinstance(self, TaskDocumentPreparation)):
                raise ValueError("table_selection_mixed")
            return TaskAnswerDeclaration(citation_ids=tuple(item.citation_id for item in self.rows),
                                         direct_quotes=selected_cells(self.rows, observations),
                                         limitations=self.limitations, follow_up=self.follow_up)
        if not selected:
            # 引文已指明来源。计算的输入来源只取已成功执行的同号回执，冲突由统一核验拒绝。
            ids = dict.fromkeys(item.citation_id for item in self.direct_quotes)
            refs = {item.calculation_ref for item in self.calculations}
            if refs:
                for observed in observations:
                    if observed.status == "success":
                        for record in observed.calculations:
                            if record.calculation_ref in refs:
                                ids.update(dict.fromkeys(record.citation_ids))
            selected = tuple(ids)
        return TaskAnswerDeclaration(citation_ids=selected, limitations=self.limitations,
                                     direct_quotes=quotes, calculations=self.calculations,
                                     checks=self.checks, follow_up=self.follow_up)


@dataclass(frozen=True, slots=True, kw_only=True)
class TaskDocumentPreparation(TaskAnswerPreparation):
    """生成新文档时声明结构，导出已有文档时仅选择原地址。"""

    document: DocumentPlan | None = None
    reuse_document: OutputAddress | None = None

    def __post_init__(self) -> None:
        TaskAnswerEvidence.__post_init__(self)
        if self.quotes_only or (self.document is None) == (self.reuse_document is None):
            raise ValueError("请选择生成文档或复用原文档")

    def declaration(self, observations: tuple[TaskObservation, ...] = ()) -> TaskAnswerDeclaration:
        return replace(TaskAnswerPreparation.declaration(self, observations), document=self.document)


ANSWER_DECLARATION = TypeAdapter(TaskAnswerDeclaration)


def read_task_answer_declaration(raw: str) -> TaskAnswerDeclaration:
    """恢复完整持久声明，原限制与依据不能由新建对象的默认值补齐。"""
    try:
        document = loads_strict_json(raw)
        declaration = ANSWER_DECLARATION.validate_json(raw, strict=True)
        if document != ANSWER_DECLARATION.dump_python(declaration, mode="json"):
            raise ValueError("task_answer_declaration_incomplete")
        return declaration
    except ValueError as error:
        raise RuntimeError("task_answer_declaration_invalid") from error


ANSWER_PREPARATION = TypeAdapter(TaskAnswerPreparation)
DOCUMENT_PREPARATION = TypeAdapter(TaskDocumentPreparation)
PREPARATIONS: dict[str, TypeAdapter[TaskAnswerPreparation] | TypeAdapter[TaskDocumentPreparation]] = {
    "task.prepare_answer": ANSWER_PREPARATION, "task.prepare_document": DOCUMENT_PREPARATION,
}
_QUESTION = TypeAdapter(TaskAskUser)


def control_tool[T](reference: str, description: str, adapter: TypeAdapter[T]) -> ToolSpec:
    """生成交付与追问工具的原生参数 Schema，动作名称由工具引用表达。"""
    schema = adapter.json_schema()
    # 这些内建参数的标题只是类名或字段名的重复。只移除生成器注解，保留名为 title 的业务字段。
    for model in (schema, *schema.get("$defs", {}).values()):
        model.pop("title", None)
        for field_schema in model.get("properties", {}).values():
            field_schema.pop("title", None)
    schema.get("properties", {}).pop("action", None)
    fields = schema["properties"]
    if "citation_ids" in fields:
        fields["citation_ids"]["description"] = "选用的来源号。仅用逐字原文或计算回执时可省略。"
        fields["direct_quotes"]["description"] = "正文逐字使用的连续原文，保留空白。"
        fields["checks"]["description"] = (
            "仅用于逐项核对。name 须同时出现在用户原话和所引原句，"
            "quotes 填从零起的引文序号。缺证项留空序号。"
        )
        fields["calculations"]["description"] = "正文采用的实际计算回执、值和单位。"
    for name in ("TaskDirectQuote", "AnswerCheck", "TaskCalculation", "TableSelection"):
        if name in schema.get("$defs", {}):
            schema["$defs"][name]["additionalProperties"] = False
    if reference == "task.prepare_answer":
        # 历史回执允许缺省列声明。模型提交选格时必须给出至少一个所问列。
        row = schema["$defs"]["TableSelection"]
        row["properties"]["columns"].pop("default", None)
        row["properties"]["columns"]["minItems"] = 1
        row["required"].append("columns")
    if reference == "task.prepare_document":
        fields.pop("rows")
        fields.pop("quotes_only")
        schema["$defs"].pop("TableSelection")
        choices = {"document": DocumentPlan, "reuse_document": OutputAddress}
        for name, model in choices.items():
            # 原生工具解析器按字段的直接类型解码 JSON；可省略的对象在提供时保留完整结构。
            schema["properties"][name] = {**schema["$defs"].pop(model.__name__), "additionalProperties": False}
        schema["$defs"]["DocumentCount"]["additionalProperties"] = False
        document = schema["properties"]["document"]
        document["properties"]["counts"].pop("default", None)
        document["required"].append("counts")
        schema["oneOf"] = [{"required": [name]} for name in choices]
    if reference == "task.ask_user":
        schema["$defs"]["TaskQuestionOption"]["additionalProperties"] = False
        schema["properties"]["question"]["description"] = "向用户提出需要确认的具体问题，等待用户回答。"
    schema["additionalProperties"] = False
    tool = define_tool(tool_ref=reference, description=description, owner=__name__, category="task_control",
        parameters=schema, result_contract="runtime_result",
        operations=(ToolOperation("execute", effect="runtime_control", recovery="safe_retry"),))
    if reference == "task.prepare_answer":
        return replace(tool, contract_version=11)
    return replace(tool, contract_version=6) if reference == "task.prepare_document" else tool


# 恢复时沿用原轮用途说明并核对执行合同。当前任务状态决定模型可见的控制工具。
PREPARE_TOOL = control_tool(
    "task.prepare_answer", "提交选用的依据。仅摘录、原表、图像和逐项核查由系统按所选记录排版，不另写正文。",
    ANSWER_PREPARATION,
)
DOCUMENT_FIELD_LAYOUT = ("新建时 document 内填 title、headings、counts 和可选的 message。"
                         "附加依据和正文状态按当前工具的顶层字段填写。")
_DOCUMENT_TOOL = control_tool("task.prepare_document",
    "交付可下载的 Markdown 文档。" + DOCUMENT_FIELD_LAYOUT +
    "headings 按序列出约定的标题，可带层级。", DOCUMENT_PREPARATION)
_QUESTION_TOOL = control_tool("task.ask_user",
    "用户要求先确认或需要用户补充关键信息时，单独调用此工具暂停任务并等待回答。"
    "开放问题只填 question。有明确选择时可提供最多六个选项和简短说明，用户仍可自定义回答。", _QUESTION)
OBSERVE_TOOL = define_tool(tool_ref="task.observe", description="按引用读取本任务先前工具结果的页。",
    owner=__name__, category="task_control", parameters=ReadObservationArguments.model_json_schema(),
    result_contract="runtime_result", operations=(ToolOperation("execute", effect="runtime_control",
        authorization="context", recovery="safe_retry"),))

EXPAND_TOOLS = define_tool(tool_ref="task.list_tools", owner=__name__, category="task_control",
    description="需要额外查证、执行操作或用户指定的文件交付时，展开本轮授权的专用工具。",
    parameters={"type": "object", "properties": {}, "additionalProperties": False},
    result_contract="runtime_result", operations=(ToolOperation("execute", effect="runtime_control",
        authorization="context", recovery="safe_retry"),))


def task_control_specs(preparation: ToolSpec) -> tuple[ToolSpec, ...]:
    """冻结原轮观察、答复准备和补答控制的执行合同。"""
    return (OBSERVE_TOOL, preparation, _DOCUMENT_TOOL, _QUESTION_TOOL, EXPAND_TOOLS)


TASK_CONTROL_SPECS = task_control_specs(PREPARE_TOOL)
