/** 结果计数按值类型解释；数值表格保留服务端 JSON 字面量。 */
import { MarkdownText } from './MarkdownText';

class ExactNumber {
  constructor(readonly source: string) {}
  toString() { return this.source; }
}

type Cell = string | boolean | null | number | ExactNumber;
type RecordRow = Record<string, Cell>;
export type ResultValueView = {
  raw: string; value: unknown; rows: RecordRow[] | null; columns: string[]; exact: boolean;
  unit: '行' | '个字段' | '字符' | '项';
};

export function parseResultValue(raw: string): ResultValueView {
  let exact = true;
  const value: unknown = JSON.parse(raw, (_key, item, context?: { source?: string }) => {
    if (typeof item !== 'number') return item;
    if (context?.source !== undefined) return new ExactNumber(context.source);
    exact = false; return item;
  });
  const rows = Array.isArray(value) && value.length > 0 && value.every(row => row && typeof row === 'object'
    && !(row instanceof ExactNumber) && !Array.isArray(row)
    && Object.values(row).every(cell => cell === null || cell instanceof ExactNumber || typeof cell !== 'object'))
    ? value as RecordRow[] : null;
  const columns = rows ? Object.keys(rows[0]) : [];
  const table = rows && columns.length > 0 && rows.every(row => Object.keys(row).length === columns.length
    && columns.every(column => Object.hasOwn(row, column)));
  return { raw, value, exact, rows: table ? rows : null, columns,
    unit: typeof value === 'string' ? '字符' : Array.isArray(value) ? table ? '行' : '项'
      : value !== null && typeof value === 'object' && !(value instanceof ExactNumber) ? '个字段' : '项' };
}

export function ResultValue({ content }: { content: ResultValueView }) {
  if (typeof content.value === 'string') return <MarkdownText text={content.value} />;
  if (!content.exact || !content.rows) return <pre>{content.raw}</pre>;
  const { rows, columns } = content;
  const numeric = new Set(columns.filter(column => rows.some(row => row[column] instanceof ExactNumber)
    && rows.every(row => row[column] === null || row[column] instanceof ExactNumber)));
  return <><div className="table-wrap" role="region" aria-label="结果数据表" tabIndex={0}><table>
    <thead><tr>{columns.map(column => <th className={numeric.has(column) ? 'result-number' : undefined} key={column}>{column}</th>)}</tr></thead>
    <tbody>{rows.map((row, index) => <tr key={index}>{columns.map(column =>
      <td className={numeric.has(column) ? 'result-number' : undefined} key={column}>{String(row[column] ?? '')}</td>)}</tr>)}</tbody>
  </table></div><details><summary>原始记录</summary><pre>{content.raw}</pre></details></>;
}
