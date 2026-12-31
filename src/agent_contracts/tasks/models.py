"""业务工具、答案事实与来源观察的标准库合同；不定义模型动作或提供方协议。"""

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, DecimalException
from typing import Final, Literal, get_args

from agent_contracts.foundation.references import is_wire_safe_reference, validate_safe_reference_text
from agent_contracts.foundation.strict_json import JsonValue, canonical_json_bytes, validate_json_path
from agent_contracts.runtime.spreadsheet_coordinates import XLSX_MAXIMUM_ROW_V1
from agent_contracts.tasks.outputs import PUBLIC_ANSWER_TEXT_MAX_CHARS as PUBLIC_ANSWER_TEXT_MAX_CHARS
from agent_contracts.tasks.outputs import (
    DocumentPlan,
    TaskOutput,
    output_text,
    validate_output_evidence,
    validate_outputs,
)
from agent_contracts.tasks.sources import (
    AttachmentSourceBinding,
    CatalogSourceBinding,
    DocumentSourceBinding,
    EvidenceSourceBinding,
    PluginResultSourceBinding,
    TaskSourceBinding,
)

# 这些原因可公开投影；能否重试仍由实际能力及原调用预算决定。
TASK_READ_FAILURE_REASONS_V1: Final = frozenset({
    "knowledge_resource_saturated", "knowledge_query_timeout", "knowledge_read_unavailable",
    "knowledge_integrity_failed",
})


def _text(value: str, *, maximum: int, empty: bool = False) -> None:
    """限制中立文本容量并拒绝空业务字段，不回显输入内容。"""
    if not isinstance(value, str) or len(value) > maximum or (not empty and not value.strip()):
        raise ValueError("任务文本为空或超出合同容量")


CITATION_QUOTE_MAX_CHARS: Final = 16000
ANSWER_CITATIONS_MAX: Final = 256
ANSWER_CHECKS_MAX: Final = 32
CITATION_INTERPRETATION_MAX_CHARS: Final = 16000
ANSWER_DIRECT_QUOTES_MAX: Final = 32


@dataclass(frozen=True, slots=True, kw_only=True)
class SourceCitation:
    """工具分配的原始来源位置；模型只选择 citation_id，不创建来源身份。"""

    citation_id: str
    source_ref: str
    source_version_ref: str
    locator: str
    # 工具实际交付的可读材料；表格保留原单元格文字与坐标，摘要仍绑定原存储字节。
    quote: str | None = None
    interpretation: str | None = None
    content_digest: str | None = None
    source_label: str | None = None
    space_ref: str | None = None
    version_label: str | None = None
    business_effective_at: str | None = None
    business_timezone: str | None = None
    # 为真时引用只提供检索定位或摘要；答案须采用对应来源实际原文阅读结果的引用。
    requires_context: bool = False
    sheet: str | None = None
    row: int | None = None

    def __post_init__(self) -> None:
        """业务日期是可空 UTC 文本、时区为注册键语法；这些事实不授予或撤销访问权。"""
        if type(self.requires_context) is not bool:
            raise ValueError("citation_context_flag_invalid")
        if (self.sheet is None) != (self.row is None):
            raise ValueError("citation_sheet_row_incomplete")
        if self.sheet is not None and (
            not isinstance(self.sheet, str) or not self.sheet or type(self.row) is not int
            or not 1 <= self.row <= XLSX_MAXIMUM_ROW_V1
        ):
            raise ValueError("citation_sheet_row_invalid")
        for value in (self.citation_id, self.source_ref, self.source_version_ref):
            _text(value, maximum=256)
        _text(self.locator, maximum=10000)
        if self.quote is not None:
            _text(self.quote, maximum=CITATION_QUOTE_MAX_CHARS, empty=True)
        if self.interpretation is not None:
            _text(self.interpretation, maximum=CITATION_INTERPRETATION_MAX_CHARS, empty=True)
        if self.source_label is not None:
            _text(self.source_label, maximum=120)
        if self.space_ref is not None:
            _text(self.space_ref, maximum=256)
        if self.version_label is not None:
            _text(self.version_label, maximum=120)
        if self.business_effective_at is not None:
            _text(self.business_effective_at, maximum=32)
            if (
                re.fullmatch(
                    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|\+00:00)", self.business_effective_at
                )
                is None
            ):
                raise ValueError("来源业务日期必须为明确 UTC 时间")
            business_at = datetime.fromisoformat(self.business_effective_at)
            if business_at.utcoffset() != UTC.utcoffset(business_at) or self.business_timezone is None:
                raise ValueError("来源业务日期必须有原时区事实")
        if self.business_timezone is not None and (
            not isinstance(self.business_timezone, str)
            or len(self.business_timezone) > 128
            or re.fullmatch(r"[A-Za-z0-9_.+-]+(?:/[A-Za-z0-9_.+-]+)*", self.business_timezone) is None
            or any(part in {".", ".."} for part in self.business_timezone.split("/"))
        ):
            raise ValueError("来源业务时区必须为注册键")


@dataclass(frozen=True, slots=True, kw_only=True)
class CalculationRecord:
    """实际计算的有限十进制结果及原来源；由适配器产生，不能由模型声明替代。"""

    calculation_ref: str
    value: str
    unit: str
    citation_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        """计算记录与最终数值声明使用同一数值边界。"""
        TaskCalculation(calculation_ref=self.calculation_ref, value=self.value, unit=self.unit)
        for reference in self.citation_ids:
            _text(reference, maximum=256)


@dataclass(frozen=True, slots=True, kw_only=True)
class ReadingCoverage:
    """一次原文窗口的实际覆盖；到末尾不等于所有单元均已读取或分析。"""

    reading_ref: str
    total_units: int
    start_unit: int
    start_character: int
    end_unit: int
    end_character: int
    read_characters: int
    unreadable_units: tuple[int, ...] = ()
    reached_end: bool = False

    def __post_init__(self) -> None:
        """限制游标及实际读取计数，不推断内容是否足以回答用户问题。"""
        _text(self.reading_ref, maximum=256)
        if (
            any(
                type(value) is not int or value < 0
                for value in (
                    self.total_units,
                    self.start_unit,
                    self.start_character,
                    self.end_unit,
                    self.end_character,
                    self.read_characters,
                    *self.unreadable_units,
                )
            )
            or not 0 <= self.start_unit <= self.end_unit <= self.total_units
        ):
            raise ValueError("原文覆盖游标非法")
        if self.start_unit == self.end_unit and self.end_character < self.start_character:
            raise ValueError("原文覆盖字符游标倒退")
        if self.reached_end != (self.end_unit == self.total_units and self.end_character == 0):
            raise ValueError("原文覆盖末尾与游标不一致")


@dataclass(frozen=True, slots=True, kw_only=True)
class DisplaySuggestion:
    """展示产物中的可选输入建议；不持有任务执行权。"""

    action_ref: str
    label: str
    description: str
    submit_text: str


@dataclass(frozen=True, slots=True, kw_only=True)
class DisplayArtifact:
    """适配器产生的有限表格卡片，禁止嵌入执行状态或任意嵌套对象。"""

    card_ref: str
    title: str
    text: str
    rows: tuple[dict[str, None | bool | int | float | str], ...] = ()
    actions: tuple[DisplaySuggestion, ...] = ()
    result_ref: str | None = None
    result_path: tuple[str | int, ...] = ()

    def __post_init__(self) -> None:
        """类型合同先限制容量，公开内容安全继续由输出边界校验。"""
        _text(self.card_ref, maximum=256)
        _text(self.title, maximum=120)
        _text(self.text, maximum=1000)
        if self.result_ref is not None:
            _text(self.result_ref, maximum=256)
        validate_json_path(self.result_path)
        if len(self.rows) > 100 or len(self.actions) > 20:
            raise ValueError("展示产物超出容量")
        for row in self.rows:
            if not 1 <= len(row) <= 40:
                raise ValueError("展示行字段数量非法")
            for key, value in row.items():
                _text(key, maximum=64)
                if value is not None and type(value) not in (str, bool, int, float):
                    raise ValueError("展示行只接受标量值")
                if isinstance(value, str):
                    _text(value, maximum=4000, empty=True)


@dataclass(frozen=True, slots=True, kw_only=True)
class ObservationPart:
    """完整原观察的组成部分目录；计数不表示模型已读内容，路径只定位原始数据。"""

    component: Literal["text", "citations", "data", "result", "reading_coverage", "calculations"]
    total: int
    unit: Literal["characters", "items", "fields", "value"]
    data_path: tuple[str | int, ...] = ()

    def __post_init__(self) -> None:
        """路径按原 JSON 键和非负下标定位，目录不能改写原数据类型。"""
        if self.component not in get_args(ObservationPart.__annotations__["component"]) or self.unit not in get_args(
            ObservationPart.__annotations__["unit"]
        ):
            raise ValueError("观察组成部分类型或分段单位非法")
        if type(self.total) is not int or self.total < 0:
            raise ValueError("观察组成部分计数非法")
        validate_json_path(self.data_path)


@dataclass(frozen=True, slots=True, kw_only=True)
class ObservationView:
    """仅模型上下文中的显式页；原观察及其来源仍完整保存于原任务步骤。"""

    original_observation_ref: str
    component: Literal["text", "citations", "data", "result", "reading_coverage", "calculations"]
    data_path: tuple[str | int, ...]
    start: int
    end_exclusive: int
    total: int

    def __post_init__(self) -> None:
        """起止和总量描述实际模型页，不能以到了某页末尾冒称已看完整观察。"""
        _text(self.original_observation_ref, maximum=256)
        ObservationPart(component=self.component, total=self.total, unit="items", data_path=self.data_path)
        if any(type(value) is not int for value in (self.start, self.end_exclusive)) or not (
            0 <= self.start <= self.end_exclusive <= self.total
        ):
            raise ValueError("观察页游标非法")


@dataclass(frozen=True, slots=True, kw_only=True)
class ResultPayload:
    """随原观察持久化的完整领域结果；默认模型投影与摘要不展开此字段。"""

    result_ref: str
    contract_ref: str
    operation_id: str
    value: JsonValue

    def __post_init__(self) -> None:
        """只接受有界的规范 JSON，拒绝非法浮点和 Unicode，不截断业务结果。"""
        _text(self.result_ref, maximum=256)
        if not is_wire_safe_reference(self.contract_ref, maximum=128):
            raise ValueError("result_contract_reference_invalid")
        _text(self.operation_id, maximum=128)
        if len(canonical_json_bytes(self.value)) > 4 * 1024 * 1024:
            raise ValueError("result_payload_capacity_exceeded")


OBSERVATION_TEXT_MAX_CHARS: Final = 64000


@dataclass(frozen=True, slots=True, kw_only=True)
class TaskObservation:
    """工具事实及原来源依赖；text/data 是不受信资料，不能提升为系统指令。"""

    tool_ref: str
    status: Literal["success", "unavailable", "rejected", "needs_input"]
    text: str
    citations: tuple[SourceCitation, ...] = ()
    data: dict[str, JsonValue] = field(default_factory=dict)
    limitations: tuple[str, ...] = ()
    source_bindings: tuple[TaskSourceBinding, ...] = ()
    source_refs: tuple[str, ...] = ()
    observation_ref: str | None = None
    reading_coverage: tuple[ReadingCoverage, ...] = ()
    calculations: tuple[CalculationRecord, ...] = ()
    artifacts: tuple[DisplayArtifact, ...] = ()
    required_disclosures: tuple[str, ...] = ()
    view: ObservationView | None = None
    reread_of: str | None = None
    result_payload: ResultPayload | None = None
    # 由能力所有者对当前授权和依赖事实求摘要；不进入模型输入，也不证明已获授权。
    unavailable_identity: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        """单次观察不能为同一引用号登记两个来源，失败观察也有固定状态。"""
        _text(self.tool_ref, maximum=128)
        _text(self.text, maximum=OBSERVATION_TEXT_MAX_CHARS, empty=True)
        if self.status not in {"success", "unavailable", "rejected", "needs_input"}:
            raise ValueError("工具观察状态非法")
        if self.unavailable_identity is not None and (
            self.status != "unavailable" or not isinstance(self.unavailable_identity, str)
            or re.fullmatch(r"[0-9a-f]{64}", self.unavailable_identity) is None
        ):
            raise ValueError("工具不可用身份不符合合同")
        if len({item.citation_id for item in self.citations}) != len(self.citations):
            raise ValueError("观察中的来源引用号重复")
        if type(self.source_bindings) is not tuple or any(
            type(item)
            not in {
                EvidenceSourceBinding,
                CatalogSourceBinding,
                DocumentSourceBinding,
                PluginResultSourceBinding,
                AttachmentSourceBinding,
            }
            for item in self.source_bindings
        ):
            raise ValueError("观察来源绑定不符合闭集合同")
        if self.observation_ref is not None:
            _text(self.observation_ref, maximum=256)
        if self.reread_of is not None:
            _text(self.reread_of, maximum=256)
            if self.view is not None or self.result_payload is not None:
                raise ValueError("原观察回读收据不能同时冒充模型内容页")
        for disclosure in self.required_disclosures:
            _text(disclosure, maximum=2000)
        if len({item.calculation_ref for item in self.calculations}) != len(self.calculations):
            raise ValueError("观察计算记录重复")


@dataclass(frozen=True, slots=True, kw_only=True)
class TaskCallTool:
    """请求实际注册的能力；工具参数只有经服务端 schema 校验后才会执行。"""

    tool_ref: str
    arguments: dict[str, JsonValue] = field(default_factory=dict)
    action: Literal["call_tool"] = "call_tool"

    def __post_init__(self) -> None:
        """拒绝伪造动作种类或非对象参数。"""
        _text(self.tool_ref, maximum=128)
        if self.action != "call_tool" or not isinstance(self.arguments, dict):
            raise ValueError("工具动作不符合合同")


TASK_QUESTION_MAX_LENGTH: Final[int] = 4000
TASK_QUESTION_MAX_OPTIONS: Final[int] = 6
TASK_QUESTION_OPTION_ID_MAX_LENGTH: Final[int] = 64
TASK_QUESTION_OPTION_ID_PATTERN: Final[re.Pattern[str]] = re.compile(
    rf"^[A-Za-z0-9][A-Za-z0-9_-]{{0,{TASK_QUESTION_OPTION_ID_MAX_LENGTH - 1}}}(?![\s\S])"
)
TASK_QUESTION_OPTION_LABEL_MAX_LENGTH: Final[int] = 120
TASK_QUESTION_OPTION_DESCRIPTION_MAX_LENGTH: Final[int] = 400
_OPTION_SUPPLEMENT: Final = "\n\n补充说明："


def validate_question_option_id(value: str) -> str:
    """核对问题内选项身份的字符、容量及公开引用安全，返回未改写的原值。"""
    if not isinstance(value, str) or re.fullmatch(TASK_QUESTION_OPTION_ID_PATTERN, value) is None:
        raise ValueError("补答选项身份无效")
    return validate_safe_reference_text(value, "option_id")


@dataclass(frozen=True, slots=True, kw_only=True)
class TaskQuestionOption:
    """一个问题内稳定的建议选项；标签是用户确认后提交的可读答案。"""

    option_id: str = field(metadata={
        "min_length": 1, "max_length": TASK_QUESTION_OPTION_ID_MAX_LENGTH,
        "pattern": TASK_QUESTION_OPTION_ID_PATTERN,
    })
    label: str = field(metadata={"min_length": 1, "max_length": TASK_QUESTION_OPTION_LABEL_MAX_LENGTH})
    description: str | None = field(default=None, metadata={
        "min_length": 1, "max_length": TASK_QUESTION_OPTION_DESCRIPTION_MAX_LENGTH,
    })

    def __post_init__(self) -> None:
        """限制身份与显示文本，选项不能携带任意嵌套输入。"""
        validate_question_option_id(self.option_id)
        _text(self.label, maximum=TASK_QUESTION_OPTION_LABEL_MAX_LENGTH)
        if self.description is not None:
            _text(self.description, maximum=TASK_QUESTION_OPTION_DESCRIPTION_MAX_LENGTH)


def validate_question_answer(
    options: tuple[TaskQuestionOption, ...], selected_option_id: str | None, answer: str,
) -> None:
    """完整回答有界，选择身份必须属于原问题；自由文字不取消选择。"""
    _text(answer, maximum=16000)
    if selected_option_id is not None and not any(
        option.option_id == selected_option_id for option in options
    ):
        raise ValueError("补答选项与原问题或答案不一致")


def question_answer_text(options: tuple[TaskQuestionOption, ...], selected_option_id: str | None, text: str) -> str:
    """从原选项生成唯一展示正文；调用者提交的标签不能覆盖原问题。"""
    if selected_option_id is None:
        answer = text
    else:
        option = next((item for item in options if item.option_id == selected_option_id), None)
        if option is None:
            raise ValueError("补答选项不属于原问题")
        answer = option.label + (_OPTION_SUPPLEMENT + text if text.strip() else "")
    validate_question_answer(options, selected_option_id, answer)
    return answer


@dataclass(frozen=True, slots=True, kw_only=True)
class TaskAskUser:
    """提出补充问题；根任务暂停等待显式补答，阅读子任务将问题作为观察交给协调者。"""

    question: str = field(metadata={"min_length": 1, "max_length": TASK_QUESTION_MAX_LENGTH})
    options: tuple[TaskQuestionOption, ...] = field(default=(), metadata={"max_length": TASK_QUESTION_MAX_OPTIONS})
    action: Literal["ask_user"] = "ask_user"

    def __post_init__(self) -> None:
        """澄清必须是有限非空问题，不能伪装其他动作。"""
        _text(self.question, maximum=TASK_QUESTION_MAX_LENGTH)
        if (not isinstance(self.options, tuple) or len(self.options) > TASK_QUESTION_MAX_OPTIONS
                or any(not isinstance(option, TaskQuestionOption) for option in self.options)
                or len({option.option_id for option in self.options}) != len(self.options)):
            raise ValueError("补答选项数量、类型或身份不符合合同")
        if self.action != "ask_user":
            raise ValueError("澄清动作不符合合同")


@dataclass(frozen=True, slots=True, kw_only=True)
class TaskDirectQuote:
    """声明正文直接引文；与正文及原来源逐字核对，仅 U+00A0 与 U+0020 空格一对一等价。"""

    citation_id: str
    text: str

    def __post_init__(self) -> None:
        """引文长度不超过原来源片段合同，空文本不能充当校验通过。"""
        _text(self.citation_id, maximum=256)
        _text(self.text, maximum=CITATION_QUOTE_MAX_CHARS)


@dataclass(frozen=True, slots=True, kw_only=True)
class TaskCalculation:
    """正文采用的派生数值声明；引用一次真实计算工具记录，不生成新的事实身份。"""

    calculation_ref: str
    value: str
    unit: str = ""

    def __post_init__(self) -> None:
        """限定有界有限十进制与单位，避免任意表达式或非有限数进入结果声明。"""
        _text(self.calculation_ref, maximum=256)
        _text(self.value, maximum=128)
        _text(self.unit, maximum=256, empty=True)
        try:
            number = Decimal(self.value)
        except DecimalException:
            raise ValueError("计算声明不是十进制数值") from None
        if not number.is_finite() or abs(number.adjusted()) > 100:
            raise ValueError("计算声明超出有限十进制边界")


@dataclass(frozen=True, slots=True, kw_only=True)
class AnswerCheck:
    """用户所问的一项及其逐字引文序号。空序列表示该项缺少依据。"""

    name: str
    quotes: tuple[int, ...]

    def __post_init__(self) -> None:
        _text(self.name, maximum=256)
        if len(self.quotes) > 32 or len(set(self.quotes)) != len(self.quotes) or any(
            type(index) is not int or not 0 <= index < 32 for index in self.quotes
        ):
            raise ValueError("核查项的引文序号不符合范围")


@dataclass(frozen=True, slots=True, kw_only=True)
class TaskAnswerEvidence:
    """先冻结原来源、引文和计算依据；不携带待生成的正文。"""

    citation_ids: tuple[str, ...] = ()
    limitations: tuple[str, ...] = ()
    direct_quotes: tuple[TaskDirectQuote, ...] = ()
    calculations: tuple[TaskCalculation, ...] = ()
    checks: tuple[AnswerCheck, ...] = ()
    follow_up: str | None = field(default=None, metadata={
        "description": "已能交付阶段成果、仍需用户决定时，填写一个具体问题。其余情况省略。",
    })

    def __post_init__(self) -> None:
        """限制依据清单容量；来源去重与引用编号由统一答案校验负责。"""
        if self.follow_up is not None:
            _text(self.follow_up, maximum=TASK_QUESTION_MAX_LENGTH)
        for reference in self.citation_ids:
            _text(reference, maximum=256)
        for limitation in self.limitations:
            _text(limitation, maximum=64000)
        if (len(self.citation_ids) > ANSWER_CITATIONS_MAX
                or len(self.limitations) > 32 or len(self.direct_quotes) > ANSWER_DIRECT_QUOTES_MAX
                or len(self.calculations) > 32):
            raise ValueError("最终事实声明超过容量")
        if len(self.checks) > ANSWER_CHECKS_MAX or len({check.name for check in self.checks}) != len(self.checks):
            raise ValueError("核查事项重复或超过容量")


@dataclass(frozen=True, slots=True, kw_only=True)
class TaskAnswerDeclaration(TaskAnswerEvidence):
    """冻结交付依据、文档结构与用户可见的限制，供同一轮次恢复核验。"""

    document: DocumentPlan | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class TaskFinish(TaskAnswerDeclaration):
    """应用将生成正文与原依据组合后执行完整校验，不作为模型工具参数。"""

    answer: str
    action: Literal["finish"] = "finish"

    def __post_init__(self) -> None:
        """正文及依据独立核容量，只有全文校验后才能转为正式结果。"""
        TaskAnswerDeclaration.__post_init__(self)
        _text(self.answer, maximum=PUBLIC_ANSWER_TEXT_MAX_CHARS)
        if self.action != "finish":
            raise ValueError("最终动作不符合合同")


@dataclass(frozen=True, slots=True, kw_only=True)
class TaskValidationIssue:
    """服务端生成的有界字段问题；不携带来源正文、运行身份或提供方内容。"""

    code: str
    field: str
    message: str
    index: int | None = None
    rule_id: str | None = None
    match_count: int | None = None
    # 私有断言或来源身份与完整风险计数映射只参与拒绝比较，不进入模型反馈和公开历史。
    source_identity: str | None = None
    # 正数表示完整数量，-1 表示存在风险但无法证明跨视图的完整数量。
    risk_counts: dict[str, int] | None = None
    # 当前源稿中的行号供宿主修订文档；历史断言身份与排版无关。
    line_number: int | None = None

    def __post_init__(self) -> None:
        """问题只定位有界字段，避免诊断成为第二份任意正文存储。"""
        _text(self.message, maximum=512)
        _text(self.code, maximum=80)
        _text(self.field, maximum=128)
        identifier = r"[a-z][a-z0-9_]*"
        if not re.fullmatch(identifier, self.code) or not re.fullmatch(rf"{identifier}(?:\.{identifier})*", self.field):
            raise ValueError("任务校验问题类型或字段非法")
        if self.index is not None and (type(self.index) is not int or not 0 <= self.index <= 64000):
            raise ValueError("任务校验字段序号非法")
        if self.line_number is not None and (type(self.line_number) is not int or self.line_number < 1):
            raise ValueError("任务校验行号非法")
        if self.rule_id is not None and (not isinstance(self.rule_id, str)
                                        or re.fullmatch(r"[a-z_]{1,80}", self.rule_id) is None):
            raise ValueError("任务校验规则身份非法")
        if self.match_count is not None and (type(self.match_count) is not int or self.match_count < 1):
            raise ValueError("任务校验规则命中数量非法")
        if self.risk_counts is not None and (not isinstance(self.risk_counts, dict) or any(
                not isinstance(rule, str) or re.fullmatch(r"[a-z_]{1,80}", rule) is None
                or type(count) is not int or (count != -1 and count < 1)
                for rule, count in self.risk_counts.items())):
            raise ValueError("任务校验风险计数非法")
        if self.source_identity is not None and (not isinstance(self.source_identity, str)
                                                 or re.fullmatch(r"[a-f0-9]{64}", self.source_identity) is None):
            raise ValueError("任务校验来源身份非法")


TaskDeliveryGap = Literal["evidence_incomplete", "visual_incomplete"]
TASK_DELIVERY_GAPS: Final[frozenset[str]] = frozenset(get_args(TaskDeliveryGap))


@dataclass(frozen=True, slots=True, kw_only=True)
class TaskAnswer:
    """经核验的轮次输出及交付所依赖的证据。"""

    outputs: tuple[TaskOutput, ...]
    citations: tuple[SourceCitation, ...] = ()
    limitations: tuple[str, ...] = ()
    direct_quotes: tuple[TaskDirectQuote, ...] = ()
    calculations: tuple[TaskCalculation, ...] = ()
    cards: tuple[dict[str, JsonValue], ...] = ()
    # 只从已核的回执和实际缺项推导，不属于模型的交付声明。
    partial_reason: TaskDeliveryGap | None = None

    def __post_init__(self) -> None:
        if self.partial_reason is not None and self.partial_reason not in TASK_DELIVERY_GAPS:
            raise ValueError("任务交付缺口无效")
        validate_outputs(self.outputs)
        validate_output_evidence(self.outputs, {c.citation_id for c in self.citations}, len(self.limitations))

    @property
    def text(self) -> str:
        """将本轮输出投影为证据校验、历史上下文和会话正文。"""
        return output_text(self.outputs)


@dataclass(frozen=True, slots=True, kw_only=True)
class TaskQuestionResponse:
    """原问题已受理回答的只读投影；不改变原执行轮的等待结果。"""

    answer: str = field(metadata={"min_length": 1, "max_length": 16000})
    accepted_round_number: int = field(metadata={"ge": 1})
    answered_at: datetime
    selected_option_id: str | None = None
    user_message_id: str | None = None

    def __post_init__(self) -> None:
        """回答内容、关联轮次和时间来自同次成功受理记录。"""
        _text(self.answer, maximum=16000)
        if type(self.accepted_round_number) is not int or self.accepted_round_number < 1:
            raise ValueError("补答受理轮次必须为正整数")
        if (not isinstance(self.answered_at, datetime)
                or self.answered_at.utcoffset() != UTC.utcoffset(self.answered_at)):
            raise ValueError("补答受理时间必须为明确 UTC 时间")
        if self.selected_option_id is not None:
            validate_question_option_id(self.selected_option_id)
        if self.user_message_id is not None:
            _text(self.user_message_id, maximum=128)


@dataclass(frozen=True, slots=True, kw_only=True)
class TaskUserInput:
    """已受理的用户输入绑定原轮次；回应追问时另外保存问题身份。"""

    round_number: int
    question_step_ref: str | None
    question: str | None
    answer: str
    selected_option_id: str | None = None

    def confirmation_note(self) -> str:
        """仅供单行标签的系统确认使用，按受理格式取回用户另填的完整说明。"""
        return self.answer.partition(_OPTION_SUPPLEMENT)[2] if self.selected_option_id else ""

    def __post_init__(self) -> None:
        """问题与补答均有界，轮次不能来自未受理的执行。"""
        if type(self.round_number) is not int or self.round_number < 1:
            raise ValueError("补答轮次必须为正整数")
        if self.question_step_ref is None:
            if self.question is not None or self.selected_option_id is not None:
                raise ValueError("主动补充不能携带问题或选项")
        else:
            if self.question is None:
                raise ValueError("补答缺少原问题")
            _text(self.question_step_ref, maximum=128)
            _text(self.question, maximum=TASK_QUESTION_MAX_LENGTH)
        _text(self.answer, maximum=16000)
        if self.selected_option_id is not None:
            validate_question_option_id(self.selected_option_id)
