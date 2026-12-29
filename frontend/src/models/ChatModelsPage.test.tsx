/** 验证模型注册、OCR 策略与目录返回，覆盖重试、并发修订和默认选择。 */
// @vitest-environment jsdom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { BusinessWorkbenchApiClient, BusinessWorkbenchApiError, type OcrPluginConfiguration, type PluginConfigurationRevision } from '../api/client';
import { mockDialogMethods } from '../shared/browser.test-support';
import { useWorkbenchRouter } from '../shell/router';
import { ChatModelsPage } from './ChatModelsPage';

const configuration: OcrPluginConfiguration = { kind: 'ocr', enabled: false, default_model: 'vision', models: [
  { model_ref: 'vision', enabled: true, modes: ['off', 'on'], default_mode: 'off',
    parameters: { adapter: 'vision_chat', timeout_seconds: 60, max_output_tokens: 1024, temperature: 0.2, top_p: 1 } },
] };
const initial: PluginConfigurationRevision = { plugin_id: 'ocr', revision: 7, configuration,
  created_at: '2026-11-11T00:00:00Z', modified_by: 'admin' };

beforeEach(() => { vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true); mockDialogMethods(); });
afterEach(() => {
  vi.restoreAllMocks(); vi.unstubAllGlobals(); document.body.replaceChildren(); window.history.replaceState(null, '', '/');
});
function surface() {
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host);
  const button = (text: string) => [...host.querySelectorAll('button')].find(value => value.textContent === text)!;
  return { host, root, button,
    click: (text: string) => act(async () => button(text).click()),
    budget: (value: number) => act(async () => {
      const input = host.querySelector<HTMLInputElement>('input[type=number]')!;
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, String(value));
      input.dispatchEvent(new Event('input', { bubbles: true }));
    }) };
}
function RoutedModels({ client }: { client: BusinessWorkbenchApiClient }) {
  const { route, navigate, registerNavigationGuard } = useWorkbenchRouter();
  return <ChatModelsPage client={client} modelRef={route.modelRef} modelPurpose={route.modelPurpose}
    openModel={modelRef => navigate({ workspace: 'models', modelRef })}
    openOcrPolicy={() => navigate({ workspace: 'models', modelPurpose: 'ocr' })}
    registerNavigationGuard={registerNavigationGuard} onSaved={() => {}} />;
}

it.each([false, true])('停用的通用视觉模型按部署能力显示，结构化输出为 %s', async structured => {
  window.history.replaceState(null, '', '#/models?purpose=ocr');
  const client = new BusinessWorkbenchApiClient();
  const directory = vi.spyOn(client, 'chatModels').mockRejectedValue(new Error('目录不可读'));
  vi.spyOn(client, 'ocrModelPolicy').mockResolvedValue({ ...initial,
    configuration: { ...configuration, models: [
      { model_ref: 'vision', enabled: true, modes: ['off'], default_mode: 'off',
        parameters: { adapter: 'vision_chat', timeout_seconds: 60, max_output_tokens: 1024, temperature: 0.2, top_p: 1 } },
    ] },
    recognition_capabilities: { vision: { text: true, table: false, visual_question: true, template_profile: 'standard', structured_output: structured } },
  });
  const { root, host } = surface();
  try {
    await act(async () => root.render(<RoutedModels client={client} />));
    expect(host.textContent).toContain('文字、图片问答');
    expect(host.textContent).toContain(structured ? '已启用结构化输出' : '未启用结构化输出');
    expect(host.textContent).not.toContain('允许开启思考');
    expect(directory).not.toHaveBeenCalled();
  } finally { await act(async () => root.unmount()); }
});

it('OCR 深链和重新挂载恢复同一策略，未保存返回受保护，目录故障仍有入口', async () => {
  window.history.replaceState(null, '', '#/models?purpose=ocr');
  const client = new BusinessWorkbenchApiClient();
  const read = vi.spyOn(client, 'ocrModelPolicy').mockResolvedValue(initial);
  const directory = vi.spyOn(client, 'chatModels').mockRejectedValue(new Error('模型目录暂不可读'));
  const { host, root, click, budget } = surface();
  try {
    await act(async () => root.render(<RoutedModels client={client} />));
    expect(host.querySelector('h1')?.textContent).toBe('图像识别策略');
    expect(document.activeElement).toBe(host.querySelector('.configuration-editor h2'));
    expect(directory).not.toHaveBeenCalled();
    await act(async () => root.render(null));
    await act(async () => root.render(<RoutedModels client={client} />));
    expect(read).toHaveBeenCalledTimes(2);
    expect(host.textContent).toContain('总开关已停用');
    expect(host.querySelectorAll('.configuration-editor > form > .checkbox-field')).toHaveLength(0);
    await budget(90); await click('返回模型目录');
    expect(host.querySelector('dialog')?.open).toBe(true);
    expect(window.location.hash).toBe('#/models?purpose=ocr');
    await click('留在此页');
    expect(host.querySelector<HTMLInputElement>('input[type=number]')?.value).toBe('90');
    await click('返回模型目录'); await click('丢弃修改并离开');
    expect(window.location.hash).toBe('#/models');
    expect(document.activeElement).toBe(host.querySelector('h1'));
    expect(document.activeElement?.textContent).toBe('模型配置');
    expect(host.textContent).toContain('模型目录暂不可读');
    await click('配置图像识别策略');
    expect(window.location.hash).toBe('#/models?purpose=ocr');
    expect(host.querySelector<HTMLInputElement>('input[type=number]')?.value).toBe('60');
    expect(read).toHaveBeenCalledTimes(3);
  } finally { await act(async () => root.unmount()); }
});

it('从模型深链进入时，目录读取失败或模型移除仍能返回目录', async () => {
  window.history.replaceState(null, '', '#/models?model_ref=removed');
  const client = new BusinessWorkbenchApiClient();
  const directory = vi.spyOn(client, 'chatModels').mockRejectedValueOnce(new Error('目录连接中断'))
    .mockResolvedValue({ models: [], active_model_ref: null });
  const { host, root, click } = surface();
  try {
    await act(async () => root.render(<RoutedModels client={client} />));
    expect(host.querySelector('[role=alert]')?.textContent).toBe('目录连接中断');
    expect(host.querySelector('h1')?.textContent).toBe('模型参数');
    await click('重新读取模型');
    expect(directory).toHaveBeenCalledTimes(2);
    expect(host.querySelector('h1')?.textContent).toBe('模型未登记');
    await click('返回模型目录');
    expect(window.location.hash).toBe('#/models');
    expect(document.activeElement?.textContent).toBe('模型配置');
  } finally { await act(async () => root.unmount()); }
});

it('模型冲突保留草稿，重读不把总开关变化当作模型修改，已保存但应用失败不重复保存', async () => {
  const client = new BusinessWorkbenchApiClient();
  const models = [{ ...configuration.models[0], parameters: { ...configuration.models[0].parameters, timeout_seconds: 90 } }];
  const latest = { ...initial, revision: 8, configuration: { ...configuration, enabled: true, models } };
  const read = vi.spyOn(client, 'ocrModelPolicy').mockResolvedValueOnce(initial).mockResolvedValue(latest);
  const save = vi.spyOn(client, 'updateOcrModelPolicy')
    .mockRejectedValueOnce(new BusinessWorkbenchApiError('配置已更新，请重新读取', 'plugin_configuration_conflict', '', 409))
    .mockImplementation(async fields => ({ ...latest, revision: 9, application_status: 'unavailable',
      configuration: { ...latest.configuration, ...fields } }));
  const legacyRead = vi.spyOn(client, 'pluginConfiguration'), legacySave = vi.spyOn(client, 'updatePluginConfiguration');
  const { host, root, button, click, budget } = surface();
  try {
    await act(async () => root.render(<ChatModelsPage client={client} modelPurpose="ocr" openModel={() => {}}
      openOcrPolicy={() => {}} registerNavigationGuard={() => {}} onSaved={() => {}} />));
    await budget(90); await click('保存配置');
    expect(save).toHaveBeenLastCalledWith({ default_model: 'vision', models }, 7);
    expect(host.querySelector<HTMLInputElement>('input[type=number]')?.value).toBe('90');
    await click('读取最新配置并保留草稿');
    expect(host.textContent).toContain('总开关已启用');
    expect(button('保存配置').disabled).toBe(true);
    await budget(91); await click('保存配置');
    expect(save.mock.lastCall?.[1]).toBe(8);
    expect(save.mock.lastCall?.[0]).not.toHaveProperty('enabled');
    expect(host.textContent).toContain('配置已保存，暂未应用');
    expect(button('保存配置').disabled).toBe(true);
    expect(legacyRead).not.toHaveBeenCalled(); expect(legacySave).not.toHaveBeenCalled();
    const fieldError = '默认模型必须指向启用模型。';
    save.mockRejectedValueOnce(new BusinessWorkbenchApiError('配置未通过校验', 'REQUEST_FIELD_INVALID', '', 400,
      { default_model: fieldError }));
    await budget(92); await click('保存配置'); await click(fieldError);
    expect(document.activeElement).toBe(host.querySelector('form select'));
    await click('撤销未保存修改');
    read.mockRejectedValueOnce(new BusinessWorkbenchApiError('当前账号不能管理模型', 'FORBIDDEN', '', 403));
    await click('重新读取配置');
    expect(host.querySelector('form')).toBeNull();
    expect(host.querySelector('[role=alert]')?.textContent).toBe('当前账号不能管理模型');
  } finally { await act(async () => root.unmount()); }
});

it('OCR 连续参数保留合法小数，修改预算不被整数或百分位步长阻断', async () => {
  const client = new BusinessWorkbenchApiClient();
  const fractional: OcrPluginConfiguration = { ...configuration, models: [
    { ...configuration.models[0], parameters: { adapter: 'vision_chat', timeout_seconds: 0.5,
      max_output_tokens: 1024, temperature: 0.123, top_p: 0.005 } },
    { model_ref: 'native', enabled: true, modes: ['off'], default_mode: 'off',
      parameters: { adapter: 'unlimited', timeout_seconds: 0.25, max_crops: 16, max_new_tokens: 1024, max_page_tokens: 0 } },
  ] };
  vi.spyOn(client, 'ocrModelPolicy').mockResolvedValue({ ...initial, configuration: fractional });
  const save = vi.spyOn(client, 'updateOcrModelPolicy').mockImplementation(async fields => ({ ...initial,
    revision: 8, configuration: { ...fractional, ...fields } }));
  const { host, root, click, budget } = surface();
  try {
    await act(async () => root.render(<ChatModelsPage client={client} modelPurpose="ocr" openModel={() => {}}
      openOcrPolicy={() => {}} registerNavigationGuard={() => {}} onSaved={() => {}} />));
    await budget(0.625);
    expect([...host.querySelectorAll<HTMLInputElement>('input[type=number]')].every(input => input.validity.valid)).toBe(true);
    await click('保存配置');
    expect(save).toHaveBeenCalledExactlyOnceWith({ default_model: 'vision', models: [
      { ...fractional.models[0], parameters: { ...fractional.models[0].parameters, timeout_seconds: 0.625 } },
      fractional.models[1],
    ] }, 7);
  } finally { await act(async () => root.unmount()); }
});

it('权威 OCR 策略未准备时保留读取错误，恢复后从原详情读取原修订', async () => {
  const client = new BusinessWorkbenchApiClient();
  vi.spyOn(client, 'ocrModelPolicy').mockRejectedValueOnce(
    new BusinessWorkbenchApiError('本实例尚未配置 OCR 模型策略。', 'ocr_policy_unconfigured', '', 409)).mockResolvedValue(initial);
  const save = vi.spyOn(client, 'updateOcrModelPolicy');
  const { host, root, click } = surface();
  try {
    await act(async () => root.render(<ChatModelsPage client={client} modelPurpose="ocr" openModel={() => {}}
      openOcrPolicy={() => {}} registerNavigationGuard={() => {}} onSaved={() => {}} />));
    expect(host.querySelector('[role=alert]')?.textContent).toContain('尚未配置 OCR 模型策略');
    expect(host.querySelector('form')).toBeNull();
    await click('重新读取配置');
    expect(host.textContent).toContain('修订 7');
    expect(host.querySelector<HTMLInputElement>('input[type=number]')?.value).toBe('60');
    expect(save).not.toHaveBeenCalled();
  } finally { await act(async () => root.unmount()); }
});

it('管理员在模型目录注册服务模型，发布完成后刷新目录并保留原默认模型', async () => {
  const client = new BusinessWorkbenchApiClient();
  const model = { model_ref: 'old', name: 'existing', provider_ref: 'vllm_chat_http_v1', managed: true };
  const directory = { models: [model], active_model_ref: model.model_ref };
  vi.spyOn(client, 'chatModels').mockResolvedValueOnce(directory).mockResolvedValue({
    ...directory, models: [model, { ...model, model_ref: 'new', name: 'short-model', context_length: 8192 }],
  });
  const generation = 'sha256:' + 'a'.repeat(64);
  const services = vi.spyOn(client, 'modelRegistrationServices').mockResolvedValue({ generation, services: ['generation-b'] });
  vi.spyOn(client, 'modelRegistrationCandidates').mockRejectedValueOnce(
    new BusinessWorkbenchApiError('配置已变化', 'MODEL_CONFIGURATION_CONFLICT', '', 409)).mockResolvedValue({
    provider_ref: 'vllm_chat_http_v1', status: 'available', models: ['short-model'],
  });
  const operation = 'register-' + 'b'.repeat(40);
  const register = vi.spyOn(client, 'registerChatModel').mockRejectedValueOnce(new TypeError('Failed to fetch'))
    .mockResolvedValue({ operation, state: 'pending', message: '已受理' });
  vi.spyOn(client, 'modelRegistrationStatus').mockResolvedValueOnce({ operation, state: 'failed', message: '所选服务未找到该模型' })
    .mockResolvedValue({ operation, state: 'registered', message: '模型已注册', model_ref: 'new' });
  // 禁用标签页存储的浏览器仍能跟踪本次已受理的注册。
  vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => { throw new DOMException('存储不可用'); });
  const { host, root, click } = surface();
  try {
    await act(async () => root.render(<RoutedModels client={client} />));
    await click('注册模型');
    expect(document.activeElement).toBe(host.querySelector('h1'));
    expect(host.querySelector('[role=alert]')?.textContent).toContain('活动配置已变化');
    expect(host.querySelector('form')).toBeNull();
    await click('重新读取服务');
    await act(async () => {
      const input = host.querySelector<HTMLInputElement>('input')!;
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, 'missing-model');
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await click('验证并注册');
    expect(host.querySelector('[role=alert]')?.textContent).toBe('未收到注册结果，请检查连接后重新验证。');
    expect(host.querySelector('input')?.value).toBe('missing-model');
    await click('重新验证并注册');
    expect(host.querySelector('[role=alert]')?.textContent).toContain('未找到该模型');
    expect(services).toHaveBeenCalledTimes(2);
    await click('short-model');
    expect(host.querySelector('[role=alert]')).toBeNull();
    await click('验证并注册');
    expect(register.mock.calls.map(([request]) => request)).toEqual(['missing-model', 'missing-model', 'short-model'].map(model_id =>
      ({ generation, service_ref: 'generation-b', model_id })));
    expect(document.activeElement).toBe(host.querySelector('h1'));
    expect(host.querySelector('.is-active h2')?.textContent).toBe('existing');
    expect(host.textContent).toContain('short-model');
  } finally { await act(async () => root.unmount()); }
});

it('恢复时按中断前的服务和配置代重试原申请', async () => {
  const client = new BusinessWorkbenchApiClient();
  const request = {generation: 'sha256:' + 'a'.repeat(64), service_ref: 'old', model_id: 'saved'};
  const operation = 'register-' + 'b'.repeat(40);
  sessionStorage.setItem('workbench.pending-model-registration', operation);
  vi.spyOn(client, 'chatModels').mockResolvedValue({models: [], active_model_ref: null});
  vi.spyOn(client, 'modelRegistrationServices').mockRejectedValueOnce(new Error('暂时无法读取推理服务'))
    .mockResolvedValue({ generation: 'sha256:' + 'c'.repeat(64), services: ['new'] });
  vi.spyOn(client, 'modelRegistrationCandidates').mockResolvedValue({provider_ref: 'ollama_native_http_v2', status: 'unavailable'});
  vi.spyOn(client, 'modelRegistrationStatus').mockResolvedValue({operation, state: 'failed', message: '已中断', retry_request: request});
  const register = vi.spyOn(client, 'registerChatModel').mockResolvedValue({operation, state: 'registered', message: '已恢复'});
  const { host, root, click } = surface();
  try {
    await act(async () => root.render(<RoutedModels client={client} />));
    await click('注册模型');
    expect(host.textContent).toContain('暂时无法读取推理服务');
    await click('重新读取服务');
    await click('返回模型目录');
    expect(document.activeElement).toBe(host.querySelector('h1'));
    await click('注册模型');
    await click('重试原申请');
    expect(register).toHaveBeenCalledExactlyOnceWith(request, expect.any(AbortSignal));
  } finally { await act(async () => root.unmount()); }
});

it('OCR 并发纳入同一模型后要求重新选择，留空的预算交给适配器', async () => {
  const client = new BusinessWorkbenchApiClient();
  const bindings = ['a', 'b', 'missing'].map(id => ({ purpose: 'ocr' as const, adapter: 'vision_chat', binding_ref: id,
    recognition_capabilities: id === 'missing' ? null : { text: true, table: false, visual_question: false },
    policy_ref: id, model_id: 'Scan' + id.toUpperCase(), credential_reference_assigned: false }));
  vi.spyOn(client, 'chatModels').mockResolvedValue({ active_model_ref: null, models: [], deployment: {
    configuration_digest: 'sha256:' + '1'.repeat(64), services: [{ service_ref: 'scan', role: 'generation',
      node: 'gpu', owner: 'external', capacity_ref: 'pool', admission: 'runtime', slots: 1, bindings }] } });
  vi.spyOn(client, 'modelRegistrationServices').mockResolvedValue({ services: [] });
  const latest = { ...configuration, models: [...configuration.models, { model_ref: 'a', parameters: { adapter: 'vision_chat' as const } }] };
  vi.spyOn(client, 'ocrModelPolicy').mockResolvedValueOnce(initial).mockResolvedValue({ ...initial, revision: 8, configuration: latest });
  const save = vi.spyOn(client, 'updateOcrModelPolicy')
    .mockRejectedValueOnce(new BusinessWorkbenchApiError('策略已更新', 'plugin_configuration_conflict', '', 409))
    .mockRejectedValueOnce(new TypeError('Failed to fetch'))
    .mockResolvedValue({ ...initial, revision: 9 });
  const { host, root, click, budget, button } = surface();
  try {
    await act(async () => root.render(<RoutedModels client={client} />));
    await click('注册模型');
    await act(async () => host.querySelectorAll<HTMLButtonElement>('.registration-uses button')[1].click());
    expect(host.textContent).not.toContain('ScanMISSING');
    await budget(3072);
    await click('加入识别策略');
    expect(save).toHaveBeenLastCalledWith({ default_model: 'vision', models: [...configuration.models,
      { model_ref: 'a', parameters: { adapter: 'vision_chat', max_output_tokens: 3072 } }] }, 7);
    expect(host.querySelector('button[type=submit]:enabled')).toBeNull();
    await click('重新读取策略');
    const select = host.querySelector<HTMLSelectElement>('form select')!;
    expect(select.value).toBe('');
    expect(button('加入识别策略').disabled).toBe(true);
    await act(async () => { select.value = 'b'; select.dispatchEvent(new Event('change', { bubbles: true })); });
    await click('加入识别策略');
    expect(save).toHaveBeenLastCalledWith({ default_model: 'vision', models: [...latest.models,
      { model_ref: 'b', parameters: { adapter: 'vision_chat' } }] }, 8);
    expect(host.querySelector('[role=alert]')?.textContent).toContain('重新读取识别策略');
    await click('重新读取策略');
    expect(host.querySelector<HTMLSelectElement>('form select')?.value).toBe('b');
    expect(save).toHaveBeenCalledTimes(2);
    await click('加入识别策略');
    expect(host.textContent).toContain('修订 9');
  } finally { await act(async () => root.unmount()); }
});

it('默认模型切换提交后目录读取失败仍确认成功，刷新不会重复切换', async () => {
  const client = new BusinessWorkbenchApiClient();
  const directory = { models: ['a', 'b'].map(ref => ({ model_ref: ref, name: ref, provider_ref: 'provider', managed: true,
    capabilities: { modes: ['off' as const], tools: true, structured_output: false, preserve_thinking: false } })), active_model_ref: 'a' };
  const read = vi.spyOn(client, 'chatModels').mockResolvedValueOnce(directory).mockRejectedValue(new Error('目录暂不可读'));
  const save = vi.spyOn(client, 'activateChatModel').mockResolvedValue({ ...directory, active_model_ref: 'b' });
  const { host, root, click } = surface();
  try {
    await act(async () => root.render(<ChatModelsPage client={client} openModel={() => {}}
      openOcrPolicy={() => {}} registerNavigationGuard={() => {}} onSaved={() => {}} />));
    await click('设为新任务默认');
    expect(host.querySelector('.is-active h2')?.textContent).toBe('b');
    expect(host.textContent).toContain('已提交，目录待刷新');
    expect(host.querySelector('[role=alert]')).toBeNull();
    await click('刷新列表');
    expect(read).toHaveBeenCalledTimes(3);
    expect(save).toHaveBeenCalledExactlyOnceWith('b', 'a');
  } finally { await act(async () => root.unmount()); }
});


it('纯文本模型保留配置和设为默认的入口', async () => {
  const client = new BusinessWorkbenchApiClient();
  vi.spyOn(client, 'chatModels').mockResolvedValue({ active_model_ref: 'a',
    models: [{ model_ref: 'b', name: 'tools-off', provider_ref: 'provider', managed: true,
      capabilities: { modes: ['off'], tools: false, structured_output: true, preserve_thinking: false } }] });
  const save = vi.spyOn(client, 'activateChatModel');
  const { host, root } = surface();
  try {
    await act(async () => root.render(<ChatModelsPage client={client} openModel={() => {}}
      openOcrPolicy={() => {}} registerNavigationGuard={() => {}} onSaved={() => {}} />));
    expect(host.textContent).toContain('仅支持文本对话');
    const buttons = Array.from(host.querySelectorAll('button'));
    expect(buttons.find(b => b.textContent?.includes('配置参数'))?.disabled).toBe(false);
    expect(buttons.find(b => b.textContent?.includes('设为新任务默认'))?.disabled).toBe(false);
    expect(save).not.toHaveBeenCalled();
  } finally { await act(async () => root.unmount()); }
});


it.each([false, true])('静态绑定展示真实能力且支持切换，工具为 %s', async tools => {
  const client = new BusinessWorkbenchApiClient();
  const directory = { active_model_ref: 'current', models: [
    { model_ref: 'static', name: 'text-model', provider_ref: 'ollama_native_http_v2', managed: false,
      static_timeout_seconds: tools ? 120 : null, static_temperature: tools ? 0 : null,
      capabilities: { modes: ['off' as const], preserve_thinking: false, tools, structured_output: !tools } },
  ] };
  vi.spyOn(client, 'chatModels').mockResolvedValue(directory);
  const save = vi.spyOn(client, 'activateChatModel').mockResolvedValue({ ...directory, active_model_ref: 'static' });
  const { host, root, button } = surface();
  const props = { client, openModel: () => {}, openOcrPolicy: () => {}, registerNavigationGuard: () => {}, onSaved: () => {} };
  try {
    await act(async () => root.render(<ChatModelsPage {...props} />));
    expect(button('设为新任务默认').disabled).toBe(false);
    expect(host.textContent?.includes('仅支持文本对话')).toBe(!tools);
    await act(async () => button('设为新任务默认').click());
    expect(save).toHaveBeenCalledExactlyOnceWith('static', 'current');
    await act(async () => root.render(<ChatModelsPage {...props} modelRef="static" />));
    expect(host.textContent).toContain('部署静态参数');
    expect(host.textContent).toContain(tools ? '单次调用预算120 秒' : '单次调用预算未提供');
    expect(host.textContent).toContain(tools ? '采样温度0' : '采样温度未提供');
    expect(host.textContent).toContain(tools ? '工具调用已声明' : '工具调用未启用');
    expect(host.textContent).toContain(tools ? '结构化输出未启用' : '结构化输出已声明');
    expect(host.textContent).not.toContain('修订历史');
  } finally { await act(async () => root.unmount()); }
});
