/** 验证协作组的受理、决策与失效处理，不允许旧状态覆盖当前会话。 */
// @vitest-environment jsdom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { BusinessWorkbenchApiClient, type AgentCard, type CollaborationCreate, type CollaborationDetail,
  type CollaborationView } from '../api/client';
import { mockBroadcastChannels, mockDialogMethods } from '../shared/browser.test-support';
import { CollaborationHub } from './CollaborationHub';
import { newStep, prepareSteps, validPlan } from './plan';

const profile = { name: '整理助手', description: '整理资料' };
const card: AgentCard = { agent_id: 'writing', scope: 'platform', can_use: true, can_manage: false, enabled: true,
  favorite: false, organization_ref: null, owner_ref: null, last_used_at: null, profile, published_profile: profile,
  version: 2, published_version: 2, revision: 3 };
const step = newStep([], card, '整理材料');

afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); });

it('阻止循环、五层依赖与过时版本', () => {
  const second = { ...newStep([step], card, '检查'), needs: [step.key] };
  expect(validPlan('说明', [step, second], [card])).toBe('');
  expect(validPlan('说明', [{ ...step, needs: [second.key] }, second], [card])).toMatch(/循环/);
  const long = [step, second];
  for (let i = 0; i < 3; i++) long.push({ ...newStep(long, card, '分析'), needs: [long.at(-1)!.key] });
  expect(validPlan('说明', long, [card])).toMatch(/四层/);
  expect(validPlan('说明', [step], [{ ...card, published_version: 3 }])).toMatch(/重新选择/);
});

it('附件只分配给明确选中的步骤，不能借用另一会话的引用', async () => {
  const client = new BusinessWorkbenchApiClient();
  const files = [{ key: 'f', filename: '资料.pdf', uploaded: { conversationId: 'a', attachmentRef: 'ref' } }];
  const next = { ...newStep([step], card), fileKeys: ['f'] };
  const signal = new AbortController().signal;
  expect((await prepareSteps(client, 'a', [step, next], files, new Map(), signal)).map(s => s.attachment_refs))
    .toEqual([[], ['ref']]);
  await expect(prepareSteps(client, 'b', [next], files, new Map(), signal)).rejects.toThrow(/原对话/);
});

async function click(text: string) {
  const button = [...document.querySelectorAll<HTMLButtonElement>('dialog button')].find(item => item.textContent === text);
  expect(button).toBeTruthy();
  await act(async () => button!.click());
}

it('预览后返回自动协作再编排，目标和补充内容只合并一次', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  mockDialogMethods(); mockBroadcastChannels();
  const client = new BusinessWorkbenchApiClient();
  const autoCard: AgentCard = { ...card, published_profile: { ...profile, collaboration: 'auto' } };
  vi.spyOn(client, 'createConversation').mockResolvedValue({ conversation_id: 'conv' } as Awaited<ReturnType<typeof client.createConversation>>);
  const plan = vi.spyOn(client, 'planCollaboration')
    .mockResolvedValueOnce({ status: 'clarification', question: '给谁看？' })
    .mockResolvedValue({ status: 'planned', plan: { goal: step.goal, steps: [step] } });
  const start = vi.spyOn(client, 'startCollaboration').mockRejectedValue(new TypeError('网络已断开'));
  const root = createRoot(document.createElement('div'));
  try {
    await act(async () => root.render(<CollaborationHub client={client} open conversationId="" cards={[autoCard]}
      resources={{ files: [] }} input={step.goal} onClose={vi.fn()} onChanged={vi.fn()} onWaiting={vi.fn()}
      onCreated={vi.fn()} onOpen={vi.fn()}/>));
    await click('自动协作');
    await act(async () => document.querySelector<HTMLInputElement>('.coop-execute input')!.click());
    await click('仅生成计划');
    const answer = document.querySelector<HTMLTextAreaElement>('.coop-clarify textarea')!;
    const submit = document.querySelector<HTMLButtonElement>('.coop-footer button.control--primary')!;
    expect(submit.disabled).toBe(true);
    await act(async () => submit.click());
    expect(plan).toHaveBeenCalledTimes(1);
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(answer, '新同事');
      answer.dispatchEvent(new Event('input', { bubbles: true }));
    });
    const goal = step.goal + '\n补充问题：给谁看？\n用户补充：新同事';
    await click('仅生成计划');
    expect(document.querySelector<HTMLTextAreaElement>('[aria-label="协作目标"]')?.value).toBe(step.goal);
    await click('自动协作');
    await click('仅生成计划');
    await click('开始协作');
    expect(plan.mock.calls.map(([, body]) => body.goal)).toEqual([step.goal, goal, goal]);
    expect(plan.mock.calls.every(([, command]) => command.execute === false)).toBe(true);
    expect(start.mock.calls[0][1].goal).toBe(goal);
  } finally { await act(async () => root.unmount()); }
});

it('通过真实编排组件添加汇总，提交未确认时沿用原操作号与会话', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  mockDialogMethods(); mockBroadcastChannels();
  const client = new BusinessWorkbenchApiClient();
  const create = vi.spyOn(client, 'createConversation').mockResolvedValue({ conversation_id: 'conv' } as Awaited<ReturnType<typeof client.createConversation>>);
  const received: CollaborationCreate[] = [];
  vi.spyOn(client, 'startCollaboration').mockImplementation(async (_id, command) => {
    received.push(command);
    throw new TypeError('网络已断开');
  });
  const root = createRoot(document.createElement('div'));
  try {
    await act(async () => root.render(<CollaborationHub client={client} open conversationId="" cards={[card]}
      resources={{ files: [] }} input="整理材料" onClose={vi.fn()} onChanged={vi.fn()} onWaiting={vi.fn()}
      onCreated={vi.fn()} onOpen={vi.fn()}/>));
    await click('添加汇总');
    await click('开始协作');
    await click('开始协作');
    expect(create).toHaveBeenCalledTimes(1);
    expect(received).toHaveLength(2);
    expect(received[1]).toEqual(received[0]);
    expect(received[0].steps[1].needs).toEqual([received[0].steps[0].key]);
    expect(received[0].steps.every(s => s.agent.version === 2)).toBe(true);
  } finally { await act(async () => root.unmount()); }
});

it('按服务器协作策略收起自动入口，暂停时只保留记录和原组处理', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  mockDialogMethods(); mockBroadcastChannels();
  const client = new BusinessWorkbenchApiClient();
  const root = createRoot(document.createElement('div'));
  const render = async (mode: 'auto' | 'manual' | 'paused') => {
    await act(async () => root.render(<CollaborationHub client={client} mode={mode} open conversationId="" cards={[card]}
      resources={{ files: [] }} input="整理材料" onClose={vi.fn()} onChanged={vi.fn()} onWaiting={vi.fn()}
      onCreated={vi.fn()} onOpen={vi.fn()}/>));
    return document.querySelector('.coop-dialog')?.textContent ?? '';
  };
  try {
    expect(await render('auto')).toContain('自动协作');
    const manual = await render('manual');
    expect(manual).toContain('手动编排');
    expect(manual).not.toContain('自动协作');
    const paused = await render('paused');
    expect(paused).toContain('新协作已暂停');
    expect(paused).not.toMatch(/手动编排|自动协作|开始协作|新建协作/);
  } finally { await act(async () => root.unmount()); }
});

it('受阻汇总只展示当前修订的只读材料，刷新或撤权后清除，迟到的原回包不能恢复草稿', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  mockDialogMethods(); mockBroadcastChannels();
  const client = new BusinessWorkbenchApiClient();
  const second = newStep([step], card, '核对人数');
  const final = { ...newStep([step, second], card, '计算人均费用'), needs: [step.key, second.key] };
  const agent = { ...step.agent, name: profile.name, icon: 1 };
  const view: CollaborationView = {
    conversation_id: 'conv', group_ref: 'group_test', plan: { goal: final.goal, steps: [step, second, final] },
    state: 'waiting', revision: 4, created_at: '2026-12-01', updated_at: '2026-12-01',
    nodes: [
      { key: step.key, agent, state: 'completed', task_ref: 'task_cost', round_number: 2, task_revision: 7 },
      { key: second.key, agent, state: 'failed' },
      { key: final.key, agent, state: 'blocked' }
    ]
  };
  const detail: CollaborationDetail = { ...view, drafts: [
    { key: final.key, sources: { [step.key]: '已核对的票据合计为 300 元。' }, missing: [second.key] }
  ] };
  vi.spyOn(client, 'collaborations').mockResolvedValue({ items: [view] });
  vi.spyOn(client, 'tasks').mockResolvedValue({ items: [] });
  let release!: (value: CollaborationDetail) => void;
  const late = new Promise<CollaborationDetail>(resolve => { release = resolve; });
  const read = vi.spyOn(client, 'collaboration').mockResolvedValueOnce(detail)
    .mockReturnValueOnce(late).mockResolvedValueOnce(view).mockResolvedValue({ ...detail, revision: 3 });
  const control = vi.spyOn(client, 'controlCollaboration');
  const changed = vi.fn();
  const root = createRoot(document.createElement('div'));
  const panel = () => document.querySelector('[aria-label="受限草稿"]');
  const refresh = async () => act(async () => document.querySelector<HTMLButtonElement>('[aria-label="刷新进度"]')!.click());
  try {
    await act(async () => root.render(<CollaborationHub client={client} open conversationId="conv" cards={[card]}
      resources={{ files: [] }} input="" onClose={vi.fn()} onChanged={changed} onWaiting={vi.fn()}
      onCreated={vi.fn()} onOpen={vi.fn()}/>));
    const text = panel()?.textContent;
    expect(text).toContain('已核对的票据合计为 300 元。');
    expect(text).toContain('task_cost · 第 2 轮 · 修订 7');
    expect(text).toContain('步骤 2 · 核对人数');
    expect(text).toContain('无法确认「计算人均费用」的完整结论');
    expect(panel()?.querySelector('button, a, input, textarea')).toBeNull();
    expect(changed).toHaveBeenCalledWith([view]);
    await refresh();
    expect(panel()).toBeNull();
    await refresh();
    await act(async () => release(detail));
    expect(panel()).toBeNull();
    await refresh();
    expect(panel()).toBeNull();
    expect(read).toHaveBeenCalledTimes(4);
    expect(control).not.toHaveBeenCalled();
  } finally { await act(async () => root.unmount()); }
});
