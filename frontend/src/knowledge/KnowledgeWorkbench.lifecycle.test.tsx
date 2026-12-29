/** 用实际竞争顺序验证资料页归属、原操作恢复及账户隔离；替身故意不响应 AbortSignal。 */
// @vitest-environment jsdom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { mockBroadcastChannels, mockDialogMethods } from '../shared/browser.test-support';
import { BusinessWorkbenchApiClient, BusinessWorkbenchApiError, type BootstrapData, type CatalogPage, type KnowledgeOperation,
  type UploadPage, type UploadRequest, type UploadView, type KnowledgeMutation, type BuildPreparation } from '../api/client';
import { KnowledgeWorkbench, MaterialTrash } from './knowledgeSession.test-support';
import type { KnowledgeRoute } from './knowledgeViews';
import { publicationFixture } from '../admin/publication.test-support';
import { catalogFixture, fixtureRef as ref, spaceFixture } from './catalog.test-support';
import { useKnowledgeMutation, type KnowledgeMutationResult } from './useKnowledgeMutation';
import { useKnowledgeOperations } from './useKnowledgeOperations';
import { WorkbenchShell } from '../shell/WorkbenchShell';

function deferred<T>() {
  let resolve!: (value: T) => void, reject!: (reason: unknown) => void;
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}
function operation(reference: string, spaceRef = ref(1)): KnowledgeOperation {
  return { operation_ref: reference, space_ref: spaceRef, command_type: 'space.register.v1',
    state: 'succeeded', accepted_at: '2026-10-09T00:00:00Z', completed_at: '2026-10-09T00:00:01Z',
    failure_code: null, development_evaluation: null, observed_at: '2026-10-09T00:00:02Z', result_digest: null,
    progress: { phase: 'completed', needs_refresh: false, next_action: 'none', next_attempt_at: null,
      reason_code: null, evaluation_run_ref: null, task_types: [] } };
}
function fixture() {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  mockBroadcastChannels();
  mockDialogMethods({ dispatchCloseEvent: true });
  const client = new BusinessWorkbenchApiClient();
  vi.spyOn(client, 'processing').mockResolvedValue({ items: [], next_after_ref: null, observed_at: '2026-10-29T00:00:00Z' });
  vi.spyOn(client, 'processingStages').mockResolvedValue({ cleanup: [], items: [], next_after_ref: null, observed_at: '2026-10-29T00:00:00Z' });
  const bootstrap = vi.spyOn(client, 'bootstrap').mockResolvedValue({ knowledge_configured: true } as BootstrapData);
  const catalog = vi.spyOn(client, 'catalog').mockImplementation(async (view, query) => catalogFixture(view,
    view === 'spaces' || view === 'space' ? { items: [spaceFixture({ space_ref: query?.space_ref ?? ref(1) })] }
      : { items: [] }));
  vi.spyOn(client, 'activeSources').mockResolvedValue({ space_ref: ref(1), active_knowledge_version_ref: null,
    observed_at: null, sources: [], selected_sources: [] });
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  const onRouteChange = vi.fn(), onSpaceChange = vi.fn();
  type Options = { client?: BusinessWorkbenchApiClient; route?: KnowledgeRoute; selectedSpace?: string; visible?: boolean };
  const render = async (options: Options = {}) => {
    await act(async () => root.render(<KnowledgeWorkbench client={client} route={{ page: 'sources' }}
      visible={true} workspace="admin" selectedSpace={ref(1)} onSpaceChange={onSpaceChange}
      onRouteChange={onRouteChange} onChooseFile={vi.fn()} {...options} />));
  };
  const click = async (label: string) => { await act(async () => {
    const button = [...host.querySelectorAll<HTMLButtonElement>('button')].find(item => (item.getAttribute('aria-label') ?? item.textContent) === label);
    if (!button) throw Error(`缺少按钮：${label}`);
    button.click();
  }); };
  return { client, bootstrap, catalog, host, root, render, click, onRouteChange, onSpaceChange };
}
async function authenticate(client: BusinessWorkbenchApiClient, username: string) {
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ account_ref: username, capabilities: ['view', 'import', 'build', 'review_evaluation', 'confirm_use', 'configure_space_use', 'activate', 'recycle_restore', 'permanent_delete', 'share_source'], authorization_revision: 1, organization_context_ref: 'org_fixture', department_ref: 'department_fixture', role: 'platform_admin' as const, username,
    csrf_header: 'X-Workbench-CSRF', csrf_token: `secret-${username}`, expires_at: 1800000000,
    idle_expires_at: 1800000000 }), { status: 200 })));
  await client.session();
}
async function waitForPublicationButton(host: HTMLElement, label: string) {
  await act(async () => { await vi.waitFor(() => expect(
    [...host.querySelectorAll<HTMLButtonElement>('button')].some(button => (button.getAttribute('aria-label') ?? button.textContent) === label && !button.disabled)
  ).toBe(true)); });
}
async function editInput(input: HTMLInputElement, value: string) {
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, value);
    input.dispatchEvent(new Event('input', { bubbles: true }));
  });
}
afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals();
  sessionStorage.clear(); document.body.replaceChildren(); });

it.each(['empty', 'catalog-error', 'active-error'] as const)('目录首次读取不误报空态或活动版本失败，完成后展示 %s', async outcome => {
  const f = fixture(), sources = deferred<CatalogPage<'sources'>>(), read = f.catalog.getMockImplementation()!;
  f.catalog.mockImplementation((view, query, signal) => view === 'sources' ? sources.promise as ReturnType<typeof read> : read(view, query, signal));
  if (outcome === 'active-error') vi.mocked(f.client.activeSources).mockRejectedValueOnce(new Error('活动版本不可读'));
  try {
    await f.render();
    expect(f.host.textContent).toContain('正在读取当前页');
    expect(f.host.textContent).not.toContain('当前页暂无记录');
    expect(f.host.textContent).not.toContain('活动版本状态暂不可读');
    await act(async () => {
      if (outcome === 'catalog-error') sources.reject(new Error('目录不可读'));
      else sources.resolve(catalogFixture('sources', { items: [] }));
    });
    expect(f.host.textContent).not.toContain('正在读取当前页');
    expect(f.host.textContent?.includes('当前页暂无记录')).toBe(outcome !== 'catalog-error');
    expect(f.host.textContent?.includes('活动版本状态暂不可读')).toBe(outcome === 'active-error');
    if (outcome === 'catalog-error') expect(f.host.querySelector('[role=alert]')?.textContent).toContain('目录不可读');
  } finally { await act(async () => f.root.unmount()); }
});

it('活动来源暂不可用保留目录并低频恢复，权限拒绝撤下内容，取消不产生旧错误', async () => {
  const f = fixture();
  f.catalog.mockImplementation(async (view, query) => catalogFixture(view,
    view === 'space' || view === 'spaces' ? { items: [spaceFixture({ space_ref: query?.space_ref ?? ref(1),
      active_knowledge_version_ref: ref(5) })] } : view === 'sources' ? { items: [{
        source_ref: ref(2), source_label: '已核对资料', current_source_version_ref: ref(3),
        rights_state: 'confirmed', content_retention_state: 'retained',
      }] } : { items: [] }));
  const active = { space_ref: ref(1), active_knowledge_version_ref: ref(5), observed_at: null,
    sources: [{ source_ref: ref(2), source_version_ref: ref(3), rights_valid: true }], selected_sources: [] };
  const inspect = vi.mocked(f.client.activeSources).mockResolvedValue(active);
  const trace = 'trc_' + 'a'.repeat(32);
  vi.useFakeTimers();
  try {
    await f.render();
    expect(f.host.textContent).toContain('用于本条对话');
    inspect.mockRejectedValueOnce(new BusinessWorkbenchApiError('活动资料暂时不可核对。',
      'knowledge_active_sources_unavailable', trace, 503));
    await f.click('刷新当前页');
    expect(f.host.querySelector('.source-catalog')?.textContent).toContain('已核对资料');
    expect(f.host.textContent).toContain('使用条件已确认');
    const traceDetails = f.host.querySelector<HTMLDetailsElement>('.library-warning .source-trace');
    expect(traceDetails?.open).toBe(false);
    expect(traceDetails?.textContent).toContain(`追踪：${trace}`);
    expect(traceDetails?.textContent).toContain('复制追踪号');
    expect(f.host.querySelector('.source-catalog')?.textContent).not.toContain(trace);
    expect(f.host.textContent).not.toContain('用于本条对话');
    const failedReads = inspect.mock.calls.length;
    await act(async () => { await vi.advanceTimersByTimeAsync(29_999); });
    expect(inspect).toHaveBeenCalledTimes(failedReads);
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(inspect).toHaveBeenCalledTimes(failedReads + 1);
    expect(f.host.textContent).toContain('用于本条对话');
    expect(f.host.textContent).not.toContain(trace);

    inspect.mockRejectedValueOnce(new BusinessWorkbenchApiError('当前不可查看此空间。', 'forbidden', '', 403));
    await f.click('刷新当前页');
    expect(f.host.querySelector('.source-catalog')).toBeNull();
    expect(f.host.textContent).not.toContain('已核对资料');
    expect(f.host.querySelector('[role=alert]')?.textContent).toContain('当前不可查看此空间');

    const pending = deferred<typeof active>();
    inspect.mockReturnValueOnce(pending.promise);
    await f.click('刷新当前页');
    const signal = inspect.mock.calls.at(-1)?.[2];
    await f.render({ visible: false });
    expect(signal?.aborted).toBe(true);
    await act(async () => pending.reject(new DOMException('旧请求取消详情', 'AbortError')));
    expect(f.host.textContent).not.toContain('旧请求取消详情');
    await f.render();
    expect(f.host.textContent).toContain('用于本条对话');
    expect(f.host.querySelector('[role=alert]')).toBeNull();
  } finally { await act(async () => f.root.unmount()); vi.useRealTimers(); }
});

it.each([
  { view: 'sources', active: false }, { view: 'sources', active: true },
  { view: 'recycle', active: false }, { view: 'recycle', active: true },
] as const)('$view 当前页每三十秒核对自身到期，隐藏时停止且不扫描活动分页，处理活动=$active', async ({ view, active }) => {
  const f = fixture(); vi.useFakeTimers();
  let expired = false;
  f.catalog.mockImplementation(async (requested, query) => catalogFixture(requested, requested === 'spaces' || requested === 'space'
    ? { items: [spaceFixture({ active_knowledge_version_ref: ref(5), needs_refresh: active })] }
    : requested === view ? query?.after_ref
      ? { items: [{ source_label: '当前页期限资料', rights_state: expired ? 'expired' : 'confirmed' }] }
      : { items: [], next_after_ref: ref(30) } : { items: [] }));
  vi.mocked(f.client.activeSources).mockImplementation(async () => ({ space_ref: ref(1), active_knowledge_version_ref: ref(5),
    observed_at: '2026-11-09T00:00:00Z',
    sources: [{ source_ref: ref(2), source_version_ref: ref(3), rights_valid: !expired }], selected_sources: [] }));
  let hidden = false; vi.spyOn(document, 'hidden', 'get').mockImplementation(() => hidden);
  const tick = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
  const pageReads = () => f.catalog.mock.calls.filter(([requested]) => requested === view);
  const canChoose = () => [...f.host.querySelectorAll<HTMLButtonElement>('button')]
    .some(button => button.textContent === '用于本条对话' && !button.disabled);
  try {
    if (view === 'sources') await f.render();
    else await act(async () => f.root.render(<MaterialTrash client={f.client} spaceRef={ref(1)}
      onSpaceChange={f.onSpaceChange} onOpenProcessing={vi.fn()} />));
    await f.click(view === 'sources' ? '下一页' : '下一页（每页 50 项）');
    expect(f.host.textContent).toContain('使用条件已确认');
    expect(canChoose()).toBe(view === 'sources');
    expired = true;
    const before = pageReads().length;
    const scopeBefore = f.catalog.mock.calls.filter(([view]) => view === 'space').length;
    const membersBefore = vi.mocked(f.client.activeSources).mock.calls.length;
    await tick(2_000);
    expect(f.catalog.mock.calls.filter(([view]) => view === 'space')).toHaveLength(scopeBefore + Number(active));
    expect(pageReads()).toHaveLength(before);
    expect(f.client.activeSources).toHaveBeenCalledTimes(membersBefore);
    await tick(27_999); expect(pageReads()).toHaveLength(before);
    await tick(1); expect(pageReads()).toHaveLength(before + 1);
    expect(f.client.activeSources).toHaveBeenCalledTimes(membersBefore + Number(view === 'sources'));
    expect(pageReads().at(-1)?.[1]?.after_ref).toBe(ref(30));
    expect(f.host.textContent).toContain('当前页期限资料');
    expect(f.host.textContent).toContain('使用条件已到期');
    if (view === 'sources') {
      const status = f.host.querySelector('td[data-label="可用状态"]')!.cloneNode(true) as HTMLElement;
      for (const detail of status.querySelectorAll('details:not([open])')) detail.replaceWith(detail.querySelector('summary')!);
      expect(status.textContent).toContain('使用条件已到期');
    }
    expect(canChoose()).toBe(false);
    hidden = true; await act(async () => document.dispatchEvent(new Event('visibilitychange')));
    await act(async () => {
      const sender = new BroadcastChannel('lyraflock-workbench-data'); sender.postMessage('access_changed'); sender.close();
    });
    await tick(60_000); expect(pageReads()).toHaveLength(before + 1);
    hidden = false; await act(async () => document.dispatchEvent(new Event('visibilitychange')));
    expect(pageReads()).toHaveLength(before + 2);
    expect(pageReads().at(-1)?.[1]?.after_ref).toBe(ref(30));
    expect(f.client.processing).not.toHaveBeenCalled();
    if (view === 'recycle') {
      expect(f.client.activeSources).not.toHaveBeenCalled();
      expect(f.catalog.mock.calls.some(([requested]) => requested === 'operations')).toBe(false);
    }
  } finally { await act(async () => f.root.unmount()); vi.useRealTimers(); }
});

it.each([
  { status: 403, active: false }, { status: 503, active: false },
  { status: 403, active: true }, { status: 503, active: true },
])('目录 $status 后停用旧授权操作，活动轮询=$active，恢复后重新核对', async ({ status, active }) => {
  const f = fixture(); vi.useFakeTimers();
  await authenticate(f.client, 'catalog-reader');
  let unavailable = false;
  f.catalog.mockImplementation(async view => {
    if (unavailable && view === 'space') throw new BusinessWorkbenchApiError('空间状态不可核对', 'CATALOG_UNAVAILABLE', '', status);
    return catalogFixture(view, { items: view === 'space' || view === 'spaces'
      ? [spaceFixture({ active_knowledge_version_ref: ref(5), needs_refresh: active })]
      : view === 'sources' ? [{ source_label: '当前资料' }] : [] });
  });
  vi.mocked(f.client.activeSources).mockResolvedValue({ space_ref: ref(1), active_knowledge_version_ref: ref(5),
    observed_at: '2026-11-09T00:00:00Z', sources: [{ source_ref: ref(2), source_version_ref: ref(3), rights_valid: true }],
    selected_sources: [] });
  const canChoose = () => [...f.host.querySelectorAll<HTMLButtonElement>('button')]
    .some(button => button.textContent === '用于本条对话' && !button.disabled);
  try {
    await f.render(); expect(canChoose()).toBe(true);
    unavailable = true;
    if (active) await act(async () => { await vi.advanceTimersByTimeAsync(2_000); });
    else await f.click('刷新当前页');
    expect(f.host.textContent).toContain('空间状态不可核对');
    expect(canChoose()).toBe(false);
    expect(f.host.querySelectorAll('.source-catalog tbody tr')).toHaveLength(status === 503 ? 1 : 0);
    expect([...f.host.querySelectorAll<HTMLButtonElement>('button')]
      .some(button => ['上传资料', '移入回收站', '发布空间版本'].includes(button.textContent ?? '') && !button.disabled)).toBe(false);
    unavailable = false;
    await f.click('刷新当前页');
    expect(canChoose()).toBe(true);
    expect(f.host.textContent).not.toContain('空间状态不可核对');
  } finally { await act(async () => f.root.unmount()); vi.useRealTimers(); }
});

it('目录核验失败撤下详情并拒收旧响应，同一权限版本恢复后重新读取', async () => {
  const f = fixture(), previous = deferred<{ items: object[] }>();
  let unavailable = false, reads = 0;
  f.catalog.mockImplementation(async view => {
    if (view === 'space' && unavailable) throw new BusinessWorkbenchApiError('空间暂不可用', 'UNAVAILABLE', '', 503);
    if (view === 'source_versions') {
      reads += 1;
      return catalogFixture(view, reads === 2 ? await previous.promise : { items: [{ version_label: `核验版本${reads}` }] });
    }
    return catalogFixture(view, { items: view === 'space' || view === 'spaces' ? [spaceFixture({})]
      : view === 'source' ? [{}] : [] });
  });
  try {
    await f.render({ route: { page: 'document', document: { spaceRef: ref(1), sourceRef: ref(2), label: '资料' }, section: 'versions' } });
    expect(f.host.textContent).toContain('核验版本1');
    await act(async () => {
      const sender = new BroadcastChannel('lyraflock-workbench-data'); sender.postMessage('access_changed'); sender.close();
    });
    expect(reads).toBe(2);
    const oldSignal = f.catalog.mock.calls.filter(([view]) => view === 'source_versions')[1][2];
    unavailable = true;
    await f.click('刷新当前页');
    expect(oldSignal?.aborted).toBe(true);
    expect(f.host.querySelector('.detail-row')).toBeNull();
    await act(async () => previous.resolve({ items: [{ version_label: '迟到的旧版本' }] }));
    expect(f.host.textContent).not.toContain('迟到的旧版本');
    unavailable = false;
    await f.click('刷新当前页');
    expect(reads).toBeGreaterThan(2);
    expect(f.host.textContent).toContain(`核验版本${reads}`);
    expect(f.host.querySelector('.detail-row a')?.textContent).toBe('查看资料');
  } finally { await act(async () => f.root.unmount()); }
});

it.each([false, true])('版本详情保留分页并核对自身到期和读取恢复，处理活动=%s', async active => {
  const f = fixture(); vi.useFakeTimers();
  let expired = false, detailUnavailable = false;
  f.catalog.mockImplementation(async (view, query) => {
    if (view === 'source_versions' && detailUnavailable)
      throw new BusinessWorkbenchApiError('版本目录暂时不可读', 'CATALOG_UNAVAILABLE', '', 503);
    return catalogFixture(view, view === 'space' || view === 'spaces'
    ? { items: [spaceFixture({ needs_refresh: active })] }
    : view === 'source' ? { items: [{ current_source_version_ref: ref(3), rights_state: 'confirmed' }] }
      : view === 'source_versions' ? query?.after_ref
        ? { items: [{ source_version_ref: ref(4), version_label: '有效期较短的旧版', rights_state: expired ? 'expired' : 'confirmed' }] }
        : { items: [{ source_version_ref: ref(3), version_label: '当前版' }], next_after_ref: ref(30) }
        : { items: [] });
  });
  const detailReads = () => f.catalog.mock.calls.filter(([view]) => view === 'source_versions');
  try {
    await f.render({ route: { page: 'document', document: { spaceRef: ref(1), sourceRef: ref(2), label: '期限资料' }, section: 'versions' } });
    await f.click('下一页');
    expect(f.host.querySelector('.detail-row a')?.textContent).toBe('查看资料');
    expired = true;
    const before = detailReads().length;
    await act(async () => { await vi.advanceTimersByTimeAsync(29_999); });
    expect(detailReads()).toHaveLength(before);
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(detailReads()).toHaveLength(before + 1);
    expect(detailReads().at(-1)?.[1]?.after_ref).toBe(ref(30));
    expect(f.host.querySelector('.detail-row')?.textContent).toContain('有效期较短的旧版');
    expect(f.host.querySelector('.detail-row')?.textContent).toContain('使用条件已到期');
    expect(f.host.querySelector('.detail-row a')).toBeNull();
    expect(f.host.querySelector('.source-guidance')?.textContent).toContain('使用条件已确认');
    detailUnavailable = true;
    await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
    expect(f.host.querySelector('.detail-row')).toBeNull();
    expect(f.host.querySelector('.error-banner[role=alert]')?.textContent).toBe('版本目录暂时不可读');
    detailUnavailable = false;
    await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
    expect(detailReads().at(-1)?.[1]?.after_ref).toBe(ref(30));
    expect(f.host.querySelector('.detail-row')?.textContent).toContain('有效期较短的旧版');
    expect(f.host.querySelector('.error-banner[role=alert]')).toBeNull();
    vi.spyOn(f.client, 'knowledgeMutation').mockRejectedValue(new BusinessWorkbenchApiError('创建空间未受理', 'INVALID', '', 422));
    await f.click('创建组织空间');
    const beforeRecovery = detailReads().length;
    await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
    expect(detailReads()).toHaveLength(beforeRecovery + 1);
    expect(f.host.querySelector('.detail-row')?.textContent).toContain('有效期较短的旧版');
    expect(f.host.querySelector('.error-banner[role=alert]')?.textContent).toBe('创建空间未受理');
  } finally { await act(async () => f.root.unmount()); vi.useRealTimers(); }
});

it('无列表的使用条件页遇到临时故障后低频恢复，重复失败只广播一次失效', async () => {
  const f = fixture(); vi.useFakeTimers();
  const messages = vi.spyOn(BroadcastChannel.prototype, 'postMessage');
  let unavailable = false, active = true;
  f.catalog.mockImplementation(async view => {
    if (view === 'space' && unavailable) throw new BusinessWorkbenchApiError('空间临时不可用', 'UNAVAILABLE', '', 503);
    return catalogFixture(view, { items: view === 'space' || view === 'spaces'
      ? [spaceFixture({ audience_kind: 'platform_public', needs_refresh: active })] : [] });
  });
  const spaceReads = () => f.catalog.mock.calls.filter(([view]) => view === 'space').length;
  try {
    await f.render({ route: { page: 'use-conditions' } });
    expect(f.host.textContent).toContain('公共资料使用条件');
    const initial = spaceReads(); unavailable = true;
    await act(async () => { await vi.advanceTimersByTimeAsync(2_000); });
    expect(spaceReads()).toBe(initial + 1);
    expect(f.host.textContent).toContain('空间临时不可用');
    expect(f.host.textContent).toContain('公共资料使用条件');
    expect(f.host.querySelector('form')).toBeNull();
    expect([...f.host.querySelectorAll<HTMLButtonElement>('button')]
      .some(button => button.textContent === '发布空间版本' && !button.disabled)).toBe(false);
    expect(messages).toHaveBeenCalledTimes(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(29_999); });
    expect(spaceReads()).toBe(initial + 1);
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(spaceReads()).toBe(initial + 2);
    expect(messages).toHaveBeenCalledTimes(1);
    unavailable = false; active = false;
    await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
    expect(spaceReads()).toBe(initial + 3);
    expect(f.host.textContent).toContain('公共资料使用条件');
    expect(f.host.textContent).not.toContain('空间临时不可用');
    await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
    expect(spaceReads()).toBe(initial + 3);
  } finally { await act(async () => f.root.unmount()); vi.useRealTimers(); }
});

it('处理中心按统一动作目录提供治理动作筛选，查询由服务端执行', async () => {
  const f = fixture();
  try {
    await f.render(); await f.click('处理记录');
    const filter = f.host.querySelector<HTMLSelectElement>('.processing-filter select')!;
    const values = [...filter.options].map(option => option.value);
    expect(values).toEqual(expect.arrayContaining(['source.restore.v1', 'source.revoke.v1', 'source_access.assign.v1']));
    expect(values).not.toContain('backup.create.v1');
    await act(async () => { filter.value = 'source.restore.v1'; filter.dispatchEvent(new Event('change', { bubbles: true })); });
    expect(vi.mocked(f.client.processing).mock.calls.some(([, , query]) => query?.command_type === 'source.restore.v1')).toBe(true);
  } finally { await act(async () => f.root.unmount()); }
});

it('发布范围可按页批量调整，保存后资料顺序不因排除而跳动', async () => {
  const f = fixture();
  await authenticate(f.client, 'administrator');
  const publishing = publicationFixture(f.client);
  publishing.sources.push(...Array.from({ length: 29 }, (_, index) => ({ ...publishing.sources[0],
    source_version_ref: ref(10 + index), version_label: `版本 ${index + 1}` })));
  try {
    await f.render(); await f.click('发布空间版本');
    const titles = () => [...f.host.querySelectorAll('.space-release-page .release-source-row strong')].map(node => node.textContent);
    const before = titles(); expect(before).toHaveLength(25);
    await f.click('本页全部暂不采用');
    expect(publishing.saveDraft).not.toHaveBeenCalled();
    await f.click('保存并核对');
    expect(publishing.saveDraft).toHaveBeenCalledTimes(1);
    expect(publishing.saveDraft.mock.calls[0][1].excluded_version_refs).toHaveLength(25);
    expect(titles()).toEqual(before);
    await f.click('本页全部采用');
    await f.click('保存并核对');
    expect(publishing.saveDraft).toHaveBeenCalledTimes(2);
    expect(publishing.saveDraft.mock.calls[1][1].excluded_version_refs).toEqual([]);
  } finally { await act(async () => f.root.unmount()); }
});

it('发布提示按预检采用的资料版本区分草稿选择，排除新版后可继续采用原版本', async () => {
  const f = fixture();
  await authenticate(f.client, 'administrator');
  const publishing = publicationFixture(f.client);
  const updated = publishing.sources[0];
  updated.version_label = '更新版本';
  const original = { ...updated, source_version_ref: ref(4), version_label: '原版本',
    pending_use: false, rights_digest: `sha256:${'c'.repeat(64)}` };
  const future = { ...updated, source_version_ref: ref(5), version_label: '待生效版本' };
  publishing.sources.push(original, future);
  let members = [updated];
  publishing.preflight.mockImplementation(async () => ({ snapshot: { ...publishing.snapshot(), sources: structuredClone(members) }, usage_blockers: [] }));
  const row = (label: string) => [...f.host.querySelectorAll<HTMLElement>('.space-release-page .release-source-row')]
    .find(item => item.querySelector('.release-source-title small')?.textContent === label)!;
  try {
    await f.render(); await f.click('发布空间版本');
    await waitForPublicationButton(f.host, '确认并发布');
    await act(async () => { await vi.waitFor(() => expect(row('待生效版本')).toBeDefined()); });
    for (const label of ['更新版本', '原版本', '待生效版本'])
      expect(row(label).querySelector<HTMLInputElement>('input[type="checkbox"]')!.checked).toBe(true);
    expect(row('更新版本').textContent).toContain('发布时自动确认使用条件');
    expect(row('原版本').textContent).toContain('本次不纳入发布');
    expect(row('待生效版本').textContent).toContain('本次不纳入发布');
    expect(publishing.start).not.toHaveBeenCalled();
    members = [original];
    await act(async () => row('更新版本').querySelector<HTMLInputElement>('input[type="checkbox"]')!.click());
    await f.click('保存并核对');
    await waitForPublicationButton(f.host, '确认并发布');
    expect(publishing.saveDraft.mock.calls.at(-1)?.[1].excluded_version_refs).toEqual([updated.source_version_ref]);
    expect(row('原版本').textContent).toContain('使用条件已确认');
    expect(row('更新版本').textContent).toContain('暂不采用');
    expect(row('待生效版本').textContent).toContain('本次不纳入发布');
  } finally { await act(async () => f.root.unmount()); }
});

it('大空间可按页采用初次预检后的新增版本，重开发布工作区后仍恢复选择', async () => {
  const f = fixture();
  await authenticate(f.client, 'administrator');
  const publishing = publicationFixture(f.client);
  publishing.sources.push(...Array.from({ length: 1001 }, (_, index) => ({ ...publishing.sources[0],
    source_version_ref: ref(10 + index * 2), version_label: `版本 ${index + 1}` })));
  try {
    await f.render(); await f.click('发布空间版本');
    const newVersion = { ...publishing.sources[0], source_version_ref: ref(59), version_label: '预检后的新版本' };
    publishing.sources.push(newVersion);
    const mode = [...f.host.querySelectorAll<HTMLInputElement>('input[type="radio"]')]
      .find(item => item.parentElement?.textContent?.includes('仅采用明确选中的资料'))!;
    await act(async () => mode.click());
    expect(publishing.saveDraft).not.toHaveBeenCalled();
    await f.click('下一页');
    expect(f.host.textContent).toContain(newVersion.version_label);
    const pageRefs = [...f.host.querySelectorAll<HTMLElement>('.release-source-title small[title]')].map(item => item.title);
    await f.click('本页全部采用');
    await f.click('保存并核对');
    const selected = publishing.saveDraft.mock.calls.at(-1)?.[1].included_version_refs;
    expect(selected).toEqual(pageRefs);
    expect(selected).toContain(newVersion.source_version_ref);
    // 重开时草稿、预检与分页资源分别读取。在草稿保存完成且首页就绪后再翻页。
    await waitForPublicationButton(f.host, '确认并发布');
    await f.click('返回资料'); await f.click('发布空间版本');
    await waitForPublicationButton(f.host, '下一页');
    await f.click('下一页');
    const restored = [...f.host.querySelectorAll('.release-source-row')]
      .filter(row => row.querySelector<HTMLInputElement>('input[type="checkbox"]')?.checked)
      .map(row => row.querySelector('small[title]')?.getAttribute('title'));
    expect(restored).toEqual(selected);
  } finally { await act(async () => f.root.unmount()); }
});

it('版本例外独立读取、保存和移除，调整选择时不重复发送例外正文', async () => {
  const f = fixture();
  await authenticate(f.client, 'administrator');
  const publishing = publicationFixture(f.client);
  const version = publishing.sources[0].source_version_ref;
  const terms = { title: '原始依据', coverage: '资料范围', basis_kind: 'owner_permission' as const,
    evidence_text: '授权依据', rights_holder: null, valid_from: '2020-01-01T00:00:00.000000Z', expires_at: null };
  await f.client.savePublicationDraftException(ref(1), version, { expected_revision: '0', exception_terms: terms });
  try {
    await f.render(); await f.click('发布空间版本');
    await waitForPublicationButton(f.host, '本版本使用例外'); await f.click('本版本使用例外');
    await act(async () => { await vi.waitFor(() => expect(f.host.querySelector('.use-terms-form')).not.toBeNull()); });
    const form = f.host.querySelector<HTMLFormElement>('.use-terms-form')!;
    expect(form.querySelector<HTMLInputElement>('input')?.value).toBe('原始依据');
    await act(async () => { form.requestSubmit(); });
    await act(async () => { await vi.waitFor(() => expect(publishing.saveException).toHaveBeenCalledTimes(2)); });
    expect(publishing.saveException.mock.calls.at(-1)?.[2].exception_terms).toEqual(terms);
    await f.click('本页全部暂不采用');
    await f.click('保存并核对');
    await act(async () => { await vi.waitFor(() => expect(publishing.saveDraft).toHaveBeenCalledTimes(1)); });
    expect(publishing.saveDraft.mock.calls.at(-1)?.[1]).not.toHaveProperty('exceptions');
    await waitForPublicationButton(f.host, '本版本使用例外');
    await f.click('本版本使用例外');
    await f.click('移除使用例外');
    expect(publishing.saveException.mock.calls.at(-1)?.[2].exception_terms).toBeNull();
    expect(f.host.querySelector('.use-terms-form')).toBeNull();
  } finally { await act(async () => f.root.unmount()); }
});

it('读取版本例外失败时可在原工作区重试或取消', async () => {
  const f = fixture();
  await authenticate(f.client, 'administrator');
  publicationFixture(f.client);
  vi.mocked(f.client.publicationDraftException).mockRejectedValueOnce(new Error('读取暂时失败')).mockResolvedValue(null);
  try {
    await f.render(); await f.click('发布空间版本');
    await waitForPublicationButton(f.host, '本版本使用例外'); await f.click('本版本使用例外');
    await act(async () => { await vi.waitFor(() => expect(f.host.textContent).toContain('读取暂时失败')); });
    expect(f.host.textContent).toContain('读取暂时失败');
    await f.click('重新读取例外');
    expect(f.host.querySelector('.use-terms-form')).not.toBeNull();
    await f.click('取消');
    expect(f.host.querySelector('.use-terms-form')).toBeNull();
  } finally { await act(async () => f.root.unmount()); }
});

it('发布草稿在目录和例外暂时不可读时保留输入并暂停读写，明确撤权后清除', async () => {
  const f = fixture(); await authenticate(f.client, '发布编辑者');
  const publishing = publicationFixture(f.client), read = f.catalog.getMockImplementation()!;
  let status = 0;
  f.catalog.mockImplementation((view, query, signal) => {
    if (view === 'space' && status) return Promise.reject(new BusinessWorkbenchApiError('空间暂不可核对', 'UNAVAILABLE', '', status));
    return read(view, query, signal);
  });
  const selected = () => f.host.querySelector<HTMLInputElement>('.release-source-row input[type="checkbox"]')!;
  try {
    await f.render({ route: { page: 'release' } }); await waitForPublicationButton(f.host, '确认并发布');
    await waitForPublicationButton(f.host, '本页全部暂不采用'); await f.click('本页全部暂不采用'); await f.click('本版本使用例外');
    await act(async () => { await vi.waitFor(() => expect(f.host.querySelector('.use-terms-form')).not.toBeNull()); });
    const form = f.host.querySelector<HTMLFormElement>('.use-terms-form')!, input = form.querySelector('input')!;
    await editInput(input, '尚未保存的版本依据');
    status = 503; await act(async () => window.dispatchEvent(new Event('focus')));
    expect(f.host.querySelector('.use-terms-form')).toBe(form);
    expect(input.value).toBe('尚未保存的版本依据'); expect(input.disabled).toBe(true);
    expect(selected().checked).toBe(false); expect(selected().disabled).toBe(true);
    const reads = vi.mocked(f.client.publicationDraft).mock.calls.length;
    await act(async () => window.dispatchEvent(new Event('focus')));
    expect(f.client.publicationDraft).toHaveBeenCalledTimes(reads);
    await f.click('保存并核对'); await f.click('保存草稿');
    expect(publishing.saveDraft).not.toHaveBeenCalled(); expect(publishing.saveException).not.toHaveBeenCalled();
    status = 0;
    vi.mocked(f.client.publicationDraftException).mockRejectedValueOnce(new BusinessWorkbenchApiError('例外暂不可读', 'UNAVAILABLE', '', 503));
    await act(async () => window.dispatchEvent(new Event('focus')));
    await act(async () => { await vi.waitFor(() => expect(f.host.textContent).toContain('例外暂不可读')); });
    expect(f.host.querySelector('.use-terms-form')).toBe(form);
    expect(input.value).toBe('尚未保存的版本依据'); expect(input.disabled).toBe(true);
    await f.click('重新读取例外');
    expect(input.disabled).toBe(false); expect(selected().checked).toBe(false);
    status = 403; await act(async () => window.dispatchEvent(new Event('focus')));
    expect(f.host.querySelector('.space-release-page')).toBeNull();
    status = 0; await act(async () => window.dispatchEvent(new Event('focus')));
    await waitForPublicationButton(f.host, '确认并发布');
    // 发布动作与资料页分别恢复；等待资料行就绪后核对撤权清除了旧选择。
    await act(async () => { await vi.waitFor(() => expect(selected()?.checked).toBe(true)); });
    expect(f.host.querySelector('.use-terms-form')).toBeNull();
    expect(publishing.saveDraft).not.toHaveBeenCalled(); expect(publishing.saveException).not.toHaveBeenCalled();
  } finally { await act(async () => f.root.unmount()); }
});

it('分享草稿跨目录和范围读取故障保留选择，暂停身份目录并在核验恢复后解锁', async () => {
  const f = fixture(); await authenticate(f.client, '分享编辑者');
  let scopeStatus = 0, accessStatus = 0;
  f.catalog.mockImplementation(async view => {
    const status = view === 'space' ? scopeStatus : view === 'source_access' ? accessStatus : 0;
    if (status) throw new BusinessWorkbenchApiError(view === 'space' ? '空间暂不可核对' : '分享范围暂不可读', 'UNAVAILABLE', '', status);
    return catalogFixture(view, { items: view === 'space' || view === 'spaces' ? [spaceFixture({})]
      : view === 'sources' || view === 'source_access' ? [{}] : [] });
  });
  const directory = vi.spyOn(f.client, 'sharingDirectory').mockImplementation(async kind => ({
    items: [{ ref: kind === 'user' ? 'researcher' : 'research', label: kind === 'user' ? '研究员' : '研究部' }], next_after_ref: null
  }));
  const mutation = vi.spyOn(f.client, 'knowledgeMutation');
  try {
    await f.render();
    const menu = f.host.querySelector<HTMLDetailsElement>('.source-catalog .library-menu')!;
    menu.open = true;
    await f.click('分享范围');
    expect(menu.open).toBe(false);
    const panel = f.host.querySelector('[aria-label="资料分享范围"]')!, form = panel.querySelector('form')!, select = form.querySelector('select')!;
    await act(async () => { select.value = 'selected'; select.dispatchEvent(new Event('change', { bubbles: true })); });
    await act(async () => form.querySelector<HTMLInputElement>('input[type="checkbox"]')!.click());
    scopeStatus = 503; await act(async () => window.dispatchEvent(new Event('focus')));
    expect(panel.querySelector('form')).toBe(form); expect(select.value).toBe('selected'); expect(select.disabled).toBe(true);
    expect(form.querySelector<HTMLInputElement>('input[type="checkbox"]')!.checked).toBe(true);
    expect(directory.mock.calls.every(([, , signal]) => signal?.aborted)).toBe(true);
    const reads = directory.mock.calls.length;
    await act(async () => form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true })));
    expect(mutation).not.toHaveBeenCalled();
    scopeStatus = 0; accessStatus = 503;
    await act(async () => window.dispatchEvent(new Event('focus')));
    expect(panel.textContent).toContain('分享范围暂不可读'); expect(panel.querySelector('form')).toBe(form);
    expect(select.disabled).toBe(true); expect(directory).toHaveBeenCalledTimes(reads);
    accessStatus = 0; await f.click('重新读取分享范围');
    expect(select.disabled).toBe(false); expect(select.value).toBe('selected');
    expect(form.querySelector<HTMLInputElement>('input[type="checkbox"]')!.checked).toBe(true);
    expect(directory).toHaveBeenCalledTimes(reads + 2);
    scopeStatus = 403; await act(async () => window.dispatchEvent(new Event('focus')));
    expect(f.host.querySelector('[aria-label="资料分享范围"]')).toBeNull();
    expect(mutation).not.toHaveBeenCalled();
  } finally { await act(async () => f.root.unmount()); }
});

it.each([true, false])('例外保存回执丢失后，只沿用内容与本次提交一致的服务端修订，内容一致=%s', async matched => {
  const f = fixture();
  await authenticate(f.client, 'administrator');
  const publishing = publicationFixture(f.client);
  const version = publishing.sources[0].source_version_ref;
  const terms = { title: '已保存依据', coverage: '资料范围', basis_kind: 'owner_permission' as const,
    evidence_text: '授权依据', rights_holder: null, valid_from: '2020-01-01T00:00:00.000000Z', expires_at: null };
  await f.client.savePublicationDraftException(ref(1), version, { expected_revision: '0', exception_terms: terms });
  const save = publishing.saveException.getMockImplementation()!;
  publishing.saveException.mockImplementationOnce(async (space, source, body) => {
    await save(space, source, matched ? body : { ...body, exception_terms: { ...terms, title: '其他管理员的依据' } });
    throw new TypeError('Failed to fetch');
  });
  try {
    await f.render(); await f.click('发布空间版本');
    await waitForPublicationButton(f.host, '本版本使用例外'); await f.click('本版本使用例外');
    await act(async () => { await vi.waitFor(() => expect(f.host.querySelector('.use-terms-form')).not.toBeNull()); });
    const form = f.host.querySelector<HTMLFormElement>('.use-terms-form')!;
    await act(async () => { form.requestSubmit(); });
    await act(async () => { await vi.waitFor(() => expect(f.host.textContent).toContain('网络连接暂时中断')); });
    await act(async () => { await vi.waitFor(() => expect(vi.mocked(f.client.publicationDraft).mock.calls.length).toBeGreaterThan(1)); });
    await act(async () => { form.requestSubmit(); });
    await act(async () => { await vi.waitFor(() => expect(publishing.saveException).toHaveBeenCalledTimes(3)); });
    expect(publishing.saveException.mock.calls.at(-1)?.[2].expected_revision).toBe(matched ? '2' : '1');
  } finally { await act(async () => f.root.unmount()); }
});

it('发布策略保存响应丢失后恢复已保存设置和确认范围，不沿用旧修订再次提交', async () => {
  const f = fixture();
  await authenticate(f.client, 'administrator');
  const publishing = publicationFixture(f.client);
  const save = publishing.savePolicy.getMockImplementation()!;
  publishing.savePolicy.mockImplementationOnce(async (...args) => {
    await save(...args); throw new TypeError('Failed to fetch');
  });
  try {
    await f.render(); await f.click('发布空间版本');
    await waitForPublicationButton(f.host, '确认并发布');
    const checkbox = () => f.host.querySelector<HTMLInputElement>('[aria-label="空间发布策略"] input')!;
    await act(async () => checkbox().click());
    await act(async () => { await vi.waitFor(() => expect(checkbox().checked).toBe(true)); });
    await waitForPublicationButton(f.host, '确认并构建');
    expect(publishing.savePolicy).toHaveBeenCalledTimes(1);
    await act(async () => checkbox().click());
    expect(publishing.savePolicy.mock.calls.at(-1)?.[1]).toMatchObject({ expected_revision: '1', require_second_confirmation: false });
  } finally { await act(async () => f.root.unmount()); }
});

it.each([
  ['prepared', false], ['superseded', false], ['accepted', true], ['succeeded', true],
] as const)('发布停止提示按启用步骤 %s 的实际受理状态说明不可撤回', async (state, accepted) => {
  const f = fixture();
  await authenticate(f.client, 'administrator');
  const publishing = publicationFixture(f.client);
  await f.client.startPublication(ref(1), { publication_ref: ref(30), draft_revision: '0',
    snapshot_digest: publishing.snapshot().snapshot_digest });
  const run = publishing.current()!;
  publishing.read.mockResolvedValue({ ...run, stop_requested: true,
    phase: state === 'accepted' ? 'stopping' : 'stopped', confirmation_revision: 2, actions: [],
    completed_at: state === 'accepted' ? null : run.accepted_at,
    steps: [{ step_ref: ref(31), kind: 'activate', ordinal: 0, attempt: 1,
      confirmation_revision: state === 'superseded' ? 1 : 2, operation_ref: ref(32),
      request_digest: `sha256:${'d'.repeat(64)}`, state, accepted_at: accepted ? run.accepted_at : null,
      completed_at: state === 'succeeded' ? run.accepted_at : null, failure_code: null }] });
  try {
    await f.render(); await f.click('发布空间版本');
    await act(async () => { await vi.waitFor(() => expect(f.host.querySelector('[aria-label="发布进度"]')).not.toBeNull()); });
    const progress = f.host.querySelector('[aria-label="发布进度"]')!;
    expect(progress.querySelector('.notice')?.textContent?.includes('启用已经受理，停止不能撤回这次启用。')).toBe(accepted);
    if (state === 'superseded') expect(progress.textContent).toContain('范围已重新确认，本步骤未受理');
    if (state === 'prepared') expect(progress.textContent).toContain('等待受理');
  } finally { await act(async () => f.root.unmount()); }
});

it.each([
  ['workspace', 'awaiting_confirmation'], ['workspace', 'blocked'],
  ['center', 'awaiting_confirmation'], ['center', 'blocked'],
] as const)('%s 在 %s 期间继续观察其他管理员推进，仅在发布终态停止读取', async (surface, phase) => {
  const f = fixture();
  await authenticate(f.client, 'administrator');
  const publishing = publicationFixture(f.client, true);
  await f.client.startPublication(ref(1), { publication_ref: ref(30), draft_revision: '0',
    snapshot_digest: publishing.snapshot().snapshot_digest });
  publishing.advance(phase);
  const item = { ...operation(ref(30)), space_ref: ref(1), command_type: 'space.publication.v1' as const,
    label: '空间发布 · 1 份资料', source_refs: [ref(2)], last_progress_at: '2026-10-29T00:00:00Z',
    state: 'accepted' as const, completed_at: null, progress: { ...operation(ref(30)).progress,
      phase: 'waiting_review' as const, needs_refresh: false, next_action: 'review' as const } };
  const currentItem = () => {
    const phase = publishing.current()!.phase;
    return { ...item, state: phase === 'published' ? 'succeeded' as const : item.state,
      completed_at: phase === 'published' ? item.observed_at : null,
      progress: { ...item.progress, phase: phase === 'published' ? 'completed' as const
        : phase === 'activating' ? 'running' as const : phase === 'blocked' ? 'blocked' as const : 'waiting_review' as const,
      needs_refresh: phase === 'activating', next_action: phase === 'published' ? 'none' as const
        : phase === 'activating' ? 'wait' as const : 'review' as const } };
  };
  vi.spyOn(f.client, 'knowledgeOperation').mockImplementation(async () => currentItem());
  const processing = vi.mocked(f.client.processing).mockImplementation(async (_space, bucket) => {
    const current = currentItem();
    const included = bucket === 'active' ? current.progress.needs_refresh
      : bucket === 'attention' ? ['blocked', 'waiting_review'].includes(current.progress.phase) : current.state === 'succeeded';
    return { items: included ? [current] : [], next_after_ref: null, observed_at: current.observed_at };
  });
  vi.useFakeTimers();
  const tick = () => act(async () => { await vi.advanceTimersByTimeAsync(2500); });
  try {
    await f.render();
    await f.click(surface === 'workspace' ? '发布空间版本' : '处理记录');
    await tick();
    if (surface === 'center') {
      await f.click('需要处理'); await tick();
      await act(async () => f.host.querySelector<HTMLButtonElement>('.processing-item-main')!.click());
      await tick();
    }
    const progress = () => f.host.querySelector('[aria-label="发布进度"] h3')?.textContent;
    expect(progress()).toBe(phase === 'blocked' ? '需要处理' : '候选已就绪，等待确认发布');
    // 服务器状态由另一位管理员改变；当前页面不提交动作，也不收到浏览器广播。
    publishing.advance('activating'); await tick();
    expect(progress()).toBe('正在启用空间版本');
    publishing.advance('published'); await tick(); await tick();
    expect(progress()).toBe('已发布');
    if (surface === 'center') {
      expect(f.host.querySelector('[aria-label="处理记录列表"]')?.textContent).toContain('当前没有需要处理的事项');
      await f.click('历史记录'); await tick();
      expect(f.host.querySelector('.processing-item-main')?.textContent).toContain('已发布');
      await act(async () => f.host.querySelector<HTMLButtonElement>('.processing-item-main')!.click());
      await tick();
      expect(progress()).toBe('已发布');
    }
    const reads = publishing.read.mock.calls.length;
    const listReads = processing.mock.calls.length;
    await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
    expect(publishing.read).toHaveBeenCalledTimes(reads);
    if (surface === 'center') expect(processing).toHaveBeenCalledTimes(listReads);
    expect(publishing.action).not.toHaveBeenCalled();
  } finally { await act(async () => f.root.unmount()); vi.useRealTimers(); }
});

it('真实应用壳中上传分析、一次确认发布、关闭后恢复和历史查看保持同一资料上下文', async () => {
  const f = fixture();
  await authenticate(f.client, '发布管理员');
  f.bootstrap.mockResolvedValue({ display_timezone: 'Asia/Shanghai',
    status: 'ready', username: '发布管理员', csrf_header: 'X-Workbench-CSRF', csrf_token: 'test-csrf',
    knowledge_configured: true, knowledge_query_available: false, limited_reasons: [],
    capabilities: { catalog_ref: 'test', summary: '', items: [] }, readiness: { status: 'ready', checks: [] } });
  vi.spyOn(f.client, 'listConversations').mockResolvedValue({ conversations: [], has_more: false, limit: 50 });
  vi.spyOn(f.client, 'tasks').mockResolvedValue({ items: [] });
  const publishing = publicationFixture(f.client);
  let request: UploadRequest | undefined, analyzed = false;
  const published = () => publishing.current()?.phase === 'published';
  const upload = (state: UploadView['state']): UploadView => ({ state, space_ref: ref(1), upload_ref: ref(50),
    operation_ref: request!.operation_ref, filename: request!.filename, size_bytes: request!.size_bytes,
    expected_access_revision: request!.expected_access_revision, revision: 1, failure_code: null,
    content_digest: null, expires_at: '2100-01-01T00:00:00Z' });
  const create = vi.spyOn(f.client, 'createUpload').mockImplementation(async (_space, body) => {
    request = body; return upload('awaiting_content');
  });
  const transfer = deferred<UploadView>();
  const receive = vi.spyOn(f.client, 'receiveUpload').mockImplementation(async (_reference, file, options) => {
    options?.onProgress?.({ loadedBytes: file.size / 2, totalBytes: file.size, sent: false });
    return transfer.promise;
  });
  vi.spyOn(f.client, 'upload').mockImplementation(async () => ({ ...upload('accepted'), request: request! }));
  vi.spyOn(f.client, 'uploads').mockImplementation(async () => ({ items: request ? [upload('accepted')] : [], next_after_ref: null }));
  vi.spyOn(f.client, 'knowledgeOperation').mockImplementation(async reference => ({ ...operation(reference),
    command_type: reference === publishing.current()?.publication_ref ? 'space.publication.v1' : 'import_package.accept.v1',
    state: analyzed ? 'succeeded' : 'accepted', completed_at: analyzed ? operation(reference).completed_at : null,
    progress: { ...operation(reference).progress, phase: analyzed ? 'completed' : 'running', needs_refresh: !analyzed,
      next_action: analyzed ? 'none' : 'wait' } }));
  const processing = vi.mocked(f.client.processing).mockImplementation(async (_space, bucket) => {
    const run = publishing.current();
    const importItem = request ? [{ ...operation(request.operation_ref), command_type: 'import_package.accept.v1' as const,
      label: '完整旅程.pdf', source_refs: [ref(2)], last_progress_at: '2026-10-29T00:00:01Z', space_ref: ref(1),
      state: analyzed ? 'succeeded' as const : 'accepted' as const, progress: {
        ...operation(request.operation_ref).progress, phase: analyzed ? 'completed' as const : 'running' as const,
        needs_refresh: !analyzed, next_action: analyzed ? 'none' as const : 'wait' as const } }] : [];
    const publicationItem = run ? [{ ...operation(run.publication_ref), command_type: 'space.publication.v1' as const,
      label: '空间发布 · 1 份资料', source_refs: [ref(2)], last_progress_at: `${run.revision}`, space_ref: ref(1),
      state: published() ? 'succeeded' as const : 'accepted' as const, progress: {
        ...operation(run.publication_ref).progress, phase: published() ? 'completed' as const : 'running' as const,
        needs_refresh: !published(), next_action: published() ? 'none' as const : 'wait' as const } }] : [];
    return { items: [...importItem, ...publicationItem].filter(item => bucket === 'history'
      ? item.state === 'succeeded' : bucket === 'active' && item.state === 'accepted'),
    next_after_ref: null, observed_at: '2026-10-29T00:00:00Z' };
  });
  f.catalog.mockImplementation(async (view, query) => catalogFixture(view,
    view === 'spaces' || view === 'space' ? { items: [spaceFixture({ space_ref: query?.space_ref ?? ref(1),
      active_knowledge_version_ref: published() ? ref(40) : null })] }
      : { items: analyzed && ['sources', 'source', 'source_versions', 'analysis'].includes(view)
        ? [{ source_label: '完整旅程.pdf', rights_state: published() ? 'confirmed' : 'pending_confirmation' }] : [] }));
  const members = vi.mocked(f.client.activeSources).mockImplementation(async () => ({ space_ref: ref(1),
    active_knowledge_version_ref: published() ? ref(40) : null, observed_at: '2026-10-29T00:00:00Z',
    sources: published() ? [{ source_ref: ref(2), source_version_ref: ref(3), rights_valid: true }] : [], selected_sources: [] }));
  window.history.replaceState(null, '', `#/materials?space_ref=${ref(1)}`);
  const render = () => act(async () => f.root.render(<WorkbenchShell client={f.client} accountControls={null} />));
  vi.useFakeTimers();
  const tick = () => act(async () => { await vi.advanceTimersByTimeAsync(2500); });
  try {
    await render(); await act(() => vi.dynamicImportSettled()); await f.click('上传资料');
    const file = new File(['合成 PDF 字节'], '完整旅程.pdf', { type: 'application/pdf' });
    await act(async () => {
      const input = f.host.querySelector<HTMLInputElement>('input[type="file"]')!;
      Object.defineProperty(input, 'files', { configurable: true, value: [file] });
      input.dispatchEvent(new Event('change', { bubbles: true }));
    });
    await act(async () => f.host.querySelector('form.upload-form, .upload-form form')!
      .dispatchEvent(new Event('submit', { bubbles: true, cancelable: true })));
    expect(f.host.querySelector('progress')?.value).toBe(50);
    await act(async () => transfer.resolve(upload('accepted')));
    await tick();
    expect(f.host.querySelectorAll('.upload-card')).toHaveLength(1);
    expect(f.host.querySelector('.upload-card')?.textContent).toContain('分析');
    analyzed = true; await tick(); await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(f.host.querySelector('.upload-card .upload-state')?.textContent).toContain('资料已保存');
    await act(async () => { await vi.advanceTimersByTimeAsync(4_999); });
    expect(f.host.querySelectorAll('.upload-card')).toHaveLength(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(f.host.querySelector('.upload-card')).toBeNull();
    await f.click('发布空间版本'); await tick(); await f.click('确认并发布');
    expect(publishing.start).toHaveBeenCalledTimes(1);
    expect(new URLSearchParams(window.location.hash.split('?')[1]).get('publication_ref')).toBe(publishing.current()!.publication_ref);
    expect(f.host.textContent).toContain('正在确认使用条件');
    publishing.advance('building'); await tick();
    expect(f.host.textContent).toContain('正在构建与核验');
    const currentUrl = window.location.hash;
    await act(async () => f.root.render(<div />));
    await render(); await tick();
    expect(window.location.hash).toBe(currentUrl);
    expect(f.host.textContent).toContain('正在构建与核验');
    const beforeMembers = members.mock.calls.length;
    publishing.advance('published'); await tick(); await tick();
    expect(f.host.querySelector('[aria-label="发布进度"]')?.textContent).toContain('已发布');
    await act(async () => [...f.host.querySelectorAll<HTMLButtonElement>('.space-release-page button')]
      .find(button => button.textContent === '返回资料')!.click());
    expect(members.mock.calls.length).toBeGreaterThan(beforeMembers);
    expect((await members.mock.results.at(-1)!.value).active_knowledge_version_ref).toBe(ref(40));
    await f.click('处理记录'); await f.click('历史记录');
    expect(f.host.querySelector('.file-processing-center')?.textContent).toContain('完整旅程.pdf');
    expect(f.host.querySelector('.file-processing-center')?.textContent).toContain('空间发布 · 1 份资料');
    expect(window.location.hash).toContain('#/processing?');
    expect(window.location.hash).toContain('bucket=history');
    expect(f.host.textContent).not.toContain('查看最近受理的操作');
    expect(create).toHaveBeenCalledTimes(1); expect(receive).toHaveBeenCalledTimes(1);
    expect(publishing.start).toHaveBeenCalledTimes(1); expect(publishing.action).not.toHaveBeenCalled();
    expect(processing.mock.calls.some(([, bucket]) => bucket === 'history')).toBe(true);
  } finally { await act(async () => f.root.unmount()); vi.useRealTimers(); window.history.replaceState(null, '', '/'); }
});

function usageRoute(page: 'use-conditions' | 'build', spaceRef = ref(1), sourceRef = ref(2)): KnowledgeRoute {
  const document = { spaceRef, sourceRef, label: '当前资料' };
  return page === 'build' ? { page: 'document', document, section: 'build' } : { page, source: document };
}

function usageFixture(page: 'use-conditions' | 'build', count: number,
  audienceKind: 'organization_private' | 'platform_public' = 'organization_private') {
  const value = fixture();
  let accessRevision = 2, ruleRevision = 1, pendingAccessRevision: string | null = null;
  let pending = Array.from({ length: count }, (_, index) => ({
    source_ref: ref(2), source_version_ref: ref(100 + index), ref: ref(100 + index),
    source_label: '本轮资料', version_label: `本轮版本 ${index + 1}`
  })).reverse();
  value.catalog.mockImplementation(async (view, query) => {
    if (view === 'space' || view === 'spaces') return catalogFixture(view, { items: [spaceFixture({
      space_ref: query?.space_ref ?? ref(1), access_revision: String(accessRevision), usage_rule_revision: String(ruleRevision),
      audience_kind: audienceKind, organization_context_ref: audienceKind === 'platform_public' ? null : 'fixture-organization',
      pending_access_revision: pendingAccessRevision,
      usage_rule: audienceKind === 'platform_public' ? null : { operation_ref: ref(30), confirmed_at: '2026-01-01T00:00:00Z',
        operator_identity_source: 'workbench', operator_ref: '资料管理员', terms: {
          title: '内部资料参考', coverage: '本组织编写的资料', basis_kind: 'owner_permission',
          evidence_text: '已保存的内部研究使用授权', rights_holder: null,
          valid_from: '2020-01-01T00:00:00.000000Z', expires_at: '2100-01-01T00:00:00.000000Z'
        } }
    })] });
    if (view === 'pending_use') {
      const start = query?.after_ref ? pending.findIndex(item => item.ref === query.after_ref) + 1 : 0;
      const items = pending.slice(start, start + 50);
      return catalogFixture(view, { items, next_after_ref: pending.length > start + 50 ? items.at(-1)!.ref : null });
    }
    return catalogFixture(view, { items: view === 'source' ? [{ source_ref: query?.subject_ref ?? ref(2) }] : [] });
  });
  const prepare = vi.spyOn(value.client, 'prepareKnowledgeBuild').mockResolvedValue({
    space_ref: ref(1), source_ref: page === 'build' ? ref(2) : null,
    build_scope: page === 'build' ? 'document' : 'space', expected_access_revision: '4', active_knowledge_version_ref: null,
    source_governance_review: [{ source_version_ref: ref(100), conflict_group_ref: null }], prior_conflict_groups: {},
    counts: { new: 1, updated: 0, kept: 0, removed: 0, pending: 0 }, changes: [], next_after_ref: null
  } satisfies BuildPreparation);
  const complete = (body: object) => {
    const confirmation = body as Extract<KnowledgeMutation, { name: 'businessWorkbenchKnowledgeConfirmUse' }>['body'];
    const selected = new Set(confirmation.confirmations.map(item => item.source_version_ref));
    pending = pending.filter(item => !selected.has(item.ref)); accessRevision += 1;
  };
  return { ...value, prepare, complete, route: usageRoute(page),
    setPendingAccess: (revision: string | null) => { pendingAccessRevision = revision; },
    advanceAccess: () => { accessRevision += 1; }, setRuleRevision: (revision: number) => { ruleRevision = revision; },
    result: (reference: string): KnowledgeOperation => ({ ...operation(reference), command_type: 'source.rights.confirm.v1' }),
    action: page === 'build' ? '准备构建' : '应用使用规则' };
}

it.each(['use-conditions', 'build'] as const)('%s 暂时失去目录时保留用途编辑，恢复后可继续且不带入其他归属', async page => {
  const f = usageFixture(page, 1), read = f.catalog.getMockImplementation()!;
  await authenticate(f.client, '用途编辑者');
  let unavailable = false;
  f.catalog.mockImplementation((view, query, signal) => view === 'space' && unavailable
    ? Promise.reject(new BusinessWorkbenchApiError('空间暂不可核对', 'UNAVAILABLE', '', 503)) : read(view, query, signal));
  const mutation = vi.spyOn(f.client, 'knowledgeMutation');
  try {
    await f.render({ route: f.route });
    const choice = () => f.host.querySelector<HTMLInputElement>('.usage-choice input');
    await act(async () => choice()!.click()); await f.click('修改空间规则');
    const form = f.host.querySelector<HTMLFormElement>('.use-terms-form')!, input = form.querySelector('input')!;
    await editInput(input, '未保存的本地规则');
    unavailable = true; await act(async () => window.dispatchEvent(new Event('focus')));
    expect(f.host.querySelector('.use-terms-form')).toBe(form); expect(input.value).toBe('未保存的本地规则');
    expect(input.disabled).toBe(true); expect(choice()?.checked).toBe(false);
    await act(async () => form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true })));
    expect(mutation).not.toHaveBeenCalled();
    const reads = f.catalog.mock.calls.filter(([view]) => view === 'pending_use').length;
    await act(async () => window.dispatchEvent(new Event('focus')));
    expect(f.catalog.mock.calls.filter(([view]) => view === 'pending_use')).toHaveLength(reads);
    unavailable = false; await act(async () => window.dispatchEvent(new Event('focus')));
    expect(f.host.querySelector('.use-terms-form')).toBe(form); expect(input.value).toBe('未保存的本地规则');
    expect(input.disabled).toBe(false); expect(choice()?.checked).toBe(false);
    if (page === 'build') await f.render({ route: usageRoute(page, ref(5)), selectedSpace: ref(5) });
    else { f.client.clearSession(); await authenticate(f.client, '另一个用途编辑者'); await f.render({ route: f.route }); }
    expect(f.host.querySelector('.use-terms-form')).toBeNull(); expect(choice()?.checked).not.toBe(false);
  } finally { await act(async () => f.root.unmount()); }
});

it('用途批次在空间核验失败后停止续发，原批回执保留并可核对剩余版本', async () => {
  const f = usageFixture('use-conditions', 51), read = f.catalog.getMockImplementation()!, receipt = deferred<KnowledgeOperation>();
  let unavailable = false;
  f.catalog.mockImplementation((view, query, signal) => view === 'space' && unavailable
    ? Promise.reject(new BusinessWorkbenchApiError('空间暂不可核对', 'UNAVAILABLE', '', 503)) : read(view, query, signal));
  const mutation = vi.spyOn(f.client, 'knowledgeMutation').mockImplementation(async (_name, _parameters, body) => {
    f.complete(body); return mutation.mock.calls.length === 1 ? receipt.promise : f.result(body.operation_ref);
  });
  const lookup = vi.spyOn(f.client, 'knowledgeOperation').mockImplementation(async reference => f.result(reference));
  try {
    await f.render({ route: f.route }); await f.click('应用使用规则'); expect(mutation).toHaveBeenCalledTimes(1);
    const first = mutation.mock.calls[0][2];
    unavailable = true; await act(async () => window.dispatchEvent(new Event('focus')));
    await act(async () => receipt.resolve(f.result(first.operation_ref)));
    expect(mutation).toHaveBeenCalledTimes(1);
    expect(f.host.textContent).not.toContain('正在按批次应用使用规则');
    expect(f.host.textContent).toContain('查看处理详情');
    unavailable = false; await act(async () => window.dispatchEvent(new Event('focus')));
    await f.click('应用使用规则');
    expect(lookup).toHaveBeenCalledWith(first.operation_ref, expect.any(AbortSignal));
    expect(mutation).toHaveBeenCalledTimes(2);
    expect(mutation.mock.calls[1][2]).toMatchObject({ confirmations: [{ source_version_ref: ref(150), exception_terms: null }] });
    expect(f.host.textContent).not.toContain('正在按批次应用使用规则');
  } finally { await act(async () => f.root.unmount()); }
});

it('空间规则保存准备跨越目录故障后不沿用旧授权，恢复后保留输入可重试', async () => {
  const f = usageFixture('use-conditions', 0), read = f.catalog.getMockImplementation()!;
  await authenticate(f.client, '空间规则编辑者');
  const publishing = publicationFixture(f.client);
  const actual = await vi.importActual<typeof import('../shared/projectTimeInput')>('../shared/projectTimeInput');
  const module = deferred<typeof actual>();
  vi.doMock('../shared/projectTimeInput', () => module.promise);
  const acceptedRefresh = deferred<void>();
  let unavailable = false, holdAcceptedRefresh = false;
  f.catalog.mockImplementation((view, query, signal) => view === 'space' && unavailable
    ? Promise.reject(new BusinessWorkbenchApiError('空间暂不可核对', 'UNAVAILABLE', '', 503))
    : view === 'spaces' && holdAcceptedRefresh ? acceptedRefresh.promise.then(() => read(view, query, signal))
      : read(view, query, signal));
  const mutation = vi.spyOn(f.client, 'knowledgeMutation').mockImplementation(async (_name, _parameters, body) => ({
    ...operation(body.operation_ref), command_type: 'space.usage_rule.set.v1'
  }));
  try {
    await f.render({ route: { page: 'release' } }); await waitForPublicationButton(f.host, '编辑空间使用规则');
    await f.click('编辑空间使用规则');
    const form = f.host.querySelector<HTMLFormElement>('.use-terms-form')!;
    await editInput(form.querySelector('input')!, '待保存规则');
    await act(async () => form.requestSubmit()); expect(mutation).not.toHaveBeenCalled();
    unavailable = true; await act(async () => window.dispatchEvent(new Event('focus')));
    await act(async () => module.resolve(actual));
    expect(mutation).not.toHaveBeenCalled(); expect(f.host.querySelector('.use-terms-form')).toBe(form);
    unavailable = false; await act(async () => window.dispatchEvent(new Event('focus')));
    const preflightReads = publishing.preflight.mock.calls.length;
    // 受理回执先刷新预检，空间目录稍后返回；组件结束保存时不得再次读取同一预检。
    holdAcceptedRefresh = true;
    await act(async () => form.requestSubmit());
    expect(mutation).toHaveBeenCalledTimes(1);
    expect(mutation.mock.calls[0][2]).toMatchObject({ terms: { title: '待保存规则' } });
    await act(async () => { await vi.waitFor(() => expect(publishing.preflight.mock.calls.length - preflightReads).toBe(1)); });
    expect(f.host.querySelector('.use-terms-form')).toBe(form);
    await act(async () => acceptedRefresh.resolve());
    await act(async () => { await vi.waitFor(() => expect(f.host.querySelector('.use-terms-form')).toBeNull()); });
    expect(publishing.preflight.mock.calls.length - preflightReads).toBe(1);
  } finally { vi.doUnmock('../shared/projectTimeInput'); await act(async () => f.root.unmount()); }
});

it.each(['document', 'space'] as const)('公共 %s 构建沿用上传依据，直接准备并显式提交构建', async scope => {
  const f = usageFixture('build', 0, 'platform_public');
  await authenticate(f.client, '公共空间管理员');
  const publishing = publicationFixture(f.client);
  if (scope === 'space') f.prepare.mockResolvedValue({
    space_ref: ref(1), source_ref: null, build_scope: 'space', expected_access_revision: '2',
    active_knowledge_version_ref: null, source_governance_review: [{ source_version_ref: ref(100), conflict_group_ref: null }],
    prior_conflict_groups: {}, counts: { new: 1, updated: 0, kept: 0, removed: 0, pending: 0 }, changes: [], next_after_ref: null
  });
  const mutation = vi.spyOn(f.client, 'knowledgeMutation').mockImplementation(async (_name, _parameters, body) => ({
    ...operation(body.operation_ref), command_type: 'knowledge_version.build.v1'
  }));
  try {
    await f.render({ route: scope === 'space' ? { page: 'sources' } : f.route });
    if (scope === 'space') {
      await f.click('发布空间版本');
      await act(async () => { await vi.waitFor(() => expect([...f.host.querySelectorAll<HTMLButtonElement>('button')]
        .find(item => item.textContent === '确认并发布')!.disabled).toBe(false)); });
      expect(f.host.textContent).not.toContain('编辑空间使用规则');
      await f.click('确认并发布');
      expect(publishing.start).toHaveBeenCalledTimes(1);
      expect(mutation).not.toHaveBeenCalled(); expect(f.prepare).not.toHaveBeenCalled();
      expect(f.catalog.mock.calls.some(([view]) => view === 'pending_use')).toBe(false);
      return;
    }
    expect([...f.host.querySelectorAll('button')].some(button => button.textContent === '使用条件')).toBe(false);
    expect(f.host.textContent).toContain('构建和发布沿用上传记录中的使用条件');
    expect(f.host.textContent).not.toContain('设置空间规则');
    expect(f.host.textContent).not.toContain('包含成员私密资料');
    expect(f.catalog.mock.calls.some(([view]) => view === 'pending_use')).toBe(false);
    await f.click('准备构建');
    expect(f.prepare).toHaveBeenCalledWith(ref(1), ref(2));
    expect(mutation).not.toHaveBeenCalled();
    await f.click('确认资料并构建索引');
    expect(mutation).toHaveBeenCalledTimes(1);
    expect(mutation.mock.calls[0][0]).toBe('businessWorkbenchKnowledgeBuild');
    expect(mutation.mock.calls[0][2]).toMatchObject({ build_scope: scope,
      source_governance_review: [{ source_version_ref: ref(100), conflict_group_ref: null }] });
    expect(f.catalog.mock.calls.some(([view]) => view === 'pending_use')).toBe(false);
  } finally { await act(async () => f.root.unmount()); }
});

it('公共旧用途路由只展示现有使用条件，切回组织空间不沿用公共构建摘要', async () => {
  const f = usageFixture('build', 1);
  const originalCatalog = f.catalog.getMockImplementation()!;
  f.catalog.mockImplementation(async (view, query, signal) => {
    if ((view === 'space' || view === 'spaces') && query?.space_ref !== ref(5)) {
      return catalogFixture(view, { items: [spaceFixture({ audience_kind: 'platform_public',
        organization_context_ref: null })] });
    }
    return originalCatalog(view, query, signal);
  });
  const mutation = vi.spyOn(f.client, 'knowledgeMutation');
  try {
    await f.render({ route: usageRoute('use-conditions') });
    expect(f.host.textContent).toContain('公共资料使用条件');
    expect(f.host.querySelector('form')).toBeNull();
    expect(f.catalog.mock.calls.some(([view]) => view === 'pending_use')).toBe(false);
    await f.render({ route: f.route }); await f.click('准备构建');
    expect(f.host.textContent).toContain('请由平台管理员完成空间发布');
    expect(f.host.textContent).not.toContain('请由组织管理员完成空间发布');
    expect(f.host.textContent).toContain('确认资料并构建索引');
    await f.render({ route: usageRoute('build', ref(5)), selectedSpace: ref(5) });
    expect(f.host.textContent).not.toContain('确认资料并构建索引');
    expect(f.host.textContent).toContain('空间默认规则');
    expect(f.host.textContent).toContain('本轮版本 1');
    expect(f.catalog).toHaveBeenCalledWith('pending_use', { space_ref: ref(5), subject_ref: ref(2), after_ref: undefined },
      expect.any(AbortSignal));
    expect(mutation).not.toHaveBeenCalled();
  } finally { await act(async () => f.root.unmount()); }
});

it.each(['organization_private', 'platform_public'] as const)('%s 上传只提交该受众所需的使用依据', async audience => {
  const f = fixture();
  await authenticate(f.client, '上传资料管理员');
  f.catalog.mockImplementation(async (view, query) => catalogFixture(view,
    view === 'space' || view === 'spaces' ? { items: [spaceFixture({ space_ref: query?.space_ref ?? ref(1),
      audience_kind: audience, organization_context_ref: audience === 'platform_public' ? null : 'fixture-organization' })] }
      : { items: [] }));
  let request!: UploadRequest;
  const view = (state: UploadView['state']): UploadView => ({ state, space_ref: ref(1), upload_ref: ref(50),
    operation_ref: request.operation_ref, filename: request.filename, size_bytes: request.size_bytes,
    expected_access_revision: request.expected_access_revision, revision: 1, failure_code: null,
    content_digest: null, expires_at: '2100-01-01T00:00:00Z' });
  const create = vi.spyOn(f.client, 'createUpload').mockImplementation(async (_space, body) => {
    request = body; return view('awaiting_content');
  });
  const receive = vi.spyOn(f.client, 'receiveUpload').mockImplementation(async () => view('accepted'));
  try {
    await f.render(); await f.click('上传资料');
    const label = f.host.querySelector('.upload-submit-bar #upload-visibility');
    expect(label?.textContent).toBe(audience === 'platform_public'
      ? '存入文件库 · 平台公共 · 平台已认证成员可见，须提供公开使用依据'
      : '存入文件库 · 组织私有 · 仅本人和管理员可见');
    expect(f.host.querySelector('.upload-submit-bar [type="submit"]')?.getAttribute('aria-describedby')).toBe(label?.id);
    expect(f.host.querySelector('.upload-permissions')?.hasAttribute('open')).toBe(false);
    const file = new File(['合成资料正文'], '合成资料.pdf', { type: 'application/pdf' });
    await act(async () => {
      const input = f.host.querySelector<HTMLInputElement>('input[type="file"]')!;
      Object.defineProperty(input, 'files', { configurable: true, value: [file] });
      input.dispatchEvent(new Event('change', { bubbles: true }));
    });
    const form = f.host.querySelector<HTMLFormElement>('.upload-form form')!;
    const submit = async () => act(async () => {
      form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
      await vi.dynamicImportSettled();
    });
    if (audience === 'platform_public') {
      expect(f.host.textContent).toContain('内容负责人');
      expect(f.host.textContent).not.toContain('内容权利人');
      expect(f.host.textContent).not.toContain('若上传时空间规则已开启自动发布');
      expect(f.host.textContent).not.toContain('按空间默认规则准备发布');
      await submit(); expect(create).not.toHaveBeenCalled();
      expect(f.host.textContent).toContain('请明确确认平台公开分享许可');
      const fields = { evidence_digest: `sha256:${'a'.repeat(64)}`, evidence_location: 'fixture:公开条款',
        provider_ref: '合成资料提供方', content_owner_ref: '合成资料负责人',
        rights_valid_from: '2020-01-01T00:00', rights_expires_at: '2100-01-01T00:00' };
      for (const [name, value] of Object.entries(fields)) form.querySelector<HTMLInputElement>(`input[name="${name}"]`)!.value = value;
      form.querySelector<HTMLInputElement>('input[name="platform_sharing_confirmed"]')!.checked = true;
    } else {
      expect(f.host.textContent).toContain('若上传时空间规则已开启自动发布');
      expect(form.querySelector('fieldset')).toBeNull();
    }
    await submit();
    expect(create).toHaveBeenCalledTimes(1); expect(receive).toHaveBeenCalledWith(ref(50), file, expect.objectContaining({ signal: expect.any(AbortSignal) }));
    if (audience === 'platform_public') expect(request.public_rights).toMatchObject({
      content_owner_ref: '合成资料负责人', evidence_digest: `sha256:${'a'.repeat(64)}`, platform_sharing_confirmed: true
    });
    else expect(request).not.toHaveProperty('public_rights');
    expect(f.host.querySelector('.upload-card')).not.toBeNull();
  } finally { await act(async () => f.root.unmount()); }
});

it.each(['use-conditions', 'build'] as const)('%s 隐藏再显示时卸载旧用途读取，迟到版本不能替换新列表', async page => {
  const f = usageFixture(page, 1), previous = deferred<CatalogPage<'pending_use'>>();
  const originalCatalog = f.catalog.getMockImplementation()!;
  let first = true;
  f.catalog.mockImplementation(async (view, query, signal) => {
    if (view === 'pending_use' && first) { first = false; return previous.promise as Promise<CatalogPage<typeof view>>; }
    return originalCatalog(view, query, signal);
  });
  const mutation = vi.spyOn(f.client, 'knowledgeMutation');
  try {
    await f.render({ route: f.route });
    const signal = f.catalog.mock.calls.find(([view]) => view === 'pending_use')![2];
    await f.render({ route: f.route, visible: false });
    expect(f.host.textContent).not.toContain('空间默认规则');
    expect(signal?.aborted).toBe(true);
    await f.render({ route: f.route });
    expect(f.host.textContent).toContain('本轮版本 1');
    await act(async () => previous.resolve(catalogFixture('pending_use', { items: [{
      source_version_ref: ref(500), ref: ref(500), source_label: '迟到旧用途资料'
    }] })));
    expect(f.host.textContent).toContain('本轮版本 1');
    expect(f.host.textContent).not.toContain('迟到旧用途资料');
    expect(mutation).not.toHaveBeenCalled(); expect(f.prepare).not.toHaveBeenCalled();
  } finally { await act(async () => f.root.unmount()); }
});

it.each([
  { page: 'use-conditions' as const, stage: 'submit' }, { page: 'use-conditions' as const, stage: 'status' },
  { page: 'build' as const, stage: 'submit' }, { page: 'build' as const, stage: 'status' }
])('$page 在首批 $stage 等待中隐藏再显示，保留原回执并停止未发批次', async ({ page, stage }) => {
  const f = usageFixture(page, 51), delayed = deferred<KnowledgeOperation>();
  await authenticate(f.client, '用途确认账户');
  const mutation = vi.spyOn(f.client, 'knowledgeMutation').mockImplementation(async (_name, _parameters, body) => {
    if (stage === 'submit' && mutation.mock.calls.length === 1) return delayed.promise;
    f.complete(body); return f.result(body.operation_ref);
  });
  const status = vi.spyOn(f.client, 'knowledgeOperation').mockImplementation(async reference => f.result(reference));
  if (stage === 'status') status.mockReturnValueOnce(delayed.promise);
  try {
    await f.render({ route: f.route }); await f.click(f.action);
    expect(mutation).toHaveBeenCalledTimes(1);
    const firstBody = mutation.mock.calls[0][2], reference = firstBody.operation_ref;
    const statusSignal = status.mock.calls[0]?.[1];
    await f.render({ route: f.route, visible: false });
    expect(f.host.textContent).not.toContain('空间默认规则');
    if (stage === 'status') expect(statusSignal?.aborted).toBe(true);
    await f.render({ route: f.route });
    await act(async () => {
      if (stage === 'submit') f.complete(firstBody);
      delayed.resolve(f.result(reference));
    });
    expect(mutation).toHaveBeenCalledTimes(1); expect(f.prepare).not.toHaveBeenCalled();
    expect(f.host.textContent).not.toContain(reference);
    expect(f.host.textContent).not.toContain('查看最近受理的操作');
    const saved = [...Array(sessionStorage.length)].map((_, index) => sessionStorage.getItem(sessionStorage.key(index)!)).join('');
    expect(saved).toContain(reference);
    await f.click(f.action);
    expect(mutation).toHaveBeenCalledTimes(2);
    expect(mutation.mock.calls[1][2]).toMatchObject({ confirmations: [{ source_version_ref: ref(150), exception_terms: null }] });
    expect(mutation.mock.calls.filter(([, , body]) => body.operation_ref === reference)).toHaveLength(1);
    expect(f.prepare).toHaveBeenCalledTimes(page === 'build' ? 1 : 0);
  } finally { await act(async () => f.root.unmount()); }
});

it.each(['source', 'space'] as const)('用途目录切换 %s 后，旧范围迟到响应不恢复旧资料', async target => {
  const f = usageFixture('use-conditions', 1), previous = deferred<CatalogPage<'pending_use'>>();
  const originalCatalog = f.catalog.getMockImplementation()!;
  let first = true;
  f.catalog.mockImplementation(async (view, query, signal) => {
    if (view === 'pending_use') {
      if (first) { first = false; return previous.promise as Promise<CatalogPage<typeof view>>; }
      return catalogFixture(view, { items: [{ source_ref: query?.subject_ref, source_version_ref: ref(501), ref: ref(501),
        source_label: '新范围待处理资料' }] });
    }
    return originalCatalog(view, query, signal);
  });
  try {
    await f.render({ route: f.route });
    const signal = f.catalog.mock.calls.find(([view]) => view === 'pending_use')![2];
    const nextSpace = target === 'space' ? ref(5) : ref(1);
    await f.render({ route: usageRoute('use-conditions', nextSpace, ref(6)), selectedSpace: nextSpace });
    expect(signal?.aborted).toBe(true);
    await act(async () => previous.resolve(catalogFixture('pending_use', { items: [{ source_label: '旧范围待处理资料' }] })));
    expect(f.host.textContent).toContain('新范围待处理资料');
    expect(f.host.textContent).not.toContain('旧范围待处理资料');
  } finally { await act(async () => f.root.unmount()); }
});

it('最近保存空间规则的回执读取失败，不阻止无需新确认的构建准备', async () => {
  const f = usageFixture('build', 0);
  const mutation = vi.spyOn(f.client, 'knowledgeMutation').mockImplementation(async (_name, _parameters, body) => ({
    ...operation(body.operation_ref), command_type: 'space.usage_rule.set.v1'
  }));
  const lookup = vi.spyOn(f.client, 'knowledgeOperation').mockRejectedValue(
    new BusinessWorkbenchApiError('历史操作暂不可读', 'TEMP_UNAVAILABLE', '', 503));
  try {
    await f.render({ route: f.route });
    await f.click('修改空间规则');
    await act(async () => {
      f.host.querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
      await vi.dynamicImportSettled();
    });
    expect(mutation).toHaveBeenCalledTimes(1);
    expect(f.host.textContent).not.toContain(mutation.mock.calls[0][2].operation_ref);
    await f.click('准备构建');
    expect(f.prepare).toHaveBeenCalledTimes(1);
    expect(lookup).toHaveBeenCalledWith(mutation.mock.calls[0][2].operation_ref, expect.any(AbortSignal));
  } finally { await act(async () => f.root.unmount()); }
});

it('第二批遇到访问修订冲突后，只按当前修订确认尚未完成的版本', async () => {
  const f = usageFixture('build', 51);
  let rejectedRef = '';
  const mutation = vi.spyOn(f.client, 'knowledgeMutation').mockImplementation(async (_name, _parameters, body) => {
    if (mutation.mock.calls.length === 2) {
      rejectedRef = body.operation_ref; f.advanceAccess();
      throw new BusinessWorkbenchApiError('访问修订已改变', 'access_revision_conflict', '', 409);
    }
    f.complete(body); return f.result(body.operation_ref);
  });
  const lookup = vi.spyOn(f.client, 'knowledgeOperation').mockImplementation(async reference => {
    if (reference === rejectedRef) throw new BusinessWorkbenchApiError('该操作未受理', 'missing', '', 404);
    return f.result(reference);
  });
  try {
    await f.render({ route: f.route }); await f.click('准备构建');
    expect(mutation).toHaveBeenCalledTimes(2); expect(f.prepare).not.toHaveBeenCalled();
    expect(f.host.textContent).toContain('访问修订已改变');
    const rejected = mutation.mock.calls[1][2];
    expect(rejected).toMatchObject({ expected_access_revision: '3',
      confirmations: [{ source_version_ref: ref(150), exception_terms: null }] });
    await f.click('准备构建');
    expect(lookup.mock.calls.some(([reference]) => reference === rejectedRef)).toBe(false);
    expect(mutation).toHaveBeenCalledTimes(3);
    expect(mutation.mock.calls[2][2]).toMatchObject({ expected_access_revision: '4',
      confirmations: [{ source_version_ref: ref(150), exception_terms: null }] });
    expect(mutation.mock.calls[2][2].operation_ref).not.toBe(rejectedRef);
    expect(f.prepare).toHaveBeenCalledTimes(1);
  } finally { await act(async () => f.root.unmount()); }
});

it.each(['query', 'resend', 'rejected'] as const)('第二批连接中断后通过 %s 对账，只恢复原请求且不重复首批', async mode => {
  const f = usageFixture('build', 51);
  await authenticate(f.client, `批次恢复-${mode}`);
  let uncertainRef = '', accepted = false;
  const mutation = vi.spyOn(f.client, 'knowledgeMutation').mockImplementation(async (_name, _parameters, body) => {
    if (mutation.mock.calls.length === 2) {
      uncertainRef = body.operation_ref;
      if (mode === 'query') { f.complete(body); accepted = true; }
      throw new Error('确认连接中断');
    }
    if (mode === 'rejected' && mutation.mock.calls.length === 3) {
      f.advanceAccess();
      throw new BusinessWorkbenchApiError('访问修订已改变', 'access_revision_conflict', '', 409);
    }
    f.complete(body);
    if (body.operation_ref === uncertainRef) accepted = true;
    return f.result(body.operation_ref);
  });
  const lookup = vi.spyOn(f.client, 'knowledgeOperation').mockImplementation(async reference => {
    if (reference === uncertainRef && !accepted) {
      throw new BusinessWorkbenchApiError('原操作尚未受理', 'missing', '', 404);
    }
    return f.result(reference);
  });
  try {
    await f.render({ route: f.route }); await f.click('准备构建');
    expect(mutation).toHaveBeenCalledTimes(2); expect(f.prepare).not.toHaveBeenCalled();
    const uncertain = mutation.mock.calls[1];
    expect(uncertain[2]).toMatchObject({ confirmations: [{ source_version_ref: ref(150), exception_terms: null }] });
    expect(f.host.textContent).toContain('提交结果待核对');
    await f.click('准备构建');
    expect(mutation).toHaveBeenCalledTimes(2);
    await f.click('查询原操作');
    expect(lookup).toHaveBeenCalledWith(uncertainRef, expect.any(AbortSignal));
    if (mode !== 'query') {
      await f.click('重传原请求');
      expect(mutation.mock.calls[2]).toEqual(uncertain);
    }
    expect(f.host.textContent).not.toContain('提交结果待核对');
    if (mode === 'rejected') {
      expect(f.host.textContent).toContain('访问修订已改变');
      expect(f.host.textContent).not.toContain('查看本次使用确认操作');
    }
    expect(f.prepare).not.toHaveBeenCalled();
    await f.click('准备构建');
    expect(mutation).toHaveBeenCalledTimes(mode === 'query' ? 2 : mode === 'resend' ? 3 : 4);
    expect(f.prepare).toHaveBeenCalledTimes(1);
    expect(mutation.mock.calls.filter(([, , body]) => body.operation_ref === mutation.mock.calls[0][2].operation_ref))
      .toHaveLength(1);
  } finally { await act(async () => f.root.unmount()); }
});

it('确认写入后访问发布未完成，重挂载且待确认目录已空时仍不继续构建', async () => {
  const f = usageFixture('build', 1);
  const mutation = vi.spyOn(f.client, 'knowledgeMutation').mockImplementation(async (_name, _parameters, body) => {
    f.complete(body); f.setPendingAccess('3'); return { ...f.result(body.operation_ref), state: 'running' };
  });
  const lookup = vi.spyOn(f.client, 'knowledgeOperation').mockImplementation(async reference => ({
    ...f.result(reference), state: 'running'
  }));
  try {
    await f.render({ route: f.route }); await f.click('准备构建');
    expect(mutation).toHaveBeenCalledTimes(1); expect(f.prepare).not.toHaveBeenCalled();
    await f.render({ route: f.route, visible: false }); await f.render({ route: f.route });
    expect(f.host.textContent).toContain('当前没有需要应用使用规则的版本');
    const button = [...f.host.querySelectorAll<HTMLButtonElement>('button')].find(item => item.textContent === '准备构建');
    expect(button?.disabled).toBe(true);
    await f.click('准备构建');
    expect(mutation).toHaveBeenCalledTimes(1); expect(f.prepare).not.toHaveBeenCalled();
    const reads = lookup.mock.calls.length;
    f.setPendingAccess(null);
    await f.click('刷新当前页'); await f.click('准备构建');
    expect(f.prepare).toHaveBeenCalledTimes(1); expect(mutation).toHaveBeenCalledTimes(1);
    expect(lookup).toHaveBeenCalledTimes(reads);
  } finally { await act(async () => f.root.unmount()); }
});

it('页面显示之后出现待发布访问状态，准备前重新核对空间并停止', async () => {
  const f = usageFixture('build', 0);
  const mutation = vi.spyOn(f.client, 'knowledgeMutation');
  try {
    await f.render({ route: f.route });
    f.setPendingAccess('3');
    await f.click('准备构建');
    expect(f.host.textContent).toContain('访问状态尚未完成发布');
    expect(mutation).not.toHaveBeenCalled(); expect(f.prepare).not.toHaveBeenCalled();
  } finally { await act(async () => f.root.unmount()); }
});

it.each(['access', 'rule'] as const)('首批成功后 %s 状态变化停止续批，刷新后只处理剩余版本', async change => {
  const f = usageFixture('build', 51), firstStatus = deferred<KnowledgeOperation>();
  const mutation = vi.spyOn(f.client, 'knowledgeMutation').mockImplementation(async (_name, _parameters, body) => {
    f.complete(body); return f.result(body.operation_ref);
  });
  const lookup = vi.spyOn(f.client, 'knowledgeOperation').mockImplementation(async reference => {
    if (lookup.mock.calls.length === 1) return firstStatus.promise;
    return f.result(reference);
  });
  try {
    await f.render({ route: f.route }); await f.click('准备构建');
    if (change === 'access') f.setPendingAccess('4');
    else f.setRuleRevision(2);
    await act(async () => firstStatus.resolve(f.result(mutation.mock.calls[0][2].operation_ref)));
    expect(mutation).toHaveBeenCalledTimes(1); expect(f.prepare).not.toHaveBeenCalled();
    expect(f.host.textContent).toContain(change === 'access' ? '访问状态尚未完成发布' : '已完成的确认已保存');
    if (change === 'access') { f.setPendingAccess(null); f.advanceAccess(); }
    await f.click('刷新当前页'); await f.click('准备构建');
    expect(mutation).toHaveBeenCalledTimes(2);
    expect(mutation.mock.calls[1][2]).toMatchObject({
      expected_rule_revision: change === 'rule' ? '2' : '1',
      expected_access_revision: change === 'access' ? '4' : '3',
      confirmations: [{ source_version_ref: ref(150), exception_terms: null }]
    });
    expect(f.prepare).toHaveBeenCalledTimes(1);
  } finally { await act(async () => f.root.unmount()); }
});

it.each(['success', 'failure'] as const)('同空间离开再返回后，旧目录 %s 不替换本轮目录或错误', async outcome => {
  const { catalog, host, root, render } = fixture();
  const first = deferred<CatalogPage<'sources'>>(), latest = deferred<CatalogPage<'sources'>>();
  let reads = 0;
  catalog.mockImplementation(async view => {
    if (view === 'sources') return (++reads === 1 ? first.promise : latest.promise) as Promise<CatalogPage<typeof view>>;
    return catalogFixture(view, { items: view === 'spaces' || view === 'space' ? [spaceFixture({})] : [] });
  });
  try {
    await render(); await render({ route: { page: 'operations' } }); await render();
    expect(catalog.mock.calls.find(([view]) => view === 'sources')?.[2]?.aborted).toBe(true);
    await act(async () => latest.resolve(catalogFixture('sources', { items: [{ source_label: '本轮资料' }] })));
    await act(async () => outcome === 'success'
      ? first.resolve(catalogFixture('sources', { items: [{ source_label: '迟到旧资料' }] }))
      : first.reject(new Error('迟到旧目录错误')));
    expect(host.textContent).toContain('本轮资料');
    expect(host.textContent).not.toContain('迟到旧');
  } finally { await act(async () => root.unmount()); }
});

it('知识库未启用时，直达资料页不读取空间、版本或轮询目录', async () => {
  const { bootstrap, host, root, render, catalog } = fixture();
  bootstrap.mockResolvedValue({ knowledge_configured: false } as BootstrapData);
  try {
    await render();
    expect(host.textContent).toContain('本实例未启用知识库');
    expect(catalog).not.toHaveBeenCalled();
  } finally { await act(async () => root.unmount()); }
});

it.each(['success', 'failure'] as const)('替换客户端后旧入口配置 %s 不改写新账户页面', async outcome => {
  const { bootstrap, host, root, render, onSpaceChange } = fixture();
  const previous = deferred<BootstrapData>(); bootstrap.mockReturnValue(previous.promise);
  const next = new BusinessWorkbenchApiClient();
  vi.spyOn(next, 'bootstrap').mockResolvedValue({ knowledge_configured: true } as BootstrapData);
  vi.spyOn(next, 'catalog').mockImplementation(async view => catalogFixture(view,
    { items: view === 'spaces' ? [spaceFixture({ space_ref: ref(2) })] : [] }));
  try {
    await render({ selectedSpace: '' }); await render({ client: next, selectedSpace: '' });
    await act(async () => outcome === 'success'
      ? previous.resolve({ knowledge_configured: false } as BootstrapData)
      : previous.reject(new Error('旧账户配置失败')));
    expect(onSpaceChange.mock.calls).toEqual([[ref(2)]]);
    expect(host.textContent).not.toContain('本实例未启用知识库');
    expect(host.textContent).not.toContain('旧账户配置失败');
  } finally { await act(async () => root.unmount()); }
});

it('入口配置读取失败后，刷新继续核对真实配置并在服务恢复后解锁上传', async () => {
  const { bootstrap, host, root, render, click, catalog } = fixture();
  bootstrap.mockRejectedValueOnce(new BusinessWorkbenchApiError('入口配置临时不可用', 'TEMP_UNAVAILABLE', '', 503))
    .mockRejectedValueOnce(new BusinessWorkbenchApiError('入口配置仍不可用', 'TEMP_UNAVAILABLE', '', 503));
  const upload = () => [...host.querySelectorAll<HTMLButtonElement>('button')]
    .find(button => button.textContent === '上传资料');
  try {
    await render();
    expect(upload()).toBeUndefined();
    expect(catalog).not.toHaveBeenCalled();
    expect(host.textContent).toContain('入口配置临时不可用');
    await click('刷新当前页');
    expect(bootstrap).toHaveBeenCalledTimes(2);
    expect(upload()).toBeUndefined();
    expect(catalog).not.toHaveBeenCalled();
    expect(host.textContent).toContain('入口配置仍不可用');
    await click('刷新当前页');
    expect(bootstrap).toHaveBeenCalledTimes(3);
    expect(upload()?.disabled).toBe(false);
    expect(host.textContent).not.toContain('入口配置仍不可用');
  } finally { await act(async () => root.unmount()); }
});

it.each(['versions', 'analysis'] as const)('%s 详情在权限或数据变化后重新读取，旧响应和无权结果不能恢复正文', async section => {
  const { bootstrap, catalog, host, root, render } = fixture();
  vi.useFakeTimers();
  let hidden = false; vi.spyOn(document, 'hidden', 'get').mockImplementation(() => hidden);
  const view = section === 'versions' ? 'source_versions' : 'analysis';
  const previous = deferred<{ items: object[] }>();
  let access = '2', reads = 0;
  const item = (label: string) => section === 'versions' ? { version_label: label } : { original_filename: label };
  catalog.mockImplementation(async (requested, query) => {
    if (requested === view) {
      reads += 1;
      if (reads === 3) return catalogFixture(requested, await previous.promise);
      if (reads === 5) throw new BusinessWorkbenchApiError('当前资料已无读取权限', 'FORBIDDEN', '', 403);
      return catalogFixture(requested, { items: [item(`第${reads}次授权详情`)] });
    }
    return catalogFixture(requested, { items: requested === 'spaces' || requested === 'space'
      ? [spaceFixture({ space_ref: query?.space_ref ?? ref(1), access_revision: access })] : [] });
  });
  const notify = () => act(async () => {
    const sender = new BroadcastChannel('lyraflock-workbench-data'); sender.postMessage('access_changed'); sender.close();
  });
  try {
    await render({ route: { page: 'document', document: { spaceRef: ref(1), sourceRef: ref(2), label: '当前资料' },
      section, subjectRef: ref(4) } });
    expect(host.textContent).toContain('第1次授权详情');
    if (section === 'analysis') {
      const row = host.querySelector('.detail-row');
      await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
      expect(reads).toBe(1);
      expect(host.querySelector('.detail-row')).toBe(row);
    }
    hidden = true; await act(async () => document.dispatchEvent(new Event('visibilitychange')));
    expect(host.textContent).not.toContain('第1次授权详情');
    access = '3';
    const before = catalog.mock.calls.length;
    await notify(); await notify();
    expect(catalog.mock.calls).toHaveLength(before);
    hidden = false;
    await act(async () => document.dispatchEvent(new Event('visibilitychange')));
    expect(reads).toBe(2);
    expect(host.textContent).toContain('第2次授权详情');
    access = '4';
    await notify();
    expect(reads).toBe(3);
    expect(host.textContent).not.toContain('第2次授权详情');
    const oldSignal = catalog.mock.calls.filter(([requested]) => requested === view)[2][2];
    await notify();
    expect(oldSignal?.aborted).toBe(true);
    expect(reads).toBe(4);
    expect(host.textContent).toContain('第4次授权详情');
    await act(async () => previous.resolve({ items: [item('迟到的旧详情')] }));
    expect(host.textContent).not.toContain('迟到的旧详情');
    await notify();
    expect(reads).toBe(5);
    expect(host.textContent).not.toContain('第4次授权详情');
    expect(host.textContent).toContain('当前资料已无读取权限');
    expect(bootstrap).toHaveBeenCalledTimes(1);
  } finally { await act(async () => root.unmount()); vi.useRealTimers(); }
});

it.each(['refresh-success', 'refresh-failure', 'tabs-success', 'tabs-failure'] as const)(
  '上传暂存 %s 时旧分页不能回写新读取', async sequence => {
    const { client, host, root, render, click } = fixture();
    const previous = deferred<UploadPage>();
    const page = (filename: string, next: string | null = null): UploadPage => ({ items: [{
      upload_ref: ref(8), operation_ref: ref(9), filename, space_ref: ref(1), size_bytes: 12,
      state: 'ready_to_accept', expected_access_revision: '2', revision: 1,
      expires_at: '2099-01-01T00:00:00Z', failure_code: null, content_digest: null,
    }], next_after_ref: next });
    const uploads = vi.spyOn(client, 'uploads').mockResolvedValueOnce(page('首页资料.pdf', ref(8)))
      .mockReturnValueOnce(previous.promise).mockResolvedValue(page('最新资料.pdf'));
    try {
      await render(); await click('近期上传与恢复'); await click('下一页上传');
      if (sequence.startsWith('refresh')) await click('刷新近期上传');
      else { await click('近期上传与恢复'); await click('近期上传与恢复'); }
      expect(uploads.mock.calls[1][1]?.aborted).toBe(true);
      await act(async () => sequence.endsWith('success') ? previous.resolve(page('迟到暂存.pdf'))
        : previous.reject(new Error('迟到暂存错误')));
      expect(host.textContent).toContain('最新资料.pdf');
      expect(host.textContent).not.toContain('迟到暂存');
    } finally { await act(async () => root.unmount()); }
  });

it('管理操作在切页切空间后才受理，保留原空间回执而不改变当前路由', async () => {
  const { client, host, root, render, click, onRouteChange } = fixture();
  await authenticate(client, '甲账户');
  const accepted = deferred<KnowledgeOperation>();
  const mutation = vi.spyOn(client, 'knowledgeMutation').mockReturnValue(accepted.promise);
  vi.spyOn(client, 'knowledgeOperation').mockResolvedValue(operation(ref(50), ref(2)));
  try {
    await render(); await click('创建组织空间');
    const reference = mutation.mock.calls[0][2].operation_ref;
    await render({ selectedSpace: ref(2), route: { page: 'operation', operationRef: ref(50) } });
    await act(async () => accepted.resolve(operation(reference)));
    expect(onRouteChange).not.toHaveBeenCalled();
    expect(host.textContent).toContain(ref(50));
    expect(host.textContent).not.toContain(reference);
    await render();
    expect(host.textContent).not.toContain(reference);
    expect(host.textContent).not.toContain('查看最近受理的操作');
    const saved = [...Array(sessionStorage.length)].map((_, index) => sessionStorage.getItem(sessionStorage.key(index)!)).join('');
    expect(saved).toContain(reference); expect(saved).not.toContain('secret-');
  } finally { await act(async () => root.unmount()); }
});

it('工作区会话切换隔离迟到受理，原账户重新登录可查询原操作且不重传', async () => {
  const { client, host, root, click } = fixture();
  vi.mocked(client.bootstrap).mockResolvedValue({ display_timezone: 'Asia/Shanghai',
    status: 'ready', username: '甲账户', csrf_header: 'X-Workbench-CSRF', csrf_token: 'test-csrf',
    knowledge_configured: true, knowledge_query_available: false, limited_reasons: [],
    capabilities: { catalog_ref: 'test', summary: '', items: [] }, readiness: { status: 'ready', checks: [] } });
  vi.spyOn(client, 'listConversations').mockResolvedValue({ conversations: [], has_more: false, limit: 50 });
  vi.spyOn(client, 'tasks').mockResolvedValue({ items: [] });
  window.history.replaceState(null, '', '#/admin');
  const render = () => act(async () => root.render(<WorkbenchShell client={client} accountControls={null} />));
  await authenticate(client, '甲账户');
  const accepted = deferred<KnowledgeOperation>();
  const mutation = vi.spyOn(client, 'knowledgeMutation').mockReturnValue(accepted.promise);
  const observe = vi.spyOn(client, 'knowledgeOperation').mockImplementation(async reference => operation(reference));
  try {
    await render(); await act(() => vi.dynamicImportSettled()); await click('创建组织空间');
    const reference = mutation.mock.calls[0][2].operation_ref;
    client.clearSession(); await authenticate(client, '乙账户'); await render();
    await act(async () => accepted.resolve(operation(reference)));
    expect(host.textContent).not.toContain('提交结果待核对'); expect(host.textContent).not.toContain(reference);
    client.clearSession(); await authenticate(client, '甲账户'); await render();
    expect(host.textContent).toContain('提交结果待核对'); expect(host.textContent).toContain(reference);
    await click('查询原操作');
    expect(observe).toHaveBeenCalledWith(reference, expect.any(AbortSignal));
    expect(mutation).toHaveBeenCalledTimes(1);
    expect(host.textContent).not.toContain('提交结果待核对'); expect(host.textContent).not.toContain(reference);
    // 同账户重挂载只保留不含正文的原回执，展示仍须重新查询服务端。
    await act(async () => root.render(<div />)); await render();
    expect(host.textContent).not.toContain('查看最近受理的操作');
    expect(host.textContent).toContain('处理记录');
  } finally { await act(async () => root.unmount()); window.history.replaceState(null, '', '/'); }
});

it('页面离开后才完成的提交前准备不能调用旧页面的命令入口', async () => {
  const { client, root } = fixture();
  const mutation = vi.spyOn(client, 'knowledgeMutation');
  let submit!: (value: KnowledgeMutation) => Promise<KnowledgeMutationResult>;
  function Form({ owner }: { owner: string }) {
    submit = useKnowledgeMutation(client, owner, { operationObserver: useKnowledgeOperations(client), onAccepted: async () => {}, onError: () => {},
      onRejected: async () => {}, onStorageFailure: () => {} }).mutate;
    return null;
  }
  try {
    await act(async () => root.render(<Form owner="prepare" />)); const delayedSubmit = submit;
    await act(async () => root.render(<Form owner="another-page" />));
    await act(async () => {
      expect(await delayedSubmit({ name: 'businessWorkbenchKnowledgeCreateSpace', parameters: {},
        body: { operation_ref: ref(70) } })).toMatchObject({ status: 'blocked' });
    });
    expect(mutation).not.toHaveBeenCalled();
  } finally { await act(async () => root.unmount()); }
});

it('资料回收空间与地址同步，深链改变后旧空间内容不残留', async () => {
  const { client, host, root, catalog } = fixture();
  await authenticate(client, 'administrator');
  vi.mocked(client.bootstrap).mockResolvedValue({ display_timezone: 'Asia/Shanghai',
    status: 'ready', username: '账户', csrf_header: 'X-Workbench-CSRF', csrf_token: 'test-csrf',
    knowledge_configured: true, knowledge_query_available: false, limited_reasons: [],
    capabilities: { catalog_ref: 'test', summary: '', items: [] }, readiness: { status: 'ready', checks: [] } });
  vi.spyOn(client, 'listConversations').mockResolvedValue({ conversations: [], has_more: false, limit: 50 });
  vi.spyOn(client, 'tasks').mockResolvedValue({ items: [] });
  let availableSpaces = [ref(1)];
  vi.spyOn(client, 'conversationTrash').mockResolvedValue({ items: [], limit: 50, next_before_conversation_id: null });
  catalog.mockImplementation(async (view, query) => catalogFixture(view,
    view === 'spaces' ? { items: availableSpaces.map(space_ref => spaceFixture({ space_ref })) }
      : view === 'space' ? { items: [spaceFixture({ space_ref: query?.space_ref ?? undefined })] }
        : view === 'recycle' ? { items: [{ source_label: `回收资料-${query?.space_ref}` }] } : { items: [] }));
  window.history.replaceState(null, '', '#/recycle?tab=chat');
  try {
    await act(async () => root.render(<WorkbenchShell client={client} accountControls={null} />));
    await act(() => vi.dynamicImportSettled());
    const historyLength = window.history.length;
    await act(async () => [...host.querySelectorAll<HTMLButtonElement>('[role="tab"]')].find(item => item.textContent === '资料')!.click());
    expect(window.history.length).toBe(historyLength + 1);
    expect(new URLSearchParams(window.location.hash.split('?')[1]).get('space_ref')).toBe(ref(1));
    // 自动补全空间不能夹在两个页签之间，后退一次回到聊天，前进恢复所选空间。
    await act(async () => new Promise<void>(resolve => {
      window.addEventListener('popstate', () => resolve(), { once: true }); window.history.back();
    }));
    expect(host.querySelector('[role="tab"][aria-selected="true"]')?.textContent).toBe('聊天');
    await act(async () => new Promise<void>(resolve => {
      window.addEventListener('popstate', () => resolve(), { once: true }); window.history.forward();
    }));
    expect(new URLSearchParams(window.location.hash.split('?')[1]).get('space_ref')).toBe(ref(1));
    availableSpaces = [ref(1), ref(2)];
    expect(host.textContent).toContain(`回收资料-${ref(1)}`);
    expect([...host.querySelectorAll('a, button')].filter(item => item.textContent === '回收站')).toHaveLength(1);
    expect(host.querySelector('.navigation-children')).toBeNull();
    expect(host.querySelector('nav[aria-label="知识工作区导航"]')).toBeNull();
    await act(async () => [...host.querySelectorAll<HTMLButtonElement>('[role="tab"]')].find(item => item.textContent === '聊天')!.click());
    expect(new URLSearchParams(window.location.hash.split('?')[1]).get('space_ref')).toBe(ref(1));
    await act(async () => [...host.querySelectorAll<HTMLButtonElement>('[role="tab"]')].find(item => item.textContent === '资料')!.click());
    expect(host.textContent).toContain(`回收资料-${ref(1)}`);
    await act(async () => {
      window.history.replaceState(null, '', `#/recycle?tab=materials&space_ref=${ref(2)}`);
      window.dispatchEvent(new HashChangeEvent('hashchange'));
    });
    expect(host.textContent).toContain(`回收资料-${ref(2)}`);
    expect(host.textContent).not.toContain(`回收资料-${ref(1)}`);
    await act(async () => [...host.querySelectorAll('button')].find(button => button.getAttribute('aria-label') === '切换知识空间')!.click());
    await act(async () => [...host.querySelectorAll<HTMLButtonElement>('.knowledge-space-list button')]
      .find(button => button.textContent?.includes(ref(1)))!.click());
    expect(new URLSearchParams(window.location.hash.split('?')[1]).get('space_ref')).toBe(ref(1));
    expect(host.textContent).toContain(`回收资料-${ref(1)}`);
    // 不完整预览深链仍使用同一文件库分组，不回退为重复的文件库入口。
    await act(async () => {
      window.history.replaceState(null, '', '#/preview'); window.dispatchEvent(new HashChangeEvent('hashchange'));
    });
    const library = [...host.querySelectorAll<HTMLButtonElement>('.primary-links button')]
      .find(item => item.textContent === '知识库')!;
    expect(library.getAttribute('aria-current')).toBe('location');
    await act(async () => library.click());
    expect([...host.querySelectorAll('#rail-library a')].map(item => item.textContent))
      .toEqual(['资料使用', '知识管理', '问答质量检查', '处理中心']);
    expect([...host.querySelectorAll('a, button')].filter(item => item.textContent === '知识库')).toHaveLength(1);
  } finally { await act(async () => root.unmount()); window.history.replaceState(null, '', '/'); }
});

it('后续管理命令被拒绝时仍保留上一操作回执', async () => {
  const { client, root } = fixture();
  const response = deferred<KnowledgeOperation>();
  vi.spyOn(client, 'knowledgeMutation').mockResolvedValueOnce(operation(ref(72))).mockReturnValue(response.promise);
  let actions!: ReturnType<typeof useKnowledgeMutation>;
  function Form() {
    actions = useKnowledgeMutation(client, 'sources', { operationObserver: useKnowledgeOperations(client), onAccepted: async () => {}, onError: () => {},
      onRejected: async () => {}, onStorageFailure: () => {} });
    return null;
  }
  try {
    await act(async () => root.render(<Form />));
    await act(async () => { await actions.mutate({ name: 'businessWorkbenchKnowledgeCreateSpace', parameters: {}, body: { operation_ref: ref(72) } }); });
    let submission!: Promise<KnowledgeMutationResult>;
    await act(async () => {
      submission = actions.mutate({ name: 'businessWorkbenchKnowledgeCreateSpace', parameters: {}, body: { operation_ref: ref(71) } });
    });
    expect(actions.pending?.body.operation_ref).toBe(ref(71));
    await act(async () => { response.reject(new BusinessWorkbenchApiError('修订已变化', 'revision_conflict', '', 409));
      expect(await submission).toMatchObject({ status: 'rejected', operationRef: ref(71), message: '修订已变化' }); });
    expect(actions.pending).toBeNull(); expect(actions.receipt).toEqual({ operationRef: ref(72), spaceRef: ref(1) });
  } finally { await act(async () => root.unmount()); }
});

it.each(['accepted', 'rejected'] as const)('跨页对账后较早命令迟到 %s，不能清除后续待对账操作或覆盖回执', async outcome => {
  const { client, root } = fixture();
  await authenticate(client, '跨页操作账户');
  const earlier = deferred<KnowledgeOperation>(), later = deferred<KnowledgeOperation>();
  const mutation = vi.spyOn(client, 'knowledgeMutation').mockReturnValueOnce(earlier.promise).mockReturnValueOnce(later.promise);
  vi.spyOn(client, 'knowledgeOperation').mockImplementation(async reference => operation(reference));
  const forms: Record<string, ReturnType<typeof useKnowledgeMutation>> = {};
  const accepted = vi.fn(), errors = vi.fn();
  function Form({ owner }: { owner: string }) {
    forms[owner] = useKnowledgeMutation(client, owner, { operationObserver: useKnowledgeOperations(client), onAccepted: async value => { accepted(value.operation_ref); },
      onError: errors, onRejected: async () => {}, onStorageFailure: () => {} });
    return null;
  }
  const command = (reference: string): KnowledgeMutation => ({ name: 'businessWorkbenchKnowledgeCreateSpace',
    parameters: {}, body: { operation_ref: reference } });
  try {
    await act(async () => root.render(<><Form owner="library" /><Form owner="trash" /></>));
    let first!: Promise<KnowledgeMutationResult>, second!: Promise<KnowledgeMutationResult>;
    await act(async () => { first = forms.library.mutate(command(ref(80))); });
    expect(forms.trash.pending?.body.operation_ref).toBe(ref(80));
    await act(async () => forms.trash.reconcile());
    await act(async () => { second = forms.trash.mutate(command(ref(81))); });
    errors.mockClear();
    await act(async () => {
      if (outcome === 'accepted') earlier.resolve(operation(ref(80)));
      else earlier.reject(new BusinessWorkbenchApiError('迟到拒绝', 'revision_conflict', '', 409));
      await first;
    });
    expect(forms.trash.pending?.body.operation_ref).toBe(ref(81));
    expect(forms.library.receipt).toEqual({ operationRef: ref(80), spaceRef: ref(1) });
    expect(errors).not.toHaveBeenCalled();
    expect(accepted.mock.calls).toEqual([[ref(80)]]);
    // 旧页面此时已经空闲，仍不能覆盖另一个页面的未决请求。
    await act(async () => { expect(await forms.library.mutate(command(ref(83)))).toMatchObject({ status: 'blocked' }); });
    expect(mutation).toHaveBeenCalledTimes(2);
    await act(async () => { later.resolve(operation(ref(81))); await second; });
    expect(forms.library.pending).toBeNull();
    expect(forms.library.receipt?.operationRef).toBe(ref(81));
  } finally { await act(async () => root.unmount()); }
});

it('迟到的原操作未受理响应不能解锁后续操作重传，同一操作重传始终采用保存的请求', async () => {
  const { client, root } = fixture();
  await authenticate(client, '迟到对账账户');
  const oldLookup = deferred<KnowledgeOperation>();
  const mutation = vi.spyOn(client, 'knowledgeMutation').mockRejectedValue(new Error('网络中断'));
  const lookup = vi.spyOn(client, 'knowledgeOperation').mockReturnValueOnce(oldLookup.promise)
    .mockResolvedValueOnce(operation(ref(85)));
  const forms: Record<string, ReturnType<typeof useKnowledgeMutation>> = {};
  const errors = vi.fn();
  function Form({ owner }: { owner: string }) {
    forms[owner] = useKnowledgeMutation(client, owner, { operationObserver: useKnowledgeOperations(client), onAccepted: async () => {}, onError: errors,
      onRejected: async () => {}, onStorageFailure: () => {} });
    return null;
  }
  const command = (reference: string): KnowledgeMutation => ({ name: 'businessWorkbenchKnowledgeCreateSpace',
    parameters: {}, body: { operation_ref: reference } });
  try {
    await act(async () => root.render(<><Form owner="library" /><Form owner="trash" /></>));
    await act(async () => { await forms.library.mutate(command(ref(85))); });
    let reconciliation!: Promise<void>;
    await act(async () => { reconciliation = forms.library.reconcile(); });
    await act(async () => forms.trash.reconcile());
    await act(async () => { await forms.trash.mutate(command(ref(86))); });
    errors.mockClear();
    await act(async () => {
      oldLookup.reject(new BusinessWorkbenchApiError('迟到的未受理', 'missing', '', 404)); await reconciliation;
    });
    expect(forms.library.pending?.body.operation_ref).toBe(ref(86));
    expect(forms.library.canResend).toBe(false); expect(errors).not.toHaveBeenCalled();
    lookup.mockRejectedValueOnce(new BusinessWorkbenchApiError('当前原操作未受理', 'missing', '', 404));
    await act(async () => forms.trash.reconcile());
    expect(forms.trash.canResend).toBe(true);
    mutation.mockImplementationOnce(async (_name, _parameters, body) => operation(body.operation_ref));
    await act(async () => { await forms.trash.mutate({ ...command(ref(86)),
      name: 'businessWorkbenchKnowledgeSourceAction', parameters: { space_ref: ref(1), source_ref: ref(2), action: 'purge' },
      body: { operation_ref: ref(86), expected_access_revision: '2' } }); });
    expect(mutation.mock.calls[2]).toEqual(mutation.mock.calls[1]);
    expect(forms.trash.pending).toBeNull();
  } finally { await act(async () => root.unmount()); }
});
