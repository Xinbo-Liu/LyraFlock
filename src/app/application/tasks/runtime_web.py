"""把模型原计划接入同轮审批与逐词登记，只向公网插件传递一次领取的最终词单。"""

from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import timedelta
from time import monotonic
from uuid import uuid4

from agent_contracts.plugins.web import (
    WEB_TOOL_REF,
    WebSearchBatch,
    WebSettlement,
    normalize_web_proposal,
    validate_queries,
    web_request_digest,
)
from agent_contracts.runtime.execution_dispatch import ExternalCallDispatch, ExternalCallKind
from agent_contracts.runtime.native_model import read_json_object
from agent_contracts.tasks.models import TaskCallTool
from agent_runtime.errors import RuntimeExecutionInterrupted
from agent_runtime.state import JobStatus, RuntimeJob, RuntimeSnapshot
from app.application.tasks.errors import TaskConflict
from app.application.tasks.models import TaskRun
from app.application.tasks.ports import TaskStorePort, TaskToolContext
from app.application.tasks.web import WebPolicyReader
from app.application.tasks.web_authorization import WebGrant, require_web_store, web_selection


class WebGrantClosed(TaskConflict):
    """放行或采用前原授权已失效。事务已回滚，不代表外呼从未发生。"""


class WebReviewRequired(RuntimeExecutionInterrupted):
    """原模型步骤已持久化，首次尝试尚未开始。"""


def block_for_review(snapshot: RuntimeSnapshot) -> RuntimeSnapshot:
    """暂存原计划。既不伪造工具结果，也不变更消息、时限或调用预算。"""
    root = snapshot.job(snapshot.root_ref)
    if len(snapshot.jobs) != 1 or root.status != JobStatus.RUNNING:
        raise TaskConflict("web_plan_invalid")
    return replace(snapshot, jobs=(replace(root, status=JobStatus.BLOCKED, reason="web_review_required"),))


def valid_web_plan(run: TaskRun, job: RuntimeJob, grant: WebGrant) -> bool:
    """保留读页和交付预算。混合调用、禁发词或不可恢复的计划不出审批卡。"""
    if (job.parent_ref is not None or job.status != JobStatus.RUNNING or len(job.calls) != 1
            or job.incomplete_output or job.model_inflight or job.response_context_json is not None):
        return False
    record = job.calls[0]
    if (record.call.tool_ref != WEB_TOOL_REF or record.result is not None or record.retry_safe
            or record.operation_id != "search" or record.attempts > 1
            or run.round.tool_calls + 2 - record.attempts > run.round.limits.tool_calls
            or run.round.model_calls + 2 > run.round.limits.model_calls):
        return False
    try:
        args = read_json_object(record.call.arguments_json)
        auto = grant.selection.mode == "auto"
        queries = normalize_web_proposal(args.get("queries"), auto=auto)
        validate_queries((*grant.sent_queries, *queries), auto=auto)
    except ValueError:
        return False
    return set(args) == {"queries"} and len(queries) <= min(3 - grant.requests, 5 - grant.pages)


class WebExecution:
    """随当前执行租约创建，持久事实只从任务仓储取得。"""

    def __init__(self, store: TaskStorePort, policy: WebPolicyReader | None) -> None:
        self._store = store
        self._policy = policy
        self.available = False
        self.grant: WebGrant | None = None

    async def check(self, run: TaskRun, job: RuntimeJob, permitted: bool) -> None:
        """运行核每次推进前调用。恢复原计划时也执行同一检查。"""
        selection = web_selection(run)
        if selection is None:
            return
        self.available = False
        self.grant = grant = await require_web_store(self._store).web_status(run.owner, run.task_ref)
        if (not permitted or self._policy is None or grant is None or grant.selection != selection
                or grant.phase not in {"ready", "approved"}):
            return
        policy = await self._policy()
        if policy is None or not policy.matches(selection):
            return
        self.available = True
        if (selection.mode == "review" and grant.phase == "ready" and valid_web_plan(run, job, grant)
                and not job.calls[0].attempts):
            raise WebReviewRequired()

    async def require_adoption(self, run: TaskRun) -> None:
        """收包后先过滤已停止的批次，写回时仓储还会在同一事务内复核。"""
        grant = await require_web_store(self._store).web_status(run.owner, run.task_ref)
        if (grant is None or grant.phase != "claimed" or grant.selection != web_selection(run)
                or self._policy is None):
            raise WebGrantClosed("web_adoption_denied")
        policy = await self._policy()
        if policy is None or not policy.matches(grant.selection):
            raise WebGrantClosed("web_adoption_denied")

    async def prepare(
        self, run: TaskRun, job: RuntimeJob, context: TaskToolContext,
        dispatch: Callable[[str, ExternalCallDispatch], Awaitable[None]],
    ) -> tuple[TaskCallTool, TaskToolContext] | None:
        """只有首次正式验参后的执行可领取。原模型步骤和工具步骤保留原提案供恢复复核。"""
        grant = self.grant
        if (not self.available or grant is None or not valid_web_plan(run, job, grant)
                or job.calls[0].attempts != 1 or grant.phase != (
                    "approved" if grant.selection.mode == "review" else "ready")):
            return None
        selection = grant.selection
        step = context.step_ref
        batch = await require_web_store(self._store).web_claim(run, step)
        if batch is None:
            return None
        started = monotonic()
        pending: str | None = None
        permitted_index = 0

        async def before_send(index: int, digest: str) -> None:
            """唯一放行点。拒绝重复、越序、变更参数，以及旧进程在重新激活后继续发送。"""
            nonlocal pending
            if (pending is not None or index != permitted_index or not 0 <= index < len(batch.queries)
                    or digest != web_request_digest(batch.queries[index], selection.host)):
                raise TaskConflict("web_request_changed")
            pending = "web_" + uuid4().hex
            policy = None if self._policy is None else await self._policy()
            if policy is None or not policy.matches(selection):
                raise WebGrantClosed("web_policy_changed")
            await dispatch(step, ExternalCallDispatch(ExternalCallKind.PLUGIN, pending, digest))

        async def settle(index: int, result: WebSettlement) -> None:
            """以调用身份结算，并把排队、放行、发送和接收时间合并计入任务。"""
            nonlocal pending, permitted_index, started
            if pending is None or index != permitted_index:
                raise TaskConflict("web_request_changed")
            elapsed = max(1, int((monotonic() - started) * 1000))
            await require_web_store(self._store).web_settle(
                run, step, invocation_ref=pending, outcome=result.outcome, success=result.status == "ok",
                pages=result.pages, elapsed_ms=elapsed, credits=result.credits, status=result.status,
                response_bytes=result.response_bytes,
            )
            if result.status == "ok" and result.outcome == "responded":
                pending = None
                permitted_index += 1
                started = monotonic()

        web = WebSearchBatch(
            batch.queries, selection.host, batch.remaining_requests, batch.remaining_pages,
            selection.mode == "auto", before_send, settle, batch.seen,
        )
        action = TaskCallTool(tool_ref=WEB_TOOL_REF, arguments={"queries": list(batch.queries)})
        return action, replace(context, web=web, deadline_at=min(
            context.deadline_at, run.updated_at + timedelta(milliseconds=batch.remaining_ms),
        ))
