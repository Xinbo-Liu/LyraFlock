"""工作台任务的网页检索选择、审批和状态投影。"""

from typing import Literal, Self

from pydantic import Field, model_validator

from agent_contracts.plugins.web import validate_queries
from app.schemas.common import StrictSchema, WireDateTime, WireIdempotencyRef, WireSafeRef


class WebSite(StrictSchema):
    """在服务端部署清单内选择，不接收浏览器提交的主机名。"""

    site_ref: WireSafeRef
    host: str


class WebCapabilities(StrictSchema):
    """只公开可选范围，不公开部署凭据或出口配置。"""

    policy_ref: WireSafeRef
    provider: str
    review: bool
    auto: bool
    sites: list[WebSite]
    notice: str


class WebChoice(StrictSchema):
    """一次前台新任务的用户选择。"""

    mode: Literal["review", "auto"]
    policy_ref: WireSafeRef
    site_ref: WireSafeRef | None = None


class WebLocalOnly(StrictSchema):
    """确认失效后明确关闭外发，使用资料继续本地任务。"""

    grant_ref: WireSafeRef
    expected_web_revision: int = Field(ge=1)


class WebStop(StrictSchema):
    """停止只依赖原授权引用，不能因外发进展而失效。"""

    grant_ref: WireSafeRef
    idempotency_key_ref: WireIdempotencyRef


class WebDecision(WebStop):
    """一次审批只允许在卡片内编辑、删减和跳过。"""

    round_number: int = Field(ge=1)
    expected_web_revision: int = Field(ge=1)
    expected_revision: int = Field(ge=1)
    approval_ref: WireSafeRef
    policy_ref: WireSafeRef
    site_ref: WireSafeRef | None = None
    action: Literal["approve", "skip"]
    queries: list[str] | None = Field(default=None, min_length=1, max_length=3)

    @model_validator(mode="after")
    def require_final_queries(self) -> Self:
        """跳过不能携带词，批准不能以空值回退原提案。"""
        if self.action == "approve":
            validate_queries(self.queries)
        elif self.queries is not None:
            raise ValueError("跳过检索时不能提交检索词")
        return self


class TaskWeb(StrictSchema):
    """本人的授权回执，失去资料读权后只保留控制所需字段。"""

    task_ref: WireSafeRef
    revision: int
    round_number: int
    grant_ref: WireSafeRef
    web_revision: int
    policy_ref: str
    provider: str
    mode: Literal["review", "auto"]
    phase: Literal["ready", "review", "approved", "claimed", "closed"]
    site_ref: str | None = None
    host: str | None = None
    approval_ref: str | None = None
    expires_at: WireDateTime | None = None
    queries: list[str]
    sent_queries: list[str]
    requests: int
    pages: int
    reason: str | None = None
    decision_key: str | None = None
    stop_key: str | None = None
    can_approve: bool
    can_skip: bool
    can_stop: bool
    can_continue_local: bool
