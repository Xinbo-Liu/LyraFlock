/** 按会话管理输入草稿和资料选择，跟踪附件回执并按原请求键核对未确认的提交。 */
import type { AgentWorkspace } from '../agents/useAgentWorkspace';
import type { AgentSubmission, MessageWeb } from '../api/client';
import { useCallback, useEffect, useRef, useState } from 'react';
import {
  BusinessWorkbenchApiClient, BusinessWorkbenchApiError, newMessageKey, type ConversationDetail,
  type MessageKnowledge, type ModelProfileSelection, type MessageMcp
} from '../api/client';
import { attachmentFailure, firstAttachmentIssue } from '../api/attachmentFiles';
import { type StagedFile } from './ChatAttachments';
import { messageSubmissionDisposition } from '../shared/messageSubmission';
import {
  clearMessageSubmissionRecovery, readMessageSubmissionRecovery, saveMessageSubmissionRecovery,
  type MessageSubmissionRecovery
} from './messageSubmissionRecovery';
import { publicError, type ConversationError } from './conversationErrors';

type SendState = { key: string } | null;
export type PendingMessage = { agent?: AgentSubmission; web?: MessageWeb; conversationId: string; text: string; key: string; knowledge: MessageKnowledge; fromCard?: boolean;
  interaction: MessageSubmissionRecovery['interaction']; modelProfile?: ModelProfileSelection; mcp?: MessageMcp; files?: StagedFile[]; attachmentRefs?: string[]; userMessageId?: string; completed?: boolean };
type InFlightSubmission = { message: PendingMessage; completed: boolean };
export type MessageSelection = Pick<PendingMessage, 'agent' | 'knowledge' | 'modelProfile' | 'mcp' | 'web' | 'interaction'>;
export type InputDraft = { amendGoal?: string; text: string; key: string; intent?: PendingMessage['interaction']; files?: StagedFile[]; originTaskRef?: string; selectedTaskRef?: string;
  knowledge?: MessageKnowledge; submittedSelection?: MessageSelection; mcp?: MessageMcp; mcpOverrides?: Record<string, boolean>;
  needsWebChoice?: boolean };
type RecoveryStatus = 'checking' | 'unknown' | 'failed' | 'completed_pending_history';
const RECOVERY_POLL_INTERVAL_MS = 5_000;
const RECOVERY_POLL_ATTEMPTS = 9;
const RECOVERY_POLL_DEADLINE_MS = 45_000;

function recoverInputDraft(message: PendingMessage): InputDraft {
  const target = message.interaction.kind === 'new_task' ? message.interaction : undefined;
  // 未受理的联网消息仅恢复草稿，不自动恢复外发方式或替代前台任务的确认。
  return { text: message.text, key: message.key, files: message.files, needsWebChoice: Boolean(message.web),
    intent: message.web ? undefined : message.interaction,
    originTaskRef: target?.origin_task_ref ?? undefined,
    selectedTaskRef: message.web ? undefined : target?.selected_task_ref ?? undefined,
    knowledge: message.knowledge,
    submittedSelection: { agent: message.agent, knowledge: message.knowledge, modelProfile: message.modelProfile, mcp: message.mcp, web: message.web,
      interaction: message.interaction },
    mcp: message.mcp };
}

function restoreSubmittedDraft(drafts: Record<string, InputDraft>, message: PendingMessage) {
  const existing = drafts[message.conversationId];
  if (existing && (message.fromCard || existing.text || existing.files?.length)) return drafts;
  return { ...drafts, [message.conversationId]: recoverInputDraft(message) };
}

export function selectionIdentity(value: MessageSelection, includeInteraction = true): string {
  return JSON.stringify([value.knowledge, value.agent ?? null, value.modelProfile ?? null,
    [...(value.mcp?.plugin_ids ?? [])].sort(), value.web ?? null, includeInteraction ? value.interaction : null]);
}

export function messageDraftKey(draft: InputDraft, selection: MessageSelection): string {
  // 正文变更直接换键；范围与控制版本共同决定原请求身份。
  const changed = draft.submittedSelection !== undefined
    && selectionIdentity(draft.submittedSelection) !== selectionIdentity(selection);
  return changed ? newMessageKey() : draft.key;
}
// 长度按 Unicode 码点计算；截断落在空白时移除尾空白，与服务端首问占位一致。
export const questionTitle = (question: string) => Array.from(question.replace(/\s+/gu, ' ').trim()).slice(0, 20).join('').trimEnd();
type SubmissionTarget = {
  isCurrent: () => boolean;
  isSelected: (id: string) => boolean;
  isAvailable: (id: string) => boolean;
  acceptCreation: () => (id: string) => void;
  refreshConversation: (id: string, signal?: AbortSignal) => Promise<ConversationDetail | undefined>;
  onCompleted: (conversationId: string, title: string, account: BusinessWorkbenchApiClient['sessionAccount']) => void;
  reloadList: () => void;
};

type RecoveryTarget = Pick<SubmissionTarget, 'isCurrent' | 'refreshConversation'> & {
  selectedId: string;
  isReading: (id: string) => boolean;
  recoverMissingConversation: (id: string, reason: unknown) => Promise<boolean>;
  invalidateDetail: () => void;
};

type PreparedSubmission = { submitted: PendingMessage; inputDraft: InputDraft | null | undefined };

export function useMessageSubmission(
  client: BusinessWorkbenchApiClient, agents: AgentWorkspace | undefined, setError: (error: ConversationError) => void
) {
  const [pendingMessage, setPendingMessage] = useState<PendingMessage | null>(null);
  const recoveryAccount = client.sessionAccount;
  const [recoveredSubmission, setRecoveredSubmission] = useState<MessageSubmissionRecovery | null>(
    () => readMessageSubmissionRecovery(recoveryAccount));
  const [recoveryStatus, setRecoveryStatus] = useState<RecoveryStatus>('checking');
  const [recoveryDeadlineReached, setRecoveryDeadlineReached] = useState(false);
  const [recoveryTaskTarget, setRecoveryTaskTarget] = useState<{ taskRef?: string } | null>(null);
  const [recoveryNotice, setRecoveryNotice] = useState('');
  const [recoveryReadError, setRecoveryReadError] = useState('');
  const [recoveryPollEpoch, setRecoveryPollEpoch] = useState(0);
  const [drafts, setDrafts] = useState<Record<string, InputDraft>>({});
  const [blankDraft, setBlankDraft] = useState<InputDraft | null>(null);
  const draftSnapshot = useRef({ drafts, blankDraft });
  draftSnapshot.current = { drafts, blankDraft };
  const [sendState, setSendState] = useState<SendState>(null);
  const pendingRef = useRef(pendingMessage);
  pendingRef.current = pendingMessage;
  // 实际请求的协调身份独立于乐观消息展示；submit 建立、结算请求，作用域失效只撤销其归属。
  const inFlightSubmission = useRef<InFlightSubmission | null>(null);
  const recoveredRef = useRef(recoveredSubmission);
  recoveredRef.current = recoveredSubmission;
  const recoveryPollController = useRef<AbortController | null>(null);
  const terminalRecoveryKey = useRef<string | null>(null);
  const originalConversationId = useCallback(() => inFlightSubmission.current?.message.conversationId
    ?? recoveredRef.current?.conversationId ?? pendingRef.current?.conversationId, []);

  const clearRecoveredSubmission = useCallback((key?: string, notice = '', taskMayStillRun = false) => {
    const current = recoveredRef.current;
    if (!current || (key !== undefined && current.key !== key)) return;
    recoveryPollController.current?.abort(); recoveryPollController.current = null;
    terminalRecoveryKey.current = null;
    clearMessageSubmissionRecovery(current.account);
    setPendingMessage(pending => pending?.key === current.key ? null : pending);
    recoveredRef.current = null;
    setRecoveredSubmission(null); setRecoveryStatus('checking'); setRecoveryNotice(notice);
    setRecoveryDeadlineReached(false);
    setRecoveryTaskTarget(taskMayStillRun ? {
      taskRef: undefined
    } : null);
    setRecoveryReadError('');
  }, []);

  const reconcileRecoveredSubmission = useCallback((nextDetail: ConversationDetail, conversationId: string) => {
    const recovery = recoveredRef.current;
    if (!recovery || recovery.conversationId !== conversationId) return;
    const disposition = messageSubmissionDisposition(nextDetail, conversationId);
    if (disposition === 'not_admitted') {
      const pending = pendingRef.current;
      const retained = pending?.key === recovery.key && pending.conversationId === conversationId;
      if (retained) setDrafts(current => restoreSubmittedDraft(current, pending));
      clearRecoveredSubmission(recovery.key,
        retained && pending.fromCard ? '快捷问题未受理，可再次点击原按钮。'
          : retained ? '原提交已确认未受理。原问题仍留在当前页面，请核对目标和正文后再发送。'
          : '原提交已确认未受理，请重新填写后发送。');
      return;
    }
    if (disposition === 'completed') {
      const assistantId = nextDetail.submission?.assistant_message_id;
      if (assistantId && nextDetail.messages?.some(message => message.message_id === assistantId)) {
        clearRecoveredSubmission(recovery.key);
        return;
      }
      setRecoveryStatus('completed_pending_history');
      return;
    }
    if (nextDetail.submission?.status === 'failed' || nextDetail.submission?.status === 'aborted') {
      terminalRecoveryKey.current = recovery.key;
      setRecoveryStatus('failed');
    }
  }, [clearRecoveredSubmission]);
  const clearDraft = useCallback((conversationId: string) => {
    if (!conversationId) return;
    setDrafts(current => {
      if (!(conversationId in current)) return current;
      const next = { ...current }; delete next[conversationId]; return next;
    });
  }, []);
  const resetSubmissions = useCallback(() => {
    inFlightSubmission.current = null; pendingRef.current = null;
    setPendingMessage(null); setSendState(null); setDrafts({}); setBlankDraft(null);
    recoveryPollController.current?.abort();
    const recovered = readMessageSubmissionRecovery(client.sessionAccount);
    recoveredRef.current = recovered; setRecoveredSubmission(recovered);
    setRecoveryStatus('checking'); setRecoveryDeadlineReached(false); setRecoveryTaskTarget(null);
    setRecoveryNotice(''); setRecoveryReadError('');
    terminalRecoveryKey.current = null;
  }, [client]);

  const forgetSubmission = useCallback((conversationId: string) => {
    clearDraft(conversationId);

    if (recoveredRef.current?.conversationId === conversationId) clearRecoveredSubmission();
    const inFlight = inFlightSubmission.current;
    if (inFlight?.message.conversationId === conversationId) inFlightSubmission.current = null;
    const pending = pendingRef.current?.conversationId === conversationId ? pendingRef.current
      : inFlight?.message.conversationId === conversationId ? inFlight.message : null;
    if (pending) {
      if (pendingRef.current?.key === pending.key) pendingRef.current = null;
      clearMessageSubmissionRecovery(client.sessionAccount);
      setPendingMessage(current => current?.key === pending.key ? null : current);
      setSendState(current => current?.key === pending.key ? null : current);
    }
  }, [client, clearDraft, clearRecoveredSubmission]);

  // 每次编辑都形成新的提交意图。页面只能描述变化，不能重用旧键或覆盖另一会话草稿。
  function editDraft(conversationId: string, changes: Partial<Omit<InputDraft, 'key' | 'submittedSelection'>>) {
    const key = newMessageKey();
    const edit = (draft?: InputDraft | null): InputDraft => ({
      text: '', ...draft, ...changes, key, submittedSelection: undefined,
    });
    if (conversationId) setDrafts(all => ({ ...all, [conversationId]: edit(all[conversationId]) }));
    else setBlankDraft(edit);
  }

  function consumeUpload(id: string, draft: InputDraft | null | undefined, question: string, submitted: readonly File[]) {
    if (!draft || draft.text.trim() !== question) return draft;
    const files = draft.files?.filter(item => !item.file || !submitted.includes(item.file)) ?? [];
    const next = files.length ? { ...draft, files, text: '', key: newMessageKey(),
      submittedSelection: undefined, mcp: undefined, mcpOverrides: undefined } : null;
    if (id) setDrafts(all => {
      if (all[id]?.key !== draft.key) return all;
      const updated = { ...all };
      if (next) updated[id] = next;
      else delete updated[id];
      return updated;
    });
    else setBlankDraft(current => current?.key === draft.key ? next : current);
    return next;
  }

  const switchDraft = useCallback((previousId: string | null, nextId: string, knowledge: MessageKnowledge) => {
    // 草稿只记录选择。返回时由资料面板重新核对当前版本和访问权限。
    const { drafts, blankDraft } = draftSnapshot.current;
    const read = (id: string) => id ? drafts[id] : blankDraft;
    if (previousId !== null && (read(previousId) || knowledge.mode !== 'auto' || knowledge.space_ref)) {
      const key = newMessageKey();
      const save = (draft?: InputDraft | null) => ({ key, text: '', ...draft, knowledge });
      if (previousId) setDrafts(all => ({ ...all, [previousId]: save(all[previousId]) }));
      else setBlankDraft(save);
    }
    return read(nextId)?.knowledge;
  }, []);

  // 用发起读取时的原键核对回执。迟到响应不能确认后来提交的另一条消息。
  const receiptFor = useCallback((conversationId: string) => {
    const inFlight = inFlightSubmission.current;
    const original = inFlight?.message.conversationId === conversationId ? inFlight.message
      : pendingRef.current?.conversationId === conversationId ? pendingRef.current : null;
    const recovery = recoveredRef.current?.conversationId === conversationId ? recoveredRef.current : null;
    const key = original?.key ?? recovery?.key;
    const accept = (nextDetail: ConversationDetail) => {
      if (!key) return;
      if (recoveredRef.current?.key === key) reconcileRecoveredSubmission(nextDetail, conversationId);
      const submission = nextDetail.submission;
      if (!original || !submission) return;
      const completed = messageSubmissionDisposition(nextDetail, conversationId) === 'completed';
      if (completed && inFlight?.message === original && inFlightSubmission.current === inFlight) {
        inFlight.completed = true;
      }
      if (pendingRef.current?.key !== key) return;
      if (completed) {
        clearMessageSubmissionRecovery(client.sessionAccount);
        pendingRef.current = null;
      }
      setPendingMessage(current => {
        if (current?.key !== key) return current;
        if (completed) return null;
        return { ...current, userMessageId: submission.user_message_id ?? undefined,
          completed: current.completed || submission.status === 'completed' };
      });
    };
    return { key, accept };
  }, [client, reconcileRecoveredSubmission]);

  const restartRecovery = useCallback(() => {
    setRecoveryDeadlineReached(false);
    setRecoveryPollEpoch(value => value + 1);
  }, []);

  async function submit(
    target: SubmissionTarget, retry: boolean, prepare: (original: PendingMessage | null) => PreparedSubmission | undefined
  ) {
    const { isSelected, isAvailable, refreshConversation } = target;
    if (inFlightSubmission.current) return;
    if (recoveredRef.current) {
      setError('原提交结果尚未确认，请先核对原提交。'); return;
    }
    const original = retry ? pendingMessage : null;
    const accountGeneration = client.sessionGeneration;
    const isAccountCurrent = () => target.isCurrent() && client.sessionGeneration === accountGeneration;
    const submissionAccount = client.sessionAccount;
    let reconciliationTimedOut = false;
    const readSubmission = async (conversationId: string) => {
      const controller = new AbortController();
      let timer: ReturnType<typeof setTimeout> | undefined;
      const deadlineError = new BusinessWorkbenchApiError(
        '原提交状态仍未确认，请稍后重新核对。', 'MESSAGE_SUBMISSION_RECONCILIATION_TIMEOUT');
      const deadline = new Promise<never>((_resolve, reject) => {
        timer = setTimeout(() => { reconciliationTimedOut = true; controller.abort(); reject(deadlineError); },
          RECOVERY_POLL_DEADLINE_MS);
      });
      try { return await Promise.race([refreshConversation(conversationId, controller.signal), deadline]); }
      catch (reason) { if (reconciliationTimedOut) throw deadlineError; throw reason; }
      finally { if (timer !== undefined) clearTimeout(timer); controller.abort(); }
    };
    const retainUnknownSubmission = (submitted: PendingMessage) => {
      if (!submissionAccount || !isAccountCurrent() || !isAvailable(submitted.conversationId)) return;
      const recovery = { account: submissionAccount, conversationId: submitted.conversationId, key: submitted.key,
        knowledge: submitted.knowledge, interaction: submitted.interaction, mcp: submitted.mcp };
      recoveredRef.current = recovery;
      setRecoveredSubmission(recovery);
      setRecoveryStatus(reconciliationTimedOut ? 'unknown' : 'checking');
      setRecoveryDeadlineReached(reconciliationTimedOut);
      setRecoveryReadError(reconciliationTimedOut ? '核对超过45秒仍未完成，请稍后重新核对。' : '');
    };
    if (original) {
      setError('');
      try {
        const current = await readSubmission(original.conversationId);
        if (!isAccountCurrent() || !isSelected(original.conversationId) || !current) return;
        const disposition = messageSubmissionDisposition(current, original.conversationId);
        if (disposition === 'completed') { clearMessageSubmissionRecovery(client.sessionAccount); return; }
        if (disposition !== 'not_admitted') { setError('原提交结果仍未确认，请稍后继续核对原提交。'); return; }
        if (original.web) {
          clearMessageSubmissionRecovery(submissionAccount);
          setPendingMessage(current => current?.key === original.key ? null : current);
          setDrafts(current => restoreSubmittedDraft(current, original));
          setRecoveryNotice('原提交已确认未受理。请核对原问题并重新选择是否联网。');
          return;
        }
      } catch (reason) {
        if (isAccountCurrent() && isSelected(original.conversationId)) {
          retainUnknownSubmission(original); setError(publicError(reason));
        }
        return;
      }
    }
    // 原键回读可能与另一次核对并发，只有当前仍未派发的请求能继续。
    if (inFlightSubmission.current || recoveredRef.current) return;
    const prepared = prepare(original);
    if (!prepared) return;
    const { submitted, inputDraft } = prepared;
    if (!isAvailable(submitted.conversationId)) return;
    const { text: message } = submitted;
    let conversationId = submitted.conversationId;
    const files = (submitted.files ?? []).map(file => ({ ...file }));
    const request: InFlightSubmission = { message: submitted, completed: false };
    inFlightSubmission.current = request;
    const acceptCreated = target.acceptCreation();
    const isSubmissionCurrent = () => isAccountCurrent() && inFlightSubmission.current === request
      && isAvailable(conversationId);
    setError('');
    setSendState({ key: submitted.key });
    let responseReceived = false, dispatched = false;
    try {
      if (files.length && !submitted.attachmentRefs) {
        const issue = await firstAttachmentIssue(files.filter(item => item.uploaded?.conversationId !== conversationId));
        if (!isSubmissionCurrent()) return;
        if (issue) {
          if (isSelected(conversationId)) setError({ kind: 'attachment', ...issue });
          return;
        }
      }
      if (!conversationId) {
        // 创建没有幂等查询能力；只执行一次，取得真实身份后再进入既有消息恢复流程。
        const created = await client.createConversation({});
        if (!isSubmissionCurrent()) return;
        conversationId = created.conversation_id;
        if (!isAvailable(conversationId)) return;
        submitted.conversationId = conversationId;
        agents?.beginChat(conversationId, submitted.agent);
        setDrafts(current => ({ ...current, [conversationId]: recoverInputDraft(submitted) }));
        setBlankDraft(current => inputDraft && current?.key === inputDraft.key ? null : current);
        acceptCreated(conversationId);
      } else if (!original && inputDraft) {
        setDrafts(current => current[conversationId]?.key === inputDraft.key
          ? { ...current, [conversationId]: recoverInputDraft(submitted) } : current);
      }
      if (files.length && !submitted.attachmentRefs) {
        const refs: string[] = [];
        for (const [index, staged] of files.entries()) {
          if (!isSubmissionCurrent()) return;
          if (staged.uploaded?.conversationId === conversationId) {
            refs.push(staged.uploaded.attachmentRef);
            continue;
          }
          if (!staged.file) throw new BusinessWorkbenchApiError('原附件只能在原对话中使用，请移除后再发送。');
          let ref: string;
          try { ref = await client.uploadAttachment(conversationId, staged.file, staged.key); }
          catch (reason) {
            if (isSubmissionCurrent() && isSelected(conversationId)) {
              setError({ kind: 'attachment', fileKey: staged.key,
                ...attachmentFailure(staged.file.name, reason, '上传未完成，请检查连接后再次发送。') });
            }
            return;
          }
          if (!isSubmissionCurrent()) return;
          files[index] = { ...staged, uploaded: { conversationId, attachmentRef: ref } };
          submitted.files = [...files];
          setDrafts(current => current[conversationId]?.key === submitted.key
            ? { ...current, [conversationId]: { ...current[conversationId], files: [...files] } } : current);
          refs.push(ref);
        }
        if (!isSubmissionCurrent()) return;
        submitted.attachmentRefs = refs;
      }
      if (submissionAccount && !saveMessageSubmissionRecovery(submissionAccount, {
        account: submissionAccount, conversationId, key: submitted.key,
        knowledge: submitted.knowledge, interaction: submitted.interaction, mcp: submitted.mcp
      })) throw new Error('暂时无法保存发送恢复信息，消息未发送，请重试。');
      setPendingMessage(submitted); pendingRef.current = submitted;
      if (!submitted.fromCard) clearDraft(conversationId);
      dispatched = true;
      const additional: [string[]?, AgentSubmission?, MessageWeb?] = submitted.web
        ? [submitted.attachmentRefs, submitted.agent, submitted.web]
        : submitted.agent ? [submitted.attachmentRefs, submitted.agent]
        : submitted.attachmentRefs ? [submitted.attachmentRefs] : [];
      await client.sendMessage(conversationId, message, submitted.key, submitted.knowledge, submitted.interaction,
        undefined, submitted.modelProfile, submitted.mcp, ...additional);
      if (!isSubmissionCurrent()) return;
      responseReceived = true; request.completed = true;
      target.onCompleted(conversationId, questionTitle(message), submissionAccount);
      clearMessageSubmissionRecovery(submissionAccount);
      setPendingMessage(current => current?.key === submitted.key ? { ...current, completed: true } : current);
      await readSubmission(conversationId);
      target.reloadList();
    } catch (reason) {
      if (!isSubmissionCurrent()) return;
      if (!dispatched) {
        if (isSelected(conversationId)) setError(conversationId ? publicError(reason)
          : `创建对话未完成：${publicError(reason)} 输入已保留，可重试。`);
        return;
      }
      // 另一次带原键的 GET 已确认完成时，迟到的 POST 传输失败不能复活原提交恢复锁。
      if (request.completed && !responseReceived) return;
      if (submitted.agent && reason instanceof BusinessWorkbenchApiError && [403, 409].includes(reason.status)) {
        void agents?.reload();
      }
      const messageError = publicError(reason);
      let recovered: ConversationDetail | undefined;
      if (!responseReceived && isSelected(conversationId)) {
        try {
          recovered = await readSubmission(conversationId);
        } catch {
          // 原始执行错误优先；详情恢复失败不覆盖已归因的上游或业务错误。
        }
      }
      if (!isSubmissionCurrent()) return;
      // 未受理分支恢复原草稿；已形成用户消息的失败交接仍保留原键核对。
      const disposition = messageSubmissionDisposition(recovered, conversationId);
      if (!request.completed && (disposition === 'unconfirmed' || disposition === 'retained')) {
        // 原提交结果未确认时，继续沿原身份核对。
        retainUnknownSubmission(submitted);
        if (recovered) reconcileRecoveredSubmission(recovered, conversationId);
      }
      if (!request.completed && disposition === 'not_admitted') {
        clearMessageSubmissionRecovery(submissionAccount);
        setPendingMessage(current => current?.key === submitted.key ? null : current);
        setDrafts(current => {
          const restored = restoreSubmittedDraft(current, submitted);
          if (!(reason instanceof BusinessWorkbenchApiError) || reason.status !== 409 || reason.code !== 'TASK_CONFLICT') return restored;
          const value = restored[conversationId];
          return value?.key === submitted.key ? { ...restored, [conversationId]: {
            ...value, key: newMessageKey(), submittedSelection: undefined } } : restored;
        });
      }
      const adopted = !responseReceived && request.completed;
      if (isSelected(conversationId)) {
        setError(adopted ? '' : responseReceived ? { kind: 'history', message: `消息已完成，读取更新失败：${messageError}` } : messageError);
      }
    } finally {
      if (inFlightSubmission.current === request) inFlightSubmission.current = null;
      // 迟到的原会话请求不能把删除后新对话的发送状态解除。
      if (isAccountCurrent()) {
        // 原提交已获完成确认时，结算时撤下临时消息；正文重读失败不保留提交锁。
        if (request.completed) {
          if (pendingRef.current?.key === submitted.key) pendingRef.current = null;
          setPendingMessage(current => current?.key === submitted.key ? null : current);
        }
        setSendState(current => current?.key === submitted.key ? null : current);
      }
    }
  }
  useEffect(() => {
    const changed = () => {
      recoveryPollController.current?.abort();
      if (!document.hidden) setRecoveryPollEpoch(value => value + 1);
    };
    document.addEventListener('visibilitychange', changed);
    return () => document.removeEventListener('visibilitychange', changed);
  }, []);

  const watchRecovery = useCallback(({
    selectedId, isCurrent: currentAccount, isReading, refreshConversation, recoverMissingConversation, invalidateDetail,
  }: RecoveryTarget) => {
    const recovery = recoveredSubmission;
    if (!recovery || recoveredRef.current?.key !== recovery.key || terminalRecoveryKey.current === recovery.key
      || recoveryDeadlineReached || selectedId !== recovery.conversationId || document.hidden) return;
    const controller = new AbortController();
    recoveryPollController.current = controller;
    const accountGeneration = client.sessionGeneration;
    let timer: number | undefined;
    let deadlineTimer: number | undefined;
    let refreshedCompletionSignature = '';
    const isSelectedRecovery = () => currentAccount()
      && client.sessionGeneration === accountGeneration && client.sessionAccount === recovery.account
      && isReading(recovery.conversationId)
      && recoveredRef.current?.key === recovery.key;
    const isCurrent = () => !controller.signal.aborted && isSelectedRecovery();
    deadlineTimer = window.setTimeout(() => {
      if (!isSelectedRecovery() || recoveryPollController.current !== controller) return;
      setRecoveryStatus('unknown');
      setRecoveryDeadlineReached(true);
      setRecoveryReadError('核对超过45秒仍未完成，请稍后重新核对。');
      controller.abort();
    }, RECOVERY_POLL_DEADLINE_MS);
    const wait = () => new Promise<void>(resolve => {
      if (controller.signal.aborted) { resolve(); return; }
      // 正常唤醒也释放取消监听，避免已结束的等待闭包保留到整轮恢复结束。
      const finish = () => {
        if (timer !== undefined) window.clearTimeout(timer);
        timer = undefined;
        controller.signal.removeEventListener('abort', finish);
        resolve();
      };
      timer = window.setTimeout(finish, RECOVERY_POLL_INTERVAL_MS);
      controller.signal.addEventListener('abort', finish, { once: true });
    });
    const poll = async () => {
      setRecoveryStatus('checking'); setRecoveryReadError(''); setRecoveryDeadlineReached(false);
      for (let attempt = 0; attempt < RECOVERY_POLL_ATTEMPTS; attempt += 1) {
        await wait();
        if (!isCurrent()) return;
        try {
          // 恢复轮询只核对原提交身份；不得覆盖已加载历史，也不得抢占正常详情读取。
          const nextDetail = await client.readConversation(recovery.conversationId, undefined, recovery.key, controller.signal);
          if (!isCurrent()) return;
          setRecoveryReadError('');
          if (messageSubmissionDisposition(nextDetail, recovery.conversationId) === 'completed') {
            const assistantId = nextDetail.submission?.assistant_message_id;
            setRecoveryStatus('completed_pending_history');
            if (assistantId) {
              // 只在完成身份或可见性变化时，使用唯一的正文重授权路径恢复当前阅读窗口。
              const signature = `${assistantId}:${Boolean(nextDetail.messages?.some(item => item.message_id === assistantId))}`;
              if (refreshedCompletionSignature !== signature) {
                refreshedCompletionSignature = signature;
                await refreshConversation(recovery.conversationId, controller.signal);
              }
            }
          } else {
            reconcileRecoveredSubmission(nextDetail, recovery.conversationId);
          }
          if (!isCurrent()) return;
          if (terminalRecoveryKey.current === recovery.key) return;
        } catch (reason) {
          if (!isCurrent()) return;
          if (await recoverMissingConversation(recovery.conversationId, reason) || !isCurrent()) return;
          setRecoveryStatus('unknown'); setRecoveryReadError(publicError(reason));
          if (reason instanceof BusinessWorkbenchApiError && [403, 404].includes(reason.status)) {
            // 原提交失权或关联投影不可用时撤下旧正文，保留原身份供显式重新核对。
            invalidateDetail();
            if (deadlineTimer !== undefined) window.clearTimeout(deadlineTimer);
            controller.abort();
            return;
          }
        }
      }
      if (isCurrent()) setRecoveryStatus('unknown');
    };
    void poll();
    return () => {
      if (timer !== undefined) window.clearTimeout(timer);
      if (deadlineTimer !== undefined) window.clearTimeout(deadlineTimer);
      controller.abort();
      if (recoveryPollController.current === controller) recoveryPollController.current = null;
    };
  }, [client, client.sessionGeneration, recoveredSubmission?.key, recoveryPollEpoch, recoveryDeadlineReached,
    reconcileRecoveredSubmission]);

  const recoveryConversation = useCallback(() => recoveredRef.current?.conversationId, []);
  return {
    draftFor: (id: string) => id ? drafts[id] : blankDraft,
    editDraft, consumeUpload, switchDraft, pendingMessage, sendState, recoveredSubmission,
    recoveryStatus, recoveryDeadlineReached, recoveryTaskTarget, recoveryNotice, recoveryReadError,
    clearRecoveredSubmission, restartRecovery, originalConversationId, submit, watchRecovery,
    isRecovering: () => recoveredRef.current !== null,
    isSubmitting: () => inFlightSubmission.current !== null,
    recoveryConversation,
    resetSubmissions, forgetSubmission, receiptFor,
  };
}
