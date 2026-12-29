"""Git 内开发校准题须随合成资料独立复建，不携带现场身份或模型答案。"""

from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path
from xml.etree import ElementTree

from scripts.knowledge_base.generate_business_samples import generate_samples


def test_development_six_cases_match_rebuilt_sources_and_keep_two_stage_expectations(tmp_path: Path) -> None:
    """两次生成逐文件相同；检索歧义不能替代用户要求的跨来源比较。"""
    first, second = tmp_path / "first", tmp_path / "second"
    generate_samples(first)
    generate_samples(second)
    files = {str(path.relative_to(first)): path.read_bytes() for path in first.rglob("*") if path.is_file()}
    assert files == {str(path.relative_to(second)): path.read_bytes()
                     for path in second.rglob("*") if path.is_file()}
    manifest = json.loads(files["manifest.json"])
    development = next(group for group in manifest["groups"] if group["purpose"] == "internal_development")
    cases = {case["case_ref"]: case for case in development["expected_qa"]}
    assert set(cases) == {"star_capacity", "north_name", "yunlan_name", "yunlan_identifier",
                          "star_actual_grid_date", "shared_identifier_capacity"}
    no_answer = cases["star_actual_grid_date"]
    assert no_answer["question"] == "星桥示范站实际并网日期是什么？"
    assert (no_answer["expected_retrieval_status"], no_answer["expected_answer_status"]) == (
        "sufficient", "insufficient_evidence")
    assert {fact["line"] for fact in no_answer["fact_basis"]} >= {
        "本资料未记载实际并网日期，也不证明项目已投入运营。"}
    ambiguous = cases["shared_identifier_capacity"]
    assert (ambiguous["expected_retrieval_status"], ambiguous["expected_answer_status"]) == (
        "disambiguation_required", "sufficient")
    assert len(ambiguous["source_files"]) == 2
    assert {fact["line"] for fact in ambiguous["fact_basis"]} >= {
        "计划装机容量：12 MW。", "计划装机容量：14 MW。"}
    assert "source_version_ref" not in files["manifest.json"].decode("utf-8")


def test_online_workload_has_independent_content_and_real_source_locations(tmp_path: Path) -> None:
    """逐批按源文件验证题面位置、输入上限和彼此独立的字节身份。"""
    root = tmp_path / "online"
    generate_samples(root, online_import=True)
    baseline, *batches = json.loads((root / "manifest.json").read_text(encoding="utf-8"))["groups"]
    assert (len(baseline["files"]), len(batches)) == (100, 20)
    digests = set()
    for group in (baseline, *batches):
        for item in group["files"]:
            content = (root / group["purpose"] / item["file"]).read_bytes()
            assert len(content) == item["size_bytes"] <= 5 * 1024**2
            assert hashlib.sha256(content).hexdigest() == item["sha256"]
            assert item["sha256"] not in digests
            digests.add(item["sha256"])
    for batch in batches:
        directory = root / batch["purpose"]
        assert len(batch["files"]) == 4
        selected, combined = batch["expected_qa"]
        assert selected["facts"] == combined["facts"][:1]
        pdf, docx, other_pdf, sheet = combined["facts"]
        assert {fact["file"] for fact in combined["facts"]} == {item["file"] for item in batch["files"]}
        for fact, page in ((pdf, 3), (other_pdf, 4)):
            streams = (directory / fact["file"]).read_bytes().split(b"\nstream\n")
            pages = [part.split(b"\nendstream", 1)[0] for part in streams[1:] if part.startswith(b"BT ")]
            assert 1 < len(pages) <= 20
            assert fact["value"].encode("utf-16-be").hex().upper().encode() in pages[page - 1]
        with zipfile.ZipFile(directory / docx["file"]) as word:
            paragraphs = ElementTree.fromstring(word.read("word/document.xml")).findall(".//{*}p")
            assert 31 <= len(paragraphs) <= 200
            assert docx["value"] in "".join(paragraphs[30].itertext())
        with zipfile.ZipFile(directory / sheet["file"]) as workbook:
            table = ElementTree.fromstring(workbook.read("xl/worksheets/sheet1.xml"))
            assert 1000 < len(table.findall(".//{*}c")) <= 3000
            coordinate = sheet["locator"].split("!")[1]
            assert table.findtext(f".//{{*}}c[@r='{coordinate}']/{{*}}v") == sheet["value"].split()[0]
