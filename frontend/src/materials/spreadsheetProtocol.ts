/** Excel Worker 与原文查看器共用的有界页面协议，不向页面传递整个工作簿。 */
export type SpreadsheetRequest = { kind: 'open'; data: ArrayBuffer }
  | { kind: 'page'; sheet: string; row: number; column: number; request: number };
export type SpreadsheetCell = { address: string; value: string; formula?: string; rowSpan?: number; colSpan?: number; hidden?: boolean };
export type SpreadsheetResponse = { kind: 'ready'; sheets: string[] }
  | { kind: 'error'; message: string }
  | { kind: 'page'; request: number; sheet: string; row: number; column: number; lastRow: number; lastColumn: number;
    columns: string[]; rows: SpreadsheetCell[][] };
export const SPREADSHEET_PAGE_ROWS = 100;
export const SPREADSHEET_PAGE_COLUMNS = 20;
