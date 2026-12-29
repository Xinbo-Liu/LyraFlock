"""选中实例内部的插件控制客户端；通过私有端点读取策略、提交配置修订及查询生命周期回执。"""

from __future__ import annotations

import argparse
import asyncio
import base64
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from agent_contracts.plugins.management import (
    PLUGIN_CONTROL_ACTIONS,
    PluginControlError,
    PluginControlRequestAction,
    encode_plugin_management_document,
    invalid_plugin_configuration,
    parse_plugin_control_request_action,
    plugin_management_failure,
    plugin_management_result,
)
from agent_contracts.plugins.paths import plugin_control_root, plugin_instance_id
from app.composition.paths import freeze_runtime_local_paths
from app.infrastructure.plugins.control import PluginControlClient
from app.schemas.plugin_configuration import PluginConfigurationUpdate, PluginProbeDraft
from app.settings.config import load_runtime_settings

if TYPE_CHECKING:
    from app.settings.models import Settings


class PluginManagementClient(Protocol):
    """宿主向已绑定实例提交管理请求时使用的接口。"""

    async def request(
        self, action: PluginControlRequestAction, *, plugin_id: str | None, operation_id: str | None,
        expected_revision: str | None, configuration: PluginConfigurationUpdate | PluginProbeDraft | None,
    ) -> object:
        """返回该实例对指定操作、修订和配置的结果。"""
        ...


def configuration_candidate(
    action: PluginControlRequestAction, payload: str | bytes | None,
) -> PluginConfigurationUpdate | PluginProbeDraft | None:
    """探测接受连接草稿；保存与校验按策略类型接受完整策略或 OCR 字段补丁。"""
    if payload is None:
        return None
    model = PluginProbeDraft if action == "probe" else PluginConfigurationUpdate
    return model.model_validate_json(payload)


def bound_plugin_client(runtime_root: Path, *, settings: Settings | None = None) -> PluginControlClient:
    """复用查询快照或正式加载入口；实例身份不从 socket 自报数据推断。"""
    settings = freeze_runtime_local_paths(
        settings if settings is not None else load_runtime_settings(application_root=runtime_root),
        application_root=runtime_root,
    )
    if not settings.plugin_configuration_file:
        raise PluginControlError("plugin_configuration_missing")
    root = plugin_control_root(runtime_root)
    identity = plugin_instance_id(root, settings.storage_generation, Path(settings.plugin_configuration_file))
    return PluginControlClient(root, identity, Path(settings.plugin_configuration_file))


async def query_plugins(
    action: PluginControlRequestAction,
    runtime_root: Path,
    *,
    plugin_id: str | None = None,
    operation_id: str | None = None,
    expected_revision: str | None = None,
    configuration: PluginConfigurationUpdate | PluginProbeDraft | None = None,
) -> dict[str, object]:
    """向已绑定实例的私有端点提交受限管理动作；宿主不直接读取秘密或改写部署文件。"""
    try:
        client = bound_plugin_client(runtime_root)
    except (OSError, ValueError, PluginControlError) as exc:
        code = exc.code if isinstance(exc, PluginControlError) else "plugin_control_unavailable"
        return plugin_management_failure(action, operation_id, code)
    return await query_plugin_client(client, action, plugin_id=plugin_id, operation_id=operation_id,
                                     expected_revision=expected_revision, configuration=configuration)


async def query_plugin_client(
    client: PluginManagementClient, action: PluginControlRequestAction, *, plugin_id: str | None = None,
    operation_id: str | None = None, expected_revision: str | None = None,
    configuration: PluginConfigurationUpdate | PluginProbeDraft | None = None,
) -> dict[str, object]:
    """容器和已绑定的宿主共用回执格式，实例身份以安装记录为准。"""
    try:
        result = await client.request(action, plugin_id=plugin_id, operation_id=operation_id,
                                      expected_revision=expected_revision, configuration=configuration)
        return plugin_management_result(action, result, operation_id=operation_id)
    except (OSError, ValueError, PluginControlError) as exc:
        code = exc.code if isinstance(exc, PluginControlError) else "plugin_control_unavailable"
        return plugin_management_failure(action, operation_id, code)


def main() -> int:
    """内部参数没有配置文件路径或凭据；人工命令及帮助由部署 catalog 统一公开。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=PLUGIN_CONTROL_ACTIONS)
    parser.add_argument("--runtime-root", type=Path, required=True)
    parser.add_argument("--plugin-id")
    parser.add_argument("--operation-id")
    parser.add_argument("--expected-revision")
    parser.add_argument("--configuration")
    args = parser.parse_args()
    action = parse_plugin_control_request_action(args.action)
    try:
        candidate = configuration_candidate(
            action, None if args.configuration is None else base64.b64decode(args.configuration, validate=True),
        )
    except ValueError:
        document = invalid_plugin_configuration(action, args.operation_id)
    else:
        document = asyncio.run(query_plugins(action, args.runtime_root, plugin_id=args.plugin_id,
            operation_id=args.operation_id, expected_revision=args.expected_revision, configuration=candidate))
    try:
        output = encode_plugin_management_document(document)
    except PluginControlError as error:
        document = plugin_management_failure(action, args.operation_id, error.code)
        output = encode_plugin_management_document(document)
    sys.stdout.write(output.decode("utf-8"))
    exit_code = document["exit_code"]
    return exit_code if type(exit_code) is int else 2


if __name__ == "__main__":
    raise SystemExit(main())
