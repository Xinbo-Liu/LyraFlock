# 管理仓库验证的执行环境、固定工具链探测与受控命令运行。

function Clear-UvExecutionOverrides {
  $supplyNames = [System.Collections.Generic.HashSet[string]]::new(
    [System.StringComparer]::OrdinalIgnoreCase
  )
  foreach ($name in @(
      'UV_CACHE_DIR',
      'UV_COLOR',
      'UV_DEFAULT_INDEX',
      'UV_EXTRA_INDEX_URL',
      'UV_FIND_LINKS',
      'UV_HTTP_RETRIES',
      'UV_HTTP_TIMEOUT',
      'UV_INDEX',
      'UV_INDEX_STRATEGY',
      'UV_INDEX_URL',
      'UV_INSECURE_HOST',
      'UV_KEYRING_PROVIDER',
      'UV_NATIVE_TLS',
      'UV_NO_PROGRESS',
      'UV_OFFLINE',
      'UV_SYSTEM_CERTS'
    )) {
    $null = $supplyNames.Add($name)
  }
  foreach ($entry in @(
      [System.Environment]::GetEnvironmentVariables(
        [System.EnvironmentVariableTarget]::Process
      ).GetEnumerator()
    )) {
    $name = [string]$entry.Key
    if (
      $name.StartsWith('UV_', [System.StringComparison]::OrdinalIgnoreCase) -and
      -not $supplyNames.Contains($name) -and
      $name -notmatch '^UV_INDEX_[A-Z0-9_]+_(?:PASSWORD|URL|USERNAME)$'
    ) {
      [System.Environment]::SetEnvironmentVariable(
        $name,
        [System.Management.Automation.Language.NullString]::Value,
        [System.EnvironmentVariableTarget]::Process
      )
    }
  }
}

function Clear-ValidationExecutionOverrides {
  foreach ($name in @(
      'COVERAGE_FILE',
      'COVERAGE_PROCESS_START',
      'COVERAGE_PROCESS_CONFIG',
      'COVERAGE_RCFILE',
      'LYRAFLOCK_AGENT_TEST__EVIDENCE_ROOT',
      'LYRAFLOCK_AGENT_TEST__VITEST_JUNIT_OUTPUT',
      'MYPY_CACHE_DIR',
      'MYPYPATH',
      'NODE_ENV',
      'NODE_OPTIONS',
      'NODE_PATH',
      'NPM_CONFIG_NODE_OPTIONS',
      'NPM_CONFIG_SCRIPT_SHELL',
      'PYTHONHOME',
      'PYTHONNOUSERSITE',
      'PYTHONOPTIMIZE',
      'PYTHONPATH',
      'PYTHONPYCACHEPREFIX',
      'PYTHONSAFEPATH',
      'PYTEST_ADDOPTS',
      'PYTEST_DEBUG',
      'PYTEST_DEBUG_FILE',
      'PYTEST_PLUGINS',
      'UPDATE_SNAPSHOT',
      'VIRTUAL_ENV',
      'VITE_USER_NODE_ENV',
      'VITEST_DEBUG_DUMP',
      'VITEST_MAX_WORKERS',
      'VITEST_MODULE_DIRECTORIES'
    )) {
    [System.Environment]::SetEnvironmentVariable(
      $name,
      [System.Management.Automation.Language.NullString]::Value,
      [System.EnvironmentVariableTarget]::Process
    )
  }
  Clear-UvExecutionOverrides
}

function Invoke-SynchronousValidationHelperProcess {
  param(
    [string]$ExecutablePath,
    [string]$HelperPath,
    [string]$WorkingDirectory,
    [string[]]$Arguments
  )

  if (
    -not (Test-FullyQualifiedPath -Path $ExecutablePath) -or
    -not (Test-FullyQualifiedPath -Path $HelperPath) -or
    -not (Test-FullyQualifiedPath -Path $WorkingDirectory)
  ) {
    throw '验证 helper 的 executable、脚本和工作目录必须是绝对路径。'
  }
  Push-Location -LiteralPath $WorkingDirectory -ErrorAction Stop
  try {
    # helper 的正常 stdout 必须继续出现在准出日志，但不能混入本函数唯一返回的整数退出码。
    & $ExecutablePath -NoLogo -NoProfile -NonInteractive -File $HelperPath @Arguments | Out-Host
    $exitCode = $LASTEXITCODE
    if ($null -eq $exitCode) {
      $exitCode = if ($?) { 0 } else { 1 }
    }
    return $exitCode
  } finally {
    # 不建立父进程 job，也不终止 helper；父异常退出时 helper 必须继续持锁等待直属子命令。
    Pop-Location
  }
}

function Invoke-ValidationCommandCore {
  param(
    [string]$Label,
    [string[]]$Command,
    [switch]$Announce,
    [switch]$RecordValidationExitCode
  )

  if ($Announce) {
    Write-Host ("[执行] {0}" -f $Label)
  }
  $executable = $Command[0]
  $arguments = if ($Command.Count -gt 1) { $Command[1..($Command.Count - 1)] } else { @() }
  & $executable @arguments
  $exitCode = $LASTEXITCODE
  if ($null -eq $exitCode) {
    $exitCode = if ($?) { 0 } else { 1 }
  }
  if ($exitCode -ne 0) {
    if ($RecordValidationExitCode) {
      $script:ValidationExitCode = $exitCode
    }
    throw ("{0}，退出码 {1}" -f $Label, $exitCode)
  }
}

<#
.SYNOPSIS
执行一条后端或治理命令并统一检查退出码。

.PARAMETER Label
写入准出日志且用于失败消息的阶段名称。

.PARAMETER Command
可执行文件及其参数组成的字符串数组。

.OUTPUTS
System.Object。外部命令的标准输出保持 PowerShell 原生管道语义。

.NOTES
失败会更新脚本级 ValidationExitCode 并抛出异常，终止后续准出阶段。
#>
function Invoke-CheckedCommand {
  param(
    [string]$Label,
    [string[]]$Command
  )

  Invoke-ValidationCommandCore -Label $Label -Command $Command -Announce -RecordValidationExitCode
}

function Get-NativeToolVersion {
  param(
    [string]$CommandPath,
    [string]$Label
  )

  $output = @(& $CommandPath --version)
  $exitCode = $LASTEXITCODE
  if ($null -eq $exitCode) {
    $exitCode = if ($?) { 0 } else { 1 }
  }
  if ($exitCode -ne 0 -or $output.Count -ne 1) {
    throw ("{0}版本读取失败，退出码 {1}。" -f $Label, $exitCode)
  }
  return ([string]$output[0]).Trim()
}

<#
.SYNOPSIS
从 uv 官方单行版本输出提取精确三段版本。

.PARAMETER VersionOutput
`uv --version` 返回的唯一物理行；允许官方跨平台构建元数据后缀，不允许任意前后缀或额外行。

.OUTPUTS
System.String。无 v 前缀的规范三段版本。
#>
function Get-UvSemanticVersion {
  param(
    [string]$VersionOutput
  )

  $pattern = '\Auv (?<version>(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*))(?: \([0-9A-Za-z._:+/-]+(?: [0-9A-Za-z._:+/-]+)*\))?\z'
  $match = [System.Text.RegularExpressions.Regex]::Match(
    $VersionOutput,
    $pattern,
    [System.Text.RegularExpressions.RegexOptions]::CultureInvariant
  )
  if (-not $match.Success) {
    throw ("uv 版本输出格式不受支持: {0}" -f $VersionOutput)
  }
  return $match.Groups['version'].Value
}

<#
.SYNOPSIS
在可信仓库 bootstrap 路径中执行只依赖标准库的 Python 模块。

.PARAMETER PythonPath
资产执行环境 PATH 中的 Python；bootstrap 只消费其标准库，不启动 uv 或同步环境。

.PARAMETER Module
位于仓库根或正式 src 根内的 bootstrap 模块名。

.PARAMETER Code
脚本内部固定的只读标准库调用；与 Module 二选一，不接受外部代码输入。

.PARAMETER Arguments
原样传给模块或固定代码的只读参数。

.OUTPUTS
System.Object。模块标准输出保持 PowerShell 原生管道语义。

.NOTES
首次读取布局前不能消费调用者遗留的 PYTHONPATH、用户 site 或 sitecustomize。``-P -S -B`` 与
仅含 ``src``、仓库根的临时 PYTHONPATH 共同闭合导入面；函数退出后恢复调用者环境。
#>
function Invoke-RepositoryBootstrapPython {
  param(
    [string]$PythonPath,
    [string]$Module,
    [string]$Code,
    [string[]]$Arguments
  )

  if ([string]::IsNullOrWhiteSpace($PythonPath) -or ([bool]$Module -eq [bool]$Code)) {
    throw '仓库 Python bootstrap 参数非法。'
  }
  $previousEnvironment = @{}
  foreach ($name in 'PYTHONPATH', 'PYTHONNOUSERSITE', 'PYTHONSAFEPATH') {
    $previousEnvironment[$name] = [System.Environment]::GetEnvironmentVariable($name)
  }
  Push-Location -LiteralPath $RepoRoot -ErrorAction Stop
  try {
    $env:PYTHONPATH = [string]::Join(
      [System.IO.Path]::PathSeparator,
      @((Join-Path $RepoRoot 'src'), $RepoRoot)
    )
    $env:PYTHONNOUSERSITE = '1'
    $env:PYTHONSAFEPATH = '1'
    $entryArguments = if ($Module) { @('-m', $Module) } else { @('-c', $Code) }
    $output = @(& $PythonPath -P -S -B @entryArguments @Arguments)
    $exitCode = $LASTEXITCODE
    if ($null -eq $exitCode) {
      $exitCode = if ($?) { 0 } else { 1 }
    }
    if ($exitCode -ne 0) {
      $entry = if ($Module) { "模块 $Module" } else { '固定代码' }
      throw ("仓库 Python 引导执行失败（{0}），退出码 {1}。" -f $entry, $exitCode)
    }
    return $output
  } finally {
    Pop-Location
    foreach ($name in $previousEnvironment.Keys) {
      [System.Environment]::SetEnvironmentVariable(
        $name,
        ($previousEnvironment[$name] ?? [System.Management.Automation.Language.NullString]::Value),
        [System.EnvironmentVariableTarget]::Process
      )
    }
  }
}

<#
.SYNOPSIS
构造绑定当前仓库、冻结锁且禁止隐式下载 Python 的唯一 uv run 命令前缀。

.PARAMETER CommandArguments
传给 uv run 后续工具的逐项参数。

.PARAMETER NoSync
uv 解释器核验和依赖准备后的全部检查均使用此参数；仓库布局初派直接读取 Python 标准库。
#>
function Get-RepositoryUvRunCommand {
  param(
    [string[]]$CommandArguments,
    [switch]$NoSync
  )

  $command = @($RepositoryUvRunPrefix)
  if ($NoSync) {
    $command += '--no-sync'
  }
  return @($command + $CommandArguments)
}

<#
.SYNOPSIS
验证 uv 与已捕获的资产 Python 精确三段版本匹配发布身份。

.OUTPUTS
System.Void。

.NOTES
仅调用两个原生版本查询；准备前不运行 uv run，也不创建或选择项目虚拟环境。
#>
function Test-BackendTooling {
  # Python 与 uv 的精确三段版本均从发布身份读取；本机工具漂移时在执行测试前失败。
  $uvOutput = Get-NativeToolVersion -CommandPath $UvCommandPath -Label 'uv'
  $uvVersion = Get-UvSemanticVersion -VersionOutput $uvOutput
  if ($uvVersion -cne $ToolchainVersions.uv) {
    throw ("后端验证需要 uv {0}，当前输出为 {1}。" -f $ToolchainVersions.uv, $uvOutput)
  }
  $pythonVersionOutput = @(& $PythonBootstrapCommand.Path -I -B -S -c 'import sys; print(*sys.version_info[:3], sep=chr(46))')
  $pythonExitCode = $LASTEXITCODE
  if ($null -eq $pythonExitCode) {
    $pythonExitCode = if ($?) { 0 } else { 1 }
  }
  if ($pythonExitCode -ne 0 -or $pythonVersionOutput.Count -ne 1) {
    throw ("读取已选 Python 版本失败，退出码 {0}。" -f $pythonExitCode)
  }
  $pythonVersion = ([string]$pythonVersionOutput[0]).Trim()
  if ($pythonVersion -ne $ToolchainVersions.python) {
    throw ("后端验证需要 Python {0}，当前版本为 {1}。" -f $ToolchainVersions.python, $pythonVersion)
  }
}
