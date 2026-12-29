/** 文件卡不预取会话原件；打开后按来源核权，关闭、失权或离开时释放读取对象。 */
import { useCallback, useEffect, useId, useRef, useState, type ReactNode } from 'react';
import { BusinessWorkbenchApiError, type BusinessWorkbenchApiClient, type SourceFilesPage } from '../api/client';
import { attachmentPosition, sourceLocation } from '../knowledge/sourceLocation';
import { useAuthorizedContent } from '../shared/useAuthorizedContent';
import { FilePreview } from './FilePreview';
import { OriginalDocument } from './OriginalDocument';
import { citationTarget, materialViewerHref, type MaterialTarget } from './viewerRoute';
import './AttachmentPreview.css';

export type AttachmentPreviewSource =
  | { kind: 'local'; file: File }
  | { kind: 'attachment'; conversationId: string; attachmentRef: string; filename: string; versionRef?: string; contentDigest?: string | null }
  | { kind: 'library'; spaceRef: string; versionRef: string; target?: MaterialTarget };

export function AttachmentFileCard({ filename, file, onOpen, children }: {
  filename: string; file?: File; onOpen: () => void; children?: ReactNode;
}) {
  const [thumbnail, setThumbnail] = useState<{ file: File; url: string } | null>(null);
  useEffect(() => {
    if (!file || !['image/png', 'image/jpeg'].includes(file.type)) return;
    const url = URL.createObjectURL(file);
    setThumbnail({ file, url });
    return () => URL.revokeObjectURL(url);
  }, [file]);
  return <div className="attachment-file-card">
    <button className="attachment-file-open" type="button" onClick={onOpen} aria-label={`预览 ${filename}`}>
      {thumbnail && thumbnail.file === file && <img src={thumbnail.url} alt="" />}
      <span><strong title={filename}>{filename}</strong><small>{filename.includes('.') ? filename.split('.').pop()?.toUpperCase() : '文件'} · 打开预览</small></span>
    </button>
    {children && <div className="attachment-file-actions">{children}</div>}
  </div>;
}

export function AttachmentPreview({ client, source, locator, title, quote, onClose, onAccessInvalidated, children }: {
  client: BusinessWorkbenchApiClient; source: AttachmentPreviewSource; locator?: string; title?: string;
  quote?: string | null; onClose: () => void; onAccessInvalidated?: () => void; children?: ReactNode;
}) {
  const dialog = useRef<HTMLDialogElement>(null), heading = useId();
  useEffect(() => {
    const element = dialog.current, trigger = document.activeElement;
    element?.showModal();
    return () => {
      element?.close();
      if (trigger instanceof HTMLElement && trigger.isConnected) trigger.focus({ preventScroll: true });
    };
  }, []);
  const header = (actions?: ReactNode) => <header className="dialog-heading"><h2 id={heading}>{title ?? (source.kind === 'local' ? source.file.name
      : source.kind === 'attachment' ? source.filename : '引用原件')}</h2>
      {actions}
      <button type="button" className="control" onClick={onClose} autoFocus>关闭预览</button></header>
  const excerpt = (children || locator) && <div className="preview-excerpt">
      {children}
      {locator && <p className="preview-location">{sourceLocation(locator)}</p>}
    </div>;
  return <dialog ref={dialog} className="attachment-preview" aria-labelledby={heading}
    onCancel={event => { event.preventDefault(); onClose(); }}>
    {source.kind === 'library'
      ? <>{header()}<LibraryPreview excerpt={excerpt} key={JSON.stringify([source.spaceRef, source.versionRef])} client={client} source={source} locator={locator}
        onAccessInvalidated={onAccessInvalidated} /></>
      : <AttachmentContent headingAndQuote={actions => <>{header(actions)}{excerpt}</>} client={client} source={source} locator={locator} quote={quote}
        onClose={onClose} onAccessInvalidated={onAccessInvalidated} />}
  </dialog>;
}

function AttachmentContent({ headingAndQuote, client, source, locator, quote, onClose, onAccessInvalidated }: {
  headingAndQuote: (actions?: ReactNode) => ReactNode;
  client: BusinessWorkbenchApiClient; source: Extract<AttachmentPreviewSource, { kind: 'local' | 'attachment' }>;
  locator?: string; quote?: string | null; onClose: () => void; onAccessInvalidated?: () => void;
}) {
  const callbacks = useRef({ onClose, onAccessInvalidated }); callbacks.current = { onClose, onAccessInvalidated };
  const [content, setContent] = useState<{ file: File; url: string; identity: File | string; generation: number; verifiedImageDigest?: string } | null>(null);
  const [error, setError] = useState(''), [revision, setRevision] = useState(0);
  const local = source.kind === 'local' ? source.file : undefined;
  const conversation = source.kind === 'attachment' ? source.conversationId : '';
  const ref = source.kind === 'attachment' ? source.attachmentRef : '';
  const version = source.kind === 'attachment' ? source.versionRef : undefined;
  const expected = source.kind === 'attachment' ? source.contentDigest : undefined;
  const identity = local ?? JSON.stringify([conversation, ref, version, expected]);
  const session = client.sessionGeneration;
  const visible = content?.identity === identity && content.generation === session ? content : null;
  useEffect(() => {
    const controller = new AbortController(), generation = client.sessionGeneration;
    let url = '', checking = false;
    let digest: string | null = null;
    let timer: ReturnType<typeof setInterval> | undefined;
    const active = () => !controller.signal.aborted && generation === client.sessionGeneration;
    const discard = (message: string) => {
      controller.abort();
      if (url) { URL.revokeObjectURL(url); url = ''; }
      setContent(null); setError(message);
      clearInterval(timer);
    };
    const changed = () => { discard('内容已清除，请重新打开以核对当前权限。'); callbacks.current.onClose(); };
    const revoked = () => { changed(); callbacks.current.onAccessInvalidated?.(); };
    const hidden = () => { if (document.hidden) changed(); };
    const matches = (value: Awaited<ReturnType<typeof client.attachmentMetadata>>) =>
      value.attachment_ref === ref && value.conversation_id === conversation
      && (version === undefined ? value.state !== 'pending' : value.state === 'attached' && value.sha256 === version)
      && (!expected || expected === 'sha256:' + value.sha256);
    const check = async () => {
      if (generation !== client.sessionGeneration) { changed(); return; }
      if (digest === null || checking || !active()) return;
      checking = true;
      try {
        const value = await client.attachmentMetadata(conversation, ref, controller.signal);
        if (active() && (!matches(value) || value.sha256 !== digest)) revoked();
      } catch { if (active()) revoked(); }
      finally { checking = false; }
    };
    setContent(null); setError('');
    const account = new BroadcastChannel('lyraflock-workbench-account'); account.onmessage = changed;
    const updates = new BroadcastChannel('lyraflock-workbench-data'); updates.onmessage = () => void check();
    document.addEventListener('visibilitychange', hidden);
    void (async () => {
      try {
        let file = local, verifiedImageDigest: string | undefined;
        if (!file) {
          const metadata = await client.attachmentMetadata(conversation, ref, controller.signal);
          if (!active()) return;
          if (metadata.state === 'pending') throw new Error('原件尚未接收完成，请稍后重试。');
          if (!matches(metadata)) { revoked(); return; }
          digest = metadata.sha256;
          file = await client.attachmentFile(conversation, ref, metadata, controller.signal);
          if (!active()) return;
          if (version && expected && ['image/jpeg', 'image/png'].includes(metadata.media_type)
            && crypto.subtle && typeof file.arrayBuffer === 'function') {
            const bytes = new Uint8Array(await crypto.subtle.digest('SHA-256', await file.arrayBuffer()));
            const actual = Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('');
            if (!active()) return;
            if (actual !== version || file.size !== metadata.size_bytes || file.type !== metadata.media_type) {
              revoked(); return;
            }
            verifiedImageDigest = expected;
          }
        }
        if (!active() || document.hidden) return;
        url = URL.createObjectURL(file);
        setContent({ file, url, identity, generation, verifiedImageDigest });
        if (!local) timer = setInterval(() => void check(), 2000);
      } catch (reason) {
        if (active()) {
          setError(reason instanceof Error ? reason.message : '原件读取失败。');
          if (reason instanceof BusinessWorkbenchApiError && [401, 403, 404, 410].includes(reason.status)) revoked();
        }
      }
    })();
    return () => {
      controller.abort(); clearInterval(timer); account.close(); updates.close();
      document.removeEventListener('visibilitychange', hidden);
      if (url) URL.revokeObjectURL(url);
    };
  }, [client, local, conversation, ref, version, expected, identity, revision, session]);
  const position = locator ? attachmentPosition(locator, quote, visible?.verifiedImageDigest) : {};
  const readParagraph = useCallback(async () => quote ?? null, [quote]);
  return <>
    {headingAndQuote((visible || source.kind === 'attachment') && <a className="control control--quiet preview-download"
      aria-label="下载原文件" download={visible?.file.name ?? (source.kind === 'attachment' ? source.filename : local?.name)}
      href={visible?.url ?? (source.kind === 'attachment' ? client.attachmentDownloadPath(conversation, ref) : undefined)}>下载</a>)}
    {error && <div className="preview-failure" role="alert">{error}
      <button className="control" onClick={() => setRevision(value => value + 1)}>重新读取</button>
    </div>}
    {!visible && !error && <p role="status">{local ? '正在打开文件…' : '正在核对权限并读取原件…'}</p>}
    {visible && <FilePreview blob={visible.file} url={visible.url} filename={visible.file.name}
      position={position} readParagraph={readParagraph} />}
    {locator && visible && <p className="muted">{visible.file.type.startsWith('image/')
      ? position.referenceBounds ? '实线标出目标，虚线标出参照。请对照原图核实识别范围。'
        : position.imageBounds ? '框线对应本条引用保存的图像区域。' : '该引用没有可核对的区域坐标，当前显示整张原图。'
      : position.page ? `引用指向第 ${position.page} 页；嵌图的局部坐标不覆盖到整页。`
        : position.sheet ? '引用保留了工作表位置；单元格按已保存的位置核对。'
          : position.wordNode ? '按引用文字核对原文段落。'
            : '当前显示完整文档；请按引用中的嵌图、图表或结构位置核对。'}</p>}
  </>;
}

function LibraryPreview({ client, source, locator = '', onAccessInvalidated, excerpt }: {
  excerpt: ReactNode;
  client: BusinessWorkbenchApiClient; source: Extract<AttachmentPreviewSource, { kind: 'library' }>; locator?: string;
  onAccessInvalidated?: () => void;
}) {
  const { spaceRef, versionRef } = source;
  const [selected, setSelected] = useState('');
  const renew = useCallback((_value: SourceFilesPage, signal: AbortSignal) => client.sourceFilesAccess(spaceRef, versionRef, signal),
    [client, spaceRef, versionRef]);
  const { value, busy, message, load, clear } = useAuthorizedContent(client, spaceRef, renew, onAccessInvalidated);
  const read = useCallback(() => load(signal => client.sourceFiles(spaceRef, versionRef, signal)), [load, client, spaceRef, versionRef]);
  useEffect(() => { void read(); return () => clear(''); }, [read, clear]);
  const file = value?.items.find(item => item.source_object_ref === selected) ?? value?.items[0];
  const target = source.target ?? citationTarget(spaceRef, versionRef, locator);
  return <div className="library-preview">
    <div className="preview-reference">
      {excerpt}
      {busy && <p role="status">正在核对资料版本与阅读权限…</p>}
    {message && <p role="alert">{message}</p>}
    <div className="action-row preview-access"><button className="control control--quiet" disabled={busy} onClick={() => void read()}>重新核对权限</button>
      <a className="control control--quiet" href={materialViewerHref(target)}>查看原文与内容分布</a></div>
    </div>
    {value && file && <OriginalDocument choices={{ items: value.items, onSelect: setSelected }} client={client} target={target} file={file} visible
      wordNode={value?.items.length === 1 ? target.node : undefined} locator={value?.items.length === 1 ? locator : undefined}
      onAccessInvalidated={onAccessInvalidated} />}
    {value && !file && <p>当前没有允许读取的原文件，可从内容分布核对仍获授权的材料。</p>}
  </div>;
}
