/** 复制按钮只在用户点击后调用浏览器剪贴板接口，失败不能覆盖原文。 */
// @vitest-environment jsdom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { CopyTextButton } from './CopyTextButton';

afterEach(() => { vi.restoreAllMocks(); document.body.replaceChildren(); });
it('只复制已传入的完整正文，并允许复制失败后重试', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const writeText = vi.fn().mockRejectedValueOnce(new Error('unavailable')).mockResolvedValue(undefined);
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host);
  try {
    await act(async () => root.render(<CopyTextButton text={'原问题\\n正文'} label="复制问题" />));
    expect(host.querySelector('button')?.textContent).toBe('复制问题');
    expect(writeText).not.toHaveBeenCalled();
    await act(async () => host.querySelector('button')!.click());
    expect(host.textContent).toContain('剪贴板写入失败');
    await act(async () => host.querySelector('button')!.click());
    expect(writeText).toHaveBeenLastCalledWith('原问题\\n正文');
    expect(host.querySelector('[role="status"]')?.textContent).toBe('已复制');
    expect(host.querySelector('[role="status"]')?.hasAttribute('hidden')).toBe(false);
    expect(host.querySelector('button')?.textContent).toBe('复制问题');
  } finally { await act(async () => root.unmount()); }
});

it('异步反馈只在点击后读取，忙碌时阻止重复提交并保持用途名称', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  let resolve!: (value: string) => void;
  const readText = vi.fn(() => new Promise<string>(finish => { resolve = finish; }));
  const writeText = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  try {
    await act(async () => root.render(<CopyTextButton readText={readText} label="复制反馈引用" icon="reference" />));
    expect(readText).not.toHaveBeenCalled();
    const button = host.querySelector('button')!;
    await act(async () => button.click());
    expect(button.disabled).toBe(true);
    await act(async () => button.click());
    expect(readText).toHaveBeenCalledTimes(1);
    await act(async () => resolve('安全定位引用'));
    expect(writeText).toHaveBeenCalledExactlyOnceWith('安全定位引用');
    expect(button.disabled).toBe(false);
    expect(button.textContent).toBe('复制反馈引用');
  } finally { await act(async () => root.unmount()); }
});

it('读取失败不请求写入，文件取得后的剪贴板拒绝单独反馈', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const readText = vi.fn().mockRejectedValueOnce(new Error('connection')).mockResolvedValue('已授权的完整文件');
  const writeText = vi.fn().mockRejectedValue(new DOMException('denied', 'NotAllowedError'));
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  try {
    await act(async () => root.render(<CopyTextButton readText={readText} label="复制文档" />));
    await act(async () => host.querySelector('button')!.click());
    expect(writeText).not.toHaveBeenCalled();
    expect(host.textContent).toContain('读取内容失败');
    await act(async () => host.querySelector('button')!.click());
    expect(writeText).toHaveBeenCalledExactlyOnceWith('已授权的完整文件');
    expect(host.textContent).toContain('剪贴板写入失败');
    expect(host.textContent).not.toContain('选中文字');
  } finally { await act(async () => root.unmount()); }
});

it('多个回答的扩展菜单各属原按钮，选项复制完整文本并关闭本菜单', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const writeText = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  try {
    await act(async () => root.render(<>
      <CopyTextButton text="第一答" label="复制第一答" options={[{ label: '正文及引用', text: '第一答\n\n引用一' }]} />
      <CopyTextButton text="第二答" label="复制第二答" options={[{ label: '正文及引用', text: '第二答\n\n引用二' }]} />
    </>));
    const triggers = [...host.querySelectorAll<HTMLButtonElement>('[popovertarget]')];
    expect(new Set(triggers.map(button => button.getAttribute('popovertarget'))).size).toBe(2);
    for (const [index, trigger] of triggers.entries()) {
      const menu = document.getElementById(trigger.getAttribute('popovertarget')!)!;
      // jsdom 不实现原生浮层；这里只核对提交内容与关闭调用，边缘定位在真实浏览器验收。
      const hide = vi.fn(); Object.defineProperty(menu, 'hidePopover', { value: hide });
      await act(async () => menu.querySelector('button')!.click());
      expect(hide).toHaveBeenCalledOnce();
      expect(writeText).toHaveBeenLastCalledWith(index === 0 ? '第一答\n\n引用一' : '第二答\n\n引用二');
    }
  } finally { await act(async () => root.unmount()); }
});
