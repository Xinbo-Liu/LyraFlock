/** 首次查看原文时读取文件；切换查看方式保留已读对象供预览与下载使用，失权或卸载时取消读取并释放。 */
import type { KnowledgeClient } from '../api/knowledgeClient';
import { useCallback, useEffect, useRef, useState } from 'react';
import { BusinessWorkbenchApiError, type SourceFilesPage } from '../api/client';
import type { MaterialTarget } from './viewerRoute';
import { citationDocumentImage, citationImageBounds } from '../knowledge/sourceLocation';
import { FilePreview } from './FilePreview';

type DocumentProps = {
  client: Pick<KnowledgeClient, 'sourceOriginal' | 'sourceOriginalUrl' | 'sourcePreview'>;
  target: MaterialTarget; file: SourceFilesPage['items'][number]; visible: boolean; wordNode?: number; locator?: string;
  onAccessInvalidated?: () => void;
};

export function OriginalDocument({ choices, onViewStructure, ...document }: DocumentProps & {
  onViewStructure?: () => void;
  choices?: { items: SourceFilesPage['items']; onSelect: (ref: string) => void };
}) {
  const alternate = document.target.fromCitation && choices && choices.items[0]?.source_object_ref !== document.file.source_object_ref;
  return <div className="original-document" hidden={!document.visible}>
    {choices && choices.items.length > 1 && <label className="preview-original">
      <span>原文件</span>
      <select value={document.file.source_object_ref} onChange={event => choices.onSelect(event.target.value)}>
        {choices.items.map(item => <option key={item.source_object_ref} value={item.source_object_ref}>{item.filename}</option>)}
      </select>
    </label>}
    {document.file.can_read ? <OriginalContent key={document.file.source_object_ref} {...document} alternate={alternate} />
      : <div className="preview-failure"><div><strong>仅可阅读部分内容</strong>
        <p>当前仅有部分内容的阅读权限，无法预览或下载整份文件。</p></div>
        {onViewStructure && <button type="button" className="control" onClick={onViewStructure}>查看可读片段</button>}</div>}
  </div>;
}

// 切换文件时保留选择框焦点，原件内容随文件更换而卸载，及时释放前一份文件。
function OriginalContent({ client, target, file, visible, wordNode: requestedWordNode, locator, onAccessInvalidated, alternate }:
  DocumentProps & { alternate?: boolean }) {
  const invalidated = useRef(onAccessInvalidated); invalidated.current = onAccessInvalidated;
  const [content, setContent] = useState<{ blob: Blob; url: string } | null>(null);
  const [error, setError] = useState('');
  const [revision, setRevision] = useState(0);
  const [requested, setRequested] = useState(visible);
  const { spaceRef, versionRef } = target;
  const wordNode = target.wordText ? requestedWordNode : undefined;
  const documentImage = locator ? citationDocumentImage(locator) : undefined;
  const readParagraph = useCallback(async (signal: AbortSignal) => {
    if (wordNode === undefined || !file.can_read) return null;
    const page = await client.sourcePreview(spaceRef, versionRef, undefined, wordNode, signal);
    if (signal.aborted || page.source_version_ref !== versionRef || page.locate_node !== wordNode) return null;
    const item = page.items.find(entry => entry.node_ordinal === wordNode);
    return item?.material_kind === 'prose' && !item.truncated ? item.text : null;
  }, [client, spaceRef, versionRef, file.can_read, wordNode]);
  useEffect(() => { if (visible) setRequested(true); }, [visible]);
  useEffect(() => {
    const abort = new AbortController();
    let url = '';
    setContent(null); setError('');
    if (file.can_read && requested) void client.sourceOriginal(spaceRef, versionRef, file.source_object_ref, abort.signal).then(blob => {
      if (abort.signal.aborted) return;
      url = URL.createObjectURL(blob); setContent({ blob, url });
    }).catch(reason => {
      if (abort.signal.aborted) return;
      setError(reason instanceof Error ? reason.message : '原文件读取失败');
      if (reason instanceof BusinessWorkbenchApiError && [401, 403, 404, 410].includes(reason.status)) invalidated.current?.();
    });
    return () => { abort.abort(); if (url) URL.revokeObjectURL(url); };
  }, [client, spaceRef, versionRef, file.source_object_ref, file.can_read, revision, requested]);
  return <>
    <div className="action-row"><a className="control control--quiet" download={file.filename}
      href={content?.url ?? client.sourceOriginalUrl(spaceRef, versionRef, file.source_object_ref)}>下载原文件</a>
    </div>
    {error && <div className="preview-failure" role="alert"><div><strong>暂时无法打开原文件</strong><p>{error}</p></div>
      <button className="control" onClick={() => setRevision(value => value + 1)}>重试原文预览</button>
    </div>}
    {visible && !content && !error && <p role="status">正在核对权限并读取原文件…</p>}
    {visible && alternate && <p className="preview-position" role="status">
      当前浏览同版本的另一份原件，请按摘录核对。引用位置不用于此文件。
    </p>}
    {visible && !alternate && target.fromCitation && file.filename.toLowerCase().endsWith('.docx') && wordNode === undefined && !documentImage
      && <p className="preview-position">该引用未提供可确认的正文段落或嵌图对应关系，请在完整文档中核对。</p>}
    {visible && !alternate && target.fromCitation && file.filename.toLowerCase().endsWith('.xlsx')
      && target.sheet === undefined
      && <p className="preview-position">该引用未保存可确认的工作表位置，当前从首表浏览；请按引用内容选择工作表核对。</p>}
    {content && <div hidden={!visible}><FilePreview blob={content.blob} url={content.url} filename={file.filename}
      mediaType={file.media_type} position={alternate ? {} : { page: target.page, sheet: target.sheet,
        row: target.row, wordNode, wordDigest: target.wordDigest, imageBounds: locator ? citationImageBounds(locator) : undefined,
        documentImage }}
      readParagraph={readParagraph} /></div>}
  </>;
}
