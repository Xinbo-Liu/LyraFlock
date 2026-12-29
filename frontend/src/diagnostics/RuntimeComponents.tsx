/** 按摘要高度排列容器和宿主任务卡片，展示运行快照与可展开的明细。 */
import { memo, useLayoutEffect, useRef, useState, type CSSProperties } from 'react';
import type { RuntimeOverview } from '../api/client';
import { compareProjectTimes, formatProjectTime } from '../shared/projectTime';
import './RuntimeComponents.css';

function time(value: string | null | undefined) { return formatProjectTime(value, { fallback: '未取得', precision: 'second' }); }
const componentResults: Record<string, string> = {
  'exit-code': '进程退出码异常', timeout: '启动或停止超时', signal: '进程收到终止信号',
  'core-dump': '进程异常退出并留下转储', 'start-limit-hit': '连续启动失败，已停止重试',
  resources: '运行资源不足', protocol: '服务启动协议检查失败', watchdog: '服务看门狗超时', 'oom-kill': '服务因内存不足被终止'
};
type Component = RuntimeOverview['components'][number];
const containerStates: Record<Extract<Component, {kind: 'container'}>['state'], string> = {
  created: '已创建', running: '运行中', paused: '已暂停', restarting: '重启中', removing: '移除中',
  exited: '已退出', dead: '异常终止', missing: '已登记容器缺失', unavailable: '状态未取得'
};
type HostComponent = Exclude<Component, {kind: 'container'}>;
type ServiceObservation = HostComponent['service'];
type TimerObservation = Extract<Component, { kind: 'scheduled_task' }>['timer'];
function componentStatus(component: HostComponent) {
  const service = component.service;
  if (service.observation === 'missing') return '已声明服务缺失';
  if (service.observation === 'unavailable') return '服务观察失败';
  if (service.load_state !== 'loaded') return `加载状态：${service.load_state ?? '未知'}`;
  if (service.active_state === 'failed') return '执行失败';
  if (service.service_type === 'oneshot' && service.remain_after_exit
      && service.active_state === 'active' && service.sub_state === 'exited') return '运行目录已就绪';
  if (service.service_type === 'oneshot') {
    if ((service.main_pid ?? 0) > 0 || (service.control_pid ?? 0) > 0) return '本轮执行中';
    if (service.job_pending) return '已排队，等待执行';
    if (service.active_state === 'inactive' && component.kind === 'scheduled_task'
        && component.timer.active_state === 'active' && component.timer.sub_state === 'waiting') return '等待下次调度';
    if (service.active_state === 'inactive') return '当前空闲';
  }
  return ({ active: '运行中', inactive: '当前未运行', activating: '正在启动', deactivating: '正在停止',
    reloading: '正在重载' } as Record<string, string>)[service.active_state ?? '']
    ?? `活动状态：${service.active_state ?? '未知'} / ${service.sub_state ?? '未知'}`;
}
function executionResult(service: ServiceObservation) {
  if (service.observation !== 'available' || service.load_state !== 'loaded') return '执行记录尚未取得';
  if ((service.main_pid ?? 0) > 0 || (service.control_pid ?? 0) > 0) return null;
  if (!service.invocation_id || !service.started_at) return '本机未保留最近执行记录';
  if (!service.exited_at || service.exit_code == null || service.exit_status == null
      || (compareProjectTimes(service.exited_at, service.started_at) ?? -1) < 0) return '本轮执行结果尚未确认';
  if (service.result === 'success' && service.exit_code === 1 && service.exit_status === 0) return '最近一轮执行成功（宿主结果）';
  return `最近执行：${componentResults[service.result ?? ''] ?? service.result ?? '结果未知'} · 退出类别 ${service.exit_code} / 状态 ${service.exit_status}`;
}
function timerStatus(timer: TimerObservation) {
  if (timer.observation === 'missing') return '已声明调度单元缺失';
  if (timer.observation === 'unavailable') return '调度观察失败';
  if (timer.load_state !== 'loaded') return `调度加载状态：${timer.load_state ?? '未知'}`;
  if (timer.active_state === 'failed') return '调度失败';
  if (timer.active_state === 'active' && timer.sub_state === 'waiting') return '自动调度正在运行';
  if (timer.active_state === 'inactive' && (timer.enabled_state === 'disabled' || timer.enabled_state === 'masked'
      || timer.enabled_state === 'masked-runtime')) return '调度停用';
  return `调度当前${timer.active_state === 'inactive' ? '未运行' : timer.active_state ?? '状态未知'} · 启用状态 ${timer.enabled_state ?? '未知'}`;
}

const blockerMessages = {
  evaluation_calibration_required: '当前版本尚未完成开发样本校准。部署准备流程需完成校准并验证首次调度；核心服务不受此项影响。',
  evaluation_calibration_unavailable: '评测校准条件暂时无法核验。请由管理员检查安装与校准记录；当前执行状态仍按宿主观察展示。',
  evaluation_runtime_unavailable: '独立评测暂存库尚未就绪。部署准备流程需完成数据库安装、消费者登记及恢复与容量检查，再启用自动评测。',
};

type CardPlacement = { unit: string; summaryHeight: number };

/** 按折叠摘要高度稳定排序并逐行对齐；快照更新或摘要尺寸、容器宽度变化时测量，详情高度不参与。 */
function useComponentLayout(components: RuntimeOverview['components'] | undefined) {
  const container = useRef<HTMLElement>(null);
  const [placements, setPlacements] = useState<CardPlacement[]>([]);
  useLayoutEffect(() => {
    const grid = container.current;
    if (!grid) return;
    const summaries = new Map(Array.from(grid.querySelectorAll<HTMLElement>('.runtime-component-summary'),
      summary => [summary.parentElement!.dataset.componentUnit!, summary] as const));
    const sizes = new Map<Element, { width: number; height: number }>();
    let frame = 0;
    let active = true;
    function measure() {
      frame = 0;
      if (!active || !grid) return;
      const gridSize = grid.getBoundingClientRect();
      sizes.set(grid, gridSize);
      if (!gridSize.width) return;
      const columns = Math.max(1, getComputedStyle(grid).gridTemplateColumns.split(/\s+/).filter(Boolean).length);
      const ordered = (components ?? []).map(({unit}) => {
        const summary = summaries.get(unit)!;
        const size = summary.getBoundingClientRect();
        sizes.set(summary, size);
        return { unit, summaryHeight: Math.ceil(size.height) };
      }).sort((left, right) => left.summaryHeight - right.summaryHeight);
      for (let offset = 0; offset < ordered.length; offset += columns) {
        const row = ordered.slice(offset, offset + columns);
        const height = Math.max(...row.map(card => card.summaryHeight));
        row.forEach(card => { card.summaryHeight = height; });
      }
      setPlacements(previous => previous.length === ordered.length && previous.every((card, index) =>
        card.unit === ordered[index].unit && card.summaryHeight === ordered[index].summaryHeight) ? previous : ordered);
    }
    measure();
    const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(entries => {
      const changed = entries.some(entry => {
        const previous = sizes.get(entry.target);
        return !previous || previous.width !== entry.contentRect.width
          || (entry.target !== grid && previous.height !== entry.contentRect.height);
      });
      if (active && changed && !frame) frame = requestAnimationFrame(measure);
    });
    observer?.observe(grid);
    summaries.forEach(summary => observer?.observe(summary));
    return () => { active = false; observer?.disconnect(); if (frame) cancelAnimationFrame(frame); };
  }, [components]);
  // 沿用已测顺序，刷新时取最新快照。新增服务先按目录顺序挂载，供本次布局测量。
  const remaining = new Map(components?.map(component => [component.unit, component]));
  const cards: {component: Component; summaryHeight: number}[] = [];
  for (const {unit, summaryHeight} of placements) {
    const component = remaining.get(unit);
    if (component) {
      cards.push({component, summaryHeight});
      remaining.delete(unit);
    }
  }
  for (const component of remaining.values()) cards.push({component, summaryHeight: 0});
  return { container, cards };
}

/** 日志轮询不改变组件快照时保留渲染；原生折叠状态独立于概况刷新。 */
export const RuntimeComponents = memo(function RuntimeComponents({ components }: { components?: RuntimeOverview['components'] }) {
  const { container, cards } = useComponentLayout(components);
  return <section ref={container} className="runtime-components" aria-label="服务与任务进程">{cards.map(({component, summaryHeight}) => {
    const style = { '--runtime-summary-height': `${summaryHeight}px` } as CSSProperties;
    if (component.kind === 'container') {
      return <article key={component.unit} className="runtime-component" data-component-unit={component.unit} style={style}>
        <div className="runtime-component-summary"><header><h2>{component.unit}</h2>
          <span className="runtime-component-state">{containerStates[component.state]}</span></header></div>
        {component.container_id && <details className="runtime-component-details">
          <summary className="disclosure-trigger">容器详情</summary><code>{component.container_id}</code>
        </details>}
      </article>;
    }
    const service = component.service;
    const result = executionResult(service);
    const timer = component.kind === 'scheduled_task' ? component.timer : null;
    const blocker = component.kind === 'scheduled_task' ? component.activation_blocker : null;
    return <article key={component.unit} className="runtime-component" data-component-unit={component.unit}
      style={style}>
      <div className="runtime-component-summary">
        <header><h2>{component.unit}</h2><span className={`runtime-component-state state-${service.observation === 'available' && service.load_state === 'loaded' ? service.active_state : 'unknown'}`}>{componentStatus(component)}</span></header>
        {result && <p className="runtime-component-result">{result}</p>}
        {timer && <p className="runtime-component-schedule">{timerStatus(timer)}</p>}
        {blocker && <p className={blocker === 'evaluation_calibration_required' ? 'muted' : 'runtime-component-blocker'}>
          {blocker === 'evaluation_calibration_required' ? '自动评测待初始化' : '自动评测就绪状态待核验'}</p>}
      </div>
      <details className="runtime-component-details">
        <summary className="disclosure-trigger">执行{timer ? '与调度' : ''}详情</summary>
        {!service.invocation_id && service.observation === 'available' && <p>尚未执行或记录已被系统回收时，宿主可能没有最近执行记录；不能据此判定成功或失败。</p>}
        {blocker && <p>{blockerMessages[blocker]}</p>}
        <dl>
          <dt>执行身份</dt><dd>{service.invocation_id ?? '未取得'}</dd>
          <dt>开始时间</dt><dd>{time(service.started_at)}</dd>
          <dt>结束时间</dt><dd>{service.exited_at && service.started_at
            && (compareProjectTimes(service.exited_at, service.started_at) ?? -1) >= 0 ? time(service.exited_at) : '尚无已确认的结束时间'}</dd>
          <dt>宿主状态</dt><dd>{[service.load_state, service.active_state, service.sub_state].filter(Boolean).join(' / ') || '未取得'}</dd>
          {timer && <>
            <dt>调度单元</dt><dd>{timer.unit}</dd>
            <dt>开机启用</dt><dd>{timer.enabled_state ?? '未取得'}</dd>
            <dt>上次触发</dt><dd>{time(timer.last_trigger_at)}</dd>
            <dt>下次计划</dt><dd>{timer.active_state === 'inactive' ? '调度未运行' : timer.next_trigger_at ? time(timer.next_trigger_at)
              : timer.next_trigger_monotonic ? '按系统单调时钟调度' : '未取得'}</dd>
            {timer.next_trigger_monotonic && <><dt>单调时钟原值</dt><dd>{timer.next_trigger_monotonic}（系统启动后的时间点，非剩余时长）</dd></>}
          </>}
        </dl>
      </details>
    </article>;
  })}</section>;
});
