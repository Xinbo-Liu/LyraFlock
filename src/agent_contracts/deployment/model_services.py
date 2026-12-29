"""模型目录编译。服务与物理容量可复用，网络授权和凭据始终属于调用用途。"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from agent_contracts.deployment.instance_spec import (
    EMBEDDING_BINDING_REF,
    INFERENCE_ROLES,
    ConfigurationInputError,
    ConfigurationObject,
    fields,
    identifier,
    path_ref,
    table,
    validate_owner,
)
from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.plugins.ocr_capabilities import recognition_declaration, resolve_recognition, vision_transport
from agent_contracts.runtime.model_configuration import (
    MAX_MODEL_RESOURCE_SLOTS,
    OLLAMA_NATIVE_HTTP_PROVIDER_REF,
    VLLM_CHAT_HTTP_PROVIDER_REF,
    chat_model_ref,
    is_registered_model_id,
)
from agent_contracts.runtime.options import ImplementationOptions

MODELS_SCHEMA = "lyraflockModelServices/v1"
PLUGINS_SCHEMA = "lyraflockPluginSource/v1"
PREFIX = "LYRAFLOCK_AI_MODEL_GATEWAY_"
LOCK_ENV = "LYRAFLOCK_AI_MODEL_RESOURCE_LOCK_DIRECTORY"
CHAT_KEYS = ("provider_ref", "provider_options", "credential_file", "timeout_seconds", "temperature")
MODEL_ENV = frozenset(
    {LOCK_ENV, *(PREFIX + name.upper() for name in (*CHAT_KEYS, "additional_models", "max_concurrency"))}
)


def _model_options(registration: ConfigurationObject) -> dict[str, dict[str, str]]:
    """只允许受信配置按精确模型名声明模板和能力，不接受来自注册表单的资源与地址覆盖。"""
    options = registration.get("model_options", {})
    adapter = registration.get("adapter", VLLM_CHAT_HTTP_PROVIDER_REF)
    if not isinstance(options, dict) or (
        options and adapter not in (VLLM_CHAT_HTTP_PROVIDER_REF, OLLAMA_NATIVE_HTTP_PROVIDER_REF)
    ):
        raise ConfigurationInputError("模型声明需要已支持的对话服务和模型名映射")
    allowed = {"tools", "structured_output"}
    if adapter == VLLM_CHAT_HTTP_PROVIDER_REF:
        allowed.add("template_profile")
    for name, flags in options.items():
        if (not is_registered_model_id(name) or not isinstance(flags, dict)
                or set(flags) - allowed
                or flags.get("template_profile", "standard") not in ("standard", "thinking", "qwen")
                or any(flags[key] not in ("true", "false") for key in ("tools", "structured_output") if key in flags)):
            raise ConfigurationInputError("模型声明只接受已登记模板和协议能力")
    return options


def registration_options(registration: ConfigurationObject) -> dict[str, str]:
    """把服务登记中的访问授权投影为提供方编译与发现共用的连接参数。"""
    access = registration["access"]
    return {"endpoint_url": access["endpoint"], **{k: v for k, v in access.items() if k != "endpoint"}}


@dataclass(frozen=True, slots=True)
class ChatModelRegistration:
    """经过宿主实测的注册输入，绑定和冻结发布从同一份申请生成。"""

    service_ref: str
    model_id: str
    context_length: int | None

    def apply(self, sources: ConfigurationObject) -> ConfigurationObject:
        """只向已授权的服务追加实测模型。每个新绑定继承该服务的网络与凭据范围。"""
        models = sources["models.json"]
        service = models["services"].get(self.service_ref, {})
        registration = service.get("registration")
        if not registration or service["role"] != "generation":
            raise ConfigurationInputError("该服务尚未开放对话模型注册")
        adapter = registration.get("adapter", VLLM_CHAT_HTTP_PROVIDER_REF)
        ref = chat_model_ref(adapter, self.model_id)
        for b in models["bindings"]:
            if b["purpose"] != "chat" or b["adapter"] != adapter:
                continue
            owner = models["services"][b["service_ref"]]
            if owner["models"][b["model"]] == self.model_id:
                if b["service_ref"] != self.service_ref:
                    raise ConfigurationInputError("同名模型已登记在另一服务")
                if (
                    self.context_length is not None
                    and int(b["parameters"]["options"]["context_length"]) != self.context_length
                ):
                    raise ConfigurationInputError("现有绑定与实测窗口不一致，请由部署管理员更新该服务")
                return sources
        models = deepcopy(models)
        service = models["services"][self.service_ref]
        alias = next((k for k, v in service["models"].items() if v == self.model_id), ref)
        if alias in service["models"] and service["models"][alias] != self.model_id:
            raise ConfigurationInputError("模型身份与现有服务登记冲突")
        service["models"][alias] = self.model_id
        options = {"context_length": str(self.context_length)} if self.context_length is not None else {}
        options.update(_model_options(registration).get(self.model_id, {}))
        models["bindings"].append({"binding_ref": "chat-" + ref.removeprefix("model-"), "purpose": "chat",
            "service_ref": self.service_ref, "adapter": adapter, "model": alias,
            "access": service["registration"]["access"], "credential_slot": registration["credential_slot"],
            "parameters": {"options": options, "generation": {}}})
        return {**sources, "models.json": models}


def _lookup(key: object, items: ConfigurationObject, loc: str) -> Any:
    identifier(key, loc)
    if key not in items:
        raise ConfigurationInputError(f"{loc}:未登记的引用")
    return items[key]


def _require_chat_capacity(service: ConfigurationObject, cap: ConfigurationObject, admission: ConfigurationObject,
                           location: str) -> None:
    if (service["role"] != "generation" or cap["admission"] != "runtime"
            or cap["lock_directory"] != admission["lock_directory"]
            or not cap["lock_directory"] and cap["slots"] != admission["slots"]):
        raise ConfigurationInputError(f"{location}:当前聊天运行时不能表达该容量或角色")


def projection(
    instance: ConfigurationObject, models: object, plugins: object
) -> tuple[dict[str, str], ConfigurationObject]:
    """生成聊天环境与 OCR 插件声明，按用途校验适配器、服务身份和调用授权。"""
    keys = "schema capacities services bindings chat_admission ocr knowledge_embedding"
    if isinstance(models, dict) and "relay" in models:
        keys += " relay"
    src = fields(models, keys, "models.json")
    other = fields(plugins, "schema plugins", "plugins.source.json")
    if src["schema"] != MODELS_SCHEMA or other["schema"] != PLUGINS_SCHEMA:
        raise ConfigurationInputError("models/plugins.schema:不支持的配置版本")
    if not isinstance(other["plugins"], list) or any(
        not isinstance(row, dict) or not isinstance(row.get("plugin_id"), str) for row in other["plugins"]
    ):
        raise ConfigurationInputError("plugins.source.json:每项须声明插件身份")
    if any(row["plugin_id"] == "ocr" for row in other["plugins"]):
        raise ConfigurationInputError("plugins.source.json:OCR 仅在模型目录登记")
    capacities = table(src["capacities"], "models.json.capacities")
    physical = set()
    for name, cap in capacities.items():
        loc = f"models.json.capacities.{name}"
        fields(cap, "admission slots lock_directory resource_identity", loc)
        identity = cap["resource_identity"]
        if identity is not None:
            if not isinstance(identity, str) or not identity or identity in physical:
                raise ConfigurationInputError(f"{loc}.resource_identity:物理资源重复或无效")
            physical.add(identity)
        if cap["admission"] == "runtime":
            if type(cap["slots"]) is not int or not 1 <= cap["slots"] <= MAX_MODEL_RESOURCE_SLOTS:
                raise ConfigurationInputError(f"{loc}.slots:并发越界")
            if cap["lock_directory"] != "":
                path_ref(cap["lock_directory"], loc)
        elif cap["admission"] != "upstream" or cap["slots"] is not None or cap["lock_directory"] is not None:
            raise ConfigurationInputError(f"{loc}:容量准入方式无效")
    chat_cap = _lookup(src["chat_admission"], capacities, "models.json.chat_admission")
    if chat_cap["admission"] != "runtime":
        raise ConfigurationInputError("models.json.chat_admission:缺少调用端容量")
    services = table(src["services"], "models.json.services")
    for ref, service in services.items():
        loc = f"models.json.services.{ref}"
        required = "owner role capacity_ref models"
        fields(service, required + " registration" if "registration" in service else required, loc)
        cap = _lookup(service["capacity_ref"], capacities, loc)
        if "registration" in service:
            _require_chat_capacity(service, cap, chat_cap, loc + ".registration")
            registration = service["registration"]
            keys = "access credential_slot"
            if isinstance(registration, dict):
                keys += "".join(" " + key for key in ("adapter", "model_options") if key in registration)
            registration = fields(registration, keys, loc + ".registration")
            _model_options(registration)
            access = registration["access"]
            required_access = {"endpoint", "allowed_hosts"}
            if (not isinstance(access, dict)
                    or not required_access <= access.keys() <= required_access | {"allowed_ip_cidrs"}
                    or not all(isinstance(v, str) and v for v in access.values())):
                raise ConfigurationInputError(f"{loc}.registration:需要对话服务端点与访问范围")
            if registration["credential_slot"] is not None:
                _lookup(registration["credential_slot"], instance["secret_slots"], loc + ".registration")
        validate_owner(service["owner"], instance["nodes"], loc)
        if service["role"] not in INFERENCE_ROLES or service["owner"]["kind"] == "delegated":
            raise ConfigurationInputError(f"{loc}:推理服务归属或能力无效")
        if any(not isinstance(value, str) or not value for value in table(service["models"], loc).values()):
            raise ConfigurationInputError(f"{loc}.models:模型名无效")
    if src["knowledge_embedding"] is not None:
        emb = fields(
            src["knowledge_embedding"],
            "service_ref model_component runtime_component",
            "models.json.knowledge_embedding",
        )
        if _lookup(emb["service_ref"], services, "models.json.knowledge_embedding")["role"] != "embedding":
            raise ConfigurationInputError("models.json.knowledge_embedding:服务能力不符")
    if not isinstance(src["bindings"], list) or len(src["bindings"]) > 128:
        raise ConfigurationInputError("models.json.bindings:用途绑定无效")
    chats, images = [], []
    refs = {EMBEDDING_BINDING_REF} if src["knowledge_embedding"] is not None else set()
    for binding in src["bindings"]:
        loc = "models.json.bindings"
        fields(binding, "binding_ref service_ref model purpose adapter access parameters credential_slot", loc)
        ref = identifier(binding["binding_ref"], loc)
        loc += "." + ref
        if ref in refs:
            raise ConfigurationInputError(f"{loc}:用途引用重复")
        refs.add(ref)
        service = _lookup(binding["service_ref"], services, loc)
        model = _lookup(binding["model"], service["models"], loc)
        cap = capacities[service["capacity_ref"]]
        params, access = binding["parameters"], binding["access"]
        if (
            not isinstance(params, dict)
            or not isinstance(access, dict)
            or set(access) - {"endpoint", "allowed_hosts", "allowed_ip_cidrs"}
        ):
            raise ConfigurationInputError(f"{loc}:协议参数或访问授权格式无效")
        endpoint = access.get("endpoint")
        if not isinstance(endpoint, str) or not endpoint or "allowed_hosts" not in access:
            raise ConfigurationInputError(f"{loc}.access:缺少端点或允许范围")
        slot = binding["credential_slot"]
        credential = None if slot is None else _lookup(slot, instance["secret_slots"], loc)
        purpose, adapter = binding["purpose"], binding["adapter"]
        if purpose == "chat":
            _require_chat_capacity(service, cap, chat_cap, loc)
            fields(params, "options generation", loc)
            options = params["options"]
            if not isinstance(options, dict) or set(options) - {
                "context_length", "max_request_bytes", "task_thinking", "template_profile",
                "tools", "structured_output",
            }:
                raise ConfigurationInputError(f"{loc}:不支持的聊天协议选项")
            if not isinstance(params["generation"], dict) or set(params["generation"]) - {
                "temperature",
                "timeout_seconds",
            }:
                raise ConfigurationInputError(f"{loc}:生成覆盖字段无效")
            projected = {"model_id": model, "endpoint_url": endpoint, **options,
                         **{k: v for k, v in access.items() if k != "endpoint"}}
            if cap["resource_identity"] is not None:
                projected["resource_identity"] = cap["resource_identity"]
            chat = {"provider_ref": adapter, "provider_options": projected, **params["generation"]}
            if credential is not None:
                chat["credential_file"] = path_ref(credential, loc)
            chats.append(chat)
        elif purpose == "ocr":
            if (
                not isinstance(params.get("model_ref"), str)
                or service["role"] not in ("generation", "ocr-inference")
                or set(params)
                - {
                    "model_ref",
                    "title",
                    "model_revision",
                    "runtime_revision",
                    "preprocessing_revision",
                    "capabilities",
                    "context_length",
                    "max_request_bytes",
                    "credential_key",
                }
            ):
                raise ConfigurationInputError(f"{loc}:OCR 协议参数或服务角色无效")
            row = {**params, "adapter": adapter, "model_id": model, **access}
            if cap["resource_identity"] is not None:
                row["resource_identity"] = cap["resource_identity"]
            try:
                resolve_recognition(adapter, recognition_declaration(params.get("capabilities")))
            except ValueError as exc:
                raise ConfigurationInputError(f"{loc}:未登记或不匹配的识别能力") from exc
            if vision_transport(adapter) and (
                cap["admission"] != "runtime"
                or cap["lock_directory"] != chat_cap["lock_directory"]
                or not cap["lock_directory"]
                and cap["slots"] != chat_cap["slots"]
            ):
                raise ConfigurationInputError(f"{loc}:视觉绑定与运行时准入不一致")
            if not vision_transport(adapter) and cap["admission"] != "upstream":
                raise ConfigurationInputError(f"{loc}:该 OCR 适配器由上游控制容量")
            images.append((row, credential))
        else:
            raise ConfigurationInputError(f"{loc}.purpose:缺少已登记的消费适配器")
    env = {PREFIX + "MAX_CONCURRENCY": str(chat_cap["slots"]), LOCK_ENV: chat_cap["lock_directory"]}
    if chats:
        for key, val in chats[0].items():
            if key == "provider_options":
                options = ImplementationOptions.parse(val)
                env[PREFIX + key.upper()] = ";".join(f"{opt}={options[opt]}" for opt in options)
            else:
                env[PREFIX + key.upper()] = str(val)
        if chats[1:]:
            env[PREFIX + "ADDITIONAL_MODELS"] = dumps_canonical_json(chats[1:])
    records = list(other["plugins"])
    if src["ocr"] is not None:
        ocr = fields(src["ocr"], "implementation_ref", "models.json.ocr")
        credential_refs: dict[str, str] = {}
        for row, credential in images:
            key = row.get("credential_key")
            if credential is not None:
                if not key or key in credential_refs and credential_refs[key] != credential:
                    raise ConfigurationInputError("models.json.ocr:凭据映射冲突")
                credential_refs[key] = credential
        records.append({"plugin_id": "ocr", **ocr, "configuration": {"models": [row for row, _ in images]},
                        "credential_refs": credential_refs})
    elif images:
        raise ConfigurationInputError("models.json.ocr:缺少 OCR 部署")
    return env, {"schema": 2, "plugins": sorted(records, key=lambda item: item["plugin_id"])}
