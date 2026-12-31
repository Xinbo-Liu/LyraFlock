"""按用户输入顺序识别明确的并列问项、附加条件与范围修订。"""

import re
from dataclasses import dataclass
from typing import Literal

from app.application.answers.instructions import USER_CLAUSE, USER_QUOTATION, paragraphs_before_examples, review_prose

type Kind = Literal["required", "conditional", "optional", "excluded"]


@dataclass(frozen=True, slots=True)
class RequestItem:
    """name 保留用户短语，条件仅识别明确的资料存在性判断。"""

    name: str
    kind: Kind
    table: bool = False

    @property
    def field(self) -> str:
        return self.name.rsplit("的", 1)[-1]


_ACTION = re.compile(r"^(?:请问|请|再|并|同时|还要|另外|也|分别|逐项|逐一|都|必须|务必|需要|仍需|重新|恢复)*"
                     r"(?P<only>只需|只要|只|仅需|仅)?"
                     r"(?:核对|核实|查明|查询|查一下|回答|提供|列出|列明|列|给出|说明|注明|报告|提取|补充|附上|查"
                     r"|告诉我|想知道|展示|加上)")
_ONLY = re.compile(r"^(?:请)?(?P<only>只要|只需|仅需)")
_QUESTION = re.compile(r"(?:具体|分别|各)?(?:是|为|有)?(?:多少.{0,6}|什么|谁|哪[位个里天]"
                       r"|几[年月日时层人件米]|如何|怎样|呢)$")
# 去掉疑问词后仍以动态助词或介词收尾的是动作短语，不能直接当成表头或字面字段。
_PREDICATE = re.compile(r"(?:了|着|过|在|于|到|给|往|需要)$")
_REMOVE = re.compile(r"^(?:请|并|先)?(?:撤回|撤销|取消|去掉|删除|排除|忽略|不再|不要|不用|无需|不必|不含|别)")
_OPTION = re.compile(r"(?:是?可选项?|选填|不强制|非必需|可(?:以)?(?:作为|当作|作)?补充|有空再[查列]|可不[查列])$")
_IF = re.compile(r"^(?:如(?:果)?|若)?(?P<scope>(?:指定|该|本|这张)?(?:表格?|附件|文件|材料|资料|原文)[中里内]?)?"
                 r"(?:如(?:果)?|若)?(?:有|存在|包含|记录了)(?P<name>.+?)(?:的数据|的记录|记录|这一项)?"
                 r"(?:的话)?(?:就|则|再|也|请)(?:请|也|一并|再)?(?:附上|补充|给出|列出|核实|提供|说明|写上)$")
_WRITING = re.compile(r"^(?:请你?|帮我|给我|试着)*(?:根据.{1,18})?(?:写|撰写|续写|创作|编写|改写|润色"
                      r"|翻译|举例|例如|示例|假设|引用|假如|比如|原文[：:])")
_NAME = re.compile(r"[\w+./%（）() \-]{1,64}")
_NUMBER = re.compile(r"^(?:\d+[.、)）]|[（(]\d+[)）]|[-*])\s*")


def _names(text: str) -> list[str]:
    """只接受能逐项定位的短字段，不把说明性从句当成事项名。"""
    text = re.sub(r"(?:这一项|这项|的要求|的核查|的查询|的答案|的数值)$", "", text).strip()
    parts = [x.strip() for x in re.split(r"、|以及|和|与|及", text)]
    if any(not _NAME.fullmatch(x) or x.endswith("的") or x.startswith(("怎么", "能否", "是否", "为什么", "相对于"))
           for x in parts):
        return []
    return [x for x in parts if x not in {"依据", "各自依据", "各自的依据", "来源", "出处", "如下", "以下各项",
                                           "资料", "材料", "附件", "表格", "原文", "文件", "算式", "公式"}
            and not x.endswith(("脚注", "引用"))]


def requested_items(statements: tuple[str, ...]) -> tuple[RequestItem, ...]:
    """只对明确多问启动独立覆盖检查。消息历史、助手建议和工具返回都不参与。"""
    items: dict[str, RequestItem] = {}

    def put(name: str, kind: Kind, *, table: bool = False) -> None:
        if suffix := re.search(r"[（(](可选|选填|非必需)[)）]$", name):
            name = name[:suffix.start()].strip()
            if not name:
                return
            if kind == "required":
                kind = "optional"
        matching = [old for old in items if old.rsplit("的", 1)[-1] == name]
        if len(matching) == 1:
            name = matching[0]
        items[name] = RequestItem(name, kind, table)

    for message in statements:
        text = USER_QUOTATION.sub(" ", review_prose(message))
        text = re.sub(r"((?:如(?:果)?|若)[^，。！？,\n]{1,48}有[^，。！？,\n]{1,32})[，,]\s*(?=请|就|则)", r"\1", text)
        for paragraph in paragraphs_before_examples(text):
            listed = False
            for raw, punctuation in USER_CLAUSE.findall(paragraph):
                clause = raw.strip()
                if not clause or clause.startswith(">"):
                    continue
                if _WRITING.match(clause) and not clause.endswith(("报告", "报表", "核查表")):
                    break
                numbered = _NUMBER.match(clause)
                if numbered:
                    clause = clause[numbered.end():]
                if change := re.fullmatch(r"(?:请)?(?:把|将)?(.{1,64}?)(?:更正为|改为|改成|换成)(.+)", clause):
                    if old := _names(change[1]):
                        for name in old:
                            put(name, "excluded")
                        for name in _names(change[2]):
                            put(name, "required")
                    continue
                if condition := _IF.match(clause):
                    for name in _names(condition["name"]):
                        put(name, "conditional", table="表" in (condition["scope"] or ""))
                    continue
                kind: Kind = "required"
                if remove := _REMOVE.match(clause):
                    kind, clause = "excluded", clause[remove.end():]
                elif withdrawn := re.search(r"(?:不需要|不用|不要|不查|撤回|取消)(?:了)?$", clause):
                    kind, clause = "excluded", clause[:withdrawn.start()]
                elif option := _OPTION.search(clause):
                    kind, clause = "optional", clause[:option.start()]
                elif clause.startswith(("可选：", "可选:", "可选项：")):
                    kind, clause = "optional", re.sub(r"^可选项?[：:]", "", clause)
                action = _ACTION.match(clause) or _ONLY.match(clause)
                if action:
                    clause = clause[action.end():].strip(" ：:")
                    listed = not clause or clause in {"以下", "以下各项", "如下"}
                question = _QUESTION.search(clause)
                if question:
                    clause = clause[:question.start()].strip()
                    if question[0].startswith(("多少", "什么", "谁", "哪", "几")) and _PREDICATE.search(clause):
                        continue
                elif (not action and kind == "required"
                      and not (listed and numbered or "？" in punctuation or "?" in punctuation)):
                    continue
                names = _names(clause)
                if action and action["only"] and names:
                    for name in items:
                        if name not in names:
                            items[name] = RequestItem(name, "excluded")
                for name in names:
                    put(name, kind)
    return tuple(items.values()) if len(items) > 1 else ()


def table_instructions(statements: tuple[str, ...], items: tuple[RequestItem, ...]) -> tuple[str, ...]:
    """原行校验只要求必选列。条件列依据阅读范围另核，已撤回的短语不再要求选列。"""
    mask = {item.name for item in items if item.kind != "required"}
    if not mask:
        return statements
    names = sorted((item.name for item in items), key=len, reverse=True)
    pattern = re.compile("|".join(map(re.escape, names)))
    return tuple(pattern.sub(lambda m: " " if m[0] in mask else m[0], s) for s in statements)
