/** 原消息和任务详情共用停止与幂等重试，页面关闭只中断本处等待。 */
import { useEffect, useRef, useState } from 'react';
import { BusinessWorkbenchApiError, newMessageKey, type BusinessWorkbenchApiClient,
  type TaskContinue, type TaskSummary } from '../api/client';
import { publishWorkbenchChange } from '../shared/workbenchChanges';
import { Icon } from '../shared/Icon';
import { taskError, taskIsActive, taskNeedsPolling } from './taskStatus';
import { TaskWebCard } from './TaskWebCard';

export type TaskControlTarget = Pick<TaskSummary, 'task_ref' | 'conversation_id' | 'goal' | 'state'
  | 'revision' | 'round_number' | 'reason_code' | 'mcp' | 'branch' | 'web_enabled'>;

function readRetry(key: string): TaskContinue | null {
  try {
    const value = JSON.parse(sessionStorage.getItem(key) ?? 'null') as TaskContinue | null;
    return value && Number.isSafeInteger(value.round_number) && value.round_number > 0
      && (value.confirm_checked === undefined || typeof value.confirm_checked === 'boolean')
      && (!value.web_local_only || (!value.confirm_checked && typeof value.web_local_only.grant_ref === 'string'
        && Number.isSafeInteger(value.web_local_only.expected_web_revision)))
      && Number.isSafeInteger(value.expected_revision) && value.expected_revision > 0
      && /^idem_business_workbench_[0-9a-f]{32}$/u.test(value.idempotency_key_ref) ? value : null;
  } catch { return null; }
}

function VerifyRetry({ busy, task, detail, onVerified }: {
  busy: boolean; task: TaskControlTarget; detail: boolean; onVerified: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  return <>
    <button className={detail ? 'control control--primary' : 'control'} type="button" disabled={busy}
      aria-haspopup="dialog" onClick={() => dialog.current?.showModal()}>
      {detail && <Icon name="refresh" />}核实后重试</button>
    <dialog ref={dialog} className="confirmation-dialog" aria-label="核实工具执行结果">
      <h2>上次工具请求可能已经执行</h2>
      <p className="retry-goal">{task.goal} · 第 {task.round_number} 轮</p>
      <p>请先到对应服务核对执行记录。重试可能再次调用该工具。如果操作已完成或仍无法确认，请暂不重试。</p>
      <div className="toolbar">
        <button type="button" className="control control--primary" autoFocus onClick={() => dialog.current?.close()}>暂不重试</button>
        <button type="button" className="control" disabled={busy}
          onClick={() => { dialog.current?.close(); onVerified(); }}>已核实，可以重试</button>
      </div>
    </dialog>
  </>;
}

type ControlProps = {
  client: BusinessWorkbenchApiClient; conversationId: string; visible: boolean; canRetry?: boolean;
  onAgain?: (task: TaskControlTarget) => void; onAccepted?: (continuedRound?: number) => void;
};

export function useTaskActions({ client, conversationId, visible, canRetry = true, onAgain, onAccepted,
  task, taskRef, detail = false }: ControlProps & { task: TaskControlTarget | null; taskRef: string; detail?: boolean }) {
  const generation = client.sessionGeneration;
  const account = client.sessionAccount;
  const key = `lyraflock-task-retry:v1:${encodeURIComponent(account ?? '')}:${encodeURIComponent(taskRef)}`;
  const [state, setState] = useState(() => ({ client, generation, key, pending: readRetry(key), busy: false, error: '' }));
  const request = useRef<AbortController | null>(null);
  const scope = useRef({ client, generation, key, visible });
  scope.current = { client, generation, key, visible };
  const owned = state.client === client && state.generation === generation && state.key === key;
  useEffect(() => {
    setState(previous => ({ client, generation, key, pending: readRetry(key)
      ?? (previous.client === client && previous.generation === generation && previous.key === key ? previous.pending : null),
    busy: false, error: '' }));
    const stop = () => { request.current?.abort(); request.current = null; };
    const visibility = () => { if (document.hidden) { stop(); setState(value => ({ ...value, busy: false })); } };
    document.addEventListener('visibilitychange', visibility);
    return () => { stop(); document.removeEventListener('visibilitychange', visibility); };
  }, [client, generation, key, visible]);
  async function control(action: 'cancel' | 'continue', verified = false, local?: TaskContinue['web_local_only']) {
    if (!task || !owned || !visible || document.hidden || request.current || state.busy) return;
    const controller = new AbortController(); request.current = controller;
    const valid = () => !controller.signal.aborted && request.current === controller
      && client.sessionGeneration === generation && scope.current.client === client && scope.current.key === key
      && scope.current.generation === generation && scope.current.visible && !document.hidden;
    const change = () => publishWorkbenchChange({ kind: 'tasks_changed', account, conversationId, taskRef: task.task_ref });
    let retry = readRetry(key) ?? state.pending;
    let continuedRound: number | undefined;
    setState(value => ({ ...value, busy: true, error: '' }));
    try {
      if (action === 'continue') {
        retry ??= { expected_revision: task.revision, round_number: task.round_number,
          idempotency_key_ref: newMessageKey(), ...(local ? { web_local_only: local } : verified && { confirm_checked: true }) };
        try { sessionStorage.setItem(key, JSON.stringify(retry)); }
        catch {
          if (valid()) setState(value => ({ ...value,
            error: '无法保存重试请求，本次尚未发送。请恢复当前标签页的会话存储后重试。' }));
          return;
        }
        if (valid()) setState(value => ({ ...value, pending: retry }));
        const receipt = await client.controlTask(task.task_ref, 'continue', retry, controller.signal);
        if (!valid()) return;
        if (receipt.task_ref !== task.task_ref || receipt.previous_round_number !== retry.round_number
          || receipt.accepted_round_number !== retry.round_number + 1
          || receipt.accepted_revision !== retry.expected_revision + 1) throw new Error('重试回执身份不一致');
        if (readRetry(key)?.idempotency_key_ref === retry.idempotency_key_ref) sessionStorage.removeItem(key);
        continuedRound = receipt.accepted_round_number;
      } else {
        const stop = (revision: number) =>
          client.controlTask(task.task_ref, 'cancel', { expected_revision: revision }, controller.signal);
        try { await stop(task.revision); }
        catch (reason) {
          // 续租也推进修订。只在服务端明确拒绝旧修订时重读一次，不能停止新轮或代替用户结束待补答任务。
          if (!valid() || !taskNeedsPolling(task.state) || !(reason instanceof BusinessWorkbenchApiError)
            || reason.status !== 409 || reason.code !== 'TASK_CONFLICT') throw reason;
          const current = await client.taskProgress(task.task_ref, controller.signal);
          if (!valid()) return;
          if (current.task_ref !== task.task_ref || current.conversation_id !== task.conversation_id
            || current.round_number !== task.round_number || !taskNeedsPolling(current.state)
            || current.revision <= task.revision) throw reason;
          await stop(current.revision);
        }
      }
      if (valid()) { setState(value => ({ ...value, pending: readRetry(key) })); change(); onAccepted?.(continuedRound); }
    } catch (reason) {
      if (!valid()) return;
      // 只有任务锁内确认未受理才能撤下原键；授权失败或响应丢失继续核对原请求。
      if (action === 'continue' && reason instanceof BusinessWorkbenchApiError && reason.submissionState === 'not_written') {
        if (readRetry(key)?.idempotency_key_ref === retry?.idempotency_key_ref) sessionStorage.removeItem(key);
        retry = null;
      }
      setState(value => ({ ...value, pending: readRetry(key) ?? retry, error: taskError(reason) })); change();
    } finally {
      if (request.current === controller) { request.current = null; setState(value => ({ ...value, busy: false })); }
    }
  }
  const active = task && taskIsActive(task.state);
  const showRetry = task && !task.branch && owned && (state.pending || (canRetry && task.state === 'waiting_input'
    && task.reason_code !== 'user_input' && task.reason_code !== 'task_foreground_unresolved' && task.reason_code !== 'web_review_required'));
  const utilityClass = detail ? 'control control--quiet' : 'control';
  return {
    web: visible && owned && task && (task.web_enabled || task.reason_code === 'web_review_required')
      && <TaskWebCard key={JSON.stringify([key, generation, task.round_number])} client={client} task={task}
        busy={state.busy || Boolean(state.pending)} onContinue={local => void control('continue', false, local)} />,
    retry: showRetry && (task.reason_code === 'tool_result_unknown' && !state.pending
      ? visible && <VerifyRetry key={[key, generation, task.round_number, task.revision].join(':')}
          busy={state.busy} task={task} detail={detail} onVerified={() => void control('continue', true)} />
      : <button className={detail ? 'control control--primary' : 'control'} type="button"
          disabled={state.busy} onClick={() => void control('continue')}>
          {detail && <Icon name="refresh" />}{state.pending?.web_local_only ? '核对原本地继续请求' : state.pending ? '核对原重试' : '重试此任务'}</button>),
    cancel: owned && active && <button className="control control--quiet control--danger" type="button" disabled={state.busy} onClick={() => void control('cancel')}>
      {detail && <Icon name="close" />}{task.state === 'waiting_input' ? '结束此任务' : '停止任务'}</button>,
    again: owned && task && !task.branch && onAgain && !active && task.state !== 'revoked' &&
      <button className={utilityClass} type="button" disabled={state.busy} onClick={() => {
        if (visible && !document.hidden) onAgain(task);
      }}><Icon name="refresh" />编辑后重新发送</button>,
    notice: owned && (state.error || (state.pending && !state.busy)) ? <>
      {state.pending && !state.busy && <p role="status">原重试结果尚待核对；将沿用第 {state.pending.round_number} 轮的同一请求。</p>}
      {state.error && <p role="alert">{state.error} {state.pending
        ? '原重试请求已保留，请核对原重试。' : '请核对当前任务状态后再操作。'}</p>}
    </> : null
  };
}

export function TaskControls(props: ControlProps & { task: TaskControlTarget }) {
  const { retry, cancel, again, notice, web } = useTaskActions({ ...props, taskRef: props.task.task_ref });
  if (!retry && !cancel && !again && !notice && !web) return null;
  return <div className="task-controls">{web}<div className="action-row">{retry}{cancel}{again}</div>{notice}</div>;
}
