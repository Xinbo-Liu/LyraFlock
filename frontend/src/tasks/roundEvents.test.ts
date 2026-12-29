/** 用同一轮的公开步骤回放跨页父项、重复投递和断档后的恢复。 */
import { expect, it, vi } from 'vitest';
import { BusinessWorkbenchApiClient, type TaskHistoryEvents } from '../api/client';
import { subscribeRoundEvents } from './roundEvents';

it('同轮订阅复用已读修订，旧订阅再次离开后仍可读取已缓存的最新页', async () => {
  vi.stubGlobal('document', { hidden: false });
  const client = new BusinessWorkbenchApiClient();
  const page: TaskHistoryEvents = { task_ref: 'task_one', round_number: 1, revision: 4,
    next_before_sequence: 9, resume_after_sequence: 9, items: [{ sequence: 9, round_number: 1,
      kind: 'model', state: 'completed', activity: null, created_at: '2026-11-28T01:00:00Z' }] };
  const api = vi.spyOn(client, 'taskHistoryEvents').mockResolvedValue(page);
  const retired = subscribeRoundEvents(client, 'task_one', 1, false, vi.fn());
  retired.dispose();
  const receive = vi.fn(), view = subscribeRoundEvents(client, 'task_one', 1, false, receive);
  let peer: typeof view | undefined;
  try {
    await view.read(3);
    await view.read(4);
    retired.dispose();
    const receivedByPeer = vi.fn();
    peer = subscribeRoundEvents(client, 'task_one', 1, false, receivedByPeer);
    expect(receivedByPeer).toHaveBeenCalledWith(page);
    await peer.read(2);
    expect(api).toHaveBeenCalledTimes(1);
    expect(receive).toHaveBeenCalledWith(page, undefined);
  } finally { peer?.dispose(); view.dispose(); vi.unstubAllGlobals(); }
});

it('早发父项晚于子项闭合，游标断档后按当前轮重建一次', async () => {
  vi.stubGlobal('document', { hidden: false });
  const client = new BusinessWorkbenchApiClient();
  type Item = TaskHistoryEvents['items'][number];
  const item = (sequence: number, state: Item['state'] = 'completed'): Item => ({
    sequence, round_number: 1, state, kind: sequence === 1 ? 'delegation' : 'tool',
    parent_sequence: sequence === 1 ? null : 1, activity: sequence === 1 ? 'delegation' : 'tool',
    created_at: '2026-11-28T01:00:00Z'
  });
  const page = (sequences: Item[], resume: number, extra: Partial<TaskHistoryEvents> = {}): TaskHistoryEvents => ({
    task_ref: 'task_one', round_number: 1, revision: 1, items: sequences, resume_after_sequence: resume, ...extra
  });
  const api = vi.spyOn(client, 'taskHistoryEvents')
    .mockResolvedValueOnce(page([item(3), item(4)], 0, { next_before_sequence: 3 }))
    .mockResolvedValueOnce(page([item(1, 'dispatched'), item(2)], 0, { next_after_sequence: 2 }))
    .mockResolvedValueOnce(page([item(3), item(4)], 4))
    .mockResolvedValueOnce(page([item(1, 'unknown'), item(2), item(3), item(4)], 4, { revision: 2 }))
    .mockResolvedValueOnce(page([item(6)], 6))
    .mockResolvedValueOnce(page([item(4), item(5), item(6)], 6, { revision: 3, next_before_sequence: 4 }))
    .mockResolvedValueOnce(page([item(7)], 7, { revision: 4, next_after_sequence: 7 }))
    .mockResolvedValueOnce(page([item(8)], 8, { revision: 5 }))
    .mockResolvedValueOnce(page([item(7), item(8)], 8, { revision: 5, next_before_sequence: 7 }));
  const receive = vi.fn();
  const view = subscribeRoundEvents(client, 'task_one', 1, false, receive);
  try {
    await view.read(1);
    expect(receive.mock.lastCall?.[0]).toMatchObject({ next_before_sequence: null, resume_after_sequence: 0,
      items: [item(1, 'dispatched'), item(2), item(3), item(4)] });
    await view.read(2);
    expect(receive.mock.lastCall?.[0].items).toEqual([item(1, 'unknown'), item(2), item(3), item(4)]);
    await view.read(3);
    expect(receive.mock.lastCall?.[0].items).toEqual([item(4), item(5), item(6)]);
    await view.read(4);
    expect(receive.mock.lastCall?.[0].items).toEqual([item(7), item(8)]);
    expect(api.mock.calls.map(call => call[4])).toEqual([undefined, 0, 2, 0, 4, undefined, 6, 7, undefined]);
  } finally { view.dispose(); vi.unstubAllGlobals(); }
});
