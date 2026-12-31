/** 维护任务列表、分页和选择；删除会话后清理所属任务与补答，详情按当前账户读取。 */
import { AgentByline } from '../agents/AgentByline';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { BusinessWorkbenchApiClient, BusinessWorkbenchApiError, isConversationNotFound, type TaskList } from '../api/client';
import { Icon } from '../shared/Icon';
import { PageHeading } from '../shared/PageLayout';
import { formatProjectClock, formatProjectTime, projectTimeKey, toProjectDateTimeLocal } from '../shared/projectTime';
import { WORKBENCH_CHANGES_CHANNEL, type WorkbenchChange } from '../shared/workbenchChanges';
import { useTask } from './useTask';
import { TaskDetail, type TaskNavigation } from './TaskDetail';
import { TaskWebCard } from './TaskWebCard';
import { taskError, taskNeedsPolling, taskStatusParts } from './taskStatus';
import { clearConversationTaskInputRecoveries } from './taskInputRecovery';

export function TaskPage({ client, visible, taskRef, roundNumber: selectedRound, onSelect, onOpenLogs, onOpenConversation, onAgain }: {
  client: BusinessWorkbenchApiClient; visible: boolean; taskRef: string; roundNumber?: number;
} & TaskNavigation) {
  const sessionGeneration = client.sessionGeneration;
  const recoveryAccount = client.sessionAccount;
  const [list, setList] = useState<TaskList | null>(null);
  const [listError, setListError] = useState('');
  const [pageError, setPageError] = useState('');
  const [updatesAvailable, setUpdatesAvailable] = useState(false);
  const [pageBusy, setPageBusy] = useState(false);
  const listRequest = useRef<AbortController | null>(null);
  const refreshList = useRef<(() => Promise<void>) | null>(null);
  const pageRequest = useRef<AbortController | null>(null);
  const listEpoch = useRef(0);
  const loadedTaskCursors = useRef(new Set<string>());
  const browsingOlder = useRef(false);
  const [refresh, setRefresh] = useState(0);
  const [removedSelection, setRemovedSelection] = useState<{ client: BusinessWorkbenchApiClient;
    generation: number; taskRef: string } | null>(null);
  const [interactionScope, setInteractionScope] = useState({ client, generation: sessionGeneration,
    account: recoveryAccount, taskRef });
  const current = useRef({ client, generation: client.sessionGeneration, visible, taskRef, conversationId: '', roundNumber: 0 });
  const selectCurrent = useRef(onSelect); selectCurrent.current = onSelect;
  const selectionRemoved = removedSelection?.client === client
    && removedSelection.generation === client.sessionGeneration && removedSelection.taskRef === taskRef;
  const read = useTask(client, taskRef, visible && !selectionRemoved, refresh, selectedRound);
  const { task, error } = read;
  const sameAccount = current.current.client === client && current.current.generation === client.sessionGeneration;
  const sameSelection = sameAccount && current.current.taskRef === taskRef;
  // 已核实的归属和阅读轮次独立于正文失效；删除确认和阅读容器仍沿原身份处理。
  current.current = { client, generation: client.sessionGeneration, visible, taskRef,
    conversationId: task?.conversation_id
      ?? (sameAccount ? list?.items.find(item => item.task_ref === taskRef)?.conversation_id : undefined)
      ?? (sameSelection ? current.current.conversationId : ''),
    roundNumber: task?.round_number ?? (sameSelection ? current.current.roundNumber : 0) };
  const sameInteraction = interactionScope.client === client && interactionScope.generation === sessionGeneration
    && interactionScope.account === recoveryAccount && interactionScope.taskRef === taskRef;
  const removeUnavailableConversation = useCallback((conversationId: string) => {
    // 调用方已取得明确的会话不存在响应；本页与未加载任务共用账户分区的恢复清理。
    listRequest.current?.abort(); listRequest.current = null;
    pageRequest.current?.abort(); pageRequest.current = null;
    listEpoch.current += 1; setPageBusy(false);
    clearConversationTaskInputRecoveries(client.sessionAccount, conversationId);
    setList(previous => {
      if (!previous) return previous;
      const items = previous.items.filter(item => item.conversation_id !== conversationId);
      if (items.length === previous.items.length) return previous;
      const cursorDeleted = previous.items.some(item => item.task_ref === previous.next_before_task_ref
        && item.conversation_id === conversationId);
      return { ...previous, items, ...(cursorDeleted
        ? { has_more: false, next_before_task_ref: null } : {}) };
    });
    if (current.current.conversationId === conversationId) {
      setRemovedSelection({ client, generation: client.sessionGeneration, taskRef: current.current.taskRef });
      if (current.current.visible) selectCurrent.current('');
    }
    if (browsingOlder.current) setUpdatesAvailable(true);
  }, [client]);
  useEffect(() => {
    let active = true;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const invalidate = () => {
      listEpoch.current += 1;
      loadedTaskCursors.current.clear();
      pageRequest.current?.abort(); pageRequest.current = null;
      browsingOlder.current = false; setPageBusy(false); setPageError(''); setUpdatesAvailable(false);
    };
    const stop = () => { clearTimeout(timer); listRequest.current?.abort(); listRequest.current = null; };
    const read = async () => {
      stop();
      // 历史分页期间保留已阅读窗口并暂停首页轮询；任务详情独立更新。
      if (!visible || !active || document.hidden || browsingOlder.current) return;
      const controller = new AbortController(); listRequest.current = controller;
      try {
        const data = await client.tasks(controller.signal);
        if (!active || controller.signal.aborted || document.hidden || browsingOlder.current) return;
        if (data.has_more && (!data.items.length || !data.next_before_task_ref)) {
          throw new BusinessWorkbenchApiError('任务列表缺少有效的下一页游标，请刷新后重试。',
            'TASK_PAGE_CURSOR_INVALID');
        }
        setList(data); setListError('');
        if (data.items.some(item => taskNeedsPolling(item.state))) timer = setTimeout(read, 5000);
      } catch (reason) {
        if (active && !controller.signal.aborted && !document.hidden && !browsingOlder.current) {
          setList(null); setListError(taskError(reason));
        }
      }
    };
    const visibility = () => {
      stop(); invalidate(); setList(null);
      if (!document.hidden) void read();
    };
    refreshList.current = read;
    invalidate(); setList(null); setListError(''); void read();
    document.addEventListener('visibilitychange', visibility);
    return () => {
      active = false; stop(); invalidate();
      if (refreshList.current === read) refreshList.current = null;
      document.removeEventListener('visibilitychange', visibility);
    };
  }, [client, visible, refresh]);

  useEffect(() => {
    let active = true;
    const account = client.sessionAccount;
    const accountGeneration = client.sessionGeneration;
    const verifying = new Map<string, AbortController>();
    const isAccountCurrent = () => active && current.current.client === client
      && client.sessionGeneration === accountGeneration && client.sessionAccount === account;
    const channel = new BroadcastChannel(WORKBENCH_CHANGES_CHANNEL);
    channel.onmessage = (event: MessageEvent<WorkbenchChange>) => {
      const change = event.data;
      if (!isAccountCurrent() || !change || change.account !== account) return;
      if (change.kind === 'conversation_deleted') {
        const id = change.conversationId;
        if (!id || verifying.has(id)) return;
        const controller = new AbortController();
        const isCurrent = () => isAccountCurrent() && !controller.signal.aborted
          && verifying.get(id) === controller;
        verifying.set(id, controller);
        void (async () => {
          try {
            // 删除提示触发账户范围的一次核验；隐藏页也只按服务端确认清理恢复身份。
            await client.readConversation(id, undefined, undefined, controller.signal, 1);
          } catch (reason) {
            if (isCurrent()) {
              if (isConversationNotFound(reason)) {
                removeUnavailableConversation(id);
                if (current.current.visible && !document.hidden && !browsingOlder.current) {
                  void refreshList.current?.();
                }
              } else if (current.current.visible && !document.hidden) setPageError(taskError(reason));
            }
          } finally {
            if (verifying.get(id) === controller) verifying.delete(id);
          }
        })();
        return;
      }
      if (change.kind !== 'tasks_changed' || !current.current.visible || document.hidden) return;
      if (browsingOlder.current) { setUpdatesAvailable(true); return; }
      void refreshList.current?.();
    };
    return () => {
      active = false;
      for (const controller of verifying.values()) controller.abort();
      verifying.clear();
      channel.close();
    };
  }, [client, client.sessionGeneration, recoveryAccount, removeUnavailableConversation]);

  async function loadOlderTasks() {
    const cursor = list?.next_before_task_ref;
    if (!visible || document.hidden || !cursor || pageRequest.current || current.current.client !== client) return;
    const controller = new AbortController(); pageRequest.current = controller;
    const epoch = listEpoch.current;
    const accountGeneration = client.sessionGeneration;
    // 第一页轮询只服务实时视图；开始读历史后暂停覆盖，手动刷新可重新进入实时模式。
    browsingOlder.current = true; setPageBusy(true); setPageError('');
    try {
      const page = await client.tasks(controller.signal, undefined, cursor);
      if (controller.signal.aborted || pageRequest.current !== controller || listEpoch.current !== epoch
        || current.current.client !== client || client.sessionGeneration !== accountGeneration
        || !current.current.visible || document.hidden) return;
      // 不完整或循环的游标不能悄悄隐藏更多历史，也不能无限重复加载已读页。
      if (page.has_more && (!page.items.length || !page.next_before_task_ref
        || page.next_before_task_ref === cursor || loadedTaskCursors.current.has(page.next_before_task_ref))) {
        throw new BusinessWorkbenchApiError('任务历史分页游标异常，请刷新后重新加载。', 'TASK_PAGE_CURSOR_INVALID');
      }
      loadedTaskCursors.current.add(cursor);
      setList(previous => {
        if (!previous || previous.next_before_task_ref !== cursor) return previous;
        const seen = new Set(previous.items.map(item => item.task_ref));
        return { ...page, items: [...previous.items, ...page.items.filter(item => !seen.has(item.task_ref))] };
      });
    } catch (reason) {
      if (!controller.signal.aborted && pageRequest.current === controller && listEpoch.current === epoch
        && current.current.visible && !document.hidden) setPageError(taskError(reason));
    } finally {
      if (pageRequest.current === controller) { pageRequest.current = null; setPageBusy(false); }
    }
  }

  useEffect(() => {
    // 私有交互在清理后一起采用新归属；render 中更新的异步守卫不能代替这次提交。
    setInteractionScope({ client, generation: sessionGeneration, account: recoveryAccount, taskRef });
  }, [client, sessionGeneration, recoveryAccount, taskRef, visible]);

  const lastChoice = useRef<HTMLButtonElement | null>(null);
  const showSelection = useCallback((button: HTMLButtonElement | null) => {
    if (!button) return;
    lastChoice.current = button;
    button.scrollIntoView?.({ block: 'nearest' });
  }, []);
  const inspector = useRef<HTMLElement>(null);
  const listHeading = useRef<HTMLHeadingElement>(null);
  const previousTask = useRef(taskRef);
  useEffect(() => {
    if (!visible || previousTask.current === taskRef) return;
    previousTask.current = taskRef;
    if (taskRef) {
      inspector.current?.focus({ preventScroll: true });
    } else {
      (lastChoice.current?.isConnected ? lastChoice.current : listHeading.current)?.focus();
      lastChoice.current = null;
    }
  }, [taskRef, visible]);

  // 草稿与请求提示变化不重建未变的目录和进度行；账户、选择、回调或服务端数据更新立即失效。
  const listItems = list?.items;
  const taskRows = useMemo(() => {
    let previousDay = '';
    return listItems?.map(item => {
      const validTime = projectTimeKey(item.created_at) !== null;
      const day = validTime ? toProjectDateTimeLocal(item.created_at).slice(0, 10) : '';
      const startOfDay = day && day !== previousDay;
      const { label, reason } = taskStatusParts(item);
      previousDay = day;
      const fullTime = formatProjectTime(item.created_at, { fallback: '时间未知', precision: 'second' });
      return <li key={item.task_ref}>
        {startOfDay && <div className="task-list-day">{day} · 上海时间</div>}
        <button className="control" aria-current={taskRef === item.task_ref ? 'true' : undefined}
          ref={taskRef === item.task_ref ? showSelection : undefined} onClick={() => onSelect(item.task_ref)}>
          <span className="task-list-title"><strong>{item.goal}</strong>{item.agent && <AgentByline agent={item.agent} />}</span>
          <span className="task-list-state" data-state={item.state} title={taskRef ? reason : undefined}>
            <span>{label}{reason && <span className={taskRef ? 'visually-hidden' : undefined}>：{reason}</span>}</span>
          </span>
          <small className="task-list-time" title={fullTime}>
            <span className="visually-hidden">{fullTime}</span>
            <span aria-hidden="true">{validTime ? formatProjectClock(item.created_at) : fullTime}</span>
          </small>
          <Icon name="right" />
        </button>
      </li>;
    });
  }, [client, sessionGeneration, listItems, taskRef, onSelect, showSelection]);
  const opened = taskRef && !selectionRemoved && sameInteraction && task;
  const reload = () => setRefresh(value => value + 1);
  const refreshButton = <button className="control" onClick={reload}><Icon name="refresh" />刷新任务状态</button>;

  return <main className="panel task-workspace" data-selected={taskRef ? 'true' : undefined}
    data-reading-key={`task-page:${taskRef}`} hidden={!visible}>
    {opened ? <h1 className="visually-hidden">我的任务</h1> : <PageHeading title="我的任务" headingRef={listHeading}
      help={taskRef ? undefined : '关闭页面不会取消任务。打开任务详情可查看执行记录、补充信息或取消任务。'}
      actions={<div className="action-row">
        {taskRef && <button type="button" className="control control--quiet" onClick={() => onSelect('')}>
          <Icon name="back" />返回任务列表</button>}
        {(taskRef || (list && !listError)) && refreshButton}
      </div>} />}
    <div className="task-layout">
      <section className="task-list-panel" aria-label="任务列表">
        {listError && <div className="task-list-message" role="alert">
          <h2>任务列表暂时无法更新</h2><p>{listError}</p>
          {!taskRef && refreshButton}
        </div>}
        {!list && !listError && <p className="task-list-message" role="status">正在读取任务列表…</p>}
        {list?.items.length === 0 && !listError && <div className="task-list-message">
          <h2>当前账户还没有任务</h2>
          <p>在对话中提问后，可在这里查看进度和结果。</p>
          {!taskRef && <a className="control" href="#/chat">前往工作台</a>}
        </div>}
        <ol className="task-list">{taskRows}</ol>
        {pageError && <p role="alert">{pageError}</p>}
        {updatesAvailable && <p className="muted" role="status">任务列表有更新，点「刷新任务状态」重新读取。</p>}
        {list?.has_more && list.next_before_task_ref && <button className="control load-more-button"
          disabled={pageBusy} onClick={() => void loadOlderTasks()}>
          {pageBusy ? '正在加载…' : '加载更早任务'}
        </button>}
      </section>
      {/* 任务切换重新建立详情滚动位置；引用仍直接来自唯一页面路由。 */}
      <section className="task-inspector" aria-label="当前任务" key={taskRef} ref={inspector} tabIndex={taskRef ? -1 : undefined}>
        {!taskRef && Boolean(list?.items.length) && <p className="visually-hidden">选择任务查看结果与执行记录。</p>}
        {taskRef && selectionRemoved && <p className="notice" role="status">原会话已不存在，请选择其他任务。</p>}
        {taskRef && !selectionRemoved && !task && !error && <p role="status">正在读取任务详情…</p>}
        {!task && error && <p role="alert">{error}</p>}
        {visible && taskRef && sameInteraction && !selectionRemoved && !task && error
          && (listItems?.find(item => item.task_ref === taskRef)?.web_enabled ?? read.progressDenied)
          && <TaskWebCard key={JSON.stringify([sessionGeneration, taskRef])} client={client} task={{ task_ref: taskRef }} busy />}
        {taskRef && !selectionRemoved && sameInteraction && <TaskDetail client={client} taskRef={taskRef}
          selectedRound={selectedRound} visible={visible} refresh={refresh} read={read}
          conversationId={current.current.conversationId} lastRound={current.current.roundNumber}
          onSelect={onSelect} onOpenConversation={onOpenConversation} onOpenLogs={onOpenLogs} onAgain={onAgain}
          onAccessInvalidated={reload} />}
      </section>
    </div>
  </main>;
}
