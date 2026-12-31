/** 完整结果只有用户展开才读取；换页失败和卸载都不能保留旧正文。 */
// @vitest-environment jsdom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { BusinessWorkbenchApiClient, BusinessWorkbenchApiError, type TaskResult, type ToolResultPage } from '../api/client';
import type { components } from '../api/schema.generated';
import { ResultCards } from './ResultCards';
import { ToolResultReader } from './ToolResultReader';

afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); document.body.replaceChildren(); });

it('首屏用一个结果区区分三份来源，展开报告只读取该绑定的目录', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const client = new BusinessWorkbenchApiClient();
  const read = vi.spyOn(client, 'toolResult').mockResolvedValue({ result_ref: 'report', tool_ref: 'reports',
    contract_ref: 'plugin.source_result.v1', data_path: ['sources'], start: 0, end_exclusive: 1,
    total: 30, has_more: true, value_json: '[{"title":"研究周报","path":["data","results",0,"table_markdown"]}]' });
  const cards: NonNullable<TaskResult['cards']> = [
    { card_ref: 'one', result_ref: 'macro', title: '运行数据', text: '', source_tool: 'macro', result_status: 'success', source_count: 1 },
    { card_ref: 'two', result_ref: 'report', title: '报告', text: '', source_tool: 'reports', result_status: 'success',
      source_count: 30, result_contract_ref: 'plugin.source_result.v1' },
    { card_ref: 'three', result_ref: 'company', title: '设备查询', text: '', source_tool: 'company', result_status: 'empty', source_count: 0 }];
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  await act(async () => root.render(<ResultCards cards={cards} client={client} conversationId="conversation" />));
  expect(host.querySelectorAll('[aria-label="查询结果"]')).toHaveLength(1);
  expect(host.textContent).toMatch(/运行数据1 份来源.*报告30 份来源.*设备查询无结果/);
  expect(read).not.toHaveBeenCalled();
  await act(async () => Array.from(host.querySelectorAll('button')).find(item => item.textContent?.startsWith('报告'))!.click());
  expect(read).toHaveBeenCalledExactlyOnceWith('conversation', 'report', ['sources'], 0, expect.any(AbortSignal), 10);
  expect(host.textContent).toContain('研究周报');
  await act(async () => root.unmount());
});

it('网页脚注只读已保存的正文和时间，不执行网页标记。失权后撤回原文和外站链接', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const client = new BusinessWorkbenchApiClient();
  const path = ['data', 'pages', 0, 'text'];
  const quote = '[原始文字](https://bad.example.com) ![跟踪](https://bad.example.com/a.png)';
  const citation = { citation_id: 'selected', source_ref: 'web_a', source_version_ref: 'snapshot_a',
    source_label: '产品说明', quote, locator: JSON.stringify({ plugin_id: 'lyra_web', locator_kind: 'plugin_result',
      result_ref: 'web_a', source_url: 'https://docs.example.com/product', queried_at: '2026-10-09T00:00:00Z',
      data_path: path, byte_start: 0, byte_end: new TextEncoder().encode(quote).length, content_kind: 'original' }) };
  const read = vi.spyOn(client, 'toolResult').mockResolvedValueOnce({ result_ref: 'web_a', tool_ref: 'web.search',
    contract_ref: 'plugin.source_result.v1', data_path: path, start: 0, end_exclusive: quote.length, total: quote.length,
    has_more: false, value_json: JSON.stringify(quote), citations: [citation] })
    .mockRejectedValueOnce(new BusinessWorkbenchApiError('已失权', 'DENIED', '', 403));
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  const invalidate = vi.fn();
  const render = (key: number) => act(async () => root.render(<ToolResultReader client={client}
    conversationId="conversation" resultRef="web_a" dataPath={['sources']} onAccessInvalidated={invalidate}
    citationRequest={{ key, citation, entry: host }} />));
  try {
    await render(1);
    expect(read).toHaveBeenCalledExactlyOnceWith('conversation', 'web_a', path, 0, expect.any(AbortSignal), 1000);
    expect(host.textContent).toContain('网页正文快照 · docs.example.com');
    expect(host.textContent).toContain(quote);
    expect(host.textContent).toContain('查询于');
    expect(host.querySelector('a[href*="bad.example.com"],img')).toBeNull();
    expect(host.querySelector('a[href="https://docs.example.com/product"]')?.getAttribute('rel')).toContain('noreferrer');
    await render(2);
    expect(invalidate).toHaveBeenCalledOnce();
    expect(host.textContent).not.toContain(quote);
    expect(host.querySelector('a[href]')).toBeNull();
  } finally { await act(async () => root.unmount()); }
});

it('异构记录直接显示服务端 JSON 文本', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const client = new BusinessWorkbenchApiClient();
  const records = Array.from({ length: 40 }, (_, index) => ({ [`字段${index}`]: index }));
  vi.spyOn(client, 'toolResult').mockResolvedValue({
    result_ref: 'result_one', contract_ref: 'result.v1', tool_ref: 'sample.query',
    data_path: ['records'], start: 0, end_exclusive: records.length, total: records.length,
    has_more: false, value_json: JSON.stringify(records)
  });
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  try {
    await act(async () => root.render(<ToolResultReader client={client} conversationId="conversation_one"
      resultRef="result_one" dataPath={['records']} />));
    await act(async () => host.querySelector<HTMLButtonElement>('button')!.click());
    expect(host.querySelectorAll('table')).toHaveLength(0);
    expect(JSON.parse(host.querySelector('pre')!.textContent!)).toEqual(records);
  } finally { await act(async () => root.unmount()); }
});

it('页过大时说明原因并允许缩小范围后重读', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const client = new BusinessWorkbenchApiClient();
  const read = vi.spyOn(client, 'toolResult')
    .mockRejectedValueOnce(new BusinessWorkbenchApiError('结果页超过大小上限，请减少每页数量。', 'REQUEST_FIELD_INVALID'))
    .mockResolvedValueOnce({ result_ref: 'result_one', contract_ref: 'result.v1', tool_ref: 'sample.query',
      data_path: ['records'], start: 0, end_exclusive: 5, total: 20, has_more: true, value_json: '[1,2,3,4,5]' });
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  try {
    await act(async () => root.render(<ToolResultReader client={client} conversationId="conversation_one"
      resultRef="result_one" dataPath={['records']} />));
    await act(async () => host.querySelector<HTMLButtonElement>('button')!.click());
    expect(host.textContent).toContain('请减少每页数量');
    const select = host.querySelector<HTMLSelectElement>('select')!;
    await act(async () => { select.value = '5'; select.dispatchEvent(new Event('change', { bubbles: true })); });
    expect(read).toHaveBeenLastCalledWith('conversation_one', 'result_one', ['records'], 0, expect.any(AbortSignal), 5);
    expect(host.textContent).toContain('预览 1–5 / 20 项');
  } finally { await act(async () => root.unmount()); }
});

it('单条超限时可以切换到更深字段并保持结果绑定', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const client = new BusinessWorkbenchApiClient();
  const path = ['records', 0, '', '字段\n'.repeat(100), ...Array<string>(9).fill('层')];
  const read = vi.spyOn(client, 'toolResult')
    .mockRejectedValueOnce(new BusinessWorkbenchApiError('单项仍超限时请选择更深的结果字段。', 'REQUEST_FIELD_INVALID'))
    .mockResolvedValueOnce({ result_ref: 'result_one', contract_ref: 'result.v1', tool_ref: 'sample.query',
      data_path: path, start: 0, end_exclusive: 2, total: 2, has_more: false, value_json: '"正文"' });
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  try {
    await act(async () => root.render(<ToolResultReader client={client} conversationId="conversation_one"
      resultRef="result_one" dataPath={['records']} />));
    await act(async () => host.querySelector<HTMLButtonElement>('button')!.click());
    expect(host.textContent).toContain('请选择更深的结果字段');
    const input = host.querySelector<HTMLInputElement>('input')!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, '[true]');
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await act(async () => [...host.querySelectorAll('button')].find(item => item.textContent === '应用路径')!.click());
    expect(host.textContent).toContain('非负序号'); expect(read).toHaveBeenCalledTimes(1);
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, JSON.stringify(path));
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await act(async () => [...host.querySelectorAll('button')].find(item => item.textContent === '应用路径')!.click());
    expect(read).toHaveBeenLastCalledWith('conversation_one', 'result_one', path,
      0, expect.any(AbortSignal), 50);
    expect(host.textContent).toContain('正文');
  } finally { await act(async () => root.unmount()); }
});

it('完整记录按显式路径分页，翻页重新核权且失败清空上一页', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const client = new BusinessWorkbenchApiClient();
  const read = vi.spyOn(client, 'toolResult').mockResolvedValueOnce({
    result_ref: 'result_one', contract_ref: 'records.result.v1', tool_ref: 'records.lookup',
    data_path: ['records'], start: 0, end_exclusive: 50, total: 51, has_more: true,
    value_json: '[{"item_code":"MR-240205","remark":"完整原记录"}]'
  }).mockRejectedValueOnce(new Error('permission_denied'));
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  const click = async (label: string) => act(async () => {
    [...host.querySelectorAll('button')].find(button => button.textContent === label)!.click();
  });
  try {
    await act(async () => root.render(<ToolResultReader client={client} conversationId="conversation_one"
      resultRef="result_one" dataPath={['records']} />));
    expect(read).not.toHaveBeenCalled();
    await click('查看完整结果');
    expect(read).toHaveBeenLastCalledWith('conversation_one', 'result_one', ['records'], 0, expect.any(AbortSignal), 50);
    expect(host.textContent).toContain('完整原记录');
    await click('下一页');
    expect(read).toHaveBeenLastCalledWith('conversation_one', 'result_one', ['records'], 50, expect.any(AbortSignal), 50);
    expect(host.textContent).not.toContain('完整原记录');
    expect(host.querySelector('[role="alert"]')).not.toBeNull();
  } finally { await act(async () => root.unmount()); }
});

it('有限卡片经真实客户端读取精确 JSON，换会话及收起清除正文', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const client = new BusinessWorkbenchApiClient();
  const records = Array.from({ length: 7 }, (_, index) => {
    const amount = index === 0 ? '9007199254740993' : index === 1 ? `1${'0'.repeat(400)}` : '0';
    return `{"remark":"完整记录${index + 1}","amount":${amount},"active":false,"note":null}`;
  });
  const page = (start: number, end: number): ToolResultPage => ({
    result_ref: 'result_one', contract_ref: 'records.result.v1', tool_ref: 'records.lookup',
    data_path: ['records'], start, end_exclusive: end, total: 7, has_more: end < 7,
    value_json: `[${records.slice(start, end).join(',')}]`
  });
  const response = (value: ToolResultPage) => new Response(JSON.stringify({
    success: true, data: value, error: null, trace_id: 'trace_result', timestamp: '2026-10-30T00:00:00Z'
  } satisfies components['schemas']['ResponseEnvelope_ToolResultPage_']), {
    status: 200, headers: { 'Content-Type': 'application/json' }
  });
  const fetcher = vi.fn<typeof fetch>().mockResolvedValueOnce(response(page(0, 5)))
    .mockResolvedValueOnce(response(page(5, 7))).mockResolvedValueOnce(response(page(0, 5)));
  vi.stubGlobal('fetch', fetcher);
  const cards: NonNullable<TaskResult['cards']> = [{ card_ref: 'card_one', title: '识别完成', text: '共7条记录',
    rows: Array.from({ length: 5 }, (_, index) => ({ remark: `预览${index + 1}` })),
    result_ref: 'result_one', result_path: ['records'] }];
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  const render = async (conversationId: string) => act(async () => root.render(
    <ResultCards cards={cards} client={client} conversationId={conversationId} />));
  const click = async (label: string) => act(async () => {
    [...host.querySelectorAll('button')].find(button => button.textContent === label)!.click();
  });
  try {
    await render('conversation_one');
    expect(host.querySelectorAll('.result-card > .table-wrap tbody tr')).toHaveLength(5);
    expect(fetcher).not.toHaveBeenCalled(); expect(host.textContent).not.toContain('完整记录');
    await click('查看完整结果');
    expect(fetcher).toHaveBeenLastCalledWith(
      '/business-workbench-api/v1/conversations/conversation_one/tool-results/result_one/read',
      expect.objectContaining({ method: 'POST', body: JSON.stringify({ data_path: ['records'], start: 0, limit: 50 }) })
    );
    expect(host.querySelector('section[aria-label="完整工具结果"] pre')!.textContent).toBe(page(0, 5).value_json);
    expect(host.textContent).toContain('预览 1–5 / 7 行');
    expect(host.textContent).toContain('9007199254740993');
    expect(host.querySelector('td.result-number')?.textContent).toBe('9007199254740993');
    expect(host.textContent).toContain(`1${'0'.repeat(400)}`);
    await click('下一页');
    expect(fetcher).toHaveBeenLastCalledWith(expect.any(String),
      expect.objectContaining({ body: JSON.stringify({ data_path: ['records'], start: 5, limit: 50 }) }));
    expect(host.textContent).toContain('完整记录7'); expect(host.textContent).not.toContain('完整记录1');
    await render('conversation_other');
    expect(host.textContent).not.toContain('完整记录'); expect(fetcher).toHaveBeenCalledTimes(2);
    await click('查看完整结果');
    expect(fetcher).toHaveBeenLastCalledWith(
      '/business-workbench-api/v1/conversations/conversation_other/tool-results/result_one/read', expect.any(Object));
    expect(host.textContent).toContain('完整记录1');
    await click('收起完整结果'); expect(host.textContent).not.toContain('完整记录');
  } finally { await act(async () => root.unmount()); }
});

it('路径换绑中止旧读取，迟到正文不能进入新路径', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const client = new BusinessWorkbenchApiClient();
  let complete!: (value: ToolResultPage) => void;
  const read = vi.spyOn(client, 'toolResult').mockImplementation(() => new Promise(resolve => { complete = resolve; }));
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  const render = async (dataPath: (string | number)[]) => act(async () => root.render(
    <ToolResultReader client={client} conversationId="conversation_one" resultRef="result_one" dataPath={dataPath} />));
  try {
    await render(['records']);
    await act(async () => host.querySelector<HTMLButtonElement>('button')!.click());
    const signal = read.mock.calls[0][4]!;
    await render(['other']); expect(signal.aborted).toBe(true);
    await act(async () => complete({ result_ref: 'result_one', contract_ref: 'records.result.v1',
      tool_ref: 'records.lookup', data_path: ['records'], start: 0, end_exclusive: 1, total: 1, has_more: false,
      value_json: '["迟到私有正文"]' }));
    expect(host.textContent).not.toContain('迟到私有正文');
    expect(host.textContent).toContain('查看完整结果'); expect(read).toHaveBeenCalledTimes(1);
  } finally { await act(async () => root.unmount()); }
});


it('单来源打开后直接展示文本表格，来源与字符计数分开且完整小结果省去分页', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const client = new BusinessWorkbenchApiClient();
  const markdown = '|设备|运行时长（小时）|\n|---|---:|\n'
    + Array.from({ length: 20 }, (_, n) => `|设备${n + 1}|7.500|`).join('\n');
  const read = vi.spyOn(client, 'toolResult').mockImplementation(async (_conversation, result, path, start = 0) => ({
    result_ref: result, tool_ref: 'equipment', contract_ref: 'plugin.source_result.v1', data_path: path, start,
    end_exclusive: path[0] === 'sources' ? 1 : markdown.length, total: path[0] === 'sources' ? 1 : markdown.length,
    has_more: false, value_json: path[0] === 'sources'
      ? '[{"title":"设备运行","path":["data","table_markdown"]}]' : JSON.stringify(markdown),
  }));
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  try {
    await act(async () => root.render(<ResultCards client={client} conversationId="conversation" cards={[
      { card_ref: 'card', title: '设备运行', text: '', result_ref: 'equipment-one', source_tool: 'equipment',
        source_count: 1, result_status: 'success', result_contract_ref: 'plugin.source_result.v1' }
    ]} />));
    await act(async () => host.querySelector<HTMLButtonElement>('button[aria-expanded]')!.click());
    expect(read).toHaveBeenCalledTimes(2);
    expect(read).toHaveBeenLastCalledWith('conversation', 'equipment-one', ['data', 'table_markdown'], 0, expect.any(AbortSignal), 1000);
    expect(host.textContent).toContain('1 份来源'); expect(host.textContent).toContain(`${markdown.length} 字符`);
    expect(host.textContent).not.toContain('20 行');
    expect(host.querySelectorAll('.result-content tbody tr')).toHaveLength(20);
    expect(host.querySelector('.result-pagination')).toBeNull();
    expect(host.querySelector('td[align="right"]')?.textContent).toBe('7.500');
  } finally { await act(async () => root.unmount()); }
});

it('从末页进入正文并调整正文分页，返回目录仍可按原页大小逐页往回读', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const client = new BusinessWorkbenchApiClient();
  const sources = Array.from({ length: 11 }, (_, index) => ({ title: `资料${index + 1}`, path: ['data', index] }));
  const body = '文'.repeat(1200);
  const read = vi.spyOn(client, 'toolResult').mockImplementation(async (_conversation, result, path, start = 0, _signal, limit = 10) => {
    const value = path[0] === 'sources' ? sources : body;
    const end = Math.min(start + limit, value.length);
    return { result_ref: result, tool_ref: 'reports', contract_ref: 'plugin.source_result.v1', data_path: path,
      start, end_exclusive: end, total: value.length, has_more: end < value.length, value_json: JSON.stringify(value.slice(start, end)) };
  });
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  const click = (text: string) => act(async () => [...host.querySelectorAll('button')].find(item => item.textContent === text)!.click());
  const pageSize = (size: string) => act(async () => {
    const select = host.querySelector('select')!; select.value = size;
    select.dispatchEvent(new Event('change', { bubbles: true }));
  });
  try {
    await act(async () => root.render(<ToolResultReader client={client} conversationId="conversation" resultRef="reports"
      dataPath={['sources']} initialLimit={10} />));
    await click('查看完整结果'); await pageSize('5'); await click('下一页'); await click('下一页');
    await act(async () => host.querySelector<HTMLButtonElement>('.source-documents button')!.click());
    await pageSize('25'); await click('下一页'); await click('选择其他来源');
    expect(read).toHaveBeenLastCalledWith('conversation', 'reports', ['sources'], 10, expect.any(AbortSignal), 5);
    expect(host.textContent).toContain('预览 11–11 / 11 份来源');
    await click('上一页'); expect(host.textContent).toContain('预览 6–10 / 11 份来源');
    await click('上一页'); expect(host.textContent).toContain('预览 1–5 / 11 份来源');
    expect(host.textContent).not.toContain('上一页');
  } finally { await act(async () => root.unmount()); }
});

it('同名来源按路径选择，引用核对后翻页、改页大小和换来源展示所选正文', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const client = new BusinessWorkbenchApiClient();
  const texts = ['甲'.repeat(1200), '文'.repeat(1000) + '后'.repeat(200)];
  const citation: NonNullable<TaskResult['citations']>[number] = {
    citation_id: 'selected', source_ref: 'reports-one', source_version_ref: 'snapshot-one',
    locator: JSON.stringify({ locator_kind: 'plugin_result', result_ref: 'reports-one', data_path: ['data', 1],
      byte_start: 0, byte_end: 3000, content_kind: 'original' }),
    quote: texts[1].slice(0, 1000), source_label: '同名报告',
  };
  const read = vi.spyOn(client, 'toolResult').mockImplementation(async (_conversation, result, path, start = 0, _signal, limit = 50) => {
    const directory = path[0] === 'sources', total = directory ? 2 : 1200, end = Math.min(total, start + limit);
    const quote = directory ? '' : texts[Number(path[1])].slice(start, end);
    return { result_ref: result, tool_ref: 'reports', contract_ref: 'plugin.source_result.v1', data_path: path,
      start, end_exclusive: end, total, has_more: end < total, value_json: directory
        ? '[{"title":"同名报告","path":["data",0]},{"title":"同名报告","path":["data",1]}]'
        : JSON.stringify(quote), citations: directory ? [] : [{ ...citation, quote,
          locator: JSON.stringify({ locator_kind: 'plugin_result', result_ref: result, data_path: path,
            byte_start: start * 3, byte_end: end * 3, content_kind: 'original' }) }] };
  });
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  const entry = document.createElement('button'); document.body.append(entry);
  const render = async (key?: number) => act(async () => root.render(<ToolResultReader client={client} conversationId="conversation"
    resultRef="reports-one" dataPath={['sources']} label="查询报告" initialLimit={10}
    citationRequest={key ? { citation, entry, key } : null} onCitationClose={() => entry.focus()} />));
  const click = async (text: string) => act(async () => [...host.querySelectorAll('button')]
    .find(button => button.textContent === text)!.click());
  try {
    await render();
    await act(async () => host.querySelector<HTMLButtonElement>('button[aria-expanded]')!.click());
    await act(async () => host.querySelectorAll<HTMLButtonElement>('.source-documents button')[1].click());
    await render(1);
    expect(host.querySelector('.result-content--cited')).not.toBeNull();
    expect(host.textContent).toContain('预览 1–1000 / 1200 字符');
    await click('下一页');
    expect(host.querySelector('.result-content')!.textContent).toContain('后'.repeat(200));
    expect(host.querySelector('.result-citation-excerpt')).toBeNull();
    await click('上一页');
    expect(host.querySelector('.result-content--cited')).not.toBeNull();
    await act(async () => {
      const select = host.querySelector<HTMLSelectElement>('select')!;
      select.value = '5'; select.dispatchEvent(new Event('change', { bubbles: true }));
    });
    expect(host.querySelector('button[aria-expanded]')?.getAttribute('aria-expanded')).toBe('true');
    expect(read).toHaveBeenLastCalledWith('conversation', 'reports-one', ['data', 1], 0, expect.any(AbortSignal), 5);
    expect(host.textContent).toContain('预览 1–5 / 1200 字符');
    expect(host.querySelector('.result-content .markdown-body')!.textContent?.trim()).toBe('文'.repeat(5));
    expect(host.querySelectorAll('.source-documents')).toHaveLength(0);
    await render(2);
    expect(host.querySelector('.result-citation-excerpt')).not.toBeNull();
    await click('选择其他来源');
    await act(async () => host.querySelectorAll<HTMLButtonElement>('.source-documents button')[0].click());
    expect(read).toHaveBeenLastCalledWith('conversation', 'reports-one', ['data', 0], 0, expect.any(AbortSignal), 1000);
    expect(host.querySelector('.result-content .markdown-body')!.textContent?.trim()).toBe('甲'.repeat(1000));
    expect(host.querySelector('.result-citation-excerpt')).toBeNull();
    expect(host.querySelector('.result-content--cited')).toBeNull();
    await click('关闭引用核对');
    expect(document.activeElement).toBe(entry);
  } finally { await act(async () => root.unmount()); }
});
