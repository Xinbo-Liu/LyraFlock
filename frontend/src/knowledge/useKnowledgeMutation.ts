/** 管理命令保留原操作身份直到对账；回执属于登录账户，不随资料页面切换而丢失。 */
import type { KnowledgeClient } from '../api/knowledgeClient';
import { useEffect, useRef, useState } from 'react';
import { BusinessWorkbenchApiError, type KnowledgeMutation,
  type KnowledgeOperation } from '../api/client';
import { failure } from './knowledgeViews';
import { useKnowledgeRequests } from './useKnowledgeRequests';
import type { KnowledgeOperations } from './useKnowledgeOperations';

const pendingKey = 'lyraflock-workbench-pending-operation';
const savedEvent = 'lyraflock-workbench-operation-saved';
type Receipt = { operationRef: string; spaceRef: string };
export type KnowledgeSettlement = { operationRef: string; status: 'accepted' }
  | { operationRef: string; status: 'rejected'; message: string };
export type KnowledgeMutationResult =
  | { status: 'accepted'; operation: KnowledgeOperation }
  | { status: 'rejected' | 'unknown'; operationRef: string; message: string }
  | { status: 'blocked'; message: string };
type SavedOperation = { pending: KnowledgeMutation | null; receipt: Receipt | null; pendingReceipt: boolean };
function storageKey(account: string) { return `${pendingKey}:${encodeURIComponent(account)}`; }
function readSaved(account: string | null): SavedOperation {
  const empty = { pending: null, receipt: null, pendingReceipt: true };
  try {
    if (account === null) return empty;
    const saved = JSON.parse(sessionStorage.getItem(storageKey(account)) ?? 'null');
    const value = saved?.pending;
    const pending = typeof value?.name === 'string' && value.parameters && typeof value.parameters === 'object'
      && typeof value.body?.operation_ref === 'string' ? value as KnowledgeMutation : null;
    const receipt = typeof saved?.receipt?.operationRef === 'string' && typeof saved.receipt.spaceRef === 'string'
      ? saved.receipt as Receipt : null;
    return { pending, receipt, pendingReceipt: saved?.pendingReceipt !== false };
  } catch { return empty; }
}

export function useKnowledgeMutation(client: Pick<KnowledgeClient, 'sessionGeneration' | 'sessionAccount' | 'knowledgeMutation'>, owner: string, {
  onAccepted, onError, onRejected, onStorageFailure, onSettlement, operationObserver, recordReceipt = true,
}: { onAccepted?: (operation: KnowledgeOperation) => Promise<void>;
  onError: (message: string, reason?: unknown, command?: KnowledgeMutation) => void;
  onRejected?: (command: KnowledgeMutation) => Promise<void>; onStorageFailure: (reference: string) => void;
  onSettlement?: (settlement: KnowledgeSettlement) => void;
  operationObserver: KnowledgeOperations; recordReceipt?: boolean }) {
  const requests = useKnowledgeRequests(client, 'mutation');
  const viewRequests = useKnowledgeRequests(client, owner);
  const callbacks = useRef({ onAccepted, onError, onRejected, onStorageFailure, onSettlement });
  callbacks.current = { onAccepted, onError, onRejected, onStorageFailure, onSettlement };
  const [saved, setSaved] = useState(() => readSaved(client.sessionAccount));
  const currentSaved = useRef(saved); currentSaved.current = saved;
  const { pending, receipt } = saved;
  const [busy, setBusy] = useState(false);
  const [canResend, setCanResend] = useState(false);
  const [settlement, setSettlement] = useState<KnowledgeSettlement>();
  const submitting = useRef(false);
  useEffect(() => {
    // 文件库可在后台保留视图；同账户的回收页提交后同步原回执，防止旧视图覆盖新的待对账操作。
    const changed = (event: Event) => {
      const detail = (event as CustomEvent<{ account: string | null; saved: SavedOperation; settlement?: KnowledgeSettlement }>).detail;
      if (detail.account !== client.sessionAccount) return;
      currentSaved.current = detail.saved; setSaved(detail.saved); setCanResend(false);
      if (detail.settlement) { setSettlement(detail.settlement); callbacks.current.onSettlement?.(detail.settlement); }
    };
    window.addEventListener(savedEvent, changed);
    return () => window.removeEventListener(savedEvent, changed);
  }, [client]);
  function save(value: KnowledgeMutation | null, { receipt = currentSaved.current.receipt,
    pendingReceipt = currentSaved.current.pendingReceipt, settlement }: {
    receipt?: Receipt | null; pendingReceipt?: boolean; settlement?: KnowledgeSettlement;
  } = {}) {
    const next = { pending: value, receipt, pendingReceipt };
    currentSaved.current = next;
    setSaved(next); setCanResend(false);
    try {
      if (client.sessionAccount === null) return;
      if (value || receipt) sessionStorage.setItem(storageKey(client.sessionAccount), JSON.stringify({
        pending: value, receipt, ...(value ? { pendingReceipt } : {}),
      }));
      else sessionStorage.removeItem(storageKey(client.sessionAccount));
    } catch { callbacks.current.onStorageFailure(value?.body.operation_ref ?? receipt?.operationRef ?? ''); }
    // 结算身份同步给所有同账户消费者；活动关联不能依赖由哪个页面完成对账。
    window.dispatchEvent(new CustomEvent(savedEvent, { detail: { account: client.sessionAccount, saved: next, settlement } }));
  }
  function ownsPending(reference: string) {
    return currentSaved.current.pending?.body.operation_ref === reference;
  }
  async function mutate(value: KnowledgeMutation, beforeSubmit?: () => void): Promise<KnowledgeMutationResult> {
    if (submitting.current) return { status: 'blocked', message: '正在提交，请稍候。' };
    const original = currentSaved.current.pending;
    const keepReceipt = original ? currentSaved.current.pendingReceipt : recordReceipt;
    if (original) {
      if (!canResend || original.body.operation_ref !== value.body.operation_ref)
        return { status: 'blocked', message: '请先核对上一项操作的结果。' };
      value = original;
    }
    const origin = viewRequests.begin('submission-error');
    if (!origin.current()) return { status: 'blocked', message: '当前页面已变化，请重新核对。' };
    const request = requests.begin('submission');
    submitting.current = true; setBusy(true); setCanResend(false);
    callbacks.current.onError('');
    try {
      beforeSubmit?.(); save(value, { pendingReceipt: keepReceipt });
      let result: KnowledgeOperation;
      try { result = await client.knowledgeMutation(value.name, value.parameters, value.body); }
      catch (reason) {
        const unresolved: KnowledgeMutationResult = { status: 'unknown', operationRef: value.body.operation_ref, message: failure(reason) };
        if (!request.current() || !ownsPending(value.body.operation_ref)) return unresolved;
        if (origin.current()) callbacks.current.onError(failure(reason), reason, value);
        if (reason instanceof BusinessWorkbenchApiError && [400, 401, 403, 404, 409, 422].includes(reason.status)) {
          save(null, { settlement: { operationRef: value.body.operation_ref, status: 'rejected', message: failure(reason) } });
          try {
            if (origin.current() && reason.status !== 400 && reason.status !== 422)
              await callbacks.current.onRejected?.(value);
          } catch { /* 拒绝事实已结算；目录读取失败不改变本次受理结果。 */ }
          return { status: 'rejected', operationRef: value.body.operation_ref, message: failure(reason) };
        }
        return unresolved;
      }
      if (!request.current()) return { status: 'accepted', operation: result };
      // 另一页面可能已完成原操作对账并提交后续操作；迟到响应只能结算自己的未决身份。
      if (!ownsPending(value.body.operation_ref)) return { status: 'accepted', operation: result };
      operationObserver.adopt(result);
      save(null, { receipt: keepReceipt ? { operationRef: result.operation_ref, spaceRef: result.space_ref ?? '' } : currentSaved.current.receipt,
        settlement: { operationRef: value.body.operation_ref, status: 'accepted' } });
      // 原受理回执仍要登记；回调使用当前视图，不得恢复发起时已经离开的路由。
      try { await callbacks.current.onAccepted?.(result); }
      catch (reason) {
        if (origin.current()) callbacks.current.onError('操作已受理，页面暂未刷新：' + failure(reason), reason, value);
      }
      return { status: 'accepted', operation: result };
    } finally { submitting.current = false; if (request.current()) setBusy(false); }
  }
  async function reconcile() {
    const original = currentSaved.current.pending;
    const keepReceipt = currentSaved.current.pendingReceipt;
    if (!original || submitting.current) return;
    const origin = viewRequests.begin('submission-error');
    if (!origin.current()) return;
    const request = requests.begin('submission');
    submitting.current = true; setBusy(true); callbacks.current.onError('');
    try {
      const result = await operationObserver.read(original.body.operation_ref);
      if (!request.current() || !ownsPending(original.body.operation_ref)) return;
      save(null, { receipt: keepReceipt ? { operationRef: result.operation_ref, spaceRef: result.space_ref ?? '' } : currentSaved.current.receipt,
        settlement: { operationRef: original.body.operation_ref, status: 'accepted' } });
      await callbacks.current.onAccepted?.(result);
    } catch (reason) {
      if (!request.current() || !ownsPending(original.body.operation_ref)) return;
      setCanResend(reason instanceof BusinessWorkbenchApiError && reason.status === 404);
      if (origin.current()) callbacks.current.onError(failure(reason), reason, original);
    } finally { submitting.current = false; if (request.current()) setBusy(false); }
  }
  return { pending, receipt, settlement, busy, canResend, mutate, reconcile };
}
