"""对明确常数或观察中的数值事实执行十进制运算；不解释代码、不调用 eval。"""

from __future__ import annotations

from decimal import ROUND_HALF_EVEN, Decimal, DecimalException
from fractions import Fraction
from functools import cache
from typing import TYPE_CHECKING, Literal

from pydantic import Field, JsonValue, model_validator

from agent_contracts.runtime.tool_catalog import ToolOperation, ToolSpec, define_tool
from agent_contracts.tasks.models import CalculationRecord, SourceCitation, TaskObservation
from agent_contracts.tasks.sources import TaskSourceBinding, unique_task_source_bindings
from app.application.tasks.models import TaskModel

if TYPE_CHECKING:
    from app.application.tasks.ports import TaskToolContext

_AMOUNT_UNIT_SCALES = {"元": Decimal(1), "万元": Decimal(10000), "亿元": Decimal(100000000)}


class _InvalidCalculation(ValueError):
    """可公开的确定性校验原因；不包含请求原文或底层异常。"""


class CalculationUnitSource(TaskModel):
    """模型解释的单位及原文依据；机械核验出处和原句，不猜业务单位。"""

    unit: str = Field(min_length=1, max_length=48)
    citation_id: str = Field(min_length=1, max_length=256)
    quote: str = Field(min_length=1, max_length=512)


class CalculationOperand(TaskModel):
    """每个操作数只选一个数值来源。"""

    fact_ref: str | None = Field(default=None, description=
        "采用已读工具结果 data.numeric_facts 中的 fact_ref 原值；观察、调用或引用号不是数值事实号。")
    calculation_ref: str | None = Field(default=None, max_length=256, description=
        "采用已经成功执行的 calculator 返回的 calculation_ref 原值。")
    constant: str | None = Field(default=None, max_length=64, description=
        "用户题面中的无量纲数字，填写十进制字符串。不能把资料数值或计算结果抄成常数。")
    unit_source: CalculationUnitSource | None = Field(default=None, description=
        "仅当原数值事实的单位缺失或为 unspecified 时提供。quote 须逐字来自原引用且包含单位。已有单位时省略。")

    @model_validator(mode="after")
    def one_source(self) -> CalculationOperand:
        """事实身份与自由常数不能混用，以免伪造原资料数值。"""
        if sum(value is not None for value in (self.fact_ref, self.calculation_ref, self.constant)) != 1:
            raise ValueError("运算数须提供唯一事实引用、实际计算引用或明确常数")
        if self.fact_ref is None and self.unit_source is not None:
            raise ValueError("计算记录的单位不允许覆盖，明确常数为无量纲值")
        return self


class CalculationRequest(TaskModel):
    """受限算术请求；精度和运算种类均有边界。"""

    operation: Literal["add", "subtract", "multiply", "divide", "min", "max", "convert_amount_unit"]
    operands: list[CalculationOperand] = Field(min_length=1, max_length=16)
    decimal_places: int = Field(default=6, ge=0, le=12)
    target_unit: Literal["元", "万元", "亿元"] | None = Field(default=None, description=
        "仅 convert_amount_unit 可指定同币种目标单位。单操作数显式换算，不支持汇率换算。")

    @model_validator(mode="after")
    def operation_arguments(self) -> CalculationRequest:
        """金额单位换算为单操作数；其他运算不能携带改写结果单位的参数。"""
        if self.operation == "convert_amount_unit":
            if len(self.operands) != 1 or self.target_unit is None:
                raise ValueError("显式金额单位换算须提供一个原操作数和目标单位")
        elif len(self.operands) < 2 or self.target_unit is not None:
            raise ValueError("算术运算至少需要两个操作数且不能指定目标单位")
        return self


def _number(text: str) -> Decimal:
    """接受有界有限十进制，拒绝无穷、NaN 和过大指数。"""
    value = Decimal(text)
    if not value.is_finite() or len(value.as_tuple().digits) > 64 or abs(value.adjusted()) > 100:
        raise _InvalidCalculation("运算数超出有限十进制边界")
    return value


@cache
def calculator_tool_spec() -> ToolSpec:
    """直接从校验模型生成能力 schema，避免描述与实际接受参数漂移。"""
    schema = CalculationRequest.model_json_schema()
    return define_tool(
        tool_ref="calculator.compute",
        description='单步十进制计算。普通算式至少填两个操作数。如 8×5 用 '
        '{"operation":"multiply","operands":[{"constant":"8"},{"constant":"5"}]}。'
        "混合运算按顺序分步调用。资料数值和已算结果必须引用真实记录，不隐式换算单位。",
        parameters=schema,
        owner=__name__,
        category="local",
        selector="operation",
        operations=tuple(
            ToolOperation(name, effect="pure", recovery="safe_retry", execution="inline")
            for name in schema["properties"]["operation"]["enum"]
        ),
    )


def deferred_calculator_parameters(observations: tuple[TaskObservation, ...]) -> frozenset[tuple[str, str]]:
    """没有事实或成功记录时，不向模型提供相应引用槽位。执行仍按原观察逐项核验。"""
    fields: list[str] = []
    if not any(observation.data.get("numeric_facts") for observation in observations):
        fields.extend(("fact_ref", "unit_source"))
    if not any(observation.status == "success" and observation.calculations for observation in observations):
        fields.append("calculation_ref")
    return frozenset((CalculatorTool.tool_ref, f"{CalculationOperand.__name__}/{name}") for name in fields)


class CalculatorTool:
    """只读算术能力；原事实的引用与权限依赖随派生结果一起传递。"""

    tool_ref = "calculator.compute"

    @property
    def definition(self) -> ToolSpec:
        """读取所属领域的唯一不可变定义，参数校验与目录导出共用它。"""
        return calculator_tool_spec()

    async def execute(self, arguments: dict[str, JsonValue], context: TaskToolContext) -> TaskObservation:
        """原事实值只从实际观察读取；常数单列记录，不伪装成原资料数字。"""
        try:
            request = CalculationRequest.model_validate(arguments)
            values: list[Decimal] = []
            units: list[str] = []
            sources: dict[str, SourceCitation] = {}
            bindings: list[TaskSourceBinding] = []
            inputs: list[JsonValue] = []
            for operand in request.operands:
                if operand.constant is not None:
                    values.append(_number(operand.constant))
                    units.append("")
                    inputs.append({"constant": operand.constant})
                    continue
                if operand.calculation_ref is not None:
                    calculations = [(record, observation) for observation in context.observations
                                    if observation.status == "success" for record in observation.calculations
                                    if record.calculation_ref == operand.calculation_ref]
                    if not calculations or any(record != calculations[0][0] for record, _ in calculations):
                        raise _InvalidCalculation("没有唯一的实际成功计算记录")
                    record, previous = calculations[0]
                    previous_value, previous_unit = record.value, record.unit
                    # 已验证计算记录遵循输出合同，不重新套用模型输入的 64 位限制。
                    values.append(Decimal(previous_value))
                    units.append(previous_unit)
                    sources.update((item.citation_id, item) for item in previous.citations)
                    bindings.extend(previous.source_bindings)
                    inputs.append({"calculation_ref": operand.calculation_ref,
                                   "value": previous_value, "unit": previous_unit})
                    continue
                matches: list[tuple[dict[str, JsonValue], TaskObservation]] = []
                for observation in context.observations:
                    facts = observation.data.get("numeric_facts")
                    if isinstance(facts, list):
                        matches.extend((fact, observation) for fact in facts
                                       if isinstance(fact, dict) and fact.get("fact_ref") == operand.fact_ref)
                if not matches or any(fact != matches[0][0] for fact, _ in matches):
                    raise _InvalidCalculation("原观察没有唯一的数值事实，请读取 numeric_facts 并采用原 fact_ref")
                fact, observation = matches[0]
                value, unit, citation_id = fact.get("value"), fact.get("unit", ""), fact.get("citation_id")
                if not isinstance(value, str) or not isinstance(unit, str) or not isinstance(citation_id, str):
                    raise _InvalidCalculation("原观察数值事实不完整")
                citation = next((item for item in observation.citations if item.citation_id == citation_id), None)
                if citation is None or citation.requires_context:
                    raise _InvalidCalculation("数值事实缺少原来源")
                for _, origin in matches:
                    if tuple(item for item in origin.citations if item.citation_id == citation_id) != (citation,):
                        raise _InvalidCalculation("同一数值事实的原来源不一致")
                    bindings.extend(origin.source_bindings)
                unit_basis: dict[str, JsonValue] = {}
                if fact.get("unit_status") == "unspecified" or not unit:
                    declared = operand.unit_source
                    if declared is None:
                        raise _InvalidCalculation("资料数值单位未知，需要通过 unit_source 提供原文单位依据")
                    unit_matches = [(item, origin) for origin in context.observations for item in origin.citations
                                    if item.citation_id == declared.citation_id]
                    if not unit_matches or any(item != unit_matches[0][0] for item, _ in unit_matches):
                        raise _InvalidCalculation("单位依据缺失或同引用出现真实冲突")
                    unit_citation, unit_observation = unit_matches[0]
                    if (unit_citation.requires_context or not unit_citation.quote
                            or declared.quote not in unit_citation.quote
                            or unit_citation.source_ref != citation.source_ref
                            or unit_citation.source_version_ref != citation.source_version_ref):
                        raise _InvalidCalculation("单位依据须来自同一原资料版本并逐字可核")
                    if declared.unit not in declared.quote:
                        raise _InvalidCalculation("unit_source.unit 未逐字出现在 quote 中；请声明原数值单位，"
                                                  "不能用运算后结论的单位代替。保留 fact_ref 并修正单位依据")
                    unit = declared.unit
                    sources[declared.citation_id] = unit_citation
                    bindings.extend(unit_observation.source_bindings)
                    unit_basis = {"unit_source": declared.model_dump(mode="json"),
                                  "unit_status": "source_declared"}
                elif operand.unit_source is not None:
                    raise _InvalidCalculation("原数值事实已给出单位，不能用 unit_source 覆盖")
                values.append(_number(value))
                units.append(unit)
                sources[citation_id] = citation
                inputs.append({"fact_ref": operand.fact_ref, "value": value, "unit": unit, **unit_basis})
            conversion: dict[str, JsonValue] = {}
            if request.operation == "convert_amount_unit":
                target = request.target_unit
                if target is None or units[0] not in _AMOUNT_UNIT_SCALES or target not in _AMOUNT_UNIT_SCALES:
                    raise _InvalidCalculation("金额单位换算仅支持同币种元、万元、亿元")
                factor = Decimal((0, (1,), _AMOUNT_UNIT_SCALES[units[0]].adjusted()
                                          - _AMOUNT_UNIT_SCALES[target].adjusted()))
                result = Fraction(values[0]) * Fraction(factor)
                unit = target
                conversion = {"conversion": {"from_unit": units[0], "to_unit": unit,
                                              "factor": format(factor, "f")}}
            else:
                result, unit = _calculate(request.operation, values, units)
            rendered = _quantized_decimal(result, request.decimal_places)
            # 精确运算只在最终输出舍入一次，再由 CalculationRecord 核量级及输出容量。
            return TaskObservation(
                tool_ref=self.tool_ref, status="success", text=f"计算结果：{rendered}{unit}",
                citations=tuple(sources.values()), source_bindings=unique_task_source_bindings(tuple(bindings)),
                calculations=(CalculationRecord(calculation_ref=context.step_ref, value=rendered, unit=unit,
                                                 citation_ids=tuple(sources)),),
                data={"calculation_ref": context.step_ref, "operation": request.operation,
                      "operands": inputs, "result": rendered,
                      "unit": unit, "decimal_places": request.decimal_places, "rounding": ROUND_HALF_EVEN,
                      **conversion},
            )
        except _InvalidCalculation as error:
            return TaskObservation(tool_ref=self.tool_ref, status="rejected",
                                   text=f"计算请求未通过，{error}。用户题面中的无量纲常数使用 constant 字符串。"
                                        "资料数值不能改用 constant 绕过校验。没有计算结果时不得声称已完成计算。")
        except (ValueError, DecimalException, ZeroDivisionError):
            return TaskObservation(tool_ref=self.tool_ref, status="rejected",
                                   text="计算请求的数字、来源、单位或运算不成立；资料单位未知时需要逐字可核的"
                                        "unit_source，同一版本的原句须包含该单位；不隐式换算不同单位。")


def _calculate(operation: str, values: list[Decimal], units: list[str]) -> tuple[Fraction, str]:
    """把有界有限十进制转为精确有理数，避免中间舍入改变最终中点方向；不隐式换算单位。"""
    numbers = [Fraction(value) for value in values]
    if operation in {"add", "subtract", "min", "max"}:
        if len(set(units)) != 1:
            raise _InvalidCalculation("加减或极值运算要求相同单位")
        if operation == "add":
            value = sum(numbers, Fraction(0))
        elif operation == "subtract":
            value = numbers[0] - sum(numbers[1:], Fraction(0))
        else:
            value = min(numbers) if operation == "min" else max(numbers)
        return value, units[0]
    value = numbers[0]
    if operation == "multiply":
        for factor in numbers[1:]:
            value *= factor
        return value, "·".join(unit for unit in units if unit)
    if len(numbers) != 2:
        raise _InvalidCalculation("除法恰好需要两个运算数")
    value /= numbers[1]
    unit = "" if units[0] == units[1] else units[0] + ("/" + units[1] if units[1] else "")
    return value, unit


def _quantized_decimal(value: Fraction, places: int) -> str:
    """用精确整数商和余数执行一次 ROUND_HALF_EVEN，输出请求的小数位并保留负数舍入符号。"""
    quotient, remainder = divmod(abs(value.numerator) * 10 ** places, value.denominator)
    if 2 * remainder > value.denominator or (2 * remainder == value.denominator and quotient % 2):
        quotient += 1
    digits = str(quotient).zfill(places + 1)
    rendered = digits[:-places] + "." + digits[-places:] if places else digits
    return ("-" if value < 0 else "") + rendered
