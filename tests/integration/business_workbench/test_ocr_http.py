"""真实数据库、PluginManager 和 HTTP 路由贯通；模型响应和入口身份使用合成数据。"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

import httpx2
import pytest
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from agent_contracts.observability.diagnostics import DiagnosticEvent
from app.infrastructure.postgres import PostgresDatabase
from business_workbench.accounts import AccountError, AccountOperationReader, AccountSession
from business_workbench.ocr.contracts import BatchView
from business_workbench.ocr.routes import register_ocr_routes
from business_workbench.ocr.service import OcrService
from tests.ocr_test_support import (
    ACTOR,
    OcrPluginRuntime,
    ocr_configuration,
    opened,
    png,
    request,
    running_plugins,
)

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("prevalidated_windows_private_acl")]


@dataclass
class Runtime:
    service: OcrService
    identity_database: PostgresDatabase
    upstream: OcrPluginRuntime
    diagnostics: list[DiagnosticEvent]
    result_seen: asyncio.Event

    async def revoke(self) -> None:
        async with self.identity_database.transaction() as tx:
            await tx.lock("wb_identity", "security")
            await tx.execute("UPDATE account SET enabled=0 WHERE account_ref=%s", (ACTOR.account_ref,))


@pytest.fixture
async def runtime(tmp_path: Path, postgres_test_databases: dict[str, PostgresDatabase]) -> AsyncIterator[Runtime]:
    async with (
        running_plugins() as upstream,
        opened(tmp_path, postgres_test_databases["wb_ocr"]) as (store, _clock),
        postgres_test_databases["wb_identity"] as accounts,
    ):
        async with accounts.transaction() as tx:
            await tx.execute("INSERT INTO account VALUES(%s,'fixture-member',%s,%s,'member',1,%s,'unused',1,1,0,0)",
                (ACTOR.account_ref, ACTOR.organization_context_ref, ACTOR.department_ref,
                 ACTOR.authorization_space_ref))
        diagnostics: list[DiagnosticEvent] = []
        result_seen = asyncio.Event()

        def record(event: DiagnosticEvent) -> None:
            diagnostics.append(event)
            if isinstance(event.context, dict) and event.context["phase"] == "result":
                result_seen.set()

        service = OcrService(store, upstream.plugins, AccountOperationReader(accounts),
                             configuration=ocr_configuration, diagnostic_emitter=record)
        try:
            await service.astart()
            yield Runtime(service, accounts, upstream, diagnostics, result_seen)
        finally:
            upstream.release.set()
            await service.aclose()


async def settled(service: OcrService, reference: str) -> BatchView:
    """只等实际状态提交；超时限制用于诊断，不用固定长睡眠代替完成信号。"""
    async with asyncio.timeout(5):
        while True:
            view = await service.store.read_batch(reference, ACTOR)
            if all(image.latest_attempt is None or image.latest_attempt.state not in {"queued", "running"}
                   for image in view.images):
                return view
            await asyncio.sleep(0.01)


async def test_cancelled_attempt_keeps_its_own_diagnostics_after_retry(runtime: Runtime) -> None:
    """在途传输取消、结果拒收和独立重试均按真实尝试记录。"""
    service = runtime.service
    store = service.store
    body = request()
    batch = await store.create(body, ACTOR, lambda: service.execution(body))
    image = batch.images[0]
    runtime.upstream.release.clear()
    await store.upload(batch.batch_ref, image.image_ref, png(), ACTOR)
    await store.submit(batch.batch_ref, ACTOR)
    service.notify()
    async with asyncio.timeout(3):
        await runtime.upstream.started.wait()
    await service.cancel(batch.batch_ref, ACTOR, request_trace_id="fixture-cancel-request")
    async with asyncio.timeout(3):
        await runtime.result_seen.wait()
    before = await store.attempts(batch.batch_ref, image.image_ref, ACTOR)
    cancelled, = before.items
    assert cancelled.state == "cancelled" and cancelled.failure_code == "ocr_cancelled"
    cancellation, rejected = runtime.diagnostics[-2:]
    assert cancellation.trace_id == rejected.trace_id == cancelled.attempt_ref
    assert isinstance(cancellation.context, dict)
    assert cancellation.context["request_trace_id"] == "fixture-cancel-request"
    assert rejected.status == "rejected" and isinstance(rejected.context, dict)
    assert rejected.context["reason"] == "ocr_cancelled"
    assert not cancelled.result_available

    retried = await store.retry(batch.batch_ref, image.image_ref, ACTOR)
    runtime.result_seen.clear()
    runtime.upstream.release.set()
    service.notify()
    async with asyncio.timeout(3):
        await runtime.result_seen.wait()
    after = await store.attempts(batch.batch_ref, image.image_ref, ACTOR)
    assert [(item.attempt_ref, item.state) for item in after.items] == [
        (retried, "succeeded"), (cancelled.attempt_ref, "cancelled"),
    ]
    assert runtime.diagnostics[-1].trace_id == retried and runtime.diagnostics[-1].status == "succeeded"


async def test_http_twenty_images_partial_failure_history_and_safe_exports(
    runtime: Runtime, monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = runtime.service
    app = FastAPI()

    async def identity(incoming: Request) -> None:
        incoming.state.trace_id = "fixture-ocr-http"
        incoming.state.workbench_session = AccountSession("fixture-session", ACTOR.account_ref, "fixture-member",
            ACTOR.authorization_space_ref, 1, 1, ACTOR.organization_context_ref, ACTOR.department_ref,
            ACTOR.role, "fixture-csrf", 9999999999, 9999999999)

    @app.middleware("http")
    async def authenticated(incoming: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        await identity(incoming)
        return await call_next(incoming)

    @app.exception_handler(AccountError)
    async def account_error(_request: Request, error: AccountError) -> JSONResponse:
        return JSONResponse({"reason": error.reason}, status_code=error.status)

    register_ocr_routes(app, service=service, revalidate_session=identity)
    root = "/business-workbench-api/v1/ocr"
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app), base_url="https://fixture") as client:
        body = request(20).model_dump(mode="json")
        created = await client.post(root + "/batches", json=body)
        assert created.status_code == 201
        batch = created.json()
        path = root + "/batches/" + batch["batch_ref"]
        assert (await client.post(root + "/batches", json=body)).json()["batch_ref"] == batch["batch_ref"]
        for index, image in enumerate(batch["images"]):
            uploaded = await client.put(path + "/images/" + image["image_ref"] + "/content",
                content=png() if index != 9 else b"broken-image", headers={"Content-Type": "application/octet-stream"})
            assert uploaded.status_code == (204 if index != 9 else 422)
        assert (await client.post(path + "/submit")).status_code == 200
        assert (await client.post(path + "/submit")).status_code == 200
        finished = await settled(service, batch["batch_ref"])
        assert runtime.upstream.calls == 19
        assert finished.images[9].state == "failed"
        selected = finished.images[0]
        assert selected.latest_attempt is not None and selected.latest_attempt.state == "succeeded"
        image_path = path + "/images/" + selected.image_ref
        result_path = image_path + "/attempts/" + selected.latest_attempt.attempt_ref + "/result"
        assert (await client.get(image_path + "/content")).content == png()
        result = (await client.get(result_path)).json()
        assert result["blocks"][0]["table"]["cells"][-1]["text"] == "(1,234.00)"
        for kind in ("json", "html", "text"):
            exported = await client.get(result_path + "/export", params={"format": kind})
            assert exported.status_code == 200 and "(1,234.00)" in exported.text
            assert exported.headers["cache-control"] == "no-store"
            assert exported.headers["content-disposition"].startswith("attachment;")
            if kind == "html":
                assert '<th rowspan="1" colspan="2">金额</th>' in exported.text
                assert "<script>" not in exported.text and "&lt;script&gt;" in exported.text
        assert (await client.delete(path)).status_code == 204
        assert (await client.get(result_path)).status_code == 404
        recycle = (await client.get(root + "/batches", params={"recycle": "true"})).json()
        assert recycle["items"][0]["batch_ref"] == batch["batch_ref"]
        assert (await client.post(path + "/restore")).status_code == 200
        assert (await client.get(result_path)).json() == result and runtime.upstream.calls == 19
        monkeypatch.setattr(service.plugins, "snapshot", lambda: ())
        assert (await client.post(path + "/submit")).status_code == 200 and runtime.upstream.calls == 19
        denied = await client.post(root + "/batches", json=request().model_dump(mode="json"))
        assert denied.status_code == 503 and denied.json()["reason"] == "ocr_engine_unavailable"
        await runtime.revoke()
        assert (await client.post(path + "/submit")).status_code == 403
        assert (await client.get(result_path)).status_code == 403
