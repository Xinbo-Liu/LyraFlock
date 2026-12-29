"""将实例模型登记、Agent 运行配置与开发日历编译为评测任务的安装文件。"""

from dataclasses import asdict

from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from agent_contracts.runtime.timezone import PROJECT_DISPLAY_TIMEZONE
from app.composition.agent_configuration import runtime_configuration_from_settings
from app.infrastructure.model_registration import (
    compile_model_bindings,
    describe_registered_model,
    registered_model_bindings,
)
from app.settings.models import Settings


def task_model_configuration(settings: Settings) -> tuple[bytes, bytes]:
    """安装器仅导出服务绑定、应用环境和独立凭据；生成参数由受理快照提供。"""
    models: dict[str, object] = {}
    credentials: dict[str, str] = {}
    for plan in compile_model_bindings(registered_model_bindings(settings)):
        profile = plan.compiled_profile
        if profile is None:
            continue
        ref = describe_registered_model(profile).model_ref
        models[ref] = {"provider_ref": plan.settings.provider_ref,
                       "provider_options": dict(plan.settings.provider_options), "resource_ref": profile.resource_ref}
        if plan.settings.credential is not None:
            credentials[ref] = plan.settings.credential.reveal()
    if not models:
        raise ValueError("evaluation_task_model_unconfigured")
    raw = canonical_json_bytes_v1({"models": models,
        "application": {"display_timezone": PROJECT_DISPLAY_TIMEZONE,
                        "model_resource_lock_directory": settings.model_resource_lock_directory,
                        "model_gateway_max_concurrency": settings.model_gateway_max_concurrency,
                        "agent_runtime": asdict(runtime_configuration_from_settings(settings))}})
    # 只交给安装器的受管 Secret 写入，不进入配置文件、异常或运行摘要。
    return raw, canonical_json_bytes_v1(credentials) if credentials else b""
