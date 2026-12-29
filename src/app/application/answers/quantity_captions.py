"""识别引出原文的栏目，并用被引数量所在原句核对其中明示的出处和主题。"""

import re
from dataclasses import dataclass
from pathlib import PurePath

# 只消费完整引介结构。剩余的指标、比较、范围或其他正文由数量核验继续处理。
_DOCUMENT = re.compile(
    r"^(?:(?:在|根据|依据)\s*)?(?:(?:选定|所选|所附|该)(?:的)?\s*)?"
    r"(?:(?P<format>[A-Z][A-Z0-9]{1,7})(?![A-Za-z0-9])|文件|文档|附件|材料|资料|报告|表格)"
    r"\s*(?:[（(](?P<name>[^()（）\n]+)[)）])?\s*(?:中|内)?\s*[,，]?\s*"
)
_INTRO = re.compile(
    r"(?:(?:相关|以下|下列)\s*)?(?:原[文句]|引文|摘录|记录|段落)"
    r"(?:相关)?(?:段落|记录|摘录)?(?:如下|为|是)?"
)
_TRAILING_NAME = re.compile(r"[（(]([^()（）\n]+)[)）]$")
_PREDICATE = re.compile(r"(?:\s+(?:has|had|is|was|are|were)\b|\s*[:：]|的)", re.IGNORECASE)
_FIELD_PHRASE = re.compile(r"[A-Za-z]+(?:[ -][A-Za-z]+)*")


def repeats_source_field(authored: str, original: str) -> bool:
    """仅用于纠错计数。转述中整段照抄的字段须等于原句谓语给出的完整字段。"""
    predicate = _PREDICATE.search(original)
    if predicate is None:
        return False
    field = original[predicate.end():].strip().removeprefix("a ").removeprefix("an ").removesuffix(" of")
    return bool(field) and field in _FIELD_PHRASE.findall(authored)


@dataclass(frozen=True, slots=True)
class SourceCaption:
    """只有公开文件名、文件格式与原句主体可证明带限定的引介。"""

    format: str
    filename: str
    topic: str

    def mismatch(self, filename: str, prefix: str, entity: str) -> str:
        if self.filename and self.filename != filename:
            return "来源名称"
        if self.format and self.format.casefold() != PurePath(filename).suffix[1:].casefold():
            return "文件格式"
        if not self.topic or self.topic == entity:
            return ""
        # 名称必须是这个数量的主语。其他行的同名词、部分单词和同段的比较对象都不能作证。
        prefix = prefix.lstrip(' \t>"“「')
        return "" if prefix.startswith(self.topic) and _PREDICATE.match(prefix, len(self.topic)) else "主体"


def source_caption(title: str) -> SourceCaption | None:
    """从整个标题读取出处与主题；不识别的表达保持原有标题校验。"""
    text = title.strip().rstrip(":：").rstrip()
    doc = _DOCUMENT.match(text)
    tail = text[doc.end():] if doc else text
    filename = (doc["name"] or "").strip() if doc else ""
    if doc and not filename and (name := _TRAILING_NAME.search(tail)):
        filename = name[1].strip()
        tail = tail[:name.start()].rstrip()
    topic, _, intro = tail.rpartition("的")
    if not _INTRO.fullmatch(intro.strip()):
        return None
    return SourceCaption((doc["format"] or "") if doc else "", filename,
                         topic.removeprefix("关于").strip())
