"""题集、可选资料及构建最近检查由同一真实目录授权与分页规则投影。"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from knowledge_base.adapters.postgres.management_catalog import decode_management_page_v1
from knowledge_base.domain.governance.management import ManagementQueryV1, ManagementViewV1
from knowledge_base.domain.governance.management_access_context import ManagementRoleV1, management_scope_refs_v1
from tests.integration.knowledge_base.storage.postgres_catalog_test_support import _digest, _uuid7
from tests.integration.knowledge_base.storage.postgres_integration_support import _Pg18Harness


def test_evaluation_catalog_projects_authorized_revisions_and_latest_visible_run(
    pg18: _Pg18Harness, analysis_pg_seed: dict[str, Any],
) -> None:
    """合成持久事实覆盖草稿缺件、隐藏记录占页、检查阶段及撤权后的三个目录。"""
    seed = analysis_pg_seed
    space, version = seed["space"], seed["source_version"]
    organization = seed["scope"]["organization_context_ref"]
    dataset, hidden = _uuid7(9500), _uuid7(9600)
    operation, run, hidden_operation, hidden_run = map(_uuid7, (9700, 9701, 9800, 9801))
    actor = {"identity_source": "workbench", "user_account_ref": "reader",
             "organization_context_ref": organization, "department_refs": [], "position_refs": [],
             "effective_scope_refs": sorted(management_scope_refs_v1(ManagementRoleV1.MEMBER))}
    authority = {"role": "member", "actor": actor}
    body = b'{"synthetic":"catalog-only"}'
    content_digest = hashlib.sha256(body).digest()
    digests = []
    with pg18.connect() as connection, connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE kb_control_owner")
        cursor.execute("UPDATE kb_control.acl_policy SET policy_kind='restricted',allow_user_account_refs=%s::jsonb "
                       "WHERE space_ref=%s AND acl_policy_ref=%s",
                       (json.dumps([{"identity_source": "workbench", "ref": "reader"}]), space, seed["policy"]))
        cursor.execute("INSERT INTO kb_control.evaluation_content VALUES(%s,%s,%s)", (space, content_digest, body))
        for current_dataset, sources, count in ((dataset, [version], 2), (dataset, [version], 3),
                                                (hidden, [version, _uuid7(99999)], 1)):
            objects = [{"kind": "sample", "object_ref": _uuid7(9510 + n)} for n in range(count)]
            definition = canonical_json_bytes_v1({
                "dataset_manifest": {"dataset_role": "version_evaluation", "samples": objects},
                "source_preparations": [{"source_version_ref": ref} for ref in sources], "objects": objects,
            })
            digest = hashlib.sha256(definition).digest()
            digests.append(digest)
            cursor.execute("INSERT INTO kb_control.evaluation_definition(space_ref,dataset_ref,definition_digest,"
                           "definition_canonical_bytes,created_by_identity_source,created_by) "
                           "VALUES(%s,%s,%s,%s,'workbench','reader')", (space, current_dataset, digest, definition))
            # 草稿第三题故意未保存正文，已确认两题仍保持完整。
            for item in objects[:2]:
                cursor.execute("INSERT INTO kb_control.evaluation_definition_object(space_ref,dataset_ref,"
                               "definition_digest,object_kind,object_ref,content_digest,size_bytes,source_version_refs,"
                               "source_refs,material_refs) VALUES(%s,%s,%s,'sample',%s,%s,%s,%s,%s,'{}')",
                               (space, current_dataset, digest, item["object_ref"], content_digest, len(body),
                                sources, [seed["source"]]))
        cursor.execute("INSERT INTO kb_control.evaluation_dataset VALUES(%s,%s,%s,%s),(%s,%s,NULL,%s)",
                       (space, dataset, digests[0], digests[1], space, hidden, digests[2]))
        for op, task, owner in ((operation, run, "reader"), (hidden_operation, hidden_run, "another-reader")):
            current_authority = {**authority, "actor": {**actor, "user_account_ref": owner}}
            cursor.execute("INSERT INTO kb_control.operation(operation_ref,space_ref,command_type,request_digest,"
                           "caller_uid,state,accepted_authority) VALUES(%s,%s,'knowledge_version.evaluate.v1',"
                           "%s,10020,'running',%s::jsonb)", (op, space, _digest(op), json.dumps(current_authority)))
            cursor.execute("INSERT INTO kb_control.outbox(outbox_ref,space_ref,operation_ref,task_type,payload,state) "
                           "VALUES(%s,%s,%s,'kb-release-evaluation-once',%s::jsonb,'pending')",
                           (task, space, op, json.dumps({"knowledge_version_ref": seed["version"]})))
        cursor.execute("INSERT INTO kb_control.evaluation_run(space_ref,run_ref,claim_attempt_count,dataset_ref,"
                       "definition_digest,target_canonical_bytes,policy_canonical_bytes,authority_source,"
                       "created_by_identity_source,created_by,execution_finished_at,failure_code,"
                       "execution_receipt_canonical_bytes) VALUES(%s,%s,1,%s,%s,%s,%s,'workbench','workbench',"
                       "'reader',clock_timestamp(),'evaluation_canceled',%s)",
                       (space, run, dataset, digests[0], b'{}', b'{}', b'{"result_kind":"canceled"}'))

    def page(view: str, subject: str | None = None, limit: int = 50) -> dict[str, Any]:
        with pg18.connect("control") as connection, connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION READ ONLY")
            cursor.execute("SELECT record_ref,record FROM kb_control.read_management_page_v1("
                           "%s,%s,%s,%s,NULL,%s,NULL,%s::jsonb)",
                           (view, organization, space, subject, limit, json.dumps(authority)))
            query = ManagementQueryV1(ManagementViewV1(view), organization, space, subject, limit=limit)
            return decode_management_page_v1(query, cursor.fetchall()).to_json_object()

    try:
        choices = page("evaluation_sources")
        assert [item["source_version_ref"] for item in choices["items"]] == [version]
        assert page("evaluation_sources", _uuid7(99998))["items"] == []
        rows = page("evaluation_datasets", limit=1)
        assert rows["next_after_ref"] is None
        item, = rows["items"]
        assert item["dataset_ref"] == dataset and item["dataset_role"] == "version_evaluation"
        assert (item["sample_count"], item["draft_sample_count"]) == (2, 3)
        assert item["available"] is True and item["draft_content_ready"] is False
        assert item["source_version_refs"] == item["draft_source_version_refs"] == [version]
        assert page("evaluation_datasets", seed["source"])["items"] == rows["items"]
        build, = page("versions")["items"]
        assert build["development_evaluation_count"] == 0
        assert build["latest_evaluation"]["operation_ref"] == operation
        assert build["latest_evaluation"]["run_ref"] == run
        assert build["latest_evaluation"]["result_kind"] == "canceled"
        assert build["latest_evaluation"]["decision"] is None
        assert build["latest_evaluation"]["phase"] == "queued"
        with pg18.connect() as connection, connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            cursor.execute("UPDATE kb_control.outbox SET state='succeeded',completed_at=clock_timestamp() "
                           "WHERE outbox_ref=%s", (run,))
            cursor.execute("UPDATE kb_control.evaluation_run SET execution_receipt_canonical_bytes=NULL,"
                           "failure_code=NULL WHERE run_ref=%s", (run,))
        assert page("versions")["items"][0]["latest_evaluation"]["phase"] == "waiting_receipt"
        with pg18.connect() as connection, connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            cursor.execute("UPDATE kb_control.evaluation_run SET execution_receipt_canonical_bytes=%s "
                           "WHERE run_ref=%s", (b'{"result_kind":"completed"}', run))
            cursor.execute("INSERT INTO kb_control.evaluation_run_axis(space_ref,run_ref,sample_ref,axis_code,"
                           "content_digest,review_target_digest,source_version_refs,source_refs,material_refs) "
                           "VALUES(%s,%s,%s,'end_to_end',%s,%s,%s,%s,'{}')",
                           (space, run, _uuid7(9510), content_digest, content_digest, [version], [seed["source"]]))
        assert page("versions")["items"][0]["latest_evaluation"]["phase"] == "waiting_review"
        with pg18.connect() as connection, connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            cursor.execute("INSERT INTO kb_control.evaluation_human_review VALUES(%s,%s,%s,1,%s)",
                           (space, _uuid7(9702), content_digest, b'{}'))
        assert page("versions")["items"][0]["latest_evaluation"]["phase"] == "waiting_adoption"
        with pg18.connect() as connection, connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            cursor.execute("UPDATE kb_control.operation SET state='result_unknown' WHERE operation_ref=%s",
                           (operation,))
        assert page("versions")["items"][0]["latest_evaluation"]["phase"] == "result_unknown"
        authority["actor"] = {**actor, "user_account_ref": "revoked-reader"}
        for view in ("evaluation_sources", "evaluation_datasets", "versions"):
            assert page(view)["items"] == []
    finally:
        with pg18.connect() as connection, connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            cursor.execute("DELETE FROM kb_control.evaluation_human_review WHERE space_ref=%s", (space,))
            cursor.execute("DELETE FROM kb_control.evaluation_run_axis WHERE run_ref=%s", (run,))
            cursor.execute("DELETE FROM kb_control.evaluation_run WHERE run_ref=%s", (run,))
            cursor.execute("DELETE FROM kb_control.outbox WHERE operation_ref=ANY(%s::uuid[])",
                           ([operation, hidden_operation],))
            cursor.execute("DELETE FROM kb_control.operation WHERE operation_ref=ANY(%s::uuid[])",
                           ([operation, hidden_operation],))
            cursor.execute("DELETE FROM kb_control.evaluation_dataset WHERE space_ref=%s", (space,))
            cursor.execute("DELETE FROM kb_control.evaluation_definition_object WHERE space_ref=%s", (space,))
            cursor.execute("DELETE FROM kb_control.evaluation_definition WHERE space_ref=%s", (space,))
            cursor.execute("DELETE FROM kb_control.evaluation_content WHERE space_ref=%s", (space,))
