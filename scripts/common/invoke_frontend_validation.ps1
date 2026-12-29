# 由独立锁持有进程执行业务页面验证，使调用父进程异常退出时锁仍覆盖存活的 Node 子树。
[CmdletBinding()]
param(
  [Parameter(Mandatory = $true)]
  [ValidatePattern('^[0-9]+\.[0-9]+\.[0-9]+$')]
  [string]$ExpectedNodeVersion,
  [Parameter(Mandatory = $true)]
  [ValidatePattern('^[0-9]+\.[0-9]+\.[0-9]+$')]
  [string]$ExpectedNpmVersion,
  [Parameter(Mandatory = $true)]
  [string]$WorkbenchWebRoot,
  [Parameter(Mandatory = $true)]
  [string]$EvidenceRoot,
  [switch]$ParentNpmDependencyLeaseHeld
)

$ErrorActionPreference = 'Stop'
$utf8NoBom = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = $utf8NoBom
[Console]::InputEncoding = $utf8NoBom
$OutputEncoding = $utf8NoBom
$RepositoryRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..\..')).Path
. (Join-Path $PSScriptRoot 'validation_evidence.ps1')
. (Join-Path $PSScriptRoot 'validation_environment.ps1')
. (Join-Path $PSScriptRoot 'npm_validation.ps1')
$WorkbenchWebRoot = (Resolve-Path -LiteralPath $WorkbenchWebRoot).Path
$EvidenceRoot = Assert-ExternalEvidenceDirectory `
  -EvidenceRoot $EvidenceRoot `
  -RepositoryRoot $RepositoryRoot
$FrontendStageReport = Join-Path $EvidenceRoot 'frontend-stages.json'
if (Test-Path -LiteralPath $FrontendStageReport) {
  throw '前端阶段报告已存在，拒绝覆盖。'
}
$script:FrontendStageResults = [System.Collections.Generic.List[object]]::new()
Clear-ValidationExecutionOverrides
if ([string]::IsNullOrWhiteSpace($env:LYRAFLOCK_ASSET_NPM_CACHES)) {
  throw '完整前端验证必须由 assets exec 提供所选项目缓存映射。'
}

Initialize-FrontendEvidenceEnvironment -Root $EvidenceRoot
$npmValidationContext = New-NpmValidationContext -ConfigurationRoot $EvidenceRoot
# 资产在单独准备阶段补齐；包括嵌套 npm 命令在内，准出不允许隐式联网。
$env:NPM_CONFIG_OFFLINE = 'true'

function Add-FrontendStageResult {
  param(
    [string]$Label,
    [ValidateSet('passed', 'failed')]
    [string]$Status,
    [long]$DurationMilliseconds
  )

  $script:FrontendStageResults.Add(
    [ordered]@{
      label = $Label
      status = $Status
      duration_ms = $DurationMilliseconds
    }
  )
}

function Invoke-FrontendCommand {
  param(
    [string]$Label,
    [string]$WorkingRoot,
    [string[]]$Command
  )

  Write-Host ("[执行] {0}" -f $Label)
  $stageClock = [System.Diagnostics.Stopwatch]::StartNew()
  $stageStatus = 'failed'
  $enteredWorkingRoot = $false
  try {
    Push-Location -LiteralPath $WorkingRoot -ErrorAction Stop
    $enteredWorkingRoot = $true
    $executable = $Command[0]
    $arguments = if ($Command.Count -gt 1) { $Command[1..($Command.Count - 1)] } else { @() }
    & $executable @arguments
    $exitCode = $LASTEXITCODE
    if ($null -eq $exitCode) {
      $exitCode = if ($?) { 0 } else { 1 }
    }
    if ($exitCode -ne 0) {
      throw ("{0}，退出码 {1}" -f $Label, $exitCode)
    }
    $stageStatus = 'passed'
  } finally {
    if ($enteredWorkingRoot) { Pop-Location }
    $stageClock.Stop()
    Add-FrontendStageResult -Label $Label -Status $stageStatus `
      -DurationMilliseconds ([long]$stageClock.ElapsedMilliseconds)
  }
}

function Get-NpmProjectCommand {
  param(
    [string]$NpmPath,
    [string]$ProjectRoot,
    [string[]]$Arguments
  )

  return Get-NpmValidationCommand `
    -NpmPath $NpmPath `
    -Context $npmValidationContext `
    -Arguments @(
      @('--offline=true', '--prefix', $ProjectRoot) + $Arguments
    )
}

function Test-FrontendTooling {
  $nodeCommand = Get-Command node -ErrorAction SilentlyContinue
  if (-not $nodeCommand) {
    throw ("业务页面验证需要 Node.js {0}，但当前环境未找到 node。" -f $ExpectedNodeVersion)
  }
  $nodeVersion = Get-NativeToolVersion -CommandPath $nodeCommand.Path -Label 'Node.js'
  if ($nodeVersion -ne "v$ExpectedNodeVersion") {
    throw ("业务页面验证需要 Node.js v{0}，当前版本为 {1}。" -f $ExpectedNodeVersion, $nodeVersion)
  }
  $npmPath = Get-NpmValidationCommandPath
  $npmVersion = Get-NativeToolVersion -CommandPath $npmPath -Label 'npm'
  if ($npmVersion -ne $ExpectedNpmVersion) {
    throw ("业务页面验证需要 npm {0}，当前版本为 {1}。" -f $ExpectedNpmVersion, $npmVersion)
  }
}

$dependencyLease = if ($ParentNpmDependencyLeaseHeld) {
  $null
} else {
  Enter-NpmDependencyTreeLease -RepositoryRoot $RepositoryRoot
}
$frontendLease = $null
try {
  $frontendLease = Enter-FrontendValidationMutex -RepositoryRoot $RepositoryRoot
  Write-Host '[执行] 前端运行时版本'
  $runtimeClock = [System.Diagnostics.Stopwatch]::StartNew()
  $runtimeStatus = 'failed'
  try {
    Test-FrontendTooling
    $runtimeStatus = 'passed'
  } finally {
    $runtimeClock.Stop()
    Add-FrontendStageResult -Label '前端运行时版本' -Status $runtimeStatus `
      -DurationMilliseconds ([long]$runtimeClock.ElapsedMilliseconds)
  }
  Write-Host '[通过] 前端运行时版本'
  $npmPath = Get-NpmValidationCommandPath
  Invoke-FrontendCommand -Label '工作台依赖安装' -WorkingRoot $WorkbenchWebRoot -Command (
    Get-NpmProjectCommand -NpmPath $npmPath -ProjectRoot $WorkbenchWebRoot -Arguments @(
    'ci',
    '--include=dev',
    '--strict-allow-scripts=true',
    '--ignore-scripts=false',
    '--dangerously-allow-all-scripts=false'
    )
  )
  foreach ($stage in @(
      [pscustomobject]@{ Label = '工作台页面构建'; Script = 'build' },
      [pscustomobject]@{ Label = '工作台页面测试'; Script = 'test' }
    )) {
    Invoke-FrontendCommand -Label $stage.Label -WorkingRoot $WorkbenchWebRoot -Command (
      Get-NpmProjectCommand -NpmPath $npmPath -ProjectRoot $WorkbenchWebRoot -Arguments @(
        'run',
        $stage.Script
      )
    )
    if ($stage.Script -eq 'test') {
      Invoke-FrontendCommand -Label '前端 JUnit 正式证据校验' -WorkingRoot $RepositoryRoot -Command (
        Get-FrontendJunitValidationCommand -RepositoryRoot $RepositoryRoot `
          -ReportPath $env:LYRAFLOCK_AGENT_TEST__VITEST_JUNIT_OUTPUT
      )
    }
  }
} finally {
  try {
    [System.IO.File]::WriteAllText(
      $FrontendStageReport,
      ([ordered]@{
        schema = 'frontendValidationStages/v1'
        stages = @($script:FrontendStageResults)
      } | ConvertTo-Json -Depth 4),
      $utf8NoBom
    )
  } finally {
    try {
      if ($null -ne $frontendLease) {
        Exit-FrontendValidationMutex -Lease $frontendLease
      }
    } finally {
      if ($null -ne $dependencyLease) {
        Exit-NpmDependencyTreeLease -Lease $dependencyLease
      }
    }
  }
}
