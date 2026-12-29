"""用小型真实报告验证产品摘要的字段披露、身份、失败状态、体积预算和上传接线。"""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import pytest
import yaml

from agent_contracts.deployment.release import PRODUCT_VERIFICATION_SCHEMA, parse_product_verification
from scripts.common.repository_layout import REPOSITORY_ROOT
from scripts.common.stable_file_input import StableFileReader
from scripts.governance import prepare_ci_reports as reports
from tests.json_test_support import json_object

_COMMIT = 'a' * 40
_PYTEST = 'pytest 所选资源测试'
_COVERAGE = 'Python 覆盖率报告完整性'
_FRONTEND = '前端独立锁持有验证'
_JUNIT = b'<testsuites><testsuite><testcase classname="reports" name="example"/></testsuite></testsuites>'


def _write_json(path: Path, value: object) -> None:
    """把当前用例的机器证据写入独占临时目录。"""
    path.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')


@dataclass
class _Fixture:
    """保存本轮报告输入与独立制包输出，避免夹具依赖真实 CI 或业务数据。"""

    evidence: Path
    process: Path
    output: Path
    outcome: str

    def build(self) -> dict[str, object]:
        """调用真实制包入口并返回发布清单。"""
        return reports.build_report_bundle(
            evidence_root=self.evidence, process_root=self.process, output_path=self.output,
            commit=_COMMIT, run_id='123', run_attempt='2', outcome=self.outcome, coverage_mode='full',
        )


def _fixture(tmp_path: Path, *, outcome: str = 'success') -> _Fixture:
    """构造成功或阶段失败报告，不启动任何业务进程。"""
    evidence, process = tmp_path / 'evidence', tmp_path / 'process'
    evidence.mkdir()
    process.mkdir()
    success = outcome == 'success'
    exit_code = 0 if success else 17
    _write_json(process / 'repository-admission.json', {
        'schema': 'repositoryAdmission/v1', 'commit': _COMMIT,
        'run_id': '123', 'run_attempt': '2', 'exit_code': exit_code,
    })
    (process / 'repository-admission.log').write_text('准出进程输出\n', encoding='utf-8')
    _write_json(evidence / 'validation-summary.json', {
        'schema': 'repositoryValidationSummary/v3',
        'source': {'commit': _COMMIT, 'tracked_worktree_clean': True},
        'execution': {'coverage_mode': 'full'}, 'exit_code': exit_code,
        'passed': 3 if success else 0, 'failed': 0 if success else 1, 'skipped': 0 if success else 2,
        'gates': [
            {'label': _PYTEST, 'status': 'passed' if success else 'failed'},
            {'label': _COVERAGE, 'status': 'passed' if success else 'skipped'},
            {'label': _FRONTEND, 'status': 'passed' if success else 'skipped'},
        ],
    })
    (evidence / 'pytest-junit.xml').write_bytes(
        _JUNIT if success else _JUNIT.replace(b'/>', b'><failure>expected failure</failure></testcase>', 1)
    )
    _write_json(evidence / 'test-resources.json', {
        'schema': 'localTestResources/v3', 'profile': 'all', 'exit_code': 0 if success else 1,
        'selected': ['reports::example'], 'excluded': [], 'requires_postgres': [],
        'postgres_resources': {'database': [], 'exclusive_cluster': []},
        'outcomes': {'reports::example': 'passed' if success else 'failed'},
    })
    if success:
        (evidence / 'vitest-junit.xml').write_bytes(_JUNIT)
        _write_json(evidence / 'frontend-stages.json', {
            'schema': 'frontendValidationStages/v1',
            'stages': [{'label': '工作台页面测试', 'status': 'passed'}],
        })
        counts = {'covered_lines': 2, 'num_statements': 3, 'covered_branches': 1, 'num_branches': 2}
        _write_json(evidence / 'python-coverage.json', {
            'meta': {'branch_coverage': True}, 'totals': counts,
            'files': {'scripts/example.py': {'summary': counts}},
        })
    return _Fixture(evidence, process, tmp_path / 'upload' / 'reports.zip', outcome)


def test_only_allowlisted_reports_are_uploaded_and_manifest_matches_bytes(tmp_path: Path) -> None:
    """夹带缓存、临时数据库和未知报告不能进入 ZIP；每份上传报告的摘要与真实字节一致。"""
    fixture = _fixture(tmp_path)
    temporary = fixture.evidence / 'pytest-tmp'
    temporary.mkdir()
    (temporary / 'large-fixture.db').write_bytes(b'x' * 1024 * 1024)
    (fixture.evidence / 'unexpected.json').write_text('private fixture', encoding='utf-8')
    manifest = fixture.build()
    assert manifest['validation_complete'] is True and manifest['missing_reports'] == []
    with zipfile.ZipFile(fixture.output) as archive:
        assert set(archive.namelist()) == {
            'manifest.json', 'product-verification.json',
        }
        decoded = json.loads(archive.read('manifest.json'))
        for entry in decoded['files']:
            data = archive.read(entry['path'])
            assert len(data) == entry['bytes']
            assert hashlib.sha256(data).hexdigest() == entry['sha256']
        assert json.loads(archive.read('product-verification.json'))['checks']['coverage'] == {
            'covered_lines': 2, 'total_lines': 3, 'covered_branches': 1, 'total_branches': 2,
        }
    assert fixture.output.stat().st_size < reports.MAX_REPORT_BYTES


@pytest.mark.parametrize('result', ['single', 'multiple', 'missing', 'empty', 'skipped', 'failed'])
def test_privileged_gate_requires_all_root_test_evidence(tmp_path: Path, result: str) -> None:
    """特权报告须非空且全部通过；合法用例增减不影响准出，缺失、空报告、跳过与失败均拒绝。"""
    fixture = _fixture(tmp_path)
    summary_path = fixture.evidence / 'validation-summary.json'
    summary = json.loads(summary_path.read_text(encoding='utf-8'))
    summary['gates'].append({'label': 'CI 特权宿主边界测试', 'status': 'passed'})
    summary['passed'] += 1
    _write_json(summary_path, summary)
    if result != 'missing':
        cases = []
        count = 14 if result == 'multiple' else 0 if result == 'empty' else 1
        status = {'skipped': '<skipped/>', 'failed': '<failure/>'}.get(result, '')
        for number in range(count):
            cases.append(f'<testcase classname="privileged" name="case{number}">{status}</testcase>')
        xml = '<testsuites><testsuite>' + ''.join(cases) + '</testsuite></testsuites>'
        (fixture.evidence / 'pytest-privileged-junit.xml').write_text(xml, encoding='utf-8')
    if result in ('single', 'multiple'):
        assert fixture.build()['validation_complete'] is True
        with zipfile.ZipFile(fixture.output) as archive:
            assert json.loads(archive.read('product-verification.json'))['checks']['privileged_tests']['passed'] > 0
    else:
        with pytest.raises(ValueError):
            fixture.build()


@pytest.mark.parametrize('name', [
    'validation-summary.json', 'pytest-junit.xml', 'python-coverage.json',
    'frontend-stages.json', 'vitest-junit.xml', 'test-resources.json',
])
def test_success_with_missing_report_cannot_publish(tmp_path: Path, name: str) -> None:
    """已通过阶段缺少必需证据时必须拒绝发布，不生成可被上传步骤找到的 ZIP。"""
    fixture = _fixture(tmp_path)
    (fixture.evidence / name).unlink()
    with pytest.raises(ValueError, match='缺少'):
        fixture.build()
    assert not fixture.output.exists()


@pytest.mark.parametrize(('field', 'value'), [
    ('commit', 'b' * 40), ('run_id', '999'), ('run_attempt', '1'),
    ('schema', 'repositoryAdmission/v0'), ('exit_code', True), ('exit_code', 17),
])
def test_receipt_identity_or_outcome_mismatch_is_rejected(tmp_path: Path, field: str, value: object) -> None:
    """其他提交、运行、重试或不一致的进程状态不能混入当前报告包。"""
    fixture = _fixture(tmp_path)
    path = fixture.process / 'repository-admission.json'
    receipt = json.loads(path.read_bytes())
    receipt[field] = value
    _write_json(path, receipt)
    with pytest.raises(ValueError):
        fixture.build()
    assert not fixture.output.exists()


@pytest.mark.parametrize('problem', [
    'commit', 'dirty', 'counts', 'mode', 'junit', 'coverage', 'failed_junit', 'failed_frontend',
    'duplicate_coverage',
])
def test_inconsistent_report_cannot_claim_validation_passed(tmp_path: Path, problem: str) -> None:
    """通过结论必须与报告正文和源码身份相符，损坏 XML/coverage 不能仅靠文件名过关。"""
    fixture = _fixture(tmp_path)
    path = fixture.evidence / 'validation-summary.json'
    summary = json.loads(path.read_bytes())
    if problem == 'commit':
        summary['source']['commit'] = 'b' * 40
    elif problem == 'dirty':
        summary['source']['tracked_worktree_clean'] = False
    elif problem == 'counts':
        summary['passed'] = 99
    elif problem == 'mode':
        summary['execution']['coverage_mode'] = 'none'
    elif problem == 'junit':
        (fixture.evidence / 'pytest-junit.xml').write_bytes(b'<broken>')
    elif problem == 'failed_junit':
        (fixture.evidence / 'pytest-junit.xml').write_bytes(
            _JUNIT.replace(b'/>', b'><failure>unexpected failure</failure></testcase>', 1)
        )
    elif problem == 'failed_frontend':
        _write_json(fixture.evidence / 'frontend-stages.json', {
            'schema': 'frontendValidationStages/v1',
            'stages': [{'label': '工作台页面测试', 'status': 'failed'}],
        })
    elif problem == 'duplicate_coverage':
        coverage_path = fixture.evidence / 'python-coverage.json'
        raw = coverage_path.read_text(encoding='utf-8')
        coverage_path.write_text(raw.replace('"covered_lines": ', '"covered_lines": true, "covered_lines": ', 1),
                                 encoding='utf-8')
    else:
        _write_json(fixture.evidence / 'python-coverage.json', {'totals': {}})
    _write_json(path, summary)
    with pytest.raises((ValueError, RuntimeError)):
        fixture.build()
    assert not fixture.output.exists()


def test_failure_keeps_diagnostics_without_requiring_unstarted_stages(tmp_path: Path) -> None:
    """失败摘要保留已核计数和稳定原因码，原始 JUnit 与日志不进入产品附件。"""
    fixture = _fixture(tmp_path, outcome='failure')
    path = fixture.evidence / 'test-resources.json'
    resource = json.loads(path.read_bytes())
    resource['selected'].append('reports::not_started')
    _write_json(path, resource)
    manifest = fixture.build()
    assert manifest['outcome'] == 'failure' and manifest['validation_complete'] is False
    with zipfile.ZipFile(fixture.output) as archive:
        summary = json.loads(archive.read('product-verification.json'))
        assert summary['reason_codes'] == ['VALIDATION_FAILED']
        assert summary['checks']['python_tests']['failure'] == 1
        assert set(archive.namelist()) == {'manifest.json', 'product-verification.json'}


def test_product_attachment_omits_free_text_in_every_accepted_report(tmp_path: Path) -> None:
    """合法报告中的现场文本不因文件名、字段名或通过结论而取得披露资格。"""
    fixture = _fixture(tmp_path, outcome='failure')
    private = 'site-private-canary-unique'
    receipt_path = fixture.process / 'repository-admission.json'
    receipt = json.loads(receipt_path.read_bytes())
    receipt['diagnostic'] = private
    _write_json(receipt_path, receipt)
    summary_path = fixture.evidence / 'validation-summary.json'
    summary = json.loads(summary_path.read_bytes())
    summary['source']['worktree_path'] = private
    summary['gates'][0]['detail'] = private
    summary['gates'].append({'label': private, 'status': 'skipped'})
    summary['skipped'] += 1
    _write_json(summary_path, summary)
    junit_path = fixture.evidence / 'pytest-junit.xml'
    junit_path.write_bytes(junit_path.read_bytes().replace(b'reports', private.encode()).replace(
        b'expected failure', private.encode(),
    ))
    resource_path = fixture.evidence / 'test-resources.json'
    resource = json.loads(resource_path.read_bytes())
    resource['selected'] = [private]
    resource['outcomes'] = {private: 'failed'}
    _write_json(resource_path, resource)
    _write_json(fixture.evidence / 'frontend-stages.json', {
        'schema': 'frontendValidationStages/v1',
        'stages': [{'label': private, 'status': 'failed', 'detail': private}],
    })
    (fixture.process / 'repository-admission.log').write_text(private, encoding='utf-8')
    fixture.build()
    with zipfile.ZipFile(fixture.output) as archive:
        assert set(archive.namelist()) == {'manifest.json', 'product-verification.json'}
        assert all(private.encode() not in archive.read(name) for name in archive.namelist())
        product = json.loads(archive.read('product-verification.json'))
        assert product['source_commit'] == _COMMIT
        assert product['gate_counts'] == {'passed': 0, 'failed': 1, 'skipped': 3}
        assert product['checks']['python_tests']['failure'] == 1


@pytest.mark.parametrize('mutation', (
    'unknown-field', 'missing-check', 'failed-check', 'privileged-skip', 'missing-gate', 'empty-frontend',
    'empty-python-tests', 'empty-frontend-tests', 'empty-privileged-tests', 'empty-resources',
    'empty-coverage-lines', 'empty-coverage-branches', 'selection-count', 'missing-report',
))
def test_product_summary_cannot_claim_unproven_success(mutation: str) -> None:
    """成功摘要须有实际记录，失败与常规跳过按原计数保留。"""
    summary = json_object({
        'schema': PRODUCT_VERIFICATION_SCHEMA, 'purpose': 'product_release', 'source_commit': _COMMIT,
        'outcome': 'success', 'exit_code': 0, 'coverage_mode': 'full', 'validation_complete': True,
        'gate_counts': {'passed': 3, 'failed': 0, 'skipped': 0}, 'missing_reports': [], 'reason_codes': [],
        'checks': {
            'python_tests': {'passed': 1, 'skipped': 0, 'failure': 0, 'error': 0},
            'frontend_tests': {'passed': 1, 'skipped': 0, 'failure': 0, 'error': 0},
            'frontend_stages': {'passed': 1, 'failed': 0, 'skipped': 0},
            'test_resources': {'selected_count': 1, 'excluded_count': 0, 'database_count': 0,
                               'exclusive_cluster_count': 0},
            'coverage': {'covered_lines': 2, 'total_lines': 3, 'covered_branches': 1, 'total_branches': 2},
        },
    })
    assert parse_product_verification(summary) == summary
    if mutation == 'unknown-field':
        summary['site_path'] = '/private/site'
    elif mutation == 'missing-check':
        summary['checks'].pop('python_tests')
    elif mutation == 'failed-check':
        summary['checks']['python_tests']['failure'] = 1
    elif mutation == 'privileged-skip':
        summary['checks']['privileged_tests'] = {'passed': 0, 'skipped': 1, 'failure': 0, 'error': 0}
    elif mutation == 'missing-gate':
        summary['gate_counts']['passed'] = 2
    elif mutation in ('empty-python-tests', 'empty-frontend-tests'):
        name = mutation.removeprefix('empty-').replace('-', '_')
        summary['checks'][name] = {'passed': 0, 'skipped': 1, 'failure': 0, 'error': 0}
        assert parse_product_verification(summary)['checks'] == summary['checks']
        summary['checks'][name]['skipped'] = 0
    elif mutation == 'empty-privileged-tests':
        summary['checks']['privileged_tests'] = {'passed': 0, 'skipped': 0, 'failure': 0, 'error': 0}
    elif mutation == 'empty-resources':
        summary['checks']['test_resources']['selected_count'] = 0
    elif mutation == 'selection-count':
        summary['checks']['test_resources']['selected_count'] = 2
    elif mutation == 'missing-report':
        summary.update(missing_reports=['pytest-junit.xml'], validation_complete=False)
    elif mutation.startswith('empty-coverage-'):
        kind = mutation.removeprefix('empty-coverage-')
        summary['checks']['coverage'][f'covered_{kind}'] = 0
        summary['checks']['coverage'][f'total_{kind}'] = 0
    else:
        summary['checks']['frontend_stages']['passed'] = 0
    with pytest.raises(ValueError, match='product_verification_'):
        parse_product_verification(summary)
    if mutation.startswith('empty-') or mutation in ('selection-count', 'missing-report'):
        summary.update(outcome='failure', exit_code=1, validation_complete=False, reason_codes=['VALIDATION_FAILED'])
        summary['gate_counts']['failed'] = 1
        assert parse_product_verification(summary)['checks'] == summary['checks']


def test_early_failure_is_explicitly_incomplete(tmp_path: Path) -> None:
    """验证入口提前失败时记录已核进程身份与稳定原因码，并明确记录摘要缺失。"""
    fixture = _fixture(tmp_path, outcome='failure')
    (fixture.evidence / 'validation-summary.json').unlink()
    manifest = fixture.build()
    assert manifest['missing_reports'] == ['validation-summary.json']
    assert manifest['validation_complete'] is False
    with zipfile.ZipFile(fixture.output) as archive:
        assert set(archive.namelist()) == {'manifest.json', 'product-verification.json'}
        assert json.loads(archive.read('product-verification.json'))['reason_codes'] == [
            'VALIDATION_SUMMARY_UNAVAILABLE'
        ]


def test_test_process_crash_without_junit_remains_incomplete(tmp_path: Path) -> None:
    """测试进程崩溃未生成 JUnit 时允许留诊断，但必须列明缺失且保持失败身份。"""
    fixture = _fixture(tmp_path, outcome='failure')
    (fixture.evidence / 'pytest-junit.xml').unlink()
    manifest = fixture.build()
    assert manifest['missing_reports'] == ['pytest-junit.xml']
    assert manifest['validation_complete'] is False


def test_unused_diagnostic_log_does_not_affect_product_summary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """未列为产品输入的原始日志不会被读取或占用附件预算。"""
    fixture = _fixture(tmp_path, outcome='failure')
    monkeypatch.setattr(reports, 'MAX_INPUT_BYTES', 4096)
    (fixture.process / 'repository-admission.log').write_bytes(b'x' * 4097)
    assert fixture.build()['outcome'] == 'failure'
    with zipfile.ZipFile(fixture.output) as archive:
        assert 'repository-admission.log' not in archive.namelist()


def test_total_report_budget_is_enforced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """合计超限时在读取前拒绝当前报告，不先加载所有内容再判断总量。"""
    fixture = _fixture(tmp_path)
    largest = max(path.stat().st_size for path in fixture.evidence.iterdir())
    budget = largest + 1
    monkeypatch.setattr(reports, 'MAX_INPUT_BYTES', budget)
    consumed = 0
    read_all = StableFileReader.read_all

    def track_input(reader: StableFileReader) -> bytes:
        nonlocal consumed
        data = read_all(reader)
        consumed += len(data)
        return data

    monkeypatch.setattr(StableFileReader, 'read_all', track_input)
    with pytest.raises(ValueError) as failure:
        fixture.build()
    assert consumed <= budget
    assert 'validation-summary.json' in str(failure.value)
    assert not fixture.output.exists()


def test_detailed_coverage_input_is_bounded_separately_from_upload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """总输入恰好占满预算仍可发布汇总；详细覆盖率不占用上传预算且保持原样。"""
    fixture = _fixture(tmp_path)
    path = fixture.evidence / 'python-coverage.json'
    raw = path.read_bytes() + b' ' * 10000
    path.write_bytes(raw)
    input_size = sum(report.stat().st_size for report in fixture.evidence.iterdir())
    input_size += (fixture.process / 'repository-admission.json').stat().st_size
    monkeypatch.setattr(reports, 'MAX_INPUT_BYTES', input_size)
    monkeypatch.setattr(reports, 'MAX_REPORT_BYTES', 6144)
    manifest = fixture.build()
    input_bytes, maximum_input = manifest['input_bytes'], manifest['max_input_bytes']
    assert isinstance(input_bytes, int) and isinstance(maximum_input, int)
    assert reports.MAX_REPORT_BYTES < input_bytes == maximum_input
    assert manifest['validation_complete'] is True
    assert path.read_bytes() == raw
    with zipfile.ZipFile(fixture.output) as archive:
        assert json.loads(archive.read('product-verification.json'))['checks']['test_resources'] == {
            'selected_count': 1, 'excluded_count': 0, 'database_count': 0, 'exclusive_cluster_count': 0,
        }
        assert 'python-coverage.json' not in archive.namelist()
        assert json.loads(archive.read('product-verification.json'))['checks']['coverage'] == {
            'covered_lines': 2, 'total_lines': 3, 'covered_branches': 1, 'total_branches': 2,
        }
        assert sum(item.file_size for item in archive.infolist()) <= reports.MAX_REPORT_BYTES


def test_input_detail_is_omitted_before_product_output_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """原始诊断文字即使满足输入预算，也不能作为字段进入产品摘要。"""
    fixture = _fixture(tmp_path, outcome='failure')
    summary_path = fixture.evidence / 'validation-summary.json'
    source = json.loads(summary_path.read_bytes())
    source['gates'][0]['detail'] = 'private-detail' * 700
    _write_json(summary_path, source)
    monkeypatch.setattr(reports, 'MAX_INPUT_BYTES', 32768)
    monkeypatch.setattr(reports, 'MAX_REPORT_BYTES', 6144)
    fixture.build()
    with zipfile.ZipFile(fixture.output) as archive:
        assert sum(item.file_size for item in archive.infolist()) < reports.MAX_REPORT_BYTES
        assert b'private-detail' not in archive.read('product-verification.json')


def test_hardlinked_report_is_rejected(tmp_path: Path) -> None:
    """白名单文件也必须是普通独占输入，不能通过硬链接引入外部内容。"""
    fixture = _fixture(tmp_path)
    os.link(fixture.evidence / 'pytest-junit.xml', tmp_path / 'alias.xml')
    with pytest.raises(ValueError, match='pytest-junit.xml'):
        fixture.build()


def test_final_zip_budget_includes_archive_overhead(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """原始报告含清单可容纳但 ZIP 目录开销导致超限时，仍不发布待上传文件。"""
    fixture = _fixture(tmp_path)
    fixture.build()
    with zipfile.ZipFile(fixture.output) as archive:
        uncompressed_size = sum(item.file_size for item in archive.infolist())
    fixture.output.unlink()
    fixture.output.parent.rmdir()
    monkeypatch.setattr(reports, 'MAX_REPORT_BYTES', uncompressed_size)
    original_zipfile = zipfile.ZipFile

    def uncompressed(file: io.BytesIO, mode: Literal['w'], *, compression: int) -> zipfile.ZipFile:
        """只为本用例选择真实 STORE 模式，不能改标准库枚举使 compressor 误判。"""
        assert compression == zipfile.ZIP_DEFLATED
        return original_zipfile(file, mode, compression=zipfile.ZIP_STORED)

    monkeypatch.setattr(zipfile, 'ZipFile', uncompressed)
    with pytest.raises(ValueError, match='最终 ZIP'):
        fixture.build()
    assert not fixture.output.exists()


@pytest.mark.parametrize('case', [
    'overlap', 'missing_outcome', 'old_schema', 'unselected_outcome',
    'junit_count', 'junit_outcome', 'mixed_outcomes',
])
def test_resource_report_must_bind_disjoint_scope_and_actual_outcome(tmp_path: Path, case: str) -> None:
    """分类、执行数量与终态须一致；参数化节点的 skip、xfail 和 xpass 保留实际结果。"""
    fixture = _fixture(tmp_path)
    path = fixture.evidence / 'test-resources.json'
    resource = json.loads(path.read_bytes())
    if case == 'overlap':
        resource['requires_postgres'] = ['reports::example']
        resource['postgres_resources'] = {'database': ['reports::example'], 'exclusive_cluster': ['reports::example']}
    elif case == 'missing_outcome':
        resource['outcomes'] = {}
    elif case == 'old_schema':
        resource['schema'] = 'localTestResources/v2'
    elif case == 'junit_count':
        resource['selected'].append('reports::missing')
        resource['outcomes']['reports::missing'] = 'passed'
    elif case == 'junit_outcome':
        resource['outcomes']['reports::example'] = 'skipped'
    elif case == 'mixed_outcomes':
        resource['outcomes'] = {f'reports::example[{outcome}]': outcome
                                for outcome in ('passed', 'skipped', 'xfailed', 'xpassed')}
        resource['selected'] = list(resource['outcomes'])
        cases = ''.join(
            f'<testcase classname="reports" name="example[{outcome}]">'
            + ('<skipped/>' if outcome in ('skipped', 'xfailed') else '') + '</testcase>'
            for outcome in resource['outcomes'].values()
        )
        (fixture.evidence / 'pytest-junit.xml').write_text(
            '<testsuites><testsuite>' + cases + '</testsuite></testsuites>', encoding='utf-8',
        )
    else:
        resource['outcomes']['unselected'] = 'passed'
    _write_json(path, resource)
    if case == 'mixed_outcomes':
        assert fixture.build()['validation_complete'] is True
        with zipfile.ZipFile(fixture.output) as archive:
            summary = json.loads(archive.read('product-verification.json'))
        assert summary['checks']['python_tests'] == {'passed': 2, 'skipped': 2, 'failure': 0, 'error': 0}
        assert summary['checks']['test_resources']['selected_count'] == 4
        return
    with pytest.raises(ValueError, match='测试资源报告'):
        fixture.build()
    assert not fixture.output.exists()


def test_existing_output_is_not_overwritten(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """已有输出目录不能被复用，防止其他轮次的 ZIP 被覆盖或错误上传。"""
    fixture = _fixture(tmp_path)
    fixture.output = fixture.output.with_name('site-canary-report.zip')
    fixture.output.parent.mkdir()
    fixture.output.write_bytes(b'previous')
    assert reports.main([
        '--evidence-root', str(fixture.evidence), '--process-root', str(fixture.process),
        '--output-path', str(fixture.output), '--commit', _COMMIT, '--run-id', '123',
        '--run-attempt', '2', '--outcome', 'success', '--coverage-mode', 'full',
    ]) == 1
    captured = capsys.readouterr()
    assert captured.out == '[失败] CI 产品验证摘要：类别=output_exists\n'
    assert captured.err == ''
    assert fixture.output.read_bytes() == b'previous'


def test_workflow_cli_bootstraps_without_installed_dependencies(tmp_path: Path) -> None:
    """独立报告任务使用隔离 Python，无需已安装依赖即可完成成功制包。"""
    fixture = _fixture(tmp_path)
    fixture.output = fixture.output.with_name('site-canary-report.zip')
    workflow = yaml.safe_load((REPOSITORY_ROOT / '.github/workflows/ci.yml').read_text(encoding='utf-8'))
    steps = workflow['jobs']['admission-reports']['steps']
    prepare = next(step for step in steps if step.get('id') == 'admission_reports')
    bootstrap = next(line.strip().strip("' \\") for line in prepare['run'].splitlines()
                     if 'scripts.governance.prepare_ci_reports' in line)
    result = subprocess.run([
        sys.executable, '-I', '-S', '-B', '-c', bootstrap, str(REPOSITORY_ROOT),
        '--evidence-root', str(fixture.evidence), '--process-root', str(fixture.process),
        '--output-path', str(fixture.output), '--commit', _COMMIT,
        '--run-id', '123', '--run-attempt', '2', '--outcome', 'success', '--coverage-mode', 'full',
    ], capture_output=True, text=True, encoding='utf-8', timeout=10, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout == '[通过] CI 产品验证摘要：完整验证=True\n'
    assert result.stderr == ''
    assert fixture.output.is_file()
    admission_steps = workflow['jobs']['validate']['steps']
    preflight = next(step for step in admission_steps if step['name'] == 'Check evidence storage availability')
    upload = next(step for step in steps if step['name'] == 'Retain repository admission evidence')
    assert admission_steps.index(preflight) < next(index for index, step in enumerate(admission_steps)
                                                   if step['name'] == 'Run repository admission')
    assert preflight['with']['retention-days'] == 1
    assert preflight['with']['if-no-files-found'] == 'error'
    assert upload['with']['archive'] is False
    assert upload['with']['path'] == '${{ env.CI_REPORT_BUNDLE }}'
    assert "steps.admission_reports.outcome == 'success'" in upload['if']
    assert '!cancelled()' in upload['if']
    assert upload['with']['retention-days'] == '${{ env.CI_EVIDENCE_RETENTION_DAYS }}'
    assert workflow['env']['CI_EVIDENCE_RETENTION_DAYS'] == '7'
