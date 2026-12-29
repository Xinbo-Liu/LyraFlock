/** 按字段编辑实例参数限制；部署限制始终保留，标量值不接受脚本或任意 JSON。 */
import { useState } from 'react';
import type { McpAdmission, McpPluginConfiguration } from '../api/client';

type Constraint = McpPluginConfiguration['tools'][number]['constraints'][number];
type Scalar = NonNullable<Constraint['allowed_values']>[number];
const scalarText = (value: Scalar) => JSON.stringify(value);
const emptyRule = (pointer: string): Constraint => ({ pointer, required: true, allowed_values: null,
  minimum: null, maximum: null, max_length: null });

export function mcpImpreciseConstraintFields(configuration: McpPluginConfiguration, admission: McpAdmission | null): string[] {
  const fields = new Set<string>();
  for (const tool of configuration.tools) {
    const rules = [...tool.constraints, ...(admission?.permissions[tool.authorization_ref]?.constraints ?? [])];
    for (const rule of rules) {
      const numbers: [string, Scalar][] = [['最小值', rule.minimum], ['最大值', rule.maximum], ['文本最大长度', rule.max_length],
        ...(rule.allowed_values ?? []).map((value, index): [string, Scalar] => [`允许值 ${index + 1}`, value])];
      for (const [field, value] of numbers) {
        if (typeof value === 'number' && Number.isInteger(value) && !Number.isSafeInteger(value)) {
          fields.add(`${tool.remote_name} · ${rule.pointer} · ${field}`);
        }
      }
    }
  }
  return [...fields];
}

export function McpParameterConstraints({ value, deployed, onChange }: {
  value: Constraint[]; deployed: Constraint[]; onChange: (value: Constraint[]) => void;
}) {
  const [pointer, setPointer] = useState('');
  const paths = [...deployed.map(rule => rule.pointer), ...value.map(rule => rule.pointer)
    .filter(path => !deployed.some(rule => rule.pointer === path))];
  const validPointer = pointer.startsWith('/') && !/~(?![01])|[\u0000-\u001f]/.test(pointer)
    && !paths.includes(pointer) && pointer.length <= 512;
  const update = (rule: Constraint) => onChange(value.some(item => item.pointer === rule.pointer)
    ? value.map(item => item.pointer === rule.pointer ? rule : item) : [...value, rule]);
  return <details className="mcp-constraints"><summary className="disclosure-trigger">参数限制（{paths.length}）</summary>
    <p className="muted">留空沿用部署值。实例只能收紧部署限制。</p>
    <div className="mcp-parameters">{paths.map(path => {
      const base = deployed.find(rule => rule.pointer === path);
      const selected = value.find(rule => rule.pointer === path), rule = selected ?? base!;
      const allowed = rule.allowed_values ?? base?.allowed_values ?? null;
      const minimum = rule.minimum ?? base?.minimum ?? null, maximum = rule.maximum ?? base?.maximum ?? null;
      // 只按稳定的部署约束收起不适用的字段。保留已填内容，便于修正旧草稿中的冲突。
      const types = base?.allowed_values?.map(item => typeof item);
      const numeric = minimum !== null || maximum !== null;
      const text = (rule.max_length ?? base?.max_length ?? null) !== null;
      const showRange = numeric || (base?.max_length == null && (!types || types.includes('number')));
      const showLength = text || (base?.minimum == null && base?.maximum == null && (!types || types.includes('string')));
      return <fieldset key={path}><legend className="configuration-value">{path}</legend>
        {base && <p className="muted">部署要求：{base.required ? '必填' : '可选'}
          {base.allowed_values && `；允许 ${base.allowed_values.map(scalarText).join('、')}`}
          {base.minimum !== null && `；最小值 ${base.minimum}`}{base.maximum !== null && `；最大值 ${base.maximum}`}
          {base.max_length !== null && `；最长 ${base.max_length} 个字符`}</p>}
        <label className="checkbox-field"><input type="checkbox" checked={rule.required}
          disabled={base?.required && rule.required} onChange={event => update({ ...rule, required: event.target.checked })} />必填参数</label>
        {(showRange || showLength) && <div className="form-grid">
          {showRange && <label className="field">最小值<input className="field-control" type="number" step="any"
            value={rule.minimum ?? ''} min={base?.minimum ?? undefined} max={maximum ?? undefined}
            placeholder={base?.minimum === null || !base ? '不限' : `继承 ${base.minimum}`}
            onChange={event => update({ ...rule, minimum: event.target.value === '' ? null : event.target.valueAsNumber })} /></label>}
          {showRange && <label className="field">最大值<input className="field-control" type="number" step="any"
            value={rule.maximum ?? ''} min={minimum ?? undefined} max={base?.maximum ?? undefined}
            placeholder={base?.maximum === null || !base ? '不限' : `继承 ${base.maximum}`}
            onChange={event => update({ ...rule, maximum: event.target.value === '' ? null : event.target.valueAsNumber })} /></label>}
          {showLength && <label className="field">文本最大长度<input className="field-control" type="number" step={1} min={0}
            max={base?.max_length ?? 65536} value={rule.max_length ?? ''}
            placeholder={base?.max_length === null || !base ? '不限' : `继承 ${base.max_length}`}
            onChange={event => update({ ...rule, max_length: event.target.value === '' ? null : event.target.valueAsNumber })} /></label>}
        </div>}
        <AllowedValues value={allowed} deployed={base?.allowed_values ?? null}
          onChange={allowed_values => update({ ...rule, allowed_values })} />
        {!rule.required && allowed === null && !numeric && !text
          && <p className="error-banner" role="alert">此字段尚无限制，请设为必填、填写范围或移除此实例规则。</p>}
        {selected && <button className="control" type="button"
          onClick={() => onChange(value.filter(item => item.pointer !== path))}>{base ? '恢复部署限制' : '移除参数限制'} {path}</button>}
      </fieldset>;
    })}</div>
    <div className="mcp-add-parameter"><label className="field">新增参数路径<input className="field-control" maxLength={512}
      value={pointer} placeholder="/filters/tag" onChange={event => setPointer(event.target.value)} /></label>
    <button className="control" type="button" disabled={!validPointer || paths.length >= 64}
      onClick={() => { if (validPointer) { onChange([...value, emptyRule(pointer)]); setPointer(''); } }}>添加参数限制</button>
    </div>
    <details><summary className="disclosure-trigger">参数路径写法</summary>
      <p>对象层级用 / 分隔，例如 /filters/tag。字段名中的 / 与 ~ 分别写作 ~1 与 ~0。</p>
    </details>
  </details>;
}

function AllowedValues({ value, deployed, onChange }: {
  value: Scalar[] | null; deployed: Scalar[] | null; onChange: (value: Scalar[] | null) => void;
}) {
  const [kind, setKind] = useState('string'), [text, setText] = useState('');
  if (deployed) {
    const selected = value ?? deployed;
    const candidates = [...deployed, ...selected.filter(item => !deployed.some(option => scalarText(option) === scalarText(item)))];
    return <div className="mcp-allowed"><h4>允许的值</h4><p>至少保留一个</p>
      {candidates.map(item => {
        const key = scalarText(item), checked = selected.some(option => scalarText(option) === key);
        const approved = deployed.some(option => scalarText(option) === key);
        return <label className="checkbox-field configuration-value" key={key}><input type="checkbox" checked={checked}
          disabled={checked ? selected.length === 1 : !approved}
          onChange={event => onChange(event.target.checked ? [...selected, item]
            : selected.filter(option => scalarText(option) !== key))} />{key}{!approved && '（超出当前部署范围）'}</label>;
      })}</div>;
  }
  const candidate: Scalar = kind === 'null' ? null : kind === 'boolean' ? text === 'true' : kind === 'number' ? Number(text) : text;
  const canAdd = (kind !== 'number' || (text.trim() !== '' && Number.isFinite(candidate)))
    && (value?.length ?? 0) < 128 && !value?.some(item => scalarText(item) === scalarText(candidate));
  return <details className="mcp-value-editor"><summary className="disclosure-trigger">
    {value === null ? '限定允许的值' : `允许的值（${value.length}）`}</summary>
    {value?.map((item, index) => <p className="configuration-value" key={scalarText(item)}><code>{scalarText(item)}</code>{' '}
      <button className="control" type="button" onClick={() => onChange(value.length === 1 ? null : value.filter((_, position) => position !== index))}>
        移除允许值 {scalarText(item)}</button></p>)}
    <div className="form-grid"><label className="field">值类型<select className="field-control" value={kind}
      onChange={event => { setKind(event.target.value); setText(''); }}>
      <option value="string">文本</option><option value="number">数值</option>
      <option value="boolean">布尔值</option><option value="null">空值 null</option>
    </select></label>
      {kind === 'boolean' ? <label className="field">允许值<select className="field-control" value={text || 'false'}
        onChange={event => setText(event.target.value)}><option value="false">false</option><option value="true">true</option></select></label>
        : kind !== 'null' && <label className="field">允许值<input className="field-control" type={kind === 'number' ? 'number' : 'text'}
          step={kind === 'number' ? 'any' : undefined} value={text} onChange={event => setText(event.target.value)} /></label>}
    </div><button className="control" type="button" disabled={!canAdd}
      onClick={() => { if (canAdd) { onChange([...(value ?? []), candidate]); setText(''); } }}>添加允许值</button>
  </details>;
}
