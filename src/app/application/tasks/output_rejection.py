"""生成答复拒绝收据，并从当前执行轮的任务步骤恢复重复序列、判断是否暂停。"""

import json
import re
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field, replace

from pydantic import JsonValue, TypeAdapter

from agent_contracts.runtime.native_model import MessageRole, read_json_object
from agent_contracts.runtime.schema_fields import SchemaFields
from agent_contracts.tasks.models import TaskFinish, TaskObservation
from agent_runtime.context import ModelRequestContext
from agent_runtime.state import JobStatus, RuntimeJob, ToolResult
from agent_runtime.tool_catalog import ToolSpec
from app.application.tasks.control_tool_specs import PREPARATIONS, TASK_CONTROL_SPECS
from app.application.tasks.delegation import delegation_anchor_ref
from app.application.tasks.models import TaskStep
from app.application.tasks.observation_progress import observation_digest, observation_progress_key

_OBSERVATION = TypeAdapter(TaskObservation)
_ISSUE_IDENTITY_FIELDS = ("code", "field", "index", "rule_id")
_REJECTION_TOOLS = frozenset(("assistant.text", *(spec.tool_ref for spec in TASK_CONTROL_SPECS)))
_FEEDBACK_TOOLS = frozenset({"answer_feedback", *PREPARATIONS, "task.ask_user"})
_REPLACE_BODY = "上一份草稿已撤回。按反馈选择补读、重新声明或修订。需要正文时提交完整的新正文。"
_EDIT_DRAFT = ('可返回 {"draft_ref":"本稿身份","edits":[{"line":行号,"before":"原整行","after":"替换内容"}]}。'
                  '行号从 1 开始，所有修改一次作用于该稿。也可以提交完整正文。更换依据须重新声明。')
_REPLACE_LINE = '只改 replace_line 时也可返回 {"draft_ref":"本稿身份","replacement":"替换后的整行"}。'


def _revision_feedback(draft_ref: str | None, line: int | None, editable: bool) -> dict[str, object]:
    details: dict[str, object] = {"next_action": _REPLACE_BODY}
    if draft_ref is not None:
        details["draft_ref"] = draft_ref
        if editable or line is not None:
            details["next_action"] = _EDIT_DRAFT
            if editable:
                details["document_revision"] = True
            if line is not None:
                details.update(next_action=_EDIT_DRAFT + _REPLACE_LINE, replace_line=line)
    return details


def rejection_context(
    job: RuntimeJob, selected: tuple[ToolSpec, ...], context: ModelRequestContext,
) -> ModelRequestContext:
    """仅在原操作仍可用时提供修订路径。持久回执、原稿和重试计数不受本次投影影响。"""
    texts = dict(context.tool_texts)
    current = True
    for index in reversed(range(job.initial_message_count, len(job.messages))):
        reply = job.messages[index]
        if reply.role is not MessageRole.TOOL:
            current = False
            continue
        if reply.tool_ref not in _FEEDBACK_TOOLS or not reply.content_text.startswith("{"):
            continue
        try:
            receipt = read_json_object(texts.get(index, reply.content_text))
        except ValueError:
            continue
        issues = receipt.get("issues")
        if (receipt.get("status") != "rejected" or not isinstance(issues, list)
                or not all(isinstance(item, dict) and "code" in item for item in issues)):
            continue
        # 同一批调用共享一次修订机会。历史回执和已切换的协议只保留拒绝原因。
        summary: dict[str, object] = {"status": "rejected", "category": receipt.get("category"),
                                     "issues": [{"code": item["code"]} for item in issues]}
        if current and context.response_schema_json is not None and "original_line" in receipt:
            summary.update({key: receipt[key] for key in ("original_line", "draft_ref", "replace_line")})
        elif current and context.response_schema_json is None:
            target = receipt.get("redeclare_with", reply.tool_ref)
            choices = tuple(s.model_definition() for s in selected if s.tool_ref == target)
            if visible := context.visible_tools(choices):
                fields = SchemaFields(json.loads(visible[0].parameters_json))
                if receipt.get("redeclare_with") and not fields.at(("direct_quotes",)):
                    receipt.pop("redeclare_with", None)
                    receipt.pop("next_action", None)
                _locate_issues(issues, fields, receipt)
                summary = receipt
            elif target == "answer_feedback" and (
                receipt.get("category") == "output_security" or "replace_line" in receipt
                or receipt.get("document_revision") or all(item.get("field") == "answer" for item in issues)
            ):
                _locate_issues(issues, None, receipt)
                summary = receipt
            elif all(item.get("code") == "tool_not_available" for item in issues):
                summary["message"] = receipt["message"]
        texts[index] = json.dumps(summary, ensure_ascii=False)
    return replace(context, tool_texts=tuple(texts.items()))


def _locate_issues(issues: list[dict[str, object]], fields: SchemaFields | None, receipt: dict[str, object]) -> None:
    """只标可编辑的入参或正文。跨字段的安全诊断标示展示范围。"""
    for item in issues:
        field = item.get("field")
        if not isinstance(field, str):
            continue
        if fields is not None:
            path = tuple(int(p) if p.isascii() and p.isdecimal() and len(p) <= 5 else p for p in field.split("."))
            if field == "$" or fields.at(path):
                continue
        elif field == "answer" and "draft_ref" in receipt:
            continue
        if receipt.get("category") == "output_security":
            item["scope"] = field
        del item["field"]


def parameter_issue(location: Iterable[object], fields: SchemaFields) -> dict[str, JsonValue]:
    """反馈本次公开合同能定位的最深字段。自定义键和隐藏字段均停在其上级。"""
    path: tuple[str | int, ...] = ()
    for part in location:
        if not (isinstance(part, str) or type(part) is int and 0 <= part <= 64000):
            break
        candidate = (*path, part)
        if not fields.at(candidate):
            break
        path = candidate
    return {"code": "parameter_invalid", "field": ".".join(map(str, path)) or "$"}


def _issue_identity(issue: dict[str, JsonValue]) -> str:
    """编辑位置不构成新问题；核验所有者提供稳定的断言或来源摘要。"""
    identity = {key: issue.get(key) for key in _ISSUE_IDENTITY_FIELDS}
    field = issue.get("field_group") or identity["field"]
    if isinstance(field, str):
        identity["field"] = ".".join(part for part in field.split(".") if not part.isdecimal())
    identity["index"] = None
    if issue.get("source_identity") is not None:
        identity["source"] = issue["source_identity"]
    return observation_digest(identity)


def _security_counts(issues: Iterable[dict[str, JsonValue]]) -> dict[str, int]:
    """保留完整数量及未知标记；同身份任何贡献为未知时，不用其他数量覆盖。"""
    counts: dict[str, int] = {}
    for issue in issues:
        if issue.get("rule_id") is None:
            continue
        risks = issue.get("risk_counts")
        if risks is None:
            risks = {str(issue["rule_id"]): issue.get("match_count")}
        if not isinstance(risks, dict) or not risks:
            return {}
        for rule_id, count in risks.items():
            if not isinstance(rule_id, str) or type(count) is not int or (count != -1 and count <= 0):
                return {}
            identity = _issue_identity(issue | {"rule_id": rule_id})
            counts[identity] = (-1 if count == -1 or counts.get(identity) == -1
                                else max(counts.get(identity, 0), count))
    return counts


def _fewer_security_matches(previous: dict[str, int], current: dict[str, int]) -> bool:
    """当前数量须全部精确且不增加；已知数量下降或原有未知风险消失才构成改善。"""
    return bool(previous and current) and (
        all(0 < value <= previous.get(key, 0) for key, value in current.items())
        and any(key not in current if value == -1 else current.get(key, 0) < value
                for key, value in previous.items()))


@dataclass(slots=True)
class _RejectionSeries:
    count: int = 0
    security: dict[str, int] = field(default_factory=dict)

    def record(self, counts: dict[str, int]) -> int:
        previous = self.security
        if self.count == 0:
            self.security = counts.copy()
        elif _fewer_security_matches(previous, counts):
            self.count = 0
            self.security = {key: counts.get(key, 0) for key in previous.keys() | counts.keys()}
        elif any(previous.get(key) == -1 and value > 0 for key, value in counts.items()):
            # 首次精确数量建立基线；同时吸收该步的减少，原样重试不能重复计为改善。
            for key in previous.keys() | counts.keys():
                baseline, value = previous.get(key, 0), counts.get(key, 0)
                if value >= 0:
                    previous[key] = value if baseline < 0 else min(baseline, value)
                else:
                    previous.setdefault(key, 0)
        else:
            # 新增和已消失的风险均以零为基线，不能靠添加再删除风险刷新机会。
            for key in counts:
                previous.setdefault(key, 0)
        self.count += 1
        return self.count


def _rejection_count(
    job: RuntimeJob, round_number: int, steps: Iterable[TaskStep], signature: str, risks: dict[str, int],
    *, unlisted_from: frozenset[str] | None = None, attempt: str | None = None,
    bound_selection: bool = False,
) -> tuple[int, bool]:
    """按原轮与委派分组恢复连续拒绝，出现新的业务事实后重新计数。"""
    parent = delegation_anchor_ref(job)
    series: dict[str, _RejectionSeries] = {}
    active: _RejectionSeries | None = None
    seen_progress: set[str] = set()
    duplicate = False

    def record_rejection(key: str, risks: dict[str, int]) -> int:
        nonlocal active
        if active is None or not (active.security.keys() & risks.keys()):
            active = series.get(key) or _RejectionSeries()
        series[key] = active
        return active.record(risks)

    for step in sorted(steps, key=lambda value: value.sequence):
        if (step.round_number > round_number or step.parent_step_ref != parent
                or step.state != "completed" or step.result_json is None or step.kind == "model"):
            continue
        record = json.loads(step.result_json)
        progress = observation_progress_key(record)
        if step.round_number < round_number:
            # 原轮已读事实仍是续接上下文；换一轮重读不能伪装成新的业务进展。
            if progress is not None:
                seen_progress.add(progress)
            continue
        rejection = record.get("data", {}).get("output_rejection")
        if (unlisted_from is not None and step.kind == "tool" and record.get("status") == "rejected"
                and record.get("tool_ref") not in unlisted_from):
            record_rejection(signature, {})
        elif (record.get("status") == "rejected" and record.get("tool_ref") in _REJECTION_TOOLS
                and isinstance(rejection, dict)):
            observed = rejection.get("signature")
            counts: dict[str, int] = {}
            if rejection.get("category") == "output_security":
                saved_counts = rejection.get("security_counts")
                if not isinstance(saved_counts, dict) or any(
                    not isinstance(key, str) or re.fullmatch(r"[0-9a-f]{64}", key) is None
                    or type(value) is not int or (value != -1 and value <= 0)
                    for key, value in saved_counts.items()
                ):
                    raise ValueError("task_output_rejection_counts_invalid")
                counts = saved_counts
            if not isinstance(observed, str):
                raise ValueError("task_output_rejection_signature_invalid")
            record_rejection(observed, counts)
            if attempt and signature == observed and rejection.get("attempt") == attempt:
                duplicate = True
        elif not bound_selection and progress is not None and progress not in seen_progress:
            # 已按出错原行与所选地址核对的尝试，不因读到其他记录而重置。其他纠错按新增观察计数。
            seen_progress.add(progress)
            active = None
            series.clear()
            duplicate = False
    return record_rejection(signature, risks), duplicate


def _rejection_result(text: str, count: int, *, receipt: str = "{}", duplicate: bool = False) -> ToolResult:
    stop = duplicate or count >= 3
    return ToolResult(text, record_json=receipt, rejected=receipt == "{}",
                      outcome=JobStatus.BLOCKED if stop else None,
                      outcome_json="{}" if stop else None,
                      reason="repeated_invalid_output" if stop else None)


def reject_unlisted_call(job: RuntimeJob, round_number: int, steps: Iterable[TaskStep],
                         catalog_refs: frozenset[str]) -> ToolResult:
    """未登记的名称共享纠错机会；日志沿原生调用身份保存实际送达的拒绝。"""
    count, _ = _rejection_count(job, round_number, steps, "unknown_tool", {}, unlisted_from=catalog_refs)
    message = "这个名称没有可执行操作。请按最近的用户请求和反馈写正文，需要查证时使用当前列出的工具。"
    return _rejection_result(message, count)


def rejected_output(
    *, job: RuntimeJob, round_number: int, steps: Iterable[TaskStep], tool_ref: str,
    arguments: object, category: str, issues: list[dict[str, JsonValue]], message: str,
    repetition_key: str | None = None, attempt: str | None = None, draft_ref: str | None = None,
    input_field: str | None = None,
    replace_line: int | None = None, editable_document: bool = False, retry_preparation: str | None = None,
) -> ToolResult:
    """按同轮已存回执累计失败，保留可局部修订的原稿身份与位置。"""
    identity_issues = ([issue for issue in issues if issue.get("rule_id") is not None] or issues
                       if category == "output_security" else issues)
    # 数量和安全核验已有来源身份。其他问题保留实际字段及条目，已修掉的条目不再计入。
    identified = category == "output_security" or (
        bool(identity_issues) and all(issue.get("source_identity") is not None for issue in identity_issues))
    if identified:
        reasons = sorted({_issue_identity(issue) for issue in identity_issues})
    else:
        reasons = sorted({observation_digest({key: value for key, value in issue.items()
            if key not in {"message", "line_number"} and (value is not None or key not in {
                "rule_id", "match_count", "source_identity", "risk_counts"})}) for issue in identity_issues})
    parameters = (None if identified or category in {"answer_declaration", "completion_protocol"}
                  or tool_ref == "assistant.text" else arguments)
    signature = observation_digest([tool_ref, parameters, category, reasons] if repetition_key is None
                        else [category, repetition_key])
    counts = _security_counts(identity_issues) if category == "output_security" else {}
    # 只比较同一次选据下的实际候选，不根据措辞猜测修订意图。安全拦截仍按风险变化计数。
    bound_selection = attempt is not None
    if category == "answer_declaration" and isinstance(arguments, TaskFinish):
        # 完整候选已含合并后的正文、有效声明及计划。反馈轮不再携带上轮的传输封装，不能视为修订。
        attempt = observation_digest(asdict(arguments))
    elif attempt is None and category in {"answer_declaration", "completion_protocol"} and job.messages:
        latest = job.messages[-1]
        attempt = observation_digest([arguments, job.response_context_json, latest.content_text,
                                      [[c.tool_ref, c.arguments_json] for c in latest.tool_calls]])
    count, duplicate = _rejection_count(job, round_number, steps, signature, counts, attempt=attempt,
                                        bound_selection=bound_selection)
    public_issues = [{key: value for key, value in issue.items()
                      if key not in {"source_identity", "field_group", "risk_counts", "line_number"}
                      and (key not in {"rule_id", "match_count"} or value is not None)}
                     for issue in issues]
    rejection_data: dict[str, JsonValue] = {
        "category": category, "issues": list[JsonValue](public_issues),
        "signature": signature, "consecutive_count": count,
    }
    if attempt:
        rejection_data["attempt"] = attempt
    if category == "output_security":
        rejection_data["security_counts"] = {key: value for key, value in counts.items()}
    data: dict[str, JsonValue] = {"output_rejection": rejection_data}
    observation = TaskObservation(tool_ref=tool_ref, status="rejected", text=message, data=data)
    receipt = _OBSERVATION.dump_json(observation).decode()
    if input_field is not None:
        # 留存原核验字段；只有本轮调用方收到可编辑的参数路径。
        public_issues = [issue | {"field": input_field} for issue in public_issues]
    feedback: dict[str, object] = {"status": "rejected", "category": category, "issues": public_issues,
                                   "message": message}
    # 协议未满足时还没有可编辑的交付稿。可用操作与输出格式由下一次请求按当前权限提供。
    if tool_ref == "assistant.text" and category != "completion_protocol":
        feedback.update(_revision_feedback(draft_ref, replace_line, editable_document))
        if retry_preparation in {"task.prepare_answer", "task.prepare_document"}:
            # 不改动声明或书面事实。模型必须明确选择修正文稿或重新提交依据，重试仍受原轮预算限制。
            quote_layout = (retry_preparation == "task.prepare_answer" and isinstance(arguments, TaskFinish)
                            and arguments.direct_quotes and not arguments.calculations and not arguments.checks)
            feedback["next_action"] = (
                ("仅交原文时用 task.prepare_answer 提交 direct_quotes 和 quotes_only=true，"
                 "由系统排版，不附正文。" if quote_layout else "")
                + "自行解读时保留 direct_quotes 原句及脚注。改选依据须通过 " + retry_preparation
                + " 重新声明。撤回时用 limitations 说明缺口，不把转述当作原句。"
            )
            feedback["redeclare_with"] = retry_preparation
            if count > 1:
                feedback["repeated"] = True
    return _rejection_result(json.dumps(feedback, ensure_ascii=False), count, receipt=receipt, duplicate=duplicate)
