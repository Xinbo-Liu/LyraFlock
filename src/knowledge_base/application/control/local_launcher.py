"""生成本机命令计划，并在 kbctl 容器内复核可信 launcher context。

公开 argv 由 :mod:`knowledge_base.application.control.kbctl_runtime` 的固定类型化解析器负责；
本模块不增加请求文件、路径、镜像、网络、Secret 或容器参数。宿主能力由端口注入，
便于 Linux adapter 独立证明真实账号、绑定验证记录和精确清理。
"""

from __future__ import annotations

import hmac
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Final

from agent_contracts.deployment.runtime_layout import (
    KNOWLEDGE_MAINTENANCE_UID_V1,
    KNOWLEDGE_SERVICE_GID_V1,
)
from agent_contracts.knowledge.primitives import KnowledgeContractError, canonical_json_bytes_v1, new_uuidv7_v1
from agent_contracts.observability.phases import observe_runtime_phase_v1
from knowledge_base.application.control.kbctl_runtime import (
    KbctlExecutionError,
    parse_kbctl_invocation_v1,
)
from knowledge_base.domain.execution.execution_output import (
    AttachedControlOutputV1,
    KbctlExecutionEnvelopeV1,
    LauncherExecutionResultV1,
)
from knowledge_base.domain.execution.local_launcher import (
    LAUNCHER_REQUEST_TARGET_V1,
    LauncherContextV1,
    LauncherTerminationRequestedV1,
    LocalCommandFamilyV1,
    LocalCommandPlanV1,
    LocalLauncherContractError,
    LocalLauncherFailure,
    ManagementFollowUpV1,
)
from knowledge_base.domain.execution.service_endpoints import (
    ImportProcessingSlotV1,
    KnowledgeServiceEndpointProfileV1,
    KnowledgeServiceEndpointsV1,
)
from knowledge_base.domain.execution.storage_capacity import StorageCapacityProfileV1
from knowledge_base.domain.foundation.canonical import is_sha256_v1
from knowledge_base.domain.foundation.version import (
    KnowledgeContractBaselineV1,
    require_release_selected_knowledge_contract_baseline_v1,
)
from knowledge_base.domain.governance.binding_identity import (
    KNOWLEDGE_DOCLING_WORKER_IMAGE_BINDING_ID_V1,
    KNOWLEDGE_LOCAL_COMMAND_LAUNCHER_BINDING_ID_V1,
    KNOWLEDGE_PROJECT_SERVICE_IMAGE_BINDING_ID_V1,
)
from knowledge_base.domain.governance.control import (
    AdministrativeCommandInvocationV1,
    DatabaseMigrationBindingV1,
    DatabaseMigrationInvocationV1,
    ImportPackageProcessingInvocationV1,
    InternalControlCommandV1,
    InternalDueTaskSetV1,
    InternalScheduledInvocationV1,
    KbctlInvocationV1,
    KnowledgeVersionBuildProcessingInvocationV1,
    LauncherInvocationV1,
    OperationStatusInvocationV1,
    administrative_processing_kind_v1,
    parse_canonical_administrative_request_v1,
)
from knowledge_base.domain.governance.management import ManagementQueryV1
from knowledge_base.domain.import_processing.document_processing_runtime import DocumentProcessingArtifactIdentityV1
from knowledge_base.ports.local_launcher import (
    AuthenticatedLocalCallerV1,
    DatabaseMigrationBindingResolverPort,
    DatabaseMigrationReleaseIdentityPort,
    InvocationScopedTaskBrokerFactoryPort,
    InvocationScopedTaskBrokerPort,
    KbctlContainerSpecV1,
    KnowledgeContractBaselineLauncherPort,
    LauncherContextReaderPort,
    LauncherTerminationControlPort,
    LauncherWorkspaceV1,
    LocalCallerSourceV1,
    LocalLauncherHostRuntimePort,
)

_IMAGE_MANIFEST_EVIDENCE: Final[str] = "final_linux_amd64_manifest_digest"
_PARSER_POLICY_EVIDENCE: Final[str] = "parser_policy_digest"
_CONTROL_SECRET_ID: Final[str] = "postgres_control_service_credentials"
_MIGRATOR_SECRET_ID: Final[str] = "postgres_migrator_credentials"
_CONTEXT_TTL_SECONDS: Final[int] = 30
_SUDO_OPERATOR_IDENTITY_CODE: Final[str] = "verified_sudo_parent_and_sudo_environment_posix_uid"
_MAINTENANCE_IDENTITY_CODE: Final[str] = (
    f"verified_host_caller_facts_then_uid_{KNOWLEDGE_MAINTENANCE_UID_V1}_gid_{KNOWLEDGE_SERVICE_GID_V1}"
)
_DIRECT_ROOT_IDENTITY_CODE: Final[str] = "verified_direct_root_exact_environment"
_PRODUCTION_SERVICE_ENDPOINTS: Final[KnowledgeServiceEndpointsV1] = KnowledgeServiceEndpointsV1(
    KnowledgeServiceEndpointProfileV1.PRODUCTION
)


@contextmanager
def hold_launcher_resource_v1[Resource](
    resource: AbstractContextManager[Resource], termination: LauncherTerminationControlPort,
) -> Iterator[Resource]:
    """持有固定 binding/slot 上下文；等待可取消，退出与停止请求交接受保护。

    两类原上下文在进入失败时已关闭内部资源，均不抑制异常；即使停止发生在返回交接处，
    仍对原上下文执行退出。完整关闭前不恢复信号处理器，也不把整个锁等待置于保护区。
    """
    primary_error: BaseException | None = None
    closed = False

    def close() -> None:
        nonlocal closed
        with termination.protect():
            resource.__exit__(
                type(primary_error) if primary_error is not None else None, primary_error,
                primary_error.__traceback__ if primary_error is not None else None,
            )
            closed = True

    try:
        try:
            owned = resource.__enter__()
            termination.checkpoint()
            yield owned
        except BaseException as error:
            primary_error = error
        finally:
            close()
    except LauncherTerminationRequestedV1 as error:
        primary_error = primary_error or error
        if not closed:
            close()
    if primary_error is not None:
        raise primary_error
    termination.checkpoint()


def _write_public_stdout_v1(raw: bytes) -> None:
    """完整核验私有执行结果 JSON 后逐字写回公开结果，先 flush 再进入 broker 与宿主资源收尾。"""
    sys.stdout.buffer.write(raw)
    sys.stdout.buffer.flush()


class LinuxLocalLauncherV1:
    """在宿主完成身份、绑定、单文件暂存、固定 Docker 运行与精确清理。"""

    def __init__(
        self,
        *,
        baseline: KnowledgeContractBaselineLauncherPort,
        runtime: LocalLauncherHostRuntimePort,
        database_migration_binding: DatabaseMigrationBindingResolverPort | None = None,
        broker_factory: InvocationScopedTaskBrokerFactoryPort | None = None,
        clock: Callable[[], datetime] | None = None,
        invocation_ref_factory: Callable[[], str] | None = None,
        service_endpoints: KnowledgeServiceEndpointsV1 = _PRODUCTION_SERVICE_ENDPOINTS,
        storage_capacity_profile: StorageCapacityProfileV1 = StorageCapacityProfileV1.PRODUCTION,
        write_public_stdout: Callable[[bytes], None] | None = None,
        termination_control: LauncherTerminationControlPort | None = None,
        import_slot: ImportProcessingSlotV1 | None = None,
        launcher_binding_id: str = KNOWLEDGE_LOCAL_COMMAND_LAUNCHER_BINDING_ID_V1,
    ) -> None:
        """注入版本、Linux 能力和可选 root broker factory，不接收现场资源参数。

        参数:
            baseline（KnowledgeContractBaselineLauncherPort）表示解析并发布当前知识合同基线的宿主端口。
            runtime（LocalLauncherHostRuntimePort）表示执行身份核验、工作区暂存和容器生命周期的 Linux 端口。
            database_migration_binding（DatabaseMigrationBindingResolverPort | None）表示仅数据库迁移路由可用的
                发布身份解析端口。
            broker_factory（InvocationScopedTaskBrokerFactoryPort | None）表示仅资料处理路由可用的一次性 broker 工厂。
            clock（Callable[[], datetime] | None）表示可选的 UTC 上下文签发时钟；为空时使用系统时钟。
            invocation_ref_factory（Callable[[], str] | None）表示可选的 UUIDv7 调用标识来源；为空时使用安全随机来源。
            service_endpoints（KnowledgeServiceEndpointsV1）表示闭集部署 profile 解析出的唯一服务端点集合。
            storage_capacity_profile（StorageCapacityProfileV1）表示安装器选定并传给父任务的容量策略。
            termination_control（LauncherTerminationControlPort | None）表示本次宿主停止请求及资源交接保护。
        """

        self._baseline = baseline
        self._runtime = runtime
        self._database_migration_binding = database_migration_binding
        self._broker_factory = broker_factory
        self._clock = clock or _utc_now
        self._invocation_ref_factory = invocation_ref_factory or _new_uuidv7
        if not isinstance(service_endpoints, KnowledgeServiceEndpointsV1):
            raise ValueError("service_endpoints 必须是闭集部署端点")
        self._service_endpoints = service_endpoints
        self._import_slot = import_slot
        self._launcher_binding_id = launcher_binding_id
        if not isinstance(storage_capacity_profile, StorageCapacityProfileV1):
            raise ValueError("storage_capacity_profile_invalid")
        self._storage_capacity_profile = storage_capacity_profile
        self._write_public_stdout = write_public_stdout or _write_public_stdout_v1
        self._termination_control = termination_control

    def _protect_termination(self) -> AbstractContextManager[None]:
        """离线应用测试沿用空保护，宿主使用本次入口显式注入的停止能力。"""
        return nullcontext() if self._termination_control is None else self._termination_control.protect()

    def _termination_checkpoint(self) -> None:
        """资源身份已记录或已结清时交付原停止请求。"""
        if self._termination_control is not None:
            self._termination_control.checkpoint()

    def execute(self, arguments: Sequence[str]) -> int:
        """解析一条已冻结命令，并委托已解析计划的唯一执行路径。

        参数:
            arguments（Sequence[str]）表示去除可执行文件名后的完整 kbctl 参数序列。

        返回:
            int: 一次性容器正常退出并完成精确清理时返回零。
        """

        try:
            plan = build_local_command_plan_v1(arguments)
        except LocalLauncherFailure:
            raise
        except (KnowledgeContractError, LocalLauncherContractError):
            raise LocalLauncherFailure("launcher_contract_invalid") from None
        except Exception:
            raise LocalLauncherFailure("launcher_runtime_failed") from None
        return self.execute_plan(plan).exit_code

    def execute_plan(self, plan: LocalCommandPlanV1) -> LauncherExecutionResultV1:
        """执行已经由固定 argv 解析器形成的不可变宿主计划。

        参数:
            plan（LocalCommandPlanV1）表示包含规范调用摘要且不携带自由路径的宿主执行计划。

        返回:
            LauncherExecutionResultV1: 已核验的退出码与私有执行结果对象；公开输出在资源收尾前写回。
        """

        try:
            if not isinstance(plan, LocalCommandPlanV1):
                raise LocalLauncherContractError("本机命令计划类型无效")
            caller_uid = authorize_local_command_v1(plan, self._runtime.identify_caller())
            if plan.command_family is LocalCommandFamilyV1.IMPORT_PACKAGE_PROCESSING:
                self._runtime.require_import_capacity()
            binding_observed_at = _require_clock_value(self._clock())
            with observe_runtime_phase_v1("binding_verification", operation_ref=plan.processing_operation_ref):
                baseline = self._baseline.resolve_and_publish()
                _require_release_selected_host_baseline_v1(baseline)
                launcher_binding_record = self._runtime.verify_binding(
                    self._launcher_binding_id,
                    baseline=baseline,
                    observed_at=binding_observed_at,
                )
                image_build_verification_record = self._runtime.verify_binding(
                    KNOWLEDGE_PROJECT_SERVICE_IMAGE_BINDING_ID_V1,
                    baseline=baseline,
                    observed_at=binding_observed_at,
                )
            image_manifest_digest = image_build_verification_record.require_sha256_evidence(_IMAGE_MANIFEST_EVIDENCE)
            document_processing_artifacts: DocumentProcessingArtifactIdentityV1 | None = None
            if plan.command_family is LocalCommandFamilyV1.IMPORT_PACKAGE_PROCESSING:
                parser_image_record = self._runtime.verify_binding(
                    KNOWLEDGE_DOCLING_WORKER_IMAGE_BINDING_ID_V1,
                    baseline=baseline,
                    observed_at=binding_observed_at,
                )
                document_processing_artifacts = DocumentProcessingArtifactIdentityV1(
                    project_binding_record_digest=image_build_verification_record.record_digest,
                    project_image_manifest_digest=image_manifest_digest,
                    parser_binding_record_digest=parser_image_record.record_digest,
                    parser_image_manifest_digest=parser_image_record.require_sha256_evidence(_IMAGE_MANIFEST_EVIDENCE),
                    parser_policy_digest=parser_image_record.require_sha256_evidence(_PARSER_POLICY_EVIDENCE),
                )
            database_migration_binding = None
            if plan.command_family is LocalCommandFamilyV1.DATABASE_MIGRATION:
                binding_resolver = self._database_migration_binding
                if binding_resolver is None:
                    raise LocalLauncherFailure("launcher_binding_unavailable")
                database_migration_binding = binding_resolver.resolve(
                    baseline=baseline,
                    launcher_binding_record=launcher_binding_record,
                    project_image_verification_record=image_build_verification_record,
                    project_image_manifest_digest=image_manifest_digest,
                )
                _require_host_migration_binding_v1(
                    database_migration_binding,
                    baseline=baseline,
                    launcher_binding_record_digest=launcher_binding_record.record_digest,
                    project_image_verification_record_digest=image_build_verification_record.record_digest,
                    project_image_manifest_digest=image_manifest_digest,
                )
            context_created_at = _require_clock_value(self._clock())
            if context_created_at < binding_observed_at:
                raise LocalLauncherFailure("launcher_clock_invalid")
            invocation_ref = self._invocation_ref_factory()
            context = LauncherContextV1(
                invocation_ref=invocation_ref,
                storage_capacity_profile=self._storage_capacity_profile,
                caller_uid=caller_uid,
                command_family=plan.command_family,
                invocation_digest=plan.invocation_digest,
                request_digest=plan.request_digest,
                candidate_lock_digest=baseline.candidate_lock_digest,
                version_manifest_digest=baseline.version_manifest_digest,
                launcher_binding_record_digest=launcher_binding_record.record_digest,
                image_build_verification_record_digest=image_build_verification_record.record_digest,
                image_manifest_digest=image_manifest_digest,
                database_migration_binding_digest=(
                    None if database_migration_binding is None else database_migration_binding.binding_digest
                ),
                created_at=context_created_at,
                expires_at=context_created_at + timedelta(seconds=_CONTEXT_TTL_SECONDS),
            )
            return self._run_once(
                plan,
                context,
                image_manifest_digest,
                baseline,
                document_processing_artifacts,
            )
        except LocalLauncherFailure:
            raise
        except (KnowledgeContractError, LocalLauncherContractError):
            raise LocalLauncherFailure("launcher_contract_invalid") from None
        except Exception:
            raise LocalLauncherFailure("launcher_runtime_failed") from None

    def _run_once(
        self,
        plan: LocalCommandPlanV1,
        context: LauncherContextV1,
        image_manifest_digest: str,
        baseline: KnowledgeContractBaselineV1,
        document_processing_artifacts: DocumentProcessingArtifactIdentityV1 | None,
    ) -> LauncherExecutionResultV1:
        """保护资源身份交接及完整收尾，只清理本次已记录的资源。"""

        workspace: LauncherWorkspaceV1 | None = None
        container_id: str | None = None
        broker: InvocationScopedTaskBrokerPort | None = None
        broker_entered = False
        primary_error: BaseException | None = None
        result: LauncherExecutionResultV1 | None = None
        cleanup_error: BaseException | None = None
        cleanup_completed = False

        def finish() -> None:
            """完整结清原身份；结果在保护区内交接，首次收尾信号不会丢失真实失败。"""
            nonlocal primary_error, cleanup_error, cleanup_completed
            with self._protect_termination():
                if broker is not None and broker_entered:
                    try:
                        broker.__exit__(
                            type(primary_error) if primary_error is not None else None,
                            primary_error,
                            primary_error.__traceback__ if primary_error is not None else None,
                        )
                    except BaseException as error:
                        cleanup_error = error
                runtime_cleanup_error = self._cleanup(container_id=container_id, workspace=workspace)
                cleanup_error = cleanup_error or runtime_cleanup_error
                cleanup_completed = True

        try:
            try:
                is_import_processing = plan.command_family is LocalCommandFamilyV1.IMPORT_PACKAGE_PROCESSING
                if is_import_processing != (document_processing_artifacts is not None):
                    raise LocalLauncherFailure("document_processing_identity_invalid")
                image_reference = self._runtime.resolve_image_reference(image_manifest_digest)
                if plan.internal_command is not None or plan.command_family in {
                    LocalCommandFamilyV1.IMPORT_PACKAGE_PROCESSING,
                    LocalCommandFamilyV1.KNOWLEDGE_VERSION_BUILD_PROCESSING,
                }:
                    broker_factory = self._broker_factory
                    if broker_factory is None:
                        raise LocalLauncherFailure("launcher_broker_unavailable")
                    with self._protect_termination():
                        broker = broker_factory.create(
                            launcher_invocation_ref=context.invocation_ref,
                            command_family=plan.command_family,
                            baseline=baseline,
                            project_image_reference=image_reference,
                            project_image_manifest_digest=image_manifest_digest,
                            document_processing_artifacts=document_processing_artifacts,
                            maintenance_task_set=plan.internal_task_set,
                            processing_operation_ref=(
                                plan.processing_operation_ref
                                if plan.command_family is LocalCommandFamilyV1.KNOWLEDGE_VERSION_BUILD_PROCESSING
                                else None
                            ),
                        )
                    self._termination_checkpoint()
                    with self._protect_termination():
                        broker.__enter__()
                        broker_entered = True
                    self._termination_checkpoint()
                secret_id = (
                    _MIGRATOR_SECRET_ID
                    if plan.command_family is LocalCommandFamilyV1.DATABASE_MIGRATION
                    else _CONTROL_SECRET_ID
                )
                with self._protect_termination(), observe_runtime_phase_v1(
                    "resource_preparation", operation_ref=plan.processing_operation_ref,
                ):
                    workspace = self._runtime.stage_workspace(
                        plan=plan,
                        context=context,
                        secret_id=secret_id,
                    )
                self._termination_checkpoint()
                network = self._service_endpoints.control_container_network_address
                if plan.uses_import_control_slot:
                    if self._import_slot is None:
                        raise LocalLauncherFailure("launcher_import_slot_missing")
                    network, _ = self._service_endpoints.import_network_addresses(self._import_slot)
                elif self._import_slot is None and plan.internal_task_set is InternalDueTaskSetV1.QDRANT_CONTROL:
                    network = self._service_endpoints.postgres_deletion_network_address
                elif self._import_slot is not None:
                    raise LocalLauncherFailure("launcher_container_profile_mismatch")
                spec = KbctlContainerSpecV1(
                    invocation_ref=context.invocation_ref,
                    image_reference=image_reference,
                    image_manifest_digest=image_manifest_digest,
                    plan=plan,
                    workspace=workspace,
                    container_name="lyraflock-kb-kbctl-" + context.invocation_ref.replace("-", ""),
                    network_name=network[0],
                    network_address=network[1],
                    broker_socket=None if broker is None else broker.socket_path,
                    canonical_evidence_read_only=(
                        plan.command_family is LocalCommandFamilyV1.KNOWLEDGE_VERSION_BUILD_PROCESSING
                    ),
                )
                _require_live_launcher_context_v1(context, self._clock())
                with self._protect_termination(), observe_runtime_phase_v1(
                    "resource_preparation", operation_ref=plan.processing_operation_ref,
                ):
                    container_id = self._runtime.create_container(spec)
                self._termination_checkpoint()
                if broker is not None:
                    broker.bind_kbctl_container(container_id)
                _require_live_launcher_context_v1(context, self._clock())
                attached = self._runtime.start_container(
                    container_id,
                    spec=spec,
                )
                if not isinstance(attached, AttachedControlOutputV1):
                    raise LocalLauncherFailure("launcher_execution_output_invalid")
                envelope = None
                if attached.exit_code == 0:
                    envelope = KbctlExecutionEnvelopeV1.decode(
                        attached.stdout, invocation_ref=context.invocation_ref,
                        invocation_digest=plan.invocation_digest,
                    )
                    self._write_public_stdout(envelope.public_stdout.encode("utf-8"))
                result = LauncherExecutionResultV1(attached.exit_code, envelope)
            except BaseException as error:
                primary_error = error
            finish()
        except LauncherTerminationRequestedV1 as error:
            # 首个信号可以落在进入收尾保护之前；已交付的请求不再抛出，不重复已完成清理。
            primary_error = primary_error or error
            if not cleanup_completed:
                finish()
        if cleanup_error is not None:
            raise LocalLauncherFailure("launcher_cleanup_failed") from cleanup_error
        if primary_error is not None:
            if isinstance(primary_error, LocalLauncherFailure | LauncherTerminationRequestedV1):
                raise primary_error
            raise LocalLauncherFailure("launcher_runtime_failed") from primary_error
        if result is None:
            raise LocalLauncherFailure("launcher_runtime_failed")
        self._termination_checkpoint()
        completed_build = None if broker is None else broker.completed_build_operation_ref
        if completed_build is not None and result.exit_code == 0:
            if (plan.command_family is not LocalCommandFamilyV1.KNOWLEDGE_VERSION_BUILD_PROCESSING
                    or completed_build != plan.processing_operation_ref):
                raise LocalLauncherFailure("launcher_execution_output_invalid")
            result = LauncherExecutionResultV1(result.exit_code, result.envelope, completed_build)
        return result

    def _cleanup(
        self,
        *,
        container_id: str | None,
        workspace: LauncherWorkspaceV1 | None,
    ) -> BaseException | None:
        """尝试两类精确清理并保留首个失败，不扩大资源选择范围。"""

        cleanup_error: BaseException | None = None
        if container_id is not None:
            try:
                self._runtime.remove_container(container_id)
            except BaseException as error:
                cleanup_error = error
        if workspace is not None:
            try:
                self._runtime.cleanup_workspace(workspace)
            except BaseException as error:
                if cleanup_error is None:
                    cleanup_error = error
        return cleanup_error


class ContainerLauncherRuntimeProviderV1:
    """容器内只信任固定单文件挂载，并把结果适配为 kbctl launcher provider。"""

    def __init__(
        self,
        *,
        reader: LauncherContextReaderPort,
        database_migration_release_identity: DatabaseMigrationReleaseIdentityPort,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """注入只允许读取三个固定路径的 reader。

        参数:
            reader（LauncherContextReaderPort）表示读取固定上下文、请求和基线挂载的端口。
            database_migration_release_identity（DatabaseMigrationReleaseIdentityPort）表示从已核验发布制品形成迁移绑定的端口。
            clock（Callable[[], datetime] | None）表示可选的 UTC 时效核验时钟；为空时使用系统时钟。
        """

        self._reader = reader
        self._database_migration_release_identity = database_migration_release_identity
        self._clock = clock or _utc_now

    async def resolve(self, invocation: KbctlInvocationV1) -> LauncherInvocationV1:
        """复核上下文时效、版本、命令族、语义摘要和行政请求精确字节。

        参数:
            invocation（KbctlInvocationV1）表示容器内 kbctl 已解析的类型化调用。

        返回:
            LauncherInvocationV1: 与宿主密封上下文、调用者和当前发布完全一致的可信调用。
        """

        try:
            context = _parse_context(self._reader.read_context())
            plan = build_local_command_plan_from_invocation_v1(invocation)
            now = _require_clock_value(self._clock())
            if now < context.created_at or now > context.expires_at:
                raise KbctlExecutionError("launcher_binding_unavailable")
            baseline = require_release_selected_knowledge_contract_baseline_v1(self._reader.read_baseline())
            if not (
                hmac.compare_digest(context.candidate_lock_digest, baseline.candidate_lock_digest)
                and hmac.compare_digest(
                    context.version_manifest_digest,
                    baseline.version_manifest_digest,
                )
            ):
                raise KbctlExecutionError("launcher_binding_unavailable")
            if context.command_family is not plan.command_family or not hmac.compare_digest(
                context.invocation_digest,
                plan.invocation_digest,
            ):
                raise KbctlExecutionError("launcher_binding_unavailable")
            _validate_context_caller_family(context)
            database_migration_binding = None
            if plan.command_family is LocalCommandFamilyV1.DATABASE_MIGRATION:
                supplied_binding_digest = context.database_migration_binding_digest
                if supplied_binding_digest is None:
                    raise KbctlExecutionError("launcher_binding_unavailable")
                database_migration_binding = self._database_migration_release_identity.build(
                    baseline=baseline,
                    launcher_binding_record_digest=context.launcher_binding_record_digest,
                    project_image_verification_record_digest=(context.image_build_verification_record_digest),
                    project_image_manifest_digest=context.image_manifest_digest,
                )
                if not hmac.compare_digest(
                    database_migration_binding.binding_digest,
                    supplied_binding_digest,
                ):
                    raise KbctlExecutionError("launcher_binding_unavailable")
            request = None
            request_path = None
            if plan.command_family is LocalCommandFamilyV1.ADMINISTRATIVE_STATE_CHANGE:
                request_bytes = self._reader.read_request()
                request = parse_canonical_administrative_request_v1(request_bytes)
                if plan.administrative_request_bytes is None or not (
                    hmac.compare_digest(request_bytes, plan.administrative_request_bytes)
                    and context.request_digest is not None
                    and hmac.compare_digest(context.request_digest, plan.request_digest or "")
                ):
                    raise KbctlExecutionError("request_digest_conflict")
                request_path = LAUNCHER_REQUEST_TARGET_V1
            elif context.request_digest is not None:
                raise KbctlExecutionError("launcher_binding_unavailable")
            return LauncherInvocationV1(
                binding_id=context.binding_id,
                caller_uid=context.caller_uid,
                canonical_request_path=request_path,
                administrative_request=request,
                version_baseline=baseline,
                database_migration_binding=database_migration_binding,
                invocation_ref=context.invocation_ref,
                invocation_digest=context.invocation_digest,
                remaining_runtime_seconds=max(0.0, (
                    context.created_at + timedelta(seconds=plan.maximum_runtime_seconds) - self._clock()
                ).total_seconds()),
            )
        except KbctlExecutionError:
            raise
        except (OSError, RuntimeError, TypeError, ValueError):
            raise KbctlExecutionError("launcher_binding_unavailable") from None


def build_local_command_plan_v1(arguments: Sequence[str]) -> LocalCommandPlanV1:
    """只用公开固定解析器形成宿主计划，不读取路径、payload JSON 或容器参数。

    参数:
        arguments（Sequence[str]）表示宿主接收且尚未解析的完整 kbctl 参数序列。

    返回:
        LocalCommandPlanV1: 参数与类型化语义摘要互相绑定的不可变宿主计划。
    """

    normalized_arguments = tuple(arguments)
    invocation = parse_kbctl_invocation_v1(normalized_arguments)
    return build_local_command_plan_from_invocation_v1(
        invocation,
        arguments=normalized_arguments,
    )


def build_local_command_plan_from_invocation_v1(
    invocation: KbctlInvocationV1,
    *,
    arguments: tuple[str, ...] | None = None,
) -> LocalCommandPlanV1:
    """从已解析调用中提取指定字段，形成宿主与容器可独立重算的规范语义身份。

    参数:
        invocation（KbctlInvocationV1）表示已经通过固定命令集解析的类型化调用。
        arguments（tuple[str, ...] | None）表示可选的原始参数元组；为空时从调用对象唯一重建。

    返回:
        LocalCommandPlanV1: 命令族、规范语义字节及可选行政请求组成的密封计划。
    """

    reconstructed_arguments: tuple[str, ...]
    if isinstance(invocation, AdministrativeCommandInvocationV1):
        request = invocation.request.canonical_bytes
        family = LocalCommandFamilyV1.ADMINISTRATIVE_STATE_CHANGE
        invocation_identity: dict[str, object] = {
            "route": "administrative-state-change",
            "request_digest": "sha256:" + sha256(request).hexdigest(),
        }
        reconstructed_arguments = (invocation.request.command_type.value,)
    elif isinstance(invocation, ManagementQueryV1):
        request = None
        family = LocalCommandFamilyV1.ADMINISTRATIVE_OBSERVATION
        invocation_identity = {"route": "catalog", **invocation.to_json_object()}
        catalog_arguments = ["catalog", invocation.view.value, "--organization-context-ref",
                             invocation.organization_context_ref, "--limit", str(invocation.limit)]
        for field, flag in (
            ("space_ref", "--space-ref"), ("subject_ref", "--subject-ref"), ("after_ref", "--after-ref"),
            ("content_digest", "--content-digest"),
        ):
            value = getattr(invocation, field)
            if value is not None:
                catalog_arguments.extend((flag, value))
        reconstructed_arguments = tuple(catalog_arguments)
    elif isinstance(invocation, OperationStatusInvocationV1):
        request = None
        family = LocalCommandFamilyV1.ADMINISTRATIVE_OBSERVATION
        invocation_identity = {"route": "operation-status", "operation_ref": invocation.operation_ref}
        reconstructed_arguments = ("operation", "status", "--operation-ref", invocation.operation_ref)
    elif isinstance(invocation, DatabaseMigrationInvocationV1):
        request = None
        family = LocalCommandFamilyV1.DATABASE_MIGRATION
        invocation_identity = {"route": "internal-database-migrate"}
        reconstructed_arguments = ("internal", InternalControlCommandV1.DATABASE_MIGRATE.value)
    elif isinstance(invocation, ImportPackageProcessingInvocationV1):
        request = None
        family = LocalCommandFamilyV1.IMPORT_PACKAGE_PROCESSING
        invocation_identity = {
            "route": "import-package-processing",
            "operation_ref": invocation.operation.operation_ref,
        }
        reconstructed_arguments = (
            "internal",
            InternalControlCommandV1.PROCESS_IMPORT_PACKAGE.value,
            "--operation-ref",
            invocation.operation.operation_ref,
        )
    elif isinstance(invocation, KnowledgeVersionBuildProcessingInvocationV1):
        request = None
        family = LocalCommandFamilyV1.KNOWLEDGE_VERSION_BUILD_PROCESSING
        invocation_identity = {
            "route": "knowledge-version-build-processing",
            "operation_ref": invocation.operation.operation_ref,
        }
        reconstructed_arguments = (
            "internal",
            InternalControlCommandV1.PROCESS_KNOWLEDGE_VERSION_BUILD.value,
            "--operation-ref",
            invocation.operation.operation_ref,
        )
    elif isinstance(invocation, InternalScheduledInvocationV1):
        request = None
        family = (
            LocalCommandFamilyV1.INTERNAL_MAINTENANCE
            if invocation.command is InternalControlCommandV1.RUN_DUE
            else LocalCommandFamilyV1.INTERNAL_BACKUP_CONTROL
        )
        invocation_identity = {
            "route": "internal-scheduled",
            "command": invocation.command.value,
            "reconcile_result_unknown": invocation.command is InternalControlCommandV1.RUN_DUE,
            "task_set": None if invocation.task_set is None else invocation.task_set.value,
        }
        reconstructed_arguments = _reconstruct_internal_arguments(invocation)
    else:
        raise LocalLauncherContractError("调用类型不在固定集合")
    processing_kind = (
        administrative_processing_kind_v1(invocation.request.command_type)
        if isinstance(invocation, AdministrativeCommandInvocationV1)
        else None
    )
    return LocalCommandPlanV1(
        arguments=arguments or reconstructed_arguments,
        command_family=family,
        invocation_canonical_bytes=canonical_json_bytes_v1(invocation_identity),
        administrative_request_bytes=request,
        management_follow_up=(
            ManagementFollowUpV1(invocation.request.operation_ref, processing_kind)
            if isinstance(invocation, AdministrativeCommandInvocationV1) and processing_kind is not None
            else None
        ),
    )


def authorize_local_command_v1(
    plan: LocalCommandPlanV1,
    caller: AuthenticatedLocalCallerV1,
) -> int:
    """按命令族接受一条已认证来源，不把物理 UID10034 当作宿主权限。

    参数:
        plan（LocalCommandPlanV1）表示已解析且命令族固定的本机执行计划。
        caller（AuthenticatedLocalCallerV1）表示由内核事实和启动链证明的宿主调用者。

    返回:
        int: 传给容器内应用的可信逻辑调用者 UID。
    """

    if caller.source_code is LocalCallerSourceV1.OCI_OPERATIONS:
        # OCI 接收端已经核实本实例的操作容器。维护队列沿用领域定义的逻辑身份。
        if (caller.caller_uid != 0 or caller.caller_gid != 0
                or caller.identity_code != LocalCallerSourceV1.OCI_OPERATIONS.value
                or not is_sha256_v1(caller.facts_digest)):
            raise LocalLauncherFailure("caller_not_permitted")
        if plan.command_family in {
            LocalCommandFamilyV1.IMPORT_PACKAGE_PROCESSING,
            LocalCommandFamilyV1.KNOWLEDGE_VERSION_BUILD_PROCESSING,
        }:
            return 0
        if plan.command_family is LocalCommandFamilyV1.INTERNAL_MAINTENANCE:
            if plan.internal_task_set is InternalDueTaskSetV1.QDRANT_CONTROL:
                return KNOWLEDGE_MAINTENANCE_UID_V1
            if plan.internal_task_set is InternalDueTaskSetV1.DELETION:
                return 0
        raise LocalLauncherFailure("caller_not_permitted")
    if plan.command_family in {
        LocalCommandFamilyV1.ADMINISTRATIVE_STATE_CHANGE,
        LocalCommandFamilyV1.ADMINISTRATIVE_OBSERVATION,
    }:
        return _authorize_operator(caller)
    if plan.command_family is LocalCommandFamilyV1.INTERNAL_MAINTENANCE:
        if plan.internal_task_set is not InternalDueTaskSetV1.QDRANT_CONTROL:
            if _is_direct_root(caller):
                return 0
            raise LocalLauncherFailure("caller_not_permitted")
        if not (
            caller.source_code is LocalCallerSourceV1.SYSTEMD_MAINTENANCE
            and caller.caller_uid == KNOWLEDGE_MAINTENANCE_UID_V1
            and caller.caller_gid == KNOWLEDGE_SERVICE_GID_V1
            and caller.identity_code == _MAINTENANCE_IDENTITY_CODE
            and is_sha256_v1(caller.facts_digest)
        ):
            raise LocalLauncherFailure("caller_not_permitted")
        return KNOWLEDGE_MAINTENANCE_UID_V1
    if not _is_direct_root(caller):
        raise LocalLauncherFailure("caller_not_permitted")
    return 0


def _authorize_operator(caller: AuthenticatedLocalCallerV1) -> int:
    """只接受 bootstrap 已认证并一次消费的非 root sudo 操作者身份。"""

    if not (
        caller.source_code is LocalCallerSourceV1.SUDO_OPERATOR
        and type(caller.caller_uid) is int
        and 0 < caller.caller_uid <= 4_294_967_294
        and type(caller.caller_gid) is int
        and 0 < caller.caller_gid <= 4_294_967_294
        and caller.identity_code == _SUDO_OPERATOR_IDENTITY_CODE
        and is_sha256_v1(caller.facts_digest)
    ):
        raise LocalLauncherFailure("caller_not_permitted")
    return caller.caller_uid


def _is_direct_root(caller: AuthenticatedLocalCallerV1) -> bool:
    """限定已完成精确环境 handoff 的 root one-shot，拒绝 sudo 切换内部命令。"""

    return (
        caller.source_code is LocalCallerSourceV1.DIRECT_ROOT
        and caller.caller_uid == 0
        and caller.caller_gid == 0
        and caller.identity_code == _DIRECT_ROOT_IDENTITY_CODE
        and is_sha256_v1(caller.facts_digest)
    )


def _reconstruct_internal_arguments(invocation: InternalScheduledInvocationV1) -> tuple[str, ...]:
    """仅为容器复核重建冻结内部 argv；宿主始终保留原类型化 argv。"""

    if invocation.command is InternalControlCommandV1.RUN_DUE:
        if invocation.task_set is None:
            raise LocalLauncherContractError("内部任务集合缺失")
        return invocation.task_set.arguments
    if invocation.command in {
        InternalControlCommandV1.ACCESS_CHANGE_PUBLISH_DUE,
    }:
        return ("internal", invocation.command.value)
    raise LocalLauncherContractError("内部命令尚无完整生产执行链")


def _parse_context(payload: bytes) -> LauncherContextV1:
    """延迟导入纯领域解析器，保持执行路径显式。"""

    from knowledge_base.domain.execution.local_launcher import parse_launcher_context_v1

    return parse_launcher_context_v1(payload)


def _validate_context_caller_family(context: LauncherContextV1) -> None:
    """容器内复核 UID 与命令族的不可交叉关系。"""

    if context.command_family is LocalCommandFamilyV1.INTERNAL_MAINTENANCE:
        valid = context.caller_uid in {0, KNOWLEDGE_MAINTENANCE_UID_V1}
    elif context.command_family in {
        LocalCommandFamilyV1.INTERNAL_BACKUP_CONTROL,
        LocalCommandFamilyV1.DATABASE_MIGRATION,
        LocalCommandFamilyV1.IMPORT_PACKAGE_PROCESSING,
        LocalCommandFamilyV1.KNOWLEDGE_VERSION_BUILD_PROCESSING,
    }:
        valid = context.caller_uid == 0
    else:
        valid = context.caller_uid not in {0, KNOWLEDGE_MAINTENANCE_UID_V1}
    if not valid:
        raise KbctlExecutionError("caller_not_permitted")


def _require_host_migration_binding_v1(
    binding: DatabaseMigrationBindingV1,
    *,
    baseline: KnowledgeContractBaselineV1,
    launcher_binding_record_digest: str,
    project_image_verification_record_digest: str,
    project_image_manifest_digest: str,
) -> None:
    """在 context/workspace 前拒绝 resolver 返回的任何基线或两项 proof 换绑。"""

    if not isinstance(binding, DatabaseMigrationBindingV1) or not (
        binding.version_baseline == baseline
        and hmac.compare_digest(
            binding.launcher_binding_record_digest,
            launcher_binding_record_digest,
        )
        and hmac.compare_digest(
            binding.project_image_verification_record_digest,
            project_image_verification_record_digest,
        )
        and hmac.compare_digest(
            binding.project_image_manifest_digest,
            project_image_manifest_digest,
        )
    ):
        raise LocalLauncherFailure("launcher_binding_unavailable")


def _require_release_selected_host_baseline_v1(baseline: KnowledgeContractBaselineV1) -> None:
    """在宿主副作用前核对知识合同基线与唯一发布选择。"""

    try:
        require_release_selected_knowledge_contract_baseline_v1(baseline)
    except ValueError:
        raise LocalLauncherFailure("launcher_binding_unavailable") from None


def _require_clock_value(value: datetime) -> datetime:
    """拒绝 naive 或非 UTC 时钟，避免 TTL 被本地时区解释。"""

    if not isinstance(value, datetime) or value.tzinfo is not UTC:
        raise LocalLauncherFailure("launcher_clock_invalid")
    return value


def _require_live_launcher_context_v1(context: LauncherContextV1, value: datetime) -> None:
    """在 Docker create/start 紧邻边界拒绝未生效、到期或异常时钟。"""

    observed_at = _require_clock_value(value)
    if observed_at < context.created_at or observed_at >= context.expires_at:
        raise LocalLauncherFailure("launcher_binding_unavailable")


def _utc_now() -> datetime:
    """返回当前 UTC 时间。"""

    return datetime.now(UTC)


def _new_uuidv7() -> str:
    """以当前毫秒和系统随机数生成规范 RFC 9562 UUIDv7。"""

    try:
        return new_uuidv7_v1()
    except ValueError:
        raise LocalLauncherFailure("launcher_clock_invalid") from None


__all__ = [
    "ContainerLauncherRuntimeProviderV1",
    "LinuxLocalLauncherV1",
    "authorize_local_command_v1",
    "build_local_command_plan_from_invocation_v1",
    "build_local_command_plan_v1",
]
