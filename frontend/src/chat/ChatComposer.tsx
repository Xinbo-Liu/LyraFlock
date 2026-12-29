/** 管理对话输入区的尺寸和设置浮层，保存用户选择的高度与收起状态。 */
import { useId, useLayoutEffect, useRef, useState, type CSSProperties, type DragEventHandler, type ReactNode } from 'react';
import type { ModelGeneration } from '../api/client';
import { reasoningLabels } from '../shared/reasoning';
import { Icon } from '../shared/Icon';

const PREFERENCE_KEY = 'lyraflock-workbench-composer';
const DEFAULT_HEIGHT = 144;
const MINIMUM_HEIGHT = 96;
const COLLAPSED_HEIGHT = 56;
const MAX_HEIGHT_RATIO = .45;
type ComposerSize = { collapsed: boolean | null; height: number };
function preference(): ComposerSize {
  try {
    const value = JSON.parse(localStorage.getItem(PREFERENCE_KEY) ?? 'null');
    if (typeof value?.collapsed === 'boolean' && Number.isFinite(value.height) && value.height > 0)
      return { collapsed: value.collapsed, height: value.height };
  } catch { /* 无法读取偏好时使用可操作的默认尺寸。 */ }
  return { collapsed: null, height: DEFAULT_HEIGHT };
}

type SettingsContent = (open: boolean) => ReactNode;

// 每个入口只展开自己的内容。控件保持挂载，关闭浮层不丢失选择或中断就绪检查。
function ComposerSetting({ id, label, trigger, thinking, visible, children }: {
  id: string;
  label: string; trigger: ReactNode; thinking?: string | null; visible: boolean; children: SettingsContent;
}) {
  const panel = useRef<HTMLDivElement>(null);
  const [open, setOpen] = useState(false);
  useLayoutEffect(() => {
    if (!visible) panel.current?.hidePopover?.();
  }, [visible]);
  return <>
    <button type="button" popoverTarget={id} title={label} aria-label={label} aria-description={thinking ? '新任务思考档位 ' + thinking : undefined}
      className={thinking ? 'is-thinking' : undefined}>{trigger}</button>
    <div id={id} className="composer-tools" ref={panel} popover="auto" role="group" aria-label={label}
      onToggle={event => { if (event.target === event.currentTarget) setOpen(event.newState === 'open'); }}>
      {children(open)}
    </div>
  </>;
}

export type ComposerIssue = {
  reason: string; action?: string; setting?: 'knowledge' | 'tools' | 'answer'; adjust?: () => void;
};

export function ChatComposer({ children, attachments, issue, knowledgeLabel, serviceLabel, home, mode, hidden = false, hideSettings, knowledgeSettings, toolSettings, answerSettings, onDrop }: {
  issue?: ComposerIssue; knowledgeLabel: string; serviceLabel: string;
  home?: boolean; mode?: ModelGeneration['mode'];
  knowledgeSettings: SettingsContent; toolSettings: SettingsContent; answerSettings: ReactNode;
  children: ReactNode; attachments?: ReactNode; hidden?: boolean;
  hideSettings: boolean; onDrop: DragEventHandler<HTMLDivElement>;
}) {
  const host = useRef<HTMLDivElement>(null);
  const knowledgeId = useId(), toolsId = useId(), answerId = useId();
  const drag = useRef<{ pointer: number; y: number; height: number; resized?: ComposerSize } | null>(null);
  const [size, setSize] = useState(preference);
  const [available, setAvailable] = useState(DEFAULT_HEIGHT * 3);
  useLayoutEffect(() => {
    const parent = host.current?.parentElement;
    if (!parent) return;
    const measure = () => setAvailable(parent.getBoundingClientRect().height);
    measure();
    if (typeof ResizeObserver === 'undefined') {
      window.addEventListener('resize', measure);
      return () => window.removeEventListener('resize', measure);
    }
    const observer = new ResizeObserver(measure); observer.observe(parent);
    return () => observer.disconnect();
  }, []);
  // 首页工具在输入区下方展开时，为实际面板留出空间。向上翻转时不移动下方内容。
  useLayoutEffect(() => {
    const area = host.current;
    if (!home || !area || typeof ResizeObserver === 'undefined') return;
    const menus = area.querySelectorAll<HTMLElement>('.composer-tools, .attachment-menu-actions');
    const measure = () => {
      const edge = area.getBoundingClientRect().bottom;
      const extent = Math.max(0, ...Array.from(menus, menu => menu.offsetHeight ? menu.getBoundingClientRect().bottom - edge : 0));
      area.style.setProperty('--menu-space', extent > 0 ? `calc(${Math.ceil(extent)}px + var(--item-gap))` : '0px');
    };
    const observer = new ResizeObserver(measure);
    menus.forEach(menu => observer.observe(menu));
    // 收起 details 会跳过内容布局，子面板未必收到尺寸归零的通知。
    area.addEventListener('toggle', measure, true);
    return () => {
      area.removeEventListener('toggle', measure, true);
      observer.disconnect();
      area.style.removeProperty('--menu-space');
    };
  }, [home]);
  const maximum = Math.max(COLLAPSED_HEIGHT, available * MAX_HEIGHT_RATIO);
  const constrained = maximum < MINIMUM_HEIGHT;
  // 无个人偏好时，默认输入区会占去三分之一以上空间的短窗口先收起，仍可手动展开。
  const collapsed = !home && (constrained || (size.collapsed ?? available < DEFAULT_HEIGHT * 3));
  const showSettings = !hidden && !hideSettings;
  const thinking = mode && mode !== 'off' ? reasoningLabels[mode] : null;
  const limitHeight = (next: number) => Math.max(MINIMUM_HEIGHT, Math.min(maximum, next));
  const height = collapsed ? COLLAPSED_HEIGHT : limitHeight(size.height);
  function save(next: ComposerSize) {
    setSize(next);
    try { localStorage.setItem(PREFERENCE_KEY, JSON.stringify(next)); }
    catch { /* 禁用本地存储时，偏好仍在当前输入区生效。 */ }
  }
  const resize = (next: number) => save({ collapsed: false, height: limitHeight(next) });
  const panels = { knowledge: knowledgeId, tools: toolsId, answer: answerId };
  return <div className="chat-composer-region" ref={host}>
    {showSettings && issue && <div className="composer-issue chat-reading-column" role="status">
      <span id="chat-send-issue">{issue.reason}</span>
      {issue.action && <button type="button" className="control control--quiet"
        popoverTarget={issue.setting && panels[issue.setting]} onClick={issue.adjust}>{issue.action}</button>}
    </div>}
    <div className="composer-context">
      <div className="composer-feedback">{attachments}</div>
      {showSettings && (knowledgeLabel || serviceLabel) && <div className="composer-scope chat-reading-column" role="group" aria-label="本条发送范围">
        {knowledgeLabel && <button type="button" className="control control--quiet" popoverTarget={knowledgeId}>
          <Icon name="book" /><span>{knowledgeLabel}</span></button>}
        {serviceLabel && <button type="button" className="control control--quiet" popoverTarget={toolsId} title={serviceLabel}>
          <Icon name="tools" /><span>{serviceLabel}</span></button>}
      </div>}
    </div>
    <div hidden={hidden} className={`chat-composer${collapsed ? ' collapsed' : ''}`}
    style={{ height: home ? undefined : height, '--composer-tools-height': `${Math.max(40, available - height - 12)}px` } as CSSProperties}>
    {!home && !collapsed && <div className="composer-resize" role="separator" tabIndex={0}
      aria-label="调整输入区高度" aria-orientation="horizontal" aria-valuemin={MINIMUM_HEIGHT}
      aria-valuemax={Math.round(maximum)} aria-valuenow={Math.round(height)}
      onPointerDown={event => {
        if (!event.isPrimary || event.button !== 0) return;
        event.preventDefault(); drag.current = { pointer: event.pointerId, y: event.clientY, height };
        event.currentTarget.setPointerCapture(event.pointerId);
      }}
      onPointerMove={event => {
        const start = drag.current;
        if (start?.pointer !== event.pointerId) return;
        start.resized = { collapsed: false, height: limitHeight(start.height + start.y - event.clientY) };
        setSize(start.resized);
      }}
      onLostPointerCapture={event => {
        const start = drag.current;
        if (start?.pointer !== event.pointerId) return;
        drag.current = null;
        if (start.resized) save(start.resized);
      }}
      onKeyDown={event => {
        if (event.key === 'ArrowUp' || event.key === 'ArrowDown') { event.preventDefault(); resize(height + (event.key === 'ArrowUp' ? 24 : -24)); }
        if (event.key === 'Home') { event.preventDefault(); resize(DEFAULT_HEIGHT); }
      }} />}
    <div className="composer-size-actions" hidden={home}>
      <button className="control" disabled={constrained}
        title={constrained ? '窗口空间不足，增大窗口后可展开' : collapsed ? '展开输入区' : '收起输入区'}
        aria-label={constrained ? '输入区已自动收起' : collapsed ? '展开输入区' : '收起输入区'} aria-expanded={!collapsed}
        onClick={() => save({ ...size, collapsed: !collapsed })}><Icon name="expand" /></button>
      {!collapsed && <button className="control" title="恢复默认高度" aria-label="恢复默认高度" onClick={() => resize(DEFAULT_HEIGHT)}><Icon name="reset" /></button>}
    </div>
    <div className={home ? 'composer' : 'composer chat-reading-column'} onDrop={onDrop} onDragOver={event => {
      if (event.dataTransfer.types.includes('Files')) event.preventDefault();
    }}>
      <div className="composer-settings" hidden={!showSettings}>
        <ComposerSetting id={knowledgeId} label="选择知识库" visible={showSettings}
          trigger={<><Icon name="book" /><span>知识库</span></>}>{knowledgeSettings}</ComposerSetting>
        <ComposerSetting id={toolsId} label="选择工具" visible={showSettings}
          trigger={<><Icon name="tools" /><span>工具</span></>}>{toolSettings}</ComposerSetting>
        <ComposerSetting id={answerId} label="回答设置" visible={showSettings} thinking={thinking}
          trigger={<><Icon name={mode ? 'brain' : 'settings'} /><span>回答设置{thinking && ' · ' + thinking}</span></>}>
          {() => answerSettings}
        </ComposerSetting>
      </div>
      {children}
    </div>
  </div></div>;
}
