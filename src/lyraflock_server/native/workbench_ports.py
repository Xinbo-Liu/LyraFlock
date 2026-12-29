"""从原生安装清单装配工作台的平台端口，固定每个辅助程序的实例归属。"""

from __future__ import annotations

import os

from agent_contracts.deployment.runtime_layout import (
    WORKBENCH_DIAGNOSTICS_HELPER_PATH,
    WORKBENCH_IMPORT_PREPARATION_HELPER_PATH,
    WORKBENCH_OPERATION_HELPER_PATH,
    WORKBENCH_PREVIEW_HELPER_PATH,
)
from app.composition.workbench.installation import WorkbenchInstallation
from lyraflock_server.native.diagnostic_reader import HostDiagnosticReader
from lyraflock_server.native.import_preparation_client import LocalImportPreparation
from lyraflock_server.native.material_reader import host_material_reader
from lyraflock_server.native.operation_runtime import host_operation_dispatcher
from lyraflock_server.workbench_composition import WorkbenchPlatformPorts


def native_workbench_ports(installation: WorkbenchInstallation) -> WorkbenchPlatformPorts:
    """在原生宿主上将每项能力绑定到安装器登记的同一实例。"""
    path = installation.application_instance_resources.host_path
    diagnostics = HostDiagnosticReader(helper_path=path(WORKBENCH_DIAGNOSTICS_HELPER_PATH))
    if installation.knowledge_service_endpoints is None:
        return WorkbenchPlatformPorts(diagnostics=diagnostics)
    return WorkbenchPlatformPorts(
        diagnostics=diagnostics,
        operations=host_operation_dispatcher(helper_path=path(WORKBENCH_OPERATION_HELPER_PATH)),
        materials=host_material_reader(path(WORKBENCH_PREVIEW_HELPER_PATH)),
        imports=LocalImportPreparation(helper_path=path(WORKBENCH_IMPORT_PREPARATION_HELPER_PATH)),
        caller_uid=os.getuid() if hasattr(os, "getuid") else None,
    )
