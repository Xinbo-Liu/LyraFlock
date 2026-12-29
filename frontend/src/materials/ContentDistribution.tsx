/** 按节点顺序展示获准的解析结构，展开材料时读取对应构建版本的实际切片。 */
import type { KnowledgeClient } from '../api/knowledgeClient';
import { useCallback, useEffect, useState } from 'react';
import { HelpPopover } from '../shared/HelpPopover';
import { useAuthorizedContent } from '../shared/useAuthorizedContent';
import { type SourcePreviewPage } from '../api/client';
import { StoredSlices } from './StoredSlices';

// 只为表格节点中列数一致的分隔文本排版。保留原始行序，不推断表头或重排数据。
function TableText({ text }: { text: string }) {
  const lines = text.trimEnd().split('\n');
  const first = lines.findIndex(line => line.includes('|') || line.includes('\t'));
  const delimiter = lines[first]?.includes('\t') ? '\t' : '|';
  const rows = lines.slice(first).map(line => line.split(delimiter));
  if (first < 0 || rows.length < 2 || rows[0].length > 32 || rows.some(row => row.length !== rows[0].length)) {
    return <pre className="source-preview-text">{text}</pre>;
  }
  return <div className="table-wrap" role="region" tabIndex={0} aria-label="表格正文">
    <table>{first > 0 && <caption>{lines.slice(0, first).join('\n')}</caption>}
      <tbody>{rows.map((cells, i) => <tr key={i}>{cells.map((cell, k) => <td key={k}>{cell}</td>)}</tr>)}</tbody>
    </table>
  </div>;
}

export function ContentDistribution({ client, spaceRef, versionRef, locateNode, knowledgeVersionRef }: {
  client: KnowledgeClient; spaceRef: string; versionRef: string; locateNode?: number; knowledgeVersionRef?: string;
}) {
  const [material, setMaterial] = useState('');
  const renew = useCallback((page: SourcePreviewPage, signal: AbortSignal) =>
    client.sourcePreviewAccess(spaceRef, page.source_version_ref, page.after_ref ?? undefined, page.locate_node ?? undefined, signal), [client, spaceRef]);
  const { value, message, busy, load: read, clear } = useAuthorizedContent<SourcePreviewPage>(client, spaceRef, renew);
  const load = useCallback((after?: string, node?: number) => read(signal => client.sourcePreview(spaceRef, versionRef, after, node, signal)),
    [client, spaceRef, versionRef, read]);
  useEffect(() => { void load(undefined, locateNode); return () => { clear(''); }; }, [load, locateNode, clear]);
  return <section className="content-distribution" aria-label="资料内容分布">
    <div className="help-label"><h2>按原文顺序</h2>
      <HelpPopover label="内容分布说明">内容按原文顺序排列。展开一段即可查看它的检索切片。核对表格或上下文时请以原文为准。</HelpPopover>
    </div>
    {busy && <p role="status">正在核对权限并读取正文…</p>}
    {message && <p role="status">{message}</p>}
    {value && !value.items.length && <p>本页没有当前允许预览的内容段。</p>}
    {value?.items.map((item, index) => <article className="detail-row" key={item.material_ref}>
      <strong>{item.material_kind === 'table' ? '表格' : '正文'} · {item.node_ordinal ?? index + 1}</strong>
      {item.material_kind === 'table' ? <TableText text={item.text} /> : <pre className="source-preview-text">{item.text}</pre>}
      {item.truncated && <p>本段较长，已截取开头；完整内容仍保留在资料库中。</p>}
      <button className="control control--quiet" aria-expanded={material === item.material_ref} onClick={() => setMaterial(current => current === item.material_ref ? '' : item.material_ref)}>检索切片</button>
      {material === item.material_ref && <StoredSlices client={client} spaceRef={spaceRef} versionRef={versionRef}
        materialRef={material} original={item.truncated ? undefined : item.text} initialVersion={knowledgeVersionRef} />}
    </article>)}
    <div className="action-row"><button className="control" disabled={busy} onClick={() => void load()}>重新读取首页</button>
      {value?.next_after_ref && <button className="control" disabled={busy} onClick={() => void load(value.next_after_ref ?? undefined)}>下一页</button>}
    </div>
  </section>;
}
