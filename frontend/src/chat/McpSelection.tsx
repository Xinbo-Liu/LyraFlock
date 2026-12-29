/** 个人默认与本条选择分别保存；目录读取不握手，发送时仍由任务核验服务准入。 */
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { HelpPopover } from '../shared/HelpPopover';
import type { BusinessWorkbenchApiClient, MessageMcp, PluginDirectory } from '../api/client';
import { WORKBENCH_CHANGES_CHANNEL, publishWorkbenchChange, type WorkbenchChange } from '../shared/workbenchChanges';

type PreferenceEdit = { selected: boolean; saving: boolean; error?: string };
type PreferenceState = { client: BusinessWorkbenchApiClient; generation: number; ids: string[];
  loaded: boolean; loading: boolean; error: string; edits: Record<string, PreferenceEdit> };

export function resolveMcpSelection(defaults: readonly string[], frozen?: MessageMcp,
  overrides: Readonly<Record<string, boolean>> = {}): MessageMcp & { plugin_ids: string[] } {
  const ids = new Set(frozen?.plugin_ids ?? defaults);
  for (const [id, selected] of Object.entries(overrides)) {
    if (selected) ids.add(id); else ids.delete(id);
  }
  return { plugin_ids: [...ids].sort() };
}

export function useMcpPreferences(client: BusinessWorkbenchApiClient, visible: boolean) {
  const generation = client.sessionGeneration;
  const empty = (): PreferenceState => ({ client, generation, ids: [], loaded: false,
    loading: false, error: '', edits: {} });
  const [state, setState] = useState<PreferenceState>(empty);
  const scope = useRef({ client, generation }); scope.current = { client, generation };
  const shown = useRef(visible); shown.current = visible;
  const reading = useRef<AbortController | null>(null);
  const writing = useRef(new Map<string, AbortController>());
  const changes = useRef<BroadcastChannel | null>(null);
  const current = state.client === client && state.generation === generation ? state : empty();
  const refresh = useCallback(async () => {
    if (!shown.current || document.hidden) return;
    reading.current?.abort();
    const request = new AbortController(); reading.current = request;
    const active = () => !request.signal.aborted && scope.current.client === client
      && scope.current.generation === generation && client.sessionGeneration === generation;
    setState(previous => ({ ...(previous.client === client && previous.generation === generation ? previous
      : { client, generation, ids: [], loaded: false, edits: {} }), loading: true, error: '' }));
    try {
      const value = await client.mcpPreferences(request.signal);
      if (active()) setState(previous => ({ ...previous, ids: value.plugin_ids, loaded: true, loading: false, error: '' }));
    } catch (reason) {
      if (active()) setState(previous => ({ ...previous, loading: false,
        error: reason instanceof Error ? reason.message : '无法读取默认选择。' }));
    }
  }, [client, generation]);
  useEffect(() => {
    const channel = new BroadcastChannel(WORKBENCH_CHANGES_CHANNEL);
    changes.current = channel;
    channel.onmessage = (event: MessageEvent<WorkbenchChange>) => {
      if (event.data?.kind === 'mcp_preferences_changed' && event.data.account === client.sessionAccount) void refresh();
    };
    const onVisible = () => { if (!document.hidden) void refresh(); };
    document.addEventListener('visibilitychange', onVisible);
    return () => {
      reading.current?.abort();
      for (const request of writing.current.values()) request.abort();
      writing.current.clear(); channel.close(); changes.current = null;
      document.removeEventListener('visibilitychange', onVisible);
    };
  }, [client, generation, refresh]);
  useEffect(() => {
    if (visible) void refresh(); else reading.current?.abort();
  }, [visible, refresh]);
  async function save(id: string, selected: boolean) {
    if (writing.current.has(id)) return;
    reading.current?.abort();
    const request = new AbortController(); writing.current.set(id, request);
    const active = () => !request.signal.aborted && scope.current.client === client
      && scope.current.generation === generation && client.sessionGeneration === generation;
    setState(previous => ({ ...previous, loading: false,
      edits: { ...previous.edits, [id]: { selected, saving: true } } }));
    try {
      const value = await client.updateMcpPreference(id, selected, request.signal);
      if (!active()) return;
      setState(previous => {
        const edits = { ...previous.edits }; delete edits[id];
        const ids = new Set(previous.ids); if (value.plugin_ids.includes(id)) ids.add(id); else ids.delete(id);
        return { ...previous, ids: [...ids].sort(), edits };
      });
      publishWorkbenchChange({ kind: 'mcp_preferences_changed', account: client.sessionAccount }, changes.current);
      // 重新读取同一主体的集合，合并另一窗口或并发服务写入的已提交选择。
      void refresh();
    } catch (reason) {
      if (active()) setState(previous => ({ ...previous, edits: { ...previous.edits,
        [id]: { selected, saving: false, error: reason instanceof Error ? reason.message : '无法保存默认选择。' } } }));
    } finally {
      if (writing.current.get(id) === request) writing.current.delete(id);
    }
  }
  return { ...current, refresh, save };
}

export function McpSelection({ client, ids, allowedIds, visible, disabled, preferences, usesDefaults, onChange, onUseNone, onReady, onConfigure }: {
  onConfigure?: () => void;
  allowedIds?: string[] | null;
  client: BusinessWorkbenchApiClient; ids: string[]; visible: boolean; disabled: boolean;
  preferences: ReturnType<typeof useMcpPreferences>; usesDefaults: boolean;
  onChange: (id: string, selected: boolean) => void; onUseNone: () => void; onReady: (ready: boolean, names: string, pending: boolean) => void;
}) {
  const [items, setItems] = useState<PluginDirectory['items']>([]);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(true);
  const [revision, setRevision] = useState(0);
  const needsDirectory = visible || ids.length > 0;
  useEffect(() => {
    if (!needsDirectory) return;
    const controller = new AbortController();
    setBusy(true); setError(''); setItems([]);
    void client.plugins(controller.signal).then(value => {
      if (!controller.signal.aborted) setItems(value.items.filter(item => item.integration_kind === 'mcp'));
    }).catch(reason => {
      if (!controller.signal.aborted) setError(reason instanceof Error ? reason.message : '服务目录读取失败');
    }).finally(() => { if (!controller.signal.aborted) setBusy(false); });
    return () => controller.abort();
  }, [client, client.sessionGeneration, needsDirectory, revision]);
  const available = (id: string) => items.some(item => item.plugin_id === id && item.enabled
    && item.configured && item.state === 'ready' && item.configuration_applied && (item.published_tool_count ?? 0) > 0);
  const defaultsReady = !usesDefaults || (preferences.loaded && !preferences.loading && !preferences.error
    && !Object.values(preferences.edits).some(edit => edit.saving));
  const ready = Boolean(defaultsReady) && (ids.length === 0 || (!busy && !error && ids.every(available)));
  const rows = new Map(items.filter(item => item.plugin_id).map(item => [item.plugin_id!, item]));
  const names = ids.map(id => rows.get(id)?.title ?? id).join('、');
  const pending = Boolean((usesDefaults && (preferences.loading || Object.values(preferences.edits).some(edit => edit.saving)))
    || (ids.length && busy));
  useLayoutEffect(() => { onReady(ready, names, pending); }, [ready, names, pending, onReady]);
  const allIds = [...new Set([...rows.keys(), ...preferences.ids, ...Object.keys(preferences.edits), ...ids])];
  return <fieldset className="mcp-message-selection" aria-label="外部数据服务" disabled={disabled}>
    <div className="mcp-service-heading">
      {!busy && !error && !allIds.length ? <span>暂无已批准的服务</span> : <strong>外部数据服务</strong>}
      {allIds.length > 0 && <HelpPopover label="外部服务选用说明">
        <p>「本条使用」只影响这条消息。</p><p>「以后默认选用」会保存到当前账号和组织，新消息会自动选用。</p>
      </HelpPopover>}
      <button type="button" className="control control--quiet" disabled={busy || preferences.loading}
        onClick={() => { setRevision(value => value + 1); void preferences.refresh(); }}>
        {busy ? '读取服务目录…' : '刷新服务状态'}</button>
    </div>
    {!busy && !error && !allIds.length && <p>普通提问无需选择外部服务。{onConfigure
      ? <button type="button" className="control control--quiet" onClick={onConfigure}>管理 MCP 外部工具</button>
      : '需要外部数据时，请联系平台管理员。'}</p>}
    {allIds.map(id => {
      const restricted = allowedIds != null && !allowedIds.includes(id);
      const item = rows.get(id), title = item?.title ?? id, edit = preferences.edits[id];
      const checked = ids.includes(id), defaultChecked = preferences.ids.includes(id);
      return <div key={id} className="mcp-service-selection"><strong>{title}</strong>
        <small>{item ? `${item.published_tool_count} 个工具` : '当前目录无法确认'}{restricted ? ' · 当前智能体未开放' : !available(id) && ' · 当前不可用'}</small>
        <label><input type="checkbox" aria-label={`${title}：本条使用`} checked={checked} disabled={restricted || (!checked && !available(id))}
          onChange={event => onChange(id, event.target.checked)} />本条使用</label>
        <label><input type="checkbox" aria-label={`${title}：以后默认选用`} checked={edit?.saving ? edit.selected : defaultChecked}
          disabled={edit?.saving || preferences.loading || !preferences.loaded || (!defaultChecked && !available(id))}
          onChange={event => void preferences.save(id, event.target.checked)} />以后默认选用</label>
        {edit?.saving && <small role="status">正在保存…</small>}
        {edit?.error && <span role="alert">保存失败：{edit.error}
          <button type="button" className="control control--quiet" onClick={() => void preferences.save(id, edit.selected)}>
            重试保存 {title}</button></span>}
      </div>;
    })}
    {preferences.error && <span role="alert">默认选择读取失败：{preferences.error}</span>}
    {error && <span role="alert">{error}</span>}
    {(ids.length > 0 || !preferences.loaded || preferences.error) && <button type="button" className="control control--quiet"
      onClick={onUseNone}>{ids.length > 0 ? '清空本条选择' : '本条不使用外部服务'}</button>}
  </fieldset>;
}
