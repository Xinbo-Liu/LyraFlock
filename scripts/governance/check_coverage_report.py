"""读取 coverage JSON，校验生产文件闭集与行、分支计数。"""

from __future__ import annotations

import argparse
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

from agent_contracts.foundation.strict_json import StrictJsonError, loads_strict_json
from scripts.common.console import print_detail, print_fail, print_pass
from scripts.common.repository_layout import REPOSITORY_ROOT as ROOT
from scripts.common.validation_targets import coverage_source_files

_COUNT_FIELDS = ("covered_lines", "num_statements", "covered_branches", "num_branches")
_Counts = tuple[int, int, int, int]


class CoverageGateError(RuntimeError):
    """覆盖率报告缺失、结构损坏或汇总不一致。"""


@dataclass(frozen=True, slots=True)
class CoverageSummary:
    """coverage.py 总体行与分支计数。"""

    covered_lines: int
    total_lines: int
    covered_branches: int
    total_branches: int

    @property
    def line_percentage(self) -> float:
        """已覆盖语句占全部产品语句的百分比，保留计算精度。"""
        return self.covered_lines * 100 / self.total_lines

    @property
    def branch_percentage(self) -> float:
        """已覆盖分支占全部产品分支的百分比，保留计算精度。"""
        return self.covered_branches * 100 / self.total_branches


def _mapping(value: object, field: str) -> Mapping[str, object]:
    """读取覆盖率 JSON 对象，类型不符时标明字段位置。"""

    if not isinstance(value, dict):
        raise CoverageGateError(f"{field} 必须是 object")
    return value


def _summary_counts(mapping: Mapping[str, object], *, owner: str) -> _Counts:
    """按已覆盖行、总行、已覆盖分支、总分支取数，拒绝非整数、负数和超过分母的计数。"""

    counts = []
    for field in _COUNT_FIELDS:
        value = mapping.get(field)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise CoverageGateError(f"{owner}.{field} 必须是非负整数")
        counts.append(value)
    covered_lines, total_lines, covered_branches, total_branches = counts
    if covered_lines > total_lines or covered_branches > total_branches:
        raise CoverageGateError(f"{owner} 的已覆盖计数不得大于总计数")
    return covered_lines, total_lines, covered_branches, total_branches


def _validated_counts(
    path: Path | bytes, expected_files: Sequence[str] | None,
) -> tuple[dict[str, _Counts], _Counts]:
    """核对逐文件计数与总计。提供源码清单时，报告须精确覆盖其中的仓库相对路径。"""

    try:
        text = path.decode("utf-8") if isinstance(path, bytes) else path.read_text(encoding="utf-8")
        document = _mapping(loads_strict_json(text), "coverage")
    except (OSError, UnicodeError, StrictJsonError) as exc:
        source = "已读快照" if isinstance(path, bytes) else str(path)
        raise CoverageGateError(f"无法读取覆盖率报告 {source}: {exc}") from exc

    meta = _mapping(document.get("meta"), "meta")
    branch_coverage = meta.get("branch_coverage")
    if not isinstance(branch_coverage, bool) or not branch_coverage:
        raise CoverageGateError("coverage.py 必须启用分支采集")

    files = _mapping(document.get("files"), "files")
    if not files:
        raise CoverageGateError("覆盖率报告未包含任何产品文件")

    file_totals = [0, 0, 0, 0]
    file_counts: dict[str, _Counts] = {}
    for path_ref, file_value in files.items():
        if not isinstance(path_ref, str) or not path_ref:
            raise CoverageGateError("files 的路径键必须是非空字符串")
        relative_path = normalize_coverage_file_ref(path_ref)
        if relative_path in file_counts:
            raise CoverageGateError("覆盖率报告包含规范化后重复的产品文件")
        file_document = _mapping(file_value, f"files[{path_ref}]")
        counts = _summary_counts(
            _mapping(file_document.get("summary"), f"files[{path_ref}].summary"),
            owner=f"files[{path_ref}].summary",
        )
        for index, count in enumerate(counts):
            file_totals[index] += count
        file_counts[relative_path] = counts

    if expected_files is not None:
        normalized_expected = {
            item if item in file_counts else normalize_coverage_file_ref(item, allow_repository_absolute=False)
            for item in expected_files
        }
        if len(normalized_expected) != len(expected_files):
            raise CoverageGateError("覆盖率期望文件闭集包含重复项")
        missing = sorted(normalized_expected - file_counts.keys())
        unexpected = sorted(file_counts.keys() - normalized_expected)
        if missing or unexpected:
            raise CoverageGateError(
                "覆盖率报告文件闭集不完整: "
                f"missing={missing}, unexpected={unexpected}"
            )

    totals = _summary_counts(_mapping(document.get("totals"), "totals"), owner="totals")
    if tuple(file_totals) != totals:
        raise CoverageGateError("totals 与 files[*].summary 汇总不一致")
    if totals[1] == 0 or totals[3] == 0:
        raise CoverageGateError("产品覆盖率报告必须包含可执行语句与分支")
    return file_counts, totals


def project_coverage_report(
    path: Path | bytes, *, expected_files: Sequence[str] | None = None,
) -> dict[str, object]:
    """从报告文件或字节快照生成可交付 JSON，仅含仓库相对文件名、行与分支计数。"""
    files, totals = _validated_counts(path, expected_files)
    return {
        "meta": {"branch_coverage": True},
        "files": {name: {"summary": dict(zip(_COUNT_FIELDS, counts, strict=True))} for name, counts in files.items()},
        "totals": dict(zip(_COUNT_FIELDS, totals, strict=True)),
    }


def load_coverage_summary(
    path: Path | bytes,
    *,
    expected_files: Sequence[str] | None = None,
) -> CoverageSummary:
    """从同一次文件闭集和计数校验取得总体覆盖率。"""
    _, totals = _validated_counts(path, expected_files)
    return CoverageSummary(*totals)


def normalize_coverage_file_ref(path_ref: str, *, allow_repository_absolute: bool = True) -> str:
    """统一为仓库相对 Python 路径。报告可使用本检出的绝对路径，期望清单只接受相对路径。"""
    candidate = Path(path_ref.replace("\\", "/"))
    if allow_repository_absolute and candidate.is_absolute():
        try:
            candidate = candidate.resolve().relative_to(ROOT)
        except (OSError, ValueError) as exc:
            raise CoverageGateError("覆盖率报告包含仓库外绝对路径") from exc
    relative = candidate.as_posix()
    if PureWindowsPath(relative).anchor or ".." in candidate.parts or candidate.suffix.lower() != ".py":
        if allow_repository_absolute:
            raise CoverageGateError("覆盖率报告的文件键必须指向仓库内的 Python 文件")
        raise CoverageGateError("覆盖率期望清单只接受仓库相对 Python 路径")
    return relative


def parse_args(arguments: Sequence[str] | None = None) -> argparse.Namespace:
    """解析 coverage.py JSON 报告路径。

    参数:
        arguments（Sequence[str] | None）表示可注入 CLI 参数；``None`` 时读取进程参数。

    返回:
        argparse.Namespace: 含 ``coverage_json`` 路径的解析结果。
    """

    parser = argparse.ArgumentParser(description="校验 Python 覆盖率报告完整性")
    parser.add_argument(
        "--coverage-json",
        type=Path,
        default=Path("python-coverage.json"),
        help="coverage.py JSON 报告路径",
    )
    return parser.parse_args(arguments)


def main(arguments: Sequence[str] | None = None) -> int:
    """校验覆盖率报告，并报告实际行与分支覆盖率。

    参数:
        arguments（Sequence[str] | None）表示可注入 CLI 参数；``None`` 时读取进程参数。

    返回:
        int: 报告完整时返回 ``0``；无法取得仓库文件清单或校验报告失败时返回 ``1`` 并显示原因。
    """

    args = parse_args(arguments)
    gate_label = "Python 覆盖率报告完整性"
    path = args.coverage_json if args.coverage_json.is_absolute() else ROOT / args.coverage_json
    try:
        summary = load_coverage_summary(path, expected_files=coverage_source_files())
    except (CoverageGateError, OSError, ValueError, subprocess.CalledProcessError) as exc:
        print_fail(gate_label)
        print_detail(str(exc))
        return 1

    print_detail(
        f"产品总行覆盖率: {summary.line_percentage:.2f}% "
        f"({summary.covered_lines}/{summary.total_lines})"
    )
    print_detail(
        f"产品总分支覆盖率: {summary.branch_percentage:.2f}% "
        f"({summary.covered_branches}/{summary.total_branches})，用于行为覆盖审阅"
    )
    print_pass(gate_label)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
