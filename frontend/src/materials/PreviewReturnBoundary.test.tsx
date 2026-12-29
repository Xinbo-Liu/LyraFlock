/** 原文往返在重新授权后恢复引用入口，兼容页面滚动与工作区内部滚动。 */
// @vitest-environment jsdom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { mockDialogMethods } from '../shared/browser.test-support';
import { BusinessWorkbenchApiClient, type TaskResult as Result } from '../api/client';
import { TaskResult } from '../tasks/TaskResult';
import { PreviewReturnBoundary, usePreviewReturnTarget } from './PreviewReturnBoundary';

afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); document.body.replaceChildren(); });

it.each(['document', 'panel'])('%s 滚动在当前授权引用返回后恢复，空窗不保留正文', async mode => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const frames = new Map<number, FrameRequestCallback>(); let frame = 0;
  vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback) => { frames.set(++frame, callback); return frame; });
  vi.stubGlobal('cancelAnimationFrame', (id: number) => frames.delete(id));
  const scroll = vi.spyOn(window, 'scrollBy').mockImplementation(() => undefined);
  let top = 38;
  vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(() => ({ top } as DOMRect));
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host);
  const route = '#/chat?conversation_id=original';
  const href = '#/preview?space_ref=space&source_version_ref=version';
  function Reader({ authorized }: { authorized: boolean }) {
    const returning = usePreviewReturnTarget('original-message');
    return <article data-reading-key="original-message" data-priority-read={returning}>
      {authorized && <details><summary>引用资料</summary><a href={href} onClick={event => event.preventDefault()}>当前获准引用</a></details>}
    </article>;
  }
  async function render(currentRoute: string, authorized: boolean) {
    await act(async () => root.render(<PreviewReturnBoundary route={currentRoute}>
      <section style={{ overflowY: mode === 'panel' ? 'auto' : 'visible' }}>
        {currentRoute === route && <Reader authorized={authorized} />}
      </section>
    </PreviewReturnBoundary>));
  }
  async function nextFrame() {
    const callbacks = [...frames.values()]; frames.clear();
    await act(async () => callbacks.forEach(callback => callback(0)));
  }
  try {
    await render(route, true);
    host.querySelector('details')!.open = true;
    await act(async () => host.querySelector<HTMLAnchorElement>('a')!.click());
    await render(href, false);
    expect(host.textContent).not.toContain('当前获准引用');
    await render(route, false);
    expect(host.querySelector('article')!.getAttribute('data-priority-read')).toBe('true');
    expect(scroll).not.toHaveBeenCalled();
    top = 638;
    await render(route, true);
    const panel = host.querySelector('section')!;
    Object.defineProperties(panel, { scrollHeight: { value: 1200 }, clientHeight: { value: 300 } });
    await nextFrame();
    expect(host.querySelector('details')!.open).toBe(true);
    expect(document.activeElement).toBe(host.querySelector('a'));
    if (mode === 'panel') { expect(panel.scrollTop).toBe(600); expect(scroll).not.toHaveBeenCalled(); }
    else expect(scroll).toHaveBeenCalledWith(0, 600);
    await nextFrame();
    expect(host.querySelector('article')!.getAttribute('data-priority-read')).toBe('false');
  } finally { await act(async () => root.unmount()); }
});

it.each([true, false])('从引用弹窗返回原输出并按当前引用身份恢复入口（正文编号=%s）', async withAnchor => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.stubGlobal('BroadcastChannel', class { onmessage = null; close() {} });
  vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
  mockDialogMethods();
  const frames = new Map<number, FrameRequestCallback>(); let frame = 0, top = 38;
  vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback) => { frames.set(++frame, callback); return frame; });
  vi.stubGlobal('cancelAnimationFrame', (id: number) => frames.delete(id));
  vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
    const href = this.getAttribute('href');
    const owner = this.closest('[data-output-ref]') ?? this.closest('[data-reading-key]');
    const anchors = href?.startsWith('#citation-')
      ? Array.from(owner!.querySelectorAll<HTMLElement>(`a[href="${href}"]`)) : [];
    return { top: this.closest('dialog') ? 500 : top + (anchors.indexOf(this) === 1 ? 200 : 0) } as DOMRect;
  });
  const scroll = vi.spyOn(window, 'scrollBy').mockImplementation(() => undefined);
  const client = new BusinessWorkbenchApiClient();
  const access = { access_revision: 'current', checked_at: '2026-11-26T00:00:00Z',
    expires_at: '2026-11-26T00:01:00Z', content_binding_digest: 'current' };
  const files = vi.spyOn(client, 'sourceFiles').mockResolvedValue({ ...access, source_version_ref: 'version', items: [] });
  vi.spyOn(client, 'sourceFilesAccess').mockResolvedValue(access);
  const citations: NonNullable<Result['citations']> = ['first', 'second'].map(citation_id => ({ citation_id,
    space_ref: 'space', source_ref: 'source', source_version_ref: 'version', source_label: '同一份资料.pdf',
    locator: JSON.stringify({ locator_kind: 'canonical_node', node_ordinal: 1, node_path: ['document', 'text-000001'] }),
    quote: `当前授权证据 ${citation_id}` }));
  const route = '#/chat?conversation_id=original', host = document.createElement('div');
  document.body.append(host); const root = createRoot(host);
  const render = async (current: string, authorized: boolean, items = citations) => {
    window.location.hash = current;
    await act(async () => root.render(<PreviewReturnBoundary route={current}>
      {current === route && <article data-reading-key="original-message"><TaskResult client={client}
        result={authorized ? { task_ref: 'task', state: 'completed', outputs: [
          { kind: 'document', output_ref: 'other', title: '同名报告', markdown: '另一份正文[^1][^2]。' },
          { kind: 'document', output_ref: 'out_answer', title: '同名报告', markdown: withAnchor ? '第一处 [^1] 与第二处 [^2]。\n\n再次引用 [^1] 与 [^2]。' : '核对引用。' }],
          citations: items, output_evidence: {
            other: { citation_numbers: [1, 2], limitation_indexes: [] },
            out_answer: { citation_numbers: [1, 2], limitation_indexes: [] },
          } } : null} /></article>}
    </PreviewReturnBoundary>));
  };
  const nextFrame = async () => {
    const callbacks = [...frames.values()]; frames.clear();
    await act(async () => callbacks.forEach(callback => callback(0)));
  };
  try {
    await render(route, true);
    host.querySelector('details')!.open = true;
    const output = () => host.querySelector<HTMLElement>('[data-output-ref="out_answer"]')!;
    const trigger = withAnchor ? output().querySelectorAll<HTMLElement>('a[href="#citation-2"]')[1]
      : output().querySelector<HTMLElement>('[data-citation="2"] [data-citation-open]')!;
    trigger.focus(); await act(async () => trigger.click());
    if (withAnchor) await act(async () => host.querySelector<HTMLButtonElement>('dialog nav button')!.click());
    const link = host.querySelector<HTMLAnchorElement>('dialog a[href^="#/preview?"]')!, href = link.getAttribute('href')!;
    link.addEventListener('click', event => event.preventDefault());
    await act(async () => link.click());
    await render(href, false);
    await render(route, false);
    expect(host.textContent).not.toContain('当前授权证据'); expect(scroll).not.toHaveBeenCalled();
    top = 638;
    await render(route, true, [...citations].reverse());
    await nextFrame();
    const restored = withAnchor ? output().querySelectorAll<HTMLElement>('a[href="#citation-1"]')[1]
      : output().querySelector<HTMLElement>('[data-citation="1"] [data-citation-open]');
    expect(document.activeElement).toBe(restored);
    expect(scroll).toHaveBeenCalledWith(0, 600);
    expect(host.querySelector('dialog')).toBeNull();
    expect(files).toHaveBeenCalledOnce();
    if (!withAnchor) expect(output().querySelector<HTMLDetailsElement>('.citation-list')!.open).toBe(true);
    await nextFrame();
  } finally {
    await act(async () => root.unmount());
  }
});
