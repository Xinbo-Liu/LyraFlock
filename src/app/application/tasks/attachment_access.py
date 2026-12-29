"""附件使用确认。目录只提供选件，补答受理后才为指定续轮开放原件。"""

from dataclasses import asdict
from datetime import datetime
from hashlib import sha256

from pydantic import JsonValue

from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.tasks.models import TASK_QUESTION_MAX_OPTIONS, TaskQuestionOption
from app.application.tasks.errors import TaskConflict
from app.application.tasks.materials import AttachmentSelection
from app.application.tasks.models import TaskQuestionOutcome, TaskRun

# 选项只存在于宿主生成的问题中。模型提出的普通问题不能借用此命名空间。
ATTACHMENT_DECISION = "file_access_"


def _choices(run: TaskRun) -> dict[str, tuple[str, ...]]:
    """绑定当前主体、请求、接收模型及实际内容版本；轮次与问题修订另由补答事务核对。"""
    files = run.attachments
    digests = dict(files.versions)
    refs = tuple(ref for ref in files.candidates if ref and len(digests.get(ref, "")) == 64)
    if not refs:
        return {}
    scope = dumps_canonical_json([
        run.owner.model_dump(), run.conversation_id, run.task_ref, run.input_digest,
        run.round.number, asdict(run.model_binding) if run.model_binding else None,
        [[ref, digests[ref]] for ref in refs],
    ])
    prefix = ATTACHMENT_DECISION + sha256(scope.encode()).hexdigest()[:24] + "_"
    return {prefix + "all": refs, **{prefix + str(i): (ref,) for i, ref in enumerate(refs, 1)},
            prefix + "deny": ()}


def reading_question(run: TaskRun, requested: str) -> TaskQuestionOutcome | None:
    """在首次读取前列出原件与处理范围；确认文本和选择身份均由服务端生成。"""
    choices = _choices(run)
    refs = next(iter(choices.values()), ())
    if requested not in refs:
        return None
    labels = {ref: name for item in run.attachments.catalog
              if isinstance(ref := item.get("attachment_ref"), str) and isinstance(name := item.get("filename"), str)}
    if any(not labels.get(ref) for ref in refs):
        return None
    names = [f"{i}. {labels[ref]}" for i, ref in enumerate(refs, 1)]
    options = []
    for key, files in choices.items():
        if not files:
            label = "本次不读取附件"
        elif key.endswith("_all"):
            label = "允许读取这份附件" if len(refs) == 1 else f"允许读取以上全部 {len(refs)} 份附件"
        elif len(refs) == 1 or len(refs) > TASK_QUESTION_MAX_OPTIONS - 2 and files[0] != requested:
            continue
        else:
            label = f"仅允许读取第 {refs.index(files[0]) + 1} 份附件"
        options.append(TaskQuestionOption(option_id=key, label=label))
    return TaskQuestionOutcome(
        question="允许在本次任务中读取哪些附件？所选内容可能交由当前识别服务和回答模型处理。"
                 "本次选择只对下一执行轮有效。\n\n" + "\n".join(names), options=tuple(options))


def reset_reading(run: TaskRun, metadata: dict[str, JsonValue]) -> dict[str, JsonValue]:
    """主动补充、继续或换轮后重新确认；旧正文和派生观察不送入新一轮。"""
    files = AttachmentSelection.read(metadata)
    return files.reset(run.round.number + 1).store(metadata) if files.approved else metadata


def resolve_reading(
    run: TaskRun, metadata: dict[str, JsonValue], selected: str | None, answer: str, now: datetime,
) -> dict[str, JsonValue]:
    """只消费原问题的明确选择。任何新修订都不自动继承之前的正文或派生观察。"""
    if not any(option.option_id.startswith(ATTACHMENT_DECISION) for option in run.question_options):
        return reset_reading(run, metadata)
    choices = _choices(run)
    option = next((item for item in run.question_options if item.option_id == selected), None)
    if selected is not None and (selected not in choices or option is None):
        raise TaskConflict("task_answer_option_invalid")
    permitted = choices.get(selected or "", ())
    if permitted and (now >= run.round.deadline_at or option is None or answer != option.label):
        raise TaskConflict("task_question_changed")
    return AttachmentSelection.read(metadata).confirmed(permitted).store(metadata)
