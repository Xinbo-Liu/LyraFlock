/** 用共享推理服务的样例核对模型目录分组、检查状态和 OCR 策略状态。 */
// @vitest-environment jsdom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { expect, it, vi } from 'vitest';
import { DeploymentCatalog } from './DeploymentCatalog';

it('共享服务的两种分组均显示各自策略，未纳入策略和停用保持不同状态', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const element = document.createElement('div');
  const root = createRoot(element);
  const openModel = vi.fn();
  try {
    await act(async () => root.render(<DeploymentCatalog openModel={openModel} catalog={{
      configuration_digest: 'sha256:' + '1'.repeat(64),
      services: [{ service_ref: 'shared', node: 'gpu', owner: 'external', role: 'generation',
        capacity_ref: 'gpu-slots', admission: 'runtime', slots: 3, bindings: [
          { binding_ref: 'text', purpose: 'chat', adapter: 'vllm', model_id: 'chat-model', policy_ref: 'chat-policy', credential_reference_assigned: false },
          { binding_ref: 'vision', purpose: 'ocr', adapter: 'vision_chat', model_id: 'vision-model', credential_reference_assigned: true,
            policy_revision: 2, policy_enabled: false },
          { binding_ref: 'vision-unbound', purpose: 'ocr', adapter: 'vision_chat', model_id: 'unbound-model', credential_reference_assigned: true,
            policy_revision: 2, policy_enabled: null },
          { binding_ref: 'vision-unprepared', purpose: 'ocr', adapter: 'vision_chat', model_id: 'unprepared-model', credential_reference_assigned: true,
            policy_revision: null, policy_enabled: null }
        ] }, { service_ref: 'unused', node: 'gpu', owner: 'external', role: 'reranking',
          capacity_ref: 'upstream', admission: 'upstream', slots: null, bindings: [] }]
    }}/>));
    const button = (name: string) => [...element.querySelectorAll('button')].find(b => b.textContent === name)!;
    const select = async (name: string) => {
      const item = [...element.querySelectorAll<HTMLButtonElement>('.catalog-selection button')].find(b => b.firstElementChild?.textContent === name)!;
      await act(async () => item.click());
      expect(item.getAttribute('aria-pressed')).toBe('true');
    };
    expect(element.querySelector('.catalog-panel')?.getAttribute('aria-label')).toBe('主对话与评测');
    expect(element.querySelectorAll('.catalog-binding')).toHaveLength(1);
    expect(element.querySelector('.catalog-binding details')?.hasAttribute('open')).toBe(false);
    await act(async () => element.querySelector<HTMLElement>('.catalog-binding summary')!.click());
    await act(async () => button('查看对话模型').click());
    expect(openModel).toHaveBeenLastCalledWith('chat-policy');
    await select('图像识别');
    expect(element.querySelectorAll('.catalog-binding')).toHaveLength(3);
    expect([...element.querySelectorAll('.catalog-model-caption span:last-child')].map(node => node.textContent))
      .toEqual(['策略停用', '未纳入当前策略', '策略未准备']);
    await act(async () => button('按服务').click());
    expect(element.querySelector('.catalog-panel')?.getAttribute('aria-label')).toBe('shared');
    expect(element.textContent).toContain('并发 3');
    expect(element.textContent).toContain('策略停用');
    expect(element.textContent).toContain('未纳入当前策略');
    expect(element.textContent).toContain('策略未准备');
    expect(element.querySelectorAll('.catalog-binding')).toHaveLength(4);
    await act(async () => element.querySelector<HTMLElement>('.catalog-binding summary')!.click());
    await act(async () => button('查看对话模型').click());
    expect(openModel).toHaveBeenCalledTimes(2);
    await select('unused');
    expect(element.querySelector('.catalog-empty')?.textContent).toContain('尚未绑定模型用途');
    expect(element.querySelector('.catalog-service-detail')?.textContent).toContain('提供方限流');
    await act(async () => button('按用途').click());
    expect(element.querySelector('.catalog-panel')?.getAttribute('aria-label')).toBe('图像识别');
  } finally {
    await act(async () => root.unmount());
    vi.unstubAllGlobals();
  }
});
