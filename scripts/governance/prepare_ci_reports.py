"""核对本轮验证证据，只把受控计数与身份投影为可分发产品摘要。"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import re
import zipfile
from collections import Counter
from pathlib import Path
from typing import Final

from agent_contracts.deployment.release import (
    PRODUCT_VERIFICATION_REPORT_NAMES,
    PRODUCT_VERIFICATION_SCHEMA,
    parse_product_verification,
)
from agent_contracts.foundation.strict_json import loads_strict_json
from scripts.common.ci_evidence_limits import MAX_CI_CHECKPOINT_BYTES
from scripts.common.junit_evidence import load_junit_evidence
from scripts.common.stable_file_input import StableFileReader, consume_stable_regular_file
from scripts.common.test_resource_evidence import validate_test_resource_report
from scripts.governance.check_coverage_report import CoverageGateError, load_coverage_summary

# 输入沿用 checkpoint 的内存边界；覆盖率验证后只发布既有汇总，上传预算独立约束展开内容和 ZIP。
MAX_INPUT_BYTES: Final[int] = MAX_CI_CHECKPOINT_BYTES
MAX_REPORT_BYTES: Final[int] = 20 * 1024 * 1024
_PYTEST_GATE: Final[str] = 'pytest 所选资源测试'
_PRIVILEGED_GATE: Final[str] = 'CI 特权宿主边界测试'
_COVERAGE_GATE: Final[str] = 'Python 覆盖率报告完整性'
_FRONTEND_GATE: Final[str] = '前端独立锁持有验证'


def _read(path: Path, max_bytes: int) -> bytes:
    """按剩余总量预算读取非空普通报告，拒绝链接和读取期漂移。"""
    try:
        return consume_stable_regular_file(
            path, max_bytes=max_bytes, allow_empty=False, consumer=StableFileReader.read_all,
        )
    except (OSError, ValueError) as exc:
        raise ValueError(f'报告不可读取或超过剩余 {max_bytes} 字节输入预算：{path.name}；{exc}') from exc


def _object(value: object, label: str) -> dict[str, object]:
    """要求机器证据为字符串键的 JSON 对象，避免宽松类型转换接受损坏报告。"""
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ValueError(f'{label} 必须是 JSON 对象')
    return value


def _json_document(data: bytes, label: str) -> dict[str, object]:
    """解码一份已冻结的 UTF-8 JSON 报告。"""
    return _object(loads_strict_json(data.decode('utf-8-sig')), label)


def _encode(value: object) -> bytes:
    """使用无 BOM、无非有限数值的紧凑 JSON 保存上传清单与覆盖率汇总。"""
    return (json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':')) + '\n').encode('utf-8')


def _status_map(value: object, label: str) -> dict[str, str]:
    """验证阶段名称唯一且终态属于准出合同，返回用于必需报告判断的状态映射。"""
    if not isinstance(value, list) or not value:
        raise ValueError(f'{label} 缺少阶段记录')
    result = {}
    for item in value:
        entry = _object(item, label)
        name, status = entry.get('label'), entry.get('status')
        if not isinstance(name, str) or not name or name in result:
            raise ValueError(f'{label} 阶段名称缺失或重复')
        if status not in ('passed', 'failed', 'skipped'):
            raise ValueError(f'{label} 阶段状态非法')
        result[name] = str(status)
    return result


def _validate_summary(
    summary: dict[str, object], *, commit: str, exit_code: int, coverage_mode: str,
) -> dict[str, str]:
    """核对摘要身份、退出状态和阶段计数，成功准出必须包含全部报告生产阶段。"""
    source = _object(summary.get('source'), 'source')
    execution = _object(summary.get('execution'), 'execution')
    if summary.get('schema') != 'repositoryValidationSummary/v3':
        raise ValueError('验证摘要 schema 不受支持')
    if source.get('commit') != commit or source.get('tracked_worktree_clean') is not True:
        raise ValueError('验证摘要与本轮提交或干净工作树身份不一致')
    if execution.get('coverage_mode') != coverage_mode:
        raise ValueError('验证摘要的覆盖率模式与本轮配置不一致')
    if type(summary.get('exit_code')) is not int or summary['exit_code'] != exit_code:
        raise ValueError('验证摘要与准出进程退出码不一致')
    statuses = _status_map(summary.get('gates'), 'gates')
    counts = Counter(statuses.values())
    for status in ('passed', 'failed', 'skipped'):
        if type(summary.get(status)) is not int or summary[status] != counts[status]:
            raise ValueError('验证摘要阶段计数不一致')
    if (exit_code == 0) != (counts['failed'] == 0):
        raise ValueError('验证摘要阶段结论与进程退出码不一致')
    if exit_code == 0:
        required_gates = [_PYTEST_GATE, _FRONTEND_GATE]
        if coverage_mode == 'full':
            required_gates.append(_COVERAGE_GATE)
        if any(statuses.get(gate) != 'passed' for gate in required_gates):
            raise ValueError('成功准出缺少必要报告的通过阶段')
    return statuses


def _validate_reports(
    reports: dict[str, bytes], statuses: dict[str, str], *, coverage_mode: str,
) -> tuple[list[str], dict[str, object]]:
    """按实际阶段核验：通过阶段须有有效报告，失败阶段列明缺少的预期报告，未执行阶段不额外要求报告。"""
    required = {'validation-summary.json'}
    expected = set(required)
    for gate, names in (
        (_PYTEST_GATE, ('pytest-junit.xml', 'test-resources.json')),
        (_PRIVILEGED_GATE, ('pytest-privileged-junit.xml',)),
        (_FRONTEND_GATE, ('frontend-stages.json', 'vitest-junit.xml')),
    ):
        if statuses.get(gate) in ('passed', 'failed'):
            expected.update(names)
        if statuses.get(gate) == 'passed':
            required.update(names)
    if coverage_mode == 'full' and statuses.get(_PYTEST_GATE) == 'passed':
        expected.add('python-coverage.json')
        required.add('python-coverage.json')
    missing = required - reports.keys()
    if missing:
        raise ValueError(f'已完成阶段缺少必要报告：{", ".join(sorted(missing))}')
    projected: dict[str, object] = {}
    selected_count = 0
    resource_outcomes: Counter[str] = Counter()
    if 'test-resources.json' in reports:
        resources = validate_test_resource_report(
            _json_document(reports['test-resources.json'], 'test-resources.json'),
            complete=statuses.get(_PYTEST_GATE) == 'passed',
        )
        selected_count = len(resources['selected'])
        resource_outcomes.update(resources['outcomes'].values())
        projected['test_resources'] = {
            'selected_count': selected_count, 'excluded_count': len(resources['excluded']),
            'database_count': len(resources['postgres_resources']['database']),
            'exclusive_cluster_count': len(resources['postgres_resources']['exclusive_cluster']),
        }
    if 'frontend-stages.json' in reports:
        frontend = _json_document(reports['frontend-stages.json'], 'frontend-stages.json')
        if frontend.get('schema') != 'frontendValidationStages/v1':
            raise ValueError('前端阶段报告 schema 不受支持')
        frontend_statuses = _status_map(frontend.get('stages'), 'frontend.stages')
        counts = Counter(frontend_statuses.values())
        projected['frontend_stages'] = {name: counts[name] for name in ('passed', 'failed', 'skipped')}
        if statuses.get(_FRONTEND_GATE) == 'passed' and (
            any(status != 'passed' for status in frontend_statuses.values())
            or frontend_statuses.get('工作台页面测试') != 'passed'
        ):
            raise ValueError('前端报告与通过的验证阶段冲突')
    for name, gate, check in (
        ('pytest-junit.xml', _PYTEST_GATE, 'python_tests'),
        ('pytest-privileged-junit.xml', _PRIVILEGED_GATE, 'privileged_tests'),
        ('vitest-junit.xml', _FRONTEND_GATE, 'frontend_tests'),
    ):
        if name not in reports:
            continue
        junit = load_junit_evidence(reports[name])
        counts = Counter(case.outcome for case in junit.cases)
        projected[check] = {name: counts[name] for name in ('passed', 'skipped', 'failure', 'error')}
        if statuses.get(gate) == 'passed' and any(
            case.outcome in ('error', 'failure') for case in junit.cases
        ):
            raise ValueError(f'{name} 包含失败用例，与通过阶段冲突')
        if gate == _PYTEST_GATE and statuses.get(gate) == 'passed' and (
            len(junit.cases) != selected_count
            or counts['passed'] != resource_outcomes['passed'] + resource_outcomes['xpassed']
            or counts['skipped'] != resource_outcomes['skipped'] + resource_outcomes['xfailed']
        ):
            raise ValueError('Python JUnit 与测试资源报告的执行数量或终态不一致')
        if (
            gate == _PRIVILEGED_GATE and statuses.get(gate) == 'passed'
            and any(case.outcome != 'passed' for case in junit.cases)
        ):
            raise ValueError('特权宿主证据中的用例必须全部通过')
    if 'python-coverage.json' in reports:
        try:
            coverage = load_coverage_summary(reports['python-coverage.json'])
        except CoverageGateError as exc:
            raise ValueError(f'覆盖率报告不能生成可信汇总：{exc}') from exc
        projected['coverage'] = {
            'covered_lines': coverage.covered_lines, 'total_lines': coverage.total_lines,
            'covered_branches': coverage.covered_branches, 'total_branches': coverage.total_branches,
        }
    return sorted(expected - reports.keys()), projected


def build_report_bundle(
    *, evidence_root: Path, process_root: Path, output_path: Path,
    commit: str, run_id: str, run_attempt: str, outcome: str, coverage_mode: str,
) -> dict[str, object]:
    """核验原始证据后生成正向字段摘要；原始日志、现场路径和用例正文不进入附件。

    参数:
        evidence_root/process_root（Path）表示本轮验证报告和进程回执所在目录。
        output_path（Path）表示新建输出目录内的唯一 ZIP，不能覆盖既有输出。
        commit/run_id/run_attempt（str）表示 GitHub 当前提交与运行身份。
        outcome/coverage_mode（str）表示 Actions 准出步骤终态与本轮覆盖率配置。
    返回:
        dict[str, object]: 已写入 ZIP 的报告清单，包含缺失证据与逐文件摘要。
    异常:
        ValueError/OSError: 身份、报告、预算或独占输出不满足约束时拒绝发布。
    """
    if not re.fullmatch(r'[0-9a-f]{40}', commit) or any(
        not re.fullmatch(r'[1-9][0-9]*', value) for value in (run_id, run_attempt)
    ):
        raise ValueError('提交或运行身份格式非法')
    if outcome not in ('success', 'failure') or coverage_mode not in ('full', 'none'):
        raise ValueError('准出终态或覆盖率模式非法')
    receipt_bytes = _read(process_root / 'repository-admission.json', MAX_INPUT_BYTES)
    receipt = _json_document(receipt_bytes, 'repository-admission.json')
    if any(receipt.get(key) != value for key, value in {
        'schema': 'repositoryAdmission/v1', 'commit': commit,
        'run_id': run_id, 'run_attempt': run_attempt,
    }.items()):
        raise ValueError('准出回执与本轮提交或运行身份不一致')
    exit_code = receipt.get('exit_code')
    if type(exit_code) is not int or (exit_code == 0) != (outcome == 'success'):
        raise ValueError('准出回执退出码与 Actions 步骤结论不一致')
    reports = {}
    raw_size = len(receipt_bytes)
    for name in PRODUCT_VERIFICATION_REPORT_NAMES:
        path = evidence_root / name
        if path.exists() or path.is_symlink():
            reports[name] = _read(path, MAX_INPUT_BYTES - raw_size)
            raw_size += len(reports[name])
    statuses = {}
    checks: dict[str, object] = {}
    if 'validation-summary.json' in reports:
        statuses = _validate_summary(
            _json_document(reports['validation-summary.json'], 'validation-summary.json'),
            commit=commit, exit_code=exit_code, coverage_mode=coverage_mode,
        )
        missing, checks = _validate_reports(reports, statuses, coverage_mode=coverage_mode)
    elif outcome == 'success':
        raise ValueError('成功准出缺少 validation-summary.json')
    else:
        # 入口提前失败时只记录已核进程身份和摘要缺口，原日志留在诊断现场。
        missing = ['validation-summary.json']
    counts = Counter(statuses.values())
    summary = parse_product_verification({
        'schema': PRODUCT_VERIFICATION_SCHEMA, 'purpose': 'product_release', 'source_commit': commit,
        'outcome': outcome, 'exit_code': exit_code, 'coverage_mode': coverage_mode,
        'validation_complete': outcome == 'success' and not missing,
        'gate_counts': {name: counts[name] for name in ('passed', 'failed', 'skipped')},
        'checks': checks, 'missing_reports': missing,
        'reason_codes': ([] if outcome == 'success' else [
            'VALIDATION_FAILED' if statuses else 'VALIDATION_SUMMARY_UNAVAILABLE'
        ]),
    })
    reports = {'product-verification.json': _encode(summary)}
    manifest: dict[str, object] = {
        'schema': 'ciReportBundle/v2', 'purpose': 'product_release',
        'commit': commit, 'run_id': run_id, 'run_attempt': run_attempt,
        'outcome': outcome, 'coverage_mode': coverage_mode, 'missing_reports': missing,
        'validation_complete': outcome == 'success' and not missing,
        'input_bytes': raw_size, 'max_input_bytes': MAX_INPUT_BYTES,
        'max_bytes': MAX_REPORT_BYTES,
        'files': [
            {'path': name, 'bytes': len(data), 'sha256': hashlib.sha256(data).hexdigest()}
            for name, data in sorted(reports.items())
        ],
    }
    reports['manifest.json'] = _encode(manifest)
    if sum(map(len, reports.values())) > MAX_REPORT_BYTES:
        raise ValueError('包含清单的报告总量超过预算')
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in sorted(reports.items()):
            archive.writestr(name, data)
    if buffer.tell() > MAX_REPORT_BYTES:
        raise ValueError('最终 ZIP 超过上传预算')
    output_path.parent.mkdir(mode=0o700)
    with output_path.open('xb') as output:
        output.write(buffer.getvalue())
    return manifest


def main(argv: list[str] | None = None) -> int:
    """读取工作流显式传入的本轮身份，校验并制包；任何失败返回非零阻止上传。"""
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('evidence-root', 'process-root', 'output-path'):
        parser.add_argument(f'--{name}', required=True, type=Path)
    for name in ('commit', 'run-id', 'run-attempt', 'outcome', 'coverage-mode'):
        parser.add_argument(f'--{name}', required=True)
    arguments = parser.parse_args(argv)
    try:
        manifest = build_report_bundle(**vars(arguments))
    except (OSError, ValueError) as exc:
        if isinstance(exc, FileExistsError):
            category = 'output_exists'
        elif isinstance(exc, OSError):
            category = 'io_failed'
        else:
            category = 'evidence_rejected'
        print(f'[失败] CI 产品验证摘要：类别={category}')
        return 1
    print(f'[通过] CI 产品验证摘要：完整验证={manifest["validation_complete"]}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
