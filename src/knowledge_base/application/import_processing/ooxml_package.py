"""OOXML 部件身份、关系和工作簿布局的共用读取规则，不执行外部目标。"""

from __future__ import annotations

import io
import posixpath
import re
import stat
import unicodedata
import zipfile
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from urllib.parse import quote, unquote
from xml.etree import ElementTree

from knowledge_base.application.import_processing.safe_xml import iter_xml_events_v1, read_xml_root_v1

RELATIONSHIP_NAMESPACE = "http://schemas.openxmlformats.org/package/2006/relationships"
OFFICE_RELATIONSHIP_NAMESPACE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
SPREADSHEET_NAMESPACE = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
CONTENT_TYPES_NAMESPACE = "http://schemas.openxmlformats.org/package/2006/content-types"
CONTENT_TYPES_PART = "[Content_Types].xml"
RELATIONSHIPS_CONTENT_TYPE = "application/vnd.openxmlformats-package.relationships+xml"
XLSX_PACKAGE_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
CHART_NAMESPACE = "http://schemas.openxmlformats.org/drawingml/2006/chart"
CHART_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.drawingml.chart+xml"
EMBEDDED_PACKAGE_RELATIONSHIP_TYPE = OFFICE_RELATIONSHIP_NAMESPACE + "/package"
MAXIMUM_EMBEDDED_WORKBOOK_BYTES = 268_435_456
_BAD_ESCAPE = re.compile(r"%(?![0-9a-fA-F]{2})")
_ENCODED_SEPARATOR = re.compile(r"%(?:2f|5c)", re.IGNORECASE)


class OOXMLPartError(ValueError):
    """携带已规范化的实际部件位置，不能用宿主路径替代包内身份。"""

    def __init__(self, code: str, part: str) -> None:
        super().__init__(code)
        self.part = part


def normalize_part_name_v1(value: str) -> tuple[str, str]:
    """规范化一次百分号编码，并返回用于拒绝大小写/Unicode 别名的身份。

    ZIP 原始名称留在 ZipInfo 中；规范键只用于查找，不能再作为已解码路径使用。
    目录与同名文件共享身份，编码斜杠和编码穿越均不形成另一套路径语义。
    """
    plain = value[:-1] if value.endswith("/") else value
    if (not plain or plain.startswith("/") or "\\" in plain or ":" in plain
            or value != unicodedata.normalize("NFC", value)
            or _BAD_ESCAPE.search(plain) or _ENCODED_SEPARATOR.search(plain)):
        raise ValueError("ooxml_path_invalid")
    try:
        decoded = unquote(plain, errors="strict")
    except UnicodeError as error:
        raise ValueError("ooxml_path_invalid") from error
    if (":" in decoded or "\\" in decoded
            or any(segment in {"", ".", ".."} for segment in decoded.split("/"))
            or any(unicodedata.category(character) in {"Cc", "Cf"} for character in decoded)):
        raise ValueError("ooxml_path_invalid")
    key = quote(decoded, safe="/!$&'()+,-.;=@_~[]")
    return key, unicodedata.normalize("NFC", decoded).casefold()


def resolve_part_target_v1(source_part: str, target: str) -> str:
    """允许内部相对路径的父目录引用，拒绝 URI 查询、片段和编码穿越。"""
    if not target or "\\" in target or "?" in target or "#" in target:
        raise ValueError("ooxml_main_part_invalid")
    # 先验证每个非导航段，避免 normpath 消去编码或空段的证据。
    for segment in target.lstrip("/").split("/"):
        if segment not in {".", ".."}:
            normalize_part_name_v1(segment)
    candidate = target[1:] if target.startswith("/") else posixpath.join(posixpath.dirname(source_part), target)
    return normalize_part_name_v1(posixpath.normpath(candidate))[0]


def relationship_source_v1(path: str) -> str:
    """由关系部件的规范名还原所属部件；包根关系使用空字符串。"""
    if path == "_rels/.rels":
        return ""
    directory, filename = posixpath.split(path)
    if posixpath.basename(directory) != "_rels" or not filename.endswith(".rels"):
        raise ValueError("ooxml_main_part_invalid")
    return posixpath.join(posixpath.dirname(directory), filename[:-5])


@dataclass(frozen=True, slots=True)
class PackageRelationshipV1:
    """关系原始类型及目标；内部目标为规范部件名，外部目标不解码或访问。"""
    identifier: str
    relationship_type: str
    target: str
    external: bool


@dataclass(frozen=True, slots=True)
class WorkbookSheetV1:
    """工作簿顺序、名称、可见性和关系解析后的实际工作表部件。"""
    name: str
    part: str
    visible: bool


@dataclass(frozen=True, slots=True)
class OfficePictureV1:
    """保留宿主、关系所属部件和锚点；图注只来自同一绘图对象。"""

    part: str
    target: str
    anchor: int
    caption: str
    source_part: str


@dataclass(frozen=True, slots=True)
class EmbeddedWorkbookReferenceV1:
    """Word 实际 XML 引用及目标包；序号为所属 XML 中从一开始的元素先序位置。"""

    source_part: str
    relationship_ref: str
    reference_ordinal: int
    part: str


@dataclass(frozen=True, slots=True)
class PackageContentTypesV1:
    """有效内容类型来自实际部件的 Override 或扩展名 Default，不解释无用声明。"""
    overrides: Mapping[str, str]
    defaults: Mapping[str, str]

    def effective(self, part: str) -> str:
        """按规范部件身份取类型；文件名只用于 OPC 规定的默认扩展名匹配。"""
        return self.overrides.get(part, self.defaults.get(part.rsplit(".", 1)[-1].casefold(), ""))


class OOXMLPackageV1:
    """同一打开归档内复用成员索引和关系；原始 ZipInfo 保留文件/目录身份。"""

    def __init__(
        self, archive: zipfile.ZipFile, *, on_xml_bytes: Callable[[int], None] | None = None,
        on_relationship: Callable[[], None] | None = None,
        maximum_metadata_entries: int = 10_000, maximum_relationships: int = 10_000,
        xml_chunk_bytes: int = 65_536, check_deadline: Callable[[], object] | None = None,
    ) -> None:
        """绑定打开的归档和既有资源预算；缓存只在本进程、同一原件内有效。"""
        self.archive = archive
        self._on_xml_bytes = on_xml_bytes
        self._on_relationship = on_relationship
        self._maximum_metadata_entries = maximum_metadata_entries
        self._maximum_relationships = maximum_relationships
        self._xml_chunk_bytes = xml_chunk_bytes
        self._check_deadline = check_deadline
        self._relationship_count = 0
        self._validated_xml: set[str] = set()
        self._content_types: PackageContentTypesV1 | None = None
        self.members: dict[str, zipfile.ZipInfo] = {}
        aliases: dict[str, bool] = {}
        for info in archive.infolist():
            path, alias = normalize_part_name_v1(info.filename)
            mode = (info.external_attr >> 16) & 0xFFFF
            kind = stat.S_IFMT(mode)
            if (path in self.members or alias in aliases
                    or (kind and kind not in {stat.S_IFREG, stat.S_IFDIR})
                    or (kind and stat.S_ISDIR(mode) != info.is_dir())
                    or (info.is_dir() and info.file_size != 0)):
                raise ValueError("ooxml_path_invalid")
            self.members[path] = info
            aliases[alias] = info.is_dir()
        for alias in aliases:
            ancestors = alias.split("/")[:-1]
            if any(aliases.get("/".join(ancestors[:index])) is False for index in range(1, len(ancestors) + 1)):
                raise ValueError("ooxml_path_invalid")
        self.parts = {path: info for path, info in self.members.items() if not info.is_dir()}
        self._relationships: dict[str, tuple[PackageRelationshipV1, ...]] = {}
        self._sheets: tuple[WorkbookSheetV1, ...] | None = None
        self._embedded_workbooks: tuple[EmbeddedWorkbookReferenceV1, ...] | None = None
        self._chart_parts: tuple[str, ...] | None = None

    def xml(self, part: str) -> ElementTree.Element:
        """按已核身份读取 XML；不重新解释原始 ZIP 成员名。"""
        with self.archive.open(self.parts[part]) as source:
            root = read_xml_root_v1(source, on_bytes=self._xml_observer(part))
        self._validated_xml.add(part)
        return root

    def _xml_observer(self, part: str) -> Callable[[int], None]:
        """每个部件的语法预算只记一次；重复消费仍核对任务截止时间。"""
        counted = part in self._validated_xml

        def observe(size: int) -> None:
            if self._check_deadline is not None:
                self._check_deadline()
            if not counted and self._on_xml_bytes is not None:
                self._on_xml_bytes(size)

        return observe

    def xml_events(self, part: str) -> Iterator[tuple[str, ElementTree.Element]]:
        """统一流式 XML 入口；只在完整读到结尾后登记语法已核验。"""
        with self.archive.open(self.parts[part]) as source:
            yield from iter_xml_events_v1(
                source, on_bytes=self._xml_observer(part), chunk_bytes=self._xml_chunk_bytes,
            )
        self._validated_xml.add(part)

    def _metadata_items(self, part: str, root_tag: str, failure: str) -> Iterator[ElementTree.Element]:
        """OPC 元数据必须为单层记录树；拒绝嵌套和非空文本并逐条释放。"""
        root: ElementTree.Element | None = None
        pending: ElementTree.Element | None = None
        depth = count = 0
        for event, item in self.xml_events(part):
            if event == "start":
                depth += 1
                if depth == 1:
                    if item.tag != root_tag or item.attrib:
                        raise ValueError(failure)
                    root = item
                elif depth != 2:
                    raise ValueError(failure)
            if root is not None and (event == "start" and depth == 2 or event == "end" and depth == 1):
                # 下一兄弟或根的结束事件到达时，上一条目的 tail 已完整读取。
                if (root.text or "").strip() or pending is not None and (pending.tail or "").strip():
                    raise ValueError(failure)
                if pending is not None:
                    pending.clear()
                    root.remove(pending)
                    pending = None
            if event == "end":
                if depth == 2:
                    if (item.text or "").strip():
                        raise ValueError(failure)
                    if count >= self._maximum_metadata_entries:
                        raise ValueError("archive_limit_exceeded")
                    count += 1
                    yield item
                    pending = item
                depth -= 1

    def content_types(self) -> PackageContentTypesV1:
        """读取并缓存包内内容类型，所有消费者共享同一覆盖规则和完整性判断。"""
        if self._content_types is None:
            if CONTENT_TYPES_PART not in self.parts:
                raise ValueError("ooxml_content_types_invalid")
            overrides: dict[str, str] = {}
            defaults: dict[str, str] = {}
            namespace = "{" + CONTENT_TYPES_NAMESPACE + "}"
            for item in self._metadata_items(CONTENT_TYPES_PART, namespace + "Types", "ooxml_content_types_invalid"):
                content_type = item.attrib.get("ContentType", "")
                if item.tag == namespace + "Override" and set(item.attrib) == {"PartName", "ContentType"}:
                    name = item.attrib["PartName"]
                    if not name.startswith("/"):
                        raise ValueError("ooxml_content_types_invalid")
                    name = normalize_part_name_v1(name[1:])[0]
                    mapping = overrides
                elif item.tag == namespace + "Default" and set(item.attrib) == {"Extension", "ContentType"}:
                    name = item.attrib["Extension"].casefold()
                    mapping = defaults
                else:
                    raise ValueError("ooxml_content_types_invalid")
                if not name or not content_type or name in mapping:
                    raise ValueError("ooxml_content_types_invalid")
                mapping[name] = content_type
            inventory = PackageContentTypesV1(overrides, defaults)
            if any(not inventory.effective(part) for part in self.parts if part != CONTENT_TYPES_PART):
                raise ValueError("ooxml_content_types_invalid")
            self._content_types = inventory
        return self._content_types

    def main_part(self) -> str | None:
        """主部件仅由包根 officeDocument 关系决定，不从默认目录或文件名反推。"""
        references = [item for item in self.relationships("")
                      if item.relationship_type == OFFICE_RELATIONSHIP_NAMESPACE + "/officeDocument"]
        return references[0].target if len(references) == 1 and not references[0].external else None

    def relationship_sources(self) -> tuple[str, ...]:
        """关系部件按 OPC 规定的位置登记；同扩展名的孤立或伪装部件不能漏检。"""
        sources = tuple(relationship_source_v1(part) for part in self.parts if part.endswith(".rels"))
        if any(source and source not in self.parts for source in sources):
            raise ValueError("ooxml_main_part_invalid")
        return sources

    def word_parts(self) -> tuple[str, ...]:
        """Word 部件由有效内容类型识别，链接与准入不依赖 word 目录。"""
        types = self.content_types()
        prefix = "application/vnd.openxmlformats-officedocument.wordprocessingml."
        return tuple(part for part in self.parts
                     if types.effective(part).startswith(prefix)
                     and types.effective(part).endswith("+xml"))

    def displayed_parts(self, *, workbook: bool) -> tuple[str, ...]:
        """按可见工作表或 Word 主文、实际引用的页眉页脚排序。"""
        main = self.main_part()
        if main is None:
            return ()
        if workbook:
            return tuple(sheet.part for sheet in self.workbook_sheets() if sheet.visible)
        linked = self._drawing_targets(main, {"header", "footer"})
        return tuple(dict.fromkeys((main, *linked)))

    def _drawing_targets(self, part: str, kinds: set[str]) -> tuple[str, ...]:
        relations = {
            r.identifier: r.target
            for r in self.relationships(part)
            if not r.external
            and r.target in self.parts
            and r.relationship_type in {OFFICE_RELATIONSHIP_NAMESPACE + "/" + k for k in kinds}
        }
        if not relations:
            return ()
        attr = "{" + OFFICE_RELATIONSHIP_NAMESPACE + "}id"
        return tuple(dict.fromkeys(relations[ref] for el in self.xml(part).iter()
                                   if (ref := el.get(attr)) is not None and ref in relations))

    def pictures(self, part: str) -> Iterator[OfficePictureV1]:
        """按锚点保留图像的每次出现，图注只取所属绘图对象。"""
        drawing = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
        embed = "{" + OFFICE_RELATIONSHIP_NAMESPACE + "}embed"
        anchor_names = {"inline", "anchor", "oneCellAnchor", "twoCellAnchor", "absoluteAnchor"}
        object_names = {"pic", "sp", "wsp", "grpSp", "wgp", "wpc", "graphicFrame", "cxnSp"}
        for owner in (part, *self._drawing_targets(part, {"drawing"})):
            images = {r.identifier: r.target for r in self.relationships(owner) if not r.external
                      and r.target in self.parts and r.relationship_type == OFFICE_RELATIONSHIP_NAMESPACE + "/image"}
            if not images:
                continue
            root = self.xml(owner)
            anchors = (e for e in root.iter() if e.tag.rsplit("}", 1)[-1] in anchor_names)
            for ordinal, element in enumerate(anchors, 1):
                captions: dict[ElementTree.Element, dict[str, None]] = {element: {}}
                direct_objects: set[ElementTree.Element] = set()
                targets: list[tuple[str, ElementTree.Element]] = []
                pending = [(node, element) for node in reversed(element)]
                while pending:
                    node, shape = pending.pop()
                    name = node.tag.rsplit("}", 1)[-1]
                    if name in anchor_names:
                        continue
                    if name in object_names:
                        if shape is element:
                            direct_objects.add(node)
                        shape = node
                        captions[shape] = {}
                    if name in {"docPr", "cNvPr"}:
                        captions[shape].update((text, None) for key in ("title", "descr")
                                               if (text := (node.get(key) or "").strip()))
                    elif node.tag == drawing + "blip" and (target := images.get(node.get(embed, ""))) is not None:
                        targets.append((target, shape))
                    pending.extend((child, shape) for child in reversed(node))
                for target, shape in targets:
                    labels = captions[shape]
                    if shape in direct_objects:
                        # Word 的 docPr 描述锚点直接承载的对象，不向组合对象的子图传递。
                        labels = dict.fromkeys((*captions[element], *labels))
                    yield OfficePictureV1(owner, target, ordinal, " ".join(labels), part)

    def chart_parts(self) -> tuple[str, ...]:
        """从主部件的内部关系及实际 chart 引用定位可见图表，忽略无引用部件。"""
        if self._chart_parts is not None:
            return self._chart_parts
        main = self.main_part()
        types = self.content_types()
        workbook = bool(
            main and types.effective(main).startswith("application/vnd.openxmlformats-officedocument.spreadsheetml.")
        )
        self._chart_parts = tuple(dict.fromkeys(
            chart for part in self.displayed_parts(workbook=workbook) for chart in self.displayed_charts(part)
        ))
        return self._chart_parts

    def displayed_charts(self, part: str) -> Iterator[str]:
        """从选定工作表、Word 正文或页眉页脚的真实图形对象定位图表。"""
        types = self.content_types()
        for owner in (part, *self._drawing_targets(part, {"drawing"})):
            relations = {
                item.identifier: item.target for item in self.relationships(owner)
                if not item.external and item.relationship_type == OFFICE_RELATIONSHIP_NAMESPACE + "/chart"
                and types.effective(item.target) == CHART_CONTENT_TYPE
            }
            if relations:
                for node in self.xml(owner).iter("{" + CHART_NAMESPACE + "}chart"):
                    target = relations.get(node.get("{" + OFFICE_RELATIONSHIP_NAMESPACE + "}id", ""))
                    if target is not None:
                        yield target

    def embedded_workbooks(self) -> tuple[EmbeddedWorkbookReferenceV1, ...]:
        """核对 Word 对象和内部图表 externalData 明确引用的标准 XLSX 子包。

        类型、目标与实际引用同时成立才登记；孤立关系、链接对象和其他附件整体拒绝。
        同一目标可有多处真实引用，解析方按目标去重计算并保留首次引用作为规范定位。
        """
        if self._embedded_workbooks is None:
            types = self.content_types()
            references: list[EmbeddedWorkbookReferenceV1] = []
            charts = set(self.chart_parts())
            for source_part in sorted(set(self.word_parts()) | charts):
                relations = {
                    item.identifier: item for item in self.relationships(source_part)
                    if item.relationship_type == EMBEDDED_PACKAGE_RELATIONSHIP_TYPE
                }
                if not relations:
                    continue
                seen: set[str] = set()
                stack: list[ElementTree.Element] = []
                ordinal = 0
                for event, item in self.xml_events(source_part):
                    if event == "start":
                        ordinal += 1
                        stack.append(item)
                        reference = item.attrib.get("{" + OFFICE_RELATIONSHIP_NAMESPACE + "}id")
                        if reference not in relations:
                            continue
                        relation = relations[reference]
                        actual_reference = (
                            item.tag == "{" + CHART_NAMESPACE + "}externalData"
                            if source_part in charts
                            else item.tag == "{urn:schemas-microsoft-com:office:office}OLEObject"
                            and item.get("Type") == "Embed"
                        )
                        if (not actual_reference or relation.external
                                or types.effective(relation.target) != XLSX_PACKAGE_CONTENT_TYPE):
                            raise OOXMLPartError("ooxml_embedding_detected", source_part)
                        references.append(EmbeddedWorkbookReferenceV1(
                            source_part, reference, ordinal, relation.target,
                        ))
                        seen.add(reference)
                    else:
                        stack.pop()
                        item.clear()
                        if stack:
                            stack[-1].remove(item)
                if seen != relations.keys():
                    raise OOXMLPartError("ooxml_embedding_detected", source_part)
            self._embedded_workbooks = tuple(references)
        return self._embedded_workbooks

    @contextmanager
    def open_embedded_workbook(self, part: str) -> Iterator[OOXMLPackageV1]:
        """按已核引用打开一个有界子包，复用相同部件读取与截止时间规则。"""
        if (part not in {item.part for item in self.embedded_workbooks()}
                or not 0 < self.parts[part].file_size <= MAXIMUM_EMBEDDED_WORKBOOK_BYTES):
            raise ValueError("archive_limit_exceeded")
        with io.BytesIO(self.archive.read(self.parts[part])) as source, zipfile.ZipFile(source) as archive:
            yield OOXMLPackageV1(archive, check_deadline=self._check_deadline)

    def validate_xml_parts(self) -> None:
        """转换前检查每个实际 XML 部件，DTD、非法编码或损坏正文不能遗漏。"""
        types = self.content_types()
        for part in self.parts:
            content_type = types.effective(part).casefold()
            if part not in self._validated_xml and (
                content_type in {
                    "application/xml", "text/xml", "application/vnd.openxmlformats-officedocument.vmldrawing",
                }
                or content_type.endswith("+xml")
            ):
                stack: list[ElementTree.Element] = []
                for event, item in self.xml_events(part):
                    if event == "start":
                        stack.append(item)
                    else:
                        stack.pop()
                        item.clear()
                        if stack:
                            stack[-1].remove(item)

    def relationships(self, source_part: str) -> tuple[PackageRelationshipV1, ...]:
        """读取并缓存所属部件的关系，核对内部目标和重复关系标识。"""
        if source_part not in self._relationships:
            path = (posixpath.join(posixpath.dirname(source_part), "_rels", posixpath.basename(source_part) + ".rels")
                    if source_part else "_rels/.rels")
            values: list[PackageRelationshipV1] = []
            identifiers: set[str] = set()
            if path in self.parts:
                namespace = "{" + RELATIONSHIP_NAMESPACE + "}"
                for item in self._metadata_items(path, namespace + "Relationships", "ooxml_main_part_invalid"):
                    if self._relationship_count >= self._maximum_relationships:
                        raise ValueError("archive_limit_exceeded")
                    values.append(self._relationship(source_part, item, identifiers))
                    if self._on_relationship is not None:
                        self._on_relationship()
                    self._relationship_count += 1
            self._relationships[source_part] = tuple(values)
        return self._relationships[source_part]

    def _relationship(
        self, source_part: str, item: ElementTree.Element, identifiers: set[str],
    ) -> PackageRelationshipV1:
        """在读取期间限制关系数量，并核对其目标对应实际文件。"""
        namespace = "{" + RELATIONSHIP_NAMESPACE + "}"
        identifier = item.attrib.get("Id", "")
        kind = item.attrib.get("Type", "")
        target = item.attrib.get("Target", "")
        mode = item.attrib.get("TargetMode", "Internal")
        if (item.tag != namespace + "Relationship" or not identifier or not kind or not target
                or identifier in identifiers or mode not in {"Internal", "External"}
                or not set(item.attrib) <= {"Id", "Type", "Target", "TargetMode"}):
            raise ValueError("ooxml_main_part_invalid")
        if mode == "Internal":
            target = resolve_part_target_v1(source_part, target)
            if target not in self.parts:
                raise ValueError("ooxml_main_part_invalid")
        identifiers.add(identifier)
        return PackageRelationshipV1(identifier, kind, target, mode == "External")

    def workbook_sheets(self) -> tuple[WorkbookSheetV1, ...]:
        """三阶段共用工作簿关系顺序；缺失、重复及悬空的工作表不能静默遗漏。"""
        if self._sheets is None:
            main = self.main_part()
            if main is None:
                raise ValueError("ooxml_main_part_invalid")
            relations = {item.identifier: item for item in self.relationships(main)}
            namespace = "{" + SPREADSHEET_NAMESPACE + "}"
            root = self.xml(main)
            if root.tag != namespace + "workbook":
                raise ValueError("ooxml_main_part_invalid")
            names: set[str] = set()
            parts: set[str] = set()
            values: list[WorkbookSheetV1] = []
            for item in root.findall(namespace + "sheets/" + namespace + "sheet"):
                relation = relations.get(item.attrib.get("{" + OFFICE_RELATIONSHIP_NAMESPACE + "}id", ""))
                name = item.attrib.get("name", "")
                state = item.attrib.get("state", "visible")
                if (not name or name.casefold() in names or relation is None or relation.external
                        or relation.relationship_type != OFFICE_RELATIONSHIP_NAMESPACE + "/worksheet"
                        or relation.target in parts or len(values) >= 200
                        or state not in {"visible", "hidden", "veryHidden"}):
                    raise ValueError("ooxml_main_part_invalid")
                names.add(name.casefold())
                parts.add(relation.target)
                values.append(WorkbookSheetV1(name, relation.target, state == "visible"))
            if not values:
                raise ValueError("ooxml_main_part_invalid")
            self._sheets = tuple(values)
        return self._sheets
