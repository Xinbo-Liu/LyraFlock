"""验证候选锁的检索、网络、存储与开发评测关系。

本模块实现预算求和、向量维度、网络归属和存储保留量算法；应用 PostgreSQL 与
历史授权关系由 ``application_relations`` 负责；机器规范与中立运行策略在此核对等值。
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Mapping
from typing import Any

from agent_contracts.deployment.runtime_layout import KNOWLEDGE_INBOX_ROOT_PATH
from agent_contracts.knowledge.query_request import KNOWLEDGE_QUERY_RESOURCE_POLICY_V1
from scripts.docs.knowledge_base.candidate.application_relations import validate_application_relations
from scripts.docs.knowledge_base.candidate.entrypoint_layout import require_candidate_naming_profile
from scripts.docs.knowledge_base.candidate.implementation_contracts import validate_implementation_contracts
from scripts.docs.knowledge_base.candidate.review_relations import validate_version_evaluation
from scripts.docs.knowledge_base.schema.primitives import (
    KnowledgeContractError,
    json_values_equal_exact_type,
    require_mapping,
    require_nonempty_string,
    require_sequence,
    resolve_json_pointer,
)

_GIB = 1024**3
_NETWORK_ADDRESS = re.compile(r"([^:]+):([0-9a-fA-F:.]+)(?: only)?")


def _resolve_service_profile(
    fixed_policies: Mapping[str, Any],
    service_name: str,
    raw_service: Any,
) -> Mapping[str, Any]:
    """把部署服务的唯一任务指针解析为真实配置。"""

    service = require_mapping(raw_service, label=f"deployment/services/{service_name}")
    pointer = service.get("task_profile_ref")
    if pointer is None:
        return service
    if set(service) != {"task_profile_ref"} or not isinstance(pointer, str):
        raise KnowledgeContractError(f"部署任务 {service_name} 只能保存 task_profile_ref")
    profile = require_mapping(
        resolve_json_pointer(
            {"fixed_policies": fixed_policies},
            pointer,
            label=f"deployment/services/{service_name}/task_profile_ref",
        ),
        label=f"deployment task profile/{service_name}",
    )
    if service_name == "kb-deletion-once":
        leaves = require_mapping(profile.get("target_profiles"), label="deletion/target_profiles")
        if set(leaves) != {"local", "postgres", "application"}:
            raise KnowledgeContractError("清理任务只允许本地、PostgreSQL 和应用三个配置")
        postgres = require_mapping(leaves["postgres"], label="deletion/postgres")
        return {**profile, **postgres}
    return profile


def _positive_integer(value: Any, *, label: str, allow_zero: bool = False) -> int:
    """读取不接受布尔值的有界算术整数。"""

    minimum = 0 if allow_zero else 1
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise KnowledgeContractError(f"{label} 必须是{'非负' if allow_zero else '正'}整数")
    return int(value)


def _validate_query_budget(fixed_policies: Mapping[str, Any]) -> None:
    """核对机器规范与唯一运行资源值等同，阶段预算不能扩大原总截止。"""

    resources = require_mapping(fixed_policies.get("query_resources"), label="fixed_policies/query_resources")
    for key, expected in KNOWLEDGE_QUERY_RESOURCE_POLICY_V1.items():
        if type(resources.get(key)) is not int or resources[key] != expected:
            raise KnowledgeContractError(f"query_resources/{key} 与运行资源策略不一致")
    total = _positive_integer(
        resources.get("total_deadline_milliseconds"),
        label="query_resources/total_deadline_milliseconds",
    )
    stage_values = [
        _positive_integer(value, label=f"query_resources/{key}")
        for key, value in resources.items()
        if key.endswith("_milliseconds") and key not in {"total_deadline_milliseconds", "queue_wait_milliseconds"}
    ]
    if not stage_values:
        raise KnowledgeContractError("query_resources 必须声明至少一个阶段预算")
    if sum(stage_values) > total:
        raise KnowledgeContractError("查询阶段预算总和超过 total_deadline_milliseconds")


def _validate_embedding_relation(root: Mapping[str, Any], fixed_policies: Mapping[str, Any]) -> None:
    """从候选组件关系推导嵌入维度/精度，并与 Qdrant 稠密向量配置一致。"""

    components = require_mapping(root.get("components"), label="components")
    deployment = require_mapping(fixed_policies.get("deployment"), label="fixed_policies/deployment")
    services = require_mapping(deployment.get("services"), label="deployment/services")
    inferred_dimensions: set[int] = set()
    inferred_dtypes: set[str] = set()
    for service_name, raw_service in services.items():
        service = _resolve_service_profile(fixed_policies, service_name, raw_service)
        component_ids = service.get("component_ids")
        if component_ids is None:
            continue
        for component_id in require_sequence(component_ids, label=f"deployment/services/{service_name}/component_ids"):
            component = require_mapping(components.get(component_id), label=f"components/{component_id}")
            parameters = component.get("fixed_parameters")
            if not isinstance(parameters, dict):
                continue
            dimension = parameters.get("dimension")
            if dimension is not None:
                inferred_dimensions.add(
                    _positive_integer(dimension, label=f"components/{component_id}/fixed_parameters/dimension")
                )
            dtype = parameters.get("dtype")
            if isinstance(dtype, str) and dtype:
                inferred_dtypes.add(dtype)
    if len(inferred_dimensions) != 1:
        raise KnowledgeContractError("嵌入服务候选未形成唯一 dimension")
    if len(inferred_dtypes) != 1:
        raise KnowledgeContractError("嵌入模型与运行时未形成唯一 dtype")
    retrieval = require_mapping(fixed_policies.get("retrieval"), label="fixed_policies/retrieval")
    qdrant = require_mapping(retrieval.get("qdrant"), label="retrieval/qdrant")
    dense = require_mapping(qdrant.get("dense_vector"), label="retrieval/qdrant/dense_vector")
    qdrant_dimension = _positive_integer(dense.get("dimension"), label="retrieval/qdrant/dense_vector/dimension")
    if inferred_dimensions != {qdrant_dimension}:
        raise KnowledgeContractError("嵌入模型维度与 Qdrant dense_vector.dimension 不一致")


def _validate_networks(fixed_policies: Mapping[str, Any]) -> None:
    """从登记网络、服务和任务附加地址双向闭合拓扑，并拒绝重叠子网与宿主端口。

    知识库网络不得含无服务声明的成员；已有应用网络可含外部应用拥有的成员，
    但本候选拥有的服务在任何网络上的挂接都必须明确声明，不维护服务名例外表。
    """

    deployment = require_mapping(fixed_policies.get("deployment"), label="fixed_policies/deployment")
    if deployment.get("no_host_ports") is not True:
        raise KnowledgeContractError("deployment/no_host_ports 必须为 true")
    networks = require_mapping(deployment.get("networks"), label="deployment/networks")
    services = require_mapping(deployment.get("services"), label="deployment/services")
    network_groups: dict[str, set[str]] = {}
    for field in ("approved_network_ids", "existing_application_network_ids"):
        values = tuple(
            require_nonempty_string(item, label=f"deployment/{field}")
            for item in require_sequence(deployment.get(field), label=f"deployment/{field}")
        )
        if len(values) != len(set(values)):
            raise KnowledgeContractError(f"deployment/{field} 含重复网络")
        network_groups[field] = set(values)
    owned = network_groups["approved_network_ids"]
    inherited = network_groups["existing_application_network_ids"]
    if owned & inherited or owned | inherited != set(networks):
        raise KnowledgeContractError("部署网络必须由知识库网络和已有应用网络无重叠地完整登记")
    member_by_pair: dict[tuple[str, str], ipaddress.IPv4Address | ipaddress.IPv6Address] = {}
    address_owner: dict[ipaddress.IPv4Address | ipaddress.IPv6Address, tuple[str, str]] = {}
    subnet_by_name: dict[str, ipaddress.IPv4Network | ipaddress.IPv6Network] = {}
    for network_name, raw_network in networks.items():
        network_record = require_mapping(raw_network, label=f"deployment/networks/{network_name}")
        if type(network_record.get("internal")) is not bool:
            raise KnowledgeContractError(f"网络 {network_name} 的 internal 必须为 JSON 布尔值")
        try:
            subnet = ipaddress.ip_network(
                require_nonempty_string(network_record.get("subnet"), label=f"{network_name}/subnet"), strict=True,
            )
            gateway = ipaddress.ip_address(
                require_nonempty_string(network_record.get("gateway"), label=f"{network_name}/gateway")
            )
        except ValueError as exc:
            raise KnowledgeContractError(f"网络 {network_name} 的子网或网关非法") from exc
        if gateway not in subnet or gateway in {subnet.network_address, subnet.broadcast_address}:
            raise KnowledgeContractError(f"网络 {network_name} 的网关不在可用地址范围")
        for previous_name, previous_subnet in subnet_by_name.items():
            if subnet.version == previous_subnet.version and subnet.overlaps(previous_subnet):
                raise KnowledgeContractError(f"部署网络子网重叠: {previous_name} 与 {network_name}")
        subnet_by_name[network_name] = subnet
        members = require_mapping(network_record.get("members"), label=f"deployment/networks/{network_name}/members")
        for service_name, raw_address in members.items():
            if network_name in owned and service_name not in services:
                raise KnowledgeContractError(f"知识库网络 {network_name} 含未登记服务: {service_name}")
            try:
                address = ipaddress.ip_address(
                    require_nonempty_string(raw_address, label=f"{network_name}/members/{service_name}")
                )
            except ValueError as exc:
                raise KnowledgeContractError(f"网络 {network_name} 的成员地址非法: {service_name}") from exc
            if address not in subnet or address in {subnet.network_address, subnet.broadcast_address, gateway}:
                raise KnowledgeContractError(f"网络 {network_name} 的成员地址越界或占用保留地址: {service_name}")
            previous = address_owner.setdefault(address, (network_name, service_name))
            if previous != (network_name, service_name):
                raise KnowledgeContractError(f"网络地址被重复分配: {address}")
            member_by_pair[(network_name, service_name)] = address

    empty_port_values: tuple[object, ...] = (None, False, [], {})
    declared_pairs: set[tuple[str, str]] = set()
    for service_name, raw_service in services.items():
        service = _resolve_service_profile(fixed_policies, service_name, raw_service)
        label = f"deployment/services/{service_name}"
        declared = [
            require_nonempty_string(item, label=f"{label}/network_addresses")
            for item in require_sequence(service.get("network_addresses"), label=f"{label}/network_addresses")
        ]
        if not declared or len(declared) != len(set(declared)) or ("none" in declared and len(declared) != 1):
            raise KnowledgeContractError(f"服务 {service_name} 的基础网络必须无重复，none 只能单独声明")
        if "network_addresses_by_task" in service:
            by_task = require_mapping(service["network_addresses_by_task"], label=f"{label}/network_addresses_by_task")
            for task, address in by_task.items():
                require_nonempty_string(task, label=f"{label}/network_addresses_by_task key")
                declared.append(require_nonempty_string(address, label=f"{label}/network_addresses_by_task/{task}"))
        for declaration in declared:
            match = _NETWORK_ADDRESS.fullmatch(declaration)
            if match is None:
                if declaration == "none":
                    continue
                raise KnowledgeContractError(f"服务 {service_name} 的网络声明格式非法: {declaration}")
            network_name, raw_address = match.groups()
            if network_name not in subnet_by_name:
                raise KnowledgeContractError(f"服务 {service_name} 引用不存在网络: {network_name}")
            try:
                address = ipaddress.ip_address(raw_address)
            except ValueError as exc:
                raise KnowledgeContractError(f"服务 {service_name} 的成员地址非法: {declaration}") from exc
            if member_by_pair.get((network_name, service_name)) != address:
                raise KnowledgeContractError(f"服务 {service_name} 的网络地址与成员表不一致: {declaration}")
            declared_pairs.add((network_name, service_name))
        for forbidden_field in ("host_port", "host_ports", "published_port", "published_ports"):
            if not any(
                json_values_equal_exact_type(service.get(forbidden_field), empty) for empty in empty_port_values
            ):
                raise KnowledgeContractError(f"服务 {service_name} 禁止声明 {forbidden_field}")
    for network_name, service_name in member_by_pair:
        if service_name in services and (network_name, service_name) not in declared_pairs:
            raise KnowledgeContractError(f"服务 {service_name} 在网络 {network_name} 存在未声明挂接")


def _validate_storage(root: Mapping[str, Any], fixed_policies: Mapping[str, Any]) -> None:
    """复算项目配额、全局保留字节、inode 余量与空闲容量阈值顺序。"""

    profile = require_candidate_naming_profile(root.get("document_version"))
    storage = require_mapping(fixed_policies.get("storage"), label="fixed_policies/storage")
    quotas = require_sequence(storage.get("project_quotas"), label="storage/project_quotas")
    project_ids: set[int] = set()
    paths: set[str] = set()
    quota_by_path: dict[str, Mapping[str, Any]] = {}
    total_bytes = 0
    total_inodes = 0
    for index, raw_quota in enumerate(quotas):
        quota = require_mapping(raw_quota, label=f"storage/project_quotas/{index}")
        project_id = _positive_integer(quota.get("project_id"), label=f"storage/project_quotas/{index}/project_id")
        path = quota.get("path")
        if not isinstance(path, str) or not path.startswith("/"):
            raise KnowledgeContractError(f"storage/project_quotas/{index}/path 必须是绝对 POSIX 路径")
        if project_id in project_ids or path in paths:
            raise KnowledgeContractError("storage/project_quotas 包含重复项目 ID 或路径")
        project_ids.add(project_id)
        paths.add(path)
        quota_by_path[path] = quota
        gib = _positive_integer(quota.get("hard_limit_gib"), label=f"storage/project_quotas/{index}/hard_limit_gib")
        byte_limit = _positive_integer(
            quota.get("hard_limit_bytes"), label=f"storage/project_quotas/{index}/hard_limit_bytes"
        )
        kib_blocks = _positive_integer(
            quota.get("hard_limit_1k"), label=f"storage/project_quotas/{index}/hard_limit_1k"
        )
        if byte_limit != gib * _GIB or kib_blocks * 1024 != byte_limit:
            raise KnowledgeContractError(f"storage/project_quotas/{index} 的 GiB/bytes/1KiB 算术不一致")
        total_bytes += byte_limit
        total_inodes += _positive_integer(
            quota.get("hard_inode_limit"),
            label=f"storage/project_quotas/{index}/hard_inode_limit",
        )

    aggregate_gib = _positive_integer(
        storage.get("aggregate_usage_limit_gib"), label="storage/aggregate_usage_limit_gib"
    )
    if total_bytes != aggregate_gib * _GIB:
        raise KnowledgeContractError("项目配额总和与 aggregate_usage_limit_gib 不一致")
    capacity = _positive_integer(storage.get("minimum_capacity_gib"), label="storage/minimum_capacity_gib")
    reserve = _positive_integer(storage.get("minimum_reserve_gib"), label="storage/minimum_reserve_gib")
    initial_free = _positive_integer(storage.get("minimum_initial_free_gib"), label="storage/minimum_initial_free_gib")
    if capacity - aggregate_gib < reserve or initial_free < aggregate_gib:
        raise KnowledgeContractError("存储容量不足以完整覆盖项目配额与全局保留空间")

    thresholds = require_mapping(
        storage.get("free_space_thresholds_gib"),
        label="storage/free_space_thresholds_gib",
    )
    levels = [
        _positive_integer(value, label=f"storage/free_space_thresholds_gib/{key}")
        for key, value in thresholds.items()
    ]
    if levels != sorted(levels, reverse=True) or len(levels) != len(set(levels)):
        raise KnowledgeContractError("存储空闲容量阈值必须按对象顺序严格递减")

    inode = require_mapping(storage.get("inode_capacity"), label="storage/inode_capacity")
    declared_inode_sum = _positive_integer(
        inode.get("formal_hard_limit_sum"), label="storage/inode_capacity/formal_hard_limit_sum"
    )
    total_inode_capacity = _positive_integer(inode.get("minimum_total"), label="storage/inode_capacity/minimum_total")
    inode_reserve = _positive_integer(
        inode.get("minimum_unassigned_reserve"), label="storage/inode_capacity/minimum_unassigned_reserve"
    )
    if total_inodes != declared_inode_sum or total_inode_capacity - declared_inode_sum < inode_reserve:
        raise KnowledgeContractError("inode 项目硬限总和或未分配保留量不完整覆盖")

    import_processing = require_mapping(
        fixed_policies.get(profile.import_processing_policy_key),
        label=f"fixed_policies/{profile.import_processing_policy_key}",
    )
    capacity_policy = require_mapping(
        import_processing.get("capacity"),
        label=f"{profile.import_processing_policy_key}/capacity",
    )
    inbox_quota = quota_by_path.get(str(KNOWLEDGE_INBOX_ROOT_PATH))
    if inbox_quota is None:
        raise KnowledgeContractError("存储项目配额缺少唯一 inbox 路径")
    inbox_quota_bytes = _positive_integer(
        capacity_policy.get("inbox_project_quota_bytes"),
        label=f"{profile.import_processing_policy_key}/capacity/inbox_project_quota_bytes",
    )
    if inbox_quota_bytes != inbox_quota.get("hard_limit_bytes"):
        raise KnowledgeContractError("资料导入收件箱配额必须逐字等于存储项目配额")
    package_bytes = _positive_integer(
        import_processing.get("maximum_package_bytes"),
        label=f"{profile.import_processing_policy_key}/maximum_package_bytes",
    )
    headroom_bytes = _positive_integer(
        capacity_policy.get("inbox_project_reserve_bytes"),
        label=f"{profile.import_processing_policy_key}/capacity/inbox_project_reserve_bytes",
    )
    if package_bytes + headroom_bytes != inbox_quota_bytes:
        raise KnowledgeContractError("对象包上限与 inbox 非对象余量之和必须等于项目配额")
    if import_processing.get("maximum_package_bytes_scope_code") != "object_bytes_sum":
        raise KnowledgeContractError("maximum_package_bytes 必须只度量对象字节合计")
    usage_codes = set(
        require_sequence(
            capacity_policy.get("inbox_physical_usage_codes"),
            label=f"{profile.import_processing_policy_key}/capacity/inbox_physical_usage_codes",
        )
    )
    if usage_codes != {
        "directory_allocation_bytes",
        "manifest_bytes",
        "object_bytes",
        profile.inbox_result_record_usage_code,
    }:
        raise KnowledgeContractError("inbox 物理用量必须覆盖对象、清单、任务结果记录和目录分配")
    active = require_mapping(
        capacity_policy.get("active_package_processing"),
        label=f"{profile.import_processing_policy_key}/capacity/active_package_processing",
    )
    if not json_values_equal_exact_type(active.get("limit"), 2):
        raise KnowledgeContractError("宿主同时最多处理两个独立导入包")
    if (
        active.get("authoritative_state_code") != "kb_catalog_import_package_row"
        or active.get("active_state_code") != "processing"
        or list(active.get("processing_stage_codes", ()))
        != ["identity_check", "malware_scan", "parse", "content_scan", "catalog_commit"]
        or active.get("claim_function") != profile.import_claim_function
        or active.get("internal_claim_function") != profile.internal_import_claim_function
        or active.get("claim_code") != profile.import_claim_code
        or active.get("unique_constraint_code") != "per_package_processing_claim_unique"
        or active.get("operation_outbox_role_code") != profile.operation_outbox_role_code
    ):
        raise KnowledgeContractError("导入并发权威必须只落在 import_package 的 processing 状态和五个处理阶段")
    concurrency_fields = tuple(
        require_sequence(
            active.get("table_concurrency_fields"),
            label=f"{profile.import_processing_policy_key}/capacity/active_package_processing/table_concurrency_fields",
        )
    )
    if concurrency_fields != (
        "processing_revision",
        profile.processing_claim_expires_at_field,
        profile.processing_claim_ref_field,
        "processing_last_heartbeat_at",
    ):
        raise KnowledgeContractError("import_package 必须自行保存修订号、租约和心跳，不能借用 operation/outbox")
    busy = require_mapping(
        capacity_policy.get("inbox_busy_outcome"),
        label=f"{profile.import_processing_policy_key}/capacity/inbox_busy_outcome",
    )
    if (
        busy.get("operation_status") != "failed_retryable"
        or busy.get("reason_code") != profile.inbox_busy_reason_code
        or busy.get("side_effect_code") != "no_package_directory_catalog_or_event"
        or busy.get("retry_code") != "new_operation_ref_after_cleanup"
    ):
        raise KnowledgeContractError("第二个 inbox 包必须无副作用地失败并以新操作重试")
    if busy.get("reason_code") not in require_sequence(
        import_processing.get("result_codes"),
        label=f"{profile.import_processing_policy_key}/result_codes",
    ):
        raise KnowledgeContractError("资料导入收件箱忙失败码必须进入导入处理结果码固定集合")


def validate_candidate_relations(root: Mapping[str, Any]) -> None:
    """执行不依赖批准常量镜像的跨策略关系算法。

    参数:
        root（Mapping[str, Any]）表示需要复算检索、资源、应用和开发评测关系的完整候选锁对象。
    """

    fixed_policies = require_mapping(root.get("fixed_policies"), label="fixed_policies")
    _validate_query_budget(fixed_policies)
    _validate_embedding_relation(root, fixed_policies)
    _validate_networks(fixed_policies)
    _validate_storage(root, fixed_policies)
    validate_application_relations(root)
    validate_version_evaluation(root, fixed_policies)
    validate_implementation_contracts(root, fixed_policies)
