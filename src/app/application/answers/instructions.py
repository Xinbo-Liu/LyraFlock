"""分隔原始文字、引文与代码，供历史检索和计量核验定位原话。"""

import re
from collections.abc import Iterator

from app.application.answers.citations import answer_prose_blocks

FIELD_SETTING = re.compile(r"(.+?)(?:统一[按用为]|改按|(?:设置|设定|更正|调整|修改|设|定|改)为"
                           r"|改用|采用|为|是(?!否)|[:：])(.+)")
USER_CLAUSE = re.compile(r"([^；;。！？!?\n，,]+)([；;。！？!?\n，,]*)")
_SENTENCE = re.compile(r"([^；;。！？!?]+)([；;。！？!?]*)")
USER_QUOTATION = re.compile(r"```.*?(?:```|\Z)|`[^`\n]*`|“[^”]*”|「[^」]*」|\"[^\"\n]*\"", re.S)
CONDITIONAL = re.compile(r"^[\s#>*\-]*(?:若|如果|如需|假如|假设|假定|例如|举例|在.{0,32}(?:假设|情景)下)")
CONTRAST = re.compile(r"^\s*(?:但是?|不过|然而|而是|而实际|事实上|实际(?:上)?(?=.{0,16}(?:为|是)))")
_EXAMPLE = re.compile(r"(?:勿执行|不(?:要|用)执行|无需执行|(?:引文|原话|例句|示例))\s*[:：]")


def paragraphs_before_examples(text: str) -> Iterator[str]:
    """每段只保留显式示例或引文说明之前的文字。"""
    for paragraph in re.split(r"\n\s*\n", text):
        yield _EXAMPLE.split(paragraph, maxsplit=1)[0]


def _review_prose(text: str) -> str:
    """取作者原文，保留段落分隔，避免代码或引述改变示例的作用范围。"""
    if not any(marker in text for marker in ("```", "~~~", ">", "    ", "\t")):
        return text
    parts: list[str] = []
    end = 0
    for start, block in answer_prose_blocks(text):
        # 区块之间只保留原有空行，移除围栏时不把仍在同段内的示例变成新指令。
        parts.extend(line for line in text[end:start].splitlines(keepends=True) if not line.strip())
        parts.append(block)
        end = start + len(block)
    return "".join(parts)


def user_instructions(
    goal: str, *, split_clauses: bool = True, retain_question_prefix: bool = False,
) -> Iterator[str]:
    """提取非引述正文。整句检索可保留问句末分句前的原话，条件与示例限制仍覆盖整句。"""
    parts = USER_CLAUSE if split_clauses else _SENTENCE
    for paragraph in paragraphs_before_examples(USER_QUOTATION.sub(" ", _review_prose(goal))):
        for text, punctuation_marks in parts.findall(paragraph):
            if CONDITIONAL.match(text) or text.lstrip().startswith(">"):
                continue
            if "?" in punctuation_marks or "？" in punctuation_marks:
                if not retain_question_prefix:
                    continue
                clauses = list(USER_CLAUSE.finditer(text))
                if len(clauses) < 2:
                    continue
                text = text[:clauses[-2].end(1)]
            yield text.strip()
