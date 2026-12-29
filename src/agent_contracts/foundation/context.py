"""服务端可信主体类型；应用上下文与知识授权共用同一枚举。"""

from enum import StrEnum


class PrincipalType(StrEnum):
    """服务端裁决的主体类别，浏览器声明不能覆盖。"""

    USER = "user"
    SERVICE = "service"
    MCP_CLIENT = "mcp_client"
