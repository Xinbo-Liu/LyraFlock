/** 验证回收目录分页和命令状态隔离；刷新、页面可见性及失败不能提前结算在途修改。 */
// @vitest-environment jsdom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { BusinessWorkbenchApiClient, BusinessWorkbenchApiError } from '../api/client';
import { ConversationTrash } from './RecyclePage';

afterEach(() => { vi.useRealTimers(); vi.restoreAllMocks(); vi.unstubAllGlobals(); document.body.replaceChildren(); });

it('刷新保留所在页，其他标签清除分页锚点后安全返回首页', async () => {
  vi.useFakeTimers(); vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.stubGlobal('BroadcastChannel', class { onmessage = null; close() {} });
  vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
  const client = new BusinessWorkbenchApiClient();
  let removed = false;
  const read = vi.spyOn(client, 'conversationTrash').mockImplementation(async before => {
    if (before && removed) throw new BusinessWorkbenchApiError('游标已清理', 'NOT_FOUND', '', 404);
    return { items: [{ conversation_id: before ? 'second' : 'first', title: before ? '第二页聊天' : '首页聊天',
      deleted_at: '2026-10-18T00:00:00Z', expires_at: '2026-10-25T00:00:00Z' }], limit: 1,
      next_before_conversation_id: before ? null : 'first' };
  });
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  try {
    await act(async () => root.render(<ConversationTrash client={client} onOpen={() => {}} />));
    await act(async () => [...host.querySelectorAll('button')].find(button => button.textContent === '下一页聊天')!.click());
    await act(async () => vi.advanceTimersByTimeAsync(30_000));
    expect(read.mock.lastCall?.[0]).toBe('first'); expect(host.textContent).toContain('第二页聊天');
    removed = true; read.mockClear();
    await act(async () => vi.advanceTimersByTimeAsync(30_000));
    expect(read.mock.calls.map(call => call[0])).toEqual(['first', undefined]);
    expect(host.textContent).toContain('首页聊天'); expect(host.textContent).not.toContain('第二页聊天');
  } finally { await act(async () => root.unmount()); }
});

it.each(['restore', 'purge'] as const)('%s 未完成时，自动刷新不能解锁命令或关闭其确认框', async action => {
  vi.useFakeTimers(); vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.stubGlobal('BroadcastChannel', class { onmessage = null; close() {} postMessage() {} });
  vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
  const client = new BusinessWorkbenchApiClient();
  const read = vi.spyOn(client, 'conversationTrash').mockResolvedValue({ items: [{ conversation_id: 'chat', title: '待处理聊天',
    deleted_at: '2026-10-18T00:00:00Z', expires_at: '2026-10-25T00:00:00Z' }], limit: 1, next_before_conversation_id: null });
  let finish!: () => void;
  const change = vi.spyOn(client, action === 'restore' ? 'restoreConversation' : 'purgeConversation')
    .mockImplementation(() => new Promise(resolve => { finish = resolve; }));
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  const button = (label: string) => [...host.querySelectorAll('button')].find(item => item.textContent === label)!;
  try {
    await act(async () => root.render(<ConversationTrash client={client} onOpen={() => {}} />));
    const dialog = host.querySelector('dialog')!;
    dialog.showModal = function () { this.open = true; };
    dialog.close = function () { this.open = false; this.dispatchEvent(new Event('close')); };
    await act(async () => button(action === 'restore' ? '恢复' : '永久删除').click());
    if (action === 'purge') await act(async () => button('确认永久删除').click());
    await act(async () => vi.advanceTimersByTimeAsync(30_000));
    expect(button('刷新聊天回收站').disabled).toBe(true);
    expect(button('恢复').disabled).toBe(true);
    expect(read).toHaveBeenCalledTimes(1);
    if (action === 'purge') expect(host.querySelector('dialog')!.open).toBe(true);
    read.mockResolvedValue({ items: [], limit: 1, next_before_conversation_id: null });
    await act(async () => finish());
    expect(change).toHaveBeenCalledTimes(1); expect(read).toHaveBeenCalledTimes(2);
    expect(button('刷新聊天回收站').disabled).toBe(false);
    if (action === 'restore') {
      expect(button('打开已恢复聊天')).toBeTruthy();
      expect(host.querySelector('.recycle-empty')).toBeNull();
    } else expect(host.textContent).toContain('暂无可恢复的聊天。');
  } finally { await act(async () => root.unmount()); }
});

it('恢复期间隐藏、返回及跨标签通知不重读目录，失败后允许明确刷新核对', async () => {
  vi.useFakeTimers(); vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  let receiver!: { onmessage: ((event: MessageEvent) => void) | null };
  vi.stubGlobal('BroadcastChannel', class {
    onmessage: ((event: MessageEvent) => void) | null = null;
    constructor() { receiver = this; }
    close() {} postMessage() {}
  });
  const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
  const client = new BusinessWorkbenchApiClient();
  const read = vi.spyOn(client, 'conversationTrash').mockResolvedValue({ items: [{ conversation_id: 'chat', title: '可恢复聊天',
    deleted_at: '2026-10-18T00:00:00Z', expires_at: '2026-10-25T00:00:00Z' }], limit: 1, next_before_conversation_id: null });
  let reject!: (error: Error) => void;
  vi.spyOn(client, 'restoreConversation').mockImplementation(() => new Promise((_resolve, no) => { reject = no; }));
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  const button = (label: string) => [...host.querySelectorAll('button')].find(item => item.textContent === label)!;
  try {
    await act(async () => root.render(<ConversationTrash client={client} onOpen={() => {}} />));
    await act(async () => button('恢复').click());
    hidden.mockReturnValue(true); await act(async () => document.dispatchEvent(new Event('visibilitychange')));
    expect(host.textContent).not.toContain('可恢复聊天');
    hidden.mockReturnValue(false); await act(async () => {
      document.dispatchEvent(new Event('visibilitychange'));
      receiver.onmessage?.(new MessageEvent('message', { data: { kind: 'conversation_deleted', account: client.sessionAccount } }));
    });
    expect(read).toHaveBeenCalledTimes(1); expect(button('刷新聊天回收站').disabled).toBe(true);
    await act(async () => reject(new Error('恢复结果未确认，请刷新核对。')));
    expect(host.querySelector('[role="alert"]')?.textContent).toBe('恢复结果未确认，请刷新核对。');
    expect(host.textContent).not.toContain('聊天已恢复。'); expect(button('刷新聊天回收站').disabled).toBe(false);
    await act(async () => button('刷新聊天回收站').click());
    expect(read).toHaveBeenCalledTimes(2); expect(host.textContent).toContain('可恢复聊天');
    expect(host.querySelector('[role="alert"]')).toBeNull();
  } finally { await act(async () => root.unmount()); }
});
