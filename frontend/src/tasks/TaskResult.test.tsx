/** 验证草稿呈现计时和已发布输出的操作、反馈与读取边界。 */
// @vitest-environment jsdom
import { performance as nativePerformance } from 'node:perf_hooks';
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { BusinessWorkbenchApiClient, BusinessWorkbenchApiError, type ToolResultPage } from '../api/client';
import type { Citation } from '../knowledge/sourceLocation';
import { PublishedOutput } from './PublishedOutput';
import { TaskAnswerDraft, TaskResult } from './TaskResult';

const domMeasure = 'lyraflock.answer.first_dom_commit';
const frameMeasure = 'lyraflock.answer.first_animation_frame';

function setup() {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.stubGlobal('performance', nativePerformance);
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host);
  const frames: FrameRequestCallback[] = [];
  vi.stubGlobal('requestAnimationFrame', vi.fn((callback: FrameRequestCallback) => frames.push(callback)));
  const cancel = vi.fn(); vi.stubGlobal('cancelAnimationFrame', cancel);
  return { root, host, frames, cancel };
}

afterEach(() => {
  nativePerformance.clearMeasures(domMeasure); nativePerformance.clearMeasures(frameMeasure);
  vi.restoreAllMocks(); vi.unstubAllGlobals(); document.body.replaceChildren();
});

it('回答直接显示正文与脚注，启用核对后各项标注自己的来源，同轮计算只显示一次', async () => {
  const { root, host } = setup();
  const result = {
    task_ref: 'task_mixed', state: 'completed' as const,
    outputs: [{ kind: 'document' as const, output_ref: 'doc', title: '响应说明',
      markdown: '# 响应说明\n\n当前系统实测延迟为 2 s。\n\n材料披露延迟为 5 s。[^1]\n\n示例 `[^1]`。' },
      { kind: 'message' as const, output_ref: 'note', markdown: '附言中的字面编号 [^1]。' }],
    citations: [{ citation_id: 'first:1', source_ref: 'file', source_version_ref: 'v1', locator: '第 2 页' }],
    output_evidence: { doc: { citation_numbers: [1], limitation_indexes: [] } },
    calculations: [{ calculation_ref: 'calculation_1', value: '10', unit: 's' }],
  };
  try {
    await act(async () => root.render(<TaskResult result={result} compact />));
    expect(host.textContent).not.toContain('核对正文依据');
    await act(async () => root.render(<TaskResult result={result} />));
    expect(host.querySelector('[data-output-ref="doc"] > header')?.nextElementSibling?.classList.contains('markdown-body')).toBe(true);
    expect(host.querySelector('a[href="#citation-1"]')?.textContent).toBe('[1]');
    expect(host.textContent).not.toContain('本区块未附行内来源');
    expect(host.textContent).not.toContain('10 s');
    await act(async () => root.render(<TaskResult result={result} inspectSources />));
    const passages = Array.from(host.querySelectorAll('.markdown-block'));
    expect(passages.find(block => block.textContent?.includes('当前系统'))?.textContent).toContain('本区块未附行内来源');
    expect(passages.find(block => block.textContent?.includes('材料披露'))?.textContent).toContain('本区块行内来源 [1]');
    expect(passages.find(block => block.textContent?.includes('示例'))?.textContent).toContain('本区块未附行内来源');
    expect(passages.find(block => block.textContent?.includes('附言'))?.textContent).toContain('本区块未附行内来源');
    expect(host.textContent?.match(/10 s/g)).toHaveLength(1);
    expect(host.querySelector('[data-output-ref="doc"]')?.textContent).not.toContain('10 s');
  } finally { await act(async () => root.unmount()); }
});

it('无接收证据的草稿不补计时，首段提交与动画帧各留一条有界样本', async () => {
  const { root, host, frames } = setup();
  try {
    await act(async () => root.render(<TaskAnswerDraft text="共享草稿快照" />));
    expect(performance.getEntriesByName(domMeasure)).toHaveLength(0);
    const observation = { receivedAt: performance.now() };
    await act(async () => root.render(<TaskAnswerDraft text="本次接收正文" observation={observation} />));
    const committed = performance.getEntriesByName(domMeasure)[0];
    expect(committed.startTime).toBe(observation.receivedAt);
    expect(committed.duration).toBeGreaterThanOrEqual(0);
    await act(async () => root.render(<TaskAnswerDraft text="本次接收正文和后续分片" observation={observation} />));
    expect(performance.getEntriesByName(domMeasure)[0]).toBe(committed);
    expect(frames).toHaveLength(1);
    await act(async () => frames[0](performance.now()));
    const frame = performance.getEntriesByName(frameMeasure)[0];
    expect(frame.startTime).toBe(observation.receivedAt);
    expect(frame.duration).toBeGreaterThanOrEqual(committed.duration);
    await act(async () => root.render(<TaskAnswerDraft text="另一尝试的正文" observation={{ ...observation }} />));
    expect(performance.getEntriesByName(domMeasure)).toHaveLength(1);
    expect(performance.getEntriesByName(domMeasure)[0]).not.toBe(committed);
    await act(async () => frames[1](performance.now()));
    expect(performance.getEntriesByName(frameMeasure)).toHaveLength(1);
    vi.mocked(requestAnimationFrame).mockImplementationOnce(() => { throw new Error('frame unavailable'); });
    await act(async () => root.render(<TaskAnswerDraft text="计时不可用时仍展示正文" observation={{ ...observation }} />));
    expect(host.querySelector('[aria-label="生成中的回答"]')?.textContent?.trim()).toBe('计时不可用时仍展示正文');
  } finally { await act(async () => root.unmount()); }
});

it('正文撤下和组件卸载取消待测动画帧，重放正文不沿用旧首段时间', async () => {
  const { root, host, frames, cancel } = setup();
  try {
    await act(async () => root.render(<TaskAnswerDraft text="原尝试正文" observation={{ receivedAt: performance.now() }} />));
    await act(async () => root.render(<TaskAnswerDraft text="" observation={null} />));
    expect(cancel).toHaveBeenCalledWith(1);
    expect(host.textContent).toBe('');
    await act(async () => root.render(<TaskAnswerDraft text="重放的草稿" observation={null} />));
    expect(frames).toHaveLength(1);
    await act(async () => root.render(<TaskAnswerDraft text="新尝试正文" observation={{ receivedAt: performance.now() }} />));
    expect(frames).toHaveLength(2);
    cancel.mockImplementation(() => { throw new Error('frame cancellation unavailable'); });
  } finally { await act(async () => root.unmount()); }
  expect(cancel).toHaveBeenCalledWith(2);
  frames[1](performance.now());
  expect(performance.getEntriesByName(frameMeasure)).toHaveLength(0);
});


it.each(['writeText', 'write'] as const)('文件解码完成后换号，%s 不接收迟到正文', async method => {
  const { host, root } = setup(), client = new BusinessWorkbenchApiClient();
  const writeText = vi.fn();
  const write = vi.fn(async ([item]: { text: Promise<string> }[]) => { writeText(await item.text); });
  if (method === 'write') vi.stubGlobal('ClipboardItem', class {
    text: Promise<string>;
    constructor(data: Record<string, Promise<string>>) { this.text = data['text/plain']; }
  });
  Object.defineProperty(navigator, 'clipboard', { configurable: true,
    value: method === 'writeText' ? { writeText } : { write } });
  let finish!: (buffer: ArrayBuffer) => void;
  const bytes = new File(['原账户正文'], '报告.md', { type: 'text/markdown' });
  const decode = vi.spyOn(bytes, 'arrayBuffer').mockImplementation(() => new Promise(resolve => { finish = resolve; }));
  vi.spyOn(client, 'taskOutputFile').mockResolvedValue(bytes);
  try {
    await act(async () => root.render(<PublishedOutput client={client} taskRef="task_one" roundNumber={1}
      output={{ kind: 'document', output_ref: 'out_report', title: '报告', markdown: '# 报告' }}
      formats={[{ extension: 'md', label: 'Markdown' }]} stage={false} />));
    await act(async () => host.querySelector<HTMLButtonElement>('[aria-label="复制文档"]')!.click());
    expect(decode).toHaveBeenCalledOnce();
    await act(async () => {
      finish(new TextEncoder().encode('原账户正文').buffer);
      queueMicrotask(() => client.clearSession());
    });
    expect(writeText).not.toHaveBeenCalled();
  } finally { await act(async () => root.unmount()); }
});

it.each(['download', 'preview'] as const)('文件读取完成后换号，%s 不执行迟到操作', async action => {
  const { host, root } = setup(), client = new BusinessWorkbenchApiClient();
  const file = new File(['原账户正文'], '报告.md', { type: 'text/markdown' });
  let finish!: () => void;
  if (action === 'download') {
    vi.spyOn(client, 'taskOutputFile').mockImplementation(() => new Promise(resolve => { finish = () => resolve(file); }));
  } else {
    vi.spyOn(client, 'taskOutputFile').mockResolvedValue(file);
    vi.spyOn(file, 'arrayBuffer').mockImplementation(() => new Promise(resolve => {
      finish = () => resolve(new TextEncoder().encode('原账户正文').buffer);
    }));
  }
  const createUrl = vi.fn(); vi.stubGlobal('URL', { createObjectURL: createUrl, revokeObjectURL: vi.fn() });
  try {
    await act(async () => root.render(<PublishedOutput client={client} taskRef="task_one" roundNumber={1}
      output={{ kind: 'document_reference', output_ref: 'out_report', title: '报告',
        source: { task_ref: 'task_original', round_number: 1, output_ref: 'original' } }}
      formats={[{ extension: 'md', label: 'Markdown' }]} stage={false} />));
    await act(async () => [...host.querySelectorAll('button')].find(button => button.textContent ===
      (action === 'download' ? '下载 Markdown' : '预览原报告'))!.click());
    await act(async () => { finish(); queueMicrotask(() => client.clearSession()); });
    expect(createUrl).not.toHaveBeenCalled();
    expect(host.querySelector('.markdown-body')).toBeNull();
  } finally { await act(async () => root.unmount()); }
});


it('两个发布地址使用同一输出编号时，后一个地址不接收前一次预览', async () => {
  const { root, host } = setup(), client = new BusinessWorkbenchApiClient();
  const bytes = new File(['# 旧报告'], '报告.md');
  let finish!: (buffer: ArrayBuffer) => void;
  vi.spyOn(bytes, 'arrayBuffer').mockImplementation(() => new Promise(resolve => { finish = resolve; }));
  vi.spyOn(client, 'taskOutputFile').mockResolvedValue(bytes);
  function view(taskRef: string, roundNumber: number) {
    return <TaskResult client={client} roundNumber={roundNumber} result={{
      task_ref: taskRef, state: 'completed',
      outputs: [{ kind: 'document_reference', output_ref: 'link', title: '报告',
        source: { task_ref: 'task_original', round_number: 1, output_ref: 'original' } }],
      available_formats: { link: [{ extension: 'md', label: 'Markdown' }] }
    }} />;
  }
  try {
    await act(async () => root.render(view('task_first', 1)));
    const toggle = () => host.querySelector<HTMLButtonElement>('[aria-expanded]')!;
    await act(async () => toggle().click());
    expect(toggle().disabled).toBe(true);
    await act(async () => root.render(view('task_next', 2)));
    await act(async () => finish(new TextEncoder().encode('# 旧报告').buffer));
    expect(host.querySelector('.markdown-body')).toBeNull();
    expect(toggle().disabled).toBe(false);
  } finally { await act(async () => root.unmount()); }
});


it('长报告先显示已登记的文件操作，各项输出保留自己的格式集', async () => {
  const { host, root } = setup(), client = new BusinessWorkbenchApiClient();
  const note = '简短说明。\r\n';
  const writeText = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
  try {
    await act(async () => root.render(<TaskResult client={client} roundNumber={1} result={{
      task_ref: 'task_report', state: 'completed',
      outputs: [{ kind: 'message', output_ref: 'note', markdown: note },
        { kind: 'document', output_ref: 'report', title: '市场报告',
          markdown: '前言保留。\n\n[市场报告](https://example.org)\n===\n\n## 市场报告\n\n正文。' },
        { kind: 'document', output_ref: 'code', title: '运行示例', markdown: '```python\nprint(1)\n```' }],
      available_formats: { note: [{ extension: 'md', label: 'Markdown' }],
        report: [{ extension: 'md', label: 'Markdown' }, { extension: 'pdf', label: 'PDF' }], code: [{ extension: 'text', label: '文本' }] }
    }} />));
    const [message, report, code] = host.querySelectorAll('.published-output');
    expect(message.querySelector('summary')?.textContent).toBe('说明操作');
    expect(message.querySelector('details')?.hasAttribute('open')).toBe(false);
    expect(message.querySelector('[aria-label="复制说明"]')).not.toBeNull();
    const blockCopy = message.querySelector<HTMLButtonElement>('[aria-label="复制区块"]');
    expect(blockCopy).not.toBeNull();
    await act(async () => blockCopy!.click());
    expect(writeText).toHaveBeenLastCalledWith(note);
    expect(report.firstElementChild?.querySelector('h4')?.textContent).toBe('市场报告');
    expect(report.querySelector('.output-heading .output-actions')).not.toBeNull();
    const formats = report.querySelector<HTMLDetailsElement>('.output-actions details')!;
    expect(formats.open).toBe(false);
    expect(formats.querySelector('summary')?.textContent).toBe('下载');
    await act(async () => formats.querySelector('summary')!.click());
    expect(formats.open).toBe(true);
    expect([...report.querySelectorAll('.output-actions button')].map(button => button.textContent))
      .toEqual(['复制文档', '下载 Markdown', '下载 PDF']);
    expect(code.querySelector('.output-actions details')).toBeNull();
    expect(report.querySelector('h1')?.textContent).toBe('市场报告');
    expect(report.querySelector('h1 a')?.getAttribute('href')).toBe('https://example.org');
    expect(report.querySelector('h2')?.textContent).toBe('市场报告');
    expect(report.querySelector('.markdown-body')?.textContent).toContain('前言保留。');
    expect(code.querySelector('h4')?.textContent).toBe('运行示例');
    expect(code.querySelector('pre code')?.textContent).toBe('print(1)\n');
    expect([...code.querySelectorAll('.output-actions button')].map(button => button.textContent)).toEqual(['下载 文本']);
  } finally { await act(async () => root.unmount()); }
});

it('附言保留字面编号，文档只显示所选来源的原编号与限制', async () => {
  const { host, root } = setup();
  const citation = { citation_id: 'first:1', source_ref: 'file', source_version_ref: 'version',
    source_label: '年报原件', locator: '第 2 页', quote: '原文一' };
  try {
    await act(async () => root.render(<TaskResult roundNumber={1} result={{
      task_ref: 'task_report', state: 'completed',
      outputs: [{ kind: 'message', output_ref: 'note', markdown: '附言字面[^1]。' },
        { kind: 'document', output_ref: 'report', title: '核查报告', markdown: '采用第二处原文。[^2]' }],
      citations: [citation, { ...citation, citation_id: 'second:1', locator: '第 18 页', quote: '原文二' }],
      limitations: ['未采用的限制', '限于已披露材料'],
      output_evidence: { note: { citation_numbers: [], limitation_indexes: [] },
        report: { citation_numbers: [2], limitation_indexes: [1] } },
    }} />));
    const [note, report] = host.querySelectorAll('.published-output');
    expect(note.textContent).toContain('附言字面[^1]。');
    expect(note.querySelector('a')).toBeNull();
    expect(note.querySelector('.citation-list')?.hasAttribute('hidden')).toBe(true);
    expect(report.querySelector('a[href="#citation-2"]')).not.toBeNull();
    expect(report.querySelector('[data-citation="2"]')?.textContent).toContain('第 18 页');
    expect(report.querySelector('[data-citation="1"]')).toBeNull();
    expect(report.textContent).toContain('限于已披露材料');
    expect(report.textContent).not.toContain('未采用的限制');
  } finally { await act(async () => root.unmount()); }
});


it.each(['network', 'conflict'] as const)('文件读取失败时在所点的文档操作旁显示原因并可重试（%s）', async failure => {
  const { root, host } = setup(), client = new BusinessWorkbenchApiClient();
  const reason = failure === 'conflict'
    ? new BusinessWorkbenchApiError('任务状态已变化，请读取当前状态后操作', 'TASK_CONFLICT', '', 409)
    : new TypeError('Failed to fetch');
  const bytes = new File(['# 市场报告\n\n报告正文。'], '市场报告.md', { type: 'text/markdown' });
  const file = vi.spyOn(client, 'taskOutputFile').mockResolvedValueOnce(bytes)
    .mockRejectedValueOnce(reason).mockResolvedValue(bytes);
  const objectUrl = vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:retried-file');
  vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => undefined);
  vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => undefined);
  try {
    await act(async () => root.render(<PublishedOutput client={client} taskRef="task_report" roundNumber={2}
      output={{ kind: 'document_reference', output_ref: 'out_report', title: '市场报告',
        source: { task_ref: 'task_original', round_number: 1, output_ref: 'original' } }}
      formats={[{ extension: 'md', label: 'Markdown' }]} stage={false} />));
    const actions = host.querySelector('[aria-label="文档操作"]')!;
    await act(async () => [...actions.querySelectorAll('button')].find(item => item.textContent === '预览原报告')!.click());
    expect(host.querySelector('.markdown-body')?.textContent).toContain('报告正文。');
    const download = [...actions.querySelectorAll('button')].find(item => item.textContent === '下载 Markdown')!;
    await act(async () => download.click());
    expect(actions.querySelector('[role="alert"]')?.textContent).toBe(failure === 'conflict'
      ? reason.message : '文件读取失败，请检查连接后重试。');
    expect(host.querySelector('.markdown-body') === null).toBe(failure === 'conflict');
    expect(host.querySelector('[aria-label="文档操作"]')).toBe(actions);
    expect(download.disabled).toBe(false);
    await act(async () => download.click());
    expect(actions.querySelector('[role="alert"]')).toBeNull();
    expect(objectUrl).toHaveBeenCalledExactlyOnceWith(bytes);
    expect(file.mock.calls.map(args => args.slice(0, 4))).toEqual(Array(3).fill(['task_report', 2, 'out_report', 'md']));
  } finally { await act(async () => root.unmount()); }
});

it('同名后续查询不替换旧快照，同一片段的多个脚注各回原入口且整表只渲染一次', async () => {
  const { root, host } = setup(), client = new BusinessWorkbenchApiClient();
  const table = '|设备|运行时长（小时）|\n|---|---:|\n'
    + Array.from({ length: 20 }, (_, index) => `|设备${index + 1}|7.50|`).join('\n');
  const path = ['data', 0, 'table'];
  const citation: Citation = { citation_id: 'used', source_ref: 'query_original', source_version_ref: 'snapshot_original',
    source_label: '同名查询', quote: table, locator: JSON.stringify({ locator_kind: 'plugin_result', result_ref: 'query_original',
      data_path: path, byte_start: 0, byte_end: new TextEncoder().encode(table).length, content_kind: 'table',
      queried_at: '2026-11-20T01:40:00Z' }) };
  const laterCitation: Citation = { ...citation, citation_id: 'not_adopted', source_ref: 'query_later',
    source_version_ref: 'snapshot_later', quote: '后续查询结果', locator: JSON.stringify({ locator_kind: 'plugin_result',
      result_ref: 'query_later', data_path: path, byte_start: 0, byte_end: new TextEncoder().encode('后续查询结果').length,
      content_kind: 'original', queried_at: '2026-11-21T01:40:00Z' }) };
  const read = vi.spyOn(client, 'toolResult').mockImplementation(async (_conversation, resultRef, dataPath, start = 0) => {
    const directory = dataPath[0] === 'sources', value = resultRef === 'query_original' ? table : '后续查询结果';
    return { result_ref: resultRef, contract_ref: 'plugin.source_result.v1', tool_ref: 'query', data_path: dataPath,
      start, end_exclusive: directory ? 1 : Array.from(value).length, total: directory ? 1 : Array.from(value).length,
      has_more: false, value_json: JSON.stringify(directory ? [{ title: '同名来源', path }] : value),
      citations: directory ? [] : resultRef === 'query_original' ? [citation] : [laterCitation] };
  });
  try {
    await act(async () => root.render(<TaskResult client={client} conversationId="conversation" roundNumber={1} result={{
      task_ref: 'task_original', state: 'completed', citations: [citation, laterCitation], outputs: [
        { kind: 'message', output_ref: 'answer', markdown: '结论[^1]。再次核对[^1]。' },
        { kind: 'document', output_ref: 'report', title: '同轮文档', markdown: '文档依据[^1]。' }],
      output_evidence: { answer: { citation_numbers: [1], limitation_indexes: [] },
        report: { citation_numbers: [1], limitation_indexes: [] } },
      cards: ['query_original', 'query_later'].map(resultRef => ({ card_ref: resultRef, result_ref: resultRef,
        source_tool: 'query', title: '同名查询', text: '', source_count: 1, result_status: 'success',
        result_contract_ref: 'plugin.source_result.v1' }))
    }} />));
    const current = host.querySelector<HTMLElement>('[data-result-ref="query_original"]')!;
    const later = host.querySelector<HTMLElement>('[data-result-ref="query_later"]')!;
    expect(current.textContent).toContain('本回答引用 1 个片段');
    expect(later.textContent).not.toContain('本回答引用');
    await act(async () => later.querySelector<HTMLButtonElement>('button[aria-expanded]')!.click());
    expect(later.textContent).toContain('后续查询结果');
    const entries = [...host.querySelectorAll<HTMLElement>('.published-output a[href="#citation-1"]')];
    expect(entries).toHaveLength(3);
    for (const entry of entries) {
      entry.focus(); await act(async () => entry.click());
      expect(read).toHaveBeenLastCalledWith('conversation', 'query_original', path, 0, expect.any(AbortSignal), 1000);
      expect(current.querySelectorAll('table')).toHaveLength(1);
      expect(current.querySelectorAll('tbody tr')).toHaveLength(20);
      expect(current.querySelector('.result-content--cited')).not.toBeNull();
      const close = [...current.querySelectorAll('button')].find(button => button.textContent === '关闭引用核对')!;
      await act(async () => close.click());
      expect(document.activeElement).toBe(entry);
    }
    expect(later.textContent).toContain('后续查询结果');
    expect(host.querySelector('.task-result > .citation-list')).toBeNull();
    expect([...host.querySelectorAll('.published-output .citation-list')].every(list => list.hasAttribute('hidden'))).toBe(true);
  } finally { await act(async () => root.unmount()); }
});

it('完整查询暂不可读时保留获权摘录，访问失效后撤下并重新核权', async () => {
  const { root, host } = setup(), client = new BusinessWorkbenchApiClient(), invalidated = vi.fn();
  const quote = '已获权的原始片段。';
  const citation: Citation = { citation_id: 'adopted', source_ref: 'query', source_version_ref: 'snapshot',
    source_label: '查询资料', quote, locator: JSON.stringify({ locator_kind: 'plugin_result', result_ref: 'query',
      data_path: ['data', 'text'], byte_start: 0, byte_end: new TextEncoder().encode(quote).length, content_kind: 'original' }) };
  vi.spyOn(client, 'toolResult')
    .mockRejectedValueOnce(new BusinessWorkbenchApiError('读取暂不可用', 'DEPENDENCY_UNAVAILABLE', '', 503))
    .mockRejectedValueOnce(new BusinessWorkbenchApiError('权限失效', 'PERMISSION_DENIED', '', 403));
  try {
    await act(async () => root.render(<TaskResult client={client} conversationId="conversation" roundNumber={1}
      onAccessInvalidated={invalidated} result={{ task_ref: 'task', state: 'completed', citations: [citation],
        outputs: [{ kind: 'message', output_ref: 'answer', markdown: '结论[^1]。' }],
        output_evidence: { answer: { citation_numbers: [1], limitation_indexes: [] } },
        cards: [{ card_ref: 'query', result_ref: 'query', source_tool: 'query', title: '查询', text: '',
          source_count: 1, result_status: 'success', result_contract_ref: 'plugin.source_result.v1' }] }} />));
    const entry = host.querySelector<HTMLAnchorElement>('.published-output a')!;
    entry.focus(); await act(async () => entry.click());
    const reader = host.querySelector<HTMLElement>('[data-result-ref="query"]')!;
    expect(reader.querySelector('[aria-label="回答引用原文"]')?.textContent).toContain(quote);
    expect(invalidated).not.toHaveBeenCalled();
    await act(async () => [...reader.querySelectorAll('button')].find(button => button.textContent === '关闭引用核对')!.click());
    expect(document.activeElement).toBe(entry);
    await act(async () => entry.click());
    expect(invalidated).toHaveBeenCalledTimes(1);
    expect(reader.textContent).not.toContain(quote);
    await act(async () => root.render(<TaskResult client={client} conversationId="conversation" roundNumber={1} result={null} />));
    expect(host.textContent).not.toContain(quote);
  } finally { await act(async () => root.unmount()); }
});

it('输出的原编号与页内可引用片段分开，局部多字节摘录不冒充整页定位', async () => {
  const { root, host } = setup(), client = new BusinessWorkbenchApiClient();
  const prefix = '可参考的另一段😀。\n\n', quote = '采用的记录为20项。', text = prefix + quote, path = ['data', 'text'];
  const source = (id: string, body: string, start: number): Citation => ({ citation_id: id, source_ref: 'query',
    source_version_ref: 'snapshot', source_label: '查询记录', quote: body,
    locator: JSON.stringify({ locator_kind: 'plugin_result', result_ref: 'query', data_path: path,
      byte_start: start, byte_end: start + new TextEncoder().encode(body).length, content_kind: 'original' }) });
  const available = source('available', prefix, 0), used = source('used', quote, new TextEncoder().encode(prefix).length);
  const external: Citation = { citation_id: 'external', source_ref: 'external', source_version_ref: 'version',
    source_label: '另一份资料', locator: '第 1 段', quote: '外部原文。' };
  const page: ToolResultPage = { result_ref: 'query', contract_ref: 'plugin.source_result.v1', tool_ref: 'query',
    data_path: path, start: 0, end_exclusive: Array.from(text).length, total: Array.from(text).length,
    has_more: false, value_json: JSON.stringify(text), citations: [available, used] };
  vi.spyOn(client, 'toolResult').mockResolvedValue(page);
  try {
    await act(async () => root.render(<TaskResult client={client} conversationId="conversation" roundNumber={1} result={{
      task_ref: 'task', state: 'completed', citations: [external, used], outputs: [
        { kind: 'document', output_ref: 'first', title: '原件说明', markdown: '依据[^1]。' },
        { kind: 'document', output_ref: 'second', title: '查询说明', markdown: '依据[^2]。未采用的编号[^1]。' }],
      output_evidence: { first: { citation_numbers: [1], limitation_indexes: [] },
        second: { citation_numbers: [2], limitation_indexes: [] } },
      cards: [{ card_ref: 'query', result_ref: 'query', source_tool: 'query', title: '查询', text: '',
        source_count: 1, result_status: 'success', result_contract_ref: 'plugin.source_result.v1' }]
    }} />));
    const first = host.querySelector<HTMLElement>('[data-output-ref="first"] a')!;
    const second = host.querySelector<HTMLElement>('[data-output-ref="second"] a')!;
    expect(second.getAttribute('href')).toBe('#citation-2');
    expect(host.querySelectorAll('[data-output-ref="second"] a')).toHaveLength(1);
    second.focus(); await act(async () => second.click());
    const reader = host.querySelector<HTMLElement>('[data-result-ref="query"]')!;
    expect(reader.querySelector('.result-content--cited')).toBeNull();
    expect(reader.querySelector('[aria-label="回答引用原文"]')?.textContent).toContain(quote);
    const candidates = reader.querySelector<HTMLDetailsElement>('.citation-list')!;
    await act(async () => { candidates.open = true; candidates.dispatchEvent(new Event('toggle')); });
    expect(candidates.textContent).toContain('本页可引用 2 个片段');
    expect(candidates.querySelector('[data-citation]')).toBeNull();
    await act(async () => first.click());
    expect(document.activeElement).toBe(host.querySelector('[data-citation="1"]'));
    const independent = host.querySelector<HTMLDetailsElement>('[data-output-ref="first"] .citation-list')!;
    expect(independent.open).toBe(true);
    await act(async () => [...independent.querySelectorAll('button')]
      .find(button => button.textContent === '关闭引用核对')!.click());
    expect(document.activeElement).toBe(first);
    expect(independent.open).toBe(false);
  } finally { await act(async () => root.unmount()); }
});

it.each(['preview', 'copy'] as const)('同项状态冲突使在途 %s 失效，主动重试和卸载沿新读取边界处理', async pending => {
  const { root, host } = setup(), client = new BusinessWorkbenchApiClient();
  const conflict = new BusinessWorkbenchApiError('任务状态已变化，请重新读取。', 'TASK_CONFLICT', '', 409);
  const oldFile = new File(['旧原件正文'], '报告.md', { type: 'text/markdown' });
  const currentFile = new File(['重新授权的正文'], '报告.md', { type: 'text/markdown' });
  const writeText = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
  let finish!: () => void, rejectConflict!: (reason: unknown) => void;
  const read = vi.spyOn(client, 'taskOutputFile').mockResolvedValue(currentFile);
  if (pending === 'preview') {
    read.mockImplementationOnce(() => new Promise(resolve => { finish = () => resolve(oldFile); }));
  } else {
    read.mockResolvedValueOnce(oldFile);
    vi.spyOn(oldFile, 'arrayBuffer').mockImplementation(() => new Promise(resolve => {
      finish = () => resolve(new TextEncoder().encode('旧原件正文').buffer);
    }));
  }
  read.mockImplementationOnce(() => new Promise((_resolve, reject) => { rejectConflict = reject; }));
  const button = (label: string) => [...host.querySelectorAll<HTMLButtonElement>('button')]
    .find(item => item.textContent === label)!;
  let retried: AbortSignal | undefined;
  try {
    await act(async () => root.render(<PublishedOutput client={client} taskRef="task_report" roundNumber={2}
      output={{ kind: 'document_reference', output_ref: 'out_report', title: '报告',
        source: { task_ref: 'task_original', round_number: 1, output_ref: 'original' } }}
      formats={[{ extension: 'md', label: 'Markdown' }]} stage={false} />));
    await act(async () => button(pending === 'preview' ? '预览原报告' : '复制文档').click());
    await act(async () => button(pending === 'preview' ? '复制文档' : '下载 Markdown').click());
    if (pending === 'preview') {
      await act(async () => rejectConflict(conflict));
      await act(async () => finish());
    } else {
      // 解码先完成、复制前才到达冲突，仍须拒绝已经读出的旧文本。
      await act(async () => { finish(); queueMicrotask(() => rejectConflict(conflict)); });
    }
    expect(host.querySelector('.markdown-body')).toBeNull();
    expect(writeText).not.toHaveBeenCalled();
    expect(host.textContent).toContain(conflict.message);
    expect(read.mock.calls[0][4]?.aborted).toBe(true);
    expect(button('预览原报告').disabled).toBe(false);
    await act(async () => button('预览原报告').click());
    expect(host.querySelector('.markdown-body')?.textContent?.trim()).toBe('重新授权的正文');
    expect(read.mock.calls.map(args => args.slice(0, 4))).toEqual(Array(3).fill(['task_report', 2, 'out_report', 'md']));
    retried = read.mock.calls.at(-1)?.[4];
    expect(retried?.aborted).toBe(false);
  } finally { await act(async () => root.unmount()); }
  expect(retried?.aborted).toBe(true);
});

it('整项复制与下载使用授权文件，保留BOM、披露及所有尾随空白', async () => {
  const { root, host } = setup(), client = new BusinessWorkbenchApiClient();
  const whole = '\ufeff# 核查报告\n\n正文。  \n\n[^2]: 年报原件 · 第 18 页\n\n## 限制说明\n\n- 待核  \n';
  const file = new File([whole], '已核报告.md', { type: 'text/markdown' });
  vi.spyOn(client, 'taskOutputFile').mockResolvedValue(file);
  vi.stubGlobal('ClipboardItem', class {
    text: Promise<string>;
    constructor(data: Record<string, Promise<string>>) { this.text = data['text/plain']; }
  });
  const write = vi.fn(async ([item]: { text: Promise<string> }[]) => { await item.text; });
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { write } });
  const objectUrl = vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:review-file');
  vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => undefined);
  let filename = '';
  vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) { filename = this.download; });
  try {
    await act(async () => root.render(<PublishedOutput client={client} taskRef="task_file" roundNumber={2}
      output={{ kind: 'document', output_ref: 'report', title: '核查报告', markdown: '# 核查报告\n\n正文。  \n' }}
      formats={[{ extension: 'md', label: 'Markdown' }]} stage={false} />));
    await act(async () => host.querySelector<HTMLButtonElement>('[aria-label="复制文档"]')!.click());
    expect(write).toHaveBeenCalledOnce();
    expect(await write.mock.calls[0][0][0].text).toBe(whole);
    await act(async () => [...host.querySelectorAll('button')].find(button => button.textContent === '下载 Markdown')!.click());
    expect(filename).toBe('已核报告.md');
    expect(objectUrl).toHaveBeenCalledExactlyOnceWith(file);
    expect(Array.from(new Uint8Array(await file.arrayBuffer()))).toEqual(Array.from(new TextEncoder().encode(whole)));
  } finally { await act(async () => root.unmount()); }
});

it('原件读取被拒只撤下所选输出，同轮独立说明仍可按地址复制', async () => {
  const { root, host } = setup(), client = new BusinessWorkbenchApiClient();
  const writeText = vi.fn().mockResolvedValue(undefined), invalidate = vi.fn();
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
  const read = vi.spyOn(client, 'taskOutputFile')
    .mockRejectedValueOnce(new BusinessWorkbenchApiError('原件当前不可读。', 'TASK_NOT_FOUND', '', 404))
    .mockResolvedValue(new File(['独立说明。  \n'], '说明.md', { type: 'text/markdown' }));
  try {
    await act(async () => root.render(<TaskResult client={client} roundNumber={2} onAccessInvalidated={invalidate} result={{
      task_ref: 'task_current', state: 'waiting_input',
      outputs: [{ kind: 'document_reference', output_ref: 'link', title: '已发布报告',
        source: { task_ref: 'task_original', round_number: 1, output_ref: 'report' } },
        { kind: 'message', output_ref: 'note', markdown: '独立说明。  \n' }],
      available_formats: { link: [{ extension: 'md', label: 'Markdown' }], note: [{ extension: 'md', label: 'Markdown' }] },
      output_evidence: { note: { citation_numbers: [], limitation_indexes: [] } },
    }} />));
    const original = host.querySelector('[data-output-ref="link"]')!, note = host.querySelector('[data-output-ref="note"]')!;
    expect(original.querySelector('.output-kind')?.textContent).toBe('已发布原件');
    await act(async () => original.querySelector<HTMLButtonElement>('[aria-label="复制文档"]')!.click());
    expect(original.querySelector('.output-actions')).toBeNull();
    expect(original.querySelector('.markdown-body')).toBeNull();
    expect(original.querySelector('[role="alert"]')?.textContent).toBe('原件当前不可读。');
    expect(invalidate).not.toHaveBeenCalled();
    await act(async () => note.querySelector('summary')!.click());
    await act(async () => note.querySelector<HTMLButtonElement>('[aria-label="复制说明"]')!.click());
    expect(writeText).toHaveBeenCalledExactlyOnceWith('独立说明。  \n');
    expect(read.mock.calls.map(args => args.slice(0, 4))).toEqual([
      ['task_current', 2, 'link', 'md'], ['task_current', 2, 'note', 'md'],
    ]);
  } finally { await act(async () => root.unmount()); }
});
