/** 会话内知识操作的唯一详情观察器；活动卡与历史详情共享请求、退避和授权失效。 */
import type { KnowledgeOperationClient } from '../api/knowledgeClient';
import { useCallback, useEffect, useMemo, useSyncExternalStore } from 'react';
import { BusinessWorkbenchApiError, type KnowledgeOperation } from '../api/client';
import { failure } from './knowledgeViews';
import { createKnowledgeResources } from './knowledgeResources';

export type OperationObservation = {
  operation: KnowledgeOperation | null; error: string; checking: boolean;
  lastConfirmedAt: number | null; denied: boolean; unavailable: boolean;
};
type Entry = { view: OperationObservation; owners: Set<symbol>; due: number; failures: number;
  promise?: Promise<KnowledgeOperation>; resolve?: (value: KnowledgeOperation) => void; reject?: (reason: unknown) => void;
  controller?: AbortController; revision: number; spaceRef?: string };
const empty: OperationObservation = { operation: null, error: '', checking: false, lastConfirmedAt: null, denied: false, unavailable: false };
class OperationIdentityError extends Error {}

/** 为暂存、操作及结果读取提供统一的前后台间隔和失败退避。 */
export function knowledgeObservationDelay(failures = 0): number {
  return failures > 0 ? [4_000, 8_000, 15_000, 30_000][Math.min(failures - 1, 3)]
    : document.hidden ? 30_000 : 2_000;
}

function createObserver(client: KnowledgeOperationClient) {
  const generation = client.sessionGeneration;
  const entries = new Map<string, Entry>(), listeners = new Set<() => void>();
  const operationListeners = new Map<string, Set<() => void>>();
  const queued = new Set<string>();
  let version = 0, running = 0, timer = 0, active = true;
  const current = () => active && client.sessionGeneration === generation;
  const resources = createKnowledgeResources(current, knowledgeObservationDelay);
  const collect = (reference: string, value: Entry) => queueMicrotask(() => {
    if (!value.owners.size && !value.promise && entries.get(reference) === value) entries.delete(reference);
  });
  const notify = (reference?: string) => {
    version += 1; for (const listener of listeners) listener();
    for (const [ref, callbacks] of operationListeners) if (!reference || ref === reference)
      for (const listener of callbacks) listener();
  };
  const entry = (reference: string, spaceRef?: string) => {
    let value = entries.get(reference);
    if (value && spaceRef && value.spaceRef && spaceRef !== value.spaceRef && !value.owners.size && !value.view.operation) {
      value.revision += 1; value.controller?.abort();
      value.reject?.(new DOMException('观察已失效', 'AbortError'));
      queued.delete(reference); value = undefined;
    }
    if (!value) {
      value = { view: empty, owners: new Set(), due: Infinity, failures: 0, revision: 0, spaceRef };
      entries.set(reference, value);
      collect(reference, value);
    }
    return value;
  };
  function nextRead(value: Entry): number {
    if (value.view.denied || value.view.unavailable) return Infinity;
    if (value.view.error) return Date.now() + knowledgeObservationDelay(value.failures);
    const operation = value.view.operation;
    if (!operation) return value.owners.size ? Date.now() : Infinity;
    const next = operation.progress.next_attempt_at && Date.parse(operation.progress.next_attempt_at);
    if (next && next > Date.now()) return next;
    return operation.progress.needs_refresh || operation.state === 'result_unknown'
      ? Date.now() + knowledgeObservationDelay() : Infinity;
  }
  function schedule() {
    window.clearTimeout(timer);
    if (!current()) return;
    const due = Math.min(...[...entries.values()].filter(value => value.owners.size && !value.promise).map(value => value.due));
    if (Number.isFinite(due)) timer = window.setTimeout(() => {
      for (const [reference, value] of entries)
        if (value.owners.size && value.due <= Date.now()) void read(reference).catch(() => {});
      schedule();
    }, Math.max(0, due - Date.now()));
  }
  function pump() {
    if (!current()) return;
    while (running < 2 && queued.size) {
      const reference = queued.values().next().value!;
      queued.delete(reference);
      const value = entry(reference), revision = value.revision;
      const controller = new AbortController(); value.controller = controller;
      running += 1;
      void client.knowledgeOperation(reference, controller.signal).then(result => {
        if (!current() || controller.signal.aborted) throw new DOMException('会话已结束', 'AbortError');
        if (result.operation_ref !== reference || value.spaceRef && result.space_ref !== value.spaceRef)
          throw new OperationIdentityError('操作归属不一致，请重新核对。');
        if (revision === value.revision) {
          const previous = value.view.operation;
          if (result.space_ref && (!previous || previous.state !== result.state
              || JSON.stringify(previous.progress) !== JSON.stringify(result.progress)))
            resources.invalidate(result.space_ref + ':');
          value.view = { operation: result, error: '', checking: false, lastConfirmedAt: Date.now(), denied: false, unavailable: false };
          value.spaceRef = result.space_ref ?? undefined;
          value.failures = 0;
        }
        if (revision !== value.revision && !value.view.operation) throw new DOMException('观察已失效', 'AbortError');
        value.resolve?.(value.view.operation ?? result);
      }).catch(reason => {
        if (current() && !controller.signal.aborted && revision === value.revision) {
          const denied = reason instanceof BusinessWorkbenchApiError && [401, 403].includes(reason.status);
          const unavailable = reason instanceof OperationIdentityError
            || reason instanceof BusinessWorkbenchApiError && reason.status === 404;
          value.view = { ...value.view, operation: denied || unavailable ? null : value.view.operation,
            error: unavailable ? '该处理记录不存在或当前不可查看。' : failure(reason), checking: false, denied, unavailable };
          value.failures += 1;
        }
        value.reject?.(reason);
      }).finally(() => {
        running -= 1; value.promise = undefined; value.controller = undefined;
        value.resolve = undefined; value.reject = undefined;
        value.view = { ...value.view, checking: false };
        value.due = nextRead(value);
        collect(reference, value);
        if (current()) { notify(reference); pump(); schedule(); }
      });
    }
  }
  function read(reference: string, spaceRef?: string): Promise<KnowledgeOperation> {
    if (!current()) return Promise.reject(new DOMException('会话已结束', 'AbortError'));
    const value = entry(reference, spaceRef);
    if (spaceRef && value.spaceRef && spaceRef !== value.spaceRef)
      return Promise.reject(new Error('操作所属空间不一致，请重新核对。'));
    if (spaceRef) value.spaceRef = spaceRef;
    if (value.promise) return value.promise;
    value.view = { ...value.view, checking: true };
    value.promise = new Promise((resolve, reject) => { value.resolve = resolve; value.reject = reject; });
    const promise = value.promise;
    queued.add(reference); notify(reference); pump(); schedule();
    return promise;
  }
  function adopt(operation: KnowledgeOperation) {
    if (!current()) return;
    const value = entry(operation.operation_ref);
    value.revision += 1;
    value.view = { operation, error: '', checking: false, lastConfirmedAt: Date.now(), denied: false, unavailable: false };
    value.spaceRef = operation.space_ref ?? undefined;
    value.failures = 0; value.due = nextRead(value); notify(operation.operation_ref); schedule();
    if (operation.space_ref) resources.invalidate(operation.space_ref + ':');
  }
  const wake = () => {
    if (!current() || document.hidden) return;
    for (const [reference, value] of entries) if (value.owners.size && Number.isFinite(nextRead(value)))
      void read(reference).catch(() => {});
    resources.invalidate();
  };
  return {
    read, adopt, resources,
    snapshot: (reference: string | undefined) => reference ? entries.get(reference)?.view ?? empty : empty,
    retain(reference: string, spaceRef?: string) {
      const value = entry(reference, spaceRef), owner = Symbol();
      value.owners.add(owner); if (spaceRef && !value.spaceRef) value.spaceRef = spaceRef;
      if (!value.view.operation && !value.view.denied && !value.view.unavailable) void read(reference, spaceRef).catch(() => {});
      schedule();
      return () => {
        value.owners.delete(owner);
        if (!value.owners.size) {
          value.revision += 1; value.due = Infinity;
          queueMicrotask(() => {
            if (value.owners.size || entries.get(reference) !== value) return;
            value.controller?.abort();
            if (queued.delete(reference)) {
              value.reject?.(new DOMException('观察已结束', 'AbortError'));
              value.promise = undefined; value.resolve = undefined; value.reject = undefined;
            }
            collect(reference, value);
          });
        }
        schedule();
      };
    },
    async resume(reference: string) {
      const operation = await client.continueKnowledgeOperation(reference);
      if (current()) adopt(operation);
      return operation;
    },
    subscribe: (listener: () => void) => { listeners.add(listener); return () => { listeners.delete(listener); }; },
    subscribeOperation(reference: string | undefined, listener: () => void) {
      if (!reference) return () => {};
      let callbacks = operationListeners.get(reference);
      if (!callbacks) { callbacks = new Set(); operationListeners.set(reference, callbacks); }
      callbacks.add(listener);
      return () => { callbacks.delete(listener); if (!callbacks.size) operationListeners.delete(reference); };
    },
    getSnapshot: () => version,
    start() {
      active = true;
      resources.start();
      document.addEventListener('visibilitychange', wake);
      window.addEventListener('online', wake); window.addEventListener('focus', wake);
      const channel = new BroadcastChannel('lyraflock-workbench-data');
      channel.onmessage = () => {
        for (const value of entries.values()) {
          value.revision += 1;
          value.view = { ...empty, checking: true };
        }
        notify(); wake();
      };
      pump(); schedule();
      return () => {
        active = false; window.clearTimeout(timer); resources.stop();
        document.removeEventListener('visibilitychange', wake);
        window.removeEventListener('online', wake); window.removeEventListener('focus', wake); channel.close();
        for (const value of entries.values()) {
          value.controller?.abort(); value.reject?.(new DOMException('会话已结束', 'AbortError'));
          if (!value.controller) {
            value.promise = undefined; value.resolve = undefined; value.reject = undefined;
            value.view = { ...value.view, checking: false }; value.due = nextRead(value);
          }
        }
        queued.clear();
      };
    },
  };
}

export type KnowledgeOperations = ReturnType<typeof createObserver>;

export function useKnowledgeOperations(client: KnowledgeOperationClient): KnowledgeOperations {
  const observer = useMemo(() => createObserver(client), [client, client.sessionGeneration]);
  useEffect(() => observer.start(), [observer]);
  return observer;
}

/** 操作详情只订阅自身快照；调用方按可见性持有读取资格。 */
export function useOperationObservation(observer: KnowledgeOperations, reference?: string) {
  return useSyncExternalStore(useCallback(listener => observer.subscribeOperation(reference, listener), [observer, reference]),
    useCallback(() => observer.snapshot(reference), [observer, reference]));
}
