/** 单项轮次输出以发布地址定位，原报告预览和文件操作沿用同一授权读取。 */
import { useLayoutEffect, useMemo, useRef, useState } from 'react';
import { BusinessWorkbenchApiError, type BusinessWorkbenchApiClient, type TaskResult } from '../api/client';
import { CopyTextButton } from '../shared/CopyTextButton';
import { FormatActions } from '../shared/FormatActions';
import { MarkdownText } from '../shared/MarkdownText';
import { SourceCitations, revealCitation } from '../knowledge/SourceCitations';

export function PublishedOutput({ output, formats, client, taskRef, roundNumber, stage,
  citations = [], citationNumbers = [], citationPresentations, limitations = [], conversationId,
  accompanyingFiles = false, compactSave = false, linkedCitationNumbers = new Set(), onCitation, onAccessInvalidated, inspectSources = false }: {
  output: TaskResult['outputs'][number]; formats: NonNullable<TaskResult['available_formats']>[string];
  client?: BusinessWorkbenchApiClient; taskRef: string; roundNumber?: number; stage: boolean; conversationId?: string;
  citations?: NonNullable<TaskResult['citations']>; citationNumbers?: readonly number[];
  citationPresentations?: TaskResult['citation_presentations']; limitations?: string[]; onAccessInvalidated?: () => void;
  accompanyingFiles?: boolean; compactSave?: boolean; linkedCitationNumbers?: ReadonlySet<number>;
  onCitation?: (number: number, entry: HTMLElement) => void;
  inspectSources?: boolean;
}) {
  const container = useRef<HTMLElement>(null);
  const numbers = new Map(citations.map((citation, index) => [citation.citation_id, citationNumbers[index]]));
  const [preview, setPreview] = useState<string | null>(null);
  const [busy, setBusy] = useState(false), [error, setError] = useState('');
  const [unavailable, setUnavailable] = useState('');
  const [readVersion, setReadVersion] = useState(0);
  const generation = client?.sessionGeneration;
  // 同项动作按代次保留读取边界，旧复制回调不能借用重试后的控制器。
  const active = useMemo<{ current: AbortController | null }>(() => ({ current: null }),
    [client, generation, taskRef, roundNumber, output.output_ref, readVersion]);
  useLayoutEffect(() => {
    const controller = new AbortController();
    active.current = controller;
    return () => controller.abort();
  }, [active]);

  const markdown = formats.find(option => option.extension === 'md');
  const reference = output.kind === 'document_reference';
  const isDocument = output.kind === 'document' || reference;
  const messageLabel = accompanyingFiles ? '说明' : '回答';
  const enabled = Boolean(client && roundNumber && !unavailable);
  function requireCurrent(signal = active.current?.signal) {
    if (!signal || signal.aborted || document.hidden || generation !== client?.sessionGeneration) {
      throw new DOMException('文件读取已取消。', 'AbortError');
    }
    return signal;
  }
  async function read(format: string, signal = requireCurrent()) {
    if (!client || !roundNumber) throw new Error('缺少文档所属轮次。');
    setError('');
    try {
      const file = await client.taskOutputFile(taskRef, roundNumber, output.output_ref, format, signal);
      requireCurrent(signal);
      return file;
    } catch (reason) {
      if (!signal.aborted && generation === client.sessionGeneration && !document.hidden
          && reason instanceof BusinessWorkbenchApiError) {
        if (reason.status === 409) {
          active.current?.abort();
          setPreview(null);
          setBusy(false);
          setError(reason.message);
          setReadVersion(value => value + 1);
        } else if ([401, 403, 404].includes(reason.status)) {
          // 文件拒绝可能来自引用原件；它不证明同轮其他输出或整个任务不可读。
          setPreview(null);
          setUnavailable(reason.message || '此项输出当前无法读取。');
          active.current?.abort();
        }
      }
      throw reason;
    }
  }
  async function readMarkdown() {
    if (!markdown) throw new Error('当前输出未提供 Markdown。');
    const signal = requireCurrent();
    const bytes = await (await read(markdown.extension, signal)).arrayBuffer();
    // 读取正文可能跨越换号、切换轮次或隐藏工作台，写入剪贴板与展示前均须复核。
    requireCurrent(signal);
    return new TextDecoder('utf-8', { ignoreBOM: true, fatal: true }).decode(bytes);
  }
  async function act(action: () => Promise<void>) {
    const signal = active.current?.signal;
    setBusy(true);
    try { await action(); }
    catch (reason) {
      if (!signal?.aborted && !document.hidden && client?.sessionGeneration === generation) {
        setError(reason instanceof BusinessWorkbenchApiError ? reason.message : '文件读取失败，请检查连接后重试。');
      }
    } finally { if (!signal?.aborted) setBusy(false); }
  }
  async function download(format: string) {
    const signal = requireCurrent(), file = await read(format, signal);
    requireCurrent(signal);
    const url = URL.createObjectURL(file);
    const link = document.createElement('a');
    link.href = url; link.download = file.name;
    try { link.click(); } finally { window.setTimeout(() => URL.revokeObjectURL(url), 1000); }
  }
  const body = reference ? preview : output.markdown;
  const inlineCitations = citations.filter(citation => !linkedCitationNumbers.has(numbers.get(citation.citation_id)!));
  // 原件预览就是文件正文；直接输出无披露且无需转为 LF 时，文件才与源稿逐字符相同。
  const sameFileText = reference || (!citations.length && !limitations.length && !output.markdown.includes('\r'));
  const actions = enabled && formats.length > 0 && <div className="output-actions" role="group"
    aria-label={isDocument ? '文档操作' : `${messageLabel}操作`}>
    {reference && markdown && <button className="control" type="button" disabled={busy} aria-expanded={preview !== null}
      onClick={() => preview === null ? void act(async () => {
        const signal = requireCurrent(), text = await readMarkdown();
        requireCurrent(signal);
        setPreview(text);
      }) : setPreview(null)}>
      {preview === null ? '预览原报告' : '收起原报告'}</button>}
    {markdown && <CopyTextButton label={isDocument ? '复制文档' : `复制${messageLabel}`} readText={readMarkdown}
      beforeCopy={() => { requireCurrent(); }} />}
    <FormatActions label={isDocument ? '下载' : '保存为'} iconOnly={compactSave} formats={formats} busy={busy}
      onChoose={extension => void act(() => download(extension))} />
    {busy && <span role="status">正在读取文件…</span>}
    {error && <span role="alert">{error}</span>}
  </div>;
  return <section ref={container} data-output-ref={output.output_ref}
    className={`published-output${isDocument ? ' published-output--document' : ''}`}
    aria-label={isDocument ? output.title : messageLabel}>
    {isDocument ? <header className="output-heading">
      <div className="output-identity">
        <span className="output-kind">{reference ? '已发布原件' : stage ? '阶段稿' : '文档'}</span>
        <h4>{output.title}</h4>
        {reference && <small>原报告第 {output.source.round_number} 轮</small>}
      </div>
      {actions}
    </header> : accompanyingFiles && <p className="output-kind">说明</p>}
    {unavailable ? <p role="alert">{unavailable}</p> : <>
    {body !== null && <MarkdownText text={body} citationNumbers={reference ? [] : citationNumbers} fileFootnotes={reference}
      inspectSources={inspectSources && !reference}
      onCitation={reference ? undefined : (number, entry) => linkedCitationNumbers.has(number)
        ? onCitation?.(number, entry) : revealCitation(container.current, number, entry)}
      wholeTextCopyMatchesSource={Boolean(markdown && enabled) && sameFileText} />}
    <div className="output-footer" hidden={(isDocument || !actions) && !limitations.length && !inlineCitations.length}>
      {!compactSave && !isDocument && (accompanyingFiles && actions ? <details className="output-secondary-actions">
        <summary className="control">说明操作</summary>{actions}
      </details> : actions)}
      <details className="message-disclosure has-warning" hidden={limitations.length === 0}>
        {limitations.length > 0 && <><summary className="control disclosure-trigger">回答限制（{limitations.length}）</summary>
          <ul>{limitations.map((item, index) => <li key={index}>{item}</li>)}</ul></>}
      </details>
      <SourceCitations citations={inlineCitations} numbers={numbers} presentations={citationPresentations}
        client={client} conversationId={conversationId} onAccessInvalidated={onAccessInvalidated}
        attachmentUrl={client && conversationId ? ref => client.attachmentDownloadPath(conversationId, ref) : undefined} />
      {compactSave && actions}
    </div>
    </>}
  </section>;
}
