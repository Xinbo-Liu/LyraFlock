/** 展示依赖状态、采用的结果和缺项，只向用户提供服务端允许的操作。 */
import type { CollaborationControl, CollaborationDetail, CollaborationNode, CollaborationView } from '../api/client';
import { explain, groupLabels, stepLabels } from './plan';

type Decision = CollaborationControl['action'];
type Props = {
  detail?: CollaborationDetail;
  group: CollaborationView; busy: boolean; onControl: (group: CollaborationView, action: Decision, node?: CollaborationNode) => void;
  onOpen: (task: string, round: number, question: boolean) => void;
};
export const groupLabelLimit = 62;
const buttons: Record<Decision, string> = {
  recheck: '重新核对', stop: '停止整组', stop_step: '停止此项', retry: '重新执行', skip: '缩小范围', resume: '核实原操作', revise: '调整此步'
};

export function GroupBoard({ group, detail, busy, onControl, onOpen }: Props) {
  const index = (key: string) => group.plan.steps.findIndex(step => step.key === key) + 1;
  const missing = (keys: string[]) => keys.map(key => '步骤 ' + index(key)).join('、');
  const drafts = !busy && !group.interruption && detail?.conversation_id === group.conversation_id &&
    detail.group_ref === group.group_ref && detail.revision === group.revision ? detail.drafts : undefined;
  return <article className="coop-board">
    <header>
      <span className={'coop-status ' + group.state}>{groupLabels[group.state]}</span>
      <small>{group.plan.mode === 'auto' ? '自动协作' : '手动编排'} · 修订 {group.revision}</small>
      {group.can_stop && <button type="button" className="control control--quiet control--danger" disabled={busy}
        onClick={() => onControl(group, 'stop')}>停止整组</button>}
    </header>
    {group.plan.goal.length > groupLabelLimit && <h3>{group.plan.goal}</h3>}
    {group.interruption && <div className="coop-partial" role="status">
      {group.interruption === 'grant_expired' ? '本组的执行授权已到期。'
        : group.interruption === 'membership_revoked' ? '账号或组织权限发生了变化。' : '暂时无法核对原任务的执行状态。'}
      已保留已受理的任务和分工。请在服务和授权恢复后核对进度。
      <button type="button" className="control control--primary" disabled={busy} onClick={() => onControl(group, 'recheck')}>重新核对</button>
    </div>}
    {Boolean(group.missing?.length) && <p className="coop-partial" role="note">
      以下内容缺失，汇总结论仅覆盖已完成部分。{group.missing!.map(key => <span key={key}>
        步骤 {index(key)} · {group.plan.steps[index(key) - 1]?.goal}
      </span>)}
    </p>}
    {drafts?.map(draft => <section key={draft.key} className="coop-step" aria-label="受限草稿">
      <header><strong>步骤 {index(draft.key)} · 受限草稿</strong><small>仅供核对</small></header>
      <p className="coop-partial">待补或待核对
        {draft.missing.map(key => <span key={key}>步骤 {index(key)} · {group.plan.steps[index(key) - 1].goal}</span>)}
        缺少上述依据，无法确认「{group.plan.steps[index(draft.key) - 1].goal}」的完整结论。
      </p>
      {Object.entries(draft.sources).map(([key, text]) => {
        const source = group.nodes.find(node => node.key === key);
        return source?.state === 'completed' && <div key={key} className="coop-draft-source">
          <strong>步骤 {index(key)} · {source.agent.name} v{source.agent.version}</strong>
          <small>原任务 {source.task_ref} · 第 {source.round_number} 轮 · 修订 {source.task_revision}</small>
          <p>{text}</p>
        </div>;
      })}
    </section>)}
    <ol>
      {group.nodes.map((node, position) => {
        const step = group.plan.steps[position];
        const note = explain(node);
        const unavailable = node.reason === 'authorization_revoked' || node.reason === 'collaboration_input_unavailable';
        const waitingLabel = node.reason === 'authorization_revoked' ? '等待权限恢复' : '等待资料恢复';
        const actions = node.actions ?? [];
        const primary = node.state === 'failed' && actions.includes('revise') ? 'revise'
          : actions.includes('resume') ? 'resume' : undefined;
        const remaining = actions.filter(action => action !== primary);
        const option = (action: Decision) => <button key={action} type="button" disabled={busy}
          className={action === primary ? 'control control--primary' : action === 'stop_step' ? 'control control--quiet control--danger' : 'control'}
          onClick={() => onControl(group, action, node)}>{buttons[action]}</button>;
        return <li className="coop-step" key={node.key}>
          <header><span className="coop-number">{position + 1}</span>
            <strong>{node.agent.name}</strong><small>v{node.agent.version}{(node.attempt ?? 0) > 1 && ` · 第 ${node.attempt} 次`}</small>
            <span className={'coop-status ' + node.state}>
              {unavailable && node.state === 'waiting' ? waitingLabel : stepLabels[node.state ?? 'pending']}
            </span>
          </header>
          <p>{step.goal}</p>
          <small>{step.required === false ? '可选' : '必须完成'}{step.needs?.length ? ' · 前置为' + missing(step.needs) : ' · 可独立开始'}</small>
          {node.partial && <p className="coop-partial">本步仅采用可用内容，缺少{node.omissions?.join('、') || missing(node.missing ?? [])}。</p>}
          {note && <p className="coop-note">{note}</p>}
          {Boolean(node.adopted?.length) && <details className="coop-options">
            <summary>采用的结果 · {node.adopted!.length}</summary>
            {node.adopted!.map(item => <div className="coop-receipt" key={item.task_ref}>
              <button type="button" className="control control--quiet" onClick={() => onOpen(item.task_ref, item.round_number, false)}>
                {group.nodes.find(source => source.task_ref === item.task_ref)?.agent.name ?? '历史任务'}
                · 第 {item.round_number} 轮 · 修订 {item.revision}
              </button>
              <details><summary>校验值</summary>SHA-256 <code>{item.digest}</code></details>
            </div>)}
          </details>}
          <div className="coop-line coop-actions">
            {primary && option(primary)}
            {node.task_ref && !unavailable && <button type="button" className={!group.interruption && (node.state === 'waiting' || (node.state === 'failed' && !primary))
              ? 'control control--primary' : 'control'}
              onClick={() => onOpen(node.task_ref!, node.round_number ?? 1, node.state === 'waiting')}>
              {node.state === 'waiting' ? '前往补答' : node.state === 'completed' ? '查看结果' : '查看任务'}
            </button>}
            {remaining.length > 1 || remaining.includes('stop_step') ? <details className="coop-more">
              <summary className="disclosure-trigger">更多操作</summary>
              <div className="coop-line">{remaining.map(option)}</div>
            </details> : remaining.map(option)}
          </div>
        </li>;
      })}
    </ol>
  </article>;
}

export const decisions: Record<Decision, [string, string, string]> = {
  recheck: ['重新核对原协作？', '使用当前账号重新授权。系统会检查已受理的任务，继续未启动的步骤或尚未完成的停止操作。', '核对并继续'],
  stop: ['停止整组协作？', '尚未开始的步骤将取消，已完成的结果保留。请另行核对已派发的外部操作。', '确认停止'],
  stop_step: ['停止此项？', '独立步骤继续执行。等待本步结果的任务会暂停。', '停止此项'],
  retry: ['重新执行此步？', '本步和依赖它的后续任务会重新执行，未受影响的成果继续沿用。请先确认可以安全地再次执行原操作。', '重新执行'],
  skip: ['确认缩小交付范围？', '跳过此步，允许后续任务在缺少这项内容时继续。交付结果会注明缺项。', '确认缺项并继续'],
  resume: ['已核实原操作？', '请先查看原服务记录，核对操作是否生效。确认后仅解除锁定，后续操作由你决定。', '已核实结果'],
  revise: ['调整分支', '保存后只重新执行此步与它的后续任务。其他已完成结果保持不变。', '保存并执行']
};
