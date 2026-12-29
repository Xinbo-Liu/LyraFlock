/** 已受理的任务使用历史身份，避免选中下一位助手后误标旧消息。 */
import type { AgentIdentity } from '../api/client';
import { AgentMark } from '../shared/AgentMark';

export function AgentByline({ agent }: { agent: AgentIdentity }) {
  return <span className="agent-byline"><AgentMark index={agent.icon} />
    {agent.name}<small>{agent.preview ? '试用 · ' : ''}v{agent.version}</small></span>;
}
