/** 原文查看往返只保留入口身份和屏幕位置；正文仍由各工作区重新核权读取。 */
import { createContext, useContext, useEffect, useRef, useState, type MouseEvent, type ReactNode } from 'react';

type CitationEntry = { id: string; occurrence: number | null; outputRef: string | null };
type ReadingPosition = { route: string; href: string; owner: string | null; citation: CitationEntry | null; top: number; departed: boolean };
const ReturningReader = createContext<string | null>(null);

function citationEntry(owner: HTMLElement, citation: CitationEntry): HTMLElement | null {
  const scope = citation.outputRef === null ? owner
    : Array.from(owner.querySelectorAll<HTMLElement>('[data-output-ref]'))
      .find(element => element.dataset.outputRef === citation.outputRef);
  if (!scope) return null;
  const row = Array.from(scope.querySelectorAll<HTMLElement>('[data-citation-id]'))
    .find(element => element.dataset.citationId === citation.id);
  if (!row) return null;
  const anchors = scope.querySelectorAll<HTMLElement>(`a[href="#citation-${row.dataset.citation}"]`);
  return (citation.occurrence === null ? null : anchors[citation.occurrence])
    ?? row.querySelector<HTMLElement>('[data-citation-open]') ?? row;
}

/** 仅让原入口对应的一个延迟加载区域优先重新读取，避免恢复位置时加载整段历史。 */
export function usePreviewReturnTarget(identity: string): boolean {
  return useContext(ReturningReader) === identity;
}

export function PreviewReturnBoundary({ route, children }: { route: string; children: ReactNode }) {
  const root = useRef<HTMLDivElement>(null);
  const [position, setPosition] = useState<ReadingPosition | null>(null);
  const returning = position?.departed && route === position.route;

  function remember(event: MouseEvent<HTMLDivElement>) {
    if (event.button !== 0 || event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return;
    const link = event.target instanceof Element ? event.target.closest<HTMLAnchorElement>('a[href^="#/preview?"]') : null;
    if (!link) return;
    const owner = link.closest<HTMLElement>('[data-reading-key]');
    const navigation = link.closest('dialog')?.querySelector<HTMLElement>('[data-reading-citation]');
    const citation = navigation?.dataset.readingCitation ? { id: navigation.dataset.readingCitation,
      occurrence: navigation.dataset.readingOccurrence === undefined ? null : Number(navigation.dataset.readingOccurrence),
      outputRef: navigation.dataset.readingOutput ?? null } : null;
    const entry = owner && citation ? citationEntry(owner, citation) ?? link : link;
    setPosition({ route, href: link.getAttribute('href')!, top: entry.getBoundingClientRect().top,
      owner: owner?.dataset.readingKey ?? null, citation, departed: false });
  }

  useEffect(() => {
    if (position && route !== position.route) {
      if (route.startsWith('#/preview?')) {
        if (!position.departed) setPosition({ ...position, departed: true });
      } else setPosition(null);
    }
  }, [route, position]);

  useEffect(() => {
    const container = root.current;
    if (!returning || !position || !container) return;
    let frame = 0, settling = false;
    const cancel = () => setPosition(null);
    const restore = () => {
      if (settling) return;
      const owner = position.owner ? Array.from(container.querySelectorAll<HTMLElement>('[data-reading-key]'))
        .find(element => element.dataset.readingKey === position.owner) : container;
      const entry = owner && (position.citation ? citationEntry(owner, position.citation)
        : Array.from(owner.querySelectorAll<HTMLAnchorElement>('a[href]'))
          .find(element => element.getAttribute('href') === position.href && !element.closest('[hidden]')));
      if (!entry || entry.closest('[hidden]')) return;
      // 只重开通往原入口的折叠层级；不保存或回填上次授权的引文和回答。
      for (let parent = entry.parentElement; parent && parent !== container; parent = parent.parentElement) {
        if (parent instanceof HTMLDetailsElement) parent.open = true;
      }
      settling = true;
      frame = requestAnimationFrame(() => {
        let scroller = entry.parentElement;
        while (scroller && scroller !== document.body) {
          if (/(auto|scroll)/.test(getComputedStyle(scroller).overflowY)
              && scroller.scrollHeight > scroller.clientHeight) break;
          scroller = scroller.parentElement;
        }
        const delta = entry.getBoundingClientRect().top - position.top;
        if (scroller && scroller !== document.body) scroller.scrollTop += delta;
        else window.scrollBy(0, delta);
        entry.focus({ preventScroll: true });
        // 给 IntersectionObserver 一次布局机会，让恢复后的可见区域接管正常读取生命周期。
        frame = requestAnimationFrame(cancel);
      });
    };
    const observer = new MutationObserver(restore);
    observer.observe(container, { childList: true, subtree: true });
    restore();
    container.addEventListener('pointerdown', cancel);
    container.addEventListener('keydown', cancel);
    window.addEventListener('wheel', cancel, { passive: true });
    return () => {
      observer.disconnect(); cancelAnimationFrame(frame);
      container.removeEventListener('pointerdown', cancel);
      container.removeEventListener('keydown', cancel);
      window.removeEventListener('wheel', cancel);
    };
  }, [returning, position]);

  return <ReturningReader value={returning ? position.owner : null}>
    <div className="route-content" ref={root} onClickCapture={remember}>{children}</div>
  </ReturningReader>;
}
