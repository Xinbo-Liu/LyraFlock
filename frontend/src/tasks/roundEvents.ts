/** 同一账户、任务和轮次共用安全步骤。进度版本驱动续读，最后一个读取者离开即释放快照。 */
import type { BusinessWorkbenchApiClient, TaskHistoryEvents } from '../api/client';
import { taskReadFailed } from './taskRoundReads';

type Receive = (page: TaskHistoryEvents | null, error?: unknown) => void;
type ReadPage = (after?: number) => Promise<TaskHistoryEvents>;
type Feed = { listeners: Set<Receive>; page: TaskHistoryEvents | null; revision?: number; controller?: AbortController };
const feeds = new WeakMap<BusinessWorkbenchApiClient, Map<string, Feed>>();
class CursorGap extends Error {}

export function requireRoundEventPage(page: TaskHistoryEvents, task: string, round: number, before?: number) {
  if (page.task_ref !== task || page.round_number !== round
    || page.items.some(item => item.round_number !== round || (before !== undefined && item.sequence >= before))
    || (page.next_before_sequence != null && page.next_before_sequence !== page.items[0]?.sequence))
    throw new Error('任务步骤与所读轮次或分页游标不一致。');
}

async function readWindow(previous: TaskHistoryEvents | null, read: ReadPage) {
  let page = previous;
  if (page?.resume_after_sequence == null) {
    page = await read();
    // 初始窗口只在未闭合父项落在窗口之外时补读；轮次结论由安全进度或原轮快照提供。
    if (page.resume_after_sequence == null || !page.items.length || page.resume_after_sequence >= page.items[0].sequence - 1)
      return page;
  }
  const start = page.resume_after_sequence!;
  let after = start, unsettled: number | undefined, revision: number | undefined;
  const updates: TaskHistoryEvents['items'] = [];
  for (;;) {
    const delta = await read(after);
    revision ??= delta.revision;
    const last = delta.items.at(-1)?.sequence ?? after;
    if (delta.revision !== revision || delta.revision < page.revision || delta.resume_after_sequence == null || delta.resume_after_sequence < after || delta.resume_after_sequence > last
      || delta.items.some((item, index) => index ? item.sequence !== delta.items[index - 1].sequence + 1
        : item.sequence <= after || (after > 0 && item.sequence !== after + 1))
      || (delta.next_after_sequence != null && (delta.next_after_sequence !== last || last <= after))) throw new CursorGap();
    updates.push(...delta.items);
    if (delta.resume_after_sequence < last) unsettled ??= delta.resume_after_sequence;
    if (delta.next_after_sequence == null) {
      // 每个续页都已核对序号连续，原窗口只需保留这段更新前后的记录。
      const merged = updates.length ? page.items.filter(item => item.sequence < updates[0].sequence)
        .concat(updates, page.items.filter(item => item.sequence > last)) : page.items;
      const extended = merged.length && page.items.length && merged[0].sequence < page.items[0].sequence;
      return { ...delta, items: merged, resume_after_sequence: unsettled ?? delta.resume_after_sequence,
        next_before_sequence: extended ? (start ? merged[0].sequence : null) : page.next_before_sequence };
    }
    after = delta.next_after_sequence;
  }
}

export function subscribeRoundEvents(client: BusinessWorkbenchApiClient, task: string, round: number, redacted: boolean, receive: Receive) {
  const generation = client.sessionGeneration;
  const key = JSON.stringify([generation, task, round, redacted]);
  const group = feeds.get(client) ?? new Map<string, Feed>();
  feeds.set(client, group);
  const feed: Feed = group.get(key) ?? { listeners: new Set(), page: null };
  group.set(key, feed); feed.listeners.add(receive);
  if (feed.page) receive(feed.page);

  const publish = (page: TaskHistoryEvents | null, error?: unknown) => {
    feed.page = page;
    for (const listener of feed.listeners) listener(page, error);
  };
  const clear = (error: unknown) => {
    feed.controller?.abort(); feed.controller = undefined; feed.revision = undefined; publish(null, error);
    taskReadFailed(client, task, 'round', error);
  };
  const read = async (revision: number) => {
    if (generation !== client.sessionGeneration || (feed.revision !== undefined && revision <= feed.revision)) return;
    feed.controller?.abort();
    const request = new AbortController();
    feed.controller = request; feed.revision = revision;
    const current = () => !request.signal.aborted && !document.hidden && generation === client.sessionGeneration;
    const fetchPage: ReadPage = async after => {
      const page = await client.taskHistoryEvents(task, round, undefined, request.signal, after);
      if (!current()) throw new DOMException('读取已结束', 'AbortError');
      requireRoundEventPage(page, task, round);
      return page;
    };
    try {
      let page: TaskHistoryEvents;
      try { page = await readWindow(feed.page, fetchPage); }
      catch (error) {
        if (!(error instanceof CursorGap) || !current()) throw error;
        page = await readWindow(null, fetchPage);
      }
      if (current()) {
        feed.revision = Math.max(revision, page.revision);
        publish(page);
      }
    } catch (error) { if (current()) clear(error); }
    finally { if (feed.controller === request) feed.controller = undefined; }
  };
  return { read, clear, dispose: () => {
    if (feed.listeners.delete(receive) && !feed.listeners.size) { feed.controller?.abort(); group.delete(key); }
  } };
}
