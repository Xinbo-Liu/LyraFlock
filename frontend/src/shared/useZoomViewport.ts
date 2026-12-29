/** 原图与文件预览共用缩放定位，页码或来源变化后从左上角重新阅读。 */
import { useLayoutEffect, useRef, type MouseEvent } from 'react';

export function useZoomViewport(scale: number | null, page?: number) {
  const viewport = useRef<HTMLDivElement>(null);
  const anchor = useRef<{ top: number; left: number; surface?: HTMLElement } | null>(null);
  function preservePosition(factor: number, event?: MouseEvent<HTMLButtonElement>) {
    const view = viewport.current;
    if (!view) return;
    // 点击原件时保留指尖下的阅读位置，工具栏缩放以当前可见的左上角为准。
    if (event) {
      const pageRect = event.currentTarget.getBoundingClientRect(), frame = view.getBoundingClientRect();
      const x = event.detail ? event.clientX : frame.left + view.clientWidth / 2;
      const y = event.detail ? event.clientY : frame.top + view.clientHeight / 2;
      // 原件放大时外框也可能变宽。记录屏幕上的指尖位置，布局完成后再换算滚动量。
      anchor.current = { surface: event.currentTarget,
        top: (y - pageRect.top) * factor - y,
        left: (x - pageRect.left) * factor - x };
    } else anchor.current = { top: view.scrollTop * factor, left: view.scrollLeft * factor };
  }
  useLayoutEffect(() => {
    const view = viewport.current, position = anchor.current;
    anchor.current = null;
    if (!view || !position) return;
    const bounds = position.surface?.getBoundingClientRect();
    view.scrollLeft = position.left + (bounds ? bounds.left + view.scrollLeft : 0);
    view.scrollTop = position.top + (bounds ? bounds.top + view.scrollTop : 0);
  }, [scale]);
  useLayoutEffect(() => {
    const view = viewport.current;
    if (view) view.scrollTop = view.scrollLeft = 0;
  }, [page]);
  return { viewport, preservePosition };
}
