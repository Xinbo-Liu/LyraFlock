/** 聊天中的业务活动沿用同轮步骤身份。展开后显示对象、结果及实际覆盖范围。 */
import { useId, useState, type ReactNode } from 'react';
import { Icon } from '../shared/Icon';
import type { TaskHistoryEvents } from '../api/client';
import { formatProjectTime } from '../shared/projectTime';
import { taskReason } from './taskStatus';
import { readingRange, taskEventName, taskEventOutcome } from './taskEvents';


export function TaskActivities({ page, busy, updates, loadMore, refresh, error, activeRound = true, children }: {
  page: TaskHistoryEvents | null; activeRound?: boolean; busy: boolean; updates: boolean; error: string;
  loadMore: () => Promise<void>; refresh: () => void; children?: ReactNode;
}) {
  const [open, setOpen] = useState(false);
  const panelId = useId();
  const items = (page?.items ?? []).filter(event => event.activity);
  const hasSteps = Boolean(page && !error && (items.length > 0 || page.next_before_sequence || updates));
  if (!hasSteps && !error && !children) return null;
  const round = page ? `第 ${page.round_number} 轮` : '';
  const label = `${round}处理步骤`;
  const toggleLabel = open ? '收起步骤' : '查看步骤';
  return <div className="task-activities" role={hasSteps ? 'region' : undefined} aria-label={hasSteps ? '处理过程' : undefined}>
    <div className="task-activity-heading">
      {children}
      {hasSteps && <button type="button" className="control control--quiet task-activity-toggle"
        aria-expanded={open} aria-controls={panelId} aria-label={label + '，' + toggleLabel} title={toggleLabel}
        onClick={() => setOpen(value => !value)}>
        <Icon name="steps" /><span className="task-activity-summary">
          <span className="visually-hidden">{round}</span>处理步骤</span><Icon name="expand" />
      </button>}
    </div>
    {error && <p className="task-activity-error" role="alert">{error} <button className="control" type="button"
      onClick={refresh}>重新读取处理过程</button></p>}
    {hasSteps && <div className="task-activity-panel" id={panelId} hidden={!open}>
      {open && <>
        {updates && <p>有新的处理进展。<button className="control" onClick={refresh}>刷新处理过程</button></p>}
        {page?.next_before_sequence && <button className="control" disabled={busy}
          onClick={() => void loadMore()}>加载更早步骤</button>}
        <ol className="task-activity-list">{items.map(event => <li key={event.sequence}
          value={event.sequence} data-sequence={event.sequence} data-parent-sequence={event.parent_sequence ?? undefined}>
          <div className="task-activity-step"><span>{taskEventName(event)}</span>{' '}<span className="task-activity-outcome">{taskEventOutcome(event, activeRound)}</span></div>
          {event.attachment_number != null && <p>本轮附件 {event.attachment_number}
            {event.attachment_filename && ` · ${event.attachment_filename}`}</p>}
          {event.reason_code && <p>{taskReason(event.reason_code)}</p>}
          {(event.reading_coverage ?? []).map((coverage, index) => <p key={index}>
            {readingRange(coverage, event)}
            {(coverage.start_unit > 0 || coverage.start_character > 0 || !coverage.reached_end) && '本次覆盖部分内容。'}
            {!!coverage.unreadable_units?.length && `有 ${coverage.unreadable_units.length} 处无法读取。`}
          </p>)}
          <small>步骤 {event.sequence}
            {event.parent_sequence != null && ` · 所属协作步骤 ${event.parent_sequence}`}
            {' · '}<time dateTime={event.created_at}>{formatProjectTime(event.created_at, { precision: 'second' })}</time>
          </small>
        </li>)}</ol>
      </>}
    </div>}
  </div>;
}
