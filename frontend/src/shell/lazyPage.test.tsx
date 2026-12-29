/** 只在进入页面时读取模块。等待和失败均不影响已挂载的相邻工作区。 */
// @vitest-environment jsdom
import { act, type ComponentType } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { lazyPage } from './lazyPage';

afterEach(() => { vi.unstubAllGlobals(); });

it('页面读取期间切换身份，只呈现当前参数，重新进入复用模块', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const host = document.createElement('div');
  const root = createRoot(host);
  type Props = { user: string };
  let finish!: (view: ComponentType<Props>) => void;
  const load = vi.fn(() => new Promise<ComponentType<Props>>(resolve => { finish = resolve; }));
  const Page = lazyPage(load);
  const show = (user?: string) => act(async () => root.render(<>
    <textarea defaultValue="保留草稿" />{user && <Page user={user} />}
  </>));
  try {
    await show();
    const editor = host.querySelector('textarea')!;
    expect(load).not.toHaveBeenCalled();
    await show('甲');
    expect(host.querySelector('[role="status"]')?.textContent).toContain('正在加载');
    await show('乙');
    await act(async () => finish(({ user }) => <h1>{user}</h1>));
    expect(host.querySelector('h1')?.textContent).toBe('乙');
    await show(); await show('丙');
    expect(host.querySelector('h1')?.textContent).toBe('丙');
    expect(load).toHaveBeenCalledTimes(1);
    expect(host.querySelector('textarea')).toBe(editor);
  } finally { await act(async () => root.unmount()); }
});

it('页面资源失败只提示恢复步骤，不泄露异常或清空草稿', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const host = document.createElement('div');
  const root = createRoot(host);
  const Page = lazyPage(async () => { throw new Error('原始异常'); });
  try {
    await act(async () => root.render(<><textarea defaultValue="待发送" /><Page /></>));
    expect(host.querySelector('[role="alert"]')?.textContent).toContain('刷新会清空未发送的内容，请先复制草稿');
    expect(host.textContent).not.toContain('原始异常');
    expect(host.querySelector('button')?.textContent).toBe('刷新页面');
    expect(host.querySelector('textarea')?.value).toBe('待发送');
  } finally { await act(async () => root.unmount()); }
});
