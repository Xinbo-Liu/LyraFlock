/** 消息草稿和附件菜单共用本地文件；只有显式入库动作才选择知识空间。 */
import { useRef, useState } from 'react';
import { Icon } from '../shared/Icon';
import type { BusinessWorkbenchApiClient } from '../api/client';
import { attachmentFileAccept } from '../api/attachmentFiles';
import { AttachmentFileCard } from '../materials/AttachmentPreview';
import type { UploadConversation } from '../knowledge/uploadActivity';
import { ChatUploadButton } from './ChatUploadButton';

export const attachToMessageLabel = '添加到本条消息';

type UploadedAttachment = { conversationId: string; attachmentRef: string };
export type StagedFile = { key: string } & (
  { file: File; uploaded?: UploadedAttachment }
  | { file?: never; filename: string; uploaded: UploadedAttachment }
);

/** items 与 files 是同一次传输的两种视图，只采用其中一份文件集合。 */
export function transferredFiles(transfer: DataTransfer): { files: File[]; unreadable: boolean } {
  const items = Array.from(transfer.items ?? []).filter(item => item.kind === 'file');
  const files = items.flatMap(item => {
    try { const file = item.getAsFile(); return file ? [file] : []; }
    catch { return []; }
  });
  if (files.length) return { files, unreadable: files.length < items.length };
  const fallback = Array.from(transfer.files ?? []);
  return { files: fallback, unreadable: items.length > 0 && !fallback.length };
}

export function ChatDraftAttachments({ files, client, conversation, disabled, onPreview, onRemove, onReplace }: {
  files: StagedFile[]; client: BusinessWorkbenchApiClient; conversation?: UploadConversation; disabled: boolean;
  onPreview: (item: StagedFile) => void; onRemove: (key: string) => void; onReplace: (key: string, file: File) => void;
}) {
  const [expanded, setExpanded] = useState<string>();
  if (!files.length) return null;
  return <ul className="draft-attachments" aria-label="待发送附件">{files.map(item => {
    const filename = item.file ? item.file.name : item.filename;
    const showActions = expanded === item.key;
    return <li key={item.key}>
      <AttachmentFileCard filename={filename} file={item.file} onOpen={() => onPreview(item)}>
        <button type="button" className="control control--quiet control--icon" disabled={disabled}
          aria-expanded={showActions} aria-label={`更多附件操作 · ${filename}`} title={conversation ? '替换或存入文件库' : '替换附件'}
          onClick={() => setExpanded(showActions ? undefined : item.key)}><Icon name="more" /></button>
        <button type="button" className="control control--quiet control--icon" disabled={disabled}
          aria-label={`移除 ${filename}`} title="移除附件" onClick={() => onRemove(item.key)}><Icon name="close" /></button>
        <div className="draft-file-options" hidden={!showActions}>
          <label className="control control--quiet">替换<input className="visually-hidden" type="file" accept={attachmentFileAccept}
            aria-label={`替换 ${filename}`} disabled={disabled} onChange={event => {
              const file = event.target.files?.[0]; event.target.value = ''; if (file) onReplace(item.key, file);
            }} /></label>
          {conversation && <ChatUploadButton client={client} conversation={conversation} disabled={disabled}
            {...(item.file ? { files: [item.file] } : { attachment: { attachment_ref: item.uploaded.attachmentRef, filename } })} />}
        </div>
      </AttachmentFileCard>
    </li>;
  })}</ul>;
}

export function ChatAttachmentActions({ client, conversation, question, spaceRef, disabled, questionReady, libraryAvailable, files, onAdd }: {
  client: BusinessWorkbenchApiClient; conversation: UploadConversation; question: string; spaceRef?: string;
  disabled: boolean; questionReady: boolean; libraryAvailable: boolean; files: StagedFile[]; onAdd: (files: File[]) => void;
}) {
  const menu = useRef<HTMLDetailsElement>(null);
  return <details className="attachment-menu" ref={menu} onBlur={event => {
    if (event.relatedTarget instanceof Node && !event.currentTarget.contains(event.relatedTarget)) event.currentTarget.open = false;
  }} onKeyDown={event => {
    if (event.target instanceof Element && event.target.closest('dialog')) return;
    if (event.key === 'Escape' && menu.current?.open) {
      event.preventDefault(); menu.current.open = false; menu.current.querySelector('summary')?.focus();
    }
  }}>
    <summary className="control" aria-disabled={disabled} onClick={event => { if (disabled) event.preventDefault(); }} aria-label="添加附件"
      aria-description={files.length ? `本条消息已添加 ${files.length} 份会话附件` : undefined} title="添加附件">
      <Icon name="attachment" /><span>附件</span>
      {files.length > 1 && <small aria-hidden="true">{files.length}</small>}
    </summary>
    <div className="attachment-menu-actions">
      <label className="control control--quiet">{attachToMessageLabel}<input type="file" multiple accept={attachmentFileAccept}
        aria-label="添加会话附件" className="visually-hidden" disabled={disabled} onChange={event => {
          const chosen = Array.from(event.target.files ?? []); event.target.value = '';
          if (chosen.length) onAdd(chosen); if (menu.current) menu.current.open = false;
        }} /></label>
      {libraryAvailable && <ChatUploadButton client={client} conversation={conversation} question={question}
        files={files.flatMap(item => item.file ? [item.file] : [])} spaceRef={spaceRef} disabled={disabled || !questionReady} />}
      {libraryAvailable && !questionReady && <small>请在设置中刷新或调整外部数据服务，再存入并提问。</small>}
    </div>
  </details>;
}
