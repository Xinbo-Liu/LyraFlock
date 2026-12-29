/** 管理操作绑定账号、实例和原操作编号，读取回执不会产生第二次外呼。 */
import { useEffect, useRef, useState } from 'react';
import { BusinessWorkbenchApiError, type BusinessWorkbenchApiClient, type McpImportPreview, type McpImportReceipt,
  type McpInstanceStatus, type McpPluginConfiguration, type McpTrialReceipt } from '../api/client';

type ClientProps = { client: BusinessWorkbenchApiClient; onDenied: (message: string) => void };

function useOperation(onDenied: ClientProps['onDenied']) {
  const request = useRef<AbortController | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  useEffect(() => () => request.current?.abort(), []);
  async function run(action: (signal: AbortSignal) => Promise<void>) {
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller; setBusy(true); setError('');
    try { await action(controller.signal); }
    catch (reason) {
      if (controller.signal.aborted) return;
      const message = reason instanceof Error ? reason.message : '操作未完成，请核对回执。';
      if (reason instanceof BusinessWorkbenchApiError && [401, 403].includes(reason.status)) onDenied(message);
      else setError(message);
    } finally { if (!controller.signal.aborted) setBusy(false); }
  }
  return { run, busy, error };
}

const names: Record<string, string> = { display_name: '显示名称', enabled: '启用状态', connection: '连接和认证',
  protocol: '协议', admission_profile_ref: '准入档案', limits: '运行预算', tools: '工具及授权', result: '结果策略',
  create: '新增实例，首次登记后停用', update: '更新已有实例', unchanged: '内容相同，沿用当前修订',
  ready: '可用', disabled: '已停用', pending: '待应用', running: '执行中', completed: '已完成',
  failed: '失败', unknown: '调用结果待核对', interrupted: '中断', saved: '已保存', queued: '排队中',
  complete: '结束', awaiting_apply: '等待应用', restart_reconciled: '重启后已核对生效', unconfigured: '未配置', starting: '正在启动', draining: '正在停止' };
const label = (value: string) => names[value] ?? value;

function readPending(key: string): { plugin: string; id: string } | null {
  try {
    const value = JSON.parse(sessionStorage.getItem(key) ?? 'null');
    return typeof value?.plugin === 'string' && typeof value?.id === 'string' ? value : null;
  } catch { return null; }
}

// 仅在预览被拒时定位外层字段，配置原文仍交给服务端精确校验。
function importHint(raw: string) {
  try {
    const data = JSON.parse(raw);
    if (!data || typeof data !== 'object' || Array.isArray(data)) return '配置文件顶层应为 JSON 对象。';
    const missing = ['plugin_id', 'configuration'].filter(key => !Object.hasOwn(data, key));
    if (missing.length) return '文件顶层缺少 ' + missing.join(' 和 ') + '。';
    if (Object.hasOwn(data, 'format_version') && data.format_version !== 1) return '请核对顶层 format_version，当前支持 1。';
  } catch { return '无法解析 JSON，请检查引号、括号和逗号。'; }
  return '';
}

export function McpImportPanel({ client, initialFile, onChanged, onDenied, onClose }: ClientProps & {
  initialFile: string | null; onChanged: () => void; onClose: () => void;
}) {
  const [profiles, setProfiles] = useState<Record<string, McpPluginConfiguration>>({});
  const [profile, setProfile] = useState('');
  const [id, setId] = useState('');
  const [title, setTitle] = useState('');
  const [file, setFile] = useState(initialFile === null ? null : { name: '上次成功配置', text: initialFile });
  const fileInput = useRef<HTMLInputElement>(null);
  const [preview, setPreview] = useState<{ draft: string; result: McpImportPreview } | null>(null);
  const [receipt, setReceipt] = useState<McpImportReceipt | null>(null);
  const key = 'mcp-import:' + client.sessionIdentity?.account_ref;
  const [pending, setPending] = useState(() => readPending(key));
  const { run, busy, error } = useOperation(onDenied);
  useEffect(() => {
    void run(async signal => {
      const choices = await client.mcpProfiles(signal);
      if (!signal.aborted) { setProfiles(choices); setProfile(Object.keys(choices)[0] ?? ''); }
    });
  }, [client]);
  const draft = file?.text ?? (id.trim() && profiles[profile] ? JSON.stringify({ format_version: 1, plugin_id: id.trim(),
    configuration: { ...profiles[profile], display_name: title.trim() || id.trim() } }) : '');
  const review = preview?.draft === draft ? preview.result : null;

  function record(value: McpImportReceipt) { setReceipt(value); onChanged(); }
  async function submit(signal: AbortSignal) {
    if (!review) return;
    const plugin = JSON.parse(draft).plugin_id as string;
    const ref = { plugin, id: crypto.randomUUID() };
    setPending(ref); sessionStorage.setItem(key, JSON.stringify(ref));
    try {
      const result = await client.commitMcpImport(draft, review, ref.id, signal);
      if (!signal.aborted) { setPreview(null); record(result); }
    } catch (reason) {
      if (signal.aborted) return;
      if (reason instanceof BusinessWorkbenchApiError && reason.status && reason.status < 500) {
        setPreview(null); throw reason;
      }
      setPreview(null);
      const result = await client.mcpImportReceipt(plugin, ref.id, signal);
      if (!signal.aborted) record(result);
    }
  }
  return <section className="page-section mcp-management" aria-label="登记或导入实例">
    <div className="section-heading"><h2>登记或导入实例</h2><button className="control" onClick={onClose}>关闭</button></div>
    <fieldset className="mcp-import" disabled={busy}>
      <label className="control">选择项目配置文件（JSON）
        <input ref={fileInput} className="visually-hidden" type="file" accept=".json,application/json" onChange={event => {
          const item = event.target.files?.[0];
          if (item) void run(async signal => {
            setFile(null); setPreview(null); setReceipt(null);
            const text = await item.text();
            if (!signal.aborted) setFile({ name: item.name, text });
          });
        }} /></label>
      {file !== null ? <p className="mcp-file-choice"><bdi>{file.name}</bdi><button className="control control--quiet" onClick={() => {
        if (fileInput.current) fileInput.current.value = '';
        setFile(null); setPreview(null); setReceipt(null);
      }}>取消选择</button></p> : profile ? <div className="mcp-registration-fields">
        <label>准入档案<select value={profile} onChange={event => setProfile(event.target.value)}>
          {Object.keys(profiles).map(name => <option key={name}>{name}</option>)}</select></label>
        <label>实例 ID<input className="field-control" value={id} onChange={event => setId(event.target.value)} /></label>
        <label>显示名称<input className="field-control" value={title} onChange={event => setTitle(event.target.value)} /></label>
      </div> : !error && <p className="mcp-profile-tip" role="status">
        {busy ? '正在读取准入档案…' : '暂无准入档案，无法用表单登记。可选择项目配置文件预览变更。'}
      </p>}
      <button className={review ? 'control' : 'control control--primary'} disabled={!draft} onClick={() => void run(async signal => {
        setReceipt(null); setPreview(null);
        const result = await client.previewMcpImport(draft, signal).catch(reason => {
          if (reason instanceof BusinessWorkbenchApiError && [400, 422].includes(reason.status) && file !== null) {
            const hint = importHint(file.text);
            if (hint) throw new Error(hint + ' ' + reason.message);
          }
          throw reason;
        });
        if (!signal.aborted) setPreview({ draft, result });
      })}>预览变更</button>
    </fieldset>
    {review && <div className="mcp-diff"><h3>{label(review.action)}</h3>
      <dl className="plugin-facts"><div><dt>实例</dt><dd>{JSON.parse(draft).plugin_id}</dd></div>
        <div><dt>当前修订</dt><dd>{review.expected_revision}</dd></div></dl>
      {review.changes.map(change => <details key={change.field}><summary>{label(change.field)}</summary>
        <div className="mcp-diff-values"><div>原配置<pre>{JSON.stringify(change.before, null, 2)}</pre></div>
          <div>导入后<pre>{JSON.stringify(change.after, null, 2)}</pre></div></div></details>)}
      {review.action !== 'unchanged' && <button className="control control--primary" disabled={busy}
        onClick={() => void run(submit)}>确认{review.action === 'create' ? '登记' : '更新'}</button>}</div>}
    {receipt && <div className="plugin-receipt" role="status"><strong>{label(receipt.state)}</strong>
      <dl className="plugin-facts"><div><dt>实例</dt><dd>{receipt.plugin_id}</dd></div>
        <div><dt>已保存修订</dt><dd>{receipt.saved_revision}</dd></div><div><dt>阶段</dt><dd>{label(receipt.phase)}</dd></div>
        {receipt.error_code && <div><dt>错误码</dt><dd>{receipt.error_code}</dd></div>}</dl></div>}
    {pending && <div className="toolbar"><small>操作 {pending.id}</small><button className="control" disabled={busy}
      onClick={() => void run(async signal => {
        const value = await client.mcpImportReceipt(pending.plugin, pending.id, signal);
        if (!signal.aborted) record(value);
      })}>查询登记回执</button></div>}
    {error && <p role="alert" className="error-banner">{error}</p>}
  </section>;
}

export function McpRuntimePanel({ client, pluginId, onRecovery, onDenied }: ClientProps & {
  pluginId: string; onRecovery: (file: string) => void;
}) {
  const [status, setStatus] = useState<McpInstanceStatus | null>(null);
  const [tool, setTool] = useState('');
  const [args, setArgs] = useState('{}');
  const [receipt, setReceipt] = useState<McpTrialReceipt | null>(null);
  const key = 'mcp-trial:' + client.sessionIdentity?.account_ref + ':' + pluginId;
  const [pending, setPending] = useState(() => readPending(key));
  const { run, busy, error } = useOperation(onDenied);
  async function refresh(signal: AbortSignal) {
    const result = await client.mcpStatus(pluginId, signal);
    if (!signal.aborted) { setStatus(result); setTool(previous => Object.hasOwn(result.test_tools, previous)
      ? previous : Object.keys(result.test_tools)[0] ?? ''); }
  }
  useEffect(() => { void run(refresh); }, [client, pluginId]);
  async function trial(signal: AbortSignal) {
    if (!status || !tool) return;
    const parameters = JSON.parse(args);
    if (!parameters || typeof parameters !== 'object' || Array.isArray(parameters)) throw new Error('试调参数必须是 JSON 对象。');
    setReceipt(null);
    const id = crypto.randomUUID();
    setPending({ plugin: pluginId, id }); sessionStorage.setItem(key, JSON.stringify({ plugin: pluginId, id }));
    let value: McpTrialReceipt;
    try { value = await client.mcpTrial(pluginId, tool, status.saved_revision, args, id, signal); }
    catch (reason) {
      if (signal.aborted) throw reason;
      if (reason instanceof BusinessWorkbenchApiError && reason.status && reason.status < 500) {
        setPending(null); sessionStorage.removeItem(key); throw reason;
      }
      value = await client.mcpTrialReceipt(pluginId, id, signal);
    }
    if (!signal.aborted) setReceipt(value);
  }
  return <section className="mcp-management" aria-label="生效与试调"><h3>实例运行与只读试调</h3>
    <div className="plugin-overview">
      {status && <dl className="plugin-facts"><div><dt>运行状态</dt><dd>{label(status.state)}</dd></div>
        {status.active_revision === status.saved_revision
          ? <div><dt>已保存并生效的修订</dt><dd>{status.active_revision}</dd></div>
          : <><div><dt>已保存修订</dt><dd>{status.saved_revision}</dd></div>
            <div><dt>实际生效修订</dt><dd>{status.active_revision ?? '无'}</dd></div></>}
        {status.error_code && <div><dt>错误码</dt><dd>{status.error_code}</dd></div>}</dl>}
      <div className="toolbar"><button className="control" disabled={busy} onClick={() => void run(refresh)}>刷新运行状态</button>
        <button className="control" disabled={busy} onClick={() => void run(async signal => {
          const raw = await client.mcpInstanceFile(pluginId, 'export', signal);
          if (signal.aborted) return;
          const url = URL.createObjectURL(new Blob([raw], { type: 'application/json' }));
          const link = document.createElement('a'); link.href = url; link.download = pluginId + '.json'; link.click();
          window.setTimeout(() => URL.revokeObjectURL(url), 0);
        })}>导出实例配置</button>
        {!!status?.recoverable_revision && <button className="control" disabled={busy} onClick={() => void run(async signal => {
          const raw = await client.mcpInstanceFile(pluginId, 'recovery', signal);
          if (!signal.aborted) onRecovery(raw);
        })}>预览恢复修订 {status.recoverable_revision}</button>}</div>
    </div>
    {status && (tool ? <fieldset className="mcp-trial" disabled={busy}><label>可试调的只读工具<select value={tool}
      onChange={event => { setTool(event.target.value); setArgs('{}'); }}>
      {Object.keys(status.test_tools).map(name => <option key={name}>{name}</option>)}</select></label>
      <details><summary>参数合同</summary><pre>{JSON.stringify(status.test_tools[tool], null, 2)}</pre></details>
      <div className="mcp-trial-input">
        <label>试调参数（JSON）<textarea className="field-control" value={args} onChange={event => setArgs(event.target.value)} /></label>
        <button className="control control--primary" disabled={!!pending && (!receipt || receipt.state === 'running' || receipt.state === 'unknown')}
          onClick={() => void run(trial)}>执行只读试调</button>
      </div>
    </fieldset> : <p className="muted">当前修订没有获准试调的已发布工具。</p>)}
    {pending && <div className="toolbar"><small>试调 {pending.id}</small><button className="control" disabled={busy}
      onClick={() => void run(async signal => {
        const value = await client.mcpTrialReceipt(pluginId, pending.id, signal);
        if (!signal.aborted) setReceipt(value);
      })}>查询试调回执</button></div>}
    {receipt && <div className="plugin-receipt" role="status"><strong>{receipt.state === 'completed' ? '实际调用成功' : label(receipt.state)}</strong>
      <dl className="plugin-facts"><div><dt>工具</dt><dd>{receipt.tool_ref}</dd></div><div><dt>策略修订</dt><dd>{receipt.policy_revision}</dd></div>
        {(receipt.result_status || receipt.error_code) && <div><dt>调用结果</dt><dd>{receipt.result_status ?? receipt.error_code}</dd></div>}</dl></div>}
    {error && <p className="error-banner" role="alert">{error}</p>}
  </section>;
}
