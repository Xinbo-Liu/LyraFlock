/** 手动和自动编排共用结果选择。目录翻页或权限变化时仍可移除原引用，不能自动换版。 */
import type { ResultVersion, TaskList } from '../api/client';
import { Icon } from '../shared/Icon';
import { version } from './plan';

type Props = {
  sources: TaskList; selected: ResultVersion[]; more: () => void; collapsible?: boolean;
  onChange: (next: ResultVersion[]) => void;
};

function sameVersion(left: ResultVersion, right: ResultVersion) {
  return left.task_ref === right.task_ref && left.round_number === right.round_number && left.revision === right.revision;
}

export function ResultSelection({ sources, selected, more, onChange, collapsible }: Props) {
  const completed = sources.items.filter(task => task.state === 'completed' && !task.required_missing);
  if (!selected.length && !completed.length && !sources.next_before_task_ref) return null;
  const absent = selected.filter(item => !completed.some(task => sameVersion(item, task)));
  const options = <>
    {absent.map(item => <label key={'selected-' + item.task_ref}>
      <input type="checkbox" checked onChange={() => onChange(selected.filter(value => value !== item))}/>
      当前列表未显示的已选结果 · {item.task_ref.slice(-8)} · 第 {item.round_number} 轮 · 修订 {item.revision}
    </label>)}
    {completed.map(task => {
      const rest = selected.filter(item => item.task_ref !== task.task_ref);
      const checked = selected.some(item => sameVersion(item, task));
      return <label key={task.task_ref}>
        <input type="checkbox" checked={checked} disabled={rest.length >= 8}
          onChange={() => onChange(checked ? rest : [...rest, version(task)])}/>
        <span>{task.goal}<small>第 {task.round_number} 轮 · 修订 {task.revision}</small></span>
      </label>;
    })}
    {sources.next_before_task_ref && <button type="button" className="control" onClick={more}>加载更早结果</button>}
  </>;
  return collapsible ? <details className="coop-options">
    <summary><Icon name="reference"/>本会话已完成结果 · 已选 {selected.length}</summary>{options}
  </details> : <fieldset><legend>引用本对话已完成的结果</legend>{options}</fieldset>;
}
