"""通过本实例的本地套接字向部署控制器提交模型注册请求或读取回执。"""

import asyncio
from pathlib import Path

from agent_contracts.foundation.strict_json import canonical_json_bytes, loads_strict_json
from app.application.model_configuration.service import ModelConfigurationConflict, ModelConfigurationUnavailable

__all__ = ["call_model_registration"]


async def call_model_registration(plugin_file: Path | None, command: dict[str, object]) -> dict[str, object]:
    """只经实例挂载的本地套接字访问部署控制器。回执在 Web 重建前返回。"""
    socket = plugin_file.with_name("model-registration.sock") if plugin_file else None
    if socket is None or not socket.is_socket():
        if command["action"] == "services":
            return {}
        raise ModelConfigurationUnavailable("此实例未启用模型注册")
    try:
        async with asyncio.timeout(15 if command["action"] == "discover" else 8):
            reader, writer = await asyncio.open_unix_connection(socket)
            try:
                writer.write(canonical_json_bytes(command) + b"\n")
                await writer.drain()
                result = loads_strict_json((await reader.readuntil(b"\n")).decode("utf-8"))
            finally:
                writer.close()
                await writer.wait_closed()
    except FileNotFoundError:
        if command["action"] == "services":
            return {}
        raise ModelConfigurationUnavailable("注册控制器未运行") from None
    except (OSError, TimeoutError, EOFError, ValueError, asyncio.LimitOverrunError):
        raise ModelConfigurationUnavailable("暂时不能读取注册回执") from None
    if isinstance(result, dict) and result.get("error") == "stale_generation":
        raise ModelConfigurationConflict("活动配置已变化，请刷新服务")
    if isinstance(result, dict) and result.get("error") == "registration_busy":
        raise ModelConfigurationUnavailable("同一申请正在受理，请稍后重试")
    if not isinstance(result, dict) or "error" in result:
        raise ModelConfigurationUnavailable("注册请求暂不可用")
    return result
