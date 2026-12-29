/** 账号编辑隔离身份与凭据提交，保留分页并阻止重复提交和旧目标的迟到回调。 */
// @vitest-environment jsdom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, expect, it, vi } from 'vitest';
import { BusinessWorkbenchApiClient, type AccountView } from '../api/client';
import { AccountManagement } from './AccountManagement';

afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); });

async function fill(host: HTMLElement, selector: string, value: string) {
  const input = host.querySelector<HTMLInputElement>(selector)!;
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, value);
    input.dispatchEvent(new Event('input', { bubbles: true }));
  });
}

it('切换编辑目标后隔离旧身份保存的迟到结果', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const client = new BusinessWorkbenchApiClient();
  const accounts: AccountView[] = ['first', 'second'].map(ref => ({
    account_ref: ref, username: ref, organization_context_ref: 'org-a', department_ref: 'research',
    role: 'member', enabled: true, authorization_revision: 1
  }));
  vi.spyOn(client, 'accounts').mockResolvedValue({ items: accounts, next_after_ref: null });
  let finish!: (value: AccountView) => void;
  const update = vi.spyOn(client, 'updateAccount').mockReturnValue(new Promise(resolve => { finish = resolve; }));
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host);
  const button = (label: string) => [...host.querySelectorAll('button')].find(value => (value.getAttribute('aria-label') ?? value.textContent) === label)!;
  try {
    await act(async () => root.render(<AccountManagement client={client} />));
    await act(async () => button('管理 first').click());
    await act(async () => host.querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true })));
    expect(update).toHaveBeenCalledWith('first', expect.objectContaining({ expected_authorization_revision: 1 }));
    await act(async () => button('管理 second').click());
    await act(async () => finish(accounts[0]));
    expect(host.querySelector('h2')?.textContent).toBe('管理 second');
    expect(client.accounts).toHaveBeenCalledTimes(1);
  } finally { await act(async () => root.unmount()); host.remove(); vi.restoreAllMocks(); }
});

it('新增表单独立提交，阻止重复请求，关闭释放密码并恢复触发焦点', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const client = new BusinessWorkbenchApiClient();
  vi.spyOn(client, 'accounts').mockResolvedValue({ items: [], next_after_ref: null });
  let finish!: (account: AccountView) => void;
  const create = vi.spyOn(client, 'createAccount').mockReturnValue(new Promise(resolve => { finish = resolve; }));
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  const button = (label: string) => [...host.querySelectorAll('button')].find(value => value.textContent === label)!;
  try {
    await act(async () => root.render(<AccountManagement client={client} />));
    const trigger = button('新增账号');
    await act(async () => trigger.click());
    expect(document.activeElement).toBe(host.querySelector('#account-editor-title'));
    expect(trigger.hidden).toBe(true);
    await fill(host, '[type="password"]', 'discarded-password');
    await act(async () => button('关闭').click());
    expect(trigger.hidden).toBe(false);
    expect(document.activeElement).toBe(trigger); expect(host.querySelector('[type="password"]')).toBeNull();
    await act(async () => trigger.click());
    expect(host.querySelector<HTMLInputElement>('[type="password"]')!.value).toBe('');
    for (const [name, value] of Object.entries({ username: 'new-member', organization: 'org-a', department: 'research' })) {
      await fill(host, `[name="${name}"]`, value);
    }
    await fill(host, '[type="password"]', 'local-test-password');
    const form = host.querySelector('form[aria-label="账号身份"]')!;
    await act(async () => {
      form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
      form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
    });
    expect(create).toHaveBeenCalledTimes(1);
    expect(create).toHaveBeenCalledWith({ username: 'new-member', organization_context_ref: 'org-a', department_ref: 'research', role: 'member', password: 'local-test-password' });
    expect(host.querySelector<HTMLFieldSetElement>('fieldset')!.disabled).toBe(true);
    await act(async () => finish({ account_ref: 'new', ...create.mock.calls[0][0], enabled: true, authorization_revision: 1 }));
    expect(host.querySelector('form')).toBeNull(); expect(host.textContent).toContain('账号已创建。');
    expect(document.activeElement).toBe(host.querySelector('h1'));
  } finally { await act(async () => root.unmount()); host.remove(); }
});

it('身份修改与密码重置分别提交，失败保留草稿，成功刷新当前分页', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const account: AccountView = { account_ref: 'member', username: 'member', organization_context_ref: 'org-a',
    department_ref: 'research', role: 'member', enabled: true, authorization_revision: 3 };
  const client = new BusinessWorkbenchApiClient();
  const read = vi.spyOn(client, 'accounts').mockImplementation(async after => ({ items: after ? [account] : [], next_after_ref: after ? null : 'next' }));
  const update = vi.spyOn(client, 'updateAccount').mockRejectedValue(new Error('保存失败，请核对'));
  let finish!: () => void;
  const reset = vi.spyOn(client, 'resetAccountPassword').mockReturnValue(new Promise(resolve => { finish = resolve; }));
  const host = document.createElement('div'); document.body.append(host); const root = createRoot(host);
  const button = (label: string) => [...host.querySelectorAll('button')].find(value => (value.getAttribute('aria-label') ?? value.textContent) === label)!;
  const submit = (label: string) => host.querySelector(`form[aria-label="${label}"]`)!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
  try {
    await act(async () => root.render(<AccountManagement client={client} />));
    await act(async () => button('下一页').click());
    await act(async () => button('管理 member').click());
    host.querySelector<HTMLDetailsElement>('.account-password-reset')!.open = true;
    await fill(host, '[name="department"]', 'governance');
    await fill(host, '[type="password"]', 'local-reset-password');
    await act(async () => submit('账号身份'));
    expect(update).toHaveBeenCalledWith('member', { organization_context_ref: 'org-a', department_ref: 'governance', role: 'member', enabled: true, expected_authorization_revision: 3 });
    expect(reset).not.toHaveBeenCalled(); expect(host.textContent).toContain('保存失败，请核对');
    expect(host.querySelector<HTMLInputElement>('[name="department"]')!.value).toBe('governance');
    await act(async () => { submit('重置账号密码'); submit('账号身份'); });
    expect(reset).toHaveBeenCalledExactlyOnceWith('member', 'local-reset-password');
    expect(update).toHaveBeenCalledTimes(1);
    await act(async () => finish());
    expect(read.mock.lastCall?.[0]).toBe('next'); expect(host.textContent).toContain('账号密码已重置');
    expect(host.querySelector('form')).toBeNull();
  } finally { await act(async () => root.unmount()); host.remove(); }
});

it('变更记录读取失败后可以原条件重试，时间统一按上海显示', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const client = new BusinessWorkbenchApiClient();
  vi.spyOn(client, 'accounts').mockResolvedValue({ items: [], next_after_ref: null });
  const audit = vi.spyOn(client, 'accountAudit').mockRejectedValueOnce(new Error()).mockResolvedValue([{
    audit_ref: 'event', occurred_at: Date.UTC(2026, 9, 9, 16, 0, 1) * 1000, trace_id: 'trace', actor_ref: null,
    account_ref: 'member', action: 'account_created', previous_revision: 0, revision: 1
  }]);
  const host = document.createElement('div'); const root = createRoot(host);
  try {
    await act(async () => root.render(<AccountManagement client={client} />));
    const details = [...host.querySelectorAll('details')].find(item => item.textContent === '管理变更记录')!;
    await act(async () => { details.open = true; details.dispatchEvent(new Event('toggle')); });
    expect(details.querySelector('[role="alert"]')?.textContent).toContain('读取失败');
    await act(async () => details.querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true })));
    expect(audit).toHaveBeenCalledTimes(2);
    expect(details.querySelector('time')?.textContent).toBe('2026/10/10 00:00:01（上海时间）');
    expect(details.querySelector('.audit-group h3')?.textContent).toContain('2026-10-10 · 上海时间');
    const entry = details.querySelector('li details')!;
    expect(entry.querySelector('summary')?.textContent).toContain('00:00:01');
    expect(entry.querySelector('summary')?.textContent).toContain('创建账号 · member');
    expect(entry.querySelector('summary')?.textContent).not.toContain('trace');
    expect(entry.querySelector('summary')?.textContent).not.toContain('修订');
    expect(entry.querySelector('.audit-detail')?.textContent).toContain('修订');
    expect(entry.querySelector('[aria-label="复制反馈号"]')).not.toBeNull();
    expect(entry.textContent).toContain('反馈号 trace');
    const midnight = Date.UTC(2026, 9, 9, 16);
    audit.mockResolvedValueOnce(['A', 'A', 'B', 'A', 'A'].map((actor, i) => ({
      audit_ref: 'event-' + i, occurred_at: (midnight + (3 - i) * 1000 + 431) * 1000,
      actor_ref: actor, trace_id: 'trace-' + i, account_ref: 'member',
      action: 'identity_changed' as const, previous_revision: 4 - i, revision: 5 - i
    })));
    await act(async () => details.querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true })));
    const groups = [...details.querySelectorAll('.audit-group')];
    expect(groups.map(group => group.querySelectorAll('li').length)).toEqual([2, 1, 1, 1]);
    expect(groups.at(-1)?.querySelector('h3')?.textContent).toContain('2026-10-09');
    expect(groups.at(-1)?.querySelector('summary')?.textContent).toContain('23:59:59');
    expect(groups.at(-1)?.querySelector('summary')?.textContent).not.toContain('.431');
    expect(groups.at(-1)?.querySelector('time')?.textContent).toContain('23:59:59.431');
  } finally { await act(async () => root.unmount()); }
});

it('账号筛选只使用本页已授权的信息，下一页不继承筛选条件', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const client = new BusinessWorkbenchApiClient();
  const member: AccountView = { account_ref: 'u1', username: 'Sam', role: 'member', enabled: true,
    organization_context_ref: 'North', department_ref: 'Design', authorization_revision: 1 };
  const other = { ...member, account_ref: 'u2', username: 'Lin', organization_context_ref: 'East', department_ref: 'Support' };
  const read = vi.spyOn(client, 'accounts').mockImplementation(async after => after
    ? { items: [other], next_after_ref: null }
    : { items: [member, { ...other, account_ref: 'u4', username: 'Ann' }], next_after_ref: 'next' });
  const change = { occurred_at: Date.UTC(2026, 10, 8) * 1000, actor_ref: 'u2',
    action: 'identity_changed' as const, previous_revision: 1, revision: 2 };
  vi.spyOn(client, 'accountAudit').mockResolvedValue(['u1', 'u2', 'u3'].map(account_ref =>
    ({ ...change, account_ref, audit_ref: 'audit-' + account_ref, trace_id: 'trace-' + account_ref })));
  const host = document.createElement('div');
  const root = createRoot(host);
  try {
    await act(async () => root.render(<AccountManagement client={client} />));
    for (const term of [' sam ', 'NORTH', 'Design']) {
      await fill(host, 'input[type=search]', term);
      expect(host.querySelectorAll('tbody tr')).toHaveLength(1);
      expect(host.querySelector('tbody th')?.textContent).toBe('Sam');
    }
    expect(read).toHaveBeenCalledTimes(1);
    await act(async () => host.querySelector<HTMLButtonElement>('.accounts-pagination button')!.click());
    expect(host.querySelector<HTMLInputElement>('input[type=search]')?.value).toBe('');
    expect(host.querySelector('tbody th')?.textContent).toBe('Lin');
    const history = host.querySelector<HTMLDetailsElement>('.accounts-policy')!;
    await act(async () => { history.open = true; history.dispatchEvent(new Event('toggle')); });
    expect([...host.querySelectorAll('.audit-subject > span')].map(name => name.textContent)).toEqual(['Sam', 'Lin', 'u3']);
    expect(host.querySelector('.audit-detail')?.textContent).toContain('目标账号 u1');
    expect(read).toHaveBeenCalledTimes(2);
    const nextClient = new BusinessWorkbenchApiClient();
    vi.spyOn(nextClient, 'accounts').mockResolvedValue({ items: [other], next_after_ref: null });
    vi.spyOn(nextClient, 'accountAudit').mockResolvedValue([
      { ...change, account_ref: 'u1', audit_ref: 'new', trace_id: 'trace-next' }
    ]);
    await act(async () => root.render(<AccountManagement client={nextClient} />));
    expect(host.querySelector('.audit-subject > span')?.textContent).toBe('u1');
  } finally { await act(async () => root.unmount()); }
});
