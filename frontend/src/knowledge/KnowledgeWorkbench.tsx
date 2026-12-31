/** 资料工作台组合目录、管理回执和资料操作；路由与空间由外层导航提供。 */
import type { KnowledgeClient } from '../api/knowledgeClient';
import { useEffect, useRef, useState } from 'react';
import { newOperationRef, type CatalogItem, type KnowledgeMutation } from '../api/client';
import { AnalysisResult } from '../materials/AnalysisResult';
import { SourceVersions } from './SourceVersions';
import { KnowledgeDefinitions } from './KnowledgeDefinitions';
import { UseConditions } from '../admin/UseConditions';
import { UsageBuildPreparation } from '../admin/UsageBuildPreparation';
import { SpaceRelease } from '../admin/SpaceRelease';
import { EvaluationDefinitions } from '../evaluation/EvaluationDefinitions';
import { FileProcessingCenter } from './FileProcessingCenter';
import type { NavigationGuard } from '../shared/workspaces';
import { Icon } from '../shared/Icon';
import { LibraryMenu, SourceCatalog, type CatalogFilter } from './SourceCatalog';
import './FileLibrary.css';
import { PageHeading } from '../shared/PageLayout';
import { SourceGuidance, SourceTrace } from '../materials/SourceGuidance';
import { SourceOwnership } from '../materials/SourceOwnership';
import { SourceSharing } from '../materials/SourceSharing';
import { canUploadToSpace, documentBuildState, failure, knowledgePageTitles, knowledgeRouteForSpaceChange, knowledgeSpaceLabel, knowledgeState,
  sourceReadiness, sourceVersionNotice, evaluationBuildReason, evaluationRunLabel, time, type DetailCatalogView,
  type KnowledgeDocument, type KnowledgeRoute, type KnowledgeWorkspaceKind } from './knowledgeViews';
import { useKnowledgeCatalog, type KnowledgeCatalogQuery } from './useKnowledgeCatalog';
import { KnowledgeSpaceIdentity, KnowledgeSpacePicker } from './KnowledgeSpacePicker';
import { useKnowledgeMutation } from './useKnowledgeMutation';
import { useKnowledgeRequests } from './useKnowledgeRequests';
import { RecentUploadActivity, useUploadChanges, useUploadCommands } from './KnowledgeActivity';
import { useOperationObservation, type KnowledgeOperations } from './useKnowledgeOperations';

type Props = {
  client: KnowledgeClient; route: KnowledgeRoute; visible: boolean;
  operationObserver: KnowledgeOperations;
  selectedSpace: string; onSpaceChange: (value: string) => void;
  onChooseFile: (spaceRef: string, sourceRef: string) => void;
  onRouteChange: (route: KnowledgeRoute, replace?: boolean) => void;
  onOpenLogs?: (operationRef?: string) => void; requestedOperation?: string; onOperationOpened?: () => void;
  workspace?: KnowledgeWorkspaceKind;
  registerNavigationGuard?: (guard: NavigationGuard | null) => void;
};
export function KnowledgeWorkbench({ client, route, visible, operationObserver, selectedSpace: spaceRef, onSpaceChange: setSpaceRef,
  onChooseFile, onRouteChange, onOpenLogs, requestedOperation, onOperationOpened, workspace = 'materials', registerNavigationGuard }: Props) {
  const page = route.page;
  const uploads = useUploadCommands();
  const routeKey = JSON.stringify(route);
  const requests = useKnowledgeRequests(client, spaceRef + ':' + routeKey + ':' + visible);
  const [errorState, setErrorState] = useState<{ owner: symbol; message: string } | null>(null);
  const error = errorState?.owner === requests.key ? errorState.message : '';
  function setError(message: string) { setErrorState({ owner: requests.key, message }); }
  const [noticeState, setNoticeState] = useState({ spaceRef: '', message: '' });
  const notice = noticeState.spaceRef === spaceRef ? noticeState.message : '';
  function setNotice(message: string, owner = spaceRef) { setNoticeState({ spaceRef: owner, message }); }
  const [manualRefreshRevision, setManualRefreshRevision] = useState(0);
  const selectedDocument = route.page === 'document' && route.document.spaceRef === spaceRef ? route.document : null;
  const versionPage = route.page === 'document' && (route.section === 'build' || route.section === 'evaluation');
  const query: KnowledgeCatalogQuery = {
    view: versionPage ? 'versions' : page === 'sources' || page === 'evaluation' ? 'sources' : undefined,
    subjectRef: versionPage ? selectedDocument?.sourceRef : undefined, sourceRef: selectedDocument?.sourceRef,
    afterRef: versionPage ? route.afterRef : undefined,
    inspectActive: page === 'sources' || page === 'evaluation' || selectedDocument !== null,
    trackOperations: route.page === 'document' && route.section === 'evaluation', rememberPage: page === 'sources',
    detail: route.page === 'document' && selectedDocument ? route.section === 'versions'
      ? { title: '版本与分析', view: 'source_versions', subject: selectedDocument.sourceRef }
      : route.section === 'analysis' && route.subjectRef ? { title: '解析结果', view: 'analysis', subject: route.subjectRef } : undefined : undefined,
    requestedOperation: page === 'operations' ? requestedOperation : undefined,
  };
  const directory = useKnowledgeCatalog({ client, spaceRef, query, operationObserver,
    visible: visible && (page !== 'document' || selectedDocument !== null), revision: manualRefreshRevision,
    onError: setError, onSpaceChange: setSpaceRef, onOperationSelected: operation => {
      linkedProcessing.current = { spaceRef: operation.space_ref ?? '', operationRef: operation.operation_ref };
      if (operation.space_ref === spaceRef) {
        onRouteChange({ page: 'operation', operationRef: operation.operation_ref }); linkedProcessing.current = null;
      }
    } });
  const { space, scopeSnapshot, source: sourceItem, activeSources, activeSourcesError, catalog, operations, spaces, spacesAfter, configured,
    spacePickerError, catalogError, loadSpaces, refresh, refreshAfterChange, catalogCursor, detail, detailError, readDetail } = directory;
  const focusedUseSource = route.page === 'use-conditions' && route.source?.spaceRef === spaceRef ? route.source : null;
  const evaluationVersion = route.page === 'document' && route.section === 'evaluation' && catalog?.view === 'versions'
    ? catalog.items.find(item => item.knowledge_version_ref === route.subjectRef) ?? null : null;
  const linkedProcessing = useRef<{ spaceRef: string; operationRef: string } | null>(null);
  const [sharingSource, setSharingSource] = useState<CatalogItem<'source'> | null>(null);
  const releaseReturnRoute = useRef<KnowledgeRoute>({ page: 'sources' });
  const releaseReturnFocus = useRef<HTMLElement | null>(null);
  const releaseFocusTarget = useRef<{ sourceRef?: string; label?: string }>({});
  const restoreReleaseFocus = useRef(false);
  const headingRef = useRef<HTMLHeadingElement>(null);
  const mainRef = useRef<HTMLElement>(null);
  // 详情页卸载目录后只保留本页筛选条件。返回时仍使用重新核权后获取的资料。
  const [catalogFilter, setCatalogFilter] = useState<{ spaceRef: string; page: string; value: CatalogFilter }>();
  const sourcesScrollTop = useRef(0);
  const restoreSourcesScroll = useRef(false);
  const priorPage = useRef(page);
  const lastVisiblePosition = useRef<{ key: string; top: number } | null>(null);
  const restoreVisiblePosition = useRef(false);
  const wasVisible = useRef(visible);
  const mutations = useKnowledgeMutation(client, spaceRef + ':' + routeKey + ':' + visible, {
    operationObserver,
    onError: setError,
    onStorageFailure: reference => setNotice('浏览器暂存不可用，请保留原操作引用：' + reference + '。本页仍可查询和核对。'),
    onRejected: () => refresh(),
    onAccepted: async result => {
      const owner = result.space_ref ?? '';
      setNotice('已受理。', owner);
      const request = requests.begin('accepted-refresh');
      const refreshed = refreshAfterChange(catalogCursor.current, '操作已经受理，列表暂未刷新：');
      try { await loadSpaces(undefined, true); }
      catch (reason) { if (request.current()) setError('操作已经受理，列表暂未刷新：' + failure(reason)); }
      await refreshed;
    },
  });
  const { busy, pending, canResend, reconcile, mutate } = mutations;
  const submitAccepted = async (command: KnowledgeMutation) => (await mutate(command)).status === 'accepted';
  const acceptedOperation = mutations.receipt?.spaceRef === spaceRef ? mutations.receipt.operationRef : '';
  const acceptedView = useOperationObservation(operationObserver, acceptedOperation || undefined);
  useEffect(() => visible && acceptedOperation ? operationObserver.retain(acceptedOperation, spaceRef) : undefined,
    [operationObserver, acceptedOperation, spaceRef, visible]);
  const settledReceipt = useRef('');
  useEffect(() => {
    const operation = acceptedView.operation;
    if (!visible || !operation || operation.space_ref !== spaceRef || operation.progress.needs_refresh
        || !['succeeded', 'failed_retryable', 'failed_terminal'].includes(operation.state)) return;
    const identity = `${operation.operation_ref}:${operation.state}`;
    if (settledReceipt.current === identity) return;
    settledReceipt.current = identity; void refresh(catalogCursor.current);
  }, [acceptedView.operation, visible, spaceRef]);
  const disabled = busy || pending !== null || !space || Boolean(space.pending_access_revision) || configured !== true;
  const pendingRetry = route.page === 'operation' && pending?.name === 'businessWorkbenchKnowledgeRetryImport'
    && pending.parameters.operation_ref === route.operationRef ? pending : null;
  const isPlatformAdmin = client.sessionIdentity?.role === 'platform_admin';
  const canReadEvaluation = client.sessionIdentity?.capabilities.includes('view') ?? false;
  const canGovern = isPlatformAdmin || (client.sessionIdentity?.role === 'organization_admin'
    && space?.audience_kind === 'organization_private');
  const canUpload = canUploadToSpace(space, isPlatformAdmin);
  function canUpdate(item: CatalogItem<'source'>) {
    return canGovern || Boolean(canUpload && item.owned);
  }
  const documentReadiness = selectedDocument && sourceItem
    ? sourceReadiness(sourceItem, space, activeSources, activeSourcesError?.message) : null;
  const uploadChange = useUploadChanges(spaceRef);
  useEffect(() => {
    if (!notice) return;
    const timeout = window.setTimeout(() => setNoticeState(value => value === noticeState ? { spaceRef: '', message: '' } : value), 5000);
    return () => window.clearTimeout(timeout);
  }, [noticeState]);
  useEffect(() => { if (uploadChange && visible) void refresh(catalogCursor.current); }, [uploadChange, visible, spaceRef]);
  function startUpload(item: CatalogItem<'source'> | null = null) {
    if (space) uploads.start(space, item);
  }
  useEffect(() => {
    setSharingSource(null);
    if (linkedProcessing.current?.spaceRef === spaceRef) {
      onRouteChange({ page: 'operation', operationRef: linkedProcessing.current.operationRef }); linkedProcessing.current = null;
    }
  }, [spaceRef, routeKey]);
  useEffect(() => {
    if (!visible) setSharingSource(null);
  }, [visible]);
  useEffect(() => {
    if (route.page === 'operation' && route.operationRef === requestedOperation) onOperationOpened?.();
  }, [route, requestedOperation, onOperationOpened]);
  useEffect(() => {
    if (!visible) { wasVisible.current = false; return; }
    const panel = mainRef.current?.parentElement, key = spaceRef + ':' + routeKey;
    restoreVisiblePosition.current = !wasVisible.current && lastVisiblePosition.current?.key === key;
    wasVisible.current = true;
    const processingSelection = page === 'operation' || page === 'operations' && priorPage.current === 'operation';
    if (!restoreVisiblePosition.current && !processingSelection) panel?.scrollTo?.(0, 0);
    if (!processingSelection) headingRef.current?.focus({ preventScroll: true });
    const remember = () => {
      if (!restoreVisiblePosition.current && panel) lastVisiblePosition.current = { key, top: panel.scrollTop };
    };
    if (!restoreVisiblePosition.current) remember();
    panel?.addEventListener('scroll', remember, { passive: true });
    return () => panel?.removeEventListener('scroll', remember);
  }, [spaceRef, routeKey, visible]);
  useEffect(() => {
    // 离开查看原文时目录会清空并重新核权，等当前内容返回后再恢复原列表或详情位置。
    if (!visible || !space || !restoreVisiblePosition.current) return;
    const frame = window.requestAnimationFrame(() => {
      const panel = mainRef.current?.parentElement;
      if (panel) panel.scrollTop = lastVisiblePosition.current?.top ?? 0;
      restoreVisiblePosition.current = false;
    });
    return () => window.cancelAnimationFrame(frame);
  }, [space, catalog, page, visible]);
  useEffect(() => { sourcesScrollTop.current = 0; setCatalogFilter(undefined); }, [spaceRef]);
  useEffect(() => {
    if (page === 'sources' && priorPage.current !== 'sources') restoreSourcesScroll.current = true;
    if (priorPage.current === 'release' && page !== 'release') restoreReleaseFocus.current = true;
    priorPage.current = page;
  }, [page]);
  useEffect(() => {
    if (!restoreReleaseFocus.current || !visible || page === 'release'
      || page === 'sources' && !catalog || page === 'document' && !sourceItem) return;
    const frame = requestAnimationFrame(() => {
      const target = releaseFocusTarget.current;
      const row = [...(mainRef.current?.querySelectorAll<HTMLElement>('[data-source-ref]') ?? [])]
        .find(value => value.dataset.sourceRef === target.sourceRef);
      const button = [...(mainRef.current?.querySelectorAll<HTMLButtonElement>('button') ?? [])]
        .find(value => value.textContent === target.label);
      const focus = releaseReturnFocus.current?.isConnected ? releaseReturnFocus.current
        : row?.querySelector<HTMLElement>('.source-release-link') ?? button ?? headingRef.current;
      focus?.focus({ preventScroll: true }); restoreReleaseFocus.current = false;
    });
    return () => cancelAnimationFrame(frame);
  }, [page, visible, catalog, sourceItem]);
  useEffect(() => {
    if (page !== 'sources' || !catalog?.items.length || !visible || !restoreSourcesScroll.current) return;
    const frame = window.requestAnimationFrame(() => {
      const panel = mainRef.current?.parentElement;
      if (panel) panel.scrollTop = sourcesScrollTop.current;
      restoreSourcesScroll.current = false;
    });
    return () => window.cancelAnimationFrame(frame);
  }, [catalog, page, visible]);
  useEffect(() => {
    const source = route.page === 'document' ? route.document : route.page === 'use-conditions' ? route.source : undefined;
    if (source && source.spaceRef !== spaceRef) onRouteChange(knowledgeRouteForSpaceChange(route));
  }, [route, spaceRef, onRouteChange]);
  function openSpaceRelease(source: KnowledgeDocument | null = null, publicationRef?: string) {
    if (page === 'sources') sourcesScrollTop.current = mainRef.current?.parentElement?.scrollTop ?? 0;
    releaseReturnFocus.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    releaseFocusTarget.current = { sourceRef: source?.sourceRef, label: releaseReturnFocus.current?.textContent ?? undefined };
    releaseReturnRoute.current = route;
    onRouteChange({ page: 'release', source: source ?? undefined, publicationRef });
  }
  function closeSpaceRelease() {
    onRouteChange(releaseReturnRoute.current);
  }
  function refreshCurrentPage() {
    operationObserver.resources.refresh(spaceRef + ':');
    if (route.page === 'operation') void operationObserver.read(route.operationRef, spaceRef).catch(() => {});
    setError(''); setManualRefreshRevision(value => value + 1); void refresh(catalogCursor.current);
  }
  async function showDetails(title: string, view: DetailCatalogView, subject: string, after?: string) {
    if (!after && view === 'source_versions'
        && !(route.page === 'document' && route.section === 'versions' && selectedDocument?.sourceRef === subject)) {
      if (page === 'sources') sourcesScrollTop.current = mainRef.current?.parentElement?.scrollTop ?? 0;
      const document = selectedDocument?.sourceRef === subject ? selectedDocument : { spaceRef, sourceRef: subject, label: title };
      onRouteChange({ page: 'document', document, section: 'versions' }); return;
    }
    if (!after && view === 'analysis' && selectedDocument
        && !(route.page === 'document' && route.section === 'analysis' && route.subjectRef === subject)) {
      onRouteChange({ page: 'document', document: selectedDocument, section: 'analysis', subjectRef: subject }); return;
    }
    setError(''); await readDetail(title, view, subject, after);
  }
  function showOperation(operationRef: string) { onRouteChange({ page: 'operation', operationRef }); }
  function sourceAction(item: CatalogItem<'sources'>, action: 'recycle') {
    if (!space || disabled) return;
    const mutation: KnowledgeMutation = { name: 'businessWorkbenchKnowledgeSourceAction',
      parameters: { space_ref: spaceRef, source_ref: item.source_ref, action },
      body: { operation_ref: newOperationRef(), expected_access_revision: space.access_revision } };
    void mutate(mutation);
  }
  const sectionTitle = route.page === 'document' ? ({ versions: '资料详情', analysis: '解析结果',
    build: '诊断构建', evaluation: '问答质量检查' })[route.section] : null;
  const documentLabel = selectedDocument ? sourceItem?.source_label || selectedDocument.label : '';
  const pageTitle = sectionTitle ?? knowledgePageTitles[page];

  function renderVersionRow(item: CatalogItem<'versions'>) {
    return <tr key={item.ref}><><td data-label="本文件的构建" className="reference">{item.knowledge_version_ref}</td>
          <td data-label="状态">{documentBuildState(item.state)}</td>
          <td data-label="问答质量检查">{evaluationRunLabel(item.latest_evaluation)}
            {item.development_evaluation_count > 0 && ` · 已判定 ${item.development_evaluation_count} 次`}</td>
          <td data-label="创建时间">{time(item.created_at)}</td><td data-label="操作">
          {route.page === 'document' && route.section === 'build' ? <button className="control" onClick={() => void showOperation(item.operation_ref)}>查看构建状态</button>
            : <button className="control" disabled={disabled || Boolean(evaluationBuildReason(item))}
              onClick={() => route.page === 'document' && onRouteChange({ ...route,
                subjectRef: item.knowledge_version_ref, afterRef: catalogCursor.current })}>检查此构建</button>}</td></></tr>;
  }
  if (configured === false) return <main className="panel management-shell workspace-page file-library" ref={mainRef}>
    <PageHeading title={pageTitle} headingRef={headingRef} />
    <p className="notice" role="status">本实例未启用知识库。{isPlatformAdmin
      ? <>此功能需要受管工作台。请按安装说明《知识服务配置》准备 <code>knowledge.json</code>，启用后重新检查。</>
      : '可在聊天中直接输入文字。如需使用文件库，请联系平台管理员。'}</p>
    <button className="control" onClick={refreshCurrentPage}>重新检查</button>
  </main>;
  const unreadable = catalog?.view === 'sources' && (page === 'sources' || page === 'evaluation') && activeSources === null;
  const choosingSpace = !spaceRef && (page === 'sources' || page === 'evaluation');
  const spacePicker = <KnowledgeSpacePicker spaceRef={spaceRef} spaces={spaces} after={spacesAfter} error={spacePickerError}
    load={loadSpaces} onSelect={setSpaceRef} visible={visible} currentLabel={space ? knowledgeSpaceLabel(space) : undefined} />;
  return <main className={`panel management-shell workspace-page file-library file-library--${page}`} ref={mainRef}>
    {page !== 'release' && <PageHeading title={pageTitle} headingRef={headingRef}
      back={selectedDocument ? { label: '资料列表', onClick: () => onRouteChange({ page: 'sources' }) } : undefined}
      actions={<div className="library-page-tools">
        {!choosingSpace && spacePicker}
        {page === 'sources' && canUpload && <button className={sharingSource ? 'control' : 'control control--primary'} disabled={disabled} onClick={() => startUpload()}><Icon name="upload" />上传资料</button>}
        <LibraryMenu><summary className="control control--quiet control--icon" aria-label="空间管理" title="空间管理"><Icon name="dots" /></summary><div className="library-menu-content">
        <KnowledgeSpaceIdentity inMenu spaceRef={spaceRef} space={space} />
        {workspace === 'admin' && <button className="control" disabled={busy || pending !== null || configured !== true} onClick={() => void mutate({ name: 'businessWorkbenchKnowledgeCreateSpace', parameters: {}, body: { operation_ref: newOperationRef() } })}>创建组织空间</button>}
        {workspace === 'admin' && isPlatformAdmin && <button className="control"
          disabled={busy || pending !== null || configured !== true} onClick={() => void mutate({
            name: 'businessWorkbenchKnowledgeCreateSpace', parameters: {},
            body: { operation_ref: newOperationRef(), audience_kind: 'platform_public' }
          })}>创建公共空间</button>}
        {space?.audience_kind === 'organization_private' && workspace === 'admin' && page !== 'use-conditions' && <button className="control"
          onClick={() => onRouteChange({ page: 'use-conditions' })}>使用条件</button>}
        {spaceRef && canGovern && <button className="control" disabled={!space || configured !== true} onClick={() => openSpaceRelease()}>发布空间版本</button>}
        {spaceRef && page !== 'operations' && page !== 'operation' && <button className="control" onClick={() => onRouteChange({ page: 'operations' })}>处理记录</button>}
        {page === 'use-conditions' && <button className="control" onClick={() => onRouteChange({ page: 'sources' })}>返回资料列表</button>}
        </div></LibraryMenu>
        {!unreadable && <button className="control control--quiet control--icon" aria-label="刷新当前页" title="刷新当前页" disabled={busy} onClick={refreshCurrentPage}><Icon name="refresh" /></button>}
      </div>} />}
    {sharingSource && scopeSnapshot && visible && <SourceSharing client={client} space={scopeSnapshot}
      source={sharingSource} disabled={disabled} available={Boolean(space)}
      onSubmit={submitAccepted} onClose={() => setSharingSource(null)} />}
    {scopeSnapshot && route.page === 'release' && visible && <SpaceRelease key={`${client.sessionGeneration}:${spaceRef}`} client={client}
      observer={operationObserver} spaceRef={spaceRef} space={scopeSnapshot} available={Boolean(space)}
      disabled={busy || pending !== null || configured !== true || !canGovern}
      publicationRef={route.publicationRef} sourceContext={route.source?.spaceRef === spaceRef ? route.source : null}
      onPublicationChange={publicationRef => onRouteChange({ ...route, publicationRef }, true)}
      registerNavigationGuard={registerNavigationGuard} onClose={closeSpaceRelease} onSubmit={mutate}
      onChanged={() => void refresh(catalogCursor.current)} />}
    {route.page === 'operation' && route.evaluationReturn?.document.spaceRef === spaceRef
      && <button className="control" onClick={() => {
        const target = route.evaluationReturn!;
        onRouteChange({ page: 'document', document: target.document, section: 'evaluation',
          subjectRef: target.versionRef, afterRef: target.afterRef });
      }}>返回该文件的问答质量检查</button>}
    {space && visible && (route.page === 'operations' || route.page === 'operation') && <FileProcessingCenter
      key={`${client.sessionGeneration}:${spaceRef}`} client={client} observer={operationObserver} spaceRef={spaceRef}
      route={route} visible={visible} onNavigate={onRouteChange}
      canGovern={canGovern} hasActivity={Boolean(space.needs_refresh)} disabled={disabled}
      retry={pendingRetry ? { label: canResend ? '重传原重试请求' : '核对上次重试', disabled: busy,
        run: () => { if (canResend) void mutate(pendingRetry); else void reconcile(); } }
        : { label: '重新处理原资料包', disabled, run: ref => void mutate({ name: 'businessWorkbenchKnowledgeRetryImport',
          parameters: { operation_ref: ref }, body: { operation_ref: newOperationRef(), expected_access_revision: space.access_revision } }) }}
      onOpenLogs={onOpenLogs} onPublication={canGovern ? ref => openSpaceRelease(null, ref) : undefined} />}
    {route.page === 'document' && selectedDocument && <section key={`context-${route.section}`} className="document-context" aria-label="当前资料">
      <div>{documentLabel && <strong>{documentLabel}</strong>}
        <details name="document-help"><summary>{sourceItem ? '归属与访问权限' : '资料标识'}</summary>
          {sourceItem && <SourceOwnership source={sourceItem} audience={space?.audience_kind} />}
          {sourceItem ? <details className="document-id"><summary>资料标识</summary><code>{selectedDocument.sourceRef}</code></details>
            : <code>{selectedDocument.sourceRef}</code>}
        </details></div>
      <nav className="document-context-sections" aria-label="资料视图">
        <button className="control" aria-current={route.page === 'document' && ['versions', 'analysis'].includes(route.section) ? 'page' : undefined}
          onClick={() => onRouteChange({ page: 'document', document: selectedDocument, section: 'versions' })}>版本与分析</button>
        {canGovern && <button className="control" aria-current={route.page === 'document' && route.section === 'build' ? 'page' : undefined}
          onClick={() => onRouteChange({ page: 'document', document: selectedDocument, section: 'build' })}>诊断构建</button>
        }
        {canReadEvaluation && <button className="control" aria-current={route.page === 'document' && route.section === 'evaluation' ? 'page' : undefined}
          onClick={() => onRouteChange({ page: 'document', document: selectedDocument, section: 'evaluation' })}>问答质量检查</button>}
      </nav>
      <div className="document-context-actions">
        {sourceItem && canUpdate(sourceItem) && <LibraryMenu>
          <summary className="control disclosure-trigger">资料操作</summary>
          <div className="library-menu-content">
            {sourceItem.rights_state !== 'expired' && <button className="control" disabled={disabled}
              onClick={() => startUpload(sourceItem)}>更新资料</button>}
            {space?.audience_kind === 'organization_private' && <button className="control" disabled={disabled}
              onClick={() => setSharingSource(sourceItem)}>分享范围</button>}
            <button className="control control--danger" disabled={disabled} onClick={() => sourceAction(sourceItem, 'recycle')}>移入回收站</button>
          </div>
        </LibraryMenu>}
      </div>
    </section>}
    {route.page === 'document' && selectedDocument && documentReadiness && space && <SourceGuidance key={`guidance-${route.section}`} kind={documentReadiness.kind} retryable={documentReadiness.retryable}
      audienceKind={space.audience_kind} traceId={activeSourcesError?.traceId}
      label={documentReadiness.label} detail={documentReadiness.detail} currentRightsState={sourceItem?.rights_state}
      currentVersionNotice={sourceItem && (route.section !== 'versions' || sourceItem.rights_state === 'expired'
        || sourceItem.content_retention_state !== 'retained') ? sourceVersionNotice(sourceItem) : undefined}
      currentRetentionState={sourceItem?.content_retention_state}
      onReimport={sourceItem && sourceItem.state === 'readable' && canUpdate(sourceItem) ? () => startUpload(sourceItem) : undefined}
      releaseDisabled={disabled} canGovern={canGovern}
      onRelease={() => openSpaceRelease(selectedDocument)}
      onUseConditions={() => onRouteChange({ page: 'use-conditions', source: selectedDocument })}
      onChooseFile={() => onChooseFile(spaceRef, selectedDocument.sourceRef)} onRefresh={refreshCurrentPage} />}
    {visible && configured && route.page === 'document' && route.section === 'versions' && selectedDocument
      && documentReadiness?.usable && sourceItem && sourceItem.source_ref === selectedDocument.sourceRef
      && space && space.space_ref === spaceRef && activeSources && !detailError && <KnowledgeDefinitions
        client={client} space={space} source={sourceItem} active={activeSources} disabled={disabled}
        versions={detail?.page.view === 'source_versions' ? detail.page.items : []} />}
    {(error || catalogError || detailError) && <div className="error-banner" role="alert">{error || catalogError || detailError}</div>}
    {notice && <div className="notice" role="status"><p>{notice}</p>
      {acceptedOperation && <><span>{acceptedView.operation ? knowledgeState(acceptedView.operation.state) : '正在核对处理进度'}</span>
        <button className="control" onClick={() => showOperation(acceptedOperation)}>查看处理详情</button></>}
      <button className="control" aria-label="关闭提示" onClick={() => setNotice('')}>关闭</button></div>}
    {Boolean(space?.pending_access_revision) && <p className="notice">访问状态尚未完成发布，请核对相关操作，发布完成后再继续修改。资料读取会按当前限制处理。</p>}
    {pending && <section className="management-card"><h2>提交结果待核对</h2><p className="reference">原操作：{pending.body.operation_ref}</p>
      {'space_ref' in pending.parameters && <p className="reference">所属空间：{String(pending.parameters.space_ref)}</p>}
      <p>先查询原操作；暂未查到记录时，可重传完全相同的请求。</p>
      <button className="control" disabled={busy} onClick={() => void reconcile()}>查询原操作</button><button className="control" disabled={busy || !canResend} onClick={() => void mutate(pending)}>重传原请求</button>
    </section>}
    {unreadable && <div className="library-warning" role="status">{activeSourcesError
      ? <details><summary>活动版本状态暂不可读</summary><p>{activeSourcesError.message}</p>
        <SourceTrace traceId={activeSourcesError.traceId} /></details>
      : <span>活动版本状态暂不可读</span>}
      <button className="control control--quiet" aria-label="刷新当前页" disabled={busy} onClick={refreshCurrentPage}>
        <Icon name="refresh" />刷新核对</button></div>}
    {(page === 'sources' || page === 'evaluation') && <>
      {choosingSpace && <div className="space-start">
        <p>{page === 'evaluation' ? '选择空间后，为其中的资料创建或查看问答质量检查。' : '选择空间后，查看你有权访问的资料。'}</p>
        {spacePicker}
      </div>}
      {spaceRef && !catalog && !catalogError && <p role="status">正在读取当前页…</p>}
      {catalog?.view === 'sources' && <SourceCatalog key={`${spaceRef}:${page}`} catalog={catalog} space={space}
        hasPrevious={Boolean(catalogCursor.current)}
        activeSources={activeSources} activeSourcesError={activeSourcesError?.message}
        filter={catalogFilter?.spaceRef === spaceRef && catalogFilter.page === page ? catalogFilter.value : undefined}
        onFilter={value => setCatalogFilter({ spaceRef, page, value })}
        evaluation={page === 'evaluation'} canGovern={canGovern} canUpdate={canUpdate} disabled={disabled}
        onDetails={item => void showDetails(item.source_label, 'source_versions', item.source_ref)}
        onEvaluate={item => onRouteChange({ page: 'document', document: { spaceRef, sourceRef: item.source_ref, label: item.source_label }, section: 'evaluation' })}
        onRelease={item => openSpaceRelease({ spaceRef, sourceRef: item.source_ref, label: item.source_label })}
        onUpload={startUpload} onChoose={item => onChooseFile(spaceRef, item.source_ref)} onShare={setSharingSource}
        onRecycle={item => sourceAction(item, 'recycle')} onRefresh={refreshCurrentPage}
        onPage={after => { setCatalogFilter(undefined); void refresh(after); }}
        recent={space && visible && page === 'sources' ? <RecentUploadActivity scope={space} /> : undefined} />}
    </>}
    {page === 'document' && selectedDocument && (route.section === 'build' || route.section === 'evaluation'
      && !(catalog?.view === 'versions' && !catalog.items.length && !catalogCursor.current))
      && <section className="management-card table-wrap build-history" aria-label="本文件的构建">
      {spaceRef && !catalog && !catalogError && <p role="status">正在读取当前页…</p>}
      {catalog?.view === 'versions' && <>
        {!catalog.items.length ? <p className="build-history-empty">{catalogCursor.current ? '当前页暂无构建记录。' : '暂无构建记录。请先核对使用条件。'}</p> : <table><thead><tr>
          <th>本文件的构建</th><th>状态</th><th>问答质量检查</th><th>创建时间</th><th>操作</th>
        </tr></thead><tbody>{catalog.items.map(renderVersionRow)}</tbody></table>}
        {(catalogCursor.current || catalog.next_after_ref) && <div className="action-row">
          {catalogCursor.current && <button className="control" onClick={() => void refresh()}>首页</button>}
          {catalog.next_after_ref && <button className="control" onClick={() => void refresh(catalog.next_after_ref ?? undefined)}>下一页</button>}</div>}
      </>}
    </section>}
    {page === 'use-conditions' && focusedUseSource && <div className="catalog-actions action-row">
      <button className="control" onClick={() => onRouteChange({ page: 'sources' })}>返回资料列表</button>
      {focusedUseSource && <button className="control" onClick={() => onRouteChange({ page: 'document', document: focusedUseSource, section: 'versions' })}>返回资料详情</button>}
    </div>}
    {page === 'use-conditions' && scopeSnapshot && <UseConditions
      key={`${spaceRef}:${focusedUseSource?.sourceRef ?? 'all'}:${manualRefreshRevision}`}
      client={client} observer={operationObserver} space={scopeSnapshot} disabled={disabled} available={Boolean(space)} focusSourceRef={focusedUseSource?.sourceRef}
      focusSourceLabel={focusedUseSource?.label} onShowAll={() => onRouteChange({ page: 'use-conditions' })}
      acceptedOperationRef={acceptedOperation} settlement={mutations.settlement} onOpenOperation={ref => void showOperation(ref)}
      onSubmit={mutate} />}
    {page === 'document' && route.section === 'build' && selectedDocument && scopeSnapshot && <UsageBuildPreparation key={`build-${spaceRef}-${selectedDocument.sourceRef}`}
      client={client} observer={operationObserver} space={scopeSnapshot} sourceRef={selectedDocument.sourceRef}
      disabled={disabled} available={Boolean(space)} visible={visible && Boolean(space)} acceptedOperationRef={acceptedOperation} settlement={mutations.settlement}
      onSubmit={mutate} onBuild={body => submitAccepted({ name: 'businessWorkbenchKnowledgeBuild', parameters: { space_ref: spaceRef }, body })}
      onOpenOperation={ref => void showOperation(ref)}
      onInspect={(ref, label) => void showDetails(label, 'source_versions', ref)} />}
    {page === 'document' && route.section === 'evaluation' && selectedDocument && space && visible && <EvaluationDefinitions
      client={client} spaceRef={spaceRef} sourceRef={selectedDocument.sourceRef}
      targetVersion={evaluationVersion} onOpenOperation={ref => {
        if (evaluationVersion) onRouteChange({ page: 'operation', operationRef: ref,
          evaluationReturn: { document: selectedDocument, versionRef: evaluationVersion.knowledge_version_ref,
            afterRef: route.afterRef } });
      }} accessRevision={(space?.access_revision ?? '')}
      onResultsChange={() => void refresh(catalogCursor.current)}
      canGovern={canGovern} disabled={disabled} onSubmit={submitAccepted}
      refreshKey={JSON.stringify(operations.map(item => [item.operation_ref, item.state]))} />}
    {page === 'document' && (route.section === 'versions' || route.section === 'analysis') && detail
      && <section className="management-card document-record"><div className="section-title"><h2>{route.section === 'versions' ? '版本记录' : '解析内容'}</h2>
      {route.section === 'analysis' && selectedDocument && <button className="control" onClick={() => onRouteChange({ page: 'document', document: selectedDocument, section: 'versions' })}>返回版本列表</button>}</div>
      {!detail.page.items.length && <p role="status">{route.section === 'versions'
        ? '未找到可显示的版本。请返回资料列表，核对所在空间和访问权限。' : '暂无解析结果，请检查处理记录。'}</p>}
      {detail.page.view === 'source_versions' ? <SourceVersions items={detail.page.items} spaceRef={spaceRef}
          onAnalysis={item => selectedDocument && onRouteChange({ page: 'document', document: selectedDocument, section: 'analysis', subjectRef: item.import_package_ref })} />
        : detail.page.items.map(item => <article className="detail-row" key={item.ref}><AnalysisResult item={item} /></article>)}
      <div className="action-row">
        {detail.after && <button className="control" onClick={() => void showDetails(detail.title, detail.view, detail.subject)}>返回首页</button>}
        {detail.page.next_after_ref && <button className="control" onClick={() => void showDetails(detail.title, detail.view, detail.subject, detail.page.next_after_ref ?? undefined)}>下一页</button>}
      </div>
    </section>}
  </main>;
}
