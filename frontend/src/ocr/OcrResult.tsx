/** 按历史尝试对照原图；表格使用已校验结构，单元格只作为 React 文本渲染。 */
import { useCallback, useEffect, useRef, useState } from 'react';
import { ocrAvailabilityLabels } from '../api/responseErrors';
import { FormatActions } from '../shared/FormatActions';
import { CopyTextButton } from '../shared/CopyTextButton';
import { formatProjectTime } from '../shared/projectTime';
import { OcrImagePreview } from './OcrImagePreview';
import { Icon } from '../shared/Icon';
import { OcrSelectionSummary } from './OcrSelectionSummary';
import { BusinessWorkbenchApiError, type BusinessWorkbenchApiClient, type OcrAttemptPage, type OcrBatch, type OcrDocument } from '../api/client';

export function isOcrUnavailable(reason: unknown): reason is BusinessWorkbenchApiError {
  return reason instanceof BusinessWorkbenchApiError
    && (reason.status === 403 && (reason.code === 'ocr_access_revoked' || reason.code === 'operation_actor_unavailable')
      || reason.status === 404 && reason.code === 'ocr_not_found');
}

export function OcrFailure({ code }: { code?: string | null }) {
  if (!code) return null;
  const messages: Record<string, string> = {
    ...ocrAvailabilityLabels,
    ocr_configuration_conflict: '模型配置已更新，请刷新后重新选择', ocr_selection_invalid: '模型或思考模式不受当前配置支持',
    ocr_input_budget_exceeded: '图片超过所选模型的输入预算', ocr_output_budget_exceeded: '识别结果超过本次输出预算',
    ocr_result_invalid: '识别响应未通过校验，可复制尝试编号供运维核对', ocr_disabled: '图片 OCR 已停用',
    ocr_image_invalid: '图片无法解码', ocr_image_too_large: '图片超过大小限制',
    ocr_pixel_limit_exceeded: '图片超过像素限制', ocr_format_invalid: '图片格式不受支持',
    ocr_image_size_mismatch: '上传内容不完整', ocr_content_missing: '尚未收到图片内容',
    ocr_upload_timeout: '图片上传超时', plugin_contract_changed: '识别配置已改变，请明确重试',
    plugin_not_ready: '识别插件未就绪，请核对插件状态后重试',
    plugin_resource_unhealthy: '识别插件资源不可用，请联系管理员核对',
    ocr_interrupted_unknown: '服务中断，结果未知，请明确重试', ocr_cancelled: '已取消',
    ocr_access_revoked: '账号权限已改变', ocr_deleted: '批次已删除',
    ocr_deadline_exceeded: '识别超过时限', ocr_worker_failed: '引擎识别失败',
    ocr_inference_failed: '模型推理失败', ocr_result_too_large: '识别结果超过大小限制',
    ocr_engine_busy: '引擎正在处理或清理上一张图片，请稍后重试',
    ocr_engine_revision_changed: '模型服务版本已改变，请联系管理员核对配置',
  };
  return <details className="ocr-failure">
    <summary>{Object.hasOwn(messages, code) ? messages[code] : '识别未完成'}<span className="visually-hidden">，查看错误代码</span></summary>
    <code>{code}</code>
  </details>;
}

export const attemptLabels = { queued: '排队', running: '识别中', succeeded: '完成', degraded: '完成，需复核', failed: '失败', cancelled: '已取消' };

const exportFormats = [{ extension: 'text', label: '文本' }, { extension: 'html', label: 'HTML' },
  { extension: 'json', label: 'JSON' }] as const;

function DocumentResult({ value, busy, download }: {
  value: OcrDocument; busy: boolean; download: (format: typeof exportFormats[number]['extension']) => void;
}) {
  const [mode, setMode] = useState<'structured' | 'text'>('structured');
  return <>
    {!!value.warnings.length && <p role="status">需复核：{value.warnings.join('、')}</p>}
    <div className="ocr-actions" role="group" aria-label="结果视图"><button className="control" aria-pressed={mode === 'structured'} onClick={() => setMode('structured')}>结构化结果</button>
      <button className="control" aria-pressed={mode === 'text'} onClick={() => setMode('text')}>纯文本</button>
      <FormatActions label="导出" formats={exportFormats} busy={busy} onChoose={download} />
    </div>
    {mode === 'text' && <pre className="ocr-document">{value.blocks.map(block => block.table
      ? Array.from({ length: block.table.rows }, (_, row) => block.table!.cells.filter(cell => cell.row === row).map(cell => cell.text).join('\t')).join('\n')
      : block.text).join('\n\n')}</pre>}
    <div className="ocr-document" hidden={mode !== 'structured'}>{value.blocks.map((block, index) => {
      if (!block.table) return <p key={index}>{block.text}</p>;
      const rows: (typeof block.table.cells)[] = Array.from({ length: block.table.rows }, () => []);
      for (const cell of block.table.cells) rows[cell.row].push(cell);
      return <table key={index}><tbody>{rows.map((cells, row) =>
        <tr key={row}>{cells.map(cell => {
          const Cell = cell.header ? 'th' : 'td';
          return <Cell key={cell.column} rowSpan={cell.rowspan} colSpan={cell.colspan}>{cell.text}</Cell>;
        })}</tr>)}</tbody></table>;
    })}</div>
    <details className="quiet-disclosure"><summary>原始模型输出与固定参数<Icon name="expand" /></summary>
      <p>耗时 {value.elapsed_seconds.toFixed(1)} 秒 · 结束原因 {value.finish_reason}</p>
      <p>模型修订：{value.model_revision}</p><p>运行修订：{value.runtime_revision}</p>
      <p>预处理：{value.preprocessing_revision}</p><pre>{value.parameters_json}</pre><pre>{value.raw_output}</pre>
    </details>
  </>;
}

export function OcrResult({ client, batchRef, image, reloadRequest, onUnavailable, isCurrent, onOpenLogs }: {
  client: BusinessWorkbenchApiClient; batchRef: string; image: OcrBatch['images'][number]; reloadRequest: number;
  onUnavailable: (batchRef: string, reason: BusinessWorkbenchApiError) => void;
  isCurrent: () => boolean;
  onOpenLogs?: (traceId: string, attemptedAt: string) => void;
}) {
  const [original, setOriginal] = useState('');
  const [attempts, setAttempts] = useState<(OcrAttemptPage & { selected: string }) | null>(null);
  const historyRequest = useRef<AbortController | null>(null);
  const [value, setValue] = useState<OcrDocument | null>(null);
  const resultRequest = useRef<AbortController | null>(null);
  const resultHeading = useRef<HTMLHeadingElement>(null);
  const [originalError, setOriginalError] = useState('');
  const [historyError, setHistoryError] = useState('');
  const [resultError, setResultError] = useState('');
  const [busy, setBusy] = useState(false);
  const [visible, setVisible] = useState(!document.hidden);
  const failure = useCallback((reason: unknown, showError: (message: string) => void, fallback: string) => {
    if (isOcrUnavailable(reason)) onUnavailable(batchRef, reason);
    else showError(reason instanceof Error ? reason.message : fallback);
  }, [batchRef, onUnavailable]);
  useEffect(() => {
    const changed = () => { setVisible(!document.hidden); if (document.hidden) { setValue(null); setOriginal(''); } };
    document.addEventListener('visibilitychange', changed);
    return () => document.removeEventListener('visibilitychange', changed);
  }, []);
  useEffect(() => {
    if (!visible) return;
    const controller = new AbortController(); let url = '';
    setOriginalError(''); setOriginal('');
    void client.ocrOriginal(batchRef, image.image_ref, controller.signal).then(blob => {
      if (!controller.signal.aborted) { url = URL.createObjectURL(blob); setOriginal(url); }
    }).catch(reason => { if (!controller.signal.aborted) failure(reason, setOriginalError, '读取原图失败。'); });
    return () => { controller.abort(); if (url) URL.revokeObjectURL(url); };
  }, [client, batchRef, image.image_ref, visible, reloadRequest, failure]);
  useEffect(() => {
    if (!visible) return;
    const controller = new AbortController();
    setHistoryError('');
    historyRequest.current = controller;
    void client.ocrAttempts(batchRef, image.image_ref, undefined, controller.signal).then(page => {
      if (controller.signal.aborted) return;
      setAttempts(previous => {
        // 新首页必须与已有记录相接，才能保留尾页而不跳过中间的尝试。
        const overlap = previous?.items.findIndex(item => item.attempt_ref === page.items.at(-1)?.attempt_ref) ?? -1;
        const next = previous && overlap >= 0
          ? { items: [...page.items, ...previous.items.slice(overlap + 1)], next_after_ref: previous.next_after_ref }
          : page;
        const selected = previous?.selected ?? '';
        return { ...next, selected: next.items.some(item => item.attempt_ref === selected) ? selected : next.items[0]?.attempt_ref ?? '' };
      });
    }).catch(reason => { if (!controller.signal.aborted) failure(reason, setHistoryError, '读取尝试失败。'); });
    return () => controller.abort();
  }, [client, batchRef, image.image_ref, image.latest_attempt?.state, image.latest_attempt?.attempt_ref, visible, reloadRequest, failure]);
  const chosen = attempts?.items.find(item => item.attempt_ref === attempts.selected);
  const latest = attempts?.items[0];
  function chooseAttempt(selected: string) {
    if (selected !== attempts?.selected) resultRequest.current?.abort();
    setAttempts(previous => previous && { ...previous, selected });
  }
  useEffect(() => {
    setValue(null); setResultError('');
    if (!visible || !chosen?.result_available) return;
    const controller = new AbortController();
    resultRequest.current = controller;
    void client.ocrResult(batchRef, image.image_ref, chosen.attempt_ref, controller.signal).then(result => {
      if (!controller.signal.aborted) setValue(result);
    }).catch(reason => { if (!controller.signal.aborted) failure(reason, setResultError, '读取结果失败。'); });
    return () => controller.abort();
  }, [client, batchRef, image.image_ref, chosen?.attempt_ref, chosen?.result_available, visible, reloadRequest, failure]);
  async function moreAttempts() {
    const afterRef = attempts?.next_after_ref, signal = historyRequest.current?.signal;
    if (!afterRef || signal?.aborted) return;
    setBusy(true); setHistoryError('');
    try {
      const page = await client.ocrAttempts(batchRef, image.image_ref, afterRef, signal);
      if (!signal?.aborted) setAttempts(previous => previous?.next_after_ref === afterRef
        ? { ...page, items: [...previous.items, ...page.items], selected: previous.selected } : previous);
    } catch (reason) { if (!signal?.aborted) failure(reason, setHistoryError, '读取历史失败。'); }
    finally { setBusy(false); }
  }
  async function download(format: 'text' | 'html' | 'json') {
    const signal = resultRequest.current?.signal;
    if (!chosen?.result_available || !signal || signal.aborted || document.hidden || !isCurrent()) return;
    setBusy(true); setResultError('');
    try {
      const blob = await client.ocrExport(batchRef, image.image_ref, chosen.attempt_ref, format, signal);
      if (signal.aborted || document.hidden || !isCurrent()) return;
      const url = URL.createObjectURL(blob), link = document.createElement('a');
      link.href = url; link.download = `ocr-${chosen.attempt_ref}.${format === 'text' ? 'txt' : format}`;
      link.click(); window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (reason) { if (!signal.aborted) failure(reason, setResultError, '导出失败。'); }
    finally { setBusy(false); }
  }
  const historical = chosen && latest && chosen.attempt_ref !== latest.attempt_ref;
  // 失败记录没有可对照的正文。切入时先显示完整原图，仍可手动放大。
  const previewKey = historical && !chosen.result_available ? chosen.attempt_ref + original : original;
  return <section className="ocr-comparison" aria-label="原图与识别结果对照">
    <OcrImagePreview key={previewKey} source={original} filename={image.filename} />
    <div className="ocr-result-column">
      <div className="ocr-column-heading"><h3 ref={resultHeading} tabIndex={-1}>{image.filename} · 识别结果</h3></div>
      {[originalError, historyError, resultError].map((message, index) => message && <p key={index} role="alert">{message}</p>)}
      {historical && <div className="ocr-actions" role="status">
        <span>正在查看历史识别<time dateTime={chosen.created_at}>{formatProjectTime(chosen.created_at)}</time></span>
        <button className="control" onClick={() => { resultHeading.current?.focus(); chooseAttempt(latest.attempt_ref); }}>查看最新识别</button>
      </div>}
      {chosen?.failure_code && <div role="status"><OcrFailure code={chosen.failure_code} /></div>}
      {value && <DocumentResult key={chosen?.attempt_ref} value={value} busy={busy} download={download} />}
      <details className="quiet-disclosure ocr-attempt-details"><summary>识别历史与诊断<Icon name="expand" /></summary>
        <label><span className="visually-hidden">选择识别记录</span><select className="field-control" value={attempts?.selected ?? ''} onChange={event => chooseAttempt(event.target.value)}>
          <option value="">尚无尝试</option>{attempts?.items.map(item => <option key={item.attempt_ref} value={item.attempt_ref}>
            {formatProjectTime(item.created_at, { compact: true })} · {attemptLabels[item.state]}</option>)}</select></label>
        {attempts?.next_after_ref && <button className="control" disabled={busy} onClick={() => void moreAttempts()}>更早的尝试</button>}
        {chosen && <>
          <OcrSelectionSummary selection={chosen.selection} />
          <div className="ocr-actions">
            <CopyTextButton text={chosen.attempt_ref} label="复制尝试编号" />
            {onOpenLogs && <button className="control"
              onClick={() => onOpenLogs(chosen.attempt_ref, chosen.finished_at ?? chosen.created_at)}>查看本次诊断</button>}
          </div>
        </>}
      </details>
    </div>
  </section>;
}
