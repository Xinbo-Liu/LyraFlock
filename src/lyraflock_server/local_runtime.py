"""单机包和单机容器共享的进程诊断与运行凭据路径映射。"""

import os
from datetime import UTC, datetime, timedelta
from typing import Literal

from agent_contracts.deployment.postgres_roles import application_runtime_domains
from agent_contracts.observability.runtime_logs import (
    RuntimeDiagnosticExportV1,
    RuntimeLogPageV1,
    RuntimeLogQueryV1,
    RuntimeOverviewV1,
    RuntimePersistentComponentV1,
    RuntimeServiceObservationV1,
)
from app.composition.workbench.runtime_binding import WorkbenchRuntimeBinding
from app.settings.deployment import config_environment_name


def storage_environment(instance: WorkbenchRuntimeBinding) -> dict[str, str]:
    """从同一实例投影运行代次和四个职责的私密文件路径，环境中不包含凭据原文。"""
    paths = instance.application_postgres_secrets
    fields = {
        "storage_generation": instance.storage_generation,
        "storage_backup_key_file": str(instance.backup_key_file),
    }
    for key in application_runtime_domains("workbench"):
        name = "conversation" if key == "app_core" else key
        fields[name + "_postgres_secret_file"] = str(getattr(paths, key))
    return {config_environment_name(name): value for name, value in fields.items()}


class LocalDiagnostics:
    """只报告本进程能够直接确认的事实，Web 账号无权读取宿主系统日志。"""

    def __init__(self, instance_id: str, unit: str) -> None:
        """使用当前实例和运行入口给出的服务标识。"""
        self._instance_id = instance_id
        self._unit = unit
        self._started = datetime.now(UTC)

    async def read[T](
        self, action: Literal["overview", "events", "export"], result_type: type[T], query: RuntimeLogQueryV1,
    ) -> T:
        """概览提供当前进程的观测，日志或导出请求明确标记宿主日志不可用。"""
        now = datetime.now(UTC)
        service = RuntimeServiceObservationV1(
            self._unit, "available", main_pid=os.getpid(), started_at=self._started,
            active_state="active", sub_state="running",
        )
        overview = RuntimeOverviewV1(
            now, None, None, [RuntimePersistentComponentV1(self._unit, service, "persistent_service")],
            None, self._instance_id, "unavailable",
        )
        until = query.until or now
        logs = RuntimeLogPageV1([], "unavailable", query.since or until - timedelta(hours=1), until,
                                reason="journal_access_requires_operator")
        result = {"overview": overview, "events": logs, "export": RuntimeDiagnosticExportV1(overview, logs)}[action]
        if not isinstance(result, result_type):
            raise ValueError("diagnostics_response_type_invalid")
        return result
