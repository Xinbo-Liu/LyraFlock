/** 验证批量失败隔离、可见性轮询、历史分页及结构化表格的浏览器边界。 */
// @vitest-environment jsdom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { BusinessWorkbenchApiClient, BusinessWorkbenchApiError, type OcrAttemptPage, type OcrBatch, type OcrBatchPage, type OcrDocument, type OcrQuota, type OcrSelection } from '../api/client';
import { OcrPage } from './OcrPage';
import { OcrResult } from './OcrResult';

const selection: OcrSelection = { configuration_revision: 1, mode: 'off',
  model: { model_ref: 'native', title: '专用 OCR', adapter: 'unlimited', model_id: 'Unlimited-OCR-2',
    model_revision: 'a'.repeat(40), runtime_revision: 'b'.repeat(64), deployment_revision: 'c'.repeat(64),
    preprocessing_revision: 'native-v1', capabilities: { text: true, table: true, visual_question: false,
      template_profile: 'standard', structured_output: false } },
  parameters: { adapter: 'unlimited', max_crops: 16, max_new_tokens: 16384, max_page_tokens: 0, timeout_seconds: 600 } };

beforeEach(() => { vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:pending'); vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {}); vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true); vi.spyOn(document, 'hidden', 'get').mockReturnValue(false); });
afterEach(() => { vi.useRealTimers(); vi.restoreAllMocks(); vi.unstubAllGlobals(); document.body.replaceChildren(); });

function batch(): OcrBatch {
  return { selection, batch_ref: 'batch', created_at: '2026-11-07T00:00:00Z', submitted_at: null, deleted_at: null,
    recover_until: null, cancelled: false, images: ['first', 'second'].map(ref => ({ image_ref: ref, filename: `${ref}.png`,
      media_type: 'image/png', size_bytes: 3, width: null, height: null, state: 'pending', failure_code: null, latest_attempt: null })) };
}
function mount() {
  const host = document.createElement('div'); document.body.append(host);
  return { host, root: createRoot(host), button: (label: string) => [...host.querySelectorAll('button')].find(item => item.textContent === label)! };
}
async function chooseFiles(host: HTMLElement, files: File[]) {
  const input = host.querySelector<HTMLInputElement>('input[type="file"]')!;
  Object.defineProperty(input, 'files', { configurable: true, value: files });
  await act(async () => input.dispatchEvent(new Event('change', { bubbles: true })));
  return input;
}
function clientFixture() {
  const client = new BusinessWorkbenchApiClient();
  vi.spyOn(client, 'ocrOriginal').mockResolvedValue(new Blob(['image'], { type: 'image/png' }));
  vi.spyOn(client, 'ocrAttempts').mockResolvedValue({ items: [], next_after_ref: null });
  vi.spyOn(client, 'ocrModels').mockResolvedValue({ configuration_revision: 1, default_model: 'native',
    models: [{ model: selection.model, parameters: selection.parameters, modes: ['off'], default_mode: 'off', availability: 'ready' }],
    deployed_models: [selection.model] });
  vi.spyOn(client, 'ocrQuota').mockResolvedValue({ account_used_bytes: 0, account_limit_bytes: 5 * 1024 ** 3,
    max_images: 20, max_image_bytes: 10 * 1024 ** 2, max_pixels: 20000000, media_types: ['image/png', 'image/jpeg'] });
  vi.spyOn(client, 'ocrBatches').mockResolvedValue({ items: [], next_after_ref: null });
  return client;
}
function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((accept, fail) => { resolve = accept; reject = fail; });
  return { promise, resolve, reject };
}

it('停用时显示一次历史提示，刷新后重新提供识别模型', async () => {
  const client = clientFixture();
  const notice = '图片 OCR 已停用，历史记录仍可查看。';
  vi.mocked(client.ocrModels).mockRejectedValueOnce(new Error(notice));
  const { host, root, button } = mount();
  try {
    await act(async () => root.render(<OcrPage client={client} />));
    expect(host.querySelector('[role=alert]')?.textContent).toBe(notice);
    expect(host.textContent).toContain('暂无可用模型');
    expect(host.textContent).toContain('仍不可用时请联系平台管理员');
    expect(host.textContent?.split(notice)).toHaveLength(2);
    expect(host.textContent).not.toContain('读取模型中');
    expect(button('识别历史').disabled).toBe(false);
    await act(async () => button('刷新').click());
    expect(host.textContent).not.toContain(notice);
    expect(host.textContent).not.toContain('仍不可用时请联系平台管理员');
    expect(host.querySelector<HTMLSelectElement>('.ocr-model-selection select')?.value).toBe('native');
  } finally { await act(async () => root.unmount()); }
});

it.each([false, true])('按需启动后仅管理员可用当前修订重新探测，保留文件且不自动提交（管理员 %s）', async administrator => {
  const { host, root, button } = mount();
  const client = clientFixture();
  const unavailable = { configuration_revision: 7, default_model: 'native',
    models: [{ model: selection.model, parameters: selection.parameters, modes: ['off' as const],
      default_mode: 'off' as const, availability: 'ocr_engine_unavailable' as const }], deployed_models: [selection.model] };
  vi.mocked(client.ocrModels).mockResolvedValueOnce(unavailable).mockResolvedValue({
    ...unavailable, models: [{ ...unavailable.models[0], availability: 'ready' }]
  });
  const apply = vi.spyOn(client, 'applyPluginConfiguration').mockResolvedValue({
    plugin_id: 'ocr', revision: 7, created_at: '2026-11-11T00:00:00Z', modified_by: 'admin', application_status: 'submitted',
    configuration: { kind: 'ocr', enabled: true, default_model: 'native', models: [
      { model_ref: 'native', enabled: true, parameters: { adapter: 'unlimited', timeout_seconds: 120, max_crops: 4, max_new_tokens: 2048 } }
    ] }
  });
  const saving = vi.spyOn(client, 'updateOcrActivation');
  const submit = vi.spyOn(client, 'ocrSubmit');
  try {
    await act(async () => root.render(<OcrPage client={client} administrator={administrator} />));
    await chooseFiles(host, [new File(['png'], '星图.png', { type: 'image/png' })]);
    expect(button('上传并识别').disabled).toBe(true);
    expect(apply).not.toHaveBeenCalled();
    if (administrator) {
      await act(async () => button('重新检测 OCR').click());
      expect(apply).toHaveBeenCalledExactlyOnceWith('ocr', 7);
    } else {
      expect(button('重新检测 OCR')).toBeUndefined();
      expect(host.textContent).toContain('平台管理员');
      await act(async () => button('刷新').click());
      expect(apply).not.toHaveBeenCalled();
    }
    expect(host.textContent).toContain('星图.png');
    expect(button('重新检测 OCR')).toBeUndefined();
    expect(button('上传并识别').disabled).toBe(false);
    expect(submit).not.toHaveBeenCalled();
    expect(saving).not.toHaveBeenCalled();
  } finally { await act(async () => root.unmount()); }
});

it('配额说明随视口重排，移开焦点或切入批次详情时收起', async () => {
  const client = clientFixture(), pending = deferred<OcrBatch>(), value = batch();
  vi.mocked(client.ocrBatches).mockResolvedValue({ items: [{ batch_ref: value.batch_ref, created_at: value.created_at,
    deleted_at: null, image_count: 2, active_count: 0, completed_count: 0, failed_count: 0 }], next_after_ref: null });
  vi.spyOn(client, 'ocrBatch').mockReturnValue(pending.promise);
  const { host, root } = mount();
  const width = vi.spyOn(document.documentElement, 'clientWidth', 'get').mockReturnValue(1280);
  try {
    await act(async () => root.render(<OcrPage client={client} />));
    expect(host.querySelector('.ocr-counts')?.textContent).toBe('未开始识别 2');
    const trigger = host.querySelector<HTMLButtonElement>('.ocr-drop-zone button[aria-label="上传限制"]')!;
    const note = () => document.querySelector('[role="note"]');
    expect(trigger.getAttribute('aria-expanded')).toBe('false');
    expect(note()).toBeNull();

    await act(async () => trigger.click());
    await act(async () => host.dispatchEvent(new Event('scroll')));
    await act(async () => window.dispatchEvent(new Event('resize')));
    expect(trigger.getAttribute('aria-expanded')).toBe('true');
    expect(note()?.textContent).toMatch(/^每批最多 20 张，单张最多 10 MiB/);
    expect(note()?.textContent).toContain('容量包含回收站和预留空间');

    width.mockReturnValue(390);
    await act(async () => window.dispatchEvent(new Event('resize')));
    expect(note()?.textContent).toContain('容量包含回收站和预留空间');
    await act(async () => trigger.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab', bubbles: true })));
    expect(trigger.getAttribute('aria-expanded')).toBe('false');
    expect(note()).toBeNull();

    await act(async () => host.querySelector<HTMLButtonElement>('.ocr-history button')!.click());
    await act(async () => trigger.click());
    expect(note()).not.toBeNull();
    await act(async () => pending.resolve(value));
    expect(host.querySelector('[aria-label="批次详情"]')).not.toBeNull();
    expect(note()).toBeNull();
  } finally { await act(async () => root.unmount()); }
});

it('创建拒绝后可重选，单图失败不阻断同批次，未知提交保留原请求引用', async () => {
  const client = clientFixture(), created = batch();
  created.selection = { ...selection, mode: 'on', model: { ...selection.model,
    model_ref: 'vision', title: '视觉模型', adapter: 'vision_chat', model_id: 'image-model',
    capabilities: { text: true, table: true, visual_question: true, template_profile: 'thinking', structured_output: true } },
    parameters: { adapter: 'vision_chat', max_output_tokens: 1024, timeout_seconds: 180, temperature: 0.2, top_p: 1 } };
  vi.mocked(client.ocrModels).mockResolvedValue({ configuration_revision: 1, default_model: 'vision',
    models: [{ model: created.selection.model, parameters: created.selection.parameters,
      modes: ['off', 'on'], default_mode: 'on', availability: 'ready' }], deployed_models: [created.selection.model] });
  const create = vi.spyOn(client, 'ocrCreate').mockRejectedValueOnce(new BusinessWorkbenchApiError(
    'OCR 配置已更新，请刷新后重新选择模型。', 'ocr_configuration_conflict', '', 409)).mockResolvedValue(created);
  const upload = vi.spyOn(client, 'ocrUpload').mockImplementation(async (_batch, image) => {
    if (image === 'first') throw new Error('坏图');
  });
  const completed: OcrBatch = { ...created, submitted_at: created.created_at,
    images: created.images.map(image => ({ ...image, state: 'failed', failure_code: 'ocr_image_invalid' })) };
  const submit = vi.spyOn(client, 'ocrSubmit').mockRejectedValueOnce(new Error('暂时不可用')).mockResolvedValue(completed);
  const { host, root, button } = mount();
  try {
    await act(async () => root.render(<OcrPage client={client} />));
    const mode = [...host.querySelectorAll('label')].find(label => label.textContent?.startsWith('思考模式'))!
      .querySelector('select')!;
    expect(mode.value).toBe('on');
    const files = [new File(['one'], 'first.png', { type: 'image/png' }), new File(['two'], 'second.png', { type: 'image/png' })];
    const input = await chooseFiles(host, files);
    await act(async () => button('上传并识别').click());
    expect(create.mock.calls[0][0]).toMatchObject({ configuration_revision: 1, model_ref: 'vision', mode: 'on' });
    expect(upload).not.toHaveBeenCalled(); expect(submit).not.toHaveBeenCalled();
    expect(mode.disabled).toBe(false); expect(input.disabled).toBe(false);
    expect(host.textContent).not.toContain('本次提交尚未确认');
    vi.mocked(client.ocrModels).mockResolvedValue({ configuration_revision: 2, default_model: 'vision',
      models: [{ model: created.selection.model, parameters: created.selection.parameters,
        modes: ['off', 'on'], default_mode: 'on', availability: 'ready' }], deployed_models: [created.selection.model] });
    await act(async () => button('刷新').click());
    await act(async () => button('上传并识别').click());
    expect(create.mock.calls[1][0]).toMatchObject({ configuration_revision: 2, model_ref: 'vision', mode: 'on' });
    expect(create.mock.calls[1][0].request_ref).not.toBe(create.mock.calls[0][0].request_ref);
    expect(upload.mock.calls.map(call => call[1])).toEqual(['first', 'second']); expect(submit).toHaveBeenCalledWith('batch');
    expect(host.textContent).toContain('暂时不可用');
    expect(mode.disabled).toBe(true);
    expect(input.disabled).toBe(true);
    expect(host.querySelector<HTMLButtonElement>('[aria-label="移除 first.png"]')!.disabled).toBe(true);
    // 已受理响应丢失后，当前目录和输入限制不能阻止按原身份查重。
    vi.mocked(client.ocrModels).mockResolvedValueOnce({ configuration_revision: 3, default_model: 'vision',
      models: [], deployed_models: [created.selection.model] });
    vi.mocked(client.ocrQuota).mockResolvedValueOnce({ account_used_bytes: 0, account_limit_bytes: 5 * 1024 ** 3,
      max_images: 1, max_image_bytes: 1, max_pixels: 20000000, media_types: ['image/jpeg'] });
    vi.spyOn(client, 'ocrBatch').mockResolvedValueOnce(completed);
    create.mockResolvedValueOnce(completed);
    await act(async () => button('刷新').click());
    expect(button('上传并识别').disabled).toBe(false);
    await act(async () => button('上传并识别').click());
    expect(create.mock.calls[1][0]).toEqual(create.mock.calls[2][0]);
    expect(upload).toHaveBeenCalledTimes(2);
    expect(host.textContent).toContain('图片无法解码');
    await act(async () => button('新建识别').click());
    const nextMode = [...host.querySelectorAll('label')].find(label => label.textContent?.startsWith('思考模式'))!.querySelector('select')!;
    await act(async () => {
      nextMode.value = 'off'; nextMode.dispatchEvent(new Event('change', { bubbles: true }));
    });
    await chooseFiles(host, files);
    await act(async () => button('上传并识别').click());
    expect(create.mock.calls[3][0]).toMatchObject({ model_ref: 'vision', mode: 'off' });
    expect(create.mock.calls[3][0].request_ref).not.toBe(create.mock.calls[2][0].request_ref);
  } finally { await act(async () => root.unmount()); }
});

it('坏图修正只上传单张新图片，保留原批次和已识别项', async () => {
  const client = clientFixture(), original = batch(), next = batch();
  next.batch_ref = 'replacement';
  next.images = [{ ...next.images[0], image_ref: 'corrected', filename: 'fixed.png' }];
  const originalResult: OcrBatch = { ...original, submitted_at: original.created_at, images: [
    { ...original.images[0], state: 'failed', failure_code: 'ocr_image_invalid' },
    { ...original.images[1], state: 'ready' },
  ] };
  const create = vi.spyOn(client, 'ocrCreate').mockResolvedValueOnce(original).mockResolvedValueOnce(next);
  const upload = vi.spyOn(client, 'ocrUpload').mockRejectedValueOnce(new Error('图片无法解码')).mockResolvedValue(undefined);
  const submit = vi.spyOn(client, 'ocrSubmit').mockResolvedValueOnce(originalResult)
    .mockResolvedValueOnce({ ...next, submitted_at: next.created_at });
  const retry = vi.spyOn(client, 'ocrRetry');
  const { host, root, button } = mount();
  try {
    await act(async () => root.render(<OcrPage client={client} />));
    await chooseFiles(host, original.images.map(item => new File(['img'], item.filename, { type: 'image/png' })));
    await act(async () => button('上传并识别').click());
    expect(host.querySelectorAll('.ocr-images input[type=file]')).toHaveLength(1);
    expect(button('单独重选图片').closest('li')?.textContent).toContain('first.png');
    await chooseFiles(host, [new File(['!'], 'bad.txt', { type: 'text/plain' })]);
    expect(host.textContent).toContain('格式或大小不符合');
    expect(create).toHaveBeenCalledTimes(1);
    const fixed = new File(['png'], 'fixed.png', { type: 'image/png' });
    await chooseFiles(host, [fixed]);
    expect(host.textContent).toContain('1 张待提交');
    await act(async () => button('上传并识别').click());
    expect(create.mock.calls[1][0].images).toEqual([{ filename: 'fixed.png', media_type: 'image/png', size_bytes: 3 }]);
    expect(create.mock.calls[1][0].request_ref).not.toBe(create.mock.calls[0][0].request_ref);
    expect(upload.mock.calls.map(call => call[1])).toEqual(['first', 'second', 'corrected']);
    expect(submit.mock.calls.map(call => call[0])).toEqual(['batch', 'replacement']);
    expect(retry).not.toHaveBeenCalled();
  } finally { await act(async () => root.unmount()); }
});

it('只在可见活动批次轮询，读取失败后由显式重读恢复，终态后停止', async () => {
  vi.useFakeTimers();
  const hidden = vi.spyOn(document, 'hidden', 'get');
  const client = clientFixture(), value = batch();
  value.submitted_at = value.created_at;
  value.images[0].latest_attempt = { selection, attempt_ref: 'attempt', state: 'queued', created_at: value.created_at,
    started_at: null, finished_at: null, failure_code: null, result_available: false };
  vi.spyOn(client, 'ocrBatches').mockResolvedValue({ items: [{ batch_ref: 'batch', created_at: value.created_at,
    deleted_at: null, image_count: 2, active_count: 1, completed_count: 0, failed_count: 0 }], next_after_ref: null });
  const read = vi.spyOn(client, 'ocrBatch').mockImplementation(async () => structuredClone(value));
  const { host, root, button } = mount();
  try {
    await act(async () => root.render(<OcrPage client={client} />));
    await act(async () => host.querySelector<HTMLButtonElement>('.ocr-history button')!.click());
    await act(async () => vi.advanceTimersByTimeAsync(2000)); expect(read).toHaveBeenCalledTimes(2);
    read.mockRejectedValueOnce(new Error('批次暂不可读。'));
    await act(async () => vi.advanceTimersByTimeAsync(2000)); expect(read).toHaveBeenCalledTimes(3);
    await act(async () => vi.advanceTimersByTimeAsync(10000)); expect(read).toHaveBeenCalledTimes(3);
    await act(async () => button('刷新').click());
    expect(read).toHaveBeenCalledTimes(4);
    await act(async () => vi.advanceTimersByTimeAsync(2000)); expect.soft(read).toHaveBeenCalledTimes(5);
    const beforeHidden = read.mock.calls.length;
    await act(async () => { hidden.mockReturnValue(true); document.dispatchEvent(new Event('visibilitychange')); });
    await act(async () => vi.advanceTimersByTimeAsync(10000)); expect(read).toHaveBeenCalledTimes(beforeHidden);
    read.mockRejectedValueOnce(new BusinessWorkbenchApiError('当前无权读取。', 'ocr_access_revoked', '', 403));
    await act(async () => { hidden.mockReturnValue(false); document.dispatchEvent(new Event('visibilitychange')); });
    await act(async () => vi.advanceTimersByTimeAsync(2000)); expect(read).toHaveBeenCalledTimes(beforeHidden + 1);
    await act(async () => vi.advanceTimersByTimeAsync(10000)); expect(read).toHaveBeenCalledTimes(beforeHidden + 1);
    const beforeReopen = read.mock.calls.length;
    await act(async () => button('刷新').click());
    await act(async () => host.querySelector<HTMLButtonElement>('.ocr-history button')!.click());
    await act(async () => vi.advanceTimersByTimeAsync(2000)); expect.soft(read).toHaveBeenCalledTimes(beforeReopen + 2);
    const beforeTerminal = read.mock.calls.length;
    await act(async () => { hidden.mockReturnValue(true); document.dispatchEvent(new Event('visibilitychange')); });
    value.images[0].latest_attempt.state = 'failed';
    await act(async () => { hidden.mockReturnValue(false); document.dispatchEvent(new Event('visibilitychange')); });
    await act(async () => vi.advanceTimersByTimeAsync(2000)); expect(read).toHaveBeenCalledTimes(beforeTerminal + 1);
    await act(async () => vi.advanceTimersByTimeAsync(10000)); expect(read).toHaveBeenCalledTimes(beforeTerminal + 1);
  } finally { await act(async () => root.unmount()); }
});

it('手动批次操作接管在途轮询，完成后从当前快照恢复读取', async () => {
  vi.useFakeTimers();
  const client = clientFixture(), initial = batch();
  initial.submitted_at = initial.created_at;
  initial.images = initial.images.map((image, index) => ({ ...image, state: 'ready', latest_attempt: {
    selection, attempt_ref: `attempt-${index}`, state: index === 0 ? 'failed' : 'running', created_at: initial.created_at,
    started_at: initial.created_at, finished_at: index === 0 ? initial.created_at : null,
    failure_code: null, result_available: false } }));
  const terminal = structuredClone(initial), retried = structuredClone(initial);
  terminal.images[1].latest_attempt = { ...terminal.images[1].latest_attempt!, state: 'failed', finished_at: initial.created_at };
  retried.images[0].latest_attempt = { ...retried.images[0].latest_attempt!, attempt_ref: 'retry', state: 'queued',
    started_at: null, finished_at: null };
  retried.images[1] = terminal.images[1];
  const pendingPoll = deferred<OcrBatch>(), pendingRetry = deferred<OcrBatch>();
  vi.spyOn(client, 'ocrBatches').mockResolvedValue({ items: [{ batch_ref: 'batch', created_at: initial.created_at,
    deleted_at: null, image_count: 2, active_count: 1, completed_count: 0, failed_count: 1 }], next_after_ref: null });
  const read = vi.spyOn(client, 'ocrBatch').mockResolvedValueOnce(initial).mockReturnValueOnce(pendingPoll.promise)
    .mockImplementation(async () => structuredClone(retried));
  vi.spyOn(client, 'ocrRetry').mockReturnValue(pendingRetry.promise);
  const { host, root, button } = mount();
  try {
    await act(async () => root.render(<OcrPage client={client} />));
    await act(async () => host.querySelector<HTMLButtonElement>('.ocr-history button')!.click());
    await act(async () => vi.advanceTimersByTimeAsync(2000));
    await act(async () => button('按原配置重试').click());
    await act(async () => {
      // 两个回执在同一次渲染前返回，重试结果先到。
      pendingRetry.resolve(retried);
      await Promise.resolve();
      pendingPoll.resolve(terminal);
    });
    expect.soft(host.querySelector('.ocr-images li')?.textContent).toContain('排队');
    await act(async () => vi.advanceTimersByTimeAsync(2000));
    expect.soft(read).toHaveBeenCalledTimes(3);

    await act(async () => button('识别历史').click());
    await act(async () => host.querySelector<HTMLButtonElement>('.ocr-history button')!.click());
    const beforeManual = read.mock.calls.length;
    const pendingManual = deferred<OcrBatch>();
    read.mockReturnValueOnce(pendingManual.promise).mockResolvedValueOnce(terminal);
    await act(async () => button('刷新').click());
    await act(async () => vi.advanceTimersByTimeAsync(2000));
    expect.soft(read).toHaveBeenCalledTimes(beforeManual + 1);
    await act(async () => pendingManual.resolve(retried));
    await act(async () => vi.advanceTimersByTimeAsync(2000));
    expect.soft(read).toHaveBeenCalledTimes(beforeManual + 2);
    expect(host.querySelector('.ocr-images li')?.textContent).toContain('失败');

  } finally { await act(async () => root.unmount()); }
});

it('结果读取可显式恢复，轮询不重读正文，历史选择、表格和导出保持一致', async () => {
  vi.useFakeTimers();
  const client = clientFixture(), value = batch();
  const attempt = { selection, attempt_ref: 'attempt', state: 'succeeded' as const, created_at: value.created_at,
    started_at: value.created_at, finished_at: value.created_at, failure_code: null, result_available: true };
  value.submitted_at = value.created_at;
  value.images[0].state = 'ready'; value.images[0].latest_attempt = attempt;
  value.images[1].state = 'ready'; value.images[1].latest_attempt = { ...attempt, attempt_ref: 'queued', state: 'queued',
    started_at: null, finished_at: null, result_available: false };
  vi.spyOn(client, 'ocrBatches').mockResolvedValue({ items: [{ batch_ref: 'batch', created_at: value.created_at,
    deleted_at: null, image_count: 2, active_count: 1, completed_count: 1, failed_count: 0 }], next_after_ref: null });
  const batchRead = vi.spyOn(client, 'ocrBatch').mockImplementation(async () => structuredClone(value));
  const original = vi.spyOn(client, 'ocrOriginal').mockResolvedValue(new Blob(['image']));
  const history = vi.spyOn(client, 'ocrAttempts').mockResolvedValue({ items: [attempt], next_after_ref: 'attempt' });
  const resultDocument: OcrDocument = { blocks: [{ kind: 'table', text: '(1,234.00)', bbox: null, table: { rows: 2, columns: 2,
    cells: [{ row: 0, column: 0, rowspan: 1, colspan: 2, header: false, text: '(1,234.00)<img src=x onerror=alert(1)>' },
      { row: 1, column: 0, rowspan: 1, colspan: 1, header: false, text: '-1.00' },
      { row: 1, column: 1, rowspan: 1, colspan: 1, header: false, text: '2.00' }] } }],
    raw_output: '<script>alert(1)</script>', model_revision: 'a'.repeat(40), runtime_revision: 'b'.repeat(64),
    preprocessing_revision: 'fixed', parameters_json: '{}', finish_reason: 'stop', warnings: [], elapsed_seconds: 1 };
  const read = vi.spyOn(client, 'ocrResult').mockRejectedValueOnce(new Error('结果暂不可读')).mockResolvedValue(resultDocument);
  const download = vi.spyOn(client, 'ocrExport').mockResolvedValue(new Blob(['result']));
  const createUrl = vi.fn(() => 'blob:fixture');
  vi.stubGlobal('URL', class extends URL { static createObjectURL = createUrl; static revokeObjectURL() {} });
  const save = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
  const { host, root, button } = mount();
  const openLogs = vi.fn();
  try {
    await act(async () => root.render(<OcrPage client={client} onOpenLogs={openLogs} />));
    expect(host.querySelector('.ocr-history button')?.textContent).toContain('排队或识别中 1');
    await act(async () => host.querySelector<HTMLButtonElement>('.ocr-history button')!.click());
    await act(async () => button('first.png').click());
    expect(host.textContent).toContain('结果暂不可读');
    await act(async () => button('刷新').click());
    expect(host.textContent).not.toContain('结果暂不可读');
    expect(original).toHaveBeenCalledTimes(2); expect(history).toHaveBeenCalledTimes(2); expect(read).toHaveBeenCalledTimes(2);
    expect(original.mock.calls[0][2]?.aborted).toBe(true); expect(read.mock.calls[0][3]?.aborted).toBe(true);
    await act(async () => vi.advanceTimersByTimeAsync(2000));
    expect(batchRead).toHaveBeenCalledTimes(3);
    expect(original).toHaveBeenCalledTimes(2); expect(history).toHaveBeenCalledTimes(2); expect(read).toHaveBeenCalledTimes(2);

    history.mockResolvedValueOnce({ items: [{ ...attempt, attempt_ref: 'previous', state: 'failed',
      failure_code: 'plugin_contract_changed', result_available: false }, { ...attempt, attempt_ref: 'previous-success' }], next_after_ref: null });
    await act(async () => button('更早的尝试').click());
    const select = host.querySelector<HTMLSelectElement>('.ocr-comparison select')!;
    await act(async () => button('原始比例').click());
    expect(button('原始比例').getAttribute('aria-pressed')).toBe('true');
    await act(async () => { select.value = 'previous'; select.dispatchEvent(new Event('change', { bubbles: true })); });
    await act(async () => button('刷新').click());
    expect(select.value).toBe('previous');
    expect(button('复制尝试编号')).toBeDefined();
    await act(async () => button('查看本次诊断').click());
    expect(openLogs).toHaveBeenCalledExactlyOnceWith('previous', attempt.finished_at);
    const historicalStatus = [...host.querySelectorAll('[role="status"]')].find(item => item.textContent?.includes('正在查看历史识别'))!;
    expect(historicalStatus.closest('details')).toBeNull();
    expect(button('适应').getAttribute('aria-pressed')).toBe('true');
    const failure = host.querySelector<HTMLDetailsElement>('.ocr-result-column .ocr-failure')!;
    expect(failure.open).toBe(false);
    expect(failure.querySelector('summary')?.textContent).toContain('识别配置已改变，请明确重试');
    expect(failure.querySelector('code')?.textContent).toBe('plugin_contract_changed');
    expect([...select.options].map(option => option.value)).toEqual(['', 'attempt', 'previous', 'previous-success']);
    expect(read).toHaveBeenCalledTimes(2);
    await act(async () => button('查看最新识别').click());
    expect(select.value).toBe('attempt');
    expect(host.textContent).not.toContain('正在查看历史识别');
    expect(document.activeElement?.textContent).toBe('first.png · 识别结果');
    expect(button('适应').getAttribute('aria-pressed')).toBe('true');
    expect(host.querySelector('td')?.colSpan).toBe(2);
    expect(host.querySelector('td')?.textContent).toContain('(1,234.00)<img');
    expect([...host.querySelectorAll('tr')].map(row => row.textContent)).toEqual([
      '(1,234.00)<img src=x onerror=alert(1)>', '-1.002.00']);
    expect(host.querySelectorAll('script, td img')).toHaveLength(0);
    expect(read.mock.lastCall?.slice(0, 3)).toEqual(['batch', 'first', 'attempt']);

    original.mockRejectedValueOnce(new Error('原图暂不可读'));
    read.mockRejectedValueOnce(new Error('结果再次暂不可读'));
    await act(async () => button('刷新').click());
    expect.soft(host.textContent).toContain('原图暂不可读');
    expect.soft(host.textContent).toContain('结果再次暂不可读');
    await act(async () => { select.value = 'previous-success'; select.dispatchEvent(new Event('change', { bubbles: true })); });
    expect(read.mock.lastCall?.slice(0, 3)).toEqual(['batch', 'first', 'previous-success']);
    expect(host.querySelector('.ocr-document')).not.toBeNull();
    expect.soft(host.textContent).not.toContain('结果再次暂不可读');
    expect.soft(host.textContent).toContain('原图暂不可读');
    await act(async () => button('导出 JSON').click());
    expect(download.mock.lastCall?.slice(0, 4)).toEqual(['batch', 'first', 'previous-success', 'json']);

    vi.spyOn(client, 'ocrDelete').mockRejectedValueOnce(new BusinessWorkbenchApiError('请刷新会话保护信息。', 'csrf_rejected', '', 403));
    await act(async () => button('移入回收站').click());
    expect(host.textContent).toContain('请刷新会话保护信息。');
    expect(host.querySelector('.ocr-document')).not.toBeNull();
    await act(async () => button('识别历史').click());
    expect(host.querySelector('.ocr-history button')).not.toBeNull();

    let rejectExport!: (reason: Error) => void;
    download.mockReturnValueOnce(new Promise<Blob>((_resolve, reject) => { rejectExport = reject; }));
    await act(async () => button('导出 JSON').click());
    await act(async () => { select.value = 'attempt'; select.dispatchEvent(new Event('change', { bubbles: true })); });
    expect(read.mock.lastCall?.[2]).toBe('attempt');
    expect(host.querySelector('.ocr-document')).not.toBeNull();
    await act(async () => rejectExport(new BusinessWorkbenchApiError('旧尝试导出失败', 'ocr_access_revoked', '', 403)));
    expect.soft(host.textContent).not.toContain('旧尝试导出失败');
    expect.soft(host.textContent).toContain('原图暂不可读');
    expect(host.querySelector('.ocr-document')).not.toBeNull();

    const hidden = vi.spyOn(document, 'hidden', 'get');
    for (const leave of [() => { select.value = 'previous-success'; select.dispatchEvent(new Event('change', { bubbles: true })); },
      () => { hidden.mockReturnValue(true); document.dispatchEvent(new Event('visibilitychange')); },
      () => button('second.png').click()]) {
      const pending = deferred<Blob>();
      download.mockReturnValueOnce(pending.promise);
      await act(async () => button('导出 JSON').click());
      const signal = download.mock.lastCall?.[4];
      const saves = save.mock.calls.length;
      await act(async () => { leave(); pending.resolve(new Blob(['旧结果'])); });
      expect(signal?.aborted).toBe(true);
      expect(save).toHaveBeenCalledTimes(saves);
      if (document.hidden) await act(async () => { hidden.mockReturnValue(false); document.dispatchEvent(new Event('visibilitychange')); });
    }
  } finally { await act(async () => root.unmount()); }
});

it.each(['poll', 'refresh', 'quota', 'history', 'delete', 'original', 'attempts', 'result', 'more-attempts', 'export',
  'other-batch-access', 'other-batch-actor', 'other-batch-missing', 'overlapping-refresh',
  'history-failed-quota-denied', 'quota-failed-history-denied'] as const)(
  '%s 按拒读范围清除原图、识别正文及导出入口', async phase => {
    vi.useFakeTimers();
    const client = clientFixture(), value = batch();
    const openingOtherBatch = phase.startsWith('other-batch-');
    const attempt = { selection, attempt_ref: 'attempt', state: 'succeeded' as const, created_at: value.created_at,
      started_at: value.created_at, finished_at: value.created_at, failure_code: null, result_available: true };
    value.submitted_at = value.created_at;
    value.images[0] = { ...value.images[0], state: 'ready', latest_attempt: attempt };
    value.images[1] = { ...value.images[1], state: 'ready', latest_attempt: { ...attempt,
      attempt_ref: 'running', state: 'running', finished_at: null, result_available: false } };
    const summary = { batch_ref: 'batch', created_at: value.created_at,
      deleted_at: null, image_count: 2, active_count: 1, completed_count: 1, failed_count: 0 };
    const history = vi.spyOn(client, 'ocrBatches').mockResolvedValue({ items: openingOtherBatch
      ? [summary, { ...summary, batch_ref: 'other-batch' }] : [summary], next_after_ref: null });
    const read = vi.spyOn(client, 'ocrBatch').mockResolvedValue(value);
    const original = vi.spyOn(client, 'ocrOriginal').mockResolvedValue(new Blob(['private image']));
    const attempts = vi.spyOn(client, 'ocrAttempts').mockResolvedValue({ items: [attempt], next_after_ref: 'attempt' });
    const result = vi.spyOn(client, 'ocrResult').mockResolvedValue({ blocks: [{ kind: 'text', text: 'private amount', bbox: null, table: null }],
      raw_output: 'private amount', model_revision: 'a'.repeat(40), runtime_revision: 'b'.repeat(64),
      preprocessing_revision: 'fixed', parameters_json: '{}', finish_reason: 'stop', warnings: [], elapsed_seconds: 1 });
    const download = vi.spyOn(client, 'ocrExport').mockResolvedValue(new Blob(['result']));
    const createUrl = vi.fn(() => 'blob:private-image'), revoke = vi.fn();
    vi.stubGlobal('URL', class extends URL { static createObjectURL = createUrl; static revokeObjectURL = revoke; });
    const save = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
    const denied = phase === 'refresh' || phase === 'result' || phase === 'other-batch-missing'
      ? new BusinessWorkbenchApiError('批次已不可读。', 'ocr_not_found', '', 404)
      : new BusinessWorkbenchApiError('批次已不可读。', phase === 'quota' || phase === 'export' || phase === 'other-batch-actor'
        || phase === 'history-failed-quota-denied'
        ? 'operation_actor_unavailable' : 'ocr_access_revoked', '', 403);
    const { host, root, button } = mount();
    try {
      await act(async () => root.render(<OcrPage client={client} />));
      await act(async () => host.querySelector<HTMLButtonElement>('.ocr-history button')!.click());
      await act(async () => button('first.png').click());
      expect(host.querySelector('.ocr-comparison img')).not.toBeNull();
      expect(host.textContent).toContain('private amount');
      if (openingOtherBatch) {
        await act(async () => button('识别历史').click());
        const pendingExport = deferred<Blob>();
        download.mockReturnValueOnce(pendingExport.promise); read.mockRejectedValueOnce(denied);
        await act(async () => button('导出 JSON').click());
        await act(async () => host.querySelectorAll<HTMLButtonElement>('.ocr-history button')[1].click());
        await act(async () => pendingExport.resolve(new Blob(['private amount'])));
      } else if (phase === 'overlapping-refresh') {
        const background = deferred<OcrBatchPage>(), manual = deferred<OcrBatchPage>(), pendingExport = deferred<Blob>();
        download.mockReturnValueOnce(pendingExport.promise);
        await act(async () => button('导出 JSON').click());
        const terminal = structuredClone(value);
        terminal.images[1].latest_attempt = { ...terminal.images[1].latest_attempt!, state: 'failed', finished_at: value.created_at };
        read.mockResolvedValueOnce(terminal);
        history.mockReturnValueOnce(background.promise).mockReturnValueOnce(manual.promise);
        await act(async () => vi.advanceTimersByTimeAsync(2000));
        await act(async () => button('刷新').click());
        await act(async () => background.reject(denied));
        await act(async () => manual.resolve({ items: [{ ...summary, active_count: 0, failed_count: 1 }], next_after_ref: null }));
        await act(async () => pendingExport.resolve(new Blob(['private amount'])));
      } else if (phase === 'history-failed-quota-denied' || phase === 'quota-failed-history-denied') {
        const pendingHistory = deferred<OcrBatchPage>(), pendingQuota = deferred<OcrQuota>(), pendingExport = deferred<Blob>();
        download.mockReturnValueOnce(pendingExport.promise);
        await act(async () => button('导出 JSON').click());
        history.mockReturnValueOnce(pendingHistory.promise);
        vi.mocked(client.ocrQuota).mockReturnValueOnce(pendingQuota.promise);
        await act(async () => button('刷新').click());
        const [failed, rejected] = phase === 'history-failed-quota-denied'
          ? [pendingHistory, pendingQuota] : [pendingQuota, pendingHistory];
        await act(async () => failed.reject(new TypeError('刷新连接中断。')));
        expect(host.textContent).toContain('刷新连接中断。');
        await act(async () => rejected.reject(denied));
        await act(async () => pendingExport.resolve(new Blob(['private amount'])));
      } else if (phase === 'poll') {
        const pendingPoll = deferred<OcrBatch>(), pendingExport = deferred<Blob>();
        read.mockReturnValueOnce(pendingPoll.promise); download.mockReturnValueOnce(pendingExport.promise);
        await act(async () => button('导出 JSON').click());
        await act(async () => vi.advanceTimersByTimeAsync(2000));
        await act(async () => { pendingPoll.reject(denied); pendingExport.resolve(new Blob(['private amount'])); });
        expect(createUrl).toHaveBeenCalledTimes(1);
      } else if (phase === 'more-attempts') {
        const pendingHistory = deferred<OcrAttemptPage>(), pendingRefresh = deferred<OcrBatch>();
        attempts.mockReturnValueOnce(pendingHistory.promise); read.mockReturnValueOnce(pendingRefresh.promise);
        await act(async () => button('更早的尝试').click());
        await act(async () => button('刷新').click());
        await act(async () => { pendingHistory.reject(denied); pendingRefresh.resolve(value); });
      } else {
        if (phase === 'refresh') read.mockRejectedValueOnce(denied);
        else if (phase === 'quota') vi.spyOn(client, 'ocrQuota').mockRejectedValueOnce(denied);
        else if (phase === 'history') history.mockRejectedValueOnce(denied);
        else if (phase === 'delete') vi.spyOn(client, 'ocrDelete').mockRejectedValueOnce(denied);
        else if (phase === 'original') original.mockRejectedValueOnce(denied);
        else if (phase === 'attempts') attempts.mockRejectedValueOnce(denied);
        else if (phase === 'result') result.mockRejectedValueOnce(denied);
        else download.mockRejectedValueOnce(denied);
        await act(async () => button(phase === 'delete' ? '移入回收站' : phase === 'export' ? '导出 JSON' : '刷新').click());
      }
      expect(host.textContent).toContain('批次已不可读。');
      if (phase === 'other-batch-missing') {
        expect(host.querySelector('[aria-label="批次详情"]')).not.toBeNull();
        expect(host.querySelector('.ocr-comparison img')).not.toBeNull();
        expect(host.textContent).toContain('private amount');
        expect(host.querySelectorAll('.ocr-history button')).toHaveLength(2);
        expect(save).toHaveBeenCalledTimes(1);
        return;
      }
      expect(host.querySelector('[aria-label="批次详情"]')).toBeNull();
      expect(host.textContent).not.toContain('private amount');
      if (denied.status === 403) {
        expect(host.querySelector('.ocr-history button')).toBeNull();
        expect(host.querySelector('button[aria-label="上传限制"]')).toBeNull();
      }
      expect(revoke).toHaveBeenCalledWith('blob:private-image');
      expect(original.mock.calls[0][2]?.aborted).toBe(true);
      expect(attempts.mock.calls[0][3]?.aborted).toBe(true);
      expect(result.mock.calls[0][3]?.aborted).toBe(true);
      expect(save).not.toHaveBeenCalled();
    } finally { await act(async () => root.unmount()); }
  });

it('刷新尝试时保留已读历史，旧分页不拼接到新的历史窗口', async () => {
  const client = clientFixture(), value = batch();
  const page = (newest: number): OcrAttemptPage => ({ items: Array.from({ length: 20 }, (_, index) => ({
    selection, attempt_ref: `attempt-${newest - index}`, state: 'failed', created_at: value.created_at,
    started_at: value.created_at, finished_at: value.created_at, failure_code: 'ocr_worker_failed', result_available: false
  })), next_after_ref: `attempt-${newest - 19}` });
  const initial = page(100), finished = page(100), older = page(80), replacement = page(145), pending = deferred<OcrAttemptPage>();
  initial.items[0] = { ...initial.items[0], state: 'running', finished_at: null };
  value.images[0].latest_attempt = initial.items[0];
  vi.spyOn(client, 'ocrOriginal').mockResolvedValue(new Blob(['image']));
  vi.stubGlobal('URL', class extends URL { static createObjectURL() { return 'blob:fixture'; } static revokeObjectURL() {} });
  const read = vi.spyOn(client, 'ocrAttempts').mockResolvedValue({ items: [], next_after_ref: null })
    .mockResolvedValueOnce(initial).mockRejectedValueOnce(new Error('历史暂不可读'))
    .mockResolvedValueOnce(older).mockResolvedValueOnce(finished)
    .mockReturnValueOnce(pending.promise).mockResolvedValueOnce(replacement);
  const { host, root, button } = mount();
  const onUnavailable = vi.fn();
  try {
    await act(async () => root.render(<OcrResult client={client} batchRef="batch" image={value.images[0]} reloadRequest={0}
      onUnavailable={onUnavailable} isCurrent={() => true} />));
    await act(async () => button('更早的尝试').click());
    expect(host.textContent).toContain('历史暂不可读');
    await act(async () => button('更早的尝试').click());
    expect.soft(host.textContent).not.toContain('历史暂不可读');
    const select = host.querySelector<HTMLSelectElement>('.ocr-comparison select')!;
    await act(async () => { select.value = 'attempt-75'; select.dispatchEvent(new Event('change', { bubbles: true })); });
    await act(async () => root.render(<OcrResult client={client} batchRef="batch" reloadRequest={0}
      image={{ ...value.images[0], latest_attempt: finished.items[0] }} onUnavailable={onUnavailable} isCurrent={() => true} />));
    expect.soft(select.value).toBe('attempt-75');
    await act(async () => button('更早的尝试').click());
    expect.soft(read.mock.lastCall?.[2]).toBe('attempt-61');
    await act(async () => root.render(<OcrResult client={client} batchRef="batch" reloadRequest={0}
      image={{ ...value.images[0], latest_attempt: replacement.items[0] }} onUnavailable={onUnavailable} isCurrent={() => true} />));
    await act(async () => pending.resolve(page(60)));
    expect([...select.options].map(option => option.value)).not.toContain('attempt-60');
    await act(async () => button('更早的尝试').click());
    expect(read.mock.lastCall?.[2]).toBe('attempt-126');
  } finally { await act(async () => root.unmount()); }
});

it('终态刷新完成后只接纳仍属于当前批次窗口的分页', async () => {
  vi.useFakeTimers();
  const client = clientFixture(), value = batch();
  value.submitted_at = value.created_at;
  value.images[0].latest_attempt = { selection, attempt_ref: 'attempt', state: 'running', created_at: value.created_at,
    started_at: value.created_at, finished_at: null, failure_code: null, result_available: false };
  const dates: Record<string, string> = { current: '2026-11-11T00:00:00Z', newest: '2026-11-12T00:00:00Z',
    'stale-page': '2026-11-10T00:00:00Z', 'latest-refresh': '2026-11-14T00:00:00Z', 'late-refresh': '2026-11-13T00:00:00Z' };
  const summary = (ref: string) => ({ batch_ref: ref, created_at: dates[ref], deleted_at: null, image_count: 1,
    active_count: 0, completed_count: 0, failed_count: 0 });
  const pending = deferred<OcrBatchPage>(), refreshed = deferred<OcrBatchPage>();
  const history = vi.spyOn(client, 'ocrBatches').mockResolvedValueOnce({ items: [summary('current')], next_after_ref: 'old-cursor' })
    .mockReturnValueOnce(refreshed.promise).mockReturnValueOnce(pending.promise)
    .mockResolvedValue({ items: [], next_after_ref: null });
  vi.spyOn(client, 'ocrBatch').mockImplementation(async () => structuredClone(value));
  const { host, root, button } = mount();
  try {
    await act(async () => root.render(<OcrPage client={client} />));
    await act(async () => host.querySelector<HTMLButtonElement>('.ocr-history button')!.click());
    value.images[0].latest_attempt.state = 'failed';
    await act(async () => vi.advanceTimersByTimeAsync(2000));
    expect.soft(history.mock.lastCall?.[2]?.aborted ?? false).toBe(false);
    await act(async () => button('识别历史').click());
    await act(async () => button('更早的批次').click());
    await act(async () => refreshed.resolve({ items: [summary('newest')], next_after_ref: 'new-cursor' }));
    expect.soft(host.querySelector('.ocr-history')?.textContent).toContain('2026/11/12');
    await act(async () => pending.resolve({ items: [summary('stale-page')], next_after_ref: 'older-cursor' }));
    expect(host.querySelector('.ocr-history')?.textContent).not.toContain('2026/11/10');
    await act(async () => button('更早的批次').click());
    expect(history.mock.lastCall?.[1]).toBe('new-cursor');

    const late = deferred<OcrBatchPage>();
    value.images[0].latest_attempt.state = 'running';
    await act(async () => host.querySelector<HTMLButtonElement>('.ocr-history button')!.click());
    history.mockReturnValueOnce(late.promise).mockResolvedValueOnce({ items: [summary('latest-refresh')], next_after_ref: null });
    const capacity: OcrQuota = { account_used_bytes: 10 * 1024 ** 2, account_limit_bytes: 5 * 1024 ** 3,
      max_images: 20, max_image_bytes: 10 * 1024 ** 2, max_pixels: 20000000, media_types: ['image/png', 'image/jpeg'] };
    vi.mocked(client.ocrQuota).mockResolvedValueOnce(capacity)
      .mockResolvedValueOnce({ ...capacity, account_used_bytes: 20 * 1024 ** 2 });
    value.images[0].latest_attempt.state = 'failed';
    await act(async () => vi.advanceTimersByTimeAsync(2000));
    await act(async () => button('刷新').click());
    await act(async () => late.resolve({ items: [summary('late-refresh')], next_after_ref: null }));
    expect.soft(host.querySelector('.ocr-history')?.textContent).toContain('2026/11/14');
    expect.soft(host.querySelector('.ocr-history')?.textContent).not.toContain('2026/11/13');
    await act(async () => button('新建识别').click());
    expect(host.textContent).toContain('20.0 / 5120 MiB');
  } finally { await act(async () => root.unmount()); }
});


it('追加选图、移除与超限拒绝保持文件映射，并释放本地预览', async () => {
  const client = clientFixture();
  vi.mocked(client.ocrQuota).mockResolvedValue({ account_used_bytes: 0, account_limit_bytes: 100,
    max_images: 2, max_image_bytes: 10, max_pixels: 100, media_types: ['image/png'] });
  const create = vi.spyOn(client, 'ocrCreate').mockRejectedValue(new Error('响应未知'));
  const { host, root, button } = mount();
  try {
    await act(async () => root.render(<OcrPage client={client} />));
    expect(host.querySelector<HTMLInputElement>('input[type="file"]')!.accept).toBe('image/png');
    expect(host.querySelector('.ocr-drop-zone .muted')?.textContent).toBe('PNG');
    const first = new File(['a'], 'a.png', { type: 'image/png' });
    const second = new File(['b'], 'b.png', { type: 'image/png' });
    await chooseFiles(host, [new File([], 'empty.png', { type: 'image/png' })]);
    expect(host.querySelector('[role="alert"]')?.textContent).toContain('empty.png');
    expect(button('上传并识别').disabled).toBe(true);
    await chooseFiles(host, [first]);
    await act(async () => button('OCR 回收站').click());
    expect(host.querySelector('input[type="file"]')).toBeNull();
    await act(async () => button('OCR 回收站').click());
    const input = await chooseFiles(host, [second]);
    expect(host.querySelectorAll('.ocr-pending-images li')).toHaveLength(2);
    await chooseFiles(host, [first]);
    expect(host.textContent).toContain('每批最多 2 张');
    expect(host.querySelectorAll('.ocr-pending-images li')).toHaveLength(2);
    await act(async () => host.querySelector<HTMLButtonElement>('[aria-label="移除 a.png"]')!.click());
    expect(URL.revokeObjectURL).toHaveBeenCalled();
    await act(async () => button('上传并识别').click());
    expect(create).toHaveBeenCalledWith(expect.objectContaining({ images: [{ filename: 'b.png', media_type: 'image/png', size_bytes: 1 }] }));
    expect(input.disabled).toBe(true);
    const originalRequest = create.mock.calls[0][0];
    await act(async () => button('上传并识别').click());
    expect(create.mock.calls[1][0]).toEqual(originalRequest);
  } finally { await act(async () => root.unmount()); }
});

it('批量入口跳过仅支持看图问答的默认模型，只提供表格模型允许的能力', async () => {
  const client = clientFixture();
  const visual = { ...selection.model, adapter: 'vision_chat' as const, model_ref: 'pictures', title: '只看图问答',
    capabilities: { text: false, table: false, visual_question: true, template_profile: 'standard' as const, structured_output: false } };
  const table = { ...visual, model_ref: 'table', title: '表单提取',
    capabilities: { ...visual.capabilities, table: true, visual_question: false } };
  vi.mocked(client.ocrModels).mockResolvedValue({ configuration_revision: 1, default_model: 'pictures',
    models: [visual, table].map(model => ({ model, modes: ['off'], default_mode: 'off', availability: 'ready',
      parameters: { adapter: 'vision_chat', max_output_tokens: 1024, timeout_seconds: 180, temperature: 0.2, top_p: 1 } })),
    deployed_models: [visual, table] });
  const { host, root } = mount();
  try {
    await act(async () => root.render(<OcrPage client={client} />));
    const inputs = [...host.querySelectorAll('select')];
    expect(inputs.map(input => input.value)).toEqual(['table', 'auto']);
    expect(inputs[1].textContent).toBe('表格提取');
    expect(inputs[0].textContent).not.toContain('只看图问答');
    expect(host.textContent).not.toContain('思考模式');
  } finally { await act(async () => root.unmount()); }
});
