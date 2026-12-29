/** 按当前空间能力查看或修改问题、事实和完整数值；正文授权失效由外层清除内容。 */
import type { KnowledgeClient } from '../api/knowledgeClient';
import { useCallback, useState } from 'react';
import { type EvaluationSampleDetail, type EvaluationSampleEditRequest, type EvaluationNumericStandard, type EvaluationSampleEvidence } from '../api/client';
import { EvaluationResult } from './EvaluationResult';
import { useAuthorizedContent } from '../shared/useAuthorizedContent';

type Complexity = EvaluationSampleEditRequest['query_complexity'][number];
const complexityNames: Record<Complexity, string> = {
  single_fact: '单项事实', multi_group: '多组信息', conflict: '信息冲突', disambiguation: '澄清不同含义'
};
type NumberDraft = { id: string; value: EvaluationNumericStandard; claims: string[] };

function StructuredField({ label, value, nullable, onChange }: {
  label: string; value: EvaluationNumericStandard['qualifier']; nullable: boolean;
  onChange: (value: EvaluationNumericStandard['qualifier']) => void;
}) {
  const [text, setText] = useState(value === null ? '' : JSON.stringify(value, null, 2));
  return <label>{label}<textarea value={text} maxLength={8192} onChange={event => {
    const raw = event.target.value; setText(raw);
    try {
      const parsed: unknown = raw.trim() === '' && nullable ? null : JSON.parse(raw);
      if (parsed !== null && (typeof parsed !== 'object' || Array.isArray(parsed))) throw new Error('object_required');
      if (parsed === null && !nullable) throw new Error('object_required');
      onChange(parsed as EvaluationNumericStandard['qualifier']); event.target.setCustomValidity('');
    } catch { event.target.setCustomValidity('请填写完整对象；无附加口径时可留空。'); }
  }} /></label>;
}

export function EvaluationSampleEditor({ sample, canGovern, disabled, onSave, onClose, client, spaceRef }: {
  sample: EvaluationSampleDetail; canGovern: boolean; disabled: boolean; onSave: (body: EvaluationSampleEditRequest) => void;
  client: KnowledgeClient; spaceRef: string; onClose: () => void;
}) {
  const [query, setQuery] = useState(sample.query_text);
  const [route, setRoute] = useState(sample.query_route);
  const [complexity, setComplexity] = useState(sample.query_complexity);
  const [texts, setTexts] = useState(sample.claims.map(item => item.text));
  const [numbers, setNumbers] = useState<NumberDraft[]>(() => sample.numeric_tuples.map((value, index) => ({ value, id: String(index),
    claims: sample.claims.filter(claim => claim.numeric_tuple_ordinals.includes(index + 1)).map(claim => claim.claim_ref) })));
  const renew = useCallback((value: EvaluationSampleEvidence, signal: AbortSignal) =>
    client.evaluationSampleAccess(spaceRef, value.dataset_ref, value.sample_ref, value.definition_digest, signal), [client, spaceRef]);
  const evidence = useAuthorizedContent<EvaluationSampleEvidence>(client, spaceRef, renew);
  const changeNumber = (index: number, change: Partial<EvaluationNumericStandard>) =>
    setNumbers(current => current.map((item, offset) => offset === index ? { ...item, value: { ...item.value, ...change } } : item));
  const commonEvidence = (refs: string[]) => sample.evidence_atom_refs.filter(ref =>
    refs.length > 0 && refs.every(claimRef => sample.claims.find(claim => claim.claim_ref === claimRef)?.evidence_atom_refs.includes(ref)));
  const numberLabels = { entity_ref: '业务对象', metric_ref: '指标', value_decimal: '标准数值', unit_ref: '单位', scale: '倍率' } as const;
  return <div className="evaluation-sample">
    <form onSubmit={event => { event.preventDefault(); if (!canGovern) return; onSave({ definition_digest: sample.definition_digest,
      query_text: query, query_route: route, query_complexity: complexity,
      numeric_tuples: numbers.map(item => item.value),
      claims: sample.claims.map((item, index) => ({ claim_ref: item.claim_ref, text: texts[index],
        numeric_tuple_ordinals: numbers.flatMap((value, offset) => value.claims.includes(item.claim_ref) ? [offset + 1] : []) })) }); }}>
      {canGovern ? <label>评测问题<textarea disabled={disabled} required maxLength={8192} value={query}
        onChange={event => setQuery(event.target.value)} /></label>
        : <div className="evaluation-text"><h4>评测问题</h4><p>{sample.query_text}</p></div>}
      <div className="evaluation-outcomes">
        <EvaluationResult title="检索预期" retrieval status={sample.expected_retrieval_status} reason={sample.expected_retrieval_reason_code} />
        <EvaluationResult title="回答预期" status={sample.expected_answer_status} reason={sample.expected_answer_reason_code} />
      </div>
      <p>本题查询资料：{sample.selected_source_refs.length
        ? `已指定 ${sample.selected_source_refs.length} 份资料`
        : '自动使用当前可访问资料；若来源信息冲突，请指定资料后重试'}</p>
      <details onToggle={event => { if (!event.currentTarget.open) evidence.clear(''); }}><summary className="disclosure-trigger">核对本题原文</summary>
        <p>按当前权限读取原资料。请核对标准事实，原文未给出答案时可继续检索，但不能编造。</p>
        {canGovern && <p>保存修改后先核对标准，再确认评测定义。</p>}
        {sample.selected_source_refs.length > 0 &&
          <small className="reference">来源引用：{sample.selected_source_refs.join('、')}</small>}
        {sample.evidence_atom_refs.map((ref, index) => <button type="button" className="control" key={ref} disabled={evidence.busy} onClick={() => void evidence.load(signal =>
          client.evaluationSampleEvidence(spaceRef, sample.dataset_ref, sample.sample_ref, ref, sample.definition_digest, signal))}>原文片段 {index + 1}</button>)}
        {evidence.message && <p role="status">{evidence.message}</p>}
        {evidence.value && <article><p>{evidence.value.location}</p>
          <pre className="source-preview-text">{evidence.value.content}</pre>
          <small className="reference">来源版本：{evidence.value.source_version_ref}</small></article>}
      </details>
      <fieldset disabled={disabled || !canGovern}>
        {sample.claims.map((item, index) => canGovern ? <label key={item.claim_ref}>标准事实 {index + 1}
          <textarea required maxLength={65536} value={texts[index]}
            onChange={event => setTexts(current => current.map((text, offset) => offset === index ? event.target.value : text))} />
        </label> : <div className="evaluation-text" key={item.claim_ref}>
          <h4>标准事实 {index + 1}</h4><p>{item.text}</p>
        </div>)}
        <details><summary className="disclosure-trigger">问题类型与数值标准</summary>
          <label>预期查找方式<select value={route} onChange={event => setRoute(event.target.value as typeof route)}>
            <option value="hybrid">按含义及关键词查找</option><option value="exact_identifier">按明确编号查找</option>
          </select></label>
          <fieldset><legend>问题复杂度（至少一项）</legend>{Object.entries(complexityNames).map(([code, label]) =>
            <label key={code}><input type="checkbox" checked={complexity.includes(code as Complexity)}
              onChange={event => setComplexity(current => event.target.checked ? [...current, code as Complexity]
                : current.filter(item => item !== code))} />{label}</label>)}</fieldset>
          {canGovern && <p>草稿中的空项表示尚未识别，请先核对原文。确认标准时，原文未说明的对象、指标、单位或期间可留空；已说明的内容需要补全。不用当前日期或常识补齐，影响结论的缺口请在题目与标准中写明。</p>}
          {numbers.map((item, index) => <fieldset key={item.id}><legend>数值标准 {index + 1}</legend>
            {Object.entries(numberLabels).map(([key, label]) => <label key={key}>{label}
              <input required={key === 'value_decimal' || key === 'scale'} maxLength={key.endsWith('_ref') ? 1024 : 128}
                value={item.value[key as keyof typeof numberLabels] ?? ''}
                onChange={event => changeNumber(index, { [key]: event.target.value || (key.endsWith('_ref') ? null : '') })} /></label>)}
            <label>币种（无币种可留空）<input pattern="[A-Z]{3}" maxLength={3} value={item.value.currency ?? ''}
              onChange={event => changeNumber(index, { currency: event.target.value || null })} /></label>
            {item.value.period_or_as_of === null || typeof item.value.period_or_as_of === 'string' ? <label>期间或时点（未说明可留空）<input maxLength={1024}
              value={item.value.period_or_as_of ?? ''} onChange={event => changeNumber(index, { period_or_as_of: event.target.value || null })} /></label>
              : <StructuredField label="原期间结构" value={item.value.period_or_as_of} nullable={false}
                onChange={value => { if (value) changeNumber(index, { period_or_as_of: value }); }} />}
            <details><summary className="disclosure-trigger">附加业务口径与误差</summary>
              <StructuredField label="附加口径（保留原字段含义，无额外限制可留空）" value={item.value.qualifier} nullable
                onChange={value => changeNumber(index, { qualifier: value })} />
              <label>允许的绝对误差<input required maxLength={128}
                value={item.value.tolerance_policy === 'exact' ? '0' : item.value.tolerance_policy.maximum_absolute_error}
                onChange={event => changeNumber(index, { tolerance_policy: event.target.value === '0' ? 'exact'
                  : { kind: 'absolute_decimal', maximum_absolute_error: event.target.value } })} /></label>
            </details>
            <fieldset><legend>此数值属于哪些标准事实</legend>{sample.claims.map((claim, offset) => <label key={claim.claim_ref}>
              <input type="checkbox" checked={item.claims.includes(claim.claim_ref)} onChange={event => setNumbers(current =>
                current.map((draft, numberIndex) => {
                  if (numberIndex !== index) return draft;
                  const claims = event.target.checked ? [...draft.claims, claim.claim_ref] : draft.claims.filter(ref => ref !== claim.claim_ref);
                  const allowed = commonEvidence(claims);
                  return { ...draft, claims, value: { ...draft.value,
                    evidence_atom_refs: draft.value.evidence_atom_refs.filter(ref => allowed.includes(ref)) } };
                }))} />
              标准事实 {offset + 1}</label>)}</fieldset>
            <fieldset><legend>支持该数值的原文片段</legend>{commonEvidence(item.claims).map(ref => <label key={ref}>
              <input type="checkbox" checked={item.value.evidence_atom_refs.includes(ref)} onChange={event => changeNumber(index, {
                evidence_atom_refs: event.target.checked ? [...item.value.evidence_atom_refs, ref].sort()
                  : item.value.evidence_atom_refs.filter(value => value !== ref) })} />
              原文片段 {sample.evidence_atom_refs.indexOf(ref) + 1}</label>)}
              {!commonEvidence(item.claims).length && <p>这些事实没有共同支持片段，请分别填写对应的数值标准。</p>}
            </fieldset>
            {canGovern && <button className="control" type="button" onClick={() => setNumbers(current => current.filter((_, offset) => offset !== index))}>移除数值标准</button>}
          </fieldset>)}
          {canGovern && <button className="control" type="button" disabled={!sample.claims.length} onClick={() => setNumbers(current => [...current,
            { id: crypto.randomUUID(), claims: [sample.claims[0].claim_ref], value: { entity_ref: null, metric_ref: null, value_decimal: '', unit_ref: null,
              scale: '1', currency: null, period_or_as_of: null, qualifier: null, tolerance_policy: 'exact',
              evidence_atom_refs: sample.claims[0].evidence_atom_refs } }])}>补充数值标准</button>}
        </details>
      </fieldset>
      <div className="action-row">
        {canGovern && <button className="control control--primary" type="submit" disabled={disabled || !complexity.length || numbers.some(item => !item.claims.length || !item.value.evidence_atom_refs.length)}>保存题目修改</button>}
        <button type="button" className="control" disabled={disabled} onClick={onClose}>{canGovern ? '取消编辑' : '返回题集'}</button>
      </div>
    </form>
  </div>;
}
