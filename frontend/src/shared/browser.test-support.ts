/** 为页面测试提供频道广播、模态框开合及原生浮层的展开通知。 */
import { act } from 'react';
import { onTestFinished, vi } from 'vitest';

export async function openTestPopover(panel: Element) {
  // jsdom 未实现 Popover API，业务用例只需接收浏览器的展开通知。
  await act(async () => { panel.dispatchEvent(Object.assign(new Event('toggle'), { newState: 'open' })); });
}

export function mockBroadcastChannels() {
  const channels = new Set<TestChannel>();
  class TestChannel {
    onmessage: ((event: MessageEvent) => void) | null = null;
    constructor(readonly name: string) { channels.add(this); }
    postMessage(data: unknown) {
      for (const channel of channels) {
        if (channel !== this && channel.name === this.name) channel.onmessage?.(new MessageEvent('message', { data }));
      }
    }
    close() { channels.delete(this); }
  }
  vi.stubGlobal('BroadcastChannel', TestChannel);
}

export function mockDialogMethods({ dispatchCloseEvent = false } = {}) {
  const prototype = HTMLDialogElement.prototype;
  const methods = Object.getOwnPropertyDescriptors(prototype);
  Object.defineProperties(prototype, {
    showModal: { configurable: true, value() { this.open = true; } },
    close: { configurable: true, value() {
      this.open = false;
      if (dispatchCloseEvent) this.dispatchEvent(new Event('close'));
    } },
  });
  onTestFinished(() => {
    for (const name of ['showModal', 'close'] as const) {
      if (methods[name]) Object.defineProperty(prototype, name, methods[name]);
      else Reflect.deleteProperty(prototype, name);
    }
  });
}
