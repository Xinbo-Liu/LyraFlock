"""Linux 插件登记的真实文件发布与中断恢复；数据库 CAS 由 PostgreSQL 集成用例另外验证。"""

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

from agent_contracts.deployment.runtime_layout import MODEL_CATALOG_FILENAME, MODEL_GENERATION_FILENAME
from agent_contracts.plugins.management import (
    PLUGIN_MANAGEMENT_SCHEMA,
    PluginTransitionAction,
    PluginTransitionOperation,
)
from agent_contracts.plugins.models import document_digest
from agent_contracts.plugins.paths import plugin_control_root
from agent_runtime.state import RuntimeLimits
from app.application.auth.catalog import AuthorizationCatalogState
from app.application.plugins.configuration import (
    PluginConfigurationService,
)
from app.application.plugins.configuration_policy import (
    PluginConfigurationConflict,
    PluginConfigurationUnavailable,
)
from app.application.plugins.manager import PluginManager, PluginOperation
from app.composition.plugins import ApplicationPluginRuntime
from app.infrastructure.plugins import transitions
from app.infrastructure.plugins.configuration import (
    PluginConfigurationError,
    PluginDeploymentStore,
    PluginOperationStore,
    atomic_plugin_deployment,
    atomic_private_json,
    plugin_transition_marker,
)
from app.infrastructure.plugins.control import PluginControlServer
from app.infrastructure.plugins.transitions import PluginTransitionService
from app.schemas.mcp_configuration import McpPluginConfiguration
from app.schemas.plugin_configuration import (
    PluginConfiguration,
    PluginConfigurationRevision,
)
from host_filesystem.model_projection import model_projection_generation
from tests.plugin_test_support import MemoryPluginPolicies, Provider, configuration_store, control_policies

pytestmark = [
    pytest.mark.platform_linux,
    pytest.mark.skipif(sys.platform != "linux", reason="插件维护依赖 Linux 私有目录与原子发布"),
]


def _record(*, plugin_id: str = "research") -> dict[str, object]:
    """使用稳定身份和无秘密的公开 HTTPS 准入声明。"""
    configuration: dict[str, object] = {
        "profile_version": 2, "binding_identity": "research_service", "admission": {
            "targets": [{"target_id": "public", "host": "mcp.example.com"}],
            "auth_profiles": {"reader": {"authentication_subject": "research_reader",
                "allowed_target_ids": ["public"], "allow_anonymous": True}},
            "permissions": {"research.read": {"remote_tools": ["read"], "required_scopes": ["research.read"]}},
        }}
    return {"plugin_id": plugin_id, "implementation_ref": "mcp.streamable_http.v1",
            "configuration": configuration, "credential_refs": {}}


def _document(record: dict[str, object]) -> dict[str, object]:
    return {"schema": 2, "plugins": [record]}


def _service(tmp_path: Path) -> tuple[PluginTransitionService, MemoryPluginPolicies, Path]:
    """使用普通私有文件和原策略服务，从尚未登记的实例开始。"""
    source = {"schema": 2, "plugins": []}
    active, proposed = tmp_path / "plugins.json", tmp_path / "proposed.json"
    atomic_plugin_deployment(active, source)
    atomic_plugin_deployment(proposed, _document(_record()))
    plugin_control_root(tmp_path).parent.mkdir(mode=0o700)
    memory = MemoryPluginPolicies({})
    service = PluginTransitionService(deployment_file=active,
        operations=PluginOperationStore(plugin_control_root(tmp_path) / "plugin-operations"),
        policies=PluginConfigurationService(memory), instance_id="fixture", storage_generation="generation_1")
    return service, memory, proposed


@pytest.mark.parametrize("authority", ["catalog", "generation", "damaged_generation"])
def test_managed_deployment_blocks_registration_before_and_after_preview(tmp_path: Path, authority: str) -> None:
    """归属证明出现于预览之后也须拒绝写入；缺少目录或损坏标记都不能降为独立部署。"""
    async def scenario() -> None:
        service, memory, proposed = _service(tmp_path)
        plan = await service.plan(action="register", plugin_id="research", operation_id="registration_1",
            expected_revision=0, expected_deployment_sha256=service.deployment_digest(), deployment_file=proposed)
        original = service.deployment_file.read_bytes()
        if authority == "catalog":
            marker = tmp_path / MODEL_CATALOG_FILENAME
            marker.write_text("{}", encoding="utf-8")
        else:
            marker = tmp_path / MODEL_GENERATION_FILENAME
            marker.write_text("damaged" if authority == "damaged_generation" else json.dumps(
                model_projection_generation(b"{}", "sha256:" + "a" * 64)), encoding="utf-8")
        with pytest.raises(PluginConfigurationConflict, match="实例配置发布"):
            await service.plan(action="register", plugin_id="research", operation_id="registration_1",
                expected_revision=0, expected_deployment_sha256=service.deployment_digest(), deployment_file=proposed)
        with pytest.raises(PluginConfigurationConflict, match="实例配置发布"):
            await service.execute(plan)
        assert not service.operations.path.exists() and not memory.rows
        assert service.deployment_file.read_bytes() == original and marker.exists()
    asyncio.run(scenario())


def test_managed_deployment_blocks_staged_registration_resume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """暂存后交由实例发布管理时，断链标记仍阻止旧独立登记继续写入。"""
    async def scenario() -> None:
        service, memory, proposed = _service(tmp_path)
        plan = await service.plan(action="register", plugin_id="research", operation_id="registration_1",
            expected_revision=0, expected_deployment_sha256=service.deployment_digest(), deployment_file=proposed)
        rename = os.rename

        def interrupt(source: Path, target: Path) -> None:
            rename(source, target)
            raise OSError("staging published before interruption")

        with monkeypatch.context() as patch:
            patch.setattr(os, "rename", interrupt)
            with pytest.raises(OSError, match="staging published"):
                await service.execute(plan)
        operation = service.operations.load("registration_1")
        original = service.deployment_file.read_bytes()
        marker = tmp_path / MODEL_GENERATION_FILENAME
        marker.symlink_to(tmp_path / "missing-proof")
        with pytest.raises(PluginConfigurationConflict, match="实例配置发布"):
            await service.resume("registration_1")
        assert not memory.rows and service.operations.load("registration_1") == operation
        assert service.deployment_file.read_bytes() == original and marker.is_symlink()
        marker.unlink()
        assert (await service.resume("registration_1")).state == "completed"
        assert memory.rows["research"].revision == 1
    asyncio.run(scenario())


def test_managed_deployment_keeps_policy_enable_and_configure_available(tmp_path: Path) -> None:
    """发布归属只限制部署声明改写；控制端点仍按原策略修订管理启停和参数。"""
    async def scenario() -> None:
        store = configuration_store(tmp_path)
        original = store.path.read_bytes()
        (tmp_path / MODEL_GENERATION_FILENAME).write_text("damaged", encoding="utf-8")
        operations = PluginOperationStore(tmp_path / "operations")
        manager = PluginManager((Provider(),), operation_sink=operations.save)
        await manager.start(binding.runtime_configuration(enabled=False) for binding in store.load())
        policies, resolve = control_policies(store, manager)
        server = PluginControlServer(manager, store, runtime_root=tmp_path, instance_id="fixture",
            operations=operations, policies=policies, runtime_configuration=resolve)
        try:
            current = await policies.current("sample")
            await server.dispatch({"schema": PLUGIN_MANAGEMENT_SCHEMA, "instance_id": "fixture", "action": "enable",
                "plugin_id": "sample", "operation_id": "enable_1", "expected_revision": resolve(current).revision})
            assert (await manager.wait("enable_1")).state == "completed"
            enabled = await policies.current("sample")
            assert enabled.revision == 2 and enabled.configuration.enabled
            saved = await server.dispatch({"schema": PLUGIN_MANAGEMENT_SCHEMA, "instance_id": "fixture",
                "action": "configure", "plugin_id": "sample", "operation_id": "configure_1",
                "configuration": {"expected_revision": 2, "configuration": {"kind": "activation", "enabled": False}}})
            assert isinstance(saved, dict) and saved["revision"] == 3
            assert (await manager.wait("configure_1")).state == "completed"
            assert not (await policies.current("sample")).configuration.enabled
            assert store.path.read_bytes() == original
        finally:
            await manager.aclose()
    asyncio.run(scenario())


def test_configure_rejects_transition_identity_before_policy_commit(tmp_path: Path) -> None:
    """维护回执与在线操作共用实例身份；拒绝复用时策略、回执和运行状态均保持原值。"""
    async def scenario() -> None:
        service, memory, proposed = _service(tmp_path)
        plan = await service.plan(action="register", plugin_id="research", operation_id="registration_1",
            expected_revision=0, expected_deployment_sha256=service.deployment_digest(), deployment_file=proposed)
        completed = await service.execute(plan)
        application = ApplicationPluginRuntime(str(service.deployment_file), tmp_path,
            AuthorizationCatalogState(),
            storage_generation="generation_1", runtime_limits=RuntimeLimits())
        application.bind_policy_store(memory)
        assert application.store is not None and application.operations is not None
        with pytest.raises(PluginConfigurationError, match="plugin_operation_identity_conflict"):
            application.operations.save(PluginOperation(
                completed.operation_id, completed.plugin_id, "disable", completed.desired_revision))
        server = PluginControlServer(application.manager, application.store,
            runtime_root=application.control_root, instance_id="fixture", operations=application.operations,
            policies=application.configuration_service, runtime_configuration=application.runtime_configuration)
        current = memory.rows["research"]
        candidate = current.configuration.model_copy(update={"display_name": "资料检索"})
        request = {"schema": PLUGIN_MANAGEMENT_SCHEMA, "instance_id": "fixture", "action": "configure",
            "plugin_id": "research", "operation_id": "registration_1", "configuration": {
                "expected_revision": current.revision,
                "configuration": candidate.model_dump(mode="json"),
            }}
        try:
            with pytest.raises(PluginConfigurationConflict):
                await server.dispatch(request)
            assert memory.rows["research"] == current
            assert application.operations.load("registration_1") == completed
            assert not (application.operations.path / "registration_1.json").exists()
            assert not application.manager.status()
            await server.dispatch({**request, "operation_id": "configure_1"})
            assert memory.rows["research"].revision == current.revision + 1
            assert (await application.manager.wait("configure_1")).state == "completed"
            assert application.operations.load("registration_1") == completed
        finally:
            await application.manager.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("boundary", [
    "staged", "marker", "database_commit", "policy_committed", "deployment", "deployment_switched", "completed",
])
def test_interrupted_transition_requires_explicit_resume_without_duplicate_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boundary: str,
) -> None:
    """覆盖每个持久化间隙；重启不补默认、不重放，原 ID 恢复只追加一次策略。"""
    async def scenario() -> None:
        service, memory, proposed = _service(tmp_path)
        plan = await service.plan(action="register", plugin_id="research", operation_id="registration_1",
            expected_revision=0, expected_deployment_sha256=service.deployment_digest(), deployment_file=proposed)
        preview_policy = plan.preview()["target_policy"]
        assert isinstance(preview_policy, dict) and preview_policy["kind"] == "mcp"
        assert not service.operations.path.exists() and not memory.rows
        marker = plugin_transition_marker(service.deployment_file)
        original_save = service.operations.save
        original_transition = service.policies.transition
        original_rename = os.rename

        def save(operation: PluginTransitionOperation) -> None:
            original_save(operation)
            if operation.phase == boundary:
                raise OSError("synthetic checkpoint interruption")

        def publish(source: Path, destination: Path) -> None:
            original_rename(source, destination)
            if boundary == "staged":
                raise OSError("synthetic directory publication interruption")

        async def append(plugin_id: str, configuration: PluginConfiguration, *, action: PluginTransitionAction,
                         expected_revision: int, operation_id: str) -> PluginConfigurationRevision:
            value = await original_transition(plugin_id, configuration, action=action,
                                               expected_revision=expected_revision, operation_id=operation_id)
            if boundary == "database_commit":
                raise OSError("synthetic commit result loss")
            return value

        def save_json(path: Path, value: object) -> None:
            atomic_private_json(path, value)
            if boundary == "marker" and path == marker:
                raise OSError("synthetic marker interruption")

        def save_deployment(path: Path, value: object) -> None:
            atomic_plugin_deployment(path, value)
            if boundary == "deployment" and path == service.deployment_file:
                raise OSError("synthetic deployment interruption")

        with monkeypatch.context() as patch:
            patch.setattr(service.operations, "save", save)
            patch.setattr(service.policies, "transition", append)
            patch.setattr(transitions, "atomic_private_json", save_json)
            patch.setattr(transitions, "atomic_plugin_deployment", save_deployment)
            patch.setattr(os, "rename", publish)
            with pytest.raises(OSError, match="synthetic"):
                await service.execute(plan)
        recorded = service.operations.load("registration_1")
        service.operations.recover_interrupted()
        assert service.operations.load("registration_1") == recorded
        if boundary != "staged":
            with pytest.raises(PluginConfigurationError, match="plugin_transition_pending"):
                PluginDeploymentStore(service.deployment_file).load()
        completed = await service.resume("registration_1")
        assert completed.state == completed.phase == "completed" and not marker.exists()
        assert memory.rows["research"].revision == 1
        policy = memory.rows["research"].configuration
        assert isinstance(policy, McpPluginConfiguration) and not policy.enabled
        assert policy.connection is None and policy.tools == []
        assert json.loads(PluginDeploymentStore(service.deployment_file).get("research").configuration_json)[
            "profile_version"] == 2
        assert await service.resume("registration_1") == completed and memory.rows["research"].revision == 1
        with pytest.raises(PluginConfigurationConflict):
            await service.execute(plan)

    asyncio.run(scenario())


def test_failed_staging_removes_only_the_unpublished_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """首次材料写失败尚无持久操作；删除本次临时目录后可重新提交原请求。"""
    async def scenario() -> None:
        service, memory, proposed = _service(tmp_path)
        plan = await service.plan(action="register", plugin_id="research", operation_id="registration_1",
            expected_revision=0, expected_deployment_sha256=service.deployment_digest(), deployment_file=proposed)

        def fail_target(path: Path, value: object) -> None:
            if path.name == "target.json":
                raise OSError("synthetic staging write failure")
            atomic_plugin_deployment(path, value)

        with monkeypatch.context() as patch:
            patch.setattr(transitions, "atomic_plugin_deployment", fail_target)
            with pytest.raises(OSError, match="synthetic"):
                await service.execute(plan)
        assert list(service.operations.path.iterdir()) == []
        assert service.operations.load("registration_1") is None and not memory.rows
        assert not plugin_transition_marker(service.deployment_file).exists()
        assert (await service.execute(plan)).state == "completed"

    asyncio.run(scenario())


def test_registration_preserves_other_instances(tmp_path: Path) -> None:
    """登记创建首个停用策略，并保持已有实例的声明与策略修订。"""
    async def scenario() -> None:
        service, memory, proposed = _service(tmp_path)
        other = _record(plugin_id="other")
        atomic_plugin_deployment(service.deployment_file, _document(other))
        original = await memory.append("other", McpPluginConfiguration(admission_profile_ref="other"),
                                       expected_revision=0, modified_by="fixture")
        atomic_plugin_deployment(proposed, {"schema": 2, "plugins": [other, _record()]})
        plan = await service.plan(action="register", plugin_id="research", operation_id="register_1",
            expected_revision=0, expected_deployment_sha256=service.deployment_digest(), deployment_file=proposed)
        await service.execute(plan)
        assert memory.rows["research"].revision == 1 and not memory.rows["research"].configuration.enabled
        assert memory.rows["other"] == original
        active = PluginDeploymentStore(service.deployment_file).load()
        assert {item.plugin_id for item in active} == {"research", "other"}
        assert next(item for item in active if item.plugin_id == "other") == plan.source.bindings["other"]
        with pytest.raises(PluginConfigurationConflict):
            await service.plan(action="register", plugin_id="research", operation_id="register_2",
                expected_revision=0, expected_deployment_sha256=service.deployment_digest(),
                deployment_file=proposed)

    asyncio.run(scenario())


def test_transition_refuses_stale_deployment_other_instance_edits_and_corrupt_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """所有预检失败均不建操作回执或启动阻断；策略损坏不能伪装成尚未登记。"""
    async def scenario() -> None:
        service, memory, proposed = _service(tmp_path)
        async def corrupt(_identity: str) -> object:
            raise PluginConfigurationUnavailable("synthetic corrupted policy")

        with monkeypatch.context() as patch:
            patch.setattr(memory, "latest", corrupt)
            with pytest.raises(PluginConfigurationUnavailable):
                await service.plan(action="register", plugin_id="research", operation_id="register_1",
                    expected_revision=0, expected_deployment_sha256=service.deployment_digest(),
                    deployment_file=proposed)
        with pytest.raises(PluginConfigurationConflict):
            await service.plan(action="register", plugin_id="research", operation_id="register_1",
                expected_revision=0, expected_deployment_sha256="0" * 64, deployment_file=proposed)
        atomic_plugin_deployment(proposed, {"schema": 2,
            "plugins": [_record(), _record(plugin_id="other")]})
        with pytest.raises(ValueError, match="changes_other_instances"):
            await service.plan(action="register", plugin_id="research", operation_id="register_1",
                expected_revision=0, expected_deployment_sha256=service.deployment_digest(), deployment_file=proposed)
        assert not service.operations.path.exists() and not memory.rows

    asyncio.run(scenario())


def test_resume_rejects_changed_staging_and_foreign_instance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """原操作身份、暂存摘要和数据库修订必须共同成立，任何一个变化都保持启动阻断。"""
    async def scenario() -> None:
        service, memory, proposed = _service(tmp_path)
        plan = await service.plan(action="register", plugin_id="research", operation_id="registration_1",
            expected_revision=0, expected_deployment_sha256=service.deployment_digest(), deployment_file=proposed)
        original_save = service.operations.save

        def interrupt(operation: PluginTransitionOperation) -> None:
            original_save(operation)
            if operation.phase == "policy_committed":
                raise OSError("synthetic interruption")

        with monkeypatch.context() as patch:
            patch.setattr(service.operations, "save", interrupt)
            with pytest.raises(OSError):
                await service.execute(plan)
        foreign = PluginTransitionService(deployment_file=service.deployment_file, operations=service.operations,
            policies=service.policies, instance_id="another_instance", storage_generation="generation_1")
        with pytest.raises(ValueError, match="operation_mismatch"):
            await foreign.resume("registration_1")
        staged = service.operations.path / "registration_1" / "target.json"
        changed = _document(_record(plugin_id="different"))
        atomic_plugin_deployment(staged, changed)
        assert document_digest(changed) != plan.operation.target_deployment_sha256
        with pytest.raises(ValueError, match="staging_changed"):
            await service.resume("registration_1")
        assert memory.rows["research"].revision == 1
        assert plugin_transition_marker(service.deployment_file).exists()
        atomic_plugin_deployment(staged, plan.target.document)
        assert (await service.resume("registration_1")).state == "completed"
        receipt_path = staged.parent / "operation.json"
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        for state, phase in (("completed", "staged"), ("running", "completed"),
                             ("pending", "policy_committed"), ("failed", "staged"), ("interrupted", "staged")):
            atomic_private_json(receipt_path, {**receipt, "state": state, "phase": phase})
            with pytest.raises(PluginConfigurationError, match="plugin_operation_document_invalid"):
                await service.resume("registration_1")
        atomic_private_json(receipt_path, receipt)
        marker = plugin_transition_marker(service.deployment_file)
        marker.symlink_to(tmp_path / "missing-marker")
        with pytest.raises(ValueError, match="不得包含链接"):
            await service.resume("registration_1")
        assert marker.is_symlink() and not marker.exists()
        assert memory.rows["research"].revision == 1

    asyncio.run(scenario())
