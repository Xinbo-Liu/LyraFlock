"""应用维护的原双截止由宿主和容器共用，新的执行阶段不会续开五分钟窗口。"""

import os
import subprocess
from collections.abc import Sequence
from datetime import timedelta
from pathlib import Path

import pytest

from agent_contracts.knowledge.primitives import KnowledgeContractError
from knowledge_base.adapters.execution.linux_task_engine import PosixDockerOneShotHostTaskEngineV1
from knowledge_base.domain.governance.governed_deletion import ApplicationMaintenanceWindowV1
from tests.unit.host_runtime.knowledge_base.execution import _linux_launcher_security_test_support as security
from tests.unit.host_runtime.knowledge_base.governance._application_maintenance_window_test_support import _input


@pytest.mark.parametrize("clock_fault", ["utc", "boottime", "cross_boot", "utc_backwards", "boot_backwards"])
def test_application_window_rejects_either_original_deadline_without_rewriting_parent(clock_fault: str) -> None:
    """即便另一时钟仍在窗口内也拒绝；父输入的摘要及原 7200 秒字段始终保持。"""
    task = _input()
    original = task.canonical_bytes
    window = ApplicationMaintenanceWindowV1.from_task_input(task)
    now = task.database_claimed_at + timedelta(seconds=299)
    boot = task.preclaim_boottime_ns + 299_000_000_000
    assert window.remaining_seconds_at(now, boot, task.host_boot_id) == 1.0
    host_boot = task.host_boot_id
    if clock_fault == "utc":
        now += timedelta(seconds=1)
    elif clock_fault == "boottime":
        boot += 1_000_000_000
    elif clock_fault == "cross_boot":
        host_boot = "00000000-0000-4000-8000-000000000000"
    elif clock_fault == "utc_backwards":
        now = task.database_claimed_at - timedelta(microseconds=1)
    else:
        boot = task.preclaim_boottime_ns - 1
    with pytest.raises(KnowledgeContractError, match="original_deadline_exhausted"):
        window.remaining_seconds_at(now, boot, host_boot)
    assert task.canonical_bytes == original
    assert task.profile_deadline_boottime_ns - task.preclaim_boottime_ns == 7_200_000_000_000


def test_application_commands_consume_original_remaining_window(tmp_path: Path) -> None:
    """真实执行器入口收到递减余量；CLI 返回跨窗后拒绝结果，新 observer 也不能重新发起命令。"""
    task = _input(due_seconds=290)
    elapsed = [290]
    calls: list[int] = []
    command = (os.fspath(Path("/usr/bin/docker")), "logs", "a" * 64)
    boot_file = tmp_path / "boot-id"
    boot_file.write_text(task.host_boot_id, encoding="ascii")

    def run(argv: Sequence[str], timeout: int, check: bool) -> subprocess.CompletedProcess[str]:
        assert tuple(argv) == command and check is False
        calls.append(timeout)
        elapsed[0] += 5
        return subprocess.CompletedProcess(argv, 0, "", "")

    host = PosixDockerOneShotHostTaskEngineV1(
        launcher_invocation_ref=security._INVOCATION_REF, version_baseline=security._VERSION_BASELINE,
        project_image_reference="example.invalid/project@" + security._DIGEST_A,
        project_image_manifest_digest=security._DIGEST_A, boot_id_file=boot_file,
        clock=lambda: task.database_claimed_at + timedelta(seconds=elapsed[0]),
        boottime_ns=lambda: task.preclaim_boottime_ns + elapsed[0] * 1_000_000_000, command_runner=run,
    )
    producer = host._application_execution_docker_v1(task)
    producer.run(command, 300, False)
    observer = host._application_execution_docker_v1(task)
    with pytest.raises(KnowledgeContractError, match="original_deadline_exhausted"):
        observer.run(command, 300, False)
    with pytest.raises(KnowledgeContractError, match="original_deadline_exhausted"):
        producer.run(command, 300, False)
    assert calls == [10, 5]


def test_overdue_obligation_new_attempt_keeps_bounded_execution_budget() -> None:
    """义务原截止过去后，新合法尝试仍须有原领取起算的五分钟清退窗口，不能改写 T0。"""
    task = _input(due_seconds=-60)
    original = task.canonical_bytes
    window = ApplicationMaintenanceWindowV1.from_task_input(task)
    assert window.remaining_seconds_at(
        task.database_claimed_at, task.preclaim_boottime_ns, task.host_boot_id,
    ) == 300.0
    assert task.canonical_bytes == original
