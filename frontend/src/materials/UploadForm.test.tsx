/** 公共期限转换与上传共用一次提交；真实上传工作区保留原草稿归属。 */
// @vitest-environment jsdom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { BusinessWorkbenchApiClient, type CatalogItem, type UploadRequest, type UploadView } from '../api/client';
import { UploadForm } from './UploadForm';
import { KnowledgeUploads } from '../knowledge/KnowledgeUploads';
import { useKnowledgeUploads } from '../knowledge/useKnowledgeUploads';
import { useKnowledgeOperations } from '../knowledge/useKnowledgeOperations';
import { sourceFixture } from '../knowledge/catalog.test-support';
import * as publicRights from './PublicUploadRights';

const ref = (value: number) => `01940000-0000-7000-8000-${String(value).padStart(12, '0')}`;
const source = sourceFixture({ ref: ref(10), source_ref: ref(10), source_label: '原资料', classification: 'public',
  current_source_version_ref: ref(20), visibility: 'space_authenticated' });
const fields = { evidence_digest: `sha256:${'a'.repeat(64)}`, evidence_location: 'fixture:原公开条款',
  provider_ref: '原提供方', content_owner_ref: '原内容负责人', rights_valid_from: '2026-01-01T09:00',
  rights_valid_until: '2030-01-01T09:00', rights_expires_at: '2029-01-01T09:00' };

afterEach(() => { vi.doUnmock('../shared/projectTimeInput'); vi.restoreAllMocks(); vi.unstubAllGlobals(); });

async function deferTimeInput() {
  const actual = await vi.importActual<typeof import('../shared/projectTimeInput')>('../shared/projectTimeInput');
  let release!: () => void, loading = false;
  const gate = new Promise<void>(resolve => { release = resolve; });
  vi.doMock('../shared/projectTimeInput', async () => { loading = true; await gate; return actual; });
  return { release, loading: () => loading };
}

async function mount() {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host);
  let request!: UploadRequest, uploadSpace!: string;
  const upload = (state: UploadView['state']): UploadView => ({ state, space_ref: uploadSpace, upload_ref: ref(50),
    operation_ref: request.operation_ref, filename: request.filename, size_bytes: request.size_bytes,
    expected_access_revision: request.expected_access_revision, revision: 1, failure_code: null,
    content_digest: null, expires_at: '2100-01-01T00:00:00Z' });
  const create = vi.fn(async (spaceRef: string, body: UploadRequest) => {
    request = body; uploadSpace = spaceRef; return upload('awaiting_content');
  });
  const receive = vi.fn(async (_reference: string, _file: File) => upload('accepted'));
  const client = new BusinessWorkbenchApiClient();
  vi.spyOn(client, 'createUpload').mockImplementation(create); vi.spyOn(client, 'receiveUpload').mockImplementation(receive);
  vi.spyOn(client, 'knowledgeOperation').mockImplementation(async operationRef => ({ operation_ref: operationRef, space_ref: uploadSpace,
    state: 'accepted', command_type: 'import_package.accept.v1', accepted_at: '', completed_at: null, failure_code: null,
    result_digest: null, development_evaluation: null, observed_at: '',
    progress: { phase: 'queued', needs_refresh: true, next_action: 'none', next_attempt_at: null,
      reason_code: null, evaluation_run_ref: null, task_types: [] } }));
  type Props = { spaceRef: string; revision: string };
  let props: Props = { spaceRef: ref(1), revision: '1' };
  let model!: ReturnType<typeof useKnowledgeUploads>;
  let context = 'first';
  function Harness(_current: Props) { model = useKnowledgeUploads(client, useKnowledgeOperations(client)); return model.panelOpen ? <><UploadForm key={model.draft?.sequence} model={model} /><KnowledgeUploads model={model} onOpenProcessing={() => {}} /></> : null; }
  const render = async (overrides: Partial<Props> = {}, key = context) => {
    props = { ...props, ...overrides }; context = key;
    await act(async () => root.render(<Harness key={context} {...props} />));
  };
  const start = async (currentSource: CatalogItem<'source'> | null = null) => {
    await act(async () => { model.start({ space_ref: props.spaceRef, access_revision: props.revision,
      audience_kind: 'platform_public', organization_context_ref: null, usage_rule: null }, currentSource); });
  };
  const form = () => host.querySelector<HTMLFormElement>('.upload-form form')!;
  const fill = (overrides: Partial<typeof fields> = {}) => act(() => {
    for (const [name, value] of Object.entries({ ...fields, ...overrides })) {
      const input = form().querySelector<HTMLInputElement>(`[name="${name}"]`)!;
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, value);
      input.dispatchEvent(new Event('input', { bubbles: true }));
    }
    const confirmed = form().querySelector<HTMLInputElement>('[name="platform_sharing_confirmed"]')!;
    if (!confirmed.checked) confirmed.click();
  });
  const select = async (file: File) => {
    await act(async () => {
      const input = form().querySelector<HTMLInputElement>('input[type="file"]')!;
      Object.defineProperty(input, 'files', { configurable: true, value: [file] });
      input.dispatchEvent(new Event('change', { bubbles: true }));
    });
  };
  const submit = async (count = 1) => act(async () => {
    for (let index = 0; index < count; index++) form().dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
  });
  await render();
  return { host, create, receive, render, start, form, fill, select, submit,
    model: () => model, close: async () => { await act(async () => root.unmount()); host.remove(); } };
}

it('批次选中即提示具体文件，移除问题文件时保留有效文件和提问', async () => {
  const view = await mount();
  try {
    await view.start();
    const valid = new File(['正文'], '保留.PDF');
    const large = new File(['x'], '超限.docx');
    Object.defineProperty(large, 'size', { value: 101 * 2 ** 20 });
    await act(async () => {
      view.model().setQuestion('请整理要点', 'all');
      view.model().selectFiles([valid, new File([], '空.xlsx'), new File(['x'], '格式.txt'), large]);
    });
    const notice = view.form().querySelector('[role=alert]')!;
    expect(notice.textContent).toContain('格式.txt：格式不受支持');
    expect(notice.textContent).toContain('空.xlsx：文件为空');
    expect(notice.textContent).toContain('超限.docx：单份文件不能超过');
    expect(notice.textContent).not.toContain(valid.name);
    await view.submit();
    expect(view.create).not.toHaveBeenCalled();
    await act(async () => notice.querySelector('button')!.click());
    expect(view.model().draft?.files).toEqual([valid]);
    expect(view.model().draft?.question).toBe('请整理要点');
    expect(view.form().querySelector('[role=alert]')).toBeNull();
  } finally { await view.close(); }
});

it('收起并重开上传表单后保留文件与公开声明草稿', async () => {
  const view = await mount();
  try {
    await view.start(); view.fill();
    const file = new File(['原正文'], '原文件.pdf'); await view.select(file);
    await act(async () => view.model().setPanelOpen(false));
    expect(view.form()).toBeNull();
    await act(async () => view.model().setPanelOpen(true));
    expect(view.model().draft?.files[0]).toBe(file);
    for (const [name, value] of Object.entries(fields))
      expect(view.form().querySelector<HTMLInputElement>(`[name="${name}"]`)!.value).toBe(value);
    expect(view.form().querySelector<HTMLInputElement>('[name="platform_sharing_confirmed"]')!.checked).toBe(true);
    expect(view.create).not.toHaveBeenCalled();
  } finally { await view.close(); }
});

it('期限懒加载期间重复提交仅发送一次，切空间并收起后仍按原快照提交且不重开侧栏', async () => {
  const conversion = await deferTimeInput(), view = await mount();
  const file = new File(['原资料正文'], '原资料.pdf', { type: 'application/pdf' });
  try {
    await view.start(source); await view.select(file); view.fill();
    await view.submit(2);
    await vi.waitFor(() => expect(conversion.loading()).toBe(true));
    expect(view.create).not.toHaveBeenCalled(); expect(view.model().busy).toBe(true);
    expect(view.form().querySelector('fieldset')!.disabled).toBe(true);
    const originalDraft = view.model().draft;
    await act(async () => view.model().closeDraft());
    expect(view.model().draft).toBe(originalDraft);
    view.fill({ evidence_location: 'fixture:后来变更的条款', provider_ref: '后来变更的提供方',
      content_owner_ref: '后来变更的负责人', rights_valid_from: '2027-01-01T09:00', rights_expires_at: '2030-01-01T09:00' });
    await view.select(new File(['其他内容'], '其他资料.pdf', { type: 'application/pdf' }));
    await view.render({ spaceRef: ref(2), revision: '99' });
    await view.start({ ...source, source_ref: ref(11), current_source_version_ref: ref(21) });
    expect(view.model().message).toContain('当前文件正在上传');
    await act(async () => view.model().setPanelOpen(false));
    await act(async () => { conversion.release(); await vi.dynamicImportSettled(); });
    expect(view.model().panelOpen).toBe(false);
    expect(view.create).toHaveBeenCalledTimes(1);
    expect(view.create.mock.calls[0]).toEqual([ref(1), expect.objectContaining({
      expected_access_revision: '1', filename: file.name, size_bytes: file.size,
      source_ref: source.source_ref, previous_source_version_ref: source.current_source_version_ref,
      source_label: source.source_label, source_classification: source.classification, relation_kind: 'replaces',
      public_rights: { basis_kind: 'publication_terms', evidence_digest: fields.evidence_digest,
        evidence_location: fields.evidence_location, provider_ref: fields.provider_ref, content_owner_ref: fields.content_owner_ref,
        rights_valid_from: '2026-01-01T01:00:00.000000Z', rights_valid_until: '2030-01-01T01:00:00.000000Z',
        rights_expires_at: '2029-01-01T01:00:00.000000Z', platform_sharing_confirmed: true }
    })]);
    expect(view.receive).toHaveBeenCalledExactlyOnceWith(ref(50), file, expect.objectContaining({ signal: expect.any(AbortSignal) }));
    expect(view.model().activities[0]).toMatchObject({ spaceRef: ref(1), upload: { state: 'accepted' } });
  } finally {
    await act(async () => { conversion.release(); await vi.dynamicImportSettled(); });
    await view.close();
  }
});

it('期限转换等待中卸载原上传，迟到转换不向新上传发起请求或释放其提交状态', async () => {
  // 在真实转换的返回处控制等待，避免并发动态导入被异步模块替身误判为递归加载。
  const original = publicRights.publicRightsFromForm;
  let release!: () => void;
  const pending = new Promise<void>(resolve => { release = resolve; });
  const conversions: ReturnType<typeof original>[] = [];
  const conversion = vi.spyOn(publicRights, 'publicRightsFromForm').mockImplementation(form => {
    const result = Promise.all([original(form), pending]).then(([value]) => value);
    conversions.push(result);
    return result;
  });
  const view = await mount();
  const nextFile = new File(['新上下文正文'], '新上传.pdf', { type: 'application/pdf' });
  try {
    await view.start(source); await view.select(new File(['旧正文'], '旧上传.pdf')); view.fill(); await view.submit();
    expect(conversion).toHaveBeenCalledTimes(1);
    await view.render({ spaceRef: ref(2), revision: '8' }, 'new-identity');
    await view.start(); await view.select(nextFile); view.fill({ content_owner_ref: '新上传负责人' }); await view.submit();
    expect(conversion).toHaveBeenCalledTimes(2);
    expect(view.model().draft?.error).toBe('');
    expect(view.model().busy).toBe(true); expect(view.create).not.toHaveBeenCalled();
    // 模块加载完成不等于转换完成；等待旧、新两次转换各自返回的 Promise。
    await act(async () => { release(); await Promise.all(conversions); });
    expect(view.create).toHaveBeenCalledTimes(1);
    expect(view.create.mock.calls[0]).toEqual([ref(2), expect.objectContaining({
      filename: nextFile.name, expected_access_revision: '8', relation_kind: 'initial',
      public_rights: expect.objectContaining({ content_owner_ref: '新上传负责人' })
    })]);
    expect(view.receive).toHaveBeenCalledExactlyOnceWith(ref(50), nextFile, expect.objectContaining({ signal: expect.any(AbortSignal) }));
    expect(view.model().activities[0]).toMatchObject({ spaceRef: ref(2), upload: { state: 'accepted' } });
  } finally {
    await act(async () => { release(); await Promise.all(conversions); });
    await view.close();
  }
});

it('公共期限转换拒绝歧义时刻后释放表单，修正原字段即可提交', async () => {
  const view = await mount();
  try {
    await view.start(); await view.select(new File(['正文'], '资料.pdf')); view.fill({ rights_valid_from: '1991-09-15T01:30' });
    await view.submit(); await act(async () => { await vi.dynamicImportSettled(); });
    expect(view.create).not.toHaveBeenCalled(); expect(view.model().busy).toBe(false);
    expect(view.host.querySelector('[role="alert"]')?.textContent).toContain('不是有效的上海时间');
    expect(view.form().querySelector('fieldset')!.disabled).toBe(false);
    view.fill(); await view.submit(); await act(async () => { await vi.dynamicImportSettled(); });
    expect(view.create).toHaveBeenCalledTimes(1); expect(view.receive).toHaveBeenCalledTimes(1);
    expect(view.host.textContent).toContain('等待分析');
  } finally { await view.close(); }
});
