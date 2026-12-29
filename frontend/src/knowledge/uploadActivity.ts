/** 上传身份、传输事实与操作观察的展示投影；业务成功和网络新鲜度互不替代。 */
import type { CatalogItem, UploadDetails, UploadQuestionOptions, UploadRequest, UploadTransferProgress, UploadView } from '../api/client';
import type { OperationObservation } from './useKnowledgeOperations';
import { importFailureGuidance, importResourceWait, importRetryNotice, knowledgeState } from './knowledgeViews';

export type UploadScope = Pick<CatalogItem<'space'>,
  'space_ref' | 'access_revision' | 'audience_kind' | 'organization_context_ref' | 'usage_rule'>;
export type UploadConversation = { id?: string; options?: UploadQuestionOptions;
  onSaved: (conversationId: string, question: string, submittedFiles: readonly File[]) => void };
export type UploadDraft = { sequence: number; scope: UploadScope; source: CatalogItem<'source'> | null;
  activityRef?: string; replacementFor?: string; files: File[]; rightsInputs?: Record<string, string>;
  conversation?: UploadConversation; question?: string; questionTarget?: 'one' | 'all'; error: string };
export type UploadActivity = {
  operationRef: string; spaceRef: string; batchRef?: string; uploadRef?: string; attempts: string[];
  request?: UploadRequest; upload?: UploadView | UploadDetails; scope?: UploadScope; file?: File;
  transfer: 'preparing' | 'sending' | 'confirming' | 'received' | 'interrupted';
  progress?: UploadTransferProgress; busy: boolean; error: string; stale: boolean; denied: boolean;
  lastConfirmedAt?: number; nextCheckAt?: number; failures: number; expired?: boolean;
  reconfirmRevision?: string; resultError?: string;
  retrySubmission?: 'checking' | 'resend'; inputRejected?: boolean;
  notifiedOperation?: string;
  restored?: boolean; savedSourceRef?: string; savedVersionRef?: string; previewObservedAt?: string;
};
export type UploadAction = 'check' | 'resend' | 'submit' | 'confirm' | 'retry' | 'replace';

export function hasUploadByteReceipt(upload?: UploadView): boolean {
  return Boolean(upload?.content_digest && upload.state !== 'awaiting_content' && upload.state !== 'receiving');
}

function originalAnalysisFailure(activity: UploadActivity): string | undefined {
  if (activity.retrySubmission || activity.attempts.at(-1) !== activity.operationRef) return;
  return activity.upload?.state === 'accepted' ? activity.upload.failure_code ?? undefined : undefined;
}

/** 只允许移除已确认终态或失权提示，未知结果和进行中任务继续保留恢复身份。 */
export function canDismissUpload(activity: UploadActivity, observed: OperationObservation): boolean {
  if (activity.busy || observed.checking || activity.retrySubmission) return false;
  if (activity.denied || observed.denied || observed.unavailable || activity.inputRejected) return true;
  if (activity.stale || observed.error) return false;
  if (observed.operation) return !observed.operation.progress.needs_refresh
    && ['succeeded', 'failed_terminal', 'failed_retryable', 'cancelled'].includes(observed.operation.state);
  return Boolean(activity.expired);
}

const analysisStages: Record<string, string> = {
  queued: '等待分析', running: '正在分析文档', cleaning: '正在完成处理', finalizing: '正在核验分析结果',
  waiting_receipt: '正在确认处理结果', result_unknown: '正在确认处理结果', completed: '分析完成',
  waiting_maintenance: '等待维护后继续处理', waiting_review: '等待人工处理', waiting_adoption: '等待人工处理',
  blocked: '需要处理阻断原因',
};
const queuedDetail = '文件已接收，后台将在处理槽和运行资源可用时开始分析。';
export function uploadActivityView(activity: UploadActivity, observed: OperationObservation) {
  const operation = observed.operation;
  const action = (kind: UploadAction, label: string) => ({ kind, label });
  const result = { title: '正在恢复上传记录', detail: '', tone: 'working',
    percent: undefined as number | undefined, action: undefined as ReturnType<typeof action> | undefined };
  if (observed.unavailable) return { ...result, title: '暂时无法核对处理记录', tone: 'blocked',
    detail: '可重新核对原上传及其处理记录。', action: action('check', '重新核对') };
  if (activity.denied || observed.denied) return { ...result, title: '当前无法查看这次上传', tone: 'blocked',
    detail: '请核对当前账户及空间权限。', action: action('check', '重新核对') };
  if (activity.savedVersionRef) return activity.previewObservedAt
    ? { ...result, title: '可预览', tone: 'ready' }
    : { ...result, title: '资料已保存，待核对预览', tone: 'ready',
      detail: activity.resultError ?? '', action: action('check', '核对预览') };
  if (activity.busy && activity.transfer === 'sending') {
    const progress = activity.progress;
    return { ...result, title: '正在上传文件',
      percent: progress?.totalBytes ? Math.min(100, Math.floor(progress.loadedBytes / progress.totalBytes * 100)) : undefined };
  }
  if (activity.busy) return { ...result,
    title: activity.transfer === 'preparing' ? '正在准备上传' : '文件已发送，正在确认接收' };
  if (activity.retrySubmission) return { ...result, title: '正在核对本次重新分析', tone: 'waiting',
    detail: '保留原重试身份，避免重复创建分析。', action: activity.retrySubmission === 'resend'
      ? action('retry', '继续提交分析') : action('check', '查询本次任务') };
  if (activity.inputRejected) return { ...result, title: '资料信息未被接受', tone: 'blocked',
    detail: activity.error, action: action('replace', '修正后重新上传') };
  if (activity.stale || observed.error) return { ...result, title: '暂时无法更新进度', tone: 'waiting',
    detail: operation ? `上次确认：${analysisStages[operation.progress.phase] ?? knowledgeState(operation.state)}。恢复连接后继续核对。`
      : '正在核对原上传，无需重复创建分析。',
    action: action('check', '立即查询') };
  if (operation) {
    if (operation.progress.retry_successor && operation.progress.phase === 'completed') return { ...result,
      title: importRetryNotice(operation.progress)!,
      tone: operation.progress.retry_successor.state === 'succeeded' ? 'ready' : 'waiting',
      detail: '本次失败记录已保留，当前处理结果请查看后续重试。' };
    if (operation.state === 'succeeded' && operation.progress.phase === 'completed') return { ...result,
      title: '分析完成，资料已保存', tone: 'ready',
      detail: activity.resultError ?? '正在同步可查看的资料。', action: action('check', '同步资料') };
    if (operation.state === 'failed_terminal') return { ...result, title: '本次文件分析已终止', tone: 'blocked',
      detail: importFailureGuidance(operation.failure_code ?? '', operation.state), action: action('replace', '选择修正后的文件') };
    const wait = importResourceWait(operation.progress);
    if (wait) return { ...result, title: wait.title, detail: wait.detail, tone: 'waiting' };
    if (operation.progress.next_action === 'retry') return { ...result, title: '分析暂时中断，可以重试', tone: 'waiting',
      detail: importFailureGuidance(operation.failure_code ?? '', operation.state), action: action('retry', '重新分析') };
    if (operation.state === 'result_unknown' || operation.progress.phase === 'result_unknown') return { ...result,
      title: '正在确认处理结果', action: action('check', '查询本次任务') };
    return { ...result, title: analysisStages[operation.progress.phase] ?? '处理状态待确认',
      detail: operation.progress.phase === 'queued' ? queuedDetail
        : operation.progress.next_attempt_at ? '系统已安排后续处理时间，可在详情中查看。' : '',
      action: operation.progress.needs_refresh ? undefined : action('check', '重新核对') };
  }
  if (activity.expired) return { ...result, title: '上传暂存已过期', tone: 'waiting',
    detail: '请重新选择文件发起上传。', action: action('replace', '重新选择文件') };
  if (activity.reconfirmRevision) return { ...result, title: '空间使用条件已更新', tone: 'waiting',
    detail: '查看并确认当前空间修订后，继续交接原文件。', action: action('confirm', '查看并确认') };
  const failure = originalAnalysisFailure(activity);
  if (failure) return { ...result, title: '本次分析失败，需处理', tone: 'blocked',
    detail: failure, action: action('check', '查看处理详情') };
  if (activity.upload?.state === 'accepted') return { ...result, title: '已提交，正在读取分析进度' };
  if (activity.upload?.state === 'queued') return { ...result, title: '后台排队中', tone: 'waiting',
    detail: queuedDetail };
  if (activity.upload?.state === 'ready_to_accept') return { ...result, title: '文件已保存，等待提交分析',
    detail: activity.upload.failure_code === 'upload_content_already_exists'
      ? '可用已接收的文件继续提交分析。' : activity.upload.failure_code ?? '', action: action('submit', '继续分析') };
  if (activity.upload?.state === 'receiving') return { ...result, title: '正在确认文件接收状态',
    action: action('check', '立即查询') };
  if (activity.transfer === 'interrupted') return { ...result, title: activity.file ? '上传中断，可继续原上传' : '请选择原文件继续上传',
    tone: 'waiting', action: action('resend', activity.file ? '重新上传原文件' : '选择原文件') };
  if (activity.file && activity.transfer === 'preparing') return { ...result, title: '等待传输' };
  return { ...result, title: activity.error ? '上传尚未完成' : result.title, action: action('check', '核对原上传') };
}
