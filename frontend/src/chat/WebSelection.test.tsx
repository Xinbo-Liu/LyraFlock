/** 每次授权只覆盖原主体、资料和前台目标，站点变化不能提升授权范围。 */
// @vitest-environment jsdom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import type { ConversationTaskControl, WebCapabilities } from '../api/client';
import { useWebSelection } from './WebSelection';

const capabilities: WebCapabilities = { policy_ref: 'policy', provider: 'Tavily', review: true, auto: true,
  sites: [{ site_ref: 'guide', host: 'guide.example.com' }], notice: '留存说明' };
const control: ConversationTaskControl = { version: 'version_a', current_task: {
  goal: '原来的任务', task_ref: 'task_a', revision: 2, round_number: 1, state: 'running'
} };
type Selection = Parameters<typeof useWebSelection>[0];
function Panel(props: Selection) {
  const { settings, label, blocked } = useWebSelection(props);
  return <>{settings}<output>{label}</output><button id="send" disabled={Boolean(blocked)}>提交</button></>;
}

function setup() {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  const render = (overrides: Partial<Selection> = {}) => act(async () => root.render(
    <Panel owner="account_A" scope="materials_A" access="auto" capabilities={capabilities}
      control={control} version="version_a" disabled={false} {...overrides} />));
  const select = (value: string, index = 0) => act(async () => {
    const control = host.querySelectorAll('select')[index];
    control.value = value; control.dispatchEvent(new Event('change', { bubbles: true }));
  });
  const send = () => host.querySelector<HTMLButtonElement>('#send')!;
  return { root, host, render, select, send };
}
afterEach(() => { vi.unstubAllGlobals(); document.body.replaceChildren(); });

it('替代活动任务前必须确认，前台版本、模式或站点变化后重新确认', async () => {
  const { host, root, render, select, send } = setup();
  const confirm = () => act(async () => host.querySelector('input')!.click());
  try {
    await render(); await select('review');
    expect(host.textContent).toContain('原来的任务');
    expect(send().disabled).toBe(true);
    await confirm();
    expect(send().disabled).toBe(false);
    await select('guide', 1);
    expect(send().disabled).toBe(true);
    await confirm(); await select('auto');
    expect(send().disabled).toBe(true);
    await confirm(); await render({ version: 'version_b' });
    expect(send().disabled).toBe(true);
  } finally { await act(async () => root.unmount()); }
});

it('资料变化后即使恢复原值也不重用授权，切换主体清空，智能体上限只收紧可选项', async () => {
  const { host, root, render, select, send } = setup();
  try {
    await render(); await select('auto'); await render({ scope: 'materials_B' }); await render();
    expect(host.querySelector('output')?.textContent).toContain('待重新选择');
    expect(send().disabled).toBe(true);
    await render({ owner: 'account_B', access: 'review' });
    expect(host.querySelector('select')!.value).toBe('off');
    expect(host.querySelector('option[value="auto"]')).toBeNull();
    await render({ access: 'off' });
    expect(host.querySelector('fieldset')).toBeNull();
  } finally { await act(async () => root.unmount()); }
});
