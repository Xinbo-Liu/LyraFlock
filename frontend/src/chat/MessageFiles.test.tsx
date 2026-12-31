/** 验证文档搜索、选择与撤销、智能体范围提示，以及目录版本和权限变化后的核对。 */
// @vitest-environment jsdom
import { act, type ComponentProps } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { mockBroadcastChannels, mockDialogMethods } from '../shared/browser.test-support';
import { catalogFixture } from '../knowledge/catalog.test-support';
import { BusinessWorkbenchApiClient, BusinessWorkbenchApiError, type ActiveSourcesView, type MessageKnowledge, type SelectedSourceSummary } from '../api/client';
import { MessageFiles } from './MessageFiles';

const source = (index: number): SelectedSourceSummary => ({ source_ref: `source-${String(index).padStart(3, '0')}`,
  source_label: `项目文件 ${index}.docx`, current_source_version_ref: `version-${index}`, state: 'readable',
  rights_state: 'confirmed', active_rights_state: 'confirmed', active_rights_valid: true });
function setup(count = 3, initial: MessageKnowledge = { mode: 'auto' }) {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  mockBroadcastChannels();
  mockDialogMethods({ dispatchCloseEvent: true });
  const client = new BusinessWorkbenchApiClient();
  const items = Array.from({ length: count }, (_, index) => source(index + 1));
  const snapshot = (refs: string[] = [], spaceRef = 'space', version = 'knowledge-version'): ActiveSourcesView => ({
    space_ref: spaceRef, active_knowledge_version_ref: version, observed_at: '2026-10-10T00:00:00Z',
    sources: items.map(item => ({ source_ref: item.source_ref, source_version_ref: item.current_source_version_ref!,
      rights_valid: item.active_rights_valid })),
    selected_sources: refs.map(ref => items.find(item => item.source_ref === ref) ?? { ...source(0), source_ref: ref,
      source_label: '已失效的原文档', active_rights_valid: false })
  });
  const catalog = vi.spyOn(client, 'catalog').mockResolvedValue(catalogFixture('spaces', { items: [
    { space_ref: 'space', state: 'active', active_knowledge_version_ref: 'knowledge-version' },
    { space_ref: 'other', state: 'active', active_knowledge_version_ref: 'other-version' }
  ], next_after_ref: null }));
  const active = vi.spyOn(client, 'activeSources').mockImplementation(async (space, refs) => snapshot(refs, space));
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  let value = initial;
  let props: Partial<ComponentProps<typeof MessageFiles>> = {};
  const change = vi.fn((next: MessageKnowledge) => { value = next; render(); });
  const render = () => root.render(<MessageFiles client={client} conversationId="conversation" settingsOpen value={value}
    onChange={change} disabled={false} queryAvailable openLibrary={vi.fn()} {...props} />);
  const mount = () => act(async () => render());
  const rerender = (updates: Partial<ComponentProps<typeof MessageFiles>>) => act(async () => { props = { ...props, ...updates }; render(); });
  const click = (label: string) => act(async () => {
    const button = [...host.querySelectorAll<HTMLButtonElement>('button')].find(item => item.textContent === label);
    expect(button, `缺少按钮：${label}`).toBeTruthy(); button!.click();
  });
  const selectSpace = (spaceRef: string) => act(async () => {
    const select = host.querySelector<HTMLSelectElement>('select')!;
    select.value = spaceRef; select.dispatchEvent(new Event('change', { bubbles: true }));
  });
  const search = (text: string) => act(async () => {
    const input = host.querySelector<HTMLInputElement>('input[type="search"]')!;
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, text);
    input.dispatchEvent(new Event('input', { bubbles: true }));
  });
  const check = (index = 0) => act(async () => host.querySelectorAll<HTMLInputElement>('input[type="checkbox"]')[index].click());
  const open = async () => { await click('选择文档'); await selectSpace('space'); };
  return { client, active, catalog, items, snapshot, host, root, change, mount, rerender, click, selectSpace, search, check, open };
}
afterEach(() => {
  vi.restoreAllMocks(); vi.unstubAllGlobals(); document.body.replaceChildren();
});

it('检索说明默认收起，在选文档对话框内按需阅读，退出说明保留勾选和焦点', async () => {
  const { host, root, mount, open, check, change } = setup();
  try {
    await mount();
    const usage = host.querySelector<HTMLDetailsElement>('details.usage-note')!;
    expect(usage.open).toBe(false);
    expect(usage.querySelector('summary')?.textContent).toBe('自动选择资料');
    await open(); await check();
    const dialog = host.querySelector('dialog')!;
    const help = dialog.querySelector<HTMLButtonElement>('[aria-label="文档检索范围说明"]')!;
    expect(dialog.querySelector('[role="note"]')).toBeNull();
    await act(async () => help.click());
    expect(dialog.querySelector('[role="note"]')?.textContent).toContain('勾选文档可缩小检索范围');
    const escape = new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true });
    await act(async () => { help.dispatchEvent(escape); });
    expect(escape.defaultPrevented).toBe(true);
    expect(document.activeElement).toBe(help);
    expect(dialog.querySelector('[role="note"]')).toBeNull();
    expect(dialog.querySelector('input:checked')).not.toBeNull();
    expect(change).not.toHaveBeenCalled();
  } finally { await act(async () => root.unmount()); }
});

it('复选框支持多选，搜索不丢选择，取消不应用，清空后恢复所选空间的完整检索', async () => {
  const { host, root, change, mount, rerender, open, search, check, click } = setup();
  try {
    await mount(); expect(host.textContent).toContain('有近期附件时按需回看附件，否则自动检索');
    await rerender({ hasStagedFiles: true });
    expect(host.textContent).toContain('本次使用会话附件；如需同时检索已发布资料，请选择知识空间');
    await open(); await check(); await search('项目文件 2'); await check();
    expect(host.textContent).toContain('已勾选 2 / 50'); expect(change).not.toHaveBeenCalled();
    expect(host.querySelector('.message-files-hidden')?.textContent).toContain('项目文件 1.docx');
    expect(host.querySelector('.message-files-hidden')?.textContent).not.toContain('项目文件 2.docx');
    await click('应用选择');
    expect(change).toHaveBeenLastCalledWith({ mode: 'auto', space_ref: 'space', source_refs: ['source-001', 'source-002'] });
    expect(host.querySelector('.message-files-applied summary')?.textContent).toBe('已选 2 份文档');
    expect(host.querySelector('.message-files-applied')?.textContent).toContain('项目文件 1.docx');
    await click('选择文档'); await click('清空选择');
    expect(host.querySelector('.message-files-actions')?.textContent).toContain('应用后恢复自动模式，可按需检索该空间内全部可见的已发布资料');
    await click('取消');
    expect(host.querySelector('.message-files-applied summary')?.textContent).toBe('已选 2 份文档');
    expect(change).toHaveBeenCalledTimes(1);
    await click('选择文档'); await click('清空选择'); await click('应用选择');
    expect(change).toHaveBeenLastCalledWith({ mode: 'auto', space_ref: 'space' });
    expect(host.querySelector('.message-files-applied')).toBeNull();
  } finally { await act(async () => root.unmount()); }
});

it('受限智能体在移除、清空、应用和帮助中都说明绑定上限，关闭检索后不再提示自动检索', async () => {
  const { host, root, rerender, open, click, check, change } = setup();
  const scope = '仅在智能体绑定且当前有权查看的范围内按需检索';
  try {
    await rerender({ restricted: true });
    expect(host.querySelector('.usage-note p')?.textContent).toContain(scope);
    await open(); await check(); await click('应用选择');
    expect(host.querySelector('.message-files-applied p')?.textContent).toContain(scope);
    await click('移除');
    expect(change).toHaveBeenLastCalledWith({ mode: 'auto', space_ref: 'space' });
    expect(host.querySelector('.message-files > span')?.textContent).toContain(scope);
    await click('选择文档'); await check(); await click('清空选择');
    await act(async () => host.querySelector<HTMLButtonElement>('[aria-label="文档检索范围说明"]')!.click());
    expect(host.querySelector('[role="note"]')?.textContent).toContain(scope);
    expect(host.querySelector('.document-status')?.textContent).toContain('智能体绑定且当前有权查看');
    expect(host.querySelector('.message-files-actions')?.textContent).toContain(scope);
    expect(host.textContent).not.toMatch(/全部可见|全部已发布/);
    await click('应用选择');
    expect(change).toHaveBeenLastCalledWith({ mode: 'auto', space_ref: 'space' });
    expect(host.querySelector('.message-files > span')?.textContent).toContain(scope);
    await click('关闭资料检索');
    expect(host.querySelector('.message-files > span')?.textContent).toBe('资料检索已关闭');
    await click('开启资料检索');
    await rerender({ restricted: false });
    expect(host.querySelector('.message-files > span')?.textContent).toContain('空间内全部可见的已发布资料');
    expect(host.textContent).not.toContain(scope);
  } finally { await act(async () => root.unmount()); }
});

it('编辑智能体时不选文档表示绑定整个空间，不显示本条消息的自动检索提示', async () => {
  const { host, root, rerender, click, selectSpace, change } = setup();
  try {
    await rerender({ binding: true });
    await click('绑定空间或文档'); await selectSpace('space');
    expect(host.querySelector('.document-status')?.textContent).toContain('绑定整个空间');
    expect(host.textContent).not.toMatch(/恢复自动模式|关闭资料检索/);
    await click('应用选择');
    expect(change).toHaveBeenCalledWith({ mode: 'auto', space_ref: 'space' }, expect.any(String));
  } finally { await act(async () => root.unmount()); }
});

it('资料检索可显式关闭并重新开启 AUTO', async () => {
  const { host, root, mount, click, change } = setup(3, { mode: 'auto', space_ref: 'space' });
  try {
    await mount(); await click('关闭资料检索');
    expect(change).toHaveBeenLastCalledWith({ mode: 'disabled' });
    expect(host.textContent).toContain('资料检索已关闭');
    await click('开启资料检索');
    expect(change).toHaveBeenLastCalledWith({ mode: 'auto', space_ref: 'space' });
  } finally { await act(async () => root.unmount()); }
});

it.each([false, true])('补充版本按文件去重并保留全部资料版本的变化核对（当前版在前：%s）', async currentFirst => {
  const { active, snapshot, host, root, mount, open, check, click, change } = setup(1);
  let supplement = 'supplement-version';
  active.mockImplementation(async (space, refs = []) => {
    const result = snapshot(refs, space);
    const extra = { source_ref: 'source-001', source_version_ref: supplement, rights_valid: true };
    result.sources = currentFirst ? [...result.sources, extra] : [extra, ...result.sources];
    return result;
  });
  try {
    await mount(); await open();
    expect(host.querySelectorAll('input[type="checkbox"]')).toHaveLength(1);
    expect(host.querySelector('.message-files-list')?.textContent).toContain('多个文件版本已收录');
    expect(host.querySelector('.message-files-list')?.textContent).not.toContain('新版未收录');
    await check(); supplement = 'changed-supplement-version'; await click('应用选择');
    expect(change).not.toHaveBeenCalled();
    expect(host.textContent).toContain('活动版本状态已变化，请核对刷新后的选择再应用');
    await click('应用选择');
    expect(change).toHaveBeenLastCalledWith({ mode: 'auto', space_ref: 'space', source_refs: ['source-001'] });
    expect(host.querySelector('.message-files-applied summary')?.textContent).toBe('已选 1 份文档');
  } finally { await act(async () => root.unmount()); }
});

it.each(['conversation', 'client'] as const)('关闭后切换%s不会恢复另一个范围的空间', async scope => {
  const { root, mount, click, rerender, change } = setup(3, { mode: 'auto', space_ref: 'space-A' });
  try {
    await mount(); await click('关闭资料检索');
    expect(change).toHaveBeenLastCalledWith({ mode: 'disabled' });
    await rerender(scope === 'conversation' ? { conversationId: 'conversation-B' }
      : { client: new BusinessWorkbenchApiClient() });
    await click('开启资料检索');
    expect(change).toHaveBeenLastCalledWith({ mode: 'auto' });
  } finally { await act(async () => root.unmount()); }
});

it('名称检索覆盖首批之外，读取完成前显示进度且不宣称无结果', async () => {
  const { active, snapshot, items, host, root, mount, open, search, check, click, change } = setup(61);
  items[60].source_label = 'Final BUDGET.xlsx';
  let finish!: (value: ActiveSourcesView) => void;
  let fail!: (reason: unknown) => void;
  active.mockImplementation(async (space, refs = []) => refs.length > 1 && refs.includes('source-061')
    ? new Promise((resolve, reject) => { finish = resolve; fail = reject; }) : snapshot(refs, space));
  try {
    await mount(); await open();
    await act(async () => fail(new BusinessWorkbenchApiError('暂时无法读取', 'unavailable', '', 503)));
    expect(host.querySelector('.message-files-list')?.textContent).toContain('项目文件 1.docx');
    await click('刷新目录');
    await act(async () => fail(new BusinessWorkbenchApiError('目录当前不可查看', 'forbidden', '', 403)));
    expect(host.querySelector('.message-files-list')?.textContent).not.toContain('项目文件 1.docx');
    expect(host.querySelectorAll('input[type="checkbox"]')).toHaveLength(0);
    expect(host.textContent).not.toContain('当前没有可显示的文档');
    await click('刷新目录'); await search('budget');
    expect(host.textContent).toContain('50 / 61'); expect(host.textContent).not.toContain('没有匹配名称');
    await act(async () => finish(snapshot(items.slice(50).map(item => item.source_ref))));
    expect(host.querySelector('.message-files-list')?.textContent).toContain('Final BUDGET.xlsx');
    await check(); await click('应用选择'); expect(change).toHaveBeenLastCalledWith({ mode: 'auto',
      space_ref: 'space', source_refs: ['source-061'] });
    expect(active.mock.calls.every(([, refs]) => (refs?.length ?? 0) <= 50)).toBe(true);
  } finally { await act(async () => root.unmount()); }
});

it.each([false, true])('当前版目录不可见不阻断后续批次，已选旧版权利有效=%s', async rightsValid => {
  const { active, snapshot, items, host, root, mount, search, check, click, change } = setup(51, {
    mode: 'auto', space_ref: 'space', source_refs: ['source-001'] });
  items[50].source_label = '后续批次预算.xlsx';
  active.mockImplementation(async (space, refs = []) => {
    const result = snapshot(refs, space);
    result.sources[0].source_version_ref = 'visible-active-old-version';
    result.sources[0].rights_valid = rightsValid;
    result.selected_sources = result.selected_sources.filter(item => item.source_ref !== 'source-001');
    return result;
  });
  try {
    await mount(); await click('选择文档'); await search('后续批次预算');
    expect(host.querySelector('.message-files-list')?.textContent).toContain('后续批次预算.xlsx');
    expect(host.textContent).not.toContain('文件目录未完整读取');
    expect(host.querySelector('.message-files-applied')?.textContent)
      .toContain(rightsValid ? '活动版本可用，目录名称暂不可读' : '状态暂不可核对');
    expect(host.textContent).not.toContain('项目文件 1.docx');
    await check();
    expect([...host.querySelectorAll<HTMLButtonElement>('button')].find(item => item.textContent === '应用选择')?.disabled).toBe(!rightsValid);
    expect(change).not.toHaveBeenCalled();
    if (!rightsValid) { await click('清空选择'); await check(); }
    await click('应用选择');
    expect(change).toHaveBeenLastCalledWith({ mode: 'auto', space_ref: 'space',
      source_refs: rightsValid ? ['source-001', 'source-051'] : ['source-051'] });
  } finally { await act(async () => root.unmount()); }
});

it('跨页保留勾选，同名文档以标识区分，最多选择 50 份', async () => {
  const { items, host, root, mount, open, click, check, search, change } = setup(51);
  items[0].source_label = '同名.docx'; items[20].source_label = '同名.docx';
  try {
    await mount(); await open(); await check(); await click('下一页文档'); await check();
    await click('上一页文档'); expect(host.querySelector<HTMLInputElement>('input[type="checkbox"]')?.checked).toBe(true);
    expect(host.querySelectorAll('.message-files-source small')).toHaveLength(1);
    await search('同名'); expect(host.querySelectorAll('input[type="checkbox"]')).toHaveLength(2);
    expect([...host.querySelectorAll('.message-files-source small')].map(label => label.textContent))
      .toEqual(['文档标识 · urce-001', '文档标识 · urce-021']);
    expect(new Set([...host.querySelectorAll('input[type="checkbox"]')].map(item => item.getAttribute('aria-label'))).size).toBe(2);
    await search(''); await click('清空选择');
    for (let page = 0; page < 3; page += 1) {
      const limit = page === 2 ? 10 : 20;
      for (let index = 0; index < limit; index += 1) await check(index);
      if (page < 2) await click('下一页文档');
    }
    expect(host.textContent).toContain('已勾选 50 / 50');
    expect([...host.querySelectorAll<HTMLInputElement>('input[type="checkbox"]')].filter(item => !item.checked).every(item => item.disabled)).toBe(true);
    await click('应用选择'); expect(change.mock.calls.at(-1)?.[0].source_refs).toHaveLength(50);
  } finally { await act(async () => root.unmount()); }
});

it('切换空间清空弹窗草稿，空间分页不影响已应用选择', async () => {
  const { host, root, mount, open, check, selectSpace, click, change, catalog } = setup();
  try {
    await mount(); await open(); await check(); await selectSpace('other');
    expect(host.textContent).toContain('已勾选 0 / 50'); await check(); await click('应用选择');
    expect(change).toHaveBeenLastCalledWith({ mode: 'auto', space_ref: 'other', source_refs: ['source-001'] });
    catalog.mockImplementation(async (view, query) => catalogFixture(view, { items: [{ space_ref: query?.after_ref ? 'later' : 'other',
      state: 'active', active_knowledge_version_ref: 'version' }], next_after_ref: query?.after_ref ? 'last-cursor' : 'cursor' }));
    await click('选择文档'); await click('下一页空间'); await click('返回空间首页');
    expect(host.querySelector<HTMLInputElement>('input[type="checkbox"]')?.checked).toBe(true);
    await click('下一页空间');
    catalog.mockRejectedValueOnce(new BusinessWorkbenchApiError('读取暂不可用', 'unavailable', '', 503));
    await click('刷新目录');
    expect(host.querySelector('option[value="later"]')).not.toBeNull();
    for (const status of [403, 404]) {
      catalog.mockRejectedValueOnce(new BusinessWorkbenchApiError('目录当前不可查看', 'unavailable', '', status));
      await click('刷新目录');
      expect(host.querySelector('option[value="later"]')).toBeNull();
      expect([...host.querySelectorAll('.message-files-paging button')]
        .filter(button => ['返回空间首页', '下一页空间'].includes(button.textContent ?? ''))).toHaveLength(0);
      await click('刷新目录');
      expect(catalog).toHaveBeenLastCalledWith('spaces', { after_ref: undefined }, expect.any(AbortSignal));
      expect(host.querySelector('option[value="other"]')).not.toBeNull();
      await click('下一页空间');
    }
    expect(host.querySelector<HTMLInputElement>('input[type="checkbox"]')?.checked).toBe(true);
    await click('取消'); expect(change).toHaveBeenCalledTimes(1);
    catalog.mockRejectedValueOnce(new BusinessWorkbenchApiError('首页暂不可读取', 'unavailable', '', 503));
    await click('选择文档');
    expect(catalog).toHaveBeenLastCalledWith('spaces', { after_ref: undefined }, expect.any(AbortSignal));
    await click('刷新目录');
    expect(catalog).toHaveBeenLastCalledWith('spaces', { after_ref: undefined }, expect.any(AbortSignal));
    expect(host.querySelector('option[value="other"]')).not.toBeNull();
    expect(host.querySelector<HTMLInputElement>('input[type="checkbox"]')?.checked).toBe(true);
    expect(change).toHaveBeenCalledTimes(1);
  } finally { await act(async () => root.unmount()); }
});

it.each(['cancel', 'conversation', 'client', 'settings', 'disabled', 'account'] as const)('目录读取在 %s 后取消，迟到结果不恢复草稿', async changeScope => {
  const { active, snapshot, host, root, mount, open, click, rerender, change } = setup();
  let finish!: (value: ActiveSourcesView) => void;
  active.mockImplementation(() => new Promise(resolve => { finish = resolve; }));
  try {
    await mount(); await open(); const signal = active.mock.calls.at(-1)?.[2];
    if (changeScope === 'cancel') await click('取消');
    else if (changeScope === 'account') await act(async () => {
      const channel = new BroadcastChannel('lyraflock-workbench-account'); channel.postMessage('changed'); channel.close();
    });
    else await rerender(changeScope === 'conversation' ? { conversationId: 'next-conversation' }
      : changeScope === 'client' ? { client: new BusinessWorkbenchApiClient() }
        : changeScope === 'settings' ? { settingsOpen: false } : { disabled: true });
    expect(signal?.aborted).toBe(true);
    await act(async () => finish(snapshot(['source-001'])));
    expect(host.querySelector<HTMLDialogElement>('dialog')?.open).toBe(false);
    expect(host.querySelectorAll('input[type="checkbox"]')).toHaveLength(0);
    expect(change).not.toHaveBeenCalled();
  } finally { await act(async () => root.unmount()); }
});

it.each(['version', 'rights'] as const)('活动 %s 变化重新扫描，失效原选择必须移除后才能应用', async changed => {
  const { active, snapshot, items, host, root, mount, click, change } = setup(2, {
    mode: 'auto', space_ref: 'space', source_refs: ['missing-source'] });
  let fullReads = 0;
  active.mockImplementation(async (space, refs = []) => {
    if (refs.length === 0) fullReads += 1;
    const initial = fullReads === 1 && refs.length === 0;
    const result = snapshot(refs, space, changed === 'version' && initial ? 'old-version' : 'new-version');
    if (changed === 'rights') {
      result.sources[0].rights_valid = initial;
      result.selected_sources = result.selected_sources.map(item => item.source_ref === 'source-001'
        ? { ...item, active_rights_valid: initial } : item);
    }
    return result;
  });
  items[1].current_source_version_ref = 'next-source-version';
  try {
    await mount(); await click('选择文档');
    expect(fullReads).toBe(2); expect(host.textContent).toContain('活动版本状态已变化，已重新核对');
    expect(host.querySelector('[aria-label="失效的已选文档"]')?.textContent).toContain('已失效的原文档');
    expect([...host.querySelectorAll<HTMLButtonElement>('button')].find(item => item.textContent === '应用选择')?.disabled).toBe(true);
    await click('移除失效文档'); await click('应用选择');
    expect(change).toHaveBeenLastCalledWith({ mode: 'auto', space_ref: 'space' });
  } finally { await act(async () => root.unmount()); }
});

it('目录失败不输出无结果，刷新后恢复；撤权禁选且活动旧版明确标注', async () => {
  const { active, snapshot, items, host, root, mount, open, click } = setup();
  items[0].active_rights_valid = false; items[1].current_source_version_ref = 'newer-version';
  active.mockImplementationOnce(() => Promise.reject(new Error('network')));
  const readSnapshot = (refs: string[], space: string) => {
    const result = snapshot(refs, space); result.sources[1].source_version_ref = 'still-active-old-version'; return result;
  };
  active.mockImplementation(async (space, refs = []) => readSnapshot(refs, space));
  try {
    await mount(); await open(); expect(host.textContent).toContain('文件目录未完整读取');
    expect(host.textContent).not.toContain('当前没有可显示的文档');
    await click('刷新目录'); expect(host.querySelectorAll('input[type="checkbox"]')).toHaveLength(3);
    expect(host.querySelector<HTMLInputElement>('input[type="checkbox"]')?.disabled).toBe(true);
    expect(host.textContent).toContain('访问权限或使用条件已失效'); expect(host.textContent).toContain('活动旧版仍可使用');
    items[2].state = 'recycled';
    await act(async () => { const channel = new BroadcastChannel('lyraflock-workbench-data'); channel.postMessage('revoked'); channel.close(); });
    expect(host.querySelectorAll<HTMLInputElement>('input[type="checkbox"]')[2].disabled).toBe(true);
    expect(host.textContent).toContain('文件当前不可读取');
  } finally { await act(async () => root.unmount()); }
});

it.each([true, false])('同来源的多个资料版本以各自权利标注可用性，当前版本有效=%s', async currentValid => {
  const { active, snapshot, host, root, mount, open } = setup(1);
  active.mockImplementation(async (space, refs = []) => {
    const result = snapshot(refs, space);
    result.sources[0].rights_valid = currentValid;
    result.sources.push({ source_ref: 'source-001', source_version_ref: 'old-version', rights_valid: !currentValid });
    return result;
  });
  try {
    await mount(); await open();
    expect(host.querySelector<HTMLInputElement>('input[type="checkbox"]')?.disabled).toBe(false);
    expect(host.textContent?.includes('活动旧版仍可使用，当前版暂不可用')).toBe(!currentValid);
    expect(host.textContent?.includes('当前文件版本可用')).toBe(currentValid);
  } finally { await act(async () => root.unmount()); }
});

it.each(['valid', 'false', 'unknown', 'missing', 'unavailable'] as const)(
  '已选资料的名称不可见时仅按已收录的有效资料版本保留通用标识（%s）', async memberState => {
    const { active, snapshot, host, root, rerender, click, change } = setup(1, {
      mode: 'auto', space_ref: 'space', source_refs: ['source-001'] });
    const ready = vi.fn();
    active.mockImplementation(async (space, refs = []) => {
      if (memberState === 'unavailable') throw new Error('network');
      const result = snapshot(refs, space);
      result.selected_sources = [];
      if (memberState === 'false') result.sources[0].rights_valid = false;
      if (memberState === 'unknown') Reflect.deleteProperty(result.sources[0], 'rights_valid');
      if (memberState === 'missing') result.sources = [];
      return result;
    });
    try {
      await rerender({ onSelectionReadinessChange: ready });
      expect(ready).toHaveBeenCalledWith(false, true);
      expect(ready).toHaveBeenLastCalledWith(memberState === 'valid', false);
      expect(host.textContent).toContain('文档 urce-001');
      expect(host.textContent).not.toContain('项目文件 1.docx');
      if (memberState === 'valid') expect(host.textContent).toContain('活动版本可用，目录名称暂不可读');
      await click('选择文档');
      expect(host.querySelectorAll('input[type="checkbox"]')).toHaveLength(0);
      const apply = [...host.querySelectorAll<HTMLButtonElement>('button')].find(button => button.textContent === '应用选择')!;
      expect(apply.disabled).toBe(memberState !== 'valid');
      if (memberState === 'valid') {
        await click('应用选择');
        expect(change).toHaveBeenLastCalledWith({ mode: 'auto', space_ref: 'space', source_refs: ['source-001'] });
      }
    } finally { await act(async () => root.unmount()); }
  });

it('选文档默认按需检索，明确要求引用后重新应用和移除部分文件不降级', async () => {
  const { host, root, change, mount, rerender, open, check, click } = setup();
  const toggle = () => host.querySelector<HTMLButtonElement>('.message-files-tools [aria-pressed]');
  try {
    await mount();
    expect(toggle()).toBeNull();
    await open(); await check(); await check(1); await click('应用选择');
    expect(change).toHaveBeenLastCalledWith({ mode: 'auto', space_ref: 'space', source_refs: ['source-001', 'source-002'] });
    await click('须引用资料');
    expect(toggle()?.getAttribute('aria-pressed')).toBe('true');
    await click('选择文档'); await click('应用选择');
    expect(change).toHaveBeenLastCalledWith({ mode: 'required', space_ref: 'space', source_refs: ['source-001', 'source-002'] });
    await click('移除');
    expect(change).toHaveBeenLastCalledWith({ mode: 'required', space_ref: 'space', source_refs: ['source-002'] });
    await rerender({ disabled: true });
    expect(toggle()?.disabled).toBe(true);
    await rerender({ disabled: false });
    await click('须引用资料');
    expect(change).toHaveBeenLastCalledWith({ mode: 'auto', space_ref: 'space', source_refs: ['source-002'] });
    await click('须引用资料'); await click('移除');
    expect(change).toHaveBeenLastCalledWith({ mode: 'auto', space_ref: 'space' });
    expect(toggle()).toBeNull();
  } finally { await act(async () => root.unmount()); }
});

it('重新编辑既有的查证任务时保留明确模式', async () => {
  const initial: MessageKnowledge = { mode: 'required', space_ref: 'space', source_refs: ['source-001'] };
  const { root, change, mount, click } = setup(1, initial);
  try {
    await mount(); await click('选择文档'); await click('应用选择');
    expect(change).toHaveBeenLastCalledWith(initial);
  } finally { await act(async () => root.unmount()); }
});

it('移除最后一份已应用文档恢复同空间完整检索，输入范围锁定时无法修改', async () => {
  const { host, root, mount, click, rerender, change } = setup(1, { mode: 'auto', space_ref: 'space', source_refs: ['source-001'] });
  try {
    await mount(); await rerender({ disabled: true });
    expect(host.querySelector<HTMLButtonElement>('.message-files-trigger')?.disabled).toBe(true);
    expect(host.querySelector<HTMLButtonElement>('.message-files-applied button')?.disabled).toBe(true);
    expect(host.querySelector('.message-files-applied')?.textContent).toContain('移除后恢复自动模式，可按需检索该空间内全部可见的已发布资料');
    await rerender({ disabled: false }); await click('移除');
    expect(change).toHaveBeenLastCalledWith({ mode: 'auto', space_ref: 'space' });
  } finally { await act(async () => root.unmount()); }
});

it('未指定单份文档时也重核空间，撤权或未启用版本不会改成默认范围', async () => {
  const { active, snapshot, host, root, rerender, click, change } = setup(1, { mode: 'auto', space_ref: 'space' });
  const ready = vi.fn();
  active.mockRejectedValueOnce(new BusinessWorkbenchApiError('空间不可访问', 'PERMISSION_DENIED', '', 403))
    .mockResolvedValueOnce({ ...snapshot(), active_knowledge_version_ref: null });
  try {
    await rerender({ settingsOpen: false, onSelectionReadinessChange: ready });
    expect(active).toHaveBeenCalledWith('space', [], expect.any(AbortSignal));
    expect(ready).toHaveBeenLastCalledWith(false, false);
    await rerender({ settingsOpen: true });
    await click('刷新资料状态');
    expect(ready).toHaveBeenLastCalledWith(false, false);
    expect(host.textContent).toContain('空间内全部可见的已发布资料');
    expect(change).not.toHaveBeenCalled();
    await click('刷新资料状态');
    expect(ready).toHaveBeenLastCalledWith(true, false);
    expect(change).not.toHaveBeenCalled();
  } finally { await act(async () => root.unmount()); }
});

it('活动资料的使用条件或收录版本失效时报告不可发送', async () => {
  const { items, root, rerender } = setup(1, { mode: 'auto', space_ref: 'space', source_refs: ['source-001'] });
  const onSelectionReadinessChange = vi.fn(); items[0].active_rights_valid = false;
  try {
    await rerender({ settingsOpen: false, onSelectionReadinessChange });
    expect(onSelectionReadinessChange).toHaveBeenLastCalledWith(false, false);
  } finally { await act(async () => root.unmount()); }
});

it('应用前活动版本或撤权变化保持草稿，不能提交旧目录选择', async () => {
  const { active, snapshot, items, host, root, mount, open, check, click, change } = setup();
  try {
    await mount(); await open(); await check();
    active.mockRejectedValueOnce(new BusinessWorkbenchApiError('暂时无法核对', 'unavailable', '', 503));
    await click('应用选择'); expect(change).not.toHaveBeenCalled();
    expect(host.querySelector<HTMLInputElement>('input[type="checkbox"]')?.checked).toBe(true);
    active.mockRejectedValue(new BusinessWorkbenchApiError('文档当前不可访问', 'forbidden', '', 403));
    await click('应用选择'); expect(change).not.toHaveBeenCalled();
    expect(host.querySelector('.message-files-list')?.textContent).not.toContain('项目文件 1.docx');
    expect(host.querySelectorAll('input[type="checkbox"]')).toHaveLength(0);
    active.mockImplementation(async (space, refs = []) => snapshot(refs, space));
    await click('刷新目录');
    expect(host.querySelector<HTMLInputElement>('input[type="checkbox"]')?.checked).toBe(true);
    active.mockImplementation(async (space, refs = []) => snapshot(refs, space, 'new-version'));
    await click('应用选择'); expect(change).not.toHaveBeenCalled();
    expect(host.querySelector<HTMLDialogElement>('dialog')?.open).toBe(true);
    expect(host.textContent).toContain('活动版本状态已变化，请核对');
    expect(host.querySelector<HTMLInputElement>('input[type="checkbox"]')?.checked).toBe(true);
    items[0].active_rights_valid = false;
    await click('应用选择'); expect(change).not.toHaveBeenCalled();
    expect(host.textContent).toContain('活动版本状态已变化');
    expect([...host.querySelectorAll<HTMLButtonElement>('button')].find(item => item.textContent === '应用选择')?.disabled).toBe(true);
  } finally { await act(async () => root.unmount()); }
});

it.each(['cancel', 'data'] as const)('应用核对在 %s 后中止，迟到响应不能改变已应用范围', async reason => {
  const { active, snapshot, items, host, root, mount, open, check, click, change } = setup();
  let finish!: (value: ActiveSourcesView) => void;
  try {
    await mount(); await open(); await check();
    const original = snapshot(['source-001']);
    original.selected_sources = original.selected_sources.map(item => ({ ...item }));
    active.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
    await click('应用选择'); const signal = active.mock.calls.at(-1)?.[2];
    expect(host.textContent).toContain('正在核对所选文档');
    if (reason === 'cancel') await click('取消');
    else {
      items[0].active_rights_valid = false;
      await act(async () => { const channel = new BroadcastChannel('lyraflock-workbench-data'); channel.postMessage('revoked'); channel.close(); });
      expect(host.textContent).toContain('访问权限或使用条件已失效');
    }
    await act(async () => finish(original));
    expect(change).not.toHaveBeenCalled(); expect(host.querySelector('.message-files-applied')).toBeNull();
    expect(signal?.aborted).toBe(true);
  } finally { await act(async () => root.unmount()); }
});
