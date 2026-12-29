/** MCP 实例从部署准入中选择目标、认证和工具；表单只处理非秘密策略。 */
import { useState, type ReactNode } from 'react';
import { HelpPopover } from '../shared/HelpPopover';
import type { McpAdmission, McpPluginConfiguration, PluginProbeReceipt } from '../api/client';
import { McpParameterConstraints } from './McpParameterConstraints';
import { targetEndpoint } from './mcpDraft';

type Connection = NonNullable<McpPluginConfiguration['connection']>;
type Tool = McpPluginConfiguration['tools'][number];
type Limits = McpPluginConfiguration['limits'];
const limitLabels: Record<keyof Limits, string> = {
  startup_timeout_seconds: '启动截止（秒）', call_timeout_seconds: '调用截止（秒）',
  max_discovered_tools: '发现工具数', max_pages: '发现页数', max_discovery_bytes: '发现内容（字节）',
  max_published_tools: '发布工具数', max_concurrent_calls: '并发调用数', max_queued_calls: '排队调用数',
  max_schema_bytes: 'Schema 大小（字节）', max_schema_nodes: 'Schema 节点数', max_schema_depth: 'Schema 深度',
  schema_timeout_seconds: 'Schema 校验截止（秒）', max_sse_event_bytes: '单个流事件（字节）',
  subscription_window_bytes: '订阅窗口流量（字节）', subscription_idle_seconds: '订阅空闲截止（秒）'
};
const limitGroups = [
  ['启动与调用', ['startup_timeout_seconds', 'call_timeout_seconds', 'max_concurrent_calls', 'max_queued_calls']],
  ['发现与发布', ['max_discovered_tools', 'max_published_tools', 'max_pages', 'max_discovery_bytes']],
  ['参数校验', ['max_schema_bytes', 'max_schema_nodes', 'max_schema_depth', 'schema_timeout_seconds']],
  ['流式订阅', ['max_sse_event_bytes', 'subscription_window_bytes', 'subscription_idle_seconds']],
] as const;
const contentLabels = { text: '文本', resource_link: '资源链接', resource_text: '内嵌资源文本' };

export function McpConfigurationFields({ value, admission, onChange, busy, discovered, issues, connectionActions }: {
  value: McpPluginConfiguration; admission: McpAdmission; onChange: (value: McpPluginConfiguration) => void; busy: boolean;
  connectionActions: ReactNode; discovered: PluginProbeReceipt['summary']; issues: Record<string, string>;
}) {
  const connection = value.connection;
  let endpoint = '';
  try { endpoint = connection ? new URL(connection.endpoint).href : ''; } catch { /* 失效目标保留原值供修正。 */ }
  const target = admission.targets.find(item => targetEndpoint(item) === endpoint);
  const versions = value.protocol.preferred_versions;
  const rules = value.protocol.compatibility_rules;
  const contentTypes = value.result.allowed_content_types;
  const changeConnection = (connection: Connection | null) => onChange({ ...value, connection });
  return <fieldset disabled={busy} className="configuration-fields">
    <legend className="help-label">MCP 实例策略
      <HelpPopover label="MCP 实例策略说明">
        <p>认证头只保存凭据槽的占位符，真实凭据由部署管理。</p>
        <p>只能选择部署批准的工具。管理权限不会授予调用权限。</p>
      </HelpPopover>
    </legend>
    <label className="field" data-configuration-field="display_name">显示名称<input className="field-control" required maxLength={128}
      value={value.display_name} onChange={event => onChange({ ...value, display_name: event.target.value })} /></label>
    <section className="page-section" data-configuration-field="connection"><h3>1. 连接目标</h3>
      <label className="field">已批准的目标<select className="field-control" value={target ? targetEndpoint(target) : connection?.endpoint ?? ''}
        required={value.enabled} onChange={event => {
          const selectedTarget = admission.targets.find(item => targetEndpoint(item) === event.target.value);
          const profiles = Object.entries(admission.auth_profiles).filter(([, profile]) => selectedTarget
            && profile.allowed_target_ids.includes(selectedTarget.target_id));
          const profile = profiles.length === 1 ? profiles[0] : null;
          changeConnection(event.target.value ? { endpoint: event.target.value, query_parameters: {},
            auth_profile: profile?.[0] ?? '', headers: profile?.[1].default_headers.map(header => ({ ...header })) ?? [] } : null);
        }}>
        <option value="">未配置连接</option>
        {connection && !target && <option value={connection.endpoint}>{connection.endpoint}（不在当前准入范围）</option>}
        {admission.targets.map(item => <option key={item.target_id} value={targetEndpoint(item)}>
          {item.target_id} · {targetEndpoint(item)}</option>)}
      </select></label>
      {connection && target && targetEndpoint(target) !== connection.endpoint && <details>
        <summary className="disclosure-trigger">查看原始连接地址</summary>
        <p className="configuration-value">{connection.endpoint}</p>
      </details>}
      {target && connection && Array.from(new Set([
        ...Object.keys(target.query_parameters ?? {}), ...Object.keys(connection.query_parameters ?? {})
      ])).map(name => {
        const current = connection.query_parameters?.[name], options = target.query_parameters?.[name]?.enum ?? [];
        return <label className="field" key={name}>查询参数 {name}<select className="field-control"
          value={current === undefined ? '' : JSON.stringify(current)} onChange={event => changeConnection({ ...connection,
            query_parameters: Object.fromEntries([...Object.entries(connection.query_parameters ?? {}).filter(([key]) => key !== name),
              ...(event.target.value ? [[name, JSON.parse(event.target.value) as string]] : [])])
          })}><option value="">不发送</option>
          {current !== undefined && !options.includes(current) && <option value={JSON.stringify(current)}>{current}（未获准）</option>}
          {options.map(option => <option key={option} value={JSON.stringify(option)}>{option || '空字符串'}</option>)}
        </select></label>;
      })}
      <details data-configuration-field="protocol"><summary className="disclosure-trigger">协议偏好与兼容规则</summary>
        <label className="field">协议模式<select className="field-control" value={value.protocol.mode}
          onChange={event => onChange({ ...value, protocol: { ...value.protocol,
            mode: event.target.value as McpPluginConfiguration['protocol']['mode'] } })}>
          <option value="negotiate">协商</option><option value="pinned">固定版本</option>
        </select></label>
        <p className="muted">按顺序协商，固定模式只保留一个版本。</p>
        <ol className="protocol-versions">{versions.map((version, index) => <li key={version}><span>{version}</span>
          <div className="toolbar"><button className="control" type="button" disabled={index === 0}
            aria-label={`提高 ${version} 优先级`} onClick={() => {
              const next = [...versions]; [next[index - 1], next[index]] = [next[index], next[index - 1]];
              onChange({ ...value, protocol: { ...value.protocol, preferred_versions: next } });
            }}>上移</button><button className="control" type="button" aria-label={`移除 ${version}`} onClick={() => onChange({ ...value,
              protocol: { ...value.protocol, preferred_versions: versions.filter(item => item !== version) } })}>
              移除</button></div></li>)}</ol>
        <div className="toolbar">{admission.protocol_versions.filter(version => !versions.includes(version)).map(version =>
          <button className="control" type="button" key={version} onClick={() => onChange({ ...value,
            protocol: { ...value.protocol, preferred_versions: [...versions, version] } })}>添加 {version}</button>)}</div>
        {versions.length === 0 && <p className="error-banner" role="status">至少选择一个协议版本。</p>}
        {Array.from(new Set([...admission.compatibility_rules, ...rules])).map(rule =>
          <label className="checkbox-field" key={rule}><input type="checkbox" checked={rules.includes(rule)}
            onChange={event => onChange({ ...value, protocol: { ...value.protocol, compatibility_rules: event.target.checked
              ? [...rules, rule] : rules.filter(item => item !== rule) } })} />{rule}</label>)}
        <p className="muted">参数 Schema 方言：{admission.schema_dialects.join('、')}。</p>
      </details>
    </section>
    {connection && <AuthenticationFields connection={connection} admission={admission} targetId={target?.target_id}
      onChange={changeConnection} issues={issues} />}
    {connectionActions}
    <ToolFields discovered={discovered} tools={value.tools} limits={value.limits} admission={admission} onChange={tools => onChange({ ...value, tools })} />
    <details className="page-section" data-configuration-field="result"><summary className="disclosure-trigger">预算与结果</summary>
      <p className="muted">预算只影响此实例，不能超过部署上限。收紧预算不会重新派发已有调用。</p>
      <label className="checkbox-field mcp-show-limits"><input type="checkbox" />显示各项部署上限</label>
      <div data-configuration-field="limits">{limitGroups.map(([title, keys]) => <section key={title} className="mcp-limits">
        <h4>{title}</h4>
        <div className="form-grid">{keys.map(key => {
          const maximum = admission.limits[key], seconds = key.endsWith('_seconds'), milliseconds = key === 'schema_timeout_seconds';
          return <label className="field" key={key} data-configuration-field={`limits.${key}`}>
            <span>{limitLabels[key]}</span>
            <input className="field-control" type="number" required min={milliseconds ? 0.001 : seconds ? Number.MIN_VALUE : 1}
              max={maximum} title={`上限 ${maximum}`} step={milliseconds ? 0.001 : seconds ? 'any' : 1}
              value={value.limits[key]} onChange={event => onChange({ ...value,
                limits: { ...value.limits, [key]: event.target.valueAsNumber } })} />
            <small>上限 {maximum}{milliseconds && ' · 精确到毫秒'}</small>
          </label>;
        })}</div>
      </section>)}</div>
      <h4>允许的结果与名称</h4>
      {Array.from(new Set([...admission.result.allowed_content_types, ...contentTypes])).map(type =>
        <label className="checkbox-field" key={type}><input type="checkbox" checked={contentTypes.includes(type)}
          onChange={event => onChange({ ...value, result: { ...value.result, allowed_content_types: event.target.checked
            ? [...contentTypes, type] : contentTypes.filter(item => item !== type) } })} />{contentLabels[type]}</label>)}
      <label className="checkbox-field"><input type="checkbox" checked={value.result.allow_structured_content}
        disabled={!admission.result.allow_structured_content && !value.result.allow_structured_content}
        onChange={event => onChange({ ...value, result: { ...value.result, allow_structured_content: event.target.checked } })} />允许 JSON 结构化结果</label>
      <label className="checkbox-field"><input type="checkbox" checked={value.allow_unicode_names}
        disabled={!admission.allow_unicode_names && !value.allow_unicode_names}
        onChange={event => onChange({ ...value, allow_unicode_names: event.target.checked })} />允许 Unicode 远端工具名</label>
      <p className="muted">资源链接仅作为结果展示，不会自动下载。</p>
    </details>
  </fieldset>;
}

function AuthenticationFields({ connection, admission, targetId, onChange, issues }: {
  connection: Connection; admission: McpAdmission; targetId?: string; onChange: (connection: Connection) => void; issues: Record<string, string>;
}) {
  const profiles = Object.entries(admission.auth_profiles).filter(([, profile]) =>
    targetId && profile.allowed_target_ids.includes(targetId));
  const profile = profiles.find(([name]) => name === connection.auth_profile)?.[1];
  const headers = connection.headers, slots = Object.keys(profile?.credential_slots ?? {});
  const availableHeaders = profile?.allowed_headers?.filter(name => !headers.some(header =>
    name.toLowerCase() === header.name.toLowerCase())) ?? [];
  const update = (index: number, header: Connection['headers'][number]) =>
    onChange({ ...connection, headers: headers.map((item, position) => position === index ? header : item) });
  return <section className="page-section" data-configuration-field="connection.headers" aria-invalid={Boolean(issues['connection.headers'])}
    aria-describedby={issues['connection.headers'] ? 'mcp-auth-error' : undefined}><h3>2. 认证</h3>
    <label className="field" data-configuration-field="connection.auth_profile">认证档案<select className="field-control" value={connection.auth_profile} required
      onChange={event => onChange({ ...connection, auth_profile: event.target.value,
        headers: admission.auth_profiles[event.target.value]?.default_headers.map(header => ({ ...header })) ?? [] })}>
      <option value="" disabled>请选择认证档案</option>
      {connection.auth_profile && !profile && <option value={connection.auth_profile}>
        {connection.auth_profile}（不适用于当前目标）</option>}
      {profiles.map(([name, item]) => <option value={name} key={name}>{name} · {item.authentication_subject}</option>)}
    </select></label>
    <p className="muted">切换目标或档案会应用对应的认证预设。</p>
    {issues['connection.headers'] && <p id="mcp-auth-error" className="field-error">{issues['connection.headers']}</p>}
    {Boolean(profile?.default_headers.length) && <button type="button" className="control" onClick={() => onChange({ ...connection,
      headers: profile!.default_headers.map(header => ({ ...header })) })}>应用认证预设</button>}
    {profile && headers.length === 0 && <p role="status">{profile.allow_anonymous
      ? '此档案允许匿名连接，当前不发送认证头。' : '此档案要求认证，请添加凭据占位符。'}</p>}
    {headers.map((header, index) => {
      const approvedName = profile?.allowed_headers?.find(name => name.toLowerCase() === header.name.toLowerCase());
      const marker = header.value_template.lastIndexOf('${credential:');
      const prefix = marker < 0 ? '' : header.value_template.slice(0, marker);
      const slot = marker < 0 ? '' : header.value_template.slice(marker + '${credential:'.length, -1);
      return <fieldset className="page-section" key={index}><legend>认证头 {index + 1}</legend>
        <div className="form-grid"><label className="field">请求头<select className="field-control" value={approvedName ?? header.name}
          required onChange={event => update(index, { ...header, name: event.target.value })}>
          {!approvedName && <option value={header.name}>{header.name}（未获准）</option>}
          {profile?.allowed_headers?.map(name => <option key={name} value={name}
            disabled={headers.some((other, position) => position !== index && other.name.toLowerCase() === name.toLowerCase())}>{name}</option>)}
        </select></label>
          <label className="field">固定前缀<input className="field-control" value={prefix} maxLength={64}
            disabled={!slot} onChange={event => update(index, { ...header,
              value_template: `${event.target.value}\${credential:${slot}}` })} /></label>
          <label className="field">逻辑凭据槽<select className="field-control" value={slot} required
            onChange={event => update(index, { ...header, value_template: `${prefix}\${credential:${event.target.value}}` })}>
            {!slot && <option value="" disabled>请选择当前档案的凭据槽</option>}
            {slot && !slots.includes(slot) && <option value={slot}>{slot}（未获准）</option>}
            {slots.map(name => <option key={name} value={name}>{name}</option>)}
          </select></label></div>
        <div className="mcp-auth-actions">
        <p className="configuration-value">模板预览　<code>{header.value_template}</code></p>
        <button className="control control--danger" type="button" onClick={() => onChange({ ...connection,
          headers: headers.filter((_, position) => position !== index) })}>移除认证头 {index + 1}</button></div>
      </fieldset>;
    })}
    {(availableHeaders.length > 0 && slots.length > 0) && <button className="control" type="button"
      onClick={() => {
        const name = availableHeaders[0];
        const template = profile?.default_headers.find(header => header.name.toLowerCase() === name.toLowerCase());
        onChange({ ...connection, headers: [...headers, template ? { ...template } : { name, value_template: `\${credential:${slots[0]}}` }] });
      }}>添加认证头</button>}
  </section>;
}

function ToolFields({ tools, limits, admission, onChange, discovered }: {
  tools: Tool[]; limits: Limits; admission: McpAdmission; onChange: (tools: Tool[]) => void;
  discovered: PluginProbeReceipt['summary'];
}) {
  const maximum = Math.min(limits.max_published_tools, limits.max_discovered_tools,
    admission.limits.max_published_tools, admission.limits.max_discovered_tools);
  const [search, setSearch] = useState('');
  const all = Object.entries(admission.permissions).flatMap(([authorization_ref, permission]) =>
    permission.remote_tools.map(remote_name => ({ authorization_ref, remote_name })));
  const mappings = new Map<string, number>();
  for (const item of all) mappings.set(item.remote_name, (mappings.get(item.remote_name) ?? 0) + 1);
  const candidates = all.filter(item => `${item.remote_name} ${item.authorization_ref}`.toLowerCase().includes(search.toLowerCase()));
  const selected = (item: typeof all[number]) => tools.some(tool => tool.remote_name === item.remote_name && tool.authorization_ref === item.authorization_ref);
  const absent = (name: string) => Boolean(discovered && !discovered.truncated && !discovered.tool_names.includes(name));
  const additions = candidates.filter(item => !tools.some(tool => tool.remote_name === item.remote_name) && !absent(item.remote_name)
    && mappings.get(item.remote_name) === 1);
  const references = new Set(tools.map(tool => tool.authorization_ref));
  const missing = [...new Set(tools.flatMap(tool => admission.permissions[tool.authorization_ref]?.required_authorization_refs ?? []))]
    .filter(reference => !references.has(reference));
  const makeTool = (item: typeof all[number]): Tool => ({ ...item, constraints: [], description: null, local_ref: null });
  const update = (index: number, tool: Tool) => onChange(tools.map((item, position) => position === index ? tool : item));
  return <section className="page-section" data-configuration-field="tools"><h3>3. 选择工具</h3>
    <p className="muted">已选 {tools.length} 项 / 上限 {maximum}</p>
    <label className="field">查找已批准的工具<input className="field-control" type="search"
      value={search} onChange={event => setSearch(event.target.value)} placeholder="工具名称或权限" /></label>
    <div className="toolbar"><button className="control" type="button" disabled={!additions.length || tools.length + additions.length > maximum}
      onClick={() => onChange([...tools, ...additions.map(makeTool)])}>选中当前筛选（{additions.length}）</button>
      <button className="control" type="button" disabled={!candidates.some(selected)} onClick={() => onChange(tools.filter(tool =>
        !candidates.some(item => item.remote_name === tool.remote_name && item.authorization_ref === tool.authorization_ref)))}>取消当前筛选</button></div>
    {tools.length + additions.length > maximum && <p className="muted">当前筛选超过剩余名额，请缩小筛选范围或调整预算。</p>}
    {candidates.some(item => mappings.get(item.remote_name)! > 1) && <p className="muted">同名工具有多个授权映射时，请逐项选择所需映射；批量选择不代替此项决定。</p>}
    {missing.length > 0 && <p className="field-error" role="status">缺少依赖权限：{missing.join('、')}。请在列表中选择对应工具。</p>}
    <div className="mcp-tool-options">{candidates.map(item => {
      const checked = selected(item);
      const otherMapping = tools.some(tool => tool.remote_name === item.remote_name && tool.authorization_ref !== item.authorization_ref);
      return <label className={`mcp-tool-option${checked ? ' is-selected' : ''}`} key={JSON.stringify([item.authorization_ref, item.remote_name])}>
        <input type="checkbox" checked={checked} disabled={!checked && (tools.length >= maximum || otherMapping || absent(item.remote_name))}
          onChange={event => onChange(event.target.checked ? [...tools, makeTool(item)] : tools.filter(tool => tool.remote_name !== item.remote_name))} />
        <span><strong>{item.remote_name}</strong><small>{item.authorization_ref}
          {missing.includes(item.authorization_ref) && ' · 需要补齐的依赖'}
          {discovered && (discovered.tool_names.includes(item.remote_name) ? ' · 已发现' : discovered.truncated ? ' · 目录未完整返回' : ' · 连接目录中不存在')}
          {otherMapping && ' · 已选择其他授权映射'}</small></span>
      </label>;
    })}</div>
    {!candidates.length && <p className="muted">没有匹配的已批准工具。</p>}
    {!tools.length && <p className="empty-state">尚未选择工具。可先探测目录，再批量选择。</p>}
    {tools.map((tool, index) => {
      const permission = admission.permissions[tool.authorization_ref];
      return <details className="mcp-tool-settings" key={tool.remote_name} data-configuration-field={`tools[${index}]`}>
        <summary className="disclosure-trigger configuration-value">{tool.remote_name} · 高级设置</summary>
        <dl className="plugin-facts">
          <div><dt>授权项</dt><dd>{tool.authorization_ref}</dd></div>
          <div><dt>必要范围</dt><dd>{permission?.required_scopes.join('、') || '当前部署未提供此映射'}</dd></div>
        </dl>
        {Boolean(permission?.required_authorization_refs?.length) && <p className="muted">
          依赖工具权限：{permission.required_authorization_refs?.join('、')}。仅当全部依赖工具已启用且调用成员拥有相应权限时开放。
          {permission.required_authorization_refs?.some(ref => !tools.some(item => item.authorization_ref === ref))
            && ' 当前缺少依赖工具，此工具不会发布。'}</p>}
        <details><summary className="disclosure-trigger">工具引用与说明</summary>
          <label className="field">本地稳定引用<input className="field-control" value={tool.local_ref ?? ''}
            maxLength={64} pattern="[A-Za-z_][A-Za-z0-9_.\-]{0,63}" placeholder="留空时由后端生成"
            onChange={event => update(index, { ...tool, local_ref: event.target.value || null })} /></label>
          <label className="field">工具说明<textarea className="field-control" rows={3} maxLength={2048} value={tool.description ?? ''}
            onChange={event => update(index, { ...tool, description: event.target.value || null })} /></label>
        </details>
        <McpParameterConstraints value={tool.constraints} deployed={permission?.constraints ?? []}
          onChange={constraints => update(index, { ...tool, constraints })} />
        <button className="control control--danger control--quiet" type="button"
          onClick={() => onChange(tools.filter((_, position) => position !== index))}>
          移除工具 {tool.remote_name}</button>
      </details>;
    })}
  </section>;
}
