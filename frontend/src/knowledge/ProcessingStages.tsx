/** 读取一个操作的真实阶段与尝试历史，终态停止周期观察。 */
import type { KnowledgeClient } from '../api/knowledgeClient';
import type { ProcessingStages as ProcessingHistory } from '../api/client';
import { useState } from 'react';
import type { KnowledgeOperations } from './useKnowledgeOperations';
import { knowledgeState, operationTime as time, registeredLabel } from './knowledgeViews';
import { useKnowledgeResource } from './knowledgeResources';
import { processingDuration } from './processingDuration';

const stageNames: Record<string, string> = { identity_check: '核对资料身份', malware_scan: '文件安全检查',
  preview_readability: '核验预览可读', parse: '解析资料', content_scan: '内容检查', catalog_commit: '保存分析结果', computation: '构建索引',
  cleanup_and_verification: '清理与封存核验', writer_credential_revoke: '回收索引写入凭据',
  writer_credential_issue: '签发索引写入凭据', collection_delete: '清理向量索引',
  'kb-qdrant-control-once': '索引维护', 'kb-access-change-publish-once': '发布访问变更',
  'kb-release-evaluation-once': '问答质量检查' };

const targetNames: Record<string, string> = {
  source_cas: '原始文件', canonical_content: '规范化正文', evidence_content: '引用证据',
  postgres_relation: '数据库记录', postgres_wal: '数据库日志', identifier_alias: '标识别名',
  cache: '缓存', grounded_answer: '带引用的回答', qdrant_collection: '向量索引',
  publication_cas: '发布中的内容对象', build_workspace: '构建工作目录', writer_credential: '索引写入凭据',
  snapshot_staging: '快照暂存文件', task_workspace: '任务工作目录', backup_snapshot: '备份快照', content_log: '内容日志',
};

function CleanupSummary({ groups }: { groups: ProcessingHistory['cleanup'] }) {
  const total = groups.reduce((n, g) => n + g.pending + g.running + g.succeeded + g.failed + g.result_unknown, 0);
  const done = groups.reduce((n, g) => n + g.succeeded, 0);
  return <section className="cleanup-summary" aria-label="清理进度">
    <strong>清理汇总 · 已完成 {done} / {total} 项</strong>
    <progress aria-label="已完成清理项" max={total} value={done} />
    <ul>{groups.map(g => <li key={g.target_kind}><strong>{registeredLabel(targetNames, g.target_kind) ?? g.target_kind}</strong>
      <span>{[[g.pending, '等待领取'], [g.running, '处理中'], [g.succeeded, '已完成'], [g.failed, '失败'],
        [g.result_unknown, '待对账']].filter(([n]) => Boolean(n)).map(([n, label]) => `${label} ${n}`).join(' · ')}</span>
    </li>)}</ul>
  </section>;
}

function StageRow({ stage, observedAt }: { stage: ProcessingHistory['items'][number]; observedAt: string }) {
  const code = stage.target_kind || stage.stage;
  const name = registeredLabel(stage.target_kind ? targetNames : stageNames, code) ?? code;
  const elapsed = processingDuration(stage.started_at, stage.completed_at ?? (stage.state === 'running' ? observedAt : null));
  const wait = processingDuration(stage.queued_at, stage.started_at ?? (stage.state === 'pending' ? observedAt : null));
  return <li><strong>{name}</strong><span>{stage.next_attempt_at && stage.state === 'failed' ? '失败，等待重试' : knowledgeState(stage.state)}</span>
    {(wait || elapsed) && <small>{wait && <span>排队 {wait}</span>}{elapsed && <span>执行 {elapsed}</span>}</small>}
    {stage.next_attempt_at && stage.state === 'failed' && <small>计划重试 {time(stage.next_attempt_at)}</small>}
    <details><summary>阶段时间与记录</summary>
      {stage.queued_at && <small>入队 {time(stage.queued_at)}</small>}
      {stage.started_at && <small>开始 {time(stage.started_at)}</small>}
      {stage.completed_at && <small>结束 {time(stage.completed_at)}</small>}
      <p>{stage.stage} · 已尝试 {stage.attempt_count} 次</p>
      <p className="reference">记录 {stage.stage_ref}</p>
      {stage.attempt_ref && <p className="reference">尝试 {stage.attempt_ref}</p>}
      {stage.heartbeat_at && <p>最近心跳 {time(stage.heartbeat_at)}</p>}
      {stage.failure_code && <code>{stage.failure_code}</code>}</details>
  </li>;
}

export function ProcessingStages({ client, observer, spaceRef, operationRef, active }: {
  client: Pick<KnowledgeClient, 'processingStages'>; observer: KnowledgeOperations;
  spaceRef: string; operationRef: string; active: boolean;
}) {
  const [after, setAfter] = useState<string>();
  const stages = useKnowledgeResource(observer, `${spaceRef}:stages:${operationRef}:${after ?? ''}`,
    signal => client.processingStages(operationRef, after, signal), () => active);
  const page = stages.data;
  const rows = (items: ProcessingHistory['items']) => <ol>{items.map(stage =>
    <StageRow key={stage.stage_ref} stage={stage} observedAt={page!.observed_at} />)}</ol>;
  const navigation = <>{after && <button className="control" onClick={() => setAfter(undefined)}>最新阶段</button>}
    {page?.next_after_ref && <button className="control" onClick={() => setAfter(page.next_after_ref!)}>更早阶段</button>}</>;
  return <div className="processing-stages">
    {stages.error && <p role="alert">{stages.error} {stages.confirmedAt && `上次确认：${time(new Date(stages.confirmedAt).toISOString())}`}</p>}
    {page && <>{page.cleanup.length > 0 && <CleanupSummary groups={page.cleanup} />}
      {rows(page.items.filter(s => !s.target_kind))}
      {page.cleanup.length ? <details><summary>逐项记录</summary>
        {rows(page.items.filter(s => s.target_kind))}{navigation}</details> : navigation}</>}
  </div>;
}
