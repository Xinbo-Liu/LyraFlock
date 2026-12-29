"""校验单宿主内部传输与数据库、检索服务认证边界。"""

from __future__ import annotations

import ipaddress
import re
from collections import defaultdict
from collections.abc import Mapping
from typing import Any, Final

from knowledge_base.domain.execution.service_endpoints import (
    ImportProcessingSlotV1,
    KnowledgeServiceEndpointProfileV1,
    KnowledgeServiceEndpointsV1,
)
from scripts.docs.knowledge_base.schema.primitives import (
    KnowledgeContractError,
    require_mapping,
    require_nonempty_string,
    require_sequence,
    resolve_json_pointer,
)

_UNSUPPORTED_INTERNAL_TLS_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "ca_file",
        "ca_path",
        "certificate",
        "certificate_chain",
        "certificate_fingerprint",
        "certificate_path",
        "client_certificate",
        "client_key",
        "mtls_required",
        "rotation_days",
        "san",
        "san_codes",
        "server_certificate",
        "server_name",
        "tls_required",
    }
)
_VERSIONED_PROTOCOL_ID: Final = re.compile(r"(?P<base>[a-z][a-z0-9_]*)_v[1-9][0-9]*")


def _require_supported_transport_fields(parameters: Mapping[str, Any], *, label: str) -> None:
    """拒绝内网服务参数中未受支持的 TLS 配置，不检查说明文字或资料链接。"""

    unsupported = _UNSUPPORTED_INTERNAL_TLS_FIELDS.intersection(parameters)
    if unsupported:
        raise KnowledgeContractError(f"{label} 不支持内部 TLS 配置字段: {sorted(unsupported)}")


def _require_protocol_base(value: Any, expected_base: str, *, label: str) -> None:
    """验证协议职责与正版本号；精确版本只由候选锁保存。"""

    match = _VERSIONED_PROTOCOL_ID.fullmatch(value) if isinstance(value, str) else None
    if match is None or match.group("base") != expected_base:
        raise KnowledgeContractError(f"{label} 不是对应职责的版本化协议标识")


def _service_profile(
    fixed_policies: Mapping[str, Any],
    service_code: str,
    raw_service: Any,
) -> Mapping[str, Any]:
    """解析部署服务本体或其唯一任务 profile，避免复制任务配置。"""

    service = require_mapping(raw_service, label=f"deployment/services/{service_code}")
    pointer = service.get("task_profile_ref")
    if pointer is None:
        return service
    pointer = require_nonempty_string(pointer, label=f"deployment/services/{service_code}/task_profile_ref")
    return require_mapping(
        resolve_json_pointer(
            {"fixed_policies": fixed_policies},
            pointer,
            label=f"deployment/services/{service_code}/task_profile_ref",
        ),
        label=f"deployment/services/{service_code}/task_profile",
    )


def _knowledge_data_postgres_sources(fixed_policies: Mapping[str, Any]) -> Mapping[str, str]:
    """从当前网络成员和允许流量推导所有可到达 PostgreSQL 的服务与 /32 来源。"""

    deployment = require_mapping(fixed_policies.get("deployment"), label="fixed_policies/deployment")
    networks = require_mapping(deployment.get("networks"), label="deployment/networks")
    knowledge_data = require_mapping(networks.get("knowledge_data"), label="deployment/networks/knowledge_data")
    members = require_mapping(knowledge_data.get("members"), label="knowledge_data/members")
    flows = require_sequence(knowledge_data.get("allowed_flow_codes"), label="knowledge_data/allowed_flow_codes")

    source_services: set[str] = set()
    for raw_flow in flows:
        flow = require_nonempty_string(raw_flow, label="knowledge_data/allowed_flow_codes item")
        if "->" not in flow:
            raise KnowledgeContractError(f"knowledge_data 流量编码缺少方向: {flow}")
        source, target = flow.split("->", 1)
        if target == "kb-postgres:5432" or target.startswith("kb-postgres:5432:"):
            source_services.add(source)

    if not source_services:
        raise KnowledgeContractError("knowledge_data 必须存在至少一个 PostgreSQL 调用方")
    unknown = sorted(source_services - set(members))
    if unknown:
        raise KnowledgeContractError(f"PostgreSQL 流量来源没有固定 knowledge_data 地址: {unknown}")

    sources: dict[str, str] = {}
    for service_code in source_services:
        raw_address = require_nonempty_string(members.get(service_code), label=f"knowledge_data/members/{service_code}")
        try:
            address = ipaddress.ip_address(raw_address)
        except ValueError as exc:
            raise KnowledgeContractError(f"knowledge_data 成员地址不是规范 IP: {service_code}={raw_address}") from exc
        if address.version != 4:
            raise KnowledgeContractError("PostgreSQL pg_hba 来源只允许固定 IPv4 /32")
        sources[service_code] = f"{address}/32"
    return sources


def _login_role_ids(fixed_policies: Mapping[str, Any]) -> frozenset[str]:
    """从数据库蓝图直接推导全部可登录角色。"""

    database = require_mapping(fixed_policies.get("database_blueprint"), label="fixed_policies/database_blueprint")
    attributes = require_mapping(database.get("role_attributes"), label="database_blueprint/role_attributes")
    roles = {
        role_id
        for role_id, raw_attributes in attributes.items()
        if require_mapping(raw_attributes, label=f"role_attributes/{role_id}").get("LOGIN") is True
    }
    if not roles:
        raise KnowledgeContractError("数据库蓝图必须存在至少一个可登录 PostgreSQL 角色")
    return frozenset(roles)


def _validate_pg_hba_relations(
    fixed_policies: Mapping[str, Any],
    raw_role_sources: Any,
) -> None:
    """用数据库角色、部署地址和真实 PostgreSQL 流量闭合 pg_hba，不维护第二份角色/IP 表。"""

    role_sources = require_mapping(raw_role_sources, label="postgresql/pg_hba_exact_role_sources")
    login_roles = _login_role_ids(fixed_policies)
    if set(role_sources) != set(login_roles):
        raise KnowledgeContractError("PostgreSQL pg_hba 角色必须恰好覆盖数据库全部 LOGIN 角色")

    service_sources = _knowledge_data_postgres_sources(fixed_policies)
    deployment = require_mapping(fixed_policies.get("deployment"), label="fixed_policies/deployment")
    services = require_mapping(deployment.get("services"), label="deployment/services")
    backend = require_mapping(services.get("backend"), label="deployment/services/backend")
    endpoints = KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.PRODUCTION)
    candidate_addresses = [
        f"{network}:{address}" for network, address in endpoints.candidate_query_network_addresses_v1
    ]
    if backend.get("candidate_network_addresses") != candidate_addresses:
        raise KnowledgeContractError("backend 候选只允许固定的两项 KB 查询地址")
    networks = require_mapping(deployment.get("networks"), label="deployment/networks")
    slots = [endpoints.import_network_addresses(slot) for slot in ImportProcessingSlotV1]
    reserved_addresses = list(endpoints.candidate_query_network_addresses_v1)
    for slot in slots:
        reserved_addresses.extend(slot)
    for network_name, address in reserved_addresses:
        candidate_network = require_mapping(networks.get(network_name), label=network_name)
        members = require_mapping(candidate_network.get("members"), label=f"{network_name}/members")
        if address in members.values() or ipaddress.ip_address(address) not in ipaddress.ip_network(
            candidate_network["subnet"]
        ):
            raise KnowledgeContractError("候选与导入名额地址必须位于所属 KB 子网且不占用已有服务地址")
    candidate_source = endpoints.candidate_query_network_addresses_v1[0][1] + "/32"
    slot_sources: dict[str, set[str]] = {}
    for index, (service_id, role) in enumerate((("kbctl", "kb_control_service"),
                                                ("kb-import-build-worker", "kb_import_build_service"))):
        bindings = [slot[index] for slot in slots]
        service = require_mapping(services.get(service_id), label=service_id)
        if service.get("import_slot_addresses") != [f"{net}:{address}" for net, address in bindings]:
            raise KnowledgeContractError("资料处理必须按宿主名额绑定独立的数据网地址")
        slot_sources[role] = {f"{address}/32" for _, address in bindings}
    allowed_source_set = frozenset((*service_sources.values(), candidate_source)).union(*slot_sources.values())
    observed_source_set: set[str] = set()
    normalized_by_role: dict[str, frozenset[str]] = {}
    for role_id, raw_sources in role_sources.items():
        sources = require_sequence(raw_sources, label=f"postgresql/pg_hba_exact_role_sources/{role_id}")
        if not sources or len(sources) != len(set(sources)):
            raise KnowledgeContractError(f"PostgreSQL pg_hba 角色 {role_id} 必须声明非空唯一来源")
        normalized: set[str] = set()
        for raw_source in sources:
            source = require_nonempty_string(raw_source, label=f"postgresql/pg_hba_exact_role_sources/{role_id} item")
            try:
                network = ipaddress.ip_network(source, strict=True)
            except ValueError as exc:
                raise KnowledgeContractError(f"PostgreSQL pg_hba 来源不是规范 CIDR: {source}") from exc
            if network.version != 4 or network.prefixlen != 32:
                raise KnowledgeContractError("PostgreSQL pg_hba 只允许 knowledge_data 固定 IPv4 /32 来源")
            canonical = str(network)
            if canonical not in allowed_source_set:
                raise KnowledgeContractError(f"PostgreSQL pg_hba 来源没有对应的 PostgreSQL 允许流量: {canonical}")
            normalized.add(canonical)
            observed_source_set.add(canonical)
        normalized_by_role[role_id] = frozenset(normalized)
        if (candidate_source in normalized) != (role_id == "kb_query_reader"):
            raise KnowledgeContractError("候选来源只能且必须授予 kb_query_reader")
        for slot_role, sources_for_slot in slot_sources.items():
            if normalized.intersection(sources_for_slot) != (sources_for_slot if role_id == slot_role else set()):
                raise KnowledgeContractError("导入名额只允许其控制或处理角色连接 PostgreSQL")

    if observed_source_set != set(allowed_source_set):
        missing = sorted(set(allowed_source_set) - observed_source_set)
        extra = sorted(observed_source_set - set(allowed_source_set))
        raise KnowledgeContractError(
            f"PostgreSQL pg_hba 与真实 PostgreSQL 流量来源不闭合：缺少 {missing}；多出 {extra}"
        )

    explicit_role_sources: dict[str, set[str]] = defaultdict(set)
    for service_code, raw_service in services.items():
        profile = _service_profile(fixed_policies, service_code, raw_service)
        raw_roles = profile.get("database_role_ids")
        if raw_roles is None:
            continue
        roles = require_sequence(raw_roles, label=f"deployment/services/{service_code}/database_role_ids")
        if not roles or len(roles) != len(set(roles)):
            raise KnowledgeContractError(f"服务 {service_code} 的 database_role_ids 必须是非空唯一集合")
        service_source = service_sources.get(service_code)
        if service_source is None:
            raise KnowledgeContractError(f"数据库角色消费者 {service_code} 缺少 PostgreSQL 允许流量和固定地址")
        for raw_role in roles:
            role_id = require_nonempty_string(
                raw_role,
                label=f"deployment/services/{service_code}/database_role_ids item",
            )
            if role_id not in login_roles:
                raise KnowledgeContractError(f"服务 {service_code} 引用了非 LOGIN PostgreSQL 角色: {role_id}")
            explicit_role_sources[role_id].add(service_source)

    for role_id, required_sources in explicit_role_sources.items():
        if not required_sources.issubset(normalized_by_role[role_id]):
            raise KnowledgeContractError(f"PostgreSQL pg_hba 未覆盖角色 {role_id} 的显式服务来源")


def _validate_postgres(components: Mapping[str, Any], fixed_policies: Mapping[str, Any]) -> None:
    """校验 PostgreSQL 明文内网传输、SCRAM 与当前部署来源闭包。"""

    component = require_mapping(components.get("postgresql-control-18.6"), label="components/postgresql")
    _require_protocol_base(
        component.get("protocol_id"),
        "postgres_scram_internal_tcp",
        label="components/postgresql/protocol_id",
    )
    parameters = require_mapping(component.get("fixed_parameters"), label="postgresql/fixed_parameters")
    _require_supported_transport_fields(parameters, label="postgresql/fixed_parameters")
    if (
        parameters.get("transport_code") != "plaintext_internal_tcp"
        or parameters.get("password_authentication_code") != "scram_sha_256"
        or parameters.get("pg_hba_unlisted_role_or_source_code") != "reject"
    ):
        raise KnowledgeContractError("PostgreSQL 必须使用内网明文 TCP、SCRAM 且未登记角色/来源默认拒绝")
    _validate_pg_hba_relations(fixed_policies, parameters.get("pg_hba_exact_role_sources"))

    disabled = component.get("disabled_feature_codes")
    if not isinstance(disabled, list) or not {"transport_tls", "host_port", "multi_host_runtime"}.issubset(disabled):
        raise KnowledgeContractError("PostgreSQL 必须固定禁用 TLS、host port 与多宿主运行")


def _validate_qdrant_and_driver(components: Mapping[str, Any]) -> None:
    """冻结 Qdrant HTTP 按任务密钥认证与 psycopg SCRAM 驱动协议。"""

    driver = require_mapping(components.get("psycopg-runtime-3.3.7"), label="components/psycopg")
    _require_protocol_base(
        driver.get("protocol_id"),
        "psycopg_scram_bounded_pool",
        label="components/psycopg/protocol_id",
    )
    _require_supported_transport_fields(
        require_mapping(driver.get("fixed_parameters"), label="psycopg/fixed_parameters"),
        label="psycopg/fixed_parameters",
    )
    qdrant = require_mapping(components.get("qdrant-retrieval-1.20.0"), label="components/qdrant")
    _require_protocol_base(
        qdrant.get("protocol_id"),
        "qdrant_rest_http_profile_key",
        label="components/qdrant/protocol_id",
    )
    parameters = require_mapping(qdrant.get("fixed_parameters"), label="qdrant/fixed_parameters")
    _require_supported_transport_fields(parameters, label="qdrant/fixed_parameters")
    if (
        parameters.get("transport_code") != "http_internal_network"
        or parameters.get("profile_authentication_code") != "api_key_or_hs256_jwt_exact_profile"
        or parameters.get("jwt_rbac_required") is not True
        or parameters.get("jwt_algorithm") != "HS256"
    ):
        raise KnowledgeContractError("Qdrant 内网 HTTP 与按任务 API key/JWT 合同不一致")
    disabled = qdrant.get("disabled_feature_codes")
    if not isinstance(disabled, list) or not {"host_port", "transport_tls", "multi_host_runtime"}.issubset(disabled):
        raise KnowledgeContractError("Qdrant 必须固定禁用 TLS、host port 与多宿主运行")


def _validate_disabled_and_forbidden(root: Mapping[str, Any], fixed_policies: Mapping[str, Any]) -> None:
    """冻结只能通过新文档版本改变的多宿主、端口和 TLS 禁用项。"""

    deferred = require_mapping(fixed_policies.get("deferred_disabled"), label="fixed_policies/deferred_disabled")
    for field in ("multi_host_knowledge_runtime", "knowledge_service_host_port", "runtime_transport_tls"):
        if deferred.get(field) is not True:
            raise KnowledgeContractError(f"deferred_disabled/{field} 必须保持 true")
    forbidden = require_mapping(root.get("forbidden_alternatives"), label="forbidden_alternatives")
    for alternative_id in (
        "knowledge-service-host-port",
        "multi-host-knowledge-runtime",
        "runtime-transport-tls",
    ):
        record = require_mapping(forbidden.get(alternative_id), label=f"forbidden_alternatives/{alternative_id}")
        if record != {"alternative_id": alternative_id, "status": "FORBIDDEN"}:
            raise KnowledgeContractError(f"禁止项 {alternative_id} 不一致")


def _validate_installation_network_plan(fixed_policies: Mapping[str, Any]) -> None:
    """固定安装计划的版本和安全投影，静态拓扑只验证角色关系而不选择运行地址。"""
    deployment = require_mapping(fixed_policies.get("deployment"), label="deployment")
    policy = require_mapping(deployment.get("installation_network_plan"), label="installation_network_plan")
    if policy != {
        "resource_schema_version": 3, "query_binding_schema_version": 3,
        "source": "instance_resources.network_plan",
        "address_model": "private_ipv4_disjoint_24_bit_subnets_with_fixed_role_offsets",
        "required_fields": ["data_subnet", "embedding_subnet", "application_subnet", "postgres_admin_port"],
        "static_topology_role": "reference_template_only_project_through_installation_plan",
        "runtime_profile_selection_forbidden": True, "legacy_resource_execution_forbidden": True,
        "preflight": "reject_other_docker_networks_and_host_routes_before_mutation",
        "identity_binding": "complete_plan_and_physical_names_sealed_into_tasks_queries_and_postgres_hba",
        "host_database_channel": "optional_explicit_loopback_port_and_data_gateway_exact_32_hba",
    }:
        raise KnowledgeContractError("安装网络计划必须完整绑定 schema、地址投影及实例隔离规则")


def validate_internal_transport(root: Mapping[str, Any], fixed_policies: Mapping[str, Any]) -> None:
    """核验单宿主内网协议、认证来源和受支持的服务参数。

    参数:
        root（Mapping[str, Any]）表示候选锁根对象。
        fixed_policies（Mapping[str, Any]）表示候选锁中的固定策略对象。
    """

    components = require_mapping(root.get("components"), label="components")
    _validate_installation_network_plan(fixed_policies)
    _validate_postgres(components, fixed_policies)
    _validate_qdrant_and_driver(components)
    _validate_disabled_and_forbidden(root, fixed_policies)
