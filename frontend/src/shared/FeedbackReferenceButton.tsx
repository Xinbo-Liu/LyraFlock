/** 点击时读取安全引用，读取后与复制前核对请求、登录代次和可见性；更换目标或卸载时取消请求。 */
import { memo, useLayoutEffect, useRef } from 'react';
import type { BusinessWorkbenchApiClient } from '../api/client';
import { CopyTextButton } from './CopyTextButton';

export const FeedbackReferenceButton = memo(function FeedbackReferenceButton({ client, taskRef, conversationId, messageId, roundNumber }: {
  client: BusinessWorkbenchApiClient; taskRef?: string; conversationId?: string; messageId?: string; roundNumber?: number;
}) {
  const pending = useRef<{ controller: AbortController; generation: number } | null>(null);
  useLayoutEffect(() => () => pending.current?.controller.abort(), [client, taskRef, conversationId, messageId, roundNumber]);
  function requireCurrent(request = pending.current) {
    if (!request || request !== pending.current || request.controller.signal.aborted
        || request.generation !== client.sessionGeneration || document.hidden) {
      throw new DOMException('反馈引用读取已取消。', 'AbortError');
    }
  }
  async function readText() {
    const request = { controller: new AbortController(), generation: client.sessionGeneration };
    pending.current?.controller.abort(); pending.current = request;
    const { controller } = request;
    let reference = taskRef
      ? await client.taskFeedback(taskRef, roundNumber, messageId, controller.signal)
      : await client.messageFeedback(conversationId!, messageId!, controller.signal);
    requireCurrent(request);
    if (!taskRef && reference.task_ref) {
      reference = await client.taskFeedback(reference.task_ref, reference.original_round_number ?? undefined,
        messageId, controller.signal);
      requireCurrent(request);
    }
    return JSON.stringify(reference, null, 2);
  }
  return <CopyTextButton label="复制反馈引用" icon="reference" readText={readText} beforeCopy={requireCurrent} />;
});
