/** 会话目录与选中会话的取消、分页、窗口恢复及跨标签页变更。 */
import {
  useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState
} from 'react';
import {
  BusinessWorkbenchApiClient, BusinessWorkbenchApiError, isConversationNotFound, type ConversationDetail,
  type ConversationMessage, type ConversationSummary
} from '../api/client';
import { WORKBENCH_CHANGES_CHANNEL, publishWorkbenchChange, type WorkbenchChange } from '../shared/workbenchChanges';
import { captureConversationWindow, conversationWindowEnd, type ConversationWindow } from './conversationWindow';
import { clearConversationTaskInputRecoveries } from '../tasks/taskInputRecovery';
import type { TaskControlTarget } from '../tasks/TaskControls';
import { historyError, publicError, type ConversationError } from './conversationErrors';

type PageRead = { client: BusinessWorkbenchApiClient; accountGeneration: number; generation: number; cursor: string;
  controller: AbortController };
type ConversationHistory = ConversationDetail & { messages: ConversationMessage[] };
// 契约允许省略空消息集合；读取入口统一补齐，分页完整性仍由游标校验负责。
function conversationHistory(detail: ConversationDetail): ConversationHistory {
  return { ...detail, messages: detail.messages ?? [] };
}

function newItems<T>(incoming: readonly T[], existing: readonly T[], identity: (item: T) => string): T[] {
  const seen = new Set(existing.map(identity));
  return incoming.filter(item => {
    const ref = identity(item);
    if (seen.has(ref)) return false;
    seen.add(ref); return true;
  });
}

type HistoryOptions = {
  client: BusinessWorkbenchApiClient;
  visible: boolean;
  directoryVisible: boolean;
  requestedConversationId?: string;
  onConversationChange?: (id: string, navigation: 'push' | 'replace') => void;
  onOpenLogs?: (traceId: string, messageAt: string) => void;
  setError: (error: ConversationError) => void;
  onSwitch: (previous: string | null, next: string, preserveKnowledge?: boolean) => void;
  onRemoved: (id: string) => void;
  onAccountChange: () => void;
  receiptFor: (id: string) => { key?: string; accept: (detail: ConversationDetail) => void };
  recoveryConversation: () => string | undefined;
  pendingKey?: string;
  deletionBlocked: () => boolean;
};

export function useConversationHistory({
  client, visible, directoryVisible, requestedConversationId, onConversationChange, onOpenLogs,
  setError, onSwitch, onRemoved, onAccountChange, receiptFor, recoveryConversation, pendingKey, deletionBlocked,
}: HistoryOptions) {
  const [conversations, setConversations] = useState<ConversationSummary[]>([]);
  const [conversationCursor, setConversationCursor] = useState<string | null>(null);
  const [selectedId, setSelectedId] = useState('');
  const [detail, setDetail] = useState<ConversationDetail | null>(null);
  const [diagnosticsError, setDiagnosticsError] = useState('');
  const [historyUnavailable, setHistoryUnavailable] = useState(false);
  const [conversationBusy, setConversationBusy] = useState(false);
  const conversationMutation = useRef<{ client: BusinessWorkbenchApiClient; accountGeneration: number;
    visibility: { visible: boolean; generation: number } } | null>(null);
  const [conversationPageBusy, setConversationPageBusy] = useState(false);
  const [messagePageBusy, setMessagePageBusy] = useState(false);
  const conversationPageRead = useRef<PageRead | null>(null);
  const visitedConversationCursors = useRef(new Set<string>());
  const messagePageRead = useRef<PageRead | null>(null);
  const visitedMessageCursors = useRef(new Set<string>());
  const messageViewport = useRef<HTMLDivElement>(null);
  const messageContent = useRef<HTMLDivElement>(null);
  const scrollConversation = useRef('');
  const nearBottom = useRef(true);
  const olderPageAnchor = useRef<{ conversationId: string; height: number; top: number } | null>(null);
  // 只保留阅读窗口身份与位置，不把上次已授权正文当成下一次刷新许可。
  const messageWindow = useRef<{ conversationId: string; oldestMessageId: string; count: number } | null>(null);
  const restoreScroll = useRef<{ conversationId: string; top: number; atBottom: boolean } | null>(null);
  const lastScrollTop = useRef(0);
  const conversationCursorRef = useRef<string | null>(null);
  const conversationWindow = useRef<ConversationWindow | null>(null);
  const selectionGeneration = useRef(0);
  const initializedScope = useRef({ client, generation: client.sessionGeneration });
  const directoryActive = useRef(directoryVisible);
  directoryActive.current = directoryVisible;
  const previousVisibility = useRef({ visible, directoryVisible, generation: 0 });
  const active = useRef(true);
  const currentClient = useRef(client); currentClient.current = client;
  const appliedNavigation = useRef<{ client: BusinessWorkbenchApiClient; generation: number; id?: string } | null>(null);
  const selectedRef = useRef(selectedId);
  const requestedSelection = useRef(requestedConversationId); requestedSelection.current = requestedConversationId;
  const reportSelection = useRef(onConversationChange); reportSelection.current = onConversationChange;
  const changeChannel = useRef<BroadcastChannel | null>(null);
  const deletedConversations = useRef(new Set<string>());
  const chatVisible = useRef(visible);
  chatVisible.current = visible;
  const readGeneration = useRef(0);
  const listGeneration = useRef(0);
  const listReadController = useRef<AbortController | null>(null);
  const detailReadController = useRef<AbortController | null>(null);
  const contentGeneration = useRef(0);
  const [contentRevision, setContentRevision] = useState(0);
  selectedRef.current = selectedId;
  const clearMessages = useCallback((preserveWindow = false) => {
    // ACL/可见性失效时立即清除受保护正文；阅读窗口仅保存无正文的消息身份与滚动位置。
    if (preserveWindow && selectedRef.current) {
      if (!restoreScroll.current || restoreScroll.current.conversationId !== selectedRef.current) {
        restoreScroll.current = { conversationId: selectedRef.current,
          top: messageViewport.current?.scrollTop ?? lastScrollTop.current, atBottom: nearBottom.current };
      }
    } else {
      messageWindow.current = null; restoreScroll.current = null;
      olderPageAnchor.current = null; nearBottom.current = true; scrollConversation.current = '';
      lastScrollTop.current = 0;
    }
    visitedMessageCursors.current.clear();
    contentGeneration.current += 1; setContentRevision(contentGeneration.current);
    messagePageRead.current?.controller.abort();
    messagePageRead.current = null; setMessagePageBusy(false);
    olderPageAnchor.current = null;
    setDetail(null); setDiagnosticsError('');
  }, []);
  const cancelConversationReads = useCallback(() => {
    listReadController.current?.abort(); detailReadController.current?.abort();
    conversationPageRead.current?.controller.abort(); messagePageRead.current?.controller.abort();
  }, []);

  const removeUnavailableConversation = useCallback((conversationId: string, selectedError?: string) => {
    // 只供 DELETE 回执和明确的 CONVERSATION_NOT_FOUND 使用；任务投影缺失、通知或目录缺项不能清除原提交身份。
    clearConversationTaskInputRecoveries(client.sessionAccount, conversationId);
    deletedConversations.current.add(conversationId);
    setConversations(items => items.filter(item => item.conversation_id !== conversationId));
    onRemoved(conversationId);
    const requestedRemoved = requestedSelection.current === conversationId;
    if (requestedRemoved) requestedSelection.current = undefined;
    if (selectedRef.current === conversationId) {
      selectionGeneration.current += 1; readGeneration.current += 1;
      cancelConversationReads();
      selectedRef.current = ''; setSelectedId('');
      onSwitch(null, '');
      clearMessages();
      if (selectedError) setError(selectedError);
      reportSelection.current?.('', 'replace');
    } else if (requestedRemoved) reportSelection.current?.(selectedRef.current, 'replace');
    return selectionGeneration.current;
  }, [client, onRemoved, cancelConversationReads, clearMessages, onSwitch]);

  const loadConversations = useCallback(async (reportFailure = true) => {
    if (!active.current || currentClient.current !== client || !directoryActive.current || document.hidden) return;
    listReadController.current?.abort(); conversationPageRead.current?.controller.abort();
    const controller = new AbortController(); listReadController.current = controller;
    const generation = ++listGeneration.current;
    const accountGeneration = client.sessionGeneration;
    const requestVisible = directoryActive.current;
    const isCurrent = () => active.current && !controller.signal.aborted && currentClient.current === client && !document.hidden
      && client.sessionGeneration === accountGeneration && generation === listGeneration.current
      && requestVisible === directoryActive.current;
    conversationPageRead.current = null; setConversationPageBusy(false);
    visitedConversationCursors.current.clear();
    conversationCursorRef.current = null; setConversationCursor(null);
    try {
      const retained = conversationWindow.current;
      const firstLimit = Math.min(100, Math.max(50, retained?.count ?? 50));
      const first = firstLimit === 50
        ? await client.listConversations(undefined, controller.signal)
        : await client.listConversations(undefined, controller.signal, firstLimit);
      if (!isCurrent()) return;
      const items = [...(first.conversations ?? [])];
      if (first.has_more && (!items.length || !first.next_before_conversation_id)) {
        throw new BusinessWorkbenchApiError('会话目录缺少有效的下一页游标，请刷新目录后重试。',
          'CONVERSATION_LIST_CURSOR_INVALID');
      }
      let hasMore = first.has_more;
      let cursor = first.next_before_conversation_id ?? null;
      const seenCursors = new Set<string>();
      // 排序边界描述已浏览的范围；末项删除或移动后仍能停止，不依赖它再次出现。
      let windowEnd = retained ? conversationWindowEnd(items, retained) : items.length;
      while (retained && hasMore && windowEnd === null) {
        if (!cursor || seenCursors.has(cursor)) throw new BusinessWorkbenchApiError(
          '会话目录分页游标异常，请刷新目录后重试。', 'CONVERSATION_LIST_CURSOR_INVALID');
        seenCursors.add(cursor);
        const page = await client.listConversations(cursor, controller.signal, 100);
        if (!isCurrent()) return;
        if (page.has_more && (!page.conversations?.length || !page.next_before_conversation_id
          || seenCursors.has(page.next_before_conversation_id))) {
          throw new BusinessWorkbenchApiError('会话目录分页游标异常，请刷新目录后重试。',
            'CONVERSATION_LIST_CURSOR_INVALID');
        }
        items.push(...newItems(page.conversations ?? [], items, item => item.conversation_id));
        hasMore = page.has_more;
        cursor = page.next_before_conversation_id ?? null;
        windowEnd = conversationWindowEnd(items, retained);
      }
      if (!isCurrent()) return;
      // 为定位边界多读到的尾项不自动展开；下一页从最后展示的真实会话身份继续。
      const restored = items.slice(0, Math.max(retained?.count ?? 0, windowEnd ?? items.length));
      const nextCursor = restored.length < items.length ? restored.at(-1)?.conversation_id ?? null : hasMore ? cursor : null;
      setHistoryUnavailable(false); setConversations(restored);
      conversationWindow.current = captureConversationWindow(restored);
      conversationCursorRef.current = nextCursor; setConversationCursor(nextCursor);
      return { items: restored, current: isCurrent };
    } catch (reason) {
      if (isCurrent()) {
        // 不能继续展示本次刷新未核验的历史目录，尤其是来源或账户权限变化之后。
        setHistoryUnavailable(true); setConversations([]); conversationWindow.current = null;
        if (reportFailure && chatVisible.current) setError(publicError(reason));
      }
    }
  }, [client]);

  const loadMoreConversations = useCallback(async () => {
    const cursor = conversationCursorRef.current;
    if (!cursor || conversationPageRead.current || !directoryActive.current || document.hidden || currentClient.current !== client) return;
    if (visitedConversationCursors.current.has(cursor)) {
      setError('会话目录分页游标异常，请刷新目录后重试。'); return;
    }
    const controller = new AbortController();
    const request: PageRead = { client, accountGeneration: client.sessionGeneration, generation: listGeneration.current,
      cursor, controller };
    conversationPageRead.current = request; setConversationPageBusy(true); setError('');
    const isScopeCurrent = () => active.current && !controller.signal.aborted && currentClient.current === client && client.sessionGeneration === request.accountGeneration
      && directoryActive.current && !document.hidden && request.generation === listGeneration.current;
    const isCurrent = () => isScopeCurrent() && conversationPageRead.current === request && conversationCursorRef.current === cursor;
    try {
      const data = await client.listConversations(cursor, controller.signal);
      if (!isCurrent()) return;
      if (data.has_more && (!data.conversations?.length || !data.next_before_conversation_id
        || data.next_before_conversation_id === cursor
        || visitedConversationCursors.current.has(data.next_before_conversation_id))) {
        throw new BusinessWorkbenchApiError('会话目录分页游标异常，请刷新目录后重试。',
          'CONVERSATION_LIST_CURSOR_INVALID');
      }
      visitedConversationCursors.current.add(cursor);
      setConversations(current => {
        if (!isScopeCurrent()) return current;
        const next = [...current, ...newItems(data.conversations ?? [], current, item => item.conversation_id)];
        conversationWindow.current = captureConversationWindow(next);
        return next;
      });
      const next = data.has_more ? (data.next_before_conversation_id ?? null) : null;
      conversationCursorRef.current = next; setConversationCursor(next);
    } catch (reason) { if (isCurrent()) setError(publicError(reason)); }
    finally {
      if (conversationPageRead.current === request) { conversationPageRead.current = null; setConversationPageBusy(false); }
    }
  }, [client, conversationCursor]);

  const { refreshConversation, selectConversation, recoverMissingConversation } = useMemo(() => {
    async function recoverMissingConversation(conversationId: string, reason: unknown): Promise<boolean> {
      if (!isConversationNotFound(reason)) return false;
      removeUnavailableConversation(conversationId, publicError(reason));
      void loadConversations(false);
      return true;
    }

    async function refreshConversation(conversationId: string, signal?: AbortSignal): Promise<ConversationDetail | undefined> {
      if (!active.current || currentClient.current !== client || !chatVisible.current || document.hidden || selectedRef.current !== conversationId || signal?.aborted) return;
      detailReadController.current?.abort();
      const controller = new AbortController(); detailReadController.current = controller;
      const abortRead = () => controller.abort();
      signal?.addEventListener('abort', abortRead, { once: true });
      const generation = ++readGeneration.current;
      const accountGeneration = client.sessionGeneration;
      messagePageRead.current?.controller.abort();
      messagePageRead.current = null; setMessagePageBusy(false);
      const isCurrent = () => active.current && chatVisible.current && !document.hidden
        && !controller.signal.aborted && !signal?.aborted
        && currentClient.current === client && client.sessionGeneration === accountGeneration
        && generation === readGeneration.current && selectedRef.current === conversationId;
      const receipt = receiptFor(conversationId);
      setDiagnosticsError('');
      let nextDetail: ConversationHistory;
      try {
        const retained = messageWindow.current?.conversationId === conversationId ? messageWindow.current : null;
        const firstLimit = Math.min(200, Math.max(100, retained?.count ?? 100));
        const initial = conversationHistory(firstLimit === 100
          ? await client.readConversation(conversationId, undefined, receipt.key, controller.signal)
          : await client.readConversation(conversationId, undefined, receipt.key, controller.signal, firstLimit));
        if (!isCurrent()) return;
        if (initial.conversation_id !== conversationId) {
          throw new BusinessWorkbenchApiError('本次对话读取返回了其他会话的内容，请重新选择。',
            'CONVERSATION_DETAIL_IDENTITY_CHANGED');
        }
        if (initial.messages_has_more && (!initial.messages.length || !initial.next_before_message_id)) {
          throw new BusinessWorkbenchApiError('历史消息缺少有效的下一页游标，请刷新对话后重试。',
            'CONVERSATION_HISTORY_CURSOR_INVALID');
        }
        nextDetail = initial;
        const visitedCursors = new Set<string>();
        // 刷新后逐页重新授权到上次已读的最早消息；循环或缺失游标不得当作完整窗口。
        while (retained?.oldestMessageId && nextDetail.messages_has_more
          && !nextDetail.messages.some(item => item.message_id === retained.oldestMessageId)) {
          const cursor = nextDetail.next_before_message_id;
          if (!cursor || visitedCursors.has(cursor)) throw new BusinessWorkbenchApiError(
            '历史消息分页游标异常，请刷新对话后重试。', 'CONVERSATION_HISTORY_CURSOR_INVALID');
          visitedCursors.add(cursor);
          const older = conversationHistory(await client.readConversation(conversationId, cursor, undefined, controller.signal, 200));
          if (!isCurrent()) return;
          if (older.conversation_id !== conversationId || older.messages.length === 0
            || (older.messages_has_more && (!older.next_before_message_id
              || visitedCursors.has(older.next_before_message_id)))) {
            throw new BusinessWorkbenchApiError('历史消息分页游标异常，请刷新对话后重试。',
              'CONVERSATION_HISTORY_CURSOR_INVALID');
          }
          nextDetail = {
            ...nextDetail,
            message_refs: [...newItems(older.message_refs ?? [], nextDetail.message_refs ?? [], item => item.message_id),
              ...(nextDetail.message_refs ?? [])],
            messages: [...newItems(older.messages, nextDetail.messages, item => item.message_id), ...nextDetail.messages],
            messages_has_more: older.messages_has_more,
            next_before_message_id: older.next_before_message_id
          };
        }
        if (retained?.oldestMessageId) {
          const start = nextDetail.messages.findIndex(item => item.message_id === retained.oldestMessageId);
          const refStart = nextDetail.message_refs?.findIndex(item => item.message_id === retained.oldestMessageId) ?? -1;
          if (start >= 0 && (start > 0 || refStart > 0)) {
            const discarded = new Set(nextDetail.messages.slice(0, start).map(item => item.message_id));
            // 定位边界多读到的前缀留待手动翻页；摘要按自身顺序保留，不能把缺正文的窗口内摘要一起丢掉。
            nextDetail = { ...nextDetail, messages: nextDetail.messages.slice(start),
              message_refs: refStart >= 0 ? nextDetail.message_refs?.slice(refStart)
                : nextDetail.message_refs?.filter(item => !discarded.has(item.message_id)),
              messages_has_more: true, next_before_message_id: retained.oldestMessageId };
          }
        }
      } catch (reason) {
        // 成功和失败使用同一请求代号，避免切换后原会话的迟到失败清掉新结果。
        if (!isCurrent()) return;
        if (await recoverMissingConversation(conversationId, reason)) return;
        if (isCurrent()) {
          // 普通刷新保留阅读窗口，但服务端明确撤权或删除后不能继续展示旧历史与引用。
          if (reason instanceof BusinessWorkbenchApiError && [401, 403, 404].includes(reason.status)) clearMessages(true);
          throw reason;
        }
        return;
      } finally {
        signal?.removeEventListener('abort', abortRead);
      }
      if (isCurrent()) {
        deletedConversations.current.delete(conversationId);
        // 成功重授权得到新历史窗口；旧分页请求身份不可沿用到新窗口。
        visitedMessageCursors.current.clear();
        messageWindow.current = { conversationId, count: nextDetail.messages.length,
          oldestMessageId: nextDetail.messages[0]?.message_id ?? '' };
        setDetail(nextDetail);
        receipt.accept(nextDetail);
        return nextDetail;
      }
    }

    async function selectConversation(conversationId: string, options: { preserveError?: boolean; preserveKnowledge?: boolean;
      navigation?: 'push' | 'replace' } = {}): Promise<void> {
      if (!active.current || currentClient.current !== client || document.hidden) return;
      // 用户选择先同步归属；导航尚未提交可见状态时，详情由可见后的既有读取接续。
      const selectedGeneration = ++selectionGeneration.current;
      const accountGeneration = client.sessionGeneration;
      if (selectedRef.current !== conversationId) {
        onSwitch(selectedRef.current, conversationId, options.preserveKnowledge);
      }
      if (!options.preserveError) setError('');
      readGeneration.current += 1;
      detailReadController.current?.abort();
      clearMessages(selectedRef.current === conversationId);
      selectedRef.current = conversationId;
      setSelectedId(conversationId);
      reportSelection.current?.(conversationId, options.navigation ?? 'push');
      if (!conversationId) return;
      try {
        await refreshConversation(conversationId);
      } catch (reason) {
        if (active.current && currentClient.current === client && client.sessionGeneration === accountGeneration
          && selectedGeneration === selectionGeneration.current && selectedRef.current === conversationId) {
          setDetail(null);
          setError(historyError(reason));
        }
      }
    }
    return { refreshConversation, selectConversation, recoverMissingConversation };
  }, [client, receiptFor, onSwitch, clearMessages, removeUnavailableConversation, loadConversations]);

  const refreshConversations = useCallback(async () => {
    // 目录只更新目录；空白编辑器和明确的地址选择均不由最近一项代替。
    await loadConversations();
  }, [loadConversations]);

  useEffect(() => {
    active.current = true;
    if (initializedScope.current.client !== client || initializedScope.current.generation !== client.sessionGeneration) {
      initializedScope.current = { client, generation: client.sessionGeneration }; selectionGeneration.current += 1;
      deletedConversations.current.clear();
      conversationMutation.current = null; setConversationBusy(false);
      selectedRef.current = ''; setSelectedId(''); clearMessages(); setConversations([]); setHistoryUnavailable(false);
      conversationCursorRef.current = null; setConversationCursor(null); conversationWindow.current = null;
      onAccountChange();
      setError('');
    }
    void refreshConversations();
    return () => { active.current = false; cancelConversationReads(); };
  }, [client, client.sessionGeneration, refreshConversations, cancelConversationReads, onAccountChange]);

  useEffect(() => {
    const clearContent = () => {
      cancelConversationReads();
      readGeneration.current += 1; listGeneration.current += 1;
      conversationPageRead.current = null; setConversationPageBusy(false);
      clearMessages(true);
    };
    const refresh = () => {
      clearContent();
      if (document.hidden || !directoryActive.current) return;
      void refreshConversations();
      if (!chatVisible.current) return;
      const requested = requestedSelection.current;
      if (requested && requested !== selectedRef.current) {
        void selectConversation(requested, { navigation: 'replace' });
      } else if (selectedRef.current) {
        void refreshConversation(selectedRef.current).catch(reason => setError(historyError(reason)));
      }
    };
    const visible = () => {
      // 浏览器隐藏与页面切换共用可见性代次；创建、删除回执只更新仍属于原代次的选择。
      previousVisibility.current = { ...previousVisibility.current, generation: previousVisibility.current.generation + 1 };
      conversationMutation.current = null; setConversationBusy(false);
      if (!document.hidden) refresh(); else clearContent();
    };
    const channel = new BroadcastChannel('lyraflock-workbench-data'); channel.onmessage = refresh;
    document.addEventListener('visibilitychange', visible);
    return () => { channel.close(); document.removeEventListener('visibilitychange', visible); };
  }, [refreshConversations, refreshConversation, selectConversation, clearMessages, cancelConversationReads]);

  useEffect(() => {
    const channel = new BroadcastChannel(WORKBENCH_CHANGES_CHANNEL);
    const checks = new Set<AbortController>();
    const checking = new Set<string>();
    changeChannel.current = channel;
    channel.onmessage = (event: MessageEvent<WorkbenchChange>) => {
      const change = event.data;
      if (!change || change.account !== client.sessionAccount || currentClient.current !== client) return;
      if (change.kind === 'mcp_preferences_changed') return;
      if (change.kind === 'tasks_changed') {
        if (!active.current || !directoryActive.current || document.hidden) return;
        const conversationId = selectedRef.current;
        const affectsSelection = Boolean(conversationId)
          && (!change.conversationId || change.conversationId === conversationId);
        const selection = selectionGeneration.current;
        void refreshConversations();
        if (!affectsSelection || !chatVisible.current) return;
        void refreshConversation(conversationId).catch(reason => {
          if (active.current && currentClient.current === client && chatVisible.current && !document.hidden
            && selectedRef.current === conversationId && selectionGeneration.current === selection) setError(historyError(reason));
        });
        return;
      }
      if (change.kind === 'conversation_restored') {
        // 通知只使本地不可见标记失效；目录及正文仍重新向服务端读取。
        deletedConversations.current.delete(change.conversationId);
        if (active.current && directoryActive.current && !document.hidden) void refreshConversations();
        return;
      }
      if (!['conversation_deleted', 'conversation_purged'].includes(change.kind) || !change.conversationId || checking.has(change.conversationId)) return;
      const deletedId = change.conversationId;
      const controller = new AbortController();
      const accountGeneration = client.sessionGeneration;
      const account = client.sessionAccount;
      const current = () => !controller.signal.aborted && currentClient.current === client
        && client.sessionGeneration === accountGeneration && client.sessionAccount === account;
      checks.add(controller); checking.add(deletedId);
      if (selectedRef.current === deletedId) {
        // 删除通知先撤下授权正文；草稿与原提交身份保留到服务端确认会话不存在。
        cancelConversationReads(); readGeneration.current += 1; clearMessages(true);
      }
      void (async () => {
        try {
          // 跨标签通知只触发核验；服务端明确返回 CONVERSATION_NOT_FOUND 后才清理会话身份。
          await client.readConversation(deletedId, undefined, undefined, controller.signal);
          if (!current()) return;
          if (selectedRef.current === deletedId && chatVisible.current && !document.hidden) {
            void refreshConversation(deletedId).catch(reason => {
              if (current() && selectedRef.current === deletedId) setError(historyError(reason));
            });
          }
        } catch (reason) {
          if (!current()) return;
          if (!isConversationNotFound(reason)) {
            if (selectedRef.current === deletedId) setError(historyError(reason));
            return;
          }
          removeUnavailableConversation(deletedId, '该对话已在另一个标签页删除。');
        } finally {
          checking.delete(deletedId); checks.delete(controller);
          if (current()) void refreshConversations();
        }
      })();
    };
    return () => {
      for (const controller of checks) controller.abort();
      if (changeChannel.current === channel) changeChannel.current = null;
      channel.close();
    };
  }, [client, refreshConversations, refreshConversation, clearMessages,
    cancelConversationReads, removeUnavailableConversation]);

  useEffect(() => {
    const previous = previousVisibility.current;
    if (previous.visible === visible && previous.directoryVisible === directoryVisible) return;
    cancelConversationReads();
    previousVisibility.current = { visible, directoryVisible, generation: previous.generation + 1 };
    listGeneration.current += 1; conversationPageRead.current = null; setConversationPageBusy(false);
    conversationMutation.current = null; setConversationBusy(false);
    readGeneration.current += 1;
    clearMessages(true);
    const requested = requestedSelection.current;
    if (visible && selectedRef.current && (!requested || requested === selectedRef.current)) {
      void refreshConversation(selectedRef.current).catch(reason => { if (active.current) setError(historyError(reason)); });
    }
    if (directoryVisible) void refreshConversations();
  }, [visible, directoryVisible, refreshConversations, refreshConversation, clearMessages, cancelConversationReads]);

  useEffect(() => {
    if (!visible || document.hidden) return;
    const previous = appliedNavigation.current;
    const initial = !previous || previous.client !== client || previous.generation !== client.sessionGeneration;
    if (!initial && previous.id === requestedConversationId) return;
    appliedNavigation.current = { client, generation: client.sessionGeneration, id: requestedConversationId };
    // 仅首次进入可由未知提交恢复原会话；显式空白地址始终代表本地新输入。
    const requested = requestedConversationId ?? (initial ? recoveryConversation() : undefined);
    if (requested && requested !== selectedRef.current) {
      // URL 只提供选择意图；目录之外的引用同样直接向当前账户的接口重新授权。
      void selectConversation(requested, { preserveKnowledge: initial && !selectedRef.current, navigation: 'replace' });
    } else if (!requested && selectedRef.current) {
      void selectConversation('', { navigation: 'replace' });
    }
  }, [client, client.sessionGeneration, requestedConversationId, visible, selectConversation, recoveryConversation]);
  const isCurrentAccount = useCallback(() => active.current && currentClient.current === client, [client]);
  const invalidateDetail = useCallback(() => {
    detailReadController.current?.abort();
    readGeneration.current += 1;
    clearMessages(true);
  }, [clearMessages]);
  const isSelected = useCallback((id: string) => selectedRef.current === id, []);
  const isReading = useCallback((id: string) => isSelected(id) && chatVisible.current && !document.hidden, [isSelected]);
  const retainSelection = useCallback(() => {
    const generation = selectionGeneration.current;
    return (id: string) => generation === selectionGeneration.current && isReading(id);
  }, [isReading]);
  const deleteConversation = useCallback(async (conversationId: string) => {
    if (deletionBlocked() || conversationMutation.current
      || currentClient.current !== client || !chatVisible.current || document.hidden) return;
    const request = { client, accountGeneration: client.sessionGeneration, visibility: previousVisibility.current };
    conversationMutation.current = request;
    const deletingAccount = client.sessionAccount;
    selectionGeneration.current += 1;
    const isAccountCurrent = () => currentClient.current === client && client.sessionGeneration === request.accountGeneration;
    const isScopeCurrent = () => active.current && isAccountCurrent() && chatVisible.current
      && previousVisibility.current === request.visibility && !document.hidden;
    const isCurrent = () => isScopeCurrent() && conversationMutation.current === request;
    setConversationBusy(true); setError('');
    try {
      await client.deleteConversation(conversationId);
      // 服务端删除已经提交后，即使本标签离开页面，也要通知其他同账户标签。
      publishWorkbenchChange({ kind: 'conversation_deleted', account: deletingAccount,
        conversationId }, changeChannel.current);
      if (!isCurrent()) {
        // 已核删除仍清理同一账户的任务恢复身份；过期视图不采用回执更新选择。
        if (isAccountCurrent()) clearConversationTaskInputRecoveries(deletingAccount, conversationId);
        return;
      }
      removeUnavailableConversation(conversationId);
      void loadConversations();
    } catch (reason) {
      if (isCurrent()) setError(publicError(reason));
    } finally {
      if (conversationMutation.current === request) { conversationMutation.current = null; setConversationBusy(false); }
    }
  }, [deletionBlocked, client, removeUnavailableConversation, loadConversations]);
  async function inspectMessageDiagnostics(message: ConversationMessage) {
    const conversationId = selectedRef.current;
    if (!conversationId || !chatVisible.current || document.hidden) return;
    const generation = readGeneration.current;
    const accountGeneration = client.sessionGeneration;
    setDiagnosticsError('');
    try {
      // 直接读取原消息的诊断关联，不获取任务正文。
      const reference = await client.messageFeedback(conversationId, message.message_id);
      if (!active.current || !chatVisible.current || document.hidden || selectedRef.current !== conversationId
        || currentClient.current !== client || client.sessionGeneration !== accountGeneration
        || readGeneration.current !== generation) return;
      const traceId = reference.trace_id ?? '';
      onOpenLogs?.(traceId, message.created_at ?? '');
    } catch (reason) {
      if (active.current && selectedRef.current === conversationId && currentClient.current === client
        && client.sessionGeneration === accountGeneration && readGeneration.current === generation) {
        setDiagnosticsError(`本条诊断读取未完成：${publicError(reason)}`);
      }
    }
  }

  useLayoutEffect(() => {
    if (!visible || !messageViewport.current || !detail) return;
    const viewport = messageViewport.current;
    const restored = restoreScroll.current;
    if (restored?.conversationId === selectedId) {
      viewport.scrollTop = restored.atBottom ? viewport.scrollHeight : restored.top;
      scrollConversation.current = selectedId; nearBottom.current = restored.atBottom;
      restoreScroll.current = null;
      return;
    }
    const anchor = olderPageAnchor.current;
    if (anchor?.conversationId === selectedId) {
      viewport.scrollTop = anchor.top + viewport.scrollHeight - anchor.height;
      olderPageAnchor.current = null;
      return;
    }
    if (scrollConversation.current !== selectedId) {
      scrollConversation.current = selectedId; nearBottom.current = true;
      viewport.scrollTop = viewport.scrollHeight;
    } else if (nearBottom.current) {
      viewport.scrollTop = viewport.scrollHeight;
    }
  }, [selectedId, detail?.messages?.length, pendingKey, contentRevision, visible]);

  useLayoutEffect(() => {
    const viewport = messageViewport.current, content = messageContent.current;
    if (!visible || !viewport || !content || typeof ResizeObserver === 'undefined') return;
    // 正文由子组件独立订阅；聊天容器按尺寸变化维持阅读位置。
    const observer = new ResizeObserver(() => {
      if (!document.hidden && nearBottom.current && !olderPageAnchor.current && !restoreScroll.current) {
        viewport.scrollTop = viewport.scrollHeight;
        lastScrollTop.current = viewport.scrollTop;
      }
    });
    observer.observe(content); observer.observe(viewport);
    return () => observer.disconnect();
  }, [selectedId, visible]);

  async function loadOlderMessages() {
    const conversationId = selectedRef.current;
    const cursor = detail?.next_before_message_id;
    if (!conversationId || !detail?.messages_has_more || !cursor || messagePageRead.current
      || currentClient.current !== client || !chatVisible.current || document.hidden) return;
    if (visitedMessageCursors.current.has(cursor)) {
      setError('历史消息分页游标异常，请刷新对话后重试。'); return;
    }
    const controller = new AbortController();
    const request: PageRead = { client, accountGeneration: client.sessionGeneration, generation: readGeneration.current,
      cursor, controller };
    messagePageRead.current = request; setMessagePageBusy(true); setError('');
    const isScopeCurrent = () => active.current && !controller.signal.aborted && currentClient.current === client && client.sessionGeneration === request.accountGeneration
      && chatVisible.current && !document.hidden && request.generation === readGeneration.current && selectedRef.current === conversationId;
    const isCurrent = () => isScopeCurrent() && messagePageRead.current === request;
    try {
      const older = conversationHistory(await client.readConversation(conversationId, cursor, undefined, controller.signal));
      if (!isCurrent()) return;
      if (older.conversation_id !== conversationId || older.messages.length === 0
        || (older.messages_has_more && (!older.next_before_message_id
          || older.next_before_message_id === cursor
          || visitedMessageCursors.current.has(older.next_before_message_id)))) {
        throw new BusinessWorkbenchApiError('历史消息分页游标异常，请刷新对话后重试。',
          'CONVERSATION_HISTORY_CURSOR_INVALID');
      }
      visitedMessageCursors.current.add(cursor);
      setDetail((current) => {
        if (!isScopeCurrent() || current === null || current.conversation_id !== conversationId || current.next_before_message_id !== cursor) return current;
        const viewport = messageViewport.current;
        if (viewport) olderPageAnchor.current = { conversationId, height: viewport.scrollHeight, top: viewport.scrollTop };
        const next = {
          ...current,
          message_refs: [...newItems(older.message_refs ?? [], current.message_refs ?? [], item => item.message_id), ...(current.message_refs ?? [])],
          messages: [...newItems(older.messages, current.messages ?? [], item => item.message_id), ...(current.messages ?? [])],
          messages_has_more: older.messages_has_more,
          next_before_message_id: older.next_before_message_id,
          message_limit: older.message_limit
        };
        messageWindow.current = { conversationId, count: next.messages.length,
          oldestMessageId: next.messages[0]?.message_id ?? '' };
        return next;
      });
    } catch (reason) {
      if (!isCurrent()) return;
      if (await recoverMissingConversation(conversationId, reason) || !isCurrent()) return;
      setError(publicError(reason));
    } finally {
      if (messagePageRead.current === request) { messagePageRead.current = null; setMessagePageBusy(false); }
    }
  }

  function focusTaskMessage(task: Pick<TaskControlTarget, 'task_ref' | 'round_number'>, questionStep?: string | null) {
    const viewport = messageViewport.current;
    const messages = messageContent.current?.querySelectorAll<HTMLElement>('.task-message[data-task-ref]');
    if (!viewport || !messages) return false;
    const message = Array.from(messages).reverse().find(item => item.dataset.taskRef === task.task_ref
      && item.dataset.taskRound === String(task.round_number));
    if (!message) return false;
    const question = questionStep ? message.querySelector<HTMLElement>('[data-question-step]') : null;
    const heading = question && question.dataset.questionStep === questionStep
      ? question.querySelector<HTMLButtonElement>('.question-card-heading') : null;
    if (heading?.getAttribute('aria-expanded') === 'false') heading.click();
    const target = heading ?? message;
    nearBottom.current = false;
    target.focus({ preventScroll: true });
    viewport.scrollTop += target.getBoundingClientRect().top - viewport.getBoundingClientRect().top - 12;
    return true;
  }

  function acceptCreation() {
    const stillSelected = retainSelection();
    return (conversationId: string) => {
      if (!stillSelected('') || deletedConversations.current.has(conversationId)) return;
      selectedRef.current = conversationId;
      setSelectedId(conversationId);
      clearMessages();
      reportSelection.current?.(conversationId, 'replace');
    };
  }

  function onCompleted(conversationId: string, title: string, account: BusinessWorkbenchApiClient['sessionAccount']) {
    publishWorkbenchChange({ kind: 'tasks_changed', account, conversationId }, changeChannel.current);
    setConversations(current => current.map(item =>
      item.conversation_id === conversationId && item.message_count === 0 && (!item.title || item.title === '新对话')
        ? { ...item, title } : item));
  }

  return {
    conversations, conversationCursor, selectedId, detail, historyUnavailable, diagnosticsError, conversationBusy,
    conversationPageBusy, messagePageBusy, contentGeneration, contentRevision, messageViewport, messageContent,
    isSelected, isReading, retainSelection, currentConversation: () => selectedRef.current,
    recoverMissingConversation, invalidateDetail,
    isCurrentAccount, loadConversations, loadMoreConversations, refreshConversation, selectConversation,
    refreshConversations, deleteConversation, inspectMessageDiagnostics, loadOlderMessages,
    focusTaskMessage,
    submissionTarget: { isCurrent: isCurrentAccount, isSelected, isAvailable: (id: string) => !deletedConversations.current.has(id),
      refreshConversation, acceptCreation, onCompleted, reloadList: () => { void loadConversations(); } },
    onScroll: (viewport: HTMLDivElement) => {
      nearBottom.current = viewport.scrollHeight - viewport.scrollTop - viewport.clientHeight < 80;
      lastScrollTop.current = viewport.scrollTop;
    },
  };
}
