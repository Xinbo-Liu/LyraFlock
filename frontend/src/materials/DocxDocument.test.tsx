/** 引用切换复用原件解析，只有当前文档和当前引用的定位结果可以显示。 */
// @vitest-environment jsdom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { BusinessWorkbenchApiClient } from '../api/client';
import DocxDocument from './DocxDocument';
import { OriginalDocument } from './OriginalDocument';
import { citationTarget } from './viewerRoute';

afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); document.body.replaceChildren(); });

async function connect(host: HTMLElement) {
  const frame = host.querySelector('iframe')!;
  expect(frame.sandbox?.value ?? frame.getAttribute('sandbox')).toBe('allow-scripts');
  const ping = vi.spyOn(frame.contentWindow!, 'postMessage');
  await act(async () => { frame.dispatchEvent(new Event('load')); });
  const { documentId } = ping.mock.lastCall![0];
  expect(ping.mock.lastCall).toEqual([{ kind: 'docx-ping', documentId }, '*']);
  const post = vi.fn(), close = vi.fn();
  const port = Object.assign(new EventTarget(), { postMessage: post, close, onmessage: null }) as unknown as MessagePort;
  const ready = (id: number, source: Window, origin: string) => {
    const event = new MessageEvent('message', { origin, source, data: { kind: 'docx-ready', documentId: id } });
    // jsdom 不执行结构化移交，显式提供当前连接的可观测端口。
    Object.defineProperty(event, 'ports', { value: [port] });
    window.dispatchEvent(event);
  };
  await act(async () => {
    ready(documentId - 1, frame.contentWindow!, 'null');
    ready(documentId, window, 'null');
    ready(documentId, frame.contentWindow!, window.location.origin);
  });
  expect(post).not.toHaveBeenCalled();
  await act(async () => { ready(documentId, frame.contentWindow!, 'null'); });
  expect(post.mock.lastCall![0]).toMatchObject({ kind: 'render-docx', documentId });
  expect(post.mock.lastCall![1]).toEqual([post.mock.lastCall![0].data]);
  const receive = async (data: object) => {
    await act(async () => {
      const event = new MessageEvent('message', { data });
      port.onmessage?.(event);
      port.dispatchEvent(event);
    });
  };
  return { frame, post, receive, close };
}

it('同 Word 的八处嵌图引用只读取一次原件，框线随引用变化，旧图片回应不能覆盖新引用', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  const blob = new Blob(), arrayBuffer = vi.fn().mockResolvedValue(new ArrayBuffer(0));
  Object.defineProperty(blob, 'arrayBuffer', { value: arrayBuffer });
  const readParagraph = vi.fn().mockResolvedValue(null);
  const image = { part: 'word/document.xml', imagePart: 'word/media/evidence.png', bounds: [10, 20, 200, 300] as [number, number, number, number] };
  try {
    await act(async () => root.render(<DocxDocument blob={blob} image={image} readParagraph={readParagraph} />));
    const { post, receive } = await connect(host);
    const documentId = post.mock.lastCall![0].documentId;
    await receive({ kind: 'docx-rendered', documentId });
    const first = post.mock.lastCall![0];
    await receive({ kind: 'docx-located', documentId, requestId: first.requestId, imageUrl: 'data:image/png;base64,Zmlyc3Q=' });
    expect(host.querySelector('[aria-label="当前引用区域"]')).not.toBeNull();
    for (let index = 1; index < 8; index++) {
      await act(async () => root.render(<DocxDocument blob={blob} image={{ ...image, bounds: [index * 10, 20, 200, 300] }} readParagraph={readParagraph} />));
      expect((host.querySelector('[aria-label="当前引用区域"]') as HTMLElement).style.left).toBe(`${index}%`);
    }
    expect(arrayBuffer).toHaveBeenCalledOnce();
    expect(post.mock.calls.filter(([message]) => message.kind === 'render-docx')).toHaveLength(1);
    expect(post.mock.calls.filter(([message]) => message.kind === 'locate-docx')).toHaveLength(1);
    await act(async () => root.render(<DocxDocument blob={blob} image={{ ...image, imagePart: 'word/media/second.png' }} readParagraph={readParagraph} />));
    const second = post.mock.lastCall![0];
    await receive({ kind: 'docx-located', documentId, requestId: first.requestId, imageUrl: 'data:image/png;base64,Zmlyc3Q=' });
    expect(host.querySelector('img')).toBeNull();
    await receive({ kind: 'docx-located', documentId, requestId: second.requestId, imageUrl: 'data:image/png;base64,c2Vjb25k' });
    expect(host.querySelector('img')?.getAttribute('src')).toBe('data:image/png;base64,c2Vjb25k');
    expect(host.textContent).toContain('返回文档');
    expect(readParagraph).not.toHaveBeenCalled();
  } finally { await act(async () => root.unmount()); }
});

it('完整段落迟到时不定位到替换后的原件，旧文档结果也不解除新文档隐藏', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  const file = () => { const blob = new Blob(); Object.defineProperty(blob, 'arrayBuffer', { value: async () => new ArrayBuffer(0) }); return blob; };
  const blob = file(), wordPart = 'documents/body.xml';
  let resolve!: (text: string) => void;
  const readParagraph = vi.fn().mockImplementation(() => new Promise<string>(done => { resolve = done; }));
  try {
    await act(async () => root.render(<DocxDocument blob={blob} node={2} wordPart={wordPart} readParagraph={readParagraph} />));
    const { frame, post, receive, close } = await connect(host); const documentId = post.mock.lastCall![0].documentId;
    await receive({ kind: 'docx-rendered', documentId }); const requestId = post.mock.lastCall![0].requestId;
    expect(post.mock.lastCall![0]).toMatchObject({ node: 2, wordPart });
    await act(async () => host.querySelector<HTMLInputElement>('input[type=checkbox]')!.click());
    expect(post.mock.lastCall).toEqual([{ kind: 'docx-layout', documentId, original: true }]);
    await receive({ kind: 'docx-located', documentId, requestId, located: false });
    expect(readParagraph).toHaveBeenCalledOnce();
    await act(async () => resolve('已保存的完整段落'));
    expect(post.mock.lastCall![0]).toMatchObject({ text: '已保存的完整段落', wordPart });
    await act(async () => root.render(<DocxDocument blob={blob} node={3} wordPart={wordPart} readParagraph={readParagraph} />));
    await receive({ kind: 'docx-located', documentId, requestId: post.mock.lastCall![0].requestId, located: false });
    expect(readParagraph).toHaveBeenCalledTimes(2);
    await act(async () => root.render(<DocxDocument blob={file()} node={3} readParagraph={readParagraph} />));
    expect(close).toHaveBeenCalledOnce();
    await act(async () => resolve('旧原件中的完整段落'));
    expect(post.mock.calls.some(([message]) => message.text === '旧原件中的完整段落')).toBe(false);
    await receive({ kind: 'docx-rendered', documentId });
    expect(frame.hidden).toBe(true);
    expect(readParagraph.mock.calls.every(([signal]) => signal.aborted)).toBe(true);
  } finally { await act(async () => root.unmount()); }
});

it('旧图片 OCR 与正文相同也不启动段落匹配，明确正文引用仍按原节点核对', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  Object.defineProperties(URL, {
    createObjectURL: { configurable: true, value: vi.fn(() => 'blob:word-original') },
    revokeObjectURL: { configurable: true, value: vi.fn() },
  });
  const client = new BusinessWorkbenchApiClient(), blob = new Blob();
  Object.defineProperty(blob, 'arrayBuffer', { value: async () => new ArrayBuffer(0) });
  const original = vi.spyOn(client, 'sourceOriginal').mockResolvedValue(blob);
  const read = vi.spyOn(client, 'sourcePreview').mockResolvedValue({ access_revision: 'access', checked_at: '', expires_at: '',
    content_binding_digest: 'digest', source_version_ref: 'version', after_ref: null, next_after_ref: null, locate_node: 2,
    items: [{ material_ref: 'text', node_ordinal: 2, material_kind: 'prose', text: '图片 OCR 与正文相同', truncated: false }] });
  const file = { source_object_ref: 'object', filename: '资料.docx',
    media_type: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document', can_read: true };
  const locator = (path: string[]) => JSON.stringify({ locator_kind: 'canonical_node', node_ordinal: 2, node_path: path });
  const imageLocator = locator(['document', 'picture', 'word', 'document.xml', 'anchor-1',
    'visual-unit', '1', 'ocr', 'model', '1', 'deployment', '1', 'page', '1']);
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  try {
    await act(async () => root.render(<OriginalDocument client={client} target={citationTarget('space', 'version', imageLocator)}
      file={file} visible wordNode={2} locator={imageLocator} />));
    const { post, receive } = await connect(host);
    const documentId = post.mock.lastCall![0].documentId;
    await receive({ kind: 'docx-rendered', documentId });
    const unlocated = post.mock.lastCall![0];
    expect(unlocated.node).toBeUndefined();
    await receive({ kind: 'docx-located', documentId, requestId: unlocated.requestId, located: false });
    expect(read).not.toHaveBeenCalled();
    expect(host.textContent).toContain('未提供可确认的正文段落或嵌图对应关系');
    const textLocator = locator(['document', 'text-000002']);
    await act(async () => root.render(<OriginalDocument client={client} target={citationTarget('space', 'version', textLocator)}
      file={file} visible wordNode={2} locator={textLocator} />));
    const paragraph = post.mock.lastCall![0];
    expect(paragraph.node).toBe(2);
    await receive({ kind: 'docx-located', documentId, requestId: paragraph.requestId, located: false });
    expect(read).toHaveBeenCalledOnce();
    expect(post.mock.lastCall![0]).toMatchObject({ kind: 'locate-docx', text: '图片 OCR 与正文相同' });
    expect(original).toHaveBeenCalledOnce();
  } finally { await act(async () => root.unmount()); }
});
