"""用户插件目录的安全展示合同；分类、调用方式、运行状态和管理能力分别表达。"""

from typing import Literal

from pydantic import Field

from app.schemas.capabilities import CapabilityItem
from app.schemas.common import StrictSchema


class PluginDirectoryItem(StrictSchema):
    """一个可向当前用户展示的工具；状态不代替每次操作的权限检查。"""

    plugin_id: str | None = None
    tool_ref: str | None = None
    title: str = Field(min_length=1, max_length=128)
    summary: str = Field(min_length=1, max_length=500)
    category: Literal["internal", "business"]
    integration_kind: Literal["native", "mcp"] = "native"
    published_tool_count: int = Field(default=0, ge=0)
    usage: Literal["context", "model", "user"]
    state: str = Field(min_length=1, max_length=64)
    configured: bool
    enabled: bool
    configurable: bool = False
    configuration_revision: int | None = None
    configuration_applied: bool = True
    management_pending: bool = False
    runtime_error: str | None = None
    refresh_required: bool = False
    entrypoint: Literal["chat", "ocr"] | None = None
    operations: tuple[CapabilityItem, ...] = ()


class PluginDirectory(StrictSchema):
    """当前账户可见的目录，不携带部署地址、秘密或完整配置。"""

    items: tuple[PluginDirectoryItem, ...]
