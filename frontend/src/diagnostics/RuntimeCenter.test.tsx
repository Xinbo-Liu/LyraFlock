/** 隐藏页面中断跟随，恢复沿用游标；回收游标停止重试而不重复扫描历史。 */
// @vitest-environment jsdom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { renderToStaticMarkup } from 'react-dom/server';
import { expect, it, vi } from 'vitest';
import { RuntimeCenter } from './RuntimeCenter';
import { RuntimeComponents } from './RuntimeComponents';
import { AuthorizationMetrics } from './AuthorizationMetrics';
import { BusinessWorkbenchApiClient, BusinessWorkbenchApiError, type SessionView, type BootstrapData, type RuntimeLogEvent, type RuntimeLogPage, type RuntimeOverview } from '../api/client';

it('读取计量保留亚毫秒与无资料操作的区别', () => {
  const host = document.createElement('div');
  const current = { measurement_version: 2, identity_count: 1, identity_ms: 0.4,
    selection_count: 0, selection_ms: 0, dependency_count: 0, dependency_ms: 0,
    connection_count: 0, connection_ms: 0, connection_reuse_count: 0, connection_reuse_ms: 0,
    full_guard_count: 0, full_guard_ms: 0, policy_page_count: 0, policy_page_ms: 0,
    body_read_count: 2, body_read_ms: 0.7, material_count: 0, attempt_count: 1 };
  host.innerHTML = renderToStaticMarkup(<AuthorizationMetrics metrics={current} state="completed" />);
  expect(host.textContent).toContain('<1 ms');
  expect(host.textContent).toContain('自动授权恢复 1 次');
  host.innerHTML = renderToStaticMarkup(<AuthorizationMetrics metrics={{ ...current, body_read_count: 0, body_read_ms: 0 }} state="completed" />);
  expect(host.textContent).toContain('身份检查 1 次 · 本次无资料操作');
  expect(host.querySelector('table')).toBeNull();
});

function runtimeClient(role: SessionView['role'] = 'platform_admin') {
  const client = new BusinessWorkbenchApiClient();
  vi.spyOn(client, 'sessionIdentity', 'get').mockReturnValue({
    username: 'diagnostic-user', account_ref: 'account-one', role, organization_context_ref: 'organization-one',
    department_ref: 'operations', authorization_revision: 1, capabilities: ['view'],
    csrf_header: 'X-Workbench-CSRF', csrf_token: 'test-csrf', expires_at: 2000000000, idle_expires_at: 2000000000,
  });
  return client;
}

it('可见时增量读取，隐藏和离开时停止，失效游标要求刷新', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true); vi.useFakeTimers();
  let visibility = 'visible';
  vi.spyOn(document, 'visibilityState', 'get').mockImplementation(() => visibility as DocumentVisibilityState);
  const client = runtimeClient();
  const now = new Date().toISOString();
  const humanTitles = [
    ['workbench_login', '账号已登录'], ['workbench_logout', '账号已退出'],
    ['workbench_sessions_revoked', '账号会话已撤销'], ['workbench_password_changed', '账号密码已更改'],
    ['workbench_login_denied', '账号登录被拒绝'], ['workbench_knowledge_operation', '文件资料操作状态已更新'],
    ['management_followup_unavailable', '原操作已保留，后台唤醒暂不可用'], ['runtime_exception', '服务运行时异常'],
    ['postgres_driver_event', '数据库连接与事务事件'],
    ['network_sdk_event', '外部协议与连接事件'],
    ['workbench_upload_cleanup_failed', '上传清理失败，请查看原上传记录并核对接收状态'],
    ['runtime_failure_location', '已记录错误位置'], ['unlisted_event', '运行事件（unlisted_event）'],
    ['http.server.request.completed', 'HTTP 请求已结束'],
  ] as const;
  const page: RuntimeLogPage = { events: [{ event_id: 'event_evaluation', timestamp: now,
    source: 'task', level: 'error', event: 'task_failure', parse_status: 'registered', phase: 'evaluation',
    state: 'failed', reason: 'evaluation_calibration_required', material_state: 'no_material_context',
    trace_id: 'trace_evaluation' }, { event_id: 'event_operation', timestamp: now,
    source: 'task', level: 'error', event: 'operation_status', parse_status: 'registered',
    state: 'failed_terminal', reason: 'build_failed' },
    { event_id: 'ocr_queue', timestamp: now, source: 'workbench', level: 'info', event: 'ocr.phase',
      parse_status: 'registered', ocr: { phase: 'queue_wait', adapter: 'unlimited', mode: 'off', deployment_revision: 'b'.repeat(64) } },
    { event_id: 'ocr_response', timestamp: now, source: 'workbench', level: 'error',
      event: 'ocr.phase', parse_status: 'registered', ocr: { phase: 'response', content_present: true } },
    ...humanTitles.map(([event], index) => ({
      event_id: `event_${index}`, timestamp: now, source: 'workbench' as const, level: 'info' as const,
      event, parse_status: 'registered' as const,
    })), { event_id: 'routine', timestamp: now, source: 'workbench', level: 'info', parse_status: 'registered',
    event: 'task.authorization', state: 'completed', phase: 'read_sources', trace_id: 'trace_routine',
    authorization_metrics: { measurement_version: 2, identity_count: 1, attempt_count: 0,
      ...Object.fromEntries(['identity', 'selection', 'dependency', 'full_guard', 'policy_page', 'connection',
        'connection_reuse', 'body_read'].flatMap(key => [[key + '_count', 0], [key + '_ms', 0]])) } },
    { event_id: 'event_unknown', timestamp: now, source: 'postgres', level: 'unknown',
    event: 'unregistered_log', parse_status: 'unregistered' },
  { event_id: 'event_malformed', timestamp: now, source: 'https', level: 'unknown',
    event: 'unregistered_log', parse_status: 'malformed' }],
  maintenance_summaries: [{ source: 'task', unit_code: 'maintenance', command: 'run-due', count: 3,
    first_at: now, last_at: now }],
  state: 'available', since: now, until: now, follow_cursor: 'initial' };
  const overview: RuntimeOverview = { observed_at: now, knowledge_installation_source_commit: 'a'.repeat(40), knowledge_installation_run_ref: null,
    components: [{ unit: 'workbench-evaluation.service', kind: 'operation_task', service: {
      unit: 'workbench-evaluation.service', observation: 'available', load_state: 'loaded',
      active_state: 'failed', result: 'exit-code', invocation_id: 'a'.repeat(32), started_at: now,
      exited_at: now, exit_code: 1, exit_status: 1,
    } }],
    capacity: { available_bytes: 65 * 1073741824, available_inodes: 10000,
      profile: 'development_workbench', thresholds_gib: [60, 40, 30], tier: 'normal' },
    log_namespace: 'lyraflock-workbench', log_state: 'available' };
  const readOverview = vi.spyOn(client, 'diagnosticOverview').mockResolvedValue(overview);
  const events = vi.spyOn(client, 'diagnosticEvents').mockResolvedValue(page);
  const readiness: BootstrapData['readiness'] = { status: 'not_ready', checked_at: '2026-10-08T10:55:00Z', checks: [
    { check_ref: 'material_model_service', status: 'not_ready', required: true, reason_code: 'MATERIAL_DOMAIN_NOT_READY' },
    { check_ref: 'storage', status: 'not_ready', required: true, reason_code: 'STORAGE_MAINTENANCE_FAILED' },
    { check_ref: 'source_exposure', status: 'ready', required: false, reason_code: 'SOURCE_EXPOSURE_READY' }
  ] };
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  try {
    await act(async () => root.render(<RuntimeCenter client={client} readiness={readiness} onOpenOperation={() => {}} />));
    expect(events).toHaveBeenCalledTimes(1);
    expect(host.querySelector('[aria-label="成功核权汇总"]')?.textContent).toContain('读取来源 1 条');
    expect(host.textContent).not.toContain('trace_routine');
    await act(async () => button(host, '展开成功核权明细').click());
    expect(host.textContent).toContain('trace_routine');
    expect(events).toHaveBeenCalledTimes(1);
    expect(host.textContent).toContain('知识任务/发件箱引用（UUIDv7）');
    expect(host.textContent).toContain('智能体任务引用');
    expect(host.textContent).toContain('同时填写智能体任务引用和原请求 Trace，可一起查看请求与执行日志。');
    const help = host.querySelector<HTMLButtonElement>('button[aria-label="运行概况说明"]')!;
    expect(help.getAttribute('aria-expanded')).toBe('false');
    await act(async () => help.click());
    expect(document.getElementById(help.getAttribute('aria-controls')!)?.textContent).toContain('查看运行过程、耗时和错误位置');
    await act(async () => help.click());
    expect(host.querySelector('[aria-label="运行概况"]')?.textContent).toContain('65.0 GiB 可用');
    expect(host.querySelector('[aria-label="服务与任务进程"]')?.textContent).toContain('workbench-evaluation.service');
    expect(host.textContent).toContain('采集时间：');
    expect(host.textContent).toContain('测试环境容量策略');
    expect(host.textContent).toContain('进程退出码异常');
    expect(host.textContent).toContain('后台任务 · 错误');
    expect(host.textContent).toContain('评测尚未完成校准，请先运行受控校准');
    expect(host.textContent).toContain('本条没有可用的文件内容');
    expect(host.textContent).toContain('操作状态已输出（请以原操作详情为准）');
    const failedOperation = [...host.querySelectorAll('.runtime-timeline > li')]
      .find(item => item.querySelector('strong')?.textContent?.includes('操作状态已输出'));
    expect([...failedOperation!.querySelectorAll('.runtime-event-result > span')].map(item => item.textContent))
      .toEqual(['失败（不可重试）', '原因代码：build_failed']);
    expect(host.textContent).toContain('收到正文');
    expect(host.textContent).toContain(`部署修订 ${'b'.repeat(64)}`);
    expect(host.textContent).toContain('专用 OCR');
    expect(host.textContent).not.toContain('思考关闭');
    for (const [, title] of humanTitles) expect(host.textContent).toContain(title);
    expect(host.textContent).toContain('维护空转汇总');
    expect(host.textContent).toContain('3 次零处理、无工作器失败');
    expect(host.textContent).toContain('PostgreSQL · 级别未核实');
    expect(host.textContent).toContain('日志格式损坏');
    expect(host.textContent).not.toContain(' · error');
    const readinessDetails = host.querySelector<HTMLDetailsElement>('details[aria-label="就绪检查"]')!;
    expect(readinessDetails.open).toBe(false);
    expect(readinessDetails.querySelector('summary')?.textContent).toBe('就绪检查 · 2 项未完全就绪（共 3 项）');
    expect(readinessDetails.textContent).toContain('检查时间：2026/10/08 18:55:00（上海时间）');
    expect(readinessDetails.querySelector<HTMLInputElement>('input[type=checkbox]')!.checked).toBe(false);
    expect(readinessDetails.querySelector('.readiness-issue')?.getAttribute('title')).toBe('not_ready');
    expect([...readinessDetails.querySelectorAll('tbody tr')].map(row => [...row.querySelectorAll('td')].map(cell => cell.textContent)))
      .toEqual([
        ['模型服务准入', '未就绪', '必需', 'material_model_service · MATERIAL_DOMAIN_NOT_READY'],
        ['存储空间', '未就绪', '必需', 'storage · STORAGE_MAINTENANCE_FAILED'],
        ['source_exposure', '就绪', '可选', 'source_exposure · SOURCE_EXPOSURE_READY']
      ]);
    await act(async () => button(host, '刷新概况').click());
    expect(readOverview).toHaveBeenCalledTimes(2);
    expect(events).toHaveBeenCalledTimes(1);
    expect(readinessDetails.textContent).toContain('页面初始化时取得的检查快照。刷新概况不会重新执行就绪检查');
    expect(readinessDetails.textContent).toContain('检查时间：2026/10/08 18:55:00（上海时间）');
    await act(async () => root.render(<RuntimeCenter client={client} readiness={{ ...readiness, checked_at: undefined }} onOpenOperation={() => {}} />));
    expect(host.querySelector('details[aria-label="就绪检查"]')?.textContent).toContain('检查时间：未提供');
    await act(async () => root.render(<RuntimeCenter client={client} readiness={{ status: 'degraded', checks: [
      { check_ref: 'transport', status: 'degraded', required: false, reason_code: 'PLAINTEXT_HTTP' }
    ] }} limitedReasons={['模型连接暂不可用']} onOpenOperation={() => {}} />));
    expect(host.querySelector('[aria-label="当前运行提示"]')?.textContent).toContain('模型连接暂不可用');
    expect(host.textContent).toContain('不能据此判定浏览器连接未加密');
    expect(host.querySelector('details[aria-label="就绪检查"]')?.textContent).toContain('PLAINTEXT_HTTP');
    await act(async () => root.render(<RuntimeCenter client={client} readiness={{ status: 'ready', checks: [] }} onOpenOperation={() => {}} />));
    expect(host.querySelector('[aria-label="当前运行提示"]')).toBeNull();
    expect(host.querySelector('details[aria-label="就绪检查"]')).toBeNull();
    expect(readOverview).toHaveBeenCalledTimes(2);
    expect(events).toHaveBeenCalledTimes(1);
    await act(async () => vi.advanceTimersByTimeAsync(2000));
    expect(events.mock.calls[1][0]).toMatchObject({ cursor: 'initial', direction: 'newer' });
    events.mockImplementationOnce((_query, signal) => new Promise((_resolve, reject) => {
      signal?.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')));
    }));
    await act(async () => vi.advanceTimersByTimeAsync(2000));
    await act(async () => { visibility = 'hidden'; document.dispatchEvent(new Event('visibilitychange')); });
    expect(events.mock.calls[2][1]?.aborted).toBe(true);
    await act(async () => vi.advanceTimersByTimeAsync(10000));
    expect(events).toHaveBeenCalledTimes(3);
    events.mockResolvedValue({ ...page, state: 'cursor_expired', follow_cursor: null,
      reason: 'journal_cursor_reclaimed' });
    await act(async () => { visibility = 'visible'; document.dispatchEvent(new Event('visibilitychange')); });
    expect(events.mock.calls[3][0]).toMatchObject({ cursor: 'initial', direction: 'newer' });
    expect(host.textContent).toContain('日志已轮转或回收');
    await act(async () => vi.advanceTimersByTimeAsync(10000));
    expect(events).toHaveBeenCalledTimes(4);
    expect((host.querySelector('input[type=checkbox]') as HTMLInputElement).checked).toBe(false);
    expect((host.querySelector('input[type=checkbox]') as HTMLInputElement).disabled).toBe(true);
    await act(async () => (host.querySelector('input[type=checkbox]') as HTMLInputElement).click());
    expect(events).toHaveBeenCalledTimes(4);
  } finally {
    await act(async () => root.unmount()); host.remove();
    vi.useRealTimers(); vi.restoreAllMocks(); vi.unstubAllGlobals();
  }
});

function emptyPage(): RuntimeLogPage {
  return { events: [], state: 'empty', since: '2026-10-02T00:00:00Z', until: '2026-10-03T00:00:00Z', follow_cursor: 'follow-first' };
}
function emptyOverview(): RuntimeOverview {
  return { observed_at: '2026-10-03T00:00:00Z', knowledge_installation_source_commit: null,
    knowledge_installation_run_ref: null, components: [], capacity: null, log_namespace: 'lyraflock-workbench', log_state: 'empty',
    retention: { maximum_age_seconds: 604800, history_budget_bytes: 1073741824, file_budget_bytes: 33554432, rotation_seconds: 3600 } };
}
function button(host: HTMLElement, title: string) {
  const match = [...host.querySelectorAll('button')].find(item => item.textContent === title);
  if (!match) throw new Error(`button unavailable: ${title}`);
  return match;
}

function logEvent(id: string, timestamp: string): RuntimeLogEvent {
  return { event_id: id, timestamp, source: 'task', level: 'info', event: id, parse_status: 'registered' };
}
function timelineOrder(host: HTMLElement) {
  return [...host.querySelectorAll('.runtime-timeline > li .runtime-event-title strong')].map(item => item.textContent);
}
async function mounted(client: BusinessWorkbenchApiClient, messageAt?: string) {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true); vi.useFakeTimers();
  vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible');
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  await act(async () => root.render(<RuntimeCenter client={client} messageAt={messageAt} onOpenOperation={() => {}} />));
  return { host, close: async () => { await act(async () => root.unmount()); host.remove();
    vi.useRealTimers(); vi.restoreAllMocks(); vi.unstubAllGlobals(); } };
}

it('成员缺少原操作时不发起全局读取，不显示无效筛选或空结果', async () => {
  const client = runtimeClient('member');
  const events = vi.spyOn(client, 'diagnosticEvents');
  const overview = vi.spyOn(client, 'diagnosticOverview');
  const { host, close } = await mounted(client);
  try {
    expect(host.querySelector('a[href="#/processing"]')).not.toBeNull();
    expect(host.querySelector('form, .runtime-timeline, .empty-state')).toBeNull();
    expect(events).not.toHaveBeenCalled();
    expect(overview).not.toHaveBeenCalled();
  } finally { await close(); }
});

it('引用定位收起后仍按完整表单应用，未提交草稿不改变导出范围', async () => {
  const client = runtimeClient();
  vi.spyOn(client, 'diagnosticOverview').mockResolvedValue(emptyOverview());
  const events = vi.spyOn(client, 'diagnosticEvents').mockResolvedValue(emptyPage());
  const exported = vi.spyOn(client, 'diagnosticExport').mockRejectedValue(new Error('offline'));
  const { host, close } = await mounted(client);
  try {
    const form = host.querySelector<HTMLFormElement>('form[aria-label="日志筛选"]')!;
    const filters = form.closest('details')!;
    expect(filters.open).toBe(false);
    filters.open = true;
    const references = form.querySelector<HTMLDetailsElement>('details')!;
    expect(references.open).toBe(false);
    const values = { hours: '1', source: 'task', level: 'error', operation_ref: '01a16737-806b-7a93-bfd7-10f36157ae05',
      trace_id: 'trace-filter', agent_task_ref: 'task_filter', task_ref: '01a16737-806b-7a93-bfd7-10f36157ae06' };
    references.open = true;
    for (const [name, value] of Object.entries(values)) (form.elements.namedItem(name) as HTMLInputElement).value = value;
    references.open = false;
    expect(events).toHaveBeenCalledTimes(1);
    await act(async () => form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true })));
    expect(events).toHaveBeenCalledTimes(2);
    const applied = events.mock.calls[1][0];
    expect(applied).toEqual({ limit: 500, since: new Date(Date.now() - 3600000).toISOString(),
      source: values.source, level: values.level, operation_ref: values.operation_ref, trace_id: values.trace_id,
      agent_task_ref: values.agent_task_ref, task_ref: values.task_ref });
    expect(references.open).toBe(false);
    expect(references.querySelector('summary')?.textContent).toContain('已应用 4 项');
    expect(filters.open).toBe(false);
    expect(filters.querySelector('summary')?.textContent).toContain('4 项引用');
    filters.open = true;
    expect((form.elements.namedItem('trace_id') as HTMLInputElement).value).toBe(values.trace_id);
    (form.elements.namedItem('operation_ref') as HTMLInputElement).value = '';
    await act(async () => button(host, '导出当前筛选').click());
    expect(exported).toHaveBeenCalledWith(applied, expect.any(AbortSignal));
    expect(host.textContent).toContain('诊断导出失败');
    expect((form.elements.namedItem('operation_ref') as HTMLInputElement).value).toBe('');
    await act(async () => button(host, '重置筛选').click());
    expect(events.mock.calls.at(-1)![0]).toEqual({ limit: 500 });
    expect((form.elements.namedItem('trace_id') as HTMLInputElement).value).toBe('');
    expect(filters.open).toBe(false);
    expect(filters.querySelector('summary')?.textContent).toBe('日志筛选');
  } finally { await close(); }
});

it.each(['保持可见', '页面隐藏', '日志拒读'] as const)('%s时导出只采用当前仍有效的结果', async phase => {
  const client = runtimeClient();
  const overview = emptyOverview(); const logs = emptyPage();
  vi.spyOn(client, 'diagnosticOverview').mockResolvedValue(overview);
  const events = vi.spyOn(client, 'diagnosticEvents').mockResolvedValue(logs);
  let finish!: (result: Awaited<ReturnType<BusinessWorkbenchApiClient['diagnosticExport']>>) => void;
  vi.spyOn(client, 'diagnosticExport').mockReturnValue(new Promise(resolve => { finish = resolve; }));
  const createUrl = vi.fn(() => 'blob:runtime-diagnostics'); const revokeUrl = vi.fn();
  vi.stubGlobal('URL', class extends URL { static createObjectURL = createUrl; static revokeObjectURL = revokeUrl; });
  const save = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
  const { host, close } = await mounted(client);
  try {
    await act(async () => button(host, '导出当前筛选').click());
    let rejectRead!: (reason: unknown) => void;
    if (phase === '日志拒读') {
      events.mockReturnValueOnce(new Promise((_resolve, reject) => { rejectRead = reject; }));
      await act(async () => vi.advanceTimersByTimeAsync(2000));
    }
    await act(async () => {
      if (phase === '页面隐藏') {
        vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden');
        document.dispatchEvent(new Event('visibilitychange'));
      } else if (phase === '日志拒读') {
        rejectRead(new BusinessWorkbenchApiError('当前账号不能查看此操作', 'management_access_denied', '', 403));
      }
      finish({ schema_version: 2, logs, overview });
    });
    if (phase === '保持可见') {
      expect(createUrl).toHaveBeenCalledTimes(1); expect(save).toHaveBeenCalledTimes(1);
      expect(revokeUrl).toHaveBeenCalledWith('blob:runtime-diagnostics');
    } else {
      expect(createUrl).not.toHaveBeenCalled(); expect(save).not.toHaveBeenCalled();
    }
    expect(button(host, '导出当前筛选').disabled).toBe(false);
  } finally { await close(); }
});

it('切换外部诊断身份同步表单与查询，轮询保留本次未提交输入和折叠状态', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true); vi.useFakeTimers();
  vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible');
  const client = runtimeClient();
  vi.spyOn(client, 'diagnosticOverview').mockResolvedValue(emptyOverview());
  const events = vi.spyOn(client, 'diagnosticEvents').mockResolvedValue(emptyPage());
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  const show = (operationRef: string, traceId: string, agentTaskRef: string) => act(async () => root.render(
    <RuntimeCenter client={client} operationRef={operationRef} traceId={traceId} agentTaskRef={agentTaskRef} onOpenOperation={() => {}} />));
  try {
    await show('operation-a', 'trace-a', 'task_a');
    const form = host.querySelector<HTMLFormElement>('form')!;
    const references = form.querySelector<HTMLDetailsElement>('details')!;
    expect(references.open).toBe(true);
    (form.elements.namedItem('operation_ref') as HTMLInputElement).value = 'unsaved';
    references.open = false;
    await act(async () => vi.advanceTimersByTimeAsync(2000));
    expect(host.querySelector('form')).toBe(form);
    expect((form.elements.namedItem('operation_ref') as HTMLInputElement).value).toBe('unsaved');
    expect(references.open).toBe(false);
    await show('operation-b', 'trace-b', 'task_b');
    const current = host.querySelector<HTMLFormElement>('form')!;
    for (const [name, value] of Object.entries({ operation_ref: 'operation-b', trace_id: 'trace-b', agent_task_ref: 'task_b' })) {
      expect((current.elements.namedItem(name) as HTMLInputElement).value).toBe(value);
    }
    expect(current.querySelector<HTMLDetailsElement>('details')?.open).toBe(true);
    expect(host.querySelector('[aria-label="运行概况"]')?.closest('details')?.open).toBe(false);
    (current.elements.namedItem('level') as HTMLSelectElement).value = 'error';
    await act(async () => current.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true })));
    expect(events.mock.calls.at(-1)![0].level).toBe('error');
    await act(async () => button(host, '重置筛选').click());
    expect((current.elements.namedItem('level') as HTMLSelectElement).value).toBe('');
    expect(events.mock.calls.at(-1)![0]).toEqual({ limit: 500, operation_ref: 'operation-b', trace_id: 'trace-b', agent_task_ref: 'task_b' });
  } finally {
    await act(async () => root.unmount()); host.remove();
    vi.useRealTimers(); vi.restoreAllMocks(); vi.unstubAllGlobals();
  }
});

it.each(['initial', 'follow', 'older'] as const)('成员日志%s读取被拒后清除事件并停止跟随，不读取全局运行概况', async readKind => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true); vi.useFakeTimers();
  vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible');
  const client = runtimeClient('member');
  const overview = vi.spyOn(client, 'diagnosticOverview');
  const events = vi.spyOn(client, 'diagnosticEvents').mockRejectedValue(
    new BusinessWorkbenchApiError('当前账号不能查看此操作', 'management_access_denied', '', 403));
  if (readKind !== 'initial') {
    const at = emptyPage().since;
    events.mockResolvedValueOnce({ ...emptyPage(), state: 'available', next_cursor: 'older-first',
      events: [logEvent('authorized-event', at)],
      maintenance_summaries: [{ source: 'task', unit_code: 'maintenance', command: 'run-due', count: 1,
        first_at: at, last_at: at }],
      service_summaries: [{ source: 'postgres', unit: 'postgres.service', event: 'external_service_log', level: 'info',
        first_at: at, last_at: at, count: 1 }] });
  }
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  try {
    await act(async () => root.render(<RuntimeCenter client={client}
      operationRef="0190c000-0000-7000-8000-000000000001" onOpenOperation={() => {}} />));
    if (readKind !== 'initial') expect(host.querySelector('.runtime-timeline > li')).not.toBeNull();
    if (readKind === 'older') {
      await act(async () => (host.querySelector('input[type=checkbox]') as HTMLInputElement).click());
      await act(async () => button(host, '读取更早记录').click());
      expect(events.mock.calls[1][0]).toMatchObject({ cursor: 'older-first' });
    }
    await act(async () => vi.advanceTimersByTimeAsync(10000));
    expect(events).toHaveBeenCalledTimes(readKind === 'initial' ? 1 : 2);
    expect(overview).not.toHaveBeenCalled();
    expect(host.textContent).toContain('当前账号不能查看此操作');
    expect(host.querySelector('.runtime-timeline > li')).toBeNull();
    expect(host.querySelector('[aria-label="已读取页面的维护空转汇总"]')).toBeNull();
    expect(host.querySelector('[aria-label="正常服务事件摘要"]')).toBeNull();
    expect(host.textContent).not.toContain('读取更早记录');
    expect((host.querySelector('input[type=checkbox]') as HTMLInputElement).disabled).toBe(true);
  } finally {
    await act(async () => root.unmount()); host.remove();
    vi.useRealTimers(); vi.restoreAllMocks(); vi.unstubAllGlobals();
  }
});

it('概况和事件同时失联只提示一次，恢复概况后显示容器实况并保留事件错误', async () => {
  const client = runtimeClient();
  const offline = new BusinessWorkbenchApiError('运行日志暂时无法读取', 'diagnostics_source_unavailable', '', 503);
  vi.spyOn(client, 'diagnosticEvents').mockRejectedValue(offline);
  vi.spyOn(client, 'diagnosticOverview').mockRejectedValueOnce(offline).mockResolvedValue({
    ...emptyOverview(), components: [{kind: 'container', unit: 'project/web', state: 'running', container_id: 'a'.repeat(64)}],
    retention: {kind: 'container_index', maximum_age_seconds: 3600, maximum_events: 16000}
  });
  const { host, close } = await mounted(client);
  try {
    expect(host.querySelectorAll('[role="alert"]')).toHaveLength(1);
    expect(host.textContent).toContain('运行概况和日志暂时无法读取');
    await act(async () => button(host, '刷新概况').click());
    expect(host.querySelector('[role="alert"]')?.textContent).toBe(offline.message);
    expect(host.textContent).toContain('project/web');
    expect(host.textContent).toContain('最长 1 小时 · 最近 16,000 条');
  } finally { await close(); }
});

it('概况首次失败仍重试，日志暂停不阻止概况刷新，陈旧快照成功后清除自身错误', async () => {
  const client = runtimeClient();
  const overview = vi.spyOn(client, 'diagnosticOverview').mockRejectedValueOnce(new Error('offline'))
    .mockResolvedValueOnce(emptyOverview()).mockRejectedValueOnce(new Error('offline')).mockResolvedValue(emptyOverview());
  const events = vi.spyOn(client, 'diagnosticEvents').mockResolvedValue(emptyPage());
  const { host, close } = await mounted(client);
  try {
    expect(host.textContent).toContain('尚未取得概况，将继续重试');
    await act(async () => (host.querySelector('input[type=checkbox]') as HTMLInputElement).click());
    await act(async () => vi.advanceTimersByTimeAsync(10000));
    expect(overview).toHaveBeenCalledTimes(2); expect(events).toHaveBeenCalledTimes(1);
    expect(host.textContent).not.toContain('运行概况暂时无法读取');
    await act(async () => vi.advanceTimersByTimeAsync(10000));
    expect(host.textContent).toContain('当前显示上次快照，信息已陈旧');
    expect(host.textContent).toContain('2026');
    await act(async () => button(host, '刷新概况').click());
    expect(overview).toHaveBeenCalledTimes(4); expect(events).toHaveBeenCalledTimes(1);
    expect(host.textContent).not.toContain('陈旧快照');
    expect(host.textContent).toContain('日志接收');
  } finally { await close(); }
});

it('首次 partial 无游标重试，历史页与增量读取串行且分别保存游标', async () => {
  const client = runtimeClient();
  vi.spyOn(client, 'diagnosticOverview').mockResolvedValue(emptyOverview());
  let completeHistory: ((result: RuntimeLogPage) => void) | undefined;
  const events = vi.spyOn(client, 'diagnosticEvents').mockResolvedValueOnce({ ...emptyPage(), state: 'partial',
    reason: 'collection_budget_reached', follow_cursor: null }).mockResolvedValueOnce({ ...emptyPage(), next_cursor: 'older-first' });
  const { host, close } = await mounted(client);
  try {
    await act(async () => vi.advanceTimersByTimeAsync(2000));
    expect(events).toHaveBeenCalledTimes(2);
    expect(events.mock.calls[1][0]).toMatchObject({ since: emptyPage().since, until: emptyPage().until });
    events.mockImplementationOnce(() => new Promise(resolve => { completeHistory = resolve; }));
    await act(async () => button(host, '读取更早记录').click());
    expect(events.mock.calls[2][0]).toMatchObject({ cursor: 'older-first' });
    await act(async () => vi.advanceTimersByTimeAsync(2000));
    expect(events).toHaveBeenCalledTimes(3);
    await act(async () => completeHistory!({ ...emptyPage(), next_cursor: 'older-second' }));
    events.mockResolvedValue({ ...emptyPage(), next_cursor: 'follow-second' });
    await act(async () => vi.advanceTimersByTimeAsync(2000));
    expect(events.mock.calls[3][0]).toMatchObject({ direction: 'newer', cursor: 'follow-first' });
    await act(async () => button(host, '刷新概况').click());
    await act(async () => button(host, '读取更早记录').click());
    expect(events.mock.calls[4][0]).toMatchObject({ cursor: 'older-second' });
    expect(events.mock.calls[4][0]).not.toHaveProperty('direction', 'newer');
  } finally { await close(); }
});

it('oneshot 执行、等待、失败与目录就绪分别解释，缺历史不宣告成功，失败子项完整展示', async () => {
  const client = runtimeClient();
  const service = { unit: 'task.service', observation: 'available' as const, load_state: 'loaded',
    service_type: 'oneshot', remain_after_exit: false, active_state: 'inactive', sub_state: 'dead', result: 'success',
    exit_code: 0, exit_status: 0, main_pid: 0, control_pid: 0 };
  const timer = { unit: 'task.timer', observation: 'available' as const, load_state: 'loaded', active_state: 'active',
    sub_state: 'waiting', enabled_state: 'enabled' };
  vi.spyOn(client, 'diagnosticOverview').mockResolvedValue({ ...emptyOverview(), components: [
    { unit: 'waiting.service', kind: 'scheduled_task', service, timer },
    { unit: 'running.service', kind: 'scheduled_task', service: { ...service, active_state: 'activating', control_pid: 12 }, timer },
    { unit: 'failed.service', kind: 'scheduled_task', service: { ...service, active_state: 'failed' }, timer: { ...timer, active_state: 'inactive', sub_state: 'dead', enabled_state: 'disabled' } },
    { unit: 'runtime.service', kind: 'persistent_service', service: { ...service, remain_after_exit: true, active_state: 'active', sub_state: 'exited' } },
  ] });
  vi.spyOn(client, 'diagnosticEvents').mockResolvedValue({ ...emptyPage(), events: [{ event_id: 'batch', timestamp: emptyOverview().observed_at,
    source: 'task', level: 'error', event: 'maintenance_result', parse_status: 'registered', worker_failures: [
      { operation_ref: 'op-first', outbox_ref: 'outbox-first', task_type: 'access-change-publish', phase: 'execution',
        failure_code: 'worker_execution_failed', attempt_count: '18446744073709551615', matched: true },
      { operation_ref: 'op-second', outbox_ref: 'outbox-second', task_type: 'access-change-publish', phase: 'cleanup',
        failure_code: 'worker_execution_failed', attempt_count: '1', matched: false },
    ] }] });
  const { host, close } = await mounted(client);
  try {
    for (const text of ['等待下次调度', '本轮执行中', '执行失败', '调度停用', '运行目录已就绪', '本机未保留最近执行记录',
      '工作器失败 · 2 项', '筛选命中', '18446744073709551615', 'outbox-first', 'outbox-second']) expect(host.textContent).toContain(text);
    expect(host.textContent).not.toContain('最近一轮执行成功'); expect(host.textContent).not.toContain('正文已隐藏');
  } finally { await close(); }
});

it('校准阻断、无执行记录和读取失败分开；运行中的进程不沿用旧退出结果', () => {
  const host = document.createElement('div');
  const now = '2026-10-23T15:00:00Z';
  const service = { unit: 'custom-evaluation.service', observation: 'available' as const, load_state: 'loaded',
    active_state: 'inactive', sub_state: 'dead', service_type: 'oneshot', result: 'success', exit_code: 0, exit_status: 0 };
  const timer = { unit: 'custom-evaluation.timer', observation: 'available' as const, load_state: 'loaded',
    active_state: 'inactive', sub_state: 'dead', enabled_state: 'disabled', next_trigger_monotonic: '3month 6d' };
  host.innerHTML = renderToStaticMarkup(<RuntimeComponents components={[
    { unit: service.unit, service, timer, kind: 'scheduled_task', activation_blocker: 'evaluation_calibration_required' },
    { unit: 'unavailable.service', service: { ...service, observation: 'unavailable' }, timer,
      kind: 'scheduled_task', activation_blocker: 'evaluation_calibration_unavailable' },
    { unit: 'running.service', service: { ...service, active_state: 'activating', control_pid: 42,
      invocation_id: 'a'.repeat(32), started_at: now, exited_at: '2026-10-22T15:00:00Z', exit_code: 1 }, kind: 'operation_task' },
    { unit: 'complete.service', service: { ...service, invocation_id: 'b'.repeat(32), started_at: now,
      exited_at: '2026-10-23T15:01:00Z', exit_code: 1 }, kind: 'operation_task' },
    { unit: 'runtime-unavailable.service', service, timer,
      kind: 'scheduled_task', activation_blocker: 'evaluation_runtime_unavailable' },
  ]} />);
  const cards = host.querySelectorAll('article');
  expect(cards[0].textContent).toContain('本机未保留最近执行记录');
  expect(cards[0].textContent).toContain('当前版本尚未完成开发样本校准');
  expect(cards[0].textContent).toContain('调度未运行');
  expect(cards[0].textContent).toContain('非剩余时长');
  expect(cards[0].textContent).not.toContain('执行成功');
  expect(cards[1].textContent).toContain('服务观察失败');
  expect(cards[1].textContent).toContain('评测校准条件暂时无法核验');
  expect(cards[2].textContent).toContain('本轮执行中');
  expect(cards[2].textContent).not.toContain('执行成功');
  expect(cards[3].textContent).toContain('最近一轮执行成功（宿主结果）');
  expect(cards[4].textContent).toContain('独立评测暂存库尚未就绪');
  expect(cards[4].textContent).not.toContain('尚未完成开发样本校准');
  expect([...host.querySelectorAll('details')].every(details => !details.open)).toBe(true);
});

it('摘要按实际高度稳定排序，仅同行补齐；详情不重排，尺寸观察在离页时释放', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host);
  const heights = new Map([['long', 120], ['short-b', 40], ['medium', 80], ['short-a', 40]]);
  let columns = '280px 280px', width = 600;
  const rect = (height: number) => ({ width, height, x: 0, y: 0, top: 0, left: 0, right: width, bottom: height, toJSON: () => ({}) });
  vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
    return rect(this.classList.contains('runtime-component-summary') ? heights.get(this.parentElement!.dataset.componentUnit!)! : 600);
  });
  vi.spyOn(window, 'getComputedStyle').mockImplementation(() => ({ gridTemplateColumns: columns }) as CSSStyleDeclaration);
  let notify: ResizeObserverCallback = () => {}, scheduled: FrameRequestCallback | undefined;
  const disconnect = vi.fn(), observe = vi.fn();
  vi.stubGlobal('ResizeObserver', class {
    constructor(callback: ResizeObserverCallback) { notify = callback; }
    observe = observe; disconnect = disconnect;
  });
  const request = vi.fn((callback: FrameRequestCallback) => { scheduled = callback; return 1; });
  const cancel = vi.fn();
  vi.stubGlobal('requestAnimationFrame', request); vi.stubGlobal('cancelAnimationFrame', cancel);
  const emit = (target: Element, height: number) => notify([{ target, contentRect: rect(height) } as ResizeObserverEntry], {} as ResizeObserver);
  const units = () => [...host.querySelectorAll<HTMLElement>('article')].map(card => card.dataset.componentUnit);
  const rowHeights = () => [...host.querySelectorAll<HTMLElement>('article')].map(card => card.style.getPropertyValue('--runtime-summary-height'));
  const components: RuntimeOverview['components'] = [...heights.keys()].map(unit => ({ unit, kind: 'persistent_service',
    service: { unit, observation: 'available', load_state: 'loaded', active_state: 'active', main_pid: 1 } }));
  try {
    await act(async () => root.render(<RuntimeComponents components={components} />));
    expect(units()).toEqual(['short-b', 'short-a', 'medium', 'long']);
    expect(rowHeights()).toEqual(['40px', '40px', '120px', '120px']);
    expect(observe).toHaveBeenCalledTimes(5);
    const grid = host.querySelector('.runtime-components')!;
    const details = host.querySelector<HTMLDetailsElement>('[data-component-unit="long"] details')!;
    details.open = true;
    emit(grid, 1000);
    expect(request).not.toHaveBeenCalled();
    expect(units()).toEqual(['short-b', 'short-a', 'medium', 'long']);
    columns = '280px'; width = 280;
    emit(grid, 1000); emit(grid, 1000);
    expect(request).toHaveBeenCalledTimes(1);
    await act(async () => scheduled!(0));
    expect(rowHeights()).toEqual(['40px', '40px', '80px', '120px']);
    heights.set('medium', 160);
    const summary = host.querySelector('[data-component-unit="medium"] .runtime-component-summary')!;
    emit(summary, 160);
    await act(async () => scheduled!(0));
    expect(units()).toEqual(['short-b', 'short-a', 'long', 'medium']);
    expect(host.querySelector('[data-component-unit="long"] details')).toBe(details);
    expect(details.open).toBe(true);
    heights.set('added', 40);
    await act(async () => root.render(<RuntimeComponents components={[
      {kind: 'container', unit: 'added', state: 'paused', container_id: null}, ...components.filter(card => card.unit !== 'short-a')
    ]} />));
    expect(units()).toEqual(['added', 'short-b', 'long', 'medium']);
    expect(host.querySelector('[data-component-unit="added"]')?.textContent).toContain('已暂停');
    expect(host.querySelector('[data-component-unit="long"] details[open]')).toBe(details);
    heights.set('medium', 180); emit(summary, 180);
  } finally {
    await act(async () => root.unmount()); host.remove();
    expect(disconnect).toHaveBeenCalledTimes(2); expect(cancel).toHaveBeenCalledOnce();
    vi.restoreAllMocks(); vi.unstubAllGlobals();
  }
});

it('历史来源不可用保留可重试游标，成功只清除日志自身错误', async () => {
  const client = runtimeClient();
  vi.spyOn(client, 'diagnosticOverview').mockRejectedValue(new Error('overview offline'));
  const events = vi.spyOn(client, 'diagnosticEvents').mockResolvedValueOnce({ ...emptyPage(), next_cursor: 'older-first' })
    .mockResolvedValueOnce({ ...emptyPage(), state: 'unavailable', next_cursor: null, reason: 'journal_unavailable' })
    .mockResolvedValue(emptyPage());
  const { host, close } = await mounted(client);
  try {
    await act(async () => button(host, '读取更早记录').click());
    expect(host.textContent).toContain('日志来源不可读');
    await act(async () => button(host, '读取更早记录').click());
    expect(events.mock.calls[2][0]).toMatchObject({ cursor: 'older-first' });
    expect(host.textContent).not.toContain('日志来源不可读');
    expect(host.textContent).toContain('运行概况暂时无法读取');
  } finally { await close(); }
});

it('首次、历史页与跟随按原始小数秒排序，去重不改等时刻顺序，原时刻无需另请求', async () => {
  const client = runtimeClient();
  vi.spyOn(client, 'diagnosticOverview').mockResolvedValue(emptyOverview());
  const raw = '2026-10-09T00:00:01.123999999Z';
  const initial = { ...emptyPage(), state: 'available' as const, next_cursor: 'older', events: [
    logEvent('whole', '2026-10-09T00:00:01Z'), logEvent('micro-low', '2026-10-09T00:00:01.123001Z'),
    logEvent('micro-high', raw), logEvent('equal', '2026-10-09T08:00:01.123999999+08:00'),
    logEvent('invalid-one', 'invalid'), logEvent('invalid-two', '2026-02-30T00:00:00Z')
  ] };
  const reads = vi.spyOn(client, 'diagnosticEvents').mockResolvedValueOnce(initial)
    .mockResolvedValueOnce({ ...emptyPage(), events: [logEvent('older', '2026-10-09T00:00:00.999999Z'),
      logEvent('micro-high', raw)] })
    .mockResolvedValueOnce({ ...emptyPage(), events: [logEvent('newer', '2026-10-09T00:00:02Z'),
      logEvent('equal-new', raw)] });
  const { host, close } = await mounted(client);
  try {
    expect(timelineOrder(host)).toEqual(['micro-high', 'equal', 'micro-low', 'whole', 'invalid-one', 'invalid-two']
      .map(id => `运行事件（${id}）`));
    const first = host.querySelector('.runtime-timeline > li')!;
    expect(first.querySelector('time')?.textContent).toBe('2026/10/09 08:00:01.123（上海时间）');
    expect(host.querySelectorAll('.runtime-event-title time')[3].textContent).toBe('2026/10/09 08:00:01（上海时间）');
    const details = first.querySelector('details')!;
    expect(details.open).toBe(false); expect(details.querySelector('summary')?.textContent).toBe('原始时刻与标识');
    await act(async () => { details.open = true; details.dispatchEvent(new Event('toggle')); });
    expect(details.querySelector('p')?.textContent).toBe(raw); expect(reads).toHaveBeenCalledTimes(1);
    await act(async () => button(host, '读取更早记录').click());
    expect(timelineOrder(host)).toEqual(['micro-high', 'equal', 'micro-low', 'whole', 'older', 'invalid-one', 'invalid-two']
      .map(id => `运行事件（${id}）`));
    await act(async () => vi.advanceTimersByTimeAsync(2000));
    expect(timelineOrder(host)).toEqual(['newer', 'micro-high', 'equal', 'equal-new', 'micro-low', 'whole', 'older', 'invalid-one', 'invalid-two']
      .map(id => `运行事件（${id}）`));
    expect(host.textContent).toContain('时间无效');
    expect(JSON.stringify(initial)).toContain(raw);
  } finally { await close(); }
});

it('无游标部分结果重读仍排序，替换摘要页不重复累计，完整小数决定范围', async () => {
  const client = runtimeClient();
  vi.spyOn(client, 'diagnosticOverview').mockResolvedValue(emptyOverview());
  const whole = '2026-10-09T00:00:01Z', low = '2026-10-09T00:00:01.123001Z', high = '2026-10-09T00:00:01.123999Z';
  const summaryPage = (first: string, last: string, count: number): Pick<RuntimeLogPage, 'maintenance_summaries' | 'service_summaries'> => ({
    maintenance_summaries: [{ source: 'task', unit_code: 'maintenance', command: 'run-due', first_at: first, last_at: last, count }],
    service_summaries: [{ source: 'postgres', unit: 'postgres.service', event: 'external_service_log', level: 'info',
      first_at: first, last_at: last, count }]
  });
  vi.spyOn(client, 'diagnosticEvents').mockResolvedValueOnce({ ...emptyPage(), state: 'partial', follow_cursor: null,
    events: [logEvent('low', low), logEvent('high', high)], ...summaryPage(low, low, 1) })
    .mockResolvedValueOnce({ ...emptyPage(), next_cursor: 'older', events: [logEvent('whole', whole), logEvent('high', high)],
      ...summaryPage(whole, whole, 2) })
    .mockResolvedValueOnce({ ...emptyPage(), ...summaryPage(low, high, 3) })
    .mockResolvedValueOnce({ ...emptyPage(), next_cursor: 'follow-second', ...summaryPage('bad-first', 'bad-last', 4) })
    .mockResolvedValueOnce({ ...emptyPage(), next_cursor: 'follow-third', ...summaryPage('2026-10-09T00:00:00Z', '2026-10-09T00:00:02Z', 5) });
  const { host, close } = await mounted(client);
  const bounds = (label: string) => [...host.querySelectorAll(`[aria-label="${label}"] time`)].map(item => item.getAttribute('datetime'));
  try {
    expect(timelineOrder(host)).toEqual(['运行事件（high）', '运行事件（low）']);
    expect(host.querySelector('.runtime-log-day')?.textContent).toBe('2026-10-09（上海时间）');
    const stamp = host.querySelector('.runtime-event-title time')!;
    expect(stamp.textContent).toBe('08:00:01.123');
    expect(stamp.getAttribute('aria-label')).toBe('2026/10/09 08:00:01.123（上海时间）');
    expect(stamp.getAttribute('datetime')).toBe(high);
    await act(async () => vi.advanceTimersByTimeAsync(2000));
    expect(timelineOrder(host)).toEqual(['运行事件（high）', '运行事件（whole）']);
    await act(async () => button(host, '读取更早记录').click());
    for (const label of ['已读取页面的维护空转汇总', '正常服务事件摘要']) expect(bounds(label)).toEqual([whole, high]);
    expect(host.querySelector('[aria-label="已读取页面的维护空转汇总"]')?.textContent).toContain('5 次');
    await act(async () => vi.advanceTimersByTimeAsync(2000));
    await act(async () => vi.advanceTimersByTimeAsync(2000));
    for (const label of ['已读取页面的维护空转汇总', '正常服务事件摘要']) {
      expect(bounds(label)).toEqual(['bad-first', 'bad-last']);
      expect(host.querySelector(`[aria-label="${label}"]`)?.textContent).toContain('时间无效');
    }
  } finally { await close(); }
});

it.each([
  ['2026-10-09T00:00:01.123001Z', '2026-10-09T00:00:01.123999Z', true],
  ['2026-10-09T08:00:01.123999+08:00', '2026-10-09T00:00:01.123999Z', false],
  ['invalid', '2026-10-09T00:00:01Z', false],
  ['2026-10-09T00:00:00Z', 'invalid', false],
  [undefined, undefined, false]
])('保留期提示只采用两个有效原时刻 %s / %s', async (messageAt, retainedFrom, expired) => {
  const client = runtimeClient();
  vi.spyOn(client, 'diagnosticOverview').mockResolvedValue({ ...emptyOverview(), retained_from: retainedFrom });
  vi.spyOn(client, 'diagnosticEvents').mockResolvedValue(emptyPage());
  const { host, close } = await mounted(client, messageAt);
  try { expect(host.textContent?.includes('诊断记录已过保留期')).toBe(expired); }
  finally { await close(); }
});
