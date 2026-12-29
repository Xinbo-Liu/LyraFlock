"""把操作者显式选择的服务编译为现有模型登记。仅授权该端点的单个地址。"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from agent_contracts.runtime.credentials import SensitiveCredential
from agent_contracts.runtime.model_configuration import OLLAMA_NATIVE_HTTP_PROVIDER_REF, VLLM_CHAT_HTTP_PROVIDER_REF
from app.infrastructure.model_deployment import read_upstream_credential
from app.infrastructure.model_registration import profile_for_probe, registration_for_installation
from app.settings.deployment import config_environment_name
from scripts.operations.workbench.instance import Instance, absolute, private_file


class ChatService(BaseModel):
    """保存唯一的服务授权，内部环境和网络许可每次从相同的绑定生成。"""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    provider: Literal["vllm", "ollama"]
    endpoint: str
    model: str = Field(min_length=1, max_length=256)
    address: str
    context_length: int | None
    tools: bool
    structured_output: bool
    credential: bool
    timeout_seconds: int | None = Field(default=None, ge=1, le=600)

    @property
    def network(self) -> str:
        ip = ipaddress.ip_address(self.address)
        if ip.is_multicast or ip.is_unspecified or ip.is_link_local or "%" in self.address:
            raise ValueError("请选择明确的服务地址")
        return f"{ip}/{ip.max_prefixlen}"

    def settings(self, credential: Path | None) -> dict[str, str]:
        """单机只为回环服务允许明文。外部主机需 HTTPS 和明确的单地址许可。"""
        parts = urlsplit(self.endpoint)
        vllm = self.provider == "vllm"
        suffix = "/v1/chat/completions" if vllm else "/api/chat"
        if (not parts.hostname or parts.username is not None or parts.query or parts.fragment
                or parts.path not in ("", "/", suffix) or parts.scheme not in ("http", "https")
                or any(c in self.endpoint + self.model for c in (";", "=", "\r", "\n", "\0", "\\", "#", "?"))
                or any(c.isspace() for c in self.endpoint)):
            raise ValueError("请指定无凭据、无查询参数的服务地址和有效的模型标识")
        ip = ipaddress.ip_address(self.address)
        if parts.scheme == "http" and (not ip.is_loopback or parts.hostname != str(ip)):
            raise ValueError("非回环服务必须使用 HTTPS")
        try:
            supplied = ipaddress.ip_address(parts.hostname)
        except ValueError:
            pass
        else:
            if supplied != ip:
                raise ValueError("服务地址与授权的 IP 不符")
        options = {
            "endpoint_url": parts._replace(path=suffix).geturl(),
            "model_id": self.model, "allowed_hosts": parts.netloc, "allowed_ip_cidrs": self.network,
            "tools": str(self.tools).lower(), "structured_output": str(self.structured_output).lower(),
        }
        if vllm:
            if self.context_length is None:
                raise ValueError("请使用 --context-length 指定 vLLM 服务实际窗口")
            options["context_length"] = str(self.context_length)
        elif self.context_length is not None:
            raise ValueError("Ollama 的上下文窗口由服务端设置")
        fields = {
            "model_gateway_provider_ref": VLLM_CHAT_HTTP_PROVIDER_REF if vllm else OLLAMA_NATIVE_HTTP_PROVIDER_REF,
            "model_gateway_provider_options": ";".join(f"{key}={value}" for key, value in options.items()),
        }
        if self.timeout_seconds is not None:
            if vllm:
                raise ValueError("vLLM 的调用时限由工作台模型档位管理")
            fields["model_gateway_timeout_seconds"] = str(self.timeout_seconds)
        if self.credential:
            if credential is None:
                raise ValueError("缺少模型凭据")
            fields["model_gateway_credential_file"] = str(credential)
        return fields

    @staticmethod
    def read(access: Path) -> ChatService | None:
        return TypeAdapter(ChatService | None).validate_json((access / "model.json").read_bytes())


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
    address = args.address or urlsplit(args.endpoint).hostname
    try:
        address = str(ipaddress.ip_address(address or ""))
    except ValueError:
        raise ValueError("域名端点还需用 --address 授权单个 IP 地址") from None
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
