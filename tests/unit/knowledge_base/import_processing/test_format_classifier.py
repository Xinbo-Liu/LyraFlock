"""资料格式分类器只相信稳定句柄和真实容器结构。"""

from __future__ import annotations

import io
import posixpath
import struct
import time
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree
from xml.parsers import expat

import pytest

from knowledge_base.application.import_processing import format_classifier as classifier_module
from knowledge_base.application.import_processing.format_classifier import (
    DeterministicFileFormatClassifierV1,
    FileFormatDetectionStateV1,
    PDFStructureEvidenceV1,
    PDFStructureVerificationError,
    PDFStructureVerificationTimeout,
)
from knowledge_base.application.import_processing.ooxml_package import OOXMLPackageV1, normalize_part_name_v1
from knowledge_base.domain.import_processing.imports import ImportMediaTypeV1, ImportObjectV1
from knowledge_base.ports.imports import StableObjectReaderPort
from knowledge_base.workers.docling_ooxml import docling_ooxml_view_v1
from knowledge_base.workers.document_parser_once import (
    DocumentParserRuntimeFailure,
    _container_counts,
    _embedded_workbook_nodes,
)
from knowledge_base.workers.xlsx_provenance import XlsxCellProvenanceV1

_DESCRIPTOR = 41
_STRUCTURE_DIGEST = "sha256:" + "7" * 64
_ACTIVE_CONTENT: dict[int, bytes] = {}


class _MemoryStableReader:
    def __init__(self, content: bytes) -> None:
        self.content = content
        self.shared_offset = 23
        self.verify_count = 0

    @property
    def descriptor(self) -> int:
        return _DESCRIPTOR

    @property
    def size_bytes(self) -> int:
        return len(self.content)

    def iter_chunks(self, *, chunk_size: int = 1_048_576) -> Iterator[bytes]:
        for offset in range(0, len(self.content), chunk_size):
            yield self.content[offset : offset + chunk_size]

    def verify_unchanged(self) -> None:
        self.verify_count += 1


class _ChangingMemoryReader(_MemoryStableReader):
    """在指定稳定性复核点模拟同一来源文件发生变化。"""

    def __init__(self, content: bytes, *, fail_on_verification: int) -> None:
        super().__init__(content)
        self._fail_on_verification = fail_on_verification

    def verify_unchanged(self) -> None:
        super().verify_unchanged()
        if self.verify_count == self._fail_on_verification:
            raise RuntimeError("source changed")


@dataclass
class _PDFVerifier:
    evidence: PDFStructureEvidenceV1 | Exception

    def verify(
        self,
        *,
        reader: StableObjectReaderPort,
        item: ImportObjectV1,
    ) -> PDFStructureEvidenceV1:
        assert isinstance(reader, _MemoryStableReader)
        assert reader.shared_offset == 23
        assert item.source_object_ref
        if isinstance(self.evidence, Exception):
            raise self.evidence
        return self.evidence


@pytest.fixture(autouse=True)
def _position_read_uses_memory_reader(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    def pread(descriptor: int, size: int, offset: int) -> bytes:
        return _ACTIVE_CONTENT[descriptor][offset : offset + size]

    monkeypatch.setattr(classifier_module, "_pread", pread)
    yield


def _bind_reader(content: bytes) -> _MemoryStableReader:
    _ACTIVE_CONTENT[_DESCRIPTOR] = content
    return _MemoryStableReader(content)


def _item(content: bytes, media_type: ImportMediaTypeV1) -> ImportObjectV1:
    suffix = {
        ImportMediaTypeV1.TEXT_PDF: ".pdf",
        ImportMediaTypeV1.DOCX: ".docx",
        ImportMediaTypeV1.XLSX: ".xlsx",
    }[media_type]
    return ImportObjectV1(
        original_filename=None,
        relative_path="documents/source" + suffix,
        sha256=f"sha256:{sha256(content).hexdigest()}",
        size_bytes=len(content),
        media_type=media_type,
        source_object_ref="019c0000-0000-7000-8000-000000000001",
        source_ref="019c0000-0000-7000-8000-000000000002",
        source_version_ref="019c0000-0000-7000-8000-000000000003",
        rights_basis_ref="019c0000-0000-7000-8000-000000000004",
        classification_ref="public",
        acl_policy_ref="019c0000-0000-7000-8000-000000000005",
        acl_policy_version=1,
        acl_policy_digest="sha256:" + "1" * 64,
        source_lineage_ref="019c0000-0000-7000-8000-000000000006",
        citation_source_label="source",
        citation_version_label="v1",
        citation_as_of_visibility="business_date",
        business_effective_at=None,
        business_timezone="Asia/Shanghai",
    )


def _pdf() -> bytes:
    return b"%PDF-1.7\n1 0 obj\n<< /Type /Catalog >>\nendobj\nstartxref\n0\n%%EOF\n"


def _pdf_evidence(
    *,
    structure_valid: bool = True,
    encrypted: bool = False,
    active_content: bool = False,
    embedded_content: bool = False,
    page_count: int = 1,
) -> PDFStructureEvidenceV1:
    return PDFStructureEvidenceV1(
        structure_valid=structure_valid,
        encrypted=encrypted,
        active_content=active_content,
        embedded_content=embedded_content,
        page_count=page_count,
        structure_inventory_digest=_STRUCTURE_DIGEST,
    )


def _ooxml(
    media_type: ImportMediaTypeV1,
    *,
    extra_members: tuple[tuple[str, bytes], ...] = (),
    main_relationships: tuple[tuple[str, str], ...] = (),
    external_root: bool = False,
    compression: int = zipfile.ZIP_STORED,
    include_main_part: bool = True,
    binary_content_type: str = "application/octet-stream",
    other_content_type: str = "application/octet-stream",
    main_content: bytes = b"<document/>",
    main_type_as_default: bool = False,
    main_type_override: str | None = None,
) -> bytes:
    if media_type is ImportMediaTypeV1.DOCX:
        main_part = "word/document.xml"
        main_content_type = "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
    else:
        main_part = "xl/workbook.xml"
        main_content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"
        if main_content == b"<document/>":
            relationship_id = f"rId{len(main_relationships) + 1}"
            main_content = (
                '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                f'<sheets><sheet name="Data" sheetId="1" r:id="{relationship_id}"/></sheets></workbook>'
            ).encode()
            main_relationships += ((
                "http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet",
                "worksheets/default.xml",
            ),)
            extra_members += (("xl/worksheets/default.xml", (
                b'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData/></worksheet>'
            )),)
    extra_extensions = sorted(
        {
            path.rsplit(".", maxsplit=1)[1].casefold()
            for path, _content in extra_members
            if "." in path and path.rsplit(".", maxsplit=1)[1].casefold() not in {"xml", "rels"}
        }
    )
    extra_defaults = "".join(
        f'<Default Extension="{extension}" ContentType="'
        f'{binary_content_type if extension == "bin" else other_content_type}"/>'
        for extension in extra_extensions
    )
    xml_content_type = main_content_type if main_type_as_default else "application/xml"
    main_override_content_type = main_content_type if main_type_override is None else main_type_override
    main_override = (
        f'<Override PartName="/{main_part}" ContentType="{main_override_content_type}"/>'
        if not main_type_as_default or main_type_override is not None else ""
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        f'<Default Extension="xml" ContentType="{xml_content_type}"/>'
        f"{extra_defaults}"
        f"{main_override}"
        "</Types>"
    ).encode()
    target_mode = ' TargetMode="External"' if external_root else ""
    relationships = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        f'Target="{main_part}"{target_mode}/>'
        "</Relationships>"
    ).encode()
    main_relationship_document = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + "".join(
            f'<Relationship Id="rId{index}" Type="{relationship_type}" Target="{target}"/>'
            for index, (relationship_type, target) in enumerate(main_relationships, start=1)
        )
        + "</Relationships>"
    ).encode()
    main_relationship_part = posixpath.join(
        posixpath.dirname(main_part),
        "_rels",
        posixpath.basename(main_part) + ".rels",
    )
    output = io.BytesIO()
    with zipfile.ZipFile(output, mode="w", compression=compression) as archive:
        archive.writestr("[Content_Types].xml", content_types)
        archive.writestr("_rels/.rels", relationships)
        if include_main_part:
            archive.writestr(main_part, main_content)
        if main_relationships:
            archive.writestr(main_relationship_part, main_relationship_document)
        for path, content in extra_members:
            archive.writestr(path, content)
    return output.getvalue()


def _mark_first_zip_member_encrypted(content: bytes) -> bytes:
    output = bytearray(content)
    local = output.index(b"PK\x03\x04")
    central = output.index(b"PK\x01\x02")
    struct.pack_into("<H", output, local + 6, struct.unpack_from("<H", output, local + 6)[0] | 1)
    struct.pack_into("<H", output, central + 8, struct.unpack_from("<H", output, central + 8)[0] | 1)
    return bytes(output)


def _replace_parts(content: bytes, changes: dict[str, bytes | None]) -> bytes:
    """生成可解释的小归档变体，保留其他原部件，不提交二进制样本。"""
    with zipfile.ZipFile(io.BytesIO(content)) as original:
        parts: dict[str, bytes | None] = {item.filename: original.read(item) for item in original.infolist()}
    parts.update(changes)
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        for name, value in parts.items():
            if value is not None:
                archive.writestr(name, value)
    return output.getvalue()


def _embedded_word(workbook: bytes, *, referenced: bool = True, relationship_kind: str = "package") -> bytes:
    """合成普通包关系和 Word 实际引用，不依赖标准 word/embeddings 目录。"""
    content = (
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
        'xmlns:o="urn:schemas-microsoft-com:office:office"><w:body>'
        + ('<w:p><o:OLEObject Type="Embed" ProgID="Excel.Sheet.12" r:id="rId1"/></w:p>' if referenced else "")
        + '</w:body></w:document>'
    ).encode()
    return _ooxml(
        ImportMediaTypeV1.DOCX, main_content=content,
        extra_members=(("attachments/data.xlsx", workbook),),
        other_content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        main_relationships=((f"http://schemas.openxmlformats.org/officeDocument/2006/relationships/{relationship_kind}",
                             "../attachments/data.xlsx"),),
    )


def test_word_embedded_workbook_uses_native_cells_and_parent_location(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("knowledge_base.workers.document_parser_once._boottime_ns_v1", time.monotonic_ns)
    child = _replace_parts(_ooxml(ImportMediaTypeV1.XLSX), {"xl/worksheets/default.xml": (
        b'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
        b'<row r="1"><c r="A1" t="inlineStr"><is><t>Revenue</t></is></c><c r="B1"><v>120.25</v></c></row>'
        b'<row r="2"><c r="B2"><f>B1*2</f><v>240.5</v></c></row></sheetData></worksheet>'
    )})
    content = _embedded_word(child)
    result = DeterministicFileFormatClassifierV1().classify(
        reader=_bind_reader(content), item=_item(content, ImportMediaTypeV1.DOCX),
    )
    assert result.status is FileFormatDetectionStateV1.ACCEPTED
    path = tmp_path / "embedded.docx"
    path.write_bytes(content)
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        package = OOXMLPackageV1(archive)
        nodes = list(_embedded_workbook_nodes(package))
        assert len(nodes) == 1
        origin = nodes[0].embedded_workbook
        assert origin is not None
        assert (origin.part, origin.source_part, origin.relationship_ref) == (
            "attachments/data.xlsx", "word/document.xml", "rId1",
        )
        assert (origin.reference_ordinal, origin.sheet, origin.row_start, origin.row_end, origin.column_end) == (
            4, "Data", 1, 2, 2,
        )
        assert origin.source_digest == "sha256:" + sha256(child).hexdigest()
        origin.require_table(nodes[0].canonical_utf8.decode())
        assert b"120.25" in nodes[0].canonical_utf8 and b"240.5" in nodes[0].canonical_utf8
        counts = _container_counts(
            path, media_type=ImportMediaTypeV1.DOCX, deadline_ns=time.monotonic_ns() + 10_000_000_000,
            package=package,
        )
        assert counts[1:3] == (1, 3)


@pytest.mark.parametrize("variant,code", [
    ("unreferenced", "ooxml_embedding_detected"), ("ole", "ooxml_ole_detected"),
    ("corrupt", "ooxml_zip_invalid"), ("macro", "ooxml_macro_detected"),
    ("nested", "ooxml_embedding_detected"), ("external", "ooxml_external_relationship_detected"),
])
def test_word_embedded_workbook_keeps_capability_and_integrity_boundaries(variant: str, code: str) -> None:
    child = _ooxml(ImportMediaTypeV1.XLSX)
    if variant == "corrupt":
        child = child[:-30]
    elif variant == "macro":
        child = _ooxml(
            ImportMediaTypeV1.XLSX, main_type_override="application/vnd.ms-excel.sheet.macroEnabled.main+xml",
        )
    elif variant == "nested":
        child = _ooxml(ImportMediaTypeV1.XLSX, extra_members=(("nested.xlsx", child),))
    elif variant == "external":
        child = _ooxml(ImportMediaTypeV1.XLSX, main_relationships=((
            "http://schemas.openxmlformats.org/officeDocument/2006/relationships/connection",
            "worksheets/default.xml",
        ),))
    content = _embedded_word(child, referenced=variant != "unreferenced",
                             relationship_kind="oleObject" if variant == "ole" else "package")
    result = DeterministicFileFormatClassifierV1().classify(
        reader=_bind_reader(content), item=_item(content, ImportMediaTypeV1.DOCX),
    )
    assert result.status is FileFormatDetectionStateV1.REJECTED
    assert code in result.finding_codes


def test_word_chart_uses_its_internal_workbook_and_exposes_conflicting_cache() -> None:
    from knowledge_base.workers.chart_evidence import chart_evidence

    relations = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    chart_ns = "http://schemas.openxmlformats.org/drawingml/2006/chart"
    child = _replace_parts(_ooxml(ImportMediaTypeV1.XLSX), {"xl/worksheets/default.xml": (
        b'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
        b'<row r="1"><c r="B1"><v>120.25</v></c></row><row r="2"><c r="B2"><v>91</v></c></row>'
        b'</sheetData></worksheet>'
    )})
    chart = (f'<c:chartSpace xmlns:c="{chart_ns}" xmlns:r="{relations}"><c:chart><c:plotArea><c:barChart>'
             '<c:ser><c:tx><c:v>Revenue</c:v></c:tx><c:val><c:numRef><c:f>Data!$B$1:$B$2</c:f><c:numCache>'
             '<c:pt idx="0"><c:v>120.250</c:v></c:pt><c:pt idx="1"><c:v>98</c:v></c:pt>'
             '</c:numCache></c:numRef></c:val></c:ser></c:barChart></c:plotArea></c:chart>'
             '<c:externalData r:id="data"/></c:chartSpace>').encode()
    content = _ooxml(
        ImportMediaTypeV1.DOCX,
        main_relationships=((relations + "/chart", "charts/chart1.xml"),),
        main_content=f'<doc xmlns:c="{chart_ns}" xmlns:r="{relations}"><c:chart r:id="rId1"/></doc>'.encode(),
        extra_members=(
            ("word/charts/chart1.xml", chart),
            ("word/embeddings/data.xlsx", child),
            (
                "word/charts/_rels/chart1.xml.rels",
                (
                    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                    f'<Relationship Id="data" Type="{relations}/package" Target="../embeddings/data.xlsx"/>'
                    "</Relationships>"
                ).encode(),
            ),
        ),
        other_content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        types = archive.read("[Content_Types].xml").replace(b"</Types>", (
            b'<Override PartName="/word/charts/chart1.xml" '
            b'ContentType="application/vnd.openxmlformats-officedocument.drawingml.chart+xml"/></Types>'))
    content = _replace_parts(content, {"[Content_Types].xml": types})
    result = DeterministicFileFormatClassifierV1().classify(
        reader=_bind_reader(content), item=_item(content, ImportMediaTypeV1.DOCX)
    )
    assert result.status is FileFormatDetectionStateV1.ACCEPTED
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        items = tuple(chart_evidence(OOXMLPackageV1(archive)))
    assert all(item.part == "word/charts/chart1.xml" and item.series == 1 for item in items)
    assert [item.text.split(" 系列 1 ")[1] for item in items] == [
        "系列名称（图表字面量） Revenue",
        "值[1]（原格 Data!B1） 120.25",
        "值[2] 来源冲突，Data!B2 原格 91，图表缓存 98；无法确认图示精确值",
    ]


def test_embedded_workbook_consumes_parent_archive_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    child = _ooxml(ImportMediaTypeV1.XLSX)
    content = _embedded_word(child)
    with zipfile.ZipFile(io.BytesIO(content)) as parent, zipfile.ZipFile(io.BytesIO(child)) as workbook:
        maximum = len(parent.infolist()) + len(workbook.infolist()) - 1
    monkeypatch.setattr(classifier_module, "_ARCHIVE_MAXIMUM_MEMBERS", maximum)
    result = DeterministicFileFormatClassifierV1().classify(
        reader=_bind_reader(content), item=_item(content, ImportMediaTypeV1.DOCX),
    )
    assert result.finding_codes == ("archive_limit_exceeded",)


def test_embedded_workbook_invalid_cell_rejects_whole_candidate_with_part() -> None:
    child = _replace_parts(_ooxml(ImportMediaTypeV1.XLSX), {"xl/worksheets/default.xml": (
        b'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
        b'<row r="1"><c r="A0"><v>120</v></c></row></sheetData></worksheet>'
    )})
    with (
        zipfile.ZipFile(io.BytesIO(_embedded_word(child))) as archive,
        pytest.raises(DocumentParserRuntimeFailure) as raised,
    ):
        list(_embedded_workbook_nodes(OOXMLPackageV1(archive)))
    assert raised.value.issue is not None
    assert raised.value.issue.to_object() == {
        "reason_code": "workbook_cell_coordinate_invalid", "part": "attachments/data.xlsx",
        "object_type": "embedded_workbook",
    }


@pytest.mark.parametrize("valid", [True, False])
def test_passive_emf_requires_real_header_and_does_not_become_attachment(valid: bool) -> None:
    emf = bytearray(108)
    struct.pack_into("<II", emf, 0, 1, 88)
    emf[40:44] = b" EMF" if valid else b"FAKE"
    struct.pack_into("<II", emf, 48, len(emf), 2)
    struct.pack_into("<II", emf, 88, 14, 20)
    content = _ooxml(
        ImportMediaTypeV1.DOCX, extra_members=(("word/media/image.emf", bytes(emf)),),
        other_content_type="image/x-emf",
    )
    result = DeterministicFileFormatClassifierV1().classify(
        reader=_bind_reader(content), item=_item(content, ImportMediaTypeV1.DOCX),
    )
    assert (result.status is FileFormatDetectionStateV1.ACCEPTED) is valid


@pytest.mark.parametrize(("member", "payload", "accepted"), [
    ("word/", b"", True),
    ("word/media/", b"", True),
    ("word/", b"not a directory", False),
    ("word", b"file collides with implicit parent", False),
    ("docProps/vbaProject-notes.xml", b"<notes/>", True),
])
def test_directory_identity_and_ordinary_part_names(member: str, payload: bytes, accepted: bool) -> None:
    """目录不作为嵌入物，实际有内容的伪目录及文件/路径碰撞仍拒绝。"""
    raw = _ooxml(ImportMediaTypeV1.DOCX, extra_members=((member, payload),))
    result = DeterministicFileFormatClassifierV1().classify(
        reader=_bind_reader(raw), item=_item(raw, ImportMediaTypeV1.DOCX),
    )
    assert (result.status is FileFormatDetectionStateV1.ACCEPTED) is accepted
    if not accepted:
        assert result.finding_codes == ("ooxml_path_invalid",)


@pytest.mark.parametrize("content_type", ["application/vnd.ms-office.vbaProject", "application/octet-stream"])
def test_unused_default_is_not_an_actual_capability(content_type: str) -> None:
    """只有实际部件采用的有效类型才描述能力，无用 Default 不能制造宏或嵌入物。"""
    raw = _ooxml(ImportMediaTypeV1.DOCX)
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        types = archive.read("[Content_Types].xml")
    types = types.replace(b"</Types>", f'<Default Extension="bin" ContentType="{content_type}"/></Types>'.encode())
    raw = _replace_parts(raw, {"[Content_Types].xml": types})
    result = DeterministicFileFormatClassifierV1().classify(
        reader=_bind_reader(raw), item=_item(raw, ImportMediaTypeV1.DOCX),
    )
    assert result.status is FileFormatDetectionStateV1.ACCEPTED


@pytest.mark.parametrize("target", ["custom/sheet%201.xml", "custom/%64ata.xml", "custom/sheet%2520.xml"])
def test_workbook_relationships_bind_all_three_stages(tmp_path: Path, target: str) -> None:
    """分类、预检及原格溯源按同一 URI 身份找到非默认工作表，百分号仅解码一次。"""
    raw = _ooxml(ImportMediaTypeV1.XLSX)
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        relations = archive.read("xl/_rels/workbook.xml.rels").replace(b"worksheets/default.xml", target.encode())
    worksheet = (
        '<?xml version="1.0" encoding="UTF-16"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
        '<row r="1"><c r="A1" t="inlineStr"><is><t><![CDATA[中文 <!DOCTYPE 示例>]]></t></is></c>'
        '<c r="B1"><v>42.5</v></c></row></sheetData></worksheet>'
    ).encode("utf-16")
    raw = _replace_parts(raw, {
        "xl/_rels/workbook.xml.rels": relations, "xl/worksheets/default.xml": None, "xl/" + target: worksheet,
    })
    result = DeterministicFileFormatClassifierV1().classify(
        reader=_bind_reader(raw), item=_item(raw, ImportMediaTypeV1.XLSX),
    )
    assert result.status is FileFormatDetectionStateV1.ACCEPTED
    path = tmp_path / "source.xlsx"
    path.write_bytes(raw)
    assert _container_counts(path, media_type=ImportMediaTypeV1.XLSX, deadline_ns=2**63 - 1)[:3] == (1, 1, 2)
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        cells = XlsxCellProvenanceV1(archive)._sheet(1)[1]
        view = docling_ooxml_view_v1(OOXMLPackageV1(archive), check_deadline=lambda: None)
        if "%64" in target:
            assert view is not None
            with view, zipfile.ZipFile(view) as normalized:
                assert normalized.read(normalize_part_name_v1("xl/" + target)[0]) == worksheet
                assert b"/xl/custom/data.xml" in normalized.read("xl/_rels/workbook.xml.rels")
        else:
            assert view is None
    assert cells["A1"].text == "中文 <!DOCTYPE 示例>"
    assert cells["B1"].literal == "42.5"


@pytest.mark.parametrize(("prefix", "encoding"), [("ns0", "utf-8"), ("", "utf-16le"), ("ns0", "utf-16be")])
def test_word_backend_view_preserves_bytes_and_qname_bindings(prefix: str, encoding: str) -> None:
    """合法前缀在后端视图补 w 别名，UTF-16、未知扩展及 QName 值保持原始字节。"""
    namespace = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    tag = prefix + ":" if prefix else ""
    binding = "xmlns:" + prefix if prefix else "xmlns"
    document = (
        f'<?xml version="1.0" encoding="{encoding}"?>'
        f'<{tag}document {binding}="{namespace}" xmlns:custom="urn:example:extension" '
        'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" mc:Ignorable="custom">'
        f'<{tag}body><{tag}p><{tag}r><{tag}t>中文正文</{tag}t></{tag}r></{tag}p>'
        f'</{tag}body></{tag}document>'
    ).encode(encoding)
    raw = _ooxml(ImportMediaTypeV1.DOCX, main_content=document)
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        view = docling_ooxml_view_v1(OOXMLPackageV1(archive), check_deadline=lambda: None)
        assert view is not None
        with view, zipfile.ZipFile(view) as normalized:
            changed = normalized.read("word/document.xml")
            alias = f' xmlns:w="{namespace}"'.encode(encoding)
            assert changed.replace(alias, b"", 1) == document
            bindings: dict[str, str] = {}

            def record_binding(prefix: str | None, uri: str | None) -> None:
                """从实际 XML 声明读取前缀绑定，包含默认命名空间。"""
                assert uri is not None
                bindings[prefix or ""] = uri

            parser = expat.ParserCreate(namespace_separator="}")
            parser.StartNamespaceDeclHandler = record_binding
            parser.Parse(changed, True)
            assert bindings["w"] == namespace and bindings["custom"] == "urn:example:extension"
            assert ElementTree.tostring(ElementTree.fromstring(changed)) == ElementTree.tostring(
                ElementTree.fromstring(document),
            )
            for part in archive.namelist():
                if part != "word/document.xml":
                    assert normalized.read(part) == archive.read(part)
    with zipfile.ZipFile(io.BytesIO(_ooxml(
        ImportMediaTypeV1.DOCX, main_content=changed,
    ))) as archive:
        assert docling_ooxml_view_v1(OOXMLPackageV1(archive), check_deadline=lambda: None) is None


@pytest.mark.parametrize("object_type", ["Note", "Button"])
def test_vml_acceptance_requires_real_static_comment_binding(object_type: str) -> None:
    """普通批注的 VML 通过；同样的部件和关系不能放行按钮控件。"""
    raw = _ooxml(ImportMediaTypeV1.XLSX)
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        types = archive.read("[Content_Types].xml").replace(b"</Types>", (
            b'<Default Extension="vml" ContentType="application/vnd.openxmlformats-officedocument.vmlDrawing"/>'
            b'<Override PartName="/xl/comments.xml" '
            b'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.comments+xml"/></Types>'
        ))
    raw = _replace_parts(raw, {
        "[Content_Types].xml": types,
        "xl/worksheets/default.xml": (
            b'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            b'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            b'<sheetData/><legacyDrawing r:id="drawing"/></worksheet>'
        ),
        "xl/worksheets/_rels/default.xml.rels": (
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            + ''.join(f'<Relationship Id="{key}" Type="http://schemas.openxmlformats.org/'
                      f'officeDocument/2006/relationships/{kind}" Target="../{target}"/>' for key, kind, target in (
                          ("comments", "comments", "comments.xml"), ("drawing", "vmlDrawing", "notes.vml"),
                      )) + '</Relationships>'
        ).encode(),
        "xl/comments.xml": (
            b'<comments xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            b'<authors><author>User</author></authors><commentList><comment ref="A1" authorId="0">'
            b'<text><t>Ordinary comment</t></text></comment></commentList></comments>'
        ),
        "xl/notes.vml": (
            '<xml xmlns:v="urn:schemas-microsoft-com:vml" xmlns:x="urn:schemas-microsoft-com:office:excel">'
            f'<v:shape><x:ClientData ObjectType="{object_type}"><x:Row>0</x:Row><x:Column>0</x:Column>'
            '</x:ClientData></v:shape></xml>'
        ).encode(),
    })
    with patch.object(zipfile.ZipFile, "open", autospec=True, side_effect=zipfile.ZipFile.open) as opened:
        result = DeterministicFileFormatClassifierV1().classify(
            reader=_bind_reader(raw), item=_item(raw, ImportMediaTypeV1.XLSX),
        )
    assert (result.status is FileFormatDetectionStateV1.ACCEPTED) is (object_type == "Note")
    if object_type == "Button":
        assert "ooxml_activex_detected" in result.finding_codes
    # 一次读取原字节计算摘要，一次 XML 解析同时完成批注绑定与语法校验。
    assert sum(getattr(call.args[1], "filename", call.args[1]) == "xl/worksheets/default.xml"
               for call in opened.call_args_list) == 2


def test_pdf_acceptance_requires_injected_deep_structure_evidence() -> None:
    """验证 PDF 只有取得注入的深层结构证据后才能被接受。"""
    content = _pdf()
    reader = _bind_reader(content)
    result = DeterministicFileFormatClassifierV1(pdf_structure_verifier=_PDFVerifier(_pdf_evidence())).classify(
        reader=reader, item=_item(content, ImportMediaTypeV1.TEXT_PDF)
    )

    assert result.status is FileFormatDetectionStateV1.ACCEPTED
    assert result.detected_media_type is ImportMediaTypeV1.TEXT_PDF
    assert result.finding_codes == ()
    assert result.container_inventory_digest is None
    assert result.probe_inventory_digest.startswith("sha256:")
    assert reader.shared_offset == 23
    assert reader.verify_count == 3


def test_pdf_without_deep_verifier_fails_closed_as_structure_invalid() -> None:
    """验证缺少深层验证器时 PDF 以结构无效失败关闭。"""
    content = _pdf()
    result = DeterministicFileFormatClassifierV1().classify(
        reader=_bind_reader(content), item=_item(content, ImportMediaTypeV1.TEXT_PDF)
    )

    assert result.status is FileFormatDetectionStateV1.UNVERIFIABLE
    assert result.finding_codes == ("pdf_structure_invalid",)


@pytest.mark.parametrize("suffix", [b"payload", b"\n%%EOF\n"])
def test_pdf_tail_structure_is_decided_by_the_deep_verifier(suffix: bytes) -> None:
    """尾随载荷由核对交叉引用的工作器拒绝，分类器只消费真实结构证据。"""
    content = _pdf() + suffix
    result = DeterministicFileFormatClassifierV1(
        pdf_structure_verifier=_PDFVerifier(_pdf_evidence(structure_valid=False)),
    ).classify(
        reader=_bind_reader(content), item=_item(content, ImportMediaTypeV1.TEXT_PDF)
    )

    assert result.status is FileFormatDetectionStateV1.REJECTED
    assert result.finding_codes == ("pdf_structure_invalid",)


def test_pdf_literal_eof_in_body_does_not_replace_structure_evidence() -> None:
    """PDF 字符串字面量中的 %%EOF 标记不替代深层结构证据。"""
    content = _pdf().replace(b"/Type /Catalog", b"/Type /Catalog /Title (%%EOF)")
    result = DeterministicFileFormatClassifierV1(pdf_structure_verifier=_PDFVerifier(_pdf_evidence())).classify(
        reader=_bind_reader(content), item=_item(content, ImportMediaTypeV1.TEXT_PDF),
    )
    assert result.status is FileFormatDetectionStateV1.ACCEPTED


def test_pdf_maps_deep_findings_in_frozen_order() -> None:
    """验证 PDF 深层结构发现按冻结顺序映射。"""
    content = _pdf()
    result = DeterministicFileFormatClassifierV1(
        pdf_structure_verifier=_PDFVerifier(
            _pdf_evidence(structure_valid=False, encrypted=True, active_content=True, embedded_content=True)
        )
    ).classify(reader=_bind_reader(content), item=_item(content, ImportMediaTypeV1.TEXT_PDF))

    assert result.finding_codes == (
        "pdf_structure_invalid",
        "pdf_encrypted",
        "pdf_active_content",
        "pdf_embedded_content",
    )


@pytest.mark.parametrize(
    ("failure", "finding"),
    [
        pytest.param(PDFStructureVerificationError("invalid"), "pdf_structure_invalid", id="error"),
        pytest.param(PDFStructureVerificationTimeout("timeout"), "classifier_timeout", id="timeout"),
    ],
)
def test_pdf_worker_failure_is_unverifiable(failure: Exception, finding: str) -> None:
    """验证 PDF 工作进程故障只形成不可验证结果。"""
    content = _pdf()
    result = DeterministicFileFormatClassifierV1(pdf_structure_verifier=_PDFVerifier(failure)).classify(
        reader=_bind_reader(content), item=_item(content, ImportMediaTypeV1.TEXT_PDF)
    )

    assert result.status is FileFormatDetectionStateV1.UNVERIFIABLE
    assert result.finding_codes == (finding,)


@pytest.mark.parametrize("media_type", [ImportMediaTypeV1.DOCX, ImportMediaTypeV1.XLSX])
def test_ooxml_accepts_complete_container_without_changing_shared_offset(media_type: ImportMediaTypeV1) -> None:
    """验证完整 OOXML 容器被接受且共享读取偏移保持不变。"""
    content = _ooxml(media_type)
    reader = _bind_reader(content)
    result = DeterministicFileFormatClassifierV1().classify(reader=reader, item=_item(content, media_type))

    assert result.status is FileFormatDetectionStateV1.ACCEPTED
    assert result.detected_media_type is media_type
    assert result.finding_codes == ()
    assert result.container_inventory_digest is not None
    assert reader.shared_offset == 23
    assert reader.verify_count == 3


@pytest.mark.parametrize("media_type", [ImportMediaTypeV1.DOCX, ImportMediaTypeV1.XLSX])
def test_ooxml_accepts_main_content_type_from_default(media_type: ImportMediaTypeV1) -> None:
    """合法 OPC Default 声明同样能识别主部件，并保留来源稳定性复核。"""
    content = _ooxml(media_type, main_type_as_default=True)
    reader = _bind_reader(content)
    result = DeterministicFileFormatClassifierV1().classify(reader=reader, item=_item(content, media_type))

    assert result.status is FileFormatDetectionStateV1.ACCEPTED
    assert result.detected_media_type is media_type
    assert result.finding_codes == ()
    assert result.container_inventory_digest is not None
    assert reader.shared_offset == 23
    assert reader.verify_count == 3


@pytest.mark.parametrize("media_type", [ImportMediaTypeV1.DOCX, ImportMediaTypeV1.XLSX])
def test_ooxml_main_part_location_comes_from_root_relationship(
    media_type: ImportMediaTypeV1, tmp_path: Path,
) -> None:
    """移动整个正文目录后，准入、资源计数和原格溯源仍绑定根关系中的同一原件。"""
    original = _ooxml(media_type)
    old = "word/" if media_type is ImportMediaTypeV1.DOCX else "xl/"
    changed = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(original)) as source, zipfile.ZipFile(changed, "w") as target:
        for item in source.infolist():
            target.writestr(
                item.filename.replace(old, "content/"), source.read(item).replace(old.encode(), b"content/"),
            )
    content = changed.getvalue()
    result = DeterministicFileFormatClassifierV1().classify(
        reader=_bind_reader(content), item=_item(content, media_type),
    )
    assert result.status is FileFormatDetectionStateV1.ACCEPTED
    path = tmp_path / "relocated.zip"
    path.write_bytes(content)
    counts = _container_counts(path, media_type=media_type, deadline_ns=10**30)
    if media_type is ImportMediaTypeV1.XLSX:
        with zipfile.ZipFile(path) as archive:
            provenance = XlsxCellProvenanceV1(archive)
            assert provenance._sheet(1)[0] == "Data"
        assert counts[1] == 1


@pytest.mark.parametrize("part", ["[Content_Types].xml", "_rels/.rels", "word/document.xml"])
def test_ooxml_rejects_nested_metadata_and_actual_body_doctype(part: str) -> None:
    """扁平元数据不能嵌套；正文中的真实 DTD 必须在转换前拒绝。"""
    original = _ooxml(ImportMediaTypeV1.DOCX)
    with zipfile.ZipFile(io.BytesIO(original)) as source:
        value = source.read(part)
    if part == "word/document.xml":
        value = b'<!DOCTYPE document [<!ENTITY value "payload">]>' + value
    else:
        root = b"Types" if part == "[Content_Types].xml" else b"Relationships"
        start = value.index(b">", value.index(b"?>") + 2) + 1
        value = value[:start] + b"<" + root + b">" + value[start:]
        value = value.replace(b"</" + root + b">", b"</" + root + b"></" + root + b">")
    content = _replace_parts(original, {part: value})
    result = DeterministicFileFormatClassifierV1().classify(
        reader=_bind_reader(content), item=_item(content, ImportMediaTypeV1.DOCX),
    )
    assert result.status is FileFormatDetectionStateV1.REJECTED
    assert result.finding_codes == ({
        "[Content_Types].xml": "ooxml_content_types_invalid", "_rels/.rels": "ooxml_main_part_invalid",
        "word/document.xml": "ooxml_zip_invalid",
    }[part],)


@pytest.mark.parametrize("media_type", [ImportMediaTypeV1.DOCX, ImportMediaTypeV1.XLSX])
def test_ooxml_wrong_override_cannot_fall_back_to_valid_default(media_type: ImportMediaTypeV1) -> None:
    """显式错误 Override 必须覆盖合法 Default，不能借回退接受类型不符的主部件。"""
    content = _ooxml(media_type, main_type_as_default=True, main_type_override="application/xml")
    result = DeterministicFileFormatClassifierV1().classify(
        reader=_bind_reader(content), item=_item(content, media_type),
    )

    assert result.status is FileFormatDetectionStateV1.REJECTED
    assert result.detected_media_type is None
    assert "ooxml_main_part_invalid" in result.finding_codes


@pytest.mark.parametrize(
    ("include_main_part", "external_root", "extra_members", "expected_finding"),
    [
        pytest.param(False, False, (), "ooxml_main_part_invalid", id="missing-main"),
        pytest.param(True, True, (), "ooxml_external_relationship_detected", id="external-root"),
        pytest.param(
            True, False, (("xl/vbaProject.bin", b"macro"),), "ooxml_macro_detected", id="macro",
        ),
    ],
)
def test_ooxml_default_main_type_keeps_structure_and_capability_boundaries(
    include_main_part: bool,
    external_root: bool,
    extra_members: tuple[tuple[str, bytes], ...],
    expected_finding: str,
) -> None:
    """合法 Default 只提供类型映射，不能替代主部件、根关系或禁用能力的校验。"""
    content = _ooxml(
        ImportMediaTypeV1.XLSX,
        main_type_as_default=True,
        include_main_part=include_main_part,
        external_root=external_root,
        extra_members=extra_members,
        binary_content_type="application/vnd.ms-office.vbaProject",
    )
    result = DeterministicFileFormatClassifierV1().classify(
        reader=_bind_reader(content), item=_item(content, ImportMediaTypeV1.XLSX),
    )

    assert result.status is FileFormatDetectionStateV1.REJECTED
    assert expected_finding in result.finding_codes


def test_ooxml_detected_type_must_match_manifest_declaration() -> None:
    """验证 OOXML 实际类型必须与导入清单声明一致。"""
    content = _ooxml(ImportMediaTypeV1.DOCX)
    result = DeterministicFileFormatClassifierV1().classify(
        reader=_bind_reader(content), item=_item(content, ImportMediaTypeV1.XLSX)
    )

    assert result.status is FileFormatDetectionStateV1.REJECTED
    assert result.detected_media_type is ImportMediaTypeV1.DOCX
    assert result.finding_codes == ("declared_detected_mismatch",)


def test_ooxml_requires_main_part_bound_by_root_relationship_and_content_type() -> None:
    """验证 OOXML 主部件同时由根关系和内容类型绑定。"""
    content = _ooxml(ImportMediaTypeV1.DOCX, include_main_part=False)
    result = DeterministicFileFormatClassifierV1().classify(
        reader=_bind_reader(content), item=_item(content, ImportMediaTypeV1.DOCX)
    )

    assert result.status is FileFormatDetectionStateV1.REJECTED
    assert result.finding_codes == ("ooxml_main_part_invalid",)


def test_ooxml_rejects_duplicate_central_member_names() -> None:
    """验证 OOXML 拒绝中央目录中的重复成员名。"""
    with pytest.warns(UserWarning, match="Duplicate name"):
        content = _ooxml(
            ImportMediaTypeV1.DOCX,
            extra_members=(("word/document.xml", b"duplicate"),),
        )
    result = DeterministicFileFormatClassifierV1().classify(
        reader=_bind_reader(content), item=_item(content, ImportMediaTypeV1.DOCX)
    )

    assert result.status is FileFormatDetectionStateV1.REJECTED
    assert result.finding_codes == ("ooxml_path_invalid",)


def test_ooxml_rejects_encrypted_zip_member() -> None:
    """验证 OOXML 拒绝任何标记为加密的 ZIP 成员。"""
    content = _mark_first_zip_member_encrypted(_ooxml(ImportMediaTypeV1.DOCX))
    result = DeterministicFileFormatClassifierV1().classify(
        reader=_bind_reader(content), item=_item(content, ImportMediaTypeV1.DOCX)
    )

    assert result.status is FileFormatDetectionStateV1.REJECTED
    assert result.finding_codes == ("ooxml_zip_invalid",)


@pytest.mark.parametrize(
    ("extra_members", "external_root", "expected"),
    [
        pytest.param((("word/vbaProject.bin", b"macro"),), False, "ooxml_macro_detected", id="macro"),
        pytest.param((("word/activeX/activeX1.bin", b"active"),), False, "ooxml_activex_detected", id="activex"),
        pytest.param((("word/oleObject1.bin", b"ole"),), False, "ooxml_ole_detected", id="ole"),
        pytest.param((("word/embeddings/item1.bin", b"item"),), False, "ooxml_embedding_detected", id="embedding"),
        pytest.param((), True, "ooxml_external_relationship_detected", id="external-relationship"),
        pytest.param(
            (("custom/payload.bin", _ooxml(ImportMediaTypeV1.XLSX)),),
            False,
            "ooxml_embedding_detected",
            id="nested-zip",
        ),
    ],
)
def test_ooxml_rejects_forbidden_capabilities(
    extra_members: tuple[tuple[str, bytes], ...],
    external_root: bool,
    expected: str,
) -> None:
    """验证 OOXML 容器拒绝宏、外部关系等冻结禁用能力。"""
    content_type = {
        "ooxml_macro_detected": "application/vnd.ms-office.vbaProject",
        "ooxml_activex_detected": "application/vnd.ms-office.activeX",
        "ooxml_ole_detected": "application/vnd.openxmlformats-officedocument.oleObject",
    }.get(expected, "application/octet-stream")
    content = _ooxml(
        ImportMediaTypeV1.DOCX, extra_members=extra_members, external_root=external_root,
        binary_content_type=content_type,
    )
    result = DeterministicFileFormatClassifierV1().classify(
        reader=_bind_reader(content), item=_item(content, ImportMediaTypeV1.DOCX)
    )

    assert result.status is FileFormatDetectionStateV1.REJECTED
    assert expected in result.finding_codes


@pytest.mark.parametrize(
    ("target", "relation", "content_type", "accepted"),
    [
        ("../printerSettings/printerSettings1.bin", "printerSettings", "printerSettings", True),
        ("../printerSettings/device-profile.bin", "printerSettings", "printerSettings", True),
        ("../printerSettings/printerSettings1.bin", "image", "printerSettings", False),
        ("../printerSettings/printerSettings1.bin", "printerSettings", "octet-stream", False),
        ("../embeddings/payload.bin", "printerSettings", "printerSettings", True),
    ],
)
def test_xlsx_printer_settings_requires_matching_part_relation_and_type(
    target: str, relation: str, content_type: str, accepted: bool,
) -> None:
    """打印设置按实际关系和类型准入，目录名不决定是否为嵌入内容。"""
    part = ("xl/printerSettings/" + target.rsplit("/", maxsplit=1)[-1]
            if target.startswith("../printerSettings/") else "xl/embeddings/payload.bin")
    relationships = (
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/'
        f'officeDocument/2006/relationships/{relation}" '
        f'Target="{target}"/></Relationships>'
    ).encode()
    content = _ooxml(
        ImportMediaTypeV1.XLSX,
        binary_content_type="application/vnd.openxmlformats-officedocument.spreadsheetml." + content_type,
        main_content=(
            b'<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            b'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            b'<sheets><sheet name="Data" sheetId="1" r:id="rId1"/></sheets></workbook>'
        ),
        main_relationships=((
            "http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet",
            "worksheets/sheet1.xml",
        ),),
        extra_members=(
            ("xl/worksheets/sheet1.xml", b"<worksheet/>"),
            ("xl/worksheets/_rels/sheet1.xml.rels", relationships),
            (part, b"printer settings"),
        ),
    )
    result = DeterministicFileFormatClassifierV1().classify(
        reader=_bind_reader(content), item=_item(content, ImportMediaTypeV1.XLSX)
    )
    assert (result.status is FileFormatDetectionStateV1.ACCEPTED) is accepted
    if not accepted:
        assert "ooxml_embedding_detected" in result.finding_codes


def test_xlsx_printer_settings_requires_workbook_referenced_worksheet() -> None:
    """孤立工作表的关系不能把二进制部件伪装成合法打印设置。"""
    content = _ooxml(
        ImportMediaTypeV1.XLSX,
        binary_content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.printerSettings",
        extra_members=(
            ("xl/worksheets/sheet7.xml", b"<worksheet/>"),
            ("xl/worksheets/_rels/sheet7.xml.rels", (
                b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                b'<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/'
                b'officeDocument/2006/relationships/printerSettings" '
                b'Target="../printerSettings/custom.bin"/></Relationships>'
            )),
            ("xl/printerSettings/custom.bin", b"printer settings"),
        ),
    )
    result = DeterministicFileFormatClassifierV1().classify(
        reader=_bind_reader(content), item=_item(content, ImportMediaTypeV1.XLSX)
    )
    assert result.status is FileFormatDetectionStateV1.REJECTED
    assert "ooxml_embedding_detected" in result.finding_codes


def test_ooxml_rejects_unrecognized_executable_part_with_text_declaration() -> None:
    """任意脚本后缀即使声明为 text/plain 也不属于可解析的被动部件。"""
    content = _ooxml(
        ImportMediaTypeV1.DOCX,
        extra_members=(("word/scripts/entry.ps1", b"Write-Host bypass"),),
        other_content_type="text/plain",
    )
    result = DeterministicFileFormatClassifierV1().classify(
        reader=_bind_reader(content), item=_item(content, ImportMediaTypeV1.DOCX)
    )
    assert result.status is FileFormatDetectionStateV1.REJECTED
    assert "ooxml_embedding_detected" in result.finding_codes


@pytest.mark.parametrize(
    ("relationship_type", "expected"),
    [
        pytest.param(
            "http://schemas.microsoft.com/office/2006/relationships/vbaProject",
            "ooxml_macro_detected",
            id="vba-project",
        ),
        pytest.param(
            "http://schemas.microsoft.com/office/2006/relationships/%76baProject",
            "ooxml_macro_detected",
            id="encoded-vba-project",
        ),
        pytest.param(
            "http://schemas.microsoft.com/office/2006/relationships/VBAPROJECTSIGNATUREV3",
            "ooxml_macro_detected",
            id="vba-signature-casefold",
        ),
        pytest.param(
            "http://schemas.openxmlformats.org/officeDocument/2006/relationships/control",
            "ooxml_activex_detected",
            id="activex-control",
        ),
        pytest.param(
            "http://schemas.openxmlformats.org/officeDocument/2006/relationships/oleObject",
            "ooxml_ole_detected",
            id="ole-object",
        ),
        pytest.param(
            "http://schemas.openxmlformats.org/officeDocument/2006/relationships/package",
            "ooxml_embedding_detected",
            id="embedded-package",
        ),
        pytest.param(
            "http://schemas.openxmlformats.org/officeDocument/2006/relationships/externalLink",
            "ooxml_external_relationship_detected",
            id="external-link",
        ),
        pytest.param(
            "http://schemas.openxmlformats.org/officeDocument/2006/relationships/queryTable",
            "ooxml_external_relationship_detected",
            id="query-table",
        ),
    ],
)
def test_ooxml_rejects_forbidden_relationship_type_with_disguised_target(
    relationship_type: str,
    expected: str,
) -> None:
    """关系类型已声明禁用能力时，改名为普通 XML 目标也不能绕过分类。"""

    content = _ooxml(
        ImportMediaTypeV1.DOCX,
        extra_members=(("custom/evil.xml", b"<payload/>"),),
        main_relationships=((relationship_type, "../custom/evil.xml"),),
    )
    result = DeterministicFileFormatClassifierV1().classify(
        reader=_bind_reader(content), item=_item(content, ImportMediaTypeV1.DOCX)
    )

    assert result.status is FileFormatDetectionStateV1.REJECTED
    assert expected in result.finding_codes


@pytest.mark.parametrize("media_type", [ImportMediaTypeV1.DOCX, ImportMediaTypeV1.XLSX])
def test_ooxml_keeps_ordinary_internal_relationship_allowed(media_type: ImportMediaTypeV1) -> None:
    """合法内部样式关系在 DOCX/XLSX 中通过分类。"""

    main_directory = "word" if media_type is ImportMediaTypeV1.DOCX else "xl"
    content = _ooxml(
        media_type,
        extra_members=((f"{main_directory}/styles.xml", b"<styles/>"),),
        main_relationships=(
            (
                "http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles",
                "styles.xml",
            ),
        ),
    )
    result = DeterministicFileFormatClassifierV1().classify(
        reader=_bind_reader(content), item=_item(content, media_type)
    )

    assert result.status is FileFormatDetectionStateV1.ACCEPTED
    assert result.finding_codes == ()


@pytest.mark.parametrize("content_type, relationship, finding", [
    ("application/vnd.example.vbarcodes+xml", "https://example.test/metadata/vbaProject", None),
    ("application/vnd.ms-word.macroCache+xml", "https://example.test/metadata/cache", "ooxml_macro_detected"),
    ("application/xml", "http://schemas.microsoft.com/office/2006/relationships/wordVbaData", "ooxml_macro_detected"),
])
def test_ooxml_capability_identity_is_not_an_arbitrary_keyword(
    content_type: str, relationship: str, finding: str | None,
) -> None:
    """自定义类型中的同名词语不会误判；真实 Office 宏类型和关系仍各自阻止准入。"""
    content = _ooxml(ImportMediaTypeV1.DOCX, extra_members=(("custom/item.xml", b"<item/>"),),
                     main_relationships=((relationship, "../custom/item.xml"),))
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        metadata = archive.read("[Content_Types].xml").replace(
            b"</Types>", f'<Override PartName="/custom/item.xml" ContentType="{content_type}"/></Types>'.encode(),
        )
    content = _replace_parts(content, {"[Content_Types].xml": metadata})
    result = DeterministicFileFormatClassifierV1().classify(
        reader=_bind_reader(content), item=_item(content, ImportMediaTypeV1.DOCX),
    )
    assert (result.status is FileFormatDetectionStateV1.ACCEPTED) is (finding is None)
    assert result.finding_codes == (() if finding is None else (finding,))


@pytest.mark.parametrize(
    "path",
    [
        pytest.param("../escape.xml", id="escape"),
        pytest.param("word\\alias.xml", id="backslash"),
        pytest.param("word/../alias.xml", id="dotdot"),
    ],
)
def test_ooxml_rejects_unsafe_member_paths(path: str) -> None:
    """验证 OOXML 拒绝可逃逸或不规范的归档成员路径。"""
    archive_path = "word/alias.xml" if "\\" in path else path
    content = _ooxml(ImportMediaTypeV1.DOCX, extra_members=((archive_path, b"x"),))
    if "\\" in path:
        content = content.replace(b"word/alias.xml", b"word\\alias.xml")
    result = DeterministicFileFormatClassifierV1().classify(
        reader=_bind_reader(content), item=_item(content, ImportMediaTypeV1.DOCX)
    )

    assert result.status is FileFormatDetectionStateV1.REJECTED
    assert result.finding_codes == ("ooxml_path_invalid",)


def test_ooxml_rejects_casefold_aliases() -> None:
    """验证 OOXML 拒绝大小写折叠后产生别名的成员。"""
    content = _ooxml(ImportMediaTypeV1.DOCX, extra_members=(("WORD/DOCUMENT.XML", b"alias"),))
    result = DeterministicFileFormatClassifierV1().classify(
        reader=_bind_reader(content), item=_item(content, ImportMediaTypeV1.DOCX)
    )

    assert result.finding_codes == ("ooxml_path_invalid",)


def test_ooxml_rejects_trailing_polyglot_payload() -> None:
    """验证 OOXML 拒绝 ZIP 尾部附加的多格式载荷。"""
    content = _ooxml(ImportMediaTypeV1.DOCX) + b"trailing"
    result = DeterministicFileFormatClassifierV1().classify(
        reader=_bind_reader(content), item=_item(content, ImportMediaTypeV1.DOCX)
    )

    assert result.status is FileFormatDetectionStateV1.REJECTED
    assert result.finding_codes == ("polyglot_or_trailing_payload",)


def test_ooxml_rejects_expansion_ratio_over_frozen_limit() -> None:
    """验证 OOXML 解压膨胀率超过冻结上限时被拒绝。"""
    content = _ooxml(
        ImportMediaTypeV1.DOCX,
        extra_members=(("word/large.xml", b"0" * 1_000_000),),
        compression=zipfile.ZIP_DEFLATED,
    )
    result = DeterministicFileFormatClassifierV1().classify(
        reader=_bind_reader(content), item=_item(content, ImportMediaTypeV1.DOCX)
    )

    assert result.status is FileFormatDetectionStateV1.REJECTED
    assert result.finding_codes == ("archive_limit_exceeded",)


@pytest.mark.parametrize("media_type", [ImportMediaTypeV1.DOCX, ImportMediaTypeV1.XLSX])
def test_ooxml_uses_member_ratio_policy_without_a_second_aggregate_limit(
    monkeypatch: pytest.MonkeyPatch,
    media_type: ImportMediaTypeV1,
) -> None:
    """解压比例按单个成员校验；汇总值不施加额外比例上限。"""

    content = _ooxml(
        media_type,
        extra_members=(("padding.xml", b"<padding>" + b"0" * 100_000 + b"</padding>"),),
        compression=zipfile.ZIP_DEFLATED,
    )
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        members = archive.infolist()
    compressed = sum(member.compress_size for member in members)
    expanded = sum(member.file_size for member in members)
    assert expanded > compressed * 100
    boundary = max(member.file_size / member.compress_size for member in members)
    monkeypatch.setattr(classifier_module, "_ARCHIVE_MAXIMUM_EXPANSION_RATIO", boundary)

    accepted = DeterministicFileFormatClassifierV1().classify(
        reader=_bind_reader(content), item=_item(content, media_type)
    )

    assert accepted.status is FileFormatDetectionStateV1.ACCEPTED
    monkeypatch.setattr(classifier_module, "_ARCHIVE_MAXIMUM_EXPANSION_RATIO", boundary - 1)
    rejected = DeterministicFileFormatClassifierV1().classify(
        reader=_bind_reader(content), item=_item(content, media_type)
    )
    assert rejected.finding_codes == ("archive_limit_exceeded",)


def test_ooxml_rejects_nonempty_member_with_zero_compressed_size() -> None:
    """非空成员声明零压缩字节时仍由成员策略拒绝，不依赖汇总统计。"""

    content = bytearray(_ooxml(ImportMediaTypeV1.DOCX))
    struct.pack_into("<I", content, content.index(b"PK\x03\x04") + 18, 0)
    struct.pack_into("<I", content, content.index(b"PK\x01\x02") + 20, 0)
    source = bytes(content)

    result = DeterministicFileFormatClassifierV1().classify(
        reader=_bind_reader(source), item=_item(source, ImportMediaTypeV1.DOCX)
    )

    assert result.finding_codes == ("archive_limit_exceeded",)


def test_ooxml_rejects_total_expanded_size_even_when_each_member_fits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """逐成员比例检查不能代替独立的总体展开容量约束。"""

    content = _ooxml(ImportMediaTypeV1.DOCX)
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        sizes = [member.file_size for member in archive.infolist()]
    monkeypatch.setattr(classifier_module, "_ARCHIVE_MAXIMUM_EXPANDED_BYTES", max(sizes))
    assert sum(sizes) > max(sizes)

    result = DeterministicFileFormatClassifierV1().classify(
        reader=_bind_reader(content), item=_item(content, ImportMediaTypeV1.DOCX)
    )

    assert result.finding_codes == ("archive_limit_exceeded",)


def test_ooxml_rejects_cumulative_parsed_xml_bytes_across_metadata_parts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证所有元数据部件累计解析的 XML 字节受统一上限约束。"""
    content = _ooxml(ImportMediaTypeV1.DOCX)
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        parsed_sizes = [
            member.file_size
            for member in archive.infolist()
            if member.filename == "[Content_Types].xml" or member.filename.casefold().endswith(".rels")
        ]
    byte_limit = max(parsed_sizes)
    assert byte_limit < sum(parsed_sizes)
    monkeypatch.setattr(classifier_module, "_OOXML_MAXIMUM_PARSED_XML_BYTES", byte_limit)

    result = DeterministicFileFormatClassifierV1().classify(
        reader=_bind_reader(content), item=_item(content, ImportMediaTypeV1.DOCX)
    )

    assert result.status is FileFormatDetectionStateV1.REJECTED
    assert result.finding_codes == ("archive_limit_exceeded",)


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16-le", "utf-16-be"])
@pytest.mark.parametrize("has_doctype", [False, True])
@pytest.mark.parametrize("chunk_size", [7, 65_536], ids=["split", "whole"])
def test_ooxml_rejects_actual_doctype_across_encodings_and_chunk_boundaries(
    encoding: str,
    has_doctype: bool,
    chunk_size: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DTD 按 XML 语法拒绝，UTF-16 不能绕过，注释内的同名字节不是声明。"""

    media_type = ImportMediaTypeV1.DOCX if encoding == "utf-8" else ImportMediaTypeV1.XLSX
    original = _ooxml(media_type)
    changed = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(original)) as source, zipfile.ZipFile(changed, "w") as target:
        for member in source.infolist():
            content = source.read(member)
            if member.filename == "[Content_Types].xml":
                xml = content.decode("utf-8").split("?>", maxsplit=1)[1]
                declaration = '<!DOCTYPE Types [<!ENTITY extension "xml">]>'
                if has_doctype:
                    xml = xml.replace('Extension="xml"', 'Extension="&extension;"')
                else:
                    declaration = f"<!-- {declaration} -->"
                xml_encoding = "UTF-8" if encoding == "utf-8" else "UTF-16"
                bom = "" if encoding == "utf-8" else "\ufeff"
                content = (f'{bom}<?xml version="1.0" encoding="{xml_encoding}"?>{declaration}{xml}').encode(encoding)
            target.writestr(member, content)
    # 奇数分块同时穿过多字节编码和声明边界，不依赖固定 ASCII carry 长度。
    monkeypatch.setattr(classifier_module, "_XML_CHUNK_BYTES", chunk_size)
    content = changed.getvalue()
    result = DeterministicFileFormatClassifierV1().classify(
        reader=_bind_reader(content), item=_item(content, media_type),
    )

    if has_doctype:
        assert result.status is FileFormatDetectionStateV1.REJECTED
        assert result.finding_codes == ("ooxml_zip_invalid",)
    else:
        assert result.status is FileFormatDetectionStateV1.ACCEPTED
        assert result.finding_codes == ()


def test_ooxml_rejects_content_type_entry_before_semantic_inventory_exceeds_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证内容类型条目在语义清单超限前即触发拒绝。"""
    content = _ooxml(ImportMediaTypeV1.DOCX, extra_members=(("word/notes.txt", b"notes"),))
    monkeypatch.setattr(classifier_module, "_OOXML_MAXIMUM_SEMANTIC_ELEMENTS_PER_XML", 3)

    result = DeterministicFileFormatClassifierV1().classify(
        reader=_bind_reader(content), item=_item(content, ImportMediaTypeV1.DOCX)
    )

    assert result.status is FileFormatDetectionStateV1.REJECTED
    assert result.finding_codes == ("archive_limit_exceeded",)


def test_ooxml_relationship_limit_is_global_and_checked_before_local_set_insert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 OOXML 关系上限全局计数且先于局部集合写入检查。"""
    relationship_type = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles"
    content = _ooxml(
        ImportMediaTypeV1.DOCX,
        extra_members=(("word/styles.xml", b"<styles/>"), ("word/theme.xml", b"<theme/>")),
        main_relationships=((relationship_type, "styles.xml"), (relationship_type, "theme.xml")),
    )
    monkeypatch.setattr(classifier_module, "_OOXML_MAXIMUM_RELATIONSHIPS", 3)
    accepted = DeterministicFileFormatClassifierV1().classify(
        reader=_bind_reader(content), item=_item(content, ImportMediaTypeV1.DOCX)
    )
    assert accepted.status is FileFormatDetectionStateV1.ACCEPTED

    monkeypatch.setattr(classifier_module, "_OOXML_MAXIMUM_RELATIONSHIPS", 2)
    rejected = DeterministicFileFormatClassifierV1().classify(
        reader=_bind_reader(content), item=_item(content, ImportMediaTypeV1.DOCX)
    )
    assert rejected.status is FileFormatDetectionStateV1.REJECTED
    assert rejected.finding_codes == ("archive_limit_exceeded",)


def test_manifest_digest_mismatch_is_reported_before_container_read() -> None:
    """验证清单摘要不符在读取容器内容前精确报告。"""
    content = _ooxml(ImportMediaTypeV1.DOCX)
    item = _item(content, ImportMediaTypeV1.DOCX)
    item = replace(item, sha256="sha256:" + "f" * 64)
    result = DeterministicFileFormatClassifierV1().classify(reader=_bind_reader(content), item=item)

    assert result.status is FileFormatDetectionStateV1.UNVERIFIABLE
    assert result.finding_codes == ("source_digest_mismatch",)


def test_manifest_size_mismatch_is_reported_without_reading_source() -> None:
    """验证清单大小不符无需读取源文件即可报告。"""
    content = _ooxml(ImportMediaTypeV1.DOCX)
    item = replace(_item(content, ImportMediaTypeV1.DOCX), size_bytes=len(content) + 1)
    reader = _bind_reader(content)

    result = DeterministicFileFormatClassifierV1().classify(reader=reader, item=item)

    assert result.status is FileFormatDetectionStateV1.UNVERIFIABLE
    assert result.finding_codes == ("source_size_mismatch",)
    assert reader.verify_count == 0


@pytest.mark.parametrize(
    ("fail_on_verification", "expected_finding"),
    [
        (1, "source_changed_before_classification"),
        (2, "source_changed_during_classification_read"),
        (3, "source_changed_during_pdf_structure_check"),
    ],
)
def test_source_change_reports_the_exact_classification_stage(
    fail_on_verification: int,
    expected_finding: str,
) -> None:
    """验证源文件变化会标记发生变化的精确分类阶段。"""
    content = _pdf()
    _ACTIVE_CONTENT[_DESCRIPTOR] = content
    reader = _ChangingMemoryReader(content, fail_on_verification=fail_on_verification)
    classifier = DeterministicFileFormatClassifierV1(pdf_structure_verifier=_PDFVerifier(_pdf_evidence()))

    result = classifier.classify(reader=reader, item=_item(content, ImportMediaTypeV1.TEXT_PDF))

    assert result.status is FileFormatDetectionStateV1.UNVERIFIABLE
    assert result.finding_codes == (expected_finding,)
