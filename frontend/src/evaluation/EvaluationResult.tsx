/** 题目与评阅共用状态和原因说明，展开后可核对原始代码。 */
const resultStatuses: Record<string, string> = {
  sufficient: '证据足以回答', insufficient_evidence: '证据不足', disambiguation_required: '需要确认所指资料',
  conflicting_evidence: '资料之间有冲突', policy_blocked: '使用规则阻止回答', unavailable: '当前无法查询资料'
};

const retrievalStatuses: Record<string, string> = {
  ...resultStatuses,
  sufficient: '已找到可核对的相关资料',
  insufficient_evidence: '没有可接受的相关资料'
};

const resultReasons: Record<string, string> = {
  acceptable_evidence_bundle: '已找到可引用的证据', exact_identifier_not_found: '未找到指定编号',
  retrieval_budget_exhausted: '检索次数已用尽', required_relations_limit_exceeded: '所需资料关系超出限制',
  packing_budget_exhausted: '回答所需证据超出容量', no_acceptable_evidence_bundle: '没有可用于回答的证据',
  authorized_identifier_ambiguous: '可访问的同名资料不止一份', source_conflict_unresolved: '资料冲突尚未解决',
  freshness_policy_blocked: '资料时效不符合要求', use_context_policy_blocked: '当前用途不允许使用资料',
  query_too_long: '问题文字过长', space_unconfigured: '知识空间尚未配置',
  space_mapping_not_unique: '问题对应多个知识空间', access_state_unavailable: '当前访问权限无法核对',
  snapshot_unavailable: '知识版本暂不可读取', resource_saturated: '查询资源已满',
  retrieval_unavailable: '知识检索服务暂不可用',
  deadline_exhausted: '查询超过时间限制', knowledge_version_changed: '查询期间知识版本已切换',
  integrity_failed: '知识数据完整性检查失败'
};

const retrievalReasons: Record<string, string> = {
  ...resultReasons,
  acceptable_evidence_bundle: '相关资料已通过检索与授权检查',
  no_acceptable_evidence_bundle: '没有通过检索与授权检查的资料'
};

export function EvaluationResult({ title, status, reason, retrieval = false }: {
  title: string; status: string | null; reason: string | null; retrieval?: boolean;
}) {
  const statuses = retrieval ? retrievalStatuses : resultStatuses;
  const reasons = retrieval ? retrievalReasons : resultReasons;
  const outcome = status === null ? '暂无结果' : Object.hasOwn(statuses, status) ? statuses[status] : '未知状态';
  const explanation = reason === null ? null : Object.hasOwn(reasons, reason) ? reasons[reason] : '原因待核对';
  const explained = status === 'sufficient' && reason === 'acceptable_evidence_bundle';
  return <details className="evaluation-result">
    <summary className="disclosure-trigger"><strong>{title}</strong>　{outcome}{!explained && explanation && ' · ' + explanation}</summary>
    {explained && <p>{explanation}</p>}
    <p className="reference">状态码 <code>{status ?? '无'}</code> · 原因码 <code>{reason ?? '无'}</code></p>
  </details>;
}
