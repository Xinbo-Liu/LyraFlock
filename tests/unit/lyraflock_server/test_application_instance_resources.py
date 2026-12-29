"""实例配置必须足以推导所有宿主入口，缺失或混用均拒绝。"""

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from agent_contracts.deployment.runtime_layout import WORKBENCH_OPERATION_HELPER_PATH
from app.composition.workbench.installation import WorkbenchInstallation
from tests.unit.lyraflock_server.installation_support import installation_configuration, installation_for

pytestmark = pytest.mark.security


@pytest.mark.parametrize("field", (
    "application_instance_resources", "application_postgres_secrets", "storage_generation",
    "knowledge_instance_resources",
))
def test_candidate_has_no_global_resource_fallback(tmp_path: Path, field: str) -> None:
    configuration = installation_configuration(tmp_path)
    del configuration[field]
    with pytest.raises(ValueError):
        WorkbenchInstallation.model_validate(configuration)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("defect", ("data", "port", "secret", "shared_secret", "account", "overlap"))
def test_candidate_rejects_cross_instance_resources(tmp_path: Path, defect: str) -> None:
    configuration = installation_configuration(tmp_path)
    resources = configuration["application_instance_resources"]
    secrets = configuration["application_postgres_secrets"]
    if defect == "data":
        configuration["data_root"] = tmp_path / "another-data"
    elif defect == "port":
        configuration["listen_port"] += 1
    elif defect == "secret":
        secrets["wb_identity"] = str(tmp_path / "another-instance" / "secret.json")
    elif defect == "shared_secret":
        secrets["identity_reader"] = secrets["wb_identity"]
    elif defect == "account":
        resources["gateway_uid"] = resources["backend_uid"]
    else:
        resources["runtime_root"] = resources["config_root"] + "/runtime"
    with pytest.raises(ValueError):
        WorkbenchInstallation.model_validate(configuration)


def test_distinct_candidate_scopes_produce_disjoint_host_resources(tmp_path: Path) -> None:
    original = installation_configuration(tmp_path)
    changed = installation_configuration(tmp_path / "other")
    changed_resources = changed["application_instance_resources"]
    changed_resources["instance_id"] = "second-workbench"
    for key in ("config_root", "runtime_root", "data_root", "postgres_data_root", "governance_root"):
        changed_resources[key] = changed_resources[key].replace("test-workbench", "second-workbench")
    changed["data_root"] = changed_resources["data_root"]
    changed["formal_environment_file"] = Path(changed_resources["config_root"]) / "formal.env"
    for name, path in changed["application_postgres_secrets"].items():
        if name != "database_id":
            changed["application_postgres_secrets"][name] = path.replace("test-workbench", "second-workbench")
    first, second = (WorkbenchInstallation.model_validate(value) for value in (original, changed))
    left, right = first.application_instance_resources, second.application_instance_resources
    assert set(left.services).isdisjoint(right.services)
    assert set(left.database_units).isdisjoint(right.database_units)
    assert first.installation_path != second.installation_path
    assert {left.capacity_binding, left.capacity_helper, left.capacity_service, left.capacity_timer}.isdisjoint(
        {right.capacity_binding, right.capacity_helper, right.capacity_service, right.capacity_timer}
    )
    assert left.journal_namespace != right.journal_namespace
    assert left.evaluation_unit_prefix != right.evaluation_unit_prefix
    assert left.tls_runtime_directory != right.tls_runtime_directory
    assert {command.executable for command in left.sudo_commands}.isdisjoint(
        command.executable for command in right.sudo_commands
    )
    assert left.host_path(WORKBENCH_OPERATION_HELPER_PATH).as_posix() in left.render_sudo_rules()
    assert right.host_path(WORKBENCH_OPERATION_HELPER_PATH).as_posix() not in left.render_sudo_rules()


def test_unknown_logical_path_does_not_reach_global_host(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="path_role_invalid"):
        installation_for(tmp_path).application_instance_resources.host_path(Path("/etc/shadow"))


def test_application_binding_projection_converts_protocol_path_before_host_mapping(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """工作台安装读取与写入位置都只向宿主路径投影器提交 pathlib.Path。"""
    from deploy.workbench_host import native_installation

    installation = installation_for(tmp_path)
    projected = tmp_path / "projected-application-binding.json"
    observed: list[Path] = []

    class _Paths:
        service_endpoints = installation.knowledge_service_endpoints

        def host_path(self, path: Path) -> Path:
            assert isinstance(path, Path)
            observed.append(path)
            return projected

    @contextmanager
    def bind_paths(**_arguments: object) -> Iterator[_Paths]:
        yield _Paths()

    monkeypatch.setattr(native_installation, "bind_isolated_deployment_paths_v1", bind_paths)

    native_installation.require_new_binding(installation)
    assert native_installation.native_binding_path(installation) == projected
    assert observed == [
        Path("/etc/lyraflock-kb/application-binding.json"),
        Path("/etc/lyraflock-kb/application-binding.json"),
    ]


def test_publication_uses_the_application_deletion_ledger(tmp_path: Path) -> None:
    """原生发布和在线删除必须投影到同一账本，不能另建 root 空账本。"""
    from app.infrastructure.storage.recovery import instance_tombstone_ledger_path

    installation = installation_for(tmp_path)
    assert installation.application_instance_resources.deleted_conversations_ledger == instance_tombstone_ledger_path(
        installation.data_root,
    )


def test_no_knowledge_binding_is_explicit_and_must_be_complete(tmp_path: Path) -> None:
    """登记为未启用时没有知识路径或服务。缺件、旧开关及无资料评测均不能静默降级。"""
    full = installation_configuration(tmp_path)
    basic = {**full, "knowledge_instance_resources": None, "knowledge_root": None, "knowledge_run_ref": None}
    instance = WorkbenchInstallation.model_validate(basic)
    assert instance.knowledge_service_endpoints is None
    assert WorkbenchInstallation.model_validate_json(instance.model_dump_json()) == instance
    with pytest.raises(ValueError, match="knowledge_not_configured"):
        _ = instance.knowledge_run_root
    for name in ("knowledge_instance_resources", "knowledge_root", "knowledge_run_ref"):
        with pytest.raises(ValueError, match="workbench_knowledge_binding_incomplete"):
            WorkbenchInstallation.model_validate({**full, name: None})
        with pytest.raises(ValueError, match="workbench_knowledge_binding_incomplete"):
            WorkbenchInstallation.model_validate({**basic, name: full[name]})
    with pytest.raises(ValueError, match="workbench_knowledge_binding_incomplete"):
        WorkbenchInstallation.model_validate({**basic, "evaluation_required": True})
    with pytest.raises(ValueError, match="extra_forbidden"):
        WorkbenchInstallation.model_validate({**full, "knowledge_enabled": False})
