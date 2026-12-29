"""校验 XLSX 普通批注的静态 VML、工作表引用与批注单元格对应关系。"""

from knowledge_base.application.import_processing.ooxml_package import OOXMLPackageV1

_VML = "{urn:schemas-microsoft-com:vml}"
_OFFICE = "{urn:schemas-microsoft-com:office:office}"
_EXCEL = "{urn:schemas-microsoft-com:office:excel}"
_SHEET = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_REL_ID = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
_STATIC_TAGS = frozenset({
    "xml", "div", "font", "b", "i", "u", "p", "br",
    *(_VML + value for value in ("shapetype", "stroke", "path", "shape", "fill", "shadow", "textbox")),
    *(_OFFICE + value for value in ("shapelayout", "idmap")),
    *(_EXCEL + value for value in (
        "ClientData", "MoveWithCells", "SizeWithCells", "Anchor", "AutoFill", "Row", "Column",
        "Visible", "Locked", "LockText", "TextHAlign", "TextVAlign",
    )),
})


def validate_static_comment_vml_v1(
    package: OOXMLPackageV1, *, worksheet: str, comments: str, drawing: str, relationship_id: str,
) -> None:
    """核对工作表引用、批注单元格及每个 Note 形状，不能只凭扩展名放行 VML。"""
    referenced = False
    for event, item in package.xml_events(worksheet):
        if event == "end":
            if item.tag == _SHEET + "legacyDrawing" and item.attrib.get(_REL_ID) == relationship_id:
                referenced = True
            item.clear()
    if not referenced:
        raise ValueError("ooxml_embedding_detected")
    comment_root = package.xml(comments)
    if comment_root.tag != _SHEET + "comments":
        raise ValueError("ooxml_embedding_detected")
    comments_found = comment_root.findall(_SHEET + "commentList/" + _SHEET + "comment")
    references = {item.attrib.get("ref") for item in comments_found}
    if not references or None in references or len(references) != len(comments_found):
        raise ValueError("ooxml_embedding_detected")
    root = package.xml(drawing)
    if root.tag != "xml":
        raise ValueError("ooxml_embedding_detected")
    shape_references: set[str] = set()
    for item in root.iter():
        if item.tag not in _STATIC_TAGS or any(
            key.rsplit("}", 1)[-1].casefold() in {"href", "src", "althref"}
            or key.rsplit("}", 1)[-1].casefold().startswith("on") for key in item.attrib
        ):
            raise ValueError("ooxml_embedding_detected")
        if item.tag == _VML + "shapetype" and item.attrib.get(_OFFICE + "spt") != "202":
            raise ValueError("ooxml_embedding_detected")
        if item.tag == _EXCEL + "ClientData" and item.attrib.get("ObjectType") != "Note":
            raise ValueError("ooxml_activex_detected")
        if item.tag == _VML + "shape":
            clients = item.findall(_EXCEL + "ClientData")
            if len(clients) != 1 or clients[0].attrib.get("ObjectType") != "Note":
                raise ValueError("ooxml_activex_detected")
            row, column = clients[0].findtext(_EXCEL + "Row"), clients[0].findtext(_EXCEL + "Column")
            if (row is None or column is None or not row.isascii() or not column.isascii()
                    or not row.isdecimal() or not column.isdecimal()
                    or not 0 <= int(row) < 1_048_576 or not 0 <= int(column) < 16_384):
                raise ValueError("ooxml_embedding_detected")
            number, letters = int(column) + 1, ""
            while number:
                number, digit = divmod(number - 1, 26)
                letters = chr(65 + digit) + letters
            reference = f"{letters}{int(row) + 1}"
            if reference not in references or reference in shape_references:
                raise ValueError("ooxml_embedding_detected")
            shape_references.add(reference)
    if shape_references != references:
        raise ValueError("ooxml_embedding_detected")
