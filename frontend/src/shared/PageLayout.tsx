/** 统一工作台页标题、返回入口和操作区的排版。 */
import type { ReactNode, Ref } from 'react';
import { HelpPopover } from './HelpPopover';
import { Icon } from './Icon';

type HeadingProps = {
  title: string; actions?: ReactNode; headingRef?: Ref<HTMLHeadingElement>; help?: ReactNode;
  back?: { label: string; onClick: () => void };
};

export function PageHeading({ title, actions, headingRef, back, help }: HeadingProps) {
  const heading = <h1 ref={headingRef} tabIndex={headingRef ? -1 : undefined}>{title}</h1>;
  const titleLine = help
    ? <div className="help-label">{heading}<HelpPopover label={`${title}说明`}>{help}</HelpPopover></div>
    : heading;
  return <header className="page-heading"><div>
    {back ? <div className="page-title-with-back">
      <button type="button" className="control page-back" onClick={back.onClick}><Icon name="back" />返回{back.label}</button>
      {titleLine}
    </div> : titleLine}
  </div>{actions}</header>;
}

export function PageLayout({ children, className = '', ...heading }: HeadingProps & {
  children: ReactNode; className?: string;
}) {
  return <section className={`panel workspace-page ${className}`} aria-label={heading.title}>
    <PageHeading {...heading} />
    {children}
  </section>;
}

/** 无法进入页面时，说明原因并给出仍有权限访问的下一步。 */
export function PageNotice({ title, message, children, role = 'alert' }: {
  title: string; message: string; children: ReactNode; role?: 'alert' | 'status';
}) {
  return <section className="workspace-page page-notice" aria-label={title}>
    <div>
      <h1>{title}</h1>
      <p role={role}>{message}</p>
      {children}
    </div>
  </section>;
}

/** 只筛选已加载的内容，入口名称明确范围，避免误以为在搜索服务器。 */
export function PageSearch({ label, value, onChange, placeholder = label }: {
  label: string; placeholder?: string; value: string; onChange: (value: string) => void;
}) {
  return <label className="page-search"><Icon name="search" />
    <input className="field-control" type="search" aria-label={label} placeholder={placeholder}
      value={value} onChange={event => onChange(event.target.value)} />
  </label>;
}
