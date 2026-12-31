"""核对文档声明绑定的原始数量与最终正文，不解析用户写作意图。"""

import re
from dataclasses import dataclass
from unicodedata import normalize

from agent_contracts.foundation.strict_json import dumps_canonical_json, loads_strict_json
from agent_contracts.tasks.models import TaskValidationIssue
from agent_contracts.tasks.outputs import DOCUMENT_COUNT_SOURCE_MAX_CHARS, DocumentCount, DocumentPlan
from app.application.answers.instructions import USER_CLAUSE
from app.policies.markdown_output import document_heading_spec, document_paragraphs, markdown_literal

# 原文的结构量只供绑定与查漏。不能凭数值或单位推断用途、作用范围或用户同意。
_NUMBER = re.compile(r"[0-9]+(?:[.,][0-9]+)*|[零〇一二两三四五六七八九十百千万亿]+")
_DIGITS = str.maketrans("零〇一二两三四五六七八九", "001223456789")


def _integer(token: str) -> int | None:
    """无损识别十进制数和常用汉字整数，拒绝小数片段、未识别的组合或超长输入。"""
    if len(token) > 12:
        return None
    word = token.translate(_DIGITS)
    if word.isdecimal():
        return int(word)
    total, scale, digit = 0, 100_000, 0
    for ch in word:
        if ch.isdecimal():
            if digit:
                return None
            digit = int(ch)
            continue
        unit = {"十": 10, "百": 100, "千": 1000, "万": 10000}.get(ch)
        if unit is None or unit >= scale or not digit and (total or unit != 10):
            return None
        total += unit * (digit or 1)
        scale, digit = unit, 0
    return total + digit


def _structural_unit(token: re.Match[str]) -> str | None:
    """同一套单位识别用于查漏和绑定。只识别维度，不解释计数范围。"""
    # 单次看不到比可绑定原话更远的单位。密集数字输入不重复切分整段原文。
    suffix = token.string[token.end():token.end() + DOCUMENT_COUNT_SOURCE_MAX_CHARS].lstrip()
    unit = suffix.removeprefix("个").lstrip()
    if unit.startswith(("节", "章节")):
        return "sections"
    if unit.startswith(("段", "自然段")):
        return "paragraphs"
    if suffix and suffix[0].isalpha():
        word = suffix.partition(" ")[0].rstrip(".,;:!?").casefold()
    else:
        start = max(0, token.start() - DOCUMENT_COUNT_SOURCE_MAX_CHARS)
        before = token.string[start:token.start()].rstrip(" (").casefold().split()
        word = before[-1] if before else ""
    return next((name for name in ("sections", "paragraphs") if word in (name, name[:-1])), None)


def unaddressed_counts(
    plan: DocumentPlan, statements: tuple[str, ...], background: tuple[str, ...] = (),
) -> str:
    """查找提纲未涉及的结构维度。原文也可能描述背景或近似值，不能据此补写要求。"""
    covered = {rule.kind.partition("_")[0] for rule in plan.counts}
    if len(covered) == 2:
        return ""
    # 明列的主节标题也能逐项对照。不能用标题数量代替段数或充当已确认的定量要求。
    headings = sum(document_heading_spec(h)[0] in (None, "h2") for h in plan.headings)
    # 只忽略智能体标出的完整原话分句，防止从多个相同数量中抹掉另一个输出要求。
    ignored = set(background)
    if ignored:
        statements = tuple(USER_CLAUSE.sub(
            lambda part: " " + part[2] if part[1].strip() in ignored else part[0], text,
        ) for text in statements)
    units = {unit for text in statements for m in _NUMBER.finditer(normalize("NFKC", text))
             if (value := _integer(m[0])) and (unit := _structural_unit(m))
             and (unit != "sections" or value != headings)}
    return "、".join(label for key, label in (("sections", "节数"), ("paragraphs", "段数"))
                    if key in units and key not in covered)


def _bound(count: DocumentCount, statements: tuple[str, ...]) -> bool:
    """要求同一条用户输入既有原话又有完整数值，禁止从更大数字中截字。"""
    for text in statements:
        if count.source not in text:
            continue
        body = normalize("NFKC", text)
        excerpt = normalize("NFKC", count.source)
        spans = {m.start(): m.end() for m in _NUMBER.finditer(body) if _integer(m[0]) == count.value}
        if not spans:
            continue
        possible = [m.start() for m in _NUMBER.finditer(excerpt)
                    if _integer(m[0]) == count.value and _structural_unit(m) == count.kind.partition("_")[0]]
        if any(spans.get(m.start() + pos, len(body) + 1) <= m.end()
               for m in re.finditer(re.escape(excerpt), body) for pos in possible):
            return True
    return False


def structure(plan: DocumentPlan | None) -> tuple[str, tuple[str, ...], tuple[tuple[str, str, int], ...]]:
    """只比较已受理的结构，不限制原话取自哪一个等价的文字区间或要求排列次序。"""
    if plan is None:
        return "", (), ()
    return plan.title, plan.headings, tuple(sorted((r.kind, r.heading or "", r.value) for r in plan.counts))


def document_summary(plan: DocumentPlan | None) -> str:
    """将用户需要确认的范围完整列出，避免让模型代写审批内容。"""
    if plan is None:
        return "只在会话中回复，不生成文件"
    items = ["《" + plan.title + "》"]
    if plan.headings:
        items.append("、".join(plan.headings))
    for rule in plan.counts:
        if rule.kind == "sections":
            items.append(f"共 {rule.value} 节")
        elif rule.kind == "paragraphs_per_section":
            items.append(f"每节 {rule.value} 段")
        else:
            items.append(f"{rule.heading or '全文'} {rule.value} 段")
    return "，".join(items)


def _paragraph_bounds(plan: DocumentPlan) -> tuple[int, int | None]:
    """从已声明的主节数、通用段数及单节例外求下界。主节数量未知时不从标题列表猜测。"""
    sections = next((c.value for c in plan.counts if c.kind == "sections"), None)
    each = next((c.value for c in plan.counts if c.kind == "paragraphs_per_section"), 0)
    specific = [c.value for c in plan.counts if c.heading]
    required = sections or max(len(specific), int(bool(each)))
    minimum = sum(specific) + max(0, required - len(specific)) * each
    return minimum, sections


def confirm_count_scope(plan: DocumentPlan) -> bool:
    """全文和每节段数无法相互印证时，先确认范围。例如前言也可计入全文而没有所属章节。"""
    total = next((c.value for c in plan.counts if c.kind == "paragraphs" and not c.heading), None)
    if total is None:
        return False
    minimum, sections = _paragraph_bounds(plan)
    if any(c.kind == "paragraphs_per_section" for c in plan.counts):
        return sections is None or total != minimum
    # 全文段数少于节数，至少一节会没有正文段落。列表等结构也可能符合要求，不自行改成每节段数。
    return sections is not None and total < sections


@dataclass(frozen=True, slots=True)
class DocumentSections:
    """结构确定时，模型按节交稿。键绑定原计划中的标题，绝不从一串段落猜测分组。"""

    title: str
    entries: tuple[tuple[str, str, int], ...]

    @classmethod
    def from_plan(cls, plan: DocumentPlan) -> "DocumentSections | None":
        """只接管完整的单层提纲。可有前言、嵌套层级或未声明各节篇幅时沿用 Markdown。"""
        minimum, count = _paragraph_bounds(plan)
        if not count or not minimum or confirm_count_scope(plan):
            return None
        headings = [document_heading_spec(h) for h in plan.headings]
        if headings and headings[0] in ((None, plan.title), ("h1", plan.title)) and len(headings) == count + 1:
            headings.pop(0)
        labels = [title for level, title in headings if level in (None, "h2")]
        if len(headings) != count or len(set(labels)) != count:
            return None
        each = next((c.value for c in plan.counts if c.kind == "paragraphs_per_section"), 0)
        overrides = {c.heading: c.value for c in plan.counts if c.heading}
        if not overrides.keys() <= set(labels) or not each and len(overrides) != count:
            return None
        if any(c.kind == "paragraphs" and not c.heading and c.value != minimum for c in plan.counts):
            return None
        return cls(plan.title, tuple((f"s{i}", h, overrides.get(h, each)) for i, h in enumerate(labels, 1)))

    def schema(self) -> str:
        """同一份分节映射用于请求和回执核对，不把标题文字当 JSON 字段名。"""
        fields = {key: {"type": "array", "items": {"type": "string"}, "minItems": count, "maxItems": count}
                  for key, _, count in self.entries}
        return dumps_canonical_json({"type": "object", "properties": fields, "required": list(fields),
                                     "additionalProperties": False})

    def render(self, raw: str) -> str:
        """只组装明确归属的整段。缺段由定稿核验逐节反馈，不能以数组长度冒充可读段数。"""
        data = loads_strict_json(raw)
        if not isinstance(data, dict) or data.keys() != {key for key, _, _ in self.entries}:
            raise ValueError("document_section_keys_invalid")
        blocks = ["# " + markdown_literal(self.title)]
        assigned = []
        for key, label, _ in self.entries:
            paragraphs = data[key]
            if not isinstance(paragraphs, list):
                raise ValueError("document_section_invalid")
            blocks.append("## " + markdown_literal(label))
            for text in paragraphs:
                if not isinstance(text, str) or not text.strip() or text.splitlines() != [text]:
                    raise ValueError("document_paragraph_invalid")
                blocks.append(text)
            assigned.append((label, len(paragraphs)))
        body = "\n\n".join(blocks)
        if document_paragraphs(body)[1] != tuple(assigned):
            raise ValueError("document_section_structure_invalid")
        return body


def document_count_issue(
    plan: DocumentPlan, statements: tuple[str, ...], body: str | None = None,
) -> TaskValidationIssue | None:
    """声明和定稿均核对原始条款。定稿仅反馈未满足的结构，不代写内容。"""
    if not plan.counts:
        return None
    for index, rule in enumerate(plan.counts):
        if not _bound(rule, statements):
            return TaskValidationIssue(code="document_count_unbound", field="document.counts", index=index,
                message="请核对这条声明的数量及单位，按原话提交完整节数或段数。"
                        "篇幅和风格沿用原请求，不转换为结构数量。范围不明时请澄清。")
    minimum, declared = _paragraph_bounds(plan)
    if (declared is not None and sum(1 for c in plan.counts if c.heading) > declared
            or any(c.kind == "paragraphs" and c.heading is None and c.value < minimum for c in plan.counts)):
        return TaskValidationIssue(code="document_count_conflict", field="document.counts",
            message="章节和段数要求互相冲突，请重新核对原始范围。用户要求确有冲突时先澄清。")
    if body is None:
        return None
    total, sections = document_paragraphs(body)
    specific = {rule.heading for rule in plan.counts if rule.heading}
    for index, rule in enumerate(plan.counts):
        gap = ""
        if rule.kind == "sections":
            if len(sections) != rule.value:
                gap = f"要求 {rule.value} 节，正文有 {len(sections)} 节"
        elif rule.kind == "paragraphs_per_section":
            wrong = [f"第 {i} 节有 {n} 段" for i, (label, n) in enumerate(sections, 1)
                     if label not in specific and n != rule.value]
            if not sections or wrong:
                gap = f"每节要求 {rule.value} 段，" + ("、".join(wrong[:8]) if wrong else "尚无主节标题")
        else:
            matched = [n for label, n in sections if label == rule.heading] if rule.heading else [total]
            if len(matched) != 1:
                gap = "单节要求未能对应唯一的主节标题"
            elif matched[0] != rule.value:
                gap = f"要求 {rule.value} 段，实际有 {matched[0]} 段"
        if gap:
            return TaskValidationIssue(code="document_count_mismatch", field="document.counts", index=index,
                                       message=gap + "。请只修正不符部分。正文段落用空行隔开。")
    return None
