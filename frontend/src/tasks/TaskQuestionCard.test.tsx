/** 验证结构化卡片补答、原问题绑定与未知提交恢复的用户行为。 */
// @vitest-environment jsdom
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { BusinessWorkbenchApiClient, BusinessWorkbenchApiError, type ConversationDetail, type TaskRound } from '../api/client';
import { TaskQuestionCard } from './TaskQuestionCard';
import { TaskProgressStatus } from './TaskProgressStatus';
import { saveTaskInputRecovery } from './taskInputRecovery';

const question: TaskRound = { task_ref: 'task_one', round_number: 2, revision: 7, state: 'waiting_input',
  is_current: true, question: '希望写哪种文稿？', question_step_ref: 'question_two', reason_code: 'user_input',
  question_options: [{ option_id: 'brand', label: '品牌故事', description: '讲述品牌历程' },
    { option_id: 'speech', label: '演讲稿' }], result: { task_ref: 'task_one', state: 'waiting_input', outputs: [] } };
let root: Root;
let host: HTMLDivElement;
let client: BusinessWorkbenchApiClient;
beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.stubGlobal('BroadcastChannel', class { postMessage() {} close() {} });
  sessionStorage.clear();
  client = new BusinessWorkbenchApiClient();
  vi.spyOn(client, 'sessionAccount', 'get').mockReturnValue('alice');
  host = document.createElement('div'); document.body.append(host); root = createRoot(host);
});
afterEach(async () => { await act(async () => root.unmount()); host.remove(); vi.useRealTimers(); vi.restoreAllMocks(); vi.unstubAllGlobals(); });
const render = async (round = question, visible = true) => act(async () => root.render(
  <TaskQuestionCard client={client} taskRef="task_one" conversationId="conversation_one" round={round} visible={visible} />));
const select = async (id: string) => act(async () => host.querySelector<HTMLInputElement>(`input[value="${id}"]`)!.click());
const write = async (text: string) => act(async () => {
  const input = host.querySelector('textarea')!;
  Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(input, text);
  input.dispatchEvent(new Event('input', { bubbles: true }));
});
const submit = async () => act(async () => { host.querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true })); });
const detail = (submission: ConversationDetail['submission']): ConversationDetail => ({ conversation_id: 'conversation_one',
  context_snapshot_ref: 'context', context_snapshot_hash: 'hash', audit_ref: 'audit', submission });

it('选项和补充文字独立提交，编辑说明不取消选择', async () => {
  const send = vi.spyOn(client, 'sendMessage').mockResolvedValue({} as Awaited<ReturnType<typeof client.sendMessage>>);
  await render(); await select('brand'); await write('面向新员工');
  expect(host.querySelector<HTMLInputElement>('input[value="brand"]')!.checked).toBe(true);
  await submit();
  expect(send).toHaveBeenCalledTimes(1);
  expect(send.mock.calls[0].slice(0, 2)).toEqual(['conversation_one', undefined]);
  expect(send.mock.calls[0][4]).toEqual({ kind: 'answer_task', task_ref: 'task_one', round_number: 2,
    question_step_ref: 'question_two', expected_revision: 7, answer: { selected_option_id: 'brand', text: '面向新员工' } });
  expect(sessionStorage.length).toBe(0);
});

it('读取确认只提交明确的范围选项，文件名原样展示', async () => {
  const send = vi.spyOn(client, 'sendMessage').mockResolvedValue({} as Awaited<ReturnType<typeof client.sendMessage>>);
  const file = '[报告](https://example.invalid).pdf';
  await render({ ...question, question: `允许读取哪些资料？\n1. ${file}`, question_options: [
    { option_id: 'file_access_key_all', label: '允许读取这份附件' },
    { option_id: 'file_access_key_deny', label: '本次不读取附件' },
  ] });
  expect(host.textContent).toContain(file);
  expect(host.querySelector('a, textarea, input[type="file"]')).toBeNull();
  expect(host.querySelector<HTMLInputElement>('input:checked')).toBeNull();
  await submit();
  expect(send).not.toHaveBeenCalled();
  await select('file_access_key_deny');
  await submit();
  expect(send.mock.calls[0][4]).toMatchObject({ kind: 'answer_task',
    answer: { selected_option_id: 'file_access_key_deny', text: '' } });
});

it.each(['check_change_', 'document_change_'])('范围确认 %s 按原文展示同名项并保留补充框', async prefix => {
  const text = '确认调整范围？\n[甲](A)\n[甲](B)';
  await render({ ...question, question: text, question_options: [
    { option_id: prefix + 'keep', label: '保留' }, { option_id: prefix + 'approve', label: '调整' },
  ] });
  expect(host.textContent).toContain(text);
  expect(host.querySelector('a')).toBeNull();
  await select(prefix + 'keep');
  expect(host.querySelector('textarea')).not.toBeNull();
});

it('单交原件即可回答，上传失败重试沿用文件身份并只续原问题一次', async () => {
  const upload = vi.spyOn(client, 'uploadAttachment').mockRejectedValueOnce(new Error('上传中断'))
    .mockResolvedValue('attachment_annex');
  const send = vi.spyOn(client, 'sendMessage').mockResolvedValue({} as Awaited<ReturnType<typeof client.sendMessage>>);
  await render();
  const file = new File(['%PDF-1.7 annual annex'], '报表附注.pdf', { type: 'application/pdf' });
  const input = host.querySelector<HTMLInputElement>('input[type="file"]')!;
  await act(async () => {
    Object.defineProperty(input, 'files', { configurable: true, value: [file] });
    input.dispatchEvent(new Event('change', { bubbles: true }));
  });
  expect(host.textContent).toContain(file.name);
  await submit();
  expect(send).not.toHaveBeenCalled(); expect(sessionStorage.length).toBe(0);
  await submit();
  expect(upload.mock.calls.map(call => call[2])).toEqual([expect.any(String), upload.mock.calls[0][2]]);
  expect(send).toHaveBeenCalledTimes(1);
  expect(send.mock.calls[0][4]).toMatchObject({ kind: 'answer_task', task_ref: 'task_one',
    round_number: 2, question_step_ref: 'question_two', expected_revision: 7 });
  expect(send.mock.calls[0][8]).toEqual(['attachment_annex']);
  expect(sessionStorage.length).toBe(0);
});

it('已答卡片保留原问题、选项和回答，只读展开不重复提交', async () => {
  const send = vi.spyOn(client, 'sendMessage');
  const answered = { ...question, is_current: false, question_answer: { answer: '品牌故事\n\n补充说明：面向新员工',
    selected_option_id: 'brand', accepted_round_number: 3, answered_at: '2026-11-16T00:01:23Z',
    user_message_id: 'message_answer' } };
  await act(async () => root.render(<><TaskProgressStatus task={answered} />
    <TaskQuestionCard client={client} taskRef="task_one" conversationId="conversation_one" round={answered} visible /></>));
  expect(host.querySelector('.task-progress')!.textContent).toBe('等待补充信息 · 该追问已回答');
  expect(host.textContent).toContain('已回答'); expect(host.querySelector('form')).toBeNull();
  expect(host.querySelector('time')?.getAttribute('datetime')).toBe('2026-11-16T00:01:23Z');
  expect(host.querySelector('time')?.textContent).toBe('2026/11/16 08:01:23（上海时间）');
  await act(async () => host.querySelector<HTMLButtonElement>('.question-card-heading')!.click());
  expect(host.textContent).toContain('演讲稿'); expect(host.textContent).toContain('面向新员工');
  expect(host.querySelector('fieldset')!.disabled).toBe(true);
  expect(host.querySelector('textarea')).toBeNull(); expect(send).not.toHaveBeenCalled();
});

it('稍后回答只折叠，展开后保留自由回答', async () => {
  const send = vi.spyOn(client, 'sendMessage');
  await render(); await write('我想写人物传记');
  await act(async () => [...host.querySelectorAll('button')].find(button => button.textContent === '稍后回答')!.click());
  expect(host.textContent).toContain('待回答');
  await act(async () => host.querySelector<HTMLButtonElement>('.question-card-heading')!.click());
  expect(host.querySelector('textarea')!.value).toBe('我想写人物传记'); expect(send).not.toHaveBeenCalled();
  await act(async () => host.querySelector<HTMLButtonElement>('.question-card-heading')!.click());
  await render({ ...question, round_number: 3, revision: 9, question_step_ref: 'question_three', question: '新的问题？' });
  expect(host.querySelector('.question-card-heading')!.getAttribute('aria-expanded')).toBe('true');
  expect(host.querySelector('textarea')!.value).toBe('');
});

it('任务结束保留原追问、选项和本页草稿，只读内容不能再补答', async () => {
  const send = vi.spyOn(client, 'sendMessage');
  await render(); await select('brand'); await write('尚未提交的说明');
  await render({ ...question, state: 'cancelled', revision: 8, reason_code: 'task_superseded' });
  expect(host.textContent).toContain('任务已结束');
  expect(host.textContent).toContain('品牌故事'); expect(host.textContent).toContain('演讲稿');
  expect(host.textContent).toContain('尚未提交的说明');
  expect(host.querySelector('fieldset')!.disabled).toBe(true);
  expect(host.querySelector('textarea')).toBeNull();
  expect(host.textContent).not.toContain('稍后回答'); expect(host.textContent).not.toContain('确认并继续');
  expect(host.querySelector('form')).toBeNull(); expect(send).not.toHaveBeenCalled();
});

it('结果未知跨刷新只核对原提交，恢复信息不保存答案正文', async () => {
  const send = vi.spyOn(client, 'sendMessage').mockRejectedValue(new Error('连接中断'));
  const read = vi.spyOn(client, 'readConversation').mockResolvedValue(detail(null));
  await render(); await select('brand'); await write('私有补充文字'); await submit();
  const key = send.mock.calls[0][2];
  const stored = sessionStorage.getItem(sessionStorage.key(0)!)!;
  expect(stored).not.toContain('私有补充文字'); expect(stored).not.toContain('brand');
  await act(async () => root.unmount()); root = createRoot(host);
  await render();
  read.mockResolvedValue(detail({ accepted_at: '2026-11-16T00:00:00Z', status: 'completed', user_message_id: 'user_one', assistant_message_id: 'assistant_one' }));
  await submit();
  expect(send).toHaveBeenCalledTimes(1);
  expect(read.mock.calls.at(-1)?.slice(0, 3)).toEqual(['conversation_one', undefined, key]);
  expect(sessionStorage.length).toBe(0);
});

it('问题修订变化不能自动换绑草稿，明确编辑后才使用新修订', async () => {
  const send = vi.spyOn(client, 'sendMessage').mockResolvedValue({} as Awaited<ReturnType<typeof client.sendMessage>>);
  await render(); await select('brand'); await render({ ...question, revision: 8 }); await submit();
  expect(send).not.toHaveBeenCalled();
  await write('补充受众'); await submit();
  expect(send.mock.calls[0][4]).toMatchObject({ expected_revision: 8 });
});

it('会话存储失败时不发送，恢复存储后沿当前草稿提交', async () => {
  const send = vi.spyOn(client, 'sendMessage').mockResolvedValue({} as Awaited<ReturnType<typeof client.sendMessage>>);
  const save = vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => { throw new Error('存储不可用'); });
  await render(); await write('自由回答'); await submit();
  expect(send).not.toHaveBeenCalled(); expect(host.textContent).toContain('回答尚未发送');
  expect(host.querySelector('textarea')!.value).toBe('自由回答');
  save.mockRestore(); await submit();
  expect(send.mock.calls[0][4]).toMatchObject({ answer: { selected_option_id: null, text: '自由回答' } });
});

it('核对明确未受理后保留本页草稿，后续问题不显示也不采用旧回答', async () => {
  const send = vi.spyOn(client, 'sendMessage').mockRejectedValue(new Error('连接中断'));
  vi.spyOn(client, 'readConversation').mockResolvedValue(detail({ accepted_at: '2026-11-16T00:00:00Z', status: 'failed', user_message_id: null, assistant_message_id: null }));
  await render(); await write('原问题的回答'); await submit();
  expect(sessionStorage.length).toBe(0); expect(host.querySelector('textarea')!.value).toBe('原问题的回答');
  await render({ ...question, round_number: 3, revision: 9, question_step_ref: 'question_three', question: '新的问题？' });
  expect(host.querySelector('textarea')!.value).toBe(''); await submit();
  expect(send).toHaveBeenCalledTimes(1);
  send.mockResolvedValue({} as Awaited<ReturnType<typeof client.sendMessage>>);
  await write('新问题的回答'); await submit();
  expect(send.mock.calls[1][2]).not.toBe(send.mock.calls[0][2]);
  expect(send.mock.calls[1][4]).toMatchObject({ question_step_ref: 'question_three', round_number: 3 });
});

it.each(['CONVERSATION_NOT_FOUND', 'TASK_NOT_FOUND'])('发送后核对失败为 %s 时按真实会话状态处理恢复身份', async code => {
  vi.spyOn(client, 'sendMessage').mockRejectedValue(new Error('回包丢失'));
  vi.spyOn(client, 'readConversation').mockRejectedValue(new BusinessWorkbenchApiError('无法读取', code, '', 404));
  await render(); await select('brand'); await submit();
  expect(sessionStorage.length).toBe(code === 'CONVERSATION_NOT_FOUND' ? 0 : 1);
});

it('核对超过45秒会中止读取，迟到回执不清除原身份，手动核对不重发', async () => {
  vi.useFakeTimers();
  const send = vi.spyOn(client, 'sendMessage').mockRejectedValue(new Error('连接中断'));
  let finish!: (value: ConversationDetail) => void;
  const read = vi.spyOn(client, 'readConversation').mockImplementation(() => new Promise(resolve => { finish = resolve; }));
  await render(); await select('brand'); await submit();
  const signal = read.mock.calls[0][3]!;
  await act(async () => { await vi.advanceTimersByTimeAsync(45_000); });
  expect(signal.aborted).toBe(true); expect(sessionStorage.length).toBe(1);
  await act(async () => finish(detail({ accepted_at: '2026-11-16T00:00:00Z', status: 'completed', user_message_id: 'u', assistant_message_id: 'a' })));
  expect(sessionStorage.length).toBe(1);
  read.mockResolvedValue(detail({ accepted_at: '2026-11-16T00:00:00Z', status: 'completed', user_message_id: 'u', assistant_message_id: 'a' }));
  await submit(); expect(sessionStorage.length).toBe(0); expect(send).toHaveBeenCalledTimes(1);
});

it('隐藏卡片中止核对且忽略迟到结果，回来后保留原提交身份', async () => {
  const send = vi.spyOn(client, 'sendMessage').mockRejectedValue(new Error('连接中断'));
  let finish!: (value: ConversationDetail) => void;
  const read = vi.spyOn(client, 'readConversation').mockImplementation(() => new Promise(resolve => { finish = resolve; }));
  await render(); await select('brand'); await submit(); await render(question, false);
  expect(read.mock.calls[0][3]!.aborted).toBe(true);
  await act(async () => finish(detail({ accepted_at: '2026-11-16T00:00:00Z', status: 'completed', user_message_id: 'u', assistant_message_id: 'a' })));
  expect(sessionStorage.length).toBe(1); await render();
  expect(host.textContent).toContain('原补答结果尚未确认'); expect(send).toHaveBeenCalledTimes(1);
});


it.each([false, true])('多个卡片实例共用原提交身份，返回页面=%s 时只核对不重发', async returning => {
  const send = vi.spyOn(client, 'sendMessage').mockRejectedValue(new Error('回包丢失'));
  const read = vi.spyOn(client, 'readConversation').mockResolvedValue(detail(null));
  const renderCards = async (secondVisible: boolean) => act(async () => root.render(<>
    <div data-view="chat"><TaskQuestionCard client={client} taskRef="task_one" conversationId="conversation_one"
      round={question} visible={!returning || !secondVisible} /></div>
    <div data-view="task"><TaskQuestionCard client={client} taskRef="task_one" conversationId="conversation_one"
      round={question} visible={secondVisible} /></div>
  </>));
  await renderCards(!returning); await select('brand'); await submit();
  const key = send.mock.calls[0][2];
  await renderCards(true);
  const second = host.querySelector('[data-view="task"]')!;
  if (returning) expect(second.textContent).toContain('原补答结果尚未确认');
  await act(async () => second.querySelector<HTMLInputElement>('input[value="speech"]')!.click());
  await act(async () => second.querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true })));
  expect(send).toHaveBeenCalledTimes(1);
  expect(read.mock.calls.at(-1)?.slice(0, 3)).toEqual(['conversation_one', undefined, key]);
  expect(sessionStorage.getItem(sessionStorage.key(0)!)!).toContain(key);
});


it('旧核对迟到完成不会清除另一个卡片建立的新恢复身份', async () => {
  const send = vi.spyOn(client, 'sendMessage').mockRejectedValue(new Error('回包丢失'));
  let finish!: (value: ConversationDetail) => void;
  const read = vi.spyOn(client, 'readConversation').mockImplementation(() => new Promise(resolve => { finish = resolve; }));
  await render(); await select('brand'); await submit();
  const nextKey = 'idem_task_' + 'b'.repeat(32);
  expect(nextKey).not.toBe(send.mock.calls[0][2]);
  saveTaskInputRecovery('alice', 'task_one', { conversationId: 'conversation_one', key: nextKey,
    interaction: { kind: 'answer_task', task_ref: 'task_one', round_number: 3,
      question_step_ref: 'question_three', expected_revision: 9 } });
  await act(async () => finish(detail({ accepted_at: '2026-11-16T00:00:00Z', status: 'completed',
    user_message_id: 'original_user', assistant_message_id: 'original_assistant' })));
  expect(sessionStorage.getItem(sessionStorage.key(0)!)!).toContain(nextKey);
  expect(host.textContent).toContain('第 3 轮原补答结果尚未确认');
  read.mockResolvedValue(detail(null)); await submit();
  expect(read.mock.calls.at(-1)?.[2]).toBe(nextKey); expect(send).toHaveBeenCalledTimes(1);
});
