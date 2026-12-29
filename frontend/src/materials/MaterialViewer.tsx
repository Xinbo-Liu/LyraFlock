/** 独立资料查看页；聊天和文件库只传身份及可靠位置，内容始终按当前账户重新读取。 */
import type { KnowledgeClient } from '../api/knowledgeClient';
import './MaterialViewer.css';
import { useCallback, useEffect, useState } from 'react';
import type { SourceFilesPage } from '../api/client';
import { useAuthorizedContent } from '../shared/useAuthorizedContent';
import { ContentDistribution } from './ContentDistribution';
import { OriginalDocument } from './OriginalDocument';
import type { MaterialTarget } from './viewerRoute';

export function MaterialViewer({ client, target, presentation = 'default' }: { client: KnowledgeClient; target: MaterialTarget; presentation?: 'default' | 'library' }) {
  const [chosenTab, setTab] = useState<'original' | 'structure' | null>(null);
  const [selected, setSelected] = useState('');
  const renew = useCallback((_page: SourceFilesPage, signal: AbortSignal) => client.sourceFilesAccess(target.spaceRef, target.versionRef, signal),
    [client, target.spaceRef, target.versionRef]);
  const { value, message, busy, load: read, clear } = useAuthorizedContent<SourceFilesPage>(client, target.spaceRef, renew);
  const load = useCallback(() => read(signal => client.sourceFiles(target.spaceRef, target.versionRef, signal)),
    [client, target.spaceRef, target.versionRef, read]);
  useEffect(() => { void load(); return () => clear(''); }, [load, clear]);
  const file = value?.items.find(item => item.source_object_ref === selected) ?? value?.items[0];
  const wordNode = target.fromCitation && target.wordText && value?.items.length === 1 && file?.can_read
    && file.filename.toLowerCase().endsWith('.docx') ? target.node : undefined;
  const hasOriginalLocation = Boolean(target.page || target.sheet || wordNode !== undefined);
  const tab = chosenTab ?? ((target.node !== undefined || target.fromCitation) && !hasOriginalLocation ? 'structure' : 'original');
  return <section className={`material-viewer${presentation === 'library' ? ' material-viewer--library' : ''}`} aria-label="资料预览">
    <header className="section-title">
      <div><h1>{value?.items.length === 1 ? file?.filename : '资料预览'}</h1>
        {file && <details className="viewer-version"><summary>资料版本：{file.version_label ?? '待核对'}</summary><p className="reference">{target.versionRef}</p></details>}
      </div>
      <a className="control control--quiet" href={target.returnTo ?? '#/materials'}>返回原入口</a>
    </header>
    <div className="viewer-toolbar">
      <div className="view-tabs" role="tablist" aria-label="资料查看方式">
        <button className="control" role="tab" aria-selected={tab === 'original'} onClick={() => setTab('original')}>原文</button>
        <button className="control" role="tab" aria-selected={tab === 'structure'} onClick={() => setTab('structure')}>内容分布</button>
      </div>
      {!message && <button className="control control--quiet" disabled={busy} onClick={() => void load()}>刷新资料</button>}
    </div>
    {busy && <p role="status">正在读取资料目录…</p>}
    {message && <div className="preview-failure" role="status">
      <div><strong>原文件目录暂时无法读取</strong><p>{message}</p></div>
      <button className="control" disabled={busy} onClick={() => void load()}>刷新资料</button>
    </div>}
    {value && file && <OriginalDocument choices={{ items: value.items, onSelect: setSelected }} client={client} target={target} file={file}
      visible={tab === 'original'} wordNode={wordNode} onViewStructure={() => setTab('structure')} />}
    {value && !file && tab === 'original' && <p>当前没有允许读取的原文件，可核对内容分布中的获准材料。</p>}
    {value && target.fromCitation && !hasOriginalLocation && <p className="muted">{target.node !== undefined
      ? '该引用保留了解析片段位置，可在内容分布中核对；未提供可确认的原文件页码。'
      : '该引用未保留可确认的原文件坐标，请结合引用摘录与内容分布核对。'}</p>}
    {tab === 'structure' && (value || message || chosenTab === 'structure') && <ContentDistribution client={client} spaceRef={target.spaceRef} versionRef={target.versionRef}
      locateNode={target.node} knowledgeVersionRef={target.knowledgeVersionRef} />}
  </section>;
}
