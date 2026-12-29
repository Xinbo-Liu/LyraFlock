/** 文档诊断构建准备时应用默认规则；批次结果、例外和页面生命周期共同决定后续读取。 */
// @vitest-environment jsdom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { renderToStaticMarkup } from 'react-dom/server';
import { afterEach, expect, it, vi } from 'vitest';
import { BuildConfirmation } from './BuildConfirmation';
import { UsageConditions } from './UseConditions';
import { useUsagePreparation, type UsageMutation } from './useUsagePreparation';
import { useKnowledgeOperations } from '../knowledge/useKnowledgeOperations';
import type { KnowledgeMutationResult } from '../knowledge/useKnowledgeMutation';
import { catalogFixture, spaceFixture } from '../knowledge/catalog.test-support';
import type { BuildPreparation, CatalogItem, CatalogView, KnowledgeOperation, SourceUseTerms } from '../api/client';
import { BusinessWorkbenchApiError } from '../api/client';

const ref = (value: number) => `01940000-0000-7000-8000-${String(value).padStart(12, '0')}`;
const terms: SourceUseTerms = { title: '内部资料参考', coverage: '本组织编写的资料', basis_kind: 'owner_permission',
  evidence_text: '本组织资料按已保存的使用授权供内部研究参考', rights_holder: null,
  valid_from: '2020-01-01T00:00:00.000000Z', expires_at: '2100-01-01T00:00:00.000000Z' };
const space = spaceFixture({ ref: ref(1), space_ref: ref(1), access_revision: '1', usage_rule_revision: '1',
  active_knowledge_version_ref: null, usage_rule: { terms, confirmed_at: '2026-10-22T00:00:00.000000Z',
    operation_ref: ref(2), operator_identity_source: 'workbench', operator_ref: 'fixture-admin' } });
const pending = (count: number) => Array.from({ length: count }, (_, index) => ({
  ref: ref(index + 100), source_version_ref: ref(index + 100), source_ref: ref(10),
  source_label: '同一资料', version_label: `补充版本 ${index + 1}`, import_package_ref: ref(index + 2000),
  created_at: '2026-10-22T00:00:00.000000Z'
}));
const existingPreparation = (pendingCount: number): BuildPreparation => ({
  space_ref: space.space_ref, source_ref: ref(10), build_scope: 'document',
  expected_access_revision: '1', active_knowledge_version_ref: ref(3),
  source_governance_review: [{ source_version_ref: ref(2), conflict_group_ref: null }], prior_conflict_groups: {},
  counts: { new: 0, updated: 0, kept: 1, removed: 0, pending: pendingCount },
  changes: [{ source_ref: ref(10), source_label: '已合格资料', change: 'kept',
    selected_version_refs: [ref(2)], active_version_refs: [ref(2)], pending_update: false }], next_after_ref: null
});

afterEach(() => { vi.doUnmock('../shared/projectTimeInput'); vi.restoreAllMocks(); vi.unstubAllGlobals(); });

async function deferTimeInput() {
  const actual = await vi.importActual<typeof import('../shared/projectTimeInput')>('../shared/projectTimeInput');
  let release!: () => void, loading = false;
  const gate = new Promise<void>(resolve => { release = resolve; });
  vi.doMock('../shared/projectTimeInput', async () => { loading = true; await gate; return actual; });
  return { release, loading: () => loading };
}

function fixture(count: number, rule = space) {
  let versions = pending(count).reverse(), revision = 1;
  const events: string[] = [];
  const statuses = new Map<string, KnowledgeOperation['state']>();
  const catalog = vi.fn(async (view: string, query: { after_ref?: string }) => {
    if (view === 'space') return { view, items: [{ ...rule, access_revision: String(revision) }], next_after_ref: null };
    if (view !== 'pending_use') throw new Error(`Unexpected view: ${view}`);
    const remaining = query.after_ref ? versions.filter(item => item.source_version_ref < query.after_ref!) : versions;
    const page = remaining.slice(0, 50);
    return { view, items: page, next_after_ref: remaining.length > 50 ? page.at(-1)!.source_version_ref : null };
  });
  const operation = vi.fn(async (reference: string) => {
    events.push(`status:${reference}`);
    return { operation_ref: reference, space_ref: rule.space_ref, command_type: 'source.rights.confirm.v1',
      state: statuses.get(reference) ?? 'succeeded',
      progress: { needs_refresh: statuses.has(reference), phase: statuses.has(reference) ? 'running' : 'completed', next_attempt_at: null } } as KnowledgeOperation;
  });
  const prepare = vi.fn(async (): Promise<BuildPreparation> => {
    events.push('prepare');
    return { space_ref: rule.space_ref, source_ref: ref(10), expected_access_revision: String(revision),
      active_knowledge_version_ref: null, build_scope: 'document', source_governance_review: [],
      prior_conflict_groups: {}, counts: { new: 0, updated: 0, kept: 0, removed: 0, pending: versions.length },
      changes: [], next_after_ref: null };
  });
  const accept = (mutation: UsageMutation) => {
    if (mutation.name !== 'businessWorkbenchKnowledgeConfirmUse') return;
    events.push(`submit:${mutation.body.operation_ref}`);
    const refs = new Set(mutation.body.confirmations.map(item => item.source_version_ref));
    versions = versions.filter(item => !refs.has(item.source_version_ref)); revision += 1;
  };
  const accepted = (mutation: UsageMutation): KnowledgeMutationResult => ({ status: 'accepted', operation: {
    operation_ref: mutation.body.operation_ref, space_ref: rule.space_ref, command_type: 'source.rights.confirm.v1',
    state: 'accepted', progress: { needs_refresh: true, phase: 'queued', next_attempt_at: null } } as KnowledgeOperation });
  const submit = vi.fn(async (mutation: UsageMutation): Promise<KnowledgeMutationResult> => { accept(mutation); return accepted(mutation); });
  const client = {
    catalog: async <View extends CatalogView>(view: View, query: { after_ref?: string } = {}) =>
      catalogFixture(view, await catalog(view, query)),
    knowledgeOperation: operation, prepareKnowledgeBuild: prepare, sessionGeneration: 1,
    async continueKnowledgeOperation(): Promise<KnowledgeOperation> {
      throw new Error('Unexpected operation continuation');
    },
  };
  return { client, catalog, operation, prepare, submit, events, statuses, accept, accepted,
    remaining: () => versions, add: () => { versions = [pending(100).at(-1)!, ...versions]; },
    remove: (reference: string) => { versions = versions.filter(item => item.source_version_ref !== reference); revision += 1; } };
}

async function mount(f: ReturnType<typeof fixture>, initialSpace = space, showConditions = true) {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host);
  let model!: ReturnType<typeof useUsagePreparation>;
  let observer!: ReturnType<typeof useKnowledgeOperations>;
  function Harness({ currentSpace, acceptedOperationRef, focusSourceRef }: {
    currentSpace: CatalogItem<'space'>; acceptedOperationRef?: string; focusSourceRef?: string;
  }) {
    observer = useKnowledgeOperations(f.client);
    model = useUsagePreparation({ client: f.client, observer, space: currentSpace, disabled: false,
      onSubmit: f.submit, acceptedOperationRef, focusSourceRef });
    return <>{showConditions && <UsageConditions model={model} space={currentSpace} embedded />}
      <BuildConfirmation client={f.client} spaceRef={currentSpace.space_ref} sourceRef={ref(10)}
        visible disabled={model.preparationDisabled}
        beforePrepare={model.prepare} configurationRevision={`${currentSpace.usage_rule_revision}:${model.editRevision}`}
        onSubmit={vi.fn().mockResolvedValue(true)} onInspect={vi.fn()} /></>;
  }
  const render = async (currentSpace = initialSpace, acceptedOperationRef?: string, focusSourceRef?: string) => {
    await act(async () => root.render(<Harness currentSpace={currentSpace}
      acceptedOperationRef={acceptedOperationRef} focusSourceRef={focusSourceRef} />));
  };
  await render();
  await vi.waitFor(() => expect(model.items).not.toBeNull());
  const click = async (label: string) => {
    await act(async () => {
      const button = [...host.querySelectorAll<HTMLButtonElement>('button')].find(item => item.textContent === label);
      if (!button) throw new Error(`Missing action: ${label}`);
      button.click();
    });
  };
  return { host, render, click, model: () => model, observer: () => observer,
    close: async () => { await act(async () => root.unmount()); host.remove(); } };
}

it('读取全部待处理版本无副作用，准备时跨页分批应用默认规则并等待成功', async () => {
  const f = fixture(51), view = await mount(f);
  try {
    expect(f.submit).not.toHaveBeenCalled();
    expect(view.host.textContent).toContain('补充版本 51');
    const choices = [...view.host.querySelectorAll<HTMLInputElement>('.usage-choice input[type="checkbox"]')];
    expect(choices).toHaveLength(51);
    expect(choices.every(input => input.checked)).toBe(true);
    await view.click('准备构建');
    await vi.waitFor(() => expect(f.prepare).toHaveBeenCalledTimes(1));
    expect(f.submit).toHaveBeenCalledTimes(2);
    const first = f.submit.mock.calls[0][0], second = f.submit.mock.calls[1][0];
    expect(first.body).toMatchObject({ expected_access_revision: '1', expected_rule_revision: '1' });
    expect(second.body).toMatchObject({ expected_access_revision: '2', expected_rule_revision: '1' });
    if (first.name !== 'businessWorkbenchKnowledgeConfirmUse' || second.name !== first.name) throw new Error('wrong command');
    expect(first.body.confirmations).toHaveLength(50); expect(second.body.confirmations).toHaveLength(1);
    expect(first.body.confirmations.every(item => item.exception_terms === null)).toBe(true);
    expect(new Set([...first.body.confirmations, ...second.body.confirmations].map(item => item.source_version_ref)).size).toBe(51);
    expect(f.events).toEqual([`submit:${first.body.operation_ref}`, `status:${first.body.operation_ref}`,
      `submit:${second.body.operation_ref}`, `status:${second.body.operation_ref}`, 'prepare']);
  } finally { await view.close(); }
});

it('勾选只影响本次计划，拒绝清除单独说明时保留原选择', async () => {
  const f = fixture(2), view = await mount(f);
  const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false);
  try {
    const first = view.model().items![0].source_version_ref;
    const choices = view.host.querySelectorAll<HTMLInputElement>('.usage-choice input');
    await act(async () => choices[0].click());
    expect(view.model().drafts[first]).toBeNull();
    expect(choices[1].checked).toBe(true);
    await act(async () => choices[0].click());
    expect(view.model().drafts[first]).toBeUndefined();
    await act(async () => { view.model().changeDraft(first, terms); });
    await act(async () => choices[0].click());
    await view.click('本次全部暂不采用');
    expect(confirm).toHaveBeenCalledTimes(2);
    expect(view.model().drafts[first]).toEqual(terms);
    expect(choices[0].checked).toBe(true);
    expect(f.submit).not.toHaveBeenCalled();
  } finally { confirm.mockRestore(); await view.close(); }
});

it('缺少空间规则时可采用实际版本例外，暂不采用的版本不确认', async () => {
  const noRule = { ...space, usage_rule: null, usage_rule_revision: '0' } as CatalogItem<'space'>;
  const f = fixture(2, noRule), view = await mount(f, noRule);
  try {
    await view.click('准备构建');
    expect(f.submit).not.toHaveBeenCalled(); expect(f.prepare).not.toHaveBeenCalled();
    await act(async () => {
      view.model().changeDraft(ref(100), { ...terms, title: '单独使用说明' });
      view.model().changeDraft(ref(101), null);
    });
    await view.click('准备构建');
    await vi.waitFor(() => expect(f.prepare).toHaveBeenCalledTimes(1));
    const request = f.submit.mock.calls[0][0];
    if (request.name !== 'businessWorkbenchKnowledgeConfirmUse') throw new Error('wrong command');
    expect(request.body.confirmations).toEqual([{ source_version_ref: ref(100),
      exception_terms: { ...terms, title: '单独使用说明' } }]);
    expect(f.remaining().map(item => item.source_version_ref)).toEqual([ref(101)]);
  } finally { await view.close(); }
});

it.each(['2019-01-01T00:00:00Z', '2101-01-01T00:00:00Z'])('浏览器时钟为 %s 时仍按原期限提交默认和例外，由实际确认决定是否可用', async clock => {
  vi.spyOn(Date, 'now').mockReturnValue(Date.parse(clock));
  const f = fixture(2), view = await mount(f), exception = { ...terms, title: '本版本实际使用条件' };
  try {
    await act(async () => { view.model().changeDraft(ref(100), exception); });
    await view.click('准备构建');
    expect(f.submit).toHaveBeenCalledTimes(1);
    expect(f.submit.mock.calls[0][0].body).toMatchObject({ confirmations: [
      { source_version_ref: ref(100), exception_terms: exception },
      { source_version_ref: ref(101), exception_terms: null }
    ] });
    expect(f.prepare).toHaveBeenCalledTimes(1);
    expect(view.host.textContent).not.toContain('当前不在使用期内');
  } finally { await view.close(); }
});

it('超过一千个待处理版本可完整查看并批量暂不确认，不拦截既有合格资料的构建准备', async () => {
  const noRule = { ...space, usage_rule: null, usage_rule_revision: '0' } as CatalogItem<'space'>;
  const f = fixture(1001, noRule);
  f.prepare.mockResolvedValue(existingPreparation(1001));
  const view = await mount(f, noRule, false);
  try {
    expect(view.model().items).toHaveLength(1001);
    expect(f.submit).not.toHaveBeenCalled();
    await act(async () => { view.model().changeAllDrafts(null); });
    // 容量用例核对完整列表输出一次；批量按钮的往返交互由下面的双版本用例覆盖。
    const list = renderToStaticMarkup(<UsageConditions model={view.model()} space={noRule} embedded />);
    expect(list.match(/class="detail-row"/g)).toHaveLength(1001);
    expect(list).toContain('补充版本 1001');
    expect(list.replace(/<[^>]+>/g, '')).toContain('本次选择 0 / 1001 个版本');
    await view.click('准备构建');
    await vi.waitFor(() => expect(f.prepare).toHaveBeenCalledTimes(1));
    expect(f.submit).not.toHaveBeenCalled();
    expect(f.remaining()).toHaveLength(1001);
    expect(view.host.textContent).toContain('已合格资料');
    const build = [...view.host.querySelectorAll<HTMLButtonElement>('button')]
      .find(button => button.textContent === '确认资料并构建索引');
    expect(build?.disabled).toBe(false);
  } finally { await view.close(); }
});

it.each([
  { label: '没有待确认版本', count: 0, skip: false, allowed: true },
  { label: '全部暂不采用', count: 2, skip: true, allowed: true },
  { label: '仍采用默认规则', count: 2, skip: false, allowed: false }
])('空间规则更新后，$label 按实际确认需求决定能否继续准备', async ({ count, skip, allowed }) => {
  const changedRule = { ...space, usage_rule_revision: '2' };
  const f = fixture(count, changedRule), view = await mount(f);
  f.prepare.mockResolvedValue(existingPreparation(count));
  try {
    if (skip) {
      await view.click('本次全部暂不采用');
      await view.click('全部恢复空间默认');
      expect(view.host.textContent).toContain('本次选择 2 / 2 个版本');
      await view.click('本次全部暂不采用');
    }
    await view.click('准备构建');
    expect(f.submit).not.toHaveBeenCalled();
    expect(f.prepare).toHaveBeenCalledTimes(allowed ? 1 : 0);
    if (allowed) {
      expect(view.host.textContent).toContain('已合格资料');
      expect([...view.host.querySelectorAll<HTMLButtonElement>('button')]
        .find(button => button.textContent === '确认资料并构建索引')?.disabled).toBe(false);
    } else expect(view.host.textContent).toContain('空间规则已变化');
  } finally { await view.close(); }
});

it('全部暂不采用后新增待确认版本仍须核对，不自动确认或继续构建', async () => {
  const f = fixture(1), view = await mount(f);
  try {
    expect(view.host.querySelector('.usage-batch')).toBeNull();
    await act(async () => view.host.querySelector<HTMLInputElement>('.usage-choice input')!.click());
    f.add(); await view.click('准备构建');
    expect(f.submit).not.toHaveBeenCalled(); expect(f.prepare).not.toHaveBeenCalled();
    expect(view.host.textContent).toContain('待处理资料已变化');
    expect(view.model().items).toHaveLength(2);
  } finally { await view.close(); }
});

it('跨页读取期间游标版本离开目录仍按版本边界续页，新旧清单须在确认前重新核对', async () => {
  const f = fixture(51), view = await mount(f), originalCatalog = f.catalog.getMockImplementation()!;
  let changeDuringRead = true;
  f.catalog.mockClear();
  f.catalog.mockImplementation(async (kind, query) => {
    const page = await originalCatalog(kind, query);
    if (kind === 'pending_use' && !query.after_ref && changeDuringRead) {
      changeDuringRead = false;
      f.remove(page.next_after_ref!); f.add();
    }
    return page;
  });
  try {
    await act(async () => { await view.model().refresh(); });
    expect(f.catalog.mock.calls.filter(([kind]) => kind === 'pending_use').map(([, query]) => query.after_ref))
      .toEqual([undefined, ref(101)]);
    expect(view.model().items?.map(item => item.source_version_ref)).toEqual(pending(51).reverse().map(item => item.ref));
    expect(view.model().error).toBe('');
    await view.click('准备构建');
    expect(f.submit).not.toHaveBeenCalled(); expect(f.prepare).not.toHaveBeenCalled();
    expect(view.host.textContent).toContain('待处理资料已变化');
    expect(view.model().items?.map(item => item.source_version_ref)).toEqual(f.remaining().map(item => item.ref));
    expect(view.model().items?.some(item => item.ref === ref(101))).toBe(false);
    expect(view.model().items?.[0].ref).toBe(ref(199));
  } finally { await view.close(); }
});

it('刷新同源新版本时只保留原版本的例外，旧版本的暂不采用不传给新版本', async () => {
  const f = fixture(2), view = await mount(f), exception = { ...terms, title: '仅适用于补充版本 1' };
  try {
    await act(async () => {
      view.model().changeDraft(ref(100), exception);
      view.model().changeDraft(ref(101), null);
    });
    f.remove(ref(101)); f.add();
    await act(async () => { await view.model().refresh(); });
    expect(view.model().items?.map(item => item.source_version_ref)).toEqual([ref(199), ref(100)]);
    expect(view.host.textContent).toContain('补充版本 100');
    expect(view.host.textContent).toContain('本次选择 2 / 2 个版本');
    expect(view.model().drafts[ref(100)]).toEqual(exception);
    expect(view.model().drafts[ref(199)]).toBeUndefined();
    await view.click('准备构建');
    expect(f.submit).toHaveBeenCalledTimes(1);
    expect(f.submit.mock.calls[0][0].body).toMatchObject({ expected_access_revision: '2', confirmations: [
      { source_version_ref: ref(100), exception_terms: exception },
      { source_version_ref: ref(199), exception_terms: null }
    ] });
    expect(f.prepare).toHaveBeenCalledTimes(1);
  } finally { await view.close(); }
});

it('例外保存等待期限转换时，准备构建不能抢先按旧默认规则确认', async () => {
  const conversion = await deferTimeInput();
  const f = fixture(1), view = await mount(f);
  try {
    await view.click('单独说明');
    const title = view.host.querySelector<HTMLInputElement>('form input')!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(title, '本版本独立授权');
      title.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await act(async () => view.host.querySelector('form')!.dispatchEvent(new Event('submit', {
      bubbles: true, cancelable: true
    })));
    await vi.waitFor(() => expect(conversion.loading()).toBe(true));
    await view.click('准备构建');
    expect(f.submit).not.toHaveBeenCalled(); expect(f.prepare).not.toHaveBeenCalled();
    await act(async () => { conversion.release(); await vi.dynamicImportSettled(); });
    expect(view.host.querySelector('form')).toBeNull();
    await view.click('准备构建');
    expect(f.submit.mock.calls[0][0].body).toMatchObject({
      confirmations: [{ source_version_ref: ref(100), exception_terms: { ...terms, title: '本版本独立授权' } }]
    });
  } finally {
    await act(async () => { conversion.release(); await vi.dynamicImportSettled(); });
    await view.close();
  }
});

it('空间规则保存期间不抢先确认；保存成功但页面未刷新时不沿用旧规则', async () => {
  const conversion = await deferTimeInput(), f = fixture(1), view = await mount(f);
  const originalCatalog = f.catalog.getMockImplementation()!;
  f.submit.mockImplementationOnce(async mutation => {
    expect(mutation.name).toBe('businessWorkbenchKnowledgeSetUsageRule');
    f.catalog.mockImplementation(async (kind, query) => kind === 'space'
      ? { view: kind, items: [{ ...space, usage_rule_revision: '2' }], next_after_ref: null }
      : originalCatalog(kind, query));
    return f.accepted(mutation);
  });
  try {
    await view.click('修改空间规则');
    await act(async () => view.host.querySelector('form')!.dispatchEvent(new Event('submit', {
      bubbles: true, cancelable: true
    })));
    await vi.waitFor(() => expect(conversion.loading()).toBe(true));
    await view.click('准备构建');
    expect(f.submit).not.toHaveBeenCalled();
    await act(async () => { conversion.release(); await vi.dynamicImportSettled(); });
    expect(view.host.querySelector('form')).toBeNull();
    expect(f.submit).toHaveBeenCalledTimes(1);
    await view.click('准备构建');
    expect(f.submit).toHaveBeenCalledTimes(1); expect(f.prepare).not.toHaveBeenCalled();
    expect(view.host.textContent).toContain('空间规则已变化');
  } finally {
    await act(async () => { conversion.release(); await vi.dynamicImportSettled(); });
    await view.close();
  }
});

it('编辑与准备在同一事件内互斥，旧编辑器不能覆盖同一上下文的新草稿', async () => {
  const f = fixture(1), view = await mount(f);
  let finish: ((result: KnowledgeMutationResult) => void) | undefined;
  try {
    const beforeEdit = view.model();
    await act(async () => {
      expect(beforeEdit.beginEdit({ kind: 'exception', item: beforeEdit.items![0] })).toBe(true);
      expect(await beforeEdit.prepare()).toBe(false);
      expect(beforeEdit.changeDraft(ref(100), null)).toBe(false);
      beforeEdit.changeAllDrafts(null);
    });
    const previousKey = view.model().editor!.key;
    expect(view.model().drafts).toEqual({}); expect(f.submit).not.toHaveBeenCalled();
    const formButtons = [...view.host.querySelectorAll<HTMLButtonElement>('form button')];
    expect(formButtons.every(button => !button.disabled)).toBe(true);
    await view.click('取消');
    await view.click('单独说明');
    await act(async () => {
      expect(view.model().changeDraft(ref(100), terms, previousKey)).toBe(false);
      expect(view.model().cancelEdit(previousKey)).toBe(false);
    });
    expect(view.host.querySelector('form')).not.toBeNull();
    await view.click('取消');
    f.submit.mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }));
    let preparing!: Promise<boolean>;
    await act(async () => {
      const model = view.model();
      expect(model.changeDraft(ref(100), { ...terms, title: '刚保留的例外' })).toBe(true);
      preparing = model.prepare();
      expect(model.beginEdit({ kind: 'rule' })).toBe(false);
    });
    await vi.waitFor(() => expect(f.submit).toHaveBeenCalledTimes(1));
    expect(f.submit.mock.calls[0][0].body).toMatchObject({
      confirmations: [{ source_version_ref: ref(100), exception_terms: { ...terms, title: '刚保留的例外' } }]
    });
    await act(async () => { finish!({ status: 'blocked', message: '取消本次准备' }); await preparing; });
  } finally { if (finish) await act(async () => finish!({ status: 'blocked', message: '取消本次准备' })); await view.close(); }
});

it('期限转换等待中切换资料，旧保存不会写入新编辑器或关闭新表单', async () => {
  const conversion = await deferTimeInput(), f = fixture(1), view = await mount(f);
  try {
    await view.click('单独说明');
    await act(async () => view.host.querySelector('form')!.dispatchEvent(new Event('submit', {
      bubbles: true, cancelable: true
    })));
    await vi.waitFor(() => expect(conversion.loading()).toBe(true));
    await view.render(space, undefined, ref(20));
    expect(view.host.querySelector('form')).toBeNull();
    await view.click('单独说明');
    const currentKey = view.model().editor!.key;
    await act(async () => { conversion.release(); await vi.dynamicImportSettled(); });
    expect(view.model().drafts).toEqual({}); expect(f.submit).not.toHaveBeenCalled();
    expect(view.model().editor?.key).toBe(currentKey);
    expect(view.host.querySelector('form')).not.toBeNull();
    await view.click('取消');
    expect(view.model().preparationDisabled).toBe(false);
  } finally {
    await act(async () => { conversion.release(); await vi.dynamicImportSettled(); });
    await view.close();
  }
});

it('已有构建摘要时编辑会暂停确认，取消保留原摘要，提交新例外后必须重新准备', async () => {
  const f = fixture(1), view = await mount(f);
  f.prepare.mockResolvedValue(existingPreparation(1));
  const buildButton = () => [...view.host.querySelectorAll<HTMLButtonElement>('button')]
    .find(button => button.textContent === '确认资料并构建索引');
  try {
    await act(async () => view.host.querySelector<HTMLInputElement>('.usage-choice input')!.click());
    await view.click('准备构建');
    expect(buildButton()?.disabled).toBe(false);
    await view.click('单独说明');
    expect(buildButton()?.disabled).toBe(true);
    await view.click('取消');
    expect(buildButton()?.disabled).toBe(false);
    await view.click('单独说明');
    await act(async () => {
      view.host.querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
      await vi.dynamicImportSettled();
    });
    expect(view.model().drafts[ref(100)]).toEqual(terms);
    expect(buildButton()).toBeUndefined();
    expect(f.submit).not.toHaveBeenCalled();
  } finally { await view.close(); }
});

it('例外编辑期间空间规则更新，已显示的依据和未编辑期限保持同一份初值直到提交', async () => {
  const originalTerms = { ...terms, valid_from: '2020-01-01T00:00:12.123456Z', expires_at: '2030-01-01T00:00:34.654321Z' };
  const originalSpace = { ...space, usage_rule: { terms: originalTerms } } as CatalogItem<'space'>;
  const changedSpace = { ...space, usage_rule_revision: '2', usage_rule: { terms: {
    ...terms, evidence_text: '更新后的空间依据', valid_from: '2025-01-01T00:00:00.000000Z', expires_at: '2040-01-01T00:00:00.000000Z'
  } } } as CatalogItem<'space'>;
  const f = fixture(1, originalSpace), view = await mount(f, originalSpace);
  try {
    await view.click('单独说明');
    const title = view.host.querySelector<HTMLInputElement>('form input')!;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(title, '保留已核对的本版本说明');
      title.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await view.render(changedSpace);
    const dates = [...view.host.querySelectorAll<HTMLInputElement>('form input[type="datetime-local"]')];
    expect(dates.map(field => field.value)).toEqual(['2020-01-01T08:00', '2030-01-01T08:00']);
    expect([...view.host.querySelectorAll<HTMLTextAreaElement>('form textarea')].map(field => field.value))
      .toContain(originalTerms.evidence_text);
    const originalCatalog = f.catalog.getMockImplementation()!;
    f.catalog.mockImplementation(async (kind, query) => kind === 'space'
      ? { view: kind, items: [changedSpace], next_after_ref: null } : originalCatalog(kind, query));
    await act(async () => {
      view.host.querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
      await vi.dynamicImportSettled();
    });
    await view.click('准备构建');
    expect(f.submit.mock.calls[0][0].body).toMatchObject({ expected_rule_revision: '2',
      confirmations: [{ source_version_ref: ref(100), exception_terms: {
        ...originalTerms, title: '保留已核对的本版本说明'
      } }]
    });
  } finally { await view.close(); }
});

it('版本例外表单明确保留本次草稿，准备构建前不提交确认', async () => {
  const f = fixture(1), view = await mount(f);
  try {
    await view.click('单独说明');
    expect(view.host.textContent).toContain('刷新后不恢复，也不写入空间发布草稿');
    expect(view.host.querySelector<HTMLButtonElement>('form button[type="submit"]')?.textContent).toBe('保留本次例外');
    await act(async () => {
      view.host.querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
      await vi.dynamicImportSettled();
    });
    expect(view.model().drafts[ref(100)]).toEqual(terms);
    expect(view.host.querySelector('form')).toBeNull();
    expect(f.submit).not.toHaveBeenCalled();
    await view.click('准备构建');
    expect(f.submit.mock.calls[0][0].body).toMatchObject({
      confirmations: [{ source_version_ref: ref(100), exception_terms: terms }]
    });
  } finally { await view.close(); }
});

it('切换资料焦点关闭原例外表单，迟到的旧上下文保存不能污染当前草稿', async () => {
  const f = fixture(1), view = await mount(f);
  try {
    await view.click('单独说明');
    expect(view.host.querySelector('form')).not.toBeNull();
    const previous = view.model();
    await view.render(space, undefined, ref(20));
    expect(view.host.querySelector('form')).toBeNull();
    await act(async () => { expect(previous.changeDraft(ref(100), terms)).toBe(false); });
    expect(view.model().drafts).toEqual({});
    expect(f.submit).not.toHaveBeenCalled();
    await view.click('修改空间规则');
    expect(view.host.querySelector<HTMLButtonElement>('form button[type="submit"]')?.textContent).toBe('保存空间规则');
  } finally { await view.close(); }
});

it('确认结果未知时停止构建，对账成功后只继续剩余版本', async () => {
  const f = fixture(1); f.submit.mockImplementationOnce(async mutation => ({
    status: 'unknown', operationRef: mutation.body.operation_ref, message: '响应丢失' }));
  f.operation.mockRejectedValueOnce(new BusinessWorkbenchApiError('记录不可用', 'not_found', '', 404));
  const view = await mount(f);
  try {
    await view.click('准备构建');
    expect(f.submit).toHaveBeenCalledTimes(1); expect(f.prepare).not.toHaveBeenCalled();
    const original = f.submit.mock.calls[0][0];
    expect(view.host.textContent).toContain('请先核对原请求');
    f.accept(original);
    await view.render(space, original.body.operation_ref);
    await vi.waitFor(() => expect(view.model().items).toHaveLength(0));
    await view.click('准备构建');
    await vi.waitFor(() => expect(f.prepare).toHaveBeenCalledTimes(1));
    expect(f.submit).toHaveBeenCalledTimes(1);
    expect(f.operation).toHaveBeenCalledWith(original.body.operation_ref, expect.any(AbortSignal));
  } finally { await view.close(); }
});

it('使用期限明确拒绝后保留可修正输入，不留下假的后台操作或查询入口', async () => {
  const f = fixture(1);
  f.submit.mockImplementationOnce(async mutation => ({ status: 'rejected', operationRef: mutation.body.operation_ref,
    message: '使用条件已到期，请更新使用期限。' }));
  const view = await mount(f);
  try {
    await act(async () => { view.model().changeDraft(ref(100), terms); });
    await view.click('准备构建');
    expect(view.model().operationRef).toBe('');
    expect(view.model().drafts[ref(100)]).toEqual(terms);
    expect(view.host.textContent).toContain('使用条件已到期');
    expect(view.host.textContent).not.toContain('结果尚未确认');
    expect(f.operation).not.toHaveBeenCalled(); expect(f.prepare).not.toHaveBeenCalled();
    expect(f.submit).toHaveBeenCalledTimes(1);
  } finally { await view.close(); }
});

it.each(['running', 'result_unknown'] as const)('已受理的确认处于 %s 时不启动下一批或读取构建输入', async state => {
  const f = fixture(51);
  f.submit.mockImplementation(async mutation => {
    f.statuses.set(mutation.body.operation_ref, state); return f.accepted(mutation);
  });
  const view = await mount(f);
  try {
    await view.click('准备构建');
    expect(f.submit).toHaveBeenCalledTimes(1); expect(f.prepare).not.toHaveBeenCalled();
    await view.click('准备构建');
    expect(f.submit).toHaveBeenCalledTimes(1); expect(f.prepare).not.toHaveBeenCalled();
    expect(view.host.textContent).toContain(state === 'result_unknown' ? '本批使用确认结果未知' : '使用规则仍在应用中');
    if (state === 'result_unknown') expect(view.host.textContent).not.toContain('仍在应用中');
    const original = f.submit.mock.calls[0][0];
    await act(async () => {
      f.accept(original); f.statuses.delete(original.body.operation_ref);
      await view.observer().read(original.body.operation_ref, space.space_ref);
    });
    await vi.waitFor(() => expect(view.model().items).toHaveLength(1));
    expect(view.model().operationRef).toBe(''); expect(view.model().error).toBe('');
    expect(view.host.textContent).not.toContain('本批使用确认结果未知');
    expect(view.host.textContent).not.toContain('使用规则仍在应用中');
    expect(f.submit).toHaveBeenCalledTimes(1); expect(f.prepare).not.toHaveBeenCalled();
  } finally { await view.close(); }
});

it('准备前目录新增版本时刷新清单，不确认用户尚未看到的资料', async () => {
  const f = fixture(1), view = await mount(f);
  try {
    f.add(); await view.click('准备构建');
    expect(f.submit).not.toHaveBeenCalled(); expect(f.prepare).not.toHaveBeenCalled();
    expect(view.host.textContent).toContain('待处理资料已变化');
    expect(view.model().items).toHaveLength(2);
  } finally { await view.close(); }
});

it('切换空间使原准备立即失效，迟到响应不锁住新空间或继续构建', async () => {
  const f = fixture(1);
  let release!: (result: KnowledgeMutationResult) => void;
  f.submit.mockImplementationOnce(() => new Promise(resolve => { release = resolve; }));
  const view = await mount(f);
  try {
    await act(async () => {
      [...view.host.querySelectorAll<HTMLButtonElement>('button')].find(item => item.textContent === '准备构建')!.click();
    });
    await vi.waitFor(() => expect(f.submit).toHaveBeenCalledTimes(1));
    expect(view.model().preparing).toBe(true);
    await view.render({ ...space, space_ref: ref(2) });
    expect(view.model().preparing).toBe(false);
    await act(async () => release(f.accepted(f.submit.mock.calls[0][0])));
    expect(f.prepare).not.toHaveBeenCalled(); expect(view.model().disabled).toBe(false);
  } finally { await view.close(); }
});
