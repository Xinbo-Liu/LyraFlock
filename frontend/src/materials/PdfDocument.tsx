/** PDF 按页使用专用 Worker 渲染；页面切换和离开均取消过时渲染。 */
import { useEffect, useRef, useState } from 'react';
import { getDocument, GlobalWorkerOptions, type PDFDocumentProxy } from 'pdfjs-dist';
import { DocumentViewport } from './DocumentViewport';
import { Icon } from '../shared/Icon';
import workerUrl from 'pdfjs-dist/build/pdf.worker.min.mjs?url';

GlobalWorkerOptions.workerSrc = workerUrl;

export default function PdfDocument({ blob, initialPage = 1 }: { blob: Blob; initialPage?: number }) {
  const [document, setDocument] = useState<PDFDocumentProxy | null>(null);
  const [page, setPage] = useState(initialPage);
  const [error, setError] = useState('');
  const [pageError, setPageError] = useState('');
  const canvas = useRef<HTMLCanvasElement>(null);
  const requestedPage = useRef(initialPage); requestedPage.current = initialPage;
  useEffect(() => {
    let active = true;
    let task: ReturnType<typeof getDocument> | undefined;
    setDocument(null); setError('');
    void blob.arrayBuffer().then(data => {
      if (!active) return;
      task = getDocument({ data, cMapUrl: '/assets/pdfjs/cmaps/', cMapPacked: true,
        standardFontDataUrl: '/assets/pdfjs/standard_fonts/', wasmUrl: '/assets/pdfjs/wasm/' });
      return task.promise.then(value => {
        if (active) {
          const next = requestedPage.current;
          const validPage = Number.isSafeInteger(next) && next >= 1 && next <= value.numPages;
          setDocument(value); setPage(validPage ? next : 1);
          if (!validPage) setError('引用页码无效或超出原文件范围，当前显示第 1 页，请结合引用摘录核对。');
        }
      });
    }).catch(reason => { if (active) setError(reason instanceof Error ? reason.message : 'PDF 预览失败'); });
    return () => { active = false; void task?.destroy(); };
  }, [blob]);
  useEffect(() => {
    if (!document) return;
    const validPage = Number.isSafeInteger(initialPage) && initialPage >= 1 && initialPage <= document.numPages;
    setPage(validPage ? initialPage : 1);
    setError(validPage ? '' : '引用页码无效或超出原文件范围，当前显示第 1 页，请结合引用摘录核对。');
  }, [document, initialPage]);
  useEffect(() => {
    setPageError('');
    const target = canvas.current;
    if (!target) return;
    // 先清除上一页的位图，不能在新页失败时把旧内容显示为当前页。
    target.width = 0; target.height = 0;
    if (!document) return;
    let active = true;
    let observer: ResizeObserver | undefined;
    let render: ReturnType<Awaited<ReturnType<PDFDocumentProxy['getPage']>>['render']> | undefined;
    const fail = (reason: unknown) => {
      if (active && !(reason instanceof Error && reason.name === 'RenderingCancelledException')) {
        target.width = 0; target.height = 0;
        setPageError('本页渲染失败，可下载原文件查看。');
      }
    };
    void document.getPage(page).then(value => {
      if (!active) return;
      const frame = target.parentElement!;
      const original = value.getViewport({ scale: 1 });
      let renderedWidth = 0;
      const paint = () => {
        const width = frame.clientWidth || (typeof ResizeObserver === 'undefined' ? original.width : 0);
        if (!width || width === renderedWidth) return;
        renderedWidth = width;
        render?.cancel();
        // 按显示宽度重绘。限制长边，避免放大长页时分配过大的画布。
        const density = Math.min(2, Math.max(1.5, window.devicePixelRatio));
        const scale = Math.min(width * density / original.width, 4096 / Math.max(original.width, original.height));
        const viewport = value.getViewport({ scale });
        target.width = Math.ceil(viewport.width); target.height = Math.ceil(viewport.height);
        render = value.render({ canvas: target, viewport });
        render.promise.catch(fail);
      };
      paint();
      if (typeof ResizeObserver !== 'undefined') {
        observer = new ResizeObserver(paint);
        observer.observe(frame);
      }
    }).catch(fail);
    return () => { active = false; observer?.disconnect(); render?.cancel(); };
  }, [document, page]);
  return <section aria-label="PDF 原文">
    {error && <p role="alert">{error}</p>}
    {pageError && <p role="alert">{pageError}</p>}
    {!document && !error && <p role="status">正在读取 PDF…</p>}
    {document && <DocumentViewport label="PDF" page={page} controls={<>
      <button type="button" className="control" aria-label="上一页" disabled={page <= 1} onClick={() => setPage(page - 1)}>
        <Icon name="back" /><span>上一页</span></button>
      <input type="number" aria-label="页码" min={1} max={document.numPages} value={page}
        onChange={event => { const next = Number(event.target.value); if (Number.isSafeInteger(next) && next >= 1 && next <= document.numPages) setPage(next); }} />
      <span>/ {document.numPages}</span>
      <button type="button" className="control" aria-label="下一页" disabled={page >= document.numPages} onClick={() => setPage(page + 1)}>
        <span>下一页</span><Icon name="arrow" /></button>
    </>}>
      <canvas ref={canvas} className="pdf-page" />
    </DocumentViewport>}
  </section>;
}
