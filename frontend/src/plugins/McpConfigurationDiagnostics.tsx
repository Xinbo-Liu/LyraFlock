/** 校验与协议探测分别绑定草稿和修订；原探测回执的查询不重新连接上游。 */
import { useEffect, useRef, useState } from 'react';
import { HelpPopover } from '../shared/HelpPopover';
import { BusinessWorkbenchApiClient, BusinessWorkbenchApiError, type McpPluginConfiguration,
  type PluginConfigurationValidation, type PluginProbeReceipt, type McpAdmission } from '../api/client';
import { formatProjectTime } from '../shared/projectTime';
import { mcpConnectionDraft, mcpConnectionIssues, mcpDraftIssues, reportConfigurationValidity } from './mcpDraft';

type Probe = { draft: string; operationId: string; receipt: PluginProbeReceipt | null };
const probeStates: Record<PluginProbeReceipt['state'], string> = {
  pending: '探测已受理', running: '正在探测', completed: '协议与目录探测通过', failed: '连接探测未通过', interrupted: '探测已中断'
};
const probePhases: Record<string, string> = {
  queued: '等待资源', metadata: '读取协议与目录', cleanup: '关闭探测资源', complete: '已结束', restart: '服务已重启'
};

export function McpConfigurationDiagnostics({ client, pluginId, configuration, revision, busy, blocked, validationBlocked, onPermissionDenied, onConflict, admission, onFailure, onDiscovery }: {
  client: BusinessWorkbenchApiClient; pluginId: string; configuration: McpPluginConfiguration; revision: number;
  admission: McpAdmission; onFailure: (message: string, fields: Record<string, string>) => void;
  onDiscovery: (key: string, summary: PluginProbeReceipt['summary']) => void;
  busy: boolean; blocked: boolean; validationBlocked: boolean; onPermissionDenied: (message: string) => void; onConflict: () => void;
}) {
  const draft = JSON.stringify([revision, configuration]);
  const connectionDraft = mcpConnectionDraft(configuration);
  const probeDraft = JSON.stringify([revision, connectionDraft]);
  const [validation, setValidation] = useState<{ draft: string; receipt: PluginConfigurationValidation } | null>(null);
  const [probe, setProbe] = useState<Probe | null>(null);
  const [active, setActive] = useState<'validate' | 'probe' | 'read' | null>(null);
  const [error, setError] = useState<{ draft: string; message: string } | null>(null);
  const request = useRef<AbortController | null>(null);
  const current = useRef({ revision, draft, probeDraft });
  current.current = { revision, draft, probeDraft };
  useEffect(() => () => request.current?.abort(), [client, pluginId]);
  const currentValidation = validation?.draft === draft ? validation.receipt : null;
  const currentProbe = probe?.draft === probeDraft ? probe.receipt : null;
  const staleScopes: string[] = [];
  if (validation !== null && validation.draft !== draft) staleScopes.push('配置校验');
  if (probe !== null && probe.draft !== probeDraft) staleScopes.push('连接探测');
  const unfinished = probe?.receipt && ['pending', 'running'].includes(probe.receipt.state);

  async function run(action: 'validate' | 'probe' | 'read', form: HTMLFormElement | null) {
    if (busy || active || (action !== 'read' && blocked) || (action === 'validate' && validationBlocked)) return;
    if (action !== 'read') {
      const issues = action === 'probe' ? mcpConnectionIssues(configuration, admission) : mcpDraftIssues(configuration, admission);
      if (Object.keys(issues).length) { onFailure('请先完善以下配置。', issues); return; }
      if (action === 'validate' && form && !reportConfigurationValidity(form)) return;
    }
    const controller = new AbortController(); request.current?.abort(); request.current = controller;
    const snapshot = action === 'read' && probe ? probe.draft : action === 'probe' ? probeDraft : draft;
    let operationId = probe?.operationId;
    if (action === 'probe' && !(probe?.draft === probeDraft && (!probe.receipt || unfinished))) operationId = crypto.randomUUID();
    if (action === 'validate') setValidation(null);
    if (action === 'probe' && operationId) setProbe({ draft: probeDraft, operationId, receipt: null });
    setActive(action); setError(null);
    try {
      if (action === 'validate') {
        const receipt = await client.validatePluginConfiguration(pluginId, configuration, revision, controller.signal);
        if (!controller.signal.aborted) setValidation({ draft: snapshot, receipt });
      } else if (operationId && (action === 'read' || connectionDraft)) {
        const receipt = action === 'probe'
          ? await client.probePluginConfiguration(pluginId, connectionDraft!, revision, operationId, controller.signal)
          : await client.pluginProbeOperation(pluginId, operationId, controller.signal);
        if (!controller.signal.aborted) {
          setProbe({ draft: snapshot, operationId, receipt });
          onDiscovery(snapshot, receipt.state === 'completed' ? receipt.summary : null);
        }
      }
    } catch (reason) {
      if (controller.signal.aborted) return;
      const message = reason instanceof Error ? reason.message : '请求未完成，请读取原探测状态后核对。';
      if (reason instanceof BusinessWorkbenchApiError && [401, 403].includes(reason.status)) onPermissionDenied(message);
      else if (current.current.revision === revision) {
        const conflict = reason instanceof BusinessWorkbenchApiError && reason.status === 409;
        setError({ draft: snapshot, message });
        if (action === 'read' || conflict || snapshot === (action === 'validate' ? current.current.draft : current.current.probeDraft))
          onFailure(message, reason instanceof BusinessWorkbenchApiError ? reason.fieldErrors : {});
        if (conflict) {
          setValidation(null); setProbe(previous => previous ? { ...previous, draft: '' } : null); onConflict();
        }
      }
    } finally { if (!controller.signal.aborted) setActive(null); }
  }

  return <section className="page-section" aria-label="MCP 配置诊断">
    <div className="help-label"><h3>测试连接与发现工具</h3>
      <HelpPopover label="校验与探测说明">
        <p>校验只检查配置与部署范围。探测按连接设置读取协议和目录，无需先选择工具或启用实例。</p>
        <p>探测会先关闭资源再报告通过，不会执行工具、保存或启用配置。发现工具不代表已发布、已授权或可调用。</p>
      </HelpPopover>
    </div>
    {active && <p role="status">{active === 'validate' ? '正在校验草稿。' : active === 'read' ? '正在读取原探测回执。' : '正在探测协议与目录并关闭资源。'}</p>}
    {(error?.draft === draft || error?.draft === probeDraft) && error && <p className="error-banner" role="alert">{error.message}
      {probe && ' 可读取原探测状态；读取不会再次连接远端。'}</p>}
    {staleScopes.length > 0 && <p role="status">草稿或配置修订已变化，先前结果不适用于当前配置：{staleScopes.join('、')}。</p>}
    <div className="mcp-checks">
      <div>
        <button className="control" type="button" disabled={busy || blocked || validationBlocked || active !== null}
      onClick={event => void run('validate', event.currentTarget.form)}>校验草稿</button>
        {currentValidation ? <div role="status" className="mcp-outcome">
          <details><summary className="disclosure-trigger"><strong>配置校验通过</strong>草稿修订 {currentValidation.configuration_revision}</summary>
            <p>{formatProjectTime(currentValidation.validated_at)}</p>
            <p className="configuration-value">配置摘要：<code>{currentValidation.configuration_digest}</code></p></details></div>
          : <p>校验部署规则，不连接服务。</p>}
      </div>
      <div>
        <div className="toolbar">
          <button className="control" type="button" disabled={busy || blocked || active !== null || !configuration.connection || Boolean(unfinished)}
                  onClick={event => void run('probe', event.currentTarget.form)}>探测连接与目录</button>
          {probe && <button className="control control--quiet" type="button" disabled={busy || active !== null}
                  onClick={event => void run('read', event.currentTarget.form)}>读取原探测状态</button>}
        </div>
        {!currentProbe && <p>连接服务读取目录，不执行工具。</p>}
        {probe && !currentProbe && <p className="muted configuration-value">探测编号：<code>{probe.operationId}</code></p>}
        {probe?.draft !== probeDraft && probe?.receipt && <p className="muted">原探测阶段：{probePhases[probe.receipt.phase] ?? '处理中'}
          {probe.receipt.completed_at && ` · ${formatProjectTime(probe.receipt.completed_at)}`}。当前草稿尚未探测。</p>}
        {currentProbe && <div role="status" className="mcp-outcome">
          {currentProbe.state !== 'completed' && <p>{probePhases[currentProbe.phase] ?? '处理中'}</p>}
          {currentProbe.error_code && <p className="error-banner">失败分类：<code>{currentProbe.error_code}</code></p>}
          <details><summary className="disclosure-trigger"><strong>{probeStates[currentProbe.state]}</strong>草稿修订 {currentProbe.policy_revision}</summary>
            <p>范围：协议与工具目录</p>
            {currentProbe.state === 'completed' && currentProbe.summary && <>
              <p>协议 {currentProbe.summary.protocol_version}</p>
              <ul className="configuration-value">{currentProbe.summary.tool_names.map(name => <li key={name}><code>{name}</code></li>)}</ul>
              {currentProbe.summary.truncated && <p className="muted">仅展示前 {currentProbe.summary.tool_names.length} 个名称。</p>}
            </>}
            <p>发起于 {formatProjectTime(currentProbe.created_at)}</p>
            {currentProbe.completed_at && <p>结束于 {formatProjectTime(currentProbe.completed_at)}</p>}
            <p className="configuration-value">探测编号：<code>{currentProbe.operation_id}</code></p>
            <p className="configuration-value">运行配置摘要：<code>{currentProbe.desired_revision}</code></p></details>
          {currentProbe.state === 'completed' && currentProbe.summary && <p>发现 {currentProbe.summary.discovered_tool_count} 项工具{currentProbe.summary.truncated && '（仅返回部分名称）'}，仍需核对授权。</p>}
        </div>}
      </div>
    </div>
  </section>;
}
