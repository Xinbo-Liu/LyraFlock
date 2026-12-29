/** 资料目录负责本页筛选与信息层级，分页、授权和操作仍由工作区协调。 */
import { Fragment, useState, type ReactNode } from 'react';
import type { CatalogItem, CatalogPage } from '../api/client';
import { SourceOwnership, sourceVisibilityLabel } from '../materials/SourceOwnership';
import { Icon } from '../shared/Icon';
import { PageSearch } from '../shared/PageLayout';
import { knowledgeState, size, sourceReadiness, sourceReleaseLabel, sourceVersionNotice, time } from './knowledgeViews';

export type CatalogFilter = { search: string; rights: string };

/** 只收起操作菜单，保留用户主动展开的资料说明。 */
export function LibraryMenu({ children }: { children: ReactNode }) {
  function close(menu: HTMLDetailsElement) {
    menu.open = false;
    menu.querySelector('summary')?.focus({ preventScroll: true });
  }
  return <details className="library-menu" onClick={event => {
    if (event.target instanceof Element && event.target.closest('button')) close(event.currentTarget);
  }} onBlur={event => {
    if (event.relatedTarget instanceof Node && !event.currentTarget.contains(event.relatedTarget)) event.currentTarget.open = false;
  }} onKeyDown={event => {
    if (event.key === 'Escape' && event.currentTarget.open) { event.stopPropagation(); close(event.currentTarget); }
  }}>{children}</details>;
}

export function SourceCatalog({ catalog, space, filter, onFilter, activeSources, activeSourcesError, evaluation, canGovern, canUpdate, disabled,
  onDetails, onEvaluate, onRelease, onUpload, onChoose, onShare, onRecycle, onRefresh, onPage, hasPrevious, recent }: {
  catalog: CatalogPage<'sources'>; space?: CatalogItem<'space'>;
  filter?: CatalogFilter; onFilter: (filter: CatalogFilter) => void;
  activeSources: Parameters<typeof sourceReadiness>[2]; activeSourcesError?: string | null;
  evaluation: boolean; canGovern: boolean;
  canUpdate: (item: CatalogItem<'sources'>) => boolean; disabled: boolean;
  onDetails: (item: CatalogItem<'sources'>) => void; onEvaluate: (item: CatalogItem<'sources'>) => void;
  onRelease: (item: CatalogItem<'sources'>) => void; onUpload: (item: CatalogItem<'sources'>) => void;
  onChoose: (item: CatalogItem<'sources'>) => void; onShare: (item: CatalogItem<'sources'>) => void;
  onRecycle: (item: CatalogItem<'sources'>) => void; onRefresh: () => void;
  onPage: (after?: string) => void; hasPrevious?: boolean; recent?: ReactNode;
}) {
  const [expanded, setExpanded] = useState<string | null>(null);
  const { search = '', rights = '' } = filter ?? {};
  const searchTerm = search.trim().toLocaleLowerCase();
  const items = catalog.items.filter(item => item.source_label.toLocaleLowerCase().includes(searchTerm)
    && (!rights || item.rights_state === rights));
  const withExpiry = !evaluation && items.some(item => item.rights_state === 'confirmed' || item.rights_expires_at);
  const commonAudience = items.length > 1 && items.every(item => item.visibility === 'space_authenticated')
    ? sourceVisibilityLabel(items[0], space?.audience_kind) : null;
  const filtering = Boolean(search || rights);
  const resultCount = filtering ? `本页 ${items.length} / ${catalog.items.length}` : `本页 ${items.length}`;
  return <section className={`source-catalog${evaluation ? ' source-catalog--evaluation' : ''}`} aria-label={evaluation ? '选择评测资料' : '资料列表'}>
    <div className="list-toolbar library-toolbar">
      <PageSearch label="筛选本页资料" value={search} onChange={next => onFilter({ search: next, rights })} />
      <select aria-label="筛选使用条件" value={rights} onChange={event => onFilter({ search, rights: event.target.value })}>
        <option value="">全部使用条件</option><option value="confirmed">已确认</option>
        <option value="expired">已到期</option><option value="pending_confirmation">待确认</option>
      </select>
      {recent}
    </div>
    {items.length > 0 && (filtering || commonAudience) && <div className="library-results">
      {filtering && <span role="status">{resultCount} 份资料</span>}
      {commonAudience && <span>{commonAudience}可见</span>}
    </div>}
    {items.length > 0 && <div className="table-wrap"><table role="table" data-expiry={withExpiry}><thead><tr role="row"><th scope="col">资料名称</th><th scope="col">可用状态</th>
      {withExpiry && <th scope="col">有效期</th>}<th scope="col">操作</th></tr></thead>
      <tbody>{items.map(item => {
        const readiness = sourceReadiness(item, space, activeSources, activeSourcesError);
        const sharedWarning = activeSources === null && item.state === 'readable';
        const expiryLabel = item.rights_state === 'expired' ? `当前版${knowledgeState(item.rights_state)}` : null;
        const release = canGovern ? sourceReleaseLabel(readiness.kind, item.rights_state, item.content_retention_state) : null;
        const extension = /\.([a-z0-9]{1,5})$/i.exec(item.source_label)?.[1].toUpperCase() ?? '文件';
        const open = expanded === item.source_ref;
        return <Fragment key={item.ref}><tr data-source-ref={item.source_ref} role="row">
          <td role="cell" className="library-name" data-label="资料"><div className="library-file"><span className="library-file-type" data-type={extension} aria-hidden="true">{extension}</span>
            <div><button className="library-file-title" onClick={() => onDetails(item)}>{item.source_label}</button>
              {(open || !commonAudience) && <span className="library-file-meta" data-limited={item.visibility !== 'space_authenticated' || undefined}>
                {open ? <SourceOwnership source={item} audience={space?.audience_kind} /> : sourceVisibilityLabel(item, space?.audience_kind)}</span>}</div>
          </div></td>
          <td role="cell" className="library-readiness" data-label="可用状态"><button type="button" className="library-status"
            aria-expanded={open} onClick={() => setExpanded(open ? null : item.source_ref)}>
            {sharedWarning ? <span>待核对</span> :
              <span className={`source-readiness ${readiness.tone}`}>{readiness.label}</span>}
            <Icon name="expand" /></button>
            {expiryLabel && expiryLabel !== readiness.label
              && <span className="library-file-meta">{expiryLabel}</span>}
          </td>
          {withExpiry && <td role="cell" className="library-expiry" data-label="有效期"
            data-empty={(item.rights_state !== 'confirmed' && !item.rights_expires_at) || undefined}>{item.rights_state === 'confirmed' && item.rights_expires_at === null
            ? '长期有效' : time(item.rights_expires_at)}</td>}
          <td role="cell" className="library-operations" data-label="操作"><div className="library-row-actions">{evaluation
            ? <button className="control control--quiet" onClick={() => onEvaluate(item)} aria-description={item.source_label}>进入检查</button>
            : <>
              {readiness.usable && <button className="control control--quiet" onClick={() => onChoose(item)}>
                {readiness.activeVersion === 'current' ? '用于本条对话' : '使用活动旧版'}</button>}
              {release && <button className="control control--quiet source-release-link" disabled={disabled}
                onClick={() => onRelease(item)}>{release}</button>}
              {item.state === 'readable' && item.rights_state === 'expired' && canUpdate(item)
                && <button className="control control--quiet" disabled={disabled} onClick={() => onUpload(item)}>重新导入</button>}
              {!canUpdate(item) ? <button className="control control--quiet" onClick={() => onDetails(item)}>查看详情</button>
                : <LibraryMenu><summary className="control control--quiet" aria-label={`${item.source_label} 的操作`}>更多</summary>
                <div className="library-menu-content">
                  <button className="control" onClick={() => onDetails(item)}>查看详情</button>
                  {item.rights_state !== 'expired' && <button className="control" disabled={disabled} onClick={() => onUpload(item)}>更新版本</button>}
                  {space?.audience_kind === 'organization_private' && <button className="control" disabled={disabled} onClick={() => onShare(item)}>分享范围</button>}
                  <button className="control control--danger" disabled={disabled} onClick={() => onRecycle(item)}>移入回收站</button>
                  {item.rights_state === 'expired' && item.content_retention_state !== 'deleted'
                    && <button className="control" disabled={disabled} onClick={onRefresh}>核对清退状态</button>}
                </div>
                </LibraryMenu>}
            </>}</div></td>
        </tr>
        {open && <tr className="library-detail" role="row" aria-label={`${item.source_label} 的版本详情`}><td role="cell" colSpan={withExpiry ? 4 : 3}>
          <div className="library-status-content">{!sharedWarning && <p>{readiness.detail}</p>}
            <p>共 {item.version_count} 个版本。当前版：{knowledgeState(item.rights_state)} · {sourceVersionNotice(item)}</p>
            <p title="来源当前保留对象的占用；0 B 不表示原文件为空。">现存对象占用：{size(item.size_bytes)}</p>
            {item.rights_state === 'expired' && !canUpdate(item) && <p>请联系{space?.audience_kind === 'platform_public' ? '平台' : '组织'}管理员重新导入并发布。</p>}
          </div>
        </td></tr>}</Fragment>;
      })}</tbody></table></div>}
    {!items.length && <div className="source-catalog-empty">
      <p role="status">{catalog.items.length ? '本页没有匹配的资料。' : '当前页暂无记录。'}</p>
      {filtering && <button className="control" onClick={() => onFilter({ search: '', rights: '' })}>清除筛选</button>}
    </div>}
    <footer className="library-catalog-footer">{!filtering && items.length > 0 && <span>{resultCount} 份资料</span>}
      <div className="action-row">{hasPrevious && <button className="control" onClick={() => onPage()}>首页</button>}
        {catalog.next_after_ref && <button className="control" onClick={() => onPage(catalog.next_after_ref ?? undefined)}>下一页</button>}</div>
    </footer>
  </section>;
}
