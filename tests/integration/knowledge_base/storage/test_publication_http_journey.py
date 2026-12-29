"""真实 HTTP、两个独占 PostgreSQL 与后台接续的模拟发布旅程。"""

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, nullcontext
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from agent_contracts.knowledge.primitives import new_uuidv7_v1
from agent_contracts.knowledge.purpose import GENERAL_KNOWLEDGE_POLICY_V1
from app.infrastructure.postgres import PostgresDatabase
from business_workbench.accounts import AccountOperationReader
from business_workbench.uploads import UploadStore
from deploy.workbench_host import operation_authority as host_authority
from knowledge_base.adapters.execution.deployment_paths import PRODUCTION_DEPLOYMENT_PATHS_V1
from knowledge_base.adapters.postgres.contract import PostgresCredentialProfileV1
from knowledge_base.adapters.postgres.control import PostgresControlOperationRepository
from knowledge_base.adapters.postgres.import_catalog import PostgresImportCatalog
from knowledge_base.adapters.postgres.import_claim_window import PostgresImportClaimWindowAuthority
from knowledge_base.adapters.postgres.operation_authority import PostgresOperationAuthorityGuardV1
from knowledge_base.adapters.postgres.processing import PostgresProcessingReaderV1
from knowledge_base.adapters.postgres.publication import PostgresPublicationRepositoryV1
from knowledge_base.application.control.operations import KnowledgeControlService
from knowledge_base.application.import_processing.operation_runner import KnowledgeImportPackageParentRunner
from knowledge_base.application.publication import PublicationAdvancerV1
from knowledge_base.domain.execution.service_endpoints import (
    KnowledgeServiceEndpointProfileV1,
    KnowledgeServiceEndpointsV1,
)
from knowledge_base.domain.governance.control import ImportPackageProcessingRequestV1
from knowledge_base.domain.governance.management_access_context import ManagementAccessContextV1
from knowledge_base.domain.governance.publication import publication_request_digest_v1
from knowledge_base.ports.imports import ImportProcessingStageV1
from knowledge_base.ports.management import KnowledgeManagementPortsV1
from lyraflock_server.import_queue import UploadQuestionReceipts
from lyraflock_server.publication_maintenance import _PublicationAuthority
from tests.integration.business_workbench.workbench_api_support import (
    _application,
    _initialize_accounts,
    _plan,
    _static_root,
    isolate_task_dependencies,
)
from tests.integration.knowledge_base.storage.postgres_catalog_test_support import (
    _delete_publications,
    _RegisteredSpace,
)
from tests.integration.knowledge_base.storage.postgres_integration_support import _Pg18Harness
from tests.integration.knowledge_base.storage.publication_execution_support import (
    SimulatedPublicationExecution,
    bind_test_connections,
)
from tests.integration.knowledge_base.storage.publication_import_support import SimulatedImportEnvironment
from tests.unit.deployment._instance_test_support import WORKBENCH_RESOURCES
from tests.unit.knowledge_base._storage_capacity_test_support import MutableStorageCapacityV1

pytestmark = pytest.mark.usefixtures("prevalidated_windows_private_acl")

_ORIGIN = "https://workbench.example.internal"
_API = "/business-workbench-api/v1"


class _ChildAuthority:
    """使用正式宿主入口，测试只替代其安装、凭据与部署路径边界。"""

    def __init__(self, installation_file: Path) -> None:
        self.installation_file = installation_file

    async def resolve(self, *, operation_ref: str, request_digest: str) -> ManagementAccessContextV1 | None:
        return await host_authority.resolve_operation_authority(
            {"operation_ref": operation_ref, "request_digest": request_digest,
             "deployment_identity": PRODUCTION_DEPLOYMENT_PATHS_V1.input_identity()},
            installation_file=self.installation_file,
        )


def _login(client: TestClient) -> dict[str, str]:
    """通过实际登录入口获取会话和 CSRF，不合成管理身份。"""
    result = client.post(
        _API + "/account/login",
        headers={"Origin": _ORIGIN},
        json={"username": "admin", "password": "publication simulated password"},
    )
    assert result.status_code == 200, result.text
    return {"Origin": _ORIGIN, result.json()["csrf_header"]: result.json()["csrf_token"]}


def _save_rule(client: TestClient, headers: dict[str, str], space: str, enabled: bool) -> str:
    scope = client.get(_API + "/knowledge/catalog/space", params={"space_ref": space}).json()["items"][0]
    ref = new_uuidv7_v1()
    response = client.post(_API + "/knowledge/spaces/" + space + "/usage-rule", headers=headers, json={
        "operation_ref": ref, "expected_access_revision": scope["access_revision"],
        "expected_rule_revision": scope["usage_rule_revision"], "auto_publish_new_sources": enabled,
        "terms": {"title": "模拟发布授权", "coverage": "本空间全部独立新来源" if enabled else "本次合成资料",
                  "basis_kind": "owner_permission", "evidence_text": "测试资料的合成使用依据",
                  "rights_holder": None, "valid_from": "2020-01-01T00:00:00.000000Z", "expires_at": None}})
    assert response.status_code == 202, response.text
    return ref


def _recycle_source(client: TestClient, headers: dict[str, str], space: str, source: str) -> None:
    """按当前空间修订回收指定来源。"""
    scope = client.get(_API + "/knowledge/catalog/space", params={"space_ref": space}).json()["items"][0]
    response = client.post(f"{_API}/knowledge/spaces/{space}/sources/{source}/recycle", headers=headers, json={
        "operation_ref": new_uuidv7_v1(), "expected_access_revision": scope["access_revision"],
    })
    assert response.status_code == 202 and response.json()["state"] == "succeeded", response.text


def _send_pdf(client: TestClient, headers: dict[str, str], space: str, name: str) -> tuple[str, str]:
    """通过正式收件返回上传操作和字节回执。"""
    scope = client.get(_API + "/knowledge/catalog/space", params={"space_ref": space}).json()["items"][0]
    content = b"%PDF-1.7\n" + name.encode() + b"\n%%EOF\n"
    operation = new_uuidv7_v1()
    created = client.post(_API + "/knowledge/spaces/" + space + "/uploads", headers=headers,
                          json={"operation_ref": operation, "expected_access_revision": scope["access_revision"],
                                "filename": name, "size_bytes": len(content)})
    assert created.status_code == 201, created.text
    received = client.put(_API + "/knowledge/uploads/" + created.json()["upload_ref"] + "/content",
                          headers={**headers, "Content-Type": "application/octet-stream"}, content=content)
    assert received.status_code == 202 and received.json()["state"] == "accepted", received.text
    return operation, created.json()["upload_ref"]


async def _advance_until(
    advancer: PublicationAdvancerV1,
    publications: PostgresPublicationRepositoryV1,
    original: _PublicationAuthority,
    reference: str,
    space: str,
    digest: bytes,
    phase: str,
) -> dict[str, Any]:
    """用户已登出时驱动真实后台；读取来自服务端，流程不依赖任何 HTTP 轮询。"""
    deadline = time.monotonic() + 24
    while time.monotonic() < deadline:
        await advancer.run_due()
        authority = await original.resolve(operation_ref=reference, request_digest="sha256:" + digest.hex())
        assert authority is not None
        state = await publications.read(space, authority, reference)
        assert state is not None and state.phase != "blocked", state
        if state.phase == phase:
            return asdict(state)
        await asyncio.sleep(0.05)
    pytest.fail(f"发布未到达 {phase}；最后状态：{state}")


@pytest.mark.parametrize("second_confirmation", [False, True])
def test_publication_http_builds_verifies_activates_and_recovers_history(
    pg18: _Pg18Harness,
    analysis_pg_seed: dict[str, Any],
    postgres_test_databases: dict[str, PostgresDatabase],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    second_confirmation: bool,
) -> None:
    """首次确认后由后台完成实际构建与封存；可选确认固定策略，结果经 HTTP 和成员目录双重回读。"""
    _exercise_publication_http(pg18, analysis_pg_seed, postgres_test_databases, tmp_path, monkeypatch,
                               second_confirmation=second_confirmation)


@pytest.mark.parametrize("mode", ["manual", "rule", "withdraw"])
def test_upload_analysis_and_publication_share_real_http_and_postgres_chain(
    pg18: _Pg18Harness, registered_space: _RegisteredSpace,
    postgres_test_databases: dict[str, PostgresDatabase], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    """空空间从真实 HTTP 字节接收开始，经真实导入事务、使用确认、构建与启用结束。"""
    seed: dict[str, Any] = {"space": registered_space.space_ref, "version": None}
    try:
        _exercise_publication_http(pg18, seed, postgres_test_databases, tmp_path, monkeypatch,
                                   second_confirmation=False, upload_mode=mode)
    finally:
        with pg18.connect() as connection, connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL DEFERRED; SET LOCAL ROLE kb_control_owner")
            _delete_publications(cursor, seed["space"])
            cursor.execute("UPDATE kb_control.space_registry SET active_knowledge_version_ref=NULL WHERE space_ref=%s",
                           (seed["space"],))
            cursor.execute("SET LOCAL ROLE kb_catalog_owner")
            for table in ("file_evidence_member", "evidence_unit", "material_acl_binding", "identifier_alias",
                          "material", "freshness_snapshot", "retrieval_manifest", "malware_scan_result",
                          "canonical_document", "document_parse_result", "source_object",
                          "source_version", "source", "import_package"):
                cursor.execute(pg18.driver.sql.SQL("DELETE FROM kb_catalog.{} WHERE space_ref=%s")
                               .format(pg18.driver.sql.Identifier(table)), (seed["space"],))
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            cursor.execute("DELETE FROM kb_control.build_attempt WHERE space_ref=%s", (seed["space"],))
            cursor.execute("DELETE FROM kb_control.knowledge_version WHERE space_ref=%s", (seed["space"],))


def _exercise_publication_http(
    pg18: _Pg18Harness, analysis_pg_seed: dict[str, Any],
    postgres_test_databases: dict[str, PostgresDatabase], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    *, second_confirmation: bool, upload_mode: str | None = None,
) -> None:
    """应用和 SQL 均真实执行，仅扫描、解析、向量与宿主控制使用明确替身。"""
    seed = analysis_pg_seed
    isolate_task_dependencies(monkeypatch)
    bind_test_connections(monkeypatch, pg18)
    endpoints = KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.REMOTE_INTEGRATION)
    repository = PostgresControlOperationRepository(endpoints=endpoints, build_profile_loader=lambda: b"p" * 32)
    publications = PostgresPublicationRepositoryV1(endpoints=endpoints, build_profile_loader=lambda: b"p" * 32)
    control = KnowledgeControlService(repository, use_policy=GENERAL_KNOWLEDGE_POLICY_V1)
    ports = KnowledgeManagementPortsV1(
        control,
        repository,
        AsyncMock(),
        AsyncMock(),
        AsyncMock(),
        AsyncMock(),
        PostgresProcessingReaderV1(endpoints=endpoints),
        publications,
    )
    accounts = _initialize_accounts(
        postgres_test_databases["wb_identity"],
        "admin",
        "publication simulated password",
        organization_context_ref="integration-a-owner-organization",
        department_ref="fixture-dept",
    )
    original = _PublicationAuthority(accounts)
    installation = SimpleNamespace(
        knowledge_root=tmp_path / "knowledge", knowledge_run_ref=new_uuidv7_v1(),
        knowledge_resources=WORKBENCH_RESOURCES,
    )
    monkeypatch.setattr(host_authority, "load_bound_installation", lambda _path: installation)
    monkeypatch.setattr(host_authority, "bind_isolated_deployment_paths_v1",
                        lambda **_kwargs: nullcontext(PRODUCTION_DEPLOYMENT_PATHS_V1))

    @asynccontextmanager
    async def account_reader(_installation: object) -> AsyncIterator[AccountOperationReader]:
        """模拟固定宿主配置读取；账号查询使用真实只读角色与 PostgreSQL 连接。"""
        database = PostgresDatabase(postgres_test_databases["identity_reader"].profile)
        await database.astart()
        try:
            yield AccountOperationReader(database)
        finally:
            await database.aclose()

    monkeypatch.setattr(host_authority, "open_account_reader", account_reader)
    child_authority = _ChildAuthority(tmp_path / "installation.json")
    guard = PostgresOperationAuthorityGuardV1(
        endpoints=endpoints,
        profile=PostgresCredentialProfileV1.CONTROL_SERVICE,
        probe=child_authority,
    )
    execution = SimulatedPublicationExecution(pg18, repository, guard)
    upload_root = tmp_path / "uploads"
    upload_root.mkdir(mode=0o700)
    upload_store = UploadStore(upload_root, postgres_test_databases["wb_upload"])
    imports = SimulatedImportEnvironment(upload_store)
    # 宿主唤醒只记录请求；后续模拟工作器显式消费同一受理操作，不调用 systemd。
    monkeypatch.setattr(
        "lyraflock_server.native.operation_runtime.invoke_operation_helper", AsyncMock(return_value=""),
    )
    plan = _plan(Path(__file__).resolve().parents[4], tmp_path / "state", postgres_test_databases)
    app = _application(plan, accounts, _static_root(tmp_path), knowledge_ports=ports,
                       upload_store=upload_store, import_preparation=imports)
    path = _API + "/knowledge/spaces/" + seed["space"] + "/publication"
    with TestClient(app, base_url=_ORIGIN) as client:
        headers = _login(client)
        if upload_mode is not None:
            assert client.portal is not None
            client.portal.call(upload_store.astart)
            imports.account_ref = client.get(_API + "/account/session").json()["account_ref"]
            rule_ref = _save_rule(client, headers, seed["space"], True) if upload_mode != "manual" else None
            operation, upload = _send_pdf(client, headers, seed["space"], "publication-journey.pdf")
            _, package = client.portal.call(upload_store.import_request, upload, imports.account_ref)
            offers = client.portal.call(upload_store.pending_rule_uploads)
            if rule_ref is not None:
                batch, = offers
                assert (batch.operations, batch.rule_ref) == ((operation,), rule_ref)
                offer_args = (batch.publication_ref, seed["space"], rule_ref, batch.operations)
                assert client.portal.call(publications.offer_uploads, *offer_args) is None
            else:
                assert not offers

            async def analyze(ref: str, manifest_digest: str) -> None:
                """使用真实领取、心跳、阶段推进和完整导入提交，不直接更改目录状态。"""
                runner = KnowledgeImportPackageParentRunner(
                    inbox=imports, catalog=PostgresImportCatalog(endpoints=endpoints),
                    claim_window_authority=PostgresImportClaimWindowAuthority(endpoints=endpoints),
                    processor_factory=imports, storage_capacity=MutableStorageCapacityV1(), operation_authority=guard,
                )
                await runner.run_import_package(ImportPackageProcessingRequestV1(ref), space_ref=seed["space"],
                                                manifest_digest=manifest_digest)
            client.portal.call(analyze, operation, package.manifest_digest)
            status = client.get(_API + "/knowledge/operations/" + operation)
            assert status.status_code == 200 and status.json()["state"] == "succeeded", status.text
            assert status.json()["progress"]["task_types"] == []
            question = client.portal.call(upload_store.bind_received_uploads, imports.account_ref, (operation,))
            assert question is not None
            receipts = UploadQuestionReceipts(upload_store, control)
            pending = client.portal.call(receipts.import_outcomes, imports.account_ref, question)
            assert pending.imported == {operation} and bool(pending.manual_publication) == (rule_ref is None)
            stages = client.get(_API + "/knowledge/operations/" + operation + "/stages").json()["items"]
            processing = [item for item in stages if item["stage"] != "preview_readability"]
            assert sorted(item["stage"] for item in processing) == sorted(ImportProcessingStageV1)
            assert all(item["state"] == "succeeded" and item["completed_at"] for item in processing)
            preview, = [item for item in stages if item["stage"] == "preview_readability"]
            assert preview["state"] == "running" and preview["completed_at"] is None
            if rule_ref is None:
                _save_rule(client, headers, seed["space"], False)
                old = package.objects[0]
                _recycle_source(client, headers, package.space_ref, old.source_ref)
                new_operation, new_upload = _send_pdf(client, headers, package.space_ref, "publication-journey.pdf")
                _, new_package = client.portal.call(upload_store.import_request, new_upload, imports.account_ref)
                new = new_package.objects[0]
                assert new.sha256 == old.sha256 and new.source_ref != old.source_ref
                assert new.source_version_ref != old.source_version_ref and new.rights_basis_ref is None
                client.portal.call(analyze, new_operation, new_package.manifest_digest)
                status = client.get(_API + "/knowledge/operations/" + new_operation)
                assert status.status_code == 200 and status.json()["state"] == "succeeded", status.text
                catalog = client.get(_API + "/knowledge/catalog/source", params={
                    "space_ref": new_package.space_ref, "subject_ref": new.source_ref,
                })
                assert catalog.status_code == 200, catalog.text
                registered, = catalog.json()["items"]
                assert registered["source_ref"] == new.source_ref
                assert registered["current_source_version_ref"] == new.source_version_ref
                assert registered["rights_state"] == "pending_confirmation"
                binding = client.portal.call(upload_store.bind_received_uploads, imports.account_ref, (new_operation,))
                assert binding and binding.versions[0].source_version_ref == registered["current_source_version_ref"]
                trash = client.get(_API + "/knowledge/catalog/recycle", params={"space_ref": package.space_ref})
                assert trash.status_code == 200, trash.text
                assert [row["source_ref"] for row in trash.json()["items"]] == [old.source_ref]
            else:
                accepted = client.portal.call(publications.offer_uploads, *offer_args)
                assert accepted == (operation,)
                assert client.portal.call(publications.offer_uploads, *offer_args) == accepted
                async def acknowledge() -> None:
                    await upload_store.finish_rule_offer(batch, accepted=accepted)
                client.portal.call(acknowledge)
                assert not client.portal.call(upload_store.pending_rule_uploads)
                # 组织规则没有可续借的管理员身份。每一步都必须凭原上传和该版组织规则获得授权。
                no_account = AsyncMock()
                no_account.resolve.side_effect = AssertionError("组织规则尝试使用制定人的账户")
                advancer = PublicationAdvancerV1(publications, control, no_account, execution, new_ref=new_uuidv7_v1)
                client.portal.call(advancer.run_due)
                state_path = path + "/runs/" + batch.publication_ref
                result = client.get(state_path)
                assert result.status_code == 200, result.text
                # 后台可在同一轮提交紧邻的构建。关闭规则仍必须阻止尚未启用的候选。
                steps = result.json()["steps"]
                assert [step["kind"] for step in steps] in (["usage"], ["usage", "build"]), result.text
                assert result.json()["phase"] in {"confirming_usage", "building"}, result.text
                if upload_mode == "withdraw":
                    _save_rule(client, headers, seed["space"], False)
                assert client.post(_API + "/account/logout", headers=headers).status_code == 204
                target = "stopped" if upload_mode == "withdraw" else "published"
                deadline = time.monotonic() + 24
                with pg18.connect() as connection, connection.cursor() as cursor:
                    cursor.execute("SET LOCAL ROLE kb_control_owner")
                    while time.monotonic() < deadline:
                        client.portal.call(advancer.run_due)
                        cursor.execute("SELECT phase,blocker FROM kb_control.space_publication "
                                       "WHERE publication_ref=%s", (batch.publication_ref,))
                        phase, blocker = cursor.fetchone()
                        if phase in {"published", "blocked", "stopped"}:
                            break
                        time.sleep(.05)
                    assert phase == target, (phase, blocker)
                    cursor.execute("SELECT active_knowledge_version_ref FROM kb_control.space_registry "
                                   "WHERE space_ref=%s", (seed["space"],))
                    assert (cursor.fetchone()[0] is None) == (upload_mode == "withdraw")
                    cursor.execute("SET LOCAL ROLE kb_catalog_owner")
                    cursor.execute("SELECT rights_confirmation_record,rights_declaration_record "
                                   "FROM kb_catalog.source_version WHERE space_ref=%s", (seed["space"],))
                    proof, declaration = cursor.fetchone()
                    keys = ("operator_identity_source", "rule_operation_ref", "upload_operation_ref")
                    assert tuple(proof[key] for key in keys) == ("space_rule", rule_ref, operation)
                    assert declaration["content_owner_ref"] == "integration-a-owner-organization"
                headers = _login(client)
                assert client.get(state_path).json()["phase"] == target
                settled = client.portal.call(receipts.import_outcomes, imports.account_ref, question)
                assert bool(settled.manual_publication) == (upload_mode == "withdraw")
                if upload_mode == "rule":
                    remainder = []
                    for _ in range(2):
                        op, receipt = _send_pdf(client, headers, seed["space"], "publication-journey.pdf")
                        _, parsed = client.portal.call(upload_store.import_request, receipt, imports.account_ref)
                        client.portal.call(analyze, op, parsed.manifest_digest)
                        remainder.append((op, receipt, parsed.objects[0].source_version_ref))
                    good, excluded = remainder
                    _recycle_source(client, headers, seed["space"], package.objects[0].source_ref)
                    draft = client.put(path + "/draft", headers=headers, json={"expected_revision": "0",
                                       "excluded_version_refs": [excluded[2]]})
                    assert draft.status_code == 200, draft.text
                    accepted = client.portal.call(publications.offer_uploads, good[1], seed["space"], rule_ref,
                                                  (good[0], excluded[0]))
                    assert accepted == (good[0],)
                    members = client.get(path + "/runs/" + good[1]).json()["snapshot"]["sources"]
                    assert {v["source_version_ref"] for v in members} == {good[2]}
                return
        if second_confirmation:
            saved = client.put(
                path + "/policy", headers=headers, json={"expected_revision": "0", "require_second_confirmation": True}
            )
            assert saved.status_code == 200, saved.text
        draft = client.put(path + "/draft", headers=headers, json={"expected_revision": "0"})
        assert draft.status_code == 200, draft.text
        conflict = client.put(path + "/draft", headers=headers, json={"expected_revision": "0"})
        assert conflict.status_code == 409, conflict.text
        assert conflict.json()["reason"] == "publication_revision_changed"
        page = client.get(path + "/sources")
        assert page.status_code == 200 and page.json()["total"] > 0, page.text
        included = [item["source_version_ref"] for item in page.json()["items"]]
        invalid = client.put(path + "/draft", headers=headers, json={
            "expected_revision": "1", "mode": "all", "included_version_refs": included,
        })
        assert invalid.status_code == 400, invalid.text
        terms = {"title": "测试", "coverage": "测试", "basis_kind": "owner_permission",
                 "evidence_text": "x" * 2048, "rights_holder": None,
                 "valid_from": "2020-01-01T00:00:00.000000Z", "expires_at": None}
        exception_path = path + "/draft/exceptions/" + included[0]
        saved = client.put(exception_path, headers=headers, json={"expected_revision": "1", "exception_terms": terms})
        assert saved.status_code == 200 and saved.json()["revision"] == "2", saved.text
        assert client.get(exception_path).json() == terms
        stale = client.put(exception_path, headers=headers, json={"expected_revision": "1", "exception_terms": terms})
        assert stale.status_code == 409 and stale.json()["reason"] == "publication_revision_changed"
        selected = client.put(path + "/draft", headers=headers, json={
            "expected_revision": "2", "mode": "selected", "included_version_refs": included,
        })
        assert selected.status_code == 200 and selected.json()["selection"]["mode"] == "selected", selected.text
        preview = client.get(path + "/preflight")
        assert preview.status_code == 200, preview.text
        assert preview.json()["usage_blockers"] == []
        snapshot = preview.json()["snapshot"]
        assert snapshot["blockers"] == [] and snapshot["reusable_candidate"] is None
        assert {item["source_version_ref"] for item in snapshot["sources"]} == set(included)
        assert set(snapshot["selection"]["exceptions"][0]) == {"source_version_ref", "terms_digest"}
        reference = new_uuidv7_v1()
        request = {
            "publication_ref": reference,
            "snapshot_digest": snapshot["snapshot_digest"],
            "draft_revision": snapshot["draft_revision"],
        }
        accepted = client.post(path + "/runs", headers=headers, json=request)
        assert accepted.status_code == 202, accepted.text
        assert client.post(path + "/runs", headers=headers, json=request).json()["publication_ref"] == reference
        changed = client.put(exception_path, headers=headers, json={
            "expected_revision": "3", "exception_terms": {**terms, "title": "确认后的修改"},
        })
        assert changed.status_code == 200, changed.text
        result_path = path + "/runs/" + reference
        request_digest = publication_request_digest_v1(
            seed["space"], snapshot["snapshot_digest"], snapshot["draft_revision"]
        )
        assert client.portal is not None

        def in_background(phase: str) -> dict[str, Any]:
            """关闭会话并重建推进器，证明恢复来源是持久记录与原账户身份。"""
            assert client.post(_API + "/account/logout", headers=headers).status_code == 204
            assert client.get(result_path).status_code == 401
            assert client.portal is not None
            restarted = PublicationAdvancerV1(publications, control, original, execution, new_ref=new_uuidv7_v1)
            result: dict[str, Any] = client.portal.call(
                _advance_until, restarted, publications, original, reference, seed["space"], request_digest, phase
            )
            return result

        if second_confirmation:
            changed = client.put(
                path + "/policy", headers=headers, json={"expected_revision": "1", "require_second_confirmation": False}
            )
            assert changed.status_code == 200, changed.text
            ready = in_background("awaiting_confirmation")
            headers = _login(client)
            assert ready["require_second_confirmation"] is True
            assert ready["candidate_version_ref"] is not None
            confirmed = client.post(
                result_path + "/actions",
                headers=headers,
                json={"action": "confirm", "command_ref": new_uuidv7_v1(), "expected_revision": ready["revision"]},
            )
            assert confirmed.status_code == 200, confirmed.text
        published = in_background("published")
        headers = _login(client)
        recovered = client.get(result_path)
        assert recovered.status_code == 200 and recovered.json()["phase"] == "published"
        deleted = client.put(exception_path, headers=headers, json={"expected_revision": "4", "exception_terms": None})
        assert deleted.status_code == 200 and client.get(exception_path).json() is None, deleted.text
        assert (client.get(result_path).json()["snapshot"]["selection"]["exceptions"]
                == snapshot["selection"]["exceptions"])
        assert execution.executed and published["candidate_version_ref"] != seed["version"]
        assert client.get(path + "/active").json() is None
        history = client.get(_API + "/knowledge/spaces/" + seed["space"] + "/processing?bucket=history")
        assert history.status_code == 200, history.text
        assert any(item["operation_ref"] == reference for item in history.json()["items"])
        for step in published["steps"]:
            stages = client.get(_API + "/knowledge/operations/" + step["operation_ref"] + "/stages")
            assert stages.status_code == 200, stages.text
            if step["kind"] == "build":
                assert stages.json()["items"], stages.text
        with pg18.connect() as connection, connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE kb_control_owner")
            cursor.execute(
                "SELECT active_knowledge_version_ref FROM kb_control.space_registry WHERE space_ref=%s",
                (seed["space"],),
            )
            assert str(cursor.fetchone()[0]) == published["candidate_version_ref"]
            cursor.execute(
                "SELECT operation_ref,request_digest FROM kb_control.publication_step WHERE publication_ref=%s",
                (reference,),
            )
            children = [(str(item[0]), bytes(item[1])) for item in cursor.fetchall()]
        assert children
        account_ref = client.get(_API + "/account/session").json()["account_ref"]

        async def check_child_authority() -> None:
            """正式宿主入口只接受知识库已验证的子请求及原账户权限。"""
            for operation_ref, digest in children:
                resolved = await child_authority.resolve(operation_ref=operation_ref,
                                                          request_digest="sha256:" + digest.hex())
                assert resolved is not None and resolved.actor.user_account_ref == account_ref
                assert resolved.actor.organization_context_ref == "integration-a-owner-organization"
                forged = await child_authority.resolve(operation_ref=operation_ref,
                                                        request_digest="sha256:" + bytes(32).hex())
                assert forged is None

        client.portal.call(check_child_authority)
