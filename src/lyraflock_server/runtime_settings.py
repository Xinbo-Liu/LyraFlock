"""核对工作台的运行凭据与存储代次，再从正式配置创建应用计划。"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from agent_contracts.deployment.application_data import ApplicationDataLayout
from app.composition.workbench.runtime_binding import WorkbenchRuntimeBinding
from host_filesystem.path_safety import normalize_absolute_path

if TYPE_CHECKING:
    from contextlib import AbstractAsyncContextManager

    from app.application.model_configuration.service import ModelConfigurationService
    from app.composition.plan import ApplicationRuntimePlan
    from app.settings.models import Settings


def load_shared_runtime_settings(
    installation: WorkbenchRuntimeBinding,
) -> tuple[Settings, ApplicationRuntimePlan]:
    """核对工作台运行配置、四个数据库角色、备份密钥和存储代次。"""
    from app.composition.settings_plan import project_application_runtime_plan
    from app.infrastructure.knowledge_clock import sample_knowledge_clock
    from app.settings.loader import load_runtime_settings

    layout = ApplicationDataLayout.from_root(installation.data_root)
    settings = load_runtime_settings(application_root=layout.root)
    checked_paths = (
        (settings.wb_identity_postgres_secret_file, installation.application_postgres_secrets.wb_identity),
        (settings.wb_upload_postgres_secret_file, installation.application_postgres_secrets.wb_upload),
        (settings.wb_ocr_postgres_secret_file, installation.application_postgres_secrets.wb_ocr),
        (settings.conversation_postgres_secret_file, installation.application_postgres_secrets.app_core),
        (settings.storage_backup_key_file, installation.backup_key_file),
    )
    if settings.storage_generation != installation.storage_generation or any(
        normalize_absolute_path(actual, field_name="runtime_storage_path") != expected
        for actual, expected in checked_paths
    ):
        raise ValueError("运行配置的存储身份与当前安装目录不一致")
    plan = project_application_runtime_plan(settings, runtime_root=layout.root)
    plan = replace(plan, message_execution=replace(plan.message_execution, clock=sample_knowledge_clock))
    return settings, plan


async def manage_bound_models(
    installation: WorkbenchRuntimeBinding, action: str, payload: str = "{}",
) -> dict[str, object]:
    """部署初始化和模型管理均核对本实例的库、职责与代次，再执行同一模型用例。"""
    from app.composition.model_profiles import open_instance_model_configuration
    from app.infrastructure.postgres import PostgresDatabase, load_postgres_profile
    from lyraflock_server.model_configuration import manage_model_configuration
    from lyraflock_server.runtime_storage import require_database_binding

    def open_bound(settings: Settings) -> AbstractAsyncContextManager[ModelConfigurationService]:
        path = installation.application_postgres_secrets.app_core
        if (Path(settings.conversation_postgres_secret_file) != path
                or settings.storage_generation != installation.storage_generation):
            raise ValueError("workbench_model_database_binding_invalid")
        database = PostgresDatabase(load_postgres_profile(path))
        require_database_binding(database, installation, "app_core", read_only=False)
        return open_instance_model_configuration(settings, database=database)

    return await manage_model_configuration(action, installation.data_root, payload, open_models=open_bound)
