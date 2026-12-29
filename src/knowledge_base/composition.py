"""知识库本机控制、资料导入、索引构建及查询会话的唯一资源装配入口。

本模块只选择并注入具体 adapter。应用、CLI、端口和领域层均不知道凭据路径或 psycopg；
宿主 launcher 负责生成单次只读上下文；容器入口只从固定挂载重新读取并重新绑定调用。
"""

from __future__ import annotations

import hmac
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager, ExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from agent_contracts.deployment.runtime_layout import KNOWLEDGE_CAS_ROOT_PATH
from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.knowledge.purpose import GENERAL_KNOWLEDGE_POLICY_V1
from agent_contracts.observability.phases import observe_runtime_phase_v1
from agent_contracts.runtime.model_configuration import TaskModelBinding
from knowledge_base.adapters.execution.deployment_paths import PRODUCTION_DEPLOYMENT_PATHS_V1, DeploymentPathsV1
from knowledge_base.application.control.kbctl_runtime import (
    KBCTL_CONFIG_ERROR_EXIT_CODE_V1,
    KBCTL_DATA_ERROR_EXIT_CODE_V1,
    KBCTL_SOFTWARE_ERROR_EXIT_CODE_V1,
    KBCTL_UNAVAILABLE_EXIT_CODE_V1,
    KbctlExecutionError,
    execute_kbctl_invocation_v1,
    parse_kbctl_invocation_v1,
)
from knowledge_base.domain.execution.local_launcher import LocalLauncherContractError, LocalLauncherFailure
from knowledge_base.domain.import_processing.import_operation_identity import ImportOperationIdentityV1

if TYPE_CHECKING:
    from agent_contracts.knowledge.ports import (
        KnowledgeActiveSourcesPort,
        KnowledgeAnalysisPort,
        KnowledgeQueryPort,
        KnowledgeReadScopePort,
    )
    from knowledge_base.adapters.filesystem.evaluation_verification import RootRecordedEvaluationVerificationV1
    from knowledge_base.adapters.postgres.outbox import (
        PostgresOutboxTaskRepository,
    )
    from knowledge_base.adapters.query.locked_tokenizer import LockedTokenizerV1
    from knowledge_base.application.build.operation_runner import (
        KnowledgeVersionBuildWorkerServiceV1,
    )
    from knowledge_base.application.control.local_launcher import (
        ContainerLauncherRuntimeProviderV1,
        LinuxLocalLauncherV1,
    )
    from knowledge_base.application.control.outbox_scheduler import (
        InternalControlScheduler,
    )
    from knowledge_base.application.import_processing.operation_runner import (
        ImportPackageWorkerServiceV1,
        KnowledgeImportPackageParentRunner,
    )
    from knowledge_base.application.query.evaluation import EvaluationQuerySessionV1
    from knowledge_base.domain.build.build_broker import (
        ImportBuildWorkerInputV1,
        ImportPackageIdentityContextBindingV1,
    )
    from knowledge_base.domain.evaluation.evaluation_target import EvaluationTargetBindingV1
    from knowledge_base.domain.execution.execution_output import LauncherExecutionResultV1
    from knowledge_base.domain.execution.local_launcher import (
        LauncherContextV1,
        LocalCommandPlanV1,
        VerifiedRuntimeBindingRecordV1,
    )
    from knowledge_base.domain.execution.service_endpoints import ImportProcessingSlotV1, KnowledgeServiceEndpointsV1
    from knowledge_base.domain.foundation.version import KnowledgeContractBaselineV1
    from knowledge_base.domain.governance.control import (
        DatabaseMigrationBindingV1,
        ImportPackageProcessingRequestV1,
    )
    from knowledge_base.domain.import_processing.document_processing_runtime import DocumentProcessingArtifactIdentityV1
    from knowledge_base.ports.build_broker import ImportBuildDispatchPort
    from knowledge_base.ports.content_task_broker_host import ContentTaskBrokerHostPort
    from knowledge_base.ports.control import (
        DatabaseMigrationApplicationPort,
        ImportPackageProcessingApplicationPort,
        ImportPackageProcessorPort,
        InternalControlApplicationPort,
        KnowledgeControlApplicationPort,
        KnowledgeVersionBuildProcessingApplicationPort,
        KnowledgeVersionBuildProcessorPort,
        LauncherRuntimeProvider,
    )
    from knowledge_base.ports.evaluation import EvaluationExecutionIdentityPortV1
    from knowledge_base.ports.local_launcher import AuthenticatedLocalCallerV1, LauncherTerminationControlPort
    from knowledge_base.ports.management import KnowledgeManagementPortsV1
    from knowledge_base.ports.outbox import OneShotTaskRuntimePort
    from knowledge_base.ports.query import QueryEntryVerificationPort


@dataclass(frozen=True, slots=True)
class ProductionControlRuntimeV1:
    """保存仅由内部到期路由使用的三个一次性任务组件。"""

    outbox_repository: PostgresOutboxTaskRepository
    one_shot_runtime: OneShotTaskRuntimePort
    scheduler: InternalControlScheduler


def build_knowledge_management_ports_v1(
    endpoints: KnowledgeServiceEndpointsV1,
    *,
    resolve_model: Callable[[], AbstractAsyncContextManager[TaskModelBinding]] | None = None,
) -> KnowledgeManagementPortsV1:
    """装配同一端点下的仓储；受理构建时从应用已有的两份只读来源核验基线。"""
    from knowledge_base.adapters.filesystem.version_baseline import KnowledgeContractBaselineResolverV1
    from knowledge_base.adapters.postgres.control import PostgresControlOperationRepository
    from knowledge_base.adapters.postgres.evaluation_preparation import PostgresEvaluationPreparationRepositoryV1
    from knowledge_base.adapters.postgres.evaluation_runs import PostgresEvaluationRunRepositoryV1
    from knowledge_base.adapters.postgres.evaluation_storage import PostgresEvaluationDefinitionRepositoryV1
    from knowledge_base.adapters.postgres.preview import PostgresMaterialPreviewCatalogV1
    from knowledge_base.adapters.postgres.processing import PostgresProcessingReaderV1
    from knowledge_base.adapters.postgres.publication import PostgresPublicationRepositoryV1
    from knowledge_base.application.control.operations import KnowledgeControlService
    from knowledge_base.domain.build.build_reuse import installed_file_index_profile
    from knowledge_base.ports.management import KnowledgeManagementPortsV1

    def build_profile() -> bytes:
        """构建受理与发布从相同的已核验基线取得向量配置身份。"""
        return installed_file_index_profile(KnowledgeContractBaselineResolverV1().resolve())

    repository = PostgresControlOperationRepository(endpoints=endpoints, build_profile_loader=build_profile)
    return KnowledgeManagementPortsV1(
        control=KnowledgeControlService(
            repository, resolve_model=resolve_model, use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
        ),
        import_queue=repository,
        preview=PostgresMaterialPreviewCatalogV1(endpoints=endpoints),
        evaluation_runs=PostgresEvaluationRunRepositoryV1(endpoints=endpoints),
        evaluation_definitions=PostgresEvaluationDefinitionRepositoryV1(endpoints=endpoints),
        evaluation_preparations=PostgresEvaluationPreparationRepositoryV1(endpoints=endpoints),
        processing=PostgresProcessingReaderV1(endpoints=endpoints),
        publications=PostgresPublicationRepositoryV1(endpoints=endpoints, build_profile_loader=build_profile),
    )


class _ClosableContentTaskBrokerV1(Protocol):
    """父处理器生命周期只需要内容代理的幂等关闭能力。"""

    def close(self) -> None: ...


class _BrokerClosingImportPackageProcessorV1:
    """保证父处理器无论成功、失败或取消都关闭唯一内容代理连接。"""

    def __init__(
        self,
        *,
        runner: KnowledgeImportPackageParentRunner,
        broker: _ClosableContentTaskBrokerV1,
    ) -> None:
        self._runner = runner
        self._broker = broker

    async def run_import_package(
        self,
        operation: ImportPackageProcessingRequestV1,
        *,
        space_ref: str,
        manifest_digest: str,
    ) -> None:
        """只转交冻结调用形状，并在调用结束时幂等关闭 broker。"""

        try:
            await self._runner.run_import_package(
                operation,
                space_ref=space_ref,
                manifest_digest=manifest_digest,
            )
        finally:
            self._broker.close()


class _PackagedDatabaseMigrationReleaseIdentityV1:
    """只从当前部署制品内唯一 SQL 与完整目录定义重建迁移发布身份。"""

    def build(
        self,
        *,
        baseline: KnowledgeContractBaselineV1,
        launcher_binding_record_digest: str,
        project_image_verification_record_digest: str,
        project_image_manifest_digest: str,
    ) -> DatabaseMigrationBindingV1:
        """用同一包资源构造宿主与容器都能独立复算的规范绑定。"""

        from knowledge_base.adapters.postgres.migrations import (
            locked_catalog_identity_digest,
            locked_migration_identity,
        )
        from knowledge_base.domain.foundation.version import require_release_selected_knowledge_contract_baseline_v1
        from knowledge_base.domain.governance.control import DatabaseMigrationBindingV1

        require_release_selected_knowledge_contract_baseline_v1(baseline)
        migration_identity = locked_migration_identity()
        return DatabaseMigrationBindingV1(
            version_baseline=baseline,
            migration_artifact_version=migration_identity.artifact_version,
            migration_filename=migration_identity.filename,
            ddl_sha256="sha256:" + migration_identity.sha256,
            locked_catalog_identity_digest=locked_catalog_identity_digest(),
            launcher_binding_record_digest=launcher_binding_record_digest,
            project_image_verification_record_digest=project_image_verification_record_digest,
            project_image_manifest_digest=project_image_manifest_digest,
        )


class _CandidateAuthenticatedDatabaseMigrationBindingResolverV1:
    """以同一候选快照和两项已接受宿主证明形成迁移发布绑定。"""

    def __init__(
        self,
        release_identity: _PackagedDatabaseMigrationReleaseIdentityV1,
    ) -> None:
        self._release_identity = release_identity

    def resolve(
        self,
        *,
        baseline: KnowledgeContractBaselineV1,
        launcher_binding_record: VerifiedRuntimeBindingRecordV1,
        project_image_verification_record: VerifiedRuntimeBindingRecordV1,
        project_image_manifest_digest: str,
    ) -> DatabaseMigrationBindingV1:
        """在宿主副作用前把 zipapp 内发布身份绑定到冻结候选与 live proofs。"""

        from knowledge_base.domain.execution.local_launcher import VerifiedRuntimeBindingRecordV1
        from knowledge_base.domain.foundation.version import require_release_selected_knowledge_contract_baseline_v1

        try:
            require_release_selected_knowledge_contract_baseline_v1(baseline)
            if not (
                isinstance(launcher_binding_record, VerifiedRuntimeBindingRecordV1)
                and launcher_binding_record.binding_id == "knowledge-local-command-launcher"
                and isinstance(project_image_verification_record, VerifiedRuntimeBindingRecordV1)
                and project_image_verification_record.binding_id == "knowledge-project-service-image-digest"
            ):
                raise ValueError("迁移发布身份缺少两项已接受宿主证明")
            launcher_binding_record.require_sha256_evidence("launcher_digest")
            observed_project_manifest = project_image_verification_record.require_sha256_evidence(
                "final_linux_amd64_manifest_digest"
            )
            if not hmac.compare_digest(observed_project_manifest, project_image_manifest_digest):
                raise ValueError("迁移发布身份与项目镜像 proof 不一致")
            return self._release_identity.build(
                baseline=baseline,
                launcher_binding_record_digest=launcher_binding_record.record_digest,
                project_image_verification_record_digest=project_image_verification_record.record_digest,
                project_image_manifest_digest=project_image_manifest_digest,
            )
        except LocalLauncherFailure:
            raise
        except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
            raise LocalLauncherFailure("launcher_binding_unavailable") from None


def build_production_control_runtime_v1(
    *,
    launcher_context: LauncherContextV1,
    version_baseline: KnowledgeContractBaselineV1,
    service_endpoints: KnowledgeServiceEndpointsV1 | None = None,
) -> ProductionControlRuntimeV1:
    """以同一 launcher invocation 和知识合同基线组合现有 production adapters。

    参数:
        launcher_context（LauncherContextV1）表示宿主密封且容器已复核时效的当前调用上下文。
        version_baseline（KnowledgeContractBaselineV1）表示由当前发布真源选中并与上下文绑定的知识合同基线。
        service_endpoints（KnowledgeServiceEndpointsV1 | None）表示已经重绑当前上下文的端点；为空时从固定文件读取。

    返回:
        ProductionControlRuntimeV1: 共用同一身份的待办仓储、一次性任务运行时和内部调度器。
    """

    from knowledge_base.adapters.execution.linux_launcher import (
        PosixOneShotBrokerClientTransportV1,
    )
    from knowledge_base.adapters.execution.one_shot_runtime import (
        PosixOneShotTaskRuntimeV1,
    )
    from knowledge_base.adapters.execution.task_result_consumer import (
        StableFdOneShotTaskResultConsumerV1,
        registered_authoritative_observation_ports_v1,
    )
    from knowledge_base.adapters.postgres.outbox import (
        PostgresOutboxTaskRepository,
    )
    from knowledge_base.application.control.outbox_scheduler import (
        InternalControlScheduler,
    )
    from knowledge_base.domain.execution.local_launcher import LauncherContextV1
    from knowledge_base.domain.foundation.version import (
        KnowledgeContractBaselineV1,
        require_release_selected_knowledge_contract_baseline_v1,
    )

    if not isinstance(launcher_context, LauncherContextV1) or not isinstance(
        version_baseline,
        KnowledgeContractBaselineV1,
    ):
        raise LocalLauncherFailure("launcher_binding_unavailable")
    try:
        require_release_selected_knowledge_contract_baseline_v1(version_baseline)
    except ValueError:
        raise LocalLauncherFailure("launcher_binding_unavailable") from None
    if not (
        hmac.compare_digest(
            launcher_context.candidate_lock_digest,
            version_baseline.candidate_lock_digest,
        )
        and hmac.compare_digest(
            launcher_context.version_manifest_digest,
            version_baseline.version_manifest_digest,
        )
    ):
        raise LocalLauncherFailure("launcher_binding_unavailable")

    endpoints = _load_control_service_endpoints_v1(launcher_context) if service_endpoints is None else service_endpoints
    outbox_repository = PostgresOutboxTaskRepository(endpoints=endpoints)
    result_consumer = StableFdOneShotTaskResultConsumerV1(
        version_baseline=version_baseline,
        observation_ports=registered_authoritative_observation_ports_v1(),
    )
    one_shot_runtime = PosixOneShotTaskRuntimeV1(
        transport=PosixOneShotBrokerClientTransportV1(),
        result_consumer=result_consumer,
        baseline=version_baseline,
        launcher_invocation_ref=launcher_context.invocation_ref,
    )
    scheduler = InternalControlScheduler(outbox_repository, one_shot_runtime)

    return ProductionControlRuntimeV1(
        outbox_repository=outbox_repository,
        one_shot_runtime=one_shot_runtime,
        scheduler=scheduler,
    )


class ProductionKbctlApplicationFactoryV1:
    """按可信 kbctl 调用的执行与后续观察需求延迟装配生产应用服务。"""

    def __init__(
        self,
        *,
        import_build_dispatcher: ImportBuildDispatchPort | None = None,
        import_build_dispatcher_provider: Callable[[], ImportBuildDispatchPort] | None = None,
        knowledge_version_build_processor: KnowledgeVersionBuildProcessorPort | None = None,
        knowledge_version_build_processor_provider: (Callable[[], KnowledgeVersionBuildProcessorPort] | None) = None,
        service_endpoints: KnowledgeServiceEndpointsV1 | None = None,
    ) -> None:
        """登记资料处理和索引构建的显式实例或惰性生产 provider。

        参数:
            import_build_dispatcher（ImportBuildDispatchPort | None）表示可选的当前调用专属宿主 broker 客户端。
            import_build_dispatcher_provider（Callable[[], ImportBuildDispatchPort] | None）表示按需创建该 broker
                客户端的无参函数。
            knowledge_version_build_processor（KnowledgeVersionBuildProcessorPort | None）表示可选的知识版本构建
                应用端口。
            knowledge_version_build_processor_provider（Callable[[], KnowledgeVersionBuildProcessorPort] | None）表示
                按需创建构建应用端口的无参函数。
            service_endpoints（KnowledgeServiceEndpointsV1 | None）表示可信组合根端点；为空时首次连接前读同调用绑定。
        """

        if import_build_dispatcher is not None and import_build_dispatcher_provider is not None:
            raise ValueError("资料导入宿主派发器只能显式注入或延迟创建")
        if import_build_dispatcher_provider is not None and not callable(import_build_dispatcher_provider):
            raise ValueError("资料导入宿主派发器创建函数必须可调用")
        if knowledge_version_build_processor is not None and knowledge_version_build_processor_provider is not None:
            raise ValueError("知识版本构建处理器只能显式注入或延迟创建")
        if knowledge_version_build_processor_provider is not None and not callable(
            knowledge_version_build_processor_provider
        ):
            raise ValueError("知识版本构建处理器创建函数必须可调用")
        self._import_build_dispatcher = import_build_dispatcher
        self._import_build_dispatcher_provider = import_build_dispatcher_provider
        self._knowledge_version_build_processor = knowledge_version_build_processor
        self._knowledge_version_build_processor_provider = knowledge_version_build_processor_provider
        self._service_endpoints = service_endpoints

    def _resolve_service_endpoints(self) -> KnowledgeServiceEndpointsV1:
        """按需加载并复用同次调用端点，不默认落到正式环境。"""
        if self._service_endpoints is None:
            self._service_endpoints = _load_control_service_endpoints_v1()
        return self._service_endpoints

    def build_control(self) -> KnowledgeControlApplicationPort:
        """只装配控制仓储；普通行政和状态路由不加载 broker 身份。

        返回:
            KnowledgeControlApplicationPort: 仅绑定 PostgreSQL 控制仓储的行政与状态应用端口。
        """

        from knowledge_base.adapters.filesystem.version_baseline import read_runtime_version_baseline_record_v1
        from knowledge_base.adapters.postgres.control import (
            PostgresControlOperationRepository,
        )
        from knowledge_base.application.control.operations import (
            KnowledgeControlService,
        )
        from knowledge_base.domain.build.build_reuse import installed_file_index_profile

        return KnowledgeControlService(PostgresControlOperationRepository(
            endpoints=self._resolve_service_endpoints(),
            build_profile_loader=lambda: installed_file_index_profile(read_runtime_version_baseline_record_v1()),
        ), use_policy=GENERAL_KNOWLEDGE_POLICY_V1)

    def build_database_migration(
        self,
        binding: DatabaseMigrationBindingV1,
    ) -> DatabaseMigrationApplicationPort:
        """复核 launcher 注入的发布绑定后只装配 migrator。

        参数:
            binding（DatabaseMigrationBindingV1）表示宿主与容器可独立复算的当前迁移发布身份。

        返回:
            DatabaseMigrationApplicationPort: 持有迁移专用数据库适配器和已核验绑定的应用端口。
        """

        from knowledge_base.adapters.postgres.database_migration import (
            PostgresDatabaseMigrationAdapter,
            require_current_database_migration_binding_v1,
        )
        from knowledge_base.application.control.database_migration import (
            KnowledgeDatabaseMigrationService,
        )
        from knowledge_base.domain.foundation.version import require_release_selected_knowledge_contract_baseline_v1
        from knowledge_base.domain.governance.control import DatabaseMigrationBindingV1

        try:
            if not isinstance(binding, DatabaseMigrationBindingV1):
                raise TypeError("数据库迁移服务缺少 launcher 认证绑定")
            require_release_selected_knowledge_contract_baseline_v1(binding.version_baseline)
            require_current_database_migration_binding_v1(binding)
        except (RuntimeError, TypeError, ValueError):
            raise KbctlExecutionError("launcher_binding_unavailable") from None
        return KnowledgeDatabaseMigrationService(
            PostgresDatabaseMigrationAdapter(endpoints=self._resolve_service_endpoints()),
            binding=binding,
        )

    def build_internal_control(self) -> InternalControlApplicationPort:
        """只为真正消费一次性任务的 internal due 路由装配完整运行时。

        返回:
            InternalControlApplicationPort: 与当前 launcher 身份绑定的 Qdrant 待办维护应用端口。
        """

        from knowledge_base.application.control.internal_tasks import (
            KnowledgeInternalControlService,
        )

        try:
            launcher_context, version_baseline = _load_control_runtime_identity_v1()
            runtime = build_production_control_runtime_v1(
                launcher_context=launcher_context,
                version_baseline=version_baseline,
                service_endpoints=self._resolve_service_endpoints(),
            )
        except (LocalLauncherContractError, LocalLauncherFailure, OSError):
            raise KbctlExecutionError("launcher_binding_unavailable") from None
        return KnowledgeInternalControlService(runtime.scheduler)

    def build_import_package_processing(self) -> ImportPackageProcessingApplicationPort:
        """创建按操作引用处理一个固定导入包的应用服务。

        返回:
            ImportPackageProcessingApplicationPort: 绑定状态仓储和共用宿主 broker 的资料处理应用端口。
        """

        dispatcher = self._import_build_dispatcher
        if dispatcher is None:
            provider = self._import_build_dispatcher_provider
            if provider is None:
                raise KbctlExecutionError("launcher_binding_unavailable")
            dispatcher = provider()
            if not callable(getattr(dispatcher, "launch", None)):
                raise KbctlExecutionError("launcher_binding_unavailable")
            self._import_build_dispatcher = dispatcher
        from knowledge_base.adapters.postgres.control import (
            PostgresControlOperationRepository,
        )
        from knowledge_base.application.import_processing.operation_runner import (
            ImportPackageProcessingService,
        )

        return ImportPackageProcessingService(
            PostgresControlOperationRepository(endpoints=self._resolve_service_endpoints()),
            dispatcher,
        )

    def build_knowledge_version_build_processing(
        self,
    ) -> KnowledgeVersionBuildProcessingApplicationPort:
        """延迟创建按操作引用运行一次索引构建的生产应用。

        返回:
            KnowledgeVersionBuildProcessingApplicationPort: 本工厂缓存且只接受数据库操作引用的构建应用端口。
        """

        processor = self._knowledge_version_build_processor
        if processor is None:
            provider = self._knowledge_version_build_processor_provider
            if provider is None:
                raise KbctlExecutionError("launcher_binding_unavailable")
            processor = provider()
            if not callable(getattr(processor, "run", None)):
                raise KbctlExecutionError("launcher_binding_unavailable")
            self._knowledge_version_build_processor = processor
        return processor


def build_kbctl_application_factory_v1() -> ProductionKbctlApplicationFactoryV1:
    """创建延迟生产工厂；尚缺的外部处理能力在数据库领取前失败关闭。

    返回:
        ProductionKbctlApplicationFactoryV1: 仅在所选路由需要时装配对应生产边界的应用工厂。
    """

    return ProductionKbctlApplicationFactoryV1(
        import_build_dispatcher_provider=build_production_import_build_dispatcher_v1,
        knowledge_version_build_processor_provider=(build_production_knowledge_version_build_processor_v1),
    )


def build_production_import_build_dispatcher_v1() -> ImportBuildDispatchPort:
    """kbctl 只构造共用宿主 broker 客户端，不直接领取或处理资料包。

    返回:
        ImportBuildDispatchPort: 连接当前 invocation 专属 Unix socket 的密封任务派发端口。
    """

    from knowledge_base.adapters.build.build_broker_client import PosixImportBuildDispatchV1

    return PosixImportBuildDispatchV1()


def build_production_content_task_broker_host_v1(
    *, deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
) -> ContentTaskBrokerHostPort:
    """按当前发布选择和固定宿主路径构造内容子任务宿主适配器。

    参数:
        deployment_paths（DeploymentPathsV1）表示仍持有稳定批准根句柄的部署能力。

    返回:
        ContentTaskBrokerHostPort: 管理 ClamAV 和文档解析子任务生命周期的 Linux 宿主端口。
    """

    from knowledge_base.adapters.execution.content_task_broker_host import (
        PosixContentTaskBrokerHostV1,
    )

    return PosixContentTaskBrokerHostV1(deployment_paths=deployment_paths)


def build_production_import_parent_runner_v1(
    task_input: ImportBuildWorkerInputV1,
) -> ImportPackageProcessorPort:
    """以一次密封输入装配唯一资料处理父任务和内容子任务代理。

    参数:
        task_input（ImportBuildWorkerInputV1）表示宿主 broker 密封且父工作器已解码的资料处理输入。

    返回:
        ImportPackageProcessorPort: 绑定数据库、导入箱、内容代理和专属资源清理的父任务端口。
    """

    from knowledge_base.adapters.document_processing.document_processing_runtime import (
        read_document_processing_runtime_binding_v1,
    )
    from knowledge_base.adapters.document_processing.import_claim_resources import (
        PosixImportClaimResourceFactoryV1,
    )
    from knowledge_base.adapters.execution.content_task_broker import (
        BrokerCanonicalMalwareScannerFactoryV1,
        PosixContentTaskBrokerClientV1,
    )
    from knowledge_base.adapters.execution.knowledge_service_endpoints_runtime import (
        read_knowledge_service_endpoints_binding_v1,
    )
    from knowledge_base.adapters.filesystem.content_addressed_store import (
        PosixContentAddressedStore,
        Sha256TwoLevelContentAddressedPathPolicyV1,
    )
    from knowledge_base.adapters.filesystem.import_inbox import PosixImportInbox
    from knowledge_base.adapters.postgres.contract import PostgresCredentialProfileV1
    from knowledge_base.adapters.postgres.import_catalog import PostgresImportCatalog
    from knowledge_base.adapters.postgres.import_claim_window import (
        PostgresImportClaimWindowAuthority,
    )
    from knowledge_base.adapters.postgres.malware_scan_time import (
        PostgresMalwareScanTimeObservationProviderV1,
    )
    from knowledge_base.adapters.postgres.operation_authority import PostgresOperationAuthorityGuardV1
    from knowledge_base.application.import_processing.claim_processor import (
        UniqueImportClaimProcessorFactoryV1,
    )
    from knowledge_base.application.import_processing.operation_runner import (
        KnowledgeImportPackageParentRunner,
    )
    from knowledge_base.domain.build.build_broker import (
        ImportBuildOperationKindV1,
        ImportBuildWorkerInputV1,
        ImportPackageIdentityContextBindingV1,
    )
    from knowledge_base.domain.foundation.cas_space import canonical_space_cas_leaf_v1

    if (
        not isinstance(task_input, ImportBuildWorkerInputV1)
        or task_input.operation_kind is not ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING
        or not isinstance(task_input.authority_binding, ImportPackageIdentityContextBindingV1)
    ):
        raise KnowledgeContractError("资料处理生产装配必须使用固定导入父任务输入")
    authority = task_input.authority_binding
    runtime_binding = read_document_processing_runtime_binding_v1(task_input)
    endpoints = read_knowledge_service_endpoints_binding_v1(task_input)
    time_observations = PostgresMalwareScanTimeObservationProviderV1(endpoints=endpoints)
    broker: PosixContentTaskBrokerClientV1 | None = None
    try:
        broker = PosixContentTaskBrokerClientV1(time_observations=time_observations)
        _require_import_broker_identity_v1(task_input=task_input, authority=authority, broker=broker)
        storage_capacity = PosixContentAddressedStore(
            root=Path(KNOWLEDGE_CAS_ROOT_PATH) / canonical_space_cas_leaf_v1(authority.space_ref),
            path_policy=Sha256TwoLevelContentAddressedPathPolicyV1(),
            capacity_profile=task_input.storage_capacity_profile,
        )
        resources = PosixImportClaimResourceFactoryV1(
            storage_capacity=storage_capacity,
            capacity_profile=task_input.storage_capacity_profile,
            docling_tasks=broker,
            malware_tasks=broker,
            canonical_scanners=BrokerCanonicalMalwareScannerFactoryV1(malware_tasks=broker),
            classifier_identity_digest=runtime_binding.classifier_identity_digest,
            pdf_structure_runtime_identity_digest=runtime_binding.parser_identity_digest,
            parser_identity_digest=runtime_binding.parser_identity_digest,
            parser_policy_digest=runtime_binding.parser_policy_digest,
            cas_root=Path(KNOWLEDGE_CAS_ROOT_PATH),
        )
        runner = KnowledgeImportPackageParentRunner(
            storage_capacity=storage_capacity,
            inbox=PosixImportInbox(),
            catalog=PostgresImportCatalog(endpoints=endpoints),
            claim_window_authority=PostgresImportClaimWindowAuthority(endpoints=endpoints),
            processor_factory=UniqueImportClaimProcessorFactoryV1(resources),
            operation_authority=PostgresOperationAuthorityGuardV1(
                endpoints=endpoints, profile=PostgresCredentialProfileV1.IMPORT_BUILD_SERVICE, probe=broker,
            ),
        )
        return _BrokerClosingImportPackageProcessorV1(runner=runner, broker=broker)
    except BaseException:
        if broker is not None:
            broker.close()
        raise


def _require_import_broker_identity_v1(
    *,
    task_input: ImportBuildWorkerInputV1,
    authority: ImportPackageIdentityContextBindingV1,
    broker: object,
) -> None:
    """在读取导入箱或领取数据库记录前重证宿主代理操作身份。"""

    identity = getattr(broker, "operation_identity", None)
    try:
        expected = ImportOperationIdentityV1(
            operation_ref=authority.operation_ref,
            parent_started_boottime_ns=task_input.preclaim_boottime_ns,
            parent_deadline_boottime_ns=task_input.operation_deadline_boottime_ns,
        )
    except KnowledgeContractError as error:
        raise KnowledgeContractError("密封父任务的内容子任务代理身份无效") from error
    if identity != expected:
        raise KnowledgeContractError("内容子任务代理身份与密封父任务不一致")


def build_import_package_worker_v1(
    task_input: ImportBuildWorkerInputV1,
) -> ImportPackageWorkerServiceV1:
    """父工作入口二次读 PG 后调用绑定当前 sealed input 的唯一资料处理器。

    参数:
        task_input（ImportBuildWorkerInputV1）表示父工作器启动时接收的密封资料导入输入。

    返回:
        ImportPackageWorkerServiceV1: 使用同一输入装配且只运行一次的资料导入工作器服务。
    """

    from knowledge_base.application.import_processing.operation_runner import (
        ImportPackageWorkerServiceV1,
    )

    return ImportPackageWorkerServiceV1(
        runner=build_production_import_parent_runner_v1(task_input),
    )


def build_production_knowledge_version_build_processor_v1() -> KnowledgeVersionBuildProcessorPort:
    """在短生命周期 kbctl 中只解析权威绑定并请求专用宿主 broker。

    返回:
        KnowledgeVersionBuildProcessorPort: 绑定 PostgreSQL 状态读取和宿主构建派发的应用端口。
    """

    from knowledge_base.adapters.build.build_broker_client import (
        PosixBuildControlBrokerV1,
        PosixImportBuildDispatchV1,
    )
    from knowledge_base.adapters.filesystem.canonical_evidence import PosixCanonicalEvidenceVerifierV1
    from knowledge_base.adapters.postgres.build_attempts import PostgresBuildAttemptCompletion
    from knowledge_base.adapters.postgres.build_finalization import PostgresBuildFinalizationReader
    from knowledge_base.adapters.postgres.contract import PostgresCredentialProfileV1
    from knowledge_base.adapters.postgres.control import (
        PostgresControlOperationRepository,
    )
    from knowledge_base.adapters.postgres.operation_authority import PostgresOperationAuthorityGuardV1
    from knowledge_base.application.build.coverage import BuildCoverageVerifierV1
    from knowledge_base.application.build.finalization import KnowledgeBuildFinalizationServiceV1
    from knowledge_base.application.build.operation_runner import (
        KnowledgeVersionBuildProcessingServiceV1,
        _new_uuidv7,
    )

    endpoints = _load_control_service_endpoints_v1()
    def build_coverage() -> BuildCoverageVerifierV1:
        """在采用成功构建结果前加载受信分词器核验覆盖，普通任务派发不读取模型。"""
        from knowledge_base.adapters.execution.linux_launcher import PosixLauncherContextReaderV1
        from knowledge_base.adapters.query.locked_tokenizer import LockedTokenizerV1
        from knowledge_base.adapters.query.tokenizer_runtime_binding import parse_control_tokenizer_runtime_binding_v1

        context, _ = _load_control_runtime_identity_v1()
        binding = parse_control_tokenizer_runtime_binding_v1(
            PosixLauncherContextReaderV1().read_build_tokenizer(), context=context,
        )
        tokenizer = LockedTokenizerV1(model_root=Path(binding.container_root), binding=binding)
        return BuildCoverageVerifierV1(tokenizer=tokenizer, tokenizer_identity=binding.identity)

    control_broker = PosixBuildControlBrokerV1()
    return KnowledgeVersionBuildProcessingServiceV1(
        status_reader=PostgresControlOperationRepository(endpoints=endpoints),
        dispatcher=PosixImportBuildDispatchV1(),
        wake_acknowledger=control_broker,
        finalizer=KnowledgeBuildFinalizationServiceV1(
            reader=PostgresBuildFinalizationReader(endpoints=endpoints),
            completion=PostgresBuildAttemptCompletion(endpoints=endpoints),
            canonical=PosixCanonicalEvidenceVerifierV1(), ref_factory=_new_uuidv7, coverage_factory=build_coverage,
            operation_authority=PostgresOperationAuthorityGuardV1(
                endpoints=endpoints, profile=PostgresCredentialProfileV1.CONTROL_SERVICE,
                probe=control_broker,
            ),
        ),
    )


def build_knowledge_version_build_worker_v1(
    task_input: ImportBuildWorkerInputV1,
    *, profile_digest: bytes,
) -> KnowledgeVersionBuildWorkerServiceV1:
    """在资料导入构建容器内装配二次身份与授权状态读取和唯一索引运行器。

    参数:
        task_input（ImportBuildWorkerInputV1）表示宿主 broker 密封的知识版本构建输入与权限绑定。
        profile_digest（bytes）表示工作器按当前已核发布记录取得的索引计算身份。

    返回:
        KnowledgeVersionBuildWorkerServiceV1: 共享同一 Linux 启动时钟和密封输入的单次构建工作器。
    """

    from knowledge_base.adapters.build_runtime import (
        ProductionKnowledgeVersionBuildRunnerProviderV1,
        linux_boottime_ns_v1,
    )
    from knowledge_base.application.build.operation_runner import (
        KnowledgeVersionBuildWorkerServiceV1,
    )

    return KnowledgeVersionBuildWorkerServiceV1(
        runner_provider=ProductionKnowledgeVersionBuildRunnerProviderV1(
            task_input=task_input,
            profile_digest=profile_digest,
            boottime_ns=linux_boottime_ns_v1,
        ),
        monotonic_ns=linux_boottime_ns_v1,
    )


def _load_control_service_endpoints_v1(context: LauncherContextV1 | None = None) -> KnowledgeServiceEndpointsV1:
    """在任何控制数据库连接前把固定端点文件与同次 launcher 上下文重绑。

    参数:
        context（LauncherContextV1 | None）表示组合根已读回的上下文；为空时复用唯一固定 reader 取得。

    返回:
        KnowledgeServiceEndpointsV1: 已核全部字段、摘要与规范字节的内部端点。
    """
    from knowledge_base.adapters.execution.knowledge_service_endpoints_runtime import (
        parse_control_service_endpoints_binding_v1,
    )
    from knowledge_base.adapters.execution.linux_launcher import PosixLauncherContextReaderV1

    if context is None:
        context, _baseline = _load_control_runtime_identity_v1()
    try:
        return parse_control_service_endpoints_binding_v1(
            PosixLauncherContextReaderV1().read_service_endpoints(), context=context,
        )
    except (KnowledgeContractError, LocalLauncherFailure, OSError, ValueError):
        raise LocalLauncherFailure("launcher_binding_unavailable") from None


def _load_control_runtime_identity_v1() -> tuple[LauncherContextV1, KnowledgeContractBaselineV1]:
    """从与 launcher provider 相同的固定挂载绑定 runtime invocation。"""

    from knowledge_base.adapters.execution.linux_launcher import PosixLauncherContextReaderV1
    from knowledge_base.domain.execution.local_launcher import parse_launcher_context_v1
    from knowledge_base.domain.foundation.version import require_release_selected_knowledge_contract_baseline_v1

    reader = PosixLauncherContextReaderV1()
    try:
        context = parse_launcher_context_v1(reader.read_context())
        baseline = reader.read_baseline()
        require_release_selected_knowledge_contract_baseline_v1(baseline)
    except (LocalLauncherContractError, LocalLauncherFailure, OSError, ValueError):
        raise LocalLauncherFailure("launcher_binding_unavailable") from None
    return context, baseline


async def run_kbctl_v1(
    arguments: Sequence[str],
    *,
    launcher_factory: Callable[[], LauncherRuntimeProvider],
    execution_envelope: bool = False,
) -> str:
    """执行一条 kbctl 命令，并在组合层将具体适配器失败映射为控制失败。

    参数:
        arguments（Sequence[str]）表示容器入口收到的完整 kbctl 参数序列。
        launcher_factory（Callable[[], LauncherRuntimeProvider]）表示解析成功后才构造的容器端口工厂；
            非法 argv 不得触碰宿主运行能力。
        execution_envelope（bool）表示是否返回私有执行回执，默认为 False。

    返回:
        str: 以换行结束的稳定 JSON；默认返回公开命令结果，启用 execution_envelope 时返回包含该
            原文及调用绑定、后续提示的私有回执。

    边界:
        CLI 只接收 KbctlExecutionError 或未知异常；PostgreSQL、构建 worker 与本机 launcher
        的具体异常必须在本装配层映射为稳定失败码和 sysexits 处置。
    """

    from knowledge_base.adapters.postgres.contract import (
        PostgresConnectionError,
        PostgresCredentialError,
        PostgresStatementExecutionError,
        PostgresStatementRejectedError,
    )
    from knowledge_base.application.build.operation_runner import KnowledgeVersionBuildProcessingError

    try:
        invocation = parse_kbctl_invocation_v1(arguments)
        launcher = launcher_factory()
        application_factory = build_kbctl_application_factory_v1()
        return await execute_kbctl_invocation_v1(
            invocation,
            application_factory=application_factory,
            launcher=launcher,
            execution_envelope=execution_envelope,
        )
    except KbctlExecutionError:
        raise
    except KnowledgeVersionBuildProcessingError as error:
        raise KbctlExecutionError(
            error.failure_code,
            exit_code=KBCTL_DATA_ERROR_EXIT_CODE_V1,
            diagnostic_error=error,
        ) from error
    except LocalLauncherFailure as error:
        raise KbctlExecutionError(error.failure_code, exit_code=KBCTL_CONFIG_ERROR_EXIT_CODE_V1) from error
    except PostgresCredentialError as error:
        raise KbctlExecutionError(
            "postgres_credentials_unavailable", exit_code=KBCTL_CONFIG_ERROR_EXIT_CODE_V1,
        ) from error
    except PostgresStatementRejectedError as error:
        raise KbctlExecutionError(error.failure_code, exit_code=KBCTL_DATA_ERROR_EXIT_CODE_V1) from error
    except PostgresStatementExecutionError as error:
        raise KbctlExecutionError(
            "postgres_statement_failed",
            exit_code=KBCTL_SOFTWARE_ERROR_EXIT_CODE_V1,
            diagnostic_error=error,
        ) from error
    except PostgresConnectionError as error:
        raise KbctlExecutionError(
            "postgres_connection_unavailable", exit_code=KBCTL_UNAVAILABLE_EXIT_CODE_V1,
        ) from error
    except KnowledgeContractError as error:
        raise KbctlExecutionError("control_contract_invalid", exit_code=KBCTL_DATA_ERROR_EXIT_CODE_V1) from error


def build_linux_local_launcher_v1(
    *,
    authenticated_caller: AuthenticatedLocalCallerV1 | None = None,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
    binding_probe_runner: Callable[[bytes], tuple[bytes, str]] | None = None,
    termination_control: LauncherTerminationControlPort | None = None,
    import_slot: ImportProcessingSlotV1 | None = None,
) -> LinuxLocalLauncherV1:
    """装配宿主 launcher，并只接收 bootstrap 一次消费后的最小身份。

    参数:
        authenticated_caller（AuthenticatedLocalCallerV1 | None）表示 bootstrap 从内核事实形成并一次消费的调用者身份。
        deployment_paths（DeploymentPathsV1）表示部署方持续持有的批准根绑定，不从命令参数或环境变量解析。
        binding_probe_runner（Callable[[bytes], tuple[bytes, str]] | None）表示受控宿主的实际探针执行边界；
            缺省使用正式固定入口，隔离装配须真实满足同一探针流程并绑定同一部署对象。
        termination_control（LauncherTerminationControlPort | None）表示本次宿主入口拥有的停止与收尾保护能力。

    返回:
        LinuxLocalLauncherV1: 绑定当前发布证明、Docker 运行时和 invocation 专属 broker 的宿主启动器。
    """

    from knowledge_base.adapters.execution.linux_launcher import (
        PosixDockerLauncherRuntimeV1,
        PosixInvocationScopedTaskBrokerFactoryV1,
    )
    from knowledge_base.adapters.execution.linux_launcher_proofs import (
        CandidateLockedLauncherProofsV1,
        CandidateLockedOneShotProducerRegistryV1,
    )
    from knowledge_base.adapters.execution.linux_task_engine import (
        PosixDockerOneShotHostTaskEngineV1,
    )
    from knowledge_base.adapters.execution.storage_capacity import read_installed_capacity_profile_v1
    from knowledge_base.adapters.filesystem.version_baseline import (
        KnowledgeContractBaselineResolverV1,
    )
    from knowledge_base.adapters.governance.binding_record_verifier import RootRuntimeBindingRecordVerifierV1
    from knowledge_base.application.control.local_launcher import LinuxLocalLauncherV1

    deployment_paths.require_unchanged()
    capacity_profile = read_installed_capacity_profile_v1(deployment_paths)
    service_endpoints = deployment_paths.service_endpoints
    proofs = CandidateLockedLauncherProofsV1(
        deployment_paths=deployment_paths,
        probe_runner=binding_probe_runner,
    )
    migration_release_identity = _PackagedDatabaseMigrationReleaseIdentityV1()
    verifier = RootRuntimeBindingRecordVerifierV1(proofs.factories, deployment_paths=deployment_paths)
    runtime = PosixDockerLauncherRuntimeV1(
        binding_verifier=verifier,
        deployment_paths=deployment_paths,
        authenticated_caller=authenticated_caller,
        build_tokenizer_resolver=proofs.resolve_control_tokenizer_binding_v1,
    )

    def build_task_engine(
        launcher_invocation_ref: str,
        baseline: KnowledgeContractBaselineV1,
        project_image_reference: str,
        project_image_manifest_digest: str,
        document_processing_artifacts: DocumentProcessingArtifactIdentityV1 | None,
    ) -> PosixDockerOneShotHostTaskEngineV1:
        """为单次 launcher 固定构造唯一 root Docker 引擎。"""

        return PosixDockerOneShotHostTaskEngineV1(
            launcher_invocation_ref=launcher_invocation_ref,
            version_baseline=baseline,
            project_image_reference=project_image_reference,
            project_image_manifest_digest=project_image_manifest_digest,
            document_processing_artifacts=document_processing_artifacts,
            tokenizer_binding=proofs.resolve_tokenizer_binding_v1(baseline),
            deployment_paths=deployment_paths,
            service_endpoints=service_endpoints,
            storage_capacity_profile=capacity_profile,
            import_slot=import_slot if document_processing_artifacts is not None else None,
        )

    broker_factory = PosixInvocationScopedTaskBrokerFactoryV1(
        registry=CandidateLockedOneShotProducerRegistryV1(deployment_paths=deployment_paths),
        engine_factory=build_task_engine,
        deployment_paths=deployment_paths,
    )

    return LinuxLocalLauncherV1(
        baseline=KnowledgeContractBaselineResolverV1(deployment_paths=deployment_paths),
        runtime=runtime,
        database_migration_binding=_CandidateAuthenticatedDatabaseMigrationBindingResolverV1(
            migration_release_identity,
        ),
        broker_factory=broker_factory,
        service_endpoints=service_endpoints,
        storage_capacity_profile=capacity_profile,
        import_slot=import_slot,
        termination_control=termination_control,
    )


def run_host_launcher_plan_v1(
    plan: LocalCommandPlanV1,
    *,
    authenticated_caller: AuthenticatedLocalCallerV1 | None = None,
    deployment_paths: DeploymentPathsV1 = PRODUCTION_DEPLOYMENT_PATHS_V1,
    binding_probe_runner: Callable[[bytes], tuple[bytes, str]] | None = None,
    termination_control: LauncherTerminationControlPort | None = None,
) -> LauncherExecutionResultV1:
    """执行已经由宿主固定解析器形成的计划；生产调用必须携带一次身份。

    参数:
        plan（LocalCommandPlanV1）表示宿主入口已从冻结参数集解析出的不可变执行计划。
        authenticated_caller（AuthenticatedLocalCallerV1 | None）表示 bootstrap 提供且不得复用的可信调用者身份。
        deployment_paths（DeploymentPathsV1）表示启动前固定的宿主路径，调用期间必须保持批准根上下文打开。
        binding_probe_runner（Callable[[bytes], tuple[bytes, str]] | None）表示与该部署绑定的实际探针执行边界。
        termination_control（LauncherTerminationControlPort | None）表示本次停止请求；控制槽退出继续受同一 owner 保护。

    返回:
        LauncherExecutionResultV1: 执行结果；返回前已完成精确清理并释放控制槽。
    """

    from knowledge_base.adapters.execution.linux_launcher import hold_control_container_slot_v1
    from knowledge_base.application.control.local_launcher import hold_launcher_resource_v1

    slot = hold_control_container_slot_v1(deployment_paths, plan)
    with ExitStack() as resources:
        with observe_runtime_phase_v1("control_queue", operation_ref=plan.processing_operation_ref):
            import_slot = resources.enter_context(slot if termination_control is None else
                                                  hold_launcher_resource_v1(slot, termination_control))
        return build_linux_local_launcher_v1(
            authenticated_caller=authenticated_caller,
            deployment_paths=deployment_paths,
            binding_probe_runner=binding_probe_runner,
            termination_control=termination_control,
            import_slot=import_slot,
        ).execute_plan(plan)


def build_container_launcher_runtime_provider_v1() -> ContainerLauncherRuntimeProviderV1:
    """装配容器内固定上下文读取器，不接受调用方路径或现场配置。

    返回:
        ContainerLauncherRuntimeProviderV1: 从三个固定只读挂载重建可信调用的容器内 provider。
    """

    from knowledge_base.adapters.execution.linux_launcher import PosixLauncherContextReaderV1
    from knowledge_base.application.control.local_launcher import (
        ContainerLauncherRuntimeProviderV1,
    )

    return ContainerLauncherRuntimeProviderV1(
        reader=PosixLauncherContextReaderV1(),
        database_migration_release_identity=_PackagedDatabaseMigrationReleaseIdentityV1(),
    )


@dataclass(frozen=True, slots=True)
class KnowledgeConversationServicesV1:
    """同一资源上下文交付的读取能力；查询和活动目录可以由同一对象实现。"""

    query: KnowledgeQueryPort
    analysis: KnowledgeAnalysisPort
    read_scope: KnowledgeReadScopePort
    active_sources: KnowledgeActiveSourcesPort


@asynccontextmanager
async def build_production_knowledge_conversation_services_v1(
    *, startup_deadline_boottime_ns: int,
    run_canonical_read: Callable[[Callable[[], bytes]], Awaitable[bytes]],
) -> AsyncIterator[KnowledgeConversationServicesV1]:
    """在应用 lifespan 中装配知识查询、目录与原文读取服务；网络端点来自固定安装记录。

    启动在应用剩余预算内核对候选、部署制品与安装身份，不读取开发校准记录，也不缓存账户或资料授权。
    PG 每次目录或保护关闭独立事务；单次来源重核可限定复用连接，不复用允许结论。
    两个 HTTP 客户端在本上下文退出时统一关闭；tokenizer 只装载一次
    已核四文件字节；正文 reader 每次授权后取得并关闭固定容器目标下的稳定句柄。

    参数:
        startup_deadline_boottime_ns（int）表示本次应用启动剩余预算换算的 Linux BOOTTIME 截止。
        run_canonical_read（Callable[[Callable[[], bytes]], Awaitable[bytes]]）表示应用共享有界 I/O runner，
            取消必须等原正文读取工作完成。

    返回:
        AsyncIterator[KnowledgeConversationServicesV1]:
            查询、原文读取、活动来源和单次来源重核资源端口；
            两服务共用正文读取器与限定调用范围的连接资源，分词器和检索数值提取器由查询服务使用；
            原文服务按完整材料生成字符窗口及数值位置。
    """
    import asyncio

    from knowledge_base.adapters.filesystem.query_verification import RootRecordedQueryVerificationV1
    from knowledge_base.adapters.query.locked_tokenizer import LockedTokenizerV1

    verification = RootRecordedQueryVerificationV1()
    inputs = await asyncio.to_thread(verification.load_runtime)
    await asyncio.to_thread(
        verification.verify_installation, deadline_boottime_ns=startup_deadline_boottime_ns,
    )
    tokenizer = await asyncio.to_thread(
        LockedTokenizerV1, model_root=Path(inputs.tokenizer.container_root), binding=inputs.tokenizer
    )
    async with open_knowledge_conversation_services_v1(
        verification=verification, endpoints=inputs.endpoints, tokenizer=tokenizer,
        run_canonical_read=run_canonical_read,
    ) as services:
        yield services


@asynccontextmanager
async def open_knowledge_conversation_services_v1(
    *, verification: QueryEntryVerificationPort, endpoints: KnowledgeServiceEndpointsV1, tokenizer: LockedTokenizerV1,
    run_canonical_read: Callable[[Callable[[], bytes]], Awaitable[bytes]],
) -> AsyncIterator[KnowledgeConversationServicesV1]:
    """为已核验的宿主装配检索、原文和授权。查询逐次复验，所有HTTP资源随宿主关闭。

    启动时先校验已安装的只读记录。宿主必须提供同一部署的核验器、端点和锁定分词器。
    """
    from knowledge_base.adapters.embedding_client import create_embedding_client_v1
    from knowledge_base.adapters.embedding_instance import installed_embedding_profile_v1
    from knowledge_base.adapters.filesystem.query_content import PosixQueryContentReaderV1
    from knowledge_base.adapters.postgres.analysis import PostgresKnowledgeAnalysisCatalogV1
    from knowledge_base.adapters.postgres.query import PostgresKnowledgeQueryCatalogV1
    from knowledge_base.adapters.postgres.read_scope import PostgresKnowledgeReadScopeV1
    from knowledge_base.adapters.qdrant.query import FixedQdrantKnowledgeQueryV1
    from knowledge_base.application.analysis.service import KnowledgeAnalysisServiceV1
    from knowledge_base.application.query.facts import SourceNumericExtractorV1
    from knowledge_base.application.query.service import KnowledgeQueryServiceV1

    embedding = create_embedding_client_v1(endpoints=endpoints)
    try:
        index = FixedQdrantKnowledgeQueryV1(endpoints=endpoints, embedding=embedding)
        try:
            # 两部署容器目标相同；这不是从安装 JSON 恢复宿主隔离路径能力。
            content = PosixQueryContentReaderV1(
                deployment_paths=PRODUCTION_DEPLOYMENT_PATHS_V1, run_canonical_read=run_canonical_read,
            )
            numeric = SourceNumericExtractorV1()
            reads = PostgresKnowledgeReadScopeV1(endpoints=endpoints)
            query = KnowledgeQueryServiceV1(
                catalog=PostgresKnowledgeQueryCatalogV1(endpoints=endpoints, read_scope=reads),
                index=index, verification=verification, tokenizer=tokenizer, content=content,
                numeric=numeric,
                query_max_tokens=installed_embedding_profile_v1().query_max_tokens,
                use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
            )
            analysis = KnowledgeAnalysisServiceV1(
                catalog=PostgresKnowledgeAnalysisCatalogV1(endpoints=endpoints, read_scope=reads),
                verification=verification,
                content=content,
                use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
            )
            yield KnowledgeConversationServicesV1(query, analysis, reads, query)
        finally:
            await index.aclose()
    finally:
        await embedding.aclose()


@asynccontextmanager
async def build_evaluation_query_session_v1(
    target_binding: EvaluationTargetBindingV1, evaluation_policy_canonical_bytes: bytes,
    *, execution_identity: EvaluationExecutionIdentityPortV1,
    run_canonical_read: Callable[[Callable[[], bytes]], Awaitable[bytes]],
) -> AsyncIterator[EvaluationQuerySessionV1]:
    """只在离线进程生命周期装配一次；镜像能力缺失时不能用目标摘要代替。

    参数:
        target_binding（EvaluationTargetBindingV1）表示本次完整不可变目标。
        evaluation_policy_canonical_bytes（bytes）表示运行前冻结的完整评测政策原字节。
        execution_identity（EvaluationExecutionIdentityPortV1）表示宿主从实际容器和原进程锚点授予的读取能力。
        run_canonical_read（Callable[[Callable[[], bytes]], Awaitable[bytes]]）表示调用方持有的有界正文 I/O 能力。

    返回:
        AsyncIterator[EvaluationQuerySessionV1]: 退出时关闭两个 HTTP 客户端、禁止继续使用的固定候选会话。
    """
    from knowledge_base.adapters.filesystem.evaluation_verification import RootRecordedEvaluationVerificationV1

    verification = RootRecordedEvaluationVerificationV1(
        target_binding, evaluation_policy_canonical_bytes, execution_identity,
    )
    async with _build_evaluation_session_v1(
        target_binding, verification, run_canonical_read=run_canonical_read,
    ) as session:
        yield session


@asynccontextmanager
async def _build_evaluation_session_v1(
    target_binding: EvaluationTargetBindingV1, verification: RootRecordedEvaluationVerificationV1,
    *, run_canonical_read: Callable[[Callable[[], bytes]], Awaitable[bytes]],
) -> AsyncIterator[EvaluationQuerySessionV1]:
    """三个明确离线入口共享资源生命周期，不允许业务选择未校准验证器。

    参数:
        target_binding（EvaluationTargetBindingV1）表示三个工厂已经选定的本次完整目标。
        verification（RootRecordedEvaluationVerificationV1）表示入口对应的真实安装与政策验证器。
        run_canonical_read（Callable[[Callable[[], bytes]], Awaitable[bytes]]）表示覆盖本会话生命周期的有界正文
            I/O 能力；取消须等待读取工作完成，执行器由调用方关闭。

    返回:
        AsyncIterator[EvaluationQuerySessionV1]: 退出时先封闭会话再关闭两个 HTTP 客户端。
    """
    import asyncio
    import time

    from knowledge_base.adapters.embedding_client import create_embedding_client_v1
    from knowledge_base.adapters.embedding_instance import installed_embedding_profile_v1
    from knowledge_base.adapters.filesystem.query_content import PosixQueryContentReaderV1
    from knowledge_base.adapters.postgres.evaluation_analysis import PostgresEvaluationAnalysisCatalogV1
    from knowledge_base.adapters.postgres.evaluation_query import PostgresEvaluationQueryCatalogV1
    from knowledge_base.adapters.qdrant.query import FixedQdrantKnowledgeQueryV1
    from knowledge_base.adapters.query.locked_tokenizer import LockedTokenizerV1
    from knowledge_base.application.analysis.service import KnowledgeAnalysisServiceV1
    from knowledge_base.application.query.core import QueryExecutionCoreV1
    from knowledge_base.application.query.evaluation import EvaluationQuerySessionV1
    from knowledge_base.application.query.facts import SourceNumericExtractorV1

    await verification.require_execution_identity()
    inputs = await asyncio.to_thread(verification.load_runtime)
    tokenizer = await asyncio.to_thread(
        LockedTokenizerV1, model_root=Path(inputs.tokenizer.container_root), binding=inputs.tokenizer,
    )
    catalog = PostgresEvaluationQueryCatalogV1(target_binding, endpoints=inputs.endpoints)
    await catalog.initialize(deadline_boottime_ns=time.clock_gettime_ns(time.CLOCK_BOOTTIME) + 3_000_000_000)
    embedding = create_embedding_client_v1(endpoints=inputs.endpoints)
    try:
        index = FixedQdrantKnowledgeQueryV1(endpoints=inputs.endpoints, embedding=embedding)
        try:
            content = PosixQueryContentReaderV1(
                deployment_paths=PRODUCTION_DEPLOYMENT_PATHS_V1, run_canonical_read=run_canonical_read,
            )
            numeric = SourceNumericExtractorV1()
            session = EvaluationQuerySessionV1(
                use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
                core=QueryExecutionCoreV1(
                    catalog=catalog, index=index, verification=verification, tokenizer=tokenizer,
                    content=content, numeric=numeric,
                    query_max_tokens=installed_embedding_profile_v1().query_max_tokens,
                    use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
                ),
                analysis=KnowledgeAnalysisServiceV1(
                    catalog=PostgresEvaluationAnalysisCatalogV1(
                        catalog, endpoints=inputs.endpoints, require_verification_valid=verification.require_valid,
                    ),
                    verification=verification, content=content,
                    use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
                ),
                catalog=catalog, require_verification_valid=verification.require_valid,
            )
            try:
                yield session
            finally:
                session.close()
        finally:
            await index.aclose()
    finally:
        await embedding.aclose()


@asynccontextmanager
async def build_calibration_query_session_v1(
    target_binding: EvaluationTargetBindingV1, development_policy_canonical_bytes: bytes,
    *, execution_identity: EvaluationExecutionIdentityPortV1,
    run_canonical_read: Callable[[Callable[[], bytes]], Awaitable[bytes]],
) -> AsyncIterator[EvaluationQuerySessionV1]:
    """首次采集只使用同固定目标、真实镜像和待校准宽域政策，不依赖尚不存在的校准记录。

    参数:
        target_binding（EvaluationTargetBindingV1）表示本次完整固定候选，不允许从活动版本补值。
        development_policy_canonical_bytes（bytes）表示已安装且冻结的完整待校准政策。
        execution_identity（EvaluationExecutionIdentityPortV1）表示宿主授予的实际运行镜像读取能力。
        run_canonical_read（Callable[[Callable[[], bytes]], Awaitable[bytes]]）表示调用方持有的有界正文 I/O 能力。

    返回:
        AsyncIterator[EvaluationQuerySessionV1]: 供开发查询采集使用的候选会话，退出时关闭客户端。
    """
    from knowledge_base.adapters.filesystem.evaluation_verification import RootRecordedCalibrationVerificationV1
    verification = RootRecordedCalibrationVerificationV1(
        target_binding, development_policy_canonical_bytes, execution_identity,
    )
    async with _build_evaluation_session_v1(
        target_binding, verification, run_canonical_read=run_canonical_read,
    ) as session:
        yield session


@asynccontextmanager
async def build_calibration_replay_session_v1(
    target_binding: EvaluationTargetBindingV1, final_policy_canonical_bytes: bytes,
    *, execution_identity: EvaluationExecutionIdentityPortV1,
    run_canonical_read: Callable[[Callable[[], bytes]], Awaitable[bytes]],
) -> AsyncIterator[EvaluationQuerySessionV1]:
    """装配使用最终完整政策的校准重放会话；会话本身不发布校准通过记录。

    参数:
        target_binding（EvaluationTargetBindingV1）表示校准原固定候选完整身份。
        final_policy_canonical_bytes（bytes）表示标签选择阈值后已安装的最终完整政策原字节。
        execution_identity（EvaluationExecutionIdentityPortV1）表示同一受信实际执行能力。
        run_canonical_read（Callable[[Callable[[], bytes]], Awaitable[bytes]]）表示调用方持有的有界正文 I/O 能力。

    返回:
        AsyncIterator[EvaluationQuerySessionV1]: 提供候选查询、原文读取和重新授权，退出时关闭全部客户端。
    """
    from knowledge_base.adapters.filesystem.evaluation_verification import RootRecordedCalibrationReplayVerificationV1
    verification = RootRecordedCalibrationReplayVerificationV1(
        target_binding, final_policy_canonical_bytes, execution_identity,
    )
    async with _build_evaluation_session_v1(
        target_binding, verification, run_canonical_read=run_canonical_read,
    ) as session:
        yield session
