"""OCR 管理 HTTP 使用同一策略服务；权限、字段归属和保存回执保持清晰。"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, patch

import httpx2
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from agent_contracts.plugins.ocr_capabilities import RecognitionCapabilities
from app.application.plugins.configuration import (
    PluginConfigurationService,
)
from app.application.plugins.configuration_policy import (
    PluginConfigurationInvalid,
    PluginConfigurationUnavailable,
)
from app.schemas.plugin_configuration import PluginConfigurationRevision
from business_workbench.account_contracts import AccountRole
from business_workbench.accounts import AccountError, AccountService, AccountSession, AccountStore
from business_workbench.context import BusinessWorkbenchRequestContextProvider
from business_workbench.plugins import register_plugin_routes
from business_workbench.ports import WorkbenchConversationPort
from internal_plugins.ocr.models import NativeOcrParameters, OcrModelPolicy, OcrPluginConfiguration, VisionOcrParameters
from tests.plugin_test_support import MemoryPluginPolicies


def test_ocr_http_field_ownership_authorization_and_saved_application_receipt(
    authorized_session: tuple[AccountService, AccountSession, str, AsyncMock],
) -> None:
    """停用时仍能读策略；已保存未应用返回修订，重新应用不追加策略。"""
    _, session, _, _ = authorized_session
    original = OcrPluginConfiguration(enabled=False, default_model="native", models=(
        OcrModelPolicy(model_ref="native", parameters=NativeOcrParameters(max_new_tokens=1024)),
    ))
    memory = MemoryPluginPolicies({"ocr": original})
    fail_application = True

    def apply(_revision: PluginConfigurationRevision, _operation_id: str | None) -> bool:
        if fail_application:
            raise PluginConfigurationInvalid("fixture application unavailable")
        return True

    service = PluginConfigurationService(
        memory, apply=apply, ocr_capabilities=lambda: {"native": RecognitionCapabilities(True, True, False)},
    )
    authorizations: list[str] = []

    @asynccontextmanager
    async def authorize(actor: AccountSession) -> AsyncIterator[None]:
        authorizations.append(actor.account_ref)
        if actor.role is not AccountRole.PLATFORM_ADMIN:
            raise AccountError("account_management_forbidden", 403)
        yield

    app = FastAPI()

    @app.middleware("http")
    async def authenticated(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        request.state.workbench_session = session if request.headers.get("fixture-role") == "admin" else replace(
            session, role=AccountRole.MEMBER,
        )
        request.state.trace_id = "ocr-configuration-fixture"
        return await call_next(request)

    @app.exception_handler(AccountError)
    async def account_error(_request: Request, error: AccountError) -> JSONResponse:
        return JSONResponse({"reason": error.reason}, status_code=error.status)

    accounts = AccountService(cast(AccountStore, SimpleNamespace(administrator_context=authorize)))
    register_plugin_routes(app, cast(WorkbenchConversationPort, SimpleNamespace(plugin_configuration=service)),
        accounts, cast(BusinessWorkbenchRequestContextProvider, None))
    models_path = "/business-workbench-api/v1/models/ocr/policy"
    activation_path = "/business-workbench-api/v1/plugins/ocr/activation"
    body = {"expected_revision": 1, "configuration": {"kind": "ocr_models", "default_model": "native",
        "models": [
            original.models[0].model_dump(mode="json"),
            {"model_ref": "vision", "parameters": {"adapter": "vision_chat"}},
        ]}}
    activation = {"expected_revision": 1, "configuration": {"kind": "ocr_activation", "enabled": True}}

    async def scenario() -> None:
        nonlocal fail_application
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app), base_url="https://fixture") as client:
            assert (await client.get(models_path)).status_code == 403
            assert (await client.patch(models_path, json=body)).status_code == 403
            assert (await client.patch(activation_path, json=activation)).status_code == 403
            assert len(authorizations) == 3 and len(memory.history) == 1
            admin = {"fixture-role": "admin"}
            current = await client.get(models_path, headers=admin)
            assert current.status_code == 200 and not current.json()["data"]["configuration"]["enabled"]
            assert current.json()["data"]["recognition_capabilities"] == {"native": {
                "text": True, "table": True, "visual_question": False,
                "template_profile": "standard", "structured_output": False,
            }}
            forged = {**body, "recognition_capabilities": {"native": {"visual_question": True}}}
            assert (await client.patch(models_path, json=forged, headers=admin)).status_code == 422
            assert (await client.patch(models_path, json=activation, headers=admin)).status_code == 422
            assert (await client.patch(activation_path, json=body, headers=admin)).status_code == 422
            saved = await client.patch(models_path, json=body, headers=admin)
            assert saved.status_code == 200
            assert saved.json()["data"]["revision"] == 2
            assert saved.json()["data"]["application_status"] == "unavailable"
            assert (await client.patch(activation_path, json=activation, headers=admin)).status_code == 409
            fail_application = False
            applied = await client.post(
                "/business-workbench-api/v1/plugins/ocr/apply?expected_revision=2", headers=admin,
            )
            assert applied.status_code == 200 and applied.json()["data"]["application_status"] == "submitted"
            assert applied.json()["data"]["revision"] == 2 and len(memory.history) == 2
            reread = await client.get(models_path, headers=admin)
            assert reread.json()["data"]["application_status"] == "not_requested"
            policy = reread.json()["data"]["configuration"]
            assert policy["default_model"] == "native" and not policy["enabled"]
            assert policy["models"][1]["parameters"] == VisionOcrParameters().model_dump(mode="json")
            memory.rows.clear()
            absent = await client.get(models_path, headers=admin)
            assert absent.status_code == 409 and absent.json() == {"reason": "ocr_policy_unconfigured"}
            assert absent.headers["X-Trace-Id"] == "ocr-configuration-fixture"
            with patch.object(service, "current", AsyncMock(side_effect=PluginConfigurationUnavailable(
                "private storage failure",
            ))):
                unavailable = await client.get(models_path, headers=admin)
            assert unavailable.status_code == 503 and "ocr_policy_unconfigured" not in unavailable.text
            assert "private storage failure" not in unavailable.text and len(memory.history) == 2
    asyncio.run(scenario())
