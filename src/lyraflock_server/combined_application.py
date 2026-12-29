"""为工作台装配同源 HTTP 接口、前端和进程级运行资源。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from fastapi import FastAPI

from agent_contracts.deployment.runtime_layout import (
    WORKBENCH_APPLICATION_STARTUP_BUDGET_SECONDS_V1,
)
from app.composition.knowledge import KnowledgeRuntimeFactory, production_knowledge_conversation_runtime_v1
from app.composition.plan import ApplicationRuntimePlan
from app.composition.plugins import ApplicationPluginRuntime
from app.composition.runtime import RuntimeApplicationContainer
from app.composition.visual_recognition import current_ocr_configuration
from app.composition.workbench.runtime_binding import WorkbenchRuntimeBinding
from app.infrastructure.runtime_maintenance import PeriodicMaintenanceRuntime
from app.main import build_runtime_lifespan
from app.schemas.material_readiness import MaterialReadinessRegistry
from app.settings.models import Settings
from lyraflock_server.health import register_local_probes
from lyraflock_server.origin_dispatch import OriginDispatch

if TYPE_CHECKING:
    from app.schemas.plugin_configuration import PluginConfigurationRevision
    from business_workbench.accounts import AccountStore
    from business_workbench.uploads import UploadStore
    from lyraflock_server.workbench_composition import WorkbenchPlatformPorts


def create_combined_application(
    *,
    installation: WorkbenchRuntimeBinding,
    settings: Settings,
    plan: ApplicationRuntimePlan,
    material_registry: MaterialReadinessRegistry,
    account_store: AccountStore,
    upload_store: UploadStore,
    platform: WorkbenchPlatformPorts,
    knowledge_runtime_factory: KnowledgeRuntimeFactory | None = None,
) -> OriginDispatch:
    """装配工作台和站内账号授权，聊天、知识与后台延续任务共用同一实例。"""
    if not isinstance(settings, Settings) or not isinstance(plan, ApplicationRuntimePlan):
        raise TypeError("应用必须接收已校验的设置与运行计划")
    plugin_runtime = ApplicationPluginRuntime(
        plan.plugin_configuration_file, plan.runtime_root,
        plan.authorization_catalog, storage_generation=plan.storage.storage_generation,
        runtime_limits=plan.runtime_configuration.limits,
        model_provider_refs=plan.upstreams.provider_refs,
        model_resource_lock_directory=plan.upstreams.model_resource_lock_directory,
        model_max_concurrency=plan.upstreams.model_gateway_max_concurrency)
    if platform is None:
        raise ValueError("workbench_platform_ports_required")
    if account_store is None or upload_store is None:
        raise TypeError("启用工作台必须提供账户与上传存储")
    from contextlib import AbstractAsyncContextManager

    from agent_contracts.runtime.model_configuration import TaskModelBinding
    from app.infrastructure.async_io import BoundedBlockingIoRunner
    from app.infrastructure.storage.recovery import instance_tombstone_ledger_path
    from business_workbench.accounts import AccountOperationReader
    from business_workbench.context import BusinessWorkbenchRequestContextProvider
    from business_workbench.ocr.journal import OcrDeletionJournal
    from business_workbench.ocr.service import OcrService
    from business_workbench.ocr.store import OcrStore
    from knowledge_base.composition import build_knowledge_management_ports_v1
    from lyraflock_server.import_queue import UploadQuestionReceipts
    from lyraflock_server.runtime_storage import WorkbenchStorageLifecycle, runtime_database

    def resolve_evaluation_model() -> AbstractAsyncContextManager[TaskModelBinding]:
        """受理评测时才读取已启动实例的模型策略。"""
        manager = runtime.conversation_service.model_configuration
        if manager is None:
            from app.application.model_configuration.service import ModelConfigurationUnavailable
            raise ModelConfigurationUnavailable("实例尚未配置主模型")
        return manager.admission()

    endpoints = installation.knowledge_service_endpoints
    if endpoints is None and knowledge_runtime_factory is not None:
        raise ValueError("knowledge_runtime_without_binding")
    knowledge_ports = (
        build_knowledge_management_ports_v1(endpoints, resolve_model=resolve_evaluation_model)
        if endpoints is not None else None
    )

    contexts = BusinessWorkbenchRequestContextProvider(
        account_store,
        plan.authorization_catalog,
    )
    ocr_runner = BoundedBlockingIoRunner(max_workers=1, thread_name_prefix="workbench-ocr-files")
    ocr_database = runtime_database(installation, "wb_ocr")
    ocr_store = OcrStore(ocr_database, OcrDeletionJournal(
        instance_tombstone_ledger_path(plan.runtime_root), Path(plan.storage.backup_key_file), ocr_runner,
        database_id=installation.application_postgres_secrets.database_id,
        storage_generation=installation.storage_generation),
        limits=installation.ocr_limits, plugin_file=plan.plugin_configuration_file)
    async def ocr_configuration() -> PluginConfigurationRevision:
        """插件策略池由主运行时启动，OCR 仅在受理时取得对应修订。"""
        return await current_ocr_configuration(plugin_runtime.manager, plugin_runtime.configuration_service)

    ocr_service = OcrService(ocr_store, plugin_runtime.manager, AccountOperationReader(account_store.database),
                             configuration=ocr_configuration)
    storage_resources: tuple[WorkbenchStorageLifecycle, ...] = (
        WorkbenchStorageLifecycle(installation, account_store, upload_store, ocr_store, ocr_runner),
    )
    publication_committed = asyncio.Event() if knowledge_ports is not None else None
    runtime = RuntimeApplicationContainer(
        plan=plan,
        material_registry=material_registry,
        knowledge_authenticator=contexts,
        knowledge_runtime_factory=(
            (knowledge_runtime_factory or production_knowledge_conversation_runtime_v1)
            if knowledge_ports is not None else None
        ),
        workbench_execution_identity=contexts,
        workbench_uploads=(
            UploadQuestionReceipts(upload_store, knowledge_ports.control) if knowledge_ports is not None else None
        ),
        publication_committed=publication_committed,
        plugin_runtime=plugin_runtime,
        artifact_purger_factory=lambda: (upload_store, ocr_store),
        startup_timeout_seconds=WORKBENCH_APPLICATION_STARTUP_BUDGET_SECONDS_V1,
        resource_close_timeout_seconds=30.0,
    )
    from lyraflock_server.import_queue import ImportPreviewObserver, ImportQueue
    from lyraflock_server.publication_maintenance import FileWorkNotifications, build_file_maintenance
    from lyraflock_server.workbench_composition import build_workbench_control, build_workbench_services
    from lyraflock_server.workbench_http import create_business_workbench_application

    workbench_controls = None
    publication_resources: tuple[FileWorkNotifications | PeriodicMaintenanceRuntime, ...] = ()
    if knowledge_ports is not None and publication_committed is not None:
        workbench_controls = build_workbench_control(knowledge_ports, account_store, platform=platform)
        publication_resources = (
            FileWorkNotifications(knowledge_ports.import_queue, upload_store.work_available),
            build_file_maintenance(
                knowledge_ports, account_store, workbench_controls.knowledge,
                ImportQueue(upload_store, account_store, knowledge_ports.control, knowledge_ports.import_queue,
                            workbench_controls.knowledge,
                            publications=knowledge_ports.publications,
                            caller_uid=platform.caller_uid),
                work_available=upload_store.work_available, publication_committed=publication_committed,
            ),
            PeriodicMaintenanceRuntime(
                ImportPreviewObserver(account_store, knowledge_ports.import_queue, workbench_controls.knowledge,
                                      workbench_controls.preview, workbench_controls.material_content),
                interval_seconds=2, task_name="file-import-preview",
            ),
        )
    workbench = create_business_workbench_application(
        services=build_workbench_services(runtime, plan, diagnostics=platform.diagnostics),
        contexts=contexts,
        account_store=account_store,
        static_root=installation.static_root,
        base_url=installation.public_origin,
        controls=workbench_controls,
        upload_store=upload_store,
        ocr_service=ocr_service,
        plugin_file=Path(plan.plugin_configuration_file) if plan.plugin_configuration_file else None,
        import_preparation=platform.imports if knowledge_ports is not None else None,
    )
    lifecycle = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=build_runtime_lifespan(
        (*storage_resources, runtime, *publication_resources, ocr_service),
        startup_preparation=plugin_runtime.prepare_configuration,
    ))
    register_local_probes(lifecycle, settings, runtime.readiness_service, (
        ("accounts", account_store.database),
        ("uploads", upload_store.database),
        ("ocr_records", ocr_database),
    ))
    lifecycle.state.runtime_container = runtime
    lifecycle.state.workbench_app = workbench
    return OriginDispatch(
        lifecycle=lifecycle,
        workbench=workbench,
        workbench_host=urlsplit(installation.public_origin).netloc,
    )


__all__ = ("OriginDispatch", "create_combined_application", "serve_application")


def serve_application(installation: WorkbenchRuntimeBinding, *, platform: WorkbenchPlatformPorts,
                      host: str, port: int, tls: tuple[Path, Path] | None = None,
                      local_postgres_volume: Path | None = None) -> None:
    """从实例配置创建一份 Web 应用。监听地址与运行租约由部署入口提供。"""
    import uvicorn

    from agent_contracts.deployment.application_data import ApplicationDataLayout
    from app.observability.logger import configure_logging
    from app.policies.material_readiness import load_default_material_readiness_registry
    from lyraflock_server.runtime_settings import load_shared_runtime_settings
    from lyraflock_server.runtime_storage import runtime_database

    settings, plan = load_shared_runtime_settings(installation)
    if local_postgres_volume is not None or tls is not None:
        from dataclasses import replace
        plan = replace(plan, direct_tls=tls is not None,
                       storage=replace(plan.storage, local_postgres_volume=local_postgres_volume))
    configure_logging("info")
    from business_workbench.accounts import AccountStore
    from business_workbench.uploads import UploadStore

    accounts = AccountStore(runtime_database(installation, "wb_identity"))
    uploads = UploadStore(ApplicationDataLayout.from_root(installation.data_root).upload_root,
                          runtime_database(installation, "wb_upload"))
    app = create_combined_application(
        installation=installation, settings=settings, plan=plan,
        material_registry=load_default_material_readiness_registry(),
        account_store=accounts, upload_store=uploads, platform=platform,
    )
    uvicorn.run(app, host=host, port=port, log_config=None, access_log=False, proxy_headers=False, workers=1,
                ssl_certfile=tls[0] if tls else None, ssl_keyfile=tls[1] if tls else None)
