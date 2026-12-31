"""协作交付中的可确定约束与缺项标注。"""

import re
from datetime import date
from heapq import merge

from agent_contracts.tasks.models import TaskValidationIssue
from app.schemas.collaboration import BranchSummary

# 仅检查同一行紧邻出现的、明确的公历日期与星期。相对日期没有可靠时区时不可擅自换算。
_DAY = r"(?<!\d)(?P<y>\d{4})[年./-](?P<m>\d{1,2})[月./-](?P<d>\d{1,2})(?!\d)(?:日|号)?"
_WEEK = r"(?:星期|周|礼拜)(?P<w>[一二三四五六日天])"
_JOIN = r"[ \t]*[（(，,、]?[ \t]*(?:即|是|为|也就是)?[ \t]*"
_FORWARD = re.compile(_DAY + _JOIN + r"(?:本|下|这)?" + _WEEK)
_BACKWARD = re.compile(_WEEK + _JOIN + _DAY)


def calendar_issue(text: str, *, quoted: tuple[tuple[int, int], ...] = ()) -> TaskValidationIssue | None:
    """核对作者断言的公历日期和星期。quoted 按原文区间标明有出处的逐字引文。"""
    # 日期中的局部加粗不改变读数。引文边界与正文使用同一套显示偏移。
    if "**" in text:
        quoted = tuple((left - 2 * text.count("**", 0, left), right - 2 * text.count("**", 0, right))
                       for left, right in quoted)
        text = text.replace("**", "")
    offset = 0
    for line_no, line in enumerate(text.splitlines(keepends=True), 1):
        start = offset
        offset += len(line)
        # 只有同时横跨前后两组的配对才是并列日程中的串项。单独追加的断言仍须核对。
        end = 0
        pairs = merge(_FORWARD.finditer(line), _BACKWARD.finditer(line), key=lambda item: item.start())
        following = next(pairs, None)
        while following is not None:
            pair = following
            following = next(pairs, None)
            if pair.start() < end and following is not None and following.start() < pair.end():
                continue
            end = pair.end()
            if any(left <= start + pair.start() and start + end <= right for left, right in quoted):
                continue
            if line[:pair.start("y")].rstrip().rstrip("：:").rstrip().endswith(("农历", "阴历")):
                continue
            try:
                given = date(int(pair["y"]), int(pair["m"]), int(pair["d"]))
            except ValueError:
                correct = "该日期不存在。"
            else:
                label = "一二三四五六日"[given.weekday()]
                if label == pair["w"].replace("天", "日"):
                    continue
                correct = f"{given.isoformat()} 是星期{label}。"
            return TaskValidationIssue(
                code="calendar_mismatch", field="answer", line_number=line_no,
                message=correct + "请核对日期。引用错误原文请绑定逐字引文，或直接更正。相对日期可保留原说法。",
            )
    return None


def delivery_limits(branch: BranchSummary | None) -> tuple[str, ...]:
    """缺项写入已有公开限制，下载和复制沿用同一结果，不依赖模型主动披露。"""
    if not branch or not branch.omissions:
        return ()
    return ("部分交付。未纳入" + "、".join(branch.omissions) + "。结论仅覆盖已完成的步骤。",)
