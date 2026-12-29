/** Word 嵌图按已解析原件的关系表匹配，跨引用和原件的迟到解析均不可回写。 */
// @vitest-environment jsdom
import { expect, it, vi } from 'vitest';
import { createHash, webcrypto } from 'node:crypto';
import { renderAsync } from 'docx-preview';

vi.mock('docx-preview', () => ({ renderAsync: vi.fn() }));

it('准确匹配部件而非图片顺序，同图只读取一次，旧定位和旧解析不会恢复旧文档', async () => {
  document.body.innerHTML = '<div id="document-styles"></div><main id="document-content"></main>';
  vi.stubGlobal('crypto', webcrypto);
  const handshake = vi.spyOn(window.parent, 'postMessage').mockImplementation(() => {});
  const post = vi.fn(), pipe = { onmessage: undefined as undefined | ((event: MessageEvent) => void), postMessage: post };
  vi.stubGlobal('MessageChannel', class { port1 = pipe; port2 = {}; });
  const autoFocus = vi.spyOn(HTMLElement.prototype, 'focus');
  Object.defineProperty(HTMLElement.prototype, 'scrollIntoView', { configurable: true, value: vi.fn() });
  type Parsed = { documentPart: { path: string }; parts: { path: string; rels: { id: string; type: string; targetMode?: string }[] }[];
    getPathById: (part: unknown, id: string) => string; loadDocumentImage: ReturnType<typeof vi.fn> };
  const renders: { content: HTMLElement; resolve: (document: Parsed) => void }[] = [];
  vi.mocked(renderAsync).mockImplementation((_data, content) => new Promise(resolve => { renders.push({ content, resolve }); }));
  const url = 'data:image/png;base64,Y3VycmVudA==';
  let finishOldImage!: (value: string) => void;
  const doc: Parsed = {
    documentPart: { path: 'word/document.xml' },
    parts: [{ path: 'word/document.xml', rels: [
      { id: 'wrong', type: 'package/image' }, { id: 'right', type: 'package/image' },
      { id: 'late', type: 'package/image' }, { id: 'external', type: 'package/image', targetMode: 'External' },
    ] }],
    getPathById: (_part, id) => `word/media/${id}.png`,
    loadDocumentImage: vi.fn().mockImplementation(id => id === 'late' ? new Promise(resolve => { finishOldImage = resolve; }) : Promise.resolve(url)),
  };
  const send = async (data: object) => {
    pipe.onmessage!(new MessageEvent('message', { data }));
    await Promise.resolve(); await Promise.resolve();
  };
  try {
    await import('./documentFrame');
    const connect = (origin: string) => window.dispatchEvent(new MessageEvent('message', {
      origin, source: window.parent, data: { kind: 'docx-ping', documentId: 1 },
    }));
    connect('null');
    expect(handshake).not.toHaveBeenCalled();
    connect(window.location.origin);
    expect(handshake.mock.lastCall).toEqual([{ kind: 'docx-ready', documentId: 1 }, window.location.origin, [{}]]);
    await send({ kind: 'render-docx', documentId: 1, data: new ArrayBuffer(0) });
    renders[0].content.innerHTML = `<p>已授权原件</p><img src="data:image/png;base64,b3RoZXI="><img src="${url}">`;
    renders[0].resolve(doc); await Promise.resolve();
    await send({ kind: 'locate-docx', documentId: 1, requestId: 1, image: { part: 'word/document.xml', imagePart: 'word/media/right.png' } });
    expect(doc.loadDocumentImage).toHaveBeenCalledWith('right', doc.parts[0]);
    expect(post.mock.lastCall![0]).toMatchObject({ kind: 'docx-located', located: true, imageUrl: url });
    expect(document.querySelectorAll('img')[1].style.outline).toContain('2px');
    await send({ kind: 'locate-docx', documentId: 1, requestId: 2, image: { part: 'word/document.xml', imagePart: 'word/media/right.png' } });
    expect(doc.loadDocumentImage).toHaveBeenCalledOnce();
    await send({ kind: 'locate-docx', documentId: 1, requestId: 3, image: { part: 'word/header1.xml', imagePart: 'word/media/right.png' } });
    expect(post.mock.lastCall![0]).toMatchObject({ located: false, imageUrl: null });
    await send({ kind: 'locate-docx', documentId: 1, requestId: 4, image: { part: 'word/document.xml', imagePart: 'word/media/external.png' } });
    expect(post.mock.lastCall![0]).toMatchObject({ located: false, imageUrl: null });
    expect(doc.loadDocumentImage).toHaveBeenCalledOnce();
    await send({ kind: 'locate-docx', documentId: 1, requestId: 5, image: { part: 'word/document.xml', imagePart: 'word/media/late.png' } });
    await send({ kind: 'locate-docx', documentId: 1, requestId: 6, image: { part: 'word/document.xml', imagePart: 'word/media/right.png' } });
    finishOldImage('data:image/png;base64,b2xk'); await Promise.resolve(); await Promise.resolve();
    expect(post.mock.calls.some(([message]) => message.kind === 'docx-located' && message.requestId === 5)).toBe(false);
    await send({ kind: 'render-docx', documentId: 2, data: new ArrayBuffer(0) });
    await send({ kind: 'render-docx', documentId: 3, data: new ArrayBuffer(0) });
    const encodedDoc: Parsed = {
      documentPart: { path: '/documents/%62ody.xml' },
      parts: [{ path: 'word/%68eader1.xml', rels: [{ id: 'image', type: 'package/image' }] }],
      getPathById: () => 'word/media/%e5%9b%be%24.png', loadDocumentImage: vi.fn().mockResolvedValue(url),
    };
    renders[2].content.innerHTML = '<section><header><p>A‑B</p></header><article><p>当前原件</p><p>A<wbr>B</p></article></section>';
    renders[2].resolve(encodedDoc); await Promise.resolve();
    renders[1].content.innerHTML = '<p>已失效原件</p>'; renders[1].resolve(doc); await Promise.resolve();
    expect(document.querySelector('#document-content article')?.textContent).toBe('当前原件AB');
    expect(post.mock.calls.some(([message]) => message.kind === 'docx-rendered' && message.documentId === 2)).toBe(false);
    await send({ kind: 'locate-docx', documentId: 3, requestId: 1,
      image: { part: 'word/header1.xml', imagePart: 'word/media/%E5%9B%BE$.png' } });
    expect(encodedDoc.loadDocumentImage).toHaveBeenCalledWith('image', encodedDoc.parts[0]);
    expect(post.mock.lastCall![0]).toMatchObject({ located: true, imageUrl: url });
    await send({ kind: 'locate-docx', documentId: 3, requestId: 2,
      image: { part: 'word/header1.xml', imagePart: 'word/media/%25e5%259b%25be$.png' } });
    expect(post.mock.lastCall![0]).toMatchObject({ located: false });
    expect(encodedDoc.loadDocumentImage).toHaveBeenCalledOnce();
    await send({ kind: 'locate-docx', documentId: 3, requestId: 3, wordPart: 'documents/body.xml', text: '当前原件' });
    expect.soft(post.mock.lastCall![0]).toMatchObject({ located: true });
    await send({ kind: 'locate-docx', documentId: 3, requestId: 4, wordPart: 'word/header1.xml', text: '当前原件' });
    expect(post.mock.lastCall![0]).toMatchObject({ located: false });
    expect(document.querySelector<HTMLParagraphElement>('article p')?.style.outline).toBe('');
    await send({ kind: 'locate-docx', documentId: 3, requestId: 5, wordPart: '/documents/%62ody.xml', text: 'A‑B' });
    expect.soft(post.mock.lastCall![0]).toMatchObject({ located: false });
    await send({ kind: 'locate-docx', documentId: 3, requestId: 6, node: 1,
      digest: 'sha256:' + createHash('sha256').update('A‑B').digest('hex') });
    await vi.waitFor(() => expect(post.mock.lastCall![0]).toMatchObject({ requestId: 6 }));
    expect.soft(post.mock.lastCall![0]).toMatchObject({ located: false });
    document.querySelector('#document-content article')?.insertAdjacentHTML('beforeend', '<p>当前原件</p>');
    await send({ kind: 'locate-docx', documentId: 3, requestId: 7, wordPart: 'documents/body.xml', text: '当前原件' });
    expect(post.mock.lastCall![0]).toMatchObject({ located: false });
    expect(autoFocus).not.toHaveBeenCalled();
    expect(HTMLElement.prototype.scrollIntoView).toHaveBeenCalled();
    expect(renderAsync).toHaveBeenCalledTimes(3);
    expect(vi.mocked(renderAsync).mock.calls.every(call => call[3]?.useBase64URL)).toBe(true);
  } finally { vi.restoreAllMocks(); vi.unstubAllGlobals(); Reflect.deleteProperty(HTMLElement.prototype, 'scrollIntoView'); document.body.replaceChildren(); }
});
