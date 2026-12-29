"""宿主日志使用首次派发步骤标识归并同一子任务的所有尝试。"""

from agent_runtime.state import RuntimeJob


def delegation_anchor_ref(job: RuntimeJob) -> str | None:
    """返回创建子任务的首次委派步骤，根任务没有父步骤。"""
    return None if job.created_by_call_ref is None else job.created_by_call_ref + "_1"
