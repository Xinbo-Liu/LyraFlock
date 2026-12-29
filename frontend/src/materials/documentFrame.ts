/** Word 渲染仅接收父窗口提供的文件；独立 CSP 阻断外部资源及嵌入文档。 */
import { renderAsync } from 'docx-preview';
import DOMPurify from 'dompurify';

const normalize = (text: string) => text.normalize('NFC').replace(/\r\n?/g, '\n').trim();
type DocumentPart = { path: string; rels?: { id: string; type: string; targetMode?: string }[] };
type ParsedDocument = {
  documentPart: DocumentPart;
  parts: DocumentPart[];
  getPathById: (part: DocumentPart, id: string) => string | null;
  loadDocumentImage: (id: string, part: DocumentPart) => Promise<string | null>;
};
const body = document.getElementById('document-content')!, styles = document.getElementById('document-styles')!;
let currentDocument: ParsedDocument | null = null, documentId = 0, requestId = 0;
let highlighted: HTMLElement | null = null;
const images = new Map<string, Promise<string | null>>();

function samePart(left: string | null, right: string): boolean {
  try { return left !== null && decodeURIComponent(left.replace(/^\//, '')) === decodeURIComponent(right.replace(/^\//, '')); }
  catch { return false; }
}

function clearLocation() {
  highlighted?.style.removeProperty('outline');
  highlighted?.removeAttribute('tabindex');
  highlighted = null;
}

function highlight(element: HTMLElement) {
  highlighted = element;
  element.tabIndex = -1;
  element.style.outline = '2px solid Highlight';
  // 异步定位只滚动并标出原文，键盘焦点由用户在预览对话框内控制。
  element.scrollIntoView({ block: 'center' });
}

function locate(text: string): boolean {
  // 正文位于 article；页眉页脚与注脚不属于正文段落。
  const paragraphs = body.querySelectorAll<HTMLParagraphElement>('article p');
  const matches = Array.from(paragraphs).filter(p => normalize(p.textContent) === normalize(text));
  if (!text.trim() || matches.length !== 1) return false;
  highlight(matches[0]);
  return true;
}

async function locateDocument(port: MessagePort, message: { documentId: number; requestId: number; node?: number; wordPart?: string; digest?: string;
  text?: string; image?: { part?: string; imagePart?: string } }) {
  const doc = currentDocument;
  if (!doc || message.documentId !== documentId || !Number.isSafeInteger(message.requestId) || message.requestId < requestId) return;
  requestId = message.requestId;
  clearLocation();
  const active = () => port === connection && doc === currentDocument && message.documentId === documentId && message.requestId === requestId;
  let located = false, imageUrl: string | null = null;
  const { image, node, wordPart, digest, text } = message;
  if (image && typeof image.part === 'string' && typeof image.imagePart === 'string') {
    const part = doc.parts.find(part => samePart(part.path, image.part!));
    const relation = part?.rels?.find(relation => relation.type.endsWith('/image')
      && (!relation.targetMode || relation.targetMode === 'Internal')
      && samePart(doc.getPathById(part, relation.id), image.imagePart!));
    if (part && relation) {
      if (!images.has(image.imagePart)) images.set(image.imagePart, doc.loadDocumentImage(relation.id, part).catch(() => null));
      const url = await images.get(image.imagePart)!;
      if (!active()) return;
      if (url && /^data:image\/(?:png|jpeg);base64,/i.test(url)) {
        imageUrl = url; located = true;
        const matches = Array.from(body.querySelectorAll('img')).filter(image => image.getAttribute('src') === url);
        if (matches.length === 1) highlight(matches[0]);
      }
    }
  } else if (wordPart === undefined || samePart(doc.documentPart.path, wordPart)) {
    if (typeof text === 'string') located = locate(text);
    else if (Number.isSafeInteger(node) && node! > 0 && typeof digest === 'string' && /^sha256:[a-f0-9]{64}$/.test(digest)) {
      const candidate = body.querySelectorAll('article p')[node! - 1];
      if (candidate) {
        const text = normalize(candidate.textContent);
        // 规范正文从第二节点起以换行分隔。序号、完整字节摘要和原件中唯一段落须同时吻合。
        const canonical = new TextEncoder().encode(node === 1 ? text : '\n' + text);
        const hash = new Uint8Array(await crypto.subtle.digest('SHA-256', canonical));
        if (!active()) return;
        const actual = 'sha256:' + Array.from(hash, value => value.toString(16).padStart(2, '0')).join('');
        if (actual === digest) located = locate(text);
      }
    } else if (node === undefined && !image) located = true;
  }
  if (active()) port.postMessage({ kind: 'docx-located', documentId, requestId, located, imageUrl });
}

let connection: MessagePort | undefined;
window.addEventListener('message', event => {
  // parent 与静态预览页的 URL 同源。沙箱自身没有该源的访问权。
  if (event.source !== window.parent || event.origin !== window.location.origin
    || event.data?.kind !== 'docx-ping' || !Number.isSafeInteger(event.data.documentId)) return;
  const { port1, port2 } = new MessageChannel();
  connection?.close();
  connection = port1;
  port1.onmessage = command => receive(port1, command);
  window.parent.postMessage({ kind: 'docx-ready', documentId: event.data.documentId }, event.origin, [port2]);
});

function receive(port: MessagePort, event: MessageEvent) {
  if (port !== connection) return;
  if (event.data?.kind === 'docx-layout' && event.data.documentId === documentId) {
    body.classList.toggle('original', event.data.original === true);
    highlighted?.scrollIntoView({ block: 'center', inline: 'nearest' });
    return;
  }
  if (event.data?.kind === 'locate-docx') void locateDocument(port, event.data).catch(() => {
    if (event.data.documentId === documentId && event.data.requestId === requestId)
      port.postMessage({ kind: 'docx-located', documentId, requestId, located: false });
  });
  if (event.data?.kind !== 'render-docx' || !(event.data.data instanceof ArrayBuffer)
    || !Number.isSafeInteger(event.data.documentId)) return;
  const identity = event.data.documentId;
  documentId = identity; requestId = 0; currentDocument = null; images.clear(); clearLocation();
  body.classList.remove('original');
  body.replaceChildren(); styles.replaceChildren();
  body.hidden = true;
  const content = document.createElement('div'), sheet = document.createElement('div');
  void renderAsync(event.data.data, content, sheet, { renderAltChunks: false, renderComments: false,
    renderChanges: false, ignoreLastRenderedPageBreak: false, useBase64URL: true }).then((doc: ParsedDocument) => {
    if (port !== connection || documentId !== identity) return;
    DOMPurify.sanitize(content, { IN_PLACE: true, ADD_TAGS: ['style'], ADD_ATTR: ['style'],
      ALLOWED_URI_REGEXP: /^(?:blob:|data:image\/(?:png|jpeg|gif|webp|bmp);|#)/i,
      FORBID_TAGS: ['iframe', 'object', 'embed', 'script'] });
    content.querySelectorAll('a').forEach(link => link.removeAttribute('href'));
    body.replaceChildren(...content.childNodes); styles.replaceChildren(...sheet.childNodes);
    currentDocument = doc;
    body.hidden = false;
    port.postMessage({ kind: 'docx-rendered', documentId });
  }).catch(() => {
    if (documentId === identity) port.postMessage({ kind: 'docx-error', documentId });
  });
}
