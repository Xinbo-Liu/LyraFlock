/** 文档诊断构建和独立使用规则共用准备逻辑；管理命令身份与未知结果由资料工作台保存。 */
import type { KnowledgeClient } from '../api/knowledgeClient';
import { useCallback, useEffect, useRef, useState } from 'react';
import {
  BusinessWorkbenchApiError, newOperationRef,
  type CatalogItem, type KnowledgeMutation, type KnowledgeOperation, type SourceUseTerms
} from '../api/client';
import { useKnowledgeRequests } from '../knowledge/useKnowledgeRequests';
import type { KnowledgeMutationResult, KnowledgeSettlement } from '../knowledge/useKnowledgeMutation';
import { useOperationObservation, type KnowledgeOperations } from '../knowledge/useKnowledgeOperations';

export type UsageMutation = Extract<KnowledgeMutation, {
  name: 'businessWorkbenchKnowledgeConfirmUse' | 'businessWorkbenchKnowledgeSetUsageRule';
}>;
export type UsageSubmit = (request: UsageMutation) => Promise<KnowledgeMutationResult>;
type PendingVersion = CatalogItem<'pending_use'>;
type Drafts = Record<string, SourceUseTerms | null>;
type UsageEditor = { kind: 'rule' } | { kind: 'exception'; item: PendingVersion };
type EditingSession = UsageEditor & { owner: symbol; key: symbol; ruleRevision: string };

async function readPending(client: Pick<KnowledgeClient, 'catalog'>, spaceRef: string, sourceRef: string | undefined,
  request: { signal: AbortSignal; current: () => boolean }): Promise<PendingVersion[]> {
  const items: PendingVersion[] = [], versions = new Set<string>(), cursors = new Set<string>();
  let after: string | undefined;
  do {
    const page = await client.catalog('pending_use', {
      space_ref: spaceRef, subject_ref: sourceRef, after_ref: after
    }, request.signal);
    if (!request.current()) return [];
    for (const item of page.items) {
      if (versions.has(item.source_version_ref)) throw new Error('资料版本目录已变化，请刷新后重新核对。');
      versions.add(item.source_version_ref); items.push(item);
    }
    after = page.next_after_ref ?? undefined;
    if (after && (!page.items.length || cursors.has(after))) {
      throw new Error('资料目录没有前进，请刷新后重新核对。');
    }
    if (after) cursors.add(after);
  } while (after);
  return items;
}

function versionIdentity(items: PendingVersion[]): string {
  return items.map(item => item.source_version_ref).sort().join(',');
}

function confirmationWaitingMessage(state: KnowledgeOperation['state']): string {
  return state === 'result_unknown' ? '本批使用确认结果未知，请查看原操作并对账后继续准备。'
    : '使用规则仍在应用中，请查看原操作；完成后继续准备。';
}

export function useUsagePreparation({ client, observer, space, disabled, available = true, onSubmit, focusSourceRef, acceptedOperationRef, settlement }: {
  client: Pick<KnowledgeClient, 'catalog' | 'sessionGeneration'>; space: CatalogItem<'space'>; disabled: boolean; available?: boolean;
  observer: KnowledgeOperations;
  onSubmit: UsageSubmit; focusSourceRef?: string; acceptedOperationRef?: string;
  settlement?: KnowledgeSettlement;
}) {
  const spaceRef = space.space_ref;
  const requests = useKnowledgeRequests(client, `${spaceRef}:${focusSourceRef ?? 'all'}`);
  const [snapshot, setSnapshot] = useState<{ owner: symbol; items: PendingVersion[] } | null>(null);
  const items = snapshot?.owner === requests.key ? snapshot.items : null;
  const [drafts, setDrafts] = useState<Drafts>({});
  const draftValues = useRef<Drafts>({});
  const [editorState, setEditorState] = useState<EditingSession | null>(null);
  const editorSession = useRef<EditingSession | null>(null);
  const editor = editorState?.owner === requests.key
    && (editorState.kind !== 'rule' || editorState.ruleRevision === space.usage_rule_revision) ? editorState : null;
  const [editRevision, setEditRevision] = useState(0);
  const [error, setError] = useState('');
  const [loadError, setLoadError] = useState('');
  const [loading, setLoading] = useState(false);
  const [preparingOwner, setPreparingOwner] = useState<symbol | null>(null);
  const preparing = preparingOwner === requests.key;
  const [operationRef, setOperationRef] = useState('');
  const inFlight = useRef<symbol | null>(null);
  const unfinished = useRef('');
  const observedRef = operationRef || acceptedOperationRef;
  const observation = useOperationObservation(observer, observedRef);
  const lastProps = useRef({ disabled, available, owner: requests.key });
  lastProps.current = { disabled: disabled || !available, available, owner: requests.key };

  const refresh = useCallback(async (clearError = true) => {
    if (!lastProps.current.available) return;
    const request = requests.begin('usage-directory');
    const current = () => request.current() && lastProps.current.available;
    setLoading(true); setLoadError(''); if (clearError) setError('');
    try {
      const pending = await readPending(client, spaceRef, focusSourceRef, { ...request, current });
      if (current()) setSnapshot({ owner: requests.key, items: pending });
    } catch (reason) {
      if (current()) {
        setSnapshot(null); setLoadError(reason instanceof Error ? reason.message : '暂时无法读取资料用途。');
      }
    } finally { if (request.current()) setLoading(false); }
  }, [client, spaceRef, focusSourceRef, requests]);
  useEffect(() => {
    if (available) void refresh(false);
    else { requests.cancel('usage-directory'); requests.cancel('usage-preparation'); setLoading(false); }
  }, [refresh, space.access_revision, space.usage_rule_revision, acceptedOperationRef, available, requests]);
  useEffect(() => available && observedRef ? observer.retain(observedRef, spaceRef) : undefined,
    [observer, observedRef, spaceRef, available]);
  useEffect(() => {
    if (settlement?.status !== 'rejected' || unfinished.current !== settlement.operationRef) return;
    unfinished.current = ''; setOperationRef(''); setError(settlement.message);
  }, [settlement]);
  useEffect(() => {
    const operation = observation.operation;
    if (!available || !operation || preparing
        || operation.space_ref !== spaceRef || operation.command_type !== 'source.rights.confirm.v1') return;
    if (!unfinished.current && !operationRef && operation.operation_ref === acceptedOperationRef
        && ['accepted', 'running', 'result_unknown'].includes(operation.state)) {
      unfinished.current = operation.operation_ref; setOperationRef(operation.operation_ref);
      setError(confirmationWaitingMessage(operation.state));
    }
    if (unfinished.current !== operation.operation_ref) return;
    if (operation.state === 'succeeded') {
      unfinished.current = ''; setOperationRef(''); setError(''); void refresh(false);
    } else if (operation.state === 'failed_retryable' || operation.state === 'failed_terminal') {
      unfinished.current = '';
      void refresh(false); setError('本次使用确认未成功，请查看处理详情。');
    }
  }, [observation.operation, preparing, available, spaceRef, refresh, operationRef, acceptedOperationRef]);
  useEffect(() => {
    draftValues.current = {}; setDrafts({}); setEditRevision(0); setOperationRef(''); unfinished.current = '';
    editorSession.current = null; setEditorState(null);
  }, [requests.key]);
  useEffect(() => {
    if (editorSession.current?.kind === 'rule'
        && editorSession.current.ruleRevision !== space.usage_rule_revision) {
      editorSession.current = null; setEditorState(null);
    }
  }, [space.usage_rule_revision]);

  function activeEditor() {
    return editorSession.current?.owner === requests.key ? editorSession.current : null;
  }

  function beginEdit(value: UsageEditor) {
    if (lastProps.current.owner !== requests.key || lastProps.current.disabled
        || inFlight.current === requests.key || activeEditor()) return false;
    const editing = { ...value, owner: requests.key, key: Symbol(), ruleRevision: space.usage_rule_revision };
    editorSession.current = editing; setEditorState(editing); return true;
  }

  function cancelEdit(key: symbol) {
    if (lastProps.current.owner !== requests.key || activeEditor()?.key !== key) return false;
    editorSession.current = null; setEditorState(null); return true;
  }

  function changeDraft(reference: string, terms: SourceUseTerms | null | undefined, editorKey?: symbol) {
    if (lastProps.current.owner !== requests.key || lastProps.current.disabled || inFlight.current === requests.key
        || (editorKey ? activeEditor()?.key !== editorKey : Boolean(activeEditor()))) return false;
    const updated = { ...draftValues.current };
    if (terms === undefined) delete updated[reference];
    else updated[reference] = terms;
    draftValues.current = updated; setDrafts(updated);
    setEditRevision(value => value + 1);
    return true;
  }

  function changeAllDrafts(terms: null | undefined) {
    if (lastProps.current.owner !== requests.key || lastProps.current.disabled || !items
        || inFlight.current === requests.key || activeEditor()) return;
    const updated = { ...draftValues.current };
    for (const item of items) {
      if (terms === undefined) delete updated[item.source_version_ref];
      else updated[item.source_version_ref] = terms;
    }
    draftValues.current = updated; setDrafts(updated);
    setEditRevision(value => value + 1);
  }

  async function saveRule(terms: SourceUseTerms | null, editorKey: symbol, autoPublish = false): Promise<boolean> {
    if (lastProps.current.owner !== requests.key || lastProps.current.disabled || inFlight.current === requests.key
        || activeEditor()?.key !== editorKey || activeEditor()?.kind !== 'rule') return false;
    setEditRevision(value => value + 1);
    const result = await onSubmit({ name: 'businessWorkbenchKnowledgeSetUsageRule', parameters: { space_ref: spaceRef }, body: {
      operation_ref: newOperationRef(), expected_access_revision: space.access_revision,
      expected_rule_revision: space.usage_rule_revision, terms, ...(autoPublish ? { auto_publish_new_sources: true } : {})
    } });
    if (result.status === 'accepted') cancelEdit(editorKey);
    else if (lastProps.current.owner === requests.key) setError(result.message);
    return result.status === 'accepted';
  }

  function canProceed() {
    return lastProps.current.owner === requests.key && !lastProps.current.disabled
      && inFlight.current !== requests.key && !activeEditor() && items !== null && !loading;
  }

  async function prepare(): Promise<boolean> {
    if (!canProceed() || items === null) return false;
    const plannedDrafts = draftValues.current;
    inFlight.current = requests.key; setPreparingOwner(requests.key); setError('');
    const request = requests.begin('usage-preparation');
    const current = () => request.current() && lastProps.current.available;
    try {
      // 继续原操作时只读取其结果，不重新发送已受理的批次。
      const previous = unfinished.current;
      if (previous) {
        try {
          const status = await observer.read(previous, spaceRef);
          if (!current()) return false;
          if (status.space_ref === spaceRef && status.command_type === 'source.rights.confirm.v1'
              && !['succeeded', 'failed_retryable', 'failed_terminal'].includes(status.state)) {
            unfinished.current = previous; setOperationRef(previous);
            setError(confirmationWaitingMessage(status.state)); return false;
          }
          if (status.space_ref !== spaceRef || status.command_type !== 'source.rights.confirm.v1')
            throw new Error('操作结果与本次使用确认不一致，请核对原操作。');
          unfinished.current = '';
        } catch (reason) {
          if (!current()) return false;
          if (!(reason instanceof BusinessWorkbenchApiError) || reason.status !== 404) throw reason;
          setError('原请求尚未查到受理记录，请先核对或重传原请求。'); return false;
        }
      }
      const page = await client.catalog('space', { space_ref: spaceRef }, request.signal);
      if (!current()) return false;
      let currentSpace = page.items.find(item => item.space_ref === spaceRef);
      if (!currentSpace) throw new Error('当前空间暂不可管理，请刷新空间状态。');
      if (currentSpace.pending_access_revision) {
        throw new Error('访问状态尚未完成发布，请核对相关操作，发布完成后再继续。');
      }
      const pending = await readPending(client, spaceRef, focusSourceRef, { ...request, current });
      if (!current()) return false;
      setSnapshot({ owner: requests.key, items: pending });
      if (versionIdentity(pending) !== versionIdentity(items)) {
        throw new Error('待处理资料已变化，请核对当前列表后继续准备。');
      }
      const selected = pending.filter(item => plannedDrafts[item.source_version_ref] !== null)
        .sort((left, right) => left.source_version_ref.localeCompare(right.source_version_ref));
      if (selected.length && currentSpace.usage_rule_revision !== space.usage_rule_revision) {
        throw new Error('空间规则已变化，请刷新后核对当前说明。');
      }
      // 使用窗口由服务端按实际确认时刻核验。
      if (selected.some(item => !(plannedDrafts[item.source_version_ref] ?? currentSpace?.usage_rule?.terms))) {
        throw new Error('请设置空间规则，或为资料补充单独说明；也可将其暂不纳入本次处理。');
      }
      const ruleRevision = currentSpace.usage_rule_revision;
      let index = 0;
      while (index < selected.length) {
        if (!current()) return false;
        const reference = newOperationRef();
        const confirmations: Extract<UsageMutation, { name: 'businessWorkbenchKnowledgeConfirmUse' }>['body']['confirmations'] = [];
        while (index < selected.length && confirmations.length < 50) {
          const item = selected[index];
          const candidate = { source_version_ref: item.source_version_ref, exception_terms: plannedDrafts[item.source_version_ref] ?? null };
          // 为服务端追加的命令封套及操作者身份保留空间；大段例外说明自动分批。
          if (confirmations.length && new TextEncoder().encode(JSON.stringify([...confirmations, candidate])).length > 60_000) break;
          confirmations.push(candidate); index += 1;
        }
        const result = await onSubmit({ name: 'businessWorkbenchKnowledgeConfirmUse', parameters: { space_ref: spaceRef }, body: {
          operation_ref: reference, expected_access_revision: currentSpace.access_revision,
          expected_rule_revision: ruleRevision, confirmations
        } });
        if (!current()) return false;
        if (result.status !== 'accepted') {
          unfinished.current = result.status === 'unknown' ? reference : '';
          setOperationRef(unfinished.current);
          setError(result.status === 'unknown' ? '提交结果尚未确认，请先核对原请求。' : result.message);
          return false;
        }
        unfinished.current = reference; setOperationRef(reference);
        const status = await observer.read(reference, spaceRef);
        if (!current()) return false;
        if (status.operation_ref !== reference || status.space_ref !== spaceRef || status.command_type !== 'source.rights.confirm.v1') {
          throw new Error('操作结果与本次使用确认不一致，请核对原操作。');
        }
        if (status.state !== 'succeeded') {
          if (status.state === 'failed_retryable' || status.state === 'failed_terminal') {
            unfinished.current = '';
            throw new Error('本批使用确认未成功，请查看原操作原因后重新准备。');
          }
          setError(confirmationWaitingMessage(status.state)); return false;
        }
        unfinished.current = '';
        const updated = await client.catalog('space', { space_ref: spaceRef }, request.signal);
        if (!current()) return false;
        currentSpace = updated.items.find(item => item.space_ref === spaceRef);
        if (!currentSpace || currentSpace.usage_rule_revision !== ruleRevision) {
          throw new Error('空间规则已变化；已完成的确认已保存，请刷新后核对剩余资料。');
        }
        if (currentSpace.pending_access_revision) {
          throw new Error('访问状态尚未完成发布，请核对相关操作，发布完成后再继续。');
        }
      }
      const remaining = await readPending(client, spaceRef, focusSourceRef, { ...request, current });
      if (!current()) return false;
      setSnapshot({ owner: requests.key, items: remaining }); setOperationRef('');
      if (remaining.some(item => plannedDrafts[item.source_version_ref] !== null)) {
        throw new Error('还有新到达或尚未完成确认的版本，请核对当前列表后继续准备。');
      }
      return true;
    } catch (reason) {
      if (current()) setError(reason instanceof Error ? reason.message : '暂时无法应用使用规则，请核对原操作。');
      return false;
    } finally {
      if (inFlight.current === requests.key) { inFlight.current = null; setPreparingOwner(null); }
    }
  }

  return { items, drafts, loading, preparing, error: error || loadError, operationRef,
    operation: operationRef ? observation.operation : null,
    editRevision, refresh, prepare, saveRule, changeDraft,
    changeAllDrafts, editor, beginEdit, cancelEdit,
    canProceed, preparationDisabled: !canProceed(),
    disabled: disabled || !available || preparing };
}
