/** 为独立页面用例装配真实会话所有者；业务组件不提供测试专用或重复状态回退。 */
import { useEffect, useState, type ComponentProps } from 'react';
import { KnowledgeWorkbench as Workbench } from './KnowledgeWorkbench';
import { MaterialTrash as Trash } from '../recycle/MaterialTrash';
import { useKnowledgeOperations } from './useKnowledgeOperations';
import { KnowledgeActivityProvider, UploadActivityPanel, UploadActivityTrigger, useActivityOperations } from './KnowledgeActivity';

type Props = Omit<ComponentProps<typeof Workbench>, 'operationObserver'>;
function WorkbenchSession(props: Props) {
  const operations = useActivityOperations();
  const [route, setRoute] = useState(props.route);
  useEffect(() => setRoute(props.route), [props.route]);
  const navigate = (next: Props['route']) => { setRoute(next); props.onRouteChange(next); };
  return <><UploadActivityTrigger /><Workbench {...props} route={route} onRouteChange={navigate}
    operationObserver={operations} /><UploadActivityPanel onOpenProcessing={(spaceRef, operationRef) => {
      if (spaceRef !== props.selectedSpace) props.onSpaceChange(spaceRef);
      navigate({ page: 'operation', operationRef });
    }} /></>;
}
export function KnowledgeWorkbench(props: Props) {
  return <KnowledgeActivityProvider key={props.client.sessionGeneration} client={props.client}><WorkbenchSession {...props} /></KnowledgeActivityProvider>;
}
export function MaterialTrash(props: Omit<ComponentProps<typeof Trash>, 'operations'>) {
  const operations = useKnowledgeOperations(props.client);
  return <Trash {...props} operations={operations} />;
}
