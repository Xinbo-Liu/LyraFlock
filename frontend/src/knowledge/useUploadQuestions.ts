/** 按原上传操作跟踪文件回执，以同一会话和幂等键核对问题。受理后清空暂存正文。 */
import { useEffect, useRef, useState } from 'react';
import { BusinessWorkbenchApiError, isConversationNotFound, newMessageKey, type UploadQuestionSelection } from '../api/client';
import type { KnowledgeUploadClient } from '../api/knowledgeClient';
import { messageSubmissionDisposition } from '../shared/messageSubmission';
import type { useKnowledgeRequests } from './useKnowledgeRequests';
import { failure } from './knowledgeViews';
import type { UploadActivity, UploadConversation } from './uploadActivity';

type UploadQuestion = {
  key: string; session: symbol; text: string; selection: UploadQuestionSelection;
  batchRef: string; receipts: Record<number, string | null>;
  phase: 'receiving' | 'submitting' | 'unconfirmed' | 'not_admitted' | 'saved' | 'unavailable';
  conversationId?: string; options?: UploadConversation['options'];
  onSaved?: (conversationId: string, question: string) => void; error?: string;
};

export function hasSavedUploadQuestion(item: UploadQuestion) {
  return item.phase === 'saved' && Object.values(item.receipts).every(Boolean);
}

export function useUploadQuestions(client: KnowledgeUploadClient, requests: ReturnType<typeof useKnowledgeRequests>,
  activities: UploadActivity[], panelOpen: boolean) {
  const [items, setItems] = useState<UploadQuestion[]>([]);
  const sending = useRef(new Set<string>());
  const current = items.filter(item => item.session === requests.key);
  const update = (key: string, changes: Partial<UploadQuestion>) => {
    setItems(rows => rows.map(item => item.key === key ? { ...item, ...changes } : item));
  };
  async function send(item: UploadQuestion) {
    if (item.session !== requests.key || sending.current.has(item.key)) return;
    sending.current.add(item.key);
    const request = requests.begin(`upload-question:${item.key}`);
    update(item.key, { phase: 'submitting', error: undefined });
    let conversationId = item.conversationId;
    try {
      conversationId ??= (await client.createConversation()).conversation_id;
      if (!request.current()) return;
      update(item.key, { conversationId });
      let checkSubmission = item.phase === 'unconfirmed' && Boolean(item.conversationId);
      if (!checkSubmission) {
        try {
          const receipt = await client.sendUploadQuestion(conversationId, item.text, item.key, item.selection, request.signal, item.options);
          if (receipt.conversation_id !== conversationId || !receipt.message_id || receipt.finish_reason !== 'task_handoff'
              || !receipt.display?.cards?.some(card => card.task_ref)) throw new Error('会话受理回执不完整');
        } catch (reason) {
          if (!(reason instanceof BusinessWorkbenchApiError) || reason.status !== 409 || reason.code !== 'TASK_CONFLICT') throw reason;
          checkSubmission = true;
        }
      }
      if (!request.current()) return;
      if (checkSubmission) {
        const detail = await client.readConversation(conversationId, undefined, item.key, request.signal, 1);
        if (!request.current()) return;
        const disposition = messageSubmissionDisposition(detail, conversationId);
        if (disposition !== 'completed') {
          update(item.key, { phase: disposition === 'not_admitted' ? 'not_admitted' : 'unconfirmed' });
          return;
        }
      }
      update(item.key, { phase: 'saved', text: '', onSaved: undefined });
    } catch (reason) {
      if (request.current()) update(item.key, conversationId && isConversationNotFound(reason)
        ? { phase: 'unavailable', text: '', onSaved: undefined } : { phase: 'unconfirmed', error: failure(reason) });
      return;
    } finally {
      sending.current.delete(item.key);
      if (request.current()) requests.cancel(`upload-question:${item.key}`);
    }
    item.onSaved?.(conversationId, item.text);
  }
  useEffect(() => {
    for (const item of current) {
      if (item.phase !== 'receiving') continue;
      const received = Object.values(item.receipts);
      if (item.selection.operation_refs.every(ref => received.includes(ref))) void send(item);
    }
  }, [items, requests.key]);
  useEffect(() => { setItems(rows => rows.filter(item => item.session === requests.key)); }, [requests.key]);
  useEffect(() => {
    if (panelOpen || !items.length) return;
    const pending = new Set(activities.filter(file => !file.savedVersionRef).map(file => file.batchRef));
    const retain = (item: UploadQuestion) => !hasSavedUploadQuestion(item) || pending.has(item.batchRef);
    if (items.some(item => !retain(item))) setItems(rows => rows.filter(retain));
  }, [panelOpen, activities, items]);
  return {
    items: current,
    add(text: string, target: UploadQuestionSelection['target'], files: UploadActivity[], batchRef: string, conversation?: UploadConversation) {
      const selection = { target, operation_refs: (target === 'one' ? files.slice(0, 1) : files).map(file => file.operationRef) };
      const receipts = Object.fromEntries(files.map((file, index) => [file.request?.batch_position ?? index, null]));
      const submittedFiles = files.flatMap(item => item.file ? [item.file] : []);
      setItems(rows => [...rows, { key: newMessageKey(), session: requests.key, text, selection,
        batchRef, receipts, phase: 'receiving', conversationId: conversation?.id,
        onSaved: conversation && ((id, question) => conversation.onSaved(id, question, submittedFiles)), options: conversation?.options }]);
    },
    received(operationRef: string, batchRef?: string | null, position?: number | null) {
      if (!batchRef || position == null) return;
      setItems(rows => {
        const waiting = (item: UploadQuestion) => item.session === requests.key && item.batchRef === batchRef && item.receipts[position] === null;
        if (!rows.some(waiting)) return rows;
        // 修正未收到的余件可以补足原批位，提问所选的操作身份始终由 selection 保留。
        return rows.map(item => waiting(item) ? { ...item, receipts: { ...item.receipts, [position]: operationRef } } : item);
      });
    },
    retry: (item: UploadQuestion) => { if (item.phase === 'unconfirmed') void send(item); },
    dismiss(item: UploadQuestion) {
      if (sending.current.has(item.key)) return;
      setItems(rows => rows.filter(row => row.key !== item.key || row.session !== requests.key
        || row.phase !== item.phase || row.phase === 'submitting' || row.phase === 'unconfirmed'));
    },
  };
}
