"""编码与识别链接元数据的 canonical_node 来源路径，供正文定位和数值提取共用。"""

from urllib.parse import quote

from agent_contracts.knowledge.evidence import EvidenceLocatorV1

_PREFIX = ("document", "source-link-v1")


def source_link_node_path_v1(file_format: str, location: tuple[tuple[str, str], ...]) -> tuple[str, ...]:
    """位置键后接百分号编码值；长部件名分段保存，原始位置可以完整还原。"""
    parts = [*_PREFIX, file_format]
    for key, value in location:
        parts.append(key)
        encoded = quote(value, safe="")
        parts.extend("value-" + encoded[start:start + 240] for start in range(0, len(encoded), 240))
    return tuple(parts)


def is_source_link_locator_v1(locator: EvidenceLocatorV1 | None) -> bool:
    """只根据已经核验的定位身份识别元数据，正文出现相同文字或 URL 不改变材料职责。"""
    if locator is None:
        return False
    value = locator.to_object()
    path = value.get("node_path")
    return (value.get("locator_kind") == "canonical_node" and isinstance(path, list) and len(path) >= 3
            and tuple(path[:2]) == _PREFIX and path[2] in {"docx", "xlsx", "pdf"})
