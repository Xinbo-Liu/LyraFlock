"""root 操作入口只唤醒或观察已登记后台单元，不参与安装。"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from agent_contracts.deployment.runtime_layout import (
    HOST_SYSTEMCTL_EXECUTABLE_PATH,
    KNOWLEDGE_MANAGED_UNIT_PREFIX_V1,
    WORKBENCH_EVALUATION_PREPARATION_KIND_V1,
)
from app.composition.workbench.application_resources import workbench_host_environment

if TYPE_CHECKING:
    from app.composition.workbench.installation import WorkbenchInstallation


def _import_capacity(installation: WorkbenchInstallation) -> None:
    """按实例登记的本地资源判断能否启动导入单元。"""
    from app.composition.workbench.installation import knowledge_host
    from knowledge_base.adapters.execution.deployment_paths import bind_isolated_deployment_paths_v1
    from knowledge_base.adapters.execution.storage_capacity import require_online_import_capacity_v1

    with bind_isolated_deployment_paths_v1(**knowledge_host(installation)) as paths:
        require_online_import_capacity_v1(paths)


def _start_fixed_unit(unit: str) -> None:
    """只执行当前入口已限定的 systemd 单元；不接受命令或路径输入。"""
    subprocess.run(
        (str(HOST_SYSTEMCTL_EXECUTABLE_PATH), "start", "--no-block", unit),
        check=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=30,
        env=workbench_host_environment(),
    )


def wake_main(*, installation_file: Path) -> int:
    """先校验操作种类与引用，再按登记实例唤醒或观察固定 systemd 单元。"""
    from agent_contracts.knowledge.primitives import require_uuidv7_v1
    from knowledge_base.domain.governance.control import AdministrativeProcessingKindV1, background_control_units_v1

    if sys.platform != "linux" or os.geteuid() != 0:
        return 2
    arguments = sys.argv[1:]
    inspect = arguments[:1] == ["inspect"]
    if inspect:
        arguments = arguments[1:]
    background_units = {item.unit_code: item for item in background_control_units_v1()}
    processing_kinds = {kind.value: kind for kind in AdministrativeProcessingKindV1}
    shared_maintenance = len(arguments) == 1
    if shared_maintenance:
        if arguments[0] not in background_units:
            return 2
    else:
        if len(arguments) != 2 or arguments[0] not in {*processing_kinds, WORKBENCH_EVALUATION_PREPARATION_KIND_V1}:
            return 2
        try:
            require_uuidv7_v1(arguments[1], field_name="operation_ref")
        except ValueError:
            return 2

    from app.composition.workbench.installation import load_bound_installation
    from knowledge_base.domain.execution.local_launcher import ImportCapacityUnavailable

    try:
        installation = load_bound_installation(installation_file)
        if shared_maintenance:
            unit = f"{KNOWLEDGE_MANAGED_UNIT_PREFIX_V1}{arguments[0]}.service"
        else:
            unit = (
                f"{installation.application_instance_resources.evaluation_unit_prefix}{arguments[1]}.service"
                if arguments[0] == WORKBENCH_EVALUATION_PREPARATION_KIND_V1
                else f"{KNOWLEDGE_MANAGED_UNIT_PREFIX_V1}"
                f"{processing_kinds[arguments[0]].template_unit_code}{arguments[1]}.service"
            )
        resources = installation.knowledge_resources
        journal_namespace = installation.application_instance_resources.journal_namespace
        if unit.startswith(KNOWLEDGE_MANAGED_UNIT_PREFIX_V1):
            unit = resources.unit(unit)
            journal_namespace = resources.journal_namespace
        if inspect:
            from deploy.workbench_host.operation_observation import inspect_fixed_unit

            result = inspect_fixed_unit(
                unit,
                shared_maintenance=shared_maintenance,
                journal_namespace=journal_namespace,
            )
            result.task_type = background_units[arguments[0]].task_type if shared_maintenance else None
            print(result.model_dump_json())
            return 0
        if arguments[0] == AdministrativeProcessingKindV1.IMPORT.value:
            try:
                _import_capacity(installation)
            except ImportCapacityUnavailable as wait:
                print(wait.failure_code)
                return 0
        _start_fixed_unit(unit)
    except (OSError, ValueError, subprocess.SubprocessError):
        return 1
    return 0
