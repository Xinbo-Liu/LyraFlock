/** 展示原轮次冻结预算和安全步骤；历史轮只读，计量缺失与真实零值分别呈现。 */
import { reasoningLabels } from '../shared/reasoning';
import { memo } from 'react';
import type { TaskHistory, TaskHistoryEvents, TaskSummary } from '../api/client';
import { formatProjectTime } from '../shared/projectTime';
import { taskReason, taskStatus } from './taskStatus';
import { readingRange, taskEventName, taskEventOutcome } from './taskEvents';

type Consumption = NonNullable<TaskHistory['total_usage']>;
function tokenCount(usage: Consumption, direction: 'input' | 'output', includeCoverage = true) {
  const reported = usage.token_usage?.[`${direction}_reported_calls`] ?? 0;
  if (!reported) return usage.model_calls ? '未报告' : '尚无调用';
  const value = (usage.token_usage?.[`${direction}_tokens`] ?? 0).toLocaleString('zh-CN');
  return includeCoverage && reported < (usage.model_calls ?? 0) ? `${value}（已报告 ${reported}/${usage.model_calls} 次）` : value;
}

function tokens(usage: Consumption) {
  return `输入 token ${tokenCount(usage, 'input')} · 输出 token ${tokenCount(usage, 'output')}`;
}

export function TaskRoundSelector({ history, currentRound, selected, onSelect, busy, loadMore, revoked = false }: {
  history: TaskHistory | null; selected: number | undefined; onSelect: (round: number | undefined) => void;
  currentRound: number; busy: boolean; loadMore: () => Promise<void>; revoked?: boolean;
}) {
  if (currentRound <= 1 && (selected === undefined || selected === currentRound)) return null;
  const items = history?.items ?? [];
  return <div className="task-round-selector" role="group" aria-label="执行轮次">
    <label><span>查看轮次</span><select className="field-control" aria-label="查看轮次" value={selected ?? ''}
      onChange={event => onSelect(event.target.value ? Number(event.target.value) : undefined)}>
      <option value="">跟随最新轮（第 {currentRound} 轮）</option>
      {selected !== undefined && !items.some(item => item.round_number === selected) &&
        <option value={selected}>第 {selected} 轮 · {revoked ? '授权已撤销' : '目录尚未加载'}</option>}
      {items.map(item => <option key={item.round_number} value={item.round_number}>
        第 {item.round_number} 轮{item.round_number !== selected && ` · ${revoked ? '授权已撤销' : taskStatus(item)}`}</option>)}
    </select></label>
    {history?.next_before_round && <button className="control" disabled={busy} onClick={() => void loadMore()}>加载更早轮次</button>}
  </div>;
}

function UsageMetrics({ usage, limits }: { usage: Consumption; limits?: TaskHistory['items'][number]['limits'] }) {
  const reported = usage.token_usage?.input_reported_calls ?? 0;
  const sharedCoverage = reported > 0 && reported === usage.token_usage?.output_reported_calls && reported < (usage.model_calls ?? 0);
  return <>
    <dl className="task-metrics">
      <div><dt>模型调用</dt><dd>{usage.model_calls ?? 0}{limits?.model_calls != null && ` / ${limits.model_calls}`} 次</dd></div>
      <div><dt>工具调用</dt><dd>{usage.tool_calls ?? 0}{limits?.tool_calls != null && ` / ${limits.tool_calls}`} 次</dd></div>
      <div><dt>输入 token</dt><dd>{tokenCount(usage, 'input', !sharedCoverage)}</dd></div>
      <div><dt>输出 token</dt><dd>{tokenCount(usage, 'output', !sharedCoverage)}</dd></div>
    </dl>
    {sharedCoverage && <p className="task-usage-coverage">共 {usage.model_calls} 次模型调用，输入和输出 token 各有 {reported} 次报告。</p>}
  </>;
}

export function TaskRunDetails({ history, number, profile, error }: {
  history: TaskHistory | null; number: number; profile: TaskSummary['model_profile']; error: string;
}) {
  const round = history?.items.find(item => item.round_number === number);
  return <div className="task-run-data">
    {round ? <section aria-label="本轮预算与消耗">
      <h4>第 {number} 轮用量</h4>
      <UsageMetrics usage={round.usage} limits={round.limits} />
      <dl className="task-metrics">
        <div><dt>已记录用时</dt><dd>{Math.max(0, (Date.parse(round.updated_at) - Date.parse(round.started_at)) / 1000).toFixed(1)} 秒</dd></div>
        <div><dt>单轮时限</dt><dd>{round.timeout_seconds / 60} 分钟</dd></div>
        <div className="task-deadline"><dt>实际截止</dt><dd>{formatProjectTime(round.deadline_at, { precision: 'second' })}</dd></div>
      </dl>
    </section> : !error && <p className="muted">{history ? `第 ${number} 轮的用量尚未载入。` : '正在读取轮次用量…'}</p>}
    {history && (history.current_round > 1 || (!round && history.total_usage)) && <section aria-label="跨轮累计">
      <h4>截至第 {history.current_round} 轮累计</h4>
      {history.total_usage ? <UsageMetrics usage={history.total_usage} /> : <p className="muted">跨轮累计计量未采集</p>}
    </section>}
    {profile && <section className="task-model-profile">
      <h4>本任务模型配置</h4>
      <dl className="task-metrics">
        <div><dt>思考档位</dt><dd>{profile.generation ? reasoningLabels[profile.generation.mode] : '静态配置'}</dd></div>
        {profile.revision != null && <div><dt>配置修订</dt><dd>{profile.revision}</dd></div>}
        <div><dt>单次调用预算</dt><dd>{profile.timeout_seconds} 秒</dd></div>
      </dl>
      {profile.generation && <details className="task-generation"><summary>生成参数</summary>
        <dl className="task-metrics">{Object.entries(profile.generation)
          .filter(([name]) => name !== 'mode' && name !== 'timeout_seconds')
          .map(([name, value]) => <div key={name}><dt>{name}</dt><dd>{String(value)}</dd></div>)}</dl>
        <p className="muted">总输出预算包含思考与正文。</p>
      </details>}
    </section>}
  </div>;
}

const rejectionIssueNames: Record<string, string> = {
  quantity_citation_missing: '数量陈述缺少行内引用',
  quantity_evidence_missing: '引用范围内缺少对应数量依据',
  quantity_scope_mismatch: '指标、主体或期间与所引原段不一致',
  quantity_value_mismatch: '数值、单位或方向与所引原段不一致',
  quantity_heading_mismatch: '标题限定与所引原段不一致',
  quantity_unsupported: '数量陈述尚无匹配依据',
  citation_conflict: '引用定义或来源身份冲突',
  answer_body_missing: '声明已完成，但本次没有回答正文',
  prepare_required: '尚未声明回答依据'
};

const ExecutionEvent = memo(function ExecutionEvent({ event, activeRound }: {
  event: TaskHistoryEvents['items'][number]; activeRound: boolean;
}) {
  return <li value={event.sequence}
    data-sequence={event.sequence} data-parent-sequence={event.parent_sequence ?? undefined}>
    <div className="task-event-heading"><strong>{taskEventName(event)}</strong>
      <span className="task-activity-outcome" data-pending={event.state === 'unknown' || (event.state === 'dispatched' && !activeRound) || undefined}>
        {taskEventOutcome(event, activeRound)}</span></div>
    {event.attachment_number != null && <p>附件 {event.attachment_number}{event.attachment_filename && ` · ${event.attachment_filename}`}</p>}
    {event.tool_ref && <code>{event.tool_ref}</code>}
    <small>步骤 {event.sequence}{event.parent_sequence != null && ` · 所属协作步骤 ${event.parent_sequence}`}
      {' · '}{formatProjectTime(event.created_at, { precision: 'second' })}{event.state === 'completed' && event.completed_at
      && ` · 记录时长 ${Math.max(0, Date.parse(event.completed_at) - Date.parse(event.created_at)) || '<1'} ms`}</small>
    {event.rejection_category && <p>拒绝类别：{event.rejection_category}
      {event.rejection_count != null && ` · 相同问题连续退回 ${event.rejection_count} 次`}
      {(event.issues ?? []).map((issue, index) => <span key={index}> · {issue.field}{issue.index == null ? '' : `[${issue.index}]`}：{rejectionIssueNames[issue.code] ?? issue.code}{issue.rule_id && `（${issue.rule_id}）`}</span>)}</p>}
    {event.reason_code && <p>{taskReason(event.reason_code)}</p>}
    {event.reading_coverage?.map((range, index) => <p key={index}>
      {readingRange(range, event)}
    </p>)}
    {((event.model_calls ?? 0) > 0 || event.kind === 'model') && <p>{event.kind !== 'model' && `内部模型 ${event.model_calls} 次 · `}
      {tokens({ model_calls: Math.max(event.model_calls ?? 0, Number(event.kind === 'model')),
        tool_calls: 0, delegation_tasks: 0, token_usage: event.token_usage })}</p>}
  </li>;
});

export function TaskExecutionHistory({ page, activeRound, busy, updates, loadMore, refresh }: {
  page: TaskHistoryEvents | null; activeRound: boolean; busy: boolean; updates: boolean;
  loadMore: () => Promise<void>; refresh: () => void;
}) {
  if (!page) return <p role="status">正在读取本轮执行记录…</p>;
  if (!page.items.length && !page.next_before_sequence && !updates) return <p>本轮尚无执行记录。</p>;
  return <div className="task-run-log">
    <p>第 {page.round_number} 轮 · 已加载 {page.items.length} 条执行记录</p>
    {updates && <p>有新的执行进展。<button className="control" onClick={refresh}>刷新执行记录</button></p>}
    {page.next_before_sequence && <button className="control" disabled={busy} onClick={() => void loadMore()}>加载更早记录</button>}
    <ol>{page.items.map(event => <ExecutionEvent key={event.sequence} event={event} activeRound={activeRound} />)}</ol>
  </div>;
}
