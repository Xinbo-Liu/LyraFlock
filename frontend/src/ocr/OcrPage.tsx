/** 逐张上传批次图片，根据服务端记录展示单图状态及各图最新尝试的进度汇总。 */
import { ocrAvailabilityLabels } from '../api/responseErrors';
import { batchRecognition, supportsThinking, type RecognitionTask } from './recognition';
import { OcrReplacement, OcrUpload } from './OcrUpload';
import { Icon } from '../shared/Icon';
import { HelpPopover } from '../shared/HelpPopover';
import { PageLayout } from '../shared/PageLayout';
import { commonProjectDay, formatProjectClock, formatProjectTime } from '../shared/projectTime';
import { useCallback, useEffect, useRef, useState } from 'react';
import { BusinessWorkbenchApiClient, BusinessWorkbenchApiError, newOperationRef, type OcrBatch, type OcrBatchPage, type OcrQuota } from '../api/client';
import { attemptLabels, isOcrUnavailable, OcrFailure, OcrResult } from './OcrResult';
import './OcrPage.css';
import type { OcrBatchRequest, OcrModelOptions, OcrSelectionRequest } from '../api/client';
import { OcrSelectionSummary } from './OcrSelectionSummary';
import { UnsavedChangesGuard } from '../shared/UnsavedChangesGuard';
import type { NavigationGuard } from '../shared/workspaces';

const standaloneNavigation = (_guard: NavigationGuard | null) => {};

export function OcrPage({ client, administrator = false, onConfigure, registerNavigationGuard = standaloneNavigation, onOpenLogs }: {
  client: BusinessWorkbenchApiClient; administrator?: boolean; onConfigure?: () => void; registerNavigationGuard?: (guard: NavigationGuard | null) => void;
  onOpenLogs?: (traceId: string, attemptedAt: string) => void;
}) {
  const [quota, setQuota] = useState<OcrQuota | null>(null);
  const [models, setModels] = useState<OcrModelOptions | null>(null);
  const [modelError, setModelError] = useState('');
  const [modelRef, setModelRef] = useState('');
  const [mode, setMode] = useState<'off' | 'on' | null>(null);
  const [recognition, setRecognition] = useState<RecognitionTask>('auto');
  const selectable = models?.models.filter(item => batchRecognition(item.model));
  const model = selectable?.find(item => item.model.model_ref === (modelRef || models?.default_model))
    ?? (!modelRef ? selectable?.[0] : undefined);
  const features = model?.model.capabilities;
  const selection: OcrSelectionRequest | null = models && model && features
    && (recognition === 'auto' || features[recognition]) ? {
    ...(recognition !== 'auto' && { recognition }),
    configuration_revision: models.configuration_revision, model_ref: model.model.model_ref,
    mode: mode !== null && model.modes.includes(mode) ? mode : model.default_mode,
  } : null;
  const [history, setHistory] = useState<OcrBatchPage | null>(null);
  const [recycle, setRecycle] = useState(false);
  const [historyOpen, setHistoryOpen] = useState(false);
  const [batch, updateBatch] = useState<OcrBatch | null>(null);
  const selectedBatch = useRef('');
  const setBatch = useCallback((value: OcrBatch | null) => {
    selectedBatch.current = value?.batch_ref ?? ''; updateBatch(value);
  }, []);
  const polling = useRef<AbortController | null>(null);
  const [imageRef, updateImageRef] = useState('');
  const selectedImage = useRef('');
  const setImageRef = useCallback((ref: string) => { selectedImage.current = ref; updateImageRef(ref); }, []);
  const [detailReload, setDetailReload] = useState(0);
  const [files, setFiles] = useState<File[]>([]);
  const pendingRequest = useRef<OcrBatchRequest | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [stage, setStage] = useState('');
  const [visible, setVisible] = useState(!document.hidden);
  const generation = useRef(0);
  const refreshSequence = useRef(0);
  const transfer = useRef<AbortController | null>(null);
  const unavailable = useCallback((ref: string, reason: BusinessWorkbenchApiError) => {
    if (reason.status !== 403 && selectedBatch.current !== ref) return;
    generation.current++; polling.current?.abort(); transfer.current?.abort();
    setBatch(null); setImageRef(''); setBusy(false); setStage(''); setError(reason.message);
    if (reason.status === 403) { setHistory(null); setQuota(null); }
  }, [setBatch, setImageRef]);
  const refresh = useCallback(async (signal?: AbortSignal) => {
    const current = generation.current, sequence = ++refreshSequence.current, ref = selectedBatch.current;
    const isActive = () => current === generation.current && !signal?.aborted;
    const isCurrent = () => isActive() && sequence === refreshSequence.current;
    const observeFailure = (reason: unknown): never => {
      if (isActive() && isOcrUnavailable(reason) && reason.status === 403) unavailable(ref, reason);
      throw reason;
    };
    try {
      const [page, capacity, options] = await Promise.all([
        client.ocrBatches(recycle, undefined, signal).catch(observeFailure), client.ocrQuota(signal).catch(observeFailure),
        client.ocrModels(signal).catch(reason => {
          if (isCurrent()) setModelError(reason instanceof Error ? reason.message : '无法读取可用模型');
          if (isActive() && isOcrUnavailable(reason)) unavailable(ref, reason);
          return null;
        }),
      ]);
      if (isCurrent()) { setHistory(page); setQuota(capacity); setModels(options); if (options) setModelError(''); }
    } catch (reason) {
      if (isCurrent()) {
        if (isOcrUnavailable(reason) && reason.status === 404) unavailable(ref, reason);
        throw reason;
      }
    }
  }, [client, recycle, unavailable]);
  useEffect(() => {
    const controller = new AbortController(); generation.current++;
    setBatch(null); setImageRef(''); setHistory(null); setError('');
    void refresh(controller.signal).catch(reason => {
      if (!controller.signal.aborted) setError(reason instanceof Error ? reason.message : '读取历史失败。');
    });
    return () => { generation.current++; controller.abort(); transfer.current?.abort(); };
  }, [refresh]);
  useEffect(() => {
    const changed = () => setVisible(!document.hidden);
    document.addEventListener('visibilitychange', changed);
    return () => document.removeEventListener('visibilitychange', changed);
  }, []);
  const active = batch?.images.some(image => image.latest_attempt?.state === 'queued' || image.latest_attempt?.state === 'running');
  useEffect(() => {
    if (busy || !visible || !active || !batch || recycle) return;
    const controller = new AbortController(); const ref = batch.batch_ref, current = generation.current;
    polling.current = controller;
    const poll = async () => {
      try {
        const value = await client.ocrBatch(ref, false, controller.signal);
        if (!controller.signal.aborted) {
          if (selectedBatch.current === ref) setBatch(value);
          // 终态会结束轮询 effect；历史刷新仍属于当前页面。
          if (!value.images.some(image => ['queued', 'running'].includes(image.latest_attempt?.state ?? '')))
            void refresh().catch(reason => {
              if (current === generation.current) setError(reason instanceof Error ? reason.message : '读取历史失败。');
            });
        }
      } catch (reason) {
        if (!controller.signal.aborted) {
          if (isOcrUnavailable(reason)) unavailable(ref, reason);
          else setError(reason instanceof Error ? reason.message : '进度读取失败，请刷新。');
        }
      }
    };
    const timer = window.setTimeout(() => void poll(), 2000);
    return () => {
      controller.abort(); window.clearTimeout(timer);
      if (polling.current === controller) polling.current = null;
    };
  }, [client, visible, active, batch, recycle, refresh, busy, setBatch, unavailable]);

  async function action(operation: (isCurrent: () => boolean) => Promise<void>, ref?: string) {
    if (busy) return;
    const current = generation.current, isCurrent = () => current === generation.current;
    polling.current?.abort();
    setBusy(true); setError('');
    try { await operation(isCurrent); }
    catch (reason) {
      if (isCurrent()) {
        if (isOcrUnavailable(reason)) unavailable(ref ?? selectedBatch.current, reason);
        setError(reason instanceof Error ? reason.message : '操作失败，请刷新后重试。');
      }
    }
    finally { if (isCurrent()) { setBusy(false); setStage(''); } }
  }
  async function open(ref: string) {
    await action(async isCurrent => {
      const value = await client.ocrBatch(ref, recycle);
      if (isCurrent()) { setBatch(value); setImageRef(value.images.find(image => image.state === 'ready')?.image_ref ?? ''); }
    }, ref);
  }
  async function submitFiles() {
    if (!files.length) return;
    await action(async () => {
      if (!pendingRequest.current) {
        if (!quota || !selection || model?.availability !== 'ready') return;
        if (files.length > quota.max_images || files.some(file => !quota.media_types.includes(file.type)
          || file.size <= 0 || file.size > quota.max_image_bytes)) throw new Error('图片数量、格式或大小超出当前限制。');
        pendingRequest.current = { ...selection, request_ref: newOperationRef(),
          images: files.map(file => ({ filename: file.name,
            media_type: file.type as OcrBatchRequest['images'][number]['media_type'], size_bytes: file.size })) };
      }
      setStage('建立批次');
      const controller = new AbortController(); transfer.current = controller;
      let created = await client.ocrCreate(pendingRequest.current).catch(reason => {
        // 原请求查重后的输入、选择或容量拒绝尚未创建批次；读取、传输与结果未知仍保留原请求。
        if (!controller.signal.aborted && reason instanceof BusinessWorkbenchApiError
          && ['ocr_input_limits_invalid', 'ocr_configuration_conflict', 'ocr_selection_invalid', 'ocr_quota_exceeded'].includes(reason.code)) {
          pendingRequest.current = null; transfer.current = null;
        }
        throw reason;
      });
      if (controller.signal.aborted) return;
      setBatch(created); setImageRef('');
      const failures: string[] = [];
      for (let index = 0; index < created.images.length; index++) {
        if (created.images[index].state !== 'pending' || created.submitted_at) continue;
        setStage(`上传 ${index + 1} / ${files.length}`);
        try { await client.ocrUpload(created.batch_ref, created.images[index].image_ref, files[index], controller.signal); }
        catch (reason) {
          if (controller.signal.aborted || isOcrUnavailable(reason)) throw reason;
          failures.push(`${files[index].name}：${reason instanceof Error ? reason.message : '上传失败'}`);
        }
      }
      if (controller.signal.aborted) return;
      setStage('提交识别'); created = await client.ocrSubmit(created.batch_ref);
      if (controller.signal.aborted) return;
      setBatch(created); setImageRef(created.images.find(image => image.state === 'ready')?.image_ref ?? '');
      setFiles([]); transfer.current = null; pendingRequest.current = null;
      if (failures.length) setError(failures.join('；'));
      await refresh();
    });
  }
  const inputLocked = busy || pendingRequest.current !== null;
  const modelInBatchDetails = batch !== null && files.length === 0;
  const selected = batch?.images.find(image => image.image_ref === imageRef);
  const completed = batch?.images.filter(image => ['succeeded', 'degraded'].includes(image.latest_attempt?.state ?? '')).length ?? 0;
  const modelControls = (
    <>
    {modelError && modelError !== error && <p className="ocr-model-warning" role="alert">{modelError}</p>}
    <div className="ocr-model-selection">
      <label className="field">{modelInBatchDetails ? '重新识别模型' : '识别模型'}<select className="field-control" disabled={inputLocked || !selectable?.length} value={model?.model.model_ref ?? ''}
        onChange={event => { if (inputLocked) return; setModelRef(event.target.value); setRecognition('auto'); setMode(models?.models.find(
          item => item.model.model_ref === event.target.value)?.default_mode ?? 'off'); }}>
        {!models && <option value="">{modelError ? '暂无可用模型' : '读取模型中'}</option>}{models && !selectable?.length && <option value="">没有可用的文字或表格识别能力</option>}{selectable?.map(item => <option key={item.model.model_ref}
          value={item.model.model_ref} disabled={item.availability !== 'ready'}>{item.model.title}
          {item.availability !== 'ready' && `（${ocrAvailabilityLabels[item.availability]}）`}</option>)}
      </select></label>
      {features && <label className="field">识别内容<select className="field-control" disabled={inputLocked}
        value={recognition} onChange={event => {
          const task = event.target.value;
          if (!inputLocked && (task === 'auto' || task === 'text' || task === 'table')) setRecognition(task);
        }}>
        <option value="auto">{features.text && features.table ? '文字与表格' : features.text ? '文字识别' : '表格提取'}</option>
        {features.text && features.table && <><option value="text">仅文字</option><option value="table">仅表格</option></>}
      </select></label>}
      {supportsThinking(features) && <label className="field">思考模式<select className="field-control" disabled={inputLocked}
        value={selection?.mode ?? 'off'} onChange={event => {
          if (inputLocked) return;
          setMode(event.target.value === 'on' ? 'on' : 'off');
        }}>{model?.modes.map(value => <option key={value} value={value}>{value === 'off' ? '关闭' : '开启'}</option>)}</select></label>}
    </div>
    </>
  );
  const recent = (historyOpen || recycle ? history?.items : history?.items.slice(0, 5)) ?? [];
  const sharedDay = commonProjectDay(recent.map(item => item.created_at));
  const historyPanel = (recycle || historyOpen || !batch && Boolean(history?.items.length)) && <section className="ocr-history">
    {recycle ? <div className="help-label"><h2>已删除批次</h2>
      <HelpPopover label="OCR 回收站说明">删除后七天内可恢复；回收站计入容量。恢复不会自动重新识别。</HelpPopover>
    </div> : <h2>{historyOpen ? '历史批次' : '最近批次'}</h2>}
    {sharedDay && <p className="ocr-day">{sharedDay} · 上海时间</p>}
    {history?.items.length === 0 && <p className="ocr-no-history" role="status">{recycle ? '回收站中没有可恢复的批次。' : '暂无批次。提交图片后，可在这里查看识别进度。'}</p>}
    {recent.map(item => {
      const unstarted = item.image_count - item.active_count - item.completed_count - item.failed_count;
      return <button className="control" key={item.batch_ref} disabled={busy} aria-pressed={batch?.batch_ref === item.batch_ref}
        onClick={() => void open(item.batch_ref)}>
        <span className="ocr-when"><time dateTime={item.created_at} title={formatProjectTime(item.created_at, { precision: 'second' })}>
          {sharedDay ? formatProjectClock(item.created_at) : formatProjectTime(item.created_at, { precision: 'second' })}
        </time><span>共 {item.image_count} 张</span></span>
        <span className="ocr-counts">
          {item.active_count > 0 && <span>排队或识别中 {item.active_count}</span>}
          {item.completed_count > 0 && <span>完成 {item.completed_count}</span>}
          {unstarted > 0 && <span>未开始识别 {unstarted}</span>}
          {item.failed_count > 0 && <span className="ocr-issues">失败或取消 {item.failed_count}</span>}
        </span></button>;
    })}
    {history?.next_after_ref && <button className="control" disabled={busy} onClick={() => void action(async () => {
      if (!recycle) setHistoryOpen(true);
      const afterRef = history.next_after_ref!, current = generation.current;
      const page = await client.ocrBatches(recycle, afterRef);
      if (current === generation.current) setHistory(previous => previous?.next_after_ref === afterRef
        ? { ...page, items: [...previous.items, ...page.items] } : previous);
    })}>更早的批次</button>}
  </section>;
  return <PageLayout className="ocr-page" title="图片 OCR"
    help={<><p>识别图片中的文字与表格，数字保留模型原始字符串，请对照原图复核。</p><p>不支持 PDF、跨图拼接或 Excel 重建。提交后固定本批次的模型和参数。</p></>}
    actions={<div className="ocr-actions">
      {batch && !recycle && <button className="control ocr-new" disabled={busy} onClick={() => { setHistoryOpen(false); setBatch(null); setImageRef(''); }}>新建识别</button>}
      <button className="control" disabled={busy} aria-expanded={historyOpen} onClick={() => { setRecycle(false); setHistoryOpen(value => !value); }}><Icon name="history" />识别历史</button>
      <button className="control" disabled={busy} aria-pressed={recycle} onClick={() => { setHistoryOpen(false); setRecycle(value => !value); }}>OCR 回收站</button>
      <button className="control" disabled={busy} onClick={() => void action(async isCurrent => { await refresh();
        if (batch && isCurrent()) {
          const value = await client.ocrBatch(batch.batch_ref, recycle);
          if (isCurrent()) { setBatch(value); setDetailReload(value => value + 1); }
        } })}>刷新</button>
    </div>}>
    <UnsavedChangesGuard dirty={files.length > 0} busy={busy} title="图片 OCR" registerNavigationGuard={registerNavigationGuard} />
    {stage && <p role="status">{stage}</p>}{error && <p className="error-banner" role="alert">{error}</p>}
    {!recycle && (modelError || (models && !selectable?.length)) && <div className="notice" role="status">
      {administrator ? <>请在内部工具中核对图片 OCR 是否启用、是否有可用的识别模型。
        {onConfigure && <button className="control" disabled={busy} onClick={onConfigure}>打开内部工具</button>}</>
        : '暂时无法新建识别。可刷新重试，仍不可用时请联系平台管理员。'}
    </div>}
    {!recycle && models && model && model.availability !== 'ready' && <div className="notice" role="status">
      {administrator ? <>
        <span>所选引擎上次检测未就绪。服务恢复后可重新应用已保存的 OCR 配置，所选图片和已有结果会保留。</span>
        <button className="control" disabled={inputLocked || Boolean(active)} onClick={() => void action(async isCurrent => {
          setStage('正在重新检测 OCR 引擎');
          const result = await client.applyPluginConfiguration('ocr', models.configuration_revision);
          if (!isCurrent()) return;
          await refresh();
          if (isCurrent() && result.application_status === 'unavailable')
            setError('配置暂未应用，请从内部工具核对运行状态。');
        })}>重新检测 OCR</button>
      </> : '所选引擎上次检测未就绪。服务恢复后请平台管理员重新检测 OCR，再点“刷新”。'}
    </div>}
    <div className="ocr-start-grid" data-history={historyOpen || undefined}>
      {historyOpen && historyPanel}
      {!recycle && !modelInBatchDetails && <OcrUpload files={files} quota={quota} disabled={inputLocked} onChange={setFiles} settings={modelControls}>
        <div className="ocr-upload-footer">
          {quota && <span className="muted">已用 {(quota.account_used_bytes / 1024 ** 2).toFixed(1)} / {(quota.account_limit_bytes / 1024 ** 2).toFixed(0)} MiB</span>}
          <button className="control control--primary" disabled={busy || !files.length
            || !pendingRequest.current && (!quota || !selection || model?.availability !== 'ready')} onClick={() => void submitFiles()}>上传并识别</button>
        </div>
        {pendingRequest.current && !busy && <p role="status">本次提交尚未确认，请继续上传并识别；文件和模型已固定。</p>}
      </OcrUpload>}
      {!historyOpen && historyPanel}
    </div>
    {batch && <section className="ocr-batch-detail" aria-label="批次详情">
      <div className="ocr-batch-heading">
        <h2>批次 · 已完成 {completed} / {batch.images.length}</h2>
        <details className="quiet-disclosure ocr-batch-parameters"><summary>批次配置<Icon name="expand" /></summary><OcrSelectionSummary selection={batch.selection} /></details>
      </div>
      {!recycle && modelInBatchDetails && modelControls}
      <div className="ocr-actions">{recycle ? <><span>可恢复至 {batch.recover_until ? formatProjectTime(batch.recover_until) : "—"}</span><button className="control control--primary" disabled={busy} onClick={() => void action(async isCurrent => {
        await client.ocrRestore(batch.batch_ref);
        if (isCurrent()) { setBatch(null); await refresh(); }
      })}>恢复批次</button></> : <>
        {!batch.submitted_at && <button className="control control--primary" disabled={busy} onClick={() => void action(async isCurrent => {
          const value = await client.ocrSubmit(batch.batch_ref);
          if (isCurrent()) { setBatch(value); await refresh(); }
        })}>提交已上传图片</button>}
        {active && <button className="control" disabled={busy} onClick={() => void action(async isCurrent => {
          await client.ocrCancel(batch.batch_ref);
          if (!isCurrent()) return;
          const value = await client.ocrBatch(batch.batch_ref);
          if (isCurrent()) { setBatch(value); await refresh(); }
        })}>取消未完成识别</button>}
        <button className="control control--danger" disabled={busy} onClick={() => void action(async isCurrent => {
          await client.ocrDelete(batch.batch_ref);
          if (isCurrent()) { setBatch(null); setImageRef(''); await refresh(); }
        })}>移入回收站</button></>}</div>
      <ul className="ocr-images" aria-label="本批图片与识别状态">{batch.images.map(image => <li key={image.image_ref}>
        <button className="control" disabled={busy || recycle || image.state !== 'ready'} aria-pressed={!recycle && imageRef === image.image_ref}
          onClick={() => setImageRef(image.image_ref)}>{image.filename}</button>
        <span className="status-pill" data-state={image.latest_attempt?.state ?? image.state}>{image.latest_attempt ? attemptLabels[image.latest_attempt.state] : image.state === 'ready' ? '已上传' : image.state === 'failed' ? '上传失败' : '等待上传'}</span>
        <OcrFailure code={image.latest_attempt?.failure_code ?? image.failure_code} />
        <div className="ocr-image-actions">
          {!recycle && image.state === 'failed' && !inputLocked && !files.length && quota &&
            <OcrReplacement name={image.filename} quota={quota} onSelect={file => {
              setError(''); setFiles([file]); setImageRef(''); setBatch(null);
            }} />}
          {!recycle && image.state === 'ready' && ['failed', 'cancelled'].includes(image.latest_attempt?.state ?? '') &&
            <button className="control" disabled={busy} onClick={() => void action(async isCurrent => {
              const value = await client.ocrRetry(batch.batch_ref, image.image_ref);
              if (isCurrent()) { setBatch(value); await refresh(); }
            })}>按原配置重试</button>}
          {!recycle && image.state === 'ready' && ['succeeded', 'degraded', 'failed', 'cancelled'].includes(image.latest_attempt?.state ?? '') &&
            <button className="control control--quiet" disabled={busy || !selection || model?.availability !== 'ready'} onClick={() => void action(async isCurrent => {
              if (!selection) return;
              const value = await client.ocrRecognize(batch.batch_ref, image.image_ref, selection);
              if (isCurrent()) { setBatch(value); setDetailReload(value => value + 1); await refresh(); }
            })}>按所选配置识别</button>}
        </div>
      </li>)}</ul>
      {selected && !recycle && <OcrResult key={`${batch.batch_ref}/${selected.image_ref}`} client={client} batchRef={batch.batch_ref}
        image={selected} reloadRequest={detailReload} onUnavailable={unavailable} onOpenLogs={onOpenLogs}
        isCurrent={() => selectedBatch.current === batch.batch_ref && selectedImage.current === selected.image_ref} />}
    </section>}
  </PageLayout>;
}
