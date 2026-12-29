"""会话持久载荷的 version、kind、payload 字段及 JSON 编解码格式。

消息显示、事实、幂等响应及 Scope 字段共用版本化 JSON 格式；
消息提交计划和幂等依据另用紧凑 JSON 文本计算摘要。
本模块只处理编码与格式，业务结构由字段所有者验证；不访问数据库或形成公开响应。
版本化 JSON 对象采用 version=1、固定键排序、默认分隔空格与 Unicode 原文输出；读取不要求原文本使用规范空格。
"""

import json
from typing import Final

from agent_contracts.foundation.strict_json import StrictJsonError, loads_strict_json

JSON_PAYLOAD_VERSION: Final[int] = 1
JSON_KIND_MESSAGE_DISPLAY: Final[str] = "message_display"
JSON_KIND_SESSION_FACT: Final[str] = "session_fact_payload"
JSON_KIND_IDEMPOTENCY_RESPONSE: Final[str] = "message_response"
JSON_KIND_CONVERSATION_SCOPE_CEILING: Final[str] = "conversation_scope_ceiling"


class ConversationPayloadError(ValueError):
    """只携带格式失败原因，调用边界映射为自身的业务或存储异常。"""


def dump_versioned_json(kind: str, payload: object) -> str:
    """按固定键排序、分隔空格和 Unicode 规则编码会话载荷。

    参数:
        kind（str）表示由字段调用方选择的载荷类型，本函数不校验类型登记。
        payload（object）表示字段所有者已经验证的对象、数组或其他 JSON 值。

    返回:
        str: 包含 version、kind、payload 三个字段的 JSON 文本。

    异常:
        ValueError: 非有限数等不合法 JSON 值不能写入。
        TypeError: 载荷包含 JSON 无法编码的对象。
    """
    return json.dumps(
        {"version": JSON_PAYLOAD_VERSION, "kind": kind, "payload": payload},
        ensure_ascii=False,
        sort_keys=True,
        allow_nan=False,
    )


def load_versioned_json(raw: str, *, expected_kind: str | None = None) -> object:
    """严格读取带版本与类型字段的持久化 JSON 对象，不要求已有存储文本使用规范空格。

    参数:
        raw（str）表示原 JSON 文本。
        expected_kind（str | None）表示读取字段要求的类型，可省略。

    返回:
        object: 由字段所有者继续验证结构的 payload。

    异常:
        ConversationPayloadError: JSON 语法、完整字段集合、版本或字段类型不符合当前格式。
    """
    try:
        envelope = loads_strict_json(raw)
    except StrictJsonError as error:
        raise ConversationPayloadError("json_invalid") from error
    if not isinstance(envelope, dict) or set(envelope) != {"version", "kind", "payload"}:
        raise ConversationPayloadError("envelope_invalid")
    version, kind = envelope["version"], envelope["kind"]
    if type(version) is not int or version != JSON_PAYLOAD_VERSION or not isinstance(kind, str):
        raise ConversationPayloadError("version_or_kind_invalid")
    if expected_kind is not None and kind != expected_kind:
        raise ConversationPayloadError("kind_mismatch")
    return envelope["payload"]
