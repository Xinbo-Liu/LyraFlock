/** 侧栏只展示应用壳授权的工作区，所有跳转沿用原路由和未保存内容保护。 */
import { useEffect, useRef, useState, type MouseEvent, type ReactNode } from 'react';
import { Icon } from '../shared/Icon';
import { workspaceTitles, type Workspace } from '../shared/workspaces';
import orbit from '../shared/orbit.svg';
import './WorkbenchNavigation.css';

export type NavigationGroup = {
  key: string; title: string; workspaces: readonly Workspace[]; category?: boolean;
};

const primary = [
  ['chat', '工作台', 'home'], ['agents', '智能体', 'spark'], ['library', '知识库', 'library'],
  ['ocr', '图像识别', 'scan'], ['tasks', '任务中心', 'tasks']
] as const;

export function WorkbenchNavigation({ groups, workspace, onFollow, accountControls, activity, runtime, historyRef }: {
  groups: NavigationGroup[]; workspace: Workspace;
  onFollow: (event: MouseEvent<HTMLAnchorElement>, workspace: Workspace) => void;
  accountControls: ReactNode; activity: ReactNode; runtime: ReactNode;
  historyRef?: (host: HTMLDivElement | null) => void;
}) {
  const [collapsed, setCollapsed] = useState(false);
  const [drawer, setDrawer] = useState(false);
  const [opened, setOpened] = useState('');
  const rail = useRef<HTMLElement>(null);
  const toggle = useRef<HTMLButtonElement>(null);
  const guide = useRef<HTMLDialogElement>(null);
  const library = groups.find(group => group.key === 'library')?.workspaces ?? [];
  const entries = groups.flatMap(group => group.workspaces);
  const settings = entries.filter(item => !library.includes(item) && !primary.some(([key]) => key === item));
  const heading = library.includes(workspace) ? '知识库' : settings.includes(workspace) ? '管理与设置'
    : workspace === 'diagnostics' ? '阶段日志'
    : primary.find(([key]) => key === workspace)?.[1] ?? workspaceTitles[workspace];

  function closeDrawer() {
    setDrawer(false);
  }
  function follow(event: MouseEvent<HTMLAnchorElement>, target: Workspace) {
    onFollow(event, target);
    if (!event.defaultPrevented) return;
    event.currentTarget.closest('.rail-group')?.querySelector('button')?.focus();
    setOpened('');
    if (drawer) closeDrawer();
  }
  useEffect(() => { setOpened(''); setDrawer(false); }, [workspace]);
  useEffect(() => {
    // 侧栏子菜单参与排版，展开底部菜单时让整组进入视口。
    if (!opened) return;
    const target = opened === 'settings' ? '.asidefoot' : '.primary-links .rail-group';
    rail.current?.querySelector(target)?.scrollIntoView?.({ block: 'nearest' });
  }, [opened]);
  useEffect(() => {
    const media = window.matchMedia?.('(max-width: 920px)');
    function reset() { setDrawer(false); }
    media?.addEventListener?.('change', reset);
    return () => media?.removeEventListener?.('change', reset);
  }, []);
  useEffect(() => {
    const outside = (event: PointerEvent) => {
      if (!(event.target as Element).closest?.('.rail-group, dialog[open]')) setOpened('');
    };
    const shortcut = (event: KeyboardEvent) => {
      if (event.defaultPrevented || document.querySelector('dialog[open]')) return;
      if (drawer && event.key === 'Tab' && !document.querySelector(':popover-open')) {
        const focusable = Array.from(rail.current?.querySelectorAll<HTMLElement>('a[href], button:enabled, input:enabled, summary') ?? [])
          .filter(item => item.getClientRects().length);
        const target = event.shiftKey ? focusable.at(-1) : focusable[0];
        if (target && document.activeElement === (event.shiftKey ? focusable[0] : focusable.at(-1))) {
          event.preventDefault(); target.focus();
        }
      }
      if (event.key === 'Escape' && !document.querySelector(':popover-open')) {
        if (opened) {
          rail.current?.querySelector<HTMLButtonElement>('.rail-group button[aria-expanded="true"]')?.focus();
          setOpened('');
        } else if (drawer) closeDrawer();
      }
      if (event.altKey && !event.shiftKey && !event.ctrlKey && !event.metaKey && event.code === 'KeyN') {
        event.preventDefault();
        if (!event.repeat) rail.current?.querySelector<HTMLButtonElement>('.new-chat-button')?.click();
      }
    };
    document.addEventListener('pointerdown', outside);
    document.addEventListener('keydown', shortcut);
    return () => { document.removeEventListener('pointerdown', outside); document.removeEventListener('keydown', shortcut); };
  }, [opened, drawer]);
  useEffect(() => {
    if (!drawer) return;
    // 会话栏由 Portal 渲染，React 冒泡会回到聊天页，抽屉监听实际 DOM。
    const stack = rail.current;
    const opener = toggle.current;
    function followHistory(event: Event) {
      if (event.target instanceof Element && event.target.closest('.new-chat-button, .conversation-item')) closeDrawer();
    }
    stack?.addEventListener('click', followHistory);
    const background = stack?.closest('.app-shell')?.querySelectorAll<HTMLElement>('.route-content, .topbar');
    background?.forEach(node => { node.inert = true; });
    rail.current?.querySelector<HTMLButtonElement>('.rail-close')?.focus();
    return () => {
      stack?.removeEventListener('click', followHistory);
      background?.forEach(node => { node.inert = false; });
      // 浏览器会忽略对 inert 顶栏内按钮的聚焦请求。
      if (opener?.isConnected) opener.focus();
    };
  }, [drawer]);
  function menu(key: string, name: string, items: readonly Workspace[], icon: 'library' | 'gear') {
    if (!items.length) return null;
    return <div className="rail-group" key={key}>
      <button className={`slink${items.includes(workspace) ? ' active' : ''}`} aria-expanded={opened === key}
        aria-current={items.includes(workspace) ? 'location' : undefined} aria-controls={`rail-${key}`} onClick={() => setOpened(opened === key ? '' : key)}>
        <Icon name={icon} />{name}<Icon name="right" />
      </button>
      <div className="navigation-panel" id={`rail-${key}`} hidden={opened !== key}>
        {items.map(target => <a key={target} href={`#/${target}`}
          aria-current={workspace === target ? 'page' : undefined} onClick={event => follow(event, target)}>
          {target === 'models' ? '模型配置' : workspaceTitles[target]}</a>)}
      </div>
    </div>;
  }
  return <>
    {drawer && <div className="rail-shade" onClick={closeDrawer} />}
    <aside ref={rail} id="sidebar" aria-label="工作台导航" aria-modal={drawer || undefined} role={drawer ? "dialog" : undefined} className={`rail${collapsed ? ' is-collapsed' : ''}${drawer ? ' is-open' : ''}`}>
      <a className="brand" aria-label="LyraFlock首页" href="#/chat" onClick={event => follow(event, 'chat')}>
        <img className="mark" src={orbit} alt="" />LyraFlock</a>
      <button className="rail-close" aria-label="收起导航" onClick={closeDrawer}><Icon name="close" /></button>
      <div className="rail-stack">
        <div className="rail-history" ref={historyRef} />
        <nav className="primary-links" aria-label="主要功能">
          {primary.map(([key, name, icon]) => key === 'library' ? menu(key, name, library, 'library')
            : entries.includes(key) && <a className={`slink${workspace === key ? ' active' : ''}`} key={key}
              aria-current={key === workspace ? 'page' : undefined} href={`#/${key}`} onClick={event => follow(event, key)}>
              <Icon name={icon} />{name}</a>)}
        </nav>
        <div className="asidefoot">{menu('settings', '管理与设置', settings, 'gear')}{accountControls}</div>
      </div>
    </aside>
    <header className="workbench-navigation topbar">
      <button ref={toggle} className="rail-toggle" aria-controls="sidebar" aria-expanded={window.matchMedia?.('(max-width: 920px)').matches ? drawer : !collapsed} aria-label="切换侧边栏" title="切换侧边栏"
        onClick={() => window.matchMedia?.('(max-width: 920px)').matches ? setDrawer(!drawer) : setCollapsed(!collapsed)}>
        <Icon name="panel" /></button>
      <span className="divider" /><strong className="crumb">{heading}</strong>
      {runtime}<span className="divider" />
      <button className="guide" aria-label="使用指南" onClick={() => guide.current?.showModal()}><Icon name="book" /><span>使用指南</span></button>
      <div className="navigation-activity">{activity}</div>
    </header>
    <dialog ref={guide} className="workspace-guide" aria-labelledby="workspace-guide-title">
      <h2 id="workspace-guide-title">使用指南</h2>
      <dl>
        <dt>开始对话</dt><dd>选择智能体，输入问题或添加附件。用「知识库」指定资料，用「工具」选择服务。</dd>
        <dt>回答设置</dt><dd>模型支持时，可调整新任务的思考档位。平台管理员可在「模型配置」切换默认模型。</dd>
        <dt>处理图片</dt><dd>在对话中用「图像理解」询问图片内容。批量提取文字或查看历史记录，请用「图像识别」。</dd>
        <dt>复制正文</dt><dd>轻点或悬停在段落、表格或代码上，可复制该区块。</dd>
        <dt>跟进任务</dt><dd>在任务中心查看进度、回复追问或回到原对话。</dd>
      </dl>
      <div className="guide-shortcuts">
        <span><kbd>Alt + N</kbd> 新建对话</span><span><kbd>Enter</kbd> 发送</span><span><kbd>Shift + Enter</kbd> 换行</span>
      </div>
      <button className="control control--primary" onClick={() => guide.current?.close()}>知道了</button>
    </dialog>
  </>;
}
