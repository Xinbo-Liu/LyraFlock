"""知识跨边界合同共用的严格标量和身份校验原语。"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Mapping
from datetime import datetime, timedelta

from agent_contracts.foundation.references import is_wire_safe_reference
from agent_contracts.foundation.safety import validate_public_contract_text
from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    require_scalar_unicode_v1,
)

_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")

def _schema_one(value: int) -> None:
    """明确拒绝布尔值和未知模式版本，不宽松转换。"""
    if type(value) is not int or value != 1:
        raise KnowledgeContractError("knowledge_schema_invalid")

def _nfc_text(value: object, *, field_name: str, forbid_controls: bool = False) -> None:
    """接受已经规范化的完整 Unicode 文本；结构路径额外拒绝控制字符。"""
    if not isinstance(value, str) or not value or not value.strip():
        raise KnowledgeContractError(f"{field_name}_invalid")
    require_scalar_unicode_v1(value, field_name=field_name)
    if unicodedata.normalize("NFC", value) != value or (
        forbid_controls and any(unicodedata.category(char) == "Cc" for char in value)
    ):
        raise KnowledgeContractError(f"{field_name}_invalid")

def _decimal(value: str) -> None:
    """检查唯一十进制文本，不经浮点或隐式换算、舍入修改数值。"""
    if (
        not isinstance(value, str)
        or re.fullmatch(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]*[1-9])?", value) is None
        or value == "-0"
    ):
        raise KnowledgeContractError("knowledge_decimal_invalid")

def _citation(value: str) -> None:
    """单次检索的内部证据标识最多到 CIT-20；任务引用保留原观察身份。"""
    if not isinstance(value, str) or re.fullmatch(r"CIT-(?:0[1-9]|1[0-9]|20)", value) is None:
        raise KnowledgeContractError("knowledge_citation_invalid")

def _option_identity(ordinal: int, option_id: str) -> None:
    """核对单项公开序号；全数组连续性在执行上下文和提交依据处核对。"""
    if type(ordinal) is not int or not 1 <= ordinal <= 20 or option_id != f"choice-{ordinal}":
        raise KnowledgeContractError("knowledge_option_identity_invalid")

def _public_label(value: str, *, maximum: int) -> None:
    """保留治理公开文本原样，拒绝超长、非 NFC、控制字符与内部位置，不自动裁剪。"""
    if not isinstance(value, str) or not 1 <= len(value) <= maximum or not value.strip():
        raise KnowledgeContractError("knowledge_option_label_invalid")
    require_scalar_unicode_v1(value, field_name="knowledge_option_label")
    if unicodedata.normalize("NFC", value) != value or any(unicodedata.category(char) == "Cc" for char in value):
        raise KnowledgeContractError("knowledge_option_label_invalid")
    try:
        validate_public_contract_text(value, "knowledge_option_label")
    except ValueError as error:
        raise KnowledgeContractError("knowledge_option_label_invalid") from error

def _reference(value: object, field_name: str) -> None:
    """复用应用既有 SafeRef 字符闭集，不回显未信任引用。"""
    if not is_wire_safe_reference(value):
        raise KnowledgeContractError(f"{field_name}_invalid")

def _reference_tuple(value: object, field_name: str) -> None:
    """拒绝可变、重复或非 UTF-8 排序的引用集合，不自动修补输入。"""
    if type(value) is not tuple:
        raise KnowledgeContractError(f"{field_name}_invalid")
    for item in value:
        _reference(item, field_name)
    if tuple(sorted(set(value), key=lambda item: item.encode("utf-8"))) != value:
        raise KnowledgeContractError(f"{field_name}_not_canonical")

def _utc(value: datetime) -> str:
    """只接受 UTC 有时区时间，形成固定六位微秒 Z 文本。"""
    if not isinstance(value, datetime) or value.utcoffset() != timedelta(0):
        raise KnowledgeContractError("knowledge_timestamp_invalid")
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")

def _digest(value: Mapping[str, object]) -> str:
    """全部知识对象复用唯一规范 JSON 算法形成 SHA-256 身份。"""
    return "sha256:" + hashlib.sha256(canonical_json_bytes_v1(value)).hexdigest()

def _uint64(value: int, field_name: str, *, minimum: int = 0) -> None:
    """保留完整 uint64 范围；规范投影使用十进制文本，拒绝布尔值。"""
    if type(value) is not int or not minimum <= value <= (1 << 64) - 1:
        raise KnowledgeContractError(f"{field_name}_invalid")

def _require_digest(value: str) -> None:
    """只接受完整 SHA-256 机器身份，不回显摘要或输入原文。"""
    if not isinstance(value, str) or _DIGEST.fullmatch(value) is None:
        raise KnowledgeContractError("knowledge_digest_invalid")
