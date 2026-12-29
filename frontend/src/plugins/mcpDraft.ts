/** 编辑期跨字段反馈只帮助修正草稿；部署准入与保存仍由服务端独立核验。 */
import type { McpAdmission, McpPluginConfiguration, McpProbeConfiguration } from '../api/client';

export function targetEndpoint(target: McpAdmission['targets'][number]): string {
  const host = target.host.includes(':') ? `[${target.host}]` : target.host;
  return new URL(target.path, `${target.scheme}://${host}:${target.port}`).href;
}

export function mcpConnectionDraft(value: McpPluginConfiguration): McpProbeConfiguration | null {
  return value.connection ? { connection: value.connection, protocol: value.protocol, limits: value.limits } : null;
}

export function mcpConnectionIssues(value: Pick<McpPluginConfiguration, 'connection' | 'protocol' | 'limits'>,
  admission: McpAdmission): Record<string, string> {
  const issues: Record<string, string> = {};
  const connection = value.connection;
  if (!connection) issues.connection = '请选择连接目标并完成认证。';
  if (connection) {
    let endpoint = '';
    try { endpoint = new URL(connection.endpoint).href; } catch { /* 无效地址由目标选择修正。 */ }
    const target = admission.targets.find(item => targetEndpoint(item) === endpoint);
    if (!target) issues.connection = '请选择当前部署批准的连接目标。';
    const profile = admission.auth_profiles[connection.auth_profile];
    if (!profile || !target || !profile.allowed_target_ids.includes(target.target_id)) {
      issues['connection.auth_profile'] = '请选择适用于当前目标的认证档案。';
    } else if (!profile.allow_anonymous && !connection.headers.length) {
      issues['connection.headers'] = '此档案需要认证，请应用认证预设或添加凭据占位符。';
    }
  }
  const versions = value.protocol.preferred_versions;
  if (!versions.length || (value.protocol.mode === 'pinned' && versions.length !== 1)
    || versions.some(version => !admission.protocol_versions.includes(version))) {
    issues.protocol = '请选择获准的协议版本；固定模式只选一个。';
  }
  for (const key of Object.keys(value.limits) as (keyof McpPluginConfiguration['limits'])[]) {
    if (!Number.isFinite(value.limits[key]) || value.limits[key] <= 0 || value.limits[key] > admission.limits[key]) {
      issues.limits = '运行预算必须为正数且不超过当前部署上限。';
    }
  }
  return issues;
}

export function mcpDraftIssues(value: McpPluginConfiguration, admission: McpAdmission): Record<string, string> {
  const issues = mcpConnectionIssues(value, admission);
  if (!value.enabled && !value.connection) delete issues.connection;
  if (!value.display_name.trim()) issues.display_name = '请填写显示名称。';
  if (!value.result.allowed_content_types.length) issues.result = '至少保留一种结果内容类型。';
  const maximum = Math.min(value.limits.max_published_tools, value.limits.max_discovered_tools,
    admission.limits.max_published_tools, admission.limits.max_discovered_tools);
  if (value.enabled && !value.tools.length) issues.tools = '启用前至少选择一个工具。';
  if (value.tools.length > maximum) issues.tools = `已选 ${value.tools.length} 项，超过当前上限 ${maximum}，请减少工具或调整预算。`;
  const references = new Set(value.tools.map(tool => tool.authorization_ref));
  if (value.tools.some(tool => !admission.permissions[tool.authorization_ref]?.remote_tools.includes(tool.remote_name))) {
    issues.tools = '部分工具不在当前批准目录中，请移除后重新选择。';
  } else if (value.tools.some(tool => admission.permissions[tool.authorization_ref].required_authorization_refs
    .some(reference => !references.has(reference)))) {
    issues.tools = '所选工具缺少依赖，请根据工具列表中的提示补齐依赖或取消相应工具。';
  }
  return issues;
}

export function focusConfigurationField(container: HTMLElement, path: string) {
  const group = [...container.querySelectorAll<HTMLElement>('[data-configuration-field]')]
    .filter(element => path === element.dataset.configurationField || path.startsWith(`${element.dataset.configurationField}.`))
    .sort((left, right) => right.dataset.configurationField!.length - left.dataset.configurationField!.length)[0];
  if (!group) return;
  revealConfigurationField(group, container);
  const control = group.querySelector<HTMLElement>('input:not(:disabled), select:not(:disabled), textarea:not(:disabled)')
    ?? group.querySelector<HTMLElement>('button:not(:disabled, .help-trigger)');
  (control ?? group).focus({ preventScroll: true });
}

function revealConfigurationField(element: HTMLElement, container: HTMLElement) {
  for (let node: HTMLElement | null = element; node && node !== container; node = node.parentElement) {
    if (node instanceof HTMLDetailsElement) node.open = true;
  }
  element.scrollIntoView?.({ block: 'center' });
}

/** 原生数值/格式约束仍生效，先展开高级配置再交给浏览器定位，避免隐藏字段无法聚焦。 */
export function reportConfigurationValidity(form: HTMLFormElement): boolean {
  const invalid = [...form.elements].find((element): element is HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement =>
    (element instanceof HTMLInputElement || element instanceof HTMLSelectElement || element instanceof HTMLTextAreaElement)
    && element.willValidate && !element.validity.valid);
  if (invalid) revealConfigurationField(invalid, form);
  return form.reportValidity();
}
