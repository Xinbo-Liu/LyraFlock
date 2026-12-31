"""登记受信专项实现和 MCP 接入，连接插件资源、任务桥接及实例本地运维。"""

import asyncio
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path

from agent_contracts.foundation.exceptions import (
    await_owned_task,
    consume_detached_task_result,
    create_boundary_task,
    task_needs_observation,
)
from agent_contracts.foundation.strict_json import canonical_json_bytes
from agent_contracts.plugins.management import (
    PluginControlError,
    PluginProbeOperation,
    encode_plugin_management_document,
    plugin_management_result,
)
from agent_contracts.plugins.models import (
    PluginConfiguration,
    PluginDeploymentBinding,
    PluginFailure,
    PluginProviderPort,
    PluginToolContribution,
)
from agent_contracts.plugins.ocr_capabilities import RecognitionCapabilities
from agent_contracts.plugins.paths import plugin_control_root, plugin_instance_id
from agent_contracts.plugins.runtime_catalog import PluginRuntimeCatalogSnapshot
from agent_contracts.plugins.web import WEB_IMPLEMENTATION_REF, WEB_PLUGIN_ID
from agent_contracts.runtime.tool_catalog import ToolCatalogError
from agent_runtime.state import RuntimeLimits
from app.application.auth.catalog import AuthorizationCatalogState
from app.application.plugins.configuration import (
    PluginConfigurationService,
)
from app.application.plugins.configuration_policy import (
    PluginConfigurationConflict,
    PluginConfigurationInvalid,
    PluginConfigurationNotFound,
    PluginConfigurationUnavailable,
    PluginPolicyStore,
)
from app.application.plugins.manager import PluginManager, PluginUnavailable
from app.application.plugins.task_bridge import PluginTaskTool
from app.application.tasks.authorization import TaskKnowledgeAuthorization
from app.application.tasks.ports import TaskToolPort
from app.composition.mcp_instances import ManagedMcpHost
from app.composition.model_admission import build_model_resource_admission
from app.composition.tool_catalog import builtin_tool_specs
from app.composition.visual_recognition import InstanceImageReader
from app.infrastructure.plugins.configuration import PluginConfigurationError, PluginDeploymentStore
from app.infrastructure.plugins.control import PluginControlServer, PluginOperationStore, prepare_control_root
from app.infrastructure.plugins.mcp.configuration import (
    MCP_IMPLEMENTATION_REF,
    compose_mcp_configuration,
    is_mcp_binding,
    mcp_admission_projection,
    mcp_declared_permissions,
)
from app.infrastructure.plugins.mcp.runtime import McpPluginProvider
from app.observability.diagnostics import emit_diagnostic
from app.schemas.mcp_configuration import McpAdmission, McpPluginConfiguration, McpPolicyInvalid
from app.schemas.plugin_configuration import PluginActivationConfiguration, PluginConfigurationRevision
from app.schemas.plugin_configuration import (
    PluginConfiguration as PluginPolicy,
)
from app.schemas.time_calibration import TIME_CALIBRATION_PLUGIN_ID
from internal_plugins.lyra_web.provider import WebProvider
from internal_plugins.ocr.models import OcrPluginConfiguration
from internal_plugins.ocr.provider import IMPLEMENTATION_REF as OCR_IMPLEMENTATION_REF
from internal_plugins.ocr.provider import OcrProvider, deployment_configuration, validate_ocr_policy
from model_gateway.admission import ModelResourceAdmission
from model_gateway.providers.catalog import DEFAULT_MODEL_PROVIDER_REGISTRY


def registered_plugin_providers(
    credential_resolver: Callable[[str], str], *,
    admission_factory: Callable[[str], ModelResourceAdmission] | None = None,
) -> tuple[PluginProviderPort, ...]:
    """登记官方专项能力和通用 MCP 实现。每个实例仍须单独部署和授权。"""
    mcp = McpPluginProvider(credential_resolver)
    ocr = OcrProvider(credential_resolver, admission_factory=admission_factory, diagnostic_emitter=emit_diagnostic)
    return ocr, mcp, WebProvider(credential_resolver)


class ApplicationPluginRuntime:
    """统一持有实例插件管理、配置及控制服务；在任务恢复之前启动并在其后关闭。"""

    def __init__(self, configuration_file: str, runtime_root: Path,
                 authorization_catalog: AuthorizationCatalogState, *, storage_generation: str,
                 runtime_limits: RuntimeLimits,
                 model_provider_refs: tuple[str, ...] = (),
                 model_resource_lock_directory: str = "", model_max_concurrency: int = 1) -> None:
        """这里只登记工厂和目录；文件读取、秘密解析及连接均在 lifespan 进行。"""
        self.store = PluginDeploymentStore(Path(configuration_file)) if configuration_file else None
        self.storage_generation = storage_generation
        self.authorization_catalog = authorization_catalog
        self._model_input_bytes = runtime_limits.input_bytes
        self._external_tool_definitions = tuple(DEFAULT_MODEL_PROVIDER_REGISTRY.require_registration(ref)
                                                .external_tool_definition for ref in model_provider_refs)
        control_root = plugin_control_root(runtime_root)
        self.operations = PluginOperationStore(control_root / "plugin-operations") if self.store is not None else None
        def admission(resource_ref: str) -> ModelResourceAdmission:
            """OCR 按资源身份使用共享容量目录；同一身份与聊天共用并发额度。"""
            if model_resource_lock_directory:
                from runtime_control.capacity import ResourceCapacityUnavailable
                from runtime_control.resource_files import verify_capacity

                # 策略可以独立调整槽数。只读核验当前清单，不占用正在服务的许可。
                try:
                    verify_capacity(Path(model_resource_lock_directory), resource_ref, None)
                except (OSError, ResourceCapacityUnavailable, ValueError) as error:
                    raise ValueError("ocr_resource_capacity_unavailable") from error
            return build_model_resource_admission(resource_ref, model_resource_lock_directory,
                                                  max_concurrency=model_max_concurrency)

        providers = registered_plugin_providers(
            self._credential,
            admission_factory=admission,
        )
        self.manager = PluginManager(providers, builtin_specs=builtin_tool_specs(),
            reserved_plugin_ids={"ocr": OCR_IMPLEMENTATION_REF, WEB_PLUGIN_ID: WEB_IMPLEMENTATION_REF},
            operation_sink=None if self.operations is None else self.operations.save,
            configuration_changed=self._publish_permissions,
            contribution_validator=lambda contribution: authorization_catalog.require_plugin_permissions(
                contribution.plugin_id, contribution.spec),
            catalog_validator=self._validate_catalog)
        self.control_root = control_root
        self.control: PluginControlServer | None = None
        self._close_started = False
        self._startup_task: asyncio.Task[None] | None = None
        self._startup_delivery: asyncio.Future[bool] | None = None
        self._shutdown_task: asyncio.Task[None] | None = None
        self._deployments: tuple[PluginDeploymentBinding, ...] | None = None
        self._policy_service: PluginConfigurationService | None = None
        self._mcp = (ManagedMcpHost(self.store, self.operations, self.manager, self._apply_policy)
                     if self.store is not None and self.operations is not None else None)

    async def prepare_configuration(self) -> None:
        """认证启动前登记本地权限声明；不创建插件资源或读取实例策略。"""
        if self._deployments is not None:
            return
        deployments = () if self.store is None else await asyncio.to_thread(self.store.load)
        for deployment in deployments:
            configuration = deployment.runtime_configuration(enabled=False)
            try:
                self._publish_permissions(configuration)
            except ValueError:
                # 非法声明不进入授权支持集，资源启动阶段按插件记录具体校验失败。
                continue
        self._deployments = deployments

    def bind_policy_store(self, store: PluginPolicyStore) -> None:
        """组合根交付已拥有的实例数据库，插件和任务共用同一策略服务。"""
        if self._policy_service is not None or self._startup_task is not None:
            raise RuntimeError("插件策略存储不得重复绑定或在资源启动后替换")
        self._policy_service = PluginConfigurationService(
            store, validate=self._validate_policy, apply=self._apply_policy,
            require_unused_operation=self._require_unused_operation,
            mcp_admission=self._mcp_admission, effective_revision=self._effective_revision,
            submit_probe=self._submit_probe, wait_probe=self._wait_probe, probe_operation=self._probe_operation,
            ocr_capabilities=self._ocr_capabilities, instance_host=self._mcp)

    def _require_unused_operation(self, operation_id: str) -> None:
        """策略写入锁内核对在线与维护回执，已占用的身份不能追加新配置。"""
        if self.operations is not None and self.operations.load(operation_id) is not None:
            raise PluginConfigurationConflict("插件操作 ID 已使用，请按原编号查询")
        try:
            self.manager.operation(operation_id)
        except PluginUnavailable as error:
            if error.code != "plugin_operation_unknown":
                raise
        else:
            raise PluginConfigurationConflict("插件操作 ID 已使用，请按原编号查询")

    def _probe_operation(self, operation_id: str) -> PluginProbeOperation:
        """按原 ID 查询内存或受管持久回执，不把旧回执转换成新的探测许可。"""
        try:
            result = self.manager.operation(operation_id)
        except PluginUnavailable:
            stored = None if self.operations is None else self.operations.load(operation_id)
            if not isinstance(stored, PluginProbeOperation):
                raise PluginConfigurationUnavailable("探测操作不存在") from None
            return stored
        if not isinstance(result, PluginProbeOperation):
            raise PluginConfigurationUnavailable("探测操作不存在")
        return result

    def _submit_probe(self, plugin_id: str, policy: PluginPolicy, revision: int,
                       operation_id: str, requested_by: str) -> PluginProbeOperation:
        """每次探测重新组合部署准入，停用草稿可以读取元数据而不激活工具。"""
        if not isinstance(policy, McpPluginConfiguration) or policy.connection is None:
            raise PluginConfigurationInvalid("元数据探测需要完整的 MCP 连接配置")
        configuration = self._compose_policy(plugin_id, policy)
        previous = None if self.operations is None else self.operations.load(operation_id)
        if previous is not None:
            if (not isinstance(previous, PluginProbeOperation) or (previous.plugin_id, previous.desired_revision,
                    previous.policy_revision, previous.requested_by) != (
                    plugin_id, configuration.revision, revision, requested_by)):
                raise PluginConfigurationConflict("探测操作 ID 已对应其他配置")
            return previous
        try:
            return self.manager.submit_probe(configuration, operation_id=operation_id, policy_revision=revision,
                requested_by=requested_by, timeout_seconds=policy.limits.startup_timeout_seconds)
        except PluginUnavailable as error:
            raise PluginConfigurationUnavailable("插件正在管理或清理资源，暂时不能探测") from error

    async def _wait_probe(self, operation_id: str) -> PluginProbeOperation:
        """完成回执只在探测资源关闭后交付，重启后的已存回执不会再次运行。"""
        try:
            self.manager.operation(operation_id)
        except PluginUnavailable:
            return self._probe_operation(operation_id)
        await self.manager.wait(operation_id)
        return self._probe_operation(operation_id)

    @property
    def configuration_service(self) -> PluginConfigurationService:
        """策略服务必须在启动前装配，缺失不能用部署文件或默认值替代。"""
        if self._policy_service is None:
            raise RuntimeError("插件策略存储尚未绑定")
        return self._policy_service

    def runtime_configuration(self, revision: PluginConfigurationRevision) -> PluginConfiguration:
        """从部署声明与唯一持久策略组合运行配置，不修改原部署文件。"""
        return self._compose_policy(revision.plugin_id, revision.configuration)

    def _compose_policy(self, plugin_id: str, policy: PluginPolicy) -> PluginConfiguration:
        """MCP 运行配置取部署准入与实例策略交集，其他插件使用各自的启用策略。"""
        if self.store is None:
            raise PluginUnavailable("plugin_configuration_missing")
        if plugin_id == WEB_PLUGIN_ID and not isinstance(policy, PluginActivationConfiguration):
            raise PluginConfigurationInvalid("网页检索只接受启用策略")
        binding = (
            self._mcp.binding(plugin_id, policy.admission_profile_ref)
            if isinstance(policy, McpPluginConfiguration) and self._mcp is not None
            else self.store.get(plugin_id)
        )
        if is_mcp_binding(binding):
            if not isinstance(policy, McpPluginConfiguration):
                raise PluginConfigurationInvalid("MCP 部署需要完整的 MCP 实例策略")
            return compose_mcp_configuration(binding, policy)
        if isinstance(policy, McpPluginConfiguration):
            raise PluginConfigurationInvalid("MCP 实例策略缺少对应的部署准入")
        return binding.runtime_configuration(enabled=policy.enabled)

    def _ocr_capabilities(self) -> dict[str, RecognitionCapabilities]:
        """仅投影已登记的模型引用与能力，停用时也不需要连接服务或读取凭证。"""
        if self.store is None:
            raise PluginConfigurationUnavailable("OCR 部署未配置")
        try:
            deployment = self.store.get("ocr").runtime_configuration(enabled=False)
            return {model.model_ref: model.features for model in deployment_configuration(deployment).models}
        except (ValueError, OSError) as error:
            raise PluginConfigurationUnavailable("OCR 部署声明不存在或无效") from error

    def _mcp_admission(self, plugin_id: str) -> McpAdmission:
        """管理员取得部署允许项；秘密值和实际凭据文件引用不会投影到接口。"""
        if self.store is None:
            raise PluginConfigurationInvalid("MCP 部署准入不存在")
        try:
            return mcp_admission_projection(self._mcp.binding(plugin_id) if self._mcp else self.store.get(plugin_id))
        except ValueError as error:
            raise PluginConfigurationInvalid("MCP 部署准入不存在或无效") from error

    def _effective_revision(self, plugin_id: str, policy: PluginPolicy) -> str | None:
        """按实际装配规则核对活动资源，时间上下文没有独立运行资源修订。"""
        if plugin_id == TIME_CALIBRATION_PLUGIN_ID:
            return None
        try:
            return self._compose_policy(plugin_id, policy).revision
        except McpPolicyInvalid as error:
            raise PluginConfigurationInvalid(str(error), details={error.field: str(error)}) from error
        except (ValueError, PluginUnavailable) as error:
            raise PluginConfigurationInvalid("插件配置与已部署的能力不一致") from error

    def _validate_policy(self, plugin_id: str, configuration: PluginPolicy) -> None:
        """时间策略由合同校验，其余策略须满足当前受信插件工厂的运行约束。"""
        if plugin_id != TIME_CALIBRATION_PLUGIN_ID:
            if self.store is None:
                raise PluginConfigurationInvalid("插件部署绑定不存在")
            try:
                runtime = self._compose_policy(plugin_id, configuration)
                self.manager.validate(runtime)
                if isinstance(configuration, OcrPluginConfiguration):
                    validate_ocr_policy(runtime, configuration)
            except McpPolicyInvalid as error:
                raise PluginConfigurationInvalid(str(error), details={error.field: str(error)}) from error
            except (ValueError, PluginFailure) as error:
                raise PluginConfigurationInvalid("插件配置与已部署的能力不一致") from error

    def _apply_policy(self, revision: PluginConfigurationRevision, operation_id: str | None) -> bool:
        """返回是否新提交资源转换；时间策略和原有相同资源不创建操作。"""
        if revision.plugin_id != TIME_CALIBRATION_PLUGIN_ID:
            try:
                configuration = self.runtime_configuration(revision)
            except (PluginConfigurationError, McpPolicyInvalid, PluginUnavailable, OSError) as error:
                self.manager.invalidate_admission(revision.plugin_id)
                raise PluginConfigurationInvalid("插件部署配置暂不可应用") from error
            except BaseException:
                self.manager.invalidate_admission(revision.plugin_id)
                raise
            # 同步装配不会让出事件循环；完全相同的配置保留已排队调用的原准入代次。
            if operation_id is None and self.manager.retain_unchanged_configuration(configuration):
                return False
            self.manager.invalidate_admission(revision.plugin_id)
            try:
                self.manager.submit("enable" if configuration.enabled else "disable", configuration,
                                    operation_id=operation_id)
            except (PluginConfigurationError, PluginUnavailable, OSError) as error:
                raise PluginConfigurationInvalid("插件资源暂不可受理") from error
            return True
        return False

    def _publish_permissions(self, configuration: PluginConfiguration) -> None:
        """仅从已纯校验的本地映射生成权限支持集，开关与远端声明不能增加授权。"""
        permissions = {}
        if configuration.implementation_ref == MCP_IMPLEMENTATION_REF:
            if self.store is None:
                raise ValueError("plugin_configuration_missing")
            permissions = mcp_declared_permissions(self._mcp.binding(configuration.plugin_id)
                if self._mcp else self.store.get(configuration.plugin_id))
        self.authorization_catalog.replace_plugin_permissions(configuration.plugin_id, permissions)

    def _validate_model_tool(self, contribution: PluginToolContribution) -> None:
        """新目录和原轮恢复共用实例模型的纯编译能力，保持原工具合同。"""
        if (contribution.model_callable and contribution.spec.lifecycle_allows_calls
                and contribution.spec.parameter_validation.mode == "isolated"):
            if not self._external_tool_definitions:
                raise PluginUnavailable("plugin_model_tool_schema_unavailable")
            try:
                definition = contribution.spec.model_definition()
                for compile_tool in self._external_tool_definitions:
                    if compile_tool is None:
                        raise PluginUnavailable("plugin_model_tool_schema_unavailable")
                    compile_tool(definition)
            except ToolCatalogError as error:
                raise PluginUnavailable("plugin_model_tool_schema_unsupported") from error

    def _validate_catalog(
        self, configuration: PluginConfiguration, contributions: tuple[PluginToolContribution, ...],
    ) -> None:
        """发布前核对宿主 CLI 完整输出及模型定义下界；完整消息仍由模型请求预检。"""
        for item in contributions:
            self._validate_model_tool(item)
        if self.store is not None:
            authorization = self.authorization_catalog.snapshot()
            revisions = tuple((identity, desired,
                configuration.revision if identity == configuration.plugin_id else active)
                for identity, desired, active in self.manager.configuration_revisions())
            snapshot = PluginRuntimeCatalogSnapshot(
                plugin_instance_id(self.control_root, self.storage_generation, self.store.path),
                self.storage_generation, authorization.tool_catalog_version, authorization.tool_catalog_hash,
                authorization.supported_tool_refs, authorization.required_scope_refs,
                tuple(sorted(contributions, key=lambda item: item.spec.tool_ref)), revisions)
            try:
                encode_plugin_management_document(plugin_management_result("catalog", snapshot.document()))
            except PluginControlError as error:
                raise PluginUnavailable("plugin_catalog_capacity_exceeded") from error
        specs = (*builtin_tool_specs(), *(item.spec for item in contributions if item.model_callable))
        definitions = [asdict(spec.model_definition()) for spec in specs if spec.lifecycle_allows_calls]
        if len(canonical_json_bytes(definitions)) > self._model_input_bytes:
            raise PluginUnavailable("plugin_model_definitions_too_large")

    def _credential(self, reference: str) -> str:
        """凭证只从本实例配置绑定的受控目录读取。"""
        if self.store is None:
            raise ValueError("plugin_configuration_missing")
        return self.store.resolve_credential(reference)

    async def astart(self) -> None:
        """持有一次启动并等待资源交付；拒绝重复启动和关闭后的启动。

        等待者被取消时仍等待内部启动结束。随后优先传播中断或退出异常，否则传播取消；
        被取消遮蔽的普通启动失败留给关闭流程交付。
        """
        if self._close_started:
            raise PluginUnavailable("plugin_runtime_closed")
        if self._startup_task is not None:
            raise PluginUnavailable("plugin_runtime_already_started")
        startup = self._startup_task = create_boundary_task(self._start())
        startup.add_done_callback(consume_detached_task_result)
        delivery = self._startup_delivery = asyncio.get_running_loop().create_future()
        delivered = True
        try:
            await await_owned_task(startup)
        except asyncio.CancelledError:
            delivered = startup.cancelled() or startup.exception() is None
            raise
        finally:
            delivery.set_result(delivered)

    async def _start(self) -> None:
        """加载期望配置并交付控制入口，普通插件错误由管理器隔离。"""
        await self.prepare_configuration()
        assert self._deployments is not None
        configured = []
        for deployment in self._deployments:
            if is_mcp_binding(deployment):
                continue
            try:
                policy = await self.configuration_service.current(deployment.plugin_id)
            except PluginConfigurationNotFound:
                # 已登记能力可以等待实例策略。资源只按明确保存的策略启动。
                continue
            configured.append(self.runtime_configuration(policy))
        instances = self.configuration_service.instances
        if instances is not None and self._mcp is not None:
            for row in await instances.store.mcp_instances():
                self._mcp.remember(row)
                configured.append(self.runtime_configuration(row))
        if self.operations is not None:
            prepare_control_root(self.control_root)
            await asyncio.to_thread(self.operations.recover_interrupted)
        await self.manager.start(configured)
        if self.store is not None:
            self.control = PluginControlServer(self.manager, self.store, runtime_root=self.control_root,
                instance_id=plugin_instance_id(self.control_root, self.storage_generation, self.store.path),
                operations=self.operations, authorization_catalog=self.authorization_catalog.snapshot,
                storage_generation=self.storage_generation, policies=self.configuration_service,
                runtime_configuration=self.runtime_configuration,
                visual_reader=InstanceImageReader(self.manager, self.configuration_service).library)
            await self.control.astart()

    @property
    def has_deferred_cleanup(self) -> bool:
        """报告关闭待办、未交付的启动或关闭失败，以及插件管理器的清理状态。"""
        return (
            self._close_started and self._shutdown_task is None
            or task_needs_observation(self._shutdown_task)
            or (self._startup_delivery is not None and self._startup_delivery.done()
                and not self._startup_delivery.result())
            or self.manager.has_deferred_cleanup
        )

    async def aclose(self) -> None:
        """并发等待者共享同一关闭任务；失败交付后，后续调用可重试关闭。

        等待者取消不取消关闭任务。若取消遮蔽了普通关闭失败，该失败保留到下次显式观察。
        """
        self._close_started = True
        shutdown = self._shutdown_task
        if shutdown is None:
            shutdown = self._shutdown_task = create_boundary_task(self._close_all())
            shutdown.add_done_callback(consume_detached_task_result)
        try:
            await await_owned_task(shutdown)
        except asyncio.CancelledError:
            if shutdown.cancelled() and self._shutdown_task is shutdown:
                self._shutdown_task = None
            raise
        except BaseException:
            if shutdown.done() and self._shutdown_task is shutdown:
                self._shutdown_task = None
            raise

    async def _close_all(self) -> None:
        """等待已受理启动结束，再依次尝试关闭控制入口和插件，汇总尚未交付的失败。"""
        failures: list[BaseException] = []
        delivery = self._startup_delivery
        if delivery is not None:
            delivered = await asyncio.shield(delivery)
            self._startup_delivery = None
            # astart 退出前会确认启动失败是否已交付；关闭流程只接管被等待者取消遮蔽的失败。
            # 等待范围止于这次 astart，不包含调用者后续执行的工作。
            if not delivered and self._startup_task is not None:
                failure = self._startup_task.exception()
                if failure is not None:
                    failures.append(failure)
        try:
            if self.control is not None:
                await self.control.aclose()
        except BaseException as error:
            failures.append(error)
        try:
            await self.manager.aclose()
        except BaseException as error:
            failures.append(error)
        if len(failures) == 1:
            raise failures[0]
        if failures:
            raise BaseExceptionGroup("PLUGIN_RUNTIME_CLOSE_FAILED", failures)

    def task_factory(self, authorization: TaskKnowledgeAuthorization
                     ) -> Callable[[PluginToolContribution], TaskToolPort]:
        """由运行时授权和当前插件合同构造任务工具。"""
        def build(contribution: PluginToolContribution) -> TaskToolPort:
            """管理器资源由实例持有，任务只借用其调用端口。"""
            self._validate_model_tool(contribution)
            return PluginTaskTool(contribution, self.manager, authorization)

        return build
