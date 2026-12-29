"""原包重试的授权投影、分页及并发受理由真实 PostgreSQL 函数裁决。"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import Any

from knowledge_base.domain.governance.management_access_context import ManagementRoleV1, management_scope_refs_v1
from tests.integration.knowledge_base.storage.postgres_catalog_test_support import (
    _apply_command,
    _digest,
    _RegisteredSpace,
    _uuid7,
)
from tests.integration.knowledge_base.storage.postgres_integration_support import _Pg18Harness


def _authority(space: _RegisteredSpace, account: str = "owner", *, admin: bool = False) -> dict[str, Any]:
    role = ManagementRoleV1.PLATFORM_ADMIN if admin else ManagementRoleV1.MEMBER
    return {"role": role.value, "actor": {
        "identity_source": "workbench", "user_account_ref": account,
        "organization_context_ref": space.organization_context_ref,
        "department_refs": [], "position_refs": [],
        "effective_scope_refs": sorted(management_scope_refs_v1(role)),
    }}


def _operation(cursor: Any, space: _RegisteredSpace, number: int, state: str,
               previous: str | None = None, account: str = "owner") -> str:
    """只写合成的持久尝试事实；本夹具不声称执行了文件解析或目录提交。"""
    reference = _uuid7(number)
    terminal = state in {"succeeded", "failed_retryable", "failed_terminal"}
    cursor.execute(
        "INSERT INTO kb_control.operation(operation_ref,space_ref,command_type,request_digest,"
        "import_manifest_digest,caller_uid,state,result_digest,failure_code,completed_at,"
        "import_retry_previous_operation_ref,accepted_authority) VALUES "
        "(%s,%s,'import_package.accept.v1',%s,%s,10020,%s,%s,%s,CASE WHEN %s THEN now() END,%s,%s::jsonb)",
        (reference, space.space_ref, _digest(reference), _digest("shared-manifest"), state,
         _digest("result") if terminal else None,
         "import_processing_dependency_failed" if state.startswith("failed") else None,
         terminal, previous, json.dumps(_authority(space, account))),
    )
    return reference


def test_retry_projection_uses_visible_lineage_before_paging(
    pg18: _Pg18Harness, registered_space: _RegisteredSpace,
) -> None:
    """相同内容的独立失败、不可见中间节点和原清理待办均不能被后继成功覆盖。"""
    space = registered_space
    owner, admin = _authority(space), _authority(space, admin=True)
    with pg18.connect() as connection, connection.transaction(), connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        pending = _operation(cursor, space, 90000, "failed_retryable")
        resolved = []
        for index in range(50):
            original = _operation(cursor, space, 91000 + index * 2, "failed_retryable")
            successor = _operation(cursor, space, 91001 + index * 2, "succeeded", original)
            resolved.append((original, successor))
        first = _operation(cursor, space, 92000, "failed_retryable")
        second = _operation(cursor, space, 92001, "failed_retryable", first)
        third = _operation(cursor, space, 92002, "succeeded", second)
        hidden_root = _operation(cursor, space, 93000, "failed_retryable")
        hidden_middle = _operation(cursor, space, 93001, "failed_retryable", hidden_root, "another-owner")
        visible_leaf = _operation(cursor, space, 93002, "succeeded", hidden_middle)
        independent = _operation(cursor, space, 94000, "failed_retryable")
        _operation(cursor, space, 94001, "succeeded", independent)
        cursor.execute("INSERT INTO kb_control.outbox(outbox_ref,space_ref,operation_ref,task_type,payload,state) "
                       "VALUES(%s,%s,%s,'kb-qdrant-control-once','{}'::jsonb,'result_unknown')",
                       (_uuid7(94002), space.space_ref, independent))
        active_root = _operation(cursor, space, 95000, "failed_retryable")
        active = _operation(cursor, space, 95001, "accepted", active_root)

    # 使用独立控制连接；原页游标不限制后继事实的查询范围。
    with pg18.connect("control") as connection, connection.transaction(), connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION READ ONLY")

        def page(bucket: str, *, after: str | None = None, authority: dict[str, Any] = owner) -> dict[str, Any]:
            cursor.execute("SELECT kb_control.read_processing_page_v1(%s,%s::jsonb,%s,NULL,NULL,%s)",
                           (space.space_ref, json.dumps(authority), bucket, after))
            result = cursor.fetchone()[0]
            assert isinstance(result, dict)
            return result

        attention = page("attention")
        assert {item["operation_ref"] for item in attention["items"]} == {pending, hidden_root, independent}
        assert attention["next_after_ref"] is None
        assert {item["operation_ref"] for item in page("active")["items"]} == {active, independent}
        assert {item["operation_ref"] for item in page("attention", authority=admin)["items"]} == {pending, independent}
        history = page("history", after=resolved[0][1])
        old = next(item for item in history["items"] if item["operation_ref"] == resolved[0][0])
        assert old["state"] == "failed_retryable" and old["failure_code"] == "import_processing_dependency_failed"
        assert old["progress"]["retry_successor"] == {"operation_ref": resolved[0][1], "state": "succeeded"}
        for reference in (first, second):
            cursor.execute("SELECT state,status_detail FROM kb_control.read_operation_status_v1(%s,%s::jsonb)",
                           (reference, json.dumps(owner)))
            state, detail = cursor.fetchone()
            assert state == "failed_retryable"
            assert detail["progress"]["retry_successor"] == {"operation_ref": third, "state": "succeeded"}
            assert detail["progress"]["next_action"] == "none"
        cursor.execute("SELECT status_detail FROM kb_control.read_operation_status_v1(%s,%s::jsonb)",
                       (hidden_root, json.dumps(owner)))
        assert "retry_successor" not in cursor.fetchone()[0]["progress"]
        for authority, expected in ((owner, None), (admin, hidden_middle)):
            cursor.execute("SELECT status_detail FROM kb_control.read_operation_status_v1(%s,%s::jsonb)",
                           (visible_leaf, json.dumps(authority)))
            assert cursor.fetchone()[0].get("retry_previous_operation_ref") == expected
        outsider = _authority(space)
        outsider["actor"]["organization_context_ref"] = "other-organization"
        cursor.execute("SELECT status_detail FROM kb_control.read_operation_status_v1(%s,%s::jsonb)",
                       (first, json.dumps(outsider)))
        assert cursor.fetchone() is None


def test_import_retry_admission_serializes_the_clicked_predecessor(
    pg18: _Pg18Harness, registered_space: _RegisteredSpace,
) -> None:
    """两个窗口只能受理一个后继；回执丢失按原请求重放，旧页面不产生第三次尝试。"""
    space = registered_space
    authority, package = _authority(space), _uuid7(96100)
    with pg18.connect() as connection, connection.transaction(), connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        original = _operation(cursor, space, 96000, "failed_retryable")
        cursor.execute("UPDATE kb_control.operation SET result_digest=kb_control.import_failure_digest_v1("
                       "request_digest,state,failure_code,import_diagnostics) WHERE operation_ref=%s", (original,))
        cursor.execute("SET LOCAL ROLE kb_catalog_owner")
        cursor.execute("SELECT set_config('kb_control.space_ref',%s,true)", (space.space_ref,))
        cursor.execute("INSERT INTO kb_catalog.import_package(space_ref,import_package_ref,manifest_canonical_bytes,"
                       "manifest_digest,producer_identity_source,producer_ref,object_count,total_size_bytes,state,"
                       "processing_revision,terminal_failure_codes,finished_at,terminal_operation_ref) "
                       "VALUES(%s,%s,%s,%s,'workbench','owner',1,1,'failed_retryable',1,"
                       "ARRAY['import_processing_dependency_failed'],now(),%s)",
                       (space.space_ref, package, b'{"sources":[]}', _digest("shared-manifest"), original))
    barrier = Barrier(2)

    def accept(reference: str, *, synchronize: bool = False) -> tuple[str, str]:
        if synchronize:
            barrier.wait(timeout=5)
        try:
            with pg18.connect("control") as connection, connection.transaction(), connection.cursor() as cursor:
                record = _apply_command(cursor, operation_ref=reference, space_ref=space.space_ref,
                                        command_type="import_package.accept.v1", request_digest=_digest(reference),
                                        expected_access_revision=1, authority=authority,
                                        payload={"manifest_digest": "sha256:" + _digest("shared-manifest").hex(),
                                                 "retry_previous_operation_ref": original})
                return str(record[0]), str(record[1])
        except pg18.driver.Error as error:
            return reference, error.diag.message_primary

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(
                lambda reference: accept(reference, synchronize=True), [_uuid7(96001), _uuid7(96002)]
            ))
        assert sorted(state for _, state in results) == ["accepted", "import_retry_previous_operation_invalid"]
        winner = next(reference for reference, state in results if state == "accepted")
        assert accept(winner) == (winner, "accepted")
        assert accept(_uuid7(96003))[1] == "import_retry_previous_operation_invalid"
        with pg18.connect() as connection, connection.transaction(), connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            cursor.execute("SELECT state FROM kb_control.operation WHERE operation_ref=%s", (original,))
            assert cursor.fetchone() == ("failed_retryable",)
            cursor.execute("SELECT operation_ref::text FROM kb_control.operation "
                           "WHERE import_retry_previous_operation_ref=%s",
                           (original,))
            assert cursor.fetchall() == [(winner,)]
    finally:
        with pg18.connect() as connection, connection.transaction(), connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE kb_catalog_owner")
            cursor.execute("SELECT set_config('kb_control.space_ref',%s,true)", (space.space_ref,))
            cursor.execute("DELETE FROM kb_catalog.import_package WHERE import_package_ref=%s", (package,))
