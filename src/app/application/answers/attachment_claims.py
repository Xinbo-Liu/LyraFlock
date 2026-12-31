"""按本轮可见目录识别尚无读取回执的原件。"""

from collections.abc import Mapping, Sequence
from pathlib import PurePath
from unicodedata import normalize

from pydantic import JsonValue

from agent_contracts.tasks.models import TaskObservation


def unread_attachment_names(
    metadata: Mapping[str, JsonValue], observations: Sequence[TaskObservation],
) -> dict[str, str]:
    """索引本次随附且目录可用的原件。已有读取回执和不能唯一定位的名称均不提示补读。"""
    selected, catalog = metadata.get("attachment_refs"), metadata.get("attachment_catalog")
    if not isinstance(selected, list) or not isinstance(catalog, list):
        return {}
    selected_refs = {ref for ref in selected if isinstance(ref, str)}
    attempted = {ref for item in observations if item.tool_ref == "attachment.read"
                 and item.status in {"success", "unavailable"}
                 and isinstance(ref := item.data.get("attachment_ref"), str)}
    names: dict[str, str | None] = {}
    for entry in catalog:
        if (not isinstance(entry, dict) or not isinstance(ref := entry.get("attachment_ref"), str)
                or ref not in selected_refs or not isinstance(filename := entry.get("filename"), str)):
            continue
        target = ref if entry.get("available") is True and ref not in attempted else None
        filename = normalize("NFKC", filename)
        for label in (filename, PurePath(filename).stem):
            if label:
                names[label] = target if names.get(label, target) == target else None
    return {label: ref for label, ref in names.items() if ref is not None}


def unread_attachment_status(name: str) -> str:
    """按目录与读取回执生成可独立呈现的状态，不声明文件内容。"""
    return f"《{name}》已随附，尚未核验。"


def unread_attachment_reference(text: str, names: Mapping[str, str]) -> str | None:
    """只识别完整文件名或明确标记的文件标题，避免用名称片段推断材料类型或缺件原因。"""
    # 仅排除系统可以独立证明的整行回执。同一处额外的结论仍须读取原件。
    receipts = {normalize("NFKC", unread_attachment_status(name)) for name in names}
    body = "\n".join(line for line in normalize("NFKC", text).splitlines() if line.strip() not in receipts)
    for name, ref in names.items():
        if (PurePath(name).suffix and name in body) or f"《{name}》" in body:
            return ref
    return None
