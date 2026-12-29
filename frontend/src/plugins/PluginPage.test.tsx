/** 插件目录保持调用边界，同插件的配置编辑和离页保护由单一表单负责。 */
// @vitest-environment jsdom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { mockDialogMethods } from '../shared/browser.test-support';
import { BusinessWorkbenchApiClient, BusinessWorkbenchApiError, type PluginConfigurationRevision, type PluginDirectory } from '../api/client';
import type { NavigationGuard } from '../shared/workspaces';
import { PluginPage } from './PluginPage';

afterEach(() => {
  sessionStorage.clear();
  vi.restoreAllMocks(); vi.unstubAllGlobals(); document.body.replaceChildren();
});

it('OCR 插件只启停和应用，提交后目录失败保留新修订，冲突与权限撤销阻止陈旧操作', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const client = new BusinessWorkbenchApiClient();
  const item: PluginDirectory['items'][number] = { plugin_id: 'ocr', title: '图片 OCR', summary: '识别图片文字。',
    category: 'internal', usage: 'user', entrypoint: 'ocr', configured: true, enabled: true,
    state: 'ocr_engine_unavailable', configurable: true, configuration_revision: 7, configuration_applied: false };
  const directory = vi.spyOn(client, 'plugins').mockResolvedValueOnce({ items: [item] }).mockRejectedValueOnce(new Error('目录暂不可读'));
  const committed: PluginConfigurationRevision = { plugin_id: 'ocr', revision: 8,
    created_at: '2026-11-11T00:00:00Z', modified_by: 'admin', application_status: 'unavailable',
    configuration: { kind: 'ocr', enabled: false, default_model: 'native', models: [
      { model_ref: 'native', enabled: true, parameters: { adapter: 'unlimited', timeout_seconds: 120, max_crops: 4, max_new_tokens: 2048 } },
    ] } };
  const save = vi.spyOn(client, 'updateOcrActivation').mockResolvedValueOnce(committed)
    .mockRejectedValueOnce(new BusinessWorkbenchApiError('配置已更新，请刷新后核对', 'plugin_configuration_conflict', '', 409))
    .mockRejectedValueOnce(new BusinessWorkbenchApiError('当前账号不能管理插件', 'FORBIDDEN', '', 403));
  const apply = vi.spyOn(client, 'applyPluginConfiguration').mockResolvedValue(committed);
  const readPolicy = vi.spyOn(client, 'ocrModelPolicy'), legacyRead = vi.spyOn(client, 'pluginConfiguration');
  const openOcr = vi.fn();
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  const button = (label: string) => [...host.querySelectorAll('button')].find(value => value.textContent === label);
  const click = (label: string) => act(async () => button(label)!.click());
  try {
    await act(async () => root.render(<PluginPage client={client} category="internal" bootstrap={null}
      onOpenOcr={openOcr} onExample={() => {}} registerNavigationGuard={() => {}} />));
    expect(button('配置图片 OCR')).toBeUndefined();
    const management = host.querySelector<HTMLDetailsElement>('.plugin-record details.plugin-disclosure')!;
    expect(management.open).toBe(false);
    expect(management.contains(button('停用图片 OCR')!)).toBe(true);
    expect(management.contains(button('打开图片 OCR')!)).toBe(false);
    await act(async () => management.querySelector('summary')!.click());
    expect(management.open).toBe(true);
    expect(host.querySelector('.configuration-editor')).toBeNull();
    await click('打开图片 OCR'); expect(openOcr).toHaveBeenCalledOnce();
    await click('停用图片 OCR');
    expect(save).toHaveBeenLastCalledWith(false, 7);
    expect(host.textContent).toContain('启停设置已保存，暂未应用');
    expect(host.textContent).toContain('目录待刷新，无需再次提交');
    expect(button('启用图片 OCR')?.disabled).toBe(false);
    directory.mockResolvedValue({ items: [{ ...item, enabled: false, configuration_revision: 8 }] });
    await click('重新应用配置');
    expect(apply).toHaveBeenCalledExactlyOnceWith('ocr', 8);
    expect(save).toHaveBeenCalledOnce();
    expect(host.textContent).toContain('配置已保存，暂未应用');
    await click('启用图片 OCR');
    expect(save).toHaveBeenLastCalledWith(true, 8);
    expect(button('启用图片 OCR')?.disabled).toBe(true);
    expect(button('重新应用配置')?.disabled).toBe(true);
    directory.mockResolvedValue({ items: [{ ...item, enabled: true, configuration_revision: 9 }] });
    await click('刷新目录');
    expect(button('停用图片 OCR')?.disabled).toBe(false);
    await click('停用图片 OCR');
    expect(save).toHaveBeenLastCalledWith(false, 9);
    expect(host.querySelector('.plugin-grid')).toBeNull();
    expect(host.querySelector('[role=alert]')?.textContent).toBe('当前账号不能管理插件');
    expect(readPolicy).not.toHaveBeenCalled(); expect(legacyRead).not.toHaveBeenCalled();
  } finally { await act(async () => root.unmount()); }
});

it('其他插件保存触发的目录刷新不会吞掉在途 OCR 启停回执', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const client = new BusinessWorkbenchApiClient();
  const items: PluginDirectory['items'] = [
    { plugin_id: 'ocr', title: '图片 OCR', summary: '', category: 'internal', usage: 'user', configured: true,
      enabled: true, state: 'ready', configurable: true, configuration_revision: 7 },
    { plugin_id: 'time_calibration', title: '时间校准', summary: '', category: 'internal', usage: 'context', configured: true,
      enabled: true, state: 'ready', configurable: true, configuration_revision: 1 },
  ];
  const directory = vi.spyOn(client, 'plugins').mockResolvedValue({ items });
  const time: PluginConfigurationRevision = { plugin_id: 'time_calibration', revision: 1, created_at: '2026-11-11T00:00:00Z',
    modified_by: 'admin', configuration: { kind: 'time_calibration', enabled: true, timezone: 'UTC', template: '{date}' } };
  vi.spyOn(client, 'pluginConfiguration').mockResolvedValue(time);
  vi.spyOn(client, 'pluginTimezones').mockResolvedValue({ timezones: ['UTC'] });
  let finishTime!: (value: PluginConfigurationRevision) => void, finishOcr!: (value: PluginConfigurationRevision) => void;
  vi.spyOn(client, 'updatePluginConfiguration').mockImplementation(() => new Promise(resolve => { finishTime = resolve; }));
  const saveOcr = vi.spyOn(client, 'updateOcrActivation').mockImplementation(() => new Promise(resolve => { finishOcr = resolve; }));
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  const click = (label: string) => act(async () => [...host.querySelectorAll('button')].find(value => value.textContent === label)!.click());
  try {
    await act(async () => root.render(<PluginPage client={client} category="internal" bootstrap={null}
      onOpenOcr={() => {}} onExample={() => {}} registerNavigationGuard={() => {}} />));
    await click('配置时间校准');
    await act(async () => host.querySelector<HTMLInputElement>('.configuration-editor input[type=checkbox]')!.click());
    await click('保存配置'); await click('停用图片 OCR');
    await act(async () => finishTime({ ...time, revision: 2, configuration: { ...time.configuration, enabled: false } }));
    expect(directory).toHaveBeenCalledTimes(2);
    directory.mockRejectedValueOnce(new Error('目录暂不可读'));
    await act(async () => finishOcr({ ...time, plugin_id: 'ocr', revision: 8,
      configuration: { kind: 'ocr', enabled: false, default_model: 'native', models: [
        { model_ref: 'native', enabled: true, parameters: { adapter: 'unlimited', timeout_seconds: 120, max_crops: 4, max_new_tokens: 2048 } },
      ] } }));
    expect(saveOcr).toHaveBeenCalledExactlyOnceWith(false, 7);
    expect(directory).toHaveBeenCalledTimes(3);
    expect(host.textContent).toContain('启停设置已提交。目录待刷新');
    expect([...host.querySelectorAll('button')].find(value => value.textContent === '启用图片 OCR')?.disabled).toBe(false);
  } finally { await act(async () => root.unmount()); }
});

it('空目录管理员可导入文件，修订冲突清除预览，重复确认只能针对新预览', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const client = new BusinessWorkbenchApiClient();
  vi.spyOn(client, 'sessionIdentity', 'get').mockReturnValue({ role: 'platform_admin', account_ref: 'admin' } as NonNullable<typeof client.sessionIdentity>);
  vi.spyOn(client, 'plugins').mockResolvedValue({ items: [] });
  vi.spyOn(client, 'mcpProfiles').mockResolvedValue({});
  const review = { action: 'create' as const, expected_revision: 0, preview_digest: 'a'.repeat(64),
    changes: [{ field: 'tools', before: null, after: ['query'] }] };
  const preview = vi.spyOn(client, 'previewMcpImport').mockResolvedValue(review);
  const save = vi.spyOn(client, 'commitMcpImport').mockRejectedValue(new BusinessWorkbenchApiError('当前修订已改变', 'CONFLICT', '', 409));
  const node = document.createElement('div'); document.body.append(node); const root = createRoot(node);
  await act(async () => root.render(<PluginPage client={client} category="mcp" bootstrap={null} onOpenOcr={() => {}}
    onExample={() => {}} registerNavigationGuard={() => {}} />));
  const button = (s: string) => [...node.querySelectorAll('button')].find(el => el.textContent === s);
  expect(button('新建或导入 MCP 实例')!.closest('.plugin-empty')).not.toBeNull();
  expect(node.querySelector('.empty-state svg, .empty-state img')).toBeNull();
  await act(async () => button('新建或导入 MCP 实例')!.click());
  expect(node.textContent).toContain('暂无准入档案');
  expect(node.querySelector('.mcp-registration-fields')).toBeNull();
  expect(button('预览变更')!.disabled).toBe(true);
  const raw = '{"format_version":1,"plugin_id":"research","configuration":{"limits":{"sample":9007199254740993}}}';
  const file = node.querySelector<HTMLInputElement>('[type=file]')!;
  Object.defineProperty(file, 'files', { value: [{ name: 'research.json', text: async () => raw }] });
  await act(async () => file.dispatchEvent(new Event('change', { bubbles: true })));
  await act(async () => button('预览变更')!.click());
  expect(preview).toHaveBeenCalledWith(raw, expect.any(AbortSignal));
  expect(node.textContent).toContain('工具及授权');
  await act(async () => button('确认登记')!.click());
  expect(save).toHaveBeenCalledExactlyOnceWith(raw, review, expect.any(String), expect.any(AbortSignal));
  expect(node.textContent).toContain('当前修订已改变');
  expect(button('确认登记')).toBeUndefined();
  await act(async () => root.unmount());
});

it('工具目录保持调用边界，同插件多工具共用受离页保护的配置编辑器', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  mockDialogMethods();
  const close = vi.spyOn(HTMLDialogElement.prototype, 'close').mockImplementation(function (this: HTMLDialogElement) {
    expect(this.isConnected).toBe(true); this.open = false;
  });
  const directory: PluginDirectory = { items: [
    { plugin_id: 'ocr', tool_ref: 'ocr.recognize', title: '图片 OCR', summary: '识别图片文字和表格。',
      category: 'internal', usage: 'user', configured: true, enabled: true, state: 'ready', entrypoint: 'ocr' },
    { plugin_id: 'recognition', tool_ref: 'recognition', title: '业务要素识别', summary: '识别业务要素。',
      category: 'business', usage: 'model', configured: true, enabled: true, state: 'ready', configurable: true, configuration_revision: 1, operations: [
        { capability_id: 'available', title: '记录查询', summary: '查询设备记录', status: 'available',
          category: 'business', entrypoint: 'message_api', example_messages: ['识别这段交易'] },
        { capability_id: 'limited', title: '受限操作', summary: '范围受限', status: 'limited',
          category: 'business', entrypoint: 'message_api', example_messages: ['不可提交的示例'] }
      ] },
    { plugin_id: 'recognition', tool_ref: 'recognition.lookup', title: '业务要素查询', summary: '查询已识别要素。',
      category: 'business', usage: 'model', configured: true, enabled: true, state: 'ready', configurable: true, configuration_revision: 1 }
  ] };
  const client = new BusinessWorkbenchApiClient();
  const list = vi.spyOn(client, 'plugins').mockResolvedValue(directory);
  const policy: PluginConfigurationRevision = { plugin_id: 'recognition', revision: 1,
    created_at: '2026-11-11T00:00:00Z', modified_by: 'fixture', configuration: { kind: 'activation', enabled: true } };
  const read = vi.spyOn(client, 'pluginConfiguration').mockResolvedValue(policy);
  const saved: PluginConfigurationRevision = { ...policy, revision: 2, configuration: { kind: 'activation', enabled: false } };
  let complete!: (value: PluginConfigurationRevision) => void;
  const save = vi.spyOn(client, 'updatePluginConfiguration').mockImplementation(() => new Promise(resolve => { complete = resolve; }));
  const apply = vi.spyOn(client, 'applyPluginConfiguration').mockResolvedValue(saved);
  const example = vi.fn(), openOcr = vi.fn(), guard = vi.fn<(value: NavigationGuard | null) => void>();
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host);
  const button = (label: string) => [...host.querySelectorAll('button')].find(item => item.textContent === label)!;
  try {
    await act(async () => root.render(<PluginPage client={client} category="internal" bootstrap={null}
      onOpenOcr={openOcr} onExample={example} registerNavigationGuard={guard} />));
    expect(host.textContent).toContain('直接操作'); expect(host.textContent).not.toContain('业务要素识别');
    expect(host.textContent).not.toContain('识别图片文字和表格。');
    await act(async () => button('显示简介').click());
    expect(host.textContent).toContain('识别图片文字和表格。');
    expect(button('收起简介').getAttribute('aria-expanded')).toBe('true');
    await act(async () => button('收起简介').click());
    expect(host.textContent).not.toContain('识别图片文字和表格。');
    await act(async () => button('打开图片 OCR').click());
    expect(openOcr).toHaveBeenCalledOnce(); expect(example).not.toHaveBeenCalled();
    await act(async () => root.render(<PluginPage client={client} category="business" bootstrap={null}
      onOpenOcr={openOcr} onExample={example} registerNavigationGuard={guard} />));
    expect(host.textContent).toContain('记录查询'); expect(host.textContent).toContain('受限操作');
    expect(host.textContent).not.toContain('不可提交的示例'); expect(host.textContent).not.toContain('图片 OCR');
    await act(async () => button('填入对话：识别这段交易').click());
    expect(example).toHaveBeenCalledExactlyOnceWith('识别这段交易');
    await act(async () => button('配置业务要素查询').click());
    expect(host.querySelectorAll('.configuration-editor')).toHaveLength(1);
    expect(host.querySelector('.configuration-editor')?.getAttribute('aria-label')).toBe('业务要素查询配置');
    expect(document.activeElement).toBe(host.querySelector('.configuration-editor h2'));
    expect(read).toHaveBeenCalledOnce();
    const enabled = host.querySelector<HTMLInputElement>('.configuration-editor input[type="checkbox"]')!;
    const proceed = vi.fn();
    await act(async () => enabled.click());
    await act(async () => button('收起业务要素识别').click());
    expect(host.querySelectorAll('.configuration-editor')).toHaveLength(1);
    expect(enabled.checked).toBe(false); expect(host.querySelector('dialog')?.open).toBe(true);
    expect(read).toHaveBeenCalledOnce();
    await act(async () => button('留在此页').click());
    expect(close).toHaveBeenCalledTimes(1);
    await act(async () => guard.mock.lastCall![0]!(proceed));
    expect(proceed).not.toHaveBeenCalled(); expect(host.querySelector('dialog')?.open).toBe(true);
    await act(async () => host.querySelector('dialog')!.dispatchEvent(new Event('cancel', { cancelable: true })));
    expect(close).toHaveBeenCalledTimes(2);
    expect(host.querySelector('dialog')).toBeNull(); expect(proceed).not.toHaveBeenCalled();
    await act(async () => button('撤销未保存修改').click());
    expect(enabled.checked).toBe(true);
    await act(async () => guard.mock.lastCall![0]!(proceed));
    expect(proceed).toHaveBeenCalledTimes(1);
    await act(async () => enabled.click());
    await act(async () => button('保存配置').click());
    expect(save).toHaveBeenCalledExactlyOnceWith('recognition', { kind: 'activation', enabled: false }, 1);
    expect(host.querySelectorAll('.configuration-editor')).toHaveLength(1);
    expect(read).toHaveBeenCalledOnce();
    await act(async () => button('重新应用配置').click());
    expect(host.querySelector('dialog')?.textContent).toContain('当前操作尚未结束');
    expect(button('丢弃修改并离开')).toBeUndefined(); expect(apply).not.toHaveBeenCalled();
    await act(async () => button('留在此页').click());
    await act(async () => guard.mock.lastCall![0]!(proceed));
    list.mockResolvedValue({ items: directory.items.map(item => item.plugin_id === 'recognition'
      ? { ...item, configuration_revision: 2 } : item) });
    read.mockResolvedValue(saved);
    await act(async () => complete(saved));
    expect(proceed).toHaveBeenCalledTimes(1);
    expect(host.querySelector('dialog')?.open).toBe(true);
    expect(host.querySelector('dialog')?.textContent).toContain('当前没有未保存的修改');
    expect(button('丢弃修改并离开')).toBeUndefined();
    expect(button('离开此页').classList.contains('control--danger')).toBe(false);
    await act(async () => button('离开此页').click());
    expect(proceed).toHaveBeenCalledTimes(2); expect(host.querySelector('dialog')).toBeNull();
    await act(async () => guard.mock.lastCall![0]!(proceed));
    expect(proceed).toHaveBeenCalledTimes(3); expect(host.querySelector('dialog')).toBeNull();
    const trigger = button('收起业务要素查询');
    expect(trigger.getAttribute('aria-expanded')).toBe('true');
    await act(async () => button('收起配置').click());
    expect(host.querySelector('.configuration-editor')).toBeNull();
    expect(trigger.getAttribute('aria-expanded')).toBe('false');
    expect(document.activeElement).toBe(trigger);
    await act(async () => button('配置业务要素查询').click());
    await act(async () => host.querySelector<HTMLInputElement>('.configuration-editor input[type="checkbox"]')!.click());
    await act(async () => button('重新应用配置').click());
    expect(host.querySelector('dialog')?.textContent).toContain('离开将丢弃这些内容');
    expect(button('丢弃修改并离开').classList.contains('control--danger')).toBe(true);
    await act(async () => button('留在此页').click());
    expect(apply).not.toHaveBeenCalled(); expect(host.querySelector('.configuration-editor')).not.toBeNull();
    await act(async () => button('重新应用配置').click());
    const closeCount = close.mock.calls.length;
    await act(async () => button('丢弃修改并离开').click());
    expect(close).toHaveBeenCalledTimes(closeCount + 1);
    expect(host.querySelector('.configuration-editor')).toBeNull();
    expect(apply).toHaveBeenCalledExactlyOnceWith('recognition', 2); expect(save).toHaveBeenCalledOnce();
  } finally { await act(async () => root.unmount()); }
});

it('时区候选来自服务端，保存中不能收起，管理权限消失后移除配置', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  mockDialogMethods();
  const client = new BusinessWorkbenchApiClient();
  const item: PluginDirectory['items'][number] = { plugin_id: 'time_calibration', title: '时间校准',
    summary: '提供当前时间。', category: 'internal', usage: 'context', configured: true, enabled: true,
    state: 'ready', configurable: true };
  const directory = vi.spyOn(client, 'plugins').mockResolvedValue({ items: [item] });
  const policy: PluginConfigurationRevision = { plugin_id: 'time_calibration', revision: 1,
    created_at: '2026-11-11T00:00:00Z', modified_by: 'fixture', configuration: {
      kind: 'time_calibration', enabled: true, timezone: 'US/Eastern', template: '{timestamp}' } };
  vi.spyOn(client, 'pluginConfiguration').mockResolvedValue(policy);
  const zones = vi.spyOn(client, 'pluginTimezones').mockResolvedValue({ timezones: ['Asia/Shanghai', 'UTC'] });
  let complete!: (value: PluginConfigurationRevision) => void;
  let fail!: (reason: unknown) => void;
  const save = vi.spyOn(client, 'updatePluginConfiguration').mockImplementation(() =>
    new Promise((resolve, reject) => { complete = resolve; fail = reject; }));
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host);
  const button = (label: string) => [...host.querySelectorAll('button')].find(value => value.textContent === label)!;
  try {
    await act(async () => root.render(<PluginPage client={client} category="internal" bootstrap={null}
      onOpenOcr={() => {}} onExample={() => {}} registerNavigationGuard={() => {}} />));
    await act(async () => button('配置时间校准').click());
    expect(zones).toHaveBeenCalledOnce();
    const select = host.querySelector('select')!;
    expect(select.value).toBe('US/Eastern');
    expect([...select.options].map(option => option.value)).toEqual(['Asia/Shanghai', 'US/Eastern', 'UTC']);
    await act(async () => {
      select.value = 'UTC'; select.dispatchEvent(new Event('change', { bubbles: true }));
    });
    await act(async () => button('保存配置').click());
    expect(save).toHaveBeenCalledExactlyOnceWith('time_calibration', {
      kind: 'time_calibration', enabled: true, timezone: 'UTC', template: '{timestamp}' }, 1);
    expect(button('收起配置').disabled).toBe(true);
    await act(async () => button('收起时间校准').click());
    expect(host.querySelector('.configuration-editor')).not.toBeNull();
    expect(host.querySelector('dialog')?.textContent).toContain('当前操作尚未结束');
    await act(async () => button('留在此页').click());
    await act(async () => complete({ ...policy, revision: 2,
      configuration: { ...policy.configuration, timezone: 'UTC' } as typeof policy.configuration }));
    expect(select.value).toBe('UTC');
    await act(async () => {
      const input = host.querySelector('textarea')!;
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(input, '{unsupported}');
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
    for (const status of [400, 422]) {
      const readsBeforeRejection = directory.mock.calls.length;
      save.mockRejectedValueOnce(new BusinessWorkbenchApiError('模板变量不符合契约', 'REQUEST_FIELD_INVALID', '', status));
      await act(async () => button('保存配置').click());
      expect(directory).toHaveBeenCalledTimes(readsBeforeRejection);
      expect(host.querySelector('textarea')!.value).toBe('{unsupported}');
      expect(host.querySelector('[role="alert"]')?.textContent).toBe('模板变量不符合契约');
      expect(button('保存配置').disabled).toBe(false);
    }
    directory.mockResolvedValue({ items: [{ ...item, configurable: false }] });
    await act(async () => button('刷新目录').click());
    expect(host.querySelector('.configuration-editor')).toBeNull();
    expect(button('配置时间校准')).toBeUndefined();
    directory.mockResolvedValue({ items: [item] });
    await act(async () => button('刷新目录').click());
    await act(async () => button('配置时间校准').click());
    directory.mockRejectedValue(new BusinessWorkbenchApiError('当前账号不能管理插件', 'FORBIDDEN', '', 403));
    await act(async () => button('刷新目录').click());
    expect(host.querySelector('.configuration-editor')).toBeNull();
    expect(host.querySelector('.plugin-grid')).toBeNull();
    expect(host.querySelector('[role="alert"]')?.textContent).toBe('当前账号不能管理插件');
    directory.mockResolvedValue({ items: [item] });
    await act(async () => button('刷新目录').click());
    await act(async () => button('配置时间校准').click());
    await act(async () => {
      const select = host.querySelector('select')!;
      select.value = 'UTC'; select.dispatchEvent(new Event('change', { bubbles: true }));
    });
    await act(async () => button('保存配置').click());
    directory.mockResolvedValue({ items: [{ ...item, configurable: false }] });
    await act(async () => button('刷新目录').click());
    expect(host.querySelector('.configuration-editor')).toBeNull();
    directory.mockResolvedValue({ items: [item] });
    await act(async () => button('刷新目录').click());
    await act(async () => button('配置时间校准').click());
    const replacement = host.querySelector('.configuration-editor')!;
    await act(async () => {
      const input = replacement.querySelector('textarea')!;
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(input, '当前时间：{timestamp}');
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
    const readsBeforeLateFailure = directory.mock.calls.length;
    await act(async () => fail(new BusinessWorkbenchApiError('旧保存的权限已撤销', 'FORBIDDEN', '', 403)));
    expect(host.querySelector('.configuration-editor')).toBe(replacement);
    expect(host.querySelector('textarea')!.value).toBe('当前时间：{timestamp}');
    expect(directory).toHaveBeenCalledTimes(readsBeforeLateFailure);
    let finishDirectory!: (value: PluginDirectory) => void;
    directory.mockImplementationOnce(() => new Promise(resolve => { finishDirectory = resolve; }));
    await act(async () => button('刷新目录').click());
    const staleDirectorySignal = directory.mock.lastCall![0]!;
    save.mockRejectedValueOnce(new BusinessWorkbenchApiError('配置权限已撤销', 'FORBIDDEN', '', 403));
    await act(async () => button('保存配置').click());
    expect(host.querySelector('.configuration-editor')).toBeNull();
    expect(host.querySelector('.plugin-grid')).toBeNull();
    expect(host.querySelector('[role="alert"]')?.textContent).toBe('配置权限已撤销');
    await act(async () => finishDirectory({ items: [item] }));
    expect(host.querySelector('.plugin-grid')).toBeNull();
    expect(button('配置时间校准')).toBeUndefined();
    expect(staleDirectorySignal.aborted).toBe(true);
  } finally { await act(async () => root.unmount()); }
});


it('MCP 目录使用结构化来源并按实例独立配置，业务目录不重复展示', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const client = new BusinessWorkbenchApiClient();
  const common = { title: '外部数据', summary: '读取已授权资料。', category: 'business' as const,
    integration_kind: 'mcp' as const, usage: 'model' as const, configured: true, enabled: true,
    state: 'ready', configurable: true, published_tool_count: 2 };
  vi.spyOn(client, 'plugins').mockResolvedValue({ items: [{ ...common, plugin_id: 'first' }, { ...common, plugin_id: 'second' }] });
  const read = vi.spyOn(client, 'pluginConfiguration').mockImplementation(async plugin_id => ({ plugin_id,
    revision: 1, created_at: '2026-11-12T00:00:00Z', modified_by: 'fixture', configuration: { kind: 'activation', enabled: true } }));
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host);
  const props = { client, bootstrap: null, onOpenOcr: () => {}, onExample: () => {}, registerNavigationGuard: () => {} };
  try {
    await act(async () => root.render(<PluginPage {...props} category="business" />));
    expect(host.querySelectorAll('.plugin-grid article')).toHaveLength(0);
    await act(async () => root.render(<PluginPage {...props} category="mcp" />));
    expect(host.querySelector('h1')?.textContent).toBe('MCP 外部工具');
    expect([...host.querySelectorAll('.plugin-grid article code')].map(item => item.textContent)).toEqual(['first', 'second']);
    const triggers = [...host.querySelectorAll<HTMLButtonElement>('.plugin-grid button[aria-expanded]')];
    await act(async () => triggers[1].click());
    expect(read).toHaveBeenCalledExactlyOnceWith('second', expect.any(AbortSignal));
    expect(host.querySelectorAll('.configuration-editor')).toHaveLength(1);
    const directory = host.querySelector<HTMLElement>('.plugin-grid')!;
    expect(directory.hidden).toBe(true);
    await act(async () => host.querySelector<HTMLButtonElement>('.configuration-editor .section-heading button')!.click());
    expect(directory.hidden).toBe(false);
    expect(document.activeElement).toBe(triggers[1]);
    await act(async () => triggers[0].click());
    expect(read).toHaveBeenLastCalledWith('first', expect.any(AbortSignal));
    expect(host.querySelectorAll('.configuration-editor')).toHaveLength(1);
  } finally { await act(async () => root.unmount()); }
});
