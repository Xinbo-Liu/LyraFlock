# 从仓库根调用正式 Python 启动器，并把其余参数原样转交。
<#
.SYNOPSIS
从仓库根调用正式 Python 启动器。

.DESCRIPTION
切换到仓库根后运行 uv run python start.py，并把剩余参数和原生退出码原样转交；脚本始终恢复调用前工作目录。

.PARAMETER StartArgs
传给 start.py 的全部剩余命令行参数。

.OUTPUTS
System.Object。Python 启动器标准输出保持 PowerShell 原生管道语义。
#>
param(
  [Parameter(ValueFromRemainingArguments = $true)]
  [string[]]$StartArgs
)

$ErrorActionPreference = 'Stop'
$RepoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..\..')).Path

Push-Location $RepoRoot
try {
  # 在目录清理前冻结 native 退出码，避免启动失败被包装脚本改写为成功。
  uv run python .\start.py @StartArgs
  $StartExitCode = $LASTEXITCODE
} finally {
  Pop-Location
}

exit $StartExitCode
