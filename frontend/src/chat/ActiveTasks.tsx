/** 活动任务按会话读取安全摘要。单项操作复用任务卡的修订、幂等和回执核对。 */
import { useEffect, useId, useRef, useState } from 'react';
import type { BusinessWorkbenchApiClient, TaskSummary } from '../api/client';
import { AgentMark } from '../shared/AgentMark';
import { Icon } from '../shared/Icon';
import { WORKBENCH_CHANGES_CHANNEL, type WorkbenchChange } from '../shared/workbenchChanges';
import { useTaskActions } from '../tasks/TaskControls';
import { taskError, taskStatus } from '../tasks/taskStatus';
import './ActiveTasks.css';

type Props = {
  client: BusinessWorkbenchApiClient; conversationId: string; limit: number; accountLimit: number;
  disabled: boolean; length: number; retryRequested: boolean;
  onAmend: (task: TaskSummary) => void; onShow: (task: TaskSummary) => void;
  onOpen: (taskRef?: string) => void; onAccepted: () => void;
};
type Row = Pick<Props, 'client' | 'disabled' | 'onAmend' | 'onShow' | 'onOpen' | 'onAccepted'> & { task: TaskSummary };

function ActiveRow({ client, task, disabled, onShow, onAmend, onOpen, onAccepted }: Row) {
  const { cancel, retry, notice } = useTaskActions({ client, task, taskRef: task.task_ref,
    visible: true, conversationId: task.conversation_id, onAccepted, canRetry: task.parallel === true });
  const more = useId();
  const question = task.reason_code === 'user_input';
  const reviewing = task.reason_code === 'web_review_required';
  const canAmend = task.parallel && !question && !reviewing && !['waiting_for_uploads', 'waiting_for_manual_publication'].includes(task.reason_code ?? '');
  const amend = canAmend && <button className="control" disabled={disabled} onClick={() => onAmend(task)}>补充资料</button>;
  return <li>
    <button className="parallel-target" onClick={() => onShow(task)}>
      {task.agent && <AgentMark index={task.agent.icon} />}
      <span><strong>{task.goal}</strong><small>{task.agent?.name ?? '通用助手'} · 第 {task.round_number} 轮 <span>{taskStatus(task)}</span></small></span>
    </button>
    <div className="parallel-actions">
      {question && <button className="control control--primary" onClick={() => onShow(task)}>前往补答</button>}
      {reviewing && <button className="control control--primary" onClick={() => onShow(task)}>处理网页检索</button>}
      {retry || amend}
      <button type="button" className="control control--quiet control--icon" popoverTarget={more}
        aria-label={'更多任务操作 · ' + task.goal} title="更多任务操作"><Icon name="more" /></button>
      <div id={more} className="action-popover parallel-menu" popover="auto" role="group" aria-label={task.goal}
        onClick={event => { if ((event.target as Element).closest('button')) event.currentTarget.hidePopover?.(); }}>
        <button className="control control--quiet" onClick={() => onOpen(task.task_ref)}>详情</button>
        {retry && amend}
        {cancel}
      </div>
    </div>
    {notice}
  </li>;
}

export function ActiveTasks(props: Props) {
  const { client, conversationId, length, limit, accountLimit, retryRequested } = props;
  const panelId = useId();
  const trigger = useRef<HTMLButtonElement>(null);
  const [items, setItems] = useState<TaskSummary[]>();
  const [error, setError] = useState('');
  const [open, setOpen] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const generation = client.sessionGeneration;
  const owner = useRef({ client, generation, conversationId });
  const current = owner.current.client === client && owner.current.generation === generation
    && owner.current.conversationId === conversationId;
  useEffect(() => {
    if (!current) { setOpen(false); setItems(undefined); setError(''); }
    owner.current = { client, generation, conversationId };
    const channel = new BroadcastChannel(WORKBENCH_CHANGES_CHANNEL);
    let active = true;
    let request: AbortController | undefined;
    let timer: ReturnType<typeof setTimeout> | undefined;
    function stop() { clearTimeout(timer); request?.abort(); }
    async function read() {
      stop();
      if (!active || document.hidden || generation !== client.sessionGeneration) return;
      const controller = new AbortController();
      request = controller;
      const valid = () => !controller.signal.aborted && active && generation === client.sessionGeneration;
      try {
        const page = await client.tasks(controller.signal, conversationId, undefined, true);
        if (!valid()) return;
        const rows = page.items.filter(item => item.conversation_id === conversationId);
        setItems(rows); setError('');
        if (rows.length) timer = setTimeout(() => void read(), 3500);
      } catch (reason) {
        if (valid()) { setItems(undefined); setError(taskError(reason)); }
      }
    }
    const visibility = () => { if (document.hidden) { stop(); setItems(undefined); } else void read(); };
    channel.onmessage = ({ data }: MessageEvent<WorkbenchChange>) => {
      if (data?.kind === 'tasks_changed' && data.account === client.sessionAccount &&
        (!data.conversationId || data.conversationId === conversationId)) void read();
    };
    document.addEventListener('visibilitychange', visibility);
    void read();
    return () => {
      active = false; stop(); channel.close(); document.removeEventListener('visibilitychange', visibility);
    };
  }, [client, generation, conversationId, length, refresh]);
  useEffect(() => { if (retryRequested) setOpen(true); }, [retryRequested]);
  if (!current) return null;
  const waiting = items?.filter(task => task.state === 'waiting_input').length ?? 0;
  const label = error ? '核对任务' : waiting ? `${waiting} 项待处理` : items?.length ? `任务 ${items.length}` : '任务';
  const collapse = () => setOpen(false);
  return <section className="parallel-activity" aria-label="本会话活动任务" onKeyDown={event => {
    if (open && event.key === 'Escape' && !(event.target as Element).closest('[popover], dialog')) {
      event.preventDefault(); collapse(); trigger.current?.focus();
    }
  }}>
    <button ref={trigger} type="button" className="control control--quiet parallel-count"
      aria-label={waiting ? `${label}，共 ${items?.length} 项活动任务` : label}
      aria-expanded={open} aria-controls={open ? panelId : undefined} onClick={() => {
        setOpen(!open); if (!open) setRefresh(value => value + 1);
      }}><Icon name="tasks" /><span className={waiting ? 'parallel-waiting' : undefined}>{label}</span><Icon name="right" /></button>
    {open && <div id={panelId} className="parallel-panel">
      {!items && !error && <small role="status">正在读取活动任务…</small>}
      <div>
        {items?.length === 0 && !error && <span>暂无活动任务</span>}
        {Boolean(items?.length) && <span>{items?.length} 项活动任务{waiting > 0 && `，${waiting} 项待处理`}</span>}
        <small>并行上限 · 会话 {limit} 项，账号 {accountLimit} 项</small>
        <button className="control control--quiet" onClick={() => setRefresh(value => value + 1)}>刷新</button>
        <button className="control control--quiet" onClick={() => props.onOpen()}>任务中心</button>
      </div>
      {error && <p role="alert">{error}</p>}
      <ul>{items?.map(task => <ActiveRow key={task.task_ref} {...props} task={task}
        onAmend={item => { collapse(); props.onAmend(item); }}
        onShow={item => { collapse(); props.onShow(item); }}
        onAccepted={() => { setRefresh(value => value + 1); props.onAccepted(); }}/>)}</ul>
    </div>}
  </section>;
}
