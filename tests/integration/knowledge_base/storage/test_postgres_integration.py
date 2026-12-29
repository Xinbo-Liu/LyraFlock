"""在显式 PostgreSQL 18 空库验证建库基线、最小权限边界和共享首次安装 fixture。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, nullcontext
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from queue import Queue
from typing import Any, Literal, cast

import pytest

from agent_contracts.knowledge.context import (
    CurrentUserAccessSnapshotV1,
    KnowledgeAudienceKind,
    KnowledgeCallerDeadlineV1,
    KnowledgeScopeV1,
)
from agent_contracts.knowledge.documents import DocumentSourceChoice, normalized_document_name
from agent_contracts.knowledge.evidence import ByteRangeV1, KnowledgeContentBindingV1, KnowledgeFinalizationBasisV1
from agent_contracts.knowledge.maintenance import ApplicationPostgresDeletionResultV1
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from agent_contracts.knowledge.purpose import GENERAL_KNOWLEDGE_POLICY_V1
from agent_contracts.knowledge.query_request import (
    KnowledgeQueryBudgetsV1,
    KnowledgeQueryPlan,
    KnowledgeQueryRequest,
    KnowledgeQueryRoute,
)
from agent_contracts.knowledge.reauthorization import (
    CommitRecoveryReauthorizationRequestV1,
    FinalizationReauthorizationRequestV1,
    HistoryReauthorizationRequestV1,
    KnowledgeAclPolicyIdentityV1,
    KnowledgeCommitAuthorizationBindingsV1,
    KnowledgeCommitContentBindingV1,
    KnowledgeHistoricalEvidenceBindingV1,
    KnowledgeHistoricalMaterialBindingV1,
    KnowledgeReauthorizationStatus,
)
from knowledge_base.adapters.postgres.analysis import _AnalysisSession
from knowledge_base.adapters.postgres.build_attempts import _prepare_evidence_batch
from knowledge_base.adapters.postgres.migrations import (
    CatalogDifference,
    PostgresCatalogMismatchError,
    apply_catalog_schema,
    compare_catalog_snapshot,
    locked_catalog_snapshot,
    read_catalog_snapshot,
)
from knowledge_base.adapters.postgres.query import _Session as _QuerySession
from knowledge_base.application.build.vector_index_attempt import (
    _required_relations_digest,
    _unit_identity_digest,
)
from knowledge_base.application.import_processing.claim_processor import _object_result_envelope
from knowledge_base.application.query.reauthorization import reauthorize_query_metadata_v1
from knowledge_base.domain.build.build_attempts import BuildAttemptClaimV1
from knowledge_base.domain.build.build_execution import (
    non_retrievable_segments_bytes_v1,
)
from knowledge_base.domain.build.build_inventory import EvidenceInventoryAccumulatorV2, VectorInventoryAccumulatorV1
from knowledge_base.domain.build.cas_publication import (
    CasPublicationObjectV1,
    cas_publication_collection_digest_v1,
    normalize_cas_publication_objects_v1,
)
from knowledge_base.domain.build.vector_build import BuildAttemptIdentityV1
from knowledge_base.domain.governance.cas_reclaim import CasProducerIdentityV1
from knowledge_base.domain.governance.control import OperationProgressPhaseV1, OperationStatusDetailV1
from knowledge_base.domain.governance.management_access_context import ManagementRoleV1, management_scope_refs_v1
from knowledge_base.domain.governance.outbox import OutboxTaskTypeV1
from knowledge_base.domain.import_processing.imports import ImmutableImportPackageV1
from knowledge_base.domain.query.source_freshness import build_freshness_projection_v1
from knowledge_base.evaluation.preparation import EvaluationPreparationRequestV1
from knowledge_base.ports.document_processing import MalwareScanResultV1, MalwareScanStageV1
from knowledge_base.ports.query import QueryCatalogSessionPort
from tests.integration.knowledge_base.storage.postgres_catalog_test_support import (
    _apply_command,
    _delete_deletion_document,
    _delete_pending_use_chain,
    _delete_registered_space,
    _digest,
    _insert_deletion_document,
    _insert_pending_use_chain,
    _optional_bytes,
    _read_operation,
    _register_space,
    _RegisteredSpace,
    _uuid7,
)
from tests.integration.knowledge_base.storage.postgres_integration_support import (
    _ROLE_DSN_ENV,
    _Pg18Harness,
)
from tests.unit.knowledge_base.import_processing._canonical_result_test_support import _parse_result, _StoredContent
from tests.unit.knowledge_base.import_processing._import_manifest_test_support import (
    _digest_without,
    _minimal_manifest,
)


@pytest.mark.parametrize(
    ("commit_document", "failure_code"),
    [("{}", "catalog_commit_kind_invalid"), ("[]", "catalog_commit_not_object")],
)
def test_catalog_import_completion_compiles_before_rejecting_invalid_commit(
    pg18: _Pg18Harness,
    commit_document: str,
    failure_code: str,
) -> None:
    """首次调用必须完成实际编译，再由原输入校验拒绝无效提交。

    基线安装为跨分片依赖关闭函数正文检查；仅核对目录摘要不足以发现 IF 内 SQL CASE 的语法错误。
    使用既有控制所有者授权，并让预期输入拒绝回滚事务，不写入资料或扩大服务角色权限。
    """
    with (
        pytest.raises(pg18.driver.Error) as captured,
        pg18.connect() as connection,
        connection.transaction(),
        connection.cursor() as cursor,
    ):
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute(
            "SELECT kb_catalog.finish_import_package_processing(%s::jsonb)",
            (commit_document,),
        )
    assert captured.value.sqlstate == "P0001"
    assert captured.value.diag.message_primary == failure_code


@pytest.mark.parametrize(("permitted_use", "accepted"), [
    pytest.param("general_assistance", False, id="scalar-string"),
    pytest.param({"general_assistance": False}, False, id="object-key"),
    pytest.param(None, False, id="null"),
    pytest.param([1, "general_assistance"], False, id="non-string-member"),
    pytest.param([None, "general_assistance"], False, id="null-member"),
    pytest.param(["invalid/context", "general_assistance"], False, id="invalid-purpose"),
    pytest.param(["general_assistance", "z" * 65], False, id="overlong-purpose"),
    pytest.param(["general_assistance"] * 2, False, id="duplicate"),
    pytest.param(["other_context", "general_assistance"], False, id="unsorted"),
    pytest.param([], False, id="empty"),
    pytest.param(["other_context"], False, id="space-purpose-missing"),
    pytest.param(["general_assistance", *[f"use_{index:02}" for index in range(32)]], False, id="too-many"),
    pytest.param(["general_assistance"], True, id="space-purpose"),
    pytest.param(["general_assistance", *[f"use_{index:02}" for index in range(30)], "z" * 64],
                 True, id="maximum-neutral-purposes"),
])
def test_catalog_import_enforces_canonical_rights_uses(
    pg18: _Pg18Harness, registered_space: _RegisteredSpace, permitted_use: object, accepted: bool,
) -> None:
    """目录提交独立验证用途数组；拒绝时不落目录行，合法的其他用途保留原值。

    合法包及解析证据复用导入构造器，仅在数据库边界替换用途和对应清单摘要；
    HTTP 接入仍先执行 Python 清单校验，此处验证目录事务自身的完整性。
    """
    with pg18.connect() as connection, connection.transaction(force_rollback=True), connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute(
            "SELECT access_revision,audience_kind,use_context,statement_timestamp() "
            "FROM kb_control.space_registry WHERE space_ref=%s", (registered_space.space_ref,),
        )
        revision, audience, use_context, observed = cursor.fetchone()
        cursor.execute("SELECT set_config('kb_control.space_ref',%s,true)", (registered_space.space_ref,))
        document = cast(dict[str, Any], _minimal_manifest())
        document["space_ref"] = registered_space.space_ref
        valid_from = (observed - timedelta(days=1)).astimezone(UTC).isoformat(
            timespec="microseconds",
        ).replace("+00:00", "Z")
        valid_until = (observed + timedelta(days=1)).astimezone(UTC).isoformat(
            timespec="microseconds",
        ).replace("+00:00", "Z")
        document["rights_bases"][0].update(valid_from=valid_from, valid_until=valid_until)
        document["rights_declarations"][0].update(space_ref=registered_space.space_ref, rights_expires_at=valid_until)
        document["lineage_declarations"][0].update(space_ref=registered_space.space_ref, effective_at=valid_from)
        policy = document["acl_policies"][0]
        policy.update(space_ref=registered_space.space_ref, effective_at=valid_from, expires_at=valid_until)
        policy["canonical_digest"] = _digest_without(policy, "canonical_digest")
        document["objects"][0]["acl_policy_digest"] = policy["canonical_digest"]
        document["manifest_digest"] = _digest_without(document, "manifest_digest")
        package = ImmutableImportPackageV1.from_canonical_bytes(canonical_json_bytes_v1(document))
        item = package.objects[0]
        content = _StoredContent(b"rights validation material", [], "canonical")
        result = _parse_result(
            package=package, item=item, canonical=content, material=content, material_ref=_uuid7(99104),
        )
        scans = tuple(MalwareScanResultV1(
            stage=stage, input_digest=digest, input_size_bytes=size,
            scanner_identity_digest="sha256:" + "4" * 64,
            malware_signature_operation_identity_digest="sha256:" + "b" * 64,
            signature_inventory_digest="sha256:" + "5" * 64,
            scanner_binding_record_digest="sha256:" + "6" * 64,
            single_postgresql_observed_at=observed,
        ) for stage, digest, size in (
            (MalwareScanStageV1.RAW, item.sha256, item.size_bytes),
            (MalwareScanStageV1.CANONICAL, content.digest, content.size_bytes),
        ))
        operation_ref, claim_ref = _uuid7(99100), _uuid7(99101)
        commit = {
            "commit_kind": "import_package", "space_ref": package.space_ref,
            "import_package_ref": package.package_ref, "operation_ref": operation_ref,
            "processing_claim_ref": claim_ref, "expected_revision": 5,
            "_server_access_revision": revision, "_server_acl_validated": True,
            "_server_audience_kind": audience, "_server_use_context": use_context, "_server_authority": None,
            "acl_policy_validation_bytes": package.acl_validation_envelopes(),
            "object_results": [_object_result_envelope(
                item=item, raw_scan=scans[0], canonical_scan=scans[1], result=result,
                result_ref_factory=iter((_uuid7(99102), _uuid7(99103))).__next__,
            )],
        }
        document["rights_bases"][0]["permitted_use"] = permitted_use
        document.pop("manifest_digest")
        digest_input = canonical_json_bytes_v1(document)
        digest = hashlib.sha256(digest_input).digest()
        document["manifest_digest"] = "sha256:" + digest.hex()
        commit["manifest_digest_input_canonical_bytes_hex"] = digest_input.hex()
        cursor.execute(
            "INSERT INTO kb_control.operation(operation_ref,space_ref,command_type,request_digest,"
            "import_manifest_digest,caller_uid,state) "
            "VALUES(%s,%s,'import_package.accept.v1',%s,%s,10020,'running')",
            (operation_ref, package.space_ref, _digest("canonical-rights-uses"), digest),
        )
        cursor.execute(
            "SELECT kb_control.register_acl_policy_v1(%s,%s,%s::jsonb)",
            (package.space_ref, audience, json.dumps(package.acl_validation_envelopes()[0])),
        )
        cursor.execute("SET LOCAL ROLE kb_catalog_owner")
        cursor.execute(
            "INSERT INTO kb_catalog.import_package(space_ref,import_package_ref,manifest_canonical_bytes,"
            "manifest_digest,producer_identity_source,producer_ref,object_count,total_size_bytes,state,"
            "processing_stage,processing_revision,processing_claim_ref,processing_claim_expires_at,"
            "processing_last_heartbeat_at,processing_operation_ref) "
            "VALUES(%s,%s,%s,%s,%s,%s,1,%s,'processing','catalog_commit',5,%s,"
            "statement_timestamp()+interval '1 minute',statement_timestamp(),%s)",
            (package.space_ref, package.package_ref, canonical_json_bytes_v1(document), digest,
             package.producer_identity_source, package.producer_ref, package.total_size_bytes,
             claim_ref, operation_ref),
        )
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        if accepted:
            cursor.execute("SELECT kb_catalog.finish_import_package_processing(%s::jsonb)", (json.dumps(commit),))
            assert cursor.fetchone()[0]["state"] == "accepted"
        else:
            with pytest.raises(pg18.driver.Error) as captured, connection.transaction():
                cursor.execute("SELECT kb_catalog.finish_import_package_processing(%s::jsonb)", (json.dumps(commit),))
            assert captured.value.sqlstate == "P0001"
            assert captured.value.diag.message_primary == "import_package_rights_basis_invalid"
        cursor.execute("SET LOCAL ROLE kb_catalog_owner")
        cursor.execute(
            "SELECT (SELECT count(*) FROM kb_catalog.source WHERE space_ref=%(space)s),"
            "(SELECT count(*) FROM kb_catalog.source_version WHERE space_ref=%(space)s),"
            "(SELECT count(*) FROM kb_catalog.source_object WHERE space_ref=%(space)s),"
            "(SELECT count(*) FROM kb_catalog.material WHERE space_ref=%(space)s)", {"space": package.space_ref},
        )
        assert cursor.fetchone() == ((1, 1, 1, 1) if accepted else (0, 0, 0, 0))
        cursor.execute("SELECT state FROM kb_catalog.import_package WHERE space_ref=%s", (package.space_ref,))
        assert cursor.fetchone() == (("accepted",) if accepted else ("processing",))
        if accepted:
            cursor.execute(
                "SELECT rights_basis_record->'permitted_use' FROM kb_catalog.source_version WHERE space_ref=%s",
                (package.space_ref,),
            )
            assert cursor.fetchone() == (permitted_use,)


def test_empty_access_change_baseline_needs_no_publication(pg18: _Pg18Harness) -> None:
    """空实例准备不创建虚假任务，且只有真实空集合可报告已追平。"""
    with pg18.connect("control") as connection, connection.transaction(), connection.cursor() as cursor:
        cursor.execute("SELECT kb_control.prepare_access_change_baseline_v1()")
        assert cursor.fetchone() == (0,)
        cursor.execute("SELECT kb_control.access_change_baseline_ready_v1()")
        assert cursor.fetchone() == (True,)


def test_material_access_assignment_uses_typed_adapter_and_persists_numeric_change_details(
    pg18: _Pg18Harness,
    analysis_pg_seed: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """合法版本重绑经真实 control adapter 写入 JSON number 与原请求摘要。"""
    from contextlib import asynccontextmanager

    from knowledge_base.adapters.postgres import control as control_adapter
    from knowledge_base.adapters.postgres.control import PostgresControlOperationRepository
    from knowledge_base.domain.governance.control import (
        AdministrativeCommandRequestV1,
        AdministrativeCommandTypeV1,
        ControlTransactionIsolationV1,
        MaterialAccessAssignPayloadV1,
        parse_canonical_administrative_request_v1,
    )

    seed = analysis_pg_seed
    operation_ref = _uuid7(99012)
    next_policy_version = 2
    with pg18.connect() as connection, connection.transaction(), connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_catalog_owner")
        cursor.execute(
            "SELECT manifest_canonical_bytes FROM kb_catalog.import_package "
            "WHERE space_ref=%s::uuid AND import_package_ref=%s::uuid",
            (seed["space"], seed["package"]),
        )
        package_row = cursor.fetchone()
        assert package_row is not None
        policy = json.loads(bytes(package_row[0]))["acl_policies"][0]
        policy["policy_version"] = next_policy_version
        policy_digest = bytes.fromhex(_digest_without(policy, "canonical_digest")[7:])
        cursor.execute("RESET ROLE")
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute(
            "INSERT INTO kb_control.acl_policy "
            "(schema_version,space_ref,acl_policy_ref,policy_version,policy_kind,"
            "allow_user_account_refs,allow_department_refs,allow_position_refs,"
            "deny_user_account_refs,deny_department_refs,deny_position_refs,required_scope_refs,"
            "effective_at,expires_at,canonical_digest) "
            "SELECT schema_version,space_ref,acl_policy_ref,%s,policy_kind,"
            "allow_user_account_refs,allow_department_refs,allow_position_refs,"
            "deny_user_account_refs,deny_department_refs,deny_position_refs,required_scope_refs,"
            "effective_at,expires_at,%s "
            "FROM kb_control.acl_policy "
            "WHERE space_ref=%s::uuid AND acl_policy_ref=%s::uuid AND policy_version=1",
            (next_policy_version, policy_digest, seed["space"], seed["policy"]),
        )
        assert cursor.rowcount == 1

    original_request = AdministrativeCommandRequestV1(
        operation_ref=operation_ref,
        command_type=AdministrativeCommandTypeV1.MATERIAL_ACCESS_ASSIGN,
        space_ref=seed["space"],
        expected_access_revision=1,
        payload=MaterialAccessAssignPayloadV1(
            material_ref=seed["materials"][0],
            acl_policy_ref=seed["policy"],
            acl_policy_version=next_policy_version,
        ),
    )
    original_canonical_bytes = original_request.canonical_bytes
    request = parse_canonical_administrative_request_v1(original_canonical_bytes)
    assert request.canonical_bytes == original_canonical_bytes
    assert request.request_digest == original_request.request_digest
    assert isinstance(request.payload, MaterialAccessAssignPayloadV1)
    assert request.payload.acl_policy_version == next_policy_version

    class AsyncPg18Connection:
        """适配真实 psycopg 同步连接的 async cursor/transaction 外形。"""

        def __init__(self, connection: Any) -> None:
            self.connection = connection

        @asynccontextmanager
        async def transaction(self) -> AsyncIterator[None]:
            with self.connection.transaction():
                yield

        @asynccontextmanager
        async def cursor(self) -> AsyncIterator[_AsyncRealPgCursor]:
            with self.connection.cursor() as cursor:
                yield _AsyncRealPgCursor(cursor)

    @asynccontextmanager
    async def open_control_connection(*_args: object, **_kwargs: object) -> AsyncIterator[AsyncPg18Connection]:
        with pg18.connect("control") as connection:
            yield AsyncPg18Connection(connection)

    monkeypatch.setattr(control_adapter, "open_postgres_async_transaction_connection", open_control_connection)
    repository = PostgresControlOperationRepository()

    async def apply_request() -> Any:
        async with repository.transaction(ControlTransactionIsolationV1.READ_COMMITTED) as transaction:
            return await transaction.apply_administrative_command(
                request,
                caller_uid=10031,
                verified_backup_inventories=None,
            )

    first_operation = asyncio.run(apply_request())
    operation = asyncio.run(apply_request())
    assert operation.status.operation_ref == operation_ref
    assert operation.status.failure_code is None
    assert operation.status.state is first_operation.status.state
    assert request.canonical_bytes == original_canonical_bytes

    with pg18.connect() as connection, connection.transaction(), connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute(
            "SELECT state,request_digest FROM kb_control.operation WHERE operation_ref=%s::uuid",
            (operation_ref,),
        )
        operation_row = cursor.fetchone()
        assert operation_row is not None
        assert str(operation_row[0]) == operation.status.state.value
        assert _optional_bytes(operation_row[1]) == request.request_digest
        cursor.execute(
            "SELECT access_revision,change_type,details,change_canonical_bytes,change_digest "
            "FROM kb_control.access_change WHERE space_ref=%s::uuid AND operation_ref=%s::uuid",
            (seed["space"], operation_ref),
        )
        change_row = cursor.fetchone()
        assert change_row is not None
        access_revision, change_type, details, raw_record, raw_digest = change_row
        assert access_revision == 2
        assert change_type == "material_policy_assigned"
        assert isinstance(details, Mapping)
        assert type(details["acl_policy_version"]) is int
        assert details["acl_policy_version"] == next_policy_version
        canonical_record_bytes = _optional_bytes(raw_record)
        change_digest = _optional_bytes(raw_digest)
        assert canonical_record_bytes is not None and change_digest is not None
        canonical_record = json.loads(canonical_record_bytes)
        assert canonical_record["details"]["acl_policy_version"] == next_policy_version
        assert type(canonical_record["details"]["acl_policy_version"]) is int
        assert hashlib.sha256(canonical_record_bytes).digest() == change_digest
        cursor.execute(
            "SELECT count(*) FROM kb_control.access_change "
            "WHERE space_ref=%s::uuid AND operation_ref=%s::uuid",
            (seed["space"], operation_ref),
        )
        assert cursor.fetchone() == (1,)

        cursor.execute("RESET ROLE")
        cursor.execute("SET LOCAL ROLE kb_catalog_owner")
        cursor.execute(
            "SELECT acl_policy_ref,acl_policy_version,effective_access_revision,updated_operation_ref "
            "FROM kb_catalog.material_acl_binding WHERE space_ref=%s::uuid AND material_ref=%s::uuid",
            (seed["space"], seed["materials"][0]),
        )
        binding_row = cursor.fetchone()
        assert binding_row is not None
        assert (str(binding_row[0]), binding_row[1], binding_row[2], str(binding_row[3])) == (
            seed["policy"], next_policy_version, 2, operation_ref,
        )


@pytest.mark.parametrize("command", ["import_package.accept.v1", "knowledge_version.build.v1"])
def test_background_authority_remains_original_subject_with_current_permission_ceiling(
    pg18: _Pg18Harness, analysis_pg_seed: dict[str, Any], command: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实角色核原主体和权限上限；内容角色不能越权核验构建，查询角色不可调用。"""
    from knowledge_base.adapters.postgres import operation_authority
    from knowledge_base.adapters.postgres.contract import PostgresCredentialProfileV1
    from knowledge_base.domain.execution.service_endpoints import (
        KnowledgeServiceEndpointProfileV1,
        KnowledgeServiceEndpointsV1,
    )
    from knowledge_base.domain.governance.management_access_context import ManagementAccessContextV1
    from knowledge_base.ports.operation_authority import OperationAuthorityRevoked, OperationAuthorityUnavailable

    seed = analysis_pg_seed
    operation_ref = seed["build"]
    if command == "import_package.accept.v1":
        operation_ref = _uuid7(9412)
        with pg18.connect() as connection, connection.transaction(), connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            cursor.execute(
                "INSERT INTO kb_control.operation(operation_ref,space_ref,command_type,request_digest,"
                "import_manifest_digest,caller_uid,state) VALUES(%s,%s,%s,%s,%s,10020,'accepted')",
                (operation_ref, seed["space"], command, _digest("accepted-import"), _digest("accepted-manifest")),
            )
    authority: dict[str, Any] = {"role": "organization_admin", "actor": {
        "identity_source": "workbench", "user_account_ref": "original-operator",
        "organization_context_ref": seed["scope"]["organization_context_ref"],
        "department_refs": ["research"], "position_refs": [], "effective_scope_refs": ["knowledge.read"],
    }}

    def allows(current: dict[str, Any] | None, digest: bytes, role: str = "control") -> bool:
        with pg18.connect(role) as connection, connection.transaction(), connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION READ ONLY")
            cursor.execute(
                "SELECT kb_control.current_operation_authority_allows_v1(%s,%s,%s::jsonb)",
                (operation_ref, digest, json.dumps(current) if current is not None else None),
            )
            return bool(cursor.fetchone()[0])

    with pg18.connect("control") as connection, connection.transaction(), connection.cursor() as cursor:
        cursor.execute("SELECT * FROM kb_control.read_operation_authority_requirement_v1(%s)", (operation_ref,))
        digest, required = cursor.fetchone()
    assert required is False and allows(None, digest)
    assert not allows(authority, digest) and not allows(None, _digest("wrong-request"))
    with pg18.connect() as connection, connection.transaction(), connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute("UPDATE kb_control.operation SET accepted_authority=%s::jsonb WHERE operation_ref=%s",
                       (json.dumps(authority), operation_ref))
    with pg18.connect("import_build") as connection, connection.transaction(), connection.cursor() as cursor:
        cursor.execute("SELECT * FROM kb_control.read_operation_authority_requirement_v1(%s)", (operation_ref,))
        assert cursor.fetchone() == (digest, True)
    assert allows(authority, digest) and not allows(None, digest)
    assert allows(authority, digest, "import_build") is (command == "import_package.accept.v1")
    with pytest.raises(pg18.driver.errors.InsufficientPrivilege):
        allows(authority, digest, "query")
    reduced = deepcopy(authority)
    reduced["actor"]["department_refs"] = []
    reduced["actor"]["effective_scope_refs"] = []
    assert allows(reduced, digest)
    for field, value in (
        ("user_account_ref", "replacement"), ("organization_context_ref", "different-org"),
        ("department_refs", ["new-department"]), ("effective_scope_refs", ["extra-scope"]),
    ):
        changed = deepcopy(authority)
        changed["actor"][field] = value
        assert not allows(changed, digest)
    for role in ("platform_admin", "unknown-role"):
        assert not allows(authority | {"role": role}, digest)
    assert allows(authority | {"role": "member"}, digest) is (command == "import_package.accept.v1")

    class Probe:
        """只替换身份源，原摘要读取和最终核验仍走真实数据库及当前角色。"""

        current = authority
        unavailable = False

        async def resolve(self, *, operation_ref: str, request_digest: str) -> ManagementAccessContextV1:
            assert operation_ref == target and request_digest == "sha256:" + bytes(digest).hex()
            if self.unavailable:
                raise OSError("identity source unavailable")
            return ManagementAccessContextV1.from_object(self.current)

    target, probe = operation_ref, Probe()
    profile = (PostgresCredentialProfileV1.IMPORT_BUILD_SERVICE if command == "import_package.accept.v1"
               else PostgresCredentialProfileV1.CONTROL_SERVICE)
    endpoint_marker = KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.REMOTE_INTEGRATION)

    @asynccontextmanager
    async def connect(
        current_profile: PostgresCredentialProfileV1, *, endpoints: KnowledgeServiceEndpointsV1,
        host_control: object | None,
    ) -> AsyncIterator[Any]:
        assert current_profile is profile and endpoints is endpoint_marker and host_control is None
        role = "import_build" if profile is PostgresCredentialProfileV1.IMPORT_BUILD_SERVICE else "control"
        async with await pg18.connect_async(role) as connection:
            yield connection

    monkeypatch.setattr(operation_authority, "open_postgres_async_transaction_connection", connect)
    guard = operation_authority.PostgresOperationAuthorityGuardV1(
        endpoints=endpoint_marker, profile=profile, probe=probe,
    )
    asyncio.run(guard.verify(target))
    probe.current = deepcopy(authority)
    probe.current["actor"]["user_account_ref"] = "replacement"
    with pytest.raises(OperationAuthorityRevoked):
        asyncio.run(guard.verify(target))
    probe.unavailable = True
    with pytest.raises(OperationAuthorityUnavailable):
        asyncio.run(guard.verify(target))


@pytest.mark.parametrize("use_space_rule", [False, True])
@pytest.mark.parametrize("rights_expires_at", ["2100-01-01T00:00:00.000000Z", None])
def test_source_sharing_preserves_owner_and_obeys_administrator_scope(
    pg18: _Pg18Harness, analysis_pg_seed: dict[str, Any], use_space_rule: bool, monkeypatch: pytest.MonkeyPatch,
    rights_expires_at: str | None,
) -> None:
    """使用条件由有权管理员确认；资料归属与私密 ACL 不随确认或规则制定人改变。"""
    from knowledge_base.adapters.postgres import preview
    from knowledge_base.adapters.postgres.contract import PostgresCredentialProfileV1
    from knowledge_base.application.preview import (
        MaterialPreviewError,
        authorize_preview_files_v1,
        authorize_preview_page_v1,
    )
    from knowledge_base.domain.governance.acl import SourceAccessAssignPayloadV1
    from knowledge_base.domain.governance.management_access_context import ManagementRoleV1, management_scope_refs_v1
    from knowledge_base.domain.governance.rights import (
        SourceRightsConfirmationItemV1,
        SourceRightsConfirmPayloadV1,
        SourceUseTermsV1,
        SpaceUsageRuleSetPayloadV1,
    )

    seed = analysis_pg_seed

    def authority(account: str, role: str = "member", *, organization: str | None = None) -> dict[str, Any]:
        return {"role": role, "actor": {
            "identity_source": "workbench", "user_account_ref": account,
            "organization_context_ref": organization or seed["scope"]["organization_context_ref"],
            "department_refs": ["department-a"], "position_refs": [],
            "effective_scope_refs": sorted(management_scope_refs_v1(ManagementRoleV1(role))),
        }}

    owner = authority("integration-deletion")
    member = authority("other-member")
    administrator = authority("administrator", "organization_admin")
    platform = authority("platform-administrator", "platform_admin", organization="other-organization")

    @asynccontextmanager
    async def query_connection(profile: PostgresCredentialProfileV1, **_kwargs: object) -> AsyncIterator[Any]:
        assert profile is PostgresCredentialProfileV1.QUERY_READER
        async with await pg18.connect_async("query") as connection:
            yield connection

    monkeypatch.setattr(preview, "open_postgres_async_transaction_connection", query_connection)

    async def verify_preview_access(*, shared: bool) -> None:
        catalog = preview.PostgresMaterialPreviewCatalogV1()
        material_page = await catalog.page(space_ref=seed["space"], source_version_ref=seed["source_version"])
        files = await catalog.files(space_ref=seed["space"], source_version_ref=seed["source_version"])
        assert material_page.header["directories"]
        for actor in (owner, member, administrator, platform):
            now = material_page.observed_at
            identity = actor["actor"]
            snapshot = CurrentUserAccessSnapshotV1(
                identity["user_account_ref"], identity["organization_context_ref"], ("department-a",), (),
                tuple(identity["effective_scope_refs"]),
                "preview-integration", now - timedelta(seconds=1), now + timedelta(seconds=59),
                identity_source="workbench",
            )
            arguments = {"space_ref": seed["space"], "source_version_ref": seed["source_version"], "snapshot": snapshot}
            if shared or actor is not member:
                assert len(authorize_preview_page_v1(material_page, **arguments)) == len(seed["materials"])
                assert authorize_preview_files_v1(files, **arguments)
            else:
                with pytest.raises(MaterialPreviewError, match="source_preview_unavailable"):
                    authorize_preview_page_v1(material_page, **arguments)
                with pytest.raises(MaterialPreviewError, match="source_preview_unavailable"):
                    authorize_preview_files_v1(files, **arguments)

    def page(actor: dict[str, Any], view: str = "sources", subject: str | None = None) -> list[dict[str, Any]]:
        with pg18.connect("control") as connection, connection.transaction(), connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION READ ONLY")
            cursor.execute(
                "SELECT record FROM kb_control.read_management_page_v1(%s,%s,%s,%s,NULL,50,%s,%s::jsonb)",
                (view, actor["actor"]["organization_context_ref"], seed["space"], subject,
                 "sha256:" + _digest("original-file").hex() if view == "content_match" else None, json.dumps(actor)),
            )
            return [row[0] for row in cursor.fetchall()]

    def share(sequence: int, revision: int, *, department: bool = False) -> Sequence[object]:
        selectors: dict[str, list[dict[str, str]]] = {
            "user_account_refs": [], "department_refs": [], "position_refs": [],
        }
        policy: dict[str, Any] = {
            "space_ref": seed["space"], "acl_policy_ref": _uuid7(sequence), "policy_version": 1,
            "policy_kind": "restricted", "allow": deepcopy(selectors), "deny": deepcopy(selectors),
            "required_scope_refs": [], "effective_at": "2020-01-01T00:00:00.000000Z", "expires_at": None,
        }
        policy["allow"]["user_account_refs"] = [{"identity_source": "workbench", "ref": "integration-deletion"}]
        if department:
            policy["allow"]["department_refs"] = [{"identity_source": "workbench", "ref": "department-a"}]
        policy["canonical_digest"] = _digest_without(policy, "canonical_digest")
        payload = SourceAccessAssignPayloadV1(seed["source"], canonical_json_bytes_v1(policy))
        with pg18.connect("control") as connection, connection.transaction(), connection.cursor() as cursor:
            return _apply_command(
                cursor, operation_ref=_uuid7(sequence), space_ref=seed["space"],
                command_type="source_access.assign.v1", request_digest=_digest(str(sequence)),
                expected_access_revision=revision, payload=payload.database_payload(),
                authority=platform if department else owner,
            )

    # 收紧已采用，但历史结果清理尚未执行；不能把权限生效当成整项操作成功。
    assert share(99501, 1)[1] == "running"
    assert page(member) == []
    assert page(member, "content_match") == []
    assert page(administrator, "content_match")[0]["source_label"] == "deletion document"
    assert page(owner)[0]["source_label"] == "deletion document"
    managed = page(administrator)[0]
    assert managed["source_label"] == "deletion document"
    assert managed["content_visible"] is True and managed["owned"] is False and managed["size_bytes"] > 0
    assert managed["owner"] == {"identity_source": "workbench", "ref": "integration-deletion"}
    assert managed["visibility"] == "owner_only"
    assert page(platform)[0] == managed
    access = page(owner, "source_access", seed["source"])[0]
    assert access["policy_count"] == 1 and access["policy"]["policy_kind"] == "restricted"
    assert page(administrator, "source_access", seed["source"])[0] == access
    assert page(platform, "source_access", _uuid7(99901)) == []
    # 在同一合法私密目录中构造待确认版本；确认不得重写原导入清单或 ACL。
    with pg18.connect() as connection, connection.transaction(), connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_catalog_owner")
        cursor.execute(
            "UPDATE kb_catalog.source_version SET rights_basis_ref=NULL,rights_declaration_ref=NULL,"
            "rights_expires_at=NULL,rights_basis_record=NULL,rights_declaration_record=NULL "
            "WHERE space_ref=%s AND source_version_ref=%s", (seed["space"], seed["source_version"]),
        )
        cursor.execute("SELECT manifest_canonical_bytes FROM kb_catalog.import_package "
                       "WHERE space_ref=%s AND import_package_ref=%s", (seed["space"], seed["package"]))
        original_manifest = bytes(cursor.fetchone()[0])
    terms = SourceUseTermsV1(
        "合成资料测试用途", "仅用于本次数据库行为测试", "owner_permission", "测试资料的明确使用声明", None,
        "2020-01-01T00:00:00.000000Z", rights_expires_at,
    )
    rule_operator = authority("rule-administrator", "organization_admin")
    rule_payload = SpaceUsageRuleSetPayloadV1(
        "rule-administrator", 0, terms, operator_identity_source="workbench",
    ).to_canonical_object()
    with pg18.connect("control") as connection, connection.transaction(), connection.cursor() as cursor:
        assert _apply_command(
            cursor, operation_ref=_uuid7(99510), space_ref=seed["space"], command_type="space.usage_rule.set.v1",
            request_digest=_digest("usage-rule"), expected_access_revision=2, payload=rule_payload,
            authority=rule_operator,
        )[1] == "succeeded"
    confirmation = SourceRightsConfirmPayloadV1(
        "administrator", 1,
        (SourceRightsConfirmationItemV1(seed["source_version"], None if use_space_rule else terms),),
        operator_identity_source="workbench",
    ).to_canonical_object()
    for actor, payload, reason in (
        (owner, confirmation | {"operator_ref": "integration-deletion"}, "management_access_denied"),
        (authority("administrator", "organization_admin", organization="other-org"),
         confirmation, "management_access_denied"),
        (administrator, confirmation | {"operator_ref": "integration-deletion"}, "management_access_context_invalid"),
        (None, confirmation, "management_access_context_invalid"),
    ):
        with (
            pg18.connect("control") as connection, connection.transaction(), connection.cursor() as cursor,
            pytest.raises(pg18.driver.Error, match=reason), connection.transaction(),
        ):
            _apply_command(
                cursor, operation_ref=_uuid7(99511), space_ref=seed["space"],
                command_type="source.rights.confirm.v1", request_digest=_digest("confirm"),
                expected_access_revision=2, payload=payload, authority=actor,
            )
    with pg18.connect("control") as connection, connection.transaction(), connection.cursor() as cursor:
        assert _apply_command(
            cursor, operation_ref=_uuid7(99511), space_ref=seed["space"],
            command_type="source.rights.confirm.v1", request_digest=_digest("confirm"),
            expected_access_revision=2, payload=confirmation, authority=administrator,
        )[1] == "succeeded"
    assert page(administrator)[0]["rights_state"] == "confirmed"
    assert page(administrator)[0]["content_visible"] is True
    assert page(owner, "source_access", seed["source"])[0] == access
    asyncio.run(verify_preview_access(shared=False))
    with pg18.connect() as connection, connection.transaction(), connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_catalog_owner")
        cursor.execute("SELECT manifest_canonical_bytes FROM kb_catalog.import_package "
                       "WHERE space_ref=%s AND import_package_ref=%s", (seed["space"], seed["package"]))
        assert bytes(cursor.fetchone()[0]) == original_manifest
        cursor.execute("SELECT rights_confirmation_record FROM kb_catalog.source_version "
                       "WHERE space_ref=%s AND source_version_ref=%s", (seed["space"], seed["source_version"]))
        record = cursor.fetchone()[0]
        assert record["operator_ref"] == "administrator"
        assert record["terms"]["expires_at"] == rights_expires_at
        assert record["rule_operation_ref"] == (_uuid7(99510) if use_space_rule else None)
    with pg18.connect() as connection, connection.transaction(), connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute(
            "SELECT kb_catalog.source_version_visible_v1(%s,%s,%s::jsonb)",
            (seed["space"], seed["source_version"], json.dumps(administrator["actor"])),
        )
        assert cursor.fetchone() == (True,)
        for command in ("source_access.assign.v1", "source.restore.v1"):
            with connection.transaction():
                cursor.execute(
                    "SELECT kb_control.require_management_access_context_v1(%s::jsonb,%s,%s,%s::jsonb)",
                    (json.dumps(administrator), seed["space"], command, json.dumps({"source_ref": seed["source"]})),
                )
        cursor.execute(
            "SELECT kb_control.require_management_access_context_v1(%s::jsonb,%s,'source.recycle.v1',%s::jsonb)",
            (json.dumps(administrator), seed["space"], json.dumps({"source_ref": seed["source"]})),
        )
    assert share(99502, 3, department=True)[1] == "succeeded"
    assert page(member)[0]["content_visible"] is True
    asyncio.run(verify_preview_access(shared=True))
    assert page(member, "content_match") == []  # 显式共享不转移归属，也不暴露他人的去重身份。
    assert page(authority("other-member", organization="another-organization")) == []
    # 管理员代为更新仍使用自己的生产者身份；同空间普通成员不能借上传覆盖他人来源。
    with pg18.connect() as connection, connection.transaction(force_rollback=True), connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        for actor in (owner, administrator, platform, member):
            manifest = {"producer_identity_source": "workbench", "producer_ref": actor["actor"]["user_account_ref"],
                        "objects": [{"source_ref": seed["source"]}]}
            arguments = (seed["space"], json.dumps(manifest), json.dumps(actor))
            query = ("SELECT kb_catalog.require_import_source_ownership_v1"
                     "(%s,%s::jsonb,'organization_private',%s::jsonb)")
            if actor is member:
                with (pytest.raises(pg18.driver.errors.RaiseException, match="import_source_owner_conflict"),
                      connection.transaction()):
                    cursor.execute(query, arguments)
            else:
                cursor.execute(query, arguments)
            manifest["producer_ref"] = "forged-producer"
            with (pytest.raises(pg18.driver.errors.RaiseException, match="import_manifest_producer_conflict"),
                  connection.transaction()):
                cursor.execute(query, (seed["space"], json.dumps(manifest), json.dumps(actor)))
    with pg18.connect("control") as connection, connection.transaction(), connection.cursor() as cursor:
        cursor.execute("SELECT kb_control.read_operation_request_digest_v1(%s)", (_uuid7(99502),))
        assert bytes(cursor.fetchone()[0]) == _digest("99502")
    with pg18.connect() as connection, connection.transaction(force_rollback=True), connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute(
            "UPDATE kb_control.space_registry SET pending_access_revision=access_revision+1,"
            "pending_access_operation_ref=%s,pending_access_change_digest=%s WHERE space_ref=%s",
            (_uuid7(99502), _digest("pending-reduction"), seed["space"]),
        )
        cursor.execute(
            "SELECT kb_catalog.source_version_visible_v1(%s,%s,%s::jsonb)",
            (seed["space"], seed["source_version"], json.dumps(member["actor"])),
        )
        assert cursor.fetchone() == (False,)
    with pg18.connect() as connection, connection.transaction(), connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_catalog_owner")
        cursor.execute(
            "SELECT owner_identity_source,owner_ref,assigned_acl_policy_ref FROM kb_catalog.source "
            "WHERE space_ref=%s AND source_ref=%s", (seed["space"], seed["source"]),
        )
        identity = cursor.fetchone()
        assert identity[:2] == ("workbench", "integration-deletion")
        assert str(identity[2]) == _uuid7(99502)
        cursor.execute(
            "SELECT count(DISTINCT acl_policy_ref),min(acl_policy_version) FROM kb_catalog.material_acl_binding "
            "WHERE space_ref=%s", (seed["space"],),
        )
        assert cursor.fetchone() == (1, 1)


def test_access_change_baseline_queues_original_bytes_and_later_commits(
    pg18: _Pg18Harness,
    registered_space: _RegisteredSpace,
) -> None:
    """准备幂等登记旧记录；准备完成后新空间变化自动排队且都不能冒充远端回读。"""
    late_operation_ref = _uuid7(98765)
    _delete_registered_space(pg18, late_operation_ref)
    try:
        with pg18.connect("control") as connection, connection.transaction(), connection.cursor() as cursor:
            cursor.execute("SELECT kb_control.prepare_access_change_baseline_v1()")
            assert cursor.fetchone() == (1,)
            cursor.execute("SELECT kb_control.prepare_access_change_baseline_v1()")
            assert cursor.fetchone() == (0,)
            cursor.execute("SELECT kb_control.access_change_baseline_ready_v1()")
            assert cursor.fetchone() == (False,)
        with pg18.connect() as connection, connection.transaction(), connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            cursor.execute(
                """
                SELECT publication.payload_canonical_bytes = change.change_canonical_bytes,
                       publication.payload_digest = change.change_digest, publication.state
                  FROM kb_control.access_change AS change
                  JOIN kb_control.outbox AS publication
                    ON publication.space_ref = change.space_ref
                   AND publication.operation_ref = change.operation_ref
                   AND publication.task_type = 'kb-access-change-publish-once'
                 WHERE change.space_ref = %s::uuid AND change.access_revision = 1
                """,
                (registered_space.space_ref,),
            )
            assert cursor.fetchone() == (True, True, "pending")

        with pg18.connect("control") as connection, connection.transaction(), connection.cursor() as cursor:
            late_space = _register_space(
                cursor,
                operation_ref=late_operation_ref,
                audience_kind="organization_private",
                organization_context_ref="integration-baseline-late",
                request_digest=_digest("baseline-late-register"),
            )
            cursor.execute("SELECT kb_control.access_change_baseline_ready_v1()")
            assert cursor.fetchone() == (False,)
        with pg18.connect() as connection, connection.transaction(), connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            cursor.execute(
                "SELECT count(*) FROM kb_control.outbox WHERE space_ref=%s::uuid "
                "AND task_type='kb-access-change-publish-once' AND state='pending'",
                (late_space.space_ref,),
            )
            assert cursor.fetchone() == (1,)
    finally:
        _delete_registered_space(pg18, late_operation_ref)


def test_access_change_baseline_rejects_equal_count_with_wrong_first_revision(
    pg18: _Pg18Harness,
    registered_space: _RegisteredSpace,
) -> None:
    """条数相同不能冒充从 1 开始的连续访问修订。"""
    with pg18.connect() as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute(
            "UPDATE kb_control.access_change SET access_revision = 2 "
            "WHERE space_ref = %s::uuid AND access_revision = 1",
            (registered_space.space_ref,),
        )
        assert cursor.rowcount == 1
        cursor.execute("SELECT kb_control.access_change_baseline_ready_v1()")
        assert cursor.fetchone() == (False,)
        with (
            pytest.raises(pg18.driver.errors.RaiseException, match="access_change_baseline_revision_gap"),
            connection.transaction(),
        ):
            cursor.execute("SELECT kb_control.prepare_access_change_baseline_v1()")
        connection.rollback()


@pytest.mark.parametrize("task_type", ("kb-deletion-once", "kb-qdrant-control-once", "kb-backup-once"))
def test_interrupted_running_task_is_inspectable_before_full_budget(
    pg18: _Pg18Harness,
    registered_space: _RegisteredSpace,
    task_type: str,
) -> None:
    """登记中断后立即检查原尝试；SQL 行锁不续期、不增尝试，宿主仍负责核验实际进程。"""
    outbox_ref = _uuid7(235)
    space = registered_space.space_ref
    with pg18.connect() as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute(
            "INSERT INTO kb_control.outbox "
            "(outbox_ref,space_ref,operation_ref,task_type,payload,state,attempt_count) "
            "VALUES(%s,%s,%s,%s,jsonb_build_object('target_kind','evidence_content',"
            "'action_code','delete_target','reconciliation',jsonb_build_object("
            "'claimed_at',clock_timestamp()::text)),'running',1)",
            (outbox_ref, space, registered_space.operation_ref, task_type),
        )
    try:
        with pg18.connect("control") as connection, connection.cursor() as cursor:
            inspected = _claim_outbox(cursor, action_code="inspect_reconcile_due", task_type=task_type)
            assert inspected is not None and inspected["outbox_ref"] == outbox_ref
            assert inspected["state"] == "running" and inspected["attempt_count"] == 1
            # 本用例停在宿主观察前，不伪造删除义务、宿主核验或正式完成结果。
            if task_type != "kb-deletion-once":
                claimed = _claim_outbox(cursor, action_code="reconcile_next", task_type=task_type)
                assert claimed is not None and claimed["outbox_ref"] == outbox_ref
                assert claimed["attempt_count"] == inspected["attempt_count"]
                before, after = inspected["payload"], claimed["payload"]
                assert isinstance(before, dict) and isinstance(after, dict)
                assert after["reconciliation"]["claimed_at"] == before["reconciliation"]["claimed_at"]
                assert after["reconciliation"]["reconcile_only"] is True
    finally:
        with pg18.connect() as connection, connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            cursor.execute("DELETE FROM kb_control.outbox WHERE outbox_ref=%s", (outbox_ref,))


def _status_deletion_obligations(detail: Mapping[str, object]) -> tuple[bool, int]:
    """收窄关闭状态中的删除义务，只返回本组断言消费的稳定布尔和计数。"""

    raw = detail.get("deletion_obligations")
    assert isinstance(raw, dict)
    still_blocking = raw.get("still_blocking")
    total_count = raw.get("total_count")
    assert type(still_blocking) is bool and type(total_count) is int
    return still_blocking, total_count


def _claim_outbox(cursor: Any, *, action_code: str, task_type: str) -> Mapping[str, object] | None:
    """通过唯一控制函数领取或重观察一个指定类型的外部任务。"""

    cursor.execute(
        """
        SELECT outbox_ref, operation_ref, state, attempt_count, payload, payload_digest
          FROM kb_control.claim_outbox_task_v1(%s::text, %s::text, NULL::bigint)
        """,
        (action_code, task_type),
    )
    row = cursor.fetchone()
    if row is None:
        return None
    return {
        "outbox_ref": str(row[0]),
        "operation_ref": str(row[1]),
        "state": str(row[2]),
        "attempt_count": int(row[3]),
        "payload": row[4],
        "payload_digest": _optional_bytes(row[5]),
    }


def _complete_outbox(
    cursor: Any,
    *,
    outbox_ref: str,
    terminal_state: str,
    external_result_digest: bytes | None,
    verified_result: Mapping[str, object],
) -> Mapping[str, object]:
    """按数据库冻结合同完成任务，并返回其收敛状态和结果摘要。"""

    cursor.execute(
        """
        SELECT outbox_ref, state, attempt_count, external_result_digest, payload
          FROM kb_control.complete_outbox_task_v1(
              %s::uuid, %s::text, %s::bytea, %s::jsonb, NULL::bytea, NULL::timestamptz
          )
        """,
        (
            outbox_ref,
            terminal_state,
            external_result_digest,
            json.dumps(verified_result, separators=(",", ":"), sort_keys=True),
        ),
    )
    row = cursor.fetchone()
    assert row is not None
    return {
        "outbox_ref": str(row[0]),
        "state": str(row[1]),
        "attempt_count": int(row[2]),
        "external_result_digest": _optional_bytes(row[3]),
        "payload": row[4],
    }


def test_space_progress_remains_bounded_with_many_tasks_for_one_operation(
    pg18: _Pg18Harness,
    registered_space: _RegisteredSpace,
) -> None:
    """同一操作的批量清理待办在页面原有五秒预算内可读，终态后停止刷新。"""
    with pg18.connect() as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.executemany(
            "INSERT INTO kb_control.outbox(outbox_ref,space_ref,operation_ref,task_type,payload,state) "
            "VALUES(%s,%s,%s,'kb-deletion-once',%s::jsonb,'pending')",
            [
                (
                    _uuid7(8000 + index),
                    registered_space.space_ref,
                    registered_space.operation_ref,
                    json.dumps({"target_kind": "task_workspace", "target_ref": registered_space.operation_ref}),
                )
                for index in range(512)
            ],
        )
    for pending in (True, False):
        with pg18.connect("control") as connection, connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION READ ONLY")
            cursor.execute("SET LOCAL statement_timeout='5s'")
            cursor.execute(
                "SELECT record FROM kb_control.read_management_page_v1(" "'space',%s,%s,NULL,NULL,50,NULL)",
                (registered_space.organization_context_ref, registered_space.space_ref),
            )
            row = cursor.fetchone()
            assert row is not None and row[0]["needs_refresh"] is pending
        if pending:
            with pg18.connect() as connection, connection.cursor() as cursor:
                cursor.execute("SET LOCAL ROLE kb_control_owner")
                cursor.execute(
                    "UPDATE kb_control.outbox SET state='succeeded',completed_at=now() " "WHERE operation_ref=%s",
                    (registered_space.operation_ref,),
                )


def test_build_cancel_preserves_writer_identity_and_orders_cleanup(
    pg18: _Pg18Harness,
    registered_space: _RegisteredSpace,
) -> None:
    """取消先撤权再清理候选；原操作凭据不能被取消操作编号替代。"""
    with pg18.connect() as connection, connection.transaction(force_rollback=True), connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        refs = {
            "space": registered_space.space_ref,
            "build": _uuid7(201),
            "version": _uuid7(202),
            "attempt": _uuid7(203),
            "writer": _uuid7(204),
            "cancel": _uuid7(205),
        }
        collection = "kb_" + refs["space"].replace("-", "") + "_" + refs["attempt"].replace("-", "")
        cursor.execute(
            "INSERT INTO kb_control.operation (operation_ref,space_ref,command_type,request_digest,caller_uid,state,"
            "build_request_canonical_bytes) VALUES "
            "(%(build)s,%(space)s,'knowledge_version.build.v1',sha256('{}'::bytea),10020,'running','{}'::bytea)",
            refs,
        )
        cursor.execute(
            "INSERT INTO kb_control.knowledge_version (space_ref,knowledge_version_ref,source_snapshot_ref,"
            "built_access_revision,build_input_digest,state,state_revision,created_operation_ref) VALUES "
            "(%(space)s,%(version)s,'cancel-regression',1,sha256('input'::bytea),'building',1,%(build)s)",
            refs,
        )
        cursor.execute(
            "INSERT INTO kb_control.build_attempt (space_ref,attempt_ref,knowledge_version_ref,state,collection_ref,"
            "writer_credential_ref,credential_expires_at,started_at,created_operation_ref) VALUES "
            "(%(space)s,%(attempt)s,%(version)s,'running',%(collection)s,%(writer)s,"
            "now()+interval '24 hours',now(),%(build)s)",
            {**refs, "collection": collection},
        )
        # 正在执行的前置任务通常没有对账字段，状态读取仍须保留明确的布尔值。
        for reconcile in (None, False, True):
            prerequisite_payload: dict[str, object] = {"action_code": "build_collection_create"}
            if reconcile is not None:
                prerequisite_payload["reconciliation"] = {"reconcile_only": reconcile}
            with connection.transaction(force_rollback=True):
                cursor.execute(
                    "INSERT INTO kb_control.outbox(outbox_ref,space_ref,operation_ref,task_type,payload,state) "
                    "VALUES(%s,%s,%s,'kb-qdrant-control-once',%s::jsonb,'running')",
                    (_uuid7(206), refs["space"], refs["build"], json.dumps(prerequisite_payload)),
                )
                detail = _read_operation(cursor, refs["build"])[8]
                normalized = OperationStatusDetailV1(
                    {
                        "build_setup_tasks": detail["build_setup_tasks"],
                    }
                ).to_json_object()
                tasks = normalized["build_setup_tasks"]
                assert isinstance(tasks, list) and tasks[0]["reconciliation_required"] is (reconcile is True)
        _apply_command(
            cursor,
            operation_ref=refs["cancel"],
            space_ref=refs["space"],
            command_type="build_attempt.cancel.v1",
            request_digest=_digest("cancel"),
            expected_access_revision=1,
            payload={"attempt_ref": refs["attempt"]},
        )
        cursor.execute(
            "SELECT count(*) FROM kb_control.deletion_obligation WHERE created_operation_ref=%s", (refs["cancel"],)
        )
        assert cursor.fetchone() == (7,)
        cursor.execute(
            "SELECT bool_or(kb_control.outbox_dependencies_ready_v1(task,false)) "
            "FROM kb_control.outbox AS task WHERE operation_ref=%s AND payload ? 'obligation_ref'",
            (refs["cancel"],),
        )
        assert cursor.fetchone() == (False,)
        inspected = _claim_outbox(cursor, action_code="inspect_next", task_type="kb-qdrant-control-once")
        assert inspected is not None and inspected["state"] == "pending"
        revoke = _claim_outbox(cursor, action_code="claim_inspected", task_type="kb-qdrant-control-once")
        assert revoke is not None and revoke["operation_ref"] == refs["cancel"]
        payload = revoke["payload"]
        assert isinstance(payload, dict) and payload["writer_operation_ref"] == refs["build"]
        assert inspected["payload"] == {key: value for key, value in payload.items() if key != "reconciliation"}
        verified = {
            "attempt_ref": refs["attempt"],
            "collection_ref": collection,
            "action_code": "writer_credential_revoke",
            "writer_credential_ref": refs["writer"],
            "target_ref": refs["writer"],
            "requested_postcondition_matches": True,
            "writer_credential_negative_probe_verified": True,
        }
        # 此处只验证数据库领取依赖；外部撤权结果由容器行为测试独立验证。
        cursor.execute(
            "UPDATE kb_control.outbox SET state='succeeded',completed_at=now(),"
            "external_result_digest=sha256('verified'::bytea),"
            "payload=jsonb_set(payload,'{server_verified_result}',%s::jsonb) WHERE outbox_ref=%s",
            (json.dumps(verified), revoke["outbox_ref"]),
        )
        cursor.execute(
            "SELECT bool_and(kb_control.outbox_dependencies_ready_v1(task,false)) "
            "FROM kb_control.outbox AS task WHERE operation_ref=%s AND payload ? 'obligation_ref'",
            (refs["cancel"],),
        )
        assert cursor.fetchone() == (True,)
        deletion = _claim_outbox(cursor, action_code="claim_next", task_type="kb-qdrant-control-once")
        assert deletion is not None
        payload = deletion["payload"]
        assert isinstance(payload, dict) and payload["action_code"] == "collection_delete"
        assert payload["server_context"]["build_operation_ref"] == refs["build"]


def test_build_finalization_retains_claimed_writer_identity(
    pg18: _Pg18Harness,
    registered_space: _RegisteredSpace,
) -> None:
    """真实领取补入的原构建身份可完成收尾；缺失、错配或多余字段仍被拒绝。"""
    refs = {
        "space": registered_space.space_ref,
        "build": _uuid7(211),
        "version": _uuid7(212),
        "attempt": _uuid7(213),
        "writer": _uuid7(214),
    }
    collection = "kb_" + refs["space"].replace("-", "") + "_" + refs["attempt"].replace("-", "")
    with pg18.connect() as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute(
            "INSERT INTO kb_control.operation(operation_ref,space_ref,command_type,request_digest,caller_uid,state,"
            "build_request_canonical_bytes) VALUES "
            "(%(build)s,%(space)s,'knowledge_version.build.v1',sha256('{}'::bytea),10020,'running','{}'::bytea)",
            refs,
        )
        cursor.execute(
            "INSERT INTO kb_control.knowledge_version(space_ref,knowledge_version_ref,source_snapshot_ref,"
            "built_access_revision,build_input_digest,state,state_revision,created_operation_ref) VALUES "
            "(%(space)s,%(version)s,'finalization-regression',1,sha256('input'::bytea),'building',1,%(build)s)",
            refs,
        )
        cursor.execute(
            "INSERT INTO kb_control.build_attempt(space_ref,attempt_ref,knowledge_version_ref,state,collection_ref,"
            "writer_credential_ref,credential_expires_at,started_at,created_operation_ref) VALUES "
            "(%(space)s,%(attempt)s,%(version)s,'revoking',%(collection)s,%(writer)s,"
            "now()+interval '24 hours',now(),%(build)s)",
            {**refs, "collection": collection},
        )

    def complete(phase: str) -> str:
        """按控制角色调用同一完成入口，不改变已绑定的原操作和尝试。"""
        commit = {
            "commit_kind": "build",
            "space_ref": refs["space"],
            "attempt_ref": refs["attempt"],
            "knowledge_version_ref": refs["version"],
            "worker_start_ref": None,
            "phase": phase,
        }
        if phase == "finalize_failure":
            commit["terminal_state"] = "failed"
        with pg18.connect("control") as connection, connection.cursor() as cursor:
            cursor.execute(
                "SELECT state FROM kb_control.complete_build_attempt(%s::jsonb,false,'test_failure')",
                (json.dumps(commit),),
            )
            return str(cursor.fetchone()[0])

    assert complete("request_failure_revoke") == "revoking"
    assert complete("request_failure_revoke") == "revoking"

    def follow_up(expected_tasks: list[str], build_required: bool) -> None:
        """真实领取及采用决定下一轮；清理未齐不唤醒构建，业务终态不形成自循环。"""
        with pg18.connect("control") as connection, connection.cursor() as cursor:
            cursor.execute("SELECT task_types,build_required FROM kb_control.read_operation_followup_v1(%s)",
                           (refs["build"],))
            assert cursor.fetchone() == (expected_tasks, build_required)

    follow_up(["kb-qdrant-control-once"], False)
    digest = _digest("independently-verified")
    digest_text = "sha256:" + digest.hex()
    with pg18.connect("control") as connection, connection.cursor() as cursor:
        revoke = _claim_outbox(cursor, action_code="claim_next", task_type="kb-qdrant-control-once")
        assert revoke is not None
        payload = revoke["payload"]
        assert isinstance(payload, dict) and payload["writer_operation_ref"] == refs["build"]
        # 固定外部观察替身：这里只验证数据库对真实领取身份与完成结果的处理。
        result = {
            "action_code": "writer_credential_revoke",
            "attempt_ref": refs["attempt"],
            "collection_ref": collection,
            "writer_credential_ref": refs["writer"],
            "target_ref": refs["writer"],
            "writer_credential_negative_probe_verified": True,
            "requested_postcondition_matches": True,
            "qdrant_record_count": "1",
            "qdrant_record_inventory_digest": digest_text,
            "point_evidence_inventory_digest": digest_text,
            "collection_schema_digest": digest_text,
            "observed_postcondition_digest": digest_text,
        }
        completed = _complete_outbox(
            cursor,
            outbox_ref=str(revoke["outbox_ref"]),
            terminal_state="succeeded",
            external_result_digest=digest,
            verified_result=result,
        )
        valid_payload = completed["payload"]
        assert isinstance(valid_payload, dict)
    assert complete("request_failure_revoke") == "revoking"
    follow_up(["kb-deletion-once", "kb-qdrant-control-once"], False)
    for changed in (
        {k: v for k, v in valid_payload.items() if k != "writer_operation_ref"},
        {**valid_payload, "writer_operation_ref": _uuid7(215)},
        {**valid_payload, "unexpected": True},
    ):
        with pg18.connect() as connection, connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            cursor.execute(
                "UPDATE kb_control.outbox SET payload=%s::jsonb WHERE outbox_ref=%s",
                (json.dumps(changed), revoke["outbox_ref"]),
            )
        with pytest.raises(pg18.driver.errors.RaiseException, match="build_writer_revoke_result_invalid"):
            complete("finalize_failure")
    with pg18.connect() as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute(
            "UPDATE kb_control.outbox SET payload=%s::jsonb WHERE outbox_ref=%s",
            (json.dumps(valid_payload), revoke["outbox_ref"]),
        )
    terminal_cleanup: list[tuple[str, int, str | None]] = []
    with pg18.connect("control") as connection, connection.cursor() as cursor:
        for task_type in ("kb-qdrant-control-once", "kb-deletion-once"):
            while (task := _claim_outbox(cursor, action_code="claim_next", task_type=task_type)) is not None:
                payload = task["payload"]
                assert isinstance(payload, dict)
                result = (
                    {
                        "action_code": "collection_delete",
                        "target_ref": payload["target_ref"],
                        "observed_postcondition_digest": digest_text,
                        "requested_postcondition_matches": True,
                    }
                    if task_type == "kb-qdrant-control-once"
                    else {
                        "obligation_ref": payload["obligation_ref"],
                        "target_kind": payload["target_kind"],
                        "target_ref": payload["target_ref"],
                        "target_absent": True,
                        "absence_probe_digest": digest_text,
                    }
                )
                _complete_outbox(
                    cursor,
                    outbox_ref=str(task["outbox_ref"]),
                    terminal_state="succeeded",
                    external_result_digest=digest,
                    verified_result=result,
                )
                attempt = task["attempt_count"]
                assert isinstance(attempt, int) and not isinstance(attempt, bool)
                terminal_cleanup.append((str(task["outbox_ref"]), attempt, payload.get("target_kind")))
    follow_up([], True)
    assert complete("finalize_failure") == "failed"
    follow_up([], False)
    assert any(kind == "cache" for _, _, kind in terminal_cleanup)
    for outbox_ref, attempt, _kind in terminal_cleanup:
        assert _read_terminal(pg18, outbox_ref, attempt) == ("succeeded", attempt)
        with pytest.raises(pg18.driver.errors.RaiseException, match="one_shot_terminal_task_identity_invalid"):
            _read_terminal(pg18, outbox_ref, attempt + 1)
    cache_ref, cache_attempt, _kind = next(item for item in terminal_cleanup if item[2] == "cache")
    try:
        with pg18.connect() as connection:
            connection.execute("SET LOCAL ROLE kb_control_owner")
            connection.execute(
                "UPDATE kb_control.outbox SET payload=jsonb_set(payload,"
                "'{server_governance_context}','null'::jsonb) WHERE outbox_ref=%s",
                (cache_ref,),
            )
        with pytest.raises(pg18.driver.errors.RaiseException, match="application_terminal_task_identity_invalid"):
            _read_terminal(pg18, cache_ref, cache_attempt)
    finally:
        with pg18.connect() as connection:
            connection.execute("SET LOCAL ROLE kb_control_owner")
            connection.execute(
                "UPDATE kb_control.outbox SET payload=payload-'server_governance_context' " "WHERE outbox_ref=%s",
                (cache_ref,),
            )


def _access_publish_result(task: Mapping[str, object]) -> tuple[bytes, Mapping[str, object]]:
    """从已领取任务构造可由数据库逐字段核验的访问记录回读结果。"""

    payload = task["payload"]
    payload_digest = task["payload_digest"]
    assert isinstance(payload, Mapping)
    assert isinstance(payload_digest, bytes)
    external_result_digest = _digest(f"access-publish-{task['outbox_ref']}")
    record_digest = f"sha256:{payload_digest.hex()}"
    return external_result_digest, {
        "access_revision": payload["access_revision"],
        "readback_digest": record_digest,
        "readback_matches": True,
        "record_digest": record_digest,
        "repository_snapshot_ref": f"integration/access/{task['outbox_ref']}",
        "space_ref": payload["space_ref"],
    }


def test_postgres_deletion_sealed_input_and_incomplete_recovery(
    pg18: _Pg18Harness,
    registered_space: _RegisteredSpace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """临时库真实回查与物理维护均只比较封存业务输入，残留失败不能误报为完成。"""
    from knowledge_base.adapters.postgres import deletion
    from knowledge_base.domain.execution.local_launcher import OneShotTaskInputV1
    from knowledge_base.domain.execution.service_endpoints import (
        KnowledgeServiceEndpointProfileV1,
        KnowledgeServiceEndpointsV1,
    )

    space, operation, outbox, obligation, scope = registered_space.space_ref, *(_uuid7(i) for i in range(221, 225))
    claimed = datetime.now(UTC)
    # 故障夹具只登记已完成逻辑删除的准备记录；物理路径、OID 和 WAL 均来自本临时库。
    with pg18.connect() as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        relations = ["kb_catalog.evidence_unit", "kb_catalog.file_evidence_member", "kb_catalog.file_point_receipt"]
        cursor.execute("SELECT name::regclass::oid::text,pg_relation_filepath(name::regclass) "
                       "FROM unnest(%s::text[]) WITH ORDINALITY AS item(name,position) ORDER BY position", (relations,))
        oids, paths = zip(*cursor.fetchall(), strict=True)
        cursor.execute("SELECT pg_current_wal_insert_lsn()::text,pg_walfile_name(pg_current_wal_insert_lsn())")
        lsn, wal = cursor.fetchone()
        payload = {
            "space_ref": space,
            "obligation_ref": obligation,
            "target_kind": "postgres_relation",
            "target_ref": "postgres_relation|build_attempt|" + scope,
            "due_at": claimed.isoformat(),
            "server_preparation": {
                "preparation_ref": _uuid7(225),
                "deleted_relation_oids": list(oids),
                "deleted_relation_names": relations,
                "old_relation_paths": list(paths),
                "deletion_lsn": lsn,
                "deletion_wal_file": wal,
            },
        }
        cursor.execute(
            "INSERT INTO kb_control.operation (operation_ref,space_ref,command_type,request_digest,"
            "caller_uid,state) VALUES (%s,%s,'build_attempt.cancel.v1',%s,10020,'running')",
            (operation, space, _digest("physical-deletion")),
        )
        cursor.execute(
            "INSERT INTO kb_control.outbox (outbox_ref,space_ref,operation_ref,task_type,payload,state,"
            "attempt_count) VALUES (%s,%s,%s,'kb-deletion-once',%s::jsonb,'running',1)",
            (
                outbox,
                space,
                operation,
                json.dumps({**payload, "reconciliation": {"claimed_at": claimed.isoformat(), "reconcile_only": True}}),
            ),
        )
        cursor.execute(
            "INSERT INTO kb_control.deletion_obligation (obligation_ref,space_ref,trigger_object_kind,"
            "trigger_object_ref,target_kind,target_ref,due_at,outbox_ref,state,created_operation_ref) "
            "VALUES (%s,%s,'build_attempt',%s,'postgres_relation',%s,%s,%s,'running',%s)",
            (obligation, space, scope, payload["target_ref"], claimed, outbox, operation),
        )

    task = OneShotTaskInputV1(
        outbox_ref=outbox,
        operation_ref=operation,
        attempt_count=1,
        task_code="kb-deletion-once",
        candidate_lock_digest="sha256:" + "a" * 64,
        version_manifest_digest="sha256:" + "b" * 64,
        database_claimed_at=claimed,
        host_boot_id="12345678-1234-4234-8234-123456789abc",
        preclaim_boottime_ns=1,
        profile_deadline_boottime_ns=(1 << 64) - 1,
        task_input=payload,
    )
    endpoints = KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.REMOTE_INTEGRATION)

    def connect_maintenance(**_kwargs: object) -> Any:
        connection = pg18.connect("control")
        connection.autocommit = True
        return connection

    monkeypatch.setattr(
        deletion, "open_postgres_transaction_connection", lambda *_args, **_kwargs: pg18.connect("control")
    )
    monkeypatch.setattr(deletion, "open_postgres_maintenance_connection_v1", connect_maintenance)
    observed = deletion.run_postgres_deletion_once_v1(task, observation_only=True, endpoints=endpoints)
    assert observed["target_absent"] is False
    with pg18.connect("control") as connection, connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        with pytest.raises(pg18.driver.errors.NoDataFound), connection.transaction():
            cursor.execute(
                "SELECT kb_control.read_postgres_deletion_v1(%s,%s,1,%s::jsonb)",
                (outbox, operation, json.dumps({**payload, "target_ref": "wrong"})),
            )
    with (
        pg18.connect("control") as connection,
        connection.transaction(force_rollback=True),
        connection.cursor() as cursor,
    ):
        for result in ({**observed, "target_ref": "wrong"}, {**observed, "extra": True}):
            with pytest.raises(pg18.driver.errors.RaiseException), connection.transaction():
                _complete_outbox(
                    cursor,
                    outbox_ref=outbox,
                    terminal_state="failed",
                    external_result_digest=_digest("forged"),
                    verified_result=result,
                )
        failed = _complete_outbox(
            cursor,
            outbox_ref=outbox,
            terminal_state="failed",
            external_result_digest=hashlib.sha256(canonical_json_bytes_v1(observed)).digest(),
            verified_result=observed,
        )
        assert failed["state"] == "failed"
        assert _read_operation(cursor, operation)[3] == "failed_retryable"
    # 实际 VACUUM / CHECKPOINT / 退休记录使用原输入；WAL 受系统保留时不能报告成功。
    try:
        maintained = deletion.run_postgres_deletion_once_v1(task, observation_only=False, endpoints=endpoints)
    except deletion.PostgresDeletionPending as error:
        assert str(error) == "postgres_deletion_residue_present"
    else:
        assert maintained["target_absent"] is True
    current = deletion._read_snapshot(task, endpoints)
    assert not current.remaining_paths and not current.rewrite_relations
    assert current.retirement_wal_file is not None
    repeated = deletion._read_snapshot(task, endpoints)
    assert repeated.retirement_wal_file == current.retirement_wal_file


def _deletion_result(task: Mapping[str, object]) -> tuple[bytes, Mapping[str, object]]:
    """提供PG应用删除结果给SQL合同测试；合成证据不冒充实际关系重写与WAL退休。"""
    payload = task["payload"]
    assert isinstance(payload, Mapping) and payload["target_kind"] in {"cache", "grounded_answer"}
    context = payload["server_governance_context"]
    assert isinstance(context, Mapping)
    now = datetime.now(UTC)
    result = ApplicationPostgresDeletionResultV1.from_observation(
        {
            "deletion_obligation_ref": payload["obligation_ref"],
            "application_database_identity_digest": "sha256:" + _digest("application-postgres").hex(),
            "cleanup_revision": context["effect_revision"],
            "logical_record_inventory_digest": "sha256:" + _digest("logical-records").hex(),
            "relation_rewrite_inventory_digest": "sha256:" + _digest("relation-rewrites").hex(),
            "physical_inventory_digest": "sha256:" + _digest("physical-inventory").hex(),
            "wal_retired_through": "000000010000000000000001",
            "external_record_inventory_digest": "sha256:" + _digest("external-records").hex(),
            "new_backup_safe_after": now,
            "completed_at": now,
        }
    ).to_object()
    return hashlib.sha256(canonical_json_bytes_v1(result)).digest(), result


@pytest.mark.parametrize("fault", [None, "boolean_revision", "unsafe_integer", "extra_field"])
def test_postgres_application_deletion_canonical_bytes_match_python(
    pg18: _Pg18Harness, fault: str | None,
) -> None:
    """真实SQL规范化与11字段Python结果使用同一字节，拒绝布尔修订、非安全整数和额外字段。"""
    _, result = _deletion_result({"payload": {
        "target_kind": "cache", "obligation_ref": _uuid7(9901), "server_governance_context": {"effect_revision": 1},
    }})
    unsigned = {key: value for key, value in result.items() if key != "result_digest"}
    if fault == "boolean_revision":
        unsigned["cleanup_revision"] = True
    elif fault == "unsafe_integer":
        unsigned["cleanup_revision"] = 9_007_199_254_740_992
    elif fault == "extra_field":
        unsigned["unexpected_evidence"] = "invalid"
    with pg18.connect() as connection:
        if fault is None:
            with connection.transaction():
                connection.execute("SET LOCAL ROLE kb_control_owner")
                row = connection.execute(
                    "SELECT kb_control.canonical_application_deletion_result_v1(%s::jsonb)",
                    (json.dumps(unsigned),),
                ).fetchone()
                assert bytes(row[0]) == canonical_json_bytes_v1(unsigned)
                assert result["result_digest"] == "sha256:" + hashlib.sha256(bytes(row[0])).hexdigest()
        else:
            with pytest.raises(pg18.driver.Error) as failure, connection.transaction():
                connection.execute("SET LOCAL ROLE kb_control_owner")
                connection.execute(
                    "SELECT kb_control.canonical_application_deletion_result_v1(%s::jsonb)",
                    (json.dumps(unsigned),),
                )
            assert failure.value.sqlstate == "P0001"
            assert failure.value.diag.message_primary == "application_result_canonical_shape_invalid"


def _read_terminal(pg18: _Pg18Harness, outbox_ref: str, attempt: int) -> tuple[str, int] | None:
    """独立只读快照证明已提交原尝试；不复用完成事务的未提交可见性。"""
    with pg18.connect("control") as connection:
        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        row = connection.execute(
            "SELECT state,attempt_count FROM kb_control.read_one_shot_terminal_task_v1(%s,%s)",
            (outbox_ref, attempt),
        ).fetchone()
        return None if row is None else (str(row[0]), int(row[1]))


def _read_application_terminal(pg18: _Pg18Harness, outbox_ref: str, attempt: int) -> tuple[str, int] | None:
    """应用清理使用自己的终态纯读函数，不以 one-shot 读取代替原义务采用证明。"""
    with pg18.connect("control") as connection:
        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        row = connection.execute(
            "SELECT state,attempt_count FROM kb_control.read_application_terminal_task_v1(%s,%s)",
            (outbox_ref, attempt),
        ).fetchone()
        return None if row is None else (str(row[0]), int(row[1]))


@pytest.fixture
def registered_public_space(pg18: _Pg18Harness) -> Iterator[_RegisteredSpace]:
    """登记一个平台公共空间，供公共解析和唯一映射断言复用。"""

    operation_ref = _uuid7(3)
    request_digest = _digest("register-public-space")
    _delete_registered_space(pg18, operation_ref)
    try:
        with pg18.connect("control") as connection, connection.transaction(), connection.cursor() as cursor:
            space = _register_space(
                cursor,
                operation_ref=operation_ref,
                audience_kind="platform_public",
                organization_context_ref=None,
                request_digest=request_digest,
            )
        yield space
    finally:
        _delete_registered_space(pg18, operation_ref)


def _assert_difference_kind(
    difference: CatalogDifference,
    *,
    expected_fragment: str,
    expected_collection: str,
) -> None:
    """核对目录拒绝来自预期的缺项、多项或结构差异，而不是无关连接错误。"""

    collection = getattr(difference, expected_collection)
    assert any(expected_fragment in row for row in collection)


def test_fresh_install_is_complete_and_second_apply_is_exact_no_op(pg18: _Pg18Harness) -> None:
    """空库首次安装后目录精确一致，同一安装器再次执行只返回 no_op。"""

    expected = locked_catalog_snapshot()
    assert pg18.initial_result.status == "applied"
    assert compare_catalog_snapshot(expected, pg18.initial_result.after).is_empty

    with pg18.connect() as connection:
        repeated = apply_catalog_schema(connection)
        actual = read_catalog_snapshot(connection)

    assert repeated.status == "no_op"
    assert compare_catalog_snapshot(expected, actual).is_empty


@pytest.mark.parametrize(
    ("dataset_role", "expected_failure"),
    (
        ("version_evaluation", "evaluation_preparation_sources_unavailable"),
        ("internal_development", "evaluation_preparation_input_invalid"),
    ),
)
def test_evaluation_preparation_accepts_current_wire_schema_before_source_validation(
    pg18: _Pg18Harness,
    registered_space: _RegisteredSpace,
    dataset_role: Literal["version_evaluation", "internal_development"],
    expected_failure: str,
) -> None:
    """真实控制登录先接受当前规范字段；文档拟稿入口只接版本评测用途。"""

    assert registered_space.organization_context_ref is not None
    request = EvaluationPreparationRequestV1(
        operation_ref=_uuid7(240),
        space_ref=registered_space.space_ref,
        dataset_ref=_uuid7(241),
        organization_context_ref=registered_space.organization_context_ref,
        created_by="test_user",
        created_by_identity_source="workbench",
        predecessor_digest=None,
        source_version_refs=(_uuid7(242),),
        data_basis="synthetic",
        dataset_role=dataset_role,
    )
    with pg18.connect("control") as connection, connection.cursor() as cursor:
        with pytest.raises(pg18.driver.errors.RaiseException, match=expected_failure):
            cursor.execute(
                "SELECT kb_control.accept_evaluation_preparation_v1(%s,%s)",
                (request.canonical_bytes, 10020),
            )
        connection.rollback()


@pytest.mark.parametrize(
    ("mutation", "fragment", "collection"),
    (
        (
            "CREATE TABLE kb_control.integration_unexpected_object (value integer)",
            "integration_unexpected_object",
            "unexpected",
        ),
        (
            "DROP FUNCTION kb_control.read_access_state_v1()",
            "read_access_state_v1",
            "missing",
        ),
        (
            "ALTER TABLE kb_control.space_registry ALTER COLUMN space_ref SET (n_distinct = 17)",
            "space_registry",
            "mismatched",
        ),
        (
            'CREATE COLLATION public.local_sort FROM pg_catalog."C"',
            "unmanaged_objects:public",
            "unexpected",
        ),
        (
            "CREATE TEXT SEARCH DICTIONARY public.words (TEMPLATE = pg_catalog.simple)",
            "unmanaged_objects:public",
            "unexpected",
        ),
        (
            "SELECT pg_catalog.lo_from_bytea(0, 'retained'::bytea)",
            "unmanaged_objects:large_object",
            "unexpected",
        ),
        (
            "CREATE PUBLICATION existing_feed",
            "unmanaged_objects:publication",
            "unexpected",
        ),
    ),
    ids=(
        "unexpected-project-object", "partial-project-catalog", "user-column-option",
        "public-collation", "public-dictionary", "large-object", "replication-publication",
    ),
)
def test_project_catalog_drift_fails_closed(
    pg18: _Pg18Harness,
    mutation: str,
    fragment: str,
    collection: str,
) -> None:
    """已登记结构异常或出现未受管对象时，拒绝把数据库视为当前版本，并回滚测试变更。"""

    with (
        pg18.connect() as connection,
        connection.transaction(force_rollback=True),
        connection.cursor() as cursor,
    ):
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute(mutation)
        cursor.execute("RESET ROLE")
        with pytest.raises(PostgresCatalogMismatchError) as captured:
            apply_catalog_schema(connection)
        _assert_difference_kind(
            captured.value.difference,
            expected_fragment=fragment,
            expected_collection=collection,
        )

    with pg18.connect() as connection:
        assert compare_catalog_snapshot(locked_catalog_snapshot(), read_catalog_snapshot(connection)).is_empty


@pytest.mark.parametrize("role", tuple(_ROLE_DSN_ENV))
def test_login_roles_have_only_their_exact_function_and_view_permissions(
    pg18: _Pg18Harness,
    role: str,
) -> None:
    """真实登录权限对照唯一建库合同，不在测试中维护第二份函数和表名单。"""

    with pg18.connect(role) as connection, connection.transaction(), connection.cursor() as cursor:
        cursor.execute("SELECT CURRENT_USER")
        login = str(cursor.fetchone()[0])
        grants = [row.split("|") for row in locked_catalog_snapshot().grants if row.split("|", 1)[0] == login]
        expected_functions = frozenset(
            item[2] for item in grants if item[1] == "FUNCTION" and item[2].startswith(("kb_control.", "kb_catalog."))
        )
        expected_relation_privileges = frozenset(
            (*item[2].split("."), item[3]) for item in grants if item[1] in {"TABLE", "VIEW"}
        )
        cursor.execute(
            """
            SELECT namespace.nspname || '.' || procedure.proname
              FROM pg_catalog.pg_proc AS procedure
              JOIN pg_catalog.pg_namespace AS namespace
                ON namespace.oid = procedure.pronamespace
             WHERE namespace.nspname IN ('kb_control', 'kb_catalog')
               AND pg_catalog.has_function_privilege(CURRENT_USER, procedure.oid, 'EXECUTE')
             ORDER BY procedure.proname
            """
        )
        executable = frozenset(str(row[0]) for row in cursor.fetchall())
        cursor.execute(
            """
            SELECT namespace.nspname AS table_schema, relation.relname AS table_name, privilege.privilege_type
              FROM pg_catalog.pg_class AS relation
              JOIN pg_catalog.pg_namespace AS namespace ON namespace.oid=relation.relnamespace
              CROSS JOIN LATERAL pg_catalog.aclexplode(
                  pg_catalog.acldefault('r',relation.relowner)) AS privilege
             WHERE namespace.nspname IN ('kb_control', 'kb_catalog') AND relation.relkind IN ('r','p','v','m')
               AND pg_catalog.has_table_privilege(CURRENT_USER,relation.oid,privilege.privilege_type)
             ORDER BY namespace.nspname, relation.relname, privilege.privilege_type
            """
        )
        relation_privileges = frozenset((str(row[0]), str(row[1]), str(row[2])) for row in cursor.fetchall())

    assert executable == expected_functions
    assert relation_privileges == expected_relation_privileges


@pytest.mark.parametrize("role", tuple(_ROLE_DSN_ENV))
def test_no_service_login_can_read_owner_tables_directly(pg18: _Pg18Harness, role: str) -> None:
    """三个服务登录角色均只能调用函数或查询安全视图，不能直接读取 owner 表。"""

    with (
        pg18.connect(role) as connection,
        pytest.raises(pg18.driver.errors.InsufficientPrivilege),
        connection.transaction(),
        connection.cursor() as cursor,
    ):
        cursor.execute("SELECT operation_ref FROM kb_control.operation LIMIT 1")


@pytest.mark.parametrize("role", tuple(_ROLE_DSN_ENV))
def test_no_service_login_can_assume_an_owner_role(pg18: _Pg18Harness, role: str) -> None:
    """服务登录角色不能借助 SET ROLE 绕过函数和安全视图边界。"""

    with (
        pg18.connect(role) as connection,
        pytest.raises(pg18.driver.errors.InsufficientPrivilege),
        connection.transaction(),
        connection.cursor() as cursor,
    ):
        cursor.execute("SET ROLE kb_control_owner")


def test_database_use_admission_matches_product_policy(
    pg18: _Pg18Harness, registered_space: _RegisteredSpace,
) -> None:
    """数据库独立接受产品用途并拒绝合成用途，目录回读保留原用途。"""
    with pg18.connect("query") as connection, connection.cursor() as cursor:
        cursor.execute(
            "SELECT use_context FROM kb_control.resolve_message_knowledge_scope_v1(%s,%s)",
            (registered_space.space_ref, registered_space.organization_context_ref),
        )
        actual = cursor.fetchone()
        assert actual == (GENERAL_KNOWLEDGE_POLICY_V1.default_use_context,)
        assert GENERAL_KNOWLEDGE_POLICY_V1.supported_use_contexts == frozenset(actual)
    operation_ref = _uuid7(99190)
    with (
        pytest.raises(pg18.driver.errors.CheckViolation) as rejected,
        pg18.connect("control") as connection,
        connection.transaction(),
        connection.cursor() as cursor,
    ):
        _apply_command(
            cursor, operation_ref=operation_ref, space_ref=None, command_type="space.register.v1",
            request_digest=_digest("unsupported-product-use"), expected_access_revision=None,
            payload={"audience_kind": "organization_private", "organization_context_ref": "synthetic-organization",
                     "use_context": "synthetic_research"},
        )
    assert rejected.value.diag.constraint_name == "space_registry_use_context_check"
    with pg18.connect() as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute("SELECT operation_ref FROM kb_control.operation WHERE operation_ref=%s", (operation_ref,))
        assert cursor.fetchone() is None


def test_registered_space_is_resolved_and_read_only_after_exact_query_binding(
    pg18: _Pg18Harness,
    registered_space: _RegisteredSpace,
) -> None:
    """查询登录角色先解析组织空间、再绑定同一空间，才能读到其访问状态。"""

    with pg18.connect("query") as connection, connection.transaction(), connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT space_ref, state, access_revision, pending_access_revision,
                   pending_access_change_digest, pending_access_operation_ref,
                   active_knowledge_version_ref
              FROM kb_control.resolve_knowledge_scope_v1(
                  'organization_private', %s::text, 'general_assistance'
              )
            """,
            (registered_space.organization_context_ref,),
        )
        resolved = cursor.fetchone()
        assert resolved is not None
        assert (str(resolved[0]), *resolved[1:4]) == (
            registered_space.space_ref,
            "active",
            1,
            None,
        )
        assert tuple(resolved[4:7]) == (None, None, None)

        cursor.execute("SELECT kb_control.set_query_space_v1(%s::uuid)", (registered_space.space_ref,))
        cursor.execute(
            """
            SELECT space_ref, state, access_revision, pending_access_revision
              FROM kb_control.read_access_state_v1()
            """
        )
        access_state = cursor.fetchone()
        assert access_state is not None
        assert (str(access_state[0]), *access_state[1:4]) == (
            registered_space.space_ref,
            "active",
            1,
            None,
        )
        cursor.execute(
            """
            SELECT record_kind, record_ref
              FROM kb_control.query_space_access_v1
             ORDER BY record_kind, record_ref
            """
        )
        assert cursor.fetchall() == [("space", registered_space.space_ref)]

        cursor.execute("SELECT kb_control.set_query_space_v1(%s::uuid)", (_uuid7(99),))
        cursor.execute("SELECT space_ref FROM kb_control.read_access_state_v1()")
        assert cursor.fetchone() is None

        # 空间表达式按语句求值；同一连接不能保留上一条语句的空间或允许结论。
        for selected in ("", "invalid-space", registered_space.space_ref):
            cursor.execute("SELECT set_config('kb_control.space_ref', %s, true)", (selected,))
            cursor.execute("SELECT record_ref FROM kb_control.query_space_access_v1 WHERE record_kind='space'")
            expected = [(registered_space.space_ref,)] if selected == registered_space.space_ref else []
            assert cursor.fetchall() == expected


def test_private_and_public_scope_resolution_fail_closed_on_zero_wrong_and_multiple_mappings(
    pg18: _Pg18Harness,
    registered_space: _RegisteredSpace,
    registered_public_space: _RegisteredSpace,
) -> None:
    """两类空间只接受唯一精确映射；缺失、错误组织或第二条活动映射均关闭。"""

    with pg18.connect("query") as connection, connection.transaction(), connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT space_ref FROM kb_control.resolve_knowledge_scope_v1(
                'platform_public', NULL::text, 'general_assistance'
            )
            """
        )
        public_row = cursor.fetchone()
        assert public_row is not None and str(public_row[0]) == registered_public_space.space_ref

        for audience_kind, organization_ref, use_context in (
            ("platform_public", "unexpected-organization", "general_assistance"),
            ("organization_private", "missing-organization", "general_assistance"),
            ("organization_private", registered_space.organization_context_ref, "missing-context"),
        ):
            cursor.execute(
                """
                SELECT space_ref FROM kb_control.resolve_knowledge_scope_v1(
                    %s::text, %s::text, %s::text
                )
                """,
                (audience_kind, organization_ref, use_context),
            )
            assert cursor.fetchone() is None

    with pg18.connect("control") as connection, connection.transaction(), connection.cursor() as cursor:
        for sequence, audience_kind, organization_ref, label in (
            (4, "platform_public", None, "duplicate-public-space"),
            (
                5,
                "organization_private",
                registered_space.organization_context_ref,
                "duplicate-private-space",
            ),
        ):
            with (
                pytest.raises(pg18.driver.errors.UniqueViolation),
                connection.transaction(),
            ):
                _register_space(
                    cursor,
                    operation_ref=_uuid7(sequence),
                    audience_kind=audience_kind,
                    organization_context_ref=organization_ref,
                    request_digest=_digest(label),
                )


def test_cross_space_version_operation_reference_is_rejected_by_database(
    pg18: _Pg18Harness,
    registered_space: _RegisteredSpace,
) -> None:
    """版本不能借用另一空间的创建操作，跨空间组合外键在数据库层拒绝。"""

    other_operation_ref = _uuid7(6)
    _delete_registered_space(pg18, other_operation_ref)
    try:
        with pg18.connect("control") as connection, connection.transaction(), connection.cursor() as cursor:
            other_space = _register_space(
                cursor,
                operation_ref=other_operation_ref,
                audience_kind="organization_private",
                organization_context_ref="integration-a-owner-other-organization",
                request_digest=_digest("register-other-space"),
            )

        with (
            pg18.connect() as connection,
            connection.transaction(force_rollback=True),
            connection.cursor() as cursor,
        ):
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            with (
                pytest.raises(pg18.driver.errors.ForeignKeyViolation),
                connection.transaction(),
            ):
                cursor.execute(
                    """
                    INSERT INTO kb_control.knowledge_version (
                        space_ref, knowledge_version_ref, source_snapshot_ref,
                        built_access_revision, build_input_digest, state,
                        state_revision, created_operation_ref
                    ) VALUES (
                        %s::uuid, %s::uuid, 'integration-cross-space-snapshot',
                        1, %s::bytea, 'building', 1, %s::uuid
                    )
                    """,
                    (
                        other_space.space_ref,
                        _uuid7(7),
                        _digest("cross-space-version"),
                        registered_space.operation_ref,
                    ),
                )
            cursor.execute("RESET ROLE")
    finally:
        _delete_registered_space(pg18, other_operation_ref)


@pytest.mark.parametrize("part", ["attachments/data.xlsx", None])
def test_import_failure_diagnostics_bind_manifest_and_terminal_operation(
    pg18: _Pg18Harness, registered_space: _RegisteredSpace, part: str | None,
) -> None:
    """真实入口拒绝错文件和宿主位置；终态投影完整保留诊断，包括未定位部件的空值。"""
    operation, package, claim = (_uuid7(number) for number in (8501, 8502, 8503))
    manifest = canonical_json_bytes_v1({"objects": [{"relative_path": "document.docx"}]})
    detail = {"stage": "parsing", "file": "document.docx", "part": part,
              "object_type": "embedded_workbook", "reason_code": "workbook_structure_invalid"}
    with pg18.connect() as connection, connection.transaction(), connection.cursor() as cursor:
        for setting in ("kb_control.space_ref", "kb_catalog.space_ref"):
            cursor.execute("SELECT pg_catalog.set_config(%s,%s,true)", (setting, registered_space.space_ref))
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute("""
            INSERT INTO kb_control.operation(operation_ref,space_ref,command_type,request_digest,
                import_manifest_digest,caller_uid,state)
            VALUES(%s::uuid,%s::uuid,'import_package.accept.v1',%s,%s,10020,'running')
        """, (operation, registered_space.space_ref, _digest("diagnostic-request"), hashlib.sha256(manifest).digest()))
        cursor.execute("SET LOCAL ROLE kb_catalog_owner")
        cursor.execute("""
            INSERT INTO kb_catalog.import_package(space_ref,import_package_ref,manifest_canonical_bytes,manifest_digest,
                producer_identity_source,producer_ref,object_count,total_size_bytes,state,processing_stage,
                processing_revision,processing_claim_ref,processing_claim_expires_at,processing_last_heartbeat_at,
                processing_operation_ref)
            VALUES(%s::uuid,%s::uuid,%s,%s,'workbench','diagnostic-test',1,1,'processing','parse',
                   1,%s::uuid,now()+interval '1 hour',now(),%s::uuid)
        """, (registered_space.space_ref, package, manifest, hashlib.sha256(manifest).digest(), claim, operation))
    try:
        with pg18.connect("import_build") as connection, connection.transaction(), connection.cursor() as cursor:
            statement = """
                SELECT state,terminal_operation_ref FROM kb_control.advance_import_package(
                    %s::uuid,%s::uuid,1,%s::uuid,NULL,NULL,'failed_retryable',
                    ARRAY['workbook_structure_invalid']::text[],%s::jsonb)
            """
            for invalid in (detail | {"file": "other.docx"}, detail | {"part": "/host/private/file.xlsx"}):
                with (
                    pytest.raises(pg18.driver.Error, match="import_failure_detail_binding_invalid"),
                    connection.transaction(),
                ):
                    cursor.execute(statement, (registered_space.space_ref, package, claim, json.dumps([invalid])))
            cursor.execute(statement, (registered_space.space_ref, package, claim, json.dumps([detail])))
            state, terminal_operation = cursor.fetchone()
            assert state == "failed_retryable" and str(terminal_operation) == operation
        with pg18.connect("control") as connection, connection.transaction(), connection.cursor() as cursor:
            cursor.execute(
                "SELECT state,status_detail FROM kb_control.read_operation_status_v1(%s::uuid)", (operation,),
            )
            state, status = cursor.fetchone()
            assert state == "failed_retryable" and status["import_diagnostics"] == [detail]
            assert status["progress"]["task_types"] == []
            authority = {"role": "platform_admin", "actor": {
                "identity_source": "workbench", "user_account_ref": "stage-reader",
                "organization_context_ref": registered_space.organization_context_ref,
                "department_refs": [], "position_refs": [],
                "effective_scope_refs": sorted(management_scope_refs_v1(ManagementRoleV1.PLATFORM_ADMIN)),
            }}
            cursor.execute("SELECT kb_control.read_processing_stages_v1(%s,%s::jsonb)",
                           (operation, json.dumps(authority)))
            stages = cursor.fetchone()[0]["items"]
            assert len(stages) == 1
            assert stages[0]["stage"] == "parse" and stages[0]["state"] == "failed"
            assert stages[0]["failure_code"] == "workbook_structure_invalid"
            assert stages[0]["started_at"] and stages[0]["completed_at"]
        # 关闭原连接后仍能读取同一真实尝试；没有 outbox 不再被误报为没有后台阶段。
        with pg18.connect("control") as connection, connection.cursor() as cursor:
            cursor.execute("SELECT kb_control.read_processing_stages_v1(%s,%s::jsonb)",
                           (operation, json.dumps(authority)))
            assert cursor.fetchone()[0]["items"] == stages
    finally:
        with pg18.connect() as connection, connection.transaction(), connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE kb_catalog_owner")
            cursor.execute(
                "DELETE FROM kb_catalog.import_package WHERE space_ref=%s::uuid AND import_package_ref=%s::uuid",
                (registered_space.space_ref, package),
            )


def test_pending_use_filters_one_source_without_widening_other_views(
    pg18: _Pg18Harness,
    registered_space: _RegisteredSpace,
) -> None:
    """真实 control 登录按原来源读取待确认资料，错误主体或组织不可见。"""
    prepared = False
    try:
        with pg18.connect() as connection, connection.transaction(), connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL DEFERRED")
            _insert_pending_use_chain(cursor, registered_space, ())
        prepared = True
        source_ref = _uuid7(100)

        def pending(organization: str, subject: str | None) -> list[dict[str, object]]:
            with pg18.connect("control") as connection, connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION READ ONLY")
                cursor.execute(
                    "SELECT record FROM kb_control.read_management_page_v1("
                    "'pending_use',%s,%s::uuid,%s::uuid,NULL,50,NULL)",
                    (organization, registered_space.space_ref, subject),
                )
                return [row[0] for row in cursor.fetchall()]

        organization = registered_space.organization_context_ref or ""
        all_sources = pending(organization, None)
        assert len(all_sources) == 1 and all_sources[0]["source_ref"] == source_ref
        assert all_sources[0]["source_version_ref"] == _uuid7(101)
        assert pending(organization, source_ref) == all_sources
        assert pending(organization, _uuid7(9100)) == []
        assert pending("another-organization", source_ref) == []
        with (
            pytest.raises(pg18.driver.errors.InsufficientPrivilege),
            pg18.connect("control") as connection,
            connection.cursor() as cursor,
        ):
            cursor.execute(
                "SELECT * FROM kb_catalog.pending_source_use_versions_v1(%s,now())",
                (registered_space.space_ref,),
            )
        with (
            pytest.raises(pg18.driver.errors.RaiseException, match="management_read_forbidden"),
            pg18.connect("control") as connection,
            connection.cursor() as cursor,
        ):
            cursor.execute("SET TRANSACTION READ ONLY")
            cursor.execute(
                "SELECT record FROM kb_control.read_management_page_v1(" "'sources',%s,%s::uuid,%s::uuid,NULL,50,NULL)",
                (organization, registered_space.space_ref, source_ref),
            )
    finally:
        if prepared:
            _delete_deletion_document(pg18, registered_space, expected_rows=1)


@pytest.mark.parametrize(
    ("relations", "remaining"),
    [
        (("supplements", "supplements"), (0, 1)),
        (("replaces",), ()),
        (("corrects",), ()),
        (("replaces", "supplements"), (1,)),
        (("supplements", "replaces"), (0,)),
    ],
)
@pytest.mark.parametrize("rights_expires_at", ["2100-01-01T00:00:00.000000Z", None])
def test_pending_use_keeps_version_members_until_confirmed_relations_apply(
    pg18: _Pg18Harness,
    registered_space: _RegisteredSpace,
    relations: tuple[str, ...],
    remaining: tuple[int, ...],
    rights_expires_at: str | None,
) -> None:
    """真实确认事务保留补充版本；替代关系生效前后使用同一关系判定与版本游标。"""
    from knowledge_base.domain.governance.rights import (
        SourceRightsConfirmationItemV1,
        SourceRightsConfirmPayloadV1,
        SourceUseTermsV1,
        SpaceUsageRuleSetPayloadV1,
    )

    organization = registered_space.organization_context_ref
    authority: dict[str, Any] = {"role": "organization_admin", "actor": {
        "identity_source": "workbench", "user_account_ref": "pending-use-admin",
        "organization_context_ref": organization, "department_refs": [], "position_refs": [],
        "effective_scope_refs": [],
    }}
    versions: tuple[str, ...] = ()

    def page(view: str = "pending_use", *, after: str | None = None, limit: int = 50,
             actor: Mapping[str, object] = authority) -> list[tuple[str, dict[str, Any]]]:
        with pg18.connect("control") as connection, connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION READ ONLY")
            cursor.execute(
                "SELECT record_ref,record FROM kb_control.read_management_page_v1("
                "%s,%s,%s::uuid,NULL,%s::uuid,%s,NULL,%s::jsonb)",
                (view, organization, registered_space.space_ref, after, limit, json.dumps(actor)),
            )
            return [(str(ref), record) for ref, record in cursor.fetchall()]

    def confirm(selected: tuple[str, ...], access_revision: int, sequence: int) -> None:
        payload = SourceRightsConfirmPayloadV1(
            "pending-use-admin", 1,
            tuple(SourceRightsConfirmationItemV1(ref, None) for ref in sorted(selected)),
            operator_identity_source="workbench",
        ).to_canonical_object()
        with pg18.connect("control") as connection, connection.transaction(), connection.cursor() as cursor:
            assert _apply_command(
                cursor, operation_ref=_uuid7(sequence), space_ref=registered_space.space_ref,
                command_type="source.rights.confirm.v1", request_digest=_digest(f"pending-confirm-{sequence}"),
                expected_access_revision=access_revision, payload=payload, authority=authority,
            )[1] == "succeeded"

    try:
        with pg18.connect() as connection, connection.transaction(), connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL DEFERRED")
            inserted = _insert_pending_use_chain(cursor, registered_space, relations)
        versions = inserted
        initial = page()
        assert [ref for ref, _ in initial] == sorted(versions, reverse=True)
        assert all(ref == row["source_version_ref"] and row["source_ref"] == _uuid7(100)
                   and "current_source_version_ref" not in row for ref, row in initial)
        assert page(limit=1) == initial[:2]
        assert page(after=initial[0][0], limit=1) == initial[1:3]
        assert page("build_preparation")[0][1]["counts"]["pending"] == len(versions)
        assert page("build_preparation")[0][1]["source_governance_review"] == []
        owner = {**authority, "role": "member", "actor": {
            **authority["actor"], "user_account_ref": "integration-deletion",
        }}
        outsider = {**owner, "actor": {**owner["actor"], "user_account_ref": "another-member"}}
        assert page(actor=owner) == initial
        assert page(actor=outsider) == []
        terms = SourceUseTermsV1(
            "合成资料用途", "本次数据库测试的全部合成版本", "owner_permission", "测试资料的使用声明", None,
            "2020-01-01T00:00:00.000000Z", rights_expires_at,
        )
        with pg18.connect("control") as connection, connection.transaction(), connection.cursor() as cursor:
            assert _apply_command(
                cursor, operation_ref=_uuid7(9500), space_ref=registered_space.space_ref,
                command_type="space.usage_rule.set.v1", request_digest=_digest("pending-rule"),
                expected_access_revision=1, payload=SpaceUsageRuleSetPayloadV1(
                    "pending-use-admin", 0, terms, operator_identity_source="workbench",
                ).to_canonical_object(), authority=authority,
            )[1] == "succeeded"
        assert page() == initial
        confirm((versions[-1],), 1, 9501)
        unconfirmed = tuple(versions[index] for index in remaining)
        assert [ref for ref, _ in page()] == sorted(unconfirmed, reverse=True)
        preparation = page("build_preparation")[0][1]
        assert preparation["counts"]["pending"] == len(unconfirmed)
        assert [item["source_version_ref"] for item in preparation["source_governance_review"]] == [versions[-1]]
        assert preparation["changes"][0]["source_ref"] == _uuid7(100)
        assert preparation["changes"][0]["pending_update"] is bool(unconfirmed)
        if unconfirmed:
            confirm(unconfirmed, 2, 9502)
        assert page() == []
        final_preparation = page("build_preparation")[0][1]
        assert [item["source_version_ref"] for item in final_preparation["source_governance_review"]] == sorted(
            (*unconfirmed, versions[-1]),
        )
        assert final_preparation["changes"][0]["pending_update"] is False
    finally:
        if versions:
            _delete_pending_use_chain(pg18, registered_space, versions)


@pytest.mark.parametrize("window", ("not_started", "expired"))
@pytest.mark.parametrize("terms_from", ("rule", "exception"))
def test_source_use_confirmation_checks_database_time_and_rolls_back_batch(
    pg18: _Pg18Harness,
    registered_space: _RegisteredSpace,
    window: str,
    terms_from: str,
) -> None:
    """规则可提前配置；实际确认按数据库受理时点核验，失效例外不能留下同批部分授权。"""
    from knowledge_base.domain.governance.rights import (
        SourceRightsConfirmationItemV1,
        SourceRightsConfirmPayloadV1,
        SourceUseTermsV1,
        SpaceUsageRuleSetPayloadV1,
    )

    authority = {"role": "organization_admin", "actor": {
        "identity_source": "workbench", "user_account_ref": "usage-window-admin",
        "organization_context_ref": registered_space.organization_context_ref,
        "department_refs": [], "position_refs": [], "effective_scope_refs": [],
    }}
    versions: tuple[str, ...] = ()
    rule_operation, confirmation_operation = _uuid7(9600), _uuid7(9601)
    try:
        with pg18.connect() as connection, connection.transaction(), connection.cursor() as cursor:
            cursor.execute("SELECT clock_timestamp()")
            observed = cursor.fetchone()[0]
            assert isinstance(observed, datetime)
            cursor.execute("SET CONSTRAINTS ALL DEFERRED")
            inserted = _insert_pending_use_chain(cursor, registered_space, ("supplements",))
        versions = inserted

        def timestamp(days: int) -> str:
            return (observed + timedelta(days=days)).astimezone(UTC).isoformat(
                timespec="microseconds",
            ).replace("+00:00", "Z")

        valid = SourceUseTermsV1(
            "合成资料用途", "本次数据库测试的合成版本", "owner_permission", "合成资料的明确使用声明", None,
            timestamp(-1), timestamp(1),
        )
        unavailable = replace(valid, valid_from=timestamp(1 if window == "not_started" else -2),
                              expires_at=timestamp(2 if window == "not_started" else -1))
        rule = unavailable if terms_from == "rule" else valid
        with pg18.connect("control") as connection, connection.transaction(), connection.cursor() as cursor:
            assert _apply_command(
                cursor, operation_ref=rule_operation, space_ref=registered_space.space_ref,
                command_type="space.usage_rule.set.v1", request_digest=_digest("window-rule"),
                expected_access_revision=1, payload=SpaceUsageRuleSetPayloadV1(
                    "usage-window-admin", 0, rule, operator_identity_source="workbench",
                ).to_canonical_object(), authority=authority,
            )[1] == "succeeded"

        confirmation = SourceRightsConfirmPayloadV1(
            "usage-window-admin", 1,
            tuple(SourceRightsConfirmationItemV1(
                version, unavailable if terms_from == "exception" and version == versions[-1] else None,
            ) for version in sorted(versions)),
            operator_identity_source="workbench",
        ).to_canonical_object()
        with (
            pytest.raises(pg18.driver.errors.RaiseException, match="source_rights_window_unavailable"),
            pg18.connect("control") as connection, connection.transaction(), connection.cursor() as cursor,
        ):
            _apply_command(
                cursor, operation_ref=confirmation_operation, space_ref=registered_space.space_ref,
                command_type="source.rights.confirm.v1", request_digest=_digest("window-confirmation"),
                expected_access_revision=1, payload=confirmation, authority=authority,
            )

        with pg18.connect() as connection, connection.transaction(), connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE kb_catalog_owner")
            cursor.execute(
                "SELECT source_version_ref::text,rights_basis_ref,rights_declaration_ref,rights_expires_at,"
                "rights_confirmation_record FROM kb_catalog.source_version WHERE space_ref=%s "
                "ORDER BY source_version_ref",
                (registered_space.space_ref,),
            )
            assert cursor.fetchall() == [(version, None, None, None, None) for version in sorted(versions)]
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            cursor.execute(
                "SELECT access_revision,pending_access_revision,usage_rule_revision,usage_rule->'terms' "
                "FROM kb_control.space_registry WHERE space_ref=%s", (registered_space.space_ref,),
            )
            assert cursor.fetchone() == (1, None, 1, rule.to_canonical_object())
            cursor.execute("SELECT count(*) FROM kb_control.operation WHERE operation_ref=%s",
                           (confirmation_operation,))
            assert cursor.fetchone() == (0,)
        with pg18.connect("control") as connection, connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION READ ONLY")
            cursor.execute(
                "SELECT record_ref::text FROM kb_control.read_management_page_v1("
                "'pending_use',%s,%s::uuid,NULL,NULL,50,NULL,%s::jsonb)",
                (registered_space.organization_context_ref, registered_space.space_ref, json.dumps(authority)),
            )
            assert [row[0] for row in cursor.fetchall()] == sorted(versions, reverse=True)
    finally:
        if versions:
            _delete_pending_use_chain(pg18, registered_space, versions)


def test_source_release_candidates_check_frozen_members_and_seal(
    pg18: _Pg18Harness,
    registered_space: _RegisteredSpace,
) -> None:
    """候选按冻结来源准确投影；跨组织不可见，缺封存证明不能报告已采用。"""
    source_ref, source_version_ref = _uuid7(100), _uuid7(101)
    build_ref, knowledge_ref, attempt_ref = _uuid7(9001), _uuid7(9002), _uuid7(9003)
    collection_ref = "kb_" + registered_space.space_ref.replace("-", "") + "_" + attempt_ref.replace("-", "")
    lineage = {
        "effective_at": "2020-01-01T00:00:00+00:00",
        "relation_kind": "initial",
        "source_lineage_ref": _uuid7(107),
        "source_version_ref": source_version_ref,
        "space_ref": registered_space.space_ref,
    }
    manifest = {
        "lineage_declarations": [lineage],
        "objects": [
            {"source_object_ref": _uuid7(103), "source_version_ref": source_version_ref},
        ],
    }
    manifest_digest = hashlib.sha256(canonical_json_bytes_v1(manifest)).digest()
    manifest_bytes = canonical_json_bytes_v1(
        {
            **manifest,
            "manifest_digest": "sha256:" + manifest_digest.hex(),
        }
    )
    build_bytes = canonical_json_bytes_v1({"payload": {"build_scope": "space"}})
    governance = {"sources": [{"source_ref": source_ref, "source_version_ref": source_version_ref}]}
    rights_basis_ref, rights_declaration_ref = _uuid7(9004), _uuid7(9005)
    rights_basis = {"basis_ref": rights_basis_ref, "valid_from": "2020-01-01T00:00:00+00:00"}
    rights_declaration = {
        "basis_ref": rights_basis_ref,
        "declaration_ref": rights_declaration_ref,
        "space_ref": registered_space.space_ref,
        "source_ref": source_ref,
        "source_version_ref": source_version_ref,
        "rights_expires_at": "2100-01-01T00:00:00+00:00",
    }
    prepared = False
    try:
        with pg18.connect() as connection, connection.transaction(), connection.cursor() as cursor:
            _insert_deletion_document(cursor, registered_space)
            cursor.execute(
                "UPDATE kb_catalog.import_package SET manifest_canonical_bytes=%s,manifest_digest=%s "
                "WHERE space_ref=%s::uuid AND import_package_ref=%s::uuid",
                (manifest_bytes, manifest_digest, registered_space.space_ref, _uuid7(102)),
            )
            cursor.execute(
                "UPDATE kb_catalog.source_version SET rights_basis_ref=%s::uuid,"
                "rights_declaration_ref=%s::uuid,rights_expires_at='2100-01-01'::timestamptz,"
                "rights_basis_record=%s::jsonb,rights_declaration_record=%s::jsonb "
                "WHERE space_ref=%s::uuid AND source_version_ref=%s::uuid",
                (
                    rights_basis_ref,
                    rights_declaration_ref,
                    json.dumps(rights_basis),
                    json.dumps(rights_declaration),
                    registered_space.space_ref,
                    source_version_ref,
                ),
            )
            cursor.execute("RESET ROLE")
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            cursor.execute(
                "INSERT INTO kb_control.operation(operation_ref,space_ref,command_type,request_digest,"
                "caller_uid,state,build_request_canonical_bytes) "
                "VALUES(%s::uuid,%s::uuid,'knowledge_version.build.v1',%s,10020,'accepted',%s)",
                (build_ref, registered_space.space_ref, hashlib.sha256(build_bytes).digest(), build_bytes),
            )
            cursor.execute(
                "UPDATE kb_control.operation SET build_governance_snapshot=%s::jsonb,state='running' "
                "WHERE operation_ref=%s::uuid",
                (json.dumps(governance), build_ref),
            )
            cursor.execute(
                "INSERT INTO kb_control.knowledge_version(space_ref,knowledge_version_ref,source_snapshot_ref,"
                "built_access_revision,build_input_digest,state,state_revision,created_operation_ref) "
                "VALUES(%s::uuid,%s::uuid,'candidate-test',1,%s,'building',1,%s::uuid)",
                (registered_space.space_ref, knowledge_ref, _digest("candidate-test"), build_ref),
            )
        prepared = True

        def candidates(organization: str) -> list[dict[str, object]]:
            with pg18.connect("control") as connection, connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION READ ONLY")
                cursor.execute(
                    "SELECT record FROM kb_control.read_management_page_v1("
                    "'source_release_candidates',%s,%s::uuid,%s::uuid,NULL,50,NULL)",
                    (organization, registered_space.space_ref, source_ref),
                )
                return [row[0] for row in cursor.fetchall()]

        assert candidates("another-organization") == []
        assert candidates(registered_space.organization_context_ref or "") == [
            {
                "knowledge_version_ref": knowledge_ref,
                "state": "building",
                "revision": "1",
                "operation_ref": build_ref,
                "source_count": 1,
                "member_source_version_refs": [source_version_ref],
                "current_source_version_refs": [source_version_ref],
                "membership": "current",
                "membership_basis": "planned",
            }
        ]

        with pg18.connect() as connection, connection.transaction(), connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            cursor.execute(
                "INSERT INTO kb_control.build_attempt(space_ref,attempt_ref,knowledge_version_ref,state,"
                "collection_ref,writer_credential_ref,credential_expires_at,started_at,created_operation_ref) "
                "VALUES(%s::uuid,%s::uuid,%s::uuid,'running',%s,%s::uuid,"
                "current_timestamp+interval '24 hours',current_timestamp,%s::uuid)",
                (registered_space.space_ref, attempt_ref, knowledge_ref, collection_ref, _uuid7(9006), build_ref),
            )
            cursor.execute(
                "UPDATE kb_control.knowledge_version SET state='ready',state_revision=2,"
                "accepted_attempt_ref=%s::uuid,collection_ref=%s WHERE knowledge_version_ref=%s::uuid",
                (attempt_ref, collection_ref, knowledge_ref),
            )
            cursor.execute(
                "UPDATE kb_control.operation SET state='succeeded',result_digest=%s,completed_at=now() "
                "WHERE operation_ref=%s::uuid",
                (_digest("candidate-completed"), build_ref),
            )
        sealed = candidates(registered_space.organization_context_ref or "")
        assert len(sealed) == 1
        assert sealed[0]["membership"] == "unverified"
        assert sealed[0]["membership_basis"] == "sealed"
        assert sealed[0]["member_source_version_refs"] == []

        freshness_ref, retrieval_ref = _uuid7(9007), _uuid7(9008)
        universe = {
            "schema_version": 1,
            "space_ref": registered_space.space_ref,
            "knowledge_version_ref": knowledge_ref,
            "source_versions": [{"source_ref": source_ref, "source_version_ref": source_version_ref}],
        }
        with pg18.connect() as connection, connection.transaction(), connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL DEFERRED")
            cursor.execute("SET LOCAL ROLE kb_catalog_owner")
            cursor.execute(
                "INSERT INTO kb_catalog.freshness_snapshot(space_ref,freshness_snapshot_ref,access_revision,"
                "knowledge_version_ref,source_version_universe_digest,source_items,supersession_digest,"
                "freshness_policy_digest,evaluated_at,valid_through,snapshot_digest) VALUES "
                "(%s::uuid,%s::uuid,1,%s::uuid,%s,%s::jsonb,%s,%s,now(),"
                "'2100-01-01'::timestamptz,%s)",
                (
                    registered_space.space_ref,
                    freshness_ref,
                    knowledge_ref,
                    hashlib.sha256(canonical_json_bytes_v1(universe)).digest(),
                    json.dumps([{"source_ref": source_ref, "source_version_ref": source_version_ref}]),
                    _digest("candidate-supersession"),
                    _digest("candidate-policy"),
                    _digest("candidate-snapshot"),
                ),
            )
            cursor.execute(
                "INSERT INTO kb_catalog.retrieval_manifest(space_ref,retrieval_manifest_ref,attempt_ref,"
                "knowledge_version_ref,collection_ref,point_count,evidence_unit_count,"
                "point_evidence_inventory_digest,qdrant_record_inventory_digest,collection_schema_digest,"
                "index_finalization_record_digest,manifest_digest,non_retrievable_segments) VALUES "
                "(%s::uuid,%s::uuid,%s::uuid,%s::uuid,%s,1,1,%s,%s,%s,%s,%s,%s)",
                (
                    registered_space.space_ref,
                    retrieval_ref,
                    attempt_ref,
                    knowledge_ref,
                    collection_ref,
                    _digest("candidate-points"),
                    _digest("candidate-qdrant"),
                    _digest("candidate-schema"),
                    _digest("candidate-finalization"),
                    _digest("candidate-manifest"),
                    b"[]",
                ),
            )
            cursor.execute("RESET ROLE")
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            cursor.execute(
                "UPDATE kb_control.build_attempt SET state='succeeded',retrieval_manifest_ref=%s::uuid,"
                "finished_at=now() WHERE space_ref=%s::uuid AND attempt_ref=%s::uuid",
                (retrieval_ref, registered_space.space_ref, attempt_ref),
            )
        verified = candidates(registered_space.organization_context_ref or "")
        assert len(verified) == 1
        assert verified[0]["membership"] == "current"
        assert verified[0]["membership_basis"] == "sealed"
        assert verified[0]["member_source_version_refs"] == [source_version_ref]
        delete_ref = _uuid7(9010)
        with pg18.connect("control") as connection, connection.transaction(), connection.cursor() as cursor:
            accepted = _apply_command(
                cursor,
                operation_ref=delete_ref,
                space_ref=registered_space.space_ref,
                command_type="knowledge_version.delete.v1",
                request_digest=_digest("candidate-delete"),
                expected_access_revision=1,
                payload={
                    "knowledge_version_ref": knowledge_ref,
                    "expected_version_revision": "2",
                },
            )
            assert accepted[1] == "running"
        with pg18.connect("control") as connection, connection.transaction(), connection.cursor() as cursor:
            inspected_task = _claim_outbox(cursor, action_code="inspect_next", task_type="kb-deletion-once")
            assert inspected_task is not None
            application_task = _claim_outbox(cursor, action_code="claim_inspected", task_type="kb-deletion-once")
            assert application_task is not None
            payload = application_task["payload"]
            assert isinstance(payload, dict) and payload["target_kind"] == "grounded_answer"
        attempt = application_task["attempt_count"]
        assert isinstance(attempt, int)
        assert (
            _read_application_terminal(
                pg18,
                str(application_task["outbox_ref"]),
                attempt,
            )
            is None
        )
        result_digest, result = _deletion_result(application_task)
        with pg18.connect("control") as connection, connection.transaction(), connection.cursor() as cursor:
            _complete_outbox(
                cursor,
                outbox_ref=str(application_task["outbox_ref"]),
                terminal_state="succeeded",
                external_result_digest=result_digest,
                verified_result=result,
            )
        assert _read_application_terminal(
            pg18,
            str(application_task["outbox_ref"]),
            attempt,
        ) == ("succeeded", 1)
        with pg18.connect() as connection:
            connection.execute("SET LOCAL ROLE kb_control_owner")
            assert connection.execute(
                "SELECT state,state_revision FROM kb_control.knowledge_version WHERE knowledge_version_ref=%s",
                (knowledge_ref,),
            ).fetchone() == ("inactive", 3)
            assert connection.execute(
                "SELECT state FROM kb_control.operation WHERE operation_ref=%s",
                (delete_ref,),
            ).fetchone() == ("running",)
    finally:
        if prepared:
            with pg18.connect() as connection, connection.transaction(), connection.cursor() as cursor:
                cursor.execute("SET CONSTRAINTS ALL DEFERRED")
                cursor.execute("SET LOCAL ROLE kb_catalog_owner")
                cursor.execute(
                    "DELETE FROM kb_catalog.freshness_snapshot WHERE space_ref=%s::uuid "
                    "AND freshness_snapshot_ref=%s::uuid",
                    (registered_space.space_ref, _uuid7(9007)),
                )
                cursor.execute(
                    "DELETE FROM kb_catalog.retrieval_manifest WHERE space_ref=%s::uuid "
                    "AND retrieval_manifest_ref=%s::uuid",
                    (registered_space.space_ref, _uuid7(9008)),
                )
                cursor.execute("RESET ROLE")
                cursor.execute("SET LOCAL ROLE kb_control_owner")
                cursor.execute(
                    "DELETE FROM kb_control.build_attempt WHERE space_ref=%s::uuid " "AND attempt_ref=%s::uuid",
                    (registered_space.space_ref, attempt_ref),
                )
                cursor.execute(
                    "DELETE FROM kb_control.knowledge_version WHERE space_ref=%s::uuid "
                    "AND knowledge_version_ref=%s::uuid",
                    (registered_space.space_ref, knowledge_ref),
                )
            _delete_deletion_document(pg18, registered_space, expected_rows=1)


def test_version_delete_without_catalog_waits_for_application_and_retains_terminal_identity(
    pg18: _Pg18Harness,
    registered_space: _RegisteredSpace,
) -> None:
    """无目录对象的失败版本仍按原修订和领取时间清理；合法结果采用后推进终态。"""
    build_ref, version_ref, delete_ref = _uuid7(9050), _uuid7(9051), _uuid7(9052)
    build_bytes = canonical_json_bytes_v1({"payload": {"build_scope": "space"}})
    with pg18.connect() as connection, connection.transaction(), connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute(
            "INSERT INTO kb_control.operation(operation_ref,space_ref,command_type,request_digest,caller_uid,"
            "state,result_digest,failure_code,completed_at,build_request_canonical_bytes) "
            "VALUES(%s,%s,'knowledge_version.build.v1',%s,10020,'failed_terminal',%s,'fixture_failed_build',now(),%s)",
            (
                build_ref,
                registered_space.space_ref,
                hashlib.sha256(build_bytes).digest(),
                _digest("failed-build-result"),
                build_bytes,
            ),
        )
        cursor.execute(
            "INSERT INTO kb_control.knowledge_version(space_ref,knowledge_version_ref,source_snapshot_ref,"
            "built_access_revision,build_input_digest,state,state_revision,created_operation_ref) "
            "VALUES(%s,%s,'fixture-failed-build',1,%s,'failed',2,%s)",
            (registered_space.space_ref, version_ref, _digest("failed-build-input"), build_ref),
        )
    request_digest = _digest("failed-version-delete")
    with pg18.connect("control") as connection, connection.transaction(), connection.cursor() as cursor:
        accepted = _apply_command(
            cursor,
            operation_ref=delete_ref,
            space_ref=registered_space.space_ref,
            command_type="knowledge_version.delete.v1",
            request_digest=request_digest,
            expected_access_revision=1,
            payload={"knowledge_version_ref": version_ref, "expected_version_revision": "2"},
        )
        assert accepted[1] == "running"
    with pg18.connect("control") as connection, connection.transaction(), connection.cursor() as cursor:
        inspected_task = _claim_outbox(cursor, action_code="inspect_next", task_type="kb-deletion-once")
        assert inspected_task is not None
        task = _claim_outbox(cursor, action_code="claim_inspected", task_type="kb-deletion-once")
        assert task is not None and task["operation_ref"] == delete_ref
        payload = task["payload"]
        assert isinstance(payload, dict)
        context = payload["server_governance_context"]
        assert isinstance(context, dict)
        assert context["effect_kind"] == "version_delete_accepted" and context["effect_revision"] == 2
        assert context["effect_ref"] == delete_ref and context["effect_digest"] == "sha256:" + request_digest.hex()
        assert context["change_object_kind"] == "knowledge_version" and context["change_object_ref"] == version_ref
        assert _claim_outbox(cursor, action_code="inspect_next", task_type="kb-deletion-once") is None
    attempt = task["attempt_count"]
    assert isinstance(attempt, int)
    outbox_ref = str(task["outbox_ref"])
    assert _read_application_terminal(pg18, outbox_ref, attempt) is None
    result_digest, result = _deletion_result(task)
    reconciliation = payload["reconciliation"]
    assert isinstance(reconciliation, dict)
    effective_at = datetime.fromisoformat(context["effective_at"])
    claimed_at = datetime.fromisoformat(reconciliation["claimed_at"])
    before_claim = effective_at + (claimed_at - effective_at) // 2
    assert effective_at <= before_claim < claimed_at
    for changes in (
        {"cleanup_revision": context["effect_revision"] - 1},
        {"new_backup_safe_after": before_claim.isoformat(timespec="microseconds").replace("+00:00", "Z")},
    ):
        wrong_proof = {**result, **changes}
        wrong_proof["result_digest"] = "sha256:" + hashlib.sha256(canonical_json_bytes_v1({
            key: value for key, value in wrong_proof.items() if key != "result_digest"
        })).hexdigest()
        with (
            pytest.raises(pg18.driver.Error, match="application_postgres_deletion_result_invalid"),
            pg18.connect("control") as connection, connection.transaction(), connection.cursor() as cursor,
        ):
            _complete_outbox(
                cursor, outbox_ref=outbox_ref, terminal_state="succeeded",
                external_result_digest=hashlib.sha256(canonical_json_bytes_v1(wrong_proof)).digest(),
                verified_result=wrong_proof,
            )
        assert _read_application_terminal(pg18, outbox_ref, attempt) is None
    with pg18.connect("control") as connection, connection.transaction(), connection.cursor() as cursor:
        assert (
            _complete_outbox(
                cursor,
                outbox_ref=outbox_ref,
                terminal_state="succeeded",
                external_result_digest=result_digest,
                verified_result=result,
            )["state"]
            == "succeeded"
        )
    assert _read_application_terminal(pg18, outbox_ref, attempt) == ("succeeded", attempt)
    with pytest.raises(pg18.driver.Error, match="application_terminal_task_identity_invalid"):
        _read_application_terminal(pg18, outbox_ref, attempt + 1)
    with pg18.connect() as connection:
        connection.execute("SET LOCAL ROLE kb_control_owner")
        assert connection.execute(
            "SELECT state,state_revision FROM kb_control.knowledge_version WHERE knowledge_version_ref=%s",
            (version_ref,),
        ).fetchone() == ("deleted", 3)
        assert connection.execute(
            "SELECT state FROM kb_control.operation WHERE operation_ref=%s",
            (delete_ref,),
        ).fetchone() == ("succeeded",)


def test_selected_message_scope_requires_exact_space_and_real_organization(
    pg18: _Pg18Harness,
    registered_space: _RegisteredSpace,
    registered_public_space: _RegisteredSpace,
) -> None:
    """尚未启用的精确选件可解析组织映射；当前组织不能改为另一个私有空间。"""
    with pg18.connect("query") as connection:
        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        statement = "SELECT * FROM kb_control.resolve_message_knowledge_scope_v1(%s,%s)"
        assert connection.execute(
            statement,
            (registered_space.space_ref, registered_space.organization_context_ref),
        ).fetchall() == [("organization_private", registered_space.organization_context_ref, "general_assistance")]
        assert connection.execute(statement, (registered_space.space_ref, "other_organization")).fetchall() == []
        assert connection.execute(statement, (registered_public_space.space_ref, "real_organization")).fetchall() == [
            ("platform_public", None, "general_assistance"),
        ]
        with pytest.raises(pg18.driver.errors.InsufficientPrivilege), connection.transaction():
            connection.execute("SELECT material_ref FROM kb_catalog.material LIMIT 1")


def test_backup_source_view_keeps_versions_until_recycle_deadline(
    pg18: _Pg18Harness,
    registered_space: _RegisteredSpace,
) -> None:
    """备份来源清单保留同来源旧版本及未到期回收内容，到期后不再列出。"""
    with (
        pg18.connect() as connection,
        connection.transaction(force_rollback=True),
        connection.cursor() as cursor,
    ):
        _insert_deletion_document(cursor, registered_space)
        cursor.execute(
            "SELECT pg_catalog.set_config('kb_control.space_ref', %s, true)",
            (registered_space.space_ref,),
        )
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute(
            """
            INSERT INTO kb_control.operation (
                operation_ref, space_ref, command_type, request_digest,
                import_manifest_digest, caller_uid, state, result_digest, completed_at
            ) VALUES (%s::uuid, %s::uuid, 'import_package.accept.v1', %s::bytea,
                      %s::bytea, 10020, 'succeeded', %s::bytea, now())
            """,
            (
                _uuid7(205),
                registered_space.space_ref,
                _digest("backup-v2-request"),
                _digest("backup-v2-manifest"),
                _digest("backup-v2-result"),
            ),
        )
        cursor.execute("SET LOCAL ROLE kb_catalog_owner")
        cursor.execute(
            """
            INSERT INTO kb_catalog.import_package (
                space_ref, import_package_ref, manifest_canonical_bytes, manifest_digest,
                producer_identity_source, producer_ref, object_count, total_size_bytes, state, processing_revision,
                terminal_failure_codes, finished_at, terminal_operation_ref
            ) VALUES (%s::uuid, %s::uuid, convert_to('{}', 'UTF8'), %s::bytea,
                      'workbench', 'integration-backup-v2', 1, 1, 'accepted', 1,
                      ARRAY[]::text[], now(), %s::uuid)
            """,
            (
                registered_space.space_ref,
                _uuid7(202),
                _digest("backup-v2-manifest"),
                _uuid7(205),
            ),
        )
        cursor.execute(
            """
            INSERT INTO kb_catalog.source_version (
                space_ref, source_version_ref, source_ref, import_package_ref,
                version_label, source_lineage_ref, source_version_digest
            ) VALUES (%s::uuid, %s::uuid, %s::uuid, %s::uuid, 'v2', %s::uuid, %s::bytea)
            """,
            (
                registered_space.space_ref,
                _uuid7(201),
                _uuid7(100),
                _uuid7(202),
                _uuid7(203),
                _digest("backup-v2-version"),
            ),
        )
        cursor.execute(
            """
            INSERT INTO kb_catalog.source_object (
                space_ref, source_object_ref, source_version_ref, relative_path,
                media_type, size_bytes, object_digest, content_object_ref,
                directory_acl_policy_ref, directory_acl_policy_version
            ) VALUES (%s::uuid, %s::uuid, %s::uuid, 'document-v2.pdf',
                      'application/pdf', 1, %s::bytea, 'sha256:' || encode(%s::bytea, 'hex'), %s::uuid, 1)
            """,
            (
                registered_space.space_ref,
                _uuid7(204),
                _uuid7(201),
                _digest("backup-v2-file"),
                _digest("backup-v2-file"),
                _uuid7(108),
            ),
        )
        cursor.execute(
            "UPDATE kb_catalog.source SET current_source_version_ref = %s::uuid "
            "WHERE space_ref = %s::uuid AND source_ref = %s::uuid",
            (_uuid7(201), registered_space.space_ref, _uuid7(100)),
        )
        assert cursor.rowcount == 1

        def listed_versions() -> set[str]:
            cursor.execute(
                "SELECT record ->> 'source_version_ref' FROM kb_catalog.backup_source_members_v1 "
                "WHERE space_ref = %s::uuid AND record_kind = 'backup_source_member'",
                (registered_space.space_ref,),
            )
            return {str(row[0]) for row in cursor.fetchall()}

        expected = {_uuid7(101), _uuid7(201)}
        assert listed_versions() == expected
        cursor.execute(
            """
            UPDATE kb_catalog.source
               SET access_state = 'recycled', recycled_at = now(),
                   purge_after = now() + interval '30 days',
                   recycle_operation_ref = %s::uuid
             WHERE space_ref = %s::uuid AND source_ref = %s::uuid
            """,
            (registered_space.operation_ref, registered_space.space_ref, _uuid7(100)),
        )
        assert listed_versions() == expected
        cursor.execute(
            """
            UPDATE kb_catalog.source
               SET recycled_at = now() - interval '31 days',
                   purge_after = now() - interval '1 day'
             WHERE space_ref = %s::uuid AND source_ref = %s::uuid
            """,
            (registered_space.space_ref, _uuid7(100)),
        )
        assert listed_versions() == set()


def test_source_revoke_uses_canonical_text_digest_instead_of_manifest_digest(
    pg18: _Pg18Harness,
    registered_space: _RegisteredSpace,
) -> None:
    """正文与清单摘要不同时，真实撤权入口仍须登记正确 CAS 删除义务。"""

    with (
        pg18.connect() as connection,
        connection.transaction(force_rollback=True),
        connection.cursor() as cursor,
    ):
        source_ref, content_ref = _insert_deletion_document(cursor, registered_space)
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute(
            "SELECT content_object_ref FROM kb_catalog.read_deletion_content_references_v1(%s::uuid) "
            "WHERE reference_kind = 'canonical_document'",
            (registered_space.space_ref,),
        )
        assert cursor.fetchall() == [(content_ref,)]
        operation_ref = _uuid7(108)
        _apply_command(
            cursor,
            operation_ref=operation_ref,
            space_ref=registered_space.space_ref,
            command_type="source.revoke.v1",
            request_digest=_digest("revoke-canonical-document"),
            expected_access_revision=1,
            payload={"source_ref": source_ref},
        )
        cursor.execute(
            "SELECT target_ref FROM kb_control.deletion_obligation "
            "WHERE space_ref = %s::uuid AND target_kind = 'canonical_content'",
            (registered_space.space_ref,),
        )
        assert cursor.fetchall() == [(content_ref,)]


def test_governed_deletion_context_accepts_retryable_operation_with_pending_siblings(
    pg18: _Pg18Harness,
    registered_space: _RegisteredSpace,
) -> None:
    """一项删除需重试时，同一撤权操作的其他义务仍可取得治理上下文。"""
    operation_ref = _uuid7(109)
    setup_committed = False
    try:
        # 先提交来源、撤权操作和义务；同事务 FK 行锁会把待领行的 xmax 写为 MultiXactId。
        with pg18.connect() as connection, connection.transaction(), connection.cursor() as cursor:
            source_ref, _ = _insert_deletion_document(cursor, registered_space)
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            _apply_command(
                cursor,
                operation_ref=operation_ref,
                space_ref=registered_space.space_ref,
                command_type="source.revoke.v1",
                request_digest=_digest("revoke-retryable-deletion"),
                expected_access_revision=1,
                payload={"source_ref": source_ref},
            )
            cursor.execute(
                "SELECT outbox_ref FROM kb_control.deletion_obligation "
                "WHERE created_operation_ref=%s::uuid AND trigger_object_kind='source_lineage' "
                "AND target_kind='cache'",
                (operation_ref,),
            )
            row = cursor.fetchone()
            assert row is not None
            outbox_ref = row[0]
            cursor.execute(
                "UPDATE kb_control.outbox SET state='running',attempt_count=1 " "WHERE outbox_ref=%s::uuid",
                (outbox_ref,),
            )
            cursor.execute(
                "UPDATE kb_control.deletion_obligation SET state='running' " "WHERE outbox_ref=%s::uuid",
                (outbox_ref,),
            )
            cursor.execute(
                "UPDATE kb_control.operation SET state='failed_retryable',failure_code='outbox_task_failed',"
                "result_digest=sha256(request_digest || "
                "convert_to('|operation_failure_v1|failed_retryable|outbox_task_failed','UTF8')),"
                "completed_at=clock_timestamp() WHERE operation_ref=%s::uuid",
                (operation_ref,),
            )
            cursor.execute(
                "SELECT count(*) FROM kb_control.deletion_obligation "
                "WHERE created_operation_ref=%s::uuid AND state='pending'",
                (operation_ref,),
            )
            assert cursor.fetchone()[0] > 0

            context_query = (
                "SELECT kb_control.governed_deletion_context_v1(task) "
                "FROM kb_control.outbox AS task WHERE task.outbox_ref=%s::uuid"
            )
            cursor.execute(context_query, (outbox_ref,))
            context = cursor.fetchone()[0]
            assert context["governance_operation_ref"] == operation_ref
            assert context["target_kind"] == "cache"
            assert context["effect_kind"] == "committed_access_change"

            authority = {"role": "platform_admin", "actor": {
                "identity_source": "workbench", "user_account_ref": "stage-reader",
                "organization_context_ref": registered_space.organization_context_ref,
                "department_refs": [], "position_refs": [],
                "effective_scope_refs": sorted(management_scope_refs_v1(ManagementRoleV1.PLATFORM_ADMIN)),
            }}
            cursor.execute("SELECT kb_control.read_processing_stages_v1(%s,%s::jsonb)",
                           (operation_ref, json.dumps(authority)))
            history = cursor.fetchone()[0]
            assert next(group for group in history["cleanup"] if group["target_kind"] == "cache")["running"] == 1
            pending = [item for item in history["items"] if item["state"] == "pending"]
            assert pending and all(row["queued_at"] and row["started_at"] is None and row["attempt_count"] == 0
                                   for row in pending)
            cursor.execute("SELECT kb_control.read_processing_stages_v1(%s,%s::jsonb,%s)",
                           (operation_ref, json.dumps(authority), history["items"][-1]["stage_ref"]))
            last = cursor.fetchone()[0]
            assert last["items"] == [] and last["cleanup"] == history["cleanup"]
            cursor.execute("SELECT kb_control.space_cleanup_claimed_v1(%s)", (registered_space.space_ref,))
            assert cursor.fetchone() == (True,)

            cursor.execute(
                "SELECT outbox_ref FROM kb_control.outbox "
                "WHERE operation_ref=%s::uuid AND task_type='kb-deletion-once' "
                "AND payload->>'target_kind'='grounded_answer'",
                (operation_ref,),
            )
            sibling_row = cursor.fetchone()
            assert sibling_row is not None
            sibling_ref = str(sibling_row[0])
            assert sibling_ref != str(outbox_ref)
            cursor.execute(
                "UPDATE kb_control.outbox SET created_at=clock_timestamp()-interval '1 hour' "
                "WHERE outbox_ref=%s::uuid",
                (sibling_ref,),
            )
            assert cursor.rowcount == 1

        setup_committed = True
        # 正式控制登录在新事务内 inspect→claim，验证其他待办仍可领取。
        with (
            pg18.connect("control") as connection,
            connection.transaction(),
            connection.cursor() as cursor,
        ):
            sibling_inspected = _claim_outbox(cursor, action_code="inspect_next", task_type="kb-deletion-once")
            assert sibling_inspected is not None
            inspected_payload = sibling_inspected["payload"]
            assert isinstance(inspected_payload, dict) and inspected_payload["target_kind"] == "grounded_answer"
            assert sibling_inspected["operation_ref"] == operation_ref
            assert sibling_inspected["outbox_ref"] == sibling_ref
            sibling_claimed = _claim_outbox(cursor, action_code="claim_inspected", task_type="kb-deletion-once")
            assert sibling_claimed is not None and sibling_claimed["outbox_ref"] == sibling_ref
            assert sibling_claimed["state"] == "running"
            assert sibling_claimed["attempt_count"] == 1
            claimed_payload = sibling_claimed["payload"]
            assert isinstance(claimed_payload, dict)
            sibling_context = claimed_payload["server_governance_context"]
            assert isinstance(sibling_context, dict)
            assert sibling_context["governance_operation_ref"] == operation_ref
            assert sibling_context["target_kind"] == "grounded_answer"

        with (
            pg18.connect() as connection,
            connection.transaction(force_rollback=True),
            connection.cursor() as cursor,
        ):
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            cursor.execute(context_query, (sibling_ref,))
            running_context = cursor.fetchone()[0]
            assert running_context["governance_operation_ref"] == operation_ref
            assert running_context["target_kind"] == "grounded_answer"
            cursor.execute(
                "SELECT state,failure_code,result_digest,completed_at FROM kb_control.operation "
                "WHERE operation_ref=%s::uuid",
                (operation_ref,),
            )
            assert cursor.fetchone() == ("running", None, None, None)
            for state, failure_code in (
                ("failed_retryable", "unrelated_failure"),
                ("failed_terminal", "outbox_task_failed"),
            ):
                with pytest.raises(pg18.driver.errors.NoDataFound), connection.transaction():
                    cursor.execute(
                        "UPDATE kb_control.operation SET state=%s,failure_code=%s,"
                        "result_digest=sha256(request_digest || "
                        "convert_to('|operation_failure_v1|' || %s || '|' || %s,'UTF8')),"
                        "completed_at=clock_timestamp() "
                        "WHERE operation_ref=%s::uuid",
                        (state, failure_code, state, failure_code, operation_ref),
                    )
                    cursor.execute(context_query, (sibling_ref,))
            cursor.execute(
                "SELECT state,failure_code,result_digest,completed_at FROM kb_control.operation "
                "WHERE operation_ref=%s::uuid",
                (operation_ref,),
            )
            assert cursor.fetchone() == ("running", None, None, None)
    except BaseException as original_error:
        try:
            _delete_deletion_document(pg18, registered_space, expected_rows=int(setup_committed))
        except BaseException as cleanup_error:
            raise BaseExceptionGroup("删除测试断言和目录清理均失败", [original_error, cleanup_error]) from None
        raise
    else:
        _delete_deletion_document(pg18, registered_space, expected_rows=1)


def test_pending_access_publication_does_not_block_other_spaces_deletion(
    pg18: _Pg18Harness,
    registered_space: _RegisteredSpace,
) -> None:
    """原访问发布结果未知时保留其清理待办，其他空间仍可领取；回读确认后复用原义务。"""
    ready_registration, blocked_close, ready_close, backup_operation, backup_ref = (
        _uuid7(value) for value in range(9800, 9805)
    )
    try:
        with pg18.connect() as connection, connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            ready_space = _register_space(
                cursor, operation_ref=ready_registration, audience_kind="organization_private",
                organization_context_ref="integration-publication-ready", request_digest=_digest("ready-space"),
            )
            # 只登记既有备份历史，使后续访问变化必须发布；不模拟远端备份或物理清理成功。
            cursor.execute(
                "INSERT INTO kb_control.operation(operation_ref,command_type,request_digest,caller_uid,state,"
                "result_digest,failure_code,completed_at) VALUES(%s,'backup.create.v1',%s,10020,"
                "'failed_terminal',%s,'outbox_task_failed',clock_timestamp())",
                (backup_operation, _digest("backup-request"), _digest("backup-failed")),
            )
            cursor.execute(
                "INSERT INTO kb_control.backup_set(schema_version,backup_set_ref,"
                "space_inventory_canonical_bytes,space_inventory_digest,source_inventory_canonical_bytes,"
                "source_inventory_digest,artifact_inventory_canonical_bytes,artifact_inventory_digest,"
                "content_pin_deadline,state,created_operation_ref) VALUES(1,%s,'{}',sha256('{}'),"
                "'{}',sha256('{}'),'{}',sha256('{}'),clock_timestamp(),'failed',%s)",
                (backup_ref, backup_operation),
            )
            for space, operation in ((registered_space, blocked_close), (ready_space, ready_close)):
                _apply_command(
                    cursor, operation_ref=operation, space_ref=space.space_ref, command_type="space.close.v1",
                    request_digest=_digest(operation), expected_access_revision=1, payload={},
                )

        with pg18.connect("control") as connection, connection.cursor() as cursor:
            blocked = _claim_outbox(cursor, action_code="claim_next", task_type="kb-access-change-publish-once")
            assert blocked is not None and blocked["operation_ref"] == blocked_close
            _complete_outbox(cursor, outbox_ref=str(blocked["outbox_ref"]), terminal_state="result_unknown",
                             external_result_digest=None, verified_result={})
            ready = _claim_outbox(cursor, action_code="claim_next", task_type="kb-access-change-publish-once")
            assert ready is not None and ready["operation_ref"] == ready_close
            digest, result = _access_publish_result(ready)
            _complete_outbox(cursor, outbox_ref=str(ready["outbox_ref"]), terminal_state="succeeded",
                             external_result_digest=digest, verified_result=result)

        with (
            pg18.connect("control") as connection,
            connection.transaction(force_rollback=True), connection.cursor() as cursor,
        ):
            inspected = _claim_outbox(cursor, action_code="inspect_next", task_type="kb-deletion-once")
            assert inspected is not None and inspected["operation_ref"] == ready_close
            claimed = _claim_outbox(cursor, action_code="claim_inspected", task_type="kb-deletion-once")
            assert claimed is not None and claimed["outbox_ref"] == inspected["outbox_ref"]
            assert claimed["state"] == "running" and claimed["attempt_count"] == 1
            cursor.execute("SELECT task_types FROM kb_control.read_operation_followup_v1(%s)", (blocked_close,))
            assert cursor.fetchone() == (["kb-access-change-publish-once"],)

        with pg18.connect() as connection, connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            cursor.execute(
                "UPDATE kb_control.outbox SET payload=jsonb_set(payload,'{reconciliation,claimed_at}',"
                "to_jsonb((clock_timestamp()-interval '1 hour')::text)) WHERE outbox_ref=%s",
                (blocked["outbox_ref"],),
            )
        with pg18.connect("control") as connection, connection.cursor() as cursor:
            inspected = _claim_outbox(
                cursor, action_code="inspect_reconcile_due", task_type="kb-access-change-publish-once",
            )
            assert inspected is not None and inspected["outbox_ref"] == blocked["outbox_ref"]
            original = _claim_outbox(cursor, action_code="reconcile_next", task_type="kb-access-change-publish-once")
            assert original is not None and original["attempt_count"] == 1
            digest, result = _access_publish_result(original)
            _complete_outbox(cursor, outbox_ref=str(original["outbox_ref"]), terminal_state="succeeded",
                             external_result_digest=digest, verified_result=result)
            inspected = _claim_outbox(cursor, action_code="inspect_next", task_type="kb-deletion-once")
            assert inspected is not None and inspected["operation_ref"] == blocked_close
            assert inspected["attempt_count"] == 0
            assert _read_operation(cursor, blocked_close)[3] == "running"
        # 在独立数据库里给先到的操作置入一条已完成记录，核对下一项由另一份资料获得。
        with pg18.connect() as connection, connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            cursor.execute(
                "UPDATE kb_control.outbox SET state='succeeded',attempt_count=1,completed_at=clock_timestamp(),"
                "external_result_digest=%s WHERE outbox_ref=%s", (_digest("served"), inspected["outbox_ref"]),
            )
        with (
            pg18.connect("control") as connection,
            connection.transaction(force_rollback=True),
            connection.cursor() as cursor,
        ):
            next_item = _claim_outbox(cursor, action_code="inspect_next", task_type="kb-deletion-once")
            assert next_item is not None and next_item["operation_ref"] == ready_close
    finally:
        with pg18.connect() as connection, connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            cursor.execute("DELETE FROM kb_control.backup_set WHERE backup_set_ref=%s", (backup_ref,))
            cursor.execute("DELETE FROM kb_control.operation WHERE operation_ref=%s", (backup_operation,))
        _delete_registered_space(pg18, ready_registration)


@pytest.mark.parametrize("corruption", ("manifest_as_content", "wrong_scan_digest", "missing_scan"))
def test_deletion_rejects_corrupt_canonical_content_binding(
    pg18: _Pg18Harness,
    registered_space: _RegisteredSpace,
    corruption: str,
) -> None:
    """真实目录正文引用与安全扫描不一致或扫描缺失时，删除入口必须拒绝。"""

    with (
        pg18.connect() as connection,
        connection.transaction(force_rollback=True),
        connection.cursor() as cursor,
    ):
        _insert_deletion_document(cursor, registered_space)
        if corruption == "manifest_as_content":
            statement = (
                "UPDATE kb_catalog.canonical_document "
                "SET content_object_ref = 'sha256:' || encode(canonical_digest, 'hex') "
                "WHERE space_ref = %s::uuid"
            )
        elif corruption == "wrong_scan_digest":
            statement = (
                "UPDATE kb_catalog.malware_scan_result SET input_digest = sha256('wrong'::bytea) "
                "WHERE space_ref = %s::uuid"
            )
        else:
            statement = "DELETE FROM kb_catalog.malware_scan_result WHERE space_ref = %s::uuid"
        cursor.execute(statement, (registered_space.space_ref,))
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        with pytest.raises(pg18.driver.errors.RaiseException, match="deletion_content_reference_invalid"):
            cursor.execute(
                "SELECT * FROM kb_catalog.read_deletion_content_references_v1(%s::uuid)",
                (registered_space.space_ref,),
            )


@pytest.mark.parametrize("scope", ("private", "public", "mismatched", "platform_other_organization"))
def test_calibration_uses_actual_space_with_original_build_authority(
    pg18: _Pg18Harness, analysis_pg_seed: dict[str, Any], scope: str,
) -> None:
    """平台跨组织校准取实际空间组织；缺少原管理能力的错配拒绝，公共空间保留原责任组织。"""
    seed, dataset = analysis_pg_seed, _uuid7(209)
    original_org = seed["scope"]["organization_context_ref"]
    organization = original_org if scope == "private" else "another-organization"
    definition = canonical_json_bytes_v1({"dataset_manifest": {"dataset_role": "internal_development"}})
    digest = hashlib.sha256(definition).digest()
    authority = {"role": "platform_admin", "actor": {
        "identity_source": "workbench", "user_account_ref": "original-operator",
        "organization_context_ref": organization, "department_refs": [], "position_refs": [],
        "effective_scope_refs": ["knowledge.read", *(
            ["knowledge.platform.admin"] if scope == "platform_other_organization" else [])],
    }}
    with pg18.connect() as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute("UPDATE kb_control.operation SET accepted_authority=%s::jsonb WHERE operation_ref=%s",
                       (json.dumps(authority), seed["build"]))
        if scope == "public":
            cursor.execute("UPDATE kb_control.space_registry SET audience_kind='platform_public',"
                           "organization_context_ref=NULL WHERE space_ref=%s", (seed["space"],))
        cursor.execute(
            "INSERT INTO kb_control.evaluation_definition "
            "(space_ref,dataset_ref,definition_digest,definition_canonical_bytes,"
            "created_by_identity_source,created_by,published_at,confirmed_by_identity_source,confirmed_by) "
            "VALUES (%s,%s,%s,%s,'workbench','original-operator',clock_timestamp(),'workbench','original-operator')",
            (seed["space"], dataset, digest, definition),
        )
    try:
        with pg18.connect("control") as connection, connection.cursor() as cursor:
            if scope == "mismatched":
                with pytest.raises(pg18.driver.errors.RaiseException, match="evaluation_definition_read_forbidden"):
                    cursor.execute("SELECT * FROM kb_control.read_calibration_target_v1(%s,%s,%s,%s)",
                                   (seed["space"], seed["version"], dataset, digest))
            else:
                cursor.execute("SELECT operation_ref::text,organization_context_ref "
                               "FROM kb_control.read_calibration_target_v1(%s,%s,%s,%s)",
                               (seed["space"], seed["version"], dataset, digest))
                assert cursor.fetchone() == (seed["build"], organization if scope == "public" else original_org)
    finally:
        with pg18.connect() as connection, connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            cursor.execute("DELETE FROM kb_control.evaluation_definition WHERE space_ref=%s AND dataset_ref=%s",
                           (seed["space"], dataset))
            cursor.execute("UPDATE kb_control.space_registry SET audience_kind='organization_private',"
                           "organization_context_ref=%s WHERE space_ref=%s", (original_org, seed["space"]))


@pytest.mark.parametrize("entry", ("begin", "adopt"))
@pytest.mark.parametrize("dataset_role", ("internal_development", None, "version_evaluation"))
def test_version_evaluation_database_boundaries_require_frozen_dataset_role(
    pg18: _Pg18Harness,
    registered_space: _RegisteredSpace,
    entry: str,
    dataset_role: str | None,
) -> None:
    """真实控制登录核原持久用途；开发集和缺失用途提前拒绝，验收集仍进入后续输入校验。"""
    space, dataset, run = registered_space.space_ref, _uuid7(200), _uuid7(201)
    manifest = {} if dataset_role is None else {"dataset_role": dataset_role}
    definition = canonical_json_bytes_v1({"dataset_manifest": manifest})
    digest = hashlib.sha256(definition).digest()
    # 只由测试 migrator 准备既有目录；被测调用始终使用正式 control 登录，不能模拟 SESSION_USER。
    with pg18.connect() as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute("SELECT set_config('kb_control.space_ref',%s,true)", (space,))
        cursor.execute(
            "INSERT INTO kb_control.evaluation_definition "
            "(space_ref,dataset_ref,definition_digest,definition_canonical_bytes,"
            "created_by_identity_source,created_by,published_at,confirmed_by_identity_source,confirmed_by) "
            "VALUES (%s,%s,%s,%s,'workbench','test_user',clock_timestamp(),'workbench','test_user')",
            (space, dataset, digest, definition),
        )
        if entry == "adopt":
            cursor.execute(
                "INSERT INTO kb_control.outbox(outbox_ref,space_ref,operation_ref,task_type,payload,state) "
                "VALUES (%s,%s,%s,'kb-release-evaluation-once','{}','pending')",
                (run, space, registered_space.operation_ref),
            )
            cursor.execute(
                "INSERT INTO kb_control.evaluation_run "
                "(space_ref,run_ref,claim_attempt_count,dataset_ref,definition_digest,target_canonical_bytes,"
                "policy_canonical_bytes,authority_source,created_by_identity_source,created_by) "
                "VALUES (%s,%s,1,%s,%s,%s,%s,'workbench','workbench','test_user')",
                (space, run, dataset, digest, b"{}", b"{}"),
            )
    try:
        failure = (
            "evaluation_dataset_role_invalid"
            if dataset_role != "version_evaluation"
            else "evaluation_run_input_invalid"
            if entry == "begin"
            else "evaluation_decision_invalid"
        )
        with pg18.connect("control") as connection, connection.cursor() as cursor:
            with pytest.raises(pg18.driver.errors.RaiseException, match=failure):
                if entry == "begin":
                    cursor.execute(
                        "SELECT kb_control.begin_evaluation_run_v1(%s,%s,%s,%s,%s,NULL,NULL,"
                        "'workbench','workbench','test_user',ARRAY[]::text[])",
                        (space, registered_space.organization_context_ref, run, dataset, digest),
                    )
                else:
                    cursor.execute(
                        "SELECT kb_control.adopt_evaluation_result_v1(%s,%s,%s,NULL,'workbench','test_user',"
                        "ARRAY[]::text[],ARRAY[]::text[],ARRAY[]::text[],NULL)",
                        (space, registered_space.organization_context_ref, run),
                    )
            connection.rollback()
    finally:
        with pg18.connect() as connection, connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            cursor.execute("SELECT set_config('kb_control.space_ref',%s,true)", (space,))
            cursor.execute("DELETE FROM kb_control.evaluation_run WHERE space_ref=%s AND run_ref=%s", (space, run))
            cursor.execute("DELETE FROM kb_control.outbox WHERE space_ref=%s AND outbox_ref=%s", (space, run))
            cursor.execute(
                "DELETE FROM kb_control.evaluation_definition WHERE space_ref=%s AND dataset_ref=%s", (space, dataset)
            )


@pytest.mark.parametrize("changed", (None, "exit_code", "observations", "failure_reason"))
def test_unstarted_evaluation_receipt_requires_original_empty_failed_run(
    pg18: _Pg18Harness,
    registered_space: _RegisteredSpace,
    changed: str | None,
) -> None:
    """真实控制登录读原终态并完成对账；空准备失败可收尾，退出码、已有观察和其他失败不能冒充未启动。"""
    space, dataset, run = registered_space.space_ref, _uuid7(210), _uuid7(211)
    identity = "sha256:" + "a" * 64
    definition = canonical_json_bytes_v1({"dataset_manifest": {"dataset_identity_digest": identity}})
    digest = hashlib.sha256(definition).digest()
    ended = datetime.now(UTC)
    receipt = canonical_json_bytes_v1(
        {
            "schema_version": "kb.evaluation-execution-receipt/1",
            "run_ref": run,
            "definition_digest": "sha256:" + digest.hex(),
            "target_identity_digest": identity,
            "dataset_identity_digest": identity,
            "policy_digest": identity,
            "result_kind": "failed_infrastructure",
            "producer_exit_code": 0 if changed == "exit_code" else None,
            "cleanup_status": "clean",
            "environment_profile": "isolated_test",
            "started_at": None,
            "finished_at": ended.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "resources": None,
            "failure_stage": "input_load",
            "failure_code": "environment_mismatch",
        }
    )
    result = canonical_json_bytes_v1(
        {
            "run_ref": run,
            "evaluation_definition_digest": "sha256:" + digest.hex(),
            "evaluation_target_identity_digest": identity,
            "execution_receipt_digest": "sha256:" + hashlib.sha256(receipt).hexdigest(),
        }
    )
    with pg18.connect() as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute("SELECT set_config('kb_control.space_ref',%s,true)", (space,))
        cursor.execute(
            "INSERT INTO kb_control.evaluation_definition "
            "(space_ref,dataset_ref,definition_digest,definition_canonical_bytes,"
            "created_by_identity_source,created_by) "
            "VALUES(%s,%s,%s,%s,'workbench','test_user')",
            (space, dataset, digest, definition),
        )
        cursor.execute(
            "INSERT INTO kb_control.outbox"
            "(outbox_ref,space_ref,operation_ref,task_type,payload,state,attempt_count) "
            "VALUES(%s,%s,%s,'kb-release-evaluation-once',jsonb_build_object('reconciliation',"
            "jsonb_build_object('claimed_at',clock_timestamp()::text)),'running',1)",
            (run, space, registered_space.operation_ref),
        )
        cursor.execute(
            "INSERT INTO kb_control.evaluation_run "
            "(space_ref,run_ref,claim_attempt_count,dataset_ref,definition_digest,target_canonical_bytes,"
            "policy_canonical_bytes,authority_source,created_by_identity_source,created_by,"
            "execution_finished_at,failure_code) "
            "VALUES(%s,%s,1,%s,%s,%s,%s,'workbench','workbench','test_user',%s,%s)",
            (
                space,
                run,
                dataset,
                digest,
                canonical_json_bytes_v1({"evaluation_target_identity_digest": identity}),
                canonical_json_bytes_v1({"evaluation_policy_digest": identity}),
                ended,
                "evaluation_execution_failed" if changed == "failure_reason" else "evaluation_preparation_failed",
            ),
        )
        if changed == "observations":
            cursor.execute(
                "INSERT INTO kb_control.evaluation_run_axis "
                "(space_ref,run_ref,sample_ref,axis_code,content_digest,source_version_refs,source_refs,material_refs) "
                "VALUES(%s,%s,%s,'query_plan',%s,ARRAY[%s::uuid],ARRAY[%s::uuid],ARRAY[]::uuid[])",
                (space, run, _uuid7(212), digest, _uuid7(213), _uuid7(214)),
            )
    try:
        assert _read_terminal(pg18, run, 1) is None
        with pg18.connect("control") as connection, connection.cursor() as cursor:

            def complete() -> None:
                """通过正式任务完成函数，不能替换 SESSION_USER 或直接授予内部函数权限。"""
                cursor.execute(
                    "SELECT state FROM kb_control.complete_outbox_task_v1(%s,'succeeded',%s,%s::jsonb,%s,NULL)",
                    (run, hashlib.sha256(result).digest(), result.decode(), receipt),
                )

            if changed is None:
                inspected = _claim_outbox(
                    cursor, action_code="inspect_reconcile_due", task_type="kb-release-evaluation-once"
                )
                assert inspected is not None and inspected["outbox_ref"] == run
                # 保持原待办行锁，由另一个真实控制连接读取并结束原空运行；不得形成锁循环。
                with pg18.connect("control") as host, host.cursor() as host_cursor:
                    host_cursor.execute("SET LOCAL statement_timeout='2s'")
                    host_cursor.execute(
                        "SELECT kb_control.finish_evaluation_observations_v1(%s,%s,%s,%s,NULL)",
                        (space, registered_space.organization_context_ref, run, "evaluation_preparation_failed"),
                    )
                claimed = _claim_outbox(cursor, action_code="reconcile_next", task_type="kb-release-evaluation-once")
                assert claimed is not None and claimed["attempt_count"] == inspected["attempt_count"] == 1
                claimed_payload, inspected_payload = claimed["payload"], inspected["payload"]
                assert isinstance(claimed_payload, dict) and isinstance(inspected_payload, dict)
                assert (
                    claimed_payload["reconciliation"]["claimed_at"]
                    == (inspected_payload["reconciliation"]["claimed_at"])
                )
                assert claimed_payload["reconciliation"]["reconcile_only"] is True
                complete()
                assert cursor.fetchone() == ("succeeded",)
            else:
                with pytest.raises(pg18.driver.errors.RaiseException, match="evaluation_execution_receipt_invalid"):
                    complete()
                connection.rollback()
        if changed is None:
            assert _read_terminal(pg18, run, 1) == ("succeeded", 1)
            with pytest.raises(pg18.driver.errors.RaiseException, match="one_shot_terminal_task_identity_invalid"):
                _read_terminal(pg18, run, 2)
    finally:
        with pg18.connect() as connection, connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            cursor.execute("SELECT set_config('kb_control.space_ref',%s,true)", (space,))
            cursor.execute("DELETE FROM kb_control.evaluation_run_axis WHERE space_ref=%s AND run_ref=%s", (space, run))
            cursor.execute("DELETE FROM kb_control.evaluation_run WHERE space_ref=%s AND run_ref=%s", (space, run))
            cursor.execute("DELETE FROM kb_control.outbox WHERE space_ref=%s AND outbox_ref=%s", (space, run))
            cursor.execute(
                "DELETE FROM kb_control.evaluation_definition WHERE space_ref=%s AND dataset_ref=%s", (space, dataset)
            )


def test_space_registration_replay_is_exact_and_changed_digest_conflicts(
    pg18: _Pg18Harness,
    registered_space: _RegisteredSpace,
) -> None:
    """同键同摘要返回原结果，同键异摘要必须失败且不得创建第二个空间。"""

    with pg18.connect("control") as connection, connection.transaction(), connection.cursor() as cursor:
        exact = _register_space(
            cursor,
            operation_ref=registered_space.operation_ref,
            audience_kind="organization_private",
            organization_context_ref=registered_space.organization_context_ref,
            request_digest=registered_space.request_digest,
        )
        assert exact == registered_space

        with (
            pytest.raises(pg18.driver.errors.RaiseException, match="request_digest_conflict"),
            connection.transaction(),
        ):
            _register_space(
                cursor,
                operation_ref=registered_space.operation_ref,
                audience_kind="organization_private",
                organization_context_ref=registered_space.organization_context_ref,
                request_digest=_digest("changed-register-space"),
            )

    with pg18.connect("query") as connection, connection.transaction(), connection.cursor() as cursor:
        cursor.execute(
            "SELECT count(*) FROM kb_control.resolve_knowledge_scope_v1(%s, %s, %s)",
            (
                "organization_private",
                registered_space.organization_context_ref,
                "general_assistance",
            ),
        )
        assert cursor.fetchone() == (1,)


def test_never_backed_up_space_close_records_access_locally_and_keeps_deletion_obligations(
    pg18: _Pg18Harness,
    registered_space: _RegisteredSpace,
) -> None:
    """从未启用备份时关闭先提交本地访问变化，永久删除仍继续履行。"""
    with pg18.connect("control") as connection, connection.transaction(), connection.cursor() as cursor:
        cursor.execute("SELECT kb_control.access_change_publication_required_v1()")
        assert cursor.fetchone() == (False,)
        operation_ref = _uuid7(2)
        _apply_command(
            cursor,
            operation_ref=operation_ref,
            space_ref=registered_space.space_ref,
            command_type="space.close.v1",
            request_digest=_digest("local-close"),
            expected_access_revision=1,
            payload={},
        )
        detail = _read_operation(cursor, operation_ref)[8]
        progress = OperationStatusDetailV1(detail).progress
        assert OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH not in progress.task_types
        assert progress.phase is OperationProgressPhaseV1.CLEANING
        still_blocking, total_count = _status_deletion_obligations(detail)
        assert still_blocking is True
        assert total_count == 2
    with pg18.connect("query") as connection, connection.transaction(), connection.cursor() as cursor:
        cursor.execute("SELECT kb_control.set_query_space_v1(%s::uuid)", (registered_space.space_ref,))
        cursor.execute("SELECT state, access_revision, pending_access_revision FROM kb_control.read_access_state_v1()")
        assert cursor.fetchone() == ("closing", 2, None)


def test_space_close_is_idempotent_and_preserves_deletion_and_publication_results(
    pg18: _Pg18Harness,
    registered_space: _RegisteredSpace,
) -> None:
    """仅有发布历史而无备份集时，并发关闭沿用原操作；本地删除完成后，后续发布不能改写结果。"""

    with pg18.connect() as connection, connection.transaction(), connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute("SELECT set_config('kb_control.space_ref',%s,true)", (registered_space.space_ref,))
        cursor.execute(
            """
            INSERT INTO kb_control.outbox (
                outbox_ref, space_ref, operation_ref, task_type, payload, payload_canonical_bytes,
                payload_digest, state, attempt_count, external_result_digest, completed_at
            )
            SELECT pg_catalog.uuidv7(), space_ref, operation_ref, 'kb-access-change-publish-once',
                   convert_from(change_canonical_bytes,'UTF8')::jsonb, change_canonical_bytes,
                   change_digest, 'succeeded', 1, %s::bytea, clock_timestamp()
              FROM kb_control.access_change WHERE space_ref=%s::uuid AND operation_ref=%s::uuid
            """,
            (_digest("previous-publication"), registered_space.space_ref, registered_space.operation_ref),
        )
        assert cursor.rowcount == 1

    with (
        pg18.connect("control") as connection,
        connection.transaction(force_rollback=True),
        connection.cursor() as cursor,
    ):
        later = _register_space(
            cursor,
            operation_ref=_uuid7(4),
            audience_kind="organization_private",
            organization_context_ref="integration-after-backup-publication",
            request_digest=_digest("register-after-publication"),
        )
        detail = _read_operation(cursor, later.operation_ref)[8]
        progress = OperationStatusDetailV1(detail).progress
        assert OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH in progress.task_types
        assert progress.phase is OperationProgressPhaseV1.QUEUED

    close_operation_ref = _uuid7(2)
    close_digest = _digest("close-space")
    pids: Queue[int] = Queue()

    def close_space(cursor: Any) -> Sequence[object]:
        return _apply_command(
            cursor, operation_ref=close_operation_ref, space_ref=registered_space.space_ref,
            command_type="space.close.v1", request_digest=close_digest,
            expected_access_revision=1, payload={},
        )

    def competing_close() -> Sequence[object]:
        with pg18.connect("control") as other, other.cursor() as cursor:
            cursor.execute("SET LOCAL statement_timeout='4s'")
            pids.put(other.info.backend_pid)
            return close_space(cursor)

    with ThreadPoolExecutor(max_workers=1) as executor:
        with pg18.connect("control") as first_connection, first_connection.cursor() as cursor:
            first = close_space(cursor)
            future = executor.submit(competing_close)
            pid = pids.get(timeout=3)
            deadline = time.monotonic() + 3
            while True:
                cursor.execute("SELECT pg_catalog.pg_blocking_pids(%s)", (pid,))
                blockers = cursor.fetchone()
                assert blockers is not None
                if first_connection.info.backend_pid in blockers[0]:
                    break
                assert time.monotonic() < deadline, "重放连接未阻塞于原受理事务"
                time.sleep(0.01)
            assert not future.done()
        replay = future.result(timeout=4)

    with pg18.connect("control") as connection, connection.transaction(), connection.cursor() as cursor:
        status = _read_operation(cursor, close_operation_ref)

        assert tuple(first[0:4]) == (close_operation_ref, "running", None, None)
        assert tuple(replay) == tuple(first)
        assert tuple(status[0:6]) == (
            close_operation_ref,
            registered_space.space_ref,
            "space.close.v1",
            "running",
            None,
            None,
        )
        detail = status[8]
        assert isinstance(detail, Mapping)
        deletion = detail.get("deletion_obligations")
        progress = OperationStatusDetailV1(detail).progress
        assert OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH in progress.task_types
        assert progress.phase is OperationProgressPhaseV1.CLEANING
        assert isinstance(deletion, Mapping)
        assert deletion.get("still_blocking") is True
        assert deletion.get("total_count") == 2

        with (
            pytest.raises(pg18.driver.errors.RaiseException, match="request_digest_conflict"),
            connection.transaction(),
        ):
            _apply_command(
                cursor,
                operation_ref=close_operation_ref,
                space_ref=registered_space.space_ref,
                command_type="space.close.v1",
                request_digest=_digest("changed-close-space"),
                expected_access_revision=1,
                payload={},
            )

        claimed = _claim_outbox(
            cursor,
            action_code="claim_next",
            task_type="kb-access-change-publish-once",
        )
        assert claimed is not None
        assert claimed["operation_ref"] == close_operation_ref
        assert claimed["state"] == "running"
        assert claimed["attempt_count"] == 1
        claimed_outbox_ref = claimed["outbox_ref"]
        assert isinstance(claimed_outbox_ref, str)

    # 领取身份先提交，独立终态读取才可核对同一次尝试。
    with pg18.connect("control") as connection, connection.transaction(), connection.cursor() as cursor:
        unknown = _complete_outbox(
            cursor,
            outbox_ref=claimed_outbox_ref,
            terminal_state="result_unknown",
            external_result_digest=None,
            verified_result={},
        )
        unknown_replay = _complete_outbox(
            cursor,
            outbox_ref=claimed_outbox_ref,
            terminal_state="result_unknown",
            external_result_digest=None,
            verified_result={},
        )
        assert unknown_replay == unknown
        assert unknown["state"] == "result_unknown"
        assert _read_operation(cursor, close_operation_ref)[3] == "result_unknown"

    assert _read_terminal(pg18, claimed_outbox_ref, 1) is None
    with pg18.connect() as connection, connection.transaction(), connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute(
            """
            UPDATE kb_control.outbox
               SET payload = jsonb_set(
                   payload,
                   '{reconciliation,claimed_at}',
                   to_jsonb((clock_timestamp() - interval '1 hour')::text),
                   true
               )
             WHERE outbox_ref = %s::uuid
            """,
            (claimed["outbox_ref"],),
        )

    with pg18.connect("control") as connection, connection.transaction(), connection.cursor() as cursor:
        inspected = _claim_outbox(
            cursor,
            action_code="inspect_reconcile_due",
            task_type="kb-access-change-publish-once",
        )
        assert inspected is not None and inspected["outbox_ref"] == claimed["outbox_ref"]
        reconciled = _claim_outbox(
            cursor,
            action_code="reconcile_next",
            task_type="kb-access-change-publish-once",
        )
        assert reconciled is not None and reconciled["outbox_ref"] == claimed["outbox_ref"]
        assert reconciled["attempt_count"] == 1
        reconciled_outbox_ref = reconciled["outbox_ref"]
        assert isinstance(reconciled_outbox_ref, str)

        access_digest, access_result = _access_publish_result(reconciled)
        succeeded = _complete_outbox(
            cursor,
            outbox_ref=reconciled_outbox_ref,
            terminal_state="succeeded",
            external_result_digest=access_digest,
            verified_result=access_result,
        )
        succeeded_replay = _complete_outbox(
            cursor,
            outbox_ref=reconciled_outbox_ref,
            terminal_state="succeeded",
            external_result_digest=access_digest,
            verified_result=access_result,
        )
        assert succeeded_replay == succeeded
        assert succeeded["state"] == "succeeded"
        # 当前完成事务未提交；另一只读连接仍不能授权清理。
        assert _read_terminal(pg18, claimed_outbox_ref, 1) is None

        closing_status = _read_operation(cursor, close_operation_ref)
        assert closing_status[3] == "running"
        closing_detail = closing_status[8]
        assert isinstance(closing_detail, Mapping)
        closing_deletion = closing_detail.get("deletion_obligations")
        assert isinstance(closing_deletion, Mapping)
        assert closing_deletion.get("still_blocking") is True

        completed_deletions = 0
        while True:
            inspected_deletion = _claim_outbox(cursor, action_code="inspect_next", task_type="kb-deletion-once")
            if inspected_deletion is None:
                break
            deletion_task = _claim_outbox(cursor, action_code="claim_inspected", task_type="kb-deletion-once")
            assert deletion_task is not None and deletion_task["outbox_ref"] == inspected_deletion["outbox_ref"]
            deletion_digest, deletion_result = _deletion_result(deletion_task)
            deletion_outbox_ref = deletion_task["outbox_ref"]
            assert isinstance(deletion_outbox_ref, str)
            deletion_state = _complete_outbox(
                cursor,
                outbox_ref=deletion_outbox_ref,
                terminal_state="succeeded",
                external_result_digest=deletion_digest,
                verified_result=deletion_result,
            )
            assert deletion_state["state"] == "succeeded"
            completed_deletions += 1
        assert completed_deletions == 2

        closed_publish = _claim_outbox(
            cursor,
            action_code="claim_next",
            task_type="kb-access-change-publish-once",
        )
        assert closed_publish is not None
        closed_payload = closed_publish["payload"]
        assert isinstance(closed_payload, Mapping)
        assert closed_payload["change_type"] == "space_closed"
        closed_digest, closed_result = _access_publish_result(closed_publish)
        closed_outbox_ref = closed_publish["outbox_ref"]
        assert isinstance(closed_outbox_ref, str)
        _complete_outbox(
            cursor,
            outbox_ref=closed_outbox_ref,
            terminal_state="succeeded",
            external_result_digest=closed_digest,
            verified_result=closed_result,
        )

        final_status = _read_operation(cursor, close_operation_ref)
        assert final_status[3] == "succeeded"
        # 未登记备份集时关闭在最后一次删除完成后本地提交；历史发布任务仍需独立收尾。
        assert final_status[4] == deletion_digest

        final_replay = _apply_command(
            cursor,
            operation_ref=close_operation_ref,
            space_ref=registered_space.space_ref,
            command_type="space.close.v1",
            request_digest=close_digest,
            expected_access_revision=1,
            payload={},
        )
        assert tuple(final_replay[0:4]) == (
            close_operation_ref,
            "succeeded",
            final_status[4],
            None,
        )

    terminal = _read_terminal(pg18, claimed_outbox_ref, 1)
    assert terminal is not None and terminal[0] == "succeeded"
    with pytest.raises(pg18.driver.errors.RaiseException, match="terminal_task_identity_invalid"):
        _read_terminal(pg18, claimed_outbox_ref, 2)
    with (
        pg18.connect("control") as connection,
        pytest.raises(pg18.driver.errors.RaiseException, match="terminal_reader_forbidden"),
    ):
        connection.execute("SELECT * FROM kb_control.read_one_shot_terminal_task_v1(%s,1)", (claimed_outbox_ref,))

    with (
        pg18.connect() as connection,
        connection.transaction(force_rollback=True),
        connection.cursor() as cursor,
    ):
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute(
            "SELECT state, access_revision FROM kb_control.space_registry WHERE space_ref = %s::uuid",
            (registered_space.space_ref,),
        )
        assert cursor.fetchone() == ("closed", 3)
        cursor.execute(
            """
            SELECT
                (SELECT count(*) FROM kb_control.outbox WHERE operation_ref = %s::uuid),
                (SELECT count(*) FROM kb_control.access_change WHERE operation_ref = %s::uuid)
            """,
            (close_operation_ref, close_operation_ref),
        )
        assert cursor.fetchone() == (4, 2)


def _cas_producer(cursor: Any, space: _RegisteredSpace, *, sequence: int, kind: str) -> dict[str, object]:
    """在回滚事务内登记原生产者事实，生产登记仍通过受控函数验证。"""
    refs = {
        name: _uuid7(sequence + offset)
        for offset, name in enumerate(("operation", "producer", "claim", "publication", "version", "writer"))
    }
    cursor.execute("SET LOCAL ROLE kb_control_owner")
    cursor.execute(
        "INSERT INTO kb_control.operation(operation_ref,space_ref,command_type,request_digest,caller_uid,state,"
        "build_request_canonical_bytes,import_manifest_digest) VALUES(%s,%s,%s,%s,10020,'running',%s,%s)",
        (
            refs["operation"],
            space.space_ref,
            "import_package.accept.v1" if kind == "import" else "knowledge_version.build.v1",
            hashlib.sha256(b"{}").digest(),
            None if kind == "import" else b"{}",
            hashlib.sha256(b"{}").digest() if kind == "import" else None,
        ),
    )
    if kind == "build":
        cursor.execute(
            "INSERT INTO kb_control.knowledge_version(space_ref,knowledge_version_ref,source_snapshot_ref,"
            "built_access_revision,build_input_digest,state,state_revision,created_operation_ref) "
            "VALUES(%s,%s,'cas-regression',1,%s,'building',1,%s)",
            (space.space_ref, refs["version"], _digest("input"), refs["operation"]),
        )
        cursor.execute(
            "INSERT INTO kb_control.build_attempt(space_ref,attempt_ref,knowledge_version_ref,state,collection_ref,"
            "writer_credential_ref,credential_expires_at,started_at,created_operation_ref,worker_start_ref,"
            "heartbeat_boottime_ns) VALUES(%s,%s,%s,'running',%s,%s,now()+interval '24 hours',now(),%s,%s,1)",
            (
                space.space_ref,
                refs["producer"],
                refs["version"],
                "kb_" + space.space_ref.replace("-", "") + "_" + refs["producer"].replace("-", ""),
                refs["writer"],
                refs["operation"],
                refs["claim"],
            ),
        )
    else:
        refs["publication"] = refs["claim"]
        cursor.execute("SET LOCAL ROLE kb_catalog_owner")
        cursor.execute(
            "INSERT INTO kb_catalog.import_package(space_ref,import_package_ref,manifest_canonical_bytes,"
            "manifest_digest,producer_identity_source,producer_ref,object_count,total_size_bytes,state,"
            "processing_revision,processing_stage,processing_claim_ref,processing_claim_expires_at,"
            "processing_last_heartbeat_at,processing_operation_ref) "
            "VALUES(%s,%s,'{}'::bytea,sha256('{}'::bytea),'workbench','cas-regression',1,17,'processing',5,"
            "'catalog_commit',%s,now()+interval '1 hour',now(),%s)",
            (space.space_ref, refs["producer"], refs["claim"], refs["operation"]),
        )
    cursor.execute("RESET ROLE")
    return {
        "publication_ref": refs["publication"],
        "space_ref": space.space_ref,
        "operation_ref": refs["operation"],
        "producer_kind": kind,
        "producer_ref": refs["producer"],
        "producer_claim_ref": refs["claim"],
    }


def _register_cas(cursor: Any, producer: Mapping[str, object], digest: str, size: int = 17) -> CasProducerIdentityV1:
    """登记单对象固定集合并核回执，保存原身份供丢回执后的精确恢复。"""
    objects = (CasPublicationObjectV1(digest, size),)
    collection_digest = cas_publication_collection_digest_v1(objects)
    document = dict(producer) | {"collection_digest": collection_digest, "objects": [objects[0].to_object()]}
    cursor.execute("SET LOCAL ROLE kb_control_owner")
    cursor.execute("SELECT kb_control.register_cas_publication_v1(%s::jsonb)", (json.dumps(document),))
    assert cursor.fetchone() == (
        {"publication_ref": producer["publication_ref"], "collection_digest": collection_digest, "object_count": 1},
    )
    return CasProducerIdentityV1.from_object({"schema_version": 1, **producer, "collection_digest": collection_digest})


def _prepare_cas(cursor: Any, producer: CasProducerIdentityV1) -> None:
    """模拟窄宿主缺席证据；仅验证数据库采用，不能替代实际宿主联调。"""
    cursor.execute(
        "SELECT kb_control.prepare_cas_publication_reclaim_v1(%s,%s::jsonb,%s)",
        (producer.publication_ref, json.dumps(producer.to_object()), bytes.fromhex(producer.absence_digest[7:])),
    )


@pytest.mark.parametrize(("target_kind", "content_name", "producer_kind"), [
    ("source_cas", "original-file", "import"),
    ("canonical_content", "canonical-text", "build"),
])
def test_cas_registration_waits_only_for_the_same_objects_queued_deletion(
    pg18: _Pg18Harness, registered_space: _RegisteredSpace,
    target_kind: str, content_name: str, producer_kind: str,
) -> None:
    """真实撤权排队后拒绝同对象新引用；不同内容、不同空间和已结清义务分别验证。"""
    with pg18.connect() as connection, connection.transaction(force_rollback=True), connection.cursor() as cursor:
        source, _content = _insert_deletion_document(cursor, registered_space)
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        _apply_command(
            cursor, operation_ref=_uuid7(540), space_ref=registered_space.space_ref,
            command_type="source.revoke.v1", request_digest=_digest("queued-cas-revoke"),
            expected_access_revision=1, payload={"source_ref": source},
        )
        digest = "sha256:" + _digest(content_name).hex()
        other_space = _register_space(
            cursor, operation_ref=_uuid7(600), audience_kind="organization_private",
            organization_context_ref="cas-registration-other", request_digest=_digest("other-cas-space"),
        )
        # 辅助成功场景分别回滚，构建生产者始终独占全库活动槽。
        for scope, content, size, sequence in (
            (registered_space, "sha256:" + _digest("unrelated-cas").hex(), 17, 580),
            (other_space, digest, 1, 620),
        ):
            with connection.transaction(force_rollback=True):
                auxiliary = _cas_producer(cursor, scope, sequence=sequence, kind="build")
                _register_cas(cursor, auxiliary, content, size)
        producer = _cas_producer(cursor, registered_space, sequence=560, kind=producer_kind)
        for state in ("pending", "failed"):
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            cursor.execute(
                "UPDATE kb_control.deletion_obligation SET state=%s WHERE created_operation_ref=%s "
                "AND target_kind=%s AND target_ref=%s",
                (state, _uuid7(540), target_kind, digest),
            )
            assert cursor.rowcount == 1
            if producer_kind == "import":
                obj = CasPublicationObjectV1(digest, 1)
                collection = cas_publication_collection_digest_v1((obj,))
                document = producer | {"collection_digest": collection, "objects": [obj.to_object()]}
                cursor.execute("SELECT kb_control.register_cas_publication_v1(%s::jsonb)", (json.dumps(document),))
                assert cursor.fetchone() == ({"publication_ref": producer["publication_ref"],
                                              "collection_digest": collection, "state": "waiting_cleanup"},)
                cursor.execute("SELECT kb_control.outbox_dependencies_ready_v1(task,false) FROM kb_control.outbox task "
                               "JOIN kb_control.deletion_obligation own USING(outbox_ref) "
                               "WHERE own.created_operation_ref=%s AND own.target_ref=%s", (_uuid7(540), digest))
                assert cursor.fetchone() == (True,)
            else:
                with (
                    pytest.raises(pg18.driver.Error, match="cas_publication_object_exclusive"), connection.transaction()
                ):
                    _register_cas(cursor, producer, digest, 1)
        cursor.execute(
            "SELECT count(*) FROM kb_control.cas_publication WHERE publication_ref=%s",
            (producer["publication_ref"],),
        )
        assert cursor.fetchone() == (0,)
        # 合成终态只隔离登记门禁；物理缺席与宿主清理后的槽位解除由独立执行链验证。
        cursor.execute(
            "UPDATE kb_control.deletion_obligation SET state='succeeded',result_digest=%s,completed_at=now() "
            "WHERE created_operation_ref=%s AND target_kind=%s AND target_ref=%s",
            (_digest("queued-cas-complete"), _uuid7(540), target_kind, digest),
        )
        assert cursor.rowcount == 1
        _register_cas(cursor, producer, digest, 1)


@pytest.mark.parametrize("with_diagnostic", [False, True])
def test_import_waits_for_its_raw_content_then_retries_the_verified_failure(
    pg18: _Pg18Harness, registered_space: _RegisteredSpace, with_diagnostic: bool,
) -> None:
    """工作台原操作让出同内容清理，失败后以相同清单穿过受理与领取的两次核验。"""
    space = registered_space.space_ref
    original, retry, revoke = (_uuid7(n) for n in (8301, 8302, 8303))
    document = cast(dict[str, Any], _minimal_manifest())
    raw = "sha256:" + _digest("original-file").hex()
    document.update(space_ref=space, producer_ref="import-retry-test")
    document["objects"][0].update(sha256=raw, source_ref=_uuid7(8390))
    document["manifest_digest"] = _digest_without(document, "manifest_digest")
    digest_input = canonical_json_bytes_v1({k: v for k, v in document.items() if k != "manifest_digest"})
    manifest = canonical_json_bytes_v1(document)
    authority = {"role": "platform_admin", "actor": {
        "identity_source": "workbench", "user_account_ref": document["producer_ref"],
        "organization_context_ref": registered_space.organization_context_ref,
        "department_refs": [], "position_refs": [],
        "effective_scope_refs": sorted(management_scope_refs_v1(ManagementRoleV1.PLATFORM_ADMIN)),
    }}
    with pg18.connect() as connection, connection.transaction(force_rollback=True), connection.cursor() as cursor:
        source, _ = _insert_deletion_document(cursor, registered_space)
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        _apply_command(cursor, operation_ref=revoke, space_ref=space, command_type="source.revoke.v1",
                       request_digest=_digest("raw-revoke"), expected_access_revision=1, payload={"source_ref": source})

        def accept(ref: str) -> None:
            cursor.execute("SELECT access_revision FROM kb_control.space_registry WHERE space_ref=%s", (space,))
            revision = cursor.fetchone()[0]
            result = _apply_command(cursor, operation_ref=ref, space_ref=space, command_type="import_package.accept.v1",
                                    request_digest=_digest(ref), expected_access_revision=revision, authority=authority,
                                    payload={"manifest_digest": document["manifest_digest"]})
            assert result[1] == "accepted"

        def claim(ref: str, claim_ref: str) -> list[tuple[int]]:
            cursor.execute("SELECT processing_revision FROM kb_control.claim_import_package("
                           "%s,%s,%s,%s,%s,%s,clock_timestamp()+interval '1 hour',%s)",
                           (space, document["package_ref"], manifest, digest_input,
                            hashlib.sha256(digest_input).digest(), claim_ref, ref))
            rows: list[tuple[int]] = cursor.fetchall()
            return rows

        accept(original)
        first_claim = _uuid7(8304)
        assert claim(original, first_claim) == []
        cursor.execute("SELECT state, kb_control.operation_progress_v1(operation_ref)->>'reason_code' "
                       "FROM kb_control.operation WHERE operation_ref=%s", (original,))
        assert cursor.fetchone() == ("accepted", "import_content_cleanup_pending")
        cursor.execute("SELECT * FROM kb_control.next_workbench_imports_v1()")
        assert cursor.fetchall() == []
        cursor.execute("UPDATE kb_control.deletion_obligation SET state='succeeded',"
                       "result_digest=%s,completed_at=now() "
                       "WHERE created_operation_ref=%s AND target_ref=%s", (_digest("removed"), revoke, raw))
        assert cursor.rowcount == 1
        cursor.execute("SELECT * FROM kb_control.next_workbench_imports_v1()")
        assert [str(row[0]) for row in cursor.fetchall()] == [original]
        [(revision,)] = claim(original, first_claim)
        code = "import_processing_dependency_failed"
        details = [{"stage": "parsing", "file": document["objects"][0]["relative_path"], "part": None,
                    "object_type": "pdf", "reason_code": code}] if with_diagnostic else []
        cursor.execute("SELECT state FROM kb_control.advance_import_package(%s,%s,%s,%s,NULL,NULL,"
                       "'failed_retryable',%s,%s::jsonb)",
                       (space, document["package_ref"], revision, first_claim, [code], json.dumps(details)))
        assert cursor.fetchone() == ("failed_retryable",)
        with connection.transaction(force_rollback=True):
            cursor.execute("UPDATE kb_control.operation SET result_digest=%s WHERE operation_ref=%s",
                           (_digest("wrong"), original))
            with (
                pytest.raises(pg18.driver.Error, match="import_retry_previous_operation_invalid"),
                connection.transaction(),
            ):
                accept(retry)
        accept(retry)
        assert len(claim(retry, _uuid7(8305))) == 1
        cursor.execute("SELECT state,import_retry_previous_operation_ref::text FROM kb_control.operation "
                       "WHERE operation_ref=%s", (retry,))
        assert cursor.fetchone() == ("running", original)


def test_cas_shared_import_build_reclaim_restarts_and_rejects_old_generation(
    pg18: _Pg18Harness,
    registered_space: _RegisteredSpace,
) -> None:
    """共享保护结清、物理缺席采用、清理后解除和迟到 token 均绑定原操作。"""
    with pg18.connect() as connection, connection.transaction(force_rollback=True), connection.cursor() as cursor:
        first = _cas_producer(cursor, registered_space, sequence=400, kind="import")
        second = _cas_producer(cursor, registered_space, sequence=420, kind="build")
        digest = "sha256:" + _digest("shared-cas").hex()
        import_group = _register_cas(cursor, first, digest)
        build_group = _register_cas(cursor, second, digest)
        # 登记响应丢失只重读同发布组；同摘要大小不一致拒绝且原明细不变。
        assert _register_cas(cursor, first, digest) == import_group
        with pytest.raises(pg18.driver.Error, match="cas_publication_identity_conflict"), connection.transaction():
            _register_cas(cursor, second, digest, 18)
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute(
            "UPDATE kb_control.operation SET state='failed_retryable',completed_at=now(),"
            "result_digest=sha256('{}'::bytea),failure_code='cas_test_failed' WHERE operation_ref=ANY(%s::uuid[])",
            ([first["operation_ref"], second["operation_ref"]],),
        )
        cursor.execute(
            "UPDATE kb_control.build_attempt SET state='failed',finished_at=now(),"
            "failure_code='cas_test_failed' WHERE attempt_ref=%s",
            (second["producer_ref"],),
        )
        with (
            pytest.raises(pg18.driver.Error, match="cas_publication_producer_identity_conflict"),
            connection.transaction(),
        ):
            cursor.execute(
                "SELECT kb_control.prepare_cas_publication_reclaim_v1(%s,%s::jsonb,%s)",
                (import_group.publication_ref, json.dumps(import_group.to_object()), _digest("wrong-proof")),
            )
        _prepare_cas(cursor, import_group)
        cursor.execute("SELECT count(*) FROM kb_control.cas_object_lifecycle WHERE reclaim_token IS NOT NULL")
        assert cursor.fetchone() == (0,)
        _prepare_cas(cursor, build_group)
        _prepare_cas(cursor, build_group)  # 原准备提交回执丢失后仍是同 outbox/token。
        cursor.execute(
            "SELECT reclaim_outbox_ref,reclaim_token,generation FROM kb_control.cas_object_lifecycle "
            "WHERE space_ref=%s AND object_digest=%s",
            (registered_space.space_ref, bytes.fromhex(digest[7:])),
        )
        outbox, token, generation = cursor.fetchone()
        assert generation == 1
        cursor.execute("RESET ROLE")
        next_producer = _cas_producer(cursor, registered_space, sequence=440, kind="build")
        with pytest.raises(pg18.driver.Error, match="cas_publication_object_exclusive"), connection.transaction():
            _register_cas(cursor, next_producer, digest)
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        claimed = _claim_outbox(cursor, action_code="claim_next", task_type="kb-deletion-once")
        assert claimed is not None and claimed["outbox_ref"] == str(outbox)
        payload = claimed["payload"]
        assert isinstance(payload, dict) and payload["server_cas_context"]["slot"]["token"] == str(token)
        # 物理删除后重启仍领取/对账原 record；成功采用之前槽位不能解除。
        with (
            pytest.raises(pg18.driver.Error, match="cas_deletion_terminal_identity_conflict"),
            connection.transaction(),
        ):
            cursor.execute(
                "SELECT kb_control.close_cas_deletion_slot_v1(%s,%s,%s,1,%s,%s)",
                (outbox, token, generation, _digest("wrong"), _digest("wrong")),
            )
        result = {
            "obligation_ref": payload["obligation_ref"],
            "target_kind": "publication_cas",
            "target_ref": digest,
            "target_absent": True,
            "absence_probe_digest": "sha256:" + _digest("absence").hex(),
        }
        result_digest = hashlib.sha256(canonical_json_bytes_v1(result)).digest()
        completed = _complete_outbox(
            cursor,
            outbox_ref=str(outbox),
            terminal_state="succeeded",
            external_result_digest=result_digest,
            verified_result=result,
        )
        terminal_payload = completed["payload"]
        assert isinstance(terminal_payload, dict)
        payload_digest = hashlib.sha256(canonical_json_bytes_v1(terminal_payload)).digest()
        cursor.execute("SELECT count(*) FROM kb_control.read_terminal_cas_deletions_v1(NULL)")
        assert cursor.fetchone() == (1,)
        # 宿主清理尚未证明时只读终态，token仍保持；证明后按同代次解除。
        cursor.execute(
            "SELECT reclaim_token FROM kb_control.cas_object_lifecycle WHERE space_ref=%s",
            (registered_space.space_ref,),
        )
        assert cursor.fetchone() == (token,)
        close = (outbox, token, generation, 1, payload_digest, result_digest)
        for _ in range(2):
            cursor.execute("SELECT kb_control.close_cas_deletion_slot_v1(%s,%s,%s,%s,%s,%s)", close)
        cursor.execute("RESET ROLE")
        next_group = _register_cas(cursor, next_producer, digest)
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute(
            "UPDATE kb_control.operation SET state='failed_retryable',completed_at=now(),"
            "result_digest=sha256('{}'::bytea),failure_code='cas_test_failed' WHERE operation_ref=%s",
            (next_producer["operation_ref"],),
        )
        _prepare_cas(cursor, next_group)
        with pytest.raises(pg18.driver.Error, match="cas_deletion_slot_identity_conflict"), connection.transaction():
            cursor.execute("SELECT kb_control.close_cas_deletion_slot_v1(%s,%s,%s,%s,%s,%s)", close)
        cursor.execute(
            "SELECT generation,reclaim_token IS NOT NULL FROM kb_control.cas_object_lifecycle " "WHERE space_ref=%s",
            (registered_space.space_ref,),
        )
        assert cursor.fetchone() == (2, True)
        cursor.execute(
            "SELECT bool_and(state='failed_retryable') FROM kb_control.operation WHERE operation_ref=ANY(%s::uuid[])",
            ([first["operation_ref"], second["operation_ref"], next_producer["operation_ref"]],),
        )
        assert cursor.fetchone() == (True,)


def test_cas_adoption_checks_exact_sizes_and_keeps_failed_build_adoption_fact(
    pg18: _Pg18Harness,
    registered_space: _RegisteredSpace,
) -> None:
    """采用原事务失败不解除保护；曾采用的失败批次从原发布组回收且不改采用摘要。"""
    with pg18.connect() as connection, connection.transaction(force_rollback=True), connection.cursor() as cursor:
        producer = _cas_producer(cursor, registered_space, sequence=460, kind="build")
        digest = "sha256:" + _digest("adopted-cas").hex()
        group = _register_cas(cursor, producer, digest)
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        commit = {
            "space_ref": group.space_ref,
            "cas_publication_ref": group.publication_ref,
            "attempt_ref": group.producer_ref,
            "worker_start_ref": group.producer_claim_ref,
            "evidence_units": [
                {"content_object_ref": digest, "content_byte_range": {"start_byte": 0, "end_byte_exclusive": 18}}
            ],
        }
        basis = _digest("adoption")
        with pytest.raises(pg18.driver.Error, match="cas_publication_adoption_set_conflict"), connection.transaction():
            cursor.execute("SELECT kb_control.adopt_cas_publication_v1(%s::jsonb,%s)", (json.dumps(commit), basis))
        cursor.execute(
            "SELECT settled_at FROM kb_control.cas_publication WHERE publication_ref=%s", (group.publication_ref,)
        )
        assert cursor.fetchone() == (None,)
        commit["evidence_units"] = [
            {"content_object_ref": digest, "content_byte_range": {"start_byte": 0, "end_byte_exclusive": 17}},
        ]
        cursor.execute("SELECT kb_control.adopt_cas_publication_v1(%s::jsonb,%s)", (json.dumps(commit), basis))
        # 合法目录提交在活动公开函数内先完成；这里隔离核采用 helper 的精确集合及后续失败规则。
        cursor.execute(
            "UPDATE kb_control.build_attempt SET state='failed',failure_code='failed_after_batch',"
            "finished_at=now() WHERE attempt_ref=%s",
            (group.producer_ref,),
        )
        _insert_deletion_document(cursor, registered_space)
        material = _uuid7(470)
        cursor.execute(
            "INSERT INTO kb_catalog.material(space_ref,material_ref,source_version_ref,canonical_document_ref,"
            "material_kind,stable_locator_ref,content_digest,derivation_digest,metadata) "
            "VALUES(%s,%s,%s,%s,'prose','cas-locator',%s,%s,'{}'::jsonb)",
            (group.space_ref, material, _uuid7(101), _uuid7(105), _digest("material"), basis),
        )
        cursor.execute(
            "INSERT INTO kb_catalog.evidence_unit(space_ref,evidence_unit_ref,material_ref,attempt_ref,unit_kind,"
            "stable_locator_ref,unit_ordinal,parent_stable_locator_ref,start_token,end_token_exclusive,start_byte,"
            "end_byte_exclusive,required_relations_digest,knowledge_version_ref,unit_identity_digest,"
            "content_object_ref,content_digest,token_count,point_write_digest,retrieval_input_digest) "
            "VALUES(%s,%s,%s,%s,'child','cas-unit',0,'cas-parent',0,1,0,17,%s,%s,%s,%s,%s,1,%s,%s)",
            (
                group.space_ref,
                _uuid7(471),
                material,
                group.producer_ref,
                basis,
                _uuid7(464),
                basis,
                digest,
                bytes.fromhex(digest[7:]),
                basis,
                basis,
            ),
        )
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute("SELECT value FROM kb_control.read_abandoned_cas_publications_v1(NULL) value")
        assert group.to_object() not in [row[0] for row in cursor.fetchall()]
        with pytest.raises(pg18.driver.Error, match="cas_publication_producer_not_retired"), connection.transaction():
            _prepare_cas(cursor, group)
        cursor.execute("SET LOCAL ROLE kb_catalog_owner")
        cursor.execute(
            "DELETE FROM kb_catalog.evidence_unit WHERE space_ref=%s AND evidence_unit_ref=%s",
            (group.space_ref, _uuid7(471)),
        )
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute("SELECT value FROM kb_control.read_abandoned_cas_publications_v1(NULL) value")
        assert group.to_object() in [row[0] for row in cursor.fetchall()]
        _prepare_cas(cursor, group)
        cursor.execute(
            "SELECT settlement_basis,settlement_digest,reclaim_prepared_at IS NOT NULL "
            "FROM kb_control.cas_publication WHERE publication_ref=%s",
            (group.publication_ref,),
        )
        assert cursor.fetchone() == ("adopted", basis, True)


def test_cas_reclaim_retains_shared_catalog_content(pg18: _Pg18Harness, registered_space: _RegisteredSpace) -> None:
    """失败发布结清只解除本发布保护；已有来源引用保持物理对象且不派发删除。"""
    with pg18.connect() as connection, connection.transaction(force_rollback=True), connection.cursor() as cursor:
        _insert_deletion_document(cursor, registered_space)
        producer = _cas_producer(cursor, registered_space, sequence=480, kind="import")
        group = _register_cas(cursor, producer, "sha256:" + _digest("original-file").hex(), 1)
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute(
            "SELECT target_ref FROM kb_control.list_governed_content_targets_v1(%s,'source_lineage',%s,now()) "
            "WHERE target_ref=%s",
            (group.space_ref, _uuid7(100), "sha256:" + _digest("original-file").hex()),
        )
        assert cursor.fetchall() == []  # 先登记的发布保护排除新物理清退目标。
        cursor.execute(
            "UPDATE kb_control.operation SET state='failed_retryable',completed_at=now(),"
            "result_digest=sha256('{}'::bytea),failure_code='cas_test_failed' WHERE operation_ref=%s",
            (group.operation_ref,),
        )
        _prepare_cas(cursor, group)
        cursor.execute(
            "SELECT generation,reclaim_token FROM kb_control.cas_object_lifecycle "
            "WHERE space_ref=%s AND object_digest=%s",
            (group.space_ref, _digest("original-file")),
        )
        assert cursor.fetchone() == (0, None)
        cursor.execute("SELECT count(*) FROM kb_control.outbox WHERE operation_ref=%s", (group.operation_ref,))
        assert cursor.fetchone() == (0,)
        cursor.execute(
            "SELECT reclaim_prepared_at IS NOT NULL FROM kb_control.cas_publication WHERE publication_ref=%s",
            (group.publication_ref,),
        )
        assert cursor.fetchone() == (True,)


def test_cas_reclaim_waits_for_its_references_catalog_retirement(
    pg18: _Pg18Harness, registered_space: _RegisteredSpace,
) -> None:
    """先发布保护再撤权时，关系清退前不提前结清，引用移除后仍可生成原对象回收。"""
    with pg18.connect() as connection, connection.transaction(force_rollback=True), connection.cursor() as cursor:
        source, _ = _insert_deletion_document(cursor, registered_space)
        digest = "sha256:" + _digest("original-file").hex()
        producer = _cas_producer(cursor, registered_space, sequence=640, kind="import")
        group = _register_cas(cursor, producer, digest, 1)
        _apply_command(
            cursor, operation_ref=_uuid7(660), space_ref=group.space_ref,
            command_type="source.revoke.v1", request_digest=_digest("protected-source-revoke"),
            expected_access_revision=1, payload={"source_ref": source},
        )
        cursor.execute(
            "SELECT target_ref FROM kb_control.deletion_obligation WHERE created_operation_ref=%s "
            "AND target_kind IN ('source_cas','canonical_content') AND target_ref=%s",
            (_uuid7(660), digest),
        )
        assert cursor.fetchall() == []
        cursor.execute(
            "SELECT outbox_ref,obligation_ref,target_ref FROM kb_control.deletion_obligation "
            "WHERE created_operation_ref=%s AND target_kind='postgres_relation'",
            (_uuid7(660),),
        )
        relation = cursor.fetchone()
        assert relation is not None
        cursor.execute(
            "UPDATE kb_control.operation SET state='failed_retryable',completed_at=now(),"
            "result_digest=sha256('{}'::bytea),failure_code='cas_test_failed' WHERE operation_ref=%s",
            (group.operation_ref,),
        )
        cursor.execute("SELECT value FROM kb_control.read_abandoned_cas_publications_v1(NULL) value")
        assert group.to_object() not in [row[0] for row in cursor.fetchall()]
        _prepare_cas(cursor, group)
        cursor.execute(
            "SELECT settled_at,reclaim_prepared_at,producer_absence_digest FROM kb_control.cas_publication "
            "WHERE publication_ref=%s", (group.publication_ref,),
        )
        assert cursor.fetchone() == (None, None, None)

        # 辅助生产者使用构建身份，不引入与回收范围无关的全局导入领取槽竞争。
        other_space = _register_space(
            cursor, operation_ref=_uuid7(680), audience_kind="organization_private",
            organization_context_ref="cas-retirement-other", request_digest=_digest("cas-retirement-other"),
        )
        unrelated = []
        for scope, content, sequence in (
            (registered_space, "sha256:" + _digest("unrelated-cas-retirement").hex(), 700),
            (other_space, digest, 720),
        ):
            item = _register_cas(cursor, _cas_producer(cursor, scope, sequence=sequence, kind="build"), content, 1)
            cursor.execute(
                "UPDATE kb_control.operation SET state='failed_retryable',completed_at=now(),"
                "result_digest=sha256('{}'::bytea),failure_code='cas_test_failed' WHERE operation_ref=%s",
                (item.operation_ref,),
            )
            cursor.execute(
                "UPDATE kb_control.build_attempt SET state='failed',finished_at=now(),"
                "failure_code='cas_test_failed' WHERE space_ref=%s AND attempt_ref=%s "
                "AND created_operation_ref=%s AND state='running'",
                (item.space_ref, item.producer_ref, item.operation_ref),
            )
            assert cursor.rowcount == 1
            unrelated.append(item)
        cursor.execute("SELECT value FROM kb_control.read_abandoned_cas_publications_v1(NULL) value")
        candidates = [row[0] for row in cursor.fetchall()]
        assert group.to_object() not in candidates
        for item in unrelated:
            assert item.to_object() in candidates
            _prepare_cas(cursor, item)
            cursor.execute(
                "SELECT reclaim_prepared_at IS NOT NULL FROM kb_control.cas_publication WHERE publication_ref=%s",
                (item.publication_ref,),
            )
            assert cursor.fetchone() == (True,)

        # 隔离真实目录删除步骤；不构造物理删除成功回执，也不声称完成宿主关系与 WAL 清退。
        cursor.execute("SET LOCAL ROLE kb_catalog_owner")
        cursor.execute(
            "SELECT target_ref FROM kb_catalog.process_catalog_deletion_v1("
            "'apply_verified_target',%s,NULL,NULL,%s,%s,'postgres_relation',%s)",
            (group.space_ref, *relation),
        )
        assert cursor.fetchone() == (relation[2],)
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute("SELECT value FROM kb_control.read_abandoned_cas_publications_v1(NULL) value")
        assert group.to_object() in [row[0] for row in cursor.fetchall()]
        _prepare_cas(cursor, group)
        _prepare_cas(cursor, group)
        cursor.execute(
            "SELECT target_kind,target_ref,state FROM kb_control.deletion_obligation "
            "WHERE trigger_object_kind='cas_publication' AND trigger_object_ref=%s",
            (group.publication_ref,),
        )
        assert cursor.fetchall() == [("publication_cas", digest, "pending")]


def test_cleanup_hands_space_to_waiting_import_between_objects(
    pg18: _Pg18Harness, registered_space: _RegisteredSpace,
) -> None:
    """同一空间的清理、导入交替领取；宿主未接走的导入仅获一次有限等待窗口。"""
    space, revoke, upload = registered_space.space_ref, _uuid7(749), _uuid7(750)
    with pg18.connect() as connection, connection.transaction(force_rollback=True), connection.cursor() as cursor:
        source, _ = _insert_deletion_document(cursor, registered_space)
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        _apply_command(
            cursor, operation_ref=revoke, space_ref=space, command_type="source.revoke.v1",
            request_digest=_digest("yield-delete"), expected_access_revision=1, payload={"source_ref": source},
        )
        cursor.execute(
            "INSERT INTO kb_control.operation(operation_ref,space_ref,command_type,request_digest,caller_uid,"
            "state,import_manifest_digest,accepted_authority,accepted_at) VALUES(%s,%s,'import_package.accept.v1',"
            "%s,10020,'accepted',%s,%s::jsonb,clock_timestamp()-interval '1 minute')",
            (upload, space, _digest("yield-import"), _digest("yield-manifest"),
             json.dumps({"actor": {"identity_source": "workbench"}})),
        )
        cursor.execute("SELECT outbox_ref FROM kb_control.deletion_obligation WHERE created_operation_ref=%s "
                       "AND target_kind='canonical_content' LIMIT 1", (revoke,))
        first = cursor.fetchone()[0]
        cursor.execute("UPDATE kb_control.outbox SET state='running',attempt_count=1 WHERE outbox_ref=%s", (first,))
        cursor.execute("UPDATE kb_control.deletion_obligation SET state='running' WHERE outbox_ref=%s", (first,))
        ready_import = "SELECT ref::text FROM kb_control.next_workbench_imports_v1() ref"
        cursor.execute(ready_import)
        assert (upload,) not in cursor.fetchall()
        cursor.execute("UPDATE kb_control.outbox SET state='succeeded',external_result_digest=%s,"
                       "completed_at=clock_timestamp() WHERE outbox_ref=%s", (_digest("readback"), first))
        cursor.execute("UPDATE kb_control.deletion_obligation SET state='succeeded',result_digest=%s,"
                       "completed_at=clock_timestamp() WHERE outbox_ref=%s", (_digest("readback"), first))
        candidate = ("SELECT kb_control.outbox_dependencies_ready_v1(task,false) FROM kb_control.outbox task "
                     "WHERE operation_ref=%s AND payload->>'target_kind'='grounded_answer'")
        cursor.execute(ready_import)
        assert (upload,) in cursor.fetchall()
        cursor.execute(candidate, (revoke,))
        assert cursor.fetchone() == (False,)
        cursor.execute("UPDATE kb_control.deletion_obligation SET completed_at=completed_at-interval '31 seconds' "
                       "WHERE outbox_ref=%s", (first,))
        cursor.execute(candidate, (revoke,))
        assert cursor.fetchone() == (True,)
        cursor.execute("UPDATE kb_control.operation SET state='running' WHERE operation_ref=%s", (upload,))
        cursor.execute(candidate, (revoke,))
        assert cursor.fetchone() == (False,)


@pytest.mark.parametrize("purged", [False, True])
def test_import_queue_reaps_expired_head_and_preserves_live_claim(
    pg18: _Pg18Harness, registered_space: _RegisteredSpace, purged: bool,
) -> None:
    """每包一份租约，两个名额均已占用时保持原收件，分别回收过期包或关闭的空间。"""
    with pg18.connect() as connection, connection.transaction(force_rollback=True), connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        _apply_command(cursor, operation_ref=_uuid7(744), space_ref=None, command_type="space.register.v1",
                       request_digest=_digest("queue-other"), expected_access_revision=None,
                       payload={"audience_kind": "organization_private", "organization_context_ref": "queue-other",
                                "use_context": "general_assistance"})
        cursor.execute("SELECT space_ref FROM kb_control.operation WHERE operation_ref=%s", (_uuid7(744),))
        other_space = cursor.fetchone()[0]
        actor = json.dumps({"actor": {"identity_source": "workbench"}})
        tail, following = _uuid7(760), _uuid7(761)
        cursor.executemany(
            "INSERT INTO kb_control.operation(operation_ref,space_ref,command_type,request_digest,caller_uid,"
            "state,import_manifest_digest,accepted_authority) VALUES(%s,%s,'import_package.accept.v1',%s,10020,"
            "'accepted',%s,%s::jsonb)",
            [(ref, other_space, _digest(ref), _digest("manifest"), actor) for ref in (tail, following)],
        )
        select_ready = "SELECT ref::text FROM kb_control.next_workbench_imports_v1() AS ref"
        cursor.execute(select_ready)
        assert cursor.fetchall() == [(tail,), (following,)]
        head = _cas_producer(cursor, registered_space, sequence=750, kind="import")
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute("UPDATE kb_control.operation SET accepted_authority=%s::jsonb WHERE operation_ref=%s",
                       (actor, head["operation_ref"]))
        cursor.execute(select_ready)
        assert cursor.fetchall() == [(tail,)]
        sibling = _cas_producer(
            cursor, replace(registered_space, space_ref=str(other_space)), sequence=780, kind="import",
        )
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute(select_ready)
        assert cursor.fetchall() == []
        # 模拟先前已经派发的工作进程在槽被占用时才到达数据库。
        cursor.execute(
            "SELECT count(*) FROM kb_control.claim_import_package(%s,%s,%s,%s,%s,%s,now()+interval '1 hour',%s)",
            (other_space, _uuid7(762), b"{}", b"manifest", _digest("manifest"), _uuid7(763), tail),
        )
        assert cursor.fetchone() == (0,)
        cursor.execute("SELECT state,failure_code FROM kb_control.operation WHERE operation_ref=%s", (tail,))
        assert cursor.fetchone() == ("accepted", None)
        if purged:
            cursor.execute("UPDATE kb_control.space_registry SET state='closed',closed_at=now() WHERE space_ref=%s",
                           (registered_space.space_ref,))
            cursor.execute("SET LOCAL ROLE kb_catalog_owner")
            cursor.execute("DELETE FROM kb_catalog.import_package WHERE processing_operation_ref=%s",
                           (head["operation_ref"],))
        else:
            cursor.execute("SET LOCAL ROLE kb_catalog_owner")
            cursor.execute(
                "UPDATE kb_catalog.import_package SET processing_claim_expires_at=now()-interval '1 second' "
                "WHERE processing_operation_ref=ANY(%s::uuid[])", ([head["operation_ref"], sibling["operation_ref"]],),
            )
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        for _ in range(2):
            cursor.execute(select_ready)
            assert cursor.fetchall() == ([(tail,)] if purged else [(tail,), (following,)])
        cursor.execute("SELECT state,failure_code FROM kb_control.operation WHERE operation_ref=%s",
                       (head["operation_ref"],))
        expected = (("failed_terminal", "import_package_space_not_writable") if purged
                    else ("failed_retryable", "import_processing_claim_expired"))
        assert cursor.fetchone() == expected
        cursor.execute("SELECT state,failure_code FROM kb_control.operation WHERE operation_ref=%s",
                       (sibling["operation_ref"],))
        assert cursor.fetchone() == (("running", None) if purged else expected)


def test_import_preview_receipt_survives_retry_and_page_reopen(
    pg18: _Pg18Harness, registered_space: _RegisteredSpace,
) -> None:
    """提交只登记待核验；后台领取和页面先后确认时保留同一份可读时间。"""
    with pg18.connect() as connection, connection.transaction(force_rollback=True), connection.cursor() as cursor:
        producer = _cas_producer(cursor, registered_space, sequence=780, kind="import")
        operation, package = producer["operation_ref"], producer["producer_ref"]
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute("UPDATE kb_control.operation SET accepted_authority=%s::jsonb WHERE operation_ref=%s",
                       (json.dumps({"actor": {"identity_source": "workbench"}}), operation))
        cursor.execute("SET LOCAL ROLE kb_catalog_owner")
        cursor.execute(
            "UPDATE kb_catalog.import_package SET state='accepted',processing_revision=processing_revision+1,"
            "processing_stage=NULL,processing_claim_ref=NULL,processing_claim_expires_at=NULL,"
            "processing_last_heartbeat_at=NULL,processing_operation_ref=NULL,terminal_operation_ref=%s,"
            "finished_at=clock_timestamp() WHERE import_package_ref=%s", (operation, package),
        )
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute("UPDATE kb_control.operation SET state='succeeded',completed_at=clock_timestamp(),"
                       "result_digest=request_digest WHERE operation_ref=%s RETURNING completed_at", (operation,))
        imported_at = cursor.fetchone()[0]
        cursor.execute("SELECT operation_ref::text,package_ref::text FROM kb_control.claim_import_preview_probe_v1()")
        assert cursor.fetchone() == (operation, package)
        cursor.execute("SELECT * FROM kb_control.claim_import_preview_probe_v1()")
        assert cursor.fetchone() is None
        cursor.execute("SELECT kb_control.finish_import_preview_probe_v1(%s,%s,true,%s::jsonb)",
                       (registered_space.space_ref, package, json.dumps({"actor": {"user_account_ref": "other"}})))
        assert cursor.fetchone() == (None,)
        cursor.execute("SELECT kb_control.finish_import_preview_probe_v1(%s,%s,NULL)",
                       (registered_space.space_ref, package))
        assert cursor.fetchone() == (None,)
        query = "SELECT kb_control.finish_import_preview_probe_v1(%s,%s,true)"
        cursor.execute(query, (registered_space.space_ref, package))
        observed = cursor.fetchone()[0]
        assert observed >= imported_at
        cursor.execute(query, (registered_space.space_ref, package))
        assert cursor.fetchone() == (observed,)
        cursor.execute("SELECT started_at,completed_at FROM kb_control.processing_stage "
                       "WHERE operation_ref=%s AND stage='preview_readability'", (operation,))
        assert cursor.fetchone() == (imported_at, observed)


def test_batch_revision_proof_rejects_gaps_and_external_changes(
    pg18: _Pg18Harness, registered_space: _RegisteredSpace,
) -> None:
    """批次修订证据必须连续，同一用户在批次外提交的另一份资料也不能代替批内证据。"""
    with pg18.connect() as connection, connection.transaction(force_rollback=True), connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        sibling, outsider = _uuid7(770), _uuid7(771)
        for revision, ref in enumerate((sibling, outsider), 2):
            cursor.execute(
                "INSERT INTO kb_control.operation(operation_ref,space_ref,command_type,request_digest,caller_uid,"
                "state,import_manifest_digest,completed_at,result_digest) VALUES(%s,%s,'import_package.accept.v1',"
                "%s,10020,'succeeded',%s,now(),%s)",
                (ref, registered_space.space_ref, _digest(ref), _digest("manifest"), _digest("result")),
            )
            cursor.execute(
                "INSERT INTO kb_control.access_change(schema_version,space_ref,access_revision,change_ref,"
                "change_type,object_kind,object_ref,details,operation_ref,changed_at,"
                "change_canonical_bytes,change_digest) "
                "VALUES(1,%s,%s,uuidv7(),'import_package_accepted','space',%s,'{}',%s,now(),%s,sha256(%s))",
                (registered_space.space_ref, revision, registered_space.space_ref, ref, ref.encode(), ref.encode()),
            )
        for current, members, expected in ((2, [sibling], True), (3, [sibling], False),
                                           (3, [sibling, outsider], True), (4, [sibling, outsider], False)):
            cursor.execute("SELECT kb_control.import_batch_owns_revisions_v1(%s,1,%s,%s::uuid[])",
                           (registered_space.space_ref, current, members))
            assert cursor.fetchone() == (expected,)


@pytest.mark.parametrize("reason", ("expired_claim", "closing", "closed"))
def test_cas_crashed_import_can_reclaim_after_claim_expiry_or_space_catalog_purge(
    pg18: _Pg18Harness,
    registered_space: _RegisteredSpace,
    reason: str,
) -> None:
    """原操作仍 running 时按不可再采用的真实 PG 事实恢复，关闭后不依赖已清除的包。"""
    with pg18.connect() as connection, connection.transaction(force_rollback=True), connection.cursor() as cursor:
        producer = _cas_producer(cursor, registered_space, sequence=500, kind="import")
        group = _register_cas(cursor, producer, "sha256:" + _digest("crashed-import").hex())
        cursor.execute("SELECT value FROM kb_control.read_abandoned_cas_publications_v1(NULL) value")
        assert group.to_object() not in [row[0] for row in cursor.fetchall()]
        with pytest.raises(pg18.driver.Error, match="cas_publication_producer_not_retired"), connection.transaction():
            _prepare_cas(cursor, group)
        if reason == "expired_claim":
            cursor.execute("SET LOCAL ROLE kb_catalog_owner")
            cursor.execute(
                "UPDATE kb_catalog.import_package SET processing_claim_expires_at=now()-interval '1 minute' "
                "WHERE space_ref=%s AND import_package_ref=%s",
                (group.space_ref, group.producer_ref),
            )
        else:
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            cursor.execute(
                "UPDATE kb_control.space_registry SET state=%s,closed_at=CASE WHEN %s='closed' THEN now() END "
                "WHERE space_ref=%s",
                (reason, reason, group.space_ref),
            )
            cursor.execute("SET LOCAL ROLE kb_catalog_owner")
            cursor.execute(
                "DELETE FROM kb_catalog.import_package WHERE space_ref=%s AND import_package_ref=%s",
                (group.space_ref, group.producer_ref),
            )
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute("SELECT value FROM kb_control.read_abandoned_cas_publications_v1(NULL) value")
        assert group.to_object() in [row[0] for row in cursor.fetchall()]
        _prepare_cas(cursor, group)
        cursor.execute(
            "SELECT count(*) FROM kb_control.cas_object_lifecycle WHERE space_ref=%s AND reclaim_token IS NOT NULL",
            (group.space_ref,),
        )
        assert cursor.fetchone() == (1,)
        cursor.execute("SELECT state FROM kb_control.operation WHERE operation_ref=%s", (group.operation_ref,))
        assert cursor.fetchone() == ("running",)


def test_evaluation_review_adapter_reaches_original_run_lookup_with_complete_access(
    pg18: _Pg18Harness,
    registered_space: _RegisteredSpace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实驱动绑定评阅和完整授权参数；不存在的原运行由 PG 拒绝，不能在参数编码阶段失败。"""
    import asyncio
    from contextlib import asynccontextmanager
    from datetime import timedelta

    from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1
    from knowledge_base.adapters.postgres.evaluation_runs import PostgresEvaluationRunRepositoryV1
    from knowledge_base.adapters.postgres.protocol import AsyncPostgresCursorPort
    from knowledge_base.evaluation.axis_result import EvaluationClaimCountsV1, EvaluationNumericCountsV1
    from knowledge_base.evaluation.review import EvaluationReviewTargetV1, EvaluationReviewV1

    now = datetime.now(UTC)
    organization = registered_space.organization_context_ref
    assert organization is not None
    actor = CurrentUserAccessSnapshotV1(
        "test_user",
        organization,
        (),
        (),
        ("chat",),
        "session_test",
        now,
        now + timedelta(minutes=1),
        identity_source="workbench",
    )
    digest = "sha256:" + "a" * 64
    review = EvaluationReviewV1(
        EvaluationReviewTargetV1(_uuid7(280), "generation_with_gold_evidence", digest, digest, digest, digest, 1, 1, 0),
        actor.user_account_ref,
        now,
        EvaluationClaimCountsV1(1, 1, 0, 1, 1),
        EvaluationNumericCountsV1(0, 0),
        "agent",
        "integration_agent",
        reviewer_identity_source="workbench",
    )

    @asynccontextmanager
    async def transaction(*, write: bool = False) -> AsyncIterator[AsyncPostgresCursorPort]:
        assert write is True
        with pg18.connect("control") as connection, connection.cursor() as cursor:

            class Cursor:
                async def execute(self, query: str, params: Sequence[object] | None = None) -> object:
                    # 使用原真实驱动和 control 登录，只适配本用例需要的异步调用形状。
                    return cursor.execute(query, params)

            # 故障注入替身：真实同步游标只适配 save_review 使用的 execute 异步形状。
            yield cast(AsyncPostgresCursorPort, Cursor())

    repository = PostgresEvaluationRunRepositoryV1()
    monkeypatch.setattr(repository, "_transaction", transaction)
    with pytest.raises(pg18.driver.errors.NoDataFound):
        asyncio.run(
            repository.save_review(
                run_ref=_uuid7(281),
                space_ref=registered_space.space_ref,
                request_ref=_uuid7(282),
                review=review,
                expected_revision=0,
                actor=actor,
            )
        )


            # 既有 registered_space finally 清除此空间 control op/outbox/journal/policy/CAS 槽和 registry。


@pytest.fixture
def building_pg_seed(
    pg18: _Pg18Harness, analysis_pg_seed: dict[str, Any], request: pytest.FixtureRequest,
) -> Iterator[dict[str, Any]]:
    """从完整资料经正式管理入口创建新构建，保留原已封存候选；仅模拟外部 Qdrant 准备。"""
    seed = analysis_pg_seed | {
        "build": _uuid7(9501), "freshness": _uuid7(9507), "manifest": _uuid7(9508),
        "worker": _uuid7(9510), "units": [_uuid7(9530), _uuid7(9531), _uuid7(9532)],
    }
    payload = {"build_scope": "space", "source_governance_review": [
        {"source_version_ref": seed["source_version"], "conflict_group_ref": None},
    ]}
    request_bytes = canonical_json_bytes_v1({
        "schema_version": 1, "operation_ref": seed["build"], "space_ref": seed["space"],
        "command_type": "knowledge_version.build.v1", "expected_access_revision": "1", "payload": payload,
    })
    profile = getattr(request, "param", None)
    if profile is not None:
        assert isinstance(profile, bytes) and len(profile) == 32
        with pg18.connect() as connection, connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            cursor.execute(
                "UPDATE kb_control.build_attempt SET vector_profile_digest=%s WHERE space_ref=%s::uuid "
                "AND attempt_ref=%s::uuid", (profile, seed["space"], analysis_pg_seed["attempt"]),
            )
    with pg18.connect("control") as connection, connection.cursor() as cursor:
        result = _apply_command(
            cursor, operation_ref=seed["build"], space_ref=seed["space"],
            command_type="knowledge_version.build.v1", request_digest=hashlib.sha256(request_bytes).digest(),
            expected_access_revision=1, payload=payload, build_request_canonical_bytes=request_bytes,
            vector_profile_digest=profile,
        )
        assert result[1] == "running"
    try:
        with pg18.connect() as connection, connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            cursor.execute(
                "SELECT attempt.attempt_ref::text,attempt.knowledge_version_ref::text,"
                "attempt.collection_ref,attempt.writer_credential_ref::text,attempt.started_at,"
                "attempt.credential_expires_at,version.source_snapshot_ref,version.build_input_digest "
                "FROM kb_control.build_attempt AS attempt JOIN kb_control.knowledge_version AS version "
                "USING(space_ref,knowledge_version_ref) WHERE attempt.created_operation_ref=%s::uuid",
                (seed["build"],),
            )
            attempt, version, collection, writer, started, expires, snapshot, digest = cursor.fetchone()
            seed.update(attempt=attempt, version=version, collection=collection, writer=writer)
            # 数据库合同测试模拟已成功的外部集合/凭据准备，不声称执行过 Qdrant。
            cursor.execute(
                "UPDATE kb_control.outbox SET state='succeeded',completed_at=clock_timestamp() "
                "WHERE operation_ref=%s::uuid AND task_type='kb-qdrant-control-once' "
                "AND payload->>'action_code'='writer_credential_issue' AND payload->'prepare_collection'='true'::jsonb",
                (seed["build"],),
            )
            assert cursor.rowcount == 1
        with pg18.connect("import_build") as connection, connection.cursor() as cursor:
            cursor.execute(
                "SELECT result_attempt_ref::text,result_worker_start_ref::text FROM kb_control.claim_build_attempt("
                "'claim_or_heartbeat',NULL,%s::uuid,%s::uuid,%s::uuid,1,NULL)",
                (seed["space"], seed["attempt"], seed["worker"]),
            )
            assert cursor.fetchone() == (seed["attempt"], seed["worker"])
        with pg18.connect("import_build") as connection, connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            cursor.execute(
                "SELECT material_ref::text,business_effective_at FROM kb_control.claim_build_attempt("
                "'read_build_input_page',%s::uuid,NULL,%s::uuid,%s::uuid,NULL,NULL)",
                (seed["build"], seed["attempt"], seed["worker"]),
            )
            rows = cursor.fetchall()
            assert {row[0] for row in rows} == set(seed["materials"])
            assert all(row[1] == datetime.fromisoformat(seed["business_at"]) for row in rows)
        claim = BuildAttemptClaimV1(
            identity=BuildAttemptIdentityV1(
                seed["space"], attempt, collection, writer, started, expires, seed["worker"], "running",
            ),
            knowledge_version_ref=version, created_operation_ref=seed["build"], heartbeat_boottime_ns=1,
        )
        seed["retrieval_projection"] = analysis_pg_seed["retrieval_projection"] | {
            "retrieval_manifest_ref": seed["manifest"], "knowledge_version_ref": version,
            "attempt_ref": attempt, "collection_ref": collection,
        }
        with pg18.connect() as connection, connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE kb_catalog_owner")
            for unit_ref, original in zip(seed["units"], analysis_pg_seed["persisted_units"], strict=True):
                draft = replace(
                    original.draft, evidence_unit_ref=unit_ref, knowledge_version_ref=version,
                    attempt_ref=attempt, worker_start_ref=seed["worker"],
                    source_snapshot_ref=snapshot, build_input_digest=bytes(digest),
                )
                persisted = replace(original, draft=draft, required_relations_digest=_required_relations_digest(draft))
                cursor.execute(
                    "INSERT INTO kb_catalog.evidence_unit(space_ref,evidence_unit_ref,material_ref,attempt_ref,"
                    "unit_kind,stable_locator_ref,unit_ordinal,parent_stable_locator_ref,start_token,"
                    "end_token_exclusive,start_byte,end_byte_exclusive,required_relations_digest,"
                    "knowledge_version_ref,unit_identity_digest,content_object_ref,content_digest,token_count,"
                    "point_write_digest,retrieval_input_digest) "
                    "SELECT space_ref,%s::uuid,material_ref,%s::uuid,unit_kind,stable_locator_ref,unit_ordinal,"
                    "parent_stable_locator_ref,start_token,end_token_exclusive,start_byte,end_byte_exclusive,"
                    "%s,%s::uuid,%s,content_object_ref,content_digest,token_count,"
                    "point_write_digest,retrieval_input_digest "
                    "FROM kb_catalog.evidence_unit WHERE space_ref=%s::uuid AND evidence_unit_ref=%s::uuid",
                    (unit_ref, attempt, bytes.fromhex(persisted.required_relations_digest[7:]), version,
                     bytes.fromhex(_unit_identity_digest(persisted, claim=claim)[7:]),
                     seed["space"], original.draft.evidence_unit_ref),
                )
                assert cursor.rowcount == 1
        yield seed
    finally:
        # 子夹具先删除新候选，基础夹具随后清理共享材料；已封存候选从未被重新打开。
        with pg18.connect() as connection, connection.transaction(), connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL DEFERRED")
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            cursor.execute(
                "SELECT knowledge_version_ref::text FROM kb_control.knowledge_version "
                "WHERE created_operation_ref=%s::uuid", (seed["build"],),
            )
            created_version = cursor.fetchone()[0]
            cursor.execute("RESET ROLE")
            cursor.execute("SET LOCAL ROLE kb_catalog_owner")
            for relation in ("file_evidence_member", "evidence_unit", "freshness_snapshot", "retrieval_manifest"):
                cursor.execute(
                    f"DELETE FROM kb_catalog.{relation} WHERE space_ref=%s::uuid "
                    "AND knowledge_version_ref=%s::uuid", (seed["space"], created_version),
                )
            cursor.execute("RESET ROLE")
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            cursor.execute(
                "DELETE FROM kb_control.build_attempt WHERE created_operation_ref=%s::uuid", (seed["build"],),
            )
            cursor.execute(
                "DELETE FROM kb_control.knowledge_version WHERE created_operation_ref=%s::uuid", (seed["build"],),
            )


@pytest.mark.parametrize("analysis_pg_seed", ["2099-01-01T00:00:00.000000Z"], indirect=True)
@pytest.mark.parametrize("building_pg_seed", [_digest("reuse-profile")], indirect=True)
def test_reuse_base_is_fixed_and_read_failures_do_not_hide_current_input_errors(
    pg18: _Pg18Harness, building_pg_seed: dict[str, Any], analysis_pg_seed: dict[str, Any],
) -> None:
    """经真实受理固定基准；配置变化和旧版本删除可重算，当前来源越界必须拒绝。"""
    seed, base = building_pg_seed, analysis_pg_seed
    profile = _digest("reuse-profile")
    with pg18.connect() as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute(
            "SELECT reuse_base FROM kb_control.build_attempt WHERE attempt_ref=%s::uuid", (seed["attempt"],),
        )
        assert cursor.fetchone()[0] == {
            "knowledge_version_ref": base["version"], "attempt_ref": base["attempt"],
            "collection_ref": base["collection"],
        }
        cursor.execute(
            "SELECT payload->>'reuse_collection_ref' FROM kb_control.outbox WHERE operation_ref=%s::uuid "
            "AND payload->>'action_code'='writer_credential_issue'", (seed["build"],),
        )
        assert cursor.fetchone()[0] == base["collection"]
    requests = []
    for ref, persisted in zip(seed["units"], base["persisted_units"], strict=True):
        unit = persisted.draft
        requests.append({
            "input_ref": ref, "material_ref": unit.material_ref, "stable_locator_ref": unit.stable_locator_ref,
            "unit_kind": unit.unit_kind, "unit_ordinal": unit.unit_ordinal,
            "content_digest": unit.content_digest.hex(), "retrieval_digest": unit.content_digest.hex(),
            "start_byte": unit.content_byte_range.start_byte, "end_byte": unit.content_byte_range.end_byte_exclusive,
            "start_token": unit.token_range.start_token, "end_token": unit.token_range.end_token_exclusive,
        })

    def read(inputs: object, selected_profile: bytes = profile) -> list[tuple[object, ...]]:
        with pg18.connect("import_build") as connection, connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            cursor.execute(
                "SELECT input_ref::text,reason,point_ref::text,point_digest "
                "FROM kb_control.read_build_reuse_v1(%s::uuid,%s::uuid,%s::uuid,%s::bytea,%s::jsonb)",
                (seed["build"], seed["attempt"], seed["worker"], selected_profile, json.dumps(inputs)),
            )
            return list(cursor.fetchall())

    rows = read(requests)
    assert [row[1] for row in rows] == ["reused"] * 3
    assert [row[2] for row in rows] == base["units"]
    assert all(isinstance(row[3], bytes) and len(row[3]) == 32 for row in rows)
    assert [row[1:] for row in read(requests, _digest("different-profile"))] == [
        ("profile_changed", None, None),
    ] * 3
    changed = deepcopy(requests)
    changed[1]["retrieval_digest"] = _digest("changed-input").hex()
    assert [row[1] for row in read(changed)] == ["reused", "material_changed", "reused"]
    with pg18.connect() as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute(
            "UPDATE kb_control.knowledge_version SET state='deleted',deleted_at=clock_timestamp() "
            "WHERE space_ref=%s::uuid AND knowledge_version_ref=%s::uuid", (base["space"], base["version"]),
        )
    assert [row[1:] for row in read(requests)] == [("base_unavailable", None, None)] * 3
    invalid = deepcopy(requests)
    invalid[0]["material_ref"] = _uuid7(9998)
    with pytest.raises(pg18.driver.Error, match="build_reuse_input_invalid"):
        read(invalid)
    with (pg18.connect("control") as connection, connection.cursor() as cursor,
          pytest.raises(pg18.driver.Error, match="permission denied")):
        cursor.execute(
            "SELECT * FROM kb_control.read_build_reuse_v1(%s,%s,%s,%s,%s::jsonb)",
            (seed["build"], seed["attempt"], seed["worker"], profile, json.dumps(requests)),
        )


@pytest.mark.parametrize("analysis_pg_seed", ["2099-01-01T00:00:00.000000Z"], indirect=True)
@pytest.mark.parametrize("building_pg_seed", [_digest("reuse-profile")], indirect=True)
def test_reuse_statistics_settle_with_evidence_and_do_not_repeat_after_retry(
    pg18: _Pg18Harness, building_pg_seed: dict[str, Any],
) -> None:
    """真实证据提交原子采用计数；无效统计和重复发布均不能留下额外累计。"""
    seed = building_pg_seed
    with pg18.connect() as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_catalog_owner")
        cursor.execute("SELECT set_config('kb_control.space_ref',%s,true)", (seed["space"],))
        cursor.execute(
            "SELECT record FROM kb_catalog.query_evidence_metadata_v1 WHERE space_ref=%s::uuid "
            "AND record_kind='evidence_unit' AND record->>'attempt_ref'=%s ORDER BY record_ref",
            (seed["space"], seed["attempt"]),
        )
        units = [dict(row[0]) for row in cursor.fetchall()]
        assert len(units) == 3
        for unit in units:
            for key in ("source_ref", "attempt_ref", "knowledge_version_ref", "created_at", "chunking_version"):
                unit.pop(key)
            if unit.get("parent_unit_ref") is None:
                unit.pop("parent_unit_ref", None)
        cursor.execute(
            "DELETE FROM kb_catalog.evidence_unit WHERE space_ref=%s::uuid AND attempt_ref=%s::uuid",
            (seed["space"], seed["attempt"]),
        )
    validated, raw = _prepare_evidence_batch(units)
    objects = normalize_cas_publication_objects_v1(
        CasPublicationObjectV1(
            str(unit["content_object_ref"]),
            unit["content_byte_range"]["end_byte_exclusive"] - unit["content_byte_range"]["start_byte"],
        )
        for unit in units
    )
    publication = {
        "publication_ref": seed["units"][0], "space_ref": seed["space"], "operation_ref": seed["build"],
        "producer_kind": "build", "producer_ref": seed["attempt"], "producer_claim_ref": seed["worker"],
        "collection_digest": cas_publication_collection_digest_v1(objects),
        "objects": [item.to_object() for item in objects],
    }
    summary = {"reused": 2, "recomputed": 1, "reasons": {"material_changed": 1}}
    commit = {
        "attempt_ref": seed["attempt"], "commit_kind": "build", "knowledge_version_ref": seed["version"],
        "phase": "append_evidence_batch", "space_ref": seed["space"], "worker_start_ref": seed["worker"],
        "cas_publication_ref": seed["units"][0], "batch_canonical_bytes_hex": raw.hex(),
        "batch_digest_hex": hashlib.sha256(raw).hexdigest(), "evidence_units": list(validated),
        "reuse_summary": summary,
    }
    # 不可变 CAS 账本不能用删除清理测试；完整真实事务回滚退出，不放宽生产触发器。
    with (pg18.connect("import_build") as connection, connection.transaction(force_rollback=True),
          connection.cursor() as cursor):
        cursor.execute("SELECT kb_control.register_cas_publication_v1(%s::jsonb)", (json.dumps(publication),))
        assert cursor.fetchone()[0]["object_count"] == len(objects)
        with pytest.raises(pg18.driver.Error, match="build_reuse_summary_invalid"), connection.transaction():
            invalid = commit | {"reuse_summary": {"reused": 3, "recomputed": 1, "reasons": {"material_changed": 1}}}
            cursor.execute(
                "SELECT * FROM kb_control.complete_build_attempt(%s::jsonb,true,NULL)", (json.dumps(invalid),),
            )
        cursor.execute(
            "SELECT reuse_summary FROM kb_control.complete_build_attempt(%s::jsonb,true,NULL)", (json.dumps(commit),),
        )
        assert cursor.fetchone() == (summary,)
        with (pytest.raises(pg18.driver.Error, match="cas_publication_adoption_identity_conflict"),
              connection.transaction()):
            cursor.execute(
                "SELECT * FROM kb_control.complete_build_attempt(%s::jsonb,true,NULL)", (json.dumps(commit),),
            )
    with pg18.connect() as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute(
            "SELECT reuse_summary FROM kb_control.build_attempt WHERE attempt_ref=%s::uuid", (seed["attempt"],),
        )
        assert cursor.fetchone() == ({"reused": 0, "recomputed": 0, "reasons": {}},)


@pytest.mark.parametrize(
    "analysis_pg_seed", ["2099-01-01T00:00:00.000000Z"], indirect=True,
)
def test_finalization_typed_pages_cross_material_boundary_and_repeated_plans(
    pg18: _Pg18Harness, building_pg_seed: dict[str, Any],
) -> None:
    """真实控制角色连续八轮读取三页，覆盖跨页材料；完整摘要顺序与分组顺序拥有相同全集。"""
    seed = building_pg_seed
    with pg18.connect() as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_catalog_owner")
        # 扩展已受理尝试的元数据以验证分页，不把这些未独立复算的记录作为发布成功证据。
        cursor.execute(
            "INSERT INTO kb_catalog.evidence_unit SELECT (jsonb_populate_record("
            "NULL::kb_catalog.evidence_unit,to_jsonb(unit)||jsonb_build_object("
            "'evidence_unit_ref','01940000-0000-7000-9000-'||lpad(number::text,12,'0'),"
            "'unit_ordinal',number,'stable_locator_ref','sha256:'||encode(sha256("
            "convert_to(number::text||'-coverage','UTF8')),'hex'),"
            "'unit_identity_digest','\\x'||encode(sha256(convert_to(number::text,'UTF8')),'hex')))).* "
            "FROM (SELECT * FROM kb_catalog.evidence_unit WHERE space_ref=%s::uuid "
            "AND attempt_ref=%s::uuid ORDER BY evidence_unit_ref LIMIT 1) unit "
            "CROSS JOIN generate_series(1000,1512) AS number",
            (seed["space"], seed["attempt"]),
        )
        assert cursor.rowcount == 513
    with pg18.connect() as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        # 本例只核验读取合同，模拟已进入收尾的状态；真实成功采用由相邻完整提交用例验证。
        cursor.execute("UPDATE kb_control.build_attempt SET state='revoking' WHERE attempt_ref=%s::uuid",
                       (seed["attempt"],))
        assert cursor.rowcount == 1
    with pg18.connect("control") as connection, connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        for _ in range(8):
            inventories: dict[str, list[dict[str, Any]]] = {}
            for kind in ("evidence", "coverage_evidence"):
                records: list[dict[str, Any]] = []
                after = after_material = None
                queries = 0
                while True:
                    cursor.execute(
                        "SELECT record FROM kb_control.read_build_finalization_v1("
                        "%s::uuid,%s::uuid,%s,%s::uuid,%s::uuid)",
                        (seed["build"], seed["attempt"], kind, after, after_material),
                    )
                    page = [row[0] for row in cursor.fetchall()]
                    queries += 1
                    assert len(page) <= 256
                    records.extend(page)
                    if len(page) < 256:
                        break
                    after = page[-1]["evidence_unit_ref"]
                    after_material = page[-1]["material_ref"] if kind == "coverage_evidence" else None
                assert queries == 3 and len(records) == 516
                inventories[kind] = records
            inventory, coverage = inventories["evidence"], inventories["coverage_evidence"]
            assert inventory == sorted(inventory, key=lambda row: row["evidence_unit_ref"])
            assert coverage == sorted(coverage, key=lambda row: (row["material_ref"], row["evidence_unit_ref"]))
            assert inventory == sorted(coverage, key=lambda row: row["evidence_unit_ref"])


def _build_success_commit_from_sql(pg18: _Pg18Harness, seed: dict[str, Any]) -> dict[str, Any]:
    """复用生产摘要算法消费实际 SQL 元数据；此用例只验证数据库合同，不声称实际 Qdrant 外呼。"""
    base = {"commit_kind": "build", "space_ref": seed["space"], "attempt_ref": seed["attempt"],
            "knowledge_version_ref": seed["version"], "worker_start_ref": seed["worker"]}
    segments = non_retrievable_segments_bytes_v1(())
    with pg18.connect("import_build") as connection, connection.cursor() as cursor:
        cursor.execute("SELECT state FROM kb_control.complete_build_attempt(%s::jsonb,true,NULL)",
            (json.dumps(base | {"phase": "request_success_revoke",
                               "non_retrievable_segments_canonical_bytes_hex": segments.hex()}),))
        assert cursor.fetchone() == ("revoking",)
    records: dict[str, list[dict[str, Any]]] = {}
    with pg18.connect("control") as connection, connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        for kind in ("context", "evidence", "source", "lineage"):
            cursor.execute("SELECT record FROM kb_control.read_build_finalization_v1("
                           "%s::uuid,%s::uuid,%s,NULL,NULL)", (seed["build"], seed["attempt"], kind))
            records[kind] = [row[0] for row in cursor.fetchall()]
    evidence = EvidenceInventoryAccumulatorV2(space_ref=seed["space"], knowledge_version_ref=seed["version"],
                                             attempt_ref=seed["attempt"])
    vectors = VectorInventoryAccumulatorV1(seed["collection"])
    for row in records["evidence"]:
        evidence.append(row)
        vectors.append(
            point_ref=row["evidence_unit_ref"], material_ref=row["material_ref"], source_ref=row["source_ref"],
            unit_identity_digest="sha256:" + row["unit_identity_digest_hex"],
            dense_input_digest="sha256:" + row["retrieval_input_digest_hex"],
            lexical_input_digest="sha256:" + row["retrieval_input_digest_hex"],
            required_relations_digest="sha256:" + row["required_relations_digest_hex"],
            point_write_digest="sha256:" + row["point_write_digest_hex"])
    count, projection, writes = vectors.result()
    evidence_count, evidence_digest = evidence.result()
    assert count == evidence_count == 3
    freshness = build_freshness_projection_v1(
        space_ref=seed["space"], knowledge_version_ref=seed["version"], access_revision=1,
        evaluated_at=records["context"][0]["observed_at"], sources=records["source"], lineages=records["lineage"],
        snapshot_ref=seed["freshness"],
    )
    finalization = {"expected_record_count": count, "expected_record_inventory_digest_hex": writes[7:],
        "postgres_evidence_inventory_digest_hex": evidence_digest[7:], "qdrant_record_count": count,
        "qdrant_record_inventory_digest_hex": writes[7:], "temporary_attempt_resources_zero": True,
        "writer_credential_negative_probe_verified": True}
    finalization_bytes = canonical_json_bytes_v1(finalization)
    manifest_document = seed["retrieval_projection"] | {
        "point_evidence_inventory_digest": projection, "qdrant_record_inventory_digest": writes,
        "index_finalization_record_digest": "sha256:" + hashlib.sha256(finalization_bytes).hexdigest(),
    }
    manifest_bytes = canonical_json_bytes_v1(manifest_document)
    manifest = {key: manifest_document[key] for key in (
        "retrieval_manifest_ref", "collection_ref", "point_count", "evidence_unit_count",
    )}
    manifest.update({key + "_hex": manifest_document[key][7:] for key in (
        "point_evidence_inventory_digest", "qdrant_record_inventory_digest", "collection_schema_digest",
        "index_finalization_record_digest",
    )})
    manifest.update(manifest_digest_hex=hashlib.sha256(manifest_bytes).hexdigest(),
        manifest_digest_input_canonical_bytes_hex=manifest_bytes.hex(),
        non_retrievable_segments_canonical_bytes_hex=segments.hex())
    return base | {"phase": "finalize_success", "retrieval_manifest": manifest, "freshness_snapshot": freshness,
                   "index_finalization_record": finalization | {
                       "index_finalization_record_canonical_bytes_hex": finalization_bytes.hex()}}


def _complete_sql_test_cleanup(pg18: _Pg18Harness, seed: dict[str, Any], commit: dict[str, Any]) -> None:
    """模拟已验证的外部清理回执，所有身份及库存取本用例真实行；不执行外部清理程序。"""
    manifest = commit["retrieval_manifest"]

    def follow_up(expected_tasks: list[str], build_required: bool) -> None:
        """共享调度提示只允许当前依赖满足的工作，不能把页面未完成列表当可执行集合。"""
        with pg18.connect("control") as connection, connection.cursor() as cursor:
            cursor.execute("SELECT task_types,build_required FROM kb_control.read_operation_followup_v1(%s)",
                           (seed["build"],))
            assert cursor.fetchone() == (expected_tasks, build_required)

    follow_up(["kb-qdrant-control-once"], False)
    observed = {"action_code": "writer_credential_revoke", "attempt_ref": seed["attempt"],
        "collection_ref": seed["collection"], "writer_credential_ref": seed["writer"], "target_ref": seed["writer"],
        "collection_schema_digest": "sha256:" + manifest["collection_schema_digest_hex"],
        "point_evidence_inventory_digest": "sha256:" + manifest["point_evidence_inventory_digest_hex"],
        "qdrant_record_inventory_digest": "sha256:" + manifest["qdrant_record_inventory_digest_hex"],
        "qdrant_record_count": "3", "requested_postcondition_matches": True,
        "writer_credential_negative_probe_verified": True}
    observed["observed_postcondition_digest"] = (
        "sha256:" + hashlib.sha256(canonical_json_bytes_v1(observed)).hexdigest())
    with pg18.connect() as connection, connection.transaction(), connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute(
            "UPDATE kb_control.outbox SET state='succeeded',completed_at=clock_timestamp(),payload=payload||%s::jsonb "
            "WHERE operation_ref=%s::uuid AND payload->>'action_code'='writer_credential_revoke'",
            (json.dumps({"writer_operation_ref": seed["build"], "server_verified_result": observed}), seed["build"]),
        )
        assert cursor.rowcount == 1
    # 本夹具只填充最终核验所需投影，没有真实撤权领取和外部结果摘要，不能据此提前唤醒删除。
    follow_up([], False)
    with pg18.connect() as connection, connection.transaction(), connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute("SELECT obligation_ref::text,outbox_ref::text,target_kind,target_ref "
                       "FROM kb_control.deletion_obligation WHERE space_ref=%s::uuid "
                       "AND trigger_object_kind='build_attempt' AND trigger_object_ref=%s",
                       (seed["space"], seed["attempt"]))
        obligations = cursor.fetchall()
        assert sorted(kind for _, _, kind, _ in obligations) == ["build_workspace", "writer_credential"]
        for obligation, outbox, kind, reference in obligations:
            result = {"obligation_ref": obligation, "target_kind": kind, "target_ref": reference, "target_absent": True}
            cursor.execute("UPDATE kb_control.outbox SET state='succeeded',completed_at=clock_timestamp(),"
                           "payload=payload||%s::jsonb WHERE outbox_ref=%s::uuid",
                           (json.dumps({"server_verified_result": result}), outbox))
            cursor.execute("UPDATE kb_control.deletion_obligation SET state='succeeded',completed_at=clock_timestamp(),"
                           "result_digest=%s WHERE obligation_ref=%s::uuid",
                           (hashlib.sha256(canonical_json_bytes_v1(result)).digest(), obligation))
    follow_up([], True)


@pytest.mark.parametrize(
    "analysis_pg_seed", ["2099-01-01T00:00:00.000000Z"], indirect=True,
)
def test_business_date_survives_build_capture_and_successful_sql_finalization(
    pg18: _Pg18Harness, building_pg_seed: dict[str, Any],
) -> None:
    """真实 SQL 21/22 受理、25 完成及 11 封存允许未来业务日期，原日期仍在封存目录中。"""
    seed = building_pg_seed
    commit = _build_success_commit_from_sql(pg18, seed)
    _complete_sql_test_cleanup(pg18, seed, commit)
    with pg18.connect("control") as connection, connection.cursor() as cursor:
        cursor.execute("SELECT state,retrieval_manifest_ref::text "
                       "FROM kb_control.complete_build_attempt(%s::jsonb,true,NULL)",
                       (json.dumps(commit),))
        assert cursor.fetchone() == ("succeeded", seed["manifest"])
        cursor.execute("SELECT task_types,build_required FROM kb_control.read_operation_followup_v1(%s)",
                       (seed["build"],))
        assert cursor.fetchone() == ([], False)
    with pg18.connect("query") as connection, connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        header = _analysis_header(cursor, seed)
        freshness = header["freshness"]
        assert datetime.fromisoformat(freshness["source_items"][0]["business_effective_at"]) == (
            datetime.fromisoformat(seed["business_at"]))
        assert header["version"]["knowledge_version_ref"] == seed["version"]


@pytest.mark.parametrize(
    "analysis_pg_seed", ["2099-01-01T00:00:00.000000Z"], indirect=True,
)
@pytest.mark.parametrize("right", ["not_started", "expired"])
def test_sql_build_read_keeps_rights_window_after_business_date_capture(
    pg18: _Pg18Harness, building_pg_seed: dict[str, Any], right: str,
) -> None:
    """已捕获的未来日期资料仍须经过真实权利窗口，后续失效不能靠旧构建身份读取。"""
    seed = building_pg_seed
    with pg18.connect() as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_catalog_owner")
        if right == "not_started":
            cursor.execute("UPDATE kb_catalog.source_version SET rights_basis_record=jsonb_set("
                           "rights_basis_record,'{valid_from}',to_jsonb(%s::text)) "
                           "WHERE space_ref=%s::uuid AND source_version_ref=%s::uuid",
                           (seed["business_at"], seed["space"], seed["source_version"]))
        else:
            # 权利窗口与其声明保持同一事实；用合法的已过期资料验证读取边界。
            expired_at = "2021-01-01T00:00:00.000000Z"
            cursor.execute("UPDATE kb_catalog.source_version SET rights_expires_at=%s::timestamptz,"
                           "rights_declaration_record=jsonb_set(rights_declaration_record,"
                           "'{rights_expires_at}',to_jsonb(%s::text)) "
                           "WHERE space_ref=%s::uuid AND source_version_ref=%s::uuid",
                           (expired_at, expired_at, seed["space"], seed["source_version"]))
    with (pytest.raises(pg18.driver.errors.RaiseException, match="build_selected_source_changed"),
          pg18.connect() as connection, connection.cursor() as cursor):
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute("SELECT kb_control.read_build_governance_v1(%s,clock_timestamp())", (seed["build"],))
    with (pytest.raises(pg18.driver.errors.RaiseException, match="build_input_material_time_disallowed"),
          pg18.connect("import_build") as connection, connection.cursor() as cursor):
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        cursor.execute("SELECT material_ref FROM kb_control.claim_build_attempt("
                       "'read_build_input_page',%s::uuid,NULL,%s::uuid,%s::uuid,NULL,NULL)",
                       (seed["build"], seed["attempt"], seed["worker"]))


def test_management_content_retention_requires_complete_version_receipts(
    pg18: _Pg18Harness, registered_space: _RegisteredSpace,
) -> None:
    """真实目录读取区分各类清退证据；合成回执不冒充物理删除或端到端清退。"""
    space, source, operation = registered_space.space_ref, _uuid7(100), _uuid7(9630)
    versions: tuple[str, ...] = ()
    prepared = False

    def page(view: str, *, organization: str | None = None) -> list[dict[str, Any]]:
        with pg18.connect("control") as connection, connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION READ ONLY")
            cursor.execute(
                "SELECT record FROM kb_control.read_management_page_v1(%s,%s,%s,%s,NULL,50,NULL)",
                (view, organization or registered_space.organization_context_ref, space, source),
            )
            result = [row[0] for row in cursor.fetchall()]
            assert all("_version_created_at" not in row for row in result)
            return result

    def receipt(kind: str, state: str) -> None:
        """设置只读投影的故障/完成样本；不调用或假称调用外部清退执行器。"""
        obligation_state = "running" if state == "result_unknown" else state
        with pg18.connect() as connection, connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            cursor.execute(
                "UPDATE kb_control.outbox SET state=%s,completed_at=CASE WHEN %s IN ('succeeded','failed') "
                "THEN clock_timestamp() END WHERE operation_ref=%s AND payload->>'target_kind'=%s",
                (state, state, operation, kind),
            )
            cursor.execute(
                "UPDATE kb_control.deletion_obligation SET state=%s,result_digest=CASE WHEN %s='succeeded' "
                "THEN %s END,completed_at=CASE WHEN %s='succeeded' THEN clock_timestamp() END "
                "WHERE created_operation_ref=%s AND target_kind=%s",
                (obligation_state, obligation_state, _digest("retention-receipt"), obligation_state, operation, kind),
            )

    try:
        with pg18.connect() as connection, connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL DEFERRED")
            versions = _insert_pending_use_chain(cursor, registered_space, ("supplements",))
            for index, version in enumerate(versions):
                basis, declaration = _uuid7(9610 + index), _uuid7(9620 + index)
                expires = "2100-01-01T00:00:00Z" if index == 0 else "2021-01-01T00:00:00Z"
                cursor.execute(
                    "UPDATE kb_catalog.source_version SET rights_basis_ref=%s,rights_declaration_ref=%s,"
                    "rights_expires_at=%s,rights_basis_record=%s::jsonb,rights_declaration_record=%s::jsonb "
                    "WHERE space_ref=%s AND source_version_ref=%s",
                    (basis, declaration, expires,
                     json.dumps({"basis_ref": basis, "valid_from": "2020-01-01T00:00:00Z", "valid_until": None}),
                     json.dumps({"basis_ref": basis, "declaration_ref": declaration, "space_ref": space,
                                 "source_ref": source, "source_version_ref": version, "rights_expires_at": expires}),
                     space, version),
                )
        prepared = True
        current = page("source")[0]
        assert (current["state"], current["rights_state"], current["content_retention_state"]) == (
            "readable", "expired", "retained",
        )
        assert (current["version_count"], current["size_bytes"]) == (2, 2)
        assert page("source", organization="another-organization") == []
        # 新版无对象仍不能证明清退；旧版的同摘要对象及有效权利保持原样。
        with pg18.connect() as connection, connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE kb_catalog_owner")
            cursor.execute("DELETE FROM kb_catalog.source_object WHERE space_ref=%s AND source_version_ref=%s",
                           (space, versions[1]))
        assert page("source")[0]["content_retention_state"] == "unknown"
        with pg18.connect() as connection, connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            cursor.execute(
                "INSERT INTO kb_control.operation(operation_ref,space_ref,command_type,request_digest,"
                "caller_uid,state) "
                "VALUES(%s,%s,'source.rights_expire.internal.v1',%s,10034,'running')",
                (operation, space, _digest("retention-projection")),
            )
            # 合法旧版仍持有同一 CAS；本版本只需其已登记的关系/WAL 清退义务。
            for index, kind in enumerate(("postgres_relation", "postgres_wal")):
                obligation, task = _uuid7(9640 + index), _uuid7(9650 + index)
                target = f"{kind}|source_version|{versions[1]}"
                cursor.execute(
                    "INSERT INTO kb_control.outbox(outbox_ref,space_ref,operation_ref,task_type,payload,state) "
                    "VALUES(%s,%s,%s,'kb-deletion-once',%s::jsonb,'pending')",
                    (task, space, operation, json.dumps({"obligation_ref": obligation, "target_kind": kind,
                                                       "target_ref": target, "space_ref": space})),
                )
                cursor.execute(
                    "INSERT INTO kb_control.deletion_obligation(obligation_ref,space_ref,trigger_object_kind,"
                    "trigger_object_ref,target_kind,target_ref,due_at,outbox_ref,state,created_operation_ref) "
                    "VALUES(%s,%s,'source_version',%s,%s,%s,clock_timestamp(),%s,'pending',%s)",
                    (obligation, space, versions[1], kind, target, task, operation),
                )
        assert page("source")[0]["content_retention_state"] == "pending_deletion"
        receipt("postgres_relation", "succeeded")
        assert page("source")[0]["content_retention_state"] == "pending_deletion"
        for state in ("result_unknown", "failed"):
            receipt("postgres_wal", state)
            assert page("source")[0]["content_retention_state"] == "unknown"
        receipt("postgres_wal", "succeeded")
        current = page("source")[0]
        assert (current["state"], current["rights_state"], current["content_retention_state"],
                current["version_count"], current["size_bytes"]) == ("readable", "expired", "deleted", 2, 1)
        rows = {row["source_version_ref"]: row for row in page("source_versions")}
        assert (rows[versions[0]]["rights_state"], rows[versions[0]]["content_retention_state"]) == (
            "confirmed", "retained",
        )
        assert (rows[versions[1]]["rights_state"], rows[versions[1]]["content_retention_state"]) == (
            "expired", "deleted",
        )
        with pg18.connect() as connection, connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE kb_catalog_owner")
            cursor.execute(
                "INSERT INTO kb_catalog.source_object(space_ref,source_object_ref,source_version_ref,relative_path,"
                "media_type,size_bytes,object_digest,content_object_ref,directory_acl_policy_ref,"
                "directory_acl_policy_version) SELECT space_ref,%s,%s,'document-1.pdf',media_type,size_bytes,"
                "object_digest,content_object_ref,directory_acl_policy_ref,directory_acl_policy_version "
                "FROM kb_catalog.source_object WHERE space_ref=%s AND source_version_ref=%s",
                (_uuid7(9401), versions[1], space, versions[0]),
            )
        assert page("source")[0]["content_retention_state"] == "unknown"
        with pg18.connect() as connection, connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE kb_catalog_owner")
            cursor.execute("DELETE FROM kb_catalog.source_object WHERE space_ref=%s AND source_version_ref=%s",
                           (space, versions[1]))
        for scope, reference in (("source_version", versions[1]), ("source_lineage", source), ("space", space)):
            with pg18.connect() as connection, connection.cursor() as cursor:
                cursor.execute("SET LOCAL ROLE kb_control_owner")
                cursor.execute(
                    "UPDATE kb_control.deletion_obligation SET trigger_object_kind=%s,trigger_object_ref=%s,"
                    "target_ref=target_kind||'|'||%s||'|'||%s,created_at='2000-01-01'::timestamptz "
                    "WHERE created_operation_ref=%s",
                    (scope, reference, scope, reference, operation),
                )
            assert page("source")[0]["content_retention_state"] == "unknown"
    finally:
        if prepared:
            _delete_pending_use_chain(pg18, registered_space, versions)


def test_expiry_scan_reuses_local_deletion_without_publication_queue(
    pg18: _Pg18Harness, analysis_pg_seed: dict[str, Any],
) -> None:
    """到期扫描复用原义务；最后清理结果确定后父操作终结，重放保持原身份。"""
    seed = analysis_pg_seed
    with pg18.connect() as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_catalog_owner")
        expired_at = "2021-01-01T00:00:00.000000Z"
        cursor.execute("UPDATE kb_catalog.source_version SET rights_expires_at=%s::timestamptz,"
                       "rights_declaration_record=jsonb_set(rights_declaration_record,"
                       "'{rights_expires_at}',to_jsonb(%s::text)) "
                       "WHERE space_ref=%s::uuid AND source_version_ref=%s::uuid",
                       (expired_at, expired_at, seed["space"], seed["source_version"]))
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        scan = "SELECT operation_ref::text FROM kb_control.claim_outbox_task_v1("
        scan += "'scan_due','source.rights_expire.internal.v1',10034)"
        cursor.execute(scan)
        (operation_ref,) = cursor.fetchone()
        cursor.execute("SELECT pending_access_revision FROM kb_control.space_registry WHERE space_ref=%s::uuid",
                       (seed["space"],))
        assert cursor.fetchone() == (None,)
        cursor.execute("SELECT obligation_ref::text FROM kb_control.deletion_obligation "
                       "WHERE created_operation_ref=%s::uuid AND target_kind='postgres_relation'",
                       (operation_ref,))
        original_obligations = cursor.fetchall()
        assert len(original_obligations) == 1
        cursor.execute("SELECT outbox_ref FROM kb_control.outbox WHERE operation_ref=%s::uuid "
                       "AND task_type='kb-access-change-publish-once'", (operation_ref,))
        assert cursor.fetchall() == []
        cursor.execute(scan)
        assert cursor.fetchall() == []
        cursor.execute("SELECT obligation_ref::text FROM kb_control.deletion_obligation "
                       "WHERE created_operation_ref=%s::uuid AND target_kind='postgres_relation'",
                       (operation_ref,))
        assert cursor.fetchall() == original_obligations
        cursor.execute("SELECT count(*) FROM kb_control.operation WHERE space_ref=%s::uuid "
                       "AND command_type='source.rights_expire.internal.v1'", (seed["space"],))
        assert cursor.fetchone() == (1,)
        # 隔离完成汇总：其余外部清理视为已完成，两个应用义务仍经正式领取和完成入口。
        # 合成回执仅验证控制事务，不证明真实 CAS 删除、关系重写或 WAL 退休。
        prior_digest = _digest("prior-expiry-cleanup")
        cursor.execute(
            "UPDATE kb_control.outbox task SET state='succeeded',external_result_digest=%s,"
            "completed_at=clock_timestamp() FROM kb_control.deletion_obligation obligation "
            "WHERE task.outbox_ref=obligation.outbox_ref AND obligation.created_operation_ref=%s "
            "AND obligation.target_kind NOT IN ('cache','grounded_answer')", (prior_digest, operation_ref),
        )
        cursor.execute(
            "UPDATE kb_control.deletion_obligation SET state='succeeded',result_digest=%s,"
            "completed_at=clock_timestamp() WHERE created_operation_ref=%s "
            "AND target_kind NOT IN ('cache','grounded_answer')", (prior_digest, operation_ref),
        )

    unknown_ref = ""
    for index in range(2):
        with pg18.connect("control") as connection, connection.cursor() as cursor:
            inspected = _claim_outbox(cursor, action_code="inspect_next", task_type="kb-deletion-once")
            assert inspected is not None and inspected["operation_ref"] == operation_ref
            task = _claim_outbox(cursor, action_code="claim_inspected", task_type="kb-deletion-once")
            assert task is not None and task["outbox_ref"] == inspected["outbox_ref"]
            if index == 0:
                unknown_ref = str(task["outbox_ref"])
                _complete_outbox(cursor, outbox_ref=unknown_ref, terminal_state="result_unknown",
                                 external_result_digest=None, verified_result={})
                assert _read_operation(cursor, operation_ref)[3] == "result_unknown"
            else:
                digest, result = _deletion_result(task)
                _complete_outbox(cursor, outbox_ref=str(task["outbox_ref"]), terminal_state="succeeded",
                                 external_result_digest=digest, verified_result=result)
            assert _read_operation(cursor, operation_ref)[3] != "succeeded"

    with pg18.connect("control") as connection, connection.cursor() as cursor:
        inspected = _claim_outbox(cursor, action_code="inspect_reconcile_due", task_type="kb-deletion-once")
        assert inspected is not None and inspected["outbox_ref"] == unknown_ref
        task = _claim_outbox(cursor, action_code="reconcile_next", task_type="kb-deletion-once")
        assert task is not None and task["outbox_ref"] == unknown_ref and task["attempt_count"] == 1
        digest, result = _deletion_result(task)
        completed = _complete_outbox(cursor, outbox_ref=unknown_ref, terminal_state="succeeded",
                                     external_result_digest=digest, verified_result=result)
        final = _read_operation(cursor, operation_ref)
        assert final[3:6] == ("succeeded", digest, None)
        assert final[7] is not None
        assert not OperationStatusDetailV1(final[8]).progress.needs_refresh
        assert _complete_outbox(cursor, outbox_ref=unknown_ref, terminal_state="succeeded",
                                external_result_digest=digest, verified_result=result) == completed
        assert _read_operation(cursor, operation_ref)[:9] == final[:9]
        cursor.execute(scan)
        assert cursor.fetchall() == []


@pytest.fixture
def document_query_pg_seed(
    pg18: _Pg18Harness,
    analysis_pg_seed: dict[str, Any],
) -> Iterator[dict[str, Any]]:
    """复用完整目录种子，只为查询 SQL 增加真实原名、别名与活动指针，退出前恢复原种子。"""
    seed = {**analysis_pg_seed, "filename": "Cafe\u0301_HPC_部署手册.pdf", "aliases": [_uuid7(9460), _uuid7(9461)]}
    with pg18.connect() as connection, connection.transaction(), connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_catalog_owner")
        cursor.execute(
            "SELECT manifest_canonical_bytes,manifest_digest FROM kb_catalog.import_package "
            "WHERE space_ref=%s::uuid AND import_package_ref=%s::uuid",
            (seed["space"], seed["package"]),
        )
        original_package_bytes, original_package_digest = cursor.fetchone()
        package = json.loads(original_package_bytes)
        package["objects"][0]["original_filename"] = seed["filename"]
        package["manifest_digest"] = _digest_without(package, "manifest_digest")
        cursor.execute(
            "UPDATE kb_catalog.import_package SET manifest_canonical_bytes=%s,manifest_digest=%s "
            "WHERE space_ref=%s::uuid AND import_package_ref=%s::uuid",
            (
                canonical_json_bytes_v1(package),
                bytes.fromhex(package["manifest_digest"][7:]),
                seed["space"],
                seed["package"],
            ),
        )
        cursor.execute(
            "UPDATE kb_catalog.source_object SET original_filename=%s "
            "WHERE space_ref=%s::uuid AND source_object_ref=%s::uuid RETURNING source_object_ref",
            (seed["filename"], seed["space"], seed["object"]),
        )
        assert str(cursor.fetchone()[0]) == seed["object"]
        for alias_ref, material_ref in zip(seed["aliases"], seed["materials"], strict=True):
            cursor.execute(
                "INSERT INTO kb_catalog.identifier_alias(space_ref,alias_ref,source_version_ref,material_ref,"
                "identifier_type,normalized_value,extraction_rule_ref) "
                "VALUES(%s::uuid,%s::uuid,%s::uuid,%s::uuid,'document_code','DOC-123456','integration-exact-scope')",
                (seed["space"], alias_ref, seed["source_version"], material_ref),
            )
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute(
            "UPDATE kb_control.knowledge_version SET state='active',state_revision=3,activated_at=clock_timestamp() "
            "WHERE space_ref=%s::uuid AND knowledge_version_ref=%s::uuid AND state='ready'",
            (seed["space"], seed["version"]),
        )
        assert cursor.rowcount == 1
        cursor.execute(
            "UPDATE kb_control.space_registry SET active_knowledge_version_ref=%s::uuid "
            "WHERE space_ref=%s::uuid AND active_knowledge_version_ref IS NULL",
            (seed["version"], seed["space"]),
        )
        assert cursor.rowcount == 1
    try:
        yield seed
    finally:
        with pg18.connect() as connection, connection.transaction(), connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            cursor.execute(
                "UPDATE kb_control.space_registry SET active_knowledge_version_ref=NULL "
                "WHERE space_ref=%s::uuid AND active_knowledge_version_ref=%s::uuid",
                (seed["space"], seed["version"]),
            )
            assert cursor.rowcount == 1
            cursor.execute(
                "UPDATE kb_control.knowledge_version SET state='ready',state_revision=2,activated_at=NULL "
                "WHERE space_ref=%s::uuid AND knowledge_version_ref=%s::uuid",
                (seed["space"], seed["version"]),
            )
            cursor.execute("SET LOCAL ROLE kb_catalog_owner")
            cursor.execute(
                "DELETE FROM kb_catalog.identifier_alias WHERE space_ref=%s::uuid AND alias_ref=ANY(%s::uuid[])",
                (seed["space"], seed["aliases"]),
            )
            assert cursor.rowcount == 2
            cursor.execute(
                "UPDATE kb_catalog.source_object SET original_filename=NULL "
                "WHERE space_ref=%s::uuid AND source_object_ref=%s::uuid",
                (seed["space"], seed["object"]),
            )
            cursor.execute(
                "UPDATE kb_catalog.import_package SET manifest_canonical_bytes=%s,manifest_digest=%s "
                "WHERE space_ref=%s::uuid AND import_package_ref=%s::uuid",
                (original_package_bytes, original_package_digest, seed["space"], seed["package"]),
            )


class _AsyncRealPgCursor:
    """只适配真实同步 psycopg 游标的 await 形状；SQL、绑定和行均由 PostgreSQL 执行产生。"""

    def __init__(self, cursor: Any) -> None:
        self._cursor = cursor

    async def execute(self, query: str, params: Sequence[object] | None = None) -> object:
        """将生产 SQL 和原绑定参数交给当前真实事务，不生成替代查询。"""
        return self._cursor.execute(query, params)

    async def fetchone(self) -> object:
        """原样返回 PostgreSQL 当前游标的下一行。"""
        return self._cursor.fetchone()


def _query_seed_scope(seed: Mapping[str, Any]) -> KnowledgeScopeV1:
    """按真实注册空间的组织映射构造既有查询范围。"""
    return KnowledgeScopeV1(
        KnowledgeAudienceKind.ORGANIZATION_PRIVATE,
        seed["scope"]["organization_context_ref"],
        use_context=seed["scope"]["use_context"],
    )


@pytest.mark.parametrize("purpose", ("finalization", "history", "commit_recovery"))
def test_reauthorization_keeps_old_t0_and_allows_new_authorized_bindings(
    pg18: _Pg18Harness, document_query_pg_seed: dict[str, Any], purpose: str,
) -> None:
    """真实查询角色和 ACL 算法区分旧 T0、未完成清理、当前拒权及重新授权后的新绑定。"""
    seed = document_query_pg_seed
    deny_operation = _uuid7(99120)
    grant_operation = _uuid7(99121)
    with pg18.connect() as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_catalog_owner")
        cursor.execute("SELECT manifest_canonical_bytes FROM kb_catalog.import_package "
                       "WHERE space_ref=%s::uuid AND import_package_ref=%s::uuid",
                       (seed["space"], seed["package"]))
        policy = json.loads(bytes(cursor.fetchone()[0]))["acl_policies"][0]
    old_policy_digest = policy["canonical_digest"]
    denied_policy = deepcopy(policy)
    denied_policy["policy_version"] = 2
    denied_policy["policy_kind"] = "restricted"
    denied_policy["allow"]["user_account_refs"] = [{"identity_source": "workbench", "ref": "user-one"}]
    denied_policy["deny"]["user_account_refs"] = [{"identity_source": "workbench", "ref": "user-one"}]
    denied_digest = bytes.fromhex(_digest_without(denied_policy, "canonical_digest")[7:])
    granted_policy = deepcopy(denied_policy)
    granted_policy["policy_version"] = 3
    granted_policy["deny"]["user_account_refs"] = []
    granted_digest = bytes.fromhex(_digest_without(granted_policy, "canonical_digest")[7:])
    with pg18.connect() as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute(
            "INSERT INTO kb_control.acl_policy "
            "(schema_version,space_ref,acl_policy_ref,policy_version,policy_kind,"
            "allow_user_account_refs,allow_department_refs,allow_position_refs,"
            "deny_user_account_refs,deny_department_refs,deny_position_refs,required_scope_refs,"
            "effective_at,expires_at,canonical_digest) "
            "SELECT schema_version,space_ref,acl_policy_ref,2,'restricted',"
            "%s::jsonb,allow_department_refs,allow_position_refs,"
            "%s::jsonb,deny_department_refs,deny_position_refs,required_scope_refs,"
            "effective_at,expires_at,%s FROM kb_control.acl_policy "
            "WHERE space_ref=%s::uuid AND acl_policy_ref=%s::uuid AND policy_version=1",
            (json.dumps(denied_policy["allow"]["user_account_refs"]),
             json.dumps(denied_policy["deny"]["user_account_refs"]), denied_digest, seed["space"], seed["policy"]),
        )
        assert cursor.rowcount == 1
        # 同种 restricted 策略只移除 deny，构成已证明的权限放宽；避免跨策略种类的保守清理分支。
        cursor.execute(
            "INSERT INTO kb_control.acl_policy "
            "(schema_version,space_ref,acl_policy_ref,policy_version,policy_kind,"
            "allow_user_account_refs,allow_department_refs,allow_position_refs,"
            "deny_user_account_refs,deny_department_refs,deny_position_refs,required_scope_refs,"
            "effective_at,expires_at,canonical_digest) "
            "SELECT schema_version,space_ref,acl_policy_ref,3,policy_kind,"
            "allow_user_account_refs,allow_department_refs,allow_position_refs,"
            "'[]'::jsonb,deny_department_refs,deny_position_refs,required_scope_refs,"
            "effective_at,expires_at,%s FROM kb_control.acl_policy "
            "WHERE space_ref=%s::uuid AND acl_policy_ref=%s::uuid AND policy_version=2",
            (granted_digest, seed["space"], seed["policy"]),
        )
        assert cursor.rowcount == 1
    with pg18.connect("query") as connection, connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        cursor.execute("SELECT kb_control.set_query_space_v1(%s::uuid)", (seed["space"],))
        cursor.execute("SELECT record_ref,record FROM kb_catalog.query_evidence_metadata_v1 "
                       "WHERE record_kind='evidence_unit' AND record_ref::uuid=ANY(%s::uuid[])",
                       (seed["units"],))
        units = dict(cursor.fetchall())

    class RealQueryCatalog:
        """仅适配连接外形；生产 adapter、只读 SQL 和当前 ACL 裁决均实际执行。"""

        @asynccontextmanager
        async def session(self, *, deadline_boottime_ns: int) -> AsyncIterator[QueryCatalogSessionPort]:
            with pg18.connect("query") as connection, connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                cursor.execute("SELECT session_user")
                assert cursor.fetchone() == ("kb_query_reader",)
                yield _QuerySession(_AsyncRealPgCursor(cursor), deadline_boottime_ns)

        async def require_unchanged(self, plan: KnowledgeQueryPlan) -> None:
            """原来源重授权不重建或重验新检索计划；误走该路径即失败。"""
            raise AssertionError("reauthorization must use its original bindings")

    def read(original_revision: int, *, material_index: int = 0, use_context: str | None = None) -> Any:
        """当前身份和期限每次刷新，原资料及访问修订保持本次待核绑定的原义。"""
        now = datetime.now(UTC)
        deadline_ns = time.clock_gettime_ns(time.CLOCK_BOOTTIME) + 30_000_000_000
        scope = _query_seed_scope(seed)
        if use_context is not None:
            scope = replace(scope, use_context=use_context)
        snapshot = CurrentUserAccessSnapshotV1(
            "user-one", seed["scope"]["organization_context_ref"], (), (), (), "session-one",
            now, now + timedelta(minutes=1), identity_source="workbench",
        )
        deadline = KnowledgeCallerDeadlineV1(now + timedelta(seconds=30), deadline_ns)
        material_ref = seed["materials"][material_index]
        unit_ref = seed["unit_groups"][material_index][0]
        unit = units[unit_ref]
        content_digest = "sha256:" + unit["content_digest_hex"]
        identity_digest = "sha256:" + unit["unit_identity_digest_hex"]
        span = ByteRangeV1(**unit["content_byte_range"])
        material = KnowledgeHistoricalMaterialBindingV1(
            seed["source"], seed["source_version"], material_ref,
            KnowledgeAclPolicyIdentityV1(seed["policy"],
                3 if original_revision == 3 and material_index == 0 else 1,
                "sha256:" + granted_digest.hex() if original_revision == 3 and material_index == 0
                else old_policy_digest),
        )
        request: (
            FinalizationReauthorizationRequestV1 | HistoryReauthorizationRequestV1
            | CommitRecoveryReauthorizationRequestV1
        )
        if purpose == "finalization":
            original = KnowledgeQueryRequest(_uuid7(99122), "conversation-one", "message-one", "本期说明",
                                             scope, snapshot, deadline)
            plan = KnowledgeQueryPlan(
                original.request_digest, original.query_text, scope, snapshot.canonical_digest,
                seed["space"], original_revision, KnowledgeQueryRoute.HYBRID, (), now,
                seed["version"], seed["freshness"], KnowledgeQueryBudgetsV1(), deadline_ns,
            )
            request = FinalizationReauthorizationRequestV1(scope, snapshot, deadline, KnowledgeFinalizationBasisV1(
                plan, (material_ref,), (KnowledgeContentBindingV1(material_ref, unit_ref, content_digest, span),), (),
            ))
        elif purpose == "history":
            request = HistoryReauthorizationRequestV1(scope, snapshot, deadline, seed["space"], seed["version"],
                original_revision, (
                    KnowledgeHistoricalEvidenceBindingV1(material, 1, "CIT-01", unit_ref, identity_digest),
                ))
        else:
            request = CommitRecoveryReauthorizationRequestV1(scope, snapshot, deadline, seed["space"], seed["version"],
                original_revision, now, KnowledgeCommitAuthorizationBindingsV1((material,), (
                    KnowledgeCommitContentBindingV1(material_ref, unit_ref, identity_digest, content_digest, span),
                ), ()))
        return asyncio.run(reauthorize_query_metadata_v1(request, catalog=RealQueryCatalog(),
                                                       deadline_boottime_ns=deadline_ns))

    assert read(1).status is KnowledgeReauthorizationStatus.ALLOWED
    assert read(1, use_context="synthetic_research").status is KnowledgeReauthorizationStatus.INTEGRITY_ERROR
    with pg18.connect("control") as connection, connection.cursor() as cursor:
        accepted = _apply_command(cursor, operation_ref=deny_operation, space_ref=seed["space"],
            command_type="material_access.assign.v1", request_digest=_digest("deny-original-material"),
            expected_access_revision=1, payload={"material_ref": seed["materials"][0],
                "acl_policy_ref": seed["policy"], "acl_policy_version": 2})
        assert accepted[3] is None
    old = read(1)
    assert old.status is KnowledgeReauthorizationStatus.PERMANENTLY_UNAVAILABLE
    assert old.revocation is not None and old.revocation.revocation_operation_ref == deny_operation
    assert read(2).status is KnowledgeReauthorizationStatus.UNAVAILABLE
    unrelated = (KnowledgeReauthorizationStatus.ALLOWED if purpose == "history"
                 else KnowledgeReauthorizationStatus.UNAVAILABLE)
    assert read(1, material_index=1).status is unrelated
    if purpose == "history":
        assert read(2, material_index=1).status is unrelated
        # 任一尚未清理的缓存无法绑定原变更时，同一答案也必须暂缓读取。
        with pg18.connect() as connection, connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            cursor.execute("UPDATE kb_control.deletion_obligation SET target_ref=%s "
                           "WHERE created_operation_ref=%s AND target_kind='cache'", (seed["space"], deny_operation))
        assert read(1, material_index=1).status is KnowledgeReauthorizationStatus.UNAVAILABLE
        with pg18.connect() as connection, connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            cursor.execute("UPDATE kb_control.deletion_obligation SET target_ref=trigger_object_ref "
                           "WHERE created_operation_ref=%s AND target_kind='cache'", (deny_operation,))

    # 此测试只模拟外部应用清理回执；不抹掉真实 T0 和删除义务，旧回答之后仍须永久阻断。
    with pg18.connect() as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute("SELECT obligation_ref::text,outbox_ref::text,target_kind,target_ref "
                       "FROM kb_control.deletion_obligation WHERE created_operation_ref=%s::uuid",
                       (deny_operation,))
        obligations = cursor.fetchall()
        assert {row[2] for row in obligations} == {"cache", "grounded_answer"}
        for obligation, outbox, kind, reference in obligations:
            result = {"obligation_ref": obligation, "target_kind": kind, "target_ref": reference, "target_absent": True}
            cursor.execute("UPDATE kb_control.outbox SET state='succeeded',completed_at=clock_timestamp(),"
                           "payload=payload||%s::jsonb WHERE outbox_ref=%s::uuid",
                           (json.dumps({"server_verified_result": result}), outbox))
            cursor.execute("UPDATE kb_control.deletion_obligation SET state='succeeded',completed_at=clock_timestamp(),"
                           "result_digest=%s WHERE obligation_ref=%s::uuid",
                           (hashlib.sha256(canonical_json_bytes_v1(result)).digest(), obligation))
    assert read(1).status is KnowledgeReauthorizationStatus.PERMANENTLY_UNAVAILABLE
    assert read(2).status is KnowledgeReauthorizationStatus.TEMPORARILY_DENIED
    assert read(1, material_index=1).status is KnowledgeReauthorizationStatus.ALLOWED
    with pg18.connect("control") as connection, connection.cursor() as cursor:
        granted = _apply_command(cursor, operation_ref=grant_operation, space_ref=seed["space"],
            command_type="material_access.assign.v1", request_digest=_digest("grant-current-material"),
            expected_access_revision=2, payload={"material_ref": seed["materials"][0],
                "acl_policy_ref": seed["policy"], "acl_policy_version": 3})
        assert granted[1] == "succeeded" and granted[3] is None
    assert read(1).status is KnowledgeReauthorizationStatus.PERMANENTLY_UNAVAILABLE
    assert read(3).status is KnowledgeReauthorizationStatus.ALLOWED
    assert read(4).status is KnowledgeReauthorizationStatus.INTEGRITY_ERROR
    with pg18.connect() as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute("UPDATE kb_control.access_change SET details=details||%s::jsonb "
                       "WHERE space_ref=%s::uuid AND operation_ref=%s::uuid RETURNING details-%s",
                       (json.dumps({"fixture_journal_drift": True}), seed["space"], deny_operation,
                        "fixture_journal_drift"))
        original_details = cursor.fetchone()[0]
    try:
        assert read(1).status is KnowledgeReauthorizationStatus.UNAVAILABLE
    finally:
        with pg18.connect() as connection, connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            cursor.execute("UPDATE kb_control.access_change SET details=%s::jsonb "
                           "WHERE space_ref=%s::uuid AND operation_ref=%s::uuid",
                           (json.dumps(original_details), seed["space"], deny_operation))
    assert read(1).status is KnowledgeReauthorizationStatus.PERMANENTLY_UNAVAILABLE
    with pg18.connect() as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute("DELETE FROM kb_control.access_change WHERE space_ref=%s::uuid AND operation_ref=%s::uuid",
                       (seed["space"], deny_operation))
        assert cursor.rowcount == 1
    assert read(1).status is KnowledgeReauthorizationStatus.UNAVAILABLE


def _document_candidates(
    pg18: _Pg18Harness,
    seed: Mapping[str, Any],
    *,
    name: str,
    source_refs: tuple[str, ...] = (),
    source_version_refs: tuple[str, ...] = (),
) -> tuple[DocumentSourceChoice, ...]:
    """以真实 query_reader 登录执行活动 adapter 的完整目录 SQL，不复制其查询文本。"""

    async def run() -> tuple[DocumentSourceChoice, ...]:
        with pg18.connect("query") as connection, connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            cursor.execute("SELECT session_user")
            assert cursor.fetchone() == ("kb_query_reader",)
            deadline = time.clock_gettime_ns(time.CLOCK_BOOTTIME) + 30_000_000_000
            session = _AnalysisSession(_AsyncRealPgCursor(cursor), deadline)
            return await session.document_candidates(
                scope=_query_seed_scope(seed),
                name=normalized_document_name(name),
                source_refs=source_refs,
                source_version_refs=source_version_refs,
            )

    return asyncio.run(run())


def test_history_directory_reads_retained_version_outside_current_publication(
    pg18: _Pg18Harness, document_query_pg_seed: dict[str, Any],
) -> None:
    """当前指针不再选择原版本时，历史目录仍精确定位原版本，且不能越过来源上限。"""
    seed = document_query_pg_seed
    next_version = _uuid7(9491)
    try:
        with pg18.connect() as connection, connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            cursor.execute("UPDATE kb_control.space_registry SET active_knowledge_version_ref=NULL "
                           "WHERE space_ref=%s::uuid",
                           (seed["space"],))
            cursor.execute("SET LOCAL ROLE kb_catalog_owner")
            # 新版本尚未确认使用条件；原版本的完整权利与材料记录仍保留。
            cursor.execute(
                "INSERT INTO kb_catalog.source_version (space_ref,source_version_ref,source_ref,import_package_ref,"
                "version_label,source_lineage_ref,source_version_digest) "
                "SELECT space_ref,%s::uuid,source_ref,import_package_ref,'new-version',source_lineage_ref,%s::bytea "
                "FROM kb_catalog.source_version original WHERE space_ref=%s::uuid AND source_version_ref=%s::uuid",
                (next_version, _digest("history-next-version"), seed["space"], seed["source_version"]),
            )
            cursor.execute("UPDATE kb_catalog.source SET current_source_version_ref=%s::uuid "
                           "WHERE space_ref=%s::uuid AND source_ref=%s::uuid",
                           (next_version, seed["space"], seed["source"]))
        current = _document_candidates(pg18, seed, name="", source_refs=(seed["source"],))
        assert all(choice.source_version_ref == next_version for choice in current)
        choices = _document_candidates(pg18, seed, name="", source_refs=(seed["source"],),
                                       source_version_refs=(seed["source_version"],))
        assert len(choices) == 1 and choices[0].readable and not choices[0].published
        assert (choices[0].source_ref, choices[0].source_version_ref) == (seed["source"], seed["source_version"])
        assert choices[0].canonical_document_refs == (seed["document"],)
        assert _document_candidates(pg18, seed, name="", source_refs=(_uuid7(9477),),
                                    source_version_refs=(seed["source_version"],)) == ()
    finally:
        with pg18.connect() as connection, connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE kb_catalog_owner")
            cursor.execute("UPDATE kb_catalog.source SET current_source_version_ref=%s::uuid "
                           "WHERE space_ref=%s::uuid AND source_ref=%s::uuid",
                           (seed["source_version"], seed["space"], seed["source"]))
            cursor.execute("DELETE FROM kb_catalog.source_version "
                           "WHERE space_ref=%s::uuid AND source_version_ref=%s::uuid",
                           (seed["space"], next_version))
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            cursor.execute("UPDATE kb_control.space_registry SET active_knowledge_version_ref=%s::uuid "
                           "WHERE space_ref=%s::uuid",
                           (seed["version"], seed["space"]))


@pytest.mark.parametrize("analysis_pg_seed", [None, "2099-01-01T00:00:00.000000Z"], indirect=True)
def test_document_directory_sql_matches_nfc_full_stem_and_prefix_as_query_reader(
    pg18: _Pg18Harness,
    document_query_pg_seed: dict[str, Any],
) -> None:
    """目录及材料策略 SQL 在同一只读快照真实运行并返回完整授权身份。"""
    seed = document_query_pg_seed
    for name in ("Café_HPC_部署手册.pdf", "Café_HPC_部署手册", "Café_HPC_"):
        choices = _document_candidates(pg18, seed, name=name)
        assert len(choices) == 1
        choice = choices[0]
        assert (choice.source_ref, choice.source_version_ref) == (seed["source"], seed["source_version"])
        assert choice.published and choice.readable
        assert choice.original_filename == seed["filename"]
        assert choice.original_filenames == (seed["filename"],)
        assert choice.canonical_document_refs == (seed["document"],)
        assert choice.version_label
        assert choice.business_timezone == "Asia/Shanghai"
        assert ((None if choice.business_effective_at is None else datetime.fromisoformat(choice.business_effective_at))
                == (None if seed["business_at"] is None else datetime.fromisoformat(seed["business_at"])))

    async def read_directory_and_policy_page() -> None:
        """用同一个真实 query-reader RR 事务执行目录与材料/ACL 绑定投影。"""
        with pg18.connect("query") as connection, connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            cursor.execute("SELECT session_user")
            assert cursor.fetchone() == ("kb_query_reader",)
            deadline = time.clock_gettime_ns(time.CLOCK_BOOTTIME) + 30_000_000_000
            session = _AnalysisSession(_AsyncRealPgCursor(cursor), deadline)
            scope = _query_seed_scope(seed)
            (choice,) = await session.document_candidates(
                scope=scope,
                name=normalized_document_name("Café_HPC_"),
                source_refs=(seed["source"],),
            )
            cursor.execute("SELECT pg_catalog.clock_timestamp()")
            (policy_read_started,) = cursor.fetchone()
            page = await session.document_policies(
                scope=scope,
                source_version_ref=choice.source_version_ref,
                canonical_document_refs=choice.canonical_document_refs,
            )
            assert page.observed_at >= policy_read_started
            assert page.material_refs == tuple(sorted(seed["materials"]))
            assert page.access_revision == 1
            assert page.knowledge_version_ref == seed["version"]
            assert page.records

    asyncio.run(read_directory_and_policy_page())


def test_document_directory_sql_preserves_explicit_source_scope(
    pg18: _Pg18Harness,
    document_query_pg_seed: dict[str, Any],
) -> None:
    """相同名称只有明确选中的来源可入候选，未知选件不能借名称回退到整个空间。"""
    seed = document_query_pg_seed
    selected = _document_candidates(pg18, seed, name="Café_HPC_", source_refs=(seed["source"],))
    assert tuple(item.source_ref for item in selected) == (seed["source"],)
    assert _document_candidates(pg18, seed, name="Café_HPC_", source_refs=(_uuid7(9477),)) == ()


@pytest.mark.parametrize("analysis_pg_seed", ["2099-01-01T00:00:00.000000Z"], indirect=True)
def test_selected_source_inventory_does_not_treat_business_date_as_access_expiry(
    pg18: _Pg18Harness, document_query_pg_seed: dict[str, Any],
) -> None:
    """产品选件使用的真实活动目录 SQL 不因资料描述未来业务而隐藏可读来源。"""
    async def read() -> None:
        seed = document_query_pg_seed
        with pg18.connect("query") as connection, connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            deadline = time.clock_gettime_ns(time.CLOCK_BOOTTIME) + 30_000_000_000
            session = _QuerySession(_AsyncRealPgCursor(cursor), deadline)
            scope = _query_seed_scope(seed)
            assert scope.organization_context_ref is not None
            inventory = await session.source_inventory(scope, (seed["source"],))
            assert inventory.active_preflight is not None
            assert len(inventory.selected_sources) == 1
            assert inventory.selected_sources[0].source_ref == seed["source"]
            snapshot = CurrentUserAccessSnapshotV1(
                "integration-query-reader", scope.organization_context_ref, (), (), (), "integration-query-session",
                inventory.observed_at, inventory.observed_at + timedelta(seconds=60), identity_source="workbench",
            )
            (visible,) = await session.visible_source_versions((seed["source_version"],), snapshot)
            assert visible.source_ref == seed["source"] and visible.source_version_ref == seed["source_version"]
            assert visible.rights_state == "confirmed" and visible.rights_valid
    asyncio.run(read())


def test_document_directory_sql_preserves_file_match_tiers_within_one_source(
    pg18: _Pg18Harness,
    document_query_pg_seed: dict[str, Any],
) -> None:
    """同来源的精确和前缀文件都进入有界候选，应用才能先核各文件 ACL 再选匹配层。"""
    seed = document_query_pg_seed
    additional_object, additional_parse, additional_document = (_uuid7(9510), _uuid7(9511), _uuid7(9512))
    additional_filename = seed["filename"] + "_附录.pdf"
    additional_canonical = canonical_json_bytes_v1({
        "source_object_ref": additional_object, "original_filename": additional_filename, "text": "附录测试内容",
    })
    additional_canonical_digest = hashlib.sha256(additional_canonical).hexdigest()
    prepared = False
    try:
        with pg18.connect() as connection, connection.transaction(), connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE kb_catalog_owner")
            cursor.execute(
                "SELECT manifest_canonical_bytes,manifest_digest,object_count,total_size_bytes "
                "FROM kb_catalog.import_package WHERE space_ref=%s::uuid AND import_package_ref=%s::uuid",
                (seed["space"], seed["package"]),
            )
            original_bytes, original_digest, original_count, original_size = cursor.fetchone()
            package = json.loads(original_bytes)
            additional = deepcopy(package["objects"][0])
            additional.update(
                source_object_ref=additional_object,
                relative_path="document-appendix.pdf",
                original_filename=additional_filename,
            )
            package["objects"].append(additional)
            package["manifest_digest"] = _digest_without(package, "manifest_digest")
            cursor.execute(
                "UPDATE kb_catalog.import_package SET manifest_canonical_bytes=%s,manifest_digest=%s,"
                "object_count=object_count+1,total_size_bytes=total_size_bytes+%s "
                "WHERE space_ref=%s::uuid AND import_package_ref=%s::uuid",
                (
                    canonical_json_bytes_v1(package), bytes.fromhex(package["manifest_digest"][7:]),
                    additional["size_bytes"], seed["space"], seed["package"],
                ),
            )
            # 目录测试只消费定位元数据。独立文件的合成规范内容、对象定位和摘要必须一致，不能复制原摘要。
            for table, key, original_ref, patch in (
                (
                    "source_object", "source_object_ref", seed["object"],
                    {"source_object_ref": additional_object, "relative_path": "document-appendix.pdf",
                     "original_filename": additional_filename},
                ),
                (
                    "document_parse_result", "document_parse_result_ref", _uuid7(104),
                    {"document_parse_result_ref": additional_parse, "source_object_ref": additional_object},
                ),
                (
                    "canonical_document", "canonical_document_ref", seed["document"],
                    {"canonical_document_ref": additional_document, "document_parse_result_ref": additional_parse,
                     "content_object_ref": "sha256:" + additional_canonical_digest,
                     "canonical_digest": "\\x" + additional_canonical_digest,
                     "size_bytes": len(additional_canonical)},
                ),
            ):
                cursor.execute(
                    f"INSERT INTO kb_catalog.{table} SELECT "
                    f"(jsonb_populate_record(NULL::kb_catalog.{table},to_jsonb(original)||%s::jsonb)).* "
                    f"FROM kb_catalog.{table} original WHERE space_ref=%s::uuid AND {key}=%s::uuid",
                    (json.dumps(patch), seed["space"], original_ref),
                )
                assert cursor.rowcount == 1
        prepared = True
        choices = _document_candidates(pg18, seed, name=seed["filename"], source_refs=(seed["source"],))
        assert len(choices) == 2
        assert {(choice.source_ref, choice.source_version_ref) for choice in choices} == {
            (seed["source"], seed["source_version"]),
        }
        assert tuple(choice.canonical_document_refs for choice in choices) == (
            (seed["document"],), (additional_document,),
        )
        assert tuple(choice.original_filenames for choice in choices) == (
            (seed["filename"],), (additional_filename,),
        )
        assert all(choice.published and choice.readable for choice in choices)
    finally:
        if prepared:
            with pg18.connect() as connection, connection.transaction(), connection.cursor() as cursor:
                cursor.execute("SET LOCAL ROLE kb_catalog_owner")
                for table, key, reference in (
                    ("canonical_document", "canonical_document_ref", additional_document),
                    ("document_parse_result", "document_parse_result_ref", additional_parse),
                    ("source_object", "source_object_ref", additional_object),
                ):
                    cursor.execute(
                        f"DELETE FROM kb_catalog.{table} WHERE space_ref=%s::uuid AND {key}=%s::uuid",
                        (seed["space"], reference),
                    )
                    assert cursor.rowcount == 1
                cursor.execute(
                    "UPDATE kb_catalog.import_package SET manifest_canonical_bytes=%s,manifest_digest=%s,"
                    "object_count=%s,total_size_bytes=%s WHERE space_ref=%s::uuid AND import_package_ref=%s::uuid",
                    (original_bytes, original_digest, original_count, original_size, seed["space"], seed["package"]),
                )
                assert cursor.rowcount == 1


@pytest.mark.parametrize("analysis_pg_seed", [None, "2099-01-01T00:00:00.000000Z"], indirect=True)
def test_exact_identifier_sql_filters_materials_with_original_adapter_binding(
    pg18: _Pg18Harness,
    document_query_pg_seed: dict[str, Any],
) -> None:
    """两条真实别名都可授权，材料闭集在正式 SQL 中收窄候选，空值保持原查询行为。"""
    seed = document_query_pg_seed

    async def read(materials: tuple[str, ...], sources: tuple[str, ...] = (), *,
                   user: str = "integration-query-reader", organization: str | None = None,
                   scopes: tuple[str, ...] = ()) -> tuple[str, ...]:
        with pg18.connect("query") as connection, connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            cursor.execute("SELECT session_user")
            assert cursor.fetchone() == ("kb_query_reader",)
            deadline = time.clock_gettime_ns(time.CLOCK_BOOTTIME) + 30_000_000_000
            session = _QuerySession(_AsyncRealPgCursor(cursor), deadline)
            scope = _query_seed_scope(seed)
            preflight = await session.preflight(scope)
            assert scope.organization_context_ref is not None
            snapshot = CurrentUserAccessSnapshotV1(
                identity_source="workbench",
                user_account_ref=user,
                organization_context_ref=organization or scope.organization_context_ref,
                department_refs=(),
                position_refs=(),
                effective_scope_refs=scopes,
                auth_session_ref="integration-query-session",
                created_at=preflight.observed_at,
                expires_at=preflight.observed_at + timedelta(seconds=60),
            )
            request = KnowledgeQueryRequest(
                _uuid7(9462),
                "integration-conversation",
                "integration-message",
                "编号 DOC-123456 的内容",
                scope,
                snapshot,
                KnowledgeCallerDeadlineV1(preflight.observed_at + timedelta(seconds=30), deadline),
                source_refs=sources,
                material_refs_filter=materials,
            )
            plan = KnowledgeQueryPlan(
                request.request_digest,
                request.query_text,
                scope,
                snapshot.canonical_digest,
                preflight.space_ref,
                preflight.access_revision,
                KnowledgeQueryRoute.EXACT_IDENTIFIER,
                ("DOC-123456",),
                preflight.observed_at,
                preflight.knowledge_version_ref,
                preflight.freshness_snapshot_ref,
                KnowledgeQueryBudgetsV1(),
                deadline,
                source_refs=sources,
                material_refs_filter=materials,
            )
            plan.verify_request(request)
            rows = tuple([row async for row in session.aliases(plan, "DOC-123456", snapshot)])
            aliases_by_material = dict(zip(seed["materials"], seed["aliases"], strict=True))
            actual_materials = []
            for row in rows:
                value = row.to_object()
                material_ref = value["material_ref"]
                assert isinstance(material_ref, str)
                assert row.record_kind == "identifier_alias"
                assert value["source_version_ref"] == seed["source_version"]
                assert value["identifier_type"] == "document_code" and value["normalized_value"] == "DOC-123456"
                assert row.record_ref == value["alias_ref"] == aliases_by_material[material_ref]
                actual_materials.append(material_ref)
            return tuple(actual_materials)

    assert asyncio.run(read(())) == tuple(seed["materials"])
    assert asyncio.run(read((seed["materials"][0],))) == (seed["materials"][0],)
    assert asyncio.run(read((seed["materials"][1],))) == (seed["materials"][1],)
    assert asyncio.run(read((_uuid7(9477),))) == ()
    assert asyncio.run(read((seed["materials"][1],), (_uuid7(9478),))) == ()
    assert asyncio.run(read((), user="other-org-member", organization="another-org")) == ()
    assert asyncio.run(read((), user="org-admin", scopes=("knowledge.organization.admin",))) == tuple(seed["materials"])
    assert asyncio.run(read((), user="other-org-admin", organization="another-org",
                            scopes=("knowledge.organization.admin",))) == ()
    assert asyncio.run(read((), user="platform-admin", organization="another-org",
                            scopes=("knowledge.platform.admin",))) == tuple(seed["materials"])


# 使用原正式签名与固定事务职责。
_ANALYSIS_HEADER_SQL = "SELECT kb_control.read_analysis_header_v1(%s::uuid,%s::jsonb,%s::uuid,%s::uuid[])"
_ANALYSIS_MATERIAL_SQL = (
    "SELECT next_key,record FROM kb_control.read_analysis_material_page_v1("
    "%s::uuid,%s::uuid,%s::uuid,%s::uuid[],%s::jsonb,1,NULL::uuid[])"
)
_ANALYSIS_GUARD_SQL = (
    "SELECT kb_control.guard_analysis_authority_v1(%s::uuid,%s::jsonb,%s::uuid,%s::uuid,%s::uuid,%s::bytea,"
    "%s::uuid,%s::bytea,%s::bigint,%s::timestamptz,%s::timestamptz,%s::uuid[],%s::uuid[],%s::uuid[],%s::uuid[])"
)


def _analysis_header(cursor: Any, seed: Mapping[str, Any]) -> dict[str, Any]:
    cursor.execute(_ANALYSIS_HEADER_SQL, (seed["space"], json.dumps(seed["scope"]), seed["version"], [seed["source"]]))
    result = cursor.fetchone()[0]
    assert isinstance(result, dict)
    return result


def _analysis_guard(
    cursor: Any,
    seed: Mapping[str, Any],
    header: Mapping[str, Any],
    *,
    material_refs: list[str] | None = None,
    license_expires_at: str | None = None,
) -> dict[str, Any]:
    cursor.execute(
        _ANALYSIS_GUARD_SQL,
        (
            seed["space"],
            json.dumps(seed["scope"]),
            seed["version"],
            header["attempt_ref"],
            seed["manifest"],
            bytes.fromhex(header["manifest_digest"][7:]),
            seed["freshness"],
            bytes.fromhex(header["freshness_digest"][7:]),
            header["access_revision"],
            header["observed_at"],
            license_expires_at or seed["expires"],
            [seed["source"]],
            [seed["source_version"]],
            seed["materials"] if material_refs is None else material_refs,
            [seed["materials"][0]],
        ),
    )
    result = cursor.fetchone()[0]
    assert isinstance(result, dict)
    return result


@pytest.mark.parametrize("analysis_pg_seed", [None, "2099-01-01T00:00:00.000000Z"], indirect=True)
def test_analysis_queries_use_real_query_role_and_exact_keyset(
    pg18: _Pg18Harness,
    analysis_pg_seed: dict[str, Any],
) -> None:
    """实际 query 登录在同一 RR 快照取得完整材料与来源、文档及授权事实，limit=1 不丢件、不重复。"""
    seed = analysis_pg_seed
    with pg18.connect("query") as connection, connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        header = _analysis_header(cursor, seed)
        assert header["attempt_ref"] == seed["attempt"]
        assert header["version"]["state"] == "ready"
        assert header["access_revision"] == 1
        assert header["manifest"] == seed["retrieval_projection"]
        assert bytes.fromhex(header["manifest_digest"][7:]) == seed["manifest_digest"]
        assert header["freshness_digest"][7:] == seed["freshness_projection"]["snapshot_digest_hex"]
        assert header["selected_source_versions"] == seed["freshness_projection"]["source_items"]
        assert header["original_governance_sources"][0]["current_source_version_ref"] == seed["source_version"]
        after = None
        seen: list[str] = []
        for expected in seed["materials"]:
            cursor.execute(
                _ANALYSIS_MATERIAL_SQL,
                (
                    seed["space"],
                    seed["version"],
                    seed["freshness"],
                    [seed["source_version"]],
                    None if after is None else json.dumps(after),
                ),
            )
            rows = cursor.fetchall()
            assert len(rows) == 1
            after, row = rows[0]
            assert row["material"]["material_ref"] == expected
            assert after["material_ref"] == expected
            assert after["node_ordinal"] == len(seen) + 1
            assert all(
                row[key] is not None
                for key in ("document", "source", "version", "binding", "policy", "rights", "declaration")
            )
            assert row["version"]["source_version_ref"] == seed["source_version"]
            assert (
                row["material"]["metadata"]["business_timezone"]
                == row["version"]["business_timezone"]
                == "Asia/Shanghai"
            )
            assert row["rights"]["import_package_ref"] == seed["package"]
            assert row["rights"]["basis_ref"] == row["declaration"]["basis_ref"] == seed["basis"]
            assert row["binding"]["material_ref"] == expected
            assert row["binding"]["acl_policy_ref"] == row["policy"]["acl_policy_ref"] == seed["policy"]
            seen.append(expected)
        cursor.execute(
            _ANALYSIS_MATERIAL_SQL,
            (
                seed["space"],
                seed["version"],
                seed["freshness"],
                [seed["source_version"]],
                json.dumps(after),
            ),
        )
        assert cursor.fetchall() == []
        assert seen == seed["materials"]
    with pg18.connect("query") as connection, connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED, READ WRITE")
        guarded = _analysis_guard(cursor, seed, header)
        assert guarded["status"] == "guarded"
        assert guarded["access_revision"] == 1
        assert guarded["policy_changes"] == []
        assert len(guarded["report_policies"]) == 1
        assert guarded["report_policies"][0]["material_ref"] == seed["materials"][0]
        assert guarded["report_policies"][0]["policy"]["acl_policy_ref"] == seed["policy"]


def test_analysis_queries_reject_unbound_catalog_and_guard_incomplete_materials(
    pg18: _Pg18Harness,
    analysis_pg_seed: dict[str, Any],
) -> None:
    """来源/原尝试/全集不可用另一引用代替；许可到期保持撤销语义。"""
    seed = analysis_pg_seed
    with pg18.connect("query") as connection, connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        header = _analysis_header(cursor, seed)
        with (
            pytest.raises(pg18.driver.errors.RaiseException, match="analysis_header_forbidden"),
            connection.transaction(),
        ):
            _analysis_header(
                cursor, {**seed, "scope": {**seed["scope"], "organization_context_ref": "another-organization"}}
            )
        with (
            pytest.raises(pg18.driver.errors.RaiseException, match="analysis_material_source_unbound"),
            connection.transaction(),
        ):
            cursor.execute(
                _ANALYSIS_MATERIAL_SQL, (seed["space"], seed["version"], seed["freshness"], [_uuid7(9490)], None)
            )
    with pg18.connect("query") as connection, connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED, READ WRITE")
        with (
            pytest.raises(pg18.driver.errors.RaiseException, match="analysis_guard_identity_invalid"),
            connection.transaction(),
        ):
            _analysis_guard(cursor, seed, header, material_refs=seed["materials"][:1])
        with (
            pytest.raises(pg18.driver.errors.RaiseException, match="analysis_guard_frozen_version_changed"),
            connection.transaction(),
        ):
            _analysis_guard(cursor, seed, {**header, "manifest_digest": "sha256:" + _digest("wrong-manifest").hex()})
        cursor.execute("SELECT clock_timestamp() - interval '1 microsecond'")
        expired = cursor.fetchone()[0].astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        revoked = _analysis_guard(cursor, seed, header, license_expires_at=expired)
        assert revoked["status"] == "revoked" and revoked["reason"] == "accepted_license_expired"


@pytest.mark.parametrize("read_name", ("header", "material", "guard"))
def test_analysis_function_transaction_profile_is_enforced_by_real_query_login(
    pg18: _Pg18Harness,
    analysis_pg_seed: dict[str, Any],
    read_name: str,
) -> None:
    """读取不能使用写事务，采用 guard 不能使用固定只读快照。"""
    seed = analysis_pg_seed
    with pg18.connect("query") as connection, connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        header = _analysis_header(cursor, seed)
    with pg18.connect("query") as connection, connection.cursor() as cursor:
        if read_name == "guard":
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        else:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED, READ WRITE")
        message = (
            f"analysis_{read_name}_forbidden"
            if read_name in {"header", "guard"}
            else f"analysis_{read_name}_page_forbidden"
        )
        with pytest.raises(pg18.driver.errors.RaiseException, match=message):
            if read_name == "header":
                _analysis_header(cursor, seed)
            elif read_name == "material":
                cursor.execute(
                    _ANALYSIS_MATERIAL_SQL,
                    (seed["space"], seed["version"], seed["freshness"], [seed["source_version"]], None),
                )
            else:
                _analysis_guard(cursor, seed, header)
        # 外层 context 在 exception 已被 pytest 接受后仍会尝试 commit，显式 rollback 清除 aborted 状态。
        connection.rollback()


def test_analysis_guard_preserves_recycle_revocation_after_source_restore(
    pg18: _Pg18Harness,
    analysis_pg_seed: dict[str, Any],
) -> None:
    """当前资料恢复可读，受理在 revision 1 的旧任务仍由真实历史回收永久阻断。"""
    seed = analysis_pg_seed
    recycle_ref = _uuid7(9440)
    with pg18.connect("query") as connection, connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        header = _analysis_header(cursor, seed)
    for operation_ref, command, revision in (
        (recycle_ref, "source.recycle.v1", 1),
        (_uuid7(9441), "source.restore.v1", 2),
    ):
        if command == "source.restore.v1":
            with pg18.connect("control") as connection, connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION READ ONLY")
                cursor.execute(
                    "SELECT record->>'restore_reason' FROM kb_control.read_management_page_v1("
                    "'recycle',%s,%s,NULL,NULL,50,NULL) WHERE record_ref=%s",
                    (seed["scope"]["organization_context_ref"], seed["space"], seed["source"]),
                )
                assert cursor.fetchall() == [("available",)]
        with pg18.connect("control") as connection, connection.transaction(), connection.cursor() as cursor:
            accepted = _apply_command(
                cursor,
                operation_ref=operation_ref,
                space_ref=seed["space"],
                command_type=command,
                request_digest=_digest(command),
                expected_access_revision=revision,
                payload={"source_ref": seed["source"]},
            )
            assert accepted[1] == "succeeded"
    with pg18.connect("query") as connection, connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED, READ WRITE")
        revoked = _analysis_guard(cursor, seed, header)
        assert revoked["status"] == "revoked"
        assert revoked["revocation"]["reason"] == "source_recycled"
        assert revoked["revocation"]["operation_ref"] == recycle_ref
        assert revoked["revocation"]["access_revision"] == 2
    with pg18.connect() as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        assert connection.execute(
            "SELECT access_revision,pending_access_revision FROM kb_control.space_registry WHERE space_ref=%s::uuid",
            (seed["space"],),
        ).fetchone() == (3, None)
        assert connection.execute(
            "SELECT count(*) FROM kb_control.deletion_obligation WHERE "
            "space_ref=%s::uuid AND created_operation_ref=%s::uuid",
            (seed["space"], recycle_ref),
        ).fetchone() == (0,)
        cursor.execute("RESET ROLE")
        cursor.execute("SET LOCAL ROLE kb_catalog_owner")
        assert connection.execute(
            "SELECT access_state FROM kb_catalog.source WHERE space_ref=%s::uuid AND source_ref=%s::uuid",
            (seed["space"], seed["source"]),
        ).fetchone() == ("readable",)
    # 原权限没有被撤销的新受理可以继续；不把 restored 等同于原任务复活。
    with pg18.connect("query") as connection, connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        fresh_header = _analysis_header(cursor, seed)
        assert fresh_header["access_revision"] == 3
    with pg18.connect("query") as connection, connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED, READ WRITE")
        assert _analysis_guard(cursor, seed, fresh_header)["status"] == "guarded"


def test_recycled_source_restore_read_matches_command_guards(
    pg18: _Pg18Harness,
    analysis_pg_seed: dict[str, Any],
) -> None:
    """只读回收目录与真实恢复命令核对同一权利窗口、空间发布状态和当前 ACL。"""
    seed = analysis_pg_seed
    recycle_ref = _uuid7(9442)
    with pg18.connect("control") as connection, connection.cursor() as cursor:
        assert _apply_command(
            cursor, operation_ref=recycle_ref, space_ref=seed["space"], command_type="source.recycle.v1",
            request_digest=_digest("restore-eligibility-recycle"), expected_access_revision=1,
            payload={"source_ref": seed["source"]},
        )[1] == "succeeded"

    def assert_restore(reason: str, authority: Mapping[str, object] | None = None) -> None:
        with pg18.connect("control") as connection, connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION READ ONLY")
            cursor.execute(
                "SELECT record->>'restore_reason' FROM kb_control.read_management_page_v1("
                "'recycle',%s,%s,NULL,NULL,50,NULL,%s::jsonb) WHERE record_ref=%s",
                (seed["scope"]["organization_context_ref"], seed["space"],
                 None if authority is None else json.dumps(authority), seed["source"]),
            )
            assert cursor.fetchall() == [(reason,)]
        with (
            nullcontext() if reason == "available" else pytest.raises(pg18.driver.errors.RaiseException, match=reason),
            pg18.connect("control") as connection,
            connection.transaction(force_rollback=True),
            connection.cursor() as cursor,
        ):
            assert _apply_command(
                cursor, operation_ref=_uuid7(9443), space_ref=seed["space"], command_type="source.restore.v1",
                request_digest=_digest("restore-eligibility"), expected_access_revision=2,
                payload={"source_ref": seed["source"]}, authority=authority,
            )[1] == "succeeded"

    with pg18.connect() as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_catalog_owner")
        cursor.execute(
            "UPDATE kb_catalog.source_version SET rights_basis_record=jsonb_set("
            "rights_basis_record,'{valid_from}',to_jsonb((clock_timestamp()+interval '1 day')::text)) "
            "WHERE space_ref=%s AND source_version_ref=%s", (seed["space"], seed["source_version"]),
        )
        # 以已存时间作同一观察值：生效起点包含等号，回收期限不包含等号。
        cursor.execute(
            "SELECT kb_catalog.source_restore_reason_v1(source.space_ref,source.source_ref,version.source_version_ref,"
            "(version.rights_basis_record->>'valid_from')::timestamptz),"
            "kb_catalog.source_restore_reason_v1(source.space_ref,source.source_ref,version.source_version_ref,"
            "source.purge_after) FROM kb_catalog.source source JOIN kb_catalog.source_version version "
            "ON (version.space_ref,version.source_version_ref)=(source.space_ref,source.current_source_version_ref) "
            "WHERE source.space_ref=%s AND source.source_ref=%s", (seed["space"], seed["source"]),
        )
        assert cursor.fetchone() == (None, "source_restore_window_expired")
    assert_restore("source_restore_rights_not_effective")
    with pg18.connect() as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_catalog_owner")
        cursor.execute(
            "UPDATE kb_catalog.source_version SET rights_basis_record=jsonb_set("
            "rights_basis_record,'{valid_from}',to_jsonb('2020-01-01T00:00:00.000000Z'::text)),"
            "rights_expires_at='2021-01-01'::timestamptz,rights_declaration_record=jsonb_set("
            "rights_declaration_record,'{rights_expires_at}',to_jsonb('2021-01-01T00:00:00.000000Z'::text)) "
            "WHERE space_ref=%s AND source_version_ref=%s", (seed["space"], seed["source_version"]),
        )
        cursor.execute(
            "SELECT kb_catalog.source_restore_reason_v1(space_ref,source_ref,source_version_ref,rights_expires_at) "
            "FROM kb_catalog.source_version WHERE space_ref=%s AND source_version_ref=%s",
            (seed["space"], seed["source_version"]),
        )
        assert cursor.fetchone() == ("source_restore_rights_expired",)
    assert_restore("source_restore_rights_expired")
    with pg18.connect() as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_catalog_owner")
        cursor.execute(
            "UPDATE kb_catalog.source_version SET rights_basis_ref=NULL,rights_declaration_ref=NULL,"
            "rights_expires_at=NULL,rights_basis_record=NULL,rights_declaration_record=NULL "
            "WHERE space_ref=%s AND source_version_ref=%s", (seed["space"], seed["source_version"]),
        )
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute(
            "UPDATE kb_control.space_registry SET pending_access_revision=access_revision+1,"
            "pending_access_operation_ref=%s,pending_access_change_digest=%s WHERE space_ref=%s",
            (recycle_ref, _digest("restore-pending-access"), seed["space"]),
        )
    assert_restore("space_access_revision_conflict")
    with pg18.connect() as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute(
            "UPDATE kb_control.space_registry SET pending_access_revision=NULL,"
            "pending_access_operation_ref=NULL,pending_access_change_digest=NULL WHERE space_ref=%s", (seed["space"],),
        )
        cursor.execute(
            "UPDATE kb_control.acl_policy SET expires_at='2021-01-01'::timestamptz "
            "WHERE space_ref=%s AND acl_policy_ref=%s", (seed["space"], seed["policy"]),
        )
    assert_restore("source_restore_acl_unavailable")
    with pg18.connect() as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute(
            "UPDATE kb_control.acl_policy SET expires_at=%s::timestamptz WHERE space_ref=%s AND acl_policy_ref=%s",
            (seed["expires"], seed["space"], seed["policy"]),
        )
    assert_restore("available")

    # 公共空间的组织管理员可以读目录，但恢复须由平台管理员提交。
    with pg18.connect() as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute(
            "UPDATE kb_control.space_registry SET audience_kind='platform_public',organization_context_ref=NULL "
            "WHERE space_ref=%s", (seed["space"],),
        )
    for role, reason in ((ManagementRoleV1.ORGANIZATION_ADMIN, "management_access_denied"),
                         (ManagementRoleV1.PLATFORM_ADMIN, "available")):
        assert_restore(reason, {"role": role.value, "actor": {
            "identity_source": "workbench", "user_account_ref": "restore-administrator",
            "organization_context_ref": seed["scope"]["organization_context_ref"],
            "department_refs": [], "position_refs": [],
            "effective_scope_refs": sorted(management_scope_refs_v1(role)),
        }})


def test_version_delete_blocks_analysis_before_physical_aggregation(
    pg18: _Pg18Harness,
    analysis_pg_seed: dict[str, Any],
) -> None:
    """删除受理立即阻断新读取和原授权采用，无需等待物理对象清理完成。"""
    seed = analysis_pg_seed
    delete_ref = _uuid7(9451)
    with pg18.connect("query") as connection, connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        header = _analysis_header(cursor, seed)
    with pg18.connect("control") as connection, connection.transaction(), connection.cursor() as cursor:
        accepted = _apply_command(
            cursor,
            operation_ref=delete_ref,
            space_ref=seed["space"],
            command_type="knowledge_version.delete.v1",
            request_digest=_digest("analysis-version-delete"),
            expected_access_revision=1,
            payload={"knowledge_version_ref": seed["version"], "expected_version_revision": "2"},
        )
        assert accepted[1] == "running"
    with pg18.connect("query") as connection, connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        with pytest.raises(pg18.driver.errors.RaiseException, match="analysis_version_retired"):
            _analysis_header(cursor, seed)
        connection.rollback()
    with pg18.connect("query") as connection, connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED, READ WRITE")
        revoked = _analysis_guard(cursor, seed, header)
        assert revoked["status"] == "revoked"
        assert revoked["revocation"]["reason"] == "knowledge_version_deleted"
        assert revoked["revocation"]["operation_ref"] == delete_ref


def test_analysis_guard_share_lock_blocks_real_recycle_until_release(
    pg18: _Pg18Harness,
    analysis_pg_seed: dict[str, Any],
) -> None:
    """原 PG 共享锁与真实管理行锁互斥；超时前未受理，释放后同一操作准确提交。"""
    seed = analysis_pg_seed
    recycle_ref = _uuid7(9450)
    with pg18.connect("query") as connection, connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        header = _analysis_header(cursor, seed)
    with pg18.connect("query") as guard_connection, guard_connection.cursor() as guard_cursor:
        guard_cursor.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED, READ WRITE")
        assert _analysis_guard(guard_cursor, seed, header)["status"] == "guarded"
        with pg18.connect("control") as control_connection, control_connection.cursor() as control_cursor:
            control_cursor.execute("SET LOCAL lock_timeout='100ms'")
            with pytest.raises(pg18.driver.errors.LockNotAvailable), control_connection.transaction():
                _apply_command(
                    control_cursor,
                    operation_ref=recycle_ref,
                    space_ref=seed["space"],
                    command_type="source.recycle.v1",
                    request_digest=_digest("analysis-locked-recycle"),
                    expected_access_revision=1,
                    payload={"source_ref": seed["source"]},
                )
            # rollback savepoint 删除任何函数中途写入；外层事务结束仍在 finally 释放。
        guard_connection.rollback()
    with pg18.connect("control") as connection, connection.transaction(), connection.cursor() as cursor:
        assert (
            cursor.execute("SELECT state FROM kb_control.read_operation_status_v1(%s::uuid)", (recycle_ref,)).fetchall()
            == []
        )
        accepted = _apply_command(
            cursor,
            operation_ref=recycle_ref,
            space_ref=seed["space"],
            command_type="source.recycle.v1",
            request_digest=_digest("analysis-locked-recycle"),
            expected_access_revision=1,
            payload={"source_ref": seed["source"]},
        )
        assert accepted[1] == "succeeded"
    with pg18.connect("query") as connection, connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED, READ WRITE")
        revoked = _analysis_guard(cursor, seed, header)
        assert revoked["status"] == "revoked"
        assert revoked["revocation"]["operation_ref"] == recycle_ref


def test_application_read_gate_excludes_local_build_cache(
    pg18: _Pg18Harness, registered_space: _RegisteredSpace,
) -> None:
    """本地构建缓存不阻断已发布内容；应用删除待完成或失败时继续禁读。"""
    space, operation, outbox, obligation, attempt = registered_space.space_ref, *(_uuid7(i) for i in range(9460, 9464))
    with pg18.connect() as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        # 夹具只登记清理分类事实；不运行宿主删除，也不改变资料权限。
        cursor.execute(
            "INSERT INTO kb_control.operation (operation_ref,space_ref,command_type,request_digest,"
            "caller_uid,state) VALUES (%s,%s,'build_attempt.cancel.v1',%s,10020,'running')",
            (operation, space, _digest("application-gate-local-cache")),
        )
        cursor.execute(
            "INSERT INTO kb_control.outbox (outbox_ref,space_ref,operation_ref,task_type,payload,state) "
            "VALUES (%s,%s,%s,'kb-deletion-once','{}'::jsonb,'pending')", (outbox, space, operation),
        )
        cursor.execute(
            "INSERT INTO kb_control.deletion_obligation (obligation_ref,space_ref,trigger_object_kind,"
            "trigger_object_ref,target_kind,target_ref,due_at,outbox_ref,state,created_operation_ref) "
            "VALUES (%s,%s,'build_attempt',%s,'cache',%s,clock_timestamp(),%s,'pending',%s)",
            (obligation, space, attempt, attempt, outbox, operation),
        )
    for trigger, target, state, pending in (
        ("build_attempt", "cache", "pending", False),
        ("build_attempt", "cache", "failed", False),
        ("operation", "cache", "pending", True),
        ("source_version", "grounded_answer", "failed", True),
    ):
        with pg18.connect() as connection, connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            cursor.execute("UPDATE kb_control.deletion_obligation SET trigger_object_kind=%s,target_kind=%s,state=%s,"
                           "trigger_object_ref=%s WHERE obligation_ref=%s",
                           (trigger, target, state, operation if trigger == "operation" else attempt, obligation))
        with pg18.connect("query") as connection, connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            cursor.execute("SELECT kb_control.set_query_space_v1(%s::uuid)", (space,))
            cursor.execute("SELECT kb_control.application_deletion_pending_v1(%s::uuid)", (space,))
            assert cursor.fetchone() == (pending,)
