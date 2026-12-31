"""会话用户输入的目标与资料规则，受理前及持锁提交时使用同一判断。"""

from dataclasses import replace
from datetime import datetime

from pydantic import JsonValue

from app.application.agents.policy import agent_policy
from app.application.tasks.attachment_access import resolve_reading
from app.application.tasks.errors import TaskConflict
from app.application.tasks.foreground import is_chat_root
from app.application.tasks.materials import AttachmentSelection
from app.application.tasks.models import TaskRun, TaskState
from app.schemas.attachments import ATTACHMENT_MAX_COUNT


def can_amend(run: TaskRun) -> bool:
    """仅当前台会话任务还可接收主动补充时向客户端提供该动作。"""
    return (is_chat_root(run) and run.question is None
            and run.state in {TaskState.QUEUED, TaskState.RUNNING, TaskState.WAITING_INPUT}
            and run.reason not in {"waiting_for_uploads", "waiting_for_manual_publication", "tool_result_unknown",
                                   "web_review_required"})


def require_input_target(run: TaskRun, *, round_number: int, revision: int | None,
                         question_step_ref: str | None) -> None:
    """追问绑定原问题修订；主动补充绑定执行轮，正常进度更新不使输入过期。"""
    if run.round.number != round_number:
        raise TaskConflict("task_question_changed" if question_step_ref else "task_foreground_changed")
    if question_step_ref is None:
        if revision is not None or not can_amend(run):
            raise TaskConflict("task_foreground_changed")
    elif (run.revision != revision or run.state is not TaskState.WAITING_INPUT
          or run.question_step_ref != question_step_ref or run.question is None or run.reason != "user_input"):
        raise TaskConflict("task_question_changed")


def input_materials(metadata: dict[str, JsonValue], additions: tuple[str, ...], *,
                    run: TaskRun, selected: str | None, answer: str, now: datetime) -> dict[str, JsonValue]:
    """同一任务维持原附件序号，按提交顺序追加原件。成员和会话归属在写事务中核验。"""
    metadata = resolve_reading(run, metadata, selected, answer, now)
    if not additions:
        return metadata
    policy = agent_policy(metadata)
    if policy is not None and not policy.allows_tool("attachment.read"):
        raise TaskConflict("agent_attachment_denied")
    try:
        files = AttachmentSelection.read(metadata)
    except ValueError as error:
        raise TaskConflict("attachment_selection_invalid") from error
    if files.approved:
        raise TaskConflict("attachment_selection_invalid")
    refs = tuple(dict.fromkeys((*files.offered, *additions)))
    if len(refs) > ATTACHMENT_MAX_COUNT:
        raise TaskConflict("attachment_selection_limit")
    if files.recent:
        files = files.confirmed(())
    return replace(files, offered=refs).store(metadata)
