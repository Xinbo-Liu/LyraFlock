# 管理本地 mypy 增量缓存的独占使用与环境轮换。

<#
.SYNOPSIS
取得仓库专属的 mypy 增量缓存所有权，并轮换失效的工具环境缓存。

.NOTES
缓存位于仓库与本轮证据目录之外。锁定依赖或 mypy 配置变化时只清除本仓库旧缓存；源文件变化
由 mypy 自身的增量校验处理。同一仓库同时只允许一个 mypy 写入进程。
#>
function Enter-MypyValidationCache {
  param(
    [string]$RepositoryRoot,
    [string]$PythonVersion,
    [string]$CacheParent = [System.IO.Path]::GetTempPath()
  )

  $repositoryPath = (Resolve-Path -LiteralPath $RepositoryRoot).Path
  $runningOnWindows = [System.Runtime.InteropServices.RuntimeInformation]::IsOSPlatform(
    [System.Runtime.InteropServices.OSPlatform]::Windows
  )
  $repositoryIdentity = if ($runningOnWindows) {
    $repositoryPath.ToUpperInvariant()
  } else {
    $repositoryPath
  }
  $repositoryDigest = [Convert]::ToHexString(
    [System.Security.Cryptography.SHA256]::HashData(
      [System.Text.Encoding]::UTF8.GetBytes($repositoryIdentity)
    )
  ).ToLowerInvariant()
  $mutexPrefix = if ($runningOnWindows) { 'Local\' } else { '' }
  $mutex = [System.Threading.Mutex]::new($false, (
    '{0}ITSMypyValidation-{1}' -f $mutexPrefix, $repositoryDigest
  ))
  $acquired = $false
  $abandoned = $false
  try {
    try {
      $acquired = $mutex.WaitOne(0)
    } catch [System.Threading.AbandonedMutexException] {
      $acquired = $true
      $abandoned = $true
    }
    if (-not $acquired) {
      throw '同一仓库已有 mypy 正在写入增量缓存；请等待该轮结束后再运行。'
    }

    $parentPath = [System.IO.Path]::GetFullPath($CacheParent)
    $null = Assert-ExternalEvidenceDirectory -EvidenceRoot $parentPath -RepositoryRoot $repositoryPath
    $cacheRoot = Join-Path $parentPath ('lyraflock-mypy-{0}' -f $repositoryDigest)
    if (-not (Test-Path -LiteralPath $cacheRoot)) {
      $null = New-Item -ItemType Directory -Path $cacheRoot -ErrorAction Stop
    }
    $cacheRoot = Assert-ExternalEvidenceDirectory -EvidenceRoot $cacheRoot -RepositoryRoot $repositoryPath
    $identityPath = Join-Path $cacheRoot 'environment.sha256'
    $cacheDirectory = Join-Path $cacheRoot 'cache'
    $identityText = [string]::Join("`n", @(
      (Get-FileHash -LiteralPath (Join-Path $repositoryPath 'uv.lock') -Algorithm SHA256).Hash,
      (Get-FileHash -LiteralPath (Join-Path $repositoryPath 'pyproject.toml') -Algorithm SHA256).Hash,
      $PythonVersion,
      [System.Runtime.InteropServices.RuntimeInformation]::OSDescription,
      [System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture.ToString()
    ))
    $environmentDigest = [Convert]::ToHexString(
      [System.Security.Cryptography.SHA256]::HashData(
        [System.Text.Encoding]::UTF8.GetBytes($identityText)
      )
    ).ToLowerInvariant()
    $previousDigest = $null
    if (Test-Path -LiteralPath $identityPath) {
      $identityItem = Get-Item -LiteralPath $identityPath -Force
      if ($identityItem.PSIsContainer -or (
        $identityItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint
      ) -ne 0) {
        throw 'mypy 缓存身份文件不是普通文件，拒绝复用。'
      }
      $previousDigest = [System.IO.File]::ReadAllText($identityPath).Trim()
    }
    if (Test-Path -LiteralPath $cacheDirectory) {
      $cacheDirectory = Assert-ExternalEvidenceDirectory -EvidenceRoot $cacheDirectory `
        -RepositoryRoot $repositoryPath
      if ($abandoned -or $previousDigest -cne $environmentDigest) {
        # 只删除已验证的本仓库 cache 子目录；拒绝跟随其内部重解析点。
        $reparsePoints = @(Get-ChildItem -LiteralPath $cacheDirectory -Recurse -Force |
          Where-Object { ($_.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0 })
        if ($reparsePoints.Count -ne 0) {
          throw 'mypy 缓存包含重解析点，拒绝轮换。'
        }
        Remove-Item -LiteralPath $cacheDirectory -Recurse -Force -ErrorAction Stop
      }
    }
    if (-not (Test-Path -LiteralPath $cacheDirectory)) {
      $null = New-Item -ItemType Directory -Path $cacheDirectory -ErrorAction Stop
    }
    if ($previousDigest -cne $environmentDigest) {
      [System.IO.File]::WriteAllText($identityPath, $environmentDigest, [System.Text.UTF8Encoding]::new($false))
    }
    return [pscustomobject]@{
      Mutex = $mutex
      CacheDirectory = $cacheDirectory
    }
  } catch {
    if ($acquired) { $mutex.ReleaseMutex() }
    $mutex.Dispose()
    throw
  }
}

function Exit-MypyValidationCache {
  param([pscustomobject]$Lease)
  try { $Lease.Mutex.ReleaseMutex() } finally { $Lease.Mutex.Dispose() }
}
