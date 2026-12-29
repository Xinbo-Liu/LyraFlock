/** 展示各阶段累计计量；无资料操作成功时只呈现身份核验摘要。 */
const phases = [
  ['identity', '身份检查'], ['selection', '选件与目录核验'], ['dependency', '检索依赖核验'],
  ['full_guard', '文档分析授权'], ['policy_page', '权限分页'],
  ['connection', '新建知识库连接'], ['connection_reuse', '复用知识库连接'], ['body_read', '正文读取']
] as const;

export function AuthorizationMetrics({ metrics, state }: { metrics: Record<string, number>; state?: string | null }) {
  const simple = state === 'completed' && phases.slice(1).every(([key]) => metrics[`${key}_count`] === 0);
  if (simple) return <p>身份检查 {metrics.identity_count} 次 · 本次无资料操作
    {metrics.attempt_count > 0 && ` · 自动授权恢复 ${metrics.attempt_count} 次`}（计量口径 2）</p>;
  function duration(key: string) {
    const count = metrics[`${key}_count`], elapsed = metrics[`${key}_ms`];
    if (count > 0 && elapsed < 1) return '<1 ms';
    return `${Number(elapsed.toFixed(3))} ms`;
  }
  return <details><summary className="disclosure-trigger">读取与核权计量</summary>
    <p>计量口径 2：累计纳秒后统一换算。
      自动授权恢复 {metrics.attempt_count} 次（与用户手动继续轮次分别计量）</p>
    <table><thead><tr><th>阶段</th><th>次数</th><th>耗时</th></tr></thead><tbody>
      {phases.map(([key, label]) => <tr key={key}><td>{label}</td>
        <td>{metrics[`${key}_count`]}</td><td>{duration(key)}</td></tr>)}
    </tbody></table>
    <p>文档分析授权涉及 {metrics.material_count} 个材料项，按各冻结授权分别计数。各阶段耗时可能重叠，不相加为总耗时。</p>
  </details>;
}
