/** 以真实引用入口验证原件共享、撤权清除、迟到响应与键盘返回。 */
// @vitest-environment jsdom
import { webcrypto } from 'node:crypto';
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { mockDialogMethods } from '../shared/browser.test-support';
import { BusinessWorkbenchApiClient, BusinessWorkbenchApiError, type TaskResult as Result } from '../api/client';
import { TaskResult } from '../tasks/TaskResult';
import { AttachmentFileCard, AttachmentPreview } from './AttachmentPreview';

function setup() {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.stubGlobal('BroadcastChannel', class { onmessage = null; close() {} });
  vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
  mockDialogMethods();
  Object.defineProperties(URL, {
    createObjectURL: { configurable: true, value: vi.fn(() => 'blob:authorized-original') },
    revokeObjectURL: { configurable: true, value: vi.fn() },
  });
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host);
  return { root, host };
}

afterEach(() => { vi.useRealTimers(); vi.restoreAllMocks(); vi.unstubAllGlobals(); document.body.replaceChildren(); });

it('交错来源保留正文编号，同图八条证据共用一次原图，关闭返回正文入口', async () => {
  const { root, host } = setup(), client = new BusinessWorkbenchApiClient();
  const file = new File(['pixels'], '原图.png', { type: 'image/png' });
  const version = '6ec9c2b0eb14010746c8bce8939303b382344b296206612eb8a907a37b2b2f37', frame = 'sha256:' + version;
  const metadata = vi.spyOn(client, 'attachmentMetadata').mockResolvedValue({ attachment_ref: 'image', conversation_id: 'conversation',
    filename: file.name, media_type: 'image/png', size_bytes: file.size, state: 'attached', sha256: version, expires_at: null });
  const original = vi.spyOn(client, 'attachmentFile');
  vi.stubGlobal('crypto', webcrypto);
  const bytes = new TextEncoder().encode('pixels');
  const buffer = vi.fn(async () => bytes.buffer);
  vi.stubGlobal('File', class extends File { arrayBuffer = buffer; });
  vi.stubGlobal('fetch', vi.fn(async () => new Response('pixels', { headers: { 'Content-Type': 'application/octet-stream' } })));
  const bbox = [100, 200, 500, 800];
  const citations = Array.from({ length: 8 }, (_, index) => ({ citation_id: `same-${index}`, source_ref: 'image',
    source_version_ref: version, content_digest: frame,
    source_label: file.name, interpretation: `当次解读 ${index + 1}`, quote: null,
    locator: JSON.stringify({ locator_kind: 'attachment', page: 1, image: 1, block: index + 1, method: 'visual',
      frame_digest: index === 0 ? 'sha256:' + 'b'.repeat(64) : frame, bbox,
      ...index === 7 ? { visual_kind: 'position', position: { subject: '甲', reference: '乙', axis: 'horizontal',
        bbox, reference_bbox: [600, 50, 805, 600] } } : { visual_kind: 'attribute', attribute: { bbox, subject: '甲' } } }) }));
  citations.splice(1, 0, { ...citations[0], citation_id: 'other', source_ref: 'other', source_version_ref: 'other-version', source_label: '另一张图.png' });
  const result: Result = { task_ref: 'task', state: 'completed', outputs: [{ kind: 'message' as const, output_ref: 'out_answer', markdown: '请核对第三条 [^3]。' }], citations,
    output_evidence: { out_answer: { citation_numbers: [1, 2, 3, 4, 5, 6, 7, 8, 9], limitation_indexes: [] } } };
  try {
    await act(async () => root.render(<TaskResult result={result} client={client} conversationId="conversation" />));
    expect(original).not.toHaveBeenCalled(); expect(metadata).not.toHaveBeenCalled();
    expect(host.querySelectorAll('.citation-source')).toHaveLength(2);
    expect(host.querySelector('.citation-list > summary')?.textContent).toContain('2 份资料');
    const trigger = host.querySelector<HTMLAnchorElement>('a[href="#citation-3"]')!;
    trigger.focus();
    await act(async () => trigger.click());
    expect(host.querySelector<HTMLDetailsElement>('.citation-list')?.open).toBe(false);
    await act(async () => { await vi.waitFor(() => expect(URL.createObjectURL).toHaveBeenCalledOnce()); });
    const dialog = host.querySelector('dialog')!;
    expect(dialog.textContent).toContain('当次解读 2');
    expect(dialog.querySelectorAll('nav button')).toHaveLength(8);
    expect(dialog.querySelector<HTMLButtonElement>('nav button[aria-pressed="true"]')?.textContent).toBe('[3]');
    expect(original).toHaveBeenCalledTimes(1);
    expect(dialog.textContent).toContain('框线对应本条引用保存的图像区域。');
    expect(dialog.textContent).not.toContain('引用指向第 1 页');
    expect(dialog.querySelectorAll('.file-image-region')).toHaveLength(1);
    const choices = [...dialog.querySelectorAll<HTMLButtonElement>('nav button')];
    await act(async () => choices[0].click());
    expect(dialog.querySelectorAll('.file-image-region')).toHaveLength(0);
    expect(dialog.querySelector('img')).not.toBeNull();
    for (const button of choices.slice(1)) await act(async () => button.click());
    expect(buffer).toHaveBeenCalledOnce();
    expect(dialog.querySelectorAll('.file-image-region')).toHaveLength(2);
    expect(dialog.querySelector<HTMLElement>('[aria-label="参照区域"]')?.style.left).toBe('60%');
    expect(original).toHaveBeenCalledTimes(1);
    expect(dialog.querySelector<HTMLElement>('.file-image-region')?.style.left).toBe('10%');
    await act(async () => dialog.querySelector<HTMLButtonElement>('[aria-label="放大原图"]')!.click());
    expect(dialog.querySelector<HTMLElement>('.file-image-canvas')?.style.width).toBe('125%');
    expect(dialog.querySelector<HTMLElement>('.file-image-region')?.style.left).toBe('10%');
    expect(dialog.querySelector<HTMLElement>('[aria-label="参照区域"]')?.style.top).toBe('5%');
    await act(async () => dialog.dispatchEvent(new Event('cancel', { bubbles: true, cancelable: true })));
    expect(host.querySelector('dialog')).toBeNull();
    expect(document.activeElement).toBe(trigger);
    expect(URL.revokeObjectURL).toHaveBeenCalledWith('blob:authorized-original');
  } finally {
    await act(async () => root.unmount());
  }
});

it('独立原图必须匹配当前会话、附件、版本和原件字节，错误内容从不创建预览链接', async () => {
  const { root, host } = setup(), client = new BusinessWorkbenchApiClient();
  const version = 'b'.repeat(64);
  const source = { kind: 'attachment' as const, conversationId: 'chat', attachmentRef: 'asset',
    filename: '图.png', versionRef: version, contentDigest: 'sha256:' + version };
  const info = { attachment_ref: 'asset', conversation_id: 'chat', filename: source.filename,
    media_type: 'image/png' as const, size_bytes: 6, state: 'attached' as const, sha256: version, expires_at: null };
  const metadata = vi.spyOn(client, 'attachmentMetadata');
  vi.stubGlobal('crypto', webcrypto);
  const file = new File(['pixels'], source.filename, { type: 'image/png' });
  Object.defineProperty(file, 'arrayBuffer', { value: async () => new TextEncoder().encode('pixels').buffer });
  const read = vi.spyOn(client, 'attachmentFile').mockResolvedValue(file);
  const invalid = vi.fn();
  try {
    const changes = [{ attachment_ref: 'other' }, { conversation_id: 'elsewhere' }, { sha256: 'c'.repeat(64) }, {}];
    for (const [index, change] of changes.entries()) {
      metadata.mockResolvedValueOnce({ ...info, ...change });
      await act(async () => root.render(<AttachmentPreview key={index} client={client} source={source}
        onAccessInvalidated={invalid} onClose={() => {}} />));
      await act(async () => { await vi.waitFor(() => expect(invalid).toHaveBeenCalledTimes(index + 1)); });
      expect(host.querySelector('img')).toBeNull();
      expect(URL.createObjectURL).not.toHaveBeenCalled();
    }
    expect(read).toHaveBeenCalledOnce();
  } finally { await act(async () => root.unmount()); }
});

it('权限续验失败释放原图，账号切换后的迟到原件不生成地址', async () => {
  vi.useFakeTimers();
  const { root, host } = setup(), client = new BusinessWorkbenchApiClient();
  const file = new File(['pixels'], '原图.png', { type: 'image/png' });
  const metadata = vi.spyOn(client, 'attachmentMetadata').mockResolvedValue({ attachment_ref: 'image', conversation_id: 'conversation',
    filename: file.name, media_type: 'image/png', size_bytes: file.size, state: 'attached', sha256: 'original', expires_at: null });
  const original = vi.spyOn(client, 'attachmentFile').mockResolvedValue(file);
  const source = { kind: 'attachment' as const, conversationId: 'conversation', attachmentRef: 'image', filename: file.name };
  try {
    await act(async () => root.render(<AttachmentPreview client={client} source={source} onClose={() => {}} />));
    expect(host.querySelector('img')).not.toBeNull();
    metadata.mockRejectedValueOnce(new Error('access denied'));
    await act(async () => vi.advanceTimersByTimeAsync(2000));
    expect(host.querySelector('img')).toBeNull();
    expect(URL.revokeObjectURL).toHaveBeenCalledTimes(1);
    let late!: (value: File) => void;
    original.mockImplementationOnce(() => new Promise(resolve => { late = resolve; }));
    await act(async () => [...host.querySelectorAll('button')].find(button => button.textContent === '重新读取')!.click());
    client.clearSession();
    await act(async () => late(file));
    expect(URL.createObjectURL).toHaveBeenCalledTimes(1);
    expect(host.querySelector('img')).toBeNull();
  } finally { await act(async () => root.unmount()); }
});

it('首读未建立摘要时不续验，下载期间撤权仍中止并丢弃迟到原件', async () => {
  const { root, host } = setup(), client = new BusinessWorkbenchApiClient();
  const channels = new Map<string, { onmessage: (() => void) | null }>();
  vi.stubGlobal('BroadcastChannel', class {
    onmessage = null;
    constructor(name: string) { channels.set(name, this); }
    close() {}
  });
  const file = new File(['pixels'], '原图.png', { type: 'image/png' });
  const data = { attachment_ref: 'image', conversation_id: 'conversation', filename: file.name,
    media_type: 'image/png' as const, size_bytes: file.size, state: 'attached' as const, sha256: 'original', expires_at: null };
  let initial!: (value: typeof data) => void, late!: (value: File) => void;
  const metadata = vi.spyOn(client, 'attachmentMetadata').mockResolvedValue(data)
    .mockImplementationOnce(() => new Promise(resolve => { initial = resolve; }));
  const original = vi.spyOn(client, 'attachmentFile').mockImplementation(() => new Promise(resolve => { late = resolve; }));
  const close = vi.fn(), invalidated = vi.fn();
  try {
    await act(async () => root.render(<AttachmentPreview client={client}
      source={{ kind: 'attachment', conversationId: 'conversation', attachmentRef: 'image', filename: file.name }}
      onClose={close} onAccessInvalidated={invalidated} />));
    await act(async () => channels.get('lyraflock-workbench-data')!.onmessage?.());
    expect(metadata).toHaveBeenCalledOnce(); expect(close).not.toHaveBeenCalled();
    await act(async () => initial(data));
    expect(original).toHaveBeenCalledOnce();
    metadata.mockRejectedValueOnce(new Error('access denied'));
    await act(async () => channels.get('lyraflock-workbench-data')!.onmessage?.());
    expect(original.mock.calls[0][3].aborted).toBe(true);
    expect(close).toHaveBeenCalledOnce(); expect(invalidated).toHaveBeenCalledOnce();
    await act(async () => late(file));
    expect(host.querySelector('img')).toBeNull(); expect(URL.createObjectURL).not.toHaveBeenCalled();
  } finally { await act(async () => root.unmount()); }
});

it('草稿缩略图仅持有当前文件，移除即释放；历史文件卡不预取正文', async () => {
  const { root, host } = setup(), file = new File(['pixels'], '本地.png', { type: 'image/png' });
  try {
    await act(async () => root.render(<AttachmentFileCard filename={file.name} file={file} onOpen={() => {}} />));
    expect(host.querySelector('img')).not.toBeNull();
    await act(async () => root.render(<AttachmentFileCard filename="历史.pdf" onOpen={() => {}} />));
    expect(host.querySelector('img')).toBeNull();
    expect(URL.revokeObjectURL).toHaveBeenCalledOnce();
  } finally { await act(async () => root.unmount()); }
});

it('文件库部分阅读权不取整图，已开原图撤权后立即释放', async () => {
  vi.useFakeTimers();
  const { root, host } = setup(), client = new BusinessWorkbenchApiClient();
  const access = { access_revision: 'revision', checked_at: '2026-11-26T00:00:00Z',
    expires_at: '2026-11-26T00:01:00Z', content_binding_digest: 'permission' };
  const file = { source_object_ref: 'object', filename: '资料.png', media_type: 'image/png', can_read: false };
  const page = { ...access, source_version_ref: 'version', items: [file] };
  const directory = vi.spyOn(client, 'sourceFiles').mockResolvedValue(page);
  const renew = vi.spyOn(client, 'sourceFilesAccess').mockResolvedValue(access);
  const original = vi.spyOn(client, 'sourceOriginal').mockResolvedValue(new Blob(['pixels'], { type: 'image/png' }));
  const invalidated = vi.fn();
  try {
    await act(async () => root.render(<AttachmentPreview client={client}
      source={{ kind: 'library', spaceRef: 'space', versionRef: 'version' }} onClose={() => {}} onAccessInvalidated={invalidated} />));
    expect(original).not.toHaveBeenCalled();
    expect(invalidated).not.toHaveBeenCalled();
    expect(host.textContent).toContain('部分内容的阅读权限');
    directory.mockResolvedValueOnce({ ...page, items: [{ ...file, can_read: true }] });
    await act(async () => [...host.querySelectorAll('button')].find(button => button.textContent === '重新核对权限')!.click());
    expect(original).toHaveBeenCalledOnce(); expect(host.querySelector('img')).not.toBeNull();
    renew.mockRejectedValueOnce(new Error('revoked'));
    await act(async () => vi.advanceTimersByTimeAsync(2000));
    expect(host.querySelector('img')).toBeNull();
    expect(URL.revokeObjectURL).toHaveBeenCalledOnce();
    expect(invalidated).toHaveBeenCalledOnce();
  } finally { await act(async () => root.unmount()); }
});

it.each(['directory', 'original', 'expiry'] as const)('文件库 %s 失效通知引用所属读取，避免保留失效解读', async failure => {
  vi.useFakeTimers();
  const { root, host } = setup(), client = new BusinessWorkbenchApiClient(), invalidated = vi.fn();
  const access = { access_revision: 'revision', checked_at: '2026-11-26T00:00:00Z',
    expires_at: '2026-11-26T00:01:00Z', content_binding_digest: 'permission' };
  const denied = new BusinessWorkbenchApiError('当前无权读取', 'PERMISSION_DENIED', '', 403);
  const directory = vi.spyOn(client, 'sourceFiles').mockResolvedValue({ ...access, source_version_ref: 'version',
    items: [{ source_object_ref: 'object', filename: '资料.png', media_type: 'image/png', can_read: true }] });
  const original = vi.spyOn(client, 'sourceOriginal').mockResolvedValue(new Blob(['pixels'], { type: 'image/png' }));
  vi.spyOn(client, 'sourceFilesAccess').mockImplementation(() => new Promise(() => {}));
  if (failure === 'directory') directory.mockRejectedValue(denied);
  if (failure === 'original') original.mockRejectedValue(denied);
  try {
    await act(async () => root.render(<AttachmentPreview client={client}
      source={{ kind: 'library', spaceRef: 'space', versionRef: 'version' }} onClose={() => {}} onAccessInvalidated={invalidated} />));
    if (failure === 'expiry') await act(async () => vi.advanceTimersByTimeAsync(60_000));
    expect(invalidated).toHaveBeenCalledOnce();
    expect(host.querySelector('img')).toBeNull();
  } finally { await act(async () => root.unmount()); }
});

it.each(['module', 'worker'] as const)('%s 失败只影响文件预览，下载关闭和其他文件仍可用', async failure => {
  const { root, host } = setup(), client = new BusinessWorkbenchApiClient(), close = vi.fn();
  vi.spyOn(console, 'error').mockImplementation(() => {});
  vi.mocked(URL.createObjectURL).mockReturnValueOnce('blob:failed').mockReturnValueOnce('blob:next');
  if (failure === 'module') vi.doMock('./DocxDocument', () => { throw new Error('preview module unavailable'); });
  else vi.stubGlobal('Worker', class { constructor() { throw new Error('worker unavailable'); } });
  const render = async (file: File) => act(async () => root.render(<>
    <p>当前对话</p><AttachmentPreview client={client} source={{ kind: 'local', file }} onClose={close} />
  </>));
  try {
    await render(new File(['document'], failure === 'module' ? '资料.docx' : '资料.xlsx'));
    await act(async () => { await vi.dynamicImportSettled(); });
    expect(host.querySelector('[role="alert"]')?.textContent).toContain('文件预览失败');
    expect(host.textContent).toContain('当前对话');
    expect(host.querySelector('a[download]')?.getAttribute('href')).toBe('blob:failed');
    await render(new File(['pixels'], '下一份.png', { type: 'image/png' }));
    expect(host.querySelector('[role="alert"]')).toBeNull();
    expect(host.querySelector('img')?.getAttribute('src')).toBe('blob:next');
    await act(async () => host.querySelector<HTMLButtonElement>('dialog button')!.click());
    expect(close).toHaveBeenCalledOnce();
  } finally { vi.doUnmock('./DocxDocument'); await act(async () => root.unmount()); }
});
