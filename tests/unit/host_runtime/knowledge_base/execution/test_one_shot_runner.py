"""运行真实 shell 分发，验证已登记的诊断入口与额外参数边界。"""

import os
import shlex
import subprocess
from pathlib import Path

import pytest

from tests.repository_test_support import REPOSITORY_ROOT


@pytest.mark.skipif(os.name != "posix", reason="固定 POSIX shell 入口需 Linux 执行")
@pytest.mark.parametrize("arguments,expected,invocation", [
    (("kb-access-change-publish-once", "--diagnose-task"), 0,
     ("-m", "knowledge_base.workers.access_change_publish_once", "--diagnose-task")),
    (("kb-qdrant-control-once", "--diagnose-task"), 0,
     ("-m", "knowledge_base.workers.qdrant_control_once", "--diagnose-task")),
    (("kb-deletion-once",), 0, ("-m", "app.composition.knowledge_maintenance")),
    (("kb-access-change-publish-once", "--free-argument"), 64, ()),
    (("kb-deletion-once", "--diagnose-task"), 64, ()),
    (("kb-access-change-publish-once", "--diagnose-task", "extra"), 64, ()),
])
def test_runner_dispatches_only_the_registered_task_diagnostic(
    tmp_path: Path, arguments: tuple[str, ...], expected: int, invocation: tuple[str, ...],
) -> None:
    """仅把测试解释器作为可观察 exec 终点；实际 shell 参数判定字节保持不变。"""
    interpreter = tmp_path / "interpreter with space"
    interpreter.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n', encoding="utf-8")
    interpreter.chmod(0o700)
    source = (REPOSITORY_ROOT / "deploy/knowledge_base/kb-one-shot-runner-v1").read_text(encoding="utf-8")
    script = tmp_path / "runner"
    script.write_text(
        source.replace("/opt/lyraflock-kb/venv/bin/python", shlex.quote(str(interpreter))), encoding="utf-8"
    )
    result = subprocess.run(("/bin/sh", str(script), *arguments), capture_output=True, text=True, timeout=2)
    assert result.returncode == expected and result.stderr == ""
    assert result.stdout.splitlines() == list(invocation)
