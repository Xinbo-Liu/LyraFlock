/** 工作簿仅驻留 Worker；按有界窗口返回保存值与公式文本，不执行公式、宏或外部连接。 */
import * as XLSX from 'xlsx';
import { SPREADSHEET_PAGE_COLUMNS, SPREADSHEET_PAGE_ROWS, type SpreadsheetRequest, type SpreadsheetResponse,
  type SpreadsheetCell } from './spreadsheetProtocol';

let workbook: XLSX.WorkBook | undefined;
const reply = (value: SpreadsheetResponse) => self.postMessage(value);
self.onmessage = (event: MessageEvent<SpreadsheetRequest>) => {
  try {
    const input = event.data;
    if (input.kind === 'open') {
      workbook = XLSX.read(input.data, { type: 'array', dense: true, cellFormula: true, cellHTML: false, bookVBA: false });
      reply({ kind: 'ready', sheets: workbook.SheetNames });
      return;
    }
    if (!workbook || input.kind !== 'page' || !workbook.SheetNames.includes(input.sheet)) throw new Error('工作表不存在');
    const sheet = workbook.Sheets[input.sheet];
    const range = XLSX.utils.decode_range(sheet['!ref'] ?? 'A1');
    const row = Math.max(0, Math.min(input.row, range.e.r));
    const column = Math.max(0, Math.min(input.column, range.e.c));
    const endRow = Math.min(range.e.r, row + SPREADSHEET_PAGE_ROWS - 1);
    const endColumn = Math.min(range.e.c, column + SPREADSHEET_PAGE_COLUMNS - 1);
    const merges = new Map<string, { source: XLSX.CellAddress; rowSpan: number; colSpan: number; hidden: boolean }>();
    for (const merge of sheet['!merges'] ?? []) {
      const firstRow = Math.max(row, merge.s.r), firstColumn = Math.max(column, merge.s.c);
      const lastRow = Math.min(endRow, merge.e.r), lastColumn = Math.min(endColumn, merge.e.c);
      for (let r = firstRow; r <= lastRow; r++) for (let c = firstColumn; c <= lastColumn; c++) {
        merges.set(`${r}:${c}`, { source: merge.s, rowSpan: lastRow - firstRow + 1,
          colSpan: lastColumn - firstColumn + 1, hidden: r !== firstRow || c !== firstColumn });
      }
    }
    const rows: SpreadsheetCell[][] = [];
    for (let r = row; r <= endRow; r++) {
      const cells: SpreadsheetCell[] = [];
      for (let c = column; c <= endColumn; c++) {
        const merge = merges.get(`${r}:${c}`), source = merge?.source ?? { r, c };
        const address = XLSX.utils.encode_cell(source);
        const cell = sheet['!data']?.[source.r]?.[source.c];
        cells.push({ address, value: cell ? cell.v === undefined && cell.f ? '未保存计算结果' : XLSX.utils.format_cell(cell) : '',
          formula: cell?.f, rowSpan: merge?.rowSpan, colSpan: merge?.colSpan, hidden: merge?.hidden });
      }
      rows.push(cells);
    }
    reply({ kind: 'page', request: input.request, sheet: input.sheet, row, column,
      lastRow: range.e.r, lastColumn: range.e.c, rows,
      columns: Array.from({ length: endColumn - column + 1 }, (_, index) => XLSX.utils.encode_col(column + index)) });
  } catch (reason) { reply({ kind: 'error', message: reason instanceof Error ? reason.message : '工作簿读取失败' }); }
};
