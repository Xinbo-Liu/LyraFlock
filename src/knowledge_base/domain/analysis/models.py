"""知识分析边界的读取失败语义，不从诊断文本猜测永久撤销。"""

from agent_contracts.knowledge.analysis import KnowledgeAnalysisFailure, KnowledgeAnalysisFailureCode
from agent_contracts.knowledge.query_result import KnowledgeResultReason
from knowledge_base.domain.query.models import KnowledgeQueryFailure


def analysis_query_failure_v1(error: KnowledgeQueryFailure) -> KnowledgeAnalysisFailure:
    """当前授权拒绝、环境暂不可用、截止和完整性分别传递。"""
    if error.reason is KnowledgeResultReason.DEADLINE_EXHAUSTED:
        code = KnowledgeAnalysisFailureCode.DEADLINE_EXHAUSTED
    elif error.reason in {
        KnowledgeResultReason.SPACE_UNCONFIGURED,
        KnowledgeResultReason.ACCESS_STATE_UNAVAILABLE,
        KnowledgeResultReason.RESOURCE_SATURATED,
        KnowledgeResultReason.ACTIVE_VERSION_MISSING,
    }:
        code = KnowledgeAnalysisFailureCode.UNAVAILABLE
    elif error.reason in {
        KnowledgeResultReason.SNAPSHOT_UNAVAILABLE,
        KnowledgeResultReason.FRESHNESS_POLICY_BLOCKED,
        KnowledgeResultReason.USE_CONTEXT_POLICY_BLOCKED,
    }:
        code = KnowledgeAnalysisFailureCode.PERMISSION_DENIED
    else:
        code = KnowledgeAnalysisFailureCode.INTEGRITY_FAILED
    return KnowledgeAnalysisFailure(code)
