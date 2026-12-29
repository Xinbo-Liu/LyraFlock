/** 发布工作区保留资料上下文，草稿和确认范围由服务端持久化。 */
import type { KnowledgeClient } from '../api/knowledgeClient';
import { useEffect, useRef, useState } from 'react';
import { newOperationRef, type CatalogItem, type KnowledgeMutation,
  type SourceUseTerms } from '../api/client';
import type { KnowledgeOperations } from '../knowledge/useKnowledgeOperations';
import type { KnowledgeMutationResult } from '../knowledge/useKnowledgeMutation';
import { useKnowledgeResource } from '../knowledge/knowledgeResources';
import { knowledgeSpaceLabel, sourceVersionNotice, time } from '../knowledge/knowledgeViews';
import { UseTermsForm, UseConfirmationDetails } from './UseConditions';
import { HelpPopover } from '../shared/HelpPopover';
import type { NavigationGuard } from '../shared/workspaces';
import { usePublicationWorkspace, type PublicationSelection } from './usePublicationWorkspace';
import './SpaceRelease.css';
import { PublicationProgress, publicationBlockers } from './PublicationProgress';
import { materialViewerHref } from '../materials/viewerRoute';

type Selection = PublicationSelection;
type SourceContext = { spaceRef: string; sourceRef: string; label: string };
type TermsEditor = { reference: string; revision: string; accessRevision: string };
const usageReasons = { missing: '尚未设置', not_yet_valid: '尚未生效', expired: '已到期' } as const;

function SourcePreview({ client, observer, spaceRef, sourceRef }: {
  client: KnowledgeClient; observer: KnowledgeOperations; spaceRef: string; sourceRef: string;
}) {
  const [after, setAfter] = useState<string>();
  const page = useKnowledgeResource(observer, `${spaceRef}:publication-source:${sourceRef}:${after ?? ''}`,
    signal => client.catalog('source_versions', { space_ref: spaceRef, subject_ref: sourceRef, after_ref: after }, signal), () => false);
  return <section aria-label="资料预览">{page.error && <p role="alert">{page.error}</p>}
    {page.checking && <p role="status">正在读取资料版本…</p>}
    {page.data?.items.map(item => <article key={item.source_version_ref}><strong>{item.version_label}</strong>
      <p>导入时间：{time(item.created_at)}</p><p>{sourceVersionNotice(item)}</p>
      <UseConfirmationDetails value={item.rights_confirmation} />
      {item.rights_state !== 'expired' && item.content_retention_state === 'retained'
        && <a className="control" href={materialViewerHref({ spaceRef, versionRef: item.source_version_ref })}
          target="_blank" rel="noopener noreferrer">在新页面查看原文</a>}</article>)}
    {after && <button className="control" onClick={() => setAfter(undefined)}>最新版本</button>}
    {page.data?.next_after_ref && <button className="control" onClick={() => setAfter(page.data!.next_after_ref!)}>更早版本</button>}
  </section>;
}

function ExceptionEditor({ client, observer, spaceRef, versionRef, targetLabel, busy, available, onSubmit, onCancel, onDirtyChange }: {
  client: KnowledgeClient; observer: KnowledgeOperations; spaceRef: string; versionRef: string; targetLabel: string;
  busy: boolean; available: boolean; onSubmit: (terms: SourceUseTerms) => Promise<boolean>; onCancel: () => void;
  onDirtyChange: (dirty: boolean) => void;
}) {
  const value = useKnowledgeResource(observer, `${spaceRef}:publication-exception:${versionRef}`,
    signal => client.publicationDraftException(spaceRef, versionRef, signal), () => false, available, true);
  return <section>{value.error && <><p role="alert">{value.error}</p>
    <button className="control" disabled={!available} onClick={() => void value.refresh()}>重新读取例外</button></>}
    {value.data === undefined ? <>{!value.error && <p role="status">正在读取版本使用例外…</p>}
      <button className="control" onClick={onCancel}>取消</button></>
      : <UseTermsForm title="本版本使用例外" targetLabel={targetLabel} initial={value.data ?? undefined}
        submitLabel="保存草稿" busy={busy || value.checking || Boolean(value.error)} onSubmit={onSubmit} onCancel={onCancel}
        onDirtyChange={onDirtyChange} />}
  </section>;
}

export function SpaceRelease({ client, observer, spaceRef, space, disabled, available = true, publicationRef, onPublicationChange,
  sourceContext, onClose, onSubmit, onChanged, registerNavigationGuard }: {
  client: KnowledgeClient; observer: KnowledgeOperations; spaceRef: string;
  space: CatalogItem<'space'>; disabled: boolean; available?: boolean; publicationRef?: string; onPublicationChange: (reference?: string) => void;
  sourceContext?: SourceContext | null; onClose: () => void; onChanged: () => void;
  onSubmit: (mutation: KnowledgeMutation) => Promise<KnowledgeMutationResult>;
  registerNavigationGuard?: (guard: NavigationGuard | null) => void;
}) {
  const leaveDialog = useRef<HTMLDialogElement>(null);
  const [leaveAction, setLeaveAction] = useState<(() => void) | null>(null);
  const model = usePublicationWorkspace(client, observer, spaceRef, available, publicationRef, onPublicationChange);
  const { run, draft, preflight, snapshot, usageBlockers, policy, busy, pending } = model;
  const [editingTerms, setEditingTerms] = useState<TermsEditor | null>(null);
  const editor = editingTerms?.reference ?? null;
  const [termsDirty, setTermsDirty] = useState(false);
  const dirty = model.dirty || termsDirty;
  const blockersPanel = useRef<HTMLElement>(null);
  const editorPanel = useRef<HTMLElement>(null);
  const opener = useRef<HTMLButtonElement | null>(null);
  const [preview, setPreview] = useState<string | null>(null);
  const [cursors, setCursors] = useState<(string | undefined)[]>([undefined]);
  const after = cursors[cursors.length - 1];
  const sourcePage = useKnowledgeResource(observer, `${spaceRef}:publication-sources:${after ?? ''}`,
    signal => client.publicationSources(spaceRef, after, signal), () => false, available, true);
  const seenRevision = useRef('');
  useEffect(() => {
    registerNavigationGuard?.(dirty ? action => setLeaveAction(() => action) : null);
    const beforeUnload = (event: BeforeUnloadEvent) => { event.preventDefault(); event.returnValue = ''; };
    if (dirty) window.addEventListener('beforeunload', beforeUnload);
    return () => { registerNavigationGuard?.(null); window.removeEventListener('beforeunload', beforeUnload); };
  }, [dirty, registerNavigationGuard]);
  useEffect(() => { if (leaveAction) leaveDialog.current?.showModal(); else leaveDialog.current?.close(); }, [leaveAction]);
  useEffect(() => {
    if (!editor) {
      opener.current?.focus();
      opener.current = null;
      return;
    }
    editorPanel.current?.scrollIntoView?.({ block: 'start' });
    editorPanel.current?.focus({ preventScroll: true });
  }, [editor]);
  function leave() {
    if (dirty && !registerNavigationGuard) setLeaveAction(() => onClose); else onClose();
  }
  useEffect(() => {
    const revision = run.data ? `${run.data.publication_ref}:${run.data.revision}` : '';
    if (available && revision && revision !== seenRevision.current) {
      seenRevision.current = revision; onChanged(); observer.resources.invalidate(`${spaceRef}:processing:`);
    }
  }, [run.data?.publication_ref, run.data?.revision, available]);
  const active = Boolean(run.data && !['published', 'stopped'].includes(run.data.phase));
  const locked = !available || disabled || busy || Boolean(pending);
  const reviewing = run.data?.actions.includes('reconfirm') ?? false;
  const editingLocked = locked || draft.checking || Boolean(draft.error) || active && !reviewing;
  const selection = model.selection;
  const sources = snapshot ? [...snapshot.sources, ...snapshot.excluded_sources]
    .sort((left, right) => left.source_version_ref.localeCompare(right.source_version_ref)) : [];
  const publicationMembers = snapshot && !preflight.checking && !preflight.error
    ? new Set(snapshot.sources.map(item => item.source_version_ref)) : null;
  const currentSources = new Map(snapshot?.sources.map(item => [item.source_version_ref, item]));
  const hasRuleBlocker = usageBlockers.some(item => item.terms_source === 'space_rule');
  const usageGroups = new Map<string, (typeof usageBlockers)[number][]>();
  for (const item of usageBlockers) {
    const key = `${item.terms_source}:${item.reason}`;
    const group = usageGroups.get(key);
    if (group) group.push(item);
    else usageGroups.set(key, [item]);
  }
  const usageByVersion = new Map(usageBlockers.map(item => [item.source_version_ref, item]));
  const editingSource = editor ? sources.find(item => item.source_version_ref === editor) : undefined;
  const targetLabel = `${editingSource?.source_label ?? '所选资料'} · ${editingSource?.version_label ?? editor}`;
  const oldSources = new Map(run.data?.snapshot.sources.map(item => [item.source_version_ref, item]));
  const chosen = new Set(selection?.[selection.mode === 'selected' ? 'included_version_refs' : 'excluded_version_refs']);
  const conflicts = new Map(selection?.conflicts.map(item => [item.source_version_ref, item]));
  const exceptionRefs = new Set(draft.data?.selection.exceptions?.map(item => item.source_version_ref));
  const serverChoices = new Set(draft.data?.selection[draft.data.selection.mode === 'selected' ? 'included_version_refs' : 'excluded_version_refs']);
  const focusedSources = sources.filter(item => item.source_ref === sourceContext?.sourceRef);
  const focusedRefs = new Set(focusedSources.map(item => item.source_version_ref));
  const pageSources = [...focusedSources, ...(sourcePage.data?.items ?? []).filter(item => !focusedRefs.has(item.source_version_ref))];
  const error = model.error || run.error || draft.error || preflight.error || policy.error || sourcePage.error;
  function setEditor(reference: string | null, trigger?: HTMLButtonElement) {
    if (reference === null) { setEditingTerms(null); return; }
    const revision = reference === 'rule' ? space.usage_rule_revision : draft.data?.revision;
    if (revision === undefined) return;
    opener.current = trigger ?? null;
    setEditingTerms({ reference, revision, accessRevision: space.access_revision });
  }
  function save(value: Selection | ((current: Selection) => Selection)) { model.editSelection(value); }
  function adopted(ref: string) {
    return selection?.mode === 'selected' ? chosen.has(ref) : !chosen.has(ref);
  }
  function adoptPage(adopt: boolean) {
    if (!selection) return;
    save(current => {
      const field = current.mode === 'selected' ? 'included_version_refs' : 'excluded_version_refs';
      const chosen = new Set(current[field]);
      for (const item of pageSources) {
        if (adopt === (current.mode === 'selected')) chosen.add(item.source_version_ref);
        else chosen.delete(item.source_version_ref);
      }
      return { ...current, [field]: [...chosen].sort() };
    });
  }
  function adoptOne(ref: string, adopt: boolean) {
    if (!selection) return;
    save(current => {
      const field = current.mode === 'selected' ? 'included_version_refs' : 'excluded_version_refs';
      const chosen = new Set(current[field]);
      if (adopt === (current.mode === 'selected')) chosen.add(ref); else chosen.delete(ref);
      return { ...current, [field]: [...chosen].sort() };
    });
  }
  async function saveTerms(terms: SourceUseTerms, autoPublish = false) {
    if (!selection || !editingTerms) return false;
    let saved: boolean;
    if (editor === 'rule') {
      const result = await onSubmit({ name: 'businessWorkbenchKnowledgeSetUsageRule',
        parameters: { space_ref: spaceRef }, body: { operation_ref: newOperationRef(),
          expected_access_revision: editingTerms.accessRevision, expected_rule_revision: editingTerms.revision, terms,
          ...(autoPublish ? { auto_publish_new_sources: true } : {}) } });
      if (result.status !== 'accepted') throw new Error(result.message);
      saved = true;
    } else saved = await model.saveException(editingTerms.reference, terms, editingTerms.revision);
    if (saved) setEditingTerms(current => current === editingTerms ? null : current);
    return saved;
  }
  const checkingScope = !run.data || reviewing;
  const allAutomatic = !model.dirty && !!publicationMembers && pageSources.length > 1 &&
    pageSources.every(item => adopted(item.source_version_ref) && publicationMembers.has(item.source_version_ref) &&
      item.pending_use && !usageByVersion.has(item.source_version_ref));
  const policyPanel = policy.data && <details className="release-policy" aria-label="空间发布策略">
    <summary className="disclosure-trigger">空间发布策略</summary>
    <label><input type="checkbox" disabled={locked} checked={policy.data.require_second_confirmation}
      onChange={event => void model.setPolicy(event.target.checked)} />构建完成后再次确认发布</label>
    <p>只影响之后发起的发布，已受理的发布保持原设置。</p>
  </details>;
  return <section className="space-release-page" aria-labelledby="space-release-title">
    <header className="release-heading"><div><h1 id="space-release-title">发布工作区</h1><small>{knowledgeSpaceLabel(space)}</small></div>
      <button className="control" onClick={leave}>返回资料</button></header>
    {sourceContext && <p className="release-context">当前资料：<strong>{focusedSources[0]?.source_label || sourceContext.label || '已定位资料'}</strong> · 发布范围：整个知识空间</p>}
    {error && <p className="error-banner" role="alert">{error}</p>}
    {model.conflicted && <section className="notice" role="alert">
      <p>服务端草稿已更新，本地选择仍保留。请对照各行的服务端采用意向重新核对；保留本地选择后须再次保存。</p>
      <button className="control" disabled={editingLocked} onClick={model.keepLocalSelection}>按当前修订保留本地选择</button>
    </section>}
    {pending && <section className="notice" aria-label="发布请求待核对"><p>提交结果尚未确认。保留了原请求，可继续核对而不会重复发起。</p>
      <button className="control" disabled={!available || disabled || busy} onClick={model.reconcile}>核对原请求</button></section>}
    {available && run.data && <PublicationProgress value={run.data} client={client} observer={observer} />}
    {checkingScope && <section className="management-card" aria-label="本次发布范围">
      <div className="section-title">
        <div className="help-label"><h3>核对发布资料</h3>
          <HelpPopover label="发布流程说明"><p>统一确认所选版本，新增资料下次发布。可随时返回查看进度。</p></HelpPopover>
        </div>
        <div className="action-row">
        {space.audience_kind === 'organization_private' && !hasRuleBlocker && !editor && <button className="control" disabled={editingLocked}
          onClick={event => setEditor('rule', event.currentTarget)}>编辑空间使用规则</button>}
        <button className="control" disabled={!available || busy}
          onClick={() => observer.resources.refresh(`${spaceRef}:publication`)}>重新核对变更</button></div></div>
      <p hidden={Boolean(editor)} className="release-count">{model.dirty ? '已保存范围' : '本次发布'} · {snapshot?.blockers.includes('publication_capacity_exceeded') ? '至少 ' : ''}纳入 <strong>{snapshot?.sources.length ?? '—'} / {sourcePage.data?.total ?? '—'}</strong> 个版本</p>
      {reviewing && run.data && snapshot && <section aria-label="发布范围变化"><h4>与上次确认的差异</h4>
        <p>上次采用 {run.data.snapshot.sources.length} 个版本，本次采用 {snapshot.sources.length} 个版本。
          重新确认会保留原确认及全部处理记录，按下方范围继续。</p>
        {run.data.snapshot.rule_revision !== snapshot.rule_revision && <p>空间使用规则已变更。</p>}
        {run.data.snapshot.active_knowledge_version_ref !== snapshot.active_knowledge_version_ref && <p>当前活动版本已变更。</p>}
        {snapshot.sources.filter(item => !oldSources.has(item.source_version_ref))
          .map(item => <p key={item.source_version_ref}>新增：{item.source_label} · {item.version_label}</p>)}
        {run.data.snapshot.sources.filter(item => !currentSources.has(item.source_version_ref))
          .map(item => <p key={item.source_version_ref}>移出：{item.source_label} · {item.version_label}</p>)}
        {snapshot.sources.filter(item => oldSources.has(item.source_version_ref) && (oldSources.get(item.source_version_ref)!.scope_digest !== item.scope_digest
          || oldSources.get(item.source_version_ref)!.rights_digest !== item.rights_digest))
          .map(item => <p key={item.source_version_ref}>权限或使用条件变化：{item.source_label}</p>)}
      </section>}
      {preflight.checking && <p role="status">正在核对完整范围、使用条件和冲突…</p>}
      {snapshot?.reusable_candidate && <p className="notice">已有候选与本次范围、权限、使用条件及冲突决定一致，确认后可复用原构建结果。</p>}
      {snapshot?.blockers.filter(code => code !== 'publication_use_terms_required' || !usageBlockers.length)
        .map(code => <p key={code} role="alert">{publicationBlockers[code] ?? '当前范围存在阻断项，请核对资料。'}</p>)}
      {usageBlockers.length > 0 && <section ref={blockersPanel} hidden={Boolean(editor)} tabIndex={-1} className="release-usage-blockers" aria-label="使用条件待处理">
        <h4>{usageBlockers.length} 个版本需要修正使用条件</h4>
        {hasRuleBlocker && <button className="control"
          disabled={editingLocked || Boolean(editor)} onClick={event => setEditor('rule', event.currentTarget)}>修改空间规则</button>}
        {[...usageGroups].map(([key, group]) => {
          const { terms_source, reason } = group[0];
          const byRule = terms_source === 'space_rule';
          return <details key={key} open={!byRule && group.length === 1}>
            <summary className="disclosure-trigger">{byRule ? '空间使用规则' : '本版本使用例外'}{usageReasons[reason]}{usageGroups.size > 1 && ` · ${group.length} 个版本`}</summary>
            <ul>{group.map(item => {
              const source = currentSources.get(item.source_version_ref);
              return <li key={item.source_version_ref}>
                <strong>{source?.source_label ?? '待确认资料'} · {source?.version_label ?? item.source_version_ref}</strong>
                {!byRule && <button className="control" disabled={editingLocked || Boolean(editor)}
                  onClick={event => setEditor(item.source_version_ref, event.currentTarget)}>修改本版本例外</button>}
              </li>;
            })}</ul>
          </details>;
        })}
      </section>}
      {editor && <section ref={editorPanel} tabIndex={-1} className="release-terms-editor" aria-label="修正使用条件">
        <p>{editor === 'rule' ? '空间使用规则适用于未设置版本例外的待确认资料。'
          : <>只修改 <strong>{targetLabel}</strong> 的使用例外，优先于空间规则。</>}</p>
        {editor === 'rule' ? <UseTermsForm key={editor} title="空间使用规则" initial={space.usage_rule?.terms ?? undefined}
          initialAutoPublish={space.usage_rule?.auto_publish_new_sources ?? false}
          submitLabel="保存空间使用规则" busy={editingLocked} onSubmit={saveTerms} onCancel={() => setEditor(null)}
          onDirtyChange={setTermsDirty} />
          : <ExceptionEditor key={editor} client={client} observer={observer} spaceRef={spaceRef} versionRef={editor} targetLabel={targetLabel}
              busy={editingLocked} available={available} onSubmit={saveTerms} onCancel={() => setEditor(null)}
              onDirtyChange={setTermsDirty} />}
        {exceptionRefs.has(editor) && <button className="control" disabled={editingLocked}
          onClick={() => void model.saveException(editor, null).then(removed => {
            if (removed) setEditingTerms(current => current === editingTerms ? null : current);
          })}>移除使用例外</button>}
      </section>}
      <div hidden={Boolean(editor)}>
        {snapshot?.blockers.includes('publication_draft_stale') && selection && <button className="control"
          disabled={editingLocked} onClick={() => {
            const visible = new Set(sources.map(item => item.source_version_ref));
            void save({ ...selection, excluded_version_refs: selection.excluded_version_refs.filter(ref => visible.has(ref)),
              included_version_refs: selection.included_version_refs.filter(ref => visible.has(ref)),
              remove_exception_refs: (draft.data?.selection.exceptions ?? []).filter(item => !visible.has(item.source_version_ref))
                .map(item => item.source_version_ref),
              conflicts: selection.conflicts.filter(item => visible.has(item.source_version_ref)) });
          }}>清除失效的草稿选择</button>}
        {selection && <fieldset className="release-scope" disabled={editingLocked}><legend>选择方式</legend>
          <label><input type="radio" name="publication-selection-mode" checked={selection.mode === 'all'}
            onChange={() => save(current => ({ ...current, mode: 'all', included_version_refs: [], excluded_version_refs: [] }))} />全部可采用资料，逐项排除</label>
          <label><input type="radio" name="publication-selection-mode" checked={selection.mode === 'selected'}
            onChange={() => save(current => ({ ...current, mode: 'selected', included_version_refs: [], excluded_version_refs: [] }))} />仅采用明确选中的资料</label>
          <div className="help-label"><small>切换将清空逐项选择，保留例外和冲突处理。</small>
            <HelpPopover label="范围说明"><p>按替换、更正、补充关系和生效时间选定版本。排除已被替换或未生效的版本。</p></HelpPopover>
          </div>
        </fieldset>}
        {sourcePage.checking && <p role="status">正在读取可采用资料…</p>}
        {pageSources.length > 0 && <div className="action-row" aria-label="本页批量选择">
          <button className="control" disabled={editingLocked || !selection} onClick={() => adoptPage(true)}>本页全部采用</button>
          <button className="control" disabled={editingLocked || !selection} onClick={() => adoptPage(false)}>本页全部暂不采用</button>
        </div>}
        {allAutomatic && <p className="release-automatic">本页所列版本均已纳入，发布时自动确认使用条件。</p>}
        {pageSources.map(item => {
          const included = adopted(item.source_version_ref);
          const conflict = conflicts.get(item.source_version_ref);
          return <article className={`release-source-row${item.source_ref === sourceContext?.sourceRef ? ' is-focused' : ''}`} key={item.source_version_ref}>
            <div className="release-source-title">
              <button type="button" disabled={!available} aria-expanded={preview === item.source_ref}
                aria-label={`查看资料 ${item.source_label} ${item.version_label}`}
                onClick={() => setPreview(preview === item.source_ref ? null : item.source_ref)}>
                <strong>{item.source_label}</strong></button>
              <small title={item.source_version_ref}>{item.version_label === item.source_version_ref ? `版本 ${item.source_version_ref.slice(0, 8)}` : item.version_label}</small></div>
            {(!allAutomatic || model.conflicted) && <p data-blocked={included && !model.dirty && usageByVersion.has(item.source_version_ref) || undefined}>{!included ? '暂不采用' : model.dirty ? '选择已更改，保存后核对范围' : !publicationMembers
              ? preflight.checking ? '正在核对本次采用范围' : '本次采用范围尚未确定'
              : !publicationMembers.has(item.source_version_ref) ? '本次不纳入发布'
                : usageByVersion.has(item.source_version_ref) ? '已纳入 · 使用条件待处理'
                  : item.pending_use ? '已纳入 · 发布时自动确认使用条件' : '已纳入 · 使用条件已确认'}
              {model.conflicted && <small>服务端采用意向：{(draft.data?.selection.mode === 'selected'
                ? serverChoices.has(item.source_version_ref) : !serverChoices.has(item.source_version_ref)) ? '采用' : '暂不采用'}</small>}</p>}
            <label className="release-choice"><input type="checkbox" checked={included} disabled={editingLocked || !selection}
              onChange={() => adoptOne(item.source_version_ref, !included)} />
              <span className="visually-hidden">本次采用 {item.source_label} {item.version_label}</span></label>
            <div className="action-row">
              {item.pending_use && <button className="control control--quiet" disabled={editingLocked || Boolean(editor)}
                onClick={event => setEditor(item.source_version_ref, event.currentTarget)}>本版本使用例外</button>}
              {exceptionRefs.has(item.source_version_ref) && !editor && <button className="control" disabled={editingLocked}
                onClick={() => void model.saveException(item.source_version_ref, null)}>移除使用例外</button>}
            </div>
            {item.prior_conflict_group_refs.length > 0 && <label>已知冲突处理<select disabled={editingLocked || !selection}
              value={conflict ? conflict.conflict_group_ref ?? 'none' : ''} onChange={event => {
                if (!selection || !event.target.value) return;
                const group = event.target.value === 'none' ? null : event.target.value;
                save(current => ({ ...current, conflicts: [...current.conflicts.filter(value => value.source_version_ref !== item.source_version_ref),
                  { source_version_ref: item.source_version_ref, conflict_group_ref: group }]
                  .sort((a, b) => a.source_version_ref.localeCompare(b.source_version_ref)) }));
              }}><option value="">请选择处理方式</option><option value="none">已核对，本次不保留冲突标记</option>
              {item.prior_conflict_group_refs.map(ref => <option key={ref} value={ref}>保留现有冲突组 {ref.slice(0, 8)}</option>)}
            </select></label>}
            {available && preview === item.source_ref && <SourcePreview client={client} observer={observer} spaceRef={spaceRef} sourceRef={item.source_ref} />}
          </article>;
        })}
        {(cursors.length > 1 || sourcePage.data?.next_after_ref) && <div className="action-row"><button className="control"
          disabled={!available || cursors.length === 1} onClick={() => setCursors(value => value.slice(0, -1))}>上一页</button>
          <span>第 {cursors.length} 页</span><button className="control" disabled={!available || !sourcePage.data?.next_after_ref}
            onClick={() => sourcePage.data?.next_after_ref && setCursors(value => [...value, sourcePage.data!.next_after_ref!])}>下一页</button></div>}
      </div>
    </section>}
    {checkingScope && !editor && policyPanel}
    {sourceContext && snapshot && !focusedSources.length && <p role="status" className="notice">当前资料不在可采用范围中，请核对版本、使用条件及生效时间。</p>}
    <footer className="release-actions" hidden={Boolean(editor) && checkingScope} data-scope={checkingScope}>
      {run.data && <div className="action-row">{run.data.actions.includes('confirm') && <button className="control control--primary"
        disabled={locked} onClick={() => model.act('confirm')}>确认发布</button>}
        {run.data.actions.includes('retry') && <button className="control" disabled={locked}
          onClick={() => model.act('retry')}>重试当前步骤</button>}
        {run.data.actions.includes('stop') && <button className="control control--quiet" disabled={locked}
          onClick={() => model.act('stop')}>停止本次发布</button>}
        {!active && <button className="control" disabled={locked} onClick={model.newPublication}>准备下一次发布</button>}
      </div>}
      {model.dirty && <><span role="status">有未保存的更改</span>
        <button className="control control--primary" disabled={editingLocked || model.conflicted} onClick={() => void model.saveSelection()}>保存并核对</button>
        <button className="control" disabled={busy} onClick={model.discardSelection}>放弃本地更改</button></>}
      {checkingScope && !model.dirty && <span role="status">{preflight.checking ? '草稿已保存，正在核对'
        : preflight.error ? '草稿已保存，核对失败' : !snapshot || snapshot.draft_revision !== draft.data?.revision ? '草稿已保存，待核对'
          : usageBlockers.length ? <button type="button" className="control control--quiet" onClick={() => {
              blockersPanel.current?.focus({ preventScroll: true });
              blockersPanel.current?.scrollIntoView?.({ block: 'start' });
            }}>查看 {usageBlockers.length} 项使用条件问题</button>
          : snapshot.blockers.length ? '草稿已保存，请处理阻断项' : '草稿已保存，可确认'}</span>}
      {checkingScope && <div className="release-submit"><button className="control control--primary" disabled={locked || model.dirty || Boolean(editor) || !snapshot
        || preflight.checking || Boolean(preflight.error) || snapshot.draft_revision !== draft.data?.revision || snapshot.blockers.length > 0}
        onClick={() => reviewing ? model.act('reconfirm') : model.start()}>{reviewing ? '重新确认并继续'
          : snapshot?.policy.require_second_confirmation ? '确认并构建' : '确认并发布'}</button>
      </div>}
    </footer>
    {!checkingScope && policyPanel}
    <dialog ref={leaveDialog} className="leave-release-dialog" aria-label="保存发布草稿" onCancel={event => { event.preventDefault(); setLeaveAction(null); }}>
      <h3>{termsDirty ? '使用条件尚未保存' : '发布范围尚未保存'}</h3>
      <p>{termsDirty ? '继续编辑并保存使用条件，或放弃本次编辑后离开。' : '保存草稿后可以继续编辑，保存不会发起发布。'}</p>
      <div className="action-row">{!termsDirty && <button className="control control--primary" disabled={!available || disabled || busy || model.conflicted} onClick={async () => {
        if (await model.saveSelection()) { const action = leaveAction; setLeaveAction(null); action?.(); }
      }}>保存并离开</button>}
      <button className="control" disabled={busy} onClick={() => {
        model.discardSelection(); setEditor(null); const action = leaveAction; setLeaveAction(null); action?.();
      }}>放弃并离开</button>
      <button className="control" onClick={() => setLeaveAction(null)}>继续编辑</button></div>
    </dialog>
  </section>;
}
