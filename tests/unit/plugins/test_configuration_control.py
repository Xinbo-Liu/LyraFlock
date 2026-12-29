"""插件受管配置、持久回执与控制派发测试；文件安全底层由既有专门用例验证。"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import stat
import sys
from collections.abc import Coroutine
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from agent_contracts.foundation.exceptions import preserve_boundary_control_flow
from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.plugins.management import PLUGIN_MANAGEMENT_SCHEMA, PluginControlError, PluginProbeOperation
from agent_contracts.plugins.models import PluginConfiguration, PluginFailure, PluginRuntimePort
from agent_contracts.plugins.paths import plugin_instance_id
from app.application.plugins.configuration_policy import PluginConfigurationInvalid
from app.application.plugins.manager import PluginManager, PluginOperation
from app.infrastructure.plugins.configuration import (
    PluginConfigurationError,
    PluginDeploymentStore,
    PluginOperationStore,
    atomic_private_json,
    exclusive_private_lock,
)
from app.infrastructure.plugins.control import _MAX_FRAME, PluginControlClient, PluginControlServer
from app.schemas.plugin_configuration import (
    OcrModelPolicyPatch,
    PluginActivationConfiguration,
    PluginConfigurationRevision,
    PluginConfigurationUpdate,
)
from app.schemas.plugin_configuration import PluginConfiguration as PluginPolicy
from internal_plugins.ocr.models import NativeOcrParameters, OcrModelPolicy, OcrPluginConfiguration
from tests.plugin_test_support import MemoryPluginPolicies, Provider, control_policies

pytestmark = pytest.mark.usefixtures("prevalidated_windows_private_acl")


class _DisabledProvider:
    """关闭状态仍具有可校验的已登记实现；本组控制测试不需要打开业务资源。"""

    implementation_ref = "sample_v1"

    def validate(self, configuration: PluginConfiguration) -> None:
        """接受测试构造的无业务配置。"""

    async def open(self, configuration: PluginConfiguration) -> PluginRuntimePort:
        """测试如果错误启动关闭的插件，立即失败。"""
        raise AssertionError("disabled plugin must not open")


def _store(tmp_path: Path) -> PluginDeploymentStore:
    """准备私有配置，不引入环境变量或真实认证材料。"""
    path = tmp_path / "plugins.json"
    atomic_private_json(path, {"schema": 2, "plugins": [{"plugin_id": "sample", "implementation_ref": "sample_v1",
        "configuration": {}, "credential_refs": {"token": "sample-token"}}]})
    return PluginDeploymentStore(path)


@pytest.mark.skipif(os.name != "posix", reason="真实创建模式与 umask 属于 POSIX 文件边界")
def test_plugin_private_state_sets_its_creation_permissions(tmp_path: Path) -> None:
    """部署文件、操作锁及回执落实权限；启用状态不再写回部署文件。"""
    previous = os.umask(0o777)
    try:
        store = _store(tmp_path)
        operations = PluginOperationStore(tmp_path / "operations")
        operation = PluginOperation("operation_one", "sample", "disable", store.get("sample").revision)
        operations.save(operation)
        operations.recover_interrupted()
        recovered = operations.load(operation.operation_id)
        assert isinstance(recovered, PluginOperation)
        assert recovered.state == "interrupted"
        assert stat.S_IMODE(operations.path.stat().st_mode) == 0o700
        lock = tmp_path / "operation.lock"
        with exclusive_private_lock(lock):
            pass
        paths = (store.path, lock, operations.path / "operation_one.json")
        assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in paths)
        lock.chmod(0o660)
        with (
            pytest.raises(PluginConfigurationError, match="plugin_lock_permissions_invalid"),
            exclusive_private_lock(lock),
        ):
            pass
    finally:
        os.umask(previous)


@pytest.mark.parametrize("change", ["extra", "duplicate", "traversal", "schema_bool"])
def test_configuration_rejects_unknown_fields_and_unsafe_references(tmp_path: Path, change: str) -> None:
    """整体格式、身份去重和秘密引用均严格检查，不保留可扩大权限的自由字段。"""
    store = _store(tmp_path)
    document = json.loads(store.path.read_text(encoding="utf-8"))
    if change == "extra":
        document["plugins"][0]["token"] = "不允许的配置字段"
    elif change == "duplicate":
        document["plugins"].append(document["plugins"][0])
    elif change == "traversal":
        document["plugins"][0]["credential_refs"]["token"] = "../outside"
    else:
        document["schema"] = True
    atomic_private_json(store.path, document)
    with pytest.raises(PluginConfigurationError):
        store.load()


def test_credential_resolver_is_confined_to_same_directory_secrets(tmp_path: Path) -> None:
    """合法凭证只从独立私密文件读取，绝对路径和路径遍历均在读取前拒绝。"""
    store = _store(tmp_path)
    secrets = tmp_path / "secrets"
    secrets.mkdir(mode=0o700)
    secret = secrets / "sample-token"
    secret.write_text("synthetic-plugin-token\n", encoding="utf-8")
    secret.chmod(0o600)
    assert store.resolve_credential("sample-token") == "synthetic-plugin-token"
    for reference in ("../outside", str(secret), "env:TOKEN"):
        with pytest.raises(PluginConfigurationError):
            store.resolve_credential(reference)


def test_control_reloads_config_and_reuses_receipt_by_full_request_identity(tmp_path: Path) -> None:
    """部署绑定不由管理请求改写；重复 ID 返回同一回执，换部署绑定后不得复用原 ID。"""
    async def scenario() -> None:
        store = _store(tmp_path)
        operations = PluginOperationStore(tmp_path / "operations")
        manager = PluginManager((_DisabledProvider(),), operation_sink=operations.save)
        await manager.start(binding.runtime_configuration(enabled=False) for binding in store.load())
        policies, resolve = control_policies(store, manager)
        server = PluginControlServer(
            manager,
            store,
            runtime_root=tmp_path,
            instance_id="fixture",
            operations=operations,
            policies=policies,
            runtime_configuration=resolve,
        )
        configuration = store.get("sample").runtime_configuration(enabled=False)
        request = {"schema": PLUGIN_MANAGEMENT_SCHEMA,
            "instance_id": "fixture", "action": "disable", "plugin_id": "sample",
                   "operation_id": "operation_one", "expected_revision": configuration.revision}
        for old in ({key: value for key, value in request.items() if key != "schema"},
                    {**request, "schema": "lyraflockPluginManagement/v2"}):
            with pytest.raises(ValueError):
                await server.dispatch(old)
        for identity in ("", "请求"):
            with pytest.raises(ValueError, match="plugin_operation_identity_invalid"):
                await server.dispatch({**request, "operation_id": identity})
            with pytest.raises(PluginConfigurationError, match="plugin_operation_identity_invalid"):
                operations.load(identity)
        assert not manager.status()[0]["management_pending"] and not operations.path.exists()
        pending = await server.dispatch(request)
        assert isinstance(pending, dict) and pending["state"] == "pending"
        completed = await manager.wait("operation_one")
        assert completed.state == "completed"
        assert await server.dispatch(request) == await server.dispatch({"schema": PLUGIN_MANAGEMENT_SCHEMA,
            "instance_id": "fixture", "action": "operation",
                                                           "operation_id": "operation_one"})
        wrong = {**request, "instance_id": "other"}
        with pytest.raises(PluginControlError, match="instance_mismatch"):
            await server.dispatch(wrong)
        document = json.loads(store.path.read_text(encoding="utf-8"))
        document["plugins"][0]["configuration"] = {"changed": True}
        atomic_private_json(store.path, document)
        request["expected_revision"] = store.get("sample").runtime_configuration(enabled=False).revision
        with pytest.raises(PluginControlError, match="operation_conflict"):
            await server.dispatch(request)
        with pytest.raises(ValueError):
            await server.dispatch({**request, "configuration": {"endpoint": "untrusted"}})
        await manager.aclose()
    asyncio.run(scenario())


def test_control_ocr_model_patch_and_enable_preserve_one_policy_revision(tmp_path: Path) -> None:
    """CLI 配置和启停共用受限补丁；启用不能带回旧模型字段。"""
    async def scenario() -> None:
        path = tmp_path / "plugins.json"
        atomic_private_json(path, {"schema": 2, "plugins": [{"plugin_id": "ocr", "implementation_ref": "sample_v1",
            "configuration": {}, "credential_refs": {}}]})
        store = PluginDeploymentStore(path)
        operations = PluginOperationStore(tmp_path / "operations")
        manager = PluginManager((Provider(),), operation_sink=operations.save)
        await manager.start(binding.runtime_configuration(enabled=False) for binding in store.load())
        policies, resolve = control_policies(store, manager)
        original = OcrPluginConfiguration(enabled=False, default_model="native", models=(
            OcrModelPolicy(model_ref="native", parameters=NativeOcrParameters(max_new_tokens=1024)),
        ))
        policies._store = MemoryPluginPolicies({"ocr": original})
        server = PluginControlServer(manager, store, runtime_root=tmp_path, instance_id="fixture",
            operations=operations, policies=policies, runtime_configuration=resolve)
        model_patch = OcrModelPolicyPatch(
            default_model="native", models=(original.models[0].model_copy(update={
                "parameters": NativeOcrParameters(max_new_tokens=2048),
            }),),
        )
        candidate = PluginConfigurationUpdate(expected_revision=1, configuration=model_patch)
        base = {"schema": PLUGIN_MANAGEMENT_SCHEMA, "instance_id": "fixture", "plugin_id": "ocr"}
        try:
            saved = await server.dispatch({**base, "action": "configure", "operation_id": "ocr_models",
                "configuration": candidate.model_dump(mode="json")})
            assert isinstance(saved, dict) and saved["revision"] == 2 and saved["application_status"] == "submitted"
            await manager.wait("ocr_models")
            current = await policies.current("ocr")
            enabled = await server.dispatch({**base, "action": "enable", "operation_id": "ocr_enable",
                "expected_revision": resolve(current).revision})
            assert isinstance(enabled, dict) and enabled["action"] == "enable"
            assert (await manager.wait("ocr_enable")).state == "completed"
            final = await policies.current("ocr")
            assert final.revision == 3 and isinstance(final.configuration, OcrPluginConfiguration)
            assert final.configuration.enabled and final.configuration.models == model_patch.models
            assert final.application_status == "not_requested"

            def unavailable(_revision: PluginConfigurationRevision, _operation_id: str | None) -> bool:
                raise PluginConfigurationInvalid("fixture unavailable")

            policies._apply = unavailable
            disabled = await server.dispatch({**base, "action": "disable", "operation_id": "ocr_disable",
                "expected_revision": resolve(final).revision})
            assert isinstance(disabled, dict) and disabled["revision"] == 4
            assert disabled["application_status"] == "unavailable"
            assert not (await policies.current("ocr")).configuration.enabled
        finally:
            await manager.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("same_operation", [True, False])
def test_configure_serializes_refresh_identity_and_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, same_operation: bool,
) -> None:
    """保存等待提交时刷新不得抢占 ID 或采用旧策略；只有先完成的操作拥有对应回执。"""
    async def scenario() -> None:
        store, provider = _store(tmp_path), Provider()
        operations = PluginOperationStore(tmp_path / "operations")
        manager = PluginManager((provider,), operation_sink=operations.save)
        await manager.start(binding.runtime_configuration(enabled=True) for binding in store.load())
        policies, resolve = control_policies(store, manager, enabled=True)
        server = PluginControlServer(manager, store, runtime_root=tmp_path, instance_id="fixture",
            operations=operations, policies=policies, runtime_configuration=resolve)
        current = await policies.current("sample")
        base = {"schema": PLUGIN_MANAGEMENT_SCHEMA, "instance_id": "fixture", "plugin_id": "sample"}
        if same_operation:
            refresh = {**base, "action": "refresh", "operation_id": "original_refresh",
                       "expected_revision": resolve(current).revision}
            await server.dispatch(refresh)
            assert (await manager.wait("original_refresh")).state == "completed"
            assert await server.dispatch(refresh) == await server.dispatch({"schema": PLUGIN_MANAGEMENT_SCHEMA,
                "instance_id": "fixture", "action": "operation", "operation_id": "original_refresh"})
        resources_before_save = len(provider.resources)
        entered, release = asyncio.Event(), asyncio.Event()
        append = policies._store.append

        async def delayed_append(plugin_id: str, configuration: PluginPolicy, *, expected_revision: int,
                                 modified_by: str) -> PluginConfigurationRevision:
            entered.set()
            await release.wait()
            return await append(plugin_id, configuration, expected_revision=expected_revision, modified_by=modified_by)

        monkeypatch.setattr(policies._store, "append", delayed_append)
        writer = asyncio.create_task(server.dispatch({**base, "action": "configure", "operation_id": "saved_policy",
            "configuration": {"expected_revision": current.revision,
                "configuration": PluginActivationConfiguration(enabled=False).model_dump(mode="json")}}))
        tasks = [writer]
        try:
            await entered.wait()
            identity = "saved_policy" if same_operation else "refresh_policy"
            refresher = asyncio.create_task(server.dispatch({**base, "action": "refresh", "operation_id": identity,
                "expected_revision": resolve(current).revision}))
            tasks.append(refresher)
            await asyncio.sleep(0)
            assert not refresher.done()
            release.set()
            await writer
            conflict = "operation_conflict" if same_operation else "configuration_conflict"
            with pytest.raises(PluginControlError, match=conflict):
                await refresher
            assert (await manager.wait("saved_policy")).state == "completed"
            saved = await policies.current("sample")
            assert saved.revision == current.revision + 1 and not saved.configuration.enabled
            operation = operations.load("saved_policy")
            assert isinstance(operation, PluginOperation) and operation.action == "disable"
            assert len(provider.resources) == resources_before_save
            if not same_operation:
                assert operations.load(identity) is None
        finally:
            release.set()
            await asyncio.gather(*tasks, return_exceptions=True)
            await manager.aclose()

    asyncio.run(scenario())


def test_control_history_query_does_not_replay_interrupted_operation(tmp_path: Path) -> None:
    """新 manager 仍能查询旧中断回执；重发原 ID 不创建新的后台任务。"""
    async def scenario() -> None:
        store = _store(tmp_path)
        configuration = store.get("sample").runtime_configuration(enabled=False)
        operations = PluginOperationStore(tmp_path / "operations")
        operations.save(PluginOperation("operation_old", "sample", "disable", configuration.revision))
        operations.recover_interrupted()
        manager = PluginManager((_DisabledProvider(),), operation_sink=operations.save)
        await manager.start(binding.runtime_configuration(enabled=False) for binding in store.load())
        policies, resolve = control_policies(store, manager)
        server = PluginControlServer(
            manager,
            store,
            runtime_root=tmp_path,
            instance_id="fixture",
            operations=operations,
            policies=policies,
            runtime_configuration=resolve,
        )
        receipt = await server.dispatch({"schema": PLUGIN_MANAGEMENT_SCHEMA,
            "instance_id": "fixture", "action": "disable", "plugin_id": "sample",
            "operation_id": "operation_old", "expected_revision": configuration.revision})
        assert isinstance(receipt, dict) and receipt["state"] == "interrupted"
        assert operations.load("operation_old") == replace(
            PluginOperation("operation_old", "sample", "disable", configuration.revision),
            state="interrupted", phase="restart", error_code="plugin_interrupted")
        assert operations.load("missing") is None
        await manager.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("failure_type,fail_terminal_write", (
    (RuntimeError, False), (RuntimeError, True), (SystemExit, True), (asyncio.CancelledError, True),
))
def test_task_creation_failure_preserves_receipt_and_other_admission_barriers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_type: type[BaseException], fail_terminal_write: bool,
) -> None:
    """调度拒绝保留同 ID 失败回执；双失败保留原控制流，且不能释放其他已受理操作的屏障。"""
    async def scenario() -> None:
        configuration = _store(tmp_path).get("sample").runtime_configuration(enabled=False)
        operations = PluginOperationStore(tmp_path / "operations")
        scheduling_error, persistence_error = failure_type("task creation failed"), OSError("receipt write failed")
        operation_id = "schedule_failure"

        def persist(operation: PluginOperation | PluginProbeOperation) -> None:
            """pending 真实落盘，必要时只拒绝本操作的终态写入。"""
            if operation.operation_id == operation_id and operation.state == "failed" and fail_terminal_write:
                raise persistence_error
            operations.save(operation)

        manager = PluginManager((_DisabledProvider(),), operation_sink=persist)
        await manager.start((configuration,))
        preceding = manager.submit("disable", configuration, operation_id="preceding_operation")
        created: list[Coroutine[Any, Any, None]] = []
        original_apply = manager._apply

        def record_apply(operation: PluginOperation, desired: PluginConfiguration,
                         validation_failure: str | None, admission_epoch: int) -> Coroutine[Any, Any, None]:
            """保留原应用协程本身，用其真实终态验证创建失败没有遗留未关闭协程。"""
            coroutine = original_apply(operation, desired, validation_failure, admission_epoch)
            created.append(coroutine)
            return coroutine

        def reject_creation(_coroutine: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
            """在事件循环任务分配边界注入失败，不执行或替代应用协程。"""
            raise scheduling_error

        try:
            with monkeypatch.context() as patch:
                patch.setattr(manager, "_apply", record_apply)
                patch.setattr(asyncio, "create_task", reject_creation)
                with pytest.raises(BaseException) as caught:
                    manager.submit("disable", configuration, operation_id=operation_id)
            if fail_terminal_write:
                assert isinstance(caught.value, BaseExceptionGroup)
                assert caught.value.exceptions == (scheduling_error, persistence_error)
            else:
                assert caught.value is scheduling_error
            assert len(created) == 1 and inspect.getcoroutinestate(created[0]) == inspect.CORO_CLOSED
            receipt = await manager.wait(operation_id)
            assert (receipt.state, receipt.error_code) == ("failed", "plugin_operation_schedule_failed")
            assert manager.submit("disable", configuration, operation_id=operation_id) == receipt
            durable = operations.load(operation_id)
            assert isinstance(durable, PluginOperation)
            assert durable.state == ("pending" if fail_terminal_write else "failed")
            assert manager.status()[0]["management_pending"] is True
            assert (await manager.wait(preceding.operation_id)).state == "completed"
            assert manager.status()[0]["management_pending"] is False
        finally:
            for coroutine in created:
                coroutine.close()
            await asyncio.gather(manager.aclose(), return_exceptions=True)

    asyncio.run(scenario())


@pytest.mark.parametrize("fail_terminal_write", (False, True))
def test_initial_progress_failure_preserves_a_queryable_terminal_receipt(
    tmp_path: Path, fail_terminal_write: bool,
) -> None:
    """首个 running 写入失败须进入失败终态；持续写入失败保持可见，不能把磁盘 pending 当成功。"""
    async def scenario() -> None:
        configuration = _store(tmp_path).get("sample").runtime_configuration(enabled=False)
        operations = PluginOperationStore(tmp_path / "operations")
        failure = OSError("receipt progress write failed")

        def persist(operation: PluginOperation | PluginProbeOperation) -> None:
            """真实保存受理记录，再模拟短暂或持续的进度落盘故障。"""
            if operation.state == "running" or fail_terminal_write and operation.state == "failed":
                raise failure
            operations.save(operation)

        manager = PluginManager((_DisabledProvider(),), operation_sink=persist)
        await manager.start((configuration,))
        operation = manager.submit("disable", configuration, operation_id="progress_failure")
        try:
            if fail_terminal_write:
                with pytest.raises(OSError) as caught:
                    await manager.wait(operation.operation_id)
                assert caught.value is failure
            else:
                assert (await manager.wait(operation.operation_id)).state == "failed"
            receipt = manager.operation(operation.operation_id)
            assert receipt.state == "failed" and not manager.status()[0]["management_pending"]
            durable = operations.load(operation.operation_id)
            assert isinstance(durable, PluginOperation)
            assert durable.state == ("pending" if fail_terminal_write else "failed")
            assert manager.submit("disable", configuration, operation_id=operation.operation_id) == receipt
            assert await manager.wait(operation.operation_id) == receipt
        finally:
            await asyncio.gather(manager.aclose(), return_exceptions=True)

    asyncio.run(scenario())


@pytest.mark.parametrize("observation,fail_terminal_write", (
    ("poll", False), ("wait", False), ("cancel", False), ("poll", True),
))
def test_background_control_failure_is_receipted_and_delivered_after_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, observation: str, fail_terminal_write: bool,
) -> None:
    """轮询能读取失败终态；未交付任务由关闭接管，已交付失败不妨碍后续幂等关闭。"""
    async def scenario() -> None:
        store, provider = _store(tmp_path), Provider()
        enabled = store.get("sample").runtime_configuration(enabled=True)
        operations = PluginOperationStore(tmp_path / "operations")
        interruption, persistence_error = SystemExit(31), OSError("terminal receipt unavailable")
        operation_id = "background_control_failure"
        entered, release = asyncio.Event(), asyncio.Event()

        def persist(operation: PluginOperation | PluginProbeOperation) -> None:
            """真实保存进度，仅在指定分支拒绝控制流失败的终态落盘。"""
            if operation.operation_id == operation_id and operation.state == "failed" and fail_terminal_write:
                raise persistence_error
            operations.save(operation)

        manager = PluginManager((provider,), operation_sink=persist)
        await manager.start((enabled,))
        resource = provider.resources[0]
        original_close, close_calls = resource.aclose, 0

        async def close_with_control() -> None:
            """资源首次实际关闭后报告退出；后续关闭保持幂等。"""
            nonlocal close_calls
            close_calls += 1
            if close_calls == 1:
                entered.set()
                await release.wait()
            await original_close()
            if close_calls == 1:
                raise interruption

        monkeypatch.setattr(resource, "aclose", close_with_control)
        disabled = store.get("sample").runtime_configuration(enabled=False)
        policies, resolve = control_policies(store, manager)
        server = PluginControlServer(
            manager,
            store,
            runtime_root=tmp_path,
            instance_id="fixture",
            operations=operations,
            policies=policies,
            runtime_configuration=resolve,
        )
        request = {"schema": PLUGIN_MANAGEMENT_SCHEMA,
            "instance_id": "fixture", "action": "disable", "plugin_id": "sample",
                   "operation_id": operation_id, "expected_revision": disabled.revision}
        await server.dispatch(request)
        observer = asyncio.create_task(manager.wait(operation_id)) if observation != "poll" else None
        try:
            await asyncio.wait_for(entered.wait(), timeout=1)
            if observation == "cancel":
                assert observer is not None
                observer.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await observer
            release.set()
            async with asyncio.timeout(1):
                while manager.status()[0]["management_pending"]:
                    await asyncio.sleep(0)
            receipt = await server.dispatch(
                {"schema": PLUGIN_MANAGEMENT_SCHEMA,
                    "instance_id": "fixture", "action": "operation", "operation_id": operation_id}
            )
            assert isinstance(receipt, dict) and (receipt["state"], receipt["phase"]) == ("failed", "drain")
            assert receipt["error_code"] == "plugin_drain_failed" and await server.dispatch(request) == receipt
            durable = operations.load(operation_id)
            assert isinstance(durable, PluginOperation)
            assert durable.state == ("running" if fail_terminal_write else "failed")
            with pytest.raises(BaseExceptionGroup) as caught:
                if observation == "wait":
                    assert observer is not None
                    await observer
                else:
                    await manager.aclose()
            assert preserve_boundary_control_flow(caught.value) is interruption
            if fail_terminal_write:
                assert caught.value.subgroup(lambda error: error is persistence_error) is not None
            await manager.aclose()
            assert resource.closed and close_calls == 2 and not manager.has_deferred_cleanup
            assert await manager.wait(operation_id) == manager.operation(operation_id)
        finally:
            release.set()
            if observer is not None:
                await asyncio.gather(observer, return_exceptions=True)
            await asyncio.gather(manager.aclose(), return_exceptions=True)

    asyncio.run(scenario())


def test_instance_identity_includes_storage_generation_and_configuration(tmp_path: Path) -> None:
    """相同容器目录不能使两个部署实例或另一份配置成为相同身份。"""
    root, configuration = tmp_path / "plugins", tmp_path / "plugins.json"
    first = plugin_instance_id(root, "generation_one", configuration)
    assert first != plugin_instance_id(root, "generation_two", configuration)
    assert first != plugin_instance_id(root, "generation_one", tmp_path / "other.json")


@pytest.mark.parametrize("case", ("limit", "oversized", "classified", "ordinary", "drain_deadline",
                                 "error_drain_deadline", "close_deadline", "server_cancel"))
def test_control_frame_limits_and_safe_failure_projection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    """单帧读写和关闭共用截止；取消释放连接所有者，普通异常正文不进入回执。"""
    async def scenario() -> None:
        manager = PluginManager(())
        server = PluginControlServer(manager, PluginDeploymentStore(tmp_path / "plugins.json"),
                                     runtime_root=tmp_path, instance_id="fixture")
        server._server = Mock(is_serving=lambda: True, wait_closed=AsyncMock())
        # 内核身份由真实 Linux socket 用例验证，本组只验证帧边界及派发。
        monkeypatch.setattr("app.infrastructure.plugins.control.os.geteuid", lambda: 1000, raising=False)
        monkeypatch.setattr("app.infrastructure.plugins.control._peer_uid", lambda _writer: 1000)
        request = json.dumps({"schema": PLUGIN_MANAGEMENT_SCHEMA, "instance_id": "fixture", "action": "status"})
        if case in {"classified", "ordinary", "error_drain_deadline"}:
            async def fail(_document: object) -> object:
                if case in {"classified", "error_drain_deadline"}:
                    raise PluginFailure("fixture_validation_failed", "synthetic-private-exception")
                raise RuntimeError("synthetic-private-exception")
            monkeypatch.setattr(server, "dispatch", fail)
        entered, release = asyncio.Event(), asyncio.Event()
        connection: asyncio.Task[None] | None = None
        closing: asyncio.Task[None] | None = None
        async def blocked() -> None:
            entered.set()
            await release.wait()
        try:
            size = _MAX_FRAME + (case == "oversized")
            reader = asyncio.StreamReader(limit=_MAX_FRAME)
            reader.feed_data(request.encode() + b" " * (size - len(request) - 1) + b"\n")
            reader.feed_eof()
            sent: list[bytes] = []
            writer = Mock(write=sent.append,
                drain=AsyncMock(side_effect=blocked if case in {
                    "drain_deadline", "error_drain_deadline", "server_cancel",
                } else None),
                wait_closed=AsyncMock(side_effect=blocked if case in {"close_deadline", "server_cancel"} else None))
            if case.endswith("deadline") or case == "server_cancel":
                if case.endswith("deadline"):
                    original_timeout, original_timeout_at = asyncio.timeout, asyncio.timeout_at
                    monkeypatch.setattr(asyncio, "timeout", lambda _delay: original_timeout(0))
                    monkeypatch.setattr(asyncio, "timeout_at", lambda _deadline: original_timeout_at(
                        asyncio.get_running_loop().time()))
                connection = asyncio.create_task(server._connected(reader, writer))
                await asyncio.wait_for(entered.wait(), timeout=1)
                target = connection
                if case == "server_cancel":
                    closing = asyncio.create_task(server.aclose())
                    target = closing
                done, _ = await asyncio.wait((target,), timeout=0.1)
                assert target in done, "connection owner exceeded its deadline or cancellation"
                await target
                assert not server._connections
                assert len(sent) == 1
                writer.transport.abort.assert_called_once()
                return
            await server._connected(reader, writer)
            error_code = {"oversized": "plugin_control_frame_invalid", "classified": "fixture_validation_failed",
                          "ordinary": "plugin_control_request_failed"}.get(case)
            assert json.loads(sent[0]) == ({"ok": True, "result": []} if error_code is None else {
                "ok": False, "error_code": error_code,
            })
            assert writer.close.called and writer.wait_closed.await_count == 1
            writer.transport.abort.assert_not_called()
        finally:
            release.set()
            if connection is not None and not connection.done():
                connection.cancel()
            await asyncio.gather(*(task for task in (connection, closing) if task is not None), return_exceptions=True)
            await manager.aclose()

    asyncio.run(scenario())


@pytest.mark.skipif(sys.platform != "linux", reason="正式控制端点依赖 Linux SO_PEERCRED")
@pytest.mark.parametrize(("start_error_type", "close_error_type"), [
    (asyncio.CancelledError, None), (asyncio.CancelledError, RuntimeError),
    (RuntimeError, asyncio.CancelledError), (RuntimeError, OSError),
])
def test_control_startup_preserves_startup_and_cleanup_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    start_error_type: type[BaseException], close_error_type: type[BaseException] | None,
) -> None:
    """绑定失败仍释放实例锁；启动与清理的取消或普通失败均交付给资源所有者。"""
    async def scenario() -> None:
        start_error = start_error_type("synthetic control bind failure")
        close_error = None if close_error_type is None else close_error_type("synthetic control close failure")
        store = PluginDeploymentStore(tmp_path / "plugins.json")
        server = PluginControlServer(PluginManager(()), store, runtime_root=tmp_path / "control", instance_id="fixture")
        original_close = server.aclose
        close_calls = 0

        async def bind(*_args: object, **_kwargs: object) -> asyncio.AbstractServer:
            raise start_error

        async def close() -> None:
            """释放真实实例锁后注入清理终态，避免失败用例遗留活动资源。"""
            nonlocal close_calls
            close_calls += 1
            await original_close()
            if close_error is not None:
                raise close_error

        monkeypatch.setattr(asyncio, "start_unix_server", bind)
        monkeypatch.setattr(server, "aclose", close)
        with pytest.raises(start_error_type if close_error is None else BaseExceptionGroup) as caught:
            await server.astart()
        failures = caught.value.exceptions if isinstance(caught.value, BaseExceptionGroup) else (caught.value,)
        assert failures == (start_error,) + (() if close_error is None else (close_error,))
        assert close_calls == 1 and server._lock is None

    asyncio.run(scenario())


@pytest.mark.integration
@pytest.mark.skipif(sys.platform != "linux", reason="正式控制端点依赖 Linux SO_PEERCRED")
def test_private_socket_checks_instance_and_persists_detached_operation(tmp_path: Path) -> None:
    """真实 Unix socket 核验同 UID、实例绑定、操作回执及端点和实例锁的释放。"""
    async def scenario() -> None:
        store = _store(tmp_path)
        root = tmp_path / "control"
        socket_path = root / "plugins.sock"
        lock_path = root / "plugins-control.lock"
        operations = PluginOperationStore(root / "operations")
        manager = PluginManager((_DisabledProvider(),), operation_sink=operations.save)
        policies, resolve = control_policies(store, manager)
        server = PluginControlServer(
            manager,
            store,
            runtime_root=root,
            instance_id="fixture",
            operations=operations,
            policies=policies,
            runtime_configuration=resolve,
        )
        await server.astart()
        try:
            await manager.start(binding.runtime_configuration(enabled=False) for binding in store.load())
            metadata = socket_path.stat(follow_symlinks=False)
            assert stat.S_ISSOCK(metadata.st_mode) and stat.S_IMODE(metadata.st_mode) == 0o600
            with (
                pytest.raises(PluginConfigurationError, match="plugin_configuration_busy"),
                exclusive_private_lock(lock_path),
            ):
                pass
            client = PluginControlClient(root, "fixture", store.path)
            with pytest.raises(PluginControlError, match="instance_mismatch"):
                await PluginControlClient(root, "wrong", store.path).request("status")
            with pytest.raises(PluginControlError, match="configuration_mismatch"):
                await PluginControlClient(root, "fixture", store.path.with_name("another.json")).request("status")
            await client.request("disable", plugin_id="sample", operation_id="socket_operation",
                                 expected_revision=store.get("sample").runtime_configuration(enabled=False).revision)
            assert (await manager.wait("socket_operation")).state == "completed"
            receipt = await client.request("operation", operation_id="socket_operation")
            assert isinstance(receipt, dict) and receipt["state"] == "completed"
            assert operations.load("socket_operation") is not None
        finally:
            await server.aclose()
            await manager.aclose()
        assert not socket_path.exists()
        with exclusive_private_lock(lock_path):
            pass
    asyncio.run(scenario())


def test_deployment_budget_does_not_expand_operation_documents(tmp_path: Path) -> None:
    """整份部署可包含多条受限记录，单条预算和其他受管文档仍是64KiB。"""
    path = tmp_path / "plugins.json"
    records = [{"plugin_id": f"sample{index}", "implementation_ref": "sample.v1",
                "configuration": {"text": "x" * 20000}, "credential_refs": {}} for index in range(4)]
    path.write_text(dumps_canonical_json({"schema": 2, "plugins": records}), encoding="utf-8")
    path.chmod(0o600)
    assert len(PluginDeploymentStore(path).load()) == 4
    with pytest.raises(PluginConfigurationError):
        PluginDeploymentStore(path, max_bytes=65536).load()
    with pytest.raises(PluginConfigurationError, match="plugin_document_too_large"):
        atomic_private_json(tmp_path / "operation.json", {"text": "x" * 65536})
    records[0]["configuration"] = {"text": "x" * 65536}
    path.write_text(dumps_canonical_json({"schema": 2, "plugins": records}), encoding="utf-8")
    with pytest.raises(PluginConfigurationError):
        PluginDeploymentStore(path).load()
