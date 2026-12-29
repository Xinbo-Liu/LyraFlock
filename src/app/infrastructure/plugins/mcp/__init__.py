"""受管只读 MCP 客户端插件的受信实现入口。"""

from app.infrastructure.plugins.mcp.configuration import MCP_IMPLEMENTATION_REF
from app.infrastructure.plugins.mcp.profile import McpPluginError
from app.infrastructure.plugins.mcp.runtime import McpPluginProvider

__all__ = ["MCP_IMPLEMENTATION_REF", "McpPluginError", "McpPluginProvider"]
