"""验证共享 JUnit 证据快照的稳定读取、不可变语义与主动内容拒绝边界。"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import FrozenInstanceError
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.common import junit_evidence, stable_file_input
from scripts.common.file_identity import is_filesystem_link_or_reparse_point as _real_filesystem_link_probe
from scripts.common.junit_evidence import load_junit_evidence
from scripts.common.stable_file_input import (
    StableFileReader,
    consume_stable_regular_file,
)


def _write_junit(path: Path, testcase_body: str) -> None:
    """写入只包含调用方 testcase 的最小 JUnit testsuites 文档。

    参数:
        path（Path）表示隔离测试报告路径。
        testcase_body（str）表示直接放入 testsuite 的 testcase XML。
    """

    path.write_text(
        f'<testsuites><testsuite name="runner">{testcase_body}</testsuite></testsuites>',
        encoding="utf-8",
    )


def test_snapshot_counts_document_order_outcomes_and_ignores_runner_summary_fields(
    tmp_path: Path,
) -> None:
    """快照只绑定规范 testcase identity/outcome，不信任 suite 汇总与易变属性。"""

    report = tmp_path / "result.xml"
    _write_junit(
        report,
        '<testcase classname="suite" name="skipped"><skipped /></testcase>'
        '<testcase classname="suite" name="passed" />'
        '<testcase classname="suite" name="failed"><failure /></testcase>',
    )

    snapshot = load_junit_evidence(report)

    assert tuple((case.name, case.outcome) for case in snapshot.cases) == (
        ("skipped", "skipped"),
        ("passed", "passed"),
        ("failed", "failure"),
    )
    assert snapshot.passed_count == 1
    with pytest.raises(FrozenInstanceError):
        snapshot.__setattr__("cases", ())


def test_snapshot_retains_optional_duration_as_non_evidence_telemetry(tmp_path: Path) -> None:
    """合法 duration 可供耗时聚合；缺失或非法字段不得改变 case 执行证据。"""

    report = tmp_path / "result.xml"
    _write_junit(
        report,
        '<testcase classname="tests.unit.test_fast" name="measured" time="0.125" />'
        '<testcase classname="tests.unit.test_fast" name="missing" />'
        '<testcase classname="tests.unit.test_fast" name="invalid" time="NaN" />',
    )

    snapshot = load_junit_evidence(report)

    assert tuple(case.duration_seconds for case in snapshot.cases) == (0.125, None, None)
    assert tuple(case.outcome for case in snapshot.cases) == ("passed", "passed", "passed")


def test_loader_opens_report_once_and_reuses_one_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """单次加载只打开一个受写入排他保护的句柄，计数复用同一不可变快照。"""

    report = tmp_path / "result.xml"
    _write_junit(report, '<testcase classname="suite" name="passed" />')
    real_open = stable_file_input._open_stable_descriptor
    opened_paths: list[Path] = []

    def recording_open(path: Path) -> int:
        opened_paths.append(path)
        return real_open(path)

    monkeypatch.setattr(stable_file_input, "_open_stable_descriptor", recording_open)

    snapshot = load_junit_evidence(report)

    assert opened_paths == [report]
    assert snapshot.passed_count == 1
    assert len(snapshot.cases) == 1


@pytest.mark.platform_linux
@pytest.mark.skipif(os.name != "posix", reason="POSIX FIFO 打开边界")
@pytest.mark.timeout(2)
def test_loader_rejects_fifo_replacing_checked_regular_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """预检后的普通文件被替换为 FIFO 时，读取入口拒绝而不等待写入者。"""

    report = tmp_path / "result.xml"
    _write_junit(report, '<testcase classname="suite" name="passed" />')
    real_open = stable_file_input._open_stable_descriptor

    def replace_before_open(path: Path) -> int:
        path.unlink()
        os.mkfifo(path)
        return real_open(path)

    monkeypatch.setattr(stable_file_input, "_open_stable_descriptor", replace_before_open)

    with pytest.raises(ValueError, match="普通文件"):
        load_junit_evidence(report)


def test_loader_rejects_metadata_drift_observed_on_open_handle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一句柄读取后的 mutation stamp 漂移必须失败关闭。"""

    report = tmp_path / "result.xml"
    _write_junit(report, '<testcase classname="suite" name="passed" />')
    real_fstat = os.fstat
    calls = 0

    def drifting_fstat(descriptor: int) -> os.stat_result | SimpleNamespace:
        nonlocal calls
        metadata = real_fstat(descriptor)
        calls += 1
        if calls == 1:
            return metadata
        return SimpleNamespace(
            st_mode=metadata.st_mode,
            st_nlink=metadata.st_nlink,
            st_size=metadata.st_size,
            st_dev=metadata.st_dev,
            st_ino=metadata.st_ino,
            st_mtime_ns=metadata.st_mtime_ns + 1,
            st_ctime_ns=metadata.st_ctime_ns,
        )

    monkeypatch.setattr(os, "fstat", drifting_fstat)

    with pytest.raises(ValueError, match="发生漂移"):
        load_junit_evidence(report)


def test_loader_rejects_active_xml_and_empty_case_set() -> None:
    """主动 XML、编码绕过与无 testcase 报告均不得形成执行证据。"""

    invalid_payloads = (
        (b"", "有界非空"),
        (b'<!DOCTYPE testsuites [<!ENTITY x "y">]><testsuites />', "DTD 或实体"),
        (b'<!ENTITY x "y"><testsuites />', "合法 UTF-8 XML"),
        (b"<testsuites />", "没有 testcase"),
        (
            b'<?probe external="value"?><testsuite>' b'<testcase classname="suite" name="passed" />' b"</testsuite>",
            "processing instruction",
        ),
        (
            '<!DOCTYPE testsuites [<!ENTITY x "y">]><testsuites />'.encode("utf-16"),
            "UTF-8",
        ),
    )
    for payload, expected_message in invalid_payloads:
        with pytest.raises(ValueError, match=expected_message):
            load_junit_evidence(payload)


def test_loader_rejects_duplicate_identity_and_multiple_terminal_nodes(
    tmp_path: Path,
) -> None:
    """重复 identity 或多个终态节点不得折叠成看似唯一的测试结论。"""

    report = tmp_path / "result.xml"
    invalid_cases = (
        (
            '<testcase classname="suite" name="same" />' '<testcase classname="suite" name="same" />',
            "identity 重复",
        ),
        (
            '<testcase classname="suite" name="conflict">' "<failure /><skipped />" "</testcase>",
            "outcome 冲突",
        ),
        (
            '<testcase classname="suite" name="duplicate-terminal">' "<failure /><failure />" "</testcase>",
            "outcome 冲突",
        ),
    )
    for testcase_body, expected_message in invalid_cases:
        _write_junit(report, testcase_body)

        with pytest.raises(ValueError, match=expected_message):
            load_junit_evidence(report)


@pytest.mark.parametrize("link_kind", ("hard", "symbolic"))
def test_loader_rejects_linked_report(
    link_kind: str,
    tmp_path: Path,
    symlink_path: Callable[[Path, Path], None],
) -> None:
    """硬链接与符号链接均不得转移可改写的 JUnit 证据身份。"""

    report = tmp_path / "result.xml"
    link = tmp_path / "link.xml"
    _write_junit(report, '<testcase classname="suite" name="passed" />')
    if link_kind == "hard":
        os.link(report, link)
        candidate, message = report, "单链接"
    else:
        symlink_path(link, report)
        candidate, message = link, "无链接"

    with pytest.raises(ValueError, match=message):
        load_junit_evidence(candidate)


@pytest.mark.parametrize(
    ("payload", "expected_message"),
    (
        (
            '<foreign:testsuites xmlns:foreign="urn:foreign">'
            '<foreign:testsuite><foreign:testcase classname="suite" name="passed" />'
            "</foreign:testsuite></foreign:testsuites>",
            "namespace",
        ),
        (
            '<testsuites><wrapper><testcase classname="suite" name="passed" />' "</wrapper></testsuites>",
            "元素结构非法",
        ),
        (
            '<testsuite><testcase classname=" " name="passed" /></testsuite>',
            "边界空白",
        ),
        (
            '<testsuite><testcase classname="suite" name=" passed" /></testsuite>',
            "边界空白",
        ),
        (
            '<testsuite><testcase classname="suite" name="passed">' "<pending /></testcase></testsuite>",
            "元素结构非法",
        ),
        (
            '<testsuite>forged-text<testcase classname="suite" name="passed" />' "</testsuite>",
            "文本结构非法",
        ),
    ),
)
def test_loader_rejects_namespace_unknown_structure_and_noncanonical_identity(
    payload: str,
    expected_message: str,
    tmp_path: Path,
) -> None:
    """外来 namespace、未知层级/终态与空白 identity 不得投影成 passed。"""

    report = tmp_path / "result.xml"
    report.write_text(payload, encoding="utf-8")

    with pytest.raises(ValueError, match=expected_message):
        load_junit_evidence(report)


def test_loader_accepts_known_properties_and_output_structure(tmp_path: Path) -> None:
    """JUnit 的合法 properties/output 结构可与用例终态共同形成证据。"""

    report = tmp_path / "result.xml"
    report.write_text(
        '<testsuites><testsuite name="runner"><properties>'
        '<property name="environment" value="local" /></properties>'
        '<testcase classname="suite" name="passed"><properties>'
        '<property name="annotation" value="known" /></properties>'
        "<system-out>safe output</system-out><system-err /></testcase>"
        "<system-out>suite output</system-out></testsuite></testsuites>",
        encoding="utf-8",
    )

    snapshot = load_junit_evidence(report)

    assert tuple((case.name, case.outcome) for case in snapshot.cases) == (("passed", "passed"),)


@pytest.mark.parametrize("budget_kind", ("identity", "attributes", "cases"))
def test_loader_rejects_semantic_resource_budget_overflow(
    budget_kind: str,
    tmp_path: Path,
) -> None:
    """字段、单元素属性和 testcase 数量不得借小体积 XML 放大解析资源。"""

    report = tmp_path / "result.xml"
    if budget_kind == "identity":
        body = f'<testcase classname="suite" name="{"x" * 4_097}" />'
        expected_message = "字段预算"
    elif budget_kind == "attributes":
        extra_attributes = " ".join(f'a{index}="x"' for index in range(33))
        body = '<testcase classname="suite" name="passed" ' f"{extra_attributes} />"
        expected_message = "属性数量"
    else:
        body = "".join(f'<testcase classname="suite" name="case-{index}" />' for index in range(20_001))
        expected_message = "testcase 数量"
    _write_junit(report, body)

    with pytest.raises(ValueError, match=expected_message):
        load_junit_evidence(report)


def test_stable_reader_rejects_linked_parent_directory(
    tmp_path: Path,
    symlink_path: Callable[[Path, Path], None],
) -> None:
    """目标自身虽为普通文件，任一父目录链接仍不得绕过路径闭包。"""

    real_parent = tmp_path / "real"
    linked_parent = tmp_path / "linked"
    real_parent.mkdir()
    report = real_parent / "result.xml"
    _write_junit(report, '<testcase classname="suite" name="passed" />')
    symlink_path(linked_parent, real_parent)

    with pytest.raises(ValueError, match="父链必须是无链接"):
        load_junit_evidence(linked_parent / report.name)


def test_stable_reader_checks_each_parent_reparse_probe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """无目录链接权限的平台仍须证明公共入口逐级调用父链 reparse 探针。"""

    report_parent = tmp_path / "reports"
    report_parent.mkdir()
    report = report_parent / "result.xml"
    _write_junit(report, '<testcase classname="suite" name="passed" />')

    def mark_report_parent(path: Path, *, metadata: os.stat_result | None = None) -> bool:
        """只把隔离报告父目录投影为 reparse point，其他路径保留真实探针。"""

        return path == report_parent or _real_filesystem_link_probe(path, metadata=metadata)

    monkeypatch.setattr(
        stable_file_input,
        "_is_filesystem_link_or_reparse_point",
        mark_report_parent,
    )

    with pytest.raises(ValueError, match="父链必须是无链接"):
        load_junit_evidence(report)


@pytest.mark.parametrize("invalid_budget", (0, -1, True, 1.5))
def test_stable_reader_rejects_non_positive_or_non_integer_budget(
    invalid_budget: object,
    tmp_path: Path,
) -> None:
    """公共稳定输入入口不得把布尔、浮点或非正值解释成字节预算。"""

    report = tmp_path / "result.xml"
    report.write_bytes(b"stable")

    with pytest.raises(ValueError, match="正整数"):
        consume_stable_regular_file(
            report,
            # 负向类型测试：验证运行时边界拒绝静态签名之外的预算类型。
            max_bytes=invalid_budget,  # type: ignore[arg-type]
            allow_empty=False,
            consumer=lambda reader: reader.read(1),
        )


@pytest.mark.parametrize("invalid_size", (0, -1, True, 1.5))
def test_stable_reader_rejects_implicit_or_invalid_block_size(
    invalid_size: object,
    tmp_path: Path,
) -> None:
    """公共 reader 必须拒绝整文件哨兵、布尔值、浮点值和非正块大小。"""

    report = tmp_path / "result.xml"
    report.write_bytes(b"stable")

    with pytest.raises(ValueError, match="单次读取大小必须是正整数"):
        consume_stable_regular_file(
            report,
            max_bytes=1024,
            allow_empty=False,
            # 负向类型测试：验证运行时 reader 边界拒绝静态签名之外的块大小类型。
            consumer=lambda reader: reader.read(invalid_size),  # type: ignore[arg-type]
        )


@pytest.mark.platform_windows
@pytest.mark.skipif(os.name != "nt", reason="Windows 写共享拒绝专项回归")
def test_windows_stable_reader_blocks_equal_length_rewrite_until_consumption_finishes(
    tmp_path: Path,
) -> None:
    """Windows 等长改写即使准备恢复 mtime，也必须被排他共享句柄阻断。"""

    report = tmp_path / "result.xml"
    original = b"stable-content"
    replacement = b"mutated-value!"
    assert len(original) == len(replacement)
    report.write_bytes(original)

    def consume_while_attempting_rewrite(reader: StableFileReader) -> bytes:
        """持排他共享句柄读取时尝试第二句柄等长覆盖，并继续消费到 EOF。"""

        first = reader.read(1)
        with pytest.raises(OSError):
            report.write_bytes(replacement)
        chunks = [first]
        while chunk := reader.read(1024):
            chunks.append(chunk)
        return b"".join(chunks)

    observed = consume_stable_regular_file(
        report,
        max_bytes=1024,
        allow_empty=False,
        consumer=consume_while_attempting_rewrite,
    )

    assert observed == original
    assert report.read_bytes() == original
    report.write_bytes(replacement)
    assert report.read_bytes() == replacement


def test_loader_rejects_report_over_fixed_size_bound(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """文件和字节快照都在读取、解析内容前执行字节上限。"""

    report = tmp_path / "result.xml"
    with report.open("wb") as stream:
        stream.seek(64 * 1024 * 1024)
        stream.write(b"x")

    with pytest.raises(ValueError, match="有界"):
        load_junit_evidence(report)

    payload = b'<testsuite><testcase classname="suite" name="passed"/></testsuite>'
    monkeypatch.setattr(junit_evidence, "_MAX_JUNIT_BYTES", len(payload) - 1)
    with pytest.raises(ValueError, match="有界"):
        load_junit_evidence(payload)
