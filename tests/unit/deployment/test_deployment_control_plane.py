"""验证 Profile、plan、命令/阶段注册表和统一 Python 运行时边界。"""

from __future__ import annotations

import argparse
import dataclasses
import ipaddress
import json
import os
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import deploy.control_plane.candidate as control_candidate
import deploy.control_plane.contracts as control_contracts
import deploy.control_plane.diagnostics as control_diagnostics
import deploy.control_plane.local_io as control_local_io
import deploy.control_plane.planning as control_planning
import deploy.control_plane.promotion as control_promotion
import deploy.control_plane.runtime_evidence as control_runtime_evidence
import deploy.control_plane.state_store as control_state_store
from agent_contracts.deployment import python_runtime
from agent_contracts.deployment.configuration import (
    DEPLOYMENT_INPUT_SPECS,
    DEPLOYMENT_SECRET_BINDINGS,
    DEPLOYMENT_TLS_BINDINGS,
    DeploymentEdgeExposureField,
    DeploymentInputRole,
    DeploymentInputSpec,
    deployment_edge_exposure_specs,
    deployment_input_specs_by_derived_value_kind,
    deployment_input_specs_by_role,
)
from agent_contracts.deployment.container import (
    DEPLOYMENT_BUILD_RECIPE_SPEC,
    DEPLOYMENT_IMAGE_SPECS,
    DeploymentImageSpec,
)
from agent_contracts.deployment.layout import DeploymentLayout
from agent_contracts.deployment.python_runtime import (
    RELEASE_IDENTITY_SCHEMA,
    current_python_runtime_version,
    load_python_runtime_requirement,
)
from agent_contracts.deployment.release import (
    DEPLOYMENT_IDENTITY_POLICY,
    DEPLOYMENT_PLAN_MODES,
    DEPLOYMENT_PROJECT_NAME_POLICY,
    DEPLOYMENT_RELEASE_INPUT_SPECS,
    DeploymentReleaseInputSpec,
    deployment_file_tree_digest,
    deployment_release_input_specs_by_digest_key,
)
from agent_contracts.deployment.runtime_layout import STORAGE_GENERATION_CONTROL_PATH
from agent_contracts.deployment.storage.generation import (
    STORAGE_GENERATION_STATE_FILE_NAME,
    STORAGE_GENERATION_STATE_FORMAT_VERSION,
    StorageGenerationBindingProjection,
    StorageGenerationCommand,
    StorageGenerationStateProjection,
    StoragePhase,
    StoragePreparationProjection,
    canonical_storage_generation_json_bytes,
    parse_storage_generation_state_bytes,
)
from agent_contracts.runtime_topology import (
    CandidateNetworkPolicy,
    RuntimeServiceRole,
)
from deploy import cli_commands, host_file_security
from deploy.control_plane.candidate import CANDIDATE_PHASES, CandidateExecutor, _candidate_override
from deploy.control_plane.contracts import (
    RUN_SCHEMA,
    CompletedCommand,
    DeploymentControlError,
    DeploymentPhaseSpec,
    NetworkOccupation,
)
from deploy.control_plane.local_io import parse_env_file, validate_control_python_runtime
from deploy.control_plane.planning import (
    _select_candidate_subnet,
    build_plan,
    import_profile,
    load_profile,
    load_release_runtime_policy,
    profile_contract,
)
from deploy.control_plane.promotion import (
    PROMOTION_PHASES,
    PromotionExecutor,
)
from deploy.control_plane.runtime_evidence import (
    assert_backend_runtime,
)
from deploy.control_plane.state_store import (
    active_storage_binding,
)
from deploy.json_contract import canonical_json_bytes
from deploy.temporary_container import TemporaryContainerCleanupError, run_temporary_container
from scripts.common.repository_layout import REPOSITORY_ROOT as _ROOT
from scripts.operations.edge_security import install as edge_install
from scripts.operations.edge_security import runtime as edge_runtime
from scripts.operations.runtime.compose_contract import (
    host_secret_file_requirements,
    settings_deployment_source_names,
)
from tests.unit.deployment.support import (
    SYNTHETIC_BUILD_TIME as _BUILD_TIME,
)
from tests.unit.deployment.support import (
    TEST_CONTROL_ENVIRONMENT,
    plan_source_files,
    plan_source_snapshot,
)
from tests.unit.deployment.support import (
    PlanRunner as _PlanRunner,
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
    write_edge_public_identity as _write_edge_public_identity,
)
from tests.unit.deployment.support import (
    write_env as _write_env,
)

type _CandidateFailureFixture = tuple[
    CandidateExecutor,
    DeploymentPhaseSpec[CandidateExecutor],
    tuple[DeploymentPhaseSpec[CandidateExecutor], ...],
]


def _write_runtime_policy_contract(
    root: Path,
    policy: Mapping[str, object],
    *,
    topology: Mapping[str, object] | None = None,
    release_identity: Mapping[str, object] | None = None,
) -> None:
    """按 release 输入规格写入测试策略、拓扑与发布身份。

    参数:
        root（Path）表示测试 release 根目录。
        policy（Mapping[str, object]）表示待写入的边缘运行策略。
        topology（Mapping[str, object] | None）表示可选拓扑覆盖；为空时复制真源。
        release_identity（Mapping[str, object] | None）表示可选发布身份覆盖。
    """

    specs = deployment_release_input_specs_by_digest_key()
    policy_path = root / specs["runtime_policy_digest"].relative_path
    topology_path = root / specs["runtime_topology_digest"].relative_path
    identity_path = root / specs["release_identity_digest"].relative_path
    policy_path.parent.mkdir(parents=True, exist_ok=True)
    topology_path.parent.mkdir(parents=True, exist_ok=True)
    identity_path.parent.mkdir(parents=True, exist_ok=True)
    policy_path.write_text(
        json.dumps(policy, ensure_ascii=False),
        encoding="utf-8",
    )
    topology_document = (
        dict(topology)
        if topology is not None
        else json.loads((_ROOT / specs["runtime_topology_digest"].relative_path).read_text(encoding="utf-8"))
    )
    topology_path.write_text(
        json.dumps(topology_document, ensure_ascii=False),
        encoding="utf-8",
    )
    identity_document = (
        dict(release_identity)
        if release_identity is not None
        else json.loads((_ROOT / specs["release_identity_digest"].relative_path).read_text(encoding="utf-8"))
    )
    identity_path.write_text(
        json.dumps(identity_document, ensure_ascii=False),
        encoding="utf-8",
    )


def _full_environment_values(tmp_path: Path) -> dict[str, str]:
    """从当前契约构造全部非派生键和规范材料路径的 env 投影。

    参数:
        tmp_path（Path）表示当前测试独占的临时目录。

    返回:
        dict[str, str]: 已替换实例、Secret 与 TLS 路径并移除派生键的环境映射。
    """

    template = parse_env_file(_ROOT / "deploy" / "env.template", label="template")
    roots_parent = tmp_path.parent
    roles = deployment_input_specs_by_role()
    template[roles["instance_root"].name] = str(roots_parent / f"{tmp_path.name}-instance")
    template[roles["plugin_configuration_file"].name] = str(roots_parent / f"{tmp_path.name}-plugins" / "plugins.json")
    template[roles["public_bindings"].name] = '[{"bind_ipv4":"192.0.2.10","port":19081}]'
    template[roles["edge_source_cidrs"].name] = "198.51.100.20/32"
    secret_root = roots_parent / f"{tmp_path.name}-secrets"
    tls_root = roots_parent / f"{tmp_path.name}-tls"
    for secret_binding in DEPLOYMENT_SECRET_BINDINGS:
        template[secret_binding.host_environment_name] = str(secret_root / secret_binding.canonical_file_name)
    for tls_binding in DEPLOYMENT_TLS_BINDINGS:
        template[tls_binding.host_environment_name] = str(tls_root / tls_binding.canonical_file_name)
    for derived_name in profile_contract(_ROOT).derived_names:
        template.pop(derived_name)
    return template


def _candidate_failure_executor(
    context: control_contracts.DeploymentPlanContext,
    monkeypatch: pytest.MonkeyPatch,
    *,
    rollback: Callable[[CandidateExecutor], None],
) -> _CandidateFailureFixture:
    """让 backend 失败，并把指定 inverse 装入同一阶段注册表。

    参数:
        context（control_contracts.DeploymentPlanContext）表示已闭合候选计划上下文。
        monkeypatch（pytest.MonkeyPatch）表示当前测试的替换边界。
        rollback（Callable[[CandidateExecutor], None]）表示待验证的 backend inverse。

    返回:
        _CandidateFailureFixture: 执行器、失败阶段及替换后的完整阶段闭集。
    """

    def fail_backend(executor: CandidateExecutor) -> None:
        """在 backend 阶段抛出包含资源角色的合成失败。

        参数:
            executor（CandidateExecutor）表示正处于 backend 阶段的候选执行器。
        """

        raise RuntimeError(str(executor._inflight_phase().resource_role))

    phases = tuple(
        dataclasses.replace(
            phase,
            action=(fail_backend if phase.resource_role == "backend" else phase.action),
            rollback=(rollback if phase.resource_role == "backend" else phase.rollback),
        )
        for phase in CANDIDATE_PHASES
    )
    monkeypatch.setattr(control_candidate, "CANDIDATE_PHASES", phases)
    monkeypatch.setattr(
        CandidateExecutor,
        "_verify_completed_evidence",
        lambda self: None,
    )
    executor = CandidateExecutor(context, _PlanRunner())
    backend_phase = next(phase for phase in phases if phase.resource_role == "backend")
    backend_phase_index = phases.index(backend_phase)
    executor.run["completed_phases"] = [phase.name for phase in phases[:backend_phase_index]]
    executor.run["phase_evidence"] = {phase.name: {"synthetic": True} for phase in phases[:backend_phase_index]}
    return executor, backend_phase, phases


def _phase_rollback_recorder(
    observed: list[str],
    phase_name: str,
) -> Callable[[PromotionExecutor], None]:
    """绑定阶段名并返回符合正式 inverse 协议的记录器。

    参数:
        observed（list[str]）表示按调用顺序收集阶段名的列表。
        phase_name（str）表示当前记录器绑定的阶段名。

    返回:
        Callable[[PromotionExecutor], None]: 仅追加绑定阶段名的 inverse 替身。
    """

    def record(_executor: PromotionExecutor) -> None:
        """记录绑定阶段，不读取或修改正式执行器。

        参数:
            _executor（PromotionExecutor）表示为满足 inverse 协议接收的执行器。
        """

        observed.append(phase_name)

    return record


def test_controller_uses_release_python_identity_without_compatibility_floor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """控制器只接受发布选定的精确 Python，较新补丁也不能充当兼容下限。"""

    expected = load_python_runtime_requirement(_ROOT)
    interpreter = SimpleNamespace(version_info=(expected.major, expected.minor, expected.patch))
    monkeypatch.setattr(python_runtime, "sys", interpreter)

    assert validate_control_python_runtime(_ROOT) == expected
    assert current_python_runtime_version() == expected
    assert (_ROOT / ".python-version").read_text(encoding="utf-8").strip() == expected.value

    interpreter.version_info = (expected.major, expected.minor, expected.patch + 1)
    with pytest.raises(DeploymentControlError) as mismatch:
        validate_control_python_runtime(_ROOT)
    assert mismatch.value.diagnostics[0].code == "PYTHON_RUNTIME_IDENTITY_MISMATCH"


def test_edge_primitives_share_the_current_registered_release(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """边缘命令只从本次登记目录取得解释器、策略、源码和运行环境。"""

    release = tmp_path / "release"
    calls: list[
        tuple[
            tuple[str, ...],
            Path | None,
            Mapping[str, str] | None,
        ]
    ] = []

    class RecordingRunner:
        """记录边缘安装命令的工作目录和显式环境。"""

        @property
        def control_environment(self) -> Mapping[str, str]:
            """返回边缘运行时验证继承的测试宿主环境。

            返回:
                Mapping[str, str]: 测试共享的固定 PATH、locale 与本地 Docker context。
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
            """保存调用并返回成功结果。"""

            _ = check, execution_policy
            command = tuple(args)
            calls.append((command, cwd, env))
            return CompletedCommand(command, 0, "", "")

    runner = RecordingRunner()
    installer_policy = load_release_runtime_policy(_ROOT)
    monkeypatch.setattr(control_planning, "load_release_runtime_policy", lambda _root: installer_policy)
    monkeypatch.setattr(
        control_promotion,
        "load_release_runtime_policy",
        lambda _root: installer_policy,
    )
    python_bindings: list[Path] = []

    def registered_python(root: Path) -> Path:
        python_bindings.append(root)
        return Path(sys.executable)

    monkeypatch.setattr(control_promotion, "registered_management_python", registered_python)
    control_promotion._validate_edge_release_materials(
        release,
        runner=runner,
    )
    control_promotion._install_edge_release(
        release,
        runner=runner,
    )
    control_promotion._run_edge_runtime(
        release,
        load_release_runtime_policy(_ROOT),
        runner,
    )

    assert len(calls) == 3
    assert python_bindings == [release] * 3
    for command, cwd, environment in calls[:2]:
        assert cwd == release
        assert environment is not None
        assert environment["PYTHONPATH"].split(os.pathsep) == [
            (release / "src").as_posix(),
            release.as_posix(),
        ]
        assert "PATH" not in environment
        assert command[:3] == (
            sys.executable,
            "-m",
            edge_install.__name__,
        )
        assert command[command.index("--release-root") + 1] == str(release)
        assert command[command.index("--operator-executable") + 1] == str(
            installer_policy.policy.systemd.operator_executable
        )
    assert calls[0][0][-1] == edge_install.EdgeInstallCommand.VALIDATE_MATERIALS.value
    assert calls[1][0][-1] == edge_install.EdgeInstallCommand.INSTALL.value
    runtime_command, runtime_cwd, runtime_environment = calls[2]
    installer_environment = calls[0][2]
    assert runtime_cwd == release
    assert runtime_environment is not None
    assert installer_environment is not None
    assert {name: value for name, value in installer_environment.items() if name != "PYTHONPATH"} == runtime_environment
    assert set(installer_environment) - set(runtime_environment) == {"PYTHONPATH"}
    assert "PYTHONPATH" not in runtime_environment
    assert runtime_command[0] == sys.executable
    assert runtime_command[-1] == "validate"


def test_release_host_python_environment_resolves_src_before_repository_root(
    tmp_path: Path,
) -> None:
    """隔离宿主解释器同时解析正式 ``src`` 包和仓库级控制模块，正式包优先。"""

    release_root = tmp_path / "release"
    source_package = release_root / "src" / "identity_probe"
    flat_package = release_root / "identity_probe"
    control_package = release_root / "control_probe"
    for path in (source_package, flat_package, control_package):
        path.mkdir(parents=True)
    (source_package / "__init__.py").write_text("VALUE = 'src'\n", encoding="utf-8")
    (flat_package / "__init__.py").write_text("VALUE = 'root'\n", encoding="utf-8")
    (control_package / "__init__.py").write_text("VALUE = 'root'\n", encoding="utf-8")

    completed = subprocess.run(
        (
            sys.executable,
            "-B",
            "-S",
            "-c",
            "import sys; assert sys.flags.no_site; import control_probe, identity_probe; "
            "print(f'{identity_probe.VALUE}:{control_probe.VALUE}')",
        ),
        cwd=tmp_path,
        env=control_local_io.isolated_host_python_environment(import_root=release_root),
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert completed.returncode == 0, completed.stderr
    assert completed.stdout == "src:root\n"


def test_deployment_identity_policy_projects_every_plan_identity() -> None:
    """修改一个合成身份策略即可同步传播全部计划身份，而无需控制器列表。"""

    policy = type(DEPLOYMENT_IDENTITY_POLICY)(
        candidate_digest_length=9,
        generation_digest_length=10,
        instance_digest_offset=11,
        instance_digest_length=12,
        release_commit_length=13,
        release_tree_length=14,
        release_seed_length=15,
    )
    seed = "b" * 64
    commit = "c" * 40
    tree = "d" * 64
    recipe = "e" * 64

    assert policy.candidate_ref(seed) == f"candidate-{'b' * 9}"
    generation_ref = policy.storage_generation_ref(seed)
    instance_ref = policy.storage_instance_ref(seed)
    assert generation_ref == f"generation-{'b' * 10}"
    assert instance_ref == f"instance-{'b' * 12}"
    assert policy.is_storage_generation_ref(generation_ref) is True
    assert policy.is_storage_instance_ref(instance_ref) is True
    assert policy.is_storage_generation_ref(f"generation-{'b' * 9}") is False
    assert policy.is_storage_instance_ref(f"instance-{'B' * 12}") is False
    assert policy.release_id(commit, tree, seed) == (f"{'c' * 13}-{'d' * 14}-{'b' * 15}")
    assert policy.image_tag(commit, recipe) == f"{commit}-{recipe}"


def test_candidate_project_policy_restores_registered_project_without_a_second_route() -> None:
    """候选创建和历史清理从同一引用得到完全相同的 Compose 项目名。"""

    seed = "f" * 64
    candidate_ref = DEPLOYMENT_IDENTITY_POLICY.candidate_ref(seed)

    assert DEPLOYMENT_PROJECT_NAME_POLICY.candidate(seed) == (
        DEPLOYMENT_PROJECT_NAME_POLICY.candidate_from_ref(candidate_ref)
    )
    with pytest.raises(ValueError):
        DEPLOYMENT_PROJECT_NAME_POLICY.candidate_from_ref("release-not-candidate")


def test_command_parser_and_candidate_phase_graph_have_one_registry() -> None:
    """命令与阶段名称只由各自注册表生成，且候选链没有分叉或重复。"""

    parser = cli_commands.build_parser()
    subparsers_action = next(action for action in parser._actions if isinstance(action, argparse._SubParsersAction))
    assert set(subparsers_action.choices) == {spec.name for spec in cli_commands.COMMAND_SPECS}
    mode_action = next(action for action in subparsers_action.choices["plan"]._actions if action.dest == "mode")
    assert tuple(mode_action.choices) == DEPLOYMENT_PLAN_MODES
    assert len({phase.name for phase in CANDIDATE_PHASES}) == len(CANDIDATE_PHASES)
    assert CANDIDATE_PHASES[0].predecessor is None
    assert all(
        current.predecessor == previous.name
        for previous, current in zip(
            CANDIDATE_PHASES,
            CANDIDATE_PHASES[1:],
            strict=False,
        )
    )
    assert all(phase.resume_verifier is not None and phase.rollback is not None for phase in PROMOTION_PHASES)
    assert PROMOTION_PHASES[0].predecessor is None
    assert all(
        current.predecessor == previous.name
        for previous, current in zip(
            PROMOTION_PHASES,
            PROMOTION_PHASES[1:],
            strict=False,
        )
    )


@pytest.mark.parametrize(
    ("host_platform", "effective_uid", "expected_code"),
    [
        pytest.param("win32", None, "DEPLOYMENT_HOST_UNSUPPORTED", id="windows"),
        pytest.param("darwin", 0, "DEPLOYMENT_HOST_UNSUPPORTED", id="darwin-root"),
        pytest.param("freebsd14", 0, "DEPLOYMENT_HOST_UNSUPPORTED", id="freebsd-root"),
        pytest.param("linux", None, "DEPLOYMENT_HOST_UNSUPPORTED", id="linux-uid-unavailable"),
        pytest.param("linux", 1000, "DEPLOYMENT_ROOT_REQUIRED", id="linux-unprivileged"),
        pytest.param("linux", 0, None, id="linux-root"),
    ],
)
def test_host_boundary_requires_linux_root(
    monkeypatch: pytest.MonkeyPatch,
    host_platform: str,
    effective_uid: int | None,
    expected_code: str | None,
) -> None:
    """宿主权限边界只接受 Linux root；其他 POSIX 宿主不能借相同 UID 通过。"""

    monkeypatch.setattr(control_local_io, "sys", SimpleNamespace(platform=host_platform))
    monkeypatch.setattr(
        control_local_io,
        "os",
        SimpleNamespace(
            name="nt" if host_platform == "win32" else "posix",
            geteuid=None if effective_uid is None else lambda: effective_uid,
        ),
    )
    if expected_code is None:
        control_local_io.require_linux_root_host()
    else:
        with pytest.raises(DeploymentControlError) as captured:
            control_local_io.require_linux_root_host()
        assert captured.value.diagnostics[0].code == expected_code


def test_secret_catalog_projects_settings_sources_and_permission_contract() -> None:
    """登记 Secret 的 Settings 来源与宿主权限必须消费同一绑定目录。"""

    sources = settings_deployment_source_names()
    requirements = {requirement.environment_name: requirement for requirement in host_secret_file_requirements()}
    assert set(requirements) == {binding.host_environment_name for binding in DEPLOYMENT_SECRET_BINDINGS}
    for binding in DEPLOYMENT_SECRET_BINDINGS:
        assert sources[binding.settings_field_name] == binding.host_environment_name
        requirement = requirements[binding.host_environment_name]
        assert requirement.allow_empty is binding.allow_empty
        assert requirement.max_bytes == binding.max_bytes
        assert requirement.mode == binding.mode


def test_storage_secrets_are_bound_to_each_instance_not_the_shared_profile(tmp_path: Path) -> None:
    """同一共享 Profile 下的候选与正式实例不能复用数据库角色或治理密钥。"""
    candidate, production, shared = (tmp_path / name for name in ("candidate", "production", "shared"))
    storage = [item for item in DEPLOYMENT_SECRET_BINDINGS if item.instance_owned]
    assert {item.content_kind for item in storage} == {"postgres_profile", "backup_key"}
    for item in storage:
        candidate_path = item.host_path(instance_root=candidate, shared_root=shared)
        production_path = item.host_path(instance_root=production, shared_root=shared)
        assert candidate_path.is_relative_to(candidate)
        assert production_path.is_relative_to(production)
        assert candidate_path != production_path
    for item in DEPLOYMENT_SECRET_BINDINGS:
        if not item.instance_owned:
            assert item.host_path(instance_root=candidate, shared_root=shared) == (
                item.host_path(instance_root=production, shared_root=shared))


def test_image_catalog_is_the_single_build_recipe_projection() -> None:
    """镜像仓库、Dockerfile、构建源和构建族根身份绑定必须在一个目录闭合。"""

    by_role = {spec.role: spec for spec in DEPLOYMENT_IMAGE_SPECS}
    assert by_role["operations"].build_family_root_role == by_role["backend"].role
    assert all(spec.dockerfile.endswith(".Dockerfile") for spec in by_role.values())
    assert {
        environment_name for spec in by_role.values() for environment_name in spec.build_source_environment_names
    } == {spec.name for spec in DEPLOYMENT_INPUT_SPECS if spec.value_kind == "build_source"}
    synthetic = DeploymentImageSpec(
        role="synthetic",
        repository="synthetic-repository",
        dockerfile="deploy/synthetic.Dockerfile",
        dockerignore="deploy/synthetic.Dockerfile.dockerignore",
        build_target="synthetic-runtime",
        compose_service=False,
        build_source_environment_names=("SYNTHETIC_BUILD_SOURCE",),
    )
    extended = (*DEPLOYMENT_IMAGE_SPECS, synthetic)
    synthetic_input = DeploymentInputSpec(
        "SYNTHETIC_BUILD_SOURCE",
        "profile",
        False,
        value_kind="build_source",
    )
    extended_inputs = (*DEPLOYMENT_INPUT_SPECS, synthetic_input)
    assert synthetic.dockerfile in DEPLOYMENT_BUILD_RECIPE_SPEC.input_paths(
        extended,
        DEPLOYMENT_RELEASE_INPUT_SPECS,
    )
    assert "SYNTHETIC_BUILD_SOURCE" in DEPLOYMENT_BUILD_RECIPE_SPEC.build_source_environment_names(
        extended,
        extended_inputs,
    )
    with pytest.raises(RuntimeError, match="一一闭集"):
        DEPLOYMENT_BUILD_RECIPE_SPEC.build_source_environment_names(
            extended,
            DEPLOYMENT_INPUT_SPECS,
        )
    synthetic_release_input = DeploymentReleaseInputSpec(
        "synthetic_digest",
        "src/agent_contracts/synthetic.json",
        True,
        False,
    )
    assert synthetic_release_input.relative_path in DEPLOYMENT_BUILD_RECIPE_SPEC.input_paths(
        DEPLOYMENT_IMAGE_SPECS,
        (*DEPLOYMENT_RELEASE_INPUT_SPECS, synthetic_release_input),
    )
    assert {phase.resource_role for phase in CANDIDATE_PHASES if phase.resource_role is not None} == {
        spec.role for spec in DEPLOYMENT_IMAGE_SPECS
    }


def test_runtime_policy_compose_projection_is_validated_from_contracts(
    tmp_path: Path,
) -> None:
    """runtime-policy 只可保存中央布局与 release 输入的受校验跨语言投影。"""

    assert load_release_runtime_policy(_ROOT).source["compose"]
    runtime_policy_spec = deployment_release_input_specs_by_digest_key()["runtime_policy_digest"]
    source_policy_path = _ROOT / runtime_policy_spec.relative_path
    policy = json.loads(source_policy_path.read_text(encoding="utf-8"))
    policy["compose"]["environment_file"] = "alternate.env"
    _write_runtime_policy_contract(tmp_path, policy)

    with pytest.raises(DeploymentControlError) as captured:
        load_release_runtime_policy(tmp_path)
    assert captured.value.diagnostics[0].code == "RUNTIME_POLICY_COMPOSE_PROJECTION_DRIFT"

    policy = json.loads(source_policy_path.read_text(encoding="utf-8"))
    policy["compose"]["production_override_file"] = "deploy/alternate.yml"
    _write_runtime_policy_contract(tmp_path, policy)

    with pytest.raises(DeploymentControlError) as captured:
        load_release_runtime_policy(tmp_path)
    assert captured.value.diagnostics[0].code == "RUNTIME_POLICY_COMPOSE_PROJECTION_DRIFT"


@pytest.mark.parametrize(
    ("identity_schema", "policy_schema", "valid"),
    (
        (RELEASE_IDENTITY_SCHEMA, RELEASE_IDENTITY_SCHEMA, True),
        (RELEASE_IDENTITY_SCHEMA, "lyraflockReleaseIdentity/v9", False),
        ("lyraflockReleaseIdentity/v9", "lyraflockReleaseIdentity/v9", False),
    ),
)
def test_release_policy_requires_current_identity_and_matching_projection(
    tmp_path: Path,
    identity_schema: str,
    policy_schema: str,
    valid: bool,
) -> None:
    """发布身份只接受当前 Schema，策略投影必须与其一致。"""
    identity = json.loads((_ROOT / "release/current.json").read_text(encoding="utf-8"))
    identity["schema"] = identity_schema
    policy = json.loads((_ROOT / "deploy/runtime-policy.json").read_text(encoding="utf-8"))
    policy["compose"]["release_identity_schema"] = policy_schema
    _write_runtime_policy_contract(tmp_path, policy, release_identity=identity)
    if valid:
        loaded = control_planning.load_release_runtime_policy(tmp_path)
        assert loaded.policy.compose.release_identity_schema == identity_schema
    else:
        with pytest.raises(DeploymentControlError) as captured:
            control_planning.load_release_runtime_policy(tmp_path)
        assert captured.value.diagnostics[0].code == "RUNTIME_POLICY_COMPOSE_PROJECTION_DRIFT"


@pytest.mark.parametrize("version", (6, 7, 8))
def test_runtime_policy_rejects_retired_schema_without_projection(tmp_path: Path, version: int) -> None:
    """版本不匹配直接拒绝，不能仅改写 Schema 后按当前合同加载。"""
    policy = json.loads((_ROOT / "deploy/runtime-policy.json").read_bytes())
    policy["schema"] = f"lyraflockEdgeRuntimePolicy/v{version}"
    _write_runtime_policy_contract(tmp_path, policy)
    with pytest.raises(DeploymentControlError):
        control_planning.load_release_runtime_policy(tmp_path)


def test_runtime_policy_acl_environment_projection_uses_input_roles(
    tmp_path: Path,
) -> None:
    """ACL 环境键必须由输入职责投影，策略文件不得形成第二份独立变量表。"""

    loaded = load_release_runtime_policy(_ROOT)
    roles = deployment_input_specs_by_role()
    assert (
        loaded.policy.acl.source_cidr_environment,
        loaded.policy.acl.bindings_environment,
    ) == (
        roles["edge_source_cidrs"].name,
        roles["public_bindings"].name,
    )

    runtime_policy_spec = deployment_release_input_specs_by_digest_key()["runtime_policy_digest"]
    source_policy_path = _ROOT / runtime_policy_spec.relative_path
    policy = json.loads(source_policy_path.read_text(encoding="utf-8"))
    policy["acl"]["bindings_environment"] = "SYNTHETIC_PUBLIC_BINDINGS"
    _write_runtime_policy_contract(tmp_path, policy)

    with pytest.raises(DeploymentControlError) as captured:
        load_release_runtime_policy(tmp_path)

    assert captured.value.diagnostics[0].code == "RUNTIME_POLICY_ACL_PROJECTION_DRIFT"


def test_runtime_policy_type_and_cross_language_checks_share_one_file_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """类型化策略与控制面投影校验必须消费同一次稳定读取结果。"""

    policy_spec = deployment_release_input_specs_by_digest_key()["runtime_policy_digest"]
    policy_path = _ROOT / policy_spec.relative_path
    original_read = edge_runtime.read_stable_bounded_file
    policy_reads = 0

    def count_policy_read(
        path: Path,
        *,
        maximum_bytes: int,
        label: str,
        allow_empty: bool = True,
    ) -> bytes:
        """记录策略读取次数并委托唯一稳定文件读取原语。"""

        nonlocal policy_reads
        if path == policy_path:
            policy_reads += 1
        return original_read(
            path,
            maximum_bytes=maximum_bytes,
            label=label,
            allow_empty=allow_empty,
        )

    monkeypatch.setattr(
        edge_runtime,
        "read_stable_bounded_file",
        count_policy_read,
    )

    assert load_release_runtime_policy(_ROOT).source["schema"]
    assert policy_reads == 1


def test_runtime_policy_reuses_strict_typed_loader_before_projection_checks(
    tmp_path: Path,
) -> None:
    """控制器不得只挑选所需字段而放过策略未知项或非法生命周期结构。"""

    runtime_policy_spec = deployment_release_input_specs_by_digest_key()["runtime_policy_digest"]
    source_policy_path = _ROOT / runtime_policy_spec.relative_path
    policy = json.loads(source_policy_path.read_text(encoding="utf-8"))
    policy["systemd"]["unexpected"] = "must-fail"
    _write_runtime_policy_contract(tmp_path, policy)

    with pytest.raises(DeploymentControlError) as captured:
        load_release_runtime_policy(tmp_path)

    assert captured.value.diagnostics[0].code == "RUNTIME_POLICY_INVALID"
    runtime_policy_path = tmp_path / runtime_policy_spec.relative_path
    assert captured.value.human_locations == (runtime_policy_path.as_posix(),)


def test_deployment_layout_projects_all_materials_from_one_root(
    tmp_path: Path,
) -> None:
    """release、candidate、journal 与 evidence 均从一个部署根和显式引用派生。"""

    layout = DeploymentLayout(tmp_path / "deployment")
    release = layout.release_layout("release-a")
    candidate = layout.candidate_layout("candidate-a")
    projected = (
        *layout.managed_directories(),
        layout.plan_file("a" * control_local_io.PLAN_ID_HEX_LENGTH),
        layout.run_file("a" * control_local_io.PLAN_ID_HEX_LENGTH),
        layout.candidate_evidence_file("a" * control_local_io.PLAN_ID_HEX_LENGTH),
        release.snapshot_manifest,
        release.profile_snapshot,
        release.resolved_environment,
        release.production_compose_override,
        candidate.instance_root,
        candidate.compose_override,
        candidate.rendered_compose,
    )

    assert all(path == layout.root or layout.root in path.parents for path in projected)
    assert set(release.candidate_generated_files) < set(release.generated_files)
    assert set(release.generated_files) - set(release.candidate_generated_files) == {
        release.production_compose_override
    }
    with pytest.raises(ValueError, match="安全路径组件"):
        layout.release_layout("../alternate")


@pytest.mark.parametrize("update", [
    {"DEPLOYMENT_PROFILE_SCHEMA": "lyraflockDeploymentProfile/v2"},
    {"APP_PUBLIC_BIND_ADDRESS": "192.0.2.10", "APP_PUBLIC_PORT": "19443"},
    {"LYRAFLOCK_AI_IDENTITY_ACCESS_BASE_URL": "https://business.invalid"},
])
def test_profile_rejects_retired_contracts_without_rewriting(tmp_path: Path, update: dict[str, str]) -> None:
    """当前 Profile 合同拒绝退休版本与配置键，加载失败后保留输入原字节。"""
    values = _profile_values(tmp_path)
    values.update(update)
    profile = tmp_path / "retired.env"
    _write_env(profile, values)
    original = profile.read_bytes()
    with pytest.raises(DeploymentControlError):
        load_profile(profile, profile_contract(_ROOT))
    assert profile.read_bytes() == original


def test_generated_bindings_keep_pairs_without_cartesian_expansion() -> None:
    """三个登记对只发布三个端口映射，多个来源共享同一组监听。"""
    bindings = [
        {"bind_ipv4": "192.0.2.10", "port": 19443},
        {"bind_ipv4": "192.0.2.11", "port": 19443},
        {"bind_ipv4": "192.0.2.11", "port": 19444},
    ]
    exposure = edge_runtime.ProductionEdgeExposure.parse(
        public_bindings=json.dumps(bindings), source_cidr="198.51.100.10/32 198.51.100.11/32")
    result = control_runtime_evidence.production_bindings_override(
        topology=control_planning.load_release_topology(_ROOT), exposure=exposure).decode()
    assert result.count("      - target:") == 3
    assert result.count('host_ip: "192.0.2.10"') == 1
    assert result.count('host_ip: "192.0.2.11"') == 2
    assert result.count('published: "19443"') == 2
    assert result.count('published: "19444"') == 1


@pytest.mark.parametrize("missing_role", ("secret_root", "knowledge_installation"))
def test_profile_rejects_derived_keys_and_aggregates_independent_issues(
    tmp_path: Path,
    missing_role: DeploymentInputRole,
) -> None:
    """派生键、未知键和缺少必填绑定必须一次聚合且不回显值。"""

    contract = profile_contract(_ROOT)
    values = _profile_values(tmp_path)
    missing_name = deployment_input_specs_by_role()[missing_role].name
    values.pop(missing_name)
    values[deployment_input_specs_by_derived_value_kind()["build_commit"].name] = "must-not-render"
    values["UNKNOWN_DEPLOYMENT_KEY"] = "must-not-render"
    profile = tmp_path / "profile.env"
    _write_env(profile, values)

    with pytest.raises(DeploymentControlError) as captured:
        load_profile(profile, contract)

    codes = {issue.code for issue in captured.value.diagnostics}
    assert "PROFILE_DERIVED_KEY_FORBIDDEN" in codes
    assert "PROFILE_UNKNOWN_KEY" in codes
    assert "PROFILE_REQUIRED_KEY_MISSING" in codes
    assert any(issue.code == "PROFILE_REQUIRED_KEY_MISSING" and issue.key == missing_name
               for issue in captured.value.diagnostics)
    assert "must-not-render" not in str(captured.value.diagnostics)
    assert captured.value.human_locations == (profile.as_posix(),)


def test_profile_input_specs_validate_without_exposing_invalid_values(
    tmp_path: Path,
) -> None:
    """端口和构建源必须由输入规格失败关闭，诊断不得回显原值。"""

    contract = profile_contract(_ROOT)
    values = _profile_values(tmp_path)
    port_spec = next(spec for spec in DEPLOYMENT_INPUT_SPECS if spec.value_kind == "public_bindings")
    build_source_spec = next(spec for spec in DEPLOYMENT_INPUT_SPECS if spec.value_kind == "build_source")
    values[port_spec.name] = "70000"
    values[build_source_spec.name] = _synthetic_sensitive_url("operator:secret@example.invalid/simple")
    profile = tmp_path / "profile.env"
    _write_env(profile, values)

    with pytest.raises(DeploymentControlError) as captured:
        load_profile(profile, contract)

    issues = captured.value.diagnostics
    assert [issue.code for issue in issues].count("PROFILE_VALUE_INVALID") == 2
    assert all(issue.code != "PROFILE_EDGE_EXPOSURE_INVALID" for issue in issues)
    assert "operator" not in str(issues)
    assert "secret" not in str(issues)


def test_deployment_inputs_project_every_independent_edge_field() -> None:
    """部署输入投影必须与可独立安装的边缘入口字段闭集等价。"""

    assert set(deployment_edge_exposure_specs()) == {"bindings", "source_cidr"}


@pytest.mark.parametrize(
    ("field", "invalid_value"),
    (
        ("bindings", '[{"bind_ipv4":"127.0.0.1","port":19081}]'),
        ("source_cidr", "127.0.0.1/32"),
    ),
)
def test_profile_edge_exposure_diagnostic_identifies_authoritative_input(
    tmp_path: Path,
    field: DeploymentEdgeExposureField,
    invalid_value: str,
) -> None:
    """跨字段边缘校验必须指向输入职责登记的真实键。"""

    contract = profile_contract(_ROOT)
    values = _profile_values(tmp_path)
    spec = deployment_edge_exposure_specs()[field]
    values[spec.name] = invalid_value
    profile = tmp_path / "profile.env"
    _write_env(profile, values)

    with pytest.raises(DeploymentControlError) as captured:
        load_profile(profile, contract)

    issues = [issue for issue in captured.value.diagnostics if issue.code == "PROFILE_EDGE_EXPOSURE_INVALID"]
    assert len(issues) == 1
    assert issues[0].key == spec.name
    assert issues[0].reason
    assert issues[0].remediation


@pytest.mark.parametrize("case", (
    "current", "defaults-only", "unknown-schema", "secret-disclosure", "wrong-environment",
    "bad-literal",
))
def test_configuration_projection_preserves_defaults_without_loosening_disclosure(
    tmp_path: Path, case: str,
) -> None:
    """当前投影提供默认值；未知格式、身份错配或越权披露声明不能进入部署计划。"""
    path = Path("src/agent_contracts/runtime_configuration_deployment.json")
    document = json.loads((_ROOT / path).read_text(encoding="utf-8"))
    if case == "defaults-only":
        document["schema"] = "lyraflockRuntimeConfigurationDeployment/v2"
        document.pop("deployment_export_fields")
    elif case == "unknown-schema":
        document["schema"] = "lyraflockRuntimeConfigurationDeployment/v999"
    elif case == "secret-disclosure":
        document["deployment_export_fields"]["LYRAFLOCK_AI_WB_IDENTITY_POSTGRES_SECRET_FILE"]["value_kind"] = "integer"
    elif case == "wrong-environment":
        document["deployment_export_fields"]["LYRAFLOCK_AI_PORT"]["field_name"] = "synthetic_other"
    elif case == "bad-literal":
        document["deployment_export_fields"]["LYRAFLOCK_AI_LOG_LEVEL"]["allowed_values"] = [{"opaque": "not-a-value"}]
    target = tmp_path / path
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps(document), encoding="utf-8")
    if case == "current":
        defaults = control_planning._settings_operator_environment_defaults(tmp_path)
        assert defaults == document["operator_environment_defaults"]
    else:
        with pytest.raises(DeploymentControlError) as rejected:
            control_planning._settings_operator_environment_defaults(tmp_path)
        assert rejected.value.diagnostics[0].code == "RUNTIME_CONFIGURATION_DEPLOYMENT_INVALID"


@pytest.mark.parametrize(
    "mutation",
    ("unknown-key", "default-drift", "derived-value"),
)
def test_profile_contract_rejects_template_projection_drift(
    tmp_path: Path,
    mutation: str,
) -> None:
    """模板额外键、默认漂移和派生值都不得形成另一套可运行配置真源。"""

    deployment_directory = tmp_path / "deploy"
    contract_directory = tmp_path / "src" / "agent_contracts"
    deployment_directory.mkdir()
    contract_directory.mkdir(parents=True)
    template = (_ROOT / "deploy" / "env.template").read_text(encoding="utf-8")
    projection = json.loads(
        (_ROOT / "src" / "agent_contracts" / "runtime_configuration_deployment.json").read_text(encoding="utf-8")
    )
    if mutation == "unknown-key":
        expected_key = "LYRAFLOCK_AI_UNREGISTERED_SETTING"
        template += f"{expected_key}=value\n"
    elif mutation == "default-drift":
        expected_key = next(iter(projection["operator_environment_defaults"]))
        projection["operator_environment_defaults"][expected_key] = "synthetic-drift"
    else:
        expected_key = deployment_input_specs_by_derived_value_kind()["storage_generation"].name
        template = template.replace(
            f"{expected_key}=",
            f"{expected_key}=stale-default",
            1,
        )
    (deployment_directory / "env.template").write_text(template, encoding="utf-8")
    (contract_directory / "runtime_configuration_deployment.json").write_text(
        json.dumps(projection, ensure_ascii=False),
        encoding="utf-8",
    )

    with pytest.raises(DeploymentControlError) as captured:
        profile_contract(tmp_path)

    assert [item.code for item in captured.value.diagnostics] == ["ENV_TEMPLATE_PROJECTION_DRIFT"]
    assert captured.value.diagnostics[0].key == expected_key


def _synthetic_sensitive_url(authority_and_path: str) -> str:
    """在运行时组装仅供脱敏测试使用的无效凭据 URL。

    参数:
        authority_and_path（str）表示测试专用 authority 与路径片段。

    返回:
        str: 仅用于验证输出脱敏的 HTTPS URL。
    """

    return "https" + "://" + authority_and_path


def test_active_storage_binding_uses_exact_versioned_contract_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """宿主控制器只读当前状态文件；其他状态材料不能被解释为空实例或用作版本回退。"""

    monkeypatch.setattr(
        host_file_security,
        "validate_root_exclusive_directory_chain",
        lambda *_args: None,
    )
    assert active_storage_binding(tmp_path / "not-created") is None
    control = tmp_path / STORAGE_GENERATION_CONTROL_PATH
    control.mkdir(parents=True)
    if os.name == "posix":
        monkeypatch.setattr(host_file_security, "CONTROL_UID", os.getuid())
        monkeypatch.setattr(host_file_security, "CONTROL_GID", os.getgid())
        tmp_path.chmod(0o700)
        control.chmod(0o700)
    decoy = control / "storage-generation-state-v999.json"
    decoy.write_text("{}", encoding="utf-8")
    with pytest.raises(DeploymentControlError) as missing_current:
        active_storage_binding(tmp_path)
    assert missing_current.value.diagnostics[0].code == "ACTIVE_STORAGE_STATE_INVALID"
    assert decoy.read_bytes() == b"{}"

    (control / STORAGE_GENERATION_STATE_FILE_NAME).write_bytes(b"{}")
    with pytest.raises(DeploymentControlError) as captured:
        active_storage_binding(tmp_path)
    assert captured.value.diagnostics[0].code == "ACTIVE_STORAGE_STATE_INVALID"


def test_uninitialized_storage_still_requires_a_trusted_existing_parent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """实例根尚未创建只表示 empty，不能绕过其现有父目录的独占身份检查。"""

    def reject_untrusted_parent(*_args: object) -> None:
        """模拟 Profile 指向的现有父链不满足 root 独占合同。"""

        raise OSError

    monkeypatch.setattr(
        host_file_security,
        "validate_root_exclusive_directory_chain",
        reject_untrusted_parent,
    )

    with pytest.raises(DeploymentControlError) as captured:
        active_storage_binding(tmp_path / "not-created")

    assert captured.value.diagnostics[0].code == "ACTIVE_STORAGE_STATE_INVALID"


def test_full_env_import_collapses_canonical_secret_and_tls_roots(
    tmp_path: Path,
) -> None:
    """完整 env 只读取路径并折叠 Secret 与 TLS 根，不读取任何 Secret 内容。"""

    template = _full_environment_values(tmp_path)
    roles = deployment_input_specs_by_role()
    secret_roots = {Path(template[binding.host_environment_name]).parent for binding in DEPLOYMENT_SECRET_BINDINGS}
    tls_roots = {Path(template[binding.host_environment_name]).parent for binding in DEPLOYMENT_TLS_BINDINGS}
    assert len(secret_roots) == 1
    assert len(tls_roots) == 1
    secret_root = next(iter(secret_roots))
    tls_root = next(iter(tls_roots))
    full_env = tmp_path / "full.env"
    output = tmp_path / "profile.env"
    _write_env(full_env, template)

    result = import_profile(
        protected_instances_file=tmp_path / "protected-instances.json",
        knowledge_installation=tmp_path / "knowledge-installation.json",
        env_file=full_env,
        output=output,
        source_root=_ROOT,
    )
    profile = parse_env_file(output, label="profile")

    assert result["secret_files_read"] is False
    assert profile[roles["secret_root"].name] == str(secret_root)
    assert profile[roles["edge_tls_root"].name] == str(tls_root)
    assert profile[roles["knowledge_installation"].name] == str(tmp_path / "knowledge-installation.json")
    assert all(binding.host_environment_name not in profile for binding in DEPLOYMENT_SECRET_BINDINGS)
    original = output.read_bytes()
    with pytest.raises(DeploymentControlError) as captured:
        import_profile(
            protected_instances_file=tmp_path / "protected-instances.json",
            knowledge_installation=tmp_path / "knowledge-installation.json",
            env_file=full_env, output=output, source_root=_ROOT,
        )
    assert captured.value.diagnostics[0].code == "ATOMIC_WRITE_FAILED"
    assert output.read_bytes() == original
    assert not tuple(output.parent.glob(f".{output.name}.*.partial"))


@pytest.mark.parametrize("name", ("IDENTITY_ACCESS_CA_CERTIFICATE_HOST_FILE", "LYRAFLOCK_AI_IDENTITY_ACCESS_TARGETS"))
def test_profile_rejects_removed_external_identity_inputs(tmp_path: Path, name: str) -> None:
    """已移除的身份来源、证书均不能混入工作台配置。"""
    template = _full_environment_values(tmp_path)
    template[name] = "retired"
    full_env, output = tmp_path / "full.env", tmp_path / "profile.env"
    _write_env(full_env, template)
    with pytest.raises(DeploymentControlError) as captured:
        import_profile(protected_instances_file=tmp_path / "protected-instances.json",
                       knowledge_installation=tmp_path / "knowledge-installation.json",
                       env_file=full_env, output=output, source_root=_ROOT)
    assert captured.value.diagnostics[0].code == "PROFILE_IMPORT_UNKNOWN_KEYS"
    assert not output.exists()

@pytest.mark.parametrize("alias_kind", ["same_path", "hard_link"])
def test_full_env_import_never_overwrites_its_input_entry(
    tmp_path: Path,
    alias_kind: str,
) -> None:
    """同路径或硬链接输出必须在解析和写入前保护完整 env。"""

    full_env = tmp_path / "full.env"
    full_env.write_bytes(b"production-env-must-remain-byte-identical\n")
    output = full_env
    if alias_kind == "hard_link":
        output = tmp_path / "profile.env"
        os.link(full_env, output)
    original = full_env.read_bytes()

    with pytest.raises(DeploymentControlError) as captured:
        import_profile(
            protected_instances_file=tmp_path / "protected-instances.json",
            knowledge_installation=tmp_path / "knowledge-installation.json",
            env_file=full_env,
            output=output,
            source_root=_ROOT,
        )

    assert captured.value.diagnostics[0].code == "PROFILE_IMPORT_OUTPUT_ALIASES_INPUT"
    assert full_env.read_bytes() == original
    assert output.read_bytes() == original


@pytest.mark.parametrize(
    ("protected_environment_name", "present"),
    tuple((binding.host_environment_name, True) for binding in DEPLOYMENT_SECRET_BINDINGS)
    + tuple((binding.host_environment_name, True) for binding in DEPLOYMENT_TLS_BINDINGS)
    + (("DEPLOY_PROTECTED_INSTANCES_FILE", True),
       ("DEPLOY_KNOWLEDGE_INSTALLATION", True), ("DEPLOY_KNOWLEDGE_INSTALLATION", False)),
)
def test_full_env_import_never_overwrites_bound_material(
    tmp_path: Path,
    protected_environment_name: str,
    present: bool,
) -> None:
    """Profile 输出不得占用 Secret、TLS、知识安装记录或同机保护清单的路径。"""

    template = _full_environment_values(tmp_path)
    full_env = tmp_path / "full.env"
    _write_env(full_env, template)
    protected_instances_file = tmp_path / "protected-instances.json"
    knowledge_installation = tmp_path / "knowledge-installation.json"
    bound_files = {
        **template,
        "DEPLOY_PROTECTED_INSTANCES_FILE": str(protected_instances_file),
        "DEPLOY_KNOWLEDGE_INSTALLATION": str(knowledge_installation),
    }
    protected = Path(bound_files[protected_environment_name])
    protected.parent.mkdir(parents=True, exist_ok=True)
    original = b"bound-material-must-remain-byte-identical\n"
    if present:
        protected.write_bytes(original)

    with pytest.raises(DeploymentControlError) as captured:
        import_profile(
            protected_instances_file=protected_instances_file,
            knowledge_installation=knowledge_installation,
            env_file=full_env,
            output=protected,
            source_root=_ROOT,
        )

    assert captured.value.diagnostics[0].code == "PROFILE_IMPORT_OUTPUT_ALIASES_BOUND_FILE"
    assert captured.value.diagnostics[0].key == protected_environment_name
    assert protected.read_bytes() == original if present else not protected.exists()


def test_full_env_import_rejects_swapped_tls_roles(
    tmp_path: Path,
) -> None:
    """证书与私钥文件名集合相同但角色互换时不得伪装成无损根折叠。"""

    template = parse_env_file(
        _ROOT / "deploy" / "env.template",
        label="template",
    )
    roots_parent = tmp_path.parent
    secret_root = roots_parent / f"{tmp_path.name}-secrets"
    tls_root = roots_parent / f"{tmp_path.name}-tls"
    template[deployment_input_specs_by_role()["instance_root"].name] = str(roots_parent / f"{tmp_path.name}-instance")
    for binding in DEPLOYMENT_SECRET_BINDINGS:
        template[binding.host_environment_name] = str(secret_root / binding.canonical_file_name)
    certificate_binding = next(binding for binding in DEPLOYMENT_TLS_BINDINGS if binding.role == "certificate")
    private_key_binding = next(binding for binding in DEPLOYMENT_TLS_BINDINGS if binding.role == "private_key")
    template[certificate_binding.host_environment_name] = str(tls_root / private_key_binding.canonical_file_name)
    template[private_key_binding.host_environment_name] = str(tls_root / certificate_binding.canonical_file_name)
    full_env = tmp_path / "full.env"
    _write_env(full_env, template)

    with pytest.raises(DeploymentControlError) as captured:
        import_profile(
            protected_instances_file=tmp_path / "protected-instances.json",
            knowledge_installation=tmp_path / "knowledge-installation.json",
            env_file=full_env,
            output=tmp_path / "profile.env",
            source_root=_ROOT,
        )

    assert {issue.code for issue in captured.value.diagnostics} == {"PROFILE_IMPORT_TLS_FILENAME_DRIFT"}


def test_full_env_import_requires_every_non_derived_environment_key(
    tmp_path: Path,
) -> None:
    """导入用完整 env 可省略 plan 派生键，但不得缺少真实操作者或运行输入。"""

    template = parse_env_file(
        _ROOT / "deploy" / "env.template",
        label="template",
    )
    missing_name = next(spec.name for spec in DEPLOYMENT_INPUT_SPECS if spec.exposure == "profile" and spec.required)
    template.pop(missing_name)
    full_env = tmp_path / "incomplete-full.env"
    _write_env(full_env, template)

    with pytest.raises(DeploymentControlError) as captured:
        import_profile(
            protected_instances_file=tmp_path / "protected-instances.json",
            knowledge_installation=tmp_path / "knowledge-installation.json",
            env_file=full_env,
            output=tmp_path / "profile.env",
            source_root=_ROOT,
        )

    assert {issue.code for issue in captured.value.diagnostics} == {"PROFILE_IMPORT_KEYS_MISSING"}
    assert captured.value.diagnostics[0].key == missing_name


def _isolate_plan_host_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """固定已准入解释器与宿主安装目标，保留计划语义测试的真实缺席与 journal 判定。

    参数:
        tmp_path（Path）表示当前测试独占的临时根，不包含宿主已部署服务的状态。
        monkeypatch（pytest.MonkeyPatch）表示只替换规划器的环境准入与策略读取，退出后恢复原入口。
    """
    monkeypatch.setattr(control_planning, "validate_control_python_runtime", load_python_runtime_requirement)
    document = load_release_runtime_policy(_ROOT)
    host_root = tmp_path / "host"
    systemd = dataclasses.replace(
        document.policy.systemd,
        unit_directory=host_root / "units",
        runtime_executable=host_root / "runtime",
        operator_executable=host_root / "operator",
        policy_path=host_root / "policy.json",
        release_pointer_path=host_root / "current.json",
    )
    isolated = dataclasses.replace(document, policy=dataclasses.replace(document.policy, systemd=systemd))
    monkeypatch.setattr(control_planning, "load_release_runtime_policy", lambda _root: isolated)


@pytest.mark.usefixtures("isolated_knowledge_query_host")
def test_plan_is_deterministic_and_profile_drift_changes_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """相同冻结输入生成相同 plan ID，Profile 变化必须改变身份。"""

    snapshot = plan_source_snapshot()
    _isolate_plan_host_paths(tmp_path, monkeypatch)
    monkeypatch.setattr(control_planning, "active_storage_binding", lambda _root: None)
    monkeypatch.setattr(
        control_planning,
        "source_snapshot",
        lambda _root, _runner: snapshot,
    )
    monkeypatch.setattr(control_planning, "assert_public_endpoint_bindable", lambda _exposure: None)
    profile_path = tmp_path / "profile.env"
    values = _profile_values(tmp_path)
    _write_env(profile_path, values)
    _write_edge_public_identity(values)
    runner = _PlanRunner()
    deployment_root_name = deployment_input_specs_by_role()["deployment_root"].name
    deployment_root = Path(values[deployment_root_name])
    assert not deployment_root.exists()

    first = build_plan(
        profile_path=profile_path,
        source_root=_ROOT,
        mode="candidate",
        runner=runner,
    )
    second = build_plan(
        profile_path=profile_path,
        source_root=_ROOT,
        mode="candidate",
        runner=runner,
    )
    assert first.plan == second.plan
    other_values = {**values, deployment_root_name: str(tmp_path / "other-instance")}
    _write_env(profile_path, other_values)
    other_instance = build_plan(
        profile_path=profile_path,
        source_root=_ROOT,
        mode="candidate",
        runner=runner,
    )
    assert first.plan["build"]["recipe_digest"] == other_instance.plan["build"]["recipe_digest"]
    assert set(first.plan["build"]["images"].values()).isdisjoint(other_instance.plan["build"]["images"].values())
    _write_env(profile_path, values)
    assert first.plan["schema"] == control_contracts.PLAN_SCHEMA
    assert "candidate_session_binding_digest" not in first.plan["inputs"]
    assert b"candidate_session_binding_file" not in canonical_json_bytes(first.plan)
    public_surface_policy_spec = deployment_release_input_specs_by_digest_key()["public_surface_policy_digest"]
    assert first.plan["inputs"]["public_surface_policy_digest"] == control_local_io.sha256_bytes(
        (_ROOT / public_surface_policy_spec.relative_path).read_bytes()
    )
    assert not deployment_root.exists()
    local_bind_name = deployment_input_specs_by_role()["public_bindings"].name
    candidate_bind = json.loads(first.candidate_environment[local_bind_name])[0]["bind_ipv4"]
    assert candidate_bind not in first.edge_public_identity_ipv4s

    _write_edge_public_identity(values, public_ipv4="198.51.100.31")
    identity_drifted = build_plan(
        profile_path=profile_path,
        source_root=_ROOT,
        mode="candidate",
        runner=runner,
    )
    assert identity_drifted.plan["plan_id"] != first.plan["plan_id"]
    assert identity_drifted.plan["inputs"]["profile_digest"] == first.plan["inputs"]["profile_digest"]
    assert identity_drifted.candidate_environment[local_bind_name] == first.candidate_environment[local_bind_name]
    assert identity_drifted.edge_public_identity_ipv4s == ("198.51.100.31",)

    identity_path = _write_edge_public_identity(
        values,
        public_ipv4=json.loads(values[local_bind_name])[0]["bind_ipv4"],
    )
    same_address = build_plan(
        profile_path=profile_path,
        source_root=_ROOT,
        mode="candidate",
        runner=runner,
    )
    assert same_address.edge_public_identity_ipv4s == (json.loads(values[local_bind_name])[0]["bind_ipv4"],)

    values[local_bind_name] = '[{"bind_ipv4":"192.0.2.10","port":19082}]'
    _write_env(profile_path, values)
    drifted = build_plan(
        profile_path=profile_path,
        source_root=_ROOT,
        mode="candidate",
        runner=runner,
    )
    assert drifted.plan["plan_id"] != first.plan["plan_id"]

    identity_path.chmod(0o600)
    identity_path.unlink()
    with pytest.raises(DeploymentControlError) as missing_identity:
        build_plan(
            profile_path=profile_path,
            source_root=_ROOT,
            mode="candidate",
            runner=runner,
        )
    assert missing_identity.value.diagnostics[0].code == "EDGE_PUBLIC_IDENTITY_INVALID"


def test_shared_candidate_context_never_reads_host_deployment_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """共享候选夹具必须隔离活动 release 与首装基线等宿主部署状态。"""

    observed: list[str] = []

    def record_active_release_read(_policy: object) -> None:
        """若夹具边界失效则记录活动 release 读取。"""

        observed.append("active-release")

    def record_install_baseline_read(**_kwargs: object) -> None:
        """若夹具边界失效则记录首装宿主基线读取。"""

        observed.append("install-baseline")

    monkeypatch.setattr(control_planning, "active_release_path", record_active_release_read)
    monkeypatch.setattr(
        control_planning,
        "require_install_baseline_absent",
        record_install_baseline_read,
    )

    _build_context(tmp_path)

    assert observed == []


def test_candidate_environment_and_override_share_one_topology_policy(
    tmp_path: Path,
) -> None:
    """候选边缘值、可信代理、角色地址与探针间隔必须由同一拓扑投影传播。"""

    context = _build_context(tmp_path)
    candidate_policy = context.topology.candidate_network
    candidate_allocation = candidate_policy.resolve(context.candidate_topology.network_subnet)
    acl = context.runtime_policy.policy.acl

    assert acl.bindings_environment is not None
    assert context.candidate_environment is not None
    assert context.production_environment is not None
    # 正式配置保留原始登记；候选实际回环临时端口由下面的 override 唯一决定。
    assert (
        context.candidate_environment[acl.bindings_environment]
        == context.production_environment[acl.bindings_environment]
    )
    assert context.candidate_environment[acl.source_cidr_environment] == str(
        candidate_allocation.bridge_gateway_source_network
    )
    assert "LYRAFLOCK_AI_TRUSTED_PROXY_CIDRS" not in context.candidate_environment
    rendered_override = _candidate_override(context).decode("utf-8")
    assert f"interval: {candidate_policy.healthcheck_interval_seconds}s" in rendered_override
    assert "ports: !override" in rendered_override
    assert rendered_override.count("ports: !override") == 1
    assert f"target: {context.topology.gateway.internal_http_port}" in rendered_override
    assert 'published: "0"' in rendered_override
    assert f'host_ip: "{candidate_policy.edge_bind_address}"' in rendered_override
    assert "protocol: tcp" in rendered_override
    for _endpoint, address in context.candidate_topology.service_bindings.values():
        assert f"ipv4_address: {address}" in rendered_override


def test_candidate_network_selection_detects_conflicts_and_exhaustion() -> None:
    """候选子网必须同时避开 Docker 与宿主路由占用。"""

    policy = CandidateNetworkPolicy(
        pool=ipaddress.IPv4Network((0x0A010000, 27)),
        subnet_prefix=29,
        bridge_gateway_host_offset=1,
        role_host_offsets={
            RuntimeServiceRole.BACKEND: 2,
            RuntimeServiceRole.GATEWAY: 3,
        },
        edge_bind_address=ipaddress.IPv4Address(0x7F000001),
        healthcheck_interval_seconds=1,
    )
    subnets = tuple(policy.pool.subnets(new_prefix=policy.subnet_prefix))
    occupied = tuple(NetworkOccupation(network, "host_route") for network in subnets[:2])
    index, selected = _select_candidate_subnet(policy, occupied)
    assert index == 2
    assert selected == subnets[2]
    with pytest.raises(DeploymentControlError, match="候选地址池"):
        _select_candidate_subnet(
            policy,
            tuple(NetworkOccupation(network, "docker") for network in subnets),
        )


def test_registered_candidate_network_reuses_only_exact_project_evidence() -> None:
    """强制中断续跑只能复用登记项目的精确网段，宿主路由仍然构成冲突。"""

    policy = CandidateNetworkPolicy(
        pool=ipaddress.IPv4Network((0x0A020000, 27)),
        subnet_prefix=29,
        bridge_gateway_host_offset=1,
        role_host_offsets={
            RuntimeServiceRole.BACKEND: 2,
            RuntimeServiceRole.GATEWAY: 3,
        },
        edge_bind_address=ipaddress.IPv4Address(0x7F000001),
        healthcheck_interval_seconds=1,
    )
    selected = tuple(policy.pool.subnets(new_prefix=policy.subnet_prefix))[1]
    registered = NetworkOccupation(selected, "docker", "registered-project")

    assert _select_candidate_subnet(
        policy,
        (registered,),
        registered_slot=1,
        registered_project="registered-project",
    ) == (1, selected)

    with pytest.raises(
        DeploymentControlError,
        match="宿主路由冲突",
    ):
        _select_candidate_subnet(
            policy,
            (
                registered,
                NetworkOccupation(selected, "host_route"),
            ),
            registered_slot=1,
            registered_project="registered-project",
        )


def test_candidate_executor_resumes_from_registered_phase_without_replay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """首次候选建立身份；续跑保留原身份且只执行缺失阶段。"""

    context = _build_context(tmp_path, materialize_layout=True)
    observed: list[str] = []

    def record_candidate_phase(
        executor: CandidateExecutor,
    ) -> None:
        """记录合成候选阶段并写入最小结构化证据。"""

        name = executor._inflight_phase().name
        observed.append(name)
        executor._record_inflight_evidence({"synthetic": True})

    def record_candidate_image_phase(
        executor: CandidateExecutor,
    ) -> None:
        """记录镜像构建阶段并写入最小结构化证据。"""

        phase = executor._inflight_phase()
        role = phase.resource_role
        assert role is not None
        name = phase.name
        observed.append(name)
        executor.run["image_ids"][role] = f"sha256:{len(executor.run['image_ids']) + 1:064x}"
        executor._record_inflight_evidence({"synthetic": True, "role": role})

    synthetic_phases = tuple(
        dataclasses.replace(
            phase,
            action=(record_candidate_image_phase if phase.resource_role is not None else record_candidate_phase),
        )
        for phase in CANDIDATE_PHASES
    )
    monkeypatch.setattr(control_candidate, "CANDIDATE_PHASES", synthetic_phases)
    monkeypatch.setattr(
        CandidateExecutor,
        "_verify_completed_evidence",
        lambda self: None,
    )
    monkeypatch.setattr(
        control_candidate,
        "require_index_registration",
        lambda *_args, **_kwargs: None,
    )
    first = CandidateExecutor(context, _PlanRunner())
    original_attempt = dict(first.run["candidate_validation_attempt"])
    first_result = first.execute()
    assert observed == [phase.name for phase in synthetic_phases]
    assert first_result["status"] == control_contracts.DeploymentRunStatus.CANDIDATE_PASSED.value
    assert not context.deployment_layout.candidate_evidence_file(str(context.plan["plan_id"])).exists()

    observed.clear()
    second = CandidateExecutor(context, _PlanRunner())
    second.execute()
    assert observed == []
    assert first_result["candidate_validation_attempt"] == original_attempt
    assert second.run["candidate_validation_attempt"] == original_attempt


def test_candidate_failure_cleanup_preserves_a_valid_registry_prefix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """候选失败清理后只保留第一个 inverse 之前的合法阶段前缀。"""

    context = _build_context(tmp_path, materialize_layout=True)
    executor, _backend_phase, synthetic_phases = _candidate_failure_executor(
        context,
        monkeypatch,
        rollback=lambda _executor: None,
    )
    with pytest.raises(RuntimeError, match="backend"):
        executor.execute()

    rollback_boundary = next(index for index, phase in enumerate(synthetic_phases) if phase.rollback is not None)
    retained = [phase.name for phase in synthetic_phases[:rollback_boundary]]
    assert executor.run["completed_phases"] == retained
    assert executor.run["inflight_phase"] is None
    assert executor.run["status"] == "failed_candidate_cleaned"


def test_candidate_failure_cleanup_precedes_index_registration_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """索引身份检查失败不得阻断候选资源 inverse。"""

    context = _build_context(tmp_path, materialize_layout=True)
    events: list[str] = []

    def fail_index_registration(*_args: object, **_kwargs: object) -> None:
        """在资源清理之后模拟索引身份检查失败。"""

        events.append("index")
        raise control_diagnostics.control_error(
            "DEPLOYMENT_INDEX_INVALID",
            "deployment index",
            "合成索引身份检查失败",
            "修复控制目录后重试",
        )

    monkeypatch.setattr(
        control_candidate,
        "require_index_registration",
        fail_index_registration,
    )
    executor, _backend_phase, _phases = _candidate_failure_executor(
        context,
        monkeypatch,
        rollback=lambda _executor: events.append("cleanup"),
    )

    with pytest.raises(DeploymentControlError) as captured:
        executor.execute()

    assert captured.value.diagnostics[0].code == "DEPLOYMENT_INDEX_INVALID"
    assert events == ["cleanup", "index"]
    assert executor.run["status"] == control_contracts.DeploymentRunStatus.FAILED_CANDIDATE_CLEANED.value


def test_candidate_failure_cleanup_precedes_journal_result_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """清理结果落盘失败也不得阻断已经登记的候选 inverse。"""

    context = _build_context(tmp_path, materialize_layout=True)
    events: list[str] = []

    monkeypatch.setattr(
        control_candidate,
        "require_index_registration",
        lambda *_args, **_kwargs: None,
    )
    executor, _backend_phase, _phases = _candidate_failure_executor(
        context,
        monkeypatch,
        rollback=lambda _executor: events.append("cleanup"),
    )
    persist_calls = 0

    def fail_cleanup_result_write() -> None:
        """允许 inflight 与失败证据先落盘，只拒绝 inverse 完成后的结果写入。"""

        nonlocal persist_calls
        persist_calls += 1
        if persist_calls == 3:
            events.append("journal")
            raise control_diagnostics.control_error(
                "ATOMIC_WRITE_FAILED",
                "run.json",
                "合成 journal 写入失败",
                "修复控制目录后重试",
            )

    monkeypatch.setattr(executor, "_persist", fail_cleanup_result_write)

    with pytest.raises(DeploymentControlError) as captured:
        executor.execute()

    assert captured.value.diagnostics[0].code == "CANDIDATE_CLEANUP_JOURNAL_FAILED"
    assert events == ["cleanup", "journal"]
    assert executor.run["status"] == control_contracts.DeploymentRunStatus.FAILED_CANDIDATE_CLEANED.value
    assert executor.run["inflight_phase"] is None


def test_candidate_cleanup_failure_is_not_silently_hidden(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """临时容器未清理时保留目录和磁盘身份；续跑先恢复原对象再进入阶段。"""

    _allow_executor_owned_deployment_layout(monkeypatch)
    context = dataclasses.replace(
        _build_context(tmp_path, materialize_layout=True), knowledge_query_binding=None,
    )
    context.candidate_root.mkdir(mode=0o700, exist_ok=True)
    marker = context.candidate_root / "owned-input"
    marker.write_text("keep until cleanup", encoding="utf-8")

    def cleanup(executor: CandidateExecutor) -> None:
        control_candidate._cleanup_candidate(executor.context, executor.runner)

    executor, backend_phase, phases = _candidate_failure_executor(
        context,
        monkeypatch,
        rollback=cleanup,
    )
    container_id = "a" * 64
    create = ("docker", "create", "--rm", "probe-image")
    remove = ("docker", "container", "rm", "--force", container_id)
    absence = ("docker", "container", "ls", "--all", "--quiet", "--no-trunc", "--filter", f"id={container_id}")
    project_filter = f"label=com.docker.compose.project={context.plan['candidate']['project_name']}"
    project_queries = {
        ("docker", "container", "ls", "--all", "--no-trunc", "--filter", project_filter, "--format", "{{.ID}}"),
        ("docker", "network", "ls", "--no-trunc", "--filter", project_filter, "--format", "{{.ID}}"),
    }
    commands: list[tuple[str, ...]] = []
    removal_allowed = False

    def run(
        args: Sequence[str], *, cwd: Path | None = None, env: Mapping[str, str] | None = None,
        check: bool = True, execution_policy: control_contracts.CommandExecutionPolicy | None = None,
    ) -> CompletedCommand:
        command = tuple(args)
        commands.append(command)
        if command == create:
            return CompletedCommand(command, 0, container_id + "\n", "")
        if command == ("docker", "start", "--attach", container_id):
            assert json.loads(executor.run_path.read_text(encoding="utf-8"))["temporary_container_id"] == container_id
            return CompletedCommand(command, 0, "", "")
        if command == remove:
            return CompletedCommand(command, 0 if removal_allowed else 1, "", "")
        if command == absence:
            return CompletedCommand(command, 0, "" if removal_allowed else container_id + "\n", "")
        assert command in project_queries
        return CompletedCommand(command, 0, "", "")

    monkeypatch.setattr(executor.runner, "run", run)

    def probe(current: CandidateExecutor) -> None:
        run_temporary_container(
            create, runner=current.runner, owner=current.temporary_owner,
            execution_policy=control_contracts.CommandExecutionPolicy(hard_timeout_seconds=60),
        )

    monkeypatch.setattr(control_candidate, "CANDIDATE_PHASES", tuple(
        dataclasses.replace(phase, action=probe) if phase.name == backend_phase.name else phase for phase in phases
    ))
    with pytest.raises(DeploymentControlError) as captured:
        executor.execute()

    assert captured.value.diagnostics[0].code == "CANDIDATE_CLEANUP_FAILED"
    persisted = json.loads(executor.run_path.read_text(encoding="utf-8"))
    assert persisted["status"] == "candidate_cleanup_failed"
    assert persisted["inflight_phase"] == backend_phase.name
    assert persisted["temporary_container_id"] == container_id
    assert marker.read_text(encoding="utf-8") == "keep until cleanup"

    commands.clear()
    with pytest.raises(TemporaryContainerCleanupError) as retry_failure:
        CandidateExecutor(context, executor.runner).execute()
    assert retry_failure.value.container_id == container_id
    assert commands == [remove, absence]
    assert json.loads(executor.run_path.read_text(encoding="utf-8")) == persisted
    assert marker.exists()

    removal_allowed = True
    commands.clear()
    resumed = RuntimeError("resumed_candidate_phase")

    def resume(current: CandidateExecutor) -> None:
        assert commands[:2] == [remove, absence]
        assert create not in commands
        assert json.loads(current.run_path.read_text(encoding="utf-8"))["temporary_container_id"] is None
        assert not context.candidate_root.exists()
        raise resumed

    monkeypatch.setattr(control_candidate, "CANDIDATE_PHASES", tuple(
        dataclasses.replace(phase, action=resume) for phase in phases
    ))
    with pytest.raises(RuntimeError) as resumed_failure:
        CandidateExecutor(context, executor.runner).execute()
    assert resumed_failure.value is resumed


@pytest.fixture
def source_root(tmp_path: Path) -> Path:
    """为候选恢复流程建立独占的发布输入目录，保留真实文件内容和权限。"""

    root = tmp_path / "source"
    root.mkdir(mode=0o700)
    (root / ".git").mkdir()
    for relative in plan_source_files():
        source = _ROOT / relative
        target = root / relative
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        target.write_bytes(source.read_bytes())
        target.chmod(source.stat().st_mode & 0o755)
    return root


@pytest.mark.usefixtures("isolated_knowledge_query_host")
def test_canonical_candidate_resume_uses_registered_query_materials(
    tmp_path: Path,
    source_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """安装记录消失后，预览和持锁续跑仍消费原登记材料，不重新生成计划。"""
    from agent_contracts.deployment.configuration import DEPLOYMENT_EDGE_PUBLIC_IDENTITY_BINDING
    from deploy import edge_public_identity as edge_identity

    validate_test_chain = _allow_executor_owned_deployment_layout(monkeypatch)
    # TLS 叶仍核执行者的真实身份、mode 和摘要；父链沿用受控临时目录边界。
    monkeypatch.setattr(edge_identity, "validate_root_exclusive_directory_chain", validate_test_chain)
    monkeypatch.setattr(
        edge_identity,
        "DEPLOYMENT_EDGE_PUBLIC_IDENTITY_BINDING",
        dataclasses.replace(
            DEPLOYMENT_EDGE_PUBLIC_IDENTITY_BINDING,
            owner_uid=os.geteuid() if os.name == "posix" else 0,
            owner_gid=os.getegid() if os.name == "posix" else 0,
        ),
    )
    runner = _PlanRunner(source_root=source_root)
    profile_path = tmp_path / "profile.env"
    values = _profile_values(tmp_path)
    _write_env(profile_path, values)
    _write_edge_public_identity(values)
    monkeypatch.setattr(control_planning, "active_release_path", lambda *_args: None)
    monkeypatch.setattr(control_planning, "active_storage_binding", lambda *_args: None)
    monkeypatch.setattr(control_planning, "require_install_baseline_absent", lambda **_kwargs: None)
    monkeypatch.setattr(control_planning, "assert_public_endpoint_bindable", lambda *_args: None)
    context = build_plan(
        profile_path=profile_path,
        source_root=source_root,
        mode="candidate",
        runner=runner,
    )
    _create_managed_layout(context.deployment_layout)

    def materialize_test_snapshot(selected: control_contracts.DeploymentPlanContext) -> None:
        """物化声明的完整发布输入；刷盘由快照专项覆盖，续跑仍真实核验全部字节和文件闭集。"""
        selected.release_root.mkdir(mode=0o700)
        files: dict[str, str] = {}
        for relative in selected.tracked_files:
            source = selected.source_root / relative
            target = selected.release_root / relative
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            content = source.read_bytes()
            target.write_bytes(content)
            target.chmod(source.stat().st_mode & 0o755)
            files[relative] = control_local_io.sha256_bytes(content)
        assert deployment_file_tree_digest(tuple(files.items())) == selected.plan["source"]["tree_digest"]
        manifest = selected.release_layout.snapshot_manifest
        manifest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        manifest.write_bytes(
            canonical_json_bytes(
                {
                    "schema": control_state_store.RELEASE_SNAPSHOT_SCHEMA,
                    "commit": selected.plan["source"]["commit"],
                    "tree_digest": selected.plan["source"]["tree_digest"],
                    "files": files,
                }
            )
            + b"\n"
        )
        manifest.chmod(0o600)
        from deploy.control_plane.instance import instance_materials

        assert selected.instance_binding is not None
        for path, content in instance_materials(selected.instance_binding, selected.release_layout).items():
            path.write_bytes(content)
            path.chmod(0o600)

    monkeypatch.setattr(control_candidate, "copy_release_snapshot", materialize_test_snapshot)
    executor = CandidateExecutor(context, runner)
    executor.run["inflight_phase"] = "release_snapshotted"
    executor._phase_snapshot()
    executor.run["completed_phases"] = ["release_snapshotted"]
    executor.run["inflight_phase"] = None
    executor._persist()
    installation_path = Path(context.profile["DEPLOY_KNOWLEDGE_INSTALLATION"])
    assert not installation_path.exists()
    original_copies = {
        path.name: control_local_io.sha256_bytes(path.read_bytes())
        for path in context.release_layout.knowledge_query_secret_root.iterdir()
    }

    def reject_live_input(*_args: object, **_kwargs: object) -> None:
        pytest.fail("登记候选不得重新采集安装或构造新计划")

    monkeypatch.setattr(control_candidate, "build_plan", reject_live_input)
    monkeypatch.setattr(control_promotion, "build_plan", reject_live_input)
    monkeypatch.setattr(control_planning, "capture_knowledge_query_binding", reject_live_input)
    monkeypatch.setattr(control_candidate, "_require_candidate_preserved_production", lambda *_args: None)
    monkeypatch.setattr(control_promotion, "_require_candidate_preserved_production", lambda *_args: None)
    monkeypatch.setattr(control_candidate, "active_release_path", lambda *_args: None)
    monkeypatch.setattr(control_promotion, "active_release_path", lambda *_args: None)
    monkeypatch.setattr(control_planning, "active_storage_binding", lambda *_args: None)
    verified_contexts: list[control_contracts.DeploymentPlanContext] = []

    def observe_registered(candidate: CandidateExecutor) -> dict[str, object]:
        verified_contexts.append(candidate.context)
        return {"plan_id": candidate.context.plan["plan_id"]}

    monkeypatch.setattr(CandidateExecutor, "execute", observe_registered)
    preview = control_promotion.resolve_candidate_plan_context(
        profile_path=context.profile_path,
        source_root=context.source_root,
        runner=runner,
    )
    assert preview.source_root == context.release_root
    assert preview.profile_path == context.release_layout.profile_snapshot
    result = control_candidate.execute_candidate(
        profile_path=context.profile_path,
        source_root=context.source_root,
        runner=runner,
        confirmation_prefix=control_candidate.CANDIDATE_CONFIRMATION_PREFIX,
        confirmation=f"{control_candidate.CANDIDATE_CONFIRMATION_PREFIX}{context.plan['plan_id']}",
        planned_context=preview,
    )
    assert result["plan_id"] == context.plan["plan_id"]
    assert len(verified_contexts) == 1
    assert verified_contexts[0].knowledge_query_binding == context.knowledge_query_binding
    assert original_copies == {
        path.name: control_local_io.sha256_bytes(path.read_bytes())
        for path in context.release_layout.knowledge_query_secret_root.iterdir()
    }


def test_candidate_resume_selects_its_own_active_pointer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """另一实例的旧全局指针不能参与当前候选的恢复判断。"""

    profile_path = tmp_path / "profile.env"
    profile = _profile_values(tmp_path)
    _write_env(profile_path, profile)
    layout = DeploymentLayout(Path(profile["DEPLOYMENT_ROOT"]))
    _create_managed_layout(layout)
    layout.deployment_index_file.write_text("{}", encoding="utf-8")
    own_release = layout.release_layout("own-release").root
    foreign_release = tmp_path / "foreign-deployment" / "releases" / "foreign-release"
    monkeypatch.setattr(
        control_promotion,
        "active_release_path",
        lambda selector: own_release if selector == layout else foreign_release,
    )
    observed: list[Path | None] = []

    def resume(_layout: DeploymentLayout, **kwargs: Any) -> None:
        observed.append(kwargs["active_release"])

    monkeypatch.setattr(control_promotion, "find_resumable_deployment_plan", resume)
    monkeypatch.setattr(control_promotion, "build_plan", lambda **_kwargs: None)
    control_promotion.resolve_candidate_plan_context(profile_path=profile_path, source_root=_ROOT, runner=_PlanRunner())
    assert observed == [own_release]


@pytest.mark.parametrize(
    "previous_status",
    (
        control_contracts.DeploymentRunStatus.CANDIDATE_PASSED,
        control_contracts.DeploymentRunStatus.FAILED_CANDIDATE_CLEANED,
        control_contracts.DeploymentRunStatus.CANDIDATE_CLEANUP_FAILED,
        control_contracts.DeploymentRunStatus.CANCELLED_CANDIDATE_CLEANED,
    ),
)
@pytest.mark.usefixtures("isolated_knowledge_query_host")
def test_install_plan_only_resumes_the_exact_registered_journal(
    previous_status: control_contracts.DeploymentRunStatus,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """未完成事务只允许精确续跑；已取消的候选保留审计记录，允许重新首装。"""

    profile_path = tmp_path / "profile.env"
    profile = _profile_values(tmp_path)
    _write_env(profile_path, profile)
    _write_edge_public_identity(profile)
    source_identity = {
        "commit": "a" * 40,
        "tree": "1" * 64,
    }
    _isolate_plan_host_paths(tmp_path, monkeypatch)
    monkeypatch.setattr(control_planning, "active_storage_binding", lambda _root: None)
    monkeypatch.setattr(
        control_planning,
        "source_snapshot",
        lambda _root, _runner: (
            source_identity["commit"],
            _BUILD_TIME,
            source_identity["tree"],
            (),
        ),
    )
    monkeypatch.setattr(control_planning, "assert_public_endpoint_bindable", lambda _exposure: None)

    def build_current() -> control_contracts.DeploymentPlanContext:
        """按当前合成源码身份和真实保留历史生成 candidate plan。"""

        return build_plan(
            profile_path=profile_path,
            source_root=_ROOT,
            mode="candidate",
            runner=_PlanRunner(),
        )

    def register(context: control_contracts.DeploymentPlanContext) -> None:
        """按生产写入顺序登记 plan、run 与本次安装身份。"""

        plan_id = str(context.plan["plan_id"])
        context.deployment_layout.plan_file(plan_id).write_bytes(canonical_json_bytes(context.plan) + b"\n")
        context.deployment_layout.run_file(plan_id).write_bytes(
            canonical_json_bytes(
                {
                    "schema": control_contracts.RUN_SCHEMA,
                    "plan_id": plan_id,
                    "status": control_contracts.DeploymentRunStatus.CANDIDATE_PASSED.value,
                }
            )
            + b"\n"
        )
        release = context.plan["release"]
        assert isinstance(release, dict)
        control_state_store.update_index(
            context.deployment_layout,
            plan_id=plan_id,
            release_id=str(release["release_id"]),
            candidate_ref=str(release["candidate_ref"]),
        )

    first_a = build_current()
    layout = first_a.deployment_layout
    _create_managed_layout(layout)
    register(first_a)
    resumed_a = build_current()
    assert resumed_a.plan == first_a.plan

    run_path = layout.run_file(str(first_a.plan["plan_id"]))
    run = json.loads(run_path.read_text(encoding="utf-8"))
    run["status"] = previous_status.value
    run_path.write_bytes(canonical_json_bytes(run) + b"\n")
    source_identity.update(commit="b" * 40, tree="2" * 64)
    if previous_status is control_contracts.DeploymentRunStatus.CANCELLED_CANDIDATE_CLEANED:
        next_install = build_current()
        assert next_install.plan["plan_id"] != first_a.plan["plan_id"]
        assert str(first_a.plan["plan_id"]) in control_state_store.load_deployment_index(layout)["deployments"]
        assert json.loads(run_path.read_text(encoding="utf-8"))["status"] == previous_status.value
        return
    with pytest.raises(DeploymentControlError) as ambiguous:
        build_current()

    assert ambiguous.value.diagnostics[0].code == "DEPLOYMENT_BASELINE_AMBIGUOUS"


@pytest.mark.parametrize(
    ("index_present", "status", "promotion_attempt"),
    (
        pytest.param(False, None, False, id="no-index"),
        pytest.param(True, None, False, id="empty-index"),
        pytest.param(True, control_contracts.DeploymentRunStatus.CANCELLED_CANDIDATE_CLEANED, False, id="cancelled"),
        pytest.param(True, control_contracts.DeploymentRunStatus.PROMOTED, False, id="inactive-promoted"),
        pytest.param(True, control_contracts.DeploymentRunStatus.CANDIDATE_PASSED, True, id="promotion-attempt"),
    ),
)
def test_unresumable_deployment_history_needs_no_current_request_inputs(
    index_present: bool,
    status: control_contracts.DeploymentRunStatus | None,
    promotion_attempt: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """没有可匹配 journal 时交回新计划流程，不重复读取源码和 TLS。"""

    layout = DeploymentLayout(tmp_path / "deployment")
    plan_id = "a" * control_local_io.PLAN_ID_HEX_LENGTH
    release = {"release_id": "old-release", "candidate_ref": "old-candidate"}
    if index_present:
        _create_managed_layout(layout)
        layout.deployment_index_file.write_bytes(canonical_json_bytes({
            "schema": control_state_store.INDEX_SCHEMA,
            "deployments": {plan_id: release} if status is not None else {},
        }) + b"\n")
    if status is not None:
        plan = {
            **_promotion_plan_fields(layout.root),
            "plan_id": plan_id,
            "release": release,
        }
        run: dict[str, object] = {
            "schema": control_contracts.RUN_SCHEMA, "plan_id": plan_id,
            "status": status.value, "promotion_attempt": {} if promotion_attempt else None,
        }
        monkeypatch.setattr(
            control_promotion, "load_registered_audit_run", lambda _path, **_kwargs: (plan, layout, run),
        )
    assert control_promotion.find_resumable_deployment_plan(
        layout,
        source_root=tmp_path / "unprepared-source",
        profile={},
        active_release=layout.release_layout("current-release").root,
        runner=_PlanRunner(),
    ) is None


@pytest.mark.parametrize(
    "status",
    (
        control_contracts.DeploymentRunStatus.PROMOTING.value,
        control_contracts.DeploymentRunStatus.COMMITTED_NEEDS_ATTENTION.value,
        control_contracts.DeploymentRunStatus.ROLLBACK_FAILED_AFTER_FAILED_PROMOTE.value,
        control_contracts.DeploymentRunStatus.ROLLBACK_FAILED_AFTER_INTERRUPTED_PROMOTE.value,
    ),
)
def test_formal_journal_resumes_before_current_request_identity(
    status: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """正式前向或首装 inverse 恢复优先原 journal，不按当前输入误建 plan。"""

    layout = DeploymentLayout(tmp_path / "deployment")
    plan_id = "a" * control_local_io.PLAN_ID_HEX_LENGTH
    plan = {
        **_promotion_plan_fields(layout.root),
        "plan_id": plan_id,
        "release": {"release_id": "recovering-release"},
    }
    run = {
        "schema": control_contracts.RUN_SCHEMA,
        "plan_id": plan_id,
        "status": status,
    }
    monkeypatch.setattr(
        control_state_store,
        "load_deployment_index",
        lambda _layout: {"deployments": {plan_id: {}}},
    )
    monkeypatch.setattr(
        control_promotion,
        "load_registered_audit_run",
        lambda _path, **_kwargs: (plan, layout, run),
    )
    monkeypatch.setattr(
        control_promotion,
        "deployment_input_snapshot",
        lambda *_args, **_kwargs: pytest.fail("前向恢复不得读取当前源码身份"),
    )
    monkeypatch.setattr(
        control_promotion,
        "load_edge_public_identity",
        lambda *_args, **_kwargs: pytest.fail("前向恢复不得重绑当前 TLS 身份"),
    )
    instance_role = deployment_input_specs_by_role()["instance_root"].name
    monkeypatch.setattr(control_promotion, "verify_registered_release", lambda *_args: None)
    monkeypatch.setattr(control_promotion, "profile_contract", lambda _root: object())
    monkeypatch.setattr(
        control_promotion, "load_profile", lambda *_args: {instance_role: str(tmp_path / "instance")},
    )

    assert control_promotion.find_resumable_deployment_plan(
        layout,
        source_root=tmp_path,
        profile={},
        active_release=None,
        runner=_PlanRunner(),
    ) == (plan, run)


def test_multiple_forward_journals_fail_before_current_request_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一部署根出现两个可续跑正式事务即失败，不读取当前请求身份。"""

    layout = DeploymentLayout(tmp_path / "deployment")
    plan_ids = tuple(f"{number:032x}" for number in range(2))
    plans = {
        plan_id: {
            **_promotion_plan_fields(layout.root),
            "plan_id": plan_id,
        }
        for plan_id in plan_ids
    }
    index_reads: list[DeploymentLayout] = []

    def read_index(selected: DeploymentLayout) -> dict[str, Any]:
        index_reads.append(selected)
        return {"deployments": {plan_id: {} for plan_id in plan_ids}}

    monkeypatch.setattr(control_state_store, "load_deployment_index", read_index)
    monkeypatch.setattr(
        control_promotion,
        "load_registered_audit_run",
        lambda path, **_kwargs: (
            plans[path.stem],
            layout,
            {
                "schema": control_contracts.RUN_SCHEMA,
                "plan_id": path.stem,
                "status": control_contracts.DeploymentRunStatus.PROMOTING.value,
            },
        ),
    )
    monkeypatch.setattr(
        control_promotion,
        "deployment_input_snapshot",
        lambda *_args, **_kwargs: pytest.fail("歧义应先于当前请求身份失败"),
    )

    with pytest.raises(DeploymentControlError) as captured:
        control_promotion.find_resumable_deployment_plan(
            layout,
            source_root=tmp_path,
            profile={},
            active_release=None,
            runner=_PlanRunner(),
        )

    assert captured.value.diagnostics[0].code == "DEPLOYMENT_BASELINE_AMBIGUOUS"
    assert index_reads == [layout, layout]


def test_promoted_current_request_is_returned_idempotently_by_real_finder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一源码、Profile、TLS 与活动 release 的 promoted journal 原样幂等返回。"""

    layout = DeploymentLayout(tmp_path / "deployment")
    plan_id = "c" * control_local_io.PLAN_ID_HEX_LENGTH
    commit = "d" * 40
    tree_digest = "e" * 64
    edge_digest = "f" * 64
    roles = deployment_input_specs_by_role()
    profile = {roles["edge_tls_root"].name: str(tmp_path / "tls")}
    active_release = layout.release_layout("release-current").root
    plan: dict[str, Any] = {
        **_promotion_plan_fields(layout.root),
        "plan_id": plan_id,
        "source": {"commit": commit, "tree_digest": tree_digest},
        "release": {"release_id": active_release.name},
    }
    plan["inputs"].update({
        "profile_digest": control_local_io.sha256_bytes(control_local_io.render_env(profile)),
        "edge_public_identity_digest": edge_digest,
    })
    run = {
        "schema": control_contracts.RUN_SCHEMA,
        "plan_id": plan_id,
        "status": control_contracts.DeploymentRunStatus.PROMOTED.value,
    }
    index: dict[str, Any] = {"deployments": {plan_id: {}}}
    monkeypatch.setattr(
        control_state_store,
        "load_deployment_index",
        lambda _layout: index,
    )
    monkeypatch.setattr(
        control_promotion,
        "load_registered_audit_run",
        lambda _path, **_kwargs: (plan, layout, run),
    )
    monkeypatch.setattr(
        control_promotion,
        "deployment_input_snapshot",
        lambda _root, _runner, **_kwargs: (commit, _BUILD_TIME, tree_digest, (), None),
    )
    monkeypatch.setattr(
        control_promotion,
        "load_edge_public_identity",
        lambda *_args, **_kwargs: SimpleNamespace(digest=edge_digest),
    )
    terminal_checks: list[tuple[object, object, control_contracts.DeploymentRunStatus]] = []
    monkeypatch.setattr(
        control_promotion,
        "require_registered_terminal_run",
        lambda journal, selected_plan, *, expected_status: terminal_checks.append(
            (journal, selected_plan, expected_status)
        ),
    )

    result = control_promotion.find_resumable_deployment_plan(
        layout,
        source_root=tmp_path,
        profile=profile,
        active_release=active_release,
        runner=_PlanRunner(),
    )
    assert result is not None
    assert result[0] is plan and result[1] is run
    assert len(terminal_checks) == 1
    assert terminal_checks[0][0] is result[1] and terminal_checks[0][1] is result[0]
    assert terminal_checks[0][2] is control_contracts.DeploymentRunStatus.PROMOTED

    def change_index_during_identity_read(*_args: object, **_kwargs: object) -> SimpleNamespace:
        """模拟身份读取期间另一事务移除索引登记。"""

        index["deployments"] = {}
        return SimpleNamespace(digest=edge_digest)

    monkeypatch.setattr(control_promotion, "load_edge_public_identity", change_index_during_identity_read)
    with pytest.raises(DeploymentControlError) as captured:
        control_promotion.find_resumable_deployment_plan(
            layout,
            source_root=tmp_path,
            profile=profile,
            active_release=active_release,
            runner=_PlanRunner(),
        )
    assert captured.value.diagnostics[0].code == "DEPLOYMENT_INDEX_DRIFT"


def test_install_baseline_classifies_unknown_port_occupation_as_ambiguous(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """首装端口不能证明缺席时必须归入半残基线，而不是普通候选故障。"""

    layout = DeploymentLayout(tmp_path / "deployment")
    policy = load_release_runtime_policy(_ROOT)
    monkeypatch.setattr(os.path, "lexists", lambda _path: False)
    monkeypatch.setattr(control_planning, "_managed_compose_projects", lambda _runner, _instance: frozenset())
    monkeypatch.setattr(
        control_planning,
        "assert_public_endpoint_bindable",
        lambda _exposure: (_ for _ in ()).throw(
            control_diagnostics.control_error(
                "PUBLIC_ENDPOINT_UNAVAILABLE",
                "production edge exposure",
                "合成端口占用",
                "释放端口后重试",
            )
        ),
    )

    with pytest.raises(DeploymentControlError) as captured:
        control_planning.require_install_baseline_absent(
            policy=policy,
            layout=layout,
            instance_root=Path(_profile_values(tmp_path)[deployment_input_specs_by_role()["instance_root"].name]),
            exposure=control_planning.install_exposure_from_profile(_profile_values(tmp_path)),
            runner=_PlanRunner(),
            occupied_networks=(),
        )

    assert captured.value.diagnostics[0].code == "DEPLOYMENT_BASELINE_AMBIGUOUS"


def test_install_baseline_rejects_unowned_partial_storage_control(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """没有 active 绑定的正式存储控制残留仍属于半残基线。"""

    profile = _profile_values(tmp_path)
    instance_root = Path(profile[deployment_input_specs_by_role()["instance_root"].name])
    storage_control_root = instance_root / STORAGE_GENERATION_CONTROL_PATH
    storage_control_root.mkdir(parents=True)
    monkeypatch.setattr(
        os.path,
        "lexists",
        lambda path: Path(path) == storage_control_root,
    )
    monkeypatch.setattr(control_planning, "active_storage_binding", lambda _root: None)

    with pytest.raises(DeploymentControlError) as captured:
        control_planning.require_install_baseline_absent(
            policy=load_release_runtime_policy(_ROOT),
            layout=DeploymentLayout(tmp_path / "deployment"),
            instance_root=instance_root,
            exposure=control_planning.install_exposure_from_profile(profile),
            runner=_PlanRunner(),
            occupied_networks=(),
        )

    assert captured.value.diagnostics[0].code == "DEPLOYMENT_BASELINE_AMBIGUOUS"


def test_install_forward_recovery_rejects_discarded_storage_without_rebinding_intent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实登记与状态解码后，非零 EMPTY 拒绝旧意图且冻结证据不变。"""

    context = _build_context(tmp_path, materialize_layout=True, materialize_release_contracts=False)
    layout, plan = context.deployment_layout, context.plan
    _allow_executor_owned_deployment_layout(monkeypatch)
    plan_id = str(plan["plan_id"])
    run = {
        "schema": control_contracts.RUN_SCHEMA,
        "plan_id": plan_id,
        "status": control_contracts.DeploymentRunStatus.PROMOTING.value,
        "install_storage_intent": control_state_store.install_storage_intent_document(plan),  # noqa: SLF001
    }
    layout.plan_file(plan_id).write_bytes(canonical_json_bytes(plan) + b"\n")
    layout.run_file(plan_id).write_bytes(canonical_json_bytes(run) + b"\n")
    control_state_store.update_index(  # noqa: SLF001
        layout,
        plan_id=plan_id,
        release_id=str(plan["release"]["release_id"]),
        candidate_ref=str(plan["release"]["candidate_ref"]),
    )
    instance_root = Path(context.profile[deployment_input_specs_by_role()["instance_root"].name])
    control_root = instance_root / STORAGE_GENERATION_CONTROL_PATH
    control_root.mkdir(parents=True)
    state_file = control_root / STORAGE_GENERATION_STATE_FILE_NAME
    payload = {
        "format_version": STORAGE_GENERATION_STATE_FORMAT_VERSION,
        "revision": 3,
        "phase": "empty",
        "prepared": None,
        "active": None,
        "preparation": None,
    }
    state_file.write_bytes(
        canonical_storage_generation_json_bytes(
            {
                "envelope_version": STORAGE_GENERATION_STATE_FORMAT_VERSION,
                "payload_sha256": control_local_io.sha256_bytes(canonical_storage_generation_json_bytes(payload)),
                "payload": payload,
            }
        )
    )
    before = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    before_paths = set(tmp_path.rglob("*"))
    monkeypatch.setattr(control_promotion, "registered_release_root", lambda _plan, _layout: context.release_root)
    monkeypatch.setattr(control_promotion, "verify_registered_release", lambda *_args: None)
    monkeypatch.setattr(control_promotion, "profile_contract", lambda _root: object())
    monkeypatch.setattr(control_promotion, "load_profile", lambda *_args: context.profile)
    monkeypatch.setattr(
        control_state_store,
        "read_storage_generation_state_projection",
        lambda root: parse_storage_generation_state_bytes(
            (root / STORAGE_GENERATION_CONTROL_PATH / STORAGE_GENERATION_STATE_FILE_NAME).read_bytes(),
        ),
    )
    monkeypatch.setattr(
        control_promotion,
        "deployment_input_snapshot",
        lambda *_args, **_kwargs: pytest.fail("旧意图拒绝后不能创建新源码快照或计划"),
    )
    calls: list[object] = []

    def reject_mutation(*args: object, **kwargs: object) -> None:
        """记录任何越过恢复守卫的外部调用并立即失败。"""

        calls.append((args, kwargs))
        pytest.fail("拒绝恢复时不能执行外部 mutation")

    runner = SimpleNamespace(run=reject_mutation)
    with pytest.raises(DeploymentControlError) as captured:
        control_promotion.find_resumable_deployment_plan(
            layout,
            source_root=_ROOT,
            profile=context.profile,
            active_release=None,
            runner=runner,
        )
    assert captured.value.diagnostics[0].code == "DEPLOYMENT_BASELINE_AMBIGUOUS"
    assert calls == []
    assert set(tmp_path.rglob("*")) == before_paths
    assert {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()} == before


class _InstallStoragePowerLoss(BaseException):
    """模拟宿主进程在外部存储 mutation 已发生后立即消失。"""


def test_install_storage_recovery_classifier_accepts_only_owner_intent_states(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """仅同一 owner intent 可以续做准备或晋升，活动态只补齐绑定。"""

    expected_binding = ("generation-install", "instance-install")
    expected_projection = StorageGenerationBindingProjection(
        generation_ref=expected_binding[0],
        instance_ref=expected_binding[1],
        source="empty",
        database_id="database_install",
        deployment_kind="production",
        source_digest=None,
        schemas={domain: {"schema_version": 1, "schema_fingerprint": "a" * 64, "catalog_fingerprint": "b" * 64}
                 for domain in ("app_ops", "wb_identity", "wb_upload", "wb_ocr", "app_core")},
    )
    preparation = StoragePreparationProjection(
        preparation_ref="a" * 64, generation_ref=expected_binding[0], instance_ref=expected_binding[1],
        database_id=expected_projection.database_id, deployment_kind="production",
        inputs_digest="sha256:" + "b" * 64, created_at_us=1,
    )
    projections = (
        (
            StorageGenerationStateProjection(
                revision=0,
                phase=StoragePhase.EMPTY,
                prepared=None,
                active=None,
            ),
            "control_only",
        ),
        (
            StorageGenerationStateProjection(
                revision=1, phase=StoragePhase.PREPARING, prepared=None, active=None, preparation=preparation,
            ),
            "preparing",
        ),
        (
            StorageGenerationStateProjection(
                revision=1,
                phase=StoragePhase.PREPARED,
                prepared=expected_projection,
                active=None,
            ),
            "prepared",
        ),
        (
            StorageGenerationStateProjection(
                revision=2,
                phase=StoragePhase.PUBLISHING,
                prepared=expected_projection,
                active=None,
            ),
            "prepared",
        ),
        (
            StorageGenerationStateProjection(
                revision=3,
                phase=StoragePhase.ACTIVE,
                prepared=None,
                active=expected_projection,
            ),
            "active",
        ),
    )
    monkeypatch.setattr(os.path, "lexists", lambda _path: True)
    current: dict[str, StorageGenerationStateProjection] = {"projection": projections[0][0]}
    monkeypatch.setattr(
        control_state_store,
        "read_storage_generation_state_projection",
        lambda _root: current["projection"],
    )
    for projection, expected_phase in projections:
        current["projection"] = projection
        phase, revision = control_state_store.install_storage_recovery_state(  # noqa: SLF001
            tmp_path / "instance",
            expected_binding=expected_binding,
        )
        assert phase.value == expected_phase
        assert revision == projection.revision

    current["projection"] = dataclasses.replace(
        projections[-1][0],
        active=dataclasses.replace(
            expected_projection,
            instance_ref="instance-foreign",
        ),
    )
    with pytest.raises(DeploymentControlError) as captured:
        control_state_store.install_storage_recovery_state(  # noqa: SLF001
            tmp_path / "instance",
            expected_binding=expected_binding,
        )
    assert captured.value.diagnostics[0].code == "DEPLOYMENT_BASELINE_AMBIGUOUS"

    for storage_phase in (StoragePhase.PREPARED, StoragePhase.PUBLISHING):
        for prepared, active in (
            (dataclasses.replace(expected_projection, generation_ref="generation-foreign"), None),
            (dataclasses.replace(expected_projection, instance_ref="instance-foreign"), None),
            (dataclasses.replace(expected_projection, source="restored", source_digest="a" * 64), None),
            (expected_projection, expected_projection),
        ):
            current["projection"] = StorageGenerationStateProjection(
                revision=2, phase=storage_phase, prepared=prepared, active=active,
            )
            with pytest.raises(DeploymentControlError) as rejected:
                control_state_store.install_storage_recovery_state(  # noqa: SLF001
                    tmp_path / "instance", expected_binding=expected_binding,
                )
            assert rejected.value.diagnostics[0].code == "DEPLOYMENT_BASELINE_AMBIGUOUS"

    for changed in (
        dataclasses.replace(preparation, generation_ref="foreign-generation"),
        dataclasses.replace(preparation, instance_ref="foreign-instance"),
        dataclasses.replace(preparation, deployment_kind="workbench"),
    ):
        current["projection"] = StorageGenerationStateProjection(
            revision=1, phase=StoragePhase.PREPARING, prepared=None, active=None, preparation=changed,
        )
        with pytest.raises(DeploymentControlError) as rejected:
            control_state_store.install_storage_recovery_state(
                tmp_path / "instance", expected_binding=expected_binding,
            )
        assert rejected.value.diagnostics[0].code == "DEPLOYMENT_BASELINE_AMBIGUOUS"

    for revision in (1, 2):
        current["projection"] = dataclasses.replace(projections[0][0], revision=revision)
        with pytest.raises(DeploymentControlError) as discarded:
            control_state_store.install_storage_recovery_state(  # noqa: SLF001
                tmp_path / "instance",
                expected_binding=expected_binding,
            )
        assert discarded.value.diagnostics[0].code == "DEPLOYMENT_BASELINE_AMBIGUOUS"


def _exercise_install_storage_power_loss(
    *,
    failure_point: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[dict[str, Any], list[str]]:
    """在指定正式存储命令后断电，并验证同一 journal 按物理状态幂等续跑。

    参数:
        failure_point（str）表示初始化、凭据检查、preparing、prepare、publishing 或 promote 中的精确中断点。
        tmp_path（Path）表示测试独占的部署与正式实例根。
        monkeypatch（pytest.MonkeyPatch）表示替换外部存储命令和登记读取边界。

    返回:
        tuple[dict[str, Any], list[str]]: 完成恢复后的原地 run journal 与完整 mutation 事件序列。
    """

    plan_id = "e" * control_local_io.PLAN_ID_HEX_LENGTH
    generation_ref = "generation-install"
    instance_ref = "instance-install"
    layout = DeploymentLayout(tmp_path / "deployment")
    plan = {**_promotion_plan_fields(layout.root), "plan_id": plan_id}
    plan.update(
        {
            "deployment_kind": "install",
            "mode": "candidate",
            "production_storage": {
                "generation_ref": generation_ref,
                "instance_ref": instance_ref,
            },
        }
    )
    run: dict[str, Any] = {
        "schema": RUN_SCHEMA,
        "plan_id": plan_id,
        "status": control_contracts.DeploymentRunStatus.PROMOTING.value,
        "promotion_completed_phases": [],
        "promotion_inflight_phase": "production_preflight_passed",
        "promotion_rollback_inflight_phase": None,
        "promotion_phase_evidence": {},
    }
    instance_root = tmp_path / "instance"
    executor = _promotion_executor(tmp_path, run, layout=layout, plan=plan)
    instance_root_name = deployment_input_specs_by_role()["instance_root"].name
    executor.production_environment = {instance_root_name: str(instance_root)}
    executor.verified_image_ids = {"operations": f"sha256:{'1' * 64}"}
    executor._prepared_preflight_evidence = {"readiness": "stable"}  # noqa: SLF001

    state: dict[str, Any] = {
        "phase": StoragePhase.EMPTY,
        "revision": 0,
    }
    events: list[str] = []
    interrupted = True

    def persist() -> None:
        """记录 WAL 是否先于任何正式存储 mutation。"""

        intent = run.get("install_storage_intent")
        events.append("persist:intent" if intent is not None else "persist:other")

    def initialize_storage(**_kwargs: object) -> None:
        """幂等物化 control-only 状态，并在指定点模拟断电。"""

        nonlocal interrupted
        assert instance_root.is_dir()
        events.append("initialize")
        (instance_root / STORAGE_GENERATION_CONTROL_PATH).mkdir(parents=True, mode=0o700, exist_ok=True)
        if failure_point == "initialize" and interrupted:
            interrupted = False
            raise _InstallStoragePowerLoss

    def storage_projection(_instance_root: Path) -> StorageGenerationStateProjection:
        """只替代外部存储读取，首装分类器和恢复入口仍走真实实现。"""
        assert _instance_root == instance_root
        binding = StorageGenerationBindingProjection(
            generation_ref=generation_ref, instance_ref=instance_ref, database_id="database-install",
            deployment_kind="production", source="empty", source_digest=None,
            schemas={domain: {"schema_version": 1, "schema_fingerprint": "a" * 64, "catalog_fingerprint": "b" * 64}
                     for domain in ("app_ops", "wb_identity", "wb_upload", "wb_ocr", "app_core")},
        )
        return StorageGenerationStateProjection(
            revision=state["revision"], phase=state["phase"],
            prepared=binding if state["phase"] in {StoragePhase.PREPARED, StoragePhase.PUBLISHING} else None,
            active=binding if state["phase"] is StoragePhase.ACTIVE else None,
            preparation=StoragePreparationProjection(
                preparation_ref="a" * 64, generation_ref=generation_ref, instance_ref=instance_ref,
                database_id=binding.database_id, deployment_kind="production",
                inputs_digest="sha256:" + "b" * 64, created_at_us=1,
            ) if state["phase"] is StoragePhase.PREPARING else None,
        )

    def verify_secrets(_environment: Mapping[str, str]) -> dict[str, int]:
        """存储返回后才核完整文件；检查失败时禁止继续准备代次。"""
        nonlocal interrupted
        assert events[-1] == "initialize"
        events.append("verify-secrets")
        if failure_point == "secrets" and interrupted:
            interrupted = False
            raise _InstallStoragePowerLoss
        return {}

    def storage_command(
        command: StorageGenerationCommand,
        *arguments: str,
    ) -> dict[str, object]:
        """先提交合成物理状态，再在 PREPARE/PROMOTE 边界模拟断电。"""

        nonlocal interrupted
        events.append(command.value)
        assert arguments == ("--expected-revision", str(state["revision"]))
        if command is StorageGenerationCommand.PREPARE_EMPTY:
            assert state["phase"] in {StoragePhase.EMPTY, StoragePhase.PREPARING}
            state.update(phase=StoragePhase.PREPARING, revision=1)
            if failure_point == "preparing" and interrupted:
                interrupted = False
                raise _InstallStoragePowerLoss
            state.update(phase=StoragePhase.PREPARED, revision=2)
            if failure_point == "prepare" and interrupted:
                interrupted = False
                raise _InstallStoragePowerLoss
            return {"revision": 2}
        if command is StorageGenerationCommand.PROMOTE:
            assert state["phase"] in {StoragePhase.PREPARED, StoragePhase.PUBLISHING}
            state.update(phase=StoragePhase.PUBLISHING, revision=3)
            if failure_point == "publishing" and interrupted:
                interrupted = False
                raise _InstallStoragePowerLoss
            state.update(phase=StoragePhase.ACTIVE, revision=4)
            if failure_point == "promote" and interrupted:
                interrupted = False
                raise _InstallStoragePowerLoss
            return {"revision": 4, "phase": "active"}
        raise AssertionError(command)

    monkeypatch.setattr(executor, "_persist", persist)
    monkeypatch.setattr(
        control_promotion,
        "_initialize_production_storage_control",
        initialize_storage,
    )
    monkeypatch.setattr(control_state_store, "read_storage_generation_state_projection", storage_projection)
    monkeypatch.setattr(control_promotion, "host_file_contract_preflight", verify_secrets)
    monkeypatch.setattr(executor, "_production_storage_command", storage_command)

    with pytest.raises(_InstallStoragePowerLoss):
        executor._phase_preflight_production()  # noqa: SLF001

    intent = run.get("install_storage_intent")
    assert isinstance(intent, dict)
    assert intent == {
        "schema": control_state_store._INSTALL_STORAGE_INTENT_SCHEMA,  # noqa: SLF001
        "plan_sha256": control_local_io.sha256_bytes(canonical_json_bytes(plan)),
        "expected_generation_ref": generation_ref,
        "expected_instance_ref": instance_ref,
        "preserve_on_failure": True,
    }
    assert "install_storage_binding" not in run
    assert events[0] == "persist:intent"

    monkeypatch.setattr(
        control_state_store,
        "load_deployment_index",
        lambda _layout: {"deployments": {plan_id: {}}},
    )
    monkeypatch.setattr(
        control_promotion,
        "load_registered_audit_run",
        lambda _path, **_kwargs: (plan, layout, run),
    )
    monkeypatch.setattr(control_promotion, "registered_release_root", lambda *_args: tmp_path / "release")
    monkeypatch.setattr(control_promotion, "verify_registered_release", lambda *_args: None)
    monkeypatch.setattr(control_promotion, "profile_contract", lambda _root: object())
    monkeypatch.setattr(control_promotion, "load_profile", lambda *_args: {instance_root_name: str(instance_root)})
    monkeypatch.setattr(
        control_promotion,
        "deployment_input_snapshot",
        lambda *_args, **_kwargs: pytest.fail("正式存储中断恢复不得按当前源码生成另一个 plan"),
    )
    assert control_promotion.find_resumable_deployment_plan(
        layout,
        source_root=tmp_path,
        profile={},
        active_release=None,
        runner=_PlanRunner(),
    ) == (plan, run)

    executor._phase_preflight_production()  # noqa: SLF001
    assert run["install_storage_binding"] == {
        "schema": control_state_store.INSTALL_STORAGE_BINDING_SCHEMA,  # noqa: SLF001
        "generation_ref": generation_ref,
        "instance_ref": instance_ref,
        "preserve_on_failure": True,
    }
    assert state["phase"] is StoragePhase.ACTIVE
    return run, events


def test_install_storage_initialize_interruption_resumes_from_control_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """初始化已创建控制目录但宿主中断时，intent 允许同 plan 幂等续跑。"""

    _run, events = _exercise_install_storage_power_loss(
        failure_point="initialize",
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
    )
    assert events.count("initialize") == 2
    assert events.count("prepare-empty") == 1
    assert events.count("promote") == 1


def test_install_secret_verification_failure_resumes_before_preparing_storage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """完整凭据检查失败时保留已登记存储，恢复后重新检查再准备和发布。"""
    _run, events = _exercise_install_storage_power_loss(
        failure_point="secrets", tmp_path=tmp_path, monkeypatch=monkeypatch,
    )
    assert events.count("verify-secrets") == 2
    assert events.index("verify-secrets") < events.index("prepare-empty") < events.index("promote")
    assert events.count("prepare-empty") == events.count("promote") == 1


@pytest.mark.parametrize("failure_point", ("preparing", "prepare"))
def test_install_storage_prepare_interruption_resumes_from_recorded_phase(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_point: str,
) -> None:
    """准备中的同意图按原修订续作；已准备状态直接消费持久修订执行晋升。"""

    _run, events = _exercise_install_storage_power_loss(
        failure_point=failure_point,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
    )
    assert events.count("prepare-empty") == (2 if failure_point == "preparing" else 1)
    assert events.count("promote") == 1


@pytest.mark.parametrize("failure_point", ["publishing", "promote"])
def test_install_storage_promote_interruption_resumes_original_publication(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_point: str,
) -> None:
    """发布中断按原 revision 对账；ACTIVE 已落盘只补绑定，两者均不重新准备。"""

    _run, events = _exercise_install_storage_power_loss(
        failure_point=failure_point,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
    )
    assert events.count("prepare-empty") == 1
    assert events.count("promote") == (2 if failure_point == "publishing" else 1)


def test_candidate_abort_allows_unconfirmed_readiness_but_rejects_formal_mutation() -> None:
    """仅有有效 readiness 尝试时可取消；确认、正式阶段或提交点出现即失败关闭。"""

    plan = {"schema": control_contracts.PLAN_SCHEMA}
    candidate_only: dict[str, object] = {
        "status": control_contracts.DeploymentRunStatus.CANDIDATE_PASSED.value,
        "promotion_completed_phases": [],
        "promotion_inflight_phase": None,
        "promotion_rollback_inflight_phase": None,
        "promotion_phase_evidence": {},
        "promotion_stage_deadlines_seconds": {},
    }
    assert control_candidate._candidate_abort_can_start(plan, candidate_only)
    attempt = {"schema": "lyraflockDeploymentPromotionAttempt/v1", "sequence": 1,
               "started_at": "2026-08-14T00:00:00Z"}
    waiting = {**candidate_only, "promotion_attempt": attempt}
    assert control_candidate._candidate_abort_can_start(plan, waiting)
    for changed in (
        {"promotion_attempt": {**attempt, "sequence": 2}},
        {"promotion_attempt": {"unexpected": True}},
        {"promotion_confirmation": {"accepted": True}},
        {"promotion_completed_phases": ["production_preflight_passed"]},
        {"promotion_inflight_phase": "production_preflight_passed"},
        {"promotion_phase_evidence": {"new_edge_started": {"present": True}}},
        {"promotion_stage_deadlines_seconds": {"new_edge_started": 30}},
        {"new_backend": {"present": True}},
        {"install_network": {"present": True}},
        {"install_storage_intent": {"present": True}},
        {"install_commit_point": {"traffic_may_have_started": True}},
    ):
        assert not control_candidate._candidate_abort_can_start(plan, {**waiting, **changed})


def test_candidate_environment_restore_requires_both_frozen_digests(tmp_path: Path) -> None:
    """只恢复冻结正式投影；已是候选时不写，任一摘要漂移均拒绝。"""

    path = tmp_path / "resolved.env"
    candidate = {"INSTANCE": "candidate"}
    production = control_local_io.render_env({"INSTANCE": "production"})
    expected = {
        "candidate_resolved_env_digest": control_local_io.sha256_bytes(control_local_io.render_env(candidate)),
        "production_resolved_env_digest": control_local_io.sha256_bytes(production),
    }
    path.write_bytes(production)
    control_candidate._restore_candidate_environment(path, expected, candidate)
    assert path.read_bytes() == control_local_io.render_env(candidate)
    restored_metadata = path.stat()
    control_candidate._restore_candidate_environment(path, expected, candidate)
    assert (path.stat().st_ino, path.stat().st_mtime_ns) == (
        restored_metadata.st_ino, restored_metadata.st_mtime_ns,
    )

    for actual, proposed in ((b"INSTANCE=unexpected\n", candidate), (production, {"INSTANCE": "other"})):
        path.write_bytes(actual)
        with pytest.raises(DeploymentControlError):
            control_candidate._restore_candidate_environment(path, expected, proposed)
        assert path.read_bytes() == actual


def test_install_commit_point_is_bound_to_plan_and_phase_prefix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """提交点须与 plan 和首次 edge 激活前缀闭合，且不得与 inverse 游标并存。"""

    plan_id = "c" * control_local_io.PLAN_ID_HEX_LENGTH
    plan = _promotion_plan_document(plan_id)
    plan["deployment_kind"] = "install"
    plan["release"] = {"release_id": "new"}
    commit_phase_index = next(index for index, phase in enumerate(PROMOTION_PHASES) if phase.name == "new_edge_started")
    completed = [phase.name for phase in PROMOTION_PHASES[:commit_phase_index]]
    run: dict[str, Any] = {
        "schema": RUN_SCHEMA,
        "plan_id": plan_id,
        "status": control_contracts.DeploymentRunStatus.COMMITTED_NEEDS_ATTENTION.value,
        "promotion_completed_phases": completed,
        "promotion_phase_evidence": {name: {"synthetic": True} for name in completed},
        "promotion_inflight_phase": "new_edge_started",
        "install_commit_point": {
            "schema": "lyraflockDeploymentInstallCommitPoint/v1",
            "plan_sha256": control_local_io.sha256_bytes(canonical_json_bytes(plan)),
            "release_id": "new",
            "traffic_may_have_started": True,
        },
    }
    executor = _promotion_executor(tmp_path, run, plan=plan)

    assert executor._validated_install_commit_point() == run["install_commit_point"]  # noqa: SLF001

    run["promotion_rollback_inflight_phase"] = "new_edge_started"
    monkeypatch.setattr(executor, "_undo_incomplete_install", lambda **_kwargs: pytest.fail("提交点后不得执行 inverse"))
    with pytest.raises(DeploymentControlError) as captured:
        executor.execute()
    assert captured.value.diagnostics[0].code == "PROMOTION_JOURNAL_DRIFT"
    run["promotion_rollback_inflight_phase"] = None

    run["install_commit_point"] = {"traffic_may_have_started": True}
    with pytest.raises(DeploymentControlError) as captured:
        executor._validated_install_commit_point()  # noqa: SLF001
    assert captured.value.diagnostics[0].code == "PROMOTION_JOURNAL_DRIFT"

    run.pop("install_commit_point")
    with pytest.raises(DeploymentControlError) as captured:
        executor._validated_install_commit_point()  # noqa: SLF001
    assert captured.value.diagnostics[0].code == "PROMOTION_JOURNAL_DRIFT"


def test_install_committed_partial_edge_start_resumes_fix_forward(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """提交点后部分 unit 已启动时不得用前一阶段 inactive 条件阻断幂等 fix-forward。"""

    plan_id = "d" * control_local_io.PLAN_ID_HEX_LENGTH
    plan = _promotion_plan_document(plan_id)
    plan["deployment_kind"] = "install"
    plan["release"] = {"release_id": "new"}
    commit_phase_index = next(index for index, phase in enumerate(PROMOTION_PHASES) if phase.name == "new_edge_started")
    completed = [phase.name for phase in PROMOTION_PHASES[:commit_phase_index]]
    run: dict[str, Any] = {
        "schema": RUN_SCHEMA,
        "plan_id": plan_id,
        "status": control_contracts.DeploymentRunStatus.COMMITTED_NEEDS_ATTENTION.value,
        "promotion_completed_phases": completed,
        "promotion_phase_evidence": {name: {"synthetic": True} for name in completed},
        "promotion_inflight_phase": "new_edge_started",
        "promotion_rollback_inflight_phase": None,
        "install_commit_point": {
            "schema": "lyraflockDeploymentInstallCommitPoint/v1",
            "plan_sha256": control_local_io.sha256_bytes(canonical_json_bytes(plan)),
            "release_id": "new",
            "traffic_may_have_started": True,
        },
    }
    observed: list[str] = []
    synthetic_phases: list[DeploymentPhaseSpec[PromotionExecutor]] = []
    for phase in PROMOTION_PHASES:
        phase_name = phase.name

        def record_phase(
            executor: PromotionExecutor,
            name: str = phase_name,
        ) -> None:
            """记录 fix-forward 阶段并生成最小证据。"""

            observed.append(name)
            assert executor.journal.read().inflight == name
            executor.journal.record({"synthetic": True})

        def reject_inverse(
            _executor: PromotionExecutor,
            name: str = phase_name,
        ) -> None:
            """提交点后的测试路径不得触发 inverse。"""

            pytest.fail(f"committed install invoked inverse:{name}")

        synthetic_phases.append(
            dataclasses.replace(
                phase,
                action=record_phase,
                rollback=reject_inverse,
            )
        )
    monkeypatch.setattr(control_promotion, "PROMOTION_PHASES", tuple(synthetic_phases))
    layout = DeploymentLayout(tmp_path / "deployment")
    _create_managed_layout(layout)
    executor = _promotion_executor(tmp_path, run, layout=layout, plan=plan)
    resume_evidence_checks = 0

    def verify_evidence_only() -> None:
        """记录提交点后使用不要求 edge inactive 的证据复核。"""

        nonlocal resume_evidence_checks
        resume_evidence_checks += 1

    monkeypatch.setattr(executor, "_verify_resume_evidence", verify_evidence_only)
    monkeypatch.setattr(
        executor,
        "_verify_resume_state",
        lambda: pytest.fail("partial committed edge must not require pre-start runtime state"),
    )
    monkeypatch.setattr(control_promotion, "require_index_registration", lambda *_args, **_kwargs: None)

    with pytest.raises(DeploymentControlError) as captured:
        executor.execute()

    assert resume_evidence_checks == 1
    assert observed == [phase.name for phase in synthetic_phases[commit_phase_index:]]
    assert run["status"] == control_contracts.DeploymentRunStatus.COMMITTED_NEEDS_ATTENTION.value
    assert captured.value.diagnostics[0].remediation.startswith("首装已越过提交点")
    assert "fix-forward" in captured.value.diagnostics[0].remediation


def test_install_cannot_undo_completed_traffic_phase_without_durable_commit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """合成阶段未产出真实终态证据时，提交前复核复用同一逆序图。"""

    layout = DeploymentLayout(tmp_path / "deployment")
    _create_managed_layout(layout)
    run: dict[str, Any] = {
        "schema": RUN_SCHEMA,
        "plan_id": "b" * control_local_io.PLAN_ID_HEX_LENGTH,
        "status": "candidate_passed",
        "promotion_completed_phases": [],
        "promotion_phase_evidence": {},
    }
    observed: list[str] = []
    synthetic_phases: list[DeploymentPhaseSpec[PromotionExecutor]] = []
    for phase in PROMOTION_PHASES:
        name = phase.name

        def record_promotion_phase(
            executor: PromotionExecutor,
            phase_name: str = name,
        ) -> None:
            """记录合成正式阶段并写入最小结构化证据。"""

            observed.append(phase_name)
            assert executor.journal.read().inflight == phase_name
            executor.journal.record({"synthetic": True})

        def record_rollback(
            _executor: PromotionExecutor,
            phase_name: str = name,
        ) -> None:
            """记录合成正式 inverse。"""

            observed.append(f"undo:{phase_name}")

        synthetic_phases.append(
            dataclasses.replace(
                phase,
                action=record_promotion_phase,
                rollback=record_rollback,
            )
        )
    frozen_phases = tuple(synthetic_phases)
    monkeypatch.setattr(control_promotion, "PROMOTION_PHASES", frozen_phases)
    monkeypatch.setattr(
        control_promotion,
        "require_index_registration",
        lambda *_args, **_kwargs: None,
    )
    executor = _promotion_executor(
        tmp_path,
        run,
        layout=layout,
        plan_id="b" * control_local_io.PLAN_ID_HEX_LENGTH,
    )

    with pytest.raises(DeploymentControlError) as captured:
        executor.execute()

    assert captured.value.diagnostics[0].code == "PROMOTION_JOURNAL_DRIFT"
    assert observed == [phase.name for phase in frozen_phases]
    assert len(executor.completed) == len(frozen_phases)
    assert run["status"] == "promoting"
    assert "promoted_at" not in run


def test_promotion_resume_verifies_only_latest_production_runtime_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """正向续跑只复核最新生产状态，不重放已被后续阶段替代的中间态。"""

    binding_index = next(
        index for index, phase in enumerate(PROMOTION_PHASES) if phase.binds_production_environment
    )
    runtime_phases = PROMOTION_PHASES[binding_index + 1 :]
    assert runtime_phases
    assert {phase.resume_verification_domain for phase in runtime_phases} == {
        control_contracts.DeploymentResumeVerificationDomain.PRODUCTION_RUNTIME
    }

    observed: list[str] = []

    def record_latest_state(
        _executor: PromotionExecutor,
        phase: DeploymentPhaseSpec[PromotionExecutor],
        _evidence: Mapping[str, object],
    ) -> None:
        """记录统一续跑选择器实际调用的阶段验证器。"""

        observed.append(phase.name)

    synthetic_phases = tuple(
        dataclasses.replace(
            phase,
            resume_verifier=record_latest_state,
        )
        for phase in PROMOTION_PHASES
    )
    monkeypatch.setattr(control_promotion, "PROMOTION_PHASES", synthetic_phases)
    run: dict[str, Any] = {
        "schema": RUN_SCHEMA,
        "promotion_completed_phases": [phase.name for phase in synthetic_phases],
        "promotion_phase_evidence": {phase.name: {"synthetic": True} for phase in synthetic_phases},
        "promotion_inflight_phase": None,
        "promotion_rollback_inflight_phase": None,
    }
    executor = _promotion_executor(
        tmp_path,
        run,
        plan_id="b" * control_local_io.PLAN_ID_HEX_LENGTH,
        run_path=tmp_path / "run.json",
    )

    executor._verify_resume_state()

    assert observed == [
        synthetic_phases[binding_index].name,
        synthetic_phases[-1].name,
    ]


def test_install_resume_requires_registered_container_and_image() -> None:
    """续跑须匹配已登记的 backend 容器和镜像。"""

    previous = {
        "container_id": "old-container",
        "image_id": "sha256:old-image",
        "running": True,
        "health": "healthy",
        "restart_count": 0,
    }
    recreated = {
        **previous,
        "container_id": "new-container",
    }

    assert_backend_runtime(previous, registered_backend=previous)
    with pytest.raises(DeploymentControlError):
        assert_backend_runtime(
            recreated,
            registered_backend=previous,
        )
    with pytest.raises(DeploymentControlError):
        assert_backend_runtime(
            {
                **recreated,
                "image_id": "sha256:other-image",
            },
            registered_backend=previous,
        )


@pytest.mark.parametrize("controlled_error", (False, True))
def test_promotion_failure_rolls_back_partial_phase_then_completed_prefix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    controlled_error: bool,
) -> None:
    """阶段失败先逆序撤回当前阶段及前缀，原异常只补充已完成恢复的处置。"""

    layout = DeploymentLayout(tmp_path / "deployment")
    _create_managed_layout(layout)
    run: dict[str, Any] = {
        "schema": RUN_SCHEMA,
        "promotion_completed_phases": [],
        "promotion_phase_evidence": {},
    }
    observed: list[str] = []
    first, second = PROMOTION_PHASES[:2]
    diagnostic = control_contracts.Diagnostic(
        "SYNTHETIC_PROMOTION_FAILURE", second.name, "synthetic phase failure", "检查阶段外部依赖",
    )
    failure = (
        DeploymentControlError(diagnostic, human_locations=(str(tmp_path / "failure.log"),))
        if controlled_error else RuntimeError("synthetic phase failure")
    )

    def record_first(executor: PromotionExecutor) -> None:
        """记录第一个合成正式阶段。"""

        assert executor.journal.read().inflight == first.name
        executor.journal.record({"synthetic": True})

    def fail_second(_executor: PromotionExecutor) -> None:
        """模拟第二个正式阶段失败。"""

        raise failure

    synthetic_phases: list[DeploymentPhaseSpec[PromotionExecutor]] = []
    for phase in PROMOTION_PHASES:
        name = phase.name

        action = record_first if phase is first else fail_second if phase is second else phase.action
        synthetic_phases.append(
            dataclasses.replace(
                phase,
                action=action,
                rollback=_phase_rollback_recorder(observed, name),
            )
        )
    frozen_phases = tuple(synthetic_phases)
    monkeypatch.setattr(control_promotion, "PROMOTION_PHASES", frozen_phases)
    monkeypatch.setattr(
        control_promotion,
        "require_index_registration",
        lambda *_args, **_kwargs: None,
    )
    plan = _promotion_plan_document()
    executor = _promotion_executor(
        tmp_path,
        run,
        layout=layout,
        plan=plan,
        run_path=layout.run_file("c" * control_local_io.PLAN_ID_HEX_LENGTH),
    )

    with pytest.raises(RuntimeError, match="synthetic") as captured:
        executor.execute()

    assert captured.value is failure
    assert failure.args == (diagnostic.reason,)
    assert observed == [second.name, first.name]
    assert executor.completed == ()
    assert run["status"] == control_contracts.DeploymentRunStatus.PROMOTING.value
    if controlled_error:
        assert isinstance(failure, DeploymentControlError)
        actual = failure.diagnostics[0]
        assert (actual.code, actual.key, actual.reason) == (diagnostic.code, diagnostic.key, diagnostic.reason)
        assert failure.human_locations == (str(tmp_path / "failure.log"),)
        assert actual.remediation.startswith("本计划运行对象已撤回")
        assert diagnostic.remediation in actual.remediation


@pytest.mark.parametrize(
    ("failure_point", "committed", "write_mode"),
    (
        ("write_ahead", False, "before"),
        ("completion", False, "before"),
        ("initial", False, "before"),
        ("empty_initial", False, "before"),
        ("write_ahead", True, "before"),
        ("resumed_write_ahead", True, "before"),
        ("initial", True, "before"),
        ("write_ahead", False, "after_replace"),
        ("write_ahead", False, "persistent"),
        ("write_ahead", True, "persistent"),
    ),
)
def test_promotion_journal_failure_recovers_only_executed_phases(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_point: str,
    committed: bool,
    write_mode: str,
) -> None:
    """写前或完成写失败恢复已执行前缀；未执行阶段不做 inverse，首装提交后保留运行态。"""

    layout = DeploymentLayout(tmp_path / "deployment")
    _create_managed_layout(layout)
    inverse_calls: list[str] = []
    action_calls: list[str] = []
    resumed_inflight = failure_point == "resumed_write_ahead"
    previous_name = (
        "new_edge_installed" if resumed_inflight else "new_edge_started" if committed else "previous_service_stopped"
    )
    current_name = "new_edge_started" if resumed_inflight else "synthetic_completed_action"
    runner = control_local_io.SubprocessCommandRunner(control_environment=TEST_CONTROL_ENVIRONMENT)

    def previous_action(executor: PromotionExecutor) -> None:
        """模拟已成功停止服务的阶段留下被接受的 inactive 查询回执。"""
        executor.journal.record({"synthetic": True})
        runner._record_external_failure(exit_code=3, stdout="inactive\n", stderr="")

    def action(executor: PromotionExecutor) -> None:
        """记录已开始的当前阶段并生成真实调度器消费的证据。"""
        action_calls.append(current_name)
        executor.journal.record({"synthetic": True})

    phases: tuple[DeploymentPhaseSpec[PromotionExecutor], ...] = (
        DeploymentPhaseSpec[PromotionExecutor](
            name=previous_name, action=previous_action,
            rollback=lambda _executor: inverse_calls.append(previous_name), resume_verifier=lambda *_args: None,
        ),
        DeploymentPhaseSpec[PromotionExecutor](
            name=current_name, action=action, predecessor=previous_name,
            rollback=lambda _executor: inverse_calls.append(current_name), resume_verifier=lambda *_args: None,
        ),
    )
    if not committed:
        phases += (DeploymentPhaseSpec[PromotionExecutor](
            name="new_edge_started", action=lambda _executor: None, predecessor=current_name,
            rollback=lambda _executor: inverse_calls.append("new_edge_started"), resume_verifier=lambda *_args: None,
        ),)
    monkeypatch.setattr(control_promotion, "PROMOTION_PHASES", phases)
    monkeypatch.setattr(control_promotion, "require_index_registration", lambda *_args, **_kwargs: None)
    completed = (
        [] if failure_point == "empty_initial" or failure_point == "write_ahead" and not committed else [previous_name]
    )
    original_inflight = current_name if resumed_inflight else None
    run: dict[str, Any] = {
        "schema": RUN_SCHEMA,
        "status": control_contracts.DeploymentRunStatus.PROMOTING.value,
        "promotion_completed_phases": completed,
        "promotion_inflight_phase": original_inflight,
        "promotion_phase_evidence": {name: {"synthetic": True} for name in completed},
    }
    plan = _promotion_plan_document()
    plan.update(release={"release_id": "release-target"})
    if committed:
        run["install_commit_point"] = {
            "schema": "lyraflockDeploymentInstallCommitPoint/v1",
            "plan_sha256": control_local_io.sha256_bytes(canonical_json_bytes(plan)),
            "release_id": "release-target", "traffic_may_have_started": True,
        }
    executor = _promotion_executor(tmp_path, run, layout=layout, plan=plan, runner=runner)
    runner._record_external_failure(exit_code=3, stdout="inactive\n", stderr="")
    original_persist = executor._persist
    original_persist()
    failure = OSError("synthetic journal failure")
    failed = False
    initial_write_completed = False
    durable_before_failure: bytes | None = None
    replaced: list[dict[str, Any]] = []

    def persist_with_failure() -> None:
        """按事务边界注入写入或 replace 后目录同步失败，其他写入使用真实原子文件。"""
        nonlocal failed, durable_before_failure, initial_write_completed
        target_write = (
            failure_point in {"initial", "empty_initial"}
            or (failure_point == "write_ahead" and run["promotion_inflight_phase"] == current_name)
            or (resumed_inflight and initial_write_completed)
            or (failure_point == "completion" and current_name in executor.completed)
        )
        if failed and write_mode == "persistent":
            raise failure
        if target_write and not failed:
            failed = True
            durable_before_failure = executor.run_path.read_bytes()
            if write_mode == "after_replace":
                def fail_directory_sync(_path: Path) -> None:
                    """在真实原子替换之后中断目录同步。"""
                    raise failure
                with monkeypatch.context() as sync_patch:
                    sync_patch.setattr(control_local_io, "_fsync_directory", fail_directory_sync)
                    try:
                        original_persist()
                    except DeploymentControlError:
                        replaced.append(json.loads(executor.run_path.read_bytes()))
                        raise
            raise failure
        original_persist()
        initial_write_completed = True

    monkeypatch.setattr(executor, "_persist", persist_with_failure)
    with pytest.raises((OSError, DeploymentControlError)) as captured:
        executor.execute()

    assert failed
    assert action_calls == ([current_name] if failure_point == "completion" else [])
    if committed or failure_point == "empty_initial":
        assert inverse_calls == []
    else:
        assert inverse_calls == ([current_name] if failure_point == "completion" else []) + [previous_name]
        assert executor.completed == ()
        assert run["promotion_inflight_phase"] is None
        assert run["promotion_rollback_inflight_phase"] is None
    if committed:
        assert run["status"] == control_contracts.DeploymentRunStatus.COMMITTED_NEEDS_ATTENTION.value
        assert executor.completed == (previous_name,)
        assert executor._validated_install_commit_point() == run["install_commit_point"]
        assert run["promotion_inflight_phase"] == original_inflight
    elif failure_point != "empty_initial":
        assert run["status"] == control_contracts.DeploymentRunStatus.PROMOTING.value
    if write_mode == "after_replace":
        assert replaced[0]["promotion_inflight_phase"] == current_name
        assert isinstance(captured.value, DeploymentControlError)
        assert captured.value.diagnostics[0].code == "ATOMIC_WRITE_FAILED"
        assert captured.value.__cause__ is failure
    elif write_mode == "persistent" and not committed:
        assert isinstance(captured.value, DeploymentControlError)
        assert captured.value.diagnostics[0].code == "PROMOTION_JOURNAL_DURABILITY_LOST"
    elif failure_point == "completion":
        assert isinstance(captured.value, DeploymentControlError)
        assert captured.value.diagnostics[0].code == "PROMOTION_PHASE_COMPLETION_JOURNAL_FAILED"
        assert captured.value.__cause__ is failure
    else:
        assert captured.value is failure
    if isinstance(captured.value, DeploymentControlError) and write_mode != "persistent":
        assert captured.value.diagnostics[0].remediation.startswith("本计划运行对象已撤回")
        assert "执行 inverse" not in captured.value.diagnostics[0].remediation
    if failure_point != "empty_initial":
        assert run["failure_evidence"][0]["exit_code"] is None
        assert run["failure_evidence"][0]["summary"] == []
    if write_mode == "persistent" or failure_point == "empty_initial":
        assert executor.run_path.read_bytes() == durable_before_failure
    else:
        persisted = json.loads(executor.run_path.read_bytes())
        assert persisted["promotion_inflight_phase"] == original_inflight
        assert persisted["status"] == run["status"]


def test_rollback_write_ahead_journal_failure_does_not_block_inverse(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """inverse 写前标记暂时不可写时仍先恢复服务，并由后续成功写带出耐久性告警。"""

    layout = DeploymentLayout(tmp_path / "deployment")
    _create_managed_layout(layout)
    inverse_calls: list[str] = []
    phase = DeploymentPhaseSpec[PromotionExecutor](
        name="synthetic_promoted_phase",
        action=lambda _executor: None,
        rollback=lambda _executor: inverse_calls.append("restored"),
        resume_verifier=lambda *_args: None,
    )
    boundary = dataclasses.replace(phase, name="new_edge_started", predecessor=phase.name)
    monkeypatch.setattr(control_promotion, "PROMOTION_PHASES", (phase, boundary))
    monkeypatch.setattr(control_promotion, "require_index_registration", lambda *_args, **_kwargs: None)
    run: dict[str, Any] = {
        "schema": RUN_SCHEMA,
        "status": control_contracts.DeploymentRunStatus.PROMOTING.value,
        "promotion_completed_phases": [phase.name],
        "promotion_inflight_phase": None,
        "promotion_rollback_inflight_phase": None,
        "promotion_phase_evidence": {phase.name: {"synthetic": True}},
    }
    executor = _promotion_executor(
        tmp_path,
        run,
        layout=layout,
        run_path=layout.run_file("d" * control_local_io.PLAN_ID_HEX_LENGTH),
    )
    monkeypatch.setattr(executor, "_verify_inverse_resume_state", lambda: None)
    persist_calls = 0

    def fail_only_write_ahead() -> None:
        """第二次写入对应首个 inverse 的写前标记。"""

        nonlocal persist_calls
        persist_calls += 1
        if persist_calls == 2:
            raise OSError("synthetic rollback write-ahead failure")

    monkeypatch.setattr(executor, "_persist", fail_only_write_ahead)

    executor._undo_incomplete_install(
        current_phase=None,
        failure_status=control_contracts.DeploymentRunStatus.ROLLBACK_FAILED_AFTER_FAILED_PROMOTE,
    )

    assert inverse_calls == ["restored"]
    assert run["promotion_completed_phases"] == []
    assert run["promotion_rollback_inflight_phase"] is None
    assert run["status"] == control_contracts.DeploymentRunStatus.PROMOTING.value
    assert run["operational_warnings"] == ["PROMOTION_JOURNAL_DURABILITY_LOST"]


def test_rollback_stops_at_first_inverse_failure_and_can_resume(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """逆向首错必须保留有序前缀，修复后可从同一 journal 继续。"""

    layout = DeploymentLayout(tmp_path / "deployment")
    _create_managed_layout(layout)
    plan = _promotion_plan_document()
    completed = [phase.name for phase in PROMOTION_PHASES[:-3]]
    run: dict[str, Any] = {
        "schema": RUN_SCHEMA,
        "promotion_completed_phases": list(completed),
        "promotion_phase_evidence": {name: {"synthetic": True} for name in completed},
        "promotion_inflight_phase": None,
    }
    observed: list[str] = []
    failing = PROMOTION_PHASES[-6]
    synthetic_phases: list[DeploymentPhaseSpec[PromotionExecutor]] = []
    for phase in PROMOTION_PHASES:

        def inverse(
            _executor: PromotionExecutor,
            current: DeploymentPhaseSpec[PromotionExecutor] = phase,
        ) -> None:
            """记录逆序阶段并在选定阶段注入失败。"""

            observed.append(current.name)
            if current is failing:
                raise RuntimeError("synthetic inverse failure")

        synthetic_phases.append(dataclasses.replace(phase, rollback=inverse))
    frozen_phases = tuple(synthetic_phases)
    monkeypatch.setattr(control_promotion, "PROMOTION_PHASES", frozen_phases)
    monkeypatch.setattr(
        control_promotion,
        "require_index_registration",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        PromotionExecutor,
        "_verify_inverse_resume_state",
        lambda self: None,
    )
    executor = _promotion_executor(
        tmp_path,
        run,
        layout=layout,
        plan=plan,
        run_path=layout.run_file("d" * control_local_io.PLAN_ID_HEX_LENGTH),
    )

    with pytest.raises(DeploymentControlError, match="inverse"):
        executor._undo_incomplete_install(
            current_phase=None,
            failure_status=control_contracts.DeploymentRunStatus.ROLLBACK_FAILED_AFTER_FAILED_PROMOTE,
        )

    assert observed == list(reversed(completed[-3:]))
    failing_index = next(index for index, phase in enumerate(frozen_phases) if phase.name == failing.name)
    assert executor.completed == tuple(phase.name for phase in frozen_phases[: failing_index + 1])
    assert run["status"] == "rollback_failed_after_failed_promote"

    observed.clear()
    resumed_phases = tuple(
        dataclasses.replace(
            phase,
            rollback=(
                (lambda _executor: observed.append(failing.name)) if phase.name == failing.name else phase.rollback
            ),
        )
        for phase in frozen_phases
    )
    monkeypatch.setattr(control_promotion, "PROMOTION_PHASES", resumed_phases)
    executor._undo_incomplete_install(
        current_phase=None,
        failure_status=control_contracts.DeploymentRunStatus.ROLLBACK_FAILED_AFTER_FAILED_PROMOTE,
    )

    assert executor.completed == ()
    assert observed == [phase.name for phase in reversed(resumed_phases[: failing_index + 1])]
    assert str(run["status"]) == control_contracts.DeploymentRunStatus.PROMOTING.value


def test_rollback_index_check_failure_cannot_hide_inverse_first_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """索引身份检查只附加诊断，不能阻断或掩盖正式 inverse。"""

    layout = DeploymentLayout(tmp_path / "deployment")
    _create_managed_layout(layout)
    completed = [phase.name for phase in PROMOTION_PHASES[:-3]]
    run: dict[str, Any] = {
        "schema": RUN_SCHEMA,
        "status": control_contracts.DeploymentRunStatus.PROMOTING.value,
        "promotion_completed_phases": list(completed),
        "promotion_phase_evidence": {name: {"synthetic": True} for name in completed},
        "promotion_inflight_phase": None,
    }
    first_inverse = PROMOTION_PHASES[-4]
    observed: list[str] = []
    synthetic_phase_items: list[DeploymentPhaseSpec[PromotionExecutor]] = []
    for phase in PROMOTION_PHASES:

        def inverse(
            _executor: PromotionExecutor,
            current: DeploymentPhaseSpec[PromotionExecutor] = phase,
        ) -> None:
            """记录合成 inverse，并在唯一首项注入失败。"""

            observed.append(current.name)
            if current is first_inverse:
                raise DeploymentControlError(
                    control_contracts.Diagnostic(
                        "SYNTHETIC_INVERSE_FAILURE",
                        first_inverse.name,
                        "合成 inverse 失败",
                        "修复合成条件",
                    )
                )

        synthetic_phase_items.append(
            dataclasses.replace(
                phase,
                rollback=inverse,
                resume_verifier=lambda *_args: None,
            )
        )
    synthetic_phases = tuple(synthetic_phase_items)
    monkeypatch.setattr(control_promotion, "PROMOTION_PHASES", synthetic_phases)

    def fail_index_registration(
        *_args: object,
        **_kwargs: object,
    ) -> None:
        """模拟 inverse 首错落盘后索引身份不可验证。"""

        raise DeploymentControlError(
            control_contracts.Diagnostic(
                "SYNTHETIC_INDEX_FAILURE",
                "deployment index",
                "合成索引失败",
                "修复合成条件",
            )
        )

    monkeypatch.setattr(
        control_promotion,
        "require_index_registration",
        fail_index_registration,
    )
    executor = _promotion_executor(
        tmp_path,
        run,
        layout=layout,
        run_path=layout.run_file("f" * control_local_io.PLAN_ID_HEX_LENGTH),
    )

    with pytest.raises(DeploymentControlError) as captured:
        executor._undo_incomplete_install(
            current_phase=None,
            failure_status=control_contracts.DeploymentRunStatus.ROLLBACK_FAILED_AFTER_FAILED_PROMOTE,
        )

    assert observed == [first_inverse.name]
    assert [diagnostic.code for diagnostic in captured.value.diagnostics] == [
        "PROMOTION_ROLLBACK_FAILED",
        "SYNTHETIC_INVERSE_FAILURE",
        "SYNTHETIC_INDEX_FAILURE",
    ]
    assert run["promotion_rollback_inflight_phase"] == first_inverse.name
    assert run["status"] == control_contracts.DeploymentRunStatus.ROLLBACK_FAILED_AFTER_FAILED_PROMOTE.value


@pytest.mark.parametrize("case", ["wrong_filename", "nested_state", "legacy_schema"])
def test_plugin_configuration_profile_requires_independent_directory(tmp_path: Path, case: str) -> None:
    """插件配置只能使用独立根控目录，避免把运行用户写卷作为期望状态来源。"""
    values = _profile_values(tmp_path)
    if case == "wrong_filename":
        values["PLUGIN_CONFIGURATION_HOST_FILE"] = str(tmp_path / "config.json")
    elif case == "nested_state":
        values["PLUGIN_CONFIGURATION_HOST_FILE"] = str(Path(values["AI_INSTANCE_ROOT"]) / "plugins.json")
    else:
        values["DEPLOYMENT_PROFILE_SCHEMA"] = "lyraflockDeploymentProfile/v3"
    path = tmp_path / "profile.env"
    _write_env(path, values)
    with pytest.raises(DeploymentControlError):
        load_profile(path, profile_contract(_ROOT))
