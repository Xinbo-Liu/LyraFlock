/** 首页和广场共用发布目录，预览入口仅出现在管理页。 */
import { useEffect, useRef, useState } from 'react';
import type { AgentCard, AgentChoice, AgentProfile, BusinessWorkbenchApiClient, ModelProfileCatalog } from '../api/client';
import { requestFailureMessage } from '../api/responseErrors';
import { AgentMark } from '../shared/AgentMark';
import { PageHeading, PageSearch } from '../shared/PageLayout';
import { Icon } from '../shared/Icon';
import { formatProjectTime } from '../shared/projectTime';
import type { NavigationGuard } from '../shared/workspaces';
import { AgentEditorPanel } from './AgentEditorPanel';
import { choiceFor, scopeNames, type AgentWorkspace } from './useAgentWorkspace';
import './AgentDirectory.css';

type Choose = (choice: AgentChoice | null) => void;
const homeNames: Record<string, string> = {
  知识问答助手: '知识问答', 文档研读助手: '文档研读', 图像理解助手: '图像理解', 报告撰写助手: '报告撰写'
};

export function AgentCards({ agents, onSelect, textOnly, disabled }: { agents: AgentWorkspace; textOnly?: boolean; onSelect: Choose; disabled?: boolean }) {
  const items = agents.catalog?.items.filter(item => item.can_use && item.published_profile).slice(0, 4);
  if (!items) return agents.error ? <button className="control" onClick={() => void agents.reload()}>重新读取目录</button>
    : <div className="agentgrid" aria-label="正在读取智能体">{[1,2,3,4].map(key =>
      <div key={key} className="agent-card placeholder" />)}</div>;
  if (!items.length) return <p className="muted">暂无可用的智能体，可以在广场创建自己的助手。</p>;
  return <div className="agentgrid">
    {items.map(item => {
      const profile = item.published_profile!;
      return <button key={item.agent_id} className="agent-card" disabled={disabled} title={profile.name}
        onClick={() => onSelect(choiceFor(item))}>
        <span className="agent-top"><AgentMark index={profile.icon ?? 0} />
          <b className="cut">{Object.hasOwn(homeNames, profile.name) ? homeNames[profile.name] : profile.name}</b>
        </span>
        {!textOnly && <span className="blurb" title={profile.description}>{profile.description}</span>}
      </button>;
    })}
  </div>;
}

export function AgentSelector({ agents, selected, unavailable, disabled, onSelect, onCollaborate }: {
  onCollaborate?: () => void;
  agents: AgentWorkspace; selected?: AgentChoice | null; unavailable?: boolean; disabled: boolean; onSelect: Choose;
}) {
  const items = agents.catalog?.items.filter(item => item.can_use) ?? [];
  const trial = selected?.preview && agents.catalog?.items.find(item => item.agent_id === selected.agent_id);
  const value = unavailable ? 'unavailable' : trial ? 'preview' : selected?.agent_id ?? '';
  return <label className="agent-selector">
    <select aria-label="当前智能体" value={value} disabled={disabled} onChange={event => {
      if (event.currentTarget.value === 'mode:collaborate') { onCollaborate?.(); return; }
      const next = items.find(item => item.agent_id === event.currentTarget.value);
      onSelect(next ? choiceFor(next) : null);
    }}>
      {unavailable && <option value="unavailable" disabled>请重新选择</option>}
      <option value="">通用助手</option>
      {onCollaborate && <option value="mode:collaborate">多智能体协作…</option>}
      {trial && <option value="preview">试用 · {trial.profile.name}</option>}
      {items.map(item => <option key={item.agent_id} value={item.agent_id}>{item.published_profile?.name}</option>)}
    </select>
  </label>;
}

export function AgentWelcome({ profile, onFill, preview }: {
  profile: AgentProfile; onFill: (text: string) => void; preview?: boolean;
}) {
  return <div className="agent-welcome">
    <AgentMark index={profile.icon ?? 0} />
    <div><strong>{preview && '试用 · '}{profile.name}</strong>
      <p>{profile.welcome || profile.description}</p>
      {profile.suggestions?.map(item => <button className="control" key={item}
        onClick={() => onFill(item)}>{item}</button>)}
    </div>
  </div>;
}

const filters = {
  all: '智能体广场', platform: '平台', organization: '组织', personal: '我的智能体',
  favorites: '我的收藏', recent: '最近使用', manage: '创建与管理'
};
type Filter = keyof typeof filters;

export function AgentDirectory({ client, agents, onSelect, registerNavigationGuard, models, openLibrary, conversationId }: {
  client: BusinessWorkbenchApiClient; agents: AgentWorkspace; onSelect: Choose;
  registerNavigationGuard: (guard: NavigationGuard | null) => void; models?: ModelProfileCatalog;
  openLibrary: () => void; conversationId: string;
}) {
  const [query, setQuery] = useState('');
  const [filter, setFilter] = useState<Filter>('all');
  const [category, setCategory] = useState('');
  const [editor, setEditor] = useState('');
  const [notice, setNotice] = useState('');
  const [changing, setChanging] = useState('');
  const lifetime = useRef(0);
  useEffect(() => {
    if (agents.enabled) { void agents.reload(); void agents.read(conversationId); }
    return () => { lifetime.current++; };
  }, [agents.enabled, agents.reload, agents.read, conversationId]);
  if (!agents.enabled) return <main className="agent-directory"><PageHeading title="智能体" />
    <p className="muted">当前服务暂未开放智能体管理。</p></main>;
  function changeFilter(key: Filter) {
    setFilter(key); setCategory(''); setQuery('');
  }
  const selection = agents.state(conversationId);
  const busy = selection.busy && Boolean(agents.catalog);
  const usable = (item: AgentCard) => item.can_use && item.published_profile;
  const cardProfile = (item: AgentCard) => filter === 'manage' || filter === 'personal'
    ? item.profile : item.published_profile!;
  const candidates = (agents.catalog?.items ?? []).filter(item => {
    if (filter === 'manage') return item.can_manage;
    if (filter === 'personal') return item.scope === 'personal';
    if (!usable(item)) return false;
    if (filter === 'favorites') return item.favorite;
    if (filter === 'recent') return item.last_used_at;
    return filter === 'all' || item.scope === filter;
  });
  const categories = Array.from(new Set(candidates.map(item => cardProfile(item).category ?? '通用')));
  const search = query.trim().toLocaleLowerCase();
  const results = candidates.filter(item => {
    const profile = cardProfile(item);
    return (!category || category === profile.category) &&
      [profile.name, profile.description, profile.category].some(value => value?.toLocaleLowerCase().includes(search));
  });
  if (filter === 'recent') results.sort((a, b) => (b.last_used_at ?? '').localeCompare(a.last_used_at ?? ''));

  async function favorite(item: AgentCard) {
    const token = lifetime.current;
    setChanging(item.agent_id); setNotice('');
    try { await client.favoriteAgent(item.agent_id, !item.favorite); if (lifetime.current === token) await agents.reload(); }
    catch (reason) { if (lifetime.current === token) setNotice(requestFailureMessage(reason, '收藏未确认，请刷新核对。')); }
    finally { if (lifetime.current === token) setChanging(''); }
  }

  if (editor) return <AgentEditorPanel key={editor} agentId={editor === 'create' ? undefined : editor} client={client}
    agents={agents} models={models} registerNavigationGuard={registerNavigationGuard} openLibrary={openLibrary}
    onBack={() => { setEditor(''); setFilter('manage'); setCategory(''); setQuery(''); }}
    onTrial={onSelect} />;

  return <main className="agent-directory">
    <PageHeading title="智能体" actions={
      <button className="control control--primary" disabled={!agents.catalog}
        onClick={() => setEditor('create')}><Icon name="add" />创建智能体</button>
    } />
    <div className="agent-tabs agent-views" role="group" aria-label="目录筛选">
      {(Object.keys(filters) as Filter[]).map(key => <button key={key} data-view={key} aria-pressed={filter === key}
        onClick={() => changeFilter(key)}>{filters[key]}</button>)}
    </div>
    <div className="agent-filters">
      <select className="field-control agent-view-picker" aria-label="目录筛选" value={filter}
        onChange={event => changeFilter(event.target.value as Filter)}>
        {(Object.keys(filters) as Filter[]).map(key => <option key={key} value={key}>{filters[key]}</option>)}
      </select>
      <PageSearch label="搜索智能体" placeholder="搜索智能体" value={query} onChange={setQuery} />
      <select className="field-control" aria-label="智能体分类" value={category}
        onChange={event => setCategory(event.target.value)}>
        <option value="">全部分类</option>{categories.map(item => <option key={item}>{item}</option>)}
      </select>
      <button className="control control--quiet" aria-label="刷新智能体" disabled={agents.loading}
        onClick={() => void agents.reload()}><Icon name="refresh" /></button>
    </div>
    {(agents.error || notice || selection.problem) && <p className="agent-alert" role="alert">
      {agents.error || notice || selection.problem}
      <button className="control" onClick={() => { setNotice(''); void agents.reload(); void agents.read(conversationId); }}>重新核对</button>
    </p>}
    {!agents.catalog && agents.loading && <p role="status">正在读取目录…</p>}
    {agents.catalog && !results.length && <div className="agent-empty"><p role="status">{
      query || category ? '未找到匹配的智能体。' : filter === 'recent' ? '实际发起任务后，会在这里显示最近使用的智能体。'
        : filter === 'favorites' ? '点击智能体卡片上的星标，即可收藏。' : '暂无条目，可以创建自己的智能体。'}</p>
      {query || category ? <button className="control" onClick={() => { setCategory(''); setQuery(''); }}>清除筛选</button>
        : filter !== 'all' && <button className="control" onClick={() => setFilter('all')}>返回智能体广场</button>}
    </div>}
    <div className="agent-list">
      {results.map(item => {
        const profile = cardProfile(item);
        const draft = item.can_manage && item.published_version !== item.version;
        const showDraft = draft && (filter === 'manage' || filter === 'personal');
        return <article className="agent-tile" key={item.agent_id}>
          <div className="agent-top">
            <AgentMark index={profile.icon ?? 0} />
            <div><h2>{profile.name}</h2>
              <small>{scopeNames[item.scope]} · {profile.category} · <span className={showDraft ? 'agent-draft' : undefined}>{showDraft ? '草稿' : item.enabled ? '已发布' : '已停用'}
                {' '}v{showDraft ? item.version : item.published_version ?? item.version}</span></small></div>
            {item.can_use && <button className="agent-star" aria-label={`${item.favorite ? '取消收藏' : '收藏'}${profile.name}`}
              aria-pressed={item.favorite} disabled={Boolean(changing)} onClick={() => void favorite(item)}>
              <svg aria-hidden="true" viewBox="0 0 24 24"><path d="m12 3 2.9 5.8 6.4 1-4.7 4.5 1.1 6.4-5.7-3-5.7 3 1.1-6.4-4.7-4.5 6.4-1Z" /></svg>
            </button>}
          </div>
          <p>{profile.description}</p>
          {filter === 'recent' && <small>{formatProjectTime(item.last_used_at)}</small>}
          <footer>{item.can_manage && <button className="control control--quiet" onClick={() => setEditor(item.agent_id)}>
            管理{draft && !showDraft && ' · 有草稿'}</button>}
            {item.can_use && <button className="control" disabled={busy} onClick={() => onSelect(choiceFor(item))}>
              {showDraft ? '使用已发布版' : '开始对话'}</button>}
          </footer>
        </article>;
      })}
    </div>
  </main>;
}
