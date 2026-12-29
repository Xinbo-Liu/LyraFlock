"""核对活动代节点、冻结配置与注册引擎的一致性，再绑定执行器。"""

from pathlib import Path

from agent_contracts.deployment.docker_engine import DockerEngine
from agent_contracts.deployment.instance_spec import decode_configuration_object
from deploy.control_plane.configuration_activation import active_node
from deploy.control_plane.configuration_plan import compile_configuration
from deploy.control_plane.configuration_transaction import frozen_sources
from deploy.control_plane.contracts import CommandRunner
from deploy.instance_engine import EngineRunner, bind_engine
from deploy.node_services import read_node_plan
from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1


def active_engine(root: Path) -> DockerEngine:
    """独立 API 引用同一实例活动代，拒绝未登记的节点或不匹配的分片。"""
    if not root.is_absolute() or root.resolve(strict=True) != root:
        raise ValueError("docker_engine_instance_root_invalid")
    path, generation = active_node(root)
    raw = read_trusted_root_regular_v1(path, mode=0o600, maximum_bytes=128 * 1024)
    package = read_node_plan(decode_configuration_object(raw.decode()))
    node = package["node"]
    if package["configuration_digest"] != generation or node["instance"] != root.name or node["scope"] != "application":
        raise ValueError("docker_engine_instance_identity_mismatch")
    plan = compile_configuration(frozen_sources(root, generation))
    expected = plan["nodes"][node["node"]]["node"]
    if plan["configuration_digest"] != generation or expected.get("docker_engine") != node.get("docker_engine"):
        raise ValueError("docker_engine_frozen_source_mismatch")
    return DockerEngine.parse(node.get("docker_engine"))


def bind_active_engine(root: Path, registration: object, runner: CommandRunner) -> EngineRunner:
    """发布只接管与同一实例活动代相符的引擎。"""
    active = active_engine(root)
    if active != DockerEngine.parse(registration):
        raise ValueError("docker_engine_registration_changed")
    return bind_engine(runner, active.document())
