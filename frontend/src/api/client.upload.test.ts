/** 以可控 XHR 事件验证真实字节进度、接收确认与共用的会话及错误保护。 */
import { crc32 } from 'node:zlib';
import { afterEach, expect, it, vi } from 'vitest';
import { BusinessWorkbenchApiClient } from './client';
import { prepareAttachmentFile, validateAttachmentHeader } from './attachmentFiles';
import { workbenchInputLimits } from './contract.generated';

class UploadTransport {
  static last: UploadTransport;
  upload = { onprogress: null as ((event: ProgressEvent) => void) | null, onload: null as ((event: ProgressEvent) => void) | null };
  onload: (() => void) | null = null;
  onerror: (() => void) | null = null;
  onabort: (() => void) | null = null;
  headers = new Headers(); status = 0; responseText = ''; method = ''; path = ''; body: unknown;
  constructor() { UploadTransport.last = this; }
  open(method: string, path: string) { this.method = method; this.path = path; }
  setRequestHeader(name: string, value: string) { this.headers.set(name, value); }
  getAllResponseHeaders() { return 'Content-Type: application/json\r\nX-Trace-Id: trc_1234567890abcdef1234567890abcdef'; }
  send(body: unknown) { this.body = body; }
  abort() { this.onabort?.(); }
  reply(status: number, body: unknown) { this.status = status; this.responseText = JSON.stringify(body); this.onload?.(); }
  progress(loaded: number, total: number, known = true, sent = false) {
    const event = { loaded, total, lengthComputable: known } as ProgressEvent;
    if (sent) this.upload.onload?.(event); else this.upload.onprogress?.(event);
  }
}
afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); });
async function fixture() {
  vi.stubGlobal('XMLHttpRequest', UploadTransport);
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ account_ref: 'upload-member',
    authorization_revision: 1, csrf_header: 'X-Workbench-CSRF', csrf_token: 'upload-test-protection', role: 'member' }))));
  const client = new BusinessWorkbenchApiClient(); await client.session();
  return client;
}

it('传输百分比只来自正文事件，发送完成仍等待服务端确认并携带原同源保护', async () => {
  const client = await fixture(), progress = vi.fn(), completed = vi.fn();
  const file = new File(['fixture'], 'file.pdf');
  const pending = client.receiveUpload('original', file, { onProgress: progress }).then(completed);
  const xhr = UploadTransport.last;
  expect(xhr.method).toBe('PUT'); expect(xhr.path).toContain('/uploads/original/content');
  expect(xhr.headers.get('X-Workbench-CSRF')).toBe('upload-test-protection');
  expect(xhr.headers.get('Content-Type')).toBe('application/octet-stream'); expect(xhr.body).toBe(file);
  xhr.progress(3, 7); xhr.progress(7, 7, true, true);
  await Promise.resolve(); expect(completed).not.toHaveBeenCalled();
  expect(progress.mock.calls.map(([value]) => value)).toEqual([
    { loadedBytes: 3, totalBytes: 7, sent: false }, { loadedBytes: 7, totalBytes: 7, sent: true }]);
  xhr.reply(202, { state: 'accepted' }); await pending;
  expect(completed).toHaveBeenCalledWith({ state: 'accepted' });
});

it('未知总量不生成百分比，网络错误不作为成功', async () => {
  const client = await fixture(), progress = vi.fn();
  const pending = client.receiveUpload('original', new File(['fixture'], 'file.pdf'), { onProgress: progress });
  const rejected = expect(pending).rejects.toBeInstanceOf(TypeError);
  UploadTransport.last.progress(3, 0, false); UploadTransport.last.onerror?.();
  await rejected;
  expect(progress).toHaveBeenCalledWith({ loadedBytes: 3, totalBytes: null, sent: false });
});

it.each([401, 409])('正文 HTTP %s 复用会话清理和诊断错误，而非吞掉冲突', async status => {
  const client = await fixture(), unauthorized = vi.fn(); client.onUnauthorized = unauthorized;
  const pending = client.receiveUpload('original', new File(['fixture'], 'file.pdf'));
  const rejected = expect(pending).rejects.toMatchObject({ status, traceId: 'trc_1234567890abcdef1234567890abcdef' });
  UploadTransport.last.reply(status, { reason: status === 409 ? 'space_access_revision_conflict' : 'session_invalid' });
  await rejected; expect(unauthorized).toHaveBeenCalledTimes(status === 401 ? 1 : 0);
  expect(client.sessionAccount === null).toBe(status === 401);
});

it('会话变化后丢弃旧正文进度和迟到响应，生命周期中止不会伪装为已接收', async () => {
  const client = await fixture(), progress = vi.fn();
  const pending = client.receiveUpload('original', new File(['fixture'], 'file.pdf'), { onProgress: progress });
  const rejected = expect(pending).rejects.toMatchObject({ code: 'SESSION_CHANGED' });
  client.clearSession(); UploadTransport.last.progress(7, 7); UploadTransport.last.reply(202, { state: 'accepted' });
  await rejected; expect(progress).not.toHaveBeenCalled();
  const controller = new AbortController();
  const aborted = client.receiveUpload('next', new File(['fixture'], 'file.pdf'), { signal: controller.signal });
  const abortResult = expect(aborted).rejects.toMatchObject({ name: 'AbortError' }); controller.abort(); await abortResult;
});

it('无名截图共用登记格式，原件下载沿授权元数据保留文件类型和取消信号', async () => {
  const client = new BusinessWorkbenchApiClient(), controller = new AbortController();
  const pixels = Uint8Array.from(atob('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jF00AAAAASUVORK5CYII='), c => c.charCodeAt(0));
  const file = new File([pixels], '', { type: 'image/png' });
  const data = { attachment_ref: 'attachment', conversation_id: 'conversation', filename: '剪贴板图片.png',
    media_type: 'image/png', size_bytes: file.size, state: 'pending', sha256: null, expires_at: null };
  const fetcher = vi.fn().mockImplementation(async (_url, init) => new Response(JSON.stringify({ success: true,
    data: { ...data, state: init?.body instanceof File ? 'ready' : 'pending' }, error: null,
    trace_id: 'trace_fixture', timestamp: '2026-11-26T00:00:00Z' }), { status: 200 }));
  vi.stubGlobal('fetch', fetcher);
  await client.uploadAttachment('conversation', file, 'same-request', controller.signal);
  const request = JSON.parse(fetcher.mock.calls[0][1].body);
  expect(request).toMatchObject({ filename: '剪贴板图片.png', media_type: 'image/png', request_key: 'same-request', size_bytes: file.size });
  expect(fetcher.mock.calls[1][1].body.name).toBe(request.filename);
  expect(fetcher.mock.calls[1][1].body.type).toBe(request.media_type);
  const metadata = await client.attachmentMetadata('conversation', 'attachment', controller.signal);
  expect(fetcher.mock.calls[2][0]).toContain('/conversations/conversation/attachments/attachment');
  fetcher.mockResolvedValueOnce(new Response(file, { headers: { 'Content-Type': 'application/octet-stream' } }));
  const original = await client.attachmentFile('conversation', 'attachment', metadata, controller.signal);
  expect(original.type).toBe(data.media_type);
  expect(original.name).toBe(data.filename);
  expect(new Uint8Array(await original.arrayBuffer())).toEqual(pixels);
  for (const [, init] of fetcher.mock.calls) expect(init.signal).toBe(controller.signal);
});

it('按原件像素上限接收长图，JPEG 与 PNG 超限在登记前给出尺寸和处理办法', async () => {
  const header = new DataView(new ArrayBuffer(33));
  [0x89504e47, 0x0d0a1a0a, 13, 0x49484452, 4963, 10594].forEach((v, i) => header.setUint32(i * 4, v));
  const png = () => {
    header.setUint32(29, crc32(new Uint8Array(header.buffer, 12, 17)));
    return new File([header.buffer], '长图.png', { type: 'image/png' });
  };
  await validateAttachmentHeader(png());
  const width = 10000, height = workbenchInputLimits.attachmentPixels / width;
  header.setUint32(16, width); header.setUint32(20, height);
  await validateAttachmentHeader(png());
  header.setUint32(20, height + 1);
  const jpeg = new Uint8Array([0xff, 0xd8, 0xff, 0xe1, 0, 4, 0, 0, 0xff, 0xc2, 0, 8, 8, 0, 0, 0, 0, 1]);
  const view = new DataView(jpeg.buffer); view.setUint16(13, height + 1); view.setUint16(15, width);
  const fetcher = vi.fn(); vi.stubGlobal('fetch', fetcher);
  for (const file of [png(), new File([jpeg], '长图.jpg', { type: 'image/jpeg' })]) {
    await expect(new BusinessWorkbenchApiClient().uploadAttachment('conversation', file, 'request'))
      .rejects.toThrow(`${width} × ${height + 1} 像素，超过单图`);
  }
  expect(fetcher).not.toHaveBeenCalled();
});

it('草稿与登记按同一规范文件名核对类型，路径和控制字符在传输前拒绝', async () => {
  const client = new BusinessWorkbenchApiClient();
  const fetcher = vi.fn(async (_url: RequestInfo | URL, _init?: RequestInit) => new Response(JSON.stringify({ success: true,
    data: { attachment_ref: 'attachment', state: 'pending' }, error: null,
    trace_id: 'trace_fixture', timestamp: '2026-11-26T00:00:00Z' }), { status: 200 }));
  vi.stubGlobal('fetch', fetcher);
  const invalid = ['目录/图.png', '目录\\图.png', '图\n片.png', '图\u007f片.png']
    .map(name => new File(['pixels'], name, { type: 'image/png' }));
  invalid.push(new File(['pixels'], '报告.png ', { type: 'image/jpeg' }));
  for (const file of invalid) {
    expect(() => prepareAttachmentFile(file)).toThrow();
    await expect(client.uploadAttachment('conversation', file, 'invalid')).rejects.toThrow();
  }
  expect(fetcher).not.toHaveBeenCalled();
  for (const type of ['', 'application/octet-stream']) {
    const file = new File(['%PDF-'], ' 报告.PDF ', { type, lastModified: 123 });
    const prepared = prepareAttachmentFile(file);
    expect(prepared.name).toBe('报告.PDF'); expect(prepared.type).toBe('application/pdf');
    expect(prepared.lastModified).toBe(file.lastModified);
    expect(prepareAttachmentFile(prepared)).toBe(prepared);
    await client.uploadAttachment('conversation', prepared, 'same-request');
    const registration = JSON.parse(fetcher.mock.calls.at(-2)![1]!.body as string);
    expect(registration).toMatchObject({ filename: prepared.name, media_type: prepared.type, size_bytes: prepared.size });
    expect(fetcher.mock.calls.at(-1)![1]!.body).toBe(prepared);
  }
});
