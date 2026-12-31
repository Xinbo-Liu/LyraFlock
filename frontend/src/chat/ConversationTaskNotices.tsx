/** 原消息承载任务操作；消息窗口未覆盖任务时，保留状态与恢复入口。 */
import { useEffect, useRef, useState } from 'react';
import type { BusinessWorkbenchApiClient, ConversationMessage, ConversationTaskControl, TaskProgress } from '../api/client';
import { TaskControls, type TaskControlTarget } from '../tasks/TaskControls';
import { taskError, taskIsActive, taskStatus } from '../tasks/taskStatus';
import { subscribeTaskRoundReads } from '../tasks/taskRoundReads';

export function ConversationTaskNotices({ client, conversationId, control, messages, visible, retryRequested,
  onSelectHistory, onChanged, onAccepted }: {
  client: BusinessWorkbenchApiClient; conversationId: string; control?: ConversationTaskControl;
  messages: readonly ConversationMessage[]; visible: boolean; retryRequested: boolean;
  onSelectHistory: (task: TaskControlTarget) => void; onChanged: () => void; onAccepted: () => void;
}) {
  const original = control?.current_task;
  const taskRef = original?.task_ref, generation = client.sessionGeneration;
  const binding = JSON.stringify([generation, conversationId, taskRef]);
  const [refresh, setRefresh] = useState(0);
  const [view, setView] = useState<{ client: BusinessWorkbenchApiClient; binding: string;
    progress: TaskProgress | null; error: string }>({ client, binding, progress: null, error: '' });
  const latest = useRef({ original, onChanged }); latest.current = { original, onChanged };
  useEffect(() => {
    let active = true;
    let observed = JSON.stringify([latest.current.original?.state, latest.current.original?.round_number]);
    const clear = (error = '') => setView({ client, binding, progress: null, error });
    const valid = () => active && visible && !document.hidden && generation === client.sessionGeneration;
    const receive = (progress: TaskProgress | null, reason?: unknown) => {
      if (!valid()) return;
      if (reason || !progress || progress.task_ref !== taskRef || progress.conversation_id !== conversationId) {
        clear(taskError(reason)); return;
      }
      setView({ client, binding, progress, error: '' });
      const state = JSON.stringify([progress.state, progress.round_number]);
      if (observed !== state) { observed = state; latest.current.onChanged(); }
    };
    const reads = subscribeTaskRoundReads(client, () => ({ taskRef, conversationId }), (accountChanged, refreshing) => {
      if (accountChanged) {
        active = false; setView({ client, binding: '', progress: null, error: '' }); return;
      }
      if (!refreshing) clear();
      if (valid() && taskRef) reads.watchProgress(taskRef, receive, refreshing ? Date.now() + 1 : 0);
    });
    clear();
    if (valid() && taskRef) reads.watchProgress(taskRef, receive, refresh ? Date.now() + 1 : 0);
    return () => { active = false; reads.dispose(); };
  }, [client, generation, binding, conversationId, taskRef, visible, refresh]);
  const current = visible && !document.hidden && view.client === client && view.binding === binding;
  const progress = current ? view.progress : null;
  const roundNumber = progress?.round_number ?? original?.round_number;
  const hasTaskMessage = Boolean(taskRef && messages.some(message => !message.reply_to_question && message.display?.cards?.some(card =>
    card.task_ref === taskRef && card.task_round_number
    && (card.task_round_number === roundNumber || message.message_id === progress?.latest_message_id))));
  const task = original && progress ? { ...original, ...progress,
    reason_code: progress.reason_code ?? (progress.requires_input ? 'user_input' : null) } : null;
  const canRetry = task && original?.state === task.state && original.round_number === task.round_number
    && original.actions?.includes('retry');
  return <section className="conversation-task-notices" aria-label="任务提示">
    {current && control?.unavailable && <p role="status">部分历史任务的资料权限暂时无法核实，请刷新会话后核对。</p>}
    {current && (control?.unresolved_tasks?.length ?? 0) > 0 && <div className="notice">
      <p>历史任务的受理顺序尚待核对。选择一个目标后，可以按输入框确认的范围开始新任务。</p>
      {control?.unresolved_tasks?.map(item => <button className="control" key={item.task_ref}
        onClick={() => onSelectHistory({ ...item, conversation_id: conversationId })}>选择目标：{item.goal}</button>)}
    </div>}
    {!hasTaskMessage && original && !task && <p role={current && view.error ? 'alert' : 'status'}>
      {current && view.error ? view.error : '正在核对任务状态…'}</p>}
    {!hasTaskMessage && current && view.error && <div className="action-row"><button className="control"
      onClick={() => setRefresh(value => value + 1)}>重新读取任务状态</button></div>}
    {!hasTaskMessage && task && <>
      {taskIsActive(task.state) && <p>{retryRequested && <><strong>{task.goal}</strong> · </>}{taskStatus(task)}</p>}
      <TaskControls client={client} conversationId={conversationId} task={task} visible={visible}
        canRetry={Boolean(canRetry)} onAccepted={onAccepted} />
    </>}
    {retryRequested && <p role="status">{task
      ? task.reason_code === 'web_review_required' ? '请在原任务中处理网页检索授权，或结束任务。'
        : canRetry ? '请核对任务状态，再选择“重试此任务”。'
        : task.reason_code === 'user_input' ? '请在原追问中补充回答，或另问一个问题。'
        : taskIsActive(task.state) ? '任务正在处理，可以等待完成或先停止任务。' : '可以从原消息选择“编辑后重新发送”。'
      : original ? '任务状态核对后可继续操作。' : control?.unresolved_tasks?.length ? '请先选择要处理的任务。'
        : '已结束任务可以从原消息选择“编辑后重新发送”。'}</p>}
  </section>;
}
