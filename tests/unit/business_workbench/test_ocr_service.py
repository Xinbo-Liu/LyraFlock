"""真实 OCR 服务和插件验证授权、绑定与消费者生命周期；存储边界记录领取及结果采用。"""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from unittest.mock import ANY, Mock, call, create_autospec

import pytest
from pydantic import TypeAdapter

from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.knowledge.primitives import new_uuidv7_v1
from agent_contracts.observability.diagnostics import DiagnosticEvent
from agent_contracts.plugins.models import PluginToolContribution
from app.infrastructure.postgres import PostgresTransaction
from business_workbench.accounts import AccountError, AccountIdentity, AccountOperationReader, OperationActor
from business_workbench.ocr.service import OcrService
from business_workbench.ocr.storage_validation import _validate_execution_metadata
from business_workbench.ocr.store import ClaimedImage, OcrConsumerBusy, OcrResultCommit, OcrStore, _attempt_view
from tests.ocr_test_support import (
    ACTOR,
    BINDING,
    SELECTION,
    OcrPluginRuntime,
    ocr_configuration,
    png,
    running_plugins,
)

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize("corruption", [None, "selection", "actor", "catalog"],
                         ids=["complete", "selection", "actor", "catalog"])
async def test_persisted_ocr_metadata_rejects_ambiguous_json(corruption: str | None) -> None:
    """完整执行样本可不绑定实例修订；重复键不能改变原参数或身份，恢复游标失败后也关闭。"""
    selection = SELECTION.model_copy(update={"configuration_revision": None,
        "parameters": SELECTION.parameters.model_copy(update={"max_new_tokens": 1024})})
    row = {"account_ref": ACTOR.account_ref,
        "actor_json": TypeAdapter(OperationActor).dump_json(ACTOR).decode(),
        "binding_json": dumps_canonical_json(BINDING.document(include_presentations=True)),
        "selection_json": selection.model_dump_json()}
    if corruption == "selection":
        row["selection_json"] = row["selection_json"].replace(
            '"max_new_tokens":1024', '"max_new_tokens":1024,"max_new_tokens":2048')
    elif corruption == "actor":
        field = '"account_ref":' + json.dumps(ACTOR.account_ref)
        row["actor_json"] = row["actor_json"].replace(field, '"account_ref":"other",' + field)
    elif corruption == "catalog":
        binding = BINDING.document(include_presentations=True)
        binding["binding_identity"] = BINDING.binding_identity[:-1] + ',"deployment_revision":"' + "0" * 64 + '"}'
        row["binding_json"] = dumps_canonical_json(binding)
    attempt = {"attempt_ref": new_uuidv7_v1(), "state": "failed", "created_at": 1794412800000000,
        "started_at": None, "finished_at": 1794412800000000, "failure_code": "fixture", "result_bytes": 0,
        "selection_json": row["selection_json"]}
    if corruption == "selection":
        with pytest.raises(ValueError):
            _attempt_view(attempt)
    elif corruption is None:
        assert _attempt_view(attempt).selection == selection
    connection = create_autospec(PostgresTransaction, instance=True, spec_set=True)
    connection.fetch_all.side_effect = ([row], [])
    if corruption is None:
        await _validate_execution_metadata(connection)
    else:
        with pytest.raises(ValueError, match="^ocr_restore_execution_metadata_invalid$"):
            await _validate_execution_metadata(connection)
    assert connection.execute.await_args_list[-1] == call("CLOSE ocr_restore_metadata")


@dataclass
class Runtime:
    service: OcrService
    store: Mock
    accounts: Mock
    upstream: OcrPluginRuntime
    finished: asyncio.Event
    events: list[DiagnosticEvent]
    revoked: bool = False
    checkpoints: int = 0
    saved_in_checkpoint: bool | None = None

    def queue(self, binding: PluginToolContribution | None = None) -> ClaimedImage:
        """设定一次领取结果并唤醒消费者，不模拟批次、额度或数据库状态机。"""
        image = ClaimedImage(new_uuidv7_v1(), new_uuidv7_v1(), new_uuidv7_v1(), ACTOR,
            self.service.binding() if binding is None else binding, SELECTION, "image/png", png(), 98_422)
        self.store.claim.side_effect = (image, None)
        self.service.notify()
        return image


@pytest.fixture
async def runtime() -> AsyncIterator[Runtime]:
    store = create_autospec(OcrStore, instance=True, spec_set=True)
    accounts = create_autospec(AccountOperationReader, instance=True, spec_set=True)
    store.claim.return_value = None
    store.active.return_value = True
    store.acquire_consumer.return_value = ()

    @asynccontextmanager
    async def checkpoint(_actor: OperationActor) -> AsyncIterator[AccountIdentity]:
        if current.revoked:
            raise AccountError("operation_actor_unavailable", 403)
        current.checkpoints += 1
        try:
            yield AccountIdentity(ACTOR.account_ref, "fixture-member", ACTOR.organization_context_ref,
                ACTOR.department_ref, ACTOR.role, True, ACTOR.authorization_space_ref, 1, 1)
        finally:
            current.checkpoints -= 1

    def finish(_reference: str, _owner: str, *, value: bytes | None, degraded: bool,
               failure_code: str | None) -> OcrResultCommit:
        current.saved_in_checkpoint = current.checkpoints > 0
        current.finished.set()
        return OcrResultCommit("failed" if value is None else "degraded" if degraded else "succeeded", failure_code)

    accounts.operation_actor_checkpoint.side_effect = checkpoint
    store.finish.side_effect = finish
    events: list[DiagnosticEvent] = []
    async with running_plugins() as upstream:
        current = Runtime(
            OcrService(store, upstream.plugins, accounts, configuration=ocr_configuration,
                       diagnostic_emitter=lambda event: events.append(event)),
            store,
            accounts,
            upstream,
            asyncio.Event(),
            events,
        )
        try:
            await current.service.astart()
            yield current
        finally:
            upstream.release.set()
            await current.service.aclose()


@pytest.mark.parametrize("shutdown", [False, True])
async def test_expiring_ocr_lease_only_delays_ocr(runtime: Runtime, shutdown: bool) -> None:
    """异常退出后仅等待旧租约，服务关闭可提前结束等待，未取得租约不读取或派发图片。"""
    store = create_autospec(OcrStore, instance=True, spec_set=True)
    store.acquire_consumer.side_effect = (OcrConsumerBusy(30_000_000 if shutdown else 1), ())
    claimed = asyncio.Event()

    async def claim(_owner: str) -> None:
        claimed.set()

    store.claim.side_effect = claim
    service = OcrService(store, runtime.upstream.plugins, runtime.accounts, configuration=ocr_configuration)
    try:
        await service.astart()
        assert not service.accepting
        store.claim.assert_not_awaited()
        if not shutdown:
            await asyncio.wait_for(claimed.wait(), 2)
            assert service.accepting
    finally:
        await asyncio.wait_for(service.aclose(), 2)
    assert store.acquire_consumer.await_count == (1 if shutdown else 2)
    store.release_consumer.assert_awaited_once_with(service.owner)
    assert not service.accepting


@pytest.mark.parametrize("phase", ["allowed", "before", "during"])
async def test_background_rechecks_current_permissions_without_browser(runtime: Runtime, phase: str) -> None:
    """调用前或结果采用前撤权均拒绝正文；成功结果在当前授权检查点内交付存储。"""
    service = runtime.service
    runtime.upstream.release.clear()
    image = runtime.queue()
    if phase == "before":
        runtime.revoked = True
    if phase == "during":
        await asyncio.wait_for(runtime.upstream.started.wait(), 3)
        runtime.revoked = True
    runtime.upstream.release.set()
    await asyncio.wait_for(runtime.finished.wait(), 3)
    runtime.accounts.operation_actor_checkpoint.assert_called_with(ACTOR)
    assert runtime.store.claim.await_args_list
    assert all(args == call(service.owner) for args in runtime.store.claim.await_args_list)
    if phase == "before":
        runtime.store.active.assert_not_awaited()
    else:
        runtime.store.active.assert_awaited_once_with(image.attempt_ref, service.owner)
    assert runtime.upstream.calls == (0 if phase == "before" else 1)
    if phase == "allowed":
        runtime.store.finish.assert_awaited_once_with(image.attempt_ref, service.owner, value=ANY,
                                                     degraded=False, failure_code=None)
        value = runtime.store.finish.await_args.kwargs["value"]
        assert json.loads(value)["blocks"][0]["table"]["cells"][-1]["text"] == "(1,234.00)"
        assert runtime.saved_in_checkpoint is True
    else:
        code = "plugin_authorization_denied" if phase == "before" else "ocr_access_revoked"
        runtime.store.finish.assert_awaited_once_with(image.attempt_ref, service.owner, value=None,
                                                     degraded=False, failure_code=code)
    queue, adopted = runtime.events
    assert queue.trace_id == adopted.trace_id == image.attempt_ref
    assert isinstance(queue.context, dict) and queue.context["duration_ms"] == 98_422
    assert queue.context["image_ref"] == image.image_ref
    assert adopted.status == ("succeeded" if phase == "allowed" else "failed")


@pytest.mark.parametrize("duplicate_catalog", [False, True], ids=["invalid_json", "duplicate_catalog"])
async def test_queued_attempt_cannot_silently_use_changed_plugin_binding(
    runtime: Runtime, duplicate_catalog: bool,
) -> None:
    service = runtime.service
    binding = service.binding()
    identity = (binding.binding_identity[:-1] + ',"deployment_revision":"' + "0" * 64 + '"}'
                if duplicate_catalog else "previous-revision")
    previous = replace(binding, binding_identity=identity)
    image = runtime.queue(previous)
    await asyncio.wait_for(runtime.finished.wait(), 3)
    runtime.store.finish.assert_awaited_once_with(
        image.attempt_ref, service.owner, value=None, degraded=False, failure_code="plugin_contract_changed")
    assert runtime.store.claim.await_args_list
    assert all(args == call(service.owner) for args in runtime.store.claim.await_args_list)
    runtime.store.active.assert_not_awaited()
    assert runtime.upstream.calls == 0


async def test_shutdown_during_claim_defers_unstarted_attempt_for_next_consumer(runtime: Runtime) -> None:
    """关闭先退回未调用的尝试再释放消费者；新消费者启动即处理已有领取项。"""
    service = runtime.service
    claimed, release = asyncio.Event(), asyncio.Event()
    image = runtime.queue()

    async def pause_claim(_owner: str) -> ClaimedImage:
        claimed.set()
        await release.wait()
        return image

    runtime.store.claim.side_effect = pause_claim
    closing = None
    try:
        await asyncio.wait_for(claimed.wait(), 3)
        closing = asyncio.create_task(service.aclose())
        await asyncio.wait_for(service._stop.wait(), 3)
    finally:
        release.set()
        if closing is not None:
            await asyncio.wait_for(closing, 3)
    assert runtime.upstream.calls == 0
    assert runtime.store.claim.await_args_list
    assert all(args == call(service.owner) for args in runtime.store.claim.await_args_list)
    runtime.store.active.assert_not_awaited()
    runtime.store.finish.assert_not_awaited()
    runtime.store.defer_unstarted.assert_awaited_once_with(image.attempt_ref, service.owner)
    runtime.store.release_consumer.assert_awaited_once_with(service.owner)
    assert runtime.store.mock_calls[-2:] == [
        call.defer_unstarted(image.attempt_ref, service.owner), call.release_consumer(service.owner),
    ]

    runtime.store.claim.reset_mock()
    runtime.store.claim.side_effect = (image, None)
    replacement = OcrService(runtime.store, service.plugins, runtime.accounts, configuration=ocr_configuration)
    try:
        await replacement.astart()
        await asyncio.wait_for(runtime.finished.wait(), 3)
        assert runtime.upstream.calls == 1
        assert runtime.store.claim.await_args_list
        assert all(args == call(replacement.owner) for args in runtime.store.claim.await_args_list)
        runtime.store.active.assert_awaited_once_with(image.attempt_ref, replacement.owner)
        runtime.store.finish.assert_awaited_once_with(
            image.attempt_ref, replacement.owner, value=ANY, degraded=False, failure_code=None)
    finally:
        await replacement.aclose()
