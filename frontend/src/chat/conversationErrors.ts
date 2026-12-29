/** 保留工作台错误的公开信息和追踪标识，区分历史与附件反馈。 */
import { BusinessWorkbenchApiError } from '../api/client';

export type ConversationError = string | { kind: 'history' | 'attachment'; message: string; filename?: string; fileKey?: string; trace?: string };

export function historyError(reason: unknown) {
  return { kind: 'history' as const, message: publicError(reason) };
}

export function publicError(reason: unknown): string {
  if (reason instanceof BusinessWorkbenchApiError) {
    return reason.traceId ? `${reason.message}（追踪：${reason.traceId}）` : reason.message;
  }
  return '操作未完成，请查看本地服务日志。';
}
