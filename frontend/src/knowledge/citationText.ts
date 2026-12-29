/** 按已有引用和回答限制生成整答复制选项，附录只使用当前获准的公开说明。 */
import type { TaskResult } from '../api/client';
import { sourceLocation } from './sourceLocation';

export function answerCopyOptions(answer: string, citations: TaskResult['citations'], limitations: string[]) {
  const sources = (citations ?? []).map((citation, index) =>
    `[^${index + 1}]: ${[citation.source_label || '资料', citation.version_label,
      sourceLocation(citation.locator)].filter(Boolean).join(' · ')}`).join('\n');
  const withSources = sources ? `${answer}\n\n${sources}` : answer;
  return [
    ...(sources ? [{ label: '正文及引用', text: withSources }] : []),
    ...(limitations.length ? [{ label: sources ? '正文、引用与限制说明' : '正文与限制说明',
      text: `${withSources}\n\n### 回答限制\n\n${limitations.map(item => `- ${item}`).join('\n')}` }] : [])
  ];
}
