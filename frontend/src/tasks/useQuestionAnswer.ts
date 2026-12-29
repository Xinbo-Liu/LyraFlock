/** 会话卡片与任务详情共用补答受理；未知结果只核对原幂等身份，不自动重发。 */
import { useEffect, useRef, useState } from 'react';
import { BusinessWorkbenchApiClient, isConversationNotFound, type TaskRound } from '../api/client';
import { attachmentFailure, firstAttachmentIssue, prepareAttachmentSelection } from '../api/attachmentFiles';
import { messageSubmissionDisposition } from '../shared/messageSubmission';
import { publishWorkbenchChange } from '../shared/workbenchChanges';
import { taskError } from './taskStatus';
import { sameTaskInputTarget, taskInputTarget, type AnswerTaskTarget } from './taskInputTarget';
import { clearConversationTaskInputRecoveries, clearTaskInputRecovery, readTaskInputRecovery, saveTaskInputRecovery, type TaskInputRecovery } from './taskInputRecovery';

type ReplyFile = { key: string; file: File };
type Draft = { text: string; optionId: string | null; target: AnswerTaskTarget; key: string; files: ReplyFile[] };

export function useQuestionAnswer(client: BusinessWorkbenchApiClient, conversationId: string,
  taskRef: string, round: TaskRound | null, visible: boolean) {
  const [draft, setDraft] = useState<Draft | null>(null);
  const [pending, setPending] = useState<TaskInputRecovery | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const request = useRef<AbortController | null>(null);
  const account = client.sessionAccount;
  const generation = client.sessionGeneration;
  const scope = `${conversationId}:${taskRef}`;
  const [owner, setOwner] = useState({ client, generation, scope });
  const owned = owner.client === client && owner.generation === generation && owner.scope === scope;
  const current = useRef({ client, generation, scope, visible });
  current.current = { client, generation, scope, visible };
  const target = round?.is_current && !round.question_answer ? taskInputTarget(round) : null;
  const stale = draft !== null && !sameTaskInputTarget(draft.target, target);

  useEffect(() => {
    setDraft(null); setError(''); setBusy(false);
    setOwner({ client, generation, scope });
    setPending(readTaskInputRecovery(account, taskRef));
    return () => { request.current?.abort(); request.current = null; };
  }, [client, generation, account, scope]);
  useEffect(() => {
    const resume = () => {
      if (!visible || document.hidden) request.current?.abort();
      else setPending(previous => readTaskInputRecovery(account, taskRef) ?? previous);
    };
    resume(); document.addEventListener('visibilitychange', resume);
    return () => document.removeEventListener('visibilitychange', resume);
  }, [visible, account, taskRef, client, generation, scope]);

  function edit(text: string, optionId: string | null, files = !stale ? draft?.files ?? [] : []) {
    if (!owned || !target || pending || busy || !visible || document.hidden) return;
    setDraft({ text, optionId, target, files,
      key: `idem_task_${crypto.randomUUID().replaceAll('-', '')}` });
    setError('');
  }

  function addFiles(files: File[]) {
    const active = stale ? null : draft;
    const existing = active?.files ?? [];
    const selection = prepareAttachmentSelection(files, existing.length);
    if (selection.issue) {
      const issue = selection.issue;
      setError('filename' in issue ? `${issue.filename}：${issue.message}` : issue.message);
      return;
    }
    const added = selection.files.map(file => ({ file, key: `idem_task_${crypto.randomUUID().replaceAll('-', '')}` }));
    edit(active?.text ?? '', active?.optionId ?? null, [...existing, ...added]);
  }

  async function submit() {
    if (!owned || request.current || busy || !visible || document.hidden || !conversationId) return;
    // 另一个已挂载卡片可能已提交；发送前重新核对标签页的原身份。
    const recovery = readTaskInputRecovery(account, taskRef) ?? pending;
    if (!recovery && (!target || !draft || stale || (!draft.optionId && !draft.text.trim() && !draft.files.length))) return;
    const controller = new AbortController(); request.current = controller;
    const valid = () => !controller.signal.aborted && request.current === controller
      && current.current.client === client && current.current.generation === generation
      && client.sessionGeneration === generation && current.current.scope === scope
      && current.current.visible && !document.hidden;
    const changed = () => publishWorkbenchChange({ kind: 'tasks_changed', account,
      conversationId, taskRef: taskRef });
    const accepted = (key: string) => {
      clearTaskInputRecovery(account, taskRef, key);
      setPending(readTaskInputRecovery(account, taskRef)); setDraft(null); setError(''); changed();
    };
    const unavailable = () => {
      clearConversationTaskInputRecoveries(account, conversationId); setPending(null); setDraft(null);
      setError('原会话已不可用，补答核对身份已清除。');
      publishWorkbenchChange({ kind: 'conversation_deleted', account, conversationId });
    };
    const reconcile = async (submission: TaskInputRecovery) => {
      const reading = new AbortController();
      let rejectCancelled!: (reason: unknown) => void;
      let timeout: ReturnType<typeof setTimeout> | undefined;
      const cancelled = new Promise<never>((_, reject) => { rejectCancelled = reject; });
      const stop = () => { reading.abort(); rejectCancelled(new DOMException('核对已取消', 'AbortError')); };
      controller.signal.addEventListener('abort', stop, { once: true });
      try {
        const deadline = new Promise<never>((_, reject) => {
          timeout = setTimeout(() => { reading.abort(); reject(new Error('核对超过45秒，原补答结果仍未确认，请稍后重试。')); }, 45_000);
        });
        const detail = await Promise.race([
          client.readConversation(submission.conversationId, undefined, submission.key, reading.signal), deadline, cancelled
        ]);
        return messageSubmissionDisposition(detail, submission.conversationId);
      } finally { clearTimeout(timeout); controller.signal.removeEventListener('abort', stop); }
    };
    const resolve = (submission: TaskInputRecovery, disposition: ReturnType<typeof messageSubmissionDisposition>) => {
      if (disposition === 'completed') accepted(submission.key);
      else if (disposition === 'not_admitted') {
        clearTaskInputRecovery(account, taskRef, submission.key); setPending(readTaskInputRecovery(account, taskRef));
        setError('原补答已确认未受理，请核对当前问题后重新提交。'); changed();
      } else setError('原补答结果仍未确认，请稍后核对原提交。');
    };
    setBusy(true); setError('');
    let submitted = recovery;
    try {
      if (recovery) {
        setPending(recovery);
        const disposition = await reconcile(recovery);
        if (valid()) resolve(recovery, disposition);
        return;
      }
      if (!draft) return;
      const issue = await firstAttachmentIssue(draft.files);
      if (!valid()) return;
      if (issue) { setError(`${issue.filename}：${issue.message}`); return; }
      const refs: string[] = [];
      for (const entry of draft.files) {
        try { refs.push(await client.uploadAttachment(conversationId, entry.file, entry.key, controller.signal)); }
        catch (reason) {
          if (isConversationNotFound(reason)) throw reason;
          const problem = attachmentFailure(entry.file.name, reason, '上传未完成，请检查连接后再次提交。');
          if (valid()) setError(`${problem.filename}：${problem.message}${problem.trace ? `（追踪：${problem.trace}）` : ''}`);
          return;
        }
        if (!valid()) return;
      }
      submitted = { conversationId, key: draft.key, interaction: draft.target };
      if (!saveTaskInputRecovery(account, taskRef, submitted)) {
        setError('无法保存补答核对身份，回答尚未发送。请恢复当前标签页的会话存储后重试。'); return;
      }
      setPending(submitted);
      await client.sendMessage(conversationId, undefined, draft.key, undefined,
        { ...draft.target, answer: { selected_option_id: draft.optionId, text: draft.text } }, controller.signal,
        undefined, undefined, refs.length ? refs : undefined);
      if (valid()) accepted(submitted.key);
    } catch (reason) {
      if (!valid()) return;
      if (isConversationNotFound(reason)) {
        unavailable(); return;
      }
      if (submitted && !recovery) {
        try {
          const disposition = await reconcile(submitted);
          if (valid()) resolve(submitted, disposition);
          return;
        } catch (readError) {
          if (valid() && isConversationNotFound(readError)) { unavailable(); return; }
          // 读取失败不证明未受理；保留原身份供用户继续核对。
          if (valid()) setError(`原补答尚未确认：${taskError(readError)}`);
          return;
        }
      }
      if (valid()) setError(taskError(reason));
    } finally {
      if (request.current === controller) { request.current = null; setBusy(false); }
    }
  }
  function endReconciliation() {
    if (!pending || busy || request.current) return;
    clearTaskInputRecovery(account, taskRef, pending.key);
    setPending(readTaskInputRecovery(account, taskRef)); setDraft(null);
    setError('已结束核对。原补答仍可能已受理，请刷新任务状态后核对记录。');
    publishWorkbenchChange({ kind: 'tasks_changed', account, conversationId, taskRef });
  }
  // 正文暂时重读不清空当前草稿；新问题不显示或自动采用旧问题的输入。
  const displayedDraft = owned && draft?.target.question_step_ref === round?.question_step_ref ? draft : null;
  return { draft: displayedDraft, pending: owned ? pending : null, busy: owned && busy,
    error: owned ? error : '', stale: owned && stale, canAnswer: owned && target !== null, edit, addFiles, submit, endReconciliation };
}
