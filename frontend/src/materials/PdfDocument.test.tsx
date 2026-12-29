/** PDF 页码只接受有效整数，换页失败不能残留旧页位图或污染下一页状态。 */
// @vitest-environment jsdom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { getDocument } from 'pdfjs-dist';
import PdfDocument from './PdfDocument';

vi.mock('pdfjs-dist', () => ({ getDocument: vi.fn(), GlobalWorkerOptions: {} }));
vi.mock('pdfjs-dist/build/pdf.worker.min.mjs?url', () => ({ default: 'pdf-worker.mjs' }));
afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); document.body.replaceChildren(); });

async function mount(initialPage = 1) {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const cancel = vi.fn();
  const destroy = vi.fn().mockResolvedValue(undefined);
  const render = vi.fn().mockImplementation(() => ({ promise: Promise.resolve(), cancel }));
  const getPage = vi.fn().mockImplementation(async () => ({
    getViewport: ({ scale }: { scale: number }) => ({ width: 600 * scale, height: 800 * scale }), render,
  }));
  vi.mocked(getDocument).mockReturnValue({ promise: Promise.resolve({ numPages: 3, getPage }), destroy } as unknown as ReturnType<typeof getDocument>);
  const blob = new Blob();
  Object.defineProperty(blob, 'arrayBuffer', { value: async () => new ArrayBuffer(0) });
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host);
  await act(async () => root.render(<PdfDocument blob={blob} initialPage={initialPage} />));
  return { host, getPage, render, cancel, destroy,
    async locate(next: number) { await act(async () => root.render(<PdfDocument blob={blob} initialPage={next} />)); },
    async page(value: string) {
      const input = host.querySelector('input')!;
      await act(async () => {
        Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, value);
        input.dispatchEvent(new Event('input', { bubbles: true }));
      });
    },
    async close() { await act(async () => root.unmount()); },
  };
}

it('小数和越界页码不进入 PDF 渲染，合法翻页仍可用', async () => {
  const view = await mount();
  try {
    for (const value of ['1.5', '0', '4']) await view.page(value);
    expect(view.getPage.mock.calls).toEqual([[1]]);
    expect(view.host.querySelector('input')!.value).toBe('1');
    await view.page('3');
    expect(view.getPage.mock.calls).toEqual([[1], [3]]);
    expect(view.host.querySelector('[role="alert"]')).toBeNull();
  } finally { await view.close(); }
  expect(view.destroy).toHaveBeenCalledOnce();
});

it('缩放后按阅读宽度重绘，切页保留倍率，适应宽度恢复初始视图', async () => {
  let resize: () => void;
  const disconnect = vi.fn();
  vi.stubGlobal('ResizeObserver', class {
    constructor(callback: () => void) { resize = callback; }
    observe() {}
    disconnect = disconnect;
  });
  const view = await mount();
  try {
    const sheet = view.host.querySelector<HTMLElement>('.file-image-canvas')!;
    const canvas = view.host.querySelector('canvas')!;
    const press = async (label: string) => act(async () => {
      view.host.querySelector<HTMLButtonElement>(`[aria-label="${label}"]`)!.click();
    });
    const width = (n: number) => {
      Object.defineProperty(sheet, 'clientWidth', { value: n, configurable: true });
      resize();
    };
    width(320);
    const original = canvas.width;
    await press('放大PDF');
    expect(sheet.style.width).toBe('125%');
    width(400);
    expect(canvas.width).toBeGreaterThan(original);
    await press('下一页');
    expect(sheet.style.width).toBe('125%');
    expect(view.getPage.mock.calls).toEqual([[1], [2]]);
    await press('适应宽度');
    expect(sheet.style.width).toBe('100%');
    width(320);
    expect(canvas.width).toBe(original);
    await press('放大阅读');
    expect(sheet.style.width).toBe('150%');
    await press('适应宽度');
    expect(sheet.style.width).toBe('100%');
    await press('放大此处至 150%');
    expect(sheet.style.width).toBe('150%');
    await press('恢复整页宽度');
    expect(sheet.style.width).toBe('100%');
  } finally { await view.close(); }
  expect(disconnect).toHaveBeenCalledTimes(2);
});

it('页面渲染失败清除旧位图，恢复后清除本页错误并取消旧任务', async () => {
  const view = await mount();
  try {
    const canvas = view.host.querySelector('canvas')!;
    expect(canvas.width).toBeGreaterThan(0);
    view.render.mockImplementationOnce(() => ({ promise: Promise.reject(new Error('bad page')), cancel: view.cancel }));
    await view.page('2');
    expect(view.host.querySelector('[role="alert"]')?.textContent).toContain('本页渲染失败');
    expect(canvas.width).toBe(0);
    await view.page('3');
    expect(view.host.querySelector('[role="alert"]')).toBeNull();
    expect(canvas.width).toBeGreaterThan(0);
    expect(view.cancel).toHaveBeenCalledTimes(2);
  } finally { await view.close(); }
});

it('引用页码无效时明确说明回退位置，成功渲染不能抹掉定位限制', async () => {
  const view = await mount(5);
  try {
    expect(view.getPage.mock.calls).toEqual([[1]]);
    expect(view.host.querySelector('[role="alert"]')?.textContent).toContain('引用页码无效或超出原文件范围');
    expect(view.host.querySelector('canvas')!.width).toBeGreaterThan(0);
  } finally { await view.close(); }
});

it('同一原件切换引用页码只重新渲染目标页，不重新读取或解析 PDF', async () => {
  const view = await mount();
  const opened = vi.mocked(getDocument).mock.calls.length;
  try {
    await view.locate(2);
    expect(view.getPage.mock.lastCall).toEqual([2]);
    await view.locate(3);
    expect(view.getPage.mock.lastCall).toEqual([3]);
    expect(vi.mocked(getDocument).mock.calls).toHaveLength(opened);
    expect(view.destroy).not.toHaveBeenCalled();
  } finally { await view.close(); }
  expect(view.destroy).toHaveBeenCalledOnce();
});
