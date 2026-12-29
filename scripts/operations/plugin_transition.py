"""插件维护入口：使用登记的 migrator 和实例运维锁登记 MCP 部署与停用策略。"""

from __future__ import annotations

import argparse
import asyncio
import sys
from dataclasses import asdict, replace
from pathlib import Path
from typing import NoReturn

from agent_contracts.deployment.runtime_layout import STORAGE_GENERATION_CONTROL_PATH
from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.plugins.management import (
    PLUGIN_MANAGEMENT_SCHEMA,
    PLUGIN_TRANSITION_ACTIONS,
    PLUGIN_TRANSITION_COMMANDS,
)
from agent_contracts.plugins.paths import plugin_control_root
from app.application.plugins.configuration import PluginConfigurationService
from app.filesystem.runtime_volume_locks import OperationLockMode, hold_bound_operation_lock
from app.infrastructure.plugins.configuration import PluginOperationStore
from app.infrastructure.plugins.policies import PostgresPluginPolicyStore
from app.infrastructure.postgres import PostgresDatabase, load_postgres_profile


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        self.exit(2, "参数不符合插件维护合同；请使用 --help\n")


def build_parser() -> argparse.ArgumentParser:
    """显式绑定实例和部署文件；预览返回执行所需摘要，不持有维护排他锁。"""
    parser = _Parser(prog="plugin-transition", allow_abbrev=False)
    parser.add_argument("--binding", type=Path, required=True)
    parser.add_argument("--runtime-root", type=Path, required=True)
    parser.add_argument("--deployment-file", type=Path, required=True)
    parser.add_argument("action", choices=PLUGIN_TRANSITION_COMMANDS)
    parser.add_argument("--operation-id", required=True)
    parser.add_argument("--plugin-id")
    parser.add_argument("--expected-revision", type=int)
    parser.add_argument("--expected-deployment-sha256")
    parser.add_argument("--target-deployment-file", type=Path)
    parser.add_argument("--preview", action="store_true")
    return parser


async def _run(args: argparse.Namespace, binding: dict[str, object]) -> dict[str, object]:
    from app.infrastructure.plugins.transitions import PluginTransitionService
    from scripts.operations.storage_generation.cli import _path

    runtime_root = _path(str(args.runtime_root))
    # 原生工作台的控制文件属于配置根，上传卷才绑定运行数据根；正式实例二者同根。
    runtime_matches = (_path(binding["upload_root"]) == runtime_root / "uploads"
                       if binding["deployment_kind"] == "workbench" else
                       _path(binding["control_root"]) == runtime_root / STORAGE_GENERATION_CONTROL_PATH)
    if not runtime_matches:
        raise ValueError("plugin_transition_instance_root_mismatch")
    profile = load_postgres_profile(_path(binding["profile_file"]))
    if profile.instance_id != binding["instance_id"] or profile.purpose != "migration":
        raise ValueError("plugin_transition_database_identity_mismatch")
    database = PostgresDatabase(replace(profile, domain="app_core", max_size=1))
    service = PluginTransitionService(
        deployment_file=_path(str(args.deployment_file)),
        operations=PluginOperationStore(plugin_control_root(runtime_root) / "plugin-operations"),
        policies=PluginConfigurationService(PostgresPluginPolicyStore(database)),
        instance_id=profile.instance_id, storage_generation=profile.storage_generation,
    )
    async with database:
        if args.action == "resume":
            if any(value is not None for value in (args.plugin_id, args.expected_revision,
                    args.expected_deployment_sha256, args.target_deployment_file)):
                raise ValueError("plugin_transition_resume_arguments_invalid")
            operation = await service.resume(args.operation_id, preview=args.preview)
            result: dict[str, object] = asdict(operation)
        else:
            action = next(value for value in PLUGIN_TRANSITION_ACTIONS if value == args.action)
            if args.plugin_id is None or args.expected_revision is None or args.target_deployment_file is None or (
                    not args.preview and args.expected_deployment_sha256 is None):
                raise ValueError("plugin_transition_expected_identity_required")
            plan = await service.plan(
                action=action, plugin_id=args.plugin_id, operation_id=args.operation_id,
                expected_revision=args.expected_revision,
                expected_deployment_sha256=(service.deployment_digest()
                    if args.expected_deployment_sha256 is None else args.expected_deployment_sha256),
                deployment_file=args.target_deployment_file,
            )
            result = plan.preview() if args.preview else asdict(await service.execute(plan))
    return {"schema": PLUGIN_MANAGEMENT_SCHEMA, "action": args.action, "operation_id": args.operation_id,
            "exit_code": 0, "preview": args.preview, "result": result}


def main() -> int:
    """应用持续持有共享运行锁；实际切换必须取得同一已登记锁的维护排他租约。"""
    from scripts.operations.storage_generation.cli import _path, load_generation_binding

    args = build_parser().parse_args()
    try:
        binding = load_generation_binding(args.binding)
        with hold_bound_operation_lock(_path(binding["operation_lock"]),
                mode=OperationLockMode.SHARED_RUNTIME if args.preview else OperationLockMode.EXCLUSIVE_MAINTENANCE,
                owner_uid=0, owner_gid=int(str(binding["operation_lock_gid"])), expected_effective_uid=0):
            document = asyncio.run(_run(args, binding))
    except Exception:
        document = {"schema": PLUGIN_MANAGEMENT_SCHEMA, "action": args.action, "operation_id": args.operation_id,
                    "exit_code": 2, "preview": args.preview, "error_code": "plugin_transition_failed_closed"}
    try:
        print(dumps_canonical_json(document), flush=True)
    except OSError:
        print("插件预览结果无法输出" if args.preview and args.action in PLUGIN_TRANSITION_ACTIONS
              else "插件维护回执无法输出，请按原操作 ID 查询或显式恢复", file=sys.stderr)
        return 2
    return 0 if document["exit_code"] == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
