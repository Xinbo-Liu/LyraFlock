"""本地执行授权和会话附件共用的严格类型。"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

from pydantic import ConfigDict, StringConstraints, model_validator

from agent_contracts.foundation.references import (
    WIRE_DIGEST_MAX_LENGTH,
    WIRE_DIGEST_MIN_LENGTH,
    WIRE_DIGEST_PATTERN_TEXT,
    WIRE_SAFE_REFERENCE_MAX_LENGTH,
    WIRE_SAFE_REFERENCE_PATTERN_TEXT,
)
from app.schemas.common import StrictSchema

type SafeRef = Annotated[
    str,
    StringConstraints(
        min_length=1,
        max_length=WIRE_SAFE_REFERENCE_MAX_LENGTH,
        pattern=WIRE_SAFE_REFERENCE_PATTERN_TEXT,
    ),
]
type RandomRef = Annotated[
    str,
    StringConstraints(min_length=22, max_length=128, pattern=r"^[A-Za-z0-9_-]+$"),
]
type Digest = Annotated[
    str,
    StringConstraints(
        min_length=WIRE_DIGEST_MIN_LENGTH,
        max_length=WIRE_DIGEST_MAX_LENGTH,
        pattern=WIRE_DIGEST_PATTERN_TEXT,
    ),
]
type PermissionEpoch = Annotated[
    str,
    StringConstraints(min_length=1, max_length=128, pattern=WIRE_SAFE_REFERENCE_PATTERN_TEXT),
]
type ScopeRef = Annotated[
    str,
    StringConstraints(min_length=1, max_length=160, pattern=WIRE_SAFE_REFERENCE_PATTERN_TEXT),
]


class IdentitySchema(StrictSchema):
    """约束持久化授权的字段、空白和时区。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)

    @model_validator(mode="after")
    def _validate_datetime_offsets(self) -> IdentitySchema:
        """递归验证模型直接字段中的时间值具有明确时区。

        返回:
            IdentitySchema: 所有直接 datetime 字段均带时区时返回模型自身。

        异常:
            ValueError: 任一直接 datetime 或 datetime 列表成员缺少时区时抛出。
        """

        for field_name in type(self).model_fields:
            value = getattr(self, field_name)
            _require_aware_datetime_value(value, field_name)
        return self


def _require_aware_datetime_value(value: object, field_name: str) -> None:
    """校验一个字段值内直接出现的 datetime 均包含时区。

    参数:
        value（object）表示已由 Pydantic 解析的字段值。
        field_name（str）表示错误定位字段名。

    返回:
        None: 未包含 datetime 或全部 datetime 有时区时不产生额外值。
    """

    if isinstance(value, datetime) and (value.tzinfo is None or value.utcoffset() is None):
        raise ValueError(f"{field_name} 必须包含时区")
    if isinstance(value, list | tuple):
        for item in value:
            _require_aware_datetime_value(item, field_name)
