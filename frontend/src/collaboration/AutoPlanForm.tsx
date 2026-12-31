/** 设置自动协作候选人、必要输入、手工前置步骤和执行前预览。 */
import { reasoningLabels } from '../shared/reasoning';
import { useRef } from 'react';
import { attachmentFileAccept } from '../api/attachmentFiles';
import type { AgentCard, AgentChoice, PlanningRequest, PlanningResult, ResultVersion, TaskList } from '../api/client';
import { AgentMark } from '../shared/AgentMark';
import { Icon } from '../shared/Icon';
import { choiceFor, scopeNames } from '../agents/useAgentWorkspace';
import { fileName, version, type Resources } from './plan';

export type AutoOptions = {
  participants: AgentChoice[]; fileKeys: string[]; sources: ResultVersion[]; fixed: boolean;
  knowledge: boolean; model: boolean; execute: boolean; question?: string; answer?: string; inPlan?: boolean;
};
export const initialOptions: AutoOptions = {
  participants: [], fileKeys: [], sources: [], fixed: false, knowledge: false, model: false, execute: true
};
const planIssues: Record<NonNullable<PlanningResult['reason']>, string> = {
  agent_knowledge_denied: '无法使用所选资料。请调整资料范围或更换参与者，也可以改为手动编排。',
  agent_changed: '智能体或权限已变化，请重新选择。', model_changed: '模型配置已更新，请核对所选档位。',
  model_unavailable: '暂时无法调用规划模型，可以手动安排步骤。', planning_unknown: '原调用结果尚不明确，未自动重试。',
  plan_invalid: '模型没有给出可验证的计划，可以改用手动编排。', no_candidates: '没有可用的自动协作智能体。',
  missing_information: '请补充完成任务所需的信息。', plan_too_large: '候选人或规划材料超出容量。请指定参与者或减少输入后重试。'
};

export function planIssue(result: PlanningResult, participants: AgentChoice[], agents: AgentCard[]) {
  const message = result.reason && planIssues[result.reason] || '无法得到有效计划，请手动编排。';
  const number = result.step_number;
  if (!number || !Number.isInteger(number) || number < 1 || number > 6) return message;
  const choice = result.participant_number && participants[result.participant_number - 1];
  const name = choice && agents.find(item => item.can_use && item.agent_id === choice.agent_id
    && item.published_version === choice.version)?.published_profile?.name;
  return `第 ${number} 步${name ? `（${name}）` : ''}${message}`;
}

export function autoGoal(goal: string, options: AutoOptions): PlanningRequest['goal'] {
  return options.question ? goal.trim() + '\n补充问题：' + options.question + '\n用户补充：' + (options.answer ?? '').trim() : goal.trim();
}

type Props = {
  title: string; onTitle: (value: string) => void; options: AutoOptions; setOptions: (options: AutoOptions) => void;
  agents: AgentCard[]; sources: TaskList; more: () => void; busy: boolean; fixedCount: number;
  resources: Resources; addFiles: (files: File[]) => void;
};

export function PlanningQuestion({ options, setOptions }: Pick<Props, 'options' | 'setOptions'>) {
  if (!options.question) return null;
  return <label className="coop-clarify" role="status">{options.question}
    <textarea aria-label="补充规划信息" className="field-control" rows={1} value={options.answer ?? ''}
      placeholder="补充信息后继续规划" maxLength={1500} onChange={event => setOptions({ ...options, answer: event.target.value })}/>
  </label>;
}

export function AutoPlanForm({ title, onTitle, options, setOptions, agents, resources, sources, more, busy,
  fixedCount, addFiles }: Props) {
  const upload = useRef<HTMLInputElement>(null);
  const change = (patch: Partial<AutoOptions>) => setOptions({ ...options, ...patch });
  const sharedVersion = agents.length > 1 && agents.every(agent =>
    agent.scope === agents[0].scope && agent.published_version === agents[0].published_version);
  const completed = sources.items.filter(task => task.state === 'completed');
  return <fieldset className="coop-form coop-auto" disabled={busy}>
    <label>希望交付什么？
      <textarea className="field-control" aria-label="自动协作目标" rows={2} maxLength={2400} value={title}
        placeholder="例如，核对附件里的产品数据和会议纪要，汇总成一页团队简报。"
        onChange={event => onTitle(event.target.value)}/>
    </label>
    <PlanningQuestion options={options} setOptions={setOptions} />
    <section className="coop-step">
      <h3>指定参与者 <small>不选则自动匹配 · 最多 6 位</small></h3>
      {sharedVersion && <p>{scopeNames[agents[0].scope]} · 全部为 v{agents[0].published_version}</p>}
      <div className="coop-people">
        {agents.map(item => {
          const checked = options.participants.some(choice => choice.agent_id === item.agent_id && choice.version === item.published_version);
          return <label key={item.agent_id}>
            <input type="checkbox" checked={checked} disabled={!checked && options.participants.length >= 6}
              onChange={() => {
                const rest = options.participants.filter(choice => choice.agent_id !== item.agent_id);
                change({ participants: checked ? rest : [...rest, choiceFor(item)] });
              }}/>
            <AgentMark index={item.published_profile?.icon ?? 0} />
            <span>{item.published_profile?.name}{!sharedVersion && <small>{scopeNames[item.scope]} · v{item.published_version}</small>}</span>
          </label>;
        })}
      </div>
      {options.participants.length > 0 && <button type="button" className="control control--quiet"
        onClick={() => change({ participants: [] })}>恢复自动匹配</button>}
      {!agents.length && <p className="coop-alert">没有开放自动协作的可用智能体。</p>}
    </section>
    <section className="coop-step">
      <h3>可用材料</h3>
      {resources.files.map(file => <label key={file.key}><input type="checkbox"
        checked={options.fileKeys.includes(file.key)} onChange={event => change({
          fileKeys: event.target.checked ? [...options.fileKeys, file.key] : options.fileKeys.filter(key => key !== file.key)
        })}/>{fileName(file)}</label>)}
      <div className="coop-line">
        <input hidden type="file" ref={upload} multiple accept={attachmentFileAccept} aria-label="添加协作附件"
          onChange={event => {
            const list = Array.from(event.target.files ?? []); event.target.value = '';
            if (list.length) addFiles(list);
          }}/>
        <button type="button" className="control" onClick={() => upload.current?.click()}><Icon name="upload"/>添加文件</button>
        {resources.knowledge && <label><input type="checkbox" checked={options.knowledge}
          onChange={event => change({ knowledge: event.target.checked })}/>使用当前知识设置</label>}
      </div>
      {Boolean(completed.length || sources.next_before_task_ref) && <details className="coop-options">
        <summary><Icon name="reference"/>本会话已完成结果 · 已选 {options.sources.length}</summary>
        {completed.map(task => {
          const selected = options.sources.some(item => item.task_ref === task.task_ref && item.revision === task.revision);
          return <label key={task.task_ref}>
            <input type="checkbox" disabled={!selected && options.sources.length >= 8}
              checked={selected} onChange={() => {
                const rest = options.sources.filter(item => item.task_ref !== task.task_ref);
                change({ sources: selected ? rest : [...rest, version(task)] });
              }}/>
            {task.goal} · 第 {task.round_number} 轮 · 修订 {task.revision}
          </label>;
        })}
        {sources.next_before_task_ref && <button type="button" className="control" onClick={more}>载入更早结果</button>}
      </details>}
    </section>
    {(fixedCount > 0 || resources.model) && <section className="coop-step">
      <h3>执行偏好 <small>最多 6 步</small></h3>
      {fixedCount > 0 && <label><input type="checkbox" checked={options.fixed}
        disabled={!options.fixed && fixedCount > 5}
        onChange={event => change({ fixed: event.target.checked })}/>
        保留手动编排的 {fixedCount} 步及其依赖{fixedCount > 5 && '（最多 5 步）'}</label>}
      {resources.model && <label><input type="checkbox" checked={options.model}
        onChange={event => change({ model: event.target.checked })}/>使用当前模型档位 · {reasoningLabels[resources.model.mode]}</label>}
    </section>}
  </fieldset>;
}
