/** 验证发布工作区的版本预览与编辑提交边界。 */
// @vitest-environment jsdom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { mockDialogMethods } from '../shared/browser.test-support';
import { BusinessWorkbenchApiClient, BusinessWorkbenchApiError, type KnowledgeMutation, type Publication, type SourceUseTerms } from '../api/client';
import { catalogFixture, spaceFixture } from '../knowledge/catalog.test-support';
import { useKnowledgeOperations } from '../knowledge/useKnowledgeOperations';
import type { KnowledgeMutationResult } from '../knowledge/useKnowledgeMutation';
import { publicationFixture, publicationRef as ref } from './publication.test-support';
import { SpaceRelease } from './SpaceRelease';
import { useWorkbenchRouter } from '../shell/router';

function fixture(initialSpace = spaceFixture({ space_ref: ref(1) })) {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.stubGlobal('BroadcastChannel', class { onmessage = null; close() {} });
  mockDialogMethods();
  const client = new BusinessWorkbenchApiClient(), service = publicationFixture(client), leave = vi.fn();
  let space = initialSpace;
  const submit = vi.fn(async (request: KnowledgeMutation): Promise<KnowledgeMutationResult> => ({
    status: 'rejected', operationRef: request.body.operation_ref, message: '未设置提交替身'
  }));
  service.sources.push({ ...service.sources[0], source_ref: ref(4), source_version_ref: ref(5), source_label: '第二份资料' });
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  window.history.replaceState(null, '', `#/admin?space_ref=${ref(1)}&page=release`);
  let router!: ReturnType<typeof useWorkbenchRouter>;
  function Page() {
    router = useWorkbenchRouter();
    const observer = useKnowledgeOperations(client);
    if (router.route.knowledge?.page !== 'release') return null;
    const releaseRoute = router.route.knowledge;
    return <SpaceRelease client={client} observer={observer} spaceRef={ref(1)} space={space}
      publicationRef={releaseRoute.publicationRef}
      onPublicationChange={publicationRef => router.navigate({ ...router.route,
        knowledge: { ...releaseRoute, publicationRef } }, 'replace')}
      disabled={false} onClose={leave} onChanged={() => {}} onSubmit={submit} />;
  }
  const button = (label: string) => [...host.querySelectorAll<HTMLButtonElement>('button')].find(item => item.textContent === label)!;
  const click = (label: string) => act(async () => {
    await vi.waitFor(() => expect(button(label)).toBeDefined()); button(label).click();
  });
  const choices = () => [...host.querySelectorAll<HTMLInputElement>('.release-source-row input[type=checkbox]')];
  return { client, service, host, leave, choices, button, click, submit,
    updateSpace: (value: typeof space) => act(async () => { space = value; root.render(<Page />); }),
    navigatePublication: (publicationRef: string) => act(async () => router.navigate({ ...router.route,
      knowledge: { ...router.route.knowledge!, page: 'release', publicationRef } })),
    navigateAway: () => act(async () => router.navigate({ workspace: 'materials', knowledge: { page: 'sources' } })),
    unmountPage: () => act(async () => root.render(null)),
    render: async (expectDraft = true) => {
      await act(async () => root.render(<Page />));
      if (expectDraft) await act(async () => { await vi.waitFor(() => {
        expect(button('确认并发布').disabled).toBe(false); expect(choices().length).toBeGreaterThan(0);
      }); });
    },
    close: () => act(async () => { root.unmount(); host.remove(); }) };
}
afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); sessionStorage.clear(); });

it('使用条件阻断保留采用事实，按实际条款来源修正后重读预检且保留未保存选择', async () => {
  const f = fixture();
  const terms: SourceUseTerms = { title: '版本授权', coverage: '合成资料', basis_kind: 'owner_permission',
    evidence_text: '合成授权说明', rights_holder: null, valid_from: '2020-01-01T00:00:00Z', expires_at: null };
  vi.mocked(f.client.publicationDraftException).mockResolvedValue(terms);
  f.service.preflight.mockImplementation(async () => {
    const snapshot = f.service.snapshot();
    const usage_blockers = [
      { source_version_ref: ref(3), terms_source: 'space_rule' as const, reason: 'expired' as const },
      ...(!f.service.saveException.mock.calls.length ? [
        { source_version_ref: ref(5), terms_source: 'version_exception' as const, reason: 'not_yet_valid' as const },
      ] : []),
    ].filter(item => snapshot.sources.some(source => source.source_version_ref === item.source_version_ref));
    return { snapshot: { ...snapshot, blockers: usage_blockers.length ? ['publication_use_terms_required'] : [] }, usage_blockers };
  });
  try {
    await f.render(false);
    const rows = [...f.host.querySelectorAll('.release-source-row')];
    expect(rows).toHaveLength(2);
    expect(rows.every(row => row.textContent?.includes('已纳入 · 使用条件待处理'))).toBe(true);
    expect(f.host.textContent).not.toContain('本次采用范围尚未确定');
    expect(f.button('确认并发布').disabled).toBe(true);
    const blockers = f.host.querySelectorAll('[aria-label="使用条件待处理"] li');
    expect(blockers[0].querySelector('strong')?.textContent).toBe('待发布资料 · v2');
    expect(blockers[0].closest('details')?.open).toBe(false);
    expect(blockers[0].closest('details')?.querySelector('summary')?.textContent).toContain('空间使用规则已到期 · 1 个版本');
    expect(blockers[1].closest('details')?.open).toBe(true);
    expect(blockers[1].querySelector('strong')?.textContent).toBe('第二份资料 · v2');
    expect(blockers[1].querySelector('button')?.textContent).toBe('修改本版本例外');
    await f.click('修改空间规则');
    expect(f.host.querySelector('[aria-label="修正使用条件"]')?.textContent)
      .toContain('适用于未设置版本例外的待确认资料');
    await f.click('取消');
    await act(async () => f.choices()[0].click());
    await f.click('修改本版本例外');
    expect(f.host.querySelector('[aria-label="修正使用条件"]')?.textContent)
      .toContain('只修改 第二份资料 · v2 的使用例外');
    const preflightReads = f.service.preflight.mock.calls.length;
    await act(async () => {
      f.host.querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
      await vi.dynamicImportSettled();
    });
    expect(f.service.saveException).toHaveBeenCalledWith(ref(1), ref(5), { expected_revision: '0', exception_terms: terms });
    await act(async () => { await vi.waitFor(() => expect(f.host.querySelector('[aria-label="使用条件待处理"]')?.textContent)
      .toContain('1 个版本需要修正使用条件')); });
    expect(f.service.preflight).toHaveBeenCalledTimes(preflightReads + 1);
    expect(f.host.querySelector('[aria-label="使用条件待处理"]')?.textContent).not.toContain('本版本使用例外尚未生效');
    expect(f.choices().map(input => input.checked)).toEqual([false, true]);
    expect(f.host.textContent).toContain('有未保存的更改');
    await f.click('保存并核对');
    await act(async () => { await vi.waitFor(() => expect(f.button('确认并发布').disabled).toBe(false)); });
    expect(f.host.querySelector('[aria-label="使用条件待处理"]')).toBeNull();
    expect(f.service.start).not.toHaveBeenCalled();
  } finally { await f.close(); }
});

it('发布资料预览保留版本治理记录，仅正文保留且未到期的版本提供原文入口', async () => {
  const f = fixture();
  const versions = [
    { source_version_ref: ref(3), version_label: '当前有效版', rights_state: 'confirmed', content_retention_state: 'retained' },
    { source_version_ref: ref(6), version_label: '已到期版', rights_state: 'expired', content_retention_state: 'retained' },
    { source_version_ref: ref(7), version_label: '已清退版', rights_state: 'confirmed', content_retention_state: 'deleted' },
    { source_version_ref: ref(8), version_label: '清退中的版本', rights_state: 'confirmed', content_retention_state: 'pending_deletion' },
    { source_version_ref: ref(9), version_label: '保留状态未知版', rights_state: 'confirmed', content_retention_state: 'unknown' },
    { source_version_ref: ref(10), version_label: '待确认分析版', rights_state: 'pending_confirmation', content_retention_state: 'retained' },
  ] as const;
  vi.spyOn(f.client, 'catalog').mockImplementation(async view => catalogFixture(view, {
    items: versions.map(item => ({ ...item, ref: item.source_version_ref })),
  }));
  try {
    await f.render();
    const title = f.host.querySelector<HTMLButtonElement>('.release-source-title button')!;
    expect(title.getAttribute('aria-label')).toContain('查看资料');
    await act(async () => title.click());
    expect(title.getAttribute('aria-expanded')).toBe('true');
    const preview = f.host.querySelector('[aria-label="资料预览"]')!;
    const rows = [...preview.querySelectorAll('article')];
    expect(rows).toHaveLength(versions.length);
    expect(rows.filter(row => row.querySelector('a')).map(row => row.querySelector('strong')?.textContent))
      .toEqual(['当前有效版', '待确认分析版']);
    expect(rows[1].textContent).toContain('此版本已到期，不能读取或引用');
    expect(rows[2].textContent).toContain('正文已清退，版本治理记录仍保留');
    expect(rows[3].textContent).toContain('正文清退中');
    expect(rows[4].textContent).toContain('正文保留状态待核对');
  } finally { await f.close(); }
});

it('没有活动发布时停止轮询，受理后路由保留终态，重载和前进后退恢复同一流程', async () => {
  const f = fixture(); vi.useFakeTimers();
  const tick = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
  try {
    await f.render(); const idleReads = f.service.read.mock.calls.length;
    await tick(10_000); expect(f.service.read).toHaveBeenCalledTimes(idleReads);
    const historyLength = history.length;
    await f.click('确认并发布');
    const reference = f.service.current()!.publication_ref;
    expect(new URLSearchParams(location.hash.split('?')[1]).get('publication_ref')).toBe(reference);
    expect(history.length).toBe(historyLength);
    f.service.advance('published'); await tick(2_001);
    expect(f.button('准备下一次发布')).toBeDefined();
    const terminalReads = f.service.read.mock.calls.length;
    await tick(10_000); expect(f.service.read).toHaveBeenCalledTimes(terminalReads);
    await f.unmountPage(); await f.render(false); await tick(1);
    expect(f.host.querySelector('[aria-label="发布进度"] h3')?.textContent).toBe('已发布');
    await f.navigateAway();
    await act(async () => { history.back(); await vi.advanceTimersByTimeAsync(100); });
    expect(f.button('准备下一次发布')).toBeDefined();
    await act(async () => { history.forward(); await vi.advanceTimersByTimeAsync(100); });
    expect(f.host.querySelector('.space-release-page')).toBeNull();
    await act(async () => { history.back(); await vi.advanceTimersByTimeAsync(100); });
    await f.click('准备下一次发布'); await tick(1);
    expect(new URLSearchParams(location.hash.split('?')[1]).has('publication_ref')).toBe(false);
    expect(f.button('确认并发布').disabled).toBe(false);
    expect(f.service.start).toHaveBeenCalledTimes(1);
  } finally { await f.close(); vi.useRealTimers(); }
});

it('恢复服务端活动流程时补全地址，不再次发起发布', async () => {
  const f = fixture();
  await f.client.startPublication(ref(1), { publication_ref: ref(30), draft_revision: '0', snapshot_digest: f.service.snapshot().snapshot_digest });
  try {
    await f.render(false);
    await act(async () => { await vi.waitFor(() => expect(location.hash).toContain(`publication_ref=${ref(30)}`)); });
    expect(f.service.start).toHaveBeenCalledTimes(1);
    expect(f.button('停止本次发布')).toBeDefined();
  } finally { await f.close(); }
});

it.each(['受理', '拒绝'] as const)('切换同空间的发布记录后，迟到%s只结算原请求，不恢复旧路由', async outcome => {
  const f = fixture();
  const original = await f.client.startPublication(ref(1), { publication_ref: ref(30),
    draft_revision: '0', snapshot_digest: f.service.snapshot().snapshot_digest });
  const history: Publication = { ...original, publication_ref: ref(31), phase: 'published',
    completed_at: original.accepted_at, actions: [] };
  f.service.read.mockImplementation(async (_space, reference) => reference === history.publication_ref ? history : f.service.current());
  let complete!: (value: Publication) => void, reject!: (reason: unknown) => void;
  const pending = new Promise<Publication>((resolve, fail) => { complete = resolve; reject = fail; });
  const action = f.service.action.getMockImplementation()!;
  f.service.action.mockImplementationOnce(async (...args) => { if (outcome === '受理') await action(...args); return pending; });
  try {
    await f.render(false); await f.click('停止本次发布');
    await f.navigatePublication(history.publication_ref);
    await act(async () => { await vi.waitFor(() => expect(f.host.querySelector('[aria-label="发布进度"] h3')?.textContent).toBe('已发布')); });
    await act(async () => {
      if (outcome === '受理') complete(f.service.current()!);
      else reject(new BusinessWorkbenchApiError('原发布的停止请求未被接受', 'revision_conflict', '', 409));
    });
    expect(new URLSearchParams(location.hash.split('?')[1]).get('publication_ref')).toBe(history.publication_ref);
    expect(f.host.querySelector('[aria-label="发布进度"] h3')?.textContent).toBe('已发布');
    expect(f.service.action).toHaveBeenCalledTimes(1);
    expect(f.host.querySelector('[aria-label="发布请求待核对"]')).toBeNull();
    expect(f.host.textContent).not.toContain('原发布的停止请求未被接受');
  } finally { await f.close(); }
});

it('发布响应丢失按原身份恢复并更新地址，核对不新建第二次发布', async () => {
  const f = fixture(), start = f.service.start.getMockImplementation()!;
  f.service.start.mockImplementationOnce(async (...args) => { await start(...args); throw new TypeError('响应中断'); });
  try {
    await f.render(); await f.click('确认并发布');
    await act(async () => { await vi.waitFor(() => expect(location.hash).toContain(`publication_ref=${f.service.current()!.publication_ref}`)); });
    expect(f.button('核对原请求')).toBeDefined();
    await f.click('核对原请求');
    expect(f.service.start.mock.calls[1]).toEqual(f.service.start.mock.calls[0]);
    expect(f.host.querySelector('[aria-label="发布请求待核对"]')).toBeNull();
  } finally { await f.close(); }
});

it('连续勾选只更改工作副本，一次保存完整选择并只预检一次', async () => {
  const f = fixture();
  try {
    await f.render(); const reads = f.service.preflight.mock.calls.length;
    await act(async () => f.choices().forEach(input => input.click()));
    expect(f.choices().map(input => input.checked)).toEqual([false, false]);
    expect(f.service.saveDraft).not.toHaveBeenCalled(); expect(f.service.preflight).toHaveBeenCalledTimes(reads);
    expect(f.button('确认并发布').disabled).toBe(true);
    await f.click('保存并核对');
    expect(f.service.saveDraft).toHaveBeenCalledExactlyOnceWith(ref(1), expect.objectContaining({
      expected_revision: '0', excluded_version_refs: [ref(3), ref(5)] }));
    await act(async () => { await vi.waitFor(() => expect(f.service.preflight).toHaveBeenCalledTimes(reads + 1)); });
  } finally { await f.close(); }
});

it.each(['保存并离开', '放弃并离开', '继续编辑'])('离开未保存范围时可%s', async action => {
  const f = fixture();
  try {
    await f.render(); await act(async () => f.choices()[0].click()); await f.click('返回资料');
    expect(f.host.querySelector<HTMLDialogElement>('dialog')?.open).toBe(true);
    expect(f.leave).not.toHaveBeenCalled(); await f.click(action);
    expect(f.leave).toHaveBeenCalledTimes(action === '继续编辑' ? 0 : 1);
    expect(f.service.saveDraft).toHaveBeenCalledTimes(action === '保存并离开' ? 1 : 0);
    expect(f.service.start).not.toHaveBeenCalled();
    if (action === '继续编辑') expect(f.choices()[0].checked).toBe(false);
  } finally { await f.close(); }
});

it('规则和版本例外的未保存输入保护离开，恢复初值或明确放弃后解除保护', async () => {
  const f = fixture();
  const beforeUnload = () => {
    const event = new Event('beforeunload', { cancelable: true }); window.dispatchEvent(event);
    return event.defaultPrevented;
  };
  try {
    await f.render();
    for (const label of ['编辑空间使用规则', '本版本使用例外']) {
      await f.click(label);
      await act(async () => { await vi.waitFor(() => expect(f.host.querySelector('form input')).not.toBeNull()); });
      const input = f.host.querySelector<HTMLInputElement>('form input')!, original = input.value;
      const change = (value: string) => act(async () => {
        Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, value);
        input.dispatchEvent(new Event('input', { bubbles: true }));
      });
      expect(beforeUnload()).toBe(false);
      await change('尚未保存的使用依据');
      expect(beforeUnload()).toBe(true);
      const priorLeaves = f.leave.mock.calls.length;
      await f.click('返回资料');
      expect(f.host.querySelector<HTMLDialogElement>('dialog')?.open).toBe(true);
      expect(f.leave).toHaveBeenCalledTimes(priorLeaves);
      expect(f.button('保存并离开')).toBeUndefined();
      await f.click('继续编辑');
      expect(input.value).toBe('尚未保存的使用依据');
      await change(original); expect(beforeUnload()).toBe(false);
      await change('明确放弃的使用依据');
      await f.click('返回资料'); await f.click('放弃并离开');
      expect(f.leave).toHaveBeenCalledTimes(priorLeaves + 1);
      expect(f.host.querySelector('form')).toBeNull(); expect(beforeUnload()).toBe(false);
    }
    expect(f.service.saveDraft).not.toHaveBeenCalled(); expect(f.service.saveException).not.toHaveBeenCalled();
    expect(f.service.start).not.toHaveBeenCalled();
  } finally { await f.close(); }
});

it.each(['rule', 'exception'] as const)('后台刷新 %s 后旧表单保留原修订，冲突不覆盖新条款', async kind => {
  const terms: SourceUseTerms = { title: '原使用条件', coverage: '合成资料', basis_kind: 'owner_permission',
    evidence_text: '合成授权说明', rights_holder: null, valid_from: '2020-01-01T00:00:00Z', expires_at: null };
  const changed = { ...terms, title: '其他页面保存的条件', coverage: '本空间全部独立新来源' };
  const space = spaceFixture({ space_ref: ref(1), access_revision: '1', usage_rule_revision: '1', usage_rule: {
    terms, confirmed_at: terms.valid_from, operation_ref: ref(20), operator_identity_source: 'workbench', operator_ref: 'fixture-admin'
  } });
  const f = fixture(space), conflict = '使用条件已变化，请取消后重新打开编辑。';
  const saveException = f.service.saveException.getMockImplementation()!;
  f.service.saveException.mockImplementation(async (...args) => {
    if (args[2].expected_revision !== f.service.snapshot().draft_revision)
      throw new BusinessWorkbenchApiError(conflict, 'revision_conflict', '', 409);
    return saveException(...args);
  });
  f.submit.mockImplementation(async request => {
    if (request.name !== 'businessWorkbenchKnowledgeSetUsageRule') throw Error('未预期的管理命令');
    if (request.body.expected_rule_revision !== '2') return { status: 'rejected', operationRef: request.body.operation_ref, message: conflict };
    return { status: 'accepted', operation: { ...catalogFixture('operations', { items: [{
      operation_ref: request.body.operation_ref, space_ref: ref(1), command_type: 'space.usage_rule.set.v1'
    }] }).items[0], space_ref: ref(1), observed_at: terms.valid_from, result_digest: null } };
  });
  const open = kind === 'rule' ? '编辑空间使用规则' : '本版本使用例外';
  const submit = () => act(async () => {
    f.host.querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
    await vi.dynamicImportSettled();
  });
  try {
    if (kind === 'exception') await f.client.savePublicationDraftException(ref(1), ref(3), { expected_revision: '0', exception_terms: terms });
    await f.render();
    if (kind === 'exception') await act(async () => f.choices()[0].click());
    await f.click(open);
    if (kind === 'rule') await f.updateSpace({ ...space, access_revision: '2', usage_rule_revision: '2',
      usage_rule: { ...space.usage_rule!, terms: changed, auto_publish_new_sources: true } });
    else {
      await f.client.savePublicationDraftException(ref(1), ref(3), { expected_revision: '1', exception_terms: changed });
      await f.click('重新核对变更');
    }
    expect(f.host.querySelector<HTMLInputElement>('form input')?.value).toBe(terms.title);
    const unloading = new Event('beforeunload', { cancelable: true }); window.dispatchEvent(unloading);
    expect(unloading.defaultPrevented).toBe(kind === 'exception');
    await submit();
    if (kind === 'rule') expect(f.submit.mock.calls.at(-1)?.[0].body).toMatchObject({ expected_rule_revision: '1', expected_access_revision: '1' });
    else expect(f.service.saveException.mock.calls.at(-1)?.[2].expected_revision).toBe('1');
    expect(f.host.textContent).toContain(conflict);
    expect(f.host.querySelector<HTMLInputElement>('form input')?.value).toBe(terms.title);
    await f.click('取消'); await f.click(open);
    expect(f.host.querySelector<HTMLInputElement>('form input')?.value).toBe(changed.title);
    await submit(); expect(f.host.querySelector('form')).toBeNull();
    if (kind === 'rule') expect(f.submit.mock.calls.at(-1)?.[0].body).toMatchObject({ expected_rule_revision: '2', expected_access_revision: '2', terms: changed, auto_publish_new_sources: true });
    else {
      expect(f.service.saveException.mock.calls.at(-1)?.[2]).toEqual({ expected_revision: '2', exception_terms: changed });
      expect(f.choices()[0].checked).toBe(false);
      expect(f.host.textContent).toContain('服务端草稿已更新，本地选择仍保留');
      expect(f.button('保存并核对').disabled).toBe(true);
      await f.click('放弃本地更改');
      await f.click('移除使用例外');
      expect(f.service.saveException.mock.calls.at(-1)?.[2]).toEqual({ expected_revision: '3', exception_terms: null });
    }
    expect(f.service.start).not.toHaveBeenCalled();
  } finally { await f.close(); }
});

it.each(['draft', 'exception'] as const)('明确 400 拒绝 %s 保存时保留编辑，不重复读取未变化的草稿与预检', async kind => {
  const f = fixture();
  const terms: SourceUseTerms = { title: '版本授权', coverage: '合成资料', basis_kind: 'owner_permission',
    evidence_text: '合成授权说明', rights_holder: null, valid_from: '2020-01-01T00:00:00Z', expires_at: null };
  vi.mocked(f.client.publicationDraftException).mockResolvedValue(terms);
  const save = kind === 'draft' ? f.service.saveDraft : f.service.saveException;
  save.mockRejectedValue(new BusinessWorkbenchApiError('参数格式被拒绝', 'REQUEST_FIELD_INVALID', '', 400));
  const counts = () => [vi.mocked(f.client.publicationDraft).mock.calls.length, f.service.preflight.mock.calls.length,
    vi.mocked(f.client.publicationDraftException).mock.calls.length];
  try {
    await f.render();
    if (kind === 'draft') await act(async () => f.choices()[0].click());
    else await f.click('本版本使用例外');
    const before = counts();
    if (kind === 'draft') await f.click('保存并核对');
    else await act(async () => {
      f.host.querySelector('[aria-label="修正使用条件"] form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
      await vi.dynamicImportSettled();
    });
    expect(f.host.textContent).toContain('参数格式被拒绝');
    expect(save).toHaveBeenCalledTimes(1); expect(f.service.start).not.toHaveBeenCalled();
    expect(f.service.snapshot().draft_revision).toBe('0');
    if (kind === 'draft') expect(f.choices()[0].checked).toBe(false);
    else expect(f.host.querySelector('[aria-label="修正使用条件"]')).not.toBeNull();
    expect(counts()).toEqual(before);
  } finally { await f.close(); }
});

it('保存响应丢失先核对服务端，采用同一选择后清除脏状态且不重复写入', async () => {
  const f = fixture(), save = f.service.saveDraft.getMockImplementation()!;
  f.service.saveDraft.mockImplementationOnce(async (...args) => { await save(...args); throw new TypeError('响应中断'); });
  try {
    await f.render(); await act(async () => f.choices()[0].click()); await f.click('保存并核对');
    await act(async () => { await vi.waitFor(() => expect(f.button('确认并发布').disabled).toBe(false)); });
    expect(f.service.saveDraft).toHaveBeenCalledTimes(1);
    expect(f.service.snapshot().draft_revision).toBe('1'); expect(f.choices()[0].checked).toBe(false);
    expect(f.host.textContent).not.toContain('有未保存的更改');
  } finally { await f.close(); }
});

it('服务端修订冲突保留本地选择，保存失败不能离开或发布', async () => {
  const f = fixture();
  try {
    await f.render(); await act(async () => f.choices()[0].click());
    await f.client.savePublicationDraft(ref(1), { expected_revision: '0', mode: 'selected', included_version_refs: [ref(3)] });
    f.service.saveDraft.mockRejectedValueOnce(new BusinessWorkbenchApiError('草稿已被其他页面更新', 'revision_conflict', '', 409));
    await f.click('返回资料'); await f.click('保存并离开');
    await act(async () => { await vi.waitFor(() => expect(f.host.textContent).toContain('服务端草稿已更新')); });
    expect(f.choices().map(input => input.checked)).toEqual([false, true]);
    expect(f.leave).not.toHaveBeenCalled(); expect(f.button('确认并发布').disabled).toBe(true);
    expect(f.host.querySelector<HTMLDialogElement>('dialog')?.open).toBe(true);
    expect(f.service.saveDraft.mock.calls.at(-1)?.[1].expected_revision).toBe('0');
    await f.click('继续编辑'); await f.click('按当前修订保留本地选择'); await f.click('保存并核对');
    expect(f.service.saveDraft.mock.calls.at(-1)?.[1]).toMatchObject({ expected_revision: '1', excluded_version_refs: [ref(3)] });
  } finally { await f.close(); }
});
