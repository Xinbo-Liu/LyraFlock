"""在管理员授权范围内合并部署目录、最近协议回执和数据库当前策略。"""

import re
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path

from agent_contracts.deployment.instance_spec import ConfigurationObject
from agent_contracts.deployment.runtime_layout import (
    MODEL_CATALOG_FILENAME,
    MODEL_CHECKS_FILENAME,
    MODEL_GENERATION_FILENAME,
)
from agent_contracts.foundation.strict_json import loads_strict_json
from app.application.plugins.configuration_policy import PluginConfigurationNotFound
from app.schemas.model_catalog import DeploymentModelCatalog, ModelProtocolCheck
from app.schemas.model_configuration import ChatModelDirectory
from business_workbench.ports import WorkbenchConversationPort
from host_filesystem.model_projection import model_projection_matches, read_model_projection
from internal_plugins.ocr.models import OcrPluginConfiguration
from runtime_control.model_switch import MODEL_DRAIN_FILENAME


def _read(path: Path) -> ConfigurationObject:
    raw = read_model_projection(path, maximum=256 * 1024)
    doc = loads_strict_json(raw.decode("utf-8"))
    if not isinstance(doc, dict):
        raise ValueError("model_catalog_document_invalid")
    return doc


async def with_deployment(directory: ChatModelDirectory, plugin_file: Path | None,
                          conversations: WorkbenchConversationPort) -> ChatModelDirectory:
    """投影缺失仅影响展示；当前策略读取保留其权威存储的错误语义。"""
    def unavailable(status: str) -> ChatModelDirectory:
        return directory.model_copy(update={"deployment": None, "deployment_status": status,
            "deployment_checks_status": "not_checked" if status == "not_deployed" else "unavailable"})

    if plugin_file is None:
        return unavailable("not_deployed")
    catalog_file = plugin_file.with_name(MODEL_CATALOG_FILENAME)
    try:
        catalog_raw = read_model_projection(catalog_file, maximum=256 * 1024)
        catalog = DeploymentModelCatalog.model_validate(loads_strict_json(catalog_raw.decode("utf-8")))
    except FileNotFoundError:
        try:
            plugin_file.with_name(MODEL_GENERATION_FILENAME).lstat()
        except FileNotFoundError:
            return unavailable("not_deployed")
        except OSError:
            pass
        return unavailable("unavailable")
    except (OSError, ValueError):
        return unavailable("unavailable")
    checks: Mapping[str, ModelProtocolCheck] = {}
    checks_status = "stale"
    try:
        observation = _read(plugin_file.with_name(MODEL_CHECKS_FILENAME))
        digest = observation.get("configuration_digest")
        if (set(observation) != {"configuration_digest", "checks"} or not isinstance(observation["checks"], dict)
                or not isinstance(digest, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", digest) is None):
            raise ValueError
        if digest == catalog.configuration_digest:
            binding_refs = {use.binding_ref for service in catalog.services for use in service.bindings}
            if set(observation["checks"]) - binding_refs:
                raise ValueError
            checks = {k: ModelProtocolCheck.model_validate(v) for k, v in observation["checks"].items()}
            checks_status = "available" if set(checks) == binding_refs else "unavailable"
    except FileNotFoundError:
        checks_status = "not_checked"
    except (OSError, ValueError):
        checks_status = "unavailable"
    try:
        selected = _read(plugin_file.with_name(MODEL_GENERATION_FILENAME))
        if not model_projection_matches(selected, catalog_raw, catalog.configuration_digest):
            return unavailable("stale")
    except FileNotFoundError:
        return unavailable("unprepared")
    except (OSError, ValueError):
        return unavailable("unavailable")
    try:
        plugin_file.with_name(MODEL_DRAIN_FILENAME).lstat()
    except FileNotFoundError:
        pass
    except OSError:
        checks, checks_status = {}, "unavailable"
    else:
        checks, checks_status = {}, "unavailable"
    registered = {m.model_ref for m in directory.models}
    managed = {m.model_ref for m in directory.models if m.managed}
    ocr = None
    if conversations.plugin_configuration and any(b.purpose == "ocr" for s in catalog.services for b in s.bindings):
        with suppress(PluginConfigurationNotFound):
            ocr = await conversations.plugin_configuration.current("ocr")
    services = []
    for svc in catalog.services:
        bindings = []
        for use in svc.bindings:
            enabled, revision = None, None
            if use.purpose == "chat":
                if use.policy_ref in registered:
                    enabled = use.policy_ref == directory.active_model_ref
                if use.policy_ref in managed and conversations.model_configuration:
                    revision = (await conversations.model_configuration.current(use.policy_ref)).revision
            elif use.purpose == "ocr" and ocr and isinstance(ocr.configuration, OcrPluginConfiguration):
                revision = ocr.revision
                policy = next((item for item in ocr.configuration.models if item.model_ref == use.policy_ref), None)
                if policy is not None:
                    enabled = ocr.configuration.enabled and policy.enabled
            bindings.append(use.model_copy(update={"policy_enabled": enabled, "policy_revision": revision,
                                                  "latest_check": checks.get(use.binding_ref)}))
        services.append(svc.model_copy(update={"bindings": tuple(bindings)}))
    return directory.model_copy(update={
        "deployment": catalog.model_copy(update={"services": tuple(services)}), "deployment_status": "available",
        "deployment_checks_status": checks_status,
    })
