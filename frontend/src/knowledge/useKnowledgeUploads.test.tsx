/** 用受控响应和时钟验证上传全链路、断线恢复及共享观察；不运行真实计时等待。 */
// @vitest-environment jsdom
import { act, StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { BusinessWorkbenchApiClient, BusinessWorkbenchApiError, type CatalogItem, type CatalogPage, type KnowledgeOperation, type UploadDetails,
  type UploadRequest, type UploadView } from '../api/client';
import { catalogFixture, fixtureRef as ref, sourceFixture, spaceFixture } from './catalog.test-support';
import { UploadForm } from '../materials/UploadForm';
import { KnowledgeUploads } from './KnowledgeUploads';
import type { KnowledgeUploadsModel } from './useKnowledgeUploads';
import { KnowledgeActivityProvider, UploadActivityPanel, UploadActivityTrigger, useActivityOperations, useActivityUploads } from './KnowledgeActivity';
import { useKnowledgeMutation } from './useKnowledgeMutation';
import { uploadActivityView, type UploadActivity } from './uploadActivity';

it('多选逐份交接，已保存的文件按原版本核对可问状态，失败件单独保留', async () => {
  const f = await fixture();
  try {
    let member = ref(19);
    const active = vi.spyOn(f.client, 'activeSources').mockImplementation(async space => ({
      space_ref: space, active_knowledge_version_ref: ref(30), observed_at: '2026-10-23T00:01:00Z',
      sources: [{ source_ref: ref(20), source_version_ref: member, rights_valid: true }],
      selected_sources: [{ source_ref: ref(20), current_source_version_ref: ref(21), source_label: 'good.pdf',
        state: 'readable', rights_state: 'confirmed', active_rights_state: 'confirmed', active_rights_valid: true }],
    }));
    await act(async () => f.model().start(spaceFixture({ space_ref: ref(1), access_revision: '2' })));
    f.create.mockRejectedValueOnce(new BusinessWorkbenchApiError('格式无效', 'upload_file_type_invalid', '', 422));
    f.receive.mockImplementationOnce(async () => { f.state('queued'); return f.detail(); });
    await act(async () => f.model().selectFiles([new File(['y'], 'good.pdf'), new File(['x'], 'bad.pdf')]));
    await act(async () => {
      const first = f.host.querySelector<HTMLSelectElement>('.upload-form select')!;
      first.value = '1';
      first.dispatchEvent(new Event('change', { bubbles: true }));
    });
    await act(async () => {
      f.host.querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
    });
    const [bad, good] = f.model().activities;
    expect(f.create.mock.calls.map(([, body]) => body.filename)).toEqual(['bad.pdf', 'good.pdf']);
    expect(bad.inputRejected).toBe(true);
    expect(good.request?.batch_ref).toBeTruthy();
    expect(bad.request?.batch_ref).toBe(good.request?.batch_ref);
    expect(bad.operationRef).not.toBe(good.operationRef);
    expect(good.upload?.state).toBe('queued');
    expect(good.file).toBeUndefined();
    expect(f.observe).not.toHaveBeenCalled();
    f.state('accepted');
    f.observe.mockImplementation(async reference => operation(reference, 'succeeded'));
    await act(async () => f.model().check(good.operationRef)); await f.tick(); await f.tick();
    expect(f.host.textContent).toContain('资料已保存，待核对预览');
    f.catalog.mockImplementation(async (view, _query, _signal, onPreview) => {
      onPreview?.('2026-10-23T00:01:00Z');
      return catalogFixture(view, { items: [{ source_ref: ref(20), source_version_ref: ref(21) }] });
    });
    await act(async () => f.model().check(good.operationRef));
    expect(f.model().activities.find(item => item.operationRef === good.operationRef)?.previewObservedAt)
      .toBe('2026-10-23T00:01:00Z');
    expect(f.host.textContent).toContain('未进入活动版本');
    expect(f.host.querySelector('.upload-card--ready .upload-state')?.textContent).toBe('可预览');
    member = ref(21);
    await f.tick(4_000);
    expect(active.mock.lastCall?.[1]).toEqual([ref(20)]);
    expect(f.host.querySelector('.upload-card--ready .upload-state')?.textContent).toBe('可问');
    expect(f.model().pendingActivities.map(file => file.operationRef)).toEqual([bad.operationRef]);
    await act(async () => f.model().closePanel());
    expect(f.model().activities.map(file => file.operationRef)).toEqual([bad.operationRef]);
    expect(f.create).toHaveBeenCalledTimes(2);
    expect(f.receive).toHaveBeenCalledOnce();
  } finally { await f.close(); }
});

it('普通操作回执显示容量等待，失去权限后隐藏文件状态', () => {
  const refId = ref(12);
  const activity: UploadActivity = { operationRef: refId, attempts: [refId], spaceRef: ref(1),
    transfer: 'received', busy: false, error: '', stale: false, denied: false, failures: 0 };
  const status = operation(refId);
  status.progress.reason_code = 'knowledge_storage_new_import_paused';
  const observed = { operation: status, lastConfirmedAt: null, checking: false, denied: false, unavailable: false, error: '' };
  expect(uploadActivityView(activity, observed)).toMatchObject({ title: '等待存储空间', action: undefined });
  expect(uploadActivityView(activity, { ...observed, denied: true }).title).toBe('当前无法查看这次上传');
});

it('同空间排队文件共享分页查询，排队期间不轮询文件详情', async () => {
  const f = await fixture();
  try {
    const receipts: UploadDetails[] = [];
    f.create.mockImplementation(async (space, request) => {
      const detail: UploadDetails = { upload_ref: ref(100 + receipts.length), operation_ref: request.operation_ref,
        space_ref: space, filename: request.filename, size_bytes: request.size_bytes, state: 'awaiting_content',
        expected_access_revision: '2', revision: 1, failure_code: null, content_digest: null,
        expires_at: '2100-01-01T00:00:00Z', request };
      receipts.push(detail); return detail;
    });
    const queued = (row: UploadDetails): UploadDetails => ({
      ...row, state: 'queued', content_digest: 'sha256:' + 'a'.repeat(64),
    });
    f.receive.mockImplementation(async reference => queued(receipts.find(row => row.upload_ref === reference)!));
    f.lookup.mockImplementation(async query => ({ items: (query?.afterRef ? receipts.slice(2) : receipts.slice(0, 2))
      .map(queued), next_after_ref: query?.afterRef ? null : receipts[1].upload_ref }));
    await act(async () => f.model().start(spaceFixture({ space_ref: ref(1), access_revision: '2' })));
    await act(async () => f.model().submit(['a','b','c'].map(name => new File([name], name + '.pdf')), async () => undefined));
    await f.tick(2_001);
    expect(f.lookup).toHaveBeenCalledTimes(2);
    expect(f.read).not.toHaveBeenCalled();
    expect(f.observe).not.toHaveBeenCalled();
  } finally { await f.close(); }
});

it('关闭空上传面板清理草稿；有文件的草稿可保留再显式放弃', async () => {
  const f = await fixture();
  try {
    await act(async () => f.model().start(spaceFixture({ space_ref: ref(1), access_revision: '2' })));
    await act(async () => f.model().closePanel());
    expect(f.model().draft).toBeNull(); expect(f.model().panelOpen).toBe(false);
    await act(async () => f.model().start(spaceFixture({ space_ref: ref(1), access_revision: '2' })));
    const file = new File(['kept'], 'draft.txt');
    await act(async () => f.model().selectFiles([file]));
    await act(async () => f.model().closePanel());
    expect(f.model().draft?.files[0]).toBe(file);
    await act(async () => f.model().closeDraft());
    expect(f.model().draft).toBeNull(); expect(f.create).not.toHaveBeenCalled();
  } finally { await f.close(); }
});

it.each(['failed_terminal', 'succeeded', 'preview'] as const)('进行中任务不能移除；%s 活动移除后旧读取不影响再次恢复', async state => {
  const f = await fixture(), previous = deferred<CatalogPage<'analysis'>>(), current = deferred<CatalogPage<'analysis'>>();
  let checking!: Promise<void>, analysisReads = 0;
  const read = f.catalog.getMockImplementation()!;
  const pendingRead = state === 'preview' ? 2 : 1;
  if (state !== 'failed_terminal') f.catalog.mockImplementation((view, ...args) => view !== 'analysis' ? read(view, ...args)
    : (++analysisReads < pendingRead ? read(view, ...args)
      : analysisReads === pendingRead ? previous.promise : current.promise) as ReturnType<typeof read>);
  try {
    await f.start(); await f.tick();
    const activity = f.model().activities[0];
    await act(async () => { f.model().closePanel(); f.model().dismissActivity(activity.operationRef); });
    expect(f.model().activities).toHaveLength(1);
    f.observe.mockImplementation(async reference => operation(reference, state === 'failed_terminal' ? state : 'succeeded'));
    if (state === 'preview') await act(async () => f.model().setPanelOpen(true));
    await act(async () => { checking = f.model().check(activity.operationRef); });
    if (state === 'preview') {
      expect(f.model().activities[0].savedVersionRef).toBe(ref(21));
      await act(async () => { checking = f.model().check(activity.operationRef); });
    } else expect(f.host.textContent).toContain('关闭提示');
    const completion = f.model().completion;
    await act(async () => state === 'preview' ? f.model().closePanel() : f.model().dismissActivity(activity.operationRef));
    expect(f.model().activities).toHaveLength(0);
    if (state !== 'failed_terminal') {
      expect(f.catalog.mock.calls.filter(([view]) => view === 'analysis').at(-1)?.[2]?.aborted).toBe(true);
      let restoring!: Promise<void>, secondCheck!: Promise<void>;
      await act(async () => { restoring = f.model().restoreRecent(f.detail()); }); await f.tick();
      expect(analysisReads).toBe(pendingRead + 1);
      const changes = { ...f.model().changes };
      await act(async () => {
        previous.resolve(catalogFixture('analysis', { items: [{ source_ref: ref(20), source_version_ref: ref(21) }] })); await checking;
      });
      expect(f.model().completion).toBe(completion);
      expect(f.model().changes).toEqual(changes);
      expect(f.model().activities[0].savedVersionRef).toBeUndefined();
      await act(async () => { secondCheck = f.model().check(activity.operationRef); });
      expect(analysisReads).toBe(pendingRead + 1);
      await act(async () => {
        current.resolve(catalogFixture('analysis', { items: [{ source_ref: ref(20), source_version_ref: ref(22) }] }));
        await Promise.all([restoring, secondCheck]);
      });
      expect(f.model().activities[0].savedVersionRef).toBe(ref(22));
      expect(f.model().completion).toBe(completion);
      await act(async () => f.model().closePanel());
      expect(f.model().activities).toHaveLength(0);
    }
    expect(JSON.parse(sessionStorage.getItem(`lyraflock-workbench-uploads:${encodeURIComponent(f.client.sessionAccount!)}`)!)).toEqual([]);
    await f.refresh(); expect(f.model().activities).toHaveLength(0);
    expect(f.create).toHaveBeenCalledOnce();
  } finally { await f.close(); }
});

function deferred<T>() {
  let resolve!: (value: T) => void, reject!: (reason: unknown) => void;
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}
function operation(reference: string, state: KnowledgeOperation['state'] = 'accepted'): KnowledgeOperation {
  return { operation_ref: reference, space_ref: ref(1), command_type: 'import_package.accept.v1', state,
    accepted_at: '2026-10-23T00:00:00Z', completed_at: null, failure_code: state === 'failed_terminal' ? 'pdf_encrypted' : null,
 development_evaluation: null, observed_at: '2026-10-23T00:00:01Z', result_digest: null,
    progress: { phase: state === 'succeeded' ? 'completed' : state.startsWith('failed') ? 'blocked' : 'queued',
      needs_refresh: state === 'accepted', next_action: state === 'failed_retryable' ? 'retry' : 'none', next_attempt_at: null, reason_code: null,
      evaluation_run_ref: null, task_types: [] } };
}
async function fixture(withPanel = false) {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] });
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.stubGlobal('BroadcastChannel', class { onmessage = null; postMessage() {} close() {} });
  let account = 'uploader';
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ account_ref: account, authorization_revision: 1,
    csrf_header: 'X-Workbench-CSRF', csrf_token: 'test-protection', role: 'member' }))));
  const client = new BusinessWorkbenchApiClient(); await client.session();
  let body!: UploadRequest, state: UploadView['state'] = 'awaiting_content';
  const detail = (): UploadDetails => ({ upload_ref: ref(50), operation_ref: body.operation_ref, space_ref: ref(1),
    filename: body.filename, size_bytes: body.size_bytes, state, expected_access_revision: '2', revision: 1,
    failure_code: null, content_digest: state === 'awaiting_content' || state === 'receiving' ? null : 'sha256:' + 'a'.repeat(64),
    expires_at: '2100-01-01T00:00:00Z', request: body });
  const create = vi.spyOn(client, 'createUpload').mockImplementation(async (_space, value) => { body = value; return detail(); });
  const read = vi.spyOn(client, 'upload').mockImplementation(async () => detail());
  const lookup = vi.spyOn(client, 'uploads').mockImplementation(async () => ({ items: [detail()], next_after_ref: null }));
  const receive = vi.spyOn(client, 'receiveUpload').mockImplementation(async () => { state = 'accepted'; return detail(); });
  const submit = vi.spyOn(client, 'submitUpload').mockImplementation(async () => { state = 'accepted'; return detail(); });
  const observe = vi.spyOn(client, 'knowledgeOperation').mockImplementation(async reference => operation(reference));
  const catalog = vi.spyOn(client, 'catalog').mockImplementation(async view => catalogFixture(view, {
    items: view === 'space' ? [spaceFixture({ space_ref: ref(1), access_revision: '2' })]
      : view === 'analysis' ? [{ source_ref: ref(20), source_version_ref: ref(21) }] : [] }));
  const host = document.createElement('div'); document.body.append(host); let root = createRoot(host);
  const openProcessing = vi.fn();
  let model!: KnowledgeUploadsModel;
  let management!: ReturnType<typeof useKnowledgeMutation>;
  function Harness() {
    const operations = useActivityOperations();
    model = useActivityUploads();
    management = useKnowledgeMutation(client, 'management', { operationObserver: operations,
      onAccepted: async () => {}, onError: () => {}, onRejected: async () => {}, onStorageFailure: () => {} });
    if (withPanel) return <><UploadActivityTrigger /><UploadActivityPanel onOpenProcessing={openProcessing} /></>;
    return <><UploadForm key={model.draft?.sequence} model={model} /><KnowledgeUploads model={model} onOpenProcessing={openProcessing} /></>;
  }
  const render = () => act(async () => root.render(<StrictMode><KnowledgeActivityProvider key={client.sessionGeneration} client={client}>
    <Harness /></KnowledgeActivityProvider></StrictMode>));
  await render();
  if (withPanel) {
    const dialog = host.querySelector('dialog')!;
    Object.defineProperties(dialog, {
      showModal: { value: () => { dialog.open = true; } }, close: { value: () => { dialog.open = false; } },
    });
  }
  const start = async (source?: CatalogItem<'sources'>) => {
    await act(async () => model.start(spaceFixture({ space_ref: ref(1), access_revision: '2' }), source));
    await act(async () => { void model.submit([new File(['fixture-content'], '敏感文件名.pdf')], async () => undefined); });
  };
  return { client, host, model: () => model, management: () => management, create, read, lookup, receive, submit, observe, catalog, detail, start, openProcessing,
    state: (next: UploadView['state']) => { state = next; },
    tick: (ms = 0) => act(async () => vi.advanceTimersByTimeAsync(ms)),
    async refresh() { await act(async () => root.unmount()); root = createRoot(host); await render(); },
    async switchAccount() { account = 'other-uploader'; await client.session(); await render(); },
    close: async () => { await act(async () => root.unmount()); host.remove(); } };
}
afterEach(() => { sessionStorage.clear(); vi.useRealTimers(); vi.restoreAllMocks(); vi.unstubAllGlobals(); });

it('指定文件提问复用同一会话和幂等键，全部文件与问题都有回执后才允许关页', async () => {
  const f = await fixture(true), second = deferred<void>(), third = deferred<void>();
  const files = ['指定.pdf', '补充.pdf', '调度.docx', '台账.xlsx'].map((name, i) => new File(['内容'.repeat(i + 1)], name));
  const transfer = [files[0], files[3], files[2], files[1]];
  const conversation = 'upload-question-conversation';
  const create = vi.spyOn(f.client, 'createConversation').mockResolvedValue({
    conversation_id: conversation, audit_ref: 'audit', context_snapshot_ref: 'context', context_snapshot_hash: 'h'.repeat(43),
  });
  const send = vi.spyOn(f.client, 'sendUploadQuestion').mockRejectedValueOnce(new TypeError('接收响应时断线'));
  const submission = vi.spyOn(f.client, 'readConversation').mockResolvedValue({ conversation_id: conversation,
    context_snapshot_ref: 'context', context_snapshot_hash: 'hash', audit_ref: 'audit', message_limit: 1,
    messages_has_more: false, next_before_message_id: null, messages: [],
    submission: { status: 'completed', user_message_id: 'question', assistant_message_id: 'handoff',
      accepted_at: '2026-10-23T00:00:00Z' } });
  f.receive.mockImplementation(async (_ref, file) => {
    const index = transfer.indexOf(file);
    const upload = await f.create.mock.results[index].value;
    if (index === 1) await second.promise;
    if (index === 2) await third.promise;
    return { ...upload, state: 'queued', content_digest: 'sha256:' + 'a'.repeat(64) };
  });
  try {
    await act(async () => f.model().start(spaceFixture({ space_ref: ref(1), access_revision: '2' })));
    await act(async () => f.model().setQuestion('设计批复采用哪项指标？', 'one'));
    await act(async () => f.model().closePanel());
    expect(f.model().draft?.question).toContain('设计批复');
    await act(async () => f.model().setPanelOpen(true));
    await act(async () => {
      void f.model().submit(files, async () => undefined);
    });
    const pending = f.model().questions.items[0];
    expect(pending.phase).toBe('unconfirmed');
    expect(f.receive.mock.calls.map(call => call[1].name)).toEqual(transfer.slice(0, 3).map(file => file.name));
    expect(send.mock.calls[0].slice(0, 4)).toEqual([conversation, '设计批复采用哪项指标？', pending.key,
      { target: 'one', operation_refs: [f.create.mock.calls[0][1].operation_ref] }]);
    await act(async () => f.model().questions.retry(pending));
    expect(submission).toHaveBeenCalledWith(conversation, undefined, pending.key, expect.any(AbortSignal), 1);
    expect(f.model().questions.items[0]).toMatchObject({ phase: 'saved', text: '', conversationId: conversation });
    await act(async () => third.resolve());
    expect(f.receive.mock.calls.map(call => call[1].name)).toEqual(transfer.map(file => file.name));
    expect(f.create.mock.calls.map(([, body]) => body.batch_position)).toEqual([0, 3, 2, 1]);
    expect(f.model().questions.items[0].phase).toBe('saved');
    expect(f.host.textContent).toContain('指定文件和问题已保存，本批还有文件未确认接收');
    expect(f.host.textContent).not.toContain('可以关闭页面');
    await act(async () => second.resolve());
    expect(f.host.textContent).toContain('可以关闭页面');
    f.lookup.mockResolvedValue({ items: f.model().activities.map(file => file.upload!), next_after_ref: null });
    await f.tick(5_000);
    expect(f.model().panelOpen).toBe(false);
    expect(f.model().questions.items[0].conversationId).toBe(conversation);
    expect(create).toHaveBeenCalledOnce();
    expect(send).toHaveBeenCalledOnce();
  } finally { await f.close(); }
});

it.each(['one', 'all'] as const)('修正批中失败的余件保留原位置，提问范围 %s 继续绑定原操作', async target => {
  const f = await fixture(true), uploads = new Map<string, UploadDetails>();
  const conversation = 'original-question';
  vi.spyOn(f.client, 'createConversation').mockResolvedValue({ conversation_id: conversation, audit_ref: 'audit',
    context_snapshot_ref: 'context', context_snapshot_hash: 'h'.repeat(43) });
  const send = vi.spyOn(f.client, 'sendUploadQuestion').mockResolvedValue({ conversation_id: conversation,
    message_id: 'message', finish_reason: 'task_handoff', display: { cards: [
      { card_ref: 'card', title: '任务', text: '查看状态', task_ref: 'task', task_round_number: 1 }] } });
  f.create.mockImplementation(async (space, request) => {
    if (request.filename === '待修正.pdf') throw new BusinessWorkbenchApiError('资料信息不符合要求', 'REQUEST_FIELD_INVALID', '', 400);
    const value: UploadDetails = { request, operation_ref: request.operation_ref, upload_ref: ref(100 + uploads.size),
      space_ref: space, filename: request.filename, size_bytes: request.size_bytes, state: 'awaiting_content',
      expected_access_revision: '2', revision: 1, failure_code: null, content_digest: null, expires_at: '2100-01-01T00:00:00Z' };
    uploads.set(value.upload_ref, value);
    return value;
  });
  f.receive.mockImplementation(async reference => ({ ...uploads.get(reference)!, state: 'queued',
    content_digest: 'sha256:' + 'a'.repeat(64) }));
  try {
    await act(async () => f.model().start(spaceFixture({ space_ref: ref(1), access_revision: '2' })));
    await act(async () => f.model().setQuestion('这些资料的结论是什么？', target));
    await act(async () => f.model().submit([new File(['正文'], '首份.pdf'), new File(['待核对'], '待修正.pdf'),
      new File(['附录'], '第三份.docx')], async () => undefined));
    expect(f.host.textContent).not.toContain('可以关闭页面');
    const original = f.create.mock.calls.map(([, request]) => request).find(request => request.batch_position === 1)!;
    await act(async () => f.model().resume(original.operation_ref, true));
    await act(async () => f.model().submit([new File(['修正正文'], '第二份.pdf')], async () => undefined));
    const corrected = f.create.mock.calls.at(-1)![1];
    expect(corrected.operation_ref).not.toBe(original.operation_ref);
    expect(corrected).toMatchObject({ batch_ref: original.batch_ref, batch_position: 1, batch_size: 3 });
    if (target === 'one') {
      expect(send).toHaveBeenCalledOnce();
      expect(send.mock.calls[0][3].operation_refs).toEqual([f.create.mock.calls[0][1].operation_ref]);
      expect(f.host.textContent).toContain('可以关闭页面');
    } else {
      expect(send).not.toHaveBeenCalled();
      expect(f.model().questions.items[0].selection.operation_refs).toContain(original.operation_ref);
      expect(f.host.textContent).toContain('指定文件未能用于本次提问，问题尚未提交');
      expect(f.host.textContent).not.toContain('可以关闭页面');
    }
  } finally { await f.close(); }
});

it('跨批次核对关页提示，收起文件后仍能核对原问题', async () => {
  const f = await fixture(true), space = spaceFixture({ space_ref: ref(1), access_revision: '2' });
  const conversation = 'question-conversation';
  vi.spyOn(f.client, 'createConversation').mockResolvedValue({
    conversation_id: conversation, audit_ref: 'audit', context_snapshot_ref: 'context', context_snapshot_hash: 'h'.repeat(43),
  });
  const send = vi.spyOn(f.client, 'sendUploadQuestion').mockResolvedValue({ conversation_id: conversation,
    message_id: 'message', finish_reason: 'task_handoff',
    display: { cards: [{ card_ref: 'card', title: '任务', text: '查看状态', task_ref: 'task', task_round_number: 1 }] } });
  const saved = { conversation_id: conversation, context_snapshot_ref: 'context', context_snapshot_hash: 'hash',
    audit_ref: 'audit', message_limit: 1, messages_has_more: false, next_before_message_id: null, messages: [],
    submission: { status: 'completed' as const, user_message_id: 'question', assistant_message_id: 'handoff',
      accepted_at: '2026-10-23T00:00:00Z' } };
  const submission = vi.spyOn(f.client, 'readConversation').mockResolvedValue(saved);
  f.receive.mockImplementation(async () => ({ ...f.detail(), state: 'accepted', content_digest: 'sha256:' + 'a'.repeat(64) }));
  f.observe.mockImplementation(async reference => operation(reference, 'failed_terminal'));
  const upload = async (filename: string) => {
    await act(async () => f.model().setQuestion(filename + ' 有什么结论？', 'one'));
    await act(async () => f.model().submit([new File(['内容'], filename)], async () => undefined));
  };
  const click = async (label: string) => {
    const button = [...f.host.querySelectorAll('button')].find(value => value.textContent === label);
    expect(button).toBeDefined();
    await act(async () => button!.click());
  };
  try {
    await act(async () => f.model().start(space));
    await upload('首批.pdf');
    expect(f.host.textContent).toContain('可以关闭页面');
    await act(async () => f.model().start(space));
    expect(f.host.textContent).not.toContain('可以关闭页面');
    send.mockRejectedValueOnce(new TypeError('接收响应时断线'));
    await upload('次批.pdf');
    expect(f.host.textContent).toContain('问题的保存回执尚未确认');
    expect(f.host.textContent).toContain('本次文件和问题已保存');
    expect(f.host.textContent).not.toContain('可以关闭页面');
    for (const { operationRef } of f.model().activities) {
      await act(async () => { await f.model().operations.read(operationRef, space.space_ref); });
      await act(async () => f.model().dismissActivity(operationRef));
    }
    expect(f.model().activities).toHaveLength(0);
    await act(async () => f.model().closePanel());
    const trigger = f.host.querySelector<HTMLButtonElement>('button[aria-controls="upload-activity-panel"]');
    expect(trigger).toBeTruthy();
    await act(async () => trigger!.click());
    await click('核对原问题');
    expect(submission.mock.calls[0].slice(0, 3)).toEqual([conversation, undefined, send.mock.calls[1][2]]);
    expect(send).toHaveBeenCalledTimes(2);
    expect(f.host.textContent?.match(/可以关闭页面/g)).toHaveLength(1);
    expect(f.host.querySelectorAll('a[href*="question-conversation"]')).toHaveLength(1);
    await act(async () => f.model().closePanel());
    expect(f.host.querySelector('.upload-tray-trigger')).toBeNull();
    expect(f.host.querySelector('button[aria-label="上传通知"]')?.getAttribute('aria-expanded')).toBe('false');
    await act(async () => f.model().start(space));
    f.create.mockRejectedValueOnce(new BusinessWorkbenchApiError('格式无效', 'upload_file_type_invalid', '', 422));
    await upload('拒收.pdf');
    expect(f.host.textContent).toContain('指定文件未能用于本次提问，问题尚未提交');
    expect(f.host.textContent).not.toContain('可以关闭页面');
    await click('放弃未提交的问题');
    expect(send).toHaveBeenCalledTimes(2);
    await act(async () => f.model().start(space));
    await upload('拒收.pdf');
    expect(f.model().activities.some(activity => activity.inputRejected)).toBe(true);
    expect(f.host.textContent).toContain('文件和问题已保存，可以关闭页面');
    await act(async () => f.model().closePanel());
    await act(async () => f.model().start(space));
    send.mockRejectedValueOnce(new BusinessWorkbenchApiError('任务暂不可见', 'TASK_NOT_FOUND', '', 404));
    submission.mockRejectedValueOnce(new BusinessWorkbenchApiError('会话不可见', 'CONVERSATION_NOT_FOUND', '', 404));
    await upload('待核对.pdf');
    await click('核对原问题');
    expect(f.host.textContent).toContain('原会话已不可用');
    expect(f.host.textContent).not.toContain('可以关闭页面');
    await click('收起提示');
    expect(f.model().questions.items.map(item => item.phase)).toEqual(['saved']);
    const onSaved = vi.fn(), options = { interaction: { kind: 'new_task' as const, expected_control_version: 'old-control' },
      mcp: { plugin_ids: ['original-service'] } };
    await act(async () => f.model().start(space, null, { question: '原目标问题',
      conversation: { id: conversation, options, onSaved } }));
    send.mockRejectedValueOnce(new BusinessWorkbenchApiError('当前任务已变化', 'TASK_CONFLICT', '', 409));
    submission.mockResolvedValueOnce({ ...saved, submission: null });
    await upload('目标已变.pdf');
    const original = f.model().questions.items.at(-1)!;
    const sent = send.mock.calls.length;
    expect(original).toMatchObject({ phase: 'unconfirmed', text: '目标已变.pdf 有什么结论？', options });
    expect(send.mock.calls.at(-1)?.[5]).toEqual(options);
    expect(submission.mock.calls.at(-1)?.slice(0, 3)).toEqual([conversation, undefined, original.key]);
    await act(async () => f.model().questions.dismiss(original));
    expect(f.model().questions.items).toContain(original);
    const files = f.model().activities.map(item => item.operationRef);
    submission.mockResolvedValueOnce({ ...saved, submission: { ...saved.submission, status: 'failed', assistant_message_id: null } });
    await click('核对原问题');
    expect(f.model().questions.items.at(-1)?.phase).toBe('unconfirmed');
    submission.mockResolvedValueOnce({ ...saved, submission: { ...saved.submission,
      status: 'failed', user_message_id: null, assistant_message_id: null } });
    await click('核对原问题');
    expect(f.model().questions.items.at(-1)).toMatchObject({ ...original, phase: 'not_admitted' });
    expect(onSaved).not.toHaveBeenCalled();
    expect(f.host.textContent).toContain('目标已变.pdf 有什么结论？');
    expect(f.host.querySelector('button[aria-label="复制原问题"]')).not.toBeNull();
    await click('结束此问题提交');
    expect(f.model().questions.items.some(item => item.key === original.key)).toBe(false);
    expect(f.model().activities.map(item => item.operationRef)).toEqual(files);
    expect(send).toHaveBeenCalledTimes(sent);
  } finally { await f.close(); }
});

it('同卡展示传输与分析，完成提示五秒后退出且不再观察历史', async () => {
  const f = await fixture(), transfer = deferred<UploadView>();
  f.receive.mockReturnValue(transfer.promise);
  try {
    const originalHash = window.location.hash;
    await f.start();
    const onProgress = f.receive.mock.calls[0][2]!.onProgress!;
    await act(async () => onProgress({ loadedBytes: 7, totalBytes: 14, sent: false }));
    expect(f.host.querySelector('progress')?.getAttribute('value')).toBe('50');
    await act(async () => onProgress({ loadedBytes: 14, totalBytes: 14, sent: false }));
    expect(f.host.textContent).toContain('文件已发送，正在确认接收');
    expect(f.host.querySelector('progress')).toBeNull();
    expect(f.observe).not.toHaveBeenCalled();
    f.state('accepted'); await act(async () => transfer.resolve(f.detail()));
    expect(f.host.textContent).toContain('等待分析');
    expect(f.observe).toHaveBeenCalledTimes(1);
    f.observe.mockImplementation(async reference => operation(reference, 'succeeded'));
    await f.tick(2_000); await f.tick();
    expect(f.model().completion).toBe(1);
    expect(f.model().needsAttention).toBe(false);
    expect(sessionStorage.getItem('lyraflock-workbench-uploads:uploader%3A1')).toBe('[]');
    expect(window.location.hash).toBe(originalHash);
    await f.tick(4_999); expect(f.model().panelOpen).toBe(true);
    await f.tick(1); expect(f.model().completion).toBe(0);
    expect(f.model().panelOpen).toBe(false); expect(f.model().activities).toEqual([]);
    const reads = f.observe.mock.calls.length; await f.tick(30_000); expect(f.observe).toHaveBeenCalledTimes(reads);
  } finally { await f.close(); }
});

it.each(['create', 'content', 'handoff'] as const)('%s 上传恢复保留正确身份，已收全的正文不重传', async lost => {
  const f = await fixture();
  try {
    if (lost === 'create') {
      const original = f.create.getMockImplementation()!;
      f.create.mockImplementationOnce(BusinessWorkbenchApiClient.prototype.createUpload.bind(f.client));
      const transport = vi.fn(async () => new Response(JSON.stringify({ success: false, data: null,
        error: { code: 'REQUEST_FIELD_INVALID', message: '请求字段不符合契约', details: null },
        trace_id: `trc_${'a'.repeat(32)}`, timestamp: '2026-10-29T00:00:00Z' }),
        { status: 400, headers: { 'Content-Type': 'application/json' } }));
      vi.stubGlobal('fetch', transport);
      const chooseAndSubmit = async (file: File) => {
        const input = f.host.querySelector<HTMLInputElement>('.upload-form input[type="file"]')!;
        await act(async () => {
          Object.defineProperty(input, 'files', { value: [file] });
          input.dispatchEvent(new Event('change', { bubbles: true }));
        });
        await act(async () => f.host.querySelector<HTMLFormElement>('.upload-form form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true })));
      };
      await act(async () => f.model().start(spaceFixture({ space_ref: ref(1), access_revision: '2' })));
      await chooseAndSubmit(new File(['x'], 'rejected.pdf')); await f.tick();
      const rejected = f.model().activities[0].operationRef;
      expect(f.create.mock.calls[0][1]).toMatchObject({ filename: 'rejected.pdf', size_bytes: 1 });
      expect(transport).toHaveBeenCalledTimes(1);
      expect(f.lookup).not.toHaveBeenCalled(); expect(f.receive).not.toHaveBeenCalled();
      expect(f.submit).not.toHaveBeenCalled();
      expect(f.host.textContent).toContain('资料信息未被接受');
      const replace = [...f.host.querySelectorAll<HTMLButtonElement>('button')]
        .find(button => button.textContent === '修正后重新上传')!;
      await act(async () => replace.click());
      expect(f.model().draft).toMatchObject({ scope: { space_ref: ref(1) }, files: [] });
      expect(f.model().draft?.activityRef).toBeUndefined();
      f.create.mockImplementationOnce(async (...args) => { await original(...args); throw new TypeError('断线'); });
      await chooseAndSubmit(new File(['fixture-content'], '修正后的资料.pdf'));
      expect(f.model().activities.at(-1)!.operationRef).not.toBe(rejected);
    } else {
      f.receive.mockImplementationOnce(async () => {
        f.state(lost === 'content' ? 'accepted' : 'ready_to_accept'); throw new TypeError('断线');
      });
      await f.start();
    }
    await f.tick();
    const activity = f.model().activities.at(-1)!;
    expect(f.create).toHaveBeenCalledTimes(lost === 'create' ? 2 : 1);
    if (lost === 'create') {
      expect(f.lookup).toHaveBeenCalledWith({ operationRef: activity.operationRef, spaceRef: ref(1) }, expect.any(AbortSignal));
      await act(async () => f.model().resume(activity.operationRef));
      expect(f.receive).toHaveBeenCalledTimes(1);
    } else if (lost === 'handoff') {
      await act(async () => f.model().transmit(activity.operationRef));
      expect(f.submit).toHaveBeenCalledTimes(1); expect(f.receive).toHaveBeenCalledTimes(1);
    } else { expect(f.receive).toHaveBeenCalledTimes(1); expect(f.submit).not.toHaveBeenCalled(); }
    expect(f.model().activities.at(-1)!.upload?.state).toBe('accepted');
    expect(f.model().activities.at(-1)!.attempts).toEqual([activity.operationRef]);
  } finally { await f.close(); }
});

it('从原上传回执恢复勘误对象，换版后须重新选择更新目标', async () => {
  const f = await fixture(), source = sourceFixture({ source_ref: ref(20), current_source_version_ref: ref(21) });
  try {
    await f.start(source);
    const initial = f.detail();
    const restored = { ...initial, request: { ...initial.request, relation_kind: 'corrects' as const, batch_ref: ref(78) } };
    const response = deferred<UploadDetails>();
    f.read.mockReturnValueOnce(response.promise);
    f.catalog.mockImplementation(async view => catalogFixture(view, { items: view === 'source' ? [source]
      : [spaceFixture({ space_ref: ref(1), access_revision: '2' })] }));
    await f.refresh();
    await f.tick();
    const key = initial.operation_ref;
    await act(async () => { void f.model().resume(key, true); });
    expect(f.model().draft).toBeNull();
    await act(async () => response.resolve(restored));
    expect(f.read).toHaveBeenCalledOnce();
    expect(f.model().draft?.source?.source_ref).toBe(source.source_ref);
    await act(async () => f.model().submit([new File(['修正正文'], '修订.pdf')], async () => undefined));
    const corrected = f.create.mock.calls.at(-1)![1];
    expect(corrected).toMatchObject({ relation_kind: 'corrects', source_ref: source.source_ref,
      previous_source_version_ref: ref(21), batch_ref: ref(78) });
    expect(corrected.batch_position).toBeUndefined(); expect(corrected.batch_size).toBeUndefined();
    f.catalog.mockImplementation(async view => catalogFixture(view, { items: view === 'source'
      ? [{ ...source, current_source_version_ref: ref(22) }] : [spaceFixture({ space_ref: ref(1), access_revision: '2' })] }));
    await act(async () => f.model().resume(corrected.operation_ref, true));
    expect(f.model().draft).toBeNull(); expect(f.model().message).toContain('原资料已经换版');
    expect(f.create).toHaveBeenCalledTimes(2);
  } finally { await f.close(); }
});

it('刷新只恢复引用并重新授权，原 File 和迟到传输不能进入新会话', async () => {
  const f = await fixture(), oldTransfer = deferred<UploadView>();
  f.receive.mockReturnValueOnce(oldTransfer.promise);
  try {
    await f.start(); const original = f.model().activities[0].operationRef;
    const storageKey = `lyraflock-workbench-uploads:${encodeURIComponent('uploader:1')}`;
    const saved = sessionStorage.getItem(storageKey)!;
    expect(saved).toContain(original); expect(saved).not.toContain('敏感文件名'); expect(saved).not.toContain('test-protection');
    // 浏览器可能保留旧版缓存的来源引用，恢复只能认本次上传。
    sessionStorage.setItem(storageKey, JSON.stringify([{ ...JSON.parse(saved)[0], existingSourceRef: ref(90) }]));
    f.state('awaiting_content'); await f.refresh(); await f.tick();
    expect(f.model().activities[0].file).toBeUndefined(); expect(f.host.textContent).toContain('请选择原文件继续上传');
    expect(f.catalog.mock.calls.some(([view]) => view === 'source')).toBe(false);
    expect(f.receive).toHaveBeenCalledTimes(1);
    await f.switchAccount(); expect(f.model().activities).toEqual([]);
    f.state('accepted'); await act(async () => oldTransfer.resolve(f.detail()));
    expect(f.model().activities).toEqual([]); expect(f.host.textContent).not.toContain('敏感文件名');
  } finally { await f.close(); }
});

it('另一窗口已重试成功时，上传卡保留原失败并进入服务端确认的后续尝试', async () => {
  const f = await fixture();
  const mutation = vi.spyOn(f.client, 'knowledgeMutation');
  f.observe.mockImplementation(async reference => ({ ...operation(reference, 'failed_retryable'),
    progress: { ...operation(reference).progress, phase: 'completed', needs_refresh: false, next_action: 'none',
      retry_successor: { operation_ref: ref(88), state: 'succeeded' } } }));
  try {
    await f.start(); const activity = f.model().activities[0];
    expect(f.host.textContent).toContain('本次失败，后续重试已成功');
    expect(f.host.textContent).not.toContain('重新分析');
    const link = [...f.host.querySelectorAll<HTMLButtonElement>('button')].find(button => button.textContent === '查看后续重试')!;
    await act(async () => link.click());
    expect(f.openProcessing).toHaveBeenCalledWith(ref(1), ref(88));
    await act(async () => f.model().retry(activity.operationRef));
    expect(mutation).not.toHaveBeenCalled();
    expect(f.model().activities[0].attempts).toEqual([activity.operationRef]);
  } finally { await f.close(); }
});

it.each(['accepted', 'not_found'] as const)('重新分析先保存新旧关联，回执丢失仅对账原重试 %s，不提前把未提交操作当作撤权', async outcome => {
  const f = await fixture(), retried = deferred<KnowledgeOperation>();
  let nextRef = '';
  const mutation = vi.spyOn(f.client, 'knowledgeMutation').mockImplementation(async (_name, _params, body) => {
    nextRef = body.operation_ref; return retried.promise;
  });
  f.observe.mockImplementation(async reference => {
    if (reference !== nextRef) return operation(reference, 'failed_retryable');
    if (outcome === 'not_found') throw new BusinessWorkbenchApiError('尚未受理', 'not_found', '', 404);
    return operation(reference, 'succeeded');
  });
  try {
    await f.start(); const activity = f.model().activities[0];
    await act(async () => { void f.model().retry(activity.operationRef); });
    expect(mutation).toHaveBeenCalledTimes(1); expect(nextRef).not.toBe(activity.operationRef);
    expect(f.observe.mock.calls.some(([reference]) => reference === nextRef)).toBe(false);
    expect(f.model().activities[0].attempts).toEqual([activity.operationRef, nextRef]);
    await act(async () => retried.reject(new TypeError('回执丢失')));
    await f.tick(4_000); await f.tick();
    if (outcome === 'not_found') {
      expect(f.model().activities[0].denied).toBe(true);
      expect(f.model().activities[0].retrySubmission).toBe('resend');
      await act(async () => f.model().check(activity.operationRef));
      const reads = f.observe.mock.calls.length;
      await f.tick(8_000);
      expect(f.observe).toHaveBeenCalledTimes(reads);
      expect(f.model().activities[0].nextCheckAt).toBeUndefined();
      expect(f.model().activities[0].attempts).toEqual([activity.operationRef, nextRef]);
      expect(f.management().pending?.body.operation_ref).toBe(nextRef);
    } else {
      expect(f.model().pendingActivities).toEqual([]);
      expect(f.model().completion).toBe(1);
    }
    expect(mutation).toHaveBeenCalledTimes(1);
  } finally { await f.close(); }
});

it.each(['进度观察', '处理记录暂缺', '选择原文件', '空间不可见', '原资料不可见'] as const)('%s 不再可见时清除上传私有信息，恢复后经服务端核对结果', async origin => {
  const f = await fixture();
  const observing = origin === '进度观察' || origin === '处理记录暂缺';
  let release: (() => void) | undefined;
  try {
    if (!observing) f.receive.mockRejectedValueOnce(new TypeError('传输中断'));
    await f.start(origin === '原资料不可见' ? sourceFixture({}) : undefined);
    const original = f.model().activities[0].operationRef;
    if (!observing) {
      await f.refresh(); await f.tick();
      const select = () => [...f.host.querySelectorAll<HTMLButtonElement>('button')]
        .find(button => button.textContent === '选择原文件')!;
      f.catalog.mockRejectedValueOnce(new BusinessWorkbenchApiError('暂时无法读取', 'unavailable', '', 503));
      await act(async () => select().click());
      expect(f.model().draft).toBeNull();
      expect(f.model().activities[0].request).toBeDefined();
      expect(f.host.textContent).toContain('敏感文件名');
      if (origin === '空间不可见') f.catalog.mockResolvedValueOnce(catalogFixture('space', { items: [] }));
      else if (origin === '原资料不可见') {
        f.catalog.mockResolvedValueOnce(catalogFixture('space', { items: [spaceFixture({})] }));
        f.catalog.mockResolvedValueOnce(catalogFixture('source', { items: [] }));
      } else f.catalog.mockRejectedValueOnce(new BusinessWorkbenchApiError('不可访问', 'forbidden', '', 403));
      await act(async () => select().click());
      expect(f.observe).not.toHaveBeenCalled();
    } else {
      if (origin === '处理记录暂缺') {
        release = f.model().operations.retain(original, ref(1));
        f.observe.mockRejectedValueOnce(new BusinessWorkbenchApiError('未找到', 'not_found', '', 404));
      } else f.observe.mockRejectedValueOnce(new BusinessWorkbenchApiError('不可访问', 'forbidden', '', 403));
      await f.tick(2_000);
      if (origin === '处理记录暂缺') expect(f.host.textContent).toContain('暂时无法核对处理记录');
    }
    expect(f.host.textContent).not.toContain('敏感文件名');
    expect(f.model().activities[0].request).toBeUndefined();
    expect(f.model().activities[0].scope).toBeUndefined();
    expect(f.model().activities[0].upload).toBeUndefined();
    expect(f.model().activities[0].denied).toBe(true);
    expect(f.model().activities[0].operationRef).toBe(original);
    expect(f.model().draft).toBeNull();
    f.state('accepted');
    f.observe.mockImplementation(async reference => operation(reference, 'succeeded'));
    await act(async () => f.model().check(original)); await f.tick();
    expect(f.model().pendingActivities).toEqual([]);
    expect(f.catalog).toHaveBeenCalledWith('space', { space_ref: ref(1) }, expect.any(AbortSignal));
    expect(f.model().completion).toBe(observing ? 1 : 0);
  } finally { release?.(); await f.close(); }
});

it('进度失联保留上次状态，终止文件失败不出现重新分析，歧义结果等待核对', async () => {
  const f = await fixture();
  try {
    await f.start(); const original = f.model().activities[0].operationRef;
    f.observe.mockRejectedValueOnce(new TypeError('进度读取断线'));
    await f.tick(2_000);
    expect(f.host.textContent).toContain('暂时无法更新进度');
    expect(f.model().operations.snapshot(original).operation?.state).toBe('accepted');
    f.observe.mockImplementation(async reference => operation(reference, 'failed_terminal'));
    await act(async () => f.model().check(original));
    expect(f.host.textContent).toContain('选择修正后的文件');
    expect([...f.host.querySelectorAll('button')].some(value => value.textContent === '重新分析')).toBe(false);
    f.catalog.mockImplementation(async view => catalogFixture(view, { items: view === 'analysis'
      ? [{ source_ref: ref(20), source_version_ref: ref(21) }, { source_ref: ref(20), source_version_ref: ref(22) }] : [] }));
    f.observe.mockImplementation(async reference => operation(reference, 'succeeded'));
    await act(async () => f.model().check(original)); await f.tick();
    expect(f.host.textContent).toContain('多个资料版本'); expect(f.host.querySelector('a')).toBeNull();
  } finally { await f.close(); }
});

it('观察失败按 4、8、15、30 秒退避，联网唤醒合并读取且按服务端时间恢复阻断操作', async () => {
  const f = await fixture();
  let release = () => {};
  try {
    f.observe.mockRejectedValue(new TypeError('offline'));
    await act(async () => { release = f.model().operations.retain(ref(60), ref(1)); });
    let count = 1;
    for (const delay of [4_000, 8_000, 15_000, 30_000]) {
      await f.tick(delay - 1); expect(f.observe).toHaveBeenCalledTimes(count);
      await f.tick(1); expect(f.observe).toHaveBeenCalledTimes(++count);
    }
    const response = deferred<KnowledgeOperation>(); f.observe.mockReturnValueOnce(response.promise);
    await act(async () => { window.dispatchEvent(new Event('online')); window.dispatchEvent(new Event('focus')); });
    expect(f.observe).toHaveBeenCalledTimes(++count);
    const paused = operation(ref(60)); paused.progress = { ...paused.progress, phase: 'waiting_maintenance',
      needs_refresh: false, next_attempt_at: new Date(Date.now() + 45_000).toISOString() };
    await act(async () => response.resolve(paused));
    await f.tick(44_999); expect(f.observe).toHaveBeenCalledTimes(count);
    f.observe.mockResolvedValue({ ...paused, progress: { ...paused.progress, next_attempt_at: null } });
    await f.tick(1); expect(f.observe).toHaveBeenCalledTimes(++count);
    await f.tick(60_000); expect(f.observe).toHaveBeenCalledTimes(count);
  } finally { await act(async () => release()); await f.close(); }
});

it('更新所选资料遇到同内容版本时保留修正入口，不将旧版计作本次分析结果', async () => {
  const f = await fixture();
  try {
    f.receive.mockRejectedValueOnce(new BusinessWorkbenchApiError('该资料已有相同版本', 'upload_content_already_exists', '', 409));
    await f.start(sourceFixture({})); await f.tick();
    expect(f.model().activities[0].inputRejected).toBe(true);
    expect(f.host.textContent).toContain('该资料已有相同版本');
    expect(f.model().completion).toBe(0);
    expect(f.observe).not.toHaveBeenCalled();
  } finally { await f.close(); }
});

it('共享观察器对同一操作去重，并限制同时读取数量；撤权后移除原结果', async () => {
  const f = await fixture(), gates = [deferred<KnowledgeOperation>(), deferred<KnowledgeOperation>(), deferred<KnowledgeOperation>()];
  f.observe.mockImplementation(reference => gates[Number(reference.slice(-1)) - 1].promise);
  const releases: (() => void)[] = [];
  try {
    await act(async () => { for (const value of [1, 2, 3]) releases.push(f.model().operations.retain(ref(value), ref(1))); });
    expect(f.observe).toHaveBeenCalledTimes(2);
    const same = f.model().operations.read(ref(1)); expect(f.observe).toHaveBeenCalledTimes(2);
    await act(async () => gates[0].resolve(operation(ref(1), 'succeeded'))); await same;
    expect(f.observe).toHaveBeenCalledTimes(3);
    await act(async () => { gates[1].resolve(operation(ref(2), 'succeeded')); gates[2].resolve(operation(ref(3), 'succeeded')); });
    f.observe.mockRejectedValue(new BusinessWorkbenchApiError('当前无权查看', 'forbidden', '', 403));
    await act(async () => { await f.model().operations.read(ref(1)).catch(() => {}); });
    expect(f.model().operations.snapshot(ref(1))).toMatchObject({ operation: null, denied: true });
  } finally { await act(async () => releases.forEach(release => release())); await f.close(); }
});

it('已受理分析不依赖暂存寿命，刷新后暂存过期仍恢复准确结果', async () => {
  const f = await fixture();
  try {
    await f.start();
    f.read.mockRejectedValue(new BusinessWorkbenchApiError('暂存过期', 'upload_expired', '', 410));
    f.observe.mockImplementation(async reference => operation(reference, 'succeeded'));
    await f.refresh(); await f.tick();
    expect(f.model().activities).toEqual([]);
    expect(f.model().completion).toBe(0);
    expect(f.receive).toHaveBeenCalledTimes(1);
  } finally { await f.close(); }
});

it('恢复读取期间分析完成，按最新操作事实结算活动，旧暂存响应不能撤销调度', async () => {
  const f = await fixture(), pending = deferred<UploadDetails>();
  try {
    await f.start(); const original = f.model().activities[0].operationRef;
    f.read.mockReturnValueOnce(pending.promise);
    await act(async () => { void f.model().check(original); });
    f.observe.mockImplementation(async reference => operation(reference, 'succeeded'));
    await f.tick(2_000);
    await act(async () => pending.resolve(f.detail())); await f.tick();
    expect(f.model().pendingActivities).toEqual([]);
  } finally { await f.close(); }
});

it.each(['读取', '传输', '确认'] as const)('撤权使旧%s失效，重新核对独立读取且迟到响应不能恢复旧信息', async origin => {
  const f = await fixture(), stale = deferred<UploadDetails>();
  const response = deferred<UploadView>();
  try {
    if (origin !== '读取') f.receive.mockImplementationOnce(async () => {
      if (origin === '确认') f.state('ready_to_accept');
      throw new TypeError('传输响应中断');
    });
    await f.start(); const original = f.model().activities[0].operationRef;
    if (origin === '确认') {
      f.catalog.mockResolvedValueOnce(catalogFixture('space', { items: [spaceFixture({ access_revision: '3' })] }));
      await f.tick();
    }
    f.read.mockReturnValueOnce(stale.promise);
    await act(async () => { void f.model().check(original); });
    if (origin === '读取') {
      f.observe.mockRejectedValueOnce(new BusinessWorkbenchApiError('不可访问', 'forbidden', '', 403));
      await f.tick(2_000);
    } else {
      if (origin === '传输') {
        f.receive.mockReturnValueOnce(response.promise);
        await act(async () => { void f.model().resume(original); });
      } else {
        vi.spyOn(f.client, 'confirmUploadRevision').mockReturnValueOnce(response.promise);
        await act(async () => { void f.model().confirm(original); });
      }
      await act(async () => stale.reject(new BusinessWorkbenchApiError('不可访问', 'forbidden', '', 403)));
      expect(f.model().activities[0].denied).toBe(true);
      expect(f.model().busy).toBe(true);
      await act(async () => f.model().start(spaceFixture({ space_ref: ref(2) })));
      expect(f.model().draft).toBeNull();
      f.state('accepted'); await act(async () => response.resolve(f.detail()));
      expect(f.model().busy).toBe(false);
      expect(f.submit).not.toHaveBeenCalled();
    }
    expect(f.model().activities[0].denied).toBe(true);
    expect(f.model().activities[0].request).toBeUndefined();
    expect(f.model().activities[0].upload).toBeUndefined();
    expect(f.model().activities[0].file).toBeUndefined();
    expect(f.model().activities[0].reconfirmRevision).toBeUndefined();
    expect(f.model().activities[0].operationRef).toBe(original);
    expect(f.host.textContent).not.toContain('敏感文件名');
    if (origin === '读取') {
      const reads = f.read.mock.calls.length;
      f.observe.mockImplementation(async reference => operation(reference, 'succeeded'));
      await act(async () => { void f.model().check(original); }); await f.tick();
      expect(f.read).toHaveBeenCalledTimes(reads + 1);
      expect(f.model().activities[0].denied).toBe(false);
      expect(f.model().activities[0].savedVersionRef).toBe(ref(21));
      const completion = f.model().completion;
      await act(async () => stale.resolve(f.detail()));
      expect(f.model().activities[0].savedVersionRef).toBe(ref(21));
      expect(f.model().completion).toBe(completion);
    }
  } finally { await f.close(); }
});

it.each(['结果拒绝', '已收文件空间不可见', '重试空间不可见', '重试目录拒绝',
  '确认请求拒绝'] as const)('%s 时撤下活动私有信息', async origin => {
  const f = await fixture();
  try {
    if (origin === '结果拒绝') {
      f.observe.mockImplementation(async reference => operation(reference, 'succeeded'));
      f.catalog.mockRejectedValue(new BusinessWorkbenchApiError('不可访问', 'forbidden', '', 403));
    } else if (origin === '重试空间不可见' || origin === '重试目录拒绝') {
      f.observe.mockImplementation(async reference => operation(reference, 'failed_retryable'));
      if (origin === '重试空间不可见') f.catalog.mockResolvedValueOnce(catalogFixture('space', { items: [] }));
      else f.catalog.mockRejectedValueOnce(new BusinessWorkbenchApiError('不可访问', 'forbidden', '', 403));
    } else {
      f.receive.mockImplementationOnce(async () => {
        f.state('ready_to_accept');
        throw new TypeError('交接响应中断');
      });
      f.catalog.mockResolvedValueOnce(catalogFixture('space', {
        items: origin === '确认请求拒绝' ? [spaceFixture({ access_revision: '3' })] : [] }));
    }
    await f.start(); const original = f.model().activities[0].operationRef; await f.tick();
    if (origin === '重试空间不可见' || origin === '重试目录拒绝')
      await act(async () => f.model().retry(original));
    if (origin === '确认请求拒绝') {
      vi.spyOn(f.client, 'confirmUploadRevision').mockRejectedValueOnce(
        new BusinessWorkbenchApiError('不可访问', 'forbidden', '', 403));
      await act(async () => f.model().confirm(original));
    }
    expect(f.model().activities[0].request).toBeUndefined();
    expect(f.model().activities[0].scope).toBeUndefined();
    expect(f.model().activities[0].upload).toBeUndefined();
    expect(f.model().activities[0]).toMatchObject({ denied: true, operationRef: original, nextCheckAt: undefined });
    expect(f.model().activities[0].reconfirmRevision).toBeUndefined();
    expect(f.model().activities[0].resultError).toBeUndefined();
    expect(f.host.textContent).not.toContain('敏感文件名');
    const queries = f.catalog.mock.calls.length;
    await act(async () => { window.dispatchEvent(new Event('online')); window.dispatchEvent(new Event('focus')); });
    await f.tick(30_000); expect(f.catalog).toHaveBeenCalledTimes(queries);
    expect(f.create).toHaveBeenCalledTimes(1); expect(f.receive).toHaveBeenCalledTimes(1);
    expect(f.submit).not.toHaveBeenCalled();
  } finally { await f.close(); }
});

it.each([429, 503])('分析结果暂时读取失败 %s 时退避重查，保留后台完成事实', async status => {
  const f = await fixture();
  try {
    f.observe.mockImplementation(async reference => operation(reference, 'succeeded'));
    f.catalog.mockRejectedValueOnce(new BusinessWorkbenchApiError('稍后重试', 'unavailable', '', status));
    await f.start(); await f.tick();
    expect(f.model().activities).toHaveLength(1);
    expect(f.host.textContent).toContain('分析完成，资料已保存');
    await f.tick(3_999); expect(f.model().activities).toHaveLength(1);
    await f.tick(1); expect(f.model().pendingActivities).toEqual([]);
  } finally { await f.close(); }
});

it('并发准备两个重试时仅已取得提交资格的活动增加分析尝试', async () => {
  const f = await fixture(), pending = deferred<KnowledgeOperation>();
  const mutation = vi.spyOn(f.client, 'knowledgeMutation').mockReturnValue(pending.promise);
  f.observe.mockImplementation(async reference => operation(reference, 'failed_retryable'));
  try {
    await f.start(); await f.start();
    await act(async () => { for (const activity of f.model().activities) void f.model().retry(activity.operationRef); });
    expect(mutation).toHaveBeenCalledTimes(1);
    expect(f.model().activities.map(value => value.attempts.length).sort()).toEqual([1, 2]);
    await act(async () => pending.reject(new TypeError('回执丢失')));
  } finally { await f.close(); }
});

it.each(['accepted', 'rejected'] as const)('刷新后从管理入口完成上传重试 %s，活动和回执策略不依赖发起组件', async outcome => {
  const f = await fixture(); let next = '';
  const mutation = vi.spyOn(f.client, 'knowledgeMutation').mockImplementation(async (_name, _parameters, body) => {
    next = body.operation_ref; throw new TypeError('提交中断');
  });
  f.observe.mockImplementation(async reference => {
    if (reference === next) throw new BusinessWorkbenchApiError('尚未受理', 'not_found', '', 404);
    return operation(reference, 'failed_retryable');
  });
  try {
    await f.start(); const original = f.model().activities[0].operationRef;
    await act(async () => f.model().retry(original));
    await f.refresh(); await f.tick();
    await act(async () => f.management().reconcile());
    mutation.mockImplementationOnce(async (_name, _parameters, body) => {
      if (outcome === 'rejected') throw new BusinessWorkbenchApiError('修订冲突', 'revision_conflict', '', 409);
      return operation(body.operation_ref, 'succeeded');
    });
    await act(async () => { await f.management().mutate(f.management().pending!); });
    await f.tick();
    if (outcome === 'rejected') {
      expect(f.model().activities[0].retrySubmission).toBeUndefined();
      expect(f.model().activities[0].attempts).toEqual([original]);
    }
    expect(f.management().receipt).toBeNull();
    if (outcome === 'accepted') expect(f.model().pendingActivities).toEqual([]);
    expect(mutation).toHaveBeenCalledTimes(2);
  } finally { await f.close(); }
});

it('管理对账与操作详情共享同一请求，恢复存储不接纳私有内容副本', async () => {
  const f = await fixture(), pending = deferred<KnowledgeOperation>();
  let release = () => {};
  try {
    await f.start(); const original = f.model().activities[0].operationRef;
    const storage = `lyraflock-workbench-uploads:${encodeURIComponent('uploader:1')}`;
    const saved = JSON.parse(sessionStorage.getItem(storage)!);
    saved[0].request = { filename: '不可信旧副本' }; saved[0].versionRef = ref(99);
    sessionStorage.setItem(storage, JSON.stringify(saved));
    f.read.mockReturnValueOnce(new Promise(() => {}));
    await f.refresh();
    expect(f.model().activities[0].request).toBeUndefined();
    expect(f.model().activities).toHaveLength(1);
    f.observe.mockReturnValue(pending.promise); f.observe.mockClear();
    vi.spyOn(f.client, 'knowledgeMutation').mockRejectedValue(new TypeError('未知提交结果'));
    await act(async () => { await f.management().mutate({ name: 'businessWorkbenchKnowledgeRetryImport',
      parameters: { operation_ref: original }, body: { operation_ref: ref(90), expected_access_revision: '2' } }); });
    await act(async () => { release = f.model().operations.retain(ref(90), ref(1)); void f.management().reconcile(); });
    expect(f.observe).toHaveBeenCalledTimes(1);
    await act(async () => pending.resolve(operation(ref(90))));
    expect(f.management().pending).toBeNull();
  } finally { await act(async () => release()); await f.close(); }
});

it.each(['新建', '恢复另一活动', '新建后原空间拒绝', '新建后原空间不可见', '新建后原资料不可见'] as const)('%s 后保留最新表单的空间和文件，不采用迟到的恢复查询', async intent => {
  const f = await fixture(), pending = deferred<ReturnType<typeof catalogFixture>>();
  f.observe.mockImplementation(async reference => operation(reference, 'failed_terminal'));
  try {
    await f.start(intent === '新建后原资料不可见' ? sourceFixture({}) : undefined);
    if (intent === '恢复另一活动') await f.start();
    const [original, next] = f.model().activities;
    if (intent === '新建后原资料不可见')
      f.catalog.mockResolvedValueOnce(catalogFixture('space', { items: [spaceFixture({})] }));
    f.catalog.mockReturnValueOnce(pending.promise);
    await act(async () => { void f.model().resume(original.operationRef, true); });
    if (intent !== '恢复另一活动') await act(async () => f.model().start(spaceFixture({ space_ref: ref(90), access_revision: '3' })));
    else await act(async () => f.model().resume(next.operationRef, true));
    const file = new File(['new-content'], '当前表单资料.pdf');
    await act(async () => f.model().selectFiles([file]));
    await act(async () => {
      if (intent === '新建后原空间拒绝') pending.reject(new BusinessWorkbenchApiError('原空间不可访问', 'forbidden', '', 403));
      else if (intent === '新建后原空间不可见') pending.resolve(catalogFixture('space', { items: [] }));
      else if (intent === '新建后原资料不可见') pending.resolve(catalogFixture('source', { items: [] }));
      else pending.resolve(catalogFixture('space', { items: [spaceFixture({ space_ref: ref(1), access_revision: '2' })] }));
    });
    expect(f.model().draft?.scope.space_ref).toBe(intent === '恢复另一活动' ? ref(1) : ref(90));
    expect(f.model().draft?.files[0]).toBe(file);
    if (intent !== '新建' && intent !== '恢复另一活动') {
      expect(f.model().activities[0]).toMatchObject({ operationRef: original.operationRef, denied: true,
        request: undefined, upload: undefined, scope: undefined });
      expect(f.host.textContent).not.toContain('敏感文件名');
      expect(f.model().message).toBe('');
    }
  } finally { await f.close(); }
});

it.each(['关闭', '提交'] as const)('恢复暂存期间%s表单，迟到的对账结果不重新打开表单', async intent => {
  const f = await fixture(), pending = deferred<UploadDetails>();
  try {
    await f.start(); const original = f.model().activities[0].operationRef;
    f.state('awaiting_content'); await f.refresh();
    await act(async () => f.model().start(spaceFixture({ space_ref: ref(1), access_revision: '2' })));
    const detail = f.detail();
    f.read.mockReturnValueOnce(pending.promise);
    await act(async () => { void f.model().resume(original); });
    expect(f.read).toHaveBeenCalledTimes(1);
    if (intent === '关闭') await act(async () => f.model().closeDraft());
    else await act(async () => f.model().submit([new File(['new-content'], '当前表单资料.pdf')], async () => undefined));
    await act(async () => pending.resolve(detail));
    expect(f.model().activities[0].request).toEqual(detail.request);
    expect(f.model().draft).toBeNull();
  } finally { await f.close(); }
});
