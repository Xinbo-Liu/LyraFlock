/** 组织聊天与资料回收页签；聊天读取与修改分别维护状态，各领域服务负责权限与结果裁决。 */
import { useCallback, useEffect, useRef, useState } from 'react';
import { BusinessWorkbenchApiError, type BusinessWorkbenchApiClient, type ConversationTrashPage } from '../api/client';
import { MaterialTrash } from './MaterialTrash';
import type { KnowledgeOperations } from '../knowledge/useKnowledgeOperations';
import { formatProjectTime } from '../shared/projectTime';
import { publishWorkbenchChange, WORKBENCH_CHANGES_CHANNEL, type WorkbenchChange } from '../shared/workbenchChanges';
import './RecyclePage.css';
import { PageLayout } from '../shared/PageLayout';

export function RecyclePage({ client, operations, tab, spaceRef, onTab, onSpaceChange, onOpenChat, onOpenProcessing }: {
  client: BusinessWorkbenchApiClient; tab: 'chat' | 'materials'; spaceRef?: string;
  operations: KnowledgeOperations;
  onTab: (tab: 'chat' | 'materials') => void; onSpaceChange: (space: string) => void;
  onOpenChat: (id: string) => void; onOpenProcessing: (spaceRef: string, operationRef?: string) => void;
}) {
  return <PageLayout className="recycle-page" title="回收站" help={<>
    <p>恢复聊天后可继续提问，已取消的任务保持取消。</p>
    <p>回收资料会影响全部版本。恢复时会重新核对授权和有效期，超过截止时间无法恢复。</p>
  </>}>
    <div role="tablist" className="view-tabs" aria-label="回收类型">
      <button className="control" role="tab" aria-selected={tab === 'chat'} onClick={() => onTab('chat')}>聊天</button>
      <button className="control" role="tab" aria-selected={tab === 'materials'} onClick={() => onTab('materials')}>资料</button></div>
    {tab === 'chat' ? <ConversationTrash client={client} onOpen={onOpenChat} />
      : <MaterialTrash key={spaceRef} client={client} operations={operations} spaceRef={spaceRef}
          onSpaceChange={onSpaceChange} onOpenProcessing={onOpenProcessing} />}
  </PageLayout>;
}

export function ConversationTrash({ client, onOpen }: { client: BusinessWorkbenchApiClient; onOpen: (id: string) => void }) {
  const [page, setPage] = useState<ConversationTrashPage | null>(null), [error, setError] = useState('');
  const [loading, setLoading] = useState(false), [restored, setRestored] = useState('');
  const [changing, setChanging] = useState<'restore' | 'purge' | null>(null);
  const busy = loading || changing !== null;
  const [confirmation, setConfirmation] = useState<ConversationTrashPage['items'][number] | null>(null);
  const dialog = useRef<HTMLDialogElement>(null), confirmationFocus = useRef<HTMLElement | null>(null);
  const channel = useRef<BroadcastChannel | null>(null), request = useRef<AbortController | null>(null);
  const mounted = useRef(false), mutation = useRef(false);
  const cursor = useRef<string | undefined>(undefined);
  const load = useCallback(async (before?: string) => {
    request.current?.abort();
    const controller = new AbortController(); request.current = controller;
    setLoading(true); setError('');
    try {
      let result: ConversationTrashPage;
      try { result = await client.conversationTrash(before, controller.signal); }
      catch (reason) {
        if (!before || !(reason instanceof BusinessWorkbenchApiError) || reason.status !== 404 || controller.signal.aborted) throw reason;
        // 游标会话已恢复或被清理时回到首页；其他读取故障继续明确反馈。
        before = undefined;
        result = await client.conversationTrash(undefined, controller.signal);
      }
      if (!controller.signal.aborted) { cursor.current = before; setPage(result); }
    } catch (reason) {
      if (!controller.signal.aborted) { setPage(null); setError(reason instanceof Error ? reason.message : '回收站读取失败'); }
    } finally { if (!controller.signal.aborted) setLoading(false); }
  }, [client]);
  useEffect(() => {
    mounted.current = true;
    cursor.current = undefined;
    // 命令在途时暂停自动刷新；成功且页面可见时回读当前页，读取与提交分别结算。
    const refresh = () => { if (!document.hidden && !mutation.current) void load(cursor.current); };
    const visibility = () => { request.current?.abort(); setLoading(false); setPage(null); refresh(); };
    const changes = new BroadcastChannel(WORKBENCH_CHANGES_CHANNEL); channel.current = changes;
    changes.onmessage = (event: MessageEvent<WorkbenchChange>) => {
      if (event.data?.account === client.sessionAccount && event.data.kind !== 'tasks_changed'
        && event.data.kind !== 'mcp_preferences_changed') refresh();
    };
    const timer = window.setInterval(refresh, 30_000);
    document.addEventListener('visibilitychange', visibility); refresh();
    return () => {
      mounted.current = false; request.current?.abort(); window.clearInterval(timer); changes.close(); channel.current = null;
      document.removeEventListener('visibilitychange', visibility);
    };
  }, [client, load]);
  useEffect(() => {
    if (confirmation && !dialog.current?.open) dialog.current?.showModal();
    if (!confirmation && dialog.current?.open) { dialog.current.close(); confirmationFocus.current?.focus(); }
  }, [confirmation]);
  async function change(id: string, action: 'restore' | 'purge') {
    if (mutation.current) return;
    mutation.current = true; setChanging(action); setError('');
    request.current?.abort(); setLoading(false);
    const account = client.sessionAccount;
    try {
      if (action === 'restore') await client.restoreConversation(id); else await client.purgeConversation(id);
      publishWorkbenchChange({ kind: action === 'restore' ? 'conversation_restored' : 'conversation_purged',
        account, conversationId: id }, channel.current);
      if (!mounted.current) return;
      setConfirmation(null); setRestored(action === 'restore' ? id : '');
      if (!document.hidden) await load(cursor.current);
    } catch (reason) {
      if (mounted.current) setError(reason instanceof Error ? reason.message : '操作未完成，请刷新核对。');
    } finally { mutation.current = false; if (mounted.current) setChanging(null); }
  }
  return <section aria-label="聊天回收站" className="recycle-section">
    <div className="recycle-toolbar"><strong>聊天保留 7 天</strong>
      <div className="recycle-actions"><button className="control" disabled={busy} onClick={() => void load(cursor.current)}>刷新聊天回收站</button>
        {cursor.current && <button className="control" disabled={busy} onClick={() => void load()}>返回首页</button>}
      </div>
    </div>
    {error && <p className="recycle-error" role="alert">{error}</p>}{busy && <p className="recycle-status" role="status">{changing === 'restore' ? '正在恢复聊天…'
      : changing === 'purge' ? '正在永久删除聊天…' : '正在读取回收站…'}</p>}
    {restored && <p className="recycle-status restored" role="status">聊天已恢复。<button className="control" onClick={() => onOpen(restored)}>打开已恢复聊天</button></p>}
    {!restored && page && page.items.length === 0 && <div className="recycle-empty"><h2>暂无可恢复的聊天。</h2><p>移入回收站的聊天会显示在这里。</p></div>}
    {page && page.items.length > 0 && <div className="recycle-table-wrap"><table className="recycle-table" role="table">
      <thead><tr><th>聊天</th><th>回收时间</th><th>恢复截止</th><th>操作</th></tr></thead>
      <tbody>{page.items.map(item => <tr key={item.conversation_id} role="row"><td data-label="聊天" role="cell"><strong>{item.title}</strong></td>
        <td data-label="回收时间">{formatProjectTime(item.deleted_at, { precision: 'second' })}</td><td data-label="恢复截止">{formatProjectTime(item.expires_at)}</td>
        <td data-label="操作"><button className="control" disabled={busy} onClick={() => void change(item.conversation_id, 'restore')}>恢复</button>
          <button disabled={busy} className="control control--danger" onClick={event => {
            confirmationFocus.current = event.currentTarget; setConfirmation(item);
          }}>永久删除</button></td></tr>)}</tbody></table></div>}
    {page?.next_before_conversation_id && <div className="recycle-pagination"><button className="control" disabled={busy} onClick={() => void load(page.next_before_conversation_id ?? undefined)}>下一页聊天</button></div>}
    <dialog ref={dialog} className="danger-confirm" aria-labelledby="chat-purge-title" onClose={() => setConfirmation(null)}>
      <h2 id="chat-purge-title">永久删除这条聊天？</h2><strong>{confirmation?.title}</strong>
      {confirmation && <p>回收于 {formatProjectTime(confirmation.deleted_at, { precision: 'second' })}</p>}
      <p>聊天、消息和关联任务将被清除，无法恢复。</p><div className="action-row">
        <button className="control" disabled={busy} onClick={() => setConfirmation(null)}>取消</button>
        <button disabled={busy || !confirmation} className="control control--danger" onClick={() => {
          if (confirmation) void change(confirmation.conversation_id, 'purge');
        }}>确认永久删除</button></div></dialog>
  </section>;
}
