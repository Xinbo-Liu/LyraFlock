/** 选择当前账户可用的知识空间；分页读取由调用方提供，选择结果交回所属页面。 */
import { useEffect, useId, useRef, useState } from 'react';
import { HelpPopover } from '../shared/HelpPopover';
import type { CatalogItem, CatalogPage } from '../api/client';
import { Icon } from '../shared/Icon';
import { knowledgeSpaceLabel } from './knowledgeViews';

export function KnowledgeSpaceIdentity({ spaceRef, space, inMenu = false }: {
  spaceRef: string; space?: CatalogItem<'space'>; inMenu?: boolean;
}) {
  const name = <strong>{!spaceRef ? '尚未选择' : space ? knowledgeSpaceLabel(space) : '正在核对空间…'}</strong>;
  return <div className="knowledge-scope-current">
    {(!inMenu || !space) && name}
    {spaceRef && <details className="knowledge-scope-details"><summary>空间详情</summary>
      {inMenu && space && name}
      <small className="reference">空间标识：{spaceRef}</small>
      {space && <small>{space.audience_kind === 'platform_public' ? '面向平台已认证成员'
        : '成员按分享范围可见，管理员按管理范围可见'}</small>}
    </details>}
  </div>;
}

export function KnowledgeSpacePicker({ spaceRef, spaces, after, error, load, onSelect, visible = true, currentLabel,
  actionLabel, disabled = false, loading = false, selectOnlySpace = false }: {
  spaceRef: string; spaces: CatalogPage<'spaces'>; after?: string; error: string;
  load: (after?: string) => Promise<void>; onSelect: (value: string) => void; visible?: boolean; currentLabel?: string;
  actionLabel?: string; disabled?: boolean; loading?: boolean; selectOnlySpace?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const [showIds, setShowIds] = useState(false);
  const dialog = useRef<HTMLDialogElement>(null), trigger = useRef<HTMLButtonElement>(null);
  const titleId = useId();
  useEffect(() => { if (!visible || disabled) setOpen(false); }, [visible, disabled]);
  useEffect(() => {
    if (!open || !visible || disabled || loading || error || !selectOnlySpace || after || spaces.next_after_ref) return;
    if (spaces.items.length === 1 && spaces.items[0].state === 'active') {
      setOpen(false); onSelect(spaces.items[0].space_ref);
    }
  }, [open, visible, disabled, loading, error, selectOnlySpace, after, spaces, onSelect]);
  useEffect(() => {
    if (open && !dialog.current?.open) dialog.current?.showModal();
    if (!open && dialog.current?.open) dialog.current.close();
  }, [open]);
  return <>
    <button className="control" ref={trigger} type="button" disabled={disabled} aria-haspopup="dialog"
      aria-description={currentLabel} aria-label={actionLabel ?? (spaceRef ? '切换知识空间' : '选择知识空间')} onClick={() => { setOpen(true); void load(); }}>
      {actionLabel ?? currentLabel ?? (spaceRef ? '切换知识空间' : '选择知识空间')}<Icon name="expand" /></button>
    <dialog className="knowledge-space-dialog" ref={dialog} aria-labelledby={titleId}
      onClose={() => { setOpen(false); trigger.current?.focus({ preventScroll: true }); }}>
      <div className="dialog-heading"><div className="help-label"><h2 id={titleId}>选择知识空间</h2>
        <HelpPopover label="知识空间说明">知识空间决定资料归属和构建、发布范围。实际可见范围由分享设置与管理权限决定。</HelpPopover>
      </div>
        <button className="control control--quiet control--icon" type="button" aria-label="关闭空间选择" onClick={() => setOpen(false)}><Icon name="close" /></button></div>
      {error && <p className="error-banner" role="alert">{error}</p>}
      <div className="knowledge-space-list">
        {loading ? <p role="status">正在读取空间…</p> : !error && spaces.items.length === 0 && <p>当前页没有可选空间。</p>}
        {spaces.items.map(item => <button className="control" key={item.space_ref} type="button"
          aria-current={item.space_ref === spaceRef ? 'true' : undefined}
          disabled={item.state !== 'active'} onClick={() => { onSelect(item.space_ref); setOpen(false); }}>
          <span className="knowledge-space-content">
            <strong>{knowledgeSpaceLabel(item)}</strong>
            <span className="knowledge-space-description">{item.audience_kind === 'platform_public'
              ? '面向平台已认证成员，由平台管理员发布' : '按分享范围开放，组织和平台管理员可见'}</span>
            <span className="reference" hidden={!showIds}>空间标识：{item.space_ref}</span>
          </span>
          <span className="knowledge-space-selection">{item.state === 'active'
            ? item.space_ref === spaceRef ? '当前选择' : '选择此空间' : '尚不可选择'}</span>
        </button>)}
      </div>
      {spaces.items.length > 0 && <label className="knowledge-space-ids">
        <input type="checkbox" checked={showIds} onChange={event => setShowIds(event.target.checked)} />显示空间标识
      </label>}
      <div className="knowledge-space-paging">
        {after && <button className="control" type="button" onClick={() => void load()}>返回首页</button>}
        {spaces.next_after_ref && <button className="control" type="button" onClick={() => void load(spaces.next_after_ref ?? undefined)}>下一页</button>}
      </div>
    </dialog>
  </>;
}
