/** 多种格式按需展开，只有明确点击格式才开始读取文件。 */
import { Icon } from './Icon';

export function FormatActions<T extends string>({ label, formats, busy, onChoose, iconOnly }: {
  label: string; iconOnly?: boolean; formats: readonly { extension: T; label: string }[]; busy: boolean; onChoose: (format: T) => void;
}) {
  const compact = iconOnly && formats.length === 1;
  const options = formats.map(format => <button key={format.extension} type="button"
    className={compact ? 'control control--icon' : 'control'} title={compact ? `${label} ${format.label}` : undefined}
    disabled={busy} onClick={event => {
      const panel = event.currentTarget.closest<HTMLDetailsElement>('details.format-actions');
      if (panel) {
        panel.open = false;
        panel.querySelector('summary')?.focus();
      }
      onChoose(format.extension);
    }}>
    {formats.length === 1 && <Icon name="download" />}
    {compact ? <span className="visually-hidden">{label} {format.label}</span>
      : <>{formats.length === 1 ? `${label} ` : <span className="visually-hidden">{label} </span>}{format.label}</>}
  </button>);
  if (formats.length < 2) return <>{options}</>;
  return <details className="format-actions">
    <summary className="control"><Icon name="download" />{label}<Icon name="expand" /></summary>
    <div className="action-row">{options}</div>
  </details>;
}
