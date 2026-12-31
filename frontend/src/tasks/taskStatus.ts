/** 状态枚举表达生命周期；安全原因区分待答、恢复与技术暂停，未登记原因使用统一提示。 */
import { BusinessWorkbenchApiError, type TaskHistory, type TaskProgress, type TaskRound, type TaskSummary } from '../api/client';

export const taskIsActive = (state: TaskSummary['state']) => ['queued', 'running', 'waiting_input'].includes(state);
export const taskNeedsPolling = (state: TaskSummary['state']) => state === 'queued' || state === 'running';
export const taskError = (reason: unknown) => reason instanceof BusinessWorkbenchApiError
  ? `${reason.message}${reason.traceId ? `（追踪：${reason.traceId}）` : ''}` : '请求未完成，请刷新核对当前任务。';

const stateNames: Record<TaskSummary['state'], string> = {
  queued: '等待执行', running: '正在执行', waiting_input: '执行已暂停', completed: '已完成',
  cancelled: '已取消', revoked: '授权已撤销', failed: '执行失败'
};
const reasonNames: Record<string, string> = {
  user_input: '等待补充信息',
  web_review_required: '等待处理网页检索授权',
  evidence_incomplete: '资料不足，尚有内容未核实',
  visual_incomplete: '图像信息未能完整核实',
  round_amended: '已收到补充，原任务进入下一轮',
  transient_recovery: '依赖暂时不可用，正在自动恢复',
  authorization_timeout: '资料权限核验超时',
  reauthorization_unavailable: '资料权限核验暂不可用',
  knowledge_resource_saturated: '知识查询繁忙，请稍后继续',
  knowledge_query_timeout: '本次知识读取超时，可稍后继续',
  knowledge_read_unavailable: '知识读取服务暂不可用',
  knowledge_integrity_failed: '知识资料一致性核验未通过，请检查资料状态',
  authorization_revoked: '资料授权已撤销',
  deadline_exhausted: '本轮处理时间已用完',
  model_calls_exhausted: '本轮模型调用额度已用完',
  tool_calls_exhausted: '本轮工具调用额度已用完',
  delegations_exhausted: '本轮协作额度已用完',
  active_children_exhausted: '本轮同时执行的子任务已达上限',
  model_not_dispatched: '模型调用未能派发',
  model_result_unknown: '模型调用结果尚未确认',
  model_response_invalid: '模型回复未形成有效结果',
  tool_result_unknown: '工具调用结果尚未确认',
  result_unknown: '调用结果尚未确认',
  model_input_too_large: '本轮上下文超出容量',
  model_configuration_unavailable: '原任务模型配置不可用，请检查实例服务绑定',
  runtime_blocked: '执行遇到阻碍',
  repeated_invalid_output: '回答核验未通过，自动修正未成功',
  repeated_invalid_tool_arguments: '工具参数重复无效，已暂停该轮调用',
  repeated_tool_unavailable: '重复调用仍未取得可用结果，请确认依赖恢复后再继续',
  knowledge_version_unavailable: '知识空间没有已启用版本，请联系管理员发布启用后再继续',
  waiting_for_uploads: '问题已保存。指定文件启用后，回答会自动出现在这里。',
  waiting_for_manual_publication: '指定文件需由管理员在文件库发布。启用后，这个问题会自动继续。',
  upload_superseded: '指定文件版本已被替代',
  upload_import_failed: '指定文件导入失败',
  upload_access_revoked: '当前已无权使用指定资料',
  user_cancelled: '已由用户结束',
  task_superseded: '已被后续问题取代',
  task_foreground_unresolved: '历史任务的受理顺序尚待核对，请在对话中选择目标',
  execution_failed: '执行失败'
};

export const taskReason = (reason?: string | null) => reason ? reasonNames[reason] ?? '执行遇到阻碍' : '';
export const waitingForUpload = (task?: Pick<TaskSummary, 'state' | 'reason_code'> | null) =>
  task?.state === 'queued' && (task.reason_code === 'waiting_for_uploads' || task.reason_code === 'waiting_for_manual_publication');
type StatusTask = Pick<TaskSummary, 'state' | 'reason_code'> & Pick<Partial<TaskSummary>, 'control_decision'>;
export const hasPartialResult = (task: StatusTask) =>
  (task.state === 'waiting_input' || task.state === 'failed')
  && (task.reason_code === 'evidence_incomplete' || task.reason_code === 'visual_incomplete');

export function taskStatusParts(task: StatusTask): { label: string; reason?: string } {
  if (waitingForUpload(task) || task.reason_code === 'round_amended') return { label: taskReason(task.reason_code) };
  if (task.state === 'cancelled') {
    const reason = task.control_decision?.kind ?? task.reason_code;
    if (reason === 'task_superseded' || reason === 'user_cancelled') return { label: taskReason(reason) };
  }
  if (hasPartialResult(task)) return { label: '交付未完成', reason: taskReason(task.reason_code) };
  if (task.state === 'waiting_input') {
    return task.reason_code === 'user_input' ? { label: reasonNames.user_input }
      : { label: stateNames.waiting_input, reason: taskReason(task.reason_code) };
  }
  if ((task.state === 'queued' || task.state === 'running') && task.reason_code === 'transient_recovery') {
    return { label: reasonNames.transient_recovery };
  }
  if (task.state === 'failed' && task.reason_code !== 'execution_failed') {
    return { label: stateNames.failed, reason: taskReason(task.reason_code) };
  }
  return { label: stateNames[task.state] };
}

export function taskStatus(task: StatusTask): string {
  const { label, reason } = taskStatusParts(task);
  return reason ? `${label}：${reason}` : label;
}

/** 当前轮依安全进度，历史轮依授权快照或本轮目录；任务撤销覆盖所有轮。 */
export function selectedRoundStatus(progress: TaskProgress | null, selected: number | undefined,
  snapshot: TaskRound | null, history: TaskHistory | null) {
  if (!progress) return null;
  const number = selected ?? progress.round_number;
  if (progress.state === 'revoked') return { ...progress, round_number: number };
  if (number === progress.round_number) return progress;
  if (snapshot?.task_ref === progress.task_ref && snapshot.round_number === number) return snapshot;
  return history?.task_ref === progress.task_ref
    ? history.items.find(item => item.round_number === number) ?? null : null;
}
