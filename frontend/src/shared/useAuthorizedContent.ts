/** 管理授权正文的初次读取、访问续验和失效清除；替换读取或离开时取消请求，续验只更新访问快照。 */
import type { KnowledgeSessionClient } from '../api/knowledgeClient';
import { useCallback, useEffect, useRef, useState } from 'react';
import type { ContentAccess } from '../api/client';

export function useAuthorizedContent<T extends ContentAccess>(client: KnowledgeSessionClient, spaceRef: string,
  renew: (value: T, signal: AbortSignal) => Promise<ContentAccess>, onInvalidated?: () => void) {
  const invalidated = useRef(onInvalidated); invalidated.current = onInvalidated;
  const [value, setValue] = useState<T | null>(null);
  const [message, setMessage] = useState('');
  const [busy, setBusy] = useState(false);
  const generation = useRef(0);
  const remaining = useRef(0);
  const reading = useRef<AbortController | null>(null);
  const renewing = useRef<AbortController | null>(null);
  const clear = useCallback((reason = '内容已清除，请重新读取以核对当前权限。') => {
    generation.current++; reading.current?.abort(); renewing.current?.abort();
    setValue(null); setBusy(false); setMessage(reason);
  }, []);
  const invalidate = useCallback((reason: string) => { clear(reason); invalidated.current?.(); }, [clear]);
  const load = useCallback(async (read: (signal: AbortSignal) => Promise<T>) => {
    const current = ++generation.current;
    reading.current?.abort(); renewing.current?.abort();
    const controller = new AbortController(); reading.current = controller;
    const started = performance.now();
    setValue(null); setMessage(''); setBusy(true);
    try {
      const result = await read(controller.signal);
      if (current === generation.current && !document.hidden) {
        remaining.current = Math.max(0, Date.parse(result.expires_at) - Date.parse(result.checked_at)
          - (performance.now() - started));
        if (!(remaining.current > 0)) { invalidate('本次读取已到期，请重新核对权限。'); return; }
        setValue(result);
      }
    } catch (reason) {
      if (current === generation.current) {
        setMessage(reason instanceof Error ? reason.message : '读取未完成。'); invalidated.current?.();
      }
    } finally {
      if (reading.current === controller) reading.current = null;
      if (current === generation.current) setBusy(false);
    }
  }, [invalidate]);
  useEffect(() => {
    clear('');
    return () => { generation.current++; reading.current?.abort(); renewing.current?.abort(); };
  }, [client, spaceRef, clear]);
  useEffect(() => {
    const changed = () => clear();
    const visible = () => { if (document.hidden) clear(); };
    const channel = new BroadcastChannel('lyraflock-workbench-account'); channel.onmessage = changed;
    document.addEventListener('visibilitychange', visible);
    return () => { channel.close(); document.removeEventListener('visibilitychange', visible); };
  }, [clear]);
  useEffect(() => {
    if (!value) return;
    let stopped = false;
    let checking = false;
    const controller = new AbortController(); renewing.current = controller;
    const current = generation.current;
    let timer = 0;
    const active = () => !stopped && current === generation.current && !document.hidden;
    const expired = () => { if (active()) invalidate('内容已到期或访问状态已变化，请重新读取。'); };
    const expires = window.setTimeout(expired, remaining.current);
    const check = async () => {
      if (!active() || checking) return;
      checking = true;
      const started = performance.now();
      try {
        const result = await renew(value, controller.signal);
        if (!active()) return;
        remaining.current = Math.max(0, Date.parse(result.expires_at) - Date.parse(result.checked_at)
          - (performance.now() - started));
        if (result.content_binding_digest !== value.content_binding_digest || !(remaining.current > 0)) {
          expired(); return;
        }
        setValue(previous => previous === value ? { ...previous, ...result } : previous);
      } catch { expired(); }
    };
    const channel = new BroadcastChannel('lyraflock-workbench-data'); channel.onmessage = () => void check();
    timer = window.setTimeout(() => void check(), 2000);
    return () => {
      stopped = true; controller.abort();
      if (renewing.current === controller) renewing.current = null;
      channel.close(); window.clearTimeout(timer); window.clearTimeout(expires);
    };
  }, [renew, value, invalidate]);
  return { value, busy, message, load, clear };
}
