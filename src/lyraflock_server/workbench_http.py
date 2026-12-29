"""在统一宿主中组合 HTTP 生命周期、追踪和工作台路由。"""

from pathlib import Path

from fastapi import FastAPI

from agent_contracts.observability.http import HttpSurfaceClass
from agent_contracts.release_identity import APPLICATION_VERSION
from app.http.middleware import HttpLifecycleFastAPI
from app.http.request_state import get_or_create_request_trace_id
from business_workbench.accounts import AccountStore
from business_workbench.application import register_business_workbench_routes
from business_workbench.context import BusinessWorkbenchRequestContextProvider
from business_workbench.contracts import BusinessWorkbenchErrorResponse
from business_workbench.ocr.service import OcrService
from business_workbench.ports import WorkbenchApplicationServices, WorkbenchControlServices
from business_workbench.transport import BUSINESS_WORKBENCH_OPENAPI_PATH
from business_workbench.upload_handoff import ImportPreparationPort
from business_workbench.uploads import UploadStore


def _create_http_application() -> FastAPI:
    """为每个工作台实例创建独立的 HTTP 生命周期和 OpenAPI 合同。"""
    return HttpLifecycleFastAPI(
        lifecycle_application_version=APPLICATION_VERSION,
        surface_class=HttpSurfaceClass.WORKBENCH,
        title="LyraFlock",
        version="1",
        docs_url=None,
        redoc_url=None,
        openapi_url=BUSINESS_WORKBENCH_OPENAPI_PATH,
        responses={
            "default": {
                "description": "HTTP 错误返回 ErrorEnvelope 封套或包含 reason 的错误对象。",
                "model": BusinessWorkbenchErrorResponse,
            }
        },
    )


def create_business_workbench_application(
    *,
    services: WorkbenchApplicationServices,
    contexts: BusinessWorkbenchRequestContextProvider,
    account_store: AccountStore,
    static_root: Path,
    base_url: str,
    controls: WorkbenchControlServices | None,
    upload_store: UploadStore | None = None,
    import_preparation: ImportPreparationPort | None = None,
    ocr_service: OcrService | None = None,
    plugin_file: Path | None = None,
) -> FastAPI:
    """未启用知识库时保留同源合同和授权检查，不创建资料服务。"""
    if controls is None and import_preparation is not None:
        raise ValueError("knowledge_import_without_binding")
    return register_business_workbench_routes(
        app=_create_http_application(), request_trace_id=get_or_create_request_trace_id,
        services=services, contexts=contexts, account_store=account_store,
        static_root=static_root, base_url=base_url,
        controls=controls, upload_store=upload_store, import_preparation=import_preparation, ocr_service=ocr_service,
        plugin_file=plugin_file,
    )


def create_business_workbench_schema_application(
    *,
    services: WorkbenchApplicationServices,
    contexts: BusinessWorkbenchRequestContextProvider,
    account_store: AccountStore,
    static_root: Path,
    base_url: str,
) -> FastAPI:
    """无知识运行资源地注册相同路由，供合同生成和隔离 API 测试。"""
    return register_business_workbench_routes(
        app=_create_http_application(), request_trace_id=get_or_create_request_trace_id,
        services=services, contexts=contexts, account_store=account_store,
        static_root=static_root, base_url=base_url,
        controls=None, upload_store=None, import_preparation=None, ocr_service=None,
    )
