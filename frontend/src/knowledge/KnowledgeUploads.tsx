/** 上传活动与按需读取的近期暂存分别呈现，输入表单只由会话侧栏挂载。 */
import { useEffect, useState } from 'react';
import { documentAvailability, useDocumentCatalog } from './useDocumentCatalog';
import { materialViewerHref } from '../materials/viewerRoute';
import { Icon } from '../shared/Icon';
import { BusinessWorkbenchApiError, type UploadPage } from '../api/client';
import { failure, knowledgeSpaceLabel, operationTime, size } from './knowledgeViews';
import { useKnowledgeRequests } from './useKnowledgeRequests';
import { knowledgeObservationDelay } from './useKnowledgeOperations';
import { processingDuration } from './processingDuration';
import type { KnowledgeUploadsModel } from './useKnowledgeUploads';
import { canDismissUpload, uploadActivityView, type UploadActivity, type UploadScope } from './uploadActivity';

type UploadPanelProps = {
  model: KnowledgeUploadsModel; onOpenProcessing: (spaceRef: string, operationRef: string) => void;
};

export function KnowledgeUploads({ model, onOpenProcessing }: UploadPanelProps) {
  const bySpace = new Map<string, UploadActivity[]>();
  for (const activity of model.activities) {
    const items = bySpace.get(activity.spaceRef);
    if (items) items.push(activity);
    else bySpace.set(activity.spaceRef, [activity]);
  }
  return <section className="upload-activities" aria-label="上传活动">
    {[...bySpace].map(([spaceRef, activities]) => <SpaceUploadCards key={spaceRef} spaceRef={spaceRef}
      activities={activities} model={model} onOpenProcessing={onOpenProcessing} />)}
  </section>;
}

function SpaceUploadCards({ spaceRef, activities, model, onOpenProcessing }:
  UploadPanelProps & { spaceRef: string; activities: UploadActivity[] }) {
  const refs = new Set<string>();
  for (const activity of activities) {
    const observed = model.operations.snapshot(activity.attempts.at(-1)!);
    if (activity.savedSourceRef && !activity.denied && !observed.denied && !observed.unavailable) refs.add(activity.savedSourceRef);
  }
  const [refresh, setRefresh] = useState(0);
  const catalog = useDocumentCatalog(model.client, '', spaceRef, model.panelOpen, [...refs].sort(), false, (model.changes[spaceRef] ?? 0) + refresh);
  const rows = activities.map(activity => {
    const source = activity.savedSourceRef, version = activity.savedVersionRef;
    const readiness = !catalog.error && source && version && refs.has(source) ? documentAvailability(
      catalog.snapshot, catalog.summaries[source], source, catalog.loading, true, version) : undefined;
    return { activity, readiness };
  });
  const waiting = rows.some(row => row.readiness?.awaitingActivation);
  useEffect(() => {
    if (!waiting || catalog.loading || catalog.error || !model.panelOpen || document.hidden) return;
    const timer = window.setTimeout(() => setRefresh(value => value + 1), knowledgeObservationDelay(refresh + 1));
    return () => window.clearTimeout(timer);
  }, [waiting, catalog.loading, catalog.error, model.panelOpen, refresh]);
  return <div className="upload-space-files">{rows.map(({ activity, readiness }) =>
    <UploadCard key={activity.operationRef} activity={activity} model={model} onOpenProcessing={onOpenProcessing} readiness={readiness} />)}
    {catalog.error && <div className="notice"><p role="status">{catalog.error}</p>
      <button className="upload-link" onClick={() => setRefresh(value => value + 1)}>重新核对可问状态</button></div>}
  </div>;
}

function UploadCard({ activity, model, onOpenProcessing, readiness }: UploadPanelProps & {
  activity: UploadActivity; readiness?: ReturnType<typeof documentAvailability>;
}) {
  const [confirmOpen, setConfirmOpen] = useState(false);
  const reference = activity.attempts.at(-1)!;
  const observed = model.operations.snapshot(reference), view = uploadActivityView(activity, observed);
  const privateVisible = !activity.denied && !observed.denied && !observed.unavailable;
  const filename = privateVisible ? activity.upload?.filename ?? activity.request?.filename : undefined;
  const bytes = privateVisible ? activity.upload?.size_bytes ?? activity.request?.size_bytes : undefined;
  const lastConfirmed = observed.lastConfirmedAt ?? activity.lastConfirmedAt;
  const previewDuration = privateVisible && activity.previewObservedAt
    ? processingDuration(activity.upload?.created_at, activity.previewObservedAt) : null;
  const run = () => {
    switch (view.action?.kind) {
      case 'check': void model.check(activity.operationRef); break;
      case 'resend': void model.resume(activity.operationRef); break;
      case 'submit': void model.transmit(activity.operationRef); break;
      case 'confirm': setConfirmOpen(true); break;
      case 'retry': void model.retry(activity.operationRef); break;
      case 'replace': void model.resume(activity.operationRef, true); break;
    }
  };
  return <article className={`upload-card upload-card--${view.tone}`} aria-label={filename ? `${filename}上传进度` : '上传记录'}>
    <div className="upload-card-heading"><h3 title={filename}>{filename ?? '上传记录'}</h3>
      <span className="upload-state" role="status">{privateVisible && readiness?.available ? '可问' : view.title}</span></div>
    {view.percent !== undefined && <div className="upload-meter-row">
      <progress aria-label="文件传输进度" max={100} value={view.percent} /><span>{view.percent}%</span>
    </div>}
    {view.detail && <p>{view.detail}</p>}
    {privateVisible && readiness && !readiness.available && <p>{readiness.status}</p>}
    <div className="action-row">
      {view.action && <button className="control control--primary" disabled={model.busy || activity.busy || observed.checking}
          onClick={run}>{view.action.label}</button>}
      {privateVisible && observed.operation?.progress.retry_successor && <button className="control"
        onClick={() => onOpenProcessing(activity.spaceRef, observed.operation!.progress.retry_successor!.operation_ref)}>查看后续重试</button>}
      {privateVisible && activity.savedVersionRef && activity.previewObservedAt && <a className="upload-link"
        href={materialViewerHref({ spaceRef: activity.spaceRef, versionRef: activity.savedVersionRef })}
        onClick={event => { if (event.button === 0 && !event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey) model.closePanel(); }}>查看原文<Icon name="arrow" /></a>}
      {!activity.savedVersionRef && canDismissUpload(activity, observed) && <button className="control control--quiet"
        onClick={() => model.dismissActivity(activity.operationRef)}>关闭提示</button>}
    </div>
    {privateVisible && confirmOpen && activity.reconfirmRevision && <div className="notice"><p>所属空间的访问修订已从 {activity.upload?.expected_access_revision} 更新到 {activity.reconfirmRevision}。
      请核对当前空间后继续，文件和原操作身份保持不变。</p>
      <button className="control" disabled={model.busy} onClick={() => { setConfirmOpen(false); void model.confirm(activity.operationRef); }}>确认当前修订并继续</button></div>}
    {privateVisible && <details className="upload-details">
      <summary className="disclosure-trigger">上传详情</summary>
      <p>{bytes !== undefined && <span>{size(bytes)} · </span>}{activity.scope && knowledgeSpaceLabel(activity.scope)}</p>
      {previewDuration && <p>上传到可预览 · {previewDuration}</p>}
      {activity.error && <p className="error-banner">{activity.error}</p>}
      {observed.error && <p className="error-banner">{observed.error}</p>}
      {lastConfirmed && <p>上次确认：{operationTime(new Date(lastConfirmed).toISOString())}</p>}
      <p>分析尝试：{activity.attempts.length} 次</p>
      <p className="reference">原操作：{activity.operationRef}{activity.uploadRef && ` · 上传：${activity.uploadRef}`}</p>
      {observed.operation && <button className="upload-link"
        onClick={() => onOpenProcessing(activity.spaceRef, reference)}>查看处理记录<Icon name="arrow" /></button>}
    </details>}
  </article>;
}

export function RecentUploads({ model, scope }: { model: KnowledgeUploadsModel; scope: UploadScope }) {
  const [open, setOpen] = useState(false), [page, setPage] = useState<UploadPage | null>(null);
  const [error, setError] = useState(''), [after, setAfter] = useState<string>();
  const requests = useKnowledgeRequests(model.client, `${scope.space_ref}:${open}`);
  const load = async (cursor?: string) => {
    const request = requests.begin('recent'); setError('');
    try {
      const result = await model.client.uploads({ spaceRef: scope.space_ref, afterRef: cursor }, request.signal);
      if (request.current()) { setPage(result); setAfter(cursor); }
    } catch (reason) {
      if (request.current()) {
        if (reason instanceof BusinessWorkbenchApiError && [401, 403, 404].includes(reason.status)) {
          setPage(null); setAfter(undefined);
        }
        setError(failure(reason));
      }
    }
  };
  useEffect(() => { setPage(null); setAfter(undefined); if (open) void load(); }, [requests, open]);
  return <>
    <button className="control upload-recent-trigger" aria-expanded={open}
      onClick={() => setOpen(!open)}>近期上传与恢复</button>
    {open && <section className="upload-recent" aria-label="近期上传与恢复">
      <header><details><summary>暂存说明</summary><p>仅显示当前账户在此空间的上传暂存，保留 24 小时。更早的分析结果可在资料列表和处理记录中查看。</p></details>
        <button className="control" onClick={() => void load(after)}>刷新近期上传</button>
      </header>
      {error ? <p className="error-banner">{error}<button className="control" onClick={() => void load(after)}>重新读取</button></p>
        : !page ? <p role="status">正在读取近期上传…</p> : !page.items.length ? <p>当前空间暂无上传暂存。</p> : null}
      {page?.items.map(item => <div className="upload-row" key={item.upload_ref}><span>{item.filename} · {size(item.size_bytes)}</span>
        <button className="control" onClick={() => void model.restoreRecent(item)}>恢复查看</button></div>)}
      <div className="action-row">{after && <button className="control" onClick={() => void load()}>返回近期首页</button>}
        {page?.next_after_ref && <button className="control" onClick={() => void load(page.next_after_ref ?? undefined)}>下一页上传</button>}</div>
    </section>}
  </>;
}
