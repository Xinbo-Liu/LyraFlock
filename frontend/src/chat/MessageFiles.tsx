/** 选择聊天资料或配置智能体绑定范围，核对已选文档的可用性并说明空选择的含义。 */
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { HelpPopover } from '../shared/HelpPopover';
import { workbenchInputLimits } from '../api/contract.generated';
import { BusinessWorkbenchApiClient, BusinessWorkbenchApiError, type CatalogPage, type MessageKnowledge } from '../api/client';
import { knowledgeSpaceLabel } from '../knowledge/knowledgeViews';
import { activeSourceState, documentAvailability, useDocumentCatalog } from '../knowledge/useDocumentCatalog';

const PAGE_SIZE = 20;
const nameKey = (value: string) => value.normalize('NFC').toLowerCase();
const knowledgeSelection = (spaceRef: string, sourceRefs: string[], mode?: MessageKnowledge['mode']): MessageKnowledge => ({
  mode: sourceRefs.length && mode === 'required' ? 'required' : 'auto',
  ...(spaceRef ? { space_ref: spaceRef } : {}), ...(sourceRefs.length ? { source_refs: sourceRefs } : {}) });

export function MessageFiles({ client, conversationId, settingsOpen, value, onChange, onSelectionReadinessChange, disabled, queryAvailable, openLibrary,
  binding = false, restricted = false, examples = [], onFillExample, hasStagedFiles = false }: {
  client: BusinessWorkbenchApiClient; conversationId: string; settingsOpen: boolean;
  value: MessageKnowledge; onChange: (value: MessageKnowledge, spaceLabel?: string) => void;
  onSelectionReadinessChange?: (ready: boolean, checking: boolean) => void;
  disabled: boolean; queryAvailable: boolean; openLibrary: () => void;
  binding?: boolean; restricted?: boolean; examples?: string[]; onFillExample?: (text: string) => void; hasStagedFiles?: boolean;
}) {
  const [spaces, setSpaces] = useState<CatalogPage<'spaces'>>({ view: 'spaces', items: [], next_after_ref: null });
  const [spacesAfter, setSpacesAfter] = useState<string>();
  const [spacesNotice, setSpacesNotice] = useState('');
  const [open, setOpen] = useState(false);
  const [draftSpace, setDraftSpace] = useState('');
  const [draftRefs, setDraftRefs] = useState<string[]>([]);
  const [search, setSearch] = useState('');
  const [page, setPage] = useState(0);
  const [refresh, setRefresh] = useState(0);
  const [selectionNotice, setSelectionNotice] = useState('');
  const [applying, setApplying] = useState(false);
  const dialog = useRef<HTMLDialogElement>(null);
  const reopenSpace = useRef({ client, conversationId, spaceRef: '' });
  if (reopenSpace.current.client !== client || reopenSpace.current.conversationId !== conversationId) {
    reopenSpace.current = { client, conversationId, spaceRef: '' };
  }
  if (value.mode !== 'disabled') reopenSpace.current.spaceRef = value.space_ref ?? '';
  const spacesRequest = useRef<AbortController | null>(null);
  const applyRequest = useRef<AbortController | null>(null);
  const originalRefs = value.source_refs ?? [];
  const originalSpace = value.mode === 'disabled' ? '' : value.space_ref ?? '';
  const automaticScope = restricted ? '仅在智能体绑定且当前有权查看的范围内按需检索'
    : '可按需检索该空间内全部可见的已发布资料';
  const emptySelection = binding ? '未选文档时绑定整个空间，使用时仍按查看权限检索。'
    : `未选文档时，${automaticScope}。`;
  const picking = settingsOpen && open;
  // 收起设置后仍需校验已应用的文档，发送按钮依赖这份结果。
  const applied = useDocumentCatalog(client, conversationId, originalSpace,
    !picking, originalRefs, false, refresh, !binding);
  const inventory = useDocumentCatalog(client, conversationId, draftSpace, picking,
    originalSpace === draftSpace ? originalRefs : [], true, refresh);
  const owner = useRef({ client, conversationId, settingsOpen, disabled, snapshot: inventory.snapshot });
  owner.current = { client, conversationId, settingsOpen, disabled, snapshot: inventory.snapshot };
  useEffect(() => {
    if (!applyRequest.current) return;
    applyRequest.current.abort(); applyRequest.current = null; setApplying(false);
    setSelectionNotice('请核对当前目录状态后重新应用选择。');
  }, [inventory.snapshot]);

  const cancel = useCallback(() => {
    if (!dialog.current?.open && !spacesRequest.current && !applyRequest.current) return;
    spacesRequest.current?.abort(); spacesRequest.current = null;
    applyRequest.current?.abort(); applyRequest.current = null; setApplying(false);
    setOpen(false); setDraftRefs([]); setDraftSpace(''); setSearch(''); setPage(0);
    setSpaces({ view: 'spaces', items: [], next_after_ref: null }); setSpacesAfter(undefined);
    setSpacesNotice(''); setSelectionNotice('');
  }, []);
  const loadSpaces = useCallback(async (after?: string) => {
    spacesRequest.current?.abort();
    const controller = new AbortController(); spacesRequest.current = controller;
    const isCurrent = () => !controller.signal.aborted
      && owner.current.client === client && owner.current.conversationId === conversationId
      && owner.current.settingsOpen && !owner.current.disabled && !document.hidden;
    setSpacesNotice('正在读取知识空间…');
    try {
      const result = await client.catalog('spaces', { after_ref: after }, controller.signal);
      if (!isCurrent()) return;
      setSpaces(result); setSpacesAfter(after); setSpacesNotice('');
    } catch (reason) {
      if (!isCurrent()) return;
      const denied = reason instanceof BusinessWorkbenchApiError && [401, 403, 404].includes(reason.status);
      if (denied) {
        setSpaces({ view: 'spaces', items: [], next_after_ref: null }); setSpacesAfter(undefined);
      }
      setSpacesNotice(denied ? '知识空间目录当前不可访问，请重新核对后刷新。' : '知识空间暂时不可读取，请刷新重试。');
    }
  }, [client, conversationId]);

  useEffect(() => { cancel(); }, [client, conversationId, settingsOpen, disabled, cancel]);
  useEffect(() => {
    const closeHidden = () => { if (document.hidden) cancel(); };
    const accountChannel = new BroadcastChannel('lyraflock-workbench-account'); accountChannel.onmessage = cancel;
    document.addEventListener('visibilitychange', closeHidden);
    return () => { accountChannel.close(); document.removeEventListener('visibilitychange', closeHidden);
      spacesRequest.current?.abort(); applyRequest.current?.abort(); };
  }, [cancel]);
  useEffect(() => {
    const element = dialog.current;
    if (picking && element && !element.open) element.showModal();
    if (!picking && element?.open) element.close();
  }, [picking]);

  function beginSelection() {
    if (!settingsOpen || disabled) return;
    setDraftSpace(originalSpace); setDraftRefs([...originalRefs]); setSearch(''); setPage(0);
    setSelectionNotice(''); setOpen(true); void loadSpaces();
  }
  function toggle(ref: string, selected: boolean) {
    if (!selected) { setDraftRefs(current => current.filter(item => item !== ref)); setSelectionNotice(''); return; }
    if (draftRefs.length >= workbenchInputLimits.selectedSources) { setSelectionNotice(`每次最多选择 ${workbenchInputLimits.selectedSources} 份文档，请先移除其他文档。`); return; }
    setDraftRefs(current => [...new Set([...current, ref])]); setSelectionNotice('');
  }
  const activeRefs = [...new Set(inventory.snapshot?.sources.map(item => item.source_ref) ?? [])];
  const documentId = (ref: string) => activeRefs.some(other => other !== ref && other.slice(-8) === ref.slice(-8))
    ? ref : ref.slice(-8);
  const names = new Set<string>();
  const repeated = new Set<string>();
  for (const ref of activeRefs) {
    const name = inventory.summaries[ref]?.source_label;
    if (name && names.has(name)) repeated.add(name);
    if (name) names.add(name);
  }
  const matches = activeRefs.filter(ref => {
    const summary = inventory.summaries[ref];
    return summary && nameKey(summary.source_label).includes(nameKey(search));
  });
  const pageCount = Math.max(1, Math.ceil(matches.length / PAGE_SIZE));
  const currentPage = Math.min(page, pageCount - 1);
  const displayedRefs = matches.slice(currentPage * PAGE_SIZE, (currentPage + 1) * PAGE_SIZE);
  const hiddenPicks = draftRefs.filter(ref => !displayedRefs.includes(ref) && activeRefs.includes(ref));
  const spaceReady = !draftSpace || Boolean(inventory.snapshot?.active_knowledge_version_ref);
  const verified = draftRefs.every(ref => documentAvailability(inventory.snapshot, inventory.summaries[ref], ref, inventory.loading, true).available);
  const canApply = picking && !disabled && !applying && spaceReady && !inventory.loading && !inventory.error
    && (!binding || Boolean(draftSpace)) && (!draftRefs.length || (queryAvailable && verified));
  const selectedCatalog = picking && originalSpace === draftSpace ? inventory : applied;
  const selectedLabels = originalRefs.map(ref => selectedCatalog.summaries[ref]?.source_label ?? `文档 ${ref.slice(-8)}`);
  const selectedFilesReady = originalRefs.length > 0 && queryAvailable && !selectedCatalog.loading && !selectedCatalog.error
    && originalRefs.every(ref => documentAvailability(selectedCatalog.snapshot, selectedCatalog.summaries[ref], ref, false, true).available);
  const selectedSpaceReady = queryAvailable && !selectedCatalog.loading && !selectedCatalog.error
    && Boolean(selectedCatalog.snapshot?.active_knowledge_version_ref);
  const selectionReady = value.mode === 'disabled' || (originalRefs.length ? selectedFilesReady
    : originalSpace && !binding ? selectedSpaceReady : value.mode !== 'required' || queryAvailable);
  const checking = !selectionReady && selectedCatalog.loading;
  useLayoutEffect(() => { onSelectionReadinessChange?.(selectionReady, checking); },
    [onSelectionReadinessChange, selectionReady, checking]);

  function applyFiles(refs: string[]) {
    const selection = knowledgeSelection(draftSpace, refs, value.mode);
    const space = binding && spaces.items.find(item => item.space_ref === draftSpace);
    if (space) onChange(selection, knowledgeSpaceLabel(space));
    else onChange(selection);
    cancel();
  }

  async function applySelection() {
    if (!canApply || applyRequest.current) return;
    if (!draftRefs.length) { applyFiles([]); return; }
    const originalSnapshot = inventory.snapshot;
    if (!originalSnapshot) return;
    const refs = [...draftRefs];
    const controller = new AbortController(); applyRequest.current = controller;
    const isCurrent = () => !controller.signal.aborted
      && owner.current.client === client && owner.current.conversationId === conversationId
      && owner.current.settingsOpen && !owner.current.disabled && !document.hidden
      && owner.current.snapshot === originalSnapshot;
    setApplying(true); setSelectionNotice('正在核对所选文档的当前版本和权限…');
    try {
      const result = await client.activeSources(draftSpace, refs, controller.signal);
      if (!isCurrent()) return;
      if (result.space_ref !== draftSpace || result.active_knowledge_version_ref !== originalSnapshot.active_knowledge_version_ref
        || activeSourceState(result) !== activeSourceState(originalSnapshot)) {
        setSelectionNotice('活动版本状态已变化，请核对刷新后的选择再应用。'); setRefresh(value => value + 1); return;
      }
      if (!refs.every(ref => documentAvailability(result, result.selected_sources.find(item => item.source_ref === ref), ref, false, true).available)) {
        setSelectionNotice('所选文档状态或访问权限已变化，请核对刷新后的选择。'); setRefresh(value => value + 1); return;
      }
      applyFiles(refs);
    } catch (reason) {
      if (!isCurrent()) return;
      if (reason instanceof BusinessWorkbenchApiError && [401, 403, 404].includes(reason.status)) {
        setSelectionNotice('所选文档当前不可访问，请重新核对目录。'); setRefresh(value => value + 1);
      } else setSelectionNotice('所选文档暂时无法核对，请保留选择并重试。');
    }
    finally { if (isCurrent()) { setApplying(false); applyRequest.current = null; } }
  }

  return <div className="message-files">
    <div className="message-files-tools">
      <button type="button" className="control control--quiet" onClick={openLibrary}>文件库</button>
      <button type="button" className="control message-files-trigger" aria-haspopup="dialog" aria-expanded={open}
        disabled={disabled} onClick={beginSelection}>{binding ? '绑定空间或文档' : '选择文档'}</button>
      {!binding && originalSpace && originalRefs.length > 0 &&
        <button type="button" className="control" aria-pressed={value.mode === 'required'} disabled={disabled}
          onClick={() => onChange({ ...value, mode: value.mode === 'required' ? 'auto' : 'required' })}>须引用资料</button>}
      {!binding && <button type="button" className="control control--quiet"
        disabled={disabled} onClick={() => {
          if (value.mode === 'disabled') onChange(knowledgeSelection(reopenSpace.current.spaceRef, []));
          else { reopenSpace.current.spaceRef = originalSpace; onChange({ mode: 'disabled' }); }
        }}>
        {value.mode === 'disabled' ? '开启资料检索' : '关闭资料检索'}</button>}
    </div>
    {!binding && originalRefs.length > 0 && <span>{value.mode === 'required'
      ? '回答须引用所选范围内的资料。依据不足时可能需要补充信息。'
      : '已限定查找范围，智能体按需检索。'}</span>}
    {originalRefs.length > 0 ? <details className="message-files-applied">
      <summary className="disclosure-trigger">已选 {originalRefs.length} 份文档</summary>
      {!binding && originalRefs.length === 1 && <p>移除后恢复自动模式，{automaticScope}。若不想检索，请选择「关闭资料检索」。</p>}
      <ul>{originalRefs.map((ref, index) => {
        const status = documentAvailability(selectedCatalog.snapshot, selectedCatalog.summaries[ref], ref, selectedCatalog.loading, true);
        return <li key={ref}><span>{selectedLabels[index]}</span><small>{status.status}</small>
          {!binding && <button className="control" type="button" disabled={disabled} aria-label={`移除 ${selectedLabels[index]}（${ref}）`}
            onClick={() => onChange(knowledgeSelection(originalSpace, originalRefs.filter(item => item !== ref), value.mode))}>移除</button>}</li>;
      })}</ul>
      {selectedCatalog.error && <p role="status">{selectedCatalog.error}</p>}
    </details> : value.mode === 'disabled' ? <span>资料检索已关闭</span>
      : binding ? null : originalSpace ? <span>{automaticScope} · {originalSpace.slice(-8)}</span>
        : <details className="usage-note">
          <summary>{hasStagedFiles ? '使用会话附件' : '自动选择资料'}</summary>
          <p>{restricted ? `${hasStagedFiles ? '本次使用会话附件。' : ''}${automaticScope}。`
            : hasStagedFiles ? '本次使用会话附件；如需同时检索已发布资料，请选择知识空间。'
            : '有近期附件时按需回看附件，否则自动检索有权查看的已发布资料。'}</p>
        </details>}
    {!binding && originalSpace && !selectionReady && !picking && <button type="button" className="control control--quiet"
      disabled={disabled || applied.loading} onClick={() => setRefresh(value => value + 1)}>刷新资料状态</button>}
    <dialog className="message-files-dialog" ref={dialog} aria-labelledby="message-files-title"
      onCancel={event => { event.preventDefault(); cancel(); }}
      onClose={event => { if (!event.currentTarget.open) cancel(); }}>
      <div className="dialog-heading"><div>{binding && <p className="eyebrow">智能体知识范围</p>}<div className="help-label">
        <h2 id="message-files-title">选择文档</h2>
        <HelpPopover label="文档检索范围说明">
          <p>勾选文档可缩小检索范围。{emptySelection}</p>
          <p>{binding ? '每次绑定一个空间。再次应用同一空间时，将替换原文档范围。'
            : restricted ? '选择超出智能体绑定范围的空间或文档将无法发送。'
            : '成员按分享范围查看，管理员按管理范围查看。可在「知识库」关闭检索。'}</p>
        </HelpPopover>
      </div></div>
        <button className="control" type="button" onClick={cancel}>取消</button></div>
      <div className="message-files-body">
        {!queryAvailable && <p className="document-status" role="status">资料查询尚未就绪，仍可浏览或上传文件。</p>}
        <label className="message-files-space">知识空间<select className="field-control" value={draftSpace} disabled={disabled || applying}
          onChange={event => { setDraftSpace(event.target.value); setDraftRefs([]); setSearch(''); setPage(0); setSelectionNotice(''); }}>
          <option value="">请选择空间</option>
          {draftSpace && !spaces.items.some(item => item.space_ref === draftSpace)
            && <option value={draftSpace}>当前空间 · {draftSpace.slice(-8)}</option>}
          {spaces.items.filter(item => item.state === 'active').map(item => <option key={item.space_ref}
            value={item.space_ref}>
            {knowledgeSpaceLabel(item)}
            {spaces.items.some(other => other.space_ref !== item.space_ref && knowledgeSpaceLabel(other) === knowledgeSpaceLabel(item))
              && ` · ${item.space_ref.slice(-8)}`}
            {!item.active_knowledge_version_ref && item.space_ref !== draftSpace ? ' · 尚未启用资料版本' : ''}</option>)}
        </select></label>
        <div className="message-files-paging">
          {spacesAfter && <button className="control" type="button" onClick={() => void loadSpaces()}>返回空间首页</button>}
          {spaces.next_after_ref && <button className="control" type="button" onClick={() => void loadSpaces(spaces.next_after_ref ?? undefined)}>下一页空间</button>}
          <button className="control control--quiet" type="button" onClick={() => { void loadSpaces(spacesAfter); setRefresh(value => value + 1); }}>刷新目录</button>
          <button className="control control--quiet" type="button" onClick={() => { cancel(); openLibrary(); }}>打开文件库</button>
        </div>
        {spacesNotice && <p role="status">{spacesNotice}</p>}
        {draftSpace && <>
          {inventory.snapshot?.active_knowledge_version_ref && (restricted || !draftRefs.length) &&
            <p className="document-status">{restricted ? '指定文档仅限智能体绑定且当前有权查看的资料。' : emptySelection}</p>}
          {(activeRefs.length > 0 || search) && <label className="message-files-search">文档名称<input className="field-control" type="search" value={search} placeholder="输入文档名称"
            onChange={event => { setSearch(event.target.value); setPage(0); }} /></label>}
          {inventory.loading && <p role="status">正在读取文档名称与状态：{inventory.loaded} / {inventory.total || '待确认'}。
            名称查询将覆盖完整活动集合。</p>}
          {inventory.notice && <p role="status">{inventory.notice}</p>}
          {inventory.error && <p className="document-warning" role="alert">{inventory.error}</p>}
          {!inventory.loading && !inventory.error && inventory.snapshot?.active_knowledge_version_ref === null
            && <p className="document-empty" role="status">当前空间尚未启用资料版本。</p>}
          {hiddenPicks.length > 0 && <div className="message-files-hidden">
            <strong>当前列表外已选 {hiddenPicks.length} 份</strong>
            <ul>{hiddenPicks.map(ref => {
              const title = inventory.summaries[ref]?.source_label;
              return <li key={ref}><span>{title || '文档'}{(!title || repeated.has(title)) && ' · ' + documentId(ref)}</span>
                <button type="button" className="control control--quiet" disabled={disabled || applying}
                  aria-label={`取消选择 ${title ?? ''}（${ref}）`} onClick={() => toggle(ref, false)}>移除</button></li>;
            })}</ul>
          </div>}
          <section className="message-files-list" aria-label="可选文档">
            {displayedRefs.map(ref => {
              const item = inventory.summaries[ref];
              const status = documentAvailability(inventory.snapshot, item, ref, inventory.loading);
              const checked = draftRefs.includes(ref);
              return <label key={ref} className="message-files-source">
                <input type="checkbox" checked={checked} aria-label={`选择 ${item.source_label}（${ref}）`}
                  disabled={disabled || applying || (!checked && (!status.available || draftRefs.length >= workbenchInputLimits.selectedSources))}
                  onChange={event => toggle(ref, event.target.checked)} />
                <span><strong title={ref}>{item.source_label}</strong>
                  {repeated.has(item.source_label) && <small title={ref}>文档标识 · {documentId(ref)}</small>}
                  <span className={status.current ? 'visually-hidden' : `source-readiness ${status.available ? 'ready' : 'blocked'}`}>{status.status}</span></span>
              </label>;
            })}
            {!matches.length && inventory.snapshot?.active_knowledge_version_ref && !inventory.loading && !inventory.error
              && <p className="document-empty">{search ? '没有匹配名称的文档。' : '当前没有可显示的文档。'}</p>}
          </section>
          {pageCount > 1 && <div className="message-files-paging">
            <button className="control" type="button" disabled={currentPage === 0} onClick={() => setPage(currentPage - 1)}>上一页文档</button>
            <span>第 {currentPage + 1} / {pageCount} 页 · 已读取名称中匹配 {matches.length} 份</span>
            <button className="control" type="button" disabled={currentPage + 1 >= pageCount} onClick={() => setPage(currentPage + 1)}>下一页文档</button>
          </div>}
          {inventory.snapshot && !inventory.loading && !inventory.error && draftRefs.some(ref => !activeRefs.includes(ref))
            && <section aria-label="失效的已选文档" className="notice">
            <p>部分原选择已不属于活动版本，请移除后应用。</p>
            {draftRefs.filter(ref => !activeRefs.includes(ref)).map(ref => <div key={ref}>
              {inventory.summaries[ref]?.source_label ?? `文档 ${ref.slice(-8)}`} · 未进入活动版本
              <button className="control" type="button" onClick={() => toggle(ref, false)}>移除失效文档</button></div>)}
          </section>}
        </>}
        {selectionNotice && <p role="status">{selectionNotice}</p>}
        {selectedFilesReady && onFillExample && examples.length > 0 && <section className="message-files-examples" aria-label="当前文件提问示例">
          <h3>依据已应用文档提问</h3>
          {examples.map(example => <button className="control" type="button" key={example} onClick={() => { onFillExample(example); cancel(); }}>填入示例：{example}</button>)}
        </section>}
      </div>
      <div className="message-files-actions">
        {!binding && !draftRefs.length && <span className="message-files-count">{draftSpace || restricted
          ? `应用后恢复自动模式，${automaticScope}。`
          : '应用后恢复自动选择资料。若不想检索，请返回并关闭资料检索。'}</span>}
        {draftSpace && (activeRefs.length > 0 || draftRefs.length > 0) && <span role="status" className="message-files-count">已勾选 {draftRefs.length} / {workbenchInputLimits.selectedSources} 份文档</span>}
        <div className="action-row">
          {draftRefs.length > 0 && <button className="control" type="button" disabled={applying} onClick={() => { setDraftRefs([]); setSelectionNotice(''); }}>清空选择</button>}
          <button type="button" className={canApply && queryAvailable && (draftSpace || originalSpace) ? 'control control--primary' : 'control'}
            disabled={!canApply || (!draftSpace && !originalSpace && value.mode !== 'disabled')} onClick={() => void applySelection()}>应用选择</button>
        </div>
      </div>
    </dialog>
  </div>;
}
