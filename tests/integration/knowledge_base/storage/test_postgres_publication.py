"""使用独占 PostgreSQL 的真实函数验证发布草稿、授权、修订和进度查询。"""

import asyncio
import hashlib
import json
import time
from collections.abc import Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from queue import Queue
from typing import Any, Literal

import pytest

from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from knowledge_base.adapters.postgres.management_catalog import (
    decode_processing_page_v1,
    decode_publication_record_v1,
)
from knowledge_base.adapters.postgres.publication import PostgresPublicationRepositoryV1
from knowledge_base.domain.governance.management_access_context import (
    ManagementAccessContextV1,
    ManagementRoleV1,
    management_scope_refs_v1,
)
from knowledge_base.domain.governance.publication import (
    PublicationDraftV1,
    PublicationExceptionTermsV1,
    PublicationPolicyV1,
    PublicationPreflightV1,
    PublicationSnapshotV1,
    PublicationUsageBlockerV1,
    publication_usage_batch_v1,
)
from knowledge_base.domain.governance.rights import (
    SourceRightsConfirmationItemV1,
    SourceRightsConfirmPayloadV1,
    SourceUseTermsV1,
    SpaceUsageRuleSetPayloadV1,
)
from knowledge_base.evaluation.preparation import EvaluationPreparationRequestV1
from tests.integration.knowledge_base.storage.postgres_catalog_test_support import (
    _apply_command,
    _delete_deletion_document,
    _delete_pending_use_chain,
    _delete_registered_space,
    _digest,
    _insert_pending_use_chain,
    _register_space,
    _RegisteredSpace,
    _uuid7,
)
from tests.integration.knowledge_base.storage.postgres_integration_support import _Pg18Harness
from tests.integration.knowledge_base.storage.publication_execution_support import bind_test_connections


def _authority(
    account: str = "publication-administrator", role: str = "organization_admin", organization: str = "publication-org"
) -> str:
    """受信测试认证边界只构造当前账户实际职责，客户端请求不包含此参数。"""
    return json.dumps(
        {
            "role": role,
            "actor": {
                "identity_source": "workbench",
                "user_account_ref": account,
                "organization_context_ref": organization,
                "department_refs": [],
                "position_refs": [],
                "effective_scope_refs": sorted(management_scope_refs_v1(ManagementRoleV1(role))),
            },
        }
    )


def _read(cursor: Any, sql: str, *params: object) -> Any:
    """取回一个函数结果；授权和事务仍由实际 PostgreSQL 执行。"""
    cursor.execute(sql, params)
    row = cursor.fetchone()
    assert row is not None
    return row[0]


def _snapshot(cursor: Any, space: str, authority: str) -> Any:
    """只取预检中的固定确认快照；当前阻断明细由预检合同用例独立核对。"""
    return _read(cursor, "SELECT kb_control.publication_preflight_v1(%s,%s::jsonb)", space, authority)["snapshot"]


def _publication_input(
    cursor: Any, number: int, relations: tuple[str, ...] = (), *, expect_ready: bool = True,
    organization: str = "publication-org",
) -> tuple[str, dict[str, Any]]:
    """准备已分析但未确认使用条件的合成资料，正式确认仍必须走控制用例。"""
    cursor.execute("SET LOCAL ROLE kb_control_owner")
    registered = _register_space(
        cursor,
        operation_ref=_uuid7(number),
        audience_kind="organization_private",
        organization_context_ref=organization,
        request_digest=_digest(f"publication-{number}"),
    )
    _insert_pending_use_chain(cursor, registered, relations)
    cursor.execute("SET LOCAL ROLE kb_control_owner")
    terms = SourceUseTermsV1(
        "回归资料", "本空间的合成资料", "owner_permission", "模拟授权证据", None, "2020-01-01T00:00:00.000000Z", None
    )
    _apply_command(
        cursor,
        operation_ref=_uuid7(number + 1),
        space_ref=registered.space_ref,
        command_type="space.usage_rule.set.v1",
        request_digest=_digest(f"rule-{number}"),
        expected_access_revision=1,
        payload=SpaceUsageRuleSetPayloadV1(
            "publication-administrator", 0, terms, operator_identity_source="workbench"
        ).to_canonical_object(),
        authority=json.loads(_authority(organization=organization)),
    )
    snapshot = _snapshot(cursor, registered.space_ref, _authority(organization=organization))
    if expect_ready:
        assert snapshot["blockers"] == []
    assert snapshot["sources"][0]["pending_use"]
    return registered.space_ref, snapshot


@pytest.mark.parametrize(("rule_window", "exception_window", "reason"), (
    pytest.param("missing", None, "missing", id="missing-default"),
    pytest.param("future", None, "not_yet_valid", id="future-default"),
    pytest.param("expired", None, "expired", id="expired-default"),
    pytest.param("valid", "future", "not_yet_valid", id="future-exception"),
    pytest.param("valid", "expired", "expired", id="expired-exception"),
    pytest.param("expired", "valid", None, id="valid-exception-overrides-expired-default"),
))
def test_publication_preflight_checks_selected_pending_use_terms(
    pg18: _Pg18Harness, rule_window: str, exception_window: str | None,
    reason: Literal["missing", "not_yet_valid", "expired"] | None,
) -> None:
    """只核最终待确认成员的当前条款；例外优先且隔离操作者，首次受理重核后才能占用空间。"""
    with pg18.connect() as connection, connection.transaction(force_rollback=True), connection.cursor() as cursor:
        space, initial = _publication_input(cursor, 63000, ("supplements", "supplements"))
        confirmed, pending, excluded = (item["source_version_ref"] for item in initial["sources"])
        authority = json.loads(_authority())
        assert _apply_command(
            cursor, operation_ref=_uuid7(63002), space_ref=space, command_type="source.rights.confirm.v1",
            request_digest=_digest("publication-confirmed-source"),
            expected_access_revision=int(initial["access_revision"]),
            payload=SourceRightsConfirmPayloadV1(
                "publication-administrator", int(initial["rule_revision"]),
                (SourceRightsConfirmationItemV1(confirmed, None),), operator_identity_source="workbench",
            ).to_canonical_object(), authority=authority,
        )[1] == "succeeded"
        current = _snapshot(cursor, space, _authority())
        observed: datetime = _read(cursor, "SELECT statement_timestamp()")

        def timestamp(days: int) -> str:
            return (observed + timedelta(days=days)).astimezone(UTC).isoformat(
                timespec="microseconds",
            ).replace("+00:00", "Z")

        valid = SourceUseTermsV1(
            "发布使用条件", "合成资料", "owner_permission", "授权依据", None, timestamp(-1), timestamp(1),
        )
        windows = {
            "valid": valid,
            "future": replace(valid, valid_from=timestamp(1), expires_at=timestamp(2)),
            "expired": replace(valid, valid_from=timestamp(-2), expires_at=timestamp(-1)),
        }
        assert _apply_command(
            cursor, operation_ref=_uuid7(63003), space_ref=space, command_type="space.usage_rule.set.v1",
            request_digest=_digest("publication-use-window-rule"),
            expected_access_revision=int(current["access_revision"]),
            payload=SpaceUsageRuleSetPayloadV1(
                "publication-administrator", int(current["rule_revision"]), windows.get(rule_window),
                operator_identity_source="workbench",
            ).to_canonical_object(), authority=authority,
        )[1] == "succeeded"
        selection = {
            "mode": "all", "included_version_refs": [], "excluded_version_refs": [excluded],
            "remove_exception_refs": [], "conflicts": [],
        }
        draft = _read(cursor, "SELECT kb_control.publication_draft_v1(%s,%s::jsonb,0,%s::jsonb)",
                      space, _authority(), json.dumps(selection))
        if exception_window is not None:
            _read(cursor, "SELECT kb_control.publication_draft_exception_v1(%s,%s::jsonb,%s,%s,%s::jsonb)",
                  space, _authority(), pending, int(draft["revision"]),
                  json.dumps(windows[exception_window].to_canonical_object()))
        preflight = _read(cursor, "SELECT kb_control.publication_preflight_v1(%s,%s::jsonb)", space, _authority())
        snapshot = preflight["snapshot"]
        parsed = decode_publication_record_v1(PublicationPreflightV1, preflight)
        assert parsed.usage_blockers == (
            (PublicationUsageBlockerV1(
                pending, "space_rule" if exception_window is None else "version_exception", reason,
            ),) if reason is not None else ()
        )
        assert {item["source_version_ref"]: item["pending_use"] for item in snapshot["sources"]} == {
            confirmed: False, pending: True,
        }
        assert {item["source_version_ref"] for item in snapshot["excluded_sources"]} == {excluded}
        assert snapshot["blockers"] == (["publication_use_terms_required"] if reason is not None else [])
        reference = _uuid7(63004)
        if reason is not None:
            with pytest.raises(pg18.driver.Error, match="publication_preflight_blocked"), connection.transaction():
                _start(cursor, reference, space, snapshot)
            assert _read(cursor, "SELECT count(*) FROM kb_control.operation WHERE operation_ref=%s", reference) == 0
            assert _read(cursor, "SELECT kb_control.read_publication_v1(%s,%s::jsonb)", space, _authority()) is None
        else:
            other = _authority("another-admin")
            _read(cursor, "SELECT kb_control.publication_draft_v1(%s,%s::jsonb,0,%s::jsonb)",
                  space, other, json.dumps(selection))
            assert _snapshot(cursor, space, other)["blockers"] == ["publication_use_terms_required"]
            assert _start(cursor, reference, space, snapshot)["publication_ref"] == reference


@pytest.mark.parametrize(
    ("relations", "included", "excluded", "future_index", "members", "states"),
    [
        pytest.param(("replaces",), None, (), None, (1,), ("superseded", "current"), id="replacement"),
        pytest.param(("corrects",), None, (), None, (1,), ("superseded", "current"), id="correction"),
        pytest.param(("supplements",), None, (), None, (0, 1), ("current", "current"), id="supplement"),
        pytest.param(("replaces",), None, (1,), None, (0,), ("current", None), id="exclude-new-version"),
        pytest.param(("replaces",), (0,), (), None, (0,), ("current", None), id="select-old-version"),
        pytest.param(
            ("replaces", "supplements"), (0, 2), (), None, (2,), ("superseded", "current", "current"),
            id="unselected-replacement-ancestor",
        ),
        pytest.param(("replaces",), None, (), 1, (0,), ("current", None), id="future-replacement"),
        pytest.param(
            ("replaces", "supplements"), (0, 2), (), 1, (0, 2), ("current", "future_effective", "current"),
            id="future-replacement-ancestor",
        ),
    ],
)
def test_publication_preflight_projects_current_members_without_changing_confirmed_lineage(
    pg18: _Pg18Harness,
    relations: tuple[str, ...],
    included: tuple[int, ...] | None,
    excluded: tuple[int, ...],
    future_index: int | None,
    members: tuple[int, ...],
    states: tuple[str | None, ...],
) -> None:
    """预检按本次选择投影最终成员；实际确认沿真实祖先链生效，未来替代边不提前淘汰旧版。"""
    with _committed_publication_input(pg18, 62000, relations) as (space, initial):
        with pg18.connect() as setup, setup.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE kb_catalog_owner")
            cursor.execute("SELECT set_config('kb_control.space_ref',%s,true)", (space,))
            cursor.execute(
                "SELECT source_version_ref FROM kb_catalog.source_version WHERE space_ref=%s ORDER BY version_label",
                (space,),
            )
            versions = tuple(str(row[0]) for row in cursor.fetchall())
            if future_index is not None:
                document = json.loads(bytes(_read(
                    cursor, "SELECT manifest_canonical_bytes FROM kb_catalog.import_package WHERE space_ref=%s", space,
                )))
                document.pop("manifest_digest")
                future = _read(
                    cursor, "SELECT to_char((statement_timestamp()+interval '1 day') AT TIME ZONE 'UTC',"
                    "'YYYY-MM-DD\"T\"HH24:MI:SS.US\"Z\"')",
                )
                for lineage in document["lineage_declarations"]:
                    if lineage["source_version_ref"] == versions[future_index]:
                        lineage["effective_at"] = future
                digest = hashlib.sha256(canonical_json_bytes_v1(document)).digest()
                cursor.execute(
                    "UPDATE kb_catalog.import_package SET manifest_canonical_bytes=%s,manifest_digest=%s "
                    "WHERE space_ref=%s",
                    (canonical_json_bytes_v1({**document, "manifest_digest": "sha256:" + digest.hex()}), digest, space),
                )

        def currentness() -> list[dict[str, Any]]:
            """独立连接读取已提交的正式目录状态，确认预检没有改变当前成员或其祖先。"""
            with pg18.connect() as observation, observation.cursor() as observed:
                observed.execute("SET LOCAL ROLE kb_catalog_owner")
                observed.execute("SELECT set_config('kb_control.space_ref',%s,true)", (space,))
                result: list[dict[str, Any]] = _read(
                    observed, "SELECT jsonb_agg(to_jsonb(item) ORDER BY source_version_ref) "
                    "FROM kb_catalog.resolve_source_currentness_v1(%s,statement_timestamp()) item", space,
                )
            return result

        with pg18.connect("control") as connection, connection.cursor() as cursor:
            authority = json.loads(_authority())
            assert _apply_command(
                cursor, operation_ref=_uuid7(62002), space_ref=space, command_type="source.rights.confirm.v1",
                request_digest=_digest("publication-current-version"),
                expected_access_revision=int(initial["access_revision"]),
                payload=SourceRightsConfirmPayloadV1(
                    "publication-administrator", int(initial["rule_revision"]),
                    (SourceRightsConfirmationItemV1(versions[0], None),), operator_identity_source="workbench",
                ).to_canonical_object(), authority=authority,
            )[1] == "succeeded"
            connection.commit()
            before = currentness()
            assert [(item["source_version_ref"], item["currentness"]) for item in before] == [(versions[0], "current")]
            if included is not None or excluded:
                selection = {
                    "mode": "all" if included is None else "selected",
                    "included_version_refs": [] if included is None else [versions[index] for index in included],
                    "excluded_version_refs": [versions[index] for index in excluded],
                    "remove_exception_refs": [], "conflicts": [],
                }
                _read(cursor, "SELECT kb_control.publication_draft_v1(%s,%s::jsonb,0,%s::jsonb)",
                      space, _authority(), json.dumps(selection))
            raw = _snapshot(cursor, space, _authority())
            snapshot = decode_publication_record_v1(PublicationSnapshotV1, raw)
            expected = {versions[index] for index in members}
            assert snapshot.blockers == ()
            assert {item.source_version_ref for item in snapshot.sources} == expected
            assert {item.source_version_ref for item in snapshot.review} == expected
            page = _read(cursor, "SELECT kb_control.publication_source_page_v1(%s,%s::jsonb)", space, _authority())
            assert page["total"] == len(versions)
            assert {item["source_version_ref"] for item in page["items"]} == set(versions)
            connection.commit()
            assert currentness() == before

            reference, lease = _uuid7(62003), _uuid7(62004)
            _start(cursor, reference, space, raw)
            _read(cursor, "SELECT kb_control.claim_publications_v1(%s)", lease)
            remaining = _read(cursor, "SELECT kb_control.publication_remaining_usage_v1(%s,%s,1)", reference, lease)
            assert set(remaining) == {item.source_version_ref for item in snapshot.sources if item.pending_use}
            if remaining:
                request = publication_usage_batch_v1(
                    snapshot, tuple(remaining), operation_ref=_uuid7(62005),
                    access_revision=int(snapshot.access_revision),
                    authority=ManagementAccessContextV1.from_object(authority),
                )
                assert request is not None
                assert bytes(_read(cursor, "SELECT kb_control.prepare_publication_step_v1(%s,%s,1,'usage',%s)",
                                   reference, lease, request.canonical_bytes)) == request.canonical_bytes
                assert _apply_command(
                    cursor, operation_ref=request.operation_ref, space_ref=space,
                    command_type=request.command_type.value,
                    request_digest=request.request_digest, expected_access_revision=request.expected_access_revision,
                    payload=request.payload.to_canonical_object(), authority=authority,
                )[1] == "succeeded"
            assert _read(cursor, "SELECT kb_control.publication_remaining_usage_v1(%s,%s,1)", reference, lease) == []
            _read(cursor, "SELECT kb_control.require_publication_snapshot_v1(%s)", reference)
        resolved = {item["source_version_ref"]: item for item in currentness()}
        assert tuple(resolved.get(version, {}).get("currentness") for version in versions) == states
        assert {ref for ref, item in resolved.items()
                if item["currentness"] == "current" and item["access_state"] == "readable"} == expected
        assert all(item["lineage_record"]["source_version_ref"] == ref for ref, item in resolved.items())
        assert resolved[versions[0]]["lineage_record"]["previous_source_version_ref"] is None


@pytest.mark.parametrize("copies", [0, 2], ids=["missing", "duplicate"])
def test_currentness_requires_one_lineage_declaration_per_version(pg18: _Pg18Harness, copies: int) -> None:
    """同包其他版本仍有合法声明时，缺失或重复的来源声明也须阻止整次现态读取。"""
    with pg18.connect() as connection, connection.transaction(force_rollback=True), connection.cursor() as cursor:
        space, _ = _publication_input(cursor, 63000, ("supplements",))
        cursor.execute("SET LOCAL ROLE kb_catalog_owner")
        document = json.loads(bytes(_read(
            cursor, "SELECT manifest_canonical_bytes FROM kb_catalog.import_package WHERE space_ref=%s", space,
        )))
        document.pop("manifest_digest")
        declaration = document["lineage_declarations"].pop()
        document["lineage_declarations"].extend([declaration] * copies)
        digest = hashlib.sha256(canonical_json_bytes_v1(document)).digest()
        manifest = canonical_json_bytes_v1({**document, "manifest_digest": "sha256:" + digest.hex()})
        cursor.execute("UPDATE kb_catalog.import_package SET manifest_canonical_bytes=%s,manifest_digest=%s "
                       "WHERE space_ref=%s", (manifest, digest, space))
        with pytest.raises(pg18.driver.Error, match="source_currentness_accepted_identity_invalid"):
            cursor.execute("SELECT * FROM kb_catalog.project_source_currentness_v1(%s,statement_timestamp(),'{}')",
                           (space,))


def test_scheduled_background_work_remains_in_active_processing(pg18: _Pg18Harness) -> None:
    """退避中的后台任务仍然可见，不能把无需立即查询误当作已结束。"""
    with pg18.connect() as connection, connection.transaction(force_rollback=True), connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        registered = _register_space(
            cursor, operation_ref=_uuid7(26000), audience_kind="organization_private",
            organization_context_ref="publication-org", request_digest=_digest("scheduled-space"),
        )
        operation, outbox = _uuid7(26001), _uuid7(26002)
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute(
            "INSERT INTO kb_control.operation(operation_ref,space_ref,command_type,request_digest,"
            "caller_uid,state,accepted_authority) "
            "VALUES(%s,%s,'source.recycle.v1',%s,10020,'running',%s::jsonb)",
            (operation, registered.space_ref, _digest("scheduled-operation"), _authority()),
        )
        cursor.execute(
            "INSERT INTO kb_control.outbox(outbox_ref,space_ref,operation_ref,task_type,payload,state,"
            "attempt_count,completed_at,next_attempt_at) VALUES(%s,%s,%s,'kb-deletion-once','{}',"
            "'failed',1,clock_timestamp(),clock_timestamp()+interval '1 hour')",
            (outbox, registered.space_ref, operation),
        )
        page = decode_processing_page_v1(
            _read(cursor, "SELECT kb_control.read_processing_page_v1(%s,%s::jsonb,'active')",
                  registered.space_ref, _authority())
        )
        item = next(item for item in page.items if item.operation_ref == operation)
        assert item.progress.phase == "waiting_maintenance"
        assert not item.progress.needs_refresh and item.progress.next_attempt_at is not None


def test_publication_claims_only_the_next_space_at_a_time(pg18: _Pg18Harness) -> None:
    """空间租约各自领取；跨发布复用同一动作引用必须保留原动作，不修改另一流程。"""
    with (
        _committed_publication_input(pg18, 26100) as (first_space, first_snapshot),
        _committed_publication_input(pg18, 26200, organization="second-publication-org")
        as (second_space, second_snapshot),
    ):
        with pg18.connect("control") as connection, connection.cursor() as cursor:
            _start(cursor, _uuid7(26102), first_space, first_snapshot)
            _start(cursor, _uuid7(26202), second_space, second_snapshot,
                   _authority(organization="second-publication-org"))
            with pytest.raises(pg18.driver.Error, match="publication_lease_lost"), connection.transaction():
                _read(cursor, "SELECT kb_control.checkpoint_publication_v1(%s,NULL,1,'building',NULL,NULL)",
                      _uuid7(26102))
            cursor.execute("SELECT kb_control.claim_publications_v1(%s)", (_uuid7(26301),))
            first = cursor.fetchall()
            assert len(first) == 1
            with pytest.raises(pg18.driver.Error, match="publication_lease_lost"), connection.transaction():
                _read(cursor, "SELECT kb_control.checkpoint_publication_v1(%s,%s,NULL,'building',NULL,NULL)",
                      first[0][0]["publication"]["publication_ref"], _uuid7(26301))
            cursor.execute("SELECT kb_control.claim_publications_v1(%s)", (_uuid7(26302),))
            second = cursor.fetchall()
            assert len(second) == 1
            assert {first[0][0]["publication"]["space_ref"], second[0][0]["publication"]["space_ref"]} == {
                first_space, second_space,
            }

        command = _uuid7(26303)
        pids: Queue[int] = Queue()

        def competing_stop() -> None:
            with pg18.connect("control") as other, other.cursor() as cursor:
                cursor.execute("SET LOCAL statement_timeout='4s'")
                pids.put(other.info.backend_pid)
                _read(cursor, "SELECT kb_control.publication_action_v1(%s,'stop',1,%s,%s::jsonb)",
                      _uuid7(26202), command, _authority(organization="second-publication-org"))

        with ThreadPoolExecutor(max_workers=1) as executor:
            with pg18.connect("control") as connection, connection.cursor() as cursor:
                stopped = _read(cursor, "SELECT kb_control.publication_action_v1(%s,'stop',1,%s,%s::jsonb)",
                                _uuid7(26102), command, _authority())
                assert stopped["stop_requested"]
                future = executor.submit(competing_stop)
                pid = pids.get(timeout=3)
                deadline = time.monotonic() + 3
                while connection.info.backend_pid not in _read(cursor, "SELECT pg_catalog.pg_blocking_pids(%s)", pid):
                    assert time.monotonic() < deadline, "跨发布动作未等待同一请求引用"
                    time.sleep(0.01)
                assert not future.done()
            with pytest.raises(pg18.driver.errors.RaiseException, match="operation_request_conflict"):
                future.result(timeout=4)

        with pg18.connect("control") as connection, connection.cursor() as cursor:
            assert _read(cursor, "SELECT kb_control.publication_action_v1(%s,'stop',1,%s,%s::jsonb)",
                         _uuid7(26102), command, _authority())["stop_requested"]
            untouched = _read(cursor, "SELECT kb_control.read_publication_v1(%s,%s::jsonb)",
                              second_space, _authority(organization="second-publication-org"))
            assert not untouched["stop_requested"] and int(untouched["revision"]) == 1


def test_candidate_integrity_blocker_requires_reconfirmation(pg18: _Pg18Harness) -> None:
    """缺失或不一致的候选不能用普通重试绕过重新核对。"""
    with pg18.connect() as connection, connection.transaction(force_rollback=True), connection.cursor() as cursor:
        space, snapshot = _publication_input(cursor, 26300)
        reference, lease = _uuid7(26302), _uuid7(26303)
        _start(cursor, reference, space, snapshot)
        _read(cursor, "SELECT kb_control.claim_publications_v1(%s)", lease)
        _read(cursor, "SELECT kb_control.checkpoint_publication_v1(%s,%s,1,'blocked',%s,NULL)",
              reference, lease, "publication_candidate_missing")
        run = _read(cursor, "SELECT kb_control.read_publication_v1(%s,%s::jsonb)", space, _authority())
        assert run["actions"] == ["reconfirm", "stop"]
        with pytest.raises(pg18.driver.Error, match="publication_action_unavailable"), connection.transaction():
            _read(cursor, "SELECT kb_control.publication_action_v1(%s,'retry',%s,%s,%s::jsonb)",
                  reference, int(run["revision"]), _uuid7(26304), _authority())


def _insert_additional_source(cursor: Any, space: str, number: int) -> str:
    """为现有空间登记另一份已分析的合成资料，返回其独立版本身份。"""
    source, version, package, obj, lineage = (_uuid7(number + offset) for offset in range(5))
    operation = _uuid7(number + 5)
    document: dict[str, list[dict[str, str | None]]] = {"lineage_declarations": [{
        "space_ref": space, "source_ref": source, "source_lineage_ref": lineage,
        "source_version_ref": version, "relation_kind": "initial", "previous_source_version_ref": None,
        "effective_at": "2020-01-01T00:00:00Z",
    }], "objects": [{"source_object_ref": obj, "source_version_ref": version}]}
    digest = hashlib.sha256(canonical_json_bytes_v1(document)).digest()
    manifest = canonical_json_bytes_v1({**document, "manifest_digest": "sha256:" + digest.hex()})
    cursor.execute("SET LOCAL ROLE kb_control_owner")
    cursor.execute(
        "INSERT INTO kb_control.operation(operation_ref,space_ref,command_type,request_digest,caller_uid,"
        "state,result_digest,completed_at,accepted_authority) "
        "VALUES(%s,%s,'source.recycle.v1',%s,10020,'succeeded',%s,clock_timestamp(),%s::jsonb)",
        (operation, space, _digest(f"additional-request-{number}"), _digest(f"additional-result-{number}"),
         _authority()),
    )
    cursor.execute("SET LOCAL ROLE kb_catalog_owner")
    cursor.execute(
        "INSERT INTO kb_catalog.import_package(space_ref,import_package_ref,manifest_canonical_bytes,"
        "manifest_digest,"
        "producer_identity_source,producer_ref,object_count,total_size_bytes,state,processing_revision,"
        "terminal_failure_codes,finished_at,terminal_operation_ref) "
        "VALUES(%s,%s,%s,%s,'workbench','integration-deletion',1,1,'accepted',1,ARRAY[]::text[],now(),%s)",
        (space, package, manifest, digest, operation),
    )
    cursor.execute(
        "INSERT INTO kb_catalog.source(space_ref,source_ref,source_label,classification,access_state,"
        "current_source_version_ref,created_operation_ref,owner_identity_source,owner_ref) "
        "VALUES(%s,%s,'additional document','internal','readable',%s,%s,'workbench','integration-deletion')",
        (space, source, version, operation),
    )
    cursor.execute(
        "INSERT INTO kb_catalog.source_version(space_ref,source_version_ref,source_ref,import_package_ref,"
        "version_label,source_lineage_ref,source_version_digest) VALUES(%s,%s,%s,%s,'v1',%s,%s)",
        (space, version, source, package, lineage, _digest(f"additional-{number}")),
    )
    cursor.execute(
        "INSERT INTO kb_catalog.source_object(space_ref,source_object_ref,source_version_ref,relative_path,"
        "media_type,size_bytes,object_digest,content_object_ref,directory_acl_policy_ref,"
        "directory_acl_policy_version) "
        "SELECT space_ref,%s,%s,'additional.pdf',media_type,size_bytes,object_digest,content_object_ref,"
        "directory_acl_policy_ref,directory_acl_policy_version FROM kb_catalog.source_object "
        "WHERE space_ref=%s AND source_object_ref=%s",
        (obj, version, space, _uuid7(103)),
    )
    return version


def test_publication_snapshot_detects_source_scope_change_in_bulk_read(pg18: _Pg18Harness) -> None:
    """后到版本留给下次预检。已确认版本的归属和 ACL 变化仍阻断发布。"""
    with pg18.connect() as connection, connection.transaction(force_rollback=True), connection.cursor() as cursor:
        space, snapshot = _publication_input(cursor, 26310, ("supplements",))
        reference = _uuid7(26312)
        run = _start(cursor, reference, space, snapshot)
        late = _insert_additional_source(cursor, space, 26320)
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        _read(cursor, "SELECT kb_control.require_publication_snapshot_v1(%s)", reference)
        fixed = {item["source_version_ref"] for item in run["snapshot"]["sources"]}
        fresh = _snapshot(cursor, space, _authority())
        assert {item["source_version_ref"] for item in fresh["sources"]} == fixed | {late}
        assert late not in fixed
        cursor.execute("SET LOCAL ROLE kb_catalog_owner")
        cursor.execute(
            "UPDATE kb_catalog.source SET current_source_version_ref=%s "
            "WHERE space_ref=%s AND current_source_version_ref NOT IN (%s,%s)",
            (_uuid7(101), space, _uuid7(101), late),
        )
        assert cursor.rowcount == 1
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        _read(cursor, "SELECT kb_control.require_publication_snapshot_v1(%s)", reference)
        cursor.execute(
            "INSERT INTO kb_control.acl_policy(schema_version,space_ref,acl_policy_ref,policy_version,policy_kind,"
            "effective_at,canonical_digest) VALUES(1,%s,%s,2,'restricted','2020-01-01T00:00:00Z',%s)",
            (space, _uuid7(108), _digest("changed-publication-acl")),
        )
        for statement in (
            "UPDATE kb_catalog.source SET owner_ref='changed-owner' WHERE space_ref=%s",
            "UPDATE kb_catalog.source_object SET directory_acl_policy_version=2 WHERE space_ref=%s",
        ):
            with pytest.raises(pg18.driver.Error, match="publication_snapshot_changed"), connection.transaction():
                cursor.execute("SET LOCAL ROLE kb_catalog_owner")
                cursor.execute(statement, (space,))
                cursor.execute("SET LOCAL ROLE kb_control_owner")
                _read(cursor, "SELECT kb_control.require_publication_snapshot_v1(%s)", reference)


def test_large_space_can_exclude_versions_without_losing_unseen_sources(pg18: _Pg18Harness) -> None:
    """超过构建上限时可逐步排除；重新预检必须发现原来位于截断范围之外的资料。"""
    with pg18.connect() as connection, connection.transaction(force_rollback=True), connection.cursor() as cursor:
        cursor.execute("SET LOCAL statement_timeout='5s'")
        space, _ = _publication_input(cursor, 26400, ("supplements",) * 999, expect_ready=False)
        additional = [_insert_additional_source(cursor, space, number) for number in (28000, 28010)]
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        initial = _snapshot(cursor, space, _authority())
        assert len(initial["sources"]) == 1001 and "publication_capacity_exceeded" in initial["blockers"]
        excluded = [item["source_version_ref"] for item in initial["sources"][:401]]
        selection = {"mode": "all", "included_version_refs": [], "excluded_version_refs": excluded,
                     "remove_exception_refs": [], "conflicts": []}
        _read(cursor, "SELECT kb_control.publication_draft_v1(%s,%s::jsonb,0,%s::jsonb)",
              space, _authority(), json.dumps(selection))
        fresh = _snapshot(cursor, space, _authority())
        assert len(fresh["sources"]) == 601 and len(fresh["excluded_sources"]) == 401
        assert set(additional) <= {item["source_version_ref"] for item in fresh["sources"]}
        assert fresh["blockers"] == []

        # 在另一合法导入包中再加入 999 个版本，验证无需保存超过千项的排除列表。
        source, package, first_object = _uuid7(28010), _uuid7(28012), _uuid7(28013)
        more_versions = [_uuid7(40000 + index) for index in range(999)]
        document: dict[str, list[dict[str, str | None]]] = {"lineage_declarations": [{
            "space_ref": space, "source_ref": source, "source_lineage_ref": _uuid7(28014),
            "source_version_ref": additional[-1], "relation_kind": "initial", "previous_source_version_ref": None,
            "effective_at": "2020-01-01T00:00:00Z",
        }], "objects": [{"source_object_ref": first_object, "source_version_ref": additional[-1]}]}
        cursor.execute("SET LOCAL ROLE kb_catalog_owner")
        previous = additional[-1]
        for index, version in enumerate(more_versions):
            obj, lineage = _uuid7(50000 + index), _uuid7(60000 + index)
            document["lineage_declarations"].append({
                "space_ref": space, "source_ref": source, "source_lineage_ref": lineage,
                "source_version_ref": version, "relation_kind": "supplements",
                "previous_source_version_ref": previous, "effective_at": "2020-01-01T00:00:00Z",
            })
            document["objects"].append({"source_object_ref": obj, "source_version_ref": version})
            cursor.execute(
                "INSERT INTO kb_catalog.source_version(space_ref,source_version_ref,source_ref,import_package_ref,"
                "version_label,source_lineage_ref,source_version_digest) VALUES(%s,%s,%s,%s,%s,%s,%s)",
                (space, version, source, package, f"extra-{index}", lineage, _digest(f"extra-{index}")),
            )
            cursor.execute(
                "INSERT INTO kb_catalog.source_object(space_ref,source_object_ref,source_version_ref,relative_path,"
                "media_type,size_bytes,object_digest,content_object_ref,directory_acl_policy_ref,"
                "directory_acl_policy_version) SELECT space_ref,%s,%s,%s,media_type,size_bytes,object_digest,"
                "content_object_ref,directory_acl_policy_ref,directory_acl_policy_version "
                "FROM kb_catalog.source_object "
                "WHERE space_ref=%s AND source_object_ref=%s",
                (obj, version, f"extra-{index}.pdf", space, first_object),
            )
            previous = version
        digest = hashlib.sha256(canonical_json_bytes_v1(document)).digest()
        manifest = canonical_json_bytes_v1({**document, "manifest_digest": "sha256:" + digest.hex()})
        cursor.execute("UPDATE kb_catalog.import_package SET manifest_canonical_bytes=%s,manifest_digest=%s,"
                       "object_count=1000,total_size_bytes=1000 WHERE space_ref=%s AND import_package_ref=%s",
                       (manifest, digest, space, package))
        cursor.execute("UPDATE kb_catalog.source SET current_source_version_ref=%s "
                       "WHERE space_ref=%s AND source_ref=%s",
                       (more_versions[-1], space, source))
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        page = _read(cursor, "SELECT kb_control.publication_source_page_v1(%s,%s::jsonb,%s)",
                     space, _authority(), more_versions[949])
        assert page["total"] == 2001 and len(page["items"]) == 25 and page["next_after_ref"]
        assert page["items"][0]["source_version_ref"] == more_versions[950]
        chosen = sorted([additional[0], more_versions[-1]])
        selection = {"mode": "selected", "included_version_refs": chosen, "excluded_version_refs": [],
                     "remove_exception_refs": [], "conflicts": []}
        _read(cursor, "SELECT kb_control.publication_draft_v1(%s,%s::jsonb,1,%s::jsonb)",
              space, _authority(), json.dumps(selection))
        fresh = _snapshot(cursor, space, _authority())
        assert fresh["blockers"] == []
        assert [item["source_version_ref"] for item in fresh["sources"]] == chosen
        run = _start(cursor, _uuid7(26402), space, fresh)
        selected = {item["source_version_ref"] for item in run["snapshot"]["sources"]}
        assert selected == {
            item["source_version_ref"] for item in fresh["sources"]
        }
        lease = _uuid7(26403)
        _read(cursor, "SELECT kb_control.claim_publications_v1(%s)", lease)
        remaining = _read(cursor, "SELECT kb_control.publication_remaining_usage_v1(%s,%s,1)",
                          run["publication_ref"], lease)
        assert set(remaining) == selected


def _start(cursor: Any, reference: str, space: str, snapshot: dict[str, Any], authority: str | None = None) -> Any:
    """经真实首次确认固定服务端范围，不直接插入发布状态。"""
    return _read(
        cursor,
        "SELECT kb_control.start_publication_v1(%s,%s,%s,%s,%s::jsonb,10020)",
        reference,
        space,
        snapshot["snapshot_digest"],
        int(snapshot["draft_revision"]),
        authority or _authority(),
    )


@pytest.mark.parametrize("analysis_pg_seed", ["2099-01-01T00:00:00.000000Z"], indirect=True)
@pytest.mark.parametrize("active", [False, True], ids=["ready-only", "active"])
def test_publication_fixes_only_the_active_sealed_base(
    pg18: _Pg18Harness, analysis_pg_seed: dict[str, Any], active: bool,
) -> None:
    """完整受理发布子构建，并核对签发器收到的只读基准与同事务活动代际一致。"""
    seed = analysis_pg_seed
    space = seed["space"]
    authority = _authority(organization=seed["scope"]["organization_context_ref"])
    profile = _digest("publication-compatible")
    reference, lease, build = (_uuid7(i) for i in (62810, 62811, 62812))
    with pg18.connect() as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute("UPDATE kb_control.build_attempt SET vector_profile_digest=%s WHERE attempt_ref=%s",
                       (profile, seed["attempt"]))
        if active:
            cursor.execute("UPDATE kb_control.knowledge_version SET state='active',activated_at=clock_timestamp() "
                           "WHERE knowledge_version_ref=%s", (seed["version"],))
            cursor.execute("UPDATE kb_control.space_registry SET active_knowledge_version_ref=%s WHERE space_ref=%s",
                           (seed["version"], space))
    with pg18.connect("control") as connection, connection.cursor() as cursor:
        snapshot = _snapshot(cursor, space, authority)
        _start(cursor, reference, space, snapshot, authority)
        _read(cursor, "SELECT kb_control.claim_publications_v1(%s)", lease)
        payload = {"build_scope": "space", "source_governance_review": [
            {"source_version_ref": source["source_version_ref"], "conflict_group_ref": source["conflict_group_ref"]}
            for source in snapshot["sources"]
        ]}
        request = canonical_json_bytes_v1({"schema_version": 1, "space_ref": space, "operation_ref": build,
            "expected_access_revision": snapshot["access_revision"], "command_type": "knowledge_version.build.v1",
            "payload": payload})
        _read(cursor, "SELECT kb_control.prepare_publication_step_v1(%s,%s,1,'build',%s)", reference, lease, request)
        result = _apply_command(cursor, operation_ref=build, space_ref=space, command_type="knowledge_version.build.v1",
            request_digest=hashlib.sha256(request).digest(), expected_access_revision=int(snapshot["access_revision"]),
            payload=payload, build_request_canonical_bytes=request, vector_profile_digest=profile,
            authority=json.loads(authority))
        assert result[1] == "running"
    with pg18.connect() as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        expected = seed["collection"] if active else None
        assert _read(cursor, "SELECT reuse_base->>'collection_ref' FROM kb_control.build_attempt "
                     "WHERE created_operation_ref=%s", build) == expected
        assert _read(cursor, "SELECT payload->>'reuse_collection_ref' FROM kb_control.outbox WHERE operation_ref=%s "
                     "AND payload->>'action_code'='writer_credential_issue'", build) == expected

        cursor.execute("SELECT attempt_ref::text,knowledge_version_ref::text FROM kb_control.build_attempt "
                       "WHERE created_operation_ref=%s", (build,))
        attempt, version = cursor.fetchone()
        cursor.execute("UPDATE kb_control.outbox SET state='succeeded',completed_at=clock_timestamp() "
                       "WHERE operation_ref=%s AND payload->>'action_code'='writer_credential_issue' "
                       "AND payload->'prepare_collection'='true'::jsonb", (build,))
        assert cursor.rowcount == 1
    worker = _uuid7(62813)
    with pg18.connect("import_build") as connection, connection.cursor() as cursor:
        assert _read(cursor, "SELECT result_worker_start_ref::text FROM kb_control.claim_build_attempt("
                     "'claim_or_heartbeat',NULL,%s,%s,%s,1,NULL)", space, attempt, worker) == worker
    with pg18.connect("import_build") as connection, connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        cursor.execute("SELECT origin_point_ref::text,base_point_ref::text,published_ref::text "
                       "FROM kb_control.read_sealed_file_points_v1(%s,%s,%s,%s,NULL,NULL)",
                       (build, attempt, worker, profile))
        points = cursor.fetchall()
    assert {origin for origin, _, _ in points} == (set(seed["units"]) if active else set())
    if points:
        assert all(origin == prior and published != origin for origin, prior, published in points)
        # 向量真实性由真实 Qdrant 验收；此处只核对同一工作器的提交、幂等和身份冲突。
        receipts = {origin: _digest(published).hex() for origin, _, published in points}
        commit = {"phase": "append_file_receipts", "commit_kind": "build", "attempt_ref": attempt,
                  "knowledge_version_ref": version, "space_ref": space, "worker_start_ref": worker,
                  "file_points": receipts}
        with pg18.connect("import_build") as connection, connection.cursor() as cursor:
            sql = "SELECT reuse_summary FROM kb_control.complete_build_attempt(%s::jsonb,true,NULL)"
            for _ in range(2):
                assert _read(cursor, sql, json.dumps(commit))["reused"] == len(points)
            with pytest.raises(pg18.driver.Error, match="build_file_receipt_mismatch"), connection.transaction():
                _read(cursor, sql, json.dumps(commit | {"file_points": {points[0][0]: _digest("changed").hex()}}))


@contextmanager
def _committed_publication_input(
    pg18: _Pg18Harness,
    number: int,
    relations: tuple[str, ...] = (),
    *, organization: str = "publication-org",
) -> Iterator[tuple[str, dict[str, Any]]]:
    """先提交合成资料，再由真实 control 登录验证授权；退出只清理本空间夹具。"""
    with pg18.connect() as connection, connection.cursor() as cursor:
        space, snapshot = _publication_input(cursor, number, relations, organization=organization)
    registered = _RegisteredSpace(_uuid7(number), space, organization, _digest(f"publication-{number}"))
    try:
        yield space, snapshot
    finally:
        if relations:
            _delete_pending_use_chain(
                pg18, registered, (_uuid7(101), *(_uuid7(9200 + index) for index in range(len(relations))))
            )
        else:
            _delete_deletion_document(pg18, registered, expected_rows=1)
        _delete_registered_space(pg18, registered.operation_ref)


def test_publication_preflight_reads_one_snapshot_during_concurrent_edits(
    pg18: _Pg18Harness, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """草稿与空间规则同时提交时，预检不能混用两次提交前后的状态。"""
    bind_test_connections(monkeypatch, pg18)
    repository = PostgresPublicationRepositoryV1()
    authority = ManagementAccessContextV1.from_object(json.loads(_authority()))
    with _committed_publication_input(pg18, 25200) as (space, initial):
        with ThreadPoolExecutor(max_workers=1) as executor, pg18.connect() as writer, writer.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            cursor.execute("LOCK TABLE kb_control.publication_draft IN ACCESS EXCLUSIVE MODE")
            future = executor.submit(lambda: asyncio.run(repository.preflight(space, authority)))
            deadline = time.monotonic() + 3
            while not _read(cursor, "SELECT EXISTS(SELECT 1 FROM pg_catalog.pg_locks WHERE "
                            "relation='kb_control.publication_draft'::regclass AND mode='AccessShareLock' "
                            "AND NOT granted)"):
                assert not future.done(), "预检未等待测试事务持有的草稿表锁"
                assert time.monotonic() < deadline, "预检未到达草稿读取边界"
                time.sleep(0.01)
            terms = SourceUseTermsV1(
                "更新后的规则", "本空间的合成资料", "owner_permission", "模拟授权证据", None,
                "2020-01-01T00:00:00.000000Z", None,
            )
            _apply_command(
                cursor,
                operation_ref=_uuid7(25202),
                space_ref=space,
                command_type="space.usage_rule.set.v1",
                request_digest=_digest("concurrent-publication-rule"),
                expected_access_revision=int(initial["access_revision"]),
                payload=SpaceUsageRuleSetPayloadV1(
                    "publication-administrator", int(initial["rule_revision"]), terms,
                    operator_identity_source="workbench",
                ).to_canonical_object(),
                authority=json.loads(_authority()),
            )
            selection = {"mode": "all", "included_version_refs": [], "excluded_version_refs": [],
                         "conflicts": [], "remove_exception_refs": []}
            _read(cursor, "SELECT kb_control.publication_draft_v1(%s,%s::jsonb,0,%s::jsonb)",
                  space, _authority(), json.dumps(selection))
            writer.commit()
            before = future.result(timeout=5).snapshot
        after = asyncio.run(repository.preflight(space, authority)).snapshot
        assert (before.rule_revision, before.draft_revision) == (initial["rule_revision"], "0")
        assert (after.rule_revision, after.draft_revision) == (str(int(initial["rule_revision"]) + 1), "1")


def test_publication_fixed_policy_idempotency_space_exclusion_and_stop(pg18: _Pg18Harness) -> None:
    """跨入口同引用先判冲突；同空间复用原流程和策略，停止释放占用后才允许新发布。"""
    with _committed_publication_input(pg18, 25100) as (space, snapshot):
        reference = _uuid7(25102)
        preparation = EvaluationPreparationRequestV1(
            operation_ref=reference, space_ref=space, dataset_ref=_uuid7(25109),
            organization_context_ref="publication-org", created_by="publication-administrator",
            created_by_identity_source="workbench", predecessor_digest=None,
            source_version_refs=tuple(sorted(item["source_version_ref"] for item in snapshot["sources"])),
            data_basis="synthetic",
        )
        pids: Queue[int] = Queue()

        def compete(prepare: bool) -> None:
            with pg18.connect("control") as other, other.cursor() as cursor:
                cursor.execute("SET LOCAL statement_timeout='4s'")
                pids.put(other.info.backend_pid)
                if prepare:
                    cursor.execute("SELECT kb_control.accept_evaluation_preparation_v1(%s,10020,%s::jsonb)",
                                   (preparation.canonical_bytes, _authority()))
                else:
                    _apply_command(cursor, operation_ref=reference, space_ref=space, command_type="space.close.v1",
                        request_digest=_digest("conflicting-publication-command"),
                        expected_access_revision=int(snapshot["access_revision"]), payload={},
                        authority=json.loads(_authority()))

        with ThreadPoolExecutor(max_workers=2) as executor:
            with pg18.connect("control") as first, first.cursor() as cursor:
                with pytest.raises(pg18.driver.Error, match="publication_snapshot_changed"), first.transaction():
                    _read(cursor, "SELECT kb_control.start_publication_v1(%s,%s,%s,NULL,%s::jsonb,10020)",
                          reference, space, snapshot["snapshot_digest"], _authority())
                run = _start(cursor, reference, space, snapshot)
                futures = (executor.submit(compete, False), executor.submit(compete, True))
                deadline = time.monotonic() + 3
                waiting = {pids.get(timeout=max(0.01, deadline - time.monotonic())) for _ in futures}
                while waiting:
                    waiting = {pid for pid in waiting if first.info.backend_pid not in
                               _read(cursor, "SELECT pg_catalog.pg_blocking_pids(%s)", pid)}
                    assert time.monotonic() < deadline, "竞争入口未共同等待原受理事务"
                    if waiting:
                        time.sleep(0.01)
                assert not any(future.done() for future in futures)
            for future, reason in zip(futures, ("request_digest_conflict", "operation_request_conflict"), strict=True):
                with pytest.raises(pg18.driver.errors.RaiseException, match=reason):
                    future.result(timeout=4)

        with (
            pg18.connect("control") as connection,
            connection.transaction(force_rollback=True), connection.cursor() as cursor,
        ):
            assert not run["require_second_confirmation"]
            assert _start(cursor, reference, space, snapshot)["publication_ref"] == reference
            assert (
                _start(cursor, _uuid7(25103), space, snapshot, _authority("another-admin"))["publication_ref"]
                == reference
            )
            _read(cursor, "SELECT kb_control.publication_policy_v1(%s,%s::jsonb,0,true)", space, _authority())
            assert not _read(cursor, "SELECT kb_control.read_publication_v1(%s,%s::jsonb)", space, _authority())[
                "require_second_confirmation"
            ]
            lease = _uuid7(25104)
            claim = _read(cursor, "SELECT kb_control.claim_publications_v1(%s)", lease)
            assert claim["publication"]["publication_ref"] == reference
            cursor.execute("SELECT kb_control.claim_publications_v1(%s)", (_uuid7(25105),))
            assert cursor.fetchall() == []
            stopped = _read(
                cursor,
                "SELECT kb_control.publication_action_v1(%s,'stop',1,%s,%s::jsonb)",
                reference,
                _uuid7(25106),
                _authority("another-admin"),
            )
            assert stopped["phase"] == "stopping"
            with pytest.raises(pg18.driver.Error, match="publication_lease_lost"), connection.transaction():
                _read(cursor, "SELECT kb_control.checkpoint_publication_v1(%s,%s,1,'building',NULL,NULL)",
                      reference, lease)
            claim = _read(cursor, "SELECT kb_control.claim_publications_v1(%s)", _uuid7(25107))
            _read(
                cursor,
                "SELECT kb_control.checkpoint_publication_v1(%s,%s,%s,'stopped',NULL,NULL)",
                reference,
                claim["lease_ref"],
                int(claim["publication"]["revision"]),
            )
            assert _read(cursor, "SELECT kb_control.read_publication_v1(%s,%s::jsonb)", space, _authority()) is None
            fresh = _snapshot(cursor, space, _authority())
            assert _start(cursor, _uuid7(25108), space, fresh)["require_second_confirmation"]


@pytest.mark.parametrize("stop_before_accept", [False, True])
def test_publication_prepared_request_survives_lost_response_and_stop_boundary(
    pg18: _Pg18Harness, stop_before_accept: bool
) -> None:
    """准备重放恢复原请求；停止已提交时拒绝新受理，已受理使用确认保持真实结果。"""
    with (
        _committed_publication_input(pg18, 25200) as (space, snapshot),
        pg18.connect("control") as connection,
        connection.transaction(force_rollback=True),
        connection.cursor() as cursor,
    ):
        reference = _uuid7(25202)
        _start(cursor, reference, space, snapshot)
        claim = _read(cursor, "SELECT kb_control.claim_publications_v1(%s)", _uuid7(25203))
        request = publication_usage_batch_v1(
            decode_publication_record_v1(PublicationSnapshotV1, snapshot),
            (snapshot["sources"][0]["source_version_ref"],),
            operation_ref=_uuid7(25204),
            access_revision=int(snapshot["access_revision"]),
            authority=ManagementAccessContextV1.from_object(json.loads(_authority())),
        )
        assert request is not None
        prepared = bytes(
            _read(
                cursor,
                "SELECT kb_control.prepare_publication_step_v1(%s,%s,1,'usage',%s)",
                reference,
                claim["lease_ref"],
                request.canonical_bytes,
            )
        )
        changed = json.loads(prepared)
        changed["operation_ref"] = _uuid7(25205)
        assert (
            bytes(
                _read(
                    cursor,
                    "SELECT kb_control.prepare_publication_step_v1(%s,%s,1,'usage',%s)",
                    reference,
                    claim["lease_ref"],
                    canonical_json_bytes_v1(changed),
                )
            )
            == prepared
        )
        if stop_before_accept:
            # 仅准备了子操作时仍须退避；回滚这个观测以沿原租约检查停止边界。
            with connection.transaction(force_rollback=True):
                _read(cursor, "SELECT kb_control.checkpoint_publication_v1(%s,%s,1,'confirming_usage',NULL,NULL)",
                      reference, claim["lease_ref"])
                cursor.execute("SELECT kb_control.claim_publications_v1(%s)", (_uuid7(25207),))
                assert cursor.fetchall() == []
            _read(
                cursor,
                "SELECT kb_control.publication_action_v1(%s,'stop',1,%s,%s::jsonb)",
                reference,
                _uuid7(25206),
                _authority(),
            )

        def accept() -> Sequence[object]:
            """与生产受理相同的命令函数，在当前事务完成子身份和父停止核验。"""
            return _apply_command(
                cursor,
                operation_ref=request.operation_ref,
                space_ref=space,
                command_type=request.command_type.value,
                request_digest=request.request_digest,
                expected_access_revision=request.expected_access_revision,
                payload=request.payload.to_canonical_object(),
                authority=json.loads(_authority()),
            )

        if stop_before_accept:
            with pytest.raises(pg18.driver.Error, match="publication_stopped"), connection.transaction():
                accept()
        else:
            assert accept()[1] == "succeeded"
            assert accept()[1] == "succeeded"
            assert (
                _read(
                    cursor, "SELECT kb_control.publication_remaining_usage_v1(%s,%s,1)", reference, claim["lease_ref"]
                )
                == []
            )
            _read(cursor, "SELECT kb_control.checkpoint_publication_v1(%s,%s,1,'confirming_usage',NULL,NULL)",
                  reference, claim["lease_ref"])
            following = _read(cursor, "SELECT kb_control.claim_publications_v1(%s)", _uuid7(25207))
            assert following["publication"]["publication_ref"] == reference
            _read(
                cursor,
                "SELECT kb_control.publication_action_v1(%s,'stop',1,%s,%s::jsonb)",
                reference,
                _uuid7(25206),
                _authority(),
            )
            assert accept()[1] == "succeeded"
            current = _read(cursor, "SELECT kb_control.read_publication_v1(%s,%s::jsonb)", space, _authority())
            assert len(current["steps"]) == 1 and current["steps"][0]["state"] == "succeeded"


def test_publication_snapshot_change_requires_explicit_new_confirmation(pg18: _Pg18Harness) -> None:
    """使用规则变化阻断原范围；重新确认保留第一份策略与不可变确认历史。"""
    with pg18.connect() as connection, connection.transaction(force_rollback=True), connection.cursor() as cursor:
        space, snapshot = _publication_input(cursor, 25300)
        version = snapshot["sources"][0]["source_version_ref"]
        terms = SourceUseTermsV1("首次例外", "测试范围", "owner_permission", "授权", None,
                                 "2020-01-01T00:00:00.000000Z", None)
        _read(cursor, "SELECT kb_control.publication_draft_exception_v1(%s,%s::jsonb,%s,0,%s::jsonb)",
              space, _authority(), version, json.dumps(terms.to_canonical_object()))
        snapshot = _snapshot(cursor, space, _authority())
        reference = _uuid7(25302)
        _start(cursor, reference, space, snapshot)
        _read(cursor, "SELECT kb_control.publication_policy_v1(%s,%s::jsonb,0,true)", space, _authority())
        # 使用真实控制命令修改规则，不伪造发布或子操作完成状态。
        _apply_command(
            cursor,
            operation_ref=_uuid7(25303),
            space_ref=space,
            command_type="space.usage_rule.set.v1",
            request_digest=_digest("rule-changed"),
            expected_access_revision=int(snapshot["access_revision"]),
            payload=SpaceUsageRuleSetPayloadV1(
                "publication-administrator",
                1,
                SourceUseTermsV1(
                    "新规则",
                    "新范围",
                    "owner_permission",
                    "已修订的模拟依据",
                    None,
                    "2020-01-01T00:00:00.000000Z",
                    None,
                ),
                operator_identity_source="workbench",
            ).to_canonical_object(),
            authority=json.loads(_authority()),
        )
        claim = _read(cursor, "SELECT kb_control.claim_publications_v1(%s)", _uuid7(25304))
        with pytest.raises(pg18.driver.Error, match="publication_snapshot_changed"), connection.transaction():
            _read(cursor, "SELECT kb_control.require_publication_snapshot_v1(%s)", reference)
        _read(
            cursor,
            "SELECT kb_control.checkpoint_publication_v1(%s,%s,1,'blocked','publication_snapshot_changed',NULL)",
            reference,
            claim["lease_ref"],
        )
        _read(cursor, "SELECT kb_control.publication_draft_exception_v1(%s,%s::jsonb,%s,1,%s::jsonb)",
              space, _authority(), version, json.dumps({**terms.to_canonical_object(), "title": "重新确认例外"}))
        fresh = _snapshot(cursor, space, _authority())
        run = _read(
            cursor,
            "SELECT kb_control.publication_action_v1(%s,'reconfirm',2,%s,%s::jsonb,%s,2)",
            reference,
            _uuid7(25305),
            _authority(),
            fresh["snapshot_digest"],
        )
        assert run["confirmation_revision"] == 2 and not run["require_second_confirmation"]
        assert run["snapshot"]["rule_revision"] == "2"
        cursor.execute("SELECT confirmation_revision,terms->>'title' "
                       "FROM kb_control.publication_confirmation_exception "
                       "WHERE publication_ref=%s ORDER BY confirmation_revision", (reference,))
        assert cursor.fetchall() == [(1, "首次例外"), (2, "重新确认例外")]
        assert (
            _read(
                cursor, "SELECT count(*) FROM kb_control.publication_confirmation WHERE publication_ref=%s", reference
            )
            == 2
        )


def test_publication_draft_policy_and_processing_use_real_authorized_queries(pg18: _Pg18Harness) -> None:
    """保存草稿不受理操作；策略与草稿分别进行修订检查，历史由服务端读取。"""
    with (
        pg18.connect("control") as connection,
        connection.transaction(force_rollback=True),
        connection.cursor() as cursor,
    ):
        registered = _register_space(
            cursor,
            operation_ref=_uuid7(25001),
            audience_kind="organization_private",
            organization_context_ref="publication-org",
            request_digest=_digest("publication-space"),
        )
        space, authority = registered.space_ref, _authority()
        policy = decode_publication_record_v1(
            PublicationPolicyV1,
            _read(cursor, "SELECT kb_control.publication_policy_v1(%s,%s::jsonb)", space, authority),
        )
        assert policy.revision == "0" and not policy.require_second_confirmation
        saved = decode_publication_record_v1(
            PublicationPolicyV1,
            _read(cursor, "SELECT kb_control.publication_policy_v1(%s,%s::jsonb,0,true)", space, authority),
        )
        assert saved.revision == "1" and saved.require_second_confirmation
        with pytest.raises(pg18.driver.Error, match="publication_revision_changed"), connection.transaction():
            _read(cursor, "SELECT kb_control.publication_policy_v1(%s,%s::jsonb,0,false)", space, authority)
        selection: dict[str, object] = {"mode": "all", "included_version_refs": [], "excluded_version_refs": [],
                                        "remove_exception_refs": [], "conflicts": []}
        with pytest.raises(pg18.driver.Error, match="publication_draft_invalid"), connection.transaction():
            _read(cursor, "SELECT kb_control.publication_draft_v1(%s,%s::jsonb,0,%s::jsonb)",
                  space, authority, json.dumps({**selection, "mode": None}))
        draft = decode_publication_record_v1(
            PublicationDraftV1,
            _read(
                cursor,
                "SELECT kb_control.publication_draft_v1(%s,%s::jsonb,0,%s::jsonb)",
                space,
                authority,
                json.dumps(selection),
            ),
        )
        assert draft.revision == "1" and draft.updated_at is not None
        other = decode_publication_record_v1(
            PublicationDraftV1,
            _read(cursor, "SELECT kb_control.publication_draft_v1(%s,%s::jsonb)", space, _authority("another-admin")),
        )
        assert other.revision == "0"
        snapshot = decode_publication_record_v1(
            PublicationSnapshotV1,
            _snapshot(cursor, space, authority),
        )
        assert snapshot.sources == () and "publication_sources_empty" in snapshot.blockers
        assert snapshot.policy == saved and snapshot.draft_revision == draft.revision
        assert _read(cursor, "SELECT kb_control.read_publication_v1(%s,%s::jsonb)", space, authority) is None
        active = decode_processing_page_v1(
            _read(cursor, "SELECT kb_control.read_processing_page_v1(%s,%s::jsonb,'active')", space, authority)
        )
        assert active.items == ()
        history = decode_processing_page_v1(
            _read(cursor, "SELECT kb_control.read_processing_page_v1(%s,%s::jsonb,'history')", space, authority)
        )
        assert [item.operation_ref for item in history.items] == [registered.operation_ref]
        for denied in (_authority(role="member"), _authority(organization="another-organization")):
            with pytest.raises(pg18.driver.Error, match="management_access_denied"), connection.transaction():
                _snapshot(cursor, space, denied)
            with pytest.raises(pg18.driver.Error, match="management_access_denied"), connection.transaction():
                _read(cursor, "SELECT kb_control.publication_source_page_v1(%s,%s::jsonb)", space, denied)


def test_publication_empty_scope_cannot_start_and_scope_filter_is_server_side(pg18: _Pg18Harness) -> None:
    """无可发布资料必须在首次受理前拒绝，不能留下占用空间的空流程。"""
    with (
        pg18.connect("control") as connection,
        connection.transaction(force_rollback=True),
        connection.cursor() as cursor,
    ):
        registered = _register_space(
            cursor,
            operation_ref=_uuid7(25002),
            audience_kind="organization_private",
            organization_context_ref="publication-org",
            request_digest=_digest("publication-empty"),
        )
        snapshot = _snapshot(cursor, registered.space_ref, _authority())
        with pytest.raises(pg18.driver.Error, match="publication_preflight_blocked"), connection.transaction():
            _read(
                cursor,
                "SELECT kb_control.start_publication_v1(%s,%s,%s,0,%s::jsonb,10020)",
                _uuid7(25003),
                registered.space_ref,
                snapshot["snapshot_digest"],
                _authority(),
            )
        assert (
            _read(cursor, "SELECT kb_control.read_publication_v1(%s,%s::jsonb)", registered.space_ref, _authority())
            is None
        )
        page = decode_processing_page_v1(
            _read(
                cursor,
                "SELECT kb_control.read_processing_page_v1(%s,%s::jsonb,'history','import_package.accept.v1')",
                registered.space_ref,
                _authority(),
            )
        )
        assert not page.items


@pytest.mark.parametrize("stop_first", [True, False])
def test_publication_stop_serializes_with_child_acceptance_in_two_connections(
    pg18: _Pg18Harness, stop_first: bool
) -> None:
    """真实连接证明停止与受理争用同一行锁；已受理批次不被撤回，未受理批次不能越过停止。"""
    with _committed_publication_input(pg18, 25500) as (space, raw):
        reference, lease = _uuid7(25502), _uuid7(25503)
        snapshot = decode_publication_record_v1(PublicationSnapshotV1, raw)
        request = publication_usage_batch_v1(
            snapshot,
            tuple(item.source_version_ref for item in snapshot.sources),
            operation_ref=_uuid7(25504),
            access_revision=int(raw["access_revision"]),
            authority=ManagementAccessContextV1.from_object(json.loads(_authority())),
        )
        assert request is not None
        with pg18.connect("control") as connection, connection.cursor() as cursor:
            _start(cursor, reference, space, raw)
            _read(cursor, "SELECT kb_control.claim_publications_v1(%s)", lease)
            _read(
                cursor,
                "SELECT kb_control.prepare_publication_step_v1(%s,%s,1,'usage',%s)",
                reference,
                lease,
                request.canonical_bytes,
            )

        def act(cursor: Any, stopping: bool) -> None:
            if stopping:
                _read(
                    cursor,
                    "SELECT kb_control.publication_action_v1(%s,'stop',1,%s,%s::jsonb)",
                    reference,
                    _uuid7(25505),
                    _authority(),
                )
            else:
                assert (
                    _apply_command(
                        cursor,
                        operation_ref=request.operation_ref,
                        space_ref=space,
                        command_type=request.command_type.value,
                        request_digest=request.request_digest,
                        expected_access_revision=request.expected_access_revision,
                        payload=request.payload.to_canonical_object(),
                        authority=json.loads(_authority()),
                    )[1]
                    == "succeeded"
                )

        pids: Queue[int] = Queue()

        def competing() -> None:
            with pg18.connect("control") as other, other.cursor() as cursor:
                cursor.execute("SET LOCAL statement_timeout='4s'")
                pids.put(other.info.backend_pid)
                act(cursor, not stop_first)

        with ThreadPoolExecutor(max_workers=1) as executor:
            with pg18.connect("control") as first, first.cursor() as cursor:
                act(cursor, stop_first)
                future = executor.submit(competing)
                pid = pids.get(timeout=3)
                deadline = time.monotonic() + 3
                while first.info.backend_pid not in _read(cursor, "SELECT pg_catalog.pg_blocking_pids(%s)", pid):
                    assert time.monotonic() < deadline, "竞争连接未阻塞于持久发布事务"
                    time.sleep(0.01)
                assert not future.done()
            if stop_first:
                with pytest.raises(pg18.driver.Error, match="publication_stopped"):
                    future.result(timeout=4)
            else:
                future.result(timeout=4)
        with pg18.connect("control") as connection, connection.cursor() as cursor:
            current = _read(cursor, "SELECT kb_control.read_publication_v1(%s,%s::jsonb)", space, _authority())
            assert current["stop_requested"] and len(current["steps"]) == 1
            assert current["steps"][0]["state"] == ("prepared" if stop_first else "succeeded")


def test_publication_fifty_one_versions_preserve_completed_batch_and_prepared_identity(pg18: _Pg18Harness) -> None:
    """51 个真实待确认版本分两批；第二批受理前异常不能丢失第一批或更换原请求身份。"""
    with (
        _committed_publication_input(pg18, 25400, ("supplements",) * 50) as (space, raw),
        pg18.connect("control") as connection,
        connection.transaction(force_rollback=True),
        connection.cursor() as cursor,
    ):
        reference = _uuid7(25402)
        _start(cursor, reference, space, raw)
        lease = _uuid7(25403)
        _read(cursor, "SELECT kb_control.claim_publications_v1(%s)", lease)
        snapshot = decode_publication_record_v1(PublicationSnapshotV1, raw)
        authority = ManagementAccessContextV1.from_object(json.loads(_authority()))
        completed: list[str] = []
        for batch, expected in enumerate((50, 1)):
            remaining = _read(cursor, "SELECT kb_control.publication_remaining_usage_v1(%s,%s,1)", reference, lease)
            assert len(remaining) == 51 - len(completed)
            assert set(remaining).isdisjoint(completed)
            revision = int(_snapshot(cursor, space, _authority())["access_revision"])
            request = publication_usage_batch_v1(
                snapshot,
                tuple(remaining),
                operation_ref=_uuid7(25404 + batch),
                access_revision=revision,
                authority=authority,
            )
            assert request is not None
            confirmations = request.payload.to_canonical_object()["confirmations"]
            assert isinstance(confirmations, list) and len(confirmations) == expected
            prepared = bytes(
                _read(
                    cursor,
                    "SELECT kb_control.prepare_publication_step_v1(%s,%s,1,'usage',%s)",
                    reference,
                    lease,
                    request.canonical_bytes,
                )
            )
            assert prepared == request.canonical_bytes
            if batch == 1:
                with pytest.raises(RuntimeError, match="simulated_process_exit"), connection.transaction():
                    _apply_command(
                        cursor,
                        operation_ref=request.operation_ref,
                        space_ref=space,
                        command_type=request.command_type.value,
                        request_digest=request.request_digest,
                        expected_access_revision=request.expected_access_revision,
                        payload=request.payload.to_canonical_object(),
                        authority=json.loads(_authority()),
                    )
                    raise RuntimeError("simulated_process_exit")
                duplicate = publication_usage_batch_v1(
                    snapshot,
                    tuple(remaining),
                    operation_ref=_uuid7(25409),
                    access_revision=revision,
                    authority=authority,
                )
                assert duplicate is not None
                assert (
                    bytes(
                        _read(
                            cursor,
                            "SELECT kb_control.prepare_publication_step_v1(%s,%s,1,'usage',%s)",
                            reference,
                            lease,
                            duplicate.canonical_bytes,
                        )
                    )
                    == prepared
                )
            for _ in range(2):
                accepted = _apply_command(
                    cursor,
                    operation_ref=request.operation_ref,
                    space_ref=space,
                    command_type=request.command_type.value,
                    request_digest=request.request_digest,
                    expected_access_revision=request.expected_access_revision,
                    payload=request.payload.to_canonical_object(),
                    authority=json.loads(_authority()),
                )
                assert accepted[1] == "succeeded"
            completed.extend(remaining[:expected])
        assert _read(cursor, "SELECT kb_control.publication_remaining_usage_v1(%s,%s,1)", reference, lease) == []
        run = _read(cursor, "SELECT kb_control.read_publication_v1(%s,%s::jsonb)", space, _authority())
        assert len(run["steps"]) == 2 and all(step["state"] == "succeeded" for step in run["steps"])
        assert len(completed) == 51


def test_large_exception_drafts_are_independent_and_frozen_for_batched_publication(pg18: _Pg18Harness) -> None:
    """超过 64 KiB 的多份例外逐项保存；确认后修改草稿不改变已冻结的分批命令。"""
    with (
        _committed_publication_input(pg18, 45000, ("supplements",) * 50) as (space, initial),
        pg18.connect("control") as connection,
        connection.transaction(force_rollback=True),
        connection.cursor() as cursor,
    ):
        versions = tuple(item["source_version_ref"] for item in initial["sources"])
        terms = SourceUseTermsV1("原始依据", "测试范围", "owner_permission", "x" * 2048, None,
                                 "2020-01-01T00:00:00.000000Z", None)
        encoded = json.dumps(terms.to_canonical_object())
        with pytest.raises(pg18.driver.Error, match="rights_terms_fields_invalid"), connection.transaction():
            _read(cursor, "SELECT kb_control.publication_draft_exception_v1(%s,%s::jsonb,%s,0,'{}'::jsonb)",
                  space, _authority(), versions[0])
        with pytest.raises(pg18.driver.Error, match="publication_draft_invalid"), connection.transaction():
            _read(cursor, "SELECT kb_control.publication_draft_exception_v1(%s,%s::jsonb,%s,0,%s::jsonb)",
                  space, _authority(), "01940000-0000-4000-8000-000000000001", encoded)
        for index, version in enumerate(versions):
            draft = _read(cursor, "SELECT kb_control.publication_draft_exception_v1(%s,%s::jsonb,%s,%s,%s::jsonb)",
                          space, _authority(), version, index, encoded)
        assert draft["revision"] == "51" and len(draft["selection"]["exceptions"]) == 51
        assert sum(len(encoded) for _ in versions) > 65536
        assert _read(cursor, "SELECT kb_control.publication_draft_exception_v1(%s,%s::jsonb,%s)",
                     space, _authority("another-admin"), versions[0]) is None
        with pytest.raises(pg18.driver.Error, match="management_access_denied"), connection.transaction():
            _read(cursor, "SELECT kb_control.publication_draft_exception_v1(%s,%s::jsonb,%s)",
                  space, _authority(organization="another-organization"), versions[0])
        with pytest.raises(pg18.driver.Error, match="publication_revision_changed"), connection.transaction():
            _read(cursor, "SELECT kb_control.publication_draft_exception_v1(%s,%s::jsonb,%s,0,%s::jsonb)",
                  space, _authority(), versions[0], encoded)
        snapshot_raw = _snapshot(cursor, space, _authority())
        assert snapshot_raw["blockers"] == []
        assert all(set(item) == {"source_version_ref", "terms_digest"}
                   for item in snapshot_raw["selection"]["exceptions"])
        snapshot = decode_publication_record_v1(PublicationSnapshotV1, snapshot_raw)
        reference, lease = _uuid7(45002), _uuid7(45003)
        _start(cursor, reference, space, snapshot_raw)
        changed = json.dumps({**terms.to_canonical_object(), "title": "确认后的新草稿"})
        _read(cursor, "SELECT kb_control.publication_draft_exception_v1(%s,%s::jsonb,%s,51,%s::jsonb)",
              space, _authority(), versions[0], changed)
        _read(cursor, "SELECT kb_control.claim_publications_v1(%s)", lease)
        authority = ManagementAccessContextV1.from_object(json.loads(_authority()))
        completed: list[str] = []
        for batch in range(3):
            remaining = _read(cursor, "SELECT kb_control.publication_remaining_usage_v1(%s,%s,1)", reference, lease)
            if not remaining:
                break
            frozen = decode_publication_record_v1(PublicationExceptionTermsV1, _read(
                cursor, "SELECT kb_control.publication_frozen_exceptions_v1(%s,%s,1,%s::uuid[])",
                reference, lease, remaining[:50],
            ))
            assert frozen.items[0].exception_terms == terms
            revision = int(_snapshot(cursor, space, _authority())["access_revision"])
            request = publication_usage_batch_v1(snapshot, tuple(remaining), operation_ref=_uuid7(45010 + batch),
                                                  access_revision=revision, authority=authority,
                                                  exception_terms=frozen.items)
            assert request is not None and len(request.canonical_bytes) <= 60000
            assert isinstance(request.payload, SourceRightsConfirmPayloadV1)
            if batch == 0:
                forged = json.loads(request.canonical_bytes)
                forged["payload"]["confirmations"][0]["exception_terms"]["title"] = "篡改"
                with pytest.raises(pg18.driver.Error, match="publication_step_invalid"), connection.transaction():
                    _read(cursor, "SELECT kb_control.prepare_publication_step_v1(%s,%s,1,'usage',%s)",
                          reference, lease, canonical_json_bytes_v1(forged))
            assert bytes(_read(cursor, "SELECT kb_control.prepare_publication_step_v1(%s,%s,1,'usage',%s)",
                               reference, lease, request.canonical_bytes)) == request.canonical_bytes
            accepted = _apply_command(cursor, operation_ref=request.operation_ref, space_ref=space,
                                      command_type=request.command_type.value, request_digest=request.request_digest,
                                      expected_access_revision=request.expected_access_revision,
                                      payload=request.payload.to_canonical_object(), authority=json.loads(_authority()))
            assert accepted[1] == "succeeded"
            completed.extend(item.source_version_ref for item in request.payload.confirmations)
        assert set(completed) == set(versions)
        assert len(completed) == 51


def test_concurrent_exception_edits_use_one_draft_revision(pg18: _Pg18Harness) -> None:
    """两个标签页同时更新例外时，后受理者不能覆盖已保存的草稿修订。"""
    with _committed_publication_input(pg18, 45100) as (space, initial):
        version = initial["sources"][0]["source_version_ref"]
        terms = SourceUseTermsV1("第一份依据", "测试范围", "owner_permission", "授权", None,
                                 "2020-01-01T00:00:00.000000Z", None)
        first = json.dumps(terms.to_canonical_object())
        second = json.dumps({**terms.to_canonical_object(), "title": "并发修改"})
        pids: Queue[int] = Queue()

        def competing() -> None:
            with pg18.connect("control") as other, other.cursor() as cursor:
                cursor.execute("SET LOCAL statement_timeout='4s'")
                pids.put(other.info.backend_pid)
                _read(cursor, "SELECT kb_control.publication_draft_exception_v1(%s,%s::jsonb,%s,0,%s::jsonb)",
                      space, _authority(), version, second)

        with ThreadPoolExecutor(max_workers=1) as executor:
            with pg18.connect("control") as connection, connection.cursor() as cursor:
                _read(cursor, "SELECT kb_control.publication_draft_exception_v1(%s,%s::jsonb,%s,0,%s::jsonb)",
                      space, _authority(), version, first)
                future = executor.submit(competing)
                pid = pids.get(timeout=3)
                deadline = time.monotonic() + 3
                while connection.info.backend_pid not in _read(cursor, "SELECT pg_catalog.pg_blocking_pids(%s)", pid):
                    assert time.monotonic() < deadline, "竞争连接未等待草稿修订锁"
                    time.sleep(0.01)
                assert not future.done()
            with pytest.raises(pg18.driver.Error, match="publication_revision_changed"):
                future.result(timeout=4)
        with pg18.connect("control") as connection, connection.cursor() as cursor:
            saved = _read(cursor, "SELECT kb_control.publication_draft_exception_v1(%s,%s::jsonb,%s)",
                          space, _authority(), version)
            assert saved == terms.to_canonical_object()
            current = _read(cursor, "SELECT kb_control.publication_draft_v1(%s,%s::jsonb)", space, _authority())
            assert current["revision"] == "1"


def test_publication_scheduler_claims_skip_locked_and_survive_connection_loss(pg18: _Pg18Harness) -> None:
    """两个独立连接不能领取同一流程；提交前崩溃释放锁，提交后租约身份保持排他。"""
    with _committed_publication_input(pg18, 25900) as (space, snapshot):
        reference = _uuid7(25902)
        with pg18.connect("control") as setup, setup.cursor() as cursor:
            _start(cursor, reference, space, snapshot)
        with pg18.connect("control") as first, pg18.connect("control") as second:
            with first.cursor() as cursor:
                abandoned = _read(cursor, "SELECT kb_control.claim_publications_v1(%s)", _uuid7(25903))
                assert abandoned["publication"]["publication_ref"] == reference
            with second.cursor() as cursor:
                cursor.execute("SELECT kb_control.claim_publications_v1(%s)", (_uuid7(25904),))
                assert cursor.fetchall() == []
            second.commit()
            first.rollback()
            with second.cursor() as cursor:
                adopted = _read(cursor, "SELECT kb_control.claim_publications_v1(%s)", _uuid7(25905))
                assert adopted["publication"]["publication_ref"] == reference
            second.commit()
            with first.cursor() as cursor:
                cursor.execute("SELECT kb_control.claim_publications_v1(%s)", (_uuid7(25906),))
                assert cursor.fetchall() == []
                with pytest.raises(pg18.driver.Error, match="publication_lease_lost"), first.transaction():
                    _read(cursor, "SELECT kb_control.require_publication_lease_v1(%s,%s,1)",
                          reference, abandoned["lease_ref"])
                _read(cursor, "SELECT kb_control.require_publication_lease_v1(%s,%s,1)",
                      reference, adopted["lease_ref"])
