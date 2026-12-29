/** 点击后复制调用方提供的已授权文本；呈现文字或区块图标，并管理复制范围和结果反馈。 */
import { memo, useEffect, useId, useLayoutEffect, useRef, useState } from 'react';
import { Icon } from './Icon';

export const CopyTextButton = memo(function CopyTextButton({ text, readText, beforeCopy, label, options = [], appearance = 'labelled', icon = 'copy', tabIndex }: {
  text?: string; readText?: () => Promise<string>; label: string; options?: { label: string; text: string }[];
  beforeCopy?: () => void;
  appearance?: 'labelled' | 'icon'; icon?: 'copy' | 'reference'; tabIndex?: number;
}) {
  const [status, setStatus] = useState<'idle' | 'copied' | 'read-failed' | 'write-failed'>('idle');
  const [busy, setBusy] = useState(false);
  const mounted = useRef(true);
  useLayoutEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  const menuId = useId(), menu = useRef<HTMLSpanElement>(null);
  useEffect(() => { setStatus('idle'); }, [text]);
  useEffect(() => {
    if (status !== 'copied') return;
    const timer = window.setTimeout(() => setStatus('idle'), 2000);
    return () => window.clearTimeout(timer);
  }, [status]);
  if (!text && !readText) return null;
  async function copy(value?: string) {
    if (busy) return;
    setBusy(true);
    let readError: unknown;
    async function read() {
      try {
        return value ?? await readText!();
      } catch (reason) { readError = reason; throw reason; }
    }
    function requireCopy() {
      if (!mounted.current) throw new DOMException('复制已取消。', 'AbortError');
      beforeCopy?.();
    }
    try {
      if (value === undefined && readText && typeof ClipboardItem !== 'undefined' && navigator.clipboard.write) {
        // 在点击事件中申请写入，浏览器收到已授权正文后再完成复制。
        const content = read().then(resolved => {
          requireCopy();
          return resolved;
        });
        // 平台可在文件返回前拒绝写入；其后到达的读取拒绝仍需被消费。
        void content.catch(() => undefined);
        await navigator.clipboard.write([new ClipboardItem({ 'text/plain': content })]);
      } else {
        const resolved = await read();
        requireCopy();
        await navigator.clipboard.writeText(resolved);
      }
      if (mounted.current) setStatus('copied');
    } catch (reason) {
      const failure = readError ?? reason;
      if (mounted.current && !(failure instanceof DOMException && failure.name === 'AbortError')) {
        setStatus(readError === undefined ? 'write-failed' : 'read-failed');
      }
    }
    finally { if (mounted.current) setBusy(false); }
  }
  const feedback = status === 'copied' ? '已复制' : status === 'read-failed' ? '读取内容失败，请重试。'
    : status === 'write-failed' ? '剪贴板写入失败，请重试。' : '';
  return <span className={`copy-tools copy-tools--${appearance}`}>
    <button className={`control copy-action${appearance === 'icon' ? ' control--icon control--quiet' : ''}`} type="button" aria-label={label} title={feedback || label} disabled={busy} tabIndex={tabIndex}
      onClick={() => void copy(text)}>
      <Icon name={status === 'copied' ? 'check' : icon} />
      {appearance === 'labelled' && <span>{label}</span>}
    </button>
    {options.length > 0 && <>
      <button className="control control--icon control--quiet" type="button" popoverTarget={menuId}
        aria-label="更多复制选项" title="更多复制选项"><Icon name="expand" /></button>
      <span className="action-popover copy-menu" ref={menu} id={menuId} popover="auto" role="group" aria-label="复制范围">
        {options.map(option => <button className="control control--quiet" key={option.label} type="button" onClick={() => {
          menu.current?.hidePopover();
          void copy(option.text);
        }}>{option.label}</button>)}
      </span>
    </>}
    <span className={`copy-feedback${status.endsWith('failed') ? ' copy-feedback--error' : ''}`} role="status" hidden={!feedback}>{feedback}</span>
  </span>;
});
