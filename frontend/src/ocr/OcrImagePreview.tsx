/** 原图缩放只改变查看比例；源图片和识别输入保持原样。 */
import { useEffect, useRef, useState, type MouseEvent } from 'react';
import { useZoomViewport } from '../shared/useZoomViewport';
import { Icon } from '../shared/Icon';

export function OcrImagePreview({ source, filename }: { source: string; filename: string }) {
  const image = useRef<HTMLImageElement>(null);
  const [naturalWidth, setNaturalWidth] = useState(0);
  const [scale, setScale] = useState<number | null>(null);
  const [renderedScale, setRenderedScale] = useState<number | null>(null);
  const currentScale = scale ?? renderedScale;
  const { viewport, preservePosition } = useZoomViewport(scale);
  const zoomLabel = scale === null ? '放大此处' : '适应全图';
  useEffect(() => {
    const current = image.current;
    if (!current || typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(() => {
      if (current.naturalWidth) setRenderedScale(current.clientWidth / current.naturalWidth);
    });
    observer.observe(current);
    return () => observer.disconnect();
  }, [source]);
  function zoom(next: number | null, event?: MouseEvent<HTMLButtonElement>) {
    if (next === scale) return;
    if (next !== null && currentScale) preservePosition(next / currentScale, event);
    setScale(next);
  }
  return <div className="ocr-original">
    <div className="ocr-column-heading"><h3>原图</h3><div className="ocr-zoom-controls">
      <button className="control control--quiet" onClick={() => zoom(null)} aria-pressed={scale === null}>适应</button>
      <button className="control control--quiet" onClick={() => zoom(1)} aria-pressed={scale === 1}>原始比例</button>
      <button className="control control--quiet control--icon" aria-label="缩小原图" disabled={!naturalWidth || currentScale === null || currentScale <= .25} onClick={() => currentScale && zoom(Math.max(.25, currentScale * .8))}><Icon name="minus" /></button>
      <button className="control control--quiet control--icon" aria-label="放大原图" disabled={!naturalWidth || currentScale === null || currentScale >= 4} onClick={() => currentScale && zoom(Math.min(4, currentScale * 1.25))}><Icon name="add" /></button>
    </div></div>
    <div ref={viewport} className="ocr-image-viewport" role="region" aria-label="原图阅读区" tabIndex={0}>
      {source ? <button type="button" className="ocr-zoom-image" aria-label={`${zoomLabel} · ${filename}`} title={zoomLabel}
        data-scaled={scale === null ? undefined : true}
        style={scale !== null && naturalWidth ? { width: naturalWidth * scale } : undefined}
        onClick={event => zoom(scale === null ? Math.min(4, (currentScale ?? 1) * 2) : null, event)}>
        <img ref={image} src={source} alt={filename} onLoad={event => {
          setNaturalWidth(event.currentTarget.naturalWidth);
          setRenderedScale(event.currentTarget.clientWidth / event.currentTarget.naturalWidth);
        }} />
      </button>
        : <p className="muted">原图尚未加载。</p>}
    </div>
  </div>;
}
