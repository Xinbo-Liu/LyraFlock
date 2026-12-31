/** 业务口径候选只在浏览器内整理和预览，确认后仅交付表单字段。 */
import { Temporal } from '@js-temporal/polyfill';
import { useRef, useState } from 'react';
import type { DefinitionView, DomainDefinition } from '../api/client';

type Entry = DefinitionView['entries'][number];
const labels = {
  term: '业务概念', sheet: '工作表', column: '目标表头', basis: '定义依据',
  aliases: '别名', excluded: '排除表头', valid_from: '起始日期', valid_until: '截止日期',
};
type Fields = Record<keyof typeof labels, string>;
const keys = Object.keys(labels) as (keyof Fields)[];

function fields(rule?: DomainDefinition): Fields {
  return { term: rule?.term ?? '', sheet: rule?.sheet ?? '', column: rule?.column ?? '', basis: rule?.basis ?? '',
    aliases: rule?.aliases?.join('、') ?? '', excluded: rule?.excluded?.join('、') ?? '',
    valid_from: rule?.valid_from ?? '', valid_until: rule?.valid_until ?? '' };
}

function parseFields(draft: Fields): DomainDefinition {
  const list = (text: string) => text.split(/[、,，]/).map(value => value.trim()).filter(Boolean);
  const aliases = list(draft.aliases), excluded = list(draft.excluded);
  const term = draft.term.trim(), sheet = draft.sheet.trim(), column = draft.column.trim(), basis = draft.basis.trim();
  if (!basis || basis.length > 200 || !term || !column || !sheet) throw Error('请填写业务概念、工作表、目标表头和定义依据。');
  if (aliases.length > 8 || excluded.length > 8) throw Error('别名和排除表头各最多填写 8 项。');
  if ([term, sheet, column, ...aliases, ...excluded].some(value => !/^[\p{L}\p{N} _./（）()·%-]{1,80}$/u.test(value)))
    throw Error('概念、工作表和表头每项最多 80 字，可使用文字、数字、空格及 _ . / （ ） ( ) · % - 。');
  for (const group of [[term, ...aliases], [column, ...excluded]]) {
    if (new Set(group.map(value => value.toLowerCase())).size !== group.length)
      throw Error('概念与别名不能重复，目标表头不能列入排除项。');
  }
  for (const date of [draft.valid_from, draft.valid_until]) {
    if (!date) continue;
    try {
      if (date.length !== 10 || Temporal.PlainDate.from(date).toString() !== date) throw RangeError();
    } catch { throw Error('请核对业务日期，使用年-月-日格式。'); }
  }
  if (draft.valid_from && draft.valid_until && draft.valid_from > draft.valid_until) throw Error('截止日期不能早于起始日期。');
  return { term, sheet, column, basis, aliases, excluded, valid_from: draft.valid_from || null, valid_until: draft.valid_until || null };
}

export function DefinitionFacts({ rule }: { rule: DomainDefinition }) {
  return <dl className="definition-facts">
    <div><dt>业务概念</dt><dd>{rule.term}</dd></div>
    <div><dt>目标表头</dt><dd>{rule.sheet} / {rule.column}</dd></div>
    <div><dt>别名</dt><dd>{rule.aliases?.join('、') || '无'}</dd></div>
    <div><dt>排除表头</dt><dd>{rule.excluded?.join('、') || '无'}</dd></div>
    <div><dt>业务日期</dt><dd>{rule.valid_from || rule.valid_until
      ? `${rule.valid_from || '不限'} 至 ${rule.valid_until || '不限'}` : '不限'}</dd></div>
    <div><dt>定义依据</dt><dd>{rule.basis}</dd></div>
  </dl>;
}

export function DefinitionEditor({ entry, origin, onSubmit, onClose }: {
  entry?: Entry; origin: Entry['origin']; onSubmit: (rule: DomainDefinition) => void; onClose: () => void;
}) {
  const suggestion = useRef<HTMLTextAreaElement>(null);
  const [draft, setDraft] = useState(() => fields(entry?.definition));
  const [preview, setPreview] = useState<DomainDefinition>();
  const [error, setError] = useState('');
  function extract() {
    if (!suggestion.current) return;
    const patch: Partial<Fields> = {};
    for (const line of suggestion.current.value.split(/\r?\n/)) {
      const match = /^([^：:]+)[：:]\s*(.+)$/u.exec(line.trim());
      if (!match) continue;
      const key = keys.find(field => labels[field] === match[1].trim());
      if (!key) continue;
      if (patch[key]) { setError(`“${labels[key]}”出现多次，请只粘贴一个候选。`); return; }
      patch[key] = match[2].trim();
    }
    if (!Object.keys(patch).length) { setError('未找到对应字段，请按示例逐行填写。'); return; }
    suggestion.current.value = '';
    setDraft({ ...draft, ...patch });
    setError('');
  }
  return <section className="definition-editor" aria-label="口径候选">
    <h3>{preview ? '核对候选内容' : entry ? '修订业务口径' : '新增业务口径'} · {origin === 'agent' ? '智能体建议' : '人工填写'}</h3>
    {entry?.state === 'published' && <p className="notice">提交修订后，原口径会停用，重新审核发布后才能继续使用。</p>}
    {preview ? <>
      <DefinitionFacts rule={preview} />
      <p>提交后管理员可查看以上内容，审核发布后有权读取该版本的成员可见。</p>
      <div className="action-row">
        <button className="control control--primary" onClick={() => onSubmit(preview)}>{entry ? '提交修订' : '提交候选'}</button>
        <button className="control" onClick={() => setPreview(undefined)}>返回修改</button>
        <button className="control control--quiet" onClick={onClose}>取消</button>
      </div>
    </> : <>
      {origin === 'agent' && !entry && <>
        <label>粘贴智能体建议<textarea ref={suggestion} maxLength={3000} rows={4} autoComplete="off"
          placeholder={'业务概念：实际采集时间\n工作表：Data\n目标表头：实测时间\n定义依据：手册第 3 节'} /></label>
        <p>只粘贴建议，按下方字段名逐行填写。提取和预览都在本页完成，原文不会提交。</p>
        <button className="control" onClick={extract}>提取到表单</button>
      </>}
      <form autoComplete="off" onSubmit={event => {
        event.preventDefault();
        try { setPreview(parseFields(draft)); setError(''); }
        catch (reason) { setError(reason instanceof Error ? reason.message : '请核对填写内容。'); }
      }}>
        <div className="form-grid">{keys.map(key => {
          const date = key === 'valid_from' || key === 'valid_until';
          const multiple = key === 'aliases' || key === 'excluded';
          return <label key={key}>{labels[key]}{date || multiple ? '（选填）' : ''}
            <input type={date ? 'date' : 'text'} name={key} required={!date && !multiple}
              placeholder={multiple ? '多项用顿号分隔' : key === 'basis' ? '例如，手册第 3 节' : undefined}
              maxLength={key === 'basis' ? 200 : multiple ? 648 : 80} value={draft[key]}
              onChange={event => setDraft({ ...draft, [key]: event.target.value })} />
          </label>;
        })}</div>
        <p>适用日期以资料中的业务日期为准，包含起止两天。留空表示该端不限。</p>
        <div className="action-row">
          <button type="submit" className="control control--primary">预览候选</button>
          <button type="button" className="control" onClick={onClose}>取消</button>
        </div>
      </form>
      {error && <p role="alert">{error}</p>}
    </>}
  </section>;
}
