/** 账号代际限定目录和选择。未发送的首页选择仅在内存，已创建的对话使用服务端修订。 */
import { useCallback, useEffect, useRef, useState } from 'react';
import type { AgentCard, AgentCatalog, AgentChoice, AgentProfile, AgentSubmission,
  BusinessWorkbenchApiClient, ConversationAgent } from '../api/client';
import { requestFailureMessage } from '../api/responseErrors';

export const scopeNames = { personal: '个人', organization: '组织', platform: '平台' } as const;
export const capabilityNames = { chat: '对话', tools: '工具调用', knowledge: '知识检索', vision: '图像理解', documents: '文档阅读' } as const;

export function choiceFor(item: AgentCard, preview = false): AgentChoice {
  if (!preview && (!item.can_use || !item.published_version)) throw new Error('此智能体暂不可用。');
  return { agent_id: item.agent_id, version: preview ? item.version : item.published_version!, preview };
}

export function choiceProfile(item: AgentCard | undefined, selected: AgentChoice | null): AgentProfile | undefined {
  if (!item || !selected) return;
  if (selected.preview) return item.can_manage && item.version === selected.version ? item.profile : undefined;
  return item.can_use && item.published_version === selected.version ? item.published_profile ?? undefined : undefined;
}

const empty: ConversationAgent = { revision: 0, choice: null };
type Entry = { value?: ConversationAgent; busy?: boolean; error?: string };
type Entries = Record<string, Entry>;
export type AgentWorkspace = ReturnType<typeof useAgentWorkspace>;

export function useAgentWorkspace(client: BusinessWorkbenchApiClient, enabled: boolean) {
  const [catalog, setCatalog] = useState<AgentCatalog | null>(null);
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(false);
  const generation = client.sessionGeneration;
  const lifecycle = useRef(0);
  const requests = useRef(new Map<string, AbortController>());
  const catalogRead = useRef<AbortController | null>(null);
  const [records, setRecords] = useState<Entries>({});
  const latest = useRef<Entries>({});
  const record = useCallback((id: string, next: Entry) => {
    latest.current = { ...latest.current, [id]: next };
    setRecords(latest.current);
  }, []);
  const reload = useCallback(async () => {
    if (!enabled) return;
    catalogRead.current?.abort();
    const controller = new AbortController();
    catalogRead.current = controller;
    setLoading(true);
    const active = () => !controller.signal.aborted && client.sessionGeneration === generation;
    try {
      const result = await client.agents(controller.signal);
      if (active()) { setError(''); setCatalog(result); }
    } catch (reason) {
      if (active()) { setCatalog(null); setError(requestFailureMessage(reason, '无法读取智能体，请重新加载。')); }
    } finally { if (active()) setLoading(false); }
  }, [enabled, client, generation]);
  useEffect(() => {
    void reload();
    const reads = requests.current;
    return () => {
      lifecycle.current++;
      catalogRead.current?.abort();
      reads.forEach(controller => controller.abort());
      reads.clear();
    };
  }, [reload]);

  const read = useCallback(async (id: string): Promise<ConversationAgent | undefined> => {
    if (!id || !enabled) return empty;
    if (requests.current.has(id)) return;
    const controller = new AbortController();
    requests.current.set(id, controller);
    const active = () => !controller.signal.aborted && client.sessionGeneration === generation;
    record(id, { value: latest.current[id]?.value, busy: true });
    try {
      const value = await client.conversationAgent(id, controller.signal);
      if (!active()) return;
      // 首发未受理时，服务端还没有选择。保留该草稿的身份，不能把重试悄悄切成通用助手。
      const pending = latest.current[id]?.value;
      const selected = value.revision === 0 && !value.choice && !value.unavailable &&
        pending?.revision === 0 && pending.choice ? pending : value;
      record(id, { value: selected });
      return selected;
    } catch (reason) {
      if (active()) record(id, { error: requestFailureMessage(reason, '暂时无法核对会话的智能体。') });
    } finally { if (requests.current.get(id) === controller) requests.current.delete(id); }
  }, [enabled, client, generation, record]);

  const choose = useCallback(async (id: string, choice: AgentChoice | null): Promise<boolean> => {
    if (!enabled || requests.current.has(id)) return false;
    if (!id) { record('', { value: { ...empty, choice } }); return true; }
    const token = lifecycle.current;
    const previous = latest.current[id]?.value ?? await read(id);
    if (!previous || lifecycle.current !== token || requests.current.has(id)) return false;
    const controller = new AbortController();
    requests.current.set(id, controller);
    const active = () => !controller.signal.aborted && client.sessionGeneration === generation;
    record(id, { value: previous, busy: true });
    try {
      const value = await client.selectAgent(id, choice, previous.revision, controller.signal);
      if (!active()) return false;
      record(id, { value });
      return true;
    } catch (reason) {
      if (active()) record(id, { error: requestFailureMessage(reason, '切换尚未确认，请重新核对。') });
      return false;
    } finally { if (requests.current.get(id) === controller) requests.current.delete(id); }
  }, [enabled, client, generation, read, record]);

  const beginChat = useCallback((id: string, submitted: AgentSubmission | undefined) => {
    if (!enabled || !submitted) return;
    record(id, { busy: true, value: { revision: 0, choice: submitted.agent ?? null } });
    record('', { value: empty });
  }, [enabled, record]);

  const state = useCallback((id: string) => {
    const entry = records[id];
    const value = entry?.value ?? (!id ? empty : undefined);
    const choice = value?.choice ?? null;
    const item = catalog?.items.find(card => card.agent_id === choice?.agent_id);
    const profile = choiceProfile(item, choice);
    const usage = profile && (choice?.preview ? item?.preview_usage : item?.published_usage);
    const unavailable = Boolean(value?.unavailable || (choice && catalog && !profile));
    const problem = entry?.error || error || (unavailable ? '原智能体已停用或有新版本，请重新选择。' : '');
    const busy = enabled && Boolean(entry?.busy || (!value && !entry?.error) || (!catalog && !error));
    const ready = !enabled || (!busy && !problem);
    const submission: AgentSubmission | undefined = enabled && ready && value
      ? { agent: choice ?? undefined, agent_revision: value.revision } : undefined;
    return { choice, profile, usage, problem, unavailable, busy, ready, submission };
  }, [records, catalog, enabled, error]);
  return { enabled, catalog, loading, error, reload, read, choose, state, beginChat };
}
