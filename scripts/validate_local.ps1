# 执行本地准出；CI 可显式创建隔离 PostgreSQL，前后端依赖均离线消费当前锁定资产。
<#
.SYNOPSIS
执行本地准出；CI 可显式创建本轮隔离 PostgreSQL。

.DESCRIPTION
从发布身份读取工具链版本，按锁定输入检查后端、工作台接口和页面。工作台前端
在进入前端阶段后按自身 package-lock.json 执行一轮 ``npm ci``。若另一个完整准出持有任一前端依赖树，则在修改前
失败关闭，不枚举或终止非本轮进程，也不重试掩盖冲突。验证报告与本轮前端构建写入仓库外的唯一
证据目录；前端安装默认且强制离线，缺件直接报告，不在准出中隐式补件。
后端在工具链校验后只执行一次准备，后续检查不再同步。已选资产的 UV_FIND_LINKS 或显式 OfflineWheelhouse
先按当前锁导出带摘要的开发与知识库依赖，通过 uv pip sync 离线安装，再只安装项目本身。工具与原生缓存由
``python -B -m scripts.assets exec`` 提供；准出始终离线，缺件或摘要失败不会自动联网重试。

.PARAMETER EvidenceRoot
验证报告的新建绝对目录。未显式传入时，在系统临时目录下生成唯一目录。显式目录不得已存在、位于仓库内或经重解析点指向其他位置。

.PARAMETER OfflineWheelhouse
已准备的本平台开发与知识库 wheel 目录。此模式始终离线，按当前 uv.lock 校验安装摘要；目录可相对仓库根，导出文件只写本轮证据目录。

.PARAMETER TestCoverageMode
测试覆盖率采集模式。``full`` 对所选测试采集完整产品文件闭集的行与分支报告；``none`` 不启用 coverage tracing。测试资源要求由 TestResourceProfile 独立选择。两种模式使用同一 pytest 与 JUnit 入口。Windows 按文件并行，托管 Linux 的普通阶段按 PostgreSQL 依赖并行，其他 Linux 本地运行使用单进程。默认 ``full``。

.PARAMETER TestResourceProfile
``all`` 不按资源排除测试；``portable`` 显式排除 PostgreSQL 依赖并输出精确清单。轻量报告须按清单核对同一干净提交在对应资源环境中的实际执行结果，不能单独证明完整验收。

.PARAMETER ProvisionCiPostgres
仅供 GitHub 托管 Linux 运行器先运行不依赖 PostgreSQL 且不属于 release 的 root 边界，再创建和回收本轮独占 PostgreSQL 测试集群。普通阶段保留其余全部节点；依赖额外权限与宿主资源的跳过仍须单独验收。

.OUTPUTS
None。脚本通过进程退出码报告结果；任一门禁失败时为非零。
#>
[CmdletBinding()]
param(
  [string]$EvidenceRoot,
  [ValidateNotNullOrEmpty()]
  [string]$OfflineWheelhouse,
  [ValidateSet('full', 'none')]
  [string]$TestCoverageMode = 'full',
  [ValidateSet('all', 'portable')]
  [string]$TestResourceProfile = 'all',
  [switch]$ProvisionCiPostgres
)

$initialProcessEnvironment = [System.Collections.Generic.Dictionary[string, string]]::new(
  [System.StringComparer]::Ordinal
)
foreach ($entry in [System.Environment]::GetEnvironmentVariables(
    [System.EnvironmentVariableTarget]::Process
  ).GetEnumerator()) {
  $initialProcessEnvironment.Add([string]$entry.Key, [string]$entry.Value)
}
$initialConsoleOutputEncoding = [Console]::OutputEncoding
$initialConsoleInputEncoding = [Console]::InputEncoding
$initialPipelineOutputEncoding = $OutputEncoding

try {
$ErrorActionPreference = 'Stop'
$utf8NoBom = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = $utf8NoBom
[Console]::InputEncoding = $utf8NoBom
$OutputEncoding = $utf8NoBom
# Windows runner 的默认代码页不稳定，统一固定 Python 子进程的文本编码。
$env:PYTHONIOENCODING = 'utf-8'
$env:PYTHONUTF8 = '1'
$RepoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
. (Join-Path $PSScriptRoot 'common\validation_evidence.ps1')
. (Join-Path $PSScriptRoot 'common\mypy_validation_cache.ps1')
. (Join-Path $PSScriptRoot 'common\validation_environment.ps1')
. (Join-Path $PSScriptRoot 'common\validation_summary.ps1')
. (Join-Path $PSScriptRoot 'common\backend_dependencies.ps1')
. (Join-Path $PSScriptRoot 'common\npm_validation.ps1')
# 共享边界默认拒绝执行覆盖，保留 registry、认证、代理、TLS、离线与 cache 等供应配置。
Clear-ValidationExecutionOverrides
if ($TestResourceProfile -ne 'all' -and $ProvisionCiPostgres) {
  throw '本地轻量资源分工不用于远端 CI。'
}
if ($ProvisionCiPostgres) {
  if (
    -not $IsLinux -or $env:GITHUB_ACTIONS -cne 'true' -or $env:RUNNER_ENVIRONMENT -cne 'github-hosted' -or
    [string]::IsNullOrWhiteSpace($env:RUNNER_TEMP) -or
    $env:GITHUB_RUN_ID -notmatch '^[1-9][0-9]*$' -or $env:GITHUB_RUN_ATTEMPT -notmatch '^[1-9][0-9]*$' -or
    -not [string]::IsNullOrWhiteSpace($env:LYRAFLOCK_TEST_POSTGRES_BINDINGS)
  ) {
    throw 'CI PostgreSQL 需要独立的 Linux 运行身份和未占用的测试绑定。'
  }
}

$ValidationRoot = New-ValidationEvidenceRoot `
  -RequestedPath $EvidenceRoot `
  -WasSpecified $PSBoundParameters.ContainsKey('EvidenceRoot')
Write-Host ("[证据] 验证产物目录: {0}" -f $ValidationRoot)
$script:ValidationStarted = [System.Diagnostics.Stopwatch]::StartNew()

$previousModuleAutoLoadingPreference = Microsoft.PowerShell.Utility\Get-Variable `
  -Name PSModuleAutoLoadingPreference `
  -Scope Local `
  -ErrorAction SilentlyContinue
$hadModuleAutoLoadingPreference = $null -ne $previousModuleAutoLoadingPreference
$previousModuleAutoLoadingPreferenceValue = if ($hadModuleAutoLoadingPreference) {
  $previousModuleAutoLoadingPreference.Value
}
else {
  $null
}
try {
  # 准入只解析 PATH 中的 Python 可执行文件，不触发同名 PowerShell 模块导入。
  $PSModuleAutoLoadingPreference = 'None'
  $PythonBootstrapCommand = @(Get-Command python -CommandType Application -ErrorAction SilentlyContinue)[0]
}
finally {
  if ($hadModuleAutoLoadingPreference) {
    $PSModuleAutoLoadingPreference = $previousModuleAutoLoadingPreferenceValue
  }
  else {
    Microsoft.PowerShell.Utility\Remove-Variable `
      -Name PSModuleAutoLoadingPreference `
      -Scope Local `
      -ErrorAction SilentlyContinue
  }
}
if (-not $PythonBootstrapCommand) {
  throw '本地准出需要资产执行环境中的 Python 标准库入口。'
}
$script:ValidationSourceIdentity = Get-ValidationSourceIdentity
if ($env:GITHUB_ACTIONS -eq 'true') {
  if ([string]::IsNullOrWhiteSpace($env:GITHUB_SHA)) {
    throw 'GitHub Actions 准出缺少 GITHUB_SHA，无法绑定 pushed HEAD。'
  }
  if ($script:ValidationSourceIdentity.commit -cne $env:GITHUB_SHA.Trim()) {
    throw 'GitHub Actions 准出工作树 HEAD 与 GITHUB_SHA 不一致。'
  }
  Write-Host '[通过] GitHub pushed HEAD 身份'
}
$setupJson = @(
  Invoke-RepositoryBootstrapPython -PythonPath $PythonBootstrapCommand.Path -Module 'scripts.validation_setup'
)
if ($setupJson.Count -ne 1) { throw '本地验证启动配置读取结果不唯一。' }
$setup = $setupJson[0] | ConvertFrom-Json
$ToolchainVersions = $setup.toolchain
$UvCommandPath = (Get-Command uv -ErrorAction Stop).Path
$RepositoryUvRunPrefix = @(
  $UvCommandPath,
  'run',
  '--project',
  $RepoRoot,
  '--frozen',
  '--no-python-downloads'
)
$RepositoryPythonPathRoots = @(
  $setup.pythonpath | ForEach-Object {
    [System.IO.Path]::GetFullPath((Join-Path $RepoRoot ([string]$_)))
  }
)
$WorkbenchWebRoot = [string]$setup.frontends.'frontend/workbench'
$PythonCoverageJson = Join-Path $ValidationRoot 'python-coverage.json'
$env:COVERAGE_FILE = Join-Path $ValidationRoot 'python-coverage.data'
if ($ProvisionCiPostgres) {
  # CI 从锁定环境读取已有字节码，禁止测试进程向源码或工具资产写入缓存。
  $env:PYTHONDONTWRITEBYTECODE = '1'
} else {
  $env:PYTHONPYCACHEPREFIX = Join-Path $ValidationRoot 'python-bytecode'
}
$env:PYTHONNOUSERSITE = '1'
$env:PYTHONSAFEPATH = '1'
$RuffCacheRoot = Join-Path $ValidationRoot 'ruff-cache'
$PytestCacheRoot = Join-Path $ValidationRoot 'pytest-cache'
$ImportLinterCacheRoot = Join-Path $ValidationRoot 'import-linter-cache'
$ValidationSummaryJson = Join-Path $ValidationRoot 'validation-summary.json'
$script:ValidationExitCode = 0
$script:ValidationGateResults = [System.Collections.Generic.List[object]]::new()
$script:ValidationStageResults = [System.Collections.Generic.List[object]]::new()

<#
.SYNOPSIS
执行一个彼此独立的准出命令；失败只记录，不阻断其他独立门禁。

.OUTPUTS
System.Boolean。通过返回 true，失败返回 false。

.NOTES
标准输出直接写 Host，避免与唯一布尔返回值混入同一 PowerShell 管道。
#>
function Invoke-ValidationGate {
  param(
    [string]$Label,
    [string[]]$Command
  )

  Write-Host ("[执行] {0}" -f $Label)
  $stopwatch = [System.Diagnostics.Stopwatch]::StartNew()
  $executable = $Command[0]
  $arguments = @()
  if ($Command.Count -gt 1) {
    $arguments = $Command[1..($Command.Count - 1)]
  }
  & $executable @arguments | Out-Host
  $stopwatch.Stop()
  $durationMilliseconds = [long]$stopwatch.ElapsedMilliseconds
  $exitCode = $LASTEXITCODE
  if ($null -eq $exitCode) {
    $exitCode = if ($?) { 0 } else { 1 }
  }
  if ($exitCode -ne 0) {
    Add-ValidationGateResult -Label $Label -Status 'failed' -ExitCode $exitCode -Detail (
      "进程退出码 {0}" -f $exitCode
    ) -DurationMilliseconds $durationMilliseconds
    Write-Host ("[失败] {0}，退出码 {1}，耗时 {2} ms" -f $Label, $exitCode, $durationMilliseconds)
    return $false
  }
  Add-ValidationGateResult -Label $Label -Status 'passed' -ExitCode 0 -Detail $null `
    -DurationMilliseconds $durationMilliseconds
  Write-Host ("[通过] {0}，耗时 {1} ms" -f $Label, $durationMilliseconds)
  return $true
}

<#
.SYNOPSIS
记录因前置产物不可用而未执行的依赖型门禁。
#>
function Add-SkippedValidationGate {
  param(
    [string]$Label,
    [string]$Reason
  )

  Add-ValidationGateResult -Label $Label -Status 'skipped' -ExitCode $null -Detail $Reason `
    -DurationMilliseconds $null
  Write-Host ("[跳过] {0}：{1}" -f $Label, $Reason)
}

<#
.SYNOPSIS
按稳定顺序记录同一前置失败阻断的一组后续门禁。
#>
function Add-SkippedValidationGates {
  param(
    [string[]]$Labels,
    [string]$Reason
  )

  foreach ($label in $Labels) {
    Add-SkippedValidationGate -Label $label -Reason $Reason
  }
}

<#
.SYNOPSIS
由独立锁持有 helper 执行业务页面的唯一完整验证实现。
#>
function Invoke-FrontendValidationHelper {
  $helperPath = Join-Path $RepoRoot 'scripts\common\invoke_frontend_validation.ps1'
  $helperItem = Get-Item -LiteralPath $helperPath -Force
  if (
    $helperItem.PSIsContainer -or
    ($helperItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0
  ) {
    throw '前端验证 helper 必须是仓库内无链接普通文件。'
  }
  $processPath = (Get-Process -Id $PID).Path
  if ([string]::IsNullOrWhiteSpace($processPath)) {
    throw '无法解析当前 PowerShell 进程路径。'
  }
  Write-Host '[执行] 前端独立锁持有验证'
  $helperArguments = @(
    '-ExpectedNodeVersion',
    [string]$ToolchainVersions.node,
    '-ExpectedNpmVersion',
    [string]$ToolchainVersions.npm,
    '-WorkbenchWebRoot',
    $WorkbenchWebRoot,
    '-EvidenceRoot',
    $ValidationRoot,
    '-ParentNpmDependencyLeaseHeld'
  )
  $exitCode = Invoke-SynchronousValidationHelperProcess `
    -ExecutablePath $processPath `
    -HelperPath $helperItem.FullName `
    -WorkingDirectory $RepoRoot `
    -Arguments $helperArguments
  if ($exitCode -ne 0) {
    throw ("前端独立锁持有验证，退出码 {0}" -f $exitCode)
  }
  Write-Host '[通过] 前端独立锁持有验证'
}

$env:PYTHONPATH = [string]::Join(
  [System.IO.Path]::PathSeparator,
  $RepositoryPythonPathRoots
)
$ruffCheck = Get-RepositoryUvRunCommand -NoSync -CommandArguments @(
  'ruff', 'check', '--cache-dir', $RuffCacheRoot, '.'
)
$coverageReportCheck = Get-RepositoryUvRunCommand -NoSync -CommandArguments @(
  'python', '-m', 'scripts.governance.check_coverage_report',
  '--coverage-json', $PythonCoverageJson
)
$importLinterCheck = Get-RepositoryUvRunCommand -NoSync -CommandArguments @(
  'lint-imports', '--config', '.importlinter', '--cache-dir', $ImportLinterCacheRoot
)

$ciPostgresStarted = $false
$ciPostgresRoot = $null
$enteredRepository = $false
try {
  Push-Location -LiteralPath $RepoRoot -ErrorAction Stop
  $enteredRepository = $true
  Write-Host '[执行] 后端运行时版本'
  Test-BackendTooling
  Write-Host '[通过] 后端运行时版本'
  $backendPreparationClock = [System.Diagnostics.Stopwatch]::StartNew()
  $backendPreparationStatus = 'failed'
  try {
    Initialize-BackendDependencies -RepositoryRoot $RepoRoot -UvPath $UvCommandPath `
      -RequirementsPath (Join-Path $ValidationRoot 'backend-requirements.txt') `
      -PythonPath $PythonBootstrapCommand.Path `
      -PythonVersion $ToolchainVersions.python -Extras $setup.extras -Groups $setup.groups `
      -OfflineWheelhouse $OfflineWheelhouse -CompileBytecode:$ProvisionCiPostgres -CommandRunner {
        param($Label, $Command)
        Invoke-CheckedCommand -Label $Label -Command $Command
      }
    $backendPreparationStatus = 'passed'
  } finally {
    $backendPreparationClock.Stop()
    Add-ValidationStageResult -Label '后端依赖准备' -Status $backendPreparationStatus `
      -DurationMilliseconds ([long]$backendPreparationClock.ElapsedMilliseconds)
  }

  $pytestBehaviorArguments = @(
    '--disable-plugin-autoload',
    '--assert=plain',
    # 随本轮独占证据目录管理临时文件，避免平台用户名改变部署路径测试的输入。
    '--basetemp', (Join-Path $ValidationRoot 'pytest-tmp'),
    '-p', 'anyio.pytest_plugin',
    '-p', 'pytest_timeout',
    '--durations=40',
    '--durations-min=0.25',
    '--maxfail=1'
    '--local-test-resources', $(if ($ProvisionCiPostgres) { 'ci-user' } else { $TestResourceProfile }),
    '--local-test-resource-report', (Join-Path $ValidationRoot 'test-resources.json')
  )
  if ($ProvisionCiPostgres) {
    # 两个本地进程按资源需求分工。main 持有本轮数据库绑定，portable 执行其余普通用例。
    $pytestBehaviorArguments += @('-p', 'xdist.plugin', '--dist=each', '--tx=popen//id=main',
      '--tx=popen//id=portable', '--max-worker-restart=0')
  } elseif ($IsWindows) {
    $pytestBehaviorArguments += @('-p', 'xdist.plugin', '-n', '2', '--dist=loadfile', '--max-worker-restart=0')
  }
  $pytestJunitPath = Join-Path $ValidationRoot 'pytest-junit.xml'
  $pytestArguments = @('pytest') + $pytestBehaviorArguments + @(
    '-o', ("cache_dir={0}" -f $PytestCacheRoot),
    "--junitxml=$pytestJunitPath"
  )
  if ($TestCoverageMode -eq 'full') {
    # pytest-cov 只读取产品覆盖范围；安全出站与依赖边界仍扫描完整运行时根。
    $coverageTargets = @(
      Invoke-ValidationCommandCore -Label '读取覆盖率采集目标失败' -Command (
        Get-RepositoryUvRunCommand -NoSync -CommandArguments @(
          'python', '-m', 'scripts.common.validation_targets', '--coverage'
        )
      )
    )
    $pytestArguments += @('-p', 'pytest_cov.plugin')
    $pytestArguments += @($coverageTargets | ForEach-Object { "--cov={0}" -f $_ })
    $pytestArguments += '--cov-branch'
    $pytestArguments += "--cov-report=json:$PythonCoverageJson"
    if ($ProvisionCiPostgres) { $pytestArguments += '--cov-append' }
  }
  $pytestCheck = Get-RepositoryUvRunCommand -NoSync -CommandArguments $pytestArguments
  $postPytestGates = [ordered]@{
    '网络访问边界' = 'scripts.governance.check_network_client_boundary'
    '工作台接口与权限边界' = 'scripts.contracts.verify_workbench'
    '公开面闭包' = 'scripts.governance.check_public_surface'
    '敏感内容泄露' = 'scripts.governance.check_sensitive_content'
  }
  $deferredValidationGateLabels = @(
    'pytest 所选资源测试',
    'Python 覆盖率报告完整性'
  ) + @($postPytestGates.Keys) + @('前端独立锁持有验证')
  if ($ProvisionCiPostgres) {
    $deferredValidationGateLabels = @('CI 特权宿主边界测试') + $deferredValidationGateLabels
  }

  # 第一相位执行低成本、高反馈价值的静态与仓库一致性门禁；失败后不进入高成本 pytest。
  $fastGateResults = @(
    Invoke-ValidationGate -Label '发布身份派生产物' -Command (
      Get-RepositoryUvRunCommand -NoSync -CommandArguments @('python', '-m', 'scripts.release.sync_identity', '--check')
    )
    Invoke-ValidationGate -Label '供应链锁定值' -Command (
      Get-RepositoryUvRunCommand -NoSync -CommandArguments @('python', '-m', 'scripts.release.supply_chain', '--check')
    )
    Invoke-ValidationGate -Label 'ruff 静态检查' -Command $ruffCheck
    Invoke-ValidationGate -Label 'Python 类型逃逸策略' -Command (
      Get-RepositoryUvRunCommand -NoSync -CommandArguments @('python', '-m', 'scripts.governance.check_type_escape_policy')
    )
  )
  # 先核对生成物与文档一致性，再执行行为测试，确保测试基于一致的输入。
  $fastGateResults += Invoke-ValidationGate -Label 'README 仓库职责导航' -Command (
    Get-RepositoryUvRunCommand -NoSync -CommandArguments @(
      'python', '-m', 'scripts.docs.sync_repository_responsibilities', '--check'
    )
  )
  $fastGateResults += Invoke-ValidationGate -Label '知识库嵌入模型、分词器和索引身份' -Command (
    Get-RepositoryUvRunCommand -NoSync -CommandArguments @('python', '-m', 'scripts.docs.knowledge_base.sync_embedding', '--check')
  )
  $fastGateResults += Invoke-ValidationGate -Label '知识库发布版本合同检查' -Command (
    Get-RepositoryUvRunCommand -NoSync -CommandArguments @('python', '-m', 'scripts.docs.knowledge_base.check_contracts')
  )
  $fastGateResults += Invoke-ValidationGate -Label 'Markdown 本地链接' -Command (
    Get-RepositoryUvRunCommand -NoSync -CommandArguments @('python', '-m', 'scripts.docs.check_document_links')
  )
  $fastGateResults += Invoke-ValidationGate -Label '配置参考派生产物' -Command (
    Get-RepositoryUvRunCommand -NoSync -CommandArguments @(
      'python', '-m', 'scripts.docs.sync_configuration_reference', '--check'
    )
  )
  $fastGateResults += Invoke-ValidationGate -Label 'Operator CLI 命令参考' -Command (
    Get-RepositoryUvRunCommand -NoSync -CommandArguments @(
      'python', '-m', 'scripts.docs.sync_operator_cli_reference', '--check'
    )
  )
  $fastGateResults += Invoke-ValidationGate -Label '数据库对象说明参考' -Command (
    Get-RepositoryUvRunCommand -NoSync -CommandArguments @(
      'python', '-m', 'scripts.docs.sync_database_descriptions', '--check'
    )
  )
  $fastGateResults += Invoke-ValidationGate -Label 'Settings 部署投影' -Command (
    Get-RepositoryUvRunCommand -NoSync -CommandArguments @(
      'python', '-m', 'scripts.release.sync_runtime_configuration_deployment', '--check'
    )
  )
  if ($fastGateResults -contains $false) {
    Add-SkippedValidationGates -Labels @('mypy 类型检查', 'import-linter 依赖边界') -Reason (
      '前置静态或文档检查失败；先修复已报告的问题，避免本轮无效的全量分析。'
    )
  } else {
    $mypyCacheLease = Enter-MypyValidationCache -RepositoryRoot $RepoRoot `
      -PythonVersion $ToolchainVersions.python
    try {
      # 物理目标从布局派生；解析器同时核对 import-linter 根的包集。
      $mypyCheck = (Get-RepositoryUvRunCommand -NoSync -CommandArguments @(
        'mypy', '--cache-dir', $mypyCacheLease.CacheDirectory
      )) + @(
        Invoke-ValidationCommandCore -Label '读取 mypy 检查目标失败' -Command (
          Get-RepositoryUvRunCommand -NoSync -CommandArguments @(
            'python', '-m', 'scripts.common.validation_targets', '--mypy'
          )
        )
      )
      $fastGateResults += Invoke-ValidationGate -Label 'mypy 类型检查' -Command $mypyCheck
    } finally {
      Exit-MypyValidationCache -Lease $mypyCacheLease
    }
    $fastGateResults += Invoke-ValidationGate -Label 'import-linter 依赖边界' -Command $importLinterCheck
  }

  $fastPhasePassed = -not ($fastGateResults -contains $false)

  if (-not $fastPhasePassed) {
    Add-SkippedValidationGates -Labels $deferredValidationGateLabels -Reason (
      '快速静态门禁未通过；高成本行为、治理与前端验证延后到静态闭合后的下一轮。'
    )
  } else {
  # 从合同依赖重建到前端消费结束保持同一仓库 npm 依赖树所有权，阻断并发 npm ci 与读取竞争。
  $npmDependencyLease = Enter-NpmDependencyTreeLease -RepositoryRoot $RepoRoot
  try {
  $nodeCommand = Get-Command node -ErrorAction SilentlyContinue
  if (-not $nodeCommand) {
    throw ("工作台构建需要 Node.js {0}，但资产执行环境未提供 node。" -f $ToolchainVersions.node)
  }
  $nodeVersion = Get-NativeToolVersion -CommandPath $nodeCommand.Path -Label 'Node.js'
  if ($nodeVersion -ne "v$($ToolchainVersions.node)") {
    throw ("工作台构建需要 Node.js v{0}，当前版本为 {1}。" -f $ToolchainVersions.node, $nodeVersion)
  }
  $npmPath = Get-NpmValidationCommandPath
  $npmVersion = Get-NativeToolVersion -CommandPath $npmPath -Label 'npm'
  if ($npmVersion -ne $ToolchainVersions.npm) {
    throw ("工作台构建需要 npm {0}，当前版本为 {1}。" -f $ToolchainVersions.npm, $npmVersion)
  }
  # 前端报告合同先闭合，避免完整 Python 测试结束后才发现报告不可交付。
  $frontendPassed = $false
  $frontendStopwatch = [System.Diagnostics.Stopwatch]::StartNew()
  try {
    Invoke-FrontendValidationHelper
    $frontendPassed = $true
    $frontendStopwatch.Stop()
    Add-ValidationGateResult -Label '前端独立锁持有验证' -Status 'passed' -ExitCode 0 -Detail $null `
      -DurationMilliseconds ([long]$frontendStopwatch.ElapsedMilliseconds)
  } catch {
    $frontendStopwatch.Stop()
    Add-ValidationGateResult -Label '前端独立锁持有验证' -Status 'failed' -ExitCode 1 `
      -Detail $_.Exception.Message -DurationMilliseconds ([long]$frontendStopwatch.ElapsedMilliseconds)
    Write-Host ("[失败] 前端独立锁持有验证：{0}" -f $_.Exception.Message)
  }
  if (-not $frontendPassed) {
    Add-SkippedValidationGates -Labels @($deferredValidationGateLabels | Where-Object {
      $_ -ne '前端独立锁持有验证'
    }) -Reason '前端验证或证据未通过；高成本测试和后置治理未启动。'
  } else {
  # 先验证必须使用 root 的宿主与凭据发布边界；普通 pytest 保持非 root 以验证服务身份。
  $ciPrivilegedPassed = $true
  if ($ProvisionCiPostgres) {
    $privilegedJunit = Join-Path $ValidationRoot 'pytest-privileged-junit.xml'
    # 安装边界会核对全部祖先；runner 家目录即使叶节点属于 root 也不是特权测试根。
    $privilegedRoot = [string](& /usr/bin/sudo --non-interactive /usr/bin/mktemp --directory (
      "/var/lib/lyraflock-ci-pytest-$($env:GITHUB_RUN_ID)-$($env:GITHUB_RUN_ATTEMPT)-XXXXXXXXXX"
    ))
    if (
      $LASTEXITCODE -ne 0 -or
      $privilegedRoot -cnotmatch "^/var/lib/lyraflock-ci-pytest-$($env:GITHUB_RUN_ID)-$($env:GITHUB_RUN_ATTEMPT)-[A-Za-z0-9]{10}$"
    ) {
      throw 'CI 特权测试独占目录创建失败。'
    }
    $privilegedRootIdentity = [string](& /usr/bin/sudo --non-interactive /usr/bin/stat '--format=%d:%i:%u' -- $privilegedRoot)
    if ($LASTEXITCODE -ne 0 -or $privilegedRootIdentity -cnotmatch '^[0-9]+:[1-9][0-9]*:0$') {
      throw 'CI 特权测试独占目录身份不可验证。'
    }
    try {
      Invoke-CheckedCommand -Label '准备 CI 特权测试运行环境' -Command @(
        '/usr/bin/sudo', '--non-interactive', '/usr/bin/env',
        "PYTHONPATH=$env:PYTHONPATH", 'PYTHONDONTWRITEBYTECODE=1', 'PYTHONNOUSERSITE=1',
        (Join-Path $RepoRoot '.venv/bin/python'), '-P', '-B', '-m', 'tests.ci_privileged', '--root', $privilegedRoot
      )
      $privilegedArguments = @(
        '/usr/bin/sudo', '--non-interactive', '/usr/bin/env',
        "PYTHONPATH=$env:PYTHONPATH", 'PYTHONDONTWRITEBYTECODE=1', 'PYTHONNOUSERSITE=1',
        'PYTHONUTF8=1', 'PYTHONIOENCODING=utf-8',
        "COVERAGE_FILE=$env:COVERAGE_FILE", (Join-Path $privilegedRoot 'venv/bin/python'), '-P', '-B', '-m', 'pytest',
        '--disable-plugin-autoload', '--assert=plain', '-p', 'anyio.pytest_plugin', '-p', 'pytest_timeout',
        '--basetemp', (Join-Path $privilegedRoot 'pytest'),
        '-o', ("cache_dir={0}" -f (Join-Path $privilegedRoot 'cache')),
        '--maxfail=1', "--junitxml=$privilegedJunit", '--local-test-resources', 'ci-root'
      )
      if ($TestCoverageMode -eq 'full') {
        $privilegedArguments += @('-p', 'pytest_cov.plugin')
        # 特权阶段只采集包目录；根级入口模块由普通阶段采集。
        $privilegedArguments += @(
          $coverageTargets | Where-Object { [System.IO.Path]::IsPathFullyQualified($_) } |
            ForEach-Object { "--cov={0}" -f $_ }
        )
        $privilegedArguments += @('--cov-branch', '--cov-report=')
      }
      $ciPrivilegedPassed = Invoke-ValidationGate -Label 'CI 特权宿主边界测试' -Command $privilegedArguments
      # 只归还本轮报告和覆盖率数据，供非 root 进程继续消费；不改测试目录或其他文件。
      $runnerUid = [string](& /usr/bin/id -u)
      $runnerGid = [string](& /usr/bin/id -g)
      if ($runnerUid -notmatch '^[1-9][0-9]*$' -or $runnerGid -notmatch '^[0-9]+$') {
        throw 'CI 运行用户身份非法。'
      }
      foreach ($path in @($privilegedJunit, $env:COVERAGE_FILE)) {
        if (Test-Path -LiteralPath $path -PathType Leaf) {
          Invoke-ValidationCommandCore -Announce -RecordValidationExitCode:($script:ValidationExitCode -eq 0) `
            -Label '归还 CI 特权测试证据' -Command @(
            '/usr/bin/sudo', '--non-interactive', '/usr/bin/chown', '--no-dereference',
            "${runnerUid}:${runnerGid}", '--', $path
          )
        }
      }
      if ($ciPrivilegedPassed) {
        $privilegedEvidenceCode = @'
import sys
from pathlib import Path
from scripts.common.junit_evidence import load_junit_evidence
cases = load_junit_evidence(Path(sys.argv[1])).cases
if any(case.outcome != "passed" for case in cases):
    raise SystemExit("CI 特权宿主测试必须全部实际通过")
'@
        Invoke-CheckedCommand -Label '核验 CI 特权测试证据' -Command (
          Get-RepositoryUvRunCommand -NoSync -CommandArguments @('python', '-c', $privilegedEvidenceCode, $privilegedJunit)
        )
      }
    } finally {
      try {
        $privilegedCleanupCode = @'
import sys
from pathlib import Path
from deploy.control_plane.local_io import _safe_remove_tree
root = Path(sys.argv[1])
metadata = root.lstat()
if f"{metadata.st_dev}:{metadata.st_ino}:{metadata.st_uid}" != sys.argv[2]:
    raise ValueError("CI 特权测试目录身份已改变，保留现场")
_safe_remove_tree(root, Path(sys.argv[3]))
'@
        Invoke-ValidationCommandCore -Announce -Label '回收 CI 特权测试运行环境' -Command @(
          '/usr/bin/sudo', '--non-interactive', '/usr/bin/env',
          "PYTHONPATH=$env:PYTHONPATH", 'PYTHONDONTWRITEBYTECODE=1', 'PYTHONNOUSERSITE=1',
          (Join-Path $RepoRoot '.venv/bin/python'), '-P', '-B', '-c', $privilegedCleanupCode,
          $privilegedRoot, $privilegedRootIdentity, '/var/lib'
        )
      } catch {
        $ciPrivilegedPassed = $false
        Add-ValidationGateResult -Label 'CI 特权测试资源回收' -Status 'failed' -ExitCode 1 `
          -Detail $_.Exception.Message -DurationMilliseconds $null
        Write-Host ("[失败] CI 特权测试资源回收：{0}" -f $_.Exception.Message)
      }
    }
  }

  # 静态及特权边界通过后才创建数据库，避免失败回合消耗镜像与集群资源。
  if ($ProvisionCiPostgres -and $ciPrivilegedPassed) {
    $ciPostgresRoot = Join-Path $env:RUNNER_TEMP "lyraflock-test-postgres-$($env:GITHUB_RUN_ID)-$($env:GITHUB_RUN_ATTEMPT)"
    Invoke-CheckedCommand -Label '创建 CI 专属 PostgreSQL 测试集群' -Command (
      Get-RepositoryUvRunCommand -NoSync -CommandArguments @(
        'python', '-B', '-m', 'tests.ci_postgres', 'start', '--root', $ciPostgresRoot
      )
    )
    $ciPostgresStarted = $true
    $env:LYRAFLOCK_TEST_POSTGRES_BINDINGS = Join-Path $ciPostgresRoot 'test-bindings.json'
  }

  # 第二相位执行所选资源范围的 pytest 节点；失败后跳过依赖完整结果的验证。
  $pytestPassed = $false
  if ($ciPrivilegedPassed) {
    $pytestPassed = Invoke-ValidationGate -Label 'pytest 所选资源测试' -Command $pytestCheck
  } else {
    Add-SkippedValidationGate -Label 'pytest 所选资源测试' -Reason 'CI 特权宿主边界测试未通过'
  }
  if ($pytestPassed) {
    $coverageEvidencePassed = $true
    if ($TestCoverageMode -eq 'full') {
      $coverageEvidencePassed = Invoke-ValidationGate -Label 'Python 覆盖率报告完整性' -Command $coverageReportCheck
    } else {
      Add-SkippedValidationGate -Label 'Python 覆盖率报告完整性' -Reason (
        'TestCoverageMode=none；本轮不采集覆盖率，实际执行结果以 pytest-junit.xml 为准。'
      )
    }
    if ($coverageEvidencePassed) {
    # 所选 pytest 范围与证据通过后顺序执行高成本治理；首个失败后将剩余项记为跳过。
    $postPytestPassed = $true
    foreach ($gate in $postPytestGates.GetEnumerator()) {
      if ($postPytestPassed) {
        $postPytestPassed = Invoke-ValidationGate -Label $gate.Key -Command (
          Get-RepositoryUvRunCommand -NoSync -CommandArguments @('python', '-m', $gate.Value)
        )
      } else {
        Add-SkippedValidationGate -Label $gate.Key -Reason '后置治理已失败；修复已报告的问题后再继续。'
      }
    }

    } else {
      Add-SkippedValidationGates -Labels @($postPytestGates.Keys) -Reason (
        '覆盖率证据未通过；后置治理延后到证据闭合后的下一轮。'
      )
    }
  } else {
    $testFailure = if ($ciPrivilegedPassed) { 'pytest 未通过' } else { 'CI 特权宿主边界测试未通过' }
    Add-SkippedValidationGate -Label 'Python 覆盖率报告完整性' -Reason "$testFailure，coverage 证据不具备准出资格"
    Add-SkippedValidationGates -Labels @($postPytestGates.Keys) -Reason (
      "$testFailure；后置治理延后到测试闭合后的下一轮。"
    )
  }
  }
  } finally {
    Exit-NpmDependencyTreeLease -Lease $npmDependencyLease
  }
  }
} catch {
  if ($script:ValidationExitCode -eq 0) {
    $script:ValidationExitCode = 1
  }
  Add-ValidationGateResult -Label '准出基础设施' -Status 'failed' -ExitCode $script:ValidationExitCode `
    -Detail $_.Exception.Message -DurationMilliseconds $null
  Write-Host ("[失败] 准出基础设施：{0}" -f $_.Exception.Message)
} finally {
  if ($ciPostgresStarted) {
    try {
      Invoke-ValidationCommandCore -Announce -Label '回收 CI 专属 PostgreSQL 测试集群' -Command (
        Get-RepositoryUvRunCommand -NoSync -CommandArguments @(
          'python', '-B', '-m', 'tests.ci_postgres', 'stop', '--root', $ciPostgresRoot
        )
      )
    } catch {
      Add-ValidationGateResult -Label 'CI PostgreSQL 资源回收' -Status 'failed' -ExitCode 1 `
        -Detail $_.Exception.Message -DurationMilliseconds $null
      Write-Host ("[失败] CI PostgreSQL 资源回收：{0}" -f $_.Exception.Message)
    }
  }
  try {
    Write-ValidationSummary
  } catch {
    if ($script:ValidationExitCode -eq 0) {
      $script:ValidationExitCode = 1
    }
    Write-Host ("[失败] 准出摘要写入失败：{0}" -f $_.Exception.Message)
  }
  if ($enteredRepository) { Pop-Location }
}
} finally {
  try {
    $currentProcessEnvironment = [System.Environment]::GetEnvironmentVariables(
      [System.EnvironmentVariableTarget]::Process
    )
    foreach ($entry in $currentProcessEnvironment.GetEnumerator()) {
      $name = [string]$entry.Key
      if (-not $initialProcessEnvironment.ContainsKey($name)) {
        [System.Environment]::SetEnvironmentVariable(
          $name,
          [System.Management.Automation.Language.NullString]::Value,
          [System.EnvironmentVariableTarget]::Process
        )
      }
    }
    foreach ($entry in $initialProcessEnvironment.GetEnumerator()) {
      [System.Environment]::SetEnvironmentVariable(
        $entry.Key,
        $entry.Value,
        [System.EnvironmentVariableTarget]::Process
      )
    }
  } finally {
    try {
      try {
        [Console]::OutputEncoding = $initialConsoleOutputEncoding
      } finally {
        [Console]::InputEncoding = $initialConsoleInputEncoding
      }
    } finally {
      $OutputEncoding = $initialPipelineOutputEncoding
    }
  }
}

exit $script:ValidationExitCode
