/** 账号登录与会话生命周期；账户失效时卸载私有页面并清理消息与任务补答的恢复身份。 */
import { Fragment, useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { BusinessWorkbenchApiClient, BusinessWorkbenchApiError, type SessionView } from '../api/client';
import { clearMessageSubmissionRecovery } from '../chat/messageSubmissionRecovery';
import { clearAccountTaskInputRecoveries } from '../tasks/taskInputRecovery';
import { Icon } from '../shared/Icon';
import orbit from '../shared/orbit.svg';
import scene from '../shared/observatory.svg';
import { roleNames } from './accountRoles';

function isSessionChanged(reason: unknown): boolean {
  return reason instanceof BusinessWorkbenchApiError && reason.code === 'SESSION_CHANGED';
}

function deadline(session: SessionView): number {
  return Math.min(session.idle_expires_at, session.expires_at) * 1000;
}

export function AccountShell({ children }: {
  children: (client: BusinessWorkbenchApiClient, accountControls: ReactNode) => ReactNode;
}) {
  const client = useMemo(() => new BusinessWorkbenchApiClient(), []);
  const [session, setSession] = useState<SessionView | null>(null);
  const [sessionEpoch, setSessionEpoch] = useState(0);
  const [verification, setVerification] = useState<'checking' | 'ready' | 'unavailable'>('checking');
  const [error, setError] = useState('');
  const [accountOpen, setAccountOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [oldPassword, setOldPassword] = useState('');
  const [newPassword, setNewPassword] = useState('');
  const accountDialog = useRef<HTMLDialogElement>(null);
  const accountChannel = useRef<BroadcastChannel | null>(null);
  const mounted = useRef(false);
  const initialSession = useRef<Promise<SessionView> | null>(null);
  // 退出或 401 可先清空客户端账户；已核主体保留到本层完成恢复清理。
  const authenticatedAccount = useRef<string | null>(null);
  const rememberAccount = useCallback(() => {
    const account = client.sessionAccount;
    // 只有保护值时保留原账户，直到收到可核对的身份。
    if (account === null) return;
    const previous = authenticatedAccount.current;
    if (previous && previous !== account) {
      clearMessageSubmissionRecovery(previous);
      clearAccountTaskInputRecoveries(previous);
    }
    authenticatedAccount.current = account;
  }, [client]);
  const acceptSession = useCallback((value: SessionView) => {
    if (!mounted.current || value !== client.sessionIdentity) return;
    rememberAccount();
    setSession(value); setVerification('ready');
  }, [client, rememberAccount]);
  const hideAccountView = useCallback(() => {
    setSession(null); setAccountOpen(false); setPassword(''); setOldPassword(''); setNewPassword('');
  }, []);
  const clearAccountView = useCallback(() => {
    if (!mounted.current) return;
    clearMessageSubmissionRecovery(authenticatedAccount.current);
    clearAccountTaskInputRecoveries(authenticatedAccount.current);
    authenticatedAccount.current = null;
    hideAccountView(); setVerification('ready');
  }, [hideAccountView]);

  const sessionFailure = useCallback((generation: number, renewal = false) => {
    const identity = client.sessionIdentity;
    return (reason: unknown) => {
      if (!mounted.current || generation !== client.sessionGeneration || identity !== client.sessionIdentity || isSessionChanged(reason)) return;
      // 活动上报断网不能延长原期限。截止、身份变更或页面恢复可见时仍须重新核验。
      const unavailable = reason instanceof TypeError || (reason instanceof BusinessWorkbenchApiError && reason.status >= 500);
      if (renewal && unavailable && identity && Date.now() < deadline(identity)) return;
      client.clearSession();
      hideAccountView(); setError(''); setVerification('unavailable');
    };
  }, [client, hideAccountView]);

  useEffect(() => {
    mounted.current = true;
    client.onUnauthorized = clearAccountView;
    let active = true;
    client.onSessionChanged = () => {
      setSessionEpoch(epoch => epoch + 1);
      setError(''); setAccountOpen(false); setPassword(''); setOldPassword(''); setNewPassword('');
      const confirmed = client.sessionIdentity;
      if (confirmed) acceptSession(confirmed);
      else void client.session().then(acceptSession).catch(sessionFailure(client.sessionGeneration));
    };
    initialSession.current ??= client.session();
    const failed = sessionFailure(client.sessionGeneration);
    void initialSession.current.then(value => { if (active) acceptSession(value); })
      .catch(reason => { if (active) failed(reason); });
    return () => { active = false; mounted.current = false;
      client.onUnauthorized = () => {}; client.onSessionChanged = () => {}; };
  }, [client, clearAccountView, sessionFailure, acceptSession]);

  const sessionDeadline = session ? deadline(session) : null;
  useEffect(() => {
    if (sessionDeadline === null) return;
    // 共享会话可由其他窗口续期；同一截止只触发一次核验，不主动延长会话。
    const timer = window.setTimeout(() => {
      const generation = client.sessionGeneration;
      void client.session().then(acceptSession).catch(sessionFailure(generation));
    }, Math.max(0, sessionDeadline-Date.now()));
    return () => window.clearTimeout(timer);
  }, [sessionDeadline, session?.csrf_token, client, acceptSession, sessionFailure]);

  useEffect(() => {
    if (!session) return;
    let lastActivity = Date.now();
    let pending = false;
    const activity = (event: Event) => {
      if (!event.isTrusted || document.hidden || pending || Date.now()-lastActivity < 60_000) return;
      pending = true;
      lastActivity = Date.now();
      void client.activity().then(acceptSession).catch(sessionFailure(client.sessionGeneration, true)).finally(() => { pending = false; });
    };
    // 浏览器切换窗口未必触发可见性变化。仅核对服务端会话，禁止把定时检查记为用户活动。
    let checking = false;
    const verifyVisible = (periodic: boolean) => {
      if (document.hidden || checking || !client.sessionIdentity) return;
      checking = true;
      void client.session().then(acceptSession).catch(sessionFailure(client.sessionGeneration, periodic))
        .finally(() => { checking = false; });
    };
    const visible = () => verifyVisible(false);
    const periodic = window.setInterval(() => verifyVisible(true), 30_000);
    window.addEventListener('focus', visible);
    window.addEventListener('pointerdown', activity);
    window.addEventListener('keydown', activity);
    document.addEventListener('visibilitychange', visible);
    return () => {
      window.clearInterval(periodic);
      window.removeEventListener('focus', visible);
      window.removeEventListener('pointerdown', activity);
      window.removeEventListener('keydown', activity);
      document.removeEventListener('visibilitychange', visible);
    };
  }, [Boolean(session), client, sessionFailure, acceptSession]);

  useEffect(() => {
    let active = true;
    const channel = new BroadcastChannel('lyraflock-workbench-account');
    accountChannel.current = channel;
    // 跨窗消息只提示会话可能失效；当前身份由服务端核验。
    channel.onmessage = () => {
      const generation = client.sessionGeneration;
      void client.session().then(value => {
        if (!active || value !== client.sessionIdentity) return;
        acceptSession(value);
        // 同身份复核通过后重建消费者，恢复因账户广播停止的读取。
        if (generation === client.sessionGeneration) setSessionEpoch(epoch => epoch + 1);
      }).catch(sessionFailure(generation));
    };
    return () => { active = false; channel.close(); accountChannel.current = null; };
  }, [client, acceptSession, sessionFailure]);

  useEffect(() => {
    if (accountOpen) accountDialog.current?.showModal();
    else accountDialog.current?.close();
  }, [accountOpen]);

  function broadcastLogout() {
    if (!mounted.current || client.sessionAccount !== null) return;
    accountChannel.current?.postMessage('session_changed');
    clearAccountView();
  }

  async function logout() {
    const account = authenticatedAccount.current;
    let sessionChanged = false;
    try { await client.logout(); }
    catch (reason) {
      sessionChanged = isSessionChanged(reason);
      throw reason;
    } finally {
      if (!sessionChanged && account !== null && authenticatedAccount.current === account) {
        broadcastLogout();
      }
    }
  }

  async function run(action: () => Promise<void>) {
    setBusy(true); setError('');
    try { await action(); }
    catch (reason) {
      if (isSessionChanged(reason)) return;
      setError(reason instanceof Error ? reason.message : '操作未完成，请重试。');
    } finally { setBusy(false); }
    setPassword(''); setOldPassword(''); setNewPassword('');
  }

  if (verification === 'checking') return <main className="account-panel" role="status">正在核对登录状态…</main>;
  if (verification === 'unavailable') return <main className="account-panel session-retry">
    <h1>暂时无法核验会话</h1>
    <p role="status">请检查连接后重试。</p>
    <button className="control control--primary" onClick={() => {
      setVerification('checking');
      void client.session().then(acceptSession).catch(sessionFailure(client.sessionGeneration));
    }}>重新核验会话</button>
  </main>;
  if (!session) return <main className="login-screen"><section className="account-panel login-card">
    <img className="login-landscape" src={scene} alt="" />
    <div className="login-brand" aria-hidden="true"><img src={orbit} alt="" />LyraFlock</div>
    <h1>登录 LyraFlock</h1>
    <p>使用管理员提供的工作台账号登录。</p>
    <form onSubmit={(event) => { event.preventDefault(); void run(async () => acceptSession(await client.login(username, password))); }}>
      <label>账户名<input className="field-control" autoComplete="username" value={username} onChange={(event) => setUsername(event.target.value)} required maxLength={64} /></label>
      <label>密码<input className="field-control" type="password" autoComplete="current-password" value={password} onChange={(event) => setPassword(event.target.value)} required maxLength={256} /></label>
      {error && <p role="alert">{error}</p>}
      <button className="control control--primary" type="submit" disabled={busy}>{busy ? '正在登录…' : '登录'}</button>
    </form>
  </section></main>;

  const accountControls = <nav className="account-controls" aria-label="账户">
      <button className="profile" aria-label="账户菜单" type="button" popoverTarget="profile-actions" title={session.username}>
        <span className="avatar" aria-hidden="true">{Array.from(session.username)[0]}</span>
        <span className="person"><b>{session.username}</b><small>{roleNames[session.role]}</small></span>
        <Icon name="dots" />
      </button>
      <div popover="auto" id="profile-actions" className="profile-actions">
      <button className="control control--quiet" onClick={event => { event.currentTarget.parentElement?.hidePopover?.(); setError(''); setAccountOpen(true); }}>账户设置</button>
      <button className="control control--quiet" disabled={busy} onClick={() => void run(logout)}>退出</button>
      </div>
    </nav>;

  return <>
    {error && !accountOpen && <p className="account-error" role="alert">{error}</p>}
    <Fragment key={sessionEpoch}>{children(client, accountControls)}</Fragment>
    <dialog className="account-panel account-dialog" ref={accountDialog} aria-labelledby="account-title"
      onClose={() => { setAccountOpen(false); setError(''); setOldPassword(''); setNewPassword(''); }}>
      <h2 id="account-title">账户设置</h2>
      <p>改密或撤销会话后，所有窗口需重新登录。</p>
      <form onSubmit={(event) => { event.preventDefault(); void run(async () => {
        await client.changePassword(oldPassword, newPassword); broadcastLogout();
      }); }}>
        <label>当前密码<input className="field-control" type="password" autoComplete="current-password" value={oldPassword} onChange={(event) => setOldPassword(event.target.value)} required /></label>
        <label><span>新密码 <small>15 至 256 个字符</small></span><input className="field-control" type="password" autoComplete="new-password" minLength={15} maxLength={256} value={newPassword} onChange={(event) => setNewPassword(event.target.value)} required /></label>
        {error && <p role="alert">{error}</p>}
        <button className="control control--primary" disabled={busy}>修改密码</button>
      </form>
      <div className="account-dialog-actions">
        <button className="control control--danger" disabled={busy} onClick={() => void run(async () => { await client.revokeSessions(); broadcastLogout(); })}>撤销全部会话</button>
        <button className="control control--quiet" onClick={() => setAccountOpen(false)}>返回工作台</button>
      </div>
    </dialog>
  </>;
}
