/** 验证活动续期、会话截止和断网重试。 */
// @vitest-environment jsdom
import { act, StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { mockBroadcastChannels } from '../shared/browser.test-support';
import { AccountShell } from './AccountShell';

afterEach(() => {
  vi.restoreAllMocks(); vi.unstubAllGlobals(); document.body.replaceChildren();
});

async function retry(host: HTMLElement) {
  const button = host.querySelector('button');
  expect(button?.textContent).toBe('重新核验会话');
  await act(async () => button!.click());
}

it.each([200, 401, 503])('缓存空闲截止只重核当前共享会话，不主动续期或注销（HTTP %s）', async status => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] });
  vi.setSystemTime(new Date('2026-11-10T00:00:00Z'));
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  mockBroadcastChannels();
  const expiresAt = Date.now() / 1000 + 3600;
  let idleExpiresAt = Date.now() / 1000 + 1, currentStatus = 200, csrfToken = 'test-csrf';
  const fetcher = vi.fn<typeof fetch>().mockImplementation(async (path, options) => {
    expect(path).toBe('/business-workbench-api/v1/account/session');
    expect(options?.method).toBe('GET');
    return currentStatus !== 200 ? new Response(null, { status: currentStatus }) : new Response(JSON.stringify({
      account_ref: 'reviewer', authorization_revision: 1, username: 'reviewer', role: 'member', capabilities: [],
      organization_context_ref: 'org_fixture', department_ref: 'department_fixture', csrf_header: 'X-Workbench-CSRF',
      csrf_token: csrfToken, expires_at: expiresAt, idle_expires_at: idleExpiresAt
    }));
  });
  vi.stubGlobal('fetch', fetcher);
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host);
  try {
    await act(async () => root.render(<AccountShell>{(client, controls) =>
      <div data-account={client.sessionAccount}>{controls}</div>
    }</AccountShell>));
    expect(fetcher).toHaveBeenCalledTimes(1);
    // 另一窗口已更新共享会话及其保护值，本窗口仍持有旧截止。
    idleExpiresAt += 10; currentStatus = status; csrfToken = 'renewed-csrf';
    await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
    expect(fetcher).toHaveBeenCalledTimes(2);
    if (status === 200) {
      expect(host.querySelector('[data-account]')?.getAttribute('data-account')).toBe('reviewer:1');
      await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
      expect(fetcher).toHaveBeenCalledTimes(3);
      // 服务端确认有效但返回相同截止时，浏览器时钟差异不能造成零延时重试。
      await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
      expect(fetcher).toHaveBeenCalledTimes(3);
      expect(host.querySelector('[data-account]')?.getAttribute('data-account')).toBe('reviewer:1');
    } else if (status === 401) {
      expect(host.querySelector('[data-account]')).toBeNull();
      expect(host.querySelector('h1')?.textContent).toBe('登录 LyraFlock');
    } else {
      expect(host.querySelector('[data-account], input[type="password"]')).toBeNull();
      expect(host.textContent).toContain('暂时无法核验会话');
      await vi.advanceTimersByTimeAsync(60_000);
      expect(fetcher).toHaveBeenCalledTimes(2);
      currentStatus = 200; idleExpiresAt = Date.now() / 1000 + 1800;
      await retry(host);
      expect(fetcher).toHaveBeenCalledTimes(3);
      expect(host.querySelector('[data-account]')?.getAttribute('data-account')).toBe('reviewer:1');
    }
  } finally {
    await act(async () => root.unmount());
    vi.useRealTimers();
  }
});

it('首次断网可重新核验，活动上报断网保留表单，核验返回 401 才要求登录', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  mockBroadcastChannels();
  vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
  const listeners = vi.spyOn(window, 'addEventListener');
  const now = Date.now();
  const token = { account_ref: 'reviewer', authorization_revision: 1, username: 'reviewer', role: 'member',
    csrf_header: 'X-Workbench-CSRF', csrf_token: 'test-csrf', expires_at: now / 1000 + 3600, idle_expires_at: now / 1000 + 1800 };
  const fetcher = vi.fn<typeof fetch>().mockRejectedValueOnce(new TypeError('offline'))
    .mockResolvedValueOnce(new Response(JSON.stringify(token))).mockRejectedValueOnce(new TypeError('offline'))
    .mockResolvedValueOnce(new Response(null, { status: 503 })).mockResolvedValueOnce(new Response(null, { status: 401 }));
  vi.stubGlobal('fetch', fetcher);
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host);
  try {
    await act(async () => root.render(<StrictMode><AccountShell>{() => <input aria-label="模型名" />}</AccountShell></StrictMode>));
    expect(host.querySelector('input')).toBeNull();
    await retry(host);
    const field = host.querySelector<HTMLInputElement>('[aria-label="模型名"]')!;
    field.value = 'pending-model';
    vi.spyOn(Date, 'now').mockReturnValue(now + 65_000);
    const pointer = listeners.mock.calls.filter(([type]) => type === 'pointerdown').at(-1)?.[1] as EventListener;
    await act(async () => pointer({ isTrusted: true } as Event));
    expect(fetcher.mock.calls[2][1]?.method).toBe('POST');
    expect(host.querySelector('input')).toBe(field);
    expect(field.value).toBe('pending-model');
    await act(async () => document.dispatchEvent(new Event('visibilitychange')));
    expect(host.querySelector('input')).toBeNull();
    await retry(host);
    expect(fetcher.mock.calls[4][1]?.method).toBe('GET');
    expect(host.querySelector('h1')?.textContent).toBe('登录 LyraFlock');
  } finally { await act(async () => root.unmount()); }
});

it.each(['focus', 'timer'])('账号撤权后在前台复核时卸下原内容，不延长会话（%s）', async source => {
  vi.useFakeTimers();
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  mockBroadcastChannels();
  const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
  const now = Date.now() / 1000;
  const identity = { account_ref: 'reader', authorization_revision: 1, username: 'reader', role: 'member',
    csrf_header: 'X-Workbench-CSRF', csrf_token: 'test-csrf', expires_at: now + 3600, idle_expires_at: now + 1800 };
  const fetcher = vi.fn<typeof fetch>().mockResolvedValueOnce(new Response(JSON.stringify(identity)))
    .mockResolvedValueOnce(new Response(null, { status: 401 }));
  vi.stubGlobal('fetch', fetcher);
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host);
  try {
    await act(async () => root.render(<StrictMode><AccountShell>{() => <p>受限内容</p>}</AccountShell></StrictMode>));
    expect(host.textContent).toContain('受限内容');
    hidden.mockReturnValue(true);
    await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
    expect(fetcher).toHaveBeenCalledTimes(1);
    hidden.mockReturnValue(false);
    await act(async () => {
      if (source === 'timer') await vi.advanceTimersByTimeAsync(30_000);
      else {
        window.dispatchEvent(new Event('focus'));
        document.dispatchEvent(new Event('visibilitychange'));
      }
    });
    expect(host.textContent).not.toContain('受限内容');
    expect(host.querySelector('input[type="password"]')).toBeTruthy();
    await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
    expect(fetcher).toHaveBeenCalledTimes(2);
    for (const [url, init] of fetcher.mock.calls) {
      expect(url).toBe('/business-workbench-api/v1/account/session');
      expect(init?.method).toBe('GET');
    }
  } finally { await act(async () => root.unmount()); vi.useRealTimers(); }
});
