"""宿主插件管理绑定唯一实例；在线策略配置与停服期间的 MCP 登记使用不同入口。"""

from __future__ import annotations

import asyncio
import base64
import re
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.plugins.management import (
    PLUGIN_CONTROL_ACTIONS,
    PLUGIN_CONTROL_MUTATING_ACTIONS,
    PLUGIN_CONTROL_RESPONSE_MAX_BYTES,
    PLUGIN_MANAGEMENT_SCHEMA,
    PluginControlAction,
    invalid_plugin_configuration,
    parse_plugin_operation_id,
    plugin_management_failure,
)
from deploy.control_plane.contracts import DeploymentControlError

if TYPE_CHECKING:
    from argparse import Namespace

    from deploy.application_postgres import ApplicationPostgresBinding
    from deploy.control_plane.contracts import CommandRunner, CompletedCommand
    from deploy.operator_control import OperatorContext
    from scripts.operations.runtime.plugin_management import PluginManagementClient

type PluginRequest = Callable[[PluginControlAction, str | None, str | None, str | None], dict[str, object]]


def plugin_configuration_payload(file: Path | None) -> str | None:
    """有界读取配置提交；插件类型和修订由目标实例的应用服务验证。"""
    if file is None:
        return None
    with file.open("rb") as stream:
        raw = stream.read(65537)
    if len(raw) > 65536:
        raise ValueError("plugin_configuration_too_large")
    value = raw.decode("utf-8")
    document = loads_strict_json(value)
    if not isinstance(document, dict) or set(document) != {"expected_revision", "configuration"}:
        raise ValueError("plugin_configuration_invalid")
    return value


def runtime_document(text: str, action: str, returncode: int) -> dict[str, object]:
    """接受登记入口的有界回执，不把容器非协议输出直接展示给操作者。"""
    if len(text.encode("utf-8")) > PLUGIN_CONTROL_RESPONSE_MAX_BYTES:
        raise ValueError("plugin_management_result_too_large")
    document = loads_strict_json(text)
    if (not isinstance(document, dict) or document.get("schema") != PLUGIN_MANAGEMENT_SCHEMA
            or document.get("action") != action or type(document.get("exit_code")) is not int
            or document["exit_code"] != returncode or returncode not in {0, 1, 2}):
        raise ValueError("plugin_management_result_invalid")
    return document


def _bound_runtime_document(
    result: CompletedCommand, action: str, operation_id: str | None, *, preview: bool | None = None,
) -> dict[str, object]:
    """只采纳完整 stdout，并把管理回执绑定到原请求身份和维护预览状态。"""
    if result.stdout_truncated:
        raise ValueError("plugin_management_result_truncated")
    document = runtime_document(result.stdout, action, result.returncode)
    if (document.get("operation_id") != operation_id
            or preview is not None and document.get("preview") is not preview):
        raise ValueError("plugin_management_result_identity_mismatch")
    return document


def plugin_transition_arguments(args: Namespace) -> tuple[str, ...]:
    """正式部署与原生宿主共用维护参数，保留原操作身份与输入路径。"""
    arguments: list[str] = []
    for name in ("plugin_id", "operation_id", "expected_revision", "expected_deployment_sha256",
                 "target_deployment_file"):
        value = getattr(args, name, None)
        if value is not None:
            arguments.extend(("--" + name.replace("_", "-"),
                              str(value.absolute() if isinstance(value, Path) else value)))
    return tuple(arguments)


def run_plugin_transition(
    binding: ApplicationPostgresBinding, action: str, *, runtime_root: Path, deployment_file: Path,
    source_root: Path,
    runner: CommandRunner, arguments: Sequence[str], preview: bool,
) -> dict[str, object]:
    """执行已绑定实例的唯一 migrator，复用有界进程、隔离环境和严格机器回执。"""
    from deploy.application_postgres import managed_plugin_transition_command
    from deploy.bounded_subprocess import RegisteredPythonExecutable
    from deploy.control_plane.local_io import isolated_host_python_environment

    command = managed_plugin_transition_command(binding, action, runtime_root=runtime_root,
        deployment_file=deployment_file, source_root=source_root, arguments=arguments, preview=preview)
    operation_id = parse_plugin_operation_id(
        dict(zip(arguments[::2], arguments[1::2], strict=True)).get("--operation-id"))
    environment = isolated_host_python_environment()
    try:
        result = runner.run((RegisteredPythonExecutable(command[0]), *command[1:]), check=False, env=environment)
        return _bound_runtime_document(result, action, operation_id, preview=preview)
    except DeploymentControlError as error:
        code = error.diagnostics[0].code
    except (OSError, ValueError):
        code = "plugin_transition_result_unavailable"
    return {**plugin_management_failure(action, operation_id, code), "preview": preview}


def transition_plugins(
    action: str, *, runner: CommandRunner, arguments: Sequence[str], preview: bool, context: OperatorContext,
) -> dict[str, object]:
    """正式维护命令从冻结部署 Profile 解析实例，原生宿主由其安装记录绑定资源。"""
    from agent_contracts.deployment.configuration import deployment_input_specs_by_derived_value_kind
    from agent_contracts.deployment.layout import DeploymentReleaseLayout
    from deploy.application_postgres import application_postgres_binding_path, load_application_postgres_binding
    from deploy.control_plane.local_io import parse_env_file

    binding = load_application_postgres_binding(application_postgres_binding_path(context.instance_root))
    generation_key = deployment_input_specs_by_derived_value_kind()["storage_generation"].name
    deployment_name = context.profile.get("PLUGIN_CONFIGURATION_HOST_FILE")
    if context.active_release is None or not deployment_name:
        raise ValueError("plugin_transition_instance_binding_mismatch")
    # 存储代次是发布时派生的值，真源在活动发行的冻结运行环境，不属于用户 Profile。
    environment = parse_env_file(
        DeploymentReleaseLayout(context.active_release).resolved_environment, label="active environment",
    )
    if environment.get(generation_key) != binding.storage_generation:
        raise ValueError("plugin_transition_instance_binding_mismatch")
    return run_plugin_transition(binding, action, runtime_root=context.instance_root,
        source_root=context.active_release,
        deployment_file=Path(deployment_name), runner=runner, arguments=arguments, preview=preview)


def query_plugin_container(release_root: Path, container_id: str, action: str, *, runner: CommandRunner,
                           plugin_id: str | None = None, operation_id: str | None = None,
                           expected_revision: str | None = None,
                           configuration_json: str | None = None) -> dict[str, object]:
    """精确活动容器已由调用方核验；这里只有登记模块与私有端点参数，不接受任意命令。"""
    from agent_contracts.deployment.runtime_layout import RUNTIME_GID, RUNTIME_UID, compose_application_root_path
    from deploy.runtime_module_authorization import authorized_python_module_args

    if action not in PLUGIN_CONTROL_ACTIONS or re.fullmatch(r"[0-9a-f]{64}", container_id) is None:
        raise ValueError("plugin_control_target_invalid")
    module = authorized_python_module_args(release_root, "backend", "scripts.operations.runtime.plugin_management")
    arguments = ["docker", "exec", "--user", f"{RUNTIME_UID}:{RUNTIME_GID}", container_id,
                 "python", "-B", *module, action, "--runtime-root", str(compose_application_root_path())]
    if configuration_json is not None:
        arguments.append("--configuration=" + base64.b64encode(configuration_json.encode("utf-8")).decode("ascii"))
    for flag, value in (("--plugin-id", plugin_id), ("--operation-id", operation_id),
                        ("--expected-revision", expected_revision)):
        if value is not None:
            arguments.append(f"{flag}={value}")
    try:
        result = runner.run(tuple(arguments), check=False)
        return _bound_runtime_document(result, action, operation_id)
    except DeploymentControlError as error:
        code = error.diagnostics[0].code
    except (OSError, ValueError):
        code = ("plugin_control_outcome_unknown" if action in PLUGIN_CONTROL_MUTATING_ACTIONS
                else "plugin_control_unavailable")
    return plugin_management_failure(action, operation_id, code)


def local_plugins(runtime_root: Path, action: PluginControlAction, *, plugin_id: str | None = None,
                  operation_id: str | None = None, configuration_json: str | None = None) -> dict[str, object]:
    """本机工作台读取已绑定控制元数据，只写该实例记录的受管配置。"""
    from agent_contracts.plugins.management import PluginControlError
    from scripts.operations.runtime.plugin_management import bound_plugin_client

    try:
        return manage_bound_plugins(lambda: bound_plugin_client(runtime_root), action, plugin_id=plugin_id,
                                    operation_id=operation_id, configuration_json=configuration_json)
    except (OSError, ValueError, PluginControlError) as exc:
        code = exc.code if isinstance(exc, PluginControlError) else "plugin_control_unavailable"
        return plugin_management_failure(action, operation_id, code)


def manage_bound_plugins(
    bind: Callable[[], PluginManagementClient], action: PluginControlAction, *,
    plugin_id: str | None, operation_id: str | None, configuration_json: str | None,
) -> dict[str, object]:
    """先校验候选配置，再用同一实例客户端完成操作及其修订查询。"""
    from scripts.operations.runtime.plugin_management import configuration_candidate, query_plugin_client

    try:
        candidate = configuration_candidate(action, configuration_json)
    except ValueError:
        return invalid_plugin_configuration(action, operation_id)
    client = bind()

    def request(operation: PluginControlAction, plugin: str | None, identity: str | None,
                revision: str | None) -> dict[str, object]:
        """只有处理候选配置的请求携带正文。"""
        return asyncio.run(query_plugin_client(client, operation, plugin_id=plugin, operation_id=identity,
            expected_revision=revision,
            configuration=candidate if operation in {"configure", "validate-draft", "probe"} else None))

    return perform_plugin_action(request, action, plugin_id=plugin_id, operation_id=operation_id)


def perform_plugin_action(
    request: PluginRequest, action: PluginControlAction, *,
    plugin_id: str | None = None, operation_id: str | None = None,
) -> dict[str, object]:
    """配置保存按当前修订核对；资源操作按原 ID 查询，宿主不回写部署文件或自动重发。"""
    if operation_id is not None:
        try:
            parse_plugin_operation_id(operation_id)
        except ValueError:
            return plugin_management_failure(action, operation_id, "plugin_operation_identity_invalid")
    if action in {"list", "status", "validate", "operation", "configuration", "configure", "validate-draft"}:
        return request(action, plugin_id, operation_id, None)
    identity = "pluginop_" + uuid4().hex if operation_id is None else operation_id
    if plugin_id is None:
        return plugin_management_failure(action, identity, "plugin_identity_required")
    if action == "probe":
        return request(action, plugin_id, identity, None)
    if operation_id is not None:
        previous = request("operation", None, identity, None)
        if previous.get("error_code") != "plugin_operation_unknown":
            receipt = previous.get("result")
            if previous.get("error_code") is not None:
                return {**previous, "action": action, "operation_id": identity}
            if (not isinstance(receipt, dict)
                    or (receipt.get("plugin_id"), receipt.get("action")) != (plugin_id, action)):
                return plugin_management_failure(action, identity, "plugin_operation_conflict")
            return {**previous, "action": action, "operation_id": identity}
    listing = request("list", plugin_id, None, None)
    if listing.get("exit_code") != 0:
        return {**listing, "action": action, "operation_id": identity}
    rows = listing.get("result")
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        return plugin_management_failure(action, identity, "plugin_configuration_unavailable")
    revision = rows[0].get("desired_revision")
    if not isinstance(revision, str) or re.fullmatch(r"[0-9a-f]{64}", revision) is None:
        return plugin_management_failure(action, identity, "plugin_configuration_unavailable")
    return request(action, plugin_id, identity, revision)
