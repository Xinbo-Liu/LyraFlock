/** 应用壳按当前账号能力组织工作区导航，并隔离会话、资料预览与账号管理页面。 */
import { useCallback, useEffect, useMemo, useRef, useState, type MouseEvent, type ReactNode } from 'react';
import { BusinessWorkbenchApiClient, type BootstrapData, type MessageKnowledge } from '../api/client';
import { workbenchInputLimits } from '../api/contract.generated';
import { useAgentWorkspace } from '../agents/useAgentWorkspace';
import { AgentDirectory } from '../agents/AgentDirectory';
import { ConversationPage } from '../chat/ConversationPage';
import { isKnowledgeWorkspace, knowledgeHomePages, knowledgeRouteWorkspace, type KnowledgeWorkspaceKind } from '../knowledge/knowledgeViews';
import { TaskPage } from '../tasks/TaskPage';
import type { TaskControlTarget } from '../tasks/TaskControls';
import { MaterialViewer } from '../materials/MaterialViewer';
import { PreviewReturnBoundary } from '../materials/PreviewReturnBoundary';
import { WorkbenchNavigation, type NavigationGroup } from './WorkbenchNavigation';
import { readWorkbenchRoute, useWorkbenchRouter } from './router';
import { workspaceTitles, type Workspace } from '../shared/workspaces';
import { PageNotice } from '../shared/PageLayout';
import { KnowledgeActivityProvider, UploadActivityTrigger, UploadActivityPanel, useActivityOperations } from '../knowledge/KnowledgeActivity';
import { lazyPage } from './lazyPage';

const KnowledgeWorkspace = lazyPage(() => import('../knowledge/KnowledgeWorkspace').then(page => page.KnowledgeWorkspace));
const RuntimeCenter = lazyPage(() => import('../diagnostics/RuntimeCenter').then(page => page.RuntimeCenter));
const PluginPage = lazyPage(() => import('../plugins/PluginPage').then(page => page.PluginPage));
const OcrPage = lazyPage(() => import('../ocr/OcrPage').then(page => page.OcrPage));
const RecyclePage = lazyPage(() => import('../recycle/RecyclePage').then(page => page.RecyclePage));
const AccountManagement = lazyPage(() => import('./AccountManagement').then(page => page.AccountManagement));
const ChatModelsPage = lazyPage(() => import('../models/ChatModelsPage').then(page => page.ChatModelsPage));

const workspaceGroups: readonly (NavigationGroup & { platformAdminOnly?: boolean })[] = [
  { key: 'conversation', title: '对话与任务', workspaces: ['chat', 'agents', 'tasks'] },
  { key: 'library', title: '文件库', workspaces: Object.keys(knowledgeHomePages) as KnowledgeWorkspaceKind[] },
  { key: 'ocr', title: workspaceTitles.ocr, workspaces: ['ocr'] },
  { key: 'plugins', title: '插件', workspaces: ['internal-tools', 'business-tools', 'mcp-tools'] },
  { key: 'diagnostics', title: workspaceTitles.diagnostics, workspaces: ['diagnostics'], platformAdminOnly: true },
  { key: 'recycle', title: workspaceTitles.recycle, workspaces: ['recycle'] },
  { key: 'accounts', title: workspaceTitles.accounts, workspaces: ['accounts'], platformAdminOnly: true },
  { key: 'models', title: '模型配置', category: true, workspaces: ['models'], platformAdminOnly: true }
];

type WorkbenchShellProps = {
  client: BusinessWorkbenchApiClient; accountControls: ReactNode;
};

export function WorkbenchShell(props: WorkbenchShellProps) {
  const { client } = props;
  const session = useRef({ client, generation: client.sessionGeneration, key: 0 });
  if (session.current.client !== client || session.current.generation !== client.sessionGeneration) {
    session.current = { client, generation: client.sessionGeneration, key: session.current.key + 1 };
  }
  // 登录身份变化先移除整个工作区私有态；URL 只留下待当前账户重新授权的资源引用。
  return <KnowledgeActivityProvider key={session.current.key} client={client}><WorkbenchSession {...props} /></KnowledgeActivityProvider>;
}

function WorkbenchSession({ client, accountControls }: WorkbenchShellProps) {
  const operations = useActivityOperations();
  const { route, knowledgeSpaceRef, navigate, registerNavigationGuard } = useWorkbenchRouter();
  const platformAdmin = client.sessionIdentity?.role === 'platform_admin';
  const canGovern = client.sessionIdentity?.capabilities.includes('build') ?? false;
  const [historyHost, setHistoryHost] = useState<HTMLDivElement | null>(null);
  const conversationSelection = useRef('');
  const [bootstrap, setBootstrap] = useState<BootstrapData | null>(null);
  const agents = useAgentWorkspace(client, bootstrap?.agents_enabled === true);
  const currentRoute = useRef(route);
  currentRoute.current = route;
  const [error, setError] = useState('');
  const [bootstrapError, setBootstrapError] = useState('');
  const [bootstrapRevision, setBootstrapRevision] = useState(0);
  const [knowledge, setKnowledge] = useState<MessageKnowledge>({ mode: 'auto' });
  const [knowledgeLocked, setKnowledgeLocked] = useState(false);
  const [knowledgeVisited, setKnowledgeVisited] = useState(false);
  const [tasksVisited, setTasksVisited] = useState(false);
  const [runtime, setRuntime] = useState({ operationRef: '', traceId: '', messageAt: '', agentTaskRef: '' });
  const [requestedOperation, setRequestedOperation] = useState('');
  const [example, setExample] = useState<{ key: number; text: string; conversationId?: string; task?: TaskControlTarget } | null>(null);
  const knowledgeVisible = Boolean(route.knowledge) && (route.workspace !== 'admin' || canGovern);
  const navigationGroups = useMemo<NavigationGroup[]>(() => workspaceGroups
    .filter(group => !group.platformAdminOnly || platformAdmin)
    .map(group => ({ ...group, workspaces: group.workspaces.filter(workspace => workspace !== 'admin' || canGovern) })),
  [platformAdmin, canGovern]);
  const operationOpened = useCallback(() => setRequestedOperation(''), []);
  const onConversationChange = useCallback((id: string, mode: 'push' | 'replace') => {
    conversationSelection.current = id;
    if (mode === 'push' || route.workspace === 'chat') navigate({ workspace: 'chat', conversationId: id || undefined }, mode);
  }, [navigate, route.workspace]);
  const returnToChat = useCallback(() => {
    navigate({ workspace: 'chat', conversationId: conversationSelection.current || undefined });
  }, [navigate]);

  useEffect(() => {
    let active = true;
    setBootstrap(null); setBootstrapError('');
    void client.bootstrap().then(value => { if (active) setBootstrap(value); })
      .catch(reason => { if (active) setBootstrapError(reason instanceof Error ? reason.message : '无法读取运行状态'); });
    return () => { active = false; };
  }, [client, bootstrapRevision]);
  useEffect(() => {
    if (knowledgeVisible) setKnowledgeVisited(true);
    if (route.workspace === 'tasks') setTasksVisited(true);
  }, [route.workspace, knowledgeVisible]);

  function followWorkspace(event: MouseEvent<HTMLAnchorElement>, workspace: Workspace) {
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault(); openWorkspace(workspace);
  }
  function openWorkspace(workspace: Workspace) {
    if (isKnowledgeWorkspace(workspace)) {
      const spaceRef = route.spaceRef ?? knowledgeSpaceRef ?? knowledge.space_ref ?? undefined;
      navigate({ workspace, spaceRef, knowledge: { page: knowledgeHomePages[workspace] } });
    } else if (workspace === 'diagnostics') openRuntime();
    else if (workspace === 'chat') returnToChat();
    else navigate({ workspace });
  }
  function openRuntime(operationRef = '', traceId = '', messageAt = '', agentTaskRef = '') {
    setRuntime({ operationRef, traceId, messageAt, agentTaskRef }); navigate({ workspace: 'diagnostics' });
  }
  function openProcessing(spaceRef: string, operationRef?: string) {
    navigate({ workspace: 'processing', spaceRef,
      knowledge: operationRef ? { page: 'operation', operationRef } : { page: 'operations' } });
  }
  const chat = bootstrap?.model_profiles?.chat;
  const setup = bootstrap?.status === 'ready' && (chat === 'not_configured' || chat === 'not_selected');
  const status = bootstrap === null ? (bootstrapError ? '失败' : '连接中')
    : setup ? '待配置' : bootstrap.status === 'ready' ? '就绪' : '受限';
  const runtimeLabel = bootstrap === null ? (bootstrapError ? '连接失败' : '正在连接')
    : bootstrap.status !== 'ready' ? platformAdmin ? '查看运行提示' : '部分功能受限'
    : chat === 'not_configured' ? '未配置聊天模型' : chat === 'not_selected' ? '未选择默认模型' : '运行就绪';
  const statusTarget = setup ? 'models' : 'diagnostics';
  return <div className="app-shell">
    <WorkbenchNavigation historyRef={setHistoryHost} groups={navigationGroups} workspace={route.workspace === 'preview' ? 'materials' : route.workspace}
      onFollow={followWorkspace} accountControls={accountControls} activity={<UploadActivityTrigger />}
      runtime={<button className={`control runtime-pill ${setup ? 'limited' : bootstrap?.status ?? 'loading'}`}
        aria-label={platformAdmin ? setup ? '打开模型配置' : '打开系统日志' : runtimeLabel}
        title={runtimeLabel} data-status={status} aria-current={route.workspace === statusTarget ? 'page' : undefined}
        disabled={!platformAdmin} onClick={() => openWorkspace(statusTarget)}>
        <span aria-hidden="true" /><span className="runtime-label">{runtimeLabel}</span>
      </button>} />
    {bootstrapError && <div role="alert" className="error-banner bootstrap-problem">
      <div><strong>工作台初始化失败</strong><p>{bootstrapError}</p></div>
      <button className="control control--primary" onClick={() => setBootstrapRevision(value => value + 1)}>重新连接</button>
    </div>}
    {error && <p role="alert" className="error-banner">{error}</p>}
    <PreviewReturnBoundary route={window.location.hash}>
      {route.workspace === 'ocr' && <OcrPage client={client} administrator={platformAdmin}
        onConfigure={() => openWorkspace('internal-tools')} registerNavigationGuard={registerNavigationGuard}
        onOpenLogs={platformAdmin ? (traceId, attemptedAt) => openRuntime('', traceId, attemptedAt) : undefined} />}
      {(route.workspace === 'internal-tools' || route.workspace === 'business-tools' || route.workspace === 'mcp-tools') && <PluginPage
        key={route.workspace} client={client} category={route.workspace === 'internal-tools' ? 'internal' : route.workspace === 'business-tools' ? 'business' : 'mcp'}
        bootstrap={bootstrap} registerNavigationGuard={registerNavigationGuard} onOpenOcr={() => navigate({ workspace: 'ocr' })}
        onExample={text => { setExample(current => ({ key: (current?.key ?? 0) + 1, text })); returnToChat(); }} />}
      <UploadActivityPanel onOpenProcessing={openProcessing} />
      {route.workspace === 'accounts' && (platformAdmin
        ? <AccountManagement client={client} /> : <PageNotice title="需要管理权限" message="仅平台管理员可管理账号和组织。">
          <button className="control" onClick={returnToChat}>返回工作台</button>
        </PageNotice>)}
      {route.workspace === 'models' && (platformAdmin
        ? <ChatModelsPage client={client} modelRef={route.modelRef} modelPurpose={route.modelPurpose}
          registerNavigationGuard={registerNavigationGuard} openOcrPolicy={() => navigate({ workspace: 'models', modelPurpose: 'ocr' })}
          openModel={modelRef => navigate({ workspace: 'models', modelRef })}
          onSaved={() => setBootstrapRevision(value => value + 1)} /> : <PageNotice title="需要管理权限" message="仅平台管理员可更改模型配置。">
            <button className="control" onClick={returnToChat}>返回工作台</button>
          </PageNotice>)}
      {route.workspace === 'agents' && <AgentDirectory client={client} agents={agents}
        models={bootstrap?.model_profiles} registerNavigationGuard={registerNavigationGuard}
        openLibrary={() => openWorkspace('materials')} conversationId={conversationSelection.current}
        onSelect={choice => {
          const id = conversationSelection.current;
          void agents.choose(id, choice).then(ok => {
            if (ok && currentRoute.current.workspace === 'agents' && conversationSelection.current === id) returnToChat();
          });
        }} />}
      <ConversationPage historyHost={historyHost} openConfiguration={openWorkspace} openAgents={() => openWorkspace('agents')}
        agents={agents} client={client} bootstrap={bootstrap} visible={route.workspace === 'chat'}
        requestedConversationId={route.conversationId} onConversationChange={onConversationChange}
        knowledge={knowledge} setKnowledge={setKnowledge} example={example}
        onKnowledgeLockChange={setKnowledgeLocked}
        openLibrary={() => openWorkspace('materials')}
        openTasks={(taskRef, roundNumber) => navigate({ workspace: 'tasks', taskRef, roundNumber })}
        onOpenLogs={platformAdmin ? (traceId, messageAt) => openRuntime('', traceId, messageAt) : undefined} />
      {route.workspace === 'admin' && !canGovern
        && <PageNotice title="需要管理权限" message="当前账号没有组织治理权限，请回到资料列表。">
          <button className="control" onClick={() => openWorkspace('materials')}>返回资料列表</button>
        </PageNotice>}
      {knowledgeVisited && <section className="library-panel" aria-label="知识工作区" hidden={!knowledgeVisible}>
        <KnowledgeWorkspace client={client} operations={operations} visible={knowledgeVisible}
          spaceRef={route.spaceRef ?? knowledgeSpaceRef ?? knowledge.space_ref ?? ''}
          route={route.knowledge ?? { page: 'sources' }} registerNavigationGuard={registerNavigationGuard}
          onNavigate={(spaceRef, next, replace) => navigate({ workspace: knowledgeRouteWorkspace(next), spaceRef, knowledge: next }, replace ? 'replace' : 'push')}
          onOpenLogs={openRuntime} requestedOperation={requestedOperation} onOperationOpened={operationOpened}
          onChooseFile={(spaceRef, sourceRef) => {
            if (knowledgeLocked) {
              setError('当前消息正在发送或等待核对。请回到对话等待发送结束或核对原提交。'); return;
            }
            const previous = knowledge.space_ref === spaceRef ? knowledge.source_refs ?? [] : [];
            if (!previous.includes(sourceRef) && previous.length >= workbenchInputLimits.selectedSources) {
              setError(`每次最多选择 ${workbenchInputLimits.selectedSources} 份文档，请先在对话中移除其他文档。`); return;
            }
            setError('');
            setKnowledge({ mode: 'auto', space_ref: spaceRef, source_refs: [...new Set([...previous, sourceRef])] });
            returnToChat();
          }} />
      </section>}
      {route.workspace === 'preview' && (route.material ? <MaterialViewer client={client} target={route.material}
        presentation={readWorkbenchRoute(route.material.returnTo ?? '#/materials').knowledge ? 'library' : 'default'}
        key={JSON.stringify(route.material)} /> : <PageNotice title="无法打开资料" message="资料地址不完整，请从资料列表或引用重试。">
          <button className="control" onClick={() => openWorkspace('materials')}>返回资料列表</button>
        </PageNotice>)}
      {route.workspace === 'recycle' && <RecyclePage client={client} operations={operations} tab={route.recycleTab ?? 'chat'}
        spaceRef={route.spaceRef} onOpenProcessing={openProcessing}
        onTab={recycleTab => navigate({ workspace: 'recycle', recycleTab, spaceRef: route.spaceRef })}
        onSpaceChange={spaceRef => navigate({ workspace: 'recycle', recycleTab: 'materials', spaceRef },
          route.spaceRef ? 'push' : 'replace')}
        onOpenChat={conversationId => navigate({ workspace: 'chat', conversationId })} />}
      {tasksVisited && <TaskPage client={client} visible={route.workspace === 'tasks'} taskRef={route.taskRef ?? ''}
        onOpenConversation={conversationId => navigate({ workspace: 'chat', conversationId })}
        onAgain={task => {
          setExample(current => ({ key: (current?.key ?? 0) + 1, text: task.goal, task,
            conversationId: task.conversation_id }));
          navigate({ workspace: 'chat', conversationId: task.conversation_id });
        }}
        roundNumber={route.roundNumber}
        onOpenLogs={platformAdmin ? (traceId, messageAt, taskRef) => openRuntime('', traceId, messageAt, taskRef) : undefined}
        onSelect={(taskRef, roundNumber) => navigate({ workspace: 'tasks', taskRef, roundNumber })} />}
      {route.workspace === 'diagnostics' && <section className="diagnostics-workspace">
        <RuntimeCenter client={client} {...runtime} readiness={bootstrap?.readiness} limitedReasons={bootstrap?.limited_reasons} onOpenOperation={ref => {
            setRequestedOperation(ref); openWorkspace('processing');
          }} />
      </section>}
    </PreviewReturnBoundary>
  </div>;
}
