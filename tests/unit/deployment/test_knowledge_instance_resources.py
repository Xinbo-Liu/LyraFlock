"""实例登记同时隔离执行、网络和权限；查询保留逻辑角色并绑定实际资源。"""

import subprocess
from dataclasses import replace
from pathlib import Path, PurePosixPath

import pytest

from agent_contracts.deployment.knowledge_instance import KnowledgeInstanceResourcesV1
from agent_contracts.deployment.knowledge_query import validate_knowledge_query_binding
from agent_contracts.deployment.managed_sudo import render_managed_sudo_rules_v1
from agent_contracts.deployment.runtime_layout import (
    KNOWLEDGE_BINDING_RECORD_ROOT_PATH,
    KNOWLEDGE_CANONICAL_ROOT_PATH,
    KNOWLEDGE_GENERATION_INPUT_PATHS_V1,
    KNOWLEDGE_KBCTL_LAUNCH_PATH,
    KNOWLEDGE_RUNTIME_SERVICE_UNIT_V1,
    KNOWLEDGE_STATIC_SECRET_ROOT_PATH,
)
from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointsV1
from scripts.common import install_candidate
from scripts.common.candidate_wheel import CandidateWheelError
from tests.unit.deployment._instance_test_support import WORKBENCH_RESOURCES
from tests.unit.deployment.artifacts._candidate_wheel_test_support import candidate_context, project_wheel_bytes
from tests.unit.deployment.support import synthetic_knowledge_query_binding


def test_publishing_generation_preserves_previous_query_inputs_and_shared_data(
    tmp_path: Path,
) -> None:
    """模拟旧后端仍持有文件时发布新代；旧文件、记录目录和业务数据都不能被覆盖。"""
    old = WORKBENCH_RESOURCES
    new = replace(old, runtime_root=old.runtime_root.parent / ("b" * 40), schema_version=3)
    run = tmp_path / "runs" / "019f0000-0000-7000-8000-000000000001"
    for logical in KNOWLEDGE_GENERATION_INPUT_PATHS_V1:
        if logical == KNOWLEDGE_BINDING_RECORD_ROOT_PATH:
            logical /= "query-deployment-identity.json"
        before = Path(old.isolated_host_path(logical, run))
        after = Path(new.isolated_host_path(logical, run))
        assert before != after
        before.parent.mkdir(parents=True, exist_ok=True)
        before.write_bytes(b"previous-query-generation")
        identity = before.stat().st_ino
        with before.open("rb") as held:
            after.parent.mkdir(parents=True, exist_ok=True)
            after.write_bytes(b"next-query-generation")
            assert held.read() == before.read_bytes() == b"previous-query-generation"
            assert before.stat().st_ino == identity
    for logical in (KNOWLEDGE_CANONICAL_ROOT_PATH / "space", KNOWLEDGE_STATIC_SECRET_ROOT_PATH / "reader"):
        assert old.isolated_host_path(logical, run) == new.isolated_host_path(logical, run)
    assert old.to_json_object()["schema_version"] == 3
    assert KnowledgeInstanceResourcesV1.from_object(new.to_json_object()) == new


@pytest.mark.parametrize("old_version", [1, 2])
def test_current_installer_rejects_legacy_resource_records(old_version: int) -> None:
    """资源记录只接受完整 schema 3 声明。"""
    document = {**WORKBENCH_RESOURCES.to_json_object(), "schema_version": old_version}
    with pytest.raises(ValueError, match="record_invalid"):
        KnowledgeInstanceResourcesV1.from_object(document)


def test_instances_have_disjoint_runtime_networks_and_operator_permissions() -> None:
    """同一提交的两个实例仍使用不同宿主入口、网络、单元和 sudo 操作者组。"""
    workbench = WORKBENCH_RESOURCES
    production = KnowledgeInstanceResourcesV1.create(
        instance_id="production", endpoint_profile="production", source_commit="a" * 40, operator_gid=10102,
    )
    assert set((workbench.data_network, workbench.embedding_network, workbench.application_network)).isdisjoint(
        (production.data_network, production.embedding_network, production.application_network),
    )
    assert workbench.host_path(KNOWLEDGE_KBCTL_LAUNCH_PATH) != production.host_path(KNOWLEDGE_KBCTL_LAUNCH_PATH)
    assert workbench.unit(KNOWLEDGE_RUNTIME_SERVICE_UNIT_V1) != production.unit(KNOWLEDGE_RUNTIME_SERVICE_UNIT_V1)
    assert workbench.operator_group != production.operator_group and workbench.operator_gid != production.operator_gid
    assert not production.managed_unit_prefix.startswith(production.persistent_unit_prefix)
    assert not production.persistent_unit_prefix.startswith(production.managed_unit_prefix)
    production_rules = render_managed_sudo_rules_v1(
        "knowledge_operator", denied_arguments=("internal", "qdrant-control"), instance_resources=production,
    )
    assert str(production.host_path(KNOWLEDGE_KBCTL_LAUNCH_PATH)) in production_rules
    assert workbench.operator_group not in production_rules
    with pytest.raises(ValueError, match="unit_owner_invalid"):
        production.logical_unit(workbench.unit(KNOWLEDGE_RUNTIME_SERVICE_UNIT_V1))
    assert production.logical_unit(
        production.unit(KNOWLEDGE_RUNTIME_SERVICE_UNIT_V1),
    ) == KNOWLEDGE_RUNTIME_SERVICE_UNIT_V1


def test_physical_networks_survive_endpoint_and_query_binding_roundtrip() -> None:
    """改变物理名称不能改变闭集地址；角色到实际网络的绑定不可被单独替换。"""
    resources = KnowledgeInstanceResourcesV1.create(
        instance_id="production", endpoint_profile="production", source_commit="a" * 40, operator_gid=10102,
    )
    endpoints = KnowledgeServiceEndpointsV1.from_instance(resources)
    assert KnowledgeServiceEndpointsV1.from_json_object(endpoints.to_json_object()) == endpoints
    binding = synthetic_knowledge_query_binding(resources)
    assert validate_knowledge_query_binding(binding) == binding
    binding["networks"]["knowledge_data"]["name"] = "knowledge_data"
    with pytest.raises(ValueError):
        validate_knowledge_query_binding(binding)


def test_resource_record_rejects_aliases_and_unowned_runtime_paths() -> None:
    """安装记录不接受网络别名重合、越界宿主入口或未知版本。"""
    resources = KnowledgeInstanceResourcesV1.create(
        instance_id="production", endpoint_profile="production", source_commit="b" * 40, operator_gid=10102,
    )
    assert KnowledgeInstanceResourcesV1.from_object(resources.to_json_object()) == resources
    with pytest.raises(ValueError, match="network_names_invalid"):
        replace(resources, embedding_network=resources.data_network)
    with pytest.raises(ValueError, match="unit_prefix_invalid"):
        replace(resources, managed_unit_prefix=resources.persistent_unit_prefix + "task-")
    with pytest.raises(ValueError, match="runtime_root_invalid"):
        replace(resources, runtime_root=PurePosixPath("/opt/lyraflock-kb/instances/workbench") / ("b" * 40))
    with pytest.raises(ValueError, match="record_invalid"):
        KnowledgeInstanceResourcesV1.from_object({**resources.to_json_object(), "schema_version": 4})


def test_instance_runtime_mapping_rejects_parent_traversal_before_substitution() -> None:
    """执行制品映射不能在路径合法性检查前提前返回，导航段不得逃出实例代次。"""
    from knowledge_base.adapters.execution.deployment_paths import DeploymentPathsV1

    path = PurePosixPath("/opt/lyraflock-kb/python/../../other-instance")
    with pytest.raises(ValueError, match="host_path_invalid"):
        WORKBENCH_RESOURCES.host_path(path)
    with pytest.raises(ValueError, match="规范绝对路径"):
        DeploymentPathsV1(instance_resources=WORKBENCH_RESOURCES).host_path(Path(path))


def test_native_absolute_paths_keep_their_identity(tmp_path: Path) -> None:
    """Windows 验证使用真实本机临时路径；未匹配逻辑前缀时无需映射。"""
    from knowledge_base.adapters.execution.deployment_paths import DeploymentPathsV1

    path = tmp_path / "task-input"
    assert DeploymentPathsV1(instance_resources=WORKBENCH_RESOURCES).host_path(path) == path
    with pytest.raises(ValueError, match="规范绝对路径"):
        DeploymentPathsV1(instance_resources=WORKBENCH_RESOURCES).host_path(path / ".." / "outside")


@pytest.mark.parametrize("role", ["knowledge", "workbench"])
def test_bootstrap_reads_instance_contract_from_selected_wheel(tmp_path: Path, role: str) -> None:
    """真实隔离解释器消费候选 wheel 的合同；缺少登记不能退回宿主全局路径。"""
    wheel = candidate_context(tmp_path / "candidate", wheel_content=project_wheel_bytes())
    record = WORKBENCH_RESOURCES.to_json_object()
    key = "instance_resources" if role == "knowledge" else "knowledge_instance_resources"
    document = {key: record}
    expected = dict(record)
    if role == "workbench":
        application = {
            "schema_version": 1, "instance_id": "workbench-test",
            **{name: str(tmp_path / "workbench-test" / name) for name in (
                "config_root", "runtime_root", "data_root", "postgres_data_root", "governance_root",
            )},
            "postgres_data_device": 0, "postgres_data_inode": 1,
            "backend_uid": 11001, "backend_gid": 11001, "gateway_uid": 11002, "gateway_gid": 11002,
            "listen_port": 8090, "https_listen_port": 18501,
            "database_admin_port": 15432,
        }
        document["application_instance_resources"] = application
        expected["application"] = application
    assert install_candidate._instance_resources(wheel, document, role=role) == expected
    with pytest.raises(subprocess.CalledProcessError):
        install_candidate._instance_resources(wheel, {}, role=role)


@pytest.mark.parametrize("case", [
    "empty", "target", "container", "error", "data", "python", "registered", "sampler", "knowledge_python",
])
def test_installation_checks_actual_owner_before_stopping_any_instance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    """空目录可首装，已有容器、单元、数据或不可核状态均在任何写操作前拒绝。"""
    resources = KnowledgeInstanceResourcesV1.create(
        instance_id="production", endpoint_profile="production", source_commit="b" * 40, operator_gid=10102,
    )
    run_ref = "019f0000-0000-7000-8000-000000000001"
    root = tmp_path / "knowledge"
    root.mkdir()
    configuration = {"knowledge_root": str(root), "knowledge_run_ref": run_ref}
    data = resources.to_json_object()
    config = tmp_path / "config"
    runtime = tmp_path / "runtime"
    data["application"] = {"config_root": str(config), "runtime_root": str(runtime), "instance_id": "workbench"}
    data["runtime_root"] = str(tmp_path / "knowledge-runtime")
    if case == "knowledge_python":
        (tmp_path / "knowledge-runtime/python").mkdir(parents=True)
    if case == "data":
        (root / "sentinel").write_bytes(b"keep")
    if case == "registered":
        config.mkdir()
        (config / "installation.json").write_bytes(b"keep")
    if case == "python":
        (runtime / "python").mkdir(parents=True)
        (runtime / "python/python").write_bytes(b"keep")
    unit_root = tmp_path / "units"
    unit_root.mkdir()
    if case == "target":
        (unit_root / resources.target_unit).write_text("[Unit]", encoding="ascii")
    if case == "sampler":
        (unit_root / "lyraflock-workbench-postgres-capacity.timer").write_text("keep", encoding="ascii")
    monkeypatch.setattr(install_candidate, "_application_services", lambda _: ())
    monkeypatch.setattr(install_candidate, "_layout_value", lambda _wheel, name: {
        "HOST_DOCKER_EXECUTABLE_PATH": "/usr/bin/docker", "SYSTEMD_UNIT_ROOT_PATH": str(unit_root),
        "ISOLATED_KNOWLEDGE_RUN_LABEL": "test.run",
    }[name])
    monkeypatch.setattr(install_candidate, "_require_root_input", lambda _path: None)
    commands = []

    def inspect(arguments: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        commands.append(arguments)
        assert arguments[1:3] == ["container", "inspect"]
        if case == "container":
            return subprocess.CompletedProcess(arguments, 0, b"[]", b"")
        message = "daemon unavailable" if case == "error" else f"Error: No such container: {arguments[-1]}"
        return subprocess.CompletedProcess(arguments, 1, b"", message.encode())

    monkeypatch.setattr(install_candidate, "_run_installation_command", inspect)
    wheel = candidate_context(tmp_path / "candidate")
    if case == "empty":
        install_candidate._require_instance_owner(wheel, configuration, role="workbench", resources=data)
        assert len(commands) == 3
        return
    error = {
        "sampler": "candidate_fresh_workbench_required",
        "knowledge_python": "candidate_fresh_knowledge_required",
        "data": "candidate_fresh_knowledge_required",
        "registered": "candidate_fresh_workbench_required",
        "python": "candidate_fresh_workbench_required",
        "target": "candidate_instance_owner_mismatch",
        "container": "candidate_instance_owner_mismatch",
        "error": "candidate_instance_owner_unavailable",
    }[case]
    with pytest.raises(CandidateWheelError, match=error):
        install_candidate._require_instance_owner(wheel, configuration, role="workbench", resources=data)
    assert len(commands) == int(case in {"container", "error"})
    for path in (root / "sentinel", config / "installation.json", runtime / "python/python"):
        if path.exists():
            assert path.read_bytes() == b"keep"
