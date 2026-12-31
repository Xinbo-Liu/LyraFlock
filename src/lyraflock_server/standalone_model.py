"""原生工作台和单机容器共享的文本服务输入与单地址授权，编译期间不访问网络。"""

from __future__ import annotations

import argparse
import ipaddress
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from agent_contracts.runtime.model_configuration import OLLAMA_NATIVE_HTTP_PROVIDER_REF, VLLM_CHAT_HTTP_PROVIDER_REF


def service_options(parser: argparse.ArgumentParser, *, endpoint_help: str) -> None:
    """登记两种单机发行共用的选项。凭据来源以及是否允许回环地址由安装入口决定。"""
    parser.add_argument("--provider", choices=("vllm", "ollama"))
    parser.add_argument("--endpoint", help=endpoint_help)
    parser.add_argument("--address", help="授权的单个 IP，域名端点必填")
    parser.add_argument("--model", help="服务公布的模型标识")
    parser.add_argument("--context-length", type=int, help="仅 vLLM，填写服务实际窗口")
    parser.add_argument("--timeout-seconds", type=int, help="仅 Ollama，单次调用时限（1～600 秒）")
    parser.add_argument("--tools", action="store_true", help="服务支持原生工具调用及续接")
    parser.add_argument("--structured-output", action="store_true", help="服务支持 JSON Schema 响应")


def authorized_address(endpoint: str, address: str | None) -> str:
    """使用显式 IP 或端点中的 IP 字面量，不将域名解析结果自动视作授权。"""
    candidate = address or urlsplit(endpoint).hostname
    try:
        return str(ipaddress.ip_address(candidate or ""))
    except ValueError:
        raise ValueError("域名端点还需用 --address 授权单个 IP 地址") from None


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

    @classmethod
    def from_arguments(cls, args: argparse.Namespace, *, credential: bool) -> ChatService:
        """只取服务参数与凭据有无，不保留安装入口的文件名、口令或控制选项。"""
        return cls(
            provider=args.provider, endpoint=args.endpoint, model=args.model,
            address=authorized_address(args.endpoint, args.address), context_length=args.context_length,
            tools=args.tools, structured_output=args.structured_output, credential=credential,
            timeout_seconds=args.timeout_seconds,
        )

    @property
    def network(self) -> str:
        """每个授权只覆盖一个有效的 IPv4 或 IPv6 主机地址。"""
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
        """兼容原生工作台配置，只有显式 JSON null 表示未选择模型。"""
        return TypeAdapter(ChatService | None).validate_json((access / "model.json").read_bytes())
