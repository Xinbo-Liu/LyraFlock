"""按已核验的字段、当前用户约定和本版本的已发布口径判断能否作答。"""

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from agent_contracts.tasks.models import (
    SourceCitation,
    TaskAnswerDeclaration,
    TaskFinish,
    TaskObservation,
    TaskValidationIssue,
)
from app.application.answers.definitions import DefinitionReader, DefinitionScope
from app.application.answers.duration_evidence import duration_evidence
from app.application.answers.instructions import USER_QUOTATION, paragraphs_before_examples
from app.application.answers.settings import setting_sequence
from app.application.answers.table_evidence import ReadRow
from app.schemas.domain_definitions import DomainDefinition

# 口语问法只用于发现需要辨别的概念，不能据此把两个字段定为同义。
_DURATION = re.compile(r"时长|耗时|用时|多久|多长时间|(?:多少|几)(?:秒|分钟|小时)")
_CAPTURE = re.compile(r"采集|采样")
_ACTUAL = re.compile(r"实际|实测|实耗|真正")
_PLAN = re.compile(r"预计|计划|预估|估计|预算|预期|预测")
_WHOLE = re.compile(r"全程|完整|全部|总(?:作业|耗时|时长)|从准备到结束")
_NEGATIVE = re.compile(r"(?:不要|排除|不用|无需|不查|不看|不含|取消|撤回|不需要)[^，,。；;？！?!\n]*")
_CLAIM = re.compile(r"(?:实际(?:采集|采样)?|完整(?:作业)?|全程(?:作业)?)"
                    r"(?:用时|耗时|时长|用了|花了)?\s*(?:为|是|[:：])?\s*\d")
_CHOICE = re.compile(r"^(?:请|只|就|选择|我指的?是|按|看|要|算|查|的|用)*(?:采样|采集|全程|完整|全部|从准备到结束)")
_LOCATION = re.compile(r"(?:存|保存|存放|存储)(?:在|到|于)?(?:哪里|哪儿|何处|哪个站)")
_POSITION = {"保存位置", "存放位置", "存储位置", "保存地点", "存放地点"}
_QUESTION = "你指的是采样环节的用时，还是从准备到结束的全部作业用时？"
_INCOMPLETE = "尚未核实完整作业耗时。"
_NEAR = "原表可确认采样时长，尚不能据此确定完整作业耗时。"


@dataclass(frozen=True, slots=True)
class SemanticReview:
    """保留已核实原格，分别传递口径说明、未核实项、澄清问题或可修正的选列错误。"""

    note: str = ""
    gap: str = ""
    question: str = ""
    issue: TaskValidationIssue | None = None


def _wrong(message: str) -> SemanticReview:
    issue = TaskValidationIssue(code="domain_field_mismatch", field="citation_ids", message=message)
    return SemanticReview(issue=issue)


def _applicable(rule: DomainDefinition, source: SourceCitation) -> bool:
    if rule.sheet != source.sheet:
        return False
    if not (rule.valid_from or rule.valid_until):
        return True
    if not source.business_effective_at or not source.business_timezone:
        return False
    try:
        day = datetime.fromisoformat(source.business_effective_at).astimezone(ZoneInfo(source.business_timezone)).date()
    except (ZoneInfoNotFoundError, ValueError):
        return False
    return (rule.valid_from is None or rule.valid_from <= day) and (rule.valid_until is None or day <= rule.valid_until)


def _name(text: str) -> str:
    return text.strip().replace("（", "(").replace("）", ")").casefold()


def _request(statements: tuple[str, ...]) -> str:
    return _name("\n".join(_NEGATIVE.sub("", part) for text in statements
                           for part in paragraphs_before_examples(USER_QUOTATION.sub(" ", text))
                           if not part.lstrip().startswith(">")))


def _actual_time(text: str) -> bool:
    return any(_DURATION.search(clause) and (_CAPTURE.search(clause) or "作业" in clause)
               and (_ACTUAL.search(clause) or _WHOLE.search(clause))
               for clause in re.split(r"[，,。；;！!？?\n]", text))


def _matches(term: str, text: str) -> bool:
    key = _name(term)
    return key in text or (key in {"实际采集用时", "实际采集时长", "实际采样用时"}
                           and _actual_time(text) and _CAPTURE.search(text) is not None and not _WHOLE.search(text))


def _column(target: str, labels: list[str]) -> str | None:
    """仅允许省略无歧义的时间单位。完整列名优先，重名时不猜列。"""
    wanted = _name(target)
    matching = [label for label in labels if label == wanted]
    if not matching:
        matching = [label for label in labels if re.sub(r"\((秒|分钟|小时)\)$", "", label) == wanted]
    return matching[0] if len(matching) == 1 else None


def _personal(
    settings: Iterable[tuple[str, str, str | None]], question: str, sheet: str | None,
) -> set[str]:
    active: dict[str, str] = {}
    for scope, key, value in settings:
        if scope not in {"", "本会话", "当前会话", "本次", "本轮", "本任务", sheet}:
            continue
        if value is None:
            active.pop(key, None)
        elif _DURATION.search(key) and _matches(key, question):
            active[key] = value
    return set(active.values())


def _judge(
    question: str, labels: list[str], chosen: set[str], rules: tuple[DomainDefinition, ...], personal: set[str],
    reply: str,
) -> SemanticReview:
    measured = _actual_time(question) or bool(re.search(r"用了多久|耗时多久|用了多少秒", question))
    estimated = {name for name in labels if _PLAN.search(name) and _DURATION.search(name)}
    possible = {name for name in labels if _DURATION.search(name) and name not in estimated}
    sample = {name for name in possible if _CAPTURE.search(name)}
    whole = {name for name in possible if _WHOLE.search(name) or "作业" in name}
    if measured and chosen & estimated and not (chosen & possible):
        return _wrong("预计或计划时长不能证明实际用时。请选用实测原格，缺少依据时保留其他事实并说明缺项。")
    targets = {rule.column for rule in rules}
    origin = "本表已发布的业务定义"
    explicit_choice = bool(measured and _CHOICE.match(reply))
    if explicit_choice:
        targets = whole if _WHOLE.search(reply) else sample
        origin = "本次用户确认"
    elif personal:
        targets = personal
        origin = "本次用户约定"
    elif _WHOLE.search(question) and measured:
        if not whole:
            return SemanticReview(gap=_INCOMPLETE)
        if not (whole & chosen):
            return _wrong("用户明确要求完整作业耗时，请核对全程字段。")
        return SemanticReview()
    if targets:
        columns = {_column(target, labels) for target in targets}
        if len(columns) != 1 or None in columns:
            return SemanticReview(gap="当前原表无法唯一定位约定的字段，请核实适用范围和列名。")
        column = next(iter(columns))
        assert column is not None
        if measured and (column in estimated or column not in possible):
            return SemanticReview(gap="约定的字段无法证明实际耗时，仍需核实。")
        if column not in chosen:
            return _wrong("所选原格没有覆盖适用口径的目标字段。请核对同一工作表和版本的同列参照。")
        if not (personal or explicit_choice) and any(_name(label) in chosen and _name(label) not in question
                                for rule in rules for label in rule.excluded):
            return _wrong("所选原格包含定义中已排除的列。比较时请分别标明两个字段。")
        if rules and not (personal or explicit_choice):
            return SemanticReview(note=f"按{origin}，“{rules[0].term}”对应“{rules[0].column}”。")
        return SemanticReview(note=f"按{origin}采用所列原表字段。")
    if not measured or not (estimated or possible):
        return SemanticReview()
    if explicit_choice:
        return SemanticReview(gap=_INCOMPLETE if _WHOLE.search(reply) else "尚未核实采样时长。")
    if sample and whole and sample.isdisjoint(whole):
        return SemanticReview(gap="实际采集用时有两种可能的范围，尚待确认。", question=_QUESTION)
    if sample & chosen:
        return SemanticReview(note=_NEAR)
    if (sample or whole) and not (sample | whole) & chosen:
        return _wrong("所选原格没有覆盖用时，请核对时长列。")
    if chosen & possible:
        return SemanticReview(note="仅确认原表标明的用时范围。")
    return SemanticReview(gap="资料不足以确认实际用时。")


async def review_semantics(
    decision: TaskAnswerDeclaration, rows: Mapping[str, ReadRow | None], statements: tuple[str, ...],
    observations: tuple[TaskObservation, ...], reader: DefinitionReader | None,
    settings: tuple[tuple[str, str, str | None], ...] = (),
) -> SemanticReview:
    """只对已通过原件校验的选格加载口径。每次交付重新读取，跨来源不共享匹配结果。"""
    if not statements or not decision.citation_ids:
        return SemanticReview()
    question = _request(statements)
    reply = _request(statements[-1:]) if len(statements) > 1 else ""
    personal = settings or tuple(setting_sequence(statements))
    loaded: dict[DefinitionScope, tuple[DomainDefinition, ...]] = {}
    results: list[SemanticReview] = []
    for ref in decision.citation_ids:
        row = rows.get(ref)
        if row is None:
            continue
        source = row.source
        selected = {q.text for q in decision.direct_quotes if q.citation_id == ref}
        if not selected:
            continue
        labels = [_name(header.partition(" · ")[2]) for header in row.headers.values()]
        chosen = {_name(header.partition(" · ")[2]) for header in row.headers.values() if header in selected}
        rules: tuple[DomainDefinition, ...] = ()
        if reader and source.space_ref:
            scope = DefinitionScope(source.space_ref, source.source_ref, source.source_version_ref)
            if scope not in loaded:
                loaded[scope] = await reader.published(scope)
            rules = tuple(rule for rule in loaded[scope] if _applicable(rule, source)
                          and any(_matches(term, question) for term in [rule.term, *rule.aliases]))
        # 同行还有用户明确追问的地点时，澄清用时不能顺带丢失已能确认的事实。
        if _actual_time(question) and _LOCATION.search(question):
            positions = _POSITION.intersection(labels)
            if not positions:
                results.append(SemanticReview(gap="当前原表尚未核实保存位置。"))
            elif not positions.intersection(chosen):
                return _wrong("用户还询问了保存位置，请保留同一条记录中的位置原格。")
        results.append(_judge(question, labels, chosen, rules, _personal(personal, question, source.sheet), reply))
    if _actual_time(question) or re.search(r"用了多久|耗时多久|用了多少秒", question):
        for labels, chosen in duration_evidence(observations, set(decision.citation_ids) - rows.keys()):
            if not labels:
                results.append(SemanticReview(gap="本轮附件缺少可核对的时长表头，实际用时尚未核实。"))
            else:
                review = _judge(question, labels, chosen, (), _personal(personal, question, None), reply)
                if (isinstance(decision, TaskFinish) and _CLAIM.search(decision.answer)
                        and (review.note == _NEAR or review.gap)):
                    return _wrong("请按来源标明采样时长。不能把环节用时写成完整作业的实测结果。")
                results.append(review)
    return SemanticReview(
        issue=next((r.issue for r in results if r.issue), None),
        question=next((r.question for r in results if r.question), ""),
        note=" ".join(dict.fromkeys(r.note for r in results if r.note)),
        gap=" ".join(dict.fromkeys(r.gap for r in results if r.gap)),
    )
