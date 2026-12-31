/** 会话详情不依赖诊断完成；切换、引用展开及授权变化拒绝过期响应。 */
// @vitest-environment jsdom
import { act, useState, type ComponentProps } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { mockBroadcastChannels, mockDialogMethods, openTestPopover } from '../shared/browser.test-support';
import { BusinessWorkbenchApiClient, BusinessWorkbenchApiError, type BootstrapData,
  type ConversationCitations, type ConversationDetail, type ConversationList, type ConversationMessage, type ConversationSummary, type MessageKnowledge,
  type TaskProgress, type TaskRound, type TaskSummary } from '../api/client';
import { ConversationPage as ChatPage } from './ConversationPage';
import { KnowledgeActivityProvider } from '../knowledge/KnowledgeActivity';
import { readMessageSubmissionRecovery, saveMessageSubmissionRecovery } from './messageSubmissionRecovery';
import { readTaskInputRecovery, saveTaskInputRecovery } from '../tasks/taskInputRecovery';
import { publishWorkbenchChange } from '../shared/workbenchChanges';

function ConversationPage(props: ComponentProps<typeof ChatPage>) {
  return <KnowledgeActivityProvider client={props.client}><ChatPage {...props} /></KnowledgeActivityProvider>;
}

const message = (id: string): ConversationMessage => ({ message_id: `reply-${id}`, role: 'assistant',
  text: `会话${id}的回答`, finish_reason: 'completed', citation_count: 1, task_count: 0,
  created_at: '2026-10-09T00:00:12.123456Z', display: { cards: [] } });
const messageRef = (id: string): NonNullable<ConversationDetail['message_refs']>[number] => ({
  message_id: `reply-${id}`, role: 'assistant', finish_reason: 'completed', citation_count: 1, task_count: 0
});
const detail = (id: string, messages = [message(id)]): ConversationDetail => ({ conversation_id: id,
  context_snapshot_ref: 'context', context_snapshot_hash: 'hash', audit_ref: 'audit', message_limit: 100,
  messages_has_more: false, next_before_message_id: null, messages });
const directoryConversation = (index: number): ConversationSummary => ({ conversation_id: `conv-${index}`,
  title: `会话${index}`, message_count: 1, created_at: '2026-10-01T00:00:00Z',
  updated_at: new Date(Date.UTC(2026, 9, 9) - index * 1000).toISOString() });
function directoryPage(items: readonly ConversationSummary[], before?: string, limit = 50): ConversationList {
  const cursor = before === undefined ? -1 : items.findIndex(item => item.conversation_id === before);
  if (before !== undefined && cursor === -1) throw Error('目录替身收到不存在的游标');
  const page = items.slice(cursor + 1, cursor + 1 + limit);
  const hasMore = cursor + 1 + limit < items.length;
  return { conversations: page, has_more: hasMore, limit,
    next_before_conversation_id: hasMore ? page.at(-1)?.conversation_id ?? null : null };
}
const createdConversation = (id: string): Awaited<ReturnType<BusinessWorkbenchApiClient['createConversation']>> => ({
  conversation_id: id, context_snapshot_ref: 'context', context_snapshot_hash: 'hash', audit_ref: 'audit'
});
const deletedConversation = (id: string): Awaited<ReturnType<BusinessWorkbenchApiClient['deleteConversation']>> => ({
  conversation_id: id, deleted: true, deleted_at: '2026-10-09T00:00:12Z'
});
const taskRecovery = { conversationId: 'A', key: `idem_task_${'d'.repeat(32)}`,
  interaction: { kind: 'answer_task' as const, task_ref: 'unmounted-task', round_number: 3,
    expected_revision: 7, question_step_ref: 'question-year' } };
const citations = (quote: string): ConversationCitations => ({ message_id: 'reply-A', citation_count: 1,
  citations: [{ citation_id: 'citation-A', source_ref: 'source-A', source_version_ref: 'version-A',
    source_label: '项目预算说明', locator: '第一段', quote }] });
const waitingTask = (id: string, updates: Partial<TaskSummary> = {}): TaskSummary => ({
  task_ref: id, conversation_id: 'A', goal: `任务${id}`, state: 'waiting_input', revision: 7,
  round_number: 3, model_calls: 1, tool_calls: 0, created_at: '2026-10-09T00:00:00Z',
  updated_at: '2026-10-09T00:00:12Z', reason_code: 'user_input', question: `请补充${id}的年份`,
  question_step_ref: `step-${id}`, ...updates
});
const progress = (task: TaskSummary, updates: Partial<TaskProgress> = {}): TaskProgress => ({
  task_ref: task.task_ref, conversation_id: task.conversation_id, goal: task.goal, state: task.state,
  revision: task.revision, round_number: task.round_number, model_calls: task.model_calls, tool_calls: task.tool_calls,
  created_at: task.created_at, updated_at: task.updated_at,
  requires_input: task.state === 'waiting_input' && task.reason_code === 'user_input',
  events_truncated: false, events: [], ...updates
});
const taskRound = (task: TaskSummary, updates: Partial<TaskRound> = {}): TaskRound => ({
  task_ref: task.task_ref, round_number: task.round_number, revision: task.revision, is_current: true,
  state: task.state, question: task.question ?? null, question_step_ref: task.question_step_ref ?? null,
  question_options: task.question_options ?? [],
  reason_code: task.reason_code ?? null,
  result: { task_ref: task.task_ref, state: task.state, outputs: [], limitations: [], citations: [] }, ...updates
});

function setup() {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  mockBroadcastChannels();
  const client = new BusinessWorkbenchApiClient();
  vi.spyOn(client, 'plugins').mockResolvedValue({ items: [] });
  vi.spyOn(client, 'mcpPreferences').mockResolvedValue({ plugin_ids: [] });
  const openTasks = vi.fn();
  vi.spyOn(client, 'listConversations').mockResolvedValue({ conversations: [
    { conversation_id: 'A', title: '会话甲', last_message_preview: '会话甲', message_count: 1 },
    { conversation_id: 'B', title: '会话乙', last_message_preview: '会话乙', message_count: 1 }
  ], has_more: false, limit: 50 });
  const read = vi.spyOn(client, 'readConversation').mockImplementation(async id => detail(id));
  const replay = vi.spyOn(client, 'messageFeedback').mockResolvedValue({ conversation_id: 'A', created_at: '2026-10-09T00:00:00Z', trace_id: null });
  const readCitations = vi.spyOn(client, 'citations').mockResolvedValue(citations('项目预算为120万元。'));
  const tasks = vi.spyOn(client, 'tasks').mockResolvedValue({ items: [] });
  const cardStatus = (id: string) => waitingTask(id, { state: 'completed', reason_code: null,
    question: null, question_step_ref: null });
  const readProgress = vi.spyOn(client, 'taskProgress').mockImplementation(async id => progress(cardStatus(id)));
  const readRound = vi.spyOn(client, 'taskRound').mockImplementation(async (id, roundNumber) =>
    taskRound(waitingTask(id, { round_number: roundNumber })));
  const bootstrap: BootstrapData = { display_timezone: 'Asia/Shanghai', status: 'ready',
    username: 'developer', csrf_header: 'X-Workbench-CSRF', csrf_token: 'test-csrf', knowledge_configured: false,
    knowledge_query_available: false, limited_reasons: [], capabilities: { catalog_ref: 'test', summary: '', items: [] },
    readiness: { status: 'ready', checks: [] } };
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host);
  const setKnowledge = vi.fn();
  const renderWithKnowledge = (knowledge: MessageKnowledge, id: string | null = 'A', runtime: BootstrapData = bootstrap) => act(async () => root.render(<ConversationPage client={client} bootstrap={runtime} visible requestedConversationId={id ?? undefined}
    knowledge={knowledge} setKnowledge={setKnowledge} openLibrary={vi.fn()}
    onOpenLogs={vi.fn()} openTasks={openTasks} example={null} />));
  const render = (id: string | null = 'A') => renderWithKnowledge({ mode: 'disabled' }, id);
  const click = (label: string) => act(async () => {
    const button = [...host.querySelectorAll<HTMLButtonElement>('button')]
      .find(item => item.textContent?.trim() === label || item.querySelector('strong')?.textContent === label
        || (label === '发送' && item.classList.contains('send-button')));
    expect(button).toBeTruthy(); button!.click();
  });
  return { client, bootstrap, read, replay, readCitations, tasks, readProgress, readRound,
    host, root, render, renderWithKnowledge, click, openTasks };
}
afterEach(() => { vi.useRealTimers(); vi.restoreAllMocks(); vi.unstubAllGlobals(); sessionStorage.clear(); document.body.replaceChildren(); });

async function authenticate(client: BusinessWorkbenchApiClient, username: string) {
  const previousFetch = globalThis.fetch;
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ account_ref: username, capabilities: ['view', 'import', 'build', 'review_evaluation', 'confirm_use', 'configure_space_use', 'activate', 'recycle_restore', 'permanent_delete', 'share_source'], authorization_revision: 1, organization_context_ref: 'org_fixture', department_ref: 'department_fixture', role: 'platform_admin' as const, username, csrf_header: 'X-Workbench-CSRF',
    csrf_token: 'test-csrf', expires_at: 1800000000, idle_expires_at: 1800000000 }), { status: 200 })));
  try { await client.session(); }
  finally { vi.stubGlobal('fetch', previousFetch); }
}

const submission = (status: NonNullable<ConversationDetail['submission']>['status'], userMessageId: string | null,
  assistantMessageId: string | null): NonNullable<ConversationDetail['submission']> => ({ status,
  accepted_at: '2026-10-11T00:00:00Z', user_message_id: userMessageId, assistant_message_id: assistantMessageId });

const originalUserMessage: ConversationMessage = { message_id: 'user-original', role: 'user', text: '原问题正文不得写入本地恢复元数据',
  finish_reason: 'task_handoff', citation_count: 0, task_count: 1, created_at: '2026-10-11T00:00:01Z', display: { cards: [] } };

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((complete, fail) => { resolve = complete; reject = fail; });
  return { promise, resolve, reject };
}
async function typeQuestion(host: HTMLElement, value: string) {
  await act(async () => {
    const input = host.querySelector<HTMLTextAreaElement>('textarea')!;
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(input, value);
    input.dispatchEvent(new Event('input', { bubbles: true }));
  });
}

const mcpService = (id: string) => ({ plugin_id: id, title: id, summary: '公开数据', category: 'business' as const,
  usage: 'model' as const, integration_kind: 'mcp' as const, configured: true, enabled: true,
  state: 'ready', configuration_applied: true, published_tool_count: 2 });
const mcpChoice = (host: HTMLElement, id: string, persistent = false) =>
  host.querySelector<HTMLInputElement>(`input[aria-label="${id}：${persistent ? '以后默认选用' : '本条使用'}"]`)!;
const openMcpSettings = (host: HTMLElement) => openTestPopover(host.querySelector('.composer-tools[aria-label="选择工具"]')!);

it('三个设置各自展开，未配置检索时保留文件库入口，空工具列表不解释偏好', async () => {
  const { client, host, root, render } = setup();
  vi.mocked(client.plugins).mockResolvedValue({ items: [] });
  try {
    await render(null);
    const panel = (name: string) => {
      const trigger = host.querySelector<HTMLButtonElement>(`button[aria-label="${name}"]`)!;
      const target = document.getElementById(trigger.getAttribute('popovertarget')!)!;
      expect(target.getAttribute('aria-label')).toBe(name);
      return target;
    };
    expect(panel('选择知识库').textContent).toContain('文件库');
    expect(panel('选择知识库').textContent).toContain('知识库未启用');
    const answer = panel('回答设置');
    expect(answer.querySelector('.model-profile-picker')).not.toBeNull();
    expect(answer.querySelector('.mcp-message-selection, .message-files')).toBeNull();
    expect(answer.textContent).not.toContain('默认模型由平台管理员设置');
    await openMcpSettings(host);
    const tools = panel('选择工具');
    expect(tools.textContent).toContain('暂无已批准的服务');
    expect(tools.textContent).toContain('需要外部数据时，请联系平台管理员');
    expect(tools.textContent).toContain('刷新服务状态');
    expect(tools.textContent).not.toContain('以后默认选用');
    expect(tools.querySelector('.help-trigger')).toBeNull();
  } finally { await act(async () => root.unmount()); }
});

it('空白首页读取个人默认，本条逐项覆盖和全不选只影响当次，成功与新会话恢复默认', async () => {
  const { client, host, root, render, click } = setup();
  vi.mocked(client.listConversations).mockResolvedValue({ conversations: [], has_more: false, limit: 50 });
  vi.mocked(client.plugins).mockResolvedValue({ items: [mcpService('alpha'), mcpService('beta')] });
  vi.mocked(client.mcpPreferences).mockResolvedValue({ plugin_ids: ['alpha'] });
  vi.spyOn(client, 'createConversation').mockResolvedValue(createdConversation('C'));
  const send = vi.spyOn(client, 'sendMessage').mockResolvedValue({ conversation_id: 'C', message_id: 'reply', finish_reason: 'completed' });
  try {
    await render(null);
    const history = host.querySelector('.conversation-list')!;
    expect(history.textContent).toContain('暂无对话');
    expect(history.querySelector('svg, img')).toBeNull();
    await openMcpSettings(host);
    expect(mcpChoice(host, 'alpha').checked).toBe(true);
    expect(mcpChoice(host, 'beta').checked).toBe(false);
    await typeQuestion(host, '第一条问题');
    await act(async () => { mcpChoice(host, 'alpha').click(); mcpChoice(host, 'beta').click(); });
    await click('发送');
    expect(send.mock.calls[0][7]).toEqual({ plugin_ids: ['beta'] });
    expect(mcpChoice(host, 'alpha').checked).toBe(true);
    expect(mcpChoice(host, 'beta').checked).toBe(false);
    await typeQuestion(host, '本条不查询外部数据'); await click('清空本条选择'); await click('发送');
    expect(send.mock.calls[1][7]).toEqual({ plugin_ids: [] });
    expect(mcpChoice(host, 'alpha').checked).toBe(true);
    await click('新建对话'); await openMcpSettings(host);
    expect(mcpChoice(host, 'alpha').checked).toBe(true);
    expect(mcpChoice(host, 'beta').checked).toBe(false);
  } finally { await act(async () => root.unmount()); }
});

it('逐服务默认保存失败可重试，当前草稿仅未覆盖的服务跟随默认和另一窗口变更', async () => {
  const { client, host, root, render, click } = setup();
  vi.mocked(client.plugins).mockResolvedValue({ items: [mcpService('alpha'), mcpService('beta')] });
  let defaults = ['alpha'];
  vi.mocked(client.mcpPreferences).mockImplementation(async () => ({ plugin_ids: [...defaults] }));
  const save = vi.spyOn(client, 'updateMcpPreference').mockRejectedValueOnce(new Error('暂时无法保存'))
    .mockImplementation(async (id, selected) => {
      defaults = selected ? [...new Set([...defaults, id])].sort() : defaults.filter(value => value !== id);
      return { plugin_ids: [...defaults] };
    });
  try {
    await render(); await openMcpSettings(host); await typeQuestion(host, '保留输入正文');
    await act(async () => mcpChoice(host, 'alpha').click());
    await act(async () => mcpChoice(host, 'beta', true).click());
    expect(host.textContent).toContain('保存失败');
    expect(host.querySelector<HTMLTextAreaElement>('textarea')!.value).toBe('保留输入正文');
    expect(mcpChoice(host, 'alpha').checked).toBe(false);
    expect(mcpChoice(host, 'beta').checked).toBe(false);
    vi.mocked(client.plugins).mockResolvedValue({ items: [mcpService('alpha')] });
    await click('刷新服务状态');
    expect(host.textContent).toContain('重试保存 beta');
    vi.mocked(client.plugins).mockResolvedValue({ items: [mcpService('alpha'), mcpService('beta')] });
    await click('刷新服务状态');
    await click('重试保存 beta');
    expect(save.mock.calls.map(([id, selected]) => [id, selected])).toEqual([['beta', true], ['beta', true]]);
    expect(mcpChoice(host, 'alpha').checked).toBe(false);
    expect(mcpChoice(host, 'beta').checked).toBe(true);
    defaults = ['alpha'];
    await act(async () => publishWorkbenchChange({ kind: 'mcp_preferences_changed', account: client.sessionAccount }));
    expect(mcpChoice(host, 'alpha').checked).toBe(false);
    expect(mcpChoice(host, 'beta').checked).toBe(false);
    expect(host.querySelector<HTMLTextAreaElement>('textarea')!.value).toBe('保留输入正文');
  } finally { await act(async () => root.unmount()); }
});

it('发送后默认变化不改变原集合或原键，未受理恢复后原样重发，下一条采用新默认', async () => {
  const { client, read, host, root, render, click } = setup();
  vi.mocked(client.plugins).mockResolvedValue({ items: [mcpService('alpha'), mcpService('beta')] });
  let defaults = ['alpha'];
  vi.mocked(client.mcpPreferences).mockImplementation(async () => ({ plugin_ids: [...defaults] }));
  const pending = deferred<Awaited<ReturnType<BusinessWorkbenchApiClient['sendMessage']>>>();
  const send = vi.spyOn(client, 'sendMessage').mockReturnValueOnce(pending.promise)
    .mockResolvedValue({ conversation_id: 'A', message_id: 'reply', finish_reason: 'completed' });
  try {
    await authenticate(client, 'alice'); await render(); await typeQuestion(host, '原问题');
    await click('发送');
    const key = send.mock.calls[0][2];
    defaults = ['beta'];
    await act(async () => publishWorkbenchChange({ kind: 'mcp_preferences_changed', account: client.sessionAccount }));
    expect(send.mock.calls[0][7]).toEqual({ plugin_ids: ['alpha'] });
    expect(readMessageSubmissionRecovery(client.sessionAccount!)?.mcp).toEqual({ plugin_ids: ['alpha'] });
    read.mockImplementation(async id => ({ ...detail(id), submission: submission('failed', null, null) }));
    await act(async () => pending.reject(new TypeError('连接中断')));
    await click('发送');
    expect(send.mock.calls[1][2]).toBe(key);
    expect(send.mock.calls[1][7]).toEqual({ plugin_ids: ['alpha'] });
    await typeQuestion(host, '下一条问题'); await click('发送');
    expect(send.mock.calls[2][7]).toEqual({ plugin_ids: ['beta'] });
  } finally { await act(async () => root.unmount()); }
});

it('中文输入法确认候选与 Shift+Enter 不提交，普通 Enter 只提交当前正文一次', async () => {
  const { client, host, root, render } = setup();
  const send = vi.spyOn(client, 'sendMessage').mockResolvedValue({ conversation_id: 'A', message_id: 'reply', finish_reason: 'completed' });
  try {
    await render(); await typeQuestion(host, '整理交接记录');
    const field = host.querySelector<HTMLTextAreaElement>('.composer-text')!;
    const enter = (options: KeyboardEventInit) => act(async () => {
      field.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true, ...options }));
    });
    await enter({ isComposing: true }); await enter({ shiftKey: true });
    expect(send).not.toHaveBeenCalled();
    expect(field.value).toBe('整理交接记录');
    await enter({});
    expect(send).toHaveBeenCalledTimes(1);
    expect(send.mock.calls[0].slice(0, 2)).toEqual(['A', '整理交接记录']);
  } finally { await act(async () => root.unmount()); }
});

it('默认服务失效时保留正文，可本条跳过；切换身份后采用新身份默认且不保留旧草稿', async () => {
  const { client, host, root, render, click } = setup();
  const offline = { ...mcpService('alpha'), state: 'disabled', enabled: false };
  vi.mocked(client.plugins).mockResolvedValue({ items: [offline, mcpService('beta')] });
  vi.mocked(client.mcpPreferences).mockImplementation(async () => ({
    plugin_ids: client.sessionIdentity?.account_ref === 'alice' ? ['alpha'] : ['beta']
  }));
  const send = vi.spyOn(client, 'sendMessage').mockResolvedValue({ conversation_id: 'A', message_id: 'reply', finish_reason: 'completed' });
  try {
    await authenticate(client, 'alice'); await render(); await typeQuestion(host, '保留原正文');
    expect(host.querySelector('.composer-issue')?.textContent).toContain('所选外部数据服务当前不可用');
    expect(host.querySelector('.composer-scope')?.textContent).toContain('默认服务');
    expect(host.querySelector<HTMLButtonElement>('.send-button')!.disabled).toBe(true);
    await act(async () => { host.querySelector('textarea')!.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true })); });
    expect(host.querySelector('.chat-domain > .error-banner')).toBeNull();
    await openMcpSettings(host);
    await click('发送'); expect(send).not.toHaveBeenCalled();
    expect(host.textContent).toContain('当前不可用');
    expect(host.querySelector<HTMLTextAreaElement>('textarea')!.value).toBe('保留原正文');
    await click('清空本条选择'); await click('发送');
    expect(send.mock.calls[0][7]).toEqual({ plugin_ids: [] });
    await typeQuestion(host, '旧身份草稿');
    await authenticate(client, 'bob'); await render();
    expect(host.querySelector<HTMLTextAreaElement>('textarea')!.value).toBe('');
    expect(mcpChoice(host, 'alpha').checked).toBe(false);
    expect(mcpChoice(host, 'beta').checked).toBe(true);
  } finally { await act(async () => root.unmount()); }
});

it('无个人默认时 MCP 草稿按会话隔离，未受理保留原选择和幂等键，成功后恢复未选择', async () => {
  const { client, read, host, root, render, click } = setup();
  vi.mocked(client.plugins).mockResolvedValue({ items: [{ plugin_id: 'public_reference', title: '资料查询', summary: '公开数据',
    category: 'business', usage: 'model', integration_kind: 'mcp', configured: true, enabled: true,
    state: 'ready', configuration_applied: true, published_tool_count: 10 }] });
  const send = vi.spyOn(client, 'sendMessage').mockRejectedValueOnce(
    new BusinessWorkbenchApiError('服务暂时不可用', 'TASK_MCP_SELECTION_UNAVAILABLE', '', 409)
  ).mockResolvedValue({ conversation_id: 'A', message_id: 'reply-new', finish_reason: 'completed' });
  const choice = () => host.querySelector<HTMLInputElement>('.mcp-message-selection input')!;
  try {
    await render(); await typeQuestion(host, '查询收入');
    await openMcpSettings(host);
    await act(async () => choice().click()); expect(choice().checked).toBe(true);
    await render('B'); expect(choice().checked).toBe(false);
    await render('A'); expect(choice().checked).toBe(true);
    read.mockImplementation(async id => ({ ...detail(id), submission: submission('failed', null, null) }));
    await click('发送');
    expect(choice().checked).toBe(true);
    expect(host.querySelector<HTMLTextAreaElement>('textarea')!.value).toBe('查询收入');
    expect(send.mock.calls[0][7]).toEqual({ plugin_ids: ['public_reference'] });
    await click('发送');
    expect(send.mock.calls[1][2]).toBe(send.mock.calls[0][2]);
    expect(send.mock.calls[1][7]).toEqual({ plugin_ids: ['public_reference'] });
    expect(choice().checked).toBe(false);
    await typeQuestion(host, '继续解释'); await click('发送');
    expect(send.mock.calls[2][7]).toEqual({ plugin_ids: [] });
  } finally { await act(async () => root.unmount()); }
});

it('已选择服务变为不可用时保留选择和正文；账号切换清除草稿', async () => {
  const { client, host, root, render, click } = setup();
  const item = { plugin_id: 'public_reference', title: '资料查询', summary: '公开数据', category: 'business' as const,
    usage: 'model' as const, integration_kind: 'mcp' as const, configured: true, enabled: true,
    state: 'ready', configuration_applied: true, published_tool_count: 10 };
  vi.mocked(client.plugins).mockResolvedValue({ items: [item] });
  const send = vi.spyOn(client, 'sendMessage');
  try {
    await authenticate(client, 'alice'); await render(); await typeQuestion(host, '保留此正文');
    await openMcpSettings(host);
    await act(async () => host.querySelector<HTMLInputElement>('.mcp-message-selection input')!.click());
    vi.mocked(client.plugins).mockResolvedValue({ items: [{ ...item, state: 'disabled', enabled: false }] });
    await click('刷新服务状态'); await click('发送');
    expect(send).not.toHaveBeenCalled();
    expect(host.querySelector<HTMLInputElement>('.mcp-message-selection input')!.checked).toBe(true);
    expect(host.querySelector<HTMLTextAreaElement>('textarea')!.value).toBe('保留此正文');
    await authenticate(client, 'bob'); await render();
    expect(host.querySelector<HTMLInputElement>('.mcp-message-selection input')!.checked).toBe(false);
    expect(host.querySelector<HTMLTextAreaElement>('textarea')!.value).toBe('');
  } finally { await act(async () => root.unmount()); }
});
async function notifyDataChanged() {
  await act(async () => {
    const channel = new BroadcastChannel('lyraflock-workbench-data'); channel.postMessage('changed'); channel.close();
  });
}

it('工具示例直接填入空白页，只填一次且不预建会话', async () => {
  const { client, bootstrap, host, root } = setup();
  vi.mocked(client.listConversations).mockResolvedValueOnce({ conversations: [], has_more: false, limit: 50 })
    .mockResolvedValue({ conversations: [{ conversation_id: 'C', title: '新会话', message_count: 0 }],
      has_more: false, limit: 50 });
  vi.spyOn(client, 'createConversation').mockResolvedValue(createdConversation('C'));
  mockDialogMethods();
  const setKnowledge = vi.fn();
  const draw = (example: { key: number; text: string } | null) => act(async () => root.render(
    <ConversationPage client={client} bootstrap={bootstrap} visible
      knowledge={{ mode: 'disabled' }} setKnowledge={setKnowledge} openLibrary={vi.fn()}
      onOpenLogs={vi.fn()} openTasks={vi.fn()} example={example} />
  ));
  try {
    await draw(null);
    await draw({ key: 1, text: '业务示例内容' });
    expect(host.querySelector<HTMLTextAreaElement>('textarea')?.value).toBe('业务示例内容');
    expect(client.createConversation).not.toHaveBeenCalled();
    await typeQuestion(host, '我自己编辑的问题');
    await draw({ key: 1, text: '业务示例内容' });
    expect(host.querySelector<HTMLTextAreaElement>('textarea')?.value).toBe('我自己编辑的问题');
    await draw({ key: 2, text: '第二个示例' });
    const dialog = host.querySelector<HTMLDialogElement>('dialog[aria-label="替换当前草稿"]')!;
    expect(dialog.open).toBe(true);
    await act(async () => { dialog.dispatchEvent(new Event('cancel', { cancelable: true })); });
    expect(host.querySelector<HTMLTextAreaElement>('textarea')?.value).toBe('我自己编辑的问题');
    await draw({ key: 3, text: '第三个示例' });
    await act(async () => host.querySelector<HTMLButtonElement>('dialog[open] .control--danger')!.click());
    expect(host.querySelector<HTMLTextAreaElement>('textarea')?.value).toBe('第三个示例');
    expect(client.createConversation).not.toHaveBeenCalled();
  } finally { await act(async () => root.unmount()); }
});

it.each(['success', 'failure'] as const)('空白输入期间初始目录迟到%s，不抢走输入和资料选择', async outcome => {
  const { client, bootstrap, read, host, root, click } = setup();
  const initial = deferred<ConversationList>();
  vi.mocked(client.listConversations).mockImplementationOnce(() => initial.promise).mockResolvedValue({
    conversations: [{ conversation_id: 'C', title: '新建会话', message_count: 0 }], has_more: false, limit: 50 });
  vi.spyOn(client, 'createConversation').mockResolvedValue(createdConversation('C'));
  const setKnowledge = vi.fn();
  try {
    await act(async () => root.render(<ConversationPage client={client} bootstrap={bootstrap} visible
      knowledge={{ mode: 'disabled' }} setKnowledge={setKnowledge} openLibrary={vi.fn()}
      onOpenLogs={vi.fn()} openTasks={vi.fn()} example={null} />));
    await click('新建对话'); await typeQuestion(host, '新建会话中的草稿'); setKnowledge.mockClear();
    await act(async () => outcome === 'success' ? initial.resolve({ conversations: [{
      conversation_id: 'A', title: '旧首项', message_count: 1 }], has_more: false, limit: 50 })
      : initial.reject(new BusinessWorkbenchApiError('失效的初始列表错误', 'INTERNAL_ERROR', '', 503)));
    expect(host.querySelector('.conversation-row.active')).toBeNull();
    expect(client.createConversation).not.toHaveBeenCalled();
    expect(host.querySelector<HTMLTextAreaElement>('textarea')?.value).toBe('新建会话中的草稿');
    expect(read.mock.calls.some(([id]) => id === 'A')).toBe(false);
    expect(setKnowledge).not.toHaveBeenCalled();
    expect(host.querySelector<HTMLTextAreaElement>('textarea')?.disabled).toBe(false);
  } finally { await act(async () => root.unmount()); }
});

it.each([false, true])('目录尚未完成时空白页可首发，重复 Enter 和按钮只创建一次；已有目录=%s', async hasHistory => {
  const { client, read, tasks, host, root, render, click } = setup();
  const directory = deferred<ConversationList>();
  vi.mocked(client.listConversations).mockReturnValueOnce(directory.promise);
  const creating = deferred<Awaited<ReturnType<BusinessWorkbenchApiClient['createConversation']>>>();
  const create = vi.spyOn(client, 'createConversation').mockReturnValue(creating.promise);
  const send = vi.spyOn(client, 'sendMessage').mockResolvedValue({ conversation_id: 'C', message_id: 'sent', finish_reason: 'completed' });
  try {
    await render(null);
    expect(host.querySelector<HTMLTextAreaElement>('textarea')?.disabled).toBe(false);
    expect(read).not.toHaveBeenCalled(); expect(tasks).not.toHaveBeenCalled();
    await typeQuestion(host, '直接输入第一问');
    await act(async () => {
      const input = host.querySelector('textarea')!;
      for (let i = 0; i < 3; i++) input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
      host.querySelector<HTMLButtonElement>('.send-button')!.click();
    });
    expect(create).toHaveBeenCalledOnce(); expect(send).not.toHaveBeenCalled();
    await act(async () => directory.resolve({ conversations: hasHistory ? [directoryConversation(1)] : [], has_more: false, limit: 50 }));
    expect(host.querySelector('.conversation-row.active')).toBeNull();
    await act(async () => creating.resolve(createdConversation('C')));
    expect(send).toHaveBeenCalledOnce();
    expect(send.mock.calls[0].slice(0, 2)).toEqual(['C', '直接输入第一问']);
    await typeQuestion(host, '同一会话继续问'); await click('发送');
    expect(create).toHaveBeenCalledOnce(); expect(send).toHaveBeenCalledTimes(2);
    expect(send.mock.calls[1][0]).toBe('C');
  } finally { await act(async () => root.unmount()); }
});

it.each([new TypeError('连接中断'), new BusinessWorkbenchApiError('服务暂不可用', 'SERVICE_NOT_READY', '', 503)])(
  '创建失败保留输入且不自动重试：%s', async reason => {
  vi.useFakeTimers();
  const { client, host, root, render, click } = setup();
  const create = vi.spyOn(client, 'createConversation').mockRejectedValue(reason);
  const send = vi.spyOn(client, 'sendMessage');
  try {
    await render(null); await typeQuestion(host, '不能丢失的问题'); await click('发送');
    expect(host.querySelector<HTMLTextAreaElement>('textarea')?.value).toBe('不能丢失的问题');
    expect(host.textContent).toContain('输入已保留，可重试'); expect(send).not.toHaveBeenCalled();
    await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
    expect(create).toHaveBeenCalledOnce();
    await click('发送'); expect(create).toHaveBeenCalledTimes(2);
  } finally { await act(async () => root.unmount()); }
});

it('首发已创建但消息未受理时保留输入，再发沿原会话和消息身份恢复', async () => {
  const { client, read, host, root, render, click } = setup();
  const create = vi.spyOn(client, 'createConversation').mockResolvedValue(createdConversation('C'));
  const send = vi.spyOn(client, 'sendMessage').mockRejectedValueOnce(new TypeError('回包中断'))
    .mockResolvedValue({ conversation_id: 'C', message_id: 'sent', finish_reason: 'completed' });
  read.mockImplementation(async id => ({ ...detail(id, []), submission: submission('failed', null, null) }));
  try {
    await render(null); await typeQuestion(host, '首次发送的问题'); await click('发送');
    expect(host.querySelector<HTMLTextAreaElement>('textarea')?.value).toBe('首次发送的问题');
    await click('发送');
    expect(create).toHaveBeenCalledOnce(); expect(send).toHaveBeenCalledTimes(2);
    expect(send.mock.calls[1]).toEqual(send.mock.calls[0]);
  } finally { await act(async () => root.unmount()); }
});

it('独立重试指向技术暂停，其他文字按所见轮次补充原任务', async () => {
  const { client, read, readProgress, host, root, render, click } = setup();
  await authenticate(client, 'operator');
  const paused = waitingTask('task-paused', { question: null, question_step_ref: null,
    reason_code: 'repeated_invalid_output' });
  read.mockResolvedValue({ ...detail('A', []), task_control: { version: 'seen-version',
    current_task: { ...paused, mcp: paused.mcp ?? undefined, actions: ['stop', 'retry', 'amend'] } } });
  readProgress.mockResolvedValue(progress(paused, { reason_code: paused.reason_code }));
  const control = vi.spyOn(client, 'controlTask').mockResolvedValue({ task_ref: paused.task_ref,
    previous_round_number: 3, accepted_round_number: 4, accepted_revision: 8 });
  const send = vi.spyOn(client, 'sendMessage').mockResolvedValue({ conversation_id: 'A', message_id: 'new-goal', finish_reason: 'task_handoff' });
  try {
    await render(); await typeQuestion(host, '重试'); await click('发送');
    expect(send).not.toHaveBeenCalled(); expect(host.textContent).toContain('任务task-paused');
    await click('重试此任务');
    expect(control).toHaveBeenCalledWith(paused.task_ref, 'continue', {
      expected_revision: 7, round_number: 3, idempotency_key_ref: expect.any(String)
    }, expect.any(AbortSignal));
    await typeQuestion(host, '重试是什么意思'); await click('发送');
    expect(send.mock.calls[0][1]).toBe('重试是什么意思');
    expect(send.mock.calls[0][4]).toEqual({ kind: 'amend_task', task_ref: paused.task_ref, round_number: 3 });
  } finally { await act(async () => root.unmount()); }
});

it('只在原消息展示和编辑追问，另问与返回分别保留草稿并绑定各自目标', async () => {
  const { client, read, readProgress, readRound, host, root, render, click } = setup();
  await authenticate(client, 'operator');
  vi.stubGlobal('IntersectionObserver', undefined);
  const waiting = waitingTask('task-question', { question: '请补充以下信息。\n\n1. **业务场景**\n2. **目标用户**' });
  const original = { ...message('A'), citation_count: 0, task_count: 1,
    display: { cards: [{ card_ref: 'question-card', title: '', text: '', task_ref: waiting.task_ref, task_round_number: waiting.round_number }] } };
  read.mockResolvedValue({ ...detail('A', [original]), submission: submission('failed', null, null), task_control: { version: 'question-version',
    current_task: { ...waiting, mcp: waiting.mcp ?? undefined, actions: ['stop', 'answer'] } } });
  readProgress.mockResolvedValue(progress(waiting, { reason_code: 'user_input', latest_message_id: original.message_id }));
  readRound.mockResolvedValue(taskRound(waiting));
  const send = vi.spyOn(client, 'sendMessage')
    .mockRejectedValueOnce(new BusinessWorkbenchApiError('当前提交未受理', 'TASK_CONFLICT', '', 409))
    .mockResolvedValue({ conversation_id: 'A', message_id: 'answer', finish_reason: 'task_handoff' });
  try {
    await render();
    expect(host.querySelector('.chat-composer')?.closest('[hidden]')).not.toBeNull();
    expect(host.querySelectorAll('.question-card')).toHaveLength(1);
    expect(host.querySelectorAll('.task-message .question-card ol li strong')).toHaveLength(2);
    expect(host.querySelector('.chat-composer-region')?.textContent).not.toContain('业务场景');
    expect(host.querySelectorAll('textarea:not([hidden] textarea)')).toHaveLength(1);
    expect([...host.querySelectorAll('button')].filter(button => button.textContent === '结束此任务')).toHaveLength(1);
    await typeQuestion(host, '补答原任务的草稿');
    await click('稍后回答');
    await click('查看追问');
    expect(document.activeElement).toBe(host.querySelector('.question-card-heading'));
    expect(host.querySelector('.question-reply textarea')?.getAttribute('aria-label')).toBe('填写回答');
    await click('结束当前任务并另问');
    const input = host.querySelector<HTMLTextAreaElement>('.composer-text')!;
    expect(document.activeElement).toBe(input);
    expect(host.querySelector('.question-reply')).toBeNull();
    await typeQuestion(host, '另一项明确目标');
    await click('发送');
    expect(send.mock.calls[0][4]).toEqual({ kind: 'new_task', expected_control_version: 'question-version', selected_task_ref: waiting.task_ref });
    await click('返回追问');
    expect(host.querySelector<HTMLTextAreaElement>('.question-reply textarea')?.value).toBe('补答原任务的草稿');
    expect(input.value).toBe('另一项明确目标');
    await click('确认并继续');
    expect(send).toHaveBeenCalledTimes(2);
    expect(send.mock.calls[1][4]).toMatchObject({ kind: 'answer_task', task_ref: waiting.task_ref,
      round_number: waiting.round_number, question_step_ref: waiting.question_step_ref, expected_revision: waiting.revision,
      answer: { selected_option_id: null, text: '补答原任务的草稿' } });
  } finally { await act(async () => root.unmount()); }
});

it.each([false, true])('分析中发送保留原任务，只有主动另问才替换，另问=%s', async replace => {
  const { client, read, host, root, render, click } = setup();
  await authenticate(client, 'operator');
  const running = waitingTask('task-active', { state: 'running', question: null, question_step_ref: null, reason_code: null });
  read.mockResolvedValue({ ...detail('A', []), task_control: { version: 'active-version',
    current_task: { ...running, mcp: running.mcp ?? undefined, actions: ['stop', 'amend'] } } });
  const send = vi.spyOn(client, 'sendMessage').mockResolvedValue({ conversation_id: 'A', message_id: 'received',
    finish_reason: 'task_handoff' });
  const stop = vi.spyOn(client, 'controlTask');
  try {
    await render(); await typeQuestion(host, '金额统一用亿元');
    if (replace) await click('结束当前任务并另问');
    expect(send).not.toHaveBeenCalled();
    await click('发送');
    expect(send).toHaveBeenCalledTimes(1);
    expect(send.mock.calls[0][1]).toBe('金额统一用亿元');
    expect(send.mock.calls[0][4]).toEqual(replace
      ? { kind: 'new_task', expected_control_version: 'active-version', selected_task_ref: running.task_ref }
      : { kind: 'amend_task', task_ref: running.task_ref, round_number: running.round_number });
    expect(stop).not.toHaveBeenCalled();
  } finally { await act(async () => root.unmount()); }
});

it('运行中的任务状态和停止入口只在原消息中出现', async () => {
  const { client, read, readProgress, host, root, render, click } = setup();
  vi.stubGlobal('IntersectionObserver', undefined);
  vi.spyOn(client, 'taskAnswerStream').mockImplementation(() => new Promise(() => {}));
  const running = waitingTask('task-running', { state: 'running', reason_code: null, question: null, question_step_ref: null });
  const original = { ...message('A'), citation_count: 0, task_count: 1,
    display: { cards: [{ card_ref: 'running-card', title: '', text: '', task_ref: running.task_ref, task_round_number: running.round_number }] } };
  read.mockResolvedValue({ ...detail('A', [original]), task_control: { version: 'running-version',
    current_task: { ...running, mcp: running.mcp ?? undefined, actions: ['stop', 'amend'] } } });
  readProgress.mockResolvedValue(progress(running, { latest_message_id: original.message_id }));
  const control = vi.spyOn(client, 'controlTask').mockResolvedValue({ task_ref: running.task_ref,
    previous_round_number: running.round_number, accepted_round_number: running.round_number,
    accepted_revision: running.revision + 1 });
  try {
    await render();
    expect(host.querySelector('.task-message .task-progress')?.textContent).toBe('第 3 轮 · 正在执行');
    expect(host.querySelector('.conversation-task-notices')?.childElementCount).toBe(0);
    const stop = [...host.querySelectorAll('button')].filter(button => button.textContent === '停止任务');
    expect(stop).toHaveLength(1);
    expect(stop[0].closest('.task-message')).not.toBeNull();
    expect(host.querySelector('.chat-composer-region')?.textContent).toContain(running.goal);
    await click('停止任务');
    expect(control).toHaveBeenCalledExactlyOnceWith(running.task_ref, 'cancel', { expected_revision: running.revision }, expect.any(AbortSignal));
  } finally { await act(async () => root.unmount()); }
});

it('原消息不在当前消息窗口时可以打开对应轮次的追问', async () => {
  const { read, readProgress, host, root, render, click, openTasks } = setup();
  const waiting = waitingTask('task-question');
  read.mockResolvedValue({ ...detail('A', []), task_control: { version: 'question-version',
    current_task: { ...waiting, mcp: waiting.mcp ?? undefined, actions: ['stop', 'answer'] } } });
  readProgress.mockResolvedValue(progress(waiting));
  try {
    await render();
    expect(host.querySelector('.question-card')).toBeNull();
    await click('查看追问');
    expect(openTasks).toHaveBeenCalledExactlyOnceWith(waiting.task_ref, waiting.round_number);
  } finally { await act(async () => root.unmount()); }
});

const modelCatalog: NonNullable<BootstrapData['model_profiles']> = { available: true, model_ref: 'qwen', revision: 1, default_mode: 'medium' as const, profiles: [
  { enabled: true, generation: { mode: 'medium' as const, max_output_tokens: 24576, timeout_seconds: 300, temperature: 1, top_p: 0.95, presence_penalty: 0,
    top_k: 20, min_p: 0, repetition_penalty: 1, frequency_penalty: 0, seed: 0, preserve_thinking: true } },
  { enabled: true, generation: { mode: 'low' as const, max_output_tokens: 16384, timeout_seconds: 240, temperature: 1, top_p: 0.95, presence_penalty: 0,
    top_k: 20, min_p: 0, repetition_penalty: 1, frequency_penalty: 0, seed: 0, preserve_thinking: true } }
] };

it('档位读取失败时收起面板仍显示调整入口，刷新前按钮与 Enter 都不能提交', async () => {
  const { client, bootstrap, host, root, render, click } = setup();
  bootstrap.model_profiles = modelCatalog;
  vi.spyOn(client, 'modelProfiles').mockRejectedValueOnce(new Error('读取目录失败')).mockResolvedValue(modelCatalog);
  const send = vi.spyOn(client, 'sendMessage').mockResolvedValue({ conversation_id: 'A', message_id: 'sent', finish_reason: 'completed' });
  try {
    await render(); await typeQuestion(host, '保留输入内容'); await click('刷新档位');
    expect(host.querySelector('.composer-issue')?.textContent).toContain('思考档位读取失败');
    expect(host.querySelector('.composer-issue button')?.getAttribute('popovertarget'))
      .toBe(host.querySelector('.composer-tools[aria-label="回答设置"]')?.id);
    expect(host.querySelector<HTMLButtonElement>('.send-button')!.disabled).toBe(true);
    await click('发送');
    await act(async () => { host.querySelector('textarea')!.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true })); });
    expect(send).not.toHaveBeenCalled();
    await click('刷新档位');
    expect(host.querySelector('.composer-issue')).toBeNull();
    await click('发送'); expect(send.mock.calls[0][1]).toBe('保留输入内容');
  } finally { await act(async () => root.unmount()); }
});

it.each(['retained', 'disabled', 'unmanaged'] as const)(
  '未受理冲突后刷新目录（%s）保留显式档位；不可用时须重新选择再发送', async availability => {
  const { client, bootstrap, read, host, root, render, click } = setup();
  const catalog = modelCatalog;
  bootstrap.model_profiles = catalog;
  vi.spyOn(client, 'modelProfiles').mockResolvedValue(availability === 'unmanaged' ? { available: false }
    : { ...catalog, revision: 2, profiles: availability === 'disabled' ? catalog.profiles?.slice(0, 1) : catalog.profiles });
  const send = vi.spyOn(client, 'sendMessage')
    .mockRejectedValueOnce(new BusinessWorkbenchApiError('请刷新模型档位', 'MODEL_CONFIGURATION_CONFLICT', '', 409))
    .mockResolvedValue({ conversation_id: 'A', message_id: 'sent', finish_reason: 'completed' });
  read.mockImplementation(async id => ({ ...detail(id, []), submission: submission('failed', null, null) }));
  try {
    await render(); await typeQuestion(host, '正文应保留');
    await act(async () => {
      const select = host.querySelector<HTMLSelectElement>('[aria-label="新任务思考档位"]')!;
      select.value = 'low'; select.dispatchEvent(new Event('change', { bubbles: true }));
    });
    await click('发送');
    expect(send.mock.calls[0][6]).toEqual({ model_ref: 'qwen', mode: 'low', revision: 1 });
    expect(host.querySelector<HTMLTextAreaElement>('textarea')!.value).toBe('正文应保留');
    await click('刷新档位');
    const select = host.querySelector<HTMLSelectElement>('[aria-label="新任务思考档位"]')!;
    expect(select.value).toBe(availability === 'retained' ? 'low' : 'unavailable');
    if (availability !== 'retained') {
      expect(host.textContent).toContain('所选思考档位 轻量 当前不可用');
      expect(host.querySelector<HTMLButtonElement>('.send-button')!.disabled).toBe(true);
      await click('发送');
      await act(async () => host.querySelector<HTMLTextAreaElement>('textarea')!
        .dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true })));
      expect(send).toHaveBeenCalledOnce();
      await act(async () => {
        select.value = availability === 'disabled' ? 'medium' : '';
        select.dispatchEvent(new Event('change', { bubbles: true }));
      });
      expect(host.querySelector('.composer-issue')).toBeNull();
      expect(host.querySelector<HTMLButtonElement>('.send-button')!.disabled).toBe(false);
      expect(host.textContent).not.toContain('当前不可用，请在设置中重新选择');
    }
    await click('发送');
    expect(send.mock.calls[1][1]).toBe('正文应保留');
    expect(send.mock.calls[1][6]).toEqual(availability === 'unmanaged' ? undefined
      : { model_ref: 'qwen', mode: availability === 'retained' ? 'low' : 'medium', revision: 2 });
    expect(send.mock.calls[1][2]).not.toBe(send.mock.calls[0][2]);
  } finally { await act(async () => root.unmount()); }
});

it.each(['not_configured', 'not_selected', 'text'] as const)('成员按实际聊天能力获得帮助：%s', async chat => {
  const { bootstrap, host, root, render } = setup();
  bootstrap.model_profiles = { available: false, chat };
  try {
    await render();
    const hint = host.querySelector('.composer-issue, .composer-notice');
    expect(hint?.textContent).toContain(chat === 'text' ? '可粘贴文字提问'
      : chat === 'not_selected' ? '请联系平台管理员选择默认模型' : '请联系部署管理员接入文本服务');
    expect(hint?.querySelector('button')).toBeNull();
    expect(host.querySelector<HTMLTextAreaElement>('textarea')?.disabled).toBe(false);
  } finally { await act(async () => root.unmount()); }
});

it.each(['success', 'failure'] as const)('初始化刷新替换模型目录后，旧档位请求的%s不能覆盖新修订或保留忙状态', async outcome => {
  const { client, bootstrap, host, root, render, renderWithKnowledge, click } = setup();
  bootstrap.model_profiles = modelCatalog;
  const pending = deferred<NonNullable<BootstrapData['model_profiles']>>();
  vi.spyOn(client, 'modelProfiles').mockReturnValue(pending.promise);
  try {
    await render();
    await act(async () => {
      const select = host.querySelector<HTMLSelectElement>('[aria-label="新任务思考档位"]')!;
      select.value = 'low'; select.dispatchEvent(new Event('change', { bubbles: true }));
    });
    await click('刷新档位');
    await renderWithKnowledge({ mode: 'disabled' }, 'A', { ...bootstrap,
      model_profiles: { ...modelCatalog, revision: 2 } });
    expect(host.querySelector<HTMLSelectElement>('[aria-label="新任务思考档位"]')!.disabled).toBe(false);
    expect(host.querySelector<HTMLSelectElement>('[aria-label="新任务思考档位"]')!.value).toBe('low');
    await act(async () => outcome === 'success' ? pending.resolve(modelCatalog) : pending.reject(new Error('过期档位读取失败')));
    expect(host.textContent).not.toContain('过期档位读取失败');
    const settings = host.querySelector<HTMLElement>('.composer-tools[aria-label="回答设置"]')!;
    const help = settings.querySelector<HTMLButtonElement>('[aria-label="思考档位说明"]')!;
    expect(settings.textContent).not.toContain('配置修订');
    await act(async () => help.click());
    const note = settings.querySelector('[role="note"]')!;
    expect(note.textContent).toContain('配置修订 2');
    expect(note.textContent).not.toContain('配置修订 1');
    await act(async () => help.click());
    expect(settings.querySelector('[role="note"]')).toBeNull();
  } finally { await act(async () => root.unmount()); }
});

it.each([['response', 2], ['reconciliation', 2], ['reconciliation', 1]] as const)(
  '经%s确认未受理后，按配置修订%s核对再次发送的请求身份', async (confirmation, revision) => {
  vi.useFakeTimers();
  const { client, bootstrap, read, host, root, render, renderWithKnowledge, click } = setup();
  await authenticate(client, 'model-recovery');
  bootstrap.model_profiles = modelCatalog;
  let notAdmitted = confirmation === 'response';
  const pending = deferred<Awaited<ReturnType<BusinessWorkbenchApiClient['sendMessage']>>>();
  const send = vi.spyOn(client, 'sendMessage').mockReturnValueOnce(pending.promise)
    .mockResolvedValue({ conversation_id: 'A', message_id: 'sent', finish_reason: 'completed' });
  read.mockImplementation(async id => ({ ...detail(id, []), submission: submission(notAdmitted ? 'failed' : 'unknown', null, null) }));
  try {
    await render(); await typeQuestion(host, '配置变化时保留正文'); await click('发送');
    await renderWithKnowledge({ mode: 'disabled' }, 'A', { ...bootstrap,
      model_profiles: { ...modelCatalog, revision } });
    await act(async () => pending.reject(new BusinessWorkbenchApiError('请刷新模型档位', 'MODEL_CONFIGURATION_CONFLICT', '', 409)));
    if (confirmation === 'reconciliation') {
      notAdmitted = true;
      await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });
    }
    expect(host.querySelector<HTMLTextAreaElement>('textarea')!.value).toBe('配置变化时保留正文');
    await click('发送');
    expect(send.mock.calls[1][6]).toEqual({ model_ref: 'qwen', mode: 'medium', revision });
    expect(send.mock.calls[1][2] === send.mock.calls[0][2]).toBe(revision === 1);
  } finally { await act(async () => root.unmount()); }
});

it('首发创建期间改选历史会话，迟到回执只提交原问题且不抢占编辑区', async () => {
  const { client, read, host, root, render, click } = setup();
  const creating = deferred<Awaited<ReturnType<BusinessWorkbenchApiClient['createConversation']>>>();
  vi.spyOn(client, 'createConversation').mockReturnValue(creating.promise);
  const send = vi.spyOn(client, 'sendMessage').mockResolvedValue({ conversation_id: 'C', message_id: 'sent', finish_reason: 'completed' });
  try {
    await render('B'); await typeQuestion(host, '乙会话保留的输入');
    await click('新建对话'); await typeQuestion(host, '新问题'); await click('发送'); await click('会话乙');
    await act(async () => creating.resolve(createdConversation('C')));
    expect(send.mock.calls[0].slice(0, 2)).toEqual(['C', '新问题']);
    expect(host.querySelector('.conversation-row.active strong')?.textContent).toBe('会话乙');
    expect(host.querySelector<HTMLTextAreaElement>('textarea')?.value).toBe('乙会话保留的输入');
    expect(read.mock.calls.some(([id]) => id === 'C')).toBe(false);
  } finally { await act(async () => root.unmount()); }
});

it('删除回执移除会话并释放操作，慢刷新不能抢占用户的新选择', async () => {
  const { client, read, host, root, render, click } = setup();
  await authenticate(client, 'alice');
  const otherConversation = { ...taskRecovery, conversationId: 'B',
    interaction: { ...taskRecovery.interaction, task_ref: 'other-task' } };
  // 硬刷新后未挂载任务页，聊天的已核删除仍清理对应任务恢复身份。
  expect(saveTaskInputRecovery('alice:1', 'unmounted-task', taskRecovery)).toBe(true);
  expect(saveTaskInputRecovery('alice:1', 'other-task', otherConversation)).toBe(true);
  expect(saveTaskInputRecovery('bob:1', 'unmounted-task', taskRecovery)).toBe(true);
  const reload = deferred<ConversationList>();
  vi.spyOn(client, 'deleteConversation').mockResolvedValue(deletedConversation('A'));
  try {
    await render(); vi.mocked(client.listConversations).mockImplementationOnce(() => reload.promise);
    await act(async () => host.querySelector<HTMLButtonElement>('.conversation-row.active .delete-button')!.click());
    expect(readTaskInputRecovery('alice:1', 'unmounted-task')).toBeNull();
    expect(readTaskInputRecovery('alice:1', 'other-task')).toEqual(otherConversation);
    expect(readTaskInputRecovery('bob:1', 'unmounted-task')).toEqual(taskRecovery);
    expect(host.querySelectorAll('.conversation-row')).toHaveLength(1);
    expect(host.querySelector('.conversation-copy strong')?.textContent).toBe('会话乙');
    expect([...host.querySelectorAll<HTMLButtonElement>('.new-chat-button, .conversation-item, .delete-button')]
      .every(button => !button.disabled)).toBe(true);
    await click('会话乙');
    await act(async () => reload.resolve({ conversations: [{ conversation_id: 'C', title: '最新目录', message_count: 0 }],
      has_more: false, limit: 50 }));
    expect(read.mock.calls.some(([id]) => id === 'B')).toBe(true);
    expect(read.mock.calls.some(([id]) => id === 'C')).toBe(false);
  } finally { await act(async () => root.unmount()); }
});

it('同账户任务变化更新对话，无关会话只更新目录', async () => {
  const { client, host, root, render, read, tasks, readRound } = setup();
  const notify = (account: string | null, conversationId: string) => act(async () => {
    const sender = new BroadcastChannel('lyraflock-workbench-task-list');
    sender.postMessage({ kind: 'tasks_changed', account, conversationId }); sender.close();
  });
  try {
    await render();
    const list = vi.mocked(client.listConversations);
    await notify('another-account', 'A');
    expect(list).toHaveBeenCalledTimes(1); expect(read).toHaveBeenCalledTimes(1);
    await notify(null, 'B');
    expect(list).toHaveBeenCalledTimes(2); expect(read).toHaveBeenCalledTimes(1);
    expect(tasks).not.toHaveBeenCalled();
    const waiting = waitingTask('external-task');
    tasks.mockResolvedValue({ items: [waiting] });
    readRound.mockResolvedValue(taskRound(waiting));
    read.mockResolvedValue(detail('A', [{ ...message('A'), text: '另一标签提交后的新回答' }]));
    await notify(null, 'A');
    expect(list).toHaveBeenCalledTimes(3); expect(read).toHaveBeenCalledTimes(2);
    expect(read.mock.calls.at(-1)?.[3]?.aborted).toBe(false);
    expect(host.querySelector('.messages')?.textContent).toContain('另一标签提交后的新回答');
    expect(tasks).not.toHaveBeenCalled();
    expect(host.querySelector('[aria-label="本次输入目标"]')).toBeNull();
  } finally { await act(async () => root.unmount()); }
});

it('历史消息异步读取引用后，关闭核对返回实际点击的第二处脚注', async () => {
  const { read, readCitations, host, root, render } = setup();
  read.mockResolvedValue(detail('A', [{ ...message('A'), text: '第一次引用[^1]。再次引用[^1]。' }]));
  const pending = deferred<ConversationCitations>(); readCitations.mockReturnValueOnce(pending.promise);
  try {
    await render();
    const entries = host.querySelectorAll<HTMLAnchorElement>('.messages a[href="#citation-1"]');
    expect(entries).toHaveLength(2);
    await act(async () => entries[1].click());
    expect(readCitations).toHaveBeenCalledTimes(1);
    await act(async () => pending.resolve(citations('项目预算为120万元。')));
    const list = host.querySelector<HTMLDetailsElement>('.messages .citation-list')!;
    expect(list.open).toBe(true);
    await act(async () => [...list.querySelectorAll('button')].find(button => button.textContent === '关闭引用核对')!.click());
    expect(document.activeElement).toBe(entries[1]);
    expect(list.open).toBe(false);
  } finally { await act(async () => root.unmount()); }
});

it.each([401, 403, 404, 503])('普通任务通知刷新遇到 %i 时只在明确失权后撤下历史和引用', async status => {
  const { read, host, root, render, click } = setup();
  try {
    await render(); await click('查看 1 处引用');
    const messages = host.querySelector('.messages');
    expect(messages?.textContent).toContain('会话A的回答');
    expect(messages?.textContent).toContain('项目预算为120万元。');
    read.mockRejectedValueOnce(new BusinessWorkbenchApiError('会话刷新失败，请重试。', 'READ_FAILED', '', status));
    await act(async () => {
      const sender = new BroadcastChannel('lyraflock-workbench-task-list');
      sender.postMessage({ kind: 'tasks_changed', account: null, conversationId: 'A' }); sender.close();
    });
    expect(host.textContent).toContain('会话刷新失败，请重试。');
    for (const content of ['会话A的回答', '项目预算为120万元。']) {
      expect(host.querySelector('.messages')?.textContent?.includes(content) ?? false).toBe(status === 503);
    }
    if (status === 503) expect(host.querySelector('.messages')).toBe(messages);
  } finally { await act(async () => root.unmount()); }
});

it('其他同账户标签删除原对话后撤下旧正文，迟到详情不能覆盖备用会话', async () => {
  const { client, read, host, root, render } = setup();
  await authenticate(client, 'alice');
  expect(saveTaskInputRecovery('alice:1', 'unmounted-task', taskRecovery)).toBe(true);
  let deleted = false;
  const conversations = [{ conversation_id: 'A', title: '会话甲', message_count: 1 },
    { conversation_id: 'B', title: '会话乙', message_count: 1 }];
  vi.mocked(client.listConversations).mockImplementation(async () => ({
    conversations: deleted ? conversations.slice(1) : conversations, has_more: false, limit: 50
  }));
  const stale = deferred<ConversationDetail>();
  try {
    read.mockImplementation(async id => {
      if (deleted && id === 'A') throw new BusinessWorkbenchApiError('对话已删除', 'CONVERSATION_NOT_FOUND', '', 404);
      return detail(id);
    });
    await render();
    expect(host.textContent).toContain('会话A的回答');
    read.mockImplementationOnce(() => stale.promise);
    await notifyDataChanged();
    const signal = read.mock.calls.at(-1)?.[3];
    deleted = true;
    await act(async () => {
      const channel = new BroadcastChannel('lyraflock-workbench-task-list');
      channel.postMessage({ kind: 'conversation_deleted', account: 'alice:1', conversationId: 'A' });
      channel.close();
    });
    expect(signal?.aborted).toBe(true);
    expect(readTaskInputRecovery('alice:1', 'unmounted-task')).toBeNull();
    expect(host.textContent).not.toContain('会话A的回答');
    expect(host.querySelector('.conversation-copy strong')?.textContent).toBe('会话乙');
    await act(async () => stale.resolve(detail('A', [{ ...message('A'), text: '不能复活的旧正文' }])));
    expect(host.textContent).not.toContain('不能复活的旧正文');
  } finally { await act(async () => root.unmount()); }
});

it('被删除的未选中会话清除原提交恢复引用，不再阻塞另一条会话', async () => {
  const { client, bootstrap, host, root, render, read } = setup();
  await authenticate(client, 'alice');
  const original = { account: 'alice:1', conversationId: 'A',
    key: `idem_business_workbench_${'a'.repeat(32)}`,
    knowledge: { mode: 'disabled' as const }, interaction: { kind: 'new_task' as const } };
  expect(saveMessageSubmissionRecovery('alice:1', original)).toBe(true);
  vi.mocked(client.listConversations).mockResolvedValue({
    conversations: [{ conversation_id: 'B', title: '可继续的会话', message_count: 1 }],
    has_more: false, limit: 50
  });
  read.mockImplementation(async id => {
    if (id === 'A') throw new BusinessWorkbenchApiError('原会话不存在', 'CONVERSATION_NOT_FOUND', '', 404);
    return detail(id);
  });
  try {
    await act(async () => root.render(<ConversationPage client={client} requestedConversationId="A" bootstrap={bootstrap} visible={false}
      knowledge={{ mode: 'disabled' }} setKnowledge={vi.fn()} openLibrary={vi.fn()}
      onOpenLogs={vi.fn()} openTasks={vi.fn()} example={null} />));
    expect(readMessageSubmissionRecovery('alice:1')?.conversationId).toBe('A');
    await act(async () => {
      const sender = new BroadcastChannel('lyraflock-workbench-task-list');
      sender.postMessage({ kind: 'conversation_deleted', account: 'alice:1', conversationId: 'A' });
      sender.close();
    });
    expect(readMessageSubmissionRecovery('alice:1')).toBeNull();
    await render();
    expect(host.querySelector('.conversation-copy strong')?.textContent).toBe('可继续的会话');
  } finally { await act(async () => root.unmount()); }
});

it.each(['exists', 'task_projection_missing'] as const)('跨标签删除核验为%s时保留原会话选择与草稿', async state => {
  const { client, host, root, render } = setup();
  await authenticate(client, 'alice');
  expect(saveTaskInputRecovery('alice:1', 'unmounted-task', taskRecovery)).toBe(true);
  try {
    await render(); await typeQuestion(host, '未发送的草稿不得因通知丢失');
    if (state === 'task_projection_missing') vi.mocked(client.readConversation).mockRejectedValue(
      new BusinessWorkbenchApiError('关联任务投影暂时缺失', 'TASK_NOT_FOUND', '', 404));
    await act(async () => {
      const sender = new BroadcastChannel('lyraflock-workbench-task-list');
      sender.postMessage({ kind: 'conversation_deleted', account: 'alice:1', conversationId: 'A' });
      sender.close();
    });
    expect(host.querySelector('.conversation-copy strong')?.textContent).toBe('会话甲');
    expect(host.querySelector<HTMLTextAreaElement>('textarea')?.value).toBe('未发送的草稿不得因通知丢失');
    expect(readTaskInputRecovery('alice:1', 'unmounted-task')).toEqual(taskRecovery);
    if (state === 'exists') expect(host.textContent).toContain('会话A的回答');
    else expect(host.textContent).toContain('关联任务投影暂时缺失');
  } finally { await act(async () => root.unmount()); }
});

it.each(['pending', 'completed_get'] as const)('删除旧会话后的迟到发送回执不能解锁新会话中的正在发送状态（%s）', async state => {
  const { client, host, root, render } = setup();
  await authenticate(client, 'alice');
  const first = deferred<Awaited<ReturnType<BusinessWorkbenchApiClient['sendMessage']>>>();
  const second = deferred<Awaited<ReturnType<BusinessWorkbenchApiClient['sendMessage']>>>();
  const send = vi.spyOn(client, 'sendMessage')
    .mockImplementationOnce(() => first.promise).mockImplementationOnce(() => second.promise);
  const list = vi.mocked(client.listConversations);
  let removed = false;
  list.mockImplementation(async () => ({
    conversations: (removed ? ['B'] : ['A', 'B']).map(id => ({
      conversation_id: id, title: id, message_count: 1 })),
    has_more: false, limit: 50
  }));
  vi.mocked(client.readConversation).mockImplementation(async (id, _before, key) => {
    if (removed && id === 'A') throw new BusinessWorkbenchApiError('对话已删除', 'CONVERSATION_NOT_FOUND', '', 404);
    if (state === 'completed_get' && id === 'A' && key) return { ...detail(id),
      submission: submission('completed', 'user-A', 'reply-A') };
    return detail(id);
  });
  try {
    await render();
    await typeQuestion(host, '原会话的问题');
    await act(async () => { host.querySelector<HTMLButtonElement>('.send-button')!.click(); });
    expect(send).toHaveBeenCalledTimes(1);
    if (state === 'completed_get') {
      await notifyDataChanged();
      expect(readMessageSubmissionRecovery('alice:1')).toBeNull();
      expect(host.querySelector('.message.pending')).toBeNull();
    }
    removed = true;
    await act(async () => {
      const channel = new BroadcastChannel('lyraflock-workbench-task-list');
      channel.postMessage({ kind: 'conversation_deleted', account: 'alice:1', conversationId: 'A' });
      channel.close();
    });
    expect(host.querySelector('.conversation-copy strong')?.textContent).toBe('B');
    await act(async () => host.querySelector<HTMLButtonElement>('.conversation-item')!.click());
    await typeQuestion(host, '新会话的问题');
    await act(async () => { host.querySelector<HTMLButtonElement>('.send-button')!.click(); });
    expect(send).toHaveBeenCalledTimes(2);
    expect(host.querySelector<HTMLTextAreaElement>('textarea')?.disabled).toBe(true);

    await act(async () => first.resolve({ conversation_id: 'A', message_id: 'old-sent', finish_reason: 'completed' }));
    expect(host.querySelector<HTMLTextAreaElement>('textarea')?.disabled).toBe(true);
    await act(async () => second.resolve({ conversation_id: 'B', message_id: 'new-sent', finish_reason: 'completed' }));
  } finally { await act(async () => root.unmount()); }
});

it('直接进入其他工作区时，侧栏仍可读取会话标题和分页，不加载聊天正文', async () => {
  const { client, bootstrap, read, host, root } = setup();
  const rail = document.createElement('div'); document.body.append(rail);
  const change = vi.fn(), list = vi.mocked(client.listConversations);
  list.mockResolvedValueOnce({ conversations: [{ conversation_id: 'A', title: '会话甲', message_count: 1 }],
    has_more: true, next_before_conversation_id: 'A', limit: 50 }).mockResolvedValueOnce({
    conversations: [{ conversation_id: 'B', title: '会话乙', message_count: 2 }], has_more: false, limit: 50 });
  const props = { client, bootstrap, visible: false, knowledge: { mode: 'disabled' as const }, setKnowledge: vi.fn(),
    openLibrary: vi.fn(), onOpenLogs: vi.fn(), openTasks: vi.fn(), example: null, onConversationChange: change };
  try {
    await act(async () => root.render(<ConversationPage {...props} />));
    expect(list).not.toHaveBeenCalled();
    await act(async () => root.render(<ConversationPage {...props} historyHost={rail} />));
    expect(rail.textContent).toContain('会话甲');
    expect(host.querySelector('.conversation-list')).toBeNull();
    await act(async () => rail.querySelector<HTMLButtonElement>('.load-more-button')!.click());
    expect(rail.textContent).toContain('会话乙');
    await act(async () => rail.querySelectorAll<HTMLButtonElement>('.conversation-item')[1].click());
    expect(change).toHaveBeenCalledWith('B', 'push');
    list.mockRejectedValueOnce(new TypeError('offline'));
    await notifyDataChanged();
    expect(list).toHaveBeenCalledTimes(3);
    expect(rail.textContent).not.toContain('会话乙');
    expect(rail.textContent).toContain('重试读取对话目录');
    await act(async () => rail.querySelector<HTMLButtonElement>('.load-more-button')!.click());
    expect(rail.textContent).toContain('会话乙');
    expect(read).not.toHaveBeenCalled();
    expect(client.tasks).not.toHaveBeenCalled();
  } finally { await act(async () => root.unmount()); rail.remove(); }
});

it('隐藏聊天不读目录，后续刷新与离开页面中止旧列表和正文读取', async () => {
  const { client, bootstrap, read, host, root } = setup();
  const oldList = deferred<ConversationList>(); const oldBody = deferred<ConversationDetail>();
  const list = vi.mocked(client.listConversations).mockImplementationOnce(() => oldList.promise).mockResolvedValue({
    conversations: [{ conversation_id: 'A', title: '本人首问', message_count: 1 }], has_more: false, limit: 50 });
  read.mockImplementationOnce(() => oldBody.promise).mockResolvedValue(detail('A', [{ ...message('A'), text: '当前已授权正文' }]));
  const setKnowledge = vi.fn();
  const renderVisible = (visible: boolean) => act(async () => root.render(<ConversationPage client={client} requestedConversationId="A" bootstrap={bootstrap}
    visible={visible} knowledge={{ mode: 'disabled' }} setKnowledge={setKnowledge} openLibrary={vi.fn()}
    onOpenLogs={vi.fn()} openTasks={vi.fn()} example={null} />));
  try {
    await renderVisible(false); expect(list).not.toHaveBeenCalled(); expect(read).not.toHaveBeenCalled();
    await renderVisible(true); expect(list).toHaveBeenCalledTimes(1);
    const listSignal = list.mock.calls[0][1]; expect(listSignal).toBeInstanceOf(AbortSignal);
    await notifyDataChanged(); expect(listSignal?.aborted).toBe(true);
    const bodySignal = read.mock.calls[0][3]; expect(bodySignal).toBeInstanceOf(AbortSignal);
    await renderVisible(false); expect(bodySignal?.aborted).toBe(true);
    await act(async () => {
      oldList.resolve({ conversations: [{ conversation_id: 'old', title: '旧目录', message_count: 1 }], has_more: false, limit: 50 });
      oldBody.resolve(detail('A', [{ ...message('A'), text: '失效旧正文' }]));
    });
    await renderVisible(true);
    expect(host.textContent).toContain('当前已授权正文');
    expect(host.textContent).not.toContain('失效旧正文'); expect(host.textContent).not.toContain('旧目录');
  } finally { await act(async () => root.unmount()); }
});

it('资料变化保留安全首问目录，立即清除旧正文并展示本次撤权失败', async () => {
  const { client, read, host, root, render } = setup();
  const revokedRead = deferred<ConversationDetail>();
  read.mockResolvedValueOnce(detail('A', [{ ...message('A'), text: '撤权前的资料正文' }]))
    .mockImplementationOnce(() => revokedRead.promise);
  try {
    await render(); expect(host.textContent).toContain('撤权前的资料正文');
    await notifyDataChanged();
    expect(host.textContent).not.toContain('撤权前的资料正文');
    expect(host.querySelector('.conversation-copy strong')?.textContent).toBe('会话甲');
    await act(async () => revokedRead.reject(new BusinessWorkbenchApiError('资料已撤回', 'PERMISSION_DENIED', '', 403)));
    expect(host.textContent).toContain('资料已撤回'); expect(host.textContent).not.toContain('撤权前的资料正文');
    expect(vi.mocked(client.listConversations).mock.calls[0][1]?.aborted).toBe(true);
  } finally { await act(async () => root.unmount()); }
});

it('删除后的失效列表不能把更新目录里的当前选择改为旧备用会话', async () => {
  const { client, read, host, root, render } = setup();
  const obsolete = deferred<ConversationList>();
  vi.spyOn(client, 'deleteConversation').mockResolvedValue(deletedConversation('A'));
  try {
    await render();
    vi.mocked(client.listConversations).mockImplementationOnce(() => obsolete.promise).mockResolvedValue({
      conversations: [{ conversation_id: 'C', title: '当前目录', message_count: 1 }], has_more: false, limit: 50 });
    await act(async () => host.querySelector<HTMLButtonElement>('.conversation-row.active .delete-button')!.click());
    await notifyDataChanged();
    await act(async () => obsolete.resolve({ conversations: [{ conversation_id: 'B', title: '旧备用项', message_count: 1 }],
      has_more: false, limit: 50 }));
    expect(host.querySelector('.conversation-list')?.textContent).toContain('当前目录');
    expect(read.mock.calls.some(([id]) => id === 'B')).toBe(false);
    expect(host.querySelector('.conversation-row.active strong')?.textContent).not.toBe('旧备用项');
  } finally { await act(async () => root.unmount()); }
});

it.each([
  ['client', 'create', 'success'], ['client', 'create', 'failure'],
  ['client', 'delete', 'success'], ['client', 'delete', 'failure'],
  ['session', 'delete', 'success'], ['session', 'delete', 'failure'],
] as const)('账户经%s变化后旧%s的%s回执不读取旧列表、更改新选择或清除新恢复身份', async (change, action, outcome) => {
  const { client, bootstrap, host, root, render, click } = setup();
  await authenticate(client, 'alice');
  const create = deferred<Awaited<ReturnType<BusinessWorkbenchApiClient['createConversation']>>>();
  const remove = deferred<Awaited<ReturnType<BusinessWorkbenchApiClient['deleteConversation']>>>();
  if (action === 'create') vi.spyOn(client, 'createConversation').mockImplementation(() => create.promise);
  else vi.spyOn(client, 'deleteConversation').mockImplementation(() => remove.promise);
  const nextClient = change === 'client' ? new BusinessWorkbenchApiClient() : client;
  try {
    await render();
    if (action === 'create') { await click('新建对话'); await typeQuestion(host, '首次发送'); await click('发送'); }
    else await act(async () => host.querySelector<HTMLButtonElement>('.conversation-row.active .delete-button')!.click());
    await authenticate(nextClient, 'bob');
    expect(nextClient.sessionAccount).toBe('bob:1');
    expect(saveTaskInputRecovery('bob:1', 'unmounted-task', taskRecovery)).toBe(true);
    vi.spyOn(nextClient, 'listConversations').mockResolvedValue({ conversations: [{ conversation_id: 'N', title: '新账户会话',
      message_count: 1 }], has_more: false, limit: 50 });
    vi.spyOn(nextClient, 'readConversation').mockResolvedValue(detail('N'));
    vi.spyOn(nextClient, 'messageFeedback').mockResolvedValue({ conversation_id: 'A', created_at: '2026-10-09T00:00:00Z', trace_id: null }); vi.spyOn(nextClient, 'tasks').mockResolvedValue({ items: [] });
    await act(async () => root.render(<ConversationPage client={nextClient} requestedConversationId="N" bootstrap={bootstrap} visible
      knowledge={{ mode: 'disabled' }} setKnowledge={vi.fn()} openLibrary={vi.fn()}
      onOpenLogs={vi.fn()} openTasks={vi.fn()} example={null} />));
    await typeQuestion(host, '新账户草稿');
    const oldReads = vi.mocked(client.listConversations).mock.calls.length;
    await act(async () => {
      if (outcome === 'success') {
        if (action === 'create') create.resolve(createdConversation('old-created'));
        else remove.resolve(deletedConversation('A'));
      } else (action === 'create' ? create : remove).reject(new BusinessWorkbenchApiError('旧账户操作错误', 'INTERNAL_ERROR', '', 503));
    });
    expect(vi.mocked(client.listConversations)).toHaveBeenCalledTimes(oldReads);
    expect(host.querySelector('.conversation-row.active strong')?.textContent).toBe('新账户会话');
    expect(host.querySelector<HTMLTextAreaElement>('textarea')?.value).toBe('新账户草稿');
    expect(readTaskInputRecovery('bob:1', 'unmounted-task')).toEqual(taskRecovery);
    expect(host.textContent).not.toContain('旧账户操作错误');
  } finally { await act(async () => root.unmount()); }
});

it.each([
  ['delete', 'success', false], ['delete', 'failure', false],
  ['delete', 'success', true], ['delete', 'failure', true],
] as const)('离开聊天后旧%s的%s回执不改变当前选择与资料，返回=%s', async (action, outcome, returnBeforeReceipt) => {
  const { client, bootstrap, read, host, root } = setup();
  await authenticate(client, 'alice');
  expect(saveTaskInputRecovery('alice:1', 'unmounted-task', taskRecovery)).toBe(true);
  const remove = deferred<Awaited<ReturnType<BusinessWorkbenchApiClient['deleteConversation']>>>();
  const setKnowledge = vi.fn();
  vi.spyOn(client, 'deleteConversation').mockImplementation(() => remove.promise);
  const renderVisible = (visible: boolean) => act(async () => root.render(<ConversationPage client={client} requestedConversationId="A" bootstrap={bootstrap}
    visible={visible} knowledge={{ mode: 'auto', space_ref: 'original-space', source_refs: ['original-source'] }}
    setKnowledge={setKnowledge} openLibrary={vi.fn()} onOpenLogs={vi.fn()} openTasks={vi.fn()} example={null} />));
  try {
    await renderVisible(true);
    await act(async () => host.querySelector<HTMLButtonElement>('.conversation-row.active .delete-button')!.click());
    await renderVisible(false); if (returnBeforeReceipt) await renderVisible(true);
    const oldReads = vi.mocked(client.listConversations).mock.calls.length; setKnowledge.mockClear();
    await act(async () => {
      if (outcome === 'success') {
        remove.resolve(deletedConversation('A'));
      } else remove.reject(new BusinessWorkbenchApiError('离开页面前的操作错误', 'INTERNAL_ERROR', '', 503));
    });
    expect(vi.mocked(client.listConversations)).toHaveBeenCalledTimes(oldReads);
    expect(read.mock.calls.some(([id]) => id === 'late-created' || id === 'B')).toBe(false);
    expect(host.querySelector('.conversation-row.active strong')?.textContent).toBe('会话甲');
    expect(readTaskInputRecovery('alice:1', 'unmounted-task'))
      .toEqual(action === 'delete' && outcome === 'success' ? null : taskRecovery);
    expect(setKnowledge).not.toHaveBeenCalled(); expect(host.textContent).not.toContain('离开页面前的操作错误');
  } finally { await act(async () => root.unmount()); }
});

it.each([
  ['delete', 'success', true], ['delete', 'failure', true],
  ['delete', 'success', false], ['delete', 'failure', false],
] as const)('浏览器隐藏后旧%s的%s回执不恢复原操作或更改当前资料，返回=%s', async (action, outcome, returnBeforeReceipt) => {
  const { client, bootstrap, read, host, root } = setup();
  await authenticate(client, 'alice');
  expect(saveTaskInputRecovery('alice:1', 'unmounted-task', taskRecovery)).toBe(true);
  const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
  const remove = deferred<Awaited<ReturnType<BusinessWorkbenchApiClient['deleteConversation']>>>();
  vi.spyOn(client, 'deleteConversation').mockImplementation(() => remove.promise);
  const setKnowledge = vi.fn();
  try {
    await act(async () => root.render(<ConversationPage client={client} requestedConversationId="A" bootstrap={bootstrap} visible
      knowledge={{ mode: 'auto', space_ref: 'original-space', source_refs: ['original-source'] }}
      setKnowledge={setKnowledge} openLibrary={vi.fn()} onOpenLogs={vi.fn()} openTasks={vi.fn()} example={null} />));
    await typeQuestion(host, '返回后仍保留的草稿');
    await act(async () => host.querySelector<HTMLButtonElement>('.conversation-row.active .delete-button')!.click());
    await act(async () => { hidden.mockReturnValue(true); document.dispatchEvent(new Event('visibilitychange')); });
    if (returnBeforeReceipt) await act(async () => { hidden.mockReturnValue(false); document.dispatchEvent(new Event('visibilitychange')); });
    const oldReads = vi.mocked(client.listConversations).mock.calls.length; setKnowledge.mockClear();
    await act(async () => {
      if (outcome === 'success') {
        remove.resolve(deletedConversation('A'));
      } else remove.reject(new BusinessWorkbenchApiError('隐藏前的操作错误', 'INTERNAL_ERROR', '', 503));
    });
    expect(vi.mocked(client.listConversations)).toHaveBeenCalledTimes(oldReads);
    expect(read.mock.calls.some(([id]) => id === 'hidden-created' || id === 'B')).toBe(false);
    expect(host.querySelector('.conversation-row.active strong')?.textContent).toBe('会话甲');
    expect(host.querySelector<HTMLTextAreaElement>('textarea')?.value).toBe('返回后仍保留的草稿');
    expect(readTaskInputRecovery('alice:1', 'unmounted-task'))
      .toEqual(action === 'delete' && outcome === 'success' ? null : taskRecovery);
    expect(setKnowledge).not.toHaveBeenCalled(); expect(host.textContent).not.toContain('隐藏前的操作错误');
  } finally { await act(async () => root.unmount()); }
});

it('删除清掉选择后隐藏目录不自动选会话，文件库用于对话返回时保留新追加文档', async () => {
  const { client, bootstrap, read, host, root } = setup();
  const pendingList = deferred<ConversationList>(); const setKnowledge = vi.fn();
  const renderVisible = (visible: boolean, knowledge: MessageKnowledge = { mode: 'disabled' }) => act(async () => root.render(<ConversationPage client={client} requestedConversationId="A" bootstrap={bootstrap}
    visible={visible} knowledge={knowledge}
    setKnowledge={setKnowledge} openLibrary={vi.fn()} onOpenLogs={vi.fn()} openTasks={vi.fn()} example={null} />));
  vi.spyOn(client, 'deleteConversation').mockResolvedValue(deletedConversation('A'));
  try {
    await renderVisible(true);
    vi.mocked(client.listConversations).mockImplementationOnce(() => pendingList.promise).mockResolvedValue({
      conversations: [{ conversation_id: 'C', title: '当前目录', message_count: 1 }], has_more: false, limit: 50 });
    await act(async () => host.querySelector<HTMLButtonElement>('.conversation-row.active .delete-button')!.click());
    await renderVisible(false); setKnowledge.mockClear();
    await notifyDataChanged();
    expect(read.mock.calls.some(([id]) => id === 'C')).toBe(false); expect(setKnowledge).not.toHaveBeenCalled();
    await act(async () => pendingList.resolve({ conversations: [{ conversation_id: 'B', title: '失效目录', message_count: 1 }],
      has_more: false, limit: 50 }));
    expect(read.mock.calls.some(([id]) => id === 'B')).toBe(false);
    await renderVisible(true, { mode: 'auto', space_ref: 'library-space', source_refs: ['library-source'] });
    expect(host.querySelector('.conversation-row.active')).toBeNull();
    expect(setKnowledge).not.toHaveBeenCalled();
  } finally { await act(async () => root.unmount()); }
});

it('首发取得真实会话后继续发送，目录刷新失败不阻断消息', async () => {
  const { client, read, host, root, render, click } = setup();
  const create = vi.spyOn(client, 'createConversation').mockResolvedValue(createdConversation('created-current'));
  const send = vi.spyOn(client, 'sendMessage').mockResolvedValue({ conversation_id: 'created-current', message_id: 'sent', finish_reason: 'completed' });
  try {
    await render(null); vi.mocked(client.listConversations).mockRejectedValueOnce(new BusinessWorkbenchApiError(
      '新会话已创建，列表读取失败', 'INTERNAL_ERROR', '', 503));
    await typeQuestion(host, '第一条问题'); await click('发送');
    expect(create).toHaveBeenCalledOnce(); expect(send).toHaveBeenCalledOnce();
    expect(send.mock.calls[0].slice(0, 2)).toEqual(['created-current', '第一条问题']);
    expect(read.mock.calls.at(-1)?.[0]).toBe('created-current');
    expect(host.querySelector<HTMLTextAreaElement>('textarea')?.disabled).toBe(false);
    expect(host.querySelector('.messages')?.textContent).toContain('会话created-current的回答');
    expect(host.querySelector('.error-banner')?.textContent).toContain('新会话已创建，列表读取失败');
  } finally { await act(async () => root.unmount()); }
});

it.each(['conversations', 'messages'] as const)('%s分页读取单飞，重叠页只保留真实身份一次', async kind => {
  const { client, read, host, root, render, click } = setup();
  const conversationPage = deferred<ConversationList>();
  const messagePage = deferred<ConversationDetail>();
  const list = vi.mocked(client.listConversations);
  if (kind === 'conversations') list.mockImplementation(after => after ? conversationPage.promise
    : Promise.resolve({ conversations: [{ conversation_id: 'A', title: '会话甲', message_count: 1 }],
      has_more: true, next_before_conversation_id: 'cursor-A', limit: 50 }));
  else read.mockImplementation(async (id, before) => before ? messagePage.promise
    : { ...detail(id), message_refs: [messageRef('A')], messages_has_more: true, next_before_message_id: 'cursor-A' });
  const label = kind === 'conversations' ? '加载更早会话' : '加载更早消息';
  try {
    await render(); await click(label);
    const button = [...host.querySelectorAll<HTMLButtonElement>('button')].find(item => item.textContent?.trim() === label)!;
    expect(button.disabled).toBe(true); await act(async () => button.click());
    expect((kind === 'conversations' ? list.mock.calls : read.mock.calls).filter(call =>
      call[kind === 'conversations' ? 0 : 1] === 'cursor-A')).toHaveLength(1);
    await act(async () => {
      if (kind === 'conversations') conversationPage.resolve({ conversations: [
        { conversation_id: 'A', title: '会话甲', message_count: 1 }, { conversation_id: 'B', title: '会话乙', message_count: 1 }],
        has_more: false, limit: 50 });
      else messagePage.resolve({ ...detail('A', [message('older'), message('A')]),
        message_refs: [messageRef('older'), messageRef('A')] });
    });
    expect(host.querySelectorAll(kind === 'conversations' ? '.conversation-row' : '.messages .message')).toHaveLength(2);
    expect(host.textContent).not.toContain('失效分页错误');
  } finally { await act(async () => root.unmount()); }
});

it.each(['本页删除', '外部删除', '省略时间的外部删除'] as const)('%s 已读目录末项后仍保留有界窗口', async scenario => {
  const { client, host, root, render } = setup();
  let all = Array.from({ length: 251 }, (_, index) => directoryConversation(index));
  if (scenario === '省略时间的外部删除') all = all.map(({ conversation_id, title, message_count }) => ({
    conversation_id, title, message_count
  }));
  const list = vi.mocked(client.listConversations).mockImplementation(async (before, _signal, limit) =>
    directoryPage(all, before, limit));
  vi.spyOn(client, 'deleteConversation').mockImplementation(async id => {
    all = all.filter(item => item.conversation_id !== id); return deletedConversation(id);
  });
  try {
    await render();
    expect(host.querySelectorAll('.conversation-row')).toHaveLength(50);
    if (scenario === '本页删除') await act(async () => host.querySelectorAll<HTMLButtonElement>('.delete-button')[49].click());
    else {
      all = all.filter(item => item.conversation_id !== 'conv-49');
      await notifyDataChanged();
    }
    expect(list).toHaveBeenCalledTimes(2);
    expect(host.querySelectorAll('.conversation-row')).toHaveLength(50);
    expect(host.querySelector('.conversation-row:last-of-type strong')?.textContent).toBe('会话50');
    expect(host.querySelector('.conversation-list')?.textContent).not.toContain('会话249');
  } finally { await act(async () => root.unmount()); }
});

it('目录前置新会话后恢复原边界，额外读取的尾项留待下一页且不跳项', async () => {
  const { client, host, root, render, click } = setup();
  let all = Array.from({ length: 251 }, (_, index) => directoryConversation(index));
  const list = vi.mocked(client.listConversations).mockImplementation(async (before, _signal, limit) =>
    directoryPage(all, before, limit));
  try {
    await render();
    all = [-3, -2, -1].map(directoryConversation).concat(all);
    await notifyDataChanged();
    expect(list).toHaveBeenCalledTimes(3);
    expect(host.querySelectorAll('.conversation-row')).toHaveLength(53);
    expect(host.querySelector('.conversation-row:last-of-type strong')?.textContent).toBe('会话49');
    await click('加载更早会话');
    expect(list).toHaveBeenLastCalledWith('conv-49', expect.any(AbortSignal));
    expect(host.querySelectorAll('.conversation-row')).toHaveLength(103);
    expect(host.querySelector('.conversation-row:last-of-type strong')?.textContent).toBe('会话99');
  } finally { await act(async () => root.unmount()); }
});

it.each(['始终省略时间', '刷新页省略时间', '旧窗口省略时间'] as const)('%s 且旧末项移到首页时仍恢复超过一页的原窗口', async scenario => {
  const { client, host, root, render, click } = setup();
  let refreshed = false;
  let all = Array.from({ length: 251 }, (_, index) => directoryConversation(index));
  const list = vi.mocked(client.listConversations).mockImplementation(async (before, _signal, limit) => {
    const omitTime = scenario === '始终省略时间' || (refreshed ? scenario === '刷新页省略时间' : scenario === '旧窗口省略时间');
    const items = omitTime ? all.map(({ conversation_id, title, message_count }) => ({
      conversation_id, title, message_count
    })) : all;
    return directoryPage(items, before, limit);
  });
  try {
    await render(); await click('加载更早会话'); await click('加载更早会话');
    expect(host.querySelectorAll('.conversation-row')).toHaveLength(150);
    all = [{ ...directoryConversation(149), updated_at: directoryConversation(-1).updated_at },
      ...all.filter(item => item.conversation_id !== 'conv-149')];
    refreshed = true;
    await notifyDataChanged();
    expect(list).toHaveBeenCalledTimes(5);
    expect(list).toHaveBeenNthCalledWith(4, undefined, expect.any(AbortSignal), 100);
    expect(list).toHaveBeenNthCalledWith(5, 'conv-98', expect.any(AbortSignal), 100);
    expect(host.querySelectorAll('.conversation-row')).toHaveLength(150);
    expect(host.querySelector('.conversation-row:last-of-type strong')?.textContent).toBe('会话148');
    await click('加载更早会话');
    expect(list).toHaveBeenLastCalledWith('conv-148', expect.any(AbortSignal));
    expect(host.querySelectorAll('.conversation-row')).toHaveLength(200);
    expect(host.querySelector('.conversation-row:last-of-type strong')?.textContent).toBe('会话199');
  } finally { await act(async () => root.unmount()); }
});

it('重新读取已展开会话列表时中间页缺失游标不冒充完整目录', async () => {
  const { client, host, root, render, click } = setup();
  const list = vi.mocked(client.listConversations);
  let refreshing = false;
  list.mockImplementation(async before => {
    if (!before) return { conversations: [{ conversation_id: 'A', title: '当前会话', message_count: 1 }],
      has_more: true, next_before_conversation_id: 'cursor-A', limit: 50 };
    return { conversations: [{ conversation_id: 'B', title: '旧会话', message_count: 1 }],
      has_more: refreshing, next_before_conversation_id: null, limit: 50 };
  });
  try {
    await render();
    await click('加载更早会话');
    expect(host.querySelector('.conversation-list')?.textContent).toContain('旧会话');
    refreshing = true;
    await notifyDataChanged();
    expect(host.textContent).toContain('会话目录分页游标异常');
    expect(host.querySelector('.conversation-list')?.textContent).not.toContain('旧会话');
  } finally { await act(async () => root.unmount()); }
});

it('会话目录多页游标循环时不吞掉已读列表，也不把异常页冒充为终点', async () => {
  const { client, host, root, render, click } = setup();
  const list = vi.mocked(client.listConversations);
  list.mockImplementation(async before => {
    if (!before) return { conversations: [{ conversation_id: 'A', title: '首页会话', message_count: 1 }],
      has_more: true, next_before_conversation_id: 'cursor-A', limit: 50 };
    if (before === 'cursor-A') return { conversations: [{ conversation_id: 'B', title: '旧会话', message_count: 1 }],
      has_more: true, next_before_conversation_id: 'cursor-B', limit: 50 };
    return { conversations: [{ conversation_id: 'C', title: '错误循环页', message_count: 1 }],
      has_more: true, next_before_conversation_id: 'cursor-A', limit: 50 };
  });
  try {
    await render();
    await click('加载更早会话');
    expect(host.querySelector('.conversation-list')?.textContent).toContain('旧会话');
    await click('加载更早会话');
    expect(host.textContent).toContain('会话目录分页游标异常');
    expect(host.querySelector('.conversation-list')?.textContent).not.toContain('错误循环页');
    expect(host.querySelector('.conversation-list')?.textContent).toContain('旧会话');
  } finally { await act(async () => root.unmount()); }
});

it.each(['success', 'failure'] as const)('全量刷新后会话分页迟到%s不追加旧页或恢复旧游标', async outcome => {
  const { client, host, root, render, click } = setup();
  const page = deferred<ConversationList>(); let refreshed = false;
  vi.mocked(client.listConversations).mockImplementation(async after => after ? page.promise : {
    conversations: [{ conversation_id: 'A', title: refreshed ? '当前标题' : '会话甲', message_count: 1 }],
    has_more: !refreshed, next_before_conversation_id: refreshed ? null : 'cursor-A', limit: 50 });
  try {
    await render(); await click('加载更早会话'); refreshed = true; await notifyDataChanged();
    await act(async () => outcome === 'success' ? page.resolve({ conversations: [{ conversation_id: 'old',
      title: '失效旧页', message_count: 1 }], has_more: true, next_before_conversation_id: 'old-cursor', limit: 50 })
      : page.reject(new BusinessWorkbenchApiError('失效分页错误', 'INTERNAL_ERROR', '', 503)));
    expect(host.textContent).toContain('当前标题'); expect(host.textContent).not.toContain('失效旧页');
    expect(host.textContent).not.toContain('失效分页错误');
    expect([...host.querySelectorAll('button')].some(item => item.textContent?.trim() === '加载更早会话')).toBe(false);
  } finally { await act(async () => root.unmount()); }
});

it.each(['unknown', 'in_progress'] as const)('聊天409后原%s交接已有用户消息标识时保持原键，只读核对且不能再次发送', async status => {
  vi.useFakeTimers();
  const { client, read, host, root, render } = setup();
  read.mockImplementation(async (id, _before, key) => ({ ...detail(id), ...(key ? { submission: {
    status, accepted_at: '2026-10-09T00:00:13Z', user_message_id: 'original-user', assistant_message_id: null } } : {}) }));
  const send = vi.spyOn(client, 'sendMessage').mockRejectedValue(new BusinessWorkbenchApiError(
    '原提交仍需对账', 'IDEMPOTENCY_IN_PROGRESS', '', 409));
  try {
    await authenticate(client, `conflict-${status}`);
    await render(); await typeQuestion(host, '原正文'); await act(async () => host.querySelector<HTMLButtonElement>('.send-button')!.click());
    const key = send.mock.calls[0][2]; expect(host.querySelector<HTMLTextAreaElement>('textarea')?.disabled).toBe(true);
    expect(read).toHaveBeenLastCalledWith('A', undefined, key, expect.any(AbortSignal));
    expect(readMessageSubmissionRecovery(client.sessionAccount!)?.key).toBe(key);
    expect(host.textContent).toContain('正在核对原提交状态');
    const readOnlyButton = [...host.querySelectorAll<HTMLButtonElement>('button')]
      .find(button => button.textContent?.trim() === '只读重新核对原提交');
    expect(readOnlyButton?.disabled).toBe(true);
    const readCount = read.mock.calls.filter(call => call[2] === key).length;
    await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });
    expect(read.mock.calls.filter(call => call[2] === key).length).toBeGreaterThan(readCount);
    expect(host.querySelector<HTMLTextAreaElement>('textarea')?.disabled).toBe(true);
    expect(send).toHaveBeenCalledTimes(1);
  } finally { await act(async () => root.unmount()); }
});

it.each(['failed', 'aborted'] as const)('同页发送异常后确认原%s及用户消息身份，可结束核对且不重发', async status => {
  const { client, read, host, root, render, click } = setup();
  await authenticate(client, `same-page-terminal-${status}`);
  const send = vi.spyOn(client, 'sendMessage').mockRejectedValue(new BusinessWorkbenchApiError('连接中断',
    'TRANSPORT_UNAVAILABLE'));
  read.mockImplementation(async (id, _before, key) => ({
    ...detail(id, key ? [originalUserMessage] : [message(id)]),
    ...(key ? { submission: submission(status, 'user-original', null) } : {})
  }));
  try {
    const originalQuestionText = originalUserMessage.text;
    if (originalQuestionText === undefined) throw new Error('测试夹具必须包含原问题正文');
    await render(); await typeQuestion(host, originalQuestionText);
    await act(async () => host.querySelector<HTMLButtonElement>('.send-button')!.click());
    const originalKey = send.mock.calls[0][2];

    expect(read).toHaveBeenLastCalledWith('A', undefined, originalKey, expect.any(AbortSignal));
    expect(readMessageSubmissionRecovery(client.sessionAccount!)?.key).toBe(originalKey);
    expect(host.textContent).toContain('原提交已失败或中止');
    expect(host.textContent).toContain('原问题正文不得写入本地恢复元数据');
    expect([...host.querySelectorAll<HTMLButtonElement>('button')]
      .some(button => button.textContent?.trim() === '核对并恢复原提交')).toBe(false);
    expect(send).toHaveBeenCalledTimes(1);

    await click('结束原提交核对');
    expect(readMessageSubmissionRecovery(client.sessionAccount!)).toBeNull();
    expect(host.querySelector<HTMLTextAreaElement>('textarea')?.disabled).toBe(false);
    expect(send).toHaveBeenCalledTimes(1);
  } finally { await act(async () => root.unmount()); }
});

it('真实卸载重挂后只读轮询同一会话和幂等身份，读取已完成助手历史且不保存正文或重发', async () => {
  vi.useFakeTimers();
  const first = setup(); await authenticate(first.client, 'recovery-account');
  const originalSend = deferred<Awaited<ReturnType<BusinessWorkbenchApiClient['sendMessage']>>>();
  const firstSend = vi.spyOn(first.client, 'sendMessage').mockImplementation(() => originalSend.promise);
  let second: ReturnType<typeof setup> | null = null;
  try {
    await first.render(); await typeQuestion(first.host, '原问题正文不得写入本地恢复元数据');
    await act(async () => first.host.querySelector<HTMLButtonElement>('.send-button')!.click());
    expect(firstSend).toHaveBeenCalledTimes(1);
    const originalKey = firstSend.mock.calls[0][2];
    const storageEntry = sessionStorage.getItem(sessionStorage.key(0)!);
    expect(storageEntry).toContain(originalKey); expect(storageEntry).toContain('conversation_id');
    expect(storageEntry).not.toContain('原问题正文不得写入本地恢复元数据');
    expect(storageEntry).not.toContain('test-csrf');
    await act(async () => first.root.unmount());

    second = setup(); await authenticate(second.client, 'recovery-account');
    const restartedSend = vi.spyOn(second.client, 'sendMessage').mockResolvedValue({ conversation_id: 'A',
      message_id: 'unexpected-send', finish_reason: 'completed' });
    let keyedReads = 0;
    const read = vi.spyOn(second.client, 'readConversation').mockImplementation(async (id, _before, key) => {
      if (key !== originalKey) return detail(id);
      keyedReads += 1;
      if (keyedReads === 1) return detail(id, [originalUserMessage]);
      if (keyedReads === 2) return { ...detail(id, [originalUserMessage]),
        submission: submission('in_progress', 'user-original', null) };
      return { ...detail(id, [originalUserMessage, { ...message('new'), message_id: 'assistant-original',
        text: '真实重载回答', citation_count: 0 }]),
        submission: submission('completed', 'user-original', 'assistant-original') };
    });
    await second.render();
    expect(read).toHaveBeenCalledWith('A', undefined, originalKey, expect.any(AbortSignal));
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
    expect(keyedReads).toBeGreaterThanOrEqual(3); // 完成后沿唯一详情路径额外重读已授权回答。
    expect(read.mock.calls.filter(call => call[2] === originalKey).every(call => call[0] === 'A')).toBe(true);
    expect(read.mock.calls.filter(call => call[2] === originalKey).some(call => call[3] instanceof AbortSignal)).toBe(true);
    expect(restartedSend).not.toHaveBeenCalled();
    expect(second.host.textContent).toContain('真实重载回答');
    expect(readMessageSubmissionRecovery('recovery-account:1')).toBeNull();
  } finally {
    await act(async () => { first.root.unmount(); second?.root.unmount(); });
  }
});

it('恢复轮询只保留当前等待的取消监听，卸载后释放且不再读取', async () => {
  vi.useFakeTimers();
  const { client, read, root, render } = setup();
  await authenticate(client, 'recovery-resources');
  const key = `idem_business_workbench_${'a'.repeat(32)}`;
  saveMessageSubmissionRecovery('recovery-resources:1', { account: 'recovery-resources:1', conversationId: 'A', key,
    knowledge: { mode: 'disabled' }, interaction: { kind: 'new_task' } });
  read.mockImplementation(async id => ({ ...detail(id), submission: submission('in_progress', null, null) }));
  const added = vi.spyOn(AbortSignal.prototype, 'addEventListener');
  const removed = vi.spyOn(AbortSignal.prototype, 'removeEventListener');
  const retainedListeners = (signal: AbortSignal) => {
    const listeners = added.mock.calls.flatMap((call, index) =>
      added.mock.contexts[index] === signal && call[0] === 'abort' ? [call[1]] : []);
    const released = removed.mock.calls.flatMap((call, index) =>
      removed.mock.contexts[index] === signal && call[0] === 'abort' ? [call[1]] : []);
    return listeners.filter(listener => !released.includes(listener));
  };
  try {
    await render();
    for (let attempt = 0; attempt < 3; attempt += 1) {
      await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });
      const signal = read.mock.calls.at(-1)![3]!;
      expect(signal.aborted).toBe(false);
      expect(retainedListeners(signal)).toHaveLength(1);
    }
    const signal = read.mock.calls.at(-1)![3]!;
    await act(async () => root.unmount());
    expect(signal.aborted).toBe(true);
    expect(retainedListeners(signal)).toHaveLength(0);
    const reads = read.mock.calls.length;
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
    expect(read).toHaveBeenCalledTimes(reads);
    expect(readMessageSubmissionRecovery('recovery-resources:1')?.key).toBe(key);
  } finally { await act(async () => root.unmount()); }
});

it('恢复轮询不吞掉已展开历史，只在原提交完成时重授权当前阅读窗口', async () => {
  vi.useFakeTimers();
  const first = setup(); await authenticate(first.client, 'recovery-pagination-account');
  const unfinished = deferred<Awaited<ReturnType<BusinessWorkbenchApiClient['sendMessage']>>>();
  const send = vi.spyOn(first.client, 'sendMessage').mockImplementation(() => unfinished.promise);
  let second: ReturnType<typeof setup> | null = null;
  try {
    await first.render(); await typeQuestion(first.host, '需要延迟确认的回答');
    await act(async () => first.host.querySelector<HTMLButtonElement>('.send-button')!.click());
    expect(send).toHaveBeenCalledTimes(1);
    const key = send.mock.calls[0][2];
    await act(async () => first.root.unmount());
    second = setup(); await authenticate(second.client, 'recovery-pagination-account');
    let completed = false;
    const read = vi.spyOn(second.client, 'readConversation').mockImplementation(async (id, before, requestedKey) => {
      if (before === 'history-cursor') return { ...detail(id, [message('old')]),
        messages_has_more: false, next_before_message_id: null };
      const latest = completed
        ? [...[originalUserMessage], { ...message('done'), message_id: 'assistant-done', text: '原提交已经完成' }]
        : [originalUserMessage];
      return { ...detail(id, latest), messages_has_more: true, next_before_message_id: 'history-cursor',
        ...(requestedKey === key ? { submission: submission(completed ? 'completed' : 'in_progress',
          'user-original', completed ? 'assistant-done' : null) } : {}) };
    });
    await second.render();
    expect(second.host.querySelector<HTMLButtonElement>('.messages-load-more')?.disabled).toBe(false);
    expect(second.host.querySelector<HTMLButtonElement>('.new-chat-button')?.disabled).toBe(false);
    expect(second.host.querySelector<HTMLTextAreaElement>('textarea')?.disabled).toBe(true);
    await second.click('加载更早消息');
    expect(second.host.querySelector('.messages')?.textContent).toContain('会话old的回答');
    const olderReads = read.mock.calls.filter(([, before]) => before === 'history-cursor').length;
    await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });
    expect(read.mock.calls.filter(([, before]) => before === 'history-cursor')).toHaveLength(olderReads);
    expect(second.host.querySelector('.messages')?.textContent).toContain('会话old的回答');

    completed = true;
    await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });
    expect(second.host.querySelector('.messages')?.textContent).toContain('会话old的回答');
    expect(second.host.querySelector('.messages')?.textContent).toContain('原提交已经完成');
    expect(readMessageSubmissionRecovery('recovery-pagination-account:1')).toBeNull();
  } finally {
    await act(async () => { first.root.unmount(); second?.root.unmount(); });
  }
});

it.each([{ status: 403, code: 'PERMISSION_DENIED' }, { status: 404, code: 'TASK_NOT_FOUND' }])(
  '恢复核对遇到 $status/$code 后撤下旧历史并停止自动读取，原身份仍可显式重核', async ({ status, code }) => {
    vi.useFakeTimers();
    const { client, read, host, root, render, click } = setup();
    await authenticate(client, 'recovery-denied');
    const key = `idem_business_workbench_${'a'.repeat(32)}`;
    saveMessageSubmissionRecovery('recovery-denied:1', { account: 'recovery-denied:1', conversationId: 'A', key,
      knowledge: { mode: 'disabled' }, interaction: { kind: 'new_task' } });
    const original = { ...detail('A'), submission: submission('in_progress', null, null) };
    read.mockResolvedValue(original);
    const late = deferred<ConversationDetail>(), send = vi.spyOn(client, 'sendMessage');
    try {
      await render(); await click('查看 1 处引用');
      expect(host.textContent).toContain('会话A的回答'); expect(host.textContent).toContain('项目预算为120万元。');
      read.mockReturnValueOnce(late.promise)
        .mockRejectedValue(new BusinessWorkbenchApiError('原提交当前不可读取。', code, '', status));
      await act(async () => {
        const sender = new BroadcastChannel('lyraflock-workbench-task-list');
        sender.postMessage({ kind: 'tasks_changed', account: 'recovery-denied:1', conversationId: 'A' }); sender.close();
      });
      const oldSignal = read.mock.calls.at(-1)![3]!;
      await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });
      expect(host.textContent).not.toContain('会话A的回答');
      expect(host.textContent).not.toContain('项目预算为120万元。');
      expect(oldSignal.aborted).toBe(true);
      await act(async () => late.resolve(original));
      expect(host.textContent).not.toContain('会话A的回答');
      const calls = read.mock.calls.length;
      await act(async () => { await vi.advanceTimersByTimeAsync(45_000); });
      expect(read).toHaveBeenCalledTimes(calls);
      expect(host.textContent).toContain('原提交当前不可读取。');
      expect(readMessageSubmissionRecovery('recovery-denied:1')?.key).toBe(key);
      expect(host.querySelector<HTMLTextAreaElement>('textarea')?.disabled).toBe(true);
      const current = { ...message('current'), text: '重新授权后的回答', citation_count: 0 };
      read.mockResolvedValue({ ...detail('A', [current]), submission: submission('completed', null, current.message_id) });
      await click('只读重新核对原提交');
      await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });
      expect(host.textContent).toContain('重新授权后的回答');
      expect(read.mock.calls.every(([id, , originalKey]) => id === 'A' && originalKey === key)).toBe(true);
      expect(readMessageSubmissionRecovery('recovery-denied:1')).toBeNull();
      expect(send).not.toHaveBeenCalled();
    } finally { await act(async () => { late.resolve(original); root.unmount(); }); }
  },
);

it.each(['recovery_poll', 'older_history'] as const)('%s 明确读到原会话不存在后清除恢复身份并返回空白输入', async reader => {
  vi.useFakeTimers();
  const { client, read, host, root, render, click } = setup();
  await authenticate(client, 'alice');
  const key = `idem_business_workbench_${'a'.repeat(32)}`;
  saveMessageSubmissionRecovery('alice:1', { account: 'alice:1', conversationId: 'A', key,
    knowledge: { mode: 'disabled' }, interaction: { kind: 'new_task' } });
  read.mockImplementation(async id => ({ ...detail(id), messages_has_more: true, next_before_message_id: 'older',
    submission: submission('in_progress', null, null) }));
  try {
    await render();
    expect(readMessageSubmissionRecovery('alice:1')?.key).toBe(key);
    vi.mocked(client.listConversations).mockResolvedValue({ conversations: [
      { conversation_id: 'B', title: '会话乙', message_count: 1 }], has_more: false, limit: 50 });
    read.mockImplementation(async id => {
      if (id === 'A') throw new BusinessWorkbenchApiError('原会话不存在', 'CONVERSATION_NOT_FOUND', '', 404);
      return detail(id);
    });
    if (reader === 'recovery_poll') await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });
    else await click('加载更早消息');
    expect(read.mock.calls.map(call => call[0])).toEqual(['A', 'A']);
    expect(readMessageSubmissionRecovery('alice:1')).toBeNull();
    expect(host.querySelector('.conversation-row.active')).toBeNull();
    expect(host.querySelector<HTMLTextAreaElement>('textarea')?.disabled).toBe(false);
    expect(host.textContent).toContain('原会话不存在');
  } finally { await act(async () => root.unmount()); }
});

it('重载首读迟到不能覆盖同一提交只读轮询已取得的回答', async () => {
  vi.useFakeTimers();
  const first = setup(); await authenticate(first.client, 'late-initial-read-account');
  const pending = deferred<Awaited<ReturnType<BusinessWorkbenchApiClient['sendMessage']>>>();
  const originalSend = vi.spyOn(first.client, 'sendMessage').mockImplementation(() => pending.promise);
  let second: ReturnType<typeof setup> | null = null;
  try {
    await first.render(); await typeQuestion(first.host, '原提交问题');
    await act(async () => first.host.querySelector<HTMLButtonElement>('.send-button')!.click());
    const originalKey = originalSend.mock.calls[0][2];
    await act(async () => first.root.unmount());
    second = setup(); await authenticate(second.client, 'late-initial-read-account');
    const initial = deferred<ConversationDetail>();
    const sendAfterReload = vi.spyOn(second.client, 'sendMessage');
    vi.spyOn(second.client, 'readConversation').mockImplementation(async (id, _before, key, signal) => {
      if (key === originalKey && !signal) return initial.promise;
      return { ...detail(id, [originalUserMessage, { ...message('confirmed'),
        message_id: 'assistant-confirmed', text: '轮询取得的真实回答', citation_count: 0 }]),
        submission: submission('completed', 'user-original', 'assistant-confirmed') };
    });
    await second.render();
    await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });
    expect(second.host.textContent).toContain('轮询取得的真实回答');
    expect(readMessageSubmissionRecovery('late-initial-read-account:1')).toBeNull();
    await act(async () => initial.resolve({ ...detail('A', [originalUserMessage]),
      submission: submission('in_progress', 'user-original', null) }));
    expect(second.host.textContent).toContain('轮询取得的真实回答');
    expect(sendAfterReload).not.toHaveBeenCalled();
  } finally {
    await act(async () => { first.root.unmount(); second?.root.unmount(); });
  }
});

it('显式未受理的重载提交清除旧键并要求用户重新填写', async () => {
  const first = setup(); await authenticate(first.client, 'not-admitted-account');
  const sendResult = deferred<Awaited<ReturnType<BusinessWorkbenchApiClient['sendMessage']>>>();
  const firstSend = vi.spyOn(first.client, 'sendMessage').mockImplementation(() => sendResult.promise);
  let second: ReturnType<typeof setup> | null = null;
  try {
    await first.render(); await typeQuestion(first.host, '只存在于内存的原问题');
    await act(async () => first.host.querySelector<HTMLButtonElement>('.send-button')!.click());
    const originalKey = firstSend.mock.calls[0][2];
    await act(async () => first.root.unmount());
    second = setup(); await authenticate(second.client, 'not-admitted-account');
    vi.spyOn(second.client, 'sendMessage').mockResolvedValue({ conversation_id: 'A',
      message_id: 'fresh-message', finish_reason: 'completed' });
    vi.spyOn(second.client, 'readConversation').mockImplementation(async id => ({ ...detail(id),
      submission: submission('failed', null, null) }));
    await second.render();
    expect(second.host.textContent).toContain('原提交已确认未受理');
    expect(readMessageSubmissionRecovery('not-admitted-account:1')).toBeNull();
    expect(second.host.querySelector<HTMLTextAreaElement>('textarea')?.disabled).toBe(false);
    expect(second.host.querySelector<HTMLButtonElement>('.send-button')?.disabled).toBe(true);
    expect(second.host.textContent).not.toContain('只存在于内存的原问题');
    await typeQuestion(second.host, '用户重新填写的新问题');
    await act(async () => second!.host.querySelector<HTMLButtonElement>('.send-button')!.click());
    expect(firstSend.mock.calls[0][2]).toBe(originalKey);
    expect(vi.mocked(second.client.sendMessage).mock.calls[0][2]).not.toBe(originalKey);
  } finally {
    await act(async () => { first.root.unmount(); second?.root.unmount(); });
  }
});

it('普通问题的submission为空时重载保留原身份，超时后明确结束核对才可另提新问题', async () => {
  vi.useFakeTimers();
  const first = setup(); await authenticate(first.client, 'compressed-ledger-account');
  const pending = deferred<Awaited<ReturnType<BusinessWorkbenchApiClient['sendMessage']>>>();
  const firstSend = vi.spyOn(first.client, 'sendMessage').mockImplementation(() => pending.promise);
  let second: ReturnType<typeof setup> | null = null;
  try {
    await first.render();
    await typeQuestion(first.host, '原正文不写入恢复存储');
    await act(async () => first.host.querySelector<HTMLButtonElement>('.send-button')!.click());
    const originalKey = firstSend.mock.calls[0][2];
    expect(firstSend.mock.calls[0][4]?.kind).toBe('new_task');
    expect(sessionStorage.getItem(sessionStorage.key(0)!)).not.toContain('原正文不写入恢复存储');
    await act(async () => first.root.unmount());

    second = setup(); await authenticate(second.client, 'compressed-ledger-account');
    const newSend = vi.spyOn(second.client, 'sendMessage').mockResolvedValue({ conversation_id: 'A',
      message_id: 'new-message', finish_reason: 'completed' });
    const read = vi.spyOn(second.client, 'readConversation').mockImplementation(async id => ({ ...detail(id),
      submission: null }));
    await second.render();
    expect(readMessageSubmissionRecovery('compressed-ledger-account:1')?.key).toBe(originalKey);
    expect(readMessageSubmissionRecovery('compressed-ledger-account:1')?.interaction).toEqual(firstSend.mock.calls[0][4]);
    expect(second.host.querySelector<HTMLTextAreaElement>('textarea')?.disabled).toBe(true);
    expect(second.host.textContent).not.toContain('原提交已确认未受理');
    expect([...second.host.querySelectorAll('button')].some(button => button.textContent?.trim() === '结束核对，另提新问题')).toBe(false);
    expect(newSend).not.toHaveBeenCalled();

    await act(async () => { await vi.advanceTimersByTimeAsync(45_000); });
    expect(second.host.textContent).toContain('原提交状态仍未确认');
    expect(second.host.querySelector<HTMLTextAreaElement>('textarea')?.disabled).toBe(true);
    expect(readMessageSubmissionRecovery('compressed-ledger-account:1')?.key).toBe(originalKey);
    expect(newSend).not.toHaveBeenCalled();
    expect(read.mock.calls.some(call => call[2] === originalKey)).toBe(true);
    expect([...second.host.querySelectorAll('button')].some(button => button.textContent?.trim() === '结束核对，另提新问题')).toBe(true);

    await second.click('结束核对，另提新问题');
    expect(readMessageSubmissionRecovery('compressed-ledger-account:1')).toBeNull();
    expect(second.host.textContent).toContain('原提交可能仍在执行');
    expect(second.host.querySelector<HTMLTextAreaElement>('textarea')?.value).toBe('');
    expect(second.host.querySelector<HTMLTextAreaElement>('textarea')?.disabled).toBe(false);
    expect(second.host.querySelector<HTMLButtonElement>('.send-button')?.disabled).toBe(true);
    expect(newSend).not.toHaveBeenCalled();

    await second.click('查看或取消原任务');
    expect(second.openTasks).toHaveBeenCalledTimes(1);
    expect(second.openTasks).toHaveBeenCalledWith(undefined);
    await typeQuestion(second.host, '用户明确重填的新问题');
    await act(async () => second!.host.querySelector<HTMLButtonElement>('.send-button')!.click());
    expect(newSend).toHaveBeenCalledTimes(1);
    expect(newSend.mock.calls[0][1]).toBe('用户明确重填的新问题');
    expect(newSend.mock.calls[0][2]).not.toBe(originalKey);
    expect(firstSend).toHaveBeenCalledTimes(1);
  } finally {
    await act(async () => { first.root.unmount(); second?.root.unmount(); });
  }
});

it('未知提交有界只读轮询后保留原身份并冻结发送', async () => {
  vi.useFakeTimers();
  const first = setup(); await authenticate(first.client, 'unknown-account');
  const pending = deferred<Awaited<ReturnType<BusinessWorkbenchApiClient['sendMessage']>>>();
  const firstSend = vi.spyOn(first.client, 'sendMessage').mockImplementation(() => pending.promise);
  let second: ReturnType<typeof setup> | null = null;
  try {
    await first.render(); await typeQuestion(first.host, '不会持久化的未知提交正文');
    await act(async () => first.host.querySelector<HTMLButtonElement>('.send-button')!.click());
    const originalKey = firstSend.mock.calls[0][2];
    await act(async () => first.root.unmount());
    second = setup(); await authenticate(second.client, 'unknown-account');
    const restartedSend = vi.spyOn(second.client, 'sendMessage').mockResolvedValue({ conversation_id: 'A',
      message_id: 'unexpected-send', finish_reason: 'completed' });
    vi.spyOn(second.client, 'readConversation').mockImplementation(async id => ({ ...detail(id, [originalUserMessage]),
      submission: submission('unknown', null, null) }));
    await second.render();
    await act(async () => { await vi.advanceTimersByTimeAsync(45_000); });
    expect(second.host.textContent).toContain('原提交状态仍未确认');
    expect(second.host.querySelector<HTMLTextAreaElement>('textarea')?.disabled).toBe(true);
    expect(second.host.querySelector<HTMLButtonElement>('.send-button')?.disabled).toBe(true);
    expect(readMessageSubmissionRecovery('unknown-account:1')?.key).toBe(originalKey);
    expect(restartedSend).not.toHaveBeenCalled();
    expect(vi.mocked(second.client.readConversation).mock.calls.some(call => call[2] === originalKey)).toBe(true);
  } finally {
    await act(async () => { first.root.unmount(); second?.root.unmount(); });
  }
});

it('同页异常后的原提交先未知再确认未受理，保留内存原正文和原目标但不自动重发', async () => {
  vi.useFakeTimers();
  const { client, read, host, root, render } = setup();
  await authenticate(client, 'same-page-retained');
  const send = vi.spyOn(client, 'sendMessage').mockRejectedValueOnce(new BusinessWorkbenchApiError('连接中断', 'TRANSPORT_UNAVAILABLE'))
    .mockResolvedValue({ conversation_id: 'A', message_id: 'fresh-answer', finish_reason: 'completed' });
  try {
    await render(); await typeQuestion(host, '应在当前页面保留的原问题');
    read.mockResolvedValueOnce({ ...detail('A'), submission: null })
      .mockResolvedValue({ ...detail('A'), submission: submission('failed', null, null) });
    await act(async () => host.querySelector<HTMLButtonElement>('.send-button')!.click());
    const originalKey = send.mock.calls[0][2];
    expect(readMessageSubmissionRecovery('same-page-retained:1')?.key).toBe(originalKey);
    await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });
    expect(send).toHaveBeenCalledTimes(1);
    expect(host.querySelector<HTMLTextAreaElement>('textarea')?.value).toBe('应在当前页面保留的原问题');
    expect(host.textContent).toContain('原问题仍留在当前页面');
    expect(readMessageSubmissionRecovery('same-page-retained:1')).toBeNull();
    await act(async () => host.querySelector<HTMLButtonElement>('.send-button')!.click());
    expect(send).toHaveBeenCalledTimes(2);
    expect(send.mock.calls[1][1]).toBe('应在当前页面保留的原问题');
    expect(send.mock.calls[1][2]).toBe(originalKey);
    expect(send.mock.calls[1][4]).toEqual({ kind: 'new_task' });
  } finally { await act(async () => root.unmount()); }
});

it('同页 POST 异常后的挂起回读在45秒截止，明确结束后新键提交且迟到响应不覆盖', async () => {
  vi.useFakeTimers();
  const { client, read, host, root, render, click } = setup();
  await authenticate(client, 'same-page-deadline');
  const send = vi.spyOn(client, 'sendMessage').mockRejectedValueOnce(new BusinessWorkbenchApiError('连接中断', 'TRANSPORT_UNAVAILABLE'))
    .mockResolvedValue({ conversation_id: 'A', message_id: 'fresh-answer', finish_reason: 'completed' });
  const hanging = deferred<ConversationDetail>();
  let originalSignal: AbortSignal | undefined;
  try {
    await render(); await typeQuestion(host, '同页原问题正文不持久化');
    read.mockImplementationOnce((_id, _before, _key, signal) => { originalSignal = signal; return hanging.promise; });
    await act(async () => host.querySelector<HTMLButtonElement>('.send-button')!.click());
    const originalKey = send.mock.calls[0][2];
    expect(originalSignal?.aborted).toBe(false);
    await act(async () => { await vi.advanceTimersByTimeAsync(45_000); });
    expect(originalSignal?.aborted).toBe(true);
    expect(host.textContent).toContain('原提交状态仍未确认');
    expect(host.textContent).toContain('超过45秒仍未完成');
    expect(readMessageSubmissionRecovery('same-page-deadline:1')?.key).toBe(originalKey);
    await click('结束核对，另提新问题');
    await typeQuestion(host, '重新填写的新问题');
    read.mockResolvedValue({ ...detail('A', [{ ...message('fresh'), message_id: 'fresh-answer', citation_count: 0 }]),
      submission: submission('completed', 'fresh-user', 'fresh-answer') });
    await act(async () => host.querySelector<HTMLButtonElement>('.send-button')!.click());
    expect(send).toHaveBeenCalledTimes(2);
    expect(send.mock.calls[1][2]).not.toBe(originalKey);
    expect(host.textContent).toContain('会话fresh的回答');
    await act(async () => hanging.resolve({ ...detail('A', [{ ...message('stale'), text: '迟到旧回答' }]),
      submission: submission('completed', 'user-original', 'reply-stale') }));
    expect(host.textContent).not.toContain('迟到旧回答');
    expect(host.textContent).toContain('会话fresh的回答');
    expect(send).toHaveBeenCalledTimes(2);
  } finally { await act(async () => root.unmount()); }
});

it('挂起的原提交只读核对在45秒截止时中止，手动新轮次成功后迟到响应不能复活', async () => {
  vi.useFakeTimers();
  const first = setup(); await authenticate(first.client, 'deadline-account');
  const pending = deferred<Awaited<ReturnType<BusinessWorkbenchApiClient['sendMessage']>>>();
  const firstSend = vi.spyOn(first.client, 'sendMessage').mockImplementation(() => pending.promise);
  let second: ReturnType<typeof setup> | null = null;
  try {
    await first.render(); await typeQuestion(first.host, '截止用例原问题正文不持久化');
    await act(async () => first.host.querySelector<HTMLButtonElement>('.send-button')!.click());
    const originalKey = firstSend.mock.calls[0][2];
    await act(async () => first.root.unmount());

    second = setup(); await authenticate(second.client, 'deadline-account');
    const restartedSend = vi.spyOn(second.client, 'sendMessage').mockResolvedValue({ conversation_id: 'A',
      message_id: 'unexpected-send', finish_reason: 'completed' });
    const lateRead = deferred<ConversationDetail>();
    const abortObserved: AbortSignal[] = [];
    let reads = 0;
    // 测试替身：初始化返回在途回执，随后挂起定时核对；每次读取都接受真实取消信号。
    const read = vi.spyOn(second.client, 'readConversation').mockImplementation(async (id, _before, key, signal) => {
      if (key !== originalKey || ++reads === 1 || !signal) return { ...detail(id, [originalUserMessage]),
        submission: submission('in_progress', 'user-original', null) };
      if (abortObserved.length === 0) {
        abortObserved.push(signal);
        signal.addEventListener('abort', () => { abortObserved.push(signal); }, { once: true });
        return lateRead.promise;
      }
      return { ...detail(id, [originalUserMessage, { ...message('fresh'), message_id: 'assistant-fresh',
        text: '手动核对读取的新回答', citation_count: 0 }]),
        submission: submission('completed', 'user-original', 'assistant-fresh') };
    });

    await second.render();
    await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });
    expect(read).toHaveBeenCalledWith('A', undefined, originalKey, expect.any(AbortSignal));
    const originalSignal = abortObserved[0];
    expect(originalSignal).toBeDefined();
    await act(async () => { await vi.advanceTimersByTimeAsync(40_000); });
    expect(originalSignal.aborted).toBe(true);
    expect(abortObserved).toHaveLength(2);
    expect(second.host.textContent).toContain('原提交状态仍未确认');
    expect(second.host.textContent).toContain('超过45秒仍未完成');
    expect(readMessageSubmissionRecovery('deadline-account:1')?.key).toBe(originalKey);
    expect([...second.host.querySelectorAll('button')].find(button => button.textContent?.trim() === '只读重新核对原提交')?.disabled).toBe(false);

    await second.click('只读重新核对原提交');
    await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });
    // 手动核对确认完成后，正文必须再经唯一详情路径重授权。
    expect(read).toHaveBeenCalledTimes(4);
    expect(read.mock.calls.slice(-2).every(([id, before, key, signal]) =>
      id === 'A' && before === undefined && key === originalKey && signal instanceof AbortSignal)).toBe(true);
    expect(second.host.textContent).toContain('手动核对读取的新回答');
    expect(readMessageSubmissionRecovery('deadline-account:1')).toBeNull();

    await act(async () => {
      lateRead.resolve({ ...detail('A', [originalUserMessage, { ...message('late'), message_id: 'assistant-late',
        text: '迟到的旧轮次回答', citation_count: 0 }]),
        submission: submission('completed', 'user-original', 'assistant-late') });
      await lateRead.promise;
      await Promise.resolve();
    });
    expect(second.host.textContent).toContain('手动核对读取的新回答');
    expect(second.host.textContent).not.toContain('迟到的旧轮次回答');
    expect(restartedSend).not.toHaveBeenCalled();
  } finally {
    await act(async () => { first.root.unmount(); second?.root.unmount(); });
  }
});

it('终态失败重载保留原会话和幂等引用，绝不自动重发', async () => {
  const first = setup(); await authenticate(first.client, 'failed-account');
  const pending = deferred<Awaited<ReturnType<BusinessWorkbenchApiClient['sendMessage']>>>();
  const firstSend = vi.spyOn(first.client, 'sendMessage').mockImplementation(() => pending.promise);
  let second: ReturnType<typeof setup> | null = null;
  try {
    await first.render(); await typeQuestion(first.host, '失败后需要用户重新输入');
    await act(async () => first.host.querySelector<HTMLButtonElement>('.send-button')!.click());
    const originalKey = firstSend.mock.calls[0][2];
    await act(async () => first.root.unmount());
    second = setup(); await authenticate(second.client, 'failed-account');
    const restartedSend = vi.spyOn(second.client, 'sendMessage').mockResolvedValue({ conversation_id: 'A',
      message_id: 'unexpected-send', finish_reason: 'completed' });
    const read = vi.spyOn(second.client, 'readConversation').mockResolvedValue({ ...detail('A', [originalUserMessage]),
      submission: submission('failed', 'user-original', null) });
    await second.render();
    expect(second.host.textContent).toContain('失败或中止');
    expect(read).toHaveBeenCalledWith('A', undefined, originalKey, expect.any(AbortSignal));
    expect(read).toHaveBeenCalledTimes(1);
    expect(readMessageSubmissionRecovery('failed-account:1')?.key).toBe(originalKey);
    expect(second.host.querySelector<HTMLTextAreaElement>('textarea')?.disabled).toBe(true);
    expect(restartedSend).not.toHaveBeenCalled();
    await act(async () => [...second!.host.querySelectorAll<HTMLButtonElement>('button')]
      .find(button => button.textContent?.trim() === '结束原提交核对')!.click());
    expect(readMessageSubmissionRecovery('failed-account:1')).toBeNull();
    expect(second.host.querySelector<HTMLTextAreaElement>('textarea')?.disabled).toBe(false);
    await typeQuestion(second.host, '用户明确重新填写的新问题');
    await act(async () => second!.host.querySelector<HTMLButtonElement>('.send-button')!.click());
    expect(restartedSend).toHaveBeenCalledTimes(1);
    expect(restartedSend.mock.calls[0][2]).not.toBe(originalKey);
  } finally {
    await act(async () => { first.root.unmount(); second?.root.unmount(); });
  }
});

it('切换账户后不读取、发送或恢复原账户提交的草稿', async () => {
  const first = setup(); await authenticate(first.client, 'account-before-logout');
  const pending = deferred<Awaited<ReturnType<BusinessWorkbenchApiClient['sendMessage']>>>();
  vi.spyOn(first.client, 'sendMessage').mockImplementation(() => pending.promise);
  let second: ReturnType<typeof setup> | null = null;
  try {
    await first.render(); await typeQuestion(first.host, '登出后不得继续读取的正文');
    await act(async () => first.host.querySelector<HTMLButtonElement>('.send-button')!.click());
    expect(readMessageSubmissionRecovery('account-before-logout:1')).not.toBeNull();
    await act(async () => first.root.unmount());
    second = setup(); await authenticate(second.client, 'account-after-login');
    const read = vi.spyOn(second.client, 'readConversation').mockResolvedValue(detail('B'));
    const send = vi.spyOn(second.client, 'sendMessage').mockResolvedValue({ conversation_id: 'B',
      message_id: 'new-message', finish_reason: 'completed' });
    vi.mocked(second.client.listConversations).mockResolvedValue({ conversations: [
      { conversation_id: 'B', title: '新账户对话', message_count: 1 }], has_more: false, limit: 50 });
    await second.render('B');
    await act(async () => pending.resolve({ conversation_id: 'A', message_id: 'old-message', finish_reason: 'completed' }));
    expect(read).toHaveBeenCalledWith('B', undefined, undefined, expect.any(AbortSignal));
    expect(read.mock.calls.some(call => call[0] === 'A')).toBe(false);
    expect(send).not.toHaveBeenCalled();
    expect(readMessageSubmissionRecovery('account-after-login:1')).toBeNull();
    expect(second.host.textContent).not.toContain('登出后不得继续读取的正文');
    expect(second.host.querySelector<HTMLTextAreaElement>('textarea')?.value).toBe('');
  } finally {
    await act(async () => { first.root.unmount(); second?.root.unmount(); });
  }
});

it('原轮次回答直接显示，任务详情、诊断、限制与来源各自按需打开', async () => {
  const { client, read, readProgress, replay, host, root, bootstrap } = setup();
  vi.stubGlobal('IntersectionObserver', undefined);
  const answer = '第一轮模型回答。\n结果详情与回答限制是正文中的普通词语，不应被裁剪。';
  const openTask = vi.fn(), openLogs = vi.fn();
  read.mockResolvedValue(detail('A', [{ ...message('A'), text: '任务已完成。', citation_count: 1, task_count: 1,
    display: { cards: [{ card_ref: 'task-link', title: '任务', text: '查看本轮任务状态、结果和原资料引用。',
      task_ref: 'original-task', task_round_number: 1 }] } }]));
  replay.mockResolvedValue({ conversation_id: 'A', message_id: 'reply-A',
    created_at: '2026-10-09T00:00:00Z', trace_id: 'original-trace' });
  readProgress.mockResolvedValue(progress(waitingTask('original-task', { state: 'completed',
    round_number: 2, revision: 5, reason_code: null, question: null, question_step_ref: null })));
  const readRound = vi.spyOn(client, 'taskRound').mockResolvedValue({ task_ref: 'original-task', round_number: 1,
    revision: 4, is_current: false, state: 'completed', result: { task_ref: 'original-task', state: 'completed',
      outputs: [{ kind: 'message' as const, output_ref: 'out_answer', markdown: answer }], available_formats: { out_answer: [{ extension: 'md', label: 'Markdown' }] }, limitations: ['缺少最新版本'], citations: citations('项目预算为120万元。').citations,
      output_evidence: { out_answer: { citation_numbers: [1], limitation_indexes: [0] } },
      cards: [{ card_ref: 'business-table', title: '预算表', text: '', rows: [{ 项目: '甲', 预算: 120 }] }] } });
  try {
    await act(async () => root.render(<ConversationPage client={client} requestedConversationId="A" bootstrap={bootstrap} visible
      knowledge={{ mode: 'disabled' }} setKnowledge={vi.fn()} openLibrary={vi.fn()}
      onOpenLogs={openLogs} openTasks={openTask} example={null} />));
    expect(readProgress).toHaveBeenCalledWith('original-task', expect.any(AbortSignal), false);
    expect(readRound).toHaveBeenCalledWith('original-task', 1, expect.any(AbortSignal));
    expect(host.querySelector('.task-message .markdown-body .markdown-block p')?.textContent)
      .toBe(answer.replace('\n', ''));
    expect(host.querySelector('.task-message .markdown-body br')).not.toBeNull();
    expect(host.querySelector('.task-message h3')?.textContent).toBe('预算表');
    expect(host.querySelector('.task-result > h3')).toBeNull();
    expect(host.querySelector('.message .card-label')).toBeNull();
    expect(host.querySelector('.message')?.textContent).not.toContain('查看本轮任务状态');
    expect(host.querySelectorAll('.citation-list:not([hidden])')).toHaveLength(1);
    expect(host.textContent).not.toContain('查看 1 处引用');
    const limits = [...host.querySelectorAll<HTMLDetailsElement>('details')]
      .find(item => item.querySelector('summary')?.textContent === '回答限制（1）')!;
    expect(limits.open).toBe(false); expect(limits.classList.contains('has-warning')).toBe(true);
    expect(host.querySelector('table')?.textContent).toContain('甲120');
    await act(async () => [...host.querySelectorAll<HTMLButtonElement>('button')]
      .find(item => item.textContent === '查看任务详情')!.click());
    expect(openTask).toHaveBeenCalledWith('original-task', 1);
    const actions = host.querySelector('[role="group"][aria-label="消息操作"]')!;
    expect(host.querySelectorAll('[role="group"][aria-label="消息操作"]')).toHaveLength(1);
    expect(host.querySelectorAll('.published-output [aria-label="复制回答"]')).toHaveLength(1);
    expect(actions.querySelectorAll('[aria-label="复制反馈引用"]')).toHaveLength(1);
    await act(async () => [...actions.querySelectorAll('button')].find(button => button.textContent === '查看本条诊断')!.click());
    expect(openLogs).toHaveBeenCalledWith('original-trace', message('A').created_at);
  } finally { await act(async () => root.unmount()); }
});

it('多个任务卡保留各自复制目标，消息诊断只属于最后一个操作栏', async () => {
  const { client, read, readRound, host, root, render } = setup();
  vi.stubGlobal('IntersectionObserver', undefined);
  const writeText = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
  const feedback = vi.spyOn(client, 'taskFeedback');
  read.mockResolvedValue(detail('A', [{ ...message('A'), text: '不应重复的消息投影', task_count: 2,
    display: { cards: ['first', 'last'].map(taskRef => ({ card_ref: `card-${taskRef}`, title: taskRef, text: '',
      task_ref: taskRef, task_round_number: 1 })) } }]));
  readRound.mockImplementation(async (taskRef, roundNumber) => taskRound(waitingTask(taskRef, {
    state: 'completed', round_number: roundNumber, reason_code: null, question: null, question_step_ref: null
  }), {
    is_current: false, result: { task_ref: taskRef, state: 'completed',
      outputs: [{ kind: 'message', output_ref: 'out_answer', markdown: `${taskRef} 的回答` }],
      available_formats: { out_answer: [{ extension: 'md', label: 'Markdown' }] }, citations: [], limitations: [] }
  }));
  const file = vi.spyOn(client, 'taskOutputFile').mockImplementation(async taskRef =>
    new File([`${taskRef} 的回答`], '回答.md', { type: 'text/markdown' }));
  try {
    await render();
    const actions = [...host.querySelectorAll('[aria-label="消息操作"]')];
    expect(actions).toHaveLength(2);
    expect(host.textContent).not.toContain('不应重复的消息投影');
    expect(actions[0].textContent).not.toContain('查看本条诊断');
    expect(actions[1].textContent).toContain('查看本条诊断');
    for (const [index, taskRef] of ['first', 'last'].entries()) {
      const buttons = actions[index].closest('.task-message')!.querySelectorAll<HTMLButtonElement>(
        '.published-output [aria-label="复制回答"]');
      expect(buttons).toHaveLength(1);
      await act(async () => buttons[0].click());
      expect(file).toHaveBeenLastCalledWith(taskRef, 1, 'out_answer', 'md', expect.any(AbortSignal));
      expect(writeText).toHaveBeenLastCalledWith(`${taskRef} 的回答`);
    }
    expect(readRound).toHaveBeenCalledTimes(2);
    expect(feedback).not.toHaveBeenCalled();
  } finally { await act(async () => root.unmount()); }
});

it('普通消息将整答与反馈分组，单段回答只保留一个正文复制入口', async () => {
  const { client, read, host, root, render, readCitations } = setup();
  read.mockResolvedValue(detail('A', [{ ...message('A'), text: '完整单段回答', citation_count: 0 }]));
  const writeText = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
  const feedback = vi.spyOn(client, 'messageFeedback').mockResolvedValue({ format_version: 1,
    conversation_id: 'A', message_id: 'reply-A', trace_id: 'message-trace', created_at: '2026-10-09T00:00:12Z' });
  try {
    await render();
    const actions = host.querySelector('[aria-label="消息操作"]')!;
    expect(host.querySelector('[aria-label="复制区块"]')).toBeNull();
    expect(feedback).not.toHaveBeenCalled();
    expect(readCitations).not.toHaveBeenCalled();
    await act(async () => actions.querySelector<HTMLButtonElement>('[aria-label="复制回答"]')!.click());
    expect(writeText).toHaveBeenLastCalledWith('完整单段回答');
    await act(async () => actions.querySelector<HTMLButtonElement>('[aria-label="复制反馈引用"]')!.click());
    expect(feedback).toHaveBeenCalledExactlyOnceWith('A', 'reply-A', expect.any(AbortSignal));
    expect(JSON.parse(writeText.mock.lastCall![0]).trace_id).toBe('message-trace');
  } finally { await act(async () => root.unmount()); }
});

it.each(['聊天卡', '任务详情'] as const)('从%s重填前确认，取消保留已有正文和附件，替换后不直接发送', async entry => {
  const { client, read, readProgress, readRound, host, root, bootstrap, click } = setup();
  mockDialogMethods();
  vi.stubGlobal('IntersectionObserver', undefined);
  const task = waitingTask('original-task', { state: 'completed', goal: '原始任务目标', round_number: 1,
    reason_code: null, question: null, question_step_ref: null, mcp: { plugin_ids: [] } });
  read.mockResolvedValue(detail('A', [{ ...message('A'), task_count: 1, display: { cards: [{ card_ref: 'original',
    title: '任务', text: '', task_ref: task.task_ref, task_round_number: 1 }] } }]));
  readProgress.mockResolvedValue(progress(task, { latest_message_id: 'reply-A' }));
  readRound.mockResolvedValue(taskRound(task));
  vi.spyOn(client, 'taskHistoryEvents').mockResolvedValue({ task_ref: task.task_ref, round_number: 1,
    revision: task.revision, items: [] });
  const prepare = vi.spyOn(client, 'taskRerunMaterials').mockResolvedValue({ conversation_id: 'A', task_ref: task.task_ref,
    attachments: [{ attachment_ref: 'saved', filename: '原件.pdf' }], knowledge: { mode: 'disabled' } });
  const send = vi.spyOn(client, 'sendMessage');
  const knowledge: MessageKnowledge = { mode: 'auto' };
  const render = (key?: number) => act(async () => root.render(<ConversationPage client={client}
    requestedConversationId="A" bootstrap={bootstrap} visible knowledge={knowledge} setKnowledge={vi.fn()}
    openLibrary={vi.fn()} openTasks={vi.fn()} example={key ? { key, text: task.goal, task, conversationId: 'A' } : null} />));
  const request = (key: number) => entry === '任务详情' ? render(key) : click('编辑后重新发送');
  const input = () => host.querySelector<HTMLTextAreaElement>('.composer-text')!;
  const files = () => host.querySelector('[aria-label="待发送附件"]')?.textContent;
  try {
    await render(); await typeQuestion(host, '保留这条草稿');
    await act(async () => {
      const picker = host.querySelector<HTMLInputElement>('[aria-label="添加会话附件"]')!;
      Object.defineProperty(picker, 'files', { value: [new File(['%PDF-1.7'], '草稿.pdf', { type: 'application/pdf' })] });
      picker.dispatchEvent(new Event('change', { bubbles: true }));
    });
    expect(files()).toContain('草稿.pdf');
    await request(1);
    expect(input().value).toBe('保留这条草稿');
    expect(prepare).not.toHaveBeenCalled();
    await click('保留草稿');
    expect(input().value).toBe('保留这条草稿');
    expect(files()).toContain('草稿.pdf');
    await request(2); await click('替换草稿');
    expect(prepare).toHaveBeenCalledOnce();
    expect(input().value).toBe(task.goal);
    expect(files()).toContain('原件.pdf');
    expect(files()).not.toContain('草稿.pdf');
    expect(send).not.toHaveBeenCalled();
    const late = deferred<Awaited<ReturnType<typeof client.taskRerunMaterials>>>();
    prepare.mockReturnValueOnce(late.promise);
    await request(3); await click('替换草稿');
    const signal = prepare.mock.calls.at(-1)![2]!;
    await click('取消');
    expect(signal.aborted).toBe(true);
    await typeQuestion(host, '取消读取后又编辑');
    await act(async () => late.resolve({ conversation_id: 'A', task_ref: task.task_ref, attachments: [], knowledge: { mode: 'auto' } }));
    expect(input().value).toBe('取消读取后又编辑');
    expect(files()).toContain('原件.pdf');
    expect(send).not.toHaveBeenCalled();
  } finally { await act(async () => root.unmount()); }
});

it.each(['聊天卡', '任务详情'] as const)('从%s编辑后重新发送按原任务恢复附件和资料选择', async entry => {
  const { client, read, readProgress, readRound, host, root, bootstrap, click } = setup();
  vi.stubGlobal('IntersectionObserver', undefined);
  const original = waitingTask('original-task', { state: 'completed', goal: '这个图片描述了什么', round_number: 1,
    reason_code: null, question: null, question_step_ref: null });
  read.mockResolvedValue(detail('A', [{ ...message('A'), task_count: 1, display: { cards: [{ card_ref: 'original',
    title: '任务', text: '', task_ref: original.task_ref, task_round_number: 1 }] } }]));
  readProgress.mockResolvedValue(progress(original, { latest_message_id: 'reply-A' }));
  readRound.mockResolvedValue(taskRound(original));
  vi.spyOn(client, 'taskHistoryEvents').mockResolvedValue({ task_ref: original.task_ref, round_number: 1,
    revision: original.revision, items: [] });
  const selection: MessageKnowledge = { mode: 'required', space_ref: 'original-space', source_refs: ['original-source'] };
  const verify = vi.spyOn(client, 'activeSources').mockResolvedValue({ space_ref: 'original-space',
    active_knowledge_version_ref: 'live', observed_at: '2026-10-10T00:00:00Z',
    sources: [{ source_ref: 'original-source', source_version_ref: 'v1', rights_valid: true }],
    selected_sources: [{ source_ref: 'original-source', source_label: '原资料', current_source_version_ref: 'v1',
      state: 'readable', rights_state: 'confirmed', active_rights_state: 'confirmed', active_rights_valid: true }] });
  const prepare = vi.spyOn(client, 'taskRerunMaterials').mockResolvedValue({ conversation_id: 'A', task_ref: original.task_ref,
    attachments: [{ attachment_ref: 'original-image', filename: '原图.png' }], knowledge: selection });
  const upload = vi.spyOn(client, 'uploadAttachment');
  const send = vi.spyOn(client, 'sendMessage').mockResolvedValue({ conversation_id: 'A', message_id: 'new-assistant',
    finish_reason: 'task_handoff' });
  const example = entry === '任务详情' ? { key: 1, text: original.goal, task: original, conversationId: 'A' } : null;
  function Harness() {
    const [knowledge, setKnowledge] = useState<MessageKnowledge>({ mode: 'auto' });
    return <ConversationPage client={client} requestedConversationId="A" bootstrap={{ ...bootstrap, knowledge_configured: true, knowledge_query_available: true }} visible
      knowledge={knowledge} setKnowledge={setKnowledge} openLibrary={vi.fn()} openTasks={vi.fn()} example={example} />;
  }
  try {
    await act(async () => root.render(<Harness />));
    if (entry === '聊天卡') await click('编辑后重新发送');
    expect(prepare).toHaveBeenCalledExactlyOnceWith('A', original.task_ref, expect.any(AbortSignal));
    expect(host.querySelector<HTMLTextAreaElement>('textarea')?.value).toBe(original.goal);
    expect(host.querySelector('[aria-label="待发送附件"]')?.textContent).toContain('原图.png');
    expect(send).not.toHaveBeenCalled();
    if (entry === '任务详情') await act(async () => host.querySelector<HTMLButtonElement>('[aria-label="移除 原图.png"]')!.click());
    await click('发送');
    expect(upload).not.toHaveBeenCalled();
    expect(send).toHaveBeenCalledTimes(1);
    expect(send.mock.calls[0].slice(0, 5)).toEqual(['A', original.goal, expect.any(String), selection,
      expect.objectContaining({ kind: 'new_task', origin_task_ref: original.task_ref })]);
    expect(verify).toHaveBeenCalledWith('original-space', ['original-source'], expect.any(AbortSignal));
    expect(send.mock.calls[0][8]).toEqual(entry === '聊天卡' ? ['original-image'] : undefined);
  } finally { await act(async () => root.unmount()); }
});

it('关闭知识库后保留原选择并阻止静默发送，允许明确关闭检索', async () => {
  const { client, host, root, bootstrap, click } = setup();
  const send = vi.spyOn(client, 'sendMessage');
  function Harness() {
    const [knowledge, setKnowledge] = useState<MessageKnowledge>({ mode: 'auto', space_ref: '原空间' });
    return <ConversationPage client={client} example={null} requestedConversationId="A" bootstrap={bootstrap} visible
      knowledge={knowledge} setKnowledge={setKnowledge} openLibrary={vi.fn()} openTasks={vi.fn()} />;
  }
  try {
    await act(async () => root.render(<Harness />));
    expect(host.querySelector('.composer-issue')?.textContent).toContain('无法使用草稿中的资料');
    await click('关闭资料检索');
    expect(host.querySelector('.composer-issue')).toBeNull();
    expect(send).not.toHaveBeenCalled();
  } finally { await act(async () => root.unmount()); }
});

it('会话侧栏使用首问标题而不以最新处理状态命名', async () => {
  const { client, host, root, render } = setup();
  vi.mocked(client.listConversations).mockResolvedValue({ conversations: [{ conversation_id: 'A', title: '项目预算核对',
    last_message_preview: '任务已受理，仍在处理…', message_count: 2 }], has_more: false, limit: 50 });
  try {
    await render(); expect(host.querySelector('.conversation-copy strong')?.textContent).toBe('项目预算核对');
    expect(host.querySelector('.conversation-copy')?.textContent).not.toContain('任务已受理');
    vi.mocked(client.listConversations).mockResolvedValue({ conversations: [{ conversation_id: 'A', title: '项目预算完整首问',
      last_message_preview: '任务已完成', message_count: 4, updated_at: '2026-10-10T01:02:00Z' }], has_more: false, limit: 50 });
    await notifyDataChanged();
    expect(host.querySelector('.conversation-copy strong')?.textContent).toBe('项目预算完整首问');
    expect(host.querySelector('.conversation-copy small')?.textContent).toBe('10/10 09:02（上海时间） · 4 条消息');
    expect(host.querySelector('.conversation-copy')?.textContent).not.toContain('任务已完成');
  } finally { await act(async () => root.unmount()); }
});

it.each(['  请核对   项目年度预算以及历史投入是否一致，说明依据。  ', '普通模型路径 final commit 重试', '😀'.repeat(22)])(
  '首次提交尚未返回时侧栏立即显示规范后的 20 码点首问占位：样例 %#', async question => {
  const { client, read, host, root, render } = setup();
  vi.mocked(client.listConversations).mockResolvedValue({ conversations: [{ conversation_id: 'A', title: '新对话',
    last_message_preview: '', message_count: 0 }], has_more: false, limit: 50 });
  read.mockResolvedValue(detail('A', []));
  vi.spyOn(client, 'sendMessage').mockImplementation(() => new Promise(() => {}));
  try {
    await render();
    await act(async () => {
      const input = host.querySelector<HTMLTextAreaElement>('textarea')!;
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(input, question);
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await act(async () => host.querySelector<HTMLButtonElement>('.send-button')!.click());
    expect(host.querySelector('.conversation-copy strong')?.textContent).toBe(
      Array.from(question.replace(/\s+/gu, ' ').trim()).slice(0, 20).join('').trimEnd());
    expect(host.querySelector('.message.pending')?.textContent).toContain(question.trim());
    expect(host.querySelector<HTMLButtonElement>('.conversation-item')?.disabled).toBe(false);
    expect(host.querySelector<HTMLButtonElement>('.delete-button')?.disabled).toBe(true);
  } finally { await act(async () => root.unmount()); }
});

it('首问标题不依赖任务阶段，待答与完成正文更新均不重读会话目录', async () => {
  vi.useFakeTimers();
  const { client, read, readProgress, readRound, host, root, render } = setup();
  vi.stubGlobal('IntersectionObserver', undefined);
  const question = '请核对项目预算';
  const placeholder = { conversations: [{ conversation_id: 'A', title: question,
    last_message_preview: '任务已受理', message_count: 2 }], has_more: false, limit: 50 };
  const list = vi.mocked(client.listConversations).mockResolvedValue(placeholder);
  read.mockResolvedValue(detail('A', [{ ...message('user'), role: 'user', text: question, task_count: 0,
    citation_count: 0, display: { cards: [] } }, { ...message('A'), text: '任务已受理', citation_count: 0, task_count: 1,
    display: { cards: [{ card_ref: 'original-task', title: '任务', text: '查看任务', task_ref: 'original-task', task_round_number: 1 }] } }]));
  const waiting = waitingTask('original-task', { state: 'waiting_input', revision: 2, round_number: 1,
    reason_code: 'user_input', question: '请确认采用哪一年？', question_step_ref: 'step-year' });
  const completed = waitingTask('original-task', { state: 'completed', revision: 5, round_number: 1,
    reason_code: null, question: null, question_step_ref: null });
  readProgress.mockResolvedValueOnce(progress(waiting)).mockResolvedValue(progress(completed));
  readRound.mockResolvedValueOnce(taskRound(waiting)).mockResolvedValue(taskRound(completed, {
    result: { task_ref: 'original-task', state: 'completed', outputs: [{ kind: 'message' as const, output_ref: 'out_answer', markdown: '预算已核对。' }], limitations: [], citations: [] }
  }));
  try {
    await render(); expect(list).toHaveBeenCalledTimes(1);
    expect(host.querySelector('.conversation-copy strong')?.textContent).toBe(question);
    expect(host.querySelector('.task-message .question-card .markdown-body p')?.textContent).toBe('请确认采用哪一年？');
    expect(readProgress).toHaveBeenCalledTimes(1); expect(readRound).toHaveBeenCalledTimes(1);
    await act(async () => vi.advanceTimersByTimeAsync(60_000));
    expect(readProgress).toHaveBeenCalledTimes(2); expect(readRound).toHaveBeenCalledTimes(2);
    expect(list).toHaveBeenCalledTimes(1);
    expect(host.querySelector('.task-message .markdown-body .markdown-block p')?.textContent).toBe('预算已核对。');
    expect(host.querySelector('.conversation-copy strong')?.textContent).toBe(question);
    await act(async () => vi.advanceTimersByTimeAsync(5000));
    expect(list).toHaveBeenCalledTimes(1); expect(readRound).toHaveBeenCalledTimes(2);
  } finally { await act(async () => root.unmount()); }
});

it('更换客户端后迟到的已授权正文不能抢占新账户初始列表', async () => {
  vi.useFakeTimers();
  const { client, read, readProgress, readRound, host, root, bootstrap } = setup();
  vi.stubGlobal('IntersectionObserver', undefined);
  const placeholder = { conversations: [{ conversation_id: 'A', title: '请核对项目预算', message_count: 2 }],
    has_more: false, limit: 50 };
  const oldList = vi.mocked(client.listConversations).mockResolvedValue(placeholder);
  read.mockResolvedValue(detail('A', [{ ...message('user'), role: 'user', text: '请核对项目预算', citation_count: 0,
    display: { cards: [] } }, { ...message('A'), citation_count: 0, task_count: 1,
    display: { cards: [{ card_ref: 'original-task', title: '任务', text: '', task_ref: 'original-task', task_round_number: 1 }] } }]));
  const waiting = waitingTask('original-task', { state: 'waiting_input', revision: 2, round_number: 1,
    reason_code: 'user_input', question: '请确认采用哪一年？', question_step_ref: 'step-year' });
  const completed = waitingTask('original-task', { state: 'completed', revision: 5, round_number: 1,
    reason_code: null, question: null, question_step_ref: null });
  readProgress.mockResolvedValueOnce(progress(waiting)).mockResolvedValue(progress(completed));
  let finishOldBody!: (value: TaskRound) => void;
  readRound.mockResolvedValueOnce(taskRound(waiting)).mockImplementationOnce(() => new Promise<TaskRound>(resolve => {
    finishOldBody = resolve;
  }));
  const nextClient = new BusinessWorkbenchApiClient();
  let finishNew!: (value: typeof placeholder) => void;
  const newList = vi.spyOn(nextClient, 'listConversations').mockImplementation(() => new Promise(resolve => { finishNew = resolve; }));
  vi.spyOn(nextClient, 'tasks').mockResolvedValue({ items: [] });
  vi.spyOn(nextClient, 'readConversation').mockResolvedValue(detail('B', []));
  vi.spyOn(nextClient, 'messageFeedback').mockResolvedValue({ conversation_id: 'A', created_at: '2026-10-09T00:00:00Z', trace_id: null });
  const renderClient = (selected: BusinessWorkbenchApiClient) => act(async () => root.render(<ConversationPage
    client={selected} requestedConversationId={selected === client ? "A" : "B"} bootstrap={bootstrap} visible knowledge={{ mode: 'disabled' }} setKnowledge={vi.fn()}
    openLibrary={vi.fn()} onOpenLogs={vi.fn()} openTasks={vi.fn()} example={null} />));
  try {
    await renderClient(client); expect(oldList).toHaveBeenCalledTimes(1);
    expect(readRound).toHaveBeenCalledTimes(1);
    await act(async () => vi.advanceTimersByTimeAsync(60_000));
    expect(readRound).toHaveBeenCalledTimes(2);
    expect(oldList).toHaveBeenCalledTimes(1);
    const oldBodySignal = readRound.mock.calls[1][2];
    await renderClient(nextClient); expect(newList).toHaveBeenCalledTimes(1);
    expect(oldBodySignal?.aborted).toBe(true);
    await act(async () => finishOldBody(taskRound(completed, {
      result: { task_ref: 'original-task', state: 'completed', outputs: [{ kind: 'message' as const, output_ref: 'out_answer', markdown: '旧账户回答' }], citations: [], limitations: [] }
    })));
    expect(oldList).toHaveBeenCalledTimes(1); expect(newList).toHaveBeenCalledTimes(1);
    await act(async () => finishNew({ ...placeholder, conversations: [{ conversation_id: 'B', title: '新账户话题', message_count: 0 }] }));
    expect(host.querySelector('.conversation-copy strong')?.textContent).toBe('新账户话题');
    expect(host.textContent).not.toContain('旧账户回答');
  } finally { await act(async () => root.unmount()); }
});

it.each(['pending', 'failed'] as const)('诊断 %s 时先显示权威消息并可展开引用，聊天时间保持分钟', async outcome => {
  vi.setSystemTime(new Date('2026-10-10T02:00:00Z'));
  const { replay, readCitations, host, root, render, click } = setup();
  replay.mockImplementation(() => outcome === 'pending' ? new Promise(() => {})
    : Promise.reject(new BusinessWorkbenchApiError('诊断暂不可用', 'INTERNAL_ERROR', '', 500)));
  try {
    await render();
    expect(host.querySelector('.messages')?.textContent).toContain('会话A的回答');
    expect(replay).not.toHaveBeenCalled();
    const time = host.querySelector('time[datetime="2026-10-09T00:00:12.123456Z"]')!;
    expect(time.textContent).toBe('10/09 08:00');
    expect(time.getAttribute('aria-label')).toBe('2026/10/09 08:00:12（上海时间）');
    expect(time.getAttribute('title')).toBe(time.getAttribute('aria-label'));
    await click('查看 1 处引用');
    expect(readCitations).toHaveBeenCalledWith('A', 'reply-A');
    expect(host.querySelector('.citation-list:not([hidden])')?.textContent).toContain('项目预算为120万元。');
    await act(async () => [...host.querySelectorAll<HTMLButtonElement>('[aria-label="消息操作"] button')]
      .find(button => button.textContent === '查看本条诊断')!.click());
    expect(replay).toHaveBeenCalledTimes(1);
    if (outcome === 'failed') expect(host.textContent).toContain('本条诊断读取未完成');
  } finally { await act(async () => root.unmount()); }
});

it('切走再回到原会话后，第一次读取的迟到失败不能清掉新详情或显示旧错误', async () => {
  const { read, replay, host, root, render, click } = setup();
  let failOld!: (reason: Error) => void;
  read.mockImplementationOnce(() => new Promise((_resolve, reject) => { failOld = reject; }));
  try {
    await render(); await click('会话乙'); await click('会话甲');
    expect(host.querySelector('.messages')?.textContent).toContain('会话A的回答');
    await act(async () => {
      failOld(new BusinessWorkbenchApiError('旧会话读取失败', 'INTERNAL_ERROR', '', 500));
    });
    expect(host.querySelector('.messages')?.textContent).toContain('会话A的回答');
    expect(host.textContent).not.toContain('旧会话读取失败');
    expect(replay).not.toHaveBeenCalled();
  } finally { await act(async () => root.unmount()); }
});

it('刷新会话目录时重新读取已展开的更早会话，不只留下最新页', async () => {
  const { client, host, root, render, click } = setup();
  vi.mocked(client.listConversations).mockImplementation(async before => before
    ? { conversations: [{ conversation_id: 'B', title: '旧会话乙', message_count: 1 }],
      has_more: false, limit: 50 }
    : { conversations: [{ conversation_id: 'A', title: '新会话甲', message_count: 1 }],
      has_more: true, next_before_conversation_id: 'cursor-B', limit: 50 });
  try {
    await render();
    await click('加载更早会话');
    expect(host.querySelectorAll('.conversation-row')).toHaveLength(2);
    const before = vi.mocked(client.listConversations).mock.calls.length;
    await notifyDataChanged();
    expect(vi.mocked(client.listConversations).mock.calls.length).toBeGreaterThan(before);
    expect(host.querySelectorAll('.conversation-row')).toHaveLength(2);
    expect(host.querySelector('.conversation-list')?.textContent).toContain('旧会话乙');
  } finally { await act(async () => root.unmount()); }
});

it('首页附件菜单收起后，即使没有尺寸通知也释放预留空间', async () => {
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} });
  const { host, root, render } = setup();
  try {
    await render(null);
    const area = host.querySelector<HTMLElement>('.chat-composer-region')!;
    const menu = area.querySelector<HTMLDetailsElement>('.attachment-menu')!;
    const panel = menu.querySelector<HTMLElement>('.attachment-menu-actions')!;
    Object.defineProperty(panel, 'offsetHeight', { get: () => menu.open ? 100 : 0 });
    vi.spyOn(panel, 'getBoundingClientRect').mockReturnValue(new DOMRect(0, 0, 180, 100));
    menu.open = true;
    menu.dispatchEvent(new Event('toggle'));
    expect(area.style.getPropertyValue('--menu-space')).toContain('100px');
    menu.open = false;
    menu.dispatchEvent(new Event('toggle'));
    expect(area.style.getPropertyValue('--menu-space')).toBe('0px');
  } finally { await act(async () => root.unmount()); }
});

it('子组件正文增长时跟随底部，用户上翻后保留位置，回到底部后恢复跟随', async () => {
  const resized: Array<() => void> = [], disconnected = vi.fn();
  vi.stubGlobal('ResizeObserver', class {
    constructor(callback: () => void) { resized.push(callback); }
    observe() {}
    disconnect = disconnected;
  });
  const { host, root, render } = setup();
  try {
    await render();
    const viewport = host.querySelector<HTMLDivElement>('.messages')!;
    let height = 1000, top = 600;
    Object.defineProperties(viewport, {
      clientHeight: { configurable: true, get: () => 400 },
      scrollHeight: { configurable: true, get: () => height },
      scrollTop: { configurable: true, get: () => top,
        set: (value: number) => { top = Math.max(0, Math.min(value, height - 400)); } }
    });
    await act(async () => viewport.dispatchEvent(new Event('scroll')));
    // 流式子组件改变高度，不刷新父级消息列表，也不生成第二条消息。
    height = 1200;
    await act(async () => resized.forEach(notify => notify()));
    expect(viewport.scrollTop).toBe(800);
    viewport.scrollTop = 400;
    await act(async () => viewport.dispatchEvent(new Event('scroll')));
    height = 1400;
    await act(async () => resized.forEach(notify => notify()));
    expect(viewport.scrollTop).toBe(400);
    viewport.scrollTop = 1000;
    await act(async () => viewport.dispatchEvent(new Event('scroll')));
    height = 1600;
    await act(async () => resized.forEach(notify => notify()));
    expect(viewport.scrollTop).toBe(1200);
  } finally { await act(async () => root.unmount()); }
  expect(disconnected).toHaveBeenCalled();
});

it('加载更早消息后按原锚点补偿新增内容高度，不把阅读位置跳到底部', async () => {
  const { read, host, root, render, click } = setup();
  read.mockImplementation(async (id, before) => before ? {
    ...detail(id, [message('old'), message(id)]), messages_has_more: false, next_before_message_id: null
  } : { ...detail(id), messages_has_more: true, next_before_message_id: 'older-cursor' });
  try {
    await render();
    const viewport = host.querySelector<HTMLDivElement>('.messages')!;
    Object.defineProperty(viewport, 'scrollHeight', { configurable: true,
      get: () => viewport.querySelectorAll('.message').length * 100 });
    viewport.scrollTop = 25;
    await click('加载更早消息');
    expect(host.querySelectorAll('.messages .message')).toHaveLength(2);
    expect(viewport.scrollTop).toBe(125);
  } finally { await act(async () => root.unmount()); }
});

it('数据刷新按当前权限重读已加载历史页，不用首页覆盖旧阅读窗口', async () => {
  const { read, host, root, render, click } = setup();
  read.mockImplementation(async (conversationId, before) => before
    ? { ...detail(conversationId, [message('old')]), messages_has_more: false, next_before_message_id: null }
    : { ...detail(conversationId, [message('latest')]), messages_has_more: true,
      next_before_message_id: 'older-cursor' });
  try {
    await render();
    await click('加载更早消息');
    expect(host.querySelectorAll('.messages .message')).toHaveLength(2);
    const olderCalls = read.mock.calls.filter(([, before]) => before === 'older-cursor').length;
    await notifyDataChanged();
    expect(read.mock.calls.filter(([, before]) => before === 'older-cursor')).toHaveLength(olderCalls + 1);
    expect(host.querySelectorAll('.messages .message')).toHaveLength(2);
    expect(host.querySelector('.messages')?.textContent).toContain('会话old的回答');
  } finally { await act(async () => root.unmount()); }
});

it.each([110, 1200])('%s 条历史中追加消息只延伸新端，预读前缀仍能连续翻页', async total => {
  const { read, host, root, render, click } = setup();
  const record = (index: number): ConversationMessage => ({ ...message(String(index)),
    role: 'user', citation_count: 0, text: `消息${index}` });
  // 首页保持真实的 100 条窗口；短历史页足以证明预读后继续翻页不会跳过消息。
  const historyPageSize = 8;
  const records = Array.from({ length: total }, (_, index) => record(index + 1));
  read.mockImplementation(async (id, before, _key, _signal, limit = 100) => {
    const end = before ? records.findIndex(item => item.message_id === before) : records.length;
    if (end < 0) throw Error('消息替身收到不存在的游标');
    const pageLimit = before ? Math.min(historyPageSize, limit) : limit;
    const start = Math.max(0, end - pageLimit);
    const page = records.slice(start, end);
    return { ...detail(id, page), message_refs: page.map(({ message_id, role, finish_reason, citation_count, task_count }) =>
      ({ message_id, role, finish_reason, citation_count, task_count })),
      message_limit: pageLimit, messages_has_more: start > 0,
      next_before_message_id: start > 0 ? page[0].message_id : null };
  });
  const shown = () => [...host.querySelectorAll('.messages .message-text')].map(item => item.textContent);
  try {
    await render();
    const counts = [shown().length];
    for (let turn = 0; turn < 2; turn += 1) {
      records.push(record(records.length + 1), record(records.length + 2));
      await notifyDataChanged(); counts.push(shown().length);
    }
    expect(counts).toEqual([100, 102, 104]);
    let first = total - 100;
    expect(shown()).toEqual(records.slice(first).map(item => item.text));
    for (let page = 0; page < 2 && first > 0; page += 1) {
      const cursor = records[first].message_id;
      await click('加载更早消息');
      expect(read).toHaveBeenLastCalledWith('A', cursor, undefined, expect.any(AbortSignal));
      first = Math.max(0, first - historyPageSize);
      expect(shown()).toEqual(records.slice(first).map(item => item.text));
    }
    expect(Boolean(host.querySelector('.messages-load-more'))).toBe(first > 0);
  } finally { await act(async () => root.unmount()); }
});

it('权限变化导致旧历史重新授权失败时，刷新不能回显原有正文', async () => {
  const { read, host, root, render, click } = setup();
  read.mockImplementation(async (conversationId, before) => before
    ? { ...detail(conversationId, [message('old')]), messages_has_more: false, next_before_message_id: null }
    : { ...detail(conversationId, [message('latest')]), messages_has_more: true,
      next_before_message_id: 'older-cursor' });
  try {
    await render(); await click('加载更早消息');
    expect(host.textContent).toContain('会话old的回答');
    read.mockImplementation(async (conversationId, before) => {
      if (before) throw new BusinessWorkbenchApiError('旧历史来源已撤权', 'PERMISSION_DENIED', '', 403);
      return { ...detail(conversationId, [message('latest')]), messages_has_more: true,
        next_before_message_id: 'older-cursor' };
    });
    await notifyDataChanged();
    expect(host.textContent).not.toContain('会话old的回答');
    expect(host.textContent).toContain('旧历史来源已撤权');
  } finally { await act(async () => root.unmount()); }
});

it('错误的会话身份或重复游标不会把外部消息并入历史', async () => {
  const { read, host, root, render, click } = setup();
  read.mockImplementation(async (id, before) => before
    ? { ...detail('B', [message('foreign')]), messages_has_more: false }
    : { ...detail(id), messages_has_more: true, next_before_message_id: 'older-cursor' });
  try {
    await render();
    await click('加载更早消息');
    expect(host.querySelector('.messages')?.textContent).not.toContain('会话foreign的回答');
    expect(host.textContent).toContain('历史消息分页游标异常');
  } finally { await act(async () => root.unmount()); }
});

it('重新授权历史遇到循环游标后停止，不无限循环或交付不完整窗口', async () => {
  const { read, host, root, render, click } = setup();
  let revalidating = false;
  const from = (id: string, name: string, next: string) => ({
    ...detail(id, [message(name)]), messages_has_more: true, next_before_message_id: next
  });
  read.mockImplementation(async (id, before) => {
    if (!before) return from(id, 'latest', 'cursor-A');
    if (!revalidating) return { ...detail(id, [message('old')]), messages_has_more: false };
    return before === 'cursor-A' ? from(id, 'middle', 'cursor-B') : from(id, 'loop', 'cursor-A');
  });
  try {
    await render(); await click('加载更早消息');
    expect(host.textContent).toContain('会话old的回答');
    revalidating = true;
    await notifyDataChanged();
    expect(host.textContent).not.toContain('会话old的回答');
    expect(host.textContent).toContain('历史消息分页游标异常');
    expect(read.mock.calls.filter(([, before]) => before === 'cursor-B')).toHaveLength(1);
  } finally { await act(async () => root.unmount()); }
});

it('手动翻阅历史遇到往返循环游标时保留已加载消息并报告错误', async () => {
  const { read, host, root, render, click } = setup();
  read.mockImplementation(async (id, before) => {
    if (!before) return { ...detail(id, [message('latest')]), messages_has_more: true,
      next_before_message_id: 'cursor-A' };
    if (before === 'cursor-A') return { ...detail(id, [message('middle')]),
      messages_has_more: true, next_before_message_id: 'cursor-B' };
    return { ...detail(id, [message('loop')]), messages_has_more: true, next_before_message_id: 'cursor-A' };
  });
  try {
    await render();
    await click('加载更早消息');
    expect(host.querySelector('.messages')?.textContent).toContain('会话middle的回答');
    await click('加载更早消息');
    expect(read.mock.calls.filter(([, before]) => Boolean(before))).toHaveLength(2);
    expect(host.textContent).toContain('历史消息分页游标异常');
    expect(host.querySelector('.messages')?.textContent).toContain('会话middle的回答');
    expect(host.querySelector('.messages')?.textContent).not.toContain('会话loop的回答');
  } finally { await act(async () => root.unmount()); }
});

it.each(['conversation', 'message'] as const)('%s 首页标记有更多页却缺失游标时提示读取错误', async kind => {
  const { client, read, host, root, render } = setup();
  if (kind === 'conversation') vi.mocked(client.listConversations).mockResolvedValue({
    conversations: [{ conversation_id: 'A', title: '未完成目录', message_count: 1 }],
    has_more: true, next_before_conversation_id: null, limit: 50
  });
  else read.mockResolvedValue({
    ...detail('A'), messages_has_more: true, next_before_message_id: null
  });
  try {
    await render();
    expect(host.textContent).toContain(kind === 'conversation' ? '会话目录缺少有效的下一页游标'
      : '历史消息缺少有效的下一页游标');
    if (kind === 'conversation') expect(host.querySelector('.messages')?.textContent).toContain('会话A的回答');
    else expect(host.querySelector('.messages')?.textContent).not.toContain('会话A的回答');
  } finally { await act(async () => root.unmount()); }
});

it('历史续页失败在会话切换后不把旧错误写入新对话', async () => {
  const { read, host, root, render, click } = setup();
  let failOlder!: (reason: Error) => void;
  read.mockImplementation(async (id, before) => {
    if (before) return new Promise((_resolve, reject) => { failOlder = reject; });
    return { ...detail(id), messages_has_more: id === 'A', next_before_message_id: id === 'A' ? 'older-A' : null };
  });
  try {
    await render(); await click('加载更早消息'); await click('会话乙');
    await act(async () => failOlder(new BusinessWorkbenchApiError('旧历史续页失败', 'INTERNAL_ERROR', '', 500)));
    expect(host.querySelector('.messages')?.textContent).toContain('会话B的回答');
    expect(host.textContent).not.toContain('旧历史续页失败');
  } finally { await act(async () => root.unmount()); }
});

it.each(['text', 'citation_count', 'task_ref'] as const)('同一消息的 %s 变化清除已读引用并拒绝先前挂起的响应', async changedField => {
  const { client, read, readCitations, host, root, render, click } = setup();
  vi.stubGlobal('IntersectionObserver', class { observe() {} disconnect() {} });
  const original = message('A');
  let changed = false;
  vi.spyOn(client, 'sendMessage').mockImplementation(async () => {
    changed = true;
    return { conversation_id: 'A', message_id: 'reply-new', finish_reason: 'completed' };
  });
  read.mockImplementation(async id => detail(id, [changed ? { ...original,
    ...(changedField === 'text' ? { text: '核对后的新回答' } : changedField === 'citation_count'
      ? { citation_count: 2 } : { display: { cards: [{ card_ref: 'task-card', title: '任务',
        text: '处理项目资料', task_ref: 'task-new', task_round_number: 2 }] } })
  } : original]));
  try {
    await render(); await click('查看 1 处引用');
    expect(host.querySelector('.citation-list:not([hidden])')?.textContent).toContain('项目预算为120万元。');
    let finishOld!: (value: ConversationCitations) => void;
    readCitations.mockImplementationOnce(() => new Promise(resolve => { finishOld = resolve; }));
    await click('查看 1 处引用');
    await act(async () => {
      const input = host.querySelector('textarea')!;
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(input, '核对新内容');
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await act(async () => host.querySelector<HTMLButtonElement>('.send-button')!.click());
    expect(changed).toBe(true);
    expect(host.querySelector('.citation-list:not([hidden])')).toBeNull();
    const label = changedField === 'citation_count' ? '查看 2 处引用' : '查看 1 处引用';
    const citationButton = [...host.querySelectorAll<HTMLButtonElement>('button')]
      .find(button => button.textContent === label);
    if (changedField === 'task_ref') expect(citationButton).toBeUndefined();
    else expect(citationButton?.disabled).toBe(false);
    await act(async () => finishOld(citations('内容变更前的迟到引用')));
    expect(host.querySelector('.citation-list:not([hidden])')).toBeNull();
    expect(host.textContent).not.toContain('内容变更前的迟到引用');
  } finally { await act(async () => root.unmount()); }
});

it('同条引用并列展示可读摘录和模型解读，无摘录时只显示已有解读', async () => {
  const { root, host, render, click, read, readCitations } = setup();
  const original = citations('{"cells": 业务字段示例，并非表格编码。');
  const sources = ['quote', 'interpretation'].map((kind, index) => ({
    ...original.citations[0], citation_id: kind, interpretation: `当次模型解读 ${index + 1}`,
    quote: kind === 'interpretation' ? null : original.citations[0].quote,
    locator: JSON.stringify({ locator_kind: 'attachment', method: 'visual', page: 1 }),
  }));
  read.mockResolvedValue(detail('A', [{ ...message('A'), citation_count: sources.length }]));
  readCitations.mockResolvedValue({ ...original, citation_count: sources.length, citations: sources,
    citation_presentations: [] });
  try {
    await render(); await click('查看 2 处引用');
    const rows = [...host.querySelectorAll('[data-citation]')];
    expect(rows.map(row => [...row.querySelectorAll('blockquote')].map(item => item.textContent))).toEqual([
      ['当次模型解读 1', '{"cells": 业务字段示例，并非表格编码。'],
      ['当次模型解读 2'],
    ]);
    for (const row of rows.slice(0, 1)) {
      expect([...row.querySelectorAll('.muted')].map(item => item.textContent)).toEqual(['模型解读', '原文摘录']);
    }
  } finally { await act(async () => root.unmount()); }
});

it('普通消息首次点正文编号按需核权并打开证据，失权清除且迟到回执不能进入另一会话', async () => {
  const { client, root, host, render, read, readCitations } = setup();
  const denied = new BusinessWorkbenchApiError('当前无法读取此附件。', 'ATTACHMENT_FORBIDDEN', '', 403);
  const protectedSources: ConversationCitations = { ...citations('截图中的识别文字'), citation_count: 2,
    citations: [{ ...citations('截图中的识别文字').citations[0], source_label: '截图.png',
      locator: JSON.stringify({ locator_kind: 'attachment', method: 'ocr', page: 1 }) },
    { ...citations('').citations[0], citation_id: 'visual-A', source_label: '截图.png', quote: null,
      interpretation: '当次保存的模型解读', locator: JSON.stringify({ locator_kind: 'attachment', method: 'visual', page: 1 }) }] };
  read.mockImplementation(async id => detail(id, [{ ...message(id), text: `会话${id}的回答[^1][^2]`, citation_count: 2 }]));
  const first = deferred<ConversationCitations>(), access = deferred<Awaited<ReturnType<typeof client.attachmentMetadata>>>();
  readCitations.mockReturnValueOnce(first.promise).mockRejectedValueOnce(denied);
  const metadata = vi.spyOn(client, 'attachmentMetadata').mockReturnValueOnce(access.promise);
  const original = vi.spyOn(client, 'attachmentFile');
  mockDialogMethods();
  try {
    await render();
    expect(readCitations).not.toHaveBeenCalled(); expect(metadata).not.toHaveBeenCalled();
    const trigger = host.querySelector<HTMLAnchorElement>('a[href="#citation-1"]');
    expect(trigger).not.toBeNull();
    await act(async () => { trigger!.focus(); trigger!.click(); });
    const latestTrigger = host.querySelector<HTMLAnchorElement>('a[href="#citation-2"]')!;
    await act(async () => { latestTrigger.focus(); latestTrigger.click(); });
    expect(readCitations).toHaveBeenCalledWith('A', 'reply-A');
    expect(readCitations).toHaveBeenCalledOnce();
    expect(host.querySelector('.attachment-preview')).toBeNull();
    expect(metadata).not.toHaveBeenCalled(); expect(original).not.toHaveBeenCalled();
    await act(async () => first.resolve(protectedSources));
    expect(host.querySelector('.attachment-preview')).not.toBeNull();
    expect(host.querySelector('.attachment-preview nav [aria-pressed="true"]')?.textContent).toBe('[2]');
    expect(host.textContent).toContain('截图中的识别文字');
    expect(host.textContent).toContain('当次保存的模型解读');
    expect(metadata).toHaveBeenCalledOnce();
    await act(async () => access.reject(denied));
    expect(readCitations).toHaveBeenCalledTimes(2);
    expect(host.textContent).not.toContain('截图中的识别文字');
    expect(host.textContent).not.toContain('当次保存的模型解读');
    expect(host.querySelector('.attachment-preview')).toBeNull();
    expect(document.activeElement).toBe(latestTrigger);
    const late = deferred<ConversationCitations>();
    readCitations.mockReturnValueOnce(late.promise);
    await act(async () => host.querySelector<HTMLAnchorElement>('a[href="#citation-1"]')!.click());
    await render('B');
    await act(async () => late.resolve(protectedSources));
    expect(host.textContent).toContain('会话B的回答');
    expect(host.textContent).not.toContain('截图中的识别文字');
    expect(host.textContent).not.toContain('当次保存的模型解读');
    expect(metadata).toHaveBeenCalledOnce(); expect(original).not.toHaveBeenCalled();
  } finally {
    await act(async () => root.unmount());
  }
});

it('发送后的同一历史消息对象重建保留已展开引用，权限广播立即清除并拒绝旧引用响应', async () => {
  const { client, read, readCitations, host, root, render, click } = setup();
  vi.spyOn(client, 'sendMessage').mockResolvedValue({ conversation_id: 'A', message_id: 'reply-new', finish_reason: 'completed' });
  read.mockImplementation(async (id, _before, key) => ({ ...detail(id), ...(key ? { submission: {
    accepted_at: '2026-10-09T00:00:13Z', status: 'completed' as const,
    assistant_message_id: 'reply-new', user_message_id: 'user-new'
  }, messages: [message(id), { ...message(id), message_id: 'reply-new', text: '后续回答', citation_count: 0 }] } : {}) }));
  try {
    await render(); await click('查看 1 处引用');
    expect(host.querySelector('.citation-list:not([hidden])')?.textContent).toContain('项目预算为120万元。');
    await act(async () => {
      const input = host.querySelector('textarea')!;
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(input, '继续说明');
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await act(async () => host.querySelector<HTMLButtonElement>('.send-button')!.click());
    expect(host.querySelector('.messages')?.textContent).toContain('后续回答');
    expect(host.querySelector('.citation-list:not([hidden])')?.textContent).toContain('项目预算为120万元。');
    let finishOld!: (value: ConversationCitations) => void;
    readCitations.mockImplementationOnce(() => new Promise(resolve => { finishOld = resolve; }));
    await click('查看 1 处引用');
    await act(async () => {
      const channel = new BroadcastChannel('lyraflock-workbench-data'); channel.postMessage('access_changed'); channel.close();
    });
    expect(host.querySelector('.citation-list:not([hidden])')).toBeNull();
    await act(async () => finishOld(citations('旧权限下迟到的引用')));
    expect(host.textContent).not.toContain('旧权限下迟到的引用');
    expect(host.querySelector('.citation-list:not([hidden])')).toBeNull();
  } finally { await act(async () => root.unmount()); }
});

it('待答任务不劫持底部输入，普通问题独立提交且不需要读取待答目录', async () => {
  const { client, tasks, host, root, render } = setup();
  tasks.mockResolvedValue({ items: [waitingTask('task_first'), waitingTask('task_second')] });
  const send = vi.spyOn(client, 'sendMessage').mockResolvedValue({ conversation_id: 'A',
    message_id: 'normal-question', finish_reason: 'task_handoff' });
  try {
    await render(); await typeQuestion(host, '这些选项有什么区别？');
    expect(host.querySelector('[aria-label="本次输入目标"]')).toBeNull();
    await act(async () => host.querySelector<HTMLButtonElement>('.send-button')!.click());
    expect(send.mock.calls[0][1]).toBe('这些选项有什么区别？');
    expect(send.mock.calls[0][4]).toEqual({ kind: 'new_task' });
    expect(tasks).not.toHaveBeenCalled();
  } finally { await act(async () => root.unmount()); }
});
