"""将已认证内部账户的诊断查询交给固定宿主读取器，页面不持有 journal 或宿主管理权限。"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse

from agent_contracts.foundation.references import WIRE_SAFE_REFERENCE_MAX_LENGTH
from agent_contracts.observability.runtime_logs import (
    LogLevelV1,
    LogSourceV1,
    RuntimeDiagnosticExportV1,
    RuntimeLogPageV1,
    RuntimeLogQueryV1,
    RuntimeOverviewV1,
)
from business_workbench.account_contracts import AccountRole
from business_workbench.management_contracts import KnowledgeManagementPort
from business_workbench.management_identity import management_access_context
from business_workbench.ports import DiagnosticQueryInvalid, DiagnosticReader
from business_workbench.security import request_session
from business_workbench.transport import BUSINESS_WORKBENCH_API_VERSION_ROOT


def diagnostic_query(
    since: datetime | None = None, until: datetime | None = None,
    level: LogLevelV1 | None = None, source: LogSourceV1 | None = None,
    trace_id: Annotated[str | None, Query(max_length=WIRE_SAFE_REFERENCE_MAX_LENGTH)] = None,
    state: Annotated[
        str | None, Query(description="事件记录的业务或传输结果，如 failed、rejected 或 cancelled。")
    ] = None,
    operation_ref: Annotated[str | None, Query(max_length=36)] = None,
    task_ref: Annotated[str | None, Query(max_length=36, description=(
        "知识 worker 任务或发件箱 UUIDv7 引用；业务 Agent 执行引用使用 agent_task_ref。"
        "与 operation_ref 联合筛选时须命中同一身份组或同一失败子项。"
        "失败子项的 outbox_ref 独立于事件顶层 task_ref。"
    ))] = None,
    cursor: Annotated[str | None, Query(max_length=2048)] = None,
    direction: Literal["older", "newer"] = "older",
    limit: Annotated[int, Query(ge=1, le=1000)] = 500,
    agent_task_ref: Annotated[str | None, Query(max_length=125, description=(
        "业务 Agent task_... 引用；按显式任务关联查询，可同时用 trace_id 纳入原请求链路。"
    ))] = None,
) -> RuntimeLogQueryV1:
    """从后端查询声明生成 OpenAPI 参数，再用共用合同核对引用和时间格式。"""

    try:
        return RuntimeLogQueryV1(
            since, until, level, source, trace_id, operation_ref, task_ref, cursor, direction, limit,
            agent_task_ref=agent_task_ref, state=state,
        )
    except ValueError:
        raise HTTPException(422, "diagnostics_query_invalid") from None


def register_diagnostic_routes(
    app: FastAPI, reader: DiagnosticReader, management: KnowledgeManagementPort | None,
) -> None:
    """平台管理员可看安全运行投影；其他账号只能查看共享控制核心授权的操作日志。"""

    path = BUSINESS_WORKBENCH_API_VERSION_ROOT + "/diagnostics"

    def require_platform(request: Request) -> None:
        if request_session(request).role is not AccountRole.PLATFORM_ADMIN:
            raise HTTPException(403, "management_capability_denied")

    async def authorize_events(request: Request, query: RuntimeLogQueryV1) -> None:
        actor = request_session(request)
        if actor.role is AccountRole.PLATFORM_ADMIN:
            return
        if management is None or query.operation_ref is None:
            raise HTTPException(403, "management_capability_denied")
        await management.status(query.operation_ref, authority=management_access_context(actor))

    @app.get(path + "/overview", response_model=RuntimeOverviewV1, operation_id="businessWorkbenchDiagnosticOverview")
    async def overview(request: Request) -> RuntimeOverviewV1 | JSONResponse:
        """返回当前安装、执行进程、容量策略和实际日志保留范围。"""
        require_platform(request)
        try:
            return await reader.read("overview", RuntimeOverviewV1, RuntimeLogQueryV1())
        except DiagnosticQueryInvalid as error:
            raise HTTPException(422, "diagnostics_query_invalid") from error
        except (OSError, ValueError):
            return JSONResponse({"reason": "diagnostics_source_unavailable"}, status_code=503)

    @app.get(path + "/events", response_model=RuntimeLogPageV1, operation_id="businessWorkbenchDiagnosticEvents")
    async def events(
        request: Request, query: Annotated[RuntimeLogQueryV1, Depends(diagnostic_query)],
    ) -> RuntimeLogPageV1 | JSONResponse:
        """分页查询或按游标增量跟随；部分结果、游标回收和来源不可用均显式返回。"""
        await authorize_events(request, query)
        try:
            return await reader.read("events", RuntimeLogPageV1, query)
        except DiagnosticQueryInvalid as error:
            raise HTTPException(422, "diagnostics_query_invalid") from error
        except (OSError, ValueError):
            return JSONResponse({"reason": "diagnostics_source_unavailable"}, status_code=503)

    @app.get(path + "/export", response_model=RuntimeDiagnosticExportV1,
             operation_id="businessWorkbenchDiagnosticExport")
    async def export(
        request: Request, response: Response, query: Annotated[RuntimeLogQueryV1, Depends(diagnostic_query)],
    ) -> RuntimeDiagnosticExportV1 | JSONResponse:
        """导出当前筛选的一页安全日志及运行概况，保留分页和预算说明。"""
        require_platform(request)
        try:
            result = await reader.read("export", RuntimeDiagnosticExportV1, query)
        except DiagnosticQueryInvalid as error:
            raise HTTPException(422, "diagnostics_query_invalid") from error
        except (OSError, ValueError):
            return JSONResponse({"reason": "diagnostics_source_unavailable"}, status_code=503)
        response.headers["Content-Disposition"] = 'attachment; filename="lyraflock-runtime-diagnostics.json"'
        return result
