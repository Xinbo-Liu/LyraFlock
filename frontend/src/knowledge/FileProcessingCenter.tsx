/** 文件处理中心按地址保存筛选和操作身份，列表与详情共用会话观察器。 */
import type { KnowledgeClient } from '../api/knowledgeClient';
import { useEffect, useRef, useState } from 'react';
import type { ProcessingPage } from '../api/client';
import {
  commandName, importResourceWait, importRetryNotice, knowledgeState, operationTime as time,
  processingCommandOptions, publicationNeedsRefresh, registeredLabel, type KnowledgeRoute, type ProcessingFilter,
} from './knowledgeViews';
import { commonProjectDay, formatProjectClock } from '../shared/projectTime';
import { useKnowledgeResource } from './knowledgeResources';
import { useOperationObservation, type KnowledgeOperations } from './useKnowledgeOperations';
import { OperationProgressDetails, type ImportRetryAction } from './OperationProgressDetails';
import { PublicationProgress } from '../admin/PublicationProgress';
import './FileProcessingCenter.css';

const phaseNames: Record<string, string> = { queued: '排队中', running: '正在处理', finalizing: '正在核验结果',
  cleaning: '正在清理', blocked: '需要处理', waiting_receipt: '等待执行回执', waiting_review: '等待确认', result_unknown: '正在核对结果',
  waiting_adoption: '等待采用结果', waiting_maintenance: '等待后台接续', completed: '已结束' };

function SourceFilter({ client, observer, spaceRef, onSelect }: {
  client: KnowledgeClient; observer: KnowledgeOperations; spaceRef: string;
  onSelect: (reference: string) => void;
}) {
  const [after, setAfter] = useState<string>();
  const page = useKnowledgeResource(observer, `${spaceRef}:processing-sources:${after ?? ''}`,
    signal => client.catalog('sources', { space_ref: spaceRef, after_ref: after }, signal), () => false);
  return <section className="processing-source-list" aria-label="筛选资料">{page.error && <p role="alert">{page.error}</p>}
    {!page.data && !page.error && <p role="status">正在读取资料…</p>}
    {page.data?.items.length === 0 && <p>当前页没有可筛选的资料。</p>}
    {page.data?.items.map(item => <button className="control" key={item.source_ref}
      onClick={() => onSelect(item.source_ref)}>{item.source_label}</button>)}
    {after && <button className="control" onClick={() => setAfter(undefined)}>资料首页</button>}
    {page.data?.next_after_ref && <button className="control" onClick={() => setAfter(page.data!.next_after_ref!)}>下一页资料</button>}
  </section>;
}

function PublicationDetails({ client, observer, spaceRef, reference, onOpen }: {
  client: KnowledgeClient; observer: KnowledgeOperations; spaceRef: string; reference: string; onOpen?: () => void;
}) {
  const run = useKnowledgeResource(observer, `${spaceRef}:publication:${reference}`,
    signal => client.publication(spaceRef, reference, signal), publicationNeedsRefresh);
  const revision = run.data?.revision;
  useEffect(() => {
    if (revision !== undefined) observer.resources.invalidate(`${spaceRef}:processing:`);
  }, [observer, spaceRef, revision]);
  return <>{run.error && <p role="alert">{run.error}</p>}{run.data && <PublicationProgress value={run.data} client={client} observer={observer} />}
    {onOpen && <button className="control control--primary" onClick={onOpen}>打开发布工作区</button>}</>;
}
export function FileProcessingCenter({ client, observer, spaceRef, canGovern, hasActivity, route, visible, onNavigate,
  onPublication, onOpenLogs, retry, disabled = false }: {
  client: KnowledgeClient; observer: KnowledgeOperations; spaceRef: string; canGovern: boolean;
  hasActivity: boolean;
  route: Extract<KnowledgeRoute, { page: 'operations' | 'operation' }>; visible: boolean;
  onNavigate: (route: KnowledgeRoute) => void; onPublication?: (reference: string) => void;
  onOpenLogs?: (reference: string) => void; retry?: ImportRetryAction; disabled?: boolean;
}) {
  const bucket = route.bucket ?? 'active', kind = route.commandType ?? '', source = route.sourceRef;
  const after = route.afterRef, selected = route.page === 'operation' ? route.operationRef : '';
  const filters: ProcessingFilter = { bucket: route.bucket, commandType: route.commandType, sourceRef: source, afterRef: after };
  const [choosingSource, setChoosingSource] = useState(false);
  const detailHeading = useRef<HTMLHeadingElement>(null);
  const list = useRef<HTMLElement>(null), previousSelection = useRef('');
  const page = useKnowledgeResource(observer, `${spaceRef}:processing:${bucket}:${kind}:${after ?? ''}:${source ?? ''}`,
    signal => client.processing(spaceRef, bucket, { after_ref: after, command_type: kind || undefined, source_ref: source }, signal),
    data => bucket !== 'history' && (hasActivity || Boolean(data?.items.some(item => item.progress.needs_refresh || item.state === 'result_unknown'))),
    visible && Boolean(spaceRef));
  useEffect(() => visible && selected ? observer.retain(selected, spaceRef) : undefined, [observer, visible, selected, spaceRef]);
  const detail = useOperationObservation(observer, selected);
  const wrongSpace = Boolean(detail.operation && detail.operation.space_ref !== spaceRef);
  const operation = wrongSpace ? null : detail.operation;
  useEffect(() => {
    if (selected) {
      detailHeading.current?.focus({ preventScroll: true });
      detailHeading.current?.closest('section')?.scrollIntoView?.({ block: 'start' });
    }
    else if (previousSelection.current) {
      const button = [...(list.current?.querySelectorAll<HTMLButtonElement>('[data-operation-ref]') ?? [])]
        .find(item => item.dataset.operationRef === previousSelection.current);
      (button ?? list.current)?.focus();
    }
    previousSelection.current = selected;
  }, [selected]);
  const items = page.data?.items ?? [];
  const selectedIndex = items.findIndex(item => item.operation_ref === selected);
  const selectedItem = items[selectedIndex];
  const labelCounts = new Map<string, number>();
  const labelKey = (item: ProcessingPage['items'][number]) =>
    item.command_type + ':' + time(item.accepted_at) + ':' + item.label;
  for (const item of items) labelCounts.set(labelKey(item), (labelCounts.get(labelKey(item)) ?? 0) + 1);
  const sharedDay = commonProjectDay(items.map(item => item.accepted_at));
  function filter(next: ProcessingFilter) { onNavigate({ page: 'operations', ...filters, afterRef: undefined, ...next }); }
  function itemTitle(item: ProcessingPage['items'][number], index: number) {
    const title = item.label === item.command_type ? commandName(item.command_type) : item.label;
    // 仅在同一显示时刻、文件和动作无法区分时补充位置，路由始终使用完整引用。
    if (labelCounts.get(labelKey(item)) === 1) return title;
    return <>{title}<span className="processing-position">本页第 {index + 1} 条</span></>;
  }
  const emptyGroup = page.data?.items.length === 0 && !after && !source && !kind && !choosingSource;
  return <section className="file-processing-center" aria-label="文件处理中心">
    <nav className="processing-tabs" aria-label="处理分组">
      {([['active', '进行中'], ['attention', '需要处理'], ['history', '历史记录']] as const).map(([value, label]) =>
        <button key={value} className="control" aria-pressed={bucket === value} onClick={() => filter({ bucket: value })}>{label}</button>)}
    </nav>
    <details className="processing-tools" open={!emptyGroup}>
      <summary hidden={!emptyGroup} className="disclosure-trigger">筛选处理记录</summary>
      <div className="processing-filter"><label><span className="visually-hidden">业务动作</span><select value={kind} onChange={event => filter({ commandType: event.target.value || undefined })}>
      <option value="">全部动作</option>{processingCommandOptions.map(([value, label]) =>
        <option key={value} value={value}>{label}</option>)}
    </select></label><button className="control" aria-expanded={choosingSource}
      onClick={() => setChoosingSource(value => !value)}>{source ? '更换资料' : '筛选资料'}</button>
      {source && <button className="control control--quiet" onClick={() => filter({ sourceRef: undefined })}>清除资料筛选</button>}</div>
    </details>
    {choosingSource && <SourceFilter client={client} observer={observer} spaceRef={spaceRef}
      onSelect={sourceRef => { filter({ sourceRef }); setChoosingSource(false); }} />}
    <div className={selected ? 'processing-layout processing-layout--detail' : 'processing-layout'}>
      <section ref={list} tabIndex={-1} aria-label="处理记录列表">
        {page.error && <p className="error-banner" role="alert">{page.error}{page.confirmedAt && ` · 上次确认：${time(new Date(page.confirmedAt).toISOString())}`}</p>}
        {!page.data && !page.error && <p role="status">正在读取处理记录…</p>}
        {page.data?.items.length === 0 && <p className="processing-empty" role="status">{source || kind ? '没有符合筛选条件的处理记录。' : bucket === 'active' ? '当前没有进行中的处理。'
          : bucket === 'attention' ? '当前没有需要处理的事项。' : '暂无处理历史。'}</p>}
        {sharedDay && <p className="processing-day">{sharedDay} · 上海时间</p>}
        <div className="processing-items">{items.map((item, index) => <article key={item.operation_ref} className="processing-item">
          <button className="processing-item-main" aria-expanded={selected === item.operation_ref}
            data-operation-ref={item.operation_ref}
            aria-controls={selected === item.operation_ref ? 'processing-selected-details' : undefined}
            onClick={() => onNavigate(selected === item.operation_ref ? { page: 'operations', ...filters }
              : { page: 'operation', operationRef: item.operation_ref, ...filters })}>
            <strong>{itemTitle(item, index)}</strong>
            <span className="processing-kind">
              {item.label !== item.command_type && commandName(item.command_type)}
            </span>
            <time dateTime={item.accepted_at} title={time(item.accepted_at)}>
              {sharedDay ? formatProjectClock(item.accepted_at) : time(item.accepted_at)}
            </time>
            <span className="processing-state">{item.progress.retry_successor && item.progress.phase === 'completed' ? importRetryNotice(item.progress)
              : item.command_type === 'space.publication.v1' && item.progress.phase === 'completed'
              ? item.progress.reason_code === 'publication_stopped' ? '已停止' : '已发布'
              : item.progress.phase === 'completed' ? knowledgeState(item.state)
              : importResourceWait(item.progress)?.title ?? registeredLabel(phaseNames, item.progress.phase) ?? '状态待核对'}</span>
          </button>
        </article>)}</div>
        <footer className="action-row">{after && <button className="control" onClick={() => filter({ afterRef: undefined })}>回到最新记录</button>}
          {page.data?.next_after_ref && <button className="control" onClick={() => filter({ afterRef: page.data!.next_after_ref! })}>下一页</button>}</footer>
      </section>
      {selected && <section key={selected} id="processing-selected-details" className="processing-detail" aria-label="所选处理详情">
        <header className="processing-heading"><h2 ref={detailHeading} tabIndex={-1}>{selectedItem ? itemTitle(selectedItem, selectedIndex)
          : operation ? commandName(operation.command_type) : '所选处理记录'}</h2>
          <button className="control" onClick={() => onNavigate({ page: 'operations', ...filters })}>收起详情</button></header>
        {operation && <p className="processing-summary">
          {selectedItem && selectedItem.label !== operation.command_type && <strong>{commandName(operation.command_type)}</strong>}
          <span>{operation.progress.phase === 'completed' ? knowledgeState(operation.state) : registeredLabel(phaseNames, operation.progress.phase) ?? knowledgeState(operation.state)}</span>
          <span title={selected}>操作 {selected.slice(-8)}</span>
        </p>}
        {operation && (operation.command_type === 'space.publication.v1'
          ? <PublicationDetails client={client} observer={observer} spaceRef={spaceRef} reference={selected}
            onOpen={onPublication ? () => onPublication(selected) : undefined} />
          : <OperationProgressDetails client={client} observer={observer} operation={operation} spaceRef={spaceRef}
            canGovern={canGovern} disabled={disabled} retry={retry} onOpenLogs={onOpenLogs}
            onOpenOperation={operationRef => onNavigate({ page: 'operation', operationRef, ...filters })} />)}
        {wrongSpace && <p role="alert">这条处理记录不属于当前知识空间，请重新选择。</p>}
        {!wrongSpace && detail.denied && <p role="alert">登录状态或查看权限已变化，请重新核对。</p>}
        {detail.unavailable && <p role="alert">该处理记录不存在或当前不可查看。</p>}
        {detail.checking && !detail.operation && <p role="status">正在读取处理详情…</p>}
        {detail.error && !wrongSpace && !detail.denied && !detail.unavailable && <p role="alert">{detail.error}</p>}
        {detail.error && !wrongSpace && <button className="control" disabled={detail.checking}
          onClick={() => void observer.read(selected, spaceRef).catch(() => {})}>重新读取详情</button>}
      </section>}
    </div>
  </section>;
}
