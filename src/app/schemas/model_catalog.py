"""从审核后的服务、用途和物理容量生成工作台与运维命令共用的只读目录。"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from agent_contracts.deployment.instance_spec import EMBEDDING_BINDING_REF, ConfigurationObject
from agent_contracts.plugins.ocr_capabilities import (
    RecognitionCapabilities,
    recognition_declaration,
    resolve_recognition,
)
from agent_contracts.runtime.model_configuration import MAX_MODEL_RESOURCE_SLOTS


class _CatalogValue(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ModelProtocolCheck(_CatalogValue):
    """时间仅来自针对该绑定执行的协议检查。"""

    checked_at: datetime
    result: Literal["verified", "unauthorized", "failed"]


class ModelUse(_CatalogValue):
    binding_ref: str
    purpose: Literal["chat", "ocr", "knowledge_embedding"]
    adapter: str
    model_id: str
    policy_ref: str | None = None
    recognition_capabilities: RecognitionCapabilities | None = None
    credential_reference_assigned: bool
    policy_enabled: bool | None = None
    policy_revision: int | None = Field(default=None, ge=1)
    latest_check: ModelProtocolCheck | None = None


class DeploymentModelService(_CatalogValue):
    service_ref: str
    node: str
    owner: Literal["managed", "external"]
    role: str
    capacity_ref: str
    admission: Literal["runtime", "upstream"]
    slots: int | None = Field(ge=1, le=MAX_MODEL_RESOURCE_SLOTS)
    bindings: tuple[ModelUse, ...]


class DeploymentModelCatalog(_CatalogValue):
    configuration_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    services: tuple[DeploymentModelService, ...]


def compile_model_catalog(
    models: ConfigurationObject, configuration_digest: str, chat_refs: tuple[str, ...]
) -> DeploymentModelCatalog:
    """显式挑选可展示的字段。对话引用来自正在使用的提供方编译器，OCR 引用沿用部署身份。"""
    uses: dict[str, list[ModelUse]] = {ref: [] for ref in models["services"]}
    chat_items = [b for b in models["bindings"] if b["purpose"] == "chat"]
    chat = dict(zip((b["binding_ref"] for b in chat_items), chat_refs, strict=True))
    for binding in models["bindings"]:
        ref = binding["service_ref"]
        uses[ref].append(ModelUse(binding_ref=binding["binding_ref"], purpose=binding["purpose"],
            adapter=binding["adapter"], model_id=models["services"][ref]["models"][binding["model"]],
            recognition_capabilities=(
                resolve_recognition(
                    binding["adapter"], recognition_declaration(binding["parameters"].get("capabilities"))
                )
                if binding["purpose"] == "ocr" else None
            ),
            policy_ref=(chat[binding["binding_ref"]] if binding["purpose"] == "chat"
                        else binding["parameters"]["model_ref"]),
            credential_reference_assigned=binding["credential_slot"] is not None))
    if (embedding := models["knowledge_embedding"]) is not None:
        uses[embedding["service_ref"]].append(
            ModelUse(
                binding_ref=EMBEDDING_BINDING_REF,
                purpose="knowledge_embedding",
                adapter=embedding["runtime_component"],
                model_id=embedding["model_component"],
                credential_reference_assigned=False,
            )
        )
    services = []
    for ref, svc in sorted(models["services"].items()):
        cap = models["capacities"][svc["capacity_ref"]]
        services.append(DeploymentModelService(service_ref=ref, node=svc["owner"]["node"], owner=svc["owner"]["kind"],
            role=svc["role"], capacity_ref=svc["capacity_ref"], admission=cap["admission"], slots=cap["slots"],
            bindings=tuple(uses[ref])))
    return DeploymentModelCatalog(configuration_digest=configuration_digest, services=tuple(services))
