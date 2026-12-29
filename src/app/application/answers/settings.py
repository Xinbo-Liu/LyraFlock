"""为同会话历史检索生成候选键，保留显式单位和期间。"""

import re
import unicodedata
from collections.abc import Iterable, Iterator

from pydantic import JsonValue

from app.application.answers.instructions import FIELD_SETTING, USER_QUOTATION, user_instructions

PERIOD = re.compile(r"(?<!\d)((?:19|20)\d{2})\s*年(?:度)?\s*"
                     r"(第?[一二三四1-4]季度|上半年|下半年|\d{1,2}月(?:\d{1,2}日)?)?")
_QUARTER = str.maketrans("一二三四", "1234")
_FIELD_NAME = re.compile(r"[\w·-]{1,80}")
_WITHDRAW = re.compile(r"(?:撤回|撤销|取消|作废)(.+)|(.+?)(?:已撤回|已撤销|已取消|作废)")
_INTRO = re.compile(r"^(?:请(?:记住|记下|问|告诉我)?|更正|修正|记住|记下|按(?:照)?|沿用|将|把)[，,：:\s]*")
_SCOPE_END = re.compile(r"(?:本次|此次|(?:此前|之前|原先|已经?)?(?:约定|设定|规定))$")
_ASK_END = re.compile(r"(?:分别)?(?:是什么|是多少|有哪些|有什么变化|如何设定|怎么定|呢)$")
_RECALL = re.compile(r"约定|设定|采用的|沿用|此前|之前")


def period_name(match: re.Match[str]) -> str:
    """保留明确的年、季度、半年或月日，不从编号和展示年份推断核查期间。"""
    return match[1] + re.sub(r"\d+", lambda m: str(int(m[0])), (match[2] or "").lstrip("第").translate(_QUARTER))


def _reference(text: str, scope: str) -> tuple[str, str]:
    """显式的属格确定范围，后续并列字段继承同一句的范围。"""
    text = _INTRO.sub("", text.strip(), count=1)
    named, separator, label = text.rpartition("的")
    if separator:
        return _SCOPE_END.sub("", named), label
    return scope, text


def setting_key(scope: str, field: str) -> str:
    return unicodedata.normalize("NFKC", f"setting/{scope}/{field}").casefold()


def requested_agreements(text: str) -> set[str]:
    """取问题中明示的字段与范围；每一个键只用于回读原消息。"""
    wanted: set[str] = set()
    for clause in re.split(r"[，,。；;？！?!\n]", USER_QUOTATION.sub(" ", text)):
        if not (_ASK_END.search(clause.strip()) or _RECALL.search(clause)):
            continue
        scope, names = _reference(_ASK_END.sub("", clause.strip()), "")
        if scope and not _FIELD_NAME.fullmatch(scope):
            continue
        scopes = {scope} if scope and scope not in {"本项目", "该项目"} else {""}
        # 同一字段的显式名称可能位于约定标记之前。仅形成检索键，仍需匹配原登记范围。
        fields = _RECALL.split(names, maxsplit=1)[0] or names
        for field in re.split(r"[、和及与]", fields) + [fields, names]:
            if _FIELD_NAME.fullmatch(field):
                wanted.update(setting_key(s, field) for s in scopes)
    return wanted


def matches_setting(key: str, requested: set[str], text: str) -> bool:
    """在本次请求中回查登记时的原名，两个不同主体不能仅因同一字段而合并。"""
    if key in requested:
        return True
    _, name, field = key.split("/", 2)
    return bool(name and setting_key("", field) in requested
                and name in unicodedata.normalize("NFKC", text).casefold())


def setting_changes(sentence: str) -> Iterator[tuple[str, str, str | None]]:
    """从用户自己的整句提取范围、字段和原值。撤销的字段没有新值。"""
    scope = ""
    for raw in re.split(r"[,，]", sentence):
        clause = _INTRO.sub("", raw.strip(), count=1)
        heading, colon, rest = clause.replace(":", "：").partition("：")
        if colon and FIELD_SETTING.fullmatch(rest):
            named, group = _reference(heading, "")
            scope = named or group
            clause = rest
        if withdraw := _WITHDRAW.fullmatch(clause):
            value = None
            field = (withdraw[1] or withdraw[2]).removesuffix("约定").removesuffix("要求")
        elif setting := FIELD_SETTING.fullmatch(clause):
            field, value = setting[1], setting[2].strip()
            if field.endswith(("不", "未", "不再")) or re.match(r"^(?:请)?(?:不要|不必|不用|无需|勿)", clause):
                break
        elif clause:
            # 未识别的冠语可限定整句，不能把逗号后的材料转述当成用户的独立设置。
            break
        else:
            continue
        scope, field = _reference(field, scope)
        fields = field[:-2].split("、") if field.endswith("分别") else (field,)
        for name in fields:
            if _FIELD_NAME.fullmatch(name) and (not scope or _FIELD_NAME.fullmatch(scope)):
                yield scope, name, value


def setting_sequence(
    statements: Iterable[str],
) -> Iterator[tuple[str, str, str | None]]:
    """代指的撤销沿用同一串已受理陈述中最近设置的范围和字段。"""
    previous: tuple[str, str] | None = None
    for statement in statements:
        for sentence in user_instructions(statement, split_clauses=False):
            for scope, field, value in setting_changes(sentence):
                if value is None and field in {"该", "此", "这项", "这一"}:
                    if previous is None or (scope and scope != previous[0]):
                        continue
                    scope, field = previous
                else:
                    previous = scope, field
                yield scope, field, value


def accepted_settings(
    statements: tuple[str, ...], history: JsonValue = None,
) -> Iterator[tuple[str, str, str | None]]:
    """历史仅提供本轮通过原字段键找回的显式单位。无主体猜测或默认继承。"""
    requested = {key for text in statements for key in requested_agreements(text)}
    if requested and isinstance(history, list):
        recalled: list[tuple[int, str]] = []
        for entry in history:
            if (not isinstance(entry, dict) or entry.get("role") != "user"
                    or not isinstance(entry.get("source_message_id"), str) or not entry["source_message_id"]):
                continue
            sequence, content = entry.get("agreement_sequence"), entry.get("text")
            if type(sequence) is int and sequence >= 0 and isinstance(content, str):
                recalled.append((sequence, content))
        for _, text in sorted(recalled):
            for scope, field, value in setting_sequence((text,)):
                if matches_setting(setting_key(scope, field), requested, "\n".join(statements)):
                    yield scope, field, value

    yield from setting_sequence(statements)
