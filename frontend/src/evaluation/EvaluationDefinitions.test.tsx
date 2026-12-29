/** 目录状态变化不能吞掉受理结果，离开文件库后迟到响应不能恢复旧选择。 */
// @vitest-environment jsdom
import { act, useState } from 'react';
import { versionFixture } from '../knowledge/catalog.test-support';
import { createRoot } from 'react-dom/client';
import { beforeEach, expect, it, vi } from 'vitest';
import { EvaluationDefinitions } from './EvaluationDefinitions';
import { BusinessWorkbenchApiClient, BusinessWorkbenchApiError, type EvaluationDefinitionState, type EvaluationSampleDetail, type KnowledgeMutation, type CatalogPage, type CatalogItem, type SessionView } from '../api/client';

const ref = (n: number) => `01940000-0000-7000-8000-${String(n).padStart(12, '0')}`;
const currentSession: SessionView = { account_ref: 'current-account', authorization_revision: 1, capabilities: ['view'],
  organization_context_ref: 'org_fixture', department_ref: 'department_fixture', role: 'platform_admin',
  username: 'current-account', csrf_header: 'X-CSRF', csrf_token: 'token', expires_at: 100, idle_expires_at: 100 };
beforeEach(() => {
  vi.spyOn(BusinessWorkbenchApiClient.prototype, 'sessionIdentity', 'get').mockReturnValue(currentSession);
});
const sources = (versions: number[] = [2], source = 5, more = false): CatalogPage<'evaluation_sources'> => ({
  view: 'evaluation_sources', items: versions.map(n => ({ ref: ref(n), source_ref: ref(source),
    source_version_ref: ref(n), source_label: `资料 ${n}`, version_label: 'v1' })),
  next_after_ref: more ? ref(24) : null
});

function mockReviewedRelatedAtom(client: BusinessWorkbenchApiClient, digest: string) {
  const now = Date.now();
  const detail: EvaluationSampleDetail = {
    access_revision: '3', axis_codes: [], checked_at: new Date(now).toISOString(),
    claims: [], cohort_codes: [], content_binding_digest: digest, dataset_ref: ref(3),
    definition_digest: digest, evidence_atom_refs: [ref(7)],
    expected_answer_status: 'sufficient', expected_answer_reason_code: 'acceptable_evidence_bundle',
    expected_retrieval_status: 'sufficient', expected_retrieval_reason_code: 'acceptable_evidence_bundle',
    expires_at: new Date(now + 60000).toISOString(), numeric_tuples: [], query_complexity: [],
    query_route: 'hybrid', query_text: '已有事实题', sample_ref: ref(4),
    selected_source_refs: [ref(2)], source_version_refs: [ref(2)]
  };
  return { detail, read: vi.spyOn(client, 'evaluationSample').mockResolvedValue(detail) };
}

it('确认版与新草稿按明确修订读取，迟到草稿不覆盖确认版且写入只取当前草稿', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const client = new BusinessWorkbenchApiClient();
  const confirmedDigest = `sha256:${'a'.repeat(64)}`, draftDigest = `sha256:${'b'.repeat(64)}`;
  const catalog = vi.spyOn(client, 'evaluationDefinitions').mockResolvedValue({ items: [{ dataset_ref: ref(3),
    dataset_role: 'version_evaluation', definition_digest: confirmedDigest, draft_digest: draftDigest,
    sample_count: 1, draft_sample_count: 1, available: true, source_version_ref: ref(2),
    source_version_refs: [ref(2)], draft_source_version_refs: [ref(2)], draft_content_ready: true }], next_after_ref: null });
  const draft: EvaluationDefinitionState = { dataset_ref: ref(3), dataset_role: 'version_evaluation', data_basis: 'real',
    definition_digest: draftDigest, predecessor_digest: confirmedDigest,
    current_definition_digest: confirmedDigest, current_draft_digest: draftDigest,
    created_by: 'current-account', created_at: new Date().toISOString(), confirmed_by: null, confirmed_at: null,
    content_ready: true, sample_count: 1, sample_refs: [ref(4)], source_version_refs: [ref(2)], next_after_ref: null };
  const confirmed = { ...draft, definition_digest: confirmedDigest,
    confirmed_by: 'current-account', confirmed_at: new Date().toISOString() };
  let release: (value: EvaluationDefinitionState) => void = () => {}, first = true;
  const read = vi.spyOn(client, 'evaluationDefinition').mockImplementation(async (_space, _dataset, digest) => {
    if (!digest && first) { first = false; return new Promise(done => { release = done; }); }
    return digest === confirmedDigest ? confirmed : draft;
  });
  const { detail, read: readSample } = mockReviewedRelatedAtom(client, confirmedDigest);
  readSample.mockImplementation(async (_space, _dataset, _sample, digest) => ({ ...detail, definition_digest: digest,
    claims: [{ claim_ref: ref(6), text: '保留原文换行\n第二行', evidence_atom_refs: [ref(7)], numeric_tuple_ordinals: [] }],
    query_text: digest === confirmedDigest ? '已确认的问题' : '待确认的问题', query_complexity: ['single_fact'] }));
  const edit = vi.spyOn(client, 'editEvaluationSample');
  const confirm = vi.spyOn(client, 'confirmEvaluationDefinition').mockResolvedValue({ ...draft,
    confirmed_by: 'current-account', confirmed_at: new Date().toISOString() });
  const onSubmit = vi.fn().mockResolvedValue(false);
  const target = versionFixture({ knowledge_version_ref: ref(8), source_count: 1, source_version_ref: ref(2) });
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  const click = async (label: string) => act(async () => {
    const button = [...host.querySelectorAll<HTMLButtonElement>('button')].find(item => item.textContent === label);
    if (!button) throw new Error(`缺少操作：${label}`);
    button.click();
  });
  try {
    await act(async () => root.render(<EvaluationDefinitions canGovern client={client} spaceRef={ref(1)} sourceRef={ref(5)}
      targetVersion={target} accessRevision="3" disabled={false} refreshKey="" onSubmit={onSubmit} />));
    expect(host.textContent).toContain('已确认 1 题 · 待确认草稿 1 题');
    const maintenance = host.querySelector<HTMLDetailsElement>('.evaluation-scope')!;
    expect(maintenance.open).toBe(false);
    expect(maintenance.querySelector('summary')?.textContent).toBe('新建版本检查集');
    expect(maintenance.textContent).toContain('为当前文件新建版本检查集');
    expect(maintenance.contains(host.querySelector('.evaluation-run'))).toBe(false);
    const draftLabel = '核对当前草稿';
    await click(draftLabel); await click('查看已确认版');
    expect(read.mock.calls.map(call => call[2])).toEqual([undefined, confirmedDigest]);
    await act(async () => release(draft));
    expect(host.textContent).toContain('查看已确认标准');
    await click('题目 1');
    expect(readSample).toHaveBeenLastCalledWith(ref(1), ref(3), ref(4), confirmedDigest, expect.any(AbortSignal));
    expect(host.querySelector('.evaluation-sample .evaluation-text p')?.textContent).toBe('已确认的问题');
    expect(host.querySelector('.evaluation-sample fieldset .evaluation-text p')?.textContent).toBe('保留原文换行\n第二行');
    expect(host.querySelector('.evaluation-sample textarea')).toBeNull();
    expect(host.querySelector('.evaluation-editor h3')?.textContent).toBe('查看已确认标准');
    expect(host.querySelector('.evaluation-run h3')?.textContent).toBe('运行已确认版 · 1 题');
    expect(host.querySelector('.evaluation-sets details')?.textContent).toContain(ref(3));
    expect(host.textContent).not.toContain('保存题目修改');
    expect(host.textContent).not.toContain('已核对标准事实，确认本次评测集');
    await click('按已确认标准运行');
    expect(onSubmit.mock.calls[0][0]).toMatchObject({ name: 'businessWorkbenchKnowledgeVersionEvaluate',
      body: { evaluation_definition_digest: confirmedDigest } });
    expect(host.textContent).toContain('查看已确认标准');
    expect(confirm).not.toHaveBeenCalled(); expect(edit).not.toHaveBeenCalled();
    await click(draftLabel); await click('题目 1');
    expect(readSample).toHaveBeenLastCalledWith(ref(1), ref(3), ref(4), draftDigest, expect.any(AbortSignal));
    expect(host.querySelector<HTMLTextAreaElement>('textarea')!.value).toBe('待确认的问题');
    expect(host.querySelector('textarea')!.matches(':disabled')).toBe(false);
    expect(host.querySelector('.evaluation-confirm')).toBeNull();
    expect(host.querySelector('.evaluation-launch')?.hasAttribute('open')).toBe(false);
    await click('取消编辑');
    expect(host.querySelector('.evaluation-sample')).toBeNull();
    await click('已核对标准事实，确认本次评测集');
    expect(confirm).toHaveBeenCalledExactlyOnceWith(ref(1), ref(3), draftDigest);
    expect(edit).not.toHaveBeenCalled();
    await click('查看已确认版');
    catalog.mockResolvedValue({ items: [{ dataset_ref: ref(3), dataset_role: 'version_evaluation',
      definition_digest: draftDigest, draft_digest: null, sample_count: 1, draft_sample_count: 0,
      available: true, source_version_ref: ref(2), source_version_refs: [ref(2)] }], next_after_ref: null });
    await click('刷新目录');
    expect(host.textContent).toContain('已有新的确认修订');
    const run = [...host.querySelectorAll<HTMLButtonElement>('button')]
      .find(button => button.textContent === '按已确认标准运行')!;
    expect(run.disabled).toBe(true);
    await act(async () => run.click());
    expect(onSubmit).toHaveBeenCalledTimes(1);
  } finally {
    await act(async () => root.unmount()); host.remove(); sessionStorage.clear(); vi.restoreAllMocks(); vi.unstubAllGlobals();
  }
});

it('受理中的目录刷新保留原操作，关闭后丢弃迟到结果', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const digest = `sha256:${'a'.repeat(64)}`;
  const client = new BusinessWorkbenchApiClient();
  vi.spyOn(client, 'catalog').mockResolvedValue(sources());
  vi.spyOn(client, 'evaluationDefinitions').mockResolvedValue({ items: [], next_after_ref: null });
  const state: EvaluationDefinitionState = { dataset_ref: ref(3), dataset_role: 'version_evaluation', data_basis: 'synthetic', definition_digest: digest,
    predecessor_digest: null, current_definition_digest: null, current_draft_digest: digest,
    created_by: 'current-account', created_at: new Date().toISOString(), confirmed_by: null, confirmed_at: null,
    content_ready: true, sample_count: 1, sample_refs: [ref(4)], source_version_refs: [ref(2)], next_after_ref: null };
  const detail = vi.spyOn(client, 'evaluationDefinition').mockResolvedValue(state);
  vi.stubGlobal('BroadcastChannel', class { onmessage = null; close() {} });
  const accepted: KnowledgeMutation[] = [];
  let resolve: (value: boolean) => void = () => {};
  function Harness() {
    const [revision, setRevision] = useState(0);
    return <EvaluationDefinitions canGovern client={client} spaceRef={ref(1)} sourceRef={ref(5)} targetVersion={null}
      accessRevision="3" disabled={false} refreshKey={String(revision)}
      onSubmit={value => { accepted.push(value); setRevision(n => n + 1); return new Promise(done => { resolve = done; }); }} />;
  }
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  const click = async (label: string) => act(async () => {
    const button = [...host.querySelectorAll('button')].find(item => item.textContent === label);
    if (!button) throw new Error(`缺少操作：${label}`);
    button.click();
  });
  try {
    await act(async () => root.render(<Harness />));
    await click('题集与参考标准'); await click('为当前文件新建版本检查集');
    expect(accepted).toHaveLength(1);
    await act(async () => resolve(true));
    expect(host.textContent).toContain('已受理样本准备');
    expect(host.textContent).toContain('核对评测标准');
    const call = accepted[0];
    if (call.name !== 'businessWorkbenchPrepareEvaluation') throw new Error('准备入口不正确');
    expect(detail.mock.calls[0][1]).toBe(call.body.dataset_ref);
    expect(call.body.source_version_refs).toEqual([ref(2)]);
    await click('为当前文件新建版本检查集');
    await click('收起题集与标准');
    await act(async () => resolve(true));
    await click('题集与参考标准');
    expect(host.textContent).not.toContain('核对评测标准');
    expect(detail).toHaveBeenCalledTimes(1); // 新建版本集不读取旧定义；关闭后不读取迟到结果。
  } finally {
    await act(async () => root.unmount()); host.remove(); vi.restoreAllMocks(); vi.unstubAllGlobals();
  }
});

it('开发校准与新版本检查集沿用当前文件的合成标记', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const client = new BusinessWorkbenchApiClient();
  vi.spyOn(client, 'catalog').mockResolvedValue(sources());
  vi.spyOn(client, 'evaluationDefinitions').mockResolvedValue({ items: [{ dataset_ref: ref(3),
    definition_digest: null, draft_digest: `sha256:${'a'.repeat(64)}`, sample_count: 0,
    draft_sample_count: 1, available: false, source_version_ref: ref(2) }], next_after_ref: null });
  const state: EvaluationDefinitionState = { dataset_ref: ref(3), dataset_role: 'internal_development',
    data_basis: 'synthetic', definition_digest: `sha256:${'a'.repeat(64)}`, predecessor_digest: null,
    current_definition_digest: null, current_draft_digest: `sha256:${'a'.repeat(64)}`,
    created_by: 'current-account', created_at: new Date().toISOString(), confirmed_by: null, confirmed_at: null,
    content_ready: true, sample_count: 1, sample_refs: [ref(4)], source_version_refs: [ref(2)], next_after_ref: null };
  const create = vi.spyOn(client, 'createInternalDevelopmentDraft')
    .mockImplementation(async (_space, body) => ({ ...state, dataset_ref: body.dataset_ref }));
  vi.spyOn(client, 'session').mockResolvedValue({ account_ref: 'current-account', capabilities: ['view', 'import', 'build', 'review_evaluation', 'confirm_use', 'configure_space_use', 'activate', 'recycle_restore', 'permanent_delete', 'share_source'], authorization_revision: 1, organization_context_ref: 'org_fixture', department_ref: 'department_fixture', role: 'platform_admin' as const, username: 'current-account', csrf_header: 'X-CSRF', csrf_token: 'token',
    expires_at: 100, idle_expires_at: 100 });
  vi.spyOn(client, 'evaluationDefinition').mockResolvedValue(state);
  const onSubmit = vi.fn().mockResolvedValue(false);
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  try {
    await act(async () => root.render(<EvaluationDefinitions canGovern client={client} spaceRef={ref(1)} sourceRef={ref(5)}
      targetVersion={null} accessRevision="3" disabled={false} refreshKey="" onSubmit={onSubmit} />));
    await act(async () => host.querySelector<HTMLButtonElement>('button[aria-expanded]')!.click());
    await act(async () => host.querySelector<HTMLInputElement>('input[type="checkbox"]')!.click());
    await act(async () => [...host.querySelectorAll<HTMLButtonElement>('button')]
      .find(button => button.textContent === '新建校准集（当前文件）')!.click());
    expect(create).toHaveBeenCalledTimes(1);
    expect(create.mock.calls[0][0]).toBe(ref(1));
    expect(create.mock.calls[0][1]).toMatchObject({ source_version_refs: [ref(2)], data_basis: 'synthetic' });
    expect(onSubmit).not.toHaveBeenCalled();
    expect(host.textContent).toContain('标准事实并确认后');
    await act(async () => [...host.querySelectorAll<HTMLButtonElement>('button')]
      .find(button => button.textContent === '为当前文件新建版本检查集')!.click());
    expect(onSubmit).toHaveBeenCalledTimes(1);
    const versionDraft = onSubmit.mock.calls[0][0] as KnowledgeMutation;
    if (versionDraft.name !== 'businessWorkbenchPrepareEvaluation') throw new Error('版本检查入口不正确');
    expect(versionDraft.body.dataset_ref).not.toBe(ref(3));
    expect(versionDraft.body.data_basis).toBe('synthetic');
    await act(async () => root.render(<EvaluationDefinitions canGovern client={client} spaceRef={ref(1)} sourceRef={ref(6)}
      targetVersion={null} accessRevision="3" disabled={false} refreshKey="" onSubmit={onSubmit} />));
    expect(host.querySelector<HTMLInputElement>('input[type="checkbox"]')!.checked).toBe(false);
  } finally {
    await act(async () => root.unmount()); host.remove(); sessionStorage.clear(); vi.restoreAllMocks(); vi.unstubAllGlobals();
  }
});

it.each(['正常提交', '等待会话时离开'] as const)('无答案题%s只暂存仍有效的请求', async scenario => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const client = new BusinessWorkbenchApiClient();
  const digest = `sha256:${'a'.repeat(64)}`;
  const state: EvaluationDefinitionState = { dataset_ref: ref(3), dataset_role: 'internal_development',
    data_basis: 'synthetic', definition_digest: digest, predecessor_digest: null,
    current_definition_digest: null, current_draft_digest: digest,
    created_by: 'current-account', created_at: new Date().toISOString(), confirmed_by: null, confirmed_at: null,
    content_ready: true, sample_count: 1, sample_refs: [ref(4)], source_version_refs: [ref(2), ref(5)], next_after_ref: null };
  vi.spyOn(client, 'evaluationDefinitions').mockResolvedValue({ items: [{ dataset_ref: ref(3),
    definition_digest: null, draft_digest: digest, sample_count: 0, draft_sample_count: 1,
    available: false, source_version_ref: ref(2) }], next_after_ref: null });
  vi.spyOn(client, 'evaluationDefinition').mockResolvedValue(state);
  mockReviewedRelatedAtom(client, digest);
  const session: Awaited<ReturnType<typeof client.session>> = { account_ref: 'current-account', capabilities: ['view', 'import', 'build', 'review_evaluation', 'confirm_use', 'configure_space_use', 'activate', 'recycle_restore', 'permanent_delete', 'share_source'], authorization_revision: 1, organization_context_ref: 'org_fixture', department_ref: 'department_fixture', role: 'platform_admin', username: 'current-account', csrf_header: 'X-CSRF', csrf_token: 'token',
    expires_at: 100, idle_expires_at: 100 };
  let finishSession!: () => void;
  vi.spyOn(client, 'session').mockImplementation(() => scenario === '等待会话时离开'
    ? new Promise(resolve => { finishSession = () => resolve(session); }) : Promise.resolve(session));
  const add = vi.spyOn(client, 'addDevelopmentRefusalSample').mockResolvedValue({ ...state,
    definition_digest: `sha256:${'b'.repeat(64)}`, current_draft_digest: `sha256:${'b'.repeat(64)}` });
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  try {
    await act(async () => root.render(<EvaluationDefinitions canGovern client={client} spaceRef={ref(1)} sourceRef={ref(2)}
      targetVersion={null} accessRevision="3" disabled={false} refreshKey="" onSubmit={vi.fn()} />));
    await act(async () => host.querySelector<HTMLButtonElement>('button[aria-expanded]')!.click());
    await act(async () => [...host.querySelectorAll<HTMLButtonElement>('button')]
      .find(button => button.textContent === '核对当前草稿')!.click());
    const section = [...host.querySelectorAll('fieldset')]
      .find(item => item.textContent?.includes('加入需拒答或澄清的开发校准题'))!;
    await act(async () => {
      const area = section.querySelector('textarea')!;
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(area, '资料没有给出哪天校准？');
      area.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await act(async () => section.querySelector<HTMLInputElement>('input[type="checkbox"]')!.click());
    await act(async () => [...host.querySelectorAll<HTMLButtonElement>('button')]
      .find(button => button.textContent === '题目 1')!.click());
    expect(section.textContent).toContain('原文片段 1');
    await act(async () => section.querySelector<HTMLInputElement>('input[type="radio"]')!.click());
    await act(async () => [...section.querySelectorAll<HTMLButtonElement>('button')]
      .find(button => button.textContent === '加入草稿并核对')!.click());
    if (scenario === '等待会话时离开') {
      await act(async () => root.render(null));
      await act(async () => finishSession());
      expect(add).not.toHaveBeenCalled();
      expect(sessionStorage.getItem(`lyraflock-workbench-refusal-sample:current-account:${ref(1)}:${ref(3)}`)).toBeNull();
      return;
    }
    expect(add).toHaveBeenCalledOnce();
    expect(add.mock.calls[0][2]).toMatchObject({ definition_digest: digest, case_kind: 'no_answer',
      source_version_refs: [ref(2)], retrieval_evidence_atom_refs: [ref(7)] });
    expect(Object.keys(add.mock.calls[0][2]).sort()).toEqual([
      'case_kind', 'definition_digest', 'query_text', 'retrieval_evidence_atom_refs', 'sample_ref', 'source_version_refs']);
  } finally {
    await act(async () => root.unmount()); host.remove(); sessionStorage.clear(); vi.restoreAllMocks(); vi.unstubAllGlobals();
  }
});

it('拒答样本响应未定且草稿头未写齐时跨页面按原引用续传', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const client = new BusinessWorkbenchApiClient();
  const firstDigest = `sha256:${'a'.repeat(64)}`;
  const nextDigest = `sha256:${'b'.repeat(64)}`;
  const initial: EvaluationDefinitionState = { dataset_ref: ref(3), dataset_role: 'internal_development',
    data_basis: 'synthetic', definition_digest: firstDigest, predecessor_digest: null,
    current_definition_digest: null, current_draft_digest: firstDigest,
    created_by: 'current-account', created_at: new Date().toISOString(), confirmed_by: null, confirmed_at: null,
    content_ready: true, sample_count: 1, sample_refs: [ref(4)], source_version_refs: [ref(2)], next_after_ref: null };
  let current = initial;
  vi.spyOn(client, 'evaluationDefinitions').mockResolvedValue({ items: [{ dataset_ref: ref(3),
    definition_digest: null, draft_digest: firstDigest, sample_count: 0, draft_sample_count: 1,
    available: false, source_version_ref: ref(2) }], next_after_ref: null });
  vi.spyOn(client, 'evaluationDefinition').mockImplementation(async () => current);
  mockReviewedRelatedAtom(client, firstDigest);
  const session = vi.spyOn(client, 'session').mockResolvedValue({ account_ref: 'current-account', capabilities: ['view', 'import', 'build', 'review_evaluation', 'confirm_use', 'configure_space_use', 'activate', 'recycle_restore', 'permanent_delete', 'share_source'], authorization_revision: 1, organization_context_ref: 'org_fixture', department_ref: 'department_fixture', role: 'platform_admin' as const, username: 'current-account', csrf_header: 'X-CSRF', csrf_token: 'token',
    expires_at: 100, idle_expires_at: 100 });
  const add = vi.spyOn(client, 'addDevelopmentRefusalSample').mockImplementationOnce(async (_space, _dataset, body) => {
    current = { ...initial, definition_digest: nextDigest, current_draft_digest: nextDigest,
      predecessor_digest: firstDigest, content_ready: false, sample_refs: [ref(4), body.sample_ref], sample_count: 2 };
    throw new Error('连接中断');
  }).mockImplementation(async (_space, _dataset, body) => {
    current = { ...current, content_ready: true, sample_refs: [ref(4), body.sample_ref] };
    return current;
  });
  const host = document.createElement('div'); document.body.append(host); let root = createRoot(host);
  const render = async () => act(async () => root.render(<EvaluationDefinitions canGovern client={client} spaceRef={ref(1)}
    sourceRef={ref(2)} targetVersion={null} accessRevision="3" disabled={false} refreshKey="" onSubmit={vi.fn()} />));
  const click = async (label: string) => act(async () => {
    const button = [...host.querySelectorAll<HTMLButtonElement>('button')].find(item => item.textContent === label);
    if (!button) throw new Error(`缺少操作：${label}`);
    button.click();
  });
  try {
    await render(); await click('题集与参考标准'); expect(host.textContent).toContain('已确认 0 题 · 待确认草稿 1 题'); await click('核对当前草稿');
    const section = [...host.querySelectorAll('fieldset')]
      .find(item => item.textContent?.includes('加入需拒答或澄清的开发校准题'))!;
    await act(async () => {
      const area = section.querySelector('textarea')!;
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(area, '资料未说明哪天校准？');
      area.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await act(async () => section.querySelector<HTMLInputElement>('input[type="checkbox"]')!.click());
    await click('题目 1');
    await act(async () => section.querySelector<HTMLInputElement>('input[type="radio"]')!.click());
    await click('加入草稿并核对');
    expect(add).toHaveBeenCalledTimes(1);
    const firstBody = add.mock.calls[0][2];
    const key = `lyraflock-workbench-refusal-sample:current-account:${ref(1)}:${ref(3)}`;
    expect(JSON.parse(sessionStorage.getItem(key)!).body).toEqual(firstBody);
    expect(host.textContent).toContain(firstBody.sample_ref);
    await act(async () => root.unmount()); root = createRoot(host);
    vi.spyOn(client, 'sessionIdentity', 'get').mockReturnValue({ ...currentSession, account_ref: 'another-account' });
    session.mockResolvedValue({ account_ref: 'another-account', capabilities: ['view', 'import', 'build', 'review_evaluation', 'confirm_use', 'configure_space_use', 'activate', 'recycle_restore', 'permanent_delete', 'share_source'], authorization_revision: 1, organization_context_ref: 'org_fixture', department_ref: 'department_fixture', role: 'platform_admin' as const, username: 'another-account', csrf_header: 'X-CSRF', csrf_token: 'token',
      expires_at: 100, idle_expires_at: 100 });
    await render(); await click('题集与参考标准'); expect(host.textContent).toContain('已确认 0 题 · 待确认草稿 1 题'); await click('核对当前草稿');
    expect(host.textContent).not.toContain(firstBody.sample_ref);
    expect(host.textContent).not.toContain('原拒答样本提交结果待核对');
    expect(sessionStorage.getItem(key)).not.toBeNull();
    expect([...host.querySelectorAll('fieldset')]
      .find(item => item.textContent?.includes('加入需拒答或澄清的开发校准题'))?.disabled).toBe(true);
    await act(async () => root.unmount()); root = createRoot(host);
    vi.spyOn(client, 'sessionIdentity', 'get').mockReturnValue(currentSession);
    session.mockResolvedValue({ account_ref: 'current-account', capabilities: ['view', 'import', 'build', 'review_evaluation', 'confirm_use', 'configure_space_use', 'activate', 'recycle_restore', 'permanent_delete', 'share_source'], authorization_revision: 1, organization_context_ref: 'org_fixture', department_ref: 'department_fixture', role: 'platform_admin' as const, username: 'current-account', csrf_header: 'X-CSRF', csrf_token: 'token',
      expires_at: 100, idle_expires_at: 100 });
    await render(); await click('题集与参考标准'); expect(host.textContent).toContain('已确认 0 题 · 待确认草稿 1 题'); await click('核对当前草稿');
    expect(host.textContent).toContain(firstBody.sample_ref);
    expect([...host.querySelectorAll<HTMLButtonElement>('button')]
      .find(item => item.textContent === '续传原拒答样本')!.disabled).toBe(true);
    await click('核对原拒答样本');
    await click('续传原拒答样本');
    expect(add).toHaveBeenCalledTimes(2);
    expect(add.mock.calls[1][2]).toEqual(firstBody);
    expect(sessionStorage.getItem(key)).toBeNull();
    expect(host.textContent).toContain('原样本已完整保存');
  } finally {
    await act(async () => root.unmount()); host.remove(); sessionStorage.clear(); vi.restoreAllMocks(); vi.unstubAllGlobals();
  }
});

it.each(['第二页已保存', '其他修订替代'] as const)('拒答样本恢复：%s只按完整题集事实处理原请求', async scenario => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.stubGlobal('BroadcastChannel', class { onmessage = null; close() {} });
  const client = new BusinessWorkbenchApiClient();
  const originalDigest = `sha256:${'a'.repeat(64)}`, digest = `sha256:${'b'.repeat(64)}`;
  const key = `lyraflock-workbench-refusal-sample:current-account:${ref(1)}:${ref(3)}`;
  const sample = ref(500), firstPage = Array.from({ length: 50 }, (_, index) => ref(400 + index));
  sessionStorage.setItem(key, JSON.stringify({ account: 'current-account', space_ref: ref(1), dataset_ref: ref(3),
    body: { definition_digest: originalDigest, sample_ref: sample, case_kind: 'no_answer', query_text: '何时校准？',
      source_version_refs: [ref(2)], retrieval_evidence_atom_refs: [ref(7)] } }));
  const current: EvaluationDefinitionState = { dataset_ref: ref(3), dataset_role: 'internal_development',
    data_basis: 'real', definition_digest: digest,
    predecessor_digest: scenario === '第二页已保存' ? originalDigest : `sha256:${'c'.repeat(64)}`,
    current_definition_digest: null, current_draft_digest: digest,
    created_by: 'current-account', created_at: new Date().toISOString(), confirmed_by: null, confirmed_at: null,
    content_ready: true, sample_count: 51, sample_refs: firstPage, source_version_refs: [ref(2)],
    next_after_ref: firstPage.at(-1)! };
  vi.spyOn(client, 'evaluationDefinitions').mockResolvedValue({ items: [{ dataset_ref: ref(3),
    definition_digest: null, draft_digest: digest, sample_count: 0, draft_sample_count: 51,
    available: false, source_version_ref: ref(2) }], next_after_ref: null });
  const read = vi.spyOn(client, 'evaluationDefinition').mockImplementation(async (_space, _dataset, revision, after) => {
    if (revision === digest && after === firstPage.at(-1)) return { ...current,
      sample_refs: [scenario === '第二页已保存' ? sample : ref(501)], next_after_ref: null };
    return current;
  });
  const add = vi.spyOn(client, 'addDevelopmentRefusalSample');
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  const click = async (label: string) => act(async () => [...host.querySelectorAll<HTMLButtonElement>('button')]
    .find(button => button.textContent === label)!.click());
  try {
    await act(async () => root.render(<EvaluationDefinitions canGovern client={client} spaceRef={ref(1)} sourceRef={ref(2)}
      targetVersion={null} accessRevision="3" disabled={false} refreshKey="" onSubmit={vi.fn()} />));
    await click('题集与参考标准'); expect(host.textContent).toContain('已确认 0 题 · 待确认草稿 51 题'); await click('核对当前草稿');
    const before = read.mock.calls.length;
    await click('核对原拒答样本');
    expect(read.mock.calls.slice(before)).toEqual([[ref(1), ref(3)], [ref(1), ref(3), digest, firstPage.at(-1)]]);
    expect(add).not.toHaveBeenCalled();
    if (scenario === '第二页已保存') {
      expect(sessionStorage.getItem(key)).toBeNull();
      expect(host.textContent).toContain('原样本已完整保存');
    } else {
      expect(sessionStorage.getItem(key)).not.toBeNull();
      expect(host.textContent).toContain('当前修订不支持续传原请求');
      const resend = [...host.querySelectorAll<HTMLButtonElement>('button')]
        .find(button => button.textContent === '续传原拒答样本')!;
      expect(resend.disabled).toBe(true);
      expect([...host.querySelectorAll<HTMLButtonElement>('button')]
        .find(button => button.textContent === '题目 1')!.disabled).toBe(false);
    }
  } finally {
    await act(async () => root.unmount()); host.remove(); sessionStorage.clear(); vi.restoreAllMocks(); vi.unstubAllGlobals();
  }
});

it('批量移出低质量开发题后以当前草稿对账，响应未知时不自动重发', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const client = new BusinessWorkbenchApiClient();
  const oldDigest = `sha256:${'a'.repeat(64)}`;
  const newDigest = `sha256:${'b'.repeat(64)}`;
  const initial: EvaluationDefinitionState = { dataset_ref: ref(3), dataset_role: 'internal_development',
    data_basis: 'real', definition_digest: oldDigest, predecessor_digest: null,
    current_definition_digest: null, current_draft_digest: oldDigest,
    created_by: 'current-account', created_at: new Date().toISOString(), confirmed_by: null, confirmed_at: null,
    content_ready: true, sample_count: 3, sample_refs: [ref(4), ref(5), ref(6)],
    source_version_refs: [ref(2)], next_after_ref: null };
  const revised: EvaluationDefinitionState = { ...initial, definition_digest: newDigest,
    predecessor_digest: oldDigest, current_draft_digest: newDigest, sample_count: 1,
    sample_refs: [ref(6)] };
  let current = initial;
  vi.spyOn(client, 'evaluationDefinitions').mockResolvedValue({ items: [{ dataset_ref: ref(3),
    definition_digest: null, draft_digest: oldDigest, sample_count: 0, draft_sample_count: 3,
    available: false, source_version_ref: ref(2) }], next_after_ref: null });
  vi.spyOn(client, 'evaluationDefinition').mockImplementation(async () => current);
  vi.spyOn(client, 'session').mockResolvedValue({ account_ref: 'current-account', capabilities: ['view', 'import', 'build', 'review_evaluation', 'confirm_use', 'configure_space_use', 'activate', 'recycle_restore', 'permanent_delete', 'share_source'], authorization_revision: 1, organization_context_ref: 'org_fixture', department_ref: 'department_fixture', role: 'platform_admin' as const, username: 'current-account', csrf_header: 'X-CSRF',
    csrf_token: 'token', expires_at: 100, idle_expires_at: 100 });
  const exclude = vi.spyOn(client, 'excludeEvaluationSamples').mockImplementationOnce(async () => {
    current = revised;
    throw new Error('连接中断');
  });
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  const click = async (label: string) => act(async () => {
    const button = [...host.querySelectorAll<HTMLButtonElement>('button')].find(item => item.textContent === label);
    if (!button) throw new Error(`缺少操作：${label}`);
    button.click();
  });
  try {
    await act(async () => root.render(<EvaluationDefinitions canGovern client={client} spaceRef={ref(1)} sourceRef={ref(2)}
      targetVersion={null} accessRevision="3" disabled={false} refreshKey="" onSubmit={vi.fn()} />));
    await click('题集与参考标准'); expect(host.textContent).toContain('已确认 0 题 · 待确认草稿 3 题'); await click('核对当前草稿');
    const fieldset = [...host.querySelectorAll('fieldset')]
      .find(item => item.textContent?.includes('从当前开发草稿移出不合适的题目'))!;
    const choices = [...fieldset.querySelectorAll<HTMLInputElement>('input[type="checkbox"]')];
    await act(async () => { choices[0].click(); choices[1].click(); });
    await click('移出所选题目并保存新草稿');
    expect(exclude).toHaveBeenCalledOnce();
    expect(exclude.mock.calls[0][2]).toEqual({ definition_digest: oldDigest, sample_refs: [ref(4), ref(5)] });
    expect(host.textContent).toContain('先刷新草稿并核对原题目移出请求');
    expect(sessionStorage.getItem(`lyraflock-workbench-sample-exclusion:current-account:${ref(1)}:${ref(3)}`)).not.toBeNull();
    await click('核对原题目移出请求');
    expect(exclude).toHaveBeenCalledTimes(1);
    expect(host.textContent).toContain('所选题目已移出当前草稿');
    expect(sessionStorage.getItem(`lyraflock-workbench-sample-exclusion:current-account:${ref(1)}:${ref(3)}`)).toBeNull();
    const remaining = [...host.querySelectorAll('fieldset')]
      .find(item => item.textContent?.includes('从当前开发草稿移出不合适的题目'))!;
    await act(async () => remaining.querySelector<HTMLInputElement>('input[type="checkbox"]')!.click());
    expect([...remaining.querySelectorAll<HTMLButtonElement>('button')]
      .find(item => item.textContent === '移出所选题目并保存新草稿')!.disabled).toBe(true);
  } finally {
    await act(async () => root.unmount()); host.remove(); sessionStorage.clear(); vi.restoreAllMocks(); vi.unstubAllGlobals();
  }
});

it('多页草稿的另一后继移出不同题目时保留原请求待对账状态', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const client = new BusinessWorkbenchApiClient();
  const oldDigest = `sha256:${'c'.repeat(64)}`;
  const newDigest = `sha256:${'d'.repeat(64)}`;
  const allRefs = Array.from({ length: 52 }, (_, index) => ref(index + 4));
  const firstPage = allRefs.slice(0, 50);
  const competing: EvaluationDefinitionState = { dataset_ref: ref(3), dataset_role: 'internal_development',
    data_basis: 'real', definition_digest: newDigest, predecessor_digest: oldDigest,
    current_definition_digest: null, current_draft_digest: newDigest,
    created_by: 'current-account', created_at: new Date().toISOString(), confirmed_by: null, confirmed_at: null,
    content_ready: true, sample_count: 51, sample_refs: firstPage,
    source_version_refs: [ref(2)], next_after_ref: firstPage.at(-1)! };
  sessionStorage.setItem(`lyraflock-workbench-sample-exclusion:current-account:${ref(1)}:${ref(3)}`, JSON.stringify({
    account: 'current-account', space_ref: ref(1), dataset_ref: ref(3),
    original_sample_count: 52, original_sample_refs: allRefs,
    body: { definition_digest: oldDigest, sample_refs: [allRefs[50]] },
  }));
  vi.spyOn(client, 'evaluationDefinitions').mockResolvedValue({ items: [{ dataset_ref: ref(3),
    definition_digest: null, draft_digest: newDigest, sample_count: 0, draft_sample_count: 51,
    available: false, source_version_ref: ref(2) }], next_after_ref: null });
  vi.spyOn(client, 'evaluationDefinition').mockImplementation(async (_space, _dataset, digest, after) => {
    if (digest === newDigest && after === firstPage.at(-1)) {
      return { ...competing, sample_refs: [allRefs[50]], next_after_ref: null };
    }
    return competing;
  });
  vi.spyOn(client, 'session').mockResolvedValue({ account_ref: 'current-account', capabilities: ['view', 'import', 'build', 'review_evaluation', 'confirm_use', 'configure_space_use', 'activate', 'recycle_restore', 'permanent_delete', 'share_source'], authorization_revision: 1, organization_context_ref: 'org_fixture', department_ref: 'department_fixture', role: 'platform_admin' as const, username: 'current-account', csrf_header: 'X-CSRF',
    csrf_token: 'token', expires_at: 100, idle_expires_at: 100 });
  const exclude = vi.spyOn(client, 'excludeEvaluationSamples');
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  const click = async (label: string) => act(async () => {
    const button = [...host.querySelectorAll<HTMLButtonElement>('button')].find(item => item.textContent === label);
    if (!button) throw new Error(`缺少操作：${label}`);
    button.click();
  });
  try {
    await act(async () => root.render(<EvaluationDefinitions canGovern client={client} spaceRef={ref(1)} sourceRef={ref(2)}
      targetVersion={null} accessRevision="3" disabled={false} refreshKey="" onSubmit={vi.fn()} />));
    await click('题集与参考标准'); expect(host.textContent).toContain('已确认 0 题 · 待确认草稿 51 题'); await click('核对当前草稿');
    await click('核对原题目移出请求');
    expect(host.textContent).toContain('草稿已有其他修订');
    expect(host.textContent).not.toContain('所选题目已移出当前草稿');
    expect(sessionStorage.getItem(`lyraflock-workbench-sample-exclusion:current-account:${ref(1)}:${ref(3)}`)).not.toBeNull();
    expect(exclude).not.toHaveBeenCalled();
  } finally {
    await act(async () => root.unmount()); host.remove(); sessionStorage.clear(); vi.restoreAllMocks(); vi.unstubAllGlobals();
  }
});

it.each(['保持当前页', '折叠重开', '重挂载'] as const)('%s后，首次明确未写入解除原请求锁定', async scenario => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const client = new BusinessWorkbenchApiClient();
  vi.spyOn(client, 'catalog').mockResolvedValue(sources());
  vi.spyOn(client, 'evaluationDefinitions').mockResolvedValue({ items: [], next_after_ref: null });
  vi.spyOn(client, 'session').mockResolvedValue({ account_ref: 'current-account', capabilities: ['view'],
    authorization_revision: 1, organization_context_ref: 'org_fixture', department_ref: 'department_fixture',
    role: 'platform_admin', username: 'current-account', csrf_header: 'X-CSRF', csrf_token: 'token',
    expires_at: 100, idle_expires_at: 100 });
  let reject!: (reason: unknown) => void;
  const create = vi.spyOn(client, 'createInternalDevelopmentDraft')
    .mockImplementation(() => new Promise((_resolve, fail) => { reject = fail; }));
  const detail = vi.spyOn(client, 'evaluationDefinition');
  const host = document.createElement('div'); document.body.append(host); let root = createRoot(host);
  const render = () => act(async () => root.render(<EvaluationDefinitions canGovern client={client} spaceRef={ref(1)} sourceRef={ref(5)}
    targetVersion={null} accessRevision="3" disabled={false} refreshKey="" onSubmit={vi.fn()} />));
  const button = (label: string) => [...host.querySelectorAll<HTMLButtonElement>('button')]
    .find(item => item.textContent === label)!;
  try {
    await render();
    await act(async () => button('题集与参考标准').click());
    await act(async () => host.querySelector<HTMLInputElement>('input[type="checkbox"]')!.click());
    await act(async () => button('新建校准集（当前文件）').click());
    expect(host.textContent).toContain('正在保存开发校准草稿');
    expect(host.textContent).not.toContain('提交结果待核对');
    if (scenario === '折叠重开') await act(async () => button('收起题集与标准').click());
    if (scenario === '重挂载') { await act(async () => root.unmount()); root = createRoot(host); await render(); }
    if (scenario !== '保持当前页') {
      await act(async () => button('题集与参考标准').click());
      expect(button('新建校准集（当前文件）').disabled).toBe(true);
    }
    await act(async () => reject(new BusinessWorkbenchApiError('未找到可用于拟题的正文',
      'evaluation_preparation_no_candidate', '', 422, {}, 'not_written')));
    expect(host.textContent).toContain(scenario === '保持当前页' ? '未找到可用于拟题的正文' : '已明确未写入');
    expect(host.textContent).not.toContain('核对原开发校准草稿');
    expect(button('新建校准集（当前文件）').disabled).toBe(false);
    if (scenario === '保持当前页') expect(host.querySelector<HTMLInputElement>('input[type="checkbox"]')!.checked).toBe(true);
    expect(sessionStorage.length).toBe(0);
    expect(create).toHaveBeenCalledTimes(1); expect(detail).not.toHaveBeenCalled();
  } finally {
    await act(async () => root.unmount()); host.remove(); sessionStorage.clear(); vi.restoreAllMocks(); vi.unstubAllGlobals();
  }
});

it.each(['保持当前页', '折叠重开', '切换目标构建'] as const)('%s后，草稿成功只刷新一次目录且不恢复过期选择', async scenario => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.stubGlobal('BroadcastChannel', class { onmessage = null; close() {} });
  const client = new BusinessWorkbenchApiClient(), digest = `sha256:${'a'.repeat(64)}`;
  vi.spyOn(client, 'catalog').mockResolvedValue(sources());
  let saved = false, state!: EvaluationDefinitionState;
  const catalog = vi.spyOn(client, 'evaluationDefinitions').mockImplementation(async () => ({
    items: saved ? [{ dataset_ref: state.dataset_ref, dataset_role: 'internal_development',
      definition_digest: null, draft_digest: digest, sample_count: 0, draft_sample_count: 1,
      available: false, source_version_ref: null, draft_source_version_refs: [ref(2)], draft_content_ready: true }] : [],
    next_after_ref: null,
  }));
  vi.spyOn(client, 'session').mockResolvedValue(currentSession);
  let finish!: () => void;
  const create = vi.spyOn(client, 'createInternalDevelopmentDraft').mockImplementation((_space, body) => {
    state = { dataset_ref: body.dataset_ref, dataset_role: 'internal_development', data_basis: body.data_basis,
      definition_digest: digest, predecessor_digest: null, current_definition_digest: null, current_draft_digest: digest,
      created_by: 'current-account', created_at: new Date().toISOString(), confirmed_by: null, confirmed_at: null,
      content_ready: true, sample_count: 1, sample_refs: [ref(4)],
      source_version_refs: body.source_version_refs, next_after_ref: null };
    return new Promise(resolve => { finish = () => { saved = true; resolve(state); }; });
  });
  const detail = vi.spyOn(client, 'evaluationDefinition').mockImplementation(async () => state);
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  let target = versionFixture({ knowledge_version_ref: ref(8), source_version_ref: ref(2), source_count: 1 });
  const render = () => act(async () => root.render(<EvaluationDefinitions canGovern client={client} spaceRef={ref(1)} sourceRef={ref(5)}
    targetVersion={target} accessRevision="3" disabled={false} refreshKey="" onSubmit={vi.fn()} />));
  const button = (label: string) => [...host.querySelectorAll<HTMLButtonElement>('button')]
    .find(item => item.textContent === label)!;
  const click = async (label: string) => act(async () => button(label).click());
  try {
    await render(); await click('新建校准集（当前文件）');
    if (scenario === '折叠重开') { await click('收起题集与标准'); await click('题集与参考标准'); }
    if (scenario === '切换目标构建') { target = { ...target, knowledge_version_ref: ref(9) }; await render(); }
    if (scenario !== '保持当前页') expect(host.textContent).toContain('提交结果待核对');
    catalog.mockClear();
    await act(async () => finish());
    expect(sessionStorage.length).toBe(0);
    expect(host.textContent).not.toContain('提交结果待核对');
    expect(button('新建校准集（当前文件）').disabled).toBe(false);
    expect(catalog).toHaveBeenCalledExactlyOnceWith(ref(1), ref(5), undefined);
    expect(host.textContent).toContain('已确认 0 题 · 待确认草稿 1 题');
    if (scenario === '保持当前页') expect(host.textContent).toContain('核对评测标准');
    else expect(detail).not.toHaveBeenCalled();
    expect(create).toHaveBeenCalledTimes(1);
  } finally {
    await act(async () => root.unmount()); host.remove(); sessionStorage.clear(); vi.restoreAllMocks(); vi.unstubAllGlobals();
  }
});

it.each(['未登记', '内容未写齐', '响应未齐'] as const)('开发草稿%s后跨页面恢复原四字段并续传', async scenario => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const client = new BusinessWorkbenchApiClient();
  vi.spyOn(client, 'catalog').mockResolvedValue(sources());
  vi.spyOn(client, 'evaluationDefinitions').mockResolvedValue({ items: [], next_after_ref: null });
  vi.spyOn(client, 'session').mockResolvedValue({ account_ref: 'current-account', capabilities: ['view', 'import', 'build', 'review_evaluation', 'confirm_use', 'configure_space_use', 'activate', 'recycle_restore', 'permanent_delete', 'share_source'], authorization_revision: 1, organization_context_ref: 'org_fixture', department_ref: 'department_fixture', role: 'platform_admin' as const, username: 'current-account', csrf_header: 'X-CSRF', csrf_token: 'token',
    expires_at: 100, idle_expires_at: 100 });
  const state: EvaluationDefinitionState = { dataset_ref: ref(3), dataset_role: 'internal_development',
    data_basis: 'synthetic', definition_digest: `sha256:${'a'.repeat(64)}`, predecessor_digest: null,
    current_definition_digest: null, current_draft_digest: `sha256:${'a'.repeat(64)}`,
    created_by: 'current-account', created_at: new Date().toISOString(), confirmed_by: null, confirmed_at: null,
    content_ready: true, sample_count: 1, sample_refs: [ref(4)], source_version_refs: [ref(2)], next_after_ref: null };
  const create = vi.spyOn(client, 'createInternalDevelopmentDraft')
    .mockImplementationOnce(async (_space, body) => {
      if (scenario === '响应未齐') return { ...state, dataset_ref: body.dataset_ref, content_ready: false };
      throw scenario === '未登记' ? new Error('连接中断')
        : new BusinessWorkbenchApiError('草稿暂存冲突', 'evaluation_definition_revision_conflict', '', 409);
    })
    .mockImplementation(async (_space, body) => ({ ...state, dataset_ref: body.dataset_ref }));
  const detail = vi.spyOn(client, 'evaluationDefinition').mockImplementationOnce(async (_space, datasetRef) => {
    if (scenario === '未登记') throw new BusinessWorkbenchApiError('草稿未找到', 'evaluation_definition_missing', '', 404);
    return { ...state, dataset_ref: datasetRef, content_ready: false };
  }).mockImplementation(async (_space, datasetRef) => ({ ...state, dataset_ref: datasetRef }));
  const host = document.createElement('div'); document.body.append(host); let root = createRoot(host);
  const render = async () => act(async () => root.render(<EvaluationDefinitions canGovern client={client} spaceRef={ref(1)}
    sourceRef={ref(5)} targetVersion={null} accessRevision="3" disabled={false} refreshKey=""
    onSubmit={vi.fn()} />));
  const click = async (label: string) => act(async () => {
    const button = [...host.querySelectorAll<HTMLButtonElement>('button')].find(item => item.textContent === label);
    if (!button) throw new Error(`缺少操作：${label}`);
    button.click();
  });
  try {
    await render(); await click('题集与参考标准');
    await act(async () => host.querySelector<HTMLInputElement>('input[type="checkbox"]')!.click());
    await click('新建校准集（当前文件）');
    const first = create.mock.calls[0][1];
    expect(first).toMatchObject({ source_version_refs: [ref(2)], data_basis: 'synthetic' });
    expect(host.textContent).toContain(first.request_ref);
    expect(host.textContent).toContain(first.dataset_ref);
    expect([...host.querySelectorAll<HTMLButtonElement>('button')]
      .find(button => button.textContent === '新建校准集（当前文件）')!.disabled).toBe(true);
    expect(JSON.parse(sessionStorage.getItem(`lyraflock-workbench-development-draft:current-account:${ref(1)}:${ref(5)}`)!).body).toEqual(first);
    await act(async () => root.unmount()); root = createRoot(host);
    await render(); await click('题集与参考标准');
    expect(host.textContent).toContain(first.request_ref);
    expect([...host.querySelectorAll<HTMLButtonElement>('button')]
      .find(button => button.textContent === '新建校准集（当前文件）')!.disabled).toBe(true);
    await click('核对原开发校准草稿');
    expect(detail.mock.calls[0][1]).toBe(first.dataset_ref);
    expect(create).toHaveBeenCalledTimes(1);
    await click('重传原开发校准请求');
    expect(create).toHaveBeenCalledTimes(2);
    expect(create.mock.calls[1][1]).toEqual(first);
    expect(sessionStorage.length).toBe(0);
    expect(host.textContent).toContain('原开发校准草稿已保存');
  } finally {
    await act(async () => root.unmount()); host.remove(); sessionStorage.clear(); vi.restoreAllMocks(); vi.unstubAllGlobals();
  }
});

it.each([
  { action: '创建', change: '目标', receipt: '成功' }, { action: '创建', change: '权限版本', receipt: '成功' },
  { action: '创建', change: '重挂载', receipt: '成功' }, { action: '重传', change: '目标', receipt: '成功' },
  { action: '重传', change: '权限版本', receipt: '成功' }, { action: '重传', change: '重挂载', receipt: '成功' },
  { action: '创建', change: '重挂载', receipt: '未写入' },
] as const)('$action 草稿后$change，旧 $receipt 回执只影响对应的恢复身份', async scenario => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.stubGlobal('BroadcastChannel', class { onmessage = null; close() {} });
  const client = new BusinessWorkbenchApiClient(), digest = `sha256:${'a'.repeat(64)}`;
  const key = `lyraflock-workbench-development-draft:current-account:${ref(1)}:${ref(5)}`;
  const state: EvaluationDefinitionState = { dataset_ref: ref(3), dataset_role: 'internal_development',
    data_basis: 'real', definition_digest: digest, predecessor_digest: null,
    current_definition_digest: null, current_draft_digest: digest,
    created_by: 'current-account', created_at: new Date().toISOString(), confirmed_by: null, confirmed_at: null,
    content_ready: true, sample_count: 1, sample_refs: [ref(4)], source_version_refs: [ref(2)], next_after_ref: null };
  vi.spyOn(client, 'catalog').mockResolvedValue(sources());
  vi.spyOn(client, 'evaluationDefinitions').mockResolvedValue({ items: [], next_after_ref: null });
  const detail = vi.spyOn(client, 'evaluationDefinition')
    .mockImplementation(async (_space, datasetRef) => ({ ...state, dataset_ref: datasetRef }));
  vi.spyOn(client, 'session').mockResolvedValue({ account_ref: 'current-account', capabilities: ['view'],
    authorization_revision: 1, organization_context_ref: 'org_fixture', department_ref: 'department_fixture',
    role: 'platform_admin', username: 'current-account', csrf_header: 'X-CSRF', csrf_token: 'token',
    expires_at: 100, idle_expires_at: 100 });
  const replies: { resolve: () => void; reject: (reason: unknown) => void }[] = [];
  const create = vi.spyOn(client, 'createInternalDevelopmentDraft').mockImplementation((_space, body) =>
    new Promise((resolve, reject) => { replies.push({ resolve: () => resolve({ ...state, dataset_ref: body.dataset_ref,
      data_basis: body.data_basis }), reject }); }));
  if (scenario.action === '重传') create.mockRejectedValueOnce(new Error('原请求回执未知'));
  let target = versionFixture({ knowledge_version_ref: ref(10), source_version_ref: ref(2), source_count: 1 });
  let accessRevision = '3';
  const host = document.createElement('div'); document.body.append(host); let root = createRoot(host);
  const render = async () => act(async () => root.render(<EvaluationDefinitions canGovern client={client} spaceRef={ref(1)}
    sourceRef={ref(5)} targetVersion={target} accessRevision={accessRevision} disabled={false} refreshKey=""
    onSubmit={vi.fn()} />));
  const button = (label: string) => [...host.querySelectorAll<HTMLButtonElement>('button')]
    .find(item => item.textContent === label)!;
  const click = async (label: string) => act(async () => button(label).click());
  const remount = async () => { await act(async () => root.unmount()); root = createRoot(host); await render(); };
  try {
    await render(); await click('新建校准集（当前文件）');
    const first = create.mock.calls[0][1];
    if (scenario.action === '重传') {
      detail.mockResolvedValueOnce({ ...state, dataset_ref: first.dataset_ref, content_ready: false });
      await click('核对原开发校准草稿'); await click('重传原开发校准请求');
      expect(create.mock.calls[1][1]).toEqual(first);
    }
    if (scenario.change === '目标') target = { ...target, knowledge_version_ref: ref(11) };
    if (scenario.change === '权限版本') accessRevision = '4';
    if (scenario.change === '重挂载') await remount(); else await render();
    expect(button('核对原开发校准草稿').disabled).toBe(false);
    if (scenario.receipt === '未写入') {
      detail.mockRejectedValueOnce(new BusinessWorkbenchApiError('尚未查到草稿', 'evaluation_definition_missing', '', 404));
      await click('核对原开发校准草稿'); await click('重传原开发校准请求');
      expect(create.mock.calls[1][1]).toEqual(first);
      const saved = sessionStorage.getItem(key);
      await act(async () => replies[0].reject(new BusinessWorkbenchApiError('没有可拟题的正文',
        'evaluation_preparation_no_candidate', '', 422, {}, 'not_written')));
      expect(sessionStorage.getItem(key)).toBe(saved);
      expect(host.textContent).toContain('正在保存开发校准草稿');
      await remount();
      expect(host.textContent).toContain(first.request_ref);
      expect(button('新建校准集（当前文件）').disabled).toBe(true);
      expect(create).toHaveBeenCalledTimes(2);
      await act(async () => replies[1].resolve());
      expect(sessionStorage.getItem(key)).toBeNull();
      return;
    }
    // A 已由服务端保存，独立回读先于原创建或重传响应确认结果。
    await click('核对原开发校准草稿');
    expect(sessionStorage.getItem(key)).toBeNull();
    await click('新建校准集（当前文件）');
    expect(create).toHaveBeenCalledTimes(scenario.action === '重传' ? 3 : 2);
    const second = create.mock.calls.at(-1)![1], savedSecond = sessionStorage.getItem(key);
    expect(second.request_ref).not.toBe(first.request_ref);
    expect(JSON.parse(savedSecond!).body).toEqual(second);
    await act(async () => replies[0].resolve());
    expect(sessionStorage.getItem(key)).toBe(savedSecond);
    expect(host.textContent).toContain('正在保存开发校准草稿');
    expect(host.textContent).not.toContain('提交结果待核对');
    // 页面重建仍能找回 B 的原请求；B 自己的成功回执才有权清理它。
    await remount();
    expect(host.textContent).toContain(second.request_ref);
    expect(button('新建校准集（当前文件）').disabled).toBe(true);
    await act(async () => replies[1].resolve());
    expect(sessionStorage.getItem(key)).toBeNull();
    expect(host.textContent).not.toContain('核对原开发校准草稿');
    expect(button('新建校准集（当前文件）').disabled).toBe(false);
    expect(create).toHaveBeenCalledTimes(scenario.action === '重传' ? 3 : 2);
  } finally {
    await act(async () => { replies.forEach(reply => reply.resolve()); root.unmount(); });
    host.remove(); sessionStorage.clear(); vi.restoreAllMocks(); vi.unstubAllGlobals();
  }
});

it('不同账户隔离草稿，同一账户权限修订后按新授权核对原请求', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const key = `lyraflock-workbench-development-draft:old-account:${ref(1)}:${ref(5)}`;
  sessionStorage.setItem(key, JSON.stringify({ account: 'old-account', space_ref: ref(1), source_ref: ref(5),
    body: { request_ref: ref(20), dataset_ref: ref(21), source_version_refs: [ref(2)], data_basis: 'synthetic' } }));
  const client = new BusinessWorkbenchApiClient();
  let identity = { ...currentSession, account_ref: 'new-account' }, generation = 1;
  vi.spyOn(client, 'sessionIdentity', 'get').mockImplementation(() => identity);
  vi.spyOn(client, 'sessionGeneration', 'get').mockImplementation(() => generation);
  const session = vi.spyOn(client, 'session').mockImplementation(async () => identity);
  const catalog = vi.spyOn(client, 'evaluationDefinitions').mockResolvedValue({ items: [], next_after_ref: null });
  const create = vi.spyOn(client, 'createInternalDevelopmentDraft');
  const read = vi.spyOn(client, 'evaluationDefinition').mockRejectedValue(
    new BusinessWorkbenchApiError('当前权限无法读取原草稿', 'PERMISSION_DENIED', '', 403));
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  const render = async () => act(async () => root.render(<EvaluationDefinitions canGovern client={client}
    spaceRef={ref(1)} sourceRef={ref(5)} targetVersion={null} accessRevision="3" disabled={false}
    refreshKey="" onSubmit={vi.fn()} />));
  const createButton = () => [...host.querySelectorAll<HTMLButtonElement>('button')]
    .find(item => item.textContent === '新建校准集（当前文件）')!;
  try {
    await render();
    await act(async () => host.querySelector<HTMLButtonElement>('button[aria-expanded]')!.click());
    expect(sessionStorage.getItem(key)).not.toBeNull();
    expect(host.textContent).not.toContain(ref(20));
    expect(createButton().disabled).toBe(false);
    expect(create).not.toHaveBeenCalled();
    const beforeSwitch = catalog.mock.calls.length;
    identity = { ...identity, account_ref: 'old-account' }; generation++;
    await render();
    expect(catalog).toHaveBeenCalledTimes(beforeSwitch + 1);
    expect(host.textContent).toContain(ref(20));
    expect(host.textContent).toContain(ref(21));
    expect(createButton().disabled).toBe(true);
    identity = { ...identity, authorization_revision: 2 }; generation++;
    await render();
    expect(catalog).toHaveBeenCalledTimes(beforeSwitch + 2);
    expect(host.textContent).toContain(ref(20));
    expect(createButton().disabled).toBe(true);
    expect(sessionStorage.getItem(key)).not.toBeNull();
    expect(create).not.toHaveBeenCalled(); expect(read).not.toHaveBeenCalled();
    await act(async () => [...host.querySelectorAll<HTMLButtonElement>('button')]
      .find(button => button.textContent === '核对原开发校准草稿')!.click());
    expect(session).toHaveBeenCalledTimes(1);
    expect(read).toHaveBeenCalledExactlyOnceWith(ref(1), ref(21));
    expect(host.textContent).toContain('当前权限无法读取原草稿');
    expect(create).not.toHaveBeenCalled();
    expect(createButton().disabled).toBe(true);
  } finally {
    await act(async () => root.unmount()); host.remove(); sessionStorage.clear(); vi.restoreAllMocks(); vi.unstubAllGlobals();
  }
});

it.each([
  { kind: '已确认同源', role: 'version_evaluation', source: ref(8), confirmed: true, available: true, reason: null },
  { kind: '仅有草稿', role: 'version_evaluation', source: ref(8), confirmed: false, available: false, reason: '题集尚未确认' },
  { kind: '同源开发集', role: 'internal_development', source: ref(8), confirmed: true, available: true, reason: '开发校准集供校准探针使用' },
  { kind: '用途未知', role: null, source: ref(8), confirmed: true, available: true, reason: '题集用途尚未确定' },
  { kind: '来源未知', role: 'version_evaluation', source: null, confirmed: true, available: true, reason: '来源版本尚未确定' },
  { kind: '真实版本不同', role: 'version_evaluation', source: ref(9), confirmed: true, available: true, reason: '文件版本不同' },
  { kind: '来源不可用', role: 'version_evaluation', source: ref(8), confirmed: true, available: false, reason: '内容或来源当前不可用' },
  { kind: '构建已删除', role: 'version_evaluation', source: ref(8), confirmed: true, available: true, targetState: 'deleted', reason: '目标构建当前不可用于检查' },
] as const)('版本检查资格：$kind', async scenario => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const client = new BusinessWorkbenchApiClient(), digest = `sha256:${'a'.repeat(64)}`;
  vi.spyOn(client, 'evaluationDefinitions').mockResolvedValue({ items: [{ dataset_ref: ref(3),
    dataset_role: scenario.role, definition_digest: scenario.confirmed ? digest : null,
    draft_digest: `sha256:${'b'.repeat(64)}`, sample_count: scenario.confirmed ? 1 : 0, draft_sample_count: 2,
    available: scenario.available, source_version_ref: scenario.source,
    source_version_refs: scenario.source ? [scenario.source] : [], draft_source_version_refs: [ref(8)],
    draft_content_ready: true }], next_after_ref: null });
  const definition: EvaluationDefinitionState = { dataset_ref: ref(3), dataset_role: scenario.role ?? 'version_evaluation',
    data_basis: 'real', definition_digest: digest, predecessor_digest: null,
    current_definition_digest: scenario.confirmed ? digest : null, current_draft_digest: digest,
    created_by: 'account', created_at: new Date().toISOString(), confirmed_by: null, confirmed_at: null,
    content_ready: true, sample_count: 1, sample_refs: [], source_version_refs: [ref(8)], next_after_ref: null };
  const read = vi.spyOn(client, 'evaluationDefinition').mockResolvedValue(definition);
  const submit = vi.fn().mockResolvedValue(true);
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  const target = versionFixture({ knowledge_version_ref: ref(4), source_version_ref: ref(8),
    state: 'targetState' in scenario ? scenario.targetState : 'ready' });
  try {
    await act(async () => root.render(<EvaluationDefinitions canGovern client={client} spaceRef={ref(1)} sourceRef={ref(2)}
      targetVersion={target} accessRevision="3" disabled={false} refreshKey="" onSubmit={submit} />));
    await act(async () => host.querySelector<HTMLButtonElement>('button[aria-pressed]')!.click());
    const launch = [...host.querySelectorAll<HTMLButtonElement>('button')]
      .find(button => button.textContent === '按已确认标准运行')!;
    const options = launch.closest('details')!;
    expect(options.open).toBe(false);
    await act(async () => options.querySelector('summary')!.click());
    expect(options.open).toBe(true);
    expect(launch.disabled).toBe(scenario.reason !== null);
    if (scenario.reason) expect(host.textContent).toContain(scenario.reason);
    if (!scenario.confirmed) expect(host.textContent).not.toContain('文件版本不同');
    const readsBefore = read.mock.calls.length;
    await act(async () => launch.click());
    expect(read).toHaveBeenCalledTimes(readsBefore);
    expect(submit).toHaveBeenCalledTimes(scenario.reason ? 0 : 1);
    if (!scenario.reason) expect(submit.mock.calls[0][0]).toMatchObject({
      parameters: { space_ref: ref(1), version_ref: ref(4) },
      body: { evaluation_dataset_ref: ref(3), evaluation_definition_digest: digest,
        expected_access_revision: '3', expected_version_revision: target.revision } });
    if (!scenario.reason) expect(host.textContent).toContain('另有待确认草稿');
  } finally {
    await act(async () => root.unmount()); host.remove(); vi.restoreAllMocks(); vi.unstubAllGlobals();
  }
});

it('空间校准跨页选择资料，回执未知后从空间目录恢复原题集', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const client = new BusinessWorkbenchApiClient(), digest = `sha256:${'a'.repeat(64)}`;
  const prepare = vi.spyOn(client, 'catalog').mockResolvedValueOnce(sources([2, 3, 4], 5, true))
    .mockResolvedValueOnce(sources([5], 6));
  const catalog = vi.spyOn(client, 'evaluationDefinitions').mockResolvedValue({ items: [], next_after_ref: null });
  vi.spyOn(client, 'session').mockResolvedValue({ account_ref: 'current-account', capabilities: ['view'],
    authorization_revision: 1, organization_context_ref: 'org_fixture', department_ref: 'department_fixture',
    role: 'platform_admin', username: 'current-account', csrf_header: 'X-CSRF', csrf_token: 'token',
    expires_at: 100, idle_expires_at: 100 });
  const state: EvaluationDefinitionState = { dataset_ref: ref(3), dataset_role: 'internal_development', data_basis: 'real',
    definition_digest: digest, predecessor_digest: null, current_definition_digest: null, current_draft_digest: digest,
    created_by: 'current-account', created_at: new Date().toISOString(), confirmed_by: null, confirmed_at: null,
    content_ready: true, sample_count: 2, sample_refs: [], source_version_refs: [ref(2), ref(5)], next_after_ref: null };
  const create = vi.spyOn(client, 'createInternalDevelopmentDraft')
    .mockRejectedValue(new Error('响应丢失'));
  const read = vi.spyOn(client, 'evaluationDefinition')
    .mockImplementation(async (_space, datasetRef) => ({ ...state, dataset_ref: datasetRef }));
  const host = document.createElement('div'); document.body.append(host); let root = createRoot(host);
  const render = () => act(async () => root.render(<EvaluationDefinitions canGovern client={client} spaceRef={ref(1)} sourceRef={ref(7)}
    targetVersion={null} accessRevision="3" disabled={false} refreshKey="" onSubmit={vi.fn()} />));
  const click = async (label: string) => act(async () => [...host.querySelectorAll<HTMLButtonElement>('button')]
    .find(button => button.textContent === label)!.click());
  try {
    await render();
    await click('题集与参考标准');
    await click('查看空间题集');
    expect(catalog.mock.calls.at(-1)?.[1]).toBeNull();
    await click('查看当前文件题集');
    expect(catalog.mock.calls.at(-1)?.[1]).toBe(ref(7));
    await click('从空间选择资料');
    expect(create).not.toHaveBeenCalled();
    await act(async () => host.querySelector<HTMLInputElement>('fieldset input')!.click());
    await click('下一页资料');
    expect(prepare.mock.calls[1]).toEqual(['evaluation_sources', { space_ref: ref(1), after_ref: ref(24) }]);
    await act(async () => host.querySelector<HTMLInputElement>('fieldset input')!.click());
    await click('用所选资料创建开发校准集');
    expect(create).toHaveBeenCalledTimes(1);
    expect(create.mock.calls[0][1].source_version_refs).toEqual([ref(2), ref(5)]);
    const original = create.mock.calls[0][1];
    await act(async () => root.unmount()); root = createRoot(host);
    await render(); await click('题集与参考标准');
    expect(create).toHaveBeenCalledTimes(1);
    expect(catalog.mock.calls.at(-1)?.[1]).toBe(ref(7));
    catalog.mockClear();
    await click('核对原开发校准草稿');
    expect(read).toHaveBeenCalledWith(ref(1), original.dataset_ref);
    expect(catalog).toHaveBeenCalledExactlyOnceWith(ref(1), null, undefined);
    expect(create).toHaveBeenCalledTimes(1);
    expect(sessionStorage.length).toBe(0);
    expect(host.textContent).toContain('开发校准草稿已保存');
  } finally {
    await act(async () => root.unmount()); host.remove(); sessionStorage.clear(); vi.restoreAllMocks(); vi.unstubAllGlobals();
  }
});

it('目录读取失败不显示空题集，两个同题数记录有独立可访问名称', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const client = new BusinessWorkbenchApiClient(), digest = `sha256:${'a'.repeat(64)}`;
  const catalog = vi.spyOn(client, 'evaluationDefinitions').mockRejectedValueOnce(new Error('目录暂不可用'))
    .mockResolvedValue({ items: [3, 4].map(n => ({ dataset_ref: ref(n), dataset_role: 'version_evaluation',
      definition_digest: null, draft_digest: digest, sample_count: 0, draft_sample_count: 2,
      available: false, source_version_ref: null })), next_after_ref: null });
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  try {
    await act(async () => root.render(<EvaluationDefinitions canGovern={false} client={client} spaceRef={ref(1)} sourceRef={ref(7)}
      targetVersion={null} accessRevision="3" disabled={false} refreshKey="" onSubmit={vi.fn()} />));
    await act(async () => host.querySelector<HTMLButtonElement>('button[aria-expanded]')!.click());
    expect(host.textContent).toContain('目录未能读取');
    expect(host.textContent).not.toContain('尚无题集');
    await act(async () => [...host.querySelectorAll<HTMLButtonElement>('button')].find(item => item.textContent === '刷新目录')!.click());
    const choices = [...host.querySelectorAll<HTMLButtonElement>('button[aria-pressed]')];
    expect(choices).toHaveLength(2); expect(new Set(choices.map(item => item.getAttribute('aria-label'))).size).toBe(2);
    expect(catalog).toHaveBeenCalledTimes(2);
  } finally {
    await act(async () => root.unmount()); host.remove(); vi.restoreAllMocks(); vi.unstubAllGlobals();
  }
});


it.each([
  { label: '未运行', latest: null },
  { label: '运行中', latest: {} },
  { label: '等待执行回执', latest: { phase: 'waiting_receipt' as const, execution_finished_at: '2026-11-30T00:00:00Z' } },
  { label: '待评阅', latest: { phase: 'waiting_review' as const, execution_finished_at: '2026-11-30T00:00:00Z' } },
  { label: '等待采用结果', latest: { phase: 'waiting_adoption' as const, execution_finished_at: '2026-11-30T00:00:00Z' } },
  { label: '执行结果待核对', latest: { phase: 'result_unknown' as const, execution_finished_at: '2026-11-30T00:00:00Z',
    failure_code: 'evaluation_execution_failed' } },
  { label: '执行失败', latest: { phase: 'blocked' as const, failure_code: 'evaluation_execution_failed' } },
  { label: '已取消', latest: { phase: 'completed' as const, failure_code: 'evaluation_canceled', result_kind: 'canceled' as const } },
  { label: '达到标准', latest: { phase: 'completed' as const, decision: 'accept' as const, result_kind: 'completed' as const } },
  { label: '未达到标准', latest: { phase: 'completed' as const, decision: 'reject' as const, result_kind: 'completed' as const } },
])('最近检查按本次运行事实呈现：$label', async ({ label, latest }) => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const client = new BusinessWorkbenchApiClient();
  vi.spyOn(client, 'evaluationDefinitions').mockResolvedValue({ items: [], next_after_ref: null });
  const axes = vi.spyOn(client, 'evaluationAxes');
  const openOperation = vi.fn();
  const target = versionFixture({ knowledge_version_ref: ref(8), source_count: 1, source_version_ref: ref(2),
    latest_evaluation: latest === null ? null : { operation_ref: ref(9), run_ref: ref(10), state: 'running', phase: 'running',
      accepted_at: '2026-11-30T00:00:00Z', execution_finished_at: null, failure_code: null,
      result_kind: null, decision: null, ...latest } satisfies NonNullable<CatalogItem<'versions'>['latest_evaluation']> });
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  try {
    await act(async () => root.render(<EvaluationDefinitions client={client} spaceRef={ref(1)} sourceRef={ref(5)}
      targetVersion={target} accessRevision="3" canGovern={false} disabled={false} refreshKey=""
      onSubmit={vi.fn()} onOpenOperation={openOperation} />));
    expect(host.textContent).toContain(`最近检查：${label}`);
    expect(axes).not.toHaveBeenCalled();
    if (latest !== null) {
      await act(async () => [...host.querySelectorAll('button')]
        .find(button => button.textContent === '查看最近检查的处理记录')!.click());
      expect(openOperation).toHaveBeenCalledWith(ref(9));
    }
  } finally {
    await act(async () => root.unmount()); host.remove(); vi.restoreAllMocks(); vi.unstubAllGlobals();
  }
});
