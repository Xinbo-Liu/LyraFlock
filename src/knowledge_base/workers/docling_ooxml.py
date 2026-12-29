"""为锁定 Docling 后端提供等价的 OPC 部件视图；原件与原格身份始终保留。"""

from __future__ import annotations

import io
import posixpath
import zipfile
from collections.abc import Callable
from typing import IO, Never
from xml.etree import ElementTree
from xml.parsers import expat

from knowledge_base.application.import_processing.ooxml_package import (
    OOXMLPackageV1,
    normalize_part_name_v1,
    relationship_source_v1,
    resolve_part_target_v1,
)
from knowledge_base.application.import_processing.safe_xml import XmlContentError

_WORD_NAMESPACE = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def _word_namespace_alias(
    source: IO[bytes], *, check_deadline: Callable[[], object],
) -> tuple[int, bytes] | None:
    """定位已核 Word 根标签中缺失的 w 绑定，不重序列化正文或改写 QName 属性值。"""
    parser = expat.ParserCreate()
    root: tuple[int, str, dict[str, str]] | None = None

    def start(name: str, attributes: dict[str, str]) -> None:
        nonlocal root
        if root is None:
            root = parser.CurrentByteIndex, name, attributes

    def reject_declaration(*_arguments: object) -> Never:
        raise XmlContentError("xml_declaration_forbidden")

    parser.StartElementHandler = start
    parser.StartDoctypeDeclHandler = reject_declaration
    parser.EntityDeclHandler = reject_declaration
    parser.ExternalEntityRefHandler = reject_declaration
    encoding = "utf-8"
    observed = 0
    while root is None:
        check_deadline()
        chunk = source.read(65_536)
        if observed == 0:
            if chunk.startswith((b"\xff\xfe", b"<\x00")):
                encoding = "utf-16le"
            elif chunk.startswith((b"\xfe\xff", b"\x00<")):
                encoding = "utf-16be"
        observed += len(chunk)
        parser.Parse(chunk, not chunk)
        if not chunk:
            break
    if root is None:
        raise XmlContentError("xml_root_missing")
    offset, name, attributes = root
    prefix, separator, _local_name = name.partition(":")
    namespace_key = "xmlns:" + prefix if separator else "xmlns"
    if attributes.get(namespace_key) != _WORD_NAMESPACE or "xmlns:w" in attributes:
        return None
    return offset + len(("<" + name).encode(encoding)), f' xmlns:w="{_WORD_NAMESPACE}"'.encode(encoding)


def docling_ooxml_view_v1(
    package: OOXMLPackageV1, *, check_deadline: Callable[[], object],
) -> io.BytesIO | None:
    """仅在锁定后端不能识别等价 URI 或 Word 前缀时生成内存视图，不落盘。

    后端按字面字符串查 ZIP，部分 Word XPath 又依赖输入的 w 绑定。复用已核索引，
    规范成员名、内部关系目标和内容类型引用；Word 部件仅补缺失的等价命名空间别名，
    其余原始字节及 QName 值保持原样，不能用 XML 重序列化丢弃未知扩展的命名空间。
    普通文件直接使用原件，不增加重打包成本；额外内存和 CPU 仍计入当前解析任务限额。
    """
    replacements: dict[str, bytes] = {}
    insertions: dict[str, tuple[int, bytes]] = {}
    renamed = any(path != info.filename for path, info in package.parts.items())
    for part in package.word_parts():
        with package.archive.open(package.parts[part]) as source:
            insertion = _word_namespace_alias(source, check_deadline=check_deadline)
        if insertion is not None:
            insertions[part] = insertion
    for part in package.parts:
        if part == "[Content_Types].xml":
            root = package.xml(part)
            changed = False
            for element in root:
                name = element.attrib.get("PartName")
                if name is not None:
                    normalized = "/" + normalize_part_name_v1(name.lstrip("/"))[0]
                    if name != normalized:
                        element.set("PartName", normalized)
                        changed = True
            if changed:
                replacements[part] = ElementTree.tostring(root, encoding="utf-8", xml_declaration=True)
        elif part.endswith(".rels"):
            source_part = relationship_source_v1(part)
            root = package.xml(part)
            changed = False
            for element in root:
                if element.attrib.get("TargetMode", "Internal") == "External":
                    continue
                target = element.attrib["Target"]
                normalized = resolve_part_target_v1(source_part, target)
                literal = posixpath.normpath(
                    target.lstrip("/") if target.startswith("/")
                    else posixpath.join(posixpath.dirname(source_part), target)
                )
                if literal != normalized:
                    element.set("Target", "/" + normalized)
                    changed = True
            if changed:
                replacements[part] = ElementTree.tostring(root, encoding="utf-8", xml_declaration=True)
    if not renamed and not replacements and not insertions:
        return None
    output = io.BytesIO()
    try:
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as destination_archive:
            for part, info in package.parts.items():
                check_deadline()
                if part in replacements:
                    destination_archive.writestr(part, replacements[part])
                else:
                    with package.archive.open(info) as source, destination_archive.open(part, "w") as destination:
                        insertion = insertions.get(part)
                        copied = 0
                        while chunk := source.read(65_536):
                            check_deadline()
                            end = copied + len(chunk)
                            if insertion is not None and copied <= insertion[0] < end:
                                split = insertion[0] - copied
                                destination.write(chunk[:split])
                                destination.write(insertion[1])
                                chunk = chunk[split:]
                            destination.write(chunk)
                            copied = end
        output.seek(0)
        return output
    except BaseException:
        output.close()
        raise
