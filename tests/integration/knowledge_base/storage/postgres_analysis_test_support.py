"""共享已解析资料与空间夹具；仅构造旅程开始前的合成目录，运行中状态必须经真实用例推进。"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from copy import deepcopy
from datetime import UTC, timedelta
from typing import Any

import pytest

from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from knowledge_base.adapters.embedding_instance import installed_embedding_profile_v1
from knowledge_base.application.build.vector_index_attempt import (
    _PersistedEvidenceUnitV1,
    _required_relations_digest,
    _unit_identity_digest,
)
from knowledge_base.domain.build.build_attempts import BuildAttemptClaimV1
from knowledge_base.domain.build.build_execution import (
    BuildEvidenceByteRangeV1,
    BuildEvidenceTokenRangeV1,
    BuildEvidenceUnitDraftV1,
    non_retrievable_segments_bytes_v1,
)
from knowledge_base.domain.build.vector_build import BuildAttemptIdentityV1
from knowledge_base.domain.query.source_freshness import build_freshness_projection_v1
from tests.integration.knowledge_base.storage.postgres_catalog_test_support import (
    _delete_deletion_document,
    _delete_publications,
    _delete_registered_space,
    _digest,
    _insert_deletion_document,
    _register_space,
    _RegisteredSpace,
    _uuid7,
)
from tests.integration.knowledge_base.storage.postgres_integration_support import (
    _Pg18Harness,
)
from tests.unit.knowledge_base.import_processing._import_manifest_test_support import (
    _digest_without,
    _minimal_manifest,
)
from tests.unit.knowledge_base.query._knowledge_query_service_test_support import (
    _BODY,
    _World,
)


@pytest.fixture
def registered_space(pg18: _Pg18Harness) -> Iterator[_RegisteredSpace]:
    """通过管理登录角色提交一个组织私有空间，退出时按精确引用清除。"""

    operation_ref = _uuid7(1)
    organization_ref = "integration-a-owner-organization"
    request_digest = _digest("register-space")
    _delete_registered_space(pg18, operation_ref)
    try:
        with pg18.connect("control") as connection, connection.transaction(), connection.cursor() as cursor:
            space = _register_space(
                cursor,
                operation_ref=operation_ref,
                audience_kind="organization_private",
                organization_context_ref=organization_ref,
                request_digest=request_digest,
            )
        yield space
    finally:
        _delete_registered_space(pg18, operation_ref)


@pytest.fixture
def analysis_pg_seed(
    pg18: _Pg18Harness,
    registered_space: _RegisteredSpace,
    request: pytest.FixtureRequest,
) -> Iterator[dict[str, Any]]:
    """在本测试空间构造两条完整 prose 材料及已封存 SQL 目录，退出时精确清理。"""
    space = registered_space
    seed: dict[str, Any] = {
        "space": space.space_ref,
        "source": _uuid7(100),
        "source_version": _uuid7(101),
        "package": _uuid7(102),
        "object": _uuid7(103),
        "document": _uuid7(105),
        "lineage": _uuid7(107),
        "build": _uuid7(9401),
        "version": _uuid7(9402),
        "attempt": _uuid7(9403),
        "basis": _uuid7(9404),
        "declaration": _uuid7(9405),
        "writer": _uuid7(9406),
        "freshness": _uuid7(9407),
        "manifest": _uuid7(9408),
        "policy": _uuid7(9409),
        "worker": _uuid7(9410),
        "materials": [_uuid7(9420), _uuid7(9421)],
        "units": [_uuid7(9430), _uuid7(9431), _uuid7(9432)],
        "unit_groups": [[_uuid7(9430), _uuid7(9431)], [_uuid7(9432)]],
        "persisted_units": [],
        "scope": {
            "audience_kind": "organization_private",
            "organization_context_ref": space.organization_context_ref,
            "use_context": "general_assistance",
        },
        "expires": "2100-01-01T00:00:00.000000Z",
        "business_at": getattr(request, "param", None),
    }
    seed["collection"] = f"kb_{space.space_ref.replace('-', '')}_{seed['attempt'].replace('-', '')}"
    build_bytes = canonical_json_bytes_v1({"payload": {"build_scope": "space"}})
    build_digest = hashlib.sha256(build_bytes).digest()
    snapshot_ref = "sha256:" + _digest("analysis-sql-source-snapshot").hex()
    body_text = _BODY * 2
    body = body_text.encode("utf-8")
    body_digest = hashlib.sha256(body).digest()
    full_digest = hashlib.sha256(body * 2).digest()
    seed["body_digest"] = body_digest

    # 复用已有合法清单，并逐项绑定本测试的真实目录引用。
    package = _minimal_manifest(paths=("document.pdf",), sizes=(1,))
    package.update(space_ref=seed["space"], package_ref=seed["package"])
    policies = package["acl_policies"]
    assert isinstance(policies, list)
    policy = policies[0]
    policy.update(
        space_ref=seed["space"],
        acl_policy_ref=seed["policy"],
        effective_at="2020-01-01T00:00:00.000000Z",
        expires_at=seed["expires"],
    )
    policy["canonical_digest"] = _digest_without(policy, "canonical_digest")
    bases = package["rights_bases"]
    assert isinstance(bases, list)
    basis = bases[0]
    basis.update(basis_ref=seed["basis"], valid_from="2020-01-01T00:00:00.000000Z", valid_until=seed["expires"])
    declarations = package["rights_declarations"]
    assert isinstance(declarations, list)
    declaration = declarations[0]
    declaration.update(
        space_ref=seed["space"],
        source_ref=seed["source"],
        source_version_ref=seed["source_version"],
        basis_ref=seed["basis"],
        declaration_ref=seed["declaration"],
        rights_expires_at=seed["expires"],
    )
    lineages = package["lineage_declarations"]
    assert isinstance(lineages, list)
    lineage = lineages[0]
    lineage.update(
        space_ref=seed["space"],
        source_version_ref=seed["source_version"],
        source_lineage_ref=seed["lineage"],
        effective_at="2020-01-01T00:00:00.000000Z",
    )
    objects = package["objects"]
    assert isinstance(objects, list)
    manifest_object = objects[0]
    manifest_object.update(
        source_ref=seed["source"],
        source_version_ref=seed["source_version"],
        source_object_ref=seed["object"],
        source_lineage_ref=seed["lineage"],
        rights_basis_ref=seed["basis"],
        acl_policy_ref=seed["policy"],
        acl_policy_digest=policy["canonical_digest"],
        sha256="sha256:" + _digest("original-file").hex(),
        business_effective_at=seed["business_at"],
    )
    package["manifest_digest"] = _digest_without(package, "manifest_digest")
    package_bytes = canonical_json_bytes_v1(package)
    manifest_digest = package["manifest_digest"]
    assert isinstance(manifest_digest, str)
    package_digest = bytes.fromhex(manifest_digest[7:])
    sources = [
        {
            "source_ref": seed["source"],
            "source_version_ref": seed["source_version"],
            "current_source_version_ref": seed["source_version"],
            "currentness": "current",
            "access_state": "readable",
            "conflict_group_ref": None,
            "business_effective_at": seed["business_at"],
            "business_timezone": "Asia/Shanghai",
            "rights_effective_at": basis["valid_from"],
            "rights_expires_at": seed["expires"],
        }
    ]
    base_metadata = deepcopy(
        next(row.to_object()["metadata"] for row in _World(count=1).catalog if row.record_kind == "material")
    )
    assert isinstance(base_metadata, dict)
    base_metadata["business_timezone"] = "Asia/Shanghai"
    base_metadata["business_effective_at"] = seed["business_at"]
    prepared = False
    try:
        with pg18.connect() as connection, connection.transaction(), connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL DEFERRED")
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            # 本 case 只测试现有无备份的本地采用分支，不伪造远端发布证明。
            cursor.execute("SELECT count(*) FROM kb_control.backup_set")
            assert cursor.fetchone() == (0,)
            cursor.execute("SELECT clock_timestamp()")
            started = cursor.fetchone()[0].astimezone(UTC)
            freshness = build_freshness_projection_v1(
                space_ref=seed["space"],
                knowledge_version_ref=seed["version"],
                access_revision=1,
                evaluated_at=started.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                sources=sources,
                lineages=[lineage],
                snapshot_ref=seed["freshness"],
            )
            seed["freshness_projection"] = freshness
            cursor.execute("RESET ROLE")
            _insert_deletion_document(cursor, space)
            cursor.execute(
                "UPDATE kb_catalog.import_package SET manifest_canonical_bytes=%s,manifest_digest=%s "
                "WHERE space_ref=%s::uuid AND import_package_ref=%s::uuid",
                (package_bytes, package_digest, seed["space"], seed["package"]),
            )
            cursor.execute(
                "UPDATE kb_catalog.source SET classification='public' WHERE space_ref=%s::uuid AND source_ref=%s::uuid",
                (seed["space"], seed["source"]),
            )
            cursor.execute(
                "UPDATE kb_catalog.source_version SET rights_basis_ref=%s::uuid,rights_declaration_ref=%s::uuid,"
                "rights_expires_at=%s::timestamptz,rights_basis_record=%s::jsonb,rights_declaration_record=%s::jsonb,"
                "business_as_of=%s::timestamptz "
                "WHERE space_ref=%s::uuid AND source_version_ref=%s::uuid",
                (
                    seed["basis"],
                    seed["declaration"],
                    seed["expires"],
                    json.dumps(basis),
                    json.dumps(declaration),
                    seed["business_at"],
                    seed["space"],
                    seed["source_version"],
                ),
            )
            cursor.execute(
                "UPDATE kb_catalog.canonical_document SET content_object_ref=%s,size_bytes=%s "
                "WHERE space_ref=%s::uuid AND canonical_document_ref=%s::uuid",
                ("sha256:" + full_digest.hex(), len(body) * 2, seed["space"], seed["document"]),
            )
            cursor.execute(
                "UPDATE kb_catalog.malware_scan_result SET input_digest=%s "
                "WHERE space_ref=%s::uuid AND source_object_ref=%s::uuid "
                "AND scan_stage='canonical' AND malware_scan_result_ref=%s::uuid",
                (full_digest, seed["space"], seed["object"], _uuid7(106)),
            )
            assert cursor.rowcount == 1
            cursor.execute("RESET ROLE")
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            cursor.execute(
                "INSERT INTO kb_control.cas_object_lifecycle(space_ref,object_digest,size_bytes) "
                "SELECT %s::uuid,digest,size FROM unnest(%s::bytea[],%s::bigint[]) AS object(digest,size)",
                (
                    seed["space"],
                    [full_digest, body_digest, hashlib.sha256(_BODY.encode("utf-8")).digest()],
                    [len(body) * 2, len(body), len(_BODY.encode("utf-8"))],
                ),
            )
            cursor.execute(
                "INSERT INTO kb_control.acl_policy(schema_version,space_ref,acl_policy_ref,policy_version,policy_kind,"
                "effective_at,expires_at,canonical_digest) VALUES(1,%s::uuid,%s::uuid,1,'space_authenticated',"
                "%s::timestamptz,%s::timestamptz,%s)",
                (
                    seed["space"],
                    seed["policy"],
                    policy["effective_at"],
                    policy["expires_at"],
                    bytes.fromhex(policy["canonical_digest"][7:]),
                ),
            )
            cursor.execute("SET LOCAL ROLE kb_catalog_owner")
            cursor.execute(
                "UPDATE kb_catalog.source_object SET directory_acl_policy_ref=%s::uuid "
                "WHERE space_ref=%s::uuid AND source_object_ref=%s::uuid",
                (seed["policy"], seed["space"], seed["object"]),
            )
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            cursor.execute(
                "INSERT INTO kb_control.operation(operation_ref,space_ref,command_type,request_digest,caller_uid,"
                "state,build_request_canonical_bytes) VALUES(%s::uuid,%s::uuid,'knowledge_version.build.v1',"
                "%s,10020,'accepted',%s)",
                (seed["build"], seed["space"], build_digest, build_bytes),
            )
            cursor.execute("SELECT set_config('kb_control.space_ref',%s,true)", (seed["space"],))
            cursor.execute(
                "SELECT metadata.record || jsonb_build_object('rights_effective_at',"
                "basis.record->'rights_effective_at',"
                "'current_source_version_ref',metadata.record_ref,'currentness','current','conflict_group_ref',NULL) "
                "FROM kb_catalog.query_evidence_metadata_v1 metadata JOIN kb_catalog.query_evidence_metadata_v1 basis "
                "ON basis.space_ref=metadata.space_ref AND basis.record_kind='source_rights_basis' "
                "AND basis.record->>'basis_ref'=metadata.record->>'rights_basis_ref' "
                "AND basis.record->>'import_package_ref'=metadata.record->>'import_package_ref' "
                "WHERE metadata.record_kind='source_version' AND metadata.space_ref=%s AND metadata.record_ref=%s",
                (seed["space"], seed["source_version"]),
            )
            frozen_source, = cursor.fetchone()
            cursor.execute(
                "UPDATE kb_control.operation SET build_governance_snapshot=%s::jsonb,state='running' "
                "WHERE operation_ref=%s::uuid",
                (json.dumps({"sources": [frozen_source]}), seed["build"]),
            )
            cursor.execute(
                "INSERT INTO kb_control.knowledge_version(space_ref,knowledge_version_ref,source_snapshot_ref,"
                "built_access_revision,build_input_digest,state,state_revision,created_operation_ref) "
                "VALUES(%s::uuid,%s::uuid,%s,1,%s,'building',1,%s::uuid)",
                (seed["space"], seed["version"], snapshot_ref, build_digest, seed["build"]),
            )
            cursor.execute(
                "INSERT INTO kb_control.build_attempt(space_ref,attempt_ref,knowledge_version_ref,state,"
                "collection_ref,writer_credential_ref,credential_expires_at,started_at,created_operation_ref) "
                "VALUES(%s::uuid,%s::uuid,%s::uuid,'running',%s,%s::uuid,%s,%s,%s::uuid)",
                (
                    seed["space"],
                    seed["attempt"],
                    seed["version"],
                    seed["collection"],
                    seed["writer"],
                    started + timedelta(hours=24),
                    started,
                    seed["build"],
                ),
            )
            cursor.execute(
                "INSERT INTO kb_catalog.file_evidence_member VALUES(%s,%s,%s,%s,%s,%s,"
                "sha256(convert_to((%s::jsonb)::text,'UTF8')),%s)",
                (seed["space"], seed["version"], seed["attempt"], seed["source_version"], seed["version"],
                 seed["attempt"], json.dumps(frozen_source), build_digest),
            )
            claim = BuildAttemptClaimV1(
                identity=BuildAttemptIdentityV1(
                    seed["space"],
                    seed["attempt"],
                    seed["collection"],
                    seed["writer"],
                    started,
                    started + timedelta(hours=24),
                    seed["worker"],
                    "running",
                ),
                knowledge_version_ref=seed["version"],
                created_operation_ref=seed["build"],
                heartbeat_boottime_ns=1,
            )
            seed["claim"] = claim
            cursor.execute("RESET ROLE")
            cursor.execute("SET LOCAL ROLE kb_catalog_owner")
            for index, material_ref in enumerate(seed["materials"]):
                parent_locator = f"analysis-material-{index}"
                metadata = deepcopy(base_metadata)
                parent_locator_metadata = metadata["parent_locator"]
                assert isinstance(parent_locator_metadata, dict)
                parent_locator_metadata.update(
                    node_ordinal=index + 1,
                    node_path=["document", f"node-{index + 1}"],
                    byte_range={"start_byte": index * len(body), "end_byte_exclusive": (index + 1) * len(body)},
                )
                cursor.execute(
                    "INSERT INTO kb_catalog.material(space_ref,material_ref,source_version_ref,canonical_document_ref,"
                    "material_kind,stable_locator_ref,content_digest,derivation_digest,metadata) "
                    "VALUES(%s::uuid,%s::uuid,%s::uuid,%s::uuid,'prose',%s,%s,%s,%s::jsonb)",
                    (
                        seed["space"],
                        material_ref,
                        seed["source_version"],
                        seed["document"],
                        parent_locator,
                        body_digest,
                        _digest(f"analysis-material-derivation-{index}"),
                        json.dumps(metadata),
                    ),
                )
                cursor.execute(
                    "INSERT INTO kb_catalog.material_acl_binding(space_ref,material_ref,acl_policy_ref,"
                    "acl_policy_version,effective_access_revision,updated_operation_ref) "
                    "VALUES(%s::uuid,%s::uuid,%s::uuid,1,1,%s::uuid)",
                    (seed["space"], material_ref, seed["policy"], space.operation_ref),
                )
                # 首材料两个完整 prose 范围，第二材料一个完整范围；单位摘要直接复用生产构造。
                byte_offset = 0
                token_offset = 0
                texts = [_BODY, _BODY] if index == 0 else [body_text]
                for ordinal, (unit_ref, text) in enumerate(zip(seed["unit_groups"][index], texts, strict=True)):
                    raw = text.encode("utf-8")
                    digest = hashlib.sha256(raw).digest()
                    count = 10 if index == 0 else 20
                    unit = BuildEvidenceUnitDraftV1(
                        evidence_unit_ref=unit_ref,
                        parent_unit_ref=None,
                        space_ref=seed["space"],
                        material_ref=material_ref,
                        source_ref=seed["source"],
                        knowledge_version_ref=seed["version"],
                        attempt_ref=seed["attempt"],
                        worker_start_ref=seed["worker"],
                        source_snapshot_ref=snapshot_ref,
                        build_input_digest=build_digest,
                        unit_ordinal=ordinal,
                        unit_kind="prose",
                        stable_locator_ref=f"analysis-unit-{index}-{ordinal}",
                        parent_stable_locator_ref=parent_locator,
                        token_range=BuildEvidenceTokenRangeV1(token_offset, token_offset + count),
                        content_byte_range=BuildEvidenceByteRangeV1(byte_offset, byte_offset + len(raw)),
                        text=text,
                        content_digest=digest,
                        token_count=count,
                    )
                    persisted = _PersistedEvidenceUnitV1(
                        unit, "sha256:" + digest.hex(), _required_relations_digest(unit)
                    )
                    seed["persisted_units"].append(persisted)
                    cursor.execute(
                        "INSERT INTO kb_catalog.evidence_unit(space_ref,evidence_unit_ref,"
                        "material_ref,attempt_ref,unit_kind,"
                        "stable_locator_ref,unit_ordinal,parent_stable_locator_ref,"
                        "start_token,end_token_exclusive,start_byte,"
                        "end_byte_exclusive,required_relations_digest,"
                        "knowledge_version_ref,unit_identity_digest,content_object_ref,"
                        "content_digest,token_count,point_write_digest,retrieval_input_digest) "
                        "VALUES(%s::uuid,%s::uuid,%s::uuid,%s::uuid,'prose',%s,%s,%s,%s,"
                        "%s,%s,%s,%s,%s::uuid,%s,%s,%s,%s,%s,%s)",
                        (
                            seed["space"],
                            unit_ref,
                            material_ref,
                            seed["attempt"],
                            unit.stable_locator_ref,
                            ordinal,
                            parent_locator,
                            token_offset,
                            token_offset + count,
                            byte_offset,
                            byte_offset + len(raw),
                            bytes.fromhex(persisted.required_relations_digest[7:]),
                            seed["version"],
                            bytes.fromhex(_unit_identity_digest(persisted, claim=claim)[7:]),
                            persisted.content_object_ref,
                            digest,
                            count,
                            _digest(f"analysis-point-{index}-{ordinal}"),
                            digest,
                        ),
                    )
                    byte_offset += len(raw)
                    token_offset += count
            universe_digest = freshness["source_version_universe_digest_hex"]
            supersession_digest = freshness["supersession_digest_hex"]
            policy_digest = freshness["freshness_policy_digest_hex"]
            snapshot_digest = freshness["snapshot_digest_hex"]
            assert isinstance(universe_digest, str) and isinstance(supersession_digest, str)
            assert isinstance(policy_digest, str) and isinstance(snapshot_digest, str)
            cursor.execute(
                "INSERT INTO kb_catalog.freshness_snapshot(space_ref,freshness_snapshot_ref,access_revision,"
                "knowledge_version_ref,source_version_universe_digest,source_items,supersession_digest,"
                "freshness_policy_digest,evaluated_at,valid_through,snapshot_digest) "
                "VALUES(%s::uuid,%s::uuid,1,%s::uuid,%s,%s::jsonb,%s,%s,%s::timestamptz,%s::timestamptz,%s)",
                (
                    seed["space"],
                    seed["freshness"],
                    seed["version"],
                    bytes.fromhex(universe_digest),
                    json.dumps(freshness["source_items"]),
                    bytes.fromhex(supersession_digest),
                    bytes.fromhex(policy_digest),
                    freshness["evaluated_at"],
                    freshness["valid_through"],
                    bytes.fromhex(snapshot_digest),
                ),
            )
            segments_bytes = non_retrievable_segments_bytes_v1(())
            retrieval = {
                "schema_version": 1,
                "space_ref": seed["space"],
                "retrieval_manifest_ref": seed["manifest"],
                "attempt_ref": seed["attempt"],
                "knowledge_version_ref": seed["version"],
                "collection_ref": seed["collection"],
                "point_count": 3,
                "evidence_unit_count": 3,
                "point_evidence_inventory_digest": "sha256:" + _digest("analysis-points").hex(),
                "qdrant_record_inventory_digest": "sha256:" + _digest("analysis-qdrant").hex(),
                "collection_schema_digest": "sha256:" + _digest("analysis-schema").hex(),
                "index_finalization_record_digest": "sha256:" + _digest("analysis-finalization").hex(),
                "non_retrievable_segments": json.loads(segments_bytes),
            }
            seed["retrieval_projection"] = retrieval
            seed["manifest_digest"] = hashlib.sha256(canonical_json_bytes_v1(retrieval)).digest()
            cursor.execute(
                "INSERT INTO kb_catalog.retrieval_manifest(space_ref,"
                "retrieval_manifest_ref,attempt_ref,knowledge_version_ref,"
                "collection_ref,point_count,evidence_unit_count,"
                "point_evidence_inventory_digest,qdrant_record_inventory_digest,"
                "collection_schema_digest,index_finalization_record_digest,manifest_digest,non_retrievable_segments) "
                "VALUES(%s::uuid,%s::uuid,%s::uuid,%s::uuid,%s,3,3,%s,%s,%s,%s,%s,%s)",
                (
                    seed["space"],
                    seed["manifest"],
                    seed["attempt"],
                    seed["version"],
                    seed["collection"],
                    _digest("analysis-points"),
                    _digest("analysis-qdrant"),
                    _digest("analysis-schema"),
                    _digest("analysis-finalization"),
                    seed["manifest_digest"],
                    segments_bytes,
                ),
            )
            cursor.execute("RESET ROLE")
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            cursor.execute(
                "UPDATE kb_control.build_attempt SET state='succeeded',vector_profile_digest=%s,"
                "retrieval_manifest_ref=%s::uuid,finished_at=clock_timestamp() "
                "WHERE space_ref=%s::uuid AND attempt_ref=%s::uuid",
                (bytes.fromhex(installed_embedding_profile_v1().vector_profile_digest[7:]),
                 seed["manifest"], seed["space"], seed["attempt"]),
            )
            cursor.execute(
                "UPDATE kb_control.knowledge_version SET state='ready',"
                "state_revision=2,accepted_attempt_ref=%s::uuid,collection_ref=%s "
                "WHERE space_ref=%s::uuid AND knowledge_version_ref=%s::uuid",
                (seed["attempt"], seed["collection"], seed["space"], seed["version"]),
            )
            cursor.execute(
                "UPDATE kb_control.operation SET state='succeeded',result_digest=%s,completed_at=clock_timestamp() "
                "WHERE operation_ref=%s::uuid",
                (_digest("analysis-build-completed"), seed["build"]),
            )
        prepared = True
        yield seed
    finally:
        if prepared:
            # 关闭所有测试查询/锁连接后，先目录再 control。同事务删掉循环 FK 两端。
            with pg18.connect() as connection, connection.transaction(), connection.cursor() as cursor:
                cursor.execute("SET CONSTRAINTS ALL DEFERRED")
                cursor.execute("SET LOCAL ROLE kb_catalog_owner")
                cursor.execute("DELETE FROM kb_catalog.file_evidence_member WHERE space_ref=%s::uuid", (seed["space"],))
                cursor.execute(
                    "DELETE FROM kb_catalog.evidence_unit WHERE space_ref=%s::uuid",
                    (seed["space"],),
                )
                cursor.execute(
                    "DELETE FROM kb_catalog.material_acl_binding WHERE "
                    "space_ref=%s::uuid AND material_ref=ANY(%s::uuid[])",
                    (seed["space"], seed["materials"]),
                )
                cursor.execute(
                    "DELETE FROM kb_catalog.material WHERE space_ref=%s::uuid AND material_ref=ANY(%s::uuid[])",
                    (seed["space"], seed["materials"]),
                )
                cursor.execute(
                    "DELETE FROM kb_catalog.freshness_snapshot WHERE space_ref=%s::uuid",
                    (seed["space"],),
                )
                cursor.execute(
                    "DELETE FROM kb_catalog.retrieval_manifest WHERE space_ref=%s::uuid",
                    (seed["space"],),
                )
                cursor.execute("RESET ROLE")
                cursor.execute("SET LOCAL ROLE kb_control_owner")
                _delete_publications(cursor, seed["space"])
                cursor.execute(
                    "UPDATE kb_control.space_registry SET active_knowledge_version_ref=NULL WHERE space_ref=%s",
                    (seed["space"],),
                )
                cursor.execute(
                    "DELETE FROM kb_control.build_attempt WHERE space_ref=%s::uuid",
                    (seed["space"],),
                )
                cursor.execute(
                    "DELETE FROM kb_control.knowledge_version WHERE space_ref=%s::uuid",
                    (seed["space"],),
                )
            _delete_deletion_document(pg18, space, expected_rows=1)
