/** 按题集与修订读取评测标准；已确认版只读，当前草稿可核对并确认。 */
import type { KnowledgeClient } from '../api/knowledgeClient';
import { useCallback, useEffect, useId, useRef, useState } from 'react';
import { BusinessWorkbenchApiError, newOperationRef, type CatalogItem, type KnowledgeMutation, type KnowledgeOperation, type EvaluationPreparationView, type EvaluationDefinitionPage, type EvaluationDefinitionState, type InternalDevelopmentDraftRequest,
  type EvaluationSampleDetail, type EvaluationSampleEditRequest, type DevelopmentRefusalSampleRequest,
  type EvaluationSampleExclusionRequest, type CatalogPage } from '../api/client';
import { useAuthorizedContent } from '../shared/useAuthorizedContent';
import { EvaluationSampleEditor } from './EvaluationSampleEditor';
import { EvaluationReview } from './EvaluationReview';
import { evaluationBuildReason, evaluationRunLabel } from '../knowledge/knowledgeViews';
import { formatProjectTime } from '../shared/projectTime';

const messageOf = (error: unknown) => error instanceof Error ? error.message : '请求结果未确定，请先读取当前草稿核对。';
const developmentDraftKey = (account: string, spaceRef: string, sourceRef: string) =>
  `lyraflock-workbench-development-draft:${encodeURIComponent(account)}:${spaceRef}:${sourceRef}`;
const refusalSampleKey = (account: string, spaceRef: string, datasetRef: string) =>
  `lyraflock-workbench-refusal-sample:${encodeURIComponent(account)}:${spaceRef}:${datasetRef}`;
const exclusionKey = (account: string, spaceRef: string, datasetRef: string) =>
  `lyraflock-workbench-sample-exclusion:${encodeURIComponent(account)}:${spaceRef}:${datasetRef}`;
const isUuid7 = (value: unknown): value is string => typeof value === 'string'
  && /^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/.test(value);
const isDigest = (value: unknown): value is string => typeof value === 'string' && /^sha256:[0-9a-f]{64}$/.test(value);

type PendingDevelopmentDraft = {
  account: string; space_ref: string; source_ref: string; body: InternalDevelopmentDraftRequest;
};
// 只有仍在途且尚未续传的首次 POST，其“未写入”回执才能排除整笔请求。
const firstDevelopmentSubmissions = new Set<string>();
const developmentSettledEvent = 'lyraflock-development-draft-settled';
type DevelopmentSettlement = { key: string; requestRef: string; saved: boolean };
type PendingRefusalSample = {
  account: string; space_ref: string; dataset_ref: string; body: DevelopmentRefusalSampleRequest;
};
type PendingSampleExclusion = {
  account: string; space_ref: string; dataset_ref: string; original_sample_count: number;
  original_sample_refs: string[];
  body: EvaluationSampleExclusionRequest;
};

async function allDefinitionSampleRefs(client: KnowledgeClient, spaceRef: string,
  datasetRef: string, digest: string, initial?: EvaluationDefinitionState
): Promise<{ state: EvaluationDefinitionState; refs: string[] }> {
  const first = initial ?? await client.evaluationDefinition(spaceRef, datasetRef, digest);
  const refs = [...first.sample_refs];
  const seen = new Set<string>();
  let cursor = first.next_after_ref;
  for (let pageCount = 0; cursor !== null; pageCount += 1) {
    if (pageCount >= 100 || seen.has(cursor) || cursor !== refs.at(-1)) {
      throw new Error('评测题目分页不连续，请重新读取当前草稿。');
    }
    seen.add(cursor);
    const page = await client.evaluationDefinition(spaceRef, datasetRef, digest, cursor);
    if (page.dataset_ref !== first.dataset_ref || page.definition_digest !== first.definition_digest
      || page.current_draft_digest !== first.current_draft_digest
      || page.current_definition_digest !== first.current_definition_digest || page.content_ready !== first.content_ready
      || page.sample_count !== first.sample_count
      || !page.sample_refs.length) {
      throw new Error('评测草稿在分页核对期间变化，请重新读取。');
    }
    refs.push(...page.sample_refs);
    cursor = page.next_after_ref;
  }
  if (first.dataset_ref !== datasetRef || first.definition_digest !== digest
    || refs.length !== first.sample_count || refs.join(',') !== [...new Set(refs)].sort().join(',')) {
    throw new Error('评测草稿题目全集不完整，请重新读取。');
  }
  return { state: first, refs };
}

function readPendingExclusion(account: string | null, spaceRef: string, datasetRef: string): PendingSampleExclusion | null {
  if (!account) return null;
  try {
    const value: unknown = JSON.parse(sessionStorage.getItem(exclusionKey(account, spaceRef, datasetRef)) ?? 'null');
    if (!value || typeof value !== 'object') return null;
    const item = value as Record<string, unknown>;
    if (item.space_ref !== spaceRef || item.dataset_ref !== datasetRef || item.account !== account
      || !item.body || typeof item.body !== 'object') return null;
    const body = item.body as Record<string, unknown>;
    const refs = body.sample_refs;
    const originals = item.original_sample_refs;
    if (!isDigest(body.definition_digest) || !Number.isSafeInteger(item.original_sample_count)
      || typeof item.original_sample_count !== 'number' || item.original_sample_count < 2
      || !Array.isArray(refs) || refs.length < 1 || refs.length >= item.original_sample_count
      || !refs.every(isUuid7) || refs.join(',') !== [...new Set(refs)].sort().join(',')
      || !Array.isArray(originals) || originals.length !== item.original_sample_count
      || !originals.every(isUuid7) || originals.join(',') !== [...new Set(originals)].sort().join(',')
      || !refs.every(ref => originals.includes(ref))) return null;
    return { account, space_ref: spaceRef, dataset_ref: datasetRef,
      original_sample_count: item.original_sample_count,
      original_sample_refs: originals,
      body: { definition_digest: body.definition_digest, sample_refs: refs } };
  } catch { return null; }
}

function forgetPendingExclusion(pending: PendingSampleExclusion) {
  try {
    const current = readPendingExclusion(pending.account, pending.space_ref, pending.dataset_ref);
    if (current?.body.definition_digest === pending.body.definition_digest
      && current.body.sample_refs.join(',') === pending.body.sample_refs.join(',')) {
      sessionStorage.removeItem(exclusionKey(pending.account, pending.space_ref, pending.dataset_ref));
    }
  } catch { /* 当前页继续按返回状态核对。 */ }
}

function readPendingRefusal(account: string | null, spaceRef: string, datasetRef: string): PendingRefusalSample | null {
  if (!account) return null;
  try {
    const value: unknown = JSON.parse(sessionStorage.getItem(refusalSampleKey(account, spaceRef, datasetRef)) ?? 'null');
    if (!value || typeof value !== 'object') return null;
    const item = value as Record<string, unknown>;
    if (item.space_ref !== spaceRef || item.dataset_ref !== datasetRef || item.account !== account
      || !item.body || typeof item.body !== 'object') return null;
    const body = item.body as Record<string, unknown>;
    const refs = body.source_version_refs;
    const evidenceRefs = body.retrieval_evidence_atom_refs;
    if (!isDigest(body.definition_digest) || !isUuid7(body.sample_ref)
      || (body.case_kind !== 'no_answer' && body.case_kind !== 'source_ambiguity')
      || typeof body.query_text !== 'string' || !body.query_text.trim() || body.query_text.length > 8192
      || !Array.isArray(refs) || refs.length !== (body.case_kind === 'source_ambiguity' ? 2 : 1)
      || !refs.every(isUuid7) || refs.join(',') !== [...new Set(refs)].sort().join(',')
      || !Array.isArray(evidenceRefs) || evidenceRefs.length !== (body.case_kind === 'no_answer' ? 1 : 0)
      || !evidenceRefs.every(isUuid7)) return null;
    return { account, space_ref: spaceRef, dataset_ref: datasetRef,
      body: { definition_digest: body.definition_digest, sample_ref: body.sample_ref,
        case_kind: body.case_kind, query_text: body.query_text, source_version_refs: refs,
        retrieval_evidence_atom_refs: evidenceRefs } };
  } catch { return null; }
}

function forgetPendingRefusal(pending: PendingRefusalSample) {
  try {
    const current = readPendingRefusal(pending.account, pending.space_ref, pending.dataset_ref);
    if (current?.body.definition_digest === pending.body.definition_digest
      && current.body.sample_ref === pending.body.sample_ref) {
      sessionStorage.removeItem(refusalSampleKey(pending.account, pending.space_ref, pending.dataset_ref));
    }
  } catch { /* 当前页仍禁止创建新样本。 */ }
}

function readPendingDevelopment(account: string | null, spaceRef: string, sourceRef: string): PendingDevelopmentDraft | null {
  if (!account) return null;
  try {
    const value: unknown = JSON.parse(sessionStorage.getItem(developmentDraftKey(account, spaceRef, sourceRef)) ?? 'null');
    if (!value || typeof value !== 'object') return null;
    const item = value as Record<string, unknown>;
    if (item.space_ref !== spaceRef || item.source_ref !== sourceRef || item.account !== account
      || !item.body || typeof item.body !== 'object') return null;
    const body = item.body as Record<string, unknown>;
    const refs = body.source_version_refs;
    if (!isUuid7(body.request_ref) || !isUuid7(body.dataset_ref) || !Array.isArray(refs)
      || refs.length < 1 || refs.length > 3 || !refs.every(isUuid7)
      || refs.join(',') !== [...new Set(refs)].sort().join(',')
      || (body.data_basis !== 'real' && body.data_basis !== 'synthetic')) return null;
    return { account, space_ref: spaceRef, source_ref: sourceRef,
      body: { request_ref: body.request_ref, dataset_ref: body.dataset_ref,
        source_version_refs: refs, data_basis: body.data_basis } };
  } catch { return null; }
}

function settleDevelopment(pending: PendingDevelopmentDraft, saved: boolean) {
  const key = developmentDraftKey(pending.account, pending.space_ref, pending.source_ref);
  try {
    const current = readPendingDevelopment(pending.account, pending.space_ref, pending.source_ref);
    if (current?.body.request_ref === pending.body.request_ref) {
      sessionStorage.removeItem(key);
    }
  } catch { /* 本页状态仍可对账。 */ }
  window.dispatchEvent(new CustomEvent<DevelopmentSettlement>(developmentSettledEvent,
    { detail: { key, requestRef: pending.body.request_ref, saved } }));
}

export function EvaluationDefinitions({ client, spaceRef, sourceRef, targetVersion, accessRevision,
  canGovern, disabled, refreshKey, onSubmit, onOpenOperation, onResultsChange }: {
  client: KnowledgeClient; spaceRef: string; sourceRef: string;
  onOpenOperation?: (operationRef: string) => void;
  onResultsChange?: () => void;
  targetVersion: CatalogItem<'versions'> | null; accessRevision: string; canGovern: boolean; disabled: boolean; refreshKey: string;
  onSubmit: (value: KnowledgeMutation) => Promise<boolean>;
}) {
  const account = client.sessionIdentity?.account_ref ?? null;
  const [open, setOpen] = useState(false);
  const optionsGroup = useId();
  const [page, setPage] = useState<EvaluationDefinitionPage | null>(null);
  const [selection, setSelection] = useState<{ datasetRef: string; digest?: string } | null>(null);
  const selected = selection?.datasetRef ?? null;
  const setSelected = (datasetRef: string | null, digest?: string) =>
    setSelection(datasetRef ? { datasetRef, digest } : null);
  const [catalogScope, setCatalogScope] = useState<'document' | 'space'>('document');
  const [catalogError, setCatalogError] = useState('');
  const [developmentSources, setDevelopmentSources] = useState<CatalogPage<'evaluation_sources'> | null>(null);
  const [selectedSources, setSelectedSources] = useState<string[]>([]);
  const [message, setMessage] = useState('');
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(false);
  const [syntheticSource, setSyntheticSource] = useState(false);
  const [pendingDevelopment, setPendingDevelopment] = useState<PendingDevelopmentDraft | null>(null);
  const pendingRef = useRef<PendingDevelopmentDraft | null>(null);
  const [catalogRevision, setCatalogRevision] = useState(0);
  const [savingDevelopment, setSavingDevelopment] = useState(false);
  const [canResendDevelopment, setCanResendDevelopment] = useState(false);
  const generation = useRef(0);
  const catalogRequest = useRef(0);
  const panel = useRef<HTMLElement>(null);
  const targetIdentity = targetVersion ? JSON.stringify([targetVersion.knowledge_version_ref,
    targetVersion.revision, targetVersion.source_version_ref, targetVersion.source_count]) : null;
  useEffect(() => {
    if (targetIdentity) {
      setOpen(true);
      panel.current?.scrollIntoView?.({ block: 'nearest', behavior: 'smooth' });
    }
  }, [targetIdentity]);
  const load = useCallback(async (after?: string) => {
    const scope = generation.current, request = ++catalogRequest.current; setLoading(true);
    const isCurrent = () => scope === generation.current && request === catalogRequest.current;
    try {
      const result = await client.evaluationDefinitions(spaceRef, catalogScope === 'space' ? null : sourceRef, after);
      if (isCurrent()) { setPage(result); setCatalogError(''); }
    } catch (error) { if (isCurrent()) { setPage(null); setCatalogError(messageOf(error)); } }
    finally { if (isCurrent()) setLoading(false); }
  }, [client, spaceRef, sourceRef, catalogScope]);
  useEffect(() => {
    setPage(null); setSelected(null); setMessage(''); setBusy(false); setLoading(false);
    setSyntheticSource(false); setSavingDevelopment(false); setCatalogError('');
    setDevelopmentSources(null); setSelectedSources([]);
    return () => { generation.current++; };
  }, [open, client, spaceRef, sourceRef, targetIdentity, accessRevision, client.sessionGeneration]);
  useEffect(() => { if (open && !busy) void load(); },
    [open, load, targetIdentity, accessRevision, refreshKey, busy, client.sessionGeneration, catalogRevision]);
  useEffect(() => {
    const restored = readPendingDevelopment(account, spaceRef, sourceRef);
    pendingRef.current = restored; setPendingDevelopment(restored);
    setCanResendDevelopment(false);
    if (!account) return;
    const key = developmentDraftKey(account, spaceRef, sourceRef);
    const settled = (event: Event) => {
      const { detail } = event as CustomEvent<DevelopmentSettlement>;
      if (detail.key !== key || detail.requestRef !== pendingRef.current?.body.request_ref) return;
      pendingRef.current = null; setPendingDevelopment(null); setCanResendDevelopment(false);
      if (detail.saved) setCatalogRevision(value => value + 1);
      else setMessage('原开发校准草稿已明确未写入，可以重新选择资料。');
    };
    window.addEventListener(developmentSettledEvent, settled);
    return () => window.removeEventListener(developmentSettledEvent, settled);
  }, [account, spaceRef, sourceRef, accessRevision, client.sessionGeneration]);
  const prepare = async (createNew: boolean) => {
    if (!canGovern) return;
    const request = generation.current; setBusy(true); setMessage('');
    try {
      const inventory = await client.catalog('evaluation_sources', { space_ref: spaceRef, subject_ref: sourceRef });
      if (request !== generation.current) return;
      if (!inventory.items.length || inventory.items.some(item => item.source_ref !== sourceRef)) {
        setMessage('完成文件分析和必要的使用条件确认后，可自动准备样本。'); return;
      }
      const selectedRef = createNew ? null : selected;
      if (!createNew && !selectedRef) {
        setMessage('请先选择需要补充的版本检查集，或新建一份。'); return;
      }
      const current = selectedRef ? await client.evaluationDefinition(spaceRef, selectedRef) : null;
      if (request !== generation.current) return;
      if (current && current.dataset_role !== 'version_evaluation') {
        setMessage('所选为开发校准集，请另选版本检查集。'); return;
      }
      const datasetRef = selectedRef ?? newOperationRef();
      const accepted = await onSubmit({ name: 'businessWorkbenchPrepareEvaluation', parameters: { space_ref: spaceRef },
        body: { operation_ref: newOperationRef(), dataset_ref: datasetRef,
          predecessor_digest: current?.definition_digest ?? null,
          source_version_refs: inventory.items.map(item => item.source_version_ref).sort(),
          data_basis: current?.data_basis ?? (syntheticSource ? 'synthetic' : 'real') } });
      if (accepted && request === generation.current) {
        setSelected(datasetRef); setMessage('已受理样本准备，可在处理记录中查看进度。完成后核对问题、原文和标准事实。');
      }
    } catch (error) { if (request === generation.current) setMessage(messageOf(error)); }
    finally { if (request === generation.current) setBusy(false); }
  };
  const prepareDevelopment = async (wholeSpace: boolean, explicitSources?: string[]) => {
    if (!canGovern || !account) return;
    if (pendingDevelopment || readPendingDevelopment(account, spaceRef, sourceRef)) {
      setMessage('这份文件有待核对的开发校准草稿，请先核对原请求。'); return;
    }
    const request = generation.current, datasetRef = newOperationRef(); setBusy(true); setMessage('');
    let saved = true;
    let submitted: PendingDevelopmentDraft | null = null;
    try {
      const inventory = explicitSources ? null : await client.catalog('evaluation_sources',
        { space_ref: spaceRef, subject_ref: wholeSpace ? undefined : sourceRef });
      if (request !== generation.current) return;
      if (!wholeSpace && inventory?.items.some(item => item.source_ref !== sourceRef)) {
        setMessage('资料范围已变化，请重新读取。'); return;
      }
      if (wholeSpace && inventory) {
        setDevelopmentSources(inventory); setSelectedSources([]); return;
      }
      const refs = explicitSources?.slice().sort()
        ?? inventory!.items.map(item => item.source_version_ref).sort();
      if (refs.length < 1 || refs.length > 3 || new Set(refs).size !== refs.length) {
        setMessage('请选择一至三份已确认使用条件的文件版本。'); return;
      }
      await client.session();
      if (request !== generation.current || account !== client.sessionIdentity?.account_ref) return;
      const pending: PendingDevelopmentDraft = { account, space_ref: spaceRef, source_ref: sourceRef,
        body: {
        request_ref: newOperationRef(), dataset_ref: datasetRef,
        source_version_refs: refs,
        data_basis: syntheticSource ? 'synthetic' : 'real',
      } };
      try { sessionStorage.setItem(developmentDraftKey(account, spaceRef, sourceRef), JSON.stringify(pending)); }
      catch { saved = false; }
      pendingRef.current = pending; setPendingDevelopment(pending); setCanResendDevelopment(false);
      submitted = pending; setSavingDevelopment(true);
      firstDevelopmentSubmissions.add(pending.body.request_ref);
      const result = await client.createInternalDevelopmentDraft(spaceRef, pending.body);
      if (result.dataset_ref !== pending.body.dataset_ref || result.dataset_role !== 'internal_development'
        || result.data_basis !== pending.body.data_basis
        || result.source_version_refs.join(',') !== pending.body.source_version_refs.join(',')) {
        throw new Error('开发校准草稿响应身份不一致，请核对原评测集。');
      }
      if (!result.content_ready) {
        if (request === generation.current) setMessage('原开发校准草稿已登记，但内容尚未写齐；请先核对，再按原请求续传。');
        return;
      }
      settleDevelopment(pending, true);
      if (request === generation.current) {
        setSelected(datasetRef); setDevelopmentSources(null);
        if (wholeSpace) setCatalogScope('space');
        setMessage('开发校准草稿已保存。逐题核对问题、原文与标准事实并确认后，才能运行校准探针。');
      }
    } catch (error) {
      if (submitted && firstDevelopmentSubmissions.has(submitted.body.request_ref) && error instanceof BusinessWorkbenchApiError
        && error.submissionState === 'not_written') {
        settleDevelopment(submitted, false);
        if (request === generation.current) setMessage(messageOf(error));
      } else if (request === generation.current) setMessage(submitted
        ? `${messageOf(error)} 请先核对原草稿，勿直接新建。${saved ? '' : '浏览器暂存不可用，离开页面前请记录下列原请求字段。'}`
        : messageOf(error));
    } finally {
      if (submitted) firstDevelopmentSubmissions.delete(submitted.body.request_ref);
      if (request === generation.current) { setBusy(false); setSavingDevelopment(false); }
    }
  };
  const reconcileDevelopment = async () => {
    if (!pendingDevelopment) return;
    const request = generation.current; setBusy(true); setCanResendDevelopment(false); setMessage('');
    try {
      await client.session();
      if (request !== generation.current || pendingDevelopment.account !== client.sessionIdentity?.account_ref) return;
      const state = await client.evaluationDefinition(spaceRef, pendingDevelopment.body.dataset_ref);
      if (request !== generation.current) return;
      if (state.dataset_ref !== pendingDevelopment.body.dataset_ref || state.dataset_role !== 'internal_development'
        || state.data_basis !== pendingDevelopment.body.data_basis
        || state.source_version_refs.join(',') !== pendingDevelopment.body.source_version_refs.join(',')) {
        setMessage('评测集引用对应的内容已变化，停止重传，请核对当前草稿。'); return;
      }
      if (!state.content_ready) {
        if (state.predecessor_digest !== null || state.current_draft_digest !== state.definition_digest) {
          setMessage('原草稿已有其他修订，请查看当前题集。'); return;
        }
        setCanResendDevelopment(true);
        setMessage('原开发校准草稿已登记，但内容尚未写齐。' + (canGovern ? '可以重传完全相同的请求。' : '')); return;
      }
      settleDevelopment(pendingDevelopment, true);
      setCatalogScope('space');
      setSelected(pendingDevelopment.body.dataset_ref);
      setMessage('开发校准草稿已保存。' + (canGovern ? '请逐题核对并确认。' : ''));
    } catch (error) {
      if (request !== generation.current) return;
      if (error instanceof BusinessWorkbenchApiError && error.status === 404
        && error.code === 'evaluation_definition_missing') {
        setCanResendDevelopment(true);
        setMessage('未查到原开发校准草稿。' + (canGovern ? '可以重传完全相同的请求。' : ''));
      } else setMessage(`${messageOf(error)} 暂不能确定原草稿状态，请稍后再次核对。`);
    } finally { if (request === generation.current) setBusy(false); }
  };
  const resendDevelopment = async () => {
    if (!canGovern || !pendingDevelopment || !canResendDevelopment) return;
    const request = generation.current; setBusy(true); setCanResendDevelopment(false); setMessage('');
    try {
      await client.session();
      if (request !== generation.current || pendingDevelopment.account !== client.sessionIdentity?.account_ref
        || pendingRef.current?.body.request_ref !== pendingDevelopment.body.request_ref) return;
      setSavingDevelopment(true);
      firstDevelopmentSubmissions.delete(pendingDevelopment.body.request_ref);
      const result = await client.createInternalDevelopmentDraft(spaceRef, pendingDevelopment.body);
      if (result.dataset_ref !== pendingDevelopment.body.dataset_ref || result.dataset_role !== 'internal_development'
        || result.data_basis !== pendingDevelopment.body.data_basis
        || result.source_version_refs.join(',') !== pendingDevelopment.body.source_version_refs.join(',')) {
        throw new Error('开发校准草稿响应身份不一致，请核对原评测集。');
      }
      if (!result.content_ready) {
        if (request === generation.current) setMessage('原开发校准草稿内容仍未写齐，请重新核对原评测集。');
        return;
      }
      settleDevelopment(pendingDevelopment, true);
      if (request === generation.current) {
        setSelected(pendingDevelopment.body.dataset_ref);
        setCatalogScope('space');
        setMessage('原开发校准草稿已保存。请逐题核对并确认。');
      }
    } catch (error) {
      if (request === generation.current) setMessage(`${messageOf(error)} 请重新核对原草稿，不要更换请求引用。`);
    } finally { if (request === generation.current) { setBusy(false); setSavingDevelopment(false); } }
  };
  const launch = async () => {
    if (!canGovern || !selectedChoice?.definition_digest || !targetVersion || disabled || runReason) return;
    const request = generation.current;
    setBusy(true); setMessage('');
    try {
      const accepted = await onSubmit({ name: 'businessWorkbenchKnowledgeVersionEvaluate',
        parameters: { space_ref: spaceRef, version_ref: targetVersion.knowledge_version_ref },
        body: { operation_ref: newOperationRef(), expected_access_revision: accessRevision,
          expected_version_revision: targetVersion.revision, evaluation_dataset_ref: selectedChoice.dataset_ref,
          evaluation_definition_digest: selectedChoice.definition_digest } });
      if (accepted && request === generation.current) setMessage('已受理本次问答质量检查，可在当前构建的最近检查中查看结果。再次运行会保留独立记录。');
    } catch (error) { if (request === generation.current) setMessage(messageOf(error)); }
    finally { if (request === generation.current) setBusy(false); }
  };
  const selectedChoice = page?.items.find(item => item.dataset_ref === selected);
  const buildReason = targetVersion ? evaluationBuildReason(targetVersion) : null;
  const runReason = !targetVersion ? '请先选择已完成的构建。'
    : buildReason ? buildReason
    : !selectedChoice ? '请选择版本检查集。'
    : selectedChoice.dataset_role === 'internal_development' ? '开发校准集供校准探针使用，请选择版本检查集。'
    : !selectedChoice.dataset_role ? '题集用途尚未确定，请打开题集核对。'
    : !selectedChoice.definition_digest ? '题集尚未确认，请先核对并确认整套题目。'
    : selection?.digest && selection.digest !== selectedChoice.definition_digest ? '已有新的确认修订，请打开当前已确认版后运行。'
    : !selectedChoice.source_version_refs?.length ? '已确认题集的来源版本尚未确定，请核对题集。'
    : selectedChoice.source_version_refs.length !== 1
      || selectedChoice.source_version_refs[0] !== targetVersion.source_version_ref ? '已确认题集与目标构建的文件版本不同。'
    : !selectedChoice.available ? '已确认题集的内容或来源当前不可用，请重新核对。'
    : selectedChoice.sample_count < 1 ? '已确认题集中尚无可运行的问题。' : null;
  const loadDevelopmentSources = async (after: string) => {
    const request = generation.current; setBusy(true); setMessage('');
    try {
      const result = await client.catalog('evaluation_sources', { space_ref: spaceRef, after_ref: after });
      if (request === generation.current) setDevelopmentSources(result);
    } catch (error) { if (request === generation.current) setMessage(messageOf(error)); }
    finally { if (request === generation.current) setBusy(false); }
  };
  const latest = targetVersion?.latest_evaluation;
  const hasSets = Boolean(selected || page?.items.length);
  const checkingDraft = Boolean(selected && !selection?.digest);
  const preparation = canGovern && <div className="action-row">
    <button className={`control${!hasSets ? ' control--primary' : ''}`} disabled={busy || disabled}
      onClick={() => void prepare(true)}>为当前文件新建版本检查集</button>
    {selectedChoice?.dataset_role === 'version_evaluation' && <button className="control" disabled={busy || disabled}
      onClick={() => void prepare(false)}>补充所选版本检查集</button>}
  </div>;
  const execution = canGovern && <div className="evaluation-run">
    <div><h3>{selectedChoice?.definition_digest && selectedChoice.dataset_role === 'version_evaluation'
      ? <>运行已确认版 · {selectedChoice.sample_count} 题</> : '运行问答质量检查'}</h3>
      {runReason && <p id="evaluation-run-reason" role="status">{runReason}</p>}
      {selectedChoice?.dataset_role === 'version_evaluation' && selectedChoice.definition_digest && selectedChoice.draft_digest && <p>另有待确认草稿，本次使用已确认版。</p>}
    </div>
    <button className={runReason ? "control" : "control control--primary"} disabled={busy || disabled || Boolean(runReason)}
      aria-describedby={runReason ? 'evaluation-run-reason' : undefined}
      onClick={() => void launch()}>按已确认标准运行</button>
  </div>;
  return <section className="management-card evaluation-definitions" ref={panel}>
    <header className="section-title">
      <h3>{open ? catalogScope === 'space' ? '空间题集' : '当前文件的题集' : '检查准备'}</h3>
      <div className="action-row">
        {open && <button className="control" disabled={busy || loading} onClick={() => void load()}>刷新目录</button>}
        <button className={open ? 'control control--quiet' : 'control'} aria-expanded={open} onClick={() => setOpen(value => !value)}>{open ? '收起题集与标准' : '题集与参考标准'}</button>
      </div>
    </header>
    {!open && canGovern && <p>{targetVersion ? buildReason || '选择已确认的版本检查集，即可检查所选构建。' : '先准备题集。运行检查还需选定已完成的构建。'}</p>}
    {!canGovern && <p role="status">当前账号可按权限查看题集和原文；准备、确认与运行需要评测配置权限。</p>}
    {open && <>
      {targetVersion && <>
        <p>目标构建：{targetVersion.knowledge_version_ref.slice(-8)}</p>
        <p>最近检查：{evaluationRunLabel(latest)}{latest && ` · ${formatProjectTime(latest.accepted_at)}`}。
          已判定 {targetVersion.development_evaluation_count} 次。</p>
        {latest?.run_ref && <EvaluationReview key={latest.run_ref} client={client} spaceRef={spaceRef}
          runRef={latest.run_ref} canGovern={canGovern} onChange={() => { onResultsChange?.(); void load(); }} />}
        {latest && onOpenOperation && <button className="control" onClick={() => onOpenOperation(latest.operation_ref)}>查看最近检查的处理记录</button>}
      </>}
      {pendingDevelopment && pendingDevelopment.account === account && !savingDevelopment && <div className="management-card">
        <p>开发校准草稿 {pendingDevelopment.body.dataset_ref.slice(-8)} 提交结果待核对。先读取原题集。
          {canGovern && '未保存或内容未写齐时，再按原请求续传。'}</p>
        <details><summary>原请求详情</summary>
          <small className="reference">题集：{pendingDevelopment.body.dataset_ref}</small>
          <small className="reference">请求：{pendingDevelopment.body.request_ref}</small>
          <small className="reference">文件版本：{pendingDevelopment.body.source_version_refs.join('、')}</small>
          <small>资料类型：{pendingDevelopment.body.data_basis === 'synthetic' ? '合成资料' : '真实资料'}</small>
        </details>
        <div className="action-row"><button className="control" disabled={busy} onClick={() => void reconcileDevelopment()}>核对原开发校准草稿</button>
          {canGovern && <button className="control" disabled={busy || !canResendDevelopment} onClick={() => void resendDevelopment()}>重传原开发校准请求</button>}</div>
      </div>}
      {message && <p role="status">{message}</p>}
      {catalogError && <p role="alert">题集目录未能读取：{catalogError}</p>}
      {loading && !page && <p role="status">正在读取题集…</p>}
      {!busy && !loading && page?.items.length === 0 && <p>暂无题集。{canGovern && '新建后请逐题核对并确认。'}</p>}
      {!hasSets && preparation}
      <ul className="evaluation-sets">{page?.items.map(item => {
        const role = item.dataset_role === 'version_evaluation' ? '版本检查集'
          : item.dataset_role === 'internal_development' ? '开发校准集' : '用途待核对的题集';
        const count = `已确认 ${item.sample_count} 题${item.draft_digest ? ` · 待确认草稿 ${item.draft_sample_count} 题` : ''}`;
        const digest = item.draft_digest ? undefined : item.definition_digest ?? undefined;
        return <li key={item.dataset_ref}>
          <p><strong>{role} · {item.dataset_ref.slice(-8)}</strong><span>{count}</span></p>
          <button className="control" disabled={busy} aria-pressed={selected === item.dataset_ref && selection?.digest === digest}
            aria-label={`${role} ${item.dataset_ref.slice(-8)}：${item.draft_digest ? '核对当前草稿' : '查看已确认版'}，${count}`}
            onClick={() => setSelected(item.dataset_ref, digest)}>{item.draft_digest ? '核对当前草稿' : '查看已确认版'}</button>
          {item.definition_digest && item.draft_digest && <button className="control" disabled={busy}
            aria-label={`${role} ${item.dataset_ref.slice(-8)}：查看已确认版`}
            aria-pressed={selected === item.dataset_ref && selection?.digest === item.definition_digest}
            onClick={() => setSelected(item.dataset_ref, item.definition_digest!)}>查看已确认版</button>}
          {item.draft_digest && item.draft_content_ready === false && <p>草稿内容尚未写齐，请核对原保存请求。</p>}
          <details><summary>题集身份与修订</summary>{item.created_at && <p>创建于 {formatProjectTime(item.created_at)}</p>}<small className="reference">题集：{item.dataset_ref}</small>
            <small className="reference">已确认修订：{item.definition_digest ?? '尚未确认'}</small>
            {item.draft_digest && <small className="reference">待确认修订：{item.draft_digest}</small>}
          </details>
        </li>;
      })}</ul>
      {page?.next_after_ref && <button className="control" disabled={busy || loading} onClick={() => void load(page.next_after_ref!)}>下一页</button>}
      {selected && <DefinitionEditor key={`${client.sessionGeneration}:${accessRevision}:${spaceRef}:${selected}:${selection?.digest ?? page?.items.find(item => item.dataset_ref === selected)?.draft_digest ?? ''}`}
        client={client} spaceRef={spaceRef} datasetRef={selected} definitionDigest={selection?.digest}
        showReference={!selectedChoice || page?.items.length !== 1 || Boolean(page.next_after_ref)}
        canGovern={canGovern} onChange={() => void load()} />}
      {hasSets && !checkingDraft && execution}
      {checkingDraft && canGovern && <details className="evaluation-launch" name={optionsGroup}>
        <summary>{selectedChoice?.definition_digest && selectedChoice.dataset_role === 'version_evaluation'
          ? '使用已确认版运行检查' : '查看运行条件'}</summary>
        {execution}
      </details>}
      <details className="evaluation-scope" name={optionsGroup}>
        <summary>{hasSets && canGovern
          ? selectedChoice?.dataset_role === 'version_evaluation' ? '新建或补充版本检查集' : '新建版本检查集'
          : '题目范围与来源'}{syntheticSource && ' · 合成资料'}</summary>
        <dl>
          <dt>拟题</dt><dd>每份有缺口的文件最多取 3 段。请逐题核对原文，补充遗漏的事实。</dd>
          <dt>计数</dt><dd>草稿和确认版分别统计，题目可能重复。</dd>
          <dt>结果</dt><dd>各次检查独立保存，不影响查询、聊天、构建或发布。</dd>
        </dl>
        {canGovern && <label><input type="checkbox" checked={syntheticSource} onChange={event => setSyntheticSource(event.target.checked)} />新建时声明原始资料均为合成资料</label>}
        {canGovern && <p>自动拟题不改变资料类型，补题沿用原声明。</p>}
        {hasSets && preparation}
      </details>
      {!hasSets && execution}
      <details className="evaluation-calibration" name={optionsGroup}><summary>开发校准</summary>
        <div className="action-row">
          <p>校准集用于调试检索、回答和拒答，不能用于版本检查。{canGovern && syntheticSource && '新建时使用合成资料声明。'}</p>
          <button className="control control--quiet" disabled={busy} onClick={() => {
            setCatalogScope(catalogScope === 'space' ? 'document' : 'space'); setPage(null); setSelected(null);
          }}>{catalogScope === 'space' ? '查看当前文件题集' : '查看空间题集'}</button>
        </div>
        {canGovern && <div className="action-row" role="group" aria-label="新建开发校准集">
          <button className="control" disabled={busy || disabled || !account || pendingDevelopment !== null}
            onClick={() => void prepareDevelopment(false)}>新建校准集（当前文件）</button>
          <button className="control" disabled={busy || disabled || !account || pendingDevelopment !== null}
            onClick={() => void prepareDevelopment(true)}>从空间选择资料</button>
        </div>}
        {developmentSources && <fieldset disabled={busy || disabled}><legend>选择 1–3 份资料（已选 {selectedSources.length} 份）</legend>
          {selectedSources.length > 0 && <div className="action-row">{selectedSources.map(ref =>
            <button className="control" key={ref} onClick={() => setSelectedSources(current => current.filter(item => item !== ref))}>
              移除已选版本 {ref.slice(-8)}</button>)}</div>}
          {developmentSources.items.map(source => <label key={source.source_version_ref}>
            <input type="checkbox" checked={selectedSources.includes(source.source_version_ref)}
              disabled={!selectedSources.includes(source.source_version_ref) && selectedSources.length >= 3}
              onChange={event => setSelectedSources(current => event.target.checked ? [...current, source.source_version_ref].sort()
                : current.filter(item => item !== source.source_version_ref))} />
            {source.source_label} · {source.version_label} · {source.source_version_ref.slice(-8)}</label>)}
          {!developmentSources.items.length && <p>当前没有已确认使用条件的可选资料。</p>}
          <div className="action-row">
            {developmentSources.next_after_ref && <button className="control"
              onClick={() => void loadDevelopmentSources(developmentSources.next_after_ref!)}>下一页资料</button>}
            <button className="control" disabled={selectedSources.length < 1 || selectedSources.length > 3}
              onClick={() => void prepareDevelopment(true, selectedSources)}>用所选资料创建开发校准集</button>
            <button className="control" onClick={() => { setDevelopmentSources(null); setSelectedSources([]); }}>取消选择</button>
          </div>
        </fieldset>}
      </details>
      {savingDevelopment && <p role="status">正在保存开发校准草稿…</p>}
    </>}
  </section>;
}

export function EvaluationPreparationResult({ client, spaceRef, operation }: {
  client: KnowledgeClient; spaceRef: string; operation: KnowledgeOperation;
}) {
  const [result, setResult] = useState<EvaluationPreparationView | null>(null);
  const [message, setMessage] = useState('');
  useEffect(() => {
    let active = true; setResult(null); setMessage('');
    void client.evaluationPreparation(spaceRef, operation.operation_ref).then(value => {
      if (active) setResult(value);
    }, error => { if (active) setMessage(messageOf(error)); });
    return () => { active = false; };
  }, [client, spaceRef, operation.operation_ref, operation.state]);
  return <div>{message && <p role="status">{message}</p>}{result && <>
    <p>本次选择 {result.source_version_count} 份文件版本。</p>
    {result.prepared && <>
      <p>{operation.state === 'succeeded' ? '样本已保存，等待核对确认' : '已确定准备结果，保存状态仍以原操作为准'}：
        新增 {result.prepared.new_sample_count} 题，保留 {result.prepared.retained_sample_count} 题。</p>
      <p>未选材料 {result.prepared.unselected_material_count} 项；已发现不可检索内容 {result.prepared.non_retrievable_count} 项。
        本次抽样不表示全部文件内容已验证。</p>
      <p>在问答质量检查的题集与参考标准中核对原文和标准事实。</p>
    </>}
    <small className="reference">评测集：{result.dataset_ref}</small>
  </>}</div>;
}

function DefinitionEditor({ client, spaceRef, datasetRef, definitionDigest, showReference, canGovern, onChange }: {
  client: KnowledgeClient; spaceRef: string; datasetRef: string; definitionDigest?: string;
  showReference: boolean; canGovern: boolean; onChange: () => void;
}) {
  const readOnly = definitionDigest !== undefined;
  const canEdit = canGovern && !readOnly;
  const account = client.sessionIdentity?.account_ref ?? null;
  const [state, setState] = useState<EvaluationDefinitionState | null>(null);
  const [message, setMessage] = useState('');
  const [busy, setBusy] = useState(false);
  const [unknown, setUnknown] = useState(false);
  const [caseKind, setCaseKind] = useState<DevelopmentRefusalSampleRequest['case_kind']>('no_answer');
  const [caseQuery, setCaseQuery] = useState('');
  const [caseSources, setCaseSources] = useState<string[]>([]);
  const [caseEvidenceAtomRef, setCaseEvidenceAtomRef] = useState('');
  const [pendingRefusal, setPendingRefusal] = useState<PendingRefusalSample | null>(null);
  const [canResendRefusal, setCanResendRefusal] = useState(false);
  const [restoringRefusal, setRestoringRefusal] = useState(true);
  const [excludedRefs, setExcludedRefs] = useState<string[]>([]);
  const [pendingExclusion, setPendingExclusion] = useState<PendingSampleExclusion | null>(null);
  const [canResendExclusion, setCanResendExclusion] = useState(false);
  const [restoringExclusion, setRestoringExclusion] = useState(true);
  const generation = useRef(0);
  const renew = useCallback((value: EvaluationSampleDetail, signal: AbortSignal) =>
    client.evaluationSampleAccess(spaceRef, value.dataset_ref, value.sample_ref, value.definition_digest, signal), [client, spaceRef]);
  const content = useAuthorizedContent<EvaluationSampleDetail>(client, spaceRef, renew);
  const load = useCallback(async (digest = definitionDigest, after?: string) => {
    const request = ++generation.current; setBusy(true); setMessage('');
    try {
      const result = await client.evaluationDefinition(spaceRef, datasetRef, digest, after);
      if (request === generation.current) {
        setState(result); setExcludedRefs([]);
        setUnknown(!readOnly && (readPendingRefusal(account, spaceRef, datasetRef) !== null
          || readPendingExclusion(account, spaceRef, datasetRef) !== null));
      }
    } catch (error) { if (request === generation.current) setMessage(messageOf(error)); }
    finally { if (request === generation.current) setBusy(false); }
  }, [client, account, spaceRef, datasetRef, definitionDigest, readOnly]);
  useEffect(() => { void load(); return () => { generation.current++; }; }, [load]);
  useEffect(() => {
    const saved = definitionDigest === undefined ? readPendingRefusal(account, spaceRef, datasetRef) : null;
    setPendingRefusal(saved); setCanResendRefusal(false); setRestoringRefusal(false);
    if (saved) setUnknown(true);
  }, [account, spaceRef, datasetRef, definitionDigest]);
  useEffect(() => {
    const saved = definitionDigest === undefined ? readPendingExclusion(account, spaceRef, datasetRef) : null;
    setPendingExclusion(saved); setCanResendExclusion(false); setRestoringExclusion(false);
    if (saved) setUnknown(true);
  }, [account, spaceRef, datasetRef, definitionDigest]);
  const save = async (sample: EvaluationSampleDetail, body: EvaluationSampleEditRequest) => {
    if (!canEdit) return;
    const request = ++generation.current; setBusy(true); setMessage('');
    try {
      const result = await client.editEvaluationSample(spaceRef, datasetRef, sample.sample_ref, body);
      if (request !== generation.current) return;
      setState(result); content.clear('修改已保存为草稿，仍需核对后确认。'); onChange();
    } catch (error) {
      if (request === generation.current) { setUnknown(true); content.clear(); setMessage(messageOf(error)); }
    } finally { if (request === generation.current) setBusy(false); }
  };
  const exclusionApplied = async (result: EvaluationDefinitionState, pending: PendingSampleExclusion) => {
    if (!(result.dataset_ref === pending.dataset_ref
    && result.dataset_role === 'internal_development' && result.confirmed_at === null
    && result.predecessor_digest === pending.body.definition_digest
    && result.definition_digest !== pending.body.definition_digest
    && result.current_draft_digest === result.definition_digest && result.content_ready
    && result.sample_count === pending.original_sample_count - pending.body.sample_refs.length)) return false;
    const { refs } = await allDefinitionSampleRefs(client, spaceRef, datasetRef, result.definition_digest, result);
    const excluded = new Set(pending.body.sample_refs);
    return refs.join(',') === pending.original_sample_refs.filter(ref => !excluded.has(ref)).join(',');
  };
  const finishExclusion = (result: EvaluationDefinitionState, pending: PendingSampleExclusion) => {
    forgetPendingExclusion(pending);
    setPendingExclusion(null); setCanResendExclusion(false); setExcludedRefs([]); setUnknown(false);
    setState(result); content.clear('');
    setMessage('所选题目已移出当前草稿。' + (canGovern ? '请核对剩余题目，再确认新定义。' : '')); onChange();
  };
  const excludeSamples = async () => {
    if (!canEdit || !account || !state || pendingExclusion || pendingRefusal || restoringExclusion || !state.content_ready
      || state.dataset_role !== 'internal_development' || state.confirmed_at !== null
      || state.current_draft_digest !== state.definition_digest
      || !excludedRefs.length || excludedRefs.length >= state.sample_count) return;
    const request = ++generation.current; setBusy(true); setMessage('');
    let submitted = false;
    try {
      await client.session();
      if (request !== generation.current || account !== client.sessionIdentity?.account_ref) return;
      const original = await allDefinitionSampleRefs(client, spaceRef, datasetRef, state.definition_digest);
      if (request !== generation.current) return;
      if (!original.state.content_ready || original.state.current_draft_digest !== state.definition_digest
        || original.state.sample_count !== state.sample_count
        || !excludedRefs.every(ref => original.refs.includes(ref))) {
        setMessage('待移出的题目不属于当前完整草稿，请重新读取并选择。'); return;
      }
      const pending: PendingSampleExclusion = {
        account, space_ref: spaceRef, dataset_ref: datasetRef,
        original_sample_count: state.sample_count,
        original_sample_refs: original.refs,
        body: { definition_digest: state.definition_digest, sample_refs: [...excludedRefs].sort() },
      };
      try { sessionStorage.setItem(exclusionKey(account, spaceRef, datasetRef), JSON.stringify(pending)); }
      catch { setMessage('无法暂存原题目移出请求，本次未提交；请检查浏览器会话存储后重试。'); return; }
      setPendingExclusion(pending); setCanResendExclusion(false); setUnknown(true);
      submitted = true;
      const result = await client.excludeEvaluationSamples(spaceRef, datasetRef, pending.body);
      if (request !== generation.current) return;
      const applied = await exclusionApplied(result, pending);
      if (request !== generation.current) return;
      if (applied) finishExclusion(result, pending);
      else setMessage('移出请求已有响应，但未核实为当前完整草稿；请刷新草稿再核对。');
    } catch (error) {
      if (request === generation.current) {
        if (submitted) { setUnknown(true); content.clear('');
          setMessage(`${messageOf(error)} 请先刷新草稿并核对原题目移出请求，勿重新选择题目提交。`); }
        else setMessage(messageOf(error));
      }
    } finally { if (request === generation.current) setBusy(false); }
  };
  const reconcileExclusion = async () => {
    if (!pendingExclusion) return;
    const request = ++generation.current; setBusy(true); setCanResendExclusion(false); setMessage('');
    try {
      await client.session();
      if (request !== generation.current || pendingExclusion.account !== client.sessionIdentity?.account_ref) return;
      const result = await client.evaluationDefinition(spaceRef, datasetRef);
      if (request !== generation.current) return;
      const applied = await exclusionApplied(result, pendingExclusion);
      if (request !== generation.current) return;
      if (applied) { finishExclusion(result, pendingExclusion); return; }
      setState(result);
      if (result.definition_digest === pendingExclusion.body.definition_digest
        && result.current_draft_digest === result.definition_digest && result.content_ready) {
        setCanResendExclusion(true);
        setMessage('原草稿仍在当前头部，题目尚未移出。' + (canGovern ? '可以重传完全相同的请求。' : ''));
      } else {
        setMessage('草稿已有其他修订或内容尚未写齐，不能确认原题目移出请求；请核对当前定义，勿直接重传。');
      }
    } catch (error) { if (request === generation.current) setMessage(`${messageOf(error)} 请稍后重新核对当前草稿。`); }
    finally { if (request === generation.current) setBusy(false); }
  };
  const resendExclusion = async () => {
    if (!canEdit || !pendingExclusion || !canResendExclusion) return;
    const request = ++generation.current; setBusy(true); setCanResendExclusion(false); setMessage('');
    try {
      await client.session();
      if (request !== generation.current || pendingExclusion.account !== client.sessionIdentity?.account_ref) return;
      const result = await client.excludeEvaluationSamples(spaceRef, datasetRef, pendingExclusion.body);
      if (request !== generation.current) return;
      const applied = await exclusionApplied(result, pendingExclusion);
      if (request !== generation.current) return;
      if (applied) finishExclusion(result, pendingExclusion);
      else setMessage('原请求未形成当前完整草稿，请刷新草稿再核对。');
    } catch (error) { if (request === generation.current) setMessage(`${messageOf(error)} 请重新核对原请求，勿重新选择题目。`); }
    finally { if (request === generation.current) setBusy(false); }
  };
  const confirm = async () => {
    if (!canEdit || !state) return;
    const request = ++generation.current; setBusy(true); setMessage(''); content.clear('');
    try {
      const result = await client.confirmEvaluationDefinition(spaceRef, datasetRef, state.definition_digest);
      if (request === generation.current) { setState(result); setMessage('题集标准已确认。'); onChange(); }
    } catch (error) { if (request === generation.current) { setUnknown(true); setMessage(messageOf(error)); } }
    finally { if (request === generation.current) setBusy(false); }
  };
  const addRefusal = async () => {
    if (!canEdit || !account || !state || pendingRefusal || restoringRefusal || state.current_draft_digest !== state.definition_digest
      || !state.content_ready) return;
    const expected = caseKind === 'source_ambiguity' ? 2 : 1;
    if (caseSources.length !== expected || !caseQuery.trim()
      || (caseKind === 'no_answer' && !isUuid7(caseEvidenceAtomRef))) {
      setMessage(`请填写问题，选择 ${expected} 份资料版本，并为无答案题选一段已核对的相关原文。`); return;
    }
    const request = ++generation.current;
    setBusy(true); setMessage('');
    let submitted = false;
    try {
      await client.session();
      if (request !== generation.current || account !== client.sessionIdentity?.account_ref) return;
      const pending: PendingRefusalSample = { account, space_ref: spaceRef, dataset_ref: datasetRef,
        body: { definition_digest: state.definition_digest, sample_ref: newOperationRef(),
          case_kind: caseKind, query_text: caseQuery, source_version_refs: [...caseSources].sort(),
          retrieval_evidence_atom_refs: caseKind === 'no_answer' ? [caseEvidenceAtomRef] : [] } };
      sessionStorage.setItem(refusalSampleKey(account, spaceRef, datasetRef), JSON.stringify(pending));
      setPendingRefusal(pending); setCanResendRefusal(false); submitted = true;
      const result = await client.addDevelopmentRefusalSample(spaceRef, datasetRef, pending.body);
      if (request !== generation.current) return;
      if (!result.content_ready) {
        setState(result); setUnknown(true); setMessage('样本已登记，但内容尚未写齐；请核对原草稿后按原请求续传。');
        return;
      }
      forgetPendingRefusal(pending);
      setState(result); setPendingRefusal(null); setCaseQuery(''); setCaseSources([]); setCaseEvidenceAtomRef('');
      content.clear(''); setMessage('拒答样本已加入草稿。请核对问题、资料范围及实际查询结果，再确认并执行校准重放。');
      onChange();
    } catch (error) {
      if (request === generation.current) {
        if (submitted) { setUnknown(true); content.clear('');
          setMessage(`${messageOf(error)} 请核对原样本结果；未写齐时按原请求续传。`); }
        else setMessage('无法保存原样本请求，未发送提交；请检查当前登录与浏览器暂存后重试。');
      }
    } finally { if (request === generation.current) setBusy(false); }
  };
  const reconcileRefusal = async () => {
    if (!pendingRefusal || pendingRefusal.account !== client.sessionIdentity?.account_ref) return;
    const request = ++generation.current; setBusy(true); setCanResendRefusal(false); setMessage('');
    try {
      const result = await client.evaluationDefinition(spaceRef, datasetRef);
      if (request !== generation.current) return;
      const { refs } = await allDefinitionSampleRefs(client, spaceRef, datasetRef, result.definition_digest, result);
      if (request !== generation.current) return;
      setState(result);
      const included = refs.includes(pendingRefusal.body.sample_ref);
      if (result.dataset_role === 'internal_development' && result.content_ready && included) {
        forgetPendingRefusal(pendingRefusal);
        setPendingRefusal(null); setCanResendRefusal(false); setUnknown(false);
        setMessage('原样本已完整保存。' + (canGovern ? '请核对内容后确认。' : '')); onChange();
      } else {
        const original = result.definition_digest === pendingRefusal.body.definition_digest && result.content_ready;
        const partial = result.predecessor_digest === pendingRefusal.body.definition_digest && included && !result.content_ready;
        const resumable = result.dataset_role === 'internal_development' && result.confirmed_at === null
          && result.current_draft_digest === result.definition_digest && (original || partial);
        setCanResendRefusal(resumable); setUnknown(true);
        setMessage(resumable ? '原样本尚未完整保存。' + (canGovern ? '请按原请求续传，不要创建新的样本引用。' : '')
          : '当前修订不支持续传原请求，请核对当前题目与修订。');
      }
    } catch (error) { if (request === generation.current) setMessage(messageOf(error)); }
    finally { if (request === generation.current) setBusy(false); }
  };
  const resendRefusal = async () => {
    if (!canEdit || !pendingRefusal || !canResendRefusal || pendingRefusal.account !== client.sessionIdentity?.account_ref) return;
    const request = ++generation.current; setBusy(true); setMessage('');
    try {
      const result = await client.addDevelopmentRefusalSample(spaceRef, datasetRef, pendingRefusal.body);
      if (request !== generation.current) return;
      setState(result);
      if (!result.content_ready) {
        setMessage('原样本内容尚未写齐；请再次核对后续传。'); setCanResendRefusal(false); return;
      }
      forgetPendingRefusal(pendingRefusal);
      setPendingRefusal(null); setCanResendRefusal(false); setUnknown(false);
      content.clear(''); setMessage('原样本已完整保存，请核对问题和实际查询结果。'); onChange();
    } catch (error) { if (request === generation.current) { setUnknown(true); setCanResendRefusal(false);
      setMessage(`${messageOf(error)} 请重新核对原草稿状态。`); } }
    finally { if (request === generation.current) setBusy(false); }
  };
  return <div className="evaluation-editor">
    <header className="section-title">
      <h3>{readOnly ? '查看已确认标准' : '核对评测标准'}{showReference && <span>{datasetRef.slice(-8)}</span>}</h3>
      <button className="control" disabled={busy} onClick={() => { content.clear(''); void load(); }}>{readOnly ? '刷新已确认版' : '刷新草稿'}</button>
    </header>
    {!readOnly && pendingRefusal && <div className="management-card">
      <p>原拒答样本提交结果待核对。先读取原草稿。{canGovern && '未完整保存时只续传同一请求。'}</p>
      <small className="reference">样本引用：{pendingRefusal.body.sample_ref}</small>
      <div className="action-row"><button className="control" disabled={busy} onClick={() => void reconcileRefusal()}>核对原拒答样本</button>
        {canGovern && <button className="control" disabled={busy || !canResendRefusal} onClick={() => void resendRefusal()}>续传原拒答样本</button>}</div>
    </div>}
    {!readOnly && pendingExclusion && <div className="management-card">
      <p>原题目移出请求的结果待核对。先刷新草稿，确认当前摘要与剩余题目；不得重新选择后直接提交。</p>
      <small className="reference">原定义：{pendingExclusion.body.definition_digest}</small>
      <small className="reference">待移出题目：{pendingExclusion.body.sample_refs.join('、')}</small>
      <div className="action-row"><button className="control" disabled={busy} onClick={() => void reconcileExclusion()}>核对原题目移出请求</button>
        {canGovern && <button className="control" disabled={busy || !canResendExclusion} onClick={() => void resendExclusion()}>重传原题目移出请求</button>}</div>
    </div>}
    {(message || unknown) && <p role="status">{message}{unknown && ' 请先读取当前草稿核对。'}{unknown && canGovern && '确认实际结果后再修改。'}</p>}
    {state && <>
      <p className="evaluation-version">
        <span>{state.confirmed_at ? `已由 ${state.confirmed_by} 确认` : '待确认草稿'}</span>
        <span>{state.dataset_role === 'version_evaluation' ? '版本检查' : '开发校准'} · {state.data_basis === 'synthetic' ? '合成资料' : '真实资料'} · {state.sample_count} 题</span>
      </p>
      {!state.content_ready && <p>资料尚未完整保存，暂不能确认。</p>}
      {canEdit && state.dataset_role === 'internal_development' && state.current_draft_digest === state.definition_digest && <fieldset disabled={busy || unknown || restoringRefusal || !!pendingRefusal || !state.content_ready}>
        <legend>加入需拒答或澄清的开发校准题</legend>
        <label>情形<select value={caseKind} onChange={event => { setCaseKind(event.target.value as typeof caseKind); setCaseSources([]); setCaseEvidenceAtomRef(''); }}>
          <option value="no_answer">资料未给出答案</option><option value="source_ambiguity">标识对应多份资料</option>
        </select></label>
        <p>{caseKind === 'no_answer' ? '请核对所选资料的全部内容，确认没有答案。'
          : '请确认同一标识对应两份可读资料，且公开名称不同。'}草稿标签仍需用真实查询核验。</p>
        <label>测试问题<textarea required maxLength={8192} value={caseQuery}
          onChange={event => setCaseQuery(event.target.value)} /></label>
        <fieldset><legend>本题资料范围</legend>{state.source_version_refs.map(ref => <label key={ref}>
          <input type="checkbox" checked={caseSources.includes(ref)} onChange={event => { setCaseEvidenceAtomRef(''); setCaseSources(current =>
            event.target.checked ? [...current, ref].sort() : current.filter(value => value !== ref)); }} />
          <span className="reference">{ref}</span></label>)}</fieldset>
        {caseKind === 'no_answer' && <fieldset><legend>已核对的相关原文</legend>
          {content.value && caseSources.length === 1 && content.value.source_version_refs.includes(caseSources[0])
            ? <><p>选择与问题相关但未提供答案的片段。</p>
              {content.value.evidence_atom_refs.map((ref, index) => <label key={ref}>
              <input type="radio" checked={caseEvidenceAtomRef === ref} onChange={() => setCaseEvidenceAtomRef(ref)} />
              原文片段 {index + 1} <span className="reference">{ref}</span></label>)}</>
            : <p>请先选择一份资料，再打开该资料的草稿题核对原文。</p>}
        </fieldset>}
        <button className="control" type="button" disabled={caseSources.length !== (caseKind === 'source_ambiguity' ? 2 : 1)
          || !caseQuery.trim() || (caseKind === 'no_answer' && !isUuid7(caseEvidenceAtomRef))}
          onClick={() => void addRefusal()}>加入草稿并核对</button>
      </fieldset>}
      <div className="action-row evaluation-questions">{state.sample_refs.map((ref, index) => <button className="control" key={ref} disabled={busy}
        aria-pressed={content.value?.sample_ref === ref}
        onClick={() => void content.load(signal => client.evaluationSample(spaceRef, datasetRef, ref, state.definition_digest, signal))}>
        题目 {index + 1}</button>)}</div>
      {canEdit && state.dataset_role === 'internal_development' && state.confirmed_at === null
        && state.current_draft_digest === state.definition_digest && state.content_ready && <fieldset
          disabled={busy || unknown || restoringExclusion || !!pendingExclusion || !!pendingRefusal}>
          <legend>从当前开发草稿移出不合适的题目</legend>
          <p>请核对原文并至少保留一题。移出后会生成新的定义摘要。</p>
          {state.sample_refs.map((ref, index) => <label key={ref}>
            <input type="checkbox" checked={excludedRefs.includes(ref)} onChange={event => setExcludedRefs(current =>
              event.target.checked ? [...current, ref].sort() : current.filter(value => value !== ref))} />
            题目 {index + 1} <span className="reference">{ref}</span>
          </label>)}
          <button className="control" type="button" disabled={!excludedRefs.length || excludedRefs.length >= state.sample_count}
            onClick={() => void excludeSamples()}>移出所选题目并保存新草稿</button>
        </fieldset>}
      {state.next_after_ref && <button className="control" disabled={busy} onClick={() => {
        content.clear(''); void load(state.definition_digest, state.next_after_ref!);
      }}>后续题目（每页 50 项）</button>}
      {content.message && <p role="status">{content.message}</p>}
      {content.value && <EvaluationSampleEditor key={`${content.value.definition_digest}:${content.value.sample_ref}`}
        client={client} spaceRef={spaceRef}
        sample={content.value} canGovern={canEdit} disabled={busy || unknown}
        onSave={body => void save(content.value!, body)} onClose={() => content.clear('')} />}
      {!content.value && canEdit && state.current_draft_digest === state.definition_digest && <div className="evaluation-confirm">
        <h4>确认整个题集</h4>
        <p>确认后，运行检查将使用本版全部 {state.sample_count} 道题。</p>
        <button className="control" disabled={busy || unknown || !state.content_ready}
          onClick={() => void confirm()}>已核对标准事实，确认本次评测集</button>
      </div>}
    </>}
  </div>;
}
