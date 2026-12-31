"""定义内部 HTTPS 页面使用的账户、环境状态、能力目录与错误响应。"""

from typing import Literal

from pydantic import Field, field_validator

from app.application.conversation.idempotency import MessageSubmission
from app.schemas.capabilities import CapabilityCatalogData
from app.schemas.common import StrictSchema, validate_safe_reference_text
from app.schemas.conversation import ConversationDetailData
from app.schemas.health import ReadinessData
from app.schemas.model_configuration import ModelProfileCatalog
from app.schemas.response import ErrorEnvelope
from app.schemas.web import WebCapabilities


class BusinessWorkbenchConversationDetail(ConversationDetailData):
    """当前账户的重授权消息，以及同一账户和组织内原提交的安全关联。"""

    submission: MessageSubmission | None = None


class BusinessWorkbenchReasonResponse(StrictSchema):
    """工作台错误原因及可用的接续动作、操作和来源引用。"""

    reason: str
    next_action: str | None = None
    operation_ref: str | None = None
    existing_source_ref: str | None = None


type BusinessWorkbenchErrorResponse = ErrorEnvelope | BusinessWorkbenchReasonResponse




class BusinessWorkbenchBootstrapData(StrictSchema):
    """返回当前账户会话保护值、就绪状态和能力目录。"""

    web: WebCapabilities | None = None
    display_timezone: Literal["Asia/Shanghai"]
    username: str = Field(min_length=1, max_length=64)
    csrf_header: str
    csrf_token: str = Field(min_length=22, max_length=128)
    status: Literal["ready", "limited"] = Field(
        description="工作台初始化时的运行提示状态，由 limited_reasons 是否为空决定；不等同于原始 readiness.status",
    )
    limited_reasons: tuple[str, ...] = Field(
        default=(),
        description=("资料查询及运行检查异常；内部 HTTP 与来源网段检查保留在 readiness，"
                     "能力范围由 capabilities 描述"),
    )
    readiness: ReadinessData
    capabilities: CapabilityCatalogData
    model_profiles: ModelProfileCatalog = Field(default_factory=lambda: ModelProfileCatalog(available=False))
    agents_enabled: bool = False
    parallel_task_limit: int = 0
    account_task_limit: int = 0
    knowledge_configured: bool = False
    knowledge_query_available: bool = False

    @field_validator("csrf_token")
    @classmethod
    def validate_csrf_token(cls, value: str) -> str:
        """校验当前会话 CSRF 值的安全文本格式。"""
        return validate_safe_reference_text(value, "csrf_token")


__all__ = ("BusinessWorkbenchBootstrapData",)
