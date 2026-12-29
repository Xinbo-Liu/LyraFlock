/** 单个对话多任务时，仅向使用者明确选定的目标发送补充。 */
// @vitest-environment jsdom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { BusinessWorkbenchApiClient, type TaskSummary } from '../api/client';
import { ActiveTasks } from './ActiveTasks';

afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); document.body.replaceChildren(); });

function row(task_ref: string, state: TaskSummary['state'], conversation_id = 'conversation_one'): TaskSummary {
  return { task_ref, state, conversation_id, goal: '处理材料 ' + task_ref, revision: 9, round_number: 2,
    model_calls: 1, tool_calls: 0, parallel: true, reason_code: state === 'waiting_input' ? 'user_input' : null,
    created_at: '2026-12-22T08:00:00Z', updated_at: '2026-12-22T08:00:00Z' };
}

it('活动列表只展示本会话，按任务编号定位和补充，待答与运行中的操作分离', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.stubGlobal('BroadcastChannel', class { close() {} postMessage() {} });
  const client = new BusinessWorkbenchApiClient();
  const tasks = [row('one', 'running'), row('two', 'waiting_input'), row('three', 'queued'), row('else', 'running', 'other')];
  const listing = vi.spyOn(client, 'tasks').mockResolvedValue({ items: tasks, has_more: false, next_before_task_ref: null });
  const onAmend = vi.fn(), onShow = vi.fn(), onAccepted = vi.fn();
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host);
  const render = (disabled = false) => act(async () => root.render(<ActiveTasks client={client}
    conversationId="conversation_one" limit={4} accountLimit={6} disabled={disabled} length={6} retryRequested={false}
    onAmend={onAmend} onShow={onShow} onOpen={vi.fn()} onAccepted={onAccepted}/>));
  const rows = () => host.querySelectorAll('.parallel-panel li');
  const toggle = () => act(async () => host.querySelector<HTMLButtonElement>('.parallel-count')!.click());
  const click = (index: number, text: string) => act(async () =>
    Array.from(rows()[index].querySelectorAll('button')).find(item => item.textContent === text)!.click());
  try {
    await render();
    const trigger = host.querySelector<HTMLButtonElement>('.parallel-count')!;
    expect(trigger.textContent).toBe('1 项待处理');
    expect(trigger.getAttribute('aria-label')).toBe('1 项待处理，共 3 项活动任务');
    expect(listing).toHaveBeenCalledWith(expect.any(AbortSignal), 'conversation_one', undefined, true);
    await toggle();
    expect(rows()).toHaveLength(3);
    expect(trigger.getAttribute('aria-controls')).toBe(host.querySelector('.parallel-panel')?.id);
    await act(async () => { rows()[0].dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true })); });
    expect(trigger.getAttribute('aria-expanded')).toBe('false');
    expect(document.activeElement).toBe(trigger);
    await toggle();
    expect(host.textContent).not.toContain('处理材料 else');
    expect(rows()[1].textContent).not.toContain('补充资料');
    await click(1, '前往补答');
    expect(onShow).toHaveBeenCalledWith(tasks[1]);
    await toggle();
    await click(2, '补充资料');
    expect(onAmend).toHaveBeenCalledWith(tasks[2]);
    await render(true);
    await toggle();
    await click(0, '补充资料');
    expect(onAmend).toHaveBeenCalledOnce();
    listing.mockResolvedValue({ items: [tasks[0], tasks[2]], has_more: false });
    await toggle(); await toggle();
    expect(trigger.textContent).toBe('任务 2');
    listing.mockResolvedValue({ items: [], has_more: false });
    await toggle(); await toggle();
    expect(trigger.textContent).toBe('任务');
  } finally { await act(async () => root.unmount()); }
});
