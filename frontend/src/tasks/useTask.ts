/** 当前进度与选中轮正文分别读取；同一客户端与登录代次共享进度轮询及授权正文读取。 */
import { useEffect, useRef, useState } from 'react';
import { BusinessWorkbenchApiError, type BusinessWorkbenchApiClient, type TaskSummary,
  type TaskResult, type TaskRound, type TaskProgress } from '../api/client';
import { subscribeTaskRoundReads, TASK_RESULT_DISPLAY_MS, type AnswerPresentationObservation } from './taskRoundReads';
import { hasPartialResult, taskError, taskNeedsPolling } from './taskStatus';

type View = { task: TaskSummary | null; progress: TaskProgress | null; selectedRound: TaskRound | null;
  result: TaskResult | null; draft: string; draftObservation: AnswerPresentationObservation | null;
  generating: boolean; error: string; resultPending: boolean; progressDenied?: boolean };
const empty = (): View => ({ task: null, progress: null, selectedRound: null, result: null,
  draft: '', draftObservation: null, generating: false, error: '', resultPending: false });

export function useTask(client: BusinessWorkbenchApiClient, taskRef: string, enabled: boolean, refresh: number,
  roundNumber?: number, messageId?: string) {
  const accountGeneration = client.sessionGeneration;
  const [state, setState] = useState({ client, generation: accountGeneration, taskRef, enabled, refresh,
    roundNumber, messageId, view: empty() });
  const previousRead = useRef({ client, taskRef, refresh });
  useEffect(() => {
    let active = true, readKey = '', conversationId: string | null = null;
    let request: AbortController | null = null;
    let handoffRound: number | null = null, handoffTimer: ReturnType<typeof setTimeout> | undefined;
    const endHandoff = () => { handoffRound = null; clearTimeout(handoffTimer); };
    const scope = { client, generation: accountGeneration, taskRef, enabled, refresh, roundNumber, messageId };
    const valid = () => active && enabled && !document.hidden && accountGeneration === client.sessionGeneration;
    const publish = (update: (view: View) => View) => {
      if (valid()) setState(previous => ({ ...scope, view: update(previous.view) }));
    };
    const beginHandoff = (round: number) => {
      if (handoffRound === round) return;
      endHandoff(); handoffRound = round;
      // 两种成功通知共用同轮交接窗口；重复通知不重置截止。
      handoffTimer = setTimeout(() => {
        handoffRound = null; publish(view => ({ ...view, draft: '', draftObservation: null, generating: false }));
      }, TASK_RESULT_DISPLAY_MS);
    };
    const clear = () => {
      endHandoff();
      request?.abort(); request = null; readKey = ''; reads.pauseAnswer();
      setState({ ...scope, view: empty() });
    };
    const receive = (progress: TaskProgress | null, reason?: unknown) => {
      if (!valid()) return;
      if (!progress) {
        clear();
        publish(() => ({ ...empty(), error: taskError(reason),
          progressDenied: reason instanceof BusinessWorkbenchApiError && reason.status === 403 }));
        return;
      }
      conversationId = progress.conversation_id;
      const follows = messageId !== undefined && progress.latest_message_id === messageId;
      const selected = follows ? progress.round_number : roundNumber ?? progress.round_number;
      const isCurrent = selected === progress.round_number;
      const revoked = progress.state === 'revoked';
      const summary: TaskSummary = {
        task_ref: progress.task_ref, conversation_id: progress.conversation_id, goal: progress.goal,
        state: progress.state, revision: progress.revision, created_at: progress.created_at, updated_at: progress.updated_at,
        round_number: progress.round_number, model_calls: progress.model_calls, tool_calls: progress.tool_calls,
        question: null, question_step_ref: null, question_options: [],
        reason_code: progress.reason_code ?? (progress.requires_input ? 'user_input' : null), trace_id: progress.trace_id,
        agent: progress.agent, parallel: progress.parallel, branch: progress.branch, web_enabled: progress.web_enabled,
        model_profile: progress.model_profile, mcp: progress.mcp, control_decision: progress.control_decision
      };
      const key = JSON.stringify([selected, revoked, isCurrent ? progress.revision : 'historical']);
      // 本视图的读取目标不变时只更新进度，相同通知不重试已失败的轮次快照。
      if (readKey === key) {
        publish(view => ({ ...view, progress, task: { ...summary,
          question: view.selectedRound?.is_current ? view.selectedRound.question : null,
          question_step_ref: view.selectedRound?.is_current ? view.selectedRound.question_step_ref : null,
          question_options: view.selectedRound?.is_current ? view.selectedRound.question_options : [] } }));
        return;
      }
      const previousRequest = request; request = null; readKey = key;
      const placeholder: TaskRound | null = isCurrent || revoked ? {
        task_ref: taskRef, round_number: selected, revision: progress.revision, state: progress.state,
        is_current: isCurrent, question: null, question_step_ref: null, question_options: [], reason_code: summary.reason_code,
        trace_id: progress.trace_id, control_decision: progress.control_decision,
        result: { task_ref: taskRef, state: progress.state, outputs: [], citations: [], limitations: [] }
      } : null;
      const needsBody = !revoked && (!isCurrent || hasPartialResult(progress)
        || ['completed', 'waiting_input', 'cancelled'].includes(progress.state));
      // 联网回答在来源核验后一次性交付，不向工作台展示尚未核验的模型草稿。
      const needsStream = isCurrent && !progress.web_enabled && taskNeedsPolling(progress.state);
      const handoff = isCurrent && progress.state === 'completed';
      if (handoff) beginHandoff(selected);
      else if (!needsStream) endHandoff();
      // 进度只确认轮次完成；正文流已确认成功的草稿才可留到正式结果替换。
      publish(view => {
        const keepDraft = (needsStream || (handoff && !view.generating)) && view.selectedRound?.round_number === selected;
        return { ...empty(), task: summary, progress, selectedRound: placeholder, resultPending: needsBody,
          draft: keepDraft ? view.draft : '', draftObservation: keepDraft ? view.draftObservation : null,
          generating: needsStream && view.selectedRound?.round_number === selected && view.generating };
      });
      if (needsStream) {
        reads.watchAnswer(taskRef, selected, conversationId, (draft, reason, observation) => {
          if (!valid()) return;
          publish(view => ({ ...view, draft: draft.text, generating: draft.generating,
            draftObservation: draft.text ? observation === undefined ? view.draftObservation : observation : null,
            error: reason ? `正文订阅读取未完成：${taskError(reason)}` : '' }));
          if (draft.finished) {
            if (draft.text) beginHandoff(selected);
            else endHandoff();
            reads.stopAnswer(); reads.watchProgress(taskRef, receive, Date.now() + 1);
          }
        });
      } else reads.stopAnswer();
      if (!needsBody) { previousRequest?.abort(); return; }
      const controller = new AbortController(); request = controller;
      const current = () => valid() && request === controller && !controller.signal.aborted;
      const adopt = (snapshot: { round: TaskRound } | null, reason?: unknown, renewed = false) => {
        if (!current()) return;
        endHandoff();
        if (!snapshot) {
          const error = `任务内容读取未完成：${taskError(reason)}`;
          // 正文或引用原件不可读只撤下受影响内容，任务归属由安全进度独立确认。
          publish(view => ({ ...view,
            selectedRound: placeholder, result: null, draft: '', draftObservation: null, generating: false,
            task: { ...summary, question: null, question_step_ref: null, question_options: [] },
            error, resultPending: false }));
          return;
        }
        const { round } = snapshot;
        try {
          if (round.task_ref !== taskRef || round.round_number !== selected || round.is_current !== isCurrent
            || (isCurrent && (round.revision !== progress.revision || round.state !== progress.state))) {
            if (renewed) {
              // 续验发现实际轮次或版本变化才刷新进度；普通续验不重读进度、不清空已读内容。
              readKey = '';
              publish(() => ({ ...empty(), progress, task: summary }));
              reads.watchProgress(taskRef, receive, Date.now() + 1);
              return;
            }
            throw new Error('task_round_identity_changed');
          }
          publish(view => ({ ...view, selectedRound: round, resultPending: false, draft: '', draftObservation: null, generating: false,
            error: '',
            task: { ...summary, question: isCurrent ? round.question : null,
              question_step_ref: isCurrent ? round.question_step_ref : null,
              question_options: isCurrent ? round.question_options : [] },
            result: round.state === 'completed' || ((hasPartialResult(round) || ['waiting_input', 'cancelled'].includes(round.state))
              && round.result.outputs.length > 0) ? round.result : null }));
        } catch (reason) {
          if (current()) publish(view => ({ ...view, selectedRound: placeholder, result: null, draft: '', draftObservation: null, generating: false,
            error: reason instanceof Error && reason.message === 'task_round_identity_changed'
              ? '任务状态已变化，请刷新核对当前任务。' : `任务内容读取未完成：${taskError(reason)}`,
            resultPending: false }));
        }
      };
      void reads.read(taskRef, selected, isCurrent ? progress.revision : undefined, conversationId, controller.signal,
        (snapshot, reason) => adopt(snapshot, reason, true)).then(snapshot => adopt(snapshot))
        .catch(reason => adopt(null, reason));
      // 先交接同轮订阅，再释放旧请求，避免版本变化丢弃刚获得的授权快照。
      previousRequest?.abort();
    };
    const changed = (accountChanged: boolean, refreshing = false) => {
      if (refreshing) {
        if (valid() && taskRef) reads.watchProgress(taskRef, receive, Date.now() + 1);
        return;
      }
      clear();
      if (accountChanged) { active = false; return; }
      if (valid() && taskRef) reads.watchProgress(taskRef, receive);
    };
    const reads = subscribeTaskRoundReads(client, () => ({ taskRef, conversationId }), changed);
    const explicit = previousRead.current.client === client && previousRead.current.taskRef === taskRef
      && previousRead.current.refresh !== refresh;
    previousRead.current = { client, taskRef, refresh };
    clear();
    if (explicit && enabled) reads.invalidate();
    else if (valid() && taskRef) reads.watchProgress(taskRef, receive);
    return () => { active = false; endHandoff(); request?.abort(); reads.dispose(); };
  }, [client, accountGeneration, taskRef, enabled, refresh, roundNumber, messageId]);
  const same = enabled && !document.hidden && state.client === client && state.generation === accountGeneration
    && state.taskRef === taskRef && state.enabled === enabled && state.refresh === refresh
    && state.roundNumber === roundNumber && state.messageId === messageId;
  return same ? state.view : empty();
}
