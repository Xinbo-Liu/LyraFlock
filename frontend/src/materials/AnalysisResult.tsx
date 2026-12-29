/** 将解析器实际结构计数呈现为可核对的表格，不把缺少数据解释为零遗漏。 */
import type { CatalogItem } from '../api/client';

const structureLabels: Record<string, string> = {
  page_counts: '页面', part_counts: '文档部件', block_counts: '内容块',
  table_counts: '表格', media_counts: '媒体'
};
const countLabels: Record<string, string> = {
  observed: '发现', parsed: '已解析', empty: '空内容', duplicate: '重复',
  skipped: '跳过', unreadable: '无法读取', unsupported: '不支持'
};
const statusLabels: Record<string, string> = {
  complete: '文字解析完整', complete_with_known_limitations: '文字解析完成，存在已知限制',
  incomplete: '解析不完整',
  unverifiable: '解析覆盖未经核验'
};

export function AnalysisResult({ item }: { item: CatalogItem<'analysis'> }) {
  const counts = item.structure_counts;
  const rows = counts && typeof counts === 'object' && !Array.isArray(counts) ? Object.entries(counts) : [];
  const media = counts?.media_counts;
  const imageCounts = media && typeof media === 'object' && !Array.isArray(media) ? media : undefined;
  const observed = imageCounts?.observed;
  return <>
    <strong>{item.coverage_verified ? statusLabels[String(item.state)] ?? '解析状态待核对'
      : '历史解析记录（覆盖范围未核验）'}</strong>
    {item.termination_code && item.termination_code !== 'completed' &&
      <p className="error-banner">未记录正常结束信号。请到处理中心核对导入记录。</p>}
    {!item.termination_code && <p>尚无解析结束记录。请到处理中心核对导入记录。</p>}
    {item.coverage_verified && typeof observed === 'number' && <p>{observed > 0
      ? `已登记 ${observed} 张图片，完整识别 ${imageCounts?.parsed ?? 0} 张，待完整识别 ${imageCounts?.skipped ?? 0} 张。`
      : '源结构未登记图片。'}</p>}
    {rows.length ? <div className="table-wrap"><table aria-label="解析结构统计"><thead><tr><th>结构</th>
      {Object.entries(countLabels).map(([key, label]) => <th key={key}>{label}</th>)}
    </tr></thead><tbody>{rows.map(([kind, values]) => <tr key={kind}>
      <th scope="row">{structureLabels[kind] ?? `其他结构（代码：${kind}）`}</th>
      {Object.keys(countLabels).map(key => {
        const value = values && typeof values === 'object' && !Array.isArray(values) ? values[key] : undefined;
        return <td key={key}>{typeof value === 'number' ? value : '—'}</td>;
      })}
    </tr>)}</tbody></table></div> : <p>尚无结构统计。{item.termination_code === 'completed' && '请到处理中心核对导入记录。'}</p>}
    {item.locator_rebuild_failure_count != null && item.locator_rebuild_failure_count > 0 &&
      <p>无法重建位置的内容：{item.locator_rebuild_failure_count} 处。</p>}
    <details><summary>解析范围说明</summary><p>{item.coverage_verified
      ? '图片跳过不阻止文字使用。文字无法读取或不完整时需要处理后再构建。'
      : '历史图片覆盖未经核验。原封存计数和状态不能证明文字或图片已完整处理。'}</p>
      <p>原文件名：<bdi className="source-filename">{typeof item.original_filename === 'string' ? item.original_filename : '导入方未提供'}</bdi></p>
      {item.termination_code && <p>{item.termination_code === 'completed'
        ? '解析过程正常结束。' : <>结束代码：<code>{String(item.termination_code)}</code></>}</p>}
      {item.locator_rebuild_failure_count == null ? <p>尚无位置重建结果。</p>
        : item.locator_rebuild_failure_count === 0 && <p>无法重建位置的内容：0 处。</p>}
      {item.media_type && <p>媒体类型：<code>{item.media_type}</code></p>}
    </details>
  </>;
}
