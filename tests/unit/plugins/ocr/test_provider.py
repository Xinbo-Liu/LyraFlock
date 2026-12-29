"""经真实 PluginManager 与受控传输执行单图；推理响应与容量放行使用可控替身。"""

import asyncio
import json
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from ipaddress import IPv4Address
from unittest.mock import AsyncMock

import httpx2
import pytest

from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.knowledge.primitives import new_uuidv7_v1
from agent_contracts.observability.diagnostics import DiagnosticEvent
from agent_contracts.plugins.models import PluginBinaryResource, PluginConfiguration
from agent_contracts.plugins.ocr_capabilities import RecognitionCapabilities
from app.application.plugins.configuration import PluginConfigurationService
from app.application.plugins.manager import PluginManager, PluginUnavailable
from app.composition.visual_recognition import InstanceImageReader, _temporarily_offline
from app.schemas.plugin_configuration import PluginConfigurationRevision
from internal_plugins.ocr.configuration import STANDARD_VISION_PREPROCESSING_REVISION, OcrModelDeployment
from internal_plugins.ocr.models import (
    NativeOcrParameters,
    OcrExecutionSelection,
    OcrModelPolicy,
    OcrPluginConfiguration,
    VisionOcrParameters,
)
from internal_plugins.ocr.provider import IMPLEMENTATION_REF, OcrProvider
from model_gateway.admission import ModelResourceAdmission
from safe_upstream import SafeUpstreamJsonClient
from tests.ocr_test_support import NATIVE_MODEL, SELECTION, png
from tests.plugin_test_support import authorized, call_context


@pytest.mark.parametrize(("parameters", "missing_field"), [
    (NativeOcrParameters(max_new_tokens=1024, timeout_seconds=60), "max_new_tokens"),
    (VisionOcrParameters(max_output_tokens=1024, timeout_seconds=60), "max_output_tokens"),
], ids=["native", "vision"])
def test_execution_selection_requires_complete_parameter_documents(
    parameters: NativeOcrParameters | VisionOcrParameters, missing_field: str,
) -> None:
    """执行文档须保留全部参数；配置对象默认值和未绑定实例修订的执行样本有效。"""
    selection = OcrExecutionSelection(configuration_revision=None,
        model=SELECTION.model.model_copy(update={"adapter": parameters.adapter}),
        mode="off", parameters=parameters)
    document = selection.model_dump(mode="json")
    assert OcrExecutionSelection.model_validate_json(json.dumps(document)) == selection
    assert OcrExecutionSelection.model_validate(document) == selection
    policy = OcrModelPolicy.model_validate({"model_ref": "fixture", "parameters": {"adapter": parameters.adapter}})
    assert policy.parameters == type(parameters)()
    document["parameters"].pop(missing_field)
    with pytest.raises(ValueError, match="OCR 执行参数必须完整"):
        OcrExecutionSelection.model_validate_json(json.dumps(document))
    with pytest.raises(ValueError, match="OCR 执行参数必须完整"):
        OcrExecutionSelection.model_validate(document)


@pytest.mark.parametrize("mode", ["normal", "length", "equations", "changed_revision", "bad_image", "oversized_table",
                                 "inference_failed", "output_too_large", "timeout", "untrusted_error"])
def test_authorized_host_call_preserves_native_output_and_fixed_revision(mode: str) -> None:
    """正常和截断结果都保存原文；身份变化与坏图返回有界失败码，不采用新引擎结果。"""
    identity = {"model_revision": "a" * 40, "runtime_revision": "b" * 64,
                "preprocessing_revision": "unlimited-single-image-rgb-exif-v1", "parameters_json": "{}"}
    payload = b"synthetic_image"
    raw = "<PAGE><BLOCK>text[10,10,900,100]<FORK>财务金额 (1,234.00)"
    if mode == "oversized_table":
        raw = "<PAGE><BLOCK>table[0,0,1000,1000]<FORK><table><tr><td>" + "金" * 500000 + "</td></tr></table>"
    if mode == "equations":
        raw += '<BLOCK>equation[10,200,900,300]<FORK>synthetic-formula' * 18
    trace_id = new_uuidv7_v1()
    calls: list[str] = []
    events: list[DiagnosticEvent] = []
    async def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append(request.url.path)
        if request.url.path == "/v1/info":
            assert request.headers["authorization"] == "Bearer initial-test-token"
            return httpx2.Response(200, json=identity)
        assert request.headers["authorization"] == "Bearer rotated-test-token"
        assert request.content == payload and request.headers["content-type"] == "application/octet-stream"
        assert request.headers["x-trace-id"] == trace_id
        if mode in {"bad_image", "inference_failed", "output_too_large", "untrusted_error"}:
            return httpx2.Response(422, json={"detail": "image_invalid" if mode == "bad_image" else mode})
        if mode == "timeout":
            raise httpx2.ReadTimeout("synthetic timeout")
        returned_identity = {**identity, "parameters_json": request.headers["x-ocr-parameters"]}
        if mode == "changed_revision":
            returned_identity["model_revision"] = "c" * 40
        return httpx2.Response(200, json={"identity": returned_identity, "text": raw,
            "finish_reason": "length" if mode == "length" else "stop", "num_pages_out": 1,
            "expected_pages": 1, "elapsed_seconds": 1.2})
    async def resolver(_host: str, _port: int) -> object:
        return (IPv4Address("10.20.0.8"),)
    configuration = PluginConfiguration("ocr", IMPLEMENTATION_REF, True,
        dumps_canonical_json({"models": [NATIVE_MODEL.model_dump(mode="json")]}),
        '{"service_token":"fixture-token-file"}')
    async def scenario() -> None:
        credential = {"fixture-token-file": "initial-test-token"}
        provider = OcrProvider(
            credential.__getitem__,
            lambda: SafeUpstreamJsonClient(resolver=resolver, transport=httpx2.MockTransport(handler)),
            diagnostic_emitter=lambda event: events.append(event),
        )
        manager = PluginManager((provider,))
        assert dict(provider.network_endpoints(configuration)[0].transport_timeouts)["read"] == 600
        await manager.start((configuration,))
        credential["fixture-token-file"] = "rotated-test-token"
        try:
            assert manager.status()[0]["state"] == "ready"
            contribution = manager.snapshot()[0]
            assert not contribution.model_callable
            context = replace(call_context(), trace_id=trace_id,
                              resources=(PluginBinaryResource("image_1", "image/png", payload),))
            async def denied() -> bool:
                return False
            with pytest.raises(PluginUnavailable):
                await manager.invoke(
                    contribution,
                    dumps_canonical_json({"resource_ref": "image_1", "selection": SELECTION.model_dump()}),
                    context,
                    authorize=denied,
                )
            assert calls == ["/v1/info"]
            result = await manager.invoke(
                contribution,
                dumps_canonical_json({"resource_ref": "image_1", "selection": SELECTION.model_dump()}),
                context,
                authorize=authorized,
            )
            if mode == "equations":
                assert result.status == "degraded" and result.warnings == ("unsupported_block_kind",)
                assert result.value_json is not None and len(json.loads(result.value_json)["blocks"]) == 19
                validation = events[-1]
                assert validation.trace_id == trace_id and validation.status == "degraded"
                assert isinstance(validation.context, dict) and validation.context["equation_blocks"] == 18
                assert validation.context["unsupported_blocks"] == 18
                assert "synthetic-formula" not in repr(validation.context)
            elif mode in {"normal", "length"}:
                assert result.value_json is not None
                document = json.loads(result.value_json)
                assert document["raw_output"] == raw and document["blocks"][0]["text"] == "财务金额 (1,234.00)"
                assert result.status == ("degraded" if mode == "length" else "success")
                assert ("output_truncated" in result.warnings) == (mode == "length")
            elif mode == "oversized_table":
                assert result.value_json is not None and result.status == "degraded"
                document = json.loads(result.value_json)
                assert document["blocks"] == [] and document["raw_output"] == raw
                assert result.warnings == ("structure_omitted_result_limit",)
            else:
                assert result.status == "failed" and result.value_json is None
                expected = {"bad_image": "ocr_image_invalid", "inference_failed": "ocr_inference_failed",
                            "output_too_large": "ocr_result_too_large", "timeout": "ocr_deadline_exceeded",
                            "untrusted_error": "ocr_engine_failed", "changed_revision": "ocr_engine_revision_changed"}
                assert result.warnings == (expected[mode],)
            assert calls == ["/v1/info", "/v1/recognize"]
        finally:
            await manager.aclose()
    asyncio.run(scenario())


@pytest.mark.anyio
@pytest.mark.parametrize("vision_available", [True, False])
async def test_model_origins_have_separate_transports_and_shared_lifecycle(vision_available: bool) -> None:
    """真实传输层绑定不同服务来源；单模型不可用不影响另一模型，关闭时释放所有客户端。"""
    vision = OcrModelDeployment(model_ref="vision", title="视觉模型", adapter="vision_chat", model_id="image-model",
        capabilities=RecognitionCapabilities(True, True, False),
        model_revision="vision-revision", runtime_revision="c" * 64,
        preprocessing_revision=STANDARD_VISION_PREPROCESSING_REVISION,
        endpoint="http://vision.invalid/v1/chat/completions", allowed_hosts=("vision.invalid",),
        allowed_ip_cidrs=("10.20.0.0/16",), resource_identity="physical-vision")
    calls: list[str] = []
    closed: list[int] = []
    clients: list[SafeUpstreamJsonClient] = []

    async def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append(request.url.path)
        if request.url.path == "/v1/info":
            return httpx2.Response(200, json={"model_revision": NATIVE_MODEL.model_revision,
                "runtime_revision": NATIVE_MODEL.runtime_revision,
                "preprocessing_revision": NATIVE_MODEL.preprocessing_revision, "parameters_json": "{}"})
        assert request.url.path == "/tokenize" and "authorization" not in request.headers
        return httpx2.Response(200 if vision_available else 503, json={"tokens": [1]})

    async def resolver(_host: str, _port: int) -> object:
        return (IPv4Address("10.20.0.8"),)

    class TrackedClient(SafeUpstreamJsonClient):
        async def aclose(self) -> None:
            """仅记录资源释放；实际关闭仍由受控传输实现。"""
            await super().aclose()
            closed.append(id(self))

    def client_factory() -> SafeUpstreamJsonClient:
        client = TrackedClient(resolver=resolver, transport=httpx2.MockTransport(handler))
        clients.append(client)
        return client

    configuration = PluginConfiguration("ocr", IMPLEMENTATION_REF, True,
        dumps_canonical_json({"models": [NATIVE_MODEL.model_dump(mode="json"), vision.model_dump(mode="json")]}),
        '{"service_token":"fixture-token-file"}')
    runtime = await OcrProvider(lambda _ref: "synthetic-test-token", client_factory,
        admission_factory=lambda _ref: ModelResourceAdmission()).open(configuration)
    try:
        catalog = json.loads(runtime.contributions[0].binding_identity)
        assert catalog["availability"] == {
            "native": "ready", "vision": "ready" if vision_available else "ocr_engine_unavailable",
        }
        assert runtime.refresh_required is not vision_available
        assert calls == ["/v1/info", "/tokenize"] and len(clients) == 2
    finally:
        await runtime.aclose()
    assert set(closed) == {id(client) for client in clients} and len(closed) == 2


@pytest.mark.anyio
@pytest.mark.parametrize("change", ["policy", "authorization", "unchanged", "deadline"])
async def test_vision_capacity_wait_rechecks_admission_before_http(change: str) -> None:
    """容量等待后核对真实管理屏障与授权；复核仍消耗较短的模型参数预算。"""
    waiting, release = asyncio.Event(), asyncio.Event()
    allowed, checks = True, 0
    sent: list[str] = []

    class Capacity:
        closed = 0

        async def acquire(self, resource_ref: str, *, remaining: Callable[[], float],
                          closing: Callable[[], bool]) -> "Capacity":
            """只控制共享容量的放行时点，保留真实模型许可和调用链。"""
            assert remaining() > 0 and not closing()
            waiting.set()
            await release.wait()
            return self

        def close(self) -> None:
            """记录正常、拒绝和超期路径是否归还实际取得的许可。"""
            self.closed += 1

    model = OcrModelDeployment(model_ref="vision", title="视觉模型", adapter="vision_chat", model_id="image-model",
        capabilities=RecognitionCapabilities(True, True, False),
        model_revision="vision-revision", runtime_revision="c" * 64,
        preprocessing_revision=STANDARD_VISION_PREPROCESSING_REVISION,
        endpoint="http://vision.invalid/v1/chat/completions", allowed_hosts=("vision.invalid",),
        allowed_ip_cidrs=("10.20.0.0/16",), resource_identity="physical-vision")
    selection = OcrExecutionSelection(configuration_revision=None, model=model.identity(), mode="off",
        parameters=VisionOcrParameters(timeout_seconds=0.1 if change == "deadline" else 5))

    async def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/tokenize":
            return httpx2.Response(200, json={"tokens": [1]})
        sent.append(request.url.path)
        return httpx2.Response(200, json={"model": model.model_id,
            "choices": [{"finish_reason": "stop", "message": {"content": '{"blocks":[]}'}}]})

    async def resolver(_host: str, _port: int) -> object:
        return (IPv4Address("10.20.0.8"),)

    async def authorize() -> bool:
        nonlocal checks
        checks += 1
        if change == "deadline" and checks > 1:
            await asyncio.Event().wait()
        return allowed

    capacity = Capacity()
    admission = ModelResourceAdmission(capacity=capacity)
    manager = PluginManager((OcrProvider(lambda _ref: "unused", lambda: SafeUpstreamJsonClient(
        resolver=resolver, transport=httpx2.MockTransport(handler)), admission_factory=lambda _ref: admission),))
    configuration = PluginConfiguration("ocr", IMPLEMENTATION_REF, True,
        dumps_canonical_json({"models": [model.model_dump(mode="json")]}), "{}")
    await manager.start((configuration,))
    context = replace(call_context(), resources=(PluginBinaryResource("image_1", "image/png", b"image"),))
    task = asyncio.create_task(manager.invoke(manager.snapshot()[0], dumps_canonical_json({
        "resource_ref": "image_1", "selection": selection.model_dump(mode="json")}), context, authorize=authorize))
    try:
        await asyncio.wait_for(waiting.wait(), timeout=2)
        assert not sent and checks == 1
        if change == "policy":
            manager.invalidate_admission("ocr")
        elif change == "authorization":
            allowed = False
        release.set()
        if change in {"policy", "authorization"}:
            code = "plugin_not_ready" if change == "policy" else "plugin_authorization_denied"
            with pytest.raises(PluginUnavailable, match=code):
                await asyncio.wait_for(task, timeout=2)
        else:
            result = await asyncio.wait_for(task, timeout=2)
            assert result.status == ("failed" if change == "deadline" else "success")
            if change == "deadline":
                assert checks == 2 and result.warnings == ("ocr_deadline_exceeded",)
        assert sent == (["/v1/chat/completions"] if change == "unchanged" else [])
        assert capacity.closed == 1
    finally:
        release.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await manager.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("binding", ["unbound", "missing_file", "denied"])
async def test_register_without_service_access(binding: str) -> None:
    """目录登记独立于服务授权；未绑定时零外呼，服务拒绝时只保留固定原因。"""
    configuration = PluginConfiguration("ocr", IMPLEMENTATION_REF, True,
        dumps_canonical_json({"models": [NATIVE_MODEL.model_dump(mode="json")]}),
        "{}" if binding == "unbound" else '{"service_token":"fixture-token-file"}')
    calls = []
    async def resolve(_host: str, _port: int) -> tuple[IPv4Address, ...]:
        return (IPv4Address("10.20.0.8"),)
    async def handle(request: httpx2.Request) -> httpx2.Response:
        calls.append(request.url.path)
        return httpx2.Response(403, json={"detail": "private-vendor-detail"})
    tokens = {"fixture-token-file": "unaccepted-test-token"} if binding == "denied" else {}
    provider = OcrProvider(tokens.__getitem__,
        lambda: SafeUpstreamJsonClient(resolver=resolve, transport=httpx2.MockTransport(handle)))
    runtime = await provider.open(configuration)
    try:
        catalog = json.loads(runtime.contributions[0].binding_identity)
        assert catalog["models"] == [NATIVE_MODEL.identity().model_dump()]
        assert catalog["availability"] == {"native": "ocr_service_access_denied" if binding == "denied"
                                         else "ocr_service_access_unbound"}
        assert calls == (["/v1/info"] if binding == "denied" else [])
    finally:
        await runtime.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ("recovered", "still_offline", "denied", "disabled", "revoked", "changed"))
async def test_only_idle_temporary_failures_can_be_reprobed_without_an_admin_change(mode: str) -> None:
    """重探合并并发请求，严格保留停用、凭据拒绝、撤权、管理变更和原参数。"""
    calls: list[str] = []

    async def handler(request: httpx2.Request) -> httpx2.Response:
        """记录模型信息探测，不接收图片或推理请求。"""
        calls.append(request.url.path)
        if mode == "denied":
            return httpx2.Response(403, json={})
        if len(calls) == 1 or mode == "still_offline":
            return httpx2.Response(503, json={})
        return httpx2.Response(200, json={"model_revision": NATIVE_MODEL.model_revision,
            "runtime_revision": NATIVE_MODEL.runtime_revision,
            "preprocessing_revision": NATIVE_MODEL.preprocessing_revision, "parameters_json": "{}"})

    async def resolver(_host: str, _port: int) -> object:
        """只允许预设的模拟端点。"""
        return (IPv4Address("10.20.0.8"),)

    configuration = PluginConfiguration("ocr", IMPLEMENTATION_REF, mode != "disabled",
        dumps_canonical_json({"models": [NATIVE_MODEL.model_dump(mode="json")]}), '{"service_token":"fixture"}')
    provider = OcrProvider(lambda _ref: "fixture", lambda: SafeUpstreamJsonClient(
        resolver=resolver, transport=httpx2.MockTransport(handler)))
    manager = PluginManager((provider,))

    async def permission() -> bool:
        """模拟管理变更恰好发生在授权复核期间。"""
        if mode == "changed":
            manager.invalidate_admission("ocr")
        return mode != "revoked"

    await manager.start((configuration,))
    try:
        before = manager.configuration_revisions()
        results = await asyncio.gather(*(manager.retry_idle_runtime("ocr", _temporarily_offline, authorize=permission)
                                         for _ in range(3)))
        allowed = mode in ("recovered", "still_offline")
        assert sum(results) == int(allowed)
        assert calls == ["/v1/info"] * (0 if mode == "disabled" else 2 if allowed else 1)
        assert manager.configuration_revisions() == before
        if mode in ("disabled", "changed"):
            assert not manager.snapshot()
        else:
            expected = ("ready" if mode == "recovered" else "ocr_service_access_denied" if mode == "denied"
                        else "ocr_engine_unavailable")
            assert json.loads(manager.snapshot()[0].binding_identity)["availability"] == {"native": expected}
    finally:
        await manager.aclose()


def test_identity_requires_all_declared_capabilities() -> None:
    """即使是固定能力的专用服务，执行快照也必须保留当时的能力。"""
    snapshot = SELECTION.model_dump(mode="json")
    declared = snapshot["model"].pop("capabilities")
    partial = [{key: item for key, item in declared.items() if key != omit} for omit in declared]
    for missing in (None, {}, {**declared, "text": "true"}, *partial):
        with pytest.raises(ValueError):
            OcrExecutionSelection.model_validate({
                **snapshot, "model": {**snapshot["model"], "capabilities": missing},
            })
    with pytest.raises(ValueError, match="required"):
        OcrExecutionSelection.model_validate(snapshot)


@pytest.mark.anyio
@pytest.mark.parametrize("enable_questions", [False, True])
async def test_attachment_reader_follows_published_capabilities(enable_questions: bool) -> None:
    """默认模型只抄录文字。图片问答须另有已启用的服务，响应按同一冻结声明校验。"""
    calls: list[str] = []
    text_model = OcrModelDeployment(
        model_ref="text", title="文字", adapter="vision_chat", model_id="image-reader",
        capabilities=RecognitionCapabilities(True, False, False), model_revision="revision",
        runtime_revision="a" * 64, preprocessing_revision=STANDARD_VISION_PREPROCESSING_REVISION,
        endpoint="http://vision.invalid/v1/chat/completions", allowed_hosts=("vision.invalid",),
        allowed_ip_cidrs=("10.20.0.0/16",), resource_identity="physical-vision",
    )
    questions = text_model.model_copy(update={
        "model_ref": "picture", "title": "图片问答", "model_id": "another-model",
        "capabilities": RecognitionCapabilities(False, False, True, structured_output=True),
    })
    models = (text_model, questions)
    configuration = PluginConfiguration("ocr", IMPLEMENTATION_REF, True, dumps_canonical_json({
        "models": [model.model_dump(mode="json") for model in models],
    }), "{}")

    async def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/tokenize":
            return httpx2.Response(200, json={"tokens": [1]})
        body = json.loads(request.content)
        calls.append(body["model"])
        content: dict[str, object]
        if body["model"] == text_model.model_id:
            assert "response_format" not in body
            content = {"blocks": [{"kind": "text", "text": "A-61", "bbox": None, "table": None}]}
        else:
            assert body["response_format"]["json_schema"]["name"] == "visual_evidence"
            content = {"findings": [{"subject": "形状", "basis": "外观", "value": "矩形",
                                      "bbox": [700, 10, 835, 230]}],
                       "positions": [{"subject": "形状", "reference": None, "axis": "horizontal"}]}
        return httpx2.Response(200, json={"model": body["model"], "choices": [{
            "finish_reason": "stop", "message": {"content": json.dumps(content)},
        }]})

    async def resolver(_host: str, _port: int) -> tuple[IPv4Address, ...]:
        return (IPv4Address("10.20.0.8"),)

    policy = AsyncMock(spec=PluginConfigurationService)
    policy.current.return_value = PluginConfigurationRevision(
        plugin_id="ocr", revision=3, modified_by="admin", created_at=datetime.now(UTC),
        configuration=OcrPluginConfiguration(default_model="text", models=(
            OcrModelPolicy(model_ref="text", parameters=VisionOcrParameters()),
            OcrModelPolicy(model_ref="picture", enabled=enable_questions, parameters=VisionOcrParameters()),
        )),
    )
    manager = PluginManager((OcrProvider(
        lambda _ref: "unused",
        lambda: SafeUpstreamJsonClient(resolver=resolver, transport=httpx2.MockTransport(handler)),
        admission_factory=lambda _ref: ModelResourceAdmission(),
    ),))
    await manager.start((configuration,))
    try:
        reader = InstanceImageReader(manager, policy)
        deadline = datetime.now(UTC) + timedelta(seconds=10)
        text = await reader.read("image_1", "image/png", png(), None, deadline, authorized)
        assert text.completed and text.blocks[0].text == "A-61" and text.blocks[0].revision == 3
        assert calls == ["image-reader"]
        answer = await reader.read("image_2", "image/png", png(), "右侧是什么？", deadline, authorized)
        if enable_questions:
            assert answer.completed and answer.blocks[0].model_ref == "picture" and "矩形" in answer.blocks[0].text
            assert answer.positions[0].direction == "右侧"
            assert calls == ["image-reader", "another-model"]
        else:
            assert answer.vision_unavailable and not answer.completed and calls == ["image-reader"]
    finally:
        await manager.aclose()
