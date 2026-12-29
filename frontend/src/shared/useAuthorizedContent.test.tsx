/** 核对受限内容请求的取消、迟到响应隔离和权限续验，使用受控计时器。 */
// @vitest-environment jsdom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { BusinessWorkbenchApiClient, type ContentAccess } from '../api/client';
import { useAuthorizedContent } from './useAuthorizedContent';

afterEach(() => { vi.useRealTimers(); vi.restoreAllMocks(); vi.unstubAllGlobals(); document.body.replaceChildren(); });

it('替换读取、隐藏和卸载真正取消请求，迟到正文不能覆盖当前内容', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.stubGlobal('BroadcastChannel', class { onmessage = null; close() {} });
  vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
  const client = new BusinessWorkbenchApiClient();
  const renew = vi.fn<(_: ContentAccess, signal: AbortSignal) => Promise<ContentAccess>>();
  let content!: ReturnType<typeof useAuthorizedContent<ContentAccess & { text: string }>>;
  function Reader() {
    content = useAuthorizedContent<ContentAccess & { text: string }>(client, 'space', renew);
    return <p>{content.value?.text}</p>;
  }
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host);
  const access = { access_revision: 'revision', checked_at: '2026-10-18T00:00:00Z', expires_at: '2026-10-18T00:01:00Z', content_binding_digest: 'current' };
  let firstSignal!: AbortSignal, secondSignal!: AbortSignal, late!: (value: ContentAccess & { text: string }) => void;
  try {
    await act(async () => root.render(<Reader />));
    let pending!: Promise<void>;
    await act(async () => { pending = content.load(signal => {
      firstSignal = signal; return new Promise(resolve => { late = resolve; });
    }); });
    await act(async () => content.load(async signal => { secondSignal = signal; return { ...access, text: '当前正文' }; }));
    expect(firstSignal.aborted).toBe(true);
    await act(async () => { late({ ...access, text: '过时正文' }); await pending; });
    expect(host.textContent).toBe('当前正文');
    expect(secondSignal.aborted).toBe(false);
    let hiddenSignal!: AbortSignal;
    await act(async () => { void content.load(signal => { hiddenSignal = signal; return new Promise(() => {}); }); });
    vi.spyOn(document, 'hidden', 'get').mockReturnValue(true);
    await act(async () => document.dispatchEvent(new Event('visibilitychange')));
    expect(hiddenSignal.aborted).toBe(true);
    expect(host.textContent).toBe('');
    vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
    let finalSignal!: AbortSignal;
    await act(async () => { void content.load(signal => { finalSignal = signal; return new Promise(() => {}); }); });
    await act(async () => root.unmount());
    expect(finalSignal.aborted).toBe(true);
  } finally { await act(async () => root.unmount()); }
});

it('权限续验不重读正文，卸载取消尚未完成的续验', async () => {
  vi.useFakeTimers(); vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.stubGlobal('BroadcastChannel', class { onmessage = null; close() {} });
  vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
  const client = new BusinessWorkbenchApiClient();
  const access = { access_revision: 'revision', checked_at: '2026-10-18T00:00:00Z', expires_at: '2026-10-18T00:01:00Z', content_binding_digest: 'current' };
  let signal!: AbortSignal;
  const renew = vi.fn<(_: ContentAccess, signal: AbortSignal) => Promise<ContentAccess>>()
    .mockResolvedValueOnce(access).mockImplementation((_value, current) => { signal = current; return new Promise(() => {}); });
  const read = vi.fn(async () => ({ ...access, text: '保留正文' }));
  let content!: ReturnType<typeof useAuthorizedContent<ContentAccess & { text: string }>>;
  function Reader() {
    content = useAuthorizedContent<ContentAccess & { text: string }>(client, 'space', renew);
    return <p>{content.value?.text}</p>;
  }
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  try {
    await act(async () => root.render(<Reader />));
    await act(async () => content.load(read));
    await act(async () => vi.advanceTimersByTimeAsync(2000));
    expect(read).toHaveBeenCalledTimes(1); expect(host.textContent).toBe('保留正文');
    await act(async () => vi.advanceTimersByTimeAsync(2000));
    expect(renew).toHaveBeenCalledTimes(2);
  } finally { await act(async () => root.unmount()); }
  expect(signal.aborted).toBe(true);
});
