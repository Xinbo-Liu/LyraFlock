/** 验证管理操作身份、受理结果和页面选择的实际交互，异步边界使用可控响应。 */
// @vitest-environment jsdom
import { act, useEffect, useState } from 'react';
import { catalogFixture, sourceFixture, spaceFixture } from './catalog.test-support';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { mockDialogMethods } from '../shared/browser.test-support';
import { KnowledgeWorkbench as Library } from './knowledgeSession.test-support';
import { knowledgeRouteForSpaceChange, knowledgeRouteWorkspace, size, sourceReadiness, type KnowledgeRoute } from './knowledgeViews';
import { BusinessWorkbenchApiClient, BusinessWorkbenchApiError,
  type BootstrapData, type BuildPreparation, type CatalogPage, type KnowledgeOperation, type SessionView } from '../api/client';
import type { ProcessingPage, ProcessingStages } from '../api/client';
import { publicationFixture } from '../admin/publication.test-support';
import { FileProcessingCenter } from './FileProcessingCenter';
import { useKnowledgeOperations } from './useKnowledgeOperations';
import { readWorkbenchRoute, workbenchHref } from '../shell/router';

const ref = (value: number) => `01940000-0000-7000-8000-${String(value).padStart(12, '0')}`;
const empty = { items: [], next_after_ref: null };
const space = { ref: ref(1), space_ref: ref(1), access_revision: '2', usage_rule_revision: '0',
  audience_kind: 'organization_private', state: 'active' } as const;

it('空间选择与资料详情展示实际组织、原归属人和分享范围', async () => {
  const { client, catalog, host, root, click } = setup();
  await authenticate(client, 'platform-admin');
  const source = { source_label: '部门资料', owned: false, visibility: 'selected',
    owner: { identity_source: 'workbench', ref: ref(20) }, owner_display_name: 'research-member' };
  catalog.mockImplementation(async view => catalogFixture(view,
    view === 'spaces' || view === 'space' ? { items: [{ ...space, organization_context_ref: 'research-office' }] }
      : view === 'sources' || view === 'source' ? { items: [source] } : empty));
  try {
    await act(async () => root.render(<KnowledgeWorkbench client={client} page="sources" visible />));
    expect(host.querySelector('.knowledge-scope-current')?.textContent).toContain('组织空间 · research-office');
    await act(async () => host.querySelector<HTMLButtonElement>('.library-status')!.click());
    expect(host.querySelector('.library-file-meta .source-ownership')?.textContent).toBe('归属人：research-member可见范围：指定成员或部门及管理员');
    expect(host.querySelector('.source-catalog tbody')?.textContent?.match(/指定成员或部门及管理员/g)).toHaveLength(1);
    expect(host.querySelector('.library-detail')?.getAttribute('aria-label')).toBe('部门资料 的版本详情');
    await click('切换知识空间');
    expect(host.querySelector('.knowledge-space-content')?.textContent).toContain('组织空间 · research-office');
    expect(host.querySelector('.knowledge-space-selection')?.textContent).toBe('当前选择');
    await click('关闭空间选择');
    await click('查看详情');
    expect(host.querySelector('.document-context .source-ownership')?.textContent)
      .toBe('归属人：research-member可见范围：指定成员或部门及管理员');
    await click('更新资料');
    expect(host.querySelector('.upload-form')?.textContent).toContain('所属空间：组织空间 · research-office');
    expect(host.querySelector('.upload-form .source-ownership')?.textContent)
      .toBe('归属人：research-member可见范围：指定成员或部门及管理员');
  } finally { await act(async () => root.unmount()); }
});

it('文件对话入口只选择活动版本并标出未收录的新版本', () => {
  const item = sourceFixture({ source_ref: ref(2), current_source_version_ref: ref(3), state: 'readable',
    rights_state: 'confirmed' });
  const active = { space_ref: ref(1), active_knowledge_version_ref: ref(5), observed_at: new Date().toISOString(),
    sources: [{ source_ref: ref(2), source_version_ref: ref(3), rights_valid: true }],
    selected_sources: [{ source_ref: ref(2), source_label: '文件', current_source_version_ref: ref(3),
      state: 'readable', rights_state: 'confirmed', active_rights_state: 'confirmed', active_rights_valid: true }] };
  const scope = spaceFixture({ ...space, active_knowledge_version_ref: ref(5) });
  expect(sourceReadiness(item, scope, active).usable).toBe(true);
  expect(sourceReadiness({ ...item, current_source_version_ref: ref(4) }, scope, active).label)
    .toBe('旧版已收录 · 新版未收录');
  expect(sourceReadiness({ ...item, current_source_version_ref: ref(4), rights_state: 'pending_confirmation' },
    scope, active).usable).toBe(true);
  expect(sourceReadiness({ ...item, source_ref: ref(6) }, scope, active).usable).toBe(false);
  expect(sourceReadiness({ ...item, source_ref: ref(6), rights_state: 'expired' }, scope, active).kind).toBe('blocked');
  expect(sourceReadiness(item, scope, { ...active, selected_sources: [{ ...active.selected_sources[0],
    active_rights_valid: false }] }).usable).toBe(false);
  expect(sourceReadiness(item, scope, null).label).toBe('状态待核对');
  expect(sourceReadiness(item, scope, null, '活动版本状态暂不可读（追踪：trc_test），请刷新核对。'))
    .toMatchObject({ kind: 'unavailable', usable: false, label: '活动版本状态暂不可读', retryable: true });
  const expiredCurrent = { ...item, current_source_version_ref: ref(4), rights_state: 'expired' as const,
    content_retention_state: 'deleted' as const };
  expect(sourceReadiness(expiredCurrent, scope, active)).toMatchObject({ usable: true, activeVersion: 'older' });
  expect(sourceReadiness(expiredCurrent, scope, { ...active, selected_sources: [] }))
    .toMatchObject({ usable: true, activeVersion: 'older' });
  expect(sourceReadiness(expiredCurrent, scope, { ...active, selected_sources: [{ ...active.selected_sources[0],
    active_rights_valid: false }] }).usable).toBe(false);
  for (const content_retention_state of ['pending_deletion', 'deleted', 'unknown'] as const) {
    expect(sourceReadiness({ ...item, source_ref: ref(6), content_retention_state }, scope, active).kind).toBe('blocked');
  }
  for (const current of [
    { rights_state: 'expired' as const, content_retention_state: 'retained' as const },
    { rights_state: 'confirmed' as const, content_retention_state: 'unknown' as const },
  ]) {
    const unavailable = { ...item, ...current };
    expect(sourceReadiness(unavailable, scope, active).usable).toBe(false);
    const mixed = { ...active, sources: [...active.sources,
      { source_ref: ref(2), source_version_ref: ref(4), rights_valid: false }] };
    expect(sourceReadiness(unavailable, scope, mixed).usable).toBe(false);
    mixed.sources[1].rights_valid = true;
    expect(sourceReadiness(unavailable, scope, mixed)).toMatchObject({ usable: true, activeVersion: 'older' });
  }
  const members = [{ source_ref: ref(2), source_version_ref: ref(4), rights_valid: true }, ...active.sources];
  for (const sources of [members, [...members].reverse()]) {
    const supplements = { ...active, sources };
    expect(sourceReadiness(item, scope, supplements).label).toBe('多个版本已收录');
    const olderUsable = sourceReadiness({ ...item, rights_state: 'expired' }, scope, supplements);
    expect(olderUsable.usable).toBe(true);
    expect(olderUsable.activeVersion).toBe('older');
    expect(olderUsable.label).toBe('活动旧版可用 · 当前版不可用');
    expect(sourceReadiness(item, scope, { ...active, sources: sources.map(member => ({ ...member,
      rights_valid: member.source_version_ref === item.current_source_version_ref })) }))
      .toMatchObject({ usable: true, activeVersion: 'current' });
  }
});

it.each([
  { retention: 'retained', message: '正文仍保留', audience: 'organization_private', role: 'organization_admin', owned: false, permitted: true, bytes: 128, versions: 1 },
  { retention: 'pending_deletion', message: '正文清退中', audience: 'organization_private', role: 'member', owned: true, permitted: true, bytes: 128, versions: 3 },
  { retention: 'deleted', message: '正文已清退', audience: 'organization_private', role: 'organization_admin', owned: false, permitted: true, bytes: 0, versions: 1 },
  { retention: 'unknown', message: '正文保留状态待核对', audience: 'organization_private', role: 'member', owned: false, permitted: false, bytes: null, versions: 2 },
  { retention: 'unknown', message: '正文保留状态待核对', audience: 'organization_private', role: 'organization_admin', owned: false, permitted: true, bytes: null, versions: 2 },
  { retention: 'deleted', message: '正文已清退', audience: 'platform_public', role: 'member', owned: true, permitted: false, bytes: 0, versions: 1 },
  { retention: 'deleted', message: '正文已清退', audience: 'platform_public', role: 'organization_admin', owned: true, permitted: false, bytes: 0, versions: 1 },
  { retention: 'deleted', message: '正文已清退', audience: 'platform_public', role: 'platform_admin', owned: false, permitted: true, bytes: 0, versions: 1 },
  { retention: 'deleted', message: '正文已清退', audience: 'organization_private', role: 'member', owned: true, permitted: true, bytes: 0, versions: 1 },
] as const)('到期资料 $audience/$role/$retention 按事实展示占用、版本及授权入口', async ({ retention, message, audience, role, owned, permitted, bytes, versions }) => {
  const { client, catalog, host, root, click } = setup();
  await authenticate(client, 'expiry-reader', role);
  const source = { source_label: '期限资料', rights_state: 'expired', content_retention_state: retention,
    owned, size_bytes: bytes, version_count: versions };
  catalog.mockImplementation(async view => catalogFixture(view, view === 'space' || view === 'spaces'
    ? { items: [{ ...space, audience_kind: audience }] } : view === 'source' || view === 'sources' ? { items: [source] }
      : view === 'source_versions' ? { items: [{ rights_state: source.rights_state, content_retention_state: source.content_retention_state }] } : empty));
  const create = vi.spyOn(client, 'createUpload').mockRejectedValue(new BusinessWorkbenchApiError('上传请求未受理', 'invalid', '', 422));
  try {
    await act(async () => root.render(<KnowledgeWorkbench client={client} page="sources" visible />));
    const status = host.querySelector<HTMLButtonElement>('.source-catalog .library-status')!;
    expect(status.getAttribute('aria-expanded')).toBe('false');
    await act(async () => status.click());
    expect(status.getAttribute('aria-expanded')).toBe('true');
    const row = host.querySelector('.source-catalog tbody');
    expect(row?.textContent).toContain(message);
    expect(row?.querySelector('.library-name')?.textContent).not.toContain('个版本');
    expect(row?.querySelector('.library-name .library-file-meta')?.textContent).toBeTruthy();
    expect(row?.querySelector('.library-status-content')?.textContent).toContain(`${versions} 个版本`);
    expect(row?.textContent).not.toContain('个历史版本');
    expect(row?.querySelector('.library-status-content')?.textContent).toContain(`现存对象占用：${bytes === null ? '未知' : `${bytes} B`}`);
    expect(row?.textContent).toContain('修改空间规则不会续期原版本');
    expect([...row!.querySelectorAll('button')].some(button => button.textContent === '重新导入')).toBe(permitted);
    expect([...row!.querySelectorAll('button')].some(button => button.textContent === '移入回收站')).toBe(permitted);
    await click('查看详情');
    expect(host.querySelector('.source-guidance')?.textContent).toContain(message);
    expect(host.querySelector('.detail-row')?.textContent).toContain(message);
    expect(host.querySelector('.detail-row a')).toBeNull();
    expect(host.querySelector('.detail-row button')).toBeNull();
    expect([...host.querySelectorAll('button')].some(button => button.textContent === '移入回收站')).toBe(permitted);
    if (permitted) {
      if (retention !== 'deleted') {
        await click('核对清退状态');
        expect(host.querySelector('.upload-form')).toBeNull();
        expect(create).not.toHaveBeenCalled();
      }
      await click('重新导入');
      expect(host.querySelector('.upload-source-context strong')?.textContent).toBe('期限资料');
      expect(host.querySelector('.upload-submit-bar #upload-visibility')?.textContent).toContain('新版本沿用原范围');
      expect(host.querySelector('.upload-permissions')?.hasAttribute('open')).toBe(false);
      if (audience === 'platform_public') {
        expect(host.querySelector('.upload-form legend')?.textContent).toBe('公共资料的公开使用依据');
        return;
      }
      const input = host.querySelector<HTMLInputElement>('.upload-form input[type="file"]')!;
      await act(async () => {
        Object.defineProperty(input, 'files', { value: [new File(['renewed-content'], '期限资料.docx')] });
        input.dispatchEvent(new Event('change', { bubbles: true }));
      });
      await click('上传并分析');
      expect(create).toHaveBeenCalledWith(ref(1), expect.objectContaining({ source_ref: ref(2),
        previous_source_version_ref: ref(3), relation_kind: 'replaces' }));
    } else {
      expect(host.querySelector('.source-guidance')?.textContent).toContain(`请联系${audience === 'platform_public' ? '平台' : '组织'}管理员`);
      expect([...host.querySelectorAll('button')].some(button => button.textContent === '重新导入')).toBe(false);
      expect(create).not.toHaveBeenCalled();
      source.rights_state = 'confirmed';
      source.content_retention_state = 'retained';
      await click('刷新当前页');
      expect([...host.querySelectorAll('button')].some(button => button.textContent === '更新资料')).toBe(false);
      expect([...host.querySelectorAll('button')].some(button => button.textContent === '移入回收站')).toBe(false);
    }
  } finally { await act(async () => root.unmount()); }
});

it('未知占用不转换为零，真实零保留为零', () => {
  for (const value of [null, undefined, NaN, Infinity, -1, '0']) expect(size(value)).toBe('未知');
  expect(size(0)).toBe('0 B');
  expect(size(1024)).toBe('1.0 KiB');
});

it.each([
  { rights_state: 'expired', content_retention_state: 'deleted' },
  { rights_state: 'confirmed', content_retention_state: 'unknown' },
] as const)('当前版 $rights_state/$content_retention_state 不妨碍有效活动旧版，也不误导发布新版', async current => {
  const { client, catalog, host, root, click } = setup();
  await authenticate(client, 'organization-admin', 'organization_admin');
  const choose = vi.fn();
  catalog.mockImplementation(async view => catalogFixture(view, view === 'space' || view === 'spaces'
    ? { items: [{ ...space, active_knowledge_version_ref: ref(5) }] }
    : view === 'source' || view === 'sources' ? { items: [{ ...current, current_source_version_ref: ref(4) }] } : empty));
  vi.mocked(client.activeSources).mockResolvedValue({ space_ref: ref(1), active_knowledge_version_ref: ref(5),
    observed_at: new Date().toISOString(), sources: [
      { source_ref: ref(2), source_version_ref: ref(3), rights_valid: true },
      { source_ref: ref(2), source_version_ref: ref(4), rights_valid: current.rights_state === 'confirmed' },
    ],
    selected_sources: [{ source_ref: ref(2), source_label: '内部资料', current_source_version_ref: ref(4),
      state: 'readable', rights_state: current.rights_state, active_rights_state: 'confirmed', active_rights_valid: true }] });
  try {
    await act(async () => root.render(<Library client={client} route={{ page: 'sources' }} visible
      selectedSpace={ref(1)} onSpaceChange={vi.fn()} onRouteChange={vi.fn()} onChooseFile={choose} />));
    await click('使用活动旧版');
    expect(choose).toHaveBeenCalledWith(ref(1), ref(2));
    expect([...host.querySelectorAll('button')].some(button => button.textContent === '发布新版')).toBe(false);
    await click('查看详情');
    expect(host.querySelector('.source-guidance')?.textContent).toContain('使用活动旧版');
    expect([...host.querySelectorAll('button')].some(button => button.textContent === '发布新版')).toBe(false);
  } finally { await act(async () => root.unmount()); }
});

it('知识目录不可用时在文件库展示请求 Trace 与刷新提示', async () => {
  const { client, catalog, host, root } = setup();
  const traceId = 'trc_1234567890abcdef1234567890abcdef';
  catalog.mockRejectedValueOnce(new BusinessWorkbenchApiError(
    '知识环境当前不可用，请刷新当前页；若仍不可用，请查看操作与诊断。',
    'knowledge_environment_unavailable', traceId, 503,
  ));
  try {
    await act(async () => root.render(<KnowledgeWorkbench client={client} page="sources" visible={true} />));
    const alert = host.querySelector('.management-shell > .error-banner');
    expect(alert?.textContent).toContain('请刷新当前页');
    expect(alert?.textContent).toContain(`追踪：${traceId}`);
  } finally { await act(async () => root.unmount()); }
});

it('资料详情打开同一发布工作区，保留资料上下文并展示整空间范围', async () => {
  const { client, catalog, host, root, click } = setup();
  await authenticate(client, 'administrator');
  const publishing = publicationFixture(client);
  catalog.mockImplementation(async view => catalogFixture(view, view === 'space' || view === 'spaces'
    ? { items: [space] } : view === 'source' || view === 'sources'
      ? { items: [{ source_ref: ref(2), source_label: '待发布资料', state: 'readable', rights_state: 'confirmed' }] } : empty));
  try {
    await act(async () => root.render(<KnowledgeWorkbench client={client} page="sources" visible />));
    await click('查看详情'); await click('去发布');
    expect(host.querySelector('.space-release-page')?.textContent).toContain('当前资料：待发布资料');
    expect(host.querySelector('.release-context')?.textContent).toContain('发布范围：整个知识空间');
    // 共享观察器限制并发读取，预检可能仍在排队；以可发布状态确认数据已经就绪。
    await act(async () => { await vi.waitFor(() => expect([...host.querySelectorAll<HTMLButtonElement>('button')]
      .find(item => item.textContent === '确认并发布')!.disabled).toBe(false)); });
    expect(publishing.preflight).toHaveBeenCalledWith(ref(1), expect.any(AbortSignal));
    expect(catalog.mock.calls.some(([view]) => view === 'source_release_candidates')).toBe(false);
    await click('确认并发布');
    expect(publishing.start).toHaveBeenCalledTimes(1);
    expect(host.textContent).toContain('正在确认使用条件');
    await act(async () => host.querySelector<HTMLButtonElement>('.space-release-page .release-heading button')!.click());
    expect(host.querySelector('.document-context')?.textContent).toContain('待发布资料');
  } finally { await act(async () => root.unmount()); }
});

it('待确认资料的下一步定向读取当前资料，不把已过期资料误导为可发布', async () => {
  const { client, catalog, host, root, click } = setup();
  await authenticate(client, 'administrator');
  let rights = 'pending_confirmation';
  catalog.mockImplementation(async view => catalogFixture(view, (view === 'spaces' || view === 'space'
    ? { ...empty, items: [space] } : view === 'sources' || view === 'source'
      ? { ...empty, items: [{ ref: ref(2), source_ref: ref(2), source_label: '待确认资料', state: 'readable',
        rights_state: rights, current_source_version_ref: ref(3) }] }
      : view === 'pending_use' ? { ...empty, items: [{ ref: ref(3), source_ref: ref(2),
        source_label: '待确认资料', source_version_ref: ref(3) }] } : empty)));
  function GuidedLibrary() {
    const [route, onRouteChange] = useState<KnowledgeRoute>({ page: 'sources' });
    return <Library client={client} route={route} visible={true} selectedSpace={ref(1)}
      onSpaceChange={vi.fn()} onRouteChange={onRouteChange} onChooseFile={vi.fn()} />;
  }
  try {
    await act(async () => root.render(<GuidedLibrary />));
    await click('查看详情');
    expect(host.querySelector('.source-guidance')?.textContent).toContain('待发布准备');
    await click('调整本资料使用说明');
    expect(catalog).toHaveBeenCalledWith('pending_use', {
      space_ref: ref(1), subject_ref: ref(2), after_ref: undefined
    }, expect.any(AbortSignal));
    expect(host.textContent).toContain('当前资料：待确认资料');
    await click('返回资料详情');
    rights = 'expired';
    await click('刷新当前页');
    expect(host.querySelector('.source-guidance')?.textContent).toContain('当前版使用条件已到期');
    expect(host.querySelector('.source-guidance')?.textContent).not.toContain('去发布');
  } finally { await act(async () => root.unmount()); }
});

it('默认一次确认由服务端接续，候选就绪到发布成功无需再提交启用请求', async () => {
  vi.useFakeTimers();
  const { client, host, root, click } = setup();
  await authenticate(client, 'administrator');
  const publishing = publicationFixture(client);
  const mutation = vi.spyOn(client, 'knowledgeMutation');
  try {
    await act(async () => root.render(<Library client={client} route={{ page: 'sources' }} visible workspace="admin"
      selectedSpace={ref(1)} onSpaceChange={vi.fn()} onChooseFile={vi.fn()} onRouteChange={vi.fn()} />));
    await click('发布空间版本');
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    await click('确认并发布');
    expect(publishing.start.mock.calls[0][1]).toMatchObject({ draft_revision: '0', snapshot_digest: publishing.snapshot().snapshot_digest });
    await act(async () => { publishing.advance('activating'); await vi.advanceTimersByTimeAsync(2000); });
    expect(host.textContent).toContain('正在启用空间版本');
    await act(async () => { publishing.advance('published'); await vi.advanceTimersByTimeAsync(2000); });
    expect(host.querySelector('[aria-label="发布进度"] h3')?.textContent).toBe('已发布');
    expect(publishing.action).not.toHaveBeenCalled(); expect(mutation).not.toHaveBeenCalled();
    expect(host.textContent).not.toContain('查看最近受理的操作');
    const reads = publishing.read.mock.calls.length;
    await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
    expect(publishing.read).toHaveBeenCalledTimes(reads);
  } finally { await act(async () => root.unmount()); }
});
function KnowledgeWorkbench({ page, ...props }: {
  client: BusinessWorkbenchApiClient; page: 'sources' | 'operations' | 'use-conditions'; visible: boolean
}) {
  const [selectedSpace, onSpaceChange] = useState('');
  const [route, onRouteChange] = useState<KnowledgeRoute>({ page });
  useEffect(() => onRouteChange({ page }), [page]);
  return <Library {...props} route={route} workspace={knowledgeRouteWorkspace(route)} selectedSpace={selectedSpace} onSpaceChange={value => {
    onSpaceChange(value); onRouteChange(knowledgeRouteForSpaceChange);
  }} onChooseFile={vi.fn()} onRouteChange={onRouteChange} />;
}
const preparation: BuildPreparation = { space_ref: ref(1), source_ref: ref(2),
  expected_access_revision: '2', active_knowledge_version_ref: null,
  build_scope: 'document', source_governance_review: [{ source_version_ref: ref(3), conflict_group_ref: null }], prior_conflict_groups: {},
  counts: { new: 1, updated: 0, kept: 0, removed: 0, pending: 0 }, next_after_ref: null,
  changes: [{ source_ref: ref(2), source_label: '准备构建的资料', change: 'new',
    selected_version_refs: [ref(3)], active_version_refs: [], pending_update: false }] };
const operation = (operationRef: string): KnowledgeOperation => ({ operation_ref: operationRef, space_ref: ref(1),
  command_type: 'knowledge_version.build.v1', state: 'accepted', result_digest: null, failure_code: null,
  accepted_at: '2026-09-13T08:00:00Z', completed_at: null, observed_at: '2026-09-13T08:00:00Z',

  progress: { phase: 'queued', needs_refresh: true, next_action: 'wait', next_attempt_at: null, reason_code: null, evaluation_run_ref: null, task_types: [] } });


function processingPage(operations: KnowledgeOperation[]): ProcessingPage {
  return { items: operations.map(operation => ({ ...operation, space_ref: ref(1), label: '资料处理', source_refs: [ref(2)],
    last_progress_at: operation.completed_at ?? operation.accepted_at })), next_after_ref: null,
    observed_at: '2026-10-29T00:00:00Z' };
}

it('处理中心隔离缓存和冷启动的错空间操作，停止无效重读并允许选择正确空间', async () => {
  const { client, root, host } = setup();
  const record = { ...operation(ref(4)), state: 'succeeded' as const,
    progress: { ...operation(ref(4)).progress, phase: 'completed' as const, needs_refresh: false },
    failure_code: '原空间记录内容' };
  const observe = vi.spyOn(client, 'knowledgeOperation').mockResolvedValue(record);
  let currentObserver!: ReturnType<typeof useKnowledgeOperations>;
  function Page({ spaceRef, cached }: { spaceRef: string; cached: boolean }) {
    const observer = useKnowledgeOperations(client), [ready, setReady] = useState(false);
    currentObserver = observer;
    useEffect(() => {
      if (!cached) { setReady(true); return; }
      observer.adopt(record); const release = observer.retain(record.operation_ref, ref(1));
      setReady(true); return release;
    }, [observer, cached]);
    return ready && <FileProcessingCenter client={client} observer={observer} spaceRef={spaceRef}
      canGovern hasActivity={false} route={{ page: 'operation', operationRef: record.operation_ref }} visible onNavigate={vi.fn()} />;
  }
  vi.useFakeTimers();
  try {
    for (const cached of [true, false]) {
      observe.mockClear();
      await act(async () => root.render(<Page key={String(cached)} spaceRef={ref(2)} cached={cached} />));
      expect(host.textContent).not.toContain('原空间记录内容');
      expect(host.querySelector('[aria-label="操作进展"]')).toBeNull();
      if (cached) {
        await act(async () => { await expect(currentObserver.read(record.operation_ref, ref(2))).rejects.toThrow('空间不一致'); });
        expect(currentObserver.snapshot(record.operation_ref)).toMatchObject({ operation: record, error: '', denied: false, unavailable: false });
      } else expect(currentObserver.snapshot(record.operation_ref)).toMatchObject({ operation: null, denied: false, unavailable: true });
      expect(observe).toHaveBeenCalledTimes(cached ? 0 : 1);
      await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
      await act(async () => { window.dispatchEvent(new Event('online')); window.dispatchEvent(new Event('focus')); });
      expect(observe).toHaveBeenCalledTimes(cached ? 0 : 1);
      expect(host.textContent).toContain(cached ? '这条处理记录不属于当前知识空间' : '该处理记录不存在或当前不可查看');
      await act(async () => root.render(<Page key={String(cached)} spaceRef={ref(1)} cached={cached} />));
      expect(host.textContent).toContain('原空间记录内容');
      expect(observe).toHaveBeenCalledTimes(cached ? 0 : 2);
      expect(observe.mock.calls.every(([reference]) => reference === record.operation_ref)).toBe(true);
    }
    let finishEarlier!: (value: KnowledgeOperation) => void;
    observe.mockClear();
    observe.mockReturnValueOnce(new Promise(resolve => { finishEarlier = resolve; }));
    await act(async () => root.render(<Page key="late" spaceRef={ref(2)} cached={false} />));
    const earlierSignal = observe.mock.calls[0][1];
    await act(async () => root.render(<Page key="late" spaceRef={ref(1)} cached={false} />));
    expect(earlierSignal?.aborted).toBe(true);
    expect(observe).toHaveBeenCalledTimes(2);
    expect(host.textContent).toContain('原空间记录内容');
    await act(async () => finishEarlier({ ...record, space_ref: ref(2), failure_code: '迟到的其他空间内容' }));
    expect(host.textContent).not.toContain('迟到的其他空间内容');
    expect(currentObserver.snapshot(record.operation_ref)).toMatchObject({ operation: record, error: '', denied: false, unavailable: false });
    await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
    expect(observe).toHaveBeenCalledTimes(2);
  } finally { await act(async () => root.unmount()); }
});

it('所选记录的404与临时故障位于独立详情，恢复和收起返回同一列表项', async () => {
  const { client, root, host, click, openProcessing } = setup();
  const record = operation(ref(4));
  record.command_type = 'knowledge_version.evaluate.v1'; record.state = 'running';
  record.progress = { ...record.progress, phase: 'waiting_receipt', evaluation_run_ref: ref(6) };
  vi.mocked(client.processing).mockResolvedValue(processingPage([record, operation(ref(5))]));
  const observe = vi.spyOn(client, 'knowledgeOperation')
    .mockRejectedValueOnce(new BusinessWorkbenchApiError('不可公开的服务端原因', 'missing', '', 404))
    .mockRejectedValueOnce(new BusinessWorkbenchApiError('暂时无法读取', 'unavailable', '', 503))
    .mockResolvedValue(record);
  try {
    await act(async () => root.render(<KnowledgeWorkbench client={client} page="operations" visible />));
    await openProcessing();
    const detail = () => host.querySelector('[aria-label="所选处理详情"]')!;
    expect(detail().textContent).toContain('该处理记录不存在或当前不可查看');
    expect(detail().textContent).not.toContain('无权');
    expect(host.querySelector('.processing-item-main')?.textContent).toContain('等待执行回执');
    expect(host.querySelector('[aria-label="处理记录列表"]')?.textContent).not.toContain('不可查看');
    expect(host.textContent).not.toContain('不可公开的服务端原因');
    await click('重新读取详情'); expect(detail().textContent).toContain('暂时无法读取');
    await click('重新读取详情'); expect(detail().querySelector('[aria-label="操作进展"]')).not.toBeNull();
    await click('收起详情');
    expect(host.querySelector('[aria-label="所选处理详情"]')).toBeNull();
    expect(document.activeElement).toBe(host.querySelector('.processing-item-main'));
    expect(observe).toHaveBeenCalledTimes(3);
  } finally { await act(async () => root.unmount()); }
});

function setup() {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.stubGlobal('BroadcastChannel', class { onmessage = null; postMessage() {} close() {} });
  mockDialogMethods({ dispatchCloseEvent: true });
  const client = new BusinessWorkbenchApiClient();
  vi.spyOn(client, 'processing').mockResolvedValue({ items: [], next_after_ref: null, observed_at: '2026-10-29T00:00:00Z' });
  vi.spyOn(client, 'processingStages').mockResolvedValue({ cleanup: [], items: [], next_after_ref: null, observed_at: '2026-10-29T00:00:00Z' });
  vi.spyOn(client, 'bootstrap').mockResolvedValue({ knowledge_configured: true } as BootstrapData);
  const catalog = vi.spyOn(client, 'catalog').mockImplementation(async view => catalogFixture(view,
    view === 'spaces' || view === 'space' ? { ...empty, items: [space] } : empty
  ));
  vi.spyOn(client, 'uploads').mockResolvedValue({ items: [], next_after_ref: null });
  vi.spyOn(client, 'activeSources').mockResolvedValue({ space_ref: ref(1),
    active_knowledge_version_ref: null, observed_at: null, sources: [], selected_sources: [] });
  vi.spyOn(client, 'prepareKnowledgeBuild').mockResolvedValue(preparation);
  vi.spyOn(client, 'evaluationDefinitions').mockResolvedValue({ items: [{ dataset_ref: ref(20),
    definition_digest: `sha256:${'a'.repeat(64)}`, sample_count: 3, draft_digest: null,
    draft_sample_count: 0, available: true, source_version_ref: ref(3) }], next_after_ref: null });
  vi.spyOn(client, 'evaluationDefinition').mockResolvedValue({ dataset_ref: ref(20),
    definition_digest: `sha256:${'a'.repeat(64)}`, dataset_role: 'version_evaluation', data_basis: 'synthetic',
    predecessor_digest: null, current_definition_digest: `sha256:${'a'.repeat(64)}`, current_draft_digest: null,
    created_by: 'fixture', created_at: new Date().toISOString(), confirmed_by: 'fixture', confirmed_at: new Date().toISOString(),
    content_ready: true, sample_count: 3, sample_refs: [], source_version_refs: [ref(3)], next_after_ref: null });
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host);
  const button = (label: string) => {
    const value = [...host.querySelectorAll<HTMLButtonElement>('button')].find(item => (item.getAttribute('aria-label') ?? item.textContent) === label);
    if (!value) throw new Error(`缺少操作：${label}`);
    return value;
  };
  const click = async (label: string) => { await act(async () => button(label).click()); };
  const openProcessing = (index = 0) => act(async () => host.querySelectorAll<HTMLButtonElement>('.processing-item-main')[index].click());
  return { client, catalog, host, root, button, click, openProcessing };
}

async function authenticate(client: BusinessWorkbenchApiClient, username: string, role: SessionView['role'] = 'platform_admin') {
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ account_ref: username, capabilities: ['view', 'import', 'build', 'review_evaluation', 'confirm_use', 'configure_space_use', 'activate', 'recycle_restore', 'permanent_delete', 'share_source'], authorization_revision: 1, organization_context_ref: 'org_fixture', department_ref: 'department_fixture', role, username,
    csrf_header: 'X-Workbench-CSRF', csrf_token: `secret-${encodeURIComponent(username)}`, expires_at: 1800000000,
    idle_expires_at: 1800000000 }), { status: 200 })));
  await client.session();
  expect(client.sessionAccount).toBe(`${username}:1`);
  return `lyraflock-workbench-pending-operation:${encodeURIComponent(`${username}:1`)}`;
}

afterEach(() => { vi.useRealTimers(); vi.restoreAllMocks(); vi.unstubAllGlobals(); sessionStorage.clear(); document.body.replaceChildren(); });

it('单个已选空间在页头展示真实身份，不打开多余的选择列表', async () => {
  const { client, host, root } = setup();
  try {
    await act(async () => root.render(<KnowledgeWorkbench client={client} page="sources" visible={true} />));
    const scope = host.querySelector('.library-page-tools');
    expect(scope?.textContent).toContain(ref(1));
    expect(scope?.querySelector('select')).toBeNull();
  } finally { await act(async () => root.unmount()); }
});

it('上传表单只在侧栏展开，近期上传撤权后从首页恢复', async () => {
  const { client, catalog, host, root, click } = setup();
  const firstPage = { items: [{
    upload_ref: ref(8), operation_ref: ref(9), filename: '合成资料.pdf',
    size_bytes: 1024, state: 'ready_to_accept'
  }], next_after_ref: ref(8) } as Awaited<ReturnType<BusinessWorkbenchApiClient['uploads']>>;
  const nextPage = { items: [{
    upload_ref: ref(6), operation_ref: ref(7), filename: '较早资料.pdf',
    size_bytes: 1024, state: 'ready_to_accept'
  }], next_after_ref: null } as Awaited<ReturnType<BusinessWorkbenchApiClient['uploads']>>;
  const uploads = vi.mocked(client.uploads).mockImplementation(async query => query?.afterRef ? nextPage : firstPage);
  try {
    await act(async () => root.render(<KnowledgeWorkbench client={client} page="sources" visible />));
    expect(uploads).not.toHaveBeenCalled();
    await click('上传资料');
    const form = host.querySelector('.upload-form');
    expect(host.querySelector('.page-heading')?.textContent).toContain('资料列表');
    expect(form?.closest('[hidden]')).toBeNull();
    expect(host.querySelector('.management-shell .upload-section-heading')).toBeNull();
    expect(form).not.toBeNull();
    expect(form?.closest('#upload-activity-panel')?.getAttribute('open')).not.toBeNull();
    expect(host.querySelector('.management-shell .upload-form')).toBeNull();
    if (host.querySelector('dialog#upload-activity-panel[open]')) await click('关闭上传面板');
    await click('近期上传与恢复');
    expect(uploads).toHaveBeenCalledWith({ spaceRef: ref(1), afterRef: undefined }, expect.any(AbortSignal));
    expect(host.querySelector('.upload-row')?.textContent).toContain('合成资料.pdf');
    expect(catalog.mock.calls.some(([view]) => view === 'pending_use')).toBe(false);
    await click('下一页上传');
    expect(uploads).toHaveBeenLastCalledWith({ spaceRef: ref(1), afterRef: ref(8) }, expect.any(AbortSignal));
    expect(host.querySelector('.upload-row')?.textContent).toContain('较早资料.pdf');
    uploads.mockRejectedValueOnce(new BusinessWorkbenchApiError('暂时无法读取上传记录', 'unavailable', '', 503));
    await click('刷新近期上传');
    expect(host.querySelector('.upload-row')?.textContent).toContain('较早资料.pdf');
    uploads.mockRejectedValueOnce(new BusinessWorkbenchApiError('上传记录当前不可查看', 'forbidden', '', 403));
    await click('刷新近期上传');
    expect(host.querySelector('.upload-recent')?.textContent).toContain('上传记录当前不可查看');
    expect(host.querySelector('.upload-row')).toBeNull();
    expect([...host.querySelectorAll('button')].some(button => button.textContent === '恢复查看')).toBe(false);
    await click('刷新近期上传');
    expect(uploads).toHaveBeenLastCalledWith({ spaceRef: ref(1), afterRef: undefined }, expect.any(AbortSignal));
    expect(host.querySelector('.upload-row')?.textContent).toContain('合成资料.pdf');
  } finally { await act(async () => root.unmount()); }
});

it('甲空间上传在切换乙空间后受理，乙空间不显示甲的结果或资料', async () => {
  const { client, catalog, host, root, click } = setup();
  const otherSpace = { ...space, ref: ref(2), space_ref: ref(2) };
  const uploadDetails: Awaited<ReturnType<BusinessWorkbenchApiClient['upload']>> = {
    upload_ref: ref(8), operation_ref: ref(9), space_ref: ref(1), filename: '甲空间合成资料.pdf',
    size_bytes: 1024, state: 'ready_to_accept', expected_access_revision: '2',
    expires_at: '2099-01-01T00:00:00Z', revision: 1, content_digest: null, failure_code: null,
    request: { operation_ref: ref(9), expected_access_revision: '2', filename: '甲空间合成资料.pdf', size_bytes: 1024 }
  };
  catalog.mockImplementation(async (view, query) => catalogFixture(view, (view === 'spaces'
    ? { ...empty, items: [space, otherSpace] } : view === 'space'
      ? { ...empty, items: [query?.space_ref === ref(2) ? otherSpace : space] } : view === 'sources'
        ? { ...empty, items: [{ ref: ref(query?.space_ref === ref(2) ? 12 : 11),
          source_ref: ref(query?.space_ref === ref(2) ? 12 : 11),
          source_label: query?.space_ref === ref(2) ? '乙空间资料' : '甲空间资料', state: 'readable' }] } : empty)));
  vi.mocked(client.uploads).mockImplementation(async query => ({
    items: query?.spaceRef === ref(1) ? [uploadDetails] : [], next_after_ref: null
  }));
  vi.spyOn(client, 'upload').mockResolvedValue(uploadDetails);
  const observe = vi.spyOn(client, 'knowledgeOperation').mockRejectedValue(
    new BusinessWorkbenchApiError('记录尚未受理', 'KNOWLEDGE_OPERATION_NOT_FOUND', '', 404));
  let finishUpload!: (value: Awaited<ReturnType<BusinessWorkbenchApiClient['submitUpload']>>) => void;
  const submit = vi.spyOn(client, 'submitUpload').mockImplementation(() => new Promise(resolve => { finishUpload = resolve; }));
  const chooseSpace = async (reference: string, buttonLabel: string) => {
    await click(buttonLabel);
    await act(async () => [...host.querySelectorAll<HTMLButtonElement>('.knowledge-space-list button')]
      .find(button => button.textContent?.includes(reference))!.click());
  };
  try {
    await act(async () => root.render(<KnowledgeWorkbench client={client} page="sources" visible />));
    await chooseSpace(ref(1), '选择知识空间');
    if (host.querySelector('dialog#upload-activity-panel[open]')) await click('关闭上传面板');
    await click('近期上传与恢复');
    await click('恢复查看');
    expect([...host.querySelectorAll('button')].some(button => button.textContent === '查看处理记录')).toBe(false);
    await click('继续分析');
    expect(submit).toHaveBeenCalledTimes(1);
    expect(submit).toHaveBeenCalledWith(ref(8));
    expect([...host.querySelectorAll('button')].some(button => button.textContent === '查看处理记录')).toBe(false);
    expect(observe).not.toHaveBeenCalled();
    await click('关闭上传面板');
    await chooseSpace(ref(2), '切换知识空间');
    observe.mockResolvedValue({ ...operation(ref(9)), command_type: 'import_package.accept.v1' });
    await act(async () => finishUpload({ ...uploadDetails, state: 'accepted' }));
    expect(host.querySelector('.knowledge-scope-current')?.textContent).toContain(ref(2));
    expect([...host.querySelectorAll('.management-shell > .notice')]
      .some(item => item.textContent?.includes('分析已受理'))).toBe(false);
    expect([...host.querySelectorAll<HTMLButtonElement>('button')]
      .some(button => button.textContent === '查看最近受理的操作')).toBe(false);
    expect(host.querySelector('.upload-row')).toBeNull();
    if (host.querySelector('dialog#upload-activity-panel[open]')) await click('关闭上传面板');
    await click('近期上传与恢复');
    expect(host.textContent).toContain('当前空间暂无上传暂存');
    expect(host.querySelector('.source-catalog tbody')?.textContent).toContain('乙空间资料');
    expect(host.querySelector('.source-catalog tbody')?.textContent).not.toContain('甲空间资料');
    await chooseSpace(ref(1), '切换知识空间');
    expect(host.querySelector('.management-shell .upload-card')).toBeNull();
    await act(async () => host.querySelector<HTMLButtonElement>('.upload-tray-trigger')!.click());
    expect(host.querySelector('.upload-card')?.textContent).toContain('甲空间合成资料.pdf');
    expect(host.textContent).not.toContain('查看最近受理的操作');
    await act(async () => host.querySelector<HTMLElement>('.upload-details summary')!.click());
    expect(host.querySelector<HTMLDetailsElement>('.upload-details')?.open).toBe(true);
    await click('查看处理记录');
    expect(host.querySelector('[aria-label="所选处理详情"]')?.textContent).toContain(ref(9));
    expect(observe).toHaveBeenCalledWith(ref(9), expect.any(AbortSignal));
  } finally { await act(async () => root.unmount()); }
});

it('资料版本专注视图的刷新重读当前版本，不沿用首次读取的页面', async () => {
  const { client, catalog, host, root, click } = setup();
  let versionReads = 0;
  catalog.mockImplementation(async view => catalogFixture(view, (view === 'spaces' || view === 'space'
    ? { ...empty, items: [space] } : view === 'sources' ? { ...empty, items: [{
      ref: ref(2), source_ref: ref(2), source_label: '当前资料', state: 'readable'
    }] } : view === 'source_versions' ? { ...empty, items: [{
      ref: ref(3), version_label: ++versionReads === 1 ? '首次版本' : '刷新后的版本'
    }] } : empty)));
  try {
    await act(async () => root.render(<KnowledgeWorkbench client={client} page="sources" visible={true} />));
    await click('查看详情');
    expect(host.querySelector('.detail-row')?.textContent).toContain('首次版本');
    await click('刷新当前页');
    expect(versionReads).toBe(2);
    expect(host.querySelector('.detail-row')?.textContent).toContain('刷新后的版本');
    expect(host.querySelector('.detail-row')?.textContent).not.toContain('首次版本');
  } finally { await act(async () => root.unmount()); }
});

it('资料版本翻页后可直接返回首页', async () => {
  const { client, catalog, host, root, click } = setup();
  catalog.mockImplementation(async (view, query) => catalogFixture(view, (view === 'spaces' || view === 'space'
    ? { ...empty, items: [space] } : view === 'sources' ? { ...empty, items: [{
      ref: ref(2), source_ref: ref(2), source_label: '分页资料', state: 'readable'
    }] } : view === 'source_versions' ? query?.after_ref ? { ...empty, items: [{
      ref: ref(4), version_label: '第二页版本'
    }] } : { items: [{ ref: ref(3), version_label: '首页版本' }], next_after_ref: ref(9) } : empty)));
  try {
    await act(async () => root.render(<KnowledgeWorkbench client={client} page="sources" visible={true} />));
    await click('查看详情');
    await click('下一页');
    expect(host.querySelector('.detail-row')?.textContent).toContain('第二页版本');
    await click('返回首页');
    expect(host.querySelector('.detail-row')?.textContent).toContain('首页版本');
  } finally { await act(async () => root.unmount()); }
});

it('使用条件在独立页面按需读取待确认资料，不预载到资料列表', async () => {
  const { client, catalog, host, root, click } = setup();
  try {
    await act(async () => root.render(<KnowledgeWorkbench client={client} page="sources" visible={true} />));
    expect(catalog.mock.calls.some(([view]) => view === 'pending_use')).toBe(false);
    expect([...host.querySelectorAll('button')].some(button => button.textContent === '使用条件')).toBe(false);
    await act(async () => root.render(<KnowledgeWorkbench client={client} page="use-conditions" visible={true} />));
    expect(host.querySelector('.page-heading')?.textContent).toContain('使用条件');
    expect(host.textContent).toContain('空间默认规则');
    expect(catalog).toHaveBeenCalledWith('pending_use', {
      space_ref: ref(1), subject_ref: undefined, after_ref: undefined
    }, expect.any(AbortSignal));
    expect(host.querySelector('.catalog-table')).toBeNull();
    expect(host.querySelector('.upload-row')).toBeNull();
    await click('返回资料列表');
    expect(host.querySelector('.page-heading')?.textContent).toContain('资料列表');
  } finally { await act(async () => root.unmount()); }
});

it('切换知识空间立即清除资料详情身份，返回原空间也不会恢复旧选择', async () => {
  const { client, catalog, host, root, click } = setup();
  await authenticate(client, 'administrator');
  const other = { ...space, ref: ref(9), space_ref: ref(9) };
  const source = { ref: ref(2), source_ref: ref(2), source_label: '原空间文档', state: 'readable',
    rights_state: 'confirmed', current_source_version_ref: ref(3) };
  catalog.mockImplementation(async (view, query) => catalogFixture(view, (view === 'spaces'
    ? { ...empty, items: [space, other] } : view === 'space'
      ? { ...empty, items: [query?.space_ref === ref(9) ? other : space] }
      : view === 'sources' && query?.space_ref === ref(1) ? { ...empty, items: [source] } : empty)));
  const chooseSpace = async (value: string) => { await act(async () => {
    host.querySelector<HTMLButtonElement>('button[aria-label="切换知识空间"], button[aria-label="选择知识空间"]')!.click();
  }); await act(async () => {
    [...host.querySelectorAll<HTMLButtonElement>('.knowledge-space-list button')]
      .find(button => button.textContent?.includes(value))!.click();
  }); };
  try {
    await act(async () => root.render(<KnowledgeWorkbench client={client} page="sources" visible />));
    await chooseSpace(ref(1));
    await click('查看详情');
    await click('诊断构建');
    expect(host.querySelector('.document-context strong')?.textContent).toBe('原空间文档');
    expect(host.querySelector('.page-heading h1')?.textContent).toBe('诊断构建');
    await chooseSpace(ref(9));
    expect(host.querySelector('.page-heading h1')?.textContent).toBe('使用条件');
    expect(host.textContent).not.toContain('原空间文档 · 构建');
    expect(catalog.mock.calls.some(([view, query]) => view === 'versions'
      && query?.space_ref === ref(9) && query?.subject_ref === ref(2))).toBe(false);
    await chooseSpace(ref(1));
    expect(host.textContent).not.toContain('原空间文档 · 构建');
  } finally { await act(async () => root.unmount()); }
});

it('切换文档后不沿用旧构建，检查记录刷新后仍返回原文件与构建', async () => {
  const { client, catalog, host, root, click } = setup();
  await authenticate(client, 'administrator');
  const readOperation = vi.spyOn(client, 'knowledgeOperation').mockImplementation(async reference => operation(reference));
  const sources = [2, 3].map(number => ({ ref: ref(number), source_ref: ref(number),
    source_label: `文档 ${number}`, state: 'readable', rights_state: 'confirmed',
    current_source_version_ref: ref(number + 10) }));
  catalog.mockImplementation(async (view, query) => catalogFixture(view, (view === 'spaces' || view === 'space'
    ? { ...empty, items: [space] } : view === 'sources' ? { ...empty, items: sources }
      : view === 'versions' ? { ...empty, items: [{ ref: ref(query?.subject_ref === ref(2) ? 30 : 31),
        knowledge_version_ref: ref(query?.subject_ref === ref(2) ? 30 : 31),
        source_version_ref: ref(query?.subject_ref === ref(2) ? 12 : 13), source_count: 1,
        state: 'ready', revision: '1', latest_evaluation: { operation_ref: ref(40), run_ref: ref(41),
          state: 'running', phase: 'running', accepted_at: '2026-11-30T00:00:00Z', execution_finished_at: null,
          failure_code: null, result_kind: null, decision: null } }] } : empty)));
  let currentRoute: KnowledgeRoute = { page: 'sources' };
  function DocumentPage() {
    const [route, setRoute] = useState<KnowledgeRoute>(currentRoute);
    return <Library client={client} route={route} visible={true} selectedSpace={ref(1)}
      onSpaceChange={vi.fn()} onRouteChange={value => { currentRoute = value; setRoute(value); }} onChooseFile={vi.fn()} />;
  }
  const select = async (label: string, index: number) => act(async () => {
    [...host.querySelectorAll<HTMLButtonElement>('button')].filter(item => (item.getAttribute('aria-label') ?? item.textContent) === label)[index].click();
  });
  try {
    await act(async () => root.render(<DocumentPage />));
    await select('查看详情', 0);
    await click('问答质量检查');
    await click('检查此构建');
    expect(host.textContent).toContain(`目标构建：${ref(30).slice(-8)}`);
    await click('查看最近检查的处理记录');
    expect(readOperation).toHaveBeenCalledWith(ref(40), expect.any(AbortSignal));
    const href = workbenchHref({ workspace: 'processing', spaceRef: ref(1), knowledge: currentRoute });
    expect(href).not.toContain('文档');
    currentRoute = readWorkbenchRoute(href).knowledge!;
    await act(async () => root.render(<DocumentPage key="refreshed" />));
    await click('返回该文件的问答质量检查');
    expect(host.textContent).toContain(`目标构建：${ref(30).slice(-8)}`);
    await click('返回资料列表');
    await select('查看详情', 1);
    await click('问答质量检查');
    expect(host.textContent).not.toContain(`目标构建：${ref(30).slice(-8)}`);
    await click('检查此构建');
    expect(host.textContent).toContain(`目标构建：${ref(31).slice(-8)}`);
  } finally { await act(async () => root.unmount()); }
});

it('日志跳转在首次打开和跨空间切换后显示原操作，已消费的跳转不覆盖后续选择', async () => {
  const { client, catalog, host, root } = setup();
  const other = { ...space, ref: ref(2), space_ref: ref(2) };
  catalog.mockImplementation(async (view, query) => catalogFixture(view, (view === 'spaces'
    ? { ...empty, items: [space, other] } : view === 'space'
      ? { ...empty, items: [query?.space_ref === ref(2) ? other : space] } : empty)));
  const observe = vi.spyOn(client, 'knowledgeOperation').mockImplementation(async value => ({
    ...operation(value), space_ref: value === ref(5) ? ref(2) : ref(1), state: 'succeeded',
    progress: { ...operation(value).progress, phase: 'completed', needs_refresh: false }
  }));
  function LinkedLibrary({ requested }: { requested: string }) {
    const [selectedSpace, onSpaceChange] = useState('');
    const [route, onRouteChange] = useState<KnowledgeRoute>({ page: 'operations' });
    const [consumed, consume] = useState('');
    useEffect(() => onRouteChange({ page: 'operations' }), [requested]);
    return <Library client={client} route={route} visible={true} selectedSpace={selectedSpace}
      onSpaceChange={value => {
        onSpaceChange(value);
        onRouteChange(knowledgeRouteForSpaceChange);
      }} onChooseFile={vi.fn()} onRouteChange={onRouteChange}
      requestedOperation={requested === consumed ? '' : requested}
      onOperationOpened={() => consume(requested)} />;
  }
  const selectedOperation = () => host.querySelector('section[aria-label="所选处理详情"]');
  try {
    await act(async () => root.render(<LinkedLibrary requested={ref(4)} />));
    expect(host.querySelector('section[aria-label="文件处理中心"]')).not.toBeNull();
    expect(host.querySelector('dialog[aria-label="文件处理中心"]')).toBeNull();
    expect(selectedOperation()?.textContent).toContain(ref(4));
    expect(observe).toHaveBeenCalledTimes(1);
    await act(async () => root.render(<LinkedLibrary requested={ref(5)} />));
    expect(selectedOperation()?.textContent).toContain(ref(5));
    expect(host.querySelector('.knowledge-scope-current')?.textContent).toContain(ref(2));
    expect(observe).toHaveBeenCalledTimes(2);
    const calls = observe.mock.calls.length;
    await act(async () => host.querySelector<HTMLButtonElement>('button[aria-label="切换知识空间"], button[aria-label="选择知识空间"]')!.click());
    await act(async () => [...host.querySelectorAll<HTMLButtonElement>('.knowledge-space-list button')]
      .find(button => button.textContent?.includes(ref(1)))!.click());
    expect(host.querySelector('.knowledge-scope-current')?.textContent).toContain(ref(1));
    expect(observe).toHaveBeenCalledTimes(calls);
  } finally { await act(async () => root.unmount()); }
});

it('离开详情再进入时等待新状态并恢复滚动位置，不先显示离开前的结果', async () => {
  const { client, host, root } = setup();
  let finishRefresh!: (value: KnowledgeOperation) => void;
  vi.spyOn(client, 'knowledgeOperation').mockResolvedValueOnce({ ...operation(ref(4)), state: 'succeeded',
    progress: { ...operation(ref(4)).progress, phase: 'completed', needs_refresh: false } })
    .mockImplementationOnce(() => new Promise(resolve => { finishRefresh = resolve; }));
  const props = { client, route: { page: 'operation', operationRef: ref(4) } as KnowledgeRoute,
    selectedSpace: ref(1), onSpaceChange: vi.fn(), onChooseFile: vi.fn(), onRouteChange: vi.fn() };
  try {
    await act(async () => root.render(<Library {...props} visible={true} />));
    expect(host.querySelector('section[aria-label="操作进展"]')).not.toBeNull();
    host.scrollTop = 420; host.dispatchEvent(new Event('scroll'));
    await act(async () => root.render(<Library {...props} visible={false} />));
    host.scrollTop = 0;
    await act(async () => root.render(<Library {...props} visible={true} />));
    expect(host.querySelector('section[aria-label="操作进展"]')).toBeNull();
    await act(async () => finishRefresh({ ...operation(ref(4)), state: 'failed_terminal' }));
    await act(async () => new Promise<void>(resolve => window.requestAnimationFrame(() => resolve())));
    expect(host.querySelector('section[aria-label="操作进展"]')).not.toBeNull();
    expect(host.scrollTop).toBe(420);
  } finally { await act(async () => root.unmount()); }
});

it('原资料包重试先按上次提交编号核对，确认未受理后只重传原请求', async () => {
  const { client, root, button, click } = setup();
  const key = await authenticate(client, 'import-owner');
  const original = ref(4), retry = ref(5);
  const pending = { name: 'businessWorkbenchKnowledgeRetryImport', parameters: { operation_ref: original },
    body: { operation_ref: retry, expected_access_revision: space.access_revision } };
  sessionStorage.setItem(key, JSON.stringify({ pending, receipt: null, pendingReceipt: true }));
  const failed: KnowledgeOperation = { ...operation(original), command_type: 'import_package.accept.v1',
    state: 'failed_retryable', failure_code: 'import_processing_dependency_failed',
    progress: { ...operation(original).progress, phase: 'blocked', needs_refresh: false, next_action: 'retry' } };
  const observe = vi.spyOn(client, 'knowledgeOperation').mockImplementation(async reference => {
    if (reference === original) return failed;
    throw new BusinessWorkbenchApiError('原操作尚未受理', 'KNOWLEDGE_OPERATION_NOT_FOUND', '', 404);
  });
  const mutate = vi.spyOn(client, 'knowledgeMutation').mockResolvedValue({
    ...operation(retry), command_type: 'import_package.accept.v1' });
  try {
    await act(async () => root.render(<Library client={client} visible selectedSpace={ref(1)}
      route={{ page: 'operation', operationRef: original }} onSpaceChange={vi.fn()} onChooseFile={vi.fn()} onRouteChange={vi.fn()} />));
    expect(button('核对上次重试').disabled).toBe(false);
    await click('核对上次重试');
    expect(observe).toHaveBeenCalledWith(retry, expect.any(AbortSignal));
    expect(mutate).not.toHaveBeenCalled();
    await click('重传原重试请求');
    expect(mutate.mock.calls).toEqual([[pending.name, pending.parameters, pending.body]]);
  } finally { await act(async () => root.unmount()); }
});

it('旧失败列表与详情共用后续重试事实，保留诊断并按原筛选进入后续尝试', async () => {
  vi.useFakeTimers();
  const { client, host, root, click } = setup();
  const onRouteChange = vi.fn();
  const original = ref(4), successor = ref(5);
  const failed: KnowledgeOperation = { ...operation(original), command_type: 'import_package.accept.v1',
    state: 'failed_retryable', failure_code: 'import_processing_dependency_failed',
    progress: { ...operation(original).progress, phase: 'completed', next_action: 'none', needs_refresh: false,
      retry_successor: { operation_ref: successor, state: 'succeeded' } },
    import_diagnostics: [{ stage: 'parsing', file: 'document.pdf', part: null, object_type: 'document',
      reason_code: 'import_processing_dependency_failed', category: 'execution_failure',
      reason: '本次解析未完成。', advice: '请核对执行诊断。' }] };
  vi.spyOn(client, 'knowledgeOperation').mockResolvedValue(failed);
  vi.mocked(client.processing).mockResolvedValue(processingPage([failed]));
  try {
    const route = { page: 'operation' as const, operationRef: original, bucket: 'history' as const, sourceRef: ref(2) };
    await act(async () => root.render(<Library client={client} visible selectedSpace={ref(1)} route={route}
      onSpaceChange={vi.fn()} onChooseFile={vi.fn()} onRouteChange={onRouteChange} />));
    // 首次详情会使在途列表失效，推进即时重读后核对列表和详情共同显示的结果。
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(host.querySelector('.processing-item-main')?.textContent).toContain('本次失败，后续重试已成功');
    expect(host.querySelector('section[aria-label="处理结果"]')?.textContent).toContain('本次失败，后续重试已成功');
    expect(host.textContent).toContain('本次解析未完成。');
    expect(host.textContent).toContain(`操作引用：${original}`);
    expect(host.textContent).not.toContain('重新处理原资料包');
    await click('查看后续重试');
    expect(onRouteChange).toHaveBeenLastCalledWith({ ...route, operationRef: successor,
      commandType: undefined, afterRef: undefined });
  } finally { await act(async () => root.unmount()); }
});

it('导入失败展示具体文件、嵌入部件和处理建议，并保留操作引用', async () => {
  const { client, host, root, openProcessing } = setup();
  const recorded: KnowledgeOperation = { ...operation(ref(4)), state: 'failed_terminal',
    command_type: 'import_package.accept.v1', failure_code: 'import_package_rejected',
    progress: { ...operation(ref(4)).progress, phase: 'completed', needs_refresh: false },
    import_diagnostics: [{ stage: 'parsing', file: 'document.docx', part: 'word/embeddings/book.xlsx',
      object_type: 'embedded_workbook', reason_code: 'workbook_cell_coordinate_invalid',
      category: 'damaged_structure', reason: '工作表单元格坐标损坏。', advice: '请修复工作簿后重新导入。' }] };
  vi.spyOn(client, 'knowledgeOperation').mockResolvedValue(recorded);
  vi.mocked(client.processing).mockResolvedValue(processingPage([recorded]));
  try {
    await act(async () => root.render(<KnowledgeWorkbench client={client} page="operations" visible={true} />));
    await openProcessing();
    expect(host.textContent).toContain('结构损坏 · 内容解析 · document.docx');
    expect(host.textContent).toContain('部件位置：word/embeddings/book.xlsx');
    expect(host.textContent).toContain('对象：嵌入工作簿 · 工作表单元格坐标损坏。');
    expect(host.textContent).toContain('请修复工作簿后重新导入。');
    expect(host.textContent).toContain(`操作引用：${ref(4)}`);
  } finally { await act(async () => root.unmount()); }
});

it.each([
  ['visual_backfill_source_changed', '来源版本或权限已变更'],
  ['visual_backfill_coverage_incomplete', '图片或扫描页尚未全部识别'],
])('视觉补建失败 %s 只显示适用的处理指导，不要求改文件重传', async (code, reason) => {
  const { client, host, root, openProcessing } = setup();
  const failed: KnowledgeOperation = { ...operation(ref(4)), command_type: 'import_package.accept.v1',
    state: 'failed_terminal', failure_code: code,
    progress: { ...operation(ref(4)).progress, phase: 'blocked', needs_refresh: false } };
  vi.spyOn(client, 'knowledgeOperation').mockResolvedValue(failed);
  vi.mocked(client.processing).mockResolvedValue(processingPage([failed]));
  try {
    await act(async () => root.render(<KnowledgeWorkbench client={client} page="operations" visible />));
    await openProcessing();
    expect(host.querySelector('section[aria-label="处理结果"]')?.textContent).toContain(reason);
    expect(host.textContent?.split(reason)).toHaveLength(2);
    expect(host.textContent).not.toContain('修正文件后新建导入');
    expect(host.textContent).not.toContain('旧版本仍可使用');
    expect([...host.querySelectorAll('button')].some(button => button.textContent === '重新处理原资料包')).toBe(false);
  } finally { await act(async () => root.unmount()); }
});

it('清理汇总覆盖所有页，待领义务单独记录排队耗时和零次尝试', async () => {
  const { client, host, root, openProcessing } = setup();
  const record = { ...operation(ref(4)), command_type: 'source.revoke.v1' as const };
  vi.spyOn(client, 'knowledgeOperation').mockResolvedValue(record);
  vi.mocked(client.processing).mockResolvedValue(processingPage([record]));
  vi.mocked(client.processingStages).mockResolvedValue({
    cleanup: [{ target_kind: 'canonical_content', pending: 97, running: 1, succeeded: 12, failed: 0, result_unknown: 0 }],
    items: [{ stage_ref: ref(31), operation_ref: ref(4), kind: 'outbox', stage: 'kb-deletion-once',
      target_kind: 'canonical_content', state: 'pending', queued_at: '2026-10-29T00:00:00Z',
      started_at: null, completed_at: null, attempt_count: 0, attempt_ref: null,
      next_attempt_at: null, failure_code: null, heartbeat_at: null }],
    next_after_ref: ref(31), observed_at: '2026-10-29T00:00:59Z',
  });
  try {
    await act(async () => root.render(<KnowledgeWorkbench client={client} page="operations" visible />));
    await openProcessing();
    expect(host.querySelector('[aria-label="清理进度"]')?.textContent).toContain('已完成 12 / 110 项');
    const records = host.querySelector<HTMLDetailsElement>('.processing-stages > details')!;
    expect(records.open).toBe(false);
    records.querySelector('summary')!.click();
    expect(records.open).toBe(true);
    expect(records.textContent).toContain('规范化正文等待领取');
    expect(records.textContent).toContain('排队 59.0 秒');
    expect(records.textContent).toContain('已尝试 0 次');
    expect(records.textContent).not.toContain('开始');
  } finally { await act(async () => root.unmount()); }
});

it('处理历史保留未登记阶段的名称，受理、结束和预定处理时间显示到秒', async () => {
  const { client, host, root, openProcessing } = setup();
  const recorded: KnowledgeOperation = { ...operation(ref(4)), state: 'succeeded',
    accepted_at: '2026-09-13T15:59:47.999999Z', completed_at: '2026-09-13T16:00:12.123456Z',
    progress: { ...operation(ref(4)).progress, phase: 'waiting_maintenance', needs_refresh: false,
      next_attempt_at: '2026-09-13T16:01:39Z' } };
  vi.spyOn(client, 'knowledgeOperation').mockResolvedValue(recorded);
  vi.mocked(client.processing).mockResolvedValue(processingPage([recorded]));
  vi.mocked(client.processingStages).mockResolvedValue({ cleanup: [], items: [{ target_kind: null, queued_at: null, next_attempt_at: null, stage_ref: ref(31), operation_ref: ref(4),
    kind: 'build', stage: 'toString', state: 'succeeded', attempt_count: 1, attempt_ref: ref(32),
    started_at: '2026-09-13T16:00:01Z', completed_at: '2026-09-13T16:00:11Z', heartbeat_at: null, failure_code: null }],
    next_after_ref: null, observed_at: recorded.observed_at });
  try {
    await act(async () => root.render(<KnowledgeWorkbench client={client} page="operations" visible />));
    expect(host.querySelector('.processing-item-main')?.textContent).toContain('2026/09/13 23:59:47（上海时间）');
    await openProcessing();
    expect([...host.querySelectorAll('[aria-label="处理结果"] .event-times > div')].map(row => row.textContent))
      .toEqual(['受理2026/09/13 23:59:47（上海时间）', '结束2026/09/14 00:00:12（上海时间）']);
    expect(host.textContent).toContain('预定处理时间：2026/09/14 00:01:39（上海时间）');
    expect(host.querySelector('.processing-stages li > strong')?.textContent).toBe('toString');
    expect(host.querySelector('.processing-stages')?.textContent).toContain('2026/09/14 00:00:01（上海时间）');
    expect(host.querySelector('.processing-stages')?.textContent).toContain('2026/09/14 00:00:11（上海时间）');
  } finally { await act(async () => root.unmount()); }
});

it('资料的权利截止和版本创建日期保持分钟显示', async () => {
  const { client, catalog, host, root, click } = setup();
  catalog.mockImplementation(async view => catalogFixture(view, (view === 'spaces' || view === 'space'
    ? { ...empty, items: [space] } : view === 'sources' || view === 'source'
      ? { ...empty, items: [{ ref: ref(2), source_ref: ref(2), source_label: '含秒日期的资料',
        rights_expires_at: '2026-09-13T15:59:47.999999Z' }] }
      : view === 'source_versions' ? { ...empty, items: [{ ref: ref(3), created_at: '2026-09-13T16:00:12.123456Z',
        rights_expires_at: '2026-09-13T17:01:39Z' }] } : empty)));
  try {
    await act(async () => root.render(<KnowledgeWorkbench client={client} page="sources" visible={true} />));
    expect(host.querySelector('[data-label="有效期"]')?.textContent).toBe('2026/09/13 23:59（上海时间）');
    await click('查看详情');
    expect([...host.querySelectorAll('.version-facts dd')].map(item => item.textContent))
      .toEqual(['2026/09/14 00:00（上海时间）', '2026/09/14 01:01（上海时间）']);
  } finally { await act(async () => root.unmount()); }
});

it('中心内阶段历史按页读取，关闭忽略迟到页面，重新打开从最新阶段恢复', async () => {
  const { client, host, root, click, openProcessing } = setup();
  vi.spyOn(client, 'knowledgeOperation').mockResolvedValue({ ...operation(ref(4)), state: 'succeeded',
    progress: { ...operation(ref(4)).progress, phase: 'completed', needs_refresh: false } });
  vi.mocked(client.processing).mockResolvedValue(processingPage([operation(ref(4))]));
  const first: ProcessingStages = { cleanup: [], items: [{ target_kind: null, queued_at: null, next_attempt_at: null, stage_ref: ref(31), operation_ref: ref(4), kind: 'build', stage: 'computation',
    state: 'succeeded', attempt_count: 2, attempt_ref: ref(33), started_at: '2026-10-29T00:00:00Z',
    completed_at: '2026-10-29T00:00:01Z', heartbeat_at: null, failure_code: null }],
    next_after_ref: ref(31), observed_at: '2026-10-29T00:00:02Z' };
  let finishPage!: (page: ProcessingStages) => void;
  const stages = vi.mocked(client.processingStages).mockResolvedValueOnce(first)
    .mockImplementationOnce(() => new Promise(resolve => { finishPage = resolve; })).mockResolvedValue(first);
  try {
    await act(async () => root.render(<KnowledgeWorkbench client={client} page="operations" visible />));
    await openProcessing();
    expect(host.querySelector('.processing-stages')?.textContent).toContain('构建索引');
    expect(host.textContent).toContain('已尝试 2 次');
    await click('更早阶段');
    expect(stages).toHaveBeenLastCalledWith(ref(4), ref(31), expect.any(AbortSignal));
    await click('收起详情');
    await act(async () => finishPage({ ...first, items: [{ ...first.items[0], stage_ref: ref(32), failure_code: 'late_stage' }] }));
    expect(host.textContent).not.toContain('late_stage');
    await openProcessing();
    expect(stages).toHaveBeenLastCalledWith(ref(4), undefined, expect.any(AbortSignal));
    expect(host.textContent).not.toContain('late_stage');
  } finally { await act(async () => root.unmount()); }
});

it.each(['completed', 'waiting_review', 'waiting_maintenance'] as const)('中心详情进入 %s 后补读阶段并停止周期查询', async ending => {
  vi.useFakeTimers();
  const { client, root, openProcessing } = setup();
  const background = (phase: KnowledgeOperation['progress']['phase']): KnowledgeOperation => ({ ...operation(ref(4)), state: 'succeeded',
    progress: { ...operation(ref(4)).progress, phase, needs_refresh: phase === 'queued' || phase === 'running' } });
  vi.mocked(client.processing).mockResolvedValue(processingPage([background(ending)]));
  const observe = vi.spyOn(client, 'knowledgeOperation').mockResolvedValueOnce(background('queued'))
    .mockResolvedValueOnce(background('running')).mockResolvedValue(background(ending));
  try {
    await act(async () => root.render(<KnowledgeWorkbench client={client} page="operations" visible />));
    await openProcessing();
    await act(async () => { await vi.advanceTimersByTimeAsync(4000); });
    expect(observe).toHaveBeenCalledTimes(3);
    const reads = vi.mocked(client.processingStages).mock.calls.length;
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(client.processingStages).toHaveBeenCalledTimes(reads + 1);
    await act(async () => { await vi.advanceTimersByTimeAsync(14000); });
    expect(observe).toHaveBeenCalledTimes(3);
    expect(client.processingStages).toHaveBeenCalledTimes(reads + 1);
  } finally { await act(async () => root.unmount()); }
});

it('未选中的操作由空间摘要跟踪，断网后低频恢复，处理完成停止高频刷新', async () => {
  vi.useFakeTimers();
  const { client, catalog, root, host } = setup();
  let needsRefresh = true, disconnected = false;
  catalog.mockImplementation(async view => {
    if (disconnected) throw new TypeError('Failed to fetch');
    return catalogFixture(view, (view === 'spaces' || view === 'space'
      ? { ...empty, items: [{ ...space, needs_refresh: view === 'space' && needsRefresh }] } : empty));
  });
  const observe = vi.spyOn(client, 'knowledgeOperation');
  try {
    await act(async () => root.render(<KnowledgeWorkbench client={client} page="sources" visible={true} />));
    const initial = catalog.mock.calls.length;
    await act(async () => { await vi.advanceTimersByTimeAsync(4000); });
    expect(catalog.mock.calls.length).toBeGreaterThan(initial);
    disconnected = true;
    await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
    expect(host.querySelector('[role="alert"]')?.textContent).toContain('网络连接暂时中断');
    const failed = catalog.mock.calls.length;
    disconnected = false;
    needsRefresh = false;
    await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
    expect(host.querySelector('[role="alert"]')?.textContent).toContain('网络连接暂时中断');
    expect(catalog).toHaveBeenCalledTimes(failed);
    await act(async () => { await vi.advanceTimersByTimeAsync(27_999); });
    expect(catalog).toHaveBeenCalledTimes(failed);
    expect(host.querySelector('[role="alert"]')).not.toBeNull();
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(host.querySelector('[role="alert"]')).toBeNull();
    const finished = catalog.mock.calls.length;
    await act(async () => { await vi.advanceTimersByTimeAsync(12000); });
    expect(catalog).toHaveBeenCalledTimes(finished);
    expect(observe).not.toHaveBeenCalled();
  } finally { await act(async () => root.unmount()); }
});

it('空间列表翻页保留实际选择，返回首页不累计装载，失败可在当前页处理', async () => {
  const { client, catalog, host, root, click } = setup();
  const nextSpace = { ...space, ref: ref(9), space_ref: ref(9) };
  catalog.mockImplementation(async (view, query) => {
    if (view === 'spaces') return catalogFixture(view, (query?.after_ref ? { items: [nextSpace], next_after_ref: ref(10) } : { items: [space], next_after_ref: ref(8) }));
    if (view === 'space') return catalogFixture(view, ({ ...empty, items: [space] }));
    return catalogFixture(view, (empty));
  });
  try {
    await act(async () => root.render(<KnowledgeWorkbench client={client} page="sources" visible={true} />));
    await click('选择知识空间');
    await act(async () => host.querySelector<HTMLButtonElement>('.knowledge-space-list button')!.click());
    await click('切换知识空间');
    await click('下一页');
    expect(host.querySelector('.knowledge-scope-current')?.textContent).toContain(ref(1));
    expect(host.querySelectorAll('.knowledge-space-list button')).toHaveLength(1);
    expect(host.querySelector('.knowledge-space-list')?.textContent).toContain(ref(9));
    await click('返回首页');
    expect(host.querySelector('.knowledge-space-list')?.textContent).toContain(ref(1));
    expect(host.querySelector('.knowledge-space-list')?.textContent).not.toContain(ref(9));
    catalog.mockRejectedValueOnce(new BusinessWorkbenchApiError('空间列表读取失败', 'unavailable', '', 503));
    await click('下一页');
    expect(host.textContent).toContain('空间列表读取失败');
    expect(host.querySelector('.knowledge-scope-current')?.textContent).toContain(ref(1));
    expect(host.querySelector('.knowledge-space-list')?.textContent).toContain(ref(1));
    await click('下一页');
    catalog.mockRejectedValueOnce(new BusinessWorkbenchApiError('空间目录当前不可访问', 'forbidden', '', 403));
    await click('返回首页');
    expect(host.querySelector('dialog [role="alert"]')?.textContent).toBe('空间目录当前不可访问');
    expect(host.querySelectorAll('.knowledge-space-list button')).toHaveLength(0);
    expect(host.querySelectorAll('.knowledge-space-paging button')).toHaveLength(0);
    await click('关闭空间选择');
    await click('切换知识空间');
    expect(host.querySelector('.knowledge-space-list')?.textContent).toContain(ref(1));
    expect(host.querySelector('.knowledge-space-list')?.textContent).not.toContain(ref(9));
  } finally { await act(async () => root.unmount()); }
});

it.each([[400, 'query'], [422, 'resend']] as const)('HTTP %s 拒绝保留输入，未知结果通过 %s 核对原身份；刷新失败不改写受理结果', async (status, mode) => {
  const { client, catalog, host, root, button, click } = setup();
  const pendingStorageKey = await authenticate(client, '操作恢复账户');
  const source = { ref: ref(2), source_ref: ref(2), source_label: '准备构建的资料', state: 'readable',
    rights_state: 'confirmed', current_source_version_ref: ref(3) };
  catalog.mockImplementation(async view => catalogFixture(view, (view === 'spaces' || view === 'space'
    ? { ...empty, items: [space] } : view === 'sources' ? { ...empty, items: [source] } : empty)));
  let originalRef = '';
  const mutation = vi.spyOn(client, 'knowledgeMutation');
  const rejectedMessage = status === 400 ? '请求字段不符合契约' : '本次提交的资料或修订信息无效，请核对后重新确认。';
  const rejection = status === 400 ? { success: false, data: null,
    error: { code: 'REQUEST_FIELD_INVALID', message: rejectedMessage, details: null },
    trace_id: `trc_${'a'.repeat(32)}`, timestamp: '2026-10-29T00:00:00Z' }
    : { reason: 'knowledge_request_invalid', operation_ref: null, existing_source_ref: null, next_action: 'refresh' };
  const transport = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) =>
    new Response(JSON.stringify(operation(JSON.parse(String(init?.body)).operation_ref)), { status: 202,
      headers: { 'Content-Type': 'application/json' } }))
    .mockResolvedValueOnce(new Response(JSON.stringify(rejection), { status, headers: { 'Content-Type': 'application/json' } }))
    .mockRejectedValueOnce(new TypeError('连接中断'));
  vi.stubGlobal('fetch', transport);
  const observe = vi.spyOn(client, 'knowledgeOperation').mockImplementation(async reference => {
    if (mode === 'resend') throw new BusinessWorkbenchApiError('原操作尚未受理', 'missing', '', 404);
    return operation(reference);
  });
  try {
    await act(async () => root.render(<KnowledgeWorkbench client={client} page="sources" visible />));
    await click('查看详情');
    await click('诊断构建');
    await click('准备构建');
    const catalogReads = catalog.mock.calls.length;
    await click('确认资料并构建索引');
    expect(host.textContent).toContain(rejectedMessage);
    expect(catalog).toHaveBeenCalledTimes(catalogReads);
    expect(observe).not.toHaveBeenCalled();
    expect(transport).toHaveBeenCalledTimes(1);
    expect(host.textContent).toContain('准备构建的资料');
    expect(button('确认资料并构建索引').disabled).toBe(false);
    expect(sessionStorage.getItem(pendingStorageKey)).toBeNull();
    await click('确认资料并构建索引');
    originalRef = mutation.mock.calls[1][2].operation_ref;
    expect(host.textContent).toContain('提交结果待核对');
    expect(button('确认资料并构建索引').disabled).toBe(true);
    expect(button('重传原请求').disabled).toBe(true);
    expect(JSON.parse(sessionStorage.getItem(pendingStorageKey) ?? 'null')).toMatchObject({
      pending: { body: { operation_ref: originalRef } }, receipt: null,
    });
    // 仅使受理之后的刷新失败，不改变业务 API 的受理结果。
    if (mode === 'query') catalog.mockRejectedValueOnce(new Error('列表读取中断'));
    await click('查询原操作');
    expect(observe).toHaveBeenCalledWith(originalRef, expect.any(AbortSignal));
    if (mode === 'resend') {
      expect(button('重传原请求').disabled).toBe(false);
      catalog.mockRejectedValueOnce(new Error('列表读取中断'));
      await click('重传原请求');
      expect(mutation.mock.calls[2]).toEqual(mutation.mock.calls[1]);
    }
    expect(host.textContent).toContain('操作已经受理，列表暂未刷新');
    expect(host.textContent).not.toContain('提交结果待核对');
    expect([...host.querySelectorAll('button')].some(item => item.textContent === '确认资料并构建索引')).toBe(false);
    expect(JSON.parse(sessionStorage.getItem(pendingStorageKey) ?? 'null')).toEqual({
      pending: null, receipt: { operationRef: originalRef, spaceRef: ref(1) },
    });
    expect(mutation).toHaveBeenCalledTimes(mode === 'query' ? 2 : 3);
  } finally { await act(async () => root.unmount()); }
});

it('快速切换资料及操作时只显示当前选择，离开页面后不恢复迟到的详情', async () => {
  const { client, catalog, host, root, click, openProcessing } = setup();
  const pendingStorageKey = await authenticate(client, '损坏暂存账户');
  // 损坏的当前账户暂存不能使管理页在首次渲染时崩溃。
  sessionStorage.setItem(pendingStorageKey, '{"pending":');
  const pendingDetails = new Map<string, (value: CatalogPage<'source_versions'>) => void>();
  const pendingOperations = new Map<string, (value: KnowledgeOperation) => void>();
  const sources = [2, 3].map(value => ({ ref: ref(value), source_ref: ref(value), source_label: `资料 ${value}`, state: 'readable' }));
  catalog.mockImplementation(async (view, query) => {
    if (view === 'spaces' || view === 'space') return catalogFixture(view, ({ ...empty, items: [space] }));
    if (view === 'sources') return catalogFixture(view, ({ ...empty, items: sources }));
    if (view === 'source_versions') return new Promise<CatalogPage<'source_versions'>>(resolve => pendingDetails.set(query?.subject_ref as string, resolve));
    return catalogFixture(view, (empty));
  });
  vi.spyOn(client, 'knowledgeOperation').mockImplementation(async reference => new Promise(resolve => pendingOperations.set(reference, resolve)));
  vi.mocked(client.processing).mockResolvedValue(processingPage([
    operation(ref(4)), operation(ref(5)), { ...operation(ref(6)), accepted_at: '2026-09-13T08:00:01Z' }
  ]));
  const select = async (label: string, index: number) => { await act(async () => {
    [...host.querySelectorAll<HTMLButtonElement>('button')].filter(item => (item.getAttribute('aria-label') ?? item.textContent) === label)[index].click();
  }); };
  try {
    await act(async () => root.render(<KnowledgeWorkbench client={client} page="sources" visible={true} />));
    await select('查看详情', 0);
    await click('返回资料列表');
    await select('查看详情', 1);
    await act(async () => pendingDetails.get(ref(3))!(catalogFixture('source_versions', { ...empty, items: [{ ref: ref(13), version_label: '当前选择的版本' }] })));
    await act(async () => pendingDetails.get(ref(2))!(catalogFixture('source_versions', { ...empty, items: [{ ref: ref(12), version_label: '迟到的旧版本' }] })));
    expect(host.textContent).toContain('当前选择的版本');
    expect(host.textContent).not.toContain('迟到的旧版本');
    await click('返回资料列表');
    await select('查看详情', 0);
    await act(async () => root.render(<KnowledgeWorkbench client={client} page="operations" visible={true} />));
    await act(async () => pendingDetails.get(ref(2))!(catalogFixture('source_versions', { ...empty, items: [{ ref: ref(12), version_label: '离开后的旧版本' }] })));
    expect(host.textContent).not.toContain('离开后的旧版本');
    expect(host.querySelector('.processing-day')?.textContent).toContain('2026-09-13 · 上海时间');
    expect(host.querySelector('.processing-item-main time')?.textContent).toBe('16:00:00');
    const rows = host.querySelectorAll('.processing-item-main');
    expect(rows[0].textContent).toContain('本页第 1 条');
    expect(rows[2].textContent).toContain('16:00:01');
    expect(rows[2].textContent).not.toContain('本页第');
    expect(host.querySelector('.processing-item-main time')?.getAttribute('title')).toBe('2026/09/13 16:00:00（上海时间）');
    await openProcessing(0);
    expect(host.querySelector('.processing-heading h2')?.textContent).toContain('本页第 1 条');
    await click('收起详情');
    await openProcessing(1);
    expect(host.querySelector('.processing-heading h2')?.textContent).toContain('本页第 2 条');
    await act(async () => pendingOperations.get(ref(5))!({ ...operation(ref(5)), failure_code: '当前选择的状态' }));
    await act(async () => pendingOperations.get(ref(4))!({ ...operation(ref(4)), failure_code: '迟到的旧状态' }));
    expect(host.textContent).toContain('当前选择的状态');
    expect(host.textContent).not.toContain('迟到的旧状态');
    await click('收起详情');
    expect(host.textContent).not.toContain('当前选择的状态');
  } finally { await act(async () => root.unmount()); }
});

it('空间权限恢复后，发布工作区显式核对会重读此前拒绝的预检', async () => {
  vi.useFakeTimers();
  const { client, host, root, click } = setup();
  await authenticate(client, 'administrator');
  const publishing = publicationFixture(client);
  publishing.preflight.mockRejectedValueOnce(new BusinessWorkbenchApiError('空间暂不可访问', 'forbidden', '', 403));
  try {
    await act(async () => root.render(<Library client={client} route={{ page: 'sources' }} visible workspace="admin"
      selectedSpace={ref(1)} onSpaceChange={vi.fn()} onChooseFile={vi.fn()} onRouteChange={vi.fn()} />));
    await click('发布空间版本');
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(publishing.preflight).toHaveBeenCalledTimes(1);
    expect(host.querySelector('.space-release-page')?.textContent).toContain('空间暂不可访问');
    await click('重新核对变更');
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(publishing.preflight).toHaveBeenCalledTimes(2);
    expect(host.querySelector('.space-release-page')?.textContent).not.toContain('空间暂不可访问');
  } finally { await act(async () => root.unmount()); }
});


it.each([
  { role: 'organization_admin', audience: 'platform_public', canGovern: false },
  { role: 'platform_admin', audience: 'platform_public', canGovern: true },
  { role: 'organization_admin', audience: 'organization_private', canGovern: true },
] as const)('$role 在 $audience 按目标空间区分评测阅读与写入', async ({ role, audience, canGovern }) => {
  const { client, catalog, host, root, click } = setup();
  await authenticate(client, 'evaluation-operator', role);
  const scope = spaceFixture({ ...space, audience_kind: audience,
    organization_context_ref: audience === 'platform_public' ? null : 'org_fixture' });
  catalog.mockImplementation(async view => catalogFixture(view, view === 'spaces' || view === 'space'
    ? { items: [scope] } : view === 'sources' || view === 'source'
      ? { items: [sourceFixture({ source_ref: ref(2), source_label: '可读资料', current_source_version_ref: ref(3),
        classification: audience === 'platform_public' ? 'public' : 'internal', owned: false, visibility: 'space_authenticated' })] }
      : empty));
  const digest = `sha256:${'a'.repeat(64)}`;
  const access = { access_revision: '2', content_binding_digest: digest,
    checked_at: new Date().toISOString(), expires_at: new Date(Date.now() + 60000).toISOString() };
  const state = { dataset_ref: ref(20), dataset_role: 'internal_development' as const, data_basis: 'real' as const,
    definition_digest: digest, predecessor_digest: null, current_definition_digest: null, current_draft_digest: digest,
    created_by: 'evaluation-operator', created_at: access.checked_at, confirmed_by: null, confirmed_at: null,
    content_ready: true, sample_count: 2, sample_refs: [ref(23), ref(25)], source_version_refs: [ref(3)], next_after_ref: null };
  vi.mocked(client.evaluationDefinitions).mockResolvedValue({ items: [{ dataset_ref: ref(20),
    definition_digest: null, draft_digest: digest, sample_count: 0, draft_sample_count: 2,
    available: false, source_version_ref: null, dataset_role: 'internal_development',
    source_version_refs: [], draft_source_version_refs: [ref(3)] }], next_after_ref: null });
  vi.mocked(client.evaluationDefinition).mockResolvedValue(state);
  const sample = vi.spyOn(client, 'evaluationSample').mockResolvedValue({ ...access,
    dataset_ref: ref(20), definition_digest: digest, sample_ref: ref(23), query_text: '资料说明了什么？',
    query_route: 'hybrid', query_complexity: ['single_fact'], numeric_tuples: [],
    claims: [{ claim_ref: ref(26), text: '资料中的标准事实。', evidence_atom_refs: [ref(24)], numeric_tuple_ordinals: [] }],
    evidence_atom_refs: [ref(24)], source_version_refs: [ref(3)], selected_source_refs: [ref(2)],
    axis_codes: [], cohort_codes: [], expected_retrieval_status: 'sufficient',
    expected_retrieval_reason_code: 'acceptable_evidence_bundle', expected_answer_status: 'sufficient',
    expected_answer_reason_code: 'acceptable_evidence_bundle' });
  const evidence = vi.spyOn(client, 'evaluationSampleEvidence').mockResolvedValue({ ...access,
    dataset_ref: ref(20), definition_digest: digest, sample_ref: ref(23), evidence_atom_ref: ref(24),
    source_version_ref: ref(3), material_ref: ref(27), location: '第一段',
    content: '资料中的标准事实。', content_shape: 'prose' });
  vi.spyOn(client, 'evaluationSampleAccess').mockResolvedValue(access);
  const edit = vi.spyOn(client, 'editEvaluationSample').mockResolvedValue(state);
  const confirm = vi.spyOn(client, 'confirmEvaluationDefinition').mockResolvedValue(state);
  function EvaluationPage() {
    const [route, setRoute] = useState<KnowledgeRoute>({ page: 'evaluation' });
    return <Library client={client} route={route} workspace={knowledgeRouteWorkspace(route)} visible
      selectedSpace={ref(1)} onSpaceChange={vi.fn()} onRouteChange={setRoute} onChooseFile={vi.fn()} />;
  }
  try {
    await act(async () => root.render(<EvaluationPage />));
    await click('进入检查');
    await click('版本与分析');
    await click('问答质量检查');
    expect(host.querySelectorAll('.document-context')).toHaveLength(1);
    expect(host.querySelectorAll('.source-guidance')).toHaveLength(1);
    await click('题集与参考标准');
    expect(host.textContent?.includes('当前账号可按权限查看题集和原文')).toBe(!canGovern);
    for (const label of ['新建校准集（当前文件）', '为当前文件新建版本检查集']) {
      expect([...host.querySelectorAll('button')].some(button => (button.getAttribute('aria-label') ?? button.textContent) === label)).toBe(canGovern);
    }
    const draft = host.querySelector<HTMLButtonElement>(`button[aria-label^="开发校准集 ${ref(20).slice(-8)}：核对当前草稿"]`);
    expect(draft).not.toBeNull();
    await act(async () => draft!.click());
    for (const label of ['加入草稿并核对', '移出所选题目并保存新草稿', '已核对标准事实，确认本次评测集']) {
      expect([...host.querySelectorAll('button')].some(button => (button.getAttribute('aria-label') ?? button.textContent) === label)).toBe(canGovern);
    }
    await click('题目 1');
    expect(sample).toHaveBeenCalledWith(ref(1), ref(20), ref(23), digest, expect.any(AbortSignal));
    await act(async () => [...host.querySelectorAll('summary')].find(item => item.textContent === '核对本题原文')!.click());
    await click('原文片段 1');
    expect(evidence).toHaveBeenCalledWith(ref(1), ref(20), ref(23), ref(24), digest, expect.any(AbortSignal));
    expect(host.querySelector('.source-preview-text')?.textContent).toBe('资料中的标准事实。');
    expect(host.querySelector<HTMLFieldSetElement>('form > fieldset')?.disabled).toBe(!canGovern);
    await act(async () => host.querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true })));
    expect(edit).toHaveBeenCalledTimes(canGovern ? 1 : 0);
    expect(confirm).not.toHaveBeenCalled();
  } finally { await act(async () => root.unmount()); }
});

it('从详情返回时保留本页筛选，筛选结果使用重新读取的目录', async () => {
  const { client, catalog, host, root, click } = setup();
  let current = '讲义初稿';
  catalog.mockImplementation(async view => catalogFixture(view, view === 'spaces' || view === 'space'
    ? { ...empty, items: [space] } : view === 'sources' ? { ...empty, items: [
      { ref: ref(2), source_ref: ref(2), source_label: current, state: 'readable' },
      { ref: ref(3), source_ref: ref(3), source_label: '签到表', state: 'readable' }
    ] } : empty));
  const search = () => host.querySelector<HTMLInputElement>('input[aria-label="筛选本页资料"]')!;
  try {
    await act(async () => root.render(<KnowledgeWorkbench client={client} page="sources" visible />));
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(search(), '讲义');
      search().dispatchEvent(new Event('input', { bubbles: true }));
    });
    await click('讲义初稿');
    current = '讲义定稿';
    await click('返回资料列表');
    expect(search().value).toBe('讲义');
    expect(host.querySelectorAll('.library-file-title')).toHaveLength(1);
    expect(host.querySelector('.library-file-title')?.textContent).toBe('讲义定稿');
  } finally { await act(async () => root.unmount()); }
});
