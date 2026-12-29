"""验证候选准备、readiness、显式晋升边界与恢复编排。"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

import deploy.control_plane.candidate as control_candidate
import deploy.control_plane.local_io as control_local_io
import deploy.control_plane.planning as control_planning
import deploy.control_plane.promotion as cli_dependency_promotion
import deploy.control_plane.promotion as control_promotion
import deploy.control_plane.runtime_evidence as control_runtime_evidence
import deploy.control_plane.state_store as cli_dependency_state_store
from agent_contracts.deployment.configuration import (
    DEPLOYMENT_SECRET_BINDINGS,
    DEPLOYMENT_TLS_BINDINGS,
    deployment_input_specs_by_role,
)
from agent_contracts.deployment.container import (
    DEPLOYMENT_GATEWAY_COMMAND_SPEC,
    deployment_image_specs_by_role,
)
from agent_contracts.deployment.layout import (
    DeploymentLayout,
    DeploymentPromotionPreflightLayout,
)
from agent_contracts.deployment.probes.self_check import (
    deployment_self_check_receipt_document,
)
from agent_contracts.deployment.release import DEPLOYMENT_RELEASE_INPUT_SPECS
from agent_contracts.deployment.storage.generation import StorageGenerationCommand
from deploy import cli_commands, cli_handlers
from deploy.cli_contract import CliExecutionContext
from deploy.cli_presentation import TerminalInteraction, terminal_capabilities
from deploy.control_plane.contracts import (
    RUN_SCHEMA,
    CompletedCommand,
    DeploymentControlError,
    DeploymentRunStatus,
)
from deploy.json_contract import canonical_json_bytes
from scripts.operations.edge_security.runtime import ProductionEdgeExposure
from tests.unit.deployment.self_check_support import sample_self_check_receipt
from tests.unit.deployment.support import (
    StaticCommandRunner,
    promotion_executor,
    promotion_plan_document,
)

_PLAN_ID = "a" * 32
_ROOT = Path(__file__).resolve().parents[3]


def _record[ItemT, ResultT](
    items: list[ItemT],
    item: ItemT,
    result: ResultT,
) -> ResultT:
    """记录一次调用并返回独立合成结果。

    参数:
        items（list[ItemT]）表示按调用顺序收集项目的列表。
        item（ItemT）表示当前调用需要记录的项目。
        result（ResultT）表示记录后原样返回的合成结果。

    返回:
        ResultT: 与调用方指定对象相同的合成结果。
    """

    items.append(item)
    return result


@pytest.mark.parametrize("source_cidrs", ["198.51.100.20/32", "198.51.100.20/32 192.0.2.52/32"])
def test_gateway_route_preflight_uses_exact_image_and_release_owned_semantic_validator(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source_cidrs: str,
) -> None:
    """单源及多源名单按原值进入精确 gateway 镜像，再由其所属 release 的治理器验收。"""

    policy = control_planning.load_release_runtime_policy(_ROOT)
    source_environment = policy.policy.acl.source_cidr_environment
    environment = {
        source_environment: source_cidrs,
        **{
            binding.host_environment_name: str(tmp_path / binding.canonical_file_name)
            for binding in DEPLOYMENT_TLS_BINDINGS
        },
    }
    gateway_release = DeploymentLayout(tmp_path / "deployment").release_layout("release-previous").root
    registered_python = gateway_release / "management/python"
    python_bindings: list[Path] = []
    monkeypatch.setattr(
        control_promotion,
        "registered_management_python",
        lambda root: _record(python_bindings, root, registered_python),
    )
    workspace = DeploymentPromotionPreflightLayout(tmp_path / "preflight")
    workspace.root.mkdir()
    image_id = "sha256:" + "a" * 64
    container_id = "b" * 64
    start = ("docker", "start", "--attach", container_id)
    remove = ("docker", "container", "rm", "--force", container_id)
    remaining = ("docker", "container", "ls", "--all", "--quiet", "--no-trunc", "--filter", f"id={container_id}")
    runner = StaticCommandRunner({
        start: CompletedCommand(start, 0, "{}", ""),
        remove: CompletedCommand(remove, 0, "", ""),
        remaining: CompletedCommand(remaining, 0, "", ""),
    }, fallback=CompletedCommand((), 0, container_id + "\n", ""))

    control_promotion._validate_gateway_route_configuration(
        image_reference=image_id,
        gateway_release=gateway_release,
        policy=policy,
        environment=environment,
        workspace=workspace,
        runner=runner,
    )

    assert len(runner.commands) == 9
    validation, adaptation = (command for command in runner.commands if command[:2] == ("docker", "create"))
    semantic_validation = runner.commands[-1]
    assert [command for command in runner.commands if command not in runner.results] == [
        validation, adaptation, semantic_validation,
    ]
    for actual, expected in (
        (validation, DEPLOYMENT_GATEWAY_COMMAND_SPEC.validation_command),
        (adaptation, DEPLOYMENT_GATEWAY_COMMAND_SPEC.adaptation_command),
    ):
        assert actual[-len(expected) :] == (image_id, *expected[1:])
        assert actual[actual.index("--env") + 1] == f"{source_environment}={source_cidrs}"
        assert "--env-file" not in actual
    assert semantic_validation[:3] == (
        str(registered_python),
        "-m",
        control_promotion._CADDY_ADAPTED_CONFIG_VALIDATOR_MODULE,
    )
    assert python_bindings == [gateway_release]
    assert runner.working_directories == [None] * 8 + [gateway_release]
    assert runner.environments[-1] == control_local_io.isolated_host_python_environment(import_root=gateway_release)
    assert {
        option: semantic_validation[semantic_validation.index(option) + 1]
        for option in (
            "--policy",
            "--edge-policy",
            "--topology",
            "--adapted-json",
            "--expected-source-cidrs",
        )
    } == {
        "--policy": str(
            control_planning.release_input_path(
                gateway_release,
                "public_surface_policy_digest",
            )
        ),
        "--edge-policy": str(control_planning.release_input_path(gateway_release, "runtime_policy_digest")),
        "--topology": str(control_planning.release_input_path(gateway_release, "runtime_topology_digest")),
        "--adapted-json": str(workspace.gateway_adapted_configuration),
        "--expected-source-cidrs": environment[source_environment],
    }
    assert workspace.gateway_adapted_configuration.read_text(encoding="utf-8") == "{}"


def _plan(plan_id: str = _PLAN_ID) -> dict[str, object]:
    """返回候选准备与晋升资格测试共用的最小当前 plan 投影。

    参数:
        plan_id（str）表示与确认词和 run journal 绑定的计划引用。

    返回:
        dict[str, object]: 包含发布、Schema、观察和 builder 合同的计划。
    """

    return {
        "plan_id": plan_id,
        "release": {"release_id": "release-target"},
        "schemas": {"conversation": 1, "identity": 1, "ocr": 1, "upload": 1},
        "observation": {"duration_seconds": 900},
        "build": {"builder": {"driver": "docker-container", "cache": {}}},
    }


def test_held_lock_public_identity_drift_fails_before_external_commands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """公共身份在 readiness 后漂移时必须在任何停服或查询命令前退出。"""

    plan = {
        **promotion_plan_document(),
        "inputs": {"edge_public_identity_digest": "0" * 64},
    }
    runner = StaticCommandRunner({})
    executor = promotion_executor(
        tmp_path,
        {"schema": RUN_SCHEMA},
        plan=plan,
        runner=runner,
    )
    executor.edge_public_identity_ipv4s = ("198.51.100.30",)
    executor.edge_public_identity_root = tmp_path
    monkeypatch.setattr(
        control_promotion,
        "load_edge_public_identity",
        lambda *_args, **_kwargs: SimpleNamespace(
            digest="1" * 64,
            public_ipv4s=("198.51.100.30",),
        ),
    )

    with pytest.raises(DeploymentControlError) as captured:
        executor._production_preflight_evidence()

    assert captured.value.diagnostics[0].code == "EDGE_PUBLIC_IDENTITY_DRIFT"
    assert runner.commands == []


def test_install_readiness_checks_external_secrets_before_storage_initialization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """首装先核对边缘 TLS 等预置材料，实例凭据在初始化后检查。"""
    plan = {**promotion_plan_document(_PLAN_ID), "deployment_kind": "install",
            "inputs": {"edge_public_identity_digest": "0" * 64, "production_resolved_env_digest": "1" * 64}}
    executor = promotion_executor(tmp_path, {"schema": RUN_SCHEMA}, plan=plan)
    executor.production_environment = {}
    executor.edge_public_identity_root = tmp_path
    monkeypatch.setattr(control_promotion, "load_edge_public_identity", lambda *_a, **_k:
        SimpleNamespace(digest="0" * 64, public_ipv4s=executor.edge_public_identity_ipv4s))
    monkeypatch.setattr(executor, "_require_install_edge_baseline_absent", lambda: None)
    monkeypatch.setattr(control_promotion, "_project_builder_runtime_evidence", lambda *_a: {})
    monkeypatch.setattr(control_promotion, "_remove_promotion_preflight_workspace", lambda *_a: None)
    monkeypatch.setattr(control_promotion, "ensure_private_directory_chain", lambda *_a: None)
    monkeypatch.setattr(control_promotion, "atomic_write", lambda *_a, **_k: None)
    monkeypatch.setattr(control_promotion, "load_release_topology", lambda *_a: object())
    monkeypatch.setattr(ProductionEdgeExposure, "from_environment", lambda *_a: object())
    monkeypatch.setattr(control_promotion, "production_bindings_override", lambda **_k: b"override")
    monkeypatch.setattr(control_promotion, "verify_registered_release_environment", lambda *_a, **_k: None)
    monkeypatch.setattr(control_promotion, "_initialize_production_storage_control", lambda **_k:
        pytest.fail("首装资格检查不得初始化正式数据库"))

    class Checked(Exception):
        """在首个文件检查后停止，避免此用例执行无关网关步骤。"""

    def check(_environment: object, *, secret_bindings: tuple[object, ...]) -> dict[str, int]:
        assert secret_bindings == tuple(
            binding for binding in DEPLOYMENT_SECRET_BINDINGS
            if not binding.instance_owned
        )
        assert any(binding.instance_owned for binding in DEPLOYMENT_SECRET_BINDINGS)
        raise Checked

    monkeypatch.setattr(control_promotion, "host_file_contract_preflight", check)
    with pytest.raises(Checked):
        executor._install_production_preflight_evidence()


def test_readiness_receipt_rejects_tamper_and_runtime_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回执缺失、摘要篡改或持锁证据漂移均不得进入正式阶段。"""

    with pytest.raises(DeploymentControlError) as missing:
        control_promotion._validate_promotion_readiness_receipt(None)
    assert missing.value.diagnostics[0].code == "PROMOTION_READINESS_REQUIRED"

    plan = {
        **promotion_plan_document(_PLAN_ID),
        "release": {"release_id": "release-target", "candidate_ref": "candidate-target"},
        "candidate": {"network_slot": 3},
    }
    candidate_phase_names = [phase.name for phase in control_candidate.CANDIDATE_PHASES]
    candidate_image_ids = {
        role: f"sha256:{index:064x}" for index, role in enumerate(deployment_image_specs_by_role(), start=1)
    }
    run: dict[str, object] = {
        "schema": RUN_SCHEMA,
        "candidate_validation_attempt": {
            "schema": "lyraflockDeploymentCandidateValidationAttempt/v1",
            "sequence": 1,
            "started_at": "2026-01-01T00:00:00Z",
        },
        "completed_phases": candidate_phase_names,
        "inflight_phase": None,
        "image_ids": candidate_image_ids,
        "acceptance": {"health": "healthy"},
        "production_baseline_unchanged": True,
        "phase_evidence": {
            **{name: {"synthetic": True} for name in candidate_phase_names},
            "storage_prepared": {
                "revision": 1,
                "backup": {
                    "status": "verified",
                    "application_binding_digest": "a" * 64,
                    "backup_set_ref": f"candidate-{_PLAN_ID}-v1",
                    "verification_digest": "4" * 64,
                },
            },
        },
    }
    self_check_receipt = deployment_self_check_receipt_document(sample_self_check_receipt())
    self_check_bytes = canonical_json_bytes(self_check_receipt) + b"\n"
    run["deployment_self_check"] = {
        "schema": "lyraflockDeploymentSelfCheckBinding/v1",
        "status": "passed",
        "receipt": self_check_receipt,
        "receipt_sha256": control_local_io.sha256_bytes(self_check_bytes),
        "backend_image_id": candidate_image_ids["backend"],
        "candidate_environment_sha256": "9" * 64,
    }
    plan["inputs"] = {"candidate_resolved_env_digest": "9" * 64}
    executor = promotion_executor(tmp_path, run, plan=plan)
    container_id = "c" * 64
    executor._prepared_preflight_evidence = None
    evidence: dict[str, object] = {
        "storage_revision": 0,
        "storage_phase": "absent",
        "builder_identity_digest": "5" * 64,
        "warning_codes": [],
    }
    monkeypatch.setattr(executor, "_production_preflight_evidence", lambda: dict(evidence))
    persisted: list[bool] = []
    monkeypatch.setattr(executor, "_persist", lambda: persisted.append(True))

    receipt = executor.prepare_promotion_readiness()
    assert control_promotion._validate_promotion_readiness_receipt(receipt) == receipt
    assert container_id not in json.dumps(receipt)
    assert "sha256:" not in json.dumps(receipt)
    invalid_receipts = (
        {**receipt, "plan_digest": "invalid"},
        {
            **receipt,
            "storage": {"revision": 0, "phase": "active"},
        },
    )
    for invalid_receipt in invalid_receipts:
        with pytest.raises(DeploymentControlError) as invalid:
            control_promotion._validate_promotion_readiness_receipt(invalid_receipt)
        assert invalid.value.diagnostics[0].code == "PROMOTION_READINESS_INVALID"
    evidence["builder_identity_digest"] = "f" * 64
    with pytest.raises(DeploymentControlError) as drift:
        executor.require_current_promotion_readiness()
    assert drift.value.diagnostics[0].code == "PROMOTION_READINESS_DRIFT"
    assert executor.run["promotion_readiness"]["status"] == "stale"
    assert persisted == [True, True]


def test_production_storage_uses_registered_host_binding_without_container_images(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """存储查询由实例宿主绑定执行；镜像登记属于容器操作，不是查询的前置。"""
    executor = promotion_executor(tmp_path, {"schema": RUN_SCHEMA})
    executor.verified_image_ids = {}
    executor.production_environment = {
        deployment_input_specs_by_role()["instance_root"].name: str(tmp_path),
    }
    calls: list[dict[str, object]] = []

    def storage_command(**arguments: object) -> dict[str, object]:
        calls.append(arguments)
        return {"phase": "active", "revision": 1}

    monkeypatch.setattr(control_promotion, "_run_storage_command", storage_command)
    assert executor._production_storage_command(StorageGenerationCommand.STATUS) == {
        "phase": "active", "revision": 1,
    }
    assert len(calls) == 1
    assert calls[0]["environment"] is executor.production_environment
    assert calls[0]["instance"] == tmp_path
    assert calls[0]["command"] is StorageGenerationCommand.STATUS


@pytest.mark.parametrize("boundary", ("edge_removal", "inverse_complete"))
@pytest.mark.parametrize(
    ("returncode", "state", "accepted"),
    ((3, "inactive", True), (4, "unknown", True), (1, "", False), (0, "inactive", False)),
)
def test_install_inverse_requires_proven_inactive_units(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    boundary: str,
    returncode: int,
    state: str,
    accepted: bool,
) -> None:
    """首装移除与 inverse 终验均须有非活动证据，不能把查询失败当作流量已停止。"""

    plan = {**promotion_plan_document(_PLAN_ID), "deployment_kind": "install"}
    executor = promotion_executor(tmp_path, {"schema": RUN_SCHEMA}, plan=plan, stub_cleanup_verification=False)
    commands = [("systemctl", "is-active", unit) for unit in control_planning.edge_unit_names(executor.new_policy)]
    results: dict[tuple[str, ...], CompletedCommand] = {
        command: CompletedCommand(command, 3, "inactive\n", "") for command in commands
    }
    results[commands[-1]] = CompletedCommand(commands[-1], returncode, state + "\n", "synthetic query failure")
    runner = StaticCommandRunner(results)
    executor.runner = runner
    bindings: list[bool] = []
    monkeypatch.setattr(control_promotion, "_remove_exact_edge_release", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(control_promotion, "active_release_path", lambda _policy: None)
    monkeypatch.setattr(executor, "_application_binding", lambda **_kwargs: bindings.append(True))
    action = (
        executor._remove_installed_edge if boundary == "edge_removal" else executor._verify_install_cleanup
    )

    if accepted:
        action()
        assert bindings == ([True] if boundary == "edge_removal" else [])
        assert ("install_inverse_completed" in executor.run) is (boundary == "inverse_complete")
    else:
        with pytest.raises(DeploymentControlError) as captured:
            action()
        assert captured.value.diagnostics[0].code == "PROMOTION_INVERSE_FAILED"
        assert "install_inverse_completed" not in executor.run
        assert bindings == []
    assert runner.commands == commands


def test_runtime_log_observation_uses_each_service_logging_contract(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """backend 与 gateway 必须分别按中央 catalog 的日志规格验收。"""

    specs = deployment_image_specs_by_role()
    container_ids = {"backend": "backend-id", "gateway": "gateway-id"}
    results: dict[tuple[str, ...], CompletedCommand] = {}
    for role, container_id in container_ids.items():
        compose_runtime = specs[role].compose_runtime
        assert compose_runtime is not None
        projection = compose_runtime.logging.compose_projection()
        inspect_command = (
            "docker",
            "container",
            "inspect",
            "--format",
            "{{json .HostConfig.LogConfig}}",
            container_id,
        )
        log_command = ("docker", "logs", "--tail", "1000", "--since", "15m", container_id)
        results[inspect_command] = CompletedCommand(
            inspect_command,
            0,
            json.dumps(
                {
                    "Type": projection["driver"],
                    "Config": projection["options"],
                }
            ),
            "",
        )
        results[log_command] = CompletedCommand(log_command, 0, "", "")
    runner = StaticCommandRunner(results)
    executor = promotion_executor(
        tmp_path,
        {"schema": RUN_SCHEMA},
        runner=runner,
    )
    monkeypatch.setattr(
        executor,
        "_assert_registered_new_backend",
        lambda: {"container_id": container_ids["backend"]},
    )
    monkeypatch.setattr(
        executor,
        "_assert_registered_new_gateway",
        lambda *, running: {"container_id": container_ids["gateway"]},
    )

    assert executor._runtime_log_observation() == {
        "logging_contract": "ok",
        "ordinary_error_count": 0,
    }


def test_edge_probe_separates_public_identity_from_host_publish_endpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TLS 身份使用外部 IPv4，回环连接端口必须来自容器拓扑。"""

    policy = control_planning.load_release_runtime_policy(_ROOT)
    topology = control_planning.load_topology(_ROOT)
    environment = {
        "APP_PUBLIC_BINDINGS": '[{"bind_ipv4":"192.0.2.10","port":19081}]',
        policy.policy.acl.source_cidr_environment: "198.51.100.20/32",
        policy.policy.tls.certificate_host_environment: str(tmp_path / "server.crt"),
    }
    requests: list[object] = []

    def run_probe(request: object, **_kwargs: object) -> dict[str, str]:
        requests.append(request)
        return {
            "schema": "lyraflockTlsEdgeProbe/v1",
            "tls_identity": "verified",
            "backend_route": "verified",
            "authentication_boundary": "enforced",
        }

    monkeypatch.setattr(control_runtime_evidence, "run_tls_edge_probe", run_probe)

    control_runtime_evidence.probe_tls_edge(
        material_release_root=_ROOT,
        operations_image_release_root=_ROOT,
        policy=policy,
        environment=environment,
        tls_identity_ipv4s=("198.51.100.30",),
        operations_image="sha256:" + "a" * 64,
        gateway_container_id="b" * 64,
        runner=StaticCommandRunner({}),
    )

    # 故障注入替身：探针调用被收集为 object，此处只恢复已知 EdgeProbeRequest 形状供字段断言。
    request = cast(Any, requests[0])
    assert request.tls_identity_ipv4 == "198.51.100.30"
    assert request.gateway_port == topology.gateway.internal_http_port
    assert request.gateway_port != 19081


def test_candidate_edge_probe_accepts_loopback_publish_with_frozen_bridge_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """候选回环发布不冒充正式暴露，探针来源必须与冻结 bridge ``/32`` 精确一致。"""

    policy = control_planning.load_release_runtime_policy(_ROOT)
    candidate_policy = control_planning.load_topology(_ROOT).candidate_network
    candidate_subnet = next(candidate_policy.pool.subnets(new_prefix=candidate_policy.subnet_prefix))
    candidate_allocation = candidate_policy.resolve(candidate_subnet)
    bridge_source_ipv4 = str(candidate_allocation.bridge_gateway_ipv4_address)
    environment = {
        "APP_PUBLIC_BINDINGS": '[{"bind_ipv4":"127.0.0.1","port":19081}]',
        policy.policy.acl.source_cidr_environment: str(candidate_allocation.bridge_gateway_source_network),
        policy.policy.tls.certificate_host_environment: str(tmp_path / "server.crt"),
    }
    requests: list[object] = []

    def run_probe(request: object, **_kwargs: object) -> dict[str, str]:
        requests.append(request)
        return {
            "schema": "lyraflockTlsEdgeProbe/v1",
            "tls_identity": "verified",
            "backend_route": "verified",
            "authentication_boundary": "enforced",
        }

    monkeypatch.setattr(control_runtime_evidence, "run_tls_edge_probe", run_probe)

    control_runtime_evidence.probe_tls_edge(
        material_release_root=_ROOT,
        operations_image_release_root=_ROOT,
        policy=policy,
        environment=environment,
        tls_identity_ipv4s=("198.51.100.30",),
        operations_image="sha256:" + "a" * 64,
        gateway_container_id="b" * 64,
        runner=StaticCommandRunner({}),
        isolated_source_ipv4=bridge_source_ipv4,
    )

    # 故障注入替身：探针调用被收集为 object，此处只恢复已知 EdgeProbeRequest 形状供字段断言。
    request = cast(Any, requests[0])
    assert request.public_port == 19081 and request.tls_identity_ipv4 == "198.51.100.30"
    with pytest.raises(DeploymentControlError, match="隔离来源"):
        control_runtime_evidence.probe_tls_edge(
            material_release_root=_ROOT, operations_image_release_root=_ROOT, policy=policy,
            environment=environment, tls_identity_ipv4s=("198.51.100.30",),
            operations_image="sha256:" + "a" * 64, gateway_container_id="b" * 64,
            runner=StaticCommandRunner({}), isolated_source_ipv4="198.51.100.31",
        )
    assert len(requests) == 1


def test_edge_probe_keeps_material_and_operations_image_release_owners_distinct(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """旧 gateway 材料与新 operations 镜像混合探测时，执行授权必须绑定新镜像 release。"""

    policy = control_planning.load_release_runtime_policy(_ROOT)
    image_release = tmp_path / "new-release"
    image_release.mkdir()
    for spec in DEPLOYMENT_RELEASE_INPUT_SPECS:
        destination = image_release / spec.relative_path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes((_ROOT / spec.relative_path).read_bytes())
    environment = {
        "APP_PUBLIC_BINDINGS": '[{"bind_ipv4":"192.0.2.10","port":19081}]',
        policy.policy.acl.source_cidr_environment: "198.51.100.20/32",
        policy.policy.tls.certificate_host_environment: str(tmp_path / "server.crt"),
    }
    requests: list[object] = []

    def run_probe(request: object, **_kwargs: object) -> dict[str, str]:
        requests.append(request)
        return {
            "schema": "lyraflockTlsEdgeProbe/v1",
            "tls_identity": "verified",
            "backend_route": "verified",
            "authentication_boundary": "enforced",
        }

    monkeypatch.setattr(control_runtime_evidence, "run_tls_edge_probe", run_probe)

    control_runtime_evidence.probe_tls_edge(
        material_release_root=_ROOT,
        operations_image_release_root=image_release,
        policy=policy,
        environment=environment,
        tls_identity_ipv4s=("198.51.100.30",),
        operations_image="sha256:" + "a" * 64,
        gateway_container_id="b" * 64,
        runner=StaticCommandRunner({}),
    )

    # 故障注入替身：探针调用被收集为 object，此处只恢复已知 EdgeProbeRequest 形状供字段断言。
    request = cast(Any, requests[0])
    assert request.operations_image_release_root == image_release
    assert request.gateway_port == control_planning.load_topology(_ROOT).gateway.internal_http_port
    assert request.registered_ipv4s == ("198.51.100.30",)


def test_flat_promote_resumes_without_regenerating_readiness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """已进入正式阶段图的事务只沿原 journal 恢复，不重入 candidate readiness。"""

    plan = _plan()
    layout = DeploymentLayout(tmp_path / "deployment")
    monkeypatch.setattr(
        cli_dependency_state_store,
        "load_registered_run",
        lambda _path: (plan, layout, {"status": DeploymentRunStatus.PROMOTING.value}),
    )
    monkeypatch.setattr(
        cli_dependency_promotion,
        "prepare_registered_promotion",
        lambda *_args, **_kwargs: pytest.fail("readiness regenerated during recovery"),
    )
    confirmations: list[object] = []
    monkeypatch.setattr(
        cli_dependency_promotion,
        "promote_registered_plan",
        lambda *_args, **kwargs: _record(
            confirmations,
            kwargs["confirmation"],
            {"schema": RUN_SCHEMA, "plan_id": _PLAN_ID, "status": "promoting"},
        ),
    )
    args = cli_commands.parse_cli_arguments(("promote", "--plan", str(tmp_path / "plan.json")))
    cli_handlers._handle_promote(
        args,
        CliExecutionContext(
            lambda: StaticCommandRunner({}),
            TerminalInteraction(
                operator_mode=False,
                capabilities=terminal_capabilities(),
                stdin=sys.stdin,
                stderr=sys.stderr,
                preview_contract_ids=(control_promotion.PROMOTION_READINESS_SCHEMA,),
                may_prompt=True,
                confirmation_prefix=control_promotion.PROMOTION_CONFIRMATION_PREFIX,
            ),
        ),
    )
    assert confirmations == [None]
