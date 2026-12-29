"""验证补建从操作员受理、回读回执到宿主处理的身份边界。"""

import argparse
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest

from agent_contracts.deployment.runtime_layout import KNOWLEDGE_KBCTL_LAUNCH_PATH
from agent_contracts.knowledge.primitives import new_uuidv7_v1
from deploy.workbench_host import visual_backfill
from knowledge_base.adapters.execution.deployment_paths import DeploymentPathsV1
from knowledge_base.application.import_processing.visual_backfill import backfill_ref


def test_lost_accept_receipt_resumes_as_bound_operator_then_processes_as_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    space, source, version = (new_uuidv7_v1() for _ in range(3))
    args = argparse.Namespace(space=space, source=source, after=None, attempt=1, limit=1)
    candidate = SimpleNamespace(source=source, version=version, revision=4)
    monkeypatch.setattr(visual_backfill, "next_candidate", AsyncMock(return_value=candidate))
    digest = "sha256:" + "7" * 64
    monkeypatch.setattr(visual_backfill, "prepare", lambda *a, **k: SimpleNamespace(manifest_digest=digest))
    launcher = str(tmp_path / KNOWLEDGE_KBCTL_LAUNCH_PATH.name)
    paths = cast(DeploymentPathsV1, SimpleNamespace(host_path=lambda p: tmp_path / p.name))
    operator = ["/usr/sbin/runuser", "-u", "instance_backend", "--", "/usr/bin/sudo", "-n", "--", launcher]
    operation = backfill_ref(version, "operation", 1)
    calls: list[list[str]] = []

    def invoke(argv: list[str], **_: object) -> subprocess.CompletedProcess[bytes]:
        calls.append(argv)
        if len(calls) == 1:
            raise subprocess.CalledProcessError(1, argv)
        receipt = dict(space_ref=space, operation_ref=operation, command_type="import_package.accept.v1",
                       state="accepted" if len(calls) == 2 else "succeeded")
        return subprocess.CompletedProcess(argv, 0, json.dumps(receipt).encode())

    monkeypatch.setattr(subprocess, "run", invoke)
    assert visual_backfill.run_batch(paths, tmp_path, args, operator="instance_backend")
    assert calls == [
        [*operator, "import_package.accept.v1", "--operation-ref", operation, "--space-ref", space,
         "--expected-access-revision", "4", "--manifest-digest", digest],
        [*operator, "operation", "status", "--operation-ref", operation],
        [launcher, "internal", "process-import-package", "--operation-ref", operation],
    ]
