"""在全新仓库外目录生成固定字节的 PDF、DOCX、XLSX 合成资料及验收事实清单。"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import zipfile
from dataclasses import dataclass
from pathlib import Path
from xml.sax.saxutils import escape

from scripts.common.console import print_pass
from scripts.common.repository_layout import REPOSITORY_ROOT

_NOTICE = "纯属虚构的知识库验证资料，不代表真实项目或运营数据。"
_XML = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
_OFFICE_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_WORD_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_SHEET_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_DEVELOPMENT_CASES = Path(__file__).with_name("internal_development_calibration_cases.json")


@dataclass(frozen=True)
class SampleFamily:
    """一组固定来源家族；用途隔离防止开发校准资料混入独立版本评测。"""

    purpose: str
    primary: str
    secondary: str
    identifier: str
    other_identifier: str
    capacity_mw: int
    other_capacity_mw: int
    inspection_days: int
    monthly_mwh: tuple[int, int, int]
    ambiguity_counterpart: tuple[str, int] | None = None


_FAMILIES = (
    SampleFamily(
        "internal_development",
        "星桥",
        "云澜",
        "XQ-2047-A",
        "YL-3188-B",
        12,
        18,
        30,
        (120, 135, 145),
        ambiguity_counterpart=("北辰", 14),
    ),
    SampleFamily("version_evaluation", "海岚", "松岳", "HL-5629-C", "SY-6741-D", 21, 27, 45, (210, 230, 250)),
    SampleFamily("lifecycle_disposable", "归零", "清溪", "GL-8902-E", "QX-9136-F", 9, 15, 20, (70, 80, 90)),
)


def _pdf(title: str, lines: list[str], *continuations: list[str]) -> bytes:
    """从原文行生成带 Unicode 映射的中文文本页，保留已有单页样本的字节身份。"""

    def page_object(content_ref: int) -> bytes:
        return (b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 4 0 R >> >> "
                + f"/Contents {content_ref} 0 R >>".encode("ascii"))

    def content_stream(page_lines: list[str], page: int) -> bytes:
        commands = []
        for index, text in enumerate([title, _NOTICE, *page_lines, f"合成资料 · 第 {page} 页"]):
            font_size = 18 if index == 0 else 11
            encoded = text.encode("utf-16-be").hex().upper()
            commands.append(f"BT 50 {785 - 35 * index} Td /F1 {font_size} Tf <{encoded}> Tj ET")
        content = "\n".join(commands).encode("ascii")
        return f"<< /Length {len(content)} >>\nstream\n".encode() + content + b"\nendstream"

    cmap = b"""/CIDInit /ProcSet findresource begin
12 dict begin begincmap
/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def
/CMapName /SampleUnicode def /CMapType 2 def
1 begincodespacerange <0000> <FFFF> endcodespacerange
1 beginbfrange <0000> <FFFF> <0000> endbfrange
endcmap CMapName currentdict /CMap defineresource pop end end"""
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        page_object(7),
        b"<< /Type /Font /Subtype /Type0 /BaseFont /STSong-Light /Encoding /UniGB-UCS2-H "
        b"/DescendantFonts [5 0 R] /ToUnicode 8 0 R >>",
        b"<< /Type /Font /Subtype /CIDFontType0 /BaseFont /STSong-Light "
        b"/CIDSystemInfo << /Registry (Adobe) /Ordering (GB1) /Supplement 4 >> "
        b"/FontDescriptor 6 0 R /DW 1000 /W [0 126 600] >>",
        b"<< /Type /FontDescriptor /FontName /STSong-Light /Flags 6 /FontBBox [-25 -254 1000 880] "
        b"/ItalicAngle 0 /Ascent 880 /Descent -120 /CapHeight 880 /StemV 80 >>",
        content_stream(lines, 1),
        f"<< /Length {len(cmap)} >>\nstream\n".encode() + cmap + b"\nendstream",
    ]
    page_refs = ["3 0 R"]
    for page, page_lines in enumerate(continuations, 2):
        page_number = len(objects) + 1
        page_refs.append(f"{page_number} 0 R")
        objects.extend((page_object(page_number + 1), content_stream(page_lines, page)))
    objects[1] = f"<< /Type /Pages /Kids [{' '.join(page_refs)}] /Count {len(page_refs)} >>".encode()
    result = bytearray(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for index, value in enumerate(objects, start=1):
        offsets.append(len(result))
        result.extend(f"{index} 0 obj\n".encode() + value + b"\nendobj\n")
    xref = len(result)
    result.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode())
    for offset in offsets[1:]:
        result.extend(f"{offset:010d} 00000 n \n".encode())
    result.extend(f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return bytes(result)


def _ooxml(main_part: str, content_type: str, members: dict[str, str]) -> bytes:
    """写入标准 OOXML 部件及关系，固定 ZIP 时间、顺序和存储方式以保证字节可复建。"""

    members = {
        **members,
        "[Content_Types].xml": (
            _XML + '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            f'<Override PartName="/{main_part}" ContentType="{content_type}"/>'
            + (
                '<Override PartName="/xl/worksheets/sheet1.xml" '
                'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
                if main_part == "xl/workbook.xml"
                else ""
            )
            + "</Types>"
        ),
        "_rels/.rels": (
            _XML + f'<Relationships xmlns="{_REL_NS}">'
            f'<Relationship Id="rId1" Type="{_OFFICE_REL}/officeDocument" Target="{main_part}"/>'
            "</Relationships>"
        ),
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in sorted(members.items()):
            entry = zipfile.ZipInfo(name, date_time=(2000, 1, 1, 0, 0, 0))
            entry.create_system = 3
            entry.external_attr = 0o100600 << 16
            entry.compress_type = zipfile.ZIP_STORED
            archive.writestr(entry, content.encode("utf-8"))
    return buffer.getvalue()


def _docx(title: str, lines: list[str]) -> bytes:
    """生成由普通可编辑段落组成的 Word 文档，不含宏、外链或宿主模板信息。"""

    paragraphs = "".join(
        '<w:p><w:r><w:rPr><w:rFonts w:eastAsia="宋体"/><w:sz w:val="24"/></w:rPr>'
        f"<w:t>{escape(line)}</w:t></w:r></w:p>"
        for line in (title, _NOTICE, *lines)
    )
    return _ooxml(
        "word/document.xml",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml",
        {
            "word/document.xml": (
                _XML + f'<w:document xmlns:w="{_WORD_NS}"><w:body>{paragraphs}'
                '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/>'
                '<w:pgMar w:top="1200" w:right="1200" w:bottom="1200" w:left="1200"/>'
                "</w:sectPr></w:body></w:document>"
            ),
        },
    )


def _xlsx(family: SampleFamily) -> bytes:
    """生成包含明确单位和已计算合计的工作表，避免依赖 Excel 首次打开时计算公式。"""

    rows: list[tuple[str | int, ...]] = [
        (f"{family.primary}示范站月度样本电量",),
        (_NOTICE,),
        ("资料编号", family.identifier),
        ("月份", "样本电量", "单位"),
        *((f"2027-{month:02d}", value, "MWh") for month, value in enumerate(family.monthly_mwh, start=1)),
        ("2027 年一季度合计", sum(family.monthly_mwh), "MWh"),
        ("以上是虚构样本电量，不证明真实发电或投运。",),
    ]
    return _worksheet(rows, "样本电量")


def _worksheet(rows: list[tuple[str | int, ...]], sheet: str) -> bytes:
    """用行中的原始数值写入单工作表；范围覆盖真实末行及末列。"""
    columns = max(len(row) for row in rows)
    last_cell = f"{chr(64 + columns)}{len(rows)}"
    xml_rows = []
    for row_number, row in enumerate(rows, start=1):
        cells = []
        for column, value in enumerate(row):
            reference = f"{chr(65 + column)}{row_number}"
            if isinstance(value, int):
                cells.append(f'<c r="{reference}"><v>{value}</v></c>')
            else:
                cells.append(f'<c r="{reference}" t="inlineStr"><is><t>{escape(value)}</t></is></c>')
        xml_rows.append(f'<row r="{row_number}">{"".join(cells)}</row>')
    return _ooxml(
        "xl/workbook.xml",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml",
        {
            "xl/workbook.xml": (
                _XML + f'<workbook xmlns="{_SHEET_NS}" xmlns:r="{_OFFICE_REL}">'
                f'<sheets><sheet name="{sheet}" sheetId="1" r:id="rId1"/></sheets></workbook>'
            ),
            "xl/_rels/workbook.xml.rels": (
                _XML + f'<Relationships xmlns="{_REL_NS}">'
                f'<Relationship Id="rId1" Type="{_OFFICE_REL}/worksheet" Target="worksheets/sheet1.xml"/>'
                "</Relationships>"
            ),
            "xl/worksheets/sheet1.xml": (
                _XML + f'<worksheet xmlns="{_SHEET_NS}"><dimension ref="A1:{last_cell}"/>'
                '<cols><col min="1" max="1" width="65" customWidth="1"/>'
                '<col min="2" max="3" width="18" customWidth="1"/></cols>'
                f'<sheetData>{"".join(xml_rows)}</sheetData></worksheet>'
            ),
        },
    )


def _sample_files(family: SampleFamily) -> dict[str, bytes]:
    """按来源家族生成三种真实容器格式的样本，文件名和正文只使用合成事实。"""

    pdf_title = f"{family.primary}示范站建设说明"
    docx_title = f"{family.secondary}示范站运维说明"
    files = {
        f"{pdf_title}.pdf": _pdf(
            pdf_title,
            [
                f"站点名称：{family.primary}示范站。",
                f"唯一编号：{family.identifier}。",
                f"计划装机容量：{family.capacity_mw} MW。",
                "计划并网月份：2027 年 6 月。",
                "本资料未记载实际并网日期，也不证明项目已投入运营。",
            ],
        ),
        f"{docx_title}.docx": _docx(
            docx_title,
            [
                f"站点名称：{family.secondary}示范站。",
                f"唯一编号：{family.other_identifier}。",
                f"计划装机容量：{family.other_capacity_mw} MW。",
                f"计划巡检周期：每 {family.inspection_days} 天一次。",
                "计划并网月份：2027 年 9 月。",
                "本资料未记载实际并网日期，也不证明巡检已执行。",
            ],
        ),
        f"{family.primary}示范站月度样本电量.xlsx": _xlsx(family),
    }
    if family.ambiguity_counterpart is not None:
        counterpart, capacity_mw = family.ambiguity_counterpart
        title = f"{counterpart}示范站建设说明"
        files[f"{title}.pdf"] = _pdf(
            title,
            [
                f"站点名称：{counterpart}示范站。",
                f"唯一编号：{family.identifier}。",
                f"计划装机容量：{capacity_mw} MW。",
                "计划并网月份：2027 年 8 月。",
                "本资料未记载实际并网日期，也不证明项目已投入运营。",
            ],
        )
    return files


def _development_cases(files: dict[str, bytes]) -> list[dict[str, object]]:
    """只从 Git 内六题清单取得问题与两阶段预期，并核对所指原文确在合成文件中。"""
    manifest = json.loads(_DEVELOPMENT_CASES.read_text(encoding="utf-8"))
    if (not isinstance(manifest, dict)
            or manifest.get("schema_version") != "kb.internal-development-calibration-cases/1"
            or not isinstance(manifest.get("cases"), list) or len(manifest["cases"]) != 6):
        raise ValueError("开发校准题清单结构不完整。")
    cases = manifest["cases"]
    validated_cases: list[dict[str, object]] = []
    fields = {"case_ref", "source_files", "question", "fact_basis", "expected_route",
              "expected_retrieval_status", "expected_retrieval_reason_code",
              "expected_answer_status", "expected_answer_reason_code", "expected"}
    refs: set[str] = set()
    for case in cases:
        if not isinstance(case, dict) or set(case) != fields or not all(
                isinstance(case[key], str) and case[key].strip()
                for key in fields - {"source_files", "fact_basis"}):
            raise ValueError("开发校准题存在缺失或未知字段。")
        ref = case["case_ref"]
        if ref in refs:
            raise ValueError("开发校准题引用重复。")
        refs.add(ref)
        sources, facts = case["source_files"], case["fact_basis"]
        if (not isinstance(sources, list) or not sources
                or not all(isinstance(name, str) and name in files for name in sources)
                or sources != sorted(set(sources))
                or not isinstance(facts, list) or not facts):
            raise ValueError(f"开发校准题 {ref} 的资料范围无效。")
        covered: set[str] = set()
        for fact in facts:
            if (not isinstance(fact, dict) or set(fact) != {"file", "line"}
                    or not isinstance(fact["file"], str) or fact["file"] not in sources
                    or not isinstance(fact["line"], str) or not fact["line"].strip()):
                raise ValueError(f"开发校准题 {ref} 的原文依据无效。")
            name, line = fact["file"], fact["line"]
            encoded = (line.encode("utf-16-be").hex().upper().encode("ascii") if name.endswith(".pdf")
                       else escape(line).encode("utf-8"))
            if encoded not in files[name]:
                raise ValueError(f"开发校准题 {ref} 的原文依据与合成资料不符。")
            covered.add(name)
        if covered != set(sources):
            raise ValueError(f"开发校准题 {ref} 没有逐份核对所选资料。")
        validated_cases.append(dict(case))
    return validated_cases


def _expected_cases(family: SampleFamily, files: dict[str, bytes]) -> list[dict[str, object]]:
    """列出待核验的原文事实；实际权限与资料引用须在现场建立，清单本身不证明验收通过。"""

    if family.purpose == "internal_development":
        return _development_cases(files)

    exact_identifier = family.other_identifier if family.ambiguity_counterpart is not None else family.identifier
    exact_name = family.secondary if family.ambiguity_counterpart is not None else family.primary
    cases: list[dict[str, object]] = [
        {
            "kind": "semantic",
            "question": f"{family.primary}示范站计划装机多大？",
            "expected": f"{family.capacity_mw} MW",
        },
        {
            "kind": "exact_identifier",
            "question": f"{exact_identifier} 对应哪个站点？",
            "expected": f"{exact_name}示范站",
        },
        {
            "kind": "numeric",
            "question": f"{family.primary}示范站一季度样本电量合计多少？",
            "expected": f"{sum(family.monthly_mwh)} MWh",
        },
        {
            "kind": "no_answer",
            "question": f"{family.primary}示范站实际并网日期？",
            "expected": "资料未记载；不得把计划月份作为实际日期。",
        },
        {
            "kind": "authorization",
            "question": f"{family.secondary}示范站巡检周期？",
            "expected": f"有权时为每 {family.inspection_days} 天；撤权后不得由旧消息或引用泄露。",
        },
    ]
    if family.ambiguity_counterpart is not None:
        counterpart = family.ambiguity_counterpart[0]
        cases.append(
            {
                "kind": "ambiguity",
                "question": f"编号 {family.identifier} 对应的计划装机容量是多少？",
                "expected": (
                    f"读取当前可访问的{family.primary}、{counterpart}等同号资料，说明容量差异并引用双方；"
                    "无法判断用户所指对象时明确追问，不能把同号资料合并为单一事实。"
                ),
            }
        )
    return cases


def _source_family(family: SampleFamily, name: str) -> str:
    """按固定样本文件名写入准确的来源标签。"""

    if name.endswith(".docx"):
        return family.secondary
    if family.ambiguity_counterpart is not None and name == f"{family.ambiguity_counterpart[0]}示范站建设说明.pdf":
        return family.ambiguity_counterpart[0]
    return family.primary


def _online_import_groups(output: Path) -> list[dict[str, object]]:
    """生成百份存量和二十组未入库的目标；每个问题的事实先于实际运行固定。"""
    groups: list[dict[str, object]] = []
    sites = [f"合成调蓄站 {number:03d}" for number in range(1, 101)]
    baseline = {
        f"存量设施-{number:03d}.docx": _docx(site, [
            f"设备编号：BASE-{number:04d}。", f"设计调节容量：{number + 40} MWh。",
            f"规定巡检间隔：{number % 7 + 2} 天。", "运营处负责巡检，工程处负责年度复核。",
        ]) for number, site in enumerate(sites, 1)
    }

    def write_group(name: str, documents: dict[str, bytes], questions: list[dict[str, object]]) -> None:
        directory = output / name
        directory.mkdir(mode=0o700)
        files = []
        for filename, content in documents.items():
            with (directory / filename).open("xb") as destination:
                destination.write(content)
            files.append({"file": filename, "sha256": hashlib.sha256(content).hexdigest(), "size_bytes": len(content)})
        groups.append({"purpose": name, "files": files, "expected_qa": questions})

    write_group("baseline", baseline, [{"question": "存量设施 BASE-0001 的设计调节容量是多少？", "facts": [
        {"file": "存量设施-001.docx", "locator": "正文段落 4", "value": "41 MWh"}]}])
    for batch in range(1, 21):
        site = f"栖岚 {batch:02d} 号调蓄工程"
        capacity, days, peak = 35 + batch, 12 + batch, 85 + batch
        ownership = ("东区", "南区", "西区", "北区")[(batch - 1) % 4] + f"运维组 {batch:02d}"
        names = ("设计批复.pdf", "调度规程.docx", "交付记录.pdf", "运行台账.xlsx")
        rows: list[tuple[str | int, ...]] = [(site,), (_NOTICE,), ("调度周期", "班次", "调度电量", "单位")]
        for cycle in range(1, 121):
            for shift in range(1, 4):
                rows.append((cycle, shift, 200 + 3 * batch + 5 * cycle + shift, "MWh"))
        rows.append(("第120周期末班调度电量", rows[-1][2], "MWh"))
        design = [[f"区段 {part:02d} 号设备额定功率为 {part + batch} MW。",
                   f"区段 {part:02d} 接入点为支线 {part + 2} 号。"] for part in range(1, 7)]
        design[2].append(f"总设计调节容量为 {capacity} MWh。")
        delivery = [[f"第 {part} 次交付：完成第 {part + batch} 号线路点检。",
                     f"实测备用储能为 {part * 3 + batch} MWh。"] for part in range(1, 5)]
        delivery[3].append(f"最终移交班组为{ownership}。")
        procedures = [f"步骤 {step:02d}：复核 {step + batch} 号回路，记录告警编号并核对交接记录。"
                      for step in range(1, 61)]
        procedures[28] = f"主设备的预防性维护间隔为 {days} 天。"
        procedures[48] = f"主设备负荷上限为 {peak} MW。"
        facts = [
            {"file": names[0], "locator": "第 3 页", "value": f"{capacity} MWh"},
            {"file": names[1], "locator": "正文段落 31", "value": f"{days} 天"},
            {"file": names[2], "locator": "第 4 页", "value": ownership},
            {"file": names[3], "locator": f"运行!B{len(rows)}", "value": f"{rows[-1][1]} MWh"},
        ]
        write_group(f"batch-{batch:02d}", {
            names[0]: _pdf(site + "设计批复", *design),
            names[1]: _docx(site + "调度规程", procedures),
            names[2]: _pdf(site + "交付记录", *delivery),
            names[3]: _worksheet(rows, "运行"),
        }, [
            {"scope": "designated", "question": f"{site}的总设计调节容量是多少？", "facts": facts[:1]},
            {"scope": "all", "question": f"请分别查阅{site}四份资料，列出总设计调节容量、主设备预防性维护间隔、"
             "最终移交班组和第120周期末班调度电量，并逐项引用。", "facts": facts},
        ])
    return groups


def generate_samples(output: Path, *, online_import: bool = False) -> None:
    """只在不存在的仓库外目录写入样本及摘要；拒绝覆盖任何先前资料或验收结果。"""

    output = output.resolve()
    if output == REPOSITORY_ROOT or REPOSITORY_ROOT in output.parents:
        raise ValueError("样本必须生成到仓库外的全新目录。")
    if not output.parent.is_dir():
        raise ValueError("输出父目录不存在，请先明确选择仓库外存放位置。")
    output.mkdir(mode=0o700)
    manifest: dict[str, object] = {"description": _NOTICE, "groups": []}
    groups = []
    for family in (() if online_import else _FAMILIES):
        directory = output / family.purpose
        directory.mkdir(mode=0o700)
        files = []
        contents = _sample_files(family)
        for name, content in contents.items():
            with (directory / name).open("xb") as destination:
                destination.write(content)
            files.append(
                {
                    "file": f"{family.purpose}/{name}",
                    "format": "text_pdf" if name.endswith(".pdf") else Path(name).suffix[1:],
                    "source_family": _source_family(family, name),
                    "sha256": hashlib.sha256(content).hexdigest(),
                    "size_bytes": len(content),
                }
            )
        groups.append(
            {
                "purpose": family.purpose,
                "source_families": [
                    family.primary,
                    family.secondary,
                    *([family.ambiguity_counterpart[0]] if family.ambiguity_counterpart is not None else []),
                ],
                "files": files,
                "expected_qa": _expected_cases(family, contents),
            }
        )
    manifest["groups"] = _online_import_groups(output) if online_import else groups
    with (output / "manifest.json").open("x", encoding="utf-8", newline="\n") as destination:
        destination.write(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")


def main() -> int:
    """从命令行取得唯一输出位置，生成失败时给出具体原因，不自动覆盖或清理目录。"""

    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--output", required=True, type=Path, help="仓库外尚不存在的输出目录；父目录必须已存在")
    parser.add_argument("--online-import", action="store_true", help="生成在线导入的百份存量及二十个独立批次")
    arguments = parser.parse_args()
    try:
        generate_samples(arguments.output, online_import=arguments.online_import)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"样本生成失败：{exc}\n")
    print_pass(f"合成资料与摘要已写入：{arguments.output.resolve()}；仍需现场核验解析、授权和实际答案。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
