/** 按已确认构建分页展示材料切片；重读沿用请求版本，资料或引用目标变化时取消旧请求。 */
import type { KnowledgeClient } from '../api/knowledgeClient';
import { useCallback, useEffect, useState } from 'react';
import type { StoredSlicePage } from '../api/client';
import { useAuthorizedContent } from '../shared/useAuthorizedContent';

export function StoredSlices({ client, spaceRef, versionRef, materialRef, initialVersion, original }: {
  client: Pick<KnowledgeClient, 'sessionGeneration' | 'storedSlices' | 'storedSlicesAccess'>;
  spaceRef: string; versionRef: string; materialRef: string; initialVersion?: string; original?: string;
}) {
  const [version, setVersion] = useState<string | undefined>(initialVersion);
  const renew = useCallback((page: StoredSlicePage, signal: AbortSignal) => client.storedSlicesAccess(spaceRef, versionRef, materialRef,
    page.knowledge_version_ref ?? undefined, page.after_ref ?? undefined, signal), [client, spaceRef, versionRef, materialRef]);
  const { value, message, busy, load: read, clear } = useAuthorizedContent<StoredSlicePage>(client, spaceRef, renew);
  const load = useCallback((selectedVersion?: string, after?: string) => {
    // 保存请求中的构建选择供失败后从首页重读；分页传入已展示页的实际版本。
    setVersion(selectedVersion);
    return read(signal => client.storedSlices(spaceRef, versionRef, materialRef, selectedVersion, after, signal));
  }, [client, spaceRef, versionRef, materialRef, read]);
  useEffect(() => { void load(initialVersion); return () => clear(''); }, [load, initialVersion, clear]);
  const resolvedVersion = value?.knowledge_version_ref;
  useEffect(() => {
    // 正文失效后保留已确认的版本身份，重新授权读取不会转向另一默认构建。
    if (resolvedVersion) setVersion(resolvedVersion);
  }, [resolvedVersion]);
  const selectedVersion = resolvedVersion ?? version;
  return <section className="stored-slices" aria-label="检索切片">
    <h4>检索切片</h4>{busy && <p role="status">正在读取切片…</p>}{message && <p role="status">{message}</p>}
    {value && !value.knowledge_version_ref && <p>尚未构建检索切片。</p>}
    {value?.knowledge_version_ref && !value.items.length && <p>此构建版本未为当前结构建立检索切片，完整内容仍可从原文与解析结构查看。</p>}
    {value && value.knowledge_versions.length > 0 && <label>构建版本 <select value={value.knowledge_version_ref ?? ''}
      onChange={event => void load(event.target.value)}>{value.knowledge_versions.map(ref =>
        <option key={ref} value={ref}>{ref}</option>)}</select></label>}
    {value?.items.map(item => <article key={item.evidence_unit_ref}>
      <details className="usage-note">
        <summary><h5>切片 {item.ordinal + 1}{item.requires_context && ' · 仅供定位'}{item.truncated && ' · 仅显示开头'}</h5></summary>
        <p>{item.token_count} tokens · 材料字节范围 {item.start_byte}—{item.end_byte_exclusive}</p>
        {item.requires_context && <p>此片段用于检索定位。行列关系和完整内容请查看原文或解析结构。</p>}
        {item.truncated && !item.requires_context && <p>完整内容请查看原文或解析结构。</p>}
      </details>
      {!item.truncated && item.text === original
        ? <p className="slice-match">切片与本段正文相同</p>
        : <pre className="source-preview-text">{item.text}</pre>}
    </article>)}
    <div className="action-row"><button className="control" disabled={busy} onClick={() => void load(selectedVersion)}>重新读取切片</button>
      {value?.next_after_ref && <button className="control" disabled={busy} onClick={() => void load(selectedVersion, value.next_after_ref ?? undefined)}>下一页切片</button>}</div>
  </section>;
}
