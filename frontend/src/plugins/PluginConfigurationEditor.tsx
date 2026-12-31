/** 按插件实例修订保存草稿。OCR 编辑默认模型和模型参数，MCP 编辑部署准入范围内的连接和工具策略。 */
import { recognitionLabels, supportsThinking } from '../ocr/recognition';
import type { components } from '../api/schema.generated';
import { useEffect, useRef, useState, type FormEvent } from 'react';
import { BusinessWorkbenchApiClient, BusinessWorkbenchApiError, requestFailureMessage, type PluginConfiguration, type PluginConfigurationRevision,
  type OcrPluginConfiguration, type McpAdmission, type PluginProbeReceipt } from '../api/client';
import { HelpPopover } from '../shared/HelpPopover';
import { formatProjectTime } from '../shared/projectTime';
import { UnsavedChangesGuard } from '../shared/UnsavedChangesGuard';
import type { NavigationGuard } from '../shared/workspaces';
import { McpConfigurationFields } from './McpConfigurationFields';
import { McpConfigurationDiagnostics } from './McpConfigurationDiagnostics';
import { mcpImpreciseConstraintFields } from './McpParameterConstraints';
import { focusConfigurationField, mcpConnectionDraft, mcpDraftIssues, reportConfigurationValidity } from './mcpDraft';

function editableFields(configuration: PluginConfiguration | null | undefined) {
  return configuration?.kind === 'ocr'
    ? { default_model: configuration.default_model, models: configuration.models } : configuration;
}

export function PluginConfigurationEditor({ client, pluginId, title, onSaved, onClose, onPermissionDenied, registerNavigationGuard }: {
  client: BusinessWorkbenchApiClient; pluginId: string; title: string; onSaved: () => void; onClose: () => void;
  onPermissionDenied: (message: string) => void;
  registerNavigationGuard: (guard: NavigationGuard | null) => void;
}) {
  const [current, setCurrent] = useState<PluginConfigurationRevision & Pick<components['schemas']['OcrPolicyDetails'], 'recognition_capabilities'> | null>(null);
  const [draft, setDraft] = useState<PluginConfiguration | null>(null);
  const [busy, setBusy] = useState(true), [error, setError] = useState(''), [notice, setNotice] = useState('');
  const [errorFields, setErrorFields] = useState<Record<string, string>>({});
  const feedback = useRef<HTMLDivElement>(null);
  const editor = useRef<HTMLElement>(null);
  const [discovery, setDiscovery] = useState<{ key: string; summary: PluginProbeReceipt['summary'] } | null>(null);
  const [reload, setReload] = useState(0);
  const [reviewRequired, setReviewRequired] = useState(false), [comparison, setComparison] = useState(false);
  const preserveDraft = useRef(false);
  const [timezones, setTimezones] = useState<string[]>([]);
  const [timezoneSearch, setTimezoneSearch] = useState('');
  const [timezoneError, setTimezoneError] = useState('');
  const [timezoneReload, setTimezoneReload] = useState(0);
  const [admission, setAdmission] = useState<McpAdmission | null>(null);
  const [admissionError, setAdmissionError] = useState(''), [admissionReload, setAdmissionReload] = useState(0);
  const configurationRequest = useRef<AbortController | null>(null);
  const heading = useRef<HTMLHeadingElement | null>(null);
  useEffect(() => { heading.current?.focus(); }, []);
  const dirty = draft !== null && JSON.stringify(editableFields(draft)) !== JSON.stringify(editableFields(current?.configuration));
  const impreciseFields = draft?.kind === 'mcp' ? mcpImpreciseConstraintFields(draft, admission) : [];
  const issues = draft?.kind === 'mcp' && admission ? mcpDraftIssues(draft, admission) : {};
  const probeKey = draft?.kind === 'mcp' ? JSON.stringify([current?.revision, mcpConnectionDraft(draft)]) : '';
  function updateDraft(value: PluginConfiguration) { setDraft(value); setNotice(''); setError(''); setErrorFields({}); }
  function reportConfigurationFailure(message: string, fields: Record<string, string>) {
    setError(message); setErrorFields(fields);
  }
  useEffect(() => { if (error) feedback.current?.focus(); }, [error, errorFields]);
  function reportFailure(reason: unknown, fallback: string, report = setError) {
    const message = requestFailureMessage(reason, fallback);
    if (reason instanceof BusinessWorkbenchApiError && [401, 403].includes(reason.status)) onPermissionDenied(message);
    else { report(message); if (report === setError) setErrorFields(reason instanceof BusinessWorkbenchApiError ? reason.fieldErrors : {}); }
  }
  useEffect(() => {
    const controller = new AbortController(); setBusy(true); setError('');
    const preserve = preserveDraft.current; preserveDraft.current = false;
    configurationRequest.current = controller;
    const request = pluginId === 'ocr' ? client.ocrModelPolicy(controller.signal) : client.pluginConfiguration(pluginId, controller.signal);
    void request.then(value => {
      if (!controller.signal.aborted) {
        setCurrent(value); setDraft(previous => preserve ? previous : value.configuration);
        setReviewRequired(false); setComparison(preserve);
        if (preserve) setNotice('已读取最新修订，当前草稿保留。请对照已保存配置后再保存。');
      }
    }).catch(reason => { if (!controller.signal.aborted) reportFailure(reason, '无法读取配置'); })
      .finally(() => { if (!controller.signal.aborted) setBusy(false); });
    return () => controller.abort();
  }, [client, pluginId, reload]);
  const usesTimezone = draft?.kind === 'time_calibration';
  useEffect(() => {
    if (!usesTimezone) return;
    const controller = new AbortController(); setTimezoneError('');
    void client.pluginTimezones(controller.signal).then(value => {
      if (!controller.signal.aborted) setTimezones(value.timezones);
    }).catch(reason => {
      if (!controller.signal.aborted) reportFailure(reason, '无法读取可用时区', setTimezoneError);
    });
    return () => controller.abort();
  }, [client, usesTimezone, timezoneReload]);
  const usesMcp = draft?.kind === 'mcp';
  useEffect(() => {
    if (!usesMcp) return;
    const controller = new AbortController(); setAdmission(null); setAdmissionError('');
    void client.mcpAdmission(pluginId, controller.signal).then(value => {
      if (!controller.signal.aborted) setAdmission(value);
    }).catch(reason => {
      if (!controller.signal.aborted) reportFailure(reason, '无法读取 MCP 部署准入', setAdmissionError);
    });
    return () => controller.abort();
  }, [client, pluginId, usesMcp, admissionReload, reload]);
  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const controller = configurationRequest.current;
    if (!draft || !current || busy || reviewRequired || impreciseFields.length || (usesMcp && !admission) || !controller || controller.signal.aborted) return;
    if (Object.keys(issues).length) { reportConfigurationFailure('请先完善以下配置。', issues); return; }
    if (!reportConfigurationValidity(event.currentTarget)) return;
    setBusy(true); setError(''); setErrorFields({}); setNotice('');
    try {
      const value = draft.kind === 'ocr' ? await client.updateOcrModelPolicy({ default_model: draft.default_model, models: draft.models }, current.revision)
        : await client.updatePluginConfiguration(pluginId, draft, current.revision);
      if (controller.signal.aborted) return;
      setCurrent({ ...current, ...value }); setDraft(value.configuration); setReviewRequired(false); setComparison(false);
      setNotice(value.application_status === 'unavailable' ? '配置已保存，暂未应用。请查看插件状态后重新应用，无需重复保存。'
        : value.configuration.kind === 'time_calibration' ? '已保存，新的执行轮使用此配置。'
        : value.configuration.kind === 'ocr' ? '模型策略已保存。可在内部工具的图片 OCR 中核对运行状态。'
          : '配置已保存。请核对目录中的运行状态；已受理的执行保留原参数。'); onSaved();
    } catch (reason) {
      if (controller.signal.aborted) return;
      const status = reason instanceof BusinessWorkbenchApiError ? reason.status : 0;
      const rejected = status >= 400 && status < 500;
      if (rejected) reportFailure(reason, '配置保存请求被拒绝。');
      else setError('配置保存结果尚未核定。请读取最新配置并保留草稿，核对当前修订和内容后再继续。');
      setReviewRequired(!rejected || status === 409);
      if (![400, 401, 403, 422].includes(status)) onSaved();
    }
    finally { if (!controller.signal.aborted) setBusy(false); }
  }
  const revision = current && <>修订 {current.revision} · {formatProjectTime(current.created_at)}</>;
  return <section ref={editor} id="plugin-configuration-editor" className="configuration-editor" aria-label={`${title}配置`}>
    <UnsavedChangesGuard dirty={dirty} busy={busy} title={`${title}配置`} registerNavigationGuard={registerNavigationGuard} />
    <div className="section-heading"><h2 ref={heading} tabIndex={-1}>{pluginId === 'ocr' ? '模型参数' : `${title}配置`}</h2>
      {pluginId === 'ocr' && revision && <span className="muted">{revision}</span>}
      {pluginId !== 'ocr' && <button className="control" type="button" disabled={busy} onClick={onClose}>收起配置</button>}</div>
    {!draft && error && <div ref={feedback} tabIndex={-1} className="error-banner" role="alert">{error}</div>}
    {reviewRequired && <button className="control" type="button" disabled={busy} onClick={() => {
      preserveDraft.current = true; setReload(value => value + 1);
    }}>读取最新配置并保留草稿</button>}
    {busy && !current && <p role="status">正在读取配置。</p>}
    {current && draft && <form noValidate onSubmit={event => void save(event)}>
      {pluginId !== 'ocr' && <p className="muted">{revision}</p>}
      {impreciseFields.length > 0 && <aside className="error-banner" role="alert">
        <p>以下参数整数超出浏览器的精确范围，页面数值可能已舍入。当前工具策略不能保存或校验，请使用插件管理 CLI 维护原始配置。连接探测仍可使用。</p>
        <ul className="configuration-value">{impreciseFields.slice(0, 8).map(field => <li key={field}>{field}</li>)}</ul>
        {impreciseFields.length > 8 && <p>另有 {impreciseFields.length - 8} 项。</p>}
        <p className="configuration-value">读取完整配置（JSON）：<code>
          {'"$DEPLOY_PYTHON" -B "$RELEASE_ROOT/deploy/deploy.py" plugins-configuration --deployment-root <DEPLOYMENT_ROOT> -- '}{pluginId}
        </code></p>
        <p>使用当前实例的 Python、release 路径和部署根；本机实例将 <code>--deployment-root</code> 改为 <code>--runtime-root</code>。
          此机器入口不带 <code>--operator</code>。</p>
        <p className="configuration-value">保存：<code>lyfk plugins configure {pluginId} --configuration-file &lt;JSON_FILE&gt;</code></p>
      </aside>}
      {comparison && <details className="page-section"><summary className="disclosure-trigger">最新已保存配置</summary>
        <pre className="configuration-value">{JSON.stringify(editableFields(current.configuration), null, 2)}</pre></details>}
      {draft.kind === 'time_calibration' && <>
        <div className="form-grid"><label className="field">查找时区<input className="field-control" type="search"
          value={timezoneSearch} disabled={busy || !timezones.length} placeholder="输入城市或时区名称"
          onChange={event => setTimezoneSearch(event.target.value)} /></label>
          <label className="field">时区<select className="field-control" value={draft.timezone ?? ''} required
            disabled={busy || !timezones.length} onChange={event => updateDraft({ ...draft, timezone: event.target.value })}>
            {!draft.timezone && <option value="" disabled>请选择时区</option>}
            {[...new Set([...(draft.timezone ? [draft.timezone] : []), ...timezones])].filter(zone => zone === draft.timezone
              || zone.toLowerCase().includes(timezoneSearch.trim().toLowerCase())).sort().map(zone =>
              <option key={zone} value={zone}>{zone}</option>)}
          </select></label></div>
        {timezoneError && <p className="error-banner" role="alert">{timezoneError}
          <button className="control" type="button" disabled={busy} onClick={() => setTimezoneReload(value => value + 1)}>重新读取时区</button></p>}
        {!timezones.length && !timezoneError && <p className="muted" role="status">正在读取可用时区。</p>}
        <label className="field calibration-template">时间说明模板<textarea className="field-control" rows={5} required maxLength={4096} value={draft.template} disabled={busy}
          onChange={event => updateDraft({ ...draft, template: event.target.value })} /></label>
        <details className="usage-note">
          <summary>可用的时间变量</summary>
          <p>用 {'{timestamp}、{timezone}、{date}、{weekday}'} 指定答复格式。时间由服务器提供。</p>
        </details>
      </>}
      {draft.kind === 'ocr' && <>
        <p className={current.configuration.enabled === false ? 'notice' : 'configuration-state'} role="status">
          <strong>图片 OCR 总开关{current.configuration.enabled === false ? '已停用' : '已启用'}</strong>，可在内部工具中管理。
        </p>
        <OcrFields features={current?.recognition_capabilities ?? {}} value={draft} onChange={updateDraft} busy={busy} />
      </>}
      {draft.kind === 'mcp' && (admission
        ? <McpConfigurationFields value={draft} admission={admission} onChange={updateDraft} busy={busy} issues={issues}
          discovered={discovery?.key === probeKey ? discovery.summary : null}
          connectionActions={<McpConfigurationDiagnostics client={client} pluginId={pluginId} configuration={draft} revision={current.revision}
            admission={admission} onFailure={reportConfigurationFailure} onDiscovery={(key, summary) => setDiscovery({ key, summary })}
            busy={busy} blocked={reviewRequired} validationBlocked={impreciseFields.length > 0} onPermissionDenied={onPermissionDenied} onConflict={() => setReviewRequired(true)} />} />
        : admissionError ? <p className="error-banner" role="alert">{admissionError}
          <button className="control" type="button" disabled={busy}
            onClick={() => setAdmissionReload(value => value + 1)}>重新读取部署准入</button></p>
          : <p role="status">正在读取 MCP 部署准入。</p>)}
      {pluginId === 'lyra_web' && <p>密钥、网站清单与自主检索开关由部署方管理。启用后，具有相应权限的用户可在前台新任务中选择网页检索。停用会阻止后续检索，已外发的请求无法撤回。</p>}
      {draft.kind !== 'ocr' && <label className="checkbox-field"><input type="checkbox" checked={draft.enabled} disabled={busy}
        onChange={event => updateDraft({ ...draft, enabled: event.target.checked })} />启用{title}</label>}
      <div className="configuration-actions" data-sticky={dirty || Boolean(error || notice) || Object.keys(issues).length > 0}>
        {(error || Object.keys(issues).length > 0) && <div ref={feedback} tabIndex={-1} className="configuration-feedback" role={error ? 'alert' : 'status'}>
          <strong>{error || '配置尚待完善'}</strong>
          <ul>{Object.entries(error ? errorFields : issues).map(([path, message]) => <li key={path}>
            <button type="button" className="configuration-issue-link" onClick={() => editor.current && focusConfigurationField(editor.current, path)}>{message}</button>
          </li>)}</ul>
        </div>}
        {notice && <p role="status">{notice}</p>}
        <div className="toolbar">
          {usesMcp && <button className="control control--quiet" type="button" disabled={busy} onClick={onClose}>返回目录</button>}
          {(!usesMcp || !dirty) && <button className="control" type="button" disabled={busy || dirty} onClick={() => setReload(value => value + 1)}>重新读取配置</button>}
          {(!usesMcp || dirty) && <button className="control" type="button" disabled={busy || !dirty}
            onClick={() => { updateDraft(current.configuration); setComparison(false); }}>撤销未保存修改</button>}
          <button className="control control--primary" disabled={busy || reviewRequired || !dirty || impreciseFields.length > 0 || (usesMcp && !admission)}>保存配置</button>
        </div>
      </div>
    </form>}
    {!current && !busy && <button className="control" onClick={() => setReload(value => value + 1)}>重新读取配置</button>}
  </section>;
}

function NumberField({ label, value, min, max, step = 1, onChange }: {
  label: string; value: number | undefined; min: number; max: number; step?: number | 'any'; onChange: (value: number) => void;
}) {
  return <label className="field">{label}<input className="field-control" type="number" value={value ?? ''}
    required min={min} max={max} step={step} onChange={event => onChange(event.target.valueAsNumber)} /></label>;
}

function OcrFields({ features, value, onChange, busy }: {
  features: Record<string, components['schemas']['RecognitionCapabilities']>;
  value: OcrPluginConfiguration; onChange: (value: OcrPluginConfiguration) => void; busy: boolean;
}) {
  const update = (index: number, model: OcrPluginConfiguration['models'][number]) =>
    onChange({ ...value, models: value.models.map((item, position) => position === index ? model : item) });
  return <><div className="field" data-configuration-field="default_model">
    <div className="help-label"><label htmlFor="ocr-default-model">默认模型</label>
      <HelpPopover label="默认模型说明">默认模型须启用，识别参数与聊天配置相互独立。</HelpPopover></div>
    <select id="ocr-default-model" className="field-control" value={value.default_model} disabled={busy}
    onChange={event => onChange({ ...value, default_model: event.target.value })}>
    {value.models.map(model => <option key={model.model_ref} value={model.model_ref} disabled={!model.enabled}>{model.model_ref}</option>)}
    </select></div>
    {value.models.map((model, index) => <fieldset className="page-section ocr-policy" disabled={busy} key={model.model_ref}>
      <legend>{model.model_ref} · {model.parameters.adapter === 'unlimited' ? '专用 OCR' : '视觉语言模型'}</legend>
      <label className="checkbox-field"><input type="checkbox" checked={model.enabled}
        onChange={event => update(index, { ...model, enabled: event.target.checked })} />允许用户选择</label>
      <p className="muted">{recognitionLabels(features[model.model_ref])}
        {model.parameters.adapter === 'vision_chat' && features[model.model_ref] &&
          (features[model.model_ref].structured_output ? ' · 已启用结构化输出' : ' · 未启用结构化输出')}
      </p>
      {supportsThinking(features[model.model_ref]) && <>
        <label className="checkbox-field"><input type="checkbox" checked={model.modes?.includes('on') ?? false}
          onChange={event => update(index, { ...model, modes: event.target.checked ? ['off', 'on'] : ['off'],
            default_mode: event.target.checked ? model.default_mode : 'off' })} />允许开启思考</label>
        <label className="field">默认思考模式<select className="field-control" value={model.default_mode}
          onChange={event => update(index, { ...model, default_mode: event.target.value === 'on' ? 'on' : 'off' })}>
          {(model.modes ?? []).map(mode => <option key={mode} value={mode}>{mode === 'off' ? '关闭' : '开启'}</option>)}</select></label>
      </>}
      <div className="form-grid">
        <NumberField label="调用预算（秒）" value={model.parameters.timeout_seconds} min={0} max={600} step="any"
          onChange={timeout_seconds => update(index, { ...model, parameters: { ...model.parameters, timeout_seconds } })} />
        {model.parameters.adapter === 'unlimited' ? <>
          <NumberField label="裁剪上限" value={model.parameters.max_crops} min={1} max={16}
            onChange={max_crops => { if (model.parameters.adapter === 'unlimited') update(index, { ...model, parameters: { ...model.parameters, max_crops } }); }} />
          <NumberField label="输出预算（Token）" value={model.parameters.max_new_tokens} min={1} max={16384}
            onChange={max_new_tokens => { if (model.parameters.adapter === 'unlimited') update(index, { ...model, parameters: { ...model.parameters, max_new_tokens } }); }} />
        </> :
          <NumberField label="输出 Token（含思考）" value={model.parameters.max_output_tokens} min={1} max={32768}
            onChange={max_output_tokens => { if (model.parameters.adapter !== 'unlimited') update(index, { ...model, parameters: { ...model.parameters, max_output_tokens } }); }} />
        }
        {model.parameters.adapter !== 'unlimited' && <>
          <NumberField label="采样温度" value={model.parameters.temperature} min={0} max={2} step="any"
            onChange={temperature => { if (model.parameters.adapter !== 'unlimited') update(index, { ...model, parameters: { ...model.parameters, temperature } }); }} />
          <NumberField label="核采样（Top P）" value={model.parameters.top_p} min={0} max={1} step="any"
            onChange={top_p => { if (model.parameters.adapter !== 'unlimited') update(index, { ...model, parameters: { ...model.parameters, top_p } }); }} />
        </>}
      </div>
    </fieldset>)}
  </>;
}
