/** 验证协作组的受理、决策与失效处理，不允许旧状态覆盖当前会话。 */
// @vitest-environment jsdom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { BusinessWorkbenchApiClient, type AgentCard, type CollaborationCreate, type CollaborationView } from '../api/client';
import { mockBroadcastChannels, mockDialogMethods } from '../shared/browser.test-support';
import { CollaborationHub } from './CollaborationHub';
import { RestrictedPreview } from './RestrictedPreview';
import { newStep, prepareSteps, validPlan } from './plan';

const profile = { name: '整理助手', description: '整理资料' };
const card: AgentCard = { agent_id: 'writing', scope: 'platform', can_use: true, can_manage: false, enabled: true,
  favorite: false, organization_ref: null, owner_ref: null, last_used_at: null, profile, published_profile: profile,
  version: 2, published_version: 2, revision: 3 };
const step = newStep([], card, '整理材料');

afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); });

it.each(['manual', 'auto'] as const)('仅按%s汇总的实际依赖显示受限草稿，版本变化或授权失败撤下正文', async mode => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const client = new BusinessWorkbenchApiClient();
  const host = document.createElement('div');
  const root = createRoot(host);
  const steps = ['距离', '气象', '汇总', '无关工作'].map((goal, i) => ({ ...step, goal, key: 's' + i,
    needs: i === 2 ? ['s0', 's1'] : [] }));
  const agent = { agent_id: 'writing', version: 2, name: '整理助手', icon: 1 };
  const group: CollaborationView = {
    group_ref: 'group', conversation_id: 'chat', created_at: '', updated_at: '', revision: 7,
    plan: { goal: '整理', mode, steps }, state: 'waiting', nodes: steps.map(({ key }, i) => ({
      key, agent, state: i === 1 ? 'failed' : i === 2 ? 'blocked' : 'completed',
      reason: i === 1 ? 'evidence_incomplete' : null, task_ref: 'task' + i, task_revision: 4, round_number: 2
    }))
  };
  let revision = 4;
  const read = vi.spyOn(client, 'taskRound').mockImplementation(async (ref, round) => {
    const failed = ref === 'task1' || ref === 'task3';
    const state = failed ? 'failed' : 'completed';
    return { task_ref: ref, round_number: round, revision, state, is_current: true,
      reason_code: failed ? 'evidence_incomplete' : null, result: { task_ref: ref, state,
        outputs: [{ kind: 'message', output_ref: 'out', markdown: ref === 'task3' ? '待核其他事项' : failed ? '气温较低' : '距离25米' }],
        limitations: failed ? ['尚未核实湿度。'] : [] } };
  });
  async function render(view: CollaborationView) {
    await act(async () => root.render(<RestrictedPreview group={{ ...view }} client={client}/>));
  }
  try {
    for (const reason of ['authorization_revoked', 'model_not_dispatched', 'user_input']) {
      await render({ ...group, nodes: group.nodes.map(node => node.reason ? { ...node, reason } : node) });
      expect(host.textContent).toBe('');
    }
    expect(read).not.toHaveBeenCalled();
    await render(group);
    expect(read.mock.calls.map(([ref]) => ref)).toEqual(['task0', 'task1']);
    expect(host.textContent).toMatch(/受限草稿.*距离25米.*气温较低.*尚未核实湿度/);
    expect(host.querySelector('a,button')).toBeNull();
    revision++;
    await render(group);
    expect(host.textContent).not.toContain('距离25米');
    revision--;
    await render(group);
    expect(host.textContent).toContain('距离25米');
    read.mockRejectedValueOnce(new Error('forbidden'));
    await render(group);
    expect(host.textContent).not.toMatch(/距离25米|气温较低/);
    if (mode === 'manual') {
      read.mockRejectedValueOnce(new Error('forbidden'));
      await render({ ...group, revision: 8, nodes: group.nodes.map(node => node.key === 's3'
        ? { ...node, state: 'failed', reason: 'evidence_incomplete' } : node) });
      expect(host.querySelector('[aria-label="受限草稿"]')?.textContent).toContain('无关工作');
      expect(host.textContent).not.toContain('气温较低');
    }
    await render({ ...group, revision: 8, nodes: group.nodes.map(node => ({ ...node, state: 'completed' })) });
    expect(host.textContent).toBe('');
  } finally { await act(async () => root.unmount()); }
});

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
