/** 验证会话响应隔离、当前错误传播和事件帧解析。 */
import { describe, expect, it, vi } from 'vitest';
import { responseError } from './responseErrors';

import { BusinessWorkbenchApiClient, BusinessWorkbenchApiError, type BootstrapData, type OcrPluginConfiguration } from './client';

it.each([[403, '访问权限'], [503, '稍后刷新']] as const)('非结构化 HTTP %s 显示处置方向且不暴露网关响应', async (status, action) => {
  const error = await responseError(new Response('internal-proxy-detail', { status }));
  expect(error.message).toContain(action);
  expect(error.message).not.toContain('internal-proxy-detail');
  expect(error).toMatchObject({ status, code: 'REQUEST_FAILED', traceId: '' });
});

it('联网意图按新任务提交，兼容独立智能体和附件的四种组合，禁止 MCP 与并行混用', async () => {
  const fetcher = vi.fn<typeof fetch>().mockImplementation(async () => new Response(JSON.stringify({
    success: true, trace_id: 'trc_' + 'a'.repeat(32), timestamp: '2026-10-09T00:00:00Z', data: {}, error: null
  }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
  vi.stubGlobal('fetch', fetcher);
  try {
    const client = new BusinessWorkbenchApiClient();
    const interaction = { kind: 'new_task' as const, expected_control_version: 'empty' };
    const web = { mode: 'review' as const, policy_ref: 'policy_a', site_ref: 'site_a' };
    const detail = { agent: { agent_id: 'assistant', version: 2 }, agent_revision: 1 };
    for (const agent of [undefined, detail]) for (const attachments of [undefined, ['file_a']]) {
      await client.sendMessage('conv', '核对版本', 'key', undefined, interaction, undefined, undefined, undefined,
        attachments, { ...agent, parallel: false }, web);
      expect(JSON.parse(fetcher.mock.calls.at(-1)![1]!.body as string)).toEqual({
        message_text: '核对版本', idempotency_key_ref: 'key', interaction, knowledge: { mode: 'auto' },
        ...agent, attachment_refs: attachments, parallel: false, web
      });
    }
    await expect(client.sendMessage('conv', '问题', 'key', undefined, interaction, undefined, undefined,
      { plugin_ids: ['service_a'] }, undefined, undefined, web)).rejects.toThrow('前台新任务');
    await expect(client.sendMessage('conv', '问题', 'key', undefined, interaction, undefined, undefined,
      undefined, undefined, { parallel: true }, web)).rejects.toThrow('前台新任务');
    expect(fetcher).toHaveBeenCalledTimes(4);
    await client.taskWeb('task_a');
    await client.decideTaskWeb('task_a', { action: 'skip', grant_ref: 'grant_a', round_number: 1, expected_revision: 2,
      expected_web_revision: 3, policy_ref: 'policy_a', approval_ref: 'proposal', idempotency_key_ref: 'decision' });
    await client.stopTaskWeb('task_a', { grant_ref: 'grant_a', idempotency_key_ref: 'stop' });
    expect(fetcher.mock.calls.slice(-3).map(([url, init]) => [url, init?.method])).toEqual([
      ['/business-workbench-api/v1/tasks/task_a/web', 'GET'],
      ['/business-workbench-api/v1/tasks/task_a/web/decision', 'POST'],
      ['/business-workbench-api/v1/tasks/task_a/web/stop', 'POST']
    ]);
  } finally { vi.unstubAllGlobals(); }
});

it('OCR 模型策略和启停使用独立 PATCH 合同，只序列化各自字段并保留修订', async () => {
  const configuration: OcrPluginConfiguration = { kind: 'ocr', enabled: false, default_model: 'native', models: [
    { model_ref: 'native', enabled: true, parameters: { adapter: 'unlimited', timeout_seconds: 120, max_crops: 4, max_new_tokens: 2048 } },
  ] };
  const revision = { plugin_id: 'ocr', revision: 3, configuration, created_at: '2026-11-11T00:00:00Z', modified_by: 'admin' };
  const fetcher = vi.fn<typeof fetch>().mockImplementation(async () => new Response(JSON.stringify({
    success: true, trace_id: 'trc_' + 'a'.repeat(32), timestamp: revision.created_at, data: revision, error: null
  }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
  vi.stubGlobal('fetch', fetcher);
  try {
    const client = new BusinessWorkbenchApiClient();
    expect(await client.ocrModelPolicy()).toEqual(revision);
    expect(await client.updateOcrModelPolicy(configuration, 2)).toEqual(revision);
    expect(await client.updateOcrActivation(true, 3)).toEqual(revision);
    expect(fetcher.mock.calls.map(([path, init]) => [path, init?.method])).toEqual([
      ['/business-workbench-api/v1/models/ocr/policy', 'GET'],
      ['/business-workbench-api/v1/models/ocr/policy', 'PATCH'],
      ['/business-workbench-api/v1/plugins/ocr/activation', 'PATCH'],
    ]);
    expect(JSON.parse(fetcher.mock.calls[1][1]!.body as string)).toEqual({ expected_revision: 2,
      configuration: { kind: 'ocr_models', default_model: 'native', models: configuration.models } });
    expect(JSON.parse(fetcher.mock.calls[2][1]!.body as string)).toEqual({ expected_revision: 3,
      configuration: { kind: 'ocr_activation', enabled: true } });
  } finally { vi.unstubAllGlobals(); }
});

it('插件查询与管理解包同一响应信封并传递预期修订', async () => {
  const revision = { plugin_id: 'time_calibration', revision: 2, created_at: '2026-11-11T00:00:00Z',
    modified_by: 'admin', configuration: { kind: 'time_calibration' as const, enabled: true, timezone: 'UTC', template: '{date}' } };
  const fetcher = vi.fn<typeof fetch>().mockImplementation(async () => new Response(JSON.stringify({
    success: true, trace_id: 'trc_' + 'a'.repeat(32), timestamp: revision.created_at, data: revision, error: null
  }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
  vi.stubGlobal('fetch', fetcher);
  try {
    const client = new BusinessWorkbenchApiClient();
    expect(await client.pluginConfiguration('time_calibration')).toEqual(revision);
    expect(await client.updatePluginConfiguration('time_calibration', revision.configuration, 1)).toEqual(revision);
    expect(JSON.parse(fetcher.mock.calls[1][1]!.body as string).expected_revision).toBe(1);
    expect(await client.applyPluginConfiguration('time_calibration', 2)).toEqual(revision);
    const traceId = 'trc_' + 'b'.repeat(32);
    fetcher.mockResolvedValueOnce(new Response(JSON.stringify({ reason: 'plugin_configuration_conflict' }), {
      status: 409, headers: { 'Content-Type': 'application/json', 'X-Trace-Id': traceId }
    }));
    await expect(client.updatePluginConfiguration('time_calibration', revision.configuration, 1)).rejects.toMatchObject({
      code: 'plugin_configuration_conflict', status: 409, traceId,
      message: '插件配置已更新，请刷新后核对并重新提交。'
    });
    expect(fetcher).toHaveBeenCalledTimes(4);
  } finally { vi.unstubAllGlobals(); }
});

it('资料与评测受限正文的读取和续验共享可取消请求', async () => {
  const client = new BusinessWorkbenchApiClient();
  const read = [
    (signal: AbortSignal) => client.sourceFiles('space', 'version', signal),
    (signal: AbortSignal) => client.sourceFilesAccess('space', 'version', signal),
    (signal: AbortSignal) => client.sourcePreview('space', 'version', undefined, undefined, signal),
    (signal: AbortSignal) => client.sourcePreviewAccess('space', 'version', undefined, undefined, signal),
    (signal: AbortSignal) => client.storedSlices('space', 'version', 'material', undefined, undefined, signal),
    (signal: AbortSignal) => client.storedSlicesAccess('space', 'version', 'material', undefined, undefined, signal),
    (signal: AbortSignal) => client.evaluationSample('space', 'dataset', 'sample', 'digest', signal),
    (signal: AbortSignal) => client.evaluationSampleEvidence('space', 'dataset', 'sample', 'atom', 'digest', signal),
    (signal: AbortSignal) => client.evaluationSampleAccess('space', 'dataset', 'sample', 'digest', signal),
    (signal: AbortSignal) => client.evaluationAxis('space', 'run', 'sample', 'axis', signal),
    (signal: AbortSignal) => client.evaluationAxisAccess('space', 'run', 'sample', 'axis', signal)
  ];
  vi.stubGlobal('fetch', vi.fn((_path, init: RequestInit) => new Promise((_resolve, reject) => {
    init.signal!.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), { once: true });
  })));
  try {
    for (const operation of read) {
      const controller = new AbortController(); const pending = operation(controller.signal);
      controller.abort();
      await expect(pending).rejects.toMatchObject({ name: 'AbortError' });
    }
  } finally { vi.unstubAllGlobals(); }
});

it('任务错误只采用服务端明确的未受理事实，不从冲突状态码推断', async () => {
  const client = new BusinessWorkbenchApiClient();
  const fetcher = vi.fn<typeof fetch>(); vi.stubGlobal('fetch', fetcher);
  try {
    const diagnostics = Object.fromEntries(Array.from({ length: 16 }, (_, index) => [`field${index}`, '待核对']));
    for (const state of [null, 'not_written'] as const) {
      fetcher.mockResolvedValueOnce(new Response(JSON.stringify({ success: false,
        trace_id: 'trc_' + 'a'.repeat(32), timestamp: '2026-11-30T00:00:00Z', data: null,
        error: { code: 'TASK_CONFLICT', message: '任务状态已变化',
          details: state ? { ...diagnostics, submission_state: state } : null }
      }), { status: 409, headers: { 'Content-Type': 'application/json' } }));
      await expect(client.controlTask('task_one', 'continue', { expected_revision: 3, round_number: 1,
        idempotency_key_ref: 'original_request' })).rejects.toMatchObject({ code: 'TASK_CONFLICT',
        status: 409, submissionState: state, fieldErrors: state ? diagnostics : {} });
    }
  } finally { vi.unstubAllGlobals(); }
});

it('知识目录故障沿安全响应头保留诊断 Trace', async () => {
  const traceId = 'trc_1234567890abcdef1234567890abcdef';
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({
    reason: 'knowledge_environment_unavailable', next_action: 'refresh'
  }), { status: 503, headers: { 'Content-Type': 'application/json', 'X-Trace-Id': traceId } })));
  try {
    await expect(new BusinessWorkbenchApiClient().catalog('spaces')).rejects.toMatchObject({
      code: 'knowledge_environment_unavailable', traceId, status: 503,
      message: expect.stringContaining('请刷新当前页')
    });
  } finally {
    vi.unstubAllGlobals();
  }
});

it('知识提交连接失败提示先核对原操作', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({
    reason: 'knowledge_environment_unavailable', next_action: 'read_operation'
  }), { status: 503, headers: { 'Content-Type': 'application/json' } })));
  try {
    await expect(new BusinessWorkbenchApiClient().knowledgeMutation(
      'businessWorkbenchKnowledgeCreateSpace', {},
      { operation_ref: '01940000-0000-7000-8000-000000000001' },
    )).rejects.toMatchObject({
      message: expect.stringContaining('先核对原操作')
    });
  } finally {
    vi.unstubAllGlobals();
  }
});

it('启用候选的来源快照已变化时提示核对并重新确认相关范围', async () => {
  const spaceRef = '01940000-0000-7000-8000-000000000001';
  const versionRef = '01940000-0000-7000-8000-000000000002';
  const fetcher = vi.fn<typeof fetch>().mockResolvedValueOnce(new Response(JSON.stringify({
    reason: 'build_selected_source_changed', next_action: 'refresh'
  }), { status: 409, headers: { 'Content-Type': 'application/json' } }));
  vi.stubGlobal('fetch', fetcher);
  try {
    await expect(new BusinessWorkbenchApiClient().knowledgeMutation(
      'businessWorkbenchKnowledgeVersionActivate', { space_ref: spaceRef, version_ref: versionRef }, {
        operation_ref: '01940000-0000-7000-8000-000000000003',
        expected_access_revision: '4', expected_version_revision: '7',
        expected_active_knowledge_version_ref: null,
      },
    )).rejects.toMatchObject({
      code: 'build_selected_source_changed', status: 409,
      message: expect.stringContaining('核对变化并重新确认相关范围'),
    });
    expect(fetcher).toHaveBeenCalledWith(
      `/business-workbench-api/v1/knowledge/spaces/${spaceRef}/versions/${versionRef}/activate`,
      expect.objectContaining({ method: 'POST' }),
    );
  } finally {
    vi.unstubAllGlobals();
  }
});

it('目录响应类型与请求不一致时拒绝消费', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({
    view: 'operations', items: [], next_after_ref: null
  }), { status: 200, headers: { 'Content-Type': 'application/json' } })));
  try {
    await expect(new BusinessWorkbenchApiClient().catalog('spaces')).rejects.toMatchObject({ code: 'CATALOG_VIEW_CONFLICT' });
  } finally { vi.unstubAllGlobals(); }
});

it('统一任务读取、控制和补答消费生成路径并保留版本与 CSRF', async () => {
  const client = new BusinessWorkbenchApiClient();
  const answerData = { conversation_id: 'conversation_current', message_id: 'message_answer',
    finish_reason: 'completed' as const, answer: '采用今年范围' };
  const fetcher = vi.fn(async (path: string, _init: RequestInit) => new Response(JSON.stringify({
    success: true, trace_id: 'trace_analysis_client', data: path.endsWith('/messages') ? answerData : {},
    error: null, timestamp: '2026-10-05T02:37:00Z'
  }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
  fetcher.mockResolvedValueOnce(new Response(JSON.stringify({ account_ref: 'developer', capabilities: ['view', 'import', 'build', 'review_evaluation', 'confirm_use', 'configure_space_use', 'activate', 'recycle_restore', 'permanent_delete', 'share_source'], authorization_revision: 1, organization_context_ref: 'org_fixture', department_ref: 'department_fixture', role: 'platform_admin' as const, username: 'developer', csrf_header: 'X-Workbench-CSRF',
    csrf_token: 'test-csrf', expires_at: 1800000000, idle_expires_at: 1800000000 }), { status: 200 }));
  vi.stubGlobal('fetch', fetcher);
  try {
    await client.session();
    const controller = new AbortController();
    await client.tasks(controller.signal);
    await client.taskRound('task_original', 2, controller.signal);
    await client.readConversation('conversation_original', undefined, 'idem_original', controller.signal);
    const body = { expected_revision: 3 };
    await client.controlTask('task_original', 'cancel', body, controller.signal);
    await client.controlTask('task_original', 'continue', { ...body, round_number: 2,
      idempotency_key_ref: 'idem_retry_original' }, controller.signal);
    const answerInteraction = { kind: 'answer_task' as const, task_ref: 'task_original', expected_revision: 3,
      round_number: 2, question_step_ref: 'step_current', answer: { text: '采用今年范围' } };
    await expect(client.sendMessage('conversation_current', '采用今年范围', 'idem_task_answer',
      { mode: 'auto' }, answerInteraction, controller.signal)).resolves.toEqual(answerData);
    expect(fetcher.mock.calls.slice(1).map(call => call[0])).toEqual([
      '/business-workbench-api/v1/tasks', '/business-workbench-api/v1/tasks/task_original/rounds/2',
      '/business-workbench-api/v1/conversations/conversation_original?message_limit=100&pending_idempotency_key_ref=idem_original',
      '/business-workbench-api/v1/tasks/task_original/cancel', '/business-workbench-api/v1/tasks/task_original/continue',
      '/business-workbench-api/v1/conversations/conversation_current/messages'
    ]);
    for (const [path, init] of fetcher.mock.calls.slice(1)) {
      expect(init.signal).toBe(controller.signal); expect(init.credentials).toBe('same-origin');
      expect(init.cache).toBe('no-store');
      if (init.method === 'POST') {
        if (path.endsWith('/messages')) {
          const messageBody = JSON.parse(String(init.body));
          expect(messageBody).toMatchObject({ idempotency_key_ref: 'idem_task_answer',
            interaction: answerInteraction });
          expect(messageBody).not.toHaveProperty('knowledge');
          expect(messageBody).not.toHaveProperty('stream');
        } else expect(JSON.parse(String(init.body))).toMatchObject(body);
        expect(new Headers(init.headers).get('X-Workbench-CSRF')).toBe('test-csrf');
      }
    }
    expect(JSON.parse(String(fetcher.mock.calls.at(-1)![1].body))).toMatchObject({
      idempotency_key_ref: 'idem_task_answer',
      interaction: answerInteraction
    });
  } finally { vi.unstubAllGlobals(); }
});

it('消息发送显式携带补答或新问题交互，补答不附带知识范围并返回消息 DTO', async () => {
  const client = new BusinessWorkbenchApiClient();
  const answerData = { conversation_id: 'conversation_current', message_id: 'message_answer',
    finish_reason: 'completed' as const, answer: '采用今年范围' };
  const newTaskData = { conversation_id: 'conversation_current', message_id: 'message_new',
    finish_reason: 'task_handoff' as const, answer: null };
  const envelope = (data: unknown) => new Response(JSON.stringify({ success: true,
    trace_id: 'trace_analysis_client', data, error: null, timestamp: '2026-10-05T02:37:00Z' }),
  { status: 200, headers: { 'Content-Type': 'application/json' } });
  const fetcher = vi.fn<typeof fetch>()
    .mockResolvedValueOnce(new Response(JSON.stringify({ account_ref: 'developer', capabilities: ['view', 'import', 'build', 'review_evaluation', 'confirm_use', 'configure_space_use', 'activate', 'recycle_restore', 'permanent_delete', 'share_source'], authorization_revision: 1, organization_context_ref: 'org_fixture', department_ref: 'department_fixture', role: 'platform_admin' as const, username: 'developer', csrf_header: 'X-Workbench-CSRF',
      csrf_token: 'test-csrf', expires_at: 1800000000, idle_expires_at: 1800000000 }), { status: 200 }))
    .mockResolvedValueOnce(envelope(answerData)).mockResolvedValueOnce(envelope(newTaskData));
  vi.stubGlobal('fetch', fetcher);
  try {
    await client.session();
    const answerInteraction = { kind: 'answer_task' as const, task_ref: 'task_current', round_number: 2,
      question_step_ref: 'step_current', expected_revision: 7, answer: { text: '2026年' } };
    const answer = await client.sendMessage('conversation_current', '2026年', 'idem_message_answer',
      { mode: 'required', space_ref: 'space_current' }, answerInteraction);
    const newTask = await client.sendMessage('conversation_current', '新问题', 'idem_message_new',
      { mode: 'auto' }, { kind: 'new_task' });
    expect(answer).toEqual(answerData);
    expect(newTask).toEqual(newTaskData);
    const answerBody = JSON.parse(String(fetcher.mock.calls[1][1]!.body));
    expect(answerBody).not.toHaveProperty('message_text');
    expect(answerBody).toMatchObject({ idempotency_key_ref: 'idem_message_answer',
      interaction: answerInteraction });
    expect(answerBody).not.toHaveProperty('knowledge');
    expect(answerBody).not.toHaveProperty('stream');
    expect(JSON.parse(String(fetcher.mock.calls[2][1]!.body))).toMatchObject({
      message_text: '新问题', idempotency_key_ref: 'idem_message_new',
      knowledge: { mode: 'auto' }, interaction: { kind: 'new_task' }
    });
  } finally { vi.unstubAllGlobals(); }
});

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((done, fail) => { resolve = done; reject = fail; });
  return { promise, resolve, reject };
}

const sessionResponse = (token: string) => new Response(JSON.stringify({ account_ref: 'test-account', capabilities: ['view', 'import', 'build', 'review_evaluation', 'confirm_use', 'configure_space_use', 'activate', 'recycle_restore', 'permanent_delete', 'share_source'], authorization_revision: 1, organization_context_ref: 'org_fixture', department_ref: 'department_fixture', role: 'platform_admin' as const, username: 'test-account',
  csrf_header: 'X-Workbench-CSRF', csrf_token: token, expires_at: 9999999999, idle_expires_at: 9999999999 }),
{ status: 200 });

describe('会话代次隔离', () => {
  it.each(['session', 'activity'] as const)('同会话并发续期不被迟到的 %s 回退，独立请求仍接受较短截止', async action => {
    const initial = { ...await sessionResponse('live-test-token').json(), idle_expires_at: 9999996000 };
    const renewed = { ...initial, idle_expires_at: initial.idle_expires_at + 1800 };
    const shorter = { ...initial, idle_expires_at: initial.idle_expires_at - 60 };
    const oldBody = deferred<unknown>(), started = deferred<void>();
    const oldResponse = new Response(null, { status: 200 });
    vi.spyOn(oldResponse, 'json').mockImplementation(() => { started.resolve(); return oldBody.promise; });
    vi.stubGlobal('fetch', vi.fn<typeof fetch>()
      .mockResolvedValueOnce(new Response(JSON.stringify(initial), { status: 200 }))
      .mockResolvedValueOnce(oldResponse)
      .mockResolvedValueOnce(new Response(JSON.stringify(renewed), { status: 200 }))
      .mockResolvedValueOnce(new Response(JSON.stringify(shorter), { status: 200 })));
    const client = new BusinessWorkbenchApiClient();
    try {
      await client.session(); const generation = client.sessionGeneration;
      const pending = client[action]();
      await started.promise;
      const renewedSession = await client[action === 'session' ? 'activity' : 'session']();
      oldBody.resolve(initial);
      expect(await pending).toBe(renewedSession);
      expect(client.sessionIdentity).toBe(renewedSession);
      const current = await client[action]();
      expect(current.idle_expires_at).toBe(shorter.idle_expires_at);
      expect(client.sessionIdentity).toBe(current);
      expect(client.sessionGeneration).toBe(generation);
    } finally { vi.restoreAllMocks(); vi.unstubAllGlobals(); }
  });

  it.each(['login', 'session', 'activity', 'bootstrap'] as const)('旧 %s 成功正文与新登录同时完成时，不覆盖已核验会话', async action => {
    const oldBody = deferred<unknown>(); const newBody = deferred<unknown>();
    const oldStarted = deferred<void>(); const newStarted = deferred<void>();
    const oldResponse = new Response(null, { status: 200 }); const newResponse = new Response(null, { status: 200 });
    vi.spyOn(oldResponse, 'json').mockImplementation(() => { oldStarted.resolve(); return oldBody.promise; });
    vi.spyOn(newResponse, 'json').mockImplementation(() => { newStarted.resolve(); return newBody.promise; });
    const oldSession = await sessionResponse('old-test-token').json();
    const newSession = await sessionResponse('new-test-token').json();
    const bootstrap: BootstrapData = { display_timezone: 'Asia/Shanghai', status: 'ready',
      username: 'test-account', csrf_header: 'X-Workbench-CSRF', csrf_token: 'old-test-token',
      knowledge_configured: false, knowledge_query_available: false, limited_reasons: [],
      capabilities: { catalog_ref: 'test-catalog', summary: '测试能力', items: [] }, readiness: { status: 'ready', checks: [] } };
    vi.stubGlobal('fetch', vi.fn<typeof fetch>().mockResolvedValueOnce(sessionResponse('initial-test-token'))
      .mockResolvedValueOnce(oldResponse).mockResolvedValueOnce(newResponse));
    const client = new BusinessWorkbenchApiClient();
    try {
      await client.session(); const generation = client.sessionGeneration;
      const previous = (action === 'login' ? client.login('test-account', 'test-password') : client[action]())
        .catch((reason: unknown) => reason);
      await oldStarted.promise;
      const login = client.login('test-account', 'new-test-password');
      await newStarted.promise;
      newBody.resolve(newSession);
      oldBody.resolve(action === 'bootstrap' ? { success: true, error: null, data: bootstrap,
        trace_id: 'test-trace', timestamp: '2026-10-30T00:00:00Z' } : oldSession);
      await login;
      expect(await previous).toMatchObject({ code: 'SESSION_CHANGED' });
      expect(client.sessionIdentity).toBe(newSession);
      expect(client.sessionAccount).toBe('test-account:1');
      expect(client.sessionGeneration).toBe(generation + 1);
    } finally { vi.restoreAllMocks(); vi.unstubAllGlobals(); }
  });

  it.each([
    { authenticated: false, status: 401 },
    { authenticated: true, status: 401 },
    { authenticated: true, status: 503 },
  ])('旧错误正文迟到不清理新登录：已有会话=$authenticated，状态=$status', async ({ authenticated, status }) => {
    const body = deferred<unknown>(); const started = deferred<void>();
    const oldResponse = new Response(null, { status });
    vi.spyOn(oldResponse, 'json').mockImplementation(() => { started.resolve(); return body.promise; });
    const fetcher = vi.fn<typeof fetch>();
    const client = new BusinessWorkbenchApiClient();
    const unauthorized = vi.fn(); const changed = vi.fn();
    client.onUnauthorized = unauthorized; client.onSessionChanged = changed;
    vi.stubGlobal('fetch', fetcher);
    try {
      if (authenticated) { fetcher.mockResolvedValueOnce(sessionResponse('old-test-token')); await client.session(); }
      const originalGeneration = client.sessionGeneration;
      fetcher.mockResolvedValueOnce(oldResponse);
      // 按 AccountShell 的真实失败处理证明旧错误不会反向清除新会话。
      const oldRead = client.session().catch((reason: unknown) => {
        if (!(reason instanceof BusinessWorkbenchApiError) || reason.code !== 'SESSION_CHANGED') client.clearSession();
        return reason;
      });
      await started.promise;
      expect(unauthorized).toHaveBeenCalledTimes(status === 401 ? 1 : 0);
      expect(client.sessionGeneration).toBe(originalGeneration + (status === 401 ? 1 : 0));
      fetcher.mockResolvedValueOnce(sessionResponse('new-test-token'));
      await client.login('test-account', 'test-password');
      const newGeneration = client.sessionGeneration;
      body.resolve({ reason: 'login_required' });
      expect(await oldRead).toMatchObject({ code: 'SESSION_CHANGED' });
      expect(client.sessionGeneration).toBe(newGeneration);
      expect(unauthorized).toHaveBeenCalledTimes(status === 401 ? 1 : 0);
      expect(changed).toHaveBeenCalledTimes(authenticated && status !== 401 ? 1 : 0);
      fetcher.mockResolvedValueOnce(new Response(JSON.stringify({ success: true, trace_id: 'test-trace',
        error: null, timestamp: '2026-10-09T00:00:00Z', data: {} }), { status: 200 }));
      await client.controlTask('task_current', 'cancel', { expected_revision: 1 });
      expect(new Headers(fetcher.mock.calls.at(-1)![1]!.headers).get('X-Workbench-CSRF')).toBe('new-test-token');
    } finally { vi.restoreAllMocks(); vi.unstubAllGlobals(); }
  });

  it.each(['transport', 'json', 'sourceOriginal', 'ocrOriginal', 'ocrExport'] as const)('旧%s失败只能返回会话变化', async kind => {
    const pending = deferred<Response>(); const body = deferred<never>(); const started = deferred<void>();
    const response = new Response(null, { status: 200 });
    if (kind !== 'transport') vi.spyOn(response, kind === 'json' ? 'json' : 'blob')
      .mockImplementation(() => { started.resolve(); return body.promise; });
    const fetcher = vi.fn<typeof fetch>().mockImplementationOnce(() => {
      if (kind === 'transport') { started.resolve(); return pending.promise; }
      return Promise.resolve(response);
    });
    vi.stubGlobal('fetch', fetcher);
    const client = new BusinessWorkbenchApiClient();
    try {
      const oldRead = (kind === 'sourceOriginal' ? client.sourceOriginal('space_fixture', 'version_fixture', 'object_fixture', new AbortController().signal)
        : kind === 'ocrOriginal' ? client.ocrOriginal('batch_fixture', 'image_fixture')
          : kind === 'ocrExport' ? client.ocrExport('batch_fixture', 'image_fixture', 'attempt_fixture', 'text')
            : client.session()).catch(reason => reason);
      await started.promise;
      fetcher.mockResolvedValueOnce(sessionResponse('new-test-token'));
      await client.login('test-account', 'test-password');
      const generation = client.sessionGeneration;
      const failure = new TypeError('测试旧响应失败');
      if (kind === 'transport') pending.reject(failure); else body.reject(failure);
      expect(await oldRead).toMatchObject({ code: 'SESSION_CHANGED' });
      expect(client.sessionGeneration).toBe(generation);
    } finally { vi.restoreAllMocks(); vi.unstubAllGlobals(); }
  });

  it.each(['transport', 'json', 'sourceOriginal', 'ocrOriginal', 'ocrExport'] as const)('当前%s失败保留原异常', async kind => {
    const failure = new TypeError('测试当前响应失败');
    const response = new Response(null, { status: 200 });
    if (kind !== 'transport') vi.spyOn(response, kind === 'json' ? 'json' : 'blob').mockRejectedValue(failure);
    vi.stubGlobal('fetch', vi.fn<typeof fetch>().mockImplementation(() => kind === 'transport'
      ? Promise.reject(failure) : Promise.resolve(response)));
    const client = new BusinessWorkbenchApiClient();
    try {
      const read = kind === 'sourceOriginal' ? client.sourceOriginal('space_fixture', 'version_fixture', 'object_fixture', new AbortController().signal)
        : kind === 'ocrOriginal' ? client.ocrOriginal('batch_fixture', 'image_fixture')
          : kind === 'ocrExport' ? client.ocrExport('batch_fixture', 'image_fixture', 'attempt_fixture', 'text')
            : client.session();
      await expect(read).rejects.toBe(failure);
      expect(client.sessionGeneration).toBe(0);
    } finally { vi.restoreAllMocks(); vi.unstubAllGlobals(); }
  });

  it.each([401, 503])('当前HTTP %s保留公开错误，仅401清理会话', async status => {
    const unauthorized = vi.fn(); const client = new BusinessWorkbenchApiClient(); client.onUnauthorized = unauthorized;
    vi.stubGlobal('fetch', vi.fn<typeof fetch>().mockResolvedValue(new Response(JSON.stringify({ reason: 'login_required' }), { status })));
    try {
      await expect(client.session()).rejects.toMatchObject({ code: 'login_required', status });
      expect(unauthorized).toHaveBeenCalledTimes(status === 401 ? 1 : 0);
      expect(client.sessionGeneration).toBe(status === 401 ? 1 : 0);
    } finally { vi.unstubAllGlobals(); }
  });

  it('旧退出请求失败后不在finally清理新登录', async () => {
    const body = deferred<unknown>(); const started = deferred<void>();
    const oldResponse = new Response(null, { status: 401 });
    vi.spyOn(oldResponse, 'json').mockImplementation(() => { started.resolve(); return body.promise; });
    const fetcher = vi.fn<typeof fetch>().mockResolvedValueOnce(sessionResponse('old-test-token'))
      .mockResolvedValueOnce(oldResponse).mockResolvedValueOnce(sessionResponse('new-test-token'));
    vi.stubGlobal('fetch', fetcher);
    const client = new BusinessWorkbenchApiClient();
    try {
      await client.session();
      const logout = client.logout().catch(reason => reason);
      await started.promise;
      await client.login('test-account', 'test-password');
      const generation = client.sessionGeneration;
      body.resolve({ reason: 'login_required' });
      expect(await logout).toMatchObject({ code: 'SESSION_CHANGED' });
      expect(client.sessionGeneration).toBe(generation);
    } finally { vi.restoreAllMocks(); vi.unstubAllGlobals(); }
  });

  it.each(['changePassword', 'revokeSessions'] as const)('旧 %s 的成功响应与新登录同时到达时，不清理新会话', async action => {
    const body = deferred<unknown>(); const started = deferred<void>(); const response = deferred<Response>();
    const loginResponse = new Response(null, { status: 200 });
    vi.spyOn(loginResponse, 'json').mockImplementation(() => { started.resolve(); return body.promise; });
    const newSession = await sessionResponse('new-test-token').json();
    const fetcher = vi.fn<typeof fetch>().mockResolvedValueOnce(sessionResponse('old-test-token'))
      .mockResolvedValueOnce(loginResponse).mockReturnValueOnce(response.promise);
    vi.stubGlobal('fetch', fetcher);
    const client = new BusinessWorkbenchApiClient();
    const finish = () => action === 'changePassword'
      ? client.changePassword('old-test-password', 'new-test-password') : client.revokeSessions();
    try {
      await client.session(); const generation = client.sessionGeneration;
      const login = client.login('test-account', 'new-test-password');
      await started.promise;
      const previous = finish().catch((reason: unknown) => reason);
      // 两个响应在同一微任务轮结算，覆盖成功响应核验与实际清理之间的身份变化。
      body.resolve(newSession); response.resolve(new Response(null, { status: 204 }));
      await login;
      expect(await previous).toMatchObject({ code: 'SESSION_CHANGED' });
      expect(client.sessionAccount).toBe('test-account:1');
      expect(client.sessionGeneration).toBe(generation + 1);
      fetcher.mockResolvedValueOnce(new Response(null, { status: 204 }));
      await finish();
      expect(client.sessionAccount).toBeNull();
      expect(client.sessionGeneration).toBe(generation + 2);
    } finally { vi.restoreAllMocks(); vi.unstubAllGlobals(); }
  });

  it('当前退出成功后清理会话，首次取得保护值不通知已有会话替换', async () => {
    const changed = vi.fn(); const client = new BusinessWorkbenchApiClient(); client.onSessionChanged = changed;
    vi.stubGlobal('fetch', vi.fn<typeof fetch>().mockResolvedValueOnce(sessionResponse('current-test-token'))
      .mockResolvedValueOnce(new Response(null, { status: 200 })));
    try {
      await client.session(); const generation = client.sessionGeneration;
      expect(generation).toBeGreaterThan(0); expect(changed).not.toHaveBeenCalled();
      await client.logout(); expect(client.sessionGeneration).toBe(generation + 1);
    } finally { vi.unstubAllGlobals(); }
  });
});
