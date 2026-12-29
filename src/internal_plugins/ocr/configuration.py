"""OCR 部署绑定只描述服务、部署身份与资源上限；用户策略由实例保存。"""

from typing import Literal, Self
from urllib.parse import urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from agent_contracts.plugins.models import document_digest
from agent_contracts.plugins.ocr_capabilities import (
    RecognitionCapabilities,
    recognition_declaration,
    resolve_recognition,
    vision_transport,
)
from agent_contracts.runtime.model_configuration import model_resource_ref
from internal_plugins.ocr.models import OcrAdapter, OcrModelIdentity, OcrParameters, VisionOcrParameters
from safe_upstream import (
    AllowedUpstreamEndpoint,
    SafeUpstreamPolicy,
    normalize_allowed_upstream_url,
    parse_allowed_ip_cidrs,
    parse_allowed_upstream_hosts,
    url_uses_domain,
)

OCR_IMPLEMENTATION_REF = "ocr.image-http.v2"
STANDARD_VISION_PREPROCESSING_REVISION = "vision-chat-single-image-json-v1"


class OcrModelDeployment(BaseModel):
    """单模型只绑定受信端点，页面不能新增服务地址或替换部署身份。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    model_ref: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")
    title: str = Field(min_length=1, max_length=128)
    adapter: OcrAdapter
    capabilities: RecognitionCapabilities | None = None
    model_id: str = Field(min_length=1, max_length=256)
    model_revision: str = Field(min_length=1, max_length=256)
    runtime_revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    preprocessing_revision: str = Field(min_length=1, max_length=128)
    endpoint: str = Field(min_length=1)
    allowed_hosts: tuple[str, ...] = Field(min_length=1)
    allowed_ip_cidrs: tuple[str, ...] = ()
    credential_key: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{0,63}$")
    resource_identity: str | None = None
    context_length: int = Field(default=65536, ge=4096, le=262144, strict=True)
    max_request_bytes: int = Field(default=16 * 1024**2, ge=1024, le=16 * 1024**2, strict=True)

    @field_validator("capabilities", mode="before")
    @classmethod
    def declared_features(cls, value: object) -> RecognitionCapabilities | None:
        """校验原始能力声明，不能在转换时放宽权限。"""
        return recognition_declaration(value)

    @property
    def features(self) -> RecognitionCapabilities:
        """部署是模型能力的唯一来源。"""
        return resolve_recognition(self.adapter, self.capabilities)

    @property
    def uses_vision_transport(self) -> bool:
        """所有多模态对话模型与普通聊天共用资源准入。"""
        return vision_transport(self.adapter)

    @model_validator(mode="after")
    def compiled_binding(self) -> Self:
        """部署缺失物理资源身份或预处理器不匹配时，在打开网络前拒绝。"""
        hosts = parse_allowed_upstream_hosts(self.allowed_hosts, "allowed_hosts")
        object.__setattr__(self, "endpoint", normalize_allowed_upstream_url(self.endpoint, hosts, "endpoint"))
        resolve_recognition(self.adapter, self.capabilities)
        if self.uses_vision_transport:
            if self.resource_identity is None or self.preprocessing_revision != STANDARD_VISION_PREPROCESSING_REVISION:
                raise ValueError("ocr_vision_binding_invalid")
            model_resource_ref(self.endpoint, self.resource_identity)
        elif self.credential_key is None or self.resource_identity is not None:
            raise ValueError("ocr_native_binding_invalid")
        self.policy()
        return self

    def url(self, path: Literal["recognize", "info", "tokenize"]) -> str:
        """固定协议路径由适配器选择，不接受图片内容提供的 URL。"""
        parsed = urlsplit(self.endpoint)
        if not self.uses_vision_transport:
            suffix = "/v1/recognize" if path == "recognize" else "/v1/info"
            return self.endpoint.rstrip("/") + suffix
        return urlunsplit(
            (parsed.scheme, parsed.netloc, "/tokenize" if path == "tokenize" else "/v1/chat/completions", "", "")
        )

    def policy(self) -> SafeUpstreamPolicy:
        """复用受控传输的域名和网络范围约束，URL 归一化后才进入允许清单。"""
        hosts = parse_allowed_upstream_hosts(self.allowed_hosts, "allowed_hosts")
        networks = parse_allowed_ip_cidrs(self.allowed_ip_cidrs, "allowed_ip_cidrs")
        base = normalize_allowed_upstream_url(self.endpoint, hosts, "endpoint")
        parsed = urlsplit(base)
        if base != self.endpoint or parsed.query or parsed.fragment or url_uses_domain(base) and not networks:
            raise ValueError("ocr_endpoint_invalid")
        if self.uses_vision_transport and parsed.path != "/v1/chat/completions":
            raise ValueError("ocr_vision_endpoint_invalid")
        paths: tuple[Literal["recognize", "info", "tokenize"], ...] = (
            ("recognize", "info") if not self.uses_vision_transport else ("recognize", "tokenize")
        )
        urls = [self.url(path) for path in paths]
        for url in urls:
            normalize_allowed_upstream_url(url, hosts, "endpoint")
        return SafeUpstreamPolicy(
            endpoints=tuple(AllowedUpstreamEndpoint(host=host.host, port=host.port) for host in hosts),
            allowed_ip_networks=networks,
            allowed_paths=tuple(urlsplit(url).path for url in urls),
        )

    def identity(self) -> OcrModelIdentity:
        """只投影可公开身份；部署摘要包含网络绑定但不包含凭证正文。"""
        return OcrModelIdentity(
            **self.model_dump(
                include={
                    "model_ref",
                    "title",
                    "adapter",
                    "model_id",
                    "model_revision",
                    "runtime_revision",
                    "preprocessing_revision",
                }
            ),
            capabilities=self.features,
            deployment_revision=document_digest(self.model_dump(mode="json")),
        )

    def validate_parameters(self, parameters: OcrParameters) -> None:
        """管理员策略不能超过部署上下文容量或切换适配器类型。"""
        if parameters.adapter != self.adapter:
            raise ValueError("ocr_model_parameters_mismatch")
        if isinstance(parameters, VisionOcrParameters) and parameters.max_output_tokens >= self.context_length:
            raise ValueError("ocr_output_budget_invalid")


class OcrDeploymentConfiguration(BaseModel):
    """OCR 唯一部署声明，模型共用插件生命周期，各自持有绑定服务来源的连接池。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    models: tuple[OcrModelDeployment, ...] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def unique_models(self) -> Self:
        """拒绝重复模型引用，保证调用选择只对应一个部署模型。"""
        if len({model.model_ref for model in self.models}) != len(self.models):
            raise ValueError("ocr_model_identity_duplicate")
        return self
