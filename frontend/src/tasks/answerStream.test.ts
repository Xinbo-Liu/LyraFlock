/** 验证未结束的网络正文、固定轮次续读与跨组件订阅生命周期。 */
// @vitest-environment jsdom
import { afterEach, expect, it, vi } from 'vitest';
import { BusinessWorkbenchApiClient, BusinessWorkbenchApiError, type TaskAnswerEvent } from '../api/client';
import { subscribeTaskRoundReads, TASK_RESULT_REFRESH_MS } from './taskRoundReads';

afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); vi.useRealTimers(); });

function event(sequence: number, kind: 'answer.started' | 'answer.delta' | 'answer.reset' | 'round.finished',
  delta: string | null = null) {
  return { event_id: `cursor_${sequence}`, task_ref: 'task_stream', round_number: 1, sequence,
    event_type: kind, draft_ref: kind === 'round.finished' ? null : 'draft_1', delta_text: delta,
    state: kind === 'round.finished' ? 'completed' : null, created_at: '2026-10-23T00:00:00Z' } satisfies TaskAnswerEvent;
}

function frame(value: TaskAnswerEvent) {
  return `${value.event_type === 'stream.error' ? '' : `id: ${value.event_id}\n`}event: ${value.event_type}\ndata: ${JSON.stringify(value)}\n\n`;
}

it('上游未结束时收到完整 UTF-8 分片，残帧不发布，续读只发送 Last-Event-ID', async () => {
  let source!: ReadableStreamDefaultController<Uint8Array>;
  const stream = new ReadableStream<Uint8Array>({ start(controller) { source = controller; } });
  const fetcher = vi.fn<typeof fetch>().mockResolvedValue(new Response(stream, { headers: { 'Content-Type': 'text/event-stream' } }));
  vi.stubGlobal('fetch', fetcher);
  const client = new BusinessWorkbenchApiClient(), receive = vi.fn();
  const pending = client.taskAnswerStream('task_stream', 1, 'cursor_1', receive, new AbortController().signal);
  const first = '## 公开摘要\n\n**范围**说明😀';
  const bytes = new TextEncoder().encode(frame(event(2, 'answer.delta', first)).replaceAll('\n', '\r'));
  for (const byte of bytes) source.enqueue(Uint8Array.of(byte));
  await vi.waitFor(() => expect(receive).toHaveBeenCalledTimes(1));
  expect(receive.mock.calls[0][0]).toMatchObject({ delta_text: first, sequence: 2 });
  expect(new Headers(fetcher.mock.calls[0][1]?.headers).get('Last-Event-ID')).toBe('cursor_1');
  expect(String(fetcher.mock.calls[0][0])).toContain('/tasks/task_stream/rounds/1/stream');
  const updates = [event(3, 'answer.delta', '\n- 第一项正文'), event(4, 'answer.delta', '\n[公开依据](https://example.test/) 后续内容')];
  for (const update of updates) source.enqueue(new TextEncoder().encode(frame(update)));
  const reset = event(5, 'answer.reset'), finished = event(6, 'round.finished');
  source.enqueue(new TextEncoder().encode(frame(reset) + frame(finished)));
  await vi.waitFor(() => expect(receive).toHaveBeenCalledTimes(5));
  expect(receive.mock.calls.slice(1).map(([value]) => value)).toEqual([...updates, reset, finished]);
  source.enqueue(new TextEncoder().encode('id: cursor_7\nevent: answer.delta\ndata: {'));
  source.close(); await pending;
  expect(receive).toHaveBeenCalledTimes(5);
});

it('JSON 转义后的 4 KiB 正文跨网络分块仍逐事件原样交付', async () => {
  const first = event(1, 'answer.delta', '\u0001'.repeat(4096));
  const second = event(2, 'answer.delta', '\u0002'.repeat(4096));
  const encoded = frame(second).replaceAll('\n', '\r\n'), encoder = new TextEncoder();
  const firstCr = encoded.indexOf('\r') + 1;
  const body = new ReadableStream<Uint8Array>({ start(controller) {
    controller.enqueue(encoder.encode(frame(first) + encoded.slice(0, firstCr)));
    controller.enqueue(encoder.encode(encoded.slice(firstCr, 20000)));
    controller.enqueue(encoder.encode(encoded.slice(20000)));
    controller.close();
  } });
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(body, {
    headers: { 'Content-Type': 'Text/Event-Stream; charset=UTF-8' }
  })));
  const receive = vi.fn();
  await new BusinessWorkbenchApiClient().taskAnswerStream('task_stream', 1, undefined, receive,
    new AbortController().signal);
  expect(receive.mock.calls.map(([value]) => value)).toEqual([first, second]);
});

it.each(['session', 'abort'] as const)('%s 回调后停止同批事件并立即释放单帧连接', async kind => {
  for (const count of [2, 1]) {
    const cancelled = vi.fn(), controller = new AbortController(), client = new BusinessWorkbenchApiClient();
    const body = new ReadableStream<Uint8Array>({ start(source) {
      source.enqueue(new TextEncoder().encode(frame(event(1, 'answer.started'))
        + (count === 2 ? frame(event(2, 'answer.delta', '后续正文')) : '')));
      if (count === 2) source.close();
    }, cancel: cancelled });
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(body, {
      headers: { 'Content-Type': 'text/event-stream' }
    })));
    const receive = vi.fn(() => { if (kind === 'session') client.clearSession(); else controller.abort(); });
    await expect(client.taskAnswerStream('task_stream', 1, undefined, receive, controller.signal))
      .rejects.toMatchObject(kind === 'session' ? { code: 'SESSION_CHANGED' } : { name: 'AbortError' });
    expect(receive).toHaveBeenCalledOnce();
    expect(body.locked).toBe(false);
    if (count === 1) expect(cancelled).toHaveBeenCalledOnce();
  }
});

it.each(['wrong-round', 'invalid-frame', 'oversize-complete', 'oversize-pending', 'wrong-content-type'] as const)('%s 正文不会传给消费者并释放读取器', async kind => {
  const wrong = { ...event(1, 'answer.started'), round_number: 2 };
  let text = kind === 'wrong-round' ? frame(wrong) : kind === 'invalid-frame'
    ? 'event: answer.delta\ndata: {}\n\n' : kind === 'wrong-content-type'
      ? frame(event(1, 'answer.started')) : frame({ ...event(1, 'answer.started'), draft_ref: 'x'.repeat(32769) });
  if (kind === 'oversize-pending') text = text.slice(0, -2);
  const cancelled = vi.fn();
  const body = new ReadableStream<Uint8Array>({ start(c) { c.enqueue(new TextEncoder().encode(text)); }, cancel: cancelled });
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(body, { headers: {
    'Content-Type': kind === 'wrong-content-type' ? 'text/plain' : 'text/event-stream'
  } })));
  const receive = vi.fn();
  await expect(new BusinessWorkbenchApiClient().taskAnswerStream('task_stream', 1, undefined, receive,
    new AbortController().signal)).rejects.toMatchObject({ code: 'ANSWER_STREAM_INVALID' });
  expect(receive).not.toHaveBeenCalled(); expect(cancelled).toHaveBeenCalledOnce();
});

it.each(['invalid-utf8', 'permission', 'sequence-gap', 'network'] as const)('%s 在真实读取边界区分永久失败与网络中断', async kind => {
  vi.useFakeTimers(); vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
  vi.stubGlobal('BroadcastChannel', class { onmessage = null; close() {} });
  let source!: ReadableStreamDefaultController<Uint8Array>;
  const cancelled = vi.fn();
  const body = new ReadableStream<Uint8Array>({ start(controller) { source = controller; }, cancel: cancelled });
  const fetcher = vi.fn<typeof fetch>()
    .mockResolvedValueOnce(new Response(body, { headers: { 'Content-Type': 'text/event-stream' } }))
    .mockImplementation(() => new Promise(() => {}));
  vi.stubGlobal('fetch', fetcher);
  const client = new BusinessWorkbenchApiClient();
  const reads = subscribeTaskRoundReads(client, () => ({ taskRef: 'task_stream' }), vi.fn());
  const second = subscribeTaskRoundReads(client, () => ({ taskRef: 'task_stream' }), vi.fn());
  const receive = vi.fn();
  try {
    reads.watchAnswer('task_stream', 1, null, receive);
    source.enqueue(new TextEncoder().encode(frame(event(1, 'answer.started')) + frame(event(2, 'answer.delta', '已读草稿'))));
    await vi.advanceTimersByTimeAsync(0);
    expect(receive.mock.lastCall?.[0].text).toBe('已读草稿');
    if (kind === 'invalid-utf8') source.enqueue(Uint8Array.of(0xff));
    else if (kind === 'permission') source.enqueue(new TextEncoder().encode(frame({
      event_type: 'stream.error', task_ref: 'task_stream', round_number: 1, trace_id: 'trace_denied',
      error: { code: 'PERMISSION_DENIED', message: '本轮已无读取权限。' }
    })));
    else if (kind === 'sequence-gap') source.enqueue(new TextEncoder().encode(frame(event(4, 'answer.delta', '缺口后的正文'))));
    else source.error(new TypeError('网络连接中断'));
    await vi.advanceTimersByTimeAsync(0);
    if (kind !== 'network') {
      const code = kind === 'permission' ? 'PERMISSION_DENIED' : 'ANSWER_STREAM_INVALID';
      expect(receive.mock.lastCall?.[0].text).toBe('');
      expect(receive.mock.lastCall?.[1]).toMatchObject({ code });
      expect(cancelled).toHaveBeenCalledOnce();
      // 进度暂停、重复注册及新组件加入都不能抹掉同轮永久错误或重启网络读取。
      reads.pauseAnswer();
      reads.watchAnswer('task_stream', 1, null, receive);
      const joined = vi.fn(); second.watchAnswer('task_stream', 1, null, joined);
      await vi.advanceTimersByTimeAsync(10_000);
      expect(fetcher).toHaveBeenCalledOnce();
      expect(receive.mock.lastCall?.[1]).toMatchObject({ code });
      expect(joined.mock.lastCall?.[1]).toMatchObject({ code });
      reads.invalidate();
      reads.watchAnswer('task_stream', 1, null, receive);
      expect(fetcher).toHaveBeenCalledTimes(2);
      expect(receive.mock.lastCall?.[1]).toBeUndefined();
      expect(new Headers(fetcher.mock.lastCall?.[1]?.headers).has('Last-Event-ID')).toBe(false);
    } else {
      expect(receive.mock.lastCall?.[0].text).toBe('已读草稿');
      expect(receive.mock.lastCall?.[1]).toBeInstanceOf(TypeError);
      await vi.advanceTimersByTimeAsync(1000);
      expect(fetcher).toHaveBeenCalledTimes(2);
      expect(new Headers(fetcher.mock.lastCall?.[1]?.headers).get('Last-Event-ID')).toBe('cursor_2');
    }
  } finally { reads.dispose(); second.dispose(); }
});

function subscriptions() {
  vi.useFakeTimers(); vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
  vi.stubGlobal('BroadcastChannel', class { onmessage = null; close() {} });
  const client = new BusinessWorkbenchApiClient();
  const calls: { receive: (event: TaskAnswerEvent) => void; signal: AbortSignal; finish: () => void }[] = [];
  const read = vi.spyOn(client, 'taskAnswerStream').mockImplementation((_task, _round, _cursor, receive, signal) =>
    new Promise<void>(resolve => { calls.push({ receive, signal, finish: resolve });
      signal.addEventListener('abort', () => resolve(), { once: true }); }));
  const changed = vi.fn();
  const first = subscribeTaskRoundReads(client, () => ({ taskRef: 'task_stream' }), changed);
  const second = subscribeTaskRoundReads(client, () => ({ taskRef: 'task_stream' }), changed);
  return { client, read, calls, first, second, changed };
}

it('同轮多组件共用订阅，窗口结束携游标续读去重，撤回后清空正文', async () => {
  const { read, calls, first, second } = subscriptions(), a = vi.fn(), b = vi.fn();
  try {
    first.watchAnswer('task_stream', 1, null, a); second.watchAnswer('task_stream', 1, null, b);
    expect(read).toHaveBeenCalledOnce();
    calls[0].receive(event(1, 'answer.started')); calls[0].receive(event(2, 'answer.delta', '首段'));
    expect(a.mock.lastCall?.[0].text).toBe('首段'); expect(b.mock.lastCall?.[0].text).toBe('首段');
    const firstReceived = a.mock.lastCall?.[2];
    expect(firstReceived).toEqual({ receivedAt: expect.any(Number) });
    expect(b.mock.lastCall?.[2]).toBe(firstReceived);
    second.watchAnswer('task_stream', 1, null, b);
    expect(b.mock.lastCall?.[2]).toBeNull();
    first.dispose(); expect(calls[0].signal.aborted).toBe(false);
    calls[0].finish(); await vi.advanceTimersByTimeAsync(200);
    expect(read).toHaveBeenCalledTimes(2); expect(read.mock.lastCall?.[2]).toBe('cursor_2');
    const received = b.mock.calls.length;
    calls[1].receive(event(2, 'answer.delta', '首段')); expect(b.mock.lastCall?.[0].text).toBe('首段');
    expect(b.mock.calls).toHaveLength(received);
    // 回收可使 reset 和新尝试的开始跳号，只有同一草稿的增量必须紧邻前帧。
    calls[1].receive(event(7, 'answer.reset')); expect(b.mock.lastCall?.[0].text).toBe('');
    calls[1].receive({ ...event(10, 'answer.started'), draft_ref: 'draft_2' });
    const clock = vi.spyOn(performance, 'now').mockImplementationOnce(() => { throw new Error('clock unavailable'); });
    calls[1].receive({ ...event(11, 'answer.delta', '第二稿的独立正文。'), draft_ref: 'draft_2' });
    clock.mockRestore();
    expect(b.mock.lastCall?.[0]).toEqual({ text: '第二稿的独立正文。', generating: true, finished: false });
    expect(b.mock.lastCall?.[1]).toBeUndefined();
    expect(b.mock.lastCall?.[2]).toBeUndefined();
    calls[1].receive(event(12, 'round.finished'));
    expect(b.mock.lastCall?.[0]).toEqual({ text: '第二稿的独立正文。', generating: false, finished: true });
  } finally { first.dispose(); second.dispose(); }
});

it('暂停只撤下本消费者，全部暂停释放连接和草稿，恢复从完整轮次重读', async () => {
  const { read, calls, first, second } = subscriptions(), a = vi.fn(), b = vi.fn();
  try {
    first.watchAnswer('task_stream', 1, null, a); second.watchAnswer('task_stream', 1, null, b);
    calls[0].receive(event(1, 'answer.started')); calls[0].receive(event(2, 'answer.delta', '暂停前正文'));
    first.pauseAnswer();
    expect(calls[0].signal.aborted).toBe(false);
    const count = a.mock.calls.length;
    calls[0].receive(event(3, 'answer.delta', '另一组件仍在读取'));
    expect(a).toHaveBeenCalledTimes(count);
    expect(b.mock.lastCall?.[0].text).toBe('暂停前正文另一组件仍在读取');
    second.pauseAnswer();
    expect(calls[0].signal.aborted).toBe(true);
    await vi.advanceTimersByTimeAsync(10_000);
    expect(read).toHaveBeenCalledOnce();
    first.watchAnswer('task_stream', 1, null, a);
    expect(a.mock.lastCall?.[0]).toEqual({ text: '', generating: false, finished: false });
    expect(read).toHaveBeenCalledTimes(2); expect(read.mock.lastCall?.[2]).toBeUndefined();
    calls[0].receive(event(4, 'answer.delta', '旧连接迟到'));
    expect(a.mock.lastCall?.[0].text).toBe('');
    second.watchAnswer('task_stream', 1, null, b);
    expect(read).toHaveBeenCalledTimes(2);
    calls[1].receive(event(1, 'answer.started')); calls[1].receive(event(2, 'answer.delta', '重新授权的完整草稿'));
    expect(a.mock.lastCall?.[0].text).toBe('重新授权的完整草稿');
    expect(b.mock.lastCall?.[0].text).toBe('重新授权的完整草稿');
  } finally { first.dispose(); second.dispose(); }
});

it('释放的消费者不能通过迟到回调重新发起进度或正文读取', () => {
  const { client, read, calls, first, second } = subscriptions();
  const progress = vi.spyOn(client, 'taskProgress').mockImplementation(() => new Promise(() => {}));
  try {
    first.watchAnswer('task_stream', 1, null, vi.fn());
    first.pauseAnswer(); first.dispose();
    expect(calls[0].signal.aborted).toBe(true);
    first.watchAnswer('task_stream', 1, null, vi.fn());
    first.watchProgress('task_stream', vi.fn());
    expect(read).toHaveBeenCalledOnce(); expect(progress).not.toHaveBeenCalled();
    second.watchAnswer('task_stream', 1, null, vi.fn());
    expect(read).toHaveBeenCalledTimes(2);
  } finally { first.dispose(); second.dispose(); }
});

it('订阅初始回调内退出时不派发已失去所有者的网络读取', () => {
  const { read, first, second } = subscriptions();
  try {
    first.watchAnswer('task_stream', 1, null, () => first.dispose());
    expect(read).not.toHaveBeenCalled();
    second.watchAnswer('task_stream', 1, null, vi.fn());
    expect(read).toHaveBeenCalledOnce();
  } finally { first.dispose(); second.dispose(); }
});

it('页面隐藏释放共享订阅，恢复后重新读取，账户代次变化丢弃迟到正文', () => {
  const { client, calls, first, second, changed } = subscriptions(), a = vi.fn();
  let replacement: ReturnType<typeof subscribeTaskRoundReads> | undefined;
  try {
    first.watchAnswer('task_stream', 1, null, a);
    calls[0].receive(event(1, 'answer.started'));
    vi.spyOn(document, 'hidden', 'get').mockReturnValue(true); document.dispatchEvent(new Event('visibilitychange'));
    expect(calls[0].signal.aborted).toBe(true); expect(changed).toHaveBeenCalled();
    const count = a.mock.calls.length; calls[0].receive(event(2, 'answer.delta', '隐藏后迟到'));
    expect(a).toHaveBeenCalledTimes(count);
    vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
    first.watchAnswer('task_stream', 1, null, a); expect(calls).toHaveLength(2);
    client.clearSession();
    replacement = subscribeTaskRoundReads(client, () => ({ taskRef: 'task_stream' }), vi.fn());
    expect(calls[1].signal.aborted).toBe(true);
    calls[1].receive(event(2, 'answer.delta', '旧账户')); expect(a.mock.lastCall?.[0].text).toBe('');
  } finally { first.dispose(); second.dispose(); replacement?.dispose(); }
});


it('成功终态跨过已回收事件时清空旧尝试草稿', () => {
  const { calls, first, second } = subscriptions(), receive = vi.fn();
  try {
    first.watchAnswer('task_stream', 1, null, receive);
    calls[0].receive(event(1, 'answer.started'));
    calls[0].receive(event(2, 'answer.delta', '第一稿的公开摘要。'));
    expect(receive.mock.lastCall?.[0].text).toBe('第一稿的公开摘要。');
    // 拒绝后的 reset 和第二次尝试已被压缩，慢读者直接取得本轮成功终态。
    calls[0].receive(event(7, 'round.finished'));
    expect(receive.mock.lastCall?.[0]).toEqual({ text: '', generating: false, finished: true });
  } finally { first.dispose(); second.dispose(); }
});

it.each(['dispose', 'pause', 'replace', 'join', 'session'] as const)('正文广播中 %s 只通知仍有效的读取者一次', action => {
  const { client, calls, first, second } = subscriptions(), received = vi.fn(), replacement = vi.fn();
  let joined: ReturnType<typeof subscribeTaskRoundReads> | undefined;
  try {
    first.watchAnswer('task_stream', 1, null, draft => {
      if (draft.text !== '一帧') return;
      if (action === 'dispose') second.dispose();
      else if (action === 'pause') second.pauseAnswer();
      else if (action === 'replace') second.watchAnswer('task_stream', 1, null, replacement);
      else if (action === 'session') client.clearSession();
      else {
        joined = subscribeTaskRoundReads(client, () => ({ taskRef: 'task_stream' }), vi.fn());
        joined.watchAnswer('task_stream', 1, null, replacement);
      }
    });
    second.watchAnswer('task_stream', 1, null, received);
    calls[0].receive(event(1, 'answer.started')); received.mockClear();
    calls[0].receive(event(2, 'answer.delta', '一帧'));
    expect(received).toHaveBeenCalledTimes(action === 'join' ? 1 : 0);
    expect(replacement).toHaveBeenCalledTimes(['replace', 'join'].includes(action) ? 1 : 0);
  } finally { first.dispose(); second.dispose(); joined?.dispose(); }
});

it.each([['session', 0], ['session', 503], ['session', 403], ['join', 503], ['join', 403]] as const)(
  '进度广播 %s（HTTP故障=%s）保持读取者有效性', async (action, failure) => {
  const { client, first, second } = subscriptions(), received = vi.fn();
  let joined: ReturnType<typeof subscribeTaskRoundReads> | undefined;
  const newlyReceived = vi.fn();
  const read = vi.spyOn(client, 'taskProgress');
  if (failure) read.mockRejectedValue(new BusinessWorkbenchApiError('暂不可用',
    failure === 403 ? 'PERMISSION_DENIED' : 'SERVICE_NOT_READY', '', failure));
  else read.mockResolvedValue({ task_ref: 'task_stream', conversation_id: 'conversation_one', goal: '查询',
    state: 'completed', revision: 1, round_number: 1, model_calls: 1, tool_calls: 0, requires_input: false,
    events: [], events_truncated: false, created_at: '2026-10-23T00:00:00Z', updated_at: '2026-10-23T00:00:00Z' });
  const roundFailure = vi.fn((snapshot: unknown) => {
    if (snapshot === null && roundFailure.mock.calls.length === 1) {
      void first.read('task_stream', 1, 1, null, new AbortController().signal, roundFailure).catch(() => undefined);
    }
  });
  if (action === 'join' && failure === 403) {
    vi.spyOn(client, 'taskRound').mockResolvedValue({ task_ref: 'task_stream', round_number: 1, revision: 1,
      is_current: true, state: 'completed', result: { task_ref: 'task_stream', state: 'completed', outputs: [] } });
    await first.read('task_stream', 1, 1, null, new AbortController().signal, roundFailure);
  }
  first.watchProgress('task_stream', () => {
    if (action === 'session') client.clearSession();
    else {
      joined = subscribeTaskRoundReads(client, () => ({ taskRef: 'task_stream' }), vi.fn());
      joined.watchProgress('task_stream', newlyReceived);
    }
  });
  second.watchProgress('task_stream', received);
  try {
    await vi.advanceTimersByTimeAsync(0);
    expect(received).toHaveBeenCalledTimes(action === 'join' ? 1 : 0);
    expect(newlyReceived).toHaveBeenCalledTimes(action === 'join' ? 1 : 0);
    if (action === 'join') {
      expect(newlyReceived.mock.calls[0]).toEqual(received.mock.calls[0]);
      expect(read).toHaveBeenCalledOnce();
    }
    if (action === 'join' && failure === 403) expect(roundFailure).toHaveBeenCalledOnce();
  } finally { first.dispose(); second.dispose(); joined?.dispose(); }
});

it('轮次续验广播不再通知被前一回调释放的消费者', async () => {
  const { client, first, second } = subscriptions(), received = vi.fn();
  vi.spyOn(client, 'taskRound').mockResolvedValue({ task_ref: 'task_stream', round_number: 1, revision: 1,
    is_current: true, state: 'completed', result: { task_ref: 'task_stream', state: 'completed', outputs: [{ kind: 'message' as const, output_ref: 'out_answer', markdown: '已授权正文' }],
      citations: [], limitations: [] } });
  try {
    await Promise.all([
      first.read('task_stream', 1, undefined, null, new AbortController().signal, () => second.dispose()),
      second.read('task_stream', 1, undefined, null, new AbortController().signal, received),
    ]);
    await vi.advanceTimersByTimeAsync(TASK_RESULT_REFRESH_MS);
    expect(received).not.toHaveBeenCalled();
  } finally { first.dispose(); second.dispose(); }
});
