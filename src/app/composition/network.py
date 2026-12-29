"""把各配置所有者的纯解析结果汇总为网络事实；不装配应用或创建网络资源。"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from agent_contracts.deployment.configuration import deployment_secret_bindings_by_field
from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.plugins.models import PluginNetworkProjectionPort
from agent_contracts.runtime.network import network_component
from app.composition.paths import freeze_runtime_local_paths
from app.infrastructure.model_registration import (
    MODEL_PROVIDER_USE_CASES,
    compile_model_bindings,
    model_provider_setting_bindings,
    registered_model_bindings,
)
from app.settings.config import RuntimeSettingsSnapshot, Settings, config_environment_name, config_is_local_path
from host_filesystem.file_identity import same_file_snapshot_v1
from model_gateway.providers.contracts import GenerationProfileCompiler


class NetworkConfigurationProjection:
    """持有同次 Settings 快照及人工定位信息；所有组件只贡献自己负责的非秘密字段。"""

    def __init__(self, snapshot: RuntimeSettingsSnapshot[Settings], root: Path) -> None:
        """冻结相对路径；构造阶段不读取附加文件或访问上游。"""
        self.snapshot = snapshot
        self.settings = freeze_runtime_local_paths(snapshot.settings, application_root=root)
        self.root = root
        self.locations: dict[str, str] = {}
        self.plugin_file_snapshot: os.stat_result | None = None

    def sources(self, fields: tuple[str, ...]) -> dict[str, object]:
        """保留默认/环境/文件来源；绝对路径放在人工定位旁路中。"""
        result: dict[str, object] = {}
        for name in fields:
            source: dict[str, object] = {"kind": self.snapshot.sources[name], "key": config_environment_name(name)}
            reference = self.snapshot.source_references.get(name)
            if reference:
                source["key"] = deployment_secret_bindings_by_field()[name].runtime_environment_name
                self.locations[name] = reference
                source["location_ref"] = name
            if config_is_local_path(name) and (value := getattr(self.settings, name)):
                self.locations[name] = str(value)
                source["location_ref"] = name
            result[name] = source
        return result

    def settings_component(self, reference: str, direction: str, fields: tuple[str, ...]) -> dict[str, Any]:
        """展示明确登记的网络字段；不通过字段名猜测秘密或输出完整 Settings。"""
        sources = self.sources(fields)
        values = {name: ({"location_ref": name} if config_is_local_path(name) and getattr(self.settings, name)
                         else getattr(self.settings, name)) for name in fields}
        return network_component(reference, direction, values, sources=sources)

    def application(self) -> list[dict[str, Any]]:
        """返回工作台的监听地址、端口、协议和会话认证方式。"""
        ingress = self.settings_component("application", "inbound", ("bind_host", "port"))
        ingress["values"].update(protocol="http", authentication="session")
        return [ingress]

    def models(self) -> list[dict[str, Any]]:
        """沿现有用途及 provider 注册表编译；不调用工厂或读取模型凭据。"""
        result = []
        for use_case, spec in MODEL_PROVIDER_USE_CASES.items():
            bindings = model_provider_setting_bindings(spec.projection_namespace)
            try:
                plans = compile_model_bindings(registered_model_bindings(self.settings), read_credentials=False)
            except ValueError:
                attempted = tuple(binding.settings_field for binding in bindings)
                if self.settings.model_gateway_additional_models:
                    attempted += ("model_gateway_additional_models",)
                result.append({**network_component(f"model.{use_case.value}", "outbound", {}, state="invalid",
                    sources=self.sources(attempted)), "reason": "model_configuration_invalid"})
                continue
            fields = tuple(binding.settings_field for binding in bindings if binding.provider_field in {
                "provider_ref", "provider_options", "credential", "timeout_seconds"})
            for index, plan in enumerate(plans):
                component = f"model.{use_case.value}" if index == 0 else f"model.{use_case.value}.{index + 1}"
                item = network_component(component, "outbound", {},
                    sources=self.sources(fields if index == 0 else ("model_gateway_additional_models",)))
                item["values"]["provider_ref"] = plan.settings.provider_ref
                if not plan.provider_enabled:
                    item["state"] = "disabled"
                elif plan.registration is None or plan.registration.network_projection is None:
                    item["state"] = "unknown"
                    item["reason"] = "network_projection_unavailable"
                else:
                    assert plan.compiled_profile is not None
                    if isinstance(plan.compiled_profile, GenerationProfileCompiler):
                        item["values"]["call_budget_source"] = "task_snapshot"
                        for binding in bindings:
                            if binding.provider_field == "timeout_seconds":
                                item["sources"].pop(binding.settings_field, None)
                    item["values"]["targets"] = [endpoint.document() for endpoint in
                        plan.registration.network_projection(plan.compiled_profile)]
                result.append(item)
        return result

    def plugins(self) -> list[dict[str, Any]]:
        """读取一次受管配置，按插件注册表调用各提供方的纯网络投影；不解析凭据。"""
        from app.composition.plugins import registered_plugin_providers
        from app.infrastructure.plugins.configuration import PluginDeploymentStore

        source = self.sources(("plugin_configuration_file",))
        path = self.settings.plugin_configuration_file
        if not path:
            return [network_component("plugins", "outbound", {}, state="unconfigured", sources=source)]

        def no_credentials(_reference: str) -> str:
            """纯查询不能越过插件配置进入凭据解析或运行装配。"""
            raise ValueError("network_query_cannot_resolve_credentials")

        providers = {provider.implementation_ref: provider for provider in registered_plugin_providers(no_credentials)}
        try:
            store = PluginDeploymentStore(Path(path))
            before = Path(path).stat(follow_symlinks=False)
            configurations = store.load()
            after = Path(path).stat(follow_symlinks=False)
            if not same_file_snapshot_v1(before, after):
                raise ValueError("plugin_configuration_changed")
            self.plugin_file_snapshot = after
        except (OSError, ValueError):
            return [dict(network_component("plugins", "outbound", {}, state="unknown", sources=source),
                         reason="plugin_configuration_unavailable")]
        result = []
        for configuration in configurations:
            item = network_component(f"plugin.{configuration.plugin_id}", "outbound", {
                "plugin_id": configuration.plugin_id, "implementation_ref": configuration.implementation_ref,
                "deployment_revision": configuration.revision,
            }, state="configured", sources={name: {
                **value, "field": f"plugins[plugin_id={configuration.plugin_id}].configuration"}
                for name, value in source.items() if isinstance(value, dict)})
            references = loads_strict_json(configuration.credential_refs_json)
            if isinstance(references, dict):
                item["values"]["credential_locations"] = {}
                for name, reference in references.items():
                    key = item["ref"] + ".credential." + name
                    self.locations[key] = str(store.credential_path(reference))
                    item["values"]["credential_locations"][name] = {"location_ref": key}
            provider = providers.get(configuration.implementation_ref)
            if not isinstance(provider, PluginNetworkProjectionPort):
                item["reason"] = "network_projection_unavailable"
                item["state"] = "unknown"
            else:
                try:
                    endpoints = provider.network_endpoints(configuration.runtime_configuration(enabled=False))
                    item["values"]["targets"] = [endpoint.document() for endpoint in endpoints]
                except ValueError:
                    item["reason"] = "plugin_configuration_invalid"
                    item["state"] = "invalid"
            result.append(item)
        return result or [network_component("plugins", "outbound", {}, state="unconfigured", sources=source)]

    def databases(self) -> list[dict[str, Any]]:
        """由 PostgreSQL Secret 解析器提供公开连接参数；密码不进入结果或异常文本。"""
        from app.infrastructure.postgres.contracts import (
            POSTGRES_CONNECT_TIMEOUT_SECONDS,
            POSTGRES_POOL_TIMEOUT_SECONDS,
        )
        from app.infrastructure.postgres.credentials import load_postgres_profile

        result = []
        for name in ("conversation_postgres_secret_file",):
            item = network_component("postgres." + name.removesuffix("_postgres_secret_file"), "outbound", {},
                                     sources=self.sources((name,)))
            path = getattr(self.settings, name)
            if not path:
                item["state"] = "unconfigured"
            else:
                try:
                    profile = load_postgres_profile(Path(path))
                    item["values"] = {"host": profile.host, "hostaddr": profile.hostaddr, "port": profile.port,
                        "protocol": "postgresql", "database": profile.dbname, "user": profile.user,
                        "tls_verification": profile.sslmode,
                        "connect_timeout_seconds": POSTGRES_CONNECT_TIMEOUT_SECONDS,
                        "pool_timeout_seconds": POSTGRES_POOL_TIMEOUT_SECONDS}
                    if profile.sslrootcert:
                        key = item["ref"] + ".ca"
                        self.locations[key] = profile.sslrootcert
                        item["values"]["ca_file"] = {"location_ref": key}
                except (OSError, ValueError):
                    item.update(state="unknown", reason="postgres_profile_unavailable")
            result.append(item)
        return result
