/** 智能体工作区。编辑、试用和发布总是显式指向服务端返回的版本。 */
import { useCallback, useEffect, useRef, useState } from 'react';
import { HelpPopover } from '../shared/HelpPopover';
import type { AgentBudget, AgentCapability, AgentChange, AgentChoice, AgentConfiguration, AgentEditor,
  AgentScope, BusinessWorkbenchApiClient, ModelProfileCatalog } from '../api/client';
import { requestFailureMessage } from '../api/responseErrors';
import { PageHeading } from '../shared/PageLayout';
import { reasoningLabels } from '../shared/reasoning';
import { AgentMark } from '../shared/AgentMark';
import { formatProjectTime } from '../shared/projectTime';
import { UnsavedChangesGuard } from '../shared/UnsavedChangesGuard';
import type { NavigationGuard } from '../shared/workspaces';
import { AgentBindings } from './AgentBindings';
import { capabilityNames, choiceFor, scopeNames, type AgentWorkspace } from './useAgentWorkspace';

const steps = ['基础信息', '角色与引导', '模型与协作', '知识与工具'];
const actions: Record<string, string> = {
  create: '创建', save: '保存草稿', publish: '发布', disable: '停用', restore: '恢复草稿', seed: '初始化'
};
const initial: AgentConfiguration = { name: '', description: '', category: '通用', icon: 0, instructions: '',
  capabilities: ['chat'], collaboration: 'manual' };
const budget: Required<AgentBudget> = { timeout_seconds: 3600, model_calls: 96, tool_calls: 192, delegations: 4 };
const limits: [keyof AgentBudget, string, number, number][] = [
  ['timeout_seconds', '运行秒数', 10, 86400], ['model_calls', '模型调用', 1, 512],
  ['tool_calls', '工具调用', 1, 1024], ['delegations', '任务委派', 0, 16]
];
type Props = {
  client: BusinessWorkbenchApiClient; agents: AgentWorkspace; agentId?: string; models?: ModelProfileCatalog;
  registerNavigationGuard: (guard: NavigationGuard | null) => void; openLibrary: () => void; onBack: () => void;
  onTrial: (choice: AgentChoice) => void;
};
type Action = AgentChange['action'];
type Decision = Exclude<Action, 'save'> | 'back' | 'refresh';

export function AgentEditorPanel({ client, agents, agentId, models, registerNavigationGuard, openLibrary,
  onBack, onTrial }: Props) {
  const [entry, setEntry] = useState<AgentEditor>();
  const [scope, setScope] = useState<AgentScope>('personal');
  const [org, setOrg] = useState('');
  const [config, setConfig] = useState(initial);
  const [step, setStep] = useState(0);
  const [busy, setBusy] = useState(Boolean(agentId));
  const [dirty, setDirty] = useState(false);
  const [message, setMessage] = useState('');
  const [error, setError] = useState('');
  const [submitted, setSubmitted] = useState(false);
  const decision = useRef<HTMLDialogElement>(null);
  const [confirm, setConfirm] = useState<Decision>();
  const controller = useRef<AbortController | null>(null);
  useEffect(() => {
    if (confirm && !decision.current?.open) decision.current?.showModal();
  }, [confirm]);
  const operation = useRef('');
  const scroll = useRef<HTMLElement>(null);
  const card = entry?.card;
  const id = card?.agent_id ?? agentId;
  const history = Boolean(entry && entry.selected_version !== entry.card.version);
  const hasDraft = card && card.version !== card.published_version;
  const readOnly = busy || history || Boolean(id && !entry);
  const accept = useCallback((result: AgentEditor) => {
    setSubmitted(false); setEntry(result); setConfig(result.configuration); setScope(result.card.scope);
    setOrg(result.card.organization_ref ?? ''); setDirty(false);
  }, []);
  const read = useCallback(async (key: string, version?: number) => {
    controller.current?.abort();
    const request = new AbortController();
    controller.current = request; setBusy(true); setError(''); setMessage('');
    try {
      const result = await client.agentEditor(key, version, request.signal);
      if (!request.signal.aborted) accept(result);
    } catch (reason) {
      if (!request.signal.aborted) setError(requestFailureMessage(reason, '读取失败，请重新核对权限和版本。'));
    } finally {
      if (!request.signal.aborted) { controller.current = null; setBusy(false); }
    }
  }, [client, accept]);
  useEffect(() => {
    if (agentId) void read(agentId);
    return () => controller.current?.abort();
  }, [read, agentId]);

  function patch(update: Partial<AgentConfiguration>) {
    setConfig(value => ({ ...value, ...update })); setDirty(true); setMessage(''); setError('');
  }

  function move(index: number) {
    setStep(index);
    if (scroll.current) scroll.current.scrollTop = 0;
  }

  async function change(action: Action) {
    if (busy || controller.current) return;
    if (action === 'save') {
      setSubmitted(true);
      const issue = validate(config);
      if (issue) {
        setError(issue[1]); move(issue[0]);
        requestAnimationFrame(() => scroll.current?.querySelector<HTMLElement>('[aria-invalid=true], input:invalid')?.focus());
        return;
      }
    }
    const request = new AbortController();
    controller.current = request; setError(''); setBusy(true); setMessage('');
    try {
      const result = entry ? await client.changeAgent(entry.card.agent_id,
        { action, expected_revision: entry.card.revision, ...(action === 'save' && { configuration: config }),
          ...(action === 'restore' && { source_version: entry.selected_version }) }, request.signal)
        : await client.createAgent({ scope, configuration: config,
          ...(scope === 'organization' && org.trim() && { organization_ref: org.trim() }),
          operation_id: operation.current ||= 'agent_' + crypto.randomUUID().replaceAll('-', '') }, request.signal);
      if (request.signal.aborted) return;
      accept(result); setMessage(actions[action] + '成功，当前版本 v' + result.card.version + '。');
      await agents.reload();
    } catch (reason) {
      if (!request.signal.aborted) setError(requestFailureMessage(reason, '操作尚未确认，请核对当前版本和权限。'));
    } finally {
      if (!request.signal.aborted) { controller.current = null; setBusy(false); }
    }
  }
  function closeDecision() {
    decision.current?.close();
    setConfirm(undefined);
  }
  function proceed(action: Decision) {
    closeDecision();
    if (action === 'back') onBack();
    else if (action === 'refresh') { if (id) void read(id); }
    else void change(action);
  }
  const warning = {
    back: '返回将丢弃未保存的输入。', refresh: '重新读取会覆盖未保存的输入。',
    restore: `将用 v${entry?.selected_version} 创建新草稿，现有发布版本保持不变。`,
    publish: `确认发布 v${entry?.selected_version}？授权范围内的用户将可使用新版本。`,
    disable: `确认停用${card?.published_version ? '已发布的 v' + card.published_version : '已发布版本'}？已发起的任务在下次核对权限时可能被中止。`
  };
  const destructive = confirm === 'back' || confirm === 'disable' || confirm === 'refresh';
  const decisionTitle = { back: '放弃本次修改？', refresh: '重新读取最新版本？', restore: '恢复为新草稿？',
    disable: '停用已发布版本？', publish: '发布智能体？' };
  return <main className="agent-directory agent-editor" ref={scroll}>
    <UnsavedChangesGuard dirty={dirty} busy={busy} title="智能体编辑" registerNavigationGuard={registerNavigationGuard}/>
    <PageHeading title={history ? '查看历史版本' : id ? '管理智能体' : '创建智能体'} actions={
      <button className="control" disabled={busy} onClick={() => dirty ? setConfirm('back') : onBack()}>返回目录</button>
    } />
    {confirm && <dialog ref={decision} className="confirmation-dialog agent-decision" aria-labelledby="agent-decision-title"
      onCancel={event => { event.preventDefault(); closeDecision(); }}>
      <h2 id="agent-decision-title">{decisionTitle[confirm]}</h2>
      <p className="agent-target">{(confirm === 'disable' ? card?.published_profile?.name : config.name) || '未命名智能体'}</p>
      <p>{warning[confirm]}</p>
      <div className="toolbar">
        <button className="control" autoFocus onClick={closeDecision}>取消</button>
        <button className={'control ' + (destructive ? 'control--danger' : 'control--primary')} onClick={() => proceed(confirm)}>
          确认{confirm === 'refresh' ? '重新读取' : actions[confirm] ?? '离开'}
        </button>
      </div>
    </dialog>}
    <div className="agent-tabs" role="group" aria-label="配置步骤">
      {steps.map((name, index) => <button key={name} aria-current={step === index ? 'step' : undefined}
        onClick={() => move(index)}>{index + 1} · {name}</button>)}
    </div>
    <div className="agent-editor-grid">
      <div className="agent-sheet">
        <div className="agent-editor-status" aria-live="polite">
          {busy && <span>正在核对版本…</span>}
          {error && <span role="alert">{error}</span>}
          {message && <span>{message}</span>}
          {id && error && <button className="control" disabled={busy}
            onClick={() => dirty ? setConfirm('refresh') : void read(id)}>读取最新版本</button>}
        </div>
        {(!id || entry) && <fieldset disabled={readOnly}>
          <legend className="help-label">{steps[step]}
            {step === 2 && <HelpPopover label="档位与预算说明">
              <p>用户选择的档位优先。模型不支持首选档位时，使用模型默认值。</p>
              <p>每轮预算取这里与平台上限中较小的值。各项均填写整数。</p>
              <ul>{limits.map(([key, label, min, max]) => <li key={key}>{label} {min} – {max}</li>)}</ul>
            </HelpPopover>}
            {step === 3 && <HelpPopover label="知识与工具权限说明">
              <p>绑定只会缩小范围。每轮都按使用者的当前权限核对资料和工具，绑定服务不会替用户启用它。</p>
              <p>每次添加一个知识空间。再次应用同一空间时，将替换它的文档范围。</p>
            </HelpPopover>}
          </legend>
          {step === 0 && <>
            <div className="agent-icons" role="group" aria-label="选择智能体图标">{['书本', '文档', '图像', '报告', '写作', '分析'].map((title, index) =>
              <button key={title} aria-label={'图标 · ' + title} aria-pressed={config.icon === index}
                onClick={() => patch({ icon: index })}><AgentMark index={index} /></button>)}</div>
            <label className="agent-field">名称<input className="field-control" required aria-invalid={submitted && !config.name.trim()} value={config.name} maxLength={48}
              placeholder="为智能体命名" onChange={event => patch({ name: event.target.value })}/></label>
            <label className="agent-field">简介<textarea className="field-control" required aria-invalid={submitted && !config.description.trim()} value={config.description}
              rows={3} maxLength={180} placeholder="用一句话说明它能帮你做什么"
              onChange={event => patch({ description: event.target.value })}/></label>
            <div className="agent-pair">
              <label className="agent-field">分类<input className="field-control" required aria-invalid={submitted && !config.category?.trim()} value={config.category} maxLength={48}
                onChange={event => patch({ category: event.target.value })}/></label>
              <label className="agent-field">归属<select className="field-control" value={scope} disabled={Boolean(id)}
                onChange={event => {
                  setScope(event.target.value as AgentScope); setOrg(''); patch({ permitted_accounts: [] });
                }}>{(agents.catalog?.scopes ?? [scope]).map(value =>
                  <option value={value} key={value}>{scopeNames[value]}</option>)}</select></label>
            </div>
            {scope === 'organization' && <label className="agent-field">组织标识
              <input className="field-control" disabled={Boolean(id) || client.sessionIdentity?.role !== 'platform_admin'}
                value={org} placeholder={client.sessionIdentity?.organization_context_ref ?? '当前组织'}
                onChange={event => { setOrg(event.target.value); setDirty(true); }} /></label>}
            {scope !== 'personal' && <TextList title="可使用的账号标识" max={256} values={config.permitted_accounts ?? []}
              hint="每行一个账号标识，留空时允许归属范围内的全部用户。" onChange={permitted_accounts => patch({ permitted_accounts })}/>}
            <small className="agent-scope-note">保存后归属固定。{scope === 'personal' ? '仅本人可见和管理。' : '管理权限由组织和账号角色决定。'}</small>
          </>}
          {step === 1 && <>
            <label className="agent-field">角色指令<textarea className="field-control" required aria-invalid={submitted && !config.instructions.trim()} value={config.instructions}
              rows={4} maxLength={6000} placeholder="说明职责、步骤和待确认事项"
              onChange={event => patch({ instructions: event.target.value })}/></label>
            <div className="agent-guidance">
              {([['responsibilities', '职责范围', 1500, '哪些请求需要转交他人'], ['style', '回答风格', 500, '例如，先给结论再说明依据'],
                ['welcome', '开场白', 500, '新对话中向使用者打招呼']] as const)
                .map(([key, name, max, hint]) => <label className="agent-field" key={key}>{name}
                  <textarea className="field-control" value={config[key] ?? ''} rows={2} maxLength={max} placeholder={hint}
                    onChange={event => patch({ [key]: event.target.value })}/></label>)}
            </div>
            <TextList title="推荐问题" max={5} values={config.suggestions ?? []}
              hint="每行一个问题，最多 5 条，每条不超过 300 字。" onChange={suggestions => patch({ suggestions })}/>
          </>}
          {step === 2 && <AgentStrategy config={config} patch={patch} models={models}/>}
          {step === 3 && <AgentBindings config={config} patch={patch} openLibrary={openLibrary}
            client={client} toolRefs={agents.catalog?.tool_refs ?? []}/>}
        </fieldset>}
        <div className="agent-step-controls">
          {step > 0 && <button className="control" onClick={() => move(step - 1)}>上一步</button>}
          {!history && <button className={step === steps.length - 1 ? 'control agent-save control--primary' : 'control agent-save control--quiet'}
            disabled={readOnly || !dirty || !!confirm} onClick={() => void change('save')}>保存草稿</button>}
          {step < steps.length - 1 && <button className={history ? 'control' : 'control control--primary'}
            onClick={() => move(step + 1)}>下一步</button>}
        </div>
      </div>
      <aside className="agent-sheet agent-preview">
        <div className="agent-top"><AgentMark index={config.icon ?? 0}/>
          <div><h2>{config.name || '未命名智能体'}</h2><small>{scopeNames[scope]} · {config.category || '通用'}</small></div>
        </div>
        <p>{config.description || '这里会显示智能体的简介。'}</p>
        {dirty && <small>有未保存的输入</small>}
        {entry && card && <>
          <div className="agent-version-info">
            <strong>{history ? '只读历史' : hasDraft ? '当前草稿' : '当前版本'} v{entry.selected_version}</strong>
            <span>{card.enabled ? '已发布 v' + card.published_version : card.published_version ? '已停用' : '未发布'}</span>
          </div>
          {!history && <fieldset className="agent-publication" disabled={busy || dirty}>
            <button className="control" onClick={() => onTrial(choiceFor(card, true))}>试用此版本</button>
            {(hasDraft || !card.enabled) && <button className="control" onClick={() => setConfirm('publish')}>发布</button>}
            {card.enabled && <button className="control control--danger" onClick={() => setConfirm('disable')}>停用</button>}
          </fieldset>}
          <label className="agent-field">历史版本
            <select className="field-control" value={entry.selected_version} disabled={busy || dirty}
              onChange={event => void read(card.agent_id, Number(event.target.value))}>
              {entry.versions.map(value => <option key={value.version} value={value.version} title={formatProjectTime(value.created_at)}>
                v{value.version} · {value.name}{value.published && ' · 发布'}</option>)}
            </select>
          </label>
          {history && <button className="control control--primary" disabled={busy}
            onClick={() => setConfirm('restore')}>恢复为新草稿</button>}
          <details><summary>操作记录</summary>
            <ul>{entry.events.map(event => <li key={event.revision}>
              <details><summary>{actions[event.action] ?? event.action} v{event.version}
                <small>{formatProjectTime(event.created_at)}</small></summary>
                操作人标识<code>{event.actor_ref}</code>
              </details>
            </li>)}</ul>
          </details>
        </>}
      </aside>
    </div>
  </main>;
}

function TextList({ title, hint, max, values, onChange }: {
  title: string; hint: string; max: number; values: string[]; onChange: (next: string[]) => void;
}) {
  const [text, setText] = useState(values.join('\n'));
  const parsed = text.split('\n').map(item => item.trim()).filter(Boolean);
  return <label className="agent-field">{title}
    <textarea className="field-control" value={parsed.join('\n') === values.join('\n') ? text : values.join('\n')} rows={3}
      aria-invalid={values.length > max} onChange={event => {
        setText(event.target.value); onChange(event.target.value.split('\n').map(item => item.trim()).filter(Boolean));
      }} />
    <small>{hint}</small></label>;
}

function validate(config: AgentConfiguration): [number, string] | undefined {
  const missing = [!config.name.trim() && '名称', !config.description.trim() && '简介', !config.category?.trim() && '分类'].filter(Boolean);
  if (missing.length) return [0, '请填写' + missing.join('、') + '。'];
  const accounts = config.permitted_accounts ?? [];
  if (accounts.length > 256 || new Set(accounts).size !== accounts.length) return [0, '账号标识不能重复且最多 256 个。'];
  if (!config.instructions.trim()) return [1, '请填写角色指令。'];
  const questions = config.suggestions ?? [];
  if (questions.length > 5 || questions.some(value => value.length > 300) || new Set(questions).size !== questions.length) {
    return [1, '请去掉重复问题，保留最多 5 条、每条不超过 300 字。'];
  }
  if (!config.capabilities?.length) return [2, '请至少选择一项能力。'];
  for (const [key, name, min, max] of limits) {
    const value = config.budget?.[key] ?? budget[key];
    if (!Number.isInteger(value) || value < min || value > max) return [2, name + '需要是 ' + min + ' 到 ' + max + ' 的整数。'];
  }
  if (config.capabilities.includes('knowledge') && config.knowledge?.length === 0) return [3, '已要求知识检索，请绑定空间或沿用使用者的选择。'];
  if (config.capabilities.includes('tools') && config.tool_refs?.length === 0) return [3, '已要求工具调用，请选择工具或沿用使用者的选择。'];
}

function AgentStrategy({ config, patch, models }: {
  config: AgentConfiguration; patch: (patch: Partial<AgentConfiguration>) => void; models?: ModelProfileCatalog;
}) {
  const capabilities = config.capabilities ?? [];
  const available = models?.profiles?.filter(item => item.enabled).map(item => item.generation.mode);
  return <>
    <div className="agent-field">所需能力
      <div className="agent-checks agent-capabilities">{(Object.keys(capabilityNames) as AgentCapability[]).map(key =>
        <label key={key}><input type="checkbox" checked={capabilities.includes(key)}
          onChange={event => patch({ capabilities: event.target.checked ? [...capabilities, key] : capabilities.filter(item => item !== key) })}/>
          {capabilityNames[key]}</label>)}</div>
    </div>
    <div className="agent-pair">
      <label className="agent-field">首选思考档位
        <select className="field-control" value={config.preferred_mode ?? ''}
          onChange={event => patch({ preferred_mode: (event.target.value || null) as AgentConfiguration['preferred_mode'] })}>
          <option value="">使用模型默认值</option>
          {(Object.keys(reasoningLabels) as (keyof typeof reasoningLabels)[]).map(key => <option key={key} value={key}>
            {reasoningLabels[key]}{!available?.includes(key) && '（当前不可用）'}</option>)}
        </select>
      </label>
      <label className="agent-field">允许的协作方式
        <select className="field-control" value={config.collaboration}
          onChange={event => patch({ collaboration: event.target.value as AgentConfiguration['collaboration'] })}>
          <option value="off">独立对话</option><option value="manual">用户指定</option><option value="auto">指定或自动协作</option>
        </select>
      </label>
    </div>
    <div className="agent-pair">{limits.map(([key, label, min, max]) =>
      <label className="agent-field" key={key}>{label}
        <input className="field-control" type="number" aria-label={label} aria-describedby={key + '-range'} min={min} max={max} value={config.budget?.[key] ?? budget[key]}
          onChange={event => patch({ budget: { ...config.budget, [key]: Number(event.target.value) } })}/>
        <small id={key + '-range'}>请输入 {min} – {max} 的整数</small></label>)}</div>
  </>;
}
