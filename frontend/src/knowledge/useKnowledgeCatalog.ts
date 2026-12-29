/** 目录维护分页、资料详情与读取错误；诊断链接定位操作所属空间，目录变更通知可见视图重新核验。 */
import type { KnowledgeClient } from '../api/knowledgeClient';
import { useCallback, useEffect, useRef, useState } from 'react';
import { BusinessWorkbenchApiError, type CatalogItem, type CatalogPage,
  type ActiveSourcesView, type KnowledgeOperation } from '../api/client';
import { failure, type DetailCatalogView, type MainCatalogView } from './knowledgeViews';
import { useKnowledgeRequests } from './useKnowledgeRequests';
import type { KnowledgeOperations } from './useKnowledgeOperations';

type Detail = { title: string; view: DetailCatalogView; subject: string; page: CatalogPage<DetailCatalogView>;
  after?: string };
type Data = { space?: CatalogItem<'space'>; source: CatalogItem<'source'> | null;
  catalog: CatalogPage<MainCatalogView> | null; activeSources: ActiveSourcesView | null;
  activeSourcesError: { message: string; traceId?: string } | null; operations: CatalogItem<'operations'>[] };
const emptyData: Data = { source: null, catalog: null, activeSources: null, activeSourcesError: null, operations: [] };

export type KnowledgeCatalogQuery = {
  view?: MainCatalogView; subjectRef?: string; sourceRef?: string; afterRef?: string; inspectActive?: boolean;
  detail?: { title: string; view: DetailCatalogView; subject: string };
  requestedOperation?: string; trackOperations?: boolean; rememberPage?: boolean;
};

export function useKnowledgeCatalog({ client, spaceRef, query, visible: shown, revision, onError, operationObserver,
  onSpaceChange, onOperationSelected }: {
  client: Pick<KnowledgeClient, 'sessionGeneration' | 'bootstrap' | 'catalog' | 'activeSources'>; spaceRef: string; query: KnowledgeCatalogQuery; visible: boolean; revision: number;
  operationObserver: KnowledgeOperations;
  onError: (message: string) => void; onSpaceChange: (value: string) => void;
  onOperationSelected?: (operation: KnowledgeOperation) => void;
}) {
  const { requestedOperation, ...catalogQuery } = query;
  const queryKey = JSON.stringify(catalogQuery);
  const spacesRequests = useKnowledgeRequests(client, 'spaces');
  const [configuration, setConfiguration] = useState<{ owner: symbol; revision: number; enabled: boolean } | null>(null);
  const current = configuration?.owner === spacesRequests.key ? configuration : null;
  const configured = current?.revision === revision ? current.enabled : null;
  const visible = shown && current?.enabled === true;
  const requests = useKnowledgeRequests(client, `${spaceRef}:${queryKey}:${visible}`);
  const owner = requests.key;
  const operationRequests = useKnowledgeRequests(client, `${spaceRef}:${requestedOperation}:${visible}`);
  const callbacks = useRef({ onError, onSpaceChange, onOperationSelected });
  callbacks.current = { onError, onSpaceChange, onOperationSelected };
  const selection = useRef(spaceRef); selection.current = spaceRef;
  const [spaces, setSpaces] = useState<CatalogPage<'spaces'>>({ view: 'spaces', items: [], next_after_ref: null });
  const [spacesAfter, setSpacesAfter] = useState<string>();
  const [spacePickerError, setSpacePickerError] = useState('');
  const [loaded, setLoaded] = useState<{ owner: symbol; data: Data } | null>(null);
  const data = loaded?.owner === owner ? loaded.data : emptyData;
  const [loadError, setLoadError] = useState<{ owner: symbol; message: string } | null>(null);
  const catalogError = loadError?.owner === owner ? loadError.message : '';
  const catalogUnavailable = loadError?.owner === owner;
  const [loadedDetail, setLoadedDetail] = useState<{ owner: symbol; detail: Detail | null; error?: string } | null>(null);
  const detail = loadedDetail?.owner === owner ? loadedDetail.detail : null;
  const detailError = loadedDetail?.owner === owner ? loadedDetail.error ?? '' : '';
  const [detailRevision, setDetailRevision] = useState(0);
  const detailPosition = useRef<{ owner: symbol; after?: string; checkedAt: number } | null>(null);
  const failedCatalog = useRef<symbol | null>(null);
  const refreshing = useRef(false);
  const catalogCheckedAt = useRef(0);
  const catalogCursor = useRef<string | undefined>(undefined);
  const retainedCursor = useRef<string | undefined>(undefined);
  const accessRevision = useRef('');
  const changeChannel = useRef<BroadcastChannel | null>(null);
  const broadcastChange = useCallback(() => {
    const sender = changeChannel.current;
    const channel = sender ?? new BroadcastChannel('lyraflock-workbench-data');
    channel.postMessage('access_changed');
    if (!sender) channel.close();
  }, []);
  const invalidateDetail = useCallback(() => {
    requests.cancel('detail'); setLoadedDetail(null);
    setDetailRevision(value => value + 1);
  }, [requests]);
  const rejectCatalog = useCallback((reason: unknown, errorPrefix = '') => {
    const denied = reason instanceof BusinessWorkbenchApiError && [401, 403, 404].includes(reason.status);
    // 临时故障保留列表与表单归属；旧空间快照不再支持操作或内容读取。
    setLoaded(previous => ({ owner, data: { ...emptyData,
      space: !denied && previous?.owner === owner ? previous.data.space : undefined,
      catalog: !denied && previous?.owner === owner ? previous.data.catalog : null } }));
    requests.cancel('detail'); setLoadedDetail(null);
    const firstFailure = failedCatalog.current !== owner;
    failedCatalog.current = owner;
    if (firstFailure) broadcastChange();
    setLoadError({ owner, message: errorPrefix + failure(reason) });
  }, [owner, requests, broadcastChange]);
  const activity = useRef(false);
  const hasActivity = !catalogUnavailable && (data.space?.needs_refresh === true
    || data.operations.some(operation => operation.progress.needs_refresh));
  activity.current = hasActivity;
  const loadSpaces = useCallback(async (after?: string, throwFailure = false) => {
    const request = spacesRequests.begin('spaces');
    if (!request.current()) return;
    setSpacePickerError('');
    try {
      const result = await client.catalog('spaces', { after_ref: after }, request.signal);
      if (!request.current()) return;
      setSpaces(result); setSpacesAfter(after);
      const available = result.items.filter(item => item.state === 'active');
      if (!selection.current && !after && !result.next_after_ref && available.length === 1)
        callbacks.current.onSpaceChange(available[0].space_ref);
    } catch (reason) {
      if (!request.current()) return;
      if (reason instanceof BusinessWorkbenchApiError && [401, 403, 404].includes(reason.status)) {
        setSpaces({ view: 'spaces', items: [], next_after_ref: null }); setSpacesAfter(undefined);
      }
      setSpacePickerError(failure(reason));
      if (throwFailure) throw reason;
    }
  }, [client, spacesRequests]);
  // 手动刷新同时重新核对入口能力；只有当前代次的配置能解锁管理操作。
  useEffect(() => {
    const request = spacesRequests.begin('bootstrap');
    void client.bootstrap().then(async value => {
      if (!request.current()) return;
      setConfiguration({ owner: spacesRequests.key, revision, enabled: value.knowledge_configured === true });
      if (value.knowledge_configured) await loadSpaces(undefined, true);
      else {
        spacesRequests.cancel('spaces');
        setSpaces({ view: 'spaces', items: [], next_after_ref: null }); setSpacesAfter(undefined);
      }
    }).catch(reason => { if (request.current()) callbacks.current.onError(failure(reason)); });
  }, [client, spacesRequests, loadSpaces, revision]);

  const refresh = useCallback(async (after?: string, errorPrefix = '',
    options: { changeAlreadyNotified?: boolean; refreshDetail?: boolean } = {}) => {
    if (!spaceRef || !visible || document.hidden) return;
    requests.cancel('poll');
    const request = requests.begin('catalog');
    if (!request.current()) return;
    refreshing.current = true;
    catalogCursor.current = after;
    if (query.rememberPage) retainedCursor.current = after;
    const view = query.view;
    try {
      const [scope, catalog, operations, source] = await Promise.all([
        client.catalog('space', { space_ref: spaceRef }, request.signal),
        view ? client.catalog(view, { space_ref: spaceRef, after_ref: after,
          subject_ref: query.subjectRef }, request.signal) : Promise.resolve(null),
        query.trackOperations
          ? client.catalog('operations', { space_ref: spaceRef }, request.signal) : Promise.resolve(null),
        query.sourceRef ? client.catalog('source', { space_ref: spaceRef, subject_ref: query.sourceRef }, request.signal)
          : Promise.resolve(null),
      ]);
      if (!request.current()) return;
      const refs = query.sourceRef ? [query.sourceRef] : catalog?.view === 'sources' ? catalog.items.map(item => item.source_ref) : [];
      let activeSources: ActiveSourcesView | null = null;
      let activeSourcesError: Data['activeSourcesError'] = null;
      if (query.inspectActive) {
        try { activeSources = await client.activeSources(spaceRef, refs, request.signal); }
        catch (reason) {
          if (!request.current()) return;
          if (reason instanceof BusinessWorkbenchApiError && [401, 403, 404].includes(reason.status)) throw reason;
          activeSourcesError = reason instanceof BusinessWorkbenchApiError
            ? { message: reason.message, traceId: reason.traceId }
            : { message: '活动版本状态暂不可读，请刷新核对。' };
        }
      }
      if (!request.current()) return;
      catalogCheckedAt.current = performance.now();
      setLoaded({ owner, data: { space: scope.items[0], catalog, source: source?.items[0] ?? null,
        operations: operations?.items ?? [], activeSources, activeSourcesError } });
      setLoadError(null);
      const next = scope.items[0]?.access_revision ?? '';
      // 外部通知已经撤下详情；这次目录核对只接纳权限版本，不重复失效或反向广播。
      const accessChanged = Boolean(accessRevision.current && accessRevision.current !== next && !options.changeAlreadyNotified);
      if (accessChanged || failedCatalog.current === owner || options.refreshDetail && query.detail) invalidateDetail();
      failedCatalog.current = null;
      if (accessChanged) broadcastChange();
      accessRevision.current = next;
    } catch (reason) { if (request.current()) rejectCatalog(reason, errorPrefix); }
    finally { if (request.current()) refreshing.current = false; }
  }, [client, spaceRef, queryKey, visible, owner, requests, invalidateDetail, broadcastChange, rejectCatalog]);
  const refreshAfterChange = useCallback(async (after?: string, errorPrefix = '') => {
    invalidateDetail(); broadcastChange();
    await refresh(after, errorPrefix, { changeAlreadyNotified: true });
  }, [invalidateDetail, broadcastChange, refresh]);
  useEffect(() => { retainedCursor.current = undefined; }, [spaceRef]);
  useEffect(() => {
    accessRevision.current = ''; catalogCursor.current = undefined; refreshing.current = false;
    void refresh(query.afterRef ?? (query.rememberPage ? retainedCursor.current : undefined));
  }, [refresh]);

  const readDetail = useCallback(async (title: string, view: DetailCatalogView, subject: string, after?: string) => {
    if (!visible || document.hidden || failedCatalog.current === owner) return;
    const request = requests.begin('detail');
    if (!request.current()) return;
    detailPosition.current = { owner, after, checkedAt: performance.now() };
    setLoadedDetail(null);
    try {
      const page = await client.catalog(view, { space_ref: spaceRef, subject_ref: subject, after_ref: after }, request.signal);
      if (request.current()) setLoadedDetail({ owner, detail: { title, view, subject, page, after } });
    } catch (reason) { if (request.current()) setLoadedDetail({ owner, detail: null, error: failure(reason) }); }
  }, [client, spaceRef, requests, owner, visible]);
  useEffect(() => {
    if (!visible || !query.detail) return;
    void readDetail(query.detail.title, query.detail.view, query.detail.subject,
      detailPosition.current?.owner === owner ? detailPosition.current.after : undefined);
  }, [readDetail, queryKey, visible, revision, detailRevision]);

  useEffect(() => {
    if (!visible || !query.requestedOperation) return;
    const request = operationRequests.begin('requested-operation');
    const release = operationObserver.retain(query.requestedOperation);
    const known = operationObserver.snapshot(query.requestedOperation).operation;
    void (known ? Promise.resolve(known) : operationObserver.read(query.requestedOperation)).then(result => {
      if (!request.current()) return;
      if (result.space_ref && result.space_ref !== spaceRef) callbacks.current.onSpaceChange(result.space_ref);
      callbacks.current.onOperationSelected?.(result);
    }).catch(reason => { if (request.current()) callbacks.current.onError(failure(reason)); });
    return release;
  }, [operationObserver, operationRequests, requestedOperation, visible]);

  useEffect(() => {
    if (!spaceRef || !visible) return;
    let stopped = false, inFlight = false;
    let wasHidden = document.hidden;
    let timer = 0;
    const schedule = () => {
      window.clearTimeout(timer);
      if (!stopped && !document.hidden && (activity.current || query.view || query.sourceRef || failedCatalog.current === owner))
        timer = window.setTimeout(() => void poll(), activity.current ? 2_000 : 30_000);
    };
    const poll = async () => {
      window.clearTimeout(timer);
      if (stopped || inFlight || document.hidden) return;
      if (refreshing.current) { schedule(); return; }
      // 同一目录只保留一条调度链：有活动时观察进展，空闲时只低频核对当前页。
      if (!activity.current) {
        await refresh(catalogCursor.current, '', { refreshDetail: query.detail?.view === 'source_versions' }); schedule(); return;
      }
      inFlight = true;
      const request = requests.begin('poll');
      const cursor = catalogCursor.current;
      try {
        const [operations, scope] = await Promise.all([
          query.trackOperations ? client.catalog('operations', { space_ref: spaceRef }, request.signal) : Promise.resolve(null),
          client.catalog('space', { space_ref: spaceRef }, request.signal),
        ]);
        if (!request.current() || cursor !== catalogCursor.current || stopped) return;
        setLoaded(previous => ({ owner, data: { ...(previous?.owner === owner ? previous.data : emptyData),
          space: scope.items[0], operations: operations?.items ?? [],
          catalog: previous?.owner === owner ? previous.data.catalog : null } }));
        setLoadError(null);
        const running = scope.items[0]?.needs_refresh === true
          || operations?.items.some(operation => operation.progress.needs_refresh) === true;
        activity.current = running;
        const detailDue = Boolean(query.detail?.view === 'source_versions' && (detailPosition.current?.owner !== owner
          || performance.now() - detailPosition.current.checkedAt >= 30_000));
        // 权利到期不等待异步清退发布修订；持续活动也须低频核对当前资料或回收目录页。
        const catalogDue = Boolean((query.view === 'sources' || query.view === 'recycle' || query.sourceRef)
          && performance.now() - catalogCheckedAt.current >= 30_000);
        if (!running || (scope.items[0]?.access_revision ?? '') !== accessRevision.current || detailDue || catalogDue)
          await refresh(cursor, '', { refreshDetail: detailDue });
      } catch (reason) { if (request.current() && !stopped) rejectCatalog(reason); }
      finally {
        inFlight = false;
        schedule();
      }
    };
    const onVisibility = () => {
      window.clearTimeout(timer);
      if (document.hidden) {
        wasHidden = true;
        requests.cancel('catalog'); requests.cancel('poll'); refreshing.current = false;
        invalidateDetail(); return;
      }
      const detailWasHidden = wasHidden; wasHidden = false;
      if (detailWasHidden) invalidateDetail();
      void refresh(catalogCursor.current, '', { changeAlreadyNotified: detailWasHidden }); schedule();
    };
    const changed = () => { invalidateDetail(); void refresh(catalogCursor.current, '', { changeAlreadyNotified: true }); };
    const channel = new BroadcastChannel('lyraflock-workbench-data'); changeChannel.current = channel; channel.onmessage = changed;
    document.addEventListener('visibilitychange', onVisibility);
    window.addEventListener('online', onVisibility); window.addEventListener('focus', onVisibility);
    schedule();
    return () => { stopped = true; requests.cancel('poll'); window.clearTimeout(timer); channel.close();
      if (changeChannel.current === channel) changeChannel.current = null;
      document.removeEventListener('visibilitychange', onVisibility);
      window.removeEventListener('online', onVisibility); window.removeEventListener('focus', onVisibility); };
  }, [client, requests, spaceRef, visible, queryKey, refresh, hasActivity, catalogUnavailable, invalidateDetail, rejectCatalog]);
  return { ...data, space: catalogUnavailable ? undefined : data.space, scopeSnapshot: data.space,
    spaces, spacesAfter, configured, spacePickerError, catalogError, loadSpaces, refresh, refreshAfterChange,
    catalogCursor, detail, detailError, readDetail };
}
