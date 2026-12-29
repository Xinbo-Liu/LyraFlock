/** 变更通知不携带消息正文或授权结论；接收者仍从服务端读取权威状态。 */
export const WORKBENCH_CHANGES_CHANNEL = 'lyraflock-workbench-task-list';

export type WorkbenchChange =
  | { kind: 'tasks_changed'; account: string | null; conversationId?: string; taskRef?: string }
  | { kind: 'mcp_preferences_changed'; account: string | null }
  | { kind: 'conversation_deleted' | 'conversation_restored' | 'conversation_purged'; account: string | null; conversationId: string };

export function publishWorkbenchChange(change: WorkbenchChange, existing?: BroadcastChannel | null): void {
  if (existing) { existing.postMessage(change); return; }
  const channel = new BroadcastChannel(WORKBENCH_CHANGES_CHANNEL);
  channel.postMessage(change);
  channel.close();
}
