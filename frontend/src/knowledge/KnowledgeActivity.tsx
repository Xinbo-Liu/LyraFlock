/** 会话持有上传任务；只有活动入口和资料工作区订阅上传变化，应用壳不订阅进度。 */
import type { KnowledgeActivityClient } from '../api/knowledgeClient';
import { createContext, useContext, useEffect, useMemo, useRef, type ReactNode } from 'react';
import { Icon } from '../shared/Icon';
import { CopyTextButton } from '../shared/CopyTextButton';
import { conversationHref } from '../shared/workspaces';
import { KnowledgeUploads, RecentUploads } from './KnowledgeUploads';
import { UploadForm, UploadVisibility } from '../materials/UploadForm';
import './UploadActivity.css';
import { useKnowledgeOperations, type KnowledgeOperations } from './useKnowledgeOperations';
import { useKnowledgeUploads, type KnowledgeUploadsModel } from './useKnowledgeUploads';
import type { UploadScope } from './uploadActivity';

const Operations = createContext<KnowledgeOperations | null>(null);
const Uploads = createContext<KnowledgeUploadsModel | null>(null);
const UploadCommands = createContext<Pick<KnowledgeUploadsModel, 'start'> | null>(null);
const UploadChanges = createContext<Record<string, number>>({});

export function KnowledgeActivityProvider({ client, children }: { client: KnowledgeActivityClient; children: ReactNode }) {
  const operations = useKnowledgeOperations(client);
  const uploads = useKnowledgeUploads(client, operations);
  const current = useRef(uploads); current.current = uploads;
  const commands = useMemo(() => ({ start: (...args: Parameters<KnowledgeUploadsModel['start']>) => current.current.start(...args) }), []);
  return <Operations value={operations}><UploadCommands value={commands}><UploadChanges value={uploads.changes}>
    <Uploads value={uploads}>{children}</Uploads>
  </UploadChanges></UploadCommands></Operations>;
}

export function useActivityOperations() {
  const value = useContext(Operations);
  if (!value) throw new Error('资料活动尚未初始化');
  return value;
}

export function useActivityUploads() {
  const value = useContext(Uploads);
  if (!value) throw new Error('上传活动尚未初始化');
  return value;
}

export function useUploadCommands() {
  const value = useContext(UploadCommands);
  if (!value) throw new Error('上传活动尚未初始化');
  return value;
}

export function useUploadChanges(spaceRef: string) { return useContext(UploadChanges)[spaceRef] ?? 0; }

export function RecentUploadActivity({ scope }: { scope: UploadScope }) {
  return <RecentUploads model={useActivityUploads()} scope={scope} />;
}

export function UploadActivityTrigger() {
  const uploads = useActivityUploads();
  const count = uploads.pendingActivities.length;
  return <>
    {uploads.completion > 0 && !uploads.panelOpen && <span className="upload-completion" role="status">
      <Icon name="check" />{uploads.completion} 份文件已完成分析
      <button type="button" className="control control--quiet control--icon" aria-label="关闭上传完成提示" onClick={uploads.dismissCompletion}><Icon name="close" /></button>
    </span>}
    {!uploads.needsAttention && <button className="alert-center" type="button" aria-label="上传通知" title="查看上传记录"
      aria-expanded={uploads.panelOpen} aria-controls="upload-activity-panel" onClick={() => uploads.setPanelOpen(true)}>
      <Icon name="bell" /></button>}
    {uploads.needsAttention && <button className="control upload-tray-trigger" title="查看上传进度"
      aria-label={`上传进度${count ? `（${count}）` : ''}`}
      aria-expanded={uploads.panelOpen} aria-controls="upload-activity-panel"
      onClick={() => { if (uploads.panelOpen) uploads.closePanel(); else uploads.setPanelOpen(true); }}>
      <Icon name="upload" /><span className="upload-tray-label">上传进度</span>
      {count > 0 && <span className="upload-tray-count">{count}</span>}
    </button>}
  </>;
}

function UploadQuestionReceipts({ uploads }: { uploads: KnowledgeUploadsModel }) {
  const { questions, canLeave } = uploads;
  if (!questions.items.length) return null;
  const receivable = new Set(uploads.activities.filter(file => !file.denied && !file.expired && !file.inputRejected)
    .map(file => file.operationRef));
  return <>
    {questions.items.map((item, index) => {
      const received = Object.values(item.receipts);
      const unsent = item.phase === 'receiving' && item.selection.operation_refs.some(ref => !received.includes(ref) && !receivable.has(ref));
      const saved = item.phase === 'saved';
      const notAdmitted = item.phase === 'not_admitted';
      let status = '正在接收文件和问题，请保持页面打开。';
      if (unsent) status = '指定文件未能用于本次提问，问题尚未提交。';
      else if (item.phase === 'unconfirmed') status = '问题的保存回执尚未确认。';
      else if (notAdmitted) status = '此问题未受理，文件的上传与分析仍保留。';
      else if (item.phase === 'unavailable') status = '原会话已不可用，无法继续核对问题。';
      else if (saved) {
        if (canLeave && index === questions.items.length - 1) status = '文件和问题已保存，可以关闭页面。';
        else status = received.every(Boolean) ? '本次文件和问题已保存。' : '指定文件和问题已保存，本批还有文件未确认接收。';
      }
      return <section key={item.key} aria-label="上传提问" className={`upload-receipt${saved ? ' is-saved' : ''}`}>
        <span className="upload-receipt-mark"><Icon name={saved ? 'check' : 'info'} /></span><div>
        <p role="status">{status}</p>
        {item.phase === 'unconfirmed' && <><p>{item.error}</p>
          <button className="control" onClick={() => questions.retry(item)}>核对原问题</button></>}
        {notAdmitted && <><p>{item.text}</p><p>可复制原问题，在对话中重新核对目标后发送，或结束此问题提交。</p></>}
        <div className="action-row">{notAdmitted && <CopyTextButton text={item.text} label="复制原问题" />}
        {item.conversationId && (saved || notAdmitted) &&
          <a className="upload-link" href={conversationHref(item.conversationId)}
            onClick={uploads.closePanel}>{saved ? '查看对话' : '返回对话'}<Icon name="arrow" /></a>}
        {(unsent || notAdmitted || saved && !received.every(Boolean) || item.phase === 'unavailable') && <button className="control control--quiet"
          onClick={() => questions.dismiss(item)}>{unsent ? '放弃未提交的问题' : notAdmitted ? '结束此问题提交' : '收起提示'}</button>}</div></div>
      </section>;
    })}
  </>;
}

export function UploadActivityPanel({ onOpenProcessing }: {
  onOpenProcessing: (spaceRef: string, operationRef: string) => void;
}) {
  const uploads = useActivityUploads();
  const returnFocus = useRef<HTMLElement | null>(null);
  const dialog = useRef<HTMLDialogElement>(null);
  const editing = Boolean(uploads.draft);
  useEffect(() => {
    const element = dialog.current;
    if (!element) return;
    if (uploads.panelOpen) {
      returnFocus.current ??= document.activeElement instanceof HTMLElement ? document.activeElement : null;
      const wasOpen = element.open;
      if (wasOpen) element.close();
      if (editing) element.showModal();
      else {
        element.open = true;
        if (!wasOpen) element.querySelector<HTMLButtonElement>('header button')?.focus({ preventScroll: true });
      }
    } else {
      if (element.open) element.close();
      if (returnFocus.current?.isConnected && (element.contains(document.activeElement) || document.activeElement === document.body))
        returnFocus.current.focus({ preventScroll: true });
      returnFocus.current = null;
    }
  }, [uploads.panelOpen, editing]);
  useEffect(() => {
    if (!uploads.panelOpen || editing) return;
    const outside = (event: PointerEvent) => {
      if (event.target instanceof Element && !dialog.current?.contains(event.target)
          && !event.target.closest('[aria-controls="upload-activity-panel"]')) uploads.closePanel();
    };
    document.addEventListener('pointerdown', outside);
    return () => document.removeEventListener('pointerdown', outside);
  }, [uploads.panelOpen, editing]);
  return <dialog ref={dialog} id="upload-activity-panel" className="library-upload-drawer" aria-labelledby="upload-panel-title"
    onPointerDown={() => { if (!editing) uploads.setPanelOpen(true); }}
    onFocusCapture={event => { if (!editing && event.target.matches(':focus-visible')) uploads.setPanelOpen(true); }}
    onKeyDown={event => {
      if (editing) return;
      if (event.key === 'Escape') { event.preventDefault(); uploads.closePanel(); }
      else uploads.setPanelOpen(true);
    }}
    onCancel={event => { event.preventDefault(); uploads.closePanel(); }}>
    {uploads.panelOpen && <>
      <header className="upload-drawer-heading"><Icon name="upload" /><h2 id="upload-panel-title">{uploads.draft
        ? uploads.draft.activityRef ? '继续原上传' : uploads.draft.source ? '更新资料版本' : '上传资料'
        : '上传进度'}</h2>
        <button className="control control--quiet control--icon" aria-label="关闭上传面板" onClick={uploads.closePanel}><Icon name="close" /></button>
      </header>
      <div className="upload-drawer-content">
        {uploads.storageWarning && <p role="status" className="notice">{uploads.storageWarning}</p>}
        {uploads.message && <p role="status" className="notice">{uploads.message}</p>}
        {uploads.draft ? <UploadForm key={uploads.draft.sequence} model={uploads} /> : <>
          <UploadQuestionReceipts uploads={uploads} />
          {!uploads.questions.items.length && uploads.transferPending &&
            <p role="status">文件尚未确认接收。</p>}
          {!uploads.activities.length && !uploads.questions.items.length && !uploads.transferPending && !uploads.message &&
            <p className="upload-empty" role="status">暂无上传记录</p>}
          <KnowledgeUploads model={uploads} onOpenProcessing={(spaceRef, operationRef) => {
            uploads.setPanelOpen(false); onOpenProcessing(spaceRef, operationRef);
          }} />
        </>}
      </div>
      {uploads.draft && <footer className="upload-submit-bar">
        <UploadVisibility draft={uploads.draft} />
        <button className="control control--quiet" disabled={uploads.busy} onClick={uploads.closeDraft}>放弃草稿</button>
        {uploads.draft.files.length > 0 && <button className="control" disabled={uploads.busy} onClick={uploads.closePanel} title="保留草稿并关闭">保留草稿</button>}
        <button className="control control--primary" type="submit" form="library-upload-form" aria-describedby="upload-visibility"
          disabled={uploads.busy || !uploads.draft.files.length || uploads.fileIssues.some(Boolean)}>
          {uploads.busy ? '正在准备…' : uploads.draft.activityRef ? '继续原上传' : uploads.draft.question?.trim() ? '上传并提问' : '上传并分析'}</button>
      </footer>}
    </>}
  </dialog>;
}
