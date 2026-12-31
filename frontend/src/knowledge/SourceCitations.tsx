/** 按原来源与路径分组引用；已采用编号和页内候选分开，原文核对返回实际入口。 */
import { useEffect, useRef, useState } from 'react';
import type { BusinessWorkbenchApiClient, CitationPresentation } from '../api/client';
import { citationTarget, materialViewerHref } from '../materials/viewerRoute';
import { AttachmentPreview, type AttachmentPreviewSource } from '../materials/AttachmentPreview';
import { citationEvidenceLabel, isResultSource, isWebSource, resultCitationTarget, resultSourceUrl, sourceKind, sourceLocation,
  type Citation } from './sourceLocation';
import { MarkdownText } from '../shared/MarkdownText';
import { Icon } from '../shared/Icon';
import { formatProjectTime } from '../shared/projectTime';

export function revealCitation(container: HTMLElement | null, number: number, entry?: HTMLElement) {
  const row = container?.querySelector<HTMLElement>(`[data-citation="${number}"]`);
  if (!row) return;
  if (entry?.isConnected) entry.focus({ preventScroll: true });
  const preview = row.matches('[data-citation-open]') ? row : row.querySelector<HTMLElement>('[data-citation-open]');
  if (preview instanceof HTMLButtonElement) { preview.click(); return; }
  for (let parent = row.parentElement; parent && parent !== container; parent = parent.parentElement) {
    if (parent instanceof HTMLDetailsElement) parent.open = true;
  }
  if (preview) { preview.click(); return; }
  row.focus({ preventScroll: true });
  row.scrollIntoView?.({ block: 'nearest', behavior: 'smooth' });
}

export function SourceCitations({ citations, presentations = [], attachmentUrl, client, conversationId, onAccessInvalidated,
  numbers, mode = 'adopted' }: {
  citations: Citation[]; presentations?: CitationPresentation[]; attachmentUrl?: (ref: string) => string;
  client?: BusinessWorkbenchApiClient; conversationId?: string;
  onAccessInvalidated?: () => void; numbers?: ReadonlyMap<string, number>; mode?: 'adopted' | 'available';
}) {
  const list = useRef<HTMLDetailsElement>(null);
  const [expanded, setExpanded] = useState(false);
  const returnTo = useRef<{ entry: HTMLElement; expanded: boolean } | null>(null);
  const [selected, setSelected] = useState<{ id: string; client?: BusinessWorkbenchApiClient; generation?: number;
    entry: { id: string; occurrence: number | null; outputRef: string | null } } | null>(null);
  const select = (id: string | null) => {
    if (id === null) {
      setSelected(null);
      if (returnTo.current?.entry.isConnected) {
        if (list.current) list.current.open = returnTo.current.expanded;
        returnTo.current.entry.focus();
      }
      returnTo.current = null; return;
    }
    const output = list.current?.closest<HTMLElement>('[data-output-ref]');
    const owner = output ?? list.current?.closest('[data-reading-key]'), trigger = document.activeElement;
    if (trigger instanceof HTMLElement) returnTo.current = { entry: trigger, expanded: list.current?.open ?? false };
    const number = numbers?.get(id) ?? citations.findIndex(citation => citation.citation_id === id) + 1;
    const anchors = owner ? Array.from(owner.querySelectorAll<HTMLElement>(`a[href="#citation-${number}"]`)) : [];
    const occurrence = trigger instanceof HTMLElement && owner?.contains(trigger) ? anchors.indexOf(trigger) : -1;
    setSelected({ id, client, generation: client?.sessionGeneration,
      entry: { id, occurrence: occurrence < 0 ? null : occurrence, outputRef: output?.dataset.outputRef ?? null } });
  };
  useEffect(() => {
    if (selected && !citations.some(citation => citation.citation_id === selected.id)) setSelected(null);
  }, [selected, citations]);
  const groups = new Map<string, { citation: Citation; number: number }[]>();
  const readings = new Map(presentations.map(item => [item.citation_id, item]));
  const seen = new Set<string>();
  citations.forEach((citation, index) => {
    if (seen.has(citation.citation_id)) return;
    seen.add(citation.citation_id);
    const key = JSON.stringify([citation.space_ref, citation.source_ref, citation.source_version_ref,
      resultCitationTarget(citation)?.dataPath]);
    groups.set(key, [...(groups.get(key) ?? []), { citation, number: numbers?.get(citation.citation_id) ?? index + 1 }]);
  });
  const sourceLabel = (groups.size === 1 ? citations[0].source_label?.trim() : null) || `${groups.size} 份资料`;
  const source = (citation: Citation): AttachmentPreviewSource | undefined => sourceKind(citation.locator) === 'attachment'
    ? conversationId ? { kind: 'attachment', conversationId, attachmentRef: citation.source_ref,
      versionRef: citation.source_version_ref, contentDigest: citation.content_digest,
      filename: citation.source_label || '会话附件' } : undefined
    : citation.space_ref ? { kind: 'library', spaceRef: citation.space_ref, versionRef: citation.source_version_ref,
      target: citationTarget(citation.space_ref, citation.source_version_ref, citation.locator,
        readings.get(citation.citation_id), citation) } : undefined;
  const active = selected?.client === client && selected?.generation === client?.sessionGeneration
    ? citations.find(citation => citation.citation_id === selected?.id) : undefined;
  const activeSource = active && source(active);
  const related = active && [...groups.values()].find(entries => entries.some(entry => entry.citation === active));
  useEffect(() => {
    if (!active || activeSource || !list.current) return;
    list.current.open = true;
    const row = [...list.current.querySelectorAll<HTMLElement>('[data-citation-id]')]
      .find(item => item.dataset.citationId === active.citation_id);
    row?.focus({ preventScroll: true }); row?.scrollIntoView?.({ block: 'nearest' });
  }, [active?.citation_id, Boolean(activeSource), selected?.entry]);
  return <>
    <details ref={list} className="citation-list" hidden={citations.length === 0}
      onToggle={event => setExpanded(event.currentTarget.open)}>
      {citations.length > 0 && <summary className="reading-trigger">
        <span className="reading-trigger-face"><Icon name="file" />
          <bdi className="citation-summary-name" title={sourceLabel}>{sourceLabel}</bdi>
          <span className="citation-summary-count">{mode === 'available' ? '本页可引用' : '本回答引用'} {seen.size} 个片段</span>
          <span className="reading-trigger-chevron"><Icon name="expand" /></span>
        </span>
      </summary>}
      {(mode === 'adopted' || expanded) && [...groups].map(([key, entries]) => {
        const first = entries[0].citation;
        const target = resultCitationTarget(first);
        return <section key={key} className="citation-source">
          <div className="citation-source-heading">
            {groups.size > 1 && <h4>{first.source_label || '资料'}</h4>}
            {first.version_label && !isResultSource(first.locator) && <small>{first.version_label}</small>}
            {target?.queriedAt && <small>查询于 {formatProjectTime(target.queriedAt)}</small>}
            {groups.size > 1 && <small>{entries.length} 个片段</small>}
            {client && source(first) && <button type="button" className="text-link" aria-label={`预览 ${first.source_label || '引用原件'}`}
              onClick={() => select(first.citation_id)}>预览原件</button>}
            {attachmentUrl && sourceKind(first.locator) === 'attachment' &&
              <a className="text-link" href={attachmentUrl(first.source_ref)} download>下载原件</a>}
          </div>
          <ol>{entries.map(({ citation, number }) => <li key={citation.citation_id} value={number}
            data-citation={mode === 'adopted' ? number : undefined}
            data-citation-id={mode === 'adopted' ? citation.citation_id : undefined} tabIndex={-1}>
            <p>{sourceLocation(citation.locator)}</p>
            <CitationReading citation={citation} />
            {isResultSource(citation.locator) && <ResultCitationDetails citation={citation} />}
            {client && source(citation) ? <button type="button" className="text-link" data-citation-open
              onClick={() => select(citation.citation_id)}>查看第 {number} 条证据</button>
              : citation.space_ref ? <a className="text-link" data-citation-open href={materialViewerHref(citationTarget(citation.space_ref,
                citation.source_version_ref, citation.locator, readings.get(citation.citation_id), citation))}>查看原文</a>
                : mode === 'adopted' && <button type="button" className="text-link" data-citation-open
                  onClick={() => select(citation.citation_id)}>查看引用原文 [{number}]</button>}
            {active === citation && !activeSource && <button type="button" className="control"
              onClick={() => select(null)}>关闭引用核对</button>}
            <SourceLink citation={citation} />
          </li>)}</ol>
        </section>;
      })}
    </details>
    {client && active && activeSource && <AttachmentPreview client={client} source={activeSource} locator={active.locator}
      title={activeSource.kind === 'library' && active.source_label ? `引用来源 · ${active.source_label}` : active.source_label || '引用原件'}
      quote={active.quote} onClose={() => select(null)}
      onAccessInvalidated={() => { select(null); onAccessInvalidated?.(); }}>
      <nav className="citation-preview-navigation" aria-label="同一原件的引用"
        data-reading-citation={selected?.entry.id} data-reading-occurrence={selected?.entry.occurrence ?? undefined}
        data-reading-output={selected?.entry.outputRef ?? undefined}>
        {related?.map(({ citation, number }) =>
        <button key={citation.citation_id} type="button" className="control" aria-pressed={citation === active}
          onClick={() => setSelected(value => value && { ...value, id: citation.citation_id })}>[{number}]</button>)}</nav>
      <CitationReading citation={active} />
    </AttachmentPreview>}
  </>;
}

export function SourceLink({ citation }: { citation: Citation }) {
  const href = resultSourceUrl(citation.locator);
  return href && <a className="text-link" href={href} target="_blank" rel="noopener noreferrer">
    {isWebSource(citation.locator) ? '打开原网页（将访问外部网站）' : '打开供应商来源地址'}</a>;
}

export function CitationReading({ citation }: { citation: Citation }) {
  const interpretation = citation.interpretation;
  const excerpt = citation.quote;
  const label = citationEvidenceLabel(citation.locator);
  return <>
    {interpretation && <><p className="muted">模型解读</p><blockquote>{interpretation}</blockquote></>}
    {excerpt && <>
      <p className="muted">{interpretation && label === '模型解读' ? '原文摘录' : label}</p>
      <blockquote>{isResultSource(citation.locator) && !isWebSource(citation.locator) ? <MarkdownText text={excerpt} /> : excerpt}</blockquote>
    </>}
  </>;
}

export function ResultCitationDetails({ citation }: { citation: Citation }) {
  const target = resultCitationTarget(citation);
  if (!target) return null;
  return <details className="citation-details"><summary>来源详情</summary>
    {target.queriedAt && <p>原始查询时间：<time dateTime={target.queriedAt}>{target.queriedAt}</time></p>}
    <p>结果：{target.resultRef} · 版本：{target.sourceVersionRef}</p>
    <p>字段路径：{JSON.stringify(target.dataPath)}</p>
    <p>UTF-8 字节 {target.byteStart}–{target.byteEnd}</p>
  </details>;
}
