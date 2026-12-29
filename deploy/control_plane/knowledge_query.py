"""发布器持有冻结查询绑定与副本；知识库 adapter 核验宿主事实，Compose 管理后端网络附件。"""

from __future__ import annotations

import hashlib
import ipaddress
import os
import stat
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from agent_contracts.deployment.knowledge_instance import KnowledgeInstanceResourcesV1
from agent_contracts.deployment.knowledge_query import (
    KNOWLEDGE_QUERY_SECRET_NAMES,
    knowledge_query_compose_fragment,
    knowledge_query_network_addresses,
    validate_knowledge_query_binding,
)
from agent_contracts.deployment.layout import DeploymentReleaseLayout
from agent_contracts.deployment.runtime_layout import ISOLATED_KNOWLEDGE_RUN_LABEL, RUNTIME_GID, RUNTIME_UID
from deploy.control_plane.contracts import CommandRunner
from deploy.control_plane.diagnostics import (
    control_error,
)
from deploy.control_plane.local_io import (
    atomic_write,
    ensure_private_directory_chain,
    single_inspect_document,
)
from deploy.json_contract import canonical_json_bytes
from host_filesystem.file_identity import same_single_link_regular_file_v1
from host_filesystem.trusted_posix_path import open_trusted_root_parent_v1
from knowledge_base.adapters.execution.deployment_paths import (
    DeploymentPathsV1,
    bind_deployment_input_digest_v1,
    bind_isolated_deployment_paths_v1,
)
from knowledge_base.adapters.filesystem.query_installation import (
    bind_query_installation_v1,
    capture_query_reader_inputs_v1,
    read_query_secret_sources_v1,
    verify_frozen_query_instance_v1,
    verify_frozen_query_reader_inputs_v1,
)
from knowledge_base.adapters.filesystem.version_baseline import KnowledgeContractBaselineError
from knowledge_base.adapters.postgres.contract import PostgresCredentialError
from knowledge_base.domain.execution.service_endpoints import (
    KnowledgeServiceEndpointsV1,
)


@contextmanager
def _query_evidence_boundary(location: str) -> Iterator[None]:
    """将可预期的查询材料或宿主事实漂移转为固定诊断，其他控制流继续传播。"""
    try:
        yield
    except (OSError, ValueError, KnowledgeContractBaselineError, PostgresCredentialError) as error:
        raise control_error(
            "KNOWLEDGE_QUERY_EVIDENCE_INVALID", location,
            "原查询绑定、凭据副本或物理附件未通过核验",
            "恢复原计划冻结材料与所属知识安装，不能从现场重新生成或接管其他对象",
        ) from error


def _network_documents(binding: Mapping[str, Any], runner: CommandRunner) -> dict[str, Any]:
    """只观察 KB 已安装的两个网络，核实际物理合同；不拥有创建、标记或删除权限。"""
    resources = KnowledgeInstanceResourcesV1.from_object(binding["deployment_identity"].get("instance_resources"))
    endpoints = KnowledgeServiceEndpointsV1.from_instance(resources)
    run_ref = Path(binding["deployment_identity"]["run_root"]).name
    if "networks" in binding and (
        knowledge_query_network_addresses(binding, candidate=False) != {
            role: dict(endpoints.application_network_addresses_v1)[resources.network(role)]
            for role in ("knowledge_data", "knowledge_embedding")
        }
        or knowledge_query_network_addresses(binding, candidate=True)
        != {role: dict(endpoints.candidate_query_network_addresses_v1)[resources.network(role)]
            for role in ("knowledge_data", "knowledge_embedding")}
    ):
        raise ValueError("knowledge_query_network_addresses_changed")
    result = {}
    for role, address in zip(("knowledge_data", "knowledge_embedding"),
                             (address for _name, address in endpoints.application_network_addresses_v1), strict=True):
        name = resources.network(role)
        network = single_inspect_document(runner.run(("docker", "network", "inspect", name)).stdout)
        subnet = ipaddress.IPv4Network(address + "/24", strict=False)
        ipam = network.get("IPAM")
        labels = network.get("Labels")
        configurations = ipam.get("Config") if isinstance(ipam, dict) else None
        configuration = configurations[0] if isinstance(configurations, list) and len(configurations) == 1 else None
        if (network.get("Name") != name or network.get("Driver") != "bridge" or network.get("Internal") is not True
                or network.get("EnableIPv6") is not False or not isinstance(labels, dict)
                or labels.get(ISOLATED_KNOWLEDGE_RUN_LABEL) != run_ref
                or not isinstance(ipam, dict) or ipam.get("Driver") != "default"
                or not isinstance(configuration, dict)
                or set(configuration) - {"Subnet", "Gateway", "IPRange", "AuxiliaryAddresses"}
                or configuration.get("Subnet") != str(subnet)
                or configuration.get("Gateway") != str(subnet.network_address + 1)
                or configuration.get("IPRange") not in (None, "")
                or configuration.get("AuxiliaryAddresses") not in (None, {})
                or not isinstance(network.get("Id"), str)):
            raise ValueError("knowledge_query_network_contract_invalid")
        result[role] = network
    return result


def capture_knowledge_query_binding(installation_file: Path, runner: CommandRunner) -> Mapping[str, Any]:
    """首次计划只读采集实际安装；记录摘要参与 seed，副本目标路径在 release 身份形成后派生。"""
    try:
        with bind_query_installation_v1(installation_file) as (paths, installation):
            binding = capture_query_reader_inputs_v1(paths)
            if binding["source_commit"] != installation["source_commit"]:
                raise ValueError("knowledge_query_installation_source_invalid")
            binding["installation_record_sha256"] = installation["installation_record_sha256"]
            networks = _network_documents(binding, runner)
            production = dict(paths.service_endpoints.application_network_addresses_v1)
            candidate = dict(paths.service_endpoints.candidate_query_network_addresses_v1)
            binding["networks"] = {name: {"name": value["Name"], "id": value["Id"],
                                         "production_address": production[value["Name"]],
                                         "candidate_address": candidate[value["Name"]]}
                                   for name, value in networks.items()}
            return validate_knowledge_query_binding(binding)
    except (OSError, ValueError, KeyError, TypeError, KnowledgeContractBaselineError, PostgresCredentialError) as error:
        raise control_error("KNOWLEDGE_QUERY_INSTALLATION_INVALID", "DEPLOY_KNOWLEDGE_INSTALLATION",
                          "知识安装、只读来源或物理网络未形成同源查询绑定",
                          "先完成同一安装的查询制品与候选角色授权，再生成计划") from error


def knowledge_compose_bytes(binding: Mapping[str, Any], release: DeploymentReleaseLayout) -> bytes:
    """正式地址来自自身冻结 endpoint profile，候选仅覆盖相同两附件的地址。"""
    return canonical_json_bytes(knowledge_query_compose_fragment(
        binding, release, network_addresses=knowledge_query_network_addresses(binding, candidate=False),
    )) + b"\n"


def verify_query_secret_copies(binding: Mapping[str, Any], release: DeploymentReleaseLayout) -> None:
    """两个精确叶子必须是运行 UID 的只读单链接副本，正文摘要等于原计划。"""
    with _query_evidence_boundary("knowledge query Secret copies"):
        validate_knowledge_query_binding(dict(binding))
        for name in KNOWLEDGE_QUERY_SECRET_NAMES:
            source = release.knowledge_query_secret_root / name
            with open_trusted_root_parent_v1(source) as (parent, leaf):
                descriptor = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
                                     dir_fd=parent.descriptor)
                try:
                    before = os.fstat(descriptor)
                    expected = binding["query_secrets"][name]
                    if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
                            or (before.st_uid, before.st_gid, stat.S_IMODE(before.st_mode))
                            != (RUNTIME_UID, RUNTIME_GID, 0o400)
                            or before.st_size != expected["size"]):
                        raise ValueError("knowledge_query_secret_copy_invalid")
                    raw = os.read(descriptor, before.st_size + 1)
                    after = os.fstat(descriptor)
                    named = os.stat(leaf, dir_fd=parent.descriptor, follow_symlinks=False)
                    if (len(raw) != before.st_size or hashlib.sha256(raw).hexdigest() != expected["sha256"]
                            or not same_single_link_regular_file_v1(before, after)
                            or not same_single_link_regular_file_v1(after, named)):
                        raise ValueError("knowledge_query_secret_copy_changed")
                finally:
                    os.close(descriptor)


@contextmanager
def bind_query_instance_paths_v1(binding: Mapping[str, Any]) -> Iterator[DeploymentPathsV1]:
    """按冻结身份重开原可信根；实例维护不以某一代查询制品仍在位为前提。"""
    checked = validate_knowledge_query_binding(dict(binding))
    identity = checked["deployment_identity"]
    bind_deployment_input_digest_v1("sha256:" + checked["candidate_lock_sha256"], identity)
    with bind_isolated_deployment_paths_v1(
        approved_test_root=Path(identity["approved_test_root"]), run_ref=Path(identity["run_root"]).name,
        instance_resources=KnowledgeInstanceResourcesV1.from_object(identity["instance_resources"]),
    ) as paths:
        verify_frozen_query_instance_v1(paths, checked)
        yield paths


@contextmanager
def bind_frozen_query_paths_v1(binding: Mapping[str, Any]) -> Iterator[DeploymentPathsV1]:
    """查询准入在同一实例身份上继续核对完整制品，不能借维护绑定绕过版本核验。"""
    with bind_query_instance_paths_v1(binding) as paths:
        verify_frozen_query_reader_inputs_v1(paths, binding)
        yield paths


def materialize_knowledge_query(binding: Mapping[str, Any], release: DeploymentReleaseLayout) -> None:
    """在登记 plan 前持久化完整冻结材料；同内容复用，不同内容一律拒绝覆盖。"""
    with _query_evidence_boundary("knowledge query materialization"), bind_frozen_query_paths_v1(binding) as paths:
        # 只有第一次创建副本才读取原权威 Secret；续跑不把现场轮换值写入旧 release。
        missing = [name for name in KNOWLEDGE_QUERY_SECRET_NAMES
                   if not os.path.lexists(release.knowledge_query_secret_root / name)]
        if missing:
            candidate_source = paths.host_path(Path("/etc/lyraflock-kb/candidate-lock.json"))
            from agent_contracts.foundation.strict_json import loads_strict_json
            from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1

            candidate = loads_strict_json(read_trusted_root_regular_v1(
                candidate_source, mode=0o444, maximum_bytes=1_048_576, approved_root=paths.approved_root,
            ).decode("utf-8"))
            if not isinstance(candidate, dict):
                raise ValueError("knowledge_query_candidate_invalid")
            credentials = read_query_secret_sources_v1(paths, candidate)
            ensure_private_directory_chain(release.root, release.knowledge_query_secret_root)
            for name in missing:
                raw = credentials[name]
                if hashlib.sha256(raw).hexdigest() != binding["query_secrets"][name]["sha256"]:
                    raise ValueError("knowledge_query_secret_changed_before_materialization")
                destination = release.knowledge_query_secret_root / name
                atomic_write(destination, raw, mode=0o400, owner=(RUNTIME_UID, RUNTIME_GID))
        verify_query_secret_copies(binding, release)
        for path, raw in ((release.knowledge_query_binding, canonical_json_bytes(binding) + b"\n"),
                          (release.knowledge_compose, knowledge_compose_bytes(binding, release))):
            if os.path.lexists(path):
                from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1

                if read_trusted_root_regular_v1(path, mode=0o600, maximum_bytes=262144) != raw:
                    raise ValueError("knowledge_query_generated_material_changed")
            else:
                atomic_write(path, raw, mode=0o600)


def verify_knowledge_query_binding(
    binding: Mapping[str, Any], release: DeploymentReleaseLayout, runner: CommandRunner,
) -> None:
    """消费原 release 自身绑定和副本，复核实际目录、文件与外部网络没有换绑。"""
    with _query_evidence_boundary("knowledge query binding"), bind_frozen_query_paths_v1(binding):
        networks = _network_documents(binding, runner)
        if any(networks[name]["Id"] != value["id"] for name, value in binding["networks"].items()):
            raise ValueError("knowledge_query_network_identity_changed")
        verify_query_secret_copies(binding, release)


def require_query_network_slot(
    binding: Mapping[str, Any], runner: CommandRunner, *, candidate: bool, owner_container_id: str | None = None,
) -> None:
    """准入只观察固定查询槽位；异主占用失败关闭，绝不接管或删除 KB 共享端点。"""
    with _query_evidence_boundary("knowledge query network slot"):
        addresses = knowledge_query_network_addresses(binding, candidate=candidate)
        networks = _network_documents(binding, runner)
        for name, address in addresses.items():
            if networks[name]["Id"] != binding["networks"][name]["id"]:
                raise ValueError("knowledge_query_network_identity_changed")
            members = networks[name].get("Containers")
            if not isinstance(members, dict):
                raise ValueError("knowledge_query_network_members_invalid")
            for container_id, endpoint in members.items():
                if not isinstance(container_id, str) or not isinstance(endpoint, dict):
                    raise ValueError("knowledge_query_network_members_invalid")
                endpoint_address = endpoint.get("IPv4Address")
                if not isinstance(endpoint_address, str):
                    raise ValueError("knowledge_query_network_members_invalid")
                if endpoint_address.partition("/")[0] == address and container_id != owner_container_id:
                    raise ValueError("knowledge_query_network_slot_occupied")


def require_query_network_containers_absent(
    binding: Mapping[str, Any], runner: CommandRunner, container_ids: Sequence[str],
) -> None:
    """只证明被删除的本计划对象已脱离原物理网络；后续合法槽位占用不影响旧清理。"""
    with _query_evidence_boundary("knowledge query network cleanup"):
        for name, network in _network_documents(binding, runner).items():
            members = network.get("Containers")
            if (network["Id"] != binding["networks"][name]["id"] or not isinstance(members, dict)
                    or set(container_ids) & members.keys()):
                raise ValueError("knowledge_query_deleted_container_still_attached")


def verify_query_container_networks(
    binding: Mapping[str, Any], document: Mapping[str, Any], runner: CommandRunner, *, candidate: bool, running: bool,
    expected_ai_attachment: tuple[str, str] | None = None,
) -> None:
    """核后端两个 KB 附件的声明与实际物理端点；其唯一 AI 附件继续由应用拓扑核验。"""
    with _query_evidence_boundary("knowledge query container attachments"):
        settings = document.get("NetworkSettings")
        networks = settings.get("Networks") if isinstance(settings, dict) else None
        expected = knowledge_query_network_addresses(binding, candidate=candidate)
        physical_names = {binding["networks"][role]["name"] for role in expected}
        if not isinstance(networks, dict) or len(networks) != 3 or not physical_names <= networks.keys():
            raise ValueError("knowledge_query_container_networks_invalid")
        physical = _network_documents(binding, runner)
        container_id = document.get("Id")
        if expected_ai_attachment is not None:
            ai_name, ai_address = expected_ai_attachment
            if set(networks) != {*physical_names, ai_name}:
                raise ValueError("knowledge_query_container_networks_invalid")
            attachment = networks[ai_name]
            allocation = attachment.get("IPAMConfig") if isinstance(attachment, dict) else None
            if (not isinstance(attachment, dict) or not isinstance(allocation, dict)
                    or allocation.get("IPv4Address") != ai_address):
                raise ValueError("knowledge_query_ai_attachment_invalid")
            if running:
                ai = single_inspect_document(runner.run(("docker", "network", "inspect", ai_name)).stdout)
                members = ai.get("Containers")
                member = (members.get(container_id)
                          if isinstance(members, dict) and isinstance(container_id, str) else None)
                address = member.get("IPv4Address") if isinstance(member, dict) else None
                if (ai.get("Name") != ai_name or attachment.get("NetworkID") != ai.get("Id")
                        or attachment.get("IPAddress") != ai_address or not isinstance(address, str)
                        or address.partition("/")[0] != ai_address):
                    raise ValueError("knowledge_query_ai_endpoint_invalid")
        for name, address in expected.items():
            attachment = networks[binding["networks"][name]["name"]]
            allocation = attachment.get("IPAMConfig") if isinstance(attachment, dict) else None
            if (not isinstance(attachment, dict) or not isinstance(allocation, dict)
                    or allocation.get("IPv4Address") != address
                    or physical[name]["Id"] != binding["networks"][name]["id"]
                    or not isinstance(attachment.get("IPAddress"), str)
                    or not isinstance(attachment.get("NetworkID"), str)
                    or attachment.get("IPAddress") not in {"", address}
                    or attachment.get("NetworkID") not in {"", binding["networks"][name]["id"]}):
                raise ValueError("knowledge_query_container_attachment_invalid")
            if running:
                members = physical[name].get("Containers")
                member = (members.get(container_id)
                          if isinstance(members, dict) and isinstance(container_id, str) else None)
                if (attachment.get("IPAddress") != address
                        or attachment.get("NetworkID") != binding["networks"][name]["id"]
                        or not isinstance(member, dict) or member.get("IPv4Address") != address + "/24"):
                    raise ValueError("knowledge_query_container_endpoint_invalid")


def query_slot_owner_container_id(
    binding: Mapping[str, Any], runner: CommandRunner, container_ids: Sequence[str], *,
    expected_image_id: str, expected_labels: Mapping[str, str], candidate: bool,
    expected_ai_attachment: tuple[str, str],
) -> str | None:
    """只豁免原文件链、项目、服务、冻结镜像和三网附件均闭合的唯一后端；允许未知启动结果续接。"""
    with _query_evidence_boundary("knowledge query slot owner"):
        if not container_ids:
            return None
        if len(container_ids) != 1:
            raise ValueError("knowledge_query_slot_owner_invalid")
        container_id = container_ids[0]
        document = single_inspect_document(runner.run(("docker", "container", "inspect", container_id)).stdout)
        config = document.get("Config")
        labels = config.get("Labels") if isinstance(config, dict) else None
        state = document.get("State")
        if (document.get("Id") != container_id or document.get("Image") != expected_image_id
                or not isinstance(labels, dict)
                or any(labels.get(key) != value for key, value in expected_labels.items())
                or not isinstance(state, dict) or type(state.get("Running")) is not bool):
            raise ValueError("knowledge_query_slot_owner_invalid")
        verify_query_container_networks(binding, document, runner, candidate=candidate, running=state["Running"],
                                        expected_ai_attachment=expected_ai_attachment)
        return container_id


def load_release_query_binding(release: DeploymentReleaseLayout) -> Mapping[str, Any]:
    """只加载自身已登记 release 的 root 私有绑定；调用方先核 plan 摘要和完整 release 闭包。"""
    with _query_evidence_boundary("knowledge query binding"):
        from agent_contracts.foundation.strict_json import loads_strict_json
        from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1

        return validate_knowledge_query_binding(loads_strict_json(read_trusted_root_regular_v1(
            release.knowledge_query_binding, mode=0o600, maximum_bytes=262144,
        ).decode("utf-8")))
