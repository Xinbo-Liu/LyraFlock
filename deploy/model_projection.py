"""以登记的应用身份读取模型配置和凭据，编译资料评测任务的模型绑定。"""

import base64
import codecs
import json
import os
import sys
from pathlib import Path

from agent_contracts.deployment.runtime_layout import (
    TASK_MODEL_CONFIGURATION_MAX_BYTES,
    TASK_MODEL_CREDENTIALS_MAX_BYTES,
)
from deploy.application_identity import ApplicationAccountPlan, preflight_application_identity

PROJECTION_INPUT = "LYRAFLOCK_KB_QUERY_MODEL_INSTALLATION_INPUT"
# 两个字段各自补齐 base64 尾组；固定 JSON 外壳使用与输出相同的编码规则。
PROJECTION_OUTPUT_MAX_BYTES = sum(
    4 * ((size + 2) // 3) for size in (TASK_MODEL_CONFIGURATION_MAX_BYTES, TASK_MODEL_CREDENTIALS_MAX_BYTES)
) + len(json.dumps({"configuration": "", "credential": ""}).encode("ascii"))


def project_task_model() -> int:
    """预载可信模块，降为应用身份，输出已登记模型的安装配置与独立凭据映射。

    容器使用固定 UID/GID，原生实例使用已核应用账号或首次预检的空闲数值身份。降权后复用共用配置加载器、
    读取私密文件并编译提供方；失败只返回退出码。
    """
    try:
        raw = os.environ.pop(PROJECTION_INPUT)
        os.environ.clear()
        if sys.platform != "linux" or os.geteuid() != 0:
            return 1
        value = json.loads(raw)
        if not isinstance(value, dict) or set(value) != {
            "environment", "application_root", "application_account", "application_account_plan",
        }:
            return 1
        environment, root = value["environment"], value["application_root"]
        if (not isinstance(environment, dict) or not isinstance(root, str)
                or not all(isinstance(key, str) and isinstance(item, str) for key, item in environment.items())):
            return 1
        account = value["application_account"]
        plan_value = value["application_account_plan"]
        plan = None if plan_value is None else ApplicationAccountPlan.from_object(plan_value)
        uid, gid = preflight_application_identity(account, plan)
        # 子进程在降权前装入应用模块和 URL 规范化所需的 IDNA 编解码器。
        from app.composition.model_configuration import task_model_configuration
        from app.settings.loader import load_runtime_settings

        codecs.lookup("idna")
        os.setgroups([])
        os.setgid(gid)
        os.setuid(uid)
        settings = load_runtime_settings(environment, application_root=Path(root))
        configuration, credential = task_model_configuration(settings)
        if (not 0 < len(configuration) <= TASK_MODEL_CONFIGURATION_MAX_BYTES
                or len(credential) > TASK_MODEL_CREDENTIALS_MAX_BYTES):
            return 1
        sys.stdout.write(json.dumps({
            "configuration": base64.b64encode(configuration).decode("ascii"),
            "credential": base64.b64encode(credential).decode("ascii"),
        }))
        return 0
    except Exception:
        return 1
