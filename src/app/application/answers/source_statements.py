"""按原文标点定位完整陈述，保留上下文。"""

import re
from collections.abc import Iterator

from app.application.answers.instructions import USER_QUOTATION

_SENTENCE_END = re.compile(USER_QUOTATION.pattern + r"|[。！？!?]", re.S)
_CLAUSE_END = re.compile(USER_QUOTATION.pattern + r"|[。！？!?；;]", re.S)


def evidence_statements(text: str, *, split_semicolons: bool = False) -> Iterator[str]:
    """按引号外的句末分隔，保留问句、否定和假设的完整上下文。"""
    cursor = 0
    pattern = _CLAUSE_END if split_semicolons else _SENTENCE_END
    for match in pattern.finditer(text):
        if len(match[0]) == 1:
            yield text[cursor:match.end()].strip()
            cursor = match.end()
    if tail := text[cursor:].strip():
        yield tail
