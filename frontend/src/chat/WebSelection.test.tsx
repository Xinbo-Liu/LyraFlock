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

it('明确的限站指令要求逐项匹配，不自动选站，也不把举例和优先级当作强制限制', async () => {
  const { host, root, render, select, send } = setup();
  const check = async (question: string, blocked: boolean) => {
    await render({ control: undefined, question });
    expect(send().disabled, question).toBe(blocked);
  };
  try {
    await render({ control: undefined }); await select('review');
    await check('只在 guide.example.com 查发布记录', true);
    await check('- 只在 guide.example.com 查发布记录', true);
    await check('只在 `guide.example.com` 查发布记录', true);
    await check('该问题是否只在 Node.js 22 出现？', false);
    await check('仅在 README.md 里出现的选项', false);
    await check('查发布记录 -site:other.example.com', false);
    expect(host.querySelectorAll('select')[1].value).toBe('');
    for (const text of ['优先参考 guide.example.com', '不要只查 guide.example.com', '排除 site:other.example.com',
      '示例 `site:guide.example.com`', '比较 https://guide.example.com 和其他官网']) await check(text, false);
    await select('guide', 1);
    await check('核实资料 site：GUIDE.EXAMPLE.COM', false);
    await check('仅限：https://guide.example.com/docs', false);
    await check('只从 docs.guide.example.com 搜索', true);
    await check('仅查 guide.example.com、other.example.com', true);
    await check('site:guide.example.com 或 site:other.example.com', true);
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
