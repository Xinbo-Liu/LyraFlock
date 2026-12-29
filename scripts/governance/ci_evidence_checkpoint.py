"""CI 完整验证报告的有界传递、来源核对与现场信息过滤。"""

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
from xml.etree import ElementTree

from agent_contracts.deployment.release import PRODUCT_VERIFICATION_REPORT_NAMES
from agent_contracts.foundation.strict_json import loads_strict_json
from scripts.common.ci_evidence_limits import MAX_CI_CHECKPOINT_BYTES
from scripts.common.junit_evidence import JUnitCaseEvidence, load_junit_evidence
from scripts.common.repository_layout import REPOSITORY_ROOT
from scripts.common.stable_file_input import StableFileReader, consume_stable_regular_file
from scripts.common.test_resource_evidence import validate_test_resource_report
from scripts.governance.check_coverage_report import (
    CoverageGateError,
    project_coverage_report,
)

_MAX_BYTES: Final[int] = MAX_CI_CHECKPOINT_BYTES
_REPORT_FILES: Final[tuple[str, ...]] = (*PRODUCT_VERIFICATION_REPORT_NAMES, 'repository-admission.json')
_CONFIG_FILES: Final[tuple[str, ...]] = (
    '.github/workflows/ci.yml', '.python-version', 'pyproject.toml', 'uv.lock',
    'release/supply-chain.lock.json', 'docs/knowledge_base/contract/candidate-lock.json',
    'scripts/assets/catalog.toml',
    'frontend/package-lock.json',
)


def _read(path: Path) -> bytes:
    """只读取有界非空普通文件，拒绝链接和读取时身份变化。"""
    return consume_stable_regular_file(
        path, max_bytes=_MAX_BYTES, allow_empty=False, consumer=StableFileReader.read_all,
    )


def _json(data: bytes) -> dict[str, object]:
    """严格读取 UTF-8 JSON 对象，重复字段不能在身份与终态核对前覆盖原值。"""
    result = loads_strict_json(data.decode('utf-8-sig'))
    if not isinstance(result, dict):
        raise ValueError('CI 验证证据必须是 JSON 对象')
    return result


def _encode(value: object) -> bytes:
    """以稳定、无 BOM 的紧凑 JSON 编码证据。"""
    return (json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':')) + '\n').encode('utf-8')


def _config_digest() -> str:
    """绑定源码工作流、工具链和依赖锁的实际字节。"""
    digest = hashlib.sha256()
    for name in _CONFIG_FILES:
        data = _read(REPOSITORY_ROOT / name)
        digest.update(name.encode('utf-8') + b'\0' + hashlib.sha256(data).digest())
    return digest.hexdigest()


def _validate_identity(commit: str, run_id: str, attempt: str) -> None:
    """只接受规范的提交、运行及尝试身份。"""
    if not re.fullmatch(r'[0-9a-f]{40}', commit) or any(
        not re.fullmatch(r'[1-9][0-9]*', value) for value in (run_id, attempt)
    ):
        raise ValueError('CI 验证提交或运行身份非法')


def _duration(value: object) -> int | None:
    """只传递非负整数耗时；缺失或损坏的遥测不改变验证终态。"""
    return value if type(value) is int and 0 <= value < 2**63 else None


def _stage_fields(stage: dict[str, object]) -> dict[str, object]:
    """保留阶段标识、终态和耗时，现场详情留在原报告。"""
    return {'label': stage['label'], 'status': stage['status'],
            'duration_ms': _duration(stage.get('duration_ms'))}


def _junit_bytes(cases: tuple[JUnitCaseEvidence, ...]) -> bytes:
    """从已解析用例重建 JUnit，不转发宿主属性、properties 或诊断正文。"""
    root = ElementTree.Element('testsuites')
    suite = ElementTree.SubElement(root, 'testsuite', name='repository-admission')
    for case in cases:
        attributes = {'classname': case.classname, 'name': case.name}
        if case.duration_seconds is not None:
            attributes['time'] = str(case.duration_seconds)
        element = ElementTree.SubElement(suite, 'testcase', attributes)
        if case.outcome != 'passed':
            ElementTree.SubElement(element, case.outcome)
    with io.BytesIO() as buffer:
        ElementTree.ElementTree(root).write(buffer, encoding='utf-8', xml_declaration=True)
        return buffer.getvalue()


def _project_reports(files: dict[str, bytes], commit: str) -> None:
    """核验阶段、资源及用例结论，把报告所需字段写回当前字节快照。"""
    if sum(map(len, files.values())) > _MAX_BYTES:
        raise ValueError('CI 验证原始报告总量超过预算')
    summary = _json(files['validation-summary.json'])
    source, execution, gates = summary.get('source'), summary.get('execution'), summary.get('gates')
    if (
        summary.get('schema') != 'repositoryValidationSummary/v3'
        or type(summary.get('exit_code')) is not int or summary.get('exit_code') != 0
        or not isinstance(source, dict) or source.get('commit') != commit
        or source.get('tracked_worktree_clean') is not True
        or not isinstance(execution, dict) or execution.get('coverage_mode') != 'full'
        or not isinstance(gates, list)
    ):
        raise ValueError('验证摘要身份或结论非法')
    statuses: dict[str, str] = {}
    for item in gates:
        if not isinstance(item, dict) or not isinstance(item.get('label'), str):
            raise ValueError('验证阶段证据非法')
        label, status = str(item['label']), item.get('status')
        if label in statuses or status != 'passed':
            raise ValueError('验证阶段重复、未通过或未执行')
        statuses[label] = str(status)
    counts = Counter(statuses.values())
    if any(type(summary.get(status)) is not int or summary[status] != counts[status]
           for status in ('passed', 'failed', 'skipped')):
        raise ValueError('验证阶段计数不一致')
    for label in ('pytest 所选资源测试', 'CI 特权宿主边界测试', '前端独立锁持有验证',
                  'AT/IT 场景 pytest 证据', 'Python 覆盖率报告完整性'):
        if statuses.get(label) != 'passed':
            raise ValueError(f'验证缺少通过阶段：{label}')
    frontend = _json(files['frontend-stages.json'])
    stages = frontend.get('stages')
    if frontend.get('schema') != 'frontendValidationStages/v1' or not isinstance(stages, list):
        raise ValueError('前端阶段证据非法')
    frontend_labels: set[str] = set()
    for stage in stages:
        if (
            not isinstance(stage, dict) or not isinstance(stage.get('label'), str)
            or stage['label'] in frontend_labels or stage.get('status') != 'passed'
        ):
            raise ValueError('前端阶段重复或未通过')
        frontend_labels.add(stage['label'])
    if '工作台页面测试' not in frontend_labels:
        raise ValueError('验证缺少完整前端测试')
    resources = validate_test_resource_report(_json(files['test-resources.json']), complete=True)
    if resources['profile'] != 'ci-user':
        raise ValueError('CI 普通测试资源配置不匹配')
    for name in ('pytest-junit.xml', 'pytest-privileged-junit.xml', 'vitest-junit.xml'):
        cases = load_junit_evidence(files[name]).cases
        if any(case.outcome in ('failure', 'error') for case in cases):
            raise ValueError(f'验证报告包含失败：{name}')
        if name == 'pytest-junit.xml' and len(cases) != len(resources['selected']):
            raise ValueError('JUnit 数量与实际执行清单不一致')
        if name == 'pytest-privileged-junit.xml' and any(case.outcome != 'passed' for case in cases):
            raise ValueError('特权用例必须全部通过')
        files[name] = _junit_bytes(cases)
    files['test-resources.json'] = _encode(resources)
    files['frontend-stages.json'] = _encode({
        'schema': frontend['schema'], 'stages': [_stage_fields(stage) for stage in stages],
    })
    preparation = summary.get('preparation_stages')
    files['validation-summary.json'] = _encode({
        **{name: summary[name] for name in ('schema', 'exit_code', 'passed', 'failed', 'skipped')},
        'source': {name: source[name] for name in ('commit', 'tracked_worktree_clean')},
        'execution': {'coverage_mode': execution['coverage_mode']},
        'total_duration_ms': _duration(summary.get('total_duration_ms')),
        'preparation_stages': [
            _stage_fields(stage) for stage in (preparation if isinstance(preparation, list) else [])
            if isinstance(stage, dict) and isinstance(stage.get('label'), str)
            and stage.get('status') in ('passed', 'failed')
        ],
        'gates': [_stage_fields(gate) for gate in gates],
    })


def _pack(
    *, files: dict[str, bytes], output: Path, commit: str, run_id: str, attempt: str,
) -> None:
    """只打包白名单和摘要，原始与压缩总量均受限且不覆盖已有输出。"""
    _validate_identity(commit, run_id, attempt)
    manifest = {
        'schema': 'ciEvidenceCheckpoint/v1', 'commit': commit, 'run_id': run_id,
        'attempt': attempt, 'config_sha256': _config_digest(),
        'files': {name: {'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()}
                  for name, data in sorted(files.items())},
    }
    manifest_bytes = _encode(manifest)
    if sum(map(len, files.values())) + len(manifest_bytes) > _MAX_BYTES:
        raise ValueError('CI 验证证据原始总量超过预算')
    with io.BytesIO() as buffer:
        with zipfile.ZipFile(buffer, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr('manifest.json', manifest_bytes)
            for name, data in sorted(files.items()):
                archive.writestr(name, data)
        if buffer.tell() > _MAX_BYTES:
            raise ValueError('CI 验证压缩证据超过预算')
        with output.open('xb') as stream:
            stream.write(buffer.getvalue())


def _read_zip_member(archive: zipfile.ZipFile, name: str) -> bytes:
    """只规范 ZIP 成员解码故障，内容与身份由调用方继续核验。"""
    try:
        return archive.read(name)
    except Exception as exc:
        raise ValueError('CI 验证 ZIP 成员无法解码') from exc


def _unpack(
    *, archive_path: Path, commit: str, run_id: str, attempt: str,
) -> dict[str, bytes]:
    """只接收生产器的 DEFLATE 检查点，核对成员、字节预算、来源身份和摘要。"""
    _validate_identity(commit, run_id, attempt)
    archive_bytes = _read(archive_path)
    try:
        archive = zipfile.ZipFile(io.BytesIO(archive_bytes))
    except Exception as exc:
        raise ValueError('CI 验证 ZIP 格式不受支持') from exc
    with archive:
        entries = archive.infolist()
        if (len(entries) != len(_REPORT_FILES) + 1
                or {item.filename for item in entries} != {'manifest.json', *_REPORT_FILES}):
            raise ValueError('CI 验证证据成员不符合白名单')
        if sum(item.file_size for item in entries) > _MAX_BYTES or any(
            item.is_dir() or item.compress_type != zipfile.ZIP_DEFLATED for item in entries
        ):
            raise ValueError('CI 验证解压体积或成员非法')
        manifest = _json(_read_zip_member(archive, 'manifest.json'))
        if any(manifest.get(key) != value for key, value in {
            'schema': 'ciEvidenceCheckpoint/v1', 'commit': commit, 'run_id': run_id,
            'attempt': attempt, 'config_sha256': _config_digest(),
        }.items()):
            raise ValueError('CI 验证证据来源或配置身份不匹配')
        expected = manifest.get('files')
        if not isinstance(expected, dict) or set(expected) != set(_REPORT_FILES):
            raise ValueError('CI 验证文件摘要清单不完整')
        files = {name: _read_zip_member(archive, name) for name in _REPORT_FILES}
        for name, data in files.items():
            if expected[name] != {'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()}:
                raise ValueError(f'CI 验证文件摘要不匹配：{name}')
        return files


def _project_complete(files: dict[str, bytes], commit: str, run_id: str, attempt: str) -> None:
    """同一来源必须具备成功进程回执、完整阶段、真实终态和分支覆盖率。"""
    receipt = _json(files['repository-admission.json'])
    expected_receipt = {
        'schema': 'repositoryAdmission/v1', 'commit': commit, 'run_id': run_id,
        'run_attempt': attempt, 'exit_code': 0,
    }
    if type(receipt.get('exit_code')) is not int or any(
        receipt.get(key) != value for key, value in expected_receipt.items()
    ):
        raise ValueError('最终证据缺少匹配的成功进程回执')
    _project_reports(files, commit)
    files['repository-admission.json'] = _encode(expected_receipt)
    files['python-coverage.json'] = _encode(project_coverage_report(files['python-coverage.json']))


def pack(
    evidence_root: Path, process_root: Path, output: Path, commit: str, run_id: str, attempt: str,
) -> None:
    """核验并打包完整报告输入，由独立报告任务生成最终制包结论。"""
    files = {name: _read((process_root if name == 'repository-admission.json' else evidence_root) / name)
             for name in _REPORT_FILES}
    _project_complete(files, commit, run_id, attempt)
    _pack(files=files, output=output, commit=commit, run_id=run_id, attempt=attempt)


def extract(archive_path: Path, output_dir: Path, commit: str, run_id: str, attempt: str) -> None:
    """完整核验后向新目录写入固定叶，供独立报告任务消费。"""
    files = _unpack(archive_path=archive_path, commit=commit, run_id=run_id, attempt=attempt)
    _project_complete(files, commit, run_id, attempt)
    output_dir.mkdir(mode=0o700)
    for name, data in files.items():
        (output_dir / name).write_bytes(data)


def main() -> int:
    """解析显式操作与运行身份；失败时返回非零，不发布不完整证据。"""
    parser = argparse.ArgumentParser(description=__doc__)
    operations = parser.add_subparsers(dest='operation', required=True)
    for operation, paths in (
        ('pack', ('evidence-root', 'process-root', 'output')),
        ('extract', ('archive-path', 'output-dir')),
    ):
        command = operations.add_parser(operation)
        for name in paths:
            command.add_argument(f'--{name}', type=Path, required=True)
        for name in ('commit', 'run-id', 'attempt'):
            command.add_argument(f'--{name}', required=True)
    args = parser.parse_args()
    try:
        if args.operation == 'pack':
            pack(args.evidence_root, args.process_root, args.output, args.commit, args.run_id, args.attempt)
        else:
            extract(args.archive_path, args.output_dir, args.commit, args.run_id, args.attempt)
    except (OSError, ValueError, CoverageGateError, zipfile.BadZipFile) as exc:
        if isinstance(exc, FileExistsError):
            category = 'output_exists'
        elif isinstance(exc, OSError):
            category = 'io_failed'
        else:
            category = 'evidence_rejected'
        print(f'[失败] CI 验证证据：操作={args.operation}；类别={category}')
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
