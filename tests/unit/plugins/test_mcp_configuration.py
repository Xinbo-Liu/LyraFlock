"""MCP 部署与实例策略交集的真实入口，覆盖越权、身份及零副作用边界。"""

import asyncio
import json
import os
import socket
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.plugins.management import PLUGIN_MANAGEMENT_SCHEMA, PluginProbeOperation
from agent_contracts.plugins.models import PluginDeploymentBinding
from agent_runtime.state import RuntimeLimits
from app.application.auth.catalog import AuthorizationCatalogState
from app.application.plugins.configuration import (
    PluginConfigurationService,
)
from app.application.plugins.configuration_policy import (
    PluginConfigurationConflict,
    PluginConfigurationInvalid,
)
from app.composition.plugins import ApplicationPluginRuntime
from app.infrastructure.plugins.configuration import (
    PluginDeploymentStore,
    atomic_plugin_deployment,
)
from app.infrastructure.plugins.control import PluginControlServer
from app.infrastructure.plugins.mcp.configuration import (
    MCP_IMPLEMENTATION_REF,
    compose_mcp_configuration,
    initial_mcp_policy,
    mcp_admission_projection,
    mcp_declared_permissions,
    parse_mcp_deployment,
    parse_mcp_effective_profile,
)
from app.infrastructure.plugins.mcp.credentials import resolve_headers
from app.infrastructure.plugins.mcp.profile import McpPluginError
from app.schemas.mcp_configuration import (
    McpAuthProfile,
    McpHeaderTemplate,
    McpPluginConfiguration,
    McpPolicyInvalid,
    McpProbeConfiguration,
    mcp_scalar_identity,
)
from app.schemas.plugin_configuration import (
    PluginActivationConfiguration,
    PluginConfiguration,
    PluginProbeRequest,
)
from tests.plugin_test_support import MemoryPluginPolicies


def _binding() -> PluginDeploymentBinding:
    """合成目标共享主机，但两个路径的认证权限不能混用。"""
    return PluginDeploymentBinding("research", MCP_IMPLEMENTATION_REF, dumps_canonical_json({
        "profile_version": 2, "binding_identity": "research_reader",
        "admission": {
            "targets": [
                {"target_id": "primary", "host": "mcp.example.com", "path": "/mcp",
                 "query_parameters": {"api_version": {"enum": ["v1"]}}},
                {"target_id": "archive", "host": "mcp.example.com", "path": "/archive"},
            ],
            "auth_profiles": {"reader": {
                "authentication_subject": "research_account", "allowed_target_ids": ["primary"],
                "credential_slots": {"access": "read_access"}, "allowed_headers": ["Authorization"],
            }},
            "permissions": {"research.read": {
                "remote_tools": ["read_records", "list_records"], "required_scopes": ["research.read"],
                "constraints": [{"pointer": "/format", "allowed_values": ["book", "memo"]}],
            }},
        },
    }), dumps_canonical_json({"read_access": "synthetic-read-access", "unselected": "unselected-secret"}))


def _connection(**changes: object) -> dict[str, object]:
    """普通配置中只放逻辑占位符，不提供任何秘密文件。"""
    return {"endpoint": "https://mcp.example.com/mcp", "auth_profile": "reader",
            "query_parameters": {"api_version": "v1"},
            "headers": [{"name": "Authorization", "value_template": "Bearer ${credential:access}"}], **changes}


def _policy(**changes: object) -> McpPluginConfiguration:
    """通过正式模型解析编辑提交，不绕过模型验证。"""
    return McpPluginConfiguration.model_validate({
        "admission_profile_ref": "research", "enabled": True, "connection": _connection(),
        "tools": [{"remote_name": "read_records", "authorization_ref": "research.read"}], **changes,
    })


def test_mcp_cannot_claim_builtin_web_identity_permissions_or_tool_name() -> None:
    """即使未部署网页服务，也不能借 MCP 别名改变联网授权及历史结果的身份。"""
    binding = _binding()
    with pytest.raises(ValueError, match="保留身份"):
        parse_mcp_deployment(replace(binding, plugin_id="lyra_web"))
    document = json.loads(binding.configuration_json)
    permissions = document["admission"]["permissions"]
    permissions["web.search"] = permissions.pop("research.read")
    with pytest.raises(ValueError, match="保留权限"):
        parse_mcp_deployment(replace(binding, configuration_json=dumps_canonical_json(document)))
    with pytest.raises(McpPolicyInvalid, match="保留给网页检索"):
        compose_mcp_configuration(binding, _policy(tools=[{
            "remote_name": "read_records", "authorization_ref": "research.read", "local_ref": "web.search",
        }]))


def test_probe_contract_only_accepts_connection_and_preserves_saved_policy() -> None:
    """网页与 CLI 的探测都不能携带启用策略；共享用例校验准入与 CAS，且不写入配置。"""
    async def scenario() -> None:
        saved = _policy()
        store = MemoryPluginPolicies({"research": saved})
        binding = _binding()
        admissions = mcp_admission_projection(binding)
        submitted: list[PluginConfiguration] = []

        def submit(plugin: str, policy: PluginConfiguration, revision: int,
                   operation: str, actor: str) -> PluginProbeOperation:
            """只替换网络受理端，保留正式模型、组合校验和实例策略存储。"""
            submitted.append(policy)
            return PluginProbeOperation(operation, plugin, "a" * 64, revision, actor, datetime.now(UTC).isoformat())

        def validate(plugin: str, policy: PluginConfiguration) -> None:
            """保持正式校验回调的联合类型入口与无返回值契约。"""
            assert plugin == "research" and isinstance(policy, McpPluginConfiguration)
            compose_mcp_configuration(binding, policy)

        service = PluginConfigurationService(store, mcp_admission=lambda _: admissions,
            validate=validate, submit_probe=submit)
        draft = McpProbeConfiguration.model_validate({"connection": _connection()})
        receipt = await service.submit_probe("research", draft, expected_revision=1,
            operation_id="probe_connection", requested_by="administrator")
        assert receipt.policy_revision == 1 and len(submitted) == 1
        policy = submitted[0]
        assert isinstance(policy, McpPluginConfiguration) and not policy.enabled and not policy.tools
        assert policy.result == admissions.result
        assert (await service.current("research")).configuration == saved
        with pytest.raises(PluginConfigurationConflict):
            await service.submit_probe("research", draft, expected_revision=2,
                operation_id="probe_conflict", requested_by="administrator")
        assert len(submitted) == 1
        for field, value in (("enabled", True), ("tools", []), ("display_name", "ignored")):
            with pytest.raises(ValidationError):
                PluginProbeRequest.model_validate({"expected_revision": 1, "operation_id": "probe_invalid",
                    "configuration": {**draft.model_dump(), field: value}})

    asyncio.run(scenario())


def test_missing_authentication_retains_public_field_reason_without_input_values() -> None:
    """结构合法但认证不完整时，组合层提供可定位原因；补齐原批准头后同组工具通过。"""
    with pytest.raises(McpPolicyInvalid) as failure:
        compose_mcp_configuration(_binding(), _policy(connection=_connection(headers=[])))
    assert failure.value.field == "connection.headers"
    assert "不允许匿名连接" in str(failure.value)
    assert "synthetic-read-access" not in str(failure.value)
    assert compose_mcp_configuration(_binding(), _policy()).enabled


@pytest.mark.parametrize("headers", [
    [{"name": "Authorization", "value_template": "Bearer ${credential:unknown}"}],
    [{"name": "X-API-Key", "value_template": "${credential:access}"}],
    [{"name": "Authorization", "value_template": "${credential:access}"},
     {"name": "authorization", "value_template": "${credential:access}"}],
])
def test_authentication_presets_cannot_expand_profile_permissions(headers: list[dict[str, str]]) -> None:
    """预设是部署批准选择，不能从其他档案借用槽、请求头或重复字段。"""
    raw = json.loads(_binding().configuration_json)["admission"]["auth_profiles"]["reader"]
    raw["default_headers"] = headers
    with pytest.raises(ValueError, match="默认认证头"):
        McpAuthProfile.model_validate(raw)


def test_permission_dependencies_reject_cycles_and_include_transitive_scopes() -> None:
    """传递依赖与 Scope 使用同一完整闭包，不接受权限循环。"""
    binding = _binding()
    raw = json.loads(binding.configuration_json)
    permissions = raw["admission"]["permissions"]
    permissions["research.read"]["required_authorization_refs"] = ["research.parent"]
    permissions["research.parent"] = {"remote_tools": ["parent"], "required_scopes": ["parent.read"],
                                        "required_authorization_refs": ["research.root"]}
    permissions["research.root"] = {"remote_tools": ["root"], "required_scopes": ["root.read"]}
    changed = replace(binding, configuration_json=dumps_canonical_json(raw))
    assert mcp_declared_permissions(changed)["research.read"] == ("parent.read", "research.read", "root.read")
    without_root = _policy(tools=[{"remote_name": "read_records", "authorization_ref": "research.read"},
                                  {"remote_name": "parent", "authorization_ref": "research.parent"}])
    with pytest.raises(McpPolicyInvalid, match="没有满足依赖"):
        compose_mcp_configuration(changed, without_root)
    permissions["research.root"]["required_authorization_refs"] = ["research.read"]
    with pytest.raises(ValueError, match="循环"):
        parse_mcp_deployment(replace(binding, configuration_json=dumps_canonical_json(raw)))


def test_configuration_compiles_without_network_or_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """权限支持集与纯编译不读秘密、不解析 DNS，归一结果移除未选择的准入项。"""
    def forbidden(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("pure configuration reached a resource boundary")

    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(PluginDeploymentStore, "resolve_credential", forbidden)
    binding, policy = _binding(), _policy()
    assert mcp_declared_permissions(binding) == {"research.read": ("research.read",)}
    configuration = compose_mcp_configuration(binding, policy)
    profile = parse_mcp_effective_profile(configuration)
    assert profile.endpoint == "https://mcp.example.com/mcp"
    assert profile.query_parameters == {"api_version": "v1"}
    assert profile.credential_slots == {"access": "read_access"}
    assert json.loads(configuration.credential_refs_json) == {"read_access": "synthetic-read-access"}
    assert profile.tools["read_records"].local_ref == "plugin.research.read_records"
    assert profile.tools["read_records"].constraints[0].allowed_values == ["book", "memo"]
    assert "archive" not in configuration.configuration_json and "unselected" not in configuration.credential_refs_json
    renamed = _policy(display_name="研究资料")
    assert compose_mcp_configuration(binding, renamed).revision == configuration.revision
    assert compose_mcp_configuration(binding, renamed).display_name == renamed.display_name


@pytest.mark.parametrize("connection", [
    _connection(endpoint="https://mcp.example.com/archive", query_parameters={}),
    _connection(endpoint="https://mcp.example.com/mcp?api_version=v1"),
    _connection(endpoint="https://mcp.example.com/%6dcp"),
    _connection(query_parameters={"api_version": "unapproved"}),
    _connection(auth_profile="unapproved"),
    _connection(headers=[]),
    _connection(headers=[{"name": "X-API-Key", "value_template": "${credential:access}"}]),
    _connection(headers=[{"name": "Authorization", "value_template": "Bearer ${credential:unselected}"}]),
    _connection(headers=[{"name": "Authorization", "value_template": "${credential:access}"},
                         {"name": "authorization", "value_template": "${credential:access}"}]),
])
def test_target_authentication_and_query_must_remain_one_approved_combination(connection: dict[str, object]) -> None:
    """同主机的另一个获准路径不能接收本目标凭据；所有认证维度必须同时满足。"""
    with pytest.raises(ValueError):
        compose_mcp_configuration(_binding(), _policy(connection=connection))


@pytest.mark.parametrize("name,value", [
    ("Authorization", "Bearer plaintext"),
    ("Authorization", "${credential:access}${credential:access}"),
    ("Authorization", "${credential:access}\r\n"),
    ("Host", "${credential:access}"),
    ("Mcp-Session-Id", "${credential:access}"),
    ("Sec-Fetch-Site", "${credential:access}"),
    ("X-Forwarded-For", "${credential:access}"),
])
def test_header_contract_rejects_plaintext_injection_and_transport_override(name: str, value: str) -> None:
    """Bearer 和自定义头共用一个模板与安全头合同。"""
    with pytest.raises(ValueError):
        McpHeaderTemplate(name=name, value_template=value)


def test_resource_headers_share_one_resolution_per_credential_reference(tmp_path: Path) -> None:
    """同一秘密的槽别名共用本资源代次，读取期间轮换也不能产生混合认证头。"""
    binding = _binding()
    document = json.loads(binding.configuration_json)
    authentication = document["admission"]["auth_profiles"]["reader"]
    authentication["credential_slots"].update(alias="alias_access", other="other_access")
    authentication["allowed_headers"] += ["X-API-Key", "X-Access-Key", "X-Other-Key"]
    binding = replace(binding, configuration_json=dumps_canonical_json(document),
        credential_refs_json=dumps_canonical_json({"read_access": "shared", "alias_access": "shared",
                                                   "other_access": "other"}))
    configuration = compose_mcp_configuration(binding, _policy(connection=_connection(headers=[
        {"name": "Authorization", "value_template": "Bearer ${credential:access}"},
        {"name": "X-API-Key", "value_template": "${credential:access}"},
        {"name": "X-Access-Key", "value_template": "${credential:alias}"},
        {"name": "X-Other-Key", "value_template": "${credential:other}"},
    ])))
    store = PluginDeploymentStore(tmp_path / "plugins.json")
    (tmp_path / "secrets").mkdir(mode=0o700)
    values = {"shared": "synthetic-${credential:unselected}", "other": "synthetic-other-secret"}
    for reference, value in values.items():
        path = store.credential_path(reference)
        path.write_text(value, encoding="utf-8")
        path.chmod(0o600)
        if os.name == "nt":
            from app.filesystem.windows_acl import protect_windows_private_file

            protect_windows_private_file(path)
    reads: list[str] = []

    def resolve(reference: str) -> str:
        value = store.resolve_credential(reference)
        reads.append(reference)
        if reference == "shared":
            store.credential_path(reference).write_text("synthetic-rotated-secret", encoding="utf-8")
        return value

    headers, secrets = asyncio.run(resolve_headers(configuration, parse_mcp_effective_profile(configuration), resolve))
    assert headers is not None
    assert dict(headers.items()) == {"Authorization": "Bearer " + values["shared"],
        "X-API-Key": values["shared"], "X-Access-Key": values["shared"], "X-Other-Key": values["other"]}
    assert reads == ["shared", "other"] and secrets == tuple(values.values())


@pytest.mark.parametrize("changes", [
    {"tools": [{"remote_name": "write_records", "authorization_ref": "research.read"}]},
    {"tools": [{"remote_name": "read_records", "authorization_ref": "research.admin"}]},
    {"tools": [{"remote_name": "read_records", "authorization_ref": "research.read",
                "constraints": [{"pointer": "/format", "allowed_values": ["notice"]}]}]},
    {"tools": [{"remote_name": "read_records", "authorization_ref": "research.read",
                "constraints": [{"pointer": "/format", "required": False, "max_length": 10}]}]},
    {"limits": {"call_timeout_seconds": 31}},
    {"limits": {"max_pages": True}},
    {"limits": {"schema_timeout_seconds": float("nan")}},
    {"limits": {"schema_timeout_seconds": 0.0005}},
    {"limits": {"schema_timeout_seconds": 0.0015}},
    {"result": {"allowed_content_types": ["resource_link"]}},
    {"allow_unicode_names": True},
    {"connection": None},
])
def test_policy_cannot_expand_permissions_capabilities_or_budgets(changes: dict[str, object]) -> None:
    """安全上界与基本类型在保存前拒绝；不把越界值截断成另一个配置。"""
    with pytest.raises(ValueError):
        compose_mcp_configuration(_binding(), _policy(**changes))


def test_constraints_aliases_and_initial_draft_keep_identity_and_scope() -> None:
    """收窄参数保持部署义务，长工具名的稳定引用不依赖顺序或展示名称。"""
    binding = _binding()
    selection = {"remote_name": "read_records", "authorization_ref": "research.read",
                 "constraints": [{"pointer": "/format", "allowed_values": ["book"]}]}
    effective = parse_mcp_effective_profile(compose_mcp_configuration(binding, _policy(tools=[selection])))
    assert effective.tools["read_records"].constraints[0].allowed_values == ["book"]
    document = json.loads(binding.configuration_json)
    name = "read_" + "record" * 30
    document["admission"]["permissions"]["research.read"]["remote_tools"].append(name)
    document["admission"]["protocol_versions"] = ["2025-11-25"]
    document["admission"]["limits"] = {"call_timeout_seconds": 15}
    binding = replace(binding, configuration_json=dumps_canonical_json(document))
    draft = initial_mcp_policy(binding)
    assert not draft.enabled and draft.connection is None and not draft.tools
    assert draft.protocol.preferred_versions == ["2025-11-25"] and draft.limits.call_timeout_seconds == 15
    assert parse_mcp_effective_profile(compose_mcp_configuration(binding, draft)).endpoint is None
    policy = draft.model_dump(mode="json")
    policy.update(enabled=True, connection=_connection(), tools=[{
        "remote_name": name, "authorization_ref": "research.read"}])
    runtime = parse_mcp_effective_profile(compose_mcp_configuration(
        binding, McpPluginConfiguration.model_validate(policy)))
    assert runtime.tools[name].local_ref.startswith("plugin.mcp.") and len(runtime.tools[name].local_ref) == 43
    policy["tools"] = [
        {"remote_name": name, "authorization_ref": "research.read", "local_ref": "read_records"},
        {"remote_name": "read_records", "authorization_ref": "research.read", "local_ref": "read_records"},
    ]
    with pytest.raises(ValueError, match="引用.*重复"):
        compose_mcp_configuration(binding, McpPluginConfiguration.model_validate(policy))


def test_policy_service_preserves_cas_and_rejects_kind_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """表单无变化不追加策略；显式启停保留操作身份，资源受理失败保留写入结果。"""
    async def scenario() -> None:
        binding = _binding()
        path = tmp_path / "plugins.json"
        atomic_plugin_deployment(path, {"schema": 2, "plugins": [{
            "plugin_id": binding.plugin_id, "implementation_ref": binding.implementation_ref,
            "configuration": json.loads(binding.configuration_json),
            "credential_refs": json.loads(binding.credential_refs_json),
        }]})
        memory = MemoryPluginPolicies({"research": initial_mcp_policy(binding)})
        application = ApplicationPluginRuntime(str(path), tmp_path,
            AuthorizationCatalogState(), storage_generation="generation_test", runtime_limits=RuntimeLimits())
        application.bind_policy_store(memory)
        application.control_root.mkdir(mode=0o700, parents=True)
        service, manager = application.configuration_service, application.manager
        assert application.operations is not None and application.store is not None
        backup = tmp_path / "operation-backup"
        await manager.start(())
        try:
            assert service.mcp_admission("research").permissions["research.read"].effect == "external_read"
            policy = _policy(enabled=False)
            saved = await service.update("research", policy, expected_revision=1,
                modified_by="fixture", operation_id="mcp_first")
            assert saved.revision == 2 and saved.application_status == "submitted"
            assert (await manager.wait("mcp_first")).state == "completed"
            with pytest.raises(PluginConfigurationConflict):
                await service.update("research", policy, expected_revision=1, modified_by="fixture")
            with pytest.raises(PluginConfigurationInvalid):
                await service.update("research", PluginActivationConfiguration(enabled=False),
                                     expected_revision=2, modified_by="fixture")
            assert (await service.current("research")).revision == 2 and len(memory.history) == 2
            application.control_root.rename(backup)
            changed = policy.model_copy(update={"display_name": "研究资料"})
            saved = await service.update("research", changed, expected_revision=2,
                modified_by="fixture", operation_id="mcp_saved")
            assert saved.revision == 3 and saved.application_status == "unavailable"
            current = await service.current("research")
            assert current.configuration == changed and current.application_status == "not_requested"
            assert current.revision == 3 and len(memory.history) == 3
            backup.rename(application.control_root)
            before = set(application.operations.path.glob("*.json"))
            reapplied = await service.apply_current("research", expected_revision=3)
            assert reapplied.revision == 3 and reapplied.application_status == "submitted"
            added = set(application.operations.path.glob("*.json")) - before
            assert len(added) == 1 and (await manager.wait(added.pop().stem)).state == "completed"
            before = set(application.operations.path.glob("*.json"))
            unchanged = await service.update("research", changed, expected_revision=3,
                modified_by="fixture", operation_id="mcp_unchanged")
            assert unchanged.revision == 3 and unchanged.application_status == "not_requested"
            assert len(memory.history) == 3 and set(application.operations.path.glob("*.json")) == before
            server = PluginControlServer(manager, application.store, runtime_root=tmp_path, instance_id="fixture",
                operations=application.operations, policies=service,
                runtime_configuration=application.runtime_configuration)
            request = {"schema": PLUGIN_MANAGEMENT_SCHEMA, "instance_id": "fixture", "action": "disable",
                "plugin_id": "research", "operation_id": "mcp_disable_unchanged",
                "expected_revision": application.runtime_configuration(unchanged).revision}
            disabled = await server.dispatch(request)
            assert isinstance(disabled, dict) and disabled["operation_id"] == "mcp_disable_unchanged"
            assert (await manager.wait("mcp_disable_unchanged")).state == "completed"
            repeated = await server.dispatch(request)
            assert isinstance(repeated, dict) and repeated["state"] == "completed"
            assert (await service.current("research")).revision == 3 and len(memory.history) == 3
            for revision, operation in ((2, "mcp_stale"), (3, "mcp_disable_unchanged")):
                with pytest.raises(PluginConfigurationConflict):
                    await service.apply_current("research", expected_revision=revision, operation_id=operation)
            with pytest.raises(ValueError, match="plugin_operation_identity_invalid"):
                await service.apply_current("research", expected_revision=3, operation_id="../invalid")
            unexpected = RuntimeError("fixture unexpected application failure")

            def fail_runtime(_revision: object) -> PluginConfiguration:
                raise unexpected

            with monkeypatch.context() as patch:
                patch.setattr(application, "runtime_configuration", fail_runtime)
                with pytest.raises(RuntimeError) as failure:
                    await service.update("research", changed.model_copy(update={"display_name": "其他研究资料"}),
                        expected_revision=3, modified_by="fixture", operation_id="mcp_unknown")
            assert failure.value is unexpected
            assert (await service.current("research")).revision == 4 and len(memory.history) == 4
        finally:
            if backup.exists():
                backup.rename(application.control_root)
            await manager.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("receipt_fault", ["unreadable", "invalid"])
def test_import_commit_does_not_reread_resource_receipt_after_saving(
    receipt_fault: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """策略与资源受理已提交后，回执文件读取故障不反转保存结果；查询恢复不重复提交。"""
    from app.infrastructure.plugins import configuration as files
    from app.schemas.mcp_instances import McpImportCommit, McpInstanceFile

    async def scenario() -> None:
        binding = _binding()
        path = tmp_path / "plugins.json"
        atomic_plugin_deployment(path, {"schema": 2, "plugins": [{
            "plugin_id": binding.plugin_id, "implementation_ref": binding.implementation_ref,
            "configuration": json.loads(binding.configuration_json),
            "credential_refs": json.loads(binding.credential_refs_json),
        }]})
        memory = MemoryPluginPolicies({"research": initial_mcp_policy(binding)})
        application = ApplicationPluginRuntime(str(path), tmp_path,
            AuthorizationCatalogState(), storage_generation="generation_test", runtime_limits=RuntimeLimits())
        application.bind_policy_store(memory)
        application.control_root.mkdir(mode=0o700, parents=True)
        registry, manager = application.configuration_service.instances, application.manager
        assert registry is not None and application.operations is not None
        document = McpInstanceFile(plugin_id="research", configuration=_policy(enabled=False))
        preview = await registry.preview(document)
        body = McpImportCommit(document=document, expected_revision=preview.expected_revision,
            preview_digest=preview.preview_digest, operation_id="mcp_receipt_read")
        read = files.read_private_json

        def unavailable_receipt(file: Path) -> object:
            """部署与保存继续使用真实文件，仅让已存在的目标操作回执无法读取。"""
            if file.name == body.operation_id + ".json":
                if receipt_fault == "unreadable":
                    raise OSError("synthetic receipt read failure")
                return {"schema": 1}
            return read(file)

        await manager.start(())
        try:
            with monkeypatch.context() as patch:
                patch.setattr(files, "read_private_json", unavailable_receipt)
                saved = await registry.commit(body, "administrator")
            assert saved.saved_revision == 2 and (saved.state, saved.phase) == ("pending", "queued")
            assert saved.operation_id == body.operation_id and len(memory.history) == 2
            assert (await manager.wait(body.operation_id)).state == "completed"
            current = await registry.receipt("research", body.operation_id, "administrator")
            assert current.saved_revision == 2 and current.state == "completed"
            assert await registry.commit(body, "administrator") == current
            assert len(memory.history) == 2
            assert [file.stem for file in application.operations.path.glob("*.json")] == [body.operation_id]
        finally:
            await manager.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("receipt_case", ["pending", "reused_operation"])
def test_import_receipts_require_released_admission_and_matching_runtime(
    receipt_case: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """保存后受理失败不冒充生效；同号后续资源操作不能拼接到不同配置的原修订。"""
    from agent_contracts.plugins.models import PluginConfiguration as RuntimeConfiguration
    from app.application.plugins.instances import McpInstanceRegistry
    from app.application.plugins.manager import PluginManager, PluginOperation
    from app.composition.mcp_instances import ManagedMcpHost
    from app.infrastructure.plugins.configuration import PluginOperationStore
    from app.schemas.mcp_instances import McpImportCommit, McpInstanceFile
    from app.schemas.plugin_configuration import PluginConfigurationRevision
    from tests.plugin_test_support import Provider

    async def scenario() -> None:
        binding = _binding()
        deployment = PluginDeploymentStore(tmp_path / "plugins.json")
        atomic_plugin_deployment(deployment.path, {"schema": 2, "plugins": [{
            "plugin_id": binding.plugin_id, "implementation_ref": binding.implementation_ref,
            "configuration": json.loads(binding.configuration_json),
            "credential_refs": json.loads(binding.credential_refs_json),
        }]})
        operations = PluginOperationStore(tmp_path / "operations")
        blocked = False

        def sink(operation: PluginOperation | PluginProbeOperation) -> None:
            """只让原导入的首次资源回执写入失败，保留真实管理器的受理和屏障行为。"""
            if blocked and operation.operation_id == "mcp_import_same":
                raise OSError("synthetic import receipt failure")
            operations.save(operation)

        provider = Provider()
        provider.implementation_ref = MCP_IMPLEMENTATION_REF
        manager = PluginManager((provider,), operation_sink=sink)
        application = object.__new__(ApplicationPluginRuntime)
        application.manager = manager
        host = ManagedMcpHost(deployment, operations, manager, application._apply_policy)

        def compose(row: PluginConfigurationRevision) -> RuntimeConfiguration:
            """使用真实 MCP 组合规则，显示名称改变不能改变资源配置摘要。"""
            assert isinstance(row.configuration, McpPluginConfiguration)
            return compose_mcp_configuration(
                host.binding(row.plugin_id, row.configuration.admission_profile_ref), row.configuration)

        monkeypatch.setattr(application, "runtime_configuration", compose)
        memory = MemoryPluginPolicies({"research": _policy()})
        registry = McpInstanceRegistry(memory, host, asyncio.Lock())

        async def request(policy: McpPluginConfiguration) -> McpImportCommit:
            """每次提交取得当前策略的真实预览，不伪造修订或预览摘要。"""
            document = McpInstanceFile(plugin_id="research", configuration=policy)
            preview = await registry.preview(document)
            return McpImportCommit(document=document, expected_revision=preview.expected_revision,
                preview_digest=preview.preview_digest, operation_id="mcp_import_same")

        await manager.start((compose(await memory.latest("research")),))
        try:
            original_digest = manager.status("research")[0]["active_revision"]
            renamed = _policy(display_name="导入名称")
            first = await request(renamed)
            blocked = True
            saved = await registry.commit(first, "actor-a")
            original = await memory.latest("research")
            assert saved.saved_revision == 2 and saved.state == "saved"
            assert operations.load("mcp_import_same") is None
            assert compose(original).revision == original_digest
            assert manager.status("research")[0]["management_pending"] is True
            assert manager.snapshot() == () and len(provider.resources) == 1
            if receipt_case == "pending":
                assert await registry.receipt("research", "mcp_import_same", "actor-a") == saved
                assert await registry.commit(first, "actor-a") == saved
                assert (await registry.status("research")).active_revision == 2
                assert len(memory.history) == 2
                blocked = False
                assert application._apply_policy(original, "mcp_import_reapply") is True
                assert (await manager.wait("mcp_import_reapply")).state == "completed"
                assert (await registry.receipt("research", "mcp_import_same", "actor-a")).state == "completed"
                assert len(memory.history) == 2 and len(provider.resources) == 2
                refresh = manager.submit("refresh", compose(original), operation_id="mcp_import_same")
                assert (await manager.wait(refresh.operation_id)).state == "completed"
                assert refresh.desired_revision == compose(original).revision
                with pytest.raises(PluginConfigurationConflict):
                    await registry.receipt("research", "mcp_import_same", "actor-a")
                assert len(memory.history) == 2 and len(provider.resources) == 3
            else:
                blocked = False
                changed = renamed.model_copy(update={"limits": renamed.limits.model_copy(update={
                    "call_timeout_seconds": renamed.limits.call_timeout_seconds - 1})})
                second = await request(changed)
                await registry.commit(second, "actor-b")
                applied = await manager.wait("mcp_import_same")
                assert applied.state == "completed" and applied.desired_revision != compose(original).revision
                current = await registry.receipt("research", "mcp_import_same", "actor-b")
                assert current.saved_revision == 3 and current.state == "completed"
                assert await registry.commit(second, "actor-b") == current
                with pytest.raises(PluginConfigurationConflict):
                    await registry.receipt("research", "mcp_import_same", "actor-a")
                with pytest.raises(PluginConfigurationConflict):
                    await registry.commit(first, "actor-a")
                assert len(memory.history) == 3 and len(provider.resources) == 2
        finally:
            blocked = False
            await manager.aclose()

    asyncio.run(scenario())


def test_policy_validation_rejects_invalid_deployment_without_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """部署配置失败在组合边界归类；校验和保存均不写修订，取消保持原身份。"""
    async def scenario() -> None:
        path = tmp_path / "plugins.json"
        atomic_plugin_deployment(path, {"schema": 2, "plugins": [{
            "plugin_id": "research", "implementation_ref": MCP_IMPLEMENTATION_REF,
            "configuration": {}, "credential_refs": {},
        }]})
        application = ApplicationPluginRuntime(str(path), tmp_path,
            AuthorizationCatalogState(), storage_generation="generation_test", runtime_limits=RuntimeLimits())
        binding = _binding()
        policies = MemoryPluginPolicies({"research": initial_mcp_policy(binding)})
        application.bind_policy_store(policies)
        service = application.configuration_service
        original = await service.current("research")
        draft = _policy()
        for submit in (
            lambda: service.validate_draft("research", draft, expected_revision=1),
            lambda: service.update("research", draft, expected_revision=1, modified_by="fixture"),
        ):
            with pytest.raises(PluginConfigurationInvalid) as failure:
                await submit()
            assert isinstance(failure.value.__cause__, ValueError)
        assert await service.current("research") == original
        assert application.manager.status() == ()
        atomic_plugin_deployment(path, {"schema": 2, "plugins": [{
            "plugin_id": binding.plugin_id, "implementation_ref": binding.implementation_ref,
            "configuration": json.loads(binding.configuration_json),
            "credential_refs": json.loads(binding.credential_refs_json),
        }]})
        cancellation = asyncio.CancelledError("configuration validation cancelled")

        def cancel_validation(_configuration: object) -> None:
            raise cancellation

        monkeypatch.setattr(application.manager, "validate", cancel_validation)
        with pytest.raises(asyncio.CancelledError) as interrupted:
            await service.validate_draft("research", draft, expected_revision=1)
        assert interrupted.value is cancellation
        assert await service.current("research") == original

    asyncio.run(scenario())


def test_admission_projection_uses_the_same_hostname_as_runtime_matching() -> None:
    """浏览器可直接使用规范主机；不会把已准入的 Unicode 域名变成另一种 IDNA 身份。"""
    binding = _binding()
    document = json.loads(binding.configuration_json)
    document["admission"]["targets"][0]["host"] = "faß.de"
    binding = replace(binding, configuration_json=dumps_canonical_json(document))
    host = mcp_admission_projection(binding).targets[0].host
    assert host == "fass.de"
    runtime = compose_mcp_configuration(binding, _policy(connection=_connection(endpoint=f"https://{host}/mcp")))
    assert parse_mcp_effective_profile(runtime).network_policy().endpoint == "https://fass.de/mcp"


@pytest.mark.parametrize("path", ["/mcp<reader>", '/mcp"reader', "/mcp{reader}", "/mcp^reader"])
def test_deployment_paths_cannot_change_when_constructing_the_http_request(path: str) -> None:
    """路径须与实际 HTTP 客户端表示一致，界面不会取得无法原样发送或保存的候选。"""
    binding = _binding()
    document = json.loads(binding.configuration_json)
    document["admission"]["targets"][0]["path"] = path
    with pytest.raises(ValueError, match="HTTP 请求"):
        parse_mcp_deployment(replace(binding, configuration_json=dumps_canonical_json(document)))


def test_numeric_constraint_enums_preserve_json_number_semantics_without_boolean_or_precision_aliases() -> None:
    """浏览器将 1.0 序列化为 1 后仍可收窄；布尔和超大整数不得因 Python 相等规则或强转混淆。"""
    binding = _binding()
    document = json.loads(binding.configuration_json)
    document["admission"]["permissions"]["research.read"]["constraints"] = [
        {"pointer": "/quantity", "allowed_values": [1.0, 2.0]}]
    binding = replace(binding, configuration_json=dumps_canonical_json(document))
    policy = _policy(tools=[{"remote_name": "read_records", "authorization_ref": "research.read",
        "constraints": [{"pointer": "/quantity", "allowed_values": [1]}]}])
    effective = parse_mcp_effective_profile(compose_mcp_configuration(binding, policy))
    assert effective.tools["read_records"].constraints[0].allowed_values == [1]
    with pytest.raises(ValueError, match="超出部署上界"):
        compose_mcp_configuration(binding, _policy(tools=[{
            "remote_name": "read_records", "authorization_ref": "research.read",
            "constraints": [{"pointer": "/quantity", "allowed_values": [True]}]}]))
    assert mcp_scalar_identity(1) == mcp_scalar_identity(1.0)
    assert mcp_scalar_identity(True) != mcp_scalar_identity(1)
    assert mcp_scalar_identity(2**53 + 1) != mcp_scalar_identity(float(2**53 + 1))
    assert mcp_scalar_identity(None) != mcp_scalar_identity("null") != mcp_scalar_identity([])
    document["admission"]["permissions"]["research.read"]["constraints"] = [
        {"pointer": "/quantity", "minimum": 2**53 + 1}]
    binding = replace(binding, configuration_json=dumps_canonical_json(document))
    with pytest.raises(ValueError, match="参数范围超出部署上界"):
        compose_mcp_configuration(binding, _policy(tools=[{
            "remote_name": "read_records", "authorization_ref": "research.read",
            "constraints": [{"pointer": "/quantity", "minimum": 2**53}]}]))
    document["admission"]["permissions"]["research.read"]["constraints"] = [
        {"pointer": "/quantity", "allowed_values": [1, 1.0]}]
    with pytest.raises(ValueError, match="枚举重复"):
        parse_mcp_deployment(replace(binding, configuration_json=dumps_canonical_json(document)))



@pytest.mark.parametrize("dialect,definition_key", [
    ("https://json-schema.org/draft/2020-12/schema", "$defs"),
    ("https://json-schema.org/draft/2019-09/schema", "$defs"),
    ("http://json-schema.org/draft-07/schema#", "definitions"),
])
def test_effective_schema_intersects_remote_rules_without_changing_reference_semantics(
    dialect: str, definition_key: str,
) -> None:
    """模型参数与真实调用限制一致；远端引用、类型、未知字段拒绝和原始对象保持完整。"""
    from jsonschema.validators import validator_for

    from app.infrastructure.plugins.mcp.contracts import effective_parameter_schema, validate_parameter_constraints

    policy = _policy(tools=[{"remote_name": "read_records", "authorization_ref": "research.read",
        "constraints": [{"pointer": "/topk", "minimum": 1, "maximum": 20}]}])
    profile = parse_mcp_effective_profile(compose_mcp_configuration(_binding(), policy))
    remote: dict[str, object] = {"$schema": dialect, "type": "object",
        definition_key: {"count": {"type": "integer", "maximum": 50,
            "description": "默认30，最大50", "default": 30, "examples": [30, 50]}},
        "properties": {"format": {"type": "string"}, "topk": {"$ref": f"#/{definition_key}/count"},
                       "untouched": {"type": "string", "description": "原业务含义", "default": "原默认值"}},
        "additionalProperties": False}
    before = dumps_canonical_json(remote)
    effective = effective_parameter_schema(remote, profile, "read_records")
    validator = validator_for(effective)(effective)
    validator.check_schema(effective)
    for value in (1, 20):
        arguments: dict[str, object] = {"format": "book", "topk": value}
        assert validator.is_valid(json.loads(dumps_canonical_json(arguments)))
        validate_parameter_constraints(arguments, profile, "read_records")
    for invalid in (0, 21, True, "10", None):
        arguments = {"format": "book", "topk": invalid}
        assert not validator.is_valid(json.loads(dumps_canonical_json(arguments)))
        with pytest.raises(ValueError, match="mcp_parameter_constraint"):
            validate_parameter_constraints(arguments, profile, "read_records")
    assert not validator.is_valid({"format": "book"})
    assert not validator.is_valid({"format": "book", "topk": 1.5})
    assert not validator.is_valid({"format": "book", "topk": 1, "unknown": True})
    encoded = dumps_canonical_json(effective)
    assert "默认30" not in encoded and '"default":30' not in encoded
    assert "原业务含义" in encoded and "原默认值" in encoded
    assert dumps_canonical_json(remote) == before


@pytest.mark.parametrize("required", [False, True])
def test_effective_schema_preserves_nested_pointer_and_unevaluated_property_boundaries(required: bool) -> None:
    """数字路径同时支持数组和对象键；可选路径缺失不等于父对象必填，也不能扩张远端字段集。"""
    from jsonschema import Draft202012Validator

    from app.infrastructure.plugins.mcp.contracts import effective_parameter_schema, validate_parameter_constraints

    profile = parse_mcp_effective_profile(compose_mcp_configuration(_binding(), _policy(tools=[{
        "remote_name": "read_records", "authorization_ref": "research.read", "constraints": [
            {"pointer": "/rows/1/a~1b", "required": required, "max_length": 3, "allowed_values": ["图书", "备忘"]}]}])))
    remote: dict[str, object] = {"type": "object", "properties": {"format": {}, "rows": {}},
                                 "unevaluatedProperties": False}
    validator = Draft202012Validator(effective_parameter_schema(remote, profile, "read_records"))
    for rows in ([{}, {"a/b": "图书"}], {"1": {"a/b": "备忘"}}, [], None, "missing", [{}, {"a/b": True}]):
        arguments: dict[str, object] = {"format": "book", "rows": rows}
        try:
            validate_parameter_constraints(arguments, profile, "read_records")
        except ValueError:
            expected = False
        else:
            expected = True
        assert validator.is_valid(arguments) == expected
    hidden = {"type": "object", "properties": {"format": {}}, "unevaluatedProperties": False}
    assert not Draft202012Validator(effective_parameter_schema(hidden, profile, "read_records")).is_valid(
        {"format": "book", "rows": [{}, {"a/b": "图书"}]})


def test_pointer_schema_expansion_stops_before_serializing_repeated_numeric_branches() -> None:
    """连续数字路径的双分支不能在进入既有隔离编译预算前制造指数级载荷。"""
    from app.infrastructure.plugins.mcp.contracts import effective_parameter_schema

    profile = parse_mcp_effective_profile(compose_mcp_configuration(_binding(), _policy(tools=[{
        "remote_name": "read_records", "authorization_ref": "research.read", "constraints": [
            {"pointer": "/0" * 20, "minimum": 1}]}])))
    with pytest.raises(McpPluginError, match="结构预算"):
        effective_parameter_schema({"type": "object"}, profile, "read_records")


def test_runtime_constraints_keep_numeric_identity_and_large_integer_bounds() -> None:
    """请求参数沿同一数值语义裁决，布尔不能借数值枚举授权，大整数不因浮点转换放宽。"""
    from app.infrastructure.plugins.mcp.contracts import validate_parameter_constraints

    exact = 2**53 + 1
    profile = parse_mcp_effective_profile(compose_mcp_configuration(_binding(), _policy(tools=[{
        "remote_name": "read_records", "authorization_ref": "research.read", "constraints": [
            {"pointer": "/value", "allowed_values": [1.0]}, {"pointer": "/count", "minimum": exact},
        ],
    }])))
    validate_parameter_constraints({"format": "book", "value": 1, "count": exact}, profile, "read_records")
    for arguments in ({"format": "book", "value": True, "count": exact},
                      {"format": "book", "value": 1, "count": exact - 1}):
        with pytest.raises(ValueError):
            validate_parameter_constraints(arguments, profile, "read_records")
