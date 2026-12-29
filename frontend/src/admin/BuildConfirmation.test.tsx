/** 构建与开发评测解耦；确认仍携带服务端选定的原来源版本。 */
// @vitest-environment jsdom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { expect, it, vi } from 'vitest';
import { BuildConfirmation } from './BuildConfirmation';
import { BusinessWorkbenchApiClient, type BuildPreparation, type BuildRequest } from '../api/client';

it('只准备选中文档并提交一份来源，构建不查询或绑定评测定义', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const ref = (n: number) => `01940000-0000-7000-8000-${String(n).padStart(12, '0')}`;
  const client = new BusinessWorkbenchApiClient();
  const prepared: BuildPreparation = {
    space_ref: ref(1), source_ref: ref(2), expected_access_revision: '1', active_knowledge_version_ref: null,
    build_scope: 'document', source_governance_review: [{ source_version_ref: ref(3), conflict_group_ref: null }],
    prior_conflict_groups: {}, counts: { new: 1, updated: 0, kept: 0, removed: 0, pending: 0 },
    changes: [], next_after_ref: null
  };
  const prepare = vi.spyOn(client, 'prepareKnowledgeBuild').mockResolvedValue(prepared);
  const definitions = vi.spyOn(client, 'evaluationDefinitions');
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host);
  const submit = vi.fn<(body: BuildRequest) => Promise<boolean>>().mockResolvedValue(true);
  try {
    await act(async () => root.render(<BuildConfirmation client={client} spaceRef={ref(1)} sourceRef={ref(2)}
      disabled={false} visible onSubmit={submit} onInspect={() => {}} />));
    await act(async () => host.querySelector<HTMLButtonElement>('button')!.click());
    prepare.mockResolvedValue({ ...prepared, active_knowledge_version_ref: ref(5) });
    await act(async () => [...host.querySelectorAll<HTMLButtonElement>('button')]
      .find(button => button.textContent === '重新核对当前文件')!.click());
    expect(host.textContent).not.toContain('构建输入已变化');
    const confirm = [...host.querySelectorAll<HTMLButtonElement>('button')]
      .find(button => button.textContent === '确认资料并构建索引')!;
    await act(async () => confirm.click());
    expect(prepare).toHaveBeenCalledWith(ref(1), ref(2));
    expect(submit.mock.calls[0][0].source_governance_review).toEqual([
      { source_version_ref: ref(3), conflict_group_ref: null }
    ]);
    expect(submit.mock.calls[0][0]).not.toHaveProperty('evaluation_dataset_ref');
    expect(definitions).not.toHaveBeenCalled();
  } finally { await act(async () => root.unmount()); host.remove(); vi.restoreAllMocks(); vi.unstubAllGlobals(); }
});

it('旧冲突只允许沿用原分组或确认解决，不创建同名跨文件分组', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const ref = (n: number) => `01940000-0000-7000-8000-${String(n).padStart(12, '0')}`;
  const client = new BusinessWorkbenchApiClient();
  vi.spyOn(client, 'prepareKnowledgeBuild').mockResolvedValue({
    space_ref: ref(1), source_ref: ref(2), expected_access_revision: '1', active_knowledge_version_ref: ref(5),
    build_scope: 'document', source_governance_review: [{ source_version_ref: ref(3), conflict_group_ref: null }],
    prior_conflict_groups: { [ref(2)]: [ref(4)] },
    counts: { new: 0, updated: 1, kept: 0, removed: 0, pending: 0 },
    changes: [{ source_ref: ref(2), source_label: '当前文件', change: 'updated',
      selected_version_refs: [ref(3)], active_version_refs: [ref(6)], pending_update: false }], next_after_ref: null
  });
  const submit = vi.fn<(body: BuildRequest) => Promise<boolean>>().mockResolvedValue(true);
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host);
  const click = async (label: string) => { await act(async () => {
    const button = [...host.querySelectorAll<HTMLButtonElement>('button')].find(item => item.textContent === label);
    if (!button) throw new Error(`缺少操作：${label}`);
    button.click();
  }); };
  try {
    await act(async () => root.render(<BuildConfirmation client={client} spaceRef={ref(1)} sourceRef={ref(2)}
      disabled={false} visible onSubmit={submit} onInspect={() => {}} />));
    await click('准备构建');
    const confirm = [...host.querySelectorAll('button')].find(item => item.textContent === '确认资料并构建索引')!;
    expect(confirm.disabled).toBe(true);
    expect(host.querySelector('[role="status"]')?.textContent).toContain('1 份资料的内容冲突');
    await click('确认资料并构建索引');
    expect(submit).not.toHaveBeenCalled();
    await click('旧冲突已解决');
    expect(confirm.disabled).toBe(false);
    expect(host.querySelector('[role="status"]')?.textContent).toContain('核对资料版本和变更');
    await click('保留已有分组 1');
    expect(host.querySelector('[aria-pressed="true"]')?.textContent).toBe('保留已有分组 1');
    await click('确认资料并构建索引');
    expect(submit.mock.calls[0][0].source_governance_review).toEqual([
      { source_version_ref: ref(3), conflict_group_ref: ref(4) }
    ]);
  } finally { await act(async () => root.unmount()); host.remove(); vi.restoreAllMocks(); vi.unstubAllGlobals(); }
});

it('文档诊断拒绝整空间构建准备，正式发布只能进入发布工作区', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const ref = (n: number) => `01940000-0000-7000-8000-${String(n).padStart(12, '0')}`;
  const client = new BusinessWorkbenchApiClient();
  const first: BuildPreparation = {
    space_ref: ref(1), source_ref: null, expected_access_revision: '4', active_knowledge_version_ref: ref(8),
    build_scope: 'space', source_governance_review: [
      { source_version_ref: ref(3), conflict_group_ref: null },
      { source_version_ref: ref(4), conflict_group_ref: null }
    ], prior_conflict_groups: {}, counts: { new: 2, updated: 0, kept: 0, removed: 0, pending: 0 },
    changes: [{ source_ref: ref(2), source_label: '第一份', change: 'new', selected_version_refs: [ref(3)],
      active_version_refs: [], pending_update: false }], next_after_ref: ref(2)
  };
  const prepare = vi.spyOn(client, 'prepareKnowledgeBuild').mockResolvedValue(first);
  const submit = vi.fn<(body: BuildRequest) => Promise<boolean>>().mockResolvedValue(true);
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host);
  const button = (label: string) => [...host.querySelectorAll<HTMLButtonElement>('button')]
    .find(item => item.textContent === label)!;
  try {
    await act(async () => root.render(<BuildConfirmation client={client} spaceRef={ref(1)} sourceRef={ref(2)}
      disabled={false} visible onSubmit={submit} onInspect={() => {}} />));
    await act(async () => button('准备构建').click());
    expect(prepare).toHaveBeenCalledWith(ref(1), ref(2));
    expect(host.textContent).toContain('构建准备与选择的范围不一致');
    expect(button('确认资料并构建索引')).toBeUndefined();
    expect(submit).not.toHaveBeenCalled();
  } finally { await act(async () => root.unmount()); host.remove(); vi.restoreAllMocks(); vi.unstubAllGlobals(); }
});
