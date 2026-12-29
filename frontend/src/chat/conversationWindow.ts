/** 会话目录按服务端排序边界恢复已读窗口；已删除的末项不能触发全目录扫描。 */
import type { ConversationSummary } from '../api/client';
import { compareProjectTimes } from '../shared/projectTime';

export type ConversationWindow = {
  count: number;
  oldest: Pick<ConversationSummary, 'conversation_id' | 'updated_at' | 'created_at'> | null;
};

export function captureConversationWindow(items: readonly ConversationSummary[]): ConversationWindow {
  const oldest = items.at(-1);
  return { count: items.length, oldest: oldest ? { conversation_id: oldest.conversation_id,
    updated_at: oldest.updated_at, created_at: oldest.created_at } : null };
}

/** 返回已恢复窗口的末端；null 表示仍须读取后页。时间缺失时只恢复原有数量。 */
export function conversationWindowEnd(items: readonly ConversationSummary[], window: ConversationWindow): number | null {
  const boundary = window.oldest;
  if (!boundary) return items.length;
  for (let index = 0; index < items.length; index += 1) {
    const item = items[index];
    const updated = compareProjectTimes(item.updated_at, boundary.updated_at);
    const created = updated === 0 ? compareProjectTimes(item.created_at, boundary.created_at) : null;
    if (updated === null || updated === 0 && created === null) {
      // 身份可能已移到前页；排序依据不完整时，必须读满原数量后才能结束恢复。
      return items.length >= window.count ? window.count : null;
    }
    if (updated < 0 || updated === 0 && (created === -1
      || created === 0 && item.conversation_id < boundary.conversation_id)) return index;
    if (updated === 0 && created === 0 && item.conversation_id === boundary.conversation_id) return index + 1;
  }
  return null;
}
