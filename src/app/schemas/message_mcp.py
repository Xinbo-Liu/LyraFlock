"""逐消息选择 MCP 服务；选择只缩小工具范围，不携带或授予权限。"""

from pydantic import Field, field_validator

from app.schemas.common import StrictSchema
from app.schemas.mcp_configuration import McpReference


class ConversationMessageMcp(StrictSchema):
    """规范化服务集合；空集合表示不发起新的 MCP 查询。"""

    plugin_ids: list[McpReference] = Field(default_factory=list, max_length=256,
                                         json_schema_extra={"uniqueItems": True})

    @field_validator("plugin_ids")
    @classmethod
    def unique_services(cls, values: list[str]) -> list[str]:
        """顺序不改变请求身份，重复选择属于输入错误。"""
        if len(set(values)) != len(values):
            raise ValueError("MCP 服务选择不能重复")
        return sorted(values)
