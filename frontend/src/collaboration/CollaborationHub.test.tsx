/** 验证协作组的受理、决策与失效处理，不允许旧状态覆盖当前会话。 */
// @vitest-environment jsdom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { BusinessWorkbenchApiClient, type AgentCard, type CollaborationCreate } from '../api/client';
import { mockBroadcastChannels, mockDialogMethods } from '../shared/browser.test-support';
import { planIssue } from './AutoPlanForm';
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

it('选材不相容时按步骤和本次指定的可见参与者提示调整，保留原选择', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  mockDialogMethods(); mockBroadcastChannels();
  const client = new BusinessWorkbenchApiClient();
  const reviewer: AgentCard = { ...card, published_profile: { ...profile, collaboration: 'auto' } };
  const reporter: AgentCard = { ...card, agent_id: 'report', published_profile: { ...profile, name: '汇总员', collaboration: 'auto' } };
  vi.spyOn(client, 'createConversation').mockResolvedValue({ conversation_id: 'conv' } as Awaited<ReturnType<typeof client.createConversation>>);
  const issue = { status: 'manual', reason: 'agent_knowledge_denied', step_number: 2, participant_number: 1 } as const;
  const plan = vi.spyOn(client, 'planCollaboration').mockResolvedValue(issue);
  const start = vi.spyOn(client, 'startCollaboration');
  const root = createRoot(document.createElement('div'));
  const render = (agent: AgentCard) => act(async () => root.render(
    <CollaborationHub client={client} open conversationId="" cards={[reviewer, agent]}
      resources={{ files: [], knowledge: { mode: 'auto' } }} input={step.goal} onClose={vi.fn()} onChanged={vi.fn()}
      onWaiting={vi.fn()} onCreated={vi.fn()} onOpen={vi.fn()}/>));
  try {
    await render(reporter);
    await click('自动协作');
    const [first, second] = document.querySelectorAll<HTMLInputElement>('.coop-people input');
    await act(async () => second.click());
    await act(async () => first.click());
    const selection = document.querySelector<HTMLInputElement>('.coop-line input[type=checkbox]')!;
    await act(async () => selection.click());
    await click('生成并执行');
    const message = document.querySelector('[role=alert]')!.textContent;
    expect(message).toMatch(/第 2 步.*汇总员.*所选资料.*调整.*更换参与者.*手动编排/);
    expect(message).not.toMatch(/权限已变化/);
    expect(first.checked && second.checked && selection.checked).toBe(true);
    expect(start).not.toHaveBeenCalled();
    const participants = plan.mock.calls[0][1].participants!;
    for (const agent of [{ ...reporter, can_use: false }, { ...reporter, published_version: 3 }]) {
      await render(agent);
      const alert = document.querySelector('[role=alert]')!.textContent;
      expect(alert).toContain('第 2 步');
      expect(alert).not.toContain('汇总员');
    }
    expect(planIssue({ status: 'manual', reason: 'agent_changed' }, participants, [reporter])).toMatch(/权限.*重新选择/);
  } finally { await act(async () => root.unmount()); }
});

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
