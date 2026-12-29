# 从仓库根只读展示启动器解析后的脱敏配置。
<#
.SYNOPSIS
从仓库根展示正式启动器解析后的脱敏配置。

.DESCRIPTION
通过同目录 run.ps1 向正式启动器传入 --show-config，不启动 HTTP 服务；配置读取、脱敏和退出码由正式启动链负责。

.OUTPUTS
System.String。启动器输出的脱敏配置文本。
#>
$ErrorActionPreference = 'Stop'
& (Join-Path $PSScriptRoot 'run.ps1') --show-config
exit $LASTEXITCODE
