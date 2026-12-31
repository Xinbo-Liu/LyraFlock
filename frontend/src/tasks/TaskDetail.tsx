/** 任务概览以所选轮的结果和下一步为主，执行明细按需展开，切换时保留补答草稿。 */
import { AgentByline } from '../agents/AgentByline';
import { useId, useLayoutEffect, useRef, useState, type KeyboardEvent } from 'react';
import type { BusinessWorkbenchApiClient, TaskHistoryEvents } from '../api/client';
import { CopyTextButton } from '../shared/CopyTextButton';
import { FeedbackReferenceButton } from '../shared/FeedbackReferenceButton';
import { Icon } from '../shared/Icon';
import { TaskBranch } from './TaskBranch';
import { useTaskActions, type TaskControlTarget } from './TaskControls';
import { TaskExecutionHistory, TaskRoundSelector, TaskRunDetails } from './TaskExecutionHistory';
import { TaskProgressStatus } from './TaskProgressStatus';
import { TaskQuestionCard } from './TaskQuestionCard';
import { TaskAnswerDraft, TaskResult } from './TaskResult';
import { selectedRoundStatus, taskNeedsPolling } from './taskStatus';
import type { useTask } from './useTask';
import { useTaskHistory } from './useTaskHistory';
import './TaskDetail.css';

export type TaskNavigation = {
  onSelect: (taskRef: string, roundNumber?: number) => void;
  onOpenConversation?: (conversationId: string) => void;
  onOpenLogs?: (traceId: string, messageAt: string, agentTaskRef: string) => void;
  onAgain?: (task: TaskControlTarget) => void;
};

const details = { events: '执行记录', usage: '用量与配置' } as const;
type Detail = keyof typeof details;

function switchTab(event: KeyboardEvent<HTMLDivElement>) {
  const tabs = Array.from(event.currentTarget.querySelectorAll<HTMLButtonElement>('[role="tab"]'));
  const current = tabs.indexOf(event.target as HTMLButtonElement);
  if (current < 0) return;
  let next;
  switch (event.key) {
    case 'Home': next = 0; break;
    case 'End': next = tabs.length - 1; break;
    case 'ArrowLeft': next = (current + tabs.length - 1) % tabs.length; break;
    case 'ArrowRight': next = (current + 1) % tabs.length; break;
    default: return;
  }
  event.preventDefault();
  tabs[next].focus();
  tabs[next].click();
}

function AttachmentReadings({ files }: { files: NonNullable<TaskHistoryEvents['attachment_readings']> }) {
  if (!files.length) return null;
  return <section className="task-materials" aria-label="附件阅读进度">
    <h4>附件阅读进度</h4>
    <ul>{files.map(file => <li key={file.attachment_number}>
      <Icon name="file" />
      <strong>{file.filename && files.length > 1 && `附件 ${file.attachment_number} · `}{file.filename || `附件 ${file.attachment_number}`}</strong>
      <div className="task-file-facts">
        {file.text_state && <span>{file.text_state === 'complete' ? (file.characters === 0 ? '正文为空' : '正文已读完')
          : file.text_state === 'partial' ? '已读取部分正文' : '正文未能读取'}</span>}
        {file.characters != null && file.characters > 0 && <span>{file.characters.toLocaleString('zh-CN')} 字符</span>}
        {file.images_total > 0 && <span>图片已读 {file.images_read} / {file.images_total}</span>}
      </div>
    </li>)}</ul>
  </section>;
}

export function TaskDetail({ client, taskRef, selectedRound, visible, refresh, conversationId, lastRound, read, onAccessInvalidated,
  onSelect, onOpenConversation, onAgain, onOpenLogs }: TaskNavigation & {
  client: BusinessWorkbenchApiClient; taskRef: string; selectedRound?: number; visible: boolean; refresh: number;
  conversationId: string; lastRound: number; onAccessInvalidated: () => void; read: ReturnType<typeof useTask>;
}) {
  const [view, setView] = useState<'overview' | Detail>('overview');
  const [reviewRound, setReviewRound] = useState<number>();
  const id = useId(), menu = useRef<HTMLDivElement>(null);
  const entry = useRef<HTMLButtonElement>(null), eventsTab = useRef<HTMLButtonElement>(null);
  const overview = view === 'overview', wasOverview = useRef(overview);
  useLayoutEffect(() => {
    if (overview !== wasOverview.current) (overview ? entry : eventsTab).current?.focus();
    wasOverview.current = overview;
  }, [overview]);
  const { task, progress, selectedRound: round, result, draft, draftObservation, generating, error, resultPending } = read;
  const number = selectedRound ?? progress?.round_number;
  const inspectSources = number !== undefined && reviewRound === number;
  const canReview = result && (Boolean(result.calculations?.length) || result.outputs.some(output =>
    output.kind !== 'document_reference' && /\S/.test(output.markdown)));
  const multiple = (progress?.round_number ?? 0) > 1 || (selectedRound ?? 0) > 1;
  const history = useTaskHistory(client, progress, selectedRound, refresh, visible && (progress || !error) ? taskRef : undefined,
    multiple || view === 'usage');
  const status = selectedRoundStatus(progress, selectedRound, round, history.history);
  const files = history.events?.attachment_readings ?? [];
  const isCurrent = selectedRound === undefined || selectedRound === task?.round_number;
  const latestSelection = useRef(selectedRound);
  latestSelection.current = selectedRound;
  const actions = useTaskActions({ client, conversationId, taskRef, task, visible, detail: true, onAgain,
    onAccepted: acceptedRound => {
      // 进度可先于回执推进；仅跟进派发时仍被固定查看的轮次。
      if (acceptedRound !== undefined && selectedRound !== undefined && latestSelection.current === selectedRound) onSelect(taskRef, acceptedRound);
    } });
  const paused = status?.state === 'waiting_input' && status.reason_code !== 'user_input';
  const endedWithoutOutput = !result && !draft && !resultPending &&
    (status?.state === 'failed' || status?.state === 'cancelled' || status?.state === 'revoked');
  const showAgain = overview && isCurrent && endedWithoutOutput && !actions.retry;
  const retryAdvice = isCurrent && task?.state === 'waiting_input' && !task.question
    && task.reason_code !== 'task_foreground_unresolved' && task.reason_code !== 'web_review_required';

  const failedBranch = task?.branch && task.state === 'failed';
  const sourceChat = task && onOpenConversation && <button type="button" className="control control--quiet"
    onClick={() => { menu.current?.hidePopover?.(); onOpenConversation(task.conversation_id); }}>
    <Icon name="chat" />打开原对话</button>;
  const backToList = <button type="button" className="control control--quiet task-back" onClick={() => onSelect('')}>
    <Icon name="arrow" />返回任务列表</button>;

  return <section className="task-detail" aria-label="任务详情" hidden={!task}>
    {task && <>
      <header className="task-detail-heading">
        <div className="task-context">
          {!overview ? <button type="button" className="control control--quiet task-back" onClick={() => setView('overview')}>
            <Icon name="arrow" />返回任务概览</button>
            : backToList}
          <div className="task-context-end">
            <TaskRoundSelector history={history.history} currentRound={task.round_number} selected={selectedRound} busy={history.busy}
              revoked={task.state === 'revoked'} onSelect={n => onSelect(taskRef, n)} loadMore={history.loadRounds} />
            <button type="button" className="control control--quiet control--icon task-more" aria-label="更多任务操作" title="更多任务操作"
              popoverTarget={id + '-actions'}><Icon name="more" /></button>
            <div key={number} id={id + '-actions'} ref={menu} className="action-popover task-action-menu" role="group" aria-label="任务辅助操作" popover="auto">
              {!overview && backToList}
              {!failedBranch && sourceChat}
              <button type="button" className="control control--quiet" popoverTarget={id + '-actions'} popoverTargetAction="hide"
                onClick={onAccessInvalidated}><Icon name="refresh" />刷新任务状态</button>
              {overview && number !== undefined && canReview && <button type="button" className="control control--quiet"
                aria-pressed={inspectSources} popoverTarget={id + '-actions'} popoverTargetAction="hide"
                onClick={() => setReviewRound(inspectSources ? undefined : number)}>
                <Icon name={inspectSources ? 'check' : 'reference'} />核对正文依据</button>}
              <CopyTextButton text={task.goal} label="复制问题" />
              <FeedbackReferenceButton client={client} taskRef={taskRef} roundNumber={number} />
              {task.trace_id && onOpenLogs && <button type="button" className="control control--quiet" onClick={() => {
                menu.current?.hidePopover?.();
                onOpenLogs(task.trace_id!, task.updated_at, task.task_ref);
              }}><Icon name="steps" />查看任务诊断</button>}
              {isCurrent && !showAgain && (actions.cancel || actions.again) && <div className="task-menu-lifecycle" onClick={() => menu.current?.hidePopover?.()}>
                {actions.cancel}{actions.again}</div>}
            </div>
          </div>
        </div>
        {task.agent && <AgentByline agent={task.agent}/>}
        <h3>{task.goal}</h3>
        {!overview && <TaskBranch branch={task.branch} failed={task.state === 'failed'} onOpen={sourceChat} />}
      </header>
      {multiple && history.roundsError && <p role="alert">{history.roundsError}</p>}
      {!isCurrent && <p className="task-round-note">{selectedRound !== undefined && selectedRound < task.round_number ? '正在查看历史轮次，仅供回看。' : '尚未取得所选轮次。'}
        <button className="control control--quiet" onClick={() => onSelect(taskRef)}>返回最新轮</button></p>}
    </>}
    <div className="task-overview" role="region" aria-label="任务概览" hidden={!overview}>
      {task && <div className={'task-state' + (paused || endedWithoutOutput ? ' task-state--summary' : '')}>
        <TaskProgressStatus task={status} roundNumber={number} event={progress?.latest_event} generating={generating} expandReason
          hasContent={Boolean(draft)} resultPending={resultPending} unavailable={Boolean(error) && !result} />
        {retryAdvice && (task.reason_code === 'user_input'
          ? !resultPending && <p>待补充问题尚未通过当前权限核验或展示已到期，请刷新任务状态。</p>
          : <p>重试将开启新一轮并重新核验资料权限。{files.length > 0 && '新轮可参考已保存的阅读进度。'}
            {task.reason_code?.endsWith('result_unknown') && '上一轮的调用结果仍待确认。'}</p>)}
        <div className="task-next">
          {isCurrent && actions.retry}
          {showAgain && actions.again}
          <button type="button" className="control control--quiet task-drilldown" ref={entry} onClick={() => setView('events')}>
            查看执行详情<Icon name="arrow" /></button>
        </div>
      </div>}
      {task && <TaskBranch branch={task.branch} failed={task.state === 'failed'} onOpen={overview && sourceChat} />}
      {overview && isCurrent && actions.web}
      {task && error && <p role="alert">{error}</p>}
      {!result && <TaskAnswerDraft text={draft} observation={draftObservation} />}
      <TaskResult key={number ?? lastRound} result={result} roundNumber={number} client={client} conversationId={task?.conversation_id} inspectSources={inspectSources}
        onAccessInvalidated={onAccessInvalidated} />
      <TaskQuestionCard client={client} taskRef={taskRef} conversationId={conversationId} round={round} visible={visible} />
      <AttachmentReadings files={files} />
    </div>
    {task && !overview && <>
      <div className="view-tabs" role="tablist" aria-label="执行详情" onKeyDown={switchTab}>
        {(Object.keys(details) as Detail[]).map(key => <button type="button" className="control" role="tab" key={key} ref={key === 'events' ? eventsTab : undefined}
          id={id + '-tab-' + key} aria-controls={id + '-' + key} aria-selected={view === key}
          tabIndex={view === key ? 0 : -1} onClick={() => setView(key)}>{details[key]}</button>)}
      </div>
      <div role="tabpanel" id={id + '-events'} aria-labelledby={id + '-tab-events'} hidden={view !== 'events'} tabIndex={0}>
        {view === 'events' && !history.eventsError && <TaskExecutionHistory page={history.events} activeRound={Boolean(status && taskNeedsPolling(status.state))}
          busy={history.busy} updates={history.updates} loadMore={history.loadEvents} refresh={history.refreshEvents} />}</div>
      <div role="tabpanel" id={id + '-usage'} aria-labelledby={id + '-tab-usage'} hidden={view !== 'usage'} tabIndex={0}>
        {view === 'usage' && <>
          {!multiple && history.roundsError && <p role="alert">{history.roundsError}</p>}
          <TaskRunDetails history={history.history} number={number ?? task.round_number} profile={task.model_profile} error={history.roundsError} />
        </>}</div>
    </>}
    {task && isCurrent && actions.notice}
    {task && history.eventsError && view !== 'usage' && <p role="alert">{history.eventsError}{' '}
      <button className="control" onClick={history.refreshEvents}>重新读取执行记录</button></p>}
  </section>;
}
