"""产品与端到端评测的唯一任务装配：真实只读能力、执行授权、轮次受理及后台生命周期。"""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime

from agent_contracts.observability.diagnostics import DiagnosticEmitter
from agent_contracts.plugins.models import PluginToolContribution
from agent_runtime.configuration import RuntimeConfiguration
from agent_runtime.ports import ModelPort
from app.application.answers.definitions import DefinitionReader
from app.application.model_configuration.service import TaskModelConfiguration
from app.application.plugins.manager import PluginManager
from app.application.tasks.calculator import CalculatorTool
from app.application.tasks.calendar_tool import CalendarTaskTool
from app.application.tasks.policy import DEFAULT_RUNTIME_CONFIGURATION
from app.application.tasks.ports import (
    TaskAuthorizationPort,
    TaskRoundAdmissionPort,
    TaskStorePort,
    TaskToolPort,
    TaskUploadObservationPort,
)
from app.application.tasks.result_authorization import ResultReadAuthorizationPort
from app.application.tasks.runner import TaskRunner, utc_now
from app.application.tasks.service import TaskService
from app.application.tasks.tools import TaskToolBindings
from app.schemas.time_calibration import TimeCalibrationSnapshot


def build_application_task_runtime(
    *,
    store: TaskStorePort,
    model: ModelPort,
    authorization: TaskAuthorizationPort,
    execution_authorization: TaskAuthorizationPort,
    round_admission: TaskRoundAdmissionPort,
    display_timezone: str,
    upload_observation: TaskUploadObservationPort | None = None,
    contributed_tools: tuple[TaskToolPort, ...] = (),
    plugin_manager: PluginManager | None = None,
    plugin_tool_factory: Callable[[PluginToolContribution], TaskToolPort] | None = None,
    result_authorization: ResultReadAuthorizationPort | None = None,
    clock: Callable[[], datetime] = utc_now,
    maximum_deadline: datetime | None = None,
    recovery_wake: asyncio.Event | None = None,
    definitions: DefinitionReader | None = None,
    runtime_configuration: RuntimeConfiguration = DEFAULT_RUNTIME_CONFIGURATION,
    model_semaphore: asyncio.Semaphore,
    model_timeout_seconds: float = 30.0,
    diagnostic_emitter: DiagnosticEmitter | None = None,
    model_configuration: TaskModelConfiguration | None = None,
    time_configuration: Callable[[], Awaitable[TimeCalibrationSnapshot]] | None = None,
    source_titles: dict[str, str] | None = None,
) -> TaskService:
    """执行核只消费已经装配的工具端口，具体知识能力由组合根拥有。"""
    tools = TaskToolBindings(
        (
            CalculatorTool(),
            CalendarTaskTool(display_timezone=display_timezone, clock=clock),
            *contributed_tools,
        ),
        plugins=plugin_manager,
        plugin_tool_factory=plugin_tool_factory,
    )
    runner = TaskRunner(store, model, tools, execution_authorization, clock=clock,
                        definitions=definitions,
                        result_authorization=result_authorization,
                        model_semaphore=model_semaphore, model_timeout_seconds=model_timeout_seconds,
                        diagnostic_emitter=diagnostic_emitter, model_configuration=model_configuration)
    return TaskService(
        store,
        runner,
        authorization,
        recovery_wake=recovery_wake,
        clock=clock,
        round_admission=round_admission,
        upload_observation=upload_observation,
        maximum_deadline=maximum_deadline,
        runtime_configuration=runtime_configuration,
        model_configuration=model_configuration,
        time_configuration=time_configuration,
        source_titles=source_titles,
    )
