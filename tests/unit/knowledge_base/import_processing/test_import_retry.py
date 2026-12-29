"""验证原包重试只使用真实旧操作绑定，且旧宿主残留阻止新父任务。"""

from __future__ import annotations

import os
import subprocess
import tempfile
from collections.abc import Sequence
from pathlib import Path

import pytest

from agent_contracts.knowledge.primitives import KnowledgeContractError
from knowledge_base.adapters.execution.deployment_paths import bind_isolated_deployment_paths_v1
from knowledge_base.adapters.execution.linux_task_engine import PosixDockerOneShotHostTaskEngineV1
from knowledge_base.domain.build.build_broker import ImportPackageIdentityContextBindingV1
from knowledge_base.domain.execution.local_launcher import LocalLauncherFailure
from knowledge_base.domain.governance.cas_reclaim import (
    CasDeletionSlotV1,
    CasProducerIdentityV1,
    CasReclaimTerminalInspectionV1,
)
from tests.unit.deployment._instance_test_support import WORKBENCH_RESOURCES

_OLD = "018f0a12-3456-7001-8000-000000000001"
_NEW = "018f0a12-3456-7002-8000-000000000002"
_SPACE = "018f0a12-3456-7003-8000-000000000003"
_RUN = "018f0a12-3456-7004-8000-000000000004"


def test_retry_binding_covers_previous_operation_without_changing_fresh_package_shape() -> None:
    """初次导入仍为三字段，重试第四字段必须改变密封身份且不能指向自身。"""
    fresh = ImportPackageIdentityContextBindingV1(_NEW, _SPACE, "sha256:" + "a" * 64)
    retry = ImportPackageIdentityContextBindingV1(_NEW, _SPACE, "sha256:" + "a" * 64, _OLD)
    assert set(fresh.to_json_object()) == {"operation_ref", "space_ref", "manifest_digest"}
    assert retry.to_json_object()["retry_previous_operation_ref"] == _OLD
    assert retry.digest != fresh.digest
    with pytest.raises(KnowledgeContractError, match="新的操作"):
        ImportPackageIdentityContextBindingV1(_NEW, _SPACE, "sha256:" + "a" * 64, _NEW)


@pytest.mark.skipif(os.name != "posix" or not hasattr(os, "geteuid") or os.geteuid() != 0, reason="真实 root POSIX FD")
@pytest.mark.parametrize("residual", [None, "owner", "sidecar", "task_input", "broker", "parent", "nested"])
@pytest.mark.parametrize("runtime_mode", ("retry", "cas"))
@pytest.mark.requires_root
def test_retry_checks_all_fixed_old_paths_and_parent_and_nested_labels(
    residual: str | None,
    runtime_mode: str,
) -> None:
    """实际隔离父 FD 上逐一证明旧名称缺失，并拒绝两个实际容器标签族的残留。

    参数:
        residual（str | None）表示本次注入的单一旧宿主残留，空值验证全部缺失的正常路径。
        runtime_mode（str）选择重试严格拒绝或 CAS 暂保留保护，两者复用同一缺席核心。
    """
    with tempfile.TemporaryDirectory(prefix="lyraflock-kb-import-retry-", dir="/tmp") as directory:
        approved = Path(directory)
        (approved / "runs" / _RUN).mkdir(parents=True, mode=0o700)
        with bind_isolated_deployment_paths_v1(
            approved_test_root=approved, run_ref=_RUN,
            instance_resources=WORKBENCH_RESOURCES,
        ) as paths:
            engine = object.__new__(PosixDockerOneShotHostTaskEngineV1)
            engine._deployment_paths = paths
            engine._docker = Path("/usr/bin/docker")
            engine._task_state_root = paths.host_path(Path("/run/lyraflock-kb/task-state"))
            engine._task_input_root = paths.host_path(Path("/run/lyraflock-kb/task-input"))
            engine._content_task_broker_root = paths.host_path(Path("/run/lyraflock-kb/content-task-broker"))
            for root in (engine._task_state_root, engine._task_input_root, engine._content_task_broker_root):
                root.mkdir(parents=True, mode=0o700)
            names = {
                "owner": engine._direct_recovery_record_path_v1(_OLD),
                "sidecar": engine._direct_recovery_container_id_path_v1(_OLD),
                "task_input": engine._task_input_root / _OLD,
                "broker": engine._content_task_broker_root / _OLD,
            }
            if residual in names:
                names[residual].write_bytes(b"old")
            observed: list[tuple[str, ...]] = []

            def run(arguments: Sequence[str], timeout_seconds: int, check: bool) -> subprocess.CompletedProcess[str]:
                """用实际请求标签返回本次注入的容器清单，不提供清理成功替身。

                参数:
                    arguments（Sequence[str]）表示固定 docker ps 完整参数。
                    timeout_seconds（int）表示现驱动固定超时。
                    check（bool）表示是否由执行器对非零退出抛出异常，本夹具仅返回只读列表结果。

                返回:
                    subprocess.CompletedProcess[str]: 仅指定旧操作标签命中时返回一个全长容器 ID。
                """
                assert timeout_seconds == 30 and not check
                observed.append(tuple(arguments))
                target = "operation_ref" if residual == "parent" else "com.lyraflock-kb.operation-ref"
                present = residual in {"parent", "nested"} and f"label={target}={_OLD}" in arguments
                return subprocess.CompletedProcess(arguments, 0, "a" * 64 + "\n" if present else "", "")

            # 故障注入替身：只替换 Docker 列举结果以注入残留，路径及稳定 FD 仍走真实 Linux。
            engine._run = run  # type: ignore[method-assign]
            binding = ImportPackageIdentityContextBindingV1(_NEW, _SPACE, "sha256:" + "a" * 64, _OLD)
            if runtime_mode == "cas":
                producer = CasProducerIdentityV1(_NEW, _SPACE, _OLD, "build", _NEW, _RUN, "sha256:" + "a" * 64)
                assert engine.require_cas_producer_absent(producer) is (residual is None)
            elif residual is None:
                engine._require_import_retry_previous_absent_v1(binding)
                assert len(observed) == 2 and all("--all" in command for command in observed)
            else:
                with pytest.raises(LocalLauncherFailure, match="import_retry_previous_"):
                    engine._require_import_retry_previous_absent_v1(binding)


@pytest.mark.skipif(os.name != "posix" or not hasattr(os, "geteuid") or os.geteuid() != 0, reason="真实 root POSIX FD")
@pytest.mark.parametrize(
    "residual", (None, "owner", "cleanup", "sidecar", "intent", "input", "result", "secret", "container")
)
@pytest.mark.requires_root
def test_cas_terminal_recovery_keeps_token_until_all_executor_residuals_absent(residual: str | None) -> None:
    """冷重启不借旧票据或年龄；原删除者任一残留均保留槽位。

    参数:
        residual（str | None）表示注入的原 outbox 残留名称，空值验证真实 FD 缺席检查。
    """
    with tempfile.TemporaryDirectory(prefix="lyraflock-kb-cas-terminal-", dir="/tmp") as directory:
        approved = Path(directory)
        (approved / "runs" / _RUN).mkdir(parents=True, mode=0o700)
        with bind_isolated_deployment_paths_v1(
            approved_test_root=approved, run_ref=_RUN,
            instance_resources=WORKBENCH_RESOURCES,
        ) as paths:
            engine = object.__new__(PosixDockerOneShotHostTaskEngineV1)
            engine._deployment_paths = paths
            engine._docker = Path("/usr/bin/docker")
            engine._instances = {}
            engine._task_state_root = paths.host_path(Path("/run/lyraflock-kb/task-state"))
            engine._task_input_root = paths.host_path(Path("/run/lyraflock-kb/task-input"))
            engine._task_result_root = paths.host_path(Path("/run/lyraflock-kb/task-result"))
            engine._task_secret_root = paths.host_path(Path("/run/lyraflock-kb/task-secret"))
            for root in (
                engine._task_state_root,
                engine._task_input_root,
                engine._task_result_root,
                engine._task_secret_root,
            ):
                root.mkdir(parents=True, mode=0o700)
            names = {
                "owner": engine._task_state_root / (_OLD + ".json"),
                "cleanup": engine._task_state_root / (_OLD + ".cleanup.json"),
                "sidecar": engine._task_state_root / (_OLD + ".container-id"),
                "intent": engine._producer_create_intent_path_v1(_OLD),
                "input": engine._task_input_root / _OLD,
                "result": engine._task_result_root / _OLD,
                "secret": engine._task_secret_root / _OLD,
            }
            if residual in names:
                names[residual].write_bytes(b"original")

            def run(arguments: Sequence[str], timeout_seconds: int, check: bool) -> subprocess.CompletedProcess[str]:
                """仅替换 Docker 原 outbox 全状态列表，路径和 FD 仍实际检查。"""
                assert "--all" in arguments and "--no-trunc" in arguments and f"label=outbox_ref={_OLD}" in arguments
                assert timeout_seconds == 30 and check is False
                return subprocess.CompletedProcess(arguments, 0, "a" * 64 + "\n" if residual == "container" else "", "")

            # 故障注入替身：只替换实际容器清单，不提供文件清理或成功年龄。
            engine._run = run  # type: ignore[method-assign]
            digest = "sha256:" + "a" * 64
            inspection = CasReclaimTerminalInspectionV1(
                _OLD,
                _NEW,
                _SPACE,
                1,
                digest,
                CasDeletionSlotV1(_OLD, _NEW, 1, 17),
                digest,
                digest,
            )
            assert engine.require_completed_cas_reclaim_absent(inspection) is (residual is None)
            assert residual not in names or names[residual].exists()
