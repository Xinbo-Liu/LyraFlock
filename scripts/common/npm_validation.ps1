# 为全部受支持前端验证入口提供 npm 环境默认拒绝、唯一固定命令配置与依赖树跨进程 lease。

function Get-NpmValidationCommandPath {
  $npmCommand = Get-Command npm.cmd -ErrorAction SilentlyContinue
  if (-not $npmCommand) {
    $npmCommand = Get-Command npm -ErrorAction SilentlyContinue
  }
  if (-not $npmCommand) {
    throw '当前验证资产未提供 npm 可执行入口。'
  }
  return $npmCommand.Path
}

<#
.SYNOPSIS
非等待取得一个仓库级 npm 验证 lease。

.NOTES
唯一实现同时服务完整准出的依赖树所有权与独立前端 worker 所有权。异常进程会留下系统临时目录
lease，使后续轮次失败关闭；只有确认旧子树归零后才能人工移除对应精确文件。
#>
function Enter-NpmValidationLeaseCore {
  param(
    [string]$RepositoryRoot,
    [string]$MutexNamespace,
    [string]$LeaseFilePrefix,
    [string]$DisplayName,
    [string]$BusyMessage,
    [string]$StaleMessage
  )

  if (
    [string]::IsNullOrWhiteSpace($RepositoryRoot) -or
    [string]::IsNullOrWhiteSpace($MutexNamespace) -or
    [string]::IsNullOrWhiteSpace($LeaseFilePrefix) -or
    [string]::IsNullOrWhiteSpace($DisplayName)
  ) {
    throw 'npm 验证 lease 配置不完整。'
  }
  $resolvedRepositoryRoot = [System.IO.Path]::GetFullPath($RepositoryRoot)
  $runningOnWindows = [System.Environment]::OSVersion.Platform -eq [System.PlatformID]::Win32NT
  $identity = if ($runningOnWindows) { $resolvedRepositoryRoot.ToUpperInvariant() } else { $resolvedRepositoryRoot }
  $algorithm = [System.Security.Cryptography.SHA256]::Create()
  try {
    $digest = [System.BitConverter]::ToString(
      $algorithm.ComputeHash([System.Text.Encoding]::UTF8.GetBytes($identity))
    ).Replace('-', '')
  } finally {
    $algorithm.Dispose()
  }
  $prefix = if ($runningOnWindows) { 'Local\' } else { '' }
  $mutex = [System.Threading.Mutex]::new($false, ("{0}{1}-{2}" -f $prefix, $MutexNamespace, $digest))
  $acquired = $false
  try {
    try {
      $acquired = $mutex.WaitOne(0)
    } catch [System.Threading.AbandonedMutexException] {
      $acquired = $true
    }
    if (-not $acquired) { throw $BusyMessage }
    $leasePath = Join-Path ([System.IO.Path]::GetFullPath([System.IO.Path]::GetTempPath())) ("{0}{1}.lease" -f $LeaseFilePrefix, $digest)
    $leaseToken = [System.Guid]::NewGuid().ToString('N')
    try {
      $leaseStream = [System.IO.File]::Open(
        $leasePath,
        [System.IO.FileMode]::CreateNew,
        [System.IO.FileAccess]::ReadWrite,
        [System.IO.FileShare]::None
      )
    } catch [System.IO.IOException] {
      throw ("{0}: {1}" -f $StaleMessage, $leasePath)
    }
    try {
      $tokenBytes = [System.Text.Encoding]::UTF8.GetBytes($leaseToken)
      $leaseStream.Write($tokenBytes, 0, $tokenBytes.Length)
      $leaseStream.Flush($true)
      if (-not $runningOnWindows) {
        [System.IO.File]::SetUnixFileMode(
          $leasePath,
          [System.IO.UnixFileMode]::UserRead -bor [System.IO.UnixFileMode]::UserWrite
        )
      }
      return [pscustomobject]@{
        Mutex = $mutex
        LeasePath = $leasePath
        LeaseStream = $leaseStream
        LeaseToken = $leaseToken
        DisplayName = $DisplayName
      }
    } catch {
      $leaseStream.Dispose()
      if (Test-Path -LiteralPath $leasePath -PathType Leaf) { Remove-Item -LiteralPath $leasePath -Force }
      throw
    }
  } catch {
    if ($acquired) {
      $mutex.ReleaseMutex()
      $mutex.Dispose()
    } else {
      $mutex.Dispose()
    }
    throw
  }
}

function Exit-NpmValidationLeaseCore {
  param([pscustomobject]$Lease)

  try {
    $Lease.LeaseStream.Dispose()
    $leaseItem = Get-Item -LiteralPath $Lease.LeasePath -Force
    $expectedBytes = [System.Text.Encoding]::UTF8.GetByteCount($Lease.LeaseToken)
    if (
      $leaseItem.PSIsContainer -or
      ($leaseItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0 -or
      $leaseItem.Length -ne $expectedBytes -or
      [System.IO.File]::ReadAllText($Lease.LeasePath) -cne $Lease.LeaseToken
    ) {
      throw ("{0} lease 身份变化，拒绝删除；后续轮次将保持失败关闭。" -f $Lease.DisplayName)
    }
    Remove-Item -LiteralPath $Lease.LeasePath -Force
    if (Test-Path -LiteralPath $Lease.LeasePath) {
      throw ("{0} lease 删除后仍存在；后续轮次将保持失败关闭。" -f $Lease.DisplayName)
    }
  } finally {
    try { $Lease.Mutex.ReleaseMutex() } finally { $Lease.Mutex.Dispose() }
  }
}

function Enter-FrontendValidationMutex {
  param(
    [Parameter(Mandatory = $true)]
    [ValidateNotNullOrEmpty()]
    [string]$RepositoryRoot
  )

  return Enter-NpmValidationLeaseCore -RepositoryRoot $RepositoryRoot -MutexNamespace 'ITSFrontendValidation' -LeaseFilePrefix 'lyraflock-frontend-validation-' -DisplayName '前端验证' -BusyMessage '另一轮完整准出正在使用同一前端依赖树；本轮未修改依赖并立即退出。' -StaleMessage '检测到上一轮异常退出留下的前端验证 lease；确认旧 Node 子树归零后人工移除该精确文件'
}

function Exit-FrontendValidationMutex {
  param([pscustomobject]$Lease)
  Exit-NpmValidationLeaseCore -Lease $Lease
}

function Enter-NpmDependencyTreeLease {
  param([string]$RepositoryRoot)
  return Enter-NpmValidationLeaseCore -RepositoryRoot $RepositoryRoot -MutexNamespace 'ITSNpmDependencyTree' -LeaseFilePrefix 'lyraflock-npm-dependency-tree-' -DisplayName 'npm 依赖树' -BusyMessage '另一轮完整准出正在使用同一 npm 依赖树；本轮未修改依赖并立即退出。' -StaleMessage '检测到上一轮异常退出留下的 npm 依赖树 lease；确认旧准出子树归零后人工移除该精确文件'
}

function Exit-NpmDependencyTreeLease {
  param([pscustomobject]$Lease)
  Exit-NpmValidationLeaseCore -Lease $Lease
}

function Clear-NpmExecutionOverrides {
  $supplyNames = [System.Collections.Generic.HashSet[string]]::new(
    [System.StringComparer]::OrdinalIgnoreCase
  )
  foreach ($name in @(
      'NPM_CONFIG_CACHE',
      'NPM_CONFIG_COLOR',
      'NPM_CONFIG_FETCH_RETRIES',
      'NPM_CONFIG_FETCH_RETRY_FACTOR',
      'NPM_CONFIG_FETCH_RETRY_MAXTIMEOUT',
      'NPM_CONFIG_FETCH_RETRY_MINTIMEOUT',
      'NPM_CONFIG_FETCH_TIMEOUT',
      'NPM_CONFIG_HTTPS_PROXY',
      'NPM_CONFIG_LOCAL_ADDRESS',
      'NPM_CONFIG_LOGLEVEL',
      'NPM_CONFIG_MAXSOCKETS',
      'NPM_CONFIG_OFFLINE',
      'NPM_CONFIG_PREFER_OFFLINE',
      'NPM_CONFIG_PREFER_ONLINE',
      'NPM_CONFIG_PROGRESS',
      'NPM_CONFIG_PROXY',
      'NPM_CONFIG_STRICT_SSL'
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
      $name.StartsWith('NPM_CONFIG_', [System.StringComparison]::OrdinalIgnoreCase) -and
      -not $supplyNames.Contains($name) -and
      $name -notmatch '^NPM_CONFIG_.*(?:AUTH|CA|CAFILE|CERT|KEY|PASSWORD|REGISTRY|TOKEN|USERNAME)$'
    ) {
      [System.Environment]::SetEnvironmentVariable(
        $name,
        [System.Management.Automation.Language.NullString]::Value,
        [System.EnvironmentVariableTarget]::Process
      )
    }
  }
}

function New-NpmValidationContext {
  param([string]$ConfigurationRoot)

  Clear-NpmExecutionOverrides
  $userConfig = Join-Path $ConfigurationRoot 'npm-userconfig'
  $globalConfig = Join-Path $ConfigurationRoot 'npm-globalconfig'
  foreach ($configPath in @($userConfig, $globalConfig)) {
    $stream = [System.IO.File]::Open(
      $configPath,
      [System.IO.FileMode]::CreateNew,
      [System.IO.FileAccess]::Write,
      [System.IO.FileShare]::Read
    )
    $stream.Dispose()
  }
  $runningOnWindows = [System.Environment]::OSVersion.Platform -eq [System.PlatformID]::Win32NT
  $scriptShell = if ($runningOnWindows) {
    Join-Path ([System.Environment]::SystemDirectory) 'cmd.exe'
  } else {
    '/bin/sh'
  }
  if (-not (Test-Path -LiteralPath $scriptShell -PathType Leaf)) {
    throw '无法解析 npm package script 的规范系统 shell。'
  }
  $configuration = [ordered]@{
    'audit' = 'false'
    'bin-links' = 'true'
    'dry-run' = 'false'
    'engine-strict' = 'true'
    'force' = 'false'
    'fund' = 'false'
    'global' = 'false'
    'globalconfig' = $globalConfig
    'ignore-scripts' = 'false'
    'include-workspace-root' = 'false'
    'install-strategy' = 'hoisted'
    'legacy-peer-deps' = 'false'
    'node-options' = ''
    'package-lock' = 'true'
    'package-lock-only' = 'false'
    'script-shell' = $scriptShell
    'strict-peer-deps' = 'false'
    'userconfig' = $userConfig
    'workspaces' = 'false'
  }
  foreach ($entry in $configuration.GetEnumerator()) {
    $environmentName = 'NPM_CONFIG_{0}' -f $entry.Key.Replace('-', '_').ToUpperInvariant()
    [System.Environment]::SetEnvironmentVariable(
      $environmentName,
      [string]$entry.Value,
      [System.EnvironmentVariableTarget]::Process
    )
  }
  return [pscustomobject]@{
    NpmUserConfig = $userConfig
    NpmGlobalConfig = $globalConfig
    CommandConfiguration = [string[]]@(
      $configuration.GetEnumerator() | ForEach-Object { '--{0}={1}' -f $_.Key, $_.Value }
    )
  }
}

function Get-NpmValidationCommand {
  param(
    [string]$NpmPath,
    [pscustomobject]$Context,
    [string[]]$Arguments
  )

  $cacheArguments = @()
  if (-not [string]::IsNullOrWhiteSpace($env:LYRAFLOCK_ASSET_NPM_CACHES)) {
    # 只解释 npm 自身的参数；分隔符之后的参数属于被执行脚本。
    $projectRoot = [string](Get-Location).ProviderPath
    $prefixSeen = $false
    for ($index = 0; $index -lt $Arguments.Count; $index++) {
      $argument = $Arguments[$index]
      if ($argument -ceq '--') { break }
      if ($argument -ceq '--cache' -or $argument.StartsWith('--cache=', [StringComparison]::Ordinal)) {
        throw 'npm 验证缓存只能由已选资产的项目映射决定。'
      }
      if ($argument -ceq '--prefix' -or $argument.StartsWith('--prefix=', [StringComparison]::Ordinal)) {
        if ($prefixSeen) { throw 'npm 验证不接受重复 --prefix。' }
        $prefixSeen = $true
        if ($argument -ceq '--prefix') {
          $index++
          if ($index -ge $Arguments.Count) { throw 'npm --prefix 缺少项目路径。' }
          $projectRoot = $Arguments[$index]
        } else {
          $projectRoot = $argument.Substring('--prefix='.Length)
        }
        if ([string]::IsNullOrWhiteSpace($projectRoot)) { throw 'npm --prefix 项目路径为空。' }
      }
    }
    $projectRoot = [IO.Path]::GetFullPath($projectRoot, [string](Get-Location).ProviderPath)
    $comparer = if ([OperatingSystem]::IsWindows()) { [StringComparer]::OrdinalIgnoreCase } else {
      [StringComparer]::Ordinal
    }
    $caches = [Collections.Generic.Dictionary[string, string]]::new($comparer)
    if ([Text.Encoding]::UTF8.GetByteCount($env:LYRAFLOCK_ASSET_NPM_CACHES) -gt 65536) {
      throw 'npm 资产缓存映射超过限定大小。'
    }
    $document = [Text.Json.JsonDocument]::Parse($env:LYRAFLOCK_ASSET_NPM_CACHES)
    try {
      if ($document.RootElement.ValueKind -ne [Text.Json.JsonValueKind]::Object) {
        throw 'npm 资产缓存映射必须是 JSON 对象。'
      }
      foreach ($entry in $document.RootElement.EnumerateObject()) {
        if ($entry.Value.ValueKind -ne [Text.Json.JsonValueKind]::String) {
          throw 'npm 资产缓存路径必须是字符串。'
        }
        $cachePath = $entry.Value.GetString()
        if (-not [IO.Path]::IsPathFullyQualified($entry.Name) -or -not [IO.Path]::IsPathFullyQualified($cachePath)) {
          throw 'npm 项目和缓存必须使用绝对路径。'
        }
        $key = [IO.Path]::GetFullPath($entry.Name)
        if ($caches.ContainsKey($key)) { throw 'npm 资产缓存映射存在重复项目。' }
        $caches.Add($key, [IO.Path]::GetFullPath($cachePath))
      }
    } finally {
      $document.Dispose()
    }
    if (-not $caches.ContainsKey($projectRoot)) { throw '当前 npm 项目未包含在已选资产中。' }
    $cacheArguments = @('--cache', $caches[$projectRoot])
  }
  return @(@($NpmPath) + @($Context.CommandConfiguration) + $cacheArguments + $Arguments)
}
