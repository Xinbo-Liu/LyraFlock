/** 编辑托管对话模型的可用档位参数，按需读取历史，恢复时追加新修订。 */
import { useEffect, useRef, useState, type FormEvent } from 'react';
import { BusinessWorkbenchApiClient, BusinessWorkbenchApiError, requestFailureMessage, type ModelConfiguration, type ModelConfigurationRevision,
  type ModelGeneration, type RegisteredChatModel } from '../api/client';
import { reasoningLabels } from '../shared/reasoning';
import { formatProjectTime } from '../shared/projectTime';
import { PageLayout } from '../shared/PageLayout';
import { HelpPopover } from '../shared/HelpPopover';
import { Icon } from '../shared/Icon';
import { UnsavedChangesGuard } from '../shared/UnsavedChangesGuard';
import { workspaceTitles, type NavigationGuard } from '../shared/workspaces';

type NumericParameter = { [Key in keyof ModelGeneration]-?: ModelGeneration[Key] extends number ? Key : never }[keyof ModelGeneration];
const budgetFields: readonly [NumericParameter, string][] = [
  ['max_output_tokens', '总输出预算（Token）'], ['timeout_seconds', '单次调用预算（秒）']
];
const samplingFields: readonly [NumericParameter, string][] = [
  ['temperature', '采样温度'], ['top_p', '核采样（Top P）']
];
const advancedFields: readonly [NumericParameter, string][] = [
  ['top_k', '候选数（Top K）'], ['min_p', '最小概率（Min P）'], ['presence_penalty', '存在惩罚'],
  ['repetition_penalty', '重复惩罚'], ['frequency_penalty', '频率惩罚'], ['seed', '随机种子']
];

const numericFields = [...budgetFields, ...samplingFields, ...advancedFields];

function revisionSummary(value: ModelConfiguration, current: ModelConfiguration) {
  const changes = new Set<string>();
  if (value.default_mode !== current.default_mode) changes.add(`默认档位为${reasoningLabels[value.default_mode]}`);
  if (value.profiles.length !== current.profiles.length) changes.add('档位列表');
  for (const { enabled, generation } of value.profiles) {
    const active = current.profiles.find(profile => profile.generation.mode === generation.mode);
    if (!active) { changes.add('档位列表'); continue; }
    if (active.enabled !== enabled) changes.add('档位启用状态');
    for (const [key, label] of numericFields) if (active.generation[key] !== generation[key]) changes.add(label);
    if (active.generation.preserve_thinking !== generation.preserve_thinking) changes.add('内部续推');
  }
  if (!changes.size) return '与当前参数一致';
  return '与当前不同：' + [...changes].slice(0, 2).join('、') + (changes.size > 2 ? `等 ${changes.size} 项` : '');
}

export function ModelConfigurationPage({ client, model, onBack, onSaved, registerNavigationGuard }: {
  model: RegisteredChatModel; onBack: () => void;
  client: BusinessWorkbenchApiClient; onSaved: () => void;
  registerNavigationGuard: (guard: NavigationGuard | null) => void;
}) {
  const [current, setCurrent] = useState<ModelConfigurationRevision | null>(null);
  const [draft, setDraft] = useState<ModelConfiguration | null>(null);
  const [history, setHistory] = useState<ModelConfigurationRevision[]>([]);
  const [historyOpen, setHistoryOpen] = useState(false);
  const [historyLoading, setHistoryLoading] = useState(false);
  const [historyError, setHistoryError] = useState('');
  const historyRevision = useRef<number | null>(null);
  const configurationRequest = useRef<AbortController | null>(null);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [busy, setBusy] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const [restore, setRestore] = useState<ModelConfigurationRevision | null>(null);
  const [editingMode, setEditingMode] = useState<ModelGeneration['mode'] | null>(null);
  const restoreDialog = useRef<HTMLDialogElement>(null);
  const restoreTrigger = useRef<HTMLButtonElement | null>(null);
  const selectedProfile = draft?.profiles.find(profile => profile.generation.mode === editingMode)
    ?? draft?.profiles.find(profile => profile.generation.mode === draft.default_mode);
  const selectedIndex = selectedProfile && draft ? draft.profiles.indexOf(selectedProfile) : -1;
  useEffect(() => {
    const dialog = restoreDialog.current;
    if (restore && dialog && !dialog.open) dialog.showModal();
    if (!restore && dialog?.open) { dialog.close(); restoreTrigger.current?.focus(); }
  }, [restore]);
  const dirty = draft !== null && JSON.stringify(draft) !== JSON.stringify(current?.configuration);
  function reportFailure(reason: unknown, fallback: string, report = setError) {
    const message = requestFailureMessage(reason, fallback);
    if (reason instanceof BusinessWorkbenchApiError && [401, 403].includes(reason.status)) {
      configurationRequest.current?.abort(); setBusy(false); setHistoryLoading(false);
      setCurrent(null); setDraft(null); setHistory([]); setHistoryOpen(false); setHistoryError(''); setRestore(null); setNotice('');
      historyRevision.current = null;
      setError(message);
    } else report(message);
  }

  useEffect(() => {
    const controller = new AbortController();
    configurationRequest.current = controller;
    setBusy(true); setError(''); setHistoryLoading(false);
    void client.modelConfiguration(model.model_ref, controller.signal)
      .then(value => {
        if (!controller.signal.aborted) { setCurrent(value); setDraft(value.configuration); }
      }).catch(reason => { if (!controller.signal.aborted) reportFailure(reason, '无法读取模型配置'); })
      .finally(() => { if (!controller.signal.aborted) setBusy(false); });
    return () => controller.abort();
  }, [client, refresh, model.model_ref]);

  useEffect(() => {
    const configuration = configurationRequest.current;
    if (!historyOpen || !current || historyRevision.current === current.revision || !configuration || configuration.signal.aborted) return;
    const controller = new AbortController();
    const active = () => !controller.signal.aborted && !configuration.signal.aborted;
    setHistoryLoading(true); setHistory([]); setHistoryError(''); historyRevision.current = null;
    void client.modelConfigurationHistory(model.model_ref, undefined, controller.signal).then(items => {
      if (active()) { setHistory(items); historyRevision.current = current.revision; }
    }).catch(reason => { if (active()) reportFailure(reason, '读取历史失败', setHistoryError); })
      .finally(() => { if (active()) setHistoryLoading(false); });
    return () => controller.abort();
  }, [client, current, historyOpen, model.model_ref]);

  function edit(index: number, update: Partial<ModelGeneration>) {
    setDraft(value => value === null ? null : { ...value, profiles: value.profiles.map((profile, position) =>
      position === index ? { ...profile, generation: { ...profile.generation, ...update } } : profile) });
  }

  function acceptRevision(value: ModelConfigurationRevision) {
    // 只有覆盖保存前修订的历史才能直接追加，旧缓存不能跳过其他管理员的新修订。
    const historyIsCurrent = historyRevision.current === current?.revision;
    setCurrent(value); setDraft(value.configuration);
    setHistory(items => historyIsCurrent ? [value, ...items] : []);
    historyRevision.current = historyIsCurrent ? value.revision : null;
  }

  async function save(event: FormEvent) {
    event.preventDefault();
    const controller = configurationRequest.current;
    if (!draft || !current || busy || !controller || controller.signal.aborted) return;
    setBusy(true); setError(''); setNotice('');
    try {
      const value = await client.updateModelConfiguration(model.model_ref, draft, current.revision);
      if (controller.signal.aborted) return;
      acceptRevision(value);
      setNotice('已保存此模型的配置。'); onSaved();
    } catch (reason) { if (!controller.signal.aborted) reportFailure(reason, '保存失败，请重新读取当前配置后核对'); }
    finally { if (!controller.signal.aborted) setBusy(false); }
  }

  async function restoreRevision() {
    const controller = configurationRequest.current;
    if (!restore || !current || busy || !controller || controller.signal.aborted) return;
    setBusy(true); setError('');
    try {
      const value = await client.restoreModelConfiguration(model.model_ref, restore.revision, current.revision);
      if (controller.signal.aborted) return;
      acceptRevision(value); setRestore(null);
      setNotice('历史参数已保存为此模型的新修订。'); onSaved();
    } catch (reason) { if (!controller.signal.aborted) reportFailure(reason, '恢复失败，请重新读取当前配置'); }
    finally { if (!controller.signal.aborted) setBusy(false); }
  }

  function inputs(index: number, generation: ModelGeneration, fields: readonly [NumericParameter, string][]) {
    return fields.map(([key, label]) => <label className="field" key={key} title={key}>{label}
      <input className="field-control" type="number" required max={key === 'seed' || key === 'top_k' ? Number.MAX_SAFE_INTEGER : undefined} step={['max_output_tokens', 'top_k', 'seed'].includes(key) ? '1' : 'any'}
        value={Number.isNaN(generation[key]) ? '' : generation[key]} disabled={busy}
        onChange={event => edit(index, { [key]: event.target.valueAsNumber })} />
    </label>);
  }

  const historyVisible = historyOpen && current !== null;
  return <PageLayout className="model-configuration" title={model.name}
    back={{ label: workspaceTitles.models, onClick: onBack }}
    help={<><p>管理此模型的档位、预算和采样参数。</p><p>选择此模型后，新受理的任务使用其当前修订。</p></>}
    actions={<div className="toolbar"><button className="control" type="button" disabled={!current} aria-expanded={historyVisible}
      aria-controls={historyVisible ? 'model-revisions' : undefined}
      onClick={() => setHistoryOpen(value => !value)}>{historyVisible ? '返回参数' : <><Icon name="history" />修订历史</>}</button>
      <button className="control" disabled={busy || dirty} onClick={() => setRefresh(value => value + 1)}>重新读取配置</button></div>}>
    <UnsavedChangesGuard dirty={dirty} busy={busy} title={model.name} registerNavigationGuard={registerNavigationGuard} />
    {error && !restore && <p className="error-banner" role="alert">{error}</p>}
    {notice && <p className="notice" role="status">{notice}</p>}
    {historyVisible && <section id="model-revisions" className="page-section model-configuration-history" aria-label="修订历史">
      <div className="help-label"><h2>保存记录</h2><HelpPopover label="修订历史说明">恢复会追加新修订，不覆盖历史记录。</HelpPopover></div>
      {dirty && <p className="notice">草稿已保留。恢复前请返回参数，保存或撤销修改。</p>}
      {historyError && <p className="error-banner" role="alert">{historyError}</p>}
      {historyLoading && <p role="status">正在读取修订历史。</p>}
      <ul className="model-revision-list">{history.map(item => <li key={item.revision}>
        <div><strong>修订 {item.revision}</strong>{item.revision === current.revision && <span className="status-pill">当前</span>}
          <p>{item.revision === current.revision ? `默认档位：${reasoningLabels[item.configuration.default_mode]}`
            : revisionSummary(item.configuration, current.configuration)}</p></div>
        <p className="muted">{item.modified_by} <time dateTime={item.created_at}>{formatProjectTime(item.created_at)}</time></p>
        {item.revision !== current.revision && <button className="control" disabled={busy || dirty}
          onClick={event => { restoreTrigger.current = event.currentTarget; setError(''); setRestore(item); }}>查看并恢复</button>}
      </li>)}</ul>
      {history.length > 0 && history.at(-1)!.revision > 1 && <button className="control" disabled={busy} onClick={() => {
        const controller = configurationRequest.current;
        if (!controller || controller.signal.aborted) return;
        setBusy(true); setHistoryError(''); void client.modelConfigurationHistory(model.model_ref, history.at(-1)!.revision)
          .then(items => { if (!controller.signal.aborted) {
            setHistory(previous => [...previous, ...items]); if (!items.length) setNotice('已到最早修订。');
          } })
          .catch(reason => { if (!controller.signal.aborted) reportFailure(reason, '读取历史失败', setHistoryError); })
          .finally(() => { if (!controller.signal.aborted) setBusy(false); });
      }}>读取更早修订</button>}
    </section>}
    {!historyVisible && model.capabilities && <dl className="model-capabilities" aria-label="已登记的模型能力">
      {model.context_length != null && <div><dt>上下文窗口</dt><dd>{model.context_length.toLocaleString('zh-CN')} Token</dd></div>}
      <div><dt>工具调用</dt><dd>{model.capabilities.tools ? '可用' : '未启用'}</dd></div>
      <div><dt>结构化输出</dt><dd>{model.capabilities.structured_output ? '可用' : '未启用'}</dd></div>
    </dl>}
    {busy && !current && <p className="empty-state" role="status">正在读取模型配置。</p>}
    {current && draft && <form hidden={historyVisible} onChange={() => setNotice('')} onSubmit={event => void save(event)}>
      <section className="page-section model-configuration-summary" aria-label="当前配置">
        <div><h2>当前修订 {current.revision}</h2><p className="muted">{formatProjectTime(current.created_at)}</p></div>
        <label className="field">默认档位<select className="field-control" value={draft.default_mode} disabled={busy} onChange={event => {
          const mode = draft.profiles.find(profile => profile.generation.mode === event.target.value)?.generation.mode;
          if (mode) setDraft({ ...draft, default_mode: mode });
        }}>{draft.profiles.filter(profile => profile.enabled).map(profile =>
          <option key={profile.generation.mode} value={profile.generation.mode}>{reasoningLabels[profile.generation.mode]}</option>)}</select></label>
      </section>
      <div className="model-profile-options" role="group" aria-label="选择要编辑的档位">
        {draft.profiles.map(profile => <button className="control model-profile-option" type="button"
          key={profile.generation.mode} aria-pressed={profile === selectedProfile} disabled={busy}
          onClick={() => setEditingMode(profile.generation.mode)} title={`${profile.generation.mode} · ${profile.enabled ? '已启用' : '未启用'}`}>
          <strong>{reasoningLabels[profile.generation.mode]}</strong>{!profile.enabled && <span>未启用</span>}
        </button>)}
      </div>
      {selectedProfile && <section className="page-section model-profile-editor" aria-label={`${reasoningLabels[selectedProfile.generation.mode]}档位参数`}>
        <div className="section-heading"><h2>{reasoningLabels[selectedProfile.generation.mode]}档位参数</h2>
          <label className="checkbox-field"><input type="checkbox" checked={selectedProfile.enabled}
            disabled={busy || draft.default_mode === selectedProfile.generation.mode}
            onChange={event => setDraft({ ...draft, profiles: draft.profiles.map((item, index) =>
              index === selectedIndex ? { ...item, enabled: event.target.checked } : item) })} />启用此档位</label></div>
        <div className="model-editor-columns"><fieldset disabled={busy}><legend className="help-label">生成预算<HelpPopover label="生成预算说明">思考与正文共用总输出预算，独立的思考 Token 上限不可配置。</HelpPopover></legend><div className="model-parameter-fields">
          {inputs(selectedIndex, selectedProfile.generation, budgetFields)}
        </div></fieldset>
        <fieldset disabled={busy}><legend>采样策略</legend><div className="model-parameter-fields">
          {inputs(selectedIndex, selectedProfile.generation, samplingFields)}
        </div></fieldset></div>
        <details className="quiet-disclosure"><summary>高级采样参数<Icon name="expand" /></summary><div className="model-parameter-fields">
          {inputs(selectedIndex, selectedProfile.generation, advancedFields)}
        </div>{model.capabilities?.preserve_thinking && <label className="checkbox-field"><input type="checkbox" checked={selectedProfile.generation.preserve_thinking} disabled={busy}
          onChange={event => edit(selectedIndex, { preserve_thinking: event.target.checked })} />保留内部续推材料</label>}</details>
      </section>}
      <div className="model-configuration-actions"><span className="muted">{dirty ? '有未保存的修改' : '与当前修订一致'}</span>
        <div className="toolbar"><button className="control" type="button" disabled={busy || !dirty}
          onClick={() => { setDraft(current.configuration); setRestore(null); }}>撤销未保存修改</button>
          <button className="control control--primary" type="submit" disabled={busy || !dirty}>保存配置</button></div>
      </div>
    </form>}
    <dialog ref={restoreDialog} className="confirmation-dialog model-restore-dialog" aria-label="恢复模型配置"
      onCancel={event => { event.preventDefault(); if (!busy) setRestore(null); }}
      onClose={() => { if (!busy) setRestore(null); }}>
      {restore && <><h2>恢复修订 {restore.revision}</h2>
        <p>默认档位：{reasoningLabels[restore.configuration.default_mode]}。确认后将以这些参数追加新修订，后续新任务生效。</p>
        {error && <p className="error-banner" role="alert">{error}</p>}
        <div className="model-restore-comparison" role="region" aria-label="修订参数对比" tabIndex={0}><table>
          <caption>粗体标出此修订中各档位取值不同的参数。</caption><thead><tr><th scope="col">参数</th>{restore.configuration.profiles.map(profile =>
          <th scope="col" key={profile.generation.mode}>{reasoningLabels[profile.generation.mode]}</th>)}</tr></thead><tbody>
          <tr data-varies={new Set(restore.configuration.profiles.map(profile => profile.enabled)).size > 1 || undefined}>
            <th scope="row">启用</th>{restore.configuration.profiles.map(profile =>
            <td key={profile.generation.mode}>{profile.enabled ? '是' : '否'}</td>)}</tr>
          {numericFields.map(([key, label]) => <tr key={key}
            data-varies={new Set(restore.configuration.profiles.map(profile => profile.generation[key])).size > 1 || undefined}>
            <th scope="row" title={key}>{label}</th>
            {restore.configuration.profiles.map(profile => <td key={profile.generation.mode}>{profile.generation[key]}</td>)}
          </tr>)}
          <tr data-varies={new Set(restore.configuration.profiles.map(profile => profile.generation.preserve_thinking)).size > 1 || undefined}>
            <th scope="row">保留内部续推材料</th>{restore.configuration.profiles.map(profile =>
            <td key={profile.generation.mode}>{profile.generation.preserve_thinking ? '是' : '否'}</td>)}</tr>
        </tbody></table></div>
        <div className="toolbar"><button className="control" autoFocus disabled={busy} onClick={() => setRestore(null)}>取消</button>
          <button className="control control--primary" disabled={busy} onClick={() => void restoreRevision()}>恢复为新修订</button></div>
      </>}
    </dialog>
  </PageLayout>;
}
