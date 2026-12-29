/** 表格按工作表、行列窗口浏览；切换资料时释放 Worker 和工作簿。 */
import { useCallback, useEffect, useLayoutEffect, useRef, useState, type CSSProperties } from 'react';
import { SPREADSHEET_PAGE_COLUMNS as COLUMNS, SPREADSHEET_PAGE_ROWS as ROWS,
  type SpreadsheetResponse } from './spreadsheetProtocol';

export default function SpreadsheetDocument({ blob, initialSheet, initialRow, initialColumn = 1 }: {
  blob: Blob; initialSheet?: string; initialRow?: number; initialColumn?: number;
}) {
  const worker = useRef<Worker | null>(null), request = useRef(0);
  const [sheets, setSheets] = useState<string[]>([]), [sheet, setSheet] = useState('');
  const [row, setRow] = useState(Math.max(0, (initialRow ?? 1) - 1)), [column, setColumn] = useState(Math.max(0, initialColumn - 1));
  const [page, setPage] = useState<Extract<SpreadsheetResponse, { kind: 'page' }> | null>(null);
  const [error, setError] = useState('');
  const grid = useRef<HTMLDivElement>(null);
  const [rowDraft, setRowDraft] = useState<string | null>(null);
  function jumpToRow(value: string) {
    const next = Number(value);
    if (!Number.isSafeInteger(next) || next < 1) { setRowDraft(value); return; }
    setRowDraft(null);
    if (next !== row + 1) setRow(next - 1);
    else if (grid.current) grid.current.scrollTop = 0;
  }
  const [visibleColumns, setVisibleColumns] = useState(4);
  useLayoutEffect(() => {
    const view = grid.current;
    if (!view || !page || typeof ResizeObserver === 'undefined') return;
    // 行号固定。按实际阅读区为整列分配宽度，弹窗、侧栏和缩放均用同一套计算。
    const observer = new ResizeObserver(() => {
      const gutter = view.querySelector('th')?.offsetWidth ?? 0;
      const em = parseFloat(getComputedStyle(document.documentElement).fontSize);
      const minimum = view.clientWidth < 24 * em ? 4.625 * em : 6 * em;
      setVisibleColumns(Math.max(1, Math.floor((view.clientWidth - gutter) / minimum)));
    });
    observer.observe(view);
    return () => observer.disconnect();
  }, [page]);
  const initial = useRef({ initialSheet, initialRow, initialColumn });
  initial.current = { initialSheet, initialRow, initialColumn };
  const locate = useCallback((names: string[]) => {
    const position = initial.current;
    const selected = position.initialSheet ? names.find(name => name === position.initialSheet)
      : names[0];
    setRowDraft(null); setSheet(selected ?? ''); setRow(Math.max(0, (position.initialRow ?? 1) - 1)); setColumn(Math.max(0, position.initialColumn - 1));
    setError(selected ? '' : '引用工作表当前无法定位，请选择工作表核对或下载原文件。');
  }, []);
  useEffect(() => {
    const reader = new Worker(new URL('./spreadsheet.worker.ts', import.meta.url), { type: 'module' });
    worker.current = reader; setSheets([]); setSheet(''); setPage(null); setError('');
    reader.onmessage = (event: MessageEvent<SpreadsheetResponse>) => {
      if (worker.current !== reader) return;
      if (event.data.kind === 'error') setError(event.data.message);
      else if (event.data.kind === 'ready') {
        setSheets(event.data.sheets);
        locate(event.data.sheets);
      } else if (event.data.request === request.current) setPage(event.data);
    };
    reader.onerror = () => { if (worker.current === reader) setError('工作簿预览失败，可下载原文件查看。'); };
    void blob.arrayBuffer().then(data => { if (worker.current === reader) reader.postMessage({ kind: 'open', data }, [data]); })
      .catch(() => { if (worker.current === reader) setError('原文件读取失败'); });
    return () => { worker.current = null; reader.terminate(); };
  }, [blob, locate]);
  useEffect(() => { if (sheets.length) locate(sheets); }, [sheets, locate, initialSheet, initialRow, initialColumn]);
  useEffect(() => {
    if (!sheet || !worker.current) return;
    setPage(null);
    worker.current.postMessage({ kind: 'page', sheet, row, column, request: ++request.current });
  }, [sheet, row, column]);
  return <section aria-label="Excel 原文">
    <div className="action-row document-controls sheet-controls"><label>工作表 <select value={sheet} onChange={event => {
      setSheet(event.target.value); setRow(0); setColumn(0); setError('');
    }}>{sheets.map(name => <option key={name}>{name}</option>)}</select></label>
      <label>跳至行 <input type="number" min={1} inputMode="numeric" value={rowDraft ?? row + 1}
        onChange={event => jumpToRow(event.currentTarget.value)} onBlur={() => setRowDraft(null)}
        onKeyDown={event => {
          if (event.key === 'Enter') { event.preventDefault(); jumpToRow(event.currentTarget.value); }
        }} /></label>
      {page && <span className="sheet-range">{page.columns[0]}–{page.columns.at(-1)} 列 · 共 {page.lastRow + 1} 行
        {page.columns.length > visibleColumns && <span>可横向滚动</span>}</span>}
    </div>
    {error && <p role="alert">{error}</p>}
    {page && page.row !== row && <p role="status">所选行超出工作表范围，当前显示最后一行；请核对引用位置或下载原文件。</p>}
    {!page && !error && <p role="status">正在读取工作表…</p>}
    {page && <><div ref={grid} className="spreadsheet-scroll" role="region" aria-label="工作表内容" tabIndex={0}
      style={{ '--columns': visibleColumns, '--row-width': page.lastRow >= 999 ? '4.5rem' : '2.5rem' } as CSSProperties}>
      <table className="spreadsheet-table"><thead><tr><th scope="col">行</th>
      {page.columns.map(name => <th scope="col" key={name}>{name}</th>)}</tr></thead><tbody>
      {page.rows.map((cells, index) => <tr key={page.row + index} className={initialRow !== undefined
        && page.sheet === (initialSheet ?? sheets[0])
        && page.row + index + 1 === initialRow ? 'source-location' : ''}>
        <th scope="row">{page.row + index + 1}</th>{cells.map((cell, col) => cell.hidden ? null : <td key={col}
          rowSpan={cell.rowSpan} colSpan={cell.colSpan} title={`${cell.address}${cell.formula ? ` · =${cell.formula}` : ''}`}>{cell.value}</td>)}</tr>)}
    </tbody></table></div>
      {(page.row > 0 || page.lastRow >= ROWS || page.column > 0 || page.lastColumn >= COLUMNS) &&
        <div className="action-row sheet-pagination">
          {(page.row > 0 || page.lastRow >= ROWS) && <>
            <button className="control" disabled={page.row <= 0} onClick={() => setRow(Math.max(0, page.row - ROWS))}>前 {ROWS} 行</button>
            <span>第 {page.row + 1}—{page.row + page.rows.length} 行</span>
            <button className="control" disabled={page.row + ROWS > page.lastRow} onClick={() => setRow(page.row + ROWS)}>后 {ROWS} 行</button>
          </>}
          {(page.column > 0 || page.lastColumn >= COLUMNS) && <>
            <button className="control" disabled={page.column <= 0} onClick={() => setColumn(Math.max(0, page.column - COLUMNS))}>前一组列</button>
            <button className="control" disabled={page.column + COLUMNS > page.lastColumn} onClick={() => setColumn(page.column + COLUMNS)}>后一组列</button>
          </>}
        </div>}
    </>}
  </section>;
}
