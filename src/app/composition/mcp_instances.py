"""将在线实例操作连接到宿主准入文件、同一运行管理器和持久操作回执。"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import asdict, replace
from hashlib import sha256

from pydantic import JsonValue, TypeAdapter

from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.plugins.models import PluginCallContext, PluginDeploymentBinding, document_digest
from app.application.plugins.authorization import permits_tool_operation
from app.application.plugins.configuration_policy import (
    PluginConfigurationConflict,
    PluginConfigurationInvalid,
    PluginConfigurationNotFound,
)
from app.application.plugins.manager import PluginManager, PluginOperation, PluginUnavailable
from app.infrastructure.plugins.configuration import PluginDeploymentStore, PluginOperationStore
from app.infrastructure.plugins.mcp.configuration import (
    compose_mcp_configuration,
    initial_mcp_policy,
    is_mcp_binding,
    mcp_admission_projection,
    parse_mcp_effective_profile,
)
from app.schemas.context import TrustedContext
from app.schemas.mcp_configuration import McpPluginConfiguration, McpPolicyInvalid
from app.schemas.mcp_instances import McpImportReceipt, McpTrialReceipt, McpTrialRequest, McpUnchangedImport
from app.schemas.plugin_configuration import PluginConfigurationRevision
from app.schemas.time_calibration import TIME_CALIBRATION_PLUGIN_ID

_TOOL_PARAMETERS = TypeAdapter(dict[str, JsonValue])


def _owned_trial(record: object, plugin_id: str, requested_by: str) -> McpTrialReceipt:
    if not isinstance(record, McpTrialReceipt) or (record.plugin_id, record.requested_by) != (plugin_id, requested_by):
        raise PluginConfigurationNotFound("找不到当前账户在此实例的试调回执。")
    return record


class ManagedMcpHost:
    """从受信部署档案构造运行配置，按实例和操作归属读取宿主回执。"""

    def __init__(
        self,
        store: PluginDeploymentStore,
        operations: PluginOperationStore,
        manager: PluginManager,
        apply: Callable[[PluginConfigurationRevision, str | None], bool],
    ) -> None:
        self.store, self.operations, self.manager, self._apply = store, operations, manager, apply
        self._profiles: dict[str, str] = {}

    def remember(self, row: PluginConfigurationRevision) -> None:
        """保留实例选择的档案引用，供启动恢复和后续试调使用。"""
        if isinstance(row.configuration, McpPluginConfiguration):
            self._profiles[row.plugin_id] = row.configuration.admission_profile_ref

    def binding(self, plugin_id: str, profile_id: str | None = None) -> PluginDeploymentBinding:
        """从登记档案取得受信绑定，再换成实际运行实例的 ID。"""
        profile = profile_id or self._profiles.get(plugin_id, plugin_id)
        binding = self.store.get(profile)
        return replace(binding, plugin_id=plugin_id) if plugin_id != profile else binding

    def profiles(self) -> dict[str, McpPluginConfiguration]:
        """只投影支持实例登记的部署档案，不输出凭据。"""
        return {binding.plugin_id: initial_mcp_policy(binding)
                for binding in self.store.load() if is_mcp_binding(binding)}

    def admission_digest(self, plugin_id: str, policy: McpPluginConfiguration) -> str:
        """检查名称占用与策略上界，按原部署档案而非用户文件计算摘要。"""
        profile = policy.admission_profile_ref
        deployments = {item.plugin_id: item for item in self.store.load()}
        if (
            profile not in deployments
            or not is_mcp_binding(deployments[profile])
            or plugin_id == TIME_CALIBRATION_PLUGIN_ID
            or plugin_id in deployments
            and plugin_id != profile
        ):
            raise PluginConfigurationInvalid("实例 ID 或准入档案不可选。")
        binding = replace(deployments[profile], plugin_id=plugin_id)
        try:
            self.manager.validate(compose_mcp_configuration(binding, policy))
        except McpPolicyInvalid as error:
            raise PluginConfigurationInvalid(str(error), details={error.field: str(error)}) from error
        except (ValueError, PluginUnavailable) as error:
            raise PluginConfigurationInvalid("策略超出已批准的 MCP 实例配置。") from error
        return document_digest(asdict(deployments[profile]))

    def runtime_digest(self, plugin_id: str, policy: McpPluginConfiguration) -> str:
        """按实际实例绑定和持久策略计算运行管理器使用的修订身份。"""
        return compose_mcp_configuration(self.binding(plugin_id, policy.admission_profile_ref), policy).revision

    def require_free_operation(self, operation_id: str) -> None:
        """在所有持久操作类型间核对编号是否已占用。"""
        if self.operations.load(operation_id) is not None:
            raise PluginConfigurationConflict("操作编号已使用，请查询原回执。")

    def install_revision(self, row: PluginConfigurationRevision, operation_id: str | None) -> bool:
        """先登记档案引用，再交付修订并返回宿主是否新提交资源操作。"""
        self.remember(row)
        return self._apply(row, operation_id)

    def unchanged_import(self, operation_id: str) -> McpUnchangedImport | None:
        """只识别无变化导入，不把同号的其他操作作为导入回执。"""
        record = self.operations.load(operation_id)
        return record if isinstance(record, McpUnchangedImport) else None

    def record_unchanged(self, record: McpUnchangedImport) -> None:
        """将无变化导入记入操作账本，支持重试和重启后查询。"""
        self.operations.save(record)

    def apply_receipt(self, row: PluginConfigurationRevision, operation_id: str) -> McpImportReceipt:
        """核对实例、动作和运行配置；策略已保存但尚无资源操作时返回等待状态。"""
        operation = self.operations.load(operation_id)
        if operation is None:
            return McpImportReceipt(
                plugin_id=row.plugin_id,
                saved_revision=row.revision,
                operation_id=operation_id,
                state="saved",
                phase="awaiting_apply",
            )
        if not isinstance(operation, PluginOperation) or operation.plugin_id != row.plugin_id:
            raise PluginConfigurationConflict("操作编号绑定了其他实例。")
        if not isinstance(row.configuration, McpPluginConfiguration):
            raise PluginConfigurationConflict("保存修订不属于 MCP 实例。")
        try:
            digest = self.runtime_digest(row.plugin_id, row.configuration)
        except ValueError as error:
            raise PluginConfigurationConflict("当前准入无法确认原操作对应的运行配置。") from error
        action = "enable" if row.configuration.enabled else "disable"
        if (operation.action, operation.desired_revision) != (action, digest):
            raise PluginConfigurationConflict("操作编号对应的动作或运行配置与保存修订不符。")
        return McpImportReceipt(
            plugin_id=row.plugin_id,
            saved_revision=row.revision,
            operation_id=operation_id,
            state=operation.state,
            phase=operation.phase,
            error_code=operation.error_code,
        )

    def status_for(self, plugin_id: str) -> dict[str, object]:
        """读取指定运行实例；尚未装配时不推断任何生效修订。"""
        try:
            return self.manager.status(plugin_id)[0]
        except PluginUnavailable:
            return {"state": "unconfigured", "management_pending": False, "error_code": None}

    def completed_digests(self, plugin_id: str) -> set[str]:
        """从操作账本提取成功修订，用于确定可恢复策略。"""
        return self.operations.completed_revisions(plugin_id)

    def test_tools(
        self, plugin_id: str, policy: McpPluginConfiguration, viewer: TrustedContext | None = None
    ) -> dict[str, dict[str, JsonValue]]:
        """对照准入档案、已发现工具和可选主体权限，输出允许试调的参数合同。"""
        binding = self.binding(plugin_id, policy.admission_profile_ref)
        admission = mcp_admission_projection(binding)
        effective = parse_mcp_effective_profile(compose_mcp_configuration(binding, policy))
        approved = {
            permission.local_ref
            for name, permission in effective.tools.items()
            if name in admission.permissions[permission.authorization_ref].testable_tools
        }
        visible = {}
        for item in self.manager.snapshot():
            if item.plugin_id != plugin_id or item.spec.tool_ref not in approved:
                continue
            if viewer is not None:
                tools, scopes = viewer.visible_tool_refs, viewer.effective_scope.scope_refs
                identity = {"identity_ref": {"tool_refs": list(tools), "scope_refs": list(scopes)}}
                if not permits_tool_operation(
                    item.spec,
                    {},
                    identity,
                    current_tool_refs=tuple(tools),
                    current_scope_refs=tuple(scopes),
                    required_authorization_refs=item.required_authorization_refs,
                ):
                    continue
            visible[item.spec.tool_ref] = _TOOL_PARAMETERS.validate_json(item.spec.parameters_json)
        return visible

    def trial_receipt(self, plugin_id: str, operation_id: str, requested_by: str) -> McpTrialReceipt:
        """按操作号读取账本，同时核对实例与申请人。"""
        return _owned_trial(self.operations.load(operation_id), plugin_id, requested_by)

    async def trial(
        self,
        current: PluginConfigurationRevision,
        body: McpTrialRequest,
        requested_by: str,
        authorized: Callable[[], Awaitable[TrustedContext]],
    ) -> McpTrialReceipt:
        """核对原请求与生效修订；仅在当前授权仍有效时执行已准入的工具。"""
        plugin_id, policy = current.plugin_id, current.configuration
        digest = document_digest([plugin_id, body.expected_revision, body.tool_ref, body.arguments])
        original = await authorized()
        previous = self.operations.load(body.operation_id)
        if previous is not None:
            receipt = _owned_trial(previous, plugin_id, requested_by)
            if receipt.request_digest != digest:
                raise PluginConfigurationConflict("试调编号已绑定其他请求。")
            return receipt
        if not isinstance(policy, McpPluginConfiguration) or current.revision != body.expected_revision:
            raise PluginConfigurationConflict("配置已更新，请重新选择试调工具。")
        status = self.status_for(plugin_id)
        if status.get("active_revision") != self.runtime_digest(plugin_id, policy) or status.get("management_pending"):
            raise PluginConfigurationConflict("当前保存的修订尚未生效。")
        if body.tool_ref not in self.test_tools(plugin_id, policy):
            raise PluginConfigurationInvalid("此工具未获宿主只读试调准入。")
        item = next(
            entry
            for entry in self.manager.snapshot()
            if entry.plugin_id == plugin_id and entry.spec.tool_ref == body.tool_ref
        )
        original_identity = {
            "identity_ref": {
                "tool_refs": list(original.visible_tool_refs),
                "scope_refs": list(original.effective_scope.scope_refs),
            }
        }

        async def permitted() -> bool:
            trusted = await authorized()
            if body.tool_ref not in self.test_tools(plugin_id, policy, trusted):
                return False
            active = {op.authorization_ref for entry in self.manager.snapshot() for op in entry.spec.operations}
            return set(item.required_authorization_refs) <= active and permits_tool_operation(
                item.spec,
                body.arguments,
                original_identity,
                current_tool_refs=tuple(trusted.visible_tool_refs),
                current_scope_refs=tuple(trusted.effective_scope.scope_refs),
                required_authorization_refs=item.required_authorization_refs,
            )

        receipt = McpTrialReceipt(
            operation_id=body.operation_id,
            plugin_id=plugin_id,
            requested_by=requested_by,
            policy_revision=current.revision,
            request_digest=digest,
            tool_ref=body.tool_ref,
            binding_identity=item.binding_identity,
            state="running",
        )
        # 在第一次可派发的 await 前占用 ID；重启、断线与并发重交只读原回执。
        self.operations.save(receipt)
        try:
            if not await permitted():
                raise PluginUnavailable("plugin_authorization_denied")
            result = await self.manager.invoke(
                item,
                dumps_canonical_json(body.arguments),
                PluginCallContext(
                    body.operation_id,
                    original.trace_id,
                    asyncio.get_running_loop().time() + policy.limits.call_timeout_seconds,
                ),
                authorize=permitted,
            )
            if not await permitted():
                raise PluginUnavailable("plugin_authorization_denied")
            receipt = receipt.model_copy(
                update={
                    "state": "completed" if result.status in {"success", "empty", "degraded"} else "failed",
                    "result_status": result.status,
                    "contract_ref": result.contract_ref,
                    "result_digest": sha256(result.value_json.encode()).hexdigest()
                    if result.value_json is not None
                    else None,
                }
            )
        except PluginUnavailable as error:
            unknown = error.code == "plugin_call_outcome_unknown"
            receipt = receipt.model_copy(update={"state": "unknown" if unknown else "failed", "error_code": error.code})
        except BaseException:
            self.operations.save(
                receipt.model_copy(update={"state": "unknown", "error_code": "plugin_call_outcome_unknown"})
            )
            raise
        self.operations.save(receipt)
        return receipt
