"""验证父工作容器只能使用候选锁定的正式或隔离联调服务端点。"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import replace

import pytest

from agent_contracts.deployment.knowledge_network import KnowledgeNetworkPlanV3
from agent_contracts.knowledge.primitives import KnowledgeContractError, canonical_json_bytes_v1
from knowledge_base.adapters.execution import knowledge_service_endpoints_runtime as runtime
from knowledge_base.domain.execution.service_endpoints import (
    KnowledgeServiceEndpointProfileV1,
    KnowledgeServiceEndpointsV1,
    endpoint_profile_identity_json_object_v1,
    endpoint_profile_identity_sha256_v1,
    resolve_knowledge_service_endpoints_v1,
)
from knowledge_base.domain.governance.sftp_binding import access_change_network_address_v1
from tests.unit.knowledge_base.execution._knowledge_service_endpoints_test_support import _DIGEST, _task_input


def test_installation_plan_is_sealed_and_cannot_mix_another_instances_addresses() -> None:
    """beta 与工作台使用任意批准私网，密封后不能只替换其中一张网或上游地址。"""
    endpoints = KnowledgeServiceEndpointsV1(
        KnowledgeNetworkPlanV3("172.29.11.0/24", "172.29.12.0/24", "172.29.13.0/24", 25435),
        "lyraflock-beta-data", "lyraflock-beta-embedding",
    )
    document = endpoints.to_json_object()
    assert "profile" not in document
    assert KnowledgeServiceEndpointsV1.from_json_object(document) == endpoints
    assert endpoints.postgres_hostaddr == "172.29.11.50"
    assert endpoints.tei_url == "http://172.29.12.30:80/embed"
    assert endpoints.application_network_plan == ("172.29.13.0/24", "172.29.13.1", "172.29.13.70")
    addresses = tuple(f"{network}:{address}" for network, address in endpoints.parent_network_addresses)
    assert resolve_knowledge_service_endpoints_v1(addresses, expected=endpoints) == endpoints
    with pytest.raises(ValueError, match="binding changed"):
        resolve_knowledge_service_endpoints_v1(
            (addresses[0], "lyraflock-beta-embedding:172.29.22.40"), expected=endpoints
        )
    postgres = document["postgres"]
    assert isinstance(postgres, dict)
    postgres["hostaddr"] = "172.29.21.50"
    with pytest.raises(ValueError, match="binding invalid"):
        KnowledgeServiceEndpointsV1.from_json_object(document)


@pytest.mark.parametrize("changes", [
    {"embedding_subnet": "172.29.11.0/24"}, {"data_subnet": "8.8.8.0/24"},
    {"data_subnet": "172.29.11.0/25"}, {"data_subnet": "172.29.11.1/24"},
    {"postgres_admin_port": True}, {"postgres_admin_port": 543},
])
def test_installation_plan_rejects_overlap_public_networks_and_ambiguous_ports(changes: dict[str, object]) -> None:
    """网络与回环端口在安装产生任何资源前完成严格校验。"""
    value = {"data_subnet": "172.29.11.0/24", "embedding_subnet": "172.29.12.0/24",
             "application_subnet": "172.29.13.0/24", "postgres_admin_port": None, **changes}
    with pytest.raises(ValueError):
        KnowledgeNetworkPlanV3.from_object(value)


@pytest.mark.parametrize(
    ("networks", "profile", "postgres", "qdrant", "tei"),
    [
        (
            ("knowledge_data:172.30.1.40", "knowledge_embedding:172.30.2.40"),
            KnowledgeServiceEndpointProfileV1.PRODUCTION,
            "172.30.1.50",
            "http://172.30.1.30:6333",
            "http://172.30.2.30:80/embed",
        ),
        (
            ("knowledge_data:172.28.241.40", "knowledge_embedding:172.28.242.40"),
            KnowledgeServiceEndpointProfileV1.REMOTE_INTEGRATION,
            "172.28.241.50",
            "http://172.28.241.30:6333",
            "http://172.28.242.30:80/embed",
        ),
    ],
)
def test_candidate_network_addresses_select_one_complete_endpoint_profile(
    networks: tuple[str, str],
    profile: KnowledgeServiceEndpointProfileV1,
    postgres: str,
    qdrant: str,
    tei: str,
) -> None:
    """网络地址只选一次 profile，PG/Qdrant/TEI 不各自维护双份 allowlist。"""

    endpoints = resolve_knowledge_service_endpoints_v1(networks)
    assert endpoints.profile is profile
    assert endpoints.postgres_hostaddr == postgres
    assert endpoints.qdrant_origin == qdrant
    assert endpoints.tei_url == tei


@pytest.mark.parametrize(
    ("profile", "expected"),
    [
        (KnowledgeServiceEndpointProfileV1.PRODUCTION, ("knowledge_backup", "172.30.3.5")),
        (KnowledgeServiceEndpointProfileV1.REMOTE_INTEGRATION, ("knowledge_backup", "172.28.244.5")),
    ],
)
def test_access_change_network_address_follows_deployment_profile(
    profile: KnowledgeServiceEndpointProfileV1,
    expected: tuple[str, str],
) -> None:
    """访问变化发布网络由单一 profile 映射提供，task engine 不复制生产地址。"""

    assert access_change_network_address_v1(profile) == expected


@pytest.mark.parametrize(
    "networks",
    [
        ("knowledge_data:172.28.241.41", "knowledge_embedding:172.28.242.40"),
        ("knowledge_embedding:172.28.242.40", "knowledge_data:172.28.241.40"),
        ("knowledge_data:172.30.1.40",),
    ],
)
def test_free_or_mixed_service_addresses_are_rejected(networks: tuple[str, ...]) -> None:
    """验证自由地址或混合网络组合不能生成服务端点。"""
    with pytest.raises(ValueError, match="address tuple (unavailable|invalid)"):
        resolve_knowledge_service_endpoints_v1(networks)


def test_parent_reloads_exact_task_bound_endpoint_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证父进程重新读取并校验与当前任务绑定的精确端点记录。"""
    task_input = _task_input()
    endpoints = KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.REMOTE_INTEGRATION)
    payload = runtime.knowledge_service_endpoints_binding_bytes_v1(
        endpoints,
        task_input=task_input,
        worker_profile_digest=_DIGEST,
    )
    monkeypatch.setattr(runtime, "read_worker_runtime_binding_file_v1", lambda _path: payload)

    assert runtime.read_knowledge_service_endpoints_binding_v1(task_input) == endpoints


def test_qdrant_port_change_updates_host_and_rejects_the_previous_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Qdrant 连接地址与 Host 共用端口所有者，端口变更后旧运行绑定不能通过。"""

    task_input = _task_input()
    endpoints = KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.REMOTE_INTEGRATION)
    previous = runtime.knowledge_service_endpoints_binding_bytes_v1(
        endpoints, task_input=task_input, worker_profile_digest=_DIGEST,
    )
    previous_identity = endpoint_profile_identity_sha256_v1(endpoints)
    monkeypatch.setattr(KnowledgeServiceEndpointsV1, "qdrant_port", property(lambda _self: 6334))

    assert endpoints.qdrant_origin == "http://172.28.241.30:6334"
    assert endpoints.qdrant_authority == "kb-qdrant:6334"
    assert endpoint_profile_identity_sha256_v1(endpoints) != previous_identity
    monkeypatch.setattr(runtime, "read_worker_runtime_binding_file_v1", lambda _path: previous)
    with pytest.raises(KnowledgeContractError):
        runtime.read_knowledge_service_endpoints_binding_v1(task_input)

    current = runtime.knowledge_service_endpoints_binding_bytes_v1(
        endpoints, task_input=task_input, worker_profile_digest=_DIGEST,
    )
    monkeypatch.setattr(runtime, "read_worker_runtime_binding_file_v1", lambda _path: current)
    assert runtime.read_knowledge_service_endpoints_binding_v1(task_input) == endpoints


def test_parent_rejects_endpoint_widening_even_with_canonical_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证即使 JSON 编码规范，父进程也拒绝端点范围扩大。"""
    task_input = _task_input()
    payload = runtime.knowledge_service_endpoints_binding_bytes_v1(
        KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.REMOTE_INTEGRATION),
        task_input=task_input,
        worker_profile_digest=_DIGEST,
    )
    document = json.loads(payload)
    assert isinstance(document, Mapping)
    endpoints = document["endpoints"]
    assert isinstance(endpoints, dict)
    qdrant = endpoints["qdrant"]
    assert isinstance(qdrant, dict)
    qdrant["origin"] = "http://172.28.241.99:6333"
    modified_document = canonical_json_bytes_v1(document)
    monkeypatch.setattr(
        runtime,
        "read_worker_runtime_binding_file_v1",
        lambda _path: modified_document,
    )

    with pytest.raises(KnowledgeContractError, match="endpoint profile invalid"):
        runtime.read_knowledge_service_endpoints_binding_v1(task_input)


def test_control_endpoint_record_rebinds_complete_context_and_closed_addresses() -> None:
    """控制连接拒绝另一调用或自由地址，即使顶层和字段均为规范 JSON。"""
    from tests.unit.knowledge_base.governance._kbctl_runtime_test_support import _production_identity

    context, _baseline = _production_identity()
    endpoints = KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.REMOTE_INTEGRATION)
    payload = runtime.control_service_endpoints_binding_bytes_v1(endpoints, context=context)
    assert runtime.parse_control_service_endpoints_binding_v1(payload, context=context) == endpoints
    other_context = replace(context, caller_uid=context.caller_uid + 1)
    with pytest.raises(KnowledgeContractError, match="binding replaced"):
        runtime.parse_control_service_endpoints_binding_v1(payload, context=other_context)
    document = json.loads(payload)
    document["endpoints"]["postgres"]["hostaddr"] = "172.28.241.99"
    with pytest.raises(KnowledgeContractError, match="binding replaced|endpoint profile invalid"):
        runtime.parse_control_service_endpoints_binding_v1(canonical_json_bytes_v1(document), context=context)
    document = json.loads(payload)
    document["extra"] = "ignored"
    with pytest.raises(KnowledgeContractError, match="binding replaced|endpoint profile invalid"):
        runtime.parse_control_service_endpoints_binding_v1(canonical_json_bytes_v1(document), context=context)


def test_control_composition_binds_all_database_consumers(monkeypatch: pytest.MonkeyPatch) -> None:
    """控制仓储、扫描对账、迁移和构建收尾均消费同次已重绑的端点对象。"""
    from knowledge_base import composition
    from knowledge_base.adapters.execution import linux_launcher
    from knowledge_base.domain.foundation import version as version_contract
    from tests.unit.knowledge_base.governance._kbctl_runtime_test_support import _production_identity

    context, baseline = _production_identity()
    monkeypatch.setattr(
        version_contract, "selected_knowledge_base_contract_version_v1", lambda: baseline.document_version,
    )
    endpoints = KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.REMOTE_INTEGRATION)
    payload = runtime.control_service_endpoints_binding_bytes_v1(endpoints, context=context)
    monkeypatch.setattr(composition, "_load_control_runtime_identity_v1", lambda: (context, baseline))
    monkeypatch.setattr(linux_launcher.PosixLauncherContextReaderV1, "read_service_endpoints", lambda _self: payload)
    factory = composition.build_kbctl_application_factory_v1()
    from knowledge_base.adapters.postgres.build_attempts import PostgresBuildAttemptCompletion
    from knowledge_base.adapters.postgres.build_finalization import PostgresBuildFinalizationReader
    from knowledge_base.adapters.postgres.control import PostgresControlOperationRepository
    from knowledge_base.adapters.postgres.outbox import PostgresOutboxTaskRepository
    from knowledge_base.application.build.finalization import KnowledgeBuildFinalizationServiceV1
    from knowledge_base.application.build.operation_runner import KnowledgeVersionBuildProcessingServiceV1
    from knowledge_base.application.control.internal_tasks import KnowledgeInternalControlService
    from knowledge_base.application.control.operations import KnowledgeControlService
    from knowledge_base.application.control.outbox_scheduler import InternalControlScheduler

    control = factory.build_control()
    assert isinstance(control, KnowledgeControlService)
    assert isinstance(control._repository, PostgresControlOperationRepository)
    assert control._repository._endpoints == endpoints  # noqa: SLF001
    internal = factory.build_internal_control()
    assert isinstance(internal, KnowledgeInternalControlService)
    assert isinstance(internal._scheduler, InternalControlScheduler)
    assert isinstance(internal._scheduler._repository, PostgresOutboxTaskRepository)
    assert internal._scheduler._repository._endpoints is control._repository._endpoints  # noqa: SLF001
    processor = composition.build_production_knowledge_version_build_processor_v1()
    assert isinstance(processor, KnowledgeVersionBuildProcessingServiceV1)
    assert isinstance(processor._status_reader, PostgresControlOperationRepository)
    assert isinstance(processor._finalizer, KnowledgeBuildFinalizationServiceV1)
    assert isinstance(processor._finalizer._reader, PostgresBuildFinalizationReader)
    assert isinstance(processor._finalizer._completion, PostgresBuildAttemptCompletion)
    assert processor._status_reader._endpoints == endpoints  # noqa: SLF001
    assert processor._finalizer._reader._endpoints == endpoints  # noqa: SLF001
    assert processor._finalizer._completion._endpoints == endpoints  # noqa: SLF001


def test_missing_control_endpoint_binding_fails_before_control_repository(monkeypatch: pytest.MonkeyPatch) -> None:
    """缺少固定端点文件时不能退回生产 DNS 或创建控制仓储。"""
    from knowledge_base import composition
    from knowledge_base.adapters.execution import linux_launcher
    from knowledge_base.domain.execution.local_launcher import LocalLauncherFailure
    from tests.unit.knowledge_base.governance._kbctl_runtime_test_support import _production_identity

    monkeypatch.setattr(composition, "_load_control_runtime_identity_v1", _production_identity)

    def missing(_self: object) -> bytes:
        raise OSError("missing binding")

    monkeypatch.setattr(linux_launcher.PosixLauncherContextReaderV1, "read_service_endpoints", missing)
    with pytest.raises(LocalLauncherFailure, match="launcher_binding_unavailable"):
        composition.build_kbctl_application_factory_v1().build_control()


def test_control_and_outbox_forward_endpoint_to_actual_connection_boundary(monkeypatch: pytest.MonkeyPatch) -> None:
    """仓储实际读和任务领取都把同端点交给唯一连接工厂。"""
    import asyncio

    from knowledge_base.adapters.postgres import control, outbox
    from knowledge_base.domain.governance.outbox import OutboxClaimActionV1, OutboxTaskTypeV1

    endpoints = KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.REMOTE_INTEGRATION)
    calls: list[KnowledgeServiceEndpointsV1] = []

    class ObservedConnection:
        """进入连接边界即中断，确保用例没有创建数据库资源。"""

        async def __aenter__(self) -> None:
            raise RuntimeError("connection observed")

        async def __aexit__(self, *_args: object) -> None:
            return None

    def observed(
        _profile: object,
        *,
        endpoints: KnowledgeServiceEndpointsV1,
        host_control: object | None = None,
    ) -> ObservedConnection:
        assert host_control is None
        calls.append(endpoints)
        return ObservedConnection()

    monkeypatch.setattr(control, "open_postgres_async_transaction_connection", observed)
    monkeypatch.setattr(outbox, "open_postgres_async_transaction_connection", observed)
    with pytest.raises(RuntimeError, match="connection observed"):
        asyncio.run(control.PostgresControlOperationRepository(endpoints=endpoints).read_operation_status("unused"))
    with pytest.raises(RuntimeError, match="connection observed"):
        asyncio.run(outbox.PostgresOutboxTaskRepository(endpoints=endpoints).claim_next(
            OutboxTaskTypeV1.QDRANT_CONTROL, action=OutboxClaimActionV1.CLAIM_NEXT,
        ))
    assert calls == [endpoints, endpoints]


def test_endpoint_identity_projects_evaluation_and_postgres_deletion_routes() -> None:
    """评测与数据库删除地址必须直接进入端点身份，而不能只存在于运行时属性中。"""

    endpoints = KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.REMOTE_INTEGRATION)
    identity = endpoint_profile_identity_json_object_v1(endpoints)

    assert identity["evaluation_network_addresses"] == [
        {"network": "knowledge_data", "address": "172.28.241.70"},
        {"network": "knowledge_embedding", "address": "172.28.242.50"},
    ]
    assert identity["candidate_query_network_addresses"] == [
        {"network": "knowledge_data", "address": "172.28.241.21"},
        {"network": "knowledge_embedding", "address": "172.28.242.21"},
    ]
    candidate_data = endpoints.candidate_query_network_addresses_v1[0][1] + "/32"
    assert [(database, role) for database, role, source in endpoints.postgres_hba_source_bindings
            if source == candidate_data] == [("knowledge_base", "kb_query_reader")]
    assert identity["postgres_deletion_network_address"] == {
        "network": "knowledge_data",
        "address": "172.28.241.82",
    }


@pytest.mark.parametrize(
    ("attribute", "replacement"),
    [
        (
            "candidate_query_network_addresses_v1",
            (("knowledge_data", "172.28.241.22"), ("knowledge_embedding", "172.28.242.22")),
        ),
        (
            "evaluation_network_addresses_v1",
            (("knowledge_data", "172.28.241.71"), ("knowledge_embedding", "172.28.242.51")),
        ),
        ("postgres_deletion_network_address", ("knowledge_data", "172.28.241.83")),
    ],
)
def test_endpoint_identity_digest_changes_with_every_non_runtime_route(
    monkeypatch: pytest.MonkeyPatch,
    attribute: str,
    replacement: object,
) -> None:
    """任一独立运行路由变化都必须改变身份摘要，避免路由换绑后仍沿用旧身份。"""

    endpoints = KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.REMOTE_INTEGRATION)
    original_digest = endpoint_profile_identity_sha256_v1(endpoints)
    monkeypatch.setattr(
        KnowledgeServiceEndpointsV1,
        attribute,
        property(lambda _self: replacement),
    )

    assert endpoint_profile_identity_sha256_v1(endpoints) != original_digest
