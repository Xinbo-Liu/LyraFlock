"""应用运行根、已挂载状态卷和插件本地控制目录的唯一纯路径投影。"""

from pathlib import Path, PurePath

from agent_contracts.deployment.runtime_layout import LOCAL_STATE_PATH
from agent_contracts.foundation.references import is_managed_storage_reference
from agent_contracts.plugins.models import document_digest


def plugin_control_root(application_root: Path) -> Path:
    """从应用运行根投影已登记可写状态卷，宿主和容器入口不得混用各自根路径。"""
    if not application_root.is_absolute():
        raise ValueError("plugin_application_root_not_absolute")
    return application_root / LOCAL_STATE_PATH / "plugins"


def plugin_instance_id(control_root: PurePath, storage_generation: str, configuration_path: PurePath) -> str:
    """绑定独立存储代次与受管路径，防止容器共享 /app 路径时把不同实例视为同一目标。"""
    if not control_root.is_absolute() or not configuration_path.is_absolute():
        raise ValueError("plugin_binding_path_not_absolute")
    if not is_managed_storage_reference(storage_generation):
        raise ValueError("plugin_storage_generation_invalid")
    return document_digest({"schema": 1, "plugin_control_root": str(control_root),
                            "storage_generation": storage_generation,
                            "configuration_path": str(configuration_path)})
