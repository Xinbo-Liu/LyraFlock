# 校验与独占创建仓库外证据目录，绑定前端报告路径及 JUnit 核验命令。

function Test-FullyQualifiedPath {
  param([string]$Path)

  if ([string]::IsNullOrWhiteSpace($Path) -or -not [System.IO.Path]::IsPathRooted($Path)) {
    return $false
  }
  try {
    $root = [System.IO.Path]::GetPathRoot($Path)
  } catch {
    return $false
  }
  if ([System.Environment]::OSVersion.Platform -eq [System.PlatformID]::Win32NT) {
    return $root -match '^[A-Za-z]:[\\/]$' -or $root -match '^\\\\[^\\]+\\[^\\]+\\$'
  }
  return $root -eq '/'
}

function Test-PathWithinBoundary {
  param(
    [string]$CandidatePath,
    [string]$BoundaryPath,
    [bool]$CaseInsensitive = (
      [System.Environment]::OSVersion.Platform -eq [System.PlatformID]::Win32NT
    )
  )

  $trimCharacters = [char[]]@(
    [System.IO.Path]::DirectorySeparatorChar,
    [System.IO.Path]::AltDirectorySeparatorChar
  )
  $candidate = [System.IO.Path]::GetFullPath($CandidatePath).TrimEnd($trimCharacters)
  $boundary = [System.IO.Path]::GetFullPath($BoundaryPath).TrimEnd($trimCharacters)
  $comparison = if ($CaseInsensitive) {
    [System.StringComparison]::OrdinalIgnoreCase
  } else {
    [System.StringComparison]::Ordinal
  }
  if ($candidate.Equals($boundary, $comparison)) {
    return $true
  }
  return $candidate.StartsWith(
    $boundary + [System.IO.Path]::DirectorySeparatorChar,
    $comparison
  )
}

function Assert-ExternalEvidenceDirectory {
  param(
    [string]$EvidenceRoot,
    [string]$RepositoryRoot
  )

  if (
    -not (Test-FullyQualifiedPath -Path $EvidenceRoot) -or
    -not (Test-FullyQualifiedPath -Path $RepositoryRoot)
  ) {
    throw 'EvidenceRoot 与 RepositoryRoot 必须是完整绝对路径。'
  }
  $trimCharacters = [char[]]@(
    [System.IO.Path]::DirectorySeparatorChar,
    [System.IO.Path]::AltDirectorySeparatorChar
  )
  $comparison = if ([System.Environment]::OSVersion.Platform -eq [System.PlatformID]::Win32NT) {
    [System.StringComparison]::OrdinalIgnoreCase
  } else {
    [System.StringComparison]::Ordinal
  }
  $providedPath = $EvidenceRoot.TrimEnd($trimCharacters)
  $canonicalPath = [System.IO.Path]::GetFullPath($EvidenceRoot).TrimEnd($trimCharacters)
  $filesystemRoot = [System.IO.Path]::GetPathRoot($canonicalPath).TrimEnd($trimCharacters)
  if (
    -not $providedPath.Equals($canonicalPath, $comparison) -or
    $canonicalPath.Equals($filesystemRoot, $comparison)
  ) {
    throw 'EvidenceRoot 必须是非文件系统根的规范绝对路径。'
  }
  if (-not (Test-Path -LiteralPath $canonicalPath -PathType Container)) {
    throw 'EvidenceRoot 必须是已存在目录。'
  }

  $resolvedRepositoryRoot = (Resolve-Path -LiteralPath $RepositoryRoot).Path
  if (Test-PathWithinBoundary -CandidatePath $canonicalPath -BoundaryPath $resolvedRepositoryRoot) {
    throw 'EvidenceRoot 必须位于仓库外。'
  }
  $currentAncestor = Get-Item -LiteralPath $canonicalPath -Force
  while ($null -ne $currentAncestor) {
    if (($currentAncestor.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
      throw 'EvidenceRoot 及其父路径不得包含符号链接、目录联接或其他重解析点。'
    }
    $currentAncestor = $currentAncestor.Parent
  }
  $resolvedEvidenceRoot = (Resolve-Path -LiteralPath $canonicalPath).Path
  if (Test-PathWithinBoundary -CandidatePath $resolvedEvidenceRoot -BoundaryPath $resolvedRepositoryRoot) {
    throw 'EvidenceRoot 解析后必须位于仓库外。'
  }
  return $resolvedEvidenceRoot
}

<#
.SYNOPSIS
按需加载本地准出使用的原子目录创建边界。

.OUTPUTS
System.Void。类型已经存在或成功加载时不输出内容。

.NOTES
目录创建在 Windows 与 Unix 上都保留 already-exists 失败语义。
#>
function Initialize-ValidationNativeMethods {
  if ($null -ne ('ItsLyraFlockValidation.NativeMethods' -as [type])) {
    return
  }
  Add-Type -TypeDefinition @'
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;

namespace ItsLyraFlockValidation
{
    public static class NativeMethods
    {
        private const uint OwnerOnlyDirectoryMode = 448;

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, EntryPoint = "CreateDirectoryW", SetLastError = true)]
        [return: MarshalAs(UnmanagedType.Bool)]
        private static extern bool CreateWindowsDirectory(string path, IntPtr securityAttributes);

        [DllImport("libc", CharSet = CharSet.Ansi, EntryPoint = "mkdir", SetLastError = true)]
        private static extern int CreateUnixDirectory(string path, uint mode);

        public static void CreateDirectoryExclusive(string path)
        {
            bool created;
            if (RuntimeInformation.IsOSPlatform(OSPlatform.Windows))
            {
                // 调用方已核对规范绝对路径及父链；扩展路径只移除 Win32 长度限制，仍独占创建。
                if (!path.StartsWith(@"\\?\", StringComparison.Ordinal))
                {
                    path = path.StartsWith(@"\\", StringComparison.Ordinal)
                        ? @"\\?\UNC\" + path.Substring(2)
                        : @"\\?\" + path;
                }
                created = CreateWindowsDirectory(path, IntPtr.Zero);
            }
            else
            {
                created = CreateUnixDirectory(path, OwnerOnlyDirectoryMode) == 0;
            }
            if (!created)
            {
                throw new Win32Exception(Marshal.GetLastWin32Error());
            }
        }
    }
}
'@ -ErrorAction Stop | Out-Null
}

<#
.SYNOPSIS
在已验证父目录下原子创建一个此前不存在的证据目录。

.PARAMETER CandidatePath
直接父目录已经验证且必须保持不存在的规范绝对路径。

.OUTPUTS
System.IO.DirectoryInfo。仅当当前调用取得原子目录创建所有权时返回。
#>
function New-AtomicValidationDirectory {
  param(
    [string]$CandidatePath
  )

  Initialize-ValidationNativeMethods
  try {
    [ItsLyraFlockValidation.NativeMethods]::CreateDirectoryExclusive($CandidatePath)
  } catch {
    throw 'EvidenceRoot 原子新建失败；目标路径可能已被其他进程占用。'
  }
  return Get-Item -LiteralPath $CandidatePath -Force
}

<#
.SYNOPSIS
校验并新建仓库外的唯一验证证据目录。

.PARAMETER RequestedPath
调用方显式传入的目录；未显式传入时该值可为空。

.PARAMETER WasSpecified
表示调用方是否显式绑定 EvidenceRoot 参数。

.OUTPUTS
System.String。新建后重新解析的仓库外绝对目录。

.NOTES
显式目录必须为未存在的绝对目录，且直接父目录必须已存在并不在任何重解析点下。本函数不删除、清空或复用任何现有目录。
#>
function New-ValidationEvidenceRoot {
  param(
    [AllowNull()]
    [string]$RequestedPath,
    [bool]$WasSpecified
  )

  if ($WasSpecified) {
    if ([string]::IsNullOrWhiteSpace($RequestedPath)) {
      throw 'EvidenceRoot 显式值不得为空。'
    }
    if (-not (Test-FullyQualifiedPath -Path $RequestedPath)) {
      throw 'EvidenceRoot 显式值必须为绝对路径。'
    }
    $candidatePath = [System.IO.Path]::GetFullPath($RequestedPath)
  } else {
    $temporaryRoot = [System.IO.Path]::GetFullPath([System.IO.Path]::GetTempPath())
    $candidatePath = Join-Path $temporaryRoot (
      'lyraflock-validation-{0}' -f [System.Guid]::NewGuid().ToString('N')
    )
  }
  $candidatePath = $candidatePath.TrimEnd(
    [char[]]@(
      [System.IO.Path]::DirectorySeparatorChar,
      [System.IO.Path]::AltDirectorySeparatorChar
    )
  )

  if (Test-PathWithinBoundary -CandidatePath $candidatePath -BoundaryPath $RepoRoot) {
    throw 'EvidenceRoot 必须位于仓库外。'
  }
  if (Test-Path -LiteralPath $candidatePath) {
    throw 'EvidenceRoot 必须是尚未存在的新目录，拒绝复用现有路径。'
  }

  $parentPath = [System.IO.Path]::GetDirectoryName($candidatePath)
  if ([string]::IsNullOrWhiteSpace($parentPath) -or -not (Test-Path -LiteralPath $parentPath -PathType Container)) {
    throw 'EvidenceRoot 的直接父目录必须已存在。'
  }
  $resolvedParent = (Resolve-Path -LiteralPath $parentPath).Path
  $currentAncestor = Get-Item -LiteralPath $resolvedParent -Force
  while ($null -ne $currentAncestor) {
    if (($currentAncestor.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
      throw 'EvidenceRoot 的父路径不得包含符号链接、目录联接或其他重解析点。'
    }
    $currentAncestor = $currentAncestor.Parent
  }

  $resolvedCandidate = Join-Path $resolvedParent ([System.IO.Path]::GetFileName($candidatePath))
  if (Test-PathWithinBoundary -CandidatePath $resolvedCandidate -BoundaryPath $RepoRoot) {
    throw 'EvidenceRoot 重新解析后必须位于仓库外。'
  }

  New-AtomicValidationDirectory -CandidatePath $resolvedCandidate | Out-Null
  return Assert-ExternalEvidenceDirectory -EvidenceRoot $resolvedCandidate -RepositoryRoot $RepoRoot
}

function Initialize-FrontendEvidenceEnvironment {
  param([string]$Root)

  $reportPath = Join-Path $Root 'vitest-junit.xml'
  if (Test-Path -LiteralPath $reportPath) {
    throw ("前端验证拒绝复用既有证据叶: {0}" -f $reportPath)
  }
  $env:LYRAFLOCK_AGENT_TEST__EVIDENCE_ROOT = $Root
  $env:LYRAFLOCK_AGENT_TEST__VITEST_JUNIT_OUTPUT = $reportPath
  $env:PYTHONPYCACHEPREFIX = Join-Path $Root 'python-bytecode'
}

function Get-FrontendJunitValidationCommand {
  param([string]$RepositoryRoot, [string]$ReportPath)

  # PATH 可以包含多个同名解释器；只使用资产环境中优先解析到的唯一可执行入口。
  $pythonPath = @(Get-Command python -CommandType Application -ErrorAction Stop)[0].Path
  $validator = @'
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from scripts.common.junit_evidence import load_junit_evidence
cases = load_junit_evidence(Path(sys.argv[2])).cases
if any(case.outcome in ("failure", "error") for case in cases):
    raise SystemExit("前端 JUnit 包含失败或错误用例")
'@
  return @(
    $pythonPath, '-I', '-S', '-B', '-c', $validator, $RepositoryRoot, $ReportPath
  )
}
