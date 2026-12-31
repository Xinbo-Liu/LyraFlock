"""网页检索授权端口。任务持有选择和唯一派发权，插件只收到一次领取的词单。"""

from datetime import datetime
from typing import Literal, Protocol, runtime_checkable

from pydantic import Field, model_validator

from agent_contracts.plugins.web import validate_web_host
from app.application.tasks.errors import TaskDependencyUnavailable
from app.application.tasks.models import TaskModel, TaskOwner, TaskRun


class WebSelection(TaskModel):
    """根任务受理时冻结的非秘密选择。身份、资料和模型沿用原任务快照。"""

    grant_ref: str = Field(min_length=1, max_length=128)
    policy_ref: str = Field(min_length=1, max_length=256)
    provider: str = Field(min_length=1, max_length=128)
    mode: Literal["review", "auto"]
    site_ref: str | None = Field(default=None, min_length=1, max_length=128)
    host: str | None = Field(default=None, min_length=1, max_length=253)
    plugin_revision: int = Field(ge=1)

    @model_validator(mode="after")
    def paired_site(self) -> "WebSelection":
        """范围引用和实际主机必须同时存在，禁止缺少一个时默认为不限站。"""
        if (self.site_ref is None) != (self.host is None):
            raise ValueError("web_site_binding_invalid")
        if self.host is not None:
            validate_web_host(self.host)
        return self


def web_selection(run: TaskRun) -> WebSelection | None:
    """未选择联网的旧任务不补授权，受损的选择不回退。"""
    item = run.metadata.get("web_selection_v1")
    return None if item is None else WebSelection.model_validate(item)


type WebOutcome = Literal["not_sent", "responded", "unknown"]
type WebPhase = Literal["ready", "review", "approved", "claimed", "closed"]


class WebGrant(TaskModel):
    """服务层可读取的状态。调用者按资料读权决定是否展示提案和已登记的检索词。"""

    selection: WebSelection
    phase: WebPhase
    round_number: int = Field(ge=1)
    revision: int = Field(ge=1)
    web_revision: int = Field(ge=1)
    review_ref: str | None = None
    queries: tuple[str, ...] = ()
    expires_at: datetime | None = None
    requests: int = Field(ge=0, le=3)
    pages: int = Field(ge=0, le=5)
    sent_queries: tuple[str, ...] = ()
    reason: str | None = None
    decision_key: str | None = None
    stop_key: str | None = None


class WebBatch(TaskModel):
    """本次领取时的预算快照，逐词放行仍以数据库内的原任务和授权为准。"""

    queries: tuple[str, ...]
    remaining_requests: int = Field(ge=1, le=3)
    remaining_pages: int = Field(ge=1, le=5)
    seen: frozenset[str]
    remaining_ms: int = Field(ge=1, le=30_000)


@runtime_checkable
class WebTaskStore(Protocol):
    """网页功能专属的仓储能力。派发与采用分别复用任务步骤的登记和完成事务。"""

    async def web_status(self, owner: TaskOwner, task_ref: str) -> WebGrant | None: ...

    async def web_decide(
        self, owner: TaskOwner, task_ref: str, *, request_key: str, grant_ref: str,
        review_ref: str, expected_web_revision: int, round_number: int, policy_ref: str,
        site_ref: str | None, queries: tuple[str, ...] | None, approval_available: bool,
        expected_revision: int | None = None,
    ) -> TaskRun | None: ...

    async def web_stop(self, owner: TaskOwner, task_ref: str, *, request_key: str, grant_ref: str) -> WebGrant: ...

    async def web_claim(self, run: TaskRun, step_ref: str) -> WebBatch | None: ...

    async def web_settle(
        self, run: TaskRun, step_ref: str, *, invocation_ref: str, outcome: WebOutcome, success: bool,
        pages: tuple[str, ...], elapsed_ms: int, credits: float | None = None, status: str | None = None,
        response_bytes: int | None = None,
    ) -> None: ...


def require_web_store(store: object) -> WebTaskStore:
    """只在联网路径检查能力，旧任务和普通测试存储无需提供检索写端口。"""
    if not isinstance(store, WebTaskStore):
        raise TaskDependencyUnavailable("web_storage_unavailable")
    return store
