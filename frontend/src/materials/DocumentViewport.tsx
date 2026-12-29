/** 图片和 PDF 共用适宽、缩放与滚动边界，缩放时保留当前阅读位置。 */
import { useState, type CSSProperties, type MouseEvent, type ReactNode } from 'react';
import { useZoomViewport } from '../shared/useZoomViewport';

export function DocumentViewport({ label, controls, page, children }: {
  label: string; controls?: ReactNode; page?: number; children: ReactNode;
}) {
  const [scale, setScale] = useState(1);
  const { viewport, preservePosition } = useZoomViewport(scale, page);
  const percent = Math.round(scale * 100) + '%';
  const shortcut = scale === 1 ? '放大阅读' : '适应宽度';
  const zoomLabel = scale > 1 ? '恢复整页宽度' : '放大此处至 150%';

  function zoom(next: number, event?: MouseEvent<HTMLButtonElement>) {
    if (scale === next) return;
    preservePosition(next / scale, event);
    setScale(next);
  }

  return <div className="document-viewport" style={{ '--zoom': scale } as CSSProperties}>
    <div className="action-row document-controls">
      {controls && <div className="pdf-controls">{controls}</div>}
      <div className="document-zoom">
        <button type="button" className="control" aria-label={`缩小${label}`} disabled={scale <= .5}
          onClick={() => zoom(scale - .25)}>−</button>
        <button type="button" className="control control--quiet" aria-label={shortcut}
          title={scale === 1 ? '放大阅读至 150%' : `当前 ${percent} · 适应宽度`}
          onClick={() => zoom(scale === 1 ? 1.5 : 1)}>
          <span data-fit={scale === 1 || undefined}>{percent}</span><span>{shortcut}</span>
        </button>
        <button type="button" className="control" aria-label={`放大${label}`} disabled={scale >= 4}
          onClick={() => zoom(scale + .25)}>＋</button>
      </div>
    </div>
    <div ref={viewport} className="file-image-viewport" role="region" aria-label={`${label}阅读区`} tabIndex={0}>
      <button type="button" className="file-image-canvas" title={zoomLabel} aria-label={zoomLabel}
        data-zoomed={scale > 1} style={{ width: `${scale * 100}%` }}
        onClick={event => zoom(scale > 1 ? 1 : 1.5, event)}>{children}</button>
    </div>
  </div>;
}
