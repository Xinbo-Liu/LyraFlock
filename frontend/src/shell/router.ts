/** 路由统一保存工作区、空间与资料身份；正文、草稿及文件名不进入地址。 */
import { useCallback, useEffect, useRef, useState } from 'react';
import { materialTarget, materialViewerHref, type MaterialTarget } from '../materials/viewerRoute';
import { conversationHref, workspaceTitles, type Workspace, type NavigationGuard } from '../shared/workspaces';
import { isKnowledgeWorkspace, knowledgeHomePages, knowledgeRouteWorkspace, type KnowledgeRoute } from '../knowledge/knowledgeViews';
export type WorkbenchRoute = { workspace: Workspace; modelRef?: string; modelPurpose?: 'ocr'; taskRef?: string; roundNumber?: number; conversationId?: string; material?: MaterialTarget;
  recycleTab?: 'chat' | 'materials'; spaceRef?: string; knowledge?: KnowledgeRoute };

function readKnowledgeRoute(parameters: URLSearchParams, workspace: Workspace, spaceRef: string): KnowledgeRoute | undefined {
  if (!isKnowledgeWorkspace(workspace)) return;
  const page = parameters.get('page'), sourceRef = parameters.get('source_ref');
  const source = sourceRef ? { spaceRef, sourceRef, label: '' } : undefined;
  if (page === 'release' || page === 'use-conditions') return { page, source, publicationRef: parameters.get('publication_ref') ?? undefined };
  if (page === 'document' && source) {
    const section = parameters.get('section');
    return { page, document: source, section: section === 'analysis' || section === 'build' || section === 'evaluation' ? section : 'versions',
      subjectRef: parameters.get('subject_ref') ?? undefined,
      ...(parameters.has('after_ref') ? { afterRef: parameters.get('after_ref')! } : {}) };
  }
  if (page === 'sources' || page === 'evaluation') return { page };
  const operationRef = parameters.get('operation_ref');
  if (workspace === 'processing' || page === 'operations' || page === 'operation') {
    const bucket = parameters.get('bucket'), evaluationSource = parameters.get('evaluation_source_ref');
    const evaluationVersion = parameters.get('evaluation_version_ref');
    return { ...(operationRef ? { page: 'operation', operationRef } as const : { page: 'operations' } as const),
      ...(bucket === 'active' || bucket === 'attention' || bucket === 'history' ? { bucket } : {}),
      ...(parameters.get('command_type') ? { commandType: parameters.get('command_type')! } : {}),
      ...(operationRef && evaluationSource && evaluationVersion ? { evaluationReturn: {
        document: { spaceRef, sourceRef: evaluationSource, label: '' }, versionRef: evaluationVersion,
        ...(parameters.get('evaluation_after_ref') ? { afterRef: parameters.get('evaluation_after_ref')! } : {}) } } : {}),
      ...(sourceRef ? { sourceRef } : {}),
      ...(parameters.get('after_ref') ? { afterRef: parameters.get('after_ref')! } : {}) };
  }
  return { page: knowledgeHomePages[workspace] };
}

export function readWorkbenchRoute(hash: string): WorkbenchRoute {
  const [path, query] = hash.replace(/^#\/?/, '').split('?');
  const workspace = Object.hasOwn(workspaceTitles, path) ? path as Workspace : 'chat';
  const parameters = new URLSearchParams(query);
  const taskRef = workspace === 'tasks' ? parameters.get('task_ref') : null;
  const roundNumber = taskRef ? Number(parameters.get('round_number')) : 0;
  const conversationId = path === 'chat' ? parameters.get('conversation_id') : null;
  const spaceRef = parameters.get('space_ref') ?? undefined;
  const knowledge = readKnowledgeRoute(parameters, workspace, spaceRef ?? '');
  return { workspace: knowledge ? knowledgeRouteWorkspace(knowledge) : workspace,
    ...(workspace === 'models' ? parameters.get('purpose') === 'ocr' ? { modelPurpose: 'ocr' as const }
      : parameters.get('model_ref') ? { modelRef: parameters.get('model_ref')! } : {} : {}),
    ...(taskRef ? { taskRef } : {}),
    ...(Number.isSafeInteger(roundNumber) && roundNumber > 0 ? { roundNumber } : {}),
    ...(conversationId ? { conversationId } : {}),
    ...(workspace === 'preview' ? { material: materialTarget(parameters) } : {}),
    ...(workspace === 'recycle' ? { recycleTab: parameters.get('tab') === 'materials' ? 'materials' as const : 'chat' as const } : {}),
    ...(spaceRef ? { spaceRef } : {}), ...(knowledge ? { knowledge } : {}) };
}

export function workbenchHref(next: WorkbenchRoute): string {
  if (next.workspace === 'preview' && next.material) return materialViewerHref(next.material);
  const parameters = new URLSearchParams();
  if (next.workspace === 'models') {
    if (next.modelPurpose) parameters.set('purpose', next.modelPurpose);
    else if (next.modelRef) parameters.set('model_ref', next.modelRef);
  }
  if (next.workspace === 'tasks' && next.taskRef) {
    parameters.set('task_ref', next.taskRef);
    if (next.roundNumber !== undefined) parameters.set('round_number', String(next.roundNumber));
  }
  if (next.workspace === 'recycle') parameters.set('tab', next.recycleTab ?? 'chat');
  if (next.spaceRef) parameters.set('space_ref', next.spaceRef);
  const knowledge = next.knowledge;
  if (knowledge) {
    parameters.set('page', knowledge.page);
    const source = knowledge.page === 'document' ? knowledge.document : 'source' in knowledge ? knowledge.source : undefined;
    if (source) parameters.set('source_ref', source.sourceRef);
    if (knowledge.page === 'document') {
      parameters.set('section', knowledge.section);
      if (knowledge.subjectRef) parameters.set('subject_ref', knowledge.subjectRef);
      if (knowledge.afterRef) parameters.set('after_ref', knowledge.afterRef);
    }
    if (knowledge.page === 'operations' || knowledge.page === 'operation') {
      if (knowledge.page === 'operation') {
        parameters.set('operation_ref', knowledge.operationRef);
        const evaluationReturn = knowledge.evaluationReturn;
        if (evaluationReturn && evaluationReturn.document.spaceRef === next.spaceRef) {
          parameters.set('evaluation_source_ref', evaluationReturn.document.sourceRef);
          parameters.set('evaluation_version_ref', evaluationReturn.versionRef);
          if (evaluationReturn.afterRef) parameters.set('evaluation_after_ref', evaluationReturn.afterRef);
        }
      }
      if (knowledge.bucket) parameters.set('bucket', knowledge.bucket);
      if (knowledge.commandType) parameters.set('command_type', knowledge.commandType);
      if (knowledge.sourceRef) parameters.set('source_ref', knowledge.sourceRef);
      if (knowledge.afterRef) parameters.set('after_ref', knowledge.afterRef);
    }
    if ('publicationRef' in knowledge && knowledge.publicationRef) parameters.set('publication_ref', knowledge.publicationRef);
  }
  const path = next.workspace === 'chat' ? conversationHref(next.conversationId) : `#/${next.workspace}`;
  return `${path}${parameters.size ? `${path.includes('?') ? '&' : '?'}${parameters}` : ''}`;
}

export function useWorkbenchRouter() {
  const [{ route, knowledgeSpaceRef }, setNavigation] = useState(() => {
    const initial = readWorkbenchRoute(window.location.hash);
    return { route: initial, knowledgeSpaceRef: initial.knowledge ? initial.spaceRef : undefined };
  });
  const setRoute = useCallback((next: WorkbenchRoute) => setNavigation(current => ({
    route: next, knowledgeSpaceRef: next.knowledge && next.spaceRef ? next.spaceRef : current.knowledgeSpaceRef
  })), []);
  const guard = useRef<NavigationGuard | null>(null);
  const position = useRef({ hash: window.location.hash, index: Number(window.history.state?.workbenchPosition ?? 0) });
  const restored = useRef<(() => void) | null>(null);
  const approvedHistory = useRef<{ hash: string; index: number } | null>(null);
  const registerNavigationGuard = useCallback((value: NavigationGuard | null) => { guard.current = value; }, []);
  useEffect(() => {
    window.history.replaceState({ ...window.history.state, workbenchPosition: position.current.index }, '', window.location.href);
    const read = () => {
      const hash = window.location.hash;
      const index = typeof window.history.state?.workbenchPosition === 'number'
        ? window.history.state.workbenchPosition as number : position.current.index + 1;
      if (restored.current) {
        if (hash !== position.current.hash || index !== position.current.index) return;
        const action = restored.current; restored.current = null; action(); return;
      }
      // 恢复原位置的 popstate 后还可能收到同一条目的 hashchange。只在真正离开时消费放行。
      if (hash === position.current.hash && index === position.current.index) return;
      window.history.replaceState({ ...window.history.state, workbenchPosition: index }, '', window.location.href);
      const approved = approvedHistory.current;
      approvedHistory.current = null;
      if (hash === position.current.hash) { position.current = { hash, index }; return; }
      if (guard.current && index !== position.current.index && (approved?.hash !== hash || approved.index !== index)) {
        const distance = index - position.current.index;
        restored.current = () => guard.current?.(() => {
          approvedHistory.current = { hash, index };
          window.history.go(distance);
        });
        window.history.go(-distance); return;
      }
      position.current = { hash, index }; setRoute(readWorkbenchRoute(hash));
    };
    window.addEventListener('popstate', read); window.addEventListener('hashchange', read);
    return () => { window.removeEventListener('popstate', read); window.removeEventListener('hashchange', read); };
  }, []);
  const navigate = useCallback((next: WorkbenchRoute, mode: 'push' | 'replace' = 'push') => {
    const hash = workbenchHref(next);
    if (hash === position.current.hash) return;
    const commit = () => {
      const index = position.current.index + (mode === 'push' ? 1 : 0);
      approvedHistory.current = null;
      const state = { ...window.history.state, workbenchPosition: index };
      if (mode === 'replace') window.history.replaceState(state, '', hash);
      else window.history.pushState(state, '', hash);
      position.current = { hash, index }; setRoute(readWorkbenchRoute(hash));
    };
    if (guard.current) guard.current(commit); else commit();
  }, []);
  return { route, knowledgeSpaceRef, navigate, registerNavigationGuard };
}
