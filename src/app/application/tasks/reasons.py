"""任务列表、进度与详情共用的公开原因；内部异常正文不进入用户接口。"""

import re

from agent_contracts.tasks.models import TASK_DELIVERY_GAPS, TASK_READ_FAILURE_REASONS_V1

TASK_RECOVERY_REASONS = frozenset({
    "authorization_timeout", "reauthorization_unavailable",
}) | (TASK_READ_FAILURE_REASONS_V1 - {"knowledge_integrity_failed"})

_PUBLIC_REASONS = frozenset({
    *TASK_RECOVERY_REASONS, *TASK_DELIVERY_GAPS, "user_input", "transient_recovery",
    "authorization_revoked", "deadline_exhausted", "model_calls_exhausted", "tool_calls_exhausted",
    "delegations_exhausted", "active_children_exhausted", "model_not_dispatched", "model_result_unknown",
    "model_response_invalid", "web_review_required",
    "tool_result_unknown", "result_unknown", "model_input_too_large", "runtime_blocked", "execution_failed",
    "repeated_invalid_output", "repeated_invalid_tool_arguments", "model_configuration_unavailable",
    "repeated_tool_unavailable", "knowledge_version_unavailable", "waiting_for_uploads",
    "waiting_for_manual_publication", "upload_superseded", "upload_import_failed", "upload_access_revoked",
    "task_superseded", "round_amended", "user_cancelled", "task_foreground_unresolved",
    *TASK_READ_FAILURE_REASONS_V1,
})


def public_task_reason(reason: str | None) -> str | None:
    """将内部截止别名归一为公开原因，未登记文本映射为 runtime_blocked。"""
    if reason == "task_deadline_exhausted":
        return "deadline_exhausted"
    return reason if reason is None or reason in _PUBLIC_REASONS else "runtime_blocked"


def public_task_trace(value: object) -> str | None:
    """只公开可供运行诊断关联的原 trace 引用，不返回任意任务元数据。"""
    return value if isinstance(value, str) and re.fullmatch(r"trc_[A-Za-z0-9_-]{1,92}", value) else None
