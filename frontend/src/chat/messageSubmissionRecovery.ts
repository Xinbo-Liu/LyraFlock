/** 当前标签页仅保存未知 Chat 交接的账户、会话和幂等身份，不保存正文或服务端内容。 */
import { workbenchInputLimits } from '../api/contract.generated';
import type { MessageInteraction, MessageKnowledge, MessageMcp } from '../api/client';

export type MessageSubmissionRecovery = {
  account: string;
  conversationId: string;
  key: string;
  knowledge: MessageKnowledge;
  interaction: Exclude<MessageInteraction, { kind: 'answer_task' }>;
  mcp?: MessageMcp;
};

const STORAGE_PREFIX = 'lyraflock-workbench-message-submission-recovery:v1:';

function storageKey(account: string): string {
  return `${STORAGE_PREFIX}${encodeURIComponent(account)}`;
}

function nonEmptyString(value: unknown): value is string {
  return typeof value === 'string' && value.length > 0 && value.length <= 512;
}

function parseInteraction(value: unknown): MessageSubmissionRecovery['interaction'] | null {
  if (typeof value !== 'object' || value === null) return null;
  const record = value as Record<string, unknown>;
  if (record.kind === 'amend_task') {
    return nonEmptyString(record.task_ref) && typeof record.round_number === 'number'
      && Number.isSafeInteger(record.round_number) && record.round_number > 0
      ? { kind: 'amend_task', task_ref: record.task_ref, round_number: record.round_number } : null;
  }
  if (record.kind !== 'new_task') return null;
  for (const key of ['expected_control_version', 'selected_task_ref', 'origin_task_ref'] as const) {
    if (record[key] != null && !nonEmptyString(record[key])) return null;
  }
  if (typeof record.expected_control_version === 'string' && record.expected_control_version.length > 64) return null;
  return { kind: 'new_task',
    ...(record.expected_control_version !== undefined ? { expected_control_version: record.expected_control_version as string | null } : {}),
    ...(record.selected_task_ref !== undefined ? { selected_task_ref: record.selected_task_ref as string | null } : {}),
    ...(record.origin_task_ref !== undefined ? { origin_task_ref: record.origin_task_ref as string | null } : {}) };
}

function parseKnowledge(value: unknown): MessageKnowledge | null {
  if (typeof value !== 'object' || value === null) return null;
  const knowledge = value as Record<string, unknown>;
  if (knowledge.mode !== 'auto' && knowledge.mode !== 'required' && knowledge.mode !== 'disabled') return null;
  if (knowledge.space_ref !== undefined && knowledge.space_ref !== null && !nonEmptyString(knowledge.space_ref)) return null;
  if (knowledge.source_refs !== undefined && (!Array.isArray(knowledge.source_refs)
    || knowledge.source_refs.length > workbenchInputLimits.selectedSources || !knowledge.source_refs.every(nonEmptyString))) return null;
  if (knowledge.mode === 'disabled' && (knowledge.space_ref || knowledge.source_refs?.length)) return null;
  return { mode: knowledge.mode,
    ...(knowledge.space_ref !== undefined ? { space_ref: knowledge.space_ref as string | null } : {}),
    ...(knowledge.source_refs !== undefined ? { source_refs: [...knowledge.source_refs] as string[] } : {}) };
}

function parseRecovery(value: unknown, account: string): MessageSubmissionRecovery | null {
  if (typeof value !== 'object' || value === null) return null;
  const record = value as Record<string, unknown>;
  if (record.schema_version !== 1 || record.account !== account || !nonEmptyString(record.conversation_id)
    || !/^idem_business_workbench_[0-9a-f]{32}$/u.test(String(record.idempotency_key))) return null;
  const knowledge = parseKnowledge(record.knowledge);
  const interaction = parseInteraction(record.interaction);
  if (!knowledge || !interaction) return null;
  let mcp: MessageMcp | undefined;
  if (record.mcp !== undefined) {
    if (typeof record.mcp !== 'object' || record.mcp === null) return null;
    const ids = (record.mcp as Record<string, unknown>).plugin_ids;
    if (!Array.isArray(ids) || ids.length > 256 || !ids.every(nonEmptyString) || new Set(ids).size !== ids.length) return null;
    mcp = { plugin_ids: [...ids].sort() };
  }
  return { account, conversationId: record.conversation_id, key: String(record.idempotency_key), knowledge, interaction, mcp };
}

export function readMessageSubmissionRecovery(account: string | null): MessageSubmissionRecovery | null {
  if (!account) return null;
  try {
    const value = sessionStorage.getItem(storageKey(account));
    return value === null ? null : parseRecovery(JSON.parse(value) as unknown, account);
  } catch { return null; }
}

export function saveMessageSubmissionRecovery(account: string | null, recovery: MessageSubmissionRecovery): boolean {
  if (!account || account !== recovery.account) return false;
  try {
    sessionStorage.setItem(storageKey(account), JSON.stringify({ schema_version: 1,
      account, conversation_id: recovery.conversationId, idempotency_key: recovery.key,
      knowledge: recovery.knowledge, interaction: recovery.interaction, mcp: recovery.mcp }));
    return true;
  } catch { return false; }
}

export function clearMessageSubmissionRecovery(account: string | null): void {
  if (!account) return;
  try { sessionStorage.removeItem(storageKey(account)); }
  catch { /* 读取仍只核对账户分区与原幂等身份，不会因此自动重发。 */ }
}
