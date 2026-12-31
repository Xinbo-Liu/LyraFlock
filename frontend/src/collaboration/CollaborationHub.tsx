/** 按当前账号和会话管理协作草稿、预览、受理和分支操作。 */
import { useEffect, useRef, useState } from 'react';
import { HelpPopover } from '../shared/HelpPopover';
import { createPortal } from 'react-dom';
import { prepareAttachmentSelection } from '../api/attachmentFiles';
import { newMessageKey, type AgentCard, type AgentCatalog, type AgentChoice, type BusinessWorkbenchApiClient,
  type CollaborationControl, type CollaborationNode, type CollaborationPlan, type CollaborationView, type PlanningResult } from '../api/client';
import { requestFailureMessage } from '../api/responseErrors';
import type { StagedFile } from '../chat/ChatAttachments';
import { Icon } from '../shared/Icon';
import { publishWorkbenchChange } from '../shared/workbenchChanges';
import { autoGoal, AutoPlanForm, initialOptions, PlanningQuestion, planIssue } from './AutoPlanForm';
import { decisions, GroupBoard, groupLabelLimit } from './GroupBoard';
import { StepEditor } from './StepEditor';
import { attachmentRef, groupLabels, newStep, operationId, prepareSteps, previewKey, validPlan,
  type DraftStep, type Resources } from './plan';
import { useGroups } from './useGroups';
import './Collaboration.css';

type Props = {
  client: BusinessWorkbenchApiClient; conversationId: string; open: boolean; onClose: () => void;
  mode?: AgentCatalog['collaboration_mode'];
  cards: AgentCard[]; selected?: AgentChoice | null; resources: Resources; input: string;
  onOpen: (task: string, round: number, question: boolean) => void;
  onCreated: (conversationId: string) => void; onChanged: (items: CollaborationView[]) => void; onWaiting: (value: boolean) => void;
};
type Action = { group: CollaborationView; action: CollaborationControl['action']; node?: CollaborationNode; edit?: DraftStep };

function needsAttention(group: CollaborationView) {
  return Boolean(group.interruption) || group.state === 'waiting' ||
    group.nodes.some(node => node.state === 'failed' || node.state === 'waiting');
}

export function CollaborationHub(props: Props) {
  const { client, conversationId, open, onClose, cards, selected, resources, input } = props;
  const generation = client.sessionGeneration;
  const host = useRef<HTMLDialogElement>(null);
  const [tab, setTab] = useState<'plan' | 'history' | 'auto' | null>(null);
  const [options, setOptions] = useState(initialOptions);
  const planning = useRef<{ id: string; body: string } | null>(null);
  const [focus, setFocus] = useState('');
  const [editing, setEditing] = useState<Action>();
  const [goal, setGoal] = useState<string>();
  const [draft, setDraft] = useState<DraftStep[]>();
  const [autoPreview, setAutoPreview] = useState<string>();
  const [added, setAdded] = useState<StagedFile[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | { result: PlanningResult; participants: AgentChoice[] }>('');
  const pendingChat = useRef(conversationId);
  const files = useRef(new Map<string, string>());
  const operation = useRef<{ id: string; body: string } | null>(null);
  const write = useRef<AbortController | null>(null);
  const showBoard = open && !editing && (!tab || tab === 'history' || props.mode === 'paused');
  const history = useGroups(client, conversationId, open, focus, showBoard, props.onChanged);
  const available = cards.filter(item => item.can_use && item.published_version && item.published_profile
    && item.published_profile.collaboration !== 'off'
    && (resources.knowledge || !item.published_profile.capabilities?.includes('knowledge')));
  const automatic = available.filter(item => item.published_profile?.collaboration === 'auto');
  const current = available.find(item => item.agent_id === selected?.agent_id) ?? available[0];
  const title = goal ?? input.slice(0, 2400);
  const steps = draft ?? (current ? [newStep([], current, title)] : []);
  const chosen = history.groups.find(group => group.group_ref === focus) ?? history.groups[0];
  const paused = props.mode === 'paused';
  const canPlan = !paused && props.mode !== 'manual';
  const section = paused ? 'history' : tab === 'auto' && !canPlan ? 'plan'
    : tab ?? (chosen || !history.ready && !history.error ? 'history' : 'plan');
  const auto = !editing && section === 'auto';
  const objective = auto || options.inPlan ? autoGoal(title, options) : title.trim();
  const all = { ...resources, files: [...resources.files, ...added] };
  const unchangedPreview = section === 'plan' && autoPreview !== undefined && autoPreview === previewKey(objective, steps, key => {
    const file = all.files.find(item => item.key === key);
    return file && attachmentRef(pendingChat.current, file, files.current);
  });
  const waiting = history.groups.some(needsAttention);
  const needsAnswer = Boolean(!editing && (section === 'auto' || options.inPlan) && options.question && !options.answer?.trim());
  const { onWaiting } = props;
  useEffect(() => onWaiting(waiting), [waiting, onWaiting]);
  useEffect(() => () => write.current?.abort(), []);
  useEffect(() => {
    const dialog = host.current;
    if (!dialog) return;
    if (open && !dialog.open) dialog.showModal();
    if (!open && dialog.open) dialog.close();
  }, [open]);

  function close() {
    if (!busy) { setEditing(undefined); setError(''); onClose(); }
  }
  function select(next: 'plan' | 'history' | 'auto') {
    setError(''); setEditing(undefined); setTab(next);
  }
  function change(step: DraftStep) {
    if (editing) setEditing({ ...editing, edit: step });
    else { setTab('plan'); setDraft(steps.map(old => old.key === step.key ? step : old)); }
  }
  function addFiles(step: DraftStep, list: File[]) {
    const selection = prepareAttachmentSelection(list, (step.fileKeys?.length ?? 0) + (step.attachment_refs?.length ?? 0));
    if (selection.issue) { setError(selection.issue.message); return; }
    const extra = selection.files.map(file => ({ file, key: newMessageKey() }));
    setAdded(old => [...old, ...extra]); setError('');
    change({ ...step, fileKeys: [...(step.fileKeys ?? []), ...extra.map(file => file.key)] });
  }
  function editor(step: DraftStep, list: DraftStep[], removable: boolean) {
    const agents = editing?.group.plan.mode === 'auto' ? automatic : available;
    return <StepEditor step={step} key={step.key} steps={list} agents={agents} resources={all}
      sources={history.sources} more={() => void history.more('sources')} onChange={change}
      onFiles={files => addFiles(step, files)}
      onRemove={!removable ? undefined : () => setDraft(steps.filter(other => other.key !== step.key)
        .map(other => ({ ...other, needs: other.needs?.filter(key => key !== step.key) })))} />;
  }
  function addPlanningFiles(list: File[]) {
    const selection = prepareAttachmentSelection(list, options.fileKeys.length);
    if (selection.issue) { setError(selection.issue.message); return; }
    const extra = selection.files.map(file => ({ file, key: newMessageKey() }));
    setAdded(old => [...old, ...extra]); setError('');
    setOptions({ ...options, fileKeys: [...options.fileKeys, ...extra.map(file => file.key)] });
  }
  function decide(group: CollaborationView, action: CollaborationControl['action'], node?: CollaborationNode) {
    setError('');
    setEditing({ group, action, node, edit: action === 'revise' ? group.plan.steps.find(step => step.key === node?.key) : undefined });
  }
  async function submit() {
    if (write.current) return;
    const issue = editing ? '' : !title.trim() ? '请输入希望交付的成果。'
      : needsAnswer ? '请先回答规划问题。'
      : objective.length > 2400 ? '请将目标和补充内容精简到 2400 字以内。'
      : !auto ? validPlan(title, steps, available)
      : options.fixed ? validPlan(title, steps, automatic) : '';
    if (issue) { setError(issue); return; }
    const request = new AbortController();
    const { signal } = request;
    const valid = () => !signal.aborted && generation === client.sessionGeneration;
    write.current = request;
    setBusy(true); setError('');
    try {
      if (!pendingChat.current) {
        const created = await client.createConversation({});
        if (!valid()) return;
        pendingChat.current = created.conversation_id;
      }
      const id = pendingChat.current;
      let next: CollaborationView;
      if (editing) {
        const { action, edit, node, group } = editing;
        const replacement = edit ? (await prepareSteps(client, id, [edit], all.files, files.current, signal))[0] : undefined;
        if (!valid()) return;
        next = await client.controlCollaboration(id, group.group_ref, {
          expected_revision: group.revision, step_key: node?.key, action, replacement,
          confirm_partial: action === 'skip', confirm_checked: action === 'resume'
        }, signal);
      } else if (auto) {
        const [inputFiles, ...fixed] = await prepareSteps(client, id, [
          { ...newStep([], automatic[0]), fileKeys: options.fileKeys }, ...(options.fixed ? steps : [])
        ], all.files, files.current, signal);
        if (!valid()) return;
        const command = { goal: objective, participants: options.participants, execute: options.execute, fixed,
          attachment_refs: inputFiles.attachment_refs, sources: options.sources,
          knowledge: options.knowledge ? resources.knowledge : undefined,
          model_profile: options.model ? resources.model : undefined };
        const body = JSON.stringify(command);
        if (planning.current?.body !== body) planning.current = { body, id: operationId() };
        const result = await client.planCollaboration(id, { ...command, operation_id: planning.current.id }, signal);
        if (!valid()) return;
        planning.current = null;
        if (result.status === 'clarification' && result.question) {
          setGoal(objective); setOptions({ ...options, question: result.question, answer: '', inPlan: false });
          host.current?.querySelector('.coop-content')?.scrollTo?.(0, 0);
          return;
        }
        if (!result.group) {
          setGoal(title.trim());
          if (result.plan) {
            // 问答与原目标分别编辑，对外提交时只合并一次。
            setOptions({ ...options, inPlan: Boolean(options.question) });
            setAutoPreview(result.plan.mode === 'auto' ? previewKey(result.plan.goal, result.plan.steps) : undefined);
            setDraft(result.plan.steps);
            select('plan');
          } else setError({ result, participants: command.participants });
          return;
        }
        next = result.group;
      } else {
        const ready = await prepareSteps(client, id, steps, all.files, files.current, signal);
        if (!valid()) return;
        const original = autoPreview !== undefined && autoPreview === previewKey(objective, ready);
        if (original) {
          const error = canPlan ? validPlan(objective, ready, automatic) : '自动协作已停用，请调整分工后按手动方式提交。';
          if (error) { setError(error); return; }
        }
        const command: CollaborationPlan = { mode: original ? 'auto' : 'manual', goal: objective, steps: ready };
        const body = JSON.stringify(command);
        if (operation.current?.body !== body) operation.current = { id: operationId(), body };
        next = await client.startCollaboration(id, { ...command, operation_id: operation.current.id }, signal);
      }
      if (!valid() || next.conversation_id !== id) return;
      if (!editing) {
        operation.current = null; setAutoPreview(undefined); setOptions(initialOptions); setAdded([]); setDraft(undefined); setGoal('');
      }
      history.accept(next);
      select('history'); setFocus(next.group_ref);
      publishWorkbenchChange({ kind: 'tasks_changed', account: client.sessionAccount, conversationId: id });
      if (!conversationId) props.onCreated(id);
      else props.onChanged([next]);
    } catch (reason) {
      if (valid()) {
        setError(requestFailureMessage(reason, '请求结果尚未确认。可重新读取协作记录，或使用相同计划重试。'));
        history.refresh();
      }
    } finally {
      if (valid()) { setBusy(false); write.current = null; }
    }
  }

  return createPortal(<dialog className="coop-dialog" ref={host} aria-label="多智能体协作"
    onCancel={event => { event.preventDefault(); close(); }}>
    <header className="coop-top">
      <div className="help-label"><h2>多智能体协作</h2>
        {section !== 'history' && !editing && <HelpPopover label="协作说明">
          {section === 'auto' ? <>
            <p>不指定参与者时按能力匹配。指定后仅由选中的智能体参与，一次最多规划 6 步。</p>
            <p>规划时根据文件名分工，执行时按权限读取原件。使用外部工具需在手动步骤中明确选择。</p>
            <p>取消直接执行后，可以先查看和调整计划。</p>
          </> : <p>手动编排时，协作目标用来识别这组任务。每一步单独说明要求，选择附件和前置步骤。未选前置步骤时可以并行开始。</p>}
          <p>协作不会改动普通对话的草稿。</p>
        </HelpPopover>}
      </div>
      <button type="button" className="control control--quiet control--icon" disabled={busy}
        onClick={close} aria-label="关闭协作"><Icon name="close"/></button>
    </header>
    <nav className="coop-tabs" aria-label="协作方式">
      {!paused && <button type="button" aria-pressed={section === 'plan'} disabled={busy} onClick={() => select('plan')}>手动编排</button>}
      {canPlan && <button type="button" aria-pressed={section === 'auto'} disabled={busy} onClick={() => select('auto')}>自动协作</button>}
      {conversationId && <button type="button" aria-pressed={section === 'history'} disabled={busy}
        onClick={() => select('history')}>协作记录{history.groups.length > 0 && ' · ' + history.groups.length}</button>}
    </nav>
    {open && !editing && section === 'history' && history.ready && chosen && <div className="coop-line coop-history-picker">
      <select className="field-control" aria-label="选择协作组" value={chosen.group_ref}
        onChange={event => setFocus(event.target.value)}>
        {history.groups.map(item => <option key={item.group_ref} value={item.group_ref}>
          {item.group_ref !== chosen.group_ref && groupLabels[item.state] + ' · '}{item.plan.goal.slice(0, groupLabelLimit)}{item.plan.goal.length > groupLabelLimit && '…'}
        </option>)}
      </select>
      {history.earlier && <button type="button" className="control" disabled={history.busy}
        onClick={() => void history.more('groups')}>更早记录</button>}
      <button type="button" className="control control--icon" title="刷新进度" aria-label="刷新进度"
        onClick={history.refresh}><Icon name="refresh"/></button>
    </div>}
    {open && <div className="coop-content" key={editing ? 'action' : section === 'history' ? chosen?.group_ref : section}>
      {paused && <p className="coop-alert" role="status">新协作已暂停，仍可查看、处理或停止已有协作。</p>}
      {history.error && <div className="coop-alert" role="alert">{history.error}
        <button type="button" className="control" onClick={history.refresh}>重新加载</button></div>}
      {editing ? <div className="coop-decision">
        <h3>{decisions[editing.action][0]}</h3>
        <p>{decisions[editing.action][1]}</p>
        {editing.node && <small>{editing.node.agent.name} · 第 {editing.node.attempt} 次</small>}
        {editing.edit ? editor(editing.edit, editing.group.plan.steps.map(step => step.key === editing.edit?.key ? editing.edit : step), false)
          : <p>{editing.group.plan.steps.find(step => step.key === editing.node?.key)?.goal ?? editing.group.plan.goal}</p>}
        {history.groups.find(group => group.group_ref === editing.group.group_ref)?.revision !== editing.group.revision &&
          <p className="coop-alert" role="alert">协作状态已变化，请返回记录确认后再操作。</p>}
      </div> : section === 'history' ? <>
        {!history.ready ? <p role="status">读取协作记录…</p> : !chosen ? <p>当前对话还没有协作任务。</p> :
          <GroupBoard group={chosen} detail={history.detail} busy={busy} onControl={decide} onOpen={(task, round, question) => {
            close(); props.onOpen(task, round, question);
          }}/>}
      </> : section === 'auto' ? <AutoPlanForm title={title} onTitle={setGoal} options={options}
        setOptions={setOptions} agents={automatic} sources={history.sources} more={() => void history.more('sources')}
        busy={busy} fixedCount={draft?.length ?? 0} resources={all} addFiles={addPlanningFiles}/>
        : <fieldset className="coop-form" disabled={busy}>
        {autoPreview && <small>{unchangedPreview ? '原样开始将按协作目标自动执行。修改计划后将按手动分工执行。'
          : '已改为手动分工。请在各步任务中写明要求，包括最终交付方式。'}</small>}
        <label>协作目标<textarea className="field-control" aria-label="协作目标" rows={2} maxLength={2400} value={title}
          placeholder="例如，汇总三份材料，给团队写一份对比报告" onChange={event => {
            setGoal(event.target.value); setDraft(steps); setTab('plan');
          }} /></label>
        {options.inPlan && <PlanningQuestion options={options} setOptions={setOptions} />}
        {!current && <p className="coop-alert">暂时没有可参与协作的智能体，请先检查发布状态与权限。</p>}
        {steps.map(step => editor(step, steps, steps.length > 1))}
        <div className="coop-line">
          <button type="button" className="control" disabled={!current || steps.length >= 8}
            onClick={() => { setTab('plan'); setDraft([...steps, newStep(steps, current)]); }}>
            <Icon name="add"/>添加步骤</button>
          <button type="button" className="control" disabled={!current || !steps.length || steps.length >= 8}
            onClick={() => {
              const report = available.find(card => card.agent_id === 'report') ?? current;
              const used = new Set(steps.flatMap(step => step.needs ?? []));
              setTab('plan'); setDraft([...steps, { ...newStep(steps, report, title || '根据前置结果整理汇总报告'),
                needs: steps.filter(step => !used.has(step.key)).map(step => step.key) }]);
            }}>添加汇总</button><small>{steps.length} / 8 步 · 最多 4 层</small>
        </div>
      </fieldset>}
    </div>}
    {error && <div role="alert" className="coop-alert">
      {typeof error === 'string' ? error : planIssue(error.result, error.participants, automatic)}
    </div>}
    <footer className="coop-footer">
      {!busy && !editing && section === 'auto' && <label className="coop-execute">
        <input type="checkbox" checked={options.execute}
          onChange={event => setOptions({ ...options, execute: event.target.checked })}/>校验通过后直接执行
      </label>}
      {busy ? <small role="status">正在提交，请稍候…</small>
        : section === 'history' && chosen?.state === 'running' && <small>关闭窗口后，后台任务会继续执行。</small>}
      {editing && <button type="button" className="control" disabled={busy}
        onClick={() => select('history')}>返回记录</button>}
      {section === 'history' && !editing ? !paused && <button type="button"
        className={chosen ? 'control' : 'control control--primary'} onClick={() => select('plan')}><Icon name="add"/>新建协作</button>
        : <button className={editing?.action === 'stop' || editing?.action === 'stop_step' ? 'control control--danger' : 'control control--primary'}
          type="button" disabled={busy || needsAnswer || !editing && !current || section === 'auto' && !automatic.length ||
          Boolean(editing && history.groups.find(group => group.group_ref === editing.group.group_ref)?.revision !== editing.group.revision)}
          onClick={() => void submit()}>{editing ? decisions[editing.action][2]
            : section === 'auto' ? options.execute ? '生成并执行' : '仅生成计划' : '开始协作'}<Icon name="arrow"/></button>}
    </footer>
  </dialog>, document.body);
}
