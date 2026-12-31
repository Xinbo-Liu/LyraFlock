/** 验证协作组的受理、决策与失效处理，不允许旧状态覆盖当前会话。 */
// @vitest-environment jsdom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { BusinessWorkbenchApiClient, type AgentCard, type CollaborationCreate, type CollaborationDetail,
  type CollaborationView } from '../api/client';
import { mockBroadcastChannels, mockDialogMethods } from '../shared/browser.test-support';
import { planIssue } from './AutoPlanForm';
import { CollaborationHub } from './CollaborationHub';
import { GroupBoard } from './GroupBoard';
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

it('自动编排刷新后仍能取消已不可见的历史结果，移除前不再展示原任务内容', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  mockDialogMethods(); mockBroadcastChannels();
  const client = new BusinessWorkbenchApiClient();
  vi.spyOn(client, 'collaborations').mockResolvedValue({ items: [] });
  const source = {
    task_ref: 'task_previous', conversation_id: 'conv', state: 'completed' as const, goal: '原件归档名单',
    round_number: 2, revision: 5, model_calls: 1, tool_calls: 0, created_at: '2026-12-01', updated_at: '2026-12-01'
  };
  const tasks = vi.spyOn(client, 'tasks').mockResolvedValue({ items: [
    { ...source, task_ref: 'task_restricted', goal: '缺少必需输入的旧结果', required_missing: true },
    { ...source, required_missing: false },
  ] });
  const plan = vi.spyOn(client, 'planCollaboration').mockResolvedValue({ status: 'manual', reason: 'model_unavailable' });
  const root = createRoot(document.createElement('div'));
  const render = (open: boolean) => act(async () => root.render(
    <CollaborationHub client={client} open={open} conversationId="conv" cards={[autoCard]}
      resources={{ files: [] }} input={step.goal} onClose={vi.fn()} onChanged={vi.fn()}
      onWaiting={vi.fn()} onCreated={vi.fn()} onOpen={vi.fn()}/>));
  const checkbox = () => document.querySelector<HTMLInputElement>('.coop-auto .coop-options input')!;
  try {
    await render(true);
    await click('自动协作');
    expect(document.querySelectorAll('.coop-auto .coop-options input')).toHaveLength(1);
    expect(document.querySelector('.coop-auto .coop-options')?.textContent).toContain('原件归档名单');
    await act(async () => checkbox().click());
    expect(checkbox().checked).toBe(true);
    await render(false);
    let finish!: () => void;
    tasks.mockReturnValueOnce(new Promise(resolve => { finish = () => resolve({ items: [] }); }));
    await render(true);
    const panel = () => document.querySelector('.coop-auto .coop-options')?.textContent;
    expect(panel()).not.toContain('原件归档名单');
    await act(async () => finish());
    expect(panel()).toContain('第 2 轮 · 修订 5');
    expect(panel()).not.toContain('原件归档名单');
    await act(async () => checkbox().click());
    await click('生成并执行');
    expect(plan.mock.calls[0][1].sources).toEqual([]);
  } finally { await act(async () => root.unmount()); }
});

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

it.each([
  ['authorization_revoked', '等待权限恢复'], ['collaboration_input_unavailable', '等待资料恢复']
])('原任务暂不可读时不引导补答，仍可停止原分支 %s', async (reason, label) => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const view: CollaborationView = {
    conversation_id: 'conv', group_ref: 'group_test', state: 'waiting', revision: 4,
    created_at: '2026-12-01', updated_at: '2026-12-01', plan: { goal: step.goal, steps: [step] },
    nodes: [{ key: step.key, agent: { ...step.agent, name: profile.name, icon: 1 }, task_ref: 'task_previous',
      state: 'waiting', reason, actions: ['stop_step'] }]
  };
  const container = document.createElement('div');
  const root = createRoot(container);
  try {
    await act(async () => root.render(<GroupBoard group={view} busy={false} onControl={vi.fn()} onOpen={vi.fn()}/>));
    expect(container.textContent).toContain(label);
    expect(container.textContent).toContain('停止此项');
    expect(container.textContent).not.toMatch(/前往补答|查看任务/);
  } finally { await act(async () => root.unmount()); }
});

it('调整自动组只提供自动角色，输入区已无资料时仍可取消原步骤选材', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  mockDialogMethods(); mockBroadcastChannels();
  const client = new BusinessWorkbenchApiClient();
  const manual = { ...card, agent_id: 'manual' };
  const view: CollaborationView = {
    conversation_id: 'conv', group_ref: 'group_test', state: 'waiting', revision: 4,
    created_at: '2026-12-01', updated_at: '2026-12-01',
    plan: { goal: step.goal, mode: 'auto', steps: [{ ...step, knowledge: { space_ref: 'old_space' } }] },
    nodes: [{ key: step.key, agent: { ...step.agent, name: profile.name, icon: 1 },
      state: 'failed', reason: 'agent_knowledge_denied', actions: ['revise'] }]
  };
  vi.spyOn(client, 'collaborations').mockResolvedValue({ items: [view] });
  vi.spyOn(client, 'tasks').mockResolvedValue({ items: [] });
  const control = vi.spyOn(client, 'controlCollaboration').mockResolvedValue(view);
  const root = createRoot(document.createElement('div'));
  try {
    await act(async () => root.render(<CollaborationHub client={client} open conversationId="conv" cards={[manual, autoCard]}
      resources={{ files: [] }} input="" onClose={vi.fn()} onChanged={vi.fn()} onWaiting={vi.fn()}
      onCreated={vi.fn()} onOpen={vi.fn()}/>));
    await click('调整此步');
    const select = document.querySelector<HTMLSelectElement>('[aria-label="步骤 1 智能体"]')!;
    expect([...select.options].map(option => option.value)).toEqual([autoCard.agent_id]);
    const option = [...document.querySelectorAll<HTMLLabelElement>('.coop-options label')]
      .find(label => label.textContent?.includes('保留本步资料设置'));
    await act(async () => option!.click());
    await click('保存并执行');
    expect(control.mock.calls[0][2]).toMatchObject({ action: 'revise', replacement: { knowledge: null } });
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
