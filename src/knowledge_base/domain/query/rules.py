"""同一项目制品冻结的精确标识与公开来源标签规则，不接受运行时提示或自定义表达式。

材料别名只从正文或规范行组的原单元格提取，不扫描行列、格式和来源元数据；
用户查询仍使用同一冻结代码规则，不将其解释为规范材料。
"""

from __future__ import annotations

import hashlib
import json
import re
from uuid import UUID

from agent_contracts.knowledge.primitives import require_uuidv7_v1
from agent_contracts.runtime.exact_identifiers import (
    extract_exact_identifiers_v1 as extract_exact_identifiers_v1,
)
from agent_contracts.runtime.exact_identifiers import (
    identifier_type_v1 as identifier_type_v1,
)
from knowledge_base.domain.analysis.table_rows import (
    table_cell_texts_v1,
)

_QUALIFIED_IDENTIFIER = re.compile(
    r"(?P<question>[^\r\n]+?) 来源="
    r'(?P<source>"(?:[^"\\]|\\.)*") 版本=(?P<version>"(?:[^"\\]|\\.)*")'
)


def qualified_identifier_text_v1(
    identifier: str, source_label: str, version_label: str, *, question_text: str | None = None,
) -> str | None:
    """保留原问题并附上已授权公开标签，形成可重新分类和授权的查询。

    参数:
        identifier（str）表示已经按冻结格式识别的精确标识。
        source_label（str）表示已通过当前访问授权的公开来源标签。
        version_label（str）表示已通过当前访问授权的公开版本标签。
        question_text（str | None）表示需要保留的原问题；为空时只使用标识本身。

    返回:
        str | None: 由当前公开标签形成的固定查询文本；标签不适合该格式时为空。
    """
    question = identifier if question_text is None else question_text
    if (
        identifier_type_v1(identifier) is None
        or not question
        or any(char in question for char in "\r\n")
        or extract_exact_identifiers_v1(question) != (identifier,)
    ):
        return None
    text = (
        f"{question} 来源={json.dumps(source_label, ensure_ascii=False)} "
        f"版本={json.dumps(version_label, ensure_ascii=False)}"
    )
    if len(text) > 200 or extract_exact_identifiers_v1(text) != (identifier,):
        return None
    return text


def query_public_qualifiers_v1(text: str) -> tuple[str, str] | None:
    """仅识别完整固定文本；限定词仍只在当前完整授权匹配集上使用。

    参数:
        text（str）表示待按本模块冻结规则识别的原始文本，不读取外部数据或模型结果。

    返回:
        tuple[str, str] | None: 完整固定格式中的公开来源及版本标签；不匹配时为空。
    """
    match = _QUALIFIED_IDENTIFIER.fullmatch(text)
    if match is None:
        return None
    try:
        source, version = json.loads(match["source"]), json.loads(match["version"])
    except ValueError:
        return None
    if not isinstance(source, str) or not isinstance(version, str):
        return None
    identifiers = extract_exact_identifiers_v1(match["question"])
    if len(identifiers) != 1 or qualified_identifier_text_v1(
        identifiers[0], source, version, question_text=match["question"],
    ) != text:
        return None
    return source, version


def material_identifier_aliases_v1(*, material_ref: str, text: str) -> tuple[dict[str, object], ...]:
    """从规范材料的原文值提取标识，用材料 UUID 和原标识形成稳定别名 UUIDv7。

    参数:
        material_ref（str）表示本次实际单元或提取所属材料 UUIDv7。
        text（str）表示待按本模块冻结规则识别的原始文本，不读取外部数据或模型结果。

    返回:
        tuple[dict[str, object], ...]: 逐个实际代码形成的稳定别名记录；无匹配时为空。
    """
    require_uuidv7_v1(material_ref, field_name="material_ref")
    material = UUID(material_ref).bytes
    aliases: list[dict[str, object]] = []
    cells = table_cell_texts_v1(text)
    fragments = (text,) if cells is None else cells
    identifiers = {value for fragment in fragments for value in extract_exact_identifiers_v1(fragment)}
    for value in sorted(identifiers):
        identifier_type = identifier_type_v1(value)
        if identifier_type is None:
            raise ValueError("材料包含未识别的精确标识")
        digest_domain = (
            b"document_identifier_alias_v1" if identifier_type == "document_code" else b"project_identifier_alias_v1"
        )
        identity = bytearray(
            hashlib.sha256(digest_domain + material + value.encode("ascii")).digest()[:16]
        )
        identity[:6] = material[:6]
        identity[6] = identity[6] & 15 | 0x70
        identity[8] = identity[8] & 63 | 0x80
        aliases.append(
            {
                "alias_ref": str(UUID(bytes=bytes(identity))),
                "identifier_type": identifier_type,
                "normalized_value": value,
                "extraction_rule_ref": "document_code_v1" if identifier_type == "document_code" else "project_code_v1",
            }
        )
    return tuple(sorted(aliases, key=lambda row: str(row["alias_ref"])))
