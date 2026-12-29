/** 从任务概览进入执行明细或返回概览，提供当前可读区供页面与路由用例断言。 */
import { act } from 'react';

export async function selectTaskView(host: ParentNode, label: '任务概览' | '执行记录' | '用量与配置') {
  const overview = host.querySelector<HTMLElement>('[aria-label="任务概览"]')!;
  const click = async (text: string) => {
    const button = [...host.querySelectorAll('button')].find(item => item.textContent?.trim() === text);
    if (!button) throw new Error(`找不到任务视图入口：${text}`);
    await act(async () => button.click());
  };
  if (label === '任务概览') {
    if (overview.hidden) await click('返回任务概览');
    return overview;
  }
  if (!overview.hidden) await click('查看执行详情');
  const tab = [...host.querySelectorAll<HTMLButtonElement>('[role="tab"]')].find(item => item.textContent === label)!;
  if (tab.getAttribute('aria-selected') !== 'true') await act(async () => tab.click());
  return document.getElementById(tab.getAttribute('aria-controls')!)!;
}
