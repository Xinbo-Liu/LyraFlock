/** 验证活动资料版本、候选预览、确认提交与审批权限的边界。 */
// @vitest-environment jsdom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { BusinessWorkbenchApiClient, BusinessWorkbenchApiError, type BootstrapData,
  type DefinitionView, type SessionView } from '../api/client';
import { mockBroadcastChannels, mockDialogMethods } from '../shared/browser.test-support';
import { catalogFixture, fixtureRef as ref, spaceFixture } from './catalog.test-support';
import { KnowledgeWorkbench } from './knowledgeSession.test-support';

const rule = { term: '采集时间', sheet: 'Data', column: '实测时间', aliases: ['采样时间'], excluded: ['预计时间'],
  basis: '手册第 3 节', valid_from: '2026-01-01', valid_until: '2026-12-31' };
const entry = { entry_id: 2, revision: 2, state: 'pending', mine: true, origin: 'agent', definition: rule } as const;
const view: DefinitionView = { enabled: false, entries: [], events: [], revision: 1 };
const active = { space_ref: ref(1), active_knowledge_version_ref: ref(7), observed_at: null, selected_sources: [],
  sources: [{ source_ref: ref(2), source_version_ref: ref(3), rights_valid: true }] };

async function setup(role: SessionView['role'] = 'member', organization = 'fixture-organization') {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  mockBroadcastChannels(); mockDialogMethods();
  const client = new BusinessWorkbenchApiClient();
  vi.spyOn(client, 'sessionIdentity', 'get').mockReturnValue({
    account_ref: 'reader', username: 'reader', role, capabilities: ['view', 'activate'], authorization_revision: 1,
    organization_context_ref: organization, department_ref: 'dept', csrf_header: '', csrf_token: '',
    expires_at: 1800000000, idle_expires_at: 1800000000,
  });
  vi.spyOn(client, 'bootstrap').mockResolvedValue({ knowledge_configured: true } as BootstrapData);
  const space = spaceFixture({ active_knowledge_version_ref: ref(7) });
  vi.spyOn(client, 'catalog').mockImplementation(async name => catalogFixture(name, {
    items: name === 'space' || name === 'spaces' ? [space] : ['source', 'source_versions'].includes(name) ? [{}] : []
  }));
  const inventory = vi.spyOn(client, 'activeSources').mockResolvedValue(active);
  const read = vi.spyOn(client, 'knowledgeDefinitions').mockResolvedValue(view);
  const write = vi.spyOn(client, 'changeKnowledgeDefinition').mockResolvedValue({ ...view, revision: 2, entries: [entry] });
  const host = document.createElement('div'), root = createRoot(host);
  document.body.append(host);
  const render = async (visible = true) => act(async () => root.render(<KnowledgeWorkbench client={client} visible={visible}
    selectedSpace={ref(1)} onSpaceChange={vi.fn()} onRouteChange={vi.fn()} onChooseFile={vi.fn()}
    route={{ page: 'document', section: 'versions', document: { sourceRef: ref(2), spaceRef: ref(1), label: '手册' } }} />));
  const find = (label: string) => [...host.querySelectorAll<HTMLButtonElement>('button')].find(button => button.textContent === label);
  const click = async (label: string) => {
    const button = find(label);
    if (!button) throw Error('缺少按钮 ' + label);
    await act(async () => button.click());
  };
  await render();
  return { root, read, write, host, render, find, click, inventory };
}
afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); document.body.replaceChildren(); });

it('智能体建议在本地提取和预览，明确提交只传核对过的字段，响应丢失沿用操作号', async () => {
  const { root, read, write, host, click, find } = await setup();
  try {
    expect(read).not.toHaveBeenCalled();
    await click('查看业务口径');
    expect(read).toHaveBeenCalledWith(ref(1), ref(2), ref(3), expect.any(AbortSignal));
    expect(find('开启空间试点')).toBeUndefined();
    await click('录入智能体建议');
    const text = host.querySelector<HTMLTextAreaElement>('.definition-editor textarea')!;
    text.value = '对话：私人内容\n业务概念：采集时间\n工作表：Data\n目标表头：实测时间\n定义依据：草稿\n'
      + '别名：采样时间\n排除表头：预计时间\n起始日期：2026-01-01\n截止日期：2026-12-31';
    await click('提取到表单');
    const basis = host.querySelector<HTMLInputElement>('input[name=basis]')!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(basis, rule.basis);
      basis.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await click('预览候选');
    expect(host.textContent).toContain(rule.basis);
    expect(host.textContent).not.toContain('私人内容');
    expect(write).not.toHaveBeenCalled();
    write.mockRejectedValueOnce(new TypeError('NetworkError'));
    await click('提交候选'); await click('重传原操作');
    expect(write.mock.calls[0].slice(0, 4)).toEqual([ref(1), ref(2), ref(3), {
      action: 'submit', operation_ref: expect.any(String), expected_revision: 1, definition: rule, origin: 'agent'
    }]);
    expect(write.mock.calls[1][3]).toEqual(write.mock.calls[0][3]);
    expect(find('发布')).toBeUndefined();
    await click('修订'); await click('预览候选'); await click('提交修订');
    expect(write.mock.calls[2][3]).toEqual({ action: 'revise', operation_ref: expect.any(String),
      expected_revision: 2, entry_id: 2, definition: rule });
    await click('撤销'); await click('确认撤销');
    expect(write.mock.calls[3][3]).toMatchObject({ action: 'withdraw', entry_id: 2 });
  } finally { await act(async () => root.unmount()); }
});

it('手动候选校验日期和排除项，修订操作不能修改已发布的他人口径', async () => {
  const { root, read, write, click, host, find } = await setup();
  try {
    read.mockResolvedValue({ ...view, entries: [{ ...entry, state: 'published', mine: false }] });
    await click('查看业务口径');
    expect(host.textContent).toContain(rule.term);
    expect(find('修订')).toBeUndefined();
    expect(find('撤销')).toBeUndefined();
    await click('手动填写口径');
    const fill = async (name: string, value: string) => act(async () => {
      const input = host.querySelector<HTMLInputElement>(`input[name=${name}]`)!;
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, value);
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
    for (const [key, value] of Object.entries(rule)) await fill(key, String(value));
    await fill('excluded', rule.column);
    await click('预览候选');
    expect(host.textContent).toContain('目标表头不能列入排除项');
    await fill('excluded', rule.excluded[0]); await fill('valid_until', '2025-12-31');
    await click('预览候选');
    expect(host.textContent).toContain('截止日期不能早于起始日期');
    expect(write).not.toHaveBeenCalled();
    await fill('valid_until', rule.valid_until);
    await click('预览候选'); await click('提交候选');
    expect(write.mock.calls[0][3]).toEqual({ expected_revision: 1, operation_ref: expect.any(String),
      action: 'submit', origin: 'user', definition: rule });
  } finally { await act(async () => root.unmount()); }
});

it.each([
  ['organization_admin', 'fixture-organization', true, false],
  ['organization_admin', 'other', false, false],
  ['platform_admin', 'other', true, true],
] as const)('按管理员范围展示审批、操作记录和试点开关 %s %s', async (role, organization, admin, platform) => {
  const { root, read, write, click, find, host } = await setup(role, organization);
  try {
    read.mockResolvedValue({ ...view, entries: [{ ...entry, mine: false }], events: [
      { action: 'submit', entry_id: 2, revision: 2, recorded_at: '2026-09-01T00:00:00Z' }
    ], revision: 2 });
    await click('查看业务口径');
    expect(Boolean(find('开启空间试点'))).toBe(platform);
    expect(host.textContent?.includes('最近变更记录')).toBe(admin);
    expect(host.textContent?.includes(rule.term)).toBe(admin);
    for (const label of ['发布', '拒绝', '修订', '撤销']) expect(Boolean(find(label))).toBe(admin);
    if (!admin) return;
    if (platform) {
      await click('开启空间试点'); await click('确认开启空间试点');
      expect(write.mock.calls[0][3]).toEqual({ expected_revision: 2, action: 'enable', operation_ref: expect.any(String) });
      await click('重新读取口径');
    }
    await click('发布');
    write.mockRejectedValueOnce(new BusinessWorkbenchApiError('拒绝', 'management_access_denied', '', 403));
    await click('确认发布');
    expect(write.mock.calls.at(-1)![3]).toEqual({ expected_revision: 2, entry_id: 2, action: 'publish', operation_ref: expect.any(String) });
    expect(host.textContent).not.toContain(rule.term);
    expect(host.textContent).toContain('权限已变化');
  } finally { await act(async () => root.unmount()); }
});

it('活动版本切换后忽略迟到结果，撤权通知清空候选，资料不可用时收起入口', async () => {
  const { root, inventory, read, click, host, find } = await setup();
  try {
    let resolve!: (value: DefinitionView) => void;
    read.mockReturnValueOnce(new Promise(done => { resolve = done; }));
    await click('查看业务口径');
    const signal = read.mock.calls[0][3];
    inventory.mockResolvedValue({ ...active, sources: [{ ...active.sources[0], source_version_ref: ref(4) }] });
    await act(async () => { window.dispatchEvent(new Event('focus')); });
    expect(signal?.aborted).toBe(true);
    await act(async () => resolve({ ...view, entries: [entry] }));
    expect(host.textContent).not.toContain(rule.term);
    await click('查看业务口径');
    expect(read.mock.calls[1][2]).toBe(ref(4));
    await click('手动填写口径');
    const channel = new BroadcastChannel('lyraflock-workbench-data');
    await act(async () => channel.postMessage('access_changed'));
    channel.close();
    expect(host.querySelector('.definition-editor')).toBeNull();
    inventory.mockResolvedValue({ ...active, sources: [{ ...active.sources[0], rights_valid: false }] });
    await act(async () => { window.dispatchEvent(new Event('focus')); });
    expect(find('查看业务口径')).toBeUndefined();
  } finally { await act(async () => root.unmount()); }
});
