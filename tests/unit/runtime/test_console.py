"""重定向 stdout 使用窄字符集时，中文状态输出仍保持 UTF-8。"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def test_console_module_forces_utf8_stdout_for_chinese_status() -> None:
    """控制台工具必须在窄字符集标准输出环境中仍能打印中文状态。"""

    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "cp1252"
    env.pop("PYTHONUTF8", None)

    result = subprocess.run(
        [
            sys.executable,
            "-S",
            "-c",
            "import sys; assert sys.flags.no_site; "
            "from scripts.common.console import print_pass; print_pass('仓库静态门禁')",
        ],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0
    assert "[通过] 仓库静态门禁".encode() in result.stdout
