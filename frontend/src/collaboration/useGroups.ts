/** 按会话订阅协作记录，合并多窗口通知与定时读取，忽略过期回包。 */
import { useCallback, useEffect, useRef, useState } from 'react';
import type { BusinessWorkbenchApiClient, CollaborationDetail, CollaborationView, TaskList } from '../api/client';
import { BusinessWorkbenchApiError, requestFailureMessage } from '../api/responseErrors';
import { WORKBENCH_CHANGES_CHANNEL, type WorkbenchChange } from '../shared/workbenchChanges';

function merge(old: CollaborationView[], page: CollaborationView[]) {
  const groups = new Map(old.map(group => [group.group_ref, group]));
  for (const group of page) {
    if ((groups.get(group.group_ref)?.revision ?? 0) <= group.revision) groups.set(group.group_ref, group);
  }
  return [...groups.values()].sort((a, b) => b.created_at.localeCompare(a.created_at) || b.group_ref.localeCompare(a.group_ref));
}

/** 分组和来源只在对应账号与对话中可用。组件由会话和账号代际分开挂载。 */
export function useGroups(client: BusinessWorkbenchApiClient, conversationId: string, open: boolean,
  focus: string, showBoard: boolean, onChange: (groups: CollaborationView[]) => void) {
  const generation = client.sessionGeneration;
  const callback = useRef(onChange); callback.current = onChange;
  const [groups, setGroups] = useState<CollaborationView[]>([]);
  const [detail, setDetail] = useState<CollaborationDetail>();
  const [earlier, setEarlier] = useState<string | null>();
  const [sources, setSources] = useState<TaskList>({ items: [] });
  const [error, setError] = useState('');
  const [epoch, setEpoch] = useState(0);
  const [busy, setBusy] = useState(false);
  const [ready, setReady] = useState(!conversationId);
  const scope = useRef<AbortController | null>(null);
  const signature = useRef<string | undefined>(undefined);
  const refresh = useCallback(() => { setDetail(undefined); setEpoch(previous => previous + 1); }, []);
  const handle = useCallback((reason: unknown) => {
    setDetail(undefined);
    if (reason instanceof BusinessWorkbenchApiError && [401, 403, 404].includes(reason.status)) {
      setGroups([]); setSources({ items: [] }); setEarlier(null);
    }
    setError(requestFailureMessage(reason, '读取协作记录失败，请重新加载。'));
  }, []);
  const accept = useCallback((next: CollaborationView) => {
    if (next.conversation_id === conversationId) setGroups(previous => merge(previous, [next]));
    refresh();
  }, [conversationId, refresh]);
  useEffect(() => {
    setDetail(undefined);
    // 重查目录时只保留表单里的版本引用，不沿用上次已获权的任务标题。
    setSources({ items: [] });
    if (!conversationId) return;
    const requests = new AbortController();
    scope.current = requests;
    const { signal } = requests;
    const active = () => !signal.aborted && generation === client.sessionGeneration;
    let task: ReturnType<typeof setTimeout> | undefined;
    let inFlight = false;
    async function read() {
      clearTimeout(task);
      if (!active() || document.hidden || inFlight) return;
      inFlight = true;
      let delay = open ? 6000 : 24000;
      try {
        const page = await client.collaborations(conversationId, undefined, signal);
        if (!active()) return;
        const items = page.items.filter(group => group.conversation_id === conversationId);
        const index = focus ? items.findIndex(group => group.group_ref === focus) : 0;
        const current = items[index];
        let fresh: CollaborationDetail | undefined;
        if (showBoard && ((focus && !current) || (current && !current.interruption &&
            current.nodes.some(node => node.state === 'blocked' || node.reason === 'evidence_incomplete')))) {
          const ref = focus || current.group_ref;
          const selected = await client.collaboration(conversationId, ref, signal);
          if (!active()) return;
          if (selected.conversation_id === conversationId && selected.group_ref === ref &&
              selected.revision >= (current?.revision ?? 0)) {
            // 草稿仅随当前详情显示，不合入目录、会话回调或控制请求。
            const { drafts, ...status } = selected;
            if (current) items[index] = status; else items.push(status);
            if (drafts?.length && !document.hidden) fresh = selected;
          }
        }
        if (!active()) return;
        setDetail(fresh);
        setGroups(old => merge(old, items));
        setEarlier(old => old === undefined ? page.next_before ?? null : old);
        setError(''); setReady(true);
        if (items.some(group => group.state === 'running' || group.state === 'stopping')) delay = 1050;
        else if (items.some(group => group.state === 'waiting')) delay = 2800;
        const stamp = JSON.stringify(items.map(group => [group.group_ref, group.nodes.map(node => [node.task_ref, node.round_number])]));
        if (signature.current !== stamp && items.some(group => group.nodes.some(node => node.task_ref))) {
          // 首次读图时调度器可能已受理分支，不能只监听第二次以后的变化。
          callback.current(items);
        }
        signature.current = stamp;
      } catch (reason) {
        if (active()) handle(reason);
      } finally {
        inFlight = false;
        if (active() && !document.hidden) task = setTimeout(read, delay);
      }
    }
    const channel = new BroadcastChannel(WORKBENCH_CHANGES_CHANNEL);
    channel.onmessage = (event: MessageEvent<WorkbenchChange>) => {
      const update = event.data;
      if (update.kind === 'tasks_changed' && update.account === client.sessionAccount
          && (!update.conversationId || update.conversationId === conversationId)) void read();
    };
    const visibility = () => {
      if (document.hidden) { clearTimeout(task); setDetail(undefined); setSources({ items: [] }); } else refresh();
    };
    document.addEventListener('visibilitychange', visibility);
    void read();
    if (open) void client.tasks(signal, conversationId).then(page => {
      if (active() && !document.hidden) setSources(page);
    }).catch(reason => { if (active()) handle(reason); });
    setBusy(false);
    return () => {
      requests.abort(); clearTimeout(task); channel.close();
      document.removeEventListener('visibilitychange', visibility);
    };
  }, [client, generation, conversationId, open, focus, showBoard, epoch, handle, refresh]);

  async function more(kind: 'groups' | 'sources') {
    const request = scope.current;
    if (busy || !request) return;
    const active = () => !request.signal.aborted && generation === client.sessionGeneration;
    setBusy(true);
    try {
      if (kind === 'groups' && earlier) {
        const page = await client.collaborations(conversationId, earlier, request.signal);
        if (!active()) return;
        setGroups(prev => merge(prev, page.items.filter(group => group.conversation_id === conversationId)));
        setEarlier(page.next_before ?? null);
      } else if (kind === 'sources' && sources.next_before_task_ref) {
        const page = await client.tasks(request.signal, conversationId, sources.next_before_task_ref);
        if (!active() || document.hidden) return;
        setSources({ ...page, items: [...sources.items, ...page.items.filter(item =>
          !sources.items.some(old => old.task_ref === item.task_ref))] });
      }
    } catch (reason) {
      if (active()) handle(reason);
    } finally { if (active()) setBusy(false); }
  }
  return { groups, detail, earlier, sources, ready, refresh, more, busy, error, accept };
}
