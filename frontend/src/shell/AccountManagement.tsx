/** 账号管理只维护身份与凭据；正文共享在文件所属空间中处理。 */
import { useEffect, useRef, useState, type FormEvent } from 'react';
import { BusinessWorkbenchApiClient, type AccountAuditEntry, type AccountPage, type AccountView } from '../api/client';

import { roleNames } from './accountRoles';
import './AccountManagement.css';
import { Icon } from '../shared/Icon';
import { CopyTextButton } from '../shared/CopyTextButton';
import { PageLayout, PageSearch } from '../shared/PageLayout';
import { formatProjectClock, formatProjectTime, toProjectDateTimeLocal } from '../shared/projectTime';

export function AccountManagement({ client }: { client: BusinessWorkbenchApiClient }) {
  const [page, setPage] = useState<AccountPage | null>(null);
  // 只在本次授权目录中关联已读账号名，翻页不丢失上一页的审计对象。
  const [names, setNames] = useState<ReadonlyMap<string, string>>(() => new Map());
  const [after, setAfter] = useState<string>();
  const [search, setSearch] = useState('');
  const [revision, setRevision] = useState(0);
  const [auditOpen, setAuditOpen] = useState(false);
  const [selected, setSelected] = useState<AccountView | null>(null);
  const [editing, setEditing] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const heading = useRef<HTMLHeadingElement>(null);
  const editorTrigger = useRef<HTMLButtonElement | null>(null);
  useEffect(() => {
    if (editing || !editorTrigger.current) return;
    (editorTrigger.current.isConnected ? editorTrigger.current : heading.current)?.focus();
    editorTrigger.current = null;
  }, [editing]);
  const term = search.trim().toLocaleLowerCase();
  const matches = page?.items.filter(item => [item.username, item.organization_context_ref, item.department_ref]
    .some(name => name.toLocaleLowerCase().includes(term))) ?? [];
  function changePage(cursor?: string) {
    setAfter(cursor);
    setSearch('');
    heading.current?.focus();
  }
  function edit(account: AccountView | null, trigger: HTMLButtonElement) {
    editorTrigger.current = trigger; setNotice(''); setSelected(account); setEditing(true);
  }
  useEffect(() => { setNames(new Map()); }, [client, revision]);
  useEffect(() => {
    const controller = new AbortController();
    setPage(null); setError('');
    void client.accounts(after, controller.signal).then(value => {
      if (controller.signal.aborted) return;
      setPage(value);
      setNames(previous => {
        const next = new Map(previous);
        for (const account of value.items) next.set(account.account_ref, account.username);
        return next;
      });
    }).catch(reason => {
      if (controller.signal.aborted) return;
      setNames(new Map());
      setError(reason instanceof Error ? reason.message : '账号读取失败');
    });
    return () => controller.abort();
  }, [client, after, revision]);
  return <PageLayout className="account-management" title="账号管理" headingRef={heading}
    help={<><p>组织管理员可以管理和读取本组织的全部资料。平台管理员可以管理和读取所有组织及公共空间的资料。</p>
      <p>调整身份或重置密码后，目标账号需要重新登录。</p></>}
    actions={<button className={editing ? 'control' : 'control control--primary'} hidden={editing && !selected} onClick={event => edit(null, event.currentTarget)}>
      <Icon name="add" />新增账号</button>}>
    <p className="accounts-notice" role="status">{notice}</p>
    {editing && <AccountEditor key={selected?.account_ref ?? 'new'} client={client} selected={selected}
      onClose={() => setEditing(false)}
      onSaved={message => {
        setEditing(false); setNotice(message); setRevision(value => value + 1);
        editorTrigger.current = null; heading.current?.focus();
      }} />}
    {error && <p className="accounts-error" role="alert">{error}</p>}
    {!!page?.items.length && <div className="list-toolbar">
      <PageSearch label="筛选本页账号、组织或部门" value={search} onChange={setSearch} />
      <span className="muted" role="status">本页 {term && `${matches.length} / `}{page.items.length} 个账号</span>
    </div>}
    {page ? matches.length ? <table className="accounts-table" role="table">
      <caption className="visually-hidden">账号列表</caption>
      <thead><tr role="row"><th scope="col">账号</th><th scope="col" className="accounts-owner">归属</th><th scope="col">角色</th><th scope="col" className="accounts-state">状态</th><th scope="col" className="accounts-row-action">操作</th></tr></thead>
      <tbody>{matches.map(account => <tr key={account.account_ref} role="row">
        <th scope="row" role="rowheader">{account.username}</th>
        <td role="cell" className="accounts-owner"><span>{account.organization_context_ref}</span><small>部门：{account.department_ref}</small></td>
        <td role="cell" className="accounts-role">{roleNames[account.role]}</td>
        <td role="cell" className="accounts-state"><span className={`account-status${account.enabled ? '' : ' account-status--disabled'}`}>{account.enabled ? '启用' : '停用'}</span></td>
        <td role="cell" className="accounts-row-action"><button className="control" aria-label={`管理 ${account.username}`}
          onClick={event => edit(account, event.currentTarget)}>管理</button></td>
      </tr>)}</tbody></table> : <p className="accounts-empty">{page.items.length ? '本页没有匹配的账号。' : '当前没有可显示的账号。'}</p>
      : error ? <button className="control" onClick={() => setRevision(value => value + 1)}>重新读取账号</button>
        : <p className="accounts-empty" role="status">正在读取账号…</p>}
    {(after || page?.next_after_ref) && <nav className="accounts-pagination" aria-label="账号分页">
      {after && <button className="control" onClick={() => changePage()}>第一页</button>}
      {page?.next_after_ref && <button className="control" onClick={() => changePage(page.next_after_ref ?? undefined)}>下一页</button>}
    </nav>}
    <details className="accounts-policy" onToggle={event => setAuditOpen(event.currentTarget.open)}>
      <summary className="disclosure-trigger">管理变更记录</summary>
      {auditOpen && <AccountHistory client={client} revision={revision} names={names} />}
    </details>
  </PageLayout>;
}

const auditActions: Record<AccountAuditEntry['action'], string> = {
  account_created: '创建账号', identity_changed: '变更身份或启停', password_changed: '本人改密', password_reset: '重置密码'
};

// 只合并相邻且属于同一天、同一操作者的记录，不重排跨日或交错的审计事件。
function auditGroups(entries: AccountAuditEntry[]) {
  const groups: { day: string; actor: string | null; items: AccountAuditEntry[] }[] = [];
  for (const item of entries) {
    const instant = new Date(item.occurred_at / 1000).toJSON();
    const day = instant ? toProjectDateTimeLocal(instant).slice(0, 10) : '时间未知';
    const last = groups.at(-1);
    if (last && last.day === day && last.actor === item.actor_ref) last.items.push(item);
    else groups.push({ day, actor: item.actor_ref, items: [item] });
  }
  return groups;
}

function AccountHistory({ client, revision, names }: {
  client: BusinessWorkbenchApiClient; revision: number; names: ReadonlyMap<string, string>;
}) {
  const name = (ref: string) => names.get(ref) ?? (ref.length > 16 ? `${ref.slice(0, 8)}…${ref.slice(-4)}` : ref);
  const [query, setQuery] = useState({ trace: '' });
  const [entries, setEntries] = useState<AccountAuditEntry[]>();
  const [error, setError] = useState('');
  useEffect(() => {
    const controller = new AbortController();
    setEntries(undefined);
    setError('');
    void client.accountAudit(query.trace || undefined, controller.signal).then(value => {
      if (!controller.signal.aborted) setEntries(value);
    }).catch(() => { if (!controller.signal.aborted) setError('变更记录读取失败'); });
    return () => controller.abort();
  }, [client, query, revision]);
  return <>
    <form onSubmit={event => { event.preventDefault(); setQuery({ trace: String(new FormData(event.currentTarget).get('trace') ?? '').trim() }); }}>
      <label className="field">反馈号<input name="trace" maxLength={256} className="field-control" /></label>
      <button className="control">查询近七天记录</button>
    </form>
    {error ? <p role="alert">{error}</p> : !entries ? <p role="status">读取中…</p> : !entries.length ?
      <p>近七天无匹配的已提交变更。</p> : auditGroups(entries).map(({ day, actor, items }) =>
      <section className="audit-group" key={items[0].audit_ref}>
        <h3><span>{day} · 上海时间</span><span>操作者 {actor ? name(actor) : '宿主维护'}</span></h3>
        <ul>{items.map(item => {
          const instant = new Date(item.occurred_at / 1000).toJSON();
          const local = formatProjectTime(instant, { precision: instant?.endsWith('.000Z') ? 'second' : 'millisecond' });
          return <li key={item.audit_ref}><details className="account-event">
            <summary>
              <span className="audit-subject"><strong>{auditActions[item.action]}</strong> · <span title={item.account_ref}>{name(item.account_ref)}</span></span>
              <span title={local}>{instant ? formatProjectClock(instant) : local}</span>
            </summary>
            <div className="audit-detail">
              <time dateTime={instant || undefined}>{local}</time>
              <p>修订 {item.previous_revision} → {item.revision}</p>
              <p>目标账号 <code>{item.account_ref}</code></p>
              {actor && <p>操作者 <code>{actor}</code></p>}
              <p>反馈号 <code>{item.trace_id}</code> <CopyTextButton text={item.trace_id} label="复制反馈号" appearance="icon" /></p>
            </div>
          </details></li>;
        })}</ul>
      </section>)}
    {entries?.length === 100 && <p>已显示最新 100 条，可按反馈号筛选。</p>}
  </>;
}

function AccountEditor({ client, selected, onClose, onSaved }: {
  client: BusinessWorkbenchApiClient; selected: AccountView | null; onClose: () => void; onSaved: (message: string) => void;
}) {
  const [username, setUsername] = useState(selected?.username ?? '');
  const [organization, setOrganization] = useState(selected?.organization_context_ref ?? '');
  const [department, setDepartment] = useState(selected?.department_ref ?? '');
  const [role, setRole] = useState<AccountView['role']>(selected?.role ?? 'member');
  const [enabled, setEnabled] = useState(selected?.enabled ?? true);
  const [password, setPassword] = useState('');
  const [resetError, setResetError] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const active = useRef(true);
  // 身份与改密共用在途锁，防止渲染禁用按钮之前的连续提交；切换账号仍由组件身份隔离回调。
  const pending = useRef(false);
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => {
    active.current = true;
    heading.current?.focus();
    return () => { active.current = false; };
  }, []);
  async function save(event: FormEvent) {
    event.preventDefault();
    if (pending.current) return;
    pending.current = true; setBusy(true); setError(''); setResetError('');
    try {
      if (selected) await client.updateAccount(selected.account_ref, {
        organization_context_ref: organization, department_ref: department, role, enabled,
        expected_authorization_revision: selected.authorization_revision
      });
      else await client.createAccount({ username, password, organization_context_ref: organization, department_ref: department, role });
      if (active.current) { setPassword(''); onSaved(selected ? '账号身份已更新。' : '账号已创建。'); }
    } catch (reason) { if (active.current) setError(reason instanceof Error ? reason.message : '账号保存失败'); }
    finally { pending.current = false; if (active.current) setBusy(false); }
  }
  async function reset(event: FormEvent) {
    event.preventDefault();
    if (!selected || pending.current) return;
    pending.current = true; setBusy(true); setError(''); setResetError('');
    try {
      await client.resetAccountPassword(selected.account_ref, password);
      if (active.current) { setPassword(''); onSaved('账号密码已重置，目标账号需要重新登录。'); }
    } catch (reason) { if (active.current) setResetError(reason instanceof Error ? reason.message : '密码重置失败'); }
    finally { pending.current = false; if (active.current) setBusy(false); }
  }
  return <section className="account-editor" aria-labelledby="account-editor-title">
    <header className="accounts-heading">
      <h2 id="account-editor-title" ref={heading} tabIndex={-1}>{selected ? `管理 ${selected.username}` : '新增账号'}</h2>
      <button className="control control--quiet" disabled={busy} onClick={onClose}>关闭</button>
    </header>
    {selected && <p className="accounts-hint">保存身份调整后，该账号需要重新登录。</p>}
    <form onSubmit={save} aria-label="账号身份">
      <fieldset className="account-fields" disabled={busy}><legend className="visually-hidden">身份信息</legend>
      {!selected && <label className="account-field">账号名<input className="field-control" name="username" required maxLength={64} autoComplete="off" value={username} onChange={event => setUsername(event.target.value)} /></label>}
      <label className="account-field">角色<select className="field-control" name="role" value={role} onChange={event => setRole(event.target.value as AccountView['role'])}>
        {Object.entries(roleNames).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
      </select></label>
      {selected && <label className="account-toggle"><input type="checkbox" checked={enabled} onChange={event => setEnabled(event.target.checked)} />启用账号</label>}
      <label className="account-field">组织引用<input className="field-control" name="organization" required maxLength={128} value={organization} onChange={event => setOrganization(event.target.value)} /></label>
      <label className="account-field">部门引用<input className="field-control" name="department" required maxLength={128} value={department} onChange={event => setDepartment(event.target.value)} /></label>
      {!selected && <label className="account-field"><span>初始密码 <small>15 至 256 个字符</small></span><input className="field-control" type="password" required minLength={15} maxLength={256} autoComplete="new-password"
        value={password} onChange={event => setPassword(event.target.value)} /></label>}
      {error && <p className="accounts-error" role="alert">{error}</p>}
      <div className="account-form-actions"><button className="control control--primary" disabled={busy}>{busy ? '正在提交…' : selected ? '保存身份' : '创建账号'}</button></div>
      </fieldset>
    </form>
    {selected && <details className="account-password-reset"><summary className="disclosure-trigger">重置密码</summary>
      <form onSubmit={reset} aria-label="重置账号密码">
        <fieldset disabled={busy}><legend className="visually-hidden">密码重置</legend>
        <label className="account-field"><span>新密码 <small>15 至 256 个字符</small></span><input className="field-control" type="password" required minLength={15} maxLength={256} autoComplete="new-password"
          aria-describedby="account-reset-hint" value={password} onChange={event => setPassword(event.target.value)} /></label>
        <p className="accounts-hint" id="account-reset-hint">重置后，该账号需要重新登录。</p>
        </fieldset>
        {resetError && <p className="accounts-error" role="alert">{resetError}</p>}
        <div className="account-form-actions"><button className="control control--danger" disabled={busy}>重置密码</button></div>
      </form>
    </details>}
  </section>;
}
