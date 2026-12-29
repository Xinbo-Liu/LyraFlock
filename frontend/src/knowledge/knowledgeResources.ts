/** 会话观察器的查询缓存：资料、处理中心和发布工作区共享同一键的请求及最新确认时间。 */
import { useEffect, useMemo, useSyncExternalStore } from 'react';
import { BusinessWorkbenchApiError } from '../api/client';
import { failure } from './knowledgeViews';

export type ResourceView<T> = { data: T | undefined; checking: boolean; error: string; denied: boolean; confirmedAt: number | null };
type Resource<T> = { key: string; view: ResourceView<T>; owners: Set<symbol>; listeners: Set<() => void>; revision: number;
  load: (signal: AbortSignal) => Promise<T>; live: (data: T | undefined) => boolean;
  failures: number; due: number; invalidated: boolean; controller?: AbortController; promise?: Promise<void> };

export function createKnowledgeResources(current: () => boolean, delay: (failures?: number) => number) {
  const entries = new Map<string, Resource<unknown>>();
  let timer = 0, running = false, activeReads = 0;
  const notify = (entry: Resource<unknown>) => { for (const listener of entry.listeners) listener(); };
  function collect(entry: Resource<unknown>) {
    queueMicrotask(() => {
      if (!entry.owners.size && !entry.listeners.size && !entry.promise && entries.get(entry.key) === entry) entries.delete(entry.key);
    });
  }
  function schedule() {
    window.clearTimeout(timer);
    if (!running || !current() || document.hidden || activeReads >= 2) return;
    let due = Infinity;
    for (const value of entries.values()) {
      if (value.owners.size && !value.promise) due = Math.min(due, value.due);
    }
    if (Number.isFinite(due)) timer = window.setTimeout(() => {
      for (const entry of entries.values()) if (entry.owners.size && entry.due <= Date.now()) void read(entry);
      schedule();
    }, Math.max(0, due - Date.now()));
  }
  function read<T>(entry: Resource<T>, retryDenied = false): Promise<void> {
    if (!running || !current() || document.hidden || entry.view.denied && !retryDenied) return Promise.resolve();
    // 撤权后不自动轮询，但显式刷新或重新打开时必须允许服务器重新核权。
    if (entry.view.denied) {
      entry.view = { ...entry.view, denied: false, error: '' };
      entry.invalidated = true;
    }
    if (entry.promise) return entry.promise;
    if (activeReads >= 2) { entry.due = Date.now(); schedule(); return Promise.resolve(); }
    const revision = entry.revision, controller = new AbortController();
    entry.invalidated = false;
    entry.controller = controller;
    entry.view = { ...entry.view, checking: true };
    const changed = () => notify(entry as Resource<unknown>);
    changed();
    activeReads += 1;
    const isCurrent = () => current() && !controller.signal.aborted && revision === entry.revision;
    entry.promise = Promise.resolve().then(async () => {
      if (!isCurrent()) return;
      const data = await entry.load(controller.signal);
      if (!isCurrent()) return;
      entry.failures = 0;
      entry.view = { data, checking: false, error: '', denied: false, confirmedAt: Date.now() };
    }).catch(reason => {
      if (!isCurrent()) return;
      const denied = reason instanceof BusinessWorkbenchApiError && [401, 403, 404].includes(reason.status);
      entry.failures += 1;
      entry.view = { ...entry.view, data: denied ? undefined : entry.view.data, checking: false, denied, error: failure(reason) };
    }).finally(() => {
      activeReads -= 1; entry.promise = undefined; entry.controller = undefined;
      collect(entry as Resource<unknown>);
      if (!running || !current()) return;
      entry.view = { ...entry.view, checking: false };
      entry.due = entry.invalidated ? Date.now() : !entry.view.denied && (entry.view.error || entry.live(entry.view.data))
        ? Date.now() + delay(entry.failures) : Infinity;
      changed(); schedule();
    });
    return entry.promise;
  }
  function entry<T>(key: string, load: (signal: AbortSignal) => Promise<T>, live: (data: T | undefined) => boolean) {
    let value = entries.get(key) as Resource<T> | undefined;
    if (!value) {
      value = { key, view: { data: undefined, checking: false, error: '', denied: false, confirmedAt: null },
        owners: new Set(), listeners: new Set(), revision: 0, failures: 0, due: Infinity, invalidated: false, load, live };
      entries.set(key, value as Resource<unknown>);
    }
    const held = value;
    function configure(load: Resource<T>['load'], live: Resource<T>['live']) {
      const wasLive = held.live(held.view.data);
      held.load = load; held.live = live;
      const isLive = live(held.view.data);
      if (wasLive === isLive || held.view.error || held.invalidated) return;
      if (wasLive && !isLive && held.owners.size) {
        // 父操作刚到终态时，阶段请求可能还停在旧状态；补读一次再停止轮询。
        held.revision += 1; held.invalidated = true; held.controller?.abort(); held.due = Date.now();
      } else held.due = isLive ? Date.now() + delay() : Infinity;
      schedule();
    }
    configure(load, live);
    return {
      configure,
      snapshot: () => held.view,
      subscribe: (listener: () => void) => { held.listeners.add(listener); return () => {
        held.listeners.delete(listener); collect(held as Resource<unknown>);
      }; },
      retain: () => {
        entries.set(key, held as Resource<unknown>);
        const owner = Symbol(); held.owners.add(owner);
        if (held.owners.size === 1 || held.view.confirmedAt === null || held.view.error) void read(held, true);
        schedule();
        return () => {
          held.owners.delete(owner);
          if (!held.owners.size) {
            // 快速重挂载可能复用仍在取消中的 promise，结束后必须重读而非停在空快照。
            held.revision += 1; held.invalidated = true; held.controller?.abort(); held.due = Infinity;
            collect(held as Resource<unknown>);
          }
          schedule();
        };
      },
      refresh: () => read(held, true),
      adopt: (data: T) => {
        held.revision += 1; held.controller?.abort(); held.invalidated = false;
        held.view = { data, checking: false, error: '', denied: false, confirmedAt: Date.now() };
        held.failures = 0; held.due = held.live(data) ? Date.now() + delay() : Infinity;
        notify(held as Resource<unknown>); collect(held as Resource<unknown>); schedule();
      },
    };
  }
  function invalidate(prefix = '', retryDenied = false) {
    for (const [key, value] of entries) if (key.startsWith(prefix) && (!value.view.denied || retryDenied)) {
      value.revision += 1; value.invalidated = true; value.controller?.abort();
      value.due = Date.now();
      if (value.owners.size) void read(value, retryDenied);
    }
    schedule();
  }
  return {
    entry, invalidate,
    // 用户显式刷新重新核权；后台失效仍保留撤权结论，避免恢复自动轮询。
    refresh: (prefix = '') => invalidate(prefix, true),
    start: () => { running = true; invalidate(); },
    stop: () => {
      running = false; window.clearTimeout(timer);
      for (const value of entries.values()) {
        value.revision += 1; value.controller?.abort(); value.due = Infinity; value.invalidated = true;
        value.view = { data: undefined, checking: false, denied: false, error: '', confirmedAt: null };
        notify(value);
      }
      entries.clear();
    },
  };
}

export function useKnowledgeResource<T>(observer: { resources: ReturnType<typeof createKnowledgeResources> }, key: string,
  load: (signal: AbortSignal) => Promise<T>, live: (data: T | undefined) => boolean, enabled = true, preserveWhilePaused = false) {
  const keepResource = enabled || preserveWhilePaused;
  const resource = useMemo(() => keepResource ? observer.resources.entry(key, load, live) : undefined, [observer, key, keepResource]);
  // 更新同一键的读取策略；不会因组件重渲染新建缓存或启动第二个请求。
  resource?.configure(load, live);
  const view = useSyncExternalStore(resource?.subscribe ?? noSubscription, resource?.snapshot ?? emptySnapshot) as ResourceView<T>;
  useEffect(() => enabled ? resource?.retain() : undefined, [resource, enabled]);
  return { ...view, refresh: enabled ? resource?.refresh ?? noRefresh : noRefresh, adopt: resource?.adopt ?? (() => {}) };
}

const inactiveView: ResourceView<unknown> = { data: undefined, checking: false, error: '', denied: false, confirmedAt: null };
const emptySnapshot = () => inactiveView;
const noSubscription = () => () => {};
const noRefresh = () => Promise.resolve();
