"""Python 覆盖率报告的文件闭集与计数完整性测试。"""

from __future__ import annotations

import json
from functools import partial
from pathlib import Path

import pytest

from scripts.common.repository_layout import REPOSITORY_ROOT
from scripts.common.validation_targets import coverage_source_files
from scripts.governance.check_coverage_report import (
    CoverageGateError,
    CoverageSummary,
    load_coverage_summary,
    main,
    normalize_coverage_file_ref,
)


def _write_report(
    path: Path,
    *,
    covered_lines: int = 90,
    total_lines: int = 100,
    covered_branches: int = 0,
    total_branches: int = 100,
    branch_coverage: bool = True,
) -> None:
    """写入计数可控且逐文件汇总一致的 coverage.py 合成报告。

    参数:
        path（Path）表示报告写入路径。
        covered_lines（int）表示已覆盖行数。
        total_lines（int）表示可执行总行数。
        covered_branches（int）表示已覆盖分支数。
        total_branches（int）表示总分支数。
        branch_coverage（bool）表示报告是否声明启用分支采集。

    副作用:
        覆盖写入测试隔离目录中的 JSON 文件。
    """

    first = {
        "covered_lines": covered_lines // 2,
        "num_statements": total_lines // 2,
        "covered_branches": covered_branches // 2,
        "num_branches": total_branches // 2,
    }
    second = {
        "covered_lines": covered_lines - first["covered_lines"],
        "num_statements": total_lines - first["num_statements"],
        "covered_branches": covered_branches - first["covered_branches"],
        "num_branches": total_branches - first["num_branches"],
    }
    path.write_text(
        json.dumps(
            {
                "meta": {"branch_coverage": branch_coverage},
                "files": {
                    "src/app/first.py": {"summary": first},
                    "scripts/common/second.py": {"summary": second},
                },
                "totals": {
                    "covered_lines": covered_lines,
                    "num_statements": total_lines,
                    "covered_branches": covered_branches,
                    "num_branches": total_branches,
                },
            }
        ),
        encoding="utf-8",
    )


def test_complete_report_preserves_line_and_branch_counts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """完整报告保留行与分支计数，CLI 报告实际覆盖率。

    参数:
        tmp_path（Path）表示合成覆盖率报告的隔离目录。
        monkeypatch（pytest.MonkeyPatch）表示把正式文件闭集替换为合成报告的两个受控文件。
    """

    report = tmp_path / "coverage.json"
    _write_report(report)

    summary = load_coverage_summary(report)

    assert summary == CoverageSummary(90, 100, 0, 100)
    monkeypatch.setattr(
        "scripts.governance.check_coverage_report.coverage_source_files",
        lambda: ("src/app/first.py", "scripts/common/second.py"),
    )
    assert main(["--coverage-json", str(report)]) == 0


@pytest.mark.parametrize(
    "expected_files",
    (
        ("src/app/first.py", "scripts/common/second.py", "src/safe_upstream/missing.py"),
        ("src/app/first.py",),
    ),
)
def test_report_requires_exact_production_file_closure(
    tmp_path: Path,
    expected_files: tuple[str, ...],
) -> None:
    """缺失整包文件或混入期望外文件都不得以高百分比通过。

    参数:
        tmp_path（Path）表示合成覆盖率报告的隔离目录。
        expected_files（tuple[str, ...]）表示故意比报告更大或更小的期望闭集。
    """

    report = tmp_path / "coverage.json"
    _write_report(report)

    with pytest.raises(CoverageGateError, match="文件闭集不完整"):
        load_coverage_summary(report, expected_files=expected_files)


def test_report_requires_branch_collection(tmp_path: Path) -> None:
    """未启用分支采集的报告必须失败关闭。

    参数:
        tmp_path（Path）表示合成覆盖率报告的隔离目录。
    """

    report = tmp_path / "coverage.json"
    _write_report(report, branch_coverage=False)

    with pytest.raises(CoverageGateError, match="分支采集"):
        load_coverage_summary(report)


def test_coverage_file_paths_follow_repository_root() -> None:
    """报告接受检出目录内的绝对路径和跨平台相对路径，拒绝单独从盘根起算的文件。"""

    assert normalize_coverage_file_ref(str(REPOSITORY_ROOT / "start.py")) == "start.py"
    assert normalize_coverage_file_ref(r"src\app\first.py") == "src/app/first.py"
    with pytest.raises(CoverageGateError, match="覆盖率"):
        normalize_coverage_file_ref("/outside_coverage_source.py")
    with pytest.raises(CoverageGateError, match="报告的文件键"):
        normalize_coverage_file_ref("result.txt")
    with pytest.raises(CoverageGateError, match="期望清单"):
        normalize_coverage_file_ref("result.txt", allow_repository_absolute=False)


def test_cli_reports_unavailable_source_layout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """源码布局不可用时，命令将具体原因与退出码一起交付给调用方。"""

    discover = partial(coverage_source_files, repository_root=tmp_path, candidate_files=())
    monkeypatch.setattr("scripts.governance.check_coverage_report.coverage_source_files", discover)
    assert main([]) == 1
    assert "pyproject.toml" in capsys.readouterr().out


@pytest.mark.parametrize("problem", ("totals", "duplicate_file", "duplicate_count"))
def test_report_rejects_inconsistent_file_totals(tmp_path: Path, problem: str) -> None:
    """汇总不一致或重复键覆盖原文件、计数字段时，保留覆盖率读取器的错误边界。"""

    report = tmp_path / "coverage.json"
    _write_report(report)
    document = json.loads(report.read_text(encoding="utf-8"))
    if problem == "totals":
        document["totals"]["covered_lines"] += 1
    raw = json.dumps(document)
    if problem == "duplicate_file":
        counts = document["files"]["src/app/first.py"]["summary"]
        invalid = {"summary": {**counts, "covered_lines": counts["num_statements"] + 1}}
        key = '"src/app/first.py": '
        raw = raw.replace(key, key + json.dumps(invalid) + ", " + key, 1)
    elif problem == "duplicate_count":
        raw = raw.replace('"covered_lines": ', '"covered_lines": true, "covered_lines": ', 1)
    report.write_text(raw, encoding="utf-8")

    with pytest.raises(CoverageGateError, match="汇总不一致" if problem == "totals" else "无法读取覆盖率报告"):
        load_coverage_summary(report)


@pytest.mark.parametrize("field", ["covered_lines", "num_statements", "covered_branches", "num_branches"])
def test_report_rejects_invalid_counts(tmp_path: Path, field: str) -> None:
    """布尔值等非法计数不得被 Python 整数兼容性误接收。

    参数:
        tmp_path（Path）表示合成覆盖率报告的隔离目录。
        field（str）表示本轮替换为非法值的计数字段。
    """

    report = tmp_path / "coverage.json"
    _write_report(report)
    document = json.loads(report.read_text(encoding="utf-8"))
    document["files"]["src/app/first.py"]["summary"][field] = True
    report.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(CoverageGateError, match="非负整数"):
        load_coverage_summary(report)
