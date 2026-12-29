/** 配置页共用未保存修改保护，地址导航和浏览器离开均尊重当前编辑状态。 */
import { useEffect, useRef, useState } from 'react';
import type { NavigationGuard } from './workspaces';

export function UnsavedChangesGuard({ dirty, busy, title, registerNavigationGuard }: {
  dirty: boolean; busy: boolean; title: string; registerNavigationGuard: (guard: NavigationGuard | null) => void;
}) {
  const [leave, setLeave] = useState<(() => void) | null>(null);
  const dialog = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    registerNavigationGuard(proceed => { if (dirty || busy) setLeave(() => proceed); else proceed(); });
    const beforeUnload = (event: BeforeUnloadEvent) => {
      if (dirty || busy) { event.preventDefault(); event.returnValue = ''; }
    };
    window.addEventListener('beforeunload', beforeUnload);
    return () => { registerNavigationGuard(null); window.removeEventListener('beforeunload', beforeUnload); };
  }, [dirty, busy, registerNavigationGuard]);
  useEffect(() => { if (leave && !dialog.current?.open) dialog.current?.showModal(); }, [leave]);
  function closePrompt() {
    dialog.current?.close(); setLeave(null);
  }
  return leave && <dialog className="confirmation-dialog" ref={dialog} aria-label={`离开${title}`}
    onCancel={event => { event.preventDefault(); closePrompt(); }}>
    <h2>离开{title}</h2><p>{busy ? '当前操作尚未结束，请等待完成。'
      : dirty ? '存在未保存的内容，离开将丢弃这些内容。' : '当前没有未保存的修改。'}</p>
    <div className="toolbar"><button className="control" autoFocus onClick={closePrompt}>留在此页</button>
      {!busy && <button className={'control' + (dirty ? ' control--danger' : '')}
        onClick={() => { const proceed = leave; closePrompt(); proceed(); }}>{dirty ? '丢弃修改并离开' : '离开此页'}</button>}</div>
  </dialog>;
}
