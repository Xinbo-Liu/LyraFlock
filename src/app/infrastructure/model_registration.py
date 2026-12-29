"""从应用设置编译登记模型，供安装、运行和配置诊断共用。"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from dataclasses import fields as dataclass_fields
from enum import StrEnum
from types import MappingProxyType
from typing import Final

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.runtime.credentials import SensitiveCredential
from agent_contracts.runtime.model_configuration import (
    VLLM_CHAT_HTTP_PROVIDER_REF,
    ModelRegistration,
    chat_model_ref,
    initial_model_generations,
)
from app.infrastructure.model_deployment import ModelDeploymentBinding, read_upstream_credential
from app.schemas.model_configuration import RegisteredChatModel
from app.settings.config import (
    ConfigProjectionNamespace,
    ConfigProjectionSourceKind,
    RuntimeConfigurationError,
    RuntimeConfigurationIssue,
    Settings,
    config_environment_name,
    config_projection_binding,
)
from model_gateway.providers.catalog import DEFAULT_MODEL_PROVIDER_REGISTRY
from model_gateway.providers.contracts import (
    ChatCapabilityProfile,
    CompiledModelProviderProfile,
    GenerationProfileCompiler,
    ModelProviderConfigurationError,
)
from model_gateway.providers.registry import (
    ModelProviderRegistry,
    PreparedModelProviderPlan,
    prepare_model_provider_plan,
)
from model_gateway.providers.vllm_protocol import TemplateProfile
from model_gateway.settings import ModelProviderRuntimeSettings, build_model_provider_settings


class ModelProviderUseCase(StrEnum):
    """日常会话、部署检查和网络诊断共用的模型用途。"""

    DAILY_CHAT = "model_gateway"


@dataclass(frozen=True, slots=True)
class ModelProviderUseCaseSpec:
    """一个模型用途的配置投影和诊断名称。"""

    label: str
    projection_namespace: ConfigProjectionNamespace


MODEL_PROVIDER_USE_CASES: Final[Mapping[ModelProviderUseCase, ModelProviderUseCaseSpec]] = MappingProxyType(
    {
        ModelProviderUseCase.DAILY_CHAT: ModelProviderUseCaseSpec(
            label="会话任务模型 provider",
            projection_namespace=ConfigProjectionNamespace.MODEL_DAILY,
        ),
    }
)


@dataclass(frozen=True, slots=True)
class ModelProviderSettingBinding:
    """Settings 源字段、提供方配置目标字段及取值方式。凭据字段接收独立读取的凭据对象。"""

    provider_field: str
    settings_field: str
    source_kind: ConfigProjectionSourceKind


def _settings_bindings(namespace: ConfigProjectionNamespace) -> Iterator[ModelProviderSettingBinding]:
    """按 Settings 声明顺序枚举指定用途的字段及其取值方式。"""
    for name in Settings.model_fields:
        binding = config_projection_binding(name)
        if binding is not None and binding.namespace is namespace:
            yield ModelProviderSettingBinding(binding.field_ref, name, binding.source_kind)


def _credential_binding(bindings: Iterable[ModelProviderSettingBinding]) -> ModelProviderSettingBinding:
    """文件凭据须有唯一来源，且只能填入提供方的 credential 字段。"""
    credentials = [binding for binding in bindings if binding.source_kind is ConfigProjectionSourceKind.CREDENTIAL_FILE]
    if len(credentials) != 1:
        raise RuntimeError("凭证文件投影必须唯一以 CREDENTIAL_FILE 绑定 credential")
    if credentials[0].provider_field != "credential":
        raise RuntimeError("模型凭证文件投影必须唯一绑定 credential")
    return credentials[0]


def _daily_model_bindings(
    namespace: object,
) -> tuple[tuple[ModelProviderSettingBinding, ...], ModelProviderSettingBinding]:
    """一次核对日常模型全部字段的覆盖与凭据绑定，供设置投影及部署登记使用。"""
    if namespace is not ConfigProjectionNamespace.MODEL_DAILY:
        raise RuntimeError("模型 Settings 投影命名空间非法")
    bindings = tuple(_settings_bindings(namespace))
    credential = _credential_binding(bindings)
    provider_fields = {field.name for field in dataclass_fields(ModelProviderRuntimeSettings)}
    if len(bindings) != len(provider_fields) or {binding.provider_field for binding in bindings} != provider_fields:
        raise RuntimeError("模型 Settings 投影未精确覆盖提供方中立 DTO")
    return bindings, credential


def model_provider_setting_bindings(projection_namespace: object) -> tuple[ModelProviderSettingBinding, ...]:
    """按 Settings 声明顺序返回每个日常模型提供方字段的唯一来源。"""
    bindings, _ = _daily_model_bindings(projection_namespace)
    return bindings


def credential_file_setting_binding(
    projection_namespace: object,
) -> ModelProviderSettingBinding:
    """按用途的字段元数据定位凭据文件。只有唯一声明为文件凭据且投向 credential 的字段有效。"""
    if not isinstance(projection_namespace, ConfigProjectionNamespace):
        raise RuntimeError("凭证文件 Settings 投影命名空间非法")
    return _credential_binding(_settings_bindings(projection_namespace))


def model_gateway_provider_settings_from_runtime(
    settings: Settings,
    *,
    credential: SensitiveCredential | None = None,
) -> ModelProviderRuntimeSettings:
    """从应用配置取得日常问答提供方设置。credential 可传已读取的凭据，读取配置本身不打开文件。"""
    return model_provider_settings_for_use_case(
        settings,
        use_case=ModelProviderUseCase.DAILY_CHAT,
        credential=credential,
    )


def model_provider_settings_for_use_case(
    settings: Settings,
    *,
    use_case: ModelProviderUseCase,
    credential: SensitiveCredential | None,
) -> ModelProviderRuntimeSettings:
    """按已登记用途投影提供方配置。凭据来自调用方，私密路径仅用于定位文件。"""
    spec = MODEL_PROVIDER_USE_CASES.get(use_case)
    if spec is None:
        raise ValueError("模型 provider 用途未登记")
    return _provider_settings(settings, model_provider_setting_bindings(spec.projection_namespace), credential)


def _provider_settings(
    settings: Settings, bindings: tuple[ModelProviderSettingBinding, ...],
    credential: SensitiveCredential | None,
) -> ModelProviderRuntimeSettings:
    """读取已核对的字段绑定，用调用方提供的凭据填入提供方设置。"""
    provider_values: dict[str, object] = {}
    for binding in bindings:
        provider_values[binding.provider_field] = (
            credential
            if binding.source_kind is ConfigProjectionSourceKind.CREDENTIAL_FILE
            else getattr(settings, binding.settings_field)
        )
    return _build_deployed_provider(provider_values)


def _build_deployed_provider(values: dict[str, object]) -> ModelProviderRuntimeSettings:
    """所有登记入口共享静态提供方参数校验和 vLLM 启动预算。"""
    provider_builder: Callable[..., ModelProviderRuntimeSettings] = build_model_provider_settings
    provider_ref = values["provider_ref"]
    if isinstance(provider_ref, str) and provider_ref.strip() == VLLM_CHAT_HTTP_PROVIDER_REF:
        for field in ("temperature", "timeout_seconds"):
            if values[field] != Settings.model_fields["model_gateway_" + field].default:
                raise ValueError("vLLM 生成参数由实例模型档位管理，请移除环境中的温度和调用超时覆盖")
        settings = provider_builder(**values)
        capabilities = TemplateProfile(dict(settings.provider_options).get("template_profile", "standard")).capabilities
        initial = next(item for item in initial_model_generations(capabilities=capabilities)
                       if item.mode is capabilities.default_mode)
        return replace(settings, temperature=initial.temperature, timeout_seconds=initial.timeout_seconds)
    return provider_builder(**values)


def describe_registered_model(profile: CompiledModelProviderProfile) -> RegisteredChatModel:
    """提供方与模型名确定持久引用；调整地址、容量或生成参数不会另建模型。"""
    name = getattr(profile, "model_id", profile.provider_ref)
    managed = isinstance(profile, GenerationProfileCompiler)
    return RegisteredChatModel(model_ref=chat_model_ref(profile.provider_ref, name), name=name,
        provider_ref=profile.provider_ref, managed=managed, context_length=getattr(profile, "context_length", None),
        capabilities=profile.capabilities if isinstance(profile, ChatCapabilityProfile) else None,
        static_timeout_seconds=None if managed else profile.timeout_seconds,
        static_temperature=None if managed else profile.temperature)


class _AdditionalModel(BaseModel):
    """同一模型用途下的一个部署登记，与首项共享相同的 provider 配置编译器。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    provider_ref: str = Field(pattern=r"\S")
    provider_options: dict[str, str]
    credential_file: str = ""
    timeout_seconds: float = Settings.model_fields["model_gateway_timeout_seconds"].default
    temperature: float = Settings.model_fields["model_gateway_temperature"].default


def registered_model_bindings(
    settings: Settings, *, credential: SensitiveCredential | None = None,
    container_paths: bool = False,
) -> tuple[ModelDeploymentBinding, ...]:
    """按部署顺序取得全部模型。预检传入已核验的首项凭据，并按容器语义解释路径。"""
    bindings, credential_binding = _daily_model_bindings(ConfigProjectionNamespace.MODEL_DAILY)
    path = getattr(settings, credential_binding.settings_field)
    if not isinstance(path, str):
        raise ValueError("模型凭证文件路径类型非法")
    first = ModelDeploymentBinding(
        _provider_settings(settings, bindings, credential), path, container_path=container_paths,
    )
    return _registered_bindings(first, settings.model_gateway_additional_models)


def _additional_model_error(message: str, position: int | None = None) -> RuntimeConfigurationError:
    """只用固定原因和从 1 开始的附加清单序号定位登记错误。"""
    detail = message if position is None else f"附加清单第 {position} 项，{message}"
    return RuntimeConfigurationError((RuntimeConfigurationIssue("model_gateway_additional_models", detail),))


def _registered_bindings(first: ModelDeploymentBinding, raw: str) -> tuple[ModelDeploymentBinding, ...]:
    if not raw:
        return (first,)
    if not first.settings.provider_enabled or len(raw.encode()) > 65536:
        raise _additional_model_error("额外模型登记需要启用首个部署绑定，且清单不得超过 64 KiB")
    try:
        entries = loads_strict_json(raw)
        if not isinstance(entries, list):
            raise ValueError
    except ValueError:
        raise _additional_model_error("附加模型清单必须是有效的 JSON 数组") from None
    if len(entries) > 31:
        raise _additional_model_error("一个实例最多登记 32 个对话模型")
    result = [first]
    for position, row in enumerate(entries, start=1):
        try:
            entry = _AdditionalModel.model_validate(row)
            provider = _build_deployed_provider(entry.model_dump(exclude={"credential_file"}))
        except ValueError:
            raise _additional_model_error("请检查条目字段和提供方参数", position) from None
        try:
            result.append(ModelDeploymentBinding(provider, entry.credential_file, container_path=first.container_path))
        except ValueError:
            raise _additional_model_error("credential_file 必须是有效的绝对路径", position) from None
    return tuple(result)


def registration_for_installation(environ: Mapping[str, str]) -> tuple[ModelRegistration, ...]:
    """安装进程只从受管模型环境编译公开登记与能力，跳过文件凭据及其他应用秘密。"""
    result = []
    for profile in profiles_for_installation(environ):
        item = describe_registered_model(profile)
        result.append(item.initial_registration())
    return tuple(result)


def profiles_for_installation(environ: Mapping[str, str]) -> tuple[CompiledModelProviderProfile, ...]:
    """从当前实例配置解析模型身份及调用快照，供安装与协议核验使用。"""
    profiles = []
    for plan in compile_model_bindings(_environment_bindings(environ), read_credentials=False):
        profile = plan.compiled_profile
        if profile is not None:
            profiles.append(profile)
    return tuple(profiles)


def profile_for_probe(environ: Mapping[str, str], model_ref: str) -> CompiledModelProviderProfile:
    """通过公开身份定位绑定，只装配本次协议探针实际使用的凭据。"""
    bindings = _environment_bindings(environ)
    plans = compile_model_bindings(bindings, read_credentials=False)
    for item, plan in zip(bindings, plans, strict=True):
        profile = plan.compiled_profile
        if profile is not None and describe_registered_model(profile).model_ref == model_ref:
            selected, = compile_model_bindings((item,))
            if selected.compiled_profile is not None:
                return selected.compiled_profile
    raise ValueError("model_probe_binding_missing")


def _environment_bindings(environ: Mapping[str, str]) -> tuple[ModelDeploymentBinding, ...]:
    values: dict[str, object] = {}
    for binding in model_provider_setting_bindings(ConfigProjectionNamespace.MODEL_DAILY):
        if binding.source_kind is ConfigProjectionSourceKind.CREDENTIAL_FILE:
            continue
        name = binding.settings_field
        field = Settings.model_fields[name]
        raw = environ.get(config_environment_name(name), field.default)
        values[binding.provider_field] = TypeAdapter(field.rebuild_annotation()).validate_python(raw)
    credential_path = environ.get(config_environment_name("model_gateway_credential_file"), "")
    first = ModelDeploymentBinding(_build_deployed_provider(values), credential_path, container_path=True)
    return _registered_bindings(first, environ.get(config_environment_name("model_gateway_additional_models"), ""))


def compile_model_bindings(
    bindings: tuple[ModelDeploymentBinding, ...],
    *,
    read_credentials: bool = True,
    registry: ModelProviderRegistry = DEFAULT_MODEL_PROVIDER_REGISTRY,
) -> tuple[PreparedModelProviderPlan, ...]:
    """统一编译并核对部署登记，拒绝同一引用被后项覆盖。"""
    plans = []
    refs: set[str] = set()
    for position, item in enumerate(bindings):
        settings = item.settings
        if read_credentials:
            field_name = ("model_gateway_credential_file" if position == 0
                          else f"model_gateway_additional_models[{position - 1}].credential_file")
            credential = read_upstream_credential(item.credential_file, field_name=field_name)
            settings = replace(settings, credential=credential)
        try:
            plan = prepare_model_provider_plan(settings, registry=registry)
        except ModelProviderConfigurationError as error:
            if position == 0:
                raise
            raise _additional_model_error(
                f"{error.field_ref}，{error.safe_message}（{error.reason_code.value}）", position,
            ) from None
        if plan.compiled_profile is not None:
            ref = describe_registered_model(plan.compiled_profile).model_ref
            if ref in refs:
                raise _additional_model_error("同一模型重复登记", position)
            refs.add(ref)
        plans.append(plan)
    return tuple(plans)
