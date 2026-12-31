/** 最新卡片跟随当前轮，历史卡片保留原轮；首次进入视口后在当前工作区持续保留并续验正文。 */
import { useEffect, useRef, useState, type ReactNode } from 'react';
import type { AgentIdentity, BusinessWorkbenchApiClient } from '../api/client';
import { TaskResult, TaskAnswerDraft } from './TaskResult';
import { CopyTextButton } from '../shared/CopyTextButton';
import { FeedbackReferenceButton } from '../shared/FeedbackReferenceButton';
import { MessageActions } from '../shared/MessageActions';
import { Icon } from '../shared/Icon';
import { usePreviewReturnTarget } from '../materials/PreviewReturnBoundary';
import { useTask } from './useTask';
import { useTaskHistory } from './useTaskHistory';
import { TaskActivities } from './TaskActivities';
import { TaskProgressStatus } from './TaskProgressStatus';
import { selectedRoundStatus, taskNeedsPolling } from './taskStatus';
import { TaskQuestionCard } from './TaskQuestionCard';
import { TaskBranch } from './TaskBranch';
import { useTaskActions, type TaskControlTarget } from './TaskControls';

export function TaskMessage({ client, taskRef, roundNumber, messageId, visible, canRetry = true,
  replyEnabled = true, onAgent, onControlAccepted, onAgain, onOpen, onOpenLogs, children }: {
  client: BusinessWorkbenchApiClient; taskRef: string; roundNumber: number; messageId?: string;
  visible: boolean; onOpen: (taskRef: string, roundNumber: number) => void;
  canRetry?: boolean; onAgain?: (task: TaskControlTarget) => void;
  replyEnabled?: boolean; onControlAccepted?: () => void;
  onOpenLogs?: () => void;
  onAgent?: (agent: AgentIdentity | null) => void;
  children?: ReactNode;
}) {
  const host = useRef<HTMLDivElement>(null);
  const [inView, setInView] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const conversation = useRef('');
  const readingKey = JSON.stringify(['task', taskRef, messageId ?? roundNumber]);
  const returning = usePreviewReturnTarget(readingKey);
  useEffect(() => {
    const node = host.current;
    if (!node || !visible) { setInView(false); return; }
    if (typeof IntersectionObserver === 'undefined') { setInView(true); return; }
    const observer = new IntersectionObserver(entries => {
      if (entries.some(entry => entry.isIntersecting)) { setInView(true); observer.disconnect(); }
    });
    observer.observe(node); return () => observer.disconnect();
  }, [visible]);
  const { task: summary, selectedRound: task, progress, result, draft, draftObservation, generating, error, resultPending } = useTask(client, taskRef,
    visible && (inView || returning), refresh, roundNumber, messageId);
  const identity = progress?.agent ?? summary?.agent;
  useEffect(() => { onAgent?.(identity ?? null); }, [onAgent, identity]);
  const processRound = messageId && progress?.latest_message_id === messageId ? progress.round_number : roundNumber;
  const processKey = `${taskRef}:${processRound}`;
  const history = useTaskHistory(client, progress, processRound, refresh);
  const status = selectedRoundStatus(progress, processRound, task, history.history);
  if (progress?.conversation_id) conversation.current = progress.conversation_id;
  const current = summary && task?.is_current && task.round_number === summary.round_number ? summary : null;
  const { retry, cancel, notice, again, web } = useTaskActions({ client, taskRef, task: current, visible,
    conversationId: current?.conversation_id ?? '', canRetry: current?.parallel || canRetry,
    onAgain, onAccepted: onControlAccepted });
  const answered = current?.state === 'completed' && processRound === 1 && !current.branch && !current.reason_code
    && !error && !resultPending && result?.state === 'completed' && result.outputs.length === 1
    && result.outputs[0].kind === 'message' && !result.cards?.length && !task?.question && !task?.question_answer;
  const activities = <TaskActivities key={`activities:${progress ? processKey : 'loading'}`} page={history.events}
      activeRound={Boolean(status && taskNeedsPolling(status.state))} busy={history.busy} updates={history.updates}
      loadMore={history.loadEvents} refresh={history.refreshEvents} error={history.eventsError}>
      <div className={answered ? 'visually-hidden' : 'task-state-summary'}>
        <TaskProgressStatus task={status} roundNumber={processRound} event={progress?.latest_event} generating={generating}
          hasContent={Boolean(draft)} resultPending={resultPending} unavailable={Boolean(error) && !result} />
      </div>
    </TaskActivities>;
  const output = <TaskResult key={`${taskRef}:${task?.round_number ?? roundNumber}`} result={result} compact roundNumber={task?.round_number ?? roundNumber}
      client={client} conversationId={progress?.conversation_id} onAccessInvalidated={() => setRefresh(value => value + 1)} />;
  return <div className={answered ? 'task-message answered' : 'task-message'} data-reading-key={readingKey}
    data-task-ref={taskRef} data-task-round={processRound} ref={host} tabIndex={-1}>
    <TaskBranch branch={progress?.branch ?? summary?.branch} failed={status?.state === 'failed'}/>
    {(task?.mcp ?? progress?.mcp)?.plugin_ids?.length ? <small>
      本任务选用：{(task?.mcp ?? progress?.mcp)?.plugin_ids?.join('、')}</small> : null}
    {answered ? [output, activities] : [activities, output]}
    {web}
    {!result && <TaskAnswerDraft text={draft} observation={draftObservation} />}
    <TaskQuestionCard client={client} taskRef={taskRef} conversationId={conversation.current}
      round={task} visible={visible} replyEnabled={replyEnabled} />
    {error && <p role="alert">{error}</p>}
    {children}
    <MessageActions secondary={<>
      {again}
      <button className="control" type="button" onClick={() => onOpen(taskRef, processRound)}>
        <Icon name="arrow" />查看任务详情</button>
      {progress && <FeedbackReferenceButton client={client} taskRef={taskRef} messageId={messageId}
        roundNumber={task?.round_number ?? (progress.latest_message_id === messageId ? progress.round_number : roundNumber)} />}
      {onOpenLogs && <button className="control" onClick={onOpenLogs}>查看本条诊断</button>}
    </>}>
      {(retry || cancel || notice) && <div className="task-controls">
        <div className="action-row">{retry}{cancel}</div>{notice}
      </div>}
      {error && <button className="control" type="button" onClick={() => setRefresh(value => value + 1)}>
        <Icon name="refresh" />刷新任务结果</button>}
      {task?.question && <CopyTextButton text={task.question} label="复制待补充问题" />}
    </MessageActions>
  </div>;
}
