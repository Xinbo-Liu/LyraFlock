"""评测复用产品的任务模型、展示时区和合成日历快照，保留实际配置与执行身份。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

from pydantic import TypeAdapter

from agent_contracts.deployment.runtime_layout import (
    MODEL_RESOURCE_LOCK_DIRECTORY_PATH,
    TASK_MODEL_CONFIGURATION_MAX_BYTES,
    TASK_MODEL_CONFIGURATION_PATH,
    TASK_MODEL_CREDENTIAL_PATH,
    TASK_MODEL_CREDENTIALS_MAX_BYTES,
)
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1, decode_canonical_json_object_v1
from agent_contracts.runtime.credentials import SensitiveCredential
from agent_contracts.runtime.model_configuration import TaskModelBinding
from agent_runtime.configuration import RuntimeConfiguration
from agent_runtime.ports import ModelPort
from app.application.conversation.commands import UuidReferenceFactory
from app.application.material_integration import MaterialIntegrationGate
from app.composition.model_admission import build_model_resource_admission
from app.composition.model_profiles import RuntimeModelCompiler
from app.filesystem.private_files import read_private_text
from app.observability.diagnostics import emit_diagnostic
from app.policies.material_readiness import load_default_material_readiness_registry
from knowledge_base.adapters.filesystem.backend_binding_files import read_backend_binding_file_v1
from knowledge_base.evaluation.records import EvaluationTaskModelIdentityV1
from knowledge_base.ports.evaluation import EvaluationExecutionIdentityPortV1
from model_gateway.providers.catalog import DEFAULT_MODEL_PROVIDER_REGISTRY
from model_gateway.providers.registry import PreparedModelProviderPlan, prepare_model_provider_plan
from model_gateway.runtime import MaterialBlockedModelGateway, build_model_gateway_runtime
from model_gateway.settings import build_model_provider_settings


@dataclass(frozen=True, slots=True)
class EvaluationTaskModelRuntimeV1:
    """同一个已启动网关和编译身份；配置身份不宣称远端权重摘要已经核验。"""

    gateway: ModelPort
    identity: EvaluationTaskModelIdentityV1
    display_timezone: str
    runtime_configuration: RuntimeConfiguration
    model_max_concurrency: int = 1
    model_timeout_seconds: float = 30.0
    model_binding: TaskModelBinding | None = None


@dataclass(frozen=True, slots=True)
class EvaluationTaskRuntimePlanV1:
    """由部署配置与受理快照共同解析的模型计划、时区、预算及共享资源绑定。"""

    model: PreparedModelProviderPlan
    display_timezone: str
    runtime_configuration: RuntimeConfiguration
    model_resource_lock_directory: str
    model_max_concurrency: int = 1


def load_evaluation_task_runtime_plan_v1(binding: TaskModelBinding) -> EvaluationTaskRuntimePlanV1:
    """读取安装文件中的部署绑定，按受理快照编译并核对模型配置，凭据由独立 Secret 提供。"""
    raw, _ = read_backend_binding_file_v1(Path(TASK_MODEL_CONFIGURATION_PATH), mode=0o444,
                                        maximum=TASK_MODEL_CONFIGURATION_MAX_BYTES)
    value = decode_canonical_json_object_v1(raw, field_name="evaluation_task_model")
    if set(value) != {"models", "application"} or not isinstance(value["models"], dict):
        raise ValueError("evaluation_task_model_configuration_invalid")
    model = value["models"].get(binding.model_ref)
    if not isinstance(model, dict) or set(model) != {"provider_ref", "provider_options", "resource_ref"}:
        raise ValueError("evaluation_task_model_configuration_changed")
    values = {"provider_ref": model["provider_ref"], "provider_options": model["provider_options"]}
    secret_json = read_private_text(Path(TASK_MODEL_CREDENTIAL_PATH), purpose="评测任务模型凭据",
                                    allow_empty=True, max_bytes=TASK_MODEL_CREDENTIALS_MAX_BYTES)
    secrets = (
        decode_canonical_json_object_v1(secret_json.encode(), field_name="model_credentials") if secret_json else {}
    )
    secret = secrets.get(binding.model_ref)
    if secret is not None and (not isinstance(secret, str) or not secret):
        raise ValueError("evaluation_task_model_credential_invalid")
    values = {**values, "timeout_seconds": binding.timeout_seconds, "temperature": binding.temperature}
    settings = build_model_provider_settings(**values, credential=SensitiveCredential(secret) if secret else None)
    plan = prepare_model_provider_plan(settings, registry=DEFAULT_MODEL_PROVIDER_REGISTRY)
    profile = plan.compiled_profile
    if profile is None:
        raise ValueError("evaluation_task_model_unconfigured")
    if (profile.resource_ref != model["resource_ref"]
            or RuntimeModelCompiler(profile).compile(binding.generation, binding.revision) != binding):
        raise ValueError("evaluation_task_model_configuration_changed")
    application = value["application"]
    if (not isinstance(application, dict) or set(application) != {
            "display_timezone", "agent_runtime",
            "model_resource_lock_directory", "model_gateway_max_concurrency"}):
        raise ValueError("evaluation_task_application_configuration_invalid")
    timezone = application["display_timezone"]
    if not isinstance(timezone, str):
        raise ValueError("evaluation_task_application_configuration_invalid")
    ZoneInfo(timezone)
    runtime_config = TypeAdapter(RuntimeConfiguration).validate_json(
        canonical_json_bytes_v1(application["agent_runtime"]), strict=True)
    lock_directory = application["model_resource_lock_directory"]
    if lock_directory != str(MODEL_RESOURCE_LOCK_DIRECTORY_PATH):
        raise ValueError("evaluation_task_model_capacity_binding_invalid")
    max_concurrency = application["model_gateway_max_concurrency"]
    if type(max_concurrency) is not int or not 1 <= max_concurrency <= 64:
        raise ValueError("evaluation_task_model_capacity_binding_invalid")
    return EvaluationTaskRuntimePlanV1(plan, timezone, runtime_config, lock_directory, max_concurrency)


@asynccontextmanager
async def production_evaluation_model_gateway_v1(
    execution_identity: EvaluationExecutionIdentityPortV1,
    binding: TaskModelBinding,
) -> AsyncIterator[EvaluationTaskModelRuntimeV1]:
    """核验固定候选身份，建立受管任务模型资源并在结束时释放。"""
    manifest = await execution_identity.require_current_manifest_digest()
    runtime_plan = await asyncio.to_thread(load_evaluation_task_runtime_plan_v1, binding)
    plan = runtime_plan.model
    profile = plan.compiled_profile
    if profile is None:
        raise ValueError("evaluation_task_model_unconfigured")
    identity = EvaluationTaskModelIdentityV1(binding.provider_ref, binding.model_config_ref,
                                            binding.resource_ref, manifest, binding.to_canonical_object())
    admission = build_model_resource_admission(profile.resource_ref, runtime_plan.model_resource_lock_directory,
                                               max_concurrency=runtime_plan.model_max_concurrency)
    gateway = build_model_gateway_runtime(
        UuidReferenceFactory.new_ref, plan,
        material_gate=MaterialIntegrationGate(load_default_material_readiness_registry()),
        diagnostic_emitter=emit_diagnostic, admission=admission,
    )
    try:
        if isinstance(gateway, MaterialBlockedModelGateway):
            raise ValueError("evaluation_model_material_unavailable")
        if await execution_identity.require_current_manifest_digest() != manifest:
            raise ValueError("evaluation_execution_identity_changed")
        await gateway.astart()
        bound = RuntimeModelCompiler(profile, gateway).bind(binding)
        yield EvaluationTaskModelRuntimeV1(bound, identity, runtime_plan.display_timezone,
                                           runtime_plan.runtime_configuration, runtime_plan.model_max_concurrency,
                                           binding.timeout_seconds, binding)
    finally:
        await gateway.aclose()
