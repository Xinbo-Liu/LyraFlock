/** 管理员保存冲突保留草稿，成功后使用服务端修订；历史恢复显式比较当前修订。 */
// @vitest-environment jsdom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { mockDialogMethods } from '../shared/browser.test-support';
import { BusinessWorkbenchApiClient, BusinessWorkbenchApiError, type ModelConfigurationRevision } from '../api/client';
import { ModelConfigurationPage } from './ModelConfigurationPage';
import { ChatModelsPage } from './ChatModelsPage';

const model = { model_ref: 'qwen', name: 'Qwen', provider_ref: 'vllm_chat_http_v1', managed: true,
  capabilities: { modes: ['off' as const, 'medium' as const], tools: true, structured_output: true, preserve_thinking: false } };
const initial: ModelConfigurationRevision = {
  model_ref: model.model_ref, revision: 1, created_at: '2026-11-07T00:00:00Z', modified_by: 'installation',
  configuration: { default_mode: 'medium', profiles: [
    { enabled: true, generation: { mode: 'medium', max_output_tokens: 24576, timeout_seconds: 300, temperature: 1, top_p: 0.95, presence_penalty: 0,
      top_k: 20, min_p: 0, repetition_penalty: 1, frequency_penalty: 0, seed: 0, preserve_thinking: true } },
    { enabled: true, generation: { mode: 'low', max_output_tokens: 16384, timeout_seconds: 240, temperature: 1, top_p: 0.95, presence_penalty: 0,
      top_k: 20, min_p: 0, repetition_penalty: 1, frequency_penalty: 0, seed: 0, preserve_thinking: true } }
  ] }
};
beforeEach(() => { vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true); });
afterEach(() => {
  vi.restoreAllMocks(); vi.unstubAllGlobals(); document.body.replaceChildren();
});

function configurationForm(host: HTMLElement) {
  return {
    click: (label: string) => act(async () => {
      const button = [...host.querySelectorAll('button')].find(item => item.textContent === label);
      expect(button).toBeDefined();
      button!.click();
    }),
    selectMode: (mode: string) => act(async () => {
      const select = host.querySelector('select')!;
      select.value = mode;
      select.dispatchEvent(new Event('change', { bubbles: true }));
    }),
    submit: () => act(async () => host.querySelector('form')!.requestSubmit()),
  };
}

it('历史关闭期间重读并保存新修订后补齐中间记录，连续保存复用完整历史', async () => {
  const client = new BusinessWorkbenchApiClient();
  const revisions = [1, 2, 3, 4].map(revision => ({ ...initial, revision }));
  revisions[3] = { ...revisions[3], configuration: { ...initial.configuration, default_mode: 'low' } };
  vi.spyOn(client, 'modelConfiguration').mockResolvedValueOnce(revisions[0]).mockResolvedValue(revisions[2]);
  const historyRead = vi.spyOn(client, 'modelConfigurationHistory')
    .mockResolvedValueOnce([revisions[0]]).mockResolvedValue([revisions[3], revisions[2], revisions[1], revisions[0]]);
  vi.spyOn(client, 'updateModelConfiguration').mockImplementation(async (_modelRef, configuration, revision) => ({
    ...initial, revision: revision + 1, configuration,
  }));
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host);
  const guard = vi.fn();
  const { click, selectMode, submit } = configurationForm(host);
  const saveMode = async (mode: string) => { await selectMode(mode); await submit(); };
  const historyLabels = () => [...host.querySelectorAll('.model-revision-list strong')].map(item => item.textContent);
  try {
    await act(async () => root.render(<ModelConfigurationPage model={model} onBack={() => {}} client={client} onSaved={() => {}} registerNavigationGuard={guard} />));
    await click('修订历史'); await click('返回参数'); await click('重新读取配置');
    expect(host.textContent).toContain('当前修订 3');
    await saveMode('low');
    expect(historyRead).toHaveBeenCalledTimes(1);
    await click('修订历史');
    expect(historyRead).toHaveBeenCalledTimes(2);
    expect(historyLabels()).toEqual(['修订 4', '修订 3', '修订 2', '修订 1']);
    expect(host.querySelector('form')!.hidden).toBe(true);
    expect(host.textContent).toContain('与当前不同：默认档位为中等');
    await click('返回参数');
    expect(host.querySelector('form')!.hidden).toBe(false);
    await selectMode('medium');
    await click('修订历史');
    expect(host.textContent).toContain('草稿已保留');
    expect([...host.querySelectorAll<HTMLButtonElement>('.model-revision-list button')].every(button => button.disabled)).toBe(true);
    await click('返回参数');
    expect(host.querySelector('select')!.value).toBe('medium');
    await submit();
    await click('修订历史');
    expect(historyRead).toHaveBeenCalledTimes(2);
    expect(historyLabels()).toEqual(['修订 5', '修订 4', '修订 3', '修订 2', '修订 1']);
    expect(host.textContent).toContain('与当前参数一致');
  } finally { await act(async () => root.unmount()); }
});

it('保存冲突保留输入，重读当前修订后保存；历史恢复使用新修订', async () => {
  mockDialogMethods({ dispatchCloseEvent: true });
  const client = new BusinessWorkbenchApiClient();
  const latest = { ...initial, revision: 2 };
  vi.spyOn(client, 'modelConfiguration').mockResolvedValueOnce(initial).mockResolvedValue(latest);
  const changed = { ...initial.configuration, default_mode: 'low' as const };
  const historyRead = vi.spyOn(client, 'modelConfigurationHistory')
    .mockResolvedValue([{ ...initial, revision: 3, configuration: changed }, latest, initial]);
  const save = vi.spyOn(client, 'updateModelConfiguration')
    .mockRejectedValueOnce(new BusinessWorkbenchApiError('配置已更新，请重新读取', 'MODEL_CONFIGURATION_CONFLICT', '', 409))
    .mockResolvedValue({ ...initial, revision: 3, configuration: changed });
  const restore = vi.spyOn(client, 'restoreModelConfiguration').mockRejectedValueOnce(new Error('本次恢复未完成'))
    .mockResolvedValue({ ...initial, revision: 4 });
  const onSaved = vi.fn(), guard = vi.fn();
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host);
  const { click, selectMode, submit } = configurationForm(host);
  try {
    await act(async () => root.render(<ModelConfigurationPage model={model} onBack={() => {}} client={client} onSaved={onSaved} registerNavigationGuard={guard} />));
    await selectMode('low');
    await submit();
    expect(save).toHaveBeenLastCalledWith(model.model_ref, changed, 1);
    expect(host.querySelector('select')!.value).toBe('low');
    expect(host.querySelector('[role=alert]')?.textContent).toContain('配置已更新');
    expect(save).toHaveBeenCalledTimes(1);
    expect(onSaved).not.toHaveBeenCalled();
    await click('撤销未保存修改'); await click('重新读取配置');
    expect(host.textContent).toContain('当前修订 2');
    expect(host.querySelector('select')!.value).toBe('medium');
    await selectMode('low');
    await submit();
    expect(save).toHaveBeenLastCalledWith(model.model_ref, changed, 2);
    expect(save).toHaveBeenCalledTimes(2);
    expect(onSaved).toHaveBeenCalledTimes(1);
    expect(historyRead).not.toHaveBeenCalled();
    await click('修订历史');
    expect(historyRead).toHaveBeenCalledTimes(1);
    const historical = [...host.querySelectorAll<HTMLButtonElement>('button')]
      .find(item => item.textContent === '查看并恢复' && !item.disabled)!;
    await act(async () => historical.click());
    const dialog = host.querySelector('dialog')!;
    expect(dialog.open).toBe(true); expect(dialog.textContent).toContain('24576');
    await click('恢复为新修订');
    expect(dialog.querySelector('[role=alert]')?.textContent).toBe('本次恢复未完成');
    await act(async () => dialog.dispatchEvent(new Event('cancel', { cancelable: true })));
    expect(dialog.open).toBe(false); expect(document.activeElement).toBe(historical);
    await act(async () => historical.click());
    await click('恢复为新修订');
    expect(restore).toHaveBeenCalledWith(model.model_ref, 2, 3);
    expect(host.querySelector('select')!.value).toBe('medium');
    expect(host.textContent).toContain('当前修订 4');
    expect(onSaved).toHaveBeenCalledTimes(2);
    expect(host.querySelector('[role="status"]')?.textContent).toContain('历史参数已保存为此模型的新修订');
    await click('返回参数');
    save.mockRejectedValueOnce(new BusinessWorkbenchApiError('配置权限已撤销', 'FORBIDDEN', '', 403));
    await selectMode('low');
    expect(host.querySelector('[role="status"]')).toBeNull();
    await submit();
    expect(host.querySelector('form')).toBeNull();
    expect(host.querySelector('.model-configuration-history')).toBeNull();
    expect(host.querySelector('dialog')?.open).toBe(false);
    expect(host.querySelector('[role="alert"]')?.textContent).toBe('配置权限已撤销');
    expect(onSaved).toHaveBeenCalledTimes(2);
  } finally { await act(async () => root.unmount()); }
});

it.each([403, 503])('历史读取返回 %s 时，保存回执遵守当前配置读取的授权结果', async status => {
  const client = new BusinessWorkbenchApiClient();
  const saved = { ...initial, revision: 2, configuration: { ...initial.configuration, default_mode: 'low' as const } };
  vi.spyOn(client, 'modelConfiguration').mockResolvedValueOnce(initial).mockResolvedValue(saved);
  let rejectHistory!: (reason: unknown) => void;
  const historyRead = vi.spyOn(client, 'modelConfigurationHistory').mockImplementationOnce(() => new Promise((_resolve, reject) => {
    rejectHistory = reject;
  })).mockResolvedValue([saved, initial]);
  let resolveSave!: (value: ModelConfigurationRevision) => void;
  let rejectSave!: (reason: unknown) => void;
  vi.spyOn(client, 'updateModelConfiguration').mockImplementation(() => new Promise((resolve, reject) => {
    resolveSave = resolve; rejectSave = reject;
  }));
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host), onSaved = vi.fn();
  const { click, selectMode, submit } = configurationForm(host);
  const denied = status === 403;
  const message = denied ? '配置权限已撤销' : '历史暂不可用';
  try {
    await act(async () => root.render(<ModelConfigurationPage model={model} onBack={() => {}} client={client}
      onSaved={onSaved} registerNavigationGuard={() => {}} />));
    await selectMode('low'); await submit(); await click('修订历史');
    await act(async () => rejectHistory(new BusinessWorkbenchApiError(message, denied ? 'FORBIDDEN' : 'UNAVAILABLE', '', status)));
    expect(host.querySelector('form') === null).toBe(denied);
    if (!denied) {
      expect(host.querySelector('#model-revisions [role=alert]')?.textContent).toBe(message);
      let resolveHistory!: (items: ModelConfigurationRevision[]) => void;
      historyRead.mockImplementationOnce(() => new Promise(resolve => { resolveHistory = resolve; }));
      await click('返回参数'); await click('修订历史');
      expect(host.textContent).not.toContain(message);
      await act(async () => rejectSave(new Error('保存暂未完成')));
      await act(async () => resolveHistory([initial]));
      expect(host.querySelector('[role=alert]')?.textContent).toBe('保存暂未完成');
      expect(host.querySelector('#model-revisions [role=alert]')).toBeNull();
      await click('返回参数');
      expect(host.querySelector('select')!.value).toBe('low');
      await submit();
    }
    await act(async () => resolveSave(saved));
    expect(host.querySelector('form') === null).toBe(denied);
    expect(onSaved).toHaveBeenCalledTimes(denied ? 0 : 1);
    if (denied) {
      expect(host.querySelector('[role=alert]')?.textContent).toBe(message);
      await click('重新读取配置');
      expect(host.querySelector('select')!.value).toBe('low');
      await selectMode('medium'); await submit();
      await act(async () => resolveSave({ ...initial, revision: 3 }));
      expect(onSaved).toHaveBeenCalledOnce();
      expect(host.textContent).toContain('当前修订 3');
    } else {
      expect(host.textContent).toContain('当前修订 2');
    }
  } finally { await act(async () => root.unmount()); }
});

it('旧历史请求的权限拒绝不取消显式重读的配置', async () => {
  const client = new BusinessWorkbenchApiClient();
  const latest = { ...initial, revision: 2 };
  let resolveRead!: (value: ModelConfigurationRevision) => void;
  const read = vi.spyOn(client, 'modelConfiguration').mockResolvedValueOnce(initial)
    .mockImplementationOnce(() => new Promise(resolve => { resolveRead = resolve; }));
  let rejectHistory!: (reason: unknown) => void;
  vi.spyOn(client, 'modelConfigurationHistory').mockImplementationOnce(() => new Promise((_resolve, reject) => {
    rejectHistory = reject;
  })).mockResolvedValue([latest, initial]);
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host);
  const { click } = configurationForm(host);
  try {
    await act(async () => root.render(<ModelConfigurationPage model={model} onBack={() => {}} client={client}
      onSaved={() => {}} registerNavigationGuard={() => {}} />));
    await click('修订历史'); await click('重新读取配置');
    const currentSignal = read.mock.lastCall![1]!;
    await act(async () => rejectHistory(new BusinessWorkbenchApiError('旧历史权限已撤销', 'FORBIDDEN', '', 403)));
    expect(currentSignal.aborted).toBe(false);
    expect(host.querySelector('[role=alert]')).toBeNull();
    await act(async () => resolveRead(latest));
    expect(host.textContent).toContain('当前修订 2');
    expect([...host.querySelectorAll('.model-revision-list strong')].map(item => item.textContent)).toEqual(['修订 2', '修订 1']);
  } finally { await act(async () => root.unmount()); }
});

it('首屏仅请求全部模型摘要，打开非默认模型与切换分别进行', async () => {
  const client = new BusinessWorkbenchApiClient();
  const directory = { models: [{ ...model, model_ref: 'b', name: '模型 B' }, model], active_model_ref: 'b' };
  vi.spyOn(client, 'chatModels').mockResolvedValueOnce(directory).mockResolvedValue({ ...directory, active_model_ref: 'qwen' });
  const read = vi.spyOn(client, 'modelConfiguration').mockResolvedValue(initial);
  const activate = vi.spyOn(client, 'activateChatModel').mockResolvedValue({ ...directory, active_model_ref: 'qwen' });
  const check = vi.spyOn(client, 'checkChatModel').mockResolvedValue({
    result: 'verified', checked_at: '2026-12-01T11:03:22Z',
  });
  const openModel = vi.fn();
  const host = document.createElement('div');
  document.body.append(host);
  const root = createRoot(host);
  const render = (modelRef?: string) => act(async () => root.render(<ChatModelsPage client={client} modelRef={modelRef}
    openModel={openModel} openOcrPolicy={() => {}} registerNavigationGuard={() => {}} onSaved={() => {}} />));
  try {
    await render();
    const card = host.querySelectorAll('.chat-model-card')[1];
    expect(card.querySelector('h2')?.textContent).toBe('Qwen');
    expect(read).not.toHaveBeenCalled();
    expect(check).not.toHaveBeenCalled();
    await act(async () => card.querySelector<HTMLDetailsElement>('details')!.querySelector('summary')!.click());
    expect(check).not.toHaveBeenCalled();
    await act(async () => card.querySelector<HTMLButtonElement>('details button')!.click());
    expect(check).toHaveBeenCalledWith('qwen', expect.any(AbortSignal));
    expect(card.textContent).toContain('收到完整文本回复');
    expect(openModel).not.toHaveBeenCalled();
    await act(async () => card.querySelector<HTMLButtonElement>('.chat-model-actions button')!.click());
    expect(openModel).toHaveBeenCalledWith('qwen');
    await render('qwen');
    expect(read).toHaveBeenCalledWith('qwen', expect.any(AbortSignal));
    expect(activate).not.toHaveBeenCalled();
    expect(host.querySelector('h1')?.textContent).toBe('Qwen');
    expect(host.querySelector('.page-heading button')?.textContent).toBe('返回模型目录');
    await render();
    await act(async () => host.querySelectorAll('.chat-model-card')[1].querySelectorAll<HTMLButtonElement>('.chat-model-actions button')[1].click());
    expect(activate).toHaveBeenCalledWith('qwen', 'b');
    expect(host.querySelector('.is-active h2')?.textContent).toBe('Qwen');
  } finally { await act(async () => root.unmount()); }
});

it('模型能力按登记展示，普通模板没有续推开关', async () => {
  const client = new BusinessWorkbenchApiClient();
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host);
  vi.spyOn(client, 'modelConfiguration').mockResolvedValue({ ...initial, configuration: {
    default_mode: 'off', profiles: [{ enabled: true,
      generation: { ...initial.configuration.profiles[0].generation, mode: 'off', preserve_thinking: false } }],
  } });
  try {
    await act(async () => root.render(<ModelConfigurationPage model={{ ...model, context_length: 8192,
      capabilities: { modes: ['off'], preserve_thinking: false, tools: false, structured_output: true } }}
      onBack={() => {}} client={client} onSaved={() => {}} registerNavigationGuard={vi.fn()} />));
    expect(host.textContent).toContain('上下文窗口8,192 Token');
    expect(host.textContent).toContain('工具调用未启用');
    expect(host.textContent).toContain('结构化输出可用');
    expect(host.textContent).not.toContain('保留内部续推材料');
  } finally { await act(async () => root.unmount()); }
});
