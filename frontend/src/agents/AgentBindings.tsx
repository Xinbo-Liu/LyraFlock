/** 绑定范围只收窄实际使用者的权限。保留目录内已失效的引用，避免编辑时静默扩大范围。 */
import { useEffect, useState } from 'react';
import type { AgentConfiguration, BusinessWorkbenchApiClient, MessageKnowledge, PluginDirectory } from '../api/client';
import { MessageFiles } from '../chat/MessageFiles';

type Patch = (patch: Partial<AgentConfiguration>) => void;

export function AgentBindings({ client, config, patch, toolRefs, openLibrary }: {
  client: BusinessWorkbenchApiClient; config: AgentConfiguration; patch: Patch;
  toolRefs: string[]; openLibrary: () => void;
}) {
  const [catalog, setCatalog] = useState<PluginDirectory>();
  const [failed, setFailed] = useState(false);
  const [retry, setRetry] = useState(0);
  const [spaceLabels, setSpaceLabels] = useState<Record<string, string>>({});
  const [selected, setSelected] = useState<MessageKnowledge>({ mode: 'auto' });
  useEffect(() => {
    const request = new AbortController();
    setFailed(false);
    void client.plugins(request.signal).then(value => { if (!request.signal.aborted) setCatalog(value); })
      .catch(() => { if (!request.signal.aborted) setFailed(true); });
    return () => request.abort();
  }, [client, retry]);
  const bindings = config.knowledge ?? [];
  function choose(value: MessageKnowledge, label?: string) {
    setSelected(value);
    const space = value.space_ref;
    if (!space || value.mode === 'disabled') return;
    if (label) setSpaceLabels(previous => ({ ...previous, [space]: label }));
    patch({ knowledge: [...bindings.filter(item => item.space_ref !== space),
      { space_ref: space, source_refs: value.source_refs ?? [] }] });
  }
  const tools = new Map(toolRefs.filter(ref => ref !== 'web.search').map(ref => [ref, ref]));
  const services = new Map<string, string>();
  for (const item of catalog?.items ?? []) {
    if (item.integration_kind === 'mcp' && item.plugin_id) services.set(item.plugin_id, item.title);
    else if (item.tool_ref && tools.has(item.tool_ref)) tools.set(item.tool_ref, item.title);
  }
  return <>
    <div className="agent-binding">
      <label className="agent-field">
        <span className="agent-binding-title">知识空间
          {config.knowledge != null && !bindings.length && <span className="agent-off">未绑定，检索已关闭</span>}
        </span>
        <select className="field-control" value={config.knowledge == null ? 'inherit' : 'limit'}
          onChange={event => {
            setSelected({ mode: 'auto' });
            patch({ knowledge: event.target.value === 'inherit' ? null : [] });
          }}>
          <option value="inherit">沿用使用者的选择</option>
          <option value="limit">仅允许已绑定空间和文档</option>
        </select>
      </label>
      {config.knowledge != null && <>
        <MessageFiles client={client} conversationId="agent-editor" settingsOpen value={selected}
          onChange={choose} disabled={false} queryAvailable openLibrary={openLibrary} binding />
        {bindings.map(item => <div className="agent-bound" key={item.space_ref}>
          <details className="usage-note">
            <summary>{spaceLabels[item.space_ref] ?? '已绑定空间'} · {item.space_ref.slice(-8)}
              {item.source_refs?.length ? ` · ${item.source_refs.length} 份文档` : ' · 全部可见文档'}</summary>
            <p>空间引用 {item.space_ref}</p>
          </details>
          <div className="action-row">
            <button className="control control--quiet" aria-pressed={selected.space_ref === item.space_ref}
              onClick={() => setSelected({ mode: 'auto', ...item })}>选定范围</button>
            <button className="control" onClick={() => {
              if (selected.space_ref === item.space_ref) setSelected({ mode: 'auto' });
              patch({ knowledge: bindings.filter(other => other !== item) });
            }}>移除</button>
          </div>
        </div>)}
      </>}
    </div>
    {failed && <p className="agent-alert" role="alert">插件目录暂不可用，已保存的范围仍然有效。
      <button className="control" onClick={() => setRetry(count => count + 1)}>重新读取</button></p>}
    <ToolBindings title="内部与业务工具" value={config.tool_refs} items={tools}
      onChange={tool_refs => patch({ tool_refs })} />
    <label className="agent-field">网页检索上限
      <select className="field-control" value={config.web_access ?? 'off'} onChange={event =>
        patch({ web_access: event.target.value as AgentConfiguration['web_access'] })}>
        <option value="off">关闭</option>
        <option value="review">仅允许确认检索词后发送</option>
        <option value="auto">允许确认检索词或本任务自主检索</option>
      </select>
      <small>还需部署启用、使用者具备权限并在新任务中主动选择。预览不联网。</small>
    </label>
    <ToolBindings title="外部服务（MCP）" value={config.mcp_ids} items={services}
      onChange={mcp_ids => patch({ mcp_ids })} />
  </>;
}

function ToolBindings({ title, items, value, onChange }: {
  title: string; items: Map<string, string>; value?: string[] | null; onChange: (refs: string[] | null) => void;
}) {
  const refs = Array.from(new Set([...items.keys(), ...(value ?? [])]));
  return <div className="agent-binding">
    <label className="agent-field">
      <span className="agent-binding-title">{title}
        {value != null && !value.length && <span className="agent-off">{refs.length ? '未勾选' : '无可选项'}，已关闭</span>}
      </span>
      <select className="field-control" value={value == null ? 'inherit' : 'limit'}
        onChange={event => onChange(event.target.value === 'inherit' ? null : [])}>
        <option value="inherit">沿用使用者的权限和选择</option><option value="limit">仅允许勾选项</option>
      </select>
    </label>
    {!!value?.length && <p>允许 {value.length} 项，实际可用范围以使用者权限为准。</p>}
    {value != null && refs.length > 0 && <div className="agent-checks" role="group" aria-label={`${title}允许范围`}>
      {refs.map(ref => <label key={ref} title={ref}><input type="checkbox" checked={value.includes(ref)}
        onChange={event => onChange(event.target.checked ? [...value, ref] : value.filter(item => item !== ref))}/>
        {items.get(ref) ?? (ref + '（目录不可见）')}</label>)}
    </div>}
  </div>;
}
