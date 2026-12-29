"""工作台 journal 的位置与查询范围编码，宿主读取器和 CLI 共享。"""

import base64
import json
import re

from agent_contracts.foundation.strict_json import loads_strict_json

JOURNAL_POSITION = re.compile(r"[A-Za-z0-9=;_-]{1,768}")


def encode_journal_cursor(raw: str, *, query: str, since: str, until: str, direction: str) -> str:
    """将原生位置、筛选摘要和固定窗口编码为单个命令参数。"""
    value = {"cursor": raw, "query": query, "since": since, "until": until, "direction": direction}
    return base64.urlsafe_b64encode(json.dumps(value, separators=(",", ":")).encode()).decode().rstrip("=")


def decode_journal_cursor(token: str, *, query: str, direction: str) -> dict[str, str]:
    """校验结构、筛选和方向，返回同一查询的原生位置及窗口。"""
    try:
        if len(token) > 4096:
            raise ValueError
        raw = base64.b64decode(token + "=" * (-len(token) % 4), altchars=b"-_", validate=True)
        value = loads_strict_json(raw.decode())
        if (not isinstance(value, dict) or set(value) != {"cursor", "query", "since", "until", "direction"}
                or not all(isinstance(member, str) for member in value.values())
                or value["query"] != query or value["direction"] != direction
                or JOURNAL_POSITION.fullmatch(value["cursor"]) is None):
            raise ValueError
        return value
    except (ValueError, TypeError):
        raise ValueError("diagnostics_cursor_invalid") from None
