/** 发布工作区只保存编辑与原请求身份；流程推进和完成判断均由服务端负责。 */
import type { KnowledgeClient } from '../api/knowledgeClient';
import { useEffect, useRef, useState } from 'react';
import { BusinessWorkbenchApiError, newOperationRef, type Publication, type PublicationDraft,
  type PublicationActionInput, type PublicationDraftInput, type PublicationStartInput, type SourceUseTerms } from '../api/client';
import { useKnowledgeResource } from '../knowledge/knowledgeResources';
import type { KnowledgeOperations } from '../knowledge/useKnowledgeOperations';
import { useKnowledgeRequests } from '../knowledge/useKnowledgeRequests';
import { failure, publicationNeedsRefresh } from '../knowledge/knowledgeViews';

type Pending = { kind: 'start'; body: PublicationStartInput } | { kind: 'action'; reference: string; body: PublicationActionInput };
export type PublicationSelection = Required<Omit<PublicationDraftInput, 'expected_revision'>>;

function writeOutcomeUnknown(reason: unknown) {
  return !(reason instanceof BusinessWorkbenchApiError) || reason.status === 0 || reason.status >= 500;
}

function sameTerms(left: SourceUseTerms | null, right: SourceUseTerms | null) {
  if (left === null || right === null) return left === right;
  return (Object.keys(left) as (keyof SourceUseTerms)[]).every(field => left[field] === right[field]);
}

function selectionOf(draft: PublicationDraft): PublicationSelection {
  return { mode: draft.selection.mode ?? 'all', included_version_refs: draft.selection.included_version_refs ?? [],
    excluded_version_refs: draft.selection.excluded_version_refs ?? [], conflicts: draft.selection.conflicts ?? [], remove_exception_refs: [] };
}

function matchesDraft(selection: PublicationSelection, draft: PublicationDraft) {
  const exceptions = new Set(draft.selection.exceptions?.map(item => item.source_version_ref));
  return selection.remove_exception_refs.every(ref => !exceptions.has(ref))
    && JSON.stringify({ ...selection, remove_exception_refs: [] }) === JSON.stringify(selectionOf(draft));
}

function readPending(key: string): Pending | null {
  try {
    const value = JSON.parse(sessionStorage.getItem(key) ?? 'null');
    if (value?.kind === 'start' && typeof value.body?.publication_ref === 'string'
      && typeof value.body?.snapshot_digest === 'string' && typeof value.body?.draft_revision === 'string') return value;
    if (value?.kind === 'action' && typeof value.reference === 'string' && typeof value.body?.command_ref === 'string'
      && typeof value.body?.expected_revision === 'string' && ['confirm', 'reconfirm', 'retry', 'stop'].includes(value.body?.action)) return value;
  } catch { /* 浏览器暂存不可读时，服务端活动发布仍可恢复。 */ }
  return null;
}

export function usePublicationWorkspace(client: KnowledgeClient, observer: KnowledgeOperations,
  spaceRef: string, open: boolean, publicationRef: string | undefined, onPublicationChange: (reference?: string) => void) {
  const key = `lyraflock-publication-request:${client.sessionAccount ?? ''}:${spaceRef}`;
  const [pending, setPending] = useState<Pending | null>(() => readPending(key));
  const [busy, setBusy] = useState(false), [error, setError] = useState('');
  // 路由持有页面身份；响应丢失时按原请求恢复，发送过程中不抢读尚未受理的引用。
  const reference = publicationRef ?? (!busy && pending ? pending.kind === 'start' ? pending.body.publication_ref : pending.reference : undefined);
  const [editing, setEditing] = useState<{ revision: string; selection: PublicationSelection } | null>(null);
  const inFlight = useRef(false);
  const unconfirmedException = useRef<{ key: string; version: string; baseline: string;
    revision: string; terms: SourceUseTerms | null } | null>(null);
  const available = useRef(open); available.current = open;
  const requests = useKnowledgeRequests(client, spaceRef);
  const viewRequests = useKnowledgeRequests(client, `${spaceRef}:${publicationRef ?? ''}`);
  const publicationChange = useRef(onPublicationChange); publicationChange.current = onPublicationChange;
  const run = useKnowledgeResource(observer, `${spaceRef}:publication:${reference ?? 'active'}`,
    signal => client.publication(spaceRef, reference, signal), publicationNeedsRefresh, open, true);
  const draft = useKnowledgeResource(observer, `${spaceRef}:publication-draft`,
    signal => client.publicationDraft(spaceRef, signal), () => false, open, true);
  const preflight = useKnowledgeResource(observer, `${spaceRef}:publication-preflight`,
    signal => client.publicationPreflight(spaceRef, signal), () => false, open, true);
  const policy = useKnowledgeResource(observer, `${spaceRef}:publication-policy`,
    signal => client.publicationPolicy(spaceRef, signal), () => false, open, true);
  const snapshot = preflight.data?.snapshot;
  const selection = editing?.selection ?? (draft.data ? selectionOf(draft.data) : undefined);
  // 保存响应丢失后，只有服务端确实采用了同一选择才清除本地编辑。
  useEffect(() => {
    if (editing && draft.data && matchesDraft(editing.selection, draft.data)) { setEditing(null); setError(''); }
  }, [draft.data, editing]);
  function editSelection(update: PublicationSelection | ((current: PublicationSelection) => PublicationSelection)) {
    if (!draft.data || inFlight.current) return;
    const baseline = draft.data;
    setEditing(current => {
      const value = typeof update === 'function' ? update(current?.selection ?? selectionOf(baseline)) : update;
      return matchesDraft(value, baseline) ? null
        : { revision: current?.revision ?? baseline.revision, selection: value };
    });
  }
  useEffect(() => {
    if (open && run.data && run.data.publication_ref !== publicationRef) onPublicationChange(run.data.publication_ref);
  }, [run.data?.publication_ref, publicationRef, onPublicationChange, open]);
  const savePending = (value: Pending | null) => {
    setPending(value);
    try { if (value) sessionStorage.setItem(key, JSON.stringify(value)); else sessionStorage.removeItem(key); }
    catch { setError('浏览器暂存不可用。请保留当前页面；已受理的发布仍会在后台继续。'); }
  };
  async function submit(value: Pending) {
    if (!available.current || inFlight.current) return;
    const origin = viewRequests.begin('publication-command');
    if (!origin.current()) return;
    inFlight.current = true; setBusy(true); setError(''); savePending(value);
    const request = requests.begin('publication-command');
    try {
      const result = value.kind === 'start' ? await client.startPublication(spaceRef, value.body)
        : await client.publicationAction(spaceRef, value.reference, value.body);
      if (!request.current()) return;
      savePending(null);
      // 原请求仍按所属空间结算；只有发起视图未切换时才更新当前发布地址。
      if (origin.current() && available.current) publicationChange.current(result.publication_ref);
      observer.resources.entry<Publication | null>(`${spaceRef}:publication:${result.publication_ref}`,
        signal => client.publication(spaceRef, result.publication_ref, signal), publicationNeedsRefresh).adopt(result);
      observer.resources.invalidate(`${spaceRef}:processing:`);
    } catch (reason) {
      if (!request.current()) return;
      if (reason instanceof BusinessWorkbenchApiError && [401, 403, 404, 409, 422].includes(reason.status)) {
        savePending(null); observer.resources.invalidate(`${spaceRef}:publication`);
      }
      if (origin.current()) setError(failure(reason));
    } finally { inFlight.current = false; if (request.current()) setBusy(false); }
  }
  async function updateDraft(send: (revision: string, signal: AbortSignal) => Promise<PublicationDraft>, exceptionRef?: string, expectedRevision?: string) {
    if (!available.current || !draft.data || draft.checking || draft.error || inFlight.current) return false;
    const revision = expectedRevision ?? editing?.revision ?? draft.data.revision;
    inFlight.current = true; setBusy(true); setError('');
    const request = requests.begin('publication-draft');
    try {
      const result = await send(revision, request.signal);
      if (!request.current()) return false;
      draft.adopt(result);
      if (exceptionRef) setEditing(value => value?.revision === revision ? { ...value, revision: result.revision } : value);
      observer.resources.invalidate(`${spaceRef}:publication-preflight`);
      if (exceptionRef) observer.resources.invalidate(`${spaceRef}:publication-exception:${exceptionRef}`);
      return true;
    } catch (reason) {
      if (request.current()) {
        setError(failure(reason));
        if (reason instanceof BusinessWorkbenchApiError && [401, 403, 404, 409].includes(reason.status))
          observer.resources.invalidate(`${spaceRef}:publication`);
        else if (writeOutcomeUnknown(reason)) {
          // 保存结果未知时核对服务端修订；明确拒绝的参数错误不触发额外读取。
          observer.resources.invalidate(`${spaceRef}:publication-draft`);
          observer.resources.invalidate(`${spaceRef}:publication-preflight`);
          if (exceptionRef) observer.resources.invalidate(`${spaceRef}:publication-exception:${exceptionRef}`);
        }
      }
      return false;
    }
    finally { inFlight.current = false; if (request.current()) setBusy(false); }
  }
  async function saveSelection() {
    if (!editing) return true;
    const saved = await updateDraft(revision => client.savePublicationDraft(spaceRef,
      { expected_revision: revision, ...editing.selection }));
    if (saved) setEditing(null);
    return saved;
  }
  async function saveException(sourceVersionRef: string, terms: SourceUseTerms | null, expectedRevision?: string) {
    return updateDraft(async (baseline, signal) => {
      const prior = unconfirmedException.current;
      const currentRevision = draft.data!.revision;
      const retry = prior?.key === key && prior.version === sourceVersionRef && prior.baseline === baseline;
      let revision = retry ? prior.revision : baseline;
      // 只在紧接原写入的修订、且该版本例外与原提交逐字段一致时，才采用重新读取的修订。
      if (retry && BigInt(currentRevision) === BigInt(revision) + 1n) {
        const confirmed = await client.publicationDraftException(spaceRef, sourceVersionRef, signal);
        signal.throwIfAborted();
        if (sameTerms(confirmed, prior.terms)) revision = currentRevision;
      }
      try {
        const result = await client.savePublicationDraftException(spaceRef, sourceVersionRef,
          { expected_revision: revision, exception_terms: terms });
        unconfirmedException.current = null;
        return result;
      } catch (reason) {
        unconfirmedException.current = writeOutcomeUnknown(reason) ? { key, version: sourceVersionRef, baseline, revision, terms } : null;
        throw reason;
      }
    }, sourceVersionRef, expectedRevision);
  }
  async function setPolicy(second: boolean) {
    if (!available.current || !policy.data || inFlight.current) return;
    inFlight.current = true; setBusy(true); setError('');
    const request = requests.begin('publication-policy');
    try {
      const result = await client.savePublicationPolicy(spaceRef, { expected_revision: policy.data.revision, require_second_confirmation: second });
      if (request.current()) { policy.adopt(result); observer.resources.invalidate(`${spaceRef}:publication-preflight`); }
    } catch (reason) {
      if (request.current()) {
        setError(failure(reason));
        if (reason instanceof BusinessWorkbenchApiError && [401, 403, 404, 409].includes(reason.status))
          observer.resources.invalidate(`${spaceRef}:publication`);
        else if (!(reason instanceof BusinessWorkbenchApiError) || reason.status === 0 || reason.status >= 500) {
          // 保存结果未知时重新核对策略及确认范围；已明确拒绝的参数错误不触发额外读取。
          observer.resources.invalidate(`${spaceRef}:publication-policy`);
          observer.resources.invalidate(`${spaceRef}:publication-preflight`);
        }
      }
    }
    finally { inFlight.current = false; if (request.current()) setBusy(false); }
  }
  function start() {
    if (editing || !snapshot || preflight.checking || preflight.error || snapshot.blockers.length
      || snapshot.draft_revision !== draft.data?.revision || pending) return;
    void submit({ kind: 'start', body: { publication_ref: newOperationRef(), snapshot_digest: snapshot.snapshot_digest,
      draft_revision: snapshot.draft_revision } });
  }
  function act(action: PublicationActionInput['action']) {
    if (!run.data || pending) return;
    if (action === 'reconfirm' && (editing || !snapshot || preflight.checking || preflight.error
      || snapshot.draft_revision !== draft.data?.revision || snapshot.blockers.length)) return;
    void submit({ kind: 'action', reference: run.data.publication_ref,
      body: { action, command_ref: newOperationRef(), expected_revision: run.data.revision,
        ...(action === 'reconfirm' && snapshot ? { snapshot_digest: snapshot.snapshot_digest,
          draft_revision: snapshot.draft_revision } : {}) } });
  }
  return { run, draft, preflight, snapshot, usageBlockers: preflight.data?.usage_blockers ?? [], policy, pending, busy, error, start, act, saveException, setPolicy,
    selection, dirty: editing !== null, editSelection, saveSelection,
    conflicted: Boolean(editing && draft.data && editing.revision !== draft.data.revision),
    keepLocalSelection: () => {
      if (!draft.data || draft.checking || draft.error) return;
      const revision = draft.data.revision;
      setEditing(value => value ? { ...value, revision } : null); setError('');
    },
    discardSelection: () => { setEditing(null); setError(''); },
    reconcile: () => pending && void submit(pending),
    newPublication: () => {
      if (available.current) { onPublicationChange(undefined); observer.resources.refresh(`${spaceRef}:publication`); }
    },
  };
}
