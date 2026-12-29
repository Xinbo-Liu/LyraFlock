"""OCR 管理入口按字段归属提交变更，共用实例策略及其修订。"""

from collections.abc import Callable

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import Field

from agent_contracts.plugins.ocr_capabilities import RecognitionCapabilities
from app.application.plugins.configuration import (
    PluginConfigurationService,
)
from app.application.plugins.configuration_policy import (
    PluginConfigurationNotFound,
)
from app.schemas.plugin_configuration import (
    OcrActivationUpdate,
    OcrModelPolicyUpdate,
    PluginConfigurationRevision,
)
from app.schemas.response import ResponseEnvelope, success_envelope
from business_workbench.accounts import AccountService
from business_workbench.security import request_session
from business_workbench.transport import BUSINESS_WORKBENCH_MODELS_PATH, BUSINESS_WORKBENCH_PLUGINS_PATH


class OcrPolicyDetails(PluginConfigurationRevision):
    """管理员只读的部署能力，与可编辑策略分开返回。"""

    recognition_capabilities: dict[str, RecognitionCapabilities] = Field(default_factory=dict)


def register_ocr_configuration_routes(
    app: FastAPI,
    service: Callable[[], PluginConfigurationService],
    accounts: AccountService,
) -> None:
    """管理员读写当前 OCR 策略，读取不依赖插件启用状态或模型目录投影。"""

    @app.get(
        BUSINESS_WORKBENCH_MODELS_PATH + "/ocr/policy",
        response_model=ResponseEnvelope[OcrPolicyDetails],
        operation_id="businessWorkbenchOcrModelPolicy",
    )
    async def current(request: Request) -> ResponseEnvelope[OcrPolicyDetails] | JSONResponse:
        """返回完整权威策略与共享修订，模型入口据此建立编辑草稿。"""
        async with accounts.store.administrator_context(request_session(request)):
            try:
                policy = service()
                revision = await policy.current("ocr")
            except PluginConfigurationNotFound:
                return JSONResponse({"reason": "ocr_policy_unconfigured"}, status_code=409,
                                    headers={"X-Trace-Id": request.state.trace_id})
            return success_envelope(request.state.trace_id, OcrPolicyDetails(
                **revision.model_dump(), recognition_capabilities=await policy.ocr_capabilities(),
            ))

    @app.patch(
        BUSINESS_WORKBENCH_MODELS_PATH + "/ocr/policy",
        response_model=ResponseEnvelope[PluginConfigurationRevision],
        operation_id="businessWorkbenchOcrModelPolicyUpdate",
    )
    async def update_models(
        request: Request, body: OcrModelPolicyUpdate,
    ) -> ResponseEnvelope[PluginConfigurationRevision]:
        """保存模型字段，回执来自本次提交，不重新读取部署目录。"""
        actor = request_session(request)
        async with accounts.store.administrator_context(actor):
            saved = await service().update(
                "ocr", body.configuration, expected_revision=body.expected_revision, modified_by=actor.account_ref,
            )
        return success_envelope(request.state.trace_id, saved)

    @app.patch(
        BUSINESS_WORKBENCH_PLUGINS_PATH + "/ocr/activation",
        response_model=ResponseEnvelope[PluginConfigurationRevision],
        operation_id="businessWorkbenchOcrActivationUpdate",
    )
    async def update_activation(
        request: Request, body: OcrActivationUpdate,
    ) -> ResponseEnvelope[PluginConfigurationRevision]:
        """保存总开关，保留同一修订中的默认模型、参数及模型可用模式。"""
        actor = request_session(request)
        async with accounts.store.administrator_context(actor):
            saved = await service().update(
                "ocr", body.configuration, expected_revision=body.expected_revision, modified_by=actor.account_ref,
            )
        return success_envelope(request.state.trace_id, saved)
