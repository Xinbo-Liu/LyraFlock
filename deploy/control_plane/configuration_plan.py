"""编译实例声明，生成节点分片、模型目录及各平台的运行输入。"""

from __future__ import annotations

import hashlib
import os
import stat
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from agent_contracts.deployment.configuration import DEPLOYMENT_SECRET_BINDINGS, parse_runtime_configuration_deployment
from agent_contracts.deployment.instance_spec import (
    COMPILER_CONTRACT,
    NODE_PLAN_SCHEMA,
    ConfigurationInputError,
    ConfigurationObject,
    decode_configuration_object,
    digest,
    validate_instance,
)
from agent_contracts.deployment.model_services import LOCK_ENV, MODEL_ENV, PREFIX, projection, registration_options
from agent_contracts.deployment.runtime_layout import MODEL_CATALOG_FILENAME
from agent_contracts.foundation.strict_json import canonical_json_bytes, loads_strict_json
from agent_contracts.plugins.ocr_capabilities import vision_transport
from agent_contracts.runtime.model_configuration import (
    MAX_MODEL_RESOURCE_SLOTS,
    VLLM_CHAT_HTTP_PROVIDER_REF,
    model_resource_ref,
)
from host_filesystem.durability import fsync_directory
from host_filesystem.file_identity import rename_noreplace_at_v1, same_file_snapshot_v1
from scripts.common.repository_layout import REPOSITORY_ROOT

if TYPE_CHECKING:
    from model_gateway.providers.contracts import CompiledModelProviderProfile

SOURCE_FILES = ("instance.json", "models.json", "plugins.source.json")
MAX_DOCUMENT = 2 * 1024 * 1024
CANDIDATE = REPOSITORY_ROOT / "docs/knowledge_base/contract/candidate-lock.json"
EXTERNAL_EMBEDDING_IMAGES = REPOSITORY_ROOT / "deploy/knowledge_base/external-embedding-images.json"


def embedding_components(
    candidate: bytes | None = None, *, external_image: str | None = None,
) -> dict[str, str]:
    """自建服务采用候选运行组件，外部服务按已核验的 Docker 镜像 ID 选择实际组件。"""
    raw = read_document_bytes(CANDIDATE) if candidate is None else candidate
    components: dict[str, ConfigurationObject] = decode_configuration_object(raw.decode())["components"]

    def component(role: str) -> str:
        matches = [key for key, value in components.items() if value["champion_role_code"] == role
                   and value["status"] == "TARGET-LOCKED"]
        if len(matches) != 1:
            raise ConfigurationInputError(f"candidate-lock.json:缺少唯一批准的 {role}")
        return matches[0]
    runtime = component("embedding_runtime")
    if external_image is not None:
        baseline = "sha256:" + hashlib.sha256(raw).hexdigest()
        try:
            runtime = read_json(EXTERNAL_EMBEDDING_IMAGES)[baseline][external_image]
        except KeyError:
            raise ConfigurationInputError("models.json.knowledge_embedding:当前候选未验证此外部嵌入镜像") from None
    return {"model_component": component("embedding_model"), "runtime_component": runtime}


def read_document_bytes(path: Path) -> bytes:
    """有界读取单个固定文件；同时核对打开句柄与路径，拒绝读到一半发生的替换。"""
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or before.st_size > MAX_DOCUMENT:
        raise ConfigurationInputError(f"{path.name}:输入文件无效")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        if not same_file_snapshot_v1(before, os.fstat(stream.fileno())):
            raise ConfigurationInputError(f"{path.name}:读取前文件已变化")
        raw = stream.read(MAX_DOCUMENT + 1)
        if (len(raw) != before.st_size or not same_file_snapshot_v1(before, os.fstat(stream.fileno()))
                or not same_file_snapshot_v1(before, path.lstat())):
            raise ConfigurationInputError(f"{path.name}:读取期间文件已变化")
    return raw


def read_json(path: Path) -> ConfigurationObject:
    value = loads_strict_json(read_document_bytes(path).decode("utf-8"))
    if not isinstance(value, dict):
        raise ConfigurationInputError(f"{path.name}:预期 JSON 对象")
    return value


def read_sources(directory: Path) -> dict[str, ConfigurationObject]:
    parent = directory.lstat()
    if not stat.S_ISDIR(parent.st_mode):
        raise ConfigurationInputError("期望源目录无效")
    files = {name: (directory / name).lstat() for name in SOURCE_FILES}
    result = {name: read_json(directory / name) for name in files}
    if not same_file_snapshot_v1(parent, directory.lstat()) or any(
        not same_file_snapshot_v1(before, (directory / name).lstat()) for name, before in files.items()
    ):
        raise ConfigurationInputError("读取期间期望源已变化")
    return result


def product_bytes(value: object) -> bytes:
    return value if isinstance(value, bytes) else canonical_json_bytes(value) + b"\n"


def product_matches(path: Path, value: object) -> bool:
    return path.is_file() and not path.is_symlink() and path.stat().st_size <= MAX_DOCUMENT and (
        path.read_bytes() == value if isinstance(value, bytes) else read_json(path) == value)


def publish_files(directory: Path, documents: ConfigurationObject) -> None:
    """同目录内完整写好后发布；相同内容可重试，既有其他版本由调用者另选目录。"""
    directory = directory.absolute()
    if directory.is_symlink() or not directory.parent.is_dir() or directory.parent.resolve() != directory.parent:
        raise ConfigurationInputError("configuration_output_parent_invalid")
    if directory.exists():
        if directory.is_dir() and {p.name for p in directory.iterdir()} == set(documents) and all(
            product_matches(directory / name, document) for name, document in documents.items()
        ):
            fsync_directory(directory.parent)
            return
        raise ConfigurationInputError("configuration_output_conflict")
    with tempfile.TemporaryDirectory(dir=directory.parent, prefix=".config-stage-") as tmp:
        stage = Path(tmp) / "complete"
        stage.mkdir(mode=0o700)
        for name, doc in documents.items():
            path = stage / name
            with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
                stream.write(product_bytes(doc))
                stream.flush()
                os.fsync(stream.fileno())
        fsync_directory(stage)
        try:
            if sys.platform.startswith("linux"):
                src = os.open(tmp, os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    dest = os.open(directory.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
                    try:
                        rename_noreplace_at_v1(src, stage.name, dest, directory.name)
                    finally:
                        os.close(dest)
                finally:
                    os.close(src)
            else:
                stage.rename(directory)
        except OSError:
            if (
                not directory.is_dir()
                or directory.is_symlink()
                or {p.name for p in directory.iterdir()} != set(documents)
                or not all(product_matches(directory / name, doc) for name, doc in documents.items())
            ):
                raise
        fsync_directory(directory.parent)


def environment_contract() -> dict[str, dict[str, object]]:
    _, specs = parse_runtime_configuration_deployment(read_json(
        REPOSITORY_ROOT / "src/agent_contracts/runtime_configuration_deployment.json"))
    specs = dict(specs)
    for binding in DEPLOYMENT_SECRET_BINDINGS:
        specs.setdefault(binding.runtime_environment_name, {"input_kind": "secret_file_reference"})
    return specs


def secret_file_fields(specs: dict[str, dict[str, object]] | None = None) -> set[str]:
    return {
        key
        for key, meta in (environment_contract() if specs is None else specs).items()
        if meta["input_kind"] == "secret_file_reference"
    }


def _environment(env: dict[str, str], specs: dict[str, dict[str, object]]) -> dict[str, str]:
    """只有部署合同登记的非秘密值和文件引用可以进入期望态。"""
    for key, value in env.items():
        if key not in specs or not isinstance(value, str) or specs[key]["input_kind"] == "secret_value":
            raise ConfigurationInputError("instance.json.settings:存在未登记字段或秘密正文输入")
    return env


def frozen_products(plan: ConfigurationObject) -> ConfigurationObject:
    products = {f"node-{name}.json": value for name, value in plan["nodes"].items()}
    products.update({"application-environment.json": plan["environment"], "plugins.json": plan["plugins"]})
    products[MODEL_CATALOG_FILENAME] = plan["catalog"]
    products["model-capacities.json"] = plan["capacities"]
    if plan["relay"] is not None:
        products["relay.json"] = plan["relay"]
    products.update({f"source-{name}": value for name, value in plan["sources"].items()})
    if plan["workbench"] is not None:
        products["workbench.json"] = plan["workbench"]
    if plan["profile"]:
        products["profile.json"] = plan["profile"]
    if plan["platform"] == "native" and plan["workbench"] is not None:
        from app.settings.formal_environment import render_formal_environment
        from scripts.common.native_configuration import NATIVE_INPUT_FILES, NATIVE_INPUT_SCHEMA
        products["formal.env"] = render_formal_environment(plan["environment"])
        products["native-inputs.json"] = {
            "schema": NATIVE_INPUT_SCHEMA,
            "configuration_digest": plan["configuration_digest"],
            "instance": plan["sources"]["instance.json"]["instance"],
            "machine_id": next(
                n["node"]["machine_id"] for n in plan["nodes"].values() if n["node"]["scope"] == "application"
            ),
            "files": {key: hashlib.sha256(product_bytes(products[key])).hexdigest() for key in NATIVE_INPUT_FILES},
        }
    return products


def _validate_registration_services(services: ConfigurationObject) -> None:
    """生成活动代前验证已开放服务，即使服务尚未绑定第一个模型。"""
    from model_gateway.providers.catalog import DEFAULT_MODEL_PROVIDER_REGISTRY
    from model_gateway.providers.contracts import ProviderCredentialMode

    for ref, service in services.items():
        if "registration" not in service:
            continue
        registration = service["registration"]
        try:
            provider = DEFAULT_MODEL_PROVIDER_REGISTRY.require_registration(
                registration.get("adapter", VLLM_CHAT_HTTP_PROVIDER_REF))
            credential_configured = registration["credential_slot"] is not None
            if (
                provider.http_catalog is None
                or (provider.credential_mode is ProviderCredentialMode.FORBIDDEN and credential_configured)
                or (provider.credential_mode is ProviderCredentialMode.REQUIRED and not credential_configured)
            ):
                raise ValueError
            provider.http_catalog.connection(registration_options(registration))
        except (TypeError, ValueError) as error:
            raise ConfigurationInputError(
                f"models.json.services.{ref}.registration:对话协议、端点或凭据授权无效"
            ) from error


def compile_configuration(sources: ConfigurationObject) -> ConfigurationObject:
    from app.schemas.model_catalog import compile_model_catalog

    instance = validate_instance(sources["instance.json"])
    models = sources["models.json"]
    if set(instance["settings"]) & MODEL_ENV:
        raise ConfigurationInputError("instance.json.settings:模型字段只能在 models.json 中登记")
    env, plugins = projection(instance, models, sources["plugins.source.json"])
    specs = environment_contract()
    file_fields = secret_file_fields(specs)
    overrides = {}
    for key, value in instance["settings"].items():
        if key in file_fields and value != "":
            if (
                not isinstance(value, dict)
                or set(value) != {"secret_slot"}
                or value["secret_slot"] not in instance["secret_slots"]
            ):
                raise ConfigurationInputError(f"instance.json.settings.{key}:必须引用已登记的凭据槽")
            value = instance["secret_slots"][value["secret_slot"]]
        overrides[key] = value
    settings = _environment({**overrides, **env}, specs)
    application_platforms = [n["platform"] for n in instance["nodes"].values() if n["scope"] == "application"]
    if len(application_platforms) != 1:
        raise ConfigurationInputError("instance.json.nodes:实例须声明唯一业务节点")
    platform = application_platforms[0]
    if instance["profile"]:
        from deploy.control_plane.planning import profile_contract, validate_profile_values
        if set(instance["profile"]) & (MODEL_ENV | set(instance["settings"])):
            raise ConfigurationInputError("instance.json.profile:与模型或应用设置重复")
        validate_profile_values(instance["profile"], profile_contract(REPOSITORY_ROOT))
    nodes = {}
    physical: set[tuple[str, ...]] = set()
    for name, node in instance["nodes"].items():
        nodes[name] = {"node": name, "scope": node["scope"], "machine_id": node["machine_id"],
                       "projects": {k: {**p, "services": {}} for k, p in node["projects"].items()},
                       "capabilities": {}, "providers": {}, "runtime_files": {}}
        if "docker_engine" in node:
            nodes[name]["docker_engine"] = dict(node["docker_engine"])
    def assign(ref: str, owner: ConfigurationObject, roles: list[str]) -> None:
        node = nodes[owner["node"]]
        identity: tuple[str, ...]
        if owner["kind"] == "managed":
            identity = owner["node"], owner["project"], owner["service"]
            node["projects"][owner["project"]]["services"][owner["service"]] = roles
        else:
            identity = owner["node"], owner["container"]
            for role in roles:
                node["providers"][role] = {k: owner[k] for k in ("kind", "container", "image")}
        if identity in physical:
            raise ConfigurationInputError(f"services.{ref}:同一物理服务被重复登记")
        physical.add(identity)
    roles = set()
    for ref, service in instance["services"].items():
        roles.update(service["roles"])
        assign(ref, service["owner"], service["roles"])
    for ref, service in models["services"].items():
        if ref in roles:
            raise ConfigurationInputError(f"models.json.services.{ref}:服务与应用角色重名")
        assign(ref, service["owner"], [ref])
        nodes[service["owner"]["node"]]["capabilities"][ref] = service["role"]
    candidate = read_document_bytes(CANDIDATE) if models["knowledge_embedding"] is not None else None
    candidate_hash = hashlib.sha256(candidate).hexdigest() if candidate is not None else None
    configuration_digest = digest({"compiler": COMPILER_CONTRACT, "sources": sources, "candidate": candidate_hash})
    projections = {}
    for name, node in nodes.items():
        if any(not item["services"] for item in node["projects"].values()):
            raise ConfigurationInputError(f"instance.json.nodes.{name}.projects:空项目")
        node["projects"] = [node["projects"][key] for key in sorted(node["projects"])]
        node.update(instance=instance["instance"], run_ref=instance["run_ref"])
        projections[name] = {"schema": NODE_PLAN_SCHEMA, "configuration_digest": configuration_digest,
                             "node_digest": digest(node), "node": node}
    embedding = models["knowledge_embedding"]
    if candidate is not None:
        owner = models["services"][embedding["service_ref"]]["owner"]
        expected = embedding_components(candidate, external_image=owner.get("image"))
        if any(embedding[key] != value for key, value in expected.items()):
            raise ConfigurationInputError("models.json.knowledge_embedding:与候选锁不符")
    from app.infrastructure.model_registration import describe_registered_model, profiles_for_installation
    _validate_registration_services(models["services"])
    profiles = profiles_for_installation(settings)
    identity = runtime_identity(
        settings, plugins, instance["workbench"], platform, profiles=profiles, instance_ref=instance["instance"]
    )
    if identity["knowledge"] is not None and (identity["knowledge"]["embedding"] is None) != (embedding is None):
        raise ConfigurationInputError("models.json.knowledge_embedding:工作台知识服务与嵌入绑定必须同时配置")
    chat_refs = tuple(describe_registered_model(p).model_ref for p in profiles)
    chat_resources = iter(p.resource_ref for p in profiles)
    capacities: dict[str, ConfigurationObject] = {}
    capacity_resources: dict[str, str] = {}
    for binding in models["bindings"]:
        svc = models["services"][binding["service_ref"]]
        cap = models["capacities"][svc["capacity_ref"]]
        if binding["purpose"] == "chat":
            resource = next(chat_resources)
        elif binding["purpose"] == "ocr" and vision_transport(binding["adapter"]):
            resource = model_resource_ref(binding["access"]["endpoint"], cap["resource_identity"])
        else:
            continue
        if cap["slots"] > 1 and not cap["lock_directory"]:
            raise ConfigurationInputError("models.json.capacities:多槽资源缺少共享锁目录")
        item = {"capacity_ref": svc["capacity_ref"], "slots": cap["slots"], "directory": cap["lock_directory"]}
        if capacity_resources.setdefault(svc["capacity_ref"], resource) != resource:
            raise ConfigurationInputError("models.json.capacities:同一受管容量不能分散到不同的调用端锁")
        if resource in capacities and item != capacities[resource]:
            raise ConfigurationInputError("models.json.capacities:同一实际资源存在不同准入规则")
        capacities[resource] = item
    relay = None
    if "relay" in models:
        from deploy.control_plane.model_transport import render_relay, validate_relay
        validate_relay(models["relay"], models["services"])
        relay = render_relay(models["relay"])
    catalog = compile_model_catalog(models, configuration_digest, chat_refs)
    return {"configuration_digest": configuration_digest, "nodes": projections, "environment": settings,
            "sources": sources, "catalog": catalog.model_dump(mode="json"), "platform": platform,
            "capacities": capacities, "relay": relay, "runtime_identity": identity,
            "candidate_sha": "sha256:" + candidate_hash if candidate_hash else None,
            "plugins": plugins, "workbench": instance["workbench"], "profile": instance["profile"]}


def workbench_identity(
    document: ConfigurationObject, platform: str, instance_ref: str | None = None
) -> ConfigurationObject:
    dto: WorkbenchInstallation | OciWorkbenchConfiguration
    if platform == "native":
        from app.composition.workbench.installation import WorkbenchInstallation
        dto = WorkbenchInstallation.model_validate(document)
        if instance_ref and dto.application_instance_resources.instance_id != instance_ref:
            raise ConfigurationInputError("instance.json.workbench:原生实例身份不匹配")
    else:
        from app.composition.workbench.oci_configuration import OciWorkbenchConfiguration
        dto = OciWorkbenchConfiguration.model_validate(document)
        if instance_ref and dto.storage_instance_id != instance_ref:
            raise ConfigurationInputError("instance.json.workbench:OCI 实例身份不匹配")
    endpoints = dto.knowledge_service_endpoints
    return {"workbench": dto.model_dump(mode="json"), "embedding": endpoints.tei_url if endpoints else None}


def runtime_identity(
    env: ConfigurationObject,
    plugins: ConfigurationObject,
    workbench: ConfigurationObject | None,
    platform: str,
    *,
    profiles: tuple[CompiledModelProviderProfile, ...] | None = None,
    instance_ref: str | None = None,
) -> ConfigurationObject:
    """使用实际聊天、OCR 和知识工作台的配置加载器；不读取凭据也不向模型发送请求。"""
    from agent_contracts.runtime.model_configuration import initial_model_generations
    from app.infrastructure.model_registration import describe_registered_model, profiles_for_installation
    from app.infrastructure.plugins.configuration import parse_plugin_deployments
    from internal_plugins.ocr.provider import deployment_configuration
    from model_gateway.providers.contracts import GenerationProfileCompiler

    if profiles is None:
        profiles = profiles_for_installation(env)
    chat = []
    for profile in profiles:
        snapshots = [profile.model_config_ref]
        if isinstance(profile, GenerationProfileCompiler):
            snapshots = [profile.bind_generation(g).model_config_ref
                         for g in initial_model_generations(profile.context_length, profile.capabilities)]
        chat.append({"model_ref": describe_registered_model(profile).model_ref, "snapshots": snapshots,
                     "resource": getattr(profile, "resource_ref", None)})
    ocr, other = {}, {}
    for record in parse_plugin_deployments(plugins):
        if record.plugin_id == "ocr":
            configured = deployment_configuration(record.runtime_configuration(enabled=False))
            ocr = {
                "implementation": record.implementation_ref,
                "credentials": loads_strict_json(record.credential_refs_json),
                "models": [item.identity().model_dump(mode="json") for item in configured.models],
            }
        else:
            other[record.plugin_id] = [
                record.implementation_ref,
                record.configuration_json,
                record.credential_refs_json,
            ]
    credentials = [env.get(PREFIX + "CREDENTIAL_FILE", "")] if profiles else []
    extra = env.get(PREFIX + "ADDITIONAL_MODELS")
    if extra:
        extra_models = loads_strict_json(extra)
        if not isinstance(extra_models, list) or any(not isinstance(item, dict) for item in extra_models):
            raise ConfigurationInputError("附加模型须为对象列表")
        credentials.extend(item.get("credential_file", "") for item in extra_models)
    admission = int(env.get(PREFIX + "MAX_CONCURRENCY", "1")), env.get(LOCK_ENV, "")
    if not 1 <= admission[0] <= MAX_MODEL_RESOURCE_SLOTS:
        raise ConfigurationInputError("models.json.capacity:并发越界")
    knowledge = None
    if workbench is not None:
        knowledge = workbench_identity(workbench, platform, instance_ref)
    return {"chat": chat, "chat_credentials": credentials, "admission": list(admission), "ocr": ocr,
            "plugins": other, "knowledge": knowledge,
            "settings": {k: v for k, v in env.items() if k not in MODEL_ENV}}
