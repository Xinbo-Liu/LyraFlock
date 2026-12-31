/** 验证检索词只在内存中编辑，受理与停止分别核账，失效授权只能用原任务继续。 */
// @vitest-environment jsdom
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { BusinessWorkbenchApiClient, BusinessWorkbenchApiError, type TaskWeb } from '../api/client';
import { TaskControls, type TaskControlTarget } from './TaskControls';

const task: TaskControlTarget = { task_ref: 'task_one', conversation_id: 'conv', goal: '核对公开标准', revision: 7,
  round_number: 2, state: 'waiting_input', reason_code: 'web_review_required', web_enabled: true };
const review: TaskWeb = { task_ref: 'task_one', round_number: 2, grant_ref: 'grant_a', revision: 7, web_revision: 3, mode: 'review',
  phase: 'review', approval_ref: 'approval_x', policy_ref: 'policy_x', site_ref: 'site_a', host: 'docs.example.com',
  provider: 'Tavily', queries: ['标准 A', '标准 B'], requests: 0, pages: 0, sent_queries: [],
  can_approve: true, can_skip: true, can_stop: true, can_continue_local: false };
let client: BusinessWorkbenchApiClient;
let host: HTMLDivElement;
let root: Root;
let current: TaskWeb;
beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.stubGlobal('BroadcastChannel', class { postMessage() {} close() {} });
  sessionStorage.clear();
  client = new BusinessWorkbenchApiClient();
  vi.spyOn(client, 'sessionAccount', 'get').mockReturnValue('alice');
  current = review;
  vi.spyOn(client, 'taskWeb').mockImplementation(async () => current);
  host = document.createElement('div'); document.body.append(host); root = createRoot(host);
});
afterEach(async () => {
  await act(async () => root.unmount());
  host.remove(); sessionStorage.clear(); vi.useRealTimers(); vi.restoreAllMocks(); vi.unstubAllGlobals();
});
const render = async (visible = true) => act(async () => root.render(<TaskControls client={client}
  conversationId="conv" visible={visible} task={task} />));
const button = (label: string) => [...host.querySelectorAll('button')].find(item =>
  item.textContent === label || item.getAttribute('aria-label') === label)!;
const click = (label: string) => act(async () => button(label).click());
const write = (value: string) => act(async () => {
  const field = host.querySelector('textarea')!;
  Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(field, value);
  field.dispatchEvent(new Event('input', { bubbles: true }));
});

it('只批准当前卡片删改后的有序词，保持任务、范围和修订，不提供换站或普通重试', async () => {
  const send = vi.spyOn(client, 'decideTaskWeb').mockImplementation(async (_ref, body) => {
    current = { ...review, phase: 'approved', queries: body.queries!, web_revision: 4, decision_key: body.idempotency_key_ref };
    return current;
  });
  await render();
  expect(button('重试此任务')).toBeUndefined();
  expect(host.querySelector('select')).toBeNull();
  expect(host.textContent).toContain('docs.example.com');
  for (const invalid of [' 标准 A', '标准 Ｂ', '文'.repeat(161), '𠀀'.repeat(129), 'site:other.example 标准']) {
    await write(invalid); expect(button('确认并发送 2 条').disabled).toBe(true);
  }
  await write('标准 A 2024'); await click('删除检索词 2'); await click('确认并发送 1 条');
  expect(send).toHaveBeenCalledExactlyOnceWith('task_one', {
    grant_ref: 'grant_a', round_number: 2, expected_revision: 7, expected_web_revision: 3, policy_ref: 'policy_x',
    approval_ref: 'approval_x', site_ref: 'site_a', action: 'approve', queries: ['标准 A 2024'], idempotency_key_ref: expect.any(String)
  }, expect.any(AbortSignal));
  expect(host.querySelector('textarea')).toBeNull();
  expect(sessionStorage.length).toBe(0);
});

it('跳过不携带原词或编辑词，并且不会额外调用普通继续', async () => {
  const send = vi.spyOn(client, 'decideTaskWeb').mockImplementation(async (_ref, body) => {
    current = { ...review, phase: 'closed', web_revision: 4, queries: [], can_stop: false, decision_key: body.idempotency_key_ref };
    return current;
  });
  const control = vi.spyOn(client, 'controlTask');
  await render(); await write('临时编辑'); await click('跳过并继续');
  expect(send.mock.calls[0][1]).toMatchObject({ action: 'skip' });
  expect(send.mock.calls[0][1]).not.toHaveProperty('queries');
  expect(control).not.toHaveBeenCalled();
});

it.each(['not_written', null] as const)('批准发生冲突，只有明确未写入才能改为跳过，提交状态 %s', async submissionState => {
  const send = vi.spyOn(client, 'decideTaskWeb').mockImplementationOnce(async () => {
    current = { ...review, can_approve: false };
    throw new BusinessWorkbenchApiError('策略已变化', 'TASK_CONFLICT', '', 409, {}, submissionState);
  }).mockImplementationOnce(async (_ref, body) => {
    current = { ...current, phase: 'closed', can_skip: false, can_stop: false, decision_key: body.idempotency_key_ref };
    return current;
  });
  await render(); await click('确认并发送 2 条');
  expect(host.querySelector('textarea')).toBeNull();
  const original = send.mock.calls[0][1].idempotency_key_ref;
  if (submissionState === 'not_written') {
    expect(button('跳过并继续').disabled).toBe(false);
    await click('跳过并继续');
    expect(send.mock.calls[1][1]).toMatchObject({ action: 'skip' });
    expect(send.mock.calls[1][1].idempotency_key_ref).not.toBe(original);
  } else {
    expect(button('跳过并继续').disabled).toBe(true);
    current = { ...current, phase: 'approved', web_revision: 4, can_skip: false, decision_key: original };
    await click('重新核对联网授权');
    expect(send).toHaveBeenCalledTimes(1);
    expect(button('跳过并继续')).toBeUndefined();
  }
  expect(sessionStorage.length).toBe(0);
});

it('决定回执丢失后即使重挂也不换键补批，允许独立停止和结束', async () => {
  const send = vi.spyOn(client, 'decideTaskWeb').mockRejectedValue(new TypeError('连接中断'));
  const stop = vi.spyOn(client, 'stopTaskWeb').mockImplementation(async (_ref, body) => {
    current = { ...review, phase: 'closed', web_revision: 4, queries: [], can_stop: false, stop_key: body.idempotency_key_ref };
    return current;
  });
  await render(); await write('不留存的编辑词'); await click('确认并发送 2 条');
  expect(sessionStorage.length).toBe(1);
  expect(sessionStorage.getItem(sessionStorage.key(0)!)).toBe(send.mock.calls[0][1].idempotency_key_ref);
  expect(JSON.stringify(sessionStorage)).not.toContain('不留存的编辑词');
  await render(false); await render();
  expect(button('确认并发送 2 条').disabled).toBe(true);
  await click('重新核对联网授权');
  expect(button('跳过并继续').disabled).toBe(true);
  expect(button('结束此任务').disabled).toBe(false);
  await click('停止联网');
  expect(send).toHaveBeenCalledTimes(1);
  expect(stop).toHaveBeenCalledExactlyOnceWith('task_one', { grant_ref: 'grant_a', idempotency_key_ref: expect.any(String) }, expect.any(AbortSignal));
  expect(stop.mock.calls[0][1].idempotency_key_ref).not.toBe(send.mock.calls[0][1].idempotency_key_ref);
});

it('任务修订不变时续读到过期，明确选择本地继续才通过原继续接口开新轮', async () => {
  vi.useFakeTimers();
  const control = vi.spyOn(client, 'controlTask').mockResolvedValue({ task_ref: 'task_one', previous_round_number: 2,
    accepted_round_number: 3, accepted_revision: 8 });
  await render();
  current = { ...review, phase: 'closed', queries: [], web_revision: 4, can_continue_local: true, can_stop: false };
  await act(async () => vi.advanceTimersByTimeAsync(5_000));
  expect(host.querySelector('textarea')).toBeNull();
  expect(control).not.toHaveBeenCalled();
  await click('仅用现有资料继续，不再联网');
  expect(control).toHaveBeenCalledExactlyOnceWith('task_one', 'continue', {
    expected_revision: 7, round_number: 2, idempotency_key_ref: expect.any(String),
    web_local_only: { grant_ref: 'grant_a', expected_web_revision: 4 }
  }, expect.any(AbortSignal));
});

it('续验失权立即撤下检索词、范围和编辑缓存，控制投影只保留停止', async () => {
  vi.useFakeTimers();
  await render(); await write('私有改写');
  vi.mocked(client.taskWeb).mockRejectedValueOnce(new BusinessWorkbenchApiError('权限已变更', 'DENIED', '', 403));
  await act(async () => vi.advanceTimersByTimeAsync(5_000));
  expect(host.querySelector('textarea')).toBeNull();
  expect(host.textContent).not.toContain('docs.example.com');
  current = { ...review, can_approve: false, can_skip: false, approval_ref: null, provider: '', host: null, queries: [] };
  await click('重新核对联网授权');
  expect(button('停止联网')).toBeTruthy();
  expect(button('跳过并继续')).toBeUndefined();
  expect(host.textContent).not.toContain('不限站');
});

it('发词回执迟到时不能在资料失权后重新展示检索词', async () => {
  vi.useFakeTimers();
  let finish!: () => void;
  vi.spyOn(client, 'decideTaskWeb').mockImplementation((_ref, body) => new Promise<TaskWeb>(resolve => {
    finish = () => resolve({ ...review, phase: 'approved', decision_key: body.idempotency_key_ref, web_revision: 4 });
  }));
  await render(); await click('确认并发送 2 条');
  current = { ...review, phase: 'ready', provider: '', host: null, queries: [], can_approve: false, can_skip: false };
  await act(async () => vi.advanceTimersByTimeAsync(5_000));
  expect(host.querySelector('textarea')).toBeNull();
  vi.mocked(client.taskWeb).mockImplementationOnce(() => new Promise<TaskWeb>(() => {}));
  await act(async () => finish());
  expect(host.textContent).not.toContain('docs.example.com');
  expect(host.textContent).not.toContain('标准 A');
  expect(button('停止联网')).toBeTruthy();
});
