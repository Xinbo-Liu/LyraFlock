"""验证数值来源、单位和有限十进制边界，不把模型常数冒充原文事实。"""

import asyncio
import json
from dataclasses import replace

import pytest
from pydantic import JsonValue

from agent_contracts.tasks.models import SourceCitation, TaskFinish, TaskObservation
from agent_runtime.context import ModelRequestContext, project_model_request
from agent_runtime.native_model import MessageRole, ModelMessage
from agent_runtime.state import RuntimeJob
from app.application.tasks.answer_validation import validate_task_answer
from app.application.tasks.calculator import CalculatorTool, deferred_calculator_parameters
from app.application.tasks.ports import TaskToolContext
from tests.unit.tasks.support import OWNER, Clock, source_binding


def calculation_context() -> TaskToolContext:
    """提供一条真实来源数字，结果必须保留该来源。"""
    citation = SourceCitation(citation_id="C1", source_ref="s", source_version_ref="v", locator="表 1")
    observation = TaskObservation(tool_ref="knowledge.read", status="success", text="金额为 0.1 元。",
        citations=(citation,), data={"numeric_facts": [{"fact_ref": "amount", "value": "0.1",
                                                       "unit": "元", "citation_id": "C1"}]},
        source_bindings=(source_binding("s"),))
    return TaskToolContext(task_ref="task", step_ref="step", owner=OWNER, source_scope=(),
                            deadline_at=Clock()(),
                            observations=(observation,))


def test_decimal_calculation_keeps_source_and_does_not_evaluate_code() -> None:
    """十进制结果保留原数值来源，任意代码文本不能进入计算。"""
    async def scenario() -> None:
        tool = CalculatorTool()
        result = await tool.execute({"operation": "multiply", "operands": [{"fact_ref": "amount"},
                                     {"constant": "3"}], "decimal_places": 2}, calculation_context())
        assert result.status == "success" and result.data["result"] == "0.30"
        assert result.citations[0].citation_id == "C1" and result.source_bindings
        rejected = await tool.execute({"operation": "add", "operands": [{"constant": "__import__('os')"},
                                       {"constant": "1"}]}, calculation_context())
        assert rejected.status == "rejected"
    asyncio.run(scenario())


def test_unknown_numeric_fact_and_unit_mismatch_are_rejected() -> None:
    """未知事实、单位不兼容及非有限数字均形成明确拒绝观察。"""
    async def scenario() -> None:
        tool = CalculatorTool()
        cases: tuple[list[JsonValue], ...] = (
            [{"fact_ref": "missing"}, {"constant": "1"}],
            [{"fact_ref": "amount"}, {"constant": "1"}],
            [{"constant": "Infinity"}, {"constant": "1"}],
        )
        for operands in cases:
            result = await tool.execute({"operation": "add", "operands": operands}, calculation_context())
            assert result.status == "rejected"
    asyncio.run(scenario())


def test_repeated_numeric_fact_preserves_calculation_but_conflicting_fact_is_rejected() -> None:
    """独立阅读观察中的一致事实可以计算；同标识异值仍然拒绝采用。"""
    async def scenario() -> None:
        context = calculation_context()
        original = replace(context.observations[0], observation_ref="first_read_step")
        repeated_read = replace(original, observation_ref="second_read_step")
        arguments: dict[str, JsonValue] = {"operation": "multiply", "decimal_places": 2,
                                          "operands": [{"fact_ref": "amount"}, {"constant": "3"}]}
        result = await CalculatorTool().execute(arguments, replace(context, observations=(original, repeated_read)))
        assert result.status == "success" and result.calculations[0].value == "0.30"
        changed = replace(repeated_read, data={"numeric_facts": [
            {"fact_ref": "amount", "value": "0.2", "unit": "元", "citation_id": "C1"}]})
        rejected = await CalculatorTool().execute(arguments, replace(context, observations=(original, changed)))
        assert rejected.status == "rejected" and not rejected.calculations
    asyncio.run(scenario())


def unknown_units_context(*, second_unit: str = "元") -> TaskToolContext:
    """沿实际知识观察的未知单位形状，保留原句和引用，不能默认为无量纲。"""
    observations = tuple(TaskObservation(tool_ref="knowledge.read", status="success", text=text,
        citations=(SourceCitation(citation_id=ref, source_ref="s", source_version_ref="v",
                                  locator="表格原行", quote=text),),
        data={"numeric_facts": [{"fact_ref": ref, "value": value, "unit": "",
                                 "unit_status": "unspecified", "citation_id": ref,
                                 "source_context": text}]}, source_bindings=(source_binding("s"),))
        for ref, value, text in (("C1", "2", "甲为2万元"), ("C2", "3", f"乙为3{second_unit}")))
    return replace(calculation_context(), observations=observations)


def test_unknown_units_do_not_make_incompatible_source_values_additive() -> None:
    """真实问题形态的2万元与3元既不能未知相加，也不能用显式不同单位相加。"""
    async def scenario() -> None:
        tool, context = CalculatorTool(), unknown_units_context()
        unknown = await tool.execute({"operation": "add", "operands": [
            {"fact_ref": "C1"}, {"fact_ref": "C2"}]}, context)
        assert unknown.status == "rejected" and "unit_source" in unknown.text
        incompatible = await tool.execute({"operation": "add", "operands": [
            {"fact_ref": "C1", "unit_source": {"unit": "万元", "citation_id": "C1", "quote": "甲为2万元"}},
            {"fact_ref": "C2", "unit_source": {"unit": "元", "citation_id": "C2", "quote": "乙为3元"}}]}, context)
        assert incompatible.status == "rejected" and "result" not in incompatible.data
    asyncio.run(scenario())


def test_source_unit_basis_is_recorded_without_guessing_or_changing_original_value() -> None:
    """模型解释单位但原值和单位原句机械可核，派生记录包含解释来源和权限依赖。"""
    async def scenario() -> None:
        result = await CalculatorTool().execute({"operation": "multiply", "decimal_places": 2, "operands": [
            {"fact_ref": "C1", "unit_source": {"unit": "万元", "citation_id": "C1", "quote": "甲为2万元"}},
            {"constant": "3"}]}, unknown_units_context())
        assert result.status == "success" and result.data["result"] == "6.00" and result.data["unit"] == "万元"
        assert result.data["operands"] == [{"fact_ref": "C1", "value": "2", "unit": "万元",
            "unit_source": {"unit": "万元", "citation_id": "C1", "quote": "甲为2万元"},
            "unit_status": "source_declared"}, {"constant": "3"}]
        assert result.citations[0].quote == "甲为2万元" and result.source_bindings
    asyncio.run(scenario())


def test_source_unit_rejection_guides_repair_without_losing_numeric_identity() -> None:
    """比率原值与差额解释不能混为同一单位；修正原请求后仍保留原事实和权限依赖。"""
    async def scenario() -> None:
        quote = "二级资金投入为2%-4%，五级为8%-10%。"
        citation = SourceCitation(citation_id="C1", source_ref="s", source_version_ref="v",
                                  locator="表格原行", quote=quote)
        observation = TaskObservation(tool_ref="knowledge.read", status="success", text=quote,
            citations=(citation,), source_bindings=(source_binding("s"),),
            data={"numeric_facts": [{"fact_ref": ref, "value": value, "unit": "",
                "unit_status": "unspecified", "citation_id": "C1"} for ref, value in (("lower", "2"), ("upper", "8"))]})
        context = replace(calculation_context(), observations=(observation,))
        tool = CalculatorTool()
        operands: list[JsonValue] = [{"fact_ref": ref,
            "unit_source": {"unit": "百分点", "citation_id": "C1", "quote": quote}} for ref in ("upper", "lower")]
        rejected = await tool.execute({"operation": "subtract", "operands": operands}, context)
        assert rejected.status == "rejected" and not rejected.calculations
        assert "unit_source.unit 未逐字出现在 quote" in rejected.text and "保留 fact_ref" in rejected.text
        corrected: list[JsonValue] = [
            {"fact_ref": ref, "unit_source": {"unit": "%", "citation_id": "C1", "quote": quote}}
            for ref in ("upper", "lower")]
        result = await tool.execute({"operation": "subtract", "operands": corrected}, context)
        assert result.status == "success" and result.calculations[0].value == "6.000000"
        assert result.calculations[0].unit == "%" and result.calculations[0].citation_ids == ("C1",)
        result_operands = result.data["operands"]
        assert isinstance(result_operands, list)
        assert result.source_bindings and all(isinstance(item, dict) and "fact_ref" in item for item in result_operands)
    asyncio.run(scenario())


@pytest.mark.parametrize("basis", (
    {"unit": "万元", "citation_id": "missing", "quote": "甲为2万元"},
    {"unit": "美元", "citation_id": "C1", "quote": "甲为2万元"},
    {"unit": "万元", "citation_id": "C1", "quote": "模型猜为2万元"},
))
def test_fabricated_unit_basis_is_rejected(basis: dict[str, JsonValue]) -> None:
    """伪造引用、单位原句或不在原句的单位不能成为可发布计算记录。"""
    async def scenario() -> None:
        result = await CalculatorTool().execute({"operation": "multiply", "operands": [
            {"fact_ref": "C1", "unit_source": basis}, {"constant": "3"}]}, unknown_units_context())
        assert result.status == "rejected" and not result.citations and "result" not in result.data
    asyncio.run(scenario())


def test_calculation_chain_preserves_actual_intermediate_value_and_original_sources() -> None:
    """差额与比例按实际记录组合，不让模型把中间结果伪装成无来源常数。"""
    async def scenario() -> None:
        tool, context = CalculatorTool(), calculation_context()
        first = await tool.execute({"operation": "multiply", "decimal_places": 2,
            "operands": [{"fact_ref": "amount"}, {"constant": "3"}]}, context)
        assert first.status == "success"
        next_context = replace(context, step_ref="ratio", observations=(*context.observations, first))
        ratio = await tool.execute({"operation": "divide", "decimal_places": 2,
            "operands": [{"calculation_ref": "step"}, {"fact_ref": "amount"}]}, next_context)
        assert ratio.status == "success" and ratio.data["result"] == "3.00" and ratio.data["unit"] == ""
        assert ratio.citations == first.citations and ratio.source_bindings
        assert ratio.data["operands"] == [{"calculation_ref": "step", "value": "0.30", "unit": "元"},
                                          {"fact_ref": "amount", "value": "0.1", "unit": "元"}]
        missing = await tool.execute({"operation": "divide", "operands": [
            {"calculation_ref": "invented"}, {"fact_ref": "amount"}]}, next_context)
        assert missing.status == "rejected" and "result" not in missing.data
    asyncio.run(scenario())


def test_unknown_source_unit_chain_reuses_identical_original_citation_and_rejects_conflict() -> None:
    """前次计算继承原引用不造成伪冲突；同编号真实不同内容仍不能成为单位依据。"""
    async def scenario() -> None:
        tool, context = CalculatorTool(), unknown_units_context(second_unit="万元")
        first = await tool.execute({"operation": "subtract", "operands": [
            {"fact_ref": "C2", "unit_source": {"unit": "万元", "citation_id": "C2", "quote": "乙为3万元"}},
            {"fact_ref": "C1", "unit_source": {"unit": "万元", "citation_id": "C1", "quote": "甲为2万元"}}]}, context)
        assert first.status == "success" and first.data["result"] == "1.000000"
        next_context = replace(context, step_ref="ratio", observations=(*context.observations, first))
        request: dict[str, JsonValue] = {"operation": "divide", "operands": [
            {"calculation_ref": "step"},
            {"fact_ref": "C1", "unit_source": {"unit": "万元", "citation_id": "C1", "quote": "甲为2万元"}}]}
        ratio = await tool.execute(request, next_context)
        assert ratio.status == "success" and ratio.data["result"] == "0.500000" and ratio.data["unit"] == ""
        original = first.citations[1]
        assert original.citation_id == "C1"
        conflicting = replace(first, citations=(first.citations[0], replace(original, quote="模型改写2元")))
        invalid = await tool.execute(request, replace(next_context, observations=(*context.observations, conflicting)))
        assert invalid.status == "rejected" and "result" not in invalid.data
    asyncio.run(scenario())


def test_explicit_amount_conversion_keeps_original_value_and_combines_same_units() -> None:
    """不同数量级金额必须先显式换算；原值、原单位与固定因子均可复核。"""
    async def scenario() -> None:
        tool, context = CalculatorTool(), unknown_units_context()
        converted = await tool.execute({"operation": "convert_amount_unit", "target_unit": "万元",
            "decimal_places": 4, "operands": [{"fact_ref": "C2", "unit_source": {
                "unit": "元", "citation_id": "C2", "quote": "乙为3元"}}]}, context)
        assert converted.status == "success" and converted.data["result"] == "0.0003"
        assert converted.data["unit"] == "万元"
        assert converted.data["conversion"] == {"from_unit": "元", "to_unit": "万元", "factor": "0.0001"}
        assert converted.data["operands"] == [{"fact_ref": "C2", "value": "3", "unit": "元",
            "unit_source": {"unit": "元", "citation_id": "C2", "quote": "乙为3元"},
            "unit_status": "source_declared"}]
        combined = await tool.execute({"operation": "add", "decimal_places": 4, "operands": [
            {"fact_ref": "C1", "unit_source": {"unit": "万元", "citation_id": "C1", "quote": "甲为2万元"}},
            {"calculation_ref": "step"}]}, replace(context, step_ref="total",
                observations=(*context.observations, converted)))
        assert combined.status == "success" and combined.data["result"] == "2.0003"
        assert combined.data["unit"] == "万元"
        assert {item.citation_id for item in combined.citations} == {"C1", "C2"}
        assert combined.source_bindings
    asyncio.run(scenario())


@pytest.mark.parametrize("arguments", (
    {"operation": "convert_amount_unit", "target_unit": "万元", "operands": [{"constant": "10000"}]},
    {"operation": "convert_amount_unit", "operands": [{"fact_ref": "amount"}]},
    {"operation": "convert_amount_unit", "target_unit": "美元", "operands": [{"fact_ref": "amount"}]},
    {"operation": "convert_amount_unit", "target_unit": "万元",
     "operands": [{"fact_ref": "amount"}, {"constant": "10000"}]},
    {"operation": "multiply", "target_unit": "万元",
     "operands": [{"fact_ref": "amount"}, {"constant": "10000"}]},
))
def test_amount_conversion_rejects_missing_source_unit_arbitrary_factor_or_currency(
    arguments: dict[str, JsonValue],
) -> None:
    """换算不能通过常数、覆盖单位、传入任意因子或外币目标伪造原金额。"""
    async def scenario() -> None:
        result = await CalculatorTool().execute(arguments, calculation_context())
        assert result.status == "rejected" and not result.citations and "result" not in result.data
    asyncio.run(scenario())


@pytest.mark.parametrize(("places", "expected"), ((0, "133"), (6, "133.333333"), (12, "133.333333333333")))
def test_monthly_mean_quantizes_real_sum_before_checking_output_precision(places: int, expected: str) -> None:
    """无限小数按请求精度成为有限记录，不能被输入位数限制误拒；原单位和来源必须继承。"""
    async def scenario() -> None:
        tool, context = CalculatorTool(), calculation_context()
        original = context.observations[0]
        facts: list[JsonValue] = [
            {"fact_ref": f"month-{index}", "value": value, "unit": "MWh", "citation_id": "C1"}
            for index, value in enumerate(("120", "135", "145"), 1)]
        context = replace(context, step_ref="total", observations=(replace(original, data={"numeric_facts": facts}),))
        total = await tool.execute({"operation": "add", "operands": [
            {"fact_ref": "month-1"}, {"fact_ref": "month-2"}, {"fact_ref": "month-3"}]}, context)
        assert total.status == "success" and total.calculations[0].value == "400.000000"
        mean = await tool.execute({"operation": "divide", "decimal_places": places,
            "operands": [{"calculation_ref": "total"}, {"constant": "3"}]},
            replace(context, step_ref="mean", observations=(*context.observations, total)))
        assert mean.status == "success" and mean.calculations[0].value == expected
        assert mean.calculations[0].unit == "MWh" and mean.calculations[0].calculation_ref == "mean"
        assert mean.citations == total.citations and mean.source_bindings == total.source_bindings
        assert mean.data["operands"] == [{"calculation_ref": "total", "value": "400.000000", "unit": "MWh"},
                                         {"constant": "3"}]
        assert mean.data["rounding"] == "ROUND_HALF_EVEN" and mean.data["decimal_places"] == places
    asyncio.run(scenario())


@pytest.mark.parametrize(("numerator", "denominator", "places", "expected"), (
    ("1", "6", 2, "0.17"), ("1", "8", 2, "0.12"), ("3", "8", 2, "0.38"), ("-400", "3", 6, "-133.333333"),
))
def test_division_preserves_requested_rounding(numerator: str, denominator: str, places: int, expected: str) -> None:
    """循环小数和中点舍入使用同一公开精度合同。"""
    async def scenario() -> None:
        result = await CalculatorTool().execute({"operation": "divide", "decimal_places": places,
            "operands": [{"constant": numerator}, {"constant": denominator}]}, calculation_context())
        assert result.status == "success" and result.calculations[0].value == expected
        assert result.calculations[0].unit == "" and not result.citations
    asyncio.run(scenario())


@pytest.mark.parametrize(("operation", "left", "right"), (
    ("divide", "1", "0"), ("divide", "1" * 65, "3"), ("multiply", "1e100", "10"),
    ("multiply", "9" * 64, "9" * 64), ("divide", "NaN", "3"),
))
def test_post_rounding_validation_keeps_finite_input_and_output_bounds(operation: str, left: str, right: str) -> None:
    """输入位数、有限值、最终量级与输出容量均受数值合同约束。"""
    async def scenario() -> None:
        result = await CalculatorTool().execute({"operation": operation, "decimal_places": 6,
            "operands": [{"constant": left}, {"constant": right}]}, calculation_context())
        assert result.status == "rejected" and not result.calculations
    asyncio.run(scenario())


def test_finite_large_result_and_chaining_use_the_actual_output_contract() -> None:
    """合法科学计数输入的定点输出可超过输入位数，原计算续算仍须接受同一已验证结果。"""
    async def scenario() -> None:
        tool, context = CalculatorTool(), calculation_context()
        result = await tool.execute({"operation": "multiply", "operands": [
            {"constant": "1e100"}, {"constant": "1"}]}, context)
        assert result.status == "success" and result.calculations[0].value == "1" + "0" * 100 + ".000000"
        next_result = await tool.execute({"operation": "divide", "operands": [
            {"calculation_ref": "step"}, {"constant": "10"}]},
            replace(context, step_ref="scaled", observations=(result,)))
        assert next_result.status == "success"
        assert next_result.calculations[0].value == "1" + "0" * 99 + ".000000"
    asyncio.run(scenario())


@pytest.mark.parametrize("above_midpoint", (False, True))
@pytest.mark.parametrize("negative", (False, True))
def test_large_quotient_rounds_exactly_on_either_side_of_midpoint(above_midpoint: bool, negative: bool) -> None:
    """合法大指数商距中点不足128位上下文精度，最终舍入必须仍服从精确余数。"""
    async def scenario() -> None:
        denominator = 10 ** 56 - 1
        numerator = (denominator + (1 if above_midpoint else -1)) // 2
        # 10**112 = (10**56 + 1) * denominator + 1，故缩放商为整数加略高/低于1/2。
        expected_scaled = numerator * (10 ** 56 + 1) + int(above_midpoint)
        digits = str(expected_scaled)
        sign = "-" if negative else ""
        expected = sign + digits[:-12] + "." + digits[-12:]
        result = await CalculatorTool().execute({"operation": "divide", "decimal_places": 12,
            "operands": [{"constant": sign + str(numerator)}, {"constant": str(denominator) + "e-100"}]},
            calculation_context())
        assert result.status == "success" and result.calculations[0].value == expected
        assert result.data["rounding"] == "ROUND_HALF_EVEN"
    asyncio.run(scenario())


def test_only_observed_operands_are_offered_for_followup_operations() -> None:
    """首轮无资料时只展示常数，第二步用实际计算回执；独立事实仍需原观察。"""
    ref = "calculator.compute"
    constants = frozenset((ref, "CalculationOperand/" + name)
                          for name in ("fact_ref", "unit_source", "calculation_ref"))
    assert deferred_calculator_parameters(()) == constants
    source = calculation_context()
    assert deferred_calculator_parameters(source.observations) == {(ref, "CalculationOperand/calculation_ref")}
    empty = replace(source, observations=())
    tool = CalculatorTool()
    first = asyncio.run(tool.execute(
        {"operation": "multiply", "operands": [{"constant": "157"}, {"constant": "26"}]}, empty,
    ))
    assert first.status == "success"
    assert deferred_calculator_parameters((first,)) == constants - {(ref, "CalculationOperand/calculation_ref")}
    assert not deferred_calculator_parameters((*source.observations, first))
    second = asyncio.run(tool.execute(
        {"operation": "add", "operands": [{"calculation_ref": first.calculations[0].calculation_ref},
                                           {"constant": "82"}], "decimal_places": 0},
        replace(empty, step_ref="second", observations=(first,)),
    ))
    assert second.status == "success" and second.data["result"] == "4164"


def test_calculator_request_contains_only_available_numeric_sources() -> None:
    """隐藏单位声明时连同其子结构一并隐藏，实际取得数值事实后原合同完整恢复。"""
    tool = CalculatorTool().definition.model_definition()
    job = RuntimeJob("case", "计算", (ModelMessage(role=MessageRole.USER, content_text="计算"),))
    view = project_model_request(job, (tool,), 65536, context=ModelRequestContext(
        deferred_parameters=deferred_calculator_parameters(()))).request
    published, = view.tools
    assert "unit_source" not in published.description + published.parameters_json
    assert "CalculationUnitSource" not in published.parameters_json
    assert set(json.loads(published.parameters_json)["$defs"]["CalculationOperand"]["properties"]) == {"constant"}
    visible = project_model_request(job, (tool,), 65536, context=ModelRequestContext(
        deferred_parameters=deferred_calculator_parameters(calculation_context().observations))).request
    assert "CalculationUnitSource" in visible.tools[0].parameters_json
    assert "calculation_ref" in tool.parameters_json


def test_failed_calculator_cannot_deliver_an_unobserved_result() -> None:
    """失败后仍可报告日期和缺口，不能在没有回执的情况下写入算式结果。"""
    failed = TaskObservation(tool_ref="calculator.compute", status="rejected", text="参数无效")
    day = TaskObservation(tool_ref="calendar.query", status="success", data={"date": "2026-12-21"}, text="星期一")

    def check(text: str) -> list[str]:
        _, issues = asyncio.run(validate_task_answer(TaskFinish(answer=text), observations=(day, failed), is_root=True,
            user_statements=("上海时间今天几月几日？计算 157 × 26 + 82。",)))
        return [issue.code for issue in issues]

    assert check("2026年12月21日，结果 157 × 26 + 82 = 4082。") == ["calculation_result_unverified"]
    assert check("4082") == ["calculation_result_unverified"]
    assert not check("2026年12月21日，星期一。未能完成计算。")
