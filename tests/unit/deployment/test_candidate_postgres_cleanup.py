"""候选 PostgreSQL 退役的精确范围、写前冻结与中断恢复回归。"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from agent_contracts.deployment.container import APPLICATION_POSTGRES_DATA_DIRECTORY
from agent_contracts.deployment.layout import DeploymentLayout
from deploy.control_plane import candidate, candidate_postgres
from deploy.control_plane.contracts import (
    RUN_SCHEMA,
    CommandExecutionPolicy,
    CompletedCommand,
    DeploymentControlError,
    DeploymentPlanContext,
)
from deploy.control_plane.local_io import sha256_bytes
from deploy.json_contract import canonical_json_bytes


class PostgresRunner:
    """模拟精确 Docker/systemd 边界，真实临时文件仍由清理实现删除。"""

    def __init__(self, pgdata: Path, unit_root: Path) -> None:
        """建立候选 PG 和一个不可删除的其他实例容器。"""
        self.commands: list[tuple[str, ...]] = []
        self.control_environment: Mapping[str, str] = {}
        self.project = "lyraflock-instance-candidate-postgres"
        self.container = "a" * 64
        self.network = "b" * 64
        self.pgdata = pgdata
        self.mounts = [
            {"Type": "bind", "Source": str(pgdata), "Destination": APPLICATION_POSTGRES_DATA_DIRECTORY},
        ]
        self.unit_root = unit_root
        self.foreign_member = False
        self.foreign_source: str | None = None
        self.drop_in = ""
        self.interrupt_network_removal = False

    def run(
        self,
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        check: bool = True,
        execution_policy: CommandExecutionPolicy | None = None,
    ) -> CompletedCommand:
        """只接受预期命令，禁止新增隐式全局删除操作。"""
        del cwd, env, check, execution_policy
        command = tuple(args)
        self.commands.append(command)
        stdout = ""
        if command[:2] == ("systemctl", "show"):
            path = self.unit_root / command[2]
            stdout = (
                "ActiveState=inactive\n"
                if "--property=ActiveState" in command
                else f"FragmentPath={path if path.exists() else ''}\nDropInPaths={self.drop_in}\nActiveState=inactive\n"
            )
        elif command[0] == "systemctl":
            assert command[1] in {"disable", "daemon-reload"}
        elif command[:3] == ("docker", "container", "ls"):
            if "--filter" not in command:
                stdout = "\n".join(filter(None, (self.container, "c" * 64)))
            elif f"label=com.docker.compose.project={self.project}" in command:
                stdout = self.container
        elif command[:3] == ("docker", "network", "ls"):
            if f"label=com.docker.compose.project={self.project}" in command:
                stdout = self.network
        elif command[:3] == ("docker", "container", "inspect"):
            if command[3] == "c" * 64:
                value: dict[str, Any] = {
                    "Id": command[3],
                    "Mounts": (
                        [] if self.foreign_source is None else [{"Type": "bind", "Source": self.foreign_source}]
                    ),
                }
            else:
                assert command[3] == self.container
                value = {
                    "Id": self.container,
                    "Name": "/lyraflock-instance-candidate-postgres",
                    "Image": "sha256:" + "d" * 64,
                    "Config": {
                        "Image": "postgres@sha256:" + "e" * 64,
                        "Labels": {
                            "com.docker.compose.project": self.project,
                            "com.docker.compose.service": "application-postgres",
                        },
                    },
                    "Mounts": self.mounts,
                    "HostConfig": {"PortBindings": {"5432/tcp": [{"HostIp": "127.0.0.1", "HostPort": "25436"}]}},
                }
            stdout = json.dumps([value])
        elif command[:3] == ("docker", "network", "inspect"):
            assert command[3] == self.network
            members: dict[str, dict[str, str]] = {self.container: {}} if self.container else {}
            if self.foreign_member:
                members["c" * 64] = {}
            stdout = json.dumps(
                [
                    {
                        "Id": self.network,
                        "Name": self.project + "_default",
                        "Driver": "bridge",
                        "Labels": {"com.docker.compose.project": self.project, "com.docker.compose.network": "default"},
                        "IPAM": {"Config": [{"Subnet": "192.168.160.0/20"}]},
                        "Containers": members,
                    }
                ]
            )
        elif command[:3] == ("docker", "container", "rm"):
            assert command[3:] == ("--force", self.container)
            self.container = ""
        elif command[:3] == ("docker", "network", "rm"):
            assert command[3:] == (self.network,)
            if self.interrupt_network_removal:
                self.interrupt_network_removal = False
                raise RuntimeError("injected network removal interruption")
            self.network = ""
        else:
            raise AssertionError(command)
        return CompletedCommand(command, 0, stdout, "")


@pytest.fixture
def cleanup_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[DeploymentPlanContext, PostgresRunner, dict[str, Any]]:
    """文件删除使用真实临时树；宿主可信链和保护清单在本单元边界独立替代。"""
    monkeypatch.setattr(candidate_postgres, "validate_root_exclusive_directory_chain", lambda *_args: None)
    monkeypatch.setattr(candidate_postgres, "check_protected_instances", lambda *_args, **_kwargs: "f" * 64)
    layout = DeploymentLayout(tmp_path / "deployment")
    root = layout.candidates / "candidate-one"
    root.mkdir(parents=True)
    layout.runs.mkdir(parents=True)
    pgdata = tmp_path / "database" / "pgdata"
    pgdata.mkdir(parents=True)
    (pgdata / "PG_VERSION").write_text("18")
    key = tmp_path / "governance.key"
    key.write_bytes(b"synthetic private key")
    unit_root = tmp_path / "units"
    unit_root.mkdir()
    units = [
        unit_root / ("lyraflock-instance-candidate-postgres-capacity" + suffix) for suffix in (".service", ".timer")
    ]
    for unit in units:
        unit.write_text("synthetic unit")
    context = cast(
        DeploymentPlanContext,
        SimpleNamespace(
            candidate_root=root,
            candidate_instance_root=root / "instance",
            deployment_layout=layout,
            knowledge_query_binding=None,
            plan={
                "plan_id": "a" * 32,
                "release": {"candidate_ref": "candidate-one"},
                "candidate": {
                    "project_name": "candidate-application",
                    "instance_ref": "instance-candidate",
                    "generation_ref": "generation-candidate",
                },
            },
        ),
    )
    runner = PostgresRunner(pgdata, unit_root)
    runner.mounts.append({"Type": "bind", "Source": str(context.candidate_instance_root / "secret"),
                         "Destination": "/run/secrets/cluster-password"})
    scope: dict[str, Any] = {
        "schema": "lyraflockCandidatePostgresCleanup/v1",
        "plan_id": context.plan["plan_id"],
        "instance_id": "instance-candidate",
        "generation": "generation-candidate",
        "project": runner.project,
        "pgdata": candidate_postgres._identity(pgdata, directory=True),
        "files": [candidate_postgres._identity(path) for path in [key, *units]],
        "absent_files": [],
        "units": [str(path) for path in units],
        "protected_instances_file": str(tmp_path / "protected.json"),
        "protected_instances_sha256": "f" * 64,
        "postgres_port": 25436,
        **candidate_postgres._docker_snapshot(runner, runner.project),
    }
    scope["identity_sha256"] = sha256_bytes(canonical_json_bytes(scope))
    layout.run_file(str(context.plan["plan_id"])).write_text(
        json.dumps(
            {
                "schema": RUN_SCHEMA,
                "plan_id": context.plan["plan_id"],
                "candidate_postgres_cleanup": scope,
            }
        )
    )
    runner.commands.clear()
    return context, runner, scope


def test_candidate_cleanup_retires_separate_postgres_before_discarding_registration(
    cleanup_case: tuple[DeploymentPlanContext, PostgresRunner, dict[str, Any]],
) -> None:
    """回归真实泄漏：应用项目之外的 PG、默认网络、采样单位和外部数据均必须消失。"""
    context, runner, scope = cleanup_case
    runner.mounts.reverse()
    assert all(candidate._cleanup_candidate(context, runner).values())
    assert not runner.container and not runner.network and not context.candidate_root.exists()
    assert not Path(scope["pgdata"]["path"]).exists()
    assert all(not Path(entry["path"]).exists() for entry in scope["files"])
    assert all(candidate._candidate_cleanup_absence_evidence(context, runner).values())
    assert not any(command[:3] == ("docker", "container", "rm") and "c" * 64 in command for command in runner.commands)


def test_candidate_postgres_interruption_recovers_original_scope_after_directory_detach(
    cleanup_case: tuple[DeploymentPlanContext, PostgresRunner, dict[str, Any]],
) -> None:
    """中断保留原清单，全部退役后解除旧身份，避免续跑首装沿用已删除资源的清理范围。"""
    context, runner, scope = cleanup_case
    executor = candidate.CandidateExecutor(context, runner)
    phase = next(item for item in candidate.CANDIDATE_PHASES if item.name == "storage_prepared")
    runner.interrupt_network_removal = True
    with pytest.raises(RuntimeError, match="injected"):
        executor._rollback_completed(current_phase=phase)
    assert executor.run["candidate_postgres_cleanup"] == scope
    assert not runner.container and runner.network and Path(scope["pgdata"]["path"]).exists()
    assert candidate._candidate_abort_tombstone(context).is_dir()
    with pytest.raises(DeploymentControlError):
        candidate._candidate_cleanup_absence_evidence(context, runner)
    executor._rollback_completed(current_phase=phase)
    assert "candidate_postgres_cleanup" not in executor.run
    assert not context.candidate_root.exists() and not Path(scope["pgdata"]["path"]).exists()
    assert not runner.container and not runner.network
    executor._persist()
    assert all(candidate._candidate_cleanup_absence_evidence(context, runner).values())


@pytest.mark.parametrize("drift", (
    "file", "pgdata", "network_member", "unit_override", "protection", "shared_mount", "mount",
))
def test_postgres_identity_drift_stops_all_cleanup_before_detaching_candidate(
    cleanup_case: tuple[DeploymentPlanContext, PostgresRunner, dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    drift: str,
) -> None:
    """替换文件、目录、网络成员或单位覆盖不能被恢复清理吞掉。"""
    context, runner, scope = cleanup_case
    if drift == "file":
        Path(scope["files"][0]["path"]).write_bytes(b"replaced")
    elif drift == "pgdata":
        pgdata = Path(scope["pgdata"]["path"])
        pgdata.rename(pgdata.with_name("retained-original"))
        pgdata.mkdir()
    elif drift == "network_member":
        runner.foreign_member = True
    elif drift == "unit_override":
        runner.drop_in = "/etc/systemd/system/foreign.conf"
    elif drift == "shared_mount":
        runner.foreign_source = str(runner.pgdata)
    elif drift == "mount":
        runner.mounts[0]["Destination"] = "/changed-target"
    else:

        def reject(*_args: object, **_kwargs: object) -> None:
            """保护清单拒绝在首个写操作之前生效。"""
            raise ValueError("protected")

        monkeypatch.setattr(candidate_postgres, "check_protected_instances", reject)
    with pytest.raises(DeploymentControlError):
        candidate._cleanup_candidate(context, runner)
    assert context.candidate_root.is_dir() and runner.container and runner.network
    assert not any("rm" in command or "disable" in command for command in runner.commands)


@pytest.mark.parametrize("kind", ("container", "network"))
def test_postgres_cleanup_rejects_objects_created_after_initial_validation(
    cleanup_case: tuple[DeploymentPlanContext, PostgresRunner, dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    """停止采样期间出现的同标签对象不属于原清单，不能被后续重新枚举扩大删除范围。"""
    context, runner, scope = cleanup_case
    original_run = runner.run
    sampling_stopped = False
    added_id = "f" * 64

    def run_with_new_object(
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        check: bool = True,
        execution_policy: CommandExecutionPolicy | None = None,
    ) -> CompletedCommand:
        """在首次验证完成后的 systemd 写操作中加入未登记对象。"""
        nonlocal sampling_stopped
        command = tuple(args)
        result = original_run(command, cwd=cwd, env=env, check=check, execution_policy=execution_policy)
        if command[:2] == ("systemctl", "disable"):
            sampling_stopped = True
        if sampling_stopped and command[:3] == ("docker", kind, "ls") and "--filter" in command:
            return CompletedCommand(command, result.returncode, result.stdout + "\n" + added_id, result.stderr)
        return result

    monkeypatch.setattr(runner, "run", run_with_new_object)
    with pytest.raises(DeploymentControlError) as error:
        candidate_postgres.retire_postgres(context, scope, runner)
    assert error.value.diagnostics[0].code == "CANDIDATE_POSTGRES_CLEANUP_FAILED"
    assert not any(command[:3] == ("docker", kind, "rm") for command in runner.commands)
    assert context.candidate_root.exists() and runner.pgdata.exists()
    assert all(Path(entry["path"]).exists() for entry in scope["files"])


def test_postgres_scope_is_persisted_once_before_cleanup(
    cleanup_case: tuple[DeploymentPlanContext, PostgresRunner, dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """重复清理沿用持久身份，禁止重新发现当前对象并扩大范围。"""
    context, runner, scope = cleanup_case
    executor = candidate.CandidateExecutor(context, runner)
    executor.run.pop("candidate_postgres_cleanup")
    calls: list[str] = []

    def freeze(*_args: object) -> dict[str, Any]:
        """记录真正执行清单发现的次数。"""
        calls.append("freeze")
        return scope

    monkeypatch.setattr(candidate, "prepare_postgres_cleanup", freeze)
    executor._freeze_postgres_cleanup()
    executor._freeze_postgres_cleanup()
    assert calls == ["freeze"]
    assert candidate._registered_postgres_cleanup(context) == scope


def test_frozen_abort_scope_cannot_silently_add_postgres(
    cleanup_case: tuple[DeploymentPlanContext, PostgresRunner, dict[str, Any]],
) -> None:
    """abort 的数据库清单与持久 journal 必须一致，不得在恢复时补入未知资源。"""
    context, runner, _scope = cleanup_case
    with pytest.raises(DeploymentControlError):
        candidate._cleanup_candidate(context, runner, frozen_scope={})
    assert context.candidate_root.is_dir() and not runner.commands


@pytest.mark.parametrize("partial_write", (False, True))
@pytest.mark.skipif(os.name != "posix", reason="未登记安装的回滚核验真实 POSIX systemd 绝对路径")
def test_unstarted_installation_cleans_only_original_empty_pgdata(
    cleanup_case: tuple[DeploymentPlanContext, PostgresRunner, dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    partial_write: bool,
) -> None:
    """镜像阶段失败时尚无 PG 登记；只允许原空目录，已出现半份凭据则保留现场。"""
    context, runner, scope = cleanup_case
    (runner.pgdata / "PG_VERSION").unlink()
    for entry in scope["files"]:
        Path(entry["path"]).unlink()
    runner.container = runner.network = ""
    root = context.candidate_instance_root
    control = root / ".local_control"
    control.mkdir(parents=True)
    configuration = control / "application-postgres-install.json"
    configuration.write_text("{}")
    binding = SimpleNamespace(
        path=control / "application-postgres.json",
        instance_id="instance-candidate",
        storage_generation="generation-candidate",
        pgdata=runner.pgdata,
        pgdata_device=runner.pgdata.stat().st_dev,
        pgdata_inode=runner.pgdata.stat().st_ino,
        generation_binding=control / "generation.json",
        cluster_password_file=control / "cluster-password",
        profiles={},
        backup_binding=None,
        application_maintenance_binding=control / "maintenance.json",
        application_maintenance_helper=control / "maintenance",
        postgres_port=25436,
        digest="0" * 64,
    )
    request = {
        "application": {"instance_id": binding.instance_id, "storage_generation": binding.storage_generation},
        "postgres_project_name": runner.project,
        "resources_manifest": str(control / "resources.json"),
        "capacity": {
            "binding_file": str(control / "capacity.json"),
            "helper_file": str(control / "capacity"),
            "service_file": "/etc/systemd/system/lyraflock-instance-candidate-test-only.service",
            "timer_file": "/etc/systemd/system/lyraflock-instance-candidate-test-only.timer",
        },
        "governance": {"key_file": str(control / "governance.key")},
        "operation_lock": str(control / "operation.lock"),
        "protected_instances_file": scope["protected_instances_file"],
        "protected_instances_sha256": "f" * 64,
    }
    monkeypatch.setattr(candidate_postgres, "load_installation_configuration", lambda _path: (request, "1" * 64))
    monkeypatch.setattr(candidate_postgres, "planned_application_postgres_binding", lambda *_args: binding)
    executor = candidate.CandidateExecutor(context, runner)
    executor.run.pop("candidate_postgres_cleanup")
    executor._persist()
    if partial_write:
        binding.cluster_password_file.write_text("partially generated credential")
        with pytest.raises(ValueError, match="partial_installation_unregistered"):
            executor._rollback_materialization()
        assert context.candidate_root.exists() and runner.pgdata.exists() and binding.cluster_password_file.exists()
    else:
        executor._rollback_materialization()
        frozen = candidate._registered_postgres_cleanup(context)
        assert frozen is not None and frozen["installation_initialized"] is False
        assert not context.candidate_root.exists() and not runner.pgdata.exists()
