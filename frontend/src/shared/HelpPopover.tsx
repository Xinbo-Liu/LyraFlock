/** 帮助说明紧跟触发按钮展开，为相邻的告警和操作保留阅读位置。 */
import { useEffect, useId, useRef, useState, type ReactNode } from 'react';
import { Icon } from './Icon';

export function HelpPopover({ label, children }: { label: string; children: ReactNode }) {
  const id = useId();
  const trigger = useRef<HTMLButtonElement>(null);
  const note = useRef<HTMLDivElement>(null);
  const [open, setOpen] = useState(false);

  useEffect(() => {
    if (!open) return;
    const listeners = new AbortController();
    const options = { capture: true, signal: listeners.signal };
    const closeOutside = (event: Event) => {
      if (event.target instanceof Node && !trigger.current?.contains(event.target) && !note.current?.contains(event.target)) setOpen(false);
    };
    // 鼠标按下时焦点先转移。等点击结束再合起，避免下方按钮移开导致这次点击丢失。
    document.addEventListener('click', closeOutside, options);
    document.addEventListener('keydown', event => {
      if (event.key === 'Tab') setOpen(false);
      if (event.key === 'Escape') {
        event.preventDefault();
        setOpen(false);
        trigger.current?.focus({ preventScroll: true });
      }
    }, options);
    return () => listeners.abort();
  }, [open]);

  return <>
    <button ref={trigger} className="control control--quiet control--icon help-trigger" type="button"
      aria-label={label} aria-expanded={open} aria-controls={open ? id : undefined} aria-describedby={open ? id : undefined}
      onClick={() => setOpen(value => !value)}>
      <Icon name="help" />
    </button>
    {open && <div ref={note} id={id} className="help-content" role="note">{children}</div>}
  </>;
}
