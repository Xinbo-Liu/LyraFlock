"""对照当前任务的明确问项、实际交付段落和本轮原文。"""

import re
from dataclasses import dataclass

from agent_contracts.tasks.models import SourceCitation, TaskFinish, TaskValidationIssue
from app.application.answers.attachment_coverage import complete_read
from app.application.answers.checks import check_gap
from app.application.answers.citations import AnswerCitation, answer_prose_blocks
from app.application.answers.evidence import AnswerEvidence
from app.application.answers.request_items import RequestItem
from app.policies.markdown_output import SOURCE_CITATION_PATTERN

_UNKNOWN = re.compile(r"未(?:能|有|经)?(?:查明|查到|找到|检索|确认|核实|核对|取得|知)"
                      r"|不详|不明|缺证|待核|无法|尚缺|不足")
_ABSENT = re.compile(r"没有|不存在|未(?:见|记载|记录|提供|列出|列明|收录)"
                     r"|无(?:此|该|相关|对应)?(?:项|列|记录|数据)|[：:]无")
_PHRASES = re.compile(r"[^。！？；，,、\n]+")
_NON_ANSWER = re.compile(r"^[\s：:、*#_\-·“”‘’\[\]()（）]*$")


@dataclass(frozen=True, slots=True)
class Coverage:
    gap: str = ""
    notes: tuple[str, ...] = ()
    issue: TaskValidationIssue | None = None


def _issue(code: str, name: str, detail: str) -> Coverage:
    return Coverage(issue=TaskValidationIssue(code=code, field="answer", message=f"请核对「{name}」。{detail}"))


def _table(source: SourceCitation) -> bool:
    return bool(source.sheet or (source.source_label or "").lower().endswith(".xlsx"))


def _complete_scope(evidence: AnswerEvidence, selected: set[str], *, table: bool,
                    attachment_refs: tuple[str, ...]) -> bool:
    """只有一个可定位的已读原件才能证明其范围内未见某字段。检索片段和单行均不足。"""
    reads = [o for o in evidence.observations if o.tool_ref in {"knowledge.read", "attachment.read"}
             and o.status == "success" and o.reading_coverage]
    windows = [w for o in reads for w in o.reading_coverage]
    sources = [c for o in reads for c in o.citations]
    if (len({(c.source_ref, c.source_version_ref) for c in sources}) != 1
            or not selected.intersection(c.citation_id for c in sources)
            or any(o.limitations or o.required_disclosures or not o.citations for o in reads)
            or any(c.requires_context or not c.quote or c.interpretation for c in sources)
            or len({(w.reading_ref, w.total_units) for w in windows}) != 1 or not complete_read(windows)):
        return False
    if attachment_refs and set(attachment_refs) != {ref for ref, _ in evidence.attachments}:
        return False
    if any(o.tool_ref == "attachment.read" for o in reads):
        return (len(evidence.attachments) == 1 and all(a.complete_text and not a.has_images
                for a in evidence.attachments.values()) and (not table or all(map(_table, sources))))
    return not table or all(c.sheet for c in sources)


def _term(item: RequestItem, items: tuple[RequestItem, ...]) -> str:
    # 同名事项必须保留主体，单一指标允许正文省去共用主体或把计数写作“报名 120 人”。
    if any(other != item and other.field == item.field for other in items):
        return item.name
    field = item.field
    if field.endswith(("人数", "方式", "时间")) and len(field) >= 4:
        return field[:-2]
    return field


def _present(term: str, text: str) -> bool:
    """只认作者提交的陈述，空标签、疑问或缺证说明不能算作已答。"""
    if term not in text:
        return False
    return any(term in value and not _UNKNOWN.search(value) and not _NON_ANSWER.fullmatch(value.replace(term, ""))
               for value in _PHRASES.findall(text))


def _supported(term: str, passage: str, source: SourceCitation) -> bool:
    original = source.quote or source.interpretation or ""
    if source.source_ref == "system_clock" and original and original in passage:
        return term.endswith("日期") or term.endswith("星期") and bool(re.search(r"星期[一二三四五六日天]", passage))
    if not _present(term, passage) or not _present(term, original):
        return False
    negative = any(_ABSENT.search(p) for p in _PHRASES.findall(passage) if term in p)
    return any(bool(_ABSENT.search(p)) == negative for p in _PHRASES.findall(original) if term in p)


def review_coverage(
    decision: TaskFinish, items: tuple[RequestItem, ...], evidence: AnswerEvidence,
    body: str, markers: tuple[AnswerCitation, ...], *, request_fix: bool, statements: tuple[str, ...],
    attachment_refs: tuple[str, ...],
) -> Coverage:
    """先纠正漏答。确实没有可核原文时沿用部分交付，不以提案是否登记 checks 为准。"""
    if not items:
        return Coverage(gap=check_gap(decision.checks))
    checked = [c for c in decision.checks if not c.quotes]
    prose = "\n".join(SOURCE_CITATION_PATTERN.sub("", t) for _, t in answer_prose_blocks(body, headings=False))
    bound = [(body[slice(*m.passage)], evidence.citations[m.reference]) for m in markers]
    selected = {m.reference for m in markers}
    originals = [c for c in evidence.citations.values() if not c.requires_context]
    missing: list[str] = []
    notes: list[str] = []
    for item in items:
        term = _term(item, items)
        empty = [c for c in checked if c.name in {item.name, item.field}]
        checked = [c for c in checked if c not in empty]
        if item.kind == "excluded":
            if term in prose or any(term in text for text in decision.limitations):
                return _issue("answer_item_excluded", item.name, "用户已排除此项，请移除有关内容和缺项提示。")
            continue
        if item.kind == "optional":
            continue
        original = any(_present(term, c.quote or c.interpretation or "") for c in originals
                       if not item.table or _table(c))
        if not empty and any(_supported(term, passage, source) for passage, source in bound
                             if not item.table or _table(source)):
            continue
        if not item.table and not empty and _present(term, prose) and any(
                p in prose and re.search(rf"{re.escape(term)}\s*(?:[：:]|为|是(?!多少|什么))\s*[\w]+", p)
                for text in statements[1:] for p in _PHRASES.findall(text) if term in p):
            continue
        claims = tuple(p for text in (prose, *decision.limitations) for p in _PHRASES.findall(text) if term in p)
        if (item.kind == "conditional" and not any(term in (c.quote or "") for c in originals)
                and all(_ABSENT.search(p) or _UNKNOWN.search(p) for p in claims)
                and _complete_scope(evidence, selected, table=item.table, attachment_refs=attachment_refs)):
            notes.append(f"已读完所选{'表格' if item.table else '资料'}的可读内容，未见{item.name}记录。")
            continue
        explained = empty or any(_UNKNOWN.search(p) for p in claims)
        if _present(term, prose) or any(_ABSENT.search(p) and not _UNKNOWN.search(p) for p in claims):
            return _issue("answer_item_unsupported", item.name,
                          "结论须与对应原文在同段绑定。未查明不能写作没有，请补读或明确说明未核实。")
        if original or request_fix and not explained:
            return _issue("answer_item_missing", item.name,
                          "请补查并逐项回答，标注相应原文。仍无依据时明确说明未核实，保留已有结论，不要求用户补事实。")
        if item.kind == "conditional":
            missing.append(f"尚未查明所选资料中是否有{item.name}记录。")
        else:
            missing.append(f"尚未核实{item.name}。")
    return Coverage(gap=" ".join(filter(None, (check_gap(tuple(checked)), *missing))), notes=tuple(notes))


def unavailable_issue(evidence: AnswerEvidence) -> TaskValidationIssue | None:
    """无读取权限、执行中断和待消歧不是缺证。控制工具纠错也不构成资料读取失败。"""
    for item in evidence.observations:
        if item.tool_ref.startswith("task.prepare_"):
            continue
        if item.status == "needs_input" or item.data.get("query_status") in (
            "disambiguation_required", "conflicting_evidence",
        ):
            return TaskValidationIssue(code="answer_scope_ambiguous", field="answer",
                                       message="来源尚未确定，请先消歧或就范围提问。")
        if (item.status in {"unavailable", "rejected"}
                or item.data.get("adopted_child_status") in ("failed", "blocked", "waiting_input")):
            return TaskValidationIssue(code="answer_source_unavailable", field="answer",
                                       message="读取未成功。请核对可用范围和失败原因，不得将故障或拒绝访问当作没有记录。")
    return None
