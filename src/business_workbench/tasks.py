"""工作台任务传输适配，只消费统一任务应用用例与当前账户上下文。"""

from collections.abc import Awaitable, Callable
from typing import Annotated, Protocol

from fastapi import FastAPI, Header, Path, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import ValidationError

from agent_contracts.observability.http import HttpFailureStage
from agent_contracts.tasks.outputs import OutputAddress
from agent_contracts.workbench_operations import WORKBENCH_READ_TASK_ANSWER_STREAM_OPERATION_ID
from app.answer_stream_transport import answer_stream_response as transport_response
from app.application.auth.session import SessionAuthorizationError
from app.application.error_registry import error_spec
from app.application.tasks.answer_stream import AnswerStreamHead, AnswerStreamPage
from app.application.tasks.errors import (
    TaskAuthorizationDenied,
    TaskConflict,
    TaskContinuationNotAdmitted,
    TaskDependencyUnavailable,
    TaskNotFound,
    TaskStreamCursorExpired,
    TaskStreamCursorInvalid,
)
from app.application.tasks.exports import UnsupportedOutputFormat
from app.application.tasks.history_views import TaskHistoryEvents, TaskHistoryPage
from app.application.tasks.tool_results import RESULT_PAGE_TOO_LARGE_GUIDANCE, ResultPageTooLarge
from app.application.tasks.user import TaskUserUseCases
from app.http.request_state import get_or_create_request_trace_id, set_http_failure
from app.output_transport import output_file_response
from app.schemas.common import WireSafeRef
from app.schemas.context import TrustedContext
from app.schemas.feedback import FeedbackReference
from app.schemas.response import ErrorCode, ErrorObject, ResponseEnvelope, failure_envelope, success_envelope
from app.schemas.task_stream import TaskAnswerStreamError, TaskAnswerStreamEvent
from app.schemas.tasks import (
    TaskContinuationData,
    TaskContinue,
    TaskControl,
    TaskLinkedProgressData,
    TaskPageData,
    TaskRerunMaterialsData,
    ToolResultPage,
    ToolResultRead,
    WorkbenchTaskSummaryData,
)
from app.schemas.web import TaskWeb, WebDecision, WebStop
from business_workbench.citations import WorkbenchTaskResult, WorkbenchTaskRound, present_task_result
from business_workbench.context import require_workbench_operation
from business_workbench.transport import BUSINESS_WORKBENCH_CONVERSATIONS_PATH, BUSINESS_WORKBENCH_TASKS_PATH


class TaskApplicationPort(Protocol):
    """HTTP 构造时不读取延迟用例，也不接受模型或运行容器。"""

    @property
    def tasks(self) -> TaskUserUseCases:
        """已启动的统一公开任务用例。"""


def _task_error_code(exc: Exception) -> ErrorCode:
    """工作台自身解释应用错误，正文流与普通请求采用同一中央安全摘要。"""
    return (
        ErrorCode.TASK_NOT_FOUND if isinstance(exc, TaskNotFound) else
        ErrorCode.TASK_CONFLICT if isinstance(exc, TaskConflict) else
        ErrorCode.SSE_CURSOR_EXPIRED if isinstance(exc, TaskStreamCursorExpired) else
        ErrorCode.SSE_CURSOR_INVALID if isinstance(exc, TaskStreamCursorInvalid) else
        ErrorCode.SERVICE_NOT_READY if isinstance(exc, TaskDependencyUnavailable) else
        ErrorCode.PERMISSION_DENIED if isinstance(exc, TaskAuthorizationDenied) else
        ErrorCode.REQUEST_FIELD_INVALID if isinstance(exc, ValueError) and not isinstance(exc, ValidationError) else
        ErrorCode.INTERNAL_ERROR
    )


async def answer_stream_response(
    request: Request, task_ref: str, round_number: int, cursor: str | None,
    read: Callable[[str | None], Awaitable[AnswerStreamPage]],
    probe: Callable[[str | None], Awaitable[AnswerStreamHead]],
) -> StreamingResponse:
    """首帧前沿用 HTTP 异常处理，发帧后只暴露登记的错误并记录请求失败阶段。"""
    trace_id = get_or_create_request_trace_id(request.scope)

    def error_event(exc: Exception) -> TaskAnswerStreamError:
        code = _task_error_code(exc)
        if isinstance(exc, SessionAuthorizationError):
            code = exc.code if exc.status_code == 401 else ErrorCode.SERVICE_NOT_READY
        spec = error_spec(code)
        stage = (
            HttpFailureStage.AUTHENTICATION if spec.http_status == 401 else
            HttpFailureStage.AUTHORIZATION_DECISION if spec.http_status == 403 else
            HttpFailureStage.RESPONSE_STREAM
        )
        set_http_failure(request.scope, stage, exception=exc if spec.http_status >= 500 else None)
        return TaskAnswerStreamError(
            event_type="stream.error", task_ref=task_ref, round_number=round_number, trace_id=trace_id,
            error=ErrorObject(code=code, message=spec.public_message),
        )

    return await transport_response(
        cursor, read, probe, trace_id=trace_id, task_ref=task_ref,
        round_number=round_number, error_event=error_event,
    )


def register_task_routes(app: FastAPI, service: TaskApplicationPort,
                         context: Callable[[Request], TrustedContext]) -> None:
    """账户任务动作和安全进度读取复用正式核心，管理操作不进入模型目录。"""

    async def failure(request: Request, exc: Exception) -> JSONResponse:
        """只返回固定错误摘要，正文与原始模型响应永不进入异常响应。"""
        spec = error_spec(_task_error_code(exc))
        message = RESULT_PAGE_TOO_LARGE_GUIDANCE if isinstance(exc, ResultPageTooLarge) else spec.public_message
        details = {"submission_state": "not_written"} if isinstance(exc, TaskContinuationNotAdmitted) else None
        envelope = failure_envelope(
            request.state.trace_id, ErrorObject(code=spec.code, message=message, details=details))
        return JSONResponse(status_code=spec.http_status, content=envelope.model_dump(mode="json"))

    for error_type in (
        TaskNotFound, TaskConflict, TaskAuthorizationDenied, TaskDependencyUnavailable,
        TaskStreamCursorExpired, TaskStreamCursorInvalid, UnsupportedOutputFormat,
    ):
        app.add_exception_handler(error_type, failure)

    @app.get(BUSINESS_WORKBENCH_TASKS_PATH, response_model=ResponseEnvelope[TaskPageData],
             operation_id="businessWorkbenchListTasks")
    async def list_tasks(
        request: Request, conversation_id: WireSafeRef | None = None,
        before_task_ref: WireSafeRef | None = None, active_only: bool = False,
    ) -> ResponseEnvelope[TaskPageData]:
        """读取当前账户有界任务页，游标也必须属于本次 owner 和查询范围。"""
        return success_envelope(request.state.trace_id,
                                await service.tasks.list(context(request), conversation_id=conversation_id,
                                                         before_task_ref=before_task_ref, active_only=active_only))

    @app.get(BUSINESS_WORKBENCH_TASKS_PATH + "/{task_ref}", response_model=ResponseEnvelope[WorkbenchTaskSummaryData],
             operation_id="businessWorkbenchReadTask")
    async def detail(request: Request, task_ref: str) -> ResponseEnvelope[WorkbenchTaskSummaryData]:
        """按当前来源权限读取状态及问题。"""
        return success_envelope(request.state.trace_id, await service.tasks.detail(context(request), task_ref))

    @app.get(BUSINESS_WORKBENCH_CONVERSATIONS_PATH + "/{conversation_id}/tasks/{task_ref}/rerun-materials",
             response_model=ResponseEnvelope[TaskRerunMaterialsData],
             operation_id="businessWorkbenchReadTaskRerunMaterials")
    async def rerun_materials(request: Request, response: Response, conversation_id: WireSafeRef,
                              task_ref: WireSafeRef) -> ResponseEnvelope[TaskRerunMaterialsData]:
        """只读取所选任务的草稿材料，不创建任务或传输附件原件。"""
        materials = await service.tasks.rerun_materials(context(request), conversation_id, task_ref)
        response.headers["Cache-Control"] = "no-store"
        return success_envelope(request.state.trace_id, materials)

    @app.get(BUSINESS_WORKBENCH_TASKS_PATH + "/{task_ref}/progress",
             response_model=ResponseEnvelope[TaskLinkedProgressData], operation_id="businessWorkbenchReadTaskProgress")
    async def progress(
        request: Request, task_ref: str, include_events: bool = False,
    ) -> ResponseEnvelope[TaskLinkedProgressData]:
        """任务卡可只读安全状态；详情按需包含有界步骤事件。"""
        return success_envelope(request.state.trace_id,
                                await service.tasks.linked_progress(context(request), task_ref,
                                                                    include_events=include_events))

    @app.get(BUSINESS_WORKBENCH_TASKS_PATH + "/{task_ref}/feedback-reference",
             response_model=ResponseEnvelope[FeedbackReference], operation_id="businessWorkbenchTaskFeedbackReference")
    async def feedback(request: Request, task_ref: WireSafeRef,
                        viewed_round: Annotated[int | None, Query(ge=1)] = None,
                        message_id: WireSafeRef | None = None) -> ResponseEnvelope[FeedbackReference]:
        """所有账户角色均可复制本人任务定位；该响应没有正文或诊断日志访问能力。"""
        return success_envelope(request.state.trace_id, await service.tasks.feedback(context(request), task_ref,
                                                            viewed_round=viewed_round, message_id=message_id))

    @app.get(BUSINESS_WORKBENCH_TASKS_PATH + "/{task_ref}/result", response_model=ResponseEnvelope[WorkbenchTaskResult],
             operation_id="businessWorkbenchReadTaskResult")
    async def result(request: Request, task_ref: str) -> ResponseEnvelope[WorkbenchTaskResult]:
        """返回已经重新授权的答案与原资料引用。"""
        data, bindings = await service.tasks.result_sources(context(request), task_ref)
        return success_envelope(request.state.trace_id, present_task_result(data, bindings))

    @app.post(BUSINESS_WORKBENCH_CONVERSATIONS_PATH + "/{conversation_id}/tool-results/{result_ref}/read",
              response_model=ResponseEnvelope[ToolResultPage], operation_id="businessWorkbenchReadToolResult")
    async def tool_result(request: Request, conversation_id: WireSafeRef, result_ref: WireSafeRef,
                           payload: ToolResultRead) -> ResponseEnvelope[ToolResultPage] | JSONResponse:
        """本人原会话的已采用结果按页核权，不把停用插件当成历史读取障碍。"""
        trusted = context(request)
        try:
            data = await service.tasks.read_tool_result(trusted, conversation_id, result_ref, payload)
        except ValidationError:
            raise
        except ValueError as error:
            return await failure(request, error)
        return success_envelope(request.state.trace_id, data)

    @app.get(BUSINESS_WORKBENCH_TASKS_PATH + "/{task_ref}/rounds",
             response_model=ResponseEnvelope[TaskHistoryPage], operation_id="businessWorkbenchReadTaskHistory")
    async def rounds(request: Request, task_ref: str,
                     before_round: Annotated[int | None, Query(ge=1)] = None) -> ResponseEnvelope[TaskHistoryPage]:
        """按轮次倒序读取最多 50 轮，返回状态、冻结预算及单轮和跨轮计量。"""
        return success_envelope(request.state.trace_id,
            await service.tasks.history_rounds(context(request), task_ref, before_round=before_round))

    @app.get(BUSINESS_WORKBENCH_TASKS_PATH + "/{task_ref}/rounds/{round_number}/events",
             response_model=ResponseEnvelope[TaskHistoryEvents], operation_id="businessWorkbenchReadTaskRoundEvents")
    async def round_events(
        request: Request, task_ref: str, round_number: Annotated[int, Path(ge=1)],
        before_sequence: Annotated[int | None, Query(ge=1)] = None,
        after_sequence: Annotated[int | None, Query(ge=0)] = None,
    ) -> ResponseEnvelope[TaskHistoryEvents] | JSONResponse:
        """按轮读取安全步骤。before 回看更早记录，after 续读新步骤及尚未闭合的活动。"""
        try:
            events = await service.tasks.history_events(context(request), task_ref, round_number,
                                                       before_sequence=before_sequence, after_sequence=after_sequence)
        except ValidationError:
            raise
        except ValueError as error:
            return await failure(request, error)
        return success_envelope(request.state.trace_id, events)

    @app.get(BUSINESS_WORKBENCH_TASKS_PATH + "/{task_ref}/rounds/{round_number}",
             response_model=ResponseEnvelope[WorkbenchTaskRound], operation_id="businessWorkbenchReadTaskRound")
    async def round_result(
        request: Request, task_ref: str, round_number: Annotated[int, Path(ge=1)],
    ) -> ResponseEnvelope[WorkbenchTaskRound]:
        """读取请求指定的执行轮，核验任务归属及当前来源权限后返回正文与引用。"""
        data, bindings = await service.tasks.round_sources(context(request), task_ref, round_number)
        return success_envelope(request.state.trace_id, WorkbenchTaskRound(
            **data.model_dump(exclude={"result"}), result=present_task_result(data.result, bindings)))

    @app.get(BUSINESS_WORKBENCH_TASKS_PATH + "/{task_ref}/rounds/{round_number}/outputs/{output_ref}/download",
             operation_id="businessWorkbenchDownloadTaskOutput", response_class=Response,
             responses={200: {"content": {"text/markdown": {"schema": {"type": "string", "format": "binary"}}},
                              "headers": {"Content-Disposition": {"schema": {"type": "string"}},
                                          "Cache-Control": {"schema": {"const": "no-store"}}}}})
    async def download_output(request: Request, task_ref: WireSafeRef, round_number: Annotated[int, Path(ge=1)],
                              output_ref: WireSafeRef, extension: Annotated[str, Query(alias="format", min_length=1,
                                                                                      max_length=32)]) -> Response:
        address = OutputAddress(task_ref=task_ref, round_number=round_number, output_ref=output_ref)
        return output_file_response(await service.tasks.download_output(context(request), address, extension))

    @app.get(BUSINESS_WORKBENCH_TASKS_PATH + "/{task_ref}/rounds/{round_number}/stream",
             response_model=TaskAnswerStreamEvent | TaskAnswerStreamError, response_class=StreamingResponse,
             operation_id=WORKBENCH_READ_TASK_ANSWER_STREAM_OPERATION_ID,
             responses={200: {"content": {"text/event-stream": {"schema": {"anyOf": [
                 {"$ref": "#/components/schemas/TaskAnswerStreamEvent"},
                 {"$ref": "#/components/schemas/TaskAnswerStreamError"}]}}}}})
    async def answer_stream(request: Request, task_ref: WireSafeRef, round_number: Annotated[int, Path(ge=1)],
                            last_event_id: Annotated[WireSafeRef | None, Header()] = None) -> StreamingResponse:
        """从任务生成日志恢复流式回复，按当前会话身份检查读取权限。"""
        if len(request.headers.getlist("last-event-id")) > 1:
            raise TaskStreamCursorInvalid("answer_cursor_duplicate")
        trusted = context(request)
        require_workbench_operation(trusted, WORKBENCH_READ_TASK_ANSWER_STREAM_OPERATION_ID)

        async def read(cursor: str | None) -> AnswerStreamPage:
            return await service.tasks.answer_stream(trusted, task_ref, round_number, cursor)
        async def probe(cursor: str | None) -> AnswerStreamHead:
            return await service.tasks.probe_answer_stream(trusted, task_ref, round_number, cursor)
        return await answer_stream_response(request, task_ref, round_number, last_event_id, read, probe)

    @app.get(BUSINESS_WORKBENCH_TASKS_PATH + "/{task_ref}/web",
             response_model=ResponseEnvelope[TaskWeb], operation_id="businessWorkbenchTaskWeb")
    async def web_status(request: Request, task_ref: str) -> ResponseEnvelope[TaskWeb]:
        """只读本任务检索授权及回执。"""
        return success_envelope(request.state.trace_id, await service.tasks.web(context(request), task_ref))

    @app.post(BUSINESS_WORKBENCH_TASKS_PATH + "/{task_ref}/web/decision",
              response_model=ResponseEnvelope[TaskWeb], operation_id="businessWorkbenchTaskWebDecision")
    async def web_decision(request: Request, task_ref: str, payload: WebDecision) -> ResponseEnvelope[TaskWeb]:
        """按原审批卡批准最终词单或跳过，均恢复原轮。"""
        return success_envelope(request.state.trace_id, await service.tasks.web(context(request), task_ref, payload))

    @app.post(BUSINESS_WORKBENCH_TASKS_PATH + "/{task_ref}/web/stop",
              response_model=ResponseEnvelope[TaskWeb], operation_id="businessWorkbenchTaskWebStop")
    async def web_stop(request: Request, task_ref: str, payload: WebStop) -> ResponseEnvelope[TaskWeb]:
        """停止后续放行及采用，不唤醒等待任务。"""
        return success_envelope(request.state.trace_id, await service.tasks.web(context(request), task_ref, payload))

    @app.post(BUSINESS_WORKBENCH_TASKS_PATH + "/{task_ref}/cancel",
              response_model=ResponseEnvelope[WorkbenchTaskSummaryData],
              operation_id="businessWorkbenchCancelTask")
    async def cancel(
        request: Request, task_ref: str, payload: TaskControl,
    ) -> ResponseEnvelope[WorkbenchTaskSummaryData]:
        """持久化取消先于本机中断。"""
        return success_envelope(request.state.trace_id,
                                await service.tasks.cancel_task(context(request), task_ref, payload))

    @app.post(BUSINESS_WORKBENCH_TASKS_PATH + "/{task_ref}/continue",
              response_model=ResponseEnvelope[TaskContinuationData],
              operation_id="businessWorkbenchContinueTask")
    async def continue_task(request: Request, task_ref: str,
                            payload: TaskContinue) -> ResponseEnvelope[TaskContinuationData]:
        """明确继续才创建关联执行轮。"""
        return success_envelope(request.state.trace_id,
                                await service.tasks.continue_task(context(request), task_ref, payload))
