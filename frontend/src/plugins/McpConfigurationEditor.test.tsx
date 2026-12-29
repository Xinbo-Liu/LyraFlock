/** MCP 表单按部署允许项保存实例策略，认证占位符与冲突后的草稿保持原身份。 */
// @vitest-environment jsdom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { BusinessWorkbenchApiClient, BusinessWorkbenchApiError, type McpAdmission,
  type McpPluginConfiguration, type PluginConfigurationRevision, type PluginProbeReceipt } from '../api/client';
import { PluginConfigurationEditor } from './PluginConfigurationEditor';

const limits: McpAdmission['limits'] = {
  startup_timeout_seconds: 30, call_timeout_seconds: 30, max_discovered_tools: 1024, max_pages: 64,
  max_discovery_bytes: 16777216, max_published_tools: 128, max_concurrent_calls: 4, max_queued_calls: 16,
  max_schema_bytes: 131072, max_schema_nodes: 4096, max_schema_depth: 32, schema_timeout_seconds: 0.5,
  max_sse_event_bytes: 1048576, subscription_window_bytes: 16777216, subscription_idle_seconds: 60
};
const admission: McpAdmission = {
  targets: [
    { target_id: 'primary', scheme: 'https', host: 'mcp.example.com', port: 443, path: '/mcp', query_parameters: {} },
    { target_id: 'archive', scheme: 'https', host: 'mcp.example.com', port: 443, path: '/archive',
      query_parameters: { edition: { enum: ['', 'v1'] } } }
  ],
  network: { mode: 'public_dns', allowed_ip_cidrs: [], allow_private_http: false },
  auth_profiles: {
    primary: { authentication_subject: 'primary-reader', allowed_target_ids: ['primary'],
      default_headers: [{ name: 'Authorization', value_template: 'Bearer ${credential:primary}' }],
      credential_slots: { primary: 'primary-access' }, allowed_headers: ['Authorization'], allow_anonymous: false },
    archive: { authentication_subject: 'archive-reader', allowed_target_ids: ['archive'],
      default_headers: [{ name: 'Authorization', value_template: 'Bearer ${credential:archive}' }],
      credential_slots: { archive: 'archive-access' }, allowed_headers: ['Authorization', 'X-API-Key'], allow_anonymous: false }
  },
  permissions: { 'records.read': { remote_tools: ['read_records', 'list_records'], testable_tools: ['read_records'], required_scopes: ['records.read'], required_authorization_refs: [], effect: 'external_read', constraints: [
    { pointer: '/format', required: true, allowed_values: ['book', 'memo'], minimum: null, maximum: null, max_length: null },
    { pointer: '/count', required: true, allowed_values: null, minimum: 1, maximum: 10, max_length: null }
  ] } },
  protocol_versions: ['2026-07-28', '2025-11-25'], compatibility_rules: [], schema_dialects: ['2020-12'],
  limits, result: { allowed_content_types: ['text'], allow_structured_content: true }, allow_unicode_names: false,
  result_adapter_ref: 'mcp.raw.v2'
};
const configuration: McpPluginConfiguration = {
  kind: 'mcp', admission_profile_ref: 'research', enabled: false, display_name: '研究资料', connection: null,
  protocol: { mode: 'negotiate', preferred_versions: ['2026-07-28', '2025-11-25'], compatibility_rules: [] },
  tools: [], limits, result: { allowed_content_types: ['text'], allow_structured_content: true }, allow_unicode_names: false
};
const revision: PluginConfigurationRevision = { plugin_id: 'research', revision: 1,
  created_at: '2026-11-12T00:00:00Z', modified_by: 'fixture', configuration };
const connected: McpPluginConfiguration = { ...configuration,
  connection: { endpoint: 'https://mcp.example.com:443/mcp', auth_profile: 'primary', query_parameters: {},
    headers: [{ name: 'authorization', value_template: 'Bearer ${credential:primary}' }] }
};
const probeReceipt: PluginProbeReceipt = { operation_id: 'probe_fixture', plugin_id: 'research', desired_revision: 'a'.repeat(64),
  policy_revision: 1, requested_by: 'administrator', created_at: revision.created_at, action: 'probe', scope: 'protocol_metadata',
  state: 'completed', phase: 'complete', error_code: null, completed_at: '2026-11-12T00:00:01Z',
  summary: { protocol_version: '2026-07-28', discovered_tool_count: 2, tool_names: ['read_records'], truncated: true }
};

afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); document.body.replaceChildren(); });

async function interactionFixture(value = connected, allowed = admission) {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const client = new BusinessWorkbenchApiClient();
  vi.spyOn(client, 'pluginConfiguration').mockResolvedValue({ ...revision, configuration: value });
  vi.spyOn(client, 'mcpAdmission').mockResolvedValue(allowed);
  const save = vi.spyOn(client, 'updatePluginConfiguration').mockResolvedValue({ ...revision, revision: 2, configuration: value });
  const probe = vi.spyOn(client, 'probePluginConfiguration').mockResolvedValue({ ...probeReceipt,
    summary: { ...probeReceipt.summary!, tool_names: ['read_records', 'list_records'], truncated: false } });
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host), denied = vi.fn();
  await act(async () => root.render(<PluginConfigurationEditor client={client} pluginId="research" title="研究资料"
    onSaved={vi.fn()} onClose={vi.fn()} onPermissionDenied={denied} registerNavigationGuard={vi.fn()} />));
  const button = (text: string) => [...host.querySelectorAll('button')].find(item => item.textContent === text)!;
  const field = (text: string) => [...host.querySelectorAll('label')].find(item => item.textContent?.startsWith(text))!;
  const rename = (value: string) => act(async () => {
    const input = field('显示名称').querySelector('input')!;
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, value);
    input.dispatchEvent(new Event('input', { bubbles: true }));
  });
  return { client, host, root, save, probe, denied, button, field, rename, close: () => act(async () => root.unmount()) };
}

it.each([
  { status: 409, changedClient: false }, { status: 403, changedClient: false }, { status: 403, changedClient: true }
])('旧探测返回 $status、客户端变化=$changedClient 时遵守当前修订和权限归属', async ({ status, changedClient }) => {
  const f = await interactionFixture();
  let rejectProbe!: (reason: unknown) => void;
  f.probe.mockImplementationOnce(() => new Promise((_resolve, reject) => { rejectProbe = reject; }));
  f.save.mockImplementation(async (_pluginId, configuration) => ({ ...revision, revision: 2, configuration }));
  try {
    await f.rename('已保存名称');
    await act(async () => f.button('探测连接与目录').click());
    const operationId = f.probe.mock.calls[0][3], signal = f.probe.mock.calls[0][4]!;
    await act(async () => f.button('保存配置').click());
    expect(f.host.textContent).toContain('修订 2');
    if (changedClient) {
      const replacement = new BusinessWorkbenchApiClient();
      vi.spyOn(replacement, 'pluginConfiguration').mockResolvedValue({ ...revision, revision: 3, configuration: connected });
      vi.spyOn(replacement, 'mcpAdmission').mockResolvedValue(admission);
      await act(async () => f.root.render(<PluginConfigurationEditor client={replacement} pluginId="research" title="研究资料"
        onSaved={vi.fn()} onClose={vi.fn()} onPermissionDenied={f.denied} registerNavigationGuard={vi.fn()} />));
      expect(signal.aborted).toBe(true);
    }
    await f.rename('下一份草稿');
    expect(f.button('保存配置').disabled).toBe(false);
    const message = status === 409 ? '原探测修订已过期' : '当前管理权限已撤销';
    await act(async () => rejectProbe(new BusinessWorkbenchApiError(message,
      status === 409 ? 'plugin_configuration_conflict' : 'FORBIDDEN', '', status)));
    if (status === 403 && !changedClient) expect(f.denied).toHaveBeenCalledExactlyOnceWith(message);
    else {
      expect(f.denied).not.toHaveBeenCalled();
      expect(f.host.textContent).not.toContain(message);
      expect(f.button('保存配置').disabled).toBe(false);
      expect(f.field('显示名称').querySelector('input')!.value).toBe('下一份草稿');
    }
    if (status === 409) {
      const read = vi.spyOn(f.client, 'pluginProbeOperation').mockRejectedValue(new Error('原探测没有已受理回执'));
      await act(async () => f.button('读取原探测状态').click());
      expect(read).toHaveBeenCalledExactlyOnceWith('research', operationId, expect.any(AbortSignal));
      expect(f.probe).toHaveBeenCalledOnce(); expect(f.save).toHaveBeenCalledOnce();
      expect(f.host.textContent).toContain('原探测没有已受理回执');
      expect(f.button('保存配置').disabled).toBe(false);
    }
  } finally { await f.close(); }
});

it.each([
  { action: '校验草稿', status: 400 }, { action: '探测连接与目录', status: 422 }, { action: '探测连接与目录', status: 409 }
])('$action 的迟到 $status 区分已修改草稿与当前修订冲突', async ({ action, status }) => {
  const f = await interactionFixture();
  let rejectRequest!: (reason: unknown) => void;
  const pending = new Promise<never>((_resolve, reject) => { rejectRequest = reject; });
  const request = action === '校验草稿'
    ? vi.spyOn(f.client, 'validatePluginConfiguration').mockReturnValueOnce(pending) : f.probe.mockReturnValueOnce(pending);
  try {
    await act(async () => f.button(action).click());
    expect(request).toHaveBeenCalledOnce();
    const budget = f.field('发现页数').querySelector('input')!;
    budget.closest('details')!.open = true; budget.focus();
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(budget, '8');
      budget.dispatchEvent(new Event('input', { bubbles: true }));
    });
    const message = status === 409 ? '当前配置修订已更新' : '发现页数超出当前部署上界，请降低预算。';
    await act(async () => rejectRequest(new BusinessWorkbenchApiError(message,
      status === 409 ? 'plugin_configuration_conflict' : 'REQUEST_FIELD_INVALID', '', status,
      status === 409 ? {} : { 'limits.max_pages': message })));
    expect(budget.value).toBe('8');
    expect(f.save).not.toHaveBeenCalled();
    if (status === 409) {
      expect(f.host.textContent).toContain(message);
      expect(f.button('保存配置').disabled).toBe(true);
      expect(f.button('读取最新配置并保留草稿').disabled).toBe(false);
    } else {
      expect(f.host.textContent).not.toContain(message);
      expect(document.activeElement).toBe(budget);
      expect(f.button('保存配置').disabled).toBe(false);
    }
  } finally { await f.close(); }
});

it('先启用但未选工具时定位缺项，连接探测独立完成并可批量选择后保存', async () => {
  const f = await interactionFixture();
  try {
    await act(async () => f.field('启用研究资料').querySelector('input')!.click());
    await act(async () => f.button('保存配置').click());
    expect(f.save).not.toHaveBeenCalled();
    expect(f.host.querySelector('[role=alert]')).toBe(document.activeElement);
    expect(f.host.textContent).toContain('启用前至少选择一个工具');
    await act(async () => f.button('探测连接与目录').click());
    expect(f.probe).toHaveBeenCalledWith('research', { connection: expect.any(Object), protocol: expect.any(Object), limits: expect.any(Object) }, 1,
      expect.any(String), expect.any(AbortSignal));
    expect(f.host.textContent).toContain('已发现');
    await act(async () => f.button('选中当前筛选（2）').click());
    expect(f.host.textContent).toContain('已选 2 项');
    expect(f.host.textContent).toContain('协议与目录探测通过');
    await act(async () => f.button('保存配置').click());
    expect(f.save.mock.calls[0][1]).toMatchObject({ enabled: true, tools: [
      { remote_name: 'read_records' }, { remote_name: 'list_records' }
    ] });
  } finally { await f.close(); }
});

it('认证缺项不能保存或探测，部署预设补齐后无需手动拼接认证头', async () => {
  const f = await interactionFixture({ ...connected, connection: { ...connected.connection!, headers: [] } });
  try {
    await f.rename('待认证');
    await act(async () => { f.button('保存配置').click(); f.button('探测连接与目录').click(); });
    expect(f.save).not.toHaveBeenCalled(); expect(f.probe).not.toHaveBeenCalled();
    expect(f.host.textContent).toContain('此档案需要认证');
    await act(async () => f.button('应用认证预设').click());
    await act(async () => f.button('保存配置').click());
    expect(f.save.mock.calls[0][1]).toMatchObject({ connection: { headers: admission.auth_profiles.primary.default_headers } });
    expect(f.host.querySelector('[role=alert]')).toBeNull();
  } finally { await f.close(); }
});

it('服务端字段错误可定位折叠区，编辑后清除过期错误', async () => {
  const f = await interactionFixture();
  f.save.mockRejectedValueOnce(new BusinessWorkbenchApiError('配置未通过校验', 'REQUEST_FIELD_INVALID', '', 400,
    { 'limits.max_pages': '发现页数超出当前部署上界，请降低预算。' }));
  try {
    await f.rename('新的名称');
    await act(async () => f.button('保存配置').click());
    expect(f.host.querySelector('[role=alert]')).toBe(document.activeElement);
    const budget = f.field('发现页数').querySelector('input')!;
    expect(budget.closest('details')!.open).toBe(false);
    await act(async () => f.button('发现页数超出当前部署上界，请降低预算。').click());
    expect(budget.closest('details')!.open).toBe(true);
    expect(document.activeElement).toBe(budget);
    await f.rename('已调整草稿');
    expect(f.host.textContent).not.toContain('发现页数超出当前部署上界');
  } finally { await f.close(); }
});

it('依赖缺失阻止发布，批量选择补齐后保留完整授权映射', async () => {
  const allowed = { ...admission, permissions: { ...admission.permissions,
    fallback: { ...admission.permissions['records.read'], remote_tools: ['fallback'], required_authorization_refs: ['records.read'] } } };
  const f = await interactionFixture({ ...connected, enabled: true,
    tools: [{ remote_name: 'fallback', authorization_ref: 'fallback', constraints: [], description: null, local_ref: null }] }, allowed);
  try {
    await f.rename('依赖校验');
    await act(async () => f.button('保存配置').click());
    expect(f.save).not.toHaveBeenCalled(); expect(f.host.textContent).toContain('缺少依赖');
    await act(async () => f.button('选中当前筛选（2）').click());
    await act(async () => f.button('保存配置').click());
    expect(f.save.mock.calls[0][1]).toMatchObject({ tools: expect.arrayContaining([
      expect.objectContaining({ authorization_ref: 'fallback' }), expect.objectContaining({ authorization_ref: 'records.read' })
    ]) });
  } finally { await f.close(); }
});

it.each([
  { label: '固定协议未指定版本', value: { ...connected, protocol: { ...connected.protocol, mode: 'pinned' as const } } },
  { label: '结果类型为空', value: { ...connected, result: { ...connected.result, allowed_content_types: [] } } }
])('$label 不符合契约时提前显示可定位错误', async ({ value }) => {
  const f = await interactionFixture(value);
  try {
    await f.rename('交叉字段');
    await act(async () => f.button('保存配置').click());
    expect(f.save).not.toHaveBeenCalled();
    expect(f.host.querySelector('[role=alert] button')).not.toBeNull();
  } finally { await f.close(); }
});

it('目标与认证档案成组选择，空查询值可保存，修订冲突后显式保留草稿并核对最新配置', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const client = new BusinessWorkbenchApiClient();
  const read = vi.spyOn(client, 'pluginConfiguration').mockResolvedValue({ ...revision, configuration: connected });
  const allowed = vi.spyOn(client, 'mcpAdmission').mockResolvedValue(admission);
  const save = vi.spyOn(client, 'updatePluginConfiguration').mockRejectedValueOnce(
    new BusinessWorkbenchApiError('插件配置已更新', 'plugin_configuration_conflict', '', 409));
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host), denied = vi.fn();
  const props = { client, pluginId: 'research', title: '研究资料', onSaved: vi.fn(), onClose: vi.fn(),
    onPermissionDenied: denied, registerNavigationGuard: vi.fn() };
  const button = (text: string, scope: Element = host) => [...scope.querySelectorAll('button')].find(item => item.textContent === text)!;
  const field = (text: string, scope: Element = host) => [...scope.querySelectorAll('label')].find(item => item.textContent?.startsWith(text))!;
  const rule = (pointer: string) => [...host.querySelectorAll('fieldset')].find(item => item.firstElementChild?.textContent === pointer)!;
  const select = async (label: string, value: string, scope: Element = host) => act(async () => {
    const input = field(label, scope).querySelector('select')!;
    input.value = value; input.dispatchEvent(new Event('change', { bubbles: true }));
  });
  const input = async (label: string, value: string, scope: Element = host) => act(async () => {
    const control = field(label, scope).querySelector('input')!;
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(control, value);
    control.dispatchEvent(new Event('input', { bubbles: true }));
  });
  try {
    await act(async () => root.render(<PluginConfigurationEditor {...props} />));
    expect(allowed).toHaveBeenCalledExactlyOnceWith('research', expect.any(AbortSignal));
    expect(field('请求头').querySelector('select')!.value).toBe('Authorization');
    expect(host.textContent).not.toContain('未获准');
    expect(button('保存配置').disabled).toBe(true);
    await select('已批准的目标', 'https://mcp.example.com/archive');
    expect(host.textContent).not.toContain('Bearer ${credential:primary}');
    const profile = field('认证档案').querySelector('select')!;
    expect([...profile.options].map(item => item.value)).toEqual(['', 'archive']);
    await select('认证档案', 'archive');
    expect(field('认证档案').querySelector('select')!.value).toBe('archive');
    expect(host.textContent).toContain('Bearer ${credential:archive}');
    expect(field('逻辑凭据槽').querySelector('select')!.value).toBe('archive');
    await select('查询参数 edition', JSON.stringify(''));
    await act(async () => field('read_records').querySelector('input')!.click());
    expect(rule('/format').textContent).not.toMatch(/最小值|最大值/);
    expect(field('文本最大长度', rule('/format'))).toBeTruthy();
    expect(rule('/count').textContent).not.toContain('文本最大长度');
    expect(field('必填参数', rule('/format')).querySelector('input')!.disabled).toBe(true);
    await act(async () => field('"memo"', rule('/format')).querySelector('input')!.click());
    await input('最大值', '12', rule('/count'));
    expect(field('最大值', rule('/count')).querySelector('input')!.checkValidity()).toBe(false);
    await input('最大值', '8', rule('/count'));
    await input('新增参数路径', '/include_archived');
    await act(async () => button('添加参数限制').click());
    expect(field('最小值', rule('/include_archived'))).toBeTruthy();
    expect(field('文本最大长度', rule('/include_archived'))).toBeTruthy();
    await select('值类型', 'boolean', rule('/include_archived'));
    await act(async () => button('添加允许值', rule('/include_archived')).click());
    await select('值类型', 'string', rule('/include_archived'));
    await input('允许值', 'false', rule('/include_archived'));
    await act(async () => button('添加允许值', rule('/include_archived')).click());
    await input('显示名称', '本次草稿');
    await input('调用截止（秒）', '12');
    const budgetFields = host.querySelectorAll('[data-configuration-field^="limits."] input');
    expect(budgetFields.length).toBe(Object.keys(limits).length);
    for (const [key, upper] of Object.entries(limits)) {
      const control = host.querySelector<HTMLInputElement>(`[data-configuration-field="limits.${key}"] input`)!;
      expect(control.max).toBe(String(upper));
      expect(control.required).toBe(true);
    }
    const schemaTimeout = field('Schema 校验截止').querySelector('input')!;
    await input('Schema 校验截止', '0.0005');
    expect(schemaTimeout.checkValidity()).toBe(false);
    await input('Schema 校验截止', '0.001');
    expect(schemaTimeout.checkValidity()).toBe(true);
    await input('发现工具数', '1');
    expect(field('list_records').querySelector('input')!.disabled).toBe(true);
    await act(async () => field('启用研究资料').querySelector('input')!.click());
    await act(async () => button('保存配置').click());
    expect(save).toHaveBeenCalledOnce();
    const submitted = save.mock.calls[0][1] as McpPluginConfiguration;
    expect(submitted.connection).toEqual({ endpoint: 'https://mcp.example.com/archive', auth_profile: 'archive',
      query_parameters: { edition: '' }, headers: [{ name: 'Authorization', value_template: 'Bearer ${credential:archive}' }] });
    expect(submitted.tools.map(item => [item.remote_name, item.authorization_ref])).toEqual([['read_records', 'records.read']]);
    expect(submitted.tools[0].constraints).toEqual(expect.arrayContaining([
      expect.objectContaining({ pointer: '/format', allowed_values: ['book'], required: true }),
      expect.objectContaining({ pointer: '/count', minimum: 1, maximum: 8 }),
      expect.objectContaining({ pointer: '/include_archived', allowed_values: [false, 'false'] })
    ]));
    expect(submitted.limits.call_timeout_seconds).toBe(12);
    expect(field('显示名称').querySelector('input')!.value).toBe('本次草稿');
    read.mockResolvedValue({ ...revision, revision: 2, configuration: { ...configuration, display_name: '另一管理员保存的配置' } });
    await act(async () => button('读取最新配置并保留草稿').click());
    expect(field('显示名称').querySelector('input')!.value).toBe('本次草稿');
    expect(host.querySelector('pre')?.textContent).toContain('另一管理员保存的配置');
    expect(save).toHaveBeenCalledOnce();
    save.mockResolvedValue({ ...revision, revision: 3, configuration: submitted });
    await act(async () => button('保存配置').click());
    expect(save).toHaveBeenLastCalledWith('research', submitted, 2);
    expect(host.textContent).toContain('请核对目录中的运行状态');
    expect(denied).not.toHaveBeenCalled();
  } finally { await act(async () => root.unmount()); }
});

it.each([0, 503, 422, 403])('保存响应 %s 区分结果未核定与明确拒绝，核对配置时保留草稿且不重发', async status => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  let saved = { ...revision, configuration: connected };
  const unknown = status === 0 || status >= 500;
  const fetcher = vi.fn<typeof fetch>().mockImplementation(async (url, init) => {
    let data: unknown = String(url).endsWith('/mcp-admission') ? admission : saved;
    if (init?.method === 'PUT') {
      expect(String(url)).toBe('/business-workbench-api/v1/plugins/research/configuration');
      const body = JSON.parse(String(init.body));
      expect(body.expected_revision).toBe(1);
      if (unknown) saved = { ...revision, revision: 2, configuration: body.configuration };
      if (!status) throw new TypeError('Failed to fetch');
      data = status === 403 ? { reason: 'account_management_forbidden' } : {
        success: false, data: null, trace_id: 'trc_' + 'a'.repeat(32), timestamp: revision.created_at,
        error: { code: unknown ? 'SERVICE_NOT_READY' : 'REQUEST_FIELD_INVALID',
          message: unknown ? '服务暂不可用，请稍后重试。' : '当前请求未完成' }
      };
      return new Response(JSON.stringify(data), { status, headers: { 'Content-Type': 'application/json' } });
    }
    return new Response(JSON.stringify({ success: true, data, trace_id: 'trc_' + 'a'.repeat(32),
      timestamp: revision.created_at, error: null }), { status: 200, headers: { 'Content-Type': 'application/json' } });
  });
  vi.stubGlobal('fetch', fetcher);
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host), denied = vi.fn();
  const button = (text: string) => [...host.querySelectorAll('button')].find(item => item.textContent === text);
  try {
    await act(async () => root.render(<PluginConfigurationEditor client={new BusinessWorkbenchApiClient()} pluginId="research" title="研究资料"
      onSaved={vi.fn()} onClose={vi.fn()} onPermissionDenied={denied} registerNavigationGuard={vi.fn()} />));
    const input = [...host.querySelectorAll('label')].find(item => item.textContent?.startsWith('显示名称'))!.querySelector('input')!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, '需要核对的草稿');
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await act(async () => button('保存配置')!.click());
    expect(input.value).toBe('需要核对的草稿');
    expect(host.textContent).not.toContain('配置已保存');
    if (unknown) {
      expect(host.textContent).toContain('配置保存结果尚未核定');
      expect(host.textContent).not.toContain('请稍后重试');
      expect(host.textContent).not.toContain('Failed to fetch');
      expect(button('保存配置')!.disabled).toBe(true);
      expect(button('校验草稿')!.disabled).toBe(true);
      expect(button('探测连接与目录')!.disabled).toBe(true);
      await act(async () => { button('校验草稿')!.click(); button('探测连接与目录')!.click(); });
      expect(fetcher.mock.calls.some(([, init]) => init?.method === 'POST')).toBe(false);
      expect(button('读取最新配置并保留草稿')!.disabled).toBe(false);
      // 另一管理员可以在原保存后继续写入；最新修订不能证明本次草稿已保存或生效。
      saved = { ...saved, revision: 3, configuration: { ...saved.configuration, display_name: '另一管理员的当前配置' } };
      await act(async () => button('读取最新配置并保留草稿')!.click());
      expect(input.value).toBe('需要核对的草稿');
      expect(host.textContent).toContain('修订 3');
      expect(host.querySelector('pre')?.textContent).toContain('另一管理员的当前配置');
      expect(host.textContent).not.toContain('配置已保存');
      expect(button('保存配置')!.disabled).toBe(false);
      expect(button('校验草稿')!.disabled).toBe(false);
      expect(button('探测连接与目录')!.disabled).toBe(false);
      expect(denied).not.toHaveBeenCalled();
    } else {
      expect(host.textContent).not.toContain('配置保存结果尚未核定');
      expect(button('读取最新配置并保留草稿')).toBeUndefined();
      expect(saved.revision).toBe(1);
      if (status === 403) expect(denied).toHaveBeenCalledOnce();
      else expect(denied).not.toHaveBeenCalled();
    }
    expect(fetcher.mock.calls.filter(([, init]) => init?.method === 'PUT')).toHaveLength(1);
    expect(fetcher.mock.calls.filter(([url, init]) => init?.method === 'GET' && String(url).endsWith('/configuration')))
      .toHaveLength(unknown ? 2 : 1);
  } finally { await act(async () => root.unmount()); }
});

it('旧实例准入读取的迟到拒绝不移除新编辑器，当前拒绝仍交给管理权限处理', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const client = new BusinessWorkbenchApiClient();
  vi.spyOn(client, 'pluginConfiguration').mockImplementation(async plugin_id => ({ ...revision, plugin_id }));
  let rejectOld!: (reason: unknown) => void;
  const allowed = vi.spyOn(client, 'mcpAdmission').mockImplementationOnce(() => new Promise((_, reject) => { rejectOld = reject; }))
    .mockResolvedValue(admission);
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host), denied = vi.fn();
  const props = { client, title: '研究资料', onSaved: vi.fn(), onClose: vi.fn(), onPermissionDenied: denied,
    registerNavigationGuard: vi.fn() };
  try {
    await act(async () => root.render(<PluginConfigurationEditor key="first" pluginId="first" {...props} />));
    const oldSignal = allowed.mock.calls[0][1];
    await act(async () => root.render(<PluginConfigurationEditor key="second" pluginId="second" {...props} />));
    expect(oldSignal?.aborted).toBe(true);
    await act(async () => rejectOld(new BusinessWorkbenchApiError('旧实例无权限', 'FORBIDDEN', '', 403)));
    expect(denied).not.toHaveBeenCalled();
    expect(host.textContent).toContain('已批准的目标');
    allowed.mockRejectedValueOnce(new BusinessWorkbenchApiError('当前管理权限已撤销', 'FORBIDDEN', '', 403));
    await act(async () => root.render(<PluginConfigurationEditor key="third" pluginId="third" {...props} />));
    expect(denied).toHaveBeenCalledExactlyOnceWith('当前管理权限已撤销');
  } finally { await act(async () => root.unmount()); }
});

it('校验与探测不保存配置，按各自输入和修订撤下过期通过状态', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const client = new BusinessWorkbenchApiClient();
  vi.spyOn(client, 'pluginConfiguration').mockResolvedValue({ ...revision, configuration: connected });
  vi.spyOn(client, 'mcpAdmission').mockResolvedValue(admission);
  const validate = vi.spyOn(client, 'validatePluginConfiguration').mockResolvedValue({ plugin_id: 'research',
    configuration_revision: 1, configuration_digest: 'a'.repeat(64), validated_at: revision.created_at, scope: 'configuration', valid: true });
  let finish!: (receipt: PluginProbeReceipt) => void;
  const probe = vi.spyOn(client, 'probePluginConfiguration')
    .mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }))
    .mockImplementation(async (_id, _configuration, _revision, operationId) => ({ ...probeReceipt, operation_id: operationId }));
  const save = vi.spyOn(client, 'updatePluginConfiguration').mockImplementation(async (_id, configuration) => ({ ...revision, revision: 2, configuration }));
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  const button = (text: string) => [...host.querySelectorAll('button')].find(item => item.textContent === text)!;
  const rename = async (value: string) => act(async () => {
    const input = [...host.querySelectorAll('label')].find(item => item.textContent?.startsWith('显示名称'))!.querySelector('input')!;
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, value);
    input.dispatchEvent(new Event('input', { bubbles: true }));
  });
  try {
    await act(async () => root.render(<PluginConfigurationEditor client={client} pluginId="research" title="研究资料"
      onSaved={vi.fn()} onClose={vi.fn()} onPermissionDenied={vi.fn()} registerNavigationGuard={vi.fn()} />));
    await act(async () => button('校验草稿').click());
    expect(validate).toHaveBeenCalledExactlyOnceWith('research', connected, 1, expect.any(AbortSignal));
    expect(host.textContent).toContain('配置校验通过');
    await act(async () => button('探测连接与目录').click());
    expect(probe).toHaveBeenCalledOnce();
    await rename('修订草稿');
    await act(async () => finish({ ...probeReceipt, operation_id: probe.mock.calls[0][3] }));
    expect(host.textContent).not.toContain('配置校验通过');
    expect(host.textContent).toContain('协议与目录探测通过');
    expect(host.textContent).toContain('先前结果不适用于当前配置：配置校验');
    await act(async () => {
      const input = host.querySelector<HTMLInputElement>('[data-configuration-field=limits] input')!;
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, '10');
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
    expect(host.textContent).not.toContain('协议与目录探测通过');
    await act(async () => button('探测连接与目录').click());
    expect(probe.mock.calls[1][3]).not.toBe(probe.mock.calls[0][3]);
    expect(host.textContent).toContain('协议与目录探测通过');
    expect(host.textContent).toContain('范围：协议与工具目录');
    expect(host.textContent).toContain('仅展示前 1 个名称');
    expect(save).not.toHaveBeenCalled();
    await act(async () => button('保存配置').click());
    expect(save).toHaveBeenCalledOnce();
    expect(host.textContent).toContain('配置已保存');
    expect(host.textContent).not.toContain('协议与目录探测通过');
    await rename('未保存草稿');
    expect(host.textContent).not.toContain('配置已保存');
  } finally { await act(async () => root.unmount()); }
});

it('断线后只查询原探测回执，冲突保留草稿，离开后的拒绝不影响新页面', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const client = new BusinessWorkbenchApiClient(), denied = vi.fn();
  vi.spyOn(client, 'pluginConfiguration').mockResolvedValue({ ...revision, configuration: connected });
  vi.spyOn(client, 'mcpAdmission').mockResolvedValue(admission);
  const probe = vi.spyOn(client, 'probePluginConfiguration').mockRejectedValue(new Error('探测请求连接已断开'));
  const read = vi.spyOn(client, 'pluginProbeOperation').mockImplementationOnce(async (_id, operationId) => ({
    ...probeReceipt, operation_id: operationId, state: 'running', phase: 'cleanup', summary: null, completed_at: null
  })).mockImplementation(async (_id, operationId) => ({ ...probeReceipt, operation_id: operationId }));
  vi.spyOn(client, 'validatePluginConfiguration').mockRejectedValue(new BusinessWorkbenchApiError('请核对新修订', 'plugin_configuration_conflict', '', 409));
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  const button = (text: string) => [...host.querySelectorAll('button')].find(item => item.textContent === text)!;
  let mounted = true;
  try {
    await act(async () => root.render(<PluginConfigurationEditor client={client} pluginId="research" title="研究资料"
      onSaved={vi.fn()} onClose={vi.fn()} onPermissionDenied={denied} registerNavigationGuard={vi.fn()} />));
    await act(async () => button('探测连接与目录').click());
    const operationId = probe.mock.calls[0][3];
    await act(async () => button('读取原探测状态').click());
    expect(read).toHaveBeenLastCalledWith('research', operationId, expect.any(AbortSignal));
    expect(host.textContent).toContain('关闭探测资源');
    expect(button('探测连接与目录').disabled).toBe(true);
    await act(async () => button('读取原探测状态').click());
    expect(probe).toHaveBeenCalledOnce();
    expect(host.textContent).toContain('协议与目录探测通过');
    await act(async () => button('校验草稿').click());
    expect(button('读取最新配置并保留草稿')).toBeDefined();
    expect(host.textContent).not.toContain('协议与目录探测通过');
    let rejectOld!: (reason: unknown) => void;
    read.mockImplementationOnce(() => new Promise((_resolve, reject) => { rejectOld = reject; }));
    await act(async () => button('读取原探测状态').click());
    const signal = read.mock.calls.at(-1)![2]!;
    await act(async () => root.unmount()); mounted = false;
    expect(signal.aborted).toBe(true);
    await act(async () => rejectOld(new BusinessWorkbenchApiError('旧请求拒绝', 'FORBIDDEN', '', 403)));
    expect(denied).not.toHaveBeenCalled();
  } finally { if (mounted) await act(async () => root.unmount()); }
});

it('实际 JSON 读取的大整数不会在修改显示名后被舍入提交，未选中工具不阻塞编辑', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const unsafeRule = { pointer: '/account_number', required: true, allowed_values: null,
    minimum: 'wire_unsafe_integer', maximum: null, max_length: null };
  const policy = { ...connected, tools: [
    { remote_name: 'read_records', authorization_ref: 'records.read', local_ref: null, description: null, constraints: [unsafeRule] },
    { remote_name: 'list_records', authorization_ref: 'archive.read', local_ref: null, description: null, constraints: [] }
  ] };
  const deployment = { ...admission, permissions: { ...admission.permissions,
    'archive.read': { ...admission.permissions['records.read'], remote_tools: ['list_records'], constraints: [unsafeRule] },
    'unused.read': { ...admission.permissions['records.read'], remote_tools: ['unused_tool'], constraints: [unsafeRule] }
  } };
  const fetcher = vi.fn<typeof fetch>().mockImplementation(async (url, init) => {
    expect(init?.method).toBe('GET');
    const data = String(url).endsWith('/mcp-admission') ? deployment : { ...revision, configuration: policy };
    // 直接提供超出 JS 精度的 JSON 数字，确保经过真实客户端 JSON.parse，而非预先舍入的 mock DTO。
    const body = JSON.stringify({ success: true, data, trace_id: 'trc_' + 'a'.repeat(32), timestamp: revision.created_at, error: null })
      .replaceAll('"wire_unsafe_integer"', '9007199254740993');
    return new Response(body, { status: 200, headers: { 'Content-Type': 'application/json' } });
  });
  vi.stubGlobal('fetch', fetcher);
  const client = new BusinessWorkbenchApiClient();
  const probe = vi.spyOn(client, 'probePluginConfiguration').mockResolvedValue(probeReceipt);
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  const button = (text: string) => [...host.querySelectorAll('button')].find(item => item.textContent === text)!;
  try {
    await act(async () => root.render(<PluginConfigurationEditor client={client} pluginId="research" title="研究资料"
      onSaved={vi.fn()} onClose={vi.fn()} onPermissionDenied={vi.fn()} registerNavigationGuard={vi.fn()} />));
    await act(async () => {
      const input = [...host.querySelectorAll('label')].find(item => item.textContent?.startsWith('显示名称'))!.querySelector('input')!;
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, '只改名称');
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
    expect(host.textContent).toContain('页面数值可能已舍入');
    expect(host.textContent).toContain('plugins-configuration --deployment-root <DEPLOYMENT_ROOT> -- research');
    expect(host.textContent).toContain('此机器入口不带 --operator');
    expect(host.textContent).not.toContain('lyfk plugins configuration research');
    expect(button('保存配置').disabled).toBe(true);
    expect(button('校验草稿').disabled).toBe(true);
    expect(button('探测连接与目录').disabled).toBe(false);
    await act(async () => button('探测连接与目录').click());
    expect(probe.mock.calls[0][1]).not.toHaveProperty('tools');
    await act(async () => host.querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true })));
    expect(fetcher).toHaveBeenCalledTimes(2);
    await act(async () => button('移除工具 read_records').click());
    expect(button('保存配置').disabled).toBe(true);
    await act(async () => button('移除工具 list_records').click());
    expect(host.textContent).not.toContain('页面数值可能已舍入');
    expect(button('保存配置').disabled).toBe(false);
    expect(button('校验草稿').disabled).toBe(false);
    expect(fetcher).toHaveBeenCalledTimes(2);
  } finally { await act(async () => root.unmount()); }
});
