/** 验证切片分页沿用已确认构建版本，重试和资料切换不混用其他版本或迟到正文。 */
// @vitest-environment jsdom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { BusinessWorkbenchApiClient, type StoredSlicePage } from '../api/client';
import { ContentDistribution } from './ContentDistribution';
import { StoredSlices } from './StoredSlices';

const access = { access_revision: 'revision', checked_at: '2026-10-18T00:00:00Z',
  expires_at: '2026-10-18T00:01:00Z', content_binding_digest: 'digest' };
function page(version: string, after?: string): StoredSlicePage {
  return { ...access, source_version_ref: 'source-version', material_ref: 'material',
    knowledge_version_ref: version, knowledge_versions: ['build-a', 'build-b'], after_ref: after ?? null,
    next_after_ref: after ? null : 'slice-1', items: [{ evidence_unit_ref: after ? 'slice-2' : 'slice-1',
      ordinal: after ? 1 : 0, start_byte: 0, end_byte_exclusive: 10, token_count: 10, requires_context: false,
      text: `${version} ${after ? '第二页' : '首页'}`, truncated: false }] };
}
function setup() {
  vi.useFakeTimers(); vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.stubGlobal('BroadcastChannel', class { onmessage = null; close() {} });
  vi.spyOn(document, 'hidden', 'get').mockReturnValue(false);
  const client = new BusinessWorkbenchApiClient();
  const read = vi.spyOn(client, 'storedSlices');
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  const click = (label: string) => act(async () => {
    const button = [...host.querySelectorAll('button')].find(item => item.textContent === label);
    if (!button) throw new Error(`缺少切片操作：${label}`);
    button.click();
  });
  return { client, read, host, root, click };
}
afterEach(() => { vi.useRealTimers(); vi.restoreAllMocks(); vi.unstubAllGlobals(); document.body.replaceChildren(); });

it('内容分布自动选定构建后，发布新版本不会改变下一页及重新读取的版本', async () => {
  const { client, read, host, root, click } = setup();
  let active = 'build-a';
  read.mockImplementation(async (_space, _source, _material, version, after) => page(version ?? active, after));
  vi.spyOn(client, 'sourcePreview').mockResolvedValue({ ...access, source_version_ref: 'source-version', after_ref: null,
    next_after_ref: null, items: [{ material_ref: 'material', material_kind: 'prose', text: '原文', truncated: false }] });
  try {
    await act(async () => root.render(<ContentDistribution client={client} spaceRef="space" versionRef="source-version" />));
    await click('检索切片'); expect(host.textContent).toContain('build-a 首页');
    active = 'build-b';
    await click('下一页切片');
    expect(read.mock.lastCall?.slice(3, 5)).toEqual(['build-a', 'slice-1']);
    expect(host.textContent).toContain('build-a 第二页');
    await click('重新读取切片');
    expect(read.mock.lastCall?.slice(3, 5)).toEqual(['build-a', undefined]);
    expect(read).toHaveBeenCalledTimes(3);
  } finally { await act(async () => root.unmount()); }
});

it('切片续页失败后仍按原构建重试，手动选择新版本只读取一次', async () => {
  const { client, read, host, root, click } = setup();
  read.mockResolvedValueOnce(page('build-a')).mockRejectedValueOnce(new Error('暂时不可读取'))
    .mockImplementation(async (_space, _source, _material, version, after) => page(version ?? 'build-b', after));
  try {
    await act(async () => root.render(<StoredSlices client={client} spaceRef="space" versionRef="source-version" materialRef="material" />));
    await click('下一页切片'); expect(host.textContent).toContain('暂时不可读取');
    await click('重新读取切片');
    expect(read.mock.lastCall?.slice(3, 5)).toEqual(['build-a', undefined]);
    await act(async () => {
      const select = host.querySelector('select')!; select.value = 'build-b'; select.dispatchEvent(new Event('change', { bubbles: true }));
    });
    expect(read.mock.lastCall?.slice(3, 5)).toEqual(['build-b', undefined]);
    expect(read).toHaveBeenCalledTimes(4); expect(host.textContent).toContain('build-b 首页');
  } finally { await act(async () => root.unmount()); }
});

it('切换引用指定构建时取消原读取，迟到切片不能覆盖新版本', async () => {
  const { client, read, host, root } = setup();
  let finish!: (value: StoredSlicePage) => void, oldSignal!: AbortSignal;
  read.mockImplementationOnce((_space, _source, _material, _version, _after, signal) => {
    oldSignal = signal!; return new Promise(resolve => { finish = resolve; });
  }).mockResolvedValue(page('build-b'));
  const render = (initialVersion: string) => act(async () => root.render(<StoredSlices client={client}
    spaceRef="space" versionRef="source-version" materialRef="material" initialVersion={initialVersion} />));
  try {
    await render('build-a'); await render('build-b');
    expect(oldSignal.aborted).toBe(true);
    await act(async () => finish(page('build-a')));
    expect(read.mock.lastCall?.[3]).toBe('build-b');
    expect(host.textContent).toContain('build-b 首页'); expect(host.textContent).not.toContain('build-a 首页');
  } finally { await act(async () => root.unmount()); }
});

it('权限续验失败撤下正文后，重新读取仍核对原构建而不转向新活动版本', async () => {
  const { client, read, host, root, click } = setup();
  let active = 'build-a';
  read.mockImplementation(async (_space, _source, _material, version, after) => page(version ?? active, after));
  const renew = vi.spyOn(client, 'storedSlicesAccess').mockRejectedValue(new Error('续验暂不可用'));
  try {
    await act(async () => root.render(<StoredSlices client={client} spaceRef="space" versionRef="source-version" materialRef="material" />));
    active = 'build-b';
    await act(async () => vi.advanceTimersByTimeAsync(2000));
    expect(renew.mock.lastCall?.[3]).toBe('build-a');
    expect(host.textContent).not.toContain('build-a 首页');
    await click('重新读取切片');
    expect(read.mock.lastCall?.[3]).toBe('build-a'); expect(read).toHaveBeenCalledTimes(2);
    expect(host.textContent).toContain('build-a 首页');
  } finally { await act(async () => root.unmount()); }
});


it('已构建但无索引片段与需要原文上下文的定位片段分别说明', async () => {
  const { client, read, host, root, click } = setup();
  const empty = { ...page('build-a'), items: [], next_after_ref: null };
  const fragment = page('build-a'); fragment.items[0].requires_context = true;
  read.mockResolvedValueOnce(empty).mockResolvedValueOnce(fragment);
  try {
    await act(async () => root.render(<StoredSlices client={client} spaceRef="space" versionRef="source-version" materialRef="material" />));
    expect(host.textContent).toContain('此构建版本未为当前结构建立检索切片');
    expect(host.textContent).not.toContain('尚未构建检索切片');
    await click('重新读取切片');
    const positions = host.querySelector<HTMLDetailsElement>('.stored-slices article details')!;
    expect(positions.open).toBe(false);
    expect(positions.querySelector('summary')?.textContent).toContain('仅供定位');
    expect(positions.textContent).toContain('此片段用于检索定位');
    expect(positions.textContent).toContain('材料字节范围');
    expect(host.querySelector('.stored-slices article pre')?.textContent).toContain('build-a 首页');
  } finally { await act(async () => root.unmount()); }
});
