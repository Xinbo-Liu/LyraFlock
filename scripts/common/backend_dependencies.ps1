# 为本地准出和 CI 提供同一冻结后端依赖准备过程。
<#
.SYNOPSIS
只同步一次锁定第三方依赖，再离线安装项目；不依赖预热过的 uv 缓存。

.PARAMETER RepositoryRoot
已核验的当前源码根，虚拟环境固定在其 .venv。
.PARAMETER RequirementsPath
调用方拥有的本轮仓库外 requirements 输出文件。
.PARAMETER UvPath
已选资产中的 uv 入口。
.PARAMETER PythonVersion
当前发布身份的 Python 版本；只使用已安装解释器，不自动下载。
.PARAMETER PythonPath
已选资产环境中解析得到的 Python 绝对路径；实际版本核同后直接交给 uv，不按版本搜索另一安装。
.PARAMETER Extras
由用途声明读取的 extras，不在本函数复制用途列表。
.PARAMETER Groups
由用途声明读取的依赖组，禁用隐式默认组。
.PARAMETER OfflineWheelhouse
可选的显式 wheel 目录；未指定时逐根消费已选资产的逗号分隔 UV_FIND_LINKS file URI。
.PARAMETER CompileBytecode
同步冻结依赖时预编译整个虚拟环境的第三方模块，供新解释器启动时复用。
.PARAMETER Production
沿正式镜像验证的 locked、no-sources 与 non-editable 项目安装语义执行。
.PARAMETER CommandRunner
调用方原有的检查命令边界；保留准出退出码和 CI 原生异常语义。

.OUTPUTS
System.Object。原命令输出；缺件、摘要失败或不隔离的虚拟环境直接拒绝。
#>
function Initialize-BackendDependencies {
  [CmdletBinding()]
  param(
    [Parameter(Mandatory)][string]$RepositoryRoot,
    [Parameter(Mandatory)][string]$RequirementsPath,
    [Parameter(Mandatory)][string]$UvPath,
    [Parameter(Mandatory)][string]$PythonVersion,
    [Parameter(Mandatory)][string]$PythonPath,
    [string[]]$Extras = @(),
    [string[]]$Groups = @(),
    [string]$OfflineWheelhouse,
    [switch]$Production,
    [switch]$CompileBytecode,
    [Parameter(Mandatory)][scriptblock]$CommandRunner
  )

  if (-not [IO.Path]::IsPathFullyQualified($PythonPath) -or -not (Test-Path -LiteralPath $PythonPath -PathType Leaf)) {
    throw '已选 Python 必须是存在的绝对文件路径。'
  }
  & $CommandRunner -Label '核对已选 Python 版本' -Command @(
    $PythonPath, '-I', '-B', '-S', '-c',
    'import sys; sys.exit(0 if ".".join(map(str, sys.version_info[:3])) == sys.argv[1] else 1)',
    $PythonVersion
  )
  $projectEnvironment = Join-Path $RepositoryRoot '.venv'
  $pythonRelativePath = if ($IsWindows) { 'Scripts/python.exe' } else { 'bin/python' }
  $environmentPython = Join-Path $projectEnvironment $pythonRelativePath
  $environmentExists = Test-Path -LiteralPath $projectEnvironment
  $verifyEnvironment = {
    if (-not (Test-Path -LiteralPath $environmentPython -PathType Leaf)) {
      throw '项目虚拟环境缺少本平台 Python；拒绝覆盖已有环境或安装到系统解释器。'
    }
    $environmentItem = Get-Item -LiteralPath $projectEnvironment -Force
    if (($environmentItem.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) {
      throw '项目虚拟环境根不得是符号链接、目录联接或其他重解析点。'
    }
    # Linux 的入口可以是链接；samefile 核实际 base 文件，也处理 Windows 同文件的大小写表示。
    # -I 忽略 PYTHONDONTWRITEBYTECODE，故显式 -B 保持资产中的标准库字节不变。
    & $CommandRunner -Label '验证后端虚拟环境隔离及基础解释器身份' -Command @(
      $environmentPython, '-I', '-B', '-c',
      'import os, sys; normalize = lambda p: os.path.normcase(os.path.abspath(p)); sys.exit(0 if normalize(sys.prefix) == normalize(sys.argv[1]) and normalize(sys.prefix) != normalize(sys.base_prefix) and os.path.samefile(sys._base_executable, sys.argv[2]) else 1)',
      $projectEnvironment, $PythonPath
    )
  }
  if ($environmentExists) { & $verifyEnvironment }
  $lockArguments = if ($Production) { @('--locked', '--no-sources') } else { @('--frozen') }
  $dependencySelection = @(
    '--no-default-groups'
    foreach ($extra in $Extras) { '--extra'; [string]$extra }
    foreach ($group in $Groups) { '--group'; [string]$group }
  )
  $command = @($UvPath, 'sync', '--project', $RepositoryRoot, '--offline', '--no-python-downloads', '--python', $PythonPath) + $lockArguments + $dependencySelection
  if ($Production) { $command += '--no-editable' }
  $bytecodeArguments = @(if ($CompileBytecode) { '--compile-bytecode' })
  $wheelhouseRoots = @()
  if ($OfflineWheelhouse) {
    $wheelhouseRoots = @([IO.Path]::GetFullPath($OfflineWheelhouse, $RepositoryRoot))
  } elseif (-not [string]::IsNullOrWhiteSpace($env:UV_FIND_LINKS)) {
    # assets exec 只导出 file URI。逐根传给原生解析器，以目标解释器的 ABI 与原 hash 选择 wheel。
    $wheelhouseRoots = @(
      foreach ($link in ($env:UV_FIND_LINKS.Trim() -split ',')) {
        $uri = [Uri]::new($link, [UriKind]::Absolute)
        if (-not $uri.IsFile -or $uri.IsUnc -or $uri.Query -or $uri.Fragment) {
          throw '已选 Python wheel 来源必须是本地绝对 file URI。'
        }
        $uri.LocalPath
      }
    )
  }
  $wheelhousePaths = @(
    foreach ($root in $wheelhouseRoots) {
      $wheelhouseItem = Get-Item -LiteralPath $root -Force
      if (-not $wheelhouseItem.PSIsContainer -or $wheelhouseItem.PSProvider.Name -ne 'FileSystem') {
        throw 'Python wheel 来源必须是已存在的本地目录。'
      }
      $wheelhouseItem.FullName
    }
  )
  if ($wheelhousePaths.Count -gt 0) {
    # .NET 允许 URI 路径保留逗号，uv 的参数解析仍会分隔它，因此显式编码列表分隔符。
    $findLinksArguments = @(foreach ($path in $wheelhousePaths) { '--find-links'; ([Uri]::new($path)).AbsoluteUri.Replace(',', '%2C') })
    # locked export 与安装共用已核的逐根参数，保留含空格或逗号的本地路径身份。
    & $CommandRunner -Label '导出本轮冻结后端依赖' -Command (@(
      $UvPath, 'export', '--project', $RepositoryRoot, '--offline',
      '--no-python-downloads', '--no-emit-project', '--no-header', '--no-annotate',
      '--format', 'requirements-txt', '--output-file', $requirementsPath, '--quiet'
    ) + $findLinksArguments + $lockArguments + $dependencySelection)

    if (-not $environmentExists) {
      & $CommandRunner -Label '新建冻结后端虚拟环境' -Command @(
        $UvPath, 'venv', '--project', $RepositoryRoot, '--offline', '--no-python-downloads',
        '--python', $PythonPath, $projectEnvironment
      )
      & $verifyEnvironment
    }
    & $CommandRunner -Label '按摘要离线准备后端 wheel' -Command (@(
      $UvPath, 'pip', 'sync', '--offline', '--no-python-downloads', '--no-index',
      '--require-hashes', '--only-binary', ':all:', '--python', $environmentPython
    ) + $findLinksArguments + $bytecodeArguments + @($requirementsPath))
    $projectArguments = if ($Production) { @('--no-sources', $RepositoryRoot) } else { @('--editable', $RepositoryRoot) }
    & $CommandRunner -Label '离线安装本项目' -Command (@(
      $UvPath, 'pip', 'install', '--offline', '--no-python-downloads', '--no-index',
      '--no-deps', '--python', $environmentPython
    ) + $findLinksArguments + $projectArguments)
    return
  }
  & $CommandRunner -Label '后端冻结依赖准备' -Command ($command + $bytecodeArguments)
  if (-not $environmentExists) { & $verifyEnvironment }
}
