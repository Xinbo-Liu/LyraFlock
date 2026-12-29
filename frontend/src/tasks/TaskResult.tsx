/** 聊天及轮次详情共用已发布输出的预览、复制、下载和来源。 */
import type { BusinessWorkbenchApiClient, TaskResult as TaskResultData } from '../api/client';
import { useLayoutEffect, useRef, useState } from 'react';
import { resultCitationTarget, type Citation, type ResultCitationRequest } from '../knowledge/sourceLocation';
import { PublishedOutput } from './PublishedOutput';
import { MarkdownText } from '../shared/MarkdownText';
import { ResultCards } from '../shared/ResultCards';
import type { AnswerPresentationObservation } from './taskRoundReads';

export function TaskResult({ result, compact = false, inspectSources = false, roundNumber, client, conversationId, onAccessInvalidated }: {
  result: TaskResultData | null; compact?: boolean; inspectSources?: boolean; roundNumber?: number;
  client?: BusinessWorkbenchApiClient; conversationId?: string;
  onAccessInvalidated?: () => void;
}) {
  const citations = result?.citations ?? [];
  const requestKey = useRef(0);
  const [citationRequest, setCitationRequest] = useState<(ResultCitationRequest & {
    owner: string; client?: BusinessWorkbenchApiClient;
  }) | null>(null);
  const owner = JSON.stringify([client?.sessionGeneration, result?.task_ref, roundNumber, conversationId]);
  const selectedNumbers = new Set(result?.outputs.flatMap(output =>
    result.output_evidence?.[output.output_ref]?.citation_numbers ?? []));
  const readableResults = new Set(client && conversationId ? result?.cards?.filter(card => card.result_status !== 'empty')
    .map(card => card.result_ref).filter(Boolean) : []);
  const adopted = citations.map((citation, index) => ({ citation, number: index + 1 }))
    .filter(({ citation, number }) => selectedNumbers.has(number)
      && readableResults.has(resultCitationTarget(citation)?.resultRef));
  const linkedNumbers = new Set(adopted.map(({ number }) => number));
  const activeRequest = citationRequest?.owner === owner && citationRequest.client === client && adopted.some(({ citation }) =>
    citation.citation_id === citationRequest.citation.citation_id && citation.locator === citationRequest.citation.locator
    && citation.source_version_ref === citationRequest.citation.source_version_ref
    && citation.quote === citationRequest.citation.quote) ? citationRequest : null;
  function openCitation(citation: Citation, entry: HTMLElement) {
    setCitationRequest({ citation, entry, key: ++requestKey.current, owner, client });
  }
  function closeCitation() {
    if (activeRequest?.entry.isConnected) activeRequest.entry.focus();
    setCitationRequest(null);
  }
  const accompanyingFiles = result?.outputs.some(item => item.kind !== 'message') ?? false;
  return <section className={`task-result${compact ? ' task-result-compact' : ''}`} aria-label="任务结果" hidden={!result}>
    {result && <>
      {!compact && <h3 className={accompanyingFiles ? 'visually-hidden' : undefined}>任务结果</h3>}
      {result.outputs.map(output => {
        const selected = result.output_evidence?.[output.output_ref];
        const numbers = selected?.citation_numbers ?? [];
        return <PublishedOutput
          key={`${client?.sessionGeneration}:${result.task_ref}:${roundNumber}:${output.output_ref}`} output={output}
          formats={result.available_formats?.[output.output_ref] ?? []} accompanyingFiles={accompanyingFiles}
          compactSave={compact && !accompanyingFiles && result.outputs.length === 1}
          client={client} taskRef={result.task_ref} roundNumber={roundNumber} conversationId={conversationId}
          citations={numbers.map(number => citations[number - 1])} citationNumbers={numbers}
          citationPresentations={result.citation_presentations}
          limitations={(selected?.limitation_indexes ?? []).map(index => result.limitations![index])}
          inspectSources={inspectSources}
          stage={result.state !== 'completed'} linkedCitationNumbers={linkedNumbers}
          onCitation={(number, entry) => openCitation(citations[number - 1], entry)}
          onAccessInvalidated={onAccessInvalidated} />;
      })}
      {!result.outputs.length && <p>当前尚无可读取的回答。</p>}
      <ResultCards cards={result.cards ?? []} client={client} conversationId={conversationId}
        adoptedCitations={adopted} citationRequest={activeRequest} onCitation={openCitation} onCitationClose={closeCitation}
        onAccessInvalidated={onAccessInvalidated} />
      {inspectSources && <p className="muted">{result.calculations?.length
        ? `本轮采用的计算结果为 ${result.calculations.map(item => [item.value, item.unit].filter(Boolean).join(' ')).join('、')}。`
        : '本轮未采用计算记录。'}</p>}
    </>}
  </section>;
}


/** 草稿沿用正文排版，来源显示为无跳转标记；编号、引用读取与复制由正式结果提供。 */
export function TaskAnswerDraft({ text, observation }: { text: string; observation?: AnswerPresentationObservation | null }) {
  const hasText = Boolean(text);
  useLayoutEffect(() => {
    if (!hasText || !observation) return;
    const measure = (name: string) => {
      try {
        // 每类只保留最近一次本地样本；起点是本次订阅的实收时间，不是原任务首字时间。
        performance.clearMeasures(name);
        performance.measure(name, { start: observation.receivedAt, end: performance.now() });
      } catch { /* 性能接口不可用不影响正文展示。 */ }
    };
    measure('lyraflock.answer.first_dom_commit');
    if (typeof requestAnimationFrame !== 'function') return;
    // 动画帧回调在绘制前运行，不将它标记为真实像素首绘。
    try {
      let active = true;
      const frame = requestAnimationFrame(() => { if (active) measure('lyraflock.answer.first_animation_frame'); });
      return () => {
        active = false;
        try { cancelAnimationFrame(frame); } catch { /* 取消计时失败不影响正文卸载。 */ }
      };
    } catch { /* 动画帧计时不可用不影响正文展示。 */ }
  }, [hasText, observation]);
  if (!text) return null;
  return <section className="task-answer-draft" aria-label="生成中的回答">
    <MarkdownText text={text} draft />
  </section>;
}
