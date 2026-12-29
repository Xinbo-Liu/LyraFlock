"""验证前端准出的报告路径、npm 环境与跨进程锁所有权。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from scripts.common.repository_layout import REPOSITORY_ROOT
from tests.unit.runtime.validation_process_test_support import (
    VALIDATION_ENVIRONMENT_HELPER,
    VALIDATION_EVIDENCE_HELPER,
    pwsh_executable,
    run_pwsh,
)

_NPM_VALIDATION_HELPER = REPOSITORY_ROOT / "scripts/common/npm_validation.ps1"


def test_frontend_evidence_parameter_owns_every_report_path(tmp_path: Path) -> None:
    """前端从指定根产生并核验 JUnit，使用 PATH 首个解释器，并遵守资产环境的字节码设置。"""

    evidence_root = tmp_path / "frontend-evidence"
    evidence_root.mkdir()
    source_root = tmp_path / "python-source"
    source_root.mkdir()
    (source_root / "sample_module.py").write_text(
        "import sys\nassert 'pytest_cov' not in sys.modules\nVALUE = 1\n", encoding="utf-8"
    )
    sample_report = source_root / "vitest-junit.xml"
    sample_report.write_text(
        '<testsuites><testsuite name="web"><testcase classname="suite" name="sample"/></testsuite></testsuites>',
        encoding="utf-8",
    )
    second_python = source_root / ("python.exe" if os.name == "nt" else "python")
    second_python.touch()
    second_python.chmod(0o755)
    environment = os.environ.copy()
    environment.update(
        {
            "LYRAFLOCK_TEST_VALIDATION_EVIDENCE": str(VALIDATION_EVIDENCE_HELPER),
            "PATH": os.pathsep.join((str(Path(sys.executable).parent), str(source_root), os.environ["PATH"])),
            "LYRAFLOCK_TEST_EVIDENCE_ROOT": str(evidence_root),
            "LYRAFLOCK_TEST_PYTHON_SOURCE": str(source_root),
            "LYRAFLOCK_AGENT_TEST__EVIDENCE_ROOT": str(REPOSITORY_ROOT),
            "LYRAFLOCK_AGENT_TEST__VITEST_JUNIT_OUTPUT": str(REPOSITORY_ROOT / "stale.xml"),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    wrapper = r"""
$ErrorActionPreference = 'Stop'
. $env:LYRAFLOCK_TEST_VALIDATION_EVIDENCE
$previousRoot = $env:LYRAFLOCK_AGENT_TEST__EVIDENCE_ROOT
try { Initialize-FrontendEvidenceEnvironment -Root $env:LYRAFLOCK_TEST_PYTHON_SOURCE; exit 81 } catch {
  if ($env:LYRAFLOCK_AGENT_TEST__EVIDENCE_ROOT -cne $previousRoot) { exit 82 }
}
Initialize-FrontendEvidenceEnvironment -Root $env:LYRAFLOCK_TEST_EVIDENCE_ROOT
$env:PYTHONPATH = $env:LYRAFLOCK_TEST_PYTHON_SOURCE
& python -c 'import sample_module'
if ($LASTEXITCODE -ne 0) { exit 83 }
$report = $env:LYRAFLOCK_AGENT_TEST__VITEST_JUNIT_OUTPUT
[IO.File]::Copy((Join-Path $env:LYRAFLOCK_TEST_PYTHON_SOURCE 'vitest-junit.xml'), $report)
$command = @(Get-FrontendJunitValidationCommand -RepositoryRoot (Get-Location).Path -ReportPath $report)
$arguments = $command[1..($command.Count - 1)]
& $command[0] @arguments
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
[Console]::WriteLine((ConvertTo-Json -Compress -InputObject @{
  python = $command[0]
  flags = $command[1..4]
  root = $env:LYRAFLOCK_AGENT_TEST__EVIDENCE_ROOT
  vitestJunit = $env:LYRAFLOCK_AGENT_TEST__VITEST_JUNIT_OUTPUT
  pythonBytecode = $env:PYTHONPYCACHEPREFIX
}))
"""

    completed = run_pwsh(wrapper, cwd=REPOSITORY_ROOT, env=environment)

    assert completed.returncode == 0, completed.stderr
    result = json.loads(completed.stdout)
    assert result == {
        "python": sys.executable, "flags": ["-I", "-S", "-B", "-c"],
        "root": str(evidence_root),
        "vitestJunit": str(evidence_root / "vitest-junit.xml"),
        "pythonBytecode": str(evidence_root / "python-bytecode"),
    }
    assert not (source_root / "__pycache__").exists()
    assert not (evidence_root / "python-bytecode").exists()


def test_frontend_junit_path_requires_unoccupied_fixed_evidence_leaf(tmp_path: Path) -> None:
    """Node 解析器拒绝脱离证据根、已有报告及链接，同时保留无环境变量的手工模式。"""
    node = shutil.which("node")
    if node is None:
        pytest.skip("当前环境没有 Node.js")
    script = r"""
import assert from 'node:assert/strict';
import { mkdirSync, writeFileSync, symlinkSync } from 'node:fs';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';
const { resolveFrontendValidationPaths: resolvePaths } = await import(pathToFileURL(process.argv[1]));
const root = process.argv[2];
const env = (base, output) => ({
  LYRAFLOCK_AGENT_TEST__EVIDENCE_ROOT: base, LYRAFLOCK_AGENT_TEST__VITEST_JUNIT_OUTPUT: output
});
const resolve = (environment) => resolvePaths('business-workbench', 'test', environment);
assert.equal(resolve({}), undefined);
assert.throws(() => resolve(env('', join(root, 'vitest-junit.xml'))));
assert.throws(() => resolve(env(root, join(root, '..', 'outside.xml'))));
assert.throws(() => resolve(env(root, 'vitest-junit.xml')));
assert.equal(resolve(env(root, join(root, 'vitest-junit.xml'))).junitPath, join(root, 'vitest-junit.xml'));
const occupied = join(root, 'occupied');
mkdirSync(occupied);
writeFileSync(join(occupied, 'vitest-junit.xml'), 'old');
assert.throws(() => resolve(env(occupied, join(occupied, 'vitest-junit.xml'))));
const linked = join(root, 'linked');
mkdirSync(linked);
try {
  symlinkSync(join(root, 'missing'), join(linked, 'vitest-junit.xml'));
  assert.throws(() => resolve(env(linked, join(linked, 'vitest-junit.xml'))));
} catch (error) {
  if (!['EPERM', 'EACCES'].includes(error.code)) throw error;
}
"""
    completed = subprocess.run(
        (node, "--input-type=module", "-e", script,
         str(REPOSITORY_ROOT / "scripts/common/frontend-validation-paths.mjs"), str(tmp_path.resolve())),
        cwd=REPOSITORY_ROOT, capture_output=True, text=True, encoding="utf-8", check=False, timeout=10,
    )
    assert completed.returncode == 0, completed.stderr


def test_frontend_helper_default_denies_unknown_npm_execution_overrides(tmp_path: Path) -> None:
    """未来执行开关默认清除，固定安装策略覆盖外部值，registry 供应配置保持可用。"""

    environment = os.environ.copy()
    environment.update(
        {
            "LYRAFLOCK_TEST_NPM_HELPER": str(_NPM_VALIDATION_HELPER),
            "LYRAFLOCK_TEST_NPM_CONFIG_ROOT": str(tmp_path),
            "NPM_CONFIG_INSTALL_STRATEGY": "nested",
            "NPM_CONFIG_PACKAGE_LOCK_ONLY": "true",
            "NPM_CONFIG_FUTURE_EXECUTION_OVERRIDE": "enabled",
            "NPM_CONFIG_REGISTRY": "https://registry.example.invalid/",
        }
    )
    wrapper = r"""
$ErrorActionPreference = 'Stop'
. $env:LYRAFLOCK_TEST_NPM_HELPER
$context = New-NpmValidationContext -ConfigurationRoot $env:LYRAFLOCK_TEST_NPM_CONFIG_ROOT
[Console]::WriteLine((ConvertTo-Json -Compress -InputObject @{
  packageLockOnly = $env:NPM_CONFIG_PACKAGE_LOCK_ONLY
  installStrategy = $env:NPM_CONFIG_INSTALL_STRATEGY
  future = $env:NPM_CONFIG_FUTURE_EXECUTION_OVERRIDE
  registry = $env:NPM_CONFIG_REGISTRY
  command = @($context.CommandConfiguration)
}))
"""

    completed = run_pwsh(wrapper, cwd=REPOSITORY_ROOT, env=environment)

    assert completed.returncode == 0, completed.stderr
    result = json.loads(completed.stdout)
    assert result["packageLockOnly"] == "false"
    assert result["installStrategy"] == "hoisted"
    assert result["future"] is None
    assert result["registry"] == "https://registry.example.invalid/"
    assert "--install-strategy=hoisted" in result["command"]
    assert "--package-lock-only=false" in result["command"]


def test_npm_cache_selection_uses_only_current_project_and_rejects_ambiguous_maps(tmp_path: Path) -> None:
    """缓存逐调用按前缀或实际 cwd 选择；不补建另一前端，也不接受重复或缺失绑定。"""

    project = tmp_path / "project one"
    other = tmp_path / "project two"
    project.mkdir()
    other.mkdir()
    cache = tmp_path / "cache one"
    other_cache = tmp_path / "cache two"
    environment = os.environ.copy()
    environment.update(
        {
            "LYRAFLOCK_TEST_NPM_HELPER": str(_NPM_VALIDATION_HELPER),
            "LYRAFLOCK_TEST_PROJECT": str(project),
            "LYRAFLOCK_TEST_OTHER_PROJECT": str(other),
            "LYRAFLOCK_TEST_CACHE_MAP": json.dumps({str(project): str(cache), str(other): str(other_cache)}),
            "LYRAFLOCK_TEST_DUPLICATE_MAP": "{"
            + ",".join(f"{json.dumps(str(project))}:{json.dumps(str(item))}" for item in (cache, other_cache))
            + "}",
            "LYRAFLOCK_TEST_RELATIVE_MAP": json.dumps({str(project): "relative-cache"}),
            "LYRAFLOCK_TEST_MISSING_MAP": json.dumps({str(other): str(other_cache)}),
        }
    )
    wrapper = r"""
$ErrorActionPreference = 'Stop'
. $env:LYRAFLOCK_TEST_NPM_HELPER
$context = [pscustomobject]@{ CommandConfiguration = @('--offline=true') }
$env:LYRAFLOCK_ASSET_NPM_CACHES = $env:LYRAFLOCK_TEST_CACHE_MAP
$first = @(Get-NpmValidationCommand -NpmPath 'npm' -Context $context -Arguments @('ci'))
$second = @(Get-NpmValidationCommand -NpmPath 'npm' -Context $context -Arguments @(
  '--prefix', $env:LYRAFLOCK_TEST_OTHER_PROJECT, 'ci'
))
$equalPrefix = @(Get-NpmValidationCommand -NpmPath 'npm' -Context $context -Arguments @(
  "--prefix=$env:LYRAFLOCK_TEST_OTHER_PROJECT", 'ci'
))
$rejected = 0
$invalidMaps = @($env:LYRAFLOCK_TEST_DUPLICATE_MAP, $env:LYRAFLOCK_TEST_RELATIVE_MAP, $env:LYRAFLOCK_TEST_MISSING_MAP)
foreach ($bad in $invalidMaps) {
  $env:LYRAFLOCK_ASSET_NPM_CACHES = $bad
  try { Get-NpmValidationCommand -NpmPath 'npm' -Context $context -Arguments @('ci') | Out-Null }
  catch { $rejected++ }
}
$env:LYRAFLOCK_ASSET_NPM_CACHES = $env:LYRAFLOCK_TEST_CACHE_MAP
foreach ($badArguments in @(
  ,@('--cache=external', 'ci')
  ,@('--prefix', $env:LYRAFLOCK_TEST_PROJECT, '--prefix', $env:LYRAFLOCK_TEST_OTHER_PROJECT, 'ci')
)) {
  try { Get-NpmValidationCommand -NpmPath 'npm' -Context $context -Arguments $badArguments | Out-Null }
  catch { $rejected++ }
}
[Console]::WriteLine((ConvertTo-Json -Compress -Depth 4 -InputObject @{
  first = $first; second = $second; equalPrefix = $equalPrefix; rejected = $rejected
}))
"""
    completed = run_pwsh(wrapper, cwd=project, env=environment)
    assert completed.returncode == 0, completed.stderr
    result = json.loads(completed.stdout)
    assert result["first"] == ["npm", "--offline=true", "--cache", str(cache), "ci"]
    assert result["second"][2:4] == ["--cache", str(other_cache)]
    assert result["equalPrefix"][2:4] == ["--cache", str(other_cache)]
    assert result["rejected"] == 5
    assert not cache.exists() and not other_cache.exists()


def test_frontend_validation_mutex_rejects_a_second_process_without_waiting(tmp_path: Path) -> None:
    """两轮完整准出不能并发删除或重建任一前端依赖树，第二轮必须立即失败。"""

    workbench_root = tmp_path / "business_workbench"
    workbench_root.mkdir()
    ready_path = tmp_path / "holder-ready"
    release_path = tmp_path / "holder-release"
    environment = os.environ.copy()
    environment.update(
        {
            "LYRAFLOCK_TEST_FRONTEND_HELPER": str(_NPM_VALIDATION_HELPER),
            "LYRAFLOCK_TEST_WORKBENCH_ROOT": str(workbench_root),
            "LYRAFLOCK_TEST_READY": str(ready_path),
            "LYRAFLOCK_TEST_RELEASE": str(release_path),
        }
    )
    wrapper = r"""
$ErrorActionPreference = 'Stop'
. $env:LYRAFLOCK_TEST_FRONTEND_HELPER
$RepositoryRoot = $env:LYRAFLOCK_TEST_WORKBENCH_ROOT
$lease = Enter-FrontendValidationMutex -RepositoryRoot $RepositoryRoot
try {
  if ($env:LYRAFLOCK_TEST_HOLD -eq '1') {
    [System.IO.File]::WriteAllText($env:LYRAFLOCK_TEST_READY, 'ready')
    for ($attempt = 0; $attempt -lt 200; $attempt++) {
      if ([System.IO.File]::Exists($env:LYRAFLOCK_TEST_RELEASE)) { break }
      Start-Sleep -Milliseconds 25
    }
  }
} finally {
  Exit-FrontendValidationMutex -Lease $lease
}
"""
    holder_environment = environment | {"LYRAFLOCK_TEST_HOLD": "1"}
    contender_environment = environment | {"LYRAFLOCK_TEST_HOLD": "0"}
    holder = subprocess.Popen(
        (pwsh_executable(), "-NoProfile", "-Command", wrapper),
        cwd=tmp_path,
        env=holder_environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        deadline = time.monotonic() + 5
        while not ready_path.exists() and time.monotonic() < deadline:
            time.sleep(0.025)
        assert ready_path.exists(), holder.communicate(timeout=1)

        started = time.monotonic()
        contender = run_pwsh(wrapper, cwd=tmp_path, env=contender_environment, timeout=5)
        elapsed = time.monotonic() - started

        assert contender.returncode != 0
        assert "另一轮完整准出正在使用同一前端" in contender.stderr
        assert elapsed < 3
    finally:
        release_path.write_text("release", encoding="utf-8")
        stdout, stderr = holder.communicate(timeout=5)
        assert holder.returncode == 0, (stdout, stderr)


def test_frontend_validation_crash_lease_blocks_successor(tmp_path: Path) -> None:
    """强杀真正的 lease owner 后，新 mutex 也不能绕过尚未核实的旧命令子树。"""

    repository_identity = tmp_path / "repository identity"
    repository_identity.mkdir()
    ready_path = tmp_path / "lease-ready"
    release_path = tmp_path / "unused-release"
    environment = os.environ.copy()
    environment.update(
        {
            "LYRAFLOCK_TEST_FRONTEND_HELPER": str(_NPM_VALIDATION_HELPER),
            "LYRAFLOCK_TEST_REPOSITORY_IDENTITY": str(repository_identity),
            "LYRAFLOCK_TEST_READY": str(ready_path),
            "LYRAFLOCK_TEST_RELEASE": str(release_path),
        }
    )
    holder_wrapper = r"""
$ErrorActionPreference = 'Stop'
. $env:LYRAFLOCK_TEST_FRONTEND_HELPER
$RepositoryRoot = $env:LYRAFLOCK_TEST_REPOSITORY_IDENTITY
$lease = Enter-FrontendValidationMutex -RepositoryRoot $RepositoryRoot
[System.IO.File]::WriteAllText($env:LYRAFLOCK_TEST_READY, $lease.LeasePath)
while (-not [System.IO.File]::Exists($env:LYRAFLOCK_TEST_RELEASE)) {
  Start-Sleep -Milliseconds 25
}
Exit-FrontendValidationMutex -Lease $lease
"""
    contender_wrapper = r"""
$ErrorActionPreference = 'Stop'
. $env:LYRAFLOCK_TEST_FRONTEND_HELPER
$RepositoryRoot = $env:LYRAFLOCK_TEST_REPOSITORY_IDENTITY
try {
  $lease = Enter-FrontendValidationMutex -RepositoryRoot $RepositoryRoot
  Exit-FrontendValidationMutex -Lease $lease
  [Console]::WriteLine('ACQUIRED')
} catch {
  [Console]::WriteLine("BLOCKED=$($_.Exception.Message)")
  exit 7
}
"""

    holder = subprocess.Popen(
        (pwsh_executable(), "-NoProfile", "-Command", holder_wrapper),
        cwd=tmp_path,
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    lease_path: Path | None = None
    try:
        deadline = time.monotonic() + 5
        while not ready_path.exists() and time.monotonic() < deadline:
            time.sleep(0.025)
        if not ready_path.exists():
            stdout, stderr = holder.communicate(timeout=5)
            raise AssertionError((holder.returncode, stdout, stderr))
        lease_path = Path(ready_path.read_text(encoding="utf-8"))
        holder.kill()
        holder.communicate(timeout=5)

        blocked = run_pwsh(contender_wrapper, cwd=tmp_path, env=environment)
        assert blocked.returncode == 7, blocked.stderr
        assert "上一轮异常退出留下的前端验证 lease" in blocked.stdout

        resolved_lease = lease_path.resolve(strict=True)
        assert resolved_lease.parent == Path(tempfile.gettempdir()).resolve()
        assert resolved_lease.name.startswith("lyraflock-frontend-validation-")
        assert resolved_lease.suffix == ".lease"
        assert not resolved_lease.is_symlink()
        resolved_lease.unlink()
        lease_path = None

        recovered = run_pwsh(contender_wrapper, cwd=tmp_path, env=environment)
        assert recovered.returncode == 0, recovered.stderr
        assert recovered.stdout.strip() == "ACQUIRED"
    finally:
        if holder.poll() is None:
            holder.kill()
            holder.communicate(timeout=5)
        if lease_path is not None and lease_path.exists() and not lease_path.is_symlink():
            resolved_lease = lease_path.resolve(strict=True)
            if (
                resolved_lease.parent == Path(tempfile.gettempdir()).resolve()
                and resolved_lease.name.startswith("lyraflock-frontend-validation-")
                and resolved_lease.suffix == ".lease"
            ):
                resolved_lease.unlink()


def test_independent_helper_keeps_mutex_after_calling_parent_is_killed(tmp_path: Path) -> None:
    """父准出进程崩溃后，独立 helper 必须继续持锁直到自己的同步工作结束。"""

    workbench_root = tmp_path / "business workbench"
    workbench_root.mkdir()
    ready_path = tmp_path / "worker-ready"
    release_path = tmp_path / "worker-release"
    finished_path = tmp_path / "worker-finished"
    worker_path = tmp_path / "lock worker.ps1"
    worker_path.write_text(
        r"""
$ErrorActionPreference = 'Stop'
. $env:LYRAFLOCK_TEST_FRONTEND_HELPER
$RepositoryRoot = $env:LYRAFLOCK_TEST_WORKBENCH_ROOT
$lease = Enter-FrontendValidationMutex -RepositoryRoot $RepositoryRoot
try {
  [System.IO.File]::WriteAllText($env:LYRAFLOCK_TEST_READY, [string]$PID)
  $deadline = [System.DateTime]::UtcNow.AddSeconds(8)
  while (
    -not [System.IO.File]::Exists($env:LYRAFLOCK_TEST_RELEASE) -and
    [System.DateTime]::UtcNow -lt $deadline
  ) {
    Start-Sleep -Milliseconds 25
  }
} finally {
  Exit-FrontendValidationMutex -Lease $lease
  [System.IO.File]::WriteAllText($env:LYRAFLOCK_TEST_FINISHED, 'finished')
}
""",
        encoding="utf-8",
    )
    parent_wrapper = r"""
$ErrorActionPreference = 'Stop'
. $env:LYRAFLOCK_TEST_VALIDATION_EVIDENCE
. $env:LYRAFLOCK_TEST_VALIDATION_ENVIRONMENT
$exitCode = Invoke-SynchronousValidationHelperProcess `
  -ExecutablePath ((Get-Process -Id $PID).Path) `
  -HelperPath $env:LYRAFLOCK_TEST_WORKER `
  -WorkingDirectory $env:LYRAFLOCK_TEST_WORKBENCH_ROOT `
  -Arguments @()
exit $exitCode
"""
    contender_wrapper = r"""
$ErrorActionPreference = 'Stop'
. $env:LYRAFLOCK_TEST_FRONTEND_HELPER
$RepositoryRoot = $env:LYRAFLOCK_TEST_WORKBENCH_ROOT
$lease = Enter-FrontendValidationMutex -RepositoryRoot $RepositoryRoot
Exit-FrontendValidationMutex -Lease $lease
"""
    environment = os.environ.copy()
    environment.update(
        {
            "LYRAFLOCK_TEST_VALIDATION_ENVIRONMENT": str(VALIDATION_ENVIRONMENT_HELPER),
            "LYRAFLOCK_TEST_VALIDATION_EVIDENCE": str(VALIDATION_EVIDENCE_HELPER),
            "LYRAFLOCK_TEST_FRONTEND_HELPER": str(_NPM_VALIDATION_HELPER),
            "LYRAFLOCK_TEST_WORKBENCH_ROOT": str(workbench_root),
            "LYRAFLOCK_TEST_WORKER": str(worker_path),
            "LYRAFLOCK_TEST_READY": str(ready_path),
            "LYRAFLOCK_TEST_RELEASE": str(release_path),
            "LYRAFLOCK_TEST_FINISHED": str(finished_path),
        }
    )
    parent = subprocess.Popen(
        (pwsh_executable(), "-NoProfile", "-Command", parent_wrapper),
        cwd=tmp_path,
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    worker_started = False
    try:
        deadline = time.monotonic() + 5
        while not ready_path.exists() and time.monotonic() < deadline:
            time.sleep(0.025)
        if not ready_path.exists():
            stdout, stderr = parent.communicate(timeout=5)
            raise AssertionError((parent.returncode, stdout, stderr))
        worker_started = True
        assert int(ready_path.read_text(encoding="utf-8")) > 0

        parent.kill()
        parent.wait(timeout=5)
        contender = run_pwsh(contender_wrapper, cwd=tmp_path, env=environment, timeout=5)
        assert contender.returncode != 0
        assert "另一轮完整准出正在使用同一前端" in contender.stderr

        release_path.write_text("release", encoding="utf-8")
        deadline = time.monotonic() + 5
        while not finished_path.exists() and time.monotonic() < deadline:
            time.sleep(0.025)
        assert finished_path.exists()
        successor = run_pwsh(contender_wrapper, cwd=tmp_path, env=environment, timeout=5)
        assert successor.returncode == 0, successor.stderr
    finally:
        release_path.write_text("release", encoding="utf-8")
        if parent.poll() is None:
            parent.kill()
        parent.communicate(timeout=5)
        if worker_started:
            deadline = time.monotonic() + 10
            while not finished_path.exists() and time.monotonic() < deadline:
                time.sleep(0.025)
            assert finished_path.exists()
