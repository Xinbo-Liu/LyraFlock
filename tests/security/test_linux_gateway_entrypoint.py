"""网关 POSIX 启动入口运行时安全合同测试。

本模块只承载必须由真实 POSIX shell 执行的运行时场景。跨平台可静态验证的容器合同保留在
``test_deploy_container_files.py``，使 Windows 专项不需要通过 skip 或 deselect 掩盖平台边界。
"""

import os
import subprocess
from pathlib import Path

import pytest

from tests.security.shell_probe import probe_posix_shell, require_usable_shell

ROOT = Path(__file__).resolve().parents[2]
ENTRYPOINT = ROOT / "deploy" / "gateway-entrypoint.sh"
pytestmark = pytest.mark.platform_linux


def test_gateway_entrypoint_runtime_rejects_open_or_empty_source_cidrs() -> None:
    """网关启动入口运行时必须拒绝等价全网和空白来源 CIDR。"""

    shell_path = require_usable_shell(probe_posix_shell(), "sh/bash")

    allowed = subprocess.run(
        [shell_path, str(ENTRYPOINT), "true"],
        check=False,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        text=True,
        timeout=10,
        env={**os.environ, "EDGE_ALLOWED_SOURCE_CIDRS": "127.0.0.1/32"},
    )
    assert allowed.returncode == 0, allowed.stdout + allowed.stderr

    for unsafe_cidrs in ("0.0.0.0/0", "1.2.3.4/0", "::1/0", " "):
        rejected = subprocess.run(
            [shell_path, str(ENTRYPOINT), "true"],
            check=False,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            text=True,
            timeout=10,
            env={**os.environ, "EDGE_ALLOWED_SOURCE_CIDRS": unsafe_cidrs},
        )
        assert rejected.returncode != 0
        assert "[失败]" in rejected.stderr
        assert "[failed]" not in rejected.stderr
