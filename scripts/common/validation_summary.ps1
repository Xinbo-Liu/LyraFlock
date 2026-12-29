# 记录本地验证的源码身份、准备阶段和检查结果，写入证据目录的 JSON 摘要。

<#
.SYNOPSIS
固定准出所用提交与受跟踪工作树内容，避免结束时把另一提交标成已验证。
#>
function Get-ValidationSourceIdentity {
  $gitCommand = @(Get-Command git -CommandType Application -ErrorAction SilentlyContinue)[0]
  if (-not $gitCommand) { throw '准出需要 PATH 中的 Git 可执行文件来核对源码身份。' }
  $sourceIdentityCode = @'
import json, sys
from pathlib import Path
from scripts.common.install_source_identity import tracked_git_source_identity
print(json.dumps(tracked_git_source_identity(Path(sys.argv[1]), git_executable=sys.argv[2])))
'@
  $sourceIdentityJson = @(
    Invoke-RepositoryBootstrapPython -PythonPath $PythonBootstrapCommand.Path `
      -Code $sourceIdentityCode -Arguments @($RepoRoot, $gitCommand.Path)
  )
  if ($sourceIdentityJson.Count -ne 1) { throw '准出源码身份读取结果不唯一。' }
  return ($sourceIdentityJson[0] | ConvertFrom-Json)
}

<#
.SYNOPSIS
记录一个准出门禁结果，并在失败时保留首个非零退出码。

.PARAMETER Label
稳定的人类可读门禁名称。

.PARAMETER Status
仅允许 passed、failed、skipped。

.PARAMETER ExitCode
门禁原始进程退出码；跳过时为空。

.PARAMETER Detail
失败原因或跳过原因；通过时可为空。

.PARAMETER DurationMilliseconds
实际执行门禁的单调时钟耗时；跳过或基础设施级失败时为空。
#>
function Add-ValidationGateResult {
  param(
    [string]$Label,
    [ValidateSet('passed', 'failed', 'skipped')]
    [string]$Status,
    [AllowNull()]
    [Nullable[int]]$ExitCode,
    [AllowNull()]
    [string]$Detail,
    [AllowNull()]
    [Nullable[long]]$DurationMilliseconds
  )

  if ($Status -eq 'failed' -and $script:ValidationExitCode -eq 0) {
    $script:ValidationExitCode = if ($null -ne $ExitCode -and $ExitCode -ne 0) {
      [int]$ExitCode
    } else {
      1
    }
  }
  $script:ValidationGateResults.Add(
    [ordered]@{
      label = $Label
      status = $Status
      exit_code = if ($null -eq $ExitCode) { $null } else { [int]$ExitCode }
      detail = $Detail
      duration_ms = if ($null -eq $DurationMilliseconds) { $null } else { [long]$DurationMilliseconds }
    }
  )
}

function Add-ValidationStageResult {
  param(
    [string]$Label,
    [ValidateSet('passed', 'failed')]
    [string]$Status,
    [AllowNull()]
    [Nullable[long]]$DurationMilliseconds
  )

  $script:ValidationStageResults.Add(
    [ordered]@{
      label = $Label
      status = $Status
      duration_ms = if ($null -eq $DurationMilliseconds) { $null } else { [long]$DurationMilliseconds }
    }
  )
}

<#
.SYNOPSIS
将源码身份、准备阶段和检查结果写入证据目录的 JSON 摘要。
#>
function Write-ValidationSummary {
  $script:ValidationStarted.Stop()
  if ($null -eq $script:ValidationSourceIdentity) { throw '准出缺少开始时的源码身份，拒绝生成摘要。' }
  $currentSource = Get-ValidationSourceIdentity
  $sourceUnchanged = (
    $currentSource.commit -eq $script:ValidationSourceIdentity.commit -and
    $currentSource.tracked_worktree_clean -eq $script:ValidationSourceIdentity.tracked_worktree_clean -and
    $currentSource.tracked_diff_digest -eq $script:ValidationSourceIdentity.tracked_diff_digest
  )
  if (-not $sourceUnchanged) {
    Add-ValidationGateResult -Label '准出基础设施' -Status 'failed' -ExitCode 1 `
      -Detail '验证期间提交或受跟踪源码发生变化，本轮结果不具备准出资格。' -DurationMilliseconds $null
  }
  $platform = if ($IsWindows) { 'windows' } elseif ($IsLinux) { 'linux' } else { 'other' }
  $frontendStagesPath = Join-Path $ValidationRoot 'frontend-stages.json'
  $failed = @($script:ValidationGateResults | Where-Object { $_.status -eq 'failed' })
  $summary = [ordered]@{
    schema = 'repositoryValidationSummary/v3'
    source = [ordered]@{
      commit = $script:ValidationSourceIdentity.commit
      tracked_worktree_clean = $script:ValidationSourceIdentity.tracked_worktree_clean
      end_matches_start = $sourceUnchanged
    }
    execution = [ordered]@{
      platform = $platform
      architecture = [System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture.ToString().ToLowerInvariant()
      powershell = $PSVersionTable.PSVersion.ToString()
      coverage_mode = $TestCoverageMode
      test_resource_profile = $TestResourceProfile
      toolchain = $ToolchainVersions
    }
    total_duration_ms = [long]$script:ValidationStarted.ElapsedMilliseconds
    exit_code = $script:ValidationExitCode
    passed = @($script:ValidationGateResults | Where-Object { $_.status -eq 'passed' }).Count
    failed = $failed.Count
    skipped = @($script:ValidationGateResults | Where-Object { $_.status -eq 'skipped' }).Count
    preparation_stages = @($script:ValidationStageResults)
    frontend_stages_file = if (Test-Path -LiteralPath $frontendStagesPath) { 'frontend-stages.json' } else { $null }
    gates = @($script:ValidationGateResults)
  }
  [System.IO.File]::WriteAllText(
    $ValidationSummaryJson,
    ($summary | ConvertTo-Json -Depth 8),
    $utf8NoBom
  )
  if ($failed.Count -gt 0) {
    Write-Host ("[汇总] 准出失败门禁: {0}" -f (($failed | ForEach-Object { $_.label }) -join '；'))
  } elseif ($summary.skipped -gt 0) {
    Write-Host '[汇总] 当前阶段通过，仍有后续门禁未执行'
  } else {
    Write-Host '[汇总] 全部门禁通过'
  }
}
