"""原生插件管理使用固定安装身份；在线配置与维护切换共享部署路径解析。"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from agent_contracts.deployment.configuration import runtime_config_environment_name
from agent_contracts.plugins.management import PluginControlAction
from agent_contracts.plugins.paths import plugin_control_root, plugin_instance_id
from app.composition.workbench.installation import WorkbenchInstallation
from app.filesystem.local_paths import resolve_application_local_path
from app.infrastructure.plugins.control import PluginControlClient
from app.settings.formal_environment import read_formal_environment_file
from deploy.plugin_management import manage_bound_plugins
from deploy.workbench_host.runtime_settings import require_layout_environment

if TYPE_CHECKING:
    from deploy.control_plane.contracts import CommandRunner


def _deployment_file(installation: WorkbenchInstallation) -> Path:
    """在线管理与维护只从同一受管环境解析部署声明，相对路径绑定实例数据根。"""
    environment = read_formal_environment_file(installation.formal_environment_file)
    require_layout_environment(environment, installation)
    configuration = environment.get(runtime_config_environment_name("plugin_configuration_file"))
    if not configuration:
        raise ValueError("plugin_configuration_missing")
    return resolve_application_local_path(configuration, application_root=installation.data_root,
                                          field_name="plugin_configuration_file")


def bound_plugin_client(installation: WorkbenchInstallation) -> PluginControlClient:
    """绑定安装记录的实例、配置和私有 Unix 端点。"""
    configuration_path = _deployment_file(installation)
    root = plugin_control_root(installation.data_root)
    return PluginControlClient(root, plugin_instance_id(root, installation.storage_generation, configuration_path),
                                 configuration_path)


def manage_plugins(installation: WorkbenchInstallation, action: PluginControlAction, *,
                   plugin_id: str | None = None, operation_id: str | None = None,
                   configuration_json: str | None = None) -> dict[str, object]:
    """只管理固定安装文件对应的实例；操作者不能在命令参数中改换根、配置或存储代次。"""
    return manage_bound_plugins(lambda: bound_plugin_client(installation), action, plugin_id=plugin_id,
                                operation_id=operation_id, configuration_json=configuration_json)


def transition_plugins(installation: WorkbenchInstallation, action: str, *, runner: CommandRunner,
                       arguments: Sequence[str], preview: bool) -> dict[str, object]:
    """原生维护执行当前安装代码，数据库与锁继续使用原实例登记，不读取调用方环境。"""
    from deploy.plugin_management import run_plugin_transition
    from deploy.workbench_host.application_database import require_postgres_installation_binding

    binding = require_postgres_installation_binding(installation)
    return run_plugin_transition(binding, action, runtime_root=installation.data_root,
        source_root=installation.repository_root,
        deployment_file=_deployment_file(installation), runner=runner, arguments=arguments, preview=preview)
