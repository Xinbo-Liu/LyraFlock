"""原生工作台的模型参数解析、凭据校验、登记预检和配置落盘。"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from agent_contracts.runtime.credentials import SensitiveCredential
from app.infrastructure.model_deployment import read_upstream_credential
from app.infrastructure.model_registration import profile_for_probe, registration_for_installation
from app.settings.deployment import config_environment_name
from lyraflock_server.standalone_model import ChatService, service_options
from scripts.operations.workbench.files import absolute, private_file
from scripts.operations.workbench.instance import Instance


def options(parser: argparse.ArgumentParser) -> None:
    """原生工作台另支持回环服务与受限的宿主凭据文件。"""
    service_options(parser, endpoint_help="服务地址，本机可用 http://127.0.0.1:11434")
    parser.add_argument("--credential-file", type=Path, help="授权凭据文件，仅限 root 读取")


def selection(args: argparse.Namespace) -> tuple[ChatService | None, SensitiveCredential | None]:
    """在写入前复用正式登记编译器和凭据校验。预检不访问外部服务。"""
    if not any(item is not None for item in (args.provider, args.endpoint, args.address, args.model,
                                             args.context_length, args.credential_file,
                                             args.timeout_seconds)) and not (
            args.tools or args.structured_output or args.command == "model"):
        return None, None
    if not args.provider or not args.endpoint or not args.model:
        raise ValueError("接入模型须同时提供 --provider、--endpoint 和 --model")
    secret = args.credential_file
    value = None
    if secret is not None:
        value = read_upstream_credential(str(absolute(secret)), field_name="credential_file")
        if value is None or secret.stat().st_uid:
            raise ValueError("凭据文件应由 root 持有且不能为空")
    model = ChatService.from_arguments(args, credential=value is not None)
    fields = model.settings(secret)
    env = {config_environment_name(name): setting for name, setting in fields.items()}
    try:
        registration, = registration_for_installation(env)
        profile_for_probe(env, registration[0])
    except ValueError:
        raise ValueError("模型登记不符合服务协议，请核对端点、模型标识、窗口和凭据") from None
    return model, value


def save_model(root: Path, instance: Instance, service: ChatService | None,
               secret: SensitiveCredential | None) -> None:
    """最后原子提交模型选择。首装后只允许补齐空缺，不覆盖原有凭据和策略。"""
    access = root / "access"
    target = access / "model.json"
    if target.exists() and ChatService.read(access) is not None:
        raise ValueError("当前实例已有模型，不能重复初始化")
    if secret is not None:
        private_file(access / "credential", secret.reveal().encode(), owner=instance.web_uid)
    raw = json.dumps(None if service is None else service.model_dump(), ensure_ascii=False).encode()
    pending = access / "model.new"
    private_file(pending, raw, owner=instance.web_uid)
    os.replace(pending, target)
