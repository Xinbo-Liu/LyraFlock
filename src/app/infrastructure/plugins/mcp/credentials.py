"""把已批准的逻辑凭据槽展开一次，并在外部内容进入宿主前拒绝明文回显。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable

from agent_contracts.foundation.exceptions import await_owned_task, create_boundary_task
from agent_contracts.plugins.models import PluginConfiguration
from agent_contracts.runtime.native_model import read_json_object
from app.infrastructure.plugins.mcp.configuration import McpEffectiveProfile
from app.schemas.mcp_configuration import parse_credential_template
from safe_upstream.credentials import SensitiveRequestHeaders


async def resolve_headers(
    configuration: PluginConfiguration, profile: McpEffectiveProfile, resolver: Callable[[str], str],
) -> tuple[SensitiveRequestHeaders | None, tuple[str, ...]]:
    """每个受管引用在资源打开时只读取一次；失败不回退为匿名，真实值不进入配置摘要。"""
    refs = read_json_object(configuration.credential_refs_json)
    if not profile.headers:
        return None, ()
    secrets: dict[str, str] = {}
    headers: dict[str, str] = {}
    for template in profile.headers:
        prefix, slot = parse_credential_template(template.value_template)
        reference = refs[profile.credential_slots[slot]]
        if not isinstance(reference, str):
            raise ValueError("mcp_credential_reference_invalid")
        if reference not in secrets:
            secret = await await_owned_task(create_boundary_task(asyncio.to_thread(resolver, reference)))
            if (not isinstance(secret, str) or not secret
                    or any(ord(char) < 32 or ord(char) == 127 for char in secret)):
                raise ValueError("mcp_credential_value_invalid")
            secret.encode("ascii")
            secrets[reference] = secret
        headers[template.name] = prefix + secrets[reference]
    return SensitiveRequestHeaders(headers, max_total_bytes=32 * 1024), tuple(secrets.values())


def contains_credential(value: object, secrets: tuple[str, ...]) -> bool:
    """扫描有界 JSON 文本及字段名；不声称可识别远端的任意编码外传。"""
    if not secrets:
        return False
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            if any(secret in item for secret in secrets):
                return True
        elif isinstance(item, dict):
            pending.extend(item)
            pending.extend(item.values())
        elif isinstance(item, list | tuple):
            pending.extend(item)
    return False
