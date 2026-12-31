/** 知识请求沿真实登录主体分区；取消读取不依赖业务调用方猜测请求路径。 */
import { afterEach, expect, it, vi } from 'vitest';
import { BusinessWorkbenchApiClient, type CatalogItem } from './client';

afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); });
const session = (username: string, token: string) => new Response(JSON.stringify({ account_ref: username, capabilities: ['view', 'import', 'build', 'review_evaluation', 'confirm_use', 'configure_space_use', 'activate', 'recycle_restore', 'permanent_delete', 'share_source'], authorization_revision: 1, organization_context_ref: 'org_fixture', department_ref: 'department_fixture', role: 'platform_admin' as const, username,
  csrf_header: 'X-Workbench-CSRF', csrf_token: token, expires_at: 1800000000, idle_expires_at: 1800000000 }), { status: 200 });

it('账户只从成功会话响应获得，bootstrap 换代后须重新核实主体', async () => {
  const client = new BusinessWorkbenchApiClient();
  const fetcher = vi.fn().mockResolvedValueOnce(session('甲账户', 'protection-a'))
    .mockResolvedValueOnce(new Response(JSON.stringify({ success: true, data: {
      csrf_header: 'X-Workbench-CSRF', csrf_token: 'protection-b', knowledge_configured: true },
      trace_id: 'trace_fixture', error: null, timestamp: '2026-10-09T00:00:00Z' }), { status: 200 }))
    .mockResolvedValueOnce(session('乙账户', 'protection-b'));
  vi.stubGlobal('fetch', fetcher);
  expect(client.sessionAccount).toBeNull();
  await client.session(); expect(client.sessionAccount).toBe('甲账户:1');
  const originalGeneration = client.sessionGeneration;
  await client.bootstrap(); expect(client.sessionAccount).toBeNull();
  expect(client.sessionGeneration).toBeGreaterThan(originalGeneration);
  const unverifiedGeneration = client.sessionGeneration;
  await client.session(); expect(client.sessionAccount).toBe('乙账户:1');
  expect(client.sessionGeneration).toBeGreaterThan(unverifiedGeneration);
  client.clearSession(); expect(client.sessionAccount).toBeNull();
});

it('相同保护值不能使不同已验证主体共用资料草稿代次', async () => {
  const client = new BusinessWorkbenchApiClient(); const changed = vi.fn(); client.onSessionChanged = changed;
  vi.stubGlobal('fetch', vi.fn().mockResolvedValueOnce(session('甲账户', 'protection'))
    .mockResolvedValueOnce(session('乙账户', 'protection')));
  await client.session(); const before = client.sessionGeneration;
  await client.session();
  expect(client.sessionAccount).toBe('乙账户:1'); expect(client.sessionGeneration).toBeGreaterThan(before);
  expect(changed).toHaveBeenCalledTimes(1);
});

it('资料目录、操作和上传读取把原取消信号传到 fetch', async () => {
  const fetcher = vi.fn(async () => new Response(JSON.stringify({ view: 'spaces', items: [], next_after_ref: null }), { status: 200 }));
  vi.stubGlobal('fetch', fetcher);
  const client = new BusinessWorkbenchApiClient(); const controller = new AbortController();
  await client.catalog('spaces', {}, controller.signal);
  await client.activeSources('space', [], controller.signal);
  await client.knowledgeOperation('operation', controller.signal);
  await client.knowledgeOperationTasks('operation', 'after', controller.signal);
  await client.uploads({ afterRef: 'after', spaceRef: 'space', operationRef: 'original' }, controller.signal);
  await client.upload('upload', controller.signal);
  expect(fetcher).toHaveBeenCalledTimes(6);
  for (const call of vi.mocked(fetch).mock.calls) expect(call[1]?.signal).toBe(controller.signal);
});

it('口径读取与变更都绑定空间、资料和版本，变更沿用登录会话保护', async () => {
  const view = { enabled: false, revision: 1, entries: [], events: [] };
  const fetcher = vi.fn<typeof fetch>(async () => Response.json(view)).mockResolvedValueOnce(session('甲账户', 'protection'));
  vi.stubGlobal('fetch', fetcher);
  const client = new BusinessWorkbenchApiClient(), { signal } = new AbortController();
  await client.session();
  const command = { action: 'enable', expected_revision: 1, operation_ref: 'operation_for_test' } as const;
  expect(await client.knowledgeDefinitions('space', 'source', 'version', signal)).toEqual(view);
  expect(await client.changeKnowledgeDefinition('space', 'source', 'version', command, signal)).toEqual(view);
  const path = '/business-workbench-api/v1/knowledge/spaces/space/definitions/source/version';
  expect(fetcher.mock.calls[1]).toEqual([path, expect.objectContaining({ method: 'GET', signal })]);
  expect(fetcher.mock.calls[2]).toEqual([path, expect.objectContaining({ method: 'POST', signal, body: JSON.stringify(command) })]);
  expect(new Headers(fetcher.mock.calls[2][1]?.headers).get('X-Workbench-CSRF')).toBe('protection');
});

it('待确认目录按资料筛选和版本游标请求，保留同源各版本及原续页身份', async () => {
  const ref = (value: number) => `01940000-0000-7000-8000-${String(value).padStart(12, '0')}`;
  const items: CatalogItem<'pending_use'>[] = [102, 101].map(value => ({
    ref: ref(value), source_ref: ref(10), source_version_ref: ref(value), source_label: '同一资料',
    version_label: `补充版本 ${value}`, import_package_ref: ref(value + 1000), created_at: '2026-10-22T00:00:00.000000Z'
  }));
  const page = { view: 'pending_use', items, next_after_ref: ref(101) };
  const fetcher = vi.fn(async () => new Response(JSON.stringify(page), { status: 200 }));
  vi.stubGlobal('fetch', fetcher);
  const client = new BusinessWorkbenchApiClient(), controller = new AbortController();
  const result = await client.catalog('pending_use', {
    space_ref: ref(1), subject_ref: ref(10), after_ref: ref(103)
  }, controller.signal);
  expect(result).toEqual(page);
  const call = vi.mocked(fetch).mock.calls[0], url = new URL(String(call[0]), 'https://workbench.example');
  expect(url.pathname).toBe('/business-workbench-api/v1/knowledge/catalog/pending_use');
  expect(Object.fromEntries(url.searchParams)).toEqual({ space_ref: ref(1), subject_ref: ref(10), after_ref: ref(103) });
  expect(call[1]?.signal).toBe(controller.signal);
});
