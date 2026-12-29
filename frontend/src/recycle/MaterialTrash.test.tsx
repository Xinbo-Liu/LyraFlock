/** 验证资料回收的确认、恢复、分页及原操作接续；空间与资料使用有界测试目录。 */
// @vitest-environment jsdom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { mockBroadcastChannels, mockDialogMethods } from '../shared/browser.test-support';
import { BusinessWorkbenchApiClient, BusinessWorkbenchApiError, type BootstrapData, type KnowledgeOperation } from '../api/client';
import { catalogFixture, fixtureRef as ref } from '../knowledge/catalog.test-support';
import { KnowledgeWorkbench, MaterialTrash } from '../knowledge/knowledgeSession.test-support';

const operation = (operationRef: string): KnowledgeOperation => ({ operation_ref: operationRef, space_ref: ref(1),
  command_type: 'source.restore.v1', state: 'succeeded', result_digest: null, failure_code: null,
  accepted_at: '2026-10-18T00:00:00Z', completed_at: '2026-10-18T00:00:00Z', observed_at: '2026-10-18T00:00:00Z',
  progress: { phase: 'completed', needs_refresh: false, next_action: 'none', next_attempt_at: null,
    reason_code: null, evaluation_run_ref: null, task_types: [] } });


function setup() {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  mockBroadcastChannels();
  mockDialogMethods({ dispatchCloseEvent: true });
  const client = new BusinessWorkbenchApiClient();
  vi.spyOn(client, 'processing').mockResolvedValue({ items: [], next_after_ref: null, observed_at: '2026-10-29T00:00:00Z' });
  vi.spyOn(client, 'processingStages').mockResolvedValue({ cleanup: [], items: [], next_after_ref: null, observed_at: '2026-10-29T00:00:00Z' });
  vi.spyOn(client, 'bootstrap').mockResolvedValue({ knowledge_configured: true } as BootstrapData);
  const catalog = vi.spyOn(client, 'catalog').mockImplementation(async (view, query) => catalogFixture(view, {
    items: view === 'space' || view === 'spaces' ? [{}] : view === 'recycle'
      ? [{ source_label: query?.after_ref ? '第二页资料' : '待清理资料', purge_after: '2099-01-01T00:00:00Z' }] : [],
    next_after_ref: view === 'recycle' && !query?.after_ref ? ref(2) : null,
  }));
  const mutation = vi.spyOn(client, 'knowledgeMutation').mockImplementation(async (_name, _parameters, body) => operation(body.operation_ref));
  const observe = vi.spyOn(client, 'knowledgeOperation').mockImplementation(async reference => operation(reference));
  const uploads = vi.spyOn(client, 'uploads').mockResolvedValue({ items: [], next_after_ref: null });
  const active = vi.spyOn(client, 'activeSources').mockResolvedValue({ space_ref: ref(1), active_knowledge_version_ref: null,
    observed_at: null, sources: [], selected_sources: [] });
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  const button = (label: string, parent: Element = host) => {
    const found = [...parent.querySelectorAll<HTMLButtonElement>('button')].find(item => item.textContent === label);
    if (!found) throw new Error(`缺少操作：${label}`); return found;
  };
  const click = async (label: string, parent: Element = host) => { await act(async () => button(label, parent).click()); };
  const onOpenProcessing = vi.fn();
  const render = () => act(async () => root.render(<MaterialTrash client={client} spaceRef={ref(1)}
    onSpaceChange={vi.fn()} onOpenProcessing={onOpenProcessing} />));
  return { client, host, root, catalog, mutation, observe, uploads, active, button, click, render, onOpenProcessing };
}
afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); sessionStorage.clear(); document.body.replaceChildren(); });

it.each([
  { audience: 'organization_private', role: 'member', owned: true, permitted: true },
  { audience: 'organization_private', role: 'organization_admin', owned: false, permitted: true },
  { audience: 'platform_public', role: 'platform_admin', owned: false, permitted: true },
  { audience: 'platform_public', role: 'member', owned: true, permitted: false },
  { audience: 'platform_public', role: 'organization_admin', owned: true, permitted: false },
] as const)('$audience/$role 回收操作遵守权限，永久删除确认沿原操作身份提交', async ({ audience, role, owned, permitted }) => {
  const { client, host, root, catalog, mutation, button, click, render } = setup();
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ account_ref: '资料回收测试账户',
    capabilities: role === 'member' ? ['view', 'import', 'recycle_restore', 'permanent_delete'] : ['view', 'import', 'build', 'recycle_restore', 'permanent_delete'],
    authorization_revision: 1, organization_context_ref: 'org_fixture', department_ref: 'department_fixture', role,
    username: '资料回收测试账户', csrf_header: 'X-Workbench-CSRF', csrf_token: 'fixture', expires_at: 1800000000, idle_expires_at: 1800000000 }))));
  await client.session();
  catalog.mockImplementation(async view => catalogFixture(view, { items: view === 'space' || view === 'spaces'
    ? [{ audience_kind: audience }] : view === 'recycle'
      ? [{ source_label: '待清理资料', owned, purge_after: '2099-01-01T00:00:00Z' }] : [] }));
  try {
    await render();
    expect([...host.querySelectorAll('button')].some(item => item.textContent === '恢复')).toBe(permitted);
    expect([...host.querySelectorAll('button')].some(item => item.textContent === '永久删除')).toBe(permitted);
    if (!permitted) {
      expect(mutation).not.toHaveBeenCalled();
      return;
    }
    const trigger = button('永久删除'), dialog = host.querySelector<HTMLDialogElement>('.danger-confirm')!;
    await act(async () => { trigger.focus(); trigger.click(); });
    expect(dialog.open).toBe(true); expect(document.activeElement).toBe(button('取消'));
    expect(dialog.textContent).toContain('待清理资料');
    expect(dialog.textContent).toContain('不能恢复');
    expect(mutation).not.toHaveBeenCalled();
    await click('取消'); expect(dialog.open).toBe(false); expect(document.activeElement).toBe(trigger);
    await click('永久删除'); await click('确认永久删除');
    expect(mutation).toHaveBeenCalledTimes(1);
    expect(mutation.mock.calls[0][0]).toBe('businessWorkbenchKnowledgeSourceAction');
    expect(mutation.mock.calls[0][1]).toEqual({ space_ref: ref(1), source_ref: ref(2), action: 'purge' });
    expect(mutation.mock.calls[0][2]).toMatchObject({ expected_access_revision: '2' });
    expect(dialog.open).toBe(false);
  } finally { await act(async () => root.unmount()); }
});

it('恢复和外部刷新保留分页，不启动上传、活动版本资料和全空间操作读取', async () => {
  const { root, catalog, mutation, uploads, active, click, render, host } = setup();
  try {
    await render();
    expect(new Set(catalog.mock.calls.map(call => call[0]))).toEqual(new Set(['spaces', 'space', 'recycle']));
    expect(uploads).not.toHaveBeenCalled(); expect(active).not.toHaveBeenCalled();
    await click('下一页（每页 50 项）'); catalog.mockClear();
    await act(async () => {
      const sender = new BroadcastChannel('lyraflock-workbench-data');
      sender.postMessage('access_changed'); sender.close();
    });
    expect(catalog.mock.calls.find(call => call[0] === 'recycle')?.[1]?.after_ref).toBe(ref(2));
    catalog.mockClear();
    await click('恢复');
    expect(mutation.mock.calls[0][1]).toMatchObject({ action: 'restore' });
    expect(host.textContent).toContain('第二页资料');
    expect(host.textContent).toContain('已受理，可在文件处理中心查看进展。');
    expect(host.textContent).not.toContain('查看最近受理的操作');
    await click('关闭提示');
    expect(host.textContent).not.toContain('已受理，可在文件处理中心查看进展。');
    expect(catalog.mock.calls.filter(call => call[0] === 'recycle')).toHaveLength(1);
    expect(catalog.mock.calls.some(call => call[0] === 'operations')).toBe(false);
  } finally { await act(async () => root.unmount()); }
});

it('恢复以服务端资格为准，缺失或未知资格禁用，待确认使用条件不单独阻止恢复', async () => {
  const { root, catalog, mutation, button, click, render, host } = setup();
  const items = [
    { source_label: '授权已到期', restore_reason: 'source_restore_rights_expired', rights_state: 'expired' },
    { source_label: '资格未核验', restore_reason: null },
    { source_label: '未登记原因', restore_reason: 'unknown_restore_reason' },
    { source_label: '待确认资料', restore_reason: 'available', rights_state: 'pending_confirmation' },
  ].map((item, index) => ({ ...item, ref: ref(20 + index), source_ref: ref(20 + index), purge_after: '2099-01-01T00:00:00Z' }));
  catalog.mockImplementation(async view => catalogFixture(view, {
    items: view === 'space' || view === 'spaces' ? [{}] : view === 'recycle' ? items : [],
  }));
  const row = (label: string) => [...host.querySelectorAll('tbody tr')].find(item => item.textContent?.includes(label))!;
  try {
    await render();
    expect(button('恢复', row('授权已到期')).disabled).toBe(true);
    expect(row('授权已到期').textContent).toContain('当前版本的使用条件已到期');
    for (const label of ['资格未核验', '未登记原因']) {
      expect(button('恢复', row(label)).disabled).toBe(true);
      expect(row(label).textContent).toContain('恢复资格尚未核验，请刷新列表。');
    }
    expect(button('恢复', row('待确认资料')).disabled).toBe(false);
    expect(row('待确认资料').textContent).toContain('待确认使用条件');
    await click('恢复', row('待确认资料'));
    expect(mutation).toHaveBeenCalledTimes(1);
    expect(mutation.mock.calls[0][1]).toEqual({ space_ref: ref(1), source_ref: ref(23), action: 'restore' });
  } finally { await act(async () => root.unmount()); }
});

it('恢复提交遇到期限变化时保留拒绝并刷新当前资格', async () => {
  const { root, catalog, mutation, button, click, render, host } = setup();
  let restoreReason = 'available';
  catalog.mockImplementation(async view => catalogFixture(view, {
    items: view === 'space' || view === 'spaces' ? [{}] : view === 'recycle'
      ? [{ restore_reason: restoreReason, purge_after: '2099-01-01T00:00:00Z' }] : [],
  }));
  mutation.mockImplementationOnce(async () => {
    restoreReason = 'source_restore_window_expired';
    throw new BusinessWorkbenchApiError('提交时恢复已被拒绝', 'knowledge_command_conflict', '', 409);
  });
  try {
    await render(); catalog.mockClear();
    await click('恢复');
    expect(mutation).toHaveBeenCalledTimes(1);
    expect(catalog.mock.calls.filter(call => call[0] === 'recycle')).toHaveLength(1);
    expect(host.textContent).toContain('提交时恢复已被拒绝');
    expect(host.textContent).toContain('资料已超过恢复截止时间。');
    expect(button('恢复').disabled).toBe(true);
  } finally { await act(async () => root.unmount()); }
});

it('资料回收的待对账操作同步到保留的文件库视图，跨页查询不重复提交', async () => {
  const { client, host, root, mutation, observe, click, onOpenProcessing } = setup();
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ account_ref: '资料回收测试账户', capabilities: ['view', 'import', 'build', 'review_evaluation', 'confirm_use', 'configure_space_use', 'activate', 'recycle_restore', 'permanent_delete', 'share_source'], authorization_revision: 1, organization_context_ref: 'org_fixture', department_ref: 'department_fixture', role: 'platform_admin' as const, username: '资料回收测试账户',
    csrf_header: 'X-Workbench-CSRF', csrf_token: 'fixture', expires_at: 1800000000, idle_expires_at: 1800000000 }))));
  await client.session();
  mutation.mockRejectedValueOnce(new Error('连接中断'));
  const render = (trash: boolean) => act(async () => root.render(<>
    <section hidden={trash}><KnowledgeWorkbench client={client} route={{ page: 'sources' }} visible={!trash}
      selectedSpace={ref(1)} onSpaceChange={vi.fn()} onRouteChange={vi.fn()} onChooseFile={vi.fn()} /></section>
    {trash && <MaterialTrash client={client} spaceRef={ref(1)} onSpaceChange={vi.fn()} onOpenProcessing={onOpenProcessing} />}
  </>));
  try {
    await render(true); await click('恢复');
    const original = mutation.mock.calls[0][2].operation_ref;
    await render(false);
    expect(host.textContent).toContain('提交结果待核对'); expect(host.textContent).toContain(original);
    await click('查询原操作');
    expect(observe).toHaveBeenCalledWith(original, expect.any(AbortSignal)); expect(mutation).toHaveBeenCalledTimes(1);
    expect(host.textContent).not.toContain('提交结果待核对');
    await render(true);
    expect(host.querySelector('.material-trash')?.textContent).not.toContain('提交结果待核对');
    await click('处理中心', host.querySelector('.material-trash')!);
    expect(onOpenProcessing).toHaveBeenCalledWith(ref(1));
    expect(mutation).toHaveBeenCalledTimes(1);
  } finally { await act(async () => root.unmount()); }
});

it('原操作确认未受理后仅重传相同请求，授权拒绝后释放待对账状态', async () => {
  const { root, mutation, observe, click, render, button, host } = setup();
  mutation.mockRejectedValueOnce(new Error('连接中断')).mockRejectedValueOnce(new BusinessWorkbenchApiError('资料不可恢复', 'forbidden', '', 403));
  observe.mockRejectedValueOnce(new BusinessWorkbenchApiError('原操作未受理', 'missing', '', 404));
  try {
    await render(); await click('恢复'); expect(button('重传原请求').disabled).toBe(true);
    await click('查询原操作'); expect(button('重传原请求').disabled).toBe(false);
    await click('重传原请求'); expect(mutation.mock.calls[1]).toEqual(mutation.mock.calls[0]);
    expect(host.textContent).toContain('资料不可恢复'); expect(host.textContent).not.toContain('提交结果待核对');
  } finally { await act(async () => root.unmount()); }
});

it('回收页跳转到唯一处理中心并携带原操作，当前列表分页保持不变', async () => {
  const { client, root, catalog, mutation, host, click, render, onOpenProcessing } = setup();
  try {
    await render(); await click('下一页（每页 50 项）');
    await click('恢复');
    const reference = mutation.mock.calls[0][2].operation_ref;
    catalog.mockClear();
    await click('查看处理详情');
    expect(onOpenProcessing).toHaveBeenCalledWith(ref(1), reference);
    await click('处理中心');
    expect(onOpenProcessing).toHaveBeenLastCalledWith(ref(1));
    expect(host.textContent).toContain('第二页资料');
    expect(host.querySelector('dialog[aria-label="文件处理中心"]')).toBeNull();
    expect(client.processing).not.toHaveBeenCalled();
    expect(catalog).not.toHaveBeenCalled();
  } finally { await act(async () => root.unmount()); }
});
