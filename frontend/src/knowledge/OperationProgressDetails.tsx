/** 单项操作的统一进展与结果视图；所有入口共用真实阶段、尝试历史及按需诊断。 */
import type { KnowledgeClient } from '../api/knowledgeClient';
import { useState } from 'react';
import type { KnowledgeOperation } from '../api/client';
import { EvaluationReview } from '../evaluation/EvaluationReview';
import { EvaluationPreparationResult } from '../evaluation/EvaluationDefinitions';
import { importResourceWait, importFailureGuidance, importRetryNotice, knowledgeState, operationTime as time } from './knowledgeViews';
import { useKnowledgeResource } from './knowledgeResources';
import type { KnowledgeOperations } from './useKnowledgeOperations';
import { ProcessingStages } from './ProcessingStages';

export type ImportRetryAction = { label: string; disabled: boolean; run: (reference: string) => void };

function OperationActions({ operation, retry, onOpenOperation }: {
  operation: KnowledgeOperation; retry?: ImportRetryAction; onOpenOperation: (reference: string) => void;
}) {
  const wait = importResourceWait(operation.progress);
  return <section aria-label="处理结果">
    <dl className="event-times">
      <div><dt>受理</dt><dd><time dateTime={operation.accepted_at}>{time(operation.accepted_at)}</time></dd></div>
      {operation.completed_at && <div><dt>结束</dt><dd><time dateTime={operation.completed_at}>{time(operation.completed_at)}</time></dd></div>}
    </dl>
    {operation.progress.retry_successor && <p>{importRetryNotice(operation.progress)}。原失败原因与处理阶段保留。
      <button className="control" onClick={() => onOpenOperation(operation.progress.retry_successor!.operation_ref)}>查看后续重试</button></p>}
    {wait ? <p className="processing-wait"><strong>{wait.title}</strong>{wait.detail}</p>
      : operation.progress.phase === 'queued' && <p>已排队，等待后台领取。</p>}
    {operation.import_diagnostics?.map((item, index) => <div className="notice" key={index}>
      <strong>{({ unsupported_format: '格式不支持', damaged_structure: '结构损坏', forbidden_capability: '禁止能力',
        resource_limit: '资源超限', execution_failure: '执行故障' })[item.category]}
        {' · '}{item.stage === 'classifying' ? '格式分类' : '内容解析'} · {item.file}</strong>
      {item.part && <p>部件位置：{item.part}</p>}
      <p>对象：{item.object_type === 'embedded_workbook' ? '嵌入工作簿' : item.object_type} · {item.reason}</p><p>{item.advice}</p>
    </div>)}
    {operation.failure_code && operation.command_type === 'import_package.accept.v1' && !operation.import_diagnostics?.length
      && <p>{importFailureGuidance(operation.failure_code, operation.state)}</p>}
    {operation.progress.next_attempt_at && <p>预定处理时间：{time(operation.progress.next_attempt_at)}</p>}
    {retry && operation.command_type === 'import_package.accept.v1' && operation.progress.next_action === 'retry'
      && <button className="control" disabled={retry.disabled}
        onClick={() => retry.run(operation.operation_ref)}>{retry.label}</button>}
  </section>;
}

function TechnicalDetails({ client, observer, spaceRef, operation, disabled, onOpenLogs }: {
  client: KnowledgeClient; observer: KnowledgeOperations; spaceRef: string; operation: KnowledgeOperation;
  disabled: boolean; onOpenLogs?: (reference: string) => void;
}) {
  const { operation_ref: reference, command_type: command, failure_code: failureCode } = operation;
  const [requested, setRequested] = useState(false);
  const [error, setError] = useState('');
  const diagnostics = useKnowledgeResource(observer, `${spaceRef}:diagnostics:${reference}`,
    signal => client.knowledgeOperationDiagnostics(reference, signal), () => false, requested);
  return <details className="processing-technical"><summary>操作技术详情</summary>
    <dl>
      <dt>操作引用：</dt><dd className="reference">{reference}</dd>
      <dt>命令：</dt><dd className="reference">{command}</dd>
      {failureCode && <><dt>失败代码：</dt><dd><code>{failureCode}</code></dd></>}
    </dl>
    <button className="control" onClick={() => { setRequested(true); if (requested) void diagnostics.refresh(); }}>读取执行诊断</button>
    {diagnostics.error && <p role="alert">{diagnostics.error}</p>}
    {diagnostics.data?.map((item, index) => <p key={index}>{item.task_type ?? '操作执行单元'}：{knowledgeState(item.state)}</p>)}
    {operation.progress.needs_refresh && operation.progress.phase !== 'completed'
      && !importResourceWait(operation.progress) && diagnostics.data?.some(item => item.can_resume) && <button className="control" disabled={disabled} onClick={() => {
      setError(''); void observer.resume(reference).then(() => diagnostics.refresh()).catch(() => setError('无法接续，请重新读取诊断。'));
    }}>接续原操作</button>}
    {error && <p role="alert">{error}</p>}
    {onOpenLogs && <button className="control" onClick={() => onOpenLogs(reference)}>查看关联运行日志</button>}
  </details>;
}

export function OperationProgressDetails({ client, observer, operation, spaceRef, canGovern = false, disabled = false,
  onOpenLogs, onOpenOperation, retry }: {
  client: KnowledgeClient; observer: KnowledgeOperations; operation: KnowledgeOperation; spaceRef: string;
  canGovern?: boolean; disabled?: boolean; onOpenLogs?: (reference: string) => void;
  onOpenOperation: (reference: string) => void;
  retry?: ImportRetryAction;
}) {
  return <section aria-label="操作进展">
    <OperationActions operation={operation} retry={retry} onOpenOperation={onOpenOperation} />
    {operation.build_computation && <details><summary>计算统计</summary><p>向量计算：已复用 {operation.build_computation.reused} 项，
      已重新计算 {operation.build_computation.recomputed} 项。</p></details>}
    {operation.progress.phase === 'finalizing' && <p>正在核验版本完整性与权限，核验通过后才形成可启用候选。</p>}
    <ProcessingStages key={operation.operation_ref} client={client} observer={observer} spaceRef={spaceRef}
      operationRef={operation.operation_ref} active={operation.progress.needs_refresh
        && operation.progress.phase !== 'queued' && operation.progress.phase !== 'completed'} />
    {operation.development_evaluation && <p>问答质量检查：{operation.development_evaluation.result_kind === 'completed'
      ? operation.development_evaluation.decision === 'accept' ? '达到本次检查标准' : '未达到本次检查标准'
      : operation.development_evaluation.result_kind === 'canceled' ? '已取消' : '执行失败'}。此结果不改变空间活动版本。</p>}
    {operation.command_type === 'evaluation_dataset.prepare.v1' && <EvaluationPreparationResult
      client={client} spaceRef={spaceRef} operation={operation} />}
    {operation.progress.evaluation_run_ref && <EvaluationReview client={client} spaceRef={spaceRef}
      runRef={operation.progress.evaluation_run_ref} canGovern={canGovern} onChange={() => {
        void observer.read(operation.operation_ref, spaceRef).catch(() => {});
      }} />}
    <TechnicalDetails disabled={disabled} client={client} observer={observer} spaceRef={spaceRef} operation={operation} onOpenLogs={onOpenLogs} />
  </section>;
}
