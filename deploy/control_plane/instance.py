"""冻结实例身份、宿主策略与正式拓扑投影；不改写源码模板或从安装结果回填期望值。"""

from __future__ import annotations

import copy
import ipaddress
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from agent_contracts.deployment.configuration import (
    DEPLOYMENT_PROFILE_SCHEMA,
    deployment_input_specs_by_role,
    parse_deployment_command_name,
    parse_deployment_network_cidr,
)
from agent_contracts.deployment.instance import DEPLOYMENT_INSTANCE_BINDING_SCHEMA, DeploymentInstanceIdentity
from agent_contracts.deployment.layout import DeploymentLayout, DeploymentReleaseLayout
from agent_contracts.runtime_topology import RuntimeTopologyContract, parse_runtime_topology_document
from deploy.control_plane.contracts import DeploymentControlError
from deploy.control_plane.diagnostics import (
    control_error,
)
from deploy.control_plane.local_io import (
    load_json_file,
    parse_env_file,
    path_entry_exists,
    read_entire_stable_file,
)
from deploy.json_contract import canonical_json_bytes
from scripts.operations.edge_security.runtime import (
    EdgeRuntimePolicyDocument,
    EdgeSecurityError,
    parse_edge_runtime_policy_document,
)


def project_instance(
    profile: Mapping[str, str], policy: EdgeRuntimePolicyDocument, topology_source: Mapping[str, Any]
) -> tuple[dict[str, Any], EdgeRuntimePolicyDocument, RuntimeTopologyContract]:
    """由类型化输入一次生成实例材料；角色、端口和地址偏移继承拓扑模板。"""

    roles = deployment_input_specs_by_role()
    identity = DeploymentInstanceIdentity(Path(profile[roles["deployment_root"].name]))
    layout = DeploymentLayout(identity.root)
    command_name = parse_deployment_command_name(profile[roles["command_name"].name])
    network_cidr = parse_deployment_network_cidr(profile[roles["network_cidr"].name])
    target_subnet = ipaddress.IPv4Network(network_cidr)
    topology = copy.deepcopy(dict(topology_source))
    template_subnet = ipaddress.IPv4Network(topology["network"]["subnet"])
    for service in topology["services"].values():
        offset = int(ipaddress.IPv4Address(service["ipv4_address"])) - int(template_subnet.network_address)
        service["ipv4_address"] = str(target_subnet.network_address + offset)
    topology["network"]["subnet"] = network_cidr
    parsed = parse_runtime_topology_document(json.dumps(topology))
    projection = parsed.projection
    contract = RuntimeTopologyContract(
        backend=projection.backend,
        gateway=projection.gateway,
        compose_network_name=projection.compose_network_name,
        network_driver=projection.network_driver,
        network_subnet=projection.network_subnet,
        backend_ipv4_address=projection.backend_ipv4_address,
        gateway_ipv4_address=projection.gateway_ipv4_address,
        candidate_network=parsed.candidate_network,
    )
    runtime = copy.deepcopy(dict(policy.source))
    acl, systemd, compose = (runtime.get(section) for section in ("acl", "systemd", "compose"))
    if not isinstance(acl, dict) or not isinstance(systemd, dict) or not isinstance(compose, dict):
        raise ValueError("运行策略缺少类型化实例投影节")
    acl["managed_chain"] = identity.acl_chain
    systemd.update(
        {
            "acl_unit": identity.acl_unit,
            "gateway_unit": identity.gateway_unit,
            "runtime_executable": layout.runtime_executable.as_posix(),
            "operator_executable": f"/usr/local/bin/{command_name}",
            "policy_path": layout.installed_runtime_policy.as_posix(),
            "release_pointer_path": layout.active_release_pointer.as_posix(),
        }
    )
    relative_layout = DeploymentReleaseLayout(Path("/"))
    compose["topology_file"] = relative_layout.instance_runtime_topology.relative_to("/").as_posix()
    projected_policy = parse_edge_runtime_policy_document(runtime)
    binding = {
        "schema": DEPLOYMENT_INSTANCE_BINDING_SCHEMA,
        "instance_id": identity.instance_id,
        "deployment_root": identity.root.as_posix(),
        "command_name": command_name,
        "network_cidr": network_cidr,
        "runtime_policy": runtime,
        "runtime_topology": topology,
    }
    return binding, projected_policy, contract


def instance_materials(binding: Mapping[str, Any], layout: DeploymentReleaseLayout) -> Mapping[Path, bytes]:
    """核验实例绑定并生成绑定、策略和拓扑文件字节，不读取安装实况或修改模板。"""

    identity = DeploymentInstanceIdentity(Path(str(binding["deployment_root"])))
    if (
        set(binding)
        != {
            "schema",
            "instance_id",
            "deployment_root",
            "command_name",
            "network_cidr",
            "runtime_policy",
            "runtime_topology",
        }
        or binding.get("deployment_root") != identity.root.as_posix()
        or binding.get("schema") != DEPLOYMENT_INSTANCE_BINDING_SCHEMA
        or binding.get("instance_id") != identity.instance_id
    ):
        raise ValueError("冻结实例身份与部署根不一致")
    command_name = parse_deployment_command_name(str(binding["command_name"]))
    subnet = parse_deployment_network_cidr(str(binding["network_cidr"]))
    policy = parse_edge_runtime_policy_document(binding["runtime_policy"]).policy
    topology = parse_runtime_topology_document(json.dumps(binding["runtime_topology"]))
    deployment = DeploymentLayout(identity.root)
    if (
        policy.acl.managed_chain != identity.acl_chain
        or policy.systemd.acl_unit != identity.acl_unit
        or policy.systemd.gateway_unit != identity.gateway_unit
        or policy.systemd.runtime_executable != deployment.runtime_executable
        or policy.systemd.policy_path != deployment.installed_runtime_policy
        or policy.systemd.release_pointer_path != deployment.active_release_pointer
        or policy.systemd.operator_executable != Path("/usr/local/bin") / command_name
        or str(topology.projection.network_subnet) != subnet
    ):
        raise ValueError("冻结策略或拓扑不属于该实例")
    return {
        layout.instance_binding: canonical_json_bytes(binding) + b"\n",
        layout.instance_runtime_policy: canonical_json_bytes(binding["runtime_policy"]) + b"\n",
        layout.instance_runtime_topology: canonical_json_bytes(binding["runtime_topology"]) + b"\n",
    }


def read_release_instance_identity(
    release_root: Path,
) -> tuple[Mapping[str, Any], Mapping[Path, bytes]]:
    """核对当前 release 的冻结实例身份，并返回派生材料期望值；不读取 Profile 或派生文件。"""

    layout = DeploymentReleaseLayout(release_root)
    try:
        binding = load_json_file(layout.instance_binding, label="instance binding")
        identity = DeploymentInstanceIdentity(Path(str(binding["deployment_root"])))
        if release_root != DeploymentLayout(identity.root).release_layout(release_root.name).root:
            raise ValueError("冻结实例绑定不属于当前 release 根")
        return binding, instance_materials(binding, layout)
    except (DeploymentControlError, EdgeSecurityError, OSError, KeyError, TypeError, ValueError) as exc:
        raise control_error(
            "INSTANCE_BINDING_DRIFT", "instance", "冻结实例身份缺失或不属于当前 release",
            "恢复该 release 原始实例绑定；不能改用其他实例或源码模板",
        ) from exc


def load_release_instance_binding(release_root: Path) -> Mapping[str, Any] | None:
    """核验 release 的冻结 Profile、实例绑定及投影字节。

    未物化源码返回 None，由调用方读取源码模板。已冻结 Profile 必须符合 DEPLOYMENT_PROFILE_SCHEMA，
    并具备与部署根、命令名及子网一致的完整绑定、策略和拓扑；缺件不能降级读取模板。
    候选物化先写实例材料再写 Profile，因此尚无 Profile 时以完整绑定证明身份；已有快照清单却
    同时缺失 Profile 和实例材料时拒绝。此读取不扫描目录，不创建或修复材料。
    """

    layout = DeploymentReleaseLayout(release_root)
    try:
        present = any(path_entry_exists(path) for path in layout.instance_generated_files)
        profile = (
            parse_env_file(layout.profile_snapshot, label="release profile")
            if path_entry_exists(layout.profile_snapshot) else None
        )
        roles = deployment_input_specs_by_role()
        if profile is not None:
            schema = profile.get(roles["profile_schema"].name)
            if schema != DEPLOYMENT_PROFILE_SCHEMA:
                raise ValueError("冻结 Profile 版本与实例材料不一致")
        elif not present:
            if path_entry_exists(layout.snapshot_manifest):
                raise ValueError("登记快照缺少 Profile 和实例绑定")
            return None
        binding, materials = read_release_instance_identity(release_root)
        if profile is not None and (
            Path(profile[roles["deployment_root"].name]).resolve() != Path(str(binding["deployment_root"]))
            or profile[roles["command_name"].name] != binding.get("command_name")
            or profile[roles["network_cidr"].name] != binding.get("network_cidr")
        ):
            raise ValueError("冻结 Profile 与实例绑定不一致")
        if any(
            read_entire_stable_file(path) != expected
            for path, expected in materials.items()
        ):
            raise ValueError("实例策略或拓扑与冻结绑定字节不一致")
        return binding
    except (DeploymentControlError, EdgeSecurityError, OSError, KeyError, TypeError, ValueError) as exc:
        raise control_error(
            "INSTANCE_BINDING_DRIFT", "instance", "冻结实例身份、Profile 或投影材料缺失或不一致",
            "保持现有服务，恢复该 release 原始实例材料；不能改用源码模板",
        ) from exc
