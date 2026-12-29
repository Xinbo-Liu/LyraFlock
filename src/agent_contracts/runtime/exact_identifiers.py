"""资料查询、入库和评测共用的显式文档编号语法。"""

import re

# 禁止从更长的字母数字片段、小数或混合数字中截取别名。裸数字留给混合检索。
_DOCUMENT_CODE = re.compile(r"(?<![A-Za-z\d_.-])[Dd][Oo][Cc]-[A-Za-z0-9]{1,32}(?![A-Za-z\d_.-])")
_PROJECT_CODE = re.compile(r"(?<![A-Za-z\d_.-])[A-Za-z]{2}-[0-9]{4}-[A-Za-z](?![A-Za-z\d_.-])")


def extract_exact_identifiers_v1(text: str) -> tuple[str, ...]:
    """只匹配完整的显式资料号或项目号，大小写不影响同一编号。"""
    return tuple(sorted({match.group().upper() for pattern in (_DOCUMENT_CODE, _PROJECT_CODE)
                         for match in pattern.finditer(text)}))


def identifier_type_v1(value: str) -> str | None:
    """查询与材料使用相同的规范类型，不把数字长度解释为行业类别。"""
    if value != value.upper():
        return None
    if _DOCUMENT_CODE.fullmatch(value):
        return "document_code"
    if _PROJECT_CODE.fullmatch(value):
        return "project_code"
    return None
