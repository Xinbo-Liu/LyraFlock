/** 分享页面保留既有非本人规则，须显式选择后才能形成新权限命令。 */
// @vitest-environment jsdom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { expect, it, vi } from 'vitest';
import { BusinessWorkbenchApiClient, type KnowledgeMutation } from '../api/client';
import { catalogFixture, fixtureRef, sourceFixture, spaceFixture } from '../knowledge/catalog.test-support';
import { SourceSharing } from './SourceSharing';

it('空允许集不能显示为本人可见，也不能未经选择自动覆盖', async () => {
  const client = new BusinessWorkbenchApiClient();
  vi.spyOn(client, 'catalog').mockImplementation(async view => catalogFixture(view, { items: [{
    ref: fixtureRef(2), source_ref: fixtureRef(2), policy_count: 1, policy: {
      policy_kind: 'restricted', allow: { user_account_refs: [], department_refs: [], position_refs: [] },
      deny: { user_account_refs: [], department_refs: [], position_refs: [] }, required_scope_refs: [],
      effective_at: '2020-01-01T00:00:00Z', expires_at: null
    }
  }], next_after_ref: null }));
  const submit = vi.fn<(value: KnowledgeMutation) => Promise<boolean>>().mockResolvedValue(true);
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host);
  try {
    vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
    await act(async () => root.render(<SourceSharing client={client} space={spaceFixture({ access_revision: '3' })}
      source={sourceFixture({})} onSubmit={submit} />));
    expect(host.textContent).toContain('资料包含独立的访问规则');
    expect(host.querySelector<HTMLButtonElement>('button[type="submit"]')?.disabled).toBe(true);
    await act(async () => {
      const select = host.querySelector('select')!;
      select.value = 'private'; select.dispatchEvent(new Event('change', { bubbles: true }));
    });
    const save = () => host.querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
    const serverTime = '2026-03-12T14:50:06.112345Z';
    const response = (timestamp: string) => new Response(JSON.stringify({
      success: true, data: {}, timestamp, error: null, trace_id: 'trc_' + 'a'.repeat(32)
    }));
    const fetcher = vi.fn<typeof fetch>().mockResolvedValueOnce(response('invalid')).mockResolvedValueOnce(response(serverTime));
    vi.stubGlobal('fetch', fetcher);
    await act(async () => { save(); });
    expect(submit).not.toHaveBeenCalled();
    expect(host.querySelector('[role="alert"]')?.textContent).toContain('分享范围未提交');
    await act(async () => { save(); save(); });
    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(submit).toHaveBeenCalledTimes(1);
    expect(submit).toHaveBeenCalledWith(expect.objectContaining({
      name: 'businessWorkbenchShareSource', body: expect.objectContaining({
        mode: 'private', expected_access_revision: '3', effective_at: serverTime, user_refs: [], department_refs: []
      })
    }));
    let late!: (value: Response) => void;
    fetcher.mockImplementationOnce(() => new Promise(resolve => { late = resolve; }));
    await act(async () => { save(); });
    await act(async () => root.render(null));
    expect(fetcher.mock.calls[2][1]?.signal?.aborted).toBe(true);
    await act(async () => late(response(serverTime)));
    expect(submit).toHaveBeenCalledTimes(1);
  } finally { await act(async () => root.unmount()); host.remove(); vi.restoreAllMocks(); vi.unstubAllGlobals(); }
});
