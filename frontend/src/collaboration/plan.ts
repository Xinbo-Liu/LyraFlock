/** 将前端协作草稿转换成有界的请求，保存用户明确勾选的材料和依赖。 */
import { firstAttachmentIssue } from '../api/attachmentFiles';
import type { AgentCard, BusinessWorkbenchApiClient, CollaborationCreate, CollaborationNode, CollaborationStep,
  CollaborationView, MessageKnowledge, MessageMcp, ModelProfileSelection, TaskSummary } from '../api/client';
import type { StagedFile } from '../chat/ChatAttachments';
import { choiceFor } from '../agents/useAgentWorkspace';

export type DraftStep = CollaborationStep & { fileKeys?: string[] };
export type Resources = {
  knowledge?: MessageKnowledge; mcp?: MessageMcp; model?: ModelProfileSelection; files: StagedFile[];
};
export const groupLabels: Record<CollaborationView['state'], string> = {
  running: '执行中', waiting: '等你处理', stopping: '正在停止', completed: '已完成', partial: '部分交付', cancelled: '已停止'
};
export const stepLabels: Record<NonNullable<CollaborationNode['state']>, string> = {
  pending: '等待前置', ready: '准备执行', running: '执行中', waiting: '等待补答', completed: '已完成',
  failed: '需要处理', cancelled: '已停止', blocked: '前置中断', skipped: '已跳过'
};

const explanations: Record<string, string> = {
  queued: '已受理，等待执行资源。', capacity: '任务容量已满，空出名额后自动继续。',
  retrying_admission: '服务暂时不可用，正在核对原提交。', user_input: '请到对话里回答这一步的追问。',
  user_cancelled: '已停止。可重试，或确认缩小交付范围。', confirmed_partial: '你已确认缺少此项时继续。',
  dependency_blocked: '请先处理未完成的前置步骤。', authorization_revoked: '当前已无权使用相关资料或智能体，请核对并调整。',
  evidence_incomplete: '依据不足，当前结果仅供核对，不能下载或用作后续输入。请先补齐缺失的资料或步骤。',
  membership_revoked: '账号或组织权限发生变化，已暂停派发。', grant_expired: '原委托已到期，请核对计划后重新发起。',
  dependency_unavailable: '暂时无法核对服务状态，请检查可用性和原任务进度。',
  collaboration_input_changed: '前置结果有更新，请调整引用。', collaboration_input_unavailable: '前置结果超出本步可用范围或权限已变化。',
  collaboration_input_too_large: '合并内容过长，请减少输入或分步整理。', agent_version_changed: '智能体已有更新，请确认新版。',
  agent_knowledge_denied: '本步无法使用所选资料，请调整资料范围或更换参与者。',
  agent_unavailable: '智能体已不可用，请重新选择。', operation_checked: '已核实原调用结果，尚未重新执行。',
  model_configuration_unavailable: '原模型配置已变化，请检查模型档位。', upload_import_failed: '原文件无法处理，请更换原件。',
  deadline_exhausted: '本轮时间已用完，请缩小任务范围。', model_calls_exhausted: '本轮模型调用次数已用完。',
  model_input_too_large: '内容超出模型可用范围，请精简资料。', model_response_invalid: '模型返回的内容未通过校验。',
  model_not_dispatched: '模型服务未接收请求，请核实服务状态后重试。', repeated_invalid_output: '多次尝试后仍未生成可用结果。'
};

export function explain(node: CollaborationNode) {
  if (!node.reason) return '';
  if (node.reason.endsWith('_unknown')) return '操作结果尚未确认。请先核对原服务记录，系统不会自动重复调用。';
  return explanations[node.reason] ?? (node.state === 'failed' ? '本步未能完成，请检查任务详情后选择处理方式。' : '');
}

export function operationId() {
  return 'coop_' + crypto.randomUUID().replaceAll('-', '');
}
export function newStep(steps: DraftStep[], card: AgentCard, goal = ''): DraftStep {
  let position = 1;
  while (steps.some(item => item.key === 'step_' + position)) position++;
  return { key: 'step_' + position, goal, agent: choiceFor(card), required: true, needs: [] };
}
export function validPlan(goal: string, steps: DraftStep[], agents: AgentCard[]) {
  if (!goal.trim()) return '请输入希望交付的成果。';
  if (!steps.length || steps.some(step => !step.goal.trim())) return '请为每一步填写任务。';
  const stale = steps.findIndex(step => !agents.some(a => a.agent_id === step.agent.agent_id && a.published_version === step.agent.version));
  if (stale !== -1) return `第 ${stale + 1} 步的智能体已更新或不可用，请重新选择。`;
  const known = new Set(steps.map(step => step.key));
  if (known.size !== steps.length || steps.some(step => step.needs?.some(key => !known.has(key))))
    return '存在重复或无效的步骤引用。';
  let done = new Set<string>();
  for (let i = 0; i < 4; i++) {
    done = new Set(steps.filter(step => !step.needs?.some(key => !done.has(key))).map(step => step.key));
  }
  if (done.size !== steps.length) return '存在循环依赖或执行链超过四层，请调整前置步骤。';
  const consumed = new Set(steps.flatMap(step => step.needs ?? []));
  if (!steps.some(step => step.required !== false && !consumed.has(step.key))) return '至少保留一项必须完成的最终成果。';
  return '';
}

export function version(task: TaskSummary) {
  return { task_ref: task.task_ref, round_number: task.round_number, revision: task.revision };
}

export function fileName(item: StagedFile) {
  return item.file ? item.file.name : item.filename;
}

function submissionStep(step: CollaborationStep, refs: Set<string>): CollaborationStep {
  return { ...step, goal: step.goal.trim(), attachment_refs: [...refs] };
}

/** 本地文件与预览原件可能指向同一份上传回执。仅在当前会话内合并。 */
export function attachmentRef(conversation: string, file: StagedFile, uploaded: Map<string, string>) {
  return file.uploaded?.conversationId === conversation ? file.uploaded.attachmentRef : uploaded.get(conversation + '/' + file.key);
}

/** 预览与提交按同一组实际附件比较。尚未上传的文件视为新增输入。 */
export function previewKey(goal: string, steps: DraftStep[], resolve?: (key: string) => string | undefined) {
  const ready = [];
  for (const { fileKeys, ...step } of steps) {
    const refs = new Set(step.attachment_refs);
    for (const key of fileKeys ?? []) {
      const ref = resolve?.(key);
      if (!ref) return undefined;
      refs.add(ref);
    }
    ready.push(submissionStep(step, refs));
  }
  return JSON.stringify([goal.trim(), ready]);
}

/** 本地文件只有显式分配给某一步才上传。一次操作内按文件键复用，原会话附件不能跨会话。 */
export async function prepareSteps(client: BusinessWorkbenchApiClient, conversation: string, drafts: DraftStep[],
  files: StagedFile[], uploaded: Map<string, string>, signal: AbortSignal): Promise<CollaborationCreate['steps']> {
  const result: CollaborationStep[] = [];
  for (const { fileKeys, ...step } of drafts) {
    const refs = new Set(step.attachment_refs);
    for (const key of fileKeys ?? []) {
      signal.throwIfAborted();
      const entry = files.find(file => file.key === key);
      if (!entry) throw new Error('已选择的附件不在当前草稿中，请重新选择。');
      let ref = attachmentRef(conversation, entry, uploaded);
      if (!ref) {
        const issue = await firstAttachmentIssue([entry]);
        if (issue || !entry.file) throw new Error(issue?.message || '请在原会话使用附件。');
        ref = await client.uploadAttachment(conversation, entry.file, key, signal);
        uploaded.set(conversation + '/' + key, ref);
      }
      refs.add(ref);
    }
    result.push(submissionStep(step, refs));
  }
  return result;
}
