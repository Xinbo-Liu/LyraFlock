/** 资料工作区从路由读取页面与空间选择。 */
import type { KnowledgeClient } from '../api/knowledgeClient';
import { KnowledgeWorkbench } from './KnowledgeWorkbench';
import { knowledgeRouteForSpaceChange, knowledgeRouteWorkspace, type KnowledgeRoute } from './knowledgeViews';
import type { KnowledgeOperations } from './useKnowledgeOperations';
import type { NavigationGuard } from '../shared/workspaces';

type Props = {
  client: KnowledgeClient; visible: boolean;
  operations: KnowledgeOperations; spaceRef: string; route: KnowledgeRoute;
  onNavigate: (space: string, route: KnowledgeRoute, replace?: boolean) => void;
  registerNavigationGuard: (guard: NavigationGuard | null) => void;
  onChooseFile: (spaceRef: string, sourceRef: string) => void;
  onOpenLogs: (operationRef?: string) => void; requestedOperation: string; onOperationOpened: () => void;
};
export function KnowledgeWorkspace({ client, operations, visible, spaceRef, route, onNavigate,
  registerNavigationGuard, onChooseFile, onOpenLogs, requestedOperation, onOperationOpened }: Props) {
  return <KnowledgeWorkbench client={client} operationObserver={operations} route={route} visible={visible} workspace={knowledgeRouteWorkspace(route)}
    selectedSpace={spaceRef} onSpaceChange={value => onNavigate(value, knowledgeRouteForSpaceChange(route), !spaceRef)}
    registerNavigationGuard={registerNavigationGuard}
    onRouteChange={(next, replace) => onNavigate(next.page === 'document' ? next.document.spaceRef
      : 'source' in next && next.source ? next.source.spaceRef : spaceRef, next, replace)} onChooseFile={onChooseFile} onOpenLogs={onOpenLogs}
    requestedOperation={requestedOperation} onOperationOpened={onOperationOpened} />;
}
