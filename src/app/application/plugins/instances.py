"""已准入 MCP 实例的在线登记、修订对账和恢复。宿主提供准入与运行事实。"""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Protocol

from pydantic import JsonValue

from agent_contracts.plugins.models import document_digest
from app.application.plugins.configuration_policy import (
    PluginConfigurationConflict,
    PluginConfigurationInvalid,
    PluginConfigurationNotFound,
    PluginPolicyStore,
    apply_saved_configuration,
)
from app.schemas.context import TrustedContext
from app.schemas.mcp_configuration import McpPluginConfiguration
from app.schemas.mcp_instances import (
    McpImportChange,
    McpImportCommit,
    McpImportPreview,
    McpImportReceipt,
    McpInstanceFile,
    McpInstanceStatus,
    McpTrialReceipt,
    McpTrialRequest,
    McpUnchangedImport,
)
from app.schemas.plugin_configuration import PluginConfigurationRevision


class McpInstanceHost(Protocol):
    """实例登记使用的宿主事实与操作边界；不代替策略库的持久化修订。"""

    def profiles(self) -> dict[str, McpPluginConfiguration]:
        """按档案列出宿主允许登记的初始策略。"""

    def admission_digest(self, plugin_id: str, policy: McpPluginConfiguration) -> str:
        """核对策略与准入档案，返回用于绑定预览的档案摘要。"""

    def runtime_digest(self, plugin_id: str, policy: McpPluginConfiguration) -> str:
        """给出组合后运行配置的身份，供修订对账。"""

    def install_revision(self, revision: PluginConfigurationRevision, operation_id: str | None) -> bool:
        """以原操作号交付已保存修订，返回是否新提交资源操作。"""

    def apply_receipt(self, row: PluginConfigurationRevision, operation_id: str) -> McpImportReceipt:
        """按保存修订核对资源操作身份，并区分尚无宿主回执的修订。"""

    def status_for(self, plugin_id: str) -> dict[str, object]:
        """返回当前运行状态和生效配置的身份。"""

    def completed_digests(self, plugin_id: str) -> set[str]:
        """只返回有成功应用记录的配置摘要。"""

    def test_tools(
        self, plugin_id: str, policy: McpPluginConfiguration, viewer: TrustedContext | None = None
    ) -> dict[str, dict[str, JsonValue]]:
        """返回准入范围内的试调工具参数；提供主体时还须核对其授权。"""

    def require_free_operation(self, operation_id: str) -> None:
        """拒绝覆盖已经由其他操作占用的编号。"""

    def unchanged_import(self, operation_id: str) -> McpUnchangedImport | None:
        """按操作号查找未改变策略的导入记录。"""

    def record_unchanged(self, record: McpUnchangedImport) -> None:
        """保存未改变策略的回执，不生成新的策略修订。"""

    async def trial(
        self,
        current: PluginConfigurationRevision,
        body: McpTrialRequest,
        requested_by: str,
        authorized: Callable[[], Awaitable[TrustedContext]],
    ) -> McpTrialReceipt:
        """在已生效修订上试调，发送前重新确认主体权限。"""

    def trial_receipt(self, plugin_id: str, operation_id: str, requested_by: str) -> McpTrialReceipt:
        """只读取与实例和申请人同时匹配的试调回执。"""


class McpInstanceRegistry:
    """把实例文件、持久化策略和宿主回执关联到同一修订及操作号。"""

    def __init__(self, store: PluginPolicyStore, host: McpInstanceHost, lock: asyncio.Lock) -> None:
        self.store, self.host, self.lock = store, host, lock

    async def export(self, plugin_id: str) -> McpInstanceFile:
        """导出已保存的实例策略，不包含宿主凭据和运行状态。"""
        row = await self.store.latest(plugin_id)
        if not isinstance(row.configuration, McpPluginConfiguration):
            raise PluginConfigurationInvalid("该实例不使用 MCP 策略。")
        return McpInstanceFile(plugin_id=plugin_id, configuration=row.configuration)

    async def _plan(self, document: McpInstanceFile) -> tuple[McpImportPreview, McpPluginConfiguration]:
        plugin_id, policy = document.plugin_id, document.configuration
        profile = policy.admission_profile_ref
        try:
            old = await self.store.latest(plugin_id)
        except PluginConfigurationNotFound:
            old = None
        if old and (
            not isinstance(old.configuration, McpPluginConfiguration)
            or old.configuration.admission_profile_ref != profile
        ):
            raise PluginConfigurationInvalid("该 ID 已绑定其他实例或准入档案，请选择新 ID。")
        if old is None and policy.enabled:
            policy = policy.model_copy(update={"enabled": False})
        if len(policy.model_dump_json().encode("utf-8")) > 65536:
            raise PluginConfigurationInvalid("插件配置超过单条修订上限")
        digest = self.host.admission_digest(plugin_id, policy)
        before = {} if old is None else old.configuration.model_dump(mode="json")
        after = policy.model_dump(mode="json")
        changes = [
            McpImportChange(field=field, before=before.get(field), after=value)
            for field, value in after.items()
            if value != before.get(field)
        ]
        revision = old.revision if old else 0
        proof = document_digest([plugin_id, revision, digest, after])
        return McpImportPreview(
            action="create" if old is None else "update" if changes else "unchanged",
            preview_digest=proof,
            expected_revision=revision,
            changes=changes,
        ), policy

    async def preview(self, document: McpInstanceFile) -> McpImportPreview:
        """依据当前修订生成可提交的预览，不改变实例。"""
        async with self.lock:
            preview, _ = await self._plan(document)
            return preview

    async def commit(self, body: McpImportCommit, actor: str) -> McpImportReceipt:
        """按主体和操作号重放回执；新操作须重新核对修订和预览摘要。"""
        marker = "mcp-import:" + document_digest([actor, body.operation_id])
        async with self.lock:
            identical = self.host.unchanged_import(body.operation_id)
            if identical is not None:
                if identical.requested_by != actor or identical.request_digest != document_digest(
                    body.model_dump(mode="json")
                ):
                    raise PluginConfigurationConflict("此操作编号已经用于另一项变更。")
                return identical.receipt()
            previous = await self.store.import_revision(marker)
            if previous is not None:
                wanted = body.document.configuration.model_copy(
                    update={"enabled": body.document.configuration.enabled if body.expected_revision else False}
                )
                if (
                    previous.plugin_id != body.document.plugin_id
                    or previous.revision != body.expected_revision + 1
                    or previous.configuration != wanted
                ):
                    raise PluginConfigurationConflict("此操作编号已经用于另一项变更。")
                return await self._receipt_for(previous, body.operation_id)
            preview, policy = await self._plan(body.document)
            if (preview.expected_revision, preview.preview_digest) != (body.expected_revision, body.preview_digest):
                raise PluginConfigurationConflict("配置或宿主准入已改变，请重新预览。")
            plugin_id = body.document.plugin_id
            if preview.action == "unchanged":
                self.host.require_free_operation(body.operation_id)
                record = McpUnchangedImport(
                    operation_id=body.operation_id,
                    requested_by=actor,
                    plugin_id=plugin_id,
                    revision=preview.expected_revision,
                    request_digest=document_digest(body.model_dump(mode="json")),
                )
                self.host.record_unchanged(record)
                return record.receipt()
            row = await self._save(plugin_id, policy, preview, body.operation_id, marker)
            submitted = row.application_status == "submitted"
            return McpImportReceipt(
                plugin_id=row.plugin_id, saved_revision=row.revision, operation_id=body.operation_id,
                state="pending" if submitted else "saved", phase="queued" if submitted else "awaiting_apply",
            )

    async def update_policy(
        self, plugin_id: str, policy: McpPluginConfiguration, expected_revision: int, operation_id: str, actor: str
    ) -> PluginConfigurationRevision:
        """已登记实例的表单与文件共用准入校验、无变化判断和保存生效路径；调用方持写锁。"""
        preview, normalized = await self._plan(McpInstanceFile(plugin_id=plugin_id, configuration=policy))
        if preview.action == "create":
            raise PluginConfigurationNotFound("实例尚未登记。")
        if preview.expected_revision != expected_revision:
            raise PluginConfigurationConflict("配置已更新，请重新读取。")
        if preview.action == "unchanged":
            return await self.store.latest(plugin_id)
        return await self._save(plugin_id, normalized, preview, operation_id, actor)

    async def _save(
        self, plugin_id: str, policy: McpPluginConfiguration, preview: McpImportPreview, operation_id: str, actor: str
    ) -> PluginConfigurationRevision:
        if preview.expected_revision >= 2**53 - 1:
            raise PluginConfigurationInvalid("插件配置修订无法继续递增")
        self.host.require_free_operation(operation_id)
        row = await self.store.append(plugin_id, policy, expected_revision=preview.expected_revision, modified_by=actor)
        return apply_saved_configuration(row, operation_id, self.host.install_revision)

    async def receipt(self, plugin_id: str, operation_id: str, actor: str) -> McpImportReceipt:
        """仅返回该账户在指定实例上提交的导入操作。"""
        identical = self.host.unchanged_import(operation_id)
        if identical is not None and (identical.requested_by, identical.plugin_id) == (actor, plugin_id):
            return identical.receipt()
        row = await self.store.import_revision("mcp-import:" + document_digest([actor, operation_id]))
        if row is None or row.plugin_id != plugin_id:
            raise PluginConfigurationNotFound("找不到此实例和操作主体的登记回执。")
        return await self._receipt_for(row, operation_id)

    async def _receipt_for(self, row: PluginConfigurationRevision, operation_id: str) -> McpImportReceipt:
        receipt = self.host.apply_receipt(row, operation_id)
        if receipt.state in {"saved", "interrupted"}:
            state = await self.status(row.plugin_id)
            runtime = self.host.status_for(row.plugin_id)
            if (state.active_revision == state.saved_revision == row.revision
                    and state.state in {"ready", "disabled"}
                    and not runtime.get("management_pending") and not runtime.get("cleanup_pending")):
                return receipt.model_copy(
                    update={"state": "completed", "phase": "restart_reconciled", "error_code": None}
                )
        return receipt

    async def _state(
        self, plugin_id: str, viewer: TrustedContext | None = None
    ) -> tuple[McpInstanceStatus, PluginConfigurationRevision | None]:
        latest = await self.store.latest(plugin_id)
        if not isinstance(latest.configuration, McpPluginConfiguration):
            raise PluginConfigurationNotFound("MCP 实例尚未登记。")
        runtime = self.host.status_for(plugin_id)
        active = runtime.get("active_revision")
        if runtime["state"] == "disabled" and not runtime["management_pending"]:
            active = runtime["desired_revision"]
        successes = self.host.completed_digests(plugin_id) if runtime["state"] == "failed" else set()
        def runtime_digest(row: PluginConfigurationRevision) -> str | None:
            if isinstance(row.configuration, McpPluginConfiguration):
                try:
                    return self.host.runtime_digest(plugin_id, row.configuration)
                except (ValueError, PluginConfigurationInvalid):
                    pass
            return None

        current_number = latest.revision if active is not None and runtime_digest(latest) == active else None
        recovery = None
        if successes or active is not None and current_number is None:
            for row in await self.store.revisions(plugin_id):
                if row.revision >= latest.revision or (digest := runtime_digest(row)) is None:
                    continue
                if digest == active and current_number is None:
                    current_number = row.revision
                if digest in successes and recovery is None:
                    recovery = row
                if (current_number is not None or active is None) and (not successes or recovery is not None):
                    break
        error_code = runtime.get("error_code")
        return McpInstanceStatus(
            saved_revision=latest.revision,
            active_revision=current_number,
            recoverable_revision=recovery.revision if recovery else None,
            state=str(runtime["state"]),
            error_code=error_code if isinstance(error_code, str) else None,
            test_tools=self.host.test_tools(plugin_id, latest.configuration, viewer)
            if runtime["state"] == "ready" and current_number == latest.revision
            else {},
        ), recovery

    async def status(self, plugin_id: str, viewer: TrustedContext | None = None) -> McpInstanceStatus:
        """对照策略和实际运行修订，按当前主体展示可试调工具。"""
        state, _ = await self._state(plugin_id, viewer)
        return state

    async def recovery_file(self, plugin_id: str) -> McpInstanceFile:
        """导出失败实例仍符合准入的最近成功修订，不自动覆盖当前策略。"""
        state, row = await self._state(plugin_id)
        if state.state != "failed" or row is None or not isinstance(row.configuration, McpPluginConfiguration):
            raise PluginConfigurationConflict("没有可在当前准入下恢复的成功修订。")
        return McpInstanceFile(plugin_id=plugin_id, configuration=row.configuration)
