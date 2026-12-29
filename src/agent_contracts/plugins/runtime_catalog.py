"""实例实际插件目录的非秘密证明；部署宿主和一次性诊断读取同一冻结合同。"""

from dataclasses import dataclass, fields
from hashlib import sha256

from agent_contracts.foundation.references import is_managed_storage_reference, is_wire_safe_reference
from agent_contracts.foundation.strict_json import canonical_json_bytes
from agent_contracts.plugins.management import PLUGIN_CONTROL_RESPONSE_MAX_BYTES
from agent_contracts.plugins.models import (
    PLUGIN_RUNTIME_MAX_CONTRIBUTIONS,
    PluginToolContribution,
    document_digest,
    parse_plugin_contribution,
)
from agent_contracts.runtime.tool_documents import tool_contract_document

PLUGIN_RUNTIME_CATALOG_SCHEMA = "lyraflockPluginRuntimeCatalog/v5"


@dataclass(frozen=True, slots=True)
class PluginRuntimeCatalogSnapshot:
    """把工具合同、当前支持授权目录和运行配置修订绑定到一个实例代次。"""

    instance_id: str
    storage_generation: str
    tool_catalog_version: str
    tool_catalog_hash: str
    supported_tool_refs: tuple[str, ...]
    required_scope_refs: tuple[str, ...]
    contributions: tuple[PluginToolContribution, ...]
    configuration_revisions: tuple[tuple[str, str, str | None], ...]

    def __post_init__(self) -> None:
        """拒绝不规范集合或跨支持权限的活动贡献，允许合法空目录。"""
        _digest(self.instance_id)
        _digest(self.tool_catalog_hash)
        if not is_managed_storage_reference(self.storage_generation):
            raise ValueError("plugin_catalog_generation_invalid")
        if not is_wire_safe_reference(self.tool_catalog_version, maximum=128):
            raise ValueError("plugin_catalog_version_invalid")
        for refs in (self.supported_tool_refs, self.required_scope_refs):
            if (type(refs) is not tuple or len(refs) > 256 or refs != tuple(sorted(set(refs)))
                    or any(not is_wire_safe_reference(ref, maximum=256) for ref in refs)):
                raise ValueError("plugin_catalog_references_invalid")
        if (type(self.contributions) is not tuple or len(self.contributions) > PLUGIN_RUNTIME_MAX_CONTRIBUTIONS
                or any(not isinstance(item, PluginToolContribution) for item in self.contributions)):
            raise ValueError("plugin_catalog_contributions_invalid")
        tool_refs = tuple(item.spec.tool_ref for item in self.contributions)
        if tool_refs != tuple(sorted(set(tool_refs))):
            raise ValueError("plugin_catalog_tool_identity_invalid")
        if not set(self.active_tool_refs).issubset(self.supported_tool_refs):
            raise ValueError("plugin_catalog_authorization_mismatch")
        if type(self.configuration_revisions) is not tuple:
            raise ValueError("plugin_catalog_revisions_invalid")
        identities = []
        for identity, desired, active in self.configuration_revisions:
            if not is_wire_safe_reference(identity, maximum=96):
                raise ValueError("plugin_catalog_plugin_identity_invalid")
            identities.append(identity)
            _digest(desired)
            if active is not None:
                _digest(active)
        if tuple(identities) != tuple(sorted(set(identities))):
            raise ValueError("plugin_catalog_revisions_invalid")
        if any(item.plugin_id not in identities for item in self.contributions):
            raise ValueError("plugin_catalog_revision_missing")

    @property
    def active_tool_refs(self) -> tuple[str, ...]:
        """活动权限引用来自实际贡献，不能用软件枚举或自检数量推测。"""
        return tuple(sorted({operation.authorization_ref for item in self.contributions
                             for operation in item.spec.operations if operation.authorization_ref is not None}))

    def document(self) -> dict[str, object]:
        """输出完整非秘密工具合同，不含端点、凭证引用或业务数据。"""
        return {"schema": PLUGIN_RUNTIME_CATALOG_SCHEMA, **tool_contract_document(self)}

    @property
    def sha256(self) -> str:
        """计算工具目录的完整摘要，用于识别定义或配置修订变化。"""
        return document_digest(self.document())


def parse_plugin_runtime_catalog(value: object) -> PluginRuntimeCatalogSnapshot:
    """严格恢复受控端点导出的快照，宿主入口保持纯标准库依赖。"""
    document = value
    expected = {item.name for item in fields(PluginRuntimeCatalogSnapshot)} | {"schema"}
    if not isinstance(document, dict) or document.keys() != expected:
        raise ValueError("plugin_catalog_fields_invalid")
    if document["schema"] != PLUGIN_RUNTIME_CATALOG_SCHEMA:
        raise ValueError("plugin_catalog_schema_invalid")
    received_digest = _received_catalog_digest(document)
    contributions = document["contributions"]
    revisions = document["configuration_revisions"]
    if not isinstance(contributions, list) or not isinstance(revisions, list):
        raise ValueError("plugin_catalog_shape_invalid")
    checked_revisions = []
    for row in revisions:
        if not isinstance(row, list) or len(row) != 3 or any(not isinstance(item, str) for item in row[:2]):
            raise ValueError("plugin_catalog_revision_invalid")
        if row[2] is not None and not isinstance(row[2], str):
            raise ValueError("plugin_catalog_revision_invalid")
        checked_revisions.append((row[0], row[1], row[2]))
    snapshot = PluginRuntimeCatalogSnapshot(instance_id=_text(document["instance_id"]),
        storage_generation=_text(document["storage_generation"]),
        tool_catalog_version=_text(document["tool_catalog_version"]),
        tool_catalog_hash=_text(document["tool_catalog_hash"]),
        supported_tool_refs=_texts(document["supported_tool_refs"]),
        required_scope_refs=_texts(document["required_scope_refs"]),
        contributions=tuple(parse_plugin_contribution(item, include_presentations=True) for item in contributions),
        configuration_revisions=tuple(checked_revisions))
    if snapshot.sha256 != received_digest:
        raise ValueError("plugin_catalog_document_mismatch")
    return snapshot


def _received_catalog_digest(document: dict[str, object]) -> str:
    """用同一份规范字节核对接收大小并计算回读比对所需的摘要。"""
    encoded = canonical_json_bytes(document)
    if len(encoded) > PLUGIN_CONTROL_RESPONSE_MAX_BYTES:
        raise ValueError("plugin_catalog_too_large")
    return sha256(encoded).hexdigest()


def _text(value: object) -> str:
    """禁止隐式转换非文本合同字段。"""
    if not isinstance(value, str):
        raise ValueError("plugin_catalog_text_invalid")
    return value


def _texts(value: object) -> tuple[str, ...]:
    """JSON 数组必须完整为文本，不允许缺失项或可变共享集合。"""
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ValueError("plugin_catalog_texts_invalid")
    return tuple(value)


def _digest(value: str) -> None:
    """只接受规范 SHA-256 十六进制摘要。"""
    if not isinstance(value, str) or len(value) != 64 or any(char not in "0123456789abcdef" for char in value):
        raise ValueError("plugin_catalog_digest_invalid")
