"""实例插件策略的读写和执行快照；不读取部署秘密，也不拥有数据库连接。"""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from uuid import uuid4

from pydantic import ValidationError

from agent_contracts.plugins.management import (
    PLUGIN_TRANSITION_ACTIONS,
    PluginProbeOperation,
    PluginTransitionAction,
    parse_plugin_operation_id,
)
from agent_contracts.plugins.models import document_digest
from agent_contracts.plugins.ocr_capabilities import RecognitionCapabilities
from app.application.plugins.configuration_policy import (
    PluginConfigurationConflict,
    PluginConfigurationInvalid,
    PluginConfigurationUnavailable,
    PluginPolicyStore,
    apply_saved_configuration,
)
from app.application.plugins.instances import McpInstanceHost, McpInstanceRegistry
from app.schemas.mcp_configuration import McpAdmission, McpPluginConfiguration, McpProbeConfiguration
from app.schemas.plugin_configuration import (
    OcrActivationPatch,
    OcrModelPolicyPatch,
    PluginConfiguration,
    PluginConfigurationChange,
    PluginConfigurationRevision,
    PluginConfigurationValidation,
)
from app.schemas.time_calibration import (
    TIME_CALIBRATION_PLUGIN_ID,
    TimeCalibrationConfiguration,
    TimeCalibrationSnapshot,
)
from internal_plugins.ocr.models import OcrPluginConfiguration


class PluginConfigurationService:
    """HTTP、CLI 与执行轮共用的策略用例；修改主体由授权入口提供。"""

    def __init__(
        self,
        store: PluginPolicyStore,
        *,
        validate: Callable[[str, PluginConfiguration], None] | None = None,
        apply: Callable[[PluginConfigurationRevision, str | None], bool] | None = None,
        require_unused_operation: Callable[[str], None] | None = None,
        ocr_capabilities: Callable[[], dict[str, RecognitionCapabilities]] | None = None,
        mcp_admission: Callable[[str], McpAdmission] | None = None,
        effective_revision: Callable[[str, PluginConfiguration], str | None] | None = None,
        submit_probe: Callable[[str, PluginConfiguration, int, str, str], PluginProbeOperation] | None = None,
        wait_probe: Callable[[str], Awaitable[PluginProbeOperation]] | None = None,
        probe_operation: Callable[[str], PluginProbeOperation] | None = None,
        instance_host: McpInstanceHost | None = None,
    ) -> None:
        """只绑定实例存储，不在构造或首次读取时初始化数据。"""
        self._store = store
        self._validate, self._apply = validate, apply
        self._require_unused_operation = require_unused_operation
        self._ocr_capabilities = ocr_capabilities
        self._mcp_admission, self._effective_revision = mcp_admission, effective_revision
        self._submit_probe, self._wait_probe, self._probe_operation = submit_probe, wait_probe, probe_operation
        self._mutation_lock = asyncio.Lock()
        self.instances: McpInstanceRegistry | None = (McpInstanceRegistry(store, instance_host, self._mutation_lock)
                                                      if instance_host is not None else None)

    async def ocr_capabilities(self) -> dict[str, RecognitionCapabilities]:
        """OCR 策略管理只依赖本地部署声明，与聊天目录及推理服务分开。"""
        if self._ocr_capabilities is None:
            return {}
        return await asyncio.to_thread(self._ocr_capabilities)

    def mcp_admission(self, plugin_id: str) -> McpAdmission:
        """管理入口读取部署批准的非秘密选项，不探测远端或读取凭据。"""
        if self._mcp_admission is None:
            raise PluginConfigurationUnavailable("MCP 部署准入不存在")
        return self._mcp_admission(plugin_id)

    def effective_revision(self, plugin_id: str, configuration: PluginConfiguration) -> str | None:
        """使用真实运行配置身份判断保存结果是否生效，不复制管理器状态。"""
        return None if self._effective_revision is None else self._effective_revision(plugin_id, configuration)

    async def current(self, plugin_id: str) -> PluginConfigurationRevision:
        """返回指定插件策略，不包含部署绑定或凭证。"""
        return await self._store.latest(plugin_id)

    async def refresh_current[ResultT](
        self, plugin_id: str, *, refresh: Callable[[PluginConfigurationRevision], Awaitable[ResultT]],
    ) -> ResultT:
        """在策略写锁内读取当前配置；刷新回调核原操作、修订并提交资源操作。"""
        async with self._mutation_lock:
            return await refresh(await self.current(plugin_id))

    async def _check_draft(self, plugin_id: str, configuration: PluginConfigurationChange,
                           expected_revision: int) -> PluginConfiguration:
        """草稿不落盘，仍必须满足当前类型、CAS 修订及真实部署准入。"""
        current = await self.current(plugin_id)
        if type(expected_revision) is not int or expected_revision != current.revision:
            raise PluginConfigurationConflict("插件配置已更新，请重新读取后校验")
        resolved = self._resolve_change(plugin_id, current.configuration, configuration)
        if self._validate is None:
            raise PluginConfigurationUnavailable("插件配置校验未装配")
        if len(resolved.model_dump_json().encode("utf-8")) > 65536:
            raise PluginConfigurationInvalid("插件配置超过单条修订上限")
        self._validate_binding(plugin_id, current.configuration, resolved)
        self._validate(plugin_id, resolved)
        return resolved

    @staticmethod
    def _resolve_change(
        plugin_id: str, current: PluginConfiguration, change: PluginConfigurationChange,
    ) -> PluginConfiguration:
        """将受限字段变更合入当前策略，完整策略仍使用原模型校验和持久化。"""
        if isinstance(change, (OcrActivationPatch, OcrModelPolicyPatch)):
            if plugin_id != "ocr" or not isinstance(current, OcrPluginConfiguration):
                raise PluginConfigurationInvalid("该插件没有 OCR 策略")
            values = current.model_dump(mode="json")
            values.update(change.model_dump(mode="json", exclude={"kind"}))
            try:
                return OcrPluginConfiguration.model_validate(values)
            except ValidationError as error:
                raise PluginConfigurationInvalid("OCR 模型策略不符合要求", details={
                    "default_model": "默认模型必须指向启用模型，模型引用不得重复。",
                }) from error
        if isinstance(current, OcrPluginConfiguration):
            raise PluginConfigurationInvalid("OCR 策略只接受启停或模型字段变更")
        if current.kind != change.kind:
            raise PluginConfigurationInvalid("配置类型与插件不一致")
        return change

    @staticmethod
    def _validate_binding(plugin_id: str, old: PluginConfiguration, new: PluginConfiguration) -> None:
        if isinstance(old, McpPluginConfiguration) and isinstance(new, McpPluginConfiguration) and (
            old.admission_profile_ref != new.admission_profile_ref
        ):
            raise PluginConfigurationInvalid("跨准入档案须使用新实例 ID。")

    async def validate_draft(self, plugin_id: str, configuration: PluginConfigurationChange, *,
                             expected_revision: int) -> PluginConfigurationValidation:
        """只校验草稿和部署上界，不读取秘密、不写策略、不创建连接。"""
        async with self._mutation_lock:
            resolved = await self._check_draft(plugin_id, configuration, expected_revision)
            digest = self.effective_revision(plugin_id, resolved) or document_digest(resolved.model_dump(mode="json"))
            return PluginConfigurationValidation(plugin_id=plugin_id, configuration_revision=expected_revision,
                configuration_digest=digest, validated_at=datetime.now(UTC))

    async def submit_probe(self, plugin_id: str, configuration: McpProbeConfiguration, *,
                            expected_revision: int, operation_id: str, requested_by: str) -> PluginProbeOperation:
        """授权入口持锁完成纯校验和受理，网络等待由管理器独立任务拥有。"""
        async with self._mutation_lock:
            admission = self.mcp_admission(plugin_id)
            current = await self.current(plugin_id)
            if not isinstance(current.configuration, McpPluginConfiguration):
                raise PluginConfigurationInvalid("该实例未登记 MCP 策略。")
            profile = current.configuration.admission_profile_ref
            policy = McpPluginConfiguration(connection=configuration.connection,
                admission_profile_ref=profile, protocol=configuration.protocol, limits=configuration.limits,
                result=admission.result, allow_unicode_names=admission.allow_unicode_names)
            await self._check_draft(plugin_id, policy, expected_revision)
            if self._submit_probe is None:
                raise PluginConfigurationUnavailable("当前插件不支持元数据探测")
            return self._submit_probe(plugin_id, policy, expected_revision,
                                      parse_plugin_operation_id(operation_id), requested_by)

    async def wait_probe(self, plugin_id: str, operation_id: str) -> PluginProbeOperation:
        """等待关闭完成后的回执；等待者退出不改变已受理探测的所有权。"""
        self.probe_operation(plugin_id, operation_id)
        if self._wait_probe is None:
            raise PluginConfigurationUnavailable("探测等待未装配")
        return await self._wait_probe(operation_id)

    def probe_operation(self, plugin_id: str, operation_id: str) -> PluginProbeOperation:
        """查询只接受原实例和操作身份，未知回执不创建或重放探测。"""
        if self._probe_operation is None:
            raise PluginConfigurationUnavailable("探测查询未装配")
        result = self._probe_operation(parse_plugin_operation_id(operation_id))
        if result.plugin_id != plugin_id:
            raise PluginConfigurationUnavailable("探测操作不属于当前插件")
        return result

    async def transition(
        self, plugin_id: str, configuration: PluginConfiguration, *, action: PluginTransitionAction,
        expected_revision: int, operation_id: str,
    ) -> PluginConfigurationRevision:
        """离线维护登记 MCP 的首个停用策略；在线资源装配不能调用此路径。"""
        parse_plugin_operation_id(operation_id)
        if self._apply is not None or configuration.enabled or action not in PLUGIN_TRANSITION_ACTIONS:
            raise PluginConfigurationInvalid("MCP 登记只接受维护窗口中的停用配置")
        async with self._mutation_lock:
            if type(expected_revision) is not int or expected_revision != 0 or configuration.kind != "mcp":
                raise PluginConfigurationInvalid("新增 MCP 实例必须创建首个停用策略")
            if len(configuration.model_dump_json().encode("utf-8")) > 65536:
                raise PluginConfigurationInvalid("插件配置超过单条修订上限")
            if self._validate is not None:
                self._validate(plugin_id, configuration)
            return await self._store.append(plugin_id, configuration, expected_revision=expected_revision,
                                            modified_by="plugin-transition:" + operation_id)

    async def resolve_time(self) -> TimeCalibrationSnapshot:
        """受理新轮时固定一次策略，后续调用及恢复使用原快照。"""
        current = await self.current(TIME_CALIBRATION_PLUGIN_ID)
        if not isinstance(current.configuration, TimeCalibrationConfiguration):
            raise PluginConfigurationUnavailable("时间校准配置类型不正确，请检查实例配置")
        return TimeCalibrationSnapshot(revision=current.revision, configuration=current.configuration)

    async def apply_current(
        self, plugin_id: str, *, expected_revision: int, operation_id: str | None = None,
    ) -> PluginConfigurationRevision:
        """按修订重新应用已保存策略；显式操作号与资源回执保持同一身份。"""
        async with self._mutation_lock:
            return await self._apply_current(plugin_id, expected_revision=expected_revision, operation_id=operation_id)

    async def _apply_current(
        self, plugin_id: str, *, expected_revision: int, operation_id: str | None,
    ) -> PluginConfigurationRevision:
        """同实例配置提交按顺序交付资源管理器，不能用较早的读取覆盖后续配置。"""
        identity = parse_plugin_operation_id(operation_id) if operation_id is not None else "pluginop_" + uuid4().hex
        if self._require_unused_operation is not None:
            self._require_unused_operation(identity)
        current = await self.current(plugin_id)
        if current.revision != expected_revision:
            raise PluginConfigurationConflict("插件配置已更新，请重新读取后应用")
        if self._validate is not None:
            self._validate(plugin_id, current.configuration)
        return apply_saved_configuration(current, identity, self._apply)

    async def update(
        self,
        plugin_id: str,
        configuration: PluginConfigurationChange,
        *,
        expected_revision: int,
        modified_by: str,
        operation_id: str | None = None,
    ) -> PluginConfigurationRevision:
        """在同一写锁内合并允许修改的字段，再按原修订追加完整策略。"""
        async with self._mutation_lock:
            if self.instances is not None and isinstance(configuration, McpPluginConfiguration):
                return await self.instances.update_policy(plugin_id, configuration, expected_revision,
                    parse_plugin_operation_id(operation_id) if operation_id is not None else "pluginop_" + uuid4().hex,
                    modified_by)
            return await self._update(
                plugin_id,
                configuration,
                expected_revision=expected_revision,
                modified_by=modified_by,
                operation_id=operation_id,
            )

    async def _update(
        self,
        plugin_id: str,
        configuration: PluginConfigurationChange,
        *,
        expected_revision: int,
        modified_by: str,
        operation_id: str | None,
    ) -> PluginConfigurationRevision:
        """数据库比较与追加仍是最终并发边界；资源提交不跨越其他配置写入。"""
        if operation_id is not None:
            parse_plugin_operation_id(operation_id)
            if self._require_unused_operation is not None:
                self._require_unused_operation(operation_id)
        current = await self.current(plugin_id)
        if type(expected_revision) is not int or expected_revision != current.revision:
            raise PluginConfigurationConflict("插件配置已更新，请重新读取后提交")
        resolved = self._resolve_change(plugin_id, current.configuration, configuration)
        self._validate_binding(plugin_id, current.configuration, resolved)
        if expected_revision >= 2**53 - 1:
            raise PluginConfigurationInvalid("插件配置修订无法继续递增")
        if len(resolved.model_dump_json().encode("utf-8")) > 65536:
            raise PluginConfigurationInvalid("插件配置超过单条修订上限")
        if self._validate is not None:
            self._validate(plugin_id, resolved)
        saved = await self._store.append(
            plugin_id, resolved, expected_revision=expected_revision, modified_by=modified_by
        )
        return apply_saved_configuration(saved, operation_id, self._apply)
