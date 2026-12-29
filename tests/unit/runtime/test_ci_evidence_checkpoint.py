"""验证完整 CI 证据传递的身份、边界、现场信息过滤及独立报告消费。"""

from __future__ import annotations

import json
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from scripts.common.junit_evidence import load_junit_evidence
from scripts.common.repository_layout import REPOSITORY_ROOT
from scripts.governance import check_coverage_report
from scripts.governance import ci_evidence_checkpoint as evidence
from scripts.governance.prepare_ci_reports import build_report_bundle

_COMMIT = 'a' * 40
_NODES = ['tests/a.py::test_a', 'tests/b.py::test_b']


def _write_json(path: Path, value: object) -> None:
    """写入合成机器证据，不启动远端服务。"""
    path.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')


def _junit(name: str, status: str = '') -> bytes:
    """生成可由正式解析器读取的一个被动 JUnit 用例。"""
    return (
        f'<testsuites><testsuite><testcase classname="example" name="{name}">'
        f'{status}</testcase></testsuite></testsuites>'
    ).encode()


def _resources(selected: list[str], *, skipped: bool = False) -> dict[str, object]:
    """记录完整用途分类和实际执行终态。"""
    return {'schema': 'localTestResources/v3', 'profile': 'ci-user', 'exit_code': 0,
            'selected': selected, 'excluded': [], 'requires_postgres': _NODES,
            'postgres_resources': {'database': _NODES[:1], 'exclusive_cluster': _NODES[1:]},
            'outcomes': {node: 'skipped' if skipped else 'passed' for node in selected}}


def _complete(root: Path) -> Path:
    """准备完整的前端、特权、普通测试及分支覆盖率证据。"""
    root.mkdir()
    gates: list[dict[str, object]] = [{'label': name, 'status': 'passed', 'duration_ms': 1} for name in (
        'pytest 所选资源测试', 'CI 特权宿主边界测试', '前端独立锁持有验证',
        'Python 覆盖率报告完整性',
    )]
    _write_json(root / 'validation-summary.json', {
        'schema': 'repositoryValidationSummary/v3', 'source': {'commit': _COMMIT, 'tracked_worktree_clean': True},
        'execution': {'coverage_mode': 'full'}, 'exit_code': 0, 'passed': len(gates), 'failed': 0, 'skipped': 0,
        'total_duration_ms': 10, 'gates': gates,
        'preparation_stages': [{'label': '后端依赖准备', 'status': 'passed', 'duration_ms': 3}],
    })
    _write_json(root / 'frontend-stages.json', {'schema': 'frontendValidationStages/v1',
                                                'stages': [{'label': '工作台页面测试', 'status': 'passed'}]})
    _write_json(root / 'test-resources.json', _resources(_NODES))
    (root / 'pytest-junit.xml').write_bytes(
        b'<testsuite><testcase classname="example" name="first"/>'
        b'<testcase classname="example" name="second"/></testsuite>'
    )
    (root / 'vitest-junit.xml').write_bytes(_junit('frontend'))
    (root / 'pytest-privileged-junit.xml').write_bytes(_junit('privileged'))
    counts = {'covered_lines': 2, 'num_statements': 3, 'covered_branches': 1, 'num_branches': 2}
    _write_json(root / 'python-coverage.json', {
        'meta': {'branch_coverage': True, 'context': 'synthetic-site-canary'}, 'totals': counts,
        'files': {'scripts/example.py': {'summary': counts, 'contexts': {'1': ['synthetic-site-canary']}}},
    })
    _write_json(root / 'repository-admission.json', {'schema': 'repositoryAdmission/v1',
                'commit': _COMMIT, 'run_id': '123', 'run_attempt': '1', 'exit_code': 0,
                'diagnostic': {'host': 'synthetic-site-canary'}})
    return root


def test_checkpoint_binds_run_commit_attempt_and_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """只接受同轮真实白名单与摘要；旧提交、重试编号和篡改均不能恢复。"""
    source = _complete(tmp_path / 'source')
    summary_path = source / 'validation-summary.json'
    summary = json.loads(summary_path.read_bytes())
    summary['execution']['evidence_root'] = '/synthetic-site-canary/reports'
    summary['gates'][0]['detail'] = 'synthetic-site-canary diagnostic'
    summary['preparation_stages'][0]['detail'] = 'synthetic-site-canary diagnostic'
    summary['preparation_stages'].extend([
        {'label': '未知耗时', 'status': 'passed', 'duration_ms': value} for value in (None, True, -1, '4', 2**63)
    ])
    summary['preparation_stages'].extend([None, {'label': '损坏遥测', 'status': 'unknown'}])
    _write_json(summary_path, summary)
    frontend_path = source / 'frontend-stages.json'
    document = json.loads(frontend_path.read_bytes())
    document['diagnostic'] = {'host': 'synthetic-site-canary'}
    document['stages'][0]['detail'] = 'synthetic-site-canary diagnostic'
    _write_json(frontend_path, document)
    junit_path = source / 'pytest-junit.xml'
    junit_path.write_bytes(junit_path.read_bytes().replace(
        b'<testsuite>', b'<testsuite hostname="synthetic-site-canary">'
        b'<properties><property name="site" value="synthetic-site-canary"/></properties>'
        b'<system-out>synthetic-site-canary diagnostic</system-out>',
    ))
    archive = tmp_path / 'site-canary-checkpoint.zip'
    evidence.pack(source, source, archive, _COMMIT, '123', '1')
    evidence.extract(archive, tmp_path / 'restored', _COMMIT, '123', '1')
    restored = tmp_path / 'restored'
    assert load_junit_evidence(restored / 'pytest-junit.xml').cases == load_junit_evidence(junit_path).cases
    restored_summary = json.loads((restored / 'validation-summary.json').read_bytes())
    assert restored_summary['total_duration_ms'] == 10
    assert [gate['duration_ms'] for gate in restored_summary['gates']] == [1, 1, 1, 1]
    assert restored_summary['preparation_stages'] == [
        {'label': '后端依赖准备', 'status': 'passed', 'duration_ms': 3},
        *[{'label': '未知耗时', 'status': 'passed', 'duration_ms': None}] * 5,
    ]
    with zipfile.ZipFile(archive) as packed:
        assert all(b'synthetic-site-canary' not in packed.read(name) for name in packed.namelist())
    assert b'synthetic-site-canary' in summary_path.read_bytes()
    assert b'synthetic-site-canary' in junit_path.read_bytes()
    original_archive = archive.read_bytes()
    with monkeypatch.context() as cli:
        cli.setattr(sys, 'argv', ['ci_evidence_checkpoint', 'pack', '--evidence-root', str(source),
                                 '--process-root', str(source),
                                 '--output', str(archive), '--commit', _COMMIT, '--run-id', '123', '--attempt', '1'])
        assert evidence.main() == 1
    captured = capsys.readouterr()
    assert captured.out == '[失败] CI 验证证据：操作=pack；类别=output_exists\n'
    assert captured.err == ''
    assert archive.read_bytes() == original_archive
    for commit, run_id, attempt in (('b' * 40, '123', '1'), (_COMMIT, '124', '1'), (_COMMIT, '123', '2')):
        with pytest.raises(ValueError, match='来源或配置'):
            evidence.extract(archive, tmp_path / 'rejected', commit, run_id, attempt)
    altered = tmp_path / 'altered.zip'
    with (
        zipfile.ZipFile(archive) as original,
        zipfile.ZipFile(altered, 'w', compression=zipfile.ZIP_DEFLATED) as replacement,
    ):
        for name in original.namelist():
            replacement.writestr(name, b'tampered' if name == 'pytest-junit.xml' else original.read(name))
    with pytest.raises(ValueError, match='摘要'):
        evidence.extract(altered, tmp_path / 'altered', _COMMIT, '123', '1')
    assert not (tmp_path / 'altered').exists()
    with zipfile.ZipFile(archive) as packed:
        expanded_size = sum(item.file_size for item in packed.infolist())
        configuration_digest = json.loads(packed.read('manifest.json'))['config_sha256']
    # 已核过的锁身份保持不变，只缩小传输预算；不让配置文件大小代替报告边界断言。
    with monkeypatch.context() as limits:
        limits.setattr(evidence, '_config_digest', lambda: configuration_digest)
        limits.setattr(evidence, '_MAX_BYTES', expanded_size)
        bounded = tmp_path / 'bounded.zip'
        evidence.pack(source, source, bounded, _COMMIT, '123', '1')
        evidence.extract(bounded, tmp_path / 'bounded', _COMMIT, '123', '1')
        limits.setattr(evidence, '_MAX_BYTES', expanded_size - 1)
        with pytest.raises(ValueError, match='原始总量'):
            evidence.pack(source, source, tmp_path / 'over-budget.zip', _COMMIT, '123', '1')
        assert not (tmp_path / 'over-budget.zip').exists()


@pytest.mark.parametrize('problem', [
    'missing', 'failed', 'privileged_skipped', 'incomplete', 'duplicate', 'duplicate_outcome', 'duplicate_manifest',
])
def test_checkpoint_rejects_invalid_evidence(tmp_path: Path, problem: str) -> None:
    """缺失、矛盾或重复身份与终态的证据不能保存或恢复为成功报告。"""
    source = _complete(tmp_path / 'source')
    if problem == 'duplicate_manifest':
        original = tmp_path / 'original.zip'
        evidence.pack(source, source, original, _COMMIT, '123', '1')
        archive = tmp_path / 'duplicate.zip'
        with (
            zipfile.ZipFile(original) as packed,
            zipfile.ZipFile(archive, 'w', compression=zipfile.ZIP_DEFLATED) as modified,
        ):
            for name in packed.namelist():
                raw = packed.read(name)
                if name == 'manifest.json':
                    manifest_key = b'"commit":'
                    raw = raw.replace(
                        manifest_key, manifest_key + json.dumps('b' * 40).encode() + b',' + manifest_key, 1,
                    )
                modified.writestr(name, raw)
        with pytest.raises(ValueError):
            evidence.extract(archive, tmp_path / 'rejected', _COMMIT, '123', '1')
        assert not (tmp_path / 'rejected').exists()
        return
    if problem == 'missing':
        (source / 'vitest-junit.xml').unlink()
    elif problem == 'failed':
        (source / 'pytest-junit.xml').write_bytes(_junit('first', '<failure/>'))
    elif problem == 'privileged_skipped':
        (source / 'pytest-privileged-junit.xml').write_bytes(_junit('privileged', '<skipped/>'))
    elif problem == 'incomplete':
        resources = _resources(_NODES[:1])
        resources['outcomes'] = {}
        _write_json(source / 'test-resources.json', resources)
    elif problem == 'duplicate_outcome':
        path = source / 'test-resources.json'
        outcome_key = json.dumps(_NODES[0]) + ': '
        path.write_text(
            path.read_text(encoding='utf-8').replace(outcome_key, outcome_key + '"failed", ' + outcome_key, 1),
            encoding='utf-8',
        )
    else:
        _write_json(source / 'frontend-stages.json', {'schema': 'frontendValidationStages/v1', 'stages': [
            {'label': '工作台页面测试', 'status': 'passed'},
            {'label': '工作台页面测试', 'status': 'passed'},
        ]})
    with pytest.raises((OSError, ValueError, check_coverage_report.CoverageGateError)):
        evidence.pack(source, source, tmp_path / 'rejected.zip', _COMMIT, '123', '1')
    assert not (tmp_path / 'rejected.zip').exists()


@pytest.mark.parametrize('problem', [
    'unsupported_version', 'encrypted_member', 'invalid_deflate', 'non_producer_compression',
])
def test_checkpoint_cli_rejects_invalid_checkpoint_zip_without_traceback(tmp_path: Path, problem: str) -> None:
    """非生产格式或无法解码的检查点返回固定类别，不输出异常正文或留下恢复目录。"""
    source = _complete(tmp_path / 'source')
    archive = tmp_path / 'checkpoint.zip'
    evidence.pack(source, source, archive, _COMMIT, '123', '1')
    if problem == 'non_producer_compression':
        with zipfile.ZipFile(archive) as original:
            members = {name: original.read(name) for name in original.namelist()}
        with zipfile.ZipFile(archive, 'w', compression=zipfile.ZIP_STORED) as replacement:
            for name, data in members.items():
                replacement.writestr(name, data)
    raw = bytearray(archive.read_bytes())
    end = raw.rfind(b'PK\x05\x06')
    central = int.from_bytes(raw[end + 16:end + 20], 'little')
    local = int.from_bytes(raw[central + 42:central + 46], 'little')
    assert raw[central:central + 4] == b'PK\x01\x02'
    assert raw[local:local + 4] == b'PK\x03\x04'
    if problem == 'unsupported_version':
        raw[central + 6:central + 8] = b'\xff\x00'
    elif problem == 'encrypted_member':
        raw[central + 8] |= 1
        raw[local + 6] |= 1
    elif problem == 'invalid_deflate':
        assert int.from_bytes(raw[central + 10:central + 12], 'little') == zipfile.ZIP_DEFLATED
        name_size = int.from_bytes(raw[local + 26:local + 28], 'little')
        extra_size = int.from_bytes(raw[local + 28:local + 30], 'little')
        data_offset = local + 30 + name_size + extra_size
        raw[data_offset] |= 0b110  # DEFLATE 的保留块类型不能作为有效压缩流读取。
    archive.write_bytes(raw)
    restored = tmp_path / 'restored'
    bootstrap = (
        "import runpy,sys;root=sys.argv.pop(1);sys.path[:0]=[root,root+'/src'];"
        "runpy.run_module('scripts.governance.ci_evidence_checkpoint',run_name='__main__')"
    )
    result = subprocess.run([
        sys.executable, '-I', '-S', '-B', '-c', bootstrap, str(REPOSITORY_ROOT),
        'extract', '--archive-path', str(archive), '--output-dir', str(restored),
        '--commit', _COMMIT, '--run-id', '123', '--attempt', '1',
    ], capture_output=True, text=True, encoding='utf-8', timeout=10, check=False)
    assert result.returncode == 1
    assert result.stdout == '[失败] CI 验证证据：操作=extract；类别=evidence_rejected\n'
    assert result.stderr == ''
    assert not restored.exists()
    assert archive.read_bytes() == raw


def test_final_checkpoint_feeds_independent_report_and_rejects_skipped_gate(tmp_path: Path) -> None:
    """最终检查点必须包含完整准出阶段，恢复后仍由正式报告入口独立校验。"""
    root = _complete(tmp_path / 'evidence')
    summary_path = root / 'validation-summary.json'
    summary = json.loads(summary_path.read_bytes())
    summary['gates'][0]['duration_ms'] = 11
    _write_json(summary_path, summary)
    archive = tmp_path / 'final.zip'
    evidence.pack(root, root, archive, _COMMIT, '123', '1')
    with zipfile.ZipFile(archive) as packed:
        assert all(b'synthetic-site-canary' not in packed.read(name) for name in packed.namelist())
    restored = tmp_path / 'restored'
    evidence.extract(archive, restored, _COMMIT, '123', '1')
    restored_summary = json.loads((restored / 'validation-summary.json').read_bytes())
    assert restored_summary['gates'][0]['duration_ms'] == 11
    assert restored_summary['preparation_stages'] == summary['preparation_stages']
    result = build_report_bundle(evidence_root=restored, process_root=restored,
                                 output_path=tmp_path / 'report' / 'report.zip', commit=_COMMIT,
                                 run_id='123', run_attempt='1', outcome='success', coverage_mode='full')
    assert result['validation_complete'] is True
    summary['gates'][-1]['status'] = 'skipped'
    _write_json(summary_path, summary)
    with pytest.raises(ValueError, match='未通过或未执行'):
        evidence.pack(root, root, tmp_path / 'rejected.zip', _COMMIT, '123', '1')
    summary['gates'].pop()
    summary['passed'] = len(summary['gates'])
    _write_json(summary_path, summary)
    with pytest.raises(ValueError, match='验证缺少通过阶段：Python 覆盖率报告完整性'):
        evidence.pack(root, root, tmp_path / 'missing.zip', _COMMIT, '123', '1')
