/** 文件库内按需读取原评测；具名评阅接续持久结果，不重新占用模型或容器。 */
import type { KnowledgeClient } from '../api/knowledgeClient';
import { SourceCitations } from '../knowledge/SourceCitations';
import { useCallback, useEffect, useRef, useState } from 'react';
import {
  newOperationRef, type EvaluationAxisCursor, type EvaluationAxisDetail,
  type EvaluationAxisPage, type EvaluationReviewRequest
} from '../api/client';
import { EvaluationResult } from './EvaluationResult';
import { useAuthorizedContent } from '../shared/useAuthorizedContent';
import { formatProjectTime } from '../shared/projectTime';

const axisNames: Record<string, string> = { query_plan: '查询理解', retrieval_authorization_sufficiency: '检索、访问与证据充分性',
  generation_with_gold_evidence: '依据标准证据生成回答', end_to_end: '端到端问答' };
const checkStatuses: Record<string, string> = {
  fail: '未达到阈值', missing: '缺少观察结果', not_applicable: '本项不适用', pass: '达到阈值'
};
const messageOf = (error: unknown) => error instanceof Error ? error.message : '操作未完成，请重新核对原记录。';

export function EvaluationReview({ client, spaceRef, runRef, canGovern, onChange }: {
  client: KnowledgeClient; spaceRef: string; runRef: string; canGovern: boolean; onChange: () => void;
}) {
  const [open, setOpen] = useState(false);
  const [page, setPage] = useState<EvaluationAxisPage | null>(null);
  const [after, setAfter] = useState<EvaluationAxisCursor>();
  const [selected, setSelected] = useState<EvaluationAxisCursor | null>(null);
  const opener = useRef<HTMLButtonElement>(null);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState('');
  const generation = useRef(0);
  const load = useCallback(async (cursor?: EvaluationAxisCursor) => {
    const current = ++generation.current;
    setBusy(true); setMessage('');
    try {
      const result = await client.evaluationAxes(spaceRef, runRef, cursor);
      if (generation.current === current) { setPage(result); setAfter(cursor); }
    } catch (error) {
      if (generation.current === current) { setPage(null); setSelected(null); setAfter(undefined); setMessage(messageOf(error)); }
    }
    finally { if (generation.current === current) setBusy(false); }
  }, [client, spaceRef, runRef]);
  useEffect(() => {
    if (open) void load();
    else { setPage(null); setSelected(null); setMessage(''); }
    return () => { generation.current++; };
  }, [open, load]);
  const finalize = async () => {
    if (!canGovern) return;
    const current = ++generation.current;
    setBusy(true); setMessage('');
    try {
      const result = await client.finalizeEvaluation(spaceRef, runRef);
      if (generation.current !== current) return;
      if (result.decision) {
        setPage(prior => prior && { ...prior, decision: result.decision });
        setSelected(null); onChange();
      } else setMessage(`还有 ${result.pending_review_count} 项生成结果需要评阅。可逐页查看。`);
    } catch (error) {
      if (generation.current === current) setMessage(`${messageOf(error)} 继续核对本次评测，不会重新执行生成。`);
    } finally { if (generation.current === current) setBusy(false); }
  };
  return <details className="evaluation-review" onToggle={event => setOpen(event.currentTarget.open)}>
    <summary className="disclosure-trigger">评测结果与评阅</summary>
    {open && <>
      <details><summary>评阅说明</summary><p>查看本次真实观察，核对标准事实、生成回答和原文。评阅只用于本次问答质量检查，不改变空间活动知识版本。</p></details>
      {message && <p role="status">{message}</p>}
      {page && <>
        <p>{page.authority_source === 'workbench' ? '隔离工作台验证' : '正式应用身份验证'} ·
          {page.execution_finished_at ? '执行已结束' : '执行尚未结束'}</p>
        {page.failure_code && <p>本次执行未完成（代码：<code>{page.failure_code}</code>）。请查看原操作和关联运行日志。</p>}
        {page.decision && <div className="notice">
          <p>{page.decision.result_kind === 'canceled' ? '本次问答质量检查已取消。'
            : page.failure_code || page.decision.result_kind === 'failed_infrastructure' ? '本次问答质量检查执行失败。'
            : page.decision.decision === 'accept' ? '本次问答质量检查达到检查标准。' : '本次问答质量检查未达到检查标准。'}</p>
          <details><summary>评测与发布的关系</summary><p>知识版本启用须通过构建完整性和当前使用权限核验，与此评测结论无关；发布流程按确认的空间策略接续。</p></details>
          {page.decision.release_decision === 'reject' && <p>本次结果不构成完整生产交付验收。</p>}
          {page.decision.safety_failure_codes.map(code => <p role="alert" key={code}>安全失败：<code>{code}</code></p>)}
          {page.decision.quality_failure_count > 0 && <p>有 {page.decision.quality_failure_count} 项指标未通过或缺少观察（最多显示前 50 项）。</p>}
          {page.decision.quality_failures.map((item, index) => <p key={index}>{item.axis_code === null ? '本次运行' : axisNames[item.axis_code] ?? item.axis_code} ·
            指标 <code>{item.metric_code}</code> {item.comparison === 'ge' ? '至少' : '不高于'} {item.threshold} · {checkStatuses[item.status] ?? '未识别检查结果'}（<code>{item.status}</code>）
            {item.cohort_code && <> · <code>{item.cohort_code}</code></>}</p>)}
          {page.decision.coverage_gap_count > 0 && <p>有 {page.decision.coverage_gap_count} 项覆盖缺件（最多显示前 50 项）。</p>}
          {page.decision.coverage_gaps.map(code => <p key={code}>缺少检查范围（代码：<code>{code}</code>）。请核对评测样本与实际观察。</p>)}
          {page.decision.limitation_codes.map(code => <p key={code}>本次交付验收受限（代码：<code>{code}</code>）。请核对评测范围与运行条件。</p>)}
        </div>}
        <div className="table-wrap evaluation-observations"><table aria-label="评测观察"><thead><tr><th>样本</th><th>检查项目</th><th>评阅</th><th>操作</th></tr></thead>
          <tbody>{page.items.map(item => <tr key={`${item.sample_ref}:${item.axis_code}`}>
            <td><details><summary className="disclosure-trigger">样本 {item.sample_ref.slice(-8)}</summary>
              <span className="reference">{item.sample_ref}</span></details></td><td>{axisNames[item.axis_code] ?? item.axis_code}</td>
            <td>{item.retired ? '资料已不可用' : item.review_required ? item.review_revision ? '已有评阅' : <strong>需要评阅</strong> : '自动检查'}</td>
            <td><button className={item.review_required && !item.review_revision && !item.retired ? 'control control--primary' : 'control'} disabled={busy || item.retired} onClick={event => {
              opener.current = event.currentTarget;
              setSelected(item);
            }}>查看内容</button></td>
          </tr>)}</tbody></table></div>
        {!page.items.length && <p>尚未保存逐项观察，请先查看原操作的执行状态。</p>}
      </>}
      <div className="action-row evaluation-decisions"><button className="control control--quiet" disabled={busy} onClick={() => void load()}>读取首页</button>
        {page?.next_after && <button className="control" disabled={busy} onClick={() => { setSelected(null); void load(page.next_after!); }}>下一页（50 项）</button>}
        {canGovern && page && !page.decision && <button className="control" disabled={busy || !page.execution_finished_at} onClick={() => void finalize()}>判定本次评测</button>}
      </div>
      {selected && <AxisReview key={`${runRef}:${selected.sample_ref}:${selected.axis_code}`} client={client}
        spaceRef={spaceRef} runRef={runRef} selected={selected} canGovern={canGovern} finalized={Boolean(page?.decision)}
        onClose={() => { setSelected(null); opener.current?.focus(); }} onSaved={() => { void load(after); onChange(); }} />}
    </>}
  </details>;
}

function AxisReview({ client, spaceRef, runRef, selected, canGovern, finalized, onClose, onSaved }: {
  client: KnowledgeClient; spaceRef: string; runRef: string; selected: EvaluationAxisCursor;
  canGovern: boolean; finalized: boolean; onClose: () => void; onSaved: () => void;
}) {
  const renew = useCallback((value: EvaluationAxisDetail, signal: AbortSignal) =>
    client.evaluationAxisAccess(spaceRef, runRef, value.sample_ref, value.axis_code, signal), [client, spaceRef, runRef]);
  const { value, message, busy, load, clear } = useAuthorizedContent<EvaluationAxisDetail>(client, spaceRef, renew);
  const read = useCallback(() => load(signal => client.evaluationAxis(spaceRef, runRef, selected.sample_ref, selected.axis_code, signal)),
    [client, spaceRef, runRef, selected.sample_ref, selected.axis_code, load]);
  useEffect(() => { void read(); return () => { clear(''); }; }, [read, clear]);
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => { heading.current?.focus(); }, []);
  const retrievalAxis = selected.axis_code === 'query_plan' || selected.axis_code === 'retrieval_authorization_sufficiency';
  // 仅合并同一维度完全相同的状态和原因，评阅结论仍由原流程决定。
  const sameOutcome = value && value.actual_status !== null &&
    value.actual_status === (retrievalAxis ? value.expected_retrieval_status : value.expected_answer_status) &&
    value.actual_reason_code === (retrievalAxis ? value.expected_retrieval_reason_code : value.expected_answer_reason_code);
  return <section className="management-card evaluation-content" aria-label="评测内容">
    <div className="section-title"><h3 ref={heading} tabIndex={-1}>
      {axisNames[selected.axis_code] ?? selected.axis_code} · 样本 {selected.sample_ref.slice(-8)}
    </h3>
      <button className="control" disabled={busy} onClick={() => void read()}>重新核对内容</button><button className="control" onClick={onClose}>关闭内容</button></div>
    {message && <p role="status">{message}</p>}
    {!value && <button className="control" disabled={busy} onClick={() => void read()}>重新核对并读取内容</button>}
    {value && <>
      <div className="evaluation-comparison">
        <div>
          <h4>问题与标准</h4><p className="evaluation-question">{value.query_text}</p>
          <ol className="evaluation-expected">{value.expected_facts.map(fact => <li key={fact.claim_ref}>{fact.text}</li>)}</ol>
          {value.expected_numerics.map((fields, index) => <dl key={index} className="evaluation-numeric">{fields.map(field =>
            <div key={field.label}><dt>{field.label}</dt><dd>{field.value}</dd></div>)}</dl>)}
          <h4>实际结果</h4>
          {value.safety_failure_codes.map(code => <p role="alert" key={code}>安全检查失败：<code>{code}</code></p>)}
          {value.answer_text === null ? <p>没有可评阅的生成回答。失败或缺少结果不能通过补写回答消除。</p>
            : <pre className="source-preview-text">{value.answer_text}</pre>}
          <div className="evaluation-outcomes">
            <EvaluationResult title={sameOutcome && retrievalAxis ? '检索预期与实际状态' : '检索预期'} retrieval status={value.expected_retrieval_status} reason={value.expected_retrieval_reason_code} />
            <EvaluationResult title={sameOutcome && !retrievalAxis ? '回答预期与实际状态' : '回答预期'} status={value.expected_answer_status} reason={value.expected_answer_reason_code} />
            {!sameOutcome && <EvaluationResult title={retrievalAxis ? '实际检索' : '实际回答'} retrieval={retrievalAxis}
              status={value.actual_status} reason={value.actual_reason_code} />}
          </div>
          {!!value.answer_claims.length && <details><summary className="disclosure-trigger">模型声明的事实与引用</summary><ol>
            {value.answer_claims.map((claim, index) => <li key={index}>{claim.text}（{claim.citations.join('、')}）</li>)}
          </ol></details>}
          {!!value.task_answer?.limitations?.length && <aside className="notice"><h4>回答限制</h4><ul>
            {value.task_answer.limitations.map((item, index) => <li key={index}>{item}</li>)}
          </ul></aside>}
          {!!value.task_answer?.citations?.length && <><h4>回答实际引用的来源</h4>
            <SourceCitations citations={value.task_answer.citations} /></>}
          {!!value.evidence.length && <><h4>检索得到的证据</h4><p>以下证据不一定被最终回答采用。</p>{value.evidence.map(item => <article className="evaluation-evidence" key={item.citation_id}>
            <strong>{item.citation_id} · {item.location}</strong><pre className="source-preview-text">{item.content}</pre>
          </article>)}</>}
        </div>
        {canGovern && value.target && !finalized && <ReviewForm key={`${value.target_digest}:${value.review_revision}`} value={value}
          submit={body => client.reviewEvaluation(spaceRef, runRef, selected.sample_ref, selected.axis_code, body)}
          onSaved={() => { void read(); onSaved(); }} />}
      </div>
      {value.review && <p>评阅方式：{value.review.review_method === 'agent' ? `代理 · ${value.review.review_agent}`
        : value.review.review_method === 'human' ? '人工' : '未记录'} · 责任账户：{value.review.reviewer_ref} ·
        评阅时间：{formatProjectTime(value.review.reviewed_at)} · 修订 {value.review_revision}</p>}
    </>}
  </section>;
}

function ReviewForm({ value, submit, onSaved }: {
  value: EvaluationAxisDetail; submit: (body: EvaluationReviewRequest) => Promise<unknown>; onSaved: () => void;
}) {
  const previous = value.review;
  const [method, setMethod] = useState<'human' | 'agent'>(previous?.review_method ?? 'human');
  const [agent, setAgent] = useState(previous?.review_agent ?? '');
  const [counts, setCounts] = useState({ total: previous ? String(previous.claims.output_factual_count) : '',
    supported: previous ? String(previous.claims.fully_supported_count) : '',
    cited: previous ? String(previous.claims.correctly_cited_required_count) : '',
    numericTotal: previous ? String(previous.numerics.evaluated_count) : '',
    numericCorrect: previous ? String(previous.numerics.correct_count) : '' });
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const pending = useRef<EvaluationReviewRequest | null>(null);
  const mounted = useRef(true);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  const target = value.target!;
  const countGroups = [
    ['回答事实', [['total', '事实总数'], ['supported', '证据完整数']]],
    ['标准引用', [['cited', `正确回答并引用数（共 ${target.required_claim_count} 项）`]]],
    ['数值核对', [['numericTotal', '核对总数'], ['numericCorrect', '含义和数值正确数']]],
  ] as const;
  const save = async () => {
    if (busy) return;
    setError('');
    if (!pending.current) {
      if (method === 'agent' && !agent.trim()) { setError('请填写实际执行评阅的代理标识。'); return; }
      if (Object.values(counts).some(text => !/^(0|[1-9][0-9]*)$/.test(text) || !Number.isSafeInteger(Number(text)))) {
        setError('请填写完整的非负整数计数。没有数值时也请明确填写 0。'); return;
      }
      const { total, supported, cited, numericTotal, numericCorrect } = Object.fromEntries(
        Object.entries(counts).map(([key, text]) => [key, Number(text)])) as Record<keyof typeof counts, number>;
      if (total < target.declared_claim_count || supported > total || cited > target.required_claim_count
        || numericTotal < target.required_numeric_count || numericCorrect > numericTotal) {
        setError('计数不能遗漏模型已声明事实或标准数值，正确数不能超过总数。'); return;
      }
      pending.current = { request_ref: newOperationRef(), expected_revision: value.review_revision,
        review_method: method, review_agent: method === 'agent' ? agent.trim() : null,
        target_digest: value.target_digest!, claims: { output_factual_count: total, fully_supported_count: supported,
          unsupported_count: total - supported, citation_required_count: target.required_claim_count,
          correctly_cited_required_count: cited }, numerics: { evaluated_count: numericTotal, correct_count: numericCorrect } };
    }
    setBusy(true);
    try {
      await submit(pending.current);
      if (mounted.current) { pending.current = null; onSaved(); }
    } catch (reason) {
      if (mounted.current) setError(`${messageOf(reason)} 再次提交会沿用原请求；内容或修订冲突时请重新读取。`);
    } finally { if (mounted.current) setBusy(false); }
  };
  return <form onSubmit={event => { event.preventDefault(); void save(); }}>
    <h4>内容评阅</h4>
    <details><summary className="disclosure-trigger">计数规则与安全检查</summary>
      <p>核对整个回答，包括未单独声明的事实。只有证据完整的事实才计入支持数。标准事实须同时答对且引用正确。</p>
      <p>数值核对包括遗漏的标准值。只有数值及含义都正确才计为正确，没有数值时填 0。自动安全检查不会被本次评阅覆盖。</p>
    </details>
    <label>本次评阅由<select value={method} disabled={busy || pending.current !== null}
      onChange={event => setMethod(event.target.value as 'human' | 'agent')}>
      <option value="human">人工执行</option><option value="agent">授权代理执行</option>
    </select></label>
    {method === 'agent' && <label>执行代理标识<input value={agent} disabled={busy || pending.current !== null}
      onChange={event => setAgent(event.target.value)} /></label>}
    {countGroups.map(([title, fields]) => <fieldset key={title} className="evaluation-counts" disabled={busy || pending.current !== null}>
      <legend>{title}</legend>
      {fields.map(([key, label]) => <label key={key}>{label}
        <input type="number" min="0" step="1" value={counts[key]}
          onChange={event => setCounts(prior => ({ ...prior, [key]: event.target.value }))} />
      </label>)}
    </fieldset>)}
    {error && <p role="alert">{error}</p>}
    <button className="control control--primary" disabled={busy} type="submit">{pending.current ? '按原请求核对并提交' : '保存本项评阅'}</button>
  </form>;
}
