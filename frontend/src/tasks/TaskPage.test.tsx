/** 任务展示验证补答版本、跨刷新原交接核对和授权正文生命周期。 */
// @vitest-environment jsdom
import { act, StrictMode, useLayoutEffect } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { mockBroadcastChannels, mockDialogMethods } from '../shared/browser.test-support';
import { selectTaskView } from './taskView.test-support';
import { BusinessWorkbenchApiClient, BusinessWorkbenchApiError, type ConversationDetail, type TaskProgress,
  type TaskHistory, type TaskHistoryEvents, type TaskResult, type TaskRound, type TaskSummary,
  type TaskControl, type TaskContinue, type TaskContinuation } from '../api/client';
import { TaskMessage } from './TaskMessage';
import { TaskControls } from './TaskControls';
import { ConversationTaskNotices } from '../chat/ConversationTaskNotices';
import { TaskPage } from './TaskPage';
import { TaskActivities } from './TaskActivities';
import { subscribeTaskRoundReads, TASK_RESULT_DISPLAY_MS, TASK_RESULT_REFRESH_MS } from './taskRoundReads';
import { readTaskInputRecovery, saveTaskInputRecovery } from './taskInputRecovery';

const summary = (updates: Partial<TaskSummary> = {}): TaskSummary => ({
  task_ref: 'task_one', conversation_id: 'conversation_one', goal: '核对资料中的预算',
  state: 'completed', revision: 4, round_number: 1, model_calls: 2, tool_calls: 1,
  created_at: '2026-10-08T02:00:00Z', updated_at: '2026-10-08T02:01:00Z',
  reason_code: updates.state === 'waiting_input' && updates.question ? 'user_input' : null, ...updates
});
const modelProfile: NonNullable<TaskSummary['model_profile']> = { revision: 7, timeout_seconds: 300, temperature: 1,
  generation: { mode: 'medium', max_output_tokens: 24576, timeout_seconds: 300, temperature: 1, top_p: 0.95,
    presence_penalty: 0, top_k: 20, min_p: 0, repetition_penalty: 1, frequency_penalty: 0, seed: 0,
    preserve_thinking: true } };
const progress = (task: TaskSummary, updates: Partial<TaskProgress> = {}): TaskProgress => ({
  task_ref: task.task_ref, conversation_id: task.conversation_id, goal: task.goal, state: task.state,
  revision: task.revision, created_at: task.created_at, updated_at: task.updated_at,
  round_number: task.round_number, model_calls: task.model_calls, tool_calls: task.tool_calls,
  requires_input: task.state === 'waiting_input' && task.reason_code === 'user_input',
  reason_code: task.reason_code, trace_id: task.trace_id, model_profile: task.model_profile,
  mcp: task.mcp, control_decision: task.control_decision,
  events_truncated: false, events: [], ...updates
});
const result: TaskResult = { task_ref: 'task_one', state: 'completed',
  output_evidence: { out_answer: { citation_numbers: [1], limitation_indexes: [] } }, available_formats: { out_answer: [{ extension: 'md', label: 'Markdown' }] }, outputs: [{ kind: 'message' as const, output_ref: 'out_answer', markdown: '预算为120万元。' }],
  citations: [{ citation_id: 'c1', source_ref: 'source_one', source_version_ref: 'version_one',
    locator: '第1段', quote: '项目预算为120万元。' }], limitations: [] };
const round = (updates: Partial<TaskRound> = {}): TaskRound => ({ task_ref: 'task_one', round_number: 1,
  revision: 4, is_current: true, state: 'completed', result, ...updates });
const currentRound = (task: TaskSummary): TaskRound => round({ task_ref: task.task_ref,
  round_number: task.round_number, revision: task.revision, is_current: true, state: task.state,
  question: task.question ?? null, question_step_ref: task.question_step_ref ?? null, question_options: task.question_options ?? [],
  reason_code: task.reason_code ?? null, control_decision: task.control_decision,
  result: task.state === 'completed' ? { ...result, task_ref: task.task_ref }
    : { ...result, task_ref: task.task_ref, state: task.state, outputs: [], citations: [], output_evidence: {}, limitations: [] }
});
const conversation = (submission: ConversationDetail['submission'] = null): ConversationDetail => ({
  conversation_id: 'conversation_one', context_snapshot_ref: 'context', context_snapshot_hash: 'hash', audit_ref: 'audit',
  message_limit: 100, messages_has_more: false, next_before_message_id: null, messages: [], submission });

function setup() {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  mockBroadcastChannels();
  const client = new BusinessWorkbenchApiClient();
  vi.spyOn(client, 'tasks').mockResolvedValue({ items: [summary()] });
  let roundValue = round();
  const readRound = vi.spyOn(client, 'taskRound').mockImplementation(async () => roundValue);
  const readProgress = vi.spyOn(client, 'taskProgress').mockResolvedValue(progress(summary()));
  vi.spyOn(client, 'taskHistory').mockResolvedValue({ task_ref: 'task_one', current_round: 1,
    revision: 4, total_usage: null, items: [] });
  vi.spyOn(client, 'taskHistoryEvents').mockResolvedValue({ task_ref: 'task_one', round_number: 1,
    revision: 4, items: [] });
  const setRound = (value: TaskSummary) => { roundValue = currentRound(value); };
  type SummaryReader = (...args: Parameters<BusinessWorkbenchApiClient['taskProgress']>) => TaskSummary | Promise<TaskSummary>;
  const read = {
    get mock() { return readProgress.mock; },
    mockResolvedValue(value: TaskSummary) {
      readProgress.mockImplementation(async () => { setRound(value); return progress(value); });
      return this;
    },
    mockResolvedValueOnce(value: TaskSummary) {
      readProgress.mockImplementationOnce(async () => { setRound(value); return progress(value); });
      return this;
    },
    mockRejectedValue(reason: unknown) { readProgress.mockRejectedValue(reason); return this; },
    mockImplementation(implementation: SummaryReader) {
      readProgress.mockImplementation(async (...args) => {
        const value = await implementation(...args); setRound(value); return progress(value);
      });
      return this;
    },
    mockImplementationOnce(implementation: SummaryReader) {
      readProgress.mockImplementationOnce(async (...args) => {
        const value = await implementation(...args); setRound(value); return progress(value);
      });
      return this;
    }
  };
  const readSubmission = vi.spyOn(client, 'readConversation').mockResolvedValue(conversation());
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host);
  const click = async (label: string) => {
    const button = [...host.querySelectorAll('button')].find(item => item.textContent?.trim() === label);
    expect(button).toBeTruthy(); await act(async () => button!.click());
  };
  return { client, read, readProgress, readRound, readSubmission, host, root, click };
}
afterEach(() => { vi.useRealTimers(); vi.restoreAllMocks(); vi.unstubAllGlobals(); sessionStorage.clear(); document.body.replaceChildren(); });

it('联网任务只订阅进度，不打开未核验的草稿流，未获资料读权时仍可停止联网', async () => {
  const { client, readProgress, host, root } = setup();
  readProgress.mockResolvedValue(progress(summary({ state: 'running' }), { web_enabled: true }));
  const stream = vi.spyOn(client, 'taskAnswerStream').mockResolvedValue();
  vi.spyOn(client, 'taskWeb').mockResolvedValue({ task_ref: 'task_one', round_number: 1, grant_ref: 'grant_a',
    revision: 4, web_revision: 1, mode: 'auto', phase: 'ready', provider: '', policy_ref: '',
    queries: [], sent_queries: [], pages: 0, requests: 0, can_stop: true, can_approve: false,
    can_skip: false, can_continue_local: false });
  try {
    await act(async () => root.render(<TaskMessage client={client} taskRef="task_one" roundNumber={1}
      visible onOpen={vi.fn()} />));
    expect(host.textContent).toContain('停止联网');
    expect(stream).not.toHaveBeenCalled();
    expect(host.querySelector('.task-answer-draft')).toBeNull();
  } finally { await act(async () => root.unmount()); }
});

it('任务详情与进度都失权时按当前任务单独读取停止权限，不渲染词单和站点', async () => {
  const { client, readProgress, host, root, click } = setup();
  readProgress.mockRejectedValue(new BusinessWorkbenchApiError('不能读取详情', 'DENIED', '', 403));
  vi.mocked(client.tasks).mockResolvedValue({ items: [] });
  const value = { task_ref: 'task_one', round_number: 2, grant_ref: 'grant_a',
    revision: 7, web_revision: 3, mode: 'review' as const, phase: 'review' as const, provider: 'Tavily',
    policy_ref: 'policy', approval_ref: 'review', host: 'docs.example.com',
    queries: ['内部测试词'], sent_queries: [], pages: 0, requests: 0, can_stop: true, can_approve: true,
    can_skip: true, can_continue_local: false };
  const read = vi.spyOn(client, 'taskWeb').mockResolvedValueOnce(value)
    .mockResolvedValue({ ...value, phase: 'closed', can_stop: false });
  const stop = vi.spyOn(client, 'stopTaskWeb').mockResolvedValue({ ...value, phase: 'closed', can_stop: false });
  try {
    await act(async () => root.render(<TaskPage client={client} visible taskRef="task_one" onSelect={vi.fn()} />));
    expect(read).toHaveBeenCalledWith('task_one', expect.any(AbortSignal));
    expect(host.querySelector('textarea')).toBeNull();
    expect(host.textContent).not.toContain('docs.example.com');
    expect(host.textContent).not.toContain('确认并发送');
    await click('停止联网');
    expect(stop).toHaveBeenCalledExactlyOnceWith('task_one', {
      grant_ref: 'grant_a', idempotency_key_ref: expect.any(String)
    }, expect.any(AbortSignal));
    expect(host.textContent).not.toContain('内部测试词');
  } finally { await act(async () => root.unmount()); }
});

it.each([
  ['续租', {}, 2], ['换轮', { round_number: 2 }, 1], ['换会话', { conversation_id: 'another' }, 1],
  ['进入待补答', { state: 'waiting_input' }, 1], ['已完成', { state: 'completed' }, 1],
  ['换任务', { task_ref: 'other_task' }, 1], ['相同修订', { revision: 4 }, 1], ['更早修订', { revision: 2 }, 1],
] as const)('停止时遇到修订冲突，只能在同轮仍执行时更新修订一次 · %s', async (_, updates, calls) => {
  const { client, readProgress, root, click } = setup();
  const task = summary({ state: 'running' });
  readProgress.mockResolvedValue(progress({ ...task, revision: 6, ...updates }));
  const conflict = new BusinessWorkbenchApiError('任务状态已变化', 'TASK_CONFLICT', '', 409);
  const control = vi.spyOn(client, 'controlTask').mockRejectedValue(conflict);
  try {
    await act(async () => root.render(<TaskControls client={client} visible task={task} conversationId={task.conversation_id} />));
    await click('停止任务');
    expect(control).toHaveBeenCalledTimes(calls);
    expect(readProgress).toHaveBeenCalledTimes(1);
    expect(control).toHaveBeenNthCalledWith(1, 'task_one', 'cancel', { expected_revision: 4 }, expect.any(AbortSignal));
    if (calls === 2) expect(control).toHaveBeenLastCalledWith('task_one', 'cancel', { expected_revision: 6 }, expect.any(AbortSignal));
  } finally { await act(async () => root.unmount()); }
});

it('停止时切换账号，迟到的进度不触发控制请求', async () => {
  const { client, readProgress, root, click } = setup();
  const task = summary({ state: 'running' });
  const session = vi.spyOn(client, 'sessionGeneration', 'get').mockReturnValue(3);
  readProgress.mockImplementation(async () => {
    session.mockReturnValue(4);
    return progress({ ...task, revision: 5 });
  });
  const control = vi.spyOn(client, 'controlTask').mockRejectedValue(
    new BusinessWorkbenchApiError('任务状态已变化', 'TASK_CONFLICT', '', 409));
  try {
    await act(async () => root.render(<TaskControls client={client} visible task={task} conversationId={task.conversation_id} />));
    await click('停止任务');
    expect(readProgress).toHaveBeenCalledTimes(1);
    expect(control).toHaveBeenCalledTimes(1);
  } finally { await act(async () => root.unmount()); }
});

it.each([new Error('断线'), new BusinessWorkbenchApiError('已撤权', 'PERMISSION_DENIED', '', 403)])(
  '停止回执未知或无权操作时不重发 · %s', async error => {
    const { client, readProgress, root, click } = setup();
    const task = summary({ state: 'running' });
    const control = vi.spyOn(client, 'controlTask').mockRejectedValue(error);
    try {
      await act(async () => root.render(<TaskControls client={client} visible task={task} conversationId={task.conversation_id} />));
      await click('停止任务');
      expect(control).toHaveBeenCalledTimes(1);
      expect(readProgress).not.toHaveBeenCalled();
    } finally { await act(async () => root.unmount()); }
  }
);

it.each(['queued', 'running'] as const)('%s 阶段的暂时故障展示自动恢复且不要求补答', async state => {
  const { read, client, host, root } = setup();
  read.mockResolvedValue(summary({ state, reason_code: 'transient_recovery' }));
  await act(async () => root.render(<TaskPage client={client} visible taskRef="task_one" onSelect={() => {}} />));
  expect(host.textContent).toContain('依赖暂时不可用，正在自动恢复');
  expect(host.querySelector('textarea')).toBeNull();
  expect([...host.querySelectorAll('button')].some(button => button.textContent?.trim() === '重试此任务')).toBe(false);
  await act(async () => root.unmount());
});

it('单轮暂停先显示原因及操作，按需读取用量，附件回执独立于执行明细', async () => {
  const { client, read, host, root, click } = setup();
  const task = summary({ state: 'waiting_input', reason_code: 'model_response_invalid', model_profile: modelProfile });
  read.mockResolvedValue(task);
  const usage = { model_calls: 52, tool_calls: 34, token_usage: { input_reported_calls: 42,
    output_reported_calls: 42, input_tokens: 853468, output_tokens: 92567 } };
  vi.mocked(client.taskHistory).mockResolvedValue({ task_ref: task.task_ref, current_round: 1,
    revision: task.revision, total_usage: usage, items: [{ round_number: 1, state: task.state,
      reason_code: task.reason_code, started_at: task.created_at, updated_at: task.updated_at,
      deadline_at: task.updated_at, timeout_seconds: 3600, limits: { model_calls: 96, tool_calls: 192 }, usage }] });
  vi.mocked(client.taskHistoryEvents).mockResolvedValue({ task_ref: task.task_ref, round_number: 1,
    revision: task.revision, attachment_readings: [{ attachment_number: 1, filename: '材料.docx', text_state: 'complete',
      characters: 3421, images_total: 1, images_read: 0 }], items: [{ sequence: 1, round_number: 1,
      kind: 'tool', state: 'completed', created_at: task.created_at, activity: 'attachment.read',
      attachment_number: 1, attachment_filename: '材料.docx' }] });
  const openConversation = vi.fn();
  try {
    await act(async () => root.render(<TaskPage client={client} visible taskRef={task.task_ref} roundNumber={1}
      onSelect={vi.fn()} onOpenConversation={openConversation} />));
    const inspector = host.querySelector('.task-detail')!;
    expect(inspector.textContent?.match(/模型回复未形成有效结果/g)).toHaveLength(1);
    expect(inspector.querySelector('select')).toBeNull();
    expect(inspector.querySelector('.task-state .control--primary')?.textContent).toContain('重试此任务');
    expect(inspector.querySelector('[aria-label="附件阅读进度"]')?.textContent).toContain('图片已读 0 / 1');
    expect(inspector.querySelector('[data-sequence]')).toBeNull();
    expect(client.taskHistory).not.toHaveBeenCalled();
    const details = await selectTaskView(inspector, '用量与配置');
    expect(details.textContent).toContain('输入 token853,468');
    expect(details.textContent).toContain('共 52 次模型调用，输入和输出 token 各有 42 次报告。');
    expect(details.textContent?.match(/92,567/g)).toHaveLength(1);
    expect(details.querySelector('[aria-label="跨轮累计"]')).toBeNull();
    await selectTaskView(inspector, '任务概览');
    await selectTaskView(inspector, '用量与配置');
    expect(client.taskHistory).toHaveBeenCalledTimes(1);
    expect((await selectTaskView(inspector, '执行记录')).textContent).toContain('附件 1 · 材料.docx');
    expect(client.taskHistoryEvents).toHaveBeenCalledTimes(1);
    await selectTaskView(inspector, '任务概览');
    await click('打开原对话');
    expect(openConversation).toHaveBeenCalledExactlyOnceWith(task.conversation_id);
  } finally { await act(async () => root.unmount()); }
});

it('回看失败轮时，状态给出具体原因，用量同时标明所选轮和累计截止轮', async () => {
  const { client, readProgress, readRound, host, root } = setup();
  const current = summary({ round_number: 2 });
  readProgress.mockResolvedValue(progress(current));
  readRound.mockResolvedValue(round({ is_current: false, state: 'failed', reason_code: 'upload_import_failed',
    result: { ...result, state: 'failed', outputs: [] } }));
  const usage = { model_calls: 3, tool_calls: 1, token_usage: { input_reported_calls: 1, input_tokens: 27 } };
  vi.mocked(client.taskHistory).mockResolvedValue({ task_ref: current.task_ref, current_round: 2, revision: 4,
    items: [{ round_number: 1, state: 'failed', reason_code: 'upload_import_failed', started_at: current.created_at,
      updated_at: current.updated_at, deadline_at: current.updated_at, timeout_seconds: 60, limits: { model_calls: 96 }, usage }],
    total_usage: { model_calls: 9, tool_calls: 4 } });
  try {
    await act(async () => root.render(<TaskPage client={client} visible taskRef={current.task_ref} roundNumber={1} onSelect={vi.fn()} />));
    expect(host.querySelector('.task-progress')?.textContent).toContain('执行失败：指定文件导入失败');
    const details = await selectTaskView(host, '用量与配置');
    expect(details.querySelector('[aria-label="本轮预算与消耗"]')?.textContent).toContain('第 1 轮用量模型调用3 / 96 次');
    expect(details.querySelector('[aria-label="本轮预算与消耗"]')?.textContent).toContain('输入 token27（已报告 1/3 次）输出 token未报告');
    expect(details.querySelector('[aria-label="跨轮累计"]')?.textContent).toContain('截至第 2 轮累计模型调用9 次');
    expect(details.textContent).toContain('输入 token未报告');
    expect(host.querySelector('.task-menu-lifecycle, .task-next .control--primary')).toBeNull();
  } finally { await act(async () => root.unmount()); }
});

it('技术暂停展示原任务诊断和整轮附件阅读进度，隐藏后清除阅读记录', async () => {
  const { client, read, host, root, click } = setup();
  const onOpenLogs = vi.fn();
  read.mockResolvedValue(summary({ state: 'waiting_input', reason_code: 'authorization_timeout',
    trace_id: 'trc_task_timeout' }));
  vi.mocked(client.taskHistoryEvents).mockResolvedValue({ task_ref: 'task_one', round_number: 1, revision: 4, items: [{
    sequence: 3, round_number: 1, kind: 'tool', state: 'completed', created_at: '2026-10-08T02:00:00Z',
    reading_coverage: [{ reading_ref: 'reading_original', total_units: 229, start_unit: 160,
      start_character: 0, end_unit: 180, end_character: 0, read_characters: 4000 }]
  }], attachment_readings: [{ attachment_number: 1, filename: '验收材料.docx', text_state: 'complete',
    characters: 3421, images_read: 1, images_total: 1 }] });
  await act(async () => root.render(<TaskPage client={client} visible taskRef="task_one"
    onSelect={() => {}} onOpenLogs={onOpenLogs} />));
  expect(host.textContent).toContain('资料权限核验超时');
  const reading = host.querySelector('[aria-label="附件阅读进度"]')!;
  expect(reading.querySelectorAll('li')).toHaveLength(1);
  expect(reading.textContent).toContain('验收材料.docx');
  expect(reading.textContent).toContain('正文已读完');
  expect(reading.textContent).toContain('3,421 字符');
  expect(reading.textContent).toContain('图片已读 1 / 1');
  expect(host.textContent).not.toContain('reading_original');
  expect(host.textContent).not.toContain('等待补充或继续');
  expect(host.querySelector('textarea')).toBeNull();
  await click('查看任务诊断');
  expect(onOpenLogs).toHaveBeenCalledWith('trc_task_timeout', '2026-10-08T02:01:00Z', 'task_one');
  await act(async () => root.render(<TaskPage client={client} visible={false} taskRef="task_one"
    onSelect={() => {}} onOpenLogs={onOpenLogs} />));
  expect(host.querySelector('[aria-label="附件阅读进度"]')).toBeNull();
  await act(async () => root.unmount());
});

// 容器保留阅读意图；空授权投影不得以 hidden 隐藏旧正文、复制入口或预览。
function expectClearedResult(host: ParentNode) {
  const node = host.querySelector<HTMLElement>('[aria-label="任务结果"]');
  expect(node?.hidden ?? true).toBe(true);
  expect(node?.textContent ?? '').toBe('');
  expect(node?.querySelector('button, table, blockquote, img, a, [aria-label="资料正文预览"]') ?? null).toBeNull();
}

async function broadcast(name: string, data: unknown) {
  await act(async () => {
    const channel = new BroadcastChannel(name); channel.postMessage(data); channel.close();
  });
}

it.each(['message', 'page'] as const)('%s 原件预览确认失权后立即清空所属任务快照与复制入口，并按原任务重读', async owner => {
  const { client, readRound, host, root } = setup();
  mockDialogMethods();
  const visual = { ...result, outputs: [{ kind: 'message' as const, output_ref: 'out_answer', markdown: '请看这条证据[^1]。' }], citations: [{ citation_id: 'image-evidence',
    source_ref: 'attachment', source_version_ref: 'image-version', source_label: '原图.png',
    locator: JSON.stringify({ locator_kind: 'attachment', page: 1, method: 'visual' }), interpretation: '原有模型解读' }] };
  readRound.mockResolvedValue(round({ result: visual }));
  vi.spyOn(client, 'attachmentMetadata').mockRejectedValue(new BusinessWorkbenchApiError('会话已失权', 'PERMISSION_DENIED', '', 403));
  try {
    await act(async () => root.render(owner === 'message'
      ? <TaskMessage client={client} taskRef="task_one" roundNumber={1} visible onOpen={() => {}} />
      : <TaskPage client={client} taskRef="task_one" visible onSelect={() => {}} />));
    expect(host.textContent).toContain('原有模型解读');
    const reads = readRound.mock.calls.length;
    readRound.mockImplementationOnce(() => new Promise(() => {}));
    await act(async () => host.querySelector<HTMLButtonElement>('[data-citation-open]')!.click());
    expect(host.textContent).not.toContain('原有模型解读');
    expect(host.querySelector('dialog')).toBeNull();
    expect(host.querySelector('button[aria-label="复制回答"]')).toBeNull();
    expectClearedResult(host);
    expect(readRound.mock.calls.length).toBeGreaterThan(reads);
  } finally { await act(async () => root.unmount()); }
});

it('长任务列表与当前详情独立，选择后在详情区域显示真实加载状态和结果', async () => {
  const { client, read, readRound, host, root, click } = setup();
  const selectedTask = summary({ goal: '首个任务的目标', model_profile: modelProfile });
  const items = Array.from({ length: 50 }, (_, index) => index === 0 ? selectedTask
    : summary({ task_ref: `task_${index}`, goal: `其他任务${index}` }));
  vi.mocked(client.tasks).mockResolvedValue({ items });
  read.mockResolvedValue(selectedTask);
  let finishRead!: (value: TaskSummary) => void;
  read.mockImplementationOnce(() => new Promise<TaskSummary>(resolve => { finishRead = resolve; }));
  const select = (ref: string) => root.render(<TaskPage client={client} visible taskRef={ref} onSelect={select} />);
  try {
    await act(async () => select(''));
    const list = host.querySelector('[aria-label="任务列表"]')!;
    expect(list.querySelectorAll('button')).toHaveLength(50);
    expect(host.querySelector('[aria-label="当前任务"]')?.textContent).toContain('选择任务查看结果与执行记录');
    expect(read.mock.calls).toHaveLength(0);
    await act(async () => list.querySelector('button')!.click());
    const current = host.querySelector('[aria-label="当前任务"]')!;
    expect(read.mock.calls.at(-1)).toEqual(['task_one', expect.any(AbortSignal), false]);
    expect(document.activeElement).toBe(current);
    expect(current.querySelector('[role="status"]')?.textContent).toBe('正在读取任务详情…');
    expect(list.contains(current)).toBe(false);
    expect(list.textContent).not.toContain('正在读取任务详情');
    await act(async () => finishRead(items[0]));
    expect(current.querySelector('.task-detail h3')?.textContent).toBe('首个任务的目标');
    expect(client.taskHistory).not.toHaveBeenCalled();
    await selectTaskView(current, '用量与配置');
    expect(current.querySelector('.task-model-profile > dl')?.textContent).toBe('思考档位中等配置修订7单次调用预算300 秒');
    expect(current.textContent).toContain('24576');
    expect(current.querySelector('[aria-label="任务结果"]')?.textContent).toContain('预算为120万元');
    expect(current.querySelector('.citation-list > summary')?.textContent).toContain('本回答引用 1 个片段');
    expect(current.querySelector('[data-sequence]')).toBeNull();
    expect(list.querySelectorAll('button')).toHaveLength(50);
    expect(list.querySelector('button')?.getAttribute('aria-current')).toBe('true');
    vi.mocked(client.tasks).mockResolvedValue({ items: [{ ...items[0], goal: '服务端更新后的目录目标' }, ...items.slice(1)] });
    await click('刷新任务状态');
    expect(list.querySelector('strong')?.textContent).toBe('服务端更新后的目录目标');
    expect(list.querySelectorAll('button')).toHaveLength(50);
    expect(current.querySelector('.task-model-profile > dl')?.textContent).toBe('思考档位中等配置修订7单次调用预算300 秒');
    const runningTask = summary({ task_ref: 'task_unlisted', goal: '列表外任务的目标', state: 'running',
      revision: 1, model_calls: 1, tool_calls: 0, model_profile: { ...modelProfile, revision: 6 } });
    read.mockResolvedValue(runningTask);
    vi.spyOn(client, 'taskAnswerStream').mockResolvedValue();
    const bodyReads = readRound.mock.calls.length;
    await act(async () => select(runningTask.task_ref));
    const runningCurrent = host.querySelector('[aria-label="当前任务"]')!;
    expect(list.textContent).not.toContain('列表外任务的目标');
    expect(runningCurrent.querySelector('.task-detail h3')?.textContent).toBe('列表外任务的目标');
    await selectTaskView(runningCurrent, '用量与配置');
    expect(runningCurrent.querySelector('.task-model-profile > dl')?.textContent).toBe('思考档位中等配置修订6单次调用预算300 秒');
    expect(readRound).toHaveBeenCalledTimes(bodyReads);
    await click('返回任务列表');
    expect(document.activeElement).toBe(list.querySelector('button'));
    expect(list.querySelector('[aria-current]')).toBeNull();
    const latestSelect = vi.fn();
    await act(async () => root.render(<TaskPage client={client} visible taskRef={runningTask.task_ref} onSelect={latestSelect} />));
    await act(async () => list.querySelectorAll('button')[1].click());
    expect(latestSelect).toHaveBeenCalledWith('task_1');
  } finally { await act(async () => root.unmount()); }
});

it('历史任务使用真实游标续页，浏览旧页不被五秒实时刷新覆盖', async () => {
  vi.useFakeTimers();
  const { client, host, root, click } = setup();
  const list = vi.mocked(client.tasks);
  list.mockResolvedValueOnce({ items: [summary({ task_ref: 'latest', state: 'running', goal: '最新任务' })],
    has_more: true, next_before_task_ref: 'latest' });
  list.mockResolvedValue({ items: [summary({ task_ref: 'old', goal: '历史任务' })],
    has_more: false, next_before_task_ref: null });
  try {
    await act(async () => root.render(<TaskPage client={client} visible taskRef="" onSelect={vi.fn()} />));
    expect(host.querySelectorAll('.task-list li')).toHaveLength(1);
    await click('加载更早任务');
    expect(list).toHaveBeenLastCalledWith(expect.any(AbortSignal), undefined, 'latest');
    expect(host.querySelectorAll('.task-list li')).toHaveLength(2);
    await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });
    expect(list).toHaveBeenCalledTimes(2);
    expect(host.querySelector('.task-list')?.textContent).toContain('历史任务');
  } finally { await act(async () => root.unmount()); }
});

it('任务首页声明尚有历史但没有有效游标时不静默隐藏后续记录', async () => {
  const { client, host, root } = setup();
  vi.mocked(client.tasks).mockResolvedValue({ items: [summary()],
    has_more: true, next_before_task_ref: null });
  try {
    await act(async () => root.render(<TaskPage client={client} visible taskRef="" onSelect={vi.fn()} />));
    expect(host.textContent).toContain('任务列表缺少有效的下一页游标');
    expect(host.querySelector('.task-list li')).toBeNull();
  } finally { await act(async () => root.unmount()); }
});

it('任务历史分页拒绝往返循环游标且不丢失已加载记录', async () => {
  const { client, host, root, click } = setup();
  const tasks = vi.mocked(client.tasks);
  tasks.mockResolvedValueOnce({ items: [summary({ task_ref: 'recent', goal: '最新任务' })],
    has_more: true, next_before_task_ref: 'recent' });
  tasks.mockResolvedValueOnce({ items: [summary({ task_ref: 'middle', goal: '中间任务' })],
    has_more: true, next_before_task_ref: 'middle' });
  tasks.mockResolvedValueOnce({ items: [summary({ task_ref: 'old', goal: '循环数据' })],
    has_more: true, next_before_task_ref: 'recent' });
  try {
    await act(async () => root.render(<TaskPage client={client} visible taskRef="" onSelect={vi.fn()} />));
    await click('加载更早任务');
    expect(host.querySelector('.task-list')?.textContent).toContain('中间任务');
    await click('加载更早任务');
    expect(tasks).toHaveBeenCalledTimes(3);
    expect(host.textContent).toContain('任务历史分页游标异常');
    expect(host.querySelector('.task-list')?.textContent).toContain('中间任务');
    expect(host.querySelector('.task-list')?.textContent).not.toContain('循环数据');
  } finally { await act(async () => root.unmount()); }
});

it('任务广播刷新实时列表，阅读历史时保留窗口并提示更新', async () => {
  const { client, host, root, click } = setup();
  const tasks = vi.mocked(client.tasks);
  const current = summary({ task_ref: 'current', state: 'running', goal: '运行中的任务' });
  tasks.mockResolvedValueOnce({ items: [current], has_more: true, next_before_task_ref: 'current' });
  tasks.mockResolvedValueOnce({ items: [summary({ task_ref: 'newer', goal: '新任务' }), current],
    has_more: true, next_before_task_ref: 'current' });
  tasks.mockResolvedValueOnce({ items: [summary({ task_ref: 'older', goal: '历史任务' })],
    has_more: false, next_before_task_ref: null });
  try {
    await act(async () => root.render(<TaskPage client={client} visible taskRef="" onSelect={vi.fn()} />));
    await broadcast('lyraflock-workbench-data', 'task-input');
    expect(tasks).toHaveBeenCalledTimes(1);
    await broadcast('lyraflock-workbench-task-list', { kind: 'tasks_changed', account: null });
    expect(tasks).toHaveBeenCalledTimes(2);
    expect(host.querySelector('.task-list')?.textContent).toContain('新任务');

    await click('加载更早任务');
    expect(host.querySelector('.task-list')?.textContent).toContain('历史任务');
    await broadcast('lyraflock-workbench-task-list', { kind: 'tasks_changed', account: null });
    expect(tasks).toHaveBeenCalledTimes(3);
    expect(host.querySelector('.task-list')?.textContent).toContain('历史任务');
    expect(host.querySelector('[role="status"]')?.textContent).toContain('任务列表有更新');

    await click('刷新任务状态');
    expect(host.querySelector('[role="status"]')?.textContent ?? '').not.toContain('任务列表有更新');
  } finally { await act(async () => root.unmount()); }
});

it.each(['保持可见', '通知前切页', '核验中切页', '浏览器标签隐藏'] as const)(
  '删除提示经服务端确认后清除补答草稿与同账户恢复身份，中止迟到交接（%s）', async visibility => {
  const { client, root, host, read, readSubmission } = setup();
  const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
  vi.spyOn(client, 'sessionAccount', 'get').mockReturnValue('alice');
  read.mockResolvedValue(summary({ state: 'waiting_input', revision: 7, round_number: 3,
    question: '请选择使用哪年的预算？', question_step_ref: 'question_year' }));
  const recovery = (taskRef: string, conversationId: string) => ({ conversationId, key: `idem_task_${'a'.repeat(32)}`,
    interaction: { kind: 'answer_task' as const, task_ref: taskRef, expected_revision: 7,
      round_number: 3, question_step_ref: 'question_year' } });
  const unloaded = recovery('task_unloaded', 'conversation_one');
  const otherConversation = recovery('task_other', 'conversation_other');
  const otherAccount = recovery('task_one', 'conversation_one');
  expect(saveTaskInputRecovery('alice', 'task_unloaded', unloaded)).toBe(true);
  expect(saveTaskInputRecovery('alice', 'task_other', otherConversation)).toBe(true);
  expect(saveTaskInputRecovery('bob', 'task_one', otherAccount)).toBe(true);
  let rejectSend!: (reason: Error) => void;
  const send = vi.spyOn(client, 'sendMessage').mockImplementation(() => new Promise((_, reject) => { rejectSend = reject; }));
  let rejectConfirmation!: (reason: Error) => void;
  readSubmission.mockImplementationOnce(() => new Promise((_, reject) => { rejectConfirmation = reject; }));
  const onSelect = vi.fn();
  try {
    await act(async () => root.render(<TaskPage client={client} visible taskRef="task_one" onSelect={onSelect} />));
    expect(host.querySelector('.task-detail h3')?.textContent).toBe('核对资料中的预算');
    await act(async () => {
      const input = host.querySelector<HTMLTextAreaElement>('textarea')!;
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(input, '只用于这个会话的补答');
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await act(async () => host.querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true })));
    expect(send).toHaveBeenCalledTimes(1);
    expect(readTaskInputRecovery('alice', 'task_one')).not.toBeNull();
    if (visibility === '通知前切页') {
      await act(async () => root.render(<TaskPage client={client} visible={false} taskRef="" onSelect={onSelect} />));
    } else if (visibility === '浏览器标签隐藏') {
      await act(async () => { hidden.mockReturnValue(true); document.dispatchEvent(new Event('visibilitychange')); });
    }
    await broadcast('lyraflock-workbench-task-list',
      { kind: 'conversation_deleted', account: 'alice', conversationId: 'conversation_one' });
    expect(readSubmission).toHaveBeenCalledTimes(1);
    if (visibility === '核验中切页') {
      await act(async () => root.render(<TaskPage client={client} visible={false} taskRef="" onSelect={onSelect} />));
    }
    expect(readSubmission.mock.calls[0][3]?.aborted).toBe(false);
    const listReads = vi.mocked(client.tasks).mock.calls.length;
    await act(async () => rejectConfirmation(new BusinessWorkbenchApiError('会话不存在', 'CONVERSATION_NOT_FOUND', '', 404)));
    if (visibility === '保持可见' || visibility === '浏览器标签隐藏') expect(onSelect).toHaveBeenCalledWith('');
    else expect(onSelect).not.toHaveBeenCalled();
    if (visibility !== '保持可见') expect(client.tasks).toHaveBeenCalledTimes(listReads);
    expect(host.textContent).not.toContain('正在读取任务详情');
    if (visibility === '保持可见' || visibility === '浏览器标签隐藏') {
      expect(host.textContent).toContain('原会话已不存在，请选择其他任务。');
    }
    expect(readTaskInputRecovery('alice', 'task_one')).toBeNull();
    expect(readTaskInputRecovery('alice', 'task_unloaded')).toBeNull();
    expect(readTaskInputRecovery('alice', 'task_other')).toEqual(otherConversation);
    expect(readTaskInputRecovery('bob', 'task_one')).toEqual(otherAccount);
    expect(send.mock.calls[0][5]?.aborted).toBe(true);
    expect(host.querySelector('.task-detail')).toBeNull();
    // 原传输即使忽略取消后才失败，也不能重新查询或恢复已删除会话的补答。
    await act(async () => rejectSend(new Error('迟到的补答传输失败')));
    expect(readSubmission).toHaveBeenCalledTimes(1);
    expect(readTaskInputRecovery('alice', 'task_one')).toBeNull();
    expect(host.textContent).not.toContain('只用于这个会话的补答');
  } finally { await act(async () => root.unmount()); }
});

it.each(['目录已知', '进度已知', '归属未知'] as const)('删除对话中止迟到详情并退出已知选择（%s）', async knownFrom => {
  vi.useFakeTimers();
  const { client, host, root, readProgress, readSubmission } = setup();
  let finishProgress!: (value: TaskProgress) => void;
  let rejectConfirmation!: (reason: Error) => void;
  if (knownFrom === '进度已知') readProgress.mockResolvedValueOnce(progress(summary({ state: 'running' })));
  readProgress.mockImplementationOnce(() => new Promise(resolve => { finishProgress = resolve; }))
    .mockRejectedValue(new BusinessWorkbenchApiError('任务不存在', 'TASK_NOT_FOUND', '', 404));
  if (knownFrom !== '目录已知') vi.mocked(client.tasks).mockResolvedValue({ items: [] });
  readSubmission.mockImplementationOnce(() => new Promise((_, reject) => { rejectConfirmation = reject; }));
  const onSelect = vi.fn();
  try {
    await act(async () => root.render(<TaskPage client={client} visible taskRef="task_one" onSelect={onSelect} />));
    if (knownFrom === '进度已知') expect(host.querySelector('.task-detail h3')?.textContent).toBe('核对资料中的预算');
    if (knownFrom === '进度已知') await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });
    const originalSignal = readProgress.mock.calls.at(-1)?.[1];
    vi.mocked(client.tasks).mockResolvedValue({ items: [] });
    await broadcast('lyraflock-workbench-task-list',
      { kind: 'conversation_deleted', account: null, conversationId: 'conversation_one' });
    expect(originalSignal?.aborted).toBe(true);
    expect(onSelect).not.toHaveBeenCalled();
    await act(async () => rejectConfirmation(new BusinessWorkbenchApiError('会话不存在', 'CONVERSATION_NOT_FOUND', '', 404)));
    if (knownFrom !== '归属未知') expect(onSelect).toHaveBeenCalledWith('');
    else expect(onSelect).not.toHaveBeenCalled();
    await act(async () => finishProgress(progress(summary())));
    expect(host.querySelector('.task-list')?.textContent).not.toContain('核对资料中的预算');
    expect(host.querySelector('.task-detail:not([hidden])')).toBeNull();
    expect(host.querySelector('.task-detail')?.textContent ?? '').toBe('');
  } finally { await act(async () => root.unmount()); }
});

it('删除广播经服务端确认后移除历史关联任务并中止失效游标', async () => {
  const { client, host, root, click, readSubmission } = setup();
  readSubmission.mockRejectedValue(new BusinessWorkbenchApiError('会话不存在', 'CONVERSATION_NOT_FOUND', '', 404));
  const tasks = vi.mocked(client.tasks);
  tasks.mockResolvedValueOnce({
    items: [summary({ task_ref: 'keep', conversation_id: 'another', goal: '仍保留任务' })],
    has_more: true, next_before_task_ref: 'keep'
  });
  tasks.mockResolvedValueOnce({
    items: [summary({ task_ref: 'task_one', goal: '被删除任务' })],
    has_more: true, next_before_task_ref: 'task_one'
  });
  try {
    await act(async () => root.render(<TaskPage client={client} visible taskRef="" onSelect={vi.fn()} />));
    await click('加载更早任务');
    expect(host.querySelector('.task-list')?.textContent).toContain('被删除任务');
    await broadcast('lyraflock-workbench-task-list',
      { kind: 'conversation_deleted', account: null, conversationId: 'conversation_one' });
    expect(host.querySelector('.task-list')?.textContent).not.toContain('被删除任务');
    expect(host.querySelector('.task-list')?.textContent).toContain('仍保留任务');
    expect(host.textContent).toContain('任务列表有更新');
    expect([...host.querySelectorAll('button')].some(button => button.textContent?.includes('加载更早任务'))).toBe(false);
    expect(tasks).toHaveBeenCalledTimes(2);
  } finally { await act(async () => root.unmount()); }
});

it.each([
  ['可读', true], ['TASK_NOT_FOUND', true], ['可读', false], ['TASK_NOT_FOUND', false]
] as const)('删除通知未确认会话消失时保留任务与原补答身份（%s，visible=%s）', async (response, visible) => {
  const { client, host, root, readSubmission } = setup();
  vi.spyOn(client, 'sessionAccount', 'get').mockReturnValue('alice');
  const recovery = { conversationId: 'conversation_one', key: `idem_task_${'a'.repeat(32)}`,
    interaction: { kind: 'answer_task' as const, task_ref: 'task_one', expected_revision: 3,
      round_number: 1, question_step_ref: 'question_original' } };
  expect(saveTaskInputRecovery('alice', 'task_one', recovery)).toBe(true);
  if (response === 'TASK_NOT_FOUND') readSubmission.mockRejectedValue(
    new BusinessWorkbenchApiError('任务投影暂不可读', 'TASK_NOT_FOUND', '', 404));
  const onSelect = vi.fn();
  try {
    await act(async () => root.render(<TaskPage client={client} visible taskRef="task_one" onSelect={onSelect} />));
    expect(host.querySelector('.task-detail h3')?.textContent).toBe('核对资料中的预算');
    if (!visible) {
      await act(async () => root.render(<TaskPage client={client} visible={false} taskRef="" onSelect={onSelect} />));
    }
    const listReads = vi.mocked(client.tasks).mock.calls.length;
    await broadcast('lyraflock-workbench-task-list',
      { kind: 'conversation_deleted', account: 'alice', conversationId: 'conversation_one' });
    expect(readSubmission).toHaveBeenCalledWith('conversation_one', undefined, undefined,
      expect.any(AbortSignal), 1);
    if (!visible) {
      expect(client.tasks).toHaveBeenCalledTimes(listReads);
      await act(async () => root.render(<TaskPage client={client} visible taskRef="task_one" onSelect={onSelect} />));
    }
    expect(host.querySelector('.task-list')?.textContent).toContain('核对资料中的预算');
    expect(host.querySelector('.task-detail h3')?.textContent).toBe('核对资料中的预算');
    expect(onSelect).not.toHaveBeenCalled();
    expect(readTaskInputRecovery('alice', 'task_one')).toEqual(recovery);
    expect(host.textContent).toContain('原补答结果尚未确认');
    if (response === 'TASK_NOT_FOUND' && visible) expect(host.textContent).toContain('任务投影暂不可读');
  } finally { await act(async () => root.unmount()); }
});

it.each(['CONVERSATION_NOT_FOUND', 'TASK_NOT_FOUND'] as const)('原补答核对返回 %s 时只按明确会话状态清理恢复身份', async code => {
  const { client, host, root, readSubmission, click } = setup();
  vi.spyOn(client, 'sessionAccount', 'get').mockReturnValue('alice');
  const recovery = { conversationId: 'conversation_one', key: `idem_task_${'b'.repeat(32)}`,
    interaction: { kind: 'answer_task' as const, task_ref: 'task_one', expected_revision: 3,
      round_number: 1, question_step_ref: 'question_original' } };
  expect(saveTaskInputRecovery('alice', 'task_one', recovery)).toBe(true);
  readSubmission.mockRejectedValue(new BusinessWorkbenchApiError('原交接暂不可读取', code, '', 404));
  const send = vi.spyOn(client, 'sendMessage');
  const onSelect = vi.fn();
  try {
    await act(async () => root.render(<TaskPage client={client} visible taskRef="task_one" onSelect={onSelect} />));
    await click('核对原补答');
    expect(readSubmission).toHaveBeenCalledWith('conversation_one', undefined, recovery.key, expect.any(AbortSignal));
    expect(send).not.toHaveBeenCalled();
    if (code === 'CONVERSATION_NOT_FOUND') {
      expect(readTaskInputRecovery('alice', 'task_one')).toBeNull();
      expect(onSelect).toHaveBeenCalledWith('');
      expect(host.querySelector('.task-detail')).toBeNull();
    } else {
      expect(readTaskInputRecovery('alice', 'task_one')).toEqual(recovery);
      expect(onSelect).not.toHaveBeenCalled();
      expect(host.textContent).toContain('原补答结果尚未确认');
    }
  } finally { await act(async () => root.unmount()); }
});

it.each([
  ['waiting_input', 'visual_incomplete', '图像信息未能完整核实'],
  ['failed', 'evidence_incomplete', '资料不足，尚有内容未核实']
] as const)('保留已核片段并显示交付缺口，不把 %s 显示为成功或待补答', async (state, reason_code, reason) => {
  const { client, read, readRound, host, root } = setup();
  const task = summary({ state, reason_code, question: null });
  read.mockResolvedValue(task);
  readRound.mockResolvedValue(round({ state, reason_code, result: { ...result, state, available_formats: {} } }));
  try {
    await act(async () => root.render(<TaskPage client={client} visible taskRef="task_one" onSelect={vi.fn()} />));
    const detail = host.querySelector('.task-detail')!;
    expect(detail.textContent).toContain('交付未完成');
    expect(detail.textContent).toContain(reason);
    expect(detail.textContent).not.toContain('等待补充信息');
    expect(detail.querySelector('[aria-label="任务结果"]')?.textContent).toContain('预算为120万元');
    expect(detail.querySelector('.output-actions')).toBeNull();
  } finally { await act(async () => root.unmount()); }
});

it('状态读取失败在当前详情区域显示，保留任务列表且不伪称结果已完成', async () => {
  const { client, read, readRound, host, root } = setup();
  read.mockRejectedValue(new BusinessWorkbenchApiError('状态暂不可读取', 'INTERNAL_ERROR', '', 500));
  try {
    await act(async () => root.render(<TaskPage client={client} visible taskRef="task_one" onSelect={vi.fn()} />));
    const current = host.querySelector('[aria-label="当前任务"]')!;
    expect(current.querySelector('[role="alert"]')?.textContent).toBe('状态暂不可读取');
    expect(current.textContent).not.toContain('正在读取任务详情');
    expectClearedResult(current);
    expect(host.querySelector('[aria-label="任务列表"] button')).not.toBeNull();
    expect(readRound).not.toHaveBeenCalled();
  } finally { await act(async () => root.unmount()); }
});

it.each([
  ['queued', null, '等待执行'],
  ['running', null, '正在执行'],
  ['waiting_input', 'result_unknown', '执行已暂停：调用结果尚未确认'],
  ['waiting_input', 'model_response_invalid', '执行已暂停：模型回复未形成有效结果']
] as const)('%s / %s 正文依赖暂不可用时仍保留原因并按进度版本取消', async (state, reason, message) => {
  const { client, read, readProgress, readRound, host, root, click } = setup();
  const current = summary({ state, revision: 12, reason_code: reason, question: null });
  read.mockResolvedValue(current);
  readRound.mockRejectedValue(new BusinessWorkbenchApiError('服务暂未就绪', 'SERVICE_NOT_READY', '', 503));
  vi.spyOn(client, 'taskAnswerStream').mockRejectedValue(new BusinessWorkbenchApiError('正文暂未就绪', 'SERVICE_NOT_READY', '', 503));
  function controlled(ref: string, action: 'cancel', body: TaskControl, signal?: AbortSignal): Promise<TaskSummary>;
  function controlled(ref: string, action: 'continue', body: TaskContinue, signal?: AbortSignal): Promise<TaskContinuation>;
  async function controlled(_ref: string, action: 'cancel' | 'continue'): Promise<TaskSummary | TaskContinuation> {
    if (action !== 'cancel') throw new Error('本场景只接受取消');
    const cancelled = summary({ state: 'cancelled', revision: 13, reason_code: 'user_cancelled',
      control_decision: { kind: 'user_cancelled', at: '2026-11-30T06:30:00Z', round_number: 1,
        previous_reason_code: reason } });
    read.mockResolvedValue(cancelled);
    return cancelled;
  }
  const control = vi.spyOn(client, 'controlTask').mockImplementation(controlled);
  try {
    await act(async () => root.render(<TaskPage client={client} visible taskRef="task_one" onSelect={vi.fn()} onAgain={vi.fn()} />));
    expect(host.querySelector('.task-detail h3')?.textContent).toBe('核对资料中的预算');
    expect(host.querySelector('.task-progress')?.textContent).toBe('第 1 轮 · ' + message + ' · 回答暂不可读取');
    if (state === 'waiting_input') {
      expect(host.textContent).toContain('任务内容读取未完成：服务暂未就绪');
      expect(host.querySelector('textarea')).toBeNull();
    }
    expectClearedResult(host);
    expect(readProgress).toHaveBeenCalledWith('task_one', expect.any(AbortSignal), false);
    expect(readRound).toHaveBeenCalledTimes(state === 'waiting_input' ? 1 : 0);

    await click(state === 'waiting_input' ? '结束此任务' : '停止任务');
    expect(control).toHaveBeenCalledWith('task_one', 'cancel', { expected_revision: 12 }, expect.any(AbortSignal));
    expect(host.querySelector('.task-detail')?.textContent).toContain('已由用户结束');
    expect(host.querySelector('.task-next')?.textContent).toContain('编辑后重新发送');
    expect(host.querySelector('.task-action-menu')?.textContent).not.toContain('编辑后重新发送');
    expect(host.querySelector('.task-progress')?.textContent).toContain('结束于 2026/11/30 14:30:00（上海时间）');
    expect(client.tasks).toHaveBeenCalledTimes(2); // 初次读取 + 唯一变更通知触发的本页刷新。
    expect(readProgress).toHaveBeenCalledTimes(2);
  } finally { await act(async () => root.unmount()); }
});

it('用户补答状态的正文授权失败时不显示问题，也不提供继续操作', async () => {
  const { client, read, readRound, host, root } = setup();
  read.mockResolvedValue(summary({ state: 'waiting_input', revision: 7, round_number: 3,
    reason_code: 'user_input', question: '不得从进度接口返回的问题' }));
  readRound.mockRejectedValue(new BusinessWorkbenchApiError('待答正文授权暂不可用', 'SERVICE_NOT_READY', '', 503));
  try {
    await act(async () => root.render(<TaskPage client={client} visible taskRef="task_one" onSelect={vi.fn()} />));
    expect(host.querySelector('.task-detail h3')?.textContent).toBe('核对资料中的预算');
    expect(host.querySelector('.task-detail')?.textContent).toContain('等待补充信息');
    expect(host.textContent).toContain('任务内容读取未完成：待答正文授权暂不可用');
    expect(host.textContent).toContain('待补充问题尚未通过当前权限核验或展示已到期，请刷新任务状态。');
    expect(host.textContent).not.toContain('不得从进度接口返回的问题');
    expect(host.querySelector('textarea')).toBeNull();
    expect([...host.querySelectorAll('button')].some(button => button.textContent?.trim() === '重试此任务')).toBe(false);
  } finally { await act(async () => root.unmount()); }
});

it.each(['round', 'revision', 'not_current'] as const)('当前轮授权回包的 %s 与进度不符时保留元数据并丢弃正文', async mismatch => {
  const { client, read, readRound, host, root } = setup();
  const current = summary({ state: 'completed', revision: 5, round_number: 2 });
  read.mockResolvedValue(current);
  readRound.mockResolvedValue(round({ round_number: mismatch === 'round' ? 1 : 2,
    revision: mismatch === 'revision' ? 4 : 5, is_current: mismatch !== 'not_current',
    result: { ...result, outputs: [{ kind: 'message' as const, output_ref: 'out_answer', markdown: '与当前进度不匹配的正文' }] } }));
  try {
    await act(async () => root.render(<TaskPage client={client} visible taskRef="task_one" onSelect={vi.fn()} />));
    const detail = host.querySelector('.task-detail')!;
    expect(detail.querySelector('h3')?.textContent).toBe(current.goal);
    expect(host.querySelector('[role="alert"]')?.textContent).toContain('任务状态已变化');
    expectClearedResult(detail);
    expect(detail.textContent).not.toContain('与当前进度不匹配的正文');
    expect(readRound).toHaveBeenCalledWith('task_one', 2, expect.any(AbortSignal));
  } finally { await act(async () => root.unmount()); }
});

it.each(['pending', 'denied'] as const)('历史正文 %s 时按原轮事实显示状态，目录缺项保留选择且不遍历', async outcome => {
  const { client, readProgress, readRound, host, root } = setup();
  readProgress.mockResolvedValue(progress(summary({ round_number: 52, revision: 90 })));
  const item = { round_number: 1, state: 'waiting_input' as const, reason_code: 'user_input',
    started_at: '2026-10-08T02:00:00Z', updated_at: '2026-10-08T02:01:00Z',
    deadline_at: '2026-10-08T03:00:00Z', timeout_seconds: 3600,
    limits: { model_calls: 96, tool_calls: 192 }, usage: {} };
  vi.mocked(client.taskHistory).mockResolvedValue({ task_ref: 'task_one', current_round: 51, revision: 89,
    total_usage: null, items: outcome === 'denied' ? [item] : [], next_before_round: 3 });
  let finish!: (value: TaskRound) => void;
  readRound.mockImplementation(() => outcome === 'pending' ? new Promise(resolve => { finish = resolve; })
    : Promise.reject(new BusinessWorkbenchApiError('原轮来源暂不可读取', 'PERMISSION_DENIED', '', 403)));
  try {
    await act(async () => root.render(<TaskPage client={client} visible taskRef="task_one" roundNumber={1} onSelect={vi.fn()} />));
    const status = host.querySelector('.task-state .task-progress')!;
    expect(status.textContent).not.toContain('已完成');
    expect(host.querySelector<HTMLSelectElement>('[aria-label="查看轮次"]')?.value).toBe('1');
    expect(host.querySelector('[aria-label="查看轮次"] option[value=""]')?.textContent).toBe('跟随最新轮（第 52 轮）');
    expect(client.taskHistory).toHaveBeenCalledTimes(1);
    expectClearedResult(host.querySelector('.task-detail')!);
    if (outcome === 'denied') expect(status.textContent).toBe('第 1 轮 · 等待补充信息 · 回答暂不可读取');
    else {
      expect(status.textContent).toBe('第 1 轮 · 正在读取任务结果…');
      await act(async () => finish(round({ is_current: false, state: 'waiting_input', reason_code: 'user_input',
        result: { ...result, state: 'waiting_input', outputs: [] } })));
      expect(status.textContent).toBe('第 1 轮 · 等待补充信息');
      expect(client.taskHistory).toHaveBeenCalledTimes(1);
    }
  } finally { await act(async () => root.unmount()); }
});

it('暂停轮的正文读取失败后停止高频轮询，手动刷新可重新核权', async () => {
  vi.useFakeTimers();
  const { client, read, readProgress, readRound, host, root, click } = setup();
  const waiting = summary({ state: 'waiting_input', revision: 7, round_number: 3,
    reason_code: 'user_input', question: '请确认年份', question_step_ref: 'question_year' });
  read.mockResolvedValue(waiting);
  readRound.mockRejectedValueOnce(new BusinessWorkbenchApiError('暂时无法读取待答内容', 'SERVICE_NOT_READY', '', 503))
    .mockResolvedValue({ ...currentRound(waiting), result: { ...result, state: 'waiting_input' } });
  try {
    await act(async () => root.render(<TaskPage client={client} visible taskRef="task_one" onSelect={vi.fn()} />));
    expect(readRound).toHaveBeenCalledTimes(1);
    await act(async () => { vi.advanceTimersByTime(15_000); });
    expect(readProgress).toHaveBeenCalledTimes(1);
    expect(readRound).toHaveBeenCalledTimes(1);
    expectClearedResult(host);

    await click('刷新任务状态');
    expect(readRound).toHaveBeenCalledTimes(2);
    expect(host.querySelector('textarea')?.getAttribute('aria-label')).toBe('填写回答');
    expect(host.textContent).toContain('请确认年份');
    expect(host.textContent).toContain('预算为120万元。');
  } finally { await act(async () => root.unmount()); }
});

it('当前任务正文提前静默续验，不要求用户反复手动刷新', async () => {
  vi.useFakeTimers();
  const { client, read, readProgress, readRound, host, root, click } = setup();
  read.mockResolvedValue(summary());
  try {
    await act(async () => root.render(<TaskPage client={client} visible taskRef="task_one" onSelect={vi.fn()} />));
    expect(host.textContent).toContain('预算为120万元');
    expect(readRound).toHaveBeenCalledTimes(1);

    await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
    expect(readProgress).toHaveBeenCalledTimes(1);
    expect(readRound).toHaveBeenCalledTimes(2);
    expect(host.textContent).toContain('预算为120万元');

    await click('刷新任务状态');
    expect(readRound).toHaveBeenCalledTimes(3);
    expect(host.textContent).toContain('预算为120万元');
  } finally { await act(async () => root.unmount()); }
});

it.each(['network', 'service', 'pending'] as const)('共享续验遇到 %s 保留到原截止，有限补试且迟到正文不能复活', async failure => {
  vi.useFakeTimers(); vi.stubGlobal('IntersectionObserver', undefined);
  const { client, readProgress, readRound, host, root, click } = setup();
  let finish!: (value: TaskRound) => void;
  try {
    await act(async () => root.render(<>
      <TaskMessage client={client} taskRef="task_one" roundNumber={1} visible onOpen={vi.fn()} />
      <TaskMessage client={client} taskRef="task_one" roundNumber={1} visible onOpen={vi.fn()} />
    </>));
    expect(readRound).toHaveBeenCalledOnce();
    if (failure === 'pending') readRound.mockImplementation(() => new Promise(resolve => { finish = resolve; }));
    else readRound.mockRejectedValue(failure === 'network' ? new TypeError('网络中断')
      : new BusinessWorkbenchApiError('服务暂不可用', 'SERVICE_NOT_READY', '', 503));
    await act(async () => { await vi.advanceTimersByTimeAsync(TASK_RESULT_REFRESH_MS); });
    expect(readRound).toHaveBeenCalledTimes(2);
    expect(host.querySelectorAll('.markdown-body')).toHaveLength(2);
    await act(async () => { await vi.advanceTimersByTimeAsync(14_999); });
    expect(host.querySelectorAll('.markdown-body')).toHaveLength(2);
    expect(readRound).toHaveBeenCalledTimes(failure === 'pending' ? 2 : 4);
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(host.textContent).not.toContain('预算为120万元');
    expect(host.textContent).toContain('请重新读取');
    expect(readProgress).toHaveBeenCalledOnce();
    if (failure === 'pending') {
      expect(readRound.mock.calls[1][2]?.aborted).toBe(true);
      await act(async () => finish(round()));
      expect(host.textContent).not.toContain('预算为120万元');
    }
    const count = readRound.mock.calls.length;
    await act(async () => { await vi.advanceTimersByTimeAsync(TASK_RESULT_DISPLAY_MS); });
    expect(readRound).toHaveBeenCalledTimes(count);
    readRound.mockResolvedValue(round()); await click('刷新任务结果');
    expect(readRound).toHaveBeenCalledTimes(count + 1);
    expect(host.querySelectorAll('.markdown-body')).toHaveLength(2);
  } finally { await act(async () => root.unmount()); }
});

it('执行记录按游标读取超过 200 条，正文刷新保留所选轮', async () => {
  const { client, host, root, click } = setup();
  const events = Array.from({ length: 201 }, (_, index) => ({
    sequence: index + 1, round_number: 1, kind: 'tool' as const, state: 'completed' as const,
    created_at: '2026-10-08T02:00:00Z', completed_at: '2026-10-08T02:00:01Z',
    ...(index === 200 ? { rejection_category: 'output_security',
      issues: [{ code: 'internal_fragment', field: 'answer', rule_id: 'provider_key' }] }
      : index === 199 ? { rejection_category: 'answer_declaration', rejection_count: 3,
        issues: [{ code: 'quantity_value_mismatch', field: 'answer', index: 0 }] } : {})
  }));
  vi.mocked(client.taskHistoryEvents).mockImplementation(async (_ref, number, before) => {
    const available = events.filter(event => !before || event.sequence < before);
    const items = available.slice(-100);
    return { task_ref: 'task_one', round_number: number, revision: 4, items,
      next_before_sequence: available.length > 100 ? items[0].sequence : null };
  });
  try {
    await act(async () => root.render(<TaskPage client={client} visible taskRef="task_one" onSelect={vi.fn()} />));
    expect(host.querySelector('[data-sequence]')).toBeNull();
    const details = await selectTaskView(host, '执行记录');
    expect(details.querySelectorAll('ol li')).toHaveLength(100);
    expect(details.textContent).toContain('answer：internal_fragment（provider_key）');
    expect(details.textContent).toContain('相同问题连续退回 3 次');
    expect(details.textContent).toContain('answer[0]：数值、单位或方向与所引原段不一致');
    await click('加载更早记录');
    expect(details.querySelectorAll('ol li')).toHaveLength(200);
    await click('加载更早记录');
    expect(details.querySelectorAll('ol li')).toHaveLength(201);
    expect(client.taskHistoryEvents).toHaveBeenNthCalledWith(2, 'task_one', 1, 102, expect.any(AbortSignal));
    expect(client.taskHistoryEvents).toHaveBeenNthCalledWith(3, 'task_one', 1, 2, expect.any(AbortSignal));
    expect(details.textContent).not.toContain('加载更早记录');
    await selectTaskView(host, '任务概览');
    expect(host.querySelector('[data-sequence]')).toBeNull();
    expect((await selectTaskView(host, '执行记录')).querySelectorAll('ol li')).toHaveLength(201);
    expect(client.taskHistoryEvents).toHaveBeenCalledTimes(3);
  } finally { await act(async () => root.unmount()); }
});

it('加载更早执行记录期间进度刷新不能替换原页并留下步骤断层', async () => {
  vi.useFakeTimers();
  const { client, readProgress, host, root, click } = setup();
  const events = Array.from({ length: 201 }, (_, index) => ({ sequence: index + 1,
    round_number: 1, kind: 'tool' as const, state: 'completed' as const, created_at: '2026-10-08T02:00:00Z' }));
  readProgress.mockResolvedValueOnce(progress(summary({ state: 'running', revision: 4 })))
    .mockResolvedValue(progress(summary({ state: 'running', revision: 5 })));
  let finishOlder!: () => void;
  vi.mocked(client.taskHistoryEvents).mockImplementation(async (_ref, number, before) => {
    if (before) await new Promise<void>(resolve => { finishOlder = resolve; });
    const available = events.filter(event => !before || event.sequence < before);
    const items = available.slice(-100);
    return { task_ref: 'task_one', round_number: number, revision: 4, items,
      next_before_sequence: available.length > 100 ? items[0].sequence : null };
  });
  try {
    await act(async () => root.render(<TaskPage client={client} visible taskRef="task_one" onSelect={vi.fn()} />));
    await selectTaskView(host, '执行记录');
    await click('加载更早记录');
    events.push(...Array.from({ length: 100 }, (_, index) => ({ ...events[0], sequence: index + 202 })));
    await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
    await act(async () => finishOlder());
    expect(client.taskHistoryEvents).toHaveBeenCalledTimes(2);
    expect(host.textContent).toContain('有新的执行进展');
    await click('刷新执行记录');
    expect(client.taskHistoryEvents).toHaveBeenCalledTimes(3);
    const details = await selectTaskView(host, '执行记录');
    expect(details.querySelectorAll('ol li')).toHaveLength(100);
  } finally { await act(async () => root.unmount()); }
});

it('切换任务重新建立唯一详情区域，不沿用上一任务的滚动位置与正文', async () => {
  const { client, read, readRound, host, root } = setup();
  const next = summary({ task_ref: 'task_next', goal: '另一个任务的目标' });
  read.mockImplementation(async ref => ref === 'task_one' ? summary() : next);
  readRound.mockImplementation(async ref => ref === 'task_one' ? round()
    : round({ task_ref: ref, result: { ...result, task_ref: ref, outputs: [{ kind: 'message' as const, output_ref: 'out_answer', markdown: '新任务的回答' }], citations: [], output_evidence: {} } }));
  try {
    await act(async () => root.render(<TaskPage client={client} visible taskRef="task_one" onSelect={vi.fn()} />));
    const previous = host.querySelector<HTMLElement>('[aria-label="当前任务"]')!;
    previous.scrollTop = 300;
    await act(async () => root.render(<TaskPage client={client} visible taskRef="task_next" onSelect={vi.fn()} />));
    const current = host.querySelector<HTMLElement>('[aria-label="当前任务"]')!;
    expect(current).not.toBe(previous);
    expect(previous.isConnected).toBe(false);
    expect(current.scrollTop).toBe(0);
    expect(host.querySelectorAll('[aria-label="当前任务"]')).toHaveLength(1);
    expect(current.querySelector('.task-detail h3')?.textContent).toBe('另一个任务的目标');
    expect(current.textContent).toContain('新任务的回答');
    expect(current.textContent).not.toContain('预算为120万元。');
  } finally { await act(async () => root.unmount()); }
});

it('任务创建和步骤时刻显示到秒，小数秒不使页面时间进位', async () => {
  const { client, read, readProgress, host, root } = setup();
  const task = summary({ created_at: '2026-10-08T15:59:47.999999Z' });
  vi.mocked(client.tasks).mockResolvedValue({ items: [task] });
  read.mockResolvedValue(task);
  readProgress.mockResolvedValue(progress(task));
  vi.mocked(client.taskHistoryEvents).mockResolvedValue({ task_ref: 'task_one', round_number: 1, revision: 4, items: [
    { sequence: 1, round_number: 1, kind: 'tool', state: 'completed',
      created_at: '2026-10-08T16:00:12.123456Z', completed_at: '2026-10-08T16:00:12.123456Z' },
    { sequence: 2, round_number: 1, kind: 'model', state: 'completed',
      created_at: '2026-10-08T16:00:39Z', completed_at: '2026-10-08T16:00:39Z' }
  ] });
  try {
    await act(async () => root.render(<TaskPage client={client} visible taskRef="task_one" onSelect={vi.fn()} />));
    expect(host.querySelector('.task-list-day')?.textContent).toBe('2026-10-08 · 上海时间');
    expect(host.querySelector('.task-list-time .visually-hidden')?.textContent).toBe('2026/10/08 23:59:47（上海时间）');
    expect(host.querySelector('.task-list-time [aria-hidden]')?.textContent).toBe('23:59:47');
    await selectTaskView(host, '执行记录');
    expect([...host.querySelectorAll('.task-run-log li small')].map(item => item.textContent)).toEqual([
      '步骤 1 · 2026/10/09 00:00:12（上海时间） · 记录时长 <1 ms', '步骤 2 · 2026/10/09 00:00:39（上海时间） · 记录时长 <1 ms'
    ]);
  } finally { await act(async () => root.unmount()); }
});

it.each(['pending', 'failed'] as const)('任务结果 %s 时仍显示已取得的任务状态、标题与执行记录', async outcome => {
  const { client, readRound, readProgress, host, root } = setup();
  readRound.mockImplementation(() => outcome === 'pending' ? new Promise(() => {})
    : Promise.reject(new BusinessWorkbenchApiError('回答暂不可读取', 'INTERNAL_ERROR', '', 500)));
  readProgress.mockResolvedValue(progress(summary()));
  vi.mocked(client.taskHistoryEvents).mockResolvedValue({ task_ref: 'task_one', round_number: 1, revision: 4, items: [{ sequence: 1,
    round_number: 1, kind: 'model', state: 'completed', created_at: '2026-10-09T00:00:12Z',
    completed_at: '2026-10-09T00:00:12Z' }] });
  try {
    await act(async () => root.render(<TaskPage client={client} visible taskRef="task_one" onSelect={vi.fn()} />));
    expect(host.querySelector('.task-detail h3')?.textContent).toBe('核对资料中的预算');
    expect(host.querySelector('.task-detail')?.textContent).toContain('已完成');
    expect((await selectTaskView(host, '执行记录')).textContent).toContain('模型调用');
    expect(host.querySelector('[aria-label="当前任务"]')?.contains(host.querySelector('.task-detail'))).toBe(true);
    expect(host.querySelector('[aria-label="任务列表"]')?.contains(host.querySelector('.task-detail'))).toBe(false);
    expectClearedResult(host);
    if (outcome === 'pending') expect(host.textContent).toContain('正在读取任务结果…');
    else expect(host.textContent).toContain('任务内容读取未完成：回答暂不可读取');
  } finally { await act(async () => root.unmount()); }
});

it.each(['pending', 'failed'] as const)('聊天任务卡片轮次读取 %s 时保留查看任务入口', async outcome => {
  const { readProgress, readRound, host, root, client } = setup();
  vi.stubGlobal('IntersectionObserver', undefined);
  readRound.mockImplementation(() => outcome === 'pending' ? new Promise(() => {})
    : Promise.reject(new BusinessWorkbenchApiError('卡片轮次暂不可读取', 'INTERNAL_ERROR', '', 500)));
  const open = vi.fn();
  try {
    await act(async () => root.render(<TaskMessage client={client} taskRef="task_one" roundNumber={1} visible onOpen={open} />));
    expect(host.querySelector('.task-message .task-progress')?.textContent).toBe(outcome === 'pending'
      ? '第 1 轮 · 已完成 · 正在读取任务结果…' : '第 1 轮 · 已完成 · 回答暂不可读取');
    expectClearedResult(host);
    expect(readProgress).toHaveBeenCalledWith('task_one', expect.any(AbortSignal), false);
    expect(readRound).toHaveBeenCalledWith('task_one', 1, expect.any(AbortSignal));
    if (outcome === 'pending') expect([...host.querySelectorAll('[role="status"]')].some(node => node.textContent === '第 1 轮 · 已完成 · 正在读取任务结果…')).toBe(true);
    else expect(host.querySelector('[role="alert"]')?.textContent).toContain('任务内容读取未完成：卡片轮次暂不可读取');
    await act(async () => [...host.querySelectorAll<HTMLButtonElement>('button')]
      .find(button => button.textContent === '查看任务详情')!.click());
    expect(open).toHaveBeenCalledWith('task_one', 1);
  } finally { await act(async () => root.unmount()); }
});

it('聊天仅按已收到的步骤和正文事件表达状态，冻结档位在详情查看', async () => {
  vi.useFakeTimers();
  const { client, readProgress, readRound, host, root } = setup();
  vi.stubGlobal('IntersectionObserver', undefined);
  const running = summary({ state: 'running', revision: 6, model_profile: modelProfile });
  const event: NonNullable<TaskProgress['latest_event']> = { sequence: 3, round_number: 1,
    kind: 'tool', state: 'dispatched', created_at: running.updated_at };
  readProgress.mockResolvedValue(progress(running, { latest_event: event }));
  const catalog = vi.spyOn(client, 'modelProfiles');
  const stream = vi.spyOn(client, 'taskAnswerStream').mockImplementation((_task, _round, _cursor, _receive, signal) =>
    new Promise<void>(resolve => signal.addEventListener('abort', () => resolve(), { once: true })));
  try {
    await act(async () => root.render(<TaskMessage client={client} taskRef="task_one" roundNumber={1}
      visible onOpen={vi.fn()} />));
    expect(host.querySelector('.task-message .task-progress[role="status"]')?.textContent).toBe('第 1 轮 · 正在执行');
    expect(host.querySelector('.task-model-profile')).toBeNull();
    expect(catalog).not.toHaveBeenCalled();
    expect(host.querySelector('.message-text')).toBeNull();
    expect(host.querySelector('.task-answer-draft')).toBeNull();
    expect(readProgress).toHaveBeenCalledTimes(1);
    expect(readRound).not.toHaveBeenCalled();

    readProgress.mockResolvedValue(progress(running, { latest_event: { ...event, round_number: 2 } }));
    await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
    expect(host.querySelector('.task-progress')?.textContent).toBe('第 1 轮 · 正在执行');
    const common = { task_ref: 'task_one', round_number: 1, draft_ref: 'draft_one',
      state: null, created_at: '2026-10-23T00:00:00Z' };
    await act(async () => {
      stream.mock.calls[0][3]({ ...common, event_type: 'answer.started', event_id: 'cursor_1', sequence: 1, delta_text: null });
    });
    expect(host.querySelector('.task-progress')?.textContent).toBe('第 1 轮 · 正在执行 · 等待正文');
    await act(async () => {
      stream.mock.calls[0][3]({ ...common, event_type: 'answer.delta', event_id: 'cursor_2', sequence: 2, delta_text: '已发布的安全正文。' });
    });
    expect(host.querySelector('.task-progress')?.textContent).toBe('第 1 轮 · 正在执行 · 已收到正文，继续处理');
    readProgress.mockResolvedValue(progress(running, { latest_event: { ...event, kind: 'validation' } }));
    await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
    expect(host.querySelector('.task-progress')?.textContent).toBe('第 1 轮 · 正在执行 · 正在核验回答');
    expect(host.querySelector('.task-answer-draft .message-text')?.textContent?.trim()).toBe('已发布的安全正文。');
    readProgress.mockResolvedValue(progress(running, { latest_event: { ...event, kind: 'model', state: 'unknown' } }));
    await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
    expect(host.querySelector('.task-progress')?.textContent).toBe('第 1 轮 · 正在执行 · 调用结果尚待确认');
    expect(host.querySelector('.task-model-profile')).toBeNull();
    expect(readProgress).toHaveBeenCalledTimes(4);
    expect(readRound).not.toHaveBeenCalled();
  } finally { await act(async () => root.unmount()); }
});

it.each([
  ['ANSWER_STREAM_INVALID', false], ['PERMISSION_DENIED', false],
  ['ANSWER_STREAM_INVALID', true], ['PERMISSION_DENIED', true]
] as const)('%s 后进度更新保留正文错误，显式刷新才重新订阅（进度中断=%s）', async (code, interrupted) => {
  vi.useFakeTimers();
  const { client, readProgress, readRound, host, root, click } = setup();
  readProgress.mockImplementation(async () => {
    if (interrupted && readProgress.mock.calls.length === 2)
      throw new BusinessWorkbenchApiError('进度服务暂不可用。', 'SERVICE_NOT_READY', '', 503);
    return progress(summary({ state: 'running', revision: readProgress.mock.calls.length }));
  });
  const body = '**可读摘要** 后续正文。';
  const common = { task_ref: 'task_one', round_number: 1, draft_ref: 'draft_one',
    state: null, created_at: '2026-10-23T00:00:00Z' };
  let fail!: () => void;
  const stream = vi.spyOn(client, 'taskAnswerStream')
    .mockImplementationOnce((_task, _round, _cursor, receive) => {
      receive({ ...common, event_type: 'answer.started', event_id: 'cursor_1', sequence: 1, delta_text: null });
      receive({ ...common, event_type: 'answer.delta', event_id: 'cursor_2', sequence: 2, delta_text: body });
      return new Promise<void>((_resolve, reject) => {
        fail = () => reject(new BusinessWorkbenchApiError('正文读取已经停止。', code, '', code === 'PERMISSION_DENIED' ? 403 : 0));
      });
    })
    .mockImplementation((_task, _round, _cursor, _receive, signal) => new Promise<void>(resolve => {
      signal.addEventListener('abort', () => resolve(), { once: true });
    }));
  try {
    await act(async () => root.render(<TaskPage client={client} visible taskRef="task_one" onSelect={vi.fn()} />));
    expect(host.querySelector('.task-answer-draft .message-text')?.textContent?.trim()).toBe('可读摘要 后续正文。');
    await act(async () => fail());
    expect(host.querySelector('.task-answer-draft')).toBeNull();
    expect(host.textContent).not.toContain(body);
    expect(host.textContent).toContain('正文读取已经停止。');
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
    expect(readProgress).toHaveBeenCalledTimes(3);
    expect(stream).toHaveBeenCalledOnce();
    expect(host.textContent).toContain('正文读取已经停止。');
    expect(readRound).not.toHaveBeenCalled();
    await click('刷新任务状态');
    expect(stream).toHaveBeenCalledTimes(2);
    expect(host.textContent).not.toContain('正文读取已经停止。');
  } finally { await act(async () => root.unmount()); }
});

it.each(['waiting_input', 'cancelled', 'revoked', 'failed'] as const)(
  '进度先到达 %s 时立即撤下运行草稿，中止原订阅并拒绝迟到正文', async state => {
    vi.useFakeTimers();
    const { client, readProgress, readRound, host, root } = setup();
    vi.stubGlobal('IntersectionObserver', undefined);
    readProgress.mockResolvedValueOnce(progress(summary({ state: 'running', revision: 3 })))
      .mockResolvedValue(progress(summary({ state, revision: 4 })));
    readRound.mockImplementation(() => new Promise(() => {}));
    const common = { task_ref: 'task_one', round_number: 1, draft_ref: 'draft_one',
      state: null, created_at: '2026-10-23T00:00:00Z' };
    const stream = vi.spyOn(client, 'taskAnswerStream').mockImplementation((_task, _round, _cursor, receive, signal) => {
      receive({ ...common, event_type: 'answer.started', event_id: 'cursor_1', sequence: 1, delta_text: null });
      receive({ ...common, event_type: 'answer.delta', event_id: 'cursor_2', sequence: 2, delta_text: '尚未完成的草稿正文' });
      return new Promise<void>(resolve => { signal.addEventListener('abort', () => resolve(), { once: true }); });
    });
    try {
      await act(async () => root.render(<>
        <TaskPage client={client} visible taskRef="task_one" onSelect={vi.fn()} />
        <TaskMessage client={client} visible taskRef="task_one" roundNumber={1} onOpen={vi.fn()} />
      </>));
      expect(host.textContent).toContain('尚未完成的草稿正文');
      expect(stream).toHaveBeenCalledOnce();
      await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
      expect(stream.mock.calls[0][4].aborted).toBe(true);
      expect(host.textContent).not.toContain('尚未完成的草稿正文');
      expect(host.textContent).not.toContain('已收到正文，继续处理');
      expect(host.querySelector('.task-progress')?.textContent).not.toBe('第 1 轮 · 正在执行 · 等待正文');
      expect(host.textContent).not.toContain('生成中，当前草稿可能撤回。');
      await act(async () => stream.mock.calls[0][3]({ ...common, event_type: 'answer.delta',
        event_id: 'cursor_3', sequence: 3, delta_text: '迟到正文' }));
      expect(host.textContent).not.toContain('迟到正文');
      expect(readRound).toHaveBeenCalledTimes(state === 'waiting_input' || state === 'cancelled' ? 1 : 0);
    } finally { await act(async () => root.unmount()); }
  });

it.each([
  ['stream', 'replace'], ['stream', 'permission'], ['stream', 'expiry'],
  ['progress', 'replace'],
] as const)('成功终态 %s 先到时按正文确认保留草稿，%s 交接正式结果', async (first, outcome) => {
  vi.useFakeTimers();
  const { client, readProgress, readRound, host, root } = setup();
  vi.stubGlobal('IntersectionObserver', undefined);
  readProgress.mockResolvedValueOnce(progress(summary({ state: 'running', revision: 3 })))
    .mockResolvedValue(progress(summary()));
  let resolve!: (value: TaskRound) => void, reject!: (reason: unknown) => void;
  readRound.mockImplementation(() => new Promise((yes, no) => { resolve = yes; reject = no; }));
  const common = { task_ref: 'task_one', round_number: 1, draft_ref: 'draft_one',
    state: null, created_at: '2026-10-23T00:00:00Z' };
  const parts = ['## 预算\n\n**范围**说明。\n', '- 预算为120万元。[^call_budget]\n', '[公开依据](https://example.test/) 后续内容。'];
  const body = parts.join('');
  let finish!: () => void, append!: (text: string) => void;
  let sequence = 1;
  const stream = vi.spyOn(client, 'taskAnswerStream').mockImplementation((_task, _round, _cursor, receive, signal) => {
    receive({ ...common, event_type: 'answer.started', event_id: 'cursor_1', sequence: 1, delta_text: null });
    append = text => {
      sequence += 1;
      receive({ ...common, event_type: 'answer.delta', event_id: `cursor_${sequence}`, sequence, delta_text: text });
    };
    append(parts[0]);
    finish = () => {
      sequence += 1;
      receive({ ...common, event_type: 'round.finished', event_id: `cursor_${sequence}`, sequence,
        draft_ref: null, state: 'completed', delta_text: null });
    };
    return new Promise<void>(done => signal.addEventListener('abort', () => done(), { once: true }));
  });
  try {
    await act(async () => root.render(<TaskMessage client={client} visible taskRef="task_one" roundNumber={1} onOpen={vi.fn()} />));
    for (let index = 1; index < parts.length; index += 1) {
      await act(async () => append(parts[index]));
      expect(host.querySelector('.task-answer-draft h2')?.textContent).toBe('预算');
      expect(host.querySelector('.task-answer-draft strong')?.textContent).toBe('范围');
      expect(host.querySelector('.task-answer-draft li')?.textContent).toContain('预算为120万元。[引用]');
      expect(host.querySelector('.task-answer-draft')?.textContent).not.toContain('call_budget');
      expect(host.querySelector('.task-answer-draft button')).toBeNull();
      expect(host.textContent).toContain('已收到正文，继续处理');
      expect(readRound).not.toHaveBeenCalled();
    }
    await act(async () => {
      if (first === 'stream') finish();
      else await vi.advanceTimersByTimeAsync(5000);
    });
    expect(stream).toHaveBeenCalledOnce();
    expect(readRound).toHaveBeenCalledOnce();
    expect(host.querySelector('.task-answer-draft') !== null).toBe(first === 'stream');
    expect(host.textContent).toContain('正在读取任务结果');
    expect(host.textContent).not.toContain('已收到正文，继续处理');
    if (outcome === 'replace') {
      await act(async () => resolve(round({ result: { ...result, outputs: [{ kind: 'message' as const, output_ref: 'out_answer', markdown: body.replace('[^call_budget]', '[^1]') }] } })));
      expect(host.querySelector('.task-answer-draft')).toBeNull();
      expect(host.querySelector('.task-result .message-text')?.textContent).toContain('预算为120万元');
      expect(host.querySelector('.task-result a[href="https://example.test/"]')?.textContent).toBe('公开依据');
      expect(host.querySelector('.task-result a[href="#citation-1"]')?.textContent).toBe('[1]');
    } else if (outcome === 'permission') {
      await act(async () => reject(new BusinessWorkbenchApiError('不可读取', 'PERMISSION_DENIED', '', 403)));
      expect(host.textContent).not.toContain('预算为120');
      expect(host.textContent).toContain('不可读取');
    } else {
      await act(async () => { await vi.advanceTimersByTimeAsync(TASK_RESULT_DISPLAY_MS); });
      expect(host.textContent).not.toContain('预算为120');
    }
  } finally { await act(async () => root.unmount()); }
});

it('正文网络中断后续读成功即撤下错误，不依赖进度版本变化', async () => {
  vi.useFakeTimers();
  const { client, readProgress, readRound, host, root } = setup();
  readProgress.mockResolvedValue(progress(summary({ state: 'running' })));
  const common = { task_ref: 'task_one', round_number: 1, draft_ref: 'draft_one',
    state: null, created_at: '2026-10-23T00:00:00Z' };
  const stream = vi.spyOn(client, 'taskAnswerStream')
    .mockImplementationOnce(async (_task, _round, _cursor, receive) => {
      receive({ ...common, event_type: 'answer.started', event_id: 'cursor_1', sequence: 1, delta_text: null });
      receive({ ...common, event_type: 'answer.delta', event_id: 'cursor_2', sequence: 2, delta_text: '已读草稿' });
      throw new TypeError('网络连接中断');
    }).mockImplementation((_task, _round, _cursor, receive, signal) => {
      receive({ ...common, event_type: 'answer.delta', event_id: 'cursor_3', sequence: 3, delta_text: '续读成功' });
      return new Promise<void>(resolve => { signal.addEventListener('abort', () => resolve(), { once: true }); });
    });
  try {
    await act(async () => root.render(<TaskPage client={client} visible taskRef="task_one" onSelect={vi.fn()} />));
    expect(host.textContent).toContain('正文订阅读取未完成');
    await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
    expect(stream).toHaveBeenCalledTimes(2);
    expect(stream.mock.lastCall?.[2]).toBe('cursor_2');
    expect(host.textContent).toContain('已读草稿续读成功');
    expect(host.textContent).not.toContain('正文订阅读取未完成');
    expect(readProgress).toHaveBeenCalledOnce();
    expect(readRound).not.toHaveBeenCalled();
  } finally { await act(async () => root.unmount()); }
});

it.each([503, 403])('活动任务进度读取遇到 HTTP %s 后按故障边界处理，正常终态停止轮询', async status => {
  vi.useFakeTimers();
  const { client, readProgress, readRound, host, root } = setup();
  vi.stubGlobal('IntersectionObserver', undefined);
  readProgress.mockResolvedValueOnce(progress(summary({ state: 'running', revision: 3 })))
    .mockRejectedValueOnce(new BusinessWorkbenchApiError('暂时无法读取进度',
      status === 403 ? 'PERMISSION_DENIED' : 'SERVICE_NOT_READY', '', status))
    .mockResolvedValue(progress(summary()));
  try {
    await act(async () => root.render(<TaskMessage client={client} taskRef="task_one" roundNumber={1}
      visible onOpen={vi.fn()} />));
    await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
    expect(host.textContent).toContain('暂时无法读取进度');
    expectClearedResult(host);
    await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
    expect(readProgress).toHaveBeenCalledTimes(status === 503 ? 3 : 2);
    expect(readRound).toHaveBeenCalledTimes(status === 503 ? 1 : 0);
    if (status === 503) expect(host.textContent).toContain('预算为120万元');
    await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
    expect(readProgress).toHaveBeenCalledTimes(status === 503 ? 3 : 2);
  } finally { await act(async () => root.unmount()); }
});

it('同一任务的历史轮卡片按轮次续核正文，不重复读取当前进度', async () => {
  vi.useFakeTimers();
  const { client, read, readProgress, readRound, host, root } = setup();
  vi.stubGlobal('IntersectionObserver', undefined);
  read.mockResolvedValue(summary({ round_number: 7, revision: 30 }));
  readRound.mockImplementation(async (_taskRef, roundNumber) => round({ round_number: roundNumber,
    is_current: false, ...(roundNumber === 1 ? { state: 'waiting_input', question: '第一轮原问题',
      question_options: [{ option_id: 'first', label: '历史选项', description: '仅供查看' }],
      result: { ...result, state: 'waiting_input', outputs: [] } }
      : { result: { ...result, outputs: [{ kind: 'message' as const, output_ref: 'out_answer', markdown: `第${roundNumber}轮已授权回答` }] } }) }));
  try {
    await act(async () => root.render(<>{Array.from({ length: 6 }, (_, index) =>
      <TaskMessage key={index} client={client} taskRef="task_one" roundNumber={index + 1} visible onOpen={vi.fn()} />)}</>));
    expect(readProgress).toHaveBeenCalledWith('task_one', expect.any(AbortSignal), false);
    expect(readProgress).toHaveBeenCalledTimes(1);
    expect(readRound).toHaveBeenCalledTimes(6);
    expect(host.querySelector('.task-message h3')).toBeNull();
    const historicalChoice = host.querySelector<HTMLInputElement>('[aria-label="追问"] input[value="first"]');
    expect(historicalChoice?.labels?.[0]?.textContent).toContain('历史选项');
    expect(historicalChoice?.matches(':disabled')).toBe(true);
    for (let minute = 1; minute <= 2; minute += 1) {
      await act(async () => { await vi.advanceTimersByTimeAsync(TASK_RESULT_REFRESH_MS); });
      expect(readProgress).toHaveBeenCalledTimes(1);
      expect(readRound).toHaveBeenCalledTimes(6 * (minute + 1));
      for (let roundNumber = 1; roundNumber <= 6; roundNumber += 1) {
        expect(readRound).toHaveBeenCalledWith('task_one', roundNumber, expect.any(AbortSignal));
        expect(host.textContent).toContain(roundNumber === 1 ? '第一轮原问题' : `第${roundNumber}轮已授权回答`);
      }
    }
  } finally { await act(async () => root.unmount()); }
});

it('轮次输出按原地址复制，更多操作按任务复制原问题', async () => {
  const { client, readProgress, readRound, host, root } = setup();
  const writeText = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
  const feedback = vi.spyOn(client, 'taskFeedback');
  const complete = '预算为120万元。\n\n[^1]: 资料 1 · 第1段';
  const file = vi.spyOn(client, 'taskOutputFile').mockResolvedValue(new File([complete], '回答.md'));
  try {
    await act(async () => root.render(<TaskPage client={client} visible taskRef="task_one" onSelect={vi.fn()} />));
    const actions = host.querySelector('[aria-label="任务辅助操作"]')!;
    expect(host.querySelectorAll('[aria-label="任务辅助操作"]')).toHaveLength(1);
    const audit = [...actions.querySelectorAll('button')].find(button => button.textContent === '核对正文依据')!;
    expect(audit.getAttribute('aria-pressed')).toBe('false');
    expect(host.querySelector('.task-result')?.textContent).not.toContain('核对正文依据');
    await act(async () => audit.click());
    expect(audit.getAttribute('aria-pressed')).toBe('true');
    expect(host.querySelector('.markdown-block')?.textContent).toContain('本区块未附行内来源');
    await act(async () => audit.click());
    expect(host.querySelector('.markdown-block')?.textContent).not.toContain('本区块未附行内来源');
    expect(actions.querySelector('[aria-label="复制问题"]')).not.toBeNull();
    expect(host.querySelector('.task-result [aria-label="复制回答"]')).not.toBeNull();
    expect(host.querySelector('.task-result [aria-label="复制区块"]')).not.toBeNull();
    for (const [label, value] of [['复制问题', summary().goal], ['复制回答', complete], ['复制区块', '预算为120万元。']]) {
      const buttons = host.querySelectorAll<HTMLButtonElement>(`[aria-label="${label}"]`);
      expect(buttons).toHaveLength(1);
      expect(actions.contains(buttons[0])).toBe(label === '复制问题');
      await act(async () => buttons[0].click());
      expect(writeText).toHaveBeenLastCalledWith(value);
    }
    expect(readProgress).toHaveBeenCalledTimes(1);
    expect(readRound).toHaveBeenCalledTimes(1);
    expect(feedback).not.toHaveBeenCalled();
    expect(file).toHaveBeenCalledTimes(1);
    expect(file).toHaveBeenCalledWith('task_one', 1, 'out_answer', 'md', expect.any(AbortSignal));
  } finally { await act(async () => root.unmount()); }
});

it('正文拒权仍可按查看轮次复制安全反馈，迟到的跨账户响应不能进入剪贴板', async () => {
  const { client, readRound, host, root } = setup();
  const writeText = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
  readRound.mockRejectedValue(new BusinessWorkbenchApiError('来源已撤权', 'PERMISSION_DENIED', '', 403));
  const reference = { format_version: 1 as const, conversation_id: 'conversation_one', task_ref: 'task_one',
    original_round_number: 1, viewed_round_number: 1, current_round_number: 2, task_revision: 9,
    trace_id: 'trc_original', created_at: '2026-10-08T02:00:00Z' };
  const read = vi.spyOn(client, 'taskFeedback').mockResolvedValue(reference);
  try {
    await act(async () => root.render(<TaskPage client={client} visible taskRef="task_one" onSelect={vi.fn()} />));
    expect(read).not.toHaveBeenCalled();
    const button = host.querySelector<HTMLButtonElement>('[aria-label="复制反馈引用"]')!;
    expect(button.closest('[aria-label="任务辅助操作"]')).not.toBeNull();
    expect(host.textContent).not.toContain('核对正文依据');
    expect(host.querySelector('[aria-label="复制回答"]')).toBeNull();
    await act(async () => button.click());
    expect(read).toHaveBeenCalledWith('task_one', 1, undefined, expect.any(AbortSignal));
    expect(JSON.parse(writeText.mock.calls[0][0])).toEqual(reference);
    expect(readRound).toHaveBeenCalledTimes(1);
    let finish!: (value: typeof reference) => void;
    read.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
    await act(async () => button.click());
    await act(async () => {
      finish(reference);
      queueMicrotask(() => client.clearSession());
    });
    expect(writeText).toHaveBeenCalledTimes(1);
  } finally { await act(async () => root.unmount()); }
});

function toggleActivities(host: ParentNode) {
  host.querySelector<HTMLButtonElement>('.task-activity-toggle')!.click();
}

it('聊天展开后手动加载更早步骤，续页混入其他轮次时清除该窗口', async () => {
  const { client, host, root, click } = setup();
  vi.stubGlobal('IntersectionObserver', undefined);
  const event = { round_number: 1, state: 'completed' as const, created_at: '2026-10-08T02:00:00Z' };
  const readEvents = vi.mocked(client.taskHistoryEvents)
    .mockResolvedValueOnce({ task_ref: 'task_one', round_number: 1, revision: 4,
      next_before_sequence: 9, resume_after_sequence: 9,
      items: [{ ...event, sequence: 9, kind: 'model', activity: null }] })
    .mockResolvedValueOnce({ task_ref: 'task_one', round_number: 1, revision: 4,
      next_before_sequence: 2,
      items: [{ ...event, sequence: 2, kind: 'tool', activity: 'knowledge.search', result_status: 'success' }] })
    .mockResolvedValueOnce({ task_ref: 'task_one', round_number: 1, revision: 4, next_before_sequence: null,
      items: [{ ...event, round_number: 2, sequence: 1, kind: 'tool', activity: 'attachment.read' }] });
  try {
    await act(async () => root.render(<TaskMessage client={client} taskRef="task_one" roundNumber={1}
      visible onOpen={vi.fn()} />));
    expect(host.querySelector('.task-activity-toggle')).not.toBeNull();
    expect(readEvents).toHaveBeenCalledTimes(1);
    await act(async () => toggleActivities(host));
    expect(readEvents).toHaveBeenCalledTimes(1);
    await click('加载更早步骤');
    expect(readEvents).toHaveBeenCalledTimes(2);
    expect(readEvents).toHaveBeenLastCalledWith('task_one', 1, 9, expect.any(AbortSignal));
    expect(host.querySelector('.task-activity-list')?.textContent).toContain('检索资料 已完成');
    expect(host.querySelector('[data-sequence="2"]')).not.toBeNull();
    await click('加载更早步骤');
    expect(host.querySelector('[aria-label="处理过程"] ol')).toBeNull();
    expect(host.textContent).toContain('请求未完成，请刷新核对当前任务。');
  } finally { await act(async () => root.unmount()); }
});

it.each(['completed', 'waiting_input'] as const)('相同三条步骤下，聊天和详情按本轮 %s 表达结论并保留拒绝回执', async state => {
  const { client, readProgress, readRound, host, root } = setup();
  vi.stubGlobal('IntersectionObserver', undefined);
  const task = summary(state === 'waiting_input'
    ? { state, question: '请确认范围', question_step_ref: 'question_scope' } : { state });
  readProgress.mockResolvedValue(progress(task));
  readRound.mockResolvedValue(currentRound(task));
  const event = { round_number: 1, state: 'completed' as const, created_at: task.created_at };
  vi.mocked(client.taskHistoryEvents).mockResolvedValue({ task_ref: task.task_ref, round_number: 1,
    revision: task.revision, items: [
      { ...event, sequence: 1, kind: 'validation', activity: 'validation', result_status: 'rejected' },
      { ...event, sequence: 2, kind: 'model', activity: null, result_status: null },
      { ...event, sequence: 3, kind: 'validation', activity: null, result_status: null }
    ] });
  try {
    await act(async () => root.render(<>
      <TaskMessage client={client} taskRef={task.task_ref} roundNumber={1} visible onOpen={vi.fn()} />
      <TaskPage client={client} taskRef={task.task_ref} visible onSelect={vi.fn()} />
    </>));
    const expected = state === 'completed' ? '第 1 轮 · 已完成' : '第 1 轮 · 等待补充信息';
    expect([...host.querySelectorAll('.task-progress')].map(node => node.textContent)).toEqual([expected, expected]);
    const card = host.querySelector('.task-message')!;
    expect(card.classList.contains('answered')).toBe(state === 'completed');
    expect(Boolean(card.querySelector('.visually-hidden .task-progress'))).toBe(state === 'completed');
    expect(Boolean(card.querySelector('.task-result + .task-activities'))).toBe(state === 'completed');
    expect(card.querySelector('[aria-label="更多消息操作"][popovertarget]')).not.toBeNull();
    expect(card.querySelector('.message-more')?.textContent).toContain('查看任务详情');
    expect(host.querySelector('.task-activity-summary')?.textContent).toBe('第 1 轮处理步骤');
    await act(async () => toggleActivities(host));
    await selectTaskView(host, '执行记录');
    expect([...host.querySelectorAll('[data-sequence="1"] .task-activity-outcome')]
      .map(node => node.textContent)).toEqual(['未通过检查', '未通过检查']);
    expect(host.querySelector('.task-message .published-output') !== null).toBe(state === 'completed');
    expect(host.querySelector('.task-message [aria-label="追问"]') !== null).toBe(state === 'waiting_input');
  } finally { await act(async () => root.unmount()); }
});

it('聊天和详情共用步骤回执，终态中的派发和未知不冒充执行完成或远端耗时', async () => {
  const { client, host, root } = setup();
  vi.stubGlobal('IntersectionObserver', undefined);
  const event = { round_number: 1, kind: 'tool' as const, activity: 'tool' as const,
    state: 'completed' as const, created_at: '2026-10-08T02:00:00Z' };
  vi.mocked(client.taskHistoryEvents).mockResolvedValue({ task_ref: 'task_one', round_number: 1, revision: 4,
    items: [
      { ...event, sequence: 6, result_status: 'unavailable' },
      { ...event, sequence: 7, result_status: 'needs_input' },
      { ...event, sequence: 8, state: 'dispatched', parent_sequence: 5 },
      { ...event, sequence: 9, state: 'unknown', completed_at: '2026-10-08T02:01:00Z' }
    ] });
  try {
    await act(async () => root.render(<>
      <TaskMessage client={client} taskRef="task_one" roundNumber={1} visible onOpen={vi.fn()} />
      <TaskPage client={client} taskRef="task_one" visible onSelect={vi.fn()} />
    </>));
    await act(async () => toggleActivities(host));
    await selectTaskView(host, '执行记录');
    for (const surface of ['.task-message', '.task-detail']) {
      const node = host.querySelector(surface)!;
      expect([...node.querySelectorAll('.task-activity-outcome')].map(item => item.textContent))
        .toEqual(['未能完成', '需要补充信息', '已发起，尚无回执', '结果尚未确认']);
      expect(node.querySelector<HTMLLIElement>('[data-sequence="8"]')?.value).toBe(8);
      expect(node.querySelector('[data-sequence="8"]')?.getAttribute('data-parent-sequence')).toBe('5');
      expect(node.querySelector('[data-sequence="9"]')?.textContent).not.toMatch(/耗时|记录时长/);
    }
  } finally { await act(async () => root.unmount()); }
});

it('最新关联聊天卡片跟随继续后的新轮，更早卡片保留原轮并共享进度', async () => {
  const { client, readProgress, readRound, host, root } = setup();
  vi.stubGlobal('IntersectionObserver', undefined);
  readProgress.mockResolvedValue(progress(summary({ round_number: 2, revision: 9 }), { latest_message_id: 'latest' }));
  const firstRound = round({ state: 'waiting_input', reason_code: 'user_input', question: '请补充决算原件。', question_step_ref: 'step_original',
    result: { ...result, state: 'waiting_input', outputs: [{ kind: 'message' as const, output_ref: 'out_answer', markdown: '首轮原结果' }] } });
  readRound.mockResolvedValueOnce(firstRound).mockImplementation(async (_ref, number) => number === 1
    ? { ...firstRound, is_current: false } : round({ round_number: number, revision: 9,
      result: { ...result, outputs: [{ kind: 'message' as const, output_ref: 'out_answer', markdown: '继续后的新结果' }] } }));
  vi.mocked(client.taskHistoryEvents).mockImplementation(async (_ref, number) => ({
    task_ref: 'task_one', round_number: number, revision: 9, items: [{ sequence: number,
      round_number: number, kind: 'tool', state: 'completed', activity: 'attachment.read', tool_ref: 'attachment.read',
      result_status: number === 2 ? 'success' : 'unavailable', created_at: '2026-10-08T02:00:00Z' }]
  }));
  const previous = subscribeTaskRoundReads(client, () => ({ taskRef: 'task_one' }), vi.fn());
  try {
    await previous.read('task_one', 1, firstRound.revision, 'conversation_one', new AbortController().signal, vi.fn());
    await act(async () => root.render(<>
      <TaskMessage client={client} taskRef="task_one" roundNumber={1} messageId="earlier" visible onOpen={vi.fn()} />
      <TaskMessage client={client} taskRef="task_one" roundNumber={1} messageId="latest" visible onOpen={vi.fn()} />
    </>));
    const cards = host.querySelectorAll('.task-message');
    expect(cards[0].textContent).toContain('首轮原结果');
    expect(cards[0].textContent).toContain(firstRound.question);
    expect(cards[0].querySelector('textarea:enabled')).toBeNull();
    expect(cards[1].textContent).toContain('继续后的新结果');
    expect(readProgress).toHaveBeenCalledTimes(1);
    expect(readRound).toHaveBeenCalledTimes(3);
    expect([...cards].map(card => card.querySelector('.task-activity-summary')?.textContent)).toEqual(['第 1 轮处理步骤', '第 2 轮处理步骤']);
    expect(cards[0].querySelector('.task-progress')?.textContent).toBe('第 1 轮 · 等待补充信息');
    expect(cards[1].querySelector('.task-progress')?.textContent).toBe('第 2 轮 · 已完成');
    await act(async () => cards.forEach(card => {
      toggleActivities(card);
    }));
    expect(cards[0].textContent).toContain('读取会话附件 未能完成');
    expect(cards[1].textContent).toContain('读取会话附件 已完成');
    expect(vi.mocked(client.taskHistoryEvents).mock.calls.map(call => call.slice(0, 2)))
      .toEqual([['task_one', 1], ['task_one', 2]]);
    expect(client.taskHistory).not.toHaveBeenCalled();
  } finally { previous.dispose(); await act(async () => root.unmount()); }
});

it('同轮卡片共用活动读取，任务撤权后从空快照重新核对历史', async () => {
  vi.useFakeTimers();
  const { client, readProgress, host, root } = setup();
  vi.stubGlobal('IntersectionObserver', undefined);
  readProgress.mockResolvedValueOnce(progress(summary({ state: 'running', revision: 4 })))
    .mockResolvedValue(progress(summary({ state: 'revoked', revision: 5 })));
  vi.spyOn(client, 'taskAnswerStream').mockImplementation(async () => new Promise(() => {}));
  const events = vi.mocked(client.taskHistoryEvents).mockResolvedValueOnce({
    task_ref: 'task_one', round_number: 1, revision: 4, resume_after_sequence: 1,
    items: [{ sequence: 1, round_number: 1, activity: 'attachment.read', kind: 'tool', state: 'completed',
      result_status: 'success', created_at: '2026-10-08T02:00:00Z' }]
  }).mockResolvedValue({ task_ref: 'task_one', round_number: 1, revision: 5, resume_after_sequence: 0, items: [] });
  try {
    await act(async () => root.render(<>
      <TaskMessage client={client} taskRef="task_one" roundNumber={1} visible onOpen={vi.fn()} />
      <TaskPage client={client} taskRef="task_one" visible onSelect={vi.fn()} />
    </>));
    expect(events).toHaveBeenCalledTimes(1);
    expect(host.querySelector('.task-message .task-activity-summary')?.textContent).toBe('第 1 轮处理步骤');
    await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
    expect(events.mock.calls.map(call => call[4])).toEqual([undefined, undefined]);
    expect(host.querySelector('.task-message [aria-label="处理过程"]')).toBeNull();
    expect(host.textContent).toContain('授权已撤销');
  } finally { await act(async () => root.unmount()); }
});

it('聊天收起时显示业务活动，展开后保留原轮结果与阅读范围', async () => {
  vi.useFakeTimers();
  const { client, readProgress, readRound, host, root } = setup();
  vi.stubGlobal('IntersectionObserver', undefined);
  vi.spyOn(client, 'taskAnswerStream').mockImplementation(async () => new Promise(() => {}));
  readProgress.mockResolvedValue(progress(summary({ state: 'running' })));
  const event = { round_number: 1, kind: 'tool' as const, state: 'completed' as const,
    created_at: '2026-10-08T02:00:00Z', activity: 'attachment.read' as const, tool_ref: 'attachment.read' };
  let page: TaskHistoryEvents = { task_ref: 'task_one', round_number: 1, revision: 4, items: [
    { ...event, sequence: 1, result_status: 'rejected', rejection_category: 'internal_rejection',
      issues: [{ code: 'private_code', field: 'internal_field' }] },
    { ...event, sequence: 2, state: 'unknown' },
    { ...event, sequence: 3, result_status: 'success', attachment_number: 1,
      attachment_filename: '同名资料.docx', reading_coverage: [{ reading_ref: 'private_reading_ref',
      start_unit: 0, start_character: 0, end_unit: 60, end_character: 0, total_units: 62,
      read_characters: 1388, reached_end: false }] },
    { ...event, sequence: 4, result_status: 'success', attachment_number: 2, attachment_filename: '同名资料.docx' },
    { ...event, sequence: 5, activity: 'task.prepare_answer', tool_ref: 'task.prepare_answer', state: 'dispatched' },
    { ...event, sequence: 6, state: 'dispatched' }, { ...event, sequence: 7, state: 'dispatched' }
  ] };
  vi.mocked(client.taskHistoryEvents).mockImplementation(async () => page);
  const render = () => root.render(<TaskMessage client={client} taskRef="task_one" roundNumber={1}
    visible onOpen={vi.fn()} />);
  const expand = async () => act(async () => {
    toggleActivities(host);
  });
  try {
    await act(async () => render());
    expect(host.querySelector('.task-activity-summary')?.textContent).toBe('第 1 轮处理步骤');
    expect(host.querySelector('[aria-label="处理过程"] ol')).toBeNull();
    await expand();
    expect(client.taskHistoryEvents).toHaveBeenCalledOnce();
    expect(client.taskHistory).not.toHaveBeenCalled();
    const process = host.querySelector<HTMLElement>('[aria-label="处理过程"]')!;
    expect(process.textContent).toContain('读取会话附件 未通过检查');
    expect(process.textContent).toContain('读取会话附件 结果尚未确认');
    expect(process.textContent).toContain('部件 1 的第 1 个字符至部件 60 末尾（共 62 个部件）；本次读取 1388 字符');
    expect(process.textContent).toContain('本次覆盖部分内容');
    expect(process.textContent).toContain('核验回答依据 进行中');
    const steps = process.querySelectorAll('li');
    expect(steps).toHaveLength(7);
    expect(steps[0].textContent).not.toContain('本轮附件');
    expect(steps[1].textContent).not.toContain('本轮附件');
    expect(steps[2].textContent).toContain('本轮附件 1 · 同名资料.docx');
    expect(steps[3].textContent).toContain('本轮附件 2 · 同名资料.docx');
    expect(process.textContent).not.toMatch(/attachment\.read|task\.prepare_answer|private_|internal_/);

    page = { ...page, revision: 5, items: [...page.items.map(item => item.state === 'dispatched'
      ? { ...item, state: 'completed' as const, result_status: 'success' as const } : item), { ...event, sequence: 8,
      activity: 'task.prepare_answer', tool_ref: 'task.prepare_answer', result_status: 'success' }, { ...event, sequence: 9, kind: 'validation', activity: null,
      tool_ref: null, result_status: 'success' }] };
    readProgress.mockResolvedValue(progress(summary({ revision: 5 })));
    readRound.mockResolvedValue(round({ revision: 5 }));
    await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
    expect(host.textContent).toContain('预算为120万元');
    expect(process.querySelector('button[aria-controls]')?.getAttribute('aria-expanded')).toBe('true');
    expect(process.querySelector('.task-activity-summary')?.textContent).toBe('第 1 轮处理步骤');
    expect(process.textContent).not.toContain('核验回答 已完成');
    expect(client.taskHistoryEvents).toHaveBeenCalledTimes(2);

    await act(async () => root.render(null));
    await act(async () => render());
    expect(client.taskHistoryEvents).toHaveBeenCalledTimes(3);
    await expand();
    expect(client.taskHistoryEvents).toHaveBeenLastCalledWith('task_one', 1, undefined, expect.any(AbortSignal), undefined);
    expect(host.querySelector('[aria-label="处理过程"]')?.textContent).toContain('同名资料.docx');
  } finally { await act(async () => root.unmount()); }
});

it('历史活动按回执展示字符范围、空结果与失败原因', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const host = document.createElement('div');
  const root = createRoot(host);
  const event = { round_number: 1, kind: 'tool' as const, state: 'completed' as const,
    created_at: '2026-10-08T02:00:00Z', activity: 'attachment.read' as const, tool_ref: 'attachment.read', result_status: 'success' as const };
  const coverage = { reading_ref: 'private_reading_ref', total_units: 1, start_unit: 0,
    start_character: 1388, end_unit: 0, end_character: 2776, read_characters: 1388, reached_end: false };
  const page: TaskHistoryEvents = { task_ref: 'task_one', round_number: 1, revision: 4, items: [
    { ...event, sequence: 1, reading_coverage: [coverage] },
    { ...event, sequence: 2, reading_coverage: [{ ...coverage, start_character: 2776,
      end_unit: 1, end_character: 0, read_characters: 17, reached_end: true }] },
    { ...event, sequence: 3, reading_coverage: [{ ...coverage, start_character: 0,
      end_character: 0, read_characters: 0, unreadable_units: [0] }] },
    { ...event, sequence: 4, kind: 'model', activity: 'request', tool_ref: null, result_status: null, reason_code: 'model_not_dispatched' },
    { ...event, sequence: 5, kind: 'validation', activity: 'validation', tool_ref: null, result_status: null, reason_code: 'authorization_timeout' },
    { ...event, sequence: 6, kind: 'validation', activity: null, tool_ref: null },
    { ...event, sequence: 7, kind: 'model', activity: null, tool_ref: null, result_status: null },
    { ...event, sequence: 8, state: 'dispatched', result_status: null },
    { ...event, sequence: 9, activity: 'task.prepare_answer', tool_ref: 'task.prepare_answer', result_status: 'rejected' }
  ] };
  try {
    await act(async () => root.render(<TaskActivities page={page} busy={false} updates={false} activeRound={false}
      error="" loadMore={vi.fn()} refresh={vi.fn()} />));
    expect(host.querySelector('.task-activity-summary')?.textContent).toBe('第 1 轮处理步骤');
    await act(async () => { toggleActivities(host); });
    const items = host.querySelectorAll('li');
    expect(items[0].textContent).toContain('页或部件 1 的第 1389–2776 个字符（共 1 个页或部件）；本次读取 1388 字符');
    expect(items[1].textContent).toContain('页或部件 1 的第 2777 个字符至页或部件 1 末尾');
    expect(items[1].textContent).toContain('本次覆盖部分内容');
    expect(items[2].textContent).toContain('本次未取得可读文字');
    expect(items[2].textContent).toContain('有 1 处无法读取');
    expect(items[2].textContent).not.toContain('读取范围');
    expect(host.textContent).not.toContain('private_reading_ref');
    expect(items[3].textContent).toContain('处理请求 未能完成');
    expect(items[3].textContent).toContain('模型调用未能派发');
    expect(items[4].textContent).toContain('核验回答 未能完成');
    expect(items[4].textContent).toContain('资料权限核验超时');
    expect(items[5].textContent).toContain('读取会话附件 已发起');
    expect(items).toHaveLength(7);
  } finally { await act(async () => root.unmount()); }
});

it.each(['latest', 'older'] as const)('聊天处理过程 %s 页明确拒权后清除旧记录，重读成功清除错误', async pageKind => {
  vi.useFakeTimers();
  const { client, readProgress, host, root, click } = setup();
  vi.stubGlobal('IntersectionObserver', undefined);
  vi.spyOn(client, 'taskAnswerStream').mockImplementation(async () => new Promise(() => {}));
  readProgress.mockResolvedValueOnce(progress(summary({ state: 'running' })))
    .mockResolvedValue(progress(summary({ state: 'running', revision: 5 })));
  const page: TaskHistoryEvents = { task_ref: 'task_one', round_number: 1, revision: 4, next_before_sequence: 3,
    items: [{ sequence: 3, round_number: 1, kind: 'tool', state: 'completed', activity: 'attachment.read', tool_ref: 'attachment.read',
      result_status: 'success', created_at: '2026-10-08T02:00:00Z' }] };
  const readEvents = vi.mocked(client.taskHistoryEvents).mockResolvedValueOnce(page)
    .mockRejectedValue(new BusinessWorkbenchApiError('当前不可读取处理过程', 'PERMISSION_DENIED', '', 403));
  try {
    await act(async () => root.render(<TaskMessage client={client} taskRef="task_one" roundNumber={1}
      visible onOpen={vi.fn()} />));
    await act(async () => {
      toggleActivities(host);
    });
    expect(host.textContent).toContain('读取会话附件 已完成');
    if (pageKind === 'latest') await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
    else await click('加载更早步骤');
    expect(host.textContent).toContain('当前不可读取处理过程');
    expect(host.textContent).not.toContain('读取会话附件 已完成');
    expect(host.querySelector('[aria-label="处理过程"] ol')).toBeNull();

    readEvents.mockResolvedValue({ ...page, revision: 5 });
    await click('重新读取处理过程');
    expect(host.textContent).toContain('读取会话附件 已完成');
    expect(host.textContent).not.toContain('当前不可读取处理过程');
    expect(readEvents).toHaveBeenLastCalledWith('task_one', 1, undefined, expect.any(AbortSignal), undefined);
  } finally { await act(async () => root.unmount()); }
});

it.each(['rounds', 'events'] as const)('%s 单独拒权只撤下该资源，其他获权响应和正文仍可显示', async denied => {
  const { client, host, root, click } = setup();
  const directory: TaskHistory = { task_ref: 'task_one', current_round: 1, revision: 4,
    total_usage: null, items: [{ round_number: 1, state: 'completed', started_at: summary().created_at,
      updated_at: summary().updated_at, deadline_at: summary().updated_at, timeout_seconds: 60,
      limits: { model_calls: 96 }, usage: { model_calls: 2 } }] };
  const events: TaskHistoryEvents = { task_ref: 'task_one', round_number: 1, revision: 4, items: [{
    sequence: 1, round_number: 1, kind: 'tool', state: 'completed', tool_ref: 'previous_private_step',
    result_status: 'success', created_at: '2026-10-08T02:00:00Z'
  }] };
  let finishRounds!: (value: TaskHistory) => void, rejectRounds!: (reason: unknown) => void;
  let finishEvents!: (value: TaskHistoryEvents) => void, rejectEvents!: (reason: unknown) => void;
  vi.mocked(client.taskHistory).mockImplementationOnce(() => new Promise((resolve, reject) => {
    finishRounds = resolve; rejectRounds = reject;
  }));
  vi.mocked(client.taskHistoryEvents).mockImplementationOnce(() => new Promise((resolve, reject) => {
    finishEvents = resolve; rejectEvents = reject;
  }));
  try {
    await act(async () => root.render(<TaskPage client={client} taskRef="task_one" visible onSelect={vi.fn()} />));
    await selectTaskView(host, '用量与配置');
    await act(async () => (denied === 'rounds' ? rejectRounds : rejectEvents)(
      new BusinessWorkbenchApiError('当前不可读取处理过程', 'PERMISSION_DENIED', '', 403)));
    await act(async () => { if (denied === 'rounds') finishEvents(events); else finishRounds(directory); });
    if (denied === 'events') {
      expect(vi.mocked(client.taskHistory).mock.calls[0][2]?.aborted).toBe(false);
      await selectTaskView(host, '执行记录');
    }
    expect(host.textContent).toContain('当前不可读取处理过程');
    await selectTaskView(host, '任务概览');
    expect(host.textContent).toContain('预算为120万元。');
    if (denied === 'rounds') {
      await selectTaskView(host, '执行记录');
      expect(host.textContent).toContain('previous_private_step');
      expect(host.querySelector('[aria-label="本轮预算与消耗"]')).toBeNull();
      expect(vi.mocked(client.taskHistoryEvents).mock.calls[0][3]?.aborted).toBe(false);
    } else {
      expect(host.textContent).not.toContain('previous_private_step');
      await selectTaskView(host, '用量与配置');
      expect(host.querySelector('[aria-label="本轮预算与消耗"]')).not.toBeNull();
    }

    vi.mocked(client.taskHistory).mockResolvedValue(directory);
    vi.mocked(client.taskHistoryEvents).mockResolvedValue(events);
    await click('刷新任务状态');
    await selectTaskView(host, '执行记录');
    expect(host.textContent).toContain('previous_private_step');
    await selectTaskView(host, '用量与配置');
    expect(host.querySelector('[aria-label="本轮预算与消耗"]')).not.toBeNull();
    expect(host.textContent).not.toContain('当前不可读取处理过程');
  } finally { await act(async () => root.unmount()); }
});

it('目录和步骤同时读取失败时可单独重读步骤，保留目录的错误', async () => {
  const { client, host, root, click } = setup();
  const rounds = vi.mocked(client.taskHistory).mockRejectedValue(
    new BusinessWorkbenchApiError('轮次目录暂不可用', 'UNAVAILABLE', '', 503));
  const events = vi.mocked(client.taskHistoryEvents).mockRejectedValueOnce(
    new BusinessWorkbenchApiError('执行记录暂不可用', 'UNAVAILABLE', '', 503));
  try {
    await act(async () => root.render(<TaskPage client={client} taskRef="task_one" visible onSelect={vi.fn()} />));
    await selectTaskView(host, '用量与配置');
    expect(host.textContent).toContain('轮次目录暂不可用');
    await selectTaskView(host, '执行记录');
    expect(host.textContent).toContain('执行记录暂不可用');
    await click('重新读取执行记录');
    expect(host.textContent).not.toContain('执行记录暂不可用');
    expect(rounds).toHaveBeenCalledTimes(1);
    await selectTaskView(host, '用量与配置');
    expect(host.textContent).toContain('轮次目录暂不可用');
    expect(events).toHaveBeenCalledTimes(2);
  } finally { await act(async () => root.unmount()); }
});

it.each(['rounds', 'events'] as const)('%s 发现任务不可见后，各轮共享视图清空且另一在途响应不能恢复', async denied => {
  const { client, readProgress, readRound, host, root, click } = setup();
  vi.stubGlobal('IntersectionObserver', undefined);
  const current = progress(summary({ round_number: 2, revision: 5 }));
  const missing = new BusinessWorkbenchApiError('任务或会话不可见', 'TASK_NOT_FOUND', '', 404);
  readProgress.mockResolvedValueOnce(current).mockRejectedValue(missing);
  readRound.mockImplementation(async (_taskRef, number) => round({ round_number: number,
    revision: number === 1 ? 4 : 5, is_current: number === 2,
    result: { ...result, outputs: [{ kind: 'message', output_ref: 'out_answer', markdown: `第${number}轮私有回答` }] } }));
  const directory: TaskHistory = { task_ref: 'task_one', current_round: 2, revision: 5,
    total_usage: null, items: [] };
  const events = (number: number): TaskHistoryEvents => ({ task_ref: 'task_one', round_number: number,
    revision: 5, items: [{ sequence: 1, round_number: number, kind: 'tool', state: 'completed',
      activity: 'attachment.read', attachment_number: number, attachment_filename: `第${number}轮附件.docx`,
      created_at: '2026-10-08T02:00:00Z', result_status: 'success' }] });
  let finishRounds!: (value: TaskHistory) => void, rejectRounds!: (reason: unknown) => void;
  let finishEvents!: (value: TaskHistoryEvents) => void, rejectEvents!: (reason: unknown) => void;
  vi.mocked(client.taskHistory).mockImplementationOnce(() => new Promise((resolve, reject) => {
    finishRounds = resolve; rejectRounds = reject;
  }));
  vi.mocked(client.taskHistoryEvents).mockImplementationOnce(() => new Promise((resolve, reject) => {
    finishEvents = resolve; rejectEvents = reject;
  })).mockImplementation(async (_taskRef, number) => events(number));
  try {
    await act(async () => root.render(<>
      <TaskPage client={client} taskRef="task_one" visible onSelect={vi.fn()} />
      <TaskMessage client={client} taskRef="task_one" roundNumber={1} visible onOpen={vi.fn()} />
    </>));
    await act(async () => toggleActivities(host));
    expect(host.textContent).toContain('第1轮私有回答');
    expect(host.textContent).toContain('第2轮私有回答');
    expect(host.textContent).toContain('第1轮附件.docx');
    await act(async () => (denied === 'rounds' ? rejectRounds : rejectEvents)(missing));
    await act(async () => { if (denied === 'rounds') finishEvents(events(2)); else finishRounds(directory); });
    expect(host.textContent).toContain(missing.message);
    expect(host.textContent).not.toContain('私有回答');
    expect(host.textContent).not.toContain('轮附件.docx');
    expect(host.querySelector('[aria-label="执行轮次"]')).toBeNull();
    expect(vi.mocked(client.taskHistory).mock.calls[0][2]?.aborted).toBe(true);
    expect(vi.mocked(client.taskHistoryEvents).mock.calls[0][3]?.aborted).toBe(true);
    expect(readProgress).toHaveBeenCalledTimes(denied === 'rounds' ? 1 : 2);
    readProgress.mockResolvedValue(current);
    vi.mocked(client.taskHistory).mockResolvedValue(directory);
    vi.mocked(client.taskHistoryEvents).mockImplementation(async (_taskRef, number) => events(number));
    await click('刷新任务状态');
    expect(host.textContent).toContain('第1轮私有回答');
    expect(host.textContent).toContain('第2轮私有回答');
    expect(host.textContent).not.toContain(missing.message);
  } finally { await act(async () => root.unmount()); }
});

it.each([
  { browsing: '尚未续页', latest: 52, cursors: [2] },
  { browsing: '已读完更早轮次', latest: 52, cursors: [2] },
  { browsing: '尚未续页', latest: 102, cursors: [53, 2] },
  { browsing: '已读完更早轮次', latest: 102, cursors: [2, 53] }
])('轮次首页更新到 $latest 轮，在 $browsing 时补齐未读页且不重复轮次', async ({ browsing, latest, cursors }) => {
  const { client, read, host, root, click } = setup();
  let currentRound = 51;
  const history = vi.mocked(client.taskHistory).mockImplementation(async (_ref, before) => {
    const available = Array.from({ length: currentRound }, (_, index) => currentRound - index)
      .filter(number => before === undefined || number < before);
    const items = available.slice(0, 50).map(number => ({ round_number: number, state: 'completed' as const,
      started_at: '2026-10-08T02:00:00Z', updated_at: '2026-10-08T02:01:00Z',
      deadline_at: '2026-10-08T03:00:00Z', timeout_seconds: 3600,
      limits: { model_calls: 96, tool_calls: 192 }, usage: {} }));
    return { task_ref: 'task_one', current_round: currentRound, revision: currentRound,
      total_usage: null, items, next_before_round: available.length > 50 ? items.at(-1)!.round_number : null };
  });
  read.mockImplementation(async () => summary({ round_number: currentRound, revision: currentRound }));
  try {
    await act(async () => root.render(<TaskPage client={client} visible taskRef="task_one" onSelect={vi.fn()} />));
    if (browsing === '已读完更早轮次') await click('加载更早轮次');
    currentRound = latest;
    await click('刷新任务状态');
    if (latest === 102) await click('加载更早轮次');
    if (browsing === '尚未续页') await click('加载更早轮次');
    const numbers = [...host.querySelectorAll<HTMLOptionElement>('[aria-label="查看轮次"] option')]
      .filter(option => option.value).map(option => Number(option.value));
    expect(numbers).toEqual(Array.from({ length: latest }, (_, index) => latest - index));
    expect(history.mock.calls.filter(call => call[1] !== undefined).map(call => call[1])).toEqual(cursors);
    expect(host.textContent).not.toContain('加载更早轮次');
  } finally { await act(async () => root.unmount()); }
});

it.each([
  ['repeated_invalid_output', '回答核验未通过，自动修正未成功'],
  ['repeated_tool_unavailable', '重复调用仍未取得可用结果，请确认依赖恢复后再继续'],
  ['knowledge_version_unavailable', '知识空间没有已启用版本，请联系管理员发布启用后再继续'],
  ['knowledge_resource_saturated', '知识查询繁忙，请稍后继续'],
  ['knowledge_query_timeout', '本次知识读取超时，可稍后继续'],
  ['knowledge_integrity_failed', '知识资料一致性核验未通过，请检查资料状态']
])('%s 技术暂停保留历史轮选择，只有明确操作才继续', async (reason, message) => {
  const { client, readProgress, readRound, host, root, click } = setup();
  const control = vi.spyOn(client, 'controlTask');
  readProgress.mockResolvedValue(progress(summary({ round_number: 2, revision: 9,
    state: 'waiting_input', reason_code: reason })));
  const limits = { model_calls: 96, tool_calls: 192 };
  vi.mocked(client.taskHistory).mockResolvedValue({ task_ref: 'task_one', current_round: 2, revision: 9,
    total_usage: null, items: [2, 1].map(number => ({ round_number: number, state: 'waiting_input',
      started_at: '2026-10-08T02:00:00Z', updated_at: '2026-10-08T02:01:00Z',
      deadline_at: '2026-10-08T03:00:00Z', timeout_seconds: 3600, limits, usage: {}, reason_code: reason })) });
  readRound.mockImplementation(async (_ref, number) => round({ round_number: number, revision: 9,
    is_current: number === 2, state: 'waiting_input', reason_code: reason,
    result: { ...result, state: 'waiting_input', outputs: [] } }));
  vi.mocked(client.taskHistoryEvents).mockImplementation(async (_ref, number) => ({
    task_ref: 'task_one', round_number: number, revision: 9, items: [{
      sequence: 3, round_number: number, kind: 'validation', state: 'completed',
      created_at: '2026-10-08T02:00:00Z', reason_code: reason
    }] }));
  const selectRound = (taskRef: string, roundNumber?: number) => root.render(<TaskPage client={client}
    visible taskRef={taskRef} roundNumber={roundNumber} onSelect={selectRound} />);
  try {
    await act(async () => selectRound('task_one'));
    expect(host.querySelector('.task-progress')?.textContent).toBe(`第 2 轮 · 执行已暂停：${message}`);
    await selectTaskView(host, '用量与配置');
    const roundUsage = host.querySelector('[aria-label="本轮预算与消耗"]')!;
    expect(roundUsage.textContent).toContain('第 2 轮用量');
    expect(roundUsage.textContent).not.toContain(message);
    expect(host.querySelector('[aria-label="跨轮累计"]')?.textContent).toContain('跨轮累计计量未采集');
    await selectTaskView(host, '执行记录');
    expect(host.querySelector('.task-run-log ol li')?.textContent).toContain(message);
    expect(host.textContent).not.toContain('等待补充信息');
    expect(host.querySelector('textarea')).toBeNull();
    expect([...host.querySelectorAll('button')].some(button => button.textContent === '重试此任务')).toBe(true);
    const select = host.querySelector<HTMLSelectElement>('select')!;
    await act(async () => { select.value = '1'; select.dispatchEvent(new Event('change', { bubbles: true })); });
    await click('刷新任务状态');
    expect(host.querySelector<HTMLSelectElement>('select')?.value).toBe('1');
    expect(host.textContent).toContain('正在查看历史轮次');
    await selectTaskView(host, '执行记录');
    expect(host.querySelector('.task-run-log ol li')?.textContent).toContain(message);
    expect([...host.querySelectorAll('button')].some(button => ['重试此任务', '停止任务', '结束此任务'].includes(button.textContent ?? ''))).toBe(false);
    expect(readRound.mock.calls.at(-1)?.[1]).toBe(1);
    expect(control).not.toHaveBeenCalled();
  } finally { await act(async () => root.unmount()); }
});

it.each(['permission', 'reference_missing', 'deleted'] as const)('历史轮续核遇到 %s 时撤下正文，并按安全进度核对归属', async failure => {
  vi.useFakeTimers();
  const { client, readProgress, readRound, host, root, click } = setup();
  vi.stubGlobal('IntersectionObserver', undefined);
  readProgress.mockResolvedValue(progress(summary({ round_number: 2, revision: 5 })));
  const oldRound = round({ is_current: false, result: { ...result, outputs: [{ kind: 'message' as const, output_ref: 'out_answer', markdown: '第一轮已授权回答' }] } });
  readRound.mockResolvedValue(oldRound);
  const reason = failure === 'permission'
    ? new BusinessWorkbenchApiError('来源授权已经失效', 'PERMISSION_DENIED', '', 403)
    : new BusinessWorkbenchApiError(failure === 'deleted' ? '原会话删除后任务已不存在' : '引用原件已不存在', 'TASK_NOT_FOUND', '', 404);
  vi.mocked(client.taskHistoryEvents).mockResolvedValue({ task_ref: 'task_one', round_number: 1,
    revision: 5, items: [{ sequence: 1, round_number: 1, kind: 'tool', state: 'completed',
      activity: 'attachment.read', tool_ref: 'attachment.read', result_status: 'success', created_at: '2026-10-08T02:00:00Z',
      attachment_number: 2, attachment_filename: '已选资料.docx' }] });
  try {
    await act(async () => root.render(<TaskMessage client={client} taskRef="task_one" roundNumber={1} visible onOpen={vi.fn()} />));
    expect(host.textContent).toContain('第一轮已授权回答');
    await act(async () => {
      toggleActivities(host);
    });
    expect(host.textContent).toContain('读取会话附件 已完成');
    expect(host.textContent).toContain('本轮附件 2 · 已选资料.docx');
    if (failure === 'deleted') readProgress.mockRejectedValue(reason);
    readRound.mockRejectedValueOnce(reason);
    await act(async () => { await vi.advanceTimersByTimeAsync(TASK_RESULT_DISPLAY_MS); });
    expect(readProgress).toHaveBeenCalledTimes(failure === 'permission' ? 1 : 2);
    expect(readRound).toHaveBeenCalledTimes(2);
    expect(host.textContent).not.toContain('第一轮已授权回答');
    expect(host.textContent).toContain(reason.message);
    if (failure !== 'deleted') {
      expect(host.textContent).toContain('读取会话附件 已完成');
      expect(host.textContent).toContain('本轮附件 2 · 已选资料.docx');
    } else {
      expect(host.querySelector('[aria-label="处理过程"]')).toBeNull();
      expect(host.textContent).not.toContain('已选资料.docx');
    }
    await act(async () => { await vi.advanceTimersByTimeAsync(TASK_RESULT_DISPLAY_MS); });
    expect(readRound).toHaveBeenCalledTimes(2);
    if (failure !== 'deleted') {
      await click('刷新任务结果');
      expect(readRound).toHaveBeenCalledTimes(3);
      expect(host.textContent).toContain('第一轮已授权回答');
    } else {
      await broadcast('lyraflock-workbench-task-list', { kind: 'conversation_deleted', account: null,
        conversationId: 'conversation_one' });
      expect(readRound).toHaveBeenCalledTimes(2);
      expect(host.textContent).not.toContain('第一轮已授权回答');
    }
    expect(readProgress).toHaveBeenCalledTimes(failure === 'permission' ? 2 : 3);
  } finally { await act(async () => root.unmount()); }
});

it('完成卡片在视口自动显示自然回答和原引用，隐藏即清除并拒绝迟到正文', async () => {
  const { client, readProgress, readRound, host, root } = setup();
  let intersect!: (entries: { isIntersecting: boolean }[]) => void;
  vi.stubGlobal('IntersectionObserver', class {
    constructor(callback: typeof intersect) { intersect = callback; }
    observe() {} disconnect() {}
  });
  const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
  const open = vi.fn();
  try {
    await act(async () => root.render(<TaskMessage client={client} taskRef="task_one" roundNumber={1} visible onOpen={open} />));
    expect(readRound).not.toHaveBeenCalled();
    expect(readProgress).not.toHaveBeenCalled();
    await act(async () => intersect([{ isIntersecting: true }]));
    expect(host.textContent).toContain('预算为120万元');
    expect(host.textContent).toContain('项目预算为120万元');
    expect(readProgress).toHaveBeenCalledWith('task_one', expect.any(AbortSignal), false);
    expect(readRound).toHaveBeenCalledWith('task_one', 1, expect.any(AbortSignal));
    for (let i = 0; i < 3; i++) await act(async () => { intersect([{ isIntersecting: false }]); intersect([{ isIntersecting: true }]); });
    expect(readRound).toHaveBeenCalledOnce(); expect(readProgress).toHaveBeenCalledOnce();
    expect(host.textContent).toContain('预算为120万元');
    await act(async () => { hidden.mockReturnValue(true); document.dispatchEvent(new Event('visibilitychange')); });
    expect(host.textContent).not.toContain('预算为120万元');
    let resolveLate!: (value: TaskRound) => void;
    readRound.mockImplementationOnce(() => new Promise(resolve => { resolveLate = resolve; }));
    await act(async () => { hidden.mockReturnValue(false); document.dispatchEvent(new Event('visibilitychange')); });
    const signal = readRound.mock.calls.at(-1)![2];
    await act(async () => intersect([{ isIntersecting: false }]));
    expect(signal?.aborted).toBe(false);
    await act(async () => { hidden.mockReturnValue(true); document.dispatchEvent(new Event('visibilitychange')); });
    expect(signal?.aborted).toBe(true);
    await act(async () => resolveLate(round({ result: { ...result, outputs: [{ kind: 'message' as const, output_ref: 'out_answer', markdown: '已过期的迟到正文' }] } })));
    expect(host.textContent).not.toContain('已过期的迟到正文');
  } finally { await act(async () => root.unmount()); }
});

it.each(['failed', 'completed'] as const)('协作分支 %s 的历史消息只从协作图决定重算，保留交付缺项', async state => {
  const { client, readProgress, readRound, host, root } = setup();
  vi.stubGlobal('IntersectionObserver', undefined);
  const current = summary({ state, reason_code: state === 'failed' ? 'tool_result_unknown' : null });
  readProgress.mockResolvedValue(progress(current, { parallel: true,
    branch: { group_ref: 'group_' + 'c'.repeat(32), key: 'notice', attempt: 2, omissions: ['步骤 1 · 校对'] } }));
  readRound.mockResolvedValue(currentRound(current));
  try {
    await act(async () => root.render(<TaskMessage client={client} taskRef="task_one" roundNumber={current.round_number}
      visible onOpen={vi.fn()} onAgain={vi.fn()} />));
    expect(host.textContent).toContain('步骤 1 · 校对');
    expect(host.textContent).toContain('查看任务详情');
    expect(host.textContent).not.toContain('编辑后重新发送');
    expect(host.textContent).not.toContain('重试此任务');
  } finally { await act(async () => root.unmount()); }
});

it('原消息重试跨刷新和授权失败保留同一身份，固定回执结清后编辑后重新发送只交出原目标', async () => {
  const { client, readProgress, readRound, host, root, click } = setup();
  vi.stubGlobal('IntersectionObserver', undefined);
  let current = summary({ state: 'waiting_input', revision: 7, round_number: 2,
    reason_code: 'repeated_invalid_output', mcp: { plugin_ids: ['data_one'] } });
  readProgress.mockImplementation(async () => progress(current, { latest_message_id: 'assistant_original' }));
  readRound.mockImplementation(async () => currentRound(current));
  let rejectFirst!: (reason: unknown) => void;
  const control = vi.spyOn(client, 'controlTask').mockImplementationOnce(() => new Promise((_resolve, reject) => {
    rejectFirst = reject;
  })).mockRejectedValueOnce(new BusinessWorkbenchApiError('当前权限无法核实', 'PERMISSION_DENIED', '', 403))
    .mockImplementationOnce(async () => {
      current = summary({ revision: 12, round_number: 3, mcp: { plugin_ids: ['data_one'] } });
      return { task_ref: 'task_one', previous_round_number: 2, accepted_round_number: 3, accepted_revision: 8 };
    });
  const again = vi.fn(), send = vi.spyOn(client, 'sendMessage');
  let mounted = root;
  const render = () => act(async () => mounted.render(<TaskMessage client={client} taskRef="task_one" roundNumber={2}
    messageId="assistant_original" visible onOpen={vi.fn()} onAgain={again} />));
  try {
    vi.spyOn(Storage.prototype, 'setItem').mockImplementationOnce(() => { throw new Error('存储不可用'); });
    await render(); await click('重试此任务');
    expect(control).not.toHaveBeenCalled(); expect(host.textContent).toContain('本次尚未发送');
    await click('重试此任务'); await click('核对原重试');
    expect(control).toHaveBeenCalledTimes(1);
    await act(async () => rejectFirst(new Error('回包丢失')));
    const original = control.mock.calls[0][2];
    expect(original).toEqual({ expected_revision: 7, round_number: 2,
      idempotency_key_ref: expect.stringMatching(/^idem_business_workbench_[0-9a-f]{32}$/) });
    await act(async () => mounted.unmount()); mounted = createRoot(host); await render();
    await click('核对原重试');
    expect(control.mock.calls[1][2]).toEqual(original);
    expect(host.textContent).toContain('原重试请求已保留'); expect(sessionStorage.length).toBe(1);
    sessionStorage.clear(); // 其他视图结清保存记录，本页尚未收到原回执。
    await click('核对原重试');
    expect(control.mock.calls[2][2]).toEqual(original); expect(sessionStorage.length).toBe(0);
    expect(host.textContent).toContain('预算为120万元');
    await click('编辑后重新发送');
    expect(again).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ task_ref: 'task_one',
      conversation_id: 'conversation_one', goal: '核对资料中的预算', mcp: { plugin_ids: ['data_one'] } }));
    expect(send).not.toHaveBeenCalled(); expect(control).toHaveBeenCalledTimes(3);
  } finally { await act(async () => mounted.unmount()); }
});

it.each([1, undefined])('详情从轮次 %s 重试，按受理回执进入新轮并保留选轮方式', async selected => {
  const { client, readProgress, readRound, host, root, click } = setup();
  let current = summary({ state: 'waiting_input', reason_code: 'model_response_invalid' });
  readProgress.mockImplementation(async () => progress(current));
  readRound.mockImplementation(async () => currentRound(current));
  const control = vi.spyOn(client, 'controlTask').mockRejectedValueOnce(new Error('回执未收到'))
    .mockImplementationOnce(async () => {
      current = summary({ revision: 5, round_number: 2 });
      return { task_ref: current.task_ref, previous_round_number: 1, accepted_round_number: 2, accepted_revision: 5 };
    });
  const select = vi.fn((taskRef: string, number?: number) => {
    root.render(<TaskPage client={client} visible taskRef={taskRef} roundNumber={number} onSelect={select} />);
  });
  try {
    await act(async () => select(current.task_ref, selected));
    select.mockClear();
    await click('重试此任务');
    expect(select).not.toHaveBeenCalled();
    await click('核对原重试');
    expect(control.mock.calls[1][2]).toEqual(control.mock.calls[0][2]);
    if (selected === undefined) expect(select).not.toHaveBeenCalled();
    else expect(select).toHaveBeenCalledExactlyOnceWith(current.task_ref, 2);
    expect(host.querySelector('.task-detail .task-progress')?.textContent).toBe('第 2 轮 · 已完成');
    expect(host.querySelector('.task-detail [aria-label="任务结果"]')?.textContent).toContain('预算为120万元。');
  } finally { await act(async () => root.unmount()); }
});

it('原重试被明确确认未受理后按当前修订重试，旧键不会锁住新的有效操作', async () => {
  const { client, readProgress, readRound, host, root, click } = setup();
  vi.stubGlobal('IntersectionObserver', undefined);
  let current = summary({ state: 'waiting_input', revision: 7, round_number: 2,
    reason_code: 'repeated_invalid_output' });
  readProgress.mockImplementation(async () => progress(current, { latest_message_id: 'assistant_original' }));
  readRound.mockImplementation(async () => currentRound(current));
  const control = vi.spyOn(client, 'controlTask').mockImplementationOnce(async () => {
    current = { ...current, revision: 8 };
    throw new BusinessWorkbenchApiError('任务状态已变化', 'TASK_CONFLICT', '', 409, {}, 'not_written');
  }).mockResolvedValueOnce({ task_ref: 'task_one', previous_round_number: 2,
    accepted_round_number: 3, accepted_revision: 9 });
  try {
    await act(async () => root.render(<TaskMessage client={client} taskRef="task_one" roundNumber={2}
      messageId="assistant_original" visible onOpen={vi.fn()} />));
    await click('重试此任务');
    expect(sessionStorage.length).toBe(0);
    expect(host.textContent).not.toContain('核对原重试');
    await click('重试此任务');
    expect(control.mock.calls[0][2]).toMatchObject({ expected_revision: 7, round_number: 2 });
    expect(control.mock.calls[1][2]).toMatchObject({ expected_revision: 8, round_number: 2 });
    expect(control.mock.calls[1][2]).not.toEqual(control.mock.calls[0][2]);
    expect(sessionStorage.length).toBe(0);
  } finally { await act(async () => root.unmount()); }
});

it('被后续问题取代的原卡保留结束时间、暂停原因、阶段报告和只读追问', async () => {
  const { client, read, readRound, host, root } = setup();
  vi.stubGlobal('IntersectionObserver', undefined);
  const ended = summary({ state: 'cancelled', reason_code: 'task_superseded', question: '请确认统计年份',
    question_step_ref: 'year', question_options: [{ option_id: 'year_2026', label: '2026 年' }],
    control_decision: { kind: 'task_superseded', at: '2026-11-30T06:30:00Z', round_number: 1,
      previous_reason_code: 'repeated_invalid_output', successor_task_ref: 'task_two' } });
  read.mockResolvedValue(ended);
  readRound.mockResolvedValue({ ...currentRound(ended), result: { ...result, state: 'cancelled', outputs: [
    { kind: 'document', output_ref: 'stage_report', title: '核对记录', markdown: '预算为120万元。' }] } });
  try {
    await act(async () => root.render(<TaskMessage client={client} taskRef="task_one" roundNumber={1}
      visible onOpen={vi.fn()} />));
    expect(host.textContent).toContain('已被后续问题取代');
    expect(host.textContent).toContain('结束于 2026/11/30 14:30:00（上海时间）');
    expect(host.textContent).toContain('结束前：回答核验未通过，自动修正未成功');
    expect(host.textContent).toContain('阶段稿'); expect(host.textContent).toContain('预算为120万元');
    expect(host.textContent).toContain('请确认统计年份'); expect(host.textContent).toContain('2026 年');
    expect(host.querySelector('textarea')).toBeNull();
    expect(host.textContent).not.toContain('稍后回答'); expect(host.textContent).not.toContain('重试此任务');
  } finally { await act(async () => root.unmount()); }
});

it('归属不明的暂停保留原目标，前往对话显式选择而不提供普通重试', async () => {
  const { client, read, host, root, click } = setup();
  vi.stubGlobal('IntersectionObserver', undefined);
  const paused = summary({ state: 'waiting_input', reason_code: 'task_foreground_unresolved' });
  read.mockResolvedValue(paused);
  const selected = vi.fn(), control = vi.spyOn(client, 'controlTask');
  try {
    await act(async () => root.render(<>
      <TaskMessage client={client} taskRef="task_one" roundNumber={1} visible onOpen={vi.fn()} />
      <ConversationTaskNotices client={client} conversationId="conversation_one" control={{ unresolved_tasks: [
        { ...paused, mcp: paused.mcp ?? undefined, actions: [] }
      ] }} messages={[]} visible retryRequested={false}
        onSelectHistory={selected} onChanged={vi.fn()} onAccepted={vi.fn()} />
    </>));
    expect(host.textContent).toContain('历史任务的受理顺序尚待核对，请在对话中选择目标');
    expect(host.textContent).toContain('结束此任务');
    expect(host.textContent).not.toContain('重试此任务');
    await click(`选择目标：${paused.goal}`);
    expect(selected).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ task_ref: paused.task_ref }));
    expect(control).not.toHaveBeenCalled();
  } finally { await act(async () => root.unmount()); }
});

it('会话提示与原卡共享进度，普通修订不刷新会话且补充入口使用最新修订', async () => {
  vi.useFakeTimers();
  const { client, read, readProgress, host, root } = setup();
  vi.stubGlobal('IntersectionObserver', undefined);
  vi.spyOn(client, 'taskAnswerStream').mockImplementation(() => new Promise(() => {}));
  let current = summary({ state: 'running', revision: 4 });
  read.mockImplementation(async () => current);
  const changed = vi.fn();
  const control = vi.spyOn(client, 'controlTask').mockRejectedValue(new Error('连接中断'));
  const initial = { ...current, actions: ['stop'] as const };
  try {
    await act(async () => root.render(<>
      <TaskMessage client={client} taskRef="task_one" roundNumber={1} visible onOpen={vi.fn()} />
      <ConversationTaskNotices client={client} conversationId="conversation_one" control={{ current_task: {
        ...initial, mcp: initial.mcp ?? undefined, actions: [...initial.actions] } }} messages={[]} visible retryRequested={false}
        onSelectHistory={vi.fn()} onChanged={changed} onAccepted={vi.fn()} />
    </>));
    expect(readProgress).toHaveBeenCalledTimes(1);
    current = { ...current, revision: 5 };
    await act(async () => vi.advanceTimersByTimeAsync(5000));
    expect(readProgress).toHaveBeenCalledTimes(2); expect(changed).not.toHaveBeenCalled();
    current = { ...current, revision: 6, state: 'waiting_input', reason_code: 'repeated_invalid_output' };
    await act(async () => vi.advanceTimersByTimeAsync(5000));
    expect(readProgress).toHaveBeenCalledTimes(3); expect(changed).toHaveBeenCalledTimes(1);
    const bar = host.querySelector('.conversation-task-notices')!;
    await act(async () => [...bar.querySelectorAll('button')].find(button => button.textContent === '结束此任务')!.click());
    expect(control).toHaveBeenCalledExactlyOnceWith('task_one', 'cancel', { expected_revision: 6 }, expect.any(AbortSignal));
    expect(changed).toHaveBeenCalledTimes(1);
    read.mockRejectedValue(new BusinessWorkbenchApiError('当前权限无法核实', 'PERMISSION_DENIED', '', 403));
    const channel = new BroadcastChannel('lyraflock-workbench-task-list');
    await act(async () => channel.postMessage({ kind: 'tasks_changed', account: client.sessionAccount,
      conversationId: 'conversation_one', taskRef: 'task_one' }));
    channel.close();
    expect(bar.textContent).toContain('当前权限无法核实');
    expect(bar.textContent).not.toContain(current.goal); expect(bar.querySelector('.task-controls')).toBeNull();
  } finally { await act(async () => root.unmount()); }
});

it.each([undefined, 1])('安全进度报告撤权后不读取或保留所选 %s 轮正文', async selected => {
  const { client, read, readRound, host, root } = setup();
  read.mockResolvedValue(summary({ state: 'revoked', revision: 5, round_number: 2 }));
  try {
    await act(async () => root.render(<TaskPage client={client} visible taskRef="task_one" roundNumber={selected} onSelect={vi.fn()} />));
    expect(host.querySelector('[aria-label="任务详情"]')?.textContent).toContain('授权已撤销');
    expectClearedResult(host);
    expect(readRound).not.toHaveBeenCalled();
  } finally { await act(async () => root.unmount()); }
});

it('当前安全进度撤销立即清除历史正文和目录状态，历史迟到响应不能恢复', async () => {
  const { client, readProgress, readRound, host, root } = setup();
  readProgress.mockResolvedValue(progress(summary({ round_number: 2, revision: 9 })));
  const oldRound = round({ is_current: false, state: 'waiting_input', reason_code: 'user_input',
    question: '历史待答问题', question_step_ref: 'old_question', result: { ...result, state: 'waiting_input' } });
  readRound.mockResolvedValue(oldRound);
  vi.mocked(client.taskHistory).mockResolvedValue({ task_ref: 'task_one', current_round: 2, revision: 9,
    total_usage: null, items: [{ round_number: 1, state: 'waiting_input', reason_code: 'user_input',
      started_at: '2026-10-08T02:00:00Z', updated_at: '2026-10-08T02:01:00Z',
      deadline_at: '2026-10-08T03:00:00Z', timeout_seconds: 3600,
      limits: { model_calls: 96, tool_calls: 192 }, usage: {} }] });
  try {
    await act(async () => root.render(<TaskPage client={client} visible taskRef="task_one" roundNumber={1} onSelect={vi.fn()} />));
    expect(host.textContent).toContain('预算为120万元');
    expect(host.textContent).toContain('历史待答问题');
    let finish!: (value: TaskRound) => void;
    readRound.mockImplementation(() => new Promise(resolve => { finish = resolve; }));
    vi.mocked(client.taskHistory).mockImplementation(() => new Promise(() => {}));
    readProgress.mockResolvedValue(progress(summary({ state: 'revoked', reason_code: 'authorization_revoked',
      round_number: 2, revision: 10 })));
    await broadcast('lyraflock-workbench-task-list', { kind: 'tasks_changed', account: null, taskRef: 'task_one' });
    const detail = host.querySelector('.task-detail')!;
    expect(detail.textContent).toContain('授权已撤销');
    expect(detail.textContent).not.toContain('等待补充信息');
    expect(detail.textContent).not.toContain('历史待答问题');
    expectClearedResult(detail);
    await act(async () => finish(oldRound));
    expect(detail.textContent).toContain('授权已撤销');
    expect(detail.textContent).not.toContain('预算为120万元');
    expect(readRound).toHaveBeenCalledTimes(2);
  } finally { await act(async () => root.unmount()); }
});

it('完成页收到真实资料变更广播立即清正文，撤权采用后拒绝先前重读的迟到结果', async () => {
  const { client, read, readRound, host, root } = setup();
  try {
    await act(async () => root.render(<TaskPage client={client} visible taskRef="task_one" onSelect={vi.fn()} />));
    expect(host.textContent).toContain('预算为120万元');
    let resolveLate!: (value: TaskRound) => void;
    readRound.mockImplementationOnce(() => new Promise(resolve => { resolveLate = resolve; }));
    await broadcast('lyraflock-workbench-data', 'access_changed');
    expectClearedResult(host);
    const signal = readRound.mock.calls.at(-1)![2];
    read.mockResolvedValue(summary({ state: 'revoked', revision: 5 }));
    await broadcast('lyraflock-workbench-data', 'access_changed');
    expect(signal?.aborted).toBe(true);
    expect(host.querySelector('[aria-label="任务详情"]')?.textContent).toContain('授权已撤销');
    await act(async () => resolveLate(round({ result: { ...result, outputs: [{ kind: 'message' as const, output_ref: 'out_answer', markdown: '撤权前的迟到正文' }] } })));
    expect(host.textContent).not.toContain('撤权前的迟到正文');
    expect(host.textContent).not.toContain('预算为120万元');
    expectClearedResult(host);
  } finally { await act(async () => root.unmount()); }
});

it('账户广播清除完成内容并停止旧订阅，后续广播和迟到响应不能恢复正文', async () => {
  const { client, read, readRound, host, root } = setup();
  read.mockResolvedValue(summary({ model_profile: modelProfile }));
  try {
    await act(async () => root.render(<TaskPage client={client} visible taskRef="task_one" onSelect={vi.fn()} />));
    expect(host.textContent).toContain('预算为120万元');
    await selectTaskView(host, '用量与配置');
    expect(host.textContent).toContain('本任务模型配置');
    let resolveLate!: (value: TaskRound) => void;
    readRound.mockImplementationOnce(() => new Promise(resolve => { resolveLate = resolve; }));
    await broadcast('lyraflock-workbench-data', 'access_changed');
    const signal = readRound.mock.calls.at(-1)![2];
    await broadcast('lyraflock-workbench-account', 'logout');
    expect(signal?.aborted).toBe(true);
    const count = read.mock.calls.length;
    await act(async () => resolveLate(round()));
    await broadcast('lyraflock-workbench-data', 'access_changed');
    await act(async () => document.dispatchEvent(new Event('visibilitychange')));
    expect(read.mock.calls).toHaveLength(count);
    expectClearedResult(host);
    expect(host.textContent).not.toContain('预算为120万元');
    expect(host.textContent).not.toContain('本任务模型配置');
  } finally { await act(async () => root.unmount()); }
});

it('完成卡片正文到期后授权失败清除回答和业务卡片，并允许显式重试', async () => {
  vi.useFakeTimers();
  const { client, readProgress, readRound, host, root, click } = setup();
  vi.stubGlobal('IntersectionObserver', undefined);
  readRound.mockResolvedValue(round({ result: { ...result, cards: [{ card_ref: 'recognition_result', title: '识别结果',
    text: '已提取合同信息', rows: [{ 合同: '项目A', 金额: 120 }], actions: [] }] } }));
  try {
    await act(async () => root.render(<TaskMessage client={client} taskRef="task_one" roundNumber={1} visible onOpen={vi.fn()} />));
    await act(async () => vi.advanceTimersByTime(TASK_RESULT_REFRESH_MS - 1));
    expect(host.textContent).toContain('预算为120万元');
    expect(host.querySelector('table')).not.toBeNull();
    readRound.mockRejectedValueOnce(new BusinessWorkbenchApiError('来源授权已经失效', 'PERMISSION_DENIED', '', 403));
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(readRound).toHaveBeenCalledTimes(2);
    expect(host.textContent).toContain('来源授权已经失效');
    expect(host.textContent).not.toContain('预算为120万元');
    expect(host.textContent).not.toContain('项目预算为120万元');
    expect(host.querySelector('table')).toBeNull();
    readProgress.mockResolvedValue(progress(summary({ state: 'revoked', revision: 5 })));
    await click('刷新任务结果');
    expect(readRound).toHaveBeenCalledTimes(2);
    expect(readProgress).toHaveBeenCalledTimes(2);
    expect(host.textContent).toContain('授权已撤销');
    expect(host.textContent).not.toContain('来源授权已经失效');
    expectClearedResult(host);
  } finally { await act(async () => root.unmount()); }
});

it('同文件多片段引用按正文编号定位，重复引用同片段且不影响其他回答', async () => {
  const { client, readRound, host, root } = setup();
  readRound.mockResolvedValue(round({ result: { ...result,
    outputs: [{ kind: 'message' as const, output_ref: 'out_answer', markdown: '- 演示标记[^1]\n- 归属人[^2]\n- 可见范围[^2]\n- 说明[^3]' }],
    output_evidence: { out_answer: { citation_numbers: [1, 2, 3], limitation_indexes: [] } },
    citations: ['标记原文', '归属人与可见范围原文', '说明原文'].map((quote, index) => ({
      ...result.citations![0], citation_id: `read:${index + 1}`, quote, source_label: '同一份资料.docx',
      locator: JSON.stringify({ locator_kind: 'canonical_node', node_ordinal: index + 2 })
    }))
  } }));
  const unrelated = document.createElement('div');
  unrelated.innerHTML = '<details><li data-citation="2" tabindex="-1">其他回答</li></details>';
  document.body.prepend(unrelated);
  try {
    await act(async () => root.render(<TaskPage client={client} visible taskRef="task_one" onSelect={vi.fn()} />));
    const links = [...host.querySelectorAll<HTMLAnchorElement>('.markdown-body sup a')];
    expect(links.map(link => link.textContent)).toEqual(['[1]', '[2]', '[2]', '[3]']);
    expect(host.querySelector('.citation-summary-name')?.textContent).toBe('同一份资料.docx');
    expect(host.querySelector('.citation-summary-count')?.textContent).toBe('本回答引用 3 个片段');
    for (const [index, target] of [1, 2, 2, 3].entries()) {
      host.querySelector<HTMLDetailsElement>('.citation-list')!.open = false;
      await act(async () => links[index].click());
      expect(document.activeElement).toBe(host.querySelector(`[data-citation="${target}"]`));
      expect(host.querySelector<HTMLDetailsElement>('.citation-list')!.open).toBe(true);
      expect(unrelated.querySelector('details')!.open).toBe(false);
      if (index === 2) {
        await act(async () => [...host.querySelectorAll<HTMLButtonElement>('button')]
          .find(button => button.textContent === '关闭引用核对')!.click());
        expect(document.activeElement).toBe(links[index]);
      }
    }
  } finally { await act(async () => root.unmount()); }
});

it('真实业务卡片保留表格，引用以原资料名称展示并深链到原空间版本', async () => {
  const { client, read, readRound, host, root, click } = setup();
  mockDialogMethods();
  readRound.mockResolvedValue(round({ result: { ...result,
    citations: [{ ...result.citations![0], source_label: '项目预算说明.xlsx', space_ref: 'original_space',
      locator: JSON.stringify({ locator_kind: 'canonical_node', node_ordinal: 2,
        node_path: ['document', 'table-000002'], byte_range: { start_byte: '0', end_byte_exclusive: '18' } }) }],
    cards: [{ card_ref: 'recognition_result', title: '识别结果', text: '已提取合同信息',
      rows: [{ 合同: '项目A', 金额: 120 }], actions: [] }]
  } }));
  const preview = vi.spyOn(client, 'sourcePreview').mockRejectedValue(
    new BusinessWorkbenchApiError('当前资料无访问权限', 'PERMISSION_DENIED', '', 403));
  const files = vi.spyOn(client, 'sourceFiles').mockResolvedValue({ source_version_ref: 'version_one', items: [],
    access_revision: 'revision', checked_at: new Date().toISOString(), expires_at: new Date(Date.now() + 60_000).toISOString(),
    content_binding_digest: 'permission' });
  try {
    await act(async () => root.render(<TaskPage client={client} visible taskRef="task_one" onSelect={vi.fn()} />));
    expect(host.querySelector('table')?.textContent).toContain('项目A120');
    expect(host.textContent).toContain('项目预算说明.xlsx');
    expect(host.textContent).toContain('第 2 个内容片段');
    expect(host.textContent).not.toContain('sha256:');
    expect(host.textContent).not.toContain('node_path');
    expect(host.textContent).not.toContain('source_one');
    expect(host.textContent).not.toContain('version_one');
    expect(files).not.toHaveBeenCalled();
    await act(async () => host.querySelector<HTMLButtonElement>('[data-citation-open]')!.click());
    expect(files).toHaveBeenCalledWith('original_space', 'version_one', expect.any(AbortSignal));
    expect(host.querySelector('.attachment-preview h2')?.textContent).toBe('引用来源 · 项目预算说明.xlsx');
    const previewLink = host.querySelector<HTMLAnchorElement>('.attachment-preview a[href^="#/preview?"]')!;
    const target = new URLSearchParams(previewLink.hash.split('?')[1]);
    expect(target.get('space_ref')).toBe('original_space');
    expect(target.get('source_version_ref')).toBe('version_one');
    expect(preview).not.toHaveBeenCalled();
    read.mockResolvedValue(summary({ state: 'revoked', revision: 5 }));
    await click('刷新任务状态');
    expect(host.querySelector('table')).toBeNull();
    expect(host.textContent).not.toContain('项目预算说明.xlsx');
    expect(host.querySelector('.attachment-preview')).toBeNull();
    expect(host.querySelector('[aria-label="资料正文预览"]')).toBeNull();
  } finally { await act(async () => root.unmount()); }
});

it.each(['', '2026年'])('已聚焦的补答编辑器在静默续验保留节点、焦点和草稿（%s）', async answer => {
  vi.useFakeTimers();
  const { client, read, readRound, readSubmission, host, root } = setup();
  const waiting = summary({ state: 'waiting_input', revision: 7, round_number: 3,
    question: '请确认需要核对的年份', question_step_ref: 'question_year' });
  read.mockResolvedValue(waiting);
  const send = vi.spyOn(client, 'sendMessage');
  let finish!: (value: TaskRound) => void;
  try {
    await act(async () => root.render(<TaskPage client={client} visible taskRef="task_one" onSelect={vi.fn()} />));
    const input = host.querySelector<HTMLTextAreaElement>('textarea')!;
    await act(async () => input.focus());
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(input, answer);
      input.dispatchEvent(new Event('input', { bubbles: true }));
      input.setSelectionRange(Math.min(1, answer.length), Math.min(3, answer.length));
    });
    readRound.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
    await act(async () => { await vi.advanceTimersByTimeAsync(TASK_RESULT_REFRESH_MS); });
    expect(host.querySelectorAll('textarea')).toHaveLength(1);
    expect(host.querySelector('textarea')).toBe(input);
    expect(document.activeElement).toBe(input);
    expect(input.value).toBe(answer); expect(input.readOnly).toBe(false); expect(input.disabled).toBe(false);
    expect(host.textContent).toContain(waiting.question);
    expect([...host.querySelectorAll<HTMLButtonElement>('button')]
      .find(button => button.textContent === '确认并继续')?.disabled).toBe(!answer.trim());
    expect(send).not.toHaveBeenCalled(); expect(readSubmission).not.toHaveBeenCalled();
    await act(async () => finish(currentRound(waiting)));
    expect(host.querySelector('textarea')).toBe(input); expect(document.activeElement).toBe(input);
    expect(input.value).toBe(answer); expect(input.readOnly).toBe(false);
    expect(input.selectionStart).toBe(Math.min(1, answer.length)); expect(input.selectionEnd).toBe(Math.min(3, answer.length));
    expect(host.textContent).toContain(waiting.question);
  } finally { await act(async () => root.unmount()); }
});

it.each(['page', 'message'] as const)('%s 静默续验保留正文和预览入口，保留同轮引用展开', async surface => {
  vi.useFakeTimers();
  vi.stubGlobal('IntersectionObserver', undefined);
  const { client, readRound, host, root, click } = setup();
  mockDialogMethods();
  const authorized = round({ result: { ...result, limitations: ['本回答仅覆盖已核验的预算'],
    output_evidence: { out_answer: { citation_numbers: [1], limitation_indexes: [0] } },
    citations: [{ ...result.citations![0], source_label: '已授权预算说明', space_ref: 'original_space' }],
    cards: [{ card_ref: 'recognition_result', title: '预算核对', text: '已授权业务卡片',
      rows: [{ 项目: '项目A', 金额: 120 }], actions: [] }] } });
  readRound.mockResolvedValue(authorized);
  const preview = vi.spyOn(client, 'sourcePreview');
  const files = vi.spyOn(client, 'sourceFiles').mockImplementation(() => new Promise(() => {}));
  let finish!: (value: TaskRound) => void;
  try {
    await act(async () => root.render(surface === 'page'
      ? <TaskPage client={client} visible taskRef="task_one" onSelect={vi.fn()} />
      : <TaskMessage client={client} visible taskRef="task_one" roundNumber={1} onOpen={vi.fn()} />));
    const resultNode = host.querySelector<HTMLElement>('[aria-label="任务结果"]')!;
    const disclosures = [...resultNode.querySelectorAll<HTMLDetailsElement>('.message-disclosure, .citation-list')];
    await act(async () => { disclosures.forEach(node => { node.open = true; }); });
    const open = resultNode.querySelector<HTMLButtonElement>('[data-citation-open]')!;
    expect(open).not.toBeNull();
    expect(files).not.toHaveBeenCalled();
    expect(preview).not.toHaveBeenCalled();
    readRound.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
    await act(async () => { await vi.advanceTimersByTimeAsync(TASK_RESULT_REFRESH_MS); });
    expect(host.querySelector('[aria-label="任务结果"]')).toBe(resultNode);
    expect(host.textContent).toContain('预算为120万元');
    expect(resultNode.hidden).toBe(false);
    expect(host.querySelector('[aria-label="资料正文预览"]')).toBeNull();
    expect([...resultNode.querySelectorAll('.message-disclosure, .citation-list')]).toEqual(disclosures);
    expect(resultNode.querySelector('[data-citation-open]')).toBe(open);
    expect(disclosures.every(node => node.open)).toBe(true);
    await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
    expect(preview).not.toHaveBeenCalled();
    await act(async () => finish({ ...authorized,
      result: { ...authorized.result, citations: authorized.result!.citations!.map(citation => ({ ...citation })) } }));
    expect(host.querySelector('[aria-label="任务结果"]')).toBe(resultNode);
    expect(resultNode.hidden).toBe(false); expect(disclosures.every(node => node.open)).toBe(true);
    expect(files).not.toHaveBeenCalled();
    await act(async () => open.click());
    expect(files).toHaveBeenCalledWith('original_space', 'version_one', expect.any(AbortSignal));
    await click('关闭预览');

    // 同轮显式重核保留展开；预览读取必须使用本次获准的版本。
    readRound.mockResolvedValue({ ...authorized, result: { ...authorized.result,
      citations: [{ ...authorized.result!.citations![0], source_version_ref: 'version_next' }] } });
    if (surface === 'page') await click('刷新任务状态');
    else await broadcast('lyraflock-workbench-data', 'access_changed');
    expect(host.querySelector('[aria-label="任务结果"]')).toBe(resultNode);
    expect(disclosures.every(node => node.open)).toBe(true);
    await act(async () => resultNode.querySelector<HTMLButtonElement>('[data-citation-open]')!.click());
    expect(files).toHaveBeenLastCalledWith('original_space', 'version_next', expect.any(AbortSignal));
    expect(preview).not.toHaveBeenCalled();
  } finally { await act(async () => root.unmount()); }
});

it('任务结果阅读范围在换轮时重置，引用展开不跨轮恢复', async () => {
  const { client, read, readRound, host, root, click } = setup();
  const authorized = { ...result, citations: [{ ...result.citations![0], space_ref: 'original_space' }] };
  readRound.mockResolvedValue(round({ result: authorized }));
  const preview = vi.spyOn(client, 'sourcePreview').mockRejectedValue(new Error('预览暂未完成'));
  try {
    await act(async () => root.render(<TaskPage client={client} visible taskRef="task_one" onSelect={vi.fn()} />));
    const first = host.querySelector('[aria-label="任务结果"]')!;
    const sources = first.querySelector<HTMLDetailsElement>('.citation-list')!;
    await act(async () => { sources.open = true; });
    read.mockResolvedValue(summary({ round_number: 2, revision: 8 }));
    readRound.mockResolvedValue(round({ round_number: 2, revision: 8, result: authorized }));
    await click('刷新任务状态');
    const second = host.querySelector('[aria-label="任务结果"]')!;
    expect(second).not.toBe(first);
    expect(second.querySelector<HTMLDetailsElement>('.citation-list')!.open).toBe(false);
    expect(host.querySelector('[aria-label="资料正文预览"]')).toBeNull(); expect(preview).not.toHaveBeenCalled();
  } finally { await act(async () => root.unmount()); }
});

it('StrictMode 中账户代号切换的首次提交不呈现原账户草稿或错误提示', async () => {
  const { client, read, host, root, click } = setup();
  let generation = 1;
  vi.spyOn(client, 'sessionGeneration', 'get').mockImplementation(() => generation);
  read.mockResolvedValue(summary({ state: 'waiting_input', revision: 7, round_number: 3,
    question: '请确认年份', question_step_ref: 'question_year' }));
  vi.spyOn(client, 'controlTask').mockRejectedValue(new BusinessWorkbenchApiError('原账户私有错误提示', 'INTERNAL_ERROR', '', 500));
  const observed: { answer: string; text: string }[] = [];
  function Observe({ epoch }: { epoch: number }) {
    useLayoutEffect(() => { observed.push({ answer: host.querySelector<HTMLTextAreaElement>('textarea')?.value ?? '',
      text: host.textContent ?? '' }); }, [epoch]);
    return null;
  }
  const render = () => act(async () => root.render(<StrictMode>
    <TaskPage client={client} visible taskRef="task_one" onSelect={vi.fn()} /><Observe epoch={generation} />
  </StrictMode>));
  try {
    await render();
    await act(async () => {
      const input = host.querySelector<HTMLTextAreaElement>('textarea')!;
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(input, '原账户私有草稿');
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await click('结束此任务');
    expect(host.querySelector<HTMLTextAreaElement>('textarea')?.value).toBe('原账户私有草稿');
    expect(host.textContent).toContain('原账户私有错误提示');
    generation += 1; await render();
    expect(observed.every(value => value.answer === '' && !value.text.includes('原账户私有错误提示'))).toBe(true);
    expect(host.querySelector<HTMLTextAreaElement>('textarea')?.value ?? '').toBe('');
    expect(host.textContent).not.toContain('原账户私有错误提示');
  } finally { await act(async () => root.unmount()); }
});


it('工具结果未知先核实，取消不发送，重查同一回执保持原核实决定', async () => {
  const { client, readProgress, readRound, host, root, click } = setup();
  mockDialogMethods();
  vi.stubGlobal('IntersectionObserver', undefined);
  const current = summary({ state: 'waiting_input', revision: 7, round_number: 2,
    reason_code: 'tool_result_unknown', mcp: { plugin_ids: ['catalog'] } });
  readProgress.mockResolvedValue(progress(current, { latest_message_id: 'msg_unknown' }));
  readRound.mockResolvedValue(currentRound(current));
  const control = vi.spyOn(client, 'controlTask').mockRejectedValue(new Error('未收到回执'));
  try {
    await act(async () => root.render(<TaskMessage client={client} taskRef="task_one" roundNumber={2}
      messageId="msg_unknown" visible onOpen={vi.fn()} onAgain={vi.fn()} />));
    expect(host.textContent).not.toContain('重试此任务');
    await click('核实后重试');
    expect(host.querySelector('dialog[open]')?.textContent).toContain('可能再次调用');
    await click('暂不重试');
    expect(control).not.toHaveBeenCalled();
    await click('核实后重试');
    await click('已核实，可以重试');
    expect(control).toHaveBeenCalledTimes(1);
    expect(control.mock.calls[0]![2]).toMatchObject({ expected_revision: 7, round_number: 2, confirm_checked: true });
    await click('核对原重试');
    expect(control).toHaveBeenCalledTimes(2);
    expect(control.mock.calls[1]![2]).toEqual(control.mock.calls[0]![2]);
  } finally { await act(async () => root.unmount()); }
});
