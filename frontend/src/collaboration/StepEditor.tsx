/** 编辑单个协作步骤的分工、原件、能力范围和前置输入。 */
import { useRef } from 'react';
import { attachmentFileAccept } from '../api/attachmentFiles';
import type { AgentCard, TaskList } from '../api/client';
import { choiceFor, scopeNames } from '../agents/useAgentWorkspace';
import { reasoningLabels } from '../shared/reasoning';
import { Icon } from '../shared/Icon';
import { fileName, version, type DraftStep, type Resources } from './plan';

type Props = {
  step: DraftStep; steps: DraftStep[]; agents: AgentCard[]; resources: Resources;
  sources: TaskList; more: () => void; onChange: (step: DraftStep) => void;
  onFiles: (files: File[]) => void; onRemove?: () => void;
};

function toggle(values: string[] | undefined, item: string) {
  return values?.includes(item) ? values.filter(value => item !== value) : [...(values ?? []), item];
}

export function StepEditor({ step, steps, agents, sources, resources, onFiles, onChange, onRemove, more }: Props) {
  const position = steps.findIndex(item => item.key === step.key) + 1;
  const selected = agents.find(a => a.agent_id === step.agent.agent_id && a.published_version === step.agent.version);
  const upload = useRef<HTMLInputElement>(null);
  const change = (next: Partial<DraftStep>) => onChange({ ...step, ...next });
  const existing = step.sources ?? [];
  const completed = sources.items.filter(task => task.state === 'completed');
  const stale = existing.filter(item => !completed.some(task => task.task_ref === item.task_ref && task.revision === item.revision));
  const fileCount = (step.fileKeys?.length ?? 0) + (step.attachment_refs?.length ?? 0);
  const mode = step.model_profile?.mode ?? resources.model?.mode;
  const usage = selected?.published_usage;
  const allowed = usage?.allowed_mcp;
  const tools = resources.mcp?.plugin_ids?.filter(id => !allowed || allowed.includes(id)) ?? [];
  const files = resources.files;
  return <section className="coop-step" aria-label={'步骤 ' + position}>
    <header>
      <span className="coop-number">{position}</span>
      <select className="field-control" aria-label={'步骤 ' + position + ' 智能体'} value={selected?.agent_id ?? ''}
        onChange={event => {
          const item = agents.find(agent => agent.agent_id === event.target.value);
          if (item) change({ agent: choiceFor(item), mcp: null, knowledge: null });
        }}>
        {!selected && <option value="" disabled>重新选择智能体</option>}
        {agents.map(item => <option key={item.agent_id} value={item.agent_id}>
          {item.published_profile?.name} · {scopeNames[item.scope]} v{item.published_version}
        </option>)}
      </select>
      <label className="coop-required"><input type="checkbox" checked={step.required !== false}
        onChange={event => change({ required: event.target.checked })} />必须完成</label>
      {onRemove && <button type="button" className="control control--quiet control--icon" aria-label={'移除步骤 ' + position}
        onClick={onRemove}><Icon name="trash" /></button>}
    </header>
    <textarea className="field-control" aria-label={'步骤 ' + position + ' 任务'} rows={2}
      maxLength={2400} placeholder="这一步要完成什么？" value={step.goal} onChange={event => change({ goal: event.target.value })}/>
    {steps.length > 1 && <div className="coop-dependencies" role="group" aria-label={`步骤 ${position} 的前置依赖`}>
      <span>前置步骤</span>
      <div>{steps.map((other, index) => other.key === step.key ? null
        : <label key={other.key}>
          <input type="checkbox" checked={step.needs?.includes(other.key) ?? false}
            onChange={() => change({ needs: toggle(step.needs, other.key) })}/>
          <span>步骤 {index + 1}{other.goal.trim() && ' · ' + other.goal.trim()}</span>
        </label>)}</div>
    </div>}
    {step.required === false && <small>一般故障可跳过，汇总标明缺项。</small>}
    <details className="coop-options">
      <summary>文件和结果{fileCount + existing.length > 0 && ` · ${fileCount + existing.length}`}
        {step.knowledge && ' · 已选资料'}{step.mcp && ' · 已选工具'}{step.model_profile && ' · 已选模型'}</summary>
      <fieldset>
        <legend>本步附件</legend>
        {step.attachment_refs?.map((ref, index) => <label key={ref}>
          <input type="checkbox" checked onChange={() => change({ attachment_refs: toggle(step.attachment_refs, ref) })}/>
          原附件 {index + 1} · {ref.slice(-8)}
        </label>)}
        {files.map(file => <label key={file.key}>
          <input type="checkbox" checked={step.fileKeys?.includes(file.key) ?? false}
            disabled={usage?.allow_attachments === false && !step.fileKeys?.includes(file.key)}
            onChange={() => change({ fileKeys: toggle(step.fileKeys, file.key) })}/>{fileName(file)}
        </label>)}
        {usage?.allow_attachments === false ? <small>当前智能体不接收附件。</small> : <>
          <input hidden ref={upload} type="file" multiple accept={attachmentFileAccept}
            aria-label={'步骤 ' + position + ' 添加文件'} onChange={event => {
              const added = Array.from(event.target.files ?? []); event.target.value = '';
              if (added.length) onFiles(added);
            }}/>
          <button type="button" className="control control--quiet" onClick={() => upload.current?.click()}>
            <Icon name="upload"/>添加文件</button>
        </>}
      </fieldset>
      {Boolean(existing.length || completed.length || sources.next_before_task_ref) && <fieldset>
        <legend>引用本对话已完成的结果</legend>
        {stale.map(item => <label key={item.task_ref}>
          <input type="checkbox" checked onChange={() => change({ sources: existing.filter(value => value !== item) })}/>
          已选结果 · {item.task_ref.slice(-8)} · 第 {item.round_number} 轮 · 修订 {item.revision}
        </label>)}
        {completed.map(task => {
          const included = existing.some(item => item.task_ref === task.task_ref && item.revision === task.revision);
          return <label key={task.task_ref}>
            <input type="checkbox" checked={included} disabled={!included && existing.length >= 8}
              onChange={() => {
                const rest = existing.filter(item => item.task_ref !== task.task_ref);
                change({ sources: included ? rest : [...rest, version(task)] });
              }}/>
            <span>{task.goal}<small>第 {task.round_number} 轮 · 修订 {task.revision}</small></span>
          </label>;
        })}
        {sources.next_before_task_ref && <button type="button" className="control" onClick={more}>加载更早结果</button>}
      </fieldset>}
      <fieldset>
        <legend>本步偏好</legend>
        {resources.knowledge && <label><input type="checkbox" disabled={usage?.knowledge === 'disabled' && !step.knowledge}
          checked={Boolean(step.knowledge)} onChange={event => change({ knowledge: event.target.checked ? resources.knowledge : null })}/>
          使用输入区的资料设置</label>}
        {(tools.length > 0 || step.mcp) && <label><input type="checkbox" checked={Boolean(step.mcp)}
          onChange={event => change({ mcp: event.target.checked ? { plugin_ids: tools } : null })}/>
          使用选定且允许的工具 · {step.mcp?.plugin_ids?.length ?? tools.length}</label>}
        {(resources.model || step.model_profile) && <label><input type="checkbox" checked={Boolean(step.model_profile)}
          onChange={event => change({ model_profile: event.target.checked ? resources.model : null })}/>
          固定所选模型档位 · {mode && reasoningLabels[mode]}</label>}
        {(tools.length > 0 || step.mcp) && <small>未勾选时沿用默认设置，不调用自选外部服务。</small>}
      </fieldset>
    </details>
  </section>;
}
