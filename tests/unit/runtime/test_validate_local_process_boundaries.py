"""验证本地准出脚本的源码摘要、后端准备、证据目录与进程状态恢复。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from functools import partial
from pathlib import Path

import pytest
import yaml

from scripts.common.python_layout import repository_python_import_paths
from scripts.common.repository_layout import REPOSITORY_ROOT
from tests.unit.runtime.validation_process_test_support import (
    VALIDATION_ENVIRONMENT_HELPER,
    VALIDATION_EVIDENCE_HELPER,
    pwsh_executable,
    run_pwsh,
)

_VALIDATE_LOCAL = REPOSITORY_ROOT / "scripts/validate_local.ps1"
_BACKEND_DEPENDENCIES_HELPER = REPOSITORY_ROOT / "scripts/common/backend_dependencies.ps1"
_MODIFIED_ENVIRONMENT_NAMES = (
    "PYTHONIOENCODING",
    "PYTHONUTF8",
    "PYTHONNOUSERSITE",
    "PYTHONSAFEPATH",
    "PYTHONPYCACHEPREFIX",
    "LYRAFLOCK_AGENT_TEST__EVIDENCE_ROOT",
    "PYTEST_ADDOPTS",
    "PYTEST_PLUGINS",
    "PYTEST_DEBUG",
    "PYTEST_DEBUG_FILE",
    "NODE_OPTIONS",
    "NODE_PATH",
    "NODE_ENV",
    "NPM_CONFIG_SCRIPT_SHELL",
    "NPM_CONFIG_NODE_OPTIONS",
    "VITEST_MAX_WORKERS",
    "VITEST_MODULE_DIRECTORIES",
    "VITEST_DEBUG_DUMP",
    "UPDATE_SNAPSHOT",
    "VITE_USER_NODE_ENV",
    "MYPYPATH",
    "PYTHONHOME",
    "PYTHONOPTIMIZE",
    "COVERAGE_RCFILE",
    "COVERAGE_PROCESS_START",
    "COVERAGE_PROCESS_CONFIG",
    "VIRTUAL_ENV",
    "UV_PROJECT",
    "UV_NO_SYNC",
    "UV_ISOLATED",
    "UV_FUTURE_EXECUTION_OVERRIDE",
    "COVERAGE_FILE",
    "LYRAFLOCK_AGENT_TEST__VITEST_JUNIT_OUTPUT",
    "MYPY_CACHE_DIR",
    "PYTHONPATH",
)


def _base_python() -> str:
    """读取当前 CPython 实际的基础解释器路径，测试不以虚拟环境入口冒充原生资产。"""
    executable = getattr(sys, "_base_executable", None)
    assert isinstance(executable, str)
    return executable


def _without_environment_names(environment: dict[str, str], names: tuple[str, ...]) -> dict[str, str]:
    """按平台环境变量名语义删除测试需要控制的键。"""

    folded_names = {name.casefold() for name in names}
    return {name: value for name, value in environment.items() if name.casefold() not in folded_names}


def _source_git(repository: Path, environment: dict[str, str], *arguments: str) -> str:
    """在样本仓库中运行 Git，提交身份与 hook 目录由夹具提供。"""
    return subprocess.run(
        ("git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
         "-c", "commit.gpgsign=false", "-c", f"core.hooksPath={Path(environment['HOME']) / 'no-hooks'}", *arguments),
        cwd=repository, env=environment, capture_output=True, text=True, encoding="utf-8", check=True, timeout=10,
    ).stdout.strip()


@pytest.fixture(scope="module")
def validation_source_seed(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, str, dict[str, str]]:
    """创建一次有提交和引导源码的 Git 样本，每个状态场景使用独立的工作树和索引副本。"""
    git_home = tmp_path_factory.mktemp("validation-git")
    repository = git_home / "seed"
    repository.mkdir()
    environment = {name: value for name, value in os.environ.items() if not name.upper().startswith("GIT_")}
    environment.update(HOME=str(git_home), XDG_CONFIG_HOME=str(git_home))
    git = partial(_source_git, repository, environment)
    git("init", "-q", "--template=", "--object-format=sha1")
    (repository / "source.txt").write_text("initial\n", encoding="utf-8")
    git("add", "source.txt")
    git("commit", "-qm", "initial")
    for relative in (
        "scripts/__init__.py", "scripts/common/__init__.py", "scripts/common/file_identity.py",
        "scripts/common/stable_file_input.py", "scripts/common/install_source_identity.py",
        "scripts/common/source_archive.py",
    ):
        target = repository / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPOSITORY_ROOT / relative, target)
    return repository, git("rev-parse", "HEAD"), environment


@pytest.mark.parametrize("change", (
    "none", "staged_reverted", "dirty_after", "dirty_rewrite", "commit", "hidden_rewrite",
))
def test_validation_summary_binds_initial_source_and_rejects_mid_run_changes(
    tmp_path: Path, change: str, validation_source_seed: tuple[Path, str, dict[str, str]],
) -> None:
    """真实临时 Git 的中途修改或提交不能被结束时的干净状态覆盖，初始脏树也如实标记。"""
    seed, initial_commit, git_environment = validation_source_seed
    repository = tmp_path / "repository"
    shutil.copytree(seed, repository)
    git = partial(_source_git, repository, git_environment)
    if change == "hidden_rewrite":
        git("update-index", "--assume-unchanged", "source.txt")
        index_before = (repository / ".git/index").read_bytes()
    if change in {"staged_reverted", "dirty_rewrite", "hidden_rewrite"}:
        (repository / "source.txt").write_text("before\n", encoding="utf-8")
    if change == "staged_reverted":
        git("add", "source.txt")
        (repository / "source.txt").write_text("initial\n", encoding="utf-8")
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    wrapper = r"""
$ErrorActionPreference = 'Stop'
. $env:LYRAFLOCK_TEST_ENVIRONMENT_HELPER
. $env:LYRAFLOCK_TEST_SUMMARY_HELPER
$PythonBootstrapCommand = [pscustomobject]@{ Path = $env:LYRAFLOCK_TEST_PYTHON }
$RepoRoot = $env:LYRAFLOCK_TEST_REPOSITORY_ROOT
$ValidationRoot = $env:LYRAFLOCK_TEST_EVIDENCE_ROOT
$ValidationSummaryJson = Join-Path $ValidationRoot 'validation-summary.json'
$utf8NoBom = [System.Text.UTF8Encoding]::new($false)
$ToolchainVersions = @{}; $TestCoverageMode = 'none'; $TestResourceProfile = 'portable'
$script:ValidationStarted = [System.Diagnostics.Stopwatch]::StartNew()
$script:ValidationExitCode = 0
$script:ValidationGateResults = [System.Collections.Generic.List[object]]::new()
$script:ValidationStageResults = [System.Collections.Generic.List[object]]::new()
$change = $env:LYRAFLOCK_TEST_SOURCE_CHANGE
# 在同一干净检出的两次采样中分别验证同名 PowerShell 函数和别名。
if ($change -eq 'none') { function git { 'fake-git' } }
$script:ValidationSourceIdentity = Get-ValidationSourceIdentity
if ($change -eq 'none') {
  Set-Alias -Name git -Value Get-Location
  Add-ValidationStageResult -Label '合成准备阶段' -Status 'passed' -DurationMilliseconds 17
}
if ($change -in @('dirty_after', 'dirty_rewrite', 'commit', 'hidden_rewrite')) {
  [System.IO.File]::WriteAllText((Join-Path $RepoRoot 'source.txt'), "after`n", $utf8NoBom)
}
if ($change -eq 'commit') {
  & git -C $RepoRoot add source.txt
  if ($LASTEXITCODE) { throw '暂存失败。' }
  & git -C $RepoRoot -c user.name=Fixture -c user.email=fixture@example.invalid -c commit.gpgsign=false `
    -c "core.hooksPath=$env:LYRAFLOCK_TEST_HOOK_ROOT" commit -qm after
  if ($LASTEXITCODE) { throw '临时提交失败。' }
}
Write-ValidationSummary
exit $script:ValidationExitCode
"""
    environment = git_environment | {
        "LYRAFLOCK_TEST_SUMMARY_HELPER": str(REPOSITORY_ROOT / "scripts/common/validation_summary.ps1"),
        "LYRAFLOCK_TEST_REPOSITORY_ROOT": str(repository),
        "LYRAFLOCK_TEST_EVIDENCE_ROOT": str(evidence),
        "LYRAFLOCK_TEST_SOURCE_CHANGE": change,
        "LYRAFLOCK_TEST_HOOK_ROOT": str(tmp_path / "no-hooks"),
        "LYRAFLOCK_TEST_ENVIRONMENT_HELPER": str(VALIDATION_ENVIRONMENT_HELPER),
        "LYRAFLOCK_TEST_PYTHON": sys.executable,
    }
    if change == "dirty_after":
        # 即使调用环境指向另一真实检出，结束采样也必须识别本工作树的变动。
        foreign = tmp_path / "foreign"
        git("clone", "-q", "--template=", "--", str(repository), str(foreign))
        (foreign / "source.txt").write_text("foreign\n", encoding="utf-8")
        git("-C", str(foreign), "add", "source.txt")
        git("-C", str(foreign), "commit", "-qm", "foreign")
        environment.update(GIT_DIR=str(foreign / ".git"), GIT_WORK_TREE=str(foreign))
    result = run_pwsh(wrapper, cwd=repository, env=environment)
    changed = change in {"dirty_after", "dirty_rewrite", "commit", "hidden_rewrite"}
    assert result.returncode == int(changed), result.stdout + result.stderr
    summary = json.loads((evidence / "validation-summary.json").read_text(encoding="utf-8"))
    assert summary["source"] == {
        "commit": initial_commit,
        "tracked_worktree_clean": change not in {"staged_reverted", "dirty_rewrite", "hidden_rewrite"},
        "end_matches_start": not changed,
    }
    assert summary["exit_code"] == summary["failed"] == int(changed)
    if change == "none":
        assert summary["schema"] == "repositoryValidationSummary/v3"
        assert summary["execution"]["coverage_mode"] == "none"
        assert summary["preparation_stages"] == [{"label": "合成准备阶段", "status": "passed", "duration_ms": 17}]
    assert isinstance(summary["total_duration_ms"], int)
    assert summary["total_duration_ms"] >= 0
    if change == "commit":
        assert git("rev-parse", "HEAD") != initial_commit
    if change == "hidden_rewrite":
        assert (repository / ".git/index").read_bytes() == index_before
        assert git("ls-files", "-v", "source.txt").startswith("h ")


@pytest.mark.parametrize("exit_code", (0, 17), ids=("success", "failed"))
@pytest.mark.parametrize("record_failure", (False, True), ids=("receipt", "receipt-unwritable"))
def test_ci_admission_retains_process_output_and_original_failure(
    tmp_path: Path, exit_code: int, record_failure: bool,
) -> None:
    """子进程输出进入准出日志，写回执失败不能覆盖已有的非零退出码。"""
    workflow = yaml.safe_load((REPOSITORY_ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["validate"]["steps"]
    wrapper = next(step["run"] for step in steps if step["name"] == "Run repository admission")
    scripts = tmp_path / "scripts"
    assets = scripts / "assets"
    assets.mkdir(parents=True)
    (scripts / "__init__.py").write_text("", encoding="utf-8")
    (assets / "__main__.py").write_text(
        "import json, os, pathlib, sys\n"
        "assert sys.flags.safe_path\n"
        "pathlib.Path('asset-arguments.json').write_text(json.dumps(sys.argv[1:]), encoding='utf-8')\n"
        "assert sys.argv[1] == 'exec'\n"
        "print('SYNTHETIC_GATE_STDOUT')\n"
        "print('SYNTHETIC_GATE_STDERR', file=sys.stderr)\n"
        "raise SystemExit(int(os.environ['LYRAFLOCK_TEST_ADMISSION_EXIT_CODE']))\n",
        encoding="utf-8",
    )
    observations = tmp_path / "process"
    observations.mkdir()
    receipt_path = observations / "repository-admission.json"
    if record_failure:
        receipt_path.mkdir()
    environment = {
        **os.environ,
        "PYTHONDONTWRITEBYTECODE": "1",
        # 与完整准出保持相同 safe-path；替身只能经显式导入根取得，不能依赖 cwd 隐式入栈。
        "PYTHONSAFEPATH": "1", "PYTHONPATH": str(tmp_path),
        "ADMISSION_PROCESS_ROOT": str(observations), "VALIDATION_ROOT": str(tmp_path / "admission"),
        "OFFLINE_ASSET_ROOT": str(tmp_path / "offline-assets"),
        "ASSET_BOOTSTRAP_PYTHON": _base_python(),
        "ASSET_MODULES": json.dumps(["backend/development"]),
        "TEST_COVERAGE_MODE": "none", "LYRAFLOCK_TEST_ADMISSION_EXIT_CODE": str(exit_code),
        "GITHUB_SHA": "a" * 40, "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "2",
    }
    completed = run_pwsh("$ErrorActionPreference = 'Stop'\n" + wrapper, cwd=tmp_path, env=environment)
    assert completed.returncode == (exit_code or int(record_failure)), completed.stderr
    if record_failure:
        assert receipt_path.is_dir() and not list(receipt_path.iterdir())
    else:
        assert json.loads(receipt_path.read_text(encoding="utf-8")) == {
            "schema": "repositoryAdmission/v1", "commit": "a" * 40,
            "run_id": "123", "run_attempt": "2", "exit_code": exit_code,
        }
    assert json.loads((tmp_path / "asset-arguments.json").read_text(encoding="utf-8")) == [
        "exec", "--asset-root", environment["OFFLINE_ASSET_ROOT"], "--module", "backend/development",
        "--", "pwsh", "-NoProfile", "-File", "./scripts/validate_local.ps1",
        "-EvidenceRoot", environment["VALIDATION_ROOT"],
        "-TestCoverageMode", environment["TEST_COVERAGE_MODE"], "-ProvisionCiPostgres",
    ]
    transcript = (observations / "repository-admission.log").read_text(encoding="utf-8-sig")
    assert "SYNTHETIC_GATE_STDOUT" in transcript and "SYNTHETIC_GATE_STDERR" in transcript


def test_path_boundary_uses_platform_case_semantics() -> None:
    """POSIX 大小写兄弟路径不能被 Windows 的忽略大小写规则误判为仓库后代。"""

    environment = os.environ.copy()
    environment["LYRAFLOCK_TEST_VALIDATION_EVIDENCE"] = str(VALIDATION_EVIDENCE_HELPER)
    wrapper = r"""
. $env:LYRAFLOCK_TEST_VALIDATION_EVIDENCE
$separator = [System.IO.Path]::DirectorySeparatorChar
$boundary = "${separator}work${separator}Repo"
$candidate = "${separator}work${separator}repo${separator}evidence"
if (Test-PathWithinBoundary -CandidatePath $candidate -BoundaryPath $boundary -CaseInsensitive $false) {
  exit 83
}
if (-not (Test-PathWithinBoundary -CandidatePath $candidate -BoundaryPath $boundary -CaseInsensitive $true)) {
  exit 84
}
[Console]::WriteLine('CASE_SEMANTICS_OK')
"""

    completed = run_pwsh(wrapper, cwd=REPOSITORY_ROOT, env=environment)

    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "CASE_SEMANTICS_OK"


def test_existing_evidence_directory_must_be_external_to_repository() -> None:
    """共享 helper 直接调用时也不能把前端配置或报告写进仓库。"""

    environment = os.environ.copy()
    environment.update(
        {
            "LYRAFLOCK_TEST_VALIDATION_EVIDENCE": str(VALIDATION_EVIDENCE_HELPER),
            "LYRAFLOCK_TEST_REPOSITORY_ROOT": str(REPOSITORY_ROOT),
        }
    )
    wrapper = r"""
. $env:LYRAFLOCK_TEST_VALIDATION_EVIDENCE
$rejected = $false
try {
  Assert-ExternalEvidenceDirectory `
    -EvidenceRoot $env:LYRAFLOCK_TEST_REPOSITORY_ROOT `
    -RepositoryRoot $env:LYRAFLOCK_TEST_REPOSITORY_ROOT | Out-Null
} catch {
  $rejected = $true
}
if (-not $rejected) { exit 82 }
[Console]::WriteLine('REJECTED')
"""

    completed = run_pwsh(wrapper, cwd=REPOSITORY_ROOT, env=environment)

    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "REJECTED"


@pytest.mark.platform_windows
def test_validate_local_restores_environment_and_console_encodings_on_early_failure() -> None:
    """证据路径预检失败也必须恢复调用前的完整进程环境与三种编码状态。"""

    environment = _without_environment_names(os.environ.copy(), _MODIFIED_ENVIRONMENT_NAMES)
    for index, name in enumerate(_MODIFIED_ENVIRONMENT_NAMES):
        if index % 2 == 0:
            environment[name] = f"preserved-{index}"
    environment["LYRAFLOCK_TEST_VALIDATE_LOCAL"] = str(_VALIDATE_LOCAL)
    environment["LYRAFLOCK_TEST_ENVIRONMENT_NAMES"] = json.dumps(_MODIFIED_ENVIRONMENT_NAMES)
    wrapper = r"""
$names = @((ConvertFrom-Json $env:LYRAFLOCK_TEST_ENVIRONMENT_NAMES))
$before = @{}
foreach ($name in $names) {
  $before[$name] = @(
    [System.Environment]::GetEnvironmentVariable($name, [System.EnvironmentVariableTarget]::Process),
    [System.Environment]::GetEnvironmentVariables(
      [System.EnvironmentVariableTarget]::Process
    ).Contains($name)
  )
}
$hostOutputEncoding = [Console]::OutputEncoding
$hostInputEncoding = [Console]::InputEncoding
$hostPipelineEncoding = $OutputEncoding
$result = 0
try {
  [Console]::OutputEncoding = [System.Text.Encoding]::ASCII
  [Console]::InputEncoding = [System.Text.Encoding]::ASCII
  $OutputEncoding = [System.Text.Encoding]::ASCII
  $outputCodePage = [Console]::OutputEncoding.CodePage
  $inputCodePage = [Console]::InputEncoding.CodePage
  $pipelineCodePage = $OutputEncoding.CodePage
  $caught = $false
  try {
    & $env:LYRAFLOCK_TEST_VALIDATE_LOCAL -EvidenceRoot 'relative-evidence'
  } catch {
    $caught = $true
  }
  if (-not $caught) { $result = 91 }
  foreach ($name in $names) {
    $currentValue = [System.Environment]::GetEnvironmentVariable(
      $name,
      [System.EnvironmentVariableTarget]::Process
    )
    $currentExists = [System.Environment]::GetEnvironmentVariables(
      [System.EnvironmentVariableTarget]::Process
    ).Contains($name)
    if ($currentValue -cne $before[$name][0] -or $currentExists -ne $before[$name][1]) { $result = 92 }
  }
  if ([Console]::OutputEncoding.CodePage -ne $outputCodePage) { $result = 93 }
  if ([Console]::InputEncoding.CodePage -ne $inputCodePage) { $result = 94 }
  if ($OutputEncoding.CodePage -ne $pipelineCodePage) { $result = 95 }
} finally {
  [Console]::OutputEncoding = $hostOutputEncoding
  [Console]::InputEncoding = $hostInputEncoding
  $OutputEncoding = $hostPipelineEncoding
}
if ($result -ne 0) { exit $result }
[Console]::WriteLine('RESTORED')
"""

    completed = run_pwsh(wrapper, cwd=REPOSITORY_ROOT, env=environment, encoding="ascii")

    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "RESTORED"


def test_mypy_cache_reuses_one_external_directory_and_rotates_changed_lock(tmp_path: Path) -> None:
    """相同环境复用本仓库缓存；锁变化仅清除这一个缓存目录。"""

    repository = tmp_path / "source repository"
    repository.mkdir()
    (repository / "uv.lock").write_text("lock-A\n", encoding="utf-8")
    (repository / "pyproject.toml").write_text("project-A\n", encoding="utf-8")
    cache_parent = tmp_path / "external cache"
    cache_parent.mkdir()
    environment = os.environ.copy()
    environment.update({
        "LYRAFLOCK_TEST_MYPY_HELPER": str(REPOSITORY_ROOT / "scripts/common/mypy_validation_cache.ps1"),
        "LYRAFLOCK_TEST_VALIDATION_EVIDENCE": str(VALIDATION_EVIDENCE_HELPER),
        "LYRAFLOCK_TEST_REPOSITORY_ROOT": str(repository),
        "LYRAFLOCK_TEST_CACHE_PARENT": str(cache_parent),
    })
    wrapper = r"""
$ErrorActionPreference = 'Stop'
. $env:LYRAFLOCK_TEST_VALIDATION_EVIDENCE
. $env:LYRAFLOCK_TEST_MYPY_HELPER
$arguments = @{
  RepositoryRoot = $env:LYRAFLOCK_TEST_REPOSITORY_ROOT
  PythonVersion = '3.12.10'
  CacheParent = $env:LYRAFLOCK_TEST_CACHE_PARENT
}
$first = Enter-MypyValidationCache @arguments
try {
  $firstPath = $first.CacheDirectory
  $identityPath = Join-Path (Split-Path $firstPath) 'environment.sha256'
  $initialDigest = [System.IO.File]::ReadAllText($identityPath)
  $referenceTime = [DateTime]::UnixEpoch.AddYears(30)
  [System.IO.File]::SetLastWriteTimeUtc($identityPath, $referenceTime)
  [System.IO.File]::WriteAllText((Join-Path $firstPath 'marker'), 'warm')
} finally { Exit-MypyValidationCache -Lease $first }
$warm = Enter-MypyValidationCache @arguments
try {
  if ([System.IO.File]::GetLastWriteTimeUtc($identityPath) -ne $referenceTime -or
    $warm.CacheDirectory -cne $firstPath -or
    -not (Test-Path -LiteralPath (Join-Path $warm.CacheDirectory 'marker'))) { exit 82 }
} finally { Exit-MypyValidationCache -Lease $warm }
[System.IO.File]::AppendAllText((Join-Path $env:LYRAFLOCK_TEST_REPOSITORY_ROOT 'uv.lock'), 'lock-B')
$rotated = Enter-MypyValidationCache @arguments
try {
  if ([System.IO.File]::ReadAllText($identityPath) -ceq $initialDigest -or
    $rotated.CacheDirectory -cne $firstPath -or
    (Test-Path -LiteralPath (Join-Path $rotated.CacheDirectory 'marker'))) { exit 83 }
  [Console]::WriteLine($rotated.CacheDirectory)
} finally { Exit-MypyValidationCache -Lease $rotated }
"""
    completed = run_pwsh(wrapper, cwd=repository, env=environment, timeout=20)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    cache_directory = Path(completed.stdout.strip())
    assert cache_directory.is_relative_to(cache_parent)
    assert cache_directory.is_dir()
    assert sorted(path.name for path in cache_directory.parent.iterdir()) == ["cache", "environment.sha256"]


def test_evidence_root_has_one_owner_under_competing_launches(tmp_path: Path) -> None:
    """两个并发启动争用同一路径时只能有一个原子创建者取得目录所有权。"""

    evidence_root = tmp_path / "exclusive-evidence"
    environment = os.environ.copy()
    environment.update(
        {
            "LYRAFLOCK_TEST_VALIDATION_EVIDENCE": str(VALIDATION_EVIDENCE_HELPER),
            "LYRAFLOCK_TEST_REPOSITORY_ROOT": str(REPOSITORY_ROOT),
            "LYRAFLOCK_TEST_EVIDENCE_ROOT": str(evidence_root),
        }
    )
    wrapper = r"""
. $env:LYRAFLOCK_TEST_VALIDATION_EVIDENCE
$RepoRoot = $env:LYRAFLOCK_TEST_REPOSITORY_ROOT
$created = New-ValidationEvidenceRoot `
  -RequestedPath $env:LYRAFLOCK_TEST_EVIDENCE_ROOT `
  -WasSpecified $true
[Console]::WriteLine("OWNER=$created")
"""
    command = (
        pwsh_executable(),
        "-NoProfile",
        "-Command",
        wrapper,
    )
    processes = [
        subprocess.Popen(
            command,
            cwd=REPOSITORY_ROOT,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        for _ in range(2)
    ]
    try:
        outputs = [process.communicate(timeout=10) for process in processes]
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=5)

    assert sum(process.returncode == 0 for process in processes) == 1
    assert sum("OWNER=" in stdout for stdout, _stderr in outputs) == 1
    assert evidence_root.is_dir()
    assert not any(evidence_root.iterdir())


def test_evidence_root_rejects_noncooperating_directory_collision(tmp_path: Path) -> None:
    """非协作创建者在预检后抢占目录时，准出不得接管其路径。"""

    evidence_root = tmp_path / "external-collision"
    environment = os.environ.copy()
    environment["LYRAFLOCK_TEST_VALIDATION_EVIDENCE"] = str(VALIDATION_EVIDENCE_HELPER)
    environment["LYRAFLOCK_TEST_REPOSITORY_ROOT"] = str(REPOSITORY_ROOT)
    environment["LYRAFLOCK_TEST_EVIDENCE_ROOT"] = str(evidence_root)
    wrapper = r"""
. $env:LYRAFLOCK_TEST_VALIDATION_EVIDENCE
$RepoRoot = $env:LYRAFLOCK_TEST_REPOSITORY_ROOT
$collisionPath = [System.IO.Path]::GetFullPath($env:LYRAFLOCK_TEST_EVIDENCE_ROOT)
$script:collisionInjected = $false
function Test-Path {
  [CmdletBinding()]
  param(
    [string]$LiteralPath,
    [object]$PathType
  )
  if (
    -not $script:collisionInjected -and
    $LiteralPath.Equals($collisionPath, [System.StringComparison]::OrdinalIgnoreCase)
  ) {
    [System.IO.Directory]::CreateDirectory($collisionPath) | Out-Null
    $script:collisionInjected = $true
    return $false
  }
  if ($PSBoundParameters.ContainsKey('PathType')) {
    return Microsoft.PowerShell.Management\Test-Path -LiteralPath $LiteralPath -PathType $PathType
  }
  return Microsoft.PowerShell.Management\Test-Path -LiteralPath $LiteralPath
}
$rejected = $false
try {
  New-ValidationEvidenceRoot -RequestedPath $collisionPath -WasSpecified $true | Out-Null
} catch {
  $rejected = $true
}
if (-not $script:collisionInjected) { exit 83 }
if (-not $rejected) { exit 84 }
if (-not (Microsoft.PowerShell.Management\Test-Path -LiteralPath $collisionPath -PathType Container)) {
  exit 85
}
if (@(Get-ChildItem -LiteralPath $collisionPath -Force).Count -ne 0) { exit 86 }
[Console]::WriteLine('REJECTED')
"""

    completed = run_pwsh(wrapper, cwd=REPOSITORY_ROOT, env=environment)

    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "REJECTED"


def test_repository_bootstrap_ignores_external_pythonpath_and_restores_it(tmp_path: Path) -> None:
    """本地验证从仓库启动配置取得真正的导入根，调用前的 Python 环境随后恢复。"""

    shadow_root = tmp_path / "shadow[B]"
    (tmp_path / "shadowB").mkdir()
    shadow_package = shadow_root / "agent_contracts"
    shadow_package.mkdir(parents=True)
    marker_path = tmp_path / "shadow-loaded"
    payload = (
        "import os\n"
        "from pathlib import Path\n"
        "Path(os.environ['LYRAFLOCK_TEST_SHADOW_MARKER']).write_text('loaded', encoding='utf-8')\n"
        "raise RuntimeError('external shadow imported')\n"
    )
    (shadow_package / "__init__.py").write_text(payload, encoding="utf-8")
    (shadow_root / "sitecustomize.py").write_text(payload, encoding="utf-8")

    environment = os.environ.copy()
    environment["LYRAFLOCK_TEST_ENVIRONMENT_HELPER"] = str(VALIDATION_ENVIRONMENT_HELPER)
    environment["LYRAFLOCK_TEST_REPOSITORY_ROOT"] = str(REPOSITORY_ROOT)
    environment["LYRAFLOCK_TEST_PYTHON"] = sys.executable
    environment["LYRAFLOCK_TEST_SHADOW_ROOT"] = str(shadow_root)
    environment["LYRAFLOCK_TEST_SHADOW_MARKER"] = str(marker_path)
    environment["PYTHONPATH"] = str(shadow_root)
    environment["PYTHONNOUSERSITE"] = ""
    environment.pop("PYTHONSAFEPATH", None)
    wrapper = r"""
$ErrorActionPreference = 'Stop'
. $env:LYRAFLOCK_TEST_ENVIRONMENT_HELPER
$python = $env:LYRAFLOCK_TEST_PYTHON
$RepoRoot = $env:LYRAFLOCK_TEST_REPOSITORY_ROOT
$before = @($env:PYTHONPATH, $env:PYTHONNOUSERSITE, $env:PYTHONSAFEPATH)
$output = @(
  Invoke-RepositoryBootstrapPython `
    -PythonPath $python `
    -Module 'scripts.validation_setup'
)
$RepoRoot = $env:LYRAFLOCK_TEST_SHADOW_ROOT
$selected = Invoke-RepositoryBootstrapPython -PythonPath $python -Code 'import os; print(os.getcwd())'
$RepoRoot = Join-Path $RepoRoot 'missing'
$missingFailed = $false
try {
  Invoke-RepositoryBootstrapPython -PythonPath $python -Code 'pass'
} catch { $missingFailed = $true }
$after = @($env:PYTHONPATH, $env:PYTHONNOUSERSITE, $env:PYTHONSAFEPATH)
[Console]::WriteLine((ConvertTo-Json -Compress -InputObject @{
  output = ($output[0] | ConvertFrom-Json).pythonpath
  selected = $selected
  missingFailed = $missingFailed
  restored = [bool](
    $before[0] -ceq $after[0] -and
    $before[1] -ceq $after[1] -and
    $before[2] -ceq $after[2]
  )
}))
"""

    completed = run_pwsh(wrapper, cwd=tmp_path, env=environment, timeout=20)

    assert completed.returncode == 0, completed.stderr
    result = json.loads(completed.stdout)
    assert result == {
        "output": list(repository_python_import_paths()), "restored": True,
        "selected": str(shadow_root), "missingFailed": True,
    }
    assert not marker_path.exists()


def test_backend_tooling_probe_uses_selected_python_without_creating_environment(tmp_path: Path) -> None:
    """清理外部优化与覆盖率启动配置，子进程不隐式采集覆盖率，也不创建虚拟环境。"""
    from coverage import Coverage

    coverage_path = tmp_path / "unexpected-coverage.data"
    uv_stub = tmp_path / "uv.ps1"
    uv_stub.write_text(
        "if ($args.Count -ne 1 -or $args[0] -cne '--version') { exit 82 }\n"
        "Write-Output ('uv ' + $env:LYRAFLOCK_TEST_UV_VERSION)\n",
        encoding="utf-8",
    )
    versions = json.loads((REPOSITORY_ROOT / "release/current.json").read_text())['toolchain_versions']
    environment = os.environ.copy()
    environment.update({
        "LYRAFLOCK_TEST_ENVIRONMENT_HELPER": str(VALIDATION_ENVIRONMENT_HELPER),
        "LYRAFLOCK_TEST_UV_STUB": str(uv_stub),
        "LYRAFLOCK_TEST_UV_VERSION": versions["uv"],
        "LYRAFLOCK_TEST_SELECTED_PYTHON": _base_python(),
        "LYRAFLOCK_TEST_SELECTED_VERSION": ".".join(map(str, sys.version_info[:3])),
        "LYRAFLOCK_TEST_PROJECT": str(tmp_path),
        "LYRAFLOCK_TEST_EXECUTION_PYTHON": sys.executable,
        "PYTHONOPTIMIZE": "2",
        "COVERAGE_PROCESS_CONFIG": Coverage(config_file=False, data_file=str(coverage_path)).config.serialize(),
    })
    wrapper = r"""
$ErrorActionPreference = 'Stop'
. $env:LYRAFLOCK_TEST_ENVIRONMENT_HELPER
Clear-ValidationExecutionOverrides
if (Test-Path Env:PYTHONOPTIMIZE) { throw '外部优化开关未清除。' }
$probe = 'from coverage import Coverage, process_startup; process_startup(); assert Coverage.current() is None'
& $env:LYRAFLOCK_TEST_EXECUTION_PYTHON -c $probe
if ($LASTEXITCODE -ne 0) { throw 'Python 子进程被外部覆盖率配置启动。' }
$PythonBootstrapCommand = @{ Path = $env:LYRAFLOCK_TEST_SELECTED_PYTHON }
$UvCommandPath = $env:LYRAFLOCK_TEST_UV_STUB
$RepositoryUvRunPrefix = @($UvCommandPath, 'run', '--project', $env:LYRAFLOCK_TEST_PROJECT)
$ToolchainVersions = @{ python = $env:LYRAFLOCK_TEST_SELECTED_VERSION; uv = $env:LYRAFLOCK_TEST_UV_VERSION }
Test-BackendTooling
if (Test-Path -LiteralPath (Join-Path $env:LYRAFLOCK_TEST_PROJECT '.venv')) { exit 84 }
"""
    completed = run_pwsh(wrapper, cwd=tmp_path, env=environment)
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert not (tmp_path / ".venv").exists()
    assert not coverage_path.exists()


def test_backend_preparation_preserves_supply_choices_and_stops_on_sync_failure(tmp_path: Path) -> None:
    """准备强制离线并保留缓存供给；检查不再同步，准备失败时不能进入后续检查。"""

    repository = tmp_path / "prepared project"
    repository.mkdir()
    subprocess.run(
        (_base_python(), "-I", "-B", "-m", "venv", "--without-pip", str(repository / ".venv")),
        check=True,
        capture_output=True,
        timeout=10,
    )
    command_log = tmp_path / "uv-commands.jsonl"
    uv_stub = tmp_path / "uv.ps1"
    uv_stub.write_text(
        r"""
$record = @{
  arguments = @($args)
  offline = $env:UV_OFFLINE
  cache = $env:UV_CACHE_DIR
  findLinks = $env:UV_FIND_LINKS
}
[System.IO.File]::AppendAllText(
  $env:LYRAFLOCK_TEST_UV_LOG,
  (ConvertTo-Json -Compress -InputObject $record) + [Environment]::NewLine
)
exit ([int]$env:LYRAFLOCK_TEST_UV_EXIT)
""",
        encoding="utf-8",
    )
    environment = os.environ.copy()
    environment.update(
        {
            "LYRAFLOCK_TEST_ENVIRONMENT_HELPER": str(VALIDATION_ENVIRONMENT_HELPER),
            "LYRAFLOCK_TEST_BACKEND_HELPER": str(_BACKEND_DEPENDENCIES_HELPER),
            "LYRAFLOCK_TEST_REPOSITORY_ROOT": str(repository),
            "LYRAFLOCK_TEST_UV_STUB": str(uv_stub),
            "LYRAFLOCK_TEST_SELECTED_PYTHON": _base_python(),
            "LYRAFLOCK_TEST_SELECTED_VERSION": ".".join(map(str, sys.version_info[:3])),
            "LYRAFLOCK_TEST_UV_LOG": str(command_log),
            "UV_CACHE_DIR": str(tmp_path / "existing-cache"),
            "UV_FIND_LINKS": "",
        }
    )
    wrapper = r"""
$ErrorActionPreference = 'Stop'
. $env:LYRAFLOCK_TEST_ENVIRONMENT_HELPER
. $env:LYRAFLOCK_TEST_BACKEND_HELPER
$RepoRoot = $env:LYRAFLOCK_TEST_REPOSITORY_ROOT
$UvCommandPath = $env:LYRAFLOCK_TEST_UV_STUB
$RepositoryUvRunPrefix = @($UvCommandPath, 'run', '--project', $RepoRoot, '--frozen', '--no-python-downloads')
$prepare = @{
  RepositoryRoot = $RepoRoot; UvPath = $UvCommandPath
  RequirementsPath = ($env:LYRAFLOCK_TEST_UV_LOG + '.requirements')
  PythonPath = $env:LYRAFLOCK_TEST_SELECTED_PYTHON; PythonVersion = $env:LYRAFLOCK_TEST_SELECTED_VERSION
  CommandRunner = { param($Label, $Command) Invoke-CheckedCommand -Label $Label -Command $Command }
}
$env:LYRAFLOCK_TEST_UV_EXIT = '0'
foreach ($offline in @('', 'false', 'true')) {
  $env:UV_OFFLINE = $offline
  Initialize-BackendDependencies @prepare -CompileBytecode:($offline -ceq 'true')
  Invoke-CheckedCommand -Label 'prepared check' -Command (
    Get-RepositoryUvRunCommand -NoSync -CommandArguments @('python', '-c', 'pass')
  )
}
$env:LYRAFLOCK_TEST_UV_EXIT = '23'
$script:ValidationExitCode = 0
$rejected = $false
try {
  Initialize-BackendDependencies @prepare
  Invoke-CheckedCommand -Label 'must not run' -Command (
    Get-RepositoryUvRunCommand -NoSync -CommandArguments @('python', '-c', 'pass')
  )
} catch {
  $rejected = $true
}
if (-not $rejected -or $script:ValidationExitCode -ne 23) { exit 82 }
$prepare.PythonVersion = '0.0.0'
$env:LYRAFLOCK_TEST_UV_EXIT = '0'
$script:ValidationExitCode = 0
$rejected = $false
try { Initialize-BackendDependencies @prepare } catch { $rejected = $true }
if (-not $rejected -or $script:ValidationExitCode -eq 0) { exit 83 }
"""
    completed = run_pwsh(wrapper, cwd=REPOSITORY_ROOT, env=environment)

    assert completed.returncode == 0, completed.stderr
    calls = [json.loads(line) for line in command_log.read_text(encoding="utf-8").splitlines()]
    assert len(calls) == 7
    prefix = ["--project", str(repository), "--frozen", "--no-python-downloads"]
    prepare_arguments = [
        "sync",
        "--project",
        str(repository),
        "--offline",
        "--no-python-downloads",
        "--python",
        _base_python(),
        "--frozen",
        "--no-default-groups",
    ]
    for index, offline in enumerate(("", "false", "true")):
        prepare, check = calls[index * 2 : index * 2 + 2]
        assert prepare["arguments"] == prepare_arguments + (["--compile-bytecode"] if offline == "true" else [])
        assert check["arguments"] == ["run", *prefix, "--no-sync", "python", "-c", "pass"]
        assert (prepare["offline"] or "") == offline
    for call in calls:
        assert call["cache"] == environment["UV_CACHE_DIR"]
        assert (call["findLinks"] or "") == environment["UV_FIND_LINKS"]
    assert calls[-1]["arguments"] == prepare_arguments


@pytest.mark.parametrize("production", (False, True), ids=("editable-development", "noneditable-production"))
def test_backend_wheelhouse_preparation_uses_frozen_hashes_and_preserves_existing_environment(
    tmp_path: Path,
    production: bool,
) -> None:
    """两种安装分别核冻结参数和原环境复用；公共身份与失败拒绝只在 production 闭合一次。"""

    repository = tmp_path / "project with spaces"
    repository.mkdir()
    wheelhouse = tmp_path / "locked wheels"
    wheelhouse.mkdir()
    other_wheelhouse = tmp_path / "second locked wheels,encoded"
    other_wheelhouse.mkdir()
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    command_log = tmp_path / "uv-commands.jsonl"
    python_command_log = tmp_path / "python-probes.jsonl"
    uv_stub = tmp_path / "uv.ps1"
    uv_stub.write_text(
        r"""
$record = @{ arguments = @($args) }
if ($args[0] -eq 'export') {
  $outputIndex = [Array]::IndexOf($args, '--output-file') + 1
  [System.IO.File]::WriteAllText($args[$outputIndex], $env:LYRAFLOCK_TEST_REQUIREMENTS)
}
if ($args[0] -eq 'venv') {
  $venvRoot = $args[-1]
  & $env:LYRAFLOCK_TEST_SYSTEM_PYTHON -B -m venv --without-pip --copies $venvRoot
  if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}
if ($args[0] -eq 'pip' -and $args[1] -eq 'sync') {
  $record.requirements = [System.IO.File]::ReadAllText($args[-1])
}
[System.IO.File]::AppendAllText(
  $env:LYRAFLOCK_TEST_UV_LOG,
  (ConvertTo-Json -Compress -InputObject $record) + [Environment]::NewLine
)
if ($args[0] -eq 'pip' -and $env:LYRAFLOCK_TEST_FAIL_PIP -eq '1') { exit 23 }
exit 0
""",
        encoding="utf-8",
    )
    environment = os.environ.copy()
    environment.update(
        {
            "LYRAFLOCK_TEST_ENVIRONMENT_HELPER": str(VALIDATION_ENVIRONMENT_HELPER),
            "LYRAFLOCK_TEST_BACKEND_HELPER": str(_BACKEND_DEPENDENCIES_HELPER),
            "LYRAFLOCK_TEST_REPOSITORY_ROOT": str(repository),
            "LYRAFLOCK_TEST_WHEELHOUSE": str(wheelhouse),
            "LYRAFLOCK_TEST_PRODUCTION": "1" if production else "0",
            "LYRAFLOCK_TEST_EVIDENCE": str(evidence),
            "LYRAFLOCK_TEST_UV_STUB": str(uv_stub),
            "LYRAFLOCK_TEST_SELECTED_PYTHON": _base_python(),
            "LYRAFLOCK_TEST_SELECTED_VERSION": ".".join(map(str, sys.version_info[:3])),
            "LYRAFLOCK_TEST_UV_LOG": str(command_log),
            "LYRAFLOCK_TEST_SYSTEM_PYTHON": sys.executable,
            "LYRAFLOCK_TEST_PYTHON_PROBE_LOG": str(python_command_log),
            "UV_FIND_LINKS": f"{wheelhouse.as_uri()},{other_wheelhouse.as_uri()}",
            "UV_OFFLINE": "false",
        }
    )
    wrapper = r"""
$ErrorActionPreference = 'Stop'
. $env:LYRAFLOCK_TEST_ENVIRONMENT_HELPER
. $env:LYRAFLOCK_TEST_BACKEND_HELPER
$RepoRoot = $env:LYRAFLOCK_TEST_REPOSITORY_ROOT
$OfflineWheelhouse = $env:LYRAFLOCK_TEST_WHEELHOUSE
$ValidationRoot = $env:LYRAFLOCK_TEST_EVIDENCE
$UvCommandPath = $env:LYRAFLOCK_TEST_UV_STUB
$prepare = @{
  RepositoryRoot = $RepoRoot; UvPath = $UvCommandPath
  RequirementsPath = (Join-Path $ValidationRoot 'backend-requirements.txt')
  PythonVersion = $env:LYRAFLOCK_TEST_SELECTED_VERSION; PythonPath = $env:LYRAFLOCK_TEST_SELECTED_PYTHON
  Extras = @('synthetic-extra'); Groups = @('synthetic-group')
  OfflineWheelhouse = $OfflineWheelhouse; Production = ($env:LYRAFLOCK_TEST_PRODUCTION -ceq '1')
  CommandRunner = {
    param($Label, $Command)
    if ($Command -contains '-I') {
      [IO.File]::AppendAllText(
        $env:LYRAFLOCK_TEST_PYTHON_PROBE_LOG,
        (ConvertTo-Json -Compress -InputObject @($Command)) + [Environment]::NewLine
      )
    }
    Invoke-CheckedCommand -Label $Label -Command $Command
  }
}
$env:LYRAFLOCK_TEST_FAIL_PIP = '0'
foreach ($requirements in @('first frozen hash set', 'changed frozen hash set')) {
  $env:LYRAFLOCK_TEST_REQUIREMENTS = $requirements
  if ($requirements -ceq 'changed frozen hash set') {
    $prepare.OfflineWheelhouse = $null
    $prepare.CompileBytecode = $true
  }
  Initialize-BackendDependencies @prepare
}
# 以下安全拒绝都在安装模式分支之前，与 editable 参数无关；仅 production 执行一次。
if ($env:LYRAFLOCK_TEST_PRODUCTION -cne '1') { return }
$env:LYRAFLOCK_TEST_FAIL_PIP = '1'
$script:ValidationExitCode = 0
$rejected = $false
try {
  Initialize-BackendDependencies @prepare
  Invoke-CheckedCommand -Label 'must not run' -Command @($UvCommandPath, 'run', '--no-sync', 'pytest')
} catch {
  $rejected = $true
}
if (-not $rejected -or $script:ValidationExitCode -ne 23) { exit 82 }
$env:LYRAFLOCK_TEST_FAIL_PIP = '0'
# 原生复制的 venv 入口仍是同版本，但不是该环境的实际 base 文件；拒绝且不进入 uv。
$environmentPython = Join-Path $RepoRoot $(if ($IsWindows) { '.venv/Scripts/python.exe' } else { '.venv/bin/python' })
$prepare.PythonPath = $environmentPython
$beforeCommands = [IO.File]::ReadAllText($env:LYRAFLOCK_TEST_UV_LOG)
$beforeConfiguration = [IO.File]::ReadAllText((Join-Path $RepoRoot '.venv/pyvenv.cfg'))
$script:ValidationExitCode = 0
$rejected = $false
try { Initialize-BackendDependencies @prepare } catch { $rejected = $true }
if (-not $rejected -or $script:ValidationExitCode -eq 0) { exit 84 }
if ([IO.File]::ReadAllText($env:LYRAFLOCK_TEST_UV_LOG) -cne $beforeCommands) { exit 85 }
if ([IO.File]::ReadAllText((Join-Path $RepoRoot '.venv/pyvenv.cfg')) -cne $beforeConfiguration) { exit 86 }
$prepare.PythonPath = $env:LYRAFLOCK_TEST_SELECTED_PYTHON
# 保留 bin/python（Linux 可能是系统二进制链接），只移除虚拟环境元数据，模拟落到系统解释器的坏环境。
Remove-Item -LiteralPath (Join-Path $RepoRoot '.venv/pyvenv.cfg')
$script:ValidationExitCode = 0
$rejected = $false
try {
  Initialize-BackendDependencies @prepare
} catch {
  $rejected = $true
}
if (-not $rejected -or $script:ValidationExitCode -eq 0) { exit 83 }
"""
    completed = run_pwsh(wrapper, cwd=REPOSITORY_ROOT, env=environment)

    assert completed.returncode == 0, completed.stderr
    probes = [json.loads(line) for line in python_command_log.read_text(encoding="utf-8").splitlines()]
    assert len(probes) == (10 if production else 4)
    for probe in probes:
        assert probe[1:3] == ["-I", "-B"]
    assert {Path(probe[0]) for probe in probes} == {
        Path(_base_python()),
        repository / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python"),
    }
    calls = [json.loads(line) for line in command_log.read_text(encoding="utf-8").splitlines()]
    assert [call["arguments"][0] for call in calls] == [
        "export",
        "venv",
        "pip",
        "pip",
        "export",
        "pip",
        "pip",
    ] + (["export", "pip"] if production else [])
    repeated_syncs = [call for call in calls if call.get("requirements") == "changed frozen hash set"]
    assert [call for call in calls if "--compile-bytecode" in call["arguments"]] == repeated_syncs
    selection = ["--extra", "synthetic-extra", "--group", "synthetic-group"]
    for call in calls:
        arguments = call["arguments"]
        assert "--offline" in arguments
        assert "--no-python-downloads" in arguments
        if arguments[0] == "venv":
            assert arguments[arguments.index("--python") + 1] == _base_python()
        if arguments[0] == "export":
            assert arguments[-len(selection) :] == selection
            assert ("--locked" if production else "--frozen") in arguments
            assert ("--no-sources" in arguments) is production
            assert "--no-default-groups" in arguments
            assert [arguments[index + 1] for index, value in enumerate(arguments) if value == "--find-links"] == (
                [wheelhouse.as_uri()] if call is calls[0] else [wheelhouse.as_uri(), other_wheelhouse.as_uri()]
            )
        if arguments[:2] == ["pip", "install"]:
            assert "--no-deps" in arguments
            assert arguments[-2:] == [("--no-sources" if production else "--editable"), str(repository)]
        if arguments[:2] == ["pip", "sync"]:
            assert arguments[1:3] == ["sync", "--offline"]
            for required in ("--no-index", "--require-hashes", "--only-binary", ":all:"):
                assert required in arguments
            assert [arguments[index + 1] for index, value in enumerate(arguments) if value == "--find-links"] == (
                [wheelhouse.as_uri()]
                if call["requirements"] == "first frozen hash set"
                else [wheelhouse.as_uri(), other_wheelhouse.as_uri()]
            )
            python_path = Path(arguments[arguments.index("--python") + 1])
            assert python_path.is_relative_to(repository / ".venv")
            assert python_path.is_file()
    assert [call["requirements"] for call in calls if "requirements" in call] == [
        "first frozen hash set",
        "changed frozen hash set",
    ] + (["changed frozen hash set"] if production else [])


def test_helper_process_preserves_argument_boundaries_and_exit_code(tmp_path: Path) -> None:
    """helper 参数必须逐项传递，含空格或 shell 元字符的值不能被重新解释。"""

    output_path = tmp_path / "arguments.json"
    injection_marker = tmp_path / "must-not-exist"
    working_directory = tmp_path / "worker[B]"
    working_directory.mkdir()
    helper_path = working_directory / "argument helper.ps1"
    helper_path.write_text(
        r"""
param([Parameter(ValueFromRemainingArguments = $true)][string[]]$Values)
if ((Get-Location).Path -cne $PSScriptRoot) { exit 81 }
[Console]::WriteLine('[执行] 合成 helper 正常输出')
[System.IO.File]::WriteAllText(
  $env:LYRAFLOCK_TEST_ARGUMENT_OUTPUT,
  (ConvertTo-Json -Compress -InputObject $Values)
)
exit 7
""",
        encoding="utf-8",
    )
    environment = os.environ.copy()
    environment.update(
        {
            "LYRAFLOCK_TEST_VALIDATION_ENVIRONMENT": str(VALIDATION_ENVIRONMENT_HELPER),
            "LYRAFLOCK_TEST_VALIDATION_EVIDENCE": str(VALIDATION_EVIDENCE_HELPER),
            "LYRAFLOCK_TEST_ARGUMENT_HELPER": str(helper_path),
            "LYRAFLOCK_TEST_ARGUMENT_OUTPUT": str(output_path),
            "LYRAFLOCK_TEST_ARGUMENT_MARKER": str(injection_marker),
        }
    )
    wrapper = r"""
$ErrorActionPreference = 'Stop'
. $env:LYRAFLOCK_TEST_VALIDATION_EVIDENCE
. $env:LYRAFLOCK_TEST_VALIDATION_ENVIRONMENT
$exitCode = Invoke-SynchronousValidationHelperProcess `
  -ExecutablePath ((Get-Process -Id $PID).Path) `
  -HelperPath $env:LYRAFLOCK_TEST_ARGUMENT_HELPER `
  -WorkingDirectory ([System.IO.Path]::GetDirectoryName($env:LYRAFLOCK_TEST_ARGUMENT_HELPER)) `
  -Arguments @('value with spaces', ';New-Item', $env:LYRAFLOCK_TEST_ARGUMENT_MARKER)
if ($exitCode -ne 7) { exit 83 }
"""

    completed = run_pwsh(wrapper, cwd=tmp_path, env=environment)

    assert completed.returncode == 0, completed.stderr
    assert "[执行] 合成 helper 正常输出" in completed.stdout
    assert json.loads(output_path.read_text(encoding="utf-8")) == [
        "value with spaces",
        ";New-Item",
        str(injection_marker),
    ]
    assert not injection_marker.exists()


def test_uv_version_parser_accepts_official_build_metadata_and_rejects_suffix_spoof() -> None:
    """工具链预检应比较三段身份，同时严格解析 uv 官方跨平台构建后缀。"""

    version = ".".join(("9", "8", "7"))
    environment = os.environ.copy()
    environment.update(
        {
            "LYRAFLOCK_TEST_VALIDATION_ENVIRONMENT": str(VALIDATION_ENVIRONMENT_HELPER),
            "LYRAFLOCK_TEST_UV_VERSION": version,
            "LYRAFLOCK_TEST_UV_BARE": f"uv {version}",
            "LYRAFLOCK_TEST_UV_OFFICIAL": f"uv {version} (abc123 2099-12-31 x86_64-pc-windows-msvc)",
            "LYRAFLOCK_TEST_UV_SPOOF": f"uv {version} unexpected-suffix",
        }
    )
    wrapper = r"""
. $env:LYRAFLOCK_TEST_VALIDATION_ENVIRONMENT
if ((Get-UvSemanticVersion -VersionOutput $env:LYRAFLOCK_TEST_UV_BARE) -cne $env:LYRAFLOCK_TEST_UV_VERSION) { exit 92 }
$actualVersion = Get-UvSemanticVersion -VersionOutput $env:LYRAFLOCK_TEST_UV_OFFICIAL
if ($actualVersion -cne $env:LYRAFLOCK_TEST_UV_VERSION) { exit 93 }
$rejected = $false
try {
  Get-UvSemanticVersion -VersionOutput $env:LYRAFLOCK_TEST_UV_SPOOF | Out-Null
} catch {
  $rejected = $true
}
if (-not $rejected) { exit 94 }
"""

    completed = run_pwsh(wrapper, env=environment)

    assert completed.returncode == 0, completed.stderr
