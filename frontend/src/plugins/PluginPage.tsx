/** 插件目录管理实例策略与运行状态；OCR 在此只管理总开关和已保存修订的应用。 */
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { BusinessWorkbenchApiClient, BusinessWorkbenchApiError, type BootstrapData, type PluginDirectory } from '../api/client';
import { ocrAvailabilityLabels } from '../api/responseErrors';
import { PageLayout } from '../shared/PageLayout';
import { Icon } from '../shared/Icon';
import { PluginConfigurationEditor } from './PluginConfigurationEditor';
import { McpImportPanel, McpRuntimePanel } from './McpInstanceManagement';
import { workspaceTitles, type NavigationGuard } from '../shared/workspaces';
import './PluginPage.css';

const stateNames: Record<string, string> = {
  ...ocrAvailabilityLabels, disabled: '已停用', unconfigured: '未配置', starting: '正在启动', draining: '正在停止', failed: '不可用'
};
const usageGroups = [
  { usage: 'user', title: '直接操作' },
  { usage: 'model', title: '模型调用' },
  { usage: 'context', title: '调用前上下文' }
] as const;
const ocrSavedNotice = (applicationUnavailable: boolean) => applicationUnavailable
  ? '图片 OCR 启停设置已保存，暂未应用。请查看插件状态后重新应用，无需重复保存。'
  : '图片 OCR 启停设置已提交。';

export function PluginPage({ client, category, bootstrap, onOpenOcr, onExample, registerNavigationGuard }: {
  client: BusinessWorkbenchApiClient; category: 'internal' | 'business' | 'mcp'; bootstrap: BootstrapData | null;
  onOpenOcr: () => void; onExample: (text: string) => void;
  registerNavigationGuard: (guard: NavigationGuard | null) => void;
}) {
  const [directory, setDirectory] = useState<PluginDirectory | null>(null);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [ocrUpdate, setOcrUpdate] = useState<{ state: 'saved'; revision: number; enabled: boolean; applicationUnavailable: boolean }
    | { state: 'refresh_required' } | null>(null);
  const [refresh, setRefresh] = useState(0);
  const [showSummaries, setShowSummaries] = useState(false);
  const [applying, setApplying] = useState<string | null>(null);
  const [importing, setImporting] = useState<{ file: string | null } | null>(null);
  const [runtimeId, setRuntimeId] = useState<string | null>(null);
  const administrator = category === 'mcp' && client.sessionIdentity?.role === 'platform_admin';
  const [editing, setEditing] = useState<{ pluginId: string; title: string } | null>(null);
  const directoryRequest = useRef<AbortController | null>(null);
  const activationRequest = useRef<AbortController | null>(null);
  const editorGuard = useRef<NavigationGuard | null>(null);
  const editorTrigger = useRef<HTMLButtonElement | null>(null);
  const registerEditorGuard = useCallback((guard: NavigationGuard | null) => {
    editorGuard.current = guard; registerNavigationGuard(guard);
  }, [registerNavigationGuard]);
  function denyConfiguration(message: string) {
    directoryRequest.current?.abort();
    activationRequest.current?.abort();
    setDirectory(null); setEditing(null); setImporting(null); setRuntimeId(null); setOcrUpdate(null); setError(message);
  }
  function reportFailure(reason: unknown, fallback: string) {
    const message = reason instanceof Error ? reason.message : fallback;
    if (reason instanceof BusinessWorkbenchApiError && [401, 403].includes(reason.status)) denyConfiguration(message);
    else setError(message);
  }
  function openEditor(pluginId: string, title: string, trigger: HTMLButtonElement) {
    const proceed = () => {
      editorTrigger.current = trigger;
      setEditing(editing?.pluginId === pluginId ? null : { pluginId, title });
      trigger.focus();
    };
    if (editorGuard.current) editorGuard.current(proceed); else proceed();
  }
  useLayoutEffect(() => {
    if (!editing && editorTrigger.current) {
      editorTrigger.current.focus();
      editorTrigger.current = null;
    }
  }, [editing]);
  function closeEditor() {
    const proceed = () => setEditing(null);
    if (editorGuard.current) editorGuard.current(proceed); else proceed();
  }
  async function toggleOcr(enabled: boolean, revision: number) {
    if (applying) return;
    const controller = new AbortController();
    activationRequest.current = controller;
    setApplying('ocr'); setError(''); setNotice('');
    try {
      const committed = await client.updateOcrActivation(enabled, revision);
      if (controller.signal.aborted) return;
      directoryRequest.current?.abort();
      const applicationUnavailable = committed.application_status === 'unavailable';
      setOcrUpdate({ state: 'saved', revision: committed.revision, enabled: committed.configuration.enabled ?? true, applicationUnavailable });
      setNotice(ocrSavedNotice(applicationUnavailable));
      setRefresh(value => value + 1);
    } catch (reason) {
      if (controller.signal.aborted) return;
      setNotice('');
      const status = reason instanceof BusinessWorkbenchApiError ? reason.status : 0;
      if (status === 409 || status < 400 || status >= 500) setOcrUpdate({ state: 'refresh_required' });
      if (status >= 400 && status < 500) reportFailure(reason, '启停请求被拒绝。');
      else setError('启停结果尚未核定。请刷新目录核对当前开关和修订后再操作。');
    } finally { setApplying(null); }
  }
  useEffect(() => () => activationRequest.current?.abort(), [client]);
  useEffect(() => {
    const controller = new AbortController(); setError('');
    directoryRequest.current = controller;
    void client.plugins(controller.signal).then(value => { if (!controller.signal.aborted) { setDirectory(value); setOcrUpdate(null); } })
      .catch(reason => {
        if (controller.signal.aborted) return;
        if (reason instanceof BusinessWorkbenchApiError && [401, 403].includes(reason.status)) reportFailure(reason, '无法读取插件目录');
        else if (ocrUpdate?.state === 'saved') setNotice(`${ocrSavedNotice(ocrUpdate.applicationUnavailable)}目录待刷新，无需再次提交。`);
        else reportFailure(reason, '无法读取插件目录');
      });
    return () => controller.abort();
  }, [client, refresh]);
  useEffect(() => {
    if (applying || !directory?.items.some(item => item.management_pending)) return;
    const timer = window.setTimeout(() => setRefresh(value => value + 1), 2000);
    return () => window.clearTimeout(timer);
  }, [directory, applying]);
  const items = directory?.items.filter(item => category === 'mcp' ? item.integration_kind === 'mcp'
    : item.integration_kind !== 'mcp' && item.category === category) ?? [];
  const editable = editing && items.find(item => item.plugin_id === editing.pluginId && item.plugin_id !== 'ocr' && item.configurable);
  useEffect(() => { if (editing && !editable) setEditing(null); }, [editing, editable]);
  function renderTool(item: PluginDirectory['items'][number]) {
    const pendingOcr = item.plugin_id === 'ocr' ? ocrUpdate : null;
    const revision = pendingOcr?.state === 'saved' ? pendingOcr.revision : item.configuration_revision;
    const enabled = pendingOcr?.state === 'saved' ? pendingOcr.enabled : item.enabled;
    const operations = item.operations?.map(operation => bootstrap?.capabilities.items.find(
      capability => capability.capability_id === operation.capability_id) ?? operation) ?? [];
    const limitationRefs = new Set(operations.flatMap(operation => operation.limitations ?? []));
    const limitations = bootstrap?.capabilities.limitations?.filter(limit => limitationRefs.has(limit.limitation_id)) ?? [];
    const application = pendingOcr ? '运行状态待刷新' : item.management_pending ? '正在应用'
      : item.configuration_applied === false ? '尚未生效' : item.configuration_applied === true ? '已应用' : null;
    const hasDetails = revision != null || item.integration_kind === 'mcp' || administrator && item.plugin_id;
    return <article className="plugin-record" key={item.tool_ref ?? item.plugin_id}>
      <div className="plugin-record-main">
        <div className="plugin-record-name"><h3>{item.title}</h3>{showSummaries && item.summary && <p>{item.summary}</p>}</div>
        <span className="plugin-state" data-state={pendingOcr ? 'pending' : item.state}>{pendingOcr ? '运行状态待刷新' : stateNames[item.state] ?? '状态变化中'}</span>
        {(item.entrypoint === 'ocr' || (item.configurable && item.plugin_id && item.plugin_id !== 'ocr')) && <div className="plugin-primary">
          {item.entrypoint === 'ocr' && <button className="control" onClick={onOpenOcr}>打开图片 OCR<Icon name="arrow" /></button>}
          {item.configurable && item.plugin_id && item.plugin_id !== 'ocr' && <button className="control"
            aria-expanded={editing?.pluginId === item.plugin_id} aria-controls="plugin-configuration-editor"
            onClick={event => openEditor(item.plugin_id!, item.title, event.currentTarget)}>
            {editing?.pluginId === item.plugin_id ? '收起' : '配置'}{item.title}</button>}
        </div>}
      </div>
      {item.runtime_error && <details className="plugin-runtime-error"><summary>运行错误详情</summary><p>{item.runtime_error}</p></details>}
      {(item.refresh_required || !pendingOcr && (item.management_pending || item.state !== 'disabled' && item.configuration_applied === false)) &&
        <p className="plugin-attention" role="status">{item.refresh_required
          ? '部分资源不可用，管理员可重新应用配置以刷新状态。' : application}</p>}
      {hasDetails && <details className="plugin-disclosure"><summary>运行与管理<Icon name="expand" /></summary>
        <div className="plugin-detail-body">
          <div className="plugin-overview">
            <dl className="plugin-facts">
              {item.integration_kind === 'mcp' && <><div><dt>实例</dt><dd><code>{item.plugin_id}</code></dd></div>
                <div><dt>可见工具</dt><dd>{item.published_tool_count ?? 0} 项</dd></div></>}
              {revision != null && <div><dt>{pendingOcr?.state === 'refresh_required' ? '上次读取修订' : item.integration_kind === 'mcp' ? '目录修订' : '配置修订'}</dt><dd>{revision}</dd></div>}
              {application && <div><dt>应用状态</dt><dd>{application}</dd></div>}
            </dl>
            <div className="plugin-actions">
              {item.plugin_id === 'ocr' && item.configurable && revision && <button className="control"
                disabled={applying !== null || pendingOcr?.state === 'refresh_required'}
                onClick={() => void toggleOcr(!enabled, revision)}>{enabled ? '停用' : '启用'}{item.title}</button>}
              {item.configurable && item.plugin_id && item.plugin_id !== 'time_calibration' && revision &&
                <button className="control" disabled={applying !== null || pendingOcr?.state === 'refresh_required'} onClick={() => {
                  const proceed = () => {
                    setEditing(null); setApplying(item.plugin_id!); setError(''); setNotice('');
                    void client.applyPluginConfiguration(item.plugin_id!, revision).then(value => {
                      setNotice(value.application_status === 'unavailable'
                        ? '配置已保存，暂未应用。请查看插件状态后重新应用，无需重复保存。'
                        : '已提交当前修订，请核对运行状态。');
                      setRefresh(value => value + 1);
                    })
                      .catch(reason => reportFailure(reason, '应用请求失败，请刷新后核对'))
                      .finally(() => setApplying(null));
                  };
                  if (editorGuard.current) editorGuard.current(proceed); else proceed();
                }}>重新应用配置</button>}
              {administrator && item.plugin_id && <button className="control" aria-expanded={runtimeId === item.plugin_id}
                onClick={() => setRuntimeId(runtimeId === item.plugin_id ? null : item.plugin_id!)}>
                {runtimeId === item.plugin_id ? '收起试调' : '生效与试调'}</button>}
            </div>
          </div>
          {administrator && item.plugin_id && runtimeId === item.plugin_id && <McpRuntimePanel
            key={item.plugin_id + client.sessionIdentity?.account_ref} client={client} pluginId={item.plugin_id}
            onDenied={denyConfiguration} onRecovery={file => setImporting({ file })} />}
        </div></details>}
      {category !== 'internal' && operations.length > 0 && <details className="plugin-disclosure">
        <summary>操作说明与示例<Icon name="expand" /></summary><div className="plugin-detail-body">{operations.map(operation => <section key={operation.capability_id}>
          <h4>{operation.title}</h4><p>{operation.summary}</p>
          {operation.status === 'limited' && <p className="plugin-attention">当前操作受限，请核对使用范围。</p>}
          {item.state === 'ready' && operation.status === 'available' && <div className="toolbar">{operation.example_messages?.map(example =>
            <button className="control" key={example} onClick={() => onExample(example)}>填入对话：{example}</button>)}</div>}
        </section>)}
        {limitations.map(limit => <aside key={limit.limitation_id}><h4>{limit.title}</h4><p>{limit.reason}</p><p>{limit.user_guidance}</p></aside>)}</div>
      </details>}
    </article>;
  }
  const editingInstance = category === 'mcp' && Boolean(editable);
  const empty = Boolean(directory) && !items.length && !importing;
  const refreshButton = <button className="control" disabled={applying !== null}
    onClick={() => setRefresh(value => value + 1)}><Icon name="refresh" />刷新目录</button>;
  const register = administrator && directory && !importing && <button className={editing ? 'control control--quiet' : 'control control--primary'}
    onClick={() => setImporting({ file: null })}><Icon name="add" />新建或导入 MCP 实例</button>;
  return <PageLayout className="plugin-page" title={workspaceTitles[category === 'internal' ? 'internal-tools' : category === 'business' ? 'business-tools' : 'mcp-tools']}
    actions={!editingInstance && <div className="toolbar">{items.length > 0 && register}
      <div className="plugin-view-actions">
        {items.some(item => item.summary) && <button className="control control--quiet" aria-expanded={showSummaries}
          onClick={() => setShowSummaries(value => !value)}>{showSummaries ? '收起简介' : '显示简介'}</button>}
        {!empty && refreshButton}
      </div>
    </div>}>
    {error && <p className="error-banner" role="alert">{error}</p>}
    {notice && <p className="notice" role="status">{notice}</p>}
    {administrator && importing && <McpImportPanel key={String(importing.file) + client.sessionIdentity?.account_ref}
      client={client} initialFile={importing.file} onChanged={() => setRefresh(value => value + 1)}
      onDenied={denyConfiguration} onClose={() => setImporting(null)} />}
    {!directory && !error && <p className="empty-state" role="status">正在读取插件目录。</p>}
    {editing && editable && <PluginConfigurationEditor key={editing.pluginId} client={client}
      pluginId={editing.pluginId} title={editable.integration_kind === 'mcp' ? editable.title : editing.title} onClose={closeEditor}
      onPermissionDenied={denyConfiguration}
      registerNavigationGuard={registerEditorGuard} onSaved={() => setRefresh(value => value + 1)} />}
    {directory && items.length > 0 && <div className="plugin-grid" hidden={editingInstance}>{usageGroups.map(({ usage, title }) => {
      const members = items.filter(item => item.usage === usage);
      if (!members.length) return null;
      return <section key={usage} className="plugin-group" aria-label={title}>
        <header className="plugin-group-heading"><h2>{title}</h2>
          <span>{members.length} 项工具</span></header>
        {members.map(renderTool)}</section>;
    })}</div>}
    {empty && <section className="plugin-empty" role="status">
      <h2>{category === 'mcp' ? '暂无可见的 MCP 实例' : '暂无可见的工具'}</h2>
      <p>{administrator ? '登记前可先预览配置变更。' : '请联系管理员核对启用状态和使用权限。'}</p>
      <div className="action-row">{register}{refreshButton}</div>
    </section>}
  </PageLayout>;
}
