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
from lyraflock_server.standalone_model import ChatService, authorized_address
from scripts.operations.workbench.instance import Instance, absolute, private_file

__all__ = ("ChatService", "options", "save_model", "selection")


def options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--provider", choices=("vllm", "ollama"))
    parser.add_argument("--endpoint", help="服务地址，本机可用 http://127.0.0.1:11434")
    parser.add_argument("--address", help="使用 DNS 名称时必须指定服务 IP")
    parser.add_argument("--model", help="服务公布的模型标识")
    parser.add_argument("--context-length", type=int, help="仅 vLLM，填写服务实际窗口")
    parser.add_argument("--timeout-seconds", type=int, help="仅 Ollama，按服务预算设置单次调用时限（1～600 秒）")
    parser.add_argument("--tools", action="store_true", help="服务支持原生工具调用及续接")
    parser.add_argument("--structured-output", action="store_true", help="服务支持 JSON Schema 响应")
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
    address = authorized_address(args.endpoint, args.address)
    secret = args.credential_file
    value = None
    if secret is not None:
        value = read_upstream_credential(str(absolute(secret)), field_name="credential_file")
        if value is None or secret.stat().st_uid:
            raise ValueError("凭据文件应由 root 持有且不能为空")
    model = ChatService(provider=args.provider, endpoint=args.endpoint, model=args.model, address=address,
                        context_length=args.context_length, tools=args.tools,
                        structured_output=args.structured_output, credential=value is not None,
                        timeout_seconds=args.timeout_seconds)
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
