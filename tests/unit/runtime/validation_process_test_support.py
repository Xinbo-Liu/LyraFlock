"""提供本地准出进程用例共用的 PowerShell 入口、输出捕获与脚本路径。"""

import shutil
import subprocess
from pathlib import Path

from scripts.common.repository_layout import REPOSITORY_ROOT

VALIDATION_EVIDENCE_HELPER = REPOSITORY_ROOT / "scripts/common/validation_evidence.ps1"
VALIDATION_ENVIRONMENT_HELPER = REPOSITORY_ROOT / "scripts/common/validation_environment.ps1"


def pwsh_executable() -> str:
    """返回当前测试环境中必须存在的 PowerShell 入口。"""

    executable = shutil.which("pwsh")
    assert executable is not None
    return executable


def run_pwsh(
    script: str, *, env: dict[str, str], cwd: Path | None = None, timeout: int = 10, encoding: str = "utf-8",
) -> subprocess.CompletedProcess[str]:
    """执行独立 PowerShell 脚本，保留标准流和原始退出码供调用场景核对。"""
    return subprocess.run(
        (pwsh_executable(), "-NoProfile", "-Command", script), cwd=cwd, env=env,
        capture_output=True, text=True, encoding=encoding, timeout=timeout, check=False,
    )
