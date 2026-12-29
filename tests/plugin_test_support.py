"""插件生命周期、调用授权与私密配置测试共享的可控资源和合成构造器。"""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from typing import Literal

from agent_contracts.plugins.models import (
    PluginCallContext,
    PluginConfiguration,
    PluginManifest,
    PluginResult,
    PluginToolContribution,
)
from agent_contracts.runtime.tool_catalog import ToolOperation, define_tool
from app.application.plugins.configuration import (
    PluginConfigurationService,
)
from app.application.plugins.configuration_policy import (
    PluginConfigurationConflict,
    PluginConfigurationNotFound,
)
from app.application.plugins.manager import PluginManager
from app.infrastructure.plugins.configuration import PluginDeploymentStore, atomic_private_json
from app.schemas.plugin_configuration import (
    PluginActivationConfiguration,
    PluginConfigurationRevision,
)
from app.schemas.plugin_configuration import (
    PluginConfiguration as PluginPolicy,
)


class Runtime:
    """可阻塞调用和记录关闭的测试资源，不模拟宿主的状态机逻辑。"""

    health_code: str | None = None
    refresh_required = False
    catalog_notifications: Literal["not_applicable", "active", "unavailable", "lost"] = "not_applicable"

    def __init__(self, configuration: PluginConfiguration, *, gate: asyncio.Event | None = None) -> None:
        """配置中的语义版本改变执行绑定，模拟端点或业务身份变化。"""
        self.manifest = PluginManifest(configuration.plugin_id, "1.0.0", configuration.implementation_ref)
        self.contributions: tuple[PluginToolContribution, ...] = (PluginToolContribution(configuration.plugin_id,
            define_tool(tool_ref="sample.query", owner="sample", category="business", description="测试读取",
                parameters={"type": "object", "additionalProperties": False},
                operations=(ToolOperation("execute", authorization="scoped", authorization_ref="sample.query",
                                          required_scopes=("ai.conversations.write",)),)),
            "sample.result.v1", '{"type":"object"}',
            configuration.configuration_json),)
        self.gate, self.called, self.closed = gate, asyncio.Event(), False

    async def invoke(self, tool_ref: str, arguments_json: str, context: PluginCallContext) -> PluginResult:
        """等待测试显式放行，用于验证停用后的在途执行。"""
        self.called.set()
        if self.gate is not None:
            await self.gate.wait()
        assert not self.closed
        return PluginResult("success", "读取完成", "sample.result.v1", '{"value":1}')

    async def aclose(self) -> None:
        """标记资源已经释放。"""
        self.closed = True


class Provider:
    """记录实际资源创建次数，以检测校验失败和幂等请求是否重复打开资源。"""

    implementation_ref = "sample_v1"

    def __init__(self, *, gate: asyncio.Event | None = None) -> None:
        """通过门闩控制运行中的工具。"""
        self.gate = gate
        self.resources: list[Runtime] = []
        self.fail_start = False

    def validate(self, configuration: PluginConfiguration) -> None:
        """一个非法候选不能触碰已经在用的资源。"""
        if "invalid" in configuration.configuration_json:
            raise ValueError("配置不合法")

    async def open(self, configuration: PluginConfiguration) -> Runtime:
        """构造新的独占资源；可显式模拟上游启动失败。"""
        if self.fail_start:
            raise OSError("模拟上游不可达")
        runtime = Runtime(configuration, gate=self.gate)
        self.resources.append(runtime)
        return runtime


def configuration(*, plugin_id: str = "sample", implementation_ref: str = "sample_v1", enabled: bool = True,
                  configuration_json: str = "{}", credential_refs_json: str = "{}") -> PluginConfiguration:
    """提供无秘密的最小合法配置。"""
    return PluginConfiguration(plugin_id, implementation_ref, enabled, configuration_json, credential_refs_json)


async def authorized() -> bool:
    """模拟本次调用已通过宿主的实时权限复核。"""
    return True


def call_context() -> PluginCallContext:
    """每次调用获得独立而有界的绝对截止。"""
    return PluginCallContext("call_1", "trace_1", monotonic() + 10)


def configuration_store(tmp_path: Path) -> PluginDeploymentStore:
    """构造只读部署绑定，启用状态由测试实例策略提供。"""
    path = tmp_path / "plugins.json"
    atomic_private_json(path, {"schema": 2, "plugins": [{"plugin_id": "sample", "implementation_ref": "sample_v1",
        "configuration": {}, "credential_refs": {}}]})
    return PluginDeploymentStore(path)


class MemoryPluginPolicies:
    """无资源策略存储；测试显式初始化，不替代 PostgreSQL 集成校验。"""

    def __init__(self, policies: dict[str, PluginPolicy]) -> None:
        self.rows = {identity: PluginConfigurationRevision(plugin_id=identity, revision=1, configuration=policy,
            created_at=datetime.now(UTC), modified_by="fixture") for identity, policy in policies.items()}
        self.history = list(self.rows.values())

    async def mcp_instances(self) -> tuple[PluginConfigurationRevision, ...]:
        return tuple(row for row in self.rows.values() if row.configuration.kind == "mcp")

    async def revisions(self, plugin_id: str) -> tuple[PluginConfigurationRevision, ...]:
        return tuple(row for row in reversed(self.history) if row.plugin_id == plugin_id)

    async def import_revision(self, modified_by: str) -> PluginConfigurationRevision | None:
        return next((row for row in self.history if row.modified_by == modified_by), None)

    async def latest(self, plugin_id: str) -> PluginConfigurationRevision:
        if plugin_id not in self.rows:
            raise PluginConfigurationNotFound("配置不存在")
        return self.rows[plugin_id]

    async def append(self, plugin_id: str, configuration: PluginPolicy, *,
                     expected_revision: int, modified_by: str) -> PluginConfigurationRevision:
        current = self.rows.get(plugin_id)
        if (0 if current is None else current.revision) != expected_revision:
            raise PluginConfigurationConflict("修订冲突")
        value = PluginConfigurationRevision(plugin_id=plugin_id, revision=expected_revision + 1,
            configuration=configuration, created_at=datetime.now(UTC), modified_by=modified_by)
        self.rows[plugin_id] = value
        self.history.append(value)
        return value


def control_policies(
    store: PluginDeploymentStore, manager: PluginManager, *, enabled: bool = False
) -> tuple[PluginConfigurationService, Callable[[PluginConfigurationRevision], PluginConfiguration]]:
    """将可控策略存储连接到真实管理器，保留资源操作与回执行为。"""
    memory = MemoryPluginPolicies({binding.plugin_id: PluginActivationConfiguration(enabled=enabled)
                                  for binding in store.load()})

    def configuration(revision: PluginConfigurationRevision) -> PluginConfiguration:
        return store.get(revision.plugin_id).runtime_configuration(enabled=revision.configuration.enabled)

    def apply(revision: PluginConfigurationRevision, operation_id: str | None) -> bool:
        manager.submit("enable" if revision.configuration.enabled else "disable", configuration(revision),
                       operation_id=operation_id)
        return True

    return PluginConfigurationService(memory, apply=apply), configuration
