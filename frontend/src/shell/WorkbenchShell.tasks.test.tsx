/** 使用真实应用壳、路由和资源读取验证刷新、导航及登录身份之间的隔离。 */
// @vitest-environment jsdom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { mockBroadcastChannels } from '../shared/browser.test-support';
import { selectTaskView } from '../tasks/taskView.test-support';
import { BusinessWorkbenchApiClient, BusinessWorkbenchApiError, type BootstrapData, type ConversationDetail,
  type TaskHistoryEvents, type TaskProgress, type TaskResult, type TaskRound, type TaskSummary } from '../api/client';
import { readMessageSubmissionRecovery, saveMessageSubmissionRecovery } from '../chat/messageSubmissionRecovery';
import { WorkbenchShell } from './WorkbenchShell';

const task = (id: string): TaskSummary => ({ task_ref: id, conversation_id: 'conversation-current',
  goal: `任务${id}的目标`, state: 'completed', revision: 4, round_number: 1, model_calls: 1, tool_calls: 0,
  created_at: '2026-10-09T00:00:12.123456Z', updated_at: '2026-10-09T00:00:39Z' });
const result = (id: string): TaskResult => ({ task_ref: id, state: 'completed', outputs: [{ kind: 'message' as const, output_ref: 'out_answer', markdown: `任务${id}的回答` }],
  citations: [], limitations: [] });
const round = (id: string): TaskRound => ({ task_ref: id, round_number: 1, revision: 4, is_current: true,
  state: 'completed', result: result(id) });
const progress = (id: string, updates: Partial<TaskProgress> = {}): TaskProgress => ({
  task_ref: id, conversation_id: 'conversation-current', goal: `任务${id}的目标`, state: 'completed', revision: 4,
  round_number: 1, model_calls: 1, tool_calls: 0, created_at: '2026-10-09T00:00:12.123456Z',
  updated_at: '2026-10-09T00:00:39Z', requires_input: false, events_truncated: false,
  events: [{ sequence: 1, round_number: 1, kind: 'model', state: 'completed',
    created_at: '2026-10-09T00:00:39Z', completed_at: '2026-10-09T00:00:39Z' }], ...updates
});

function deferred<Value>() {
  let resolve!: (value: Value) => void;
  let reject!: (reason: Error) => void;
  const promise = new Promise<Value>((done, fail) => { resolve = done; reject = fail; });
  return { promise, resolve, reject };
}

function setup() {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  mockBroadcastChannels();
  const observers: { callback: (entries: { isIntersecting: boolean }[]) => void; node?: Element }[] = [];
  vi.stubGlobal('IntersectionObserver', class {
    readonly observation: typeof observers[number];
    constructor(callback: (entries: { isIntersecting: boolean }[]) => void) {
      this.observation = { callback }; observers.push(this.observation);
    }
    observe(node: Element) { this.observation.node = node; }
    disconnect() { this.observation.node = undefined; }
  });
  const client = new BusinessWorkbenchApiClient();
  const bootstrap: BootstrapData = { display_timezone: 'Asia/Shanghai', status: 'ready',
    username: 'developer', csrf_header: 'X-Workbench-CSRF', csrf_token: 'test-csrf', knowledge_configured: false,
    knowledge_query_available: false, limited_reasons: [], capabilities: { catalog_ref: 'test', summary: '', items: [] },
    readiness: { status: 'ready', checks: [] } };
  vi.spyOn(client, 'bootstrap').mockResolvedValue(bootstrap);
  vi.spyOn(client, 'mcpPreferences').mockResolvedValue({ plugin_ids: [] });
  vi.spyOn(client, 'listConversations').mockResolvedValue({ conversations: [{ conversation_id: 'conversation-current',
    title: '当前对话', last_message_preview: '当前对话', message_count: 1 }], has_more: false, limit: 50 });
  vi.spyOn(client, 'readConversation').mockResolvedValue({ conversation_id: 'conversation-current',
    context_snapshot_ref: 'context', context_snapshot_hash: 'hash', audit_ref: 'audit', message_limit: 100,
    messages_has_more: false, next_before_message_id: null, messages: [{ message_id: 'task-message',
      role: 'assistant', text: '任务已受理', finish_reason: 'task_handoff', citation_count: 0, task_count: 1,
      display: { cards: [{ card_ref: 'task-card', title: '任务', text: '查看资料处理结果。', task_ref: 'A',
        task_round_number: 1 }] } }] });
  vi.spyOn(client, 'messageFeedback').mockResolvedValue({ conversation_id: 'A', created_at: '2026-10-09T00:00:00Z', trace_id: null });
  const list = vi.spyOn(client, 'tasks').mockResolvedValue({ items: [task('B'), task('A')] });
  const readProgress = vi.spyOn(client, 'taskProgress').mockImplementation(async id => progress(id));
  const readRound = vi.spyOn(client, 'taskRound').mockImplementation(async id => round(id));
  vi.spyOn(client, 'taskHistory').mockImplementation(async id => ({
    task_ref: id, current_round: 1, revision: 4, total_usage: null, items: [] }));
  const readEvents = vi.spyOn(client, 'taskHistoryEvents').mockImplementation(async id => ({
    task_ref: id, round_number: 1, revision: 4, items: progress(id).events }));
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host);
  const render = (currentClient = client) => act(async () => root.render(<WorkbenchShell client={currentClient} accountControls={null} />));
  const selectTask = (id: string) => act(async () => {
    const button = [...host.querySelectorAll<HTMLButtonElement>('.task-list button')]
      .find(item => item.querySelector('strong')?.textContent === task(id).goal);
    expect(button).toBeTruthy(); button!.click();
  });
  return { client, bootstrap, observers, list, readProgress, readRound, readEvents, host, root, render, selectTask };
}

afterEach(() => {
  vi.restoreAllMocks(); vi.unstubAllGlobals(); sessionStorage.clear(); document.body.replaceChildren();
  window.history.replaceState(null, '', '/');
});

const conversationDetail = (id: string, text = `对话${id}的回答`): ConversationDetail => ({ conversation_id: id,
  context_snapshot_ref: 'context', context_snapshot_hash: 'hash', audit_ref: 'audit', message_limit: 100,
  messages_has_more: false, next_before_message_id: null, messages: [{ message_id: `message-${id}`,
    role: 'assistant', text, finish_reason: 'completed', citation_count: 0, task_count: 0 }] });

function conversations(client: BusinessWorkbenchApiClient, ids: string[]) {
  vi.spyOn(client, 'listConversations').mockResolvedValue({ conversations: ids.map(id => ({
    conversation_id: id, title: `对话${id}`, message_count: 1 })), has_more: false, limit: 50 });
  vi.spyOn(client, 'readConversation').mockImplementation(async id => conversationDetail(id));
  vi.spyOn(client, 'tasks').mockResolvedValue({ items: [] });
  vi.spyOn(client, 'messageFeedback').mockResolvedValue({ conversation_id: 'A', created_at: '2026-10-09T00:00:00Z', trace_id: null });
}

async function click(host: HTMLElement, label: string, selector = 'button') {
  await act(async () => {
    const control = [...host.querySelectorAll<HTMLElement>(selector)].find(item => item.textContent?.trim() === label);
    expect(control).toBeTruthy(); control!.click();
  });
}

async function selectConversation(host: HTMLElement, id: string) {
  await act(async () => {
    const button = [...host.querySelectorAll<HTMLButtonElement>('.conversation-item')]
      .find(item => item.querySelector('strong')?.textContent === `对话${id}`);
    expect(button).toBeTruthy(); button!.click();
  });
}

async function typeQuestion(host: HTMLElement, value: string) {
  await act(async () => {
    const input = host.querySelector<HTMLTextAreaElement>('textarea')!;
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(input, value);
    input.dispatchEvent(new Event('input', { bubbles: true }));
  });
}

async function history(action: 'back' | 'forward') {
  await act(async () => {
    const changed = new Promise<void>(resolve => window.addEventListener('popstate', () => resolve(), { once: true }));
    window.history[action](); await changed;
  });
}

async function authenticate(client: BusinessWorkbenchApiClient, username: string) {
  const previousFetch = globalThis.fetch;
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ account_ref: username, capabilities: ['view', 'import', 'build', 'review_evaluation', 'confirm_use', 'configure_space_use', 'activate', 'recycle_restore', 'permanent_delete', 'share_source'], authorization_revision: 1, organization_context_ref: 'org_fixture', department_ref: 'department_fixture', role: 'platform_admin' as const, username, csrf_header: 'X-Workbench-CSRF',
    csrf_token: 'test-csrf', expires_at: 1800000000, idle_expires_at: 1800000000 }), { status: 200 })));
  try { await client.session(); }
  finally { vi.stubGlobal('fetch', previousFetch); }
}

it('选择、返回聊天与真正重新挂载都恢复URL会话，目录之外的引用直接重新授权', async () => {
  const first = setup();
  conversations(first.client, ['A', 'B']);
  try {
    await first.render();
    await selectConversation(first.host, 'B');
    expect(window.location.hash).toBe('#/chat?conversation_id=B');
    await click(first.host, '任务中心', '.primary-links a');
    expect(window.location.hash).toBe('#/tasks');
    await click(first.host, '工作台', '.primary-links a');
    expect(window.location.hash).toBe('#/chat?conversation_id=B');
    expect(first.host.querySelector('.messages')?.textContent).toContain('对话B的回答');
  } finally { await act(async () => first.root.unmount()); }
  const reopened = setup();
  conversations(reopened.client, ['A']);
  const directory = deferred<Awaited<ReturnType<BusinessWorkbenchApiClient['listConversations']>>>();
  vi.mocked(reopened.client.listConversations).mockReturnValueOnce(directory.promise);
  try {
    await reopened.render();
    expect(vi.mocked(reopened.client.readConversation).mock.calls.map(call => call[0])).toEqual(['B']);
    expect(reopened.host.querySelector('.messages')?.textContent).toContain('对话B的回答');
    expect(window.location.hash).toBe('#/chat?conversation_id=B');
    await act(async () => directory.resolve({ conversations: [{ conversation_id: 'A', title: '对话A', message_count: 1 }],
      has_more: true, next_before_conversation_id: 'A', limit: 50 }));
    expect(reopened.client.listConversations).toHaveBeenCalledTimes(1);
    expect(vi.mocked(reopened.client.readConversation).mock.calls.map(call => call[0])).toEqual(['B']);
  } finally { await act(async () => reopened.root.unmount()); }
});

it('浏览器前进后退只读取目标一次，历史引用404后返回空白输入', async () => {
  const { client, host, root, render } = setup();
  conversations(client, ['A', 'B']);
  const read = vi.mocked(client.readConversation);
  try {
    await render();
    await selectConversation(host, 'B');
    await selectConversation(host, 'A');
    await history('back');
    expect(window.location.hash).toBe('#/chat?conversation_id=B');
    expect(host.querySelector('.messages')?.textContent).toContain('对话B的回答');
    await history('forward');
    expect(window.location.hash).toBe('#/chat?conversation_id=A');
    expect(read.mock.calls.map(call => call[0])).toEqual(['B', 'A', 'B', 'A']);
    read.mockImplementation(async id => {
      if (id === 'B') throw new BusinessWorkbenchApiError('原对话已不可访问', 'CONVERSATION_NOT_FOUND', '', 404);
      return conversationDetail(id);
    });
    vi.mocked(client.listConversations).mockResolvedValue({ conversations: ['B', 'A'].map(id => ({
      conversation_id: id, title: `对话${id}`, message_count: 1 })), has_more: false, limit: 50 });
    await history('back');
    expect(window.location.hash).toBe('#/chat');
    expect(read.mock.calls.slice(4).map(call => call[0])).toEqual(['B']);
    expect(host.querySelector('.conversation-row.active')).toBeNull();
    expect(host.querySelector<HTMLTextAreaElement>('textarea')?.disabled).toBe(false);
    expect(host.textContent).toContain('原对话已不可访问');
  } finally { await act(async () => root.unmount()); }
});

it.each(['visibility', 'general', 'tasks_changed'] as const)('%s 重授权确认当前会话不存在后清除URL与发送目标', async trigger => {
  const { client, host, root, render } = setup();
  await authenticate(client, 'alice'); conversations(client, ['A']);
  window.history.replaceState(null, '', '#/chat?conversation_id=A');
  try {
    await render();
    await typeQuestion(host, '已删除会话的草稿');
    expect(window.location.hash).toBe('#/chat?conversation_id=A');
    vi.mocked(client.listConversations).mockResolvedValue({ conversations: [], has_more: false, limit: 50 });
    vi.mocked(client.readConversation).mockRejectedValue(new BusinessWorkbenchApiError(
      '原对话已不可访问', 'CONVERSATION_NOT_FOUND', '', 404));
    if (trigger === 'visibility') {
      const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(true);
      await act(async () => document.dispatchEvent(new Event('visibilitychange')));
      hidden.mockReturnValue(false);
      await act(async () => document.dispatchEvent(new Event('visibilitychange')));
    } else {
      await act(async () => {
        const channel = new BroadcastChannel(trigger === 'general' ? 'lyraflock-workbench-data' : 'lyraflock-workbench-task-list');
        channel.postMessage(trigger === 'general' ? 'changed'
          : { kind: 'tasks_changed', account: 'alice:1', conversationId: 'A' });
        channel.close();
      });
    }
    expect(host.textContent).toContain('原对话已不可访问');
    expect(host.querySelector<HTMLTextAreaElement>('textarea')?.disabled).toBe(false);
    expect(host.querySelector<HTMLTextAreaElement>('textarea')?.value).toBe('');
    expect(window.location.hash).toBe('#/chat');
    expect(vi.mocked(client.readConversation).mock.calls.map(call => call[0])).toEqual(['A', 'A']);
  } finally { await act(async () => root.unmount()); }
});

it.each(['success', 'failure', 'history_unavailable'] as const)(
  '执行期间可新建、切换会话及前进后退，迟到%s只结算原提交', async outcome => {
  window.history.replaceState(null, '', '#/chat?conversation_id=B');
  const { client, host, root, render } = setup();
  await authenticate(client, 'alice'); conversations(client, ['A', 'B']);
  const submitted = deferred<Awaited<ReturnType<BusinessWorkbenchApiClient['sendMessage']>>>();
  const send = vi.spyOn(client, 'sendMessage').mockImplementation(() => submitted.promise);
  const create = vi.spyOn(client, 'createConversation').mockResolvedValue({
    conversation_id: 'C', context_snapshot_ref: 'context-C', context_snapshot_hash: 'hash-C', audit_ref: 'audit-C'
  });
  const remove = vi.spyOn(client, 'deleteConversation');
  try {
    await render();
    await typeQuestion(host, 'B的既有草稿');
    await selectConversation(host, 'A');
    await typeQuestion(host, '原提交的问题');
    await act(async () => host.querySelector<HTMLButtonElement>('.send-button')!.click());
    expect(send).toHaveBeenCalledTimes(1);
    await history('back');
    expect(window.location.hash).toBe('#/chat?conversation_id=B');
    expect(host.querySelector('.messages')?.textContent).toContain('对话B的回答');
    expect(host.querySelector('.messages')?.textContent).not.toContain('原提交的问题');
    expect(host.querySelector<HTMLTextAreaElement>('textarea')?.value).toBe('B的既有草稿');
    expect(host.textContent).toContain('另一对话的消息正在处理');
    expect([...host.querySelectorAll<HTMLButtonElement>('.conversation-item')].every(button => !button.disabled)).toBe(true);
    await selectConversation(host, 'A');
    expect(host.querySelector('.messages')?.textContent).toContain('原提交的问题');
    await click(host, '新建对话');
    expect(create).not.toHaveBeenCalled();
    expect(window.location.hash).toBe('#/chat');
    expect(host.querySelector('.conversation-row.active')).toBeNull();
    expect(host.querySelector('.messages')?.textContent).not.toContain('原提交的问题');
    expect(readMessageSubmissionRecovery('alice:1')?.conversationId).toBe('A');
    await selectConversation(host, 'B');
    await act(async () => {
      const channel = new BroadcastChannel('lyraflock-workbench-data'); channel.postMessage('changed'); channel.close();
    });
    expect(window.location.hash).toBe('#/chat?conversation_id=B');
    if (outcome === 'history_unavailable') {
      await selectConversation(host, 'A');
      vi.mocked(client.readConversation).mockRejectedValueOnce(
        new BusinessWorkbenchApiError('完成后的正文读取失败', 'INTERNAL_ERROR', '', 503));
    }
    await act(async () => {
      if (outcome === 'failure') submitted.reject(new BusinessWorkbenchApiError('回包丢失', 'INTERNAL_ERROR', '', 503));
      else submitted.resolve({ conversation_id: 'A', message_id: 'done', finish_reason: 'task_handoff' });
    });
    if (outcome === 'failure') expect(readMessageSubmissionRecovery('alice:1')?.conversationId).toBe('A');
    else expect(readMessageSubmissionRecovery('alice:1')).toBeNull();
    expect(host.querySelector<HTMLTextAreaElement>('textarea')?.disabled).toBe(outcome === 'failure');
    const expectedConversation = outcome === 'history_unavailable' ? 'A' : 'B';
    expect(window.location.hash).toBe(`#/chat?conversation_id=${expectedConversation}`);
    expect(host.querySelector('.messages')?.textContent).toContain(`对话${expectedConversation}的回答`);
    const mutationButtons = [...host.querySelectorAll<HTMLButtonElement>('.delete-button')];
    expect(mutationButtons.every(button => button.disabled === (outcome === 'failure'))).toBe(true);
    expect(host.querySelector<HTMLButtonElement>('.new-chat-button')?.disabled).toBe(false);
    expect([...host.querySelectorAll<HTMLButtonElement>('.conversation-item')].every(button => !button.disabled)).toBe(true);
    if (outcome === 'failure') {
      expect(host.textContent).not.toContain('回包丢失');
      expect(host.textContent).toContain('另一对话的原提交尚待核对');
      await act(async () => mutationButtons.forEach(button => button.click()));
      expect(create).not.toHaveBeenCalled(); expect(remove).not.toHaveBeenCalled();
      await click(host, '返回原对话');
      expect(window.location.hash).toBe('#/chat?conversation_id=A');
      expect(vi.mocked(client.readConversation).mock.calls.at(-1)?.[2]).toBe(send.mock.calls[0][2]);
      await selectConversation(host, 'B');
      expect(host.querySelector<HTMLTextAreaElement>('textarea')?.value).toBe('B的既有草稿');
    } else {
      await typeQuestion(host, '已确认提交后的新草稿');
      expect(host.querySelector<HTMLTextAreaElement>('textarea')?.value).toBe('已确认提交后的新草稿');
    }
    if (outcome === 'history_unavailable') {
      expect(host.textContent).toContain('完成后的正文读取失败');
      vi.mocked(client.readConversation).mockImplementation(async id => conversationDetail(id, '重新授权后的完成回答'));
      await click(host, '重新读取本次会话');
      expect(host.querySelector('.messages')?.textContent).toContain('重新授权后的完成回答');
      expect(host.textContent).not.toContain('完成后的正文读取失败');
      expect(host.querySelector<HTMLTextAreaElement>('textarea')?.value).toBe('已确认提交后的新草稿');
      expect(vi.mocked(client.readConversation).mock.calls.at(-1)?.[2]).toBeUndefined();
    }
    expect(send).toHaveBeenCalledTimes(1);
  } finally { await act(async () => root.unmount()); }
});

it.each(['success', 'failure'] as const)('GET先确认完成而POST迟到%s时保留原协调归属，回包不能复活恢复锁', async outcome => {
  window.history.replaceState(null, '', '#/chat?conversation_id=B');
  const { client, host, root, render } = setup();
  await authenticate(client, 'alice'); conversations(client, ['A', 'B']);
  const posted = deferred<Awaited<ReturnType<BusinessWorkbenchApiClient['sendMessage']>>>();
  const send = vi.spyOn(client, 'sendMessage').mockImplementation(() => posted.promise);
  const read = vi.mocked(client.readConversation);
  try {
    await render(); await selectConversation(host, 'A'); await typeQuestion(host, '原问题');
    await act(async () => host.querySelector<HTMLButtonElement>('.send-button')!.click());
    const key = send.mock.calls[0][2];
    read.mockImplementation(async (id, _before, requestedKey) => ({ ...conversationDetail(id),
      ...(requestedKey === key ? { submission: { status: 'completed', user_message_id: 'user-A',
        assistant_message_id: 'message-A', accepted_at: '2026-10-11T00:00:00Z' } } : {}) }));
    await act(async () => {
      const channel = new BroadcastChannel('lyraflock-workbench-data'); channel.postMessage('changed'); channel.close();
    });
    expect(readMessageSubmissionRecovery('alice:1')).toBeNull();
    await history('back');
    expect(window.location.hash).toBe('#/chat?conversation_id=B');
    expect(read.mock.calls.filter(([id]) => id === 'B')).toHaveLength(2);
    expect(host.querySelector<HTMLTextAreaElement>('textarea')?.disabled).toBe(true);
    const readsBeforeReceipt = read.mock.calls.length;
    if (outcome === 'failure') read.mockRejectedValue(new BusinessWorkbenchApiError('不应再依赖补读', 'INTERNAL_ERROR', '', 503));
    await act(async () => {
      if (outcome === 'failure') posted.reject(new BusinessWorkbenchApiError('迟到回包失败', 'INTERNAL_ERROR', '', 503));
      else posted.resolve({ conversation_id: 'A', message_id: 'message-A', finish_reason: 'task_handoff' });
    });
    if (outcome === 'failure') expect(read).toHaveBeenCalledTimes(readsBeforeReceipt);
    expect(readMessageSubmissionRecovery('alice:1')).toBeNull();
    expect(host.querySelector<HTMLTextAreaElement>('textarea')?.disabled).toBe(false);
    expect(host.querySelector('.messages')?.textContent).toContain('对话B的回答');
    expect(host.textContent).not.toContain('迟到回包失败');
    expect(send).toHaveBeenCalledTimes(1);
  } finally { await act(async () => root.unmount()); }
});

it.each(['new_client', 'new_session'] as const)('%s 按新账户重新授权URL，旧正文、草稿与迟到请求不继承', async change => {
  const { client, bootstrap, host, root, render } = setup();
  await authenticate(client, 'alice'); conversations(client, ['A', 'B']);
  const late = deferred<ConversationDetail>();
  try {
    await render();
    await typeQuestion(host, 'Alice的私有草稿');
    vi.mocked(client.readConversation).mockImplementation(id => id === 'B' ? late.promise : Promise.resolve(conversationDetail(id)));
    await selectConversation(host, 'B');
    const oldSignal = vi.mocked(client.readConversation).mock.calls.at(-1)?.[3];
    const next = change === 'new_client' ? new BusinessWorkbenchApiClient() : client;
    await authenticate(next, 'bob');
    vi.spyOn(next, 'bootstrap').mockResolvedValue({ ...bootstrap, username: 'bob' });
    conversations(next, ['C', 'A']);
    const read = vi.mocked(next.readConversation).mockImplementation(async id => {
      if (id === 'B') throw new BusinessWorkbenchApiError('当前账户无此对话', 'CONVERSATION_NOT_FOUND', '', 404);
      return conversationDetail(id, `Bob的对话${id}`);
    });
    const previousReads = read.mock.calls.length;
    await render(next);
    expect(oldSignal?.aborted).toBe(true);
    expect(read.mock.calls.slice(previousReads).map(call => call[0])).toEqual(['B']);
    expect(window.location.hash).toBe('#/chat');
    await act(async () => late.resolve(conversationDetail('B', 'Alice的迟到正文')));
    expect(host.querySelector('.conversation-row.active')).toBeNull();
    expect(host.textContent).not.toContain('Alice的迟到正文');
    await selectConversation(host, 'A');
    expect(host.querySelector<HTMLTextAreaElement>('textarea')?.value).toBe('');
    expect(host.querySelector('.messages')?.textContent).toContain('Bob的对话A');
  } finally { await act(async () => root.unmount()); }
});

it.each(['in_progress', 'unavailable', 'task_projection_missing'] as const)(
  '刷新保留URL选择；返回原提交后%s只按服务端事实保留或解除身份', async state => {
  window.history.replaceState(null, '', '#/chat?conversation_id=B');
  const { client, host, root, render } = setup();
  await authenticate(client, 'alice'); conversations(client, ['B']);
  const key = `idem_business_workbench_${'a'.repeat(32)}`;
  saveMessageSubmissionRecovery('alice:1', { account: 'alice:1', conversationId: 'A', key,
    knowledge: { mode: 'auto' }, interaction: { kind: 'new_task' } });
  const read = vi.mocked(client.readConversation).mockImplementation(async id => {
    if (id !== 'A') return conversationDetail(id);
    if (state === 'unavailable') throw new BusinessWorkbenchApiError('原对话已不可访问', 'CONVERSATION_NOT_FOUND', '', 404);
    if (state === 'task_projection_missing') throw new BusinessWorkbenchApiError('关联任务投影缺失', 'TASK_NOT_FOUND', '', 404);
    return { ...conversationDetail(id), submission: { status: 'in_progress', accepted_at: '2026-10-11T00:00:00Z',
      user_message_id: null, assistant_message_id: null } };
  });
  try {
    await render();
    expect(read.mock.calls[0]?.[0]).toBe('B'); expect(read.mock.calls[0]?.[2]).toBeUndefined();
    expect(window.location.hash).toBe('#/chat?conversation_id=B');
    expect(readMessageSubmissionRecovery('alice:1')?.key).toBe(key);
    await click(host, '返回原对话');
    expect(read.mock.calls[1]?.[0]).toBe('A'); expect(read.mock.calls[1]?.[2]).toBe(key);
    if (state !== 'unavailable') {
      expect(read.mock.calls.map(call => call[0])).toEqual(['B', 'A']);
      expect(window.location.hash).toBe('#/chat?conversation_id=A');
      expect(host.querySelector<HTMLTextAreaElement>('textarea')?.disabled).toBe(true);
      expect(readMessageSubmissionRecovery('alice:1')?.key).toBe(key);
      if (state === 'task_projection_missing') expect(host.textContent).toContain('关联任务投影缺失');
    } else {
      expect(read.mock.calls.map(call => call[0])).toEqual(['B', 'A']);
      expect(window.location.hash).toBe('#/chat');
      expect(host.querySelector<HTMLTextAreaElement>('textarea')?.disabled).toBe(false);
      expect(readMessageSubmissionRecovery('alice:1')).toBeNull();
      expect(read.mock.calls[2]?.[2]).toBeUndefined();
    }
  } finally { await act(async () => root.unmount()); }
});

it('初始化失败后可在当前页面重试，不必刷新整个浏览器', async () => {
  const { client, host, root, render } = setup();
  const bootstrap = vi.mocked(client.bootstrap);
  bootstrap.mockRejectedValueOnce(new Error('初始化暂时失败'));
  try {
    await render();
    expect(host.textContent).toContain('初始化暂时失败');
    const retry = [...host.querySelectorAll<HTMLButtonElement>('button')]
      .find(button => button.textContent === '重新连接');
    expect(retry).toBeTruthy();
    await act(async () => retry!.click());
    expect(bootstrap).toHaveBeenCalledTimes(2);
    expect(host.textContent).not.toContain('初始化暂时失败');
    expect(host.querySelector<HTMLButtonElement>('.new-chat-button')?.disabled).toBe(false);
  } finally { await act(async () => root.unmount()); }
});

it('任务卡首次进度读取失败时仍可原地重试', async () => {
  window.history.replaceState(null, '', '#/chat?conversation_id=conversation-current');
  const { observers, readProgress, host, root, render } = setup();
  readProgress.mockRejectedValueOnce(new BusinessWorkbenchApiError('临时读取失败', 'INTERNAL_ERROR', '', 503));
  try {
    await render();
    await act(async () => observers.find(item => item.node?.classList.contains('task-message'))!
      .callback([{ isIntersecting: true }]));
    expect(host.textContent).toContain('临时读取失败');
    const retry = [...host.querySelectorAll<HTMLButtonElement>('.task-message button')]
      .find(button => button.textContent === '刷新任务结果');
    expect(retry).toBeTruthy();
    await act(async () => retry!.click());
    expect(readProgress).toHaveBeenCalledTimes(2);
    expect(host.textContent).toContain('任务A的回答');
  } finally { await act(async () => root.unmount()); }
});

it('聊天卡片仍在读取时点击查看任务，真实路由立即进入原任务详情并隔离卡片迟到结果', async () => {
  window.history.replaceState(null, '', '#/chat?conversation_id=conversation-current');
  const { observers, readProgress, readRound, host, root, render } = setup();
  const cardRead = deferred<TaskRound>();
  readRound.mockImplementationOnce(() => cardRead.promise);
  try {
    await render();
    expect(readProgress).not.toHaveBeenCalled();
    await act(async () => observers.find(item => item.node?.classList.contains('task-message'))!
      .callback([{ isIntersecting: true }]));
    expect(readProgress).toHaveBeenCalledWith('A', expect.any(AbortSignal), false);
    expect(readRound).toHaveBeenCalledWith('A', 1, expect.any(AbortSignal));
    const cardSignal = readRound.mock.calls[0][2];
    await act(async () => [...host.querySelectorAll<HTMLButtonElement>('button')]
      .find(button => button.textContent === '查看任务详情')!.click());
    expect(window.location.hash).toBe('#/tasks?task_ref=A&round_number=1');
    expect(host.querySelector('.task-detail h3')?.textContent).toBe('任务A的目标');
    expect(host.querySelector('[aria-label="任务结果"]')?.textContent).toContain('任务A的回答');
    await selectTaskView(host, '执行记录');
    expect(host.querySelector('.task-detail')?.textContent).toContain('模型调用');
    expect(host.querySelector('.task-detail')?.textContent).not.toContain('任务A的执行记录');
    expect(cardSignal?.aborted).toBe(true);
    await act(async () => cardRead.resolve({ ...round('A'), state: 'revoked',
      result: { ...result('A'), state: 'revoked', outputs: [] } }));
    expect(host.querySelector('.task-detail h3')?.textContent).toBe('任务A的目标');
    expect(host.textContent).not.toContain('卡片迟到的旧目标');
  } finally { await act(async () => root.unmount()); }
});

it('同名同正文的双卡按原轮导航，刷新返回后仍按独立地址复制完整文件', async () => {
  window.history.replaceState(null, '', '#/chat?conversation_id=conversation-current');
  const { client, readProgress, readRound, readEvents, host, root, render } = setup();
  vi.stubGlobal('IntersectionObserver', undefined);
  const writeText = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
  const source = '\uFEFF# 同名报告\n\n同一段正文。[^1]  \n';
  const oldAddress = '/business-workbench-api/v1/tasks/A/rounds/1/outputs/out_report/download?format=md';
  const latestAddress = '/business-workbench-api/v1/tasks/A/rounds/2/outputs/out_report/download?format=md';
  const oldFile = '\uFEFF# 同名报告\n\n同一段正文。[^1]  \n\n[^1]: 第一轮来源\n\n## 限制说明\n\n- 仅适用第一轮\n';
  const latestFile = '\uFEFF# 同名报告\n\n同一段正文。[^1]  \n\n[^1]: 第二轮来源\n\n## 限制说明\n\n- 仅适用第二轮\n';
  const files = new Map([[oldAddress, oldFile], [latestAddress, latestFile]]);
  const fetchFile = vi.fn(async (input: RequestInfo | URL) => {
    const bytes = files.get(String(input));
    if (bytes === undefined) throw new Error(`未登记的文件地址：${String(input)}`);
    return new Response(new TextEncoder().encode(bytes), { status: 200, headers: {
      'Content-Type': 'text/markdown; charset=utf-8',
      'Content-Disposition': `attachment; filename*=UTF-8''${encodeURIComponent('同名报告.md')}`
    } });
  });
  vi.stubGlobal('fetch', fetchFile);
  vi.mocked(client.readConversation).mockResolvedValue({ ...conversationDetail('conversation-current'),
    messages: ['earlier', 'latest'].map(message_id => ({ message_id, role: 'assistant', text: '',
      finish_reason: 'task_handoff', citation_count: 0, task_count: 1,
      display: { cards: [{ card_ref: `card_${message_id}`, title: '报告', text: '', task_ref: 'A', task_round_number: 1 }] } })) });
  readProgress.mockResolvedValue(progress('A', { round_number: 2, revision: 9, latest_message_id: 'latest' }));
  readRound.mockImplementation(async (_taskRef, number) => ({ ...round('A'), round_number: number,
    revision: number === 1 ? 4 : 9, is_current: number === 2, result: { task_ref: 'A', state: 'completed',
      outputs: [{ kind: 'document', output_ref: 'out_report', title: '同名报告', markdown: source }],
      available_formats: { out_report: [{ extension: 'md', label: 'Markdown' }] },
      output_evidence: { out_report: { citation_numbers: [1], limitation_indexes: [0] } },
      citations: [{ citation_id: 'source', source_ref: `source_${number}`, source_version_ref: 'version',
        source_label: number === 1 ? '第一轮来源' : '第二轮来源', locator: '第1段', quote: '同一段依据。' }],
      limitations: [number === 1 ? '仅适用第一轮' : '仅适用第二轮'] } }));
  vi.mocked(client.taskHistory).mockResolvedValue({ task_ref: 'A', current_round: 2, revision: 9,
    total_usage: null, items: [] });
  readEvents.mockImplementation(async (_taskRef, number) => ({ task_ref: 'A', round_number: number,
    revision: 9, items: [] }));
  const openCard = async (index: number) => act(async () => {
    const card = host.querySelectorAll('.task-message')[index];
    [...card.querySelectorAll<HTMLButtonElement>('button')].find(button => button.textContent === '查看任务详情')!.click();
  });
  const copyDocument = async () => act(async () => {
    host.querySelector<HTMLButtonElement>('.task-detail [aria-label="复制文档"]')!.click();
  });
  try {
    await render();
    expect(host.querySelectorAll('.task-message')).toHaveLength(2);
    const readingKeys = [...host.querySelectorAll<HTMLElement>('.task-message')].map(card => card.dataset.readingKey);
    expect(new Set(readingKeys).size).toBe(2);
    await openCard(0);
    expect(window.location.hash).toBe('#/tasks?task_ref=A&round_number=1');
    expect(host.querySelector<HTMLSelectElement>('[aria-label="查看轮次"]')?.value).toBe('1');
    await copyDocument();
    expect(fetchFile).toHaveBeenLastCalledWith(oldAddress, expect.objectContaining({ method: 'GET' }));
    expect(writeText).toHaveBeenLastCalledWith(oldFile);
    await act(async () => root.render(null));
    await render();
    expect(window.location.hash).toBe('#/tasks?task_ref=A&round_number=1');
    expect(host.querySelector<HTMLSelectElement>('[aria-label="查看轮次"]')?.value).toBe('1');
    expect(readRound.mock.calls.at(-1)?.slice(0, 2)).toEqual(['A', 1]);
    await history('back');
    expect(window.location.hash).toBe('#/chat?conversation_id=conversation-current');
    await openCard(1);
    expect(window.location.hash).toBe('#/tasks?task_ref=A&round_number=2');
    expect(host.querySelector<HTMLSelectElement>('[aria-label="查看轮次"]')?.value).toBe('2');
    await copyDocument();
    expect(fetchFile.mock.calls.map(call => call[0])).toEqual([oldAddress, latestAddress]);
    expect(writeText.mock.calls.map(call => call[0])).toEqual([oldFile, latestFile]);
  } finally { await act(async () => root.unmount()); }
});

it.each(['progress_success', 'progress_failure', 'round_success', 'round_failure',
  'events_success', 'events_failure'] as const)(
  '从任务A选择任务B后，A的迟到%s读取不改变B的详情、正文及安全进度', async late => {
    window.history.replaceState(null, '', '#/tasks?task_ref=A');
    const { readProgress, readRound, readEvents, host, root, render, selectTask } = setup();
    const oldProgress = deferred<TaskProgress>();
    const oldRound = deferred<TaskRound>();
    const oldEvents = deferred<TaskHistoryEvents>();
    const isProgressRead = late.startsWith('progress_');
    const isEventRead = late.startsWith('events_');
    if (isProgressRead) readProgress.mockImplementationOnce(() => oldProgress.promise);
    else if (isEventRead) readEvents.mockImplementationOnce(() => oldEvents.promise);
    else readRound.mockImplementationOnce(() => oldRound.promise);
    try {
      await render();
      if (!isProgressRead && !isEventRead) {
        expect(host.querySelector('.task-detail h3')?.textContent).toBe('任务A的目标');
        expect(host.querySelector('.task-detail')?.textContent).toContain('正在读取任务结果…');
        await selectTaskView(host, '执行记录');
        expect(host.querySelector('.task-detail')?.textContent).toContain('模型调用');
      } else if (isProgressRead) {
        expect(host.querySelector('.task-detail h3')).toBeNull();
      }
      await selectTask('B');
      expect(window.location.hash).toBe('#/tasks?task_ref=B');
      const selectedTask = () => host.querySelector('.task-detail');
      expect(selectedTask()?.querySelector('h3')?.textContent).toBe('任务B的目标');
      expect(selectedTask()?.textContent).toContain('任务B的回答');
      await selectTaskView(host, '执行记录');
      expect(selectedTask()?.textContent).toContain('模型调用');
      expect(selectedTask()?.textContent).not.toContain('结果核验');
      const oldSignal = isProgressRead ? readProgress.mock.calls[0][1]
        : isEventRead ? readEvents.mock.calls[0][3] : readRound.mock.calls[0][2];
      expect(oldSignal?.aborted).toBe(true);
      await act(async () => {
        if (late === 'progress_success') oldProgress.resolve(progress('A'));
        else if (late === 'progress_failure') oldProgress.reject(new BusinessWorkbenchApiError('A迟到的进度失败', 'INTERNAL_ERROR', '', 500));
        else if (late === 'round_success') oldRound.resolve({ ...round('A'), result: { ...result('A'), outputs: [{ kind: 'message' as const, output_ref: 'out_answer', markdown: 'A迟到的旧回答' }] } });
        else if (late === 'round_failure') oldRound.reject(new BusinessWorkbenchApiError('A迟到的正文失败', 'INTERNAL_ERROR', '', 500));
        else if (late === 'events_success') oldEvents.resolve({ task_ref: 'A', round_number: 1, revision: 4, items: [{ sequence: 2,
          round_number: 1, kind: 'validation', state: 'completed', created_at: '2026-10-09T00:00:40Z',
          completed_at: '2026-10-09T00:00:40Z' }] });
        else oldEvents.reject(new BusinessWorkbenchApiError('A迟到的进度事件失败', 'INTERNAL_ERROR', '', 500));
      });
      expect(selectedTask()?.querySelector('h3')?.textContent).toBe('任务B的目标');
      expect(selectedTask()?.textContent).toContain('任务B的回答');
      expect(selectedTask()?.textContent).toContain('模型调用');
      expect(selectedTask()?.textContent).not.toContain('结果核验');
      expect(selectedTask()?.textContent).not.toContain('A迟到');
    } finally { await act(async () => root.unmount()); }
  }
);
