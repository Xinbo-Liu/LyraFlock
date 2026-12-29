/** 在资料详情展示活动版本收录情况及实际可行的下一步。 */
import type { ReactNode } from 'react';
import type { CatalogItem } from '../api/client';
import { CopyTextButton } from '../shared/CopyTextButton';
import { knowledgeState, sourceReleaseLabel, type SourceGuidanceKind } from '../knowledge/knowledgeViews';

export function SourceTrace({ traceId }: { traceId?: string }) {
  if (!traceId) return null;
  return <details className="source-trace"><summary>请求追踪号</summary>
    <code><span className="visually-hidden">追踪：</span>{traceId}</code>
    <CopyTextButton text={traceId} label="复制追踪号" />
  </details>;
}

export function SourceGuidance({ kind, label, detail, traceId, retryable, currentRightsState, releaseDisabled, onRelease, onUseConditions,
  onChooseFile, onRefresh, canGovern, audienceKind, currentVersionNotice, currentRetentionState, onReimport }: {
  kind: SourceGuidanceKind; label: string; detail: string; traceId?: string; retryable?: boolean; currentRightsState: unknown; releaseDisabled: boolean;
  onRelease: () => void; onUseConditions: () => void; onChooseFile: () => void; onRefresh: () => void;
  currentVersionNotice?: string; onReimport?: () => void;
  currentRetentionState?: CatalogItem<'source'>['content_retention_state'];
  canGovern: boolean; audienceKind: CatalogItem<'space'>['audience_kind'];
}) {
  const administrator = audienceKind === 'platform_public' ? '平台管理员' : '组织管理员';
  const showIssue = kind === 'blocked' || kind === 'unknown' || (kind === 'unavailable' && !retryable);
  const releaseLabel = sourceReleaseLabel(kind, currentRightsState, currentRetentionState);
  const releaseAction = canGovern && releaseLabel
    ? <button className="control control--primary" disabled={releaseDisabled} onClick={onRelease}>{releaseLabel}</button> : null;
  let action: ReactNode = null;
  let steps: ReactNode = null;
  if (kind === 'unpublished') {
    steps = <ol className="source-guidance-steps">
      <li>当前资料的使用条件已确认。</li>
      <li>{audienceKind === 'organization_private' && '符合自动发布规则的新资料会在后台继续。'}需要人工发布时，管理员在发布工作区核对范围、使用条件和冲突。</li>
      <li>后台构建并核验候选。空间要求二次确认时，管理员在同一工作区确认启用。</li>
      <li>发布成功后资料状态自动更新；存在可用的已收录版本时，可用于对话。</li>
    </ol>;
    action = canGovern ? releaseAction
      : <p>{audienceKind === 'platform_public' ? '请由平台管理员完成空间发布。' : '可稍后回来查看启用结果。需要人工处理时，请联系组织管理员。'}</p>;
  } else if (kind === 'pending') {
    action = canGovern ? <>
      {releaseAction}
      <button className="control" onClick={onUseConditions}>调整本资料使用说明</button>
    </> : <p>{audienceKind === 'organization_private'
      ? '符合上传时空间规则的新资料自动进入发布。其他资料请联系组织管理员核对使用条件。'
      : '请由平台管理员核对使用条件并发布。'}</p>;
  } else if (kind === 'older') {
    action = <>
      <button className="control" onClick={onChooseFile}>使用活动旧版</button>
      {releaseAction}
      {canGovern && currentRightsState === 'pending_confirmation'
        && <button className="control" onClick={onUseConditions}>调整当前版使用说明</button>}
    </>;
  } else if (kind === 'current') {
    action = <button className="control control--primary" onClick={onChooseFile}>用于本条对话</button>;
  } else if (kind === 'unknown' || retryable) {
    action = <button className="control" disabled={releaseDisabled} onClick={onRefresh}>重新核对状态</button>;
  }
  return <section className={`management-card source-guidance source-guidance-${kind}`} aria-label="资料后续步骤">
    <div className="section-title"><h3>{label}</h3><span>当前版：{knowledgeState(String(currentRightsState))}</span></div>
    {showIssue && <p>{detail}</p>}
    {currentRightsState === 'expired' && (onReimport
      ? <div className="action-row"><button className="control" disabled={releaseDisabled} onClick={onReimport}>重新导入</button>
        {currentRetentionState !== 'deleted' && <button className="control" onClick={onRefresh}>核对清退状态</button>}</div>
      : <p>请联系{administrator}核对有效权利与来源状态，重新导入并发布。</p>)}
    <details name="document-help"><summary>版本状态与后续步骤说明</summary>
      {!showIssue && <p>{detail}</p>}
      <SourceTrace traceId={traceId} />
      {currentVersionNotice && <p>{currentVersionNotice}</p>}
    {steps}
    {(kind === 'unpublished' || kind === 'older') && <p className="field-help">诊断构建和开发评测独立于正式发布，不改变当前用于问答的空间版本。</p>}
    </details>
    {action && <div className="action-row source-guidance-actions">{action}</div>}
  </section>;
}
