/** 同一工作簿的引用位置变化只请求目标窗口，旧 Worker 的迟到页不得覆盖当前原件。 */
// @vitest-environment jsdom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import SpreadsheetDocument from './SpreadsheetDocument';
import type { SpreadsheetResponse } from './spreadsheetProtocol';

afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); document.body.replaceChildren(); });

it('同原件切换工作表与单元格不重复 open，更换原件终止原 Worker 并忽略迟到结果', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const readers: Reader[] = [];
  class Reader {
    onmessage?: (event: MessageEvent<SpreadsheetResponse>) => void;
    onerror?: () => void;
    postMessage = vi.fn(); terminate = vi.fn();
    constructor() { readers.push(this); }
    ready(sheets: string[]) { this.onmessage?.({ data: { kind: 'ready', sheets } } as MessageEvent<SpreadsheetResponse>); }
  }
  vi.stubGlobal('Worker', Reader);
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  const file = () => { const blob = new Blob(); Object.defineProperty(blob, 'arrayBuffer', { value: async () => new ArrayBuffer(0) }); return blob; };
  const first = file();
  const receivePage = async () => {
    const query = readers[0].postMessage.mock.lastCall![0];
    await act(async () => readers[0].onmessage?.({ data: { ...query, kind: 'page', lastRow: 64, lastColumn: 30,
      columns: ['A'], rows: [[{ address: `A${query.row + 1}`, value: '原格正文' }]] } } as MessageEvent<SpreadsheetResponse>));
  };
  try {
    await act(async () => root.render(<SpreadsheetDocument blob={first} />));
    await act(async () => readers[0].ready(['预算', '实际']));
    await receivePage();
    expect(host.querySelector('.source-location')).toBeNull();
    await act(async () => root.render(<SpreadsheetDocument blob={first} initialSheet="实际" />));
    await receivePage();
    expect(host.querySelector('tbody th')?.textContent).toBe('1');
    expect(host.querySelector('.source-location')).toBeNull();
    await act(async () => root.render(<SpreadsheetDocument blob={first} initialSheet="实际" initialRow={1} />));
    expect(host.querySelector('.source-location th')?.textContent).toBe('1');
    await act(async () => {
      const selector = host.querySelector('select')!;
      selector.value = '预算'; selector.dispatchEvent(new Event('change', { bubbles: true }));
    });
    await receivePage();
    expect(host.querySelector('.source-location')).toBeNull();
    await act(async () => root.render(<SpreadsheetDocument blob={first} initialSheet="实际" initialRow={32} initialColumn={27} />));
    expect(readers).toHaveLength(1);
    expect(readers[0].postMessage.mock.calls.filter(([message]) => message.kind === 'open')).toHaveLength(1);
    expect(readers[0].postMessage.mock.lastCall?.[0]).toMatchObject({ kind: 'page', sheet: '实际', row: 31, column: 26 });
    await receivePage();
    expect(host.querySelector('.source-location th')?.textContent).toBe('32');

    const field = host.querySelector<HTMLInputElement>('.sheet-controls input')!;
    const grid = host.querySelector<HTMLElement>('.spreadsheet-scroll')!;
    const requests = readers[0].postMessage.mock.calls.length;
    grid.scrollLeft = 90; grid.scrollTop = 180;
    await act(async () => { field.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true })); });
    expect([grid.scrollLeft, grid.scrollTop]).toEqual([90, 0]);
    const enter = async (value: string) => act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(field, value);
      field.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await enter('');
    expect(field.value).toBe('');
    expect(readers[0].postMessage.mock.calls).toHaveLength(requests);
    await enter('23');
    expect(readers[0].postMessage.mock.lastCall?.[0]).toMatchObject({ kind: 'page', row: 22, column: 26 });
    await act(async () => root.render(<SpreadsheetDocument blob={file()} />));
    expect(readers[0].terminate).toHaveBeenCalledOnce();
    await act(async () => { readers[0].ready(['失效原件']); readers[0].onerror?.(); });
    expect(host.textContent).not.toContain('失效原件');
    expect(host.textContent).not.toContain('工作簿预览失败');
  } finally { await act(async () => root.unmount()); }
  expect(readers[1].terminate).toHaveBeenCalledOnce();
});
