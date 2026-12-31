"""单机容器的首次模型授权。只连接同实例数据库，外部验证由低权限 Web 在启动时执行。"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import os
import secrets
import sys
import warnings
from pathlib import Path
from typing import Never

from pydantic import SecretStr

from agent_contracts.observability.failure_location import write_failure_location_v1
from agent_contracts.runtime.credentials import UPSTREAM_CREDENTIAL_MAX_BYTES
from agent_contracts.runtime.model_configuration import TextCheckResult
from app.composition.workbench.oci_configuration import OciWorkbenchConfiguration
from app.filesystem.runtime_volume_locks import OperationLockMode, hold_bound_operation_lock
from app.infrastructure.model_configuration import read_active_model
from app.infrastructure.postgres import PostgresDatabase
from host_filesystem.durability import fsync_directory
from host_filesystem.file_identity import read_exact_regular_file_v1
from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1
from lyraflock_server.oci.standalone_model import ModelCandidate, read_model
from lyraflock_server.runtime_storage import require_database_binding
from lyraflock_server.standalone_config import validate_installation
from lyraflock_server.standalone_model import ChatService, authorized_address
from scripts.operations.workbench_compose.cluster import CONTROL, SECRETS, WEB_UID, cluster, publish, read_secret

_LOCK = Path("/run/lyfk-locks/application.lock")
_TARGET = SECRETS / "model.json"


class _InputError(ValueError):
    """仅允许固定的操作提示出现在终端。"""


class _Parser(argparse.ArgumentParser):
    """参数错误不得原样打印误传的凭据或 URL。"""

    def error(self, message: str) -> Never:
        """舍弃 argparse 带入的原始输入。"""
        raise _InputError("参数无效。执行 setup model --help 查看用法，凭据只能隐藏输入或通过标准输入传入。")


def _arguments(argv: list[str]) -> argparse.Namespace:
    """无服务参数时启用交互。自动化接入须显式授权服务，禁止接受命令行凭据。"""
    parser = _Parser(prog="setup model", allow_abbrev=False, description="停 Web 后接入首个 HTTPS 文本服务。")
    parser.add_argument("--replace-pending", action="store_true", help="仅修正尚未登记的候选")
    parser.add_argument("--provider", choices=("vllm", "ollama"))
    parser.add_argument("--endpoint", help="HTTPS 地址，不含认证信息、查询参数或片段")
    parser.add_argument("--address", help="授权的单个 IP，域名端点必填")
    parser.add_argument("--model", help="服务公布的模型标识")
    parser.add_argument("--context-length", type=int, help="仅 vLLM，服务实际窗口")
    parser.add_argument("--timeout-seconds", type=int, help="仅 Ollama，单次请求时限（1～600 秒）")
    parser.add_argument("--tools", action="store_true", help="声明服务支持原生工具调用和续接")
    parser.add_argument("--structured-output", action="store_true", help="声明服务支持 JSON Schema")
    parser.add_argument("--credential-stdin", action="store_true", help="仅 vLLM，从非终端输入读取单行凭据")
    args = parser.parse_args(argv)
    args.interactive = argv in ([], ["--replace-pending"])
    return args


def _candidate(args: argparse.Namespace, config: OciWorkbenchConfiguration) -> ModelCandidate:
    """在排他锁内采集授权。先完成正式登记编译，再允许任何文件写入。"""
    credential: SecretStr | None = None
    if args.interactive:
        if not sys.stdin.isatty():
            raise _InputError("交互输入需要终端。自动化请显式提供 --provider、--endpoint 和 --model。")
        args.provider = input("文本服务（ollama 或 vllm） ").strip().lower()
        args.endpoint = input("HTTPS 地址（不含密钥） ").strip()
        args.address = input("允许连接的单个 IP（地址已为 IP 可留空） ").strip()
        args.model = input("模型名 ").strip()
        if args.provider == "vllm":
            args.context_length = int(input("实际上下文窗口（token） "))
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                raw = getpass.getpass("服务凭据（无需认证请留空） ")
            credential = SecretStr(raw) if raw else None
    elif args.credential_stdin:
        if sys.stdin.isatty() or args.provider != "vllm":
            raise _InputError("--credential-stdin 仅供 vLLM 从非终端标准输入读取。")
        data = sys.stdin.buffer.read(UPSTREAM_CREDENTIAL_MAX_BYTES + 3)
        credential = SecretStr(data.removesuffix(b"\n").removesuffix(b"\r").decode())
    if not args.provider or not args.endpoint or not args.model:
        raise _InputError("须同时提供服务类型、HTTPS 地址和模型名。")
    service = ChatService(
        provider=args.provider, endpoint=args.endpoint, model=args.model,
        address=authorized_address(args.endpoint, args.address), context_length=args.context_length,
        timeout_seconds=args.timeout_seconds, tools=args.tools, structured_output=args.structured_output,
        credential=credential is not None,
    )
    candidate = ModelCandidate(
        instance_id=config.storage_instance_id, database_id=config.database_id,
        storage_generation=config.storage_generation, nonce=secrets.token_hex(16),
        service=service, credential=credential,
    )
    candidate.compile(config)
    return candidate


async def inspect_usage(config: OciWorkbenchConfiguration) -> tuple[bool, bool]:
    """调用方持有应用锁。核对安装身份和逻辑库，返回已登记模型、存在在途任务两个标志。"""
    if (_LOCK.parent / "maintenance.pending").exists():
        raise ValueError("standalone_maintenance_pending")
    root = SECRETS.parent
    raw = read_trusted_root_regular_v1(root / "installed.json", mode=0o444, maximum_bytes=4096)
    installed = validate_installation(
        config, receipt=raw,
        certificate=read_trusted_root_regular_v1(root / "site.crt", mode=0o444, maximum_bytes=16384),
        commit=os.environ["LYRAFLOCK_AI_BUILD_COMMIT"], port=int(os.environ["LYFK_PORT"]),
    )
    marker = read_exact_regular_file_v1(
        config.data_root / ".lyfk-instance", owner_uid=0, owner_gid=0, mode=0o444, maximum_bytes=64,
    )
    if read_secret(CONTROL / "installed.json") != raw or marker != installed.instance_id.encode():
        raise ValueError("standalone_model_installation_mismatch")
    intent, plan = await cluster(config, initializing=False)
    if installed.system_identifier != intent.system_id:
        raise ValueError("standalone_model_cluster_mismatch")
    async with PostgresDatabase(plan.profiles["app_core"]) as db:
        require_database_binding(db, config, "app_core", read_only=False)
        async with db.transaction(read_only=True) as tx:
            registered = await read_active_model(tx) is not None
            pending = await tx.fetch_one(
                "SELECT 1 AS found FROM app_core.agent_tasks "
                "WHERE state IN ('queued','running','waiting_input') LIMIT 1"
            )
    return registered, pending is not None


def status() -> str:
    """离线展示本次配置的最近验证结果。即使已生效也不推断当前服务在线。"""
    try:
        config = OciWorkbenchConfiguration.load()
        current, receipt = read_model(config, _TARGET)
        if current is None:
            return "unconfigured"
        current.compile(config)
        if receipt is None:
            return "pending"
        if receipt.probe is not TextCheckResult.VERIFIED:
            return f"failed ({receipt.probe.value})"
        return "active" if receipt.active else "pending"
    except (ValueError, OSError):
        return "invalid"


def _stage(args: argparse.Namespace) -> None:
    """先核对数据库选择及回执，避免用同名新地址替换曾被任务引用的服务。"""
    config = OciWorkbenchConfiguration.load()
    registered, busy = asyncio.run(inspect_usage(config))
    previous, receipt = read_model(config, _TARGET)
    if registered or (receipt is not None and receipt.active):
        raise _InputError("已有生效模型，禁止覆盖端点、凭据或历史任务绑定。")
    if busy:
        raise _InputError("有排队、运行或等待补答的任务。请先启动 Web 并处理完任务。")
    if args.replace_pending != (previous is not None):
        raise _InputError("已有候选时请加 --replace-pending 修正。首次接入请移除此参数。")
    try:
        candidate = _candidate(args, config)
    except _InputError:
        raise
    except (ValueError, EOFError, getpass.GetPassWarning):
        raise _InputError("请核对 HTTPS 地址、单个授权 IP、模型名、窗口和凭据。工具与结构化输出默认关闭。") from None
    data = candidate.private_bytes()
    if len(data) > 65536:
        raise _InputError("模型配置过大，请检查服务地址和凭据。")
    if previous is None:
        publish(_TARGET, data, owner=WEB_UID)
    else:
        staging = _TARGET.with_name(f".model.{candidate.nonce}.partial")
        publish(staging, data, owner=WEB_UID)
        try:
            os.replace(staging, _TARGET)
            fsync_directory(_TARGET.parent)
        finally:
            staging.unlink(missing_ok=True)


def main(argv: list[str]) -> int:
    """仅接收 model 之后的参数。持有维护锁直至候选原子发布，不向安装进程授予外部网络探测。"""
    try:
        args = _arguments(argv)
        with hold_bound_operation_lock(_LOCK, mode=OperationLockMode.EXCLUSIVE_MAINTENANCE, expected_effective_uid=0):
            _stage(args)
    except SystemExit as exc:
        return 0 if exc.code == 0 else 2
    except _InputError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except Exception as exc:
        write_failure_location_v1(exc)
        print("未能确认模型配置。请停止 Web，核对安装、数据库与卷组，再执行 setup status。", file=sys.stderr)
        return 1
    print("已暂存模型。请执行 docker compose up -d --wait 启动验证，再用 "
          "docker compose run --rm --no-deps setup status 查看结果。")
    return 0
