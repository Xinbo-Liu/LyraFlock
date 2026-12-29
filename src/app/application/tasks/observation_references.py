"""完整观察恢复与回读收据关系校验；写入和持久记录复核共享，不查询授权或派发能力。"""

from collections.abc import Awaitable, Callable, Mapping

from pydantic import TypeAdapter

from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.runtime.native_model import read_json_object
from agent_contracts.tasks.models import TaskCallTool, TaskObservation
from agent_contracts.tasks.sources import (
    AttachmentSourceBinding,
    PluginResultSourceBinding,
    TaskSourceBinding,
    task_source_binding_refs,
)
from agent_runtime.delegation import parse_delegation_arguments
from app.application.tasks.attachment_tool import AttachmentRead, reused_attachment_page
from app.application.tasks.models import TaskStep
from app.application.tasks.observation_paging import (
    InvalidObservationPage,
    ReadObservationArguments,
    page_observation,
    reread_receipt,
)
from app.application.tasks.result_evidence import result_evidence_page, result_page_receipt, result_source_binding

_OBSERVATION = TypeAdapter(TaskObservation)
type _StepLookup = Mapping[str, TaskStep] | Callable[[str], Awaitable[TaskStep | None]]


def read_task_observation(raw: str) -> TaskObservation:
    """恢复已采用观察；缺字段、重复键和类型错误均属于持久数据损坏。"""
    try:
        document = loads_strict_json(raw)
        observation = _OBSERVATION.validate_json(raw, strict=True)
        if document != _OBSERVATION.dump_python(observation, mode="json"):
            raise ValueError("task_observation_incomplete")
        return observation
    except ValueError as error:
        raise RuntimeError("task_observation_invalid") from error


def _call(step: TaskStep) -> TaskCallTool:
    """恢复完整持久调用；具体参数由工具合同及回读、委派规则解释。"""
    value = read_json_object(step.input_json)
    if (set(value) != {"tool_ref", "arguments", "action"}
            or not isinstance(value["tool_ref"], str) or not isinstance(value["arguments"], dict)
            or value["action"] != "call_tool"):
        raise ValueError("工具动作不符合合同")
    return TaskCallTool(tool_ref=value["tool_ref"], arguments=value["arguments"])


def observation_source_refs(observation: TaskObservation) -> tuple[str, ...]:
    """范围来自原引用及正式依赖全集，不能通过回读收据或空展示列表收窄多源原事实。"""
    return tuple(dict.fromkeys((*observation.source_refs,
        *(item.source_ref for item in observation.citations), *task_source_binding_refs(observation.source_bindings))))


def _result(step: TaskStep, known: dict[str, TaskObservation]) -> TaskObservation:
    """每个唯一日志在本次关系校验只解析一次；不会建立持久缓存或另一份事实存储。"""
    if step.state != "completed" or step.kind not in {"tool", "delegation"} or step.result_json is None:
        raise ValueError("任务回读原步骤未完成或不是观察")
    if step.step_ref not in known:
        known[step.step_ref] = read_task_observation(step.result_json)
    result = known[step.step_ref]
    if result.observation_ref != step.step_ref or result.view is not None:
        raise ValueError("任务回读原观察身份不符或持久化了模型页")
    return result


async def _lookup(steps: _StepLookup, reference: str) -> TaskStep | None:
    """从已读历史或当前事务取得被引用的步骤。"""
    return await steps(reference) if callable(steps) else steps.get(reference)


def _validate_member(step: TaskStep, target: TaskStep) -> None:
    """根任务可以跨轮回读，子任务仅采用同一轮同一父委派下的观察。"""
    if step.parent_step_ref != target.parent_step_ref:
        raise ValueError("任务回读不能直接采用其他任务的观察")
    if step.parent_step_ref is not None and step.round_number != target.round_number:
        raise ValueError("任务回读父委派不属于本轮执行层")


async def _validate_ancestry(member: TaskStep, steps: _StepLookup, maximum_depth: int) -> None:
    """从收据链最早的同层步骤向上核对父委派、先后顺序和深度。"""
    depth = 0
    while member.parent_step_ref is not None:
        parent = await _lookup(steps, member.parent_step_ref)
        depth += 1
        if (parent is None or parent.task_ref != member.task_ref or parent.kind != "delegation"
                or parent.sequence >= member.sequence or parent.round_number != member.round_number
                or depth > maximum_depth):
            raise ValueError("任务回读父委派不属于本轮执行层")
        call = _call(parent)
        if call.tool_ref != "agent.delegate":
            raise ValueError("任务回读父步骤不是实际委派调用")
        parse_delegation_arguments(call.arguments)
        member = parent


async def validate_reread_step(step: TaskStep, *, steps: _StepLookup, source_scope: tuple[str, ...],
                               maximum_depth: int, observations: dict[str, TaskObservation] | None = None,
                               inherited_bindings: tuple[TaskSourceBinding, ...] = (),
                               result_original: TaskStep | None = None) -> None:
    """收据须对应真实旧调用、正确执行层和原依赖；合法补答历史不因跨轮而被丢弃。"""
    if step.kind not in {"tool", "delegation"} or step.state != "completed" or step.result_json is None:
        return
    known = {} if observations is None else observations
    result = (read_task_observation(step.result_json)
              if step.step_ref not in known else known[step.step_ref])
    known[step.step_ref] = result
    current = step
    oldest = step
    requests: list[ReadObservationArguments] = []
    while True:
        call = _call(current)
        if call.tool_ref != result.tool_ref:
            raise ValueError("任务回读及工具观察必须绑定真实原调用身份")
        if result.reread_of is None:
            original_binding = result_source_binding(result)
            if original_binding is not None and (
                original_binding.task_ref != current.task_ref or original_binding.step_ref != current.step_ref
            ):
                raise ValueError("插件原结果与采用步骤身份不一致")
            if result.view is not None:
                raise ValueError("任务回读模型页不能成为持久原事实")
            if call.tool_ref == "task.observe" and (current.kind != "tool" or result.status != "rejected"):
                raise ValueError("任务回读必须保存原引用收据")
            break
        if "result_page" in result.data:
            arguments = ReadObservationArguments.model_validate(call.arguments)
            bindings = result.source_bindings
            if (call.tool_ref != "task.observe" or arguments.component != "result" or len(bindings) != 1
                    or not isinstance(bindings[0], PluginResultSourceBinding)
                    or arguments.observation_ref != result.reread_of):
                raise ValueError("插件来源页必须绑定真实回读参数")
            binding = bindings[0]
            target = result_original if binding.task_ref != current.task_ref else await _lookup(steps, binding.step_ref)
            if (target is None or target.task_ref != binding.task_ref or target.step_ref != binding.step_ref
                    or result.reread_of != binding.step_ref):
                raise ValueError("插件来源页原结果不存在")
            if target.task_ref == current.task_ref:
                if target.sequence >= current.sequence or target.round_number > current.round_number:
                    raise ValueError("插件来源页引用未来步骤")
                _validate_member(current, target)
                oldest = target
            elif binding not in inherited_bindings or current.parent_step_ref is not None:
                raise ValueError("插件来源页不属于受理时继承的历史")
            source = _result(target, known)
            if _call(target).tool_ref != binding.tool_ref:
                raise ValueError("插件来源页与原结果身份不一致")
            page = result_evidence_page(source, data_path=tuple(arguments.data_path), start=arguments.start,
                limit=arguments.limit, observation_ref=current.step_ref, expected_binding=binding)
            if page is None or result_page_receipt(page) != result:
                raise ValueError("插件来源页的引用或数值不属于原结果")
            break
        if current.kind != "tool":
            raise ValueError("回读收据不属于实际工具调用")
        if call.tool_ref == "task.observe":
            arguments = ReadObservationArguments.model_validate(call.arguments)
            if arguments.observation_ref != result.reread_of:
                raise ValueError("任务回读收据与原请求引用不一致")
        elif call.tool_ref == "attachment.read":
            arguments = ReadObservationArguments(observation_ref=result.reread_of, component="complete")
        else:
            raise ValueError("任务回读收据不属于实际回读工具")
        target = await _lookup(steps, result.reread_of)
        if (target is None or target.task_ref != current.task_ref or target.step_ref != result.reread_of
                or target.sequence >= current.sequence or target.round_number > current.round_number):
            raise ValueError("任务回读原引用悬空、跨任务或不在旧轮前序")
        previous = _result(target, known)
        if call.tool_ref == "attachment.read":
            attachment = next(iter(previous.source_bindings), None)
            page_request = AttachmentRead.model_validate(call.arguments)
            original_request = AttachmentRead.model_validate(_call(target).arguments)
            # 无图片的原生正文只由文件、页和偏移定位，图片参数不改变这个窗口。
            if page_request.model_dump(exclude={"image"}) != original_request.model_dump(exclude={"image"}):
                raise ValueError("重复读取的附件窗口与原调用位置不一致")
            expected = (reused_attachment_page(page_request, previous, attachment, current.step_ref)
                        if isinstance(attachment, AttachmentSourceBinding) else None)
        else:
            expected = reread_receipt(previous, observation_ref=current.step_ref)
        if result != expected:
            raise ValueError("任务回读收据不能携带伪造原事实或来源")
        _validate_member(current, target)
        oldest = target
        requests.append(arguments)
        current, result = target, previous
    if oldest is not step:
        await _validate_ancestry(oldest, steps, maximum_depth)
    if not requests:
        return
    if source_scope:
        sources = set(observation_source_refs(result))
        if not sources <= set(source_scope):
            raise ValueError("任务回读原事实超出本执行层来源范围")
    for request in requests:
        try:
            if request.component != "complete":
                page_observation(result, original_ref=current.step_ref, component=request.component,
                    data_path=tuple(request.data_path), start=request.start, limit=request.limit)
            elif request.data_path or request.start:
                raise InvalidObservationPage("observation_complete_cursor_invalid")
        except InvalidObservationPage as failure:
            raise ValueError("任务回读组成部分或游标不属于原事实") from failure
