/** 普通提问和上传提问共用消息长度契约，原提交按会话账本核对。 */
import type { ConversationDetail } from '../api/client';
import { workbenchInputLimits } from '../api/contract.generated';

export function messageLengthError(text: string): string {
  const limit = workbenchInputLimits.messageCharacters;
  if (text.length <= limit) return '';
  // 超过两倍上限时，即使全文都是代理对，Unicode 码点数也已超限。
  return text.length > 2 * limit || [...text].length > limit ? `每个问题最多 ${limit} 个字符，请缩短后提交。` : '';
}

type MessageSubmissionDisposition = 'unconfirmed' | 'not_admitted' | 'completed' | 'retained';
export function messageSubmissionDisposition(detail: ConversationDetail | undefined, conversationId: string): MessageSubmissionDisposition {
  if (!detail || detail.conversation_id !== conversationId || detail.submission === undefined) return 'unconfirmed';
  const submission = detail.submission;
  // 登录会话更换或终态记录压缩后也可能缺行，不能解锁原提交重发。
  if (submission === null) return 'unconfirmed';
  if (submission.status === 'completed' && submission.assistant_message_id) return 'completed';
  if (submission.status === 'failed' && submission.user_message_id === null && submission.assistant_message_id === null) {
    return 'not_admitted';
  }
  return 'retained';
}
