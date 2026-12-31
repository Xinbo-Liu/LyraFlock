"""组合工作台的窄应用用例和诊断适配器；运行资源生命周期仍由统一宿主持有。"""

from dataclasses import dataclass
from typing import Literal

from agent_contracts.observability.runtime_logs import RuntimeLogQueryV1
from app.application.conversation.message_actor import http_message_actor
from app.application.conversation.message_execution import MessageExecutionCoordinator
from app.composition.plan import ApplicationRuntimePlan
from app.composition.runtime import RuntimeApplicationContainer
from business_workbench.accounts import AccountStore
from business_workbench.control.evaluation import EvaluationManagement
from business_workbench.control.evaluation_definitions import EvaluationDefinitionManagement
from business_workbench.control.evaluation_preparation import EvaluationPreparationUseCases
from business_workbench.control.knowledge import KnowledgeManagementCoordinator
from business_workbench.operation_contracts import OperationRuntimePort
from business_workbench.ports import DiagnosticReader, WorkbenchApplicationServices, WorkbenchControlServices
from business_workbench.preview_io import MaterialContentReader
from business_workbench.upload_handoff import ImportPreparationPort
from knowledge_base.ports.management import KnowledgeManagementPortsV1


@dataclass(frozen=True, slots=True)
class WorkbenchPlatformPorts:
    """由部署入口提供本实例的资料、任务与日志能力，供应用装配使用。"""

    diagnostics: DiagnosticReader
    operations: OperationRuntimePort | None = None
    materials: MaterialContentReader | None = None
    imports: ImportPreparationPort | None = None
    caller_uid: int | None = None


class _SchemaDiagnostics:
    """Schema 构造只有路由签名；任何试图执行诊断的调用均失败，不选择宿主资源。"""

    async def read[T](
        self, action: Literal["overview", "events", "export"], result_type: type[T], query: RuntimeLogQueryV1,
    ) -> T:
        raise RuntimeError("schema_projection_has_no_runtime_diagnostics")


def build_schema_workbench_services(
    runtime: RuntimeApplicationContainer, plan: ApplicationRuntimePlan,
) -> WorkbenchApplicationServices:
    """离线 OpenAPI 复用正式端口投影，禁止据此启动诊断 helper 或访问未登记安装。"""
    return build_workbench_services(runtime, plan, diagnostics=_SchemaDiagnostics())


def build_workbench_services(
    runtime: RuntimeApplicationContainer, plan: ApplicationRuntimePlan, *, diagnostics: DiagnosticReader,
) -> WorkbenchApplicationServices:
    """只提取已装配的延迟业务端口；宿主职责由调用方显式选择。"""
    return WorkbenchApplicationServices(
        conversation=runtime.conversation_service,
        execution=MessageExecutionCoordinator(
            runtime.conversation_service,
            runtime.request_governor,
            plan.message_execution,
            actor_for=http_message_actor,
        ),
        readiness=runtime.readiness_service,
        capabilities=runtime.capability_service,
        inspect_active_sources=runtime.inspect_active_sources,
        domain_definitions=lambda: runtime.conversation_service.definitions,
        knowledge_ready=lambda: runtime.knowledge_available,
        diagnostics=diagnostics,
    )


def build_workbench_control(
    ports: KnowledgeManagementPortsV1,
    accounts: AccountStore,
    *,
    platform: WorkbenchPlatformPorts,
) -> WorkbenchControlServices:
    """管理仓储在组合边界形成用例，HTTP 只调用既有业务动作。"""
    if platform.operations is None or platform.materials is None or platform.imports is None:
        raise ValueError("knowledge_platform_ports_incomplete")
    knowledge = KnowledgeManagementCoordinator(
        ports.control, platform.operations, next_imports=ports.import_queue.next_workbench_imports,
        caller_uid=platform.caller_uid,
    )
    content = platform.materials
    evaluation = EvaluationManagement(
        ports.evaluation_runs, ports.evaluation_definitions, ports.preview, segments=content.segments
    )
    preparation = EvaluationPreparationUseCases(
        accounts, knowledge, ports.evaluation_preparations, platform.caller_uid
    )
    return WorkbenchControlServices(
        knowledge,
        ports.preview,
        evaluation,
        EvaluationDefinitionManagement(evaluation),
        preparation,
        content,
        caller_uid=platform.caller_uid,
        processing=ports.processing,
        publications=ports.publications,
        read_preview_time=lambda space, package, viewer: ports.import_queue.finish_import_preview(
            space, package, None, viewer,
        ),
    )
