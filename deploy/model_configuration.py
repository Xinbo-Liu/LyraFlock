"""模型配置命令的实例定位、请求编码与回执核对。"""

import asyncio
import base64
from argparse import Namespace
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from agent_contracts.deployment.runtime_layout import RUNTIME_GID, RUNTIME_UID, compose_application_root_path
from agent_contracts.foundation.strict_json import dumps_canonical_json, loads_strict_json
from agent_contracts.runtime.model_configuration import (
    MODEL_CONFIGURATION_MAX_REQUEST_BYTES,
    MODEL_CONFIGURATION_MAX_REVISION,
    MODEL_CONFIGURATION_SCHEMA,
    is_model_configuration_receipt,
)
from deploy.runtime_module_authorization import authorized_python_module_args
from scripts.common.stable_file_input import StableFileReader, consume_stable_regular_file

if TYPE_CHECKING:
    from deploy.control_plane.contracts import CommandRunner
    from deploy.operator_control import OperatorContext


def _encode_model_request(value: dict[str, object]) -> str:
    """在传给实例前按完整请求的 UTF-8 字节数核对大小。"""
    payload = dumps_canonical_json(value)
    if len(payload.encode()) > MODEL_CONFIGURATION_MAX_REQUEST_BYTES:
        raise ValueError("模型管理请求过大")
    return payload


def model_command_payload(action: str, *, model_ref: str | None = None, expected_model_ref: str | None = None,
                          file: Path | None = None, revision: int | None = None,
                          expected_revision: int | None = None, before: int | None = None) -> str:
    """核对请求大小、目标和历史游标，完整的档位参数由选定实例验证。"""
    if action in {"prepare", "list"}:
        if model_ref is not None:
            raise ValueError("实例级模型管理动作不接受 --model-ref")
        return "{}"
    if not model_ref:
        raise ValueError("模型管理需要 --model-ref")
    if action == "activate":
        return _encode_model_request({"model_ref": model_ref, "expected_model_ref": expected_model_ref})
    if action == "update":
        if file is None:
            raise ValueError("模型配置更新需要 --file")

        def consume(reader: StableFileReader) -> str:
            """读取完整更新对象；文件身份与实际字节上限由共同读取边界核验。"""
            raw = reader.read_all()
            value = loads_strict_json(raw.decode("utf-8"))
            if not isinstance(value, dict):
                raise ValueError("模型配置更新必须是 JSON 对象")
            if "model_ref" in value and value["model_ref"] != model_ref:
                raise ValueError("更新文件的模型引用与 --model-ref 不一致")
            return _encode_model_request({**value, "model_ref": model_ref})

        return consume_stable_regular_file(file, max_bytes=MODEL_CONFIGURATION_MAX_REQUEST_BYTES,
                                           allow_empty=False, consumer=consume)
    if action == "restore":
        return _encode_model_request(
            {"model_ref": model_ref, "expected_revision": expected_revision, "target_revision": revision}
        )
    if action == "history":
        if before is not None and (type(before) is not int or not 1 <= before <= MODEL_CONFIGURATION_MAX_REVISION):
            raise ValueError("历史游标超出模型修订范围")
        return _encode_model_request({"model_ref": model_ref, "before": before})
    if action != "show":
        raise ValueError("模型管理动作无效")
    return _encode_model_request({"model_ref": model_ref})


def execute_model_command(
    action: str, args: Namespace, execute: Callable[[str], dict[str, object]],
) -> dict[str, object]:
    """将命令输入错误转为模型回执，实例执行阶段保留自己的失败分类。"""
    try:
        payload = model_command_payload(
            action, model_ref=getattr(args, "model_ref", None),
            expected_model_ref=getattr(args, "expected_model_ref", None),
            file=getattr(args, "file", None), revision=getattr(args, "revision", None),
            expected_revision=getattr(args, "expected_revision", None), before=getattr(args, "before", None),
        )
    except (OSError, ValueError):
        return {"schema": MODEL_CONFIGURATION_SCHEMA, "action": action,
                "exit_code": 1, "error_code": "model_configuration_invalid"}
    return execute(payload)


def managed_model_configuration(context: "OperatorContext", action: str, payload: str, *,
                                 runner: "CommandRunner") -> dict[str, object]:
    """只在已核验的活动容器内调用登记模块，配置变更不重启实例。"""
    from deploy.control_plane.diagnostics import control_error
    from deploy.operator_control import _require_active_release_unchanged, _resolve_container

    _require_active_release_unchanged(context)
    container = _resolve_container(context, "backend", runner)
    if context.active_release is None or container.public_runtime.get("running") is not True:
        raise control_error("MODEL_INSTANCE_UNAVAILABLE", "backend", "选定实例没有可验证的运行进程", "检查实例状态")
    module = authorized_python_module_args(context.active_release, "backend",
                                           "scripts.operations.runtime.model_configuration")
    result = runner.run(("docker", "exec", "--user", f"{RUNTIME_UID}:{RUNTIME_GID}", container.container_id,
        "python", "-B", *module, action, "--runtime-root", str(compose_application_root_path()),
        "--payload", base64.b64encode(payload.encode()).decode()), check=False)
    _require_active_release_unchanged(context)
    value = loads_strict_json(result.stdout)
    if not is_model_configuration_receipt(value, action) or value["exit_code"] != result.returncode:
        raise ValueError("模型管理回执无效，请读取当前修订核对结果")
    return value


def local_model_configuration(runtime_root: Path, action: str, payload: str) -> dict[str, object]:
    """开发环境使用当前项目解释器和应用根；部署宿主不承担应用运行依赖。"""
    from deploy.control_plane.contracts import DeploymentControlError, Diagnostic

    try:
        from lyraflock_server.model_configuration import manage_model_configuration
    except ModuleNotFoundError as error:
        raise DeploymentControlError(Diagnostic("MODEL_RUNTIME_REQUIRED", "model",
            "本机模型管理需要项目运行依赖", "使用项目虚拟环境执行 deploy/deploy.py，或选择已部署实例")) from error

    return asyncio.run(manage_model_configuration(action, runtime_root, payload))
