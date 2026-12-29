/** 仅在当前标签页恢复未知补答的对账身份，不保存用户输入正文。 */
import type { AnswerTaskTarget } from './taskInputTarget';

export type TaskInputRecovery = {
  conversationId: string;
  key: string;
  interaction: AnswerTaskTarget;
};

const STORAGE_PREFIX = 'lyraflock-workbench-task-input-recovery:v1:';

function accountPrefix(account: string): string {
  return `${STORAGE_PREFIX}${encodeURIComponent(account)}:`;
}

function storageKey(account: string, taskRef: string): string {
  return `${accountPrefix(account)}${encodeURIComponent(taskRef)}`;
}

function validRecovery(value: unknown, account: string, taskRef: string): value is {
  schema_version: 1;
  account: string;
  task_ref: string;
  conversation_id: string;
  idempotency_key: string;
  interaction: AnswerTaskTarget;
} {
  if (typeof value !== 'object' || value === null) return false;
  const record = value as Record<string, unknown>;
  const target = record.interaction as Record<string, unknown> | null;
  return record.schema_version === 1 && record.account === account && record.task_ref === taskRef
    && typeof record.conversation_id === 'string' && record.conversation_id.length > 0
    && typeof record.idempotency_key === 'string' && /^idem_task_[0-9a-f]{32}$/u.test(record.idempotency_key)
    && typeof target === 'object' && target !== null && target.kind === 'answer_task'
    && target.task_ref === taskRef && Number.isSafeInteger(target.round_number) && Number(target.round_number) > 0
    && Number.isSafeInteger(target.expected_revision) && Number(target.expected_revision) >= 0
    && typeof target.question_step_ref === 'string' && target.question_step_ref.length > 0
    && !('answer' in target) && !('selected_option_id' in target);
}

export function readTaskInputRecovery(account: string | null, taskRef: string): TaskInputRecovery | null {
  if (!account || !taskRef) return null;
  const key = storageKey(account, taskRef);
  try {
    const value = sessionStorage.getItem(key);
    if (value === null) return null;
    const record: unknown = JSON.parse(value);
    if (!validRecovery(record, account, taskRef)) return null;
    return { conversationId: record.conversation_id, key: record.idempotency_key,
      interaction: record.interaction };
  } catch {
    return null;
  }
}

export function saveTaskInputRecovery(account: string | null, taskRef: string, recovery: TaskInputRecovery): boolean {
  if (!account || !taskRef) return false;
  try {
    sessionStorage.setItem(storageKey(account, taskRef), JSON.stringify({
      schema_version: 1,
      account,
      task_ref: taskRef,
      conversation_id: recovery.conversationId,
      idempotency_key: recovery.key,
      interaction: recovery.interaction
    }));
    return true;
  } catch { /* 返回保存失败，由调用方决定是否提交。 */ }
  return false;
}

export function clearTaskInputRecovery(account: string | null, taskRef: string, key: string): void {
  // 迟到的旧核对只能清除自己的身份，不能抹掉另一个卡片的新提交。
  if (!account || !taskRef || readTaskInputRecovery(account, taskRef)?.key !== key) return;
  try { sessionStorage.removeItem(storageKey(account, taskRef)); }
  catch { /* 当前页仍按服务端原交接状态处理。 */ }
}

/** 服务端明确确认会话不存在后，清除当前账户绑定此会话的恢复身份。 */
export function clearConversationTaskInputRecoveries(account: string | null, conversationId: string): void {
  if (!account || !conversationId) return;
  const prefix = accountPrefix(account);
  try {
    for (let index = sessionStorage.length - 1; index >= 0; index -= 1) {
      const key = sessionStorage.key(index);
      if (!key?.startsWith(prefix)) continue;
      let record: unknown;
      try { record = JSON.parse(sessionStorage.getItem(key) ?? 'null'); }
      catch { continue; }
      if (typeof record !== 'object' || record === null) continue;
      const taskRef = (record as Record<string, unknown>).task_ref;
      if (typeof taskRef === 'string' && key === storageKey(account, taskRef)
        && validRecovery(record, account, taskRef) && record.conversation_id === conversationId) {
        sessionStorage.removeItem(key);
      }
    }
  } catch { /* 清理失败不授予读取权限；任务正文仍由当前账户向服务端核验。 */ }
}

export function clearAccountTaskInputRecoveries(account: string | null): void {
  if (!account) return;
  const prefix = accountPrefix(account);
  try {
    for (let index = sessionStorage.length - 1; index >= 0; index -= 1) {
      const key = sessionStorage.key(index);
      if (key?.startsWith(prefix)) sessionStorage.removeItem(key);
    }
  } catch { /* 元数据不含正文；后续读取仍只接受当前账户的原交接身份。 */ }
}
