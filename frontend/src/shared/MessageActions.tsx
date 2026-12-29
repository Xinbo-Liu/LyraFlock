/** 按阅读操作与辅助操作分组排列按钮；动作可用性、目标和数据读取由调用方负责。 */
import { useId, type ReactNode } from 'react';
import { Icon } from './Icon';

export function MessageActions({ children, secondary, label = '消息操作' }: {
  children?: ReactNode; secondary?: ReactNode; label?: string;
}) {
  const id = useId();
  if (!children && !secondary) return null;
  return <div className="message-actions" role="group" aria-label={label}>
    {children && <div className="message-actions-primary">{children}</div>}
    {secondary && <div className="message-actions-secondary">
      <button type="button" className="control control--quiet control--icon" title="更多消息操作"
        aria-label="更多消息操作" popoverTarget={id}><Icon name="more" /></button>
      <div className="action-popover message-more" id={id} popover="auto" role="group" aria-label="更多消息操作"
        onClick={event => {
          const button = (event.target as Element).closest('button');
          if (button && !button.closest('.copy-tools')) event.currentTarget.hidePopover?.();
        }}>{secondary}</div>
    </div>}
  </div>;
}
