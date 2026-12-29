"""宿主读取受管环境，应用身份执行本实例的模型配置管理用例。"""

import argparse
import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.runtime.model_configuration import (
    MODEL_CONFIGURATION_ACTIONS,
    MODEL_CONFIGURATION_MAX_REQUEST_BYTES,
    is_model_configuration_receipt,
)
from app.composition.workbench.application_resources import workbench_host_environment
from app.composition.workbench.installation import WorkbenchInstallation, load_bound_installation
from app.settings.formal_environment import read_formal_environment_file
from deploy.workbench_host.application_entry import application_entry_arguments
from deploy.workbench_host.runtime_settings import require_layout_environment


def manage_models(installation: WorkbenchInstallation, action: str, payload: str) -> dict[str, object]:
    """按服务启动的身份边界传递配置；root 不读取应用凭据或访问配置数据库。"""
    if action not in MODEL_CONFIGURATION_ACTIONS or len(payload.encode()) > MODEL_CONFIGURATION_MAX_REQUEST_BYTES:
        raise ValueError("workbench_model_configuration_input_invalid")
    environment = read_formal_environment_file(installation.formal_environment_file)
    require_layout_environment(environment, installation)
    process = subprocess.run(
        application_entry_arguments(installation, "model_configuration", action),
        input=payload, capture_output=True, text=True, encoding="utf-8", check=False, timeout=30,
        env={**workbench_host_environment(), **environment},
    )
    if process.returncode:
        raise ValueError("workbench_model_configuration_application_failed")
    result = loads_strict_json(process.stdout)
    if not is_model_configuration_receipt(result, action):
        raise ValueError("workbench_model_configuration_receipt_invalid")
    return result


def main(*, installation_file: Path) -> int:
    """应用进程核对执行身份和继承的实例环境，输出模型管理回执。"""
    from app.infrastructure.postgres import PostgresError
    from lyraflock_server.runtime_settings import manage_bound_models

    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("action", choices=MODEL_CONFIGURATION_ACTIONS)
    args = parser.parse_args()
    try:
        installation = load_bound_installation(installation_file)
        if sys.platform != "linux" or os.geteuid() != installation.application_instance_resources.backend_uid:
            raise ValueError("workbench_model_configuration_identity_invalid")
        payload = sys.stdin.read(MODEL_CONFIGURATION_MAX_REQUEST_BYTES + 1)
        if len(payload.encode()) > MODEL_CONFIGURATION_MAX_REQUEST_BYTES:
            raise ValueError("workbench_model_configuration_input_invalid")
        require_layout_environment(os.environ, installation)
        result = asyncio.run(manage_bound_models(installation, args.action, payload))
    except (OSError, ValueError, PostgresError):
        print(json.dumps({"reason": "workbench_model_configuration_application_failed"}), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0
