"""只读投影当前实例已登记的存储及知识服务；不枚举其他实例或执行备份。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from agent_contracts.deployment.layout import DeploymentReleaseLayout
from agent_contracts.deployment.storage.backup import POSTGRES_BACKUP_CONTAINER_SSLMODE
from agent_contracts.runtime.network import network_component
from deploy.application_postgres import application_postgres_binding_path, load_application_postgres_binding
from deploy.control_plane.contracts import DeploymentControlError
from deploy.postgres_backup import read_managed_backup_binding


def postgres_network(instance_root: Path, locations: dict[str, str]) -> list[dict[str, Any]]:
    """复用受管数据库和备份绑定读取器，只展示公开网络字段与配置位置。"""
    path = application_postgres_binding_path(instance_root)
    locations["managed_postgres"] = str(path)
    source = {"binding": {"kind": "registered_configuration", "location_ref": "managed_postgres"}}
    if not path.exists():
        return [network_component("managed_postgres", "managed_service", {}, state="unconfigured", sources=source)]
    binding = load_application_postgres_binding(path)
    database = network_component("managed_postgres", "managed_service", {
        "instance_id": binding.instance_id, "protocol": "postgresql", "listen_host": binding.postgres_bind_address,
        "listen_port": binding.postgres_port, "container": binding.container_name,
    }, sources=source)
    if binding.backup_binding is None:
        return [database, network_component("postgres_backup", "outbound", {}, state="disabled")]
    locations["postgres_backup"] = str(binding.backup_binding)
    source = {"binding": {"kind": "registered_configuration", "location_ref": "postgres_backup"}}
    try:
        backup = read_managed_backup_binding(binding.backup_binding, expected_instance_id=binding.instance_id,
                                             expected_profile_file=binding.profiles.get("backup"))
        tools = backup["tools"]
        item = network_component("postgres_backup", "outbound", {
            "protocol": "postgresql", "client_host": tools["client_host"], "client_hostaddr": tools["client_hostaddr"],
            "client_port": tools["client_port"], "network": tools["network"],
            "tls_verification": POSTGRES_BACKUP_CONTAINER_SSLMODE,
            "command_timeout_seconds": backup["command_timeout_seconds"], "destination_kind": "registered_mount",
        }, sources=source)
    except (OSError, ValueError, KeyError, TypeError):
        return [database, dict(network_component("postgres_backup", "outbound", {}, state="unknown", sources=source),
                               reason="backup_binding_unavailable")]
    return [database, item]


def knowledge_network(release: Path, locations: dict[str, str]) -> list[dict[str, Any]]:
    """从同一冻结安装记录生成端点；SFTP 只在所属实例已有绑定时展示。"""
    from agent_contracts.deployment.knowledge_instance import KnowledgeInstanceResourcesV1
    from agent_contracts.deployment.runtime_layout import KNOWLEDGE_SFTP_BINDING_PATH
    from deploy.control_plane.knowledge_query import bind_query_instance_paths_v1, load_release_query_binding
    from knowledge_base.adapters.governance.sftp_binding import read_knowledge_sftp_binding_v1
    from knowledge_base.adapters.postgres.contract import POSTGRES_CONNECTION_POLICY_V1
    from knowledge_base.domain.execution.network_policy import (
        KNOWLEDGE_HTTP_MAXIMUM_CALL_SECONDS_V1,
        KNOWLEDGE_HTTP_TIMEOUTS_V1,
        KNOWLEDGE_QUERY_INITIAL_TIMEOUT_SECONDS_V1,
    )
    from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointsV1
    from knowledge_base.domain.governance.sftp_binding import (
        SFTP_CONNECT_TIMEOUT_SECONDS_V1,
        SFTP_SERVER_ALIVE_COUNT_MAX_V1,
        SFTP_SERVER_ALIVE_INTERVAL_SECONDS_V1,
    )

    layout = DeploymentReleaseLayout(release)
    locations["knowledge"] = str(layout.knowledge_query_binding)
    source = {"binding": {"kind": "registered_configuration", "location_ref": "knowledge"}}
    if not layout.knowledge_query_binding.exists():
        return [network_component("knowledge", "managed_service", {}, state="unconfigured", sources=source)]
    binding = load_release_query_binding(layout)
    resources = KnowledgeInstanceResourcesV1.from_object(binding["deployment_identity"]["instance_resources"])
    endpoints = KnowledgeServiceEndpointsV1.from_instance(resources)
    values = endpoints.to_json_object()
    values["postgres_policy"] = {"sslmode": POSTGRES_CONNECTION_POLICY_V1.transport_sslmode,
        "connect_timeout_seconds": POSTGRES_CONNECTION_POLICY_V1.connect_timeout_seconds}
    values["http_policy"] = {"transport_timeout_seconds": dict(KNOWLEDGE_HTTP_TIMEOUTS_V1),
        "maximum_call_seconds": KNOWLEDGE_HTTP_MAXIMUM_CALL_SECONDS_V1,
        "query_initial_timeout_seconds": KNOWLEDGE_QUERY_INITIAL_TIMEOUT_SECONDS_V1,
        "query_request_timeout": "remaining_request_deadline"}
    values["application_network_addresses"] = list(endpoints.application_network_addresses_v1)
    item = network_component("knowledge", "managed_service", values, sources=source)
    backup = network_component("knowledge_sftp", "outbound", {}, state="unknown", sources=source)
    try:
        with bind_query_instance_paths_v1(binding) as paths:
            path = paths.host_path(Path(KNOWLEDGE_SFTP_BINDING_PATH))
            locations["knowledge_sftp"] = str(path)
            backup["sources"] = {"binding": {"kind": "registered_configuration", "location_ref": "knowledge_sftp"}}
            if path.exists():
                sftp = read_knowledge_sftp_binding_v1(deployment_paths=paths)
                data = sftp.to_json_object()
                backup["state"] = "configured"
                backup["values"] = {key: data[key] for key in (
                    "remote_host", "remote_ip", "port", "backup_network", "backup_subnet",
                    "host_key_sha256_fingerprint")}
                backup["values"].update(protocol="sftp", host_key_verification="pinned_known_hosts")
                backup["values"].update(connect_timeout_seconds=SFTP_CONNECT_TIMEOUT_SECONDS_V1,
                    server_alive_interval_seconds=SFTP_SERVER_ALIVE_INTERVAL_SECONDS_V1,
                    server_alive_count_max=SFTP_SERVER_ALIVE_COUNT_MAX_V1,
                    total_timeout="remaining_job_deadline")
            else:
                backup["state"] = "unconfigured"
    except (OSError, ValueError, DeploymentControlError):
        backup["reason"] = "knowledge_sftp_binding_unavailable"
    return [item, backup]
