/** 验证协作组的受理、决策与失效处理，不允许旧状态覆盖当前会话。 */
// @vitest-environment jsdom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { BusinessWorkbenchApiClient, type AgentCard, type CollaborationCreate } from '../api/client';
import { mockBroadcastChannels, mockDialogMethods } from '../shared/browser.test-support';
import { CollaborationHub } from './CollaborationHub';
import { newStep, prepareSteps, validPlan } from './plan';

const profile = { name: '整理助手', description: '整理资料' };
const card: AgentCard = { agent_id: 'writing', scope: 'platform', can_use: true, can_manage: false, enabled: true,
  favorite: false, organization_ref: null, owner_ref: null, last_used_at: null, profile, published_profile: profile,
  version: 2, published_version: 2, revision: 3 };
const step = newStep([], card, '整理材料');
const autoCard: AgentCard = { ...card, published_profile: { ...profile, collaboration: 'auto' } };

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

async function typeText(label: string, value: string) {
  const textarea = document.querySelector<HTMLTextAreaElement>(`textarea[aria-label="${label}"]`)!;
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(textarea, value);
    textarea.dispatchEvent(new Event('input', { bubbles: true }));
  });
}

const report = { ...autoCard, agent_id: 'report' };
const objective = '本周二核对目录，周五更新借阅指南。请面向新员工整理这两项安排，交付可下载的 Markdown 文件';
const first = { ...newStep([], autoCard, '整理两项安排，周二核对目录，周五更新借阅指南'), attachment_refs: [] };
const last = { ...newStep([first], report, '汇总'), needs: [first.key], attachment_refs: [] };
const preview = { mode: 'auto' as const, goal: objective, steps: [first, last] };

async function openPreview(withFile = false) {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  mockDialogMethods(); mockBroadcastChannels();
  const client = new BusinessWorkbenchApiClient();
  vi.spyOn(client, 'createConversation').mockResolvedValue({ conversation_id: 'conv' } as Awaited<ReturnType<typeof client.createConversation>>);
  const files = withFile ? [{ key: 'f', filename: '指南.pdf', uploaded: { conversationId: 'conv', attachmentRef: 'guide' } }] : [];
  const selected = withFile ? { ...preview, steps: [{ ...first, attachment_refs: ['guide'] }, last] } : preview;
  const plan = vi.spyOn(client, 'planCollaboration').mockResolvedValue({ status: 'planned', plan: selected });
  const start = vi.spyOn(client, 'startCollaboration').mockRejectedValue(new TypeError('网络已断开'));
  const root = createRoot(document.createElement('div'));
  const render = (cards: AgentCard[], mode: 'auto' | 'manual' = 'auto') => act(async () => root.render(
    <CollaborationHub client={client} open conversationId="" cards={cards} mode={mode}
    resources={{ files }} input={objective} onClose={vi.fn()} onChanged={vi.fn()} onWaiting={vi.fn()}
    onCreated={vi.fn()} onOpen={vi.fn()}/>));
  await render([autoCard, report]);
  await click('自动协作');
  if (withFile) await act(async () => document.querySelector<HTMLInputElement>('.coop-step:nth-of-type(2) input')!.click());
  await act(async () => document.querySelector<HTMLInputElement>('.coop-execute input')!.click());
  await click('仅生成计划');
  expect(plan.mock.calls[0][1]).toMatchObject({ goal: objective, execute: false, attachment_refs: selected.steps[0].attachment_refs });
  expect(start).not.toHaveBeenCalled();
  return { plan, start, root, render };
}

it('原样确认自动预览时保留受众和文件目标，重传沿用创建操作号且不再规划', async () => {
  const { plan, start, root } = await openPreview();
  try {
    await click('开始协作');
    await click('开始协作');
    expect(plan).toHaveBeenCalledTimes(1);
    expect(start).toHaveBeenCalledTimes(2);
    const command = start.mock.calls[0][1];
    expect(command).toEqual({ ...preview, operation_id: expect.any(String) });
    expect(command.operation_id).not.toBe(plan.mock.calls[0][1].operation_id);
    expect(start.mock.calls[1][1]).toEqual(command);
  } finally { await act(async () => root.unmount()); }
});

it.each(['空白调整', '重新规划失败'])('%s后重传同一份预览，仍沿用自动模式和原操作号', async scenario => {
  const { plan, start, root } = await openPreview();
  try {
    await click('开始协作');
    if (scenario === '空白调整') await typeText('步骤 2 任务', ' 汇总 ');
    else {
      plan.mockResolvedValueOnce({ status: 'manual', reason: 'model_unavailable' });
      await click('自动协作');
      await click('仅生成计划');
      await click('手动编排');
    }
    await click('开始协作');
    expect(start.mock.calls[1][1]).toEqual(start.mock.calls[0][1]);
    expect(start.mock.calls[1][1].mode).toBe('auto');
  } finally { await act(async () => root.unmount()); }
});

it('预览中重复选择同一份原件，提示与实际提交均保持自动模式', async () => {
  const { start, root } = await openPreview(true);
  try {
    await click('开始协作');
    const local = [...document.querySelectorAll<HTMLLabelElement>('[aria-label="步骤 1"] label')]
      .find(label => label.textContent === '指南.pdf');
    await act(async () => local!.click());
    expect(document.querySelector('.coop-form > small')?.textContent).toContain('按协作目标自动执行');
    await click('开始协作');
    expect(start.mock.calls[1][1]).toEqual(start.mock.calls[0][1]);
  } finally { await act(async () => root.unmount()); }
});

it('改成只发团队消息时按新目标和末步手动执行，保留原依赖', async () => {
  const { plan, start, root } = await openPreview();
  try {
    const goal = '给内部团队写一条群消息，列出周二和周五两项安排，只在聊天中回复，不生成文件';
    await typeText('协作目标', goal);
    await typeText('步骤 2 任务', goal);
    await click('开始协作');
    expect(plan).toHaveBeenCalledTimes(1);
    const command = start.mock.calls[0][1];
    expect(command.mode).toBe('manual');
    expect(command.goal).toBe(goal);
    expect(command.steps).toEqual([first, { ...last, goal }]);
  } finally { await act(async () => root.unmount()); }
});

it.each(['协作目标', '步骤 2 任务', '原附件'])('只改%s也按手动分工提交新操作', async field => {
  const { start, root } = await openPreview(field === '原附件');
  try {
    await click('开始协作');
    expect(start.mock.calls[0][1].mode).toBe('auto');
    if (field === '原附件') await act(async () => document.querySelector<HTMLInputElement>('.coop-options input')!.click());
    else await typeText(field, '面向同事汇总安排');
    await click('开始协作');
    const command = start.mock.calls[1][1];
    expect(command.mode).toBe('manual');
    expect(command.operation_id).not.toBe(start.mock.calls[0][1].operation_id);
    if (field === '原附件') expect(command.steps[0].attachment_refs).toEqual([]);
  } finally { await act(async () => root.unmount()); }
});

it('预览后自动协作停用或角色权限收紧时，不能静默切换成手动提交', async () => {
  const { start, render, root } = await openPreview();
  try {
    await render([autoCard, report], 'manual');
    await click('开始协作');
    expect(document.querySelector('[role="alert"]')?.textContent).toContain('自动协作已停用');
    await render([card, report]);
    await click('开始协作');
    expect(document.querySelector('[role="alert"]')?.textContent).toContain('重新选择');
    expect(start).not.toHaveBeenCalled();
  } finally { await act(async () => root.unmount()); }
});

it('预览后返回自动协作再编排，目标和补充内容只合并一次', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  mockDialogMethods(); mockBroadcastChannels();
  const client = new BusinessWorkbenchApiClient();
  vi.spyOn(client, 'createConversation').mockResolvedValue({ conversation_id: 'conv' } as Awaited<ReturnType<typeof client.createConversation>>);
  const goal = step.goal + '\n补充问题：给谁看？\n用户补充：新同事';
  const plan = vi.spyOn(client, 'planCollaboration')
    .mockResolvedValueOnce({ status: 'clarification', question: '给谁看？' })
    .mockResolvedValue({ status: 'planned', plan: { mode: 'auto', goal, steps: [step] } });
  const start = vi.spyOn(client, 'startCollaboration').mockRejectedValue(new TypeError('网络已断开'));
  const root = createRoot(document.createElement('div'));
  try {
    await act(async () => root.render(<CollaborationHub client={client} open conversationId="" cards={[autoCard]}
      resources={{ files: [] }} input={step.goal} onClose={vi.fn()} onChanged={vi.fn()} onWaiting={vi.fn()}
      onCreated={vi.fn()} onOpen={vi.fn()}/>));
    await click('自动协作');
    await act(async () => document.querySelector<HTMLInputElement>('.coop-execute input')!.click());
    await click('仅生成计划');
    const submit = document.querySelector<HTMLButtonElement>('.coop-footer button.control--primary')!;
    expect(submit.disabled).toBe(true);
    await act(async () => submit.click());
    expect(plan).toHaveBeenCalledTimes(1);
    await typeText('补充规划信息', '新同事');
    await click('仅生成计划');
    expect(document.querySelector<HTMLTextAreaElement>('[aria-label="协作目标"]')?.value).toBe(step.goal);
    await click('自动协作');
    await click('仅生成计划');
    await click('开始协作');
    expect(plan.mock.calls.map(([, body]) => body.goal)).toEqual([step.goal, goal, goal]);
    expect(plan.mock.calls.every(([, command]) => command.execute === false)).toBe(true);
    expect(start.mock.calls[0][1]).toMatchObject({ mode: 'auto', goal });
    await typeText('补充规划信息', '内部团队');
    await click('开始协作');
    expect(start.mock.calls[1][1]).toMatchObject({ mode: 'manual', goal: goal.replace('新同事', '内部团队') });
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
    expect(received[0].mode).toBe('manual');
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
