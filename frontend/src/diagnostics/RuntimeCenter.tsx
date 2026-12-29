/** 运行概况与安全日志时间线；只在当前可见页面按游标跟随，业务恢复回到原操作详情。 */
import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from 'react';
import { BusinessWorkbenchApiClient, BusinessWorkbenchApiError, type RuntimeLogEvent, type RuntimeLogPage, type RuntimeLogQuery,
  type BootstrapData, type RuntimeOverview } from '../api/client';
import { commonProjectDay, compareProjectTimes, formatProjectClock, formatProjectTime, projectTimeKey } from '../shared/projectTime';
import { AuthorizationMetrics } from './AuthorizationMetrics';
import { RuntimeComponents } from './RuntimeComponents';
import './RuntimeCenter.css';
import { PageLayout, PageNotice } from '../shared/PageLayout';

type ServiceSummary = NonNullable<RuntimeLogPage['service_summaries']>[number];
type MaintenanceSummary = NonNullable<RuntimeLogPage['maintenance_summaries']>[number];
const retainedSummaryPages = 100;

const sourceNames: Record<RuntimeLogEvent['source'], string> = {
  workbench: '工作台', https: 'HTTPS', postgres: 'PostgreSQL', qdrant: 'Qdrant', tei: 'TEI', task: '后台任务'
};
const levelNames: Readonly<Record<RuntimeLogEvent['level'], string>> = {
  debug: '调试', info: '信息', warning: '警告', error: '错误', critical: '严重错误', unknown: '级别未核实'
};
const maintenanceUnits: Record<string, string> = {
  maintenance: '索引维护', deletion: '删除维护', evaluation: '评测维护', 'access-change': '权限发布'
};
const filterStates = { failed: '失败', rejected: '已拒绝', cancelled: '已取消', disconnected: '连接已断开',
  degraded: '完成，需复核', completed: '阶段结束' };
const readinessNames = new Map([
  ['process', '服务进程'], ['transport', '服务端传输'], ['observability', '运行监测'],
  ['storage', '存储空间'], ['plugins', '插件'], ['material_model_service', '模型服务准入'], ['model_upstream', '模型服务连接']
]);
const readinessStates = { ready: '就绪', degraded: '部分受限', not_ready: '未就绪' };
const stateNames: Record<string, string> = { ...filterStates, active: '运行中', inactive: '已停止', transitioning: '切换中',
  unknown: '状态未知', started: '开始', success: '成功', succeeded: '已完成', result_unknown: '结果待核对',
  accepted: '已接收', running: '运行中', canceled: '已取消', orphaned: '缺少任务归属',
  denied: '已拒绝', ok: '正常', error: '出错',
  failed_retryable: '失败（可重试）', failed_terminal: '失败（不可重试）',
  imports_paused: '暂停新导入', writes_blocked: '暂停普通写入', emergency: '紧急容量', normal: '容量正常' };
const reasonNames: Record<string, string> = { page_limit_reached: '已到本页数量上限，可继续读取。',
  journal_source_missing: '部分已登记的日志来源不可读。',
  log_sources_incomplete: '部分实例日志尚未取得，已取得的记录仍可查看。',
  log_cursor_expired: '日志读取位置已失效，请刷新后继续。',
  scan_limit_reached: '已到扫描数量预算，可继续读取或缩小筛选范围。', collection_budget_reached: '已到 5 秒收集预算，当前为部分结果。',
  journal_unavailable: '日志来源不可读，当前结果可能不完整。', journal_cursor_reclaimed: '日志已轮转或回收，请刷新建立新的读取位置。',
  evaluation_calibration_required: '评测尚未完成校准，请先运行受控校准。',
  knowledge_version_build_finalization_not_ready: '知识版本的构建收尾尚未就绪，请查看原操作。',
  broker_observation_failed: '任务代理的执行结果读取失败，请查看原操作。',
  postgres_statement_failed: '数据库语句执行失败，请按操作引用核对数据库记录。',
  log_forward_unavailable: '日志转发暂不可用，当前记录可能不完整。',
  log_format_unregistered: '收到未登记格式的日志，分类信息暂不可得。',
  collection_byte_budget_reached: '已到响应字节预算，完整记录留待下一页读取。',
  log_forward_truncated: '日志转发内容已截断，请缩小查看范围。' };
const phases: Record<string, string> = { dispatch: '任务派发', import: '导入', build: '构建', parse: '解析',
  read_sources: '读取来源', execution_sources: '执行来源', execution_identity: '执行身份', execution_tool: '执行工具',
  control_queue: '等待控制资源', binding_verification: '运行身份核验', resource_preparation: '准备运行资源',
  cleanup_worker_wait: '等待清理工作器退出', cleanup_verification: '核验清理结果',
  vector_reuse: '复用向量',
  embedding: '生成向量', vector_write: '写入向量', catalog_append: '登记证据', evaluation: '评测', revoke: '撤权',
  cleanup: '清理', finalizing: '最终核验', reconcile: '结果对账', service: '服务', authentication: '账户',
  task_queue_wait: '任务模型排队', admission_wait: '模型准入等待', provider_execution: '模型提供方执行',
  first_public_content: '首段正文到达', tool_parameters_ready: '工具参数完整可用' };
type OcrDiagnostic = NonNullable<RuntimeLogEvent['ocr']>;
const ocrPhases: Record<OcrDiagnostic['phase'], string> = {
  queue_wait: '等待 OCR 消费者', admission_wait: '等待模型许可', binding: 'OCR 配置核验',
  engine: 'OCR 引擎执行', response: 'OCR 响应核验', validation: 'OCR 结构校验', result: 'OCR 结果采用',
  persistence: 'OCR 结果落库', cancel: 'OCR 取消操作',
};
const answerStreamPhases: Record<string, string> = { first_publish: '首段正文已发布',
  summary: '正文发布汇总', transport_summary: '正文传输汇总' };
const streamEndReasons: Record<string, string> = { completed: '已完成', terminal: '已发出终态',
  tool_turn: '进入工具调用', cancelled: '已取消', rejected: '已拒绝', failed: '执行失败',
  revoked: '授权已撤销', interrupted: '执行中断', truncated: '输出被截断', timeout: '执行超时',
  conflict: '提交冲突', window_expired: '传输窗口结束', send_timeout: '发送超时',
  transport_error: '传输错误', stream_error: '答案流错误' };
const actions: Record<string, string> = { answer: '直接回答', query: '查询资料', tool: '调用工具', clarify: '请求澄清' };
const knowledgeStates: Record<string, string> = { selected: '已选择资料范围', not_selected: '未选择资料范围',
  disabled: '本条关闭资料', unavailable: '资料查询暂不可用' };
const materialStates: Record<string, string> = {
  not_requested: '本条未请求文件资料', no_material_context: '本条没有可用的文件内容',
  citation_only: '本条仅有文件引用', material_snippets_available: '本条已有可用的文件片段'
};
const registeredEvents: Record<string, string> = {
  'conversation.input': '收到对话输入', 'frontend.diagnostic': '前端诊断',
  'http.server.request.started': '收到 HTTP 请求', 'http.server.request.completed': 'HTTP 请求已结束',
  'http.client.request.started': '发起 HTTP 请求', 'http.client.request.completed': 'HTTP 请求已结束',
  'http.edge.request.completed': 'HTTPS 请求已结束',
  'model.provider.request': '发起模型请求', 'model.provider.response': '模型调用已结束',
  'model.gateway.phase': '模型调用阶段耗时',
  'task.authorization': '任务读取与核权计量',
  'task.answer.stream': '正文流观测',
  'upstream.http.request': '发起上游 HTTP 请求', 'upstream.http.response': '上游 HTTP 调用已结束',
  'internal.failure': '内部步骤失败', task_failure: '后台任务失败',
  workbench_login: '账号已登录', workbench_logout: '账号已退出',
  workbench_sessions_revoked: '账号会话已撤销', workbench_password_changed: '账号密码已更改',
  workbench_login_denied: '账号登录被拒绝', workbench_knowledge_operation: '文件资料操作状态已更新',
  management_followup_unavailable: '原操作已保留，后台唤醒暂不可用', runtime_exception: '服务运行时异常',
  postgres_driver_event: '数据库连接与事务事件',
  network_sdk_event: '外部协议与连接事件',
  workbench_upload_cleanup_failed: '上传清理失败，请查看原上传记录并核对接收状态',
  runtime_failure_location: '已记录错误位置', runtime_phase: '运行阶段已记录',
  external_service_log: '外部服务事件', service_lifecycle: '服务生命周期',
  qdrant_greeting: 'Qdrant 启动信息', docker_container_name: '容器身份回显',
  operation_status: '操作状态已输出（请以原操作详情为准）',
  maintenance_result: '后台维护结果',
  caddy_admin_endpoint_disabled: 'Caddy 管理端点已关闭', caddy_upstream_connection_refused: '工作台上游拒绝连接',
  caddy_upstream_response_incomplete: '工作台上游响应中断',
  uvicorn_invalid_http_request: 'HTTP 请求格式无效',
  tei_hostname_fallback: 'TEI 使用默认监听地址', qdrant_initialization_marker_failed: 'Qdrant 初始化标记写入失败',
  postgres_hba_connection_rejected: 'PostgreSQL 访问规则拒绝连接'
};

function intervalLabel(seconds: number) {
  if (seconds > 0 && seconds % 86400 === 0) return `${seconds / 86400} 天`;
  if (seconds > 0 && seconds % 3600 === 0) return `${seconds / 3600} 小时`;
  if (seconds > 0 && seconds % 60 === 0) return `${seconds / 60} 分钟`;
  return `${seconds.toLocaleString('zh-CN')} 秒`;
}

function time(value: string | null | undefined) { return formatProjectTime(value, { fallback: '未取得', precision: 'second' }); }
/** 日志代码仍可对账；人读区域先写明已知含义，未知代码只标识来源，不猜测原因。 */
function reasonText(code: string) { return reasonNames[code] ?? `原因代码：${code}`; }
function readStatus(page: RuntimeLogPage) {
  const names = page.missing_sources?.map(source => source === 'knowledge' ? '知识服务' : source === 'workbench' ? '工作台' : source);
  return [page.reason ? reasonText(page.reason) : '日志来源暂时不可读。', names?.length ? `缺失来源：${names.join('、')}` : ''].filter(Boolean).join(' ');
}
function eventTitle(event: RuntimeLogEvent) {
  if (event.ocr) return ocrPhases[event.ocr.phase];
  if (event.event === 'task.answer.stream' && event.phase && answerStreamPhases[event.phase]) {
    return answerStreamPhases[event.phase];
  }
  if (event.event === 'model.gateway.phase' && event.phase === 'first_generation') return '首个生成事件';
  if (event.phase && phases[event.phase]) return `${phases[event.phase]}阶段`;
  const code = event.event ?? 'unregistered_log';
  return registeredEvents[code] ?? `运行事件（${code}）`;
}
function OcrDetails({ value }: { value: OcrDiagnostic }) {
  return <>
    {value.field_path && <p>校验位置 <code>{value.field_path}</code></p>}
    {value.adapter && <p>{value.adapter === 'unlimited' ? '专用 OCR' : '视觉语言模型'}
      {value.adapter !== 'unlimited' && value.mode && ` · 思考${value.mode === 'on' ? '开启' : '关闭'}`}
      {value.configuration_revision != null && ` · 配置修订 ${value.configuration_revision}`}
      {value.timeout_ms != null && ` · 时限 ${value.timeout_ms} ms`}</p>}
    {value.deployment_revision && <p className="reference">部署修订 <code>{value.deployment_revision}</code></p>}
    {value.finish_reason && <p>引擎结束原因 <code>{value.finish_reason}</code></p>}
    {value.content_present != null && <p>{value.content_present ? '收到正文' : '正文缺失'}</p>}
    {value.max_output_tokens != null && <p>输出上限 {value.max_output_tokens} token
      {' · '}完成用量 {value.output_tokens ?? '未报告'} · 推理用量 {value.reasoning_tokens ?? '未报告'}</p>}
    {value.block_count != null && <p>解析 {value.block_count} 块
      {value.unsupported_blocks != null && ` · 未支持类型 ${value.unsupported_blocks} 块`}
      {value.equation_blocks != null && ` · 公式 ${value.equation_blocks} 块`}</p>}
    {value.request_trace_id && <p className="reference">操作请求 {value.request_trace_id}</p>}
  </>;
}
function readError(reason: unknown, fallback: string) {
  return reason instanceof BusinessWorkbenchApiError ? reason.message : fallback;
}
function mergeEvents(previous: RuntimeLogEvent[], incoming: RuntimeLogEvent[]) {
  return [...new Map([...previous, ...incoming].map(event => [event.event_id, event])).values()]
    .map(event => ({ event, key: projectTimeKey(event.timestamp) }))
    .sort((a, b) => {
      if (a.key === null) return b.key === null ? 0 : 1;
      if (b.key === null) return -1;
      return a.key > b.key ? -1 : a.key < b.key ? 1 : 0;
    }).slice(0, 2000).map(item => item.event);
}
/** 摘要任一页的边界未知时，合并后该边界仍未知，不能用其他页的时间掩盖。 */
function summaryBoundary(previous: string, incoming: string, edge: 'first' | 'last') {
  const order = compareProjectTimes(previous, incoming);
  if (order === null) return projectTimeKey(previous) === null ? previous : incoming;
  return (edge === 'first' ? order <= 0 : order >= 0) ? previous : incoming;
}
function mergeMaintenance(previous: MaintenanceSummary[], incoming: MaintenanceSummary[]) {
  const merged = new Map(previous.map(item => [`${item.unit_code}:${item.command}`, item]));
  for (const item of incoming) {
    const key = `${item.unit_code}:${item.command}`;
    const old = merged.get(key);
    merged.set(key, old ? { ...old, count: old.count + item.count,
      first_at: summaryBoundary(old.first_at, item.first_at, 'first'),
      last_at: summaryBoundary(old.last_at, item.last_at, 'last') } : item);
  }
  return [...merged.values()].sort((a, b) => a.unit_code.localeCompare(b.unit_code));
}

export function RuntimeCenter({ client, operationRef, traceId, agentTaskRef, messageAt, readiness, limitedReasons = [], onOpenOperation }: {
  client: BusinessWorkbenchApiClient; operationRef?: string; traceId?: string; agentTaskRef?: string; messageAt?: string;
  readonly readiness?: Readonly<BootstrapData['readiness']>;
  readonly limitedReasons?: readonly string[];
  onOpenOperation: (ref: string) => void;
}) {
  const canInspectRuntime = client.sessionIdentity?.role === 'platform_admin';
  const entryQuery = useMemo<RuntimeLogQuery>(() => ({ operation_ref: operationRef || undefined,
    trace_id: traceId || undefined, agent_task_ref: agentTaskRef || undefined, limit: 500 }),
    [operationRef, traceId, agentTaskRef]);
  const scoped = Boolean(operationRef || traceId || agentTaskRef);
  const [query, setQuery] = useState(entryQuery);
  const [generation, setGeneration] = useState(0);
  const [overview, setOverview] = useState<RuntimeOverview>();
  const [page, setPage] = useState<RuntimeLogPage>();
  const [followPage, setFollowPage] = useState<RuntimeLogPage>();
  const [overviewGeneration, setOverviewGeneration] = useState(0);
  const [overviewBusy, setOverviewBusy] = useState(false);
  const [overviewError, setOverviewError] = useState('');
  const [exportError, setExportError] = useState('');
  const [events, setEvents] = useState<RuntimeLogEvent[]>([]);
  const sharedDay = useMemo(() => commonProjectDay(events.map(event => event.timestamp ?? '')), [events]);
  const [showRoutine, setShowRoutine] = useState(false);
  const [services, setServices] = useState<ServiceSummary[]>([]);
  const [maintenance, setMaintenance] = useState<MaintenanceSummary[]>([]);
  const [maintenanceLimited, setMaintenanceLimited] = useState(false);
  const [follow, setFollow] = useState(true);
  const [visible, setVisible] = useState(document.visibilityState === 'visible');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [exporting, setExporting] = useState(false);
  const [loadedAt, setLoadedAt] = useState('');
  const progress = useRef<{ query: RuntimeLogQuery; generation: number; initialized: boolean; cursor?: string;
    retryQuery?: RuntimeLogQuery; expired?: boolean; denied?: boolean }>({
    query, generation, initialized: false,
  });
  const maintenancePages = useRef(new Map<string, { maintenance: MaintenanceSummary[]; services: ServiceSummary[] }>());
  const extraReads = useRef(new Set<AbortController>());
  const logRead = useRef<AbortController | null>(null);
  const abortExtraReads = useCallback(() => {
    extraReads.current.forEach(read => read.abort()); extraReads.current.clear();
  }, []);

  function rememberSummaryPage(key: string, result: RuntimeLogPage) {
    if (result.maintenance_summaries?.length || result.service_summaries?.length) {
      maintenancePages.current.set(key, { maintenance: result.maintenance_summaries ?? [], services: result.service_summaries ?? [] });
    } else maintenancePages.current.delete(key);
    if (maintenancePages.current.size > retainedSummaryPages) {
      const oldest = maintenancePages.current.keys().next().value;
      if (oldest) maintenancePages.current.delete(oldest);
      setMaintenanceLimited(true);
    }
    setMaintenance([...maintenancePages.current.values()].map(page => page.maintenance).reduce(mergeMaintenance, []));
    const merged = new Map<string, ServiceSummary>();
    for (const page of maintenancePages.current.values()) for (const item of page.services) {
      const key = `${item.source}:${item.unit}:${item.event}:${item.level}`;
      const old = merged.get(key);
      merged.set(key, old ? { ...old, count: old.count + item.count,
        first_at: summaryBoundary(old.first_at, item.first_at, 'first'),
        last_at: summaryBoundary(old.last_at, item.last_at, 'last') } : item);
    }
    setServices([...merged.values()]);
  }

  function logReadFailed(reason: unknown, fallback: string) {
    if (reason instanceof BusinessWorkbenchApiError && [401, 403, 404].includes(reason.status)) {
      progress.current.denied = true;
      abortExtraReads(); setExporting(false);
      maintenancePages.current.clear();
      setEvents([]); setServices([]); setMaintenance([]); setPage(undefined); setFollowPage(undefined);
    }
    setError(readError(reason, fallback));
  }

  useEffect(() => { setQuery(entryQuery); }, [entryQuery]);

  useEffect(() => {
    const changed = () => {
      const current = document.visibilityState === 'visible';
      if (!current) abortExtraReads();
      setVisible(current);
    };
    document.addEventListener('visibilitychange', changed);
    return () => document.removeEventListener('visibilitychange', changed);
  }, [abortExtraReads]);

  useEffect(() => {
    if (!visible || !canInspectRuntime) { setOverviewBusy(false); return; }
    const controller = new AbortController();
    let stopped = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    async function loadOverview() {
      const startedAt = Date.now();
      setOverviewBusy(true);
      try {
        const result = await client.diagnosticOverview(controller.signal);
        if (!stopped) { setOverview(result); setOverviewError(''); }
      } catch (reason) {
        if (!stopped) {
          if (reason instanceof BusinessWorkbenchApiError && [401, 403].includes(reason.status)) setOverview(undefined);
          setOverviewError(readError(reason, '运行概况暂时无法读取。'));
        }
      } finally {
        if (!stopped) {
          setOverviewBusy(false);
          timer = setTimeout(() => void loadOverview(), Math.max(0, 10000 - (Date.now() - startedAt)));
        }
      }
    }
    void loadOverview();
    return () => { stopped = true; controller.abort(); clearTimeout(timer); };
  }, [client, visible, overviewGeneration, canInspectRuntime]);

  useEffect(() => {
    setBusy(false); setExporting(false);
    if (progress.current.query !== query || progress.current.generation !== generation) {
      progress.current = { query, generation, initialized: false };
      maintenancePages.current.clear();
      setEvents([]); setMaintenance([]); setServices([]); setMaintenanceLimited(false); setPage(undefined); setFollowPage(undefined);
      setError(''); setLoadedAt('');
    }
    if (!visible) return;
    if (!canInspectRuntime && !query.operation_ref) return;
    const current = progress.current;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let stopped = false;
    let cursorExpired = current.expired ?? false;
    function schedule() {
      if (!stopped && follow && !cursorExpired && !current.denied) timer = setTimeout(() => void load(), 2000);
    }
    async function load() {
      if (current.expired || current.denied) return;
      if (logRead.current) { schedule(); return; }
      const controller = new AbortController();
      logRead.current = controller; setBusy(true);
      try {
        const initial = !current.initialized;
        const requestedCursor = current.cursor;
        const request = initial ? current.retryQuery ?? query : { ...query, cursor: requestedCursor, direction: 'newer' as const };
        const result = await client.diagnosticEvents(request, controller.signal);
        if (stopped || controller.signal.aborted) return;
        if (result.state === 'cursor_expired') {
          cursorExpired = true; current.expired = true; current.cursor = undefined;
          setFollow(false); setError(reasonText(result.reason ?? 'log_cursor_expired')); setFollowPage(result); return;
        }
        if (result.state === 'unavailable') {
          setError(readStatus(result));
          if (initial) {
            setPage(result); current.retryQuery = { ...query, since: result.since, until: result.until };
          } else setFollowPage(result);
          return;
        }
        setError('');
        if (initial) {
          setEvents(mergeEvents([], result.events)); rememberSummaryPage('initial', result); setPage(result);
          current.cursor = result.follow_cursor ?? undefined;
          current.initialized = result.state !== 'partial' || !!current.cursor;
          if (!current.initialized) current.retryQuery = { ...query, since: result.since, until: result.until };
        } else {
          setEvents(previous => mergeEvents(previous, result.events));
          rememberSummaryPage(`newer:${requestedCursor}`, result);
          current.cursor = result.next_cursor ?? result.follow_cursor ?? current.cursor;
          setFollowPage(result);
        }
        setLoadedAt(new Date().toISOString());
      } catch (reason) {
        if (!stopped && !controller.signal.aborted) {
          logReadFailed(reason, '运行日志读取失败，请检查本地服务后重试。');
        }
      } finally {
        if (logRead.current === controller) logRead.current = null;
        if (!stopped) { setBusy(false); schedule(); }
      }
    }
    if (!current.expired && !current.denied && (!current.initialized || follow)) void load();
    return () => {
      stopped = true; clearTimeout(timer);
      logRead.current?.abort(); logRead.current = null;
      abortExtraReads();
    };
  }, [client, query, generation, visible, follow, canInspectRuntime, abortExtraReads]);

  function filter(event: FormEvent<HTMLFormElement>) {
    const panel = event.currentTarget.closest('details');
    if (panel) {
      panel.open = false;
      panel.querySelector('summary')?.focus();
    }
    if (event.type === 'reset') {
      setQuery(entryQuery);
      return;
    }
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const hours = Number(form.get('hours'));
    setQuery({ limit: 500, since: new Date(Date.now() - hours * 3600000).toISOString(),
      source: (String(form.get('source')) || undefined) as RuntimeLogQuery['source'],
      level: (String(form.get('level')) || undefined) as RuntimeLogQuery['level'],
      state: String(form.get('state') ?? '') || undefined,
      operation_ref: String(form.get('operation_ref')).trim() || undefined,
      trace_id: String(form.get('trace_id')).trim() || undefined,
      task_ref: String(form.get('task_ref')).trim() || undefined,
      agent_task_ref: String(form.get('agent_task_ref')).trim() || undefined });
  }

  async function more() {
    if (!page?.next_cursor || logRead.current || progress.current.denied) return;
    const requestedCursor = page.next_cursor;
    const controller = new AbortController(); logRead.current = controller; setBusy(true);
    try {
      const result = await client.diagnosticEvents({ ...query, cursor: requestedCursor }, controller.signal);
      if (controller.signal.aborted) return;
      if (result.state === 'unavailable') { setError(readStatus(result)); return; }
      setError(result.state === 'cursor_expired' ? reasonText(result.reason ?? 'log_cursor_expired') : '');
      setEvents(previous => mergeEvents(previous, result.events));
      rememberSummaryPage(`older:${requestedCursor}`, result);
      setPage(result.state === 'partial' && !result.next_cursor ? { ...result, next_cursor: requestedCursor } : result);
      setLoadedAt(new Date().toISOString());
    } catch (reason) { if (!controller.signal.aborted) logReadFailed(reason, '日志读取失败，请检查本地服务后重试。'); }
    finally {
      if (logRead.current === controller) logRead.current = null;
      if (!controller.signal.aborted) setBusy(false);
    }
  }

  async function exportLogs() {
    setExporting(true); setExportError('');
    const controller = new AbortController(); extraReads.current.add(controller);
    try {
      const result = await client.diagnosticExport(query, controller.signal);
      if (controller.signal.aborted) return;
      const url = URL.createObjectURL(new Blob([JSON.stringify(result, null, 2)], { type: 'application/json' }));
      const link = document.createElement('a'); link.href = url; link.download = 'lyraflock-runtime-diagnostics.json'; link.click();
      URL.revokeObjectURL(url);
    } catch (reason) { if (!controller.signal.aborted) setExportError(readError(reason, '诊断导出失败，请检查本地服务后重试。')); }
    finally { extraReads.current.delete(controller); if (!controller.signal.aborted) setExporting(false); }
  }

  if (!canInspectRuntime && !query.operation_ref) return <PageNotice title="选择资料操作"
    role="status" message="从处理中心查看有权访问的阶段日志。">
    <a className="control" href="#/processing">前往处理中心</a>
  </PageNotice>;

  const referenceCount = [query.operation_ref, query.trace_id, query.agent_task_ref, query.task_ref].filter(Boolean).length;
  const appliedFilters = [query.source && sourceNames[query.source],
    query.level && levelNames[query.level], query.state && stateNames[query.state],
    referenceCount > 0 && `${referenceCount} 项引用`, query.since && '限定时间'].filter(Boolean).join(' · ');
  const routineCounts = new Map<string, number>();
  const timeline = events.filter(event => {
    if (referenceCount || event.event !== 'task.authorization' || event.state !== 'completed'
      || event.level !== 'info' || !event.authorization_metrics || !event.phase) return true;
    routineCounts.set(event.phase, (routineCounts.get(event.phase) ?? 0) + 1);
    return showRoutine;
  });
  const noEvents = page && !error && !events.length && !maintenance.length && !services.length;
  const hasResult = events.length > 0 || Boolean(page && !error);
  const logStatus = !visible ? '页面在后台，读取已暂停' : noEvents ? ''
    : hasResult ? `${events.length} 条事件` : busy ? '读取中…' : '暂未取得日志';
  const commonError = overviewError && overviewError === error;
  const retention = overview?.retention;
  const refresh = canInspectRuntime && <button className="control" disabled={overviewBusy}
    onClick={() => setOverviewGeneration(value => value + 1)}>刷新概况</button>;
  const summary = canInspectRuntime && <>
    {limitedReasons.length > 0 && <section className="limited-box" aria-label="当前运行提示">
      {limitedReasons.length === 1 ? limitedReasons[0] : <>
        <strong>当前运行提示</strong>
        <ul>{limitedReasons.map(reason => <li key={reason}>{reason}</li>)}</ul>
      </>}
    </section>}
    {readiness && readiness.checks.length > 0 && <details className="runtime-readiness" name="runtime-state" aria-label="就绪检查">
      <summary className="disclosure-trigger">就绪检查 · {readiness.checks.filter(check => check.status !== 'ready').length} 项未完全就绪（共 {readiness.checks.length} 项）</summary>
      <div className="readiness-header">
        <span>检查时间：{readiness.checked_at ? time(readiness.checked_at) : '未提供'}</span>
        <label className="checkbox-field"><input type="checkbox" />显示检查引用和原因码</label>
      </div>
      <table>
        <thead><tr><th scope="col">检查项</th><th scope="col">状态</th><th scope="col">要求</th><th scope="col">检查引用和原因码</th></tr></thead>
        <tbody>{[...readiness.checks].sort((a, b) => Number(a.status === 'ready') - Number(b.status === 'ready')).map(check => <tr key={check.check_ref}>
          <td>{readinessNames.get(check.check_ref) ?? check.check_ref}</td>
          <td title={check.status} className={check.status === 'ready' ? undefined : 'readiness-issue'}>{readinessStates[check.status]}</td>
          <td>{check.required ? '必需' : '可选'}</td>
          <td className="reference">{check.check_ref} · {check.reason_code}</td>
        </tr>)}</tbody>
      </table>
      {readiness.checks.some(check => check.reason_code === 'PLAINTEXT_HTTP') && <p className="runtime-note">
        服务端使用 HTTP，不能据此判定浏览器连接未加密。请在访问入口核对 HTTPS 证书与来源限制。
      </p>}
      <p className="runtime-note">页面初始化时取得的检查快照。刷新概况不会重新执行就绪检查。</p>
    </details>}
    <details className="runtime-system" name="runtime-state">
      <summary className="disclosure-trigger">服务执行、容量与保留策略
        {overview?.capacity && overview.capacity.tier !== 'normal' && <strong> · {stateNames[overview.capacity.tier] ?? '容量状态待核对'}</strong>}
        {overview?.log_state === 'unavailable' && <strong> · 日志来源不可用</strong>}
      </summary>
      <RuntimeComponents components={overview?.components} />
      <p className="runtime-note">采集时间：{time(overview?.observed_at)}{overviewBusy && ' · 更新中'}{overviewError && overview && ' · 陈旧快照'}</p>
      <section className="runtime-summary" aria-label="运行概况">
        <article><h2>知识库安装信息</h2><strong>{overview?.knowledge_binding === 'not_configured' ? '知识库未装配' : overview?.knowledge_installation_source_commit?.slice(0, 12) ?? '安装提交未知'}</strong>
          <small className="reference">{overview ? overview.knowledge_installation_run_ref ?? '安装实例未知' : '尚未取得安装信息'}</small></article>
        <article><h2>知识数据容量</h2><strong>{overview?.capacity?.available_bytes != null
          ? `${(overview.capacity.available_bytes / 1073741824).toFixed(1)} GiB 可用` : '观测不可用'}</strong>
          <small>{overview?.capacity && `${stateNames[overview.capacity.tier] ?? `未识别容量状态（代码：${overview.capacity.tier}），请核对容量配置。`} · ${overview.capacity.profile === 'development_workbench' ? '测试环境' : '生产环境'}容量策略`}</small>
          <small>{overview?.capacity && `导入 / 写入 / 紧急：${overview.capacity.thresholds_gib.join(' / ')} GiB`}</small></article>
        <article><h2>日志保留</h2><strong>{retention ? `最长 ${intervalLabel(retention.maximum_age_seconds)} · ${'maximum_events' in retention
          ? `最近 ${retention.maximum_events.toLocaleString('zh-CN')} 条` : `容量上限 ${retention.history_budget_bytes / 1073741824} GiB`}` : '策略尚未读取'}</strong>
          {retention && !('maximum_events' in retention) &&
            <small>单文件 {retention.file_budget_bytes / 1048576} MiB · 每 {intervalLabel(retention.rotation_seconds)} 轮转</small>}
          <small>{overview?.log_state === 'unavailable' ? '日志来源不可用' : <>自 {time(overview?.retained_from)}<br />至 {time(overview?.retained_until)}</>}</small></article>
      </section>
    </details>
  </>;
  return <PageLayout className="runtime-center" title={scoped ? '阶段日志' : '运行概况'}
    help={<>
      <p>在这里查看运行过程、耗时和错误位置，业务结果以原操作详情为准。</p>
      {canInspectRuntime && <p>运行概况汇总运行检查和资料查询服务的结果。插件能力和限制见「业务工具」。</p>}
    </>} actions={!scoped && refresh}>
    {overviewError && <div className="error-banner" role="alert">{commonError ? '运行概况和日志暂时无法读取。' : overviewError}{overview ? ' 当前显示上次快照，信息已陈旧。' : ' 尚未取得概况，将继续重试。'}</div>}
    {error && !commonError && <div className="error-banner" role="alert">{error}</div>}
    {exportError && <div className="error-banner" role="alert">{exportError}</div>}
    {canInspectRuntime && scoped ? <details>
      <summary className="disclosure-trigger">系统运行概况</summary>
      {refresh}{summary}
    </details> : summary}
    {(!scoped || logStatus) && <div className="runtime-log-heading">
      {!scoped && <h2>运行日志</h2>}
      <span className="runtime-log-status" aria-live="polite">{logStatus}</span>
      {sharedDay && <span className="runtime-log-day">{sharedDay}（上海时间）</span>}
    </div>}
    <section className="runtime-log-controls" aria-label="日志筛选与操作">
      <details className="runtime-filters" name="runtime-state" key={JSON.stringify([operationRef, traceId, agentTaskRef])}>
        <summary className="disclosure-trigger">日志筛选{appliedFilters && <span> · {appliedFilters}</span>}</summary>
        {query.since && <p className="runtime-note">已应用的起始时间为 {time(query.since)}</p>}
        <form aria-label="日志筛选" onSubmit={filter} onReset={filter}>
          <div className="runtime-basic-filters">
            <label className="runtime-filter-field">时间范围<select className="field-control" name="hours" defaultValue="24"><option value="1">最近 1 小时</option><option value="24">最近 24 小时</option><option value="168">最近 7 天</option></select></label>
            <label className="runtime-filter-field">来源<select className="field-control" name="source"><option value="">全部来源</option>{Object.entries(sourceNames).map(([value, name]) => <option key={value} value={value}>{name}</option>)}</select></label>
            <label className="runtime-filter-field">级别<select className="field-control" name="level"><option value="">全部级别</option>{Object.entries(levelNames).map(([value, name]) => <option key={value} value={value}>{name}</option>)}</select></label>
            <label className="runtime-filter-field">结果<select className="field-control" name="state"><option value="">全部结果</option>
              {Object.entries(filterStates).map(([value, name]) => <option key={value} value={value}>{name}</option>)}
            </select></label>
          </div>
          <details className="runtime-reference-filters" open={scoped}>
            <summary className="disclosure-trigger">按引用精确定位
              {referenceCount > 0 && <span className="runtime-filter-count">已应用 {referenceCount} 项</span>}
            </summary>
            <p className="runtime-filter-hint">同时填写智能体任务引用和原请求 Trace，可一起查看请求与执行日志。</p>
            <div className="runtime-reference-fields">
              <label className="runtime-filter-field">操作引用<input className="field-control" name="operation_ref" required={!canInspectRuntime} defaultValue={operationRef} maxLength={36} placeholder="操作 UUID" /></label>
              <label className="runtime-filter-field">追踪引用（Trace）<input className="field-control" name="trace_id" defaultValue={traceId} placeholder="关联 Trace" /></label>
              <label className="runtime-filter-field">智能体任务引用<input className="field-control" name="agent_task_ref" defaultValue={agentTaskRef} maxLength={125} placeholder="task_..." /></label>
              <label className="runtime-filter-field">知识任务/发件箱引用（UUIDv7）<input className="field-control" name="task_ref" maxLength={36} placeholder="UUIDv7" /></label>
            </div>
          </details>
          <div className="action-row">
            <button className="control control--primary" type="submit">应用筛选</button>
            <button className="control" type="reset">重置筛选</button>
          </div>
        </form>
      </details>
      <div className="runtime-log-toolbar">
        <div className="runtime-log-actions">
          <label className="runtime-follow"><input type="checkbox" checked={follow} disabled={progress.current.expired || progress.current.denied}
            onChange={event => setFollow(event.target.checked)} />实时跟随</label>
          <button className="control" disabled={busy} onClick={() => setGeneration(value => value + 1)}>重新读取日志</button>
        </div>
      </div>
      {noEvents && <div className="runtime-empty" role="status">
        {compareProjectTimes(messageAt, overview?.retained_from) === -1 ? '诊断记录已过保留期。'
          : <><strong>暂无匹配日志。</strong>{follow ? '可调整筛选或等待新事件。' : '可调整筛选或重新读取日志。'}</>}
      </div>}
      <details className="runtime-log-help">
        <summary className="disclosure-trigger">{canInspectRuntime ? '导出与日志时间' : '日志时间说明'}</summary>
        {canInspectRuntime && <div className="runtime-export">
          <button className="control" disabled={exporting}
            onClick={() => void exportLogs()}>{exporting ? '导出中…' : '导出当前筛选'}</button>
          <span>仅导出符合已应用筛选条件的安全元数据。</span>
        </div>}
        <dl className="runtime-log-facts">
          <div><dt>日志接收时间</dt><dd><time dateTime={loadedAt || undefined}>{loadedAt ? time(loadedAt) : '尚未读取'}</time></dd></div>
          {canInspectRuntime && <div><dt>单次导出</dt><dd>最多收集 5 秒，响应上限 4 MiB。未读完时文件会标明续读位置。</dd></div>}
        </dl>
        <details><summary className="disclosure-trigger">时间与保留范围</summary>
          <p className="runtime-note">仅显示本实例保留的事件。来源含小数秒时显示到毫秒，展开「原始时刻与标识」可查看完整时间和追踪信息。</p>
        </details>
        {canInspectRuntime &&
          <details><summary className="disclosure-trigger">查看汇总规则</summary>
            <p className="runtime-note">维护空转按本次会话已读取的扫描页统计。导出按一次查询的一页计算。</p>
            <p className="runtime-note">正常服务摘要只汇总已核对且无操作关联的信息与调试事件。警告、错误和未知记录逐条显示。</p>
          </details>}
      </details>
    </section>
    {maintenance.length > 0 && <section className="runtime-note" aria-label="已读取页面的维护空转汇总">
      <strong>维护空转汇总</strong>{maintenanceLimited && <p>仅统计最近读取的 {retainedSummaryPages} 个含摘要记录的扫描页。</p>}<ul>{maintenance.map(item =>
        <li key={`${item.unit_code}:${item.command}`}>{maintenanceUnits[item.unit_code] ?? item.unit_code} · {item.command}：
          {item.count} 次零处理、无工作器失败（<time dateTime={item.first_at}>{time(item.first_at)}</time> — <time dateTime={item.last_at}>{time(item.last_at)}</time>）</li>)}</ul>
    </section>}
    {services.length > 0 && <section className="runtime-note" aria-label="正常服务事件摘要">
      <strong>正常服务事件摘要</strong>{maintenanceLimited && <p>摘要仅覆盖最近 {retainedSummaryPages} 个含汇总记录的扫描页。</p>}
      <ul>{services.map(item => <li key={`${item.source}:${item.unit}:${item.event}:${item.level}`}>
        {sourceNames[item.source]} · {item.unit} · {registeredEvents[item.event] ?? item.event}：{item.count} 条
        （<time dateTime={item.first_at}>{time(item.first_at)}</time> — <time dateTime={item.last_at}>{time(item.last_at)}</time>）</li>)}</ul>
    </section>}
    {page?.reason && <p role="status" className="runtime-note">历史读取：{readStatus(page)}</p>}
    {followPage?.reason && <p role="status" className="runtime-note">实时跟随：{readStatus(followPage)}</p>}
    {routineCounts.size > 0 && <section className="runtime-note" aria-label="成功核权汇总">
      <strong>成功核权</strong><p>已读取 {events.length} 条明细，其中{Array.from(routineCounts, ([phase, count]) =>
        ` ${phases[phase] ?? phase} ${count} 条`).join('、')}。</p>
      <button type="button" className="control" aria-pressed={showRoutine} onClick={() => setShowRoutine(value => !value)}>
        {showRoutine ? '收起成功核权明细' : '展开成功核权明细'}</button>
    </section>}
    <ol className="runtime-timeline">{timeline.map(event => {
      const precision = event.timestamp?.includes('.') ? 'millisecond' : 'second';
      const fullTime = formatProjectTime(event.timestamp, { fallback: '未取得', precision });
      return <li key={event.event_id} className={`level-${event.level}`}>
        <div className="runtime-event-title">
          <strong>{event.parse_status === 'malformed' ? '日志格式损坏'
            : event.parse_status !== 'registered' ? '未登记格式' : eventTitle(event)}</strong>
          <span>{sourceNames[event.source]} · {levelNames[event.level]}</span>
          <time dateTime={event.timestamp} title={fullTime} aria-label={fullTime}>
            {sharedDay && event.timestamp ? formatProjectClock(event.timestamp, precision) : fullTime}
          </time>
        </div>
        <div className="runtime-event-result">
          {event.state && <span>{stateNames[event.state] ?? `状态代码：${event.state}`}</span>}
          {event.http_status != null && <span>HTTP {event.http_status}</span>}
          {event.upstream_http_status != null && <span>上游 HTTP {event.upstream_http_status}</span>}
          {event.duration_ms != null && <span>{event.duration_ms} ms</span>}
          {event.reason && <span>{reasonText(event.reason)}</span>}
          {event.error_code && <span>错误码 {event.error_code}</span>}
          {event.error_type && <span>异常类型 {event.error_type}</span>}
          {event.errno != null && <span>errno {event.errno}</span>}
        </div>
        {(event.processed_count != null || event.worker_failure_count != null) && <p>
          {event.processed_count != null && `本次处理 ${event.processed_count} 项`}
          {event.worker_failure_count != null && ` · 工作器失败 ${event.worker_failure_count} 项`}</p>}
        {event.authorization_metrics && <AuthorizationMetrics metrics={event.authorization_metrics} state={event.state} />}
        {event.ocr && <OcrDetails value={event.ocr} />}
        {(event.worker_failures?.length ?? 0) > 0 && <details><summary className="disclosure-trigger">工作器失败 · {event.worker_failures?.length} 项</summary>
          {event.worker_failures?.map((item, index) => <div key={index}>
            {item.matched && <strong>筛选命中</strong>}<p>{item.task_type} · {item.phase} · {item.failure_code} · 尝试 {item.attempt_count}</p>
            <button className="control" onClick={() => onOpenOperation(item.operation_ref)}>查看原操作 · {item.operation_ref}</button><p className="reference">发件箱 {item.outbox_ref}</p>
          </div>)}</details>}
        {event.exit_status != null && <p>服务退出状态：{event.exit_status}</p>}
        {event.end_reason && <p>结束原因 · {streamEndReasons[event.end_reason] ?? event.end_reason}</p>}
        {event.recorded_level && <p>记录时级别 · {levelNames[event.recorded_level]}</p>}
        {(event.model_action || event.knowledge_state || event.material_state) && <p className="runtime-decision">
          {event.model_action && `模型动作：${actions[event.model_action] ?? `动作代码：${event.model_action}`}`}
          {event.knowledge_state && ` · ${knowledgeStates[event.knowledge_state] ?? `资料状态代码：${event.knowledge_state}`}`}
          {event.material_state && ` · 文件资料：${materialStates[event.material_state] ?? `状态代码：${event.material_state}`}`}</p>}
        {event.operation_ref && <button className="control" aria-label={`查看原操作 · ${event.operation_ref}`}
          onClick={() => onOpenOperation(event.operation_ref!)}>查看原操作</button>}
        <details>
          <summary className="disclosure-trigger">原始时刻与标识</summary>
          <p className="reference">{event.timestamp}</p>
          {sharedDay && <p>{fullTime}</p>}
          <div className="runtime-event-refs">
            {event.unit && <span>服务单元 {event.unit}</span>}
            {event.invocation_id && <span>执行身份 {event.invocation_id}</span>}
            {event.operation_ref && <span>操作 {event.operation_ref}</span>}
            {event.task_ref && <span>知识任务 {event.task_ref}</span>}
            {event.agent_task_ref && <span>业务任务 {event.agent_task_ref} · 第 {event.round_number ?? '未采集'} 轮</span>}
            {event.step_ref && <span>步骤 {event.step_ref}</span>}{event.invocation_ref && <span>调用 {event.invocation_ref}</span>}
            {event.span_id && <span>Span {event.span_id}</span>}{event.parent_span_id && <span>父 Span {event.parent_span_id}</span>}
            {event.trace_id && <span>追踪 {event.trace_id}</span>}
          </div>
        </details>
        {(event.locations?.length ?? 0) > 0 && <details><summary className="disclosure-trigger">错误位置 · {event.locations?.length} 处</summary>{event.locations?.map((position, index) =>
          <p className="reference" key={index}>{position.exception_type} · {position.module}:{position.line} · {position.function}
            {position.sqlstate && ` · SQLSTATE ${position.sqlstate}`}{position.errno != null && ` · errno ${position.errno}`}</p>)}</details>}
      </li>;
    })}</ol>
    {events.length >= 2000 && <p>页面最多保留 2,000 条，请缩小筛选范围查看更早记录。</p>}
    {page?.next_cursor && events.length < 2000 && <button className="control" disabled={busy} onClick={() => void more()}>读取更早记录</button>}
  </PageLayout>;
}
