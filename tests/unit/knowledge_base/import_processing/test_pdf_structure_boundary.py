"""用锁定 pikepdf 的真实对象和文件验证普通文字、文件结构及危险动作的边界。"""

from __future__ import annotations

import re
from hashlib import sha256
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from knowledge_base.workers import document_parser_once as worker


@pytest.fixture(scope="module")
def pikepdf() -> ModuleType:
    """按测试节点记录缺失依赖；真实 PDF 由锁定解析运行环境补验。"""
    module = pytest.importorskip("pikepdf", reason="由 Linux 锁定解析运行环境补验真实 PDF")
    assert isinstance(module, ModuleType)
    return module


def _check(path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    """只替换平台时钟；文件、对象图、语法检查和最终区段均走真实工作器。"""
    monkeypatch.setattr(worker, "_remaining_seconds", lambda _deadline: 600.0)
    raw = path.read_bytes()
    return dict(worker._run_pikepdf_structure(
        input_path=path, deadline_ns=1,
        arguments={"attempt_recovery": False, "pdf_maximum_pages": 2000,
                   "input_digest": "sha256:" + sha256(raw).hexdigest(), "input_size_bytes": len(raw),
                   "pdf_structure_runtime_identity_digest": "sha256:" + "1" * 64},
    ))


@pytest.mark.parametrize("linearized", [False, True])
@pytest.mark.parametrize("streams", [False, True])
def test_pdf_structure_keeps_literal_markers_but_rejects_appended_envelopes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pikepdf: ModuleType, linearized: bool, streams: bool,
) -> None:
    path = tmp_path / "ordinary.pdf"
    with pikepdf.Pdf.new() as pdf:
        page = pdf.add_blank_page()
        page.obj.Contents = pikepdf.Stream(pdf, b"% ordinary stream text: %%EOF /JavaScript /Filespec\n")
        pdf.docinfo.Title = pikepdf.String("/JavaScript")
        pdf.docinfo.Subject = pikepdf.String("/Filespec")
        pdf.save(path, linearize=linearized, object_stream_mode=(
            pikepdf.ObjectStreamMode.generate if streams else pikepdf.ObjectStreamMode.disable
        ))
    result = _check(path, monkeypatch)
    assert result["structure_valid"] is True
    assert result["active_content"] is False and result["embedded_content"] is False
    original = path.read_bytes()
    footer = re.search(rb"startxref\s+([0-9]+)\s+%%EOF\s*$", original)
    assert footer is not None
    for suffix in (b"\n%%EOF\n", b"\ntrailing payload", b"\nstartxref\n" + footer[1] + b"\n%%EOF\n"):
        path.write_bytes(original + suffix)
        assert _check(path, monkeypatch)["structure_valid"] is False


@pytest.mark.parametrize("feature,flag", [
    ("script", "active_content"), ("file_uri", "active_content"),
    ("attachment", "embedded_content"), ("encrypted", "encrypted"),
])
def test_pdf_real_capabilities_still_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pikepdf: ModuleType, feature: str, flag: str,
) -> None:
    path = tmp_path / "restricted.pdf"
    with pikepdf.Pdf.new() as pdf:
        pdf.add_blank_page()
        save_options: dict[str, Any] = {}
        if feature == "script":
            pdf.Root.OpenAction = pikepdf.Dictionary(S=pikepdf.Name.JavaScript, JS="app.alert('x')")
        elif feature == "file_uri":
            pdf.Root.OpenAction = pikepdf.Dictionary(S=pikepdf.Name.URI, URI="file:///etc/passwd")
        elif feature == "attachment":
            pdf.attachments["note.txt"] = b"attachment"
        else:
            save_options["encryption"] = pikepdf.Encryption(owner="owner", user="user")
        pdf.save(path, **save_options)
    assert _check(path, monkeypatch)[flag] is True


def test_pdf_real_incremental_revision_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pikepdf: ModuleType,
) -> None:
    path = tmp_path / "incremental.pdf"
    with pikepdf.Pdf.new() as pdf:
        pdf.add_blank_page()
        pdf.save(path, object_stream_mode=pikepdf.ObjectStreamMode.disable)
    raw = path.read_bytes()
    footer = re.search(rb"startxref\s+([0-9]+)\s+%%EOF\s*$", raw)
    assert footer is not None
    with pikepdf.open(path) as pdf:
        root, generation = pdf.Root.objgen
        size = int(pdf.trailer.Size)
    # 合法增量 xref 可继续引用原对象；策略仍明确不接纳该修订链。
    raw += (f"xref\n0 1\n0000000000 65535 f \ntrailer\n"
            f"<< /Size {size} /Root {root} {generation} R /Prev {int(footer[1])} >>\n"
            f"startxref\n{len(raw)}\n%%EOF\n").encode()
    path.write_bytes(raw)
    assert _check(path, monkeypatch)["structure_valid"] is False


@pytest.mark.parametrize("contents,accepted", [
    (b"", True), (b"q 1 0 0 -1 0 842 cm Q", True),
    (b"/Im0 Do", False), (b"BT /F1 12 Tf (unbound font) Tj ET", False),
    (b"q", False), (b"(1) 0 0 1 0 0 cm", False),
])
def test_missing_resources_only_accepts_proven_empty_page_without_rewriting_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pikepdf: ModuleType,
    contents: bytes, accepted: bool,
) -> None:
    path = tmp_path / "resources.pdf"
    with pikepdf.Pdf.new() as pdf:
        page = pdf.add_blank_page()
        page.obj.Contents = pikepdf.Stream(pdf, contents)
        del page.obj.Resources
        pdf.save(path)
    original = path.read_bytes()
    assert _check(path, monkeypatch)["structure_valid"] is accepted
    assert path.read_bytes() == original


def test_empty_page_does_not_hide_invalid_resources_or_active_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pikepdf: ModuleType,
) -> None:
    path = tmp_path / "invalid-resources.pdf"
    with pikepdf.Pdf.new() as pdf:
        page = pdf.add_blank_page()
        page.obj.Resources = 7
        pdf.save(path)
    assert _check(path, monkeypatch)["structure_valid"] is False
    with pikepdf.Pdf.new() as pdf:
        page = pdf.add_blank_page()
        del page.obj.Resources
        pdf.Root.OpenAction = pikepdf.Dictionary(S=pikepdf.Name.JavaScript, JS="app.alert('x')")
        pdf.save(path)
    result = _check(path, monkeypatch)
    assert result["structure_valid"] is True and result["active_content"] is True
