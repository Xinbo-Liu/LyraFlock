/** 空白对话首页。导航切换和身份失效时丢弃尚未返回的任务列表。 */
import { useEffect, useState } from 'react';
import { AgentCards } from '../agents/AgentDirectory';
import type { AgentWorkspace } from '../agents/useAgentWorkspace';
import type { AgentChoice, BusinessWorkbenchApiClient, TaskSummary } from '../api/client';
import { Icon } from '../shared/Icon';
import { formatProjectTime, formatRecentTime } from '../shared/projectTime';
import scene from '../shared/observatory.svg';
import './WorkspaceHome.css';
import { taskStatus, taskStatusParts } from '../tasks/taskStatus';

export function Greeting({ name }: { name?: string }) {
  return <section className="welcome">
    <img src={scene} className="landscape" alt="" />
    <div className="hello">
      <div className="greeting">
        <svg aria-hidden="true" viewBox="0 0 24 24" fill="#f2daaf">
          <path d="M10.4 3Q11.6 11 19 12.4Q11.6 13.6 10.4 22Q9.1 13.7 1.2 12.4Q9.1 10.9 10.4 3Z"/>
          <path d="M19 0Q19.4 4.4 23.7 5Q19.4 5.6 19 10Q18.5 5.6 14 5Q18.5 4.4 19 0Z"/>
        </svg>
        <span>你好{name && `，${name}`}</span>
      </div>
      <h1>今天想探索什么？</h1>
    </div>
  </section>;
}

export function HomeSections({ client, agents, textOnly, disabled, openAgents, openTasks, onSelect }: {
  client: BusinessWorkbenchApiClient; openAgents: () => void;
  agents?: AgentWorkspace; textOnly?: boolean; disabled?: boolean;
  openTasks: (ref?: string) => void; onSelect: (choice: AgentChoice | null) => void;
}) {
  const [tasks, setTasks] = useState<TaskSummary[] | 'error' | null>(null);
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    const generation = client.sessionGeneration;
    const current = () => !controller.signal.aborted && generation === client.sessionGeneration;
    async function load() {
      try {
        const page = await client.tasks(controller.signal);
        if (current()) setTasks(page.items.slice(0, 3));
      } catch { if (current()) setTasks('error'); }
    }
    void load();
    return () => controller.abort();
  }, [client, revision]);
  return <>
    {agents?.enabled && <><div className="section-head">
      <h2>常用智能体</h2>
      <button className="quiet" onClick={openAgents}>全部智能体<Icon name="right" /></button>
    </div>
    <AgentCards agents={agents} textOnly={textOnly} disabled={disabled} onSelect={onSelect} /></>}
    <div className="section-head tasks-head">
      <h2>最近任务</h2>
      <button className="quiet" onClick={() => openTasks()}>查看全部<Icon name="right" /></button>
    </div>
    <div className="rows">
      {tasks === null ? <p className="muted">正在读取任务…</p>
        : tasks === 'error' ? <p className="muted">暂时无法读取任务。
          <button className="control control--quiet" onClick={() => { setTasks(null); setRevision(value => value + 1); }}>重新加载</button></p>
        : !tasks.length ? <p className="muted">暂无任务</p>
        : tasks.map(task => <button key={task.task_ref} className="taskrow" onClick={() => openTasks(task.task_ref)}>
          <span className="doc"><span className={'asset ' + (task.agent?.icon === 2 ? 'vision' : task.agent?.icon === 5 ? 'chart' : '')}>
            <Icon name={task.agent?.icon === 2 ? 'image' : task.agent?.icon === 5 ? 'chart' : 'file'} /></span><span className="cut">{task.goal}</span></span>
          <span className="cut task-round">{task.agent?.name ?? `第 ${task.round_number} 轮`}</span>
          <span className={`status ${task.state}`} title={taskStatus(task)}>{taskStatusParts(task).label}</span>
          <time className="time" dateTime={task.updated_at} title={formatProjectTime(task.updated_at)}>{formatRecentTime(task.updated_at)}</time>
          <span className="row-end"><Icon name="right" /></span>
        </button>)}
    </div>
  </>;
}
