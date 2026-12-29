/** 用延迟响应和真实调度竞争验证共享缓存，替身允许忽略取消信号。 */
// @vitest-environment jsdom
import { afterEach, expect, it, vi } from 'vitest';
import { createElement } from 'react';
import { createRoot } from 'react-dom/client';
import { BusinessWorkbenchApiError } from '../api/client';
import { createKnowledgeResources, useKnowledgeResource } from './knowledgeResources';

function deferred<T>() {
  let resolve!: (value: T) => void, reject!: (reason: unknown) => void;
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}
afterEach(() => { vi.useRealTimers(); vi.restoreAllMocks(); });

it('离开分页后回收无订阅快照，隐藏窗口不启动读取，恢复仅核对已持有资源', async () => {
  vi.useFakeTimers();
  let hidden = false; vi.spyOn(document, 'hidden', 'get').mockImplementation(() => hidden);
  const load = vi.fn().mockResolvedValue('private page');
  const cache = createKnowledgeResources(() => true, () => 2000); cache.start();
  for (let index = 0; index < 2; index++) {
    const page = cache.entry(`space:page:${index}`, load, () => false);
    const release = page.retain(); await page.refresh(); release(); await Promise.resolve();
  }
  const first = cache.entry('space:page:0', load, () => false);
  expect(first.snapshot().data).toBeUndefined();
  hidden = true; const release = first.retain(); cache.invalidate();
  await vi.advanceTimersByTimeAsync(60_000); expect(load).toHaveBeenCalledTimes(2);
  hidden = false; cache.invalidate(); await first.refresh();
  expect(load).toHaveBeenCalledTimes(3); expect(first.snapshot().data).toBe('private page');
  release(); cache.stop();
});

it('同键多处观察只发一个请求，进入终态停止周期读取', async () => {
  vi.useFakeTimers();
  const pending = deferred<string>(), load = vi.fn(() => pending.promise);
  const cache = createKnowledgeResources(() => true, () => 2000);
  cache.start();
  const first = cache.entry('space:run', load, value => value !== 'published');
  const second = cache.entry('space:run', load, value => value !== 'published');
  const close1 = first.retain(), close2 = second.retain();
  await Promise.resolve(); expect(load).toHaveBeenCalledTimes(1);
  pending.resolve('published'); await first.refresh();
  expect(second.snapshot().data).toBe('published');
  const closeLater = second.retain();
  await vi.advanceTimersByTimeAsync(60000); expect(load).toHaveBeenCalledTimes(1);
  close1(); close2(); closeLater(); cache.stop();
});

it('暂停读取时保留订阅资源，同键采用结果与恢复读取保持一致，退订后回收', async () => {
  vi.useFakeTimers();
  const load = vi.fn().mockResolvedValueOnce('draft').mockResolvedValue('saved');
  const cache = createKnowledgeResources(() => true, () => 2000); cache.start();
  const first = cache.entry<string>('space:draft', load, () => false);
  const unsubscribe = first.subscribe(vi.fn());
  const release = first.retain(); await first.refresh(); release(); await Promise.resolve();
  const second = cache.entry<string>('space:draft', load, () => false);
  second.adopt('saved');
  expect(first.snapshot().data).toBe('saved');
  expect(second.snapshot()).toBe(first.snapshot());
  await vi.advanceTimersByTimeAsync(60_000); expect(load).toHaveBeenCalledTimes(1);
  const close1 = first.retain(), close2 = second.retain(); await first.refresh();
  expect(load).toHaveBeenCalledTimes(2); expect(second.snapshot()).toBe(first.snapshot());
  close1(); close2(); unsubscribe(); await Promise.resolve();
  expect(cache.entry('space:draft', load, () => false).snapshot().data).toBeUndefined();
  cache.stop();
});

it('首次挂载已暂停的资源仍接收同键结果，恢复后重新读取', async () => {
  const resources = createKnowledgeResources(() => true, () => 2000); resources.start();
  const observer = { resources }, load = vi.fn(async () => '已核对');
  function Page({ enabled }: { enabled: boolean }) {
    const view = useKnowledgeResource(observer, 'space:publication', load, () => false, enabled, true);
    return createElement('p', null, view.data ?? '等待核对');
  }
  const host = document.createElement('div'), root = createRoot(host);
  try {
    // 保留实际提交与订阅之间的微任务顺序。
    root.render(createElement(Page, { enabled: false }));
    await vi.waitFor(() => expect(host.textContent).toBe('等待核对'));
    resources.entry('space:publication', load, () => false).adopt('已受理');
    await vi.waitFor(() => expect(host.textContent).toBe('已受理'));
    expect(load).not.toHaveBeenCalled();
    root.render(createElement(Page, { enabled: true }));
    await vi.waitFor(() => expect(host.textContent).toBe('已核对'));
    expect(load).toHaveBeenCalledTimes(1);
  } finally { root.unmount(); resources.stop(); }
});

it('并发读取有界，失效期间的旧响应不能覆盖已采用的结果', async () => {
  vi.useFakeTimers();
  const cache = createKnowledgeResources(() => true, () => 2000); cache.start();
  const requests = Array.from({ length: 3 }, () => deferred<string>());
  const loads = requests.map(request => vi.fn(() => request.promise));
  const entries = loads.map((load, i) => cache.entry(`space:${i}`, load, () => false));
  const releases = entries.map(entry => entry.retain());
  await Promise.resolve(); expect(loads.map(load => load.mock.calls.length)).toEqual([1, 1, 0]);
  entries[0].adopt('new'); requests[0].resolve('old'); await entries[0].refresh();
  await vi.advanceTimersByTimeAsync(0); expect(loads[2]).toHaveBeenCalledTimes(1);
  expect(entries[0].snapshot().data).toBe('new');
  requests[1].resolve('second'); requests[2].resolve('third');
  await Promise.all(entries.map(entry => entry.refresh()));
  releases.forEach(release => release()); cache.stop();
});

it('重挂载跳过尚未发出的旧读取，会话结束后丢弃已发出请求的响应', async () => {
  vi.useFakeTimers(); let current = true;
  const fresh = deferred<string>(), load = vi.fn(() => fresh.promise);
  const cache = createKnowledgeResources(() => current, () => 2000); cache.start();
  const entry = cache.entry<string>('space:run', load, () => true);
  entry.retain()(); cache.stop(); cache.start(); const release = entry.retain();
  await Promise.resolve(); expect(load).not.toHaveBeenCalled();
  await vi.advanceTimersByTimeAsync(0);
  expect(load).toHaveBeenCalledTimes(1); expect(entry.snapshot().data).toBeUndefined();
  const pending = entry.refresh();
  current = false; cache.stop(); fresh.resolve('private'); await pending;
  expect(entry.snapshot().data).toBeUndefined(); release();
});

it('静态资源在旧请求取消前重新挂载时，仍读取一次当前数据', async () => {
  vi.useFakeTimers();
  const old = deferred<string>(), fresh = deferred<string>();
  const load = vi.fn().mockReturnValueOnce(old.promise).mockReturnValueOnce(fresh.promise);
  const cache = createKnowledgeResources(() => true, () => 2000); cache.start();
  const entry = cache.entry<string>('space:draft', load, () => false);
  const close = entry.retain(); await Promise.resolve(); close();
  const release = entry.retain();
  old.resolve('obsolete'); await entry.refresh(); await vi.advanceTimersByTimeAsync(0);
  expect(load).toHaveBeenCalledTimes(2);
  fresh.resolve('current'); await entry.refresh();
  expect(entry.snapshot().data).toBe('current');
  release(); cache.stop();
});

it('父操作进入终态时再读取一次阶段，随后停止周期查询', async () => {
  vi.useFakeTimers();
  const load = vi.fn().mockResolvedValueOnce('running').mockResolvedValueOnce('completed');
  const cache = createKnowledgeResources(() => true, () => 2000); cache.start();
  const entry = cache.entry<string>('space:stages', load, () => true);
  const release = entry.retain(); await entry.refresh();
  cache.entry<string>('space:stages', load, () => false);
  await vi.advanceTimersByTimeAsync(0);
  expect(entry.snapshot().data).toBe('completed');
  await vi.advanceTimersByTimeAsync(60000);
  expect(load).toHaveBeenCalledTimes(2);
  release(); cache.stop();
});

it('终态发生在阶段请求途中时，忽略旧响应并补读终态', async () => {
  vi.useFakeTimers();
  const stale = deferred<string>();
  const load = vi.fn().mockResolvedValueOnce('running').mockReturnValueOnce(stale.promise).mockResolvedValueOnce('completed');
  const cache = createKnowledgeResources(() => true, () => 2000); cache.start();
  const entry = cache.entry<string>('space:stages', load, () => true);
  const release = entry.retain(); await entry.refresh();
  const pending = entry.refresh(); await Promise.resolve();
  cache.entry<string>('space:stages', load, () => false);
  stale.resolve('old-running'); await pending; await vi.advanceTimersByTimeAsync(0);
  expect(entry.snapshot().data).toBe('completed'); expect(load).toHaveBeenCalledTimes(3);
  release(); cache.stop();
});

it('断网保留上次确认时间，恢复后采用新结果，撤权清空数据并停止轮询', async () => {
  vi.useFakeTimers();
  const load = vi.fn().mockResolvedValueOnce('first').mockRejectedValueOnce(new TypeError('offline'))
    .mockResolvedValueOnce('reconnected').mockRejectedValueOnce(new BusinessWorkbenchApiError('forbidden', '', '', 403));
  const cache = createKnowledgeResources(() => true, failures => failures ? 4000 : 2000); cache.start();
  const entry = cache.entry<string>('space:run', load, () => true); const release = entry.retain();
  await entry.refresh(); const confirmedAt = entry.snapshot().confirmedAt;
  await vi.advanceTimersByTimeAsync(2000);
  expect(entry.snapshot()).toMatchObject({ data: 'first', confirmedAt, denied: false });
  await vi.advanceTimersByTimeAsync(4000); expect(entry.snapshot().data).toBe('reconnected');
  await vi.advanceTimersByTimeAsync(2000); expect(entry.snapshot()).toMatchObject({ data: undefined, denied: true });
  await vi.advanceTimersByTimeAsync(60000); expect(load).toHaveBeenCalledTimes(4);
  release(); cache.stop();
});

it('撤权后停止自动查询，但用户手动刷新可在权限恢复时重新读取', async () => {
  vi.useFakeTimers();
  const load = vi.fn().mockRejectedValueOnce(new BusinessWorkbenchApiError('forbidden', '', '', 403))
    .mockResolvedValueOnce('available');
  const cache = createKnowledgeResources(() => true, () => 2000); cache.start();
  const entry = cache.entry<string>('space:run', load, () => true); const release = entry.retain();
  await entry.refresh(); expect(entry.snapshot()).toMatchObject({ denied: true, data: undefined });
  cache.invalidate('space:');
  await vi.advanceTimersByTimeAsync(60000); expect(load).toHaveBeenCalledTimes(1);
  await entry.refresh(); expect(entry.snapshot()).toMatchObject({ denied: false, data: 'available' });
  release(); cache.stop();
});

it('未展开的页面缓存也会失效，再次展开读取当前服务端状态', async () => {
  vi.useFakeTimers();
  const load = vi.fn().mockResolvedValueOnce('draft').mockResolvedValueOnce('published');
  const cache = createKnowledgeResources(() => true, () => 2000); cache.start();
  const entry = cache.entry<string>('space:run', load, () => false);
  const release = entry.retain(); await entry.refresh(); release();
  cache.invalidate('space:'); expect(load).toHaveBeenCalledTimes(1);
  const close = entry.retain(); await entry.refresh(); expect(entry.snapshot().data).toBe('published');
  close(); cache.stop();
});

it('同步抛出的边界错误进入统一退避，不遗留正在查询状态', async () => {
  vi.useFakeTimers();
  const load = vi.fn(() => { throw new Error('network unavailable'); });
  const cache = createKnowledgeResources(() => true, () => 4000); cache.start();
  const entry = cache.entry('space:run', load, () => true); const release = entry.retain();
  await entry.refresh(); expect(entry.snapshot().checking).toBe(false); expect(entry.snapshot().error).toBeTruthy();
  await vi.advanceTimersByTimeAsync(4000); expect(load).toHaveBeenCalledTimes(2);
  release(); cache.stop();
});

it.each([false, true])('共享句柄采用结果后按最新观察策略继续=%s', async active => {
  vi.useFakeTimers();
  const load = vi.fn().mockResolvedValue('confirmed');
  const cache = createKnowledgeResources(() => true, () => 2000); cache.start();
  const entry = cache.entry<string>('space:stages', load, () => !active);
  const release = entry.retain(); await entry.refresh();
  cache.entry<string>('space:stages', load, () => active);
  entry.adopt('adopted');
  await vi.advanceTimersByTimeAsync(2000);
  expect(load).toHaveBeenCalledTimes(active ? 2 : 1);
  expect(entry.snapshot().data).toBe(active ? 'confirmed' : 'adopted');
  release(); cache.stop();
});

it.each(['单句柄', '前缀'] as const)('%s 显式刷新与撤权响应交错时，旧请求结束后仍重新核权', async kind => {
  vi.useFakeTimers();
  const pending = deferred<string>();
  const load = vi.fn().mockReturnValueOnce(pending.promise).mockResolvedValueOnce('available');
  const cache = createKnowledgeResources(() => true, () => 2000); cache.start();
  const entry = cache.entry<string>('space:publication', load, () => false);
  const release = entry.retain(), first = entry.refresh();
  await Promise.resolve();
  pending.reject(new BusinessWorkbenchApiError('forbidden', '', '', 403));
  // 在拒绝已可见、旧请求尚未释放并发槽位时触发刷新。
  for (let i = 0; i < 20 && !entry.snapshot().denied; i += 1) await Promise.resolve();
  expect(entry.snapshot().denied).toBe(true);
  if (kind === '单句柄') void entry.refresh(); else cache.refresh('space:');
  await first; await vi.advanceTimersByTimeAsync(0);
  expect(entry.snapshot()).toMatchObject({ data: 'available', denied: false });
  await vi.advanceTimersByTimeAsync(60000); expect(load).toHaveBeenCalledTimes(2);
  release(); cache.stop();
});
