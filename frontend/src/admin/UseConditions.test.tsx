/** 使用期限在不同浏览器本地时区下按同一上海时间提交。 */
// @vitest-environment jsdom
import { act, type ComponentProps } from 'react';
import { createRoot } from 'react-dom/client';
import { expect, it, vi } from 'vitest';
import { UseTermsForm } from './UseConditions';
import type { SourceUseTerms } from '../api/client';

type SubmitUseTerms = ComponentProps<typeof UseTermsForm>['onSubmit'];

const initial: SourceUseTerms = {
  title: '内部使用', coverage: '测试资料', basis_kind: 'owner_permission',
  evidence_text: '已确认使用依据', rights_holder: null,
  valid_from: '2026-09-27T16:30:12.123456Z', expires_at: '2026-10-01T16:30:12.123456Z'
};

it.each([false, true])('长期使用由明确选择提交，重新编辑保持空期限：初始长期=%s', async perpetual => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host);
  const submit = vi.fn<SubmitUseTerms>().mockResolvedValue(true);
  try {
    await act(async () => root.render(<UseTermsForm initial={{ ...initial, expires_at: perpetual ? null : initial.expires_at }}
      title="使用条件" submitLabel="保存" busy={false} onSubmit={submit} onCancel={vi.fn()} />));
    const choice = host.querySelector<HTMLInputElement>('input[type="checkbox"]')!;
    expect(choice.checked).toBe(perpetual);
    if (!perpetual) await act(async () => choice.click());
    expect(host.querySelectorAll('input[type="datetime-local"]')).toHaveLength(1);
    await act(async () => {
      host.querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
      await vi.dynamicImportSettled();
    });
    await vi.waitFor(() => expect(submit).toHaveBeenCalledWith({ ...initial, expires_at: null }, false));
    await act(async () => choice.click());
    expect(host.querySelectorAll('input[type="datetime-local"]')).toHaveLength(2);
    if (perpetual) expect(host.querySelectorAll<HTMLInputElement>('input[type="datetime-local"]')[1].value).toBe('');
  } finally { await act(async () => root.unmount()); host.remove(); vi.unstubAllGlobals(); }
});

it('UTC、上海和洛杉矶浏览器看到同一上海墙钟且提交同一 UTC 时间', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  try {
    for (const zone of ['UTC', 'Asia/Shanghai', 'America/Los_Angeles']) {
      vi.stubEnv('TZ', zone);
      const host = document.createElement('div');
      document.body.append(host);
      const root = createRoot(host);
      const submit = vi.fn<SubmitUseTerms>().mockResolvedValue(true);
      try {
        await act(async () => root.render(<UseTermsForm initial={initial} title="使用条件" submitLabel="保存空间规则" busy={false}
          onSubmit={submit} onCancel={vi.fn()} />));
        const fields = host.querySelectorAll<HTMLInputElement>('input[type="datetime-local"]');
        expect([...fields].map(field => field.value)).toEqual(['2026-09-28T00:30', '2026-10-02T00:30']);
        for (const [index, value] of ['2026-09-28T01:30', '2026-10-02T01:30'].entries()) {
          await act(async () => {
            Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(fields[index], value);
            fields[index].dispatchEvent(new Event('input', { bubbles: true }));
          });
        }
        await act(async () => {
          host.querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
          await vi.dynamicImportSettled();
        });
        await vi.waitFor(() => expect(submit).toHaveBeenCalledWith(expect.objectContaining({
          valid_from: '2026-09-27T17:30:00.000000Z', expires_at: '2026-10-01T17:30:00.000000Z'
        }), false));
      } finally {
        await act(async () => root.unmount()); host.remove();
      }
    }
  } finally {
    vi.unstubAllEnvs();
    vi.unstubAllGlobals();
  }
});

it('未改变或恢复原值的分钟期限输入保留原有秒和小数秒提交', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host);
  const submit = vi.fn<SubmitUseTerms>().mockResolvedValue(true);
  const dirty = vi.fn();
  try {
    await act(async () => root.render(<UseTermsForm initial={initial} title="使用条件" submitLabel="保存空间规则" busy={false}
      onSubmit={submit} onCancel={vi.fn()} onDirtyChange={dirty} />));
    expect([...host.querySelectorAll<HTMLInputElement>('input[type="datetime-local"]')].map(field => field.value))
      .toEqual(['2026-09-28T00:30', '2026-10-02T00:30']);
    await act(async () => {
      host.querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
      await vi.dynamicImportSettled();
    });
    await vi.waitFor(() => expect(submit).toHaveBeenCalledWith(initial, false));
    expect(submit).toHaveBeenCalledTimes(1);
    for (const field of host.querySelectorAll<HTMLInputElement>('input[type="datetime-local"]')) {
      for (const value of [field.value.replace('00:30', '01:30'), field.value]) await act(async () => {
        Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(field, value);
        field.dispatchEvent(new Event('input', { bubbles: true }));
      });
    }
    expect(dirty).toHaveBeenLastCalledWith(false);
    await act(async () => {
      host.querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
      await vi.dynamicImportSettled();
    });
    expect(submit).toHaveBeenLastCalledWith(initial, false);
    expect(submit).toHaveBeenCalledTimes(2);
  } finally {
    await act(async () => root.unmount()); host.remove(); vi.unstubAllGlobals();
  }
});

it('保存响应尚未返回时重复提交和取消都不会丢失原说明', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host);
  let finish!: (accepted: boolean) => void;
  const submit = vi.fn<SubmitUseTerms>()
    .mockImplementation(() => new Promise(resolve => { finish = resolve; }));
  const cancel = vi.fn();
  const clear = vi.fn().mockResolvedValue(true);
  try {
    await act(async () => root.render(<UseTermsForm initial={initial} title="使用说明" submitLabel="保存空间规则" busy={false}
      onSubmit={submit} onCancel={cancel} onClear={clear} />));
    const send = () => host.querySelector('form')!.dispatchEvent(new Event('submit', {
      bubbles: true, cancelable: true
    }));
    await act(async () => {
      send();
      [...host.querySelectorAll<HTMLButtonElement>('button')].find(button => button.textContent === '停止后续采用此规则')!.click();
      await vi.dynamicImportSettled();
    });
    await vi.waitFor(() => expect(submit).toHaveBeenCalledTimes(1));
    await act(async () => { send(); send(); });
    const buttons = [...host.querySelectorAll<HTMLButtonElement>('.action-row button')];
    expect(buttons).toHaveLength(3);
    expect(buttons.every(button => button.disabled)).toBe(true);
    buttons.find(button => button.textContent === '取消')!.click();
    expect(cancel).not.toHaveBeenCalled();
    expect(clear).not.toHaveBeenCalled();
    expect(submit).toHaveBeenCalledTimes(1);
    await act(async () => finish(false));
    expect(buttons.every(button => !button.disabled)).toBe(true);
    expect(host.querySelector<HTMLInputElement>('input')!.value).toBe(initial.title);
  } finally { await act(async () => root.unmount()); host.remove(); vi.unstubAllGlobals(); }
});
