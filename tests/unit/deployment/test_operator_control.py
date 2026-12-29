"""验证运维 CLI、日志 v3 投影与显示、登记对象、备份 catalog 和支持包边界。"""

from __future__ import annotations

import argparse
import dataclasses
import io
import json
import os
import queue
import shutil
import stat
import subprocess
import sys
import tarfile
import threading
import time
from collections.abc import Callable, Generator, Iterator, Mapping, Sequence
from contextlib import nullcontext, suppress
from pathlib import Path
from types import SimpleNamespace
from typing import Never, cast

import pytest

import deploy.control_plane.diagnostics as control_diagnostics
import deploy.control_plane.local_io as cli_dependency_local_io
import deploy.control_plane.runtime_evidence as control_runtime_evidence
import deploy.control_plane.state_store as control_state
from agent_contracts.deployment.configuration import (
    DEPLOYMENT_SECRET_BINDINGS,
    deployment_input_specs_by_role,
    deployment_tls_bindings_by_role,
)
from agent_contracts.deployment.container import (
    BACKEND_DEPLOYMENT_LOG_SPEC,
    DEPLOYMENT_LOG_SPEC,
    DEPLOYMENT_SERVICE_ROLES,
    DeploymentServiceRole,
    deployment_image_specs_by_role,
)
from agent_contracts.deployment.layout import DeploymentLayout, DeploymentReleaseLayout
from agent_contracts.deployment.storage.backup import (
    POSTGRES_BACKUP_PREVIEW_SCHEMA,
)
from agent_contracts.observability.http import MAX_STRUCTURED_LOG_INTEGER
from agent_contracts.plugins.management import PLUGIN_MANAGEMENT_SCHEMA
from agent_contracts.release_identity import (
    CONVERSATION_SCHEMA_VERSION,
    IDENTITY_SCHEMA_VERSION,
    OCR_SCHEMA_VERSION,
    UPLOAD_SCHEMA_VERSION,
)
from agent_contracts.runtime_topology import RuntimeServiceEndpoint, RuntimeServiceRole
from agent_contracts.tls_material_status import TLS_MATERIAL_STATUS_SCHEMA
from deploy import cli_commands, cli_handlers, json_contract, log_streams
from deploy import cli_presentation as presentation
from deploy import deploy as deployment_cli
from deploy import operator_control as operator
from deploy.bounded_subprocess import BoundedProcessResult, BoundedProcessTimeoutKind
from deploy.cli_contract import CliDocumentResult, CliExecutionContext, CliStreamResult
from deploy.control_plane.contracts import (
    PACKAGE_PLAN_SCHEMA,
    PLAN_SCHEMA,
    QUICK_STATUS_SCHEMA,
    RUN_SCHEMA,
    CommandExecutionPolicy,
    CompletedCommand,
    DeploymentControlError,
    DeploymentRunStatus,
)
from deploy.control_plane.runtime_evidence import registered_service_runtime_evidence
from deploy.json_contract import canonical_json_bytes
from deploy.temporary_container import TemporaryContainerCleanupError
from scripts.common.repository_layout import REPOSITORY_ROOT
from scripts.operations.edge_security.runtime import EdgeSecurityError
from tests.negative_boundary_test_support import construct_untrusted
from tests.unit.deployment.support import (
    TEST_CONTROL_ENVIRONMENT,
    materialize_runtime_module_contracts,
)
from tests.unit.deployment.support import diagnostic_code as _diagnostic_code

_DOCKER_TIMESTAMP = "2026-07-31T00:00:00.000000000Z"
_LOG_RELEASE_ID = "release-b"
_REDACTION_TEST_CREDENTIAL = "synthetic-test-credential-operations-redaction-invalid"
_REDACTION_TEST_IPV6 = "2001:db8::1"


def test_disabled_backup_reports_policy_without_starting_a_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """关闭备份拒绝目录操作，但状态与诊断不伪造目录异常或已验证恢复点。"""
    monkeypatch.setattr(
        operator, "load_application_postgres_binding", lambda _path: SimpleNamespace(backup_binding=None),
    )
    runner = RecordingRunner(lambda _args: pytest.fail("disabled backup started a command"))
    context = _context(tmp_path)
    with pytest.raises(DeploymentControlError) as caught:
        operator.run_backup_catalog_command(context, runner=runner, command="list")
    assert _diagnostic_code(caught) == "POSTGRES_BACKUP_DISABLED"
    issues: list[dict[str, str]] = []
    backup = operator._backup_catalog_status(context, runner, issues)
    assert backup == {
        "available": False,
        "set_count": None,
        "retain_target": 10,
        "anomaly_count": None,
        "code": "POSTGRES_BACKUP_DISABLED",
    }
    status = {**_healthy_status(), "backup": backup, "issues": issues}
    diagnosis = operator.doctor_document(context, runner=runner, status_snapshot=status)
    assert diagnosis["exit_code"] == 0
    checks = diagnosis["checks"]
    assert isinstance(checks, list)
    assert next(check for check in checks if isinstance(check, dict) and check.get("name") == "backup") == {
        "name": "backup",
        "severity": "ok",
        "code": "POSTGRES_BACKUP_DISABLED",
        "summary": "备份按实例配置关闭，未验证备份目录或恢复点",
    }
    assert issues == []
    assert cli_handlers._human_status_issue_advisories(status, diagnosis) == ()
    assert not runner.commands


def _finite_log_events(*args: object, **kwargs: object) -> list[Mapping[str, object]]:
    """完整消费有限日志迭代器，供单元测试断言与异常触发使用。"""

    # 故障注入替身：测试辅助入口透传多组受测签名，运行时由真实 log_events 完成参数校验。
    return list(operator.log_events(*args, **kwargs))  # type: ignore[arg-type]


@pytest.mark.parametrize("instance_case", ("unregistered", "unlabeled", "owned", "foreign"))
def test_registered_service_runtime_uses_exact_labels_without_replaying_compose(
    monkeypatch: pytest.MonkeyPatch,
    instance_case: str,
) -> None:
    """运维容器定位必须消费活动登记标签，不能依赖重新执行可能缺材料的 Compose。"""

    container_id = "a" * 64
    project_name = "example-production-unit"
    service_name = "backend"
    from agent_contracts.deployment.instance import DEPLOYMENT_INSTANCE_LABEL

    binding = [None if instance_case == "unregistered" else {"instance_id": "0123456789abcdef"}]
    monkeypatch.setattr(control_runtime_evidence, "load_release_instance_binding", lambda _root: binding[0])
    labels = {"com.docker.compose.project": project_name, "com.docker.compose.service": service_name}
    if instance_case not in {"unregistered", "unlabeled"}:
        labels[DEPLOYMENT_INSTANCE_LABEL] = "fedcba9876543210" if instance_case == "foreign" else "0123456789abcdef"
    monkeypatch.setattr(
        control_runtime_evidence,
        "load_release_runtime_policy",
        lambda _root: SimpleNamespace(
            policy=SimpleNamespace(compose=SimpleNamespace(project_environment="APP_COMPOSE_PROJECT_NAME"))
        ),
    )
    monkeypatch.setattr(
        control_runtime_evidence,
        "parse_env_file",
        lambda _path, *, label: {"APP_COMPOSE_PROJECT_NAME": project_name},
    )
    monkeypatch.setattr(
        control_runtime_evidence,
        "load_release_topology",
        lambda _root: SimpleNamespace(
            service_bindings={
                RuntimeServiceRole.BACKEND: (
                    RuntimeServiceEndpoint(
                        role=RuntimeServiceRole.BACKEND,
                        compose_service_name=service_name,
                        internal_http_port=8123,
                    ),
                    object(),
                ),
                RuntimeServiceRole.GATEWAY: (
                    RuntimeServiceEndpoint(
                        role=RuntimeServiceRole.GATEWAY,
                        compose_service_name="gateway",
                        internal_http_port=8443,
                    ),
                    object(),
                ),
            },
        ),
    )

    def handle(command: tuple[str, ...]) -> CompletedCommand:
        if command[:3] == ("docker", "container", "ls"):
            # 采集开始后绑定丢失，也不能降级当前请求已确定的实例标签要求。
            binding[0] = None
            return CompletedCommand(command, 0, f"{container_id}\n", "")
        if command == ("docker", "container", "inspect", container_id):
            return CompletedCommand(
                command,
                0,
                json.dumps(
                    [
                        {
                            "Id": container_id,
                            "Image": f"sha256:{'b' * 64}",
                            "Config": {"Labels": labels},
                            "State": {
                                "Running": True,
                                "Health": {"Status": "healthy"},
                            },
                            "RestartCount": 0,
                        }
                    ]
                ),
                "",
            )
        raise AssertionError(command)

    runner = RecordingRunner(handle)
    if instance_case == "unregistered":
        with pytest.raises(DeploymentControlError) as missing:
            registered_service_runtime_evidence(Path("/registered/release"), "backend", runner)
        assert missing.value.diagnostics[0].code == "INSTANCE_BINDING_DRIFT"
        assert not runner.commands
        return
    if instance_case in {"foreign", "unlabeled"}:
        with pytest.raises(DeploymentControlError) as error:
            registered_service_runtime_evidence(Path("/registered/release"), "backend", runner)
        assert error.value.diagnostics[0].code == "REGISTERED_SERVICE_CONTAINER_INVALID"
        return
    evidence = registered_service_runtime_evidence(
        Path("/registered/release"),
        "backend",
        runner,
    )

    assert evidence["container_id"] == container_id
    assert evidence["health"] == "healthy"
    assert all(command[:2] != ("docker", "compose") for command in runner.commands)
    assert runner.commands[0] == (
        "docker",
        "container",
        "ls",
        "--all",
        "--no-trunc",
        "--filter",
        f"label=com.docker.compose.project={project_name}",
        "--filter",
        f"label=com.docker.compose.service={service_name}",
        "--format",
        "{{.ID}}",
    )


def test_registered_service_runtime_rejects_unknown_role_before_discovery() -> None:
    """未知职责不得因条件分支落入 gateway 路由或触发任何 Docker 查询。"""

    runner = RecordingRunner(lambda command: pytest.fail(f"unexpected command: {command!r}"))
    # 负向类型测试：越过静态 Literal 闭集，验证运行时仍拒绝未知职责且不查询 Docker。
    unknown_role = cast("DeploymentServiceRole", "worker")

    with pytest.raises(DeploymentControlError) as captured:
        registered_service_runtime_evidence(
            Path("/registered/release"),
            unknown_role,
            runner,
        )

    assert _diagnostic_code(captured) == "DEPLOYMENT_SERVICE_ROLE_INVALID"
    assert runner.commands == []


def test_log_timestamp_rejects_impossible_calendar_value() -> None:
    """格式匹配但日历不存在的 Docker 时间不得进入机器事件或人工展示。"""

    with pytest.raises(DeploymentControlError) as captured:
        log_streams._split_timestamped_docker_log_line(
            "2026-02-30T06:25:45.147Z message",
            role="backend",
        )

    assert _diagnostic_code(captured) == "DOCKER_LOG_TIMESTAMP_INVALID"


def test_operator_display_timezone_is_fixed_for_active_release(
    tmp_path: Path,
) -> None:
    """人工时区由项目固定，活动 release 缺失仍不可展示发布日志。"""

    context = _context(tmp_path)
    assert operator.operator_display_timezone(context) == "Asia/Shanghai"

    without_active_release = dataclasses.replace(context, active_release=None)
    with pytest.raises(DeploymentControlError) as captured:
        operator.operator_display_timezone(without_active_release)

    assert _diagnostic_code(captured) == "ACTIVE_RELEASE_UNAVAILABLE"


class RecordingRunner:
    """记录全部无 shell 命令，并按测试处理器返回结果。"""

    def __init__(self, handler: Callable[[tuple[str, ...]], CompletedCommand]) -> None:
        """保存命令结果处理器并初始化调用记录。

        参数:
            handler（Callable[[tuple[str, ...]], CompletedCommand]）表示合成命令结果处理器。
        """

        self.handler = handler
        self.commands: list[tuple[str, ...]] = []

    @property
    def control_environment(self) -> Mapping[str, str]:
        """返回日志进程与查询命令共享的测试控制环境。

        返回:
            Mapping[str, str]: 流式和有限日志测试复用的最小环境。
        """

        return TEST_CONTROL_ENVIRONMENT

    def run(
        self,
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        check: bool = True,
        execution_policy: CommandExecutionPolicy | None = None,
    ) -> CompletedCommand:
        """记录完整无 shell 参数并调用合成处理器。

        参数:
            args（Sequence[str]）表示已拆分的无 shell 命令。
            cwd（Path | None）表示为满足 runner 协议接收的工作目录。
            env（Mapping[str, str] | None）表示为满足 runner 协议接收的环境。
            check（bool）表示为满足 runner 协议接收的退出码策略。
            execution_policy（CommandExecutionPolicy | None）表示可选执行策略。

        返回:
            CompletedCommand: 处理器为当前完整命令生成的结果。
        """

        _ = cwd, env, check, execution_policy
        command = tuple(args)
        self.commands.append(command)
        return self.handler(command)


class _BinaryLogProcess:
    """为增量日志读取器提供二进制管道和最小 Popen 协议。"""

    def __init__(self, payload: bytes, *, returncode: int = 0) -> None:
        """保存一次有限日志输出及其退出码。

        参数:
            payload（bytes）表示标准输出管道中的完整二进制日志。
            returncode（int）表示进程完成后的固定退出码。
        """

        self.stdout = io.BytesIO(payload)
        self.returncode = returncode
        self.terminated = False
        self.killed = False

    def poll(self) -> int:
        """有限输出已经完整可读，直接返回退出码。

        返回:
            int: 构造时冻结的进程退出码。
        """

        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        """接收协议超时并返回固定退出码。

        参数:
            timeout（float | None）表示日志读取器传入但替身无需等待的秒数。

        返回:
            int: 构造时冻结的进程退出码。
        """

        _ = timeout
        return self.returncode

    def terminate(self) -> None:
        """记录温和终止。"""

        self.terminated = True

    def kill(self) -> None:
        """记录强制终止。"""

        self.killed = True


class _BlockingLogStream:
    """保持日志读取阻塞，直到清理边界关闭管道。"""

    def __init__(self) -> None:
        """初始化关闭与读取完成信号。"""

        self.closed = False
        self._released = threading.Event()
        self.read_finished = threading.Event()

    def read(self, _size: int) -> bytes:
        """等待管道关闭后返回 EOF。"""

        self._released.wait()
        self.read_finished.set()
        return b""

    def close(self) -> None:
        """幂等释放阻塞读取。"""

        self.closed = True
        self._released.set()


class _StubbornLogProcess:
    """仅在 kill 后的 wait 成功时才向 poll 暴露终态。"""

    def __init__(
        self,
        *,
        reap_after_kill_wait: bool,
        on_failed_kill_wait: Callable[[], None] | None = None,
    ) -> None:
        """冻结回收结果和可选清理期限耗尽注入。"""

        self.stdout = _BlockingLogStream()
        self.returncode: int | None = None
        self.terminated = False
        self.killed = False
        self.wait_timeouts: list[float | None] = []
        self._reap_after_kill_wait = reap_after_kill_wait
        self._on_failed_kill_wait = on_failed_kill_wait

    def poll(self) -> int | None:
        """只有成功 wait/reap 后才返回稳定终态。"""

        return self.returncode

    def terminate(self) -> None:
        """记录温和终止，但故意不改变 poll 结果。"""

        self.terminated = True

    def kill(self) -> None:
        """记录强杀，但仍要求后续 wait 才能回收。"""

        self.killed = True

    def wait(self, timeout: float | None = None) -> int:
        """温和等待固定超时；kill 后按测试模式完成或继续超时。"""

        self.wait_timeouts.append(timeout)
        effective_timeout = 0.0 if timeout is None else timeout
        if not self.killed:
            raise subprocess.TimeoutExpired("sensitive-docker-container-id", effective_timeout)
        if self._reap_after_kill_wait:
            self.returncode = -9
            return self.returncode
        if self._on_failed_kill_wait is not None:
            self._on_failed_kill_wait()
        raise subprocess.TimeoutExpired("sensitive-docker-container-id", effective_timeout)


def _install_binary_log_processes(
    monkeypatch: pytest.MonkeyPatch,
    *payloads: bytes,
    returncode: int = 0,
) -> tuple[list[tuple[str, ...]], list[_BinaryLogProcess]]:
    """依序安装有限二进制日志进程并返回捕获的精确 argv。

    参数:
        monkeypatch（pytest.MonkeyPatch）表示 operator 进程边界替换器。
        payloads（bytes）表示按进程启动顺序提供的二进制日志序列。
        returncode（int）表示每个合成进程共享的退出码。

    返回:
        tuple[list[tuple[str, ...]], list[_BinaryLogProcess]]: 命令记录与进程替身列表。
    """

    remaining = iter(payloads)
    commands: list[tuple[str, ...]] = []
    processes: list[_BinaryLogProcess] = []

    def open_process(
        _role: DeploymentServiceRole,
        command: tuple[str, ...],
        control_environment: Mapping[str, str],
    ) -> subprocess.Popen[bytes]:
        """按调用顺序绑定下一段输出并记录字面量命令。

        参数:
            _role（DeploymentServiceRole）表示为满足日志进程协议接收的服务角色。
            command（tuple[str, ...]）表示已闭合容器身份的 docker logs 命令。
            control_environment（Mapping[str, str]）表示日志进程继承的固定测试环境。

        返回:
            subprocess.Popen[bytes]: 实现读取器所需最小协议的二进制进程替身。
        """

        assert control_environment == TEST_CONTROL_ENVIRONMENT
        commands.append(command)
        process = _BinaryLogProcess(next(remaining), returncode=returncode)
        processes.append(process)
        # 故障注入替身：最小二进制进程只实现日志读取器实际消费的 Popen 协议。
        return cast("subprocess.Popen[bytes]", process)

    monkeypatch.setattr(log_streams, "_open_docker_log_process", open_process)
    return commands, processes


def _context(tmp_path: Path, *, active_release_id: str = "release-b") -> operator.OperatorContext:
    """构造无需真实 Docker 或生产配置的最小运维上下文。

    参数:
        tmp_path（Path）表示当前测试独占的材料根。
        active_release_id（str）表示可选活动 release 引用。

    返回:
        operator.OperatorContext: 指向合成源码、实例与部署布局的上下文。
    """

    source_root = tmp_path / "source"
    source_root.mkdir()
    layout = DeploymentLayout(tmp_path / "deployments")
    active_release = layout.release_layout(active_release_id).root
    materialize_runtime_module_contracts(active_release)
    layout.active_release_pointer.parent.mkdir(parents=True, exist_ok=True)
    layout.active_release_pointer.write_bytes((active_release.as_posix() + "\n").encode())
    return operator.OperatorContext(
        source_root=source_root,
        profile_path=tmp_path / "production.profile",
        profile={},
        deployment_layout=layout,
        instance_root=tmp_path / "instance",
        active_release=active_release,
    )


def _bind_active_release_index(
    context: operator.OperatorContext,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Path, str]:
    """让活动 release 在部署索引中拥有唯一 promoted plan 身份。

    参数:
        context（operator.OperatorContext）表示包含活动 release 的运维上下文。
        monkeypatch（pytest.MonkeyPatch）表示部署索引读取边界替换器。

    返回:
        tuple[Path, str]: 活动 release 路径与唯一 plan ID。
    """

    active_release = context.active_release
    assert active_release is not None
    plan_id = "a" * 32
    monkeypatch.setattr(
        operator,
        "load_deployment_index",
        lambda _layout: {
            "deployments": {
                plan_id: {
                    "release_id": active_release.name,
                    "candidate_ref": "candidate-a",
                }
            }
        },
    )
    return active_release, plan_id


def _stub_support_bundle_sections(
    monkeypatch: pytest.MonkeyPatch,
    *,
    history: Mapping[str, object],
    status: Mapping[str, object] | None = None,
    doctor: Mapping[str, object] | None = None,
    storage_schema: Mapping[str, object] | None = None,
    rotation: Mapping[str, object] | None = None,
) -> None:
    """隔离支持包测试不负责的宿主权限与只读状态收集器。

    参数:
        monkeypatch（pytest.MonkeyPatch）表示支持包外部边界替换器。
        history（Mapping[str, object]）表示固定历史投影。
        status（Mapping[str, object] | None）表示可选状态投影。
        doctor（Mapping[str, object] | None）表示可选诊断投影。
        storage_schema（Mapping[str, object] | None）表示可选存储结构状态投影。
        rotation（Mapping[str, object] | None）表示可选轮换投影。
    """

    monkeypatch.setattr(
        operator,
        "_validate_root_exclusive_directory_chain",
        lambda *_args: None,
    )
    if status is not None:
        monkeypatch.setattr(
            operator,
            "status_document",
            lambda *_args, **_kwargs: dict(status),
        )
    if doctor is not None:
        monkeypatch.setattr(
            operator,
            "doctor_document",
            lambda *_args, **_kwargs: dict(doctor),
        )
    monkeypatch.setattr(
        operator,
        "history_document",
        lambda *_args, **_kwargs: dict(history),
    )
    monkeypatch.setattr(
        operator,
        "storage_schema_status_document",
        lambda *_args, **_kwargs: dict(storage_schema or {"schema": operator.STORAGE_SCHEMA_STATUS_SCHEMA}),
    )
    monkeypatch.setattr(
        operator,
        "rotation_status_document",
        lambda *_args, **_kwargs: dict(rotation or {"schema": operator.ROTATION_STATUS_SCHEMA}),
    )
    monkeypatch.setattr(
        operator,
        "evidence_summary_document",
        lambda *_args, **_kwargs: {
            "schema": operator.EVIDENCE_SUMMARY_SCHEMA,
            "collection_id": "evc_support_stub",
            "aggregates": {},
            "completeness": {
                "collection_status": "complete",
                "emission_guarantee": "best_effort",
                "reasons": [],
            },
        },
    )
    monkeypatch.setattr(
        operator,
        "evidence_query_document",
        lambda *_args, **_kwargs: {
            "schema": operator.EVIDENCE_QUERY_SCHEMA,
            "collection_id": "evc_support_stub",
            "generated_at": "2026-08-11T00:00:00Z",
            "release": None,
            "query": {
                "since": "2026-08-10T23:00:00Z",
                "until": "2026-08-11T00:00:00Z",
                "trace_id": "trace-support-one",
                "limit": 500,
            },
            "completeness": {
                "collection_status": "partial",
                "emission_guarantee": "best_effort",
                "reasons": ["EVIDENCE_RESULT_TRUNCATED"],
            },
            "window_completeness": {
                "collection_status": "complete",
                "emission_guarantee": "best_effort",
                "reasons": [],
            },
            "sources": {},
            "window_sources": {},
            "aggregates": {"stdout.backend": {"count": 2, "by_kind": {}}},
            "events": [],
        },
    )


def test_operator_context_uses_only_the_explicit_instance_active_profile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """无显式 Profile 时只接受活动 release 快照；首装环境返回稳定错误。"""

    source_root = tmp_path / "source"
    source_root.mkdir()
    layout = DeploymentLayout(tmp_path / "deployment")
    roles = deployment_input_specs_by_role()
    profile = {
        roles["deployment_root"].name: str(layout.root),
        roles["instance_root"].name: str(tmp_path / "instance"),
    }
    monkeypatch.setattr(operator, "load_release_runtime_policy", lambda _root: object())
    monkeypatch.setattr(operator, "load_profile", lambda _path, _contract: profile)
    monkeypatch.setattr(operator, "active_release_path", lambda _policy: None)
    with pytest.raises(DeploymentControlError) as first_install:
        operator.resolve_operator_context(
            source_root=source_root,
            profile_path=None, deployment_root=layout.root,
        )
    assert _diagnostic_code(first_install) == "ACTIVE_PROFILE_UNAVAILABLE"

    with pytest.raises(DeploymentControlError) as no_target:
        operator.resolve_operator_context(source_root=source_root, profile_path=None)
    assert _diagnostic_code(no_target) == "INSTANCE_TARGET_REQUIRED"

    monkeypatch.setattr(operator, "profile_contract", lambda _root: object())
    active_release = layout.release_layout("release-active").root
    monkeypatch.setattr(
        operator,
        "active_release_path",
        lambda _policy: active_release,
    )
    resolved = operator.resolve_operator_context(
        source_root=source_root,
        profile_path=None, deployment_root=layout.root,
    )
    assert resolved.active_release == active_release
    assert resolved.profile_path == DeploymentReleaseLayout(active_release).profile_snapshot

    outside_release = tmp_path / "outside" / "release-active"
    monkeypatch.setattr(operator, "active_release_path", lambda _policy: outside_release)
    with pytest.raises(DeploymentControlError) as outside:
        operator.resolve_operator_context(source_root=source_root, profile_path=None, deployment_root=layout.root)
    assert _diagnostic_code(outside) == "ACTIVE_RELEASE_OUTSIDE_DEPLOYMENT_ROOT"
    assert outside.value.human_locations == (
        outside_release.resolve().as_posix(),
        layout.release_layout(outside_release.name).root.as_posix(),
    )


def test_active_query_uses_frozen_profile_even_when_selection_profile_points_to_other_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Profile 只能选择运维实例，不能把活动镜像的备份操作重定向到另一数据根。"""

    context = _context(tmp_path)
    assert context.active_release is not None
    frozen_path = DeploymentReleaseLayout(context.active_release).profile_snapshot
    frozen = {"DEPLOYMENT_ROOT": str(context.deployment_layout.root), "AI_INSTANCE_ROOT": str(context.instance_root)}
    supplied = {**frozen, "AI_INSTANCE_ROOT": str(tmp_path / "other-instance")}
    monkeypatch.setattr(operator, "profile_contract", lambda _root: object())
    monkeypatch.setattr(operator, "load_profile", lambda path, _contract: frozen if path == frozen_path else supplied)
    monkeypatch.setattr(operator, "active_release_path", lambda _layout: context.active_release)
    selected = operator.resolve_operator_context(source_root=context.source_root, profile_path=context.profile_path)
    assert selected.profile_path == frozen_path
    assert selected.profile == frozen
    assert selected.instance_root == context.instance_root


@pytest.mark.parametrize("drift", (None, "generation", "instance", "database", "root"))
def test_storage_status_requires_active_release_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, drift: str | None,
) -> None:
    """存储处于 active 仍须匹配活动 release 的代次和完整物理路径。"""

    from agent_contracts.deployment.runtime_layout import LOCAL_STATE_PATH
    from agent_contracts.deployment.storage.generation import (
        StorageGenerationBindingProjection,
        StorageGenerationStateProjection,
        StoragePhase,
        )

    context = _context(tmp_path)
    active = StorageGenerationBindingProjection(
        "generation-a", "instance-a", "database-a", "production", "empty", None,
        {domain: {"schema_version": 1, "schema_fingerprint": "a" * 64, "catalog_fingerprint": "b" * 64}
         for domain in ("wb_identity", "wb_upload", "wb_ocr", "app_core", "app_ops")})
    projection = StorageGenerationStateProjection(1, StoragePhase.ACTIVE, None, active)
    monkeypatch.setattr(operator, "read_storage_generation_state_projection", lambda _root: projection)
    bound_root = tmp_path / "foreign-instance" if drift == "root" else context.instance_root
    generation = "generation-b" if drift == "generation" else active.generation_ref
    instance = "instance-b" if drift == "instance" else active.instance_ref
    monkeypatch.setattr(operator, "load_application_postgres_binding", lambda path: SimpleNamespace(
        instance_id=instance, database_id="database-b" if drift == "database" else active.database_id,
        storage_generation=active.generation_ref))
    environment = {
        "LYRAFLOCK_AI_STORAGE_GENERATION": generation,
        "AI_APPLICATION_STATE_HOST_DIR": str(bound_root / LOCAL_STATE_PATH),
    }
    monkeypatch.setattr(operator, "parse_env_file", lambda *_args, **_kwargs: environment)
    if drift is None:
        assert operator._storage_status(context)["active"] is True
    else:
        with pytest.raises(DeploymentControlError) as caught:
            operator._storage_status(context)
        assert _diagnostic_code(caught) == "STORAGE_ACTIVE_BINDING_DRIFT"


def test_logs_use_exact_registered_container_and_redact_backend_events(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """日志使用登记容器 ID，并在 trace 过滤后只替换凭据片段。"""

    context = _context(tmp_path)
    container_id = "a" * 64
    monkeypatch.setattr(
        operator,
        "_resolve_container",
        lambda _context, role, _runner: operator.ResolvedContainer(
            role=role,
            container_id=container_id,
            public_runtime={"running": True},
        ),
    )
    expected = DEPLOYMENT_LOG_SPEC.compose_projection()
    selected = json.dumps(
        {
            "timestamp": "2026-07-31T00:00:00Z",
            "level": "error",
            "trace_id": "trace-one",
            "message": (
                f"Authorization: Bearer {_REDACTION_TEST_CREDENTIAL} "
                "https://private.example/root "
                f"/root/credential C:\\private\\token.txt [{_REDACTION_TEST_IPV6}]:443 "
                f"backend:8000 {container_id}"
            ),
            "token": _REDACTION_TEST_CREDENTIAL,
        }
    )
    ignored = json.dumps({"trace_id": "trace-two", "message": "ignored"})
    log_commands, _processes = _install_binary_log_processes(
        monkeypatch,
        (f"2026-07-31T00:00:02.000000000Z {selected}\n" f"2026-07-31T00:00:01.000000000Z {ignored}\n").encode(),
    )

    def handle(command: tuple[str, ...]) -> CompletedCommand:
        if command[:3] == ("docker", "container", "inspect"):
            output = json.dumps(
                [{"HostConfig": {"LogConfig": {
                    "Type": expected["driver"],
                    "Config": expected["options"],
                }}}]
            )
            return CompletedCommand(command, 0, output, "")
        raise AssertionError(command)

    runner = RecordingRunner(handle)
    events = _finite_log_events(
        context,
        runner=runner,
        roles=("backend",),
        tail=321,
        since="30m",
        trace_id="trace-one",
    )

    assert len(events) == 1
    assert events[0]["docker_timestamp"] == "2026-07-31T00:00:02.000000000Z"
    serialized = json.dumps(events, ensure_ascii=False)
    assert "trace-one" in serialized
    assert "<已脱敏>" in serialized
    assert _REDACTION_TEST_CREDENTIAL not in serialized
    retained_event = events[0]["event"]
    assert isinstance(retained_event, dict)
    retained_message = retained_event["message"]
    assert isinstance(retained_message, str)
    for retained in (
        "private.example",
        "/root/credential",
        "C:\\private\\token.txt",
        _REDACTION_TEST_IPV6,
        "backend:8000",
        container_id,
    ):
        assert retained in retained_message
    assert log_commands == [
        (
            "docker",
            "logs",
            "--timestamps",
            "--tail",
            "321",
            "--since",
            "30m",
            container_id,
        )
    ]
    assert all(command[:2] != ("docker", "logs") for command in runner.commands)


def test_trace_miss_skips_large_top_level_context_without_json_materialization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """trace 未命中只能轻量扫描顶层字段，不能先解析或复制 MiB 级 context。"""

    raw_line = json.dumps(
        {
            "context": {
                "trace_id": "trace-selected",
                "payload": "x" * (2 * 1024 * 1024),
            },
            "message": "诊断事件",
            "trace_id": "trace-other",
        },
        separators=(",", ":"),
    )

    loads = json.loads

    def reject_full_parse(value: str) -> object:
        assert len(value) < log_streams.LOG_READ_CHUNK_BYTES
        return loads(value)

    monkeypatch.setattr(json, "loads", reject_full_parse)

    assert (
        log_streams._redacted_log_event(
            "backend",
            raw_line,
            docker_timestamp="2026-07-31T00:00:00.000000000Z",
            release_id="release-active",
            trace_id="trace-selected",
        )
        is None
    )


def test_trace_prefilter_uses_same_last_duplicate_key_semantics_as_json_decoder() -> None:
    """顶层重复 trace 键必须与完整 JSON 解码的末值语义一致，避免合法命中被预扫误丢。"""

    raw_line = (r'{"trace_id":0,"context":{"trace_id":"stale","payload":"'
                + "x" * log_streams.LOG_READ_CHUNK_BYTES + r'"},"\u0074race_id":"trace-\u0073elected"}')
    event = log_streams._redacted_log_event(
        "backend",
        raw_line,
        docker_timestamp="2026-07-31T00:00:00.000000000Z",
        release_id="release-active",
        trace_id="trace-selected",
    )

    assert event is not None
    nested_event = event["event"]
    assert isinstance(nested_event, Mapping)
    assert nested_event["trace_id"] == "trace-selected"


def test_finite_logs_merge_registered_services_by_docker_utc_time(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """有限 all 日志必须全局按同源 Docker UTC 排序，并以登记职责消解同刻事件。"""

    context = _context(tmp_path)
    monkeypatch.setattr(
        operator,
        "_resolve_container",
        lambda _context, role, _runner: operator.ResolvedContainer(
            role=role,
            container_id=("a" if role == "backend" else "b") * 64,
            public_runtime={"running": True},
        ),
    )
    monkeypatch.setattr(
        operator,
        "_logging_status",
        lambda _container, _runner: {"actual": {"driver": "local"}, "compliant": True},
    )
    _install_binary_log_processes(
        monkeypatch,
        (
            b'2026-07-31T00:00:01.000000000Z {"message":"backend-tie"}\n'
            b'2026-07-31T00:00:02.000000000Z {"message":"backend-later"}\n'
        ),
        b"2026-07-31T00:00:01.000000000Z gateway-tie\n",
    )

    events = _finite_log_events(
        context,
        runner=RecordingRunner(lambda command: pytest.fail(f"unexpected command: {command!r}")),
        roles=("backend", "gateway"),
    )

    assert [event["service"] for event in events] == [
        "backend",
        "gateway",
        "backend",
    ]
    assert [event["event"] for event in events] == [
        {"message": "backend-tie"},
        {"message": "gateway-tie"},
        {"message": "backend-later"},
    ]


def test_trace_filter_correlates_backend_and_safe_gateway_response(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """按 Trace 联查后端与网关，早期没有反馈号的网关拒绝记录不命中。"""

    context = _context(tmp_path)
    monkeypatch.setattr(
        operator,
        "_resolve_container",
        lambda _context, role, _runner: operator.ResolvedContainer(
            role=role,
            container_id=("a" if role == "backend" else "b") * 64,
            public_runtime={"running": True},
        ),
    )
    monkeypatch.setattr(
        operator,
        "_logging_status",
        lambda _container, _runner: {"actual": {"driver": "local"}, "compliant": True},
    )
    trace_id = "trace-cross-layer"
    proxied_gateway = json.dumps(
        {
            "event_name": "http.edge.request.completed",
            "direction": "edge",
            "http_method": "GET",
            "route_class": "workbench",
            "status": 200,
            "duration": 0.01,
            "bytes_read": 0,
            "size": 20,
            "trace_id": trace_id,
        }
    )
    direct_gateway = json.dumps(
        {
            "event_name": "http.edge.request.completed",
            "direction": "edge",
            "http_method": "OTHER",
            "route_class": "source_denied",
            "status": 403,
            "duration": 0.001,
            "bytes_read": 0,
            "size": 9,
        }
    )
    backend_completed = json.dumps(
        {
            "event_name": "http.server.request.completed",
            "trace_id": trace_id,
            "operation_id": "workbenchReadHealth",
            "status": "failed",
            "context": {"http_status": 500, "path": "/healthz"},
            "exception": {
                "exception_type": "builtins.RuntimeError",
                "message": "health probe failed",
                "traceback": "Traceback (most recent call last):\\nRuntimeError: health probe failed\\n",
            },
            "message": "HTTP 调用结束",
        }
    )
    _install_binary_log_processes(
        monkeypatch,
        f"2026-07-31T00:00:01.000000000Z {backend_completed}\n".encode(),
        (
            f"2026-07-31T00:00:02.000000000Z {proxied_gateway}\n" f"2026-07-31T00:00:03.000000000Z {direct_gateway}\n"
        ).encode(),
    )

    events = _finite_log_events(
        context,
        runner=RecordingRunner(lambda command: pytest.fail(f"unexpected command: {command!r}")),
        roles=("backend", "gateway"),
        trace_id=trace_id,
    )

    assert [event["service"] for event in events] == ["backend", "gateway"]
    for event in events:
        payload = event["event"]
        assert isinstance(payload, Mapping)
        assert payload["trace_id"] == trace_id
    backend_payload = events[0]["event"]
    assert isinstance(backend_payload, Mapping)
    assert backend_payload["event_name"] == "http.server.request.completed"
    assert backend_payload["operation_id"] == "workbenchReadHealth"
    assert backend_payload["exception"]["exception_type"] == "builtins.RuntimeError"


def test_finite_logs_use_central_role_order_not_caller_order_for_ties(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """反向请求职责时，同刻事件仍须按中央拓扑职责顺序归并。"""

    context = _context(tmp_path)
    monkeypatch.setattr(
        operator,
        "_resolve_container",
        lambda _context, role, _runner: operator.ResolvedContainer(
            role=role,
            container_id=("a" if role == "backend" else "b") * 64,
            public_runtime={"running": True},
        ),
    )
    monkeypatch.setattr(
        operator,
        "_logging_status",
        lambda _container, _runner: {"actual": {"driver": "local"}, "compliant": True},
    )
    _install_binary_log_processes(
        monkeypatch,
        b"2026-07-31T00:00:01.000000000Z gateway-tie\n",
        b'2026-07-31T00:00:01.000000000Z {"message":"backend-tie"}\n',
    )

    events = _finite_log_events(
        context,
        runner=RecordingRunner(lambda command: pytest.fail(f"unexpected command: {command!r}")),
        roles=("gateway", "backend"),
    )

    assert [event["service"] for event in events] == ["backend", "gateway"]


@pytest.mark.parametrize("follow", (False, True))
@pytest.mark.parametrize("failure_stage", ("later-role", "thread-construction"))
def test_logs_close_opened_process_when_setup_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    follow: bool,
    failure_stage: str,
) -> None:
    """后续职责预检或线程构造失败时，已经启动的日志进程仍由同一边界回收。"""

    context = _context(tmp_path)
    process = _BinaryLogProcess(f"{_DOCKER_TIMESTAMP} first-service\n".encode())
    # 故障注入替身：首进程先产出一行，确保有限归并真正推进到下一职责预检。
    process.returncode = None  # type: ignore[assignment]
    calls: list[DeploymentServiceRole] = []

    def resolve(
        _context: operator.OperatorContext,
        role: DeploymentServiceRole,
        _runner: object,
    ) -> operator.ResolvedContainer:
        calls.append(role)
        if role == "gateway":
            raise control_diagnostics.control_error("DOCKER_LOGS_FAILED", role, "failed", "repair")
        return operator.ResolvedContainer(role, "a" * 64, {})

    def fail_thread_construction(*_args: object, **_kwargs: object) -> Never:
        raise RuntimeError("synthetic thread construction failure")

    monkeypatch.setattr(operator, "_resolve_container", resolve)
    monkeypatch.setattr(operator, "_logging_status", lambda *_args: {"actual": {"driver": "local"}})
    monkeypatch.setattr(
        log_streams,
        "_open_docker_log_process",
        # 故障注入替身：仅提供二进制日志管道和本用例需要的进程回收协议，不启动 Docker。
        lambda *_args: cast("subprocess.Popen[bytes]", process),
    )
    roles: tuple[DeploymentServiceRole, ...] = ("backend", "gateway")
    expected_error: type[Exception] = DeploymentControlError
    if failure_stage == "thread-construction":
        monkeypatch.setattr(threading, "Thread", fail_thread_construction)
        roles = ("backend",)
        expected_error = RuntimeError
    runner = RecordingRunner(lambda command: pytest.fail(f"unexpected command: {command!r}"))

    with pytest.raises(expected_error):
        if follow:
            next(operator.follow_log_events(context, runner=runner, roles=roles))
        else:
            _finite_log_events(context, runner=runner, roles=roles)

    assert calls == list(roles)
    assert process.terminated is True
    assert process.stdout.closed is True


@pytest.mark.parametrize("second_close_fails", (False, True))
@pytest.mark.parametrize("interrupted", (False, True))
def test_finite_logs_close_all_sources_when_cleanup_fails(second_close_fails: bool, interrupted: bool) -> None:
    """关闭全部来源；中断保留主异常，主动关闭则报告清理异常。"""

    closed: list[str] = []
    first_error = control_diagnostics.control_error("DOCKER_LOGS_CLEANUP_FAILED", "backend", "failed", "repair")
    second_error = control_diagnostics.control_error("DOCKER_LOGS_CLEANUP_FAILED", "gateway", "failed", "repair")

    def source(
        role: DeploymentServiceRole, order: int, error: DeploymentControlError | None,
    ) -> Generator[tuple[str, int, int, Mapping[str, object]], None, None]:
        """产出一条记录，关闭时记录来源并抛出指定清理异常。"""

        try:
            yield _DOCKER_TIMESTAMP, order, 0, {"service": role}
        finally:
            closed.append(role)
            if error is not None:
                raise error

    sources = (
        source("backend", 0, first_error),
        source("gateway", 1, second_error if second_close_fails else None),
    )
    merged = log_streams._merge_finite_log_records(sources)
    try:
        assert next(merged)["service"] == "backend"
        if interrupted:
            with pytest.raises(KeyboardInterrupt) as interrupt:
                merged.throw(KeyboardInterrupt())
            assert interrupt.value.__cause__ is first_error
        else:
            with pytest.raises(DeploymentControlError) as captured:
                merged.close()
            assert captured.value is first_error
        assert sorted(closed) == ["backend", "gateway"]
    finally:
        for stream in sources:
            with suppress(DeploymentControlError):
                stream.close()


@pytest.mark.parametrize("absolute_deadline", (None, 105.0))
@pytest.mark.parametrize("outcome", ("success", "command-timeout", "local-deadline", "already-expired"))
def test_finite_log_prequeries_share_data_deadline_and_restore_runner_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    absolute_deadline: float | None,
    outcome: str,
) -> None:
    """登记预查询消费同一数据期限，过期不启动日志，产出前恢复外层命令预算。"""

    context = _context(tmp_path)
    clock = {"now": 100.0}
    data_deadline = 159.0 if absolute_deadline is None else 104.0
    outer_deadline = 160.0 if absolute_deadline is None else absolute_deadline
    query_seconds = (40.0 if absolute_deadline is None else 2.5) if outcome == "command-timeout" else 1.0
    observed_timeouts: list[float] = []
    processes: list[_BinaryLogProcess] = []
    runner = cli_dependency_local_io.SubprocessCommandRunner(
        control_environment=TEST_CONTROL_ENVIRONMENT,
        command_timeout_seconds=60,
    )

    def execute_query(_executable: object, _arguments: object, **kwargs: object) -> BoundedProcessResult:
        """只替换外部进程边界，记录生产 runner 实际传入的限时并推进合成时钟。"""

        timeout = kwargs["timeout_seconds"]
        assert isinstance(timeout, float)
        observed_timeouts.append(timeout)
        clock["now"] += min(query_seconds, timeout)
        timed_out = query_seconds > timeout
        expected = operator._expected_logging_projection("backend")
        output = [{"HostConfig": {"LogConfig": {"Type": expected["driver"], "Config": expected["options"]}}}]
        return BoundedProcessResult(
            returncode=124 if timed_out else 0,
            stdout=json.dumps(output).encode(),
            stderr=b"",
            stdout_truncated=False,
            stderr_truncated=False,
            timed_out=timed_out,
            capture_complete=True,
            timeout_kind=BoundedProcessTimeoutKind.HARD if timed_out else None,
        )

    def resolve(
        _context: operator.OperatorContext,
        role: DeploymentServiceRole,
        selected_runner: cli_dependency_local_io.SubprocessCommandRunner,
    ) -> operator.ResolvedContainer:
        selected_runner.run(("docker", "container", "ls"))
        return operator.ResolvedContainer(role, "a" * 64, {})

    def launch(*_args: object) -> subprocess.Popen[bytes]:
        process = _BinaryLogProcess(f"{_DOCKER_TIMESTAMP} event\n".encode())
        processes.append(process)
        # 故障注入替身：内存日志进程只承接期限测试需要的读取与回收协议，不启动 Docker。
        return cast("subprocess.Popen[bytes]", process)

    monkeypatch.setattr("deploy.operator_control.time.monotonic", lambda: clock["now"])
    monkeypatch.setattr(cli_dependency_local_io, "run_bounded_process", execute_query)
    monkeypatch.setattr(operator, "_resolve_container", resolve)
    monkeypatch.setattr(log_streams, "_open_docker_log_process", launch)
    if outcome == "local-deadline":
        logging_status = operator._logging_status

        def inspect_at_deadline(
            container: operator.ResolvedContainer,
            selected_runner: cli_dependency_local_io.SubprocessCommandRunner,
        ) -> Mapping[str, object]:
            result = logging_status(container, selected_runner)
            clock["now"] = data_deadline
            return result

        monkeypatch.setattr(operator, "_logging_status", inspect_at_deadline)

    outer_scope = (
        nullcontext()
        if absolute_deadline is None
        else runner.limit_command_timeout(lambda: outer_deadline - clock["now"])
    )
    with outer_scope:
        stream = operator.log_events(
            context,
            runner=runner,
            roles=("backend",),
            timeout_seconds=60.0,
            absolute_deadline=absolute_deadline,
        )
        if outcome == "already-expired":
            clock["now"] = data_deadline
        try:
            if outcome == "success":
                assert next(stream)["service"] == "backend"
                runner.run(("docker", "info"))
                assert observed_timeouts == ([59.0, 58.0, 60.0] if absolute_deadline is None else [4.0, 3.0, 3.0])
            else:
                with pytest.raises(DeploymentControlError) as captured:
                    next(stream)
                expected_code = "EXTERNAL_COMMAND_TIMEOUT" if outcome == "command-timeout" else "DOCKER_LOGS_TIMEOUT"
                assert _diagnostic_code(captured) == expected_code
                assert processes == []
                assert clock["now"] == data_deadline
                if outcome == "command-timeout":
                    assert observed_timeouts == ([59.0, 19.0] if absolute_deadline is None else [4.0, 1.5])
                elif outcome == "already-expired":
                    assert observed_timeouts == []
        finally:
            stream.close()
    assert all(process.stdout.closed for process in processes)
    runner.run(("docker", "info"))
    assert observed_timeouts[-1] == 60.0


def test_finite_logs_reap_stubborn_process_after_data_deadline_expires(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """数据期限耗尽后仍须使用独立清理保留期 kill、wait/reap 并 join 读取线程。"""

    context = _context(tmp_path)
    clock = {"now": 0.0}
    process = _StubbornLogProcess(reap_after_kill_wait=True)

    def open_at_data_deadline(
        *_args: object,
        **_kwargs: object,
    ) -> Generator[tuple[subprocess.Popen[bytes], DeploymentServiceRole], None, None]:
        """在进程所有权提交后精确耗尽数据期，但保留清理预算。"""

        clock["now"] = 5.0
        # 故障注入替身：仅实现日志清理路径依赖的 Popen 进程协议。
        yield cast("subprocess.Popen[bytes]", process), "backend"

    def expire_unreserved_data_wait(
        _messages: queue.Queue[object],
        *_args: object,
        **_kwargs: object,
    ) -> object:
        """若实现没有提前让出清理期，则让首次队列等待立即越过总期限。"""

        clock["now"] = 6.0
        raise queue.Empty

    monkeypatch.setattr("deploy.operator_control.time.monotonic", lambda: clock["now"])
    monkeypatch.setattr(operator, "_open_registered_log_processes", open_at_data_deadline)
    monkeypatch.setattr(queue.Queue, "get", expire_unreserved_data_wait)

    with pytest.raises(DeploymentControlError) as captured:
        _finite_log_events(
            context,
            runner=RecordingRunner(lambda command: pytest.fail(f"unexpected command: {command!r}")),
            roles=("backend",),
            timeout_seconds=6.0,
        )

    assert _diagnostic_code(captured) == "DOCKER_LOGS_TIMEOUT"
    assert process.terminated is True
    assert process.killed is True
    assert process.returncode == -9
    assert len(process.wait_timeouts) == 2
    assert all(timeout is not None and timeout > 0 for timeout in process.wait_timeouts)
    assert process.stdout.closed is True
    assert process.stdout.read_finished.is_set()


@pytest.mark.parametrize("follow", (False, True))
@pytest.mark.parametrize("failure_origin", ("reader", "projection"))
def test_logs_report_redacted_cleanup_failure_without_restarting_deadline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    follow: bool,
    failure_origin: str,
) -> None:
    """读取或投影失败保留主因与脱敏清理诊断，且不重新开始清理期限。"""

    context = _context(tmp_path)
    clock = {"now": 0.0}

    def exhaust_cleanup_reserve() -> None:
        """让 kill 后的唯一回收等待精确耗尽清理截止点。"""

        timeout = process.wait_timeouts[-1]
        assert timeout is not None
        clock["now"] += timeout

    process = _StubbornLogProcess(
        reap_after_kill_wait=False,
        on_failed_kill_wait=exhaust_cleanup_reserve,
    )

    def open_at_data_deadline(
        *_args: object,
        **_kwargs: object,
    ) -> Generator[tuple[subprocess.Popen[bytes], DeploymentServiceRole], None, None]:
        """提交顽固进程，并为目标故障设置剩余数据预算。"""

        clock["now"] = 4.0 if failure_origin == "projection" else 5.0
        # 故障注入替身：仅实现日志清理路径依赖的 Popen 进程协议。
        yield cast("subprocess.Popen[bytes]", process), "backend"

    def expire_unreserved_data_wait(
        _messages: queue.Queue[object],
        *_args: object,
        **_kwargs: object,
    ) -> object:
        """返回无效时间前缀，或在读取边界中断、耗尽预算。"""

        if failure_origin == "projection":
            return log_streams._DockerLogChunk(
                cast("subprocess.Popen[bytes]", process), "data", b"invalid timestamp\n",
            )
        if follow:
            raise KeyboardInterrupt
        clock["now"] = 6.0
        raise queue.Empty

    monkeypatch.setattr("deploy.operator_control.time.monotonic", lambda: clock["now"])
    monkeypatch.setattr(operator, "_open_registered_log_processes", open_at_data_deadline)
    monkeypatch.setattr(queue.Queue, "get", expire_unreserved_data_wait)

    runner = RecordingRunner(lambda command: pytest.fail(f"unexpected command: {command!r}"))
    interrupted = follow and failure_origin == "reader"
    expected_error = KeyboardInterrupt if interrupted else DeploymentControlError
    with pytest.raises(expected_error) as captured:
        if follow:
            next(operator.follow_log_events(context, runner=runner, roles=("backend",)))
        else:
            _finite_log_events(context, runner=runner, roles=("backend",), timeout_seconds=6.0)

    if not interrupted:
        assert isinstance(captured.value, DeploymentControlError)
        assert captured.value.diagnostics[0].code == (
            "DOCKER_LOG_TIMESTAMP_INVALID" if failure_origin == "projection" else "DOCKER_LOGS_TIMEOUT"
        )
    cleanup_error = captured.value.__cause__
    assert isinstance(cleanup_error, DeploymentControlError)
    assert cleanup_error.diagnostics[0].code == "DOCKER_LOGS_CLEANUP_FAILED"
    assert process.terminated is True
    assert process.killed is True
    assert process.returncode is None
    assert len(process.wait_timeouts) == 2
    assert clock["now"] == ((9.0 if failure_origin == "projection" else 10.0) if follow else 6.0)
    assert process.stdout.closed is True
    assert "sensitive-docker-container-id" not in str(cleanup_error)
    assert captured.value.__suppress_context__ is True


def test_logs_fail_closed_for_none_driver_and_invalid_bounds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """目标容器使用 none 驱动或参数无界时应明确诊断，网关只匹配经后端验证的响应 Trace。"""

    context = _context(tmp_path)
    monkeypatch.setattr(
        operator,
        "_resolve_container",
        lambda _context, role, _runner: operator.ResolvedContainer(role, "b" * 64, {}),
    )

    def none_driver(command: tuple[str, ...]) -> CompletedCommand:
        assert command[:3] == ("docker", "container", "inspect")
        return CompletedCommand(command, 0, '[{"HostConfig":{"LogConfig":{"Type":"none","Config":{}}}}]', "")

    runner = RecordingRunner(none_driver)
    with pytest.raises(DeploymentControlError) as unavailable:
        _finite_log_events(context, runner=runner, roles=("backend",))
    assert _diagnostic_code(unavailable) == "LOGGING_UNAVAILABLE_DRIVER_NONE"
    assert all(command[:2] != ("docker", "logs") for command in runner.commands)

    with pytest.raises(DeploymentControlError) as invalid_tail:
        _finite_log_events(context, runner=runner, roles=("backend",), tail=5001)
    assert _diagnostic_code(invalid_tail) == "LOG_TAIL_INVALID"

    with pytest.raises(DeploymentControlError) as invalid_timeout:
        _finite_log_events(
            context,
            runner=runner,
            roles=("backend",),
            timeout_seconds=0,
        )
    assert _diagnostic_code(invalid_timeout) == "LOG_TIMEOUT_INVALID"

    with pytest.raises(DeploymentControlError) as exhausted_deadline:
        _finite_log_events(
            context,
            runner=runner,
            roles=("backend",),
            absolute_deadline=time.monotonic(),
        )
    assert _diagnostic_code(exhausted_deadline) == "DOCKER_LOGS_TIMEOUT"

    for invalid_since in (
        "2026-02-30T06:25:45Z",
        "2026-08-03T06:25:45",
        "0001-01-01T00:00:00+01:00",
        "9999-12-31T23:59:59-01:00",
        "0m",
        "1d",
        "1w",
        "30m1h",
        "1h60m",
        "9223372037s",
        f"{'1' * 100}h",
    ):
        with pytest.raises(DeploymentControlError) as invalid_time:
            log_streams.validate_log_arguments(
                tail=200,
                since=invalid_since,
                trace_id=None,
            )
        assert _diagnostic_code(invalid_time) == "LOG_SINCE_INVALID"
    log_streams.validate_log_arguments(
        tail=200,
        since="2026-08-03T14:25:45.147690042+08:00",
        trace_id=None,
    )
    log_streams.validate_log_arguments(
        tail=200,
        since="1h30m15s",
        trace_id=None,
        until="2026-08-03T14:25:45+08:00",
    )
    for invalid_until_text in (
        "2026-08-03T14:25:45",
        "0001-01-01T00:00:00+01:00",
        "9999-12-31T23:59:59-01:00",
    ):
        with pytest.raises(DeploymentControlError) as invalid_until:
            log_streams.validate_log_arguments(
                tail=200,
                since="1h",
                trace_id=None,
                until=invalid_until_text,
            )
        assert _diagnostic_code(invalid_until) == "LOG_UNTIL_INVALID"
    assert log_streams._docker_log_arguments(
        "a" * 64,
        tail=20,
        since="2026-08-03T06:00:00Z",
        until="2026-08-03T07:00:00Z",
        follow=False,
    )[-5:] == (
        "--since",
        "2026-08-03T06:00:00Z",
        "--until",
        "2026-08-03T07:00:00Z",
        "a" * 64,
    )

    log_streams.validate_log_arguments(tail=200, since=None, trace_id="f" * 64)
    log_streams.validate_log_arguments(
        tail=200,
        since=None,
        trace_id="request:trace-one",
    )

    assert (
        log_streams._redacted_log_event(
            "gateway",
            "gateway error",
            docker_timestamp=_DOCKER_TIMESTAMP,
            release_id=_LOG_RELEASE_ID,
            trace_id="trace-one",
        )
        is None
    )

    gateway_trace = "request:trace-one"
    gateway_event = log_streams._redacted_log_event(
        "gateway",
        json.dumps(
            {
                "event_name": "http.edge.request.completed",
                "direction": "edge",
                "http_method": "POST",
                "route_class": "workbench",
                "status": 200,
                "duration": 0.0125,
                "bytes_read": 17,
                "size": 23,
                "trace_id": gateway_trace,
                "request": {"uri": "/must/not/escape"},
            }
        ),
        docker_timestamp=_DOCKER_TIMESTAMP,
        release_id=_LOG_RELEASE_ID,
        trace_id=gateway_trace,
    )
    assert gateway_event is not None
    assert gateway_event["event"] == {
        "level": "info",
        "logger": "caddy.access",
        "message": "边缘 HTTP 调用结束",
        "event_name": "http.edge.request.completed",
        "direction": "edge",
        "http_method": "POST",
        "route_class": "workbench",
        "status": "completed",
        "http_status": 200,
        "duration_ms": 12,
        "request_bytes": 17,
        "response_bytes": 23,
        "trace_id": gateway_trace,
    }
    assert "/must/not/escape" not in json.dumps(gateway_event, ensure_ascii=False)

    direct_gateway_event = log_streams._redacted_log_event(
        "gateway",
        json.dumps(
            {
                "event_name": "http.edge.request.completed",
                "direction": "edge",
                "http_method": "OTHER",
                "route_class": "source_denied",
                "status": 403,
                "duration": 0.001,
                "bytes_read": 0,
                "size": 9,
            }
        ),
        docker_timestamp=_DOCKER_TIMESTAMP,
        release_id=_LOG_RELEASE_ID,
        trace_id=None,
    )
    assert direct_gateway_event is not None
    direct_payload = direct_gateway_event["event"]
    assert isinstance(direct_payload, dict)
    assert direct_payload["route_class"] == "source_denied"
    assert direct_payload["http_status"] == 403
    assert "trace_id" not in direct_payload

    for invalid_direct_fields in (
        {"status": 200},
        {"status": 403, "trace_id": "request:client-forged"},
    ):
        invalid_direct_gateway_event = log_streams._redacted_log_event(
            "gateway",
            json.dumps(
                {
                    "event_name": "http.edge.request.completed",
                    "direction": "edge",
                    "http_method": "GET",
                    "route_class": "source_denied",
                    "duration": 0.001,
                    "bytes_read": 0,
                    "size": 0,
                    "msg": "handled request",
                    **invalid_direct_fields,
                }
            ),
            docker_timestamp=_DOCKER_TIMESTAMP,
            release_id=_LOG_RELEASE_ID,
            trace_id=None,
        )
        assert invalid_direct_gateway_event is not None
        assert invalid_direct_gateway_event["event"] == {"message": "handled request"}

    malformed_gateway_fields: tuple[dict[str, object], ...] = (
        {"http_method": []},
        {"route_class": []},
        {"duration": True},
        {"duration": -0.001},
        {"duration": float("nan")},
        {"duration": float("inf")},
        {"duration": float("-inf")},
        {"duration": MAX_STRUCTURED_LOG_INTEGER // 1000 + 1},
        {"duration": 1e308},
        {"duration": 10**400},
    )
    for malformed_gateway_field in malformed_gateway_fields:
        malformed_gateway_event = log_streams._redacted_log_event(
            "gateway",
            json.dumps(
                {
                    "event_name": "http.edge.request.completed",
                    "direction": "edge",
                    "http_method": "GET",
                    "route_class": "workbench",
                    "status": 200,
                    "duration": 0.001,
                    "bytes_read": 0,
                    "size": 0,
                    "msg": "handled request",
                    **malformed_gateway_field,
                }
            ),
            docker_timestamp=_DOCKER_TIMESTAMP,
            release_id=_LOG_RELEASE_ID,
            trace_id=None,
        )
        assert malformed_gateway_event is not None
        assert malformed_gateway_event["event"] == {"message": "handled request"}

    structured_gateway_message = log_streams._redacted_log_event(
        "gateway",
        json.dumps({"msg": {"path": "C:/runtime/gateway.json", "values": [1, 2]}}),
        docker_timestamp=_DOCKER_TIMESTAMP,
        release_id=_LOG_RELEASE_ID,
        trace_id=None,
    )
    assert structured_gateway_message is not None
    assert structured_gateway_message["event"] == {"message": '{"path":"C:/runtime/gateway.json","values":[1,2]}'}

    # 这里只验证容量收口算法，不把生产 4 MiB 载荷重复序列化固化为永久性能门禁。
    monkeypatch.setattr(log_streams, "_MAX_LOG_EVENT_BYTES", 16 * 1024)
    long_event = log_streams._redacted_log_event(
        "gateway",
        "x" * (20 * 1024),
        docker_timestamp=_DOCKER_TIMESTAMP,
        release_id=_LOG_RELEASE_ID,
        trace_id=None,
    )
    assert long_event is not None
    assert long_event["truncated"] is True
    message = long_event["event"]
    assert isinstance(message, dict)
    assert len(canonical_json_bytes(long_event)) <= 16 * 1024

    surrogate_event = log_streams._redacted_log_event(
        "backend",
        '{"message":"\\ud800"}',
        docker_timestamp=_DOCKER_TIMESTAMP,
        release_id=_LOG_RELEASE_ID,
        trace_id=None,
    )
    assert surrogate_event is not None
    assert surrogate_event["event"] == {"message": "?"}
    canonical_json_bytes(surrogate_event).decode("utf-8", errors="strict")
    presentation.format_human_log_event(
        surrogate_event,
        display_timezone="Asia/Shanghai",
    ).encode("utf-8", errors="strict")

    shaped_tokens = (
        "aiat_" + "A" * 43,
        "j2ai_itg_" + "B" * 32,
        "ai2business_itg_" + "C" * 32,
    )
    redacted = log_streams._redacted_log_event(
        "gateway",
        " ".join(shaped_tokens),
        docker_timestamp=_DOCKER_TIMESTAMP,
        release_id=_LOG_RELEASE_ID,
        trace_id=None,
    )
    assert redacted is not None
    serialized = json.dumps(redacted, ensure_ascii=False)
    assert "<已脱敏>" in serialized
    assert all(token not in serialized for token in shaped_tokens)

    long_trace = "f" * 64
    traced = log_streams._redacted_log_event(
        "backend",
        json.dumps(
            {
                "timestamp": "2026-07-31T00:00:00Z",
                "level": "INFO",
                "trace_id": long_trace,
                "message": "completed",
            }
        ),
        docker_timestamp=_DOCKER_TIMESTAMP,
        release_id=_LOG_RELEASE_ID,
        trace_id=None,
    )
    assert traced is not None
    traced_event = traced.get("event")
    assert isinstance(traced_event, dict)
    assert traced_event["trace_id"] == long_trace
    assert long_trace in json.dumps(traced, ensure_ascii=False)

    safe_trace = "request:trace-one"
    safe_traced = log_streams._redacted_log_event(
        "backend",
        json.dumps({"trace_id": safe_trace, "message": "completed"}),
        docker_timestamp=_DOCKER_TIMESTAMP,
        release_id=_LOG_RELEASE_ID,
        trace_id=safe_trace,
    )
    assert safe_traced is not None
    assert safe_traced["event"] == {
        "trace_id": safe_trace,
        "message": "completed",
    }

    generic_observation = log_streams._redacted_log_event(
        "backend",
        json.dumps(
            {
                "trace_id": safe_trace,
                "span_id": "spn_generic_observation",
                "event_name": "model.generation.completed",
                "operation_kind": "model.generation",
                "status": "degraded",
                "model_role": "conversation_chat",
                "outcome_reason": "degraded",
                "attempt_count": 1,
                "conversation_id": "conv_must_not_escape",
                "input_hash": "inh_must_not_escape",
                "message": "运行事件",
            }
        ),
        docker_timestamp=_DOCKER_TIMESTAMP,
        release_id=_LOG_RELEASE_ID,
        trace_id=safe_trace,
    )
    assert generic_observation is not None
    assert generic_observation["event"] == {
        "trace_id": safe_trace,
        "span_id": "spn_generic_observation",
        "event_name": "model.generation.completed",
        "operation_kind": "model.generation",
        "status": "degraded",
        "model_role": "conversation_chat",
        "outcome_reason": "degraded",
        "attempt_count": 1,
        "conversation_id": "conv_must_not_escape",
        "input_hash": "inh_must_not_escape",
        "message": "运行事件",
    }

    generic_rejected_status = log_streams._redacted_log_event(
        "backend",
        json.dumps(
            {
                "trace_id": safe_trace,
                "span_id": "spn_generic_rejected",
                "event_name": "model.generation.completed",
                "operation_kind": "model.generation",
                "status": "rejected",
                "failure_stage": "application",
                "failure_reason": "material_blocked",
                "message": "运行事件",
            }
        ),
        docker_timestamp=_DOCKER_TIMESTAMP,
        release_id=_LOG_RELEASE_ID,
        trace_id=safe_trace,
    )
    assert generic_rejected_status is not None
    assert generic_rejected_status["event"] == {
        "trace_id": safe_trace,
        "span_id": "spn_generic_rejected",
        "event_name": "model.generation.completed",
        "operation_kind": "model.generation",
        "status": "rejected",
        "failure_stage": "application",
        "failure_reason": "material_blocked",
        "message": "运行事件",
    }

    generic_worker_failure = log_streams._redacted_log_event(
        "backend",
        json.dumps(
            {
                "trace_id": safe_trace,
                "operation_id": "spn_worker_failure",
                "event_name": "message.execution.completed",
                "status": "failed",
                "context": {
                    "operation_kind": "message.execution",
                    "failure_stage": "unhandled_exception",
                    "failure_reason": "unexpected_exception",
                },
                "exception": {
                    "exception_type": "builtins.RuntimeError",
                    "message": "authority failed",
                    "traceback": "Traceback at C:/app/auth.py:17",
                },
                "message": "后台消息处理失败",
            }
        ),
        docker_timestamp=_DOCKER_TIMESTAMP,
        release_id=_LOG_RELEASE_ID,
        trace_id=safe_trace,
    )
    assert generic_worker_failure is not None
    generic_worker_event = generic_worker_failure["event"]
    assert isinstance(generic_worker_event, Mapping)
    assert generic_worker_event["context"]["failure_stage"] == "unhandled_exception"
    assert generic_worker_event["exception"]["traceback"] == "Traceback at C:/app/auth.py:17"

    typed_projection = log_streams._redacted_log_event(
        "backend",
        json.dumps(
            {
                "trace_id": safe_trace,
                "span_id": "spn_projection",
                "message": "HTTP 调用结束",
                "direction": "server",
                "status": "forged",
                "failure_stage": "arbitrary_stage",
                "operation_group": "unknown_group",
                "request_bytes": 7,
                "request_body_complete": True,
                "authorization": _REDACTION_TEST_CREDENTIAL,
                "request": {"path": "/must/not/escape"},
            }
        ),
        docker_timestamp=_DOCKER_TIMESTAMP,
        release_id=_LOG_RELEASE_ID,
        trace_id=safe_trace,
    )
    assert typed_projection is not None
    typed_event = typed_projection["event"]
    assert isinstance(typed_event, Mapping)
    assert typed_event["status"] == "forged"
    assert typed_event["request"] == {"path": "/must/not/escape"}
    assert typed_event["authorization"] == "<已脱敏>"
    typed_serialized = json.dumps(typed_projection, ensure_ascii=False)
    assert _REDACTION_TEST_CREDENTIAL not in typed_serialized
    assert "/must/not/escape" in typed_serialized

    contradictory_lifecycle = log_streams._redacted_log_event(
        "backend",
        json.dumps(
            {
                "trace_id": safe_trace,
                "span_id": "spn_contradictory",
                "message": "HTTP 调用结束",
                "event_name": "http.server.request.started",
                "direction": "client",
                "status": "success",
                "http_status": 200,
                "failure_stage": "application",
                "http_method": "POST",
                "operation_id": "aiBusinessReadIdentityContext",
                "operation_group": "identity_access",
                "parent_span_id": "spn_parent",
                "exception": {
                    "exception_type": "builtins.RuntimeError",
                    "message": "contradictory",
                    "traceback": "Traceback at C:/app/middleware.py:10",
                },
            }
        ),
        docker_timestamp=_DOCKER_TIMESTAMP,
        release_id=_LOG_RELEASE_ID,
        trace_id=safe_trace,
    )
    assert contradictory_lifecycle is not None
    contradictory_event = contradictory_lifecycle["event"]
    assert isinstance(contradictory_event, Mapping)
    assert contradictory_event["failure_stage"] == "application"
    assert contradictory_event["exception"]["traceback"] == "Traceback at C:/app/middleware.py:10"

    oversized_structured = log_streams._redacted_log_event(
        "backend",
        json.dumps(
            {
                "timestamp": "2026-07-31T00:00:00Z",
                "level": "ERROR",
                "trace_id": safe_trace,
                "message": "x" * (20 * 1024),
            }
        ),
        docker_timestamp=_DOCKER_TIMESTAMP,
        release_id=_LOG_RELEASE_ID,
        trace_id=safe_trace,
    )
    assert oversized_structured is not None
    oversized_event = oversized_structured["event"]
    assert isinstance(oversized_event, dict)
    assert oversized_event["timestamp"] == "2026-07-31T00:00:00Z"
    assert oversized_event["level"] == "error"
    assert oversized_event["trace_id"] == safe_trace
    assert oversized_structured["truncated"] is True
    assert len(canonical_json_bytes(oversized_structured)) <= 16 * 1024

    deeply_nested = '{"message":' + "[" * 1500 + "0" + "]" * 1500 + "}"
    malformed = log_streams._redacted_log_event(
        "backend",
        deeply_nested,
        docker_timestamp=_DOCKER_TIMESTAMP,
        release_id=_LOG_RELEASE_ID,
        trace_id=None,
    )
    assert malformed is not None
    assert len(canonical_json_bytes(malformed)) <= 16 * 1024

    compound_message = log_streams._redacted_log_event(
        "backend",
        json.dumps({"message": {"token": _REDACTION_TEST_CREDENTIAL}}),
        docker_timestamp=_DOCKER_TIMESTAMP,
        release_id=_LOG_RELEASE_ID,
        trace_id=None,
    )
    assert compound_message is not None
    assert compound_message["event"] == {"message": "<缺少消息字段>"}
    assert _REDACTION_TEST_CREDENTIAL not in json.dumps(compound_message)

    missing_message = log_streams._redacted_log_event(
        "backend",
        json.dumps({"level": 7, "logger": None}),
        docker_timestamp=_DOCKER_TIMESTAMP,
        release_id=_LOG_RELEASE_ID,
        trace_id=None,
    )
    assert missing_message is not None
    assert missing_message["event"] == {"message": "<缺少消息字段>"}
    assert "【未分级】【原始输出】 服务=后端（backend） <缺少消息字段>" in presentation.format_human_log_event(
        missing_message,
        display_timezone="Asia/Shanghai",
    )


@pytest.mark.parametrize("follow", (False, True))
@pytest.mark.parametrize(
    ("raw_roles", "trace_id", "expected_code"),
    (
        ((), None, "LOG_SERVICE_INVALID"),
        (("backend", "backend"), None, "LOG_SERVICE_INVALID"),
        (("all",), None, "LOG_SERVICE_INVALID"),
    ),
)
def test_log_entrypoints_close_roles_before_container_or_process_side_effects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    follow: bool,
    raw_roles: tuple[str, ...],
    trace_id: str | None,
    expected_code: str,
) -> None:
    """空、重复及伪职责必须在容器查询与进程启动前失败。"""

    context = _context(tmp_path)
    runner = RecordingRunner(lambda command: pytest.fail(f"unexpected command: {command!r}"))
    monkeypatch.setattr(
        operator,
        "_resolve_container",
        lambda *_args: pytest.fail("日志职责未闭合前不得解析容器"),
    )
    monkeypatch.setattr(
        log_streams,
        "_open_docker_log_process",
        lambda *_args: pytest.fail("日志职责未闭合前不得启动进程"),
    )
    # 负向类型测试：把空、重复或伪职责元组原样送入运行时角色闭集验证。
    roles = cast("tuple[DeploymentServiceRole, ...]", raw_roles)

    with pytest.raises(DeploymentControlError) as captured:
        if follow:
            stream = operator.follow_log_events(
                context,
                runner=runner,
                roles=roles,
                trace_id=trace_id,
            )
            try:
                next(stream)
            finally:
                stream.close()
        else:
            _finite_log_events(
                context,
                runner=runner,
                roles=roles,
                trace_id=trace_id,
            )

    assert _diagnostic_code(captured) == expected_code
    assert runner.commands == []


def test_service_status_keeps_runtime_evidence_when_logging_query_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """日志配置查询失败不得把已经精确解析的运行容器伪报为不存在。"""

    context = _context(tmp_path)
    monkeypatch.setattr(
        operator,
        "_resolve_container",
        lambda _context, role, _runner: operator.ResolvedContainer(
            role=role,
            container_id="a" * 64,
            public_runtime={
                "present": True,
                "running": True,
                "restart_count": 0,
                **({"health": "healthy"} if role == "backend" else {}),
            },
        ),
    )

    def logging_failure(*_args: object) -> Mapping[str, object]:
        """模拟容器已解析后日志配置查询失败。"""

        raise control_diagnostics.control_error(
            "LOGGING_CONFIG_INVALID",
            "logging",
            "invalid",
            "repair",
        )

    monkeypatch.setattr(
        operator,
        "_logging_status",
        logging_failure,
    )

    services, issues = operator._service_statuses(
        context,
        RecordingRunner(lambda command: CompletedCommand(command, 0, "", "")),
    )

    assert services["backend"] == {
        "present": True,
        "running": True,
        "health": "healthy",
        "restart_count": 0,
        "logging": {
            "expected": BACKEND_DEPLOYMENT_LOG_SPEC.compose_projection(),
            "actual": None,
            "compliant": None,
            "code": "LOGGING_CONFIG_INVALID",
        },
    }
    assert issues == [
        {"code": "LOGGING_CONFIG_INVALID", "component": "backend"},
        {"code": "LOGGING_CONFIG_INVALID", "component": "gateway"},
    ]


def test_service_status_projects_health_and_restart_anomalies(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """状态问题清单必须覆盖已解析容器的健康与重启漂移。"""

    def resolve(
        _context: operator.OperatorContext,
        role: DeploymentServiceRole,
        _runner: RecordingRunner,
    ) -> operator.ResolvedContainer:
        runtime: dict[str, object] = {
            "present": True,
            "running": role == "backend",
            "restart_count": 2 if role == "backend" else -1,
        }
        if role == "backend":
            runtime["health"] = "unhealthy"
        return operator.ResolvedContainer(
            role=role,
            container_id="a" * 64,
            public_runtime=runtime,
        )

    monkeypatch.setattr(operator, "_resolve_container", resolve)
    monkeypatch.setattr(
        operator,
        "_logging_status",
        lambda *_args: {"compliant": True, "code": None},
    )

    _services, issues = operator._service_statuses(
        _context(tmp_path),
        RecordingRunner(lambda command: CompletedCommand(command, 0, "", "")),
    )

    assert issues == [
        {"code": "SERVICE_UNHEALTHY", "component": "backend"},
        {"code": "SERVICE_RESTART_DETECTED", "component": "backend"},
        {"code": "SERVICE_UNHEALTHY", "component": "gateway"},
        {"code": "RESTART_COUNT_INVALID", "component": "gateway"},
    ]


def test_logging_status_redacts_untrusted_driver_and_registered_option_values() -> None:
    """日志策略漂移投影不得借 Docker 字段回显 endpoint 或凭据。"""

    container = operator.ResolvedContainer(
        role="backend",
        container_id="b" * 64,
        public_runtime={},
    )
    runner = RecordingRunner(
        lambda command: CompletedCommand(
            command,
            0,
            json.dumps(
                [{"HostConfig": {"LogConfig": {
                    "Type": "https://logging.internal.invalid",
                    "Config": {
                        "max-size": (f"Authorization: Bearer {_REDACTION_TEST_CREDENTIAL}"),
                        "max-file": "5",
                        "compress": "true",
                        "endpoint": "https://another.internal.invalid",
                    },
                }}}]
            ),
            "",
        )
    )

    status = operator._logging_status(container, runner)

    assert status["compliant"] is False
    assert status["code"] == "LOGGING_POLICY_DRIFT"
    serialized = json.dumps(status, ensure_ascii=False)
    assert "<已脱敏>" in serialized
    assert "must-not-survive" not in serialized
    assert "https://logging.internal.invalid" in serialized
    assert "endpoint" not in serialized


def test_finite_logs_order_merged_pipe_records_by_docker_timestamp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """有限日志应按 Docker UTC 时间整理已在进程边界合并的输出。"""

    context = _context(tmp_path)
    container_id = "b" * 64
    monkeypatch.setattr(
        operator,
        "_resolve_container",
        lambda _context, role, _runner: operator.ResolvedContainer(
            role=role,
            container_id=container_id,
            public_runtime={"running": True},
        ),
    )
    expected = DEPLOYMENT_LOG_SPEC.compose_projection()
    log_commands, _processes = _install_binary_log_processes(
        monkeypatch,
        (b"2026-07-31T00:00:01Z earlier\n" b"2026-07-31T00:00:02.000000000Z later\n"),
    )

    def handle(command: tuple[str, ...]) -> CompletedCommand:
        if command[:3] == ("docker", "container", "inspect"):
            return CompletedCommand(
                command,
                0,
                json.dumps([
                    {"HostConfig": {"LogConfig": {"Type": expected["driver"], "Config": expected["options"]}}}
                ]),
                "",
            )
        raise AssertionError(command)

    events = _finite_log_events(
        context,
        runner=RecordingRunner(handle),
        roles=("gateway",),
    )

    assert [event["event"] for event in events] == [
        {"message": "earlier"},
        {"message": "later"},
    ]
    assert [event["docker_timestamp"] for event in events] == [
        "2026-07-31T00:00:01.000000000Z",
        "2026-07-31T00:00:02.000000000Z",
    ]
    assert len(log_commands) == 1


def test_follow_logs_yield_flushed_real_pipe_line_before_process_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """持续日志必须在真实子进程仍存活时立即交付已 flush 的短行，并在关闭后回收进程。"""

    context = _context(tmp_path)
    process = subprocess.Popen(  # noqa: S603 - 测试仅启动当前受控 Python 解释器。
        (
            sys.executable,
            "-S",
            "-c",
            (
                "import sys,time; assert sys.flags.no_site; "
                f"sys.stdout.buffer.write(b'{_DOCKER_TIMESTAMP} gateway-live\\n'); "
                "sys.stdout.buffer.flush(); time.sleep(5)"
            ),
        ),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        bufsize=0,
    )
    monkeypatch.setattr(
        operator,
        "_resolve_container",
        lambda _context, role, _runner: operator.ResolvedContainer(
            role=role,
            container_id="a" * 64,
            public_runtime={"present": True, "running": True, "restart_count": 0},
        ),
    )
    monkeypatch.setattr(
        operator,
        "_logging_status",
        lambda *_args: {"actual": {"driver": "local"}, "compliant": True},
    )
    monkeypatch.setattr(log_streams, "_open_docker_log_process", lambda *_args: process)
    stream = operator.follow_log_events(
        context,
        runner=RecordingRunner(lambda command: CompletedCommand(command, 0, "", "")),
        roles=("gateway",),
        tail=1,
    )
    started = time.monotonic()
    try:
        event = next(stream)
        elapsed = time.monotonic() - started
        process_was_running = process.poll() is None
    finally:
        stream.close()

    assert event["docker_timestamp"] == _DOCKER_TIMESTAMP
    assert event["event"] == {"message": "gateway-live"}
    assert elapsed < 2.5
    assert process_was_running is True
    assert process.poll() is not None


def test_docker_log_process_uses_one_binary_merged_pipe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Docker CLI 的 stdout/stderr 必须在子进程边界合并后再增量读取。"""

    captured: dict[str, object] = {}
    process = _BinaryLogProcess(b"")

    def launch(
        command: Sequence[str],
        **kwargs: object,
    ) -> subprocess.Popen[bytes]:
        captured["command"] = tuple(command)
        captured.update(kwargs)
        # 故障注入替身：最小进程记录 Popen 参数并提供合并二进制管道，无需启动 Docker。
        return cast("subprocess.Popen[bytes]", process)

    monkeypatch.setattr(subprocess, "Popen", launch)
    trusted_docker = Path(Path.cwd().anchor) / "trusted/docker"
    monkeypatch.setattr(
        log_streams,
        "resolve_host_control_executable",
        lambda _environment, _executable: trusted_docker,
    )
    command = (
        "docker",
        "logs",
        "--timestamps",
        "--tail",
        "1",
        "a" * 64,
    )

    opened = log_streams._open_docker_log_process(
        "backend",
        command,
        TEST_CONTROL_ENVIRONMENT,
    )
    opened_object: object = opened
    assert opened_object is process
    assert captured["command"] == (trusted_docker.as_posix(), *command[1:])
    assert captured["stdout"] == subprocess.PIPE
    assert captured["stderr"] == subprocess.STDOUT
    assert captured["bufsize"] == 0
    assert captured["env"] == TEST_CONTROL_ENVIRONMENT
    assert captured["text"] is False
    assert captured["shell"] is False


def test_docker_log_process_rejects_untrusted_cli_before_popen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """直连日志路径也必须在创建进程前消费同一宿主 executable 信任边界。"""

    monkeypatch.setattr(
        log_streams,
        "resolve_host_control_executable",
        lambda *_args: (_ for _ in ()).throw(
            EdgeSecurityError(
                "untrusted",
                diagnostic_paths=("/usr/local/bin/docker",),
            )
        ),
    )
    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda *_args, **_kwargs: pytest.fail("untrusted executable reached Popen"),
    )

    with pytest.raises(DeploymentControlError) as captured:
        log_streams._open_docker_log_process(
            "backend",
            ("docker", "logs", "--tail", "1", "a" * 64),
            TEST_CONTROL_ENVIRONMENT,
        )

    assert _diagnostic_code(captured) == "CONTROL_EXECUTABLE_UNTRUSTED"
    assert str(captured.value) == "Docker CLI 不能证明来自 root 独占的登记 PATH"
    assert captured.value.human_locations == ("/usr/local/bin/docker",)


@pytest.mark.parametrize("payload", (
    pytest.param(b"2026-07-31T00:00:00Z " + b"x" * 256, id="unterminated-line"),
    pytest.param(b"2026-07-31T00:00:00Z message\n" * 2, id="more-than-tail"),
))
def test_finite_logs_stop_source_when_a_raw_limit_is_exceeded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, payload: bytes,
) -> None:
    """单行超出字节预算或容器返回的行数超过 tail 时，结束读取并回收进程。"""

    context = _context(tmp_path)
    monkeypatch.setattr(log_streams, "_MAX_RAW_LOG_LINE_BYTES", 128)
    monkeypatch.setattr(
        operator,
        "_resolve_container",
        lambda _context, role, _runner: operator.ResolvedContainer(
            role,
            "d" * 64,
            {},
        ),
    )
    expected = DEPLOYMENT_LOG_SPEC.compose_projection()
    _commands, processes = _install_binary_log_processes(monkeypatch, payload)
    runner = RecordingRunner(
        lambda command: CompletedCommand(
            command,
            0,
            json.dumps([{"HostConfig": {"LogConfig": {"Type": expected["driver"], "Config": expected["options"]}}}]),
            "",
        )
    )

    with pytest.raises(DeploymentControlError) as captured:
        _finite_log_events(context, runner=runner, roles=("backend",), tail=1)

    assert _diagnostic_code(captured) == "DOCKER_LOG_RAW_LIMIT_EXCEEDED"
    assert processes[0].stdout.closed is True


def test_raw_log_reader_enforces_total_bytes_across_complete_lines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """许多短行也不得绕过单次日志命令的原始总字节上限。"""

    monkeypatch.setattr(log_streams, "_MAX_RAW_LOG_TOTAL_BYTES", 100)
    state = log_streams.LogLineBuffer(role="backend")
    line = b"2026-07-31T00:00:00Z message\n"

    assert len(state.feed(line)) == 1
    assert len(state.feed(line)) == 1
    assert len(state.feed(line)) == 1
    with pytest.raises(DeploymentControlError) as captured:
        state.feed(line)

    assert _diagnostic_code(captured) == "DOCKER_LOG_RAW_LIMIT_EXCEEDED"


def test_raw_log_reader_shares_total_budget_across_services() -> None:
    """多服务有限读取共用一个总预算，不能各自获得完整 512 MiB。"""

    budget = log_streams._RawLogBudget(maximum_bytes=70)
    backend = log_streams.LogLineBuffer(
        role="backend",
        maximum_total_bytes=None,
        shared_budget=budget,
    )
    gateway = log_streams.LogLineBuffer(
        role="gateway",
        maximum_total_bytes=None,
        shared_budget=budget,
    )
    line = b"2026-07-31T00:00:00Z message\n"

    assert len(backend.feed(line)) == 1
    assert len(gateway.feed(line)) == 1
    with pytest.raises(DeploymentControlError) as captured:
        backend.feed(line)

    assert _diagnostic_code(captured) == "DOCKER_LOG_RAW_LIMIT_EXCEEDED"


def test_follow_log_generator_close_terminates_blocked_docker_process(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """跟随日志不套用有限总量预算，调用方中断后必须终止 Docker CLI。"""

    class BlockingStream:
        """首行后阻塞，直到进程终止释放读取。"""

        def __init__(self) -> None:
            self.released = threading.Event()
            self.first = True
            self.closed = False

        def read(self, _size: int) -> bytes:
            if self.first:
                self.first = False
                return b"2026-07-31T00:00:00.000000000Z following\n"
            self.released.wait(timeout=5)
            return b""

        def close(self) -> None:
            self.closed = True
            self.released.set()

    class FollowingProcess:
        """终止前保持运行的日志进程替身。"""

        def __init__(self) -> None:
            self.stdout = BlockingStream()
            self.returncode: int | None = None
            self.terminated = False

        def poll(self) -> int | None:
            return self.returncode

        def wait(self, timeout: float | None = None) -> int:
            _ = timeout
            return 0 if self.returncode is None else self.returncode

        def terminate(self) -> None:
            self.terminated = True
            self.returncode = 0
            self.stdout.released.set()

        def kill(self) -> None:
            self.terminate()

    context = _context(tmp_path)
    monkeypatch.setattr(log_streams, "_MAX_RAW_LOG_TOTAL_BYTES", 8)
    monkeypatch.setattr(
        operator,
        "_resolve_container",
        lambda _context, role, _runner: operator.ResolvedContainer(
            role,
            "e" * 64,
            {},
        ),
    )
    expected = DEPLOYMENT_LOG_SPEC.compose_projection()
    runner = RecordingRunner(
        lambda command: CompletedCommand(
            command,
            0,
            json.dumps([{"HostConfig": {"LogConfig": {"Type": expected["driver"], "Config": expected["options"]}}}]),
            "",
        )
    )
    process = FollowingProcess()
    # 故障注入替身：持续日志进程只实现被测终止、等待和二进制管道协议。
    process_boundary = cast(subprocess.Popen[bytes], process)
    monkeypatch.setattr(
        log_streams,
        "_open_docker_log_process",
        lambda _role, _command, _control_environment: process_boundary,
    )
    events = operator.follow_log_events(
        context,
        runner=runner,
        roles=("gateway",),
    )

    first_event = next(events)
    assert first_event["event"] == {"message": "following"}
    assert first_event["docker_timestamp"] == _DOCKER_TIMESTAMP
    events.close()

    assert process.terminated is True
    assert process.stdout.closed is True


def test_support_item_budget_selects_newest_suffix_in_linear_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """支持包日志裁剪应逐项编码一次并保留可完整容纳的最新连续后缀。"""

    real_encoder = canonical_json_bytes
    calls = 0

    def counting_encoder(value: object) -> bytes:
        nonlocal calls
        calls += 1
        return real_encoder(value)

    monkeypatch.setattr(json_contract, "canonical_json_bytes", counting_encoder)
    values: list[object] = [{"event": index} for index in range(1000)]
    newest = json_contract.newest_json_items_within(
        values,
        maximum_bytes=len(real_encoder(values[-10:])),
    )

    assert newest == values[-10:]
    assert calls <= len(values)


def test_support_trace_budget_keeps_latest_complete_events_and_marks_partial() -> None:
    """trace 成员超限时应保留可装入的最新完整事件，而不是丢弃整份证据。"""

    events: list[object] = [
        {"occurred_at": f"2026-08-11T11:0{index}:00Z", "details": {"body": "x" * 512}} for index in range(3)
    ]
    snapshot: dict[str, object] = {
        "schema": operator.EVIDENCE_QUERY_SCHEMA,
        "collection_id": "evc_support_budget",
        "completeness": {
            "collection_status": "complete",
            "emission_guarantee": "best_effort",
            "reasons": [],
        },
        "events": events,
    }
    partial_shape = {
        **snapshot,
        "completeness": {
            "collection_status": "partial",
            "emission_guarantee": "best_effort",
            "reasons": ["EVIDENCE_RESULT_TRUNCATED"],
        },
        "events": [],
    }
    maximum_bytes = len(canonical_json_bytes(partial_shape)) + len(canonical_json_bytes(events[-1]))

    bounded = operator._bounded_trace_evidence_snapshot(snapshot, maximum_bytes=maximum_bytes)

    assert isinstance(bounded, Mapping)
    assert bounded["events"] == events[-1:]
    completeness = bounded["completeness"]
    assert isinstance(completeness, Mapping)
    assert completeness["collection_status"] == "partial"
    assert completeness["reasons"] == ["EVIDENCE_RESULT_TRUNCATED"]
    assert len(canonical_json_bytes(bounded)) <= maximum_bytes


def test_support_trace_budget_encodes_each_candidate_event_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """完整与 partial 两套元数据预算必须共享一次事件遍历，不能重复编码大正文。"""

    real_encoder = json_contract.canonical_json_bytes
    calls = 0

    def counting_encoder(value: object) -> bytes:
        nonlocal calls
        calls += 1
        return real_encoder(value)

    monkeypatch.setattr(json_contract, "canonical_json_bytes", counting_encoder)
    events: list[object] = [{"details": {"body": "x" * 256}, "order": index} for index in range(20)]
    snapshot: dict[str, object] = {
        "schema": operator.EVIDENCE_QUERY_SCHEMA,
        "completeness": {
            "collection_status": "complete",
            "emission_guarantee": "best_effort",
            "reasons": [],
        },
        "events": events,
    }
    partial_shape = {
        **snapshot,
        "completeness": {
            "collection_status": "partial",
            "emission_guarantee": "best_effort",
            "reasons": ["EVIDENCE_RESULT_TRUNCATED"],
        },
        "events": [],
    }
    maximum_bytes = len(real_encoder(partial_shape)) + len(real_encoder(events[-2:]))

    bounded = operator._bounded_trace_evidence_snapshot(snapshot, maximum_bytes=maximum_bytes)

    assert isinstance(bounded, Mapping)
    assert bounded["events"] == events[-2:]
    assert calls <= len(events)


def test_support_trace_budget_does_not_truncate_exactly_fitting_snapshot() -> None:
    """完整快照恰好装入时不得因 partial 标记自身开销而产生伪截断。"""

    snapshot: dict[str, object] = {
        "schema": operator.EVIDENCE_QUERY_SCHEMA,
        "completeness": {
            "collection_status": "complete",
            "emission_guarantee": "best_effort",
            "reasons": [],
        },
        "events": [{"details": {"body": "x" * 128}}],
    }

    bounded = operator._bounded_trace_evidence_snapshot(
        snapshot,
        maximum_bytes=len(canonical_json_bytes(snapshot)),
    )

    assert bounded is snapshot


def test_history_reads_registered_current_runs_in_descending_order(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """历史按真实时刻倒序，同秒和不同时区不改变顺序，且只遍历登记闭集。"""

    context = _context(tmp_path)
    indexed: dict[str, dict[str, str]] = {
        "plan-a": {"release_id": "release-a"},
        "plan-b": {"release_id": "release-b"},
    }
    runs: dict[Path, dict[str, object]] = {
        context.deployment_layout.run_file("plan-a"): {
            "schema": RUN_SCHEMA,
            "plan_id": "plan-a",
            "status": DeploymentRunStatus.PROMOTED.value,
            "updated_at": "2026-07-31T00:00:00+00:00",
        },
        context.deployment_layout.run_file("plan-b"): {
            "schema": RUN_SCHEMA,
            "plan_id": "plan-b",
            "status": DeploymentRunStatus.PROMOTED.value,
            "updated_at": "2026-07-31T08:00:00.500000+08:00",
        },
    }
    visited: list[Path] = []
    monkeypatch.setattr(control_state, "load_deployment_index", lambda _layout: {"deployments": indexed})

    def load_run(
        path: Path,
        *,
        index_snapshot: control_state.DeploymentIndexSnapshot,
    ) -> tuple[Mapping[str, object], DeploymentLayout, Mapping[str, object]]:
        assert index_snapshot.deployments == indexed
        visited.append(path)
        plan_id = path.stem
        release_id = indexed[plan_id]["release_id"]
        return (
            {"plan_id": plan_id, "release": {"release_id": release_id}},
            context.deployment_layout,
            runs[context.deployment_layout.run_file(plan_id)],
        )

    monkeypatch.setattr(operator, "load_registered_audit_run", load_run)
    document = operator.history_document(context, limit=20)

    deployments = document.get("deployments")
    assert isinstance(deployments, list)
    assert all(isinstance(item, dict) for item in deployments)
    assert [item["plan_id"] for item in deployments if isinstance(item, dict)] == ["plan-b", "plan-a"]
    first, second = deployments
    assert isinstance(first, dict)
    assert isinstance(second, dict)
    assert first["active"] is True
    assert first["updated_at"] == "2026-07-31T00:00:00.500000Z"
    assert second["updated_at"] == "2026-07-31T00:00:00.000000Z"
    assert set(visited) == {
        context.deployment_layout.plan_file("plan-a"),
        context.deployment_layout.plan_file("plan-b"),
    }

    with pytest.raises(DeploymentControlError) as invalid_limit:
        operator.history_document(context, limit=201)
    assert _diagnostic_code(invalid_limit) == "HISTORY_LIMIT_INVALID"

    for invalid_time in ("not-a-time", "0001-01-01T00:00:00+08:00", "9999-12-31T23:59:59-08:00"):
        runs[context.deployment_layout.run_file("plan-b")]["updated_at"] = invalid_time
        with pytest.raises(DeploymentControlError) as invalid_timestamp:
            operator.history_document(context, limit=20)
        assert _diagnostic_code(invalid_timestamp) == "DEPLOYMENT_RUN_TIMESTAMP_INVALID"


@pytest.mark.parametrize("failure_code", ("BACKUP_CATALOG_OPERATION_FAILED", "POSTGRES_BACKUP_BINDING_REQUIRED"))
def test_backup_status_keeps_catalog_failure_as_unknown_counts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_code: str,
) -> None:
    """catalog 或绑定读取失败保留告警与原因，不能伪造已知目录数量。"""

    context = _context(tmp_path)

    def catalog_failure(*_args: object, **_kwargs: object) -> Mapping[str, object]:
        raise control_diagnostics.control_error(
            failure_code,
            "backup catalog",
            "catalog drift",
            "preserve",
        )

    monkeypatch.setattr(
        operator,
        "run_backup_catalog_command",
        catalog_failure,
    )
    issues: list[dict[str, str]] = []
    status_document = operator._backup_catalog_status(
        context,
        RecordingRunner(lambda command: CompletedCommand(command, 0, "", "")),
        issues,
    )
    assert status_document == {
        "available": False,
        "set_count": None,
        "retain_target": 10,
        "anomaly_count": None,
        "code": failure_code,
    }
    assert issues == [{"code": failure_code, "component": "backup"}]
    evaluation = operator._backup_evaluation(status_document)
    assert (evaluation.severity, evaluation.code) == ("warning", failure_code)


@pytest.mark.parametrize(
    "receipt_case", ("valid", "empty", "invalid-digest", "invalid-reference", "foreign-field", "duplicate-key"),
)
def test_backup_catalog_validates_runner_stdout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    receipt_case: str,
) -> None:
    """宿主回执通过严格解析与合同校验；空目录可查询，清理资格由调用者判断。"""
    from deploy import postgres_backup

    context = _context(tmp_path)
    monkeypatch.setattr(operator, "load_application_postgres_binding", lambda _path: SimpleNamespace(
        backup_binding=tmp_path / "backup.json", instance_id="instance-one",
        profiles={"backup": tmp_path / "backup-profile.json"},
    ))
    command = ("backup-cli", "list")
    monkeypatch.setattr(postgres_backup, "managed_backup_command", lambda *_args, **_kwargs: command)
    preview: dict[str, object] = {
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
                "created_at_us": 1785456000000000,
                "manifest_sha256": "b" * 64,
                "verified": False,
            }
        ],
    }
    if receipt_case == "empty":
        preview.update(total_count=0, retain_count=0, retain_refs=[], sets=[])
    elif receipt_case == "invalid-digest":
        preview["catalog_digest"] = None
    elif receipt_case == "invalid-reference":
        preview["retain_refs"] = [None]
    elif receipt_case == "foreign-field":
        preview["credential_path"] = "/root/secret"
    raw = json.dumps(preview)
    if receipt_case == "duplicate-key":
        raw = raw[:-1] + ', "catalog_digest": "' + "a" * 64 + '"}'
    runner = RecordingRunner(lambda args: CompletedCommand(args, 0, raw, ""))
    if receipt_case in {"valid", "empty"}:
        assert operator.run_backup_catalog_command(context, runner=runner, command="list") == preview
    else:
        with pytest.raises(DeploymentControlError) as invalid:
            operator.run_backup_catalog_command(context, runner=runner, command="list")
        assert _diagnostic_code(invalid) == "BACKUP_CATALOG_RESULT_INVALID"
    assert runner.commands == [command]


def test_backup_catalog_rejects_unregistered_command_before_any_side_effect(
    tmp_path: Path,
) -> None:
    """运行时命令漂移必须在读取凭据或调用 runner 前稳定失败。"""

    context = _context(tmp_path)
    runner = RecordingRunner(lambda command: pytest.fail(f"unexpected command: {command!r}"))

    with pytest.raises(DeploymentControlError) as captured:
        construct_untrusted(
            operator.run_backup_catalog_command,
            context,
            runner=runner,
            command="delete-all",
        )
    assert _diagnostic_code(captured) == "BACKUP_CATALOG_COMMAND_INVALID"
    assert runner.commands == []


@pytest.mark.parametrize("failure", (
    "busy", "conflict", "raw", "duplicate-key", "schema", "extra-field", "code-type",
    "code-namespace", "code-unicode", "code-length", "stdout-truncated", "stderr-truncated",
))
def test_backup_catalog_preserves_only_complete_structured_failure_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    """失败回执仅公开完整的固定分类，私有原文、字段漂移和截断输出均不透传。"""
    from deploy import postgres_backup

    context = operator.OperatorContext(REPOSITORY_ROOT, tmp_path / "profile", {},
                                       DeploymentLayout(tmp_path / "deployments"), tmp_path, None)
    monkeypatch.setattr(operator, "load_application_postgres_binding", lambda _path: SimpleNamespace(
        backup_binding=tmp_path / "backup.json", instance_id="instance-one",
        profiles={"backup": tmp_path / "backup-profile.json"},
    ))
    command = ("backup-cli", "list")
    monkeypatch.setattr(postgres_backup, "managed_backup_command", lambda *_args, **_kwargs: command)
    document: dict[str, object] = {
        "schema": "lyraflockPostgresBackupFailure/v1",
        "code": "postgres_backup_catalog_conflict" if failure == "conflict" else "postgres_backup_operation_busy",
    }
    if failure == "schema":
        document["schema"] = "unrelated"
    elif failure == "extra-field":
        document["details"] = "PRIVATE_SENTINEL"
    elif failure.startswith("code-"):
        document["code"] = {
            "code-type": 1, "code-namespace": "private_sentinel",
            "code-unicode": "postgres_backup_\u00dfusy", "code-length": "postgres_" + "x" * 128,
        }[failure]
    raw = "PRIVATE_SENTINEL" if failure == "raw" else json.dumps(document)
    if failure == "duplicate-key":
        raw = raw[:-1] + ', "code":"postgres_backup_catalog_conflict"}'
    runner = RecordingRunner(lambda args: CompletedCommand(
        args, 1, "", raw, failure == "stdout-truncated", failure == "stderr-truncated",
    ))
    with pytest.raises(DeploymentControlError) as caught:
        operator.run_backup_catalog_command(context, runner=runner, command="list")
    expected = {
        "busy": "POSTGRES_BACKUP_OPERATION_BUSY", "conflict": "POSTGRES_BACKUP_CATALOG_CONFLICT",
    }.get(failure, "BACKUP_CATALOG_OPERATION_FAILED")
    assert _diagnostic_code(caught) == expected
    assert "PRIVATE_SENTINEL" not in json.dumps([item.as_dict() for item in caught.value.diagnostics])
    assert runner.commands == [command]


@pytest.mark.parametrize("use_snapshot", (False, True), ids=("independent", "snapshot"))
def test_storage_schema_status_uses_release_identity_contract_and_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    use_snapshot: bool,
) -> None:
    """独立查询与同次快照展示完整登记域，只比较发布清单明示的版本。"""

    from agent_contracts.deployment.runtime_layout import LOCAL_STATE_PATH
    from agent_contracts.deployment.storage.generation import (
        StorageGenerationBindingProjection,
        StorageGenerationStateProjection,
        StoragePhase,
    )

    context = _context(tmp_path)
    physical_schemas: dict[str, dict[str, int | str]] = {
        domain: {"schema_version": version, "schema_fingerprint": "a" * 64, "catalog_fingerprint": "b" * 64}
        for domain, version in {"wb_identity": IDENTITY_SCHEMA_VERSION, "wb_upload": UPLOAD_SCHEMA_VERSION,
                               "wb_ocr": OCR_SCHEMA_VERSION, "app_core": CONVERSATION_SCHEMA_VERSION,
                                "app_ops": 1}.items()
    }
    active = StorageGenerationBindingProjection(
        "generation-a", "instance-a", "database-a", "production", "empty", None, physical_schemas,
    )
    projection = StorageGenerationStateProjection(1, StoragePhase.ACTIVE, None, active)
    monkeypatch.setattr(operator, "read_storage_generation_state_projection", lambda _root: projection)
    monkeypatch.setattr(operator, "load_application_postgres_binding", lambda _path: SimpleNamespace(
        instance_id=active.instance_ref, database_id=active.database_id, storage_generation=active.generation_ref,
    ))
    monkeypatch.setattr(operator, "parse_env_file", lambda *_args, **_kwargs: {
        "LYRAFLOCK_AI_STORAGE_GENERATION": active.generation_ref,
        "AI_APPLICATION_STATE_HOST_DIR": str(context.instance_root / LOCAL_STATE_PATH),
    })
    identity_path = context.source_root / "release" / "current.json"
    identity_path.parent.mkdir(parents=True)
    release = {"module_versions": {
        "identity_schema": IDENTITY_SCHEMA_VERSION, "upload_schema": UPLOAD_SCHEMA_VERSION,
        "ocr_schema": OCR_SCHEMA_VERSION, "conversation_schema": CONVERSATION_SCHEMA_VERSION,
    }}
    identity_path.write_bytes(canonical_json_bytes(release) + b"\n")

    def query() -> Mapping[str, object]:
        return operator.storage_schema_status_document(
            context, status_snapshot={"storage": operator._storage_status(context)} if use_snapshot else None,
        )

    same_schema = query()
    assert same_schema == {
        "schema": "lyraflockDeploymentStorageSchemaStatus/v3",
        "current": physical_schemas,
        "release_versions": {"wb_identity": IDENTITY_SCHEMA_VERSION, "wb_upload": UPLOAD_SCHEMA_VERSION,
                               "wb_ocr": OCR_SCHEMA_VERSION, "app_core": CONVERSATION_SCHEMA_VERSION},
        "release_versions_match": True,
        "catalog_verification": "not_checked",
        "failure_code": None,
    }
    assert operator._storage_status(context)["schemas"] == physical_schemas

    physical_schemas["app_ops"]["schema_version"] = 2
    physical_schemas["app_ops"]["schema_fingerprint"] = "c" * 64
    ops_changed = query()
    current = ops_changed["current"]
    assert isinstance(current, Mapping) and current["app_ops"] == physical_schemas["app_ops"]
    assert ops_changed["release_versions_match"] is True
    assert ops_changed["catalog_verification"] == "not_checked"
    previous = same_schema["current"]
    assert isinstance(previous, Mapping) and previous["app_ops"]["schema_fingerprint"] == "a" * 64
    physical_schemas["app_core"]["schema_version"] = CONVERSATION_SCHEMA_VERSION + 1
    mismatch = query()
    assert mismatch["release_versions_match"] is False
    assert mismatch["failure_code"] == "STORAGE_SCHEMA_MISMATCH"

    identity_path.write_bytes(
        canonical_json_bytes({"module_versions": {"identity_schema": IDENTITY_SCHEMA_VERSION}}) + b"\n"
    )
    unavailable = query()
    assert unavailable["release_versions"] is None
    assert unavailable["release_versions_match"] is False
    assert unavailable["failure_code"] == "STORAGE_SCHEMA_IDENTITY_UNAVAILABLE"

    identity_path.write_bytes(canonical_json_bytes(release) + b"\n")
    projection = StorageGenerationStateProjection(0, StoragePhase.EMPTY, None, None)
    unavailable = query()
    assert unavailable["current"] is None
    assert unavailable["release_versions_match"] is False
    assert unavailable["failure_code"] == "STORAGE_SCHEMA_IDENTITY_UNAVAILABLE"


def test_acl_status_executes_active_release_runtime_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ACL 状态必须调用活动 release 的实际 runtime，而不是只推断 systemd 状态。"""

    context = _context(tmp_path)
    policy = SimpleNamespace(policy=SimpleNamespace(systemd=SimpleNamespace(runtime_source=Path("edge-runtime.py"))))
    monkeypatch.setattr(
        operator,
        "load_release_runtime_policy",
        lambda _root: policy,
    )
    monkeypatch.setattr(
        operator,
        "release_input_path",
        lambda root, _role: root / "runtime-policy.json",
    )
    runner = RecordingRunner(lambda command: CompletedCommand(command, 2, "", ""))

    result = operator._acl_status(context, runner)

    assert result == {"compliant": False, "code": "ACL_DRIFT"}
    assert runner.commands[0][-1] == "acl-check"


def test_operator_promoted_paths_share_audit_identity_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """状态与安装材料不得绕过统一的历史审计记录。"""

    context = _context(tmp_path)
    active_release, plan_id = _bind_active_release_index(context, monkeypatch)
    validated_paths: list[Path] = []

    def reject_invalid_audit(
        path: Path,
    ) -> tuple[dict[str, object], DeploymentLayout, dict[str, object]]:
        validated_paths.append(path)
        raise control_diagnostics.control_error(
            "DEPLOYMENT_AUDIT_IDENTITY_DRIFT",
            "deployment run",
            "历史审计身份不闭合",
            "核对索引、plan 与 run journal",
        )

    monkeypatch.setattr(
        operator,
        "load_registered_audit_run",
        reject_invalid_audit,
    )
    runner = RecordingRunner(lambda command: (_ for _ in ()).throw(AssertionError(command)))

    registration = operator._registration_status(context)
    assert registration["compliant"] is False
    complete, code = operator._registered_release_assets_complete(
        context,
        plan_id=plan_id,
        release_id=active_release.name,
        runner=runner,
    )
    assert complete is False
    assert code == "INSTALLATION_ASSET_QUERY_FAILED"
    assert validated_paths == [
        context.deployment_layout.plan_file(plan_id),
        context.deployment_layout.plan_file(plan_id),
    ]


@pytest.mark.parametrize("continues_verification", (False, True))
def test_registered_release_assets_require_exact_image_roles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, continues_verification: bool,
) -> None:
    """缺少角色时不得查询材料或容器，材料不全时不得启动 Docker 查询。"""

    context = _context(tmp_path)
    run: dict[str, object] = {
        "image_ids": {
            role: f"sha256:{index:064x}" for index, role in enumerate(deployment_image_specs_by_role(), start=1)
        }
    }
    if not continues_verification:
        run["image_ids"] = {"unknown": "sha256:other"}
    monkeypatch.setattr(
        operator,
        "_load_registered_promoted_run",
        lambda *_args, **_kwargs: ({}, run),
    )
    material_queries: list[Path] = []

    def missing_materials(path: Path) -> bool:
        material_queries.append(path)
        return False

    monkeypatch.setattr(operator, "_release_runtime_materials_present", missing_materials)
    runner = RecordingRunner(lambda command: pytest.fail(f"unexpected query: {command!r}"))

    complete, code = operator._registered_release_assets_complete(
        context,
        plan_id="a" * 32,
        release_id="release-a",
        runner=runner,
    )

    assert complete is False
    assert code == (
        "INSTALLATION_RUNTIME_MATERIALS_MISSING" if continues_verification else "INSTALLATION_EVIDENCE_INCOMPLETE"
    )
    assert len(material_queries) == int(continues_verification)
    assert runner.commands == []


@pytest.mark.parametrize("kind", ["install", "foreign", None])
def test_status_requires_the_current_installation_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str | None,
) -> None:
    """状态只承认当前实例的首装记录。"""
    context = _context(tmp_path)
    assert context.active_release is not None
    plan = {"deployment_kind": kind, "release": {"release_id": context.active_release.name}}
    run = {"status": "promoted",
           "deployment_self_check": {"schema": "lyraflockDeploymentSelfCheckBinding/v1", "status": "passed"}}
    monkeypatch.setattr(operator, "_query_audit_run", lambda *_args: (plan, context.deployment_layout, run))
    status = operator._deployment_governance_status(context, {"active_plan_id": "a" * 32})
    assert status["deployment_self_verified"] is (kind == "install")
    assert status["deployment_status"] == ("promoted" if kind == "install" else "unknown")


@pytest.mark.parametrize("active", [False, True])
@pytest.mark.parametrize("complete", [False, True])
def test_installation_status_checks_only_owned_materials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, active: bool, complete: bool,
) -> None:
    """运维检查只查询当前实例的登记镜像和容器。"""
    context = _context(tmp_path)
    assert context.active_release is not None
    checked: list[tuple[str, str]] = []

    def verify(_context: object, *, plan_id: str, release_id: str, runner: object) -> tuple[bool, str]:
        checked.append((plan_id, release_id))
        return complete, "INSTALLATION_ASSETS_COMPLETE" if complete else "INSTALLATION_IMAGE_MISSING"

    monkeypatch.setattr(operator, "_registered_release_assets_complete", verify)
    result = operator._installation_assets_status(
        context, {"active_plan_id": "a" * 32 if active else None},
        runner=RecordingRunner(lambda command: pytest.fail(f"unexpected command: {command!r}")),
    )
    assert checked == ([("a" * 32, context.active_release.name)] if active else [])
    assert result["compliant"] is (active and complete)
    assert operator._installation_assets_evaluation(result).severity == ("ok" if active and complete else "failed")


def test_builder_status_rejects_unclosed_active_promotion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """专用 builder 查询不得从未闭合的活动 plan 旁路读取构建参数。"""

    context = _context(tmp_path)
    _bind_active_release_index(context, monkeypatch)
    monkeypatch.setattr(
        operator,
        "_load_registered_promoted_run",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            control_diagnostics.control_error(
                "PROMOTION_JOURNAL_DRIFT",
                "deployment run",
                "正式事务终态证据不闭合",
                "核对原子 run journal",
            )
        ),
    )
    runner = RecordingRunner(lambda command: CompletedCommand(command, 0, "Total: 0B", ""))

    status = operator._builder_status(context, runner)

    assert status["compliant"] is False
    assert status["code"] == "PROJECT_BUILDER_DRIFT"
    assert runner.commands == []


def test_prebuilt_deployment_skips_host_builder_and_reports_not_applicable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """预制包的运维诊断不要求构建工具，也不把未执行的构建检查写为合规。"""

    context = _context(tmp_path)
    _bind_active_release_index(context, monkeypatch)
    plan = {
        "schema": PACKAGE_PLAN_SCHEMA,
        "package": {"description_sha256": "a" * 64, "payload_digest": "b" * 64, "snapshot_digest": "c" * 64},
        "build": {"prebuilt": {
            role: {"reference": "registry.example/project@sha256:" + "d" * 64,
                   "image_id": "sha256:" + "e" * 64, "archive": f"images/{role}.tar"}
            for role in deployment_image_specs_by_role()
        }},
    }
    monkeypatch.setattr(operator, "_load_registered_promoted_run", lambda *_args, **_kwargs: (plan, {}))
    runner = RecordingRunner(lambda _command: pytest.fail("预制包不得查询宿主构建器"))
    status = operator._builder_status(context, runner)
    assert status == {"status": "not_applicable", "input_kind": "prebuilt_package"}
    snapshot = _healthy_status()
    snapshot["builder"] = status
    result = operator.doctor_document(context, runner=runner, status_snapshot=snapshot)
    assert result["exit_code"] == 0
    checks = result["checks"]
    assert isinstance(checks, list)
    builder = next(check for check in checks if isinstance(check, dict) and check["name"] == "project-builder")
    assert builder["code"] == "PROJECT_BUILDER_NOT_APPLICABLE"
    assert runner.commands == []


def test_rotation_status_uses_registered_backend_and_owned_secret_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """轮换状态按协议激活 CA、按凭据归属检查文件，并使用活动 backend 镜像探测证书。"""

    context = _context(tmp_path)
    assert context.active_release is not None
    environment = DeploymentReleaseLayout(context.active_release).resolved_environment
    environment.parent.mkdir(parents=True, exist_ok=True)
    environment.write_bytes(b"LYRAFLOCK_AI_PORT=8000\n")
    roles = deployment_input_specs_by_role()
    tls_root = tmp_path / "tls"
    secret_root = tmp_path / "shared-secrets"
    bindings = deployment_tls_bindings_by_role()
    for binding in bindings.values():
        material = tls_root / binding.canonical_file_name
        material.parent.mkdir(parents=True, exist_ok=True)
        material.write_text("synthetic", encoding="utf-8")
    public_identity_ipv4 = "198.51.100.30"
    context = dataclasses.replace(
        context,
        profile={
            roles["edge_tls_root"].name: str(tls_root),
            roles["secret_root"].name: str(secret_root),
            roles["public_bindings"].name: '[{"bind_ipv4":"192.0.2.10","port":19081}]',
        },
    )
    monkeypatch.setattr(
        operator,
        "registered_service_runtime_evidence",
        lambda release, role, _runner: (
            {
                "image_id": "sha256:" + "a" * 64,
            }
            if release == context.active_release and role == "backend"
            else pytest.fail("证书状态探针没有使用活动 backend 身份")
        ),
    )
    monkeypatch.setattr(
        operator,
        "load_edge_public_identity",
        lambda *_args, **_kwargs: SimpleNamespace(
            public_ipv4s=(public_identity_ipv4,),
        ),
    )

    container_id = "f" * 64

    def handle(command: tuple[str, ...]) -> CompletedCommand:
        if command[:2] == ("docker", "create"):
            assert not any("site-packages" in argument or "tls_material_status.py" in argument for argument in command)
            assert command.count("--mount") == 2
            assert command[command.index("--user") + 1] == "0:0"
            assert command[command.index("--entrypoint") + 1] == "python"
            assert command[command.index("--cap-add") + 1] == "DAC_READ_SEARCH"
            assert command[command.index("--expected-ipv4") + 1] == public_identity_ipv4
            assert "scripts.operations.runtime.tls_material_status" in command
            assert "sha256:" + "a" * 64 in command
            return CompletedCommand(command, 0, container_id + "\n", "")
        if command[:3] != ("docker", "start", "--attach"):
            assert command[:3] in {("docker", "container", "rm"), ("docker", "container", "ls")}
            return CompletedCommand(command, 0, "", "")
        assert command[-1] == container_id
        return CompletedCommand(
            command,
            0,
            json.dumps(
                {
                    "schema": TLS_MATERIAL_STATUS_SCHEMA,
                    "effective": True,
                    "key_matches": True,
                    "identity_matches": True,
                    "days_remaining": 90,
                }
            ),
            "",
        )

    inspected_secret_paths: list[Path] = []

    def metadata_compliant(path: Path, **_kwargs: object) -> bool:
        if path.parent != tls_root:
            inspected_secret_paths.append(path)
        return True

    monkeypatch.setattr(operator, "_host_file_metadata_compliant", metadata_compliant)
    result = operator.rotation_status_document(context, runner=RecordingRunner(handle))

    certificate = result["certificate"]
    assert isinstance(certificate, Mapping)
    assert certificate["days_remaining"] == 90
    assert inspected_secret_paths == [
        binding.host_path(instance_root=context.instance_root, shared_root=secret_root)
        for binding in DEPLOYMENT_SECRET_BINDINGS
    ]

    def extra_field(command: tuple[str, ...]) -> CompletedCommand:
        if command[:3] != ("docker", "start", "--attach"):
            return handle(command)
        return CompletedCommand(
            command,
            0,
            json.dumps(
                {
                    "schema": TLS_MATERIAL_STATUS_SCHEMA,
                    "effective": True,
                    "key_matches": True,
                    "identity_matches": True,
                    "days_remaining": 90,
                    "unexpected": True,
                }
            ),
            "",
        )

    invalid = operator._certificate_status(
        context,
        RecordingRunner(extra_field),
    )
    assert invalid["valid"] is None
    assert invalid["code"] == "CERTIFICATE_STATUS_UNAVAILABLE"
    assert operator._certificate_evaluation(invalid).severity == "failed"

    def cleanup_unconfirmed(command: tuple[str, ...]) -> CompletedCommand:
        if command[:3] == ("docker", "container", "rm"):
            return CompletedCommand(command, 1, "", "removal failed")
        if command[:3] == ("docker", "container", "ls"):
            return CompletedCommand(command, 0, container_id + "\n", "")
        return handle(command)

    with pytest.raises(TemporaryContainerCleanupError) as cleanup_failure:
        operator.rotation_status_document(context, runner=RecordingRunner(cleanup_unconfirmed))
    assert cleanup_failure.value.container_id == container_id


@pytest.mark.parametrize("collection_failure", (None, "unavailable", "budget", "cleanup"))
def test_status_issue_projection_covers_returned_runtime_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    collection_failure: str | None,
) -> None:
    """已确认漂移与未取得证据都进入问题清单，机器与人工诊断保留同一事实和等级。"""

    monkeypatch.setattr(
        operator,
        "load_release_runtime_policy",
        lambda _root: object(),
    )
    monkeypatch.setattr(
        operator,
        "unit_states",
        lambda _policy, _runner: {"edge.service": "inactive"},
    )
    monkeypatch.setattr(
        operator,
        "_service_statuses",
        lambda _context, _runner: ({"backend": {}, "gateway": {}}, []),
    )
    monkeypatch.setattr(
        operator,
        "_registration_status",
        lambda _context: {
            "compliant": True,
            "run_status": DeploymentRunStatus.PROMOTED.value,
            "code": None,
        },
    )
    monkeypatch.setattr(
        operator,
        "_storage_status",
        lambda _context: {"phase": "prepared", "active": False},
    )
    monkeypatch.setattr(
        operator,
        "_backup_catalog_status",
        lambda _context, _runner, _issues: {
            "set_count": 0,
            "anomaly_count": 0,
        },
    )
    monkeypatch.setattr(
        operator,
        "_certificate_status",
        lambda _context, _runner: {"valid": True, "level": "warning"},
    )
    monkeypatch.setattr(
        operator,
        "_builder_status",
        lambda _context, _runner: {
            "compliant": False,
            "code": "PROJECT_BUILDER_DRIFT",
            "unmanaged_default_cache_query_ok": True,
            "unmanaged_default_cache_warning": True,
        },
    )
    monkeypatch.setattr(
        operator,
        "_shared_network_status",
        lambda _context, _runner: {
            "compliant": False,
            "code": "NETWORK_IDENTITY_DRIFT",
        },
    )
    monkeypatch.setattr(
        operator,
        "_installation_assets_status",
        lambda _context, _registration, *, runner: {
            "compliant": False,
            "code": "INSTALLATION_ASSETS_INCOMPLETE",
        },
    )
    monkeypatch.setattr(
        operator,
        "_acl_status",
        lambda _context, _runner: {"compliant": False, "code": "ACL_DRIFT"},
    )
    monkeypatch.setattr(
        operator,
        "_disk_status",
        lambda _context: {"used_percent": 88.0, "free_bytes": 1},
    )
    cleanup_failure = TemporaryContainerCleanupError("f" * 64)
    if collection_failure:
        def unavailable(context: operator.OperatorContext, *_args: object, **_kwargs: object) -> None:
            if collection_failure == "cleanup":
                raise cleanup_failure
            if collection_failure == "budget":
                assert context.query is not None
                context.query.deadline = time.monotonic() - 1
                context.query.remaining()
            raise OSError("synthetic unavailable collector")

        collectors = (("_certificate_status",) if collection_failure == "cleanup" else (
            "_systemd_status", "_storage_status", "_certificate_status", "_shared_network_status",
            "_installation_assets_status",
        ))
        for name in collectors:
            monkeypatch.setattr(operator, name, unavailable)

    context = _context(tmp_path)
    if collection_failure == "cleanup":
        with pytest.raises(TemporaryContainerCleanupError) as captured:
            operator.status_document(
                context, runner=RecordingRunner(lambda command: CompletedCommand(command, 0, "", "")),
            )
        assert captured.value is cleanup_failure
        return
    status = operator.status_document(
        context,
        runner=RecordingRunner(lambda command: CompletedCommand(command, 0, "", "")),
    )
    if collection_failure:
        diagnosis = operator.doctor_document(
            context, runner=RecordingRunner(lambda command: CompletedCommand(command, 0, "", "")),
            status_snapshot=status,
        )
        check_documents = diagnosis["checks"]
        assert isinstance(check_documents, list)
        checks = {check["name"]: check for check in check_documents}
        issues = status["issues"]
        assert isinstance(issues, list)
        advisories = cli_handlers._human_status_issue_advisories(status, diagnosis)
        by_component = {item["component"]: item for item in advisories}
        for component, check_name, code, absent_field in (
            ("systemd", "systemd", "SYSTEMD_STATUS_UNAVAILABLE", "compliant"),
            ("storage", "storage", "STORAGE_STATUS_INVALID", "active"),
            ("certificate", "certificate", "CERTIFICATE_STATUS_UNAVAILABLE", "public_identity_valid"),
            ("shared_network", "shared-network", "SHARED_NETWORK_STATUS_UNAVAILABLE", "present"),
            ("installation_assets", "installation-assets", "INSTALLATION_ASSET_STATUS_UNAVAILABLE", "compliant"),
        ):
            if collection_failure == "budget":
                code = "STATUS_BUDGET_EXHAUSTED"
            assert {"component": component, "code": code} in issues
            assert checks[check_name]["code"] == code
            assert checks[check_name]["severity"] == by_component[component]["severity"] == "failed"
            assert checks[check_name]["summary"] == by_component[component]["summary"]
            assert "无法" in checks[check_name]["summary"] or "不能" in checks[check_name]["summary"]
            section = status[component]
            assert isinstance(section, Mapping)
            assert section.get(absent_field) is None
        if collection_failure == "budget":
            assert checks["backup"]["code"] == "STATUS_BUDGET_EXHAUSTED"
            assert checks["backup"]["severity"] == "warning"
            assert "不能确定" in checks["backup"]["summary"]
            assert checks["disk"]["code"] == "STATUS_BUDGET_EXHAUSTED"
            assert "不可用" in checks["disk"]["summary"]
        return

    assert status["issues"] == [
        {"code": "PROJECT_BUILDER_DRIFT", "component": "builder"},
        {"code": "SYSTEMD_UNHEALTHY", "component": "systemd"},
        {"code": "STORAGE_UNHEALTHY", "component": "storage"},
        {
            "code": "CERTIFICATE_ATTENTION_REQUIRED",
            "component": "certificate",
        },
        {"code": "NETWORK_IDENTITY_DRIFT", "component": "shared_network"},
        {
            "code": "INSTALLATION_ASSETS_INCOMPLETE",
            "component": "installation_assets",
        },
        {"code": "ACL_DRIFT", "component": "acl"},
        {"code": "DISK_WATERMARK_REACHED", "component": "disk"},
        {"code": "BACKUP_CATALOG_ATTENTION_REQUIRED", "component": "backup"},
        {"code": "UNMANAGED_DEFAULT_BUILDER_CACHE_PRESENT", "component": "builder"},
    ]


@pytest.mark.parametrize("root_state", ("present", "missing", "permission", "not-directory"))
def test_disk_status_samples_target_volumes_and_only_climbs_missing_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_state: str,
) -> None:
    """独立挂载根使用自身水位；未创建路径只回溯缺失项，不掩盖权限或类型故障。"""

    context = operator.OperatorContext(
        source_root=tmp_path,
        profile_path=tmp_path / "production.profile",
        profile={},
        deployment_layout=DeploymentLayout(tmp_path / "releases" / "control"),
        instance_root=tmp_path / "state" / "future" / "instance",
        active_release=None,
    )
    roots = (context.deployment_layout.root, context.instance_root)
    existing = (roots[0].parent, roots[1].parent.parent) if root_state == "missing" else roots
    queried: list[Path] = []
    error = {"permission": PermissionError, "not-directory": NotADirectoryError}.get(root_state)

    def disk_usage(path: Path) -> SimpleNamespace:
        queried.append(path)
        if error is not None:
            raise error("synthetic disk query failure")
        if path == existing[0]:
            return SimpleNamespace(total=100, used=86, free=14)
        if path == existing[1]:
            return SimpleNamespace(total=100, used=98, free=2)
        if root_state == "missing":
            raise FileNotFoundError(path)
        return SimpleNamespace(total=100, used=10, free=90)

    monkeypatch.setattr(shutil, "disk_usage", disk_usage)
    if error is not None:
        with pytest.raises(error):
            operator._disk_status(context)
        assert queried == [roots[0]]
        return

    result = operator._disk_status(context)
    assert result == {"used_percent": 98.0, "free_bytes": 2}
    assert operator._disk_evaluation(result).severity == "failed"
    assert queried == (
        [roots[0], existing[0], roots[1], roots[1].parent, existing[1]]
        if root_state == "missing" else list(roots)
    )


def _healthy_status() -> dict[str, object]:
    """构造 doctor 所需的完整健康状态投影。

    返回:
        dict[str, object]: 使用当前状态 Schema，且所有必需基础设施检查均通过的文档。
    """

    return {
        "schema": operator.STATUS_SCHEMA,
        "deployment_kind": "install",
        "deployment_status": DeploymentRunStatus.PROMOTED.value,
        "deployment_self_verified": True,
        "operational_warning_codes": [],
        "active_release": {"release_id": "release-b"},
        "registration": {
            "compliant": True,
            "run_status": DeploymentRunStatus.PROMOTED.value,
            "code": None,
        },
        "services": {
            "backend": {
                "running": True,
                "health": "healthy",
                "restart_count": 0,
                "logging": {"compliant": True},
            },
            "gateway": {
                "running": True,
                "restart_count": 0,
                "logging": {"compliant": True},
            },
        },
        "systemd": {"compliant": True},
        "acl": {"compliant": True, "code": "ACL_OK"},
        "shared_network": {"compliant": True},
        "storage": {"active": True, "phase": "active"},
        "disk": {"used_percent": 10.0},
        "certificate": {"valid": True, "level": "ok"},
        "backup": {"set_count": 1, "anomaly_count": 0},
        "installation_assets": {"compliant": True, "code": "INSTALLATION_ASSETS_COMPLETE"},
        "builder": {"compliant": True, "unmanaged_default_cache_warning": False},
        "issues": [],
    }


@pytest.mark.parametrize(
    ("mutation", "expected_code"),
    [
        (None, 0),
        ("warning", 1),
        ("restart", 1),
        ("logging-none", 1),
        ("logging-drift", 2),
        ("logging-invalid-code", 2),
        ("registration-not-promoted", 2),
        ("failed", 2),
        ("disk-unavailable", 2),
        ("disk-out-of-range", 2),
    ],
)
def test_doctor_maps_healthy_warning_and_failed_to_fixed_exit_codes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutation: str | None,
    expected_code: int,
) -> None:
    """doctor 的 0/1/2 分级必须由检查严重度稳定决定。"""

    status_document = _healthy_status()
    if mutation == "warning":
        status_document["backup"] = {"set_count": 0, "anomaly_count": 0}
    elif mutation == "registration-not-promoted":
        registration = status_document["registration"]
        assert isinstance(registration, dict)
        registration["run_status"] = DeploymentRunStatus.CANDIDATE_PASSED.value
    elif mutation == "restart":
        services = status_document["services"]
        assert isinstance(services, dict)
        gateway = services["gateway"]
        assert isinstance(gateway, dict)
        gateway["restart_count"] = 1
    elif mutation in {"logging-none", "logging-drift", "logging-invalid-code"}:
        services = status_document["services"]
        assert isinstance(services, dict)
        backend = services["backend"]
        assert isinstance(backend, dict)
        backend["logging"] = {
            "compliant": False,
            "code": (
                "LOGGING_UNAVAILABLE_DRIVER_NONE"
                if mutation == "logging-none"
                else ("not-a-stable-code" if mutation == "logging-invalid-code" else "LOGGING_POLICY_DRIFT")
            ),
        }
    elif mutation == "failed":
        status_document["systemd"] = {"compliant": False}
    elif mutation == "disk-unavailable":
        status_document["disk"] = {
            "available": False,
            "used_percent": None,
        }
    elif mutation == "disk-out-of-range":
        status_document["disk"] = {"used_percent": 10**1000}
    monkeypatch.setattr(operator, "status_document", lambda _context, *, runner: status_document)

    result = operator.doctor_document(
        _context(tmp_path),
        runner=RecordingRunner(lambda command: CompletedCommand(command, 0, "", "")),
    )

    assert result["exit_code"] == expected_code
    assert result["status"] == {0: "healthy", 1: "warning", 2: "unhealthy"}[expected_code]
    if mutation in {"logging-none", "logging-drift", "logging-invalid-code"}:
        checks = result["checks"]
        assert isinstance(checks, list)
        logging_check = next(
            check for check in checks if isinstance(check, dict) and check.get("name") == "logging.backend"
        )
        assert logging_check["severity"] == ("warning" if mutation == "logging-none" else "failed")
        if mutation == "logging-invalid-code":
            assert logging_check["code"] == "LOGGING_POLICY_DRIFT"


@pytest.mark.parametrize(("code", "expected_summary"), (
    ("ACTIVE_RELEASE_UNAVAILABLE", "尚无已安装应用"),
    ("INSTALLATION_REGISTRATION_INVALID", "当前安装登记与实际运行状态不一致"),
    ("INSTALLATION_ASSET_STATUS_UNAVAILABLE", "无法完整读取当前安装材料"),
    ("INSTALLATION_ASSETS_INCOMPLETE", "请核对当前安装的运行材料、镜像和容器身份"),
))
def test_doctor_distinguishes_unavailable_installation_evidence_from_incomplete_assets(
    tmp_path: Path, code: str, expected_summary: str,
) -> None:
    """未取得安装证据与已确认资产不完整保持各自事实，机器和人工使用相同结论与失败等级。"""

    status = _healthy_status()
    status["installation_assets"] = {"compliant": False, "code": code}
    result = operator.doctor_document(
        _context(tmp_path),
        runner=RecordingRunner(lambda command: CompletedCommand(command, 0, "", "")),
        status_snapshot=status,
    )
    checks = result["checks"]
    assert isinstance(checks, list)
    installation = next(
        check for check in checks if isinstance(check, dict) and check.get("name") == "installation-assets"
    )
    assert installation["code"] == code
    assert installation["summary"] == expected_summary
    assert installation["severity"] == "failed"
    assert result["exit_code"] == 2
    assert expected_summary in presentation.render_human_document(CliDocumentResult(operator.DOCTOR_SCHEMA, result))


@pytest.mark.parametrize(
    "mutation",
    (
        "empty-services",
        "missing-backend",
        "extra-service",
        "non-object-service",
        "missing-systemd",
        "missing-issues",
        "unknown-section",
    ),
)
def test_doctor_rejects_unclosed_status_projection_before_checks(
    tmp_path: Path,
    mutation: str,
) -> None:
    """status 顶层或服务闭集不完整时不得继续生成假健康 doctor。"""

    status = _healthy_status()
    services = status["services"]
    assert isinstance(services, dict)
    if mutation == "empty-services":
        status["services"] = {}
    elif mutation == "missing-backend":
        status["services"] = {"gateway": services["gateway"]}
    elif mutation == "extra-service":
        status["services"] = {**services, "all": {}}
    elif mutation == "non-object-service":
        status["services"] = {**services, "backend": []}
    elif mutation == "missing-systemd":
        status.pop("systemd")
    elif mutation == "missing-issues":
        status.pop("issues")
    else:
        status["unknown"] = {}

    with pytest.raises(DeploymentControlError) as captured:
        operator.doctor_document(
            _context(tmp_path),
            runner=RecordingRunner(lambda command: CompletedCommand(command, 0, "", "")),
            status_snapshot=status,
        )

    assert _diagnostic_code(captured) == "STATUS_DOCUMENT_INVALID"


@pytest.mark.parametrize("uncollected", (False, True))
def test_doctor_checks_services_in_contract_order(
    tmp_path: Path,
    uncollected: bool,
) -> None:
    """服务检查保持职责顺序，未采集时派生检查也保留来源码而不伪造配置漂移。"""

    status = _healthy_status()
    services = status["services"]
    assert isinstance(services, dict)
    status["services"] = {
        "gateway": services["gateway"],
        "backend": services["backend"],
    }
    if uncollected:
        status["services"] = {
            role: {"running": None, "collection_status": "not_collected", "code": "STATUS_BUDGET_EXHAUSTED"}
            for role in reversed(DEPLOYMENT_SERVICE_ROLES)
        }

    result = operator.doctor_document(
        _context(tmp_path),
        runner=RecordingRunner(lambda command: CompletedCommand(command, 0, "", "")),
        status_snapshot=status,
    )

    checks = result["checks"]
    assert isinstance(checks, list)
    service_check_names = [
        check["name"]
        for check in checks
        if isinstance(check, dict)
        and isinstance(check.get("name"), str)
        and check["name"].split(".", 1)[0] in {"container", "restart-count", "logging"}
    ]
    assert service_check_names == [
        f"{check_name}.{role}"
        for role in DEPLOYMENT_SERVICE_ROLES
        for check_name in ("container", "restart-count", "logging")
    ]
    if uncollected:
        for check in checks:
            if check["name"] in service_check_names:
                assert check["code"] == "STATUS_BUDGET_EXHAUSTED"
                assert check["severity"] == "failed"
                assert "未取得" in check["summary"]


def test_support_bundle_is_bounded_non_overwriting_and_re_redacts_old_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """支持包只含允许成员，并对旧 journal 摘要再次脱敏。"""

    context = _context(tmp_path)
    _stub_support_bundle_sections(
        monkeypatch,
        status={"schema": operator.STATUS_SCHEMA},
        doctor={"schema": operator.DOCTOR_SCHEMA, "exit_code": 1},
        history={"deployments": [{"plan_id": "plan-a"}]},
        storage_schema={"release_versions_match": True},
        rotation={"credentials": []},
    )
    object_id = "c" * 64
    monkeypatch.setattr(
        operator,
        "load_registered_audit_run",
        lambda _path: (
            {"plan_id": "plan-a"},
            context.deployment_layout,
            {
                "failure_evidence": [
                    {
                        "phase": "candidate",
                        "recorded_at": "2026-08-01T00:00:00Z",
                        "exit_code": 1,
                        "summary": [
                            f"Authorization: Bearer {_REDACTION_TEST_CREDENTIAL} "
                            "https://private.example /root/key " + object_id
                        ],
                    }
                ]
            },
        ),
    )
    output = tmp_path / "support.tar.gz"
    runner = RecordingRunner(lambda command: CompletedCommand(command, 0, "", ""))

    result = operator.support_bundle(context, runner=runner, output=output)

    assert result["created"] is True
    assert result["mode"] == "0600"
    size_bytes = result.get("size_bytes")
    assert isinstance(size_bytes, int)
    assert 0 < size_bytes <= 32 * 1024 * 1024
    if os.name == "posix":
        assert stat.S_IMODE(output.stat().st_mode) == 0o600
    with tarfile.open(output, "r:gz") as archive:
        names = set(archive.getnames())
        assert names == {
            "doctor.json",
            "failure-summaries.json",
            "history.json",
            "evidence/summary.json",
            "manifest.json",
            "storage-schema-status.json",
            "rotation.json",
            "status.json",
        }
        manifest_member = archive.extractfile("manifest.json")
        assert manifest_member is not None
        manifest = json.loads(manifest_member.read())
        contents = "\n".join(
            # 故障注入替身：成员名来自已断言的归档闭集，读取时不会返回空成员。
            archive.extractfile(name).read().decode()  # type: ignore[union-attr]
            for name in sorted(names)
        )
    assert manifest["schema"] == "lyraflockSupportBundle/v3"
    assert manifest["collection_status"] == "complete"
    assert manifest["emission_guarantee"] == "best_effort"
    assert _REDACTION_TEST_CREDENTIAL not in contents
    for private in ("private.example", "/root/key", object_id):
        assert private not in contents

    with pytest.raises(DeploymentControlError) as existing:
        operator.support_bundle(context, runner=runner, output=output)
    assert _diagnostic_code(existing) == "SUPPORT_BUNDLE_OUTPUT_EXISTS"


def test_support_bundle_optional_trace_omits_duplicate_raw_log_members(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """带 trace 的 v3 支持包复用统一 collector，且不恢复重复 logs 成员。"""

    _stub_support_bundle_sections(
        monkeypatch,
        status={"schema": operator.STATUS_SCHEMA},
        doctor={"schema": operator.DOCTOR_SCHEMA},
        history={"deployments": []},
    )
    query_calls = 0

    def collect_trace_snapshot(*_args: object, **kwargs: object) -> Mapping[str, object]:
        """返回一次可同时派生 summary 与 trace 的冻结现场。"""

        nonlocal query_calls
        query_calls += 1
        assert "detail_maximum_bytes" not in kwargs
        return {
            "schema": operator.EVIDENCE_QUERY_SCHEMA,
            "collection_id": "evc_same_support_snapshot",
            "generated_at": "2026-08-11T00:00:00Z",
            "release": None,
            "query": {
                "since": "2026-08-10T23:00:00Z",
                "until": "2026-08-11T00:00:00Z",
                "trace_id": kwargs["trace_id"],
                "limit": kwargs["limit"],
            },
            "completeness": {
                "collection_status": "partial",
                "emission_guarantee": "best_effort",
                "reasons": ["EVIDENCE_RESULT_TRUNCATED"],
            },
            "window_completeness": {
                "collection_status": "complete",
                "emission_guarantee": "best_effort",
                "reasons": [],
            },
            "sources": {
                "account_postgres": {
                    "status": "complete",
                    "code": None,
                    "scanned": 2,
                    "matched": 1,
                    "truncated": False,
                },
                "conversation_postgres": {
                    "status": "complete",
                    "code": None,
                    "scanned": 2,
                    "matched": 1,
                    "truncated": False,
                },
            },
            "window_sources": {
                "account_postgres": {
                    "status": "complete",
                    "code": None,
                    "scanned": 2,
                    "matched": 2,
                    "truncated": False,
                },
                "conversation_postgres": {
                    "status": "complete",
                    "code": None,
                    "scanned": 2,
                    "matched": 2,
                    "truncated": False,
                },
            },
            "aggregates": {"stdout.backend": {"count": 2, "by_kind": {"unregistered.client.input": 2}}},
            "events": [{"kind": "unregistered.client.input", "source": "stdout.backend",
                        "details": {"message": "free-form-support-fixture", "private_key": "private-content"}}],
        }

    monkeypatch.setattr(operator, "evidence_query_document", collect_trace_snapshot)
    monkeypatch.setattr(
        operator,
        "evidence_summary_document",
        lambda *_args, **_kwargs: pytest.fail("带 trace 支持包不得二次采集 summary"),
    )
    output = tmp_path / "trace-support.tar.gz"

    operator.support_bundle(
        _context(tmp_path),
        runner=RecordingRunner(lambda command: CompletedCommand(command, 0, "", "")),
        output=output,
        trace_id="trace-support-one",
        since="1h",
    )

    with tarfile.open(output, "r:gz") as archive:
        names = set(archive.getnames())
        summary_member = archive.extractfile("evidence/summary.json")
        trace_member = archive.extractfile("evidence/trace.json")
        assert summary_member is not None
        assert trace_member is not None
        summary = json.loads(summary_member.read())
        trace = json.loads(trace_member.read())
    assert "evidence/summary.json" in names
    assert "evidence/trace.json" in names
    assert not any(name.startswith("logs/") for name in names)
    assert query_calls == 1
    assert summary["collection_id"] == trace["collection_id"] == "evc_same_support_snapshot"
    assert "trace_id" not in summary["query"]
    assert summary["aggregates"]["stdout.backend"]["count"] == 2
    assert summary["completeness"]["collection_status"] == "complete"
    assert trace["completeness"]["collection_status"] == "partial"
    assert summary["sources"]["account_postgres"]["matched"] == 2
    assert summary["sources"]["conversation_postgres"]["matched"] == 2
    assert trace["sources"]["account_postgres"]["matched"] == 1
    assert trace["sources"]["conversation_postgres"]["matched"] == 1
    assert "events" not in summary
    assert trace["events"] == [{"source": "stdout.backend", "kind": "unregistered",
                                "details": {"projection": "unregistered"}}]
    assert summary["aggregates"]["stdout.backend"]["by_kind"] == {"unregistered": 2}
    assert "free-form-support-fixture" not in json.dumps(trace)


@pytest.mark.parametrize("older_failure_count", (1, 20))
def test_support_bundle_keeps_failure_summaries_in_chronological_order(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    older_failure_count: int,
) -> None:
    """当前与已归档尝试按失败时刻归并，journal 更新不能重排故障或挤掉更新的失败。"""

    context = _context(tmp_path)
    _stub_support_bundle_sections(
        monkeypatch,
        status={"schema": operator.STATUS_SCHEMA},
        doctor={"schema": operator.DOCTOR_SCHEMA},
        history={
            "deployments": [
                {"plan_id": "plan-retained", "updated_at": "2026-08-01T03:00:00Z"},
                {"plan_id": "plan-recent-failure", "updated_at": "2026-08-01T02:00:00Z"},
            ]
        },
    )
    older_failures = [
        {"phase": f"older-{index}", "recorded_at": f"2026-08-01T00:00:{index:02d}Z"}
        for index in range(older_failure_count)
    ]
    retained_run: dict[str, object] = {
        "promotion_attempt": {
            "schema": "lyraflockDeploymentPromotionAttempt/v1",
            "sequence": 1,
            "started_at": "2026-07-31T23:59:00Z",
        },
        "failure_evidence": older_failures,
    }

    def registered_run(plan_path: Path) -> tuple[dict[str, object], DeploymentLayout, dict[str, object]]:
        plan_id = plan_path.stem
        return (
            {"plan_id": plan_id},
            context.deployment_layout,
            retained_run
            if plan_id == "plan-retained"
            else {"failure_evidence": [{"phase": "newest", "recorded_at": "2026-08-01T10:00:00+08:00"}]},
        )

    monkeypatch.setattr(operator, "load_registered_audit_run", registered_run)
    output = tmp_path / "ordered-support.tar.gz"

    operator.support_bundle(
        context,
        runner=RecordingRunner(lambda command: CompletedCommand(command, 0, "", "")),
        output=output,
    )

    with tarfile.open(output, "r:gz") as archive:
        member = archive.extractfile("failure-summaries.json")
        assert member is not None
        failures = json.loads(member.read())
    assert [failure["phase"] for failure in failures] == [
        *(failure["phase"] for failure in older_failures), "newest",
    ][-20:]


@pytest.mark.parametrize("status_outcome", ("available", "unavailable", "missing-components", "cleanup"))
def test_support_bundle_isolates_section_failures_and_keeps_other_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status_outcome: str,
) -> None:
    """支持包复用同次证书与存储事实；状态失败仍独立采集，坏快照不冒充健康。"""

    context = dataclasses.replace(_context(tmp_path), profile={
        deployment_input_specs_by_role()["secret_root"].name: str(tmp_path / "secrets"),
    })
    assert context.active_release is not None
    environment = DeploymentReleaseLayout(context.active_release).resolved_environment
    environment.parent.mkdir(parents=True, exist_ok=True)
    environment.write_bytes(b"LYRAFLOCK_AI_PORT=8000\n")
    rotation_collector = operator.rotation_status_document
    storage_collector = operator.storage_schema_status_document
    _stub_support_bundle_sections(
        monkeypatch,
        history={"schema": operator.HISTORY_SCHEMA, "deployments": []},
    )
    monkeypatch.setattr(operator, "rotation_status_document", rotation_collector)
    monkeypatch.setattr(operator, "storage_schema_status_document", storage_collector)
    monkeypatch.setattr(operator, "_host_file_metadata_compliant", lambda *_args, **_kwargs: True)
    schemas = {"identity": IDENTITY_SCHEMA_VERSION, "upload": UPLOAD_SCHEMA_VERSION,
                    "ocr": OCR_SCHEMA_VERSION, "conversation": CONVERSATION_SCHEMA_VERSION}
    identity = context.source_root / "release/current.json"
    identity.parent.mkdir()
    identity.write_bytes(canonical_json_bytes({"module_versions": {f"{name}_schema": version
                                                                  for name, version in schemas.items()}}))
    snapshots: dict[str, dict[str, object]] = {
        "certificate": {"valid": True, "level": "ok", "days_remaining": 90},
        "storage": {"active": True, "phase": "active", "schemas": {
            domain: {"schema_version": version, "schema_fingerprint": "a" * 64, "catalog_fingerprint": "b" * 64}
            for domain, version in {"wb_identity": IDENTITY_SCHEMA_VERSION, "wb_upload": UPLOAD_SCHEMA_VERSION,
                               "wb_ocr": OCR_SCHEMA_VERSION, "app_core": CONVERSATION_SCHEMA_VERSION,
                                    "app_ops": 1}.items()
        }},
    }
    reads: list[str] = []
    cleanup_failure = TemporaryContainerCleanupError("f" * 64)

    def collect(component: str) -> dict[str, object]:
        reads.append(component)
        return snapshots[component]

    def collect_status(*_args: object, **_kwargs: object) -> Mapping[str, object]:
        if status_outcome == "cleanup":
            reads.append("status_cleanup")
            raise cleanup_failure
        if status_outcome == "unavailable":
            raise control_diagnostics.control_error("STATUS_SYNTHETIC_FAILURE", "status", "synthetic", "retry")
        status = _healthy_status()
        if status_outcome == "missing-components":
            status.pop("certificate")
            status["storage"] = "invalid"
        else:
            status.update({name: collect(name) for name in snapshots})
        return status

    monkeypatch.setattr(operator, "_certificate_status", lambda *_args: collect("certificate"))
    monkeypatch.setattr(operator, "_storage_status", lambda *_args: collect("storage"))
    monkeypatch.setattr(operator, "status_document", collect_status)
    output = tmp_path / "partial-support.tar.gz"

    if status_outcome == "cleanup":
        with pytest.raises(TemporaryContainerCleanupError) as captured:
            operator.support_bundle(
                context, runner=RecordingRunner(lambda command: CompletedCommand(command, 0, "", "")), output=output,
            )
        assert captured.value is cleanup_failure
        assert reads == ["status_cleanup"] and not output.exists()
        return
    operator.support_bundle(
        context,
        runner=RecordingRunner(lambda command: CompletedCommand(command, 0, "", "")),
        output=output,
    )

    members: dict[str, dict[str, object]] = {}
    with tarfile.open(output, "r:gz") as archive:
        for name in ("status", "doctor", "history", "rotation", "storage-schema-status"):
            member = archive.extractfile(name + ".json")
            assert member is not None
            members[name] = json.loads(member.read())
    assert members["history"]["schema"] == operator.HISTORY_SCHEMA
    if status_outcome == "missing-components":
        assert reads == []
        assert members["rotation"]["unavailable"] is True
        assert members["storage-schema-status"]["release_versions_match"] is False
        assert members["storage-schema-status"]["failure_code"] == "STORAGE_SCHEMA_IDENTITY_UNAVAILABLE"
        return
    assert sorted(reads) == ["certificate", "storage"]
    assert members["rotation"]["certificate"] == snapshots["certificate"]
    assert members["storage-schema-status"]["current"] == snapshots["storage"]["schemas"]
    assert members["storage-schema-status"]["release_versions_match"] is True
    if status_outcome == "unavailable":
        assert members["status"] == {"code": "STATUS_SYNTHETIC_FAILURE", "unavailable": True}
        assert members["doctor"] == {"code": "SUPPORT_STATUS_UNAVAILABLE", "unavailable": True}
    else:
        assert members["status"]["certificate"] == members["rotation"]["certificate"]
        assert members["status"]["storage"] == snapshots["storage"]
        assert members["doctor"]["exit_code"] == 0


@pytest.mark.parametrize("doctor_exit", [0, 1, 2])
def test_cli_preserves_default_json_and_doctor_exit_codes(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    doctor_exit: int,
) -> None:
    """机器入口默认输出单行 JSON，并透传 doctor 的固定 0/1/2 退出码。"""

    def doctor_handler(
        _args: argparse.Namespace,
        _context: CliExecutionContext,
    ) -> CliDocumentResult:
        return CliDocumentResult(
            operator.DOCTOR_SCHEMA,
            {
                "schema": operator.DOCTOR_SCHEMA,
                "exit_code": doctor_exit,
            },
        )

    replacement = tuple(
        dataclasses.replace(
            spec,
            handler=doctor_handler,
        )
        if spec.name == "doctor"
        else spec
        for spec in cli_commands.COMMAND_SPECS
    )
    monkeypatch.setattr(cli_commands, "COMMAND_SPECS", replacement)
    monkeypatch.setattr(cli_dependency_local_io, "validate_control_python_runtime", lambda _root: None)

    assert deployment_cli.main(["doctor"]) == doctor_exit
    output = capsys.readouterr().out
    assert output.count("\n") == 1
    assert json.loads(output)["exit_code"] == doctor_exit


def test_cli_operator_output_internal_error_and_log_interrupt_codes(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Operator 输出保持可读，未归类失败为 3，日志 Ctrl+C 为 130。"""

    monkeypatch.setattr(cli_dependency_local_io, "validate_control_python_runtime", lambda _root: None)
    doctor = next(spec for spec in cli_commands.COMMAND_SPECS if spec.name == "doctor")
    human_specs = tuple(
        dataclasses.replace(
            spec,
            handler=lambda _args, _runner: CliDocumentResult(
                operator.DOCTOR_SCHEMA,
                {
                    "schema": operator.DOCTOR_SCHEMA,
                    "exit_code": 1,
                    "checks": [],
                },
            ),
        )
        if spec is doctor
        else spec
        for spec in cli_commands.COMMAND_SPECS
    )
    monkeypatch.setattr(cli_commands, "COMMAND_SPECS", human_specs)
    assert deployment_cli.main(["--operator", "doctor"]) == 1
    assert "诊断\n" in capsys.readouterr().out

    failing_specs = tuple(
        dataclasses.replace(
            spec,
            handler=lambda _args, _runner: (_ for _ in ()).throw(RuntimeError()),
        )
        if spec.name == "doctor"
        else spec
        for spec in human_specs
    )
    monkeypatch.setattr(cli_commands, "COMMAND_SPECS", failing_specs)
    assert deployment_cli.main(["doctor"]) == 3
    assert json.loads(capsys.readouterr().err)["issues"][0]["code"] == "UNEXPECTED_CONTROL_FAILURE"

    def interrupted_events(*, interrupt: bool = True) -> Iterator[Mapping[str, object]]:
        if interrupt:
            raise KeyboardInterrupt
        yield {}  # pragma: no cover - 仅用于形成生成器边界。

    interrupted_specs = tuple(
        dataclasses.replace(
            spec,
            handler=lambda _args, _runner: CliStreamResult(
                operator.LOG_EVENT_SCHEMA,
                interrupted_events(),
            ),
        )
        if spec.name == "logs"
        else spec
        for spec in failing_specs
    )
    monkeypatch.setattr(cli_commands, "COMMAND_SPECS", interrupted_specs)
    assert deployment_cli.main(["logs", "backend"]) == 130


def test_control_cli_imports_with_standard_library_only() -> None:
    """显式源码路径下的标准库导入不依赖第三方包，也不改变调用者的进程配置。"""

    completed = subprocess.run(  # noqa: S603 - 仅执行当前测试解释器和固定导入语句。
        [
            sys.executable,
            "-S",
            "-c",
            "import sys; paths = tuple(sys.path); bytecode = sys.dont_write_bytecode; "
            "import deploy.cli_commands, deploy.deploy; "
            "assert tuple(sys.path) == paths; assert sys.dont_write_bytecode == bytecode",
        ],
        cwd=REPOSITORY_ROOT,
        env={**os.environ, "PYTHONPATH": os.pathsep.join((str(REPOSITORY_ROOT / "src"), str(REPOSITORY_ROOT)))},
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert completed.returncode == 0, completed.stderr


@pytest.mark.parametrize("count", (100, 500, 1000))
def test_history_validates_all_records_with_two_index_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, count: int
) -> None:
    """真实摘要与身份校验继续覆盖全部历史，索引读取次数不随条数增长。"""

    context = _context(tmp_path)
    layout = context.deployment_layout
    documents: dict[Path, dict[str, object]] = {}
    indexed: dict[str, object] = {}
    for number in range(count):
        identity = {"release_id": f"release-{number}", "candidate_ref": f"candidate-{number}"}
        plan = {"schema": PLAN_SCHEMA, "release": identity}
        plan_id = cli_dependency_local_io.sha256_bytes(canonical_json_bytes(plan))[:32]
        documents[layout.plan_file(plan_id)] = {**plan, "plan_id": plan_id}
        documents[layout.run_file(plan_id)] = {
            "schema": RUN_SCHEMA,
            "plan_id": plan_id,
            "status": DeploymentRunStatus.PROMOTED.value,
            "updated_at": "2026-07-31T00:00:00Z",
        }
        indexed[plan_id] = identity
    documents[layout.deployment_index_file] = {"schema": control_state.INDEX_SCHEMA, "deployments": indexed}
    reads: list[Path] = []

    def read(path: Path, *, label: str) -> dict[str, object]:
        reads.append(path)
        return documents[path]

    monkeypatch.setattr(control_state, "load_json_file", read)
    monkeypatch.setattr(control_state, "path_entry_exists", lambda path: path in documents)
    rows = operator._history_entries(context, limit=100)
    assert len(rows) == 100
    assert reads.count(layout.deployment_index_file) == 2
    assert len(reads) == 2 * count + 2

    # 即使超出返回范围，损坏的旧记录仍必须导致整个请求失败。
    documents[layout.run_file(next(iter(indexed)))]["status"] = "invalid"
    with pytest.raises(DeploymentControlError):
        operator._history_entries(context, limit=1)


def test_index_snapshot_is_immutable_and_rejects_drift(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """请求快照不得被调用方修改，返回前也不能静默接受登记变化。"""

    layout = DeploymentLayout(tmp_path / "deployment")
    indexed = {"a" * 32: {"release_id": "release-a", "candidate_ref": "candidate-a"}}
    monkeypatch.setattr(control_state, "load_deployment_index", lambda _layout: {"deployments": indexed})
    snapshot = control_state.DeploymentIndexSnapshot.read(layout)
    with pytest.raises(TypeError):
        # 负向类型测试：故意尝试字典写入，验证运行时只读代理，而非只依赖静态 Mapping 注解。
        cast(dict[str, str], snapshot.deployments["a" * 32])["release_id"] = "release-b"
    indexed["b" * 32] = {"release_id": "release-b", "candidate_ref": "candidate-b"}
    with pytest.raises(DeploymentControlError) as caught:
        snapshot.require_unchanged()
    assert _diagnostic_code(caught) == "DEPLOYMENT_INDEX_DRIFT"


@pytest.mark.parametrize("exhausted, unavailable_service", ((False, False), (True, False), (False, True)))
def test_quick_status_has_bounded_scope_and_explicit_unknowns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exhausted: bool, unavailable_service: bool,
) -> None:
    """快速状态不触发重型探针；共享预算耗尽后的项目必须明确未采集。"""

    clock = [0.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    def registration(_context: operator.OperatorContext) -> dict[str, object]:
        if exhausted:
            clock[0] = 6.0
        return {"compliant": True, "active_plan_id": "example", "run_status": "promoted"}
    monkeypatch.setattr(operator, "_registration_status", registration)
    def resolve(
        _context: operator.OperatorContext, role: DeploymentServiceRole, _runner: object,
    ) -> operator.ResolvedContainer:
        if unavailable_service and role == "backend":
            raise control_diagnostics.control_error("QUERY_UNAVAILABLE", "backend", "查询不可得", "重新查询")
        return operator.ResolvedContainer(role, "a" * 64, {"present": True, "running": True, "health": "healthy"})

    monkeypatch.setattr(operator, "_resolve_container", resolve)
    monkeypatch.setattr(operator, "load_release_runtime_policy", lambda _root: object())
    monkeypatch.setattr(operator, "unit_states", lambda *_args: {"example.service": "active"})
    monkeypatch.setattr(operator, "_storage_status", lambda _context: {"phase": "active", "active": True})
    def unexpected(*_args: object, **_kwargs: object) -> Never:
        raise AssertionError("快速查询触发了完整诊断探针")
    for name in ("_backup_catalog_status", "_certificate_status", "_builder_status", "_shared_network_status",
                 "_installation_assets_status", "_acl_status", "_disk_status"):
        monkeypatch.setattr(operator, name, unexpected)
    document = operator.status_document(_context(tmp_path), runner=RecordingRunner(unexpected), quick=True)
    assert document["schema"] == QUICK_STATUS_SCHEMA
    assert document["budget_seconds"] == 5
    assert document["collection_status"] == ("partial" if exhausted or unavailable_service else "complete")
    checks = document["checks"]
    assert isinstance(checks, dict)
    if exhausted:
        assert all(value.get("collection_status") == "not_collected" for value in checks.values())
        assert all(value.get("code") == "STATUS_BUDGET_EXHAUSTED" for value in checks.values())
    elif unavailable_service:
        assert checks["services"]["backend"]["running"] is None
        assert checks["services"]["backend"]["collection_status"] == "not_collected"
        assert document["issues"] == [{"component": "backend", "code": "QUERY_UNAVAILABLE"}]
    else:
        assert document["issues"] == []


@pytest.mark.parametrize("directory", (
    pytest.param("deployment", id="plain"),
    pytest.param("deployment with spaces", id="spaces"),
    pytest.param("部署资料", id="unicode"),
))
def test_status_without_active_release_only_queries_its_own_units(tmp_path: Path, directory: str) -> None:
    """首装前完整状态使用实例投影，不能把旧实例的活动 unit 报为本实例健康。"""

    from agent_contracts.deployment.instance import DeploymentInstanceIdentity

    instance_root = tmp_path / directory
    instance_root.mkdir()
    context = _context(instance_root)
    context.deployment_layout.active_release_pointer.unlink()
    context = dataclasses.replace(context, source_root=REPOSITORY_ROOT, active_release=None, profile={
        "DEPLOYMENT_ROOT": context.deployment_layout.root.as_posix(),
        "DEPLOY_COMMAND_NAME": "lyfk-uninstalled",
        "DEPLOY_NETWORK_CIDR": "172.29.44.0/24",
    })
    runner = RecordingRunner(lambda command: CompletedCommand(command, 0, "active\n", ""))
    document = operator.status_document(context, runner=runner)
    identity = DeploymentInstanceIdentity(context.deployment_layout.root)
    systemd = document["systemd"]
    assert isinstance(systemd, dict)
    assert systemd["units"] == {identity.acl_unit: "active", identity.gateway_unit: "active"}


@pytest.mark.parametrize("query", ("full", "quick", "history", "plugins"))
@pytest.mark.parametrize("during_collection", (False, True))
def test_operator_rejects_active_pointer_drift_without_index_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, query: str, during_collection: bool,
) -> None:
    """活动换代拒绝旧结果；已经派发的插件请求仍保留原身份供查询。"""

    context = _context(tmp_path)
    other = context.deployment_layout.release_layout("release-next").root
    other.mkdir(parents=True)

    def switch() -> None:
        context.deployment_layout.active_release_pointer.write_bytes((other.as_posix() + "\n").encode())

    if not during_collection:
        switch()

    def collect(*_args: object, **_kwargs: object) -> dict[str, object]:
        if during_collection:
            switch()
        else:
            pytest.fail("查询启动前目标已漂移，不应再发起探针")
        if query == "plugins":
            return {"schema": PLUGIN_MANAGEMENT_SCHEMA, "action": "configure", "operation_id": "original_one",
                    "exit_code": 0, "result": {"configuration": "old-release-result"}}
        return {"issues": []}

    monkeypatch.setattr(operator, "_collect_quick_status", collect)
    monkeypatch.setattr(operator, "_collect_status_document", collect)
    monkeypatch.setattr(operator, "_history_entries", collect)
    runner = RecordingRunner(lambda _args: pytest.fail("unexpected probe"))
    if query == "plugins":
        context = dataclasses.replace(context, profile={
            "PLUGIN_CONFIGURATION_HOST_FILE": str(tmp_path / "plugins.json"),
        })
        # 只隔离容器发现与回执交付，前后指针核验仍读取实际文件。
        monkeypatch.setattr(operator, "_resolve_container", lambda *_args: SimpleNamespace(
            container_id="a" * 64, public_runtime={"running": True}))
        monkeypatch.setattr("deploy.plugin_management.query_plugin_container", collect)
        if during_collection:
            assert operator.managed_plugins(context, "configure", runner=runner,
                plugin_id="sample", operation_id="original_one") == {
                "schema": PLUGIN_MANAGEMENT_SCHEMA, "action": "configure", "operation_id": "original_one",
                "exit_code": 2, "error_code": "ACTIVE_RELEASE_CHANGED_DURING_QUERY",
            }
            return
    with pytest.raises(DeploymentControlError) as error:
        if query == "history":
            operator.history_document(context)
        elif query == "plugins":
            operator.managed_plugins(context, "configure", runner=runner,
                plugin_id="sample", operation_id="original_one")
        else:
            operator.status_document(context, runner=runner, quick=query == "quick")
    assert error.value.diagnostics[0].code == "ACTIVE_RELEASE_CHANGED_DURING_QUERY"


def test_status_command_snapshot_reuses_inspect_and_consumes_remaining_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """重复 inspect 与日志策略复用同一事实，实际外部调用预算随总耗时递减。"""

    clock = [0.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    captured: list[tuple[tuple[str, ...], int]] = []
    class BudgetRunner:
        control_environment = TEST_CONTROL_ENVIRONMENT

        def run(self, args: Sequence[str], **kwargs: object) -> CompletedCommand:
            policy = kwargs["execution_policy"]
            assert isinstance(policy, CommandExecutionPolicy)
            captured.append((tuple(args), policy.hard_timeout_seconds))
            clock[0] += 2
            return CompletedCommand(
                tuple(args), 0, json.dumps([{"HostConfig": {"LogConfig": {"Type": "local", "Config": {}}}}]), ""
            )

    snapshot = operator._StatusQuery(BudgetRunner(), 5.0)
    command = ("docker", "container", "inspect", "a" * 64)
    assert snapshot.run(command) is snapshot.run(command)
    logging = operator._logging_status(operator.ResolvedContainer("backend", command[-1], {}), snapshot)
    actual = logging["actual"]
    assert isinstance(actual, dict)
    assert actual["driver"] == "local"
    snapshot.run(("systemctl", "is-active", "example.service"))
    assert [seconds for _command, seconds in captured] == [5, 3]
    clock[0] = 6
    with pytest.raises(DeploymentControlError) as caught:
        snapshot.run(command)
    assert _diagnostic_code(caught) == "STATUS_BUDGET_EXHAUSTED"
    assert len(captured) == 2


def test_status_snapshot_reuses_optional_probe_without_weakening_checked_errors() -> None:
    """允许失败的镜像探针也只读取一次，但其缓存不能绕过后续 check=True 的异常语义。"""

    calls: list[bool] = []

    class Runner:
        control_environment = TEST_CONTROL_ENVIRONMENT

        def run(self, args: Sequence[str], **kwargs: object) -> CompletedCommand:
            checked = kwargs["check"]
            assert isinstance(checked, bool)
            calls.append(checked)
            if checked:
                raise control_diagnostics.control_error("COMMAND_FAILED", "docker", "查询失败", "检查镜像")
            return CompletedCommand(tuple(args), 1, "", "")

    query = operator._StatusQuery(Runner(), time.monotonic() + 5)
    command = ("docker", "image", "inspect", "sha256:" + "a" * 64)
    assert query.run(command, check=False) is query.run(command, check=False)
    with pytest.raises(DeploymentControlError):
        query.run(command)
    assert calls == [False, True]
