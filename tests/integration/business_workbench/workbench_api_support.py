"""真实工作台 HTTP 与账户 PostgreSQL 的共享组合；外部模型及知识问答执行显式隔离。"""

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict, dataclass
from functools import partial
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI

from agent_contracts.deployment.application_data import ApplicationDataLayout
from agent_contracts.runtime.native_model import ModelRequest, ModelTurn
from agent_contracts.tasks.models import TaskFinish
from agent_runtime.ports import ModelPort
from app.composition.plan import ApplicationRuntimePlan
from app.composition.runtime import RuntimeApplicationContainer
from app.composition.services import build_conversation_services
from app.composition.settings_plan import project_application_runtime_plan
from app.infrastructure.postgres import PostgresDatabase
from app.main import build_runtime_lifespan
from app.schemas.material_readiness import MaterialDomain, MaterialReadinessItem, MaterialReadinessRegistry
from app.settings.config import Settings
from business_workbench.accounts import AccountStore
from business_workbench.context import BusinessWorkbenchRequestContextProvider
from business_workbench.upload_handoff import ImportPreparationPort
from business_workbench.uploads import UploadStore
from knowledge_base.ports.management import KnowledgeManagementPortsV1
from lyraflock_server.native.workbench_ports import native_workbench_ports
from lyraflock_server.workbench_composition import build_workbench_control, build_workbench_services
from lyraflock_server.workbench_http import (
    create_business_workbench_application,
    create_business_workbench_schema_application,
)
from tests.unit.composition.postgres_support import initialize_test_deletion_ledger
from tests.unit.lyraflock_server.installation_support import installation_for
from tests.unit.tasks.support import task_answer_turn


def isolate_task_dependencies(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """隔离未安装的知识服务和真实模型，保留账户、任务 PostgreSQL 与正式身份读取链。"""

    def no_installed_dates() -> None:
        pytest.fail("未配置知识服务的工作台不得访问知识时区制品")

    model = AsyncMock(spec=ModelPort)

    async def generate(request: ModelRequest) -> ModelTurn:
        return await task_answer_turn(request, TaskFinish(answer="已由共享任务核心完成本次回答。"))

    model.generate_turn.side_effect = generate
    monkeypatch.setattr("app.composition.runtime.load_production_knowledge_dates_v1", no_installed_dates)
    monkeypatch.setattr(
        "app.composition.runtime.build_conversation_services",
        partial(build_conversation_services, model_gateway=model),
    )
    return model


def _initialize_accounts(
    database: PostgresDatabase, username: str, password: str, *, organization_context_ref: str, department_ref: str
) -> AccountStore:
    """用独立引导池保存初始账户；交付的 HTTP Store 尚未持有事件循环资源。"""

    async def initialize() -> None:
        seed_database = PostgresDatabase(database.profile)
        await seed_database.astart()
        try:
            store = AccountStore(seed_database)
            await store.astart()
            await store.initialize(
                username, password, organization_context_ref=organization_context_ref, department_ref=department_ref
            )
        finally:
            await seed_database.aclose()

    asyncio.run(initialize())
    return AccountStore(database)


@dataclass
class _AccountLifecycle:
    """HTTP 宿主按打开池、核验域、关闭池的次序拥有账户资源。"""

    store: AccountStore

    async def astart(self) -> None:
        await self.store.database.astart()
        await self.store.astart()

    async def aclose(self) -> None:
        await self.store.database.aclose()


def _plan(
    repository_root: Path,
    state_root: Path,
    databases: dict[str, PostgresDatabase],
) -> ApplicationRuntimePlan:
    """用唯一 Settings 投影构造被材料门禁阻断的共用运行计划。"""

    layout = ApplicationDataLayout.from_root(state_root.resolve())
    key_path = layout.backup_key_file
    key_path.parent.mkdir(parents=True)
    key = b"d" * 32
    key_path.write_bytes(key)
    key_path.chmod(0o600)
    asyncio.run(initialize_test_deletion_ledger(layout.root, key, databases))
    secret_paths: dict[str, Path] = {}
    for domain in ("app_core", "wb_identity", "wb_upload", "wb_ocr"):
        secret_path = state_root / (domain + ".json")
        secret_path.write_text(
            json.dumps({"format": "lyraflock-application-postgres-v1", **asdict(databases[domain].profile)}),
            encoding="utf-8",
        )
        secret_path.chmod(0o600)
        secret_paths[domain] = secret_path
    settings = Settings.model_validate(
        {
            **{domain + "_postgres_secret_file": str(secret_paths[domain])
               for domain in ("wb_identity", "wb_upload", "wb_ocr")},
            "conversation_postgres_secret_file": str(secret_paths["app_core"]),
            "storage_backup_key_file": str(layout.backup_key_file),
            "storage_generation": databases["app_core"].profile.storage_generation,
        }
    )
    return project_application_runtime_plan(settings, runtime_root=layout.root)


def _static_root(tmp_path: Path) -> Path:
    """创建 FastAPI 静态挂载所需的最小普通文件闭集。"""

    static_root = tmp_path / "dist"
    (static_root / "assets").mkdir(parents=True)
    (static_root / "index.html").write_text("<!doctype html>", encoding="utf-8")
    (static_root / "assets/document-frame.html").write_text(
        "<!doctype html><title>Word preview</title>", encoding="utf-8"
    )
    return static_root


def _application(
    plan: ApplicationRuntimePlan,
    accounts: AccountStore,
    static_root: Path,
    *,
    knowledge_ports: KnowledgeManagementPortsV1 | None = None,
    upload_store: UploadStore | None = None,
    import_preparation: ImportPreparationPort | None = None,
) -> FastAPI:
    """创建不执行真实上游探测、但使用真实 PostgreSQL/会话容器的业务工作台应用。"""

    registry = MaterialReadinessRegistry(
        items=tuple(
            MaterialReadinessItem(
                domain=domain,
                real_integration_allowed=False,
                block_reason_code=f"{domain.value.upper()}_BUSINESS_WORKBENCH_TEST_BLOCKED",
            )
            for domain in (MaterialDomain.MODEL_SERVICE,)
        )
    )
    installation = installation_for(static_root.parent)
    platform = native_workbench_ports(installation)
    contexts = BusinessWorkbenchRequestContextProvider(accounts, plan.authorization_catalog)
    runtime = RuntimeApplicationContainer(
        plan=plan,
        material_registry=registry,
        knowledge_authenticator=contexts,
        workbench_execution_identity=contexts,
        startup_timeout_seconds=45.0,
        resource_close_timeout_seconds=30.0,
    )
    if knowledge_ports is not None:
        app = create_business_workbench_application(
            services=build_workbench_services(runtime, plan, diagnostics=platform.diagnostics),
            contexts=contexts,
            account_store=accounts,
            static_root=static_root,
            base_url="https://workbench.example.internal",
            controls=build_workbench_control(knowledge_ports, accounts, platform=platform),
            upload_store=upload_store,
            import_preparation=import_preparation,
        )
    else:
        app = create_business_workbench_schema_application(
            services=build_workbench_services(runtime, plan, diagnostics=platform.diagnostics),
            contexts=contexts,
            account_store=accounts,
            static_root=static_root,
            base_url="https://workbench.example.internal",
        )
    # 适配层只注册路由；测试宿主显式拥有这一个资源生命周期。
    app.state.runtime_container = runtime
    resources = (_AccountLifecycle(accounts), runtime) if upload_store is None else (
        _AccountLifecycle(accounts), upload_store.database, runtime,
    )
    app.router.lifespan_context = build_runtime_lifespan(resources)
    return app
