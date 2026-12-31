"""单机工作台的 lyfk instance 操作。"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import shutil
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from pydantic import ValidationError

from agent_contracts.observability.failure_location import write_failure_location_v1
from lyraflock_server.standalone_model import ChatService
from scripts.operations.workbench.files import PACKAGE
from scripts.operations.workbench.initial_access import read_password
from scripts.operations.workbench.instance import DEFAULT_DATA, Instance, load_instance
from scripts.operations.workbench.models import options, save_model, selection
from scripts.operations.workbench.recovery import backup, restore
from scripts.operations.workbench.services import running, start, status, stop
from scripts.operations.workbench.setup import (
    fingerprint,
    initialize,
    preflight,
    require_empty,
    require_single_tree,
    verify_package,
)


def _print(value: dict[str, object]) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2), flush=True)


@contextmanager
def _lock(root: Path) -> Iterator[None]:
    descriptor = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError("该实例已有操作正在进行") from error
        yield
    finally:
        os.close(descriptor)


def _install(root: Path, args: argparse.Namespace) -> int:
    require_empty(root)
    instance = Instance.create(args.port, verify_package(), root)
    model, credential = selection(args)
    _print({"version": instance.version, "site": instance.public_origin, "data": str(root),
            "database": f"127.0.0.1:{instance.db_port}", "admin": args.admin,
            "model": model.model if model is not None else None, "knowledge": False})
    if args.command == "check":
        return 0
    password = read_password(args.password_file)
    created = not root.exists()
    root.mkdir(mode=0o700, exist_ok=True)
    with _lock(root):
        require_empty(root)
        # 只回收本次在空目录内创建且尚未对用户开放的数据。
        try:
            initialize(root, instance, args.admin, password, model, credential)
        except BaseException:
            if (not (root / "instance.json").exists()
                    and not any(running(instance, role) for role in ("initdb", "web", "postgres"))
                    and not (root / "postgres/data/postmaster.pid").exists()
                    and root.resolve() == root and not root.is_mount()):
                require_single_tree(root)
                for item in root.iterdir():
                    if item.is_dir() and not item.is_symlink():
                        shutil.rmtree(item)
                    else:
                        item.unlink()
                if created:
                    root.rmdir()
            raise
    _print({"site": instance.public_origin, "certificate_sha256": fingerprint(root), "administrator": args.admin})
    return 0


def execute(args: argparse.Namespace) -> int:
    root: Path = args.data
    preflight(root)
    if args.command in ("check", "init"):
        return _install(root, args)
    if args.command == "restore":
        _print(restore(root, args.archive, args.key_file, args.sha256))
        return 0
    with _lock(root):
        instance = load_instance(root)
        if args.command == "backup":
            _print(backup(root, instance, args.archive, args.key_file))
            return 0
        if args.command in ("model", "start", "restart"):
            if verify_package() != instance.commit:
                raise ValueError("实例要求同一构建，请核对安装包")
            if args.command == "model":
                model, credential = selection(args)
                if ChatService.read(root / "access") is not None:
                    raise ValueError("已有默认模型，请通过管理页查看登记")
                if running(instance, "postgres") or running(instance, "web"):
                    raise ValueError("请先停止实例再设置首个模型")
                save_model(root, instance, model, credential)
            if args.command == "restart":
                stop(instance)
            start(root, instance)
        elif args.command == "stop":
            stop(instance)
        result = status(root, instance, diagnose=args.command == "diagnose")
        result["certificate_sha256"] = fingerprint(root)
        _print(result)
        return 0 if "probe_error" not in result else 1


def main() -> int:
    parser = argparse.ArgumentParser(prog="./lyfk", description="LyraFlock Linux 单机工作台")
    parser.add_argument("scope", choices=("instance",))
    commands = parser.add_subparsers(dest="command", required=True)
    for name, usage in (("check", "核对安装材料与端口"), ("init", "全新安装并启动"),
                        ("model", "为未配置的实例接入首个模型并启动"),
                        ("start", "启动"), ("restart", "重启"), ("stop", "停止并保留数据"),
                        ("backup", "停止后加密备份"), ("restore", "恢复到空目录"),
                        ("status", "检查存活与就绪"), ("diagnose", "查看运行诊断")):
        command = commands.add_parser(name, help=usage)
        command.add_argument("--data", type=Path, default=DEFAULT_DATA, help="专属数据目录的绝对路径")
        if name in ("backup", "restore"):
            command.add_argument("--archive", type=Path, required=True)
            command.add_argument("--key-file", type=Path, required=True, help="备份时创建新密钥，恢复时只读")
            if name == "restore":
                command.add_argument("--sha256", help="可选，预期的加密备份摘要")
        if name in ("init", "check", "model"):
            options(command)
        if name in ("init", "check"):
            command.add_argument("--port", type=int, default=8443)
            command.add_argument("--admin", default="admin")
        if name == "init":
            command.add_argument("--password-file", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    if PACKAGE.stat().st_uid:
        parser.error("请使用管理员持有的安装包")
    try:
        return execute(args)
    except KeyboardInterrupt:
        print("操作已中止", file=sys.stderr)
        return 130
    except (ValidationError, OSError, RuntimeError, ValueError) as error:
        write_failure_location_v1(error)
        message = str(error) if type(error) in (RuntimeError, ValueError) else "操作未完成，请核对配置与服务状态"
        print(message, file=sys.stderr)
        return 1
    except Exception as error:
        write_failure_location_v1(error)
        print("工作台操作未完成，请核对本地诊断", file=sys.stderr)
        return 1
