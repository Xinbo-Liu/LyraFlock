"""完整目录在资源发布前满足实际控制响应和实例模型输入预算。"""

import asyncio
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.plugins.management import (
    PLUGIN_CONTROL_RESPONSE_MAX_BYTES,
    PluginControlError,
    encode_plugin_control_success,
)
from agent_contracts.plugins.models import PluginConfiguration, PluginToolContribution
from agent_contracts.plugins.runtime_catalog import PluginRuntimeCatalogSnapshot
from agent_contracts.runtime.model_configuration import OLLAMA_NATIVE_HTTP_PROVIDER_REF, VLLM_CHAT_HTTP_PROVIDER_REF
from agent_contracts.runtime.tool_catalog import ToolParameterValidation
from app.application.auth.catalog import AuthorizationCatalogState
from app.application.plugins.manager import PluginUnavailable
from app.application.plugins.snapshots import RoundPluginCatalog
from app.application.tasks.authorization import TaskKnowledgeAuthorization
from app.application.tasks.tools import TaskToolBindings
from app.composition.plugins import ApplicationPluginRuntime
from app.composition.settings_plan import project_application_runtime_plan
from app.composition.tool_catalog import builtin_tool_specs
from app.infrastructure.plugins.control import PluginControlServer
from tests.plugin_test_support import Provider, Runtime, configuration
from tests.settings_test_support import build_test_settings


def _contribution(plugin_id: str, padding: int, *, index: int = 0,
                  model_callable: bool = True) -> PluginToolContribution:
    """生成结构简单但有真实字节成本的合法工具合同，不模拟容量校验。"""
    original = Runtime(configuration(plugin_id=plugin_id)).contributions[0]
    reference = f"{plugin_id}.query{index}"
    spec = replace(original.spec, tool_ref=reference,
        parameters_json=dumps_canonical_json({"type": "object", "description": "x" * padding}),
        parameter_validation=ToolParameterValidation(mode="isolated", schema_bytes=524288),
        operations=(replace(original.spec.operations[0], authorization_ref=reference),))
    return replace(original, spec=spec, model_callable=model_callable)


class _CatalogProvider(Provider):
    """只控制资源交付顺序，目录和预算仍由真实管理器及组合根判断。"""

    def __init__(self, catalogs: dict[str, tuple[PluginToolContribution, ...]], *, simultaneous: int = 1) -> None:
        super().__init__()
        self.catalogs, self.simultaneous = catalogs, simultaneous
        self.opened = asyncio.Event()

    async def open(self, candidate: PluginConfiguration) -> Runtime:
        runtime = Runtime(candidate)
        runtime.contributions = self.catalogs[candidate.plugin_id]
        self.resources.append(runtime)
        if len(self.resources) >= self.simultaneous:
            self.opened.set()
        await self.opened.wait()
        return runtime


def _application(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                 provider: _CatalogProvider, *, model_provider_ref: str = VLLM_CHAT_HTTP_PROVIDER_REF,
                 ) -> ApplicationPluginRuntime:
    """由 Settings 的非默认额度构造实例，覆盖正式计划到发布预算的投影。"""
    settings = build_test_settings(conversation_postgres_secret_file=str(tmp_path / "core-profile.json"),
        storage_backup_key_file=str(tmp_path / "backup.key"), task_input_limit_bytes=65536)
    plan = project_application_runtime_plan(settings, runtime_root=tmp_path)
    authorization = AuthorizationCatalogState(base_plugin_specs={
        identity: tuple(item.spec for item in items) for identity, items in provider.catalogs.items()})
    monkeypatch.setattr("app.composition.plugins.registered_plugin_providers", lambda *_args, **_kwargs: (provider,))
    monkeypatch.setattr("app.application.tools.catalog.prepare_schema", AsyncMock())
    application = ApplicationPluginRuntime(
        str(tmp_path / "plugins.json"),
        tmp_path,
        authorization,
        storage_generation="generation_catalog",
        runtime_limits=plan.runtime_configuration.limits,
        model_provider_refs=(model_provider_ref,) if model_provider_ref else (),
    )
    application.control_root.mkdir(mode=0o700, parents=True)
    return application


def test_control_response_budget_includes_envelope_and_closing_newline() -> None:
    """文档本身未超限仍可能无法发送；恰好等于完整帧上限才可交付。"""
    prefix = len(encode_plugin_control_success(""))
    result = "x" * (PLUGIN_CONTROL_RESPONSE_MAX_BYTES - prefix)
    assert len(encode_plugin_control_success(result)) == PLUGIN_CONTROL_RESPONSE_MAX_BYTES
    assert len(dumps_canonical_json(result + "x").encode()) < PLUGIN_CONTROL_RESPONSE_MAX_BYTES
    with pytest.raises(PluginControlError, match="plugin_control_result_too_large"):
        encode_plugin_control_success(result + "x")


def test_oversized_management_catalog_is_closed_before_ready(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """控制帧恰好可发送的合法目录，仍须在发布前计入宿主 CLI 外层字节。"""
    async def scenario() -> None:
        initial = tuple(_contribution("sample", 0, index=index, model_callable=False) for index in range(9))
        provider = _CatalogProvider({"sample": initial})
        application = _application(tmp_path, monkeypatch, provider)
        candidate = configuration()
        authorization = application.authorization_catalog.snapshot()
        snapshot = PluginRuntimeCatalogSnapshot("a" * 64, application.storage_generation,
            authorization.tool_catalog_version, authorization.tool_catalog_hash,
            authorization.supported_tool_refs, authorization.required_scope_refs, initial,
            (("sample", candidate.revision, candidate.revision),))
        remaining = PLUGIN_CONTROL_RESPONSE_MAX_BYTES - len(encode_plugin_control_success(snapshot.document()))
        padding, extra = divmod(remaining, len(initial))
        contributions = tuple(_contribution("sample", padding + (index < extra), index=index, model_callable=False)
                              for index in range(len(initial)))
        provider.catalogs["sample"] = contributions
        document = replace(snapshot, contributions=contributions).document()
        assert len(encode_plugin_control_success(document)) == PLUGIN_CONTROL_RESPONSE_MAX_BYTES
        await application.manager.start((candidate,))
        try:
            state, = application.manager.status()
            assert state["state"] == "failed" and state["error_code"] == "plugin_catalog_capacity_exceeded"
            assert state["active_revision"] is None and application.manager.snapshot() == ()
            assert provider.resources[0].closed
        finally:
            await application.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("model_callable", (True, False))
def test_model_definitions_include_builtins_and_use_actual_instance_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model_callable: bool,
) -> None:
    """内建工具与业务定义共享非默认额度；非模型工具只受管理目录预算约束。"""
    async def scenario() -> None:
        item = _contribution("sample", 60000, model_callable=model_callable)
        provider = _CatalogProvider({"sample": (item,)})
        application = _application(tmp_path, monkeypatch, provider)
        candidate = configuration()
        await application.manager.start((candidate,))
        try:
            state, = application.manager.status()
            if model_callable:
                assert state["state"] == "failed" and state["error_code"] == "plugin_model_definitions_too_large"
                assert provider.resources[0].closed and application.manager.snapshot() == ()
            else:
                assert state["state"] == "ready" and application.manager.snapshot() == (item,)
                assert application.store is not None
                server = PluginControlServer(application.manager, application.store,
                    runtime_root=application.control_root, instance_id="d" * 64,
                    storage_generation=application.storage_generation,
                    authorization_catalog=application.authorization_catalog.snapshot)
                catalog = server._catalog()
                assert catalog.configuration_revisions == (("sample", candidate.revision, candidate.revision),)
                assert encode_plugin_control_success(catalog.document()).endswith(b"\n")
        finally:
            await application.aclose()
    asyncio.run(scenario())


def test_concurrent_publication_counts_resources_with_closed_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """并发候选共享聚合锁；已保存策略的关闸也不能释放仍持有的目录容量。"""
    async def scenario() -> None:
        provider = _CatalogProvider({identity: (_contribution(identity, 40000),)
                                    for identity in ("first", "second")}, simultaneous=2)
        application = _application(tmp_path, monkeypatch, provider)
        manager = application.manager
        await manager.start(tuple(configuration(plugin_id=identity, enabled=False) for identity in provider.catalogs))
        operations = tuple(manager.submit("enable", configuration(plugin_id=identity))
                           for identity in provider.catalogs)
        await asyncio.gather(*(manager.wait(operation.operation_id) for operation in operations))
        try:
            completed = [manager.operation(operation.operation_id) for operation in operations]
            active, = (operation for operation in completed if operation.state == "completed")
            failed, = (operation for operation in completed if operation.state == "failed")
            assert failed.error_code == "plugin_model_definitions_too_large"
            assert tuple(item.plugin_id for item in manager.snapshot()) == (active.plugin_id,)
            definitions = [asdict(spec.model_definition()) for spec in
                (*builtin_tool_specs(), *[item.spec for item in manager.snapshot()])]
            assert len(dumps_canonical_json(definitions).encode()) <= 65536
            manager.invalidate_admission(active.plugin_id)
            assert manager.snapshot() == ()
            retry = manager.submit("enable", configuration(plugin_id=failed.plugin_id))
            rejected = await manager.wait(retry.operation_id)
            assert rejected.state == "failed" and rejected.error_code == "plugin_model_definitions_too_large"
            assert not next(resource for resource in provider.resources
                            if resource.manifest.plugin_id == active.plugin_id).closed
        finally:
            await application.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize(("provider_ref", "constrained", "model_callable", "expected"), [
    (OLLAMA_NATIVE_HTTP_PROVIDER_REF, False, True, None),
    (OLLAMA_NATIVE_HTTP_PROVIDER_REF, True, True, "plugin_model_tool_schema_unsupported"),
    (VLLM_CHAT_HTTP_PROVIDER_REF, True, True, None),
    ("", False, True, "plugin_model_tool_schema_unavailable"),
    (OLLAMA_NATIVE_HTTP_PROVIDER_REF, True, False, None),
])
def test_external_tools_require_the_configured_model_format_before_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider_ref: str, constrained: bool,
    model_callable: bool, expected: str | None,
) -> None:
    """同一合法远端约束按实际模型协议准入；失败关闭新资源，不发布被删改的替代合同。"""
    async def scenario() -> None:
        item = _contribution("sample", 0, model_callable=model_callable)
        schema = {"type": "object", "properties": {"n": {"type": "integer", **({"minimum": 1} if constrained else {})}}}
        item = replace(item, spec=replace(item.spec, parameters_json=dumps_canonical_json(schema)))
        original = item.document()
        provider = _CatalogProvider({"sample": (item,)})
        application = _application(tmp_path, monkeypatch, provider, model_provider_ref=provider_ref)
        await application.manager.start((configuration(),))
        try:
            status, = application.manager.status()
            assert item.document() == original
            if expected is None:
                assert status["state"] == "ready" and application.manager.snapshot() == (item,)
            else:
                assert status["state"] == "failed" and status["error_code"] == expected
                assert status["active_revision"] is None and application.manager.snapshot() == ()
                assert provider.resources[0].closed
            if model_callable:
                original_round = RoundPluginCatalog(
                    (*TaskToolBindings(()).catalog.specs, item.spec), (item,),
                ).encode()
                bindings = TaskToolBindings((), plugins=application.manager,
                    plugin_tool_factory=application.task_factory(TaskKnowledgeAuthorization(None)))
                if expected is None:
                    assert bindings.for_round(original_round).catalog.get(item.spec.tool_ref) == item.spec
                else:
                    with pytest.raises(PluginUnavailable, match=expected):
                        bindings.for_round(original_round)
        finally:
            await application.aclose()
    asyncio.run(scenario())
