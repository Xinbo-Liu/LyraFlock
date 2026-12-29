/** 进度来自受理、当前轮安全事件与正文流；状态不进入回答正文。 */
import type { TaskProgress, TaskRound, TaskSummary } from '../api/client';
import { taskReason, taskStatusParts, waitingForUpload } from './taskStatus';
import { formatProjectTime } from '../shared/projectTime';
import { Icon } from '../shared/Icon';

type ProgressTask = Pick<TaskSummary, 'state' | 'reason_code' | 'round_number'>
  & Pick<Partial<TaskRound>, 'question_answer' | 'control_decision'>;
export function TaskProgressStatus({ task, event, roundNumber, generating = false, hasContent = false, resultPending = false,
  submitting = false, unavailable = false, expandReason = false }: {
  task?: ProgressTask | null; event?: TaskProgress['events'][number] | null; roundNumber?: number;
  generating?: boolean; hasContent?: boolean; resultPending?: boolean; submitting?: boolean; unavailable?: boolean; expandReason?: boolean;
}) {
  const recovering = task?.reason_code === 'transient_recovery';
  const running = task?.state === 'running' && !recovering;
  const currentEvent = running && event?.round_number === task.round_number ? event : null;
  const waitingForFiles = waitingForUpload(task);
  const draftActive = generating && !waitingForFiles && (!task || running || task.state === 'queued');
  const status = task && taskStatusParts(task);
  const reason = !submitting && status?.reason;
  let label = status?.label ?? '正在读取任务状态';
  if (reason && !expandReason) label += '：' + reason;
  let detail = '';
  if (submitting) label = '正在提交消息';
  else if (!task && (unavailable || resultPending)) label = unavailable ? '任务状态暂不可读取' : '正在读取任务结果…';
  else if (unavailable) detail = ' · 回答暂不可读取';
  else if (resultPending) detail = ' · 正在读取任务结果…';
  else if (task?.question_answer) detail = ' · 该追问已回答';
  else if (currentEvent?.state === 'unknown') detail = ' · 调用结果尚待确认';
  else if (currentEvent?.kind === 'validation' && currentEvent.state === 'dispatched') detail = ' · 正在核验回答';
  else if (draftActive) detail = hasContent ? ' · 已收到正文，继续处理' : ' · 等待正文';
  const active = !unavailable && !waitingForFiles && (submitting || draftActive || resultPending || !task
    || task.state === 'queued' || task.state === 'running');
  const complete = task?.state === 'completed' && !active && !unavailable;
  const decision = task?.control_decision;
  const ended = task?.state === 'cancelled' && decision
    && ['user_cancelled', 'task_superseded'].includes(decision.kind) ? decision : null;
  return <div className={`task-progress${active ? ' is-active' : ''}${complete ? ' is-complete' : ''}`}
    data-state={task?.state} data-recovering={expandReason && recovering || undefined} data-unavailable={unavailable || undefined} role="status" aria-live="polite" aria-atomic="true">
    <span className="task-progress-mark" aria-hidden="true">{complete && <Icon name="check" />}</span>
    <span>
      {roundNumber !== undefined && <><span className="task-progress-round">第 {roundNumber} 轮</span>{' · '}</>}{label}
      {expandReason && reason && <><span className="visually-hidden">：</span><strong className="task-reason">{reason}</strong></>}
      {detail && <span className="progress-detail">{expandReason && recovering ? detail.replace(/^ · /, '') : detail}</span>}
      {ended && <><br /><small>结束于 {formatProjectTime(ended.at, { precision: 'second' })}
        {ended.previous_reason_code && ` · 结束前：${taskReason(ended.previous_reason_code)}`}</small></>}
    </span>
  </div>;
}
