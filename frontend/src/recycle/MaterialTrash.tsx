/** 读取所选空间的回收资料并接续恢复、永久删除及原操作；不持有文件库页面或上传状态。 */
import type { KnowledgeClient } from '../api/knowledgeClient';
import { useEffect, useRef, useState } from 'react';
import { newOperationRef, sourceRestoreReasons, type CatalogItem, type KnowledgeMutation } from '../api/client';
import { KnowledgeSpaceIdentity, KnowledgeSpacePicker } from '../knowledge/KnowledgeSpacePicker';
import { SourceOwnership } from '../materials/SourceOwnership';
import { useKnowledgeCatalog } from '../knowledge/useKnowledgeCatalog';
import type { KnowledgeOperations } from '../knowledge/useKnowledgeOperations';
import { useKnowledgeMutation } from '../knowledge/useKnowledgeMutation';
import { useKnowledgeRequests } from '../knowledge/useKnowledgeRequests';
import { knowledgeState, size, time } from '../knowledge/knowledgeViews';
import './RecyclePage.css';

type SourceMutation = Extract<KnowledgeMutation, { name: 'businessWorkbenchKnowledgeSourceAction' }>;

export function MaterialTrash({ client, operations, spaceRef = '', onSpaceChange, onOpenProcessing }: {
  client: KnowledgeClient; spaceRef?: string; onSpaceChange: (value: string) => void;
  operations: KnowledgeOperations;
  onOpenProcessing: (spaceRef: string, operationRef?: string) => void;
}) {
  const [revision, setRevision] = useState(0);
  const requests = useKnowledgeRequests(client, spaceRef);
  const [errorState, setErrorState] = useState<{ owner: symbol; message: string } | null>(null);
  const error = errorState?.owner === requests.key ? errorState.message : '';
  const setError = (message: string) => setErrorState({ owner: requests.key, message });
  const directory = useKnowledgeCatalog({ client, spaceRef, operationObserver: operations,
    query: { view: 'recycle', rememberPage: true },
    visible: true, revision, onError: setError, onSpaceChange });
  const { space, catalog, configured, catalogError, refresh, refreshAfterChange, catalogCursor } = directory;
  const [notice, setNotice] = useState('');
  const mutations = useKnowledgeMutation(client, spaceRef, {
    operationObserver: operations,
    onError: setError, onRejected: () => refresh(catalogCursor.current),
    onStorageFailure: reference => setNotice('浏览器暂存不可用，请保留原操作引用：' + reference + '。'),
    onAccepted: async operation => {
      if (operation.space_ref === spaceRef) setNotice('已受理，可在文件处理中心查看进展。');
      await refreshAfterChange(catalogCursor.current, '操作已经受理，列表暂未刷新：');
    },
  });
  const { busy, pending, canResend, reconcile } = mutations;
  useEffect(() => {
    if (!notice) return;
    const timer = window.setTimeout(() => setNotice(''), 5000);
    return () => window.clearTimeout(timer);
  }, [notice]);
  const disabled = busy || pending !== null || !space || Boolean(space.pending_access_revision) || configured !== true;
  const publicAdministrator = space?.audience_kind === 'platform_public'
    && client.sessionIdentity?.role === 'platform_admin';
  const canGovern = publicAdministrator || (space?.audience_kind === 'organization_private'
    && client.sessionIdentity?.capabilities.includes('build'));
  const [confirmation, setConfirmation] = useState<{ request: SourceMutation; name: string } | null>(null);
  const dialog = useRef<HTMLDialogElement>(null), cancel = useRef<HTMLButtonElement>(null);
  const returnFocus = useRef<HTMLElement | null>(null);
  useEffect(() => {
    if (confirmation && !dialog.current?.open) { dialog.current?.showModal(); cancel.current?.focus(); }
    if (!confirmation && dialog.current?.open) dialog.current.close();
  }, [confirmation]);
  async function submit(value: KnowledgeMutation) {
    setConfirmation(null); await mutations.mutate(value);
  }
  function actOnSource(item: CatalogItem<'recycle'>, action: 'restore' | 'purge') {
    if (disabled || !space || action === 'restore' && item.restore_reason !== 'available') return;
    const value: SourceMutation = { name: 'businessWorkbenchKnowledgeSourceAction',
      parameters: { space_ref: spaceRef, source_ref: item.source_ref, action },
      body: { operation_ref: newOperationRef(), expected_access_revision: space.access_revision } };
    if (action === 'purge') {
      returnFocus.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
      setConfirmation({ request: value, name: item.source_label });
    } else void submit(value);
  }
  const picker = <KnowledgeSpacePicker spaceRef={spaceRef} spaces={directory.spaces} after={directory.spacesAfter}
    error={directory.spacePickerError} load={directory.loadSpaces} onSelect={onSpaceChange} />;
  return <section className="recycle-section material-trash" aria-label="资料回收站">
    {spaceRef && <div className="knowledge-scope-bar">
      <KnowledgeSpaceIdentity spaceRef={spaceRef} space={space} />
      <div className="knowledge-scope-actions">
        {picker}
        <button className="control" onClick={() => onOpenProcessing(spaceRef)}>处理中心</button>
      </div>
    </div>}
    <div className="recycle-toolbar"><strong>资料保留 30 天 · 含全部版本</strong>
      {spaceRef && <button className="control" disabled={busy} onClick={() => { setError(''); setRevision(value => value + 1); void refresh(catalogCursor.current); }}>刷新资料回收站</button>}
    </div>
    {(error || catalogError) && <p className="error-banner" role="alert">{error || catalogError}</p>}
    {notice && <div className="notice" role="status"><p>{notice}</p>
      {mutations.receipt?.spaceRef === spaceRef && <button className="control"
        onClick={() => onOpenProcessing(spaceRef, mutations.receipt!.operationRef)}>查看处理详情</button>}
      <button className="control" onClick={() => setNotice('')}>关闭提示</button></div>}
    {configured === false && <p className="notice">本实例未启用知识库。请联系管理员启用后再试。</p>}
    {space?.pending_access_revision && <p className="notice">访问状态尚未完成发布，请核对相关操作，发布完成后再继续修改。</p>}
    {pending && <section className="notice"><h3>提交结果待核对</h3><p className="reference">原操作：{pending.body.operation_ref}</p>
      {'space_ref' in pending.parameters && <p className="reference">所属空间：{String(pending.parameters.space_ref)}</p>}
      <p>先查询原操作；暂未查到记录时，可重传完全相同的请求。</p>
      <div className="action-row"><button className="control" disabled={busy} onClick={() => void reconcile()}>查询原操作</button>
        <button className="control" disabled={busy || !canResend} onClick={() => void submit(pending)}>重传原请求</button></div>
    </section>}
    <div className="recycle-table-wrap">
      {!spaceRef && <div className="space-start">
        <p>选择空间后，查看移入回收站的资料。</p>
        {picker}
      </div>}
      {spaceRef && !catalog && !error && !catalogError && configured !== false && <p className="recycle-status" role="status">正在读取回收资料…</p>}
      {catalog?.items.length === 0 && <div className="recycle-empty"><h2>当前页暂无回收资料。</h2><p>移入回收站的资料会显示在这里。</p></div>}
      {catalog?.view === 'recycle' && catalog.items.length > 0 && <table className="recycle-table" role="table"><thead><tr>
        <th scope="col">资料</th><th scope="col">恢复截止</th><th scope="col">操作</th>
      </tr></thead><tbody>{catalog.items.map(item => <tr key={item.ref} role="row">
        <td data-label="资料"><strong>{item.source_label}</strong>
          <details><summary className="disclosure-trigger">{knowledgeState(item.state)} · 共 {item.version_count} 个版本</summary>
            <small className="reference">资料引用 · {item.source_ref}</small>
            <SourceOwnership source={item} audience={space?.audience_kind} />
            <small>{knowledgeState(item.rights_state)}</small>
            <small title="来源当前保留对象的占用；0 B 不表示原文件为空。">现存对象占用 · {size(item.size_bytes)}</small>
            {item.restore_reason === 'available' && <small>{sourceRestoreReasons.available}</small>}
          </details></td>
        <td data-label="恢复截止">{time(item.purge_after)}</td>
        <td data-label="操作">{(canGovern || (space?.audience_kind === 'organization_private' && item.owned)) && <>
          <button className="control" disabled={disabled || item.restore_reason !== 'available'}
            onClick={() => actOnSource(item, 'restore')}>恢复</button>
          <button className="control control--danger" disabled={disabled}
            onClick={() => actOnSource(item, 'purge')}>永久删除</button>
          {item.restore_reason !== 'available' && <small>{(item.restore_reason && sourceRestoreReasons[item.restore_reason])
            || '恢复资格尚未核验，请刷新列表。'}</small>}</>}</td>
      </tr>)}</tbody></table>}
    </div>
    {(catalogCursor.current || catalog?.next_after_ref) && <nav className="recycle-pagination" aria-label="资料回收分页">
      {catalogCursor.current && <button className="control" disabled={!spaceRef} onClick={() => void refresh()}>首页</button>}
      {catalog?.next_after_ref && <button className="control" onClick={() => void refresh(catalog.next_after_ref ?? undefined)}>下一页（每页 50 项）</button>}
    </nav>}
    <dialog className="knowledge-space-dialog danger-confirm" ref={dialog} aria-labelledby="knowledge-purge-title"
      onClose={() => { setConfirmation(null); returnFocus.current?.focus({ preventScroll: true }); }}>
      <h2 id="knowledge-purge-title">确认永久删除</h2>
      {confirmation && <strong>{confirmation.name}</strong>}
      <p>这份资料及全部历史版本将无法访问，相关内容与历史回答也会被清理。</p>
      <p><strong>请求受理后不能恢复。</strong>可在原操作中查看清理进度。</p>
      {confirmation && <p className="reference">资料引用 <span>{confirmation.request.parameters.source_ref}</span></p>}
      <div className="action-row"><button className="control" ref={cancel} onClick={() => setConfirmation(null)}>取消</button>
        {confirmation && <button className="control control--danger" disabled={disabled} onClick={() => void submit(confirmation.request)}>确认永久删除</button>}</div>
    </dialog>
  </section>;
}
