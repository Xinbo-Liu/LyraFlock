"""文件处理中心的薄 HTTP 适配；业务状态、筛选和可见范围由知识核心读取。"""

from dataclasses import replace

from fastapi import FastAPI, Request, Response

from business_workbench.http_types import Uuid7
from business_workbench.management_contracts import (
    KnowledgeManagementError,
    KnowledgeManagementPort,
    ManagementCapability,
    workbench_progress,
)
from business_workbench.management_identity import management_access_context
from business_workbench.security import request_session, require_management_capability
from business_workbench.transport import BUSINESS_WORKBENCH_KNOWLEDGE_PATH
from knowledge_base.domain.governance.control import OperationCommandTypeV1
from knowledge_base.domain.governance.processing import ProcessingBucketV1, ProcessingPageV1, ProcessingStagesV1
from knowledge_base.ports.processing import ProcessingReaderPortV1


def register_processing_routes(
    app: FastAPI, *, reader: ProcessingReaderPortV1 | None, management: KnowledgeManagementPort | None,
) -> None:
    """在运行应用及离线合同应用注册同一接口，不授予任意数据库访问。"""

    def service(request: Request, response: Response) -> ProcessingReaderPortV1:
        """每次读取核对当前会话，并禁止浏览器缓存权限相关结果。"""
        require_management_capability(request, ManagementCapability.VIEW)
        response.headers["Cache-Control"] = "no-store"
        if reader is None:
            raise KnowledgeManagementError("knowledge_not_configured", 409)
        return reader

    @app.get(
        BUSINESS_WORKBENCH_KNOWLEDGE_PATH + "/spaces/{space_ref}/processing",
        response_model=ProcessingPageV1,
        operation_id="businessWorkbenchFileProcessing",
    )
    async def page(
        request: Request,
        response: Response,
        space_ref: Uuid7,
        bucket: ProcessingBucketV1 = "active",
        command_type: OperationCommandTypeV1 | None = None,
        source_ref: Uuid7 | None = None,
        after_ref: Uuid7 | None = None,
    ) -> ProcessingPageV1:
        """独立读取活动、待处理或历史分组，资料及类型筛选在服务端分页之前执行。"""
        result = await service(request, response).page(
            space_ref,
            authority=management_access_context(request_session(request)),
            bucket=bucket,
            command_type=command_type,
            source_ref=source_ref,
            after_ref=after_ref,
        )
        wait = management.import_wait_reason if management is not None else None
        return replace(result, items=tuple(replace(item, progress=workbench_progress(
            item.command_type, item.state, item.progress, wait,
        )) for item in result.items))

    @app.get(
        BUSINESS_WORKBENCH_KNOWLEDGE_PATH + "/operations/{operation_ref}/stages",
        response_model=ProcessingStagesV1,
        operation_id="businessWorkbenchProcessingStages",
    )
    async def stages(
        request: Request,
        response: Response,
        operation_ref: Uuid7,
        after_ref: Uuid7 | None = None,
    ) -> ProcessingStagesV1:
        """返回实际阶段与尝试；宿主单元诊断不参与普通进度轮询。"""
        return await service(request, response).stages(
            operation_ref,
            authority=management_access_context(request_session(request)),
            after_ref=after_ref,
        )
