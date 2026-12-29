/** 按空间受众组合使用条件与文档诊断构建；正式发布由发布工作区负责。 */
import type { KnowledgeClient } from '../api/knowledgeClient';
import type { BuildRequest, CatalogItem } from '../api/client';
import { BuildConfirmation } from './BuildConfirmation';
import { PublicUseConditions, UsageConditions } from './UseConditions';
import { useUsagePreparation, type UsageSubmit } from './useUsagePreparation';
import type { KnowledgeOperations } from '../knowledge/useKnowledgeOperations';
import type { KnowledgeSettlement } from '../knowledge/useKnowledgeMutation';

type Props = {
  client: Pick<KnowledgeClient, 'catalog' | 'sessionGeneration' | 'prepareKnowledgeBuild'>;
  space: CatalogItem<'space'>; sourceRef: string;
  observer: KnowledgeOperations;
  disabled: boolean; visible: boolean; available?: boolean; acceptedOperationRef?: string;
  settlement?: KnowledgeSettlement;
  onSubmit: UsageSubmit; onBuild: (body: BuildRequest) => Promise<boolean>;
  onInspect: (reference: string, label: string) => void; onOpenOperation: (reference: string) => void;
};

export function UsageBuildPreparation(props: Props) {
  if (props.space.audience_kind === 'organization_private') return <OrganizationUsageBuildPreparation {...props} />;
  return <>
    <PublicUseConditions />
    <BuildConfirmation client={props.client} spaceRef={props.space.space_ref} sourceRef={props.sourceRef}
      disabled={props.disabled} visible={props.visible}
      acceptedOperationRef={props.acceptedOperationRef} onSubmit={props.onBuild} onInspect={props.onInspect} />
  </>;
}

function OrganizationUsageBuildPreparation({ client, observer, space, sourceRef, disabled, visible, available, acceptedOperationRef, settlement,
  onSubmit, onBuild, onInspect, onOpenOperation }: Props) {
  const usage = useUsagePreparation({ client, observer, space, disabled, available, onSubmit, acceptedOperationRef, settlement,
    focusSourceRef: sourceRef });
  return <>
    <UsageConditions model={usage} space={space} onOpenOperation={onOpenOperation} embedded />
    <BuildConfirmation client={client} spaceRef={space.space_ref} sourceRef={sourceRef}
      disabled={usage.preparationDisabled}
      visible={visible} acceptedOperationRef={acceptedOperationRef} beforePrepare={usage.prepare}
      configurationRevision={`${space.usage_rule_revision}:${usage.editRevision}`}
      onSubmit={body => usage.canProceed() ? onBuild(body) : Promise.resolve(false)} onInspect={onInspect} />
  </>;
}
