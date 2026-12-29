"""Windows 本地启动委托与原生失败码传播。"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.platform_windows
@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell 包装器仅在 Windows 执行")
@pytest.mark.parametrize(("script_name", "arguments", "expected_arguments"), (
    ("run.ps1", ("--show-config", "value with spaces"), ("--show-config", "value with spaces")),
    ("show_config.ps1", (), ("--show-config",)),
))
def test_windows_local_scripts_delegate_arguments_restore_location_and_preserve_failure(
    tmp_path: Path,
    script_name: str,
    arguments: tuple[str, ...],
    expected_arguments: tuple[str, ...],
) -> None:
    """真实 PowerShell 委托保留参数、在仓库根运行，并恢复调用目录及原生失败码。"""

    powershell = shutil.which("pwsh.exe")
    if powershell is None:
        pytest.skip("当前 Windows 环境没有仓库 PowerShell 入口使用的 pwsh")

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    recorder = tmp_path / "record.py"
    recorder.write_text(
        "import json, os, sys\nprint(json.dumps({'cwd': os.getcwd(), 'args': sys.argv[1:]}))\nsys.exit(7)\n",
        encoding="utf-8",
    )
    (fake_bin / "uv.cmd").write_text(
        '@"%LYRAFLOCK_STARTUP_PYTHON%" "%LYRAFLOCK_STARTUP_RECORDER%" %*\n@exit /b %ERRORLEVEL%\n', encoding="ascii"
    )
    restored_location = tmp_path / "location.txt"
    harness = tmp_path / "invoke.ps1"
    harness.write_text(
        "$ErrorActionPreference = 'Stop'\n"
        "$ForwardArgs = @($env:LYRAFLOCK_STARTUP_ARGUMENTS | ConvertFrom-Json)\n"
        "& $env:LYRAFLOCK_STARTUP_SCRIPT @ForwardArgs\n"
        "$ProcessExitCode = $LASTEXITCODE\n"
        "(Get-Location).Path | Set-Content -LiteralPath $env:LYRAFLOCK_STARTUP_LOCATION -NoNewline\n"
        "exit $ProcessExitCode\n",
        encoding="utf-8",
    )
    environment = os.environ.copy()
    path_key = next((name for name in environment if name.casefold() == "path"), "PATH")
    # 故障注入替身：隔离 PATH，确保 .cmd 替身不会被任意已安装的 uv.exe 抢先解析。
    environment[path_key] = str(fake_bin)
    environment.update({
        "LYRAFLOCK_STARTUP_SCRIPT": str(ROOT / "deploy" / "windows_local" / script_name),
        "LYRAFLOCK_STARTUP_ARGUMENTS": json.dumps(arguments),
        "LYRAFLOCK_STARTUP_LOCATION": str(restored_location),
        "LYRAFLOCK_STARTUP_PYTHON": sys.executable,
        "LYRAFLOCK_STARTUP_RECORDER": str(recorder),
    })

    result = subprocess.run(
        [
            powershell,
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(harness),
        ],
        cwd=tmp_path,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
        timeout=15.0,
    )

    assert result.returncode == 7, f"{script_name} 返回了 {result.returncode}"
    recorded = json.loads(result.stdout)
    assert Path(recorded["cwd"]) == ROOT
    assert recorded["args"] == ["run", "python", ".\\start.py", *expected_arguments]
    assert Path(restored_location.read_text(encoding="utf-8-sig")) == tmp_path
