"""验证部署计划、候选与晋级阶段、宿主文件和历史清理行为。"""

from __future__ import annotations

import contextlib
import copy
import dataclasses
import inspect
import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import cast
from unittest.mock import MagicMock, Mock

import pytest

import deploy.control_plane.attempts as control_attempts
import deploy.control_plane.build as control_build
import deploy.control_plane.candidate as control_candidate
import deploy.control_plane.contracts as control_contracts
import deploy.control_plane.diagnostics as control_diagnostics
import deploy.control_plane.knowledge_query as control_query
import deploy.control_plane.local_io as control_local_io
import deploy.control_plane.phase_execution as control_phase_execution
import deploy.control_plane.planning as control_planning
import deploy.control_plane.promotion as control_promotion
import deploy.control_plane.runtime_evidence as control_runtime_evidence
import deploy.control_plane.state_store as control_state_store
import deploy.control_plane.storage as control_storage
from agent_contracts.deployment.configuration import (
    DEPLOYMENT_PROFILE_SCHEMA,
    DEPLOYMENT_SECRET_BINDINGS,
    DEPLOYMENT_TLS_BINDINGS,
    DeploymentSecretBinding,
    DeploymentTlsBinding,
    deployment_input_specs_by_derived_value_kind,
    deployment_input_specs_by_role,
)
from agent_contracts.deployment.container import (
    DEPLOYMENT_IMAGE_SPECS,
    deployment_image_specs_by_role,
)
from agent_contracts.deployment.layout import DeploymentLayout, DeploymentReleaseLayout
from agent_contracts.deployment.probes.self_check import render_deployment_self_check_receipt
from agent_contracts.deployment.python_runtime import RELEASE_IDENTITY_PATH
from agent_contracts.deployment.release import (
    DEPLOYMENT_RELEASE_INPUT_SPECS,
    deployment_file_tree_digest,
)
from agent_contracts.deployment.runtime_layout import (
    STORAGE_GENERATION_CONTROL_PATH,
)
from agent_contracts.deployment.storage.backup import (
    POSTGRES_BACKUP_PREVIEW_SCHEMA,
    POSTGRES_BACKUP_PRUNE_RESULT_SCHEMA,
    POSTGRES_BACKUP_VERIFICATION_SCHEMA,
    PostgresBackupCommand,
)
from agent_contracts.deployment.storage.generation import (
    STORAGE_GENERATION_STATE_FILE_NAME,
    STORAGE_GENERATION_STATE_FORMAT_VERSION,
    StorageGenerationCommand,
)
from agent_contracts.release_identity import (
    CONVERSATION_SCHEMA_VERSION,
    IDENTITY_SCHEMA_VERSION,
    OCR_SCHEMA_VERSION,
    UPLOAD_SCHEMA_VERSION,
)
from deploy import host_file_security
from deploy.bounded_subprocess import BoundedProcessExecutable, BoundedProcessResult, RegisteredPythonExecutable
from deploy.control_plane.contracts import (
    CompletedCommand,
    DeploymentControlError,
)
from deploy.control_plane.local_io import (
    SubprocessCommandRunner,
    sha256_bytes,
)
from deploy.control_plane.phase_journal import PromotionJournal, phase_progress, promotion_untouched
from deploy.edge_public_identity import EdgePublicIdentityMaterial
from deploy.json_contract import canonical_json_bytes
from scripts.common.repository_layout import REPOSITORY_ROOT as _ROOT
from scripts.common.stable_file_input import StableFileInputError
from scripts.operations.edge_security import install as edge_install
from scripts.operations.edge_security.runtime import (
    EdgeSecurityError,
    parse_deployment_environment,
)
from tests.unit.deployment.self_check_support import sample_self_check_receipt
from tests.unit.deployment.support import TEST_CONTROL_ENVIRONMENT, synthetic_knowledge_query_binding
from tests.unit.deployment.support import (
    PlanRunner as _PlanRunner,
)
from tests.unit.deployment.support import (
    StaticCommandRunner as _StaticRunner,
)
from tests.unit.deployment.support import (
    allow_executor_owned_deployment_layout as _allow_executor_owned_deployment_layout,
)
from tests.unit.deployment.support import (
    build_candidate_context as _build_context,
)
from tests.unit.deployment.support import (
    create_managed_layout as _create_managed_layout,
)
from tests.unit.deployment.support import (
    diagnostic_code as _diagnostic_code,
)
from tests.unit.deployment.support import isolated_knowledge_query_host as isolated_knowledge_query_host
from tests.unit.deployment.support import (
    profile_values as _profile_values,
)
from tests.unit.deployment.support import (
    promotion_executor as _promotion_executor,
)
from tests.unit.deployment.support import (
    promotion_plan_document as _promotion_plan_document,
)
from tests.unit.deployment.support import (
    promotion_plan_fields as _promotion_plan_fields,
)
from tests.unit.deployment.support import (
    promotion_readiness_receipt as _promotion_readiness_receipt,
)
from tests.unit.deployment.support import runtime_release as _runtime_release
from tests.unit.deployment.support import synthetic_root_ownership as _synthetic_root_ownership


class _Clock:
    """提供可由测试阶段直接推进的确定性单调时钟。"""

    def __init__(self) -> None:
        """从零时刻初始化独占测试时钟。"""

        self.value = 0.0

    def __call__(self) -> float:
        """返回当前合成单调时间。

        返回:
            float: 可由测试阶段直接推进的单调秒数。
        """

        return self.value


class _ConfirmationEqualityTrap:
    """模拟同时可调用且可伪造字符串相等的恶意确认对象。"""

    def __init__(self) -> None:
        """初始化用于证明边界未触发魔术方法的调用记录。"""

        self.calls: list[str] = []

    def __bool__(self) -> bool:
        """记录布尔绕路尝试并把对象伪装为非空输入。

        返回:
            bool: 始终返回 ``True``，把非字符串确认输入伪装为非空值。
        """

        self.calls.append("bool")
        return True

    def __eq__(self, _other: object) -> bool:
        """记录相等绕路尝试并伪报与任意确认词相等。

        参数:
            _other（object）表示控制面生成的预期确认词。

        返回:
            bool: 始终返回 ``True``，伪报与任意确认词相等。
        """

        self.calls.append("eq")
        return True

    def __call__(self) -> None:
        """记录把确认输入误当策略回调执行的尝试。"""

        self.calls.append("call")


def _write_json(path: Path, value: object) -> None:
    """向临时控制目录写入规范 JSON。

    参数:
        path（Path）表示 pytest 临时控制目录内的目标文件。
        value（object）表示可由中央规范编码器序列化的文档。
    """

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(canonical_json_bytes(value) + b"\n")


def _candidate_terminal_journal_fields() -> dict[str, object]:
    """构造与当前候选阶段及镜像目录闭合的终态结构字段。"""

    phase_names = [phase.name for phase in control_candidate.CANDIDATE_PHASES]
    return {
        "candidate_validation_attempt": {
            "schema": "lyraflockDeploymentCandidateValidationAttempt/v1",
            "sequence": 1,
            "started_at": "2026-08-01T00:00:00Z",
        },
        "completed_phases": phase_names,
        "inflight_phase": None,
        "phase_evidence": {name: {"synthetic": True} for name in phase_names},
        "image_ids": {
            role: f"sha256:{index:064x}" for index, role in enumerate(deployment_image_specs_by_role(), start=1)
        },
    }


def _promotion_commit_documents(
    tmp_path: Path,
) -> tuple[
    DeploymentLayout,
    dict[str, object],
    dict[str, object],
    Path,
    dict[str, object],
]:
    """建立可真实持久化并通过首次索引复核的最小正式提交文档。

    参数:
        tmp_path（Path）表示当前测试独占的临时目录。

    返回:
        tuple[DeploymentLayout, dict[str, object], dict[str, object], Path, dict[str, object]]:
            依次返回受控布局、计划、可变 run、run 路径和原始登记索引。
    """

    layout = DeploymentLayout(tmp_path / "deployment")
    _create_managed_layout(layout)
    plan_id = "e" * control_local_io.PLAN_ID_HEX_LENGTH
    release_id = "release-target"
    candidate_ref = "candidate-target"
    plan = {
        **_promotion_plan_document(plan_id),
        "release": {
            "release_id": release_id,
            "candidate_ref": candidate_ref,
        },
    }
    index: dict[str, object] = {
        "schema": control_state_store.INDEX_SCHEMA,
        "deployments": {
            plan_id: {
                "release_id": release_id,
                "candidate_ref": candidate_ref,
            },
        },
    }
    _write_json(layout.deployment_index_file, index)
    run: dict[str, object] = {
        **_candidate_terminal_journal_fields(),
        "schema": control_contracts.RUN_SCHEMA,
        "plan_id": plan_id,
        "status": control_contracts.DeploymentRunStatus.CANDIDATE_PASSED.value,
        "promotion_completed_phases": [],
        "promotion_inflight_phase": None,
        "promotion_rollback_inflight_phase": None,
        "promotion_phase_evidence": {},
    }
    return layout, plan, run, layout.run_file(plan_id), index


def _registered_plan_document(
    *,
    layout: DeploymentLayout,
    release_id: str,
    candidate_ref: str,
    marker: str,
) -> dict[str, object]:
    """构造可按内容摘要加载的最小当前历史 plan。

    参数:
        release_id（str）表示历史 release 引用。
        candidate_ref（str）表示历史 candidate 引用。
        marker（str）表示三类镜像共享的合成版本标记。

    返回:
        dict[str, object]: plan ID 与正文摘要闭合的历史计划。
    """

    body: dict[str, object] = {
        **_promotion_plan_fields(layout.root),
        "release": {
            "release_id": release_id,
            "candidate_ref": candidate_ref,
        },
        "build": {"images": {role: f"example.invalid/{role}:{marker}" for role in deployment_image_specs_by_role()}},
    }
    plan_id = sha256_bytes(canonical_json_bytes(body))[: control_local_io.PLAN_ID_HEX_LENGTH]
    return {**body, "plan_id": plan_id}


def _write_registered_history_pair(
    layout: DeploymentLayout,
    *,
    release_id: str,
    candidate_ref: str,
    marker: str,
    status: control_contracts.DeploymentRunStatus = control_contracts.DeploymentRunStatus.CANDIDATE_PASSED,
) -> tuple[str, dict[str, str]]:
    """写入摘要、Schema 与索引身份闭合的合成 plan/run 对。

    参数:
        layout（DeploymentLayout）表示测试控制目录布局。
        release_id（str）表示待登记的 release 引用。
        candidate_ref（str）表示待登记的 candidate 引用。
        marker（str）表示历史镜像版本标记。
        status（control_contracts.DeploymentRunStatus）表示 run journal 终态。

    返回:
        tuple[str, dict[str, str]]: 计划 ID 与可写入索引的 release/candidate 身份。
    """

    plan = _registered_plan_document(
        layout=layout,
        release_id=release_id,
        candidate_ref=candidate_ref,
        marker=marker,
    )
    plan_id = str(plan["plan_id"])
    _write_json(layout.plan_file(plan_id), plan)
    _write_json(
        layout.run_file(plan_id),
        {
            "schema": control_contracts.RUN_SCHEMA,
            "plan_id": plan_id,
            "status": status.value,
        },
    )
    return plan_id, {
        "release_id": release_id,
        "candidate_ref": candidate_ref,
    }


@pytest.mark.parametrize("invalid_case", ["invalid_warning", "boolean_sequence", "float_sequence", "missing_attempt",
                                          "null_attempt", "unexpected_sequence"])
def test_install_rejects_invalid_attempt_before_state_change(invalid_case: str) -> None:
    """原安装证据不足时拒绝续跑，并保持安装记录不变。"""
    attempt: dict[str, object] = {
        "schema": "lyraflockDeploymentPromotionAttempt/v1",
        "sequence": 1,
        "started_at": "2026-08-28T00:00:00Z",
    }
    run: dict[str, object] = {
        **_candidate_terminal_journal_fields(),
        "status": control_contracts.DeploymentRunStatus.PROMOTING.value,
        "promotion_attempt": attempt,
    }
    if invalid_case == "missing_attempt":
        del run["promotion_attempt"]
    elif invalid_case == "null_attempt":
        run["promotion_attempt"] = None
    elif invalid_case == "invalid_warning":
        run["operational_warnings"] = ["UNREGISTERED_DEPLOYMENT_WARNING"]
    else:
        attempt["sequence"] = {"boolean_sequence": True, "float_sequence": 1.0, "unexpected_sequence": 2}[invalid_case]
    original_run = canonical_json_bytes(run)
    with pytest.raises(DeploymentControlError) as captured:
        control_attempts.ensure_promotion_attempt(run)
    assert _diagnostic_code(captured) == "PROMOTION_JOURNAL_DRIFT"
    assert canonical_json_bytes(run) == original_run


@pytest.mark.parametrize("drift", ["unexpected", "missing", "hard_link", "directory_alias"])
def test_release_closure_rechecks_changed_descendants(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    drift: str,
) -> None:
    """每次独立闭包核验都拒绝新增、缺失、链接或目录别名，不能沿用上次目录判断。"""

    release = DeploymentReleaseLayout(tmp_path / "release")
    parent = release.root / "package"
    parent.mkdir(parents=True)
    source = parent / "material.py"
    source.write_bytes(b"VALUE = 1\n")
    release.snapshot_manifest.parent.mkdir(parents=True, exist_ok=True)
    release.snapshot_manifest.write_bytes(b"{}\n")
    monkeypatch.setattr(control_state_store, "_is_root_exclusive_entry", lambda _metadata: True)
    control_state_store._verify_release_tree_closure(
        release,
        tracked_files=("package/material.py",),
        require_candidate_materials=False,
    )
    junction: Path | None = None
    if drift == "unexpected":
        (parent / "unregistered.py").write_bytes(b"VALUE = 2\n")
    elif drift == "missing":
        source.unlink()
    elif drift == "hard_link":
        os.link(source, tmp_path / "material-link.py")
    elif drift == "directory_alias":
        outside = tmp_path / "original-package"
        parent.rename(outside)
        if os.name == "nt":
            import _winapi

            create_junction = getattr(_winapi, "CreateJunction", None)
            assert callable(create_junction)
            create_junction(str(outside), str(parent))
            junction = parent
        else:
            parent.symlink_to(outside, target_is_directory=True)
    try:
        with pytest.raises(DeploymentControlError) as changed:
            control_state_store._verify_release_tree_closure(
                release,
                tracked_files=("package/material.py",),
                require_candidate_materials=False,
            )
        assert _diagnostic_code(changed) == "RELEASE_SNAPSHOT_DRIFT"
    finally:
        if junction is not None:
            junction.rmdir()


@pytest.mark.parametrize("aliased_level", ["direct_parent", "ancestor"])
def test_release_closure_rejects_directory_alias_created_during_enumeration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    aliased_level: str,
) -> None:
    """目录枚举后被别名替换时，即使子叶保持原 inode 和字节，本次核验仍必须拒绝。"""

    release = DeploymentReleaseLayout(tmp_path / "release")
    package = release.root / "package"
    parent = package / "nested"
    parent.mkdir(parents=True)
    source = parent / "material.py"
    source.write_bytes(b"VALUE = 1\n")
    release.snapshot_manifest.parent.mkdir(parents=True, exist_ok=True)
    release.snapshot_manifest.write_bytes(b"{}\n")
    monkeypatch.setattr(control_state_store, "_is_root_exclusive_entry", lambda _metadata: True)
    original_parent_inode = parent.stat().st_ino
    original_rglob = Path.rglob
    selected = parent if aliased_level == "direct_parent" else package
    outside = tmp_path / "original-directory"
    replaced = False

    def replace_after_directory_yield(path: Path, pattern: str) -> Iterator[Path]:
        """先取得真实叶路径，再将已核验父级改成别名；该叶仍交给本次核验。"""

        nonlocal replaced
        for item in original_rglob(path, pattern):
            if path == release.root and item == source:
                selected.rename(outside)
                if os.name == "nt":
                    import _winapi

                    create_junction = getattr(_winapi, "CreateJunction", None)
                    assert callable(create_junction)
                    create_junction(str(outside), str(selected))
                else:
                    selected.symlink_to(outside, target_is_directory=True)
                replaced = True
            yield item

    monkeypatch.setattr(Path, "rglob", replace_after_directory_yield)
    try:
        with pytest.raises(DeploymentControlError) as changed:
            control_state_store._verify_release_tree_closure(
                release,
                tracked_files=("package/nested/material.py",),
                require_candidate_materials=False,
            )
        assert replaced
        assert _diagnostic_code(changed) == "RELEASE_SNAPSHOT_DRIFT"
        assert parent.stat().st_ino == original_parent_inode
        assert source.read_bytes() == b"VALUE = 1\n"
    finally:
        if replaced:
            if os.name == "nt":
                selected.rmdir()
            else:
                selected.unlink()


def test_observation_log_severity_uses_structured_level_as_truth() -> None:
    """结构化级别区分关键/普通错误，INFO 名称及消息内 Unicode 分隔符不得制造告警。"""

    streams = (
        "\n".join(
            (
                json.dumps(
                    {
                        "level": "info",
                        "logger": "uvicorn.error",
                        "message": "Application startup complete.\u0085quoted fatal error\u2028quoted exception"
                        "\u2029quoted fatal error",
                    },
                    ensure_ascii=False,
                ),
                json.dumps(
                    {
                        "level": "ERROR",
                        "logger": "application",
                        "message": "request failed",
                    }
                ),
                json.dumps(
                    {
                        "level": "critical",
                        "logger": "application",
                        "message": "worker stopped",
                    }
                ),
                json.dumps(
                    {
                        "level": "warning",
                        "message": "the word error is diagnostic context",
                    }
                ),
            )
        ),
        "plain exception event\nfatal error in runtime\nnormal line",
    )

    assert control_promotion._runtime_log_event_counts(streams) == (2, 2)


@pytest.mark.parametrize(
    ("phase_timeout", "command_durations", "expected_code", "expected_timeouts"),
    (
        (30, (20.0, 10.0), "PROMOTION_STAGE_DEADLINE_BREACHED", (30.0, 10.0)),
        (700, (400.0, 300.0), "PROMOTION_STAGE_DEADLINE_BREACHED", (700.0, 300.0)),
    ),
)
def test_install_commands_consume_one_absolute_stage_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    phase_timeout: int,
    command_durations: tuple[float, float],
    expected_code: str,
    expected_timeouts: tuple[float, float],
) -> None:
    """同一阶段的命令共享绝对期限，预算耗尽后不得再启动进程。"""

    clock = _Clock()
    observed_timeouts: list[float] = []
    inverse_calls: list[str] = []

    def fake_run(
        _executable: BoundedProcessExecutable,
        _arguments: Sequence[str],
        **options: object,
    ) -> BoundedProcessResult:
        """记录本条命令拿到的剩余预算并推进确定性单调时钟。"""

        timeout = options.get("timeout_seconds")
        assert isinstance(timeout, float)
        observed_timeouts.append(timeout)
        clock.value += command_durations[len(observed_timeouts) - 1]
        return BoundedProcessResult(0, b"", b"", False, False, False, True)

    def run_three_commands(executor: control_promotion.PromotionExecutor) -> None:
        """尝试连续启动三条命令，第三条应在 subprocess 边界前失败关闭。"""

        for _index in range(3):
            executor.runner.run(("docker", "version"))

    phase = control_contracts.DeploymentPhaseSpec(
        name="production_preflight_passed",
        action=run_three_commands,
        rollback=lambda _executor: inverse_calls.append("undo-install"),
        resume_verifier=lambda *_args: None,
        timeout_seconds=phase_timeout,
    )
    boundary = dataclasses.replace(phase, name="new_edge_started", predecessor=phase.name)
    monkeypatch.setattr(control_promotion, "PROMOTION_PHASES", (phase, boundary))
    monkeypatch.setattr(control_local_io, "run_bounded_process", fake_run)
    monkeypatch.setattr(control_state_store, "atomic_write", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        control_promotion,
        "require_index_registration",
        lambda *_args, **_kwargs: None,
    )
    runner = SubprocessCommandRunner(control_environment=TEST_CONTROL_ENVIRONMENT)
    run: dict[str, object] = {
        "schema": control_contracts.RUN_SCHEMA,
        "plan_id": "a" * control_local_io.PLAN_ID_HEX_LENGTH,
        "promotion_completed_phases": [],
        "promotion_inflight_phase": None,
        "promotion_phase_evidence": {},
    }
    executor = _promotion_executor(
        tmp_path,
        run,
        runner=runner,
        monotonic=clock,
        sleep=lambda _seconds: None,
    )

    with pytest.raises(DeploymentControlError) as captured:
        executor.execute()

    assert _diagnostic_code(captured) == expected_code
    assert observed_timeouts == list(expected_timeouts)
    assert inverse_calls == ["undo-install"]
    assert runner.command_timeout_seconds == 1800


def test_inverse_resume_ignores_failed_new_runtime_verifier(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """撤销未提交安装只复核不可变证据，故障中的运行态不阻止清理。"""

    inverse_calls: list[str] = []

    def reject_forward_runtime(*_args: object) -> None:
        raise AssertionError("inverse 不得调用新运行态正向验证器")

    phase = control_contracts.DeploymentPhaseSpec(
        name="new_backend_started",
        action=lambda _executor: None,
        rollback=lambda _executor: inverse_calls.append("undo-install"),
        resume_verifier=reject_forward_runtime,
        resume_verification_domain=(control_contracts.DeploymentResumeVerificationDomain.PRODUCTION_RUNTIME),
    )
    boundary = dataclasses.replace(phase, name="new_edge_started", predecessor=phase.name)
    monkeypatch.setattr(control_promotion, "PROMOTION_PHASES", (phase, boundary))
    monkeypatch.setattr(control_state_store, "atomic_write", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        control_promotion,
        "require_index_registration",
        lambda *_args, **_kwargs: None,
    )
    run: dict[str, object] = {
        "schema": control_contracts.RUN_SCHEMA,
        "promotion_completed_phases": [phase.name],
        "promotion_phase_evidence": {phase.name: {"synthetic": True}},
        "promotion_inflight_phase": None,
        "promotion_rollback_inflight_phase": phase.name,
    }
    executor = _promotion_executor(tmp_path, run)

    with pytest.raises(DeploymentControlError) as captured:
        executor.execute()
    assert _diagnostic_code(captured) == "PROMOTION_INTERRUPTED_ROLLED_BACK"

    assert inverse_calls == ["undo-install"]
    assert run["promotion_completed_phases"] == []


def test_promotion_stage_order_and_grouped_time_budgets_are_fixed() -> None:
    """安装只运行必要阶段，各阶段共享自己的绝对期限。"""

    phases = {phase.name: phase for phase in control_promotion.PROMOTION_PHASES}
    names = tuple(phases)
    assert names == (
        "production_preflight_passed",
        "shared_network_ready",
        "new_backend_started",
        "new_gateway_created",
        "new_edge_installed",
        "new_edge_started",
        "new_release_accepted",
        "new_release_observed",
    )
    assert (
        sum(int(phases[name].timeout_seconds or 0) for name in ("shared_network_ready", "new_backend_started")) == 120
    )
    assert (
        sum(
            int(phases[name].timeout_seconds or 0)
            for name in (
                "new_gateway_created",
                "new_edge_installed",
                "new_edge_started",
            )
        )
        == 100
    )
    assert phases["new_release_accepted"].timeout_seconds == 45


@pytest.mark.parametrize("recorded_seconds", (None, 20))
def test_edge_install_deadline_matches_registered_budget(recorded_seconds: int | None) -> None:
    """边缘安装只接受当前阶段预算，旧登记值不能作为有效恢复记录。"""
    phases = control_promotion.PROMOTION_PHASES
    names = [phase.name for phase in phases]
    position = names.index("new_edge_installed")
    seconds = phases[position].timeout_seconds if recorded_seconds is None else recorded_seconds
    run: dict[str, object] = {
        "promotion_completed_phases": names[:position],
        "promotion_inflight_phase": names[position],
        "promotion_rollback_inflight_phase": None,
        "promotion_phase_evidence": {name: {} for name in names[:position]},
        "promotion_stage_deadlines_seconds": {
            phase.name: seconds if phase.name == names[position] else phase.timeout_seconds
            for phase in phases[:position + 1]
        },
    }
    if recorded_seconds is None:
        state = phase_progress(run, control_promotion.PROMOTION_PHASES, promotion=True)
        assert state.attempted == tuple(names[:position + 1])
    else:
        with pytest.raises(DeploymentControlError) as captured:
            phase_progress(run, control_promotion.PROMOTION_PHASES, promotion=True)
        assert _diagnostic_code(captured) == "PROMOTION_JOURNAL_DRIFT"


@pytest.mark.parametrize("acl_fails", (False, True))
@pytest.mark.usefixtures("isolated_knowledge_query_host")
def test_backend_start_requires_network_protection_before_first_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, acl_fails: bool,
) -> None:
    """安装时先配置 ACL/MSS，保护失败则不得启动可外连后端。"""

    executor = _promotion_executor(tmp_path, {})
    calls: list[str] = []
    monkeypatch.setattr(control_promotion, "load_release_topology", lambda _root: control_planning.load_topology(_ROOT))
    monkeypatch.setattr(control_promotion, "verify_registered_release_environment", lambda *_args, **_kwargs: None)

    def runtime(root: Path, policy: object, runner: object, *, command: str = "validate") -> None:
        assert root == executor.new_release and policy is executor.new_policy and runner is executor.runner
        calls.append(command)
        if acl_fails:
            raise RuntimeError("ACL failed")

    def compose(*_args: object) -> CompletedCommand:
        calls.append("backend-up")
        raise RuntimeError("backend reached")

    monkeypatch.setattr(control_promotion, "_run_edge_runtime", runtime, raising=False)
    monkeypatch.setattr(control_promotion, "compose_for_release", compose)
    with pytest.raises(RuntimeError, match="ACL failed" if acl_fails else "backend reached"):
        executor._phase_start_new_backend()
    assert calls == (["acl-apply"] if acl_fails else ["acl-apply", "backend-up"])


@pytest.mark.usefixtures("isolated_knowledge_query_host")
def test_incomplete_install_removes_only_owned_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """撤销未提交安装时先停写和撤销网络，保留正式存储。"""

    run: dict[str, object] = {
        "promotion_completed_phases": ["production_preflight_passed"],
        "promotion_phase_evidence": {
            "production_preflight_passed": {"storage_revision": 0},
        },
    }
    executor = _promotion_executor(tmp_path, run)
    calls: list[str] = []
    monkeypatch.setattr(executor, "_assert_edge_inactive", lambda: calls.append("edge-stopped"))
    monkeypatch.setattr(executor, "_assert_shared_network_endpoints", lambda _value: calls.append("network-empty"))

    def compose(_release: Path, _runner: object, *arguments: str) -> CompletedCommand:
        calls.append(" ".join(arguments))
        return CompletedCommand((), 0, "", "")

    def network_cleanup(root: Path, policy: object, runner: object, *, command: str) -> None:
        assert root == executor.new_release and command == "acl-remove"
        assert calls[-2:] == ["edge-stopped", "network-empty"]
        assert calls[:3] == ["ps --all -q", "down --remove-orphans", "ps --all -q"]
        calls.append("network-cleaned")

    monkeypatch.setattr(control_promotion, "_run_edge_runtime", network_cleanup)

    monkeypatch.setattr(control_promotion, "compose_for_release", compose)
    monkeypatch.setattr(executor, "_production_storage_command", lambda *_args: pytest.fail("不得触碰正式数据"))
    executor._rollback_remove_new_project()
    assert calls[-1] == "network-cleaned"


def test_active_release_must_be_exactly_inside_registered_layout(
    tmp_path: Path,
) -> None:
    """同名外部目录不能借活动指针或 journal 冒充登记 release。"""

    layout = DeploymentLayout(tmp_path / "deployments")
    expected = layout.release_layout("release-one").root
    assert (
        control_state_store.require_layout_release_path(
            layout,
            expected,
            key="active release",
        )
        == expected
    )

    with pytest.raises(DeploymentControlError) as external:
        control_state_store.require_layout_release_path(
            layout,
            tmp_path / "outside" / "release-one",
            key="active release",
        )
    assert _diagnostic_code(external) == "ACTIVE_RELEASE_LAYOUT_DRIFT"


def test_target_compose_project_must_be_empty_before_install(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """停服前不得复用目标项目中未由当前 run 登记的同名容器。"""

    observed: list[tuple[str, ...]] = []

    def compose(
        _release_root: Path,
        _runner: control_contracts.CommandRunner,
        *arguments: str,
    ) -> CompletedCommand:
        observed.append(arguments)
        return CompletedCommand(("docker", "compose"), 0, "a" * 64, "")

    monkeypatch.setattr(control_promotion, "compose_for_release", compose)
    with pytest.raises(DeploymentControlError) as occupied:
        control_promotion._require_empty_target_compose_project(
            tmp_path / "release",
            Mock(spec=control_contracts.CommandRunner),
        )
    assert _diagnostic_code(occupied) == "TARGET_COMPOSE_PROJECT_NOT_EMPTY"
    assert observed == [("ps", "--all", "--quiet")]


def test_stable_input_readers_reject_ambiguous_files_and_syntax(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """稳定输入读取拒绝越界、链接、歧义 JSON、非有限数与解析器容量溢出。"""

    plain = tmp_path / "plain.txt"
    plain.write_bytes(b"abc")
    assert host_file_security.read_stable_bytes(plain, maximum_bytes=3) == b"abc"
    with pytest.raises(OSError):
        host_file_security.read_stable_bytes(plain, maximum_bytes=-1)
    with pytest.raises(OSError):
        host_file_security.read_stable_bytes(plain, maximum_bytes=2)
    empty = tmp_path / "empty.txt"
    empty.write_bytes(b"")
    assert host_file_security.read_stable_bytes(empty, maximum_bytes=0) == b""
    with monkeypatch.context() as patch:
        patch.setattr(host_file_security, "open_stable_regular_file_descriptor", Mock(side_effect=StableFileInputError))
        with pytest.raises(OSError):
            host_file_security.read_stable_bytes(plain, maximum_bytes=3)

    hard_link = tmp_path / "hard-link.txt"
    os.link(plain, hard_link)
    with pytest.raises(OSError):
        control_local_io.read_entire_stable_file(plain)
    hard_link.unlink()

    json_path = tmp_path / "input.json"
    valid_document = {"ok": True, "number": 1.5, "说明": "正常"}
    _write_json(json_path, valid_document)
    assert control_local_io.load_json_file(json_path, label="input") == valid_document
    assert control_local_io.single_inspect_document(json.dumps([valid_document])) == valid_document
    invalid_documents = (
        b"[]",
        b'{"same":1,"same":2}',
        b'{"number":NaN}',
        b'{"number":Infinity}',
        b'{"number":-Infinity}',
        b'{"number":1e309}',
        b'{"nested":' + b"[" * 10000 + b"0" + b"]" * 10000 + b"}",
        b"\xff",
    )
    for invalid_document in invalid_documents:
        json_path.write_bytes(invalid_document)
        with pytest.raises(DeploymentControlError) as captured:
            control_local_io.load_json_file(json_path, label="input")
        assert _diagnostic_code(captured) == "JSON_INPUT_INVALID"
        assert captured.value.human_locations == (json_path.as_posix(),)

    for invalid_document in invalid_documents[:-1]:
        with pytest.raises(ValueError):
            control_local_io.single_inspect_document("[" + invalid_document.decode("utf-8") + "]")
    for invalid_inspect in ("{}", "[]", "[{},{}]", "[1]"):
        with pytest.raises(ValueError):
            control_local_io.single_inspect_document(invalid_inspect)

    env_path = tmp_path / "input.env"
    env_path.write_text(
        "# comment\nALPHA =  ' one '  \nBETA=\"two\"\nEMPTY=\n",
        encoding="utf-8",
    )
    assert control_local_io.parse_env_file(env_path, label="input") == {
        "ALPHA": " one ",
        "BETA": "two",
        "EMPTY": "",
    }
    for env_content, expected in (
        ("BROKEN\n", "ENV_LINE_INVALID"),
        ("lower=value\n", "ENV_KEY_INVALID"),
        ("DUP=one\nDUP=two\n", "ENV_KEY_INVALID"),
        ("QUOTED=\"unfinished\n", "ENV_VALUE_INVALID"),
        ("CONTROL=bad\x00value\n", "ENV_VALUE_INVALID"),
        ("CONTROL=bad\tvalue\n", "ENV_VALUE_INVALID"),
        ("CONTROL=bad\x7fvalue\n", "ENV_VALUE_INVALID"),
    ):
        env_path.write_text(env_content, encoding="utf-8")
        with pytest.raises(DeploymentControlError) as captured:
            control_local_io.parse_env_file(env_path, label="input")
        assert _diagnostic_code(captured) == expected
        assert captured.value.human_locations == (env_path.as_posix(),)

    assert control_local_io.render_env({"B": "two", "A": "one"}) == b"A=one\nB=two\n"
    assert control_local_io.render_env({"A": '{"model":"abc"}'}) == b'A={"model":"abc"}\n'
    for value in (
        '"prod"', '"leading', '"', 'trailing"', r'path\component', '{"model":"abc"}', "two words",
        "tail\\", "two words\\\\", "unicode\u2028separator", "unicode\u2029separator", "unicode\x85separator",
    ):
        env_path.write_bytes(control_local_io.render_env({"A": value}).replace(b"\n", b"\r\n"))
        assert control_local_io.parse_env_file(env_path, label="input") == {"A": value}
        assert parse_deployment_environment(env_path) == {"A": value}
    for value in (
        "value$with-expansion", "'quoted'", "internal'quote", "two words\\", '"quoted\\', "tab\there",
        "control\x01here", "control\x7fhere",
    ):
        with pytest.raises(DeploymentControlError) as captured:
            control_local_io.render_env({"A": value})
        assert _diagnostic_code(captured) == "ENV_VALUE_NOT_RENDERABLE"


def test_source_parent_chain_is_discovered_once_from_the_source_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """跟踪文件的目录职责从源码根逐级发现，同一目录在一次快照内只复核一次。"""

    source_root = tmp_path / "source"
    tracked_parent = source_root / "package" / "module"
    tracked_parent.mkdir(parents=True)
    tracked_file = tracked_parent / "implementation.py"
    tracked_file.write_text("VALUE = 1\n", encoding="utf-8")
    observed: list[Path] = []
    canonical_directory_metadata = host_file_security.canonical_directory_metadata

    def record_directory(path: Path) -> os.stat_result:
        """记录目录复核并沿用真实 no-follow 校验。"""

        observed.append(path)
        return canonical_directory_metadata(path)

    monkeypatch.setattr(control_local_io, "_canonical_directory_metadata", record_directory)
    validated: set[Path] = set()
    with _synthetic_root_ownership():
        control_local_io.validate_source_parent_chain(source_root, tracked_file, validated)
        control_local_io.validate_source_parent_chain(source_root, tracked_file, validated)

        assert observed == [source_root, source_root / "package", tracked_parent]
        with pytest.raises(OSError):
            control_local_io.validate_source_parent_chain(
                source_root,
                tmp_path / "outside.py",
                validated,
            )


def test_source_parent_policy_accepts_only_root_owned_sticky_shared_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """标准 /tmp sticky 父级可保护 root 子目录；普通可写或非 root sticky 父级仍拒绝。"""

    monkeypatch.setattr(os, "name", "posix")

    def directory_metadata(mode: int, *, uid: int = 0) -> os.stat_result:
        """构造只包含父级保护判定所需字段的 POSIX 目录元数据。

        参数:
            mode（int）表示目录权限及 sticky bit。
            uid（int）表示目录所有者；默认模拟 root。

        返回:
            os.stat_result: 可供宿主路径保护策略读取的合成目录状态。
        """

        return os.stat_result((stat.S_IFDIR | mode, 0, 0, 1, uid, 0, 0, 0, 0, 0))

    assert host_file_security.is_root_protected_directory_entry(directory_metadata(0o755))
    assert host_file_security.is_root_protected_directory_entry(directory_metadata(0o1777))
    assert not host_file_security.is_root_protected_directory_entry(directory_metadata(0o777))
    assert not host_file_security.is_root_protected_directory_entry(directory_metadata(0o1777, uid=1000))


def test_root_protected_parent_chain_rejects_relative_and_unprotected_directories(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """源码父链拒绝相对路径和普通共享可写目录；工具父链仅接受 root 独占目录。"""

    monkeypatch.setattr(os, "name", "posix")

    def directory_metadata(mode: int) -> os.stat_result:
        """构造 root-owned POSIX 目录元数据供父链策略判定。"""

        return os.stat_result((stat.S_IFDIR | mode, 0, 0, 1, 0, 0, 0, 0, 0, 0))

    with pytest.raises(OSError):
        host_file_security.validate_root_protected_directory_chain(Path("relative"), set())

    trusted = tmp_path / "trusted-source-parent"
    validated = set(trusted.parents)
    monkeypatch.setattr(
        host_file_security,
        "canonical_directory_metadata",
        lambda _path: directory_metadata(0o755),
    )
    host_file_security.validate_root_protected_directory_chain(trusted, validated)
    assert trusted in validated

    unprotected = tmp_path / "shared-source-parent"
    monkeypatch.setattr(
        host_file_security,
        "canonical_directory_metadata",
        lambda _path: directory_metadata(0o777),
    )
    with pytest.raises(OSError):
        host_file_security.validate_root_protected_directory_chain(
            unprotected,
            set(unprotected.parents),
        )
    with pytest.raises(OSError):
        host_file_security.validate_root_exclusive_directory_chain(unprotected, set(unprotected.parents))
    monkeypatch.setattr(
        host_file_security,
        "canonical_directory_metadata",
        lambda _path: directory_metadata(0o755),
    )
    host_file_security.validate_root_exclusive_directory_chain(unprotected, set(unprotected.parents))


@pytest.fixture
def committed_git_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[Path, SubprocessCommandRunner, Callable[..., str]]]:
    """真实 Git 控制材料和干净提交；root 的受信父链不依赖 pytest 输出目录的属主。"""
    parent = (
        tempfile.TemporaryDirectory(prefix="lyraflock-git-source-", dir="/tmp")
        if sys.platform == "linux" and os.geteuid() == 0
        else contextlib.nullcontext(tmp_path)
    )
    with parent as directory:
        source = Path(directory) / "source"
        source.mkdir()
        executable = shutil.which("git")
        assert executable is not None

        def git(*arguments: str) -> str:
            return subprocess.run(
                (executable, "-C", str(source), *arguments), check=True, capture_output=True,
                text=True, encoding="utf-8",
                env={
                    **{name: value for name, value in os.environ.items() if not name.upper().startswith("GIT_")},
                    "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                },
            ).stdout

        git("init", "--quiet")
        git("config", "core.autocrlf", "false")
        (source / "tracked.txt").write_text("stable\n", encoding="utf-8")
        git("add", "tracked.txt")
        git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--quiet", "-m", "source")
        monkeypatch.setattr(
            "deploy.bounded_subprocess.resolve_host_control_executable", Mock(return_value=Path(executable)),
        )
        yield source, SubprocessCommandRunner(control_environment=TEST_CONTROL_ENVIRONMENT), git


@pytest.mark.requires_root
@pytest.mark.skipif(sys.platform != "linux" or getattr(os, "geteuid", lambda: -1)() != 0,
                    reason="核验真实 Linux root 所有权与开放写位")
@pytest.mark.parametrize("configuration", ("local", "include"))
def test_source_snapshot_rejects_writable_git_configuration_before_status(
    committed_git_source: tuple[Path, SubprocessCommandRunner, Callable[..., str]],
    configuration: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """本地或外部 include 可被其他身份改写时，不能先执行工作树状态查询。"""
    source, runner, git = committed_git_source
    target = source / ".git/config"
    if configuration == "include":
        target = source.parent / "included-config"
        target.write_text("", encoding="utf-8")
        git("config", "include.path", str(target))
    target.chmod(0o666)
    queries = Mock(wraps=runner.run)
    monkeypatch.setattr(runner, "run", queries)
    with pytest.raises(DeploymentControlError) as captured:
        control_planning.source_snapshot(source, runner)
    assert _diagnostic_code(captured) == "SOURCE_GIT_METADATA_UNTRUSTED"
    assert all(call.args[0][4] != "status" for call in queries.call_args_list)


@pytest.mark.parametrize(("worktree", "index_flag"), (
    ("checkout", "assume-unchanged"), ("linked", "skip-worktree"), ("redirected", None),
))
def test_source_snapshot_binds_the_requested_git_worktree(
    committed_git_source: tuple[Path, SubprocessCommandRunner, Callable[..., str]], worktree: str,
    index_flag: str | None,
) -> None:
    """独立检出和 linked worktree 都复核索引隐藏修改，core.worktree 不能改变本次源码根。"""
    source, runner, git = committed_git_source
    commit = git("rev-parse", "HEAD").strip()
    if worktree == "checkout":
        included = source.parent / "included-config"
        included.write_text("", encoding="utf-8")
        git("config", "--add", "include.path", str(included))
        git("config", "--add", "include.path", str(source.parent / "absent/missing-config"))
        git("config", "includeIf.gitdir:never.path", str(included))
    if worktree == "linked":
        linked = source.parent / "linked"
        git("worktree", "add", "--quiet", "--detach", str(linked))
        source = linked
    elif worktree == "redirected":
        alternate = source.parent / "alternate"
        alternate.mkdir()
        (alternate / "tracked.txt").write_text("stable\n", encoding="utf-8")
        (source / "tracked.txt").write_text("different\n", encoding="utf-8")
        git("config", "core.worktree", str(alternate))
    if index_flag is not None:
        git("-C", str(source), "update-index", f"--{index_flag}", "tracked.txt")
    index = source / git("-C", str(source), "rev-parse", "--git-path", "index").strip()
    initial_index = index.read_bytes()
    with _synthetic_root_ownership():
        if worktree == "redirected":
            with pytest.raises(DeploymentControlError) as captured:
                control_planning.source_snapshot(source, runner)
            assert _diagnostic_code(captured) == "SOURCE_GIT_METADATA_UNTRUSTED"
        else:
            snapshot = control_planning.source_snapshot(source, runner)
            assert snapshot[0] == commit and snapshot[3] == ("tracked.txt",)
            assert index.read_bytes() == initial_index
            (source / "tracked.txt").write_text("different\n", encoding="utf-8")
            with pytest.raises(DeploymentControlError) as captured:
                control_planning.source_snapshot(source, runner)
            assert _diagnostic_code(captured) == "SOURCE_TREE_DRIFT"
        assert index.read_bytes() == initial_index


def test_source_snapshot_rejects_link_before_collapsing_git_pointer_parents(
    committed_git_source: tuple[Path, SubprocessCommandRunner, Callable[..., str]],
    monkeypatch: pytest.MonkeyPatch,
    symlink_path: Callable[[Path, Path], None],
) -> None:
    """Git 指针中的链接不能因后续 .. 被词法消除；拒绝过程不调用 Git。"""
    source, runner, _git = committed_git_source
    linked = source.parent / "linked"
    linked.mkdir()
    pointer = source.parent / "pointer"
    symlink_path(pointer, source)
    (linked / ".git").write_text("gitdir: ../pointer/../source/.git\n", encoding="utf-8")
    queries = Mock(side_effect=AssertionError("路径拒绝前不应调用 Git"))
    monkeypatch.setattr(runner, "run", queries)
    with _synthetic_root_ownership(), pytest.raises(DeploymentControlError) as captured:
        control_planning.source_snapshot(linked, runner)
    assert _diagnostic_code(captured) == "SOURCE_GIT_METADATA_UNTRUSTED"
    queries.assert_not_called()


def test_source_snapshot_rechecks_git_identity_after_file_hashing(
    tmp_path: Path,
) -> None:
    """源码摘要期间 Git 状态发生变化时不得形成可确认 plan。"""

    source_root = tmp_path / "source"
    source_root.mkdir()
    (source_root / ".git").mkdir()
    (source_root / "tracked.txt").write_text(
        "stable\n",
        encoding="utf-8",
    )

    class _DriftingGitRunner:
        """在文件摘要后的提交查询中报告源码漂移。"""

        def __init__(self) -> None:
            self.commit_queries = 0

        @property
        def control_environment(self) -> Mapping[str, str]:
            """返回源码快照替身的固定宿主环境。

            返回:
                Mapping[str, str]: 测试共享的最小控制环境。
            """

            return TEST_CONTROL_ENVIRONMENT

        def run(
            self,
            args: Sequence[str],
            *,
            cwd: Path | None = None,
            env: Mapping[str, str] | None = None,
            check: bool = True,
            execution_policy: control_contracts.CommandExecutionPolicy | None = None,
        ) -> CompletedCommand:
            """返回两次不一致的 Git 快照证据。"""

            _ = (cwd, env, check, execution_policy)
            command = tuple(args)
            operation = command[4]
            if operation == "status":
                output = ""
            elif operation == "rev-parse" and command[-1] == "--show-toplevel":
                output = f"{source_root}\n"
            elif operation == "rev-parse":
                self.commit_queries += 1
                output = f"{('a' if self.commit_queries == 1 else 'b') * 40}\n"
            elif operation == "show":
                output = "2026-07-28T00:00:00+00:00\n"
            elif operation == "ls-files":
                output = "H tracked.txt\x00" if "-v" in command else "tracked.txt\x00"
            else:
                raise AssertionError(command)
            return CompletedCommand(command, 0, output, "")

    with _synthetic_root_ownership(), pytest.raises(DeploymentControlError) as captured:
        control_planning.source_snapshot(
            source_root,
            _DriftingGitRunner(),
        )

    assert _diagnostic_code(captured) == "SOURCE_TREE_DRIFT"


@pytest.mark.parametrize(("index_flag", "entry_kind"), (
    ("assume-unchanged", "plain"), ("skip-worktree", "plain"), ("assume-unchanged", "hardlink"),
    ("skip-worktree", "symlink"), ("assume-unchanged", "symlink-file"),
))
def test_clean_source_git_identity_double_reads_without_root_ownership(
    committed_git_source: tuple[Path, SubprocessCommandRunner, Callable[..., str]],
    monkeypatch: pytest.MonkeyPatch,
    symlink_path: Callable[[Path, Path], None],
    index_flag: str,
    entry_kind: str,
) -> None:
    """CI 按 Git 转换核内容，保留普通及多链接文件、链接文字和非 root 检出语义。"""

    source_root, runner, git = committed_git_source
    tracked = source_root / "tracked.txt"
    if entry_kind in {"plain", "hardlink"}:
        (source_root / ".gitattributes").write_text("tracked.txt text eol=crlf filter=identity\n", encoding="utf-8")
        # Git 的隔离环境不继承 PYTHONDONTWRITEBYTECODE；转换进程必须自行禁止写入解释器缓存。
        program = (
            "import sys;assert sys.dont_write_bytecode;"
            "sys.stdout.buffer.write(sys.stdin.buffer.read().replace(b'local',b'stable'))"
        )
        git("config", "filter.identity.clean", f"{shlex.quote(sys.executable)} -B -c {shlex.quote(program)}")
        git("config", "filter.identity.required", "true")
        tracked.write_bytes(b"local\r\n")
        if entry_kind == "hardlink":
            os.link(tracked, source_root.parent / "tracked-alias.txt")
        git("add", "tracked.txt", ".gitattributes")
    elif entry_kind == "symlink":
        tracked.unlink()
        symlink_path(tracked, Path("../target-a.txt"))
        (source_root.parent / "target-a.txt").write_text("target content\n", encoding="utf-8")
        git("config", "core.symlinks", "true")
        git("add", "tracked.txt")
    else:
        git("config", "core.symlinks", "false")
        tracked.write_bytes(b"../target-a.txt")
        blob = git("hash-object", "-w", "--no-filters", "--", "tracked.txt").strip()
        git("update-index", "--cacheinfo", f"120000,{blob},tracked.txt")
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--quiet", "--amend", "--no-edit")
    commit = git("rev-parse", "HEAD").strip()
    commit_time = git("show", "-s", "--format=%cI", commit).strip()
    assert git("status", "--porcelain=v1", "--untracked-files=all") == ""
    git("update-index", f"--{index_flag}", "tracked.txt")
    index = source_root / ".git/index"
    initial_index = index.read_bytes()
    queries = Mock(wraps=runner.run)
    monkeypatch.setattr(runner, "run", queries)
    monkeypatch.setattr(
        control_planning,
        "_canonical_directory_metadata",
        lambda _path: (_ for _ in ()).throw(AssertionError("CI 身份不得读取 owner")),
    )

    assert control_planning.clean_source_git_identity(source_root, runner) == control_planning.CleanSourceGitIdentity(
        commit=commit, commit_time=commit_time,
    )
    assert sum(call.args[0][4:] == ("rev-parse", "--verify", "HEAD") for call in queries.call_args_list) == 2
    assert index.read_bytes() == initial_index
    if entry_kind == "symlink":
        tracked.unlink()
        symlink_path(tracked, Path("../target-b.txt"))
    else:
        tracked.write_bytes(b"different\r\n")
    with pytest.raises(DeploymentControlError) as captured:
        control_planning.clean_source_git_identity(source_root, runner)
    assert _diagnostic_code(captured) == "SOURCE_TREE_DIRTY"
    assert index.read_bytes() == initial_index


@pytest.mark.parametrize("change", ("replacement", "worktree", "fsmonitor"))
def test_clean_source_git_identity_rejects_redirected_or_replaced_sources(
    committed_git_source: tuple[Path, SubprocessCommandRunner, Callable[..., str]],
    change: str,
) -> None:
    """实际 Git 执行器拒绝替代树、另一工作树及 fsmonitor 缓存隐藏的源码变化。"""
    source, runner, git = committed_git_source
    revision = git("rev-parse", "HEAD").strip()
    tracked = source / "tracked.txt"
    if change == "worktree":
        alternate = source.parent / "alternate"
        alternate.mkdir()
        (alternate / "tracked.txt").write_bytes(tracked.read_bytes())
        git("config", "core.worktree", str(alternate))
        tracked.write_text("different\n", encoding="utf-8")
    elif change == "fsmonitor":
        program = "import sys;sys.stdout.buffer.write(b'token\\0')"
        git("config", "core.fsmonitor", f"{shlex.quote(sys.executable)} -B -c {shlex.quote(program)}")
        git("config", "core.fsmonitorHookVersion", "2")
        git("update-index", "--fsmonitor")
        git("update-index", "--fsmonitor-valid", "--", "tracked.txt")
        assert git("ls-files", "-v", "-z") == "H tracked.txt\0"
        assert git("ls-files", "-f", "-z") == "h tracked.txt\0"
        tracked.write_text("different\n", encoding="utf-8")
    else:
        tracked.write_text("different\n", encoding="utf-8")
        git("add", "tracked.txt")
        git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--quiet", "-m", "replacement")
        replacement = git("rev-parse", "HEAD").strip()
        git("reset", "--soft", revision)
        git("replace", revision, replacement)
    index = source / ".git/index"
    original_index = index.read_bytes()
    with pytest.raises(DeploymentControlError) as captured:
        control_planning.clean_source_git_identity(source, runner)
    assert _diagnostic_code(captured) == ("SOURCE_ROOT_INVALID" if change == "worktree" else "SOURCE_TREE_DIRTY")
    if change in {"replacement", "fsmonitor"}:
        with _synthetic_root_ownership(), pytest.raises(DeploymentControlError) as captured:
            control_planning.source_snapshot(source, runner)
        assert _diagnostic_code(captured) == "SOURCE_TREE_DRIFT"
    assert index.read_bytes() == original_index


@pytest.mark.parametrize("mask", (
    pytest.param(0o022, id="022"),
    pytest.param(0o777, id="777", marks=pytest.mark.skipif(
        os.name != "posix", reason="核验 POSIX umask 对新目录权限的影响")),
))
def test_atomic_write_requires_an_explicit_private_directory_projection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mask: int,
) -> None:
    """原子写入不暗建目录；目录创建落实精确权限，已有异常对象不能被修复后接管。"""

    trusted_root = tmp_path / "private"
    trusted_root.mkdir(mode=0o700)
    trusted_root.chmod(0o700)
    target_parent = trusted_root / "evidence" / "plan"
    target = target_parent / "result.json"
    with pytest.raises(DeploymentControlError) as captured:
        control_local_io.atomic_write(target, b"{}\n", mode=0o600)
    assert _diagnostic_code(captured) == "ATOMIC_WRITE_FAILED"
    assert not target_parent.exists()

    synchronized: list[Path] = []
    monkeypatch.setattr(
        control_local_io,
        "_fsync_directory",
        synchronized.append,
    )
    previous_mask = os.umask(mask)
    try:
        control_local_io.ensure_private_directory_chain(
            trusted_root,
            target_parent,
        )
    finally:
        os.umask(previous_mask)

    assert synchronized == [
        trusted_root,
        trusted_root / "evidence",
    ]
    control_local_io.atomic_write(target, b"{}\n", mode=0o600)
    assert target.read_bytes() == b"{}\n"
    with pytest.raises(DeploymentControlError) as captured:
        control_local_io.atomic_write(target, b"replacement\n", mode=0o600, replace_existing=False)
    assert _diagnostic_code(captured) == "ATOMIC_WRITE_FAILED"
    assert target.read_bytes() == b"{}\n"
    assert not tuple(target_parent.glob("*.partial"))
    if os.name == "posix":
        assert stat.S_IMODE(target_parent.stat().st_mode) == 0o700
        target_parent.chmod(0o750)
        with pytest.raises(DeploymentControlError) as captured:
            control_local_io.ensure_private_directory_chain(trusted_root, target_parent)
        assert _diagnostic_code(captured) == "PRIVATE_DIRECTORY_INVALID"
        assert stat.S_IMODE(target_parent.stat().st_mode) == 0o750


def test_path_digest_helpers_bind_type_content_and_absence(
    tmp_path: Path,
) -> None:
    """目录和单文件摘要区分缺失、内容、类型及非法嵌套关系。"""

    missing = tmp_path / "missing"
    assert control_planning.directory_tree_digest(missing) == sha256_bytes(b"absent")
    assert control_local_io.file_state_digest(missing) == sha256_bytes(b"absent")

    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "nested").mkdir()
    (tree / "nested" / "value.txt").write_text("value", encoding="utf-8")
    first = control_planning.directory_tree_digest(tree)
    (tree / "nested" / "value.txt").write_text("changed", encoding="utf-8")
    assert control_planning.directory_tree_digest(tree) != first

    file_path = tmp_path / "state.txt"
    file_path.write_text("state", encoding="utf-8")
    assert control_local_io.file_state_digest(file_path) == sha256_bytes(b"state")
    with pytest.raises(DeploymentControlError) as captured:
        control_local_io.file_state_digest(tree)
    assert _diagnostic_code(captured) == "ACTIVE_RELEASE_POINTER_INVALID"
    assert captured.value.human_locations == (tree.as_posix(),)

    left = tmp_path / "left" / "value"
    right = tmp_path / "right" / "value"
    with pytest.raises(DeploymentControlError) as captured:
        control_planning._common_parent((), key="paths")
    assert _diagnostic_code(captured) == "PROFILE_IMPORT_ROOT_UNAVAILABLE"
    with pytest.raises(DeploymentControlError) as captured:
        control_planning._common_parent((left, right), key="paths")
    assert _diagnostic_code(captured) == "PROFILE_IMPORT_ROOT_UNAVAILABLE"
    assert control_planning._common_parent((left,), key="paths") == left.parent


@pytest.fixture
def frozen_model_environment() -> bytes:
    """按当前 provider options 格式生成冻结模型环境。

    返回:
        bytes: 规范排序的完整模型参数 env 字节。
    """
    options = {
        "endpoint_url": "http://model.invalid/api/chat",
        "model_id": "frozen-model",
        "allowed_hosts": "model.invalid:80",
        "allowed_ip_cidrs": "192.0.2.0/24",
    }
    return control_local_io.render_env({
        "LYRAFLOCK_AI_MODEL_GATEWAY_PROVIDER_REF": "ollama_native_http_v2",
        "LYRAFLOCK_AI_MODEL_GATEWAY_PROVIDER_OPTIONS": ";".join(f"{key}={value}" for key, value in options.items()),
    })


@pytest.mark.usefixtures("isolated_knowledge_query_host")
@pytest.mark.parametrize("query_binding", ("complete", "missing", "partial"))
def test_registered_release_requires_canonical_inputs_and_query_binding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    frozen_model_environment: bytes,
    query_binding: str,
) -> None:
    """登记材料按规范路径与冻结摘要核验；查询绑定必需，材料复核不重绑宿主。"""

    release_layout = DeploymentReleaseLayout(tmp_path / "release")
    manifest_files: dict[str, str] = {}
    plan_inputs: dict[str, str] = {}
    for spec in DEPLOYMENT_RELEASE_INPUT_SPECS:
        input_path = release_layout.root / spec.relative_path
        input_path.parent.mkdir(parents=True, exist_ok=True)
        input_path.write_bytes((_ROOT / spec.relative_path).read_bytes())
        digest = sha256_bytes(input_path.read_bytes())
        manifest_files[spec.relative_path] = digest
        plan_inputs[spec.digest_key] = digest

    public_spec = next(
        spec for spec in DEPLOYMENT_RELEASE_INPUT_SPECS if spec.digest_key == "public_surface_policy_digest"
    )
    public_path = release_layout.root / public_spec.relative_path
    assert control_planning.release_input_path(release_layout.root, public_spec.digest_key) == public_path
    release_layout.profile_snapshot.parent.mkdir(parents=True, exist_ok=True)
    profile = control_local_io.parse_env_text(frozen_model_environment.decode("utf-8"), label="model environment")
    frozen_profile = control_local_io.render_env({**profile, "DEPLOYMENT_PROFILE_SCHEMA": DEPLOYMENT_PROFILE_SCHEMA})
    release_layout.profile_snapshot.write_bytes(frozen_profile)
    release_layout.resolved_environment.write_bytes(frozen_model_environment)
    release_layout.production_compose_override.write_bytes(b"networks: {}\n")
    source_identity = {
        "commit": "a" * 40,
        "tree_digest": deployment_file_tree_digest(sorted(manifest_files.items())),
    }
    manifest = {
        "schema": control_state_store.RELEASE_SNAPSHOT_SCHEMA,
        **source_identity,
        "files": manifest_files,
    }
    _write_json(release_layout.snapshot_manifest, manifest)
    registered_inputs: dict[str, object] = {
        **plan_inputs,
        "profile_digest": sha256_bytes(frozen_profile),
    }
    control_query.materialize_knowledge_query(synthetic_knowledge_query_binding(), release_layout)
    registered_inputs.update(
        {
            "knowledge_query_binding_digest": sha256_bytes(release_layout.knowledge_query_binding.read_bytes()),
            "knowledge_query_compose_digest": sha256_bytes(release_layout.knowledge_compose.read_bytes()),
        }
    )
    if query_binding == "missing":
        registered_inputs.pop("knowledge_query_binding_digest")
        registered_inputs.pop("knowledge_query_compose_digest")
    elif query_binding == "partial":
        registered_inputs.pop("knowledge_query_compose_digest")
    plan = {
        "schema": control_contracts.PLAN_SCHEMA,
        "source": source_identity,
        "inputs": registered_inputs,
    }
    _allow_executor_owned_deployment_layout(monkeypatch)
    monkeypatch.setattr(control_query, "bind_query_instance_paths_v1", lambda *_args:
                        pytest.fail("冻结材料复核不得重新绑定知识库宿主"))

    if query_binding != "complete":
        with pytest.raises(DeploymentControlError) as incomplete_query_binding:
            control_state_store.verify_registered_release(plan, release_layout.root)
        assert _diagnostic_code(incomplete_query_binding) == "PLAN_INPUT_DRIFT"
        return
    control_state_store.verify_registered_release(plan, release_layout.root)
    assert release_layout.profile_snapshot.read_bytes() == frozen_profile
    assert release_layout.resolved_environment.read_bytes() == frozen_model_environment
    release_layout.profile_snapshot.write_bytes(frozen_profile + b"LYRAFLOCK_AI_MODEL_GATEWAY_TIMEOUT_SECONDS=31\n")
    with pytest.raises(DeploymentControlError) as drifted_profile:
        control_state_store.verify_registered_release(plan, release_layout.root)
    assert _diagnostic_code(drifted_profile) == "PLAN_INPUT_DRIFT"
    assert release_layout.resolved_environment.read_bytes() == frozen_model_environment
    release_layout.profile_snapshot.write_bytes(frozen_profile)
    assert control_planning.release_input_path(release_layout.root, public_spec.digest_key) == public_path
    public_relative = public_spec.relative_path
    registered_inputs[public_spec.digest_key] = "0" * 64
    with pytest.raises(DeploymentControlError) as drifted_public_digest:
        control_state_store.verify_registered_release(plan, release_layout.root)
    assert _diagnostic_code(drifted_public_digest) == "PLAN_INPUT_DRIFT"
    registered_inputs[public_spec.digest_key] = None
    with pytest.raises(DeploymentControlError) as null_public_digest:
        control_state_store.verify_registered_release(plan, release_layout.root)
    assert _diagnostic_code(null_public_digest) == "PLAN_INPUT_DRIFT"
    registered_inputs.pop(public_spec.digest_key)
    with pytest.raises(DeploymentControlError) as missing_public_digest:
        control_state_store.verify_registered_release(plan, release_layout.root)
    assert _diagnostic_code(missing_public_digest) == "PLAN_INPUT_DRIFT"
    registered_inputs[public_spec.digest_key] = manifest_files[public_relative]

    unsafe_manifest_files = dict(manifest_files)
    unsafe_manifest_files.pop(public_relative)
    unsafe_manifest_files[f"C:/inputs/{public_path.name}"] = manifest_files[public_relative]
    _write_json(
        release_layout.snapshot_manifest,
        {**manifest, "files": unsafe_manifest_files},
    )
    with pytest.raises(DeploymentControlError) as unsafe_snapshot_path:
        control_state_store.verify_registered_release(plan, release_layout.root)
    assert _diagnostic_code(unsafe_snapshot_path) == "RELEASE_SNAPSHOT_DRIFT"
    _write_json(release_layout.snapshot_manifest, manifest)

    original_public_policy = public_path.read_bytes()
    public_path.write_bytes(original_public_policy + b"\n")
    manifest_files[public_relative] = sha256_bytes(public_path.read_bytes())
    _write_json(release_layout.snapshot_manifest, manifest)
    with pytest.raises(DeploymentControlError) as drifted_snapshot_tree:
        control_state_store.verify_registered_release(plan, release_layout.root)
    assert _diagnostic_code(drifted_snapshot_tree) == "RELEASE_SNAPSHOT_DRIFT"

    public_path.write_bytes(original_public_policy)
    manifest_files.pop(public_relative)
    _write_json(release_layout.snapshot_manifest, manifest)
    with pytest.raises(DeploymentControlError) as unregistered_current:
        control_planning.release_input_path(release_layout.root, public_spec.digest_key)
    assert _diagnostic_code(unregistered_current) == "RELEASE_INPUT_PATH_INVALID"

    alternate_path = release_layout.root / "alternate" / public_path.name
    alternate_path.parent.mkdir()
    public_path.rename(alternate_path)
    manifest_files[alternate_path.relative_to(release_layout.root).as_posix()] = sha256_bytes(original_public_policy)
    _write_json(release_layout.snapshot_manifest, manifest)
    with pytest.raises(DeploymentControlError) as noncanonical_input:
        control_planning.release_input_path(release_layout.root, public_spec.digest_key)
    assert _diagnostic_code(noncanonical_input) == "RELEASE_INPUT_PATH_INVALID"


def test_active_storage_binding_validates_envelope_and_explicit_refs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """活动存储只从唯一带版本与摘要的状态 JSON 对象读取并校验双引用。"""

    monkeypatch.setattr(
        host_file_security,
        "validate_root_exclusive_directory_chain",
        lambda *_args: None,
    )
    if os.name == "posix":
        monkeypatch.setattr(host_file_security, "CONTROL_UID", os.getuid())
        monkeypatch.setattr(host_file_security, "CONTROL_GID", os.getgid())
        tmp_path.chmod(0o700)
    assert control_state_store.active_storage_binding(tmp_path) is None
    control_root = tmp_path / STORAGE_GENERATION_CONTROL_PATH
    control_root.mkdir(parents=True)
    if os.name == "posix":
        control_root.chmod(0o700)
    assert control_state_store.active_storage_binding(tmp_path) is None
    state_path = control_root / STORAGE_GENERATION_STATE_FILE_NAME

    def write_payload(payload: object, *, digest: str | None = None) -> None:
        """写入指定 payload 与可选错误摘要的测试带版本与摘要的状态 JSON 对象。"""

        state_path.write_bytes(
            canonical_json_bytes(
                {
                    "envelope_version": STORAGE_GENERATION_STATE_FORMAT_VERSION,
                    "payload": payload,
                    "payload_sha256": digest or sha256_bytes(canonical_json_bytes(payload)),
                }
            )
        )
        if os.name == "posix":
            state_path.chmod(0o600)

    empty_payload = {
        "format_version": STORAGE_GENERATION_STATE_FORMAT_VERSION,
        "revision": 0,
        "phase": "empty",
        "preparation": None,
        "prepared": None,
        "active": None,
    }
    write_payload(empty_payload)
    assert control_state_store.active_storage_binding(tmp_path) is None
    active_binding = {
        "generation_ref": "generation-one",
        "instance_ref": "instance-one",
        "database_id": "database-one",
        "deployment_kind": "production",
        "source": "empty",
        "source_digest": None,
        "schemas": {
            domain: {"schema_version": version, "schema_fingerprint": "a" * 64, "catalog_fingerprint": "b" * 64}
            for domain, version in (
                ("app_ops", 1),
                ("app_core", CONVERSATION_SCHEMA_VERSION),
                ("wb_identity", IDENTITY_SCHEMA_VERSION),
                ("wb_upload", UPLOAD_SCHEMA_VERSION),
                ("wb_ocr", OCR_SCHEMA_VERSION),
            )
        },
    }
    payload = {
        **empty_payload,
        "revision": 1,
        "phase": "active",
        "active": active_binding,
    }
    write_payload(payload)
    assert control_state_store.active_storage_binding(tmp_path) == (
        "generation-one",
        "instance-one",
    )

    invalid_reference_payload = {
        **payload,
        "active": {**active_binding, "generation_ref": "../escape"},
    }
    invalid_phase_payload = {**payload, "phase": "empty"}
    for invalid_payload, digest in (
        ({"active": []}, None),
        (invalid_reference_payload, None),
        (invalid_phase_payload, None),
        (payload, "0" * 64),
    ):
        write_payload(invalid_payload, digest=digest)
        with pytest.raises(DeploymentControlError) as captured:
            control_state_store.active_storage_binding(tmp_path)
        assert _diagnostic_code(captured) == "ACTIVE_STORAGE_STATE_INVALID"


def test_runtime_evidence_and_units_use_policy_registered_objects(
    tmp_path: Path,
) -> None:
    """backend 与 systemd 证据只查询策略和拓扑登记对象。"""

    policy = control_planning.load_release_runtime_policy(_ROOT)
    pointer = tmp_path / "current-release"
    policy = dataclasses.replace(
        policy,
        policy=dataclasses.replace(
            policy.policy,
            systemd=dataclasses.replace(
                policy.policy.systemd,
                release_pointer_path=pointer,
            ),
        ),
    )
    assert control_state_store.active_release_path(policy) is None
    pointer.write_bytes(b"relative/path\n")
    with pytest.raises(DeploymentControlError) as captured:
        control_state_store.active_release_path(policy)
    assert _diagnostic_code(captured) == "ACTIVE_RELEASE_POINTER_INVALID"
    assert captured.value.human_locations == (pointer.as_posix(),)
    pointer.write_bytes(f"{tmp_path.resolve().as_posix()}\n".encode())
    assert control_state_store.active_release_path(policy) == tmp_path.resolve()

    units = control_planning.edge_unit_names(policy)
    state_results: dict[tuple[str, ...], CompletedCommand] = {
        ("systemctl", "is-active", unit): CompletedCommand(
            ("systemctl", "is-active", unit),
            0 if index == 0 else 3,
            "active\n" if index == 0 else "inactive\n",
            "",
        )
        for index, unit in enumerate(units)
    }
    unit_runner = _StaticRunner(state_results)
    states = control_runtime_evidence.unit_states(policy, unit_runner)
    expected_states = {unit: "active" if index == 0 else "inactive" for index, unit in enumerate(units)}
    assert states == expected_states
    control_promotion._assert_unit_activity(policy, states, unit_runner)
    with pytest.raises(DeploymentControlError) as captured:
        control_promotion._assert_unit_activity(
            policy,
            dict.fromkeys(units, "inactive"),
            unit_runner,
        )
    assert _diagnostic_code(captured) == "SYSTEMD_STATE_RESTORE_FAILED"

    for returncode, state in ((0, ""), (3, "active"), (-15, "active"), (-15, "inactive"), (0, "inactive")):
        invalid_results = dict(state_results)
        invalid_results[("systemctl", "is-active", units[0])] = CompletedCommand(
            ("systemctl", "is-active", units[0]), returncode, state + "\n", "",
        )
        with pytest.raises(DeploymentControlError) as captured:
            control_runtime_evidence.unit_states(policy, _StaticRunner(invalid_results))
        assert _diagnostic_code(captured) == "SYSTEMD_STATE_INVALID"

    for transition in ("activating", "deactivating"):
        transition_results = {
            command: dataclasses.replace(result, returncode=3, stdout="inactive\n")
            for command, result in state_results.items()
        }
        transition_results[("systemctl", "is-active", units[-1])] = CompletedCommand(
            ("systemctl", "is-active", units[-1]), 3, transition + "\n", "",
        )
        with pytest.raises(DeploymentControlError) as captured:
            control_promotion._assert_unit_activity(
                policy, dict.fromkeys(units, "inactive"), _StaticRunner(transition_results),
            )
        assert _diagnostic_code(captured) == "SYSTEMD_STATE_RESTORE_FAILED"
        with pytest.raises(DeploymentControlError) as captured:
            control_promotion._assert_unit_activity(policy, {**states, units[-1]: transition}, unit_runner)
        assert _diagnostic_code(captured) == "SYSTEMD_STATE_RESTORE_FAILED"

    lifecycle_runner = _StaticRunner({}, fallback=CompletedCommand((), 0, "", ""))
    control_promotion._start_edge_units(policy, lifecycle_runner)
    assert lifecycle_runner.commands == [
        *(("systemctl", "start", unit) for unit in policy.policy.systemd.start_order),
    ]


def test_backend_runtime_evidence_validates_container_shape_and_image(tmp_path: Path) -> None:
    """backend 证据拒绝缺失、非法结构、非健康与镜像漂移。"""

    release_root, labels = _runtime_release(tmp_path)
    topology = control_planning.load_release_topology(release_root)
    compose_prefix = control_runtime_evidence.compose_release_args(
        release_root,
        "ps",
        "--all",
        "-q",
        topology.backend.compose_service_name,
    )
    inspect_command = ("docker", "container", "inspect", "container-one")
    valid_evidence = {
        "Id": "container-one",
        "Config": {"Labels": labels},
        "Image": "sha256:backend",
        "RestartCount": 2,
        "State": {
            "Running": True,
            "Health": {"Status": "healthy"},
        },
    }
    runner = _StaticRunner(
        {
            compose_prefix: CompletedCommand(compose_prefix, 0, "container-one\n", ""),
            inspect_command: CompletedCommand(
                inspect_command,
                0,
                json.dumps([valid_evidence]),
                "",
            ),
        }
    )
    evidence = control_promotion.backend_runtime_evidence(release_root, runner)
    control_runtime_evidence.assert_backend_runtime(
        evidence,
        expected_image_id="sha256:backend",
    )
    control_runtime_evidence.assert_backend_runtime(
        evidence,
        registered_backend=evidence,
    )

    missing_runner = _StaticRunner({compose_prefix: CompletedCommand(compose_prefix, 0, "", "")})
    with pytest.raises(DeploymentControlError) as captured:
        control_promotion.backend_runtime_evidence(release_root, missing_runner)
    assert _diagnostic_code(captured) == "BACKEND_RUNTIME_EVIDENCE_MISSING"

    invalid_runner = _StaticRunner(
        {
            compose_prefix: CompletedCommand(compose_prefix, 0, "container-one\n", ""),
            inspect_command: CompletedCommand(inspect_command, 0, "[]", ""),
        }
    )
    with pytest.raises(DeploymentControlError) as captured:
        control_promotion.backend_runtime_evidence(release_root, invalid_runner)
    assert _diagnostic_code(captured) == "BACKEND_RUNTIME_EVIDENCE_INVALID"

    multiple_runner = _StaticRunner(
        {
            compose_prefix: CompletedCommand(
                compose_prefix,
                0,
                "container-one\ncontainer-two\n",
                "",
            ),
        }
    )
    with pytest.raises(DeploymentControlError) as captured:
        control_promotion.backend_runtime_evidence(release_root, multiple_runner)
    assert _diagnostic_code(captured) == "BACKEND_RUNTIME_EVIDENCE_MISSING"

    multiple_inspect_runner = _StaticRunner(
        {
            compose_prefix: CompletedCommand(
                compose_prefix,
                0,
                "container-one\n",
                "",
            ),
            inspect_command: CompletedCommand(
                inspect_command,
                0,
                json.dumps([valid_evidence, valid_evidence]),
                "",
            ),
        }
    )
    with pytest.raises(DeploymentControlError) as captured:
        control_promotion.backend_runtime_evidence(release_root, multiple_inspect_runner)
    assert _diagnostic_code(captured) == "BACKEND_RUNTIME_EVIDENCE_INVALID"

    for invalid in (
        {**evidence, "running": False},
        {**evidence, "health": "unhealthy"},
        {**evidence, "image_id": "sha256:other"},
    ):
        with pytest.raises(DeploymentControlError) as captured:
            control_runtime_evidence.assert_backend_runtime(
                invalid,
                expected_image_id="sha256:backend",
            )
        assert _diagnostic_code(captured) == "BACKEND_RUNTIME_EVIDENCE_DRIFT"


def test_backend_runtime_evidence_uses_release_runtime_projection(
    tmp_path: Path,
) -> None:
    """backend 证据只要求活动 release 自身登记的完整运行拓扑。"""

    release_root, labels = _runtime_release(tmp_path)
    topology = control_planning.load_release_topology(release_root)
    compose_command = control_runtime_evidence.compose_release_args(
        release_root,
        "ps",
        "--all",
        "-q",
        topology.backend.compose_service_name,
    )
    inspect_command = ("docker", "container", "inspect", "active-backend")
    runner = _StaticRunner(
        {
            compose_command: CompletedCommand(
                compose_command,
                0,
                "active-backend\n",
                "",
            ),
            inspect_command: CompletedCommand(
                inspect_command,
                0,
                json.dumps(
                    [
                        {
                            "Id": "active-backend",
                            "Config": {"Labels": labels},
                            "Image": "sha256:active",
                            "RestartCount": 0,
                            "State": {
                                "Running": True,
                                "Health": {"Status": "healthy"},
                            },
                        }
                    ]
                ),
                "",
            ),
        }
    )

    assert control_promotion.backend_runtime_evidence(release_root, runner) == {
        "container_id": "active-backend",
        "image_id": "sha256:active",
        "running": True,
        "health": "healthy",
        "restart_count": 0,
    }


def test_gateway_runtime_evidence_requires_one_matching_container(tmp_path: Path) -> None:
    """gateway 证据拒绝多对象与 inspect 身份漂移，并保留原容器身份。"""

    release_root, labels = _runtime_release(tmp_path)
    topology = control_planning.load_release_topology(release_root)
    compose_command = control_runtime_evidence.compose_release_args(
        release_root,
        "ps",
        "--all",
        "-q",
        topology.gateway.compose_service_name,
    )
    inspect_command = ("docker", "container", "inspect", "gateway-one")
    document = {
        "Id": "gateway-one",
        "Config": {"Labels": labels},
        "Image": "sha256:gateway",
        "RestartCount": 3,
        "State": {
            "Running": False,
            "Status": control_contracts._StableContainerStatus.CREATED.value,
        },
    }
    runner = _StaticRunner(
        {
            compose_command: CompletedCommand(
                compose_command,
                0,
                "gateway-one\n",
                "",
            ),
            inspect_command: CompletedCommand(
                inspect_command,
                0,
                json.dumps([document]),
                "",
            ),
        }
    )
    assert control_runtime_evidence.gateway_runtime_evidence(
        release_root,
        runner,
    ) == {
        "present": True,
        "container_id": "gateway-one",
        "image_id": "sha256:gateway",
        "running": False,
        "status": control_contracts._StableContainerStatus.CREATED.value,
        "restart_count": 3,
    }

    multiple_runner = _StaticRunner(
        {
            compose_command: CompletedCommand(
                compose_command,
                0,
                "gateway-one\ngateway-two\n",
                "",
            ),
        }
    )
    with pytest.raises(DeploymentControlError) as captured:
        control_runtime_evidence.gateway_runtime_evidence(release_root, multiple_runner)
    assert _diagnostic_code(captured) == "GATEWAY_RUNTIME_EVIDENCE_INVALID"

    drifted_document = dict(document)
    drifted_document["Id"] = "gateway-other"
    drifted_runner = _StaticRunner(
        {
            compose_command: CompletedCommand(
                compose_command,
                0,
                "gateway-one\n",
                "",
            ),
            inspect_command: CompletedCommand(
                inspect_command,
                0,
                json.dumps([drifted_document]),
                "",
            ),
        }
    )
    with pytest.raises(DeploymentControlError) as captured:
        control_runtime_evidence.gateway_runtime_evidence(release_root, drifted_runner)
    assert _diagnostic_code(captured) == "GATEWAY_RUNTIME_EVIDENCE_INVALID"


def _bind_postgres_storage_commands(
    monkeypatch: pytest.MonkeyPatch, context: control_contracts.DeploymentPlanContext
) -> None:
    """用固定已验证身份隔离宿主路径校验，本组仍执行真实命令结果 validator。"""
    binding = SimpleNamespace(
        storage_generation=context.candidate_environment[
            deployment_input_specs_by_derived_value_kind()["storage_generation"].name
        ],
        instance_id="instance-test",
        database_id="database-test",
        backup_binding=Path("/managed/backup.json"),
        profiles={"backup": Path("/managed/backup-profile.json")},
    )
    monkeypatch.setattr(control_storage, "load_application_postgres_binding", lambda _path: binding)
    monkeypatch.setattr(
        control_storage,
        "managed_generation_command",
        lambda _binding, command, arguments: (sys.executable, command.value, *arguments),
    )
    monkeypatch.setattr(
        control_storage, "managed_backup_command", lambda _binding, command, **_kwargs: (sys.executable, command)
    )


def test_candidate_storage_primitives_preserve_command_and_cas_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """候选存储原语绑定隔离根，并要求唯一 CAS revision 与 active 结果。"""

    context = _build_context(tmp_path)
    _bind_postgres_storage_commands(monkeypatch, context)
    monkeypatch.setattr(control_build, "_ensure_application_postgres_initialized", lambda *_args, **_kwargs: None)
    _create_managed_layout(context.deployment_layout)
    context.candidate_root.mkdir()
    empty_status = {
        "format_version": STORAGE_GENERATION_STATE_FORMAT_VERSION,
        "revision": 0,
        "phase": "empty",
        "preparation": None,
        "prepared": None,
        "active": None,
    }
    container_id = "c" * 64
    start = ("docker", "start", "--attach", container_id)
    remove = ("docker", "container", "rm", "--force", container_id)
    remaining = ("docker", "container", "ls", "--all", "--quiet", "--no-trunc", "--filter", f"id={container_id}")
    status_command = (sys.executable, StorageGenerationCommand.STATUS.value)
    command_runner = _StaticRunner(
        {
            start: CompletedCommand(start, 0, "", ""),
            remove: CompletedCommand(remove, 0, "", ""),
            remaining: CompletedCommand(remaining, 0, "", ""),
            status_command: CompletedCommand(status_command, 0, json.dumps(empty_status), ""),
        },
        fallback=CompletedCommand((), 0, container_id + "\n", ""),
    )
    control_build._initialize_candidate_storage(context, command_runner)
    assert context.candidate_instance_root.is_dir()
    command = next(item for item in command_runner.commands if item[:2] == ("docker", "create"))
    assert [item for item in command_runner.commands if item not in command_runner.results] == [command]

    status = control_storage._storage_command(
        context,
        command_runner,
        StorageGenerationCommand.STATUS,
    )
    assert status == empty_status
    for stdout in (
        "[]",
        "{",
        '{"phase":"active","revision":1}',
        '{"phase":"active","phase":"empty"}',
        *(json.dumps({**empty_status, "revision": value}) for value in ("invalid", True, -1)),
    ):
        invalid_runner = _StaticRunner(
            {},
            fallback=CompletedCommand((), 0, stdout, ""),
        )
        with pytest.raises(DeploymentControlError) as captured:
            control_storage._storage_command(
                context,
                invalid_runner,
                StorageGenerationCommand.STATUS,
            )
        assert _diagnostic_code(captured) == "STORAGE_EVIDENCE_INVALID"

    responses: list[dict[str, object]] = [
        {"revision": 1},
        {"phase": "active", "revision": 2},
    ]
    monkeypatch.setattr(
        control_storage,
        "_storage_command",
        lambda *_args: responses.pop(0),
    )
    active = control_storage._prepare_candidate_storage(context, command_runner)
    assert active["phase"] == "active"

    responses = [{"revision": 1}, {"phase": "prepared", "revision": 2}]
    monkeypatch.setattr(
        control_storage,
        "_storage_command",
        lambda *_args: responses.pop(0),
    )
    with pytest.raises(DeploymentControlError) as captured:
        control_storage._prepare_candidate_storage(context, command_runner)
    assert _diagnostic_code(captured) == "CANDIDATE_STORAGE_NOT_ACTIVE"


@pytest.mark.parametrize(
    ("command", "arguments", "document"),
    [
        (
            StorageGenerationCommand.STATUS,
            (),
            {"phase": "active", "revision": 7},
        ),
        (
            PostgresBackupCommand.PRUNE_PREVIEW,
            (),
            {
                "schema": POSTGRES_BACKUP_PREVIEW_SCHEMA,
                "catalog_digest": "a" * 64,
                "total_count": 1,
                "anomaly_count": 0,
                "retain_count": 1,
                "retain_refs": ["backup-one"],
                "delete_refs": [],
                "sets": [
                    {
                        "backup_set_ref": "backup-one",
                        "created_at": "2026-07-31T00:00:00Z",
                        "schemas": {
                            "identity": IDENTITY_SCHEMA_VERSION,
                            "upload": UPLOAD_SCHEMA_VERSION,
                            "ocr": OCR_SCHEMA_VERSION,
                            "conversation": CONVERSATION_SCHEMA_VERSION,
                        },
                        "verified": True,
                    }
                ],
            },
        ),
        (
            PostgresBackupCommand.VERIFY,
            ("--backup-set-ref", "backup-expected"),
            {
                "schema": POSTGRES_BACKUP_VERIFICATION_SCHEMA,
                "backup_set_ref": "backup-other",
                "created_at": "2026-07-31T00:00:00Z",
                "verified": True,
                "schemas": {
                    "identity": IDENTITY_SCHEMA_VERSION,
                    "upload": UPLOAD_SCHEMA_VERSION,
                    "ocr": OCR_SCHEMA_VERSION,
                    "conversation": CONVERSATION_SCHEMA_VERSION,
                },
                "row_counts": {"identity": 0, "upload": 0, "ocr": 0, "conversation": 0},
            },
        ),
        (
            PostgresBackupCommand.VERIFY,
            ("--backup-set-ref", "backup-expected"),
            {
                "schema": POSTGRES_BACKUP_VERIFICATION_SCHEMA,
                "backup_set_ref": "backup-expected",
                "created_at": "2026-07-31T00:00:00Z",
                "verified": True,
                "schemas": {"identity": IDENTITY_SCHEMA_VERSION},
                "row_counts": {"identity": 1, "upload": 1, "ocr": 1, "conversation": 1},
            },
        ),
        (
            PostgresBackupCommand.PRUNE,
            ("--catalog-digest", "a" * 64),
            {
                "schema": POSTGRES_BACKUP_PRUNE_RESULT_SCHEMA,
                "catalog_digest": "b" * 64,
                "deleted_count": 0,
                "deleted_refs": [],
            },
        ),
    ],
)
def test_storage_command_rejects_truthy_but_unbound_machine_documents(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: StorageGenerationCommand | PostgresBackupCommand,
    arguments: tuple[str, ...],
    document: dict[str, object],
) -> None:
    """状态、预览、验证和清理回执必须完整且绑定本次参数，不能只凭 truthy 字段放行。"""

    context = _build_context(tmp_path)
    _bind_postgres_storage_commands(monkeypatch, context)
    runner = _StaticRunner(
        {},
        fallback=CompletedCommand((), 0, json.dumps(document), ""),
    )

    with pytest.raises(DeploymentControlError) as captured:
        control_storage._storage_command(
            context,
            runner,
            command,
            *arguments,
        )

    assert _diagnostic_code(captured) == "STORAGE_EVIDENCE_INVALID"
    assert runner.commands


def test_storage_command_accepts_complete_backup_documents_bound_to_arguments(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """完整 PG 回执绑定实例、数据库、代次和参数；制品验证标记必须严格为真。"""
    context = _build_context(tmp_path)
    _bind_postgres_storage_commands(monkeypatch, context)
    backup_ref, digest = "backup-expected", "a" * 64
    generation = context.candidate_environment[
        deployment_input_specs_by_derived_value_kind()["storage_generation"].name
    ]
    cases: list[tuple[PostgresBackupCommand, tuple[str, ...], dict[str, object]]] = []
    for command in (PostgresBackupCommand.CREATE, PostgresBackupCommand.VERIFY):
        cases.append(
            (
                command,
                ("--backup-set-ref", backup_ref),
                {
                    "schema": POSTGRES_BACKUP_VERIFICATION_SCHEMA,
                    "operation": command.value,
                    "verified": True,
                    "backup_set_ref": backup_ref,
                    "instance_id": "instance-test",
                    "database_id": "database-test",
                    "storage_generation": generation,
                    "created_at_us": 1,
                    "manifest_sha256": digest,
                    "ciphertext_sha256": "b" * 64,
                    "plaintext_bytes": 100,
                },
            )
        )
    cases.extend(
        [
            (
                PostgresBackupCommand.PRUNE_PREVIEW,
                (),
                {
                    "schema": POSTGRES_BACKUP_PREVIEW_SCHEMA,
                    "catalog_digest": digest,
                    "total_count": 0,
                    "anomaly_count": 0,
                    "retain_count": 0,
                    "retain_refs": [],
                    "delete_refs": [],
                    "sets": [],
                },
            ),
            (
                PostgresBackupCommand.PRUNE,
                ("--catalog-digest", digest),
                {
                    "schema": POSTGRES_BACKUP_PRUNE_RESULT_SCHEMA,
                    "catalog_digest": digest,
                    "deleted_count": 0,
                    "deleted_refs": [],
                },
            ),
        ]
    )
    for command, arguments, document in cases:
        runner = _StaticRunner({}, fallback=CompletedCommand((), 0, json.dumps(document), ""))
        assert control_storage._storage_command(context, runner, command, *arguments) == document
        if command in {PostgresBackupCommand.CREATE, PostgresBackupCommand.VERIFY}:
            for verified in (False, 1):
                invalid = {**document, "verified": verified}
                runner = _StaticRunner({}, fallback=CompletedCommand((), 0, json.dumps(invalid), ""))
                with pytest.raises(DeploymentControlError) as captured:
                    control_storage._storage_command(context, runner, command, *arguments)
                assert _diagnostic_code(captured) == "STORAGE_EVIDENCE_INVALID"


@pytest.mark.usefixtures("isolated_knowledge_query_host")
def test_candidate_render_start_and_cleanup_use_exact_project(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """候选渲染、启动与清理只操作 plan 登记的 Compose 项目。"""

    context = _build_context(tmp_path)
    context.candidate_root.mkdir(parents=True)
    context.release_root.mkdir(parents=True, exist_ok=True)
    context.release_layout.resolved_environment.parent.mkdir(
        parents=True,
        exist_ok=True,
    )
    context.release_layout.resolved_environment.write_bytes(b"PROFILE=resolved\n")
    container_id = "c" * 64
    start = ("docker", "start", "--attach", container_id)
    remove = ("docker", "container", "rm", "--force", container_id)
    remaining = ("docker", "container", "ls", "--all", "--quiet", "--no-trunc", "--filter", f"id={container_id}")
    compose_config = control_build._compose_args(context, "config", "--format", "json")
    rendered_runner = _StaticRunner(
        {
            compose_config: CompletedCommand(compose_config, 0, '{"services":{}}', ""),
            start: CompletedCommand(start, 0, "", ""),
            remove: CompletedCommand(remove, 0, "", ""),
            remaining: CompletedCommand(remaining, 0, "", ""),
        },
        fallback=CompletedCommand((), 0, container_id + "\n", ""),
    )
    locked_commands: list[list[tuple[str, ...]]] = []

    @contextlib.contextmanager
    def isolated_host_lock() -> Iterator[None]:
        """隔离真实宿主锁，并记录锁内命令以核对创建与健康等待的边界。"""

        start = len(rendered_runner.commands)
        try:
            yield
        finally:
            locked_commands.append(rendered_runner.commands[start:])

    monkeypatch.setattr(control_candidate, "host_mutation_lock", isolated_host_lock)
    file_contract = Mock(return_value={"secret_files": len(DEPLOYMENT_SECRET_BINDINGS)})
    monkeypatch.setattr(control_build, "host_file_contract_preflight", file_contract)
    digest = control_build._render_and_preflight(context, rendered_runner)
    command = next(item for item in rendered_runner.commands if item[:2] == ("docker", "create"))
    assert [item for item in rendered_runner.commands if item not in rendered_runner.results] == [command]
    file_contract.assert_called_once_with(context.candidate_environment)
    assert digest == sha256_bytes(b'{"services":{}}')
    assert context.candidate_layout.rendered_compose.read_bytes() == b'{"services":{}}'

    acceptance = {"health": "healthy"}
    monkeypatch.setattr(
        control_candidate,
        "_candidate_runtime_evidence",
        lambda *_args, **_kwargs: acceptance,
    )
    assert (
        control_candidate._start_and_accept_candidate(
            context,
            rendered_runner,
            expected_backend_image_id="sha256:backend",
        )
        == acceptance
    )
    create_command = control_build._compose_args(
        context, "create", "--no-build", "--no-recreate", context.topology.backend.compose_service_name
    )
    assert locked_commands == [[create_command]]
    assert rendered_runner.commands[-2:] == [
        create_command,
        control_build._compose_args(
            context, "up", "-d", "--no-build", "--wait", context.topology.backend.compose_service_name
        ),
    ]

    clean_runner = _StaticRunner(
        {},
        fallback=CompletedCommand((), 0, "", ""),
    )
    cleaned = control_candidate._cleanup_candidate(context, clean_runner)
    assert not context.candidate_root.exists()
    assert all(cleaned.values()) and all(
        call[:2]
        in {
            ("docker", "container"),
            ("docker", "network"),
        }
        for call in clean_runner.commands
    )
    assert all(control_candidate._cleanup_candidate(context, clean_runner).values())

    context.candidate_root.mkdir(parents=True)
    container_runner = _StaticRunner(
        {},
        fallback=CompletedCommand((), 0, "remaining", ""),
    )
    with pytest.raises(DeploymentControlError) as captured:
        control_candidate._cleanup_candidate(context, container_runner)
    assert _diagnostic_code(captured) == "CANDIDATE_CLEANUP_INCOMPLETE"
    assert any(call[:3] == ("docker", "container", "rm") for call in container_runner.commands)

    class _NetworkResidueRunner(_StaticRunner):
        """仅在项目网络查询时返回残留对象。"""

        def run(
            self,
            args: Sequence[str],
            *,
            cwd: Path | None = None,
            env: Mapping[str, str] | None = None,
            check: bool = True,
            execution_policy: control_contracts.CommandExecutionPolicy | None = None,
        ) -> CompletedCommand:
            """网络查询返回残留对象，其余命令返回空成功结果。"""

            _ = (cwd, env, check, execution_policy)
            command = tuple(args)
            self.commands.append(command)
            stdout = "network-one" if command[:3] == ("docker", "network", "ls") else ""
            return CompletedCommand(command, 0, stdout, "")

    network_runner = _NetworkResidueRunner({})
    with pytest.raises(DeploymentControlError) as captured:
        control_candidate._cleanup_candidate(context, network_runner)
    assert _diagnostic_code(captured) == "CANDIDATE_CLEANUP_INCOMPLETE"
    assert any(call[:3] == ("docker", "network", "rm") for call in network_runner.commands)


@pytest.mark.parametrize("changed_kind", (None, "container", "network"))
def test_candidate_cleanup_keeps_docker_deletions_within_frozen_abort_scope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    changed_kind: str | None,
) -> None:
    """删除前复核两类对象；冻结范围外的替换对象使全部 Docker 删除停止。"""

    context = dataclasses.replace(_build_context(tmp_path), knowledge_query_binding=None)
    context.candidate_root.mkdir(parents=True)
    metadata = context.candidate_root.stat()
    original = {"container": "a" * 64, "network": "b" * 64}
    scope = {
        "candidate_root_identity": {"device": metadata.st_dev, "inode": metadata.st_ino},
        **{
            kind + "_identity_sha256": [sha256_bytes(identifier.encode()), sha256_bytes(b"already-absent")]
            for kind, identifier in original.items()
        },
    }
    remaining = {kind: ("c" * 64 if kind == changed_kind else identifier) for kind, identifier in original.items()}
    runner = _StaticRunner({})

    def docker_command(args: Sequence[str], **_kwargs: object) -> CompletedCommand:
        """只模拟当前对象列表与精确 ID 删除，消失对象不会再进入列表。"""

        command = tuple(args)
        runner.commands.append(command)
        kind, operation = command[1:3]
        if operation == "ls":
            return CompletedCommand(command, 0, remaining[kind], "")
        assert operation == "rm"
        identifiers = command[4:] if kind == "container" else command[3:]
        assert identifiers == (remaining[kind],)
        remaining[kind] = ""
        return CompletedCommand(command, 0, "", "")

    monkeypatch.setattr(runner, "run", docker_command)
    if changed_kind is None:
        assert all(control_candidate._cleanup_candidate(context, runner, frozen_scope=scope).values())
        assert remaining == {"container": "", "network": ""}
    else:
        with pytest.raises(DeploymentControlError) as captured:
            control_candidate._cleanup_candidate(context, runner, frozen_scope=scope)
        assert _diagnostic_code(captured) == "CANDIDATE_CLEANUP_SCOPE_INVALID"
        assert not any(command[2] == "rm" for command in runner.commands)
        assert remaining[changed_kind] == "c" * 64
        assert control_candidate._candidate_abort_tombstone(context).is_dir()


@pytest.mark.usefixtures("isolated_knowledge_query_host")
def test_candidate_start_rejects_untrusted_host_lock_without_mutation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """宿主锁拒绝获取时，不创建容器、不等待启动，也不采集成功验收。"""

    context = _build_context(tmp_path)
    runner = _StaticRunner({}, fallback=CompletedCommand((), 0, "", ""))
    acceptance = Mock()

    rejected_host_lock = MagicMock()
    rejected_host_lock.return_value.__enter__.side_effect = EdgeSecurityError("宿主协调锁身份不受信")
    monkeypatch.setattr(control_candidate, "host_mutation_lock", rejected_host_lock)
    monkeypatch.setattr(control_candidate, "_candidate_runtime_evidence", acceptance)
    with pytest.raises(EdgeSecurityError, match="宿主协调锁身份不受信"):
        control_candidate._start_and_accept_candidate(context, runner, expected_backend_image_id="sha256:backend")
    assert all(command[:3] == ("docker", "container", "ls") for command in runner.commands)
    acceptance.assert_not_called()


@pytest.mark.usefixtures("isolated_knowledge_query_host")
def test_candidate_runtime_evidence_closes_services_storage_and_schemas(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """候选验收同时闭合服务集合、健康状态、空库来源及应用 PostgreSQL 各域 Schema。"""

    context = _build_context(tmp_path)
    backend_command = control_build._compose_args(
        context,
        "ps",
        "-q",
        context.topology.backend.compose_service_name,
    )
    gateway_command = control_build._compose_args(
        context,
        "ps",
        "-q",
        context.topology.gateway.compose_service_name,
    )
    inspect_command = ("docker", "container", "inspect", "backend-one")
    inspect_document = {
        "Id": "backend-one",
        "Image": "sha256:backend",
        "RestartCount": 0,
        "State": {
            "Running": True,
            "Health": {"Status": "healthy"},
            "StartedAt": "2026-07-28T00:00:00Z",
        },
    }
    runner = _StaticRunner(
        {
            backend_command: CompletedCommand(
                backend_command,
                0,
                "backend-one\n",
                "",
            ),
            gateway_command: CompletedCommand(gateway_command, 0, "", ""),
            inspect_command: CompletedCommand(
                inspect_command,
                0,
                json.dumps([inspect_document]),
                "",
            ),
        }
    )
    target_schemas = context.plan["schemas"]
    assert isinstance(target_schemas, dict)
    active = {
        "source": "empty",
        "generation_ref": context.plan["candidate"]["generation_ref"],
        "instance_ref": context.plan["candidate"]["instance_ref"],
        "schemas": {
            {"identity": "wb_identity", "upload": "wb_upload", "ocr": "wb_ocr", "conversation": "app_core"}[role]: {
                "schema_version": version,
            }
            for role, version in target_schemas.items()
        },
    }
    storage: dict[str, object] = {
        "phase": "active",
        "revision": 2,
        "active": active,
    }
    monkeypatch.setattr(
        control_candidate,
        "_storage_command",
        lambda *_args: storage,
    )
    evidence = control_candidate._candidate_runtime_evidence(
        context,
        runner,
        expected_backend_image_id="sha256:backend",
    )
    assert evidence["health"] == "healthy"
    assert evidence["gateway_started"] is False
    assert evidence["schema_versions"] == target_schemas

    invalid_service_runner = _StaticRunner(
        {
            backend_command: CompletedCommand(backend_command, 0, "", ""),
            gateway_command: CompletedCommand(
                gateway_command,
                0,
                "gateway-one\n",
                "",
            ),
        }
    )
    with pytest.raises(DeploymentControlError) as captured:
        control_candidate._candidate_runtime_evidence(
            context,
            invalid_service_runner,
            expected_backend_image_id="sha256:backend",
        )
    assert _diagnostic_code(captured) == "CANDIDATE_SERVICE_SET_INVALID"

    multiple_backend_runner = _StaticRunner(
        {
            backend_command: CompletedCommand(
                backend_command,
                0,
                "backend-one\nbackend-two\n",
                "",
            ),
            gateway_command: CompletedCommand(gateway_command, 0, "", ""),
        }
    )
    with pytest.raises(DeploymentControlError) as captured:
        control_candidate._candidate_runtime_evidence(
            context,
            multiple_backend_runner,
            expected_backend_image_id="sha256:backend",
        )
    assert _diagnostic_code(captured) == "CANDIDATE_SERVICE_SET_INVALID"

    invalid_inspect_runner = _StaticRunner(
        {
            backend_command: CompletedCommand(
                backend_command,
                0,
                "backend-one\n",
                "",
            ),
            gateway_command: CompletedCommand(gateway_command, 0, "", ""),
            inspect_command: CompletedCommand(inspect_command, 0, "[]", ""),
        }
    )
    with pytest.raises(DeploymentControlError) as captured:
        control_candidate._candidate_runtime_evidence(
            context,
            invalid_inspect_runner,
            expected_backend_image_id="sha256:backend",
        )
    assert _diagnostic_code(captured) == "CANDIDATE_RUNTIME_EVIDENCE_INVALID"

    unhealthy_document = copy.deepcopy(inspect_document)
    unhealthy_state = unhealthy_document["State"]
    assert isinstance(unhealthy_state, dict)
    unhealthy_state["Health"] = {"Status": "unhealthy"}
    unhealthy_runner = _StaticRunner(
        {
            backend_command: CompletedCommand(
                backend_command,
                0,
                "backend-one\n",
                "",
            ),
            gateway_command: CompletedCommand(gateway_command, 0, "", ""),
            inspect_command: CompletedCommand(
                inspect_command,
                0,
                json.dumps([unhealthy_document]),
                "",
            ),
        }
    )
    with pytest.raises(DeploymentControlError) as captured:
        control_candidate._candidate_runtime_evidence(
            context,
            unhealthy_runner,
            expected_backend_image_id="sha256:backend",
        )
    assert _diagnostic_code(captured) == "CANDIDATE_BACKEND_UNHEALTHY"

    with pytest.raises(DeploymentControlError) as captured:
        control_candidate._candidate_runtime_evidence(
            context,
            runner,
            expected_backend_image_id="sha256:other",
        )
    assert _diagnostic_code(captured) == "CANDIDATE_IMAGE_IDENTITY_DRIFT"

    storage["phase"] = "prepared"
    with pytest.raises(DeploymentControlError) as captured:
        control_candidate._candidate_runtime_evidence(
            context,
            runner,
            expected_backend_image_id="sha256:backend",
        )
    assert _diagnostic_code(captured) == "CANDIDATE_STORAGE_EVIDENCE_INVALID"
    storage["phase"] = "active"
    first_role = next(iter(target_schemas))
    schemas = active["schemas"]
    assert isinstance(schemas, dict)
    role_evidence = schemas[
        {"identity": "wb_identity", "upload": "wb_upload", "ocr": "wb_ocr", "conversation": "app_core"}[first_role]
    ]
    assert isinstance(role_evidence, dict)
    role_evidence["schema_version"] = -1
    with pytest.raises(DeploymentControlError) as captured:
        control_candidate._candidate_runtime_evidence(
            context,
            runner,
            expected_backend_image_id="sha256:backend",
        )
    assert _diagnostic_code(captured) == "CANDIDATE_STORAGE_SCHEMA_INVALID"


def test_generated_credentials_are_required_before_candidate_rendering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """延后检查生成文件不等于放宽校验；存储未产出凭据时不能渲染或启动候选。"""
    context = _build_context(tmp_path)
    monkeypatch.setattr(control_planning, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(control_planning, "_validate_root_exclusive_directory_chain", lambda *_args: None)
    bindings: tuple[DeploymentSecretBinding | DeploymentTlsBinding, ...] = (
        *DEPLOYMENT_SECRET_BINDINGS, *DEPLOYMENT_TLS_BINDINGS,
    )
    for binding in bindings:
        if isinstance(binding, DeploymentSecretBinding) and binding.instance_owned:
            continue
        path = Path(context.candidate_environment[binding.host_environment_name])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"value")
    runner = _StaticRunner({})
    with pytest.raises(DeploymentControlError) as captured:
        control_build._render_and_preflight(context, runner)
    assert {item.key for item in captured.value.diagnostics} == {
        binding.host_environment_name for binding in DEPLOYMENT_SECRET_BINDINGS
        if binding.instance_owned}
    assert runner.commands == []


@pytest.mark.usefixtures("isolated_knowledge_query_host")
def test_host_file_and_capability_preflight_aggregate_contracts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """宿主预检按中央绑定聚合文件问题，并绑定容器运行时证据。"""

    context = _build_context(tmp_path)
    monkeypatch.setattr(control_planning, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(control_planning, "_validate_root_exclusive_directory_chain", lambda *_args: None)
    for binding in DEPLOYMENT_SECRET_BINDINGS:
        path = Path(context.candidate_environment[binding.host_environment_name])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"value")
    for tls_binding in DEPLOYMENT_TLS_BINDINGS:
        path = Path(context.candidate_environment[tls_binding.host_environment_name])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"value")

    checked = control_planning.host_file_contract_preflight(
        context.candidate_environment,
    )
    assert checked == {
        "secret_files": len(DEPLOYMENT_SECRET_BINDINGS),
        "tls_files": len(DEPLOYMENT_TLS_BINDINGS),
    }

    missing_secret = Path(context.candidate_environment[DEPLOYMENT_SECRET_BINDINGS[0].host_environment_name])
    missing_secret.unlink()
    empty_tls = Path(context.candidate_environment[DEPLOYMENT_TLS_BINDINGS[0].host_environment_name])
    empty_tls.write_bytes(b"")
    with pytest.raises(DeploymentControlError) as captured:
        control_planning.host_file_contract_preflight(
            context.candidate_environment,
        )
    assert {diagnostic.code for diagnostic in captured.value.diagnostics} == {
        "HOST_SECRET_FILE_UNAVAILABLE",
        "HOST_TLS_FILE_CONTRACT_INVALID",
    }

    monkeypatch.setattr(
        control_planning,
        "os",
        SimpleNamespace(name="posix"),
    )
    def external_files_only(
        environment: Mapping[str, str], *, secret_bindings: tuple[DeploymentSecretBinding, ...],
    ) -> dict[str, int]:
        """构建前只要求外部材料；实例 PG 凭据和治理密钥留到存储完成后的完整预检。"""
        assert environment == context.candidate_environment
        assert secret_bindings == tuple(binding for binding in DEPLOYMENT_SECRET_BINDINGS
                                        if not binding.instance_owned)
        return {"secret_files": len(secret_bindings), "tls_files": len(DEPLOYMENT_TLS_BINDINGS)}

    monkeypatch.setattr(control_planning, "host_file_contract_preflight", external_files_only)
    plugin_files = []

    def plugin_configuration(path: Path) -> int:
        """插件目录由独立宿主元数据预检负责，保持与候选 Profile 的唯一绑定。"""
        plugin_files.append(path)
        assert path == Path(context.candidate_environment["PLUGIN_CONFIGURATION_HOST_FILE"])
        return 1

    monkeypatch.setattr(control_planning, "require_plugin_configuration_files", plugin_configuration)
    identity_digest = context.plan["inputs"]["edge_public_identity_digest"]
    assert isinstance(identity_digest, str)
    monkeypatch.setattr(
        control_planning,
        "require_plan_edge_public_identity",
        lambda **_kwargs: SimpleNamespace(
            public_ipv4s=context.edge_public_identity_ipv4s,
            digest=identity_digest,
        ),
    )
    python_executable = PurePosixPath("/managed/python")
    monkeypatch.setattr(
        edge_install,
        "require_host_python_executable",
        lambda _source_root: python_executable,
    )
    docker_command = (
        "docker",
        "version",
        "--format",
        "{{.Server.Version}}",
    )
    compose_command = ("docker", "compose", "version", "--short")
    runner = _StaticRunner(
        {
            docker_command: CompletedCommand(
                docker_command,
                0,
                "engine\n",
                "",
            ),
            compose_command: CompletedCommand(
                compose_command,
                0,
                "compose\n",
                "",
            ),
        }
    )
    for host_platform in ("darwin", "freebsd14"):
        with monkeypatch.context() as unsupported:
            unsupported.setattr(control_planning, "sys", SimpleNamespace(platform=host_platform))
            with pytest.raises(DeploymentControlError) as captured:
                control_planning.host_capability_preflight(context, runner)
            assert _diagnostic_code(captured) == "DEPLOYMENT_HOST_UNSUPPORTED"
        assert runner.commands == []
    monkeypatch.setattr(control_planning, "sys", SimpleNamespace(platform="linux", executable=sys.executable))
    capability = control_planning.host_capability_preflight(context, runner)
    assert capability["secret_files"] == sum(
        not binding.instance_owned for binding in DEPLOYMENT_SECRET_BINDINGS
    )
    assert capability["tls_files"] == len(DEPLOYMENT_TLS_BINDINGS)
    assert capability["plugin_configuration_files"] == 1 and len(plugin_files) == 1
    assert capability["edge_public_identity_digest"] == identity_digest
    assert capability["python_executable_digest"] == sha256_bytes(
        python_executable.as_posix().encode("utf-8"),
    )

    monkeypatch.setattr(
        edge_install,
        "require_host_python_executable",
        Mock(
            side_effect=EdgeSecurityError(
                "invalid host Python",
                diagnostic_paths=("/managed/python",),
            )
        ),
    )
    with pytest.raises(DeploymentControlError) as captured:
        control_planning.host_capability_preflight(context, runner)
    assert _diagnostic_code(captured) == "HOST_PYTHON_RUNTIME_INVALID"
    assert captured.value.human_locations == (
        "/managed/python",
        (context.source_root / RELEASE_IDENTITY_PATH).as_posix(),
        Path(sys.executable).as_posix(),
    )
    monkeypatch.setattr(
        edge_install,
        "require_host_python_executable",
        lambda _source_root: python_executable,
    )

    invalid_runner = _StaticRunner(
        {
            docker_command: CompletedCommand(docker_command, 0, "", ""),
            compose_command: CompletedCommand(
                compose_command,
                0,
                "compose\n",
                "",
            ),
        }
    )
    with pytest.raises(DeploymentControlError) as captured:
        control_planning.host_capability_preflight(context, invalid_runner)
    assert _diagnostic_code(captured) == "HOST_CONTAINER_RUNTIME_INVALID"


def test_release_snapshot_is_small_exact_and_idempotent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """release 快照绑定精确文件闭集，并在续跑时只复核不覆盖。"""

    _allow_executor_owned_deployment_layout(monkeypatch)
    original = _build_context(tmp_path, materialize_release_contracts=False)
    relative = "pyproject.toml"
    source_file = original.source_root / relative
    file_digest = sha256_bytes(source_file.read_bytes())
    tree_digest = deployment_file_tree_digest(((relative, file_digest),))
    plan = copy.deepcopy(original.plan)
    plan["source"]["tree_digest"] = tree_digest
    context = dataclasses.replace(
        original,
        plan=plan,
        tracked_files=(relative,),
    )
    context.deployment_layout.releases.mkdir(parents=True, exist_ok=True)

    control_state_store.copy_release_snapshot(context)
    assert context.release_layout.snapshot_manifest.is_file()
    control_state_store.verify_release_snapshot(context)
    control_state_store.copy_release_snapshot(context)

    unexpected = context.release_root / "unexpected"
    unexpected.write_text("preserve", encoding="utf-8")
    with pytest.raises(DeploymentControlError) as captured:
        control_state_store.verify_release_snapshot(context)
    assert _diagnostic_code(captured) == "RELEASE_SNAPSHOT_DRIFT"
    unexpected.unlink()

    manifest = control_local_io.load_json_file(
        context.release_layout.snapshot_manifest,
        label="snapshot",
    )
    invalid_manifest = dict(manifest)
    invalid_manifest["schema"] = "invalid"
    _write_json(context.release_layout.snapshot_manifest, invalid_manifest)
    with pytest.raises(DeploymentControlError) as captured:
        control_state_store.verify_release_snapshot(context)
    assert _diagnostic_code(captured) == "RELEASE_SNAPSHOT_DRIFT"

    invalid_manifest = dict(manifest)
    invalid_manifest["files"] = {}
    _write_json(context.release_layout.snapshot_manifest, invalid_manifest)
    with pytest.raises(DeploymentControlError) as captured:
        control_state_store.verify_release_snapshot(context)
    assert _diagnostic_code(captured) == "RELEASE_SNAPSHOT_DRIFT"

    _write_json(context.release_layout.snapshot_manifest, manifest)
    release_file = context.release_root / relative
    release_file.write_text("drift", encoding="utf-8")
    with pytest.raises(DeploymentControlError) as captured:
        control_state_store.verify_release_snapshot(context)
    assert _diagnostic_code(captured) == "RELEASE_SNAPSHOT_DRIFT"

    outside = tmp_path / "outside"
    outside.mkdir()
    with pytest.raises(DeploymentControlError) as captured:
        control_local_io.safe_remove_tree(outside, context.deployment_layout.candidates)
    assert _diagnostic_code(captured) == "CLEANUP_TARGET_OUT_OF_SCOPE"
    candidate_file = context.deployment_layout.candidates / "not-a-directory"
    candidate_file.parent.mkdir(parents=True, exist_ok=True)
    candidate_file.write_text("value", encoding="utf-8")
    with pytest.raises(DeploymentControlError) as captured:
        control_local_io.safe_remove_tree(
            candidate_file,
            context.deployment_layout.candidates,
        )
    assert _diagnostic_code(captured) == "CLEANUP_TARGET_INVALID"

    removable = context.deployment_layout.candidates / "removable"
    removable.mkdir()
    control_local_io.safe_remove_tree(
        removable,
        context.deployment_layout.candidates,
    )
    assert not removable.exists()

    monkeypatch.setattr(
        control_state_store,
        "deployment_file_tree_digest",
        lambda _items: "0" * 64,
    )
    _write_json(context.release_layout.snapshot_manifest, manifest)
    release_file.write_bytes(source_file.read_bytes())
    with pytest.raises(DeploymentControlError) as captured:
        control_state_store.verify_release_snapshot(context)
    assert _diagnostic_code(captured) == "RELEASE_SNAPSHOT_DRIFT"


def test_cleanup_rejects_linked_parent(
    tmp_path: Path,
    symlink_path: Callable[[Path, Path], None],
) -> None:
    """清理边界拒绝链接父目录，并保留真实目录中的目标。"""

    real_candidates = tmp_path / "real-candidates"
    linked_candidates = tmp_path / "linked-candidates"
    linked_target = real_candidates / "linked-target"
    linked_target.mkdir(parents=True)
    symlink_path(linked_candidates, real_candidates)
    with pytest.raises(DeploymentControlError) as captured:
        control_local_io.safe_remove_tree(linked_candidates / "linked-target", linked_candidates)
    assert _diagnostic_code(captured) == "CLEANUP_TARGET_INVALID"
    assert linked_target.is_dir()


def test_control_layout_rejects_broken_symlink_with_stable_diagnostic(
    tmp_path: Path,
    symlink_path: Callable[..., None],
) -> None:
    """断链不得被 ``exists`` 误判成可创建目录或泄漏未归类系统异常。"""

    layout = DeploymentLayout(tmp_path / "deployment")
    symlink_path(layout.root, tmp_path / "missing-target", target_is_directory=True)

    with _synthetic_root_ownership(), pytest.raises(DeploymentControlError) as captured:
        control_local_io.ensure_control_layout(layout)

    assert _diagnostic_code(captured) == "DEPLOYMENT_LAYOUT_INVALID"


def test_release_environment_must_match_a_frozen_plan_projection(
    tmp_path: Path,
    frozen_model_environment: bytes,
) -> None:
    """任何 Compose 动作前都只接受 plan 冻结的候选或生产私有 env。"""

    release_layout = DeploymentReleaseLayout(tmp_path / "release")
    release_layout.resolved_environment.parent.mkdir(parents=True)
    content = frozen_model_environment
    release_layout.resolved_environment.write_bytes(content)
    digest = sha256_bytes(content)

    control_state_store.verify_registered_release_environment(
        release_layout.root,
        allowed_digests=(digest,),
    )
    assert release_layout.resolved_environment.read_bytes() == content

    release_layout.resolved_environment.write_bytes(b"ENVIRONMENT=drift\n")
    with pytest.raises(DeploymentControlError) as captured:
        control_state_store.verify_registered_release_environment(
            release_layout.root,
            allowed_digests=(digest,),
        )
    assert _diagnostic_code(captured) == "RELEASE_ENVIRONMENT_DRIFT"

    with pytest.raises(DeploymentControlError) as captured:
        control_state_store.verify_registered_release_environment(
            release_layout.root,
            allowed_digests=(None,),
        )
    assert _diagnostic_code(captured) == "PLAN_INPUT_DRIFT"


def test_control_layout_persists_each_new_directory_entry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """控制目录按布局投影创建，并逐项同步承载该目录项的父目录。"""

    layout = DeploymentLayout(tmp_path / "deployment")
    projected = layout.managed_directories()
    synchronized: list[Path] = []
    monkeypatch.setattr(
        control_local_io,
        "_fsync_directory",
        synchronized.append,
    )
    with _synthetic_root_ownership():
        control_local_io.ensure_control_layout(layout)

    assert synchronized == [path.parent for path in projected]
    assert all(path.is_dir() for path in projected)


def test_control_state_never_treats_broken_symlink_as_absent(
    tmp_path: Path,
    symlink_path: Callable[..., None],
) -> None:
    """状态摘要必须识别断链目录项，不能把异常对象降级成合法缺失状态。"""

    dangling = tmp_path / "dangling"
    symlink_path(dangling, tmp_path / "missing-target", target_is_directory=True)

    assert control_local_io.path_entry_exists(dangling)
    with pytest.raises(DeploymentControlError) as file_failure:
        control_local_io.file_state_digest(dangling)
    assert _diagnostic_code(file_failure) == "ACTIVE_RELEASE_POINTER_INVALID"
    with pytest.raises(DeploymentControlError) as directory_failure:
        control_planning.directory_tree_digest(dangling)
    assert _diagnostic_code(directory_failure) == "ACTIVE_STATE_OBJECT_INVALID"


@pytest.mark.usefixtures("isolated_knowledge_query_host")
def test_candidate_phase_methods_consume_registered_role_and_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """候选阶段方法从当前登记项派生职责并保存结构化证据。"""
    monkeypatch.setattr(control_candidate.CandidateExecutor, "_candidate_backup_policy",
                        lambda self: {"status": "enabled", "application_binding_digest": "a" * 64})


    context = _build_context(tmp_path, materialize_release_contracts=False)
    _create_managed_layout(context.deployment_layout)
    control_local_io.ensure_private_directory_chain(
        context.deployment_layout.releases,
        context.release_layout.profile_snapshot.parent,
    )
    runner = _StaticRunner(
        {},
        fallback=CompletedCommand((), 0, "", ""),
    )
    executor = control_candidate.CandidateExecutor(context, runner)
    expected_builder = context.plan["build"]["builder"]
    assert isinstance(expected_builder, Mapping)
    builder_ensures: list[Mapping[str, object]] = []
    image_builders: list[Mapping[str, object]] = []

    def ensure_builder(
        _context: control_contracts.DeploymentPlanContext,
        _runner: object,
    ) -> Mapping[str, object]:
        """记录候选阶段闭合的 builder 身份并返回同一冻结投影。"""

        builder_ensures.append(expected_builder)
        return expected_builder

    monkeypatch.setattr(
        control_candidate,
        "_ensure_project_builder",
        ensure_builder,
    )

    monkeypatch.setattr(
        control_candidate,
        "host_capability_preflight",
        lambda *_args: {"host": "ok"},
    )
    monkeypatch.setattr(control_candidate, "copy_release_snapshot", lambda _context: None)
    monkeypatch.setattr(control_candidate, "update_index", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(control_candidate, "_verify_runtime_module_imports", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        control_candidate,
        "_build_image",
        lambda *_args, ensured_project_builder, **_kwargs: image_builders.append(ensured_project_builder),
    )
    monkeypatch.setattr(
        control_candidate,
        "_verified_image_id",
        lambda _context, _runner, role, **_kwargs: {
            registered_role: f"sha256:{index:064x}"
            for index, registered_role in enumerate(deployment_image_specs_by_role(), start=1)
        }[role],
    )
    monkeypatch.setattr(
        control_candidate,
        "_initialize_candidate_storage",
        lambda *_args, temporary_owner: None,
    )
    monkeypatch.setattr(
        control_candidate,
        "_prepare_candidate_storage",
        lambda *_args: {"revision": 2},
    )
    monkeypatch.setattr(
        control_candidate,
        "_storage_command",
        lambda _context, _runner, command, *_args: (
            {
                "verified": True,
                "schemas": context.plan["schemas"],
                "row_counts": {"identity": 0, "upload": 0, "ocr": 0, "conversation": 0},
            }
            if command is PostgresBackupCommand.VERIFY
            else {"result": "backup_set_verified"}
        ),
    )
    monkeypatch.setattr(
        control_candidate,
        "_render_and_preflight",
        lambda *_args, temporary_owner: "c" * 64,
    )
    monkeypatch.setattr(
        control_candidate,
        "_start_and_accept_candidate",
        lambda *_args, **_kwargs: {"health": "healthy"},
    )
    tls_gateway_evidence = {
        "tls_identity": "verified",
        "backend_route": "verified",
        "authentication_boundary": "enforced",
        "forwarded_source_injected": False,
        "gateway_container_absent": True,
        "published_port_absent": True,
    }
    monkeypatch.setattr(
        control_candidate,
        "_run_candidate_tls_boundary_probe",
        lambda *_args, **_kwargs: dict(tls_gateway_evidence),
    )
    self_check_evidence = {
        "schema": "lyraflockDeploymentSelfCheckBinding/v1",
        "status": "passed",
        "receipt_sha256": "d" * 64,
    }
    monkeypatch.setattr(
        control_candidate,
        "_run_candidate_self_check",
        lambda *_args, **_kwargs: dict(self_check_evidence),
    )
    monkeypatch.setattr(
        control_candidate,
        "_cleanup_candidate",
        lambda *_args: {
            "candidate_root_absent": True,
            "candidate_tombstone_absent": True,
            "project_containers_absent": True,
            "project_networks_absent": True,
        },
    )
    monkeypatch.setattr(
        control_candidate,
        "_require_candidate_preserved_production",
        lambda _context, _runner: None,
    )
    for phase in control_candidate.CANDIDATE_PHASES:
        executor.run["inflight_phase"] = phase.name
        phase.action(executor)
        assert phase.name in executor.run["phase_evidence"]
        executor.run["completed_phases"].append(phase.name)
        executor.run["inflight_phase"] = None

    assert set(executor.run["image_ids"]) == {spec.role for spec in DEPLOYMENT_IMAGE_SPECS}
    assert builder_ensures == [expected_builder] * len(DEPLOYMENT_IMAGE_SPECS)
    assert image_builders == [expected_builder] * len(DEPLOYMENT_IMAGE_SPECS)
    assert executor.run["acceptance"] == {
        "health": "healthy",
        "tls_gateway": tls_gateway_evidence,
    }
    assert executor.run["deployment_self_check"] == self_check_evidence
    storage_evidence = executor.run["phase_evidence"]["storage_prepared"]
    assert storage_evidence["backup"]["status"] == "verified"
    assert storage_evidence["backup"]["backup_set_ref"] == (f"candidate-{context.plan['plan_id']}-v1")

    non_image_phase = next(phase for phase in control_candidate.CANDIDATE_PHASES if phase.resource_role is None)
    executor.run["inflight_phase"] = non_image_phase.name
    with pytest.raises(DeploymentControlError) as captured:
        executor._phase_build_image()
    assert _diagnostic_code(captured) == "IMAGE_PHASE_CONTRACT_INVALID"

    executor.run["inflight_phase"] = "unknown"
    with pytest.raises(DeploymentControlError) as captured:
        executor._inflight_phase()
    assert _diagnostic_code(captured) == "RUN_JOURNAL_DRIFT"


@pytest.mark.parametrize("registered", [False, True])
def test_candidate_image_identity_survives_runtime_check_failure_without_acceptance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    registered: bool,
) -> None:
    """失败镜像保留可审计的清理身份，重试不能把身份登记当作运行校验通过。"""

    _allow_executor_owned_deployment_layout(monkeypatch)
    context = _build_context(tmp_path, materialize_release_contracts=False)
    _create_managed_layout(context.deployment_layout)
    executor = control_candidate.CandidateExecutor(context, _PlanRunner())
    phase = next(phase for phase in control_candidate.CANDIDATE_PHASES if phase.resource_role == "backend")
    image_id = "sha256:" + "a" * 64
    executor.run["inflight_phase"] = phase.name
    if registered:
        executor.run["image_ids"]["backend"] = image_id
    executor._persist()
    builds: list[str] = []
    monkeypatch.setattr(control_candidate, "_ensure_project_builder", lambda *_args: context.plan["build"]["builder"])
    monkeypatch.setattr(control_candidate, "_build_image", lambda *_args, **_kwargs: builds.append("build"))
    monkeypatch.setattr(control_candidate, "_verified_image_id", lambda *_args, **_kwargs: image_id)
    checked: list[str] = []

    def check_runtime(*_args: object, image_reference: str, **_kwargs: object) -> None:
        """检查磁盘 journal 已登记精确 ID，并在首轮模拟运行校验失败。"""

        persisted = json.loads(executor.run_path.read_text(encoding="utf-8"))
        assert persisted["image_ids"]["backend"] == image_reference == image_id
        assert phase.name not in persisted["phase_evidence"]
        checked.append(image_reference)
        if len(checked) == 1:
            raise DeploymentControlError(
                control_contracts.Diagnostic(
                    "RUNTIME_MODULE_IMPORT_SMOKE_FAILED",
                    "backend",
                    "合成运行校验失败",
                    "修复运行输入",
                )
            )

    monkeypatch.setattr(control_candidate, "_verify_runtime_module_imports", check_runtime)
    with pytest.raises(DeploymentControlError) as captured:
        executor._phase_build_image()
    assert _diagnostic_code(captured) == "RUNTIME_MODULE_IMPORT_SMOKE_FAILED"
    assert phase.name not in executor.run["phase_evidence"]
    assert phase.name not in executor.run["completed_phases"]
    executor._phase_build_image()
    assert checked == [image_id, image_id]
    assert builds == ([] if registered else ["build"])
    assert executor.run["phase_evidence"][phase.name] == {"image_id": image_id, "reused": True}


def test_candidate_self_check_publishes_only_from_exact_precleanup_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """阶段内可发布证据，但正式消费仍必须等待 cleanup 终态。"""

    _allow_executor_owned_deployment_layout(monkeypatch)
    context = _build_context(tmp_path)
    _create_managed_layout(context.deployment_layout)
    executor = control_candidate.CandidateExecutor(context, _PlanRunner())
    self_check_phase = next(
        phase
        for phase in control_candidate.CANDIDATE_PHASES
        if phase.action is control_candidate.CandidateExecutor._phase_self_check
    )
    phase_index = control_candidate.CANDIDATE_PHASES.index(self_check_phase)
    completed = [phase.name for phase in control_candidate.CANDIDATE_PHASES[:phase_index]]
    phase_evidence: dict[str, object] = {name: {"synthetic": True} for name in completed}
    phase_evidence["storage_prepared"] = {
        "backup": {
            "status": "verified",
            "application_binding_digest": "a" * 64,
            "backup_set_ref": f"candidate-{context.plan['plan_id']}-v1",
            "verification_digest": "a" * 64,
        },
    }
    executor.run.update(
        {
            "completed_phases": completed,
            "inflight_phase": self_check_phase.name,
            "phase_evidence": phase_evidence,
            "image_ids": {
                role: f"sha256:{index:064x}" for index, role in enumerate(deployment_image_specs_by_role(), start=1)
            },
            "acceptance": {"health": "healthy"},
            "production_baseline_unchanged": True,
        }
    )
    self_check = {
        "schema": "lyraflockDeploymentSelfCheckBinding/v1",
        "status": "passed",
        "receipt_sha256": "b" * 64,
    }
    monkeypatch.setattr(
        control_candidate,
        "_run_candidate_self_check",
        lambda *_args, **_kwargs: dict(self_check),
    )
    monkeypatch.setattr(
        control_candidate,
        "_require_candidate_preserved_production",
        lambda *_args: None,
    )

    executor._phase_self_check()  # noqa: SLF001

    evidence_path = context.deployment_layout.candidate_evidence_file(str(context.plan["plan_id"]))
    persisted = json.loads(evidence_path.read_text(encoding="utf-8"))
    assert persisted["deployment_self_check"] == self_check
    with pytest.raises(DeploymentControlError) as nonterminal:
        control_candidate._candidate_evidence_document(context.plan, executor.run)
    assert _diagnostic_code(nonterminal) == "RUN_JOURNAL_DRIFT"

    executor.run["completed_phases"] = [phase.name for phase in control_candidate.CANDIDATE_PHASES]
    executor.run["inflight_phase"] = None
    evidence = executor.run["phase_evidence"]
    assert isinstance(evidence, dict)
    cleanup_phase = control_candidate.CANDIDATE_PHASES[-1]
    evidence[cleanup_phase.name] = {"candidate_root_absent": True}
    assert control_candidate._candidate_evidence_document(context.plan, executor.run) == persisted


@pytest.mark.parametrize(
    ("case", "expected_code"),
    (
        ("inverse_cursor", "PROMOTION_INTERRUPTED_ROLLED_BACK"),
        ("final_verification", "PROMOTION_INTERRUPTED_ROLLED_BACK"),
        ("foreign_kind", "DEPLOYMENT_KIND_INVALID"),
        ("committed", "CANDIDATE_EVIDENCE_REQUIRED"),
        ("confirmation", "PROMOTION_CONFIRMATION_DRIFT"),
        ("candidate", "RUN_JOURNAL_DRIFT"),
        ("readiness_commit", "PROMOTION_JOURNAL_DRIFT"),
        ("missing_attempt", "PROMOTION_JOURNAL_DRIFT"),
        ("null_attempt", "PROMOTION_JOURNAL_DRIFT"),
        ("candidate_missing_attempt", "CANDIDATE_VALIDATION_ATTEMPT_DRIFT"),
        ("candidate_null_attempt", "CANDIDATE_VALIDATION_ATTEMPT_DRIFT"),
        ("candidate_sequence", "CANDIDATE_VALIDATION_ATTEMPT_DRIFT"),
    ),
)
def test_public_install_inverse_recovery_preserves_registered_boundaries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    expected_code: str,
) -> None:
    """首装失败从原登记入口补完 inverse；提交点、安装身份和原验收事实仍不可绕过。"""

    _allow_executor_owned_deployment_layout(monkeypatch)
    roles = deployment_input_specs_by_role()
    profile = _profile_values(tmp_path)
    layout = DeploymentLayout(Path(profile[roles["deployment_root"].name]))
    _create_managed_layout(layout)
    release = layout.release_layout("release-install")
    for digest_key in ("release_identity_digest", "runtime_topology_digest"):
        source = control_planning.release_input_path(_ROOT, digest_key)
        destination = release.root / source.relative_to(_ROOT)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, destination)
    candidate_fields = _candidate_terminal_journal_fields()
    image_ids = candidate_fields["image_ids"]
    assert isinstance(image_ids, dict)
    policy = control_planning.load_release_runtime_policy(_ROOT)
    target = control_contracts._PromotionTargetPreparation(
        verified_image_ids=image_ids,
        release_root=release.root,
        policy=policy,
        topology=control_planning.load_topology(_ROOT),
        contract=control_planning.profile_contract(_ROOT),
        profile=profile,
        edge_public_identity=EdgePublicIdentityMaterial(
            public_ipv4s=("198.51.100.30",), digest="a" * 64, path=tmp_path / "edge-public-identity",
        ),
        instance_root=Path(profile[roles["instance_root"].name]),
        active_binding=None,
        pointer_release=None,
    )
    body = {
        **_promotion_plan_fields(layout.root),
        "deployment_kind": "foreign" if case == "foreign_kind" else "install",
        "release": {"release_id": release.root.name, "candidate_ref": "candidate-install"},
        "source": {"commit": "a" * 40},
        "build": {"build_time": "2026-08-01T00:00:00Z", "recipe_digest": "b" * 64, "image_tag": "test"},
        "schemas": control_planning._schema_identity(
            control_planning.release_input_path(_ROOT, "release_identity_digest"),
        ),
        "production_storage": {"generation_ref": "generation-install", "instance_ref": "instance-install"},
    }
    environment = control_promotion._prepare_promotion_environment(
        plan=body, target=target, storage_generation="generation-install",
    )
    environment_bytes = control_local_io.render_env(environment)
    inputs = body["inputs"]
    assert isinstance(inputs, dict)
    inputs.update({
        "candidate_resolved_env_digest": sha256_bytes(environment_bytes),
        "production_resolved_env_digest": sha256_bytes(environment_bytes),
    })
    release.resolved_environment.parent.mkdir(parents=True, exist_ok=True)
    release.resolved_environment.write_bytes(environment_bytes)
    plan_id = sha256_bytes(canonical_json_bytes(body))[: control_local_io.PLAN_ID_HEX_LENGTH]
    plan = {**body, "plan_id": plan_id}
    plan_digest = sha256_bytes(canonical_json_bytes(plan))
    confirmation_word = f"{control_promotion.PROMOTION_CONFIRMATION_PREFIX}{plan_id}"
    confirmation = {
        "schema": "lyraflockDeploymentPromotionConfirmation/v1",
        "plan_sha256": plan_digest,
        "confirmation_sha256": sha256_bytes(confirmation_word.encode()),
        "confirmed_at": "2026-08-01T00:00:00Z",
    }
    receipt_bytes = render_deployment_self_check_receipt(sample_self_check_receipt())
    first_phase = control_promotion.PROMOTION_PHASES[0]
    cursor = first_phase.name if case in {"inverse_cursor", "readiness_commit"} else None
    readiness = {
        **_promotion_readiness_receipt(),
        "deployment_kind": "install",
        "plan_digest": plan_digest,
        "storage": {"revision": 0, "phase": "absent"},
    }
    run: dict[str, object] = {
        **candidate_fields,
        "schema": control_contracts.RUN_SCHEMA,
        "plan_id": plan_id,
        "status": (
            control_contracts.DeploymentRunStatus.PROMOTING.value if case == "readiness_commit"
            else control_contracts.DeploymentRunStatus.ROLLBACK_FAILED_AFTER_INTERRUPTED_PROMOTE.value
            if case == "final_verification"
            else control_contracts.DeploymentRunStatus.ROLLBACK_FAILED_AFTER_FAILED_PROMOTE.value
        ),
        "promotion_completed_phases": [],
        "promotion_inflight_phase": cursor,
        "promotion_rollback_inflight_phase": cursor,
        "promotion_phase_evidence": {},
        "promotion_stage_deadlines_seconds": {first_phase.name: first_phase.timeout_seconds},
        "promotion_confirmation": confirmation,
        "promotion_readiness": readiness,
        "promotion_attempt": {
            "schema": "lyraflockDeploymentPromotionAttempt/v1",
            "sequence": 1,
            "started_at": "2026-08-01T00:00:00Z",
        },
        "deployment_self_check": {
            "schema": "lyraflockDeploymentSelfCheckBinding/v1",
            "status": "passed",
            "receipt": json.loads(receipt_bytes),
            "receipt_sha256": sha256_bytes(receipt_bytes),
            "backend_image_id": image_ids["backend"],
            "candidate_environment_sha256": sha256_bytes(environment_bytes),
        },
    }
    if case == "committed":
        run["install_commit_point"] = {
            "schema": "lyraflockDeploymentInstallCommitPoint/v1", "plan_sha256": plan_digest,
            "release_id": release.root.name, "traffic_may_have_started": True,
        }
    elif case == "confirmation":
        run["promotion_confirmation"] = {**confirmation, "plan_sha256": "f" * 64}
    elif case == "candidate":
        run["phase_evidence"] = {}
    elif case == "missing_attempt":
        del run["promotion_attempt"]
    elif case == "null_attempt":
        run["promotion_attempt"] = None
    elif case == "candidate_missing_attempt":
        del run["candidate_validation_attempt"]
    elif case == "candidate_null_attempt":
        run["candidate_validation_attempt"] = None
    elif case == "candidate_sequence":
        candidate_attempt = run["candidate_validation_attempt"]
        assert isinstance(candidate_attempt, dict)
        candidate_attempt["sequence"] = 2
    elif case == "readiness_commit":
        run.update(install_commit_point="corrupt", promotion_readiness=None)
        control_attempts.ensure_promotion_attempt(run)
    plan_path = layout.plan_file(plan_id)
    run_path = layout.run_file(plan_id)
    _write_json(plan_path, plan)
    _write_json(run_path, run)
    _write_json(layout.deployment_index_file, {
        "schema": control_state_store.INDEX_SCHEMA,
        "deployments": {plan_id: plan["release"]},
    })
    original_run = run_path.read_bytes()
    workspace = layout.promotion_preflight_layout(plan_id).root
    if cursor is not None:
        workspace.mkdir(parents=True)
        (workspace / "preflight.json").write_text("{}", encoding="utf-8")
    unit_queries = [("systemctl", "is-active", unit) for unit in control_planning.edge_unit_names(policy)]
    runner = _StaticRunner({command: CompletedCommand(command, 3, "inactive\n", "") for command in unit_queries})
    forward_actions: list[str] = []

    def reject_forward(_executor: control_promotion.PromotionExecutor) -> None:
        """inverse 入口不得执行任何前向阶段。"""

        forward_actions.append("forward")
        pytest.fail("inverse recovery entered a forward action")

    monkeypatch.setattr(control_promotion, "PROMOTION_PHASES", tuple(
        dataclasses.replace(phase, action=reject_forward) for phase in control_promotion.PROMOTION_PHASES
    ))
    # 目标制品和知识维护锁由宿主边界提供，登记读取、环境投影、inverse 与持久化使用真实实现。
    monkeypatch.setattr(control_promotion, "_prepare_promotion_target", lambda **_kwargs: target)
    monkeypatch.setattr(
        control_promotion, "hold_knowledge_application_publication_v2",
        lambda *_args, **_kwargs: contextlib.nullcontext(),
    )

    with pytest.raises(DeploymentControlError) as captured:
        control_promotion.promote_registered_plan(
            plan_path, runner=runner, confirmation_prefix=control_promotion.PROMOTION_CONFIRMATION_PREFIX,
            confirmation=confirmation_word if case in {"foreign_kind", "committed"} else None,
        )

    assert _diagnostic_code(captured) == expected_code
    assert forward_actions == []
    if expected_code != "PROMOTION_INTERRUPTED_ROLLED_BACK":
        assert runner.commands == []
        assert run_path.read_bytes() == original_run
        if cursor is not None:
            assert workspace.is_dir()
        return
    durable = json.loads(run_path.read_text(encoding="utf-8"))
    assert durable["status"] == control_contracts.DeploymentRunStatus.PROMOTING.value
    assert durable["promotion_completed_phases"] == []
    assert durable["promotion_inflight_phase"] is None
    assert durable["promotion_rollback_inflight_phase"] is None
    assert durable["promotion_confirmation"] == confirmation
    assert durable["install_inverse_completed"] == {"storage_preserved": True, "traffic_started": False}
    assert not workspace.exists()
    assert runner.commands == unit_queries


def _installed_run(tmp_path: Path) -> tuple[DeploymentLayout, dict[str, object], dict[str, object]]:
    """使用候选和正式存储分离的安装记录构造可复核终态。"""

    layout = DeploymentLayout(tmp_path / "deployment")
    _create_managed_layout(layout)
    plan_id = "f" * control_local_io.PLAN_ID_HEX_LENGTH
    release_id = "release-install"
    candidate_ref = "candidate-install"
    generation_ref = "generation-install"
    instance_ref = "instance-install"
    plan = {
        **_promotion_plan_document(plan_id),
        "mode": "candidate",
        "deployment_kind": "install",
        "release": {
            "release_id": release_id,
            "candidate_ref": candidate_ref,
        },
        "candidate": {
            "generation_ref": "generation-candidate",
            "instance_ref": "instance-candidate",
        },
        "production_storage": {"generation_ref": generation_ref, "instance_ref": instance_ref},
    }
    promotion_phases = list(control_promotion.PROMOTION_PHASES)
    run: dict[str, object] = {
        **_candidate_terminal_journal_fields(),
        "schema": control_contracts.RUN_SCHEMA,
        "plan_id": plan_id,
        "status": control_contracts.DeploymentRunStatus.PROMOTED.value,
        "promotion_completed_phases": [phase.name for phase in promotion_phases],
        "promotion_inflight_phase": None,
        "promotion_rollback_inflight_phase": None,
        "promotion_phase_evidence": {phase.name: {"synthetic": True} for phase in promotion_phases},
        "promotion_stage_deadlines_seconds": {phase.name: phase.timeout_seconds for phase in promotion_phases},
        "install_storage_intent": control_state_store.install_storage_intent_document(plan),
        "install_storage_binding": {
            "schema": control_state_store.INSTALL_STORAGE_BINDING_SCHEMA,
            "generation_ref": generation_ref,
            "instance_ref": instance_ref,
            "preserve_on_failure": True,
        },
        "install_network": {
            "network_id": "a" * 64,
            "network_name": "install-network",
        },
        "install_commit_point": {
            "schema": "lyraflockDeploymentInstallCommitPoint/v1",
            "plan_sha256": sha256_bytes(canonical_json_bytes(plan)),
            "release_id": release_id,
            "traffic_may_have_started": True,
        },
        "new_backend": {
            "container_id": "b" * 64,
            "image_id": "sha256:install-backend",
            "running": True,
            "health": "healthy",
            "restart_count": 0,
        },
        "new_gateway": {
            "present": True,
            "container_id": "c" * 64,
            "image_id": "sha256:install-gateway",
            "running": True,
            "status": control_contracts._StableContainerStatus.RUNNING.value,
            "restart_count": 0,
        },
    }
    _write_json(
        layout.deployment_index_file,
        {
            "schema": control_state_store.INDEX_SCHEMA,
            "deployments": {
                plan_id: {
                    "release_id": release_id,
                    "candidate_ref": candidate_ref,
                }
            },
        },
    )
    run_path = layout.run_file(plan_id)
    _write_json(run_path, run)
    return layout, plan, run


def test_promoted_install_returns_idempotently_after_real_terminal_validation(tmp_path: Path) -> None:
    """同一安装请求在完成后直接返回已核验的记录，不覆盖磁盘内容。"""

    layout, plan, run = _installed_run(tmp_path)
    run_path = layout.run_file(str(plan["plan_id"]))
    original = run_path.read_bytes()

    result = control_promotion._promote_registered_plan_locked(
        plan,
        layout,
        runner=_PlanRunner(),
    )

    assert result == run
    assert run_path.read_bytes() == original


def test_promoted_terminal_closure_failure_never_persists_promoted(
    tmp_path: Path,
) -> None:
    """内存终态闭包失败时，正式 run 文件必须停留在原 promoting 提交点。"""

    layout, plan, run, run_path, _index = _promotion_commit_documents(tmp_path)
    phases = control_promotion.PROMOTION_PHASES
    run.update(
        {
            "status": control_contracts.DeploymentRunStatus.PROMOTING.value,
            "promotion_completed_phases": [phase.name for phase in phases],
            "promotion_phase_evidence": {phase.name: {"synthetic": True} for phase in phases},
            "promotion_stage_deadlines_seconds": {phase.name: phase.timeout_seconds for phase in phases},
            "new_backend": {
                "container_id": "b" * 64,
                "image_id": "sha256:new",
                "running": True,
                "health": "healthy",
                "restart_count": 0,
            },
            "new_gateway": {
                "present": True,
                "container_id": "c" * 64,
                "image_id": "sha256:new-gateway",
                "running": True,
                "status": control_contracts._StableContainerStatus.RUNNING.value,
                "restart_count": 0,
            },
        }
    )
    image_ids = run["image_ids"]
    assert isinstance(image_ids, dict)
    image_ids.pop(next(iter(deployment_image_specs_by_role())))
    _write_json(run_path, run)

    with pytest.raises(DeploymentControlError) as captured:
        control_promotion._persist_promoted_terminal(run_path, run, plan)

    assert _diagnostic_code(captured) == "RUN_JOURNAL_DRIFT"
    durable = json.loads(run_path.read_text(encoding="utf-8"))
    assert durable["status"] == control_contracts.DeploymentRunStatus.PROMOTING.value
    assert "promoted_at" not in durable


def test_candidate_resume_verifiers_reject_each_evidence_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """候选续跑验证器分别拒绝宿主、镜像、存储、配置及验收漂移。"""
    monkeypatch.setattr(control_candidate.CandidateExecutor, "_candidate_backup_policy",
                        lambda self: {"status": "enabled", "application_binding_digest": "a" * 64})


    context = _build_context(tmp_path)
    _create_managed_layout(context.deployment_layout)
    context.candidate_root.mkdir(parents=True, exist_ok=True)
    runner = _StaticRunner(
        {},
        fallback=CompletedCommand((), 0, "", ""),
    )
    executor = control_candidate.CandidateExecutor(context, runner)
    by_verifier = {
        phase.resume_verifier: phase
        for phase in control_candidate.CANDIDATE_PHASES
        if phase.resume_verifier is not None
    }

    host_phase = by_verifier[control_candidate.CandidateExecutor._verify_host_preflight]
    monkeypatch.setattr(
        control_candidate,
        "host_capability_preflight",
        lambda *_args: {"host": "current"},
    )
    executor._verify_host_preflight(host_phase, {"host": "current"})
    with pytest.raises(DeploymentControlError):
        executor._verify_host_preflight(host_phase, {"host": "drift"})

    materialized_phase = by_verifier[control_candidate.CandidateExecutor._verify_materialized]
    context.candidate_layout.compose_override.write_bytes(control_candidate._candidate_override(context))
    context.release_layout.resolved_environment.parent.mkdir(
        parents=True,
        exist_ok=True,
    )
    context.release_layout.resolved_environment.write_bytes(control_local_io.render_env(context.candidate_environment))
    materialized_evidence = {
        "override_digest": sha256_bytes(control_candidate._candidate_override(context)),
        "resolved_env_digest": context.plan["inputs"]["candidate_resolved_env_digest"],
    }
    executor._verify_materialized(
        materialized_phase,
        materialized_evidence,
    )
    with pytest.raises(DeploymentControlError):
        executor._verify_materialized(materialized_phase, {})

    image_phase = next(phase for phase in control_candidate.CANDIDATE_PHASES if phase.resource_role is not None)
    assert image_phase.resource_role is not None
    image_id = "sha256:" + "1" * 64
    executor.run["image_ids"][image_phase.resource_role] = image_id
    monkeypatch.setattr(
        control_candidate,
        "_verified_image_id",
        lambda *_args, **_kwargs: image_id,
    )
    executor._verify_built_image(
        image_phase,
        {"image_id": image_id},
    )
    with pytest.raises(DeploymentControlError):
        executor._verify_built_image(image_phase, {"image_id": "drift"})

    storage_phase = by_verifier[control_candidate.CandidateExecutor._verify_storage]
    storage = {
        "phase": "active",
        "revision": 3,
        "active": {
            "generation_ref": context.plan["candidate"]["generation_ref"],
            "instance_ref": context.plan["candidate"]["instance_ref"],
        },
    }
    backup_ref = f"candidate-{context.plan['plan_id']}-v1"
    backup_verification = {
        "verified": True,
        "schemas": context.plan["schemas"],
        "row_counts": {"identity": 0, "upload": 0, "ocr": 0, "conversation": 0},
    }
    monkeypatch.setattr(
        control_candidate,
        "_storage_command",
        lambda _context, _runner, command, *_args: (
            storage if command is StorageGenerationCommand.STATUS else backup_verification
        ),
    )
    storage_evidence = {
        "revision": 3,
        "backup": {
            "status": "verified",
            "application_binding_digest": "a" * 64,
            "backup_set_ref": backup_ref,
            "verification_digest": sha256_bytes(canonical_json_bytes(backup_verification)),
        },
    }
    executor._verify_storage(storage_phase, storage_evidence)
    with pytest.raises(DeploymentControlError):
        executor._verify_storage(
            storage_phase,
            {**storage_evidence, "revision": 4},
        )

    preflight_phase = by_verifier[control_candidate.CandidateExecutor._verify_preflight]
    context.candidate_layout.rendered_compose.write_bytes(b"{}")
    compose_digest = sha256_bytes(b"{}")
    executor._verify_preflight(
        preflight_phase,
        {"compose_digest": compose_digest},
    )
    with pytest.raises(DeploymentControlError):
        executor._verify_preflight(preflight_phase, {})

    accepted_phase = by_verifier[control_candidate.CandidateExecutor._verify_accepted]
    runtime_acceptance = {"health": "healthy"}
    gateway_image_id = "sha256:" + "3" * 64
    acceptance = {
        **runtime_acceptance,
        "tls_gateway": {
            "tls_identity": "verified",
            "backend_route": "verified",
            "authentication_boundary": "enforced",
            "forwarded_source_injected": False,
            "gateway_image_id_digest": sha256_bytes(gateway_image_id.encode("utf-8")),
            "gateway_container_absent": True,
            "published_port_binding_released": True,
        },
    }
    executor.run["acceptance"] = acceptance
    executor.run["image_ids"]["backend"] = "sha256:" + "1" * 64
    executor.run["image_ids"]["gateway"] = gateway_image_id
    monkeypatch.setattr(
        control_candidate,
        "_candidate_runtime_evidence",
        lambda *_args, **_kwargs: runtime_acceptance,
    )
    accepted_evidence = {"acceptance_digest": sha256_bytes(canonical_json_bytes(acceptance))}
    executor._verify_accepted(accepted_phase, accepted_evidence)
    with pytest.raises(DeploymentControlError):
        executor._verify_accepted(accepted_phase, {})

    executor.run["completed_phases"] = [accepted_phase.name]
    monkeypatch.setattr(
        control_candidate,
        "_candidate_runtime_evidence",
        lambda *_args, **_kwargs: {"health": "drift"},
    )
    with pytest.raises(DeploymentControlError):
        executor._verify_accepted(accepted_phase, accepted_evidence)


@pytest.mark.usefixtures("isolated_knowledge_query_host")
def test_promotion_phase_methods_follow_registered_objects_and_inverse(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """正式阶段及 inverse 只使用构造器冻结的本次 release、unit 与镜像。"""

    context = _build_context(tmp_path)
    policy = control_planning.load_release_runtime_policy(_ROOT)
    production_environment = dict(context.candidate_environment)
    production_environment["APP_PUBLIC_BINDINGS"] = '[{"bind_ipv4":"192.0.2.10","port":19081}]'
    production_environment[policy.policy.acl.source_cidr_environment] = "198.51.100.20/32"
    run: dict[str, object] = {
        "schema": control_contracts.RUN_SCHEMA,
        "promotion_completed_phases": [],
        "promotion_phase_evidence": {},
        "promotion_inflight_phase": None,
    }
    runner = _StaticRunner(
        {},
        fallback=CompletedCommand((), 0, "", ""),
    )
    executor = _promotion_executor(
        tmp_path,
        run,
        layout=context.deployment_layout,
        plan=context.plan,
        runner=runner,
    )
    executor.new_release = tmp_path / "new-release"
    for release in (executor.new_release,):
        identity = release / "release/current.json"
        identity.parent.mkdir(parents=True, exist_ok=True)
        identity.write_bytes((_ROOT / "release/current.json").read_bytes())
    executor.new_policy = copy.deepcopy(policy)
    executor.production_environment = production_environment
    executor.verified_image_ids = {
        "backend": "sha256:new",
        "gateway": "sha256:new-gateway",
    }
    application_publications: list[dict[str, bool]] = []
    monkeypatch.setattr(executor, "_application_binding", lambda **kwargs: application_publications.append(kwargs))
    topology = control_planning.load_topology(_ROOT)
    network_operations: list[tuple[Path, str]] = []
    control_replacements: dict[str, object] = {
        "_run_edge_runtime": lambda root, _policy, _runner, *, command="validate": (
            network_operations.append((root, command))
        ),
        "load_release_topology": lambda _root: topology,
        "_start_edge_units": lambda *_args: None,
        "_assert_unit_activity": lambda *_args: None,
        "assert_public_endpoint_bindable": lambda *_args: None,
        "verify_registered_release_environment": lambda *_args, **_kwargs: None,
        "_install_edge_release": lambda material, **kwargs: (
            material == executor.new_release
            and set(kwargs) == {"runner"}
        ) or pytest.fail("仅可安装本实例的冻结材料"),
        "atomic_write": lambda *_args, **_kwargs: None,
        "backend_runtime_evidence": lambda *_args: {
            "container_id": "c" * 64,
            "image_id": "sha256:new",
            "running": True,
            "health": "healthy",
            "restart_count": 0,
        },
        "assert_backend_runtime": lambda *_args, **_kwargs: None,
    }
    for name, replacement in control_replacements.items():
        monkeypatch.setattr(control_promotion, name, replacement)
    executor_replacements: dict[str, object] = {
        "_assert_shared_network_endpoints": lambda _expected: None,
        "_assert_new_network_endpoints": lambda **_kwargs: None,
    }
    for name, replacement in executor_replacements.items():
        monkeypatch.setattr(executor, name, replacement)
    monkeypatch.setattr(control_promotion, "capture_install_network_evidence",
                        lambda **_kwargs: {"network_id": "d" * 64, "network_name": "install-network"})
    monkeypatch.setattr(executor, "_persist", lambda: None)
    new_gateway_running = {"value": False}

    def gateway_evidence(release_root: Path, _runner: control_contracts.CommandRunner) -> dict[str, object]:
        """按查询的登记 release 返回旧容器或新容器的实际状态。"""

        assert release_root == executor.new_release
        return {
            "present": True,
            "container_id": "e" * 64,
            "image_id": "sha256:new-gateway",
            "running": new_gateway_running["value"],
            "status": (
                control_contracts._StableContainerStatus.RUNNING.value
                if new_gateway_running["value"]
                else control_contracts._StableContainerStatus.CREATED.value
            ),
            "restart_count": 0,
        }

    monkeypatch.setattr(control_promotion, "gateway_runtime_evidence", gateway_evidence)

    preflight = control_promotion.PROMOTION_PHASES[0]
    executor.journal.begin(preflight)
    executor.journal.record({"storage_revision": 0})
    executor.journal.complete(preflight.name)

    def invoke(operation: Callable[[control_promotion.PromotionExecutor], None]) -> None:
        """调用注册表显式绑定的正式阶段 action 或 inverse。"""

        phase = next(
            item
            for item in control_promotion.PROMOTION_PHASES
            if operation is item.action or operation is item.rollback
        )
        if operation is phase.action:
            executor.journal.begin(phase)
            operation(executor)
            executor.journal.complete(phase.name)
        else:
            operation(executor)

    monkeypatch.setattr(
        control_promotion,
        "compose_for_release",
        lambda *_args: CompletedCommand((), 0, "", ""),
    )
    for operation in (
        control_promotion.PromotionExecutor._phase_prepare_shared_network,
        control_promotion.PromotionExecutor._rollback_verify_shared_network,
        control_promotion.PromotionExecutor._phase_start_new_backend,
        control_promotion.PromotionExecutor._phase_create_new_gateway,
    ):
        invoke(operation)

    monkeypatch.setattr(
        control_promotion,
        "active_release_path",
        lambda _policy: executor.new_release,
    )
    invoke(control_promotion.PromotionExecutor._phase_install_new_edge)
    assert application_publications == []
    before_activation = copy.deepcopy(run)
    prefix = [p for p in control_promotion.PROMOTION_PHASES if p.name != "new_edge_started"]
    prefix = prefix[:next(i for i,p in enumerate(prefix) if p.name == "new_edge_installed") + 1]
    before_activation["promotion_inflight_phase"] = None
    before_activation["promotion_completed_phases"] = [p.name for p in prefix]
    before_activation["promotion_stage_deadlines_seconds"] = {p.name: p.timeout_seconds for p in prefix}
    recorded = before_activation["promotion_phase_evidence"]
    assert isinstance(recorded, dict)
    recorded["production_preflight_passed"] = {"storage_revision": 0}
    new_gateway_running["value"] = True
    invoke(control_promotion.PromotionExecutor._phase_start_new_edge)
    assert application_publications == [{}]
    assert isinstance(run["new_gateway"], dict)
    assert run["new_gateway"]["status"] == control_contracts._StableContainerStatus.RUNNING.value
    assert run["install_commit_point"] is not None

    # 使用另一份尚未接收流量的安装记录验证故障清理。
    new_gateway_running["value"] = False
    run = before_activation
    executor = _promotion_executor(tmp_path, run, layout=context.deployment_layout, plan=context.plan, runner=runner)
    executor.new_release = tmp_path / "new-release"
    executor.production_environment = production_environment
    executor.verified_image_ids = {"backend": "sha256:new", "gateway": "sha256:new-gateway"}
    for name, replacement in executor_replacements.items():
        monkeypatch.setattr(executor, name, replacement)
    monkeypatch.setattr(executor, "_application_binding", lambda **kwargs: application_publications.append(kwargs))
    monkeypatch.setattr(executor, "_assert_install_edge_inactive", lambda: None)
    monkeypatch.setattr(control_promotion, "_remove_exact_edge_release", lambda *_a, **_kw: None)
    monkeypatch.setattr(control_promotion, "active_release_path", lambda _policy: None)
    with monkeypatch.context() as inverse_patch:
        inverse_patch.setattr(
            executor,
            "_assert_registered_new_backend",
            lambda: pytest.fail("inverse 不得要求故障新 backend 健康"),
        )
        inverse_patch.setattr(
            executor,
            "_assert_registered_new_gateway",
            lambda **_kwargs: pytest.fail("inverse 不得要求新 gateway 仍存在"),
        )
        inverse_patch.setattr(
            executor,
            "_assert_new_network_endpoints",
            lambda **_kwargs: pytest.fail("inverse 不得依赖待删除的新网络端点"),
        )
        inverse_patch.setattr(
            control_promotion,
            "compose_release_args",
            lambda *_args: ("docker", "compose", "rm"),
        )
        executor._remove_installed_edge()
        assert application_publications[-1] == {"remove": True}
        invoke(control_promotion.PromotionExecutor._rollback_remove_new_gateway)
    assert "new_gateway" not in run
    monkeypatch.setattr(executor, "_production_storage_command", lambda *_args: pytest.fail("保留空库和正式数据"))
    network_id = "d" * 64
    command = ("docker", "network", "inspect", network_id)
    executor.runner = _StaticRunner({command: CompletedCommand(command, 1, "", "No such network")})
    executor._rollback_remove_new_project()
    executor.runner = runner
    assert network_operations == [(executor.new_release, "acl-apply"), (executor.new_release, "acl-remove")]
    assert set(executor.evidence) >= {
        phase.name
        for phase in control_promotion.PROMOTION_PHASES
        if phase.action
        in {
            control_promotion.PromotionExecutor._phase_prepare_shared_network,
            control_promotion.PromotionExecutor._phase_start_new_backend,
            control_promotion.PromotionExecutor._phase_create_new_gateway,
            control_promotion.PromotionExecutor._phase_install_new_edge,
        }
    }

    monkeypatch.setattr(
        control_promotion,
        "compose_for_release",
        lambda *_args: CompletedCommand((), 0, "remaining\n", ""),
    )
    monkeypatch.setattr(
        control_promotion,
        "compose_release_args",
        lambda *_args: ("docker", "compose", "rm"),
    )
    for operation, expected_code in (
        (control_promotion.PromotionExecutor._rollback_remove_new_project, "PROMOTION_INVERSE_FAILED"),
        (control_promotion.PromotionExecutor._rollback_remove_new_gateway, "PROMOTION_INVERSE_FAILED"),
    ):
        with pytest.raises(DeploymentControlError) as captured:
            invoke(operation)
        assert _diagnostic_code(captured) == expected_code

    monkeypatch.setattr(
        control_promotion,
        "gateway_runtime_evidence",
        lambda *_args: {"present": False},
    )
    with pytest.raises(DeploymentControlError) as captured:
        executor._phase_create_new_gateway()
    assert _diagnostic_code(captured) == "GATEWAY_CREATE_FAILED"
    monkeypatch.setattr(control_promotion, "active_release_path", lambda _policy: None)
    with pytest.raises(DeploymentControlError) as captured:
        executor._phase_install_new_edge()
    assert _diagnostic_code(captured) == "EDGE_RELEASE_INSTALL_FAILED"


def test_inverse_timeout_scope_restores_limit_and_preserves_new_failure(
    tmp_path: Path,
) -> None:
    """网络阶段清理遵守 30 秒命令上限，退出后恢复默认值并保留新失败证据。"""

    runner = SubprocessCommandRunner(
        control_environment=TEST_CONTROL_ENVIRONMENT,
    )
    executor = _promotion_executor(
        tmp_path,
        {
            "schema": control_contracts.RUN_SCHEMA,
            "promotion_completed_phases": [],
            "promotion_phase_evidence": {},
        },
        runner=runner,
    )
    phase = next(item for item in control_promotion.PROMOTION_PHASES if item.name == "shared_network_ready")
    runner._record_external_failure(exit_code=70, stdout="stale", stderr="")

    with (
        pytest.raises(RuntimeError, match="synthetic convergence failure"),
        executor._inverse_command_timeout_scope(phase),
    ):
        assert runner.command_timeout_seconds == 30
        assert runner.last_failure_evidence is None
        runner._record_external_failure(exit_code=71, stdout="current", stderr="")
        current_failure = runner.last_failure_evidence
        raise RuntimeError("synthetic convergence failure")
    assert runner.command_timeout_seconds == 1800
    assert runner.last_failure_evidence is current_failure


def test_promotion_resume_verifiers_close_each_runtime_domain(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """正式续跑验证器分别闭合 edge、旧项目、新 backend、gateway 与指针。"""

    context = _build_context(tmp_path)
    policy = control_planning.load_release_runtime_policy(_ROOT)
    runner = _StaticRunner(
        {},
        fallback=CompletedCommand((), 0, "", ""),
    )
    production_environment = {
        "APP_PUBLIC_BINDINGS": '[{"bind_ipv4":"192.0.2.10","port":19081}]',
        policy.policy.acl.source_cidr_environment: "198.51.100.20/32",
    }
    executor = _promotion_executor(
        tmp_path,
        {
            "schema": control_contracts.RUN_SCHEMA,
            "promotion_completed_phases": [],
            "promotion_phase_evidence": {},
        },
        layout=context.deployment_layout,
        plan=context.plan,
        runner=runner,
    )
    executor.production_environment = production_environment
    executor.verified_image_ids = {
        "backend": "sha256:new",
        "gateway": "sha256:new-gateway",
    }
    monkeypatch.setattr(control_promotion, "_assert_unit_activity", lambda *_args: None)
    monkeypatch.setattr(control_promotion, "assert_public_endpoint_bindable", lambda *_args: None)
    monkeypatch.setattr(
        executor,
        "_assert_shared_network_endpoints",
        lambda _expected: None,
    )
    monkeypatch.setattr(
        executor,
        "_assert_new_network_endpoints",
        lambda **_kwargs: None,
    )
    backend_evidence = {
        "container_id": "c" * 64,
        "running": True,
        "health": "healthy",
        "image_id": "sha256:new",
        "restart_count": 0,
    }
    monkeypatch.setattr(
        executor,
        "_assert_registered_new_backend",
        lambda: dict(backend_evidence),
    )
    monkeypatch.setattr(
        executor,
        "_assert_registered_new_gateway",
        lambda *, running: {
            "present": True,
            "container_id": "gateway-one",
            "image_id": "sha256:new-gateway",
            "running": running,
            "status": (
                control_contracts._StableContainerStatus.RUNNING.value
                if running
                else control_contracts._StableContainerStatus.CREATED.value
            ),
            "restart_count": 0,
        },
    )
    monkeypatch.setattr(
        control_promotion,
        "active_release_path",
        lambda _policy: executor.new_release,
    )
    by_verifier = {
        phase.resume_verifier: phase
        for phase in control_promotion.PROMOTION_PHASES
        if phase.resume_verifier is not None
    }
    new_edge_phase = by_verifier[control_promotion.PromotionExecutor._verify_new_edge_started]
    new_backend_phase = by_verifier[control_promotion.PromotionExecutor._verify_new_backend_started]
    new_gateway_phase = by_verifier[control_promotion.PromotionExecutor._verify_new_gateway_created]
    new_edge_install_phase = by_verifier[control_promotion.PromotionExecutor._verify_new_edge_installed]
    shared_network_phase = by_verifier[control_promotion.PromotionExecutor._verify_shared_network_ready]
    application_verifications: list[dict[str, bool]] = []
    monkeypatch.setattr(executor, "_application_binding", lambda **kwargs: application_verifications.append(kwargs))
    executor._verify_new_edge_started(new_edge_phase, {"units_active": True})
    assert application_verifications == [{"verify_only": True}]
    application_verifications.clear()
    with pytest.raises(DeploymentControlError):
        executor._verify_new_edge_started(new_edge_phase, {"units_active": False})

    monkeypatch.setattr(
        control_promotion,
        "compose_for_release",
        lambda *_args: CompletedCommand((), 0, "", ""),
    )
    executor._verify_shared_network_ready(
        shared_network_phase,
        {"network_creation_deferred": True},
    )
    with pytest.raises(DeploymentControlError):
        executor._verify_shared_network_ready(
            shared_network_phase,
            {"network_creation_deferred": False},
        )

    monkeypatch.setattr(
        control_promotion,
        "backend_runtime_evidence",
        lambda *_args: backend_evidence,
    )
    network_checks: list[tuple[Path, str]] = []
    monkeypatch.setattr(control_promotion, "_run_edge_runtime",
                        lambda root, _policy, _runner, *, command: network_checks.append((root, command)))
    executor._verify_new_backend_started(new_backend_phase, {"image_id": "sha256:new"})
    assert network_checks == [(executor.new_release, "acl-check")]
    with pytest.raises(DeploymentControlError):
        executor._verify_new_backend_started(new_backend_phase, {"image_id": "drift"})

    monkeypatch.setattr(
        control_promotion,
        "gateway_runtime_evidence",
        lambda *_args: {
            "present": True,
            "container_id": "gateway-one",
            "image_id": "sha256:new-gateway",
            "running": False,
            "status": control_contracts._StableContainerStatus.CREATED.value,
            "restart_count": 0,
        },
    )
    gateway_evidence = {
        "container_id_digest": sha256_bytes(b"gateway-one"),
        "image_id": "sha256:new-gateway",
    }
    executor._verify_new_gateway_created(new_gateway_phase, gateway_evidence)
    with pytest.raises(DeploymentControlError):
        executor._verify_new_gateway_created(new_gateway_phase, {})

    executor._verify_new_edge_installed(new_edge_install_phase, {"pointer_updated": True})
    assert application_verifications == []
    with pytest.raises(DeploymentControlError):
        executor._verify_new_edge_installed(new_edge_install_phase, {"pointer_updated": False})

    executor.run["promotion_inflight_phase"] = "unknown"
    with pytest.raises(DeploymentControlError) as captured:
        executor.journal.read()
    assert _diagnostic_code(captured) == "PROMOTION_JOURNAL_DRIFT"


def test_deployment_index_is_exact_unambiguous_and_cas_bound(
    tmp_path: Path,
) -> None:
    """部署索引只保存当前对象身份，并以 CAS 拒绝身份漂移。"""

    context = _build_context(tmp_path)
    layout = context.deployment_layout
    layout.deployments.mkdir(parents=True, exist_ok=True)
    assert control_state_store.load_deployment_index(layout) == {
        "schema": control_state_store.INDEX_SCHEMA,
        "deployments": {},
    }

    plan_id, _identity = _write_registered_history_pair(
        layout,
        release_id="release-one",
        candidate_ref="candidate-one",
        marker="status",
    )
    control_state_store.update_index(
        layout,
        plan_id=plan_id,
        release_id="release-one",
        candidate_ref="candidate-one",
    )
    persisted = json.loads(layout.deployment_index_file.read_text(encoding="utf-8"))
    assert persisted == {
        "schema": control_state_store.INDEX_SCHEMA,
        "deployments": {
            plan_id: {
                "release_id": "release-one",
                "candidate_ref": "candidate-one",
            }
        },
    }
    assert control_state_store.load_deployment_index(layout) == {
        "schema": control_state_store.INDEX_SCHEMA,
        "deployments": {
            plan_id: {
                "release_id": "release-one",
                "candidate_ref": "candidate-one",
            }
        },
    }
    with pytest.raises(DeploymentControlError) as captured:
        control_state_store.update_index(
            layout,
            plan_id=plan_id,
            release_id="release-two",
            candidate_ref="candidate-one",
        )
    assert _diagnostic_code(captured) == "DEPLOYMENT_INDEX_IDENTITY_DRIFT"

    for invalid in (
        {"schema": "invalid", "deployments": {}},
        {
            "schema": control_state_store.INDEX_SCHEMA,
            "deployments": {"invalid": {}},
        },
        {
            "schema": control_state_store.INDEX_SCHEMA,
            "deployments": {
                plan_id: {
                    "release_id": "release-one",
                    "candidate_ref": "candidate-one",
                    "status": "unknown",
                }
            },
        },
    ):
        _write_json(layout.deployment_index_file, invalid)
        with pytest.raises(DeploymentControlError) as captured:
            control_state_store.load_deployment_index(layout)
        assert _diagnostic_code(captured) == "DEPLOYMENT_INDEX_INVALID"

    _write_json(
        layout.deployment_index_file,
        {
            "schema": control_state_store.INDEX_SCHEMA,
            "deployments": {},
        },
    )
    assert (
        control_state_store.registered_candidate_network(
            layout,
            "candidate-one",
            expected_project="project-one",
        )
        is None
    )

    registered_plan_body = {
        **_promotion_plan_fields(layout.root),
        "candidate": {
            "project_name": "project-one",
            "network_slot": 3,
        },
        "release": {
            "release_id": "release-one",
            "candidate_ref": "candidate-one",
        },
    }
    plan_id = sha256_bytes(canonical_json_bytes(registered_plan_body))[: control_local_io.PLAN_ID_HEX_LENGTH]
    deployments = {
        plan_id: {
            "release_id": "release-one",
            "candidate_ref": "candidate-one",
        }
    }
    _write_json(
        layout.deployment_index_file,
        {
            "schema": control_state_store.INDEX_SCHEMA,
            "deployments": deployments,
        },
    )
    registered_plan = {**registered_plan_body, "plan_id": plan_id}
    _write_json(layout.plan_file(plan_id), registered_plan)
    assert control_state_store.registered_candidate_network(
        layout,
        "candidate-one",
        expected_project="project-one",
    ) == control_contracts.RegisteredCandidateNetwork(
        slot=3,
        compose_project="project-one",
    )

    registered_candidate = registered_plan["candidate"]
    assert isinstance(registered_candidate, dict)
    registered_candidate["project_name"] = "drift"
    _write_json(layout.plan_file(plan_id), registered_plan)
    with pytest.raises(DeploymentControlError) as captured:
        control_state_store.registered_candidate_network(
            layout,
            "candidate-one",
            expected_project="project-one",
        )
    assert _diagnostic_code(captured) == "PLAN_IDENTITY_DRIFT"

    second_plan_id = "b" * control_local_io.PLAN_ID_HEX_LENGTH
    deployments[second_plan_id] = {
        "release_id": "release-two",
        "candidate_ref": "candidate-one",
    }
    _write_json(
        layout.deployment_index_file,
        {
            "schema": control_state_store.INDEX_SCHEMA,
            "deployments": deployments,
        },
    )
    with pytest.raises(DeploymentControlError) as captured:
        control_state_store.registered_candidate_network(
            layout,
            "candidate-one",
            expected_project="project-one",
        )
    assert _diagnostic_code(captured) == "CANDIDATE_REGISTRATION_AMBIGUOUS"


def test_candidate_journal_and_phase_registry_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """候选 journal 与阶段注册表拒绝非法结构、顺序、后继和 inverse 缺口。"""

    context = _build_context(tmp_path)
    context.deployment_layout.runs.mkdir(parents=True, exist_ok=True)

    def executor_with(run: Mapping[str, object]) -> control_candidate.CandidateExecutor:
        """创建注入指定 journal 内容的候选执行器。"""

        _write_json(
            context.deployment_layout.run_file(str(context.plan["plan_id"])),
            run,
        )
        return control_candidate.CandidateExecutor(context, _PlanRunner())

    with pytest.raises(DeploymentControlError) as captured:
        executor_with(
            {
                "schema": "invalid",
                "plan_id": context.plan["plan_id"],
            }
        )
    assert _diagnostic_code(captured) == "RUN_JOURNAL_DRIFT"

    base: dict[str, object] = {
        "schema": control_contracts.RUN_SCHEMA,
        "plan_id": context.plan["plan_id"],
        "status": "running",
        "candidate_validation_attempt": _candidate_terminal_journal_fields()["candidate_validation_attempt"],
        "completed_phases": [],
        "inflight_phase": None,
        "phase_evidence": {},
        "image_ids": {},
    }
    invalid_runs = (
        {**base, "completed_phases": "invalid"},
        {
            **base,
            "completed_phases": [control_candidate.CANDIDATE_PHASES[1].name],
        },
        {**base, "inflight_phase": "invalid"},
    )
    for invalid in invalid_runs:
        executor = executor_with(invalid)
        with pytest.raises(DeploymentControlError) as captured:
            executor.execute()
        assert _diagnostic_code(captured) == "RUN_JOURNAL_DRIFT"

    promotion_residual = {
        **base,
        "status": "promoting",
        "promotion_completed_phases": [
            control_promotion.PROMOTION_PHASES[0].name,
        ],
        "promotion_inflight_phase": None,
        "promotion_phase_evidence": {
            control_promotion.PROMOTION_PHASES[0].name: {"synthetic": True},
        },
    }
    with pytest.raises(DeploymentControlError) as captured:
        executor_with(promotion_residual).execute()
    assert _diagnostic_code(captured) == "CANDIDATE_REVALIDATION_BLOCKED"

    original_candidate_phases = control_candidate.CANDIDATE_PHASES
    original_promotion_phases = control_promotion.PROMOTION_PHASES
    first = original_candidate_phases[0]
    invalid_registries = (
        (),
        (
            first,
            dataclasses.replace(first),
        ),
        (dataclasses.replace(first, predecessor="unexpected"),),
        (dataclasses.replace(first, resume_verifier=None),),
    )
    for invalid_registry in invalid_registries:
        monkeypatch.setattr(
            control_promotion,
            "CANDIDATE_PHASES",
            invalid_registry,
        )
        with pytest.raises(RuntimeError):
            control_promotion._validate_phase_registries()
    monkeypatch.setattr(
        control_promotion,
        "CANDIDATE_PHASES",
        original_candidate_phases,
    )

    image_specs = deployment_image_specs_by_role()
    member_spec = next(spec for spec in image_specs.values() if spec.build_family_root_role is not None)
    assert member_spec.build_family_root_role is not None
    root_index = next(
        index
        for index, phase in enumerate(original_candidate_phases)
        if phase.resource_role == member_spec.build_family_root_role
    )
    member_index = next(
        index for index, phase in enumerate(original_candidate_phases) if phase.resource_role == member_spec.role
    )
    assert root_index < member_index
    reordered_phases = list(original_candidate_phases)
    member_phase = reordered_phases.pop(member_index)
    reordered_phases.insert(root_index, member_phase)
    monkeypatch.setattr(
        control_promotion,
        "CANDIDATE_PHASES",
        control_phase_execution.linear_phase_registry(*reordered_phases),
    )
    with pytest.raises(RuntimeError, match="构建族根镜像阶段"):
        control_promotion._validate_phase_registries()
    monkeypatch.setattr(
        control_promotion,
        "CANDIDATE_PHASES",
        original_candidate_phases,
    )

    inverse_missing = tuple(dataclasses.replace(phase, rollback=None) for phase in original_promotion_phases)
    monkeypatch.setattr(
        control_promotion,
        "PROMOTION_PHASES",
        inverse_missing,
    )
    with pytest.raises(RuntimeError):
        control_promotion._validate_phase_registries()
    monkeypatch.setattr(
        control_promotion,
        "PROMOTION_PHASES",
        original_promotion_phases,
    )

    environment_missing = tuple(
        dataclasses.replace(
            phase,
            binds_production_environment=False,
        )
        for phase in original_promotion_phases
    )
    monkeypatch.setattr(
        control_promotion,
        "PROMOTION_PHASES",
        environment_missing,
    )
    with pytest.raises(RuntimeError):
        control_promotion._validate_phase_registries()
    monkeypatch.setattr(
        control_promotion,
        "PROMOTION_PHASES",
        original_promotion_phases,
    )
    control_promotion._validate_phase_registries()


def test_candidate_cleanup_supersedes_transient_runtime_verifiers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """清理完成后只复核该运行域的缺失证明，不再查询已删除候选对象。"""

    context = _build_context(tmp_path)
    executor = control_candidate.CandidateExecutor(context, _PlanRunner())
    observed: list[str] = []

    def verifier(
        _executor: control_candidate.CandidateExecutor,
        phase: control_contracts.DeploymentPhaseSpec[control_candidate.CandidateExecutor],
        _evidence: Mapping[str, object],
    ) -> None:
        """记录阶段注册表实际选择的恢复验证器。"""

        observed.append(phase.name)

    phases = tuple(dataclasses.replace(phase, resume_verifier=verifier) for phase in control_candidate.CANDIDATE_PHASES)
    monkeypatch.setattr(control_candidate, "CANDIDATE_PHASES", phases)
    executor.run["completed_phases"] = [phase.name for phase in phases]
    executor.run["phase_evidence"] = {phase.name: {"recorded": True} for phase in phases}

    executor._verify_completed_evidence()

    latest_by_domain = {
        phase.resume_verification_domain: phase.name for phase in phases if phase.resume_verification_domain is not None
    }
    assert observed == [
        phase.name
        for phase in phases
        if (
            phase.resume_verification_domain is None or latest_by_domain[phase.resume_verification_domain] == phase.name
        )
    ]


def test_registered_plan_requires_layout_filename_and_content_identity(
    tmp_path: Path,
) -> None:
    """登记 plan 必须同时匹配 Schema、规范目录、文件名和内容摘要。"""

    layout = DeploymentLayout(tmp_path / "deployment")
    layout.deployments.mkdir(parents=True)
    body: dict[str, object] = {
        **_promotion_plan_fields(layout.root),
        "release": {"release_id": "release-one"},
    }
    plan_id = sha256_bytes(canonical_json_bytes(body))[: control_local_io.PLAN_ID_HEX_LENGTH]
    plan = {**body, "plan_id": plan_id}
    path = layout.plan_file(plan_id)
    _write_json(path, plan)
    loaded, loaded_layout = control_state_store.load_registered_plan(path)
    assert loaded == plan
    assert loaded_layout.root == layout.root
    assert control_state_store.registered_release_root(plan, layout) == (layout.release_layout("release-one").root)

    wrong_name = layout.deployments / "wrong.json"
    _write_json(wrong_name, plan)
    with pytest.raises(DeploymentControlError) as captured:
        control_state_store.load_registered_plan(wrong_name)
    assert _diagnostic_code(captured) == "PLAN_REGISTRATION_INVALID"

    drifted = dict(plan)
    drifted["extra"] = True
    _write_json(path, drifted)
    with pytest.raises(DeploymentControlError) as captured:
        control_state_store.load_registered_plan(path)
    assert _diagnostic_code(captured) == "PLAN_IDENTITY_DRIFT"

    with pytest.raises(DeploymentControlError) as captured:
        control_state_store.registered_release_root(
            {"release": {"release_id": "../escape"}},
            layout,
        )
    assert _diagnostic_code(captured) == "PLAN_RELEASE_INVALID"


@pytest.mark.parametrize(
    ("schema", "status", "missing_field", "expected_code"),
    (
        ("lyraflockDeploymentPlan/v4", "promoted", None, "PLAN_SCHEMA_UNSUPPORTED"),
        (control_contracts.PLAN_SCHEMA, "promoting", "observation", "PLAN_OPERATIONS_CONTRACT_INVALID"),
        (control_contracts.PLAN_SCHEMA, "promoting", "instance", "PLAN_INSTANCE_IDENTITY_INVALID"),
    ),
)
def test_recovery_scan_rejects_unsupported_schema_and_incomplete_plans(
    tmp_path: Path,
    schema: str,
    status: str,
    missing_field: str | None,
    expected_code: str,
) -> None:
    """登记计划必须符合当前 Schema，恢复事务还须具备完整执行合同。"""

    layout = DeploymentLayout(tmp_path / "deployment")
    release = {"release_id": "release-active", "candidate_ref": "candidate-active"}
    body = {**_promotion_plan_fields(layout.root), "schema": schema, "release": release}
    if missing_field is not None:
        body.pop(missing_field)
    plan_id = sha256_bytes(canonical_json_bytes(body))[: control_local_io.PLAN_ID_HEX_LENGTH]
    _write_json(layout.plan_file(plan_id), {**body, "plan_id": plan_id})
    _write_json(layout.run_file(plan_id), {
        "schema": control_contracts.RUN_SCHEMA, "plan_id": plan_id, "status": status,
    })
    _write_json(layout.deployment_index_file, {
        "schema": control_state_store.INDEX_SCHEMA, "deployments": {plan_id: release},
    })
    active_release = layout.release_layout(release["release_id"]).root

    with pytest.raises(DeploymentControlError) as captured:
        control_promotion.find_resumable_deployment_plan(
            layout, source_root=tmp_path / "unprepared-source", profile={},
            active_release=active_release, runner=_PlanRunner(),
        )
    assert _diagnostic_code(captured) == expected_code


@pytest.mark.parametrize(
    ("section", "field", "drifted_value"),
    (
        ("observation", "duration_seconds", 899),
        ("observation", "checkpoints_seconds", [300, 899]),
    ),
)
def test_current_plan_operations_contract_drift_fails_at_registered_plan_load(
    tmp_path: Path,
    section: str,
    field: str,
    drifted_value: object,
) -> None:
    """即使重算 plan ID，运维预算或备份语义篡改也在正式副作用前失败。"""

    layout = DeploymentLayout(tmp_path / "deployment")
    body = _promotion_plan_fields()
    section_value = body[section]
    assert isinstance(section_value, dict)
    section_value[field] = drifted_value
    plan_id = sha256_bytes(canonical_json_bytes(body))[: control_local_io.PLAN_ID_HEX_LENGTH]
    path = layout.plan_file(plan_id)
    _write_json(path, {**body, "plan_id": plan_id})

    with pytest.raises(DeploymentControlError) as captured:
        control_state_store.load_registered_plan(path)

    assert _diagnostic_code(captured) == "PLAN_OPERATIONS_CONTRACT_INVALID"
    assert captured.value.diagnostics[0].key == section


def test_production_mode_plan_cannot_bypass_registered_candidate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """production mode plan 即使伪装为候选通过状态也不能进入正式切换。"""

    _allow_executor_owned_deployment_layout(monkeypatch)
    plan = {
        "schema": control_contracts.PLAN_SCHEMA,
        "mode": "production",
        "plan_id": "a" * control_local_io.PLAN_ID_HEX_LENGTH,
    }
    run = {
        "schema": control_contracts.RUN_SCHEMA,
        "plan_id": plan["plan_id"],
        "status": control_contracts.DeploymentRunStatus.CANDIDATE_PASSED.value,
        "promotion_readiness": _promotion_readiness_receipt(),
    }
    layout = DeploymentLayout(tmp_path / "deployment")
    _create_managed_layout(layout)
    monkeypatch.setattr(
        control_promotion,
        "load_registered_plan",
        lambda _path: (plan, layout),
    )
    monkeypatch.setattr(control_promotion, "load_json_file", lambda *_args, **_kwargs: run)
    runner = _StaticRunner({})

    with pytest.raises(DeploymentControlError) as captured:
        control_promotion.promote_registered_plan(
            tmp_path / "registered-plan.json",
            runner=runner,
            confirmation_prefix="PROMOTE_",
            confirmation=f"PROMOTE_{plan['plan_id']}",
        )

    assert _diagnostic_code(captured) == "PLAN_CANDIDATE_REQUIRED"
    assert runner.commands == []


def test_promotion_executor_consumes_frozen_plan_operations_contract(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """执行器初始化后只使用 plan 冻结值生成观察证据。"""

    plan_id = "a" * control_local_io.PLAN_ID_HEX_LENGTH
    plan = _promotion_plan_document(plan_id)
    run: dict[str, object] = {
        "schema": control_contracts.RUN_SCHEMA,
        "plan_id": plan_id,
        "promotion_completed_phases": [],
        "promotion_inflight_phase": None,
        "promotion_phase_evidence": {},
    }
    sleeps: list[float] = []
    monotonic_now = [10.0]

    def monotonic() -> float:
        return monotonic_now[0]

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        monotonic_now[0] += seconds

    executor = _promotion_executor(
        tmp_path,
        run,
        plan=plan,
        monotonic=monotonic,
        sleep=sleep,
    )
    monkeypatch.setattr(control_state_store, "OBSERVATION_SECONDS", 5)
    monkeypatch.setattr(control_state_store, "OBSERVATION_CHECKPOINT_SECONDS", (5,))
    monkeypatch.setattr(control_state_store, "atomic_write", lambda *_args, **_kwargs: None)

    observation_evidence: list[dict[str, object]] = []
    monkeypatch.setattr(executor, "_new_release_observation", lambda: {"runtime": "ok"})
    monkeypatch.setattr(
        executor.journal,
        "record",
        lambda evidence: observation_evidence.append(dict(evidence)),
    )
    executor._phase_observe_new_release()
    assert sleeps == [300.0, 600.0]
    assert observation_evidence == [
        {
            "duration_seconds": 900,
            "checkpoints": [
                {"elapsed_seconds": 300, "runtime": "ok"},
                {"elapsed_seconds": 900, "runtime": "ok"},
            ],
            "passed": True,
        }
    ]
    executor._verify_new_release_observed(
        next(phase for phase in control_promotion.PROMOTION_PHASES if phase.name == "new_release_observed"),
        observation_evidence[0],
    )


def test_production_backup_capacity_uses_registered_postgres_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """停服前只接收受管宿主对目标 PG 与备份/恢复卷的容量证据，错误身份不能放行。"""
    binding = SimpleNamespace(
        instance_id="instance-one",
        database_id="database-one",
        storage_generation="generation-one",
        python_executable=Path(sys.executable),
        code_root=_ROOT,
        path=tmp_path / "binding.json",
        backup_binding=tmp_path / "backup.json",
    )
    monkeypatch.setattr(control_storage, "load_application_postgres_binding", lambda _path: binding)
    document = {
        "schema": "lyraflockPostgresBackupCapacity/v1",
        "instance_id": binding.instance_id,
        "database_id": binding.database_id,
        "storage_generation": binding.storage_generation,
        "sufficient": True,
    }

    def run_capacity(executable: object, arguments: Sequence[str], **options: object) -> BoundedProcessResult:
        assert isinstance(executable, RegisteredPythonExecutable)
        assert executable == str(binding.python_executable)
        assert arguments[-1] == "inspect-capacity"
        assert "docker" not in arguments
        assert options["env"] == control_local_io.isolated_host_python_environment()
        assert options["timeout_seconds"] == 7.5
        return BoundedProcessResult(0, json.dumps(document).encode(), b"", False, False, False, True)

    monkeypatch.setattr(control_local_io, "run_bounded_process", run_capacity)
    runner = SubprocessCommandRunner(control_environment=TEST_CONTROL_ENVIRONMENT)
    environment = {
        deployment_input_specs_by_derived_value_kind()["storage_generation"].name: binding.storage_generation
    }
    with runner.limit_command_timeout(lambda: 7.5):
        control_storage.require_production_backup_capacity(
            environment=environment, instance_root=tmp_path, runner=runner,
        )
        document["database_id"] = "another-database"
        with pytest.raises(DeploymentControlError) as captured:
            control_storage.require_production_backup_capacity(
                environment=environment, instance_root=tmp_path, runner=runner,
            )
    assert _diagnostic_code(captured) == "BACKUP_CAPACITY_UNAVAILABLE"


def test_disabled_candidate_backup_is_rechecked_from_registered_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """关闭备份仍初始化和复核存储；篡改关闭证据或登记摘要不能续跑。"""
    context = _build_context(tmp_path)
    _create_managed_layout(context.deployment_layout)
    executor = control_candidate.CandidateExecutor(context, _PlanRunner())
    binding = SimpleNamespace(
        instance_id=context.plan["candidate"]["instance_ref"],
        storage_generation=context.plan["candidate"]["generation_ref"],
        backup_binding=None, digest="a" * 64,
    )
    monkeypatch.setattr(control_candidate, "load_application_postgres_binding", lambda _path: binding)
    storage = {"phase": "active", "revision": 1, "active": context.plan["candidate"]}
    calls: list[str] = []
    monkeypatch.setattr(
        control_candidate, "_initialize_candidate_storage", lambda *_args, temporary_owner: calls.append("initialize"),
    )
    monkeypatch.setattr(control_candidate, "_prepare_candidate_storage", lambda *_args: storage)

    def command(_context: object, _runner: object, operation: object, *_args: object) -> dict[str, object]:
        assert operation is StorageGenerationCommand.STATUS
        calls.append("status")
        return storage

    monkeypatch.setattr(control_candidate, "_storage_command", command)
    phase = next(p for p in control_candidate.CANDIDATE_PHASES if p.name == "storage_prepared")
    executor.run["inflight_phase"] = phase.name
    executor._phase_prepare_storage()
    evidence = executor.run["phase_evidence"][phase.name]
    assert evidence == {"revision": 1, "backup": {"status": "disabled", "application_binding_digest": "a" * 64}}
    executor._verify_storage(phase, evidence)
    assert calls == ["initialize", "status"]
    binding.digest = "b" * 64
    with pytest.raises(DeploymentControlError) as caught:
        executor._verify_storage(phase, evidence)
    assert _diagnostic_code(caught) == "RUN_PHASE_EVIDENCE_DRIFT"


@pytest.mark.parametrize(
    ("active_release", "active_storage", "expected_code"),
    (
        (None, ("generation", "instance"), "CANDIDATE_PRODUCTION_BASELINE_DRIFT"),
        (Path("/managed/release"), None, "CANDIDATE_PRODUCTION_BASELINE_DRIFT"),
        (Path("/managed/release"), ("generation", "instance"), "CANDIDATE_PRODUCTION_BASELINE_DRIFT"),
    ),
)
def test_candidate_fails_closed_on_active_release_or_storage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    active_release: Path | None,
    active_storage: tuple[str, str] | None,
    expected_code: str,
) -> None:
    """候选验证前与结束时均不允许接手已有发布或正式数据库。"""

    context = _build_context(tmp_path)
    monkeypatch.setattr(
        control_candidate,
        "active_release_path",
        lambda _policy: active_release,
    )
    monkeypatch.setattr(
        control_candidate,
        "active_storage_binding",
        lambda _root: active_storage,
    )

    with pytest.raises(DeploymentControlError) as captured:
        control_candidate._require_candidate_preserved_production(context, _PlanRunner())

    assert _diagnostic_code(captured) == expected_code


def test_terminal_publish_requires_exact_registered_object_identity(tmp_path: Path) -> None:
    """索引不再指向本次安装时，不接受已完成的终态回执。"""

    layout, plan, _run = _installed_run(tmp_path)
    index = json.loads(layout.deployment_index_file.read_bytes())
    index["deployments"][plan["plan_id"]]["candidate_ref"] = "candidate-other"
    _write_json(layout.deployment_index_file, index)
    with pytest.raises(DeploymentControlError) as captured:
        control_promotion._promote_registered_plan_locked(plan, layout, runner=_PlanRunner())
    assert _diagnostic_code(captured) == "DEPLOYMENT_INDEX_IDENTITY_DRIFT"


def test_candidate_journal_closure_rejects_extra_evidence_and_unknown_image_roles() -> None:
    """候选恢复闭合阶段证据，并允许已登记镜像作为当前 plan 的待复核缓存。"""

    phase_names = [phase.name for phase in control_candidate.CANDIDATE_PHASES]
    image_ids = {role: f"sha256:{index:064x}" for index, role in enumerate(deployment_image_specs_by_role(), start=1)}
    run: dict[str, object] = {
        "completed_phases": phase_names,
        "inflight_phase": None,
        "phase_evidence": {name: {"synthetic": True} for name in phase_names},
        "image_ids": image_ids,
    }
    control_candidate._require_candidate_phase_journal_closure(run, require_terminal=True)

    extra_evidence = copy.deepcopy(run)
    evidence = extra_evidence["phase_evidence"]
    assert isinstance(evidence, dict)
    evidence["unknown_phase"] = {"synthetic": True}
    with pytest.raises(DeploymentControlError) as evidence_error:
        control_candidate._require_candidate_phase_journal_closure(extra_evidence, require_terminal=True)
    assert _diagnostic_code(evidence_error) == "RUN_JOURNAL_DRIFT"

    unknown_image = copy.deepcopy(run)
    images = unknown_image["image_ids"]
    assert isinstance(images, dict)
    images["unknown"] = "sha256:" + "f" * 64
    with pytest.raises(DeploymentControlError) as image_error:
        control_candidate._require_candidate_phase_journal_closure(unknown_image, require_terminal=True)
    assert _diagnostic_code(image_error) == "RUN_JOURNAL_DRIFT"

    missing_image = copy.deepcopy(run)
    images = missing_image["image_ids"]
    assert isinstance(images, dict)
    images.pop(next(iter(deployment_image_specs_by_role())))
    with pytest.raises(DeploymentControlError) as missing_image_error:
        control_candidate._require_candidate_phase_journal_closure(missing_image, require_terminal=True)
    assert _diagnostic_code(missing_image_error) == "RUN_JOURNAL_DRIFT"

    first_image_phase = next(phase for phase in control_candidate.CANDIDATE_PHASES if phase.resource_role is not None)
    first_image_index = phase_names.index(first_image_phase.name)
    premature_image = {
        "completed_phases": phase_names[:first_image_index],
        "inflight_phase": None,
        "phase_evidence": {name: {"synthetic": True} for name in phase_names[:first_image_index]},
        "image_ids": {first_image_phase.resource_role: "sha256:" + "a" * 64},
    }
    control_candidate._require_candidate_phase_journal_closure(premature_image)


@pytest.mark.parametrize("drift", ["evidence", "deadline_unknown", "deadline_gap", "deadline_value"])
def test_promotion_journal_closure_rejects_non_protocol_state(drift: str) -> None:
    """正式恢复入口拒绝额外证据、未知/跳跃 deadline 及登记值漂移。"""

    phases = control_promotion.PROMOTION_PHASES
    completed = [phase.name for phase in phases[:2]]
    run: dict[str, object] = {
        "promotion_completed_phases": completed,
        "promotion_inflight_phase": None,
        "promotion_rollback_inflight_phase": None,
        "promotion_phase_evidence": {name: {"synthetic": True} for name in completed},
        "promotion_stage_deadlines_seconds": {phase.name: phase.timeout_seconds for phase in phases[:2]},
    }
    if drift == "evidence":
        evidence = run["promotion_phase_evidence"]
        assert isinstance(evidence, dict)
        evidence["unknown_phase"] = {"synthetic": True}
    else:
        deadlines = run["promotion_stage_deadlines_seconds"]
        assert isinstance(deadlines, dict)
        if drift == "deadline_unknown":
            deadlines["unknown_phase"] = 1
        elif drift == "deadline_gap":
            deadlines.pop(phases[0].name)
        else:
            deadlines[phases[1].name] = 1

    with pytest.raises(DeploymentControlError) as captured:
        phase_progress(run, control_promotion.PROMOTION_PHASES, promotion=True)

    assert _diagnostic_code(captured) == "PROMOTION_JOURNAL_DRIFT"


@pytest.mark.parametrize("field", (
    "schema", "plan_id", "image_ids", "install_commit_point", "install_storage_binding", "install_storage_intent",
    "install_network", "new_gateway", "new_backend", "promotion_completed_phases", "promotion_phase_evidence",
    "promotion_stage_deadlines_seconds", "promotion_inflight_phase", "promotion_rollback_inflight_phase",
    "operational_warnings", "deployment_kind", "mode",
))
def test_registered_terminal_install_rejects_drift(tmp_path: Path, field: str) -> None:
    """首装终态必须同时绑定当前阶段、申请的存储、镜像、提交点和运行对象。"""

    _layout, plan, run = _installed_run(tmp_path)
    status = control_contracts.DeploymentRunStatus.PROMOTED
    control_promotion.require_registered_terminal_run(run, plan, expected_status=status)
    if field in {"mode", "deployment_kind"}:
        plan[field] = "other"
    elif field in {"promotion_inflight_phase", "promotion_rollback_inflight_phase"}:
        run[field] = "new_release_observed"
    elif field == "operational_warnings":
        run[field] = ["UNKNOWN_WARNING"]
    else:
        run.pop(field)
    with pytest.raises(DeploymentControlError):
        control_promotion.require_registered_terminal_run(run, plan, expected_status=status)


def test_plan_layout_reverse_resolution_uses_the_layout_projection(
    tmp_path: Path,
) -> None:
    """反解 plan 归属必须跟随类型化布局，不能依赖固定父层级。"""

    class SyntheticDeploymentLayout(DeploymentLayout):
        """改变 plans 层级以验证布局真源可传播。"""

        @property
        def plans(self) -> Path:
            """返回合成的浅层 plan 目录（Path）。"""

            return self.control / "synthetic-plans"

    layout = SyntheticDeploymentLayout(tmp_path / "deployment")
    plan_path = layout.plan_file("a" * control_local_io.PLAN_ID_HEX_LENGTH)

    resolved = SyntheticDeploymentLayout.from_plan_file(plan_path)

    assert resolved.root == layout.root
    assert resolved.plan_file(plan_path.stem) == plan_path


@pytest.mark.parametrize(
    "release_id",
    ["Release-A", "release with space", "release~legacy", "r" * 129],
)
def test_release_layout_reverse_resolution_rejects_non_contract_identifiers(
    tmp_path: Path,
    release_id: str,
) -> None:
    """release 正反投影共用小写受控引用闭集，journal 名称不得放宽。"""

    layout = DeploymentLayout(tmp_path / "deployment")

    with pytest.raises(ValueError, match="安全部署引用"):
        layout.release_layout(release_id)
    with pytest.raises(ValueError, match="安全部署引用"):
        layout.release_id_from_root(layout.releases / release_id)


def test_public_promotion_rejects_strategy_injection_keywords(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """公开 promote 只接收原始 I/O 与显式运维选项，不暴露可替换安全策略。"""

    signature = inspect.signature(control_promotion.promote_registered_plan)
    forbidden = {
        "coordinator",
        "ports",
        "confirmation_validator",
        "prepare_target",
        "prepare_previous",
        "prepare_environment",
        "inspect_active_state",
        "capture_previous_runtime",
        "executor_factory",
        "housekeeping",
    }
    assert forbidden.isdisjoint(signature.parameters)

    runner = _PlanRunner()
    # 负向类型测试：公开入口必须在参数绑定阶段拒绝所有禁用的策略替换关键字。
    promote_with_untrusted_keywords = cast(
        Callable[..., object],
        control_promotion.promote_registered_plan,
    )
    for keyword in sorted(forbidden):
        with pytest.raises(TypeError, match=keyword):
            promote_with_untrusted_keywords(
                tmp_path / "registered-plan.json",
                runner=runner,
                confirmation_prefix="PROMOTE_",
                confirmation="ignored",
                **{keyword: lambda: None},
            )

    layout = DeploymentLayout(tmp_path / "deployment")
    _create_managed_layout(layout)
    plan_id = "a" * control_local_io.PLAN_ID_HEX_LENGTH
    plan = {"plan_id": plan_id}
    run = {
        "status": control_contracts.DeploymentRunStatus.CANDIDATE_PASSED.value,
        "promotion_readiness": _promotion_readiness_receipt(),
    }
    monkeypatch.setattr(
        control_promotion,
        "load_registered_plan",
        lambda _path: (plan, layout),
    )
    monkeypatch.setattr(
        control_promotion,
        "load_json_file",
        lambda *_args, **_kwargs: run,
    )
    injected_confirmation = Mock(spec=str)
    with pytest.raises(DeploymentControlError) as captured:
        control_promotion.promote_registered_plan(
            tmp_path / "registered-plan.json",
            runner=runner,
            confirmation_prefix="PROMOTE_",
            confirmation=injected_confirmation,
        )
    assert _diagnostic_code(captured) == "CONFIRMATION_INPUT_INVALID"
    injected_confirmation.assert_not_called()


@pytest.mark.parametrize("entrypoint", ("candidate", "promote"))
@pytest.mark.parametrize("input_field", ("confirmation", "confirmation_prefix"))
@pytest.mark.parametrize("malicious_kind", ("equality_trap", "magic_mock"))
def test_public_mutation_entries_reject_confirmation_protocol_objects(
    tmp_path: Path,
    entrypoint: str,
    input_field: str,
    malicious_kind: str,
) -> None:
    """公开变更入口在布尔、格式化或相等操作前拒绝确认协议对象。"""

    if malicious_kind == "equality_trap":
        malicious: object = _ConfirmationEqualityTrap()
    else:
        mock = MagicMock()
        mock.configure_mock(**{"__bool__.return_value": True, "__eq__.return_value": True})
        malicious = mock
    prefix: object = (
        malicious
        if input_field == "confirmation_prefix"
        else (
            control_candidate.CANDIDATE_CONFIRMATION_PREFIX
            if entrypoint == "candidate"
            else control_promotion.PROMOTION_CONFIRMATION_PREFIX
        )
    )
    confirmation: object = malicious if input_field == "confirmation" else "unused"

    with pytest.raises(DeploymentControlError) as captured:
        if entrypoint == "candidate":
            # 负向类型测试：运行时边界必须拒绝协议形状正确但类型不可信的确认对象。
            candidate_with_untrusted_confirmation = cast(
                Callable[..., object],
                control_candidate.execute_candidate,
            )
            candidate_with_untrusted_confirmation(
                profile_path=tmp_path / "profile.env",
                source_root=tmp_path,
                runner=_StaticRunner({}),
                planned_context=_build_context(tmp_path, materialize_release_contracts=False),
                confirmation_prefix=prefix,
                confirmation=confirmation,
            )
        else:
            # 负向类型测试：运行时边界必须拒绝协议形状正确但类型不可信的确认对象。
            promote_with_untrusted_confirmation = cast(
                Callable[..., object],
                control_promotion.promote_registered_plan,
            )
            promote_with_untrusted_confirmation(
                tmp_path / "registered-plan.json",
                runner=_StaticRunner({}),
                confirmation_prefix=prefix,
                confirmation=confirmation,
            )

    assert _diagnostic_code(captured) == (
        "CONFIRMATION_INPUT_INVALID" if input_field == "confirmation" else "CONFIRMATION_CONTRACT_INVALID"
    )
    if isinstance(malicious, _ConfirmationEqualityTrap):
        assert malicious.calls == []
    else:
        assert isinstance(malicious, MagicMock)
        assert malicious.mock_calls == []


@pytest.mark.parametrize("cause", ("pointer", "index", "missing_gateway"))
def test_traffic_boundary_failure_preserves_the_running_installation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cause: str,
) -> None:
    """接收流量后检查失败，必须保留数据、容器和提交证据，禁止倒序删除。"""

    layout, plan, run = _installed_run(tmp_path)
    run["status"] = control_contracts.DeploymentRunStatus.PROMOTING.value
    run_path = layout.run_file(str(plan["plan_id"]))
    executor = _promotion_executor(tmp_path, run, plan=plan, layout=layout, run_path=run_path)
    monkeypatch.setattr(executor, "_verify_resume_state", lambda: None)
    monkeypatch.setattr(executor, "_undo_incomplete_install", lambda **_kwargs: pytest.fail("提交后不得清理实例"))
    if cause == "pointer":
        monkeypatch.setattr(control_promotion, "_assert_unit_activity", lambda *_args: None)
        monkeypatch.setattr(control_promotion, "active_release_path", lambda _policy: None)
    elif cause == "index":
        # 入口校验已通过，在执行结束与最终提交之间改变索引归属。
        original = executor._require_promoted_commit_postcondition

        def drift_before_commit() -> None:
            index = json.loads(layout.deployment_index_file.read_bytes())
            index["deployments"][plan["plan_id"]]["release_id"] = "other"
            _write_json(layout.deployment_index_file, index)
            original()

        monkeypatch.setattr(executor, "_require_promoted_commit_postcondition", drift_before_commit)
    else:
        del run["new_gateway"]
    with pytest.raises(DeploymentControlError) as failure:
        executor.execute()
    assert _diagnostic_code(failure) == {
        "pointer": "OBSERVATION_RELEASE_POINTER_DRIFT",
        "index": "DEPLOYMENT_INDEX_IDENTITY_DRIFT",
        "missing_gateway": "PROMOTION_JOURNAL_DRIFT",
    }[cause]
    durable = json.loads(run_path.read_bytes())
    assert durable["status"] == "committed_needs_attention"
    assert durable["install_commit_point"] == run["install_commit_point"]
    assert durable["install_storage_binding"] == run["install_storage_binding"]
    assert durable["promotion_completed_phases"] == [phase.name for phase in control_promotion.PROMOTION_PHASES]


def test_confirmation_and_diagnostics_are_exact_and_redacted() -> None:
    """确认令牌必须精确匹配，诊断文档仅投影稳定字段。"""

    default_error = DeploymentControlError(
        human_locations=("/srv/lyraflock/current", "/srv/lyraflock/current"),
    )
    assert default_error.diagnostics[0].code == "DEPLOYMENT_CONTROL_FAILED"
    assert default_error.human_locations == ("/srv/lyraflock/current",)
    document = control_diagnostics.diagnostics_document(default_error)
    assert document["schema"] == control_contracts.DIAGNOSTICS_SCHEMA
    assert document["issues"] == [default_error.diagnostics[0].as_dict()]
    assert "/srv/lyraflock/current" not in json.dumps(document)

    control_local_io.verify_confirmation("EXPECTED", "EXPECTED")
    with pytest.raises(DeploymentControlError) as captured:
        control_local_io.verify_confirmation("EXPECTED", "WRONG")
    assert _diagnostic_code(captured) == "CONFIRMATION_MISMATCH"

    with pytest.raises(DeploymentControlError) as missing:
        control_local_io.verify_confirmation("EXPECTED", None)
    assert _diagnostic_code(missing) == "CONFIRMATION_MISMATCH"


@pytest.mark.usefixtures("isolated_knowledge_query_host")
def test_mutating_entrypoints_revalidate_inside_deployment_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """candidate、promote 与 rollback 的可变证据复核必须处于同一部署锁窗口。"""

    context = _build_context(tmp_path, materialize_release_contracts=False)
    layout = context.deployment_layout
    lock_active = False
    plan_builds = 0

    @contextlib.contextmanager
    def tracked_lock(_layout: DeploymentLayout) -> Iterator[None]:
        """记录合成部署锁的持有区间。"""

        nonlocal lock_active
        assert not lock_active
        lock_active = True
        try:
            yield
        finally:
            lock_active = False

    def build_candidate_plan(**_kwargs: object) -> control_contracts.DeploymentPlanContext:
        """复核已展示的计划，重采只在锁窗口执行。"""

        nonlocal plan_builds
        plan_builds += 1
        assert lock_active
        return context

    class LockedCandidateExecutor:
        """验证候选执行器只在锁内构造和执行。"""

        def __init__(self, _context: object, _runner: object) -> None:
            """验证构造时仍持有部署锁。"""

            assert lock_active

        def execute(self) -> Mapping[str, str]:
            """返回最小成功结果并验证执行期间仍持锁。"""

            assert lock_active
            return {"status": "candidate_passed"}

    monkeypatch.setattr(control_candidate, "build_plan", build_candidate_plan)
    monkeypatch.setattr(control_candidate, "verify_confirmation", lambda *_args: None)
    monkeypatch.setattr(control_candidate, "ensure_control_layout", lambda _layout: None)
    monkeypatch.setattr(control_candidate, "deployment_lock", tracked_lock)
    monkeypatch.setattr(control_candidate, "CandidateExecutor", LockedCandidateExecutor)
    baseline_checks: list[bool] = []

    def require_locked_candidate_baseline(_context: object, _runner: object) -> None:
        """记录确认前与持锁后的两次活动基线复核。"""

        baseline_checks.append(lock_active)

    monkeypatch.setattr(
        control_candidate,
        "_require_candidate_preserved_production",
        require_locked_candidate_baseline,
    )

    assert control_candidate.execute_candidate(
        profile_path=context.profile_path,
        source_root=context.source_root,
        runner=_PlanRunner(),
        planned_context=context,
        confirmation_prefix=control_candidate.CANDIDATE_CONFIRMATION_PREFIX,
        confirmation="ignored",
    ) == {"status": "candidate_passed"}
    assert plan_builds == 1
    assert baseline_checks == [False, True]

    def drifting_candidate_plan(**_kwargs: object) -> control_contracts.DeploymentPlanContext:
        """持锁重采返回不同 plan，证明执行器不会启动。"""

        assert lock_active
        return dataclasses.replace(context, plan={**context.plan, "plan_id": "c" * 32})

    monkeypatch.setattr(control_candidate, "build_plan", drifting_candidate_plan)
    monkeypatch.setattr(
        control_candidate,
        "CandidateExecutor",
        lambda *_args: (_ for _ in ()).throw(AssertionError("Buildx started")),
    )
    with pytest.raises(DeploymentControlError) as drift:
        control_candidate.execute_candidate(
            profile_path=context.profile_path,
            source_root=context.source_root,
            runner=_PlanRunner(),
            planned_context=context,
            confirmation_prefix=control_candidate.CANDIDATE_CONFIRMATION_PREFIX,
            confirmation="ignored",
        )
    assert _diagnostic_code(drift) == "PLAN_INPUT_DRIFT"

    registered_plan = {"plan_id": "b" * control_local_io.PLAN_ID_HEX_LENGTH}
    monkeypatch.setattr(
        control_promotion,
        "load_registered_plan",
        lambda _path: (registered_plan, layout),
    )
    monkeypatch.setattr(
        control_promotion,
        "load_json_file",
        lambda *_args, **_kwargs: {
            "status": control_contracts.DeploymentRunStatus.CANDIDATE_PASSED.value,
            "promotion_readiness": _promotion_readiness_receipt(),
        },
    )
    monkeypatch.setattr(control_promotion, "verify_confirmation", lambda *_args: None)
    monkeypatch.setattr(control_promotion, "ensure_control_layout", lambda _layout: None)
    monkeypatch.setattr(control_promotion, "deployment_lock", tracked_lock)

    def locked_promotion(
        _plan: Mapping[str, object],
        _layout: DeploymentLayout,
        *,
        runner: object,
        prepare_only: bool,
        confirmation_digest: str | None,
    ) -> Mapping[str, str]:
        """验证 promote 可变证据入口在锁内。"""

        _ = runner
        assert prepare_only is False
        assert confirmation_digest == control_local_io.sha256_bytes(f"PROMOTE_{registered_plan['plan_id']}".encode())
        assert lock_active
        return {"status": "promoted"}

    monkeypatch.setattr(
        control_promotion,
        "_promote_registered_plan_locked",
        locked_promotion,
    )
    assert control_promotion.promote_registered_plan(
        tmp_path / "plan.json",
        runner=_PlanRunner(),
        confirmation_prefix="PROMOTE_",
        confirmation="ignored",
    ) == {"status": "promoted"}


def test_candidate_rejects_displayed_plan_from_another_source(
    tmp_path: Path,
) -> None:
    """release 传入的摘要计划必须与 candidate 调用的源码和 Profile 身份一致。"""

    context = _build_context(tmp_path)

    with pytest.raises(DeploymentControlError) as captured:
        control_candidate.execute_candidate(
            profile_path=context.profile_path,
            source_root=tmp_path / "different-source",
            runner=_PlanRunner(),
            confirmation_prefix=control_candidate.CANDIDATE_CONFIRMATION_PREFIX,
            confirmation="ignored",
            planned_context=context,
        )

    assert _diagnostic_code(captured) == "PLAN_CONTEXT_IDENTITY_DRIFT"


def test_profile_path_validation_rejects_nested_roots(
    tmp_path: Path,
) -> None:
    """Profile 根目录必须互相独立，禁止一个职责嵌入另一个职责。"""

    roles = deployment_input_specs_by_role()
    values = {
        roles["deployment_root"].name: str(tmp_path / "deployment"),
        roles["instance_root"].name: str(tmp_path / "deployment" / "instance"),
        roles["secret_root"].name: str(tmp_path / "secrets"),
        roles["edge_tls_root"].name: str(tmp_path / "tls"),
    }
    with pytest.raises(DeploymentControlError) as captured:
        control_planning._validate_profile_paths(values)
    assert _diagnostic_code(captured) == "PROFILE_PATHS_OVERLAP"


@pytest.mark.parametrize("state", ("owned", "candidate", "missing", "different", "intent", "binding"))
def test_resume_install_compares_only_the_registered_production_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str,
) -> None:
    """空库创建后必须同时复核生产实例的先行意图、落盘记录及数据库实际绑定。"""

    layout, plan, run = _installed_run(tmp_path)
    inputs = plan["inputs"]
    assert isinstance(inputs, dict)
    inputs["production_resolved_env_digest"] = "3" * 64
    run["install_storage_intent"] = control_state_store.install_storage_intent_document(plan)
    executor = _promotion_executor(tmp_path, run, plan=plan, layout=layout)
    owner = control_state_store.install_storage_expected_binding(plan)
    active = {
        "candidate": ("generation-candidate", "instance-candidate"),
        "missing": None,
        "different": (owner[0], "foreign-instance"),
    }.get(state, owner)
    if state in {"binding", "intent"}:
        run.pop(f"install_storage_{state}")
    role = deployment_input_specs_by_role()["instance_root"].name
    executor.production_environment = {role: str(tmp_path / "instance")}
    monkeypatch.setattr(control_promotion, "active_storage_binding", lambda _path: active)
    monkeypatch.setattr(control_promotion, "_verify_registered_images", lambda *_args: executor.verified_image_ids)
    monkeypatch.setattr(control_promotion, "verify_registered_release_environment", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(control_promotion, "read_entire_stable_file", lambda _path: b"frozen-override")
    digest = sha256_bytes(b"frozen-override")
    monkeypatch.setattr(executor, "_expected_production_override_digest", lambda: digest)
    evidence = {
        "resolved_env_digest": inputs["production_resolved_env_digest"],
        "production_compose_override_digest": digest,
        "compose_digest": "2" * 64,
        "target_edge_validated": True,
        "gateway_image_validated": True,
    }
    phase = control_promotion.PROMOTION_PHASES[0]
    original = canonical_json_bytes(run)
    if state == "owned":
        executor._verify_production_preflight(phase, evidence)
    else:
        with pytest.raises(DeploymentControlError) as exc:
            executor._verify_production_preflight(phase, evidence)
        assert _diagnostic_code(exc) == "PROMOTION_PHASE_EVIDENCE_DRIFT"
    assert canonical_json_bytes(run) == original


@pytest.mark.parametrize("status", ("promoted", "committed_needs_attention"))
def test_completed_installation_rejects_direct_cleanup(
    tmp_path: Path, status: str,
) -> None:
    """已越过流量提交点的应用不能通过失败清理入口拆除。"""

    layout, plan, run = _installed_run(tmp_path)
    run["status"] = status
    executor = _promotion_executor(tmp_path, run, plan=plan, layout=layout)
    original = canonical_json_bytes(run)
    with pytest.raises(DeploymentControlError) as exc:
        executor._undo_incomplete_install(
            current_phase=None,
            failure_status=control_contracts.DeploymentRunStatus.ROLLBACK_FAILED_AFTER_FAILED_PROMOTE,
        )
    assert _diagnostic_code(exc) == "INSTALL_ALREADY_COMMITTED"
    assert canonical_json_bytes(run) == original


def test_promotion_transitions_preserve_attempted_deadlines_after_inverse() -> None:
    """回滚不删除已尝试阶段时限，候选不得把该状态误作从未发布。"""
    from deploy.control_plane.phase_journal import initialize_promotion

    run: dict[str, object] = {}
    phases = control_promotion.PROMOTION_PHASES
    initialize_promotion(run)
    journal = PromotionJournal(run, phases)
    assert promotion_untouched(run)
    with pytest.raises(DeploymentControlError):
        journal.begin(phases[1])
    journal.begin(phases[0])
    with pytest.raises(DeploymentControlError):
        journal.complete(phases[0].name)
    journal.record({"verified": True})
    journal.complete(phases[0].name)
    journal.begin(phases[1])
    with pytest.raises(DeploymentControlError):
        journal.begin_inverse(phases[0].name)
    journal.begin_inverse(phases[1].name)
    with pytest.raises(DeploymentControlError):
        journal.record({})
    journal.finish_inverse(phases[1].name)
    journal.begin_inverse(phases[0].name)
    journal.finish_inverse(phases[0].name)
    assert journal.read().completed == ()
    assert journal.read().attempted == tuple(phase.name for phase in phases[:2])
    assert not promotion_untouched(run)
    with pytest.raises(DeploymentControlError):
        initialize_promotion(run)


@pytest.mark.parametrize("value", [None, False, [], "", {"unexpected": 1}])
def test_malformed_deadlines_never_authorize_candidate_revalidation(value: object) -> None:
    """空值、错误类型和残留时限均不能取得重新验收资格。"""
    from deploy.control_plane.phase_journal import initialize_promotion

    run: dict[str, object] = {}
    initialize_promotion(run)
    run["promotion_stage_deadlines_seconds"] = value
    assert not promotion_untouched(run)
