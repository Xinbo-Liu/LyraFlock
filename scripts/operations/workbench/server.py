"""由标准包的低权限 Web 单元进入正式装配。进程只持有本角色凭据。"""

from __future__ import annotations

import os
import sys

from app.settings.deployment import config_environment_name
from lyraflock_server.combined_application import serve_application
from lyraflock_server.local_runtime import LocalDiagnostics, storage_environment
from lyraflock_server.native.runtime_lease import workbench_writer_lease
from lyraflock_server.workbench_composition import WorkbenchPlatformPorts
from scripts.operations.workbench.instance import PACKAGE, Instance
from scripts.operations.workbench.models import ChatService


def settings(instance: Instance) -> dict[str, str]:
    """只向原运行配置编译器提交非敏感数据和只读凭据文件名。"""
    config = instance.runtime("web") / "access"
    fields = {"build_commit": instance.commit}
    model = ChatService.read(config)
    if model is not None:
        fields.update(model.settings(config / "credential"))
    if (config / "plugins.json").is_file():
        fields["plugin_configuration_file"] = str(config / "plugins.json")
    return storage_environment(instance) | {config_environment_name(name): value for name, value in fields.items()}


def main() -> int:
    """只从宿主创建的隔离目录启动单一 HTTP 服务。"""
    if os.geteuid() == 0 or not sys.flags.isolated or len(sys.argv) != 1:
        raise PermissionError("workbench_worker_requires_dedicated_account")
    runtime = PACKAGE.parent
    instance = Instance.model_validate_json((runtime / "instance.json").read_bytes())
    if runtime != instance.runtime("web") or os.geteuid() != instance.web_uid:
        raise PermissionError("workbench_service_identity_mismatch")
    os.environ.update(settings(instance))
    access = runtime / "access"
    with workbench_writer_lease(runtime / "instance.json"):
        if ChatService.read(access) is not None:
            import asyncio

            from lyraflock_server.runtime_settings import manage_bound_models
            result = asyncio.run(manage_bound_models(instance, "prepare"))
            if result["exit_code"] != 0:
                raise RuntimeError("无法准备默认模型和档位")
        diagnostics = LocalDiagnostics(instance.storage_instance_id, instance.unit("web") + ".service")
        serve_application(
            instance, platform=WorkbenchPlatformPorts(diagnostics=diagnostics),
            host="127.0.0.1", port=instance.port,
            tls=(access / "site.crt", access / "site.key"),
            local_postgres_volume=runtime / "volume",
        )
    return 0
