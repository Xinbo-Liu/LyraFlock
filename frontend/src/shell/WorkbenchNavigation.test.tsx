/** 分类展开不跳转，折叠与溢出保留同一目标，关闭菜单后恢复键盘位置。 */
// @vitest-environment jsdom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { WorkbenchNavigation, type NavigationGroup } from './WorkbenchNavigation';

afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); document.body.replaceChildren(); });

it('直接入口随授权变化，桌面收起侧栏后可从同一顶栏恢复', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host);
  try {
    await act(async () => root.render(<WorkbenchNavigation groups={[
      { key: 'ocr', title: '图片 OCR', workspaces: ['ocr'] }, { key: 'conversation', title: '对话', workspaces: ['chat', 'tasks'] }
    ]} workspace="ocr" onFollow={vi.fn()} accountControls={null} activity={null} runtime={null} />));
    const primary = host.querySelector('.primary-links')!;
    expect([...primary.querySelectorAll('a')].map(a => a.hash)).toEqual(['#/chat', '#/ocr', '#/tasks']);
    expect(primary.querySelector('[aria-current="page"]')?.textContent).toBe('图像识别');
    expect(host.querySelector('a[href="#/accounts"], a[href="#/models"], a[href="#/diagnostics"]')).toBeNull();
    const toggle = host.querySelector<HTMLButtonElement>('.rail-toggle')!;
    await act(async () => toggle.click());
    expect(host.querySelector('.rail.is-collapsed')).not.toBeNull();
    expect(host.querySelector('.topbar .crumb')?.textContent).toBe('图像识别');
    await act(async () => toggle.click());
    expect(host.querySelector('.rail.is-collapsed')).toBeNull();
  } finally { await act(async () => root.unmount()); }
});

it('单分类仍先展开；Escape、实际跳转与整体收起互不混淆', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host);
  const follow = vi.fn(event => event.preventDefault());
  const groups: NavigationGroup[] = [
    { key: 'ocr', title: '图片 OCR', workspaces: ['ocr'] },
    { key: 'models', title: '模型配置', workspaces: ['models'], category: true },
  ];
  const button = (label: string) => [...host.querySelectorAll('button')].find(item => item.textContent === label)!;
  try {
    await act(async () => root.render(<WorkbenchNavigation groups={groups} workspace="ocr" onFollow={follow}
      accountControls={<span>账户</span>} activity={null} runtime={null} />));
    const model = button('管理与设置');
    await act(async () => model.click());
    expect(follow).not.toHaveBeenCalled();
    expect(model.getAttribute('aria-expanded')).toBe('true');
    const target = host.querySelector<HTMLAnchorElement>('.navigation-panel:not([hidden]) a')!;
    expect(target.textContent).toBe('模型配置'); expect(target.getAttribute('href')).toBe('#/models');
    await act(async () => { target.focus(); document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' })); });
    expect(host.querySelector('.navigation-panel:not([hidden])')).toBeNull();
    expect(document.activeElement).toBe(model);
    await act(async () => model.click());
    await act(async () => host.querySelector<HTMLAnchorElement>('.navigation-panel:not([hidden]) a')!.click());
    expect(follow).toHaveBeenLastCalledWith(expect.anything(), 'models');
    expect(host.querySelector('.navigation-panel:not([hidden])')).toBeNull();
    expect(document.activeElement).toBe(model);

    await act(async () => button('管理与设置').click());
    expect(host.querySelector('.navigation-panel:not([hidden])')?.textContent).toBe('模型配置');
    expect(follow).toHaveBeenCalledTimes(1);
  } finally { await act(async () => root.unmount()); }
});

it('窄屏导航在顶栏可交互后才恢复焦点，关闭抽屉不会困住键盘', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.stubGlobal('matchMedia', () => ({ matches: true, addEventListener() {}, removeEventListener() {} }));
  const host = document.createElement('div');
  host.className = 'app-shell';
  document.body.append(host);
  const root = createRoot(host);
  try {
    await act(async () => root.render(<WorkbenchNavigation groups={[
      { key: 'conversation', title: '对话', workspaces: ['chat'] }
    ]} workspace="chat" onFollow={event => event.preventDefault()} accountControls={null} activity={null} runtime={null} />));
    const toggle = host.querySelector<HTMLButtonElement>('.rail-toggle')!;
    const header = host.querySelector<HTMLElement>('.topbar')!;
    const close = host.querySelector<HTMLButtonElement>('.rail-close')!;
    // jsdom 不会像浏览器那样阻止焦点进入 inert 元素，直接记录聚焦时的状态。
    const history: boolean[] = [];
    toggle.addEventListener('focus', () => history.push(header.inert));
    const methods = [
      () => { document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' })); },
      () => close.click(),
      () => host.querySelector<HTMLAnchorElement>('.primary-links a')!.click(),
    ];
    for (const dismiss of methods) {
      await act(async () => toggle.click());
      expect(header.inert).toBe(true);
      expect(document.activeElement).toBe(close);
      await act(async () => dismiss());
      expect(header.inert).toBe(false);
      expect(document.activeElement).toBe(toggle);
    }
    expect(history).toEqual([false, false, false]);
  } finally { await act(async () => root.unmount()); }
});
