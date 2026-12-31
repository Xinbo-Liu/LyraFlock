/** 只为已核权的活动资料版本按需读取口径。草稿和操作回执不跨账号、空间或版本复用。 */
import { useEffect, useRef, useState } from 'react';
import { BusinessWorkbenchApiError, newOperationRef, type ActiveSourcesView, type CatalogItem,
  type DefinitionCommand, type DefinitionView } from '../api/client';
import type { KnowledgeClient } from '../api/knowledgeClient';
import { DefinitionEditor, DefinitionFacts } from './DefinitionEditor';
import { failure, time } from './knowledgeViews';
import { useKnowledgeRequests } from './useKnowledgeRequests';

type Entry = DefinitionView['entries'][number];
type Change = Omit<DefinitionCommand, 'operation_ref' | 'expected_revision'>;
type Decision = Exclude<Change['action'], 'submit' | 'revise'>;
const actionNames = { enable: '开启空间试点', disable: '关闭空间试点', submit: '提交候选', revise: '修订',
  publish: '发布', reject: '拒绝', withdraw: '撤销' };
const receipts = { enable: '空间试点已开启。', disable: '空间试点已关闭。', submit: '候选已提交，等待审核。',
  revise: '修订已提交，等待审核。', publish: '口径已发布。', reject: '候选已拒绝。', withdraw: '口径已撤销。' };
const states = { pending: '待审核', published: '已发布', rejected: '已拒绝', withdrawn: '已撤销' };

type Props = {
  client: KnowledgeClient; space: CatalogItem<'space'>; source: CatalogItem<'source'>;
  active: ActiveSourcesView; versions: CatalogItem<'source_versions'>[]; disabled: boolean;
};

export function KnowledgeDefinitions({ client, space, source, active, versions, disabled }: Props) {
  const [selection, setSelection] = useState('');
  const session = client.sessionIdentity;
  if (!session?.capabilities.includes('view') || !space.active_knowledge_version_ref || space.pending_access_revision
    || space.space_ref !== active.space_ref || space.active_knowledge_version_ref !== active.active_knowledge_version_ref
    || source.state !== 'readable' || !source.content_visible) return null;
  const available = active.sources.filter(item => item.source_ref === source.source_ref && item.rights_valid
    && (item.source_version_ref !== source.current_source_version_ref ||
      source.rights_state === 'confirmed' && source.content_retention_state === 'retained'));
  if (!available.length) return null;
  const version = available.find(item => item.source_version_ref === selection)
    ?? available.find(item => item.source_version_ref === source.current_source_version_ref) ?? available[0];
  const versionRef = version.source_version_ref;
  const platform = session.role === 'platform_admin';
  const admin = platform || (session.role === 'organization_admin' && space.audience_kind === 'organization_private'
    && space.organization_context_ref === session.organization_context_ref);
  const scope = JSON.stringify([client.sessionGeneration, session.account_ref, session.authorization_revision, session.role,
    admin, space.space_ref, space.access_revision, space.active_knowledge_version_ref, source.source_ref, versionRef]);
  const label = (ref: string) => {
    const current = ref === source.current_source_version_ref;
    const name = current ? source.version_label : versions.find(item => item.source_version_ref === ref)?.version_label;
    return `${current ? '当前版' : '活动旧版'} ${name ?? ''} · ${ref.slice(-8)}`;
  };
  return <section className="management-card knowledge-definitions" aria-label="业务口径">
    <div className="section-title"><h2>业务口径</h2>
      {available.length === 1 ? <span>{label(versionRef)}</span> :
        <label>适用版本<select value={versionRef} onChange={event => setSelection(event.target.value)}>
          {available.map(item => <option key={item.source_version_ref} value={item.source_version_ref}>
            {label(item.source_version_ref)}</option>)}
        </select></label>}
    </div>
    <p>口径只适用于所选资料版本，切换新版时不会自动沿用。</p>
    <DefinitionPanel key={scope} client={client} spaceRef={space.space_ref} sourceRef={source.source_ref} versionRef={versionRef}
      disabled={disabled} admin={admin} platform={platform} canActivate={session.capabilities.includes('activate')} />
  </section>;
}

function DefinitionPanel({ client, spaceRef, sourceRef, versionRef, disabled, admin, platform, canActivate }: {
  client: KnowledgeClient; spaceRef: string; sourceRef: string; versionRef: string; disabled: boolean;
  admin: boolean; platform: boolean; canActivate: boolean;
}) {
  const requests = useKnowledgeRequests(client, [spaceRef, sourceRef, versionRef].join(':'));
  const [view, setView] = useState<DefinitionView>();
  const [editor, setEditor] = useState<{ origin: Entry['origin']; entry?: Entry }>();
  const [decision, setDecision] = useState<{ action: Decision; entry?: Entry }>();
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [busy, setBusy] = useState(false);
  const sending = useRef(false);
  const [retry, setRetry] = useState<DefinitionCommand>();
  const clear = () => {
    requests.cancel(); setView(undefined); setEditor(undefined); setDecision(undefined);
    setError(''); setNotice(''); setRetry(undefined); setBusy(false); sending.current = false;
  };
  useEffect(() => {
    const channel = new BroadcastChannel('lyraflock-workbench-data');
    channel.onmessage = clear;
    const hide = () => { if (document.hidden) clear(); };
    document.addEventListener('visibilitychange', hide);
    return () => { channel.close(); document.removeEventListener('visibilitychange', hide); };
  }, [requests]);

  async function load(command?: DefinitionCommand) {
    if (sending.current || document.hidden || (command && disabled)) return;
    const request = requests.begin('definitions');
    if (!request.current()) return;
    sending.current = true; setBusy(true); setError(''); setNotice('');
    try {
      const result = command
        ? await client.changeKnowledgeDefinition(spaceRef, sourceRef, versionRef, command, request.signal)
        : await client.knowledgeDefinitions(spaceRef, sourceRef, versionRef, request.signal);
      if (!request.current()) return;
      setView(result); setEditor(undefined); setDecision(undefined); setRetry(undefined);
      if (command) setNotice(receipts[command.action]);
    } catch (reason) {
      if (!request.current()) return;
      if (reason instanceof BusinessWorkbenchApiError && ([401, 403, 404].includes(reason.status)
        || reason.code === 'knowledge_version_changed')) {
        clear(); setError('资料版本或访问权限已变化，请刷新文件库后重新选择。');
      } else if (command && (!(reason instanceof BusinessWorkbenchApiError) || reason.status >= 500 || !reason.status)) {
        setRetry(command); setError('提交结果尚未确认。请重新读取，或重传同一次操作。');
      } else {
        setRetry(undefined); setDecision(undefined);
        if (!command) setView(undefined);
        setError(failure(reason));
      }
    } finally {
      if (request.current()) { sending.current = false; setBusy(false); }
    }
  }
  function submit(change: Change) {
    if (view) void load({ ...change, expected_revision: view.revision, operation_ref: newOperationRef() });
  }
  const locked = disabled || busy || Boolean(retry);
  const entries = view?.entries.filter(entry => admin || entry.mine || entry.state === 'published') ?? [];
  return <>
    <div className="action-row">
      <button className="control" disabled={busy || Boolean(editor && !retry && !error)}
        onClick={() => void load()}>{view ? '重新读取口径' : '查看业务口径'}</button>
      {retry && <button className="control" disabled={busy || disabled} onClick={() => void load(retry)}>重传原操作</button>}
      {view && <button className="control control--quiet" disabled={busy} onClick={clear}>收起口径</button>}
      {busy && <span role="status">{retry || view && (editor || decision) ? '正在提交…' : '正在读取…'}</span>}
      {!editor && !decision && notice && <span role="status">{notice}</span>}
    </div>
    {error && <p role="alert">{error}</p>}
    {view && <fieldset disabled={locked} className="definition-content">
      <legend>本空间试点{view.enabled ? '已开启' : '已关闭'} · 修订 {view.revision}</legend>
      {!view.enabled && <p>可以整理和审核口径。试点开启后，问答才会使用已发布的口径。</p>}
      {editor ? <DefinitionEditor {...editor} onClose={() => { setEditor(undefined); setError(''); }}
        onSubmit={definition => submit(editor.entry ? { action: 'revise', entry_id: editor.entry.entry_id, definition }
          : { action: 'submit', origin: editor.origin, definition })} />
        : decision ? <div className="definition-editor">
          <h3>确认{actionNames[decision.action]}{decision.entry && `「${decision.entry.definition.term}」`}</h3>
          {decision.entry ? <DefinitionFacts rule={decision.entry.definition} />
            : <p>该开关影响整个知识空间。关闭后，问答停止使用已发布的业务口径，历史记录仍保留。</p>}
          {decision.action === 'withdraw' && <p>撤销后该条口径不能继续使用或修订。</p>}
          <div className="action-row">
            <button className="control control--primary" onClick={() => submit({ action: decision.action,
              ...(decision.entry && { entry_id: decision.entry.entry_id }) })}>确认{actionNames[decision.action]}</button>
            <button className="control" onClick={() => setDecision(undefined)}>取消</button>
          </div>
        </div> : <>
          <div className="action-row">
            <button className="control control--primary" onClick={() => setEditor({ origin: 'user' })}>手动填写口径</button>
            <button className="control" onClick={() => setEditor({ origin: 'agent' })}>录入智能体建议</button>
            {platform && canActivate && <button className="control" onClick={() => setDecision({ action: view.enabled ? 'disable' : 'enable' })}>
              {view.enabled ? actionNames.disable : actionNames.enable}</button>}
          </div>
          {!entries.length && <p role="status">此版本还没有可见的业务口径。</p>}
          {entries.map(entry => {
            const editable = entry.state !== 'withdrawn' && (admin || entry.mine && entry.state !== 'published');
            return <article className="detail-row" key={entry.entry_id}>
              <h3>口径 {entry.entry_id} · {states[entry.state]} · {entry.origin === 'agent' ? '智能体建议' : '人工填写'}
                {entry.mine && ' · 我提交的'}</h3>
              <DefinitionFacts rule={entry.definition} />
              {editable && <div className="action-row">
                {admin && canActivate && entry.state === 'pending' && <>
                  <button className="control" onClick={() => setDecision({ action: 'publish', entry })}>发布</button>
                  <button className="control" onClick={() => setDecision({ action: 'reject', entry })}>拒绝</button>
                </>}
                <button className="control" onClick={() => setEditor({ origin: entry.origin, entry })}>修订</button>
                <button className="control control--danger" onClick={() => setDecision({ action: 'withdraw', entry })}>撤销</button>
              </div>}
            </article>;
          })}
          {admin && view.events.length > 0 && <details><summary>最近变更记录</summary>
            <ol>{view.events.map(item => <li key={item.revision}>
              {time(item.recorded_at)} · 修订 {item.revision} · {actionNames[item.action]}
              {item.entry_id > 0 && ` · 口径 ${item.entry_id}`}</li>)}</ol>
          </details>}
        </>}
    </fieldset>}
  </>;
}
