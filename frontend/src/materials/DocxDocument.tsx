/** Word 的排版样式停留在独立文档内，不能影响工作台导航与消息内容。 */
import { useEffect, useRef, useState } from 'react';
import type { DocumentImagePosition } from '../knowledge/sourceLocation';
import { ImageDocument } from './ImageDocument';

export default function DocxDocument({ blob, node, wordPart, digest, image, readParagraph }: {
  blob: Blob; node?: number; wordPart?: string; digest?: string; image?: DocumentImagePosition;
  readParagraph: (signal: AbortSignal) => Promise<string | null>;
}) {
  const frame = useRef<HTMLIFrameElement>(null);
  const renderSequence = useRef(0), locationSequence = useRef(0);
  const [navigation, setNavigation] = useState(0);
  const [loaded, setLoaded] = useState<{ blob: Blob; documentId: number; port: MessagePort } | null>(null);
  const [embedded, setEmbedded] = useState<{ blob: Blob; key: string; url: string } | null>(null);
  const [status, setStatus] = useState('正在读取 Word…');
  useEffect(() => {
    if (!navigation) return;
    const controller = new AbortController();
    const documentId = ++renderSequence.current;
    let channel: MessagePort | undefined;
    setLoaded(null); setEmbedded(null); setStatus('正在读取 Word…');
    const message = (event: MessageEvent) => {
      // 不透明源的隔离页只交付一次端口。原件和定位内容仅走本次预览的专属通道。
      if (channel || event.origin !== 'null' || event.source !== frame.current?.contentWindow
        || event.data?.kind !== 'docx-ready' || event.data.documentId !== documentId || event.ports.length !== 1) return;
      const port = channel = event.ports[0];
      port.onmessage = ({ data }) => {
        if (controller.signal.aborted || data?.documentId !== documentId) return;
        if (data.kind === 'docx-rendered') setLoaded({ blob, documentId, port });
        if (data.kind === 'docx-error') setStatus('Word 预览失败，可下载原文件查看。');
      };
      void blob.arrayBuffer().then(data => {
        if (!controller.signal.aborted) port.postMessage({ kind: 'render-docx', documentId, data }, [data]);
      }).catch(() => { if (!controller.signal.aborted) setStatus('原文件读取失败，可下载后查看。'); });
    };
    window.addEventListener('message', message);
    // 沙箱没有可寻址的源，握手只携带本页递增序号。
    frame.current?.contentWindow?.postMessage({ kind: 'docx-ping', documentId }, '*');
    return () => { controller.abort(); channel?.close(); window.removeEventListener('message', message); };
  }, [blob, navigation]);
  const part = image?.part, imagePart = image?.imagePart;
  const imageKey = JSON.stringify([part, imagePart]);
  const paragraphReader = image ? undefined : readParagraph;
  useEffect(() => {
    if (loaded?.blob !== blob) return;
    const controller = new AbortController(), requestId = ++locationSequence.current;
    const { documentId, port } = loaded;
    let fallback = false;
    const send = (location: object) => port.postMessage(
      { kind: 'locate-docx', documentId, requestId, wordPart, ...location });
    setStatus(imagePart ? '正在核对引用图片…' : node !== undefined ? '正在核对引用段落…' : '');
    const message = (event: MessageEvent) => {
      if (event.data?.kind !== 'docx-located' || event.data.documentId !== documentId
        || event.data.requestId !== requestId) return;
      if (imagePart) {
        const url = event.data.imageUrl;
        if (typeof url === 'string' && /^data:image\/(?:png|jpeg);base64,/i.test(url)) {
          setEmbedded({ blob, key: imageKey, url }); setStatus('');
        } else setStatus('该引用与原件中的图片无法对应，当前保留完整文档。');
      } else if (event.data.located || node === undefined) setStatus('');
      else if (!fallback && paragraphReader) {
        fallback = true;
        void paragraphReader(controller.signal).then(text => {
          if (controller.signal.aborted) return;
          if (text) send({ text });
          else setStatus('该引用缺少完整段落，可按引用片段核对原文。');
        }).catch(() => { if (!controller.signal.aborted) setStatus('引用段落读取失败，可刷新资料后重试。'); });
      } else setStatus('原文件中无法唯一定位该段落，可按引用片段核对原文。');
    };
    port.addEventListener('message', message);
    send({ node, digest, image: imagePart ? { part, imagePart } : undefined });
    return () => { controller.abort(); port.removeEventListener('message', message); };
  }, [loaded, blob, node, wordPart, digest, part, imagePart, imageKey, paragraphReader]);
  const currentImage = embedded?.blob === blob && embedded.key === imageKey ? embedded : null;
  return <section aria-label="Word 原文" className="word-preview">{status && <p role="status">{status}</p>}
    {currentImage && <section aria-label="引用嵌图">
      <div className="action-row"><strong>引用嵌图</strong><button className="control" onClick={() => {
        frame.current?.focus({ preventScroll: true }); frame.current?.scrollIntoView({ block: 'start' });
      }}>返回文档</button></div>
      <ImageDocument key={currentImage.url} url={currentImage.url} filename="引用嵌图" bounds={image?.bounds} />
      <p className="muted">{image?.bounds ? '框线对应本条引用保存的图片区域。'
        : '该引用没有可核对的区域坐标，当前显示文档中的整张图片。'}</p>
    </section>}
    {loaded?.blob === blob && <label className="word-layout" key={loaded.documentId}>
      <input type="checkbox" onChange={event => loaded.port.postMessage(
        { kind: 'docx-layout', documentId: loaded.documentId, original: event.target.checked })} />
      保留原始纸张宽度
    </label>}
    <iframe ref={frame} hidden={loaded?.blob !== blob} className="document-frame" src="/assets/document-frame.html" title="Word 原文"
      onLoad={() => setNavigation(n => n + 1)}
      onError={() => setStatus('Word 预览器加载失败，可下载原文件查看。')}
      sandbox="allow-scripts" />
    <p className="muted">复杂域、图表及分页可能与 Office 显示不同，原文件下载保留全部内容。</p>
  </section>;
}
