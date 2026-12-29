"""实例角色必须归属唯一节点，实例卸载始终保留共享服务。"""

import json
from argparse import Namespace
from collections.abc import Sequence
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Literal
from unittest.mock import Mock

import pytest

from agent_contracts.deployment.instance_spec import ConfigurationObject
from deploy.cli_handlers import _handle_node_services
from deploy.control_plane.contracts import DeploymentControlError
from deploy.node_services import _provider_status, manage_node_services


@pytest.mark.parametrize("application", (True, False))
def test_node_capabilities_must_be_owned_and_unique(application: bool) -> None:
    """同机与独立推理节点均核验实际角色的唯一归属。"""
    from agent_contracts.deployment.instance_spec import NODE_PLAN_SCHEMA, digest
    from deploy.node_services import read_node_plan

    machine = "a" * 32
    node: ConfigurationObject = {
        "scope": "application" if application else "inference", "machine_id": machine, "node": "local",
        "instance": "example", "run_ref": "018f37ad-15e3-7725-9b9c-f652f3cdd2eb",
        "providers": {"generation": {"kind": "external", "container": "chat", "image": "sha256:" + "d" * 64}},
        "capabilities": {"generation": "generation"}, "runtime_files": {}, "projects": [],
    }

    def validated() -> ConfigurationObject:
        return read_node_plan({"schema": NODE_PLAN_SCHEMA, "node": node, "node_digest": digest(node),
                               "configuration_digest": "sha256:" + "b" * 64}, machine)

    assert validated()["node"] == node
    node["projects"] = [{"file": "/srv/example/compose.json", "sha256": "sha256:" + "c" * 64,
                         "services": {"web": ["generation"]}}]
    with pytest.raises(ValueError, match="node_capability_ownership_invalid"):
        validated()
    node["projects"] = []
    node["capabilities"]["generation"] = "source-reader"
    with pytest.raises(ValueError, match="node_capability_ownership_invalid"):
        validated()


def test_missing_shared_service_is_reported_without_a_mutation() -> None:
    ref = {"kind": "external", "container": "existing-model", "image": "sha256:" + "b" * 64}
    calls = []

    def run(arguments: Sequence[str]) -> SimpleNamespace:
        calls.append(arguments)
        return SimpleNamespace(stdout="")

    assert _provider_status(Mock(run=run), ref)["health"] == "absent"
    assert len(calls) == 1 and calls[0][:2] == ("docker", "ps")


@pytest.mark.parametrize("state", ["healthy", "none", "paused", "restarting", "unhealthy", "starting", "unknown"])
def test_shared_service_readiness_checks_actual_process_state(state: str) -> None:
    """Running 在暂停和重启期间也可能为真，不能单独证明共享服务可用。"""
    cid, image = "c" * 64, "sha256:" + "b" * 64
    actual = {"Id": cid, "Image": image, "State": {
        "Running": True, "Paused": state == "paused", "Restarting": state == "restarting",
        "Health": {"Status": "healthy" if state in {"paused", "restarting"} else state},
    }}
    runner = Mock()
    runner.run.side_effect = [SimpleNamespace(stdout=cid), SimpleNamespace(stdout=json.dumps([actual]))]
    result = _provider_status(runner, {"kind": "external", "container": "existing-model", "image": image})
    assert result["running"] is True
    assert result["aligned"] is (state in {"healthy", "none"})


@pytest.mark.parametrize("action", ["apply", "remove"])
def test_mutating_node_command_requires_the_bound_instance_lock(tmp_path: Path, action: str) -> None:
    args = Namespace(command_spec=SimpleNamespace(name="node-" + action), instance_root=tmp_path)
    with pytest.raises(DeploymentControlError) as error:
        _handle_node_services(args, Mock())
    assert error.value.diagnostics[0].code == "NODE_DEPLOYMENT_LOCK_INVALID"


@pytest.mark.parametrize("action", ("apply", "remove"))
def test_model_projection_recovery_cannot_relax_a_mutating_node_action(
    tmp_path: Path, action: Literal["apply", "remove"],
) -> None:
    with pytest.raises(ValueError, match="node_action_invalid"):
        manage_node_services(tmp_path / "absent.json", action, runner=Mock(), recovering_model_projections=True)


def test_model_projection_recovery_still_checks_other_container_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """恢复读取只豁免已登记的目录目标；容器中其他挂载摘要仍必须一致。"""
    from deploy import node_services as nodes

    catalog, configuration = "/run/plugin-config/model-catalog.json", "/run/lyraflock/workbench.json"
    sha, cid = "sha256:" + "a" * 64, "b" * 64
    from agent_contracts.deployment.docker_engine import DockerEngine
    from scripts.operations.edge_security import engine_control
    engine = DockerEngine("unix:///run/recovery/docker.sock", "recovery.service", "recovery")
    monkeypatch.setattr(engine_control, "verify_engine", lambda *_: None)
    package: ConfigurationObject = {"configuration_digest": sha, "node_digest": sha, "node": {
        "instance": "site", "run_ref": "run", "node": "local", "providers": {}, "docker_engine": engine.document(),
        "runtime_files": {catalog: sha, configuration: sha},
        "projects": [{"file": "/compose.json", "services": {"web": ["workbench"]}}],
    }}
    monkeypatch.setattr(nodes, "read_trusted_root_regular_v1", lambda *a, **k: b"{}")
    monkeypatch.setattr(nodes, "read_node_plan", lambda *_: package)
    registration = {"services": {"operations": {"x-lyraflock-workbench-maintenance": 1}}}
    monkeypatch.setattr(nodes, "_project", lambda *a, **k: ("site", {"web": sha}, tmp_path, registration))
    publication = Mock()
    publication.reconcile.return_value = True
    monkeypatch.setattr("deploy.workbench_erasure.workbench_publication", lambda *a, **k: nullcontext(publication))
    monkeypatch.setattr(nodes, "inspect_compose_service", lambda *a, **k: {
        "Id": cid, "Image": sha, "State": {"Running": True, "Paused": False, "Restarting": False,
                                            "Health": {"Status": "healthy"}},
    })
    monkeypatch.setattr("deploy.node_transport.NodeTransport", Mock(return_value=Mock(enabled=False)))
    runner = Mock()
    runner.run.return_value.stdout = "a" * 64 + "  " + configuration + "\n"
    lock = Mock(side_effect=lambda *args, **kwargs: nullcontext())
    monkeypatch.setattr(nodes, "locked_directory", lock)
    manifest = tmp_path / "node.json"
    assert manage_node_services(manifest, "status", runner=runner, recovering_model_projections=True)["exit_code"] == 0
    lock.assert_called_once_with(tmp_path, shared=True)
    expected = ("docker", "--host", engine.endpoint, "exec", cid, "sha256sum", configuration)
    assert runner.run.call_args.args[0] == expected
    publication.reconcile.assert_called_once()
    assert manage_node_services(manifest, "status", runner=runner)["exit_code"] == 1
    runner.run.return_value.stdout = "c" * 64 + "  " + configuration + "\n"
    assert manage_node_services(manifest, "status", runner=runner, recovering_model_projections=True)["exit_code"] == 1
    publication.reconcile.assert_called_once()
    del package["node"]["runtime_files"][catalog]
    with pytest.raises(ValueError, match="node_model_projection_not_registered"):
        manage_node_services(manifest, "status", runner=runner, recovering_model_projections=True)


@pytest.mark.parametrize("action", ["prepare", "remove"])
def test_unregistered_retirement_preserves_absent_directory_and_late_registration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str,
) -> None:
    """无管理目录时不创建宿主材料；读取缺席后出现的登记不属于当前对象的删除范围。"""
    from deploy import node_transport

    runner = Mock()
    directory = tmp_path / "unmanaged-units"
    monkeypatch.setattr(node_transport, "SYSTEMD_UNIT_ROOT_PATH", directory)
    transport = node_transport.NodeTransport("unmanaged", [], runner)
    retire = transport.prepare if action == "prepare" else transport.remove
    retire()
    assert not directory.exists()
    runner.run.assert_not_called()
    directory.mkdir()
    transport.record.write_bytes(b"later registration")
    retire()
    assert transport.record.read_bytes() == b"later registration"
    assert set(directory.iterdir()) == {transport.record}
    runner.run.assert_not_called()
