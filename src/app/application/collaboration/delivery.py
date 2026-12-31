"""协作交付中的可确定约束与缺项标注。"""

import re
from datetime import date

from agent_contracts.tasks.models import TaskValidationIssue
from app.schemas.collaboration import BranchSummary

# 仅检查同一行紧邻出现的、明确的公历日期与星期。相对日期没有可靠时区时不可擅自换算。
_DAY = r"(?<!\d)(?P<y>\d{4})[年./-](?P<m>\d{1,2})[月./-](?P<d>\d{1,2})(?!\d)(?:日|号)?"
_WEEK = r"(?:星期|周|礼拜)(?P<w>[一二三四五六日天])"
_JOIN = r"[ \t]*[（(，,、]?[ \t]*(?:即|是|为|也就是)?[ \t]*"
_FORWARD = re.compile(_DAY + _JOIN + r"(?:本|下|这)?" + _WEEK)
_BACKWARD = re.compile(_WEEK + _JOIN + _DAY)


def calendar_issue(text: str) -> TaskValidationIssue | None:
    """不改写模型原句。明确日期与星期冲突时要求原步骤自行核对，禁止把冲突传给下游。"""
    for line_no, line in enumerate(text.splitlines(), 1):
        # 已声明的引文由调用方按实际范围遮去。纠错说明只约束紧邻的原文日期。
        for sentence in re.split("[。！？!?；;]", line.replace("**", "")):
            for pair in (*_FORWARD.finditer(sentence), *_BACKWARD.finditer(sentence)):
                before = sentence[:pair.start()].rstrip()
                after = sentence[pair.end():].lstrip("）),， ").split("，", 1)[0]
                if before.endswith(("农历", "阴历")):
                    continue
                if before.startswith("原文") and after.endswith(("有误", "错误", "不一致")):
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
                    message=correct + "请核对用户的原始要求。若只说了相对日期且并未要求换算，请保留原说法。",
                )
    return None


def delivery_limits(branch: BranchSummary | None) -> tuple[str, ...]:
    """缺项写入已有公开限制，下载和复制沿用同一结果，不依赖模型主动披露。"""
    if not branch or not branch.omissions:
        return ()
    return ("部分交付。未纳入" + "、".join(branch.omissions) + "。结论仅覆盖已完成的步骤。",)
