/** 轮次目录与指定轮步骤分别分页；查看更早步骤时保留阅读窗口，明确刷新才回到最新页。 */
import { useEffect, useRef, useState } from 'react';
import { BusinessWorkbenchApiError, type BusinessWorkbenchApiClient, type TaskHistory,
  type TaskHistoryEvents, type TaskProgress } from '../api/client';
import { taskError } from './taskStatus';
import { requireRoundEventPage, subscribeRoundEvents } from './roundEvents';
import { taskReadFailed } from './taskRoundReads';

export function useTaskHistory(client: BusinessWorkbenchApiClient, progress: TaskProgress | null,
  selectedRound: number | undefined, refresh: number, directoryTaskRef?: string, readDirectory = true) {
  const generation = client.sessionGeneration;
  const taskRef = progress?.task_ref ?? '';
  const number = selectedRound ?? progress?.round_number ?? 0;
  const redacted = progress?.state === 'revoked';
  const scope = JSON.stringify([generation, taskRef, number, redacted]);
  const current = useRef(scope); current.current = scope;
  const [directory, setDirectory] = useState<{ client: BusinessWorkbenchApiClient; scope: string; value: TaskHistory } | null>(null);
  const [events, setEvents] = useState<{ client: BusinessWorkbenchApiClient; scope: string; value: TaskHistoryEvents } | null>(null);
  const [roundsError, setRoundsError] = useState('');
  const [eventsError, setEventsError] = useState('');
  const [busy, setBusy] = useState(false);
  const [updates, setUpdates] = useState(false);
  const [eventRefresh, setEventRefresh] = useState(0);
  const older = useRef(false);
  const extra = useRef<{ kind: 'rounds' | 'events'; controller: AbortController } | null>(null);
  const directoryRequest = useRef<AbortController | null>(null);
  const lastDirectoryRead = useRef<{ client: BusinessWorkbenchApiClient; key: string } | null>(null);
  const feed = useRef<ReturnType<typeof subscribeRoundEvents> | null>(null);
  // 刷新时安全进度短暂为空，已读目录仍归属所选任务；只有重新获权后才可展示。
  const directoryScope = JSON.stringify([generation, directoryTaskRef, redacted]);
  const readFailed = (kind: 'rounds' | 'events', reason: unknown, shared = false) => {
    if (kind === 'events' && !shared && feed.current) { feed.current.clear(reason); return; }
    if (extra.current?.kind === kind) { extra.current.controller.abort(); extra.current = null; setBusy(false); }
    if (kind === 'events') {
      older.current = false; setEvents(null); setUpdates(false); setEventsError(taskError(reason));
    }
    else {
      lastDirectoryRead.current = null;
      setRoundsError(taskError(reason));
      if (reason instanceof BusinessWorkbenchApiError && [401, 403, 404].includes(reason.status)) setDirectory(null);
      if (reason instanceof BusinessWorkbenchApiError && reason.status === 404 && reason.code === 'TASK_NOT_FOUND') {
        directoryRequest.current?.abort(); extra.current?.controller.abort(); extra.current = null;
        feed.current?.dispose(); feed.current = null;
        setEvents(null); setBusy(false); setUpdates(false);
      }
      taskReadFailed(client, taskRef, 'task', reason);
    }
  };
  const mergeRounds = (value: TaskHistory, olderPage = false) => setDirectory(previous => {
    const retained = previous?.client === client && previous.scope === directoryScope ? previous.value : null;
    const merged = new Map(retained?.items.map(item => [item.round_number, item]) ?? []);
    value.items.forEach(item => merged.set(item.round_number, item));
    const items = [...merged.values()].sort((a, b) => b.round_number - a.round_number);
    // 任务轮从 1 连续编号；较老的已读项不能证明中间页已覆盖，续页先补最新连续区间后的缺口。
    const next = items.find((item, index) => item.round_number > (items[index + 1]?.round_number ?? 0) + 1);
    return { client, scope: directoryScope, value: { ...(olderPage && retained ? retained : value),
      items, next_before_round: next?.round_number ?? null } };
  });
  useEffect(() => {
    older.current = false; extra.current?.controller.abort(); extra.current = null;
    setEvents(null); setEventsError(''); setBusy(false); setUpdates(false);
    return () => extra.current?.controller.abort();
  }, [client, scope, refresh]);
  useEffect(() => setRoundsError(''), [client, directoryScope, refresh]);
  useEffect(() => {
    setDirectory(previous => previous?.client === client && previous.scope === directoryScope ? previous : null);
    if (!progress || directoryTaskRef !== taskRef || document.hidden) { lastDirectoryRead.current = null; return; }
    const key = JSON.stringify([directoryScope, progress.revision, refresh]);
    // 同一修订再次查看用量时复用成功读取；进度失效、拒权或显式刷新后重新核对。
    if (!readDirectory || (lastDirectoryRead.current?.client === client && lastDirectoryRead.current.key === key)) return;
    const controller = new AbortController(); directoryRequest.current = controller;
    void client.taskHistory(taskRef, undefined, controller.signal).then(value => {
      if (controller.signal.aborted || document.hidden || generation !== client.sessionGeneration) return;
      if (value.task_ref !== taskRef) throw new Error('task_history_identity_changed');
      mergeRounds(value);
      if (value.revision >= progress.revision) lastDirectoryRead.current = { client, key };
      setRoundsError('');
    }).catch(reason => { if (!controller.signal.aborted) readFailed('rounds', reason); });
    return () => { controller.abort(); if (directoryRequest.current === controller) directoryRequest.current = null; };
  }, [client, directoryScope, taskRef, progress?.revision, refresh, readDirectory]);
  const eventVersion = progress?.revision ?? 0;
  useEffect(() => {
    if (!taskRef || !number || document.hidden) return;
    const subscription = subscribeRoundEvents(client, taskRef, number, redacted, (value, reason) => {
      if (document.hidden || generation !== client.sessionGeneration || current.current !== scope) return;
      if (!value) { readFailed('events', reason, true); return; }
      if (older.current) { setUpdates(true); return; }
      setEvents({ client, scope, value }); setUpdates(false);
      setEventsError('');
    });
    feed.current = subscription;
    return () => { subscription.dispose(); feed.current = null; };
  }, [client, scope, refresh, eventRefresh]);
  useEffect(() => {
    if (older.current) setUpdates(true);
    else void feed.current?.read(eventVersion);
  }, [client, scope, eventVersion, refresh, eventRefresh]);
  const history = directory?.client === client && directory.scope === directoryScope && progress ? directory.value : null;
  const page = events?.client === client && events.scope === scope && progress ? events.value : null;
  async function load(kind: 'rounds' | 'events') {
    if (busy || !progress || document.hidden) return;
    const cursor = kind === 'rounds' ? history?.next_before_round : page?.next_before_sequence;
    if (!cursor) return;
    const controller = new AbortController(); extra.current?.controller.abort(); extra.current = { kind, controller };
    // 在派发前固定窗口，不能等旧页响应之后才阻止进度刷新替换当前页。
    if (kind === 'events') older.current = true;
    setBusy(true);
    const valid = () => !controller.signal.aborted && current.current === scope && !document.hidden
      && generation === client.sessionGeneration;
    try {
      if (kind === 'rounds') {
        const value = await client.taskHistory(taskRef, cursor, controller.signal);
        if (!valid()) return;
        if (value.task_ref !== taskRef || value.items.some(item => item.round_number >= cursor))
          throw new Error('task_history_cursor_invalid');
        mergeRounds(value, true);
        setRoundsError('');
      } else {
        const value = await client.taskHistoryEvents(taskRef, number, cursor, controller.signal);
        if (!valid()) return;
        requireRoundEventPage(value, taskRef, number, cursor);
        setEvents(previous => previous && previous.scope === scope ? { ...previous,
          value: { ...previous.value, items: [...value.items, ...previous.value.items],
            next_before_sequence: value.next_before_sequence } } : previous);
        setEventsError('');
      }
    } catch (reason) { if (valid()) readFailed(kind, reason); }
    finally { if (valid()) setBusy(false); }
  }
  return { history, events: page, roundsError: progress ? roundsError : '', eventsError: progress ? eventsError : '',
    busy, updates,
    loadRounds: () => load('rounds'), loadEvents: () => load('events'),
    refreshEvents: () => {
      if (extra.current?.kind === 'events') { extra.current.controller.abort(); extra.current = null; setBusy(false); }
      older.current = false; setUpdates(false); setEventRefresh(value => value + 1);
    } };
}
