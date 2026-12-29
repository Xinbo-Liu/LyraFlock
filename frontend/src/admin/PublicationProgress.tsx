/** 发布阶段、已受理子操作和停止边界共用同一业务投影。 */
import type { KnowledgeClient } from '../api/knowledgeClient';
import type { Publication } from '../api/client';
import { useState } from 'react';
import { ProcessingStages } from '../knowledge/ProcessingStages';
import { processingDuration } from '../knowledge/processingDuration';
import type { KnowledgeOperations } from '../knowledge/useKnowledgeOperations';
import { knowledgeState, time } from '../knowledge/knowledgeViews';

const publicationPhases: Record<Publication['phase'], string> = {
  confirming_usage: '正在确认使用条件', waiting_for_sync: '等待访问状态同步', building: '正在构建与核验',
  awaiting_confirmation: '候选已就绪，等待确认发布', activating: '正在启用空间版本', verifying: '正在核对发布结果',
  blocked: '需要处理', stopping: '已停止后续发布，当前步骤仍在处理', stopped: '本次发布已停止', published: '已发布',
};
export const publicationBlockers: Record<string, string> = {
  publication_sync_pending: '资料访问状态正在同步，完成后即可发布。',
  publication_space_unavailable: '空间当前不可发布，请核对空间状态。',
  publication_sources_empty: '没有可采用的资料版本。', publication_capacity_exceeded: '本次资料范围超出构建容量。',
  publication_request_capacity_exceeded: '本次构建范围超过单次请求大小限制，请暂不采用部分版本后重新核对。',
  publication_draft_stale: '草稿包含已不在当前可发布范围内的版本，请清除失效选择后重新核对。',
  publication_use_terms_required: '待确认版本缺少当前有效的使用条件，请检查空间规则或对应例外。',
  publication_conflict_review_required: '已知冲突需要明确处理，请逐项确认下方冲突选择。',
  publication_rule_no_longer_applies: '原空间规则已失效或资料范围发生变化，请在发布页核对后采用。',
  publication_snapshot_changed: '本次资料、权限、使用规则或活动版本发生变化，请核对差异后重新确认。',
  publication_authority_revoked: '原发起人的账户或空间管理权限已失效，后续步骤已暂停。',
  publication_candidate_missing: '构建已结束，但未能读取候选版本。请核对相关记录后重新确认发布范围。',
  publication_candidate_binding_invalid: '候选版本与原构建记录不一致。请核对相关记录后重新确认发布范围。',
  publication_candidate_revision_invalid: '候选版本修订无法核对。请核对相关记录后重新确认发布范围。',
  publication_result_mismatch: '启用结果、活动版本与资料版本清单尚未一致，当前不会标记为已发布。',
};

function isAccepted(step: Publication['steps'][number]): boolean {
  return !['prepared', 'superseded'].includes(step.state);
}

function PublicationStep({ step, spaceRef, client, observer, active }: {
  step: Publication['steps'][number]; spaceRef: string;
  client: Pick<KnowledgeClient, 'processingStages'>; observer: KnowledgeOperations;
  active: boolean;
}) {
  const [expanded, setExpanded] = useState(false);
  return <li><details onToggle={event => setExpanded(event.currentTarget.open)}>
    <summary>{({ usage: '确认使用条件', build: '构建与封存核验', activate: '启用空间版本' })[step.kind]}
      {' · '}{step.state === 'prepared' ? '等待受理' : step.state === 'superseded' ? '范围已重新确认，本步骤未受理' : knowledgeState(step.state)}
      {step.attempt > 1 && ` · 第 ${step.attempt} 次尝试`}
      {step.completed_at && ` · ${processingDuration(step.accepted_at, step.completed_at) ?? '耗时待核对'}`}</summary>
    {expanded && <><p>{time(step.accepted_at)}{step.completed_at && ` → ${time(step.completed_at)}`}</p>
      {isAccepted(step) && <ProcessingStages client={client} observer={observer} spaceRef={spaceRef}
        operationRef={step.operation_ref} active={active} />}
      <details><summary>技术详情</summary><p className="reference">操作：{step.operation_ref}</p>
        <p>确认范围修订：{step.confirmation_revision}</p>{step.failure_code && <code>{step.failure_code}</code>}</details></>}
  </details></li>;
}

export function PublicationProgress({ value, client, observer }: {
  value: Publication; client: Pick<KnowledgeClient, 'processingStages'>; observer: KnowledgeOperations;
}) {
  const [latest] = value.steps.slice(-1);
  return <section className="publication-progress" aria-label="发布进度">
    <h3 aria-live="polite">{value.blocker === 'publication_sync_pending' ? '等待访问状态同步' : publicationPhases[value.phase]}</h3>
    <p>本次包含 {value.snapshot.sources.length} 个资料版本 · {value.require_second_confirmation ? '构建后再次确认' : '自动完成构建、核验和启用'}</p>
    {value.stop_requested && <p className="notice">后续尚未受理的步骤不会继续。已受理的构建会完成必要清理，候选会保留。
      {latest?.kind === 'activate' && isAccepted(latest) && '启用已经受理，停止不能撤回这次启用。'}</p>}
    {value.blocker && <p className="error-banner" role="alert">{value.blocker === 'publication_sync_pending' && value.actions.includes('retry')
      ? '请等待访问状态同步完成，再重试当前步骤。' : publicationBlockers[value.blocker] ?? '当前步骤需要处理，请展开步骤详情核对原因。'}</p>}
    <ol className="publication-steps">{value.steps.map(step => <PublicationStep key={step.step_ref}
      step={step} spaceRef={value.space_ref} client={client} observer={observer}
      active={['accepted', 'running', 'result_unknown'].includes(step.state)
        || step === latest && !['published', 'stopped', 'blocked', 'awaiting_confirmation'].includes(value.phase)} />)}</ol>
    <dl className="event-times">
      {value.observed_at !== value.completed_at && <div><dt>最近确认</dt><dd>{time(value.observed_at)}</dd></div>}
      {value.completed_at && <div><dt>结束</dt><dd>{time(value.completed_at)}</dd></div>}
    </dl>
    {value.phase === 'published' && <p>确认发布到可问答 · {processingDuration(value.accepted_at, value.completed_at)}</p>}
  </section>;
}
