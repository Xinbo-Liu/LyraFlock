"""由标准包的低权限 Web 单元进入正式装配。进程只持有本角色凭据。"""

from __future__ import annotations

import os
import sys
from datetime import UTC, datetime, timedelta
from typing import Literal

from agent_contracts.observability.runtime_logs import (
    RuntimeDiagnosticExportV1,
    RuntimeLogPageV1,
    RuntimeLogQueryV1,
    RuntimeOverviewV1,
    RuntimePersistentComponentV1,
    RuntimeServiceObservationV1,
)
from app.settings.deployment import config_environment_name
from lyraflock_server.combined_application import serve_application
from lyraflock_server.native.runtime_lease import workbench_writer_lease
from lyraflock_server.workbench_composition import WorkbenchPlatformPorts
from scripts.operations.workbench.instance import PACKAGE, WEB_ROLES, Instance
from scripts.operations.workbench.models import ChatService


class LocalDiagnostics:
    """只报告本进程能够直接确认的事实。Web 账号无权读取宿主系统日志。"""

    def __init__(self, instance: Instance) -> None:
        self._instance = instance
        self._started = datetime.now(UTC)

    async def read[T](
        self, action: Literal["overview", "events", "export"], result_type: type[T], query: RuntimeLogQueryV1,
    ) -> T:
        instance = self._instance
        now = datetime.now(UTC)
        unit = instance.unit("web") + ".service"
        service = RuntimeServiceObservationV1(
            unit, "available", main_pid=os.getpid(), started_at=self._started,
            active_state="active", sub_state="running",
        )
        overview = RuntimeOverviewV1(
            now, None, None, [RuntimePersistentComponentV1(unit, service, "persistent_service")],
            None, instance.storage_instance_id, "unavailable",
        )
        until = query.until or now
        logs = RuntimeLogPageV1([], "unavailable", query.since or until - timedelta(hours=1), until,
                                reason="journal_access_requires_operator")
        result = {"overview": overview, "events": logs, "export": RuntimeDiagnosticExportV1(overview, logs)}[action]
        if not isinstance(result, result_type):
            raise ValueError("diagnostics_response_type_invalid")
        return result


def settings(instance: Instance) -> dict[str, str]:
    """只向原运行配置编译器提交非敏感数据和只读凭据文件名。"""
    config = instance.runtime("web") / "access"
    paths = instance.application_postgres_secrets
    fields = {
        "storage_generation": instance.storage_generation,
        "storage_backup_key_file": str(instance.backup_key_file),
        "build_commit": instance.commit,
    }
    for key in WEB_ROLES:
        name = "conversation" if key == "app_core" else key
        fields[name + "_postgres_secret_file"] = str(getattr(paths, key))
    model = ChatService.read(config)
    if model is not None:
        fields.update(model.settings(config / "credential"))
    if (config / "plugins.json").is_file():
        fields["plugin_configuration_file"] = str(config / "plugins.json")
    return {config_environment_name(name): value for name, value in fields.items()}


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
        serve_application(
            instance, platform=WorkbenchPlatformPorts(diagnostics=LocalDiagnostics(instance)),
            host="127.0.0.1", port=instance.port,
            tls=(access / "site.crt", access / "site.key"),
            local_postgres_volume=runtime / "volume",
        )
    return 0
