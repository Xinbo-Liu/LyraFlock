"""验证建库前预览的真实 ACL、回收边界、读后复核及有界 CAS 读取。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import timedelta
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any, TypedDict
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from httpx2 import ASGITransport, AsyncClient
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from business_workbench import preview as preview_routes
from business_workbench.account_contracts import AccountRole
from business_workbench.accounts import AccountSession
from business_workbench.management_contracts import KnowledgeManagementError
from business_workbench.preview import _access, _file_access, register_preview_routes
from business_workbench.preview_io import MaterialContentReadError, OriginalContent, PreviewText
from deploy.workbench_host.preview_io import stream_cas_original
from knowledge_base.adapters.filesystem.content_addressed_store import ContentAddressedStoreError
from knowledge_base.adapters.filesystem.materials import (
    read_cas_preview_batch,
    read_cas_segment_batch,
    read_stored_slice_batch,
)
from knowledge_base.application.build.evidence_segmentation import (
    CanonicalSafeBoundaryPolicyV1,
    FixedProseSegmentationV1,
)
from knowledge_base.application.preview import (
    MaterialPreviewError,
    authorize_preview_files_v1,
    authorize_preview_page_v1,
)
from knowledge_base.application.query.relations import query_canonical_policy_v1
from knowledge_base.domain.governance.management_access_context import ManagementRoleV1, management_scope_refs_v1
from knowledge_base.domain.query.models import KnowledgeQueryFailure
from knowledge_base.ports.preview import (
    MaterialPreviewPageV1,
    SourceFilesSnapshotV1,
)
from lyraflock_server.native import material_reader as preview_io
from tests.unit.knowledge_base.query._knowledge_query_service_test_support import (
    _BODY,
    _NOW,
    _ref,
    _request,
    _World,
)


class _SegmentInput(TypedDict):
    """分段 helper 的固定测试输入，避免游标字段退化为 object。"""

    digest: str
    size_bytes: int
    material_kind: str
    after_start_byte: int | None


def test_evaluation_segments_use_complete_material_and_continue_at_original_boundaries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """已核正文替身隔离文件访问；实际分段和分页不能用预览前缀或任意字节位置代替。"""
    from tests.unit.knowledge_base.build._segmentation_test_support import (
        _word_fixture,
        _WordTokenizer,
    )

    original, _ = _word_fixture(5000)
    raw = original.encode()
    monkeypatch.setattr(
        "knowledge_base.adapters.filesystem.materials.PosixContentAddressedStore", lambda **kwargs: object()
    )
    monkeypatch.setattr(
        "knowledge_base.adapters.filesystem.materials._verified_material_chunks", lambda *args: iter((raw,))
    )
    tokenizer = _WordTokenizer()
    segmentation = FixedProseSegmentationV1(tokenizer=tokenizer, tokenizer_identity=tokenizer.identity,
                                           boundary_policy=CanonicalSafeBoundaryPolicyV1())
    item: _SegmentInput = {
        "digest": "sha256:" + hashlib.sha256(raw).hexdigest(),
        "size_bytes": len(raw),
        "material_kind": "prose",
        "after_start_byte": None,
    }
    first = read_cas_segment_batch(root=tmp_path, owner_uid=1, items=[item], segmentation=segmentation)[0]
    assert len(first["items"]) == 10 and first["non_retrievable_count"] == 0
    next_start_byte = first["next_start_byte"]
    assert isinstance(next_start_byte, int) and next_start_byte > 4096
    item["after_start_byte"] = next_start_byte
    second = read_cas_segment_batch(root=tmp_path, owner_uid=1, items=[item], segmentation=segmentation)[0]
    assert second["items"][0]["text"].startswith("w3200 ") and second["next_start_byte"] is None
    item["after_start_byte"] = next_start_byte + 1
    with pytest.raises(ValueError, match="source_segment_cursor_invalid"):
        read_cas_segment_batch(root=tmp_path, owner_uid=1, items=[item], segmentation=segmentation)


def _page(*, denied: bool = False, state: str = "readable") -> MaterialPreviewPageV1:
    """沿用实际查询的 ACL 样本，增加解析后已有且尚未构建的材料身份。"""
    world = _World(denied=(0,) if denied else ())
    records = {row.record_kind: row.to_object() for row in world.catalog}
    records["material"].update(material_kind="prose", content_digest_hex=hashlib.sha256(_BODY.encode()).hexdigest())
    records["canonical_document"].update(
        canonical_document_ref=_ref(103), source_identity={"source_object_ref": _ref(109)},
        size_bytes=len(_BODY.encode()))
    return MaterialPreviewPageV1(_NOW, {
        "space": {"space_ref": _ref(1), "state": "active", "audience_kind": "organization_private",
                  "organization_context_ref": "org-one", "use_context": "general_assistance", "access_revision": 1},
        "source": {"source_ref": _ref(100), "access_state": state,
                   "owner_ref": _request().current_user_access_snapshot.user_account_ref,
                   "owner_identity_source": _request().current_user_access_snapshot.identity_source},
        "version": {"source_version_ref": _ref(101), "source_ref": _ref(100), "access_state": state,
                    "rights_basis_ref": "rights-one", "import_package_ref": _ref(108),
                    "rights_expires_at": "2027-01-01T00:00:00Z"},
        "rights": {"basis_ref": "rights-one", "import_package_ref": _ref(108),
                   "rights_effective_at": "2026-01-01T00:00:00Z", "valid_until": None},
        "directories": [{"canonical_document_ref": records["canonical_document"]["canonical_document_ref"],
                         "policy": next(row.to_object() for row in _World().catalog if row.record_kind == "acl_policy")
                         if denied else records["acl_policy"]}],
    }, ({"material": records["material"], "document": records["canonical_document"],
         "binding": records["material_acl_binding"], "policy": records["acl_policy"]},), None)


def test_preview_before_build_still_uses_deny_first_acl() -> None:
    """没有活动版本也可预览，但显式拒绝优先于同一成员的允许。"""
    snapshot = _request().current_user_access_snapshot
    allowed = authorize_preview_page_v1(_page(), space_ref=_ref(1), source_version_ref=_ref(101), snapshot=snapshot)
    assert len(allowed) == 1
    denied = authorize_preview_page_v1(
        _page(denied=True), space_ref=_ref(1), source_version_ref=_ref(101), snapshot=snapshot)
    assert denied == ()


def test_hidden_directory_denies_preview_and_file_listing_before_empty_page() -> None:
    """已确认权利也不能公开隐藏资料的空页或游标；目录拒绝不因材料允许而消失。"""
    page = _page()
    document = page.materials[0]["document"]
    assert isinstance(document, dict)
    directories: list[dict[str, object]] = [{
        "canonical_document_ref": document["canonical_document_ref"],
        "policy": _page(denied=True).materials[0]["policy"],
    }]
    header = dict(page.header, directories=directories)
    hidden = replace(page, header=header, next_after_ref=_ref(250))
    snapshot = _request().current_user_access_snapshot
    with pytest.raises(MaterialPreviewError, match="source_preview_unavailable"):
        authorize_preview_page_v1(hidden, space_ref=_ref(1), source_version_ref=_ref(101), snapshot=snapshot)
    with pytest.raises(MaterialPreviewError, match="source_preview_unavailable"):
        authorize_preview_files_v1(SourceFilesSnapshotV1(page.observed_at, header, ()),
                                  space_ref=_ref(1), source_version_ref=_ref(101), snapshot=snapshot)
    directories.append({"canonical_document_ref": _ref(251), "policy": page.materials[0]["policy"]})
    assert authorize_preview_page_v1(hidden, space_ref=_ref(1), source_version_ref=_ref(101), snapshot=snapshot) == ()


@pytest.mark.parametrize(("partial", "public"), ((False, False), (True, False), (False, True)))
def test_original_requires_all_material_policies_and_public_scope(partial: bool, public: bool) -> None:
    """原件须拥有每一份材料的许可；拒绝整件下载不影响其他获准片段，公共空间也核 ACL。"""
    page = _page()
    header: Any = page.header
    snapshot = _request().current_user_access_snapshot
    policy = page.materials[0]["policy"]
    other = _page(denied=partial).materials[0]["policy"]
    if public:
        header["space"].update(audience_kind="platform_public", organization_context_ref=None)
        for raw in (policy, other):
            assert isinstance(raw, dict)
            raw.update(policy_kind="space_authenticated", allow_user_account_refs=[])
            canonical = query_canonical_policy_v1(raw, space_ref=_ref(1))
            del canonical["canonical_digest"]
            raw["canonical_digest_hex"] = hashlib.sha256(canonical_json_bytes_v1(canonical)).hexdigest()
    files = SourceFilesSnapshotV1(page.observed_at, page.header, ({
        "object": {"source_object_ref": _ref(150), "source_version_ref": _ref(101),
                   "original_filename": "原文.pdf", "media_type": "application/pdf", "object_digest_hex": "a" * 64},
        "directory_policy": policy, "policies": [policy, other], "binding_revisions": [1, 1],
    },))
    assert len(authorize_preview_page_v1(page, space_ref=_ref(1), source_version_ref=_ref(101), snapshot=snapshot)) == 1
    originals = authorize_preview_files_v1(files, space_ref=_ref(1), source_version_ref=_ref(101), snapshot=snapshot)
    assert len(originals) == 1 and originals[0].allowed is not partial


@pytest.mark.parametrize("administrator", (False, True))
def test_original_directory_expiry_excludes_denied_materials(administrator: bool) -> None:
    """目录可见但正文失权时，失权材料的旧期限不清空文件目录或另一获准原件。"""
    page = _page()
    header: Any = page.header
    header["version"]["rights_expires_at"] = (_NOW + timedelta(seconds=40)).isoformat()
    header["rights"]["valid_until"] = (_NOW + timedelta(seconds=30)).isoformat()
    policy: Any = page.materials[0]["policy"]
    directory, expired = (dict(policy), dict(policy))
    for raw, seconds in ((directory, 20), (expired, -1)):
        raw["expires_at"] = (_NOW + timedelta(seconds=seconds)).isoformat()
        canonical = query_canonical_policy_v1(raw, space_ref=_ref(1))
        del canonical["canonical_digest"]
        raw["canonical_digest_hex"] = hashlib.sha256(canonical_json_bytes_v1(canonical)).hexdigest()
    files = SourceFilesSnapshotV1(_NOW, header, tuple({
        "object": {"source_object_ref": _ref(150 + index), "source_version_ref": _ref(101),
                   "original_filename": f"原文-{index}.pdf", "media_type": "application/pdf",
                   "object_digest_hex": "a" * 64},
        "directory_policy": directory, "policies": [material_policy], "binding_revisions": [1],
    } for index, material_policy in enumerate((policy, expired))))
    snapshot = _request().current_user_access_snapshot
    if administrator:
        snapshot = replace(snapshot, effective_scope_refs=tuple(sorted(management_scope_refs_v1(
            ManagementRoleV1.ORGANIZATION_ADMIN))))
    originals = authorize_preview_files_v1(files, space_ref=_ref(1), source_version_ref=_ref(101), snapshot=snapshot)
    assert [item.allowed for item in originals] == [True, administrator]
    access = _file_access(files, originals, space_ref=_ref(1), source_version_ref=_ref(101), snapshot=snapshot)
    expected = _NOW + timedelta(seconds=30 if administrator else 20)
    assert all(item.expires_at == expected for item in originals) and access.expires_at == expected
    if not administrator:
        broken = {**files.files[1], "policies": [expired, {}]}
        with pytest.raises(KnowledgeQueryFailure):
            authorize_preview_files_v1(replace(files, files=(files.files[0], broken)),
                space_ref=_ref(1), source_version_ref=_ref(101), snapshot=snapshot)


def test_empty_original_directory_keeps_source_rights_deadline() -> None:
    """当前没有原件可列出时，目录授权仍受同份来源权利和账户期限约束。"""
    page = _page()
    header: Any = page.header
    header["version"]["rights_expires_at"] = (_NOW + timedelta(seconds=1)).isoformat()
    files = SourceFilesSnapshotV1(_NOW, header, ())
    snapshot = _request().current_user_access_snapshot
    originals = authorize_preview_files_v1(files, space_ref=_ref(1), source_version_ref=_ref(101), snapshot=snapshot)
    assert originals == ()
    assert _file_access(files, originals, space_ref=_ref(1), source_version_ref=_ref(101),
        snapshot=snapshot).expires_at == _NOW + timedelta(seconds=1)


@pytest.mark.parametrize("expiry", ("rights", "directory", "material", "unrelated", "slow_initial", "slow_renewal"))
def test_original_stream_respects_selected_authorization_deadline(
    monkeypatch: pytest.MonkeyPatch, expiry: str,
) -> None:
    """迟到数据块和核权耗时不能越过已知截止；另一原件的更短期限不限制当前下载。"""
    async def scenario() -> None:
        elapsed = 0.0
        checks: list[float] = []
        delivered: list[bytes] = []
        closed = False
        page = _page()
        header: Any = page.header
        if expiry in {"rights", "slow_initial", "slow_renewal"}:
            header["version"]["rights_expires_at"] = (
                _NOW + timedelta(seconds=3 if expiry == "slow_renewal" else 1)).isoformat()
        policy: Any = page.materials[0]["policy"]
        expiring = dict(policy, expires_at=(_NOW + timedelta(seconds=1)).isoformat())
        canonical = query_canonical_policy_v1(expiring, space_ref=_ref(1))
        del canonical["canonical_digest"]
        expiring["canonical_digest_hex"] = hashlib.sha256(canonical_json_bytes_v1(canonical)).hexdigest()

        class Catalog:
            async def files(self, *, space_ref: str, source_version_ref: str) -> SourceFilesSnapshotV1:
                nonlocal elapsed
                observed = elapsed
                checks.append(observed)
                if (expiry == "slow_initial" and len(checks) == 2
                        or expiry == "slow_renewal" and len(checks) == 3):
                    elapsed += 1.5
                return SourceFilesSnapshotV1(_NOW + timedelta(seconds=observed), header, tuple({
                    "object": {"source_object_ref": _ref(150 + index), "source_version_ref": source_version_ref,
                               "original_filename": "原文.pdf", "media_type": "application/pdf",
                               "object_digest_hex": hashlib.sha256(b"AB").hexdigest()},
                    "directory_policy": expiring if expiry == "directory" else policy,
                    "policies": [expiring if expiry == "material" or index else policy], "binding_revisions": [1],
                } for index in range(2 if expiry == "unrelated" else 1)))

        class Contexts:
            def contexts(self, _session: object) -> None:
                return None

            async def current_knowledge_access_snapshot(self, _context: object) -> Any:
                return replace(_request().current_user_access_snapshot, created_at=_NOW + timedelta(seconds=elapsed))

        class Reader:
            @asynccontextmanager
            async def original(self, space_ref: str, digest: str) -> AsyncIterator[OriginalContent]:
                nonlocal closed
                async def chunks() -> AsyncIterator[bytes]:
                    nonlocal elapsed
                    elapsed = max(elapsed, 0.5)
                    yield b"A"
                    elapsed = max(elapsed, 2.5 if expiry == "slow_renewal" else 1.5)
                    yield b"B"
                try:
                    yield OriginalContent(2, chunks())
                finally:
                    closed = True

        app = FastAPI()
        # 故障注入替身：替代账户快照读取、目录传输、文件字节源及单调时钟，正式路由与授权照常执行。
        register_preview_routes(app, contexts=Contexts(), catalog=Catalog(), material_reader=Reader())  # type: ignore[arg-type]
        monkeypatch.setattr(preview_routes, "time", SimpleNamespace(monotonic=lambda: elapsed))
        request = Request({"type": "http", "state": {"workbench_session": AccountSession(
            "session-one", "user-one", "user-one", "space", 1, 1, "org-one", "fixture-dept",
            AccountRole.MEMBER, "csrf", 1, 1)}})
        endpoint = next(route.endpoint for route in app.routes
                        if isinstance(route, APIRoute) and route.operation_id == "businessWorkbenchSourceOriginal")

        async def consume() -> None:
            response = await endpoint(request=request, space_ref=_ref(1), source_version_ref=_ref(101),
                                      source_object_ref=_ref(150))
            try:
                async for chunk in response.body_iterator:
                    delivered.append(chunk)
            finally:
                await response.background()

        if expiry == "unrelated":
            await consume()
            assert delivered == [b"A", b"B"] and len(checks) == 2
        else:
            with pytest.raises((MaterialPreviewError, KnowledgeManagementError), match="source_preview_unavailable"):
                await consume()
            assert delivered == ([] if expiry == "slow_initial" else [b"A"])
        assert closed

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ("original", "batch"))
def test_preview_reaps_real_paused_stdout_on_early_exit_or_cancellation(
    monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    """小管道缓冲形成真实背压；原件提前退出和批量请求取消都必须排空并回收进程。"""
    async def scenario() -> None:
        ready, release = asyncio.Event(), asyncio.Event()
        processes: list[asyncio.subprocess.Process] = []
        digest = "sha256:" + hashlib.sha256(b"x" * 3072).hexdigest()
        script = (
            "import json,os,sys,threading;sys.stdin.buffer.read();body=b'x'*3072;"
            "header=json.dumps({'size_bytes':len(body),'digest':sys.argv[1]}).encode()+b'\\n';"
            "os.write(1,header+body if sys.argv[2]=='original' else body);threading.Event().wait()"
        )

        async def launch(_space_ref: str, *, helper_path: Path) -> asyncio.subprocess.Process:
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-IBS", "-c", script, digest, mode,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, limit=1024,
            )
            processes.append(process)
            if mode == "batch":
                assert process.stdout is not None
                read = process.stdout.read
                first = True

                async def read_output(count: int = -1) -> bytes:
                    nonlocal first
                    if first:
                        first = False
                        head = await read(1)
                        ready.set()
                        # 首字节来自真实管道；只固定消费者取消时刻，不替换进程回收。
                        await release.wait()
                        return head + await read(count - 1 if count > 0 else count)
                    return await read(count)

                monkeypatch.setattr(process.stdout, "read", read_output)
            return process

        async def consume() -> None:
            helper = Path("/fixture/read-preview")
            if mode == "original":
                async with preview_io.open_original_content("space-ref", digest, helper_path=helper):
                    ready.set()
                    await release.wait()
            else:
                await preview_io._read_material_batch("space-ref", {}, helper_path=helper)

        monkeypatch.setattr(preview_io, "_launch_reader", launch)
        caller = asyncio.create_task(consume())
        try:
            await asyncio.wait_for(ready.wait(), timeout=3)
            assert len(processes) == 1 and processes[0].returncode is None
            if mode == "original":
                release.set()
            else:
                caller.cancel("request_closed")
            completed, _ = await asyncio.wait({caller}, timeout=1)
            assert completed, "暂停的 stdout 不得使已经终止的子进程无法回收"
            if mode == "batch":
                with pytest.raises(asyncio.CancelledError) as caught:
                    await caller
                assert caught.value.args == ("request_closed",)
            else:
                await caller
            assert processes[0].returncode is not None
        finally:
            # 失败反例也排空真实管道并回收进程，不依赖测试框架取消来清场。
            release.set()
            for process in processes:
                if process.returncode is None:
                    process.kill()
                assert process.stdout is not None
                await asyncio.wait_for(process.stdout.read(), timeout=3)
                await asyncio.wait_for(process.wait(), timeout=3)
            if not caller.done():
                caller.cancel()
            await asyncio.wait_for(asyncio.gather(caller, return_exceptions=True), timeout=3)

    asyncio.run(scenario())


@pytest.mark.anyio
async def test_original_waits_for_shared_preview_capacity_and_checks_rights_on_admission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """解析正文占满时原件可等待。超额及取消均不开始核权，排队期间撤权仍拒绝原件。"""
    release = asyncio.Event()
    async def hold_page(*args: object, **kwargs: object) -> None:
        await release.wait()
    monkeypatch.setattr(preview_routes, "read_preview_page", hold_page)
    contexts = Mock()
    contexts.current_knowledge_access_snapshot = AsyncMock(return_value=_request().current_user_access_snapshot)
    catalog = Mock()
    catalog.files = AsyncMock()
    app = FastAPI()
    register_preview_routes(app, contexts=contexts, catalog=catalog, material_reader=Mock())
    routes = {route.operation_id: route.endpoint for route in app.routes if isinstance(route, APIRoute)}
    request = Request({"type": "http", "state": {"workbench_session": AccountSession(
        "session-one", "user-one", "user-one", "space", 1, 1, "org-one", "fixture-dept",
        AccountRole.MEMBER, "csrf", 1, 1)}})
    bound = dict(request=request, space_ref=_ref(1), source_version_ref=_ref(101))
    running = [asyncio.create_task(routes["businessWorkbenchSourcePreview"](**bound, response=Response()))
               for _ in range(2)]
    async def original() -> None:
        await routes["businessWorkbenchSourceOriginal"](**bound, source_object_ref=_ref(150))
    waiting = asyncio.create_task(original())
    cancelled = asyncio.create_task(original())
    await asyncio.sleep(0)
    try:
        with pytest.raises(KnowledgeManagementError, match="source_preview_busy") as full:
            await original()
        assert full.value.status == 429
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        contexts.current_knowledge_access_snapshot.assert_not_awaited()
        catalog.files.side_effect = MaterialPreviewError("source_preview_unavailable")
    finally:
        release.set()
        await asyncio.gather(*running)
    with pytest.raises(KnowledgeManagementError, match="source_preview_unavailable") as revoked:
        await waiting
    assert revoked.value.status == 403
    contexts.current_knowledge_access_snapshot.assert_awaited_once()


@pytest.mark.parametrize("ending", ("success", "nonzero", "extra", "stalled_exit"))
def test_original_stream_releases_last_chunk_only_after_helper_success(
    monkeypatch: pytest.MonkeyPatch, ending: str,
) -> None:
    """末块须等待输出边界和退出状态确认；helper 失败时不能凑满声明的文件长度。"""
    async def scenario() -> None:
        body = b"original" * 10000
        digest = "sha256:" + hashlib.sha256(body).hexdigest()
        stdout = asyncio.StreamReader()
        stdout.feed_data(json.dumps({"size_bytes": len(body), "digest": digest}).encode() + b"\n"
                         + body + (b"extra" if ending == "extra" else b""))
        stdout.feed_eof()
        process = Mock(spec=asyncio.subprocess.Process, stdout=stdout,
                       stdin=Mock(spec=asyncio.StreamWriter), returncode=None)

        async def finish() -> int:
            if process.returncode is None and ending == "stalled_exit":
                await asyncio.Event().wait()
            if process.returncode is None:
                process.returncode = 1 if ending == "nonzero" else 0
            return int(process.returncode)

        process.wait = AsyncMock(side_effect=finish)
        process.kill.side_effect = lambda: setattr(process, "returncode", -9)
        monkeypatch.setattr(preview_io, "_launch_reader", AsyncMock(return_value=process))
        monkeypatch.setattr(preview_io, "_ORIGINAL_IO_IDLE_SECONDS", 0.01)
        delivered = bytearray()

        async def consume() -> None:
            async with (
                asyncio.timeout(0.5),
                preview_io.open_original_content(
                    "space-ref", digest, helper_path=Path("read-preview"),
                ) as content,
            ):
                assert content.size_bytes == len(body)
                async for chunk in content.chunks:
                    assert len(chunk) <= 65536
                    delivered.extend(chunk)
                    if ending == "success" and len(delivered) == len(body):
                        assert process.wait.await_count == 1 and process.returncode == 0

        if ending == "success":
            await consume()
            assert delivered == body
        else:
            code = ("source_preview_content_unavailable" if ending == "stalled_exit"
                    else "source_preview_content_invalid")
            with pytest.raises(MaterialContentReadError, match=code):
                await consume()
            assert 0 < len(delivered) < len(body) and body.startswith(delivered)
            if ending == "stalled_exit":
                process.kill.assert_called_once()
                assert process.returncode == -9
        assert process.returncode is not None

    asyncio.run(scenario())


def test_pending_rights_preview_is_private_and_keeps_current_acl() -> None:
    """普通成员预览待确认资料须为原归属人，并满足当前 ACL；更新操作者不替换原归属。"""
    snapshot = _request().current_user_access_snapshot
    for denied in (False, True):
        page = _page(denied=denied)
        header: Any = page.header
        header["rights"] = None
        header["version"].update(rights_state="pending_confirmation", rights_basis_ref=None,
                                 rights_expires_at=None, producer_ref=snapshot.user_account_ref,
                                 producer_identity_source=snapshot.identity_source)
        selected = authorize_preview_page_v1(page, space_ref=_ref(1), source_version_ref=_ref(101), snapshot=snapshot)
        assert len(selected) == (0 if denied else 1)
        with pytest.raises(MaterialPreviewError, match="source_preview_unavailable"):
            authorize_preview_page_v1(page, space_ref=_ref(1), source_version_ref=_ref(101),
                                      snapshot=replace(snapshot, user_account_ref="another-account"))


@pytest.mark.parametrize("role,organization,allowed", [
    (ManagementRoleV1.MEMBER, "org-one", False),
    (ManagementRoleV1.ORGANIZATION_ADMIN, "org-one", True),
    (ManagementRoleV1.ORGANIZATION_ADMIN, "another-org", False),
    (ManagementRoleV1.PLATFORM_ADMIN, "another-org", True),
])
@pytest.mark.parametrize("pending_rights", [False, True])
def test_administrator_read_scope_keeps_ownership_and_source_lifecycle(
    role: ManagementRoleV1, organization: str, allowed: bool, pending_rights: bool,
) -> None:
    """管理读取独立于成员分享；跨组织隔离、原归属与资料撤回仍由同一预览入口核验。"""
    page = _page(denied=True)
    header: Any = page.header
    snapshot = replace(_request().current_user_access_snapshot, user_account_ref="administrator",
                       organization_context_ref=organization,
                       effective_scope_refs=tuple(sorted(management_scope_refs_v1(role))))
    if pending_rights:
        header["rights"] = None
        header["version"].update(rights_state="pending_confirmation", rights_basis_ref=None, rights_expires_at=None,
                                  producer_ref="latest-editor", producer_identity_source="workbench")
    if allowed:
        assert len(authorize_preview_page_v1(
            page, space_ref=_ref(1), source_version_ref=_ref(101), snapshot=snapshot,
        )) == 1
        header["source"]["access_state"] = "revoked"
    with pytest.raises(MaterialPreviewError, match="source_preview_unavailable"):
        authorize_preview_page_v1(page, space_ref=_ref(1), source_version_ref=_ref(101), snapshot=snapshot)


@pytest.mark.parametrize((
    "role", "directory_seconds", "material_seconds", "version_seconds", "rights_seconds", "expected",
), (
    pytest.param(ManagementRoleV1.MEMBER, 1, 20, 40, 30, 1, id="member-directory"),
    pytest.param(ManagementRoleV1.MEMBER, 20, 1, 40, 30, 1, id="member-material"),
    pytest.param(ManagementRoleV1.ORGANIZATION_ADMIN, -1, -1, 40, 30, 30, id="admin-rights"),
    pytest.param(ManagementRoleV1.ORGANIZATION_ADMIN, -1, -1, 1, 30, 1, id="admin-version-rights"),
    pytest.param(ManagementRoleV1.ORGANIZATION_ADMIN, -1, -1, 80, 90, 60, id="admin-account"),
))
def test_preview_access_expiry_tracks_effective_authorization(
    role: ManagementRoleV1, directory_seconds: int, material_seconds: int, version_seconds: int,
    rights_seconds: int, expected: int,
) -> None:
    """所选目录和材料限制成员读取；管理读取仍遵守权利与账户期限，不采用成员 ACL 的过期时间。"""
    page = _page()
    header: Any = page.header
    row: Any = page.materials[0]
    directory = dict(row["policy"])
    unrelated = dict(row["policy"])
    directory["acl_policy_ref"], unrelated["acl_policy_ref"] = _ref(197), _ref(198)
    header["directories"] = [
        {"canonical_document_ref": row["material"]["canonical_document_ref"], "policy": directory},
        {"canonical_document_ref": _ref(199), "policy": unrelated},
    ]
    for policy, seconds in ((directory, directory_seconds), (row["policy"], material_seconds), (unrelated, -1)):
        policy["expires_at"] = (_NOW + timedelta(seconds=seconds)).isoformat()
        canonical = query_canonical_policy_v1(policy, space_ref=_ref(1))
        del canonical["canonical_digest"]
        policy["canonical_digest_hex"] = hashlib.sha256(canonical_json_bytes_v1(canonical)).hexdigest()
    header["version"]["rights_expires_at"] = (_NOW + timedelta(seconds=version_seconds)).isoformat()
    header["rights"]["valid_until"] = (_NOW + timedelta(seconds=rights_seconds)).isoformat()
    snapshot = replace(_request().current_user_access_snapshot,
                       effective_scope_refs=tuple(sorted(management_scope_refs_v1(role))))
    selected = authorize_preview_page_v1(page, space_ref=_ref(1), source_version_ref=_ref(101), snapshot=snapshot)
    access = _access(page, selected, space_ref=_ref(1), source_version_ref=_ref(101), after_ref=None, snapshot=snapshot)
    assert len(selected) == 1
    assert access.expires_at == _NOW + timedelta(seconds=expected)


@pytest.mark.parametrize("condition", ["recycled", "revoked", "expired", "wrong_organization", "pending"])
def test_preview_blocks_current_access_changes(condition: str) -> None:
    """来源状态、期限、组织及未完成的访问变化都在正文读取前拒绝。"""
    page = _page(state=condition if condition in {"recycled", "revoked"} else "readable")
    header: Any = page.header
    snapshot = _request().current_user_access_snapshot
    if condition == "expired":
        header["version"]["rights_expires_at"] = _NOW.isoformat()
    elif condition == "pending":
        header["space"]["pending_access_revision"] = 2
    elif condition == "wrong_organization":
        snapshot = replace(snapshot, organization_context_ref="another-org")
    with pytest.raises(MaterialPreviewError, match="source_preview_unavailable"):
        authorize_preview_page_v1(page, space_ref=_ref(1), source_version_ref=_ref(101), snapshot=snapshot)


@pytest.mark.anyio
@pytest.mark.parametrize("recycled", [False, True])
async def test_preview_rechecks_session_before_current_catalog(
    recycled: bool,
) -> None:
    """新快照须在数据库观测之前形成；读正文时发生回收则丢弃已读取内容。"""
    first, second = _page(), _page(state="recycled" if recycled else "readable")
    # 负向类型测试：刻意篡改已验证页面头中的访问修订，验证后续会话复核拒绝旧观测。
    second.header["space"]["access_revision"] = 99  # type: ignore[index]
    calls: list[str] = []

    async def read_catalog_page() -> MaterialPreviewPageV1:
        calls.append("catalog")
        value = first if calls.count("catalog") == 1 else second
        return replace(value, observed_at=_NOW+timedelta(seconds=len(calls)))

    class Catalog:
        async def page(self, *, space_ref: str, source_version_ref: str,
                       after_ref: str | None = None) -> MaterialPreviewPageV1:
            return await read_catalog_page()

    async def read(*_args: object) -> list[PreviewText]:
        calls.append("body")
        return [PreviewText("must never appear in response", False)]

    class Contexts:
        def contexts(self, _session: object) -> None:
            return None

        async def current_knowledge_access_snapshot(self, _context: object) -> Any:
            calls.append("session")
            return replace(_request().current_user_access_snapshot, created_at=_NOW+timedelta(seconds=len(calls)))

    app = FastAPI()
    # 故障注入替身：最小上下文对象只实现预览路由消费的方法，不伪装完整生产 provider。
    register_preview_routes(app, contexts=Contexts(), catalog=Catalog(), material_reader=SimpleNamespace(previews=read))  # type: ignore[arg-type]

    @app.middleware("http")
    async def session(request: Any, next_handler: Any) -> Any:
        request.state.workbench_session = AccountSession(
            'session-one',
            'user-one',
            'admin',
            'space',
            1,
            1,
            'org-one',
            'fixture-dept',
            AccountRole.PLATFORM_ADMIN,
            'csrf',
            1,
            1,
        )
        return await next_handler(request)

    @app.exception_handler(KnowledgeManagementError)
    async def error(_request: Any, failure: KnowledgeManagementError) -> JSONResponse:
        return JSONResponse({"reason": failure.reason}, status_code=failure.status)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client:
        path = f"/business-workbench-api/v1/knowledge/spaces/{_ref(1)}/source-versions/{_ref(101)}/preview"
        response = await client.get(path)
        before = list(calls)
        renewal = await client.get(path + "/access")
        assert calls[len(before):] == ["session", "catalog"]
        assert renewal.status_code == (403 if recycled else 200)
        if not recycled:
            assert renewal.json()["content_binding_digest"] == response.json()["content_binding_digest"]
            assert "items" not in renewal.json() and renewal.json()["access_revision"] == "99"
    assert response.status_code == (403 if recycled else 200)
    assert ("must never appear" not in response.text) == recycled
    assert before == ["session", "catalog", "body", "session", "catalog"]


@pytest.mark.skipif(os.name != "posix", reason="CAS 稳定文件身份仅在 POSIX 运行")
def test_preview_verifies_full_digest_and_cuts_only_complete_utf8(tmp_path: Path) -> None:
    """正文前缀不改变材料类型；截断只到完整码点，后续篡改仍须由完整摘要发现。"""
    prefix = b'{"cells":'
    body = prefix + b"a"*(4095-len(prefix)) + "中文尾部".encode() + b"z"*100
    digest = hashlib.sha256(body).hexdigest()
    root = tmp_path / "cas"
    target = root / "sha256" / digest[:2] / digest[2:4] / digest
    target.parent.mkdir(parents=True)
    for directory in (root, *target.parents[:3]):
        directory.chmod(0o700)
    target.write_bytes(body)
    target.chmod(0o400)
    batch = [{"digest": "sha256:"+digest, "size_bytes": len(body), "material_kind": "prose"}]
    expected = [{"text": body[:4095].decode(), "truncated": True}]
    assert read_cas_preview_batch(root=root, owner_uid=os.geteuid(), items=batch) == expected
    output = BytesIO()
    stream_cas_original(root=root, owner_uid=os.geteuid(), items=[{"digest": "sha256:" + digest}], output=output)
    metadata, original = output.getvalue().split(b"\n", 1)
    assert original == body and hashlib.sha256(original).hexdigest() == digest
    assert b'"size_bytes"' in metadata
    with pytest.raises(ContentAddressedStoreError):
        read_cas_preview_batch(root=root, owner_uid=os.geteuid()+1, items=batch)
    target.chmod(0o600)
    target.write_bytes(body[:-1]+b"y")
    target.chmod(0o400)
    with pytest.raises(ValueError, match="preview_content_digest_changed"):
        read_cas_preview_batch(root=root, owner_uid=os.geteuid(), items=batch)


def test_stored_slices_use_persisted_ranges_and_check_each_digest(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """正文按已存范围读取，编码前缀不触发表格解析；允许重叠，摘要改变仍整页拒绝。"""
    first, second, third = '{"cells": 普通文字。', "第二段。", "第三段。"
    body = (first + second + third).encode()
    monkeypatch.setattr(
        "knowledge_base.adapters.filesystem.materials.PosixContentAddressedStore", lambda **kwargs: object()
    )
    monkeypatch.setattr(
        "knowledge_base.adapters.filesystem.materials._verified_material_chunks", lambda *args: iter((body,))
    )
    ranges = [
        {
            "start_byte": start,
            "end_byte_exclusive": end,
            "digest": "sha256:" + hashlib.sha256(body[start:end]).hexdigest(),
            "unit_kind": "prose",
        }
        for start, end in ((0, len((first + second).encode())), (len(first.encode()), len(body)))
    ]
    payload = [{"digest": "sha256:" + hashlib.sha256(body).hexdigest(), "size_bytes": len(body), "ranges": ranges}]
    result = read_stored_slice_batch(root=tmp_path, owner_uid=1, items=payload)
    assert [item["text"] for item in result] == [first + second, second + third]
    ranges[1]["digest"] = "sha256:" + "0" * 64
    with pytest.raises(ValueError, match="stored_slice_digest_changed"):
        read_stored_slice_batch(root=tmp_path, owner_uid=1, items=payload)


@pytest.mark.parametrize(
    "failure", (ValueError("programmer_error"), OSError("outside_reader"), PermissionError("denied"))
)
def test_preview_boundary_preserves_unknown_and_permission_failures(failure: Exception) -> None:
    """未知程序异常和授权拒绝必须保留原类型，不能冒充正文读取不可用。"""
    from business_workbench.preview import _preview_errors

    with pytest.raises(type(failure)) as caught, _preview_errors():
        raise failure
    assert caught.value is failure


def test_preview_reader_failure_maps_to_fixed_unavailable_reason() -> None:
    """只有固定 helper 的已分类读取失败投影为脱敏 503，并保留原异常关联。"""
    from business_workbench.preview import _preview_errors
    from business_workbench.preview_io import MaterialContentReadError

    original = MaterialContentReadError("source_preview_content_invalid")
    with pytest.raises(KnowledgeManagementError) as caught, _preview_errors():
        raise original
    assert caught.value.reason == "source_preview_content_unavailable" and caught.value.status == 503
    assert caught.value.__cause__ is original


def test_native_table_preview_and_evaluation_keep_their_distinct_ranges(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """预览投影真实索引片段，评测读完整行；两者均回到同一父材料核原字节。"""
    from knowledge_base.domain.foundation.content import TableFragmentSegmentV1
    from tests.unit.knowledge_base.build._segmentation_test_support import (
        _scalar_segmentation,
        _ScalarTokenizer,
        _table_row,
    )
    original = _table_row(1, '正文\n含"引号"和\\路径' * 80)
    raw = original.encode()
    monkeypatch.setattr(
        "knowledge_base.adapters.filesystem.materials.PosixContentAddressedStore", lambda **kwargs: object()
    )
    monkeypatch.setattr(
        "knowledge_base.adapters.filesystem.materials._verified_material_chunks", lambda *args: iter((raw,))
    )
    segmentation = _scalar_segmentation(_ScalarTokenizer())
    parts = segmentation.segment_table_cells(canonical_table_text=original)
    assert all(isinstance(part, TableFragmentSegmentV1) for part in parts)
    ranges = [{"start_byte": part.start_byte, "end_byte_exclusive": part.end_byte_exclusive,
               "digest": "sha256:" + hashlib.sha256(part.text.encode()).hexdigest(), "unit_kind": "table_fragment"}
              for part in parts[:10]]
    identity = {"digest": "sha256:" + hashlib.sha256(raw).hexdigest(), "size_bytes": len(raw)}
    preview = read_cas_preview_batch(root=tmp_path, owner_uid=1, items=[identity | {"material_kind": "table"}])[0]
    assert preview["text"].startswith("核验𠀋，第 1—1 行\nA1 · 正文") and "source_digest" not in preview["text"]
    result = read_stored_slice_batch(root=tmp_path, owner_uid=1, items=[identity | {"ranges": ranges}])
    assert [view["text"] for view in result] == [part.retrieval_text for part in parts[:10]
                                               if isinstance(part, TableFragmentSegmentV1)]
    assert all('source_digest' not in view["text"] for view in result)
    evaluation = read_cas_segment_batch(root=tmp_path, owner_uid=1, segmentation=segmentation,
        items=[identity | {"material_kind": "table", "after_start_byte": None}])[0]
    assert evaluation["items"] == [{"start_byte": 0, "end_byte_exclusive": len(raw), "text": original}]
    assert evaluation["non_retrievable_count"] == 0 and evaluation["next_start_byte"] is None


@pytest.mark.parametrize("name", ("read-preview", "other-program"))
def test_preview_reader_command_requires_bound_helper_role(tmp_path: Path, name: str) -> None:
    """构造命令不执行程序；固定角色以外的绝对路径与相对路径均拒绝。"""
    from lyraflock_server.native.material_reader import _preview_reader_command

    selected = tmp_path / name
    if name == "read-preview":
        assert _preview_reader_command(selected, "space-ref") == (str(selected), "space-ref")
    else:
        with pytest.raises(ValueError, match="workbench_preview_helper_path_invalid"):
            _preview_reader_command(selected, "space-ref")
    with pytest.raises(ValueError, match="workbench_preview_helper_path_invalid"):
        _preview_reader_command(Path("read-preview"), "space-ref")
