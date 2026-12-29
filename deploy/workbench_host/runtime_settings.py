"""从实例的 Settings 快照装配工作台运行计划。"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from agent_contracts.deployment.application_data import ApplicationDataLayout
from agent_contracts.deployment.configuration import runtime_config_environment_name
from app.composition.workbench.installation import WorkbenchInstallation


def required_layout_environment(installation: WorkbenchInstallation) -> dict[str, str]:
    """声明部署文件必须明示的四项中立存储身份。"""
    layout = ApplicationDataLayout.from_root(installation.data_root)
    return {
        **{
            runtime_config_environment_name(role + "_postgres_secret_file"): str(
                getattr(installation.application_postgres_secrets, role)
            )
            for role in ("wb_identity", "wb_upload", "wb_ocr")
        },
        runtime_config_environment_name("conversation_postgres_secret_file"): str(
            installation.application_postgres_secrets.app_core
        ),
        runtime_config_environment_name("storage_backup_key_file"): str(layout.backup_key_file),
        runtime_config_environment_name("storage_generation"): installation.storage_generation,
    }


def require_layout_environment(environment: Mapping[str, str], installation: WorkbenchInstallation) -> None:
    """拒绝安装时省略或改变固定应用目录的环境文件。"""
    if any(environment.get(key) != value for key, value in required_layout_environment(installation).items()):
        raise ValueError("正式运行环境文件的会话或备份路径与安装目录不一致")


def application_plugin_file(environment: Mapping[str, str], application_root: Path) -> Path | None:
    """按服务使用的应用根解析部署声明，预检和安装共用同一路径。"""
    from app.filesystem.local_paths import resolve_application_local_path

    key = "plugin_configuration_file"
    value = environment.get(runtime_config_environment_name(key))
    return resolve_application_local_path(value, application_root=application_root, field_name=key) if value else None


def application_capacity(
    environment: Mapping[str, str], plugin_path: Path | None,
) -> dict[str, tuple[Path, int]]:
    """统一收集聊天和视觉资源。不同端点共享物理身份时只登记一次，不读取模型凭据。"""
    from app.infrastructure.model_registration import profiles_for_installation
    from app.settings.config import Settings
    from runtime_control.capacity import resource_capacity_files, resource_lock_path

    directory = environment.get(runtime_config_environment_name("model_resource_lock_directory"), "")
    name = "model_gateway_max_concurrency"
    slots = int(environment.get(runtime_config_environment_name(name), Settings.model_fields[name].default))
    refs = {profile.resource_ref for profile in profiles_for_installation(environment)}
    if plugin_path is not None:
        from agent_contracts.runtime.model_configuration import model_resource_ref
        from app.infrastructure.plugins.configuration import PluginDeploymentStore
        from internal_plugins.ocr.provider import deployment_configuration

        for binding in PluginDeploymentStore(plugin_path).load():
            if binding.plugin_id == "ocr":
                deployment = deployment_configuration(binding.runtime_configuration(enabled=False))
                refs.update(
                    model_resource_ref(model.endpoint, model.resource_identity)
                    for model in deployment.models if model.uses_vision_transport
                )
    if not directory:
        if slots != 1 and refs:
            raise ValueError("workbench_model_capacity_directory_required")
        return {}
    root = Path(directory)
    if not root.is_absolute() or root.resolve() != root:
        raise ValueError("workbench_model_capacity_directory_invalid")
    for ref in refs:
        resource_capacity_files(resource_lock_path(root, ref), ref, slots)
    return {ref: (root, slots) for ref in refs}
