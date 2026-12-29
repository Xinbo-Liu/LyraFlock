/** 会话持有文件传输与恢复身份；目录、卡片和跨页入口只消费同一活动，不持有副本。 */
import type { KnowledgeUploadClient } from '../api/knowledgeClient';
import { useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';
import { knowledgeFileIssue } from '../api/attachmentFiles';
import { BusinessWorkbenchApiError, newOperationRef, type CatalogItem,
  type UploadDetails, type UploadRequest, type UploadView } from '../api/client';
import { failure } from './knowledgeViews';
import { useKnowledgeRequests } from './useKnowledgeRequests';
import { hasSavedUploadQuestion, useUploadQuestions } from './useUploadQuestions';
import { useKnowledgeMutation } from './useKnowledgeMutation';
import { knowledgeObservationDelay, type KnowledgeOperations } from './useKnowledgeOperations';
import { workbenchInputLimits } from '../api/contract.generated';
import { messageLengthError } from '../shared/messageSubmission';
import { canDismissUpload, hasUploadByteReceipt, type UploadActivity, type UploadConversation, type UploadDraft, type UploadScope } from './uploadActivity';

type SavedActivity = Pick<UploadActivity, 'operationRef' | 'spaceRef' | 'uploadRef' | 'attempts' | 'batchRef'>;
const noticeDuration = 5_000;
const storageKey = (client: KnowledgeUploadClient) => client.sessionAccount
  ? `lyraflock-workbench-uploads:${encodeURIComponent(client.sessionAccount)}` : null;
const reference = (value: unknown): value is string => typeof value === 'string'
  && /^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(value);
function restore(client: KnowledgeUploadClient): UploadActivity[] {
  try {
    const key = storageKey(client), saved: unknown = key ? JSON.parse(sessionStorage.getItem(key) ?? '[]') : [];
    if (!Array.isArray(saved)) return [];
    return saved.filter((value): value is SavedActivity => value && reference(value.operationRef) && reference(value.spaceRef)
      && (value.uploadRef === undefined || reference(value.uploadRef))
      && (value.batchRef === undefined || reference(value.batchRef))
      && Array.isArray(value.attempts)
      && value.attempts[0] === value.operationRef && value.attempts.every(reference))
      .map(({ operationRef, spaceRef, uploadRef, attempts, batchRef }) => ({
        operationRef, spaceRef, uploadRef, attempts, batchRef,
        transfer: 'preparing', busy: false, error: '', stale: false, denied: false, failures: 0, restored: true, nextCheckAt: Date.now() }));
  } catch { return []; }
}

export function useKnowledgeUploads(client: KnowledgeUploadClient, operations: KnowledgeOperations) {
  const requests = useKnowledgeRequests(client, 'upload-activities');
  const [activities, setActivities] = useState<UploadActivity[]>(() => restore(client));
  const [panel, setPanel] = useState<'progress' | 'inspect' | null>(null);
  const panelOpen = panel !== null;
  const questions = useUploadQuestions(client, requests, activities, panelOpen);
  const live = useRef(activities); live.current = activities;
  const [draft, setDraft] = useState<UploadDraft | null>(null), currentDraft = useRef(draft); currentDraft.current = draft;
  const fileIssues = useMemo(() => draft?.files.map(knowledgeFileIssue) ?? [], [draft?.files]);
  const [busy, setBusy] = useState(false), submitting = useRef(false);
  const [message, setMessage] = useState(''), [storageWarning, setStorageWarning] = useState('');
  const [completion, setCompletion] = useState(0);
  const [changes, setChanges] = useState<Record<string, number>>({});
  const sequence = useRef(0), savedBytes = useRef(''), recovering = useRef(new Map<string, Promise<void>>());
  const retained = useRef(new Map<string, () => void>());
  function save(values: UploadActivity[]) {
    const key = storageKey(client); if (!key) return;
    const bytes = JSON.stringify(values.filter(item => !item.savedVersionRef).map(({ operationRef, spaceRef, uploadRef, attempts, batchRef }) =>
      ({ operationRef, spaceRef, uploadRef, attempts, batchRef })));
    if (bytes === savedBytes.current) return;
    try { sessionStorage.setItem(key, bytes); savedBytes.current = bytes; setStorageWarning(''); }
    catch { setStorageWarning('浏览器无法暂存上传进度。刷新后可从文件库的近期上传重新核对。'); }
  }
  function replace(values: UploadActivity[]) {
    const references = new Set(values.map(value => value.operationRef));
    for (const value of live.current) if (!references.has(value.operationRef)) {
      requests.cancel(name => name.endsWith(`:${value.operationRef}`)); recovering.current.delete(value.operationRef);
    }
    live.current = values; setActivities(values); save(values);
  }
  function update(key: string, patch: Partial<UploadActivity>) {
    replace(live.current.map(value => value.operationRef === key ? { ...value, ...patch } : value));
  }
  function changed(space: string) { setChanges(values => ({ ...values, [space]: (values[space] ?? 0) + 1 })); }
  async function readSpace(spaceRef: string, signal: AbortSignal) {
    const page = await client.catalog('space', { space_ref: spaceRef }, signal);
    return page.items.find(row => row.space_ref === spaceRef);
  }
  const mutations = useKnowledgeMutation(client, 'upload-activities', {
    operationObserver: operations, recordReceipt: false,
    onSettlement: settlement => {
      const activity = live.current.find(value => value.attempts.at(-1) === settlement.operationRef);
      if (!activity) return;
      update(activity.operationRef, { retrySubmission: undefined, stale: false, error: '',
        attempts: settlement.status === 'rejected' && activity.attempts.length > 1 ? activity.attempts.slice(0, -1) : activity.attempts,
        nextCheckAt: settlement.status === 'accepted' ? Date.now() : undefined });
      if (settlement.status === 'accepted') {
        // 回执交接时即接管观察资格，避免 React 提交活动状态前回收刚受理的结果。
        if (!retained.current.has(settlement.operationRef)) retained.current.set(settlement.operationRef,
          operations.retain(settlement.operationRef, activity.spaceRef));
        changed(activity.spaceRef);
      }
    },
    onError: (message, reason, command) => {
      setMessage(message);
      if (reason instanceof BusinessWorkbenchApiError && reason.status === 403) {
        const activity = live.current.find(value => value.attempts.at(-1) === command?.body.operation_ref);
        if (activity) revoke(activity.operationRef);
      }
    }, onStorageFailure: () => setStorageWarning('重试记录暂存失败，请保持本页打开并查询原操作。'),
  });

  function revoke(key: string) {
    // 撤权使原活动全部请求失去采用资格；已派发操作仍保留原身份核对。
    requests.cancel(name => name.endsWith(`:${key}`)); recovering.current.delete(key);
    setDraft(value => value?.activityRef === key || value?.replacementFor === key ? null : value);
    update(key, { denied: true, upload: undefined, request: undefined, file: undefined, scope: undefined,
      savedSourceRef: undefined, savedVersionRef: undefined, previewObservedAt: undefined,
      progress: undefined, nextCheckAt: undefined, reconfirmRevision: undefined,
      stale: false, resultError: undefined, busy: false });
  }

  function accepted(key: string, upload: UploadView, request?: UploadRequest) {
    const previous = live.current.find(value => value.operationRef === key);
    if (!previous) return;
    if (upload.operation_ref !== key || upload.space_ref !== previous.spaceRef
        || previous.uploadRef && upload.upload_ref !== previous.uploadRef) throw new Error('原上传归属不一致，请重新核对。');
    const original = request ?? previous.request;
    const received = hasUploadByteReceipt(upload);
    if (received) questions.received(key, original?.batch_ref, original?.batch_position);
    update(key, { uploadRef: upload.upload_ref, upload, request: original,
      batchRef: original?.batch_ref ?? previous.batchRef, file: received ? undefined : previous.file,
      transfer: upload.state === 'awaiting_content' ? 'interrupted' : upload.state === 'receiving' ? 'confirming' : 'received',
      stale: false, denied: false, expired: false, inputRejected: false, error: '', failures: 0, lastConfirmedAt: Date.now(),
      nextCheckAt: upload.state === 'receiving' ? Date.now() + knowledgeObservationDelay() : undefined });
    if (upload.state === 'accepted' && previous.upload?.state !== 'accepted') changed(upload.space_ref);
  }
  async function resolveResult(activity: UploadActivity) {
    const request = requests.begin(`result:${activity.operationRef}`);
    try {
      let sourceRef: string | undefined, versionRef: string | undefined, previewObservedAt: string | undefined;
      if (activity.uploadRef) {
        let after: string | undefined;
        do {
          const result = await client.catalog('analysis',
            { space_ref: activity.spaceRef, subject_ref: activity.uploadRef, after_ref: after }, request.signal,
            timestamp => { previewObservedAt ??= timestamp; });
          if (!request.current()) return;
          for (const value of result.items) {
            if (versionRef && (value.source_version_ref !== versionRef || value.source_ref !== sourceRef)) {
              throw new Error('本次上传返回多个资料版本，请在处理详情中核对。');
            }
            sourceRef = value.source_ref;
            versionRef = value.source_version_ref;
          }
          after = result.next_after_ref ?? undefined;
        } while (after);
      }
      if (!request.current()) return;
      if (versionRef) {
        if (!activity.restored && !activity.savedVersionRef) setCompletion(count => count + 1);
        update(activity.operationRef, { savedSourceRef: sourceRef, savedVersionRef: versionRef, previewObservedAt, resultError: undefined,
          nextCheckAt: !previewObservedAt && panelOpen && !document.hidden && !activity.restored ? Date.now() + 30_000 : undefined });
        if (activity.savedVersionRef !== versionRef) changed(activity.spaceRef);
      } else update(activity.operationRef, { denied: false, savedSourceRef: undefined, savedVersionRef: undefined, previewObservedAt: undefined,
        resultError: '资料已处理，正在同步可查看结果。',
        failures: 0, nextCheckAt: Date.now() + 30_000 });
    } catch (reason) {
      if (!request.current()) return;
      const denied = reason instanceof BusinessWorkbenchApiError && [401, 403, 404].includes(reason.status);
      if (denied) { revoke(activity.operationRef); return; }
      const transient = reason instanceof TypeError || reason instanceof BusinessWorkbenchApiError
        && (reason.status >= 500 || reason.status === 429);
      const failures = activity.failures + 1;
      update(activity.operationRef, { resultError: failure(reason), denied: false, failures,
        ...(!transient && { savedSourceRef: undefined, savedVersionRef: undefined, previewObservedAt: undefined }),
        nextCheckAt: transient ? Date.now() + knowledgeObservationDelay(failures) : undefined });
    }
  }
  function reconcile(key: string): Promise<void> {
    const pending = recovering.current.get(key);
    if (pending) return pending;
    const activity = live.current.find(value => value.operationRef === key);
    if (!activity || activity.busy) return Promise.resolve();
    const result = reconcileActivity(activity).finally(() => {
      if (recovering.current.get(key) === result) recovering.current.delete(key);
    });
    recovering.current.set(key, result);
    return result;
  }
  async function reconcileActivity(activity: UploadActivity) {
    const key = activity.operationRef;
    const request = requests.begin(`recover:${key}`);
    update(key, { nextCheckAt: undefined });
    try {
      const latestRef = activity.attempts.at(-1)!;
      const known = operations.snapshot(latestRef).operation;
      if (!activity.denied && activity.scope && known?.state === 'succeeded' && known.progress.phase === 'completed') {
        await resolveResult(activity); return;
      }
      if (mutations.pending?.body.operation_ref === latestRef && latestRef !== key) {
        await mutations.reconcile();
        if (request.current()) {
          const observed = operations.snapshot(latestRef);
          if (observed.denied || observed.unavailable) { revoke(key); return; }
          const confirmed = observed.operation;
          update(key, { nextCheckAt: confirmed?.state === 'succeeded' ? Date.now() : confirmed ? undefined : Date.now() + 4_000 });
        }
        return;
      }
      let currentScope: CatalogItem<'space'> | undefined;
      if (!activity.scope) {
        currentScope = await readSpace(activity.spaceRef, request.signal);
        if (!request.current()) return;
        if (!currentScope) { revoke(key); return; }
        update(key, { scope: currentScope });
      }
      let uploadRef = activity.uploadRef;
      if (!uploadRef) {
        const page = await client.uploads({ operationRef: key, spaceRef: activity.spaceRef }, request.signal);
        if (!request.current()) return;
        uploadRef = page.items.find(value => value.operation_ref === key && value.space_ref === activity.spaceRef)?.upload_ref;
      }
      if (!uploadRef) {
        update(key, { transfer: 'interrupted', stale: false, expired: !activity.request,
          error: activity.request ? '尚未找到原上传，将使用原请求继续核对。' : '未找到可恢复的上传暂存，请重新选择文件。' });
        return;
      }
      let detail: UploadDetails;
      try { detail = await client.upload(uploadRef, request.signal); }
      catch (reason) {
        if (reason instanceof BusinessWorkbenchApiError && ['upload_expired', 'upload_not_found'].includes(reason.code)) {
          try {
            const operation = await operations.read(latestRef, activity.spaceRef);
            if (!request.current()) return;
            update(key, { uploadRef, transfer: 'received', expired: true, stale: false, nextCheckAt: undefined });
            // 暂存清理不影响已受理操作；在同一次恢复中交接结果，避免两个 effect 争写调度时间。
            if (operation.state === 'succeeded' && operation.progress.phase === 'completed')
              await resolveResult(live.current.find(value => value.operationRef === key)!);
          } catch (operationError) {
            if (!(operationError instanceof BusinessWorkbenchApiError) || operationError.status !== 404) throw operationError;
            if (request.current()) update(key, { uploadRef, expired: true, stale: false, error: '上传暂存已过期，请重新选择文件。' });
          }
          return;
        }
        throw reason;
      }
      if (!request.current()) return;
      if (detail.space_ref !== activity.spaceRef || detail.operation_ref !== key) throw new Error('原上传归属不一致，请重新核对。');
      accepted(key, detail, detail.request);
      if (detail.state === 'ready_to_accept') {
        const scope = currentScope ?? await readSpace(activity.spaceRef, request.signal);
        if (!request.current()) return;
        if (!scope) { revoke(key); return; }
        update(key, { scope, reconfirmRevision: scope.state === 'active' && !scope.pending_access_revision
          && scope.access_revision !== detail.expected_access_revision ? scope.access_revision : undefined });
      }
      const observed = operations.snapshot(latestRef);
      const latest = detail.state === 'accepted' && (observed.unavailable || observed.denied)
        ? await operations.read(latestRef, activity.spaceRef) : observed.operation;
      if (!request.current()) return;
      if (latest?.state === 'succeeded' && latest.progress.phase === 'completed')
        await resolveResult(live.current.find(value => value.operationRef === key)!);
    } catch (reason) {
      if (!request.current()) return;
      const denied = reason instanceof BusinessWorkbenchApiError && [401, 403, 404].includes(reason.status);
      if (denied) { revoke(key); return; }
      const failures = activity.failures + 1;
      update(key, { error: failure(reason), stale: true, denied: false, failures,
        nextCheckAt: Date.now() + knowledgeObservationDelay(failures) });
    }
  }

  async function transmit(key: string, selectedFile?: File) {
    if (submitting.current) return;
    submitting.current = true; setBusy(true);
    try { await sendFile(key, selectedFile); }
    finally { submitting.current = false; setBusy(false); }
  }
  async function sendFile(key: string, selectedFile?: File) {
    const activity = live.current.find(value => value.operationRef === key);
    if (!activity?.request) return;
    const receipt = requests.begin(`transfer:${key}`);
    update(key, { busy: true, error: '', stale: false, nextCheckAt: undefined, transfer: 'preparing' });
    let upload = activity.upload;
    try {
      upload = activity.uploadRef ? await client.upload(activity.uploadRef, receipt.signal)
        : await client.createUpload(activity.spaceRef, activity.request);
      if (!receipt.current()) return;
      accepted(key, upload);
      if (upload.state === 'awaiting_content') {
        const file = selectedFile ?? activity.file;
        if (!file || file.name !== activity.request.filename || file.size !== activity.request.size_bytes)
          throw new Error('请选择原文件，文件名及大小必须与原上传一致。');
        update(key, { file, transfer: 'sending', progress: undefined });
        upload = await client.receiveUpload(upload.upload_ref, file, { signal: receipt.signal, onProgress: progress => {
          if (receipt.current()) update(key, { progress,
            transfer: progress.sent || progress.totalBytes !== null && progress.loadedBytes >= progress.totalBytes ? 'confirming' : 'sending' });
        } });
      } else if (upload.state === 'ready_to_accept') {
        update(key, { transfer: 'confirming' }); upload = await client.submitUpload(upload.upload_ref);
      } else return;
      if (receipt.current()) accepted(key, upload);
    } catch (reason) {
      if (!receipt.current()) return;
      const inputRejected = reason instanceof BusinessWorkbenchApiError &&
        (reason.status === 400 || reason.status === 422 || reason.code === 'upload_content_already_exists');
      const rejected = inputRejected || reason instanceof BusinessWorkbenchApiError && [403, 404].includes(reason.status);
      update(key, { error: failure(reason), stale: !rejected,
        transfer: 'interrupted', denied: reason instanceof BusinessWorkbenchApiError && reason.status === 403,
        inputRejected, nextCheckAt: rejected ? undefined : Date.now() });
      if (reason instanceof BusinessWorkbenchApiError && reason.status === 403) revoke(key);
    } finally {
      if (receipt.current()) update(key, { busy: false });
    }
  }

  function start(scope: UploadScope, source: CatalogItem<'source'> | null = null,
    fromChat?: { question: string; conversation: UploadConversation }, file?: File | File[]) {
    setPanel('progress'); setMessage('');
    if (submitting.current) { setMessage('当前文件正在上传，可先查看原上传进度。'); return; }
    const previous = currentDraft.current;
    if (previous && (previous.files.length || previous.question?.trim() || previous.activityRef || previous.replacementFor
      || Object.keys(previous.rightsInputs ?? {}).length)) {
      setMessage('已打开保留的上传草稿。请先提交或放弃这份草稿，再开始新的上传。'); return;
    }
    setDraft({ sequence: ++sequence.current, scope, source, files: file ? Array.isArray(file) ? [...file] : [file] : [], error: '', ...fromChat });
  }
  async function submit(files: File[], rights: () => Promise<UploadRequest['public_rights']>) {
    const origin = currentDraft.current;
    if (!origin || submitting.current || !files.length || (origin.source || origin.activityRef || origin.replacementFor) && files.length > 1) return;
    if (files.some(knowledgeFileIssue)) return;
    const question = origin.question?.trim() ?? '';
    const lengthError = messageLengthError(question);
    if (lengthError) { setDraft({ ...origin, error: lengthError }); return; }
    if (files.length > workbenchInputLimits.uploadBatchSize) {
      setDraft({ ...origin, error: `每批最多接收 ${workbenchInputLimits.uploadBatchSize} 份文件，请分批上传。` });
      return;
    }
    if (question && origin.questionTarget === 'all' && files.length > workbenchInputLimits.uploadQuestionSources) {
      setDraft({ ...origin, error: `每个问题最多选择 ${workbenchInputLimits.uploadQuestionSources} 份资料，请调整提问范围或文件。` });
      return;
    }
    sequence.current += 1;
    if (origin.activityRef) { setDraft(null); await transmit(origin.activityRef, files[0]); return; }
    submitting.current = true; setBusy(true);
    const receipt = requests.begin('prepare');
    try {
      const publicRights = await rights();
      if (!receipt.current()) return;
      const source = origin.source;
      const previous = origin.replacementFor ? live.current.find(item => item.operationRef === origin.replacementFor)?.request : undefined;
      if (origin.replacementFor && !previous) return;
      // 修正文件取得新操作，原批位与原问题绑定的操作身份分别保留。
      const originalBatch = previous?.batch_ref ? { batch_ref: previous.batch_ref,
        batch_position: previous.batch_position, batch_size: previous.batch_size } : undefined;
      const batchRef = originalBatch?.batch_ref ?? (files.length > 1 || question ? newOperationRef() : undefined);
      const additions = files.map((file, position): UploadActivity => {
        const body: UploadRequest = { operation_ref: newOperationRef(), expected_access_revision: origin.scope.access_revision,
          filename: file.name, size_bytes: file.size, relation_kind: previous?.relation_kind ?? (source ? 'replaces' : 'initial'),
          ...(originalBatch ?? (batchRef ? { batch_ref: batchRef, batch_position: position, batch_size: files.length } : {})),
          ...(source ? { source_ref: source.source_ref, source_label: source.source_label, source_classification: source.classification,
            previous_source_version_ref: source.current_source_version_ref } : {}), ...(publicRights ? { public_rights: publicRights } : {}) };
        return { operationRef: body.operation_ref, spaceRef: origin.scope.space_ref, batchRef, attempts: [body.operation_ref],
          request: body, scope: origin.scope, file, transfer: 'preparing', busy: false, error: '', stale: false, denied: false, failures: 0 };
      });
      replace([...live.current.filter(item => item.operationRef !== origin.replacementFor), ...additions]); setDraft(null);
      setPanel(open => open && 'progress');
      if (question && batchRef) questions.add(question, origin.questionTarget ?? 'one', additions, batchRef, origin.conversation);
      const [first, ...rest] = additions;
      await sendFile(first.operationRef, first.file);
      const privateBatch = origin.scope.audience_kind === 'organization_private';
      // 仅调整传输顺序。发布使用原批位，问题使用用户所选的原操作。
      if (question && privateBatch) rest.sort((a, b) => (b.file?.size ?? 0) - (a.file?.size ?? 0));
      const remaining = rest.values();
      async function sendRemaining() {
        for (const item of remaining) {
          if (!receipt.current()) return;
          await sendFile(item.operationRef, item.file);
        }
      }
      if (privateBatch && rest.length > 1)
        await Promise.all([sendRemaining(), sendRemaining()]);
      else await sendRemaining();
    } catch (reason) {
      if (receipt.current()) setDraft(value => value?.sequence === origin.sequence ? { ...value,
        error: reason instanceof RangeError ? '使用期限不是有效的上海时间，请避开不存在或重复的夏令时时刻。' : failure(reason) } : value);
    } finally { submitting.current = false; if (receipt.current()) setBusy(false); }
  }
  async function resume(key: string, fresh = false) {
    if (submitting.current) return;
    const activity = live.current.find(value => value.operationRef === key); if (!activity) return;
    const intent = ++sequence.current;
    if (!fresh && activity.file && activity.request) { await transmit(key); return; }
    const request = requests.begin(`resume:${key}`);
    const current = () => request.current() && sequence.current === intent;
    try {
      const scope = await readSpace(activity.spaceRef, request.signal);
      if (!request.current()) return;
      if (!scope) { revoke(key); return; }
      if (!current()) return;
      if (scope.state !== 'active') throw new Error('当前空间不可上传，请核对权限与空间状态。');
      let original = activity.request;
      if (!original) {
        update(key, { scope });
        await reconcile(key);
        if (!current()) return;
        const recovered = live.current.find(value => value.operationRef === key);
        original = recovered?.request;
        if (!original || recovered?.denied) {
          if (fresh && recovered?.expired) setMessage('原上传请求已过期。请从文件库上传新资料，或选择要更新的原资料。');
          return;
        }
      }
      let source: CatalogItem<'source'> | null = null;
      if (original.source_ref) {
        const page = await client.catalog('source', { space_ref: activity.spaceRef, subject_ref: original.source_ref }, request.signal);
        if (!request.current()) return;
        source = page.items.find(value => value.source_ref === original.source_ref) ?? null;
        if (!source) { revoke(key); return; }
      }
      if (!current()) return;
      if (fresh && source && source.current_source_version_ref !== original.previous_source_version_ref) {
        setMessage('原资料已经换版。请从文件库选择要更新的版本。');
        return;
      }
      setDraft({ sequence: intent, scope, source, files: [], activityRef: fresh ? undefined : key,
        replacementFor: fresh ? key : undefined, error: '' }); setPanel('progress');
    } catch (reason) {
      if (!request.current()) return;
      if (reason instanceof BusinessWorkbenchApiError && [401, 403, 404].includes(reason.status)) revoke(key);
      if (sequence.current === intent) setMessage(failure(reason));
    }
  }
  async function confirm(key: string) {
    const activity = live.current.find(value => value.operationRef === key);
    if (!activity?.upload || !activity.reconfirmRevision || submitting.current) return;
    const request = requests.begin(`confirm:${key}`); submitting.current = true; setBusy(true);
    try {
      const upload = await client.confirmUploadRevision(activity.upload.upload_ref, {
        expected_upload_revision: activity.upload.revision, expected_access_revision: activity.reconfirmRevision });
      if (!request.current()) return;
      accepted(key, upload); update(key, { reconfirmRevision: undefined });
      submitting.current = false; await transmit(key);
    } catch (reason) {
      if (!request.current()) return;
      if (reason instanceof BusinessWorkbenchApiError && reason.status === 403) revoke(key);
      else update(key, { error: failure(reason), nextCheckAt: Date.now() });
    } finally { submitting.current = false; setBusy(false); }
  }
  async function retry(key: string) {
    const activity = live.current.find(value => value.operationRef === key); if (!activity) return;
    const previousRef = activity.attempts.at(-1)!;
    const pending = mutations.pending;
    if (pending) {
      if (pending.body.operation_ref === previousRef && mutations.canResend) await mutations.mutate(pending);
      else if (pending.body.operation_ref === previousRef) await mutations.reconcile();
      else setMessage('请先核对尚未确认的管理操作，再重新分析。');
      return;
    }
    const request = requests.begin(`retry:${key}`);
    try {
      const previous = await operations.read(previousRef, activity.spaceRef);
      if (!request.current() || previous.progress.next_action !== 'retry') return;
      const scope = await readSpace(activity.spaceRef, request.signal);
      if (!request.current()) return;
      if (!scope) { revoke(key); return; }
      if (scope.pending_access_revision) throw new Error('请先核对空间使用条件。');
      const next = newOperationRef();
      await mutations.mutate({ name: 'businessWorkbenchKnowledgeRetryImport', parameters: { operation_ref: previousRef },
        body: { operation_ref: next, expected_access_revision: scope.access_revision } }, () => {
        // 管理命令取得唯一提交资格后、发送之前登记关联；被其他未决命令阻挡时不制造空尝试。
        update(key, { attempts: [...activity.attempts, next], resultError: undefined,
          retrySubmission: 'checking', nextCheckAt: Date.now() + 4_000 });
      });
    } catch (reason) {
      if (!request.current()) return;
      if (reason instanceof BusinessWorkbenchApiError && reason.status === 403) revoke(key);
      else setMessage(failure(reason));
    }
  }
  async function restoreRecent(upload: UploadView) {
    if (!live.current.some(value => value.operationRef === upload.operation_ref)) replace([...live.current, {
      operationRef: upload.operation_ref, uploadRef: upload.upload_ref, spaceRef: upload.space_ref, attempts: [upload.operation_ref],
      transfer: 'preparing', busy: false, error: '', stale: false, denied: false, failures: 0, restored: true }]);
    setPanel('inspect'); await reconcile(upload.operation_ref);
  }

  const queuedSpaces = JSON.stringify([...new Set(activities.filter(item => item.upload?.state === 'queued'
    && !item.denied).map(item => item.spaceRef))].sort());
  useEffect(() => {
    const spaces: string[] = JSON.parse(queuedSpaces);
    if (!spaces.length) return;
    const request = requests.begin('queued-spaces');
    let timer: number;
    let failures = 0;
    async function poll() {
      let failed = false;
      for (const space of spaces) {
        const remaining = new Set(live.current.filter(item => item.spaceRef === space
          && item.upload?.state === 'queued' && !item.denied).map(item => item.operationRef));
        if (!remaining.size) continue;
        try {
          let after: string | undefined;
          do {
            const page = await client.uploads({ spaceRef: space, afterRef: after }, request.signal);
            if (!request.current()) return;
            for (const upload of page.items) {
              if (upload.space_ref !== space || !remaining.delete(upload.operation_ref)) continue;
              const previous = live.current.find(item => item.operationRef === upload.operation_ref);
              if (previous?.upload?.state !== 'queued') continue;
              if (upload.state !== 'queued' || previous.stale) accepted(upload.operation_ref, upload);
              if (upload.state === 'ready_to_accept') update(upload.operation_ref, { nextCheckAt: Date.now() });
            }
            after = page.next_after_ref ?? undefined;
          } while (remaining.size && after);
          for (const ref of remaining) update(ref, { nextCheckAt: Date.now() });
        } catch (reason) {
          if (!request.current()) return;
          if (reason instanceof BusinessWorkbenchApiError && [401, 403, 404].includes(reason.status)) {
            for (const ref of remaining) revoke(ref);
          } else failed = true;
        }
      }
      failures = failed ? failures + 1 : 0;
      if (request.current()) timer = window.setTimeout(() => { void poll(); }, knowledgeObservationDelay(failures));
    }
    timer = window.setTimeout(() => { void poll(); }, knowledgeObservationDelay());
    return () => { window.clearTimeout(timer); requests.cancel('queued-spaces'); };
  }, [queuedSpaces, client, requests]);

  const watched = JSON.stringify(activities.filter(value => !value.retrySubmission
    && mutations.pending?.body.operation_ref !== value.attempts.at(-1) && (value.upload?.state === 'accepted'
    || value.attempts.length > 1 || value.expired && value.transfer === 'received'))
    .map(value => [value.attempts.at(-1)!, value.spaceRef]));
  useEffect(() => {
    const references = new Map(JSON.parse(watched) as [string, string][]);
    for (const [ref, release] of retained.current) if (!references.has(ref)) { release(); retained.current.delete(ref); }
    for (const [ref, space] of references) if (!retained.current.has(ref)) retained.current.set(ref, operations.retain(ref, space));
  }, [operations, watched]);
  useEffect(() => () => { for (const release of retained.current.values()) release(); retained.current.clear(); }, [operations]);
  const observationRevision = useSyncExternalStore(operations.subscribe, operations.getSnapshot);
  useEffect(() => {
    const pending = mutations.pending;
    if (!pending) return;
    const activity = live.current.find(value => value.attempts.at(-1) === pending.body.operation_ref);
    if (activity) update(activity.operationRef, { retrySubmission: mutations.canResend ? 'resend' : 'checking',
      nextCheckAt: mutations.canResend ? undefined : activity.nextCheckAt ?? Date.now() + 4_000 });
  }, [mutations.pending, mutations.canResend]);
  useEffect(() => {
    for (const activity of live.current) {
      const observed = operations.snapshot(activity.attempts.at(-1)), operation = observed.operation;
      if ((observed.denied || observed.unavailable) && !activity.denied) revoke(activity.operationRef);
      if (operation?.state === 'succeeded' && operation.progress.phase === 'completed' && activity.notifiedOperation !== operation.operation_ref) {
        update(activity.operationRef, { notifiedOperation: operation.operation_ref, nextCheckAt: Date.now() }); changed(activity.spaceRef);
      }
    }
  }, [observationRevision]);
  useEffect(() => {
    const pending = activities.filter(value => value.nextCheckAt !== undefined && !value.busy)
      .sort((left, right) => left.nextCheckAt! - right.nextCheckAt!)[0];
    if (!pending) return;
    const timer = window.setTimeout(() => { void reconcile(pending.operationRef); }, Math.max(0, pending.nextCheckAt! - Date.now()));
    return () => window.clearTimeout(timer);
  }, [activities, requests]);
  const callbacks = useRef({ reconcile }); callbacks.current = { reconcile };
  useEffect(() => {
    if (panelOpen) for (const item of live.current) {
      if (item.savedVersionRef && !item.previewObservedAt) void callbacks.current.reconcile(item.operationRef);
    }
  }, [panelOpen]);
  useEffect(() => {
    if (!completion) return;
    const timer = window.setTimeout(() => setCompletion(0), noticeDuration);
    return () => window.clearTimeout(timer);
  }, [completion]);
  const pendingActivities = activities.filter(item => !item.savedVersionRef);
  const pendingQuestion = questions.items.some(item => !hasSavedUploadQuestion(item));
  const transferPending = pendingActivities.some(file => !file.denied && !file.expired && !file.inputRejected && !hasUploadByteReceipt(file.upload));
  const canLeave = questions.items.length > 0 && !pendingQuestion && !transferPending;
  const needsAttention = Boolean(draft || pendingActivities.length || pendingQuestion);
  const hasActivity = Boolean(draft || activities.length || questions.items.length);
  const closeAfterNotice = panel === 'progress' && !draft && (canLeave || !needsAttention);
  useEffect(() => {
    if (!panelOpen && live.current.some(item => item.savedVersionRef)) replace(live.current.filter(item => !item.savedVersionRef));
  }, [panelOpen, activities]);
  useEffect(() => {
    if (!hasActivity) { setPanel(null); return; }
    if (!closeAfterNotice) return;
    const timer = window.setTimeout(() => setPanel(null), noticeDuration);
    return () => window.clearTimeout(timer);
  }, [hasActivity, closeAfterNotice]);
  useEffect(() => {
    const wake = () => {
      if (document.hidden) return;
      for (const value of live.current) if (value.stale || value.resultError
        || panelOpen && value.savedVersionRef && !value.previewObservedAt) void callbacks.current.reconcile(value.operationRef);
    };
    window.addEventListener('online', wake); window.addEventListener('focus', wake);
    document.addEventListener('visibilitychange', wake);
    return () => {
      window.removeEventListener('online', wake); window.removeEventListener('focus', wake);
      document.removeEventListener('visibilitychange', wake);
    };
  }, [panelOpen]);

  return { client, activities, operations, draft, fileIssues, busy, panelOpen, message, storageWarning, completion,
    changes, start, submit, transmit, resume, confirm, retry, restoreRecent, questions, pendingActivities, needsAttention, canLeave, transferPending,
    setPanelOpen: (open: boolean) => setPanel(open ? 'inspect' : null),
    dismissCompletion: () => setCompletion(0),
    closePanel: () => {
      const value = currentDraft.current;
      if (!submitting.current && value && !value.files.length && !value.question?.trim()
          && !value.activityRef && !Object.keys(value.rightsInputs ?? {}).length) {
        sequence.current += 1; requests.cancel('prepare'); setDraft(null);
      }
      setPanel(null);
    },
    dismissActivity: (key: string) => {
      const value = live.current.find(item => item.operationRef === key);
      if (!value || !canDismissUpload(value, operations.snapshot(value.attempts.at(-1)))) return;
      // 仅清理浏览器活动入口；服务端资料、暂存和操作历史保持可查询。
      replace(live.current.filter(item => item.operationRef !== key));
    },
    selectFiles: (files: File[]) => setDraft(value => value ? { ...value, files, error: '' } : value),
    setQuestion: (question: string, target: 'one' | 'all') =>
      setDraft(value => value ? { ...value, question, questionTarget: target } : value),
    setRightsInput: (name: string, text: string) =>
      setDraft(value => value ? { ...value, rightsInputs: { ...value.rightsInputs, [name]: text } } : value),
    closeDraft: () => { if (!submitting.current) { sequence.current += 1; requests.cancel('prepare'); setDraft(null); } },
    async check(key: string) {
      const value = live.current.find(item => item.operationRef === key); if (!value) return;
      const ref = value.attempts.at(-1)!;
      if (mutations.pending?.body.operation_ref === ref) { await reconcile(key); return; }
      if (value.upload?.state === 'accepted' || value.attempts.length > 1) {
        try { await operations.read(ref, value.spaceRef); } catch { /* 观察器保留读取错误。 */ }
      }
      await reconcile(key);
    },
  };
}

export type KnowledgeUploadsModel = ReturnType<typeof useKnowledgeUploads>;
