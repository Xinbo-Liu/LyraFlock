/** 验证工作区路由恢复与诊断子页切换，并保留草稿及正文和账户的响应隔离。 */
// @vitest-environment jsdom
import { act, StrictMode } from 'react';
import { catalogFixture, fixtureRef } from '../knowledge/catalog.test-support';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { mockBroadcastChannels, mockDialogMethods, openTestPopover } from '../shared/browser.test-support';
import { App } from '../App';
import { AccountShell } from './AccountShell';
import { readMessageSubmissionRecovery, saveMessageSubmissionRecovery } from '../chat/messageSubmissionRecovery';
import { readTaskInputRecovery, saveTaskInputRecovery } from '../tasks/taskInputRecovery';
import { BusinessWorkbenchApiClient, BusinessWorkbenchApiError, type BootstrapData, type ConversationDetail,
  type TaskProgress, type TaskRound } from '../api/client';

afterEach(() => {
  vi.restoreAllMocks(); vi.unstubAllGlobals(); sessionStorage.clear(); document.body.replaceChildren(); window.history.replaceState(null, '', '/');
});

async function renderApp(root: ReturnType<typeof createRoot>) {
  await act(async () => root.render(<App />));
  // 登录核验后先挂载工作台，再由当前地址决定是否加载子页面。
  await act(() => vi.dynamicImportSettled());
  await act(() => vi.dynamicImportSettled());
}

async function click(host: HTMLElement, ...labels: string[]) {
  for (const label of labels) {
    const control = [...host.querySelectorAll<HTMLElement>('button, a')].find(item =>
      item.getAttribute('aria-label') === label || item.textContent?.trim() === label);
    if (!control) throw new Error(`缺少操作：${label}`);
    await act(async () => control.click());
    await act(() => vi.dynamicImportSettled());
  }
}

it.each(['release', 'evaluation'] as const)('普通成员访问 $0 时仅发布需要治理权限，质量检查可按权限读取', async page => {
  window.history.replaceState(null, '', `#/processing?page=${page}&space_ref=${fixtureRef(1)}&publication_ref=${fixtureRef(2)}`);
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.stubGlobal('BroadcastChannel', class { onmessage = null; postMessage() {} close() {} });
  vi.stubGlobal('fetch', vi.fn(async (path: string) => {
    expect(path).toBe('/business-workbench-api/v1/account/session');
    return new Response(JSON.stringify({ account_ref: 'reviewer', authorization_revision: 1,
      username: 'reviewer', role: 'member', capabilities: ['view', 'import'],
      organization_context_ref: 'org_fixture', department_ref: 'department_fixture',
      csrf_header: 'X-Workbench-CSRF', csrf_token: 'test-csrf',
      expires_at: Date.now() / 1000 + 3600, idle_expires_at: Date.now() / 1000 + 1800 }));
  }));
  const api = BusinessWorkbenchApiClient.prototype;
  vi.spyOn(api, 'bootstrap').mockResolvedValue({ display_timezone: 'Asia/Shanghai',
    status: 'ready', username: 'reviewer', csrf_header: 'X-Workbench-CSRF', csrf_token: 'test-csrf',
    knowledge_configured: true, knowledge_query_available: true, limited_reasons: [],
    capabilities: { catalog_ref: 'test', summary: '', items: [] }, readiness: { status: 'ready', checks: [] } });
  const catalog = vi.spyOn(api, 'catalog').mockImplementation(async view =>
    catalogFixture(view, { items: view === 'spaces' || view === 'space' ? [{}] : [] }));
  vi.spyOn(api, 'activeSources').mockResolvedValue({ space_ref: fixtureRef(1), active_knowledge_version_ref: null,
    observed_at: null, sources: [], selected_sources: [] });
  const directory = vi.spyOn(api, 'listConversations').mockResolvedValue({ has_more: false, limit: 50,
    conversations: [{ conversation_id: 'conv_current', title: '本人的对话', message_count: 2 }] });
  const content = vi.spyOn(api, 'readConversation');
  const publicationReads = (['publication', 'publicationDraft', 'publicationPreflight', 'publicationPolicy', 'publicationSources'] as const)
    .map(method => vi.spyOn(api, method).mockRejectedValue(new BusinessWorkbenchApiError('无发布权限', 'FORBIDDEN', '', 403)));
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host);
  try {
    await renderApp(root);
    expect(directory).toHaveBeenCalledTimes(1);
    expect(host.querySelector('.rail-history')?.textContent).toContain('本人的对话');
    expect(content).not.toHaveBeenCalled();
    if (page === 'release') {
      expect(host.querySelector('[role="alert"]')?.textContent).toBe('当前账号没有组织治理权限，请回到资料列表。');
      expect(catalog).not.toHaveBeenCalled();
    } else {
      expect(host.textContent).not.toContain('当前账号没有组织治理权限');
      const dialogs = [...host.querySelectorAll<HTMLDialogElement>('.knowledge-space-dialog')];
      expect(dialogs.length).toBeGreaterThan(0);
      for (const dialog of dialogs) expect(dialog.open).toBe(false);
      expect(catalog).toHaveBeenCalledWith('sources', expect.objectContaining({ space_ref: fixtureRef(1) }), expect.any(AbortSignal));
      expect(host.textContent).toContain('选择质量检查资料');
    }
    expect(host.querySelector('.space-release-page')).toBeNull();
    expect(host.querySelector('[aria-label="知识工作区"]') !== null).toBe(page === 'evaluation');
    for (const read of publicationReads) expect(read).not.toHaveBeenCalled();
  } finally { await act(async () => root.unmount()); }
});

function mockDeveloperSession(logoutStatus?: number) {
  vi.stubGlobal('fetch', vi.fn(async (path: string) => {
    if (logoutStatus !== undefined && path === '/business-workbench-api/v1/account/logout') return new Response(null, { status: logoutStatus });
    expect(path).toBe('/business-workbench-api/v1/account/session');
    return new Response(JSON.stringify({ account_ref: 'developer', capabilities: ['view', 'import', 'build', 'review_evaluation', 'confirm_use', 'configure_space_use', 'activate', 'recycle_restore', 'permanent_delete', 'share_source'], authorization_revision: 1, organization_context_ref: 'org_fixture', department_ref: 'department_fixture', role: 'platform_admin' as const, username: 'developer', csrf_header: 'X-Workbench-CSRF',
      csrf_token: 'test-csrf', expires_at: Date.now() / 1000 + 28_800, idle_expires_at: Date.now() / 1000 + 1_800 }));
  }));
}

async function verifyLogoutCleanup(host: HTMLElement, originalKey: string, logout: () => Promise<void>, refuseMessageCleanup: boolean) {
  // 任务页尚未挂载，退出仍清理当前账户的恢复记录；消息暂存清理失败不能保留私有界面。
  const taskRecovery = { conversationId: 'conv_current', key: `idem_task_${'a'.repeat(32)}`,
    interaction: { kind: 'answer_task' as const, task_ref: 'task_unloaded', expected_revision: 7,
      round_number: 3, question_step_ref: 'question_year' } };
  expect(saveTaskInputRecovery('developer:1', 'task_unloaded', taskRecovery)).toBe(true);
  expect(saveTaskInputRecovery('other_account', 'task_unloaded', taskRecovery)).toBe(true);
  expect(readTaskInputRecovery('developer:1', 'task_unloaded')).toEqual(taskRecovery);
  const messageRecovery = { account: 'developer:1', conversationId: 'conv_current', key: originalKey,
    knowledge: { mode: 'auto' as const }, interaction: { kind: 'new_task' as const } };
  expect(saveMessageSubmissionRecovery('developer:1', messageRecovery)).toBe(true);
  expect(saveMessageSubmissionRecovery('other_account', { ...messageRecovery, account: 'other_account' })).toBe(true);
  expect(readMessageSubmissionRecovery('developer:1')).toEqual(messageRecovery);
  const removeItem = Storage.prototype.removeItem;
  let messageCleanupRefused = false;
  vi.spyOn(Storage.prototype, 'removeItem').mockImplementation(function (this: Storage, key: string) {
    if (refuseMessageCleanup && key === 'lyraflock-workbench-message-submission-recovery:v1:developer%3A1' && !messageCleanupRefused) {
      messageCleanupRefused = true;
      throw new Error('浏览器存储不可用');
    }
    removeItem.call(this, key);
  });
  await logout();
  expect(readTaskInputRecovery('developer:1', 'task_unloaded')).toBeNull();
  expect(readTaskInputRecovery('other_account', 'task_unloaded')).toEqual(taskRecovery);
  expect(messageCleanupRefused).toBe(refuseMessageCleanup);
  expect(readMessageSubmissionRecovery('developer:1')).toEqual(refuseMessageCleanup ? messageRecovery : null);
  expect(readMessageSubmissionRecovery('other_account')).toEqual({ ...messageRecovery, account: 'other_account' });
  expect(host.querySelector('textarea')).toBeNull();
  expect(host.textContent).not.toContain('当前重新授权的回答');
  expect(host.querySelector('h1')?.textContent).toBe('登录 LyraFlock');
}

it.each(['状态栏', '输入区'])('服务就绪但聊天未配置时，管理员可从%s直接查看接入方式', async entry => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  mockBroadcastChannels();
  mockDialogMethods({ dispatchCloseEvent: true });
  mockDeveloperSession(204);
  const api = BusinessWorkbenchApiClient.prototype;
  vi.spyOn(api, 'plugins').mockResolvedValue({ items: [] });
  vi.spyOn(api, 'mcpPreferences').mockResolvedValue({ plugin_ids: [] });
  vi.spyOn(api, 'bootstrap').mockResolvedValue({ display_timezone: 'Asia/Shanghai', status: 'ready',
    username: 'developer', csrf_header: 'X-Workbench-CSRF', csrf_token: 'test-csrf',
    knowledge_configured: false, knowledge_query_available: false, limited_reasons: [],
    model_profiles: { available: false, chat: 'not_configured' },
    capabilities: { catalog_ref: 'test', summary: '', items: [] }, readiness: { status: 'ready', checks: [] } });
  vi.spyOn(api, 'listConversations').mockResolvedValue({ has_more: false, limit: 50, conversations: [] });
  vi.spyOn(api, 'chatModels').mockResolvedValue({ models: [], active_model_ref: null, deployment_status: 'not_deployed' });
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host);
  try {
    window.history.replaceState(null, '', '#/chat');
    await renderApp(root);
    const setup = host.querySelector<HTMLButtonElement>('.runtime-pill')!;
    expect(setup.dataset.status).toBe('待配置');
    expect(setup.getAttribute('aria-label')).toBe('打开模型配置');
    expect(host.textContent).toContain('请在“模型配置”中查看接入方式');
    const configure = host.querySelector<HTMLButtonElement>('.composer-issue button')!;
    expect(configure.textContent).toBe('模型配置');
    await act(async () => (entry === '状态栏' ? setup : configure).click());
    await act(() => vi.dynamicImportSettled());
    expect(host.textContent).toContain('./lyfk instance model');
    expect(host.textContent).toContain('docker compose run --rm --no-deps setup model');
    expect(host.textContent).toContain('--replace-pending');
    expect(host.textContent).toContain('docker compose run --rm --no-deps setup status');
    expect([...host.querySelectorAll('button')].some(button => button.textContent === '注册模型')).toBe(false);
  } finally { await act(async () => root.unmount()); }
});

it('工作区从深链恢复，诊断切换与跨一级返回保留草稿并隔离迟到响应', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  mockBroadcastChannels();
  // 未启用知识库的实例仍允许打开账户设置，不挂载资料对话框。
  mockDialogMethods({ dispatchCloseEvent: true });
  const api = BusinessWorkbenchApiClient.prototype;
  vi.spyOn(api, 'plugins').mockResolvedValue({ items: [] });
  vi.spyOn(api, 'mcpPreferences').mockResolvedValue({ plugin_ids: [] });
  mockDeveloperSession(204);
  const bootstrap: BootstrapData = { display_timezone: 'Asia/Shanghai', status: 'limited', username: 'developer',
    csrf_header: 'X-Workbench-CSRF', csrf_token: 'test-csrf', knowledge_configured: false,
    knowledge_query_available: false, limited_reasons: ['测试中未连接模型'],
    capabilities: { catalog_ref: 'test-catalog', summary: '测试能力', items: [] },
    readiness: { status: 'not_ready', checked_at: '2026-10-08T10:55:00Z', checks: [
      { check_ref: 'material_model_service', status: 'not_ready', required: true, reason_code: 'MATERIAL_DOMAIN_NOT_READY' },
      { check_ref: 'storage', status: 'not_ready', required: true, reason_code: 'STORAGE_MAINTENANCE_FAILED' },
      { check_ref: 'source_exposure', status: 'ready', required: false, reason_code: 'SOURCE_EXPOSURE_READY' }
    ] } };
  const readBootstrap = vi.spyOn(api, 'bootstrap').mockResolvedValue(bootstrap);
  vi.spyOn(api, 'listConversations').mockResolvedValue({ has_more: false, limit: 50,
    conversations: [{ conversation_id: 'conv_current', title: '当前对话', last_message_preview: '当前对话', message_count: 1 }] });
  const detail = (text: string): ConversationDetail => ({ conversation_id: 'conv_current',
    context_snapshot_ref: 'context', context_snapshot_hash: 'hash', audit_ref: 'audit',
    task_control: { version: 'empty', current_task: null },
    message_limit: 100, messages_has_more: false, next_before_message_id: null, submission: null,
    messages: [{ message_id: 'msg_current', role: 'assistant', text, citation_count: 0,
      finish_reason: 'completed', task_count: 0 }] });
  const read = vi.spyOn(api, 'readConversation').mockResolvedValue(detail('先前的授权回答'));
  vi.spyOn(api, 'tasks').mockResolvedValue({ items: [] });
  vi.spyOn(api, 'messageFeedback').mockResolvedValue({ conversation_id: 'conv_current',
    message_id: 'msg_current', created_at: '2026-09-24T00:00:00Z', trace_id: 'trace_done' });
  const catalog = vi.spyOn(api, 'catalog');
  vi.spyOn(api, 'diagnosticOverview').mockResolvedValue({ observed_at: '2026-10-08T11:00:00Z',
    knowledge_installation_source_commit: 'a'.repeat(40), knowledge_installation_run_ref: 'installed-run',
    components: [{ unit: 'workbench.service', kind: 'persistent_service', service: {
      unit: 'workbench.service', observation: 'available', load_state: 'loaded', active_state: 'active',
    } }], capacity: { available_bytes: 65 * 1073741824, available_inodes: 10000,
      profile: 'development_workbench', thresholds_gib: [60, 40, 30], tier: 'normal' },
    log_namespace: 'lyraflock-workbench', log_state: 'empty' });
  const logEvents = vi.spyOn(api, 'diagnosticEvents').mockResolvedValue({
    state: 'empty', events: [], since: new Date().toISOString(), until: new Date().toISOString(),
  });
  const send = vi.spyOn(api, 'sendMessage');
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host);
  try {
    window.history.replaceState(null, '', '#/diagnostics');
    await renderApp(root);
    expect(catalog).not.toHaveBeenCalled();
    const navigation = host.querySelector<HTMLElement>('#sidebar')!;
    const primaryNavigation = navigation.querySelector('.primary-links')!;
    expect([...primaryNavigation.querySelectorAll(':scope > a, :scope > .rail-group > button')].map(item => item.textContent))
      .toEqual(['工作台', '智能体', '知识库', '图像识别', '任务中心']);
    expect([...navigation.querySelectorAll('#rail-settings a')].map(item => item.textContent))
      .toEqual(['内部工具', '业务工具', 'MCP 外部工具', '系统日志', '回收站', '账号管理', '模型配置']);
    const currentModule = () => navigation.querySelector('a[aria-current="page"]')?.textContent;
    expect(currentModule()).toBe('系统日志');
    expect(host.querySelector('button[aria-label="打开系统日志"][aria-current="page"]')).not.toBeNull();
    expect(host.querySelector('.topbar h1')).toBeNull();
    const diagnostics = host.querySelector('[aria-label="运行概况"]')!;
    expect(diagnostics.querySelector('[aria-label="当前运行提示"]')?.textContent).toContain('测试中未连接模型');
    await click(host, '刷新概况');
    expect(readBootstrap).toHaveBeenCalledTimes(1);
    await click(navigation, '工作台');
    expect(window.location.hash).toBe('#/chat');
    await act(async () => host.querySelector<HTMLButtonElement>('.conversation-item')!.click());
    expect(window.location.hash).toBe('#/chat?conversation_id=conv_current');
    expect(currentModule()).toBe('工作台');
    const input = host.querySelector('textarea')!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(input, '正在编辑的草稿');
      input.dispatchEvent(new Event('input', { bubbles: true }));
      input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', isComposing: true, bubbles: true }));
    });
    expect(send).not.toHaveBeenCalled();
    // 同一分类的其余入口核对实际链接，完整页面只挂载本例经过的路径。
    const destinations = () => [...navigation.querySelectorAll<HTMLAnchorElement>('.navigation-panel:not([hidden]) a')].map(link => link.hash);
    await click(navigation, '知识库');
    expect(destinations()).toEqual(expect.arrayContaining(['#/admin', '#/evaluation']));
    await click(navigation, '资料使用');
    expect(window.location.hash).toBe('#/materials?page=sources');
    expect(currentModule()).toBe('资料使用');
    await click(navigation, '管理与设置');
    expect(destinations()).toEqual(expect.arrayContaining(['#/internal-tools', '#/business-tools']));
    await click(navigation, 'MCP 外部工具');
    expect(window.location.hash).toBe('#/mcp-tools');
    expect(host.querySelector('.plugin-page h1')?.textContent).toBe('MCP 外部工具');
    await click(navigation, '管理与设置', '系统日志');
    expect(currentModule()).toBe('系统日志');
    expect(window.location.hash).toBe('#/diagnostics');
    expect(catalog).not.toHaveBeenCalled();
    await act(async () => {
      window.history.replaceState(null, '', '#/chat?conversation_id=conv_current');
      window.dispatchEvent(new PopStateEvent('popstate'));
    });
    expect(currentModule()).toBe('工作台');
    expect(host.querySelector('textarea')?.value).toBe('正在编辑的草稿');
    await click(host, '账户菜单', '账户设置');
    const accountDialog = host.querySelector<HTMLDialogElement>('dialog[aria-labelledby="account-title"]')!;
    const knowledgeDialogs = [...host.querySelectorAll<HTMLDialogElement>('.knowledge-space-dialog')];
    expect(accountDialog.open).toBe(true);
    expect(knowledgeDialogs).toHaveLength(0);
    expect(host.querySelector('textarea')?.value).toBe('正在编辑的草稿');
    await click(host, '返回工作台');
    expect(accountDialog.open).toBe(false);
    await click(host, '查看运行提示');
    expect(host.querySelector('[aria-label="运行概况"]')?.textContent).toContain('65.0 GiB 可用');
    expect(logEvents.mock.calls[0][0].operation_ref).toBeUndefined();
    expect(currentModule()).toBe('系统日志');
    expect(host.querySelector('textarea')).toBeNull();
    expect(host.textContent).not.toContain('先前的授权回答');
    let releaseStale!: (value: ConversationDetail) => void;
    read.mockImplementationOnce(() => new Promise(resolve => { releaseStale = resolve; }));
    await click(navigation, '工作台');
    expect(host.querySelector('textarea')?.value).toBe('正在编辑的草稿');
    expect(host.textContent).not.toContain('先前的授权回答');
    await click(navigation, '知识库', '资料使用');
    read.mockResolvedValueOnce(detail('当前重新授权的回答'));
    await click(navigation, '工作台');
    await act(async () => releaseStale(detail('已经过期的迟到回答')));
    expect(host.textContent).toContain('当前重新授权的回答');
    expect(host.textContent).not.toContain('已经过期的迟到回答');
    expect(host.querySelector('textarea')?.value).toBe('正在编辑的草稿');
    let rejectSend!: (reason: unknown) => void;
    send.mockImplementationOnce(() => new Promise((_resolve, reject) => { rejectSend = reject; }));
    await act(async () => host.querySelector<HTMLButtonElement>('.send-button')!.click());
    expect(host.querySelector('textarea')?.value).toBe('');
    expect(host.querySelector('.message.user.pending')?.textContent).toContain('正在编辑的草稿');
    expect(host.querySelector('.message.assistant.pending')?.textContent).toContain('正在提交消息');
    read.mockResolvedValueOnce({ ...detail('当前重新授权的回答'), submission: {
      status: 'failed', user_message_id: null, assistant_message_id: null, accepted_at: '2026-10-10T00:00:02Z'
    } });
    await act(async () => rejectSend(new BusinessWorkbenchApiError('所选文件尚未就绪', 'knowledge_source_not_active', '', 409)));
    expect(host.textContent).toContain('所选文件尚未就绪');
    const originalKey = send.mock.calls[0][2];
    expect(read).toHaveBeenLastCalledWith('conv_current', undefined, originalKey, expect.any(AbortSignal));
    expect(send).toHaveBeenCalledTimes(1);
    expect(host.querySelector<HTMLTextAreaElement>('textarea')?.value).toBe('正在编辑的草稿');
    expect(host.querySelector('.message.user.pending')).toBeNull();
    await verifyLogoutCleanup(host, originalKey, () => click(host, '账户菜单', '退出'), true);
    expect(host.querySelector('[role="alert"]')).toBeNull();
  } finally { await act(async () => root.unmount()); }
});

it('退出返回 HTTP 500 时卸载账户页面并只清理本账户的恢复记录', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  mockBroadcastChannels();
  mockDeveloperSession(500);
  const peer = new BroadcastChannel('lyraflock-workbench-account');
  const received = vi.fn(); peer.onmessage = received;
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host);
  try {
    await act(async () => root.render(<AccountShell>{(_, controls) =>
      <>{controls}<textarea readOnly value="当前重新授权的回答" /></>
    }</AccountShell>));
    const logout = [...host.querySelectorAll('button')].find(button => button.textContent === '退出')!;
    await verifyLogoutCleanup(host, `idem_business_workbench_${'a'.repeat(32)}`, async () => {
      await act(async () => logout.click());
    }, false);
    expect(host.querySelector('[role="alert"]')?.textContent).toContain('稍后刷新并核对操作结果');
    expect(received.mock.calls.map(([event]) => event.data)).toEqual(['session_changed']);
    expect(fetch).toHaveBeenCalledTimes(2);
  } finally { peer.close(); await act(async () => root.unmount()); }
});

it('任务卡打开统一任务，账户切换隔离旧响应与恢复身份，同账户续期重读列表并保留恢复身份', async () => {
  window.history.replaceState(null, '', '#/chat?conversation_id=conv_current');
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const broadcast = vi.fn();
  const accountChannels: { onmessage: ((event: MessageEvent) => void) | null; closed: boolean }[] = [];
  vi.stubGlobal('BroadcastChannel', class {
    onmessage: ((event: MessageEvent) => void) | null = null;
    closed = false;
    constructor(readonly name: string) { if (name === 'lyraflock-workbench-account') accountChannels.push(this); }
    postMessage(message: unknown) { if (this.name === 'lyraflock-workbench-account') broadcast(message); }
    close() { this.closed = true; }
  });
  mockDialogMethods({ dispatchCloseEvent: true });
  const api = BusinessWorkbenchApiClient.prototype;
  let activeClient: BusinessWorkbenchApiClient | undefined;
  let account = 'developer';
  let csrfToken = 'test-csrf';
  let sessionStatus = 200;
  let sessionDelay: Promise<void> | undefined;
  let resolveLogout!: (response: Response) => void;
  const bootstrap: BootstrapData = { display_timezone: 'Asia/Shanghai',
    status: 'ready', username: 'developer', csrf_header: 'X-Workbench-CSRF', csrf_token: 'test-csrf',
    knowledge_configured: false, knowledge_query_available: false, limited_reasons: [],
    capabilities: { catalog_ref: 'test-catalog', summary: '测试能力', items: [] }, readiness: { status: 'ready', checks: [] } };
  vi.stubGlobal('fetch', vi.fn(async (path: string) => {
    if (path === '/business-workbench-api/v1/bootstrap') return new Response(JSON.stringify({
      success: true, error: null, trace_id: 'test-trace', timestamp: '2026-10-09T00:00:00Z',
      data: { ...bootstrap, username: account, csrf_token: csrfToken }
    }));
    if (path === '/business-workbench-api/v1/account/logout') return new Promise<Response>(resolve => { resolveLogout = resolve; });
    expect(path).toBe('/business-workbench-api/v1/account/session');
    if (sessionDelay) await sessionDelay;
    if (sessionStatus === 401) return new Response(JSON.stringify({ reason: 'login_required' }), { status: 401 });
    return new Response(JSON.stringify({ account_ref: account, capabilities: ['view', 'import', 'build', 'review_evaluation', 'confirm_use', 'configure_space_use', 'activate', 'recycle_restore', 'permanent_delete', 'share_source'], authorization_revision: 1, organization_context_ref: 'org_fixture', department_ref: 'department_fixture', role: 'platform_admin' as const, username: account, csrf_header: 'X-Workbench-CSRF', csrf_token: csrfToken,
      expires_at: Date.now() / 1000 + 28_800, idle_expires_at: Date.now() / 1000 + 1_800 }));
  }));
  const readSession = api.session;
  vi.spyOn(api, 'session').mockImplementation(function (this: BusinessWorkbenchApiClient) {
    activeClient = this;
    return readSession.call(this);
  });
  const logout = vi.spyOn(api, 'logout');
  vi.spyOn(api, 'listConversations').mockResolvedValue({ has_more: false, limit: 50,
    conversations: [{ conversation_id: 'conv_current', title: '原聊天', last_message_preview: '原聊天', message_count: 1 }] });
  vi.spyOn(api, 'readConversation').mockResolvedValue({ conversation_id: 'conv_current', context_snapshot_ref: 'context',
    context_snapshot_hash: 'hash', audit_ref: 'audit', message_limit: 100, messages_has_more: false, next_before_message_id: null,
    messages: [{ message_id: 'msg_task', role: 'assistant', text: '任务已受理', citation_count: 0,
      finish_reason: 'task_handoff', task_count: 1, display: { cards: [{ card_ref: 'task_card',
        title: '后台任务', text: '任务已受理', task_ref: 'task_original', task_round_number: 1 }] } }] });
  vi.spyOn(api, 'messageFeedback').mockResolvedValue({ conversation_id: 'A', created_at: '2026-10-09T00:00:00Z', trace_id: null });
  const task = { task_ref: 'task_original', conversation_id: 'conv_current', goal: '核对项目资料',
    state: 'running' as const, revision: 3, created_at: '2026-10-05T02:37:00Z', updated_at: '2026-10-05T02:38:00Z',
    round_number: 1, model_calls: 1, tool_calls: 0 };
  const taskProgress = (state: TaskProgress['state'], revision: number): TaskProgress => ({
    task_ref: task.task_ref, conversation_id: task.conversation_id, goal: task.goal, state, revision,
    created_at: task.created_at, updated_at: task.updated_at, round_number: 1, model_calls: 1, tool_calls: 0,
    requires_input: false, events_truncated: false, events: []
  });
  const list = vi.spyOn(api, 'tasks').mockResolvedValue({ items: [task] });
  const readProgress = vi.spyOn(api, 'taskProgress').mockResolvedValue(taskProgress('running', 3));
  let resolveRound!: (value: TaskRound) => void;
  const completedRound: TaskRound = { task_ref: task.task_ref, round_number: 1, revision: 4,
    is_current: true, state: 'completed',
    result: { task_ref: task.task_ref, state: 'completed', outputs: [{ kind: 'message' as const, output_ref: 'out_answer', markdown: '新账户可读正文' }], citations: [], limitations: [] } };
  const readRound = vi.spyOn(api, 'taskRound').mockImplementationOnce(() => new Promise<TaskRound>(resolve => { resolveRound = resolve; }))
    .mockResolvedValue(completedRound);
  const control = vi.spyOn(api, 'controlTask').mockRejectedValue(new BusinessWorkbenchApiError('原控制未知', 'INTERNAL_ERROR', '', 500));
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  try {
    await renderApp(root);
    expect(activeClient!.sessionAccount).toBe('developer:1');
    const recovery = { conversationId: 'conv_current', key: `idem_task_${'b'.repeat(32)}`,
      interaction: { kind: 'answer_task' as const, task_ref: 'task_unloaded', expected_revision: 7,
        round_number: 3, question_step_ref: 'question_year' } };
    expect(saveTaskInputRecovery('developer:1', 'task_unloaded', recovery)).toBe(true);
    expect(saveTaskInputRecovery('reviewer:1', 'task_unloaded', recovery)).toBe(true);
    expect(saveTaskInputRecovery('other_account', 'task_unloaded', recovery)).toBe(true);
    const messageRecovery = { account: 'reviewer:1', conversationId: 'conv_current', key: `idem_business_workbench_${'c'.repeat(32)}`,
      knowledge: { mode: 'auto' as const }, interaction: { kind: 'new_task' as const } };
    expect(saveMessageSubmissionRecovery('developer:1', { ...messageRecovery, account: 'developer:1' })).toBe(true);
    expect(saveMessageSubmissionRecovery('reviewer:1', messageRecovery)).toBe(true);
    expect(saveMessageSubmissionRecovery('other_account', { ...messageRecovery, account: 'other_account' })).toBe(true);
    await click(host, '查看任务详情');
    expect(readProgress).toHaveBeenCalledWith('task_original', expect.any(AbortSignal), false);
    expect(readRound).not.toHaveBeenCalled();
    expect(window.location.hash).toBe('#/tasks?task_ref=task_original&round_number=1');
    expect(host.querySelector('.primary-links [aria-current="page"]')?.textContent).toBe('任务中心');
    expect(host.querySelector('.navigation-panel:not([hidden])')).toBeNull();
    expect(host.querySelector('textarea')).toBeNull();
    await click(host, '停止任务'); expect(host.textContent).toContain('原控制未知');
    readProgress.mockResolvedValue(taskProgress('completed', 4));
    await click(host, '刷新任务状态');
    expect(readRound).toHaveBeenCalledTimes(1);
    const oldSignal = readRound.mock.calls[0][2];
    list.mockResolvedValue({ items: [] });
    readProgress.mockRejectedValue(new BusinessWorkbenchApiError('任务不可读取', 'TASK_NOT_FOUND', '', 404));
    account = 'reviewer'; csrfToken = 'next-csrf';
    await act(async () => { await activeClient!.session(); });
    expect(activeClient!.sessionAccount).toBe('reviewer:1');
    expect(readTaskInputRecovery('developer:1', 'task_unloaded')).toBeNull();
    expect(readTaskInputRecovery('reviewer:1', 'task_unloaded')).toEqual(recovery);
    expect(readTaskInputRecovery('other_account', 'task_unloaded')).toEqual(recovery);
    expect(readMessageSubmissionRecovery('developer:1')).toBeNull();
    expect(readMessageSubmissionRecovery('reviewer:1')).toEqual(messageRecovery);
    expect(readMessageSubmissionRecovery('other_account')).toEqual({ ...messageRecovery, account: 'other_account' });
    expect(oldSignal?.aborted).toBe(true);
    expect(host.textContent).not.toContain('原控制未知');
    await act(async () => resolveRound({ task_ref: 'task_original', round_number: 1, revision: 4,
      is_current: true, state: 'completed', result: { task_ref: 'task_original', state: 'completed',
        outputs: [{ kind: 'message' as const, output_ref: 'out_answer', markdown: '旧账户的迟到正文' }], citations: [], limitations: [] } }));
    expect(host.textContent).not.toContain('旧账户的迟到正文');
    expect(host.textContent).toContain('当前账户还没有任务');
    expect(host.textContent).not.toContain('选择任务查看结果与执行记录');
    expect(control).toHaveBeenCalledTimes(1);
    list.mockResolvedValue({ items: [task] }); readProgress.mockResolvedValue(taskProgress('running', 3));
    const generation = activeClient!.sessionGeneration;
    csrfToken = 'renewed-csrf';
    await act(async () => { await activeClient!.session(); });
    expect(activeClient!.sessionGeneration).toBeGreaterThan(generation);
    expect(activeClient!.sessionAccount).toBe('reviewer:1');
    expect(readTaskInputRecovery('reviewer:1', 'task_unloaded')).toEqual(recovery);
    expect(readMessageSubmissionRecovery('reviewer:1')).toEqual(messageRecovery);
    expect(host.querySelector('.task-list')?.textContent).toContain('核对项目资料');
    expect(control).toHaveBeenCalledTimes(1);
    // bootstrap 更换保护值会暂时清空客户端账户；主体核对完成前不删除已核账户的恢复分区。
    await click(host, '账户菜单', '退出');
    expect(logout).toHaveBeenCalledTimes(1);
    let resumeSession!: () => void;
    sessionDelay = new Promise<void>(resolve => { resumeSession = resolve; });
    csrfToken = 'bootstrap-csrf';
    await act(async () => { await activeClient!.bootstrap(); });
    expect(activeClient!.sessionAccount).toBeNull();
    expect(readTaskInputRecovery('reviewer:1', 'task_unloaded')).toEqual(recovery);
    expect(readMessageSubmissionRecovery('reviewer:1')).toEqual(messageRecovery);
    const verifyingGeneration = activeClient!.sessionGeneration;
    await click(host, '账户菜单', '账户设置');
    const newPassword = host.querySelector<HTMLInputElement>('dialog input[autocomplete="new-password"]')!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(newPassword, 'new-account-input');
      newPassword.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await act(async () => resolveLogout(new Response(null, { status: 401 })));
    await expect(logout.mock.results[0].value).rejects.toMatchObject({ code: 'SESSION_CHANGED' });
    expect(newPassword.value).toBe('new-account-input');
    expect(activeClient!.sessionGeneration).toBe(verifyingGeneration);
    expect(activeClient!.sessionAccount).toBeNull();
    expect(readTaskInputRecovery('reviewer:1', 'task_unloaded')).toEqual(recovery);
    expect(readMessageSubmissionRecovery('reviewer:1')).toEqual(messageRecovery);
    expect(host.querySelector('h1')?.textContent).not.toBe('登录 LyraFlock');
    sessionDelay = undefined;
    await act(async () => resumeSession());
    expect(activeClient!.sessionAccount).toBe('reviewer:1');
    expect(host.querySelector('.account-error')).toBeNull();
    expect(readTaskInputRecovery('reviewer:1', 'task_unloaded')).toEqual(recovery);
    expect(readMessageSubmissionRecovery('reviewer:1')).toEqual(messageRecovery);
    expect(host.querySelector('.task-list')?.textContent).toContain('核对项目资料');
    for (const action of ['changePassword', 'revokeSessions'] as const) {
      // 清理请求完成后、账户层发出广播前，当前主体可能已重新核验。
      const finish = vi.spyOn(api, action).mockImplementationOnce(async function (this: BusinessWorkbenchApiClient) {
        this.clearSession(); csrfToken = `confirmed-${action}`;
        await this.session();
      });
      await click(host, '账户菜单', '账户设置');
      if (action === 'changePassword') await act(async () => {
        host.querySelector('dialog form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
      });
      else await click(host, '撤销全部会话');
      expect(finish).toHaveBeenCalledTimes(1);
      expect(broadcast).not.toHaveBeenCalled();
      expect(activeClient!.sessionAccount).toBe('reviewer:1');
      expect(readTaskInputRecovery('reviewer:1', 'task_unloaded')).toEqual(recovery);
      expect(readMessageSubmissionRecovery('reviewer:1')).toEqual(messageRecovery);
      expect(host.querySelector('.task-list')?.textContent).toContain('核对项目资料');
      await click(host, '返回工作台');
    }
    const failedSession = new Response(null, { status: 503 });
    const nextSession = new Response(null, { status: 200 });
    let finishFailure!: (value: unknown) => void, finishSession!: (value: unknown) => void;
    vi.spyOn(failedSession, 'json').mockImplementation(() => new Promise(resolve => { finishFailure = resolve; }));
    vi.spyOn(nextSession, 'json').mockImplementation(() => new Promise(resolve => { finishSession = resolve; }));
    const originalFetch = vi.mocked(fetch).getMockImplementation()!;
    let pendingSession: Response | undefined = failedSession;
    vi.mocked(fetch).mockImplementation((...args) => {
      if (args[0] === '/business-workbench-api/v1/account/session' && pendingSession) {
        const response = pendingSession; pendingSession = undefined; return Promise.resolve(response);
      }
      return originalFetch(...args);
    });
    vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
    await act(async () => { document.dispatchEvent(new Event('visibilitychange')); });
    expect(finishFailure).toBeTypeOf('function');
    let currentSession!: Promise<unknown>;
    pendingSession = nextSession;
    await act(async () => { currentSession = activeClient!.session(); });
    expect(finishSession).toBeTypeOf('function');
    vi.mocked(fetch).mockImplementation(originalFetch);
    const renewed = { ...activeClient!.sessionIdentity!, csrf_token: 'after-failure-csrf' };
    csrfToken = renewed.csrf_token;
    // 可见性续验的旧错误与新会话同轮结算，失败处理不得清理已核验主体。
    await act(async () => {
      finishSession(renewed); finishFailure({ reason: 'unavailable' });
      await currentSession;
    });
    expect(activeClient!.sessionIdentity?.csrf_token).toBe(renewed.csrf_token);
    expect(activeClient!.sessionAccount).toBe('reviewer:1');
    expect(readTaskInputRecovery('reviewer:1', 'task_unloaded')).toEqual(recovery);
    expect(readMessageSubmissionRecovery('reviewer:1')).toEqual(messageRecovery);
    expect(host.querySelector('.task-list')?.textContent).toContain('核对项目资料');
    // 其他窗口的旧退出广播可以晚于本窗口的新主体核验，通知只触发当前会话复核。
    list.mockResolvedValue({ items: [{ ...task, state: 'completed', revision: 4 }] });
    readProgress.mockResolvedValue(taskProgress('completed', 4));
    readRound.mockResolvedValue(completedRound);
    await click(host, '工作台');
    expect(host.querySelector('.task-message')?.textContent).toContain('新账户可读正文');
    const accountChanged = () => {
      for (const channel of [...accountChannels]) if (!channel.closed)
        channel.onmessage?.(new MessageEvent('message', { data: 'session_changed' }));
    };
    let confirmSession!: () => void;
    sessionDelay = new Promise<void>(resolve => { confirmSession = resolve; });
    const bodyReads = readRound.mock.calls.length;
    await act(async () => accountChanged());
    expect(host.querySelector('.task-message')?.textContent).not.toContain('新账户可读正文');
    expect(readRound).toHaveBeenCalledTimes(bodyReads);
    sessionDelay = undefined;
    await act(async () => confirmSession());
    expect(host.querySelector('.task-message')?.textContent).toContain('新账户可读正文');
    expect(activeClient!.sessionAccount).toBe('reviewer:1');
    expect(readTaskInputRecovery('reviewer:1', 'task_unloaded')).toEqual(recovery);
    expect(readMessageSubmissionRecovery('reviewer:1')).toEqual(messageRecovery);
    // 当前会话确已撤销时，广播复核的 401 仍清理刚失效账户的恢复记录。
    const beforeInvalidation = activeClient!.sessionGeneration;
    sessionStatus = 401;
    await act(async () => accountChanged());
    expect(activeClient!.sessionGeneration).toBe(beforeInvalidation + 1);
    expect(activeClient!.sessionAccount).toBeNull();
    expect(readTaskInputRecovery('reviewer:1', 'task_unloaded')).toBeNull();
    expect(readTaskInputRecovery('other_account', 'task_unloaded')).toEqual(recovery);
    expect(readMessageSubmissionRecovery('reviewer:1')).toBeNull();
    expect(readMessageSubmissionRecovery('other_account')).toEqual({ ...messageRecovery, account: 'other_account' });
    expect(host.querySelector('h1')?.textContent).toBe('登录 LyraFlock');
    expect(host.querySelector('.task-list')).toBeNull();
  } finally { await act(async () => root.unmount()); }
});

it.each(['broadcast_failure', 'visible_success', 'logout'] as const)(
  '已卸载的账户壳不通过迟到%s清理新页面的恢复身份', async source => {
    vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
    vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
    const channels: { onmessage: ((event: MessageEvent) => void) | null; closed: boolean }[] = [];
    const broadcast = vi.fn();
    vi.stubGlobal('BroadcastChannel', class {
      onmessage: ((event: MessageEvent) => void) | null = null;
      closed = false;
      constructor() { channels.push(this); }
      postMessage = broadcast;
      close() { this.closed = true; }
    });
    const response = (account = 'reviewer', token = 'test-csrf') => new Response(JSON.stringify({
      account_ref: account, authorization_revision: 1, username: account, role: 'platform_admin', capabilities: [],
      organization_context_ref: 'org_fixture', department_ref: 'department_fixture', csrf_header: 'X-Workbench-CSRF',
      csrf_token: token, expires_at: Date.now() / 1000 + 28_800, idle_expires_at: Date.now() / 1000 + 1_800
    }));
    const fetcher = vi.fn<typeof fetch>().mockImplementation(async () => response());
    vi.stubGlobal('fetch', fetcher);
    const host = document.createElement('div'); document.body.append(host);
    let root = createRoot(host), currentClient: BusinessWorkbenchApiClient | undefined;
    const page = () => <StrictMode><AccountShell>{(client, controls) => {
      currentClient = client;
      return <div data-account={client.sessionAccount}>{controls}</div>;
    }}</AccountShell></StrictMode>;
    let finishRead!: (value: Response) => void;
    const pending = new Promise<Response>(resolve => { finishRead = resolve; });
    try {
      await act(async () => root.render(page()));
      expect(host.querySelector('[data-account]')?.getAttribute('data-account')).toBe('reviewer:1');
      expect(fetcher).toHaveBeenCalledTimes(1);
      const previousClient = currentClient!;
      fetcher.mockReturnValueOnce(pending);
      await act(async () => {
        if (source === 'broadcast_failure') channels.find(channel => !channel.closed)?.onmessage?.(new MessageEvent('message'));
        else if (source === 'visible_success') document.dispatchEvent(new Event('visibilitychange'));
        else [...host.querySelectorAll('button')].find(button => button.textContent === '退出')!.click();
      });
      await act(async () => root.unmount());
      root = createRoot(host);
      await act(async () => root.render(page()));
      expect(currentClient).not.toBe(previousClient);
      const interaction = { kind: 'answer_task' as const, task_ref: 'task_recover', question_step_ref: 'question_one',
        round_number: 1, expected_revision: 2 };
      const taskRecovery = { conversationId: 'conv_current', key: 'idem_task_' + 'a'.repeat(32), interaction };
      const messageRecovery = { account: 'reviewer:1', conversationId: 'conv_current',
        key: 'idem_business_workbench_' + 'b'.repeat(32), knowledge: { mode: 'auto' as const }, interaction: { kind: 'new_task' as const } };
      expect(saveTaskInputRecovery('reviewer:1', interaction.task_ref, taskRecovery)).toBe(true);
      expect(saveMessageSubmissionRecovery('reviewer:1', messageRecovery)).toBe(true);
      await act(async () => finishRead(source === 'visible_success' ? response('other_account', 'other-csrf')
        : source === 'logout' ? new Response(null, { status: 204 })
        : new Response(JSON.stringify({ reason: 'unavailable' }), { status: 503 })));
      expect(host.querySelector('[data-account]')?.getAttribute('data-account')).toBe('reviewer:1');
      expect(currentClient!.sessionAccount).toBe('reviewer:1');
      expect(readTaskInputRecovery('reviewer:1', interaction.task_ref)).toEqual(taskRecovery);
      expect(readMessageSubmissionRecovery('reviewer:1')).toEqual(messageRecovery);
      expect(broadcast).not.toHaveBeenCalled();
    } finally { await act(async () => root.unmount()); }
  });

it.each([
  { admission: 'not_admitted', staged: false }, { admission: 'formed_user', staged: false },
  { admission: 'not_admitted', staged: true }, { admission: 'formed_user', staged: true },
])('通用按钮沿用当前文档并保留独立草稿：$admission，暂存附件=$staged', async ({ admission, staged }) => {
  window.history.replaceState(null, '', '#/chat?conversation_id=conv_current');
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.stubGlobal('BroadcastChannel', class {
    onmessage: (() => void) | null = null;
    postMessage() {}
    close() {}
  });
  mockDialogMethods({ dispatchCloseEvent: true });
  const api = BusinessWorkbenchApiClient.prototype;
  mockDeveloperSession();
  vi.spyOn(api, 'bootstrap').mockResolvedValue({ display_timezone: 'Asia/Shanghai', status: 'ready', username: 'developer',
    csrf_header: 'X-Workbench-CSRF', csrf_token: 'test-csrf', knowledge_configured: true,
    knowledge_query_available: true, limited_reasons: [],
    capabilities: { catalog_ref: 'test-catalog', summary: '测试能力', items: [] },
    readiness: { status: 'ready', checks: [] } });
  let submittedKey: string | undefined;
  vi.spyOn(api, 'mcpPreferences').mockResolvedValue({ plugin_ids: [] });
  vi.spyOn(api, 'plugins').mockResolvedValue({ items: [] });
  let submitted: ConversationDetail['submission'] = null;
  let messageCount = 0;
  vi.spyOn(api, 'catalog').mockImplementation(async view => catalogFixture(view, { items: [
    { space_ref: 'space-current', state: 'active', active_knowledge_version_ref: 'version-current' },
    { space_ref: 'space-other', state: 'active', active_knowledge_version_ref: 'version-other' }
  ], next_after_ref: null }));
  vi.spyOn(api, 'activeSources').mockImplementation(async (space, refs = []) => {
    const sourceRef = space === 'space-current' ? 'source-current' : 'source-other';
    return { space_ref: space, active_knowledge_version_ref: `version-${space}`, observed_at: null,
      sources: [{ source_ref: sourceRef, source_version_ref: 'source-version', rights_valid: true }],
      selected_sources: refs.map(ref => ({ source_ref: ref, source_label: `${ref}.docx`,
        current_source_version_ref: 'source-version', state: 'readable', rights_state: 'confirmed',
        active_rights_state: 'confirmed', active_rights_valid: true })) };
  });
  vi.spyOn(api, 'listConversations').mockResolvedValue({ has_more: false, limit: 50,
    conversations: [{ conversation_id: 'conv_current', title: '资料选择', last_message_preview: '资料选择', message_count: 2 }] });
  const optionText = '继续当前工具操作';
  const historical = { message_id: 'msg_tool', role: 'assistant' as const,
    text: '选择后可继续提交工具输入。', citation_count: 0, finish_reason: 'completed' as const,
    task_count: 0, display: { cards: [{ card_ref: 'rres_tool_result',
      title: '继续工具操作', text: '选择确认方式。', actions: [
        { action_ref: 'action_tool', label: '继续工具', description: '沿普通消息提交', submit_text: optionText }
      ] }] } };
  const read = vi.spyOn(api, 'readConversation').mockImplementation(async (_conversation, _before, key) => ({ conversation_id: 'conv_current',
    context_snapshot_ref: 'context', context_snapshot_hash: 'hash', audit_ref: 'audit',
    task_control: { version: 'empty', current_task: null },
    message_limit: 100, messages_has_more: false, next_before_message_id: null,
    messages: [historical], submission: key && key === submittedKey ? submitted : null }));
  vi.spyOn(api, 'messageFeedback').mockResolvedValue({ conversation_id: 'A', created_at: '2026-10-09T00:00:00Z', trace_id: null });
  vi.spyOn(api, 'tasks').mockResolvedValue({ items: [] });
  const send = vi.spyOn(api, 'sendMessage').mockImplementation(async (_conversation, _text, key) => {
    submittedKey = key;
    messageCount += 1;
    if (messageCount === 1) {
      submitted = { status: 'failed', user_message_id: admission === 'formed_user' ? 'user_original' : null,
        assistant_message_id: null, accepted_at: '2026-10-10T00:00:02Z' };
      throw new BusinessWorkbenchApiError('工具消息执行失败', 'INTERNAL_ERROR', '', 503);
    }
    const messageId = `reply_tool_${messageCount}`;
    submitted = { status: 'completed', user_message_id: `user_tool_${messageCount}`, assistant_message_id: messageId,
      accepted_at: '2026-10-10T00:00:03Z' };
    return { conversation_id: 'conv_current', message_id: messageId, finish_reason: 'completed' };
  });
  vi.spyOn(api, 'logout').mockResolvedValue(undefined);
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host);
  const chooseFiles = async (space: string) => {
    const trigger = host.querySelector<HTMLButtonElement>('button[aria-label="选择知识库"]')!;
    const panel = document.getElementById(trigger.getAttribute('popovertarget')!)!;
    expect(panel.querySelector('.message-files')).not.toBeNull();
    expect(panel.querySelector('.model-profile-picker, .mcp-message-selection')).toBeNull();
    await openTestPopover(panel);
    await click(host, '选择文档');
    const select = host.querySelector<HTMLSelectElement>('.message-files-space select');
    expect(select).not.toBeNull();
    await act(async () => { select!.value = space; select!.dispatchEvent(new Event('change', { bubbles: true })); });
    const checkbox = host.querySelector<HTMLInputElement>('input[type="checkbox"]');
    expect(checkbox).not.toBeNull(); await act(async () => checkbox!.click()); await click(host, '应用选择');
  };
  try {
    await renderApp(root);
    const upload = vi.spyOn(api, 'uploadAttachment');
    if (staged) await act(async () => {
      const input = host.querySelector('textarea')!;
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(input, '核对下一份预算');
      input.dispatchEvent(new Event('input', { bubbles: true }));
      const picker = host.querySelector<HTMLInputElement>('[aria-label="添加会话附件"]')!;
      Object.defineProperty(picker, 'files', { value: [new File(['预算'], '未发送.xlsx')] });
      picker.dispatchEvent(new Event('change', { bubbles: true }));
    });
    await click(host, '继续工具');
    expect(send).toHaveBeenCalledWith('conv_current', optionText, expect.any(String),
      { mode: 'auto' }, { kind: 'new_task', expected_control_version: 'empty' }, undefined, undefined, { plugin_ids: [] });
    const originalKey = send.mock.calls[0][2];
    expect(read).toHaveBeenLastCalledWith('conv_current', undefined, originalKey, expect.any(AbortSignal));
    const trigger = host.querySelector<HTMLButtonElement>('.message-files-trigger')!;
    if (admission === 'formed_user') {
      expect(trigger.disabled).toBe(true); await act(async () => trigger.click());
      expect(host.querySelector<HTMLDialogElement>('.message-files-dialog')?.open).toBe(false);
      expect(host.querySelector('input[type="checkbox"]')).toBeNull();
      expect(host.querySelector<HTMLButtonElement>('.result-actions button')?.disabled).toBe(true);
      expect(host.textContent).toContain('原提交已失败或中止');
      await click(host, '结束原提交核对'); expect(send).toHaveBeenCalledTimes(1);
      expect(read).toHaveBeenLastCalledWith('conv_current', undefined, originalKey, expect.any(AbortSignal));
      expect(readMessageSubmissionRecovery('developer:1')).toBeNull();
      expect(host.querySelector<HTMLTextAreaElement>('textarea')?.value).toBe(staged ? '核对下一份预算' : '');
    } else {
      expect(host.querySelector<HTMLTextAreaElement>('textarea')?.value).toBe(staged ? '核对下一份预算' : optionText);
    }
    expect(host.querySelector<HTMLButtonElement>('.message-files-trigger')?.disabled).toBe(false);
    await chooseFiles('space-current'); await click(host, '继续工具');
    expect(send).toHaveBeenLastCalledWith('conv_current', optionText, expect.any(String),
      { mode: 'auto', space_ref: 'space-current', source_refs: ['source-current'] }, { kind: 'new_task', expected_control_version: 'empty' },
      undefined, undefined, { plugin_ids: [] });
    await chooseFiles('space-other'); await click(host, '继续工具');
    expect(send).toHaveBeenLastCalledWith('conv_current', optionText, expect.any(String),
      { mode: 'auto', space_ref: 'space-other', source_refs: ['source-other'] }, { kind: 'new_task', expected_control_version: 'empty' },
      undefined, undefined, { plugin_ids: [] });
    expect(send).toHaveBeenCalledTimes(3);
    expect(upload).not.toHaveBeenCalled();
    if (staged) expect(host.querySelector('[aria-label="待发送附件"]')?.textContent).toContain('未发送.xlsx');
    expect(new Set(send.mock.calls.map(call => call[2])).size).toBe(3);
  } finally { await act(async () => root.unmount()); }
});
