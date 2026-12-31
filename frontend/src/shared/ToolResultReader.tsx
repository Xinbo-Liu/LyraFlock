/** 查询目录与所选来源共用一个阅读入口；每次读取核权，关闭或失权清除正文。 */
import { useEffect, useMemo, useRef, useState } from 'react';
import { BusinessWorkbenchApiError, type BusinessWorkbenchApiClient, type ToolResultPage } from '../api/client';
import { SourceCitations, CitationReading, ResultCitationDetails, SourceLink } from '../knowledge/SourceCitations';
import { isWebSource, sourceLocation, resultCitationTarget, resultCitationCoversPage, type NumberedCitation, type ResultCitationRequest } from '../knowledge/sourceLocation';
import { parseResultValue, ResultValue } from './ResultValue';
import { formatProjectTime } from './projectTime';

type Path = (string | number)[];
type Source = { title: string; path: Path };
type ReaderProps = {
  client: BusinessWorkbenchApiClient; conversationId: string; resultRef: string; dataPath: Path;
  label?: string; summary?: string; initialLimit?: number;
  adoptedCitations?: NumberedCitation[]; citationRequest?: ResultCitationRequest | null;
  onCitation?: (citation: NumberedCitation['citation'], entry: HTMLElement) => void; onCitationClose?: () => void;
  onAccessInvalidated?: () => void;
};
const isPath = (value: unknown): value is Path => Array.isArray(value) && value.every(part => typeof part === 'string'
  || typeof part === 'number' && Number.isSafeInteger(part) && part >= 0);
const isDirectory = (page: ToolResultPage) => page.contract_ref === 'plugin.source_result.v1'
  && page.data_path.length === 1 && page.data_path[0] === 'sources';

function sourceRows(page: ToolResultPage): Source[] {
  const value: unknown = JSON.parse(page.value_json);
  if (!Array.isArray(value) || !value.every(source => source && typeof source === 'object'
    && typeof source.title === 'string' && isPath(source.path))) throw new Error('来源目录与请求不一致。');
  return value;
}

export function ToolResultReader(props: ReaderProps) {
  const binding = JSON.stringify([props.client.sessionGeneration, props.conversationId, props.resultRef, props.dataPath]);
  return <BoundToolResultReader key={binding} {...props} />;
}

function BoundToolResultReader({ client, conversationId, resultRef, dataPath, label, summary, initialLimit = 50,
  adoptedCitations = [], citationRequest, onCitation, onCitationClose, onAccessInvalidated }: ReaderProps) {
  const [page, setPage] = useState<ToolResultPage | null>(null);
  const [directory, setDirectory] = useState<{
    path: Path; start: number; starts: number[]; limit: number; total: number;
  } | null>(null);
  const [source, setSource] = useState<Source | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [starts, setStarts] = useState<number[]>([]);
  const [limit, setLimit] = useState(initialLimit);
  const [expanded, setExpanded] = useState(false);
  const [activePath, setActivePath] = useState<Path>(dataPath);
  const [pathInput, setPathInput] = useState(() => JSON.stringify(dataPath));
  const request = useRef<AbortController | null>(null);
  const resultContent = useRef<HTMLDivElement>(null);
  const [resolvedCitation, setResolvedCitation] = useState<number | null>(null);
  const [showContext, setShowContext] = useState(false);
  useEffect(() => () => request.current?.abort(), [client, conversationId, resultRef]);
  const content = useMemo(() => page && !isDirectory(page) ? parseResultValue(page.value_json) : null, [page]);

  async function read(start = 0, history: number[] = [], path = activePath, size = limit, selected = source,
    view: 'preview' | 'citation' = 'preview') {
    const expected = citationRequest && resultCitationTarget(citationRequest.citation);
    request.current?.abort();
    const controller = new AbortController(); request.current = controller;
    setExpanded(true); setBusy(true); setError(''); setPage(null);
    setShowContext(view === 'preview');
    setActivePath(path); setPathInput(JSON.stringify(path)); setLimit(size);
    async function fetchPage(valuePath: Path, offset: number, maximum: number) {
      const result = await client.toolResult(conversationId, resultRef, valuePath, offset, controller.signal, maximum);
      if (result.result_ref !== resultRef || JSON.stringify(result.data_path) !== JSON.stringify(valuePath)
        || result.start !== offset || result.end_exclusive < offset || result.end_exclusive > result.total
        || (result.has_more && result.end_exclusive <= offset)) throw new Error('结果页与请求不一致。');
      if (expected && result.citations?.some(citation => {
        const actual = resultCitationTarget(citation);
        return actual?.resultRef === expected.resultRef && JSON.stringify(actual.dataPath) === JSON.stringify(expected.dataPath)
          && actual.sourceVersionRef !== expected.sourceVersionRef;
      })) throw new BusinessWorkbenchApiError('引用快照版本与读取结果不一致，请重新打开原轮结果。', 'RESULT_SNAPSHOT_MISMATCH');
      return result;
    }
    try {
      let result = await fetchPage(path, start, size);
      if (controller.signal.aborted) return;
      if (isDirectory(result)) {
        const sources = sourceRows(result);
        setDirectory({ path: result.data_path, start: result.start, starts: history, limit: size, total: result.total });
        if (result.total === 1 && !result.has_more && sources.length === 1) {
          selected = sources[0]; path = selected.path; size = 1000;
          setActivePath(path); setPathInput(JSON.stringify(path)); setLimit(size);
          result = await fetchPage(path, 0, size);
          if (controller.signal.aborted) return;
        } else selected = null;
      }
      setActivePath(path); setPathInput(JSON.stringify(path)); setSource(selected); setLimit(size);
      setPage(result); setStarts(history);
      return result;
    } catch (reason) {
      if (!controller.signal.aborted) {
        setDirectory(null); setSource(null);
        setError(reason instanceof BusinessWorkbenchApiError && ['REQUEST_FIELD_INVALID', 'RESULT_SNAPSHOT_MISMATCH'].includes(reason.code)
          ? reason.message : '完整结果暂不可读取，请确认当前权限后重试。');
        if (reason instanceof BusinessWorkbenchApiError && [401, 403, 404, 409].includes(reason.status)) {
          setResolvedCitation(null); onAccessInvalidated?.();
          return;
        }
        // 完整页暂不可读时，仍可核对父级本次授权读取中保留的片段。
        return null;
      }
    } finally { if (!controller.signal.aborted) setBusy(false); }
  }
  function close() {
    request.current?.abort(); setPage(null); setDirectory(null); setSource(null); setBusy(false);
    setError(''); setStarts([]); setExpanded(false); setActivePath(dataPath); setPathInput(JSON.stringify(dataPath)); setLimit(initialLimit);
    setResolvedCitation(null); if (citationRequest) onCitationClose?.();
  }
  function selectPath() {
    let path: unknown;
    try { path = JSON.parse(pathInput); } catch { path = null; }
    if (!isPath(path)) { setError('请输入原结果字段名或非负序号组成的 JSON 数组。'); return; }
    setDirectory(null); void read(0, [], path, limit, null);
  }
  const directoryPage = page && isDirectory(page);
  const target = citationRequest && resultCitationTarget(citationRequest.citation);
  const activeCitation = target?.resultRef === resultRef && resolvedCitation === citationRequest?.key ? citationRequest : null;
  const covered = Boolean(activeCitation && page && resultCitationCoversPage(activeCitation.citation, page));
  const adopted = [...new Map(adoptedCitations.map(item => [item.citation.citation_id, item])).values()];
  const timedCitation = activeCitation?.citation ?? page?.citations?.[0] ?? adopted[0]?.citation;
  const webSnapshot = (timedCitation && isWebSource(timedCitation.locator))
    || (page?.contract_ref === 'plugin.source_result.v1' && page.tool_ref === 'web.search');
  const queriedAt = timedCitation ? resultCitationTarget(timedCitation)?.queriedAt : null;
  useEffect(() => {
    if (!citationRequest || !target || target.resultRef !== resultRef) { setResolvedCitation(null); return; }
    let active = true;
    setResolvedCitation(null);
    const samePath = JSON.stringify(activePath) === JSON.stringify(target.dataPath);
    void read(samePath ? page?.start ?? 0 : 0, samePath && page ? starts : [], target.dataPath, samePath ? limit : 1000,
      { title: citationRequest.citation.source_label || '引用来源', path: target.dataPath }, 'citation').then(value => {
      if (active && value !== undefined) setResolvedCitation(citationRequest.key);
    });
    return () => { active = false; };
  }, [citationRequest?.key]);
  useEffect(() => {
    if (activeCitation) { resultContent.current?.focus({ preventScroll: true }); resultContent.current?.scrollIntoView?.({ block: 'nearest' }); }
  }, [activeCitation?.key]);
  const unit = directoryPage ? '份来源' : content?.unit ?? '项';
  const paginated = Boolean(page && (page.has_more || page.start > 0));
  const knownTotal = page && Number.isSafeInteger(page.total) ? page.total : null;
  const range = page ? knownTotal === null ? `已载入 ${page.end_exclusive - page.start} ${unit}`
    : paginated ? `预览 ${page.start + 1}–${page.end_exclusive} / ${knownTotal} ${unit}` : `${knownTotal} ${unit}` : '';
  return <section className="tool-result-reader" aria-label="完整工具结果" data-result-ref={resultRef}>
    {label && <button type="button" className="source-row source-toggle" aria-expanded={expanded}
      onClick={() => expanded ? close() : void read(0, [])}><span>{label}</span><small>{summary}</small></button>}
    {!!adopted.length && <div className="result-adopted-citations"><span>本回答引用 {adopted.length} 个片段</span>
      {adopted.map(({ citation, number }) => <button type="button" className="text-link" key={citation.citation_id}
        data-citation={number} data-citation-id={citation.citation_id} data-citation-open
        onClick={event => onCitation?.(citation, event.currentTarget)}>查看引用原文 [{number}]</button>)}</div>}
    {!label && !expanded && <button className="control" onClick={() => void read(0, [])}>查看完整结果</button>}
    {expanded && <div className="source-detail">
      {busy && <p role="status">正在读取完整结果…</p>}
      {error && <><p role="alert">{error}</p><button className="control" onClick={() => void read(0, [])}>重读结果</button></>}
      {page && <>
        {queriedAt && <p className="muted">查询于 {formatProjectTime(queriedAt)}</p>}
        <div className="result-content-heading">{source && <strong>{source.title}</strong>}<span>{range}</span>
          {source && directory && directory.total > 1 && <button className="control" onClick={() => void read(
            directory.start, directory.starts, directory.path, directory.limit, null)}>选择其他来源</button>}</div>
        {directoryPage ? <ul className="source-documents">{sourceRows(page).map(item =>
          <li key={JSON.stringify(item.path)}><button className="source-row source-toggle" aria-expanded={false}
            onClick={() => void read(0, [], item.path, 1000, item)}>{item.title}<small>查看数据预览</small></button></li>)}</ul>
          : null}
      </>}
      {(content && !directoryPage || activeCitation) && <div ref={resultContent}
            className={`result-content${covered ? ' result-content--cited' : ''}`}
            data-result-path={page ? JSON.stringify(page.data_path) : undefined} tabIndex={-1}>
            {covered && <p className="result-citation-notice">已定位到本页引用原文。</p>}
            {activeCitation && !covered && (!showContext || !page) && <section className="result-citation-excerpt" aria-label="回答引用原文">
              <p>本回答采用的留存片段；该片段未与当前预览页完整对应。</p>
              <CitationReading citation={activeCitation.citation} />
              {page && <button type="button" className="control" onClick={() => setShowContext(true)}>查看来源预览</button>}
            </section>}
            {content && (!activeCitation || covered || showContext) && (webSnapshot && typeof content.value === 'string'
              ? <pre>{content.value}</pre> : <ResultValue content={content} />)}
            {activeCitation && isWebSource(activeCitation.citation.locator) && <p>{sourceLocation(activeCitation.citation.locator)} ·
              <SourceLink citation={activeCitation.citation} /></p>}
            {activeCitation && <button type="button" className="control" onClick={() => {
              setResolvedCitation(null); onCitationClose?.();
            }}>关闭引用核对</button>}
            {activeCitation && <ResultCitationDetails citation={activeCitation.citation} />}
          </div>}
      {(paginated || error) && (!activeCitation || covered || showContext) && <div className="result-pagination" aria-label={directoryPage ? '来源分页' : '数据分页'}>
        <label>每页数量 <select aria-label="每页数量" value={limit} disabled={busy} onChange={event => {
          const size = Number(event.target.value); setLimit(size); void read(0, [], activePath, size);
        }}>{[1, 5, 10, 25, 50, 1000, 10000, 16000].map(value => <option key={value} value={value}>{value}</option>)}</select></label>
        {starts.length > 0 && <button className="control" disabled={busy}
          onClick={() => void read(starts[starts.length - 1], starts.slice(0, -1))}>上一页</button>}
        {page?.has_more && <button className="control" disabled={busy}
          onClick={() => void read(page.end_exclusive, [...starts, page.start])}>下一页</button>}
      </div>}
      {page?.contract_ref === 'plugin.source_result.v1' && !!page.citations?.length
        && <SourceCitations citations={page.citations} mode="available" />}
      {!label && <button className="control" onClick={close}>收起完整结果</button>}
      <details open={error.includes('更深') || undefined}><summary>来源详情与字段选择</summary>
        <small className="reference">结果：{resultRef}</small>
        <p>单条结果过大时，可以选择其中的字段，例如 ["records", 0, "字段名"]。</p>
        <label>结果字段路径 <input value={pathInput} onChange={event => setPathInput(event.target.value)} /></label>
        <button className="control" onClick={selectPath}>应用路径</button>
      </details>
    </div>}
  </section>;
}
