"""受管 PostgreSQL 候选入口：所有资源来自一个已登记的显式私密配置。"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sys
from collections.abc import AsyncIterator, Sequence
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import replace
from pathlib import Path
from typing import NoReturn

from agent_contracts.deployment.storage.generation import StorageGenerationCommand
from agent_contracts.foundation.strict_json import loads_strict_json
from app.filesystem.private_files import read_private_bytes
from app.filesystem.runtime_volume_locks import OperationLockMode, hold_bound_operation_lock
from app.infrastructure.async_io import BoundedBlockingIoRunner
from app.infrastructure.plugins.configuration import PluginDeploymentStore
from app.infrastructure.postgres import PostgresDatabase, load_postgres_profile
from host_filesystem.path_safety import has_redirect_path_component
from scripts.operations.storage_generation.service import GovernancePaths, StorageGenerationService


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        self.exit(2, "参数不符合 PostgreSQL 候选管理合同；请使用 --help\n")


def build_parser() -> argparse.ArgumentParser:
    """构造显式绑定的 PostgreSQL 代次命令，不提供默认活动实例。"""
    parser = _Parser(prog="storage-generation", allow_abbrev=False)
    parser.add_argument("--binding", type=Path, required=True, help="资源清单已登记的私密候选配置绝对路径")
    sub = parser.add_subparsers(dest="command", required=True)
    for command in StorageGenerationCommand:
        entry = sub.add_parser(command.value, allow_abbrev=False)
        if command is not StorageGenerationCommand.STATUS:
            entry.add_argument("--expected-revision", required=True, type=int)
        if command is StorageGenerationCommand.ADOPT_RESTORE:
            entry.add_argument("--source-digest", required=True)
        if command is StorageGenerationCommand.PREPARE_EMPTY:
            entry.add_argument("--plugin-deployment-file", type=Path)
    return parser


def _path(value: object) -> Path:
    if not isinstance(value, str):
        raise ValueError("受管路径必须是文本")
    path = Path(value)
    if not path.is_absolute() or has_redirect_path_component(path):
        raise ValueError("受管路径必须绝对且无重定向")
    return path


def load_generation_binding(path: Path) -> dict[str, object]:
    """配置及注册文件均须私密；路径和摘要精确登记，缺失时没有活动实例回落。"""
    raw = read_private_bytes(_path(str(path)), purpose="PostgreSQL 候选配置")
    value = loads_strict_json(raw.decode("utf-8"))
    names = {"format", "instance_id", "resources_manifest", "profile_file", "control_root",
             "operation_lock", "operation_lock_gid", "governance", "deployment_kind", "upload_root", "roles"}
    if (not isinstance(value, dict) or set(value) != names or value["format"] != "lyraflockPostgresGeneration/v2"
            or value["deployment_kind"] not in {"production", "workbench"}
            or type(value["operation_lock_gid"]) is not int or value["operation_lock_gid"] < 1):
        raise ValueError("PostgreSQL 候选配置字段非法")
    for key in ("resources_manifest", "profile_file", "control_root", "operation_lock"):
        _path(value[key])
    roles = value["roles"]
    if not isinstance(roles, dict) or not roles or any(
        not isinstance(key, str) or not isinstance(role, str) for key, role in roles.items()
    ):
        raise ValueError("PostgreSQL 职责角色未登记")
    governance = value["governance"]
    if not isinstance(governance, dict) or set(governance) != {"deletion_ledger", "revocation_ledger", "key_file"}:
        raise ValueError("PostgreSQL 治理资源未完整登记")
    for member in governance.values():
        _path(member)
    _path(value["upload_root"])
    registry = loads_strict_json(read_private_bytes(
        _path(value["resources_manifest"]), purpose="PostgreSQL 候选资源清单",
    ).decode("utf-8"))
    expected = {"path": str(path), "sha256": hashlib.sha256(raw).hexdigest()}
    if (not isinstance(registry, dict) or registry.get("instance_id") != value["instance_id"]
            or registry.get("storage_generation_binding") != expected):
        raise ValueError("PostgreSQL 候选配置与资源清单不符")
    return value


@asynccontextmanager
async def generation_service(value: dict[str, object]) -> AsyncIterator[StorageGenerationService]:
    """首装与运维命令共享已登记的代次、角色及治理资源。调用方负责持锁与数据库生命周期。"""
    profile = load_postgres_profile(_path(value["profile_file"]))
    if profile.instance_id != value["instance_id"]:
        raise ValueError("PostgreSQL 候选 Secret 身份不符")
    database = PostgresDatabase(replace(profile, max_size=1))
    async with BoundedBlockingIoRunner(max_workers=1) as runner:
        paths = value["governance"]
        if not isinstance(paths, dict):
            raise ValueError("治理资源非法")
        kind = value["deployment_kind"]
        if kind not in {"production", "workbench"}:
            raise ValueError("部署类型非法")
        service = StorageGenerationService(
            database=database, control_root=_path(value["control_root"]),
            governance=GovernancePaths(**{key: _path(member) for key, member in paths.items()}),
            deployment_kind="workbench" if kind == "workbench" else "production", runner=runner,
            upload_root=_path(value["upload_root"]),
            roles=value["roles"] if isinstance(value["roles"], dict) else None,
        )
        yield service


async def _run(args: argparse.Namespace, value: dict[str, object]) -> dict[str, object]:
    async with generation_service(value) as service:
        database = service.database
        command = StorageGenerationCommand(args.command)
        if command is StorageGenerationCommand.STATUS:
            result = await service.read_state()
        elif command is StorageGenerationCommand.PREPARE_EMPTY:
            async with AsyncExitStack() as resources:
                # 安装完成后才由 service 启动池；当前操作从调用前就持有退出责任。
                resources.push_async_exit(database)
                deployments = (
                    ()
                    if args.plugin_deployment_file is None
                    else PluginDeploymentStore(args.plugin_deployment_file).load()
                )
                from app.infrastructure.model_registration import registration_for_installation

                registrations = registration_for_installation(os.environ)
                result = await service.prepare_empty_generation(
                    expected_revision=args.expected_revision,
                    plugin_deployments=deployments,
                    registered_models=registrations,
                )
        else:
            async with database:
                if command is StorageGenerationCommand.ADOPT_RESTORE:
                    result = await service.adopt_restored(
                        expected_revision=args.expected_revision,
                        source_digest=args.source_digest,
                    )
                elif command is StorageGenerationCommand.PROMOTE:
                    result = await service.promote_prepared(expected_revision=args.expected_revision)
                else:
                    result = await service.discard_prepared(expected_revision=args.expected_revision)
        return result.model_dump(mode="json")


def main(argv: Sequence[str] | None = None) -> int:
    """在实例操作锁内执行代次命令；操作失败与已形成回执的输出失败分别分类。"""
    args = build_parser().parse_args(argv)
    try:
        value = load_generation_binding(args.binding)
        command = StorageGenerationCommand(args.command)
        with hold_bound_operation_lock(
            _path(value["operation_lock"]),
            mode=OperationLockMode.SHARED_RUNTIME if command.instance_lock_mode == "shared"
            else OperationLockMode.EXCLUSIVE_MAINTENANCE,
            owner_uid=0, owner_gid=int(str(value["operation_lock_gid"])), expected_effective_uid=0,
        ):
            result = asyncio.run(_run(args, value))
    except (OSError, ValueError, RuntimeError):
        print('{"result":"failed_closed","error_code":"POSTGRES_GENERATION_OPERATION_FAILED"}', file=sys.stderr)
        return 2
    try:
        print(json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":")), flush=True)
    except Exception:
        # 输出失败不改变已持久化的状态；关闭失败流，避免退出时再次刷新覆盖分类退出码。
        with suppress(OSError):
            sys.stdout.close()
        print('{"result":"result_unavailable","error_code":"POSTGRES_GENERATION_RESULT_EMISSION_FAILED"}',
              file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
