"""原轮工具合同的持久编码；只保存定义与绑定指纹，不保存客户端或凭证。"""

from dataclasses import asdict, dataclass

from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.plugins.models import PluginToolContribution, parse_plugin_contribution
from agent_contracts.runtime.native_model import read_json_object
from agent_contracts.runtime.tool_catalog import ToolSpec
from agent_contracts.runtime.tool_documents import parse_tool_spec

ROUND_CATALOG_SCHEMA_VERSION = 4


@dataclass(frozen=True, slots=True)
class RoundPluginCatalog:
    """某一轮可见工具的原始合同，授权投影仍使用该轮身份上限。"""

    tools: tuple[ToolSpec, ...]
    plugins: tuple[PluginToolContribution, ...]
    plugin_names: tuple[tuple[str, str], ...] = ()

    def tool(self, tool_ref: str) -> ToolSpec:
        """返回原轮工具定义；未知引用失败，不查询当前插件目录。"""
        for item in self.tools:
            if item.tool_ref == tool_ref:
                return item
        raise ValueError("round_tool_unknown")

    def encode(self) -> str:
        """生成确定版本化文档，记录所有者和单工具执行绑定。"""
        return dumps_canonical_json({"schema_version": ROUND_CATALOG_SCHEMA_VERSION,
                                     "tools": [asdict(item) for item in self.tools],
                                     "plugins": [item.document() for item in self.plugins],
                                     "plugin_names": dict(self.plugin_names)})


def decode_round_catalog(document: str) -> RoundPluginCatalog:
    """只恢复原合同和引用关系，不编译 Schema；损坏不能回填当前目录或当作参数拒绝。"""
    try:
        value = read_json_object(document)
        version = value.get("schema_version")
        if (type(version) is not int or version != ROUND_CATALOG_SCHEMA_VERSION
                or set(value) != {"schema_version", "tools", "plugins", "plugin_names"}):
            raise ValueError("round_tool_catalog_invalid")
        tool_documents, plugin_documents = value["tools"], value["plugins"]
        if not isinstance(tool_documents, list) or not isinstance(plugin_documents, list):
            raise ValueError("round_tool_catalog_invalid")
        specs = tuple(parse_tool_spec(item) for item in tool_documents)
        plugins = tuple(parse_plugin_contribution(item) for item in plugin_documents)
        by_ref = {spec.tool_ref: spec for spec in specs}
        if len(by_ref) != len(specs):
            raise ValueError("round_tool_catalog_duplicate")
        seen = set()
        for item in plugins:
            if item.spec.tool_ref in seen or item.spec != by_ref.get(item.spec.tool_ref):
                raise ValueError("round_plugin_catalog_mismatch")
            seen.add(item.spec.tool_ref)
        names = value["plugin_names"]
        if (not isinstance(names, dict) or not set(names) <= {item.plugin_id for item in plugins}
                or any(not isinstance(name, str) or not name.strip() or len(name) > 128
                       or any(ord(character) < 32 for character in name) for name in names.values())):
            raise ValueError("round_plugin_names_invalid")
        return RoundPluginCatalog(specs, plugins, tuple(sorted(names.items())))
    except (KeyError, ValueError) as error:
        raise RuntimeError("round_tool_catalog_invalid") from error
