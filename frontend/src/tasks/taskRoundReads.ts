/** 在同一客户端和登录代次内共享进度、授权轮次及正文流，统一管理静默续验、展示截止和订阅失效。 */
import { BusinessWorkbenchApiError, type BusinessWorkbenchApiClient, type TaskRound, type TaskProgress } from '../api/client';
import { WORKBENCH_CHANGES_CHANNEL, type WorkbenchChange } from '../shared/workbenchChanges';
import { taskNeedsPolling } from './taskStatus';

export const TASK_RESULT_DISPLAY_MS = 60_000;
export const TASK_RESULT_REFRESH_MS = 45_000;
const RENEW_RETRY_MS = 5_000;
type Scope = { taskRef?: string; conversationId?: string | null };
type Snapshot = { round: TaskRound; expiresAt: number };
type RoundListener = (snapshot: Snapshot | null, error?: unknown) => void;
type ProgressListener = (progress: TaskProgress | null, error?: unknown) => void;
type Consumer = { scope: () => Scope; changed: (accountChanged: boolean, refreshing?: boolean) => void;
  entries: Set<string>; progress: Set<string>; streams: Set<string> };
type ProgressEntry = Scope & { listeners: Map<Consumer, ProgressListener>; snapshot?: TaskProgress;
  receivedAt?: number; polling?: boolean;
  controller?: AbortController; timer?: ReturnType<typeof setTimeout> };
type Entry = Scope & { taskRef: string; roundNumber: number; controller?: AbortController;
  consumers: Map<Consumer, { receive: RoundListener; detach: (reason?: unknown) => void }>;
  promise?: Promise<Snapshot>; snapshot?: Snapshot; failures: number;
  timer?: ReturnType<typeof setTimeout>; deadline?: ReturnType<typeof setTimeout> };
export type AnswerDraft = { text: string; generating: boolean; finished: boolean };
export type AnswerPresentationObservation = { receivedAt: number };
type AnswerListener = (draft: AnswerDraft, error?: unknown, observation?: AnswerPresentationObservation | null) => void;
// consumers 保存同轮订阅归属，listeners 保存当前读取者；暂停保留订阅归属和停止错误。
type StreamEntry = Scope & { taskRef: string; roundNumber: number; consumers: Set<Consumer>; listeners: Map<Consumer, AnswerListener>;
  controller?: AbortController; timer?: ReturnType<typeof setTimeout>; cursor?: string; sequence: number;
  draftRef?: string; draft: AnswerDraft; failures: number; stopped?: { error: unknown } };
const emptyDraft = (): AnswerDraft => ({ text: '', generating: false, finished: false });
const owners = new WeakMap<BusinessWorkbenchApiClient, TaskRoundReads>();
const cancelled = () => new DOMException('任务读取已失效。', 'AbortError');
const transientFailure = (reason: unknown) => reason instanceof BusinessWorkbenchApiError
  ? reason.status === 0 || reason.status === 408 || reason.status === 429 || reason.status >= 500
  : reason instanceof TypeError;

function matches(target: Scope, change: Scope) {
  return !(change.taskRef && target.taskRef && change.taskRef !== target.taskRef)
    && !(change.conversationId && target.conversationId && change.conversationId !== target.conversationId);
}

function notifyCurrent<Listener>(listeners: Map<Consumer, Listener>, current: () => boolean,
  receive: (listener: Listener) => void) {
  // 回调可以同步退订、替换监听器或改变会话；新增读取者已通过订阅入口取得初始快照。
  for (const [consumer, listener] of [...listeners]) {
    if (!current()) break;
    if (listeners.get(consumer) === listener) receive(listener);
  }
}

class TaskRoundReads {
  readonly generation: number;
  private readonly entries = new Map<string, Entry>();
  private readonly progress = new Map<string, ProgressEntry>();
  private readonly consumers = new Set<Consumer>();
  private readonly streams = new Map<string, StreamEntry>();
  private readonly data = new BroadcastChannel('lyraflock-workbench-data');
  private readonly tasks = new BroadcastChannel(WORKBENCH_CHANGES_CHANNEL);
  private readonly account = new BroadcastChannel('lyraflock-workbench-account');
  private readonly visibility = () => this.invalidate();

  constructor(private readonly client: BusinessWorkbenchApiClient) {
    this.generation = client.sessionGeneration;
    this.data.onmessage = () => this.invalidate();
    this.account.onmessage = () => this.invalidate({}, true);
    this.tasks.onmessage = (event: MessageEvent<WorkbenchChange>) => {
      const change = event.data;
      if (!change || change.account !== client.sessionAccount) return;
      if (change.kind === 'tasks_changed') this.refresh(change);
      else if (change.kind === 'conversation_deleted' && change.conversationId) this.invalidate(change);
    };
    document.addEventListener('visibilitychange', this.visibility);
  }

  private drop(key: string, entry: Entry, reason: unknown = cancelled()) {
    if (this.entries.get(key) !== entry) return;
    this.entries.delete(key); clearTimeout(entry.timer); clearTimeout(entry.deadline); entry.controller?.abort();
    for (const [consumer, subscription] of entry.consumers) {
      consumer.entries.delete(key); subscription.detach(reason);
    }
    entry.consumers.clear(); entry.snapshot = undefined;
  }

  private refresh(scope: Scope) {
    // 普通任务变化只续读；权限、账号和页面失效仍使用 invalidate 立即撤销正文。
    for (const [key, entry] of this.entries) if (matches(entry, scope)) void this.renew(key, entry).catch(() => {});
    for (const [key, entry] of this.progress) if (matches(entry, scope)) this.dropProgress(key, entry);
    for (const consumer of [...this.consumers])
      if (matches(consumer.scope(), scope)) consumer.changed(false, true);
  }

  invalidate(scope: Scope = {}, accountChanged = false) {
    // 范围内的所有共享读取先失效，再允许任一消费者开始新读；无关任务保持原请求。
    for (const [key, entry] of this.entries) if (matches(entry, scope)) this.drop(key, entry);
    for (const [key, entry] of this.progress) if (matches(entry, scope)) this.dropProgress(key, entry);
    for (const [key, entry] of this.streams) if (matches(entry, scope)) this.dropStream(key, entry);
    for (const consumer of [...this.consumers])
      if (matches(consumer.scope(), scope)) consumer.changed(accountChanged);
  }

  subscribe(scope: () => Scope, changed: Consumer['changed']) {
    const consumer: Consumer = { scope, changed, entries: new Set(), progress: new Set(), streams: new Set() };
    this.consumers.add(consumer);
    return {
      read: (taskRef: string, roundNumber: number, revision: number | undefined,
        conversationId: string | null, signal: AbortSignal, receive: RoundListener) =>
        this.read(consumer, taskRef, roundNumber, revision, conversationId, signal, receive),
      invalidate: () => this.invalidate(scope()),
      watchAnswer: (taskRef: string, roundNumber: number, conversationId: string | null, listener: AnswerListener) =>
        this.watchAnswer(consumer, taskRef, roundNumber, conversationId, listener),
      pauseAnswer: () => this.pauseAnswer(consumer),
      stopAnswer: () => this.stopAnswer(consumer),
      watchProgress: (taskRef: string, listener: ProgressListener, freshAfter?: number) =>
        this.watchProgress(consumer, taskRef, listener, freshAfter),
      dispose: () => {
        this.stopAnswer(consumer);
        this.consumers.delete(consumer);
        for (const key of consumer.entries) {
          const entry = this.entries.get(key);
          if (!entry) continue;
          entry.consumers.get(consumer)?.detach(); entry.consumers.delete(consumer);
          if (entry.consumers.size === 0) this.drop(key, entry);
        }
        consumer.entries.clear();
        for (const key of consumer.progress) {
          const entry = this.progress.get(key);
          entry?.listeners.delete(consumer);
          if (entry?.listeners.size === 0) this.dropProgress(key, entry);
        }
        consumer.progress.clear();
        if (this.consumers.size === 0) this.dispose();
      },
    };
  }

  private dropStream(key: string, entry: StreamEntry) {
    if (this.streams.get(key) !== entry) return;
    this.streams.delete(key); this.pauseStream(entry);
    for (const consumer of entry.consumers) consumer.streams.delete(key);
    entry.consumers.clear(); entry.listeners.clear(); entry.stopped = undefined;
  }

  private pauseStream(entry: StreamEntry) {
    // 释放连接并清空草稿与游标；订阅的结束状态和停止错误由共享记录保留。
    clearTimeout(entry.timer); entry.timer = undefined;
    entry.controller?.abort(); entry.controller = undefined;
    entry.cursor = undefined; entry.sequence = 0; entry.draftRef = undefined;
    entry.draft = { ...emptyDraft(), finished: entry.draft.finished };
  }

  private pauseAnswer(consumer: Consumer) {
    for (const key of consumer.streams) {
      const entry = this.streams.get(key);
      if (!entry) continue;
      entry.listeners.delete(consumer);
      if (entry.listeners.size === 0) this.pauseStream(entry);
    }
  }

  private stopAnswer(consumer: Consumer, except?: string) {
    for (const key of consumer.streams) {
      if (key === except) continue;
      const entry = this.streams.get(key);
      consumer.streams.delete(key);
      if (!entry) continue;
      entry.listeners.delete(consumer); entry.consumers.delete(consumer);
      if (entry.consumers.size === 0) this.dropStream(key, entry);
      else if (entry.listeners.size === 0) this.pauseStream(entry);
    }
  }

  private watchAnswer(consumer: Consumer, taskRef: string, roundNumber: number,
    conversationId: string | null, listener: AnswerListener) {
    if (document.hidden || !this.consumers.has(consumer) || this.generation !== this.client.sessionGeneration) return;
    const key = `${taskRef}:${roundNumber}`;
    this.stopAnswer(consumer, key);
    let entry = this.streams.get(key);
    if (!entry) {
      entry = { taskRef, conversationId, roundNumber, consumers: new Set(), listeners: new Map(), sequence: 0,
        draft: emptyDraft(), failures: 0 };
      this.streams.set(key, entry);
    }
    entry.consumers.add(consumer); entry.listeners.set(consumer, listener); consumer.streams.add(key);
    // 新加入或恢复读取的消费者接收同一草稿和停止错误；停止状态阻止自动重连。
    // 共享草稿重放没有本次实收首片证据，不补造浏览器接收时刻。
    listener(entry.draft, entry.stopped?.error, null);
    if (!entry.controller && !entry.timer && !entry.draft.finished && !entry.stopped) void this.readAnswer(key, entry);
  }

  private async readAnswer(key: string, entry: StreamEntry) {
    const controller = new AbortController(); entry.controller = controller; entry.timer = undefined;
    const current = () => this.streams.get(key) === entry && !controller.signal.aborted && !document.hidden
      && this.generation === this.client.sessionGeneration && entry.listeners.size > 0;
    const publish = (error?: unknown, observation?: AnswerPresentationObservation) => {
      notifyCurrent(entry.listeners, current, listener => listener(entry.draft, error, observation));
    };
    let retry = true;
    try {
      // 初始快照回调可能同步释放订阅，派发前须确认仍有有效读取者。
      if (!current()) return;
      await this.client.taskAnswerStream(entry.taskRef, entry.roundNumber, entry.cursor, event => {
        if (!current()) return;
        if (event.event_type === 'stream.error') throw new BusinessWorkbenchApiError(event.error.message,
          event.error.code, event.trace_id, event.error.code === 'SSE_CURSOR_EXPIRED' ? 410
            : ['INTERNAL_ERROR', 'SERVICE_NOT_READY', 'PERMISSION_SERVICE_UNAVAILABLE'].includes(event.error.code) ? 503 : 403);
        if (event.sequence <= entry.sequence) return;
        let observation: AnswerPresentationObservation | undefined;
        if (event.event_type === 'answer.started') {
          entry.draftRef = event.draft_ref!; entry.draft = { text: '', generating: true, finished: false };
        } else if (event.event_type === 'answer.delta') {
          if (event.sequence !== entry.sequence + 1 || entry.draftRef !== event.draft_ref || !entry.draft.generating)
            throw new BusinessWorkbenchApiError('正文流数据不完整，请重新读取本轮。', 'ANSWER_STREAM_INVALID');
          const text = entry.draft.text + event.delta_text;
          if (text.length > 64000 && [...text].length > 64000) throw new Error('answer_draft_too_large');
          if (!entry.draft.text && event.delta_text) {
            try { observation = { receivedAt: performance.now() }; }
            catch { /* 时刻不可用时省略观测，不中断正文读取。 */ }
          }
          entry.draft = { ...entry.draft, text };
        } else if (event.event_type === 'round.finished' && event.state === 'completed'
          && event.sequence === entry.sequence + 1) {
          // 连续成功终态保留草稿等待授权结果；事件缺口可能跨过拒绝和新尝试，必须清除旧稿。
          entry.draftRef = undefined; entry.draft = { ...entry.draft, generating: false, finished: true };
        } else {
          entry.draftRef = undefined; entry.draft = { ...emptyDraft(), finished: event.event_type === 'round.finished' };
        }
        entry.sequence = event.sequence; entry.cursor = event.event_id; entry.failures = 0;
        publish(undefined, observation);
      }, controller.signal);
    } catch (reason) {
      if (!current()) return;
      // 网络中断保留最后完整帧及游标；授权或协议失败必须立即清除草稿。
      if (!(reason instanceof TypeError)) {
        entry.draft = emptyDraft(); entry.draftRef = undefined; entry.cursor = undefined; entry.sequence = 0;
      }
      const expired = reason instanceof BusinessWorkbenchApiError && reason.code === 'SSE_CURSOR_EXPIRED';
      retry = expired || reason instanceof TypeError || (reason instanceof BusinessWorkbenchApiError
        && (reason.status === 408 || reason.status === 429 || reason.status >= 500));
      entry.stopped = retry ? undefined : { error: reason };
      entry.failures += 1;
      publish(expired ? undefined : reason);
    } finally {
      if (entry.controller === controller) entry.controller = undefined;
      if (current() && retry && !entry.draft.finished) entry.timer = setTimeout(() => void this.readAnswer(key, entry),
        entry.failures ? Math.min(10000, 1000 * 2 ** Math.min(entry.failures - 1, 4)) : 200);
    }
  }

  private dropProgress(key: string, entry: ProgressEntry) {
    if (this.progress.get(key) !== entry) return;
    this.progress.delete(key); clearTimeout(entry.timer); entry.controller?.abort();
    for (const consumer of entry.listeners.keys()) consumer.progress.delete(key);
    entry.listeners.clear(); entry.snapshot = undefined;
  }

  private watchProgress(consumer: Consumer, taskRef: string, listener: ProgressListener, freshAfter = 0) {
    if (document.hidden || !this.consumers.has(consumer) || this.generation !== this.client.sessionGeneration) return;
    let entry = this.progress.get(taskRef);
    if (!entry) {
      entry = { taskRef, listeners: new Map() }; this.progress.set(taskRef, entry);
    }
    entry.listeners.set(consumer, listener); consumer.progress.add(taskRef);
    if (entry.snapshot && (entry.receivedAt ?? 0) >= freshAfter) listener(entry.snapshot);
    else if (!entry.controller) {
      clearTimeout(entry.timer);
      void this.readProgress(taskRef, entry);
    }
  }

  private async readProgress(taskRef: string, entry: ProgressEntry) {
    const controller = new AbortController(); entry.controller = controller;
    const current = () => this.progress.get(taskRef) === entry && !controller.signal.aborted && !document.hidden
      && this.generation === this.client.sessionGeneration && entry.listeners.size > 0;
    try {
      const progress = await this.client.taskProgress(taskRef, controller.signal, false);
      if (!current()) return;
      if (progress.task_ref !== taskRef) throw new Error('task_progress_identity_changed');
      entry.snapshot = progress; entry.receivedAt = Date.now(); entry.conversationId = progress.conversation_id;
      entry.polling = taskNeedsPolling(progress.state);
      notifyCurrent(entry.listeners, current, listener => listener(progress));
    } catch (reason) {
      if (current()) {
        const temporary = transientFailure(reason);
        // 进度暂时不可用不撤销仍在有效期内的轮次；明确拒权同步清除同任务全部读取者。
        if (!temporary) { this.failTask(taskRef, reason); return; }
        if (entry.snapshot && taskNeedsPolling(entry.snapshot.state)) {
          entry.snapshot = undefined; entry.receivedAt = undefined;
        }
        // 错误没有可供新订阅重放的快照；同次广播接纳新读取者，并逐个核验会话。
        for (const listener of entry.listeners.values()) {
          if (!current()) break;
          listener(entry.snapshot ?? null, reason);
        }
      }
    } finally {
      if (entry.controller === controller) entry.controller = undefined;
      // 等待用户输入和终态均停止高频轮询；可见消费者消失或账户改变时也不能续发。
      if (current() && entry.polling) entry.timer = setTimeout(() => void this.readProgress(taskRef, entry), 5000);
    }
  }

  private failTask(taskRef: string, reason: unknown) {
    const progress = this.progress.get(taskRef);
    const stopped = progress && (progress.controller ?? new AbortController());
    if (progress) {
      clearTimeout(progress.timer); stopped!.abort(); progress.controller = stopped;
      progress.snapshot = undefined; progress.receivedAt = undefined; progress.polling = false;
    }
    for (const [key, entry] of [...this.entries]) if (entry.taskRef === taskRef) this.failRound(key, entry, reason);
    for (const [key, entry] of [...this.streams]) if (entry.taskRef === taskRef) {
      const listeners = [...entry.listeners.values()];
      this.dropStream(key, entry);
      for (const receive of listeners) receive(emptyDraft(), reason);
    }
    if (progress) {
      // 同次拒权广播中加入的读取者接收同一错误，不在回调内自动启动另一条读取。
      for (const receive of progress.listeners.values()) {
        if (this.progress.get(taskRef) !== progress || this.generation !== this.client.sessionGeneration) break;
        receive(null, reason);
      }
      if (progress.controller === stopped) progress.controller = undefined;
    }
  }

  readFailed(taskRef: string, scope: 'task' | 'round', reason: unknown) {
    if (this.generation !== this.client.sessionGeneration || document.hidden
      || !(reason instanceof BusinessWorkbenchApiError && reason.status === 404 && reason.code === 'TASK_NOT_FOUND')) return;
    if (scope === 'task') { this.failTask(taskRef, reason); return; }
    // 轮次或引用原件缺失也使用 TASK_NOT_FOUND；只有新的安全进度可以确认整个任务是否仍可见。
    const progress = this.progress.get(taskRef);
    if (progress) {
      progress.controller?.abort(); clearTimeout(progress.timer);
      void this.readProgress(taskRef, progress);
    }
  }

  private failRound(key: string, entry: Entry, reason: unknown) {
    if (this.entries.get(key) !== entry) return;
    const listeners = [...entry.consumers.values()].map(item => item.receive);
    this.drop(key, entry, reason);
    for (const receive of listeners) receive(null, reason);
  }

  private renew(key: string, entry: Entry): Promise<Snapshot> {
    if (entry.promise) return entry.promise;
    const controller = new AbortController(); entry.controller = controller;
    clearTimeout(entry.timer);
    const current = () => this.entries.get(key) === entry && !controller.signal.aborted && !document.hidden
      && this.generation === this.client.sessionGeneration;
    const previous = entry.snapshot;
    entry.promise = this.client.taskRound(entry.taskRef, entry.roundNumber, controller.signal).then(round => {
      if (!current()) throw cancelled();
      if (round.task_ref !== entry.taskRef || round.round_number !== entry.roundNumber)
        throw new BusinessWorkbenchApiError('任务状态已变化，请刷新核对当前任务。', 'TASK_ROUND_IDENTITY_CHANGED', '', 409);
      // 正文未变时保留原对象；续验时间变化不重建 Markdown、引用及业务卡片。
      const body = previous && JSON.stringify(previous.round) === JSON.stringify(round) ? previous.round : round;
      const snapshot = { round: body, expiresAt: Date.now() + TASK_RESULT_DISPLAY_MS };
      entry.snapshot = snapshot; entry.failures = 0;
      clearTimeout(entry.deadline);
      entry.deadline = setTimeout(() => this.failRound(key, entry,
        new BusinessWorkbenchApiError('回答的访问状态未能及时确认，请重新读取。', 'TASK_ROUND_EXPIRED')), TASK_RESULT_DISPLAY_MS);
      entry.timer = setTimeout(() => void this.renew(key, entry).catch(() => {}), TASK_RESULT_REFRESH_MS);
      if (previous) notifyCurrent(entry.consumers, current, subscription => subscription.receive(snapshot));
      return snapshot;
    }).catch(reason => {
      if (!current()) throw reason;
      if (entry.snapshot && entry.snapshot.expiresAt > Date.now() && transientFailure(reason)) {
        entry.failures += 1;
        // 临时故障只在原截止内有限补试；等待和失败均不能延长已读正文的期限。
        if (entry.failures <= 2 && Date.now() + RENEW_RETRY_MS < entry.snapshot.expiresAt)
          entry.timer = setTimeout(() => void this.renew(key, entry).catch(() => {}), RENEW_RETRY_MS);
      } else {
        this.failRound(key, entry, reason);
        this.readFailed(entry.taskRef, 'round', reason);
      }
      throw reason;
    }).finally(() => {
      if (entry.controller === controller) { entry.controller = undefined; entry.promise = undefined; }
    });
    return entry.promise;
  }

  private read(consumer: Consumer, taskRef: string, roundNumber: number, revision: number | undefined,
    conversationId: string | null, signal: AbortSignal, receive: RoundListener): Promise<Snapshot> {
    if (signal.aborted || document.hidden || !this.consumers.has(consumer)
      || this.generation !== this.client.sessionGeneration) return Promise.reject(cancelled());
    const key = `${taskRef}:${roundNumber}`;
    let entry = this.entries.get(key);
    if (entry?.snapshot && entry.snapshot.expiresAt <= Date.now()) {
      this.failRound(key, entry, new Error('回答已到期，请重新读取。')); entry = undefined;
    }
    if (!entry) {
      entry = { taskRef, roundNumber, conversationId, consumers: new Map(), failures: 0 };
      this.entries.set(key, entry);
    }
    const owned = entry;
    owned.consumers.get(consumer)?.detach();
    consumer.entries.add(key);
    return new Promise((resolve, reject) => {
      let settled = false;
      const detach = (reason: unknown = cancelled()) => { signal.removeEventListener('abort', abort); if (!settled) { settled = true; reject(reason); } };
      const abort = () => {
        detach(); owned.consumers.delete(consumer); consumer.entries.delete(key);
        if (owned.consumers.size === 0) this.drop(key, owned);
      };
      owned.consumers.set(consumer, { receive, detach });
      signal.addEventListener('abort', abort, { once: true });
      const snapshot = owned.snapshot;
      const result = snapshot && (revision === undefined ? !snapshot.round.is_current
        : snapshot.round.is_current && snapshot.round.revision === revision)
        ? Promise.resolve(snapshot) : this.renew(key, owned);
      result.then(value => { if (!settled) { settled = true; resolve(value); } },
        reason => { if (!settled) { settled = true; reject(reason); } });
    });
  }

  dispose() {
    for (const [key, entry] of this.entries) this.drop(key, entry);
    for (const [key, entry] of this.progress) this.dropProgress(key, entry);
    for (const [key, entry] of this.streams) this.dropStream(key, entry);
    this.data.close(); this.tasks.close(); this.account.close();
    document.removeEventListener('visibilitychange', this.visibility);
    if (owners.get(this.client) === this) owners.delete(this.client);
  }
}

export function subscribeTaskRoundReads(client: BusinessWorkbenchApiClient, scope: () => Scope,
  changed: Consumer['changed']) {
  let owner = owners.get(client);
  if (owner && owner.generation !== client.sessionGeneration) {
    owner.invalidate({}, true); owner.dispose(); owner = undefined;
  }
  if (!owner) { owner = new TaskRoundReads(client); owners.set(client, owner); }
  return owner.subscribe(scope, changed);
}

export function taskReadFailed(client: BusinessWorkbenchApiClient, taskRef: string, scope: 'task' | 'round', reason: unknown) {
  owners.get(client)?.readFailed(taskRef, scope, reason);
}
