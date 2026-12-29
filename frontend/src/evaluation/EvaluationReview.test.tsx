/** 具名评阅的原请求对账，以及正文失效后迟到响应不能重新显示内容。 */
// @vitest-environment jsdom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { expect, it, vi } from 'vitest';
import { EvaluationReview } from './EvaluationReview';
import { ContentDistribution } from '../materials/ContentDistribution';
import { BusinessWorkbenchApiClient, BusinessWorkbenchApiError, type ContentAccess, type EvaluationAxisDetail, type EvaluationAxisPage, type SourcePreviewPage } from '../api/client';

const ref = (n: number) => `01940000-0000-7000-8000-${String(n).padStart(12, '0')}`;
const digest = `sha256:${'a'.repeat(64)}`;
function harness() {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const channels: Array<{ name: string; onmessage: (() => void) | null }> = [];
  vi.stubGlobal('BroadcastChannel', class {
    onmessage: (() => void) | null = null;
    constructor(public name: string) { channels.push(this); }
    close() { this.onmessage = null; }
  });
  const host = document.createElement('div'); document.body.append(host);
  const root = createRoot(host);
  const click = async (label: string) => act(async () => {
    const button = [...host.querySelectorAll('button')].find(item => item.textContent === label);
    if (!button) throw new Error(`缺少操作：${label}`);
    button.click();
  });
  const close = async () => {
    await act(async () => root.unmount()); host.remove(); vi.restoreAllMocks(); vi.unstubAllGlobals(); vi.useRealTimers();
  };
  return { host, root, channels, click, close };
}

it.each(['human', 'agent'] as const)('%s 评阅沿用丢失响应前的请求，结论采纳不触发重新构建', async method => {
  vi.useFakeTimers();
  const ui = harness();
  const client = new BusinessWorkbenchApiClient();
  const axis = 'generation_with_gold_evidence';
  const page: EvaluationAxisPage = { run_ref: ref(2), knowledge_version_ref: ref(3), authority_source: 'workbench',
    execution_finished_at: new Date().toISOString(), failure_code: null, decision: null,
    items: [{ sample_ref: ref(4), axis_code: axis, review_required: true, review_revision: 0, retired: false }], next_after: null };
  const now = Date.now();
  const detail: EvaluationAxisDetail = { sample_ref: ref(4), axis_code: axis, query_text: '截止日期是什么？',
    expected_retrieval_status: 'sufficient', expected_retrieval_reason_code: 'acceptable_evidence_bundle',
    expected_answer_status: 'sufficient', expected_answer_reason_code: 'acceptable_evidence_bundle',
    expected_facts: [{ claim_ref: ref(6), text: '截止日为六月三日', evidence_atom_refs: [] }],
    expected_numerics: [], actual_status: 'sufficient', actual_reason_code: 'acceptable_evidence_bundle', safety_failure_codes: [], required_output_missing: true,
    answer_text: '将在六月三日截止。', answer_claims: [{ text: '六月三日截止', citations: ['C1'] }],
    evidence: [{ citation_id: 'C1', source_version_ref: ref(8), material_ref: ref(9), content_digest: digest,
      location: '第 1 页', content: '提交截止日期为六月三日。' }],
    target: { sample_ref: ref(4), axis_code: axis, sample_digest: digest, output_digest: digest, evidence_digest: digest,
      rules_digest: digest, declared_claim_count: 1, required_claim_count: 1, required_numeric_count: 0 },
    target_digest: digest, review: null, review_revision: 0, access_revision: '1', content_binding_digest: digest,
    checked_at: new Date(now).toISOString(), expires_at: new Date(now+60000).toISOString() };
  vi.spyOn(client, 'evaluationAxes').mockResolvedValue(page);
  vi.spyOn(client, 'evaluationAxis').mockResolvedValue(detail);
  vi.spyOn(client, 'evaluationAxisAccess').mockImplementation(async () => ({ content_binding_digest: digest,
    access_revision: '99', checked_at: new Date().toISOString(), expires_at: new Date(Date.now()+60000).toISOString() }));
  const review = vi.spyOn(client, 'reviewEvaluation').mockRejectedValueOnce(new Error('响应丢失')).mockResolvedValue({
    request_ref: ref(10), revision: 1, review: { target: detail.target!, reviewer_identity_source: 'workbench', reviewer_ref: 'current-account',
      review_method: method, review_agent: method === 'agent' ? 'independent_reviewer' : null,
      reviewed_at: new Date().toISOString(), claims: { output_factual_count: 1, fully_supported_count: 1,
        unsupported_count: 0, citation_required_count: 1, correctly_cited_required_count: 1 },
      numerics: { evaluated_count: 0, correct_count: 0 } } });
  const finalize = vi.spyOn(client, 'finalizeEvaluation').mockResolvedValue({ decision: null, pending_review_count: 1 });
  const mutation = vi.spyOn(client, 'knowledgeMutation');
  try {
    await act(async () => ui.root.render(<EvaluationReview client={client} spaceRef={ref(1)} runRef={ref(2)} canGovern={false} onChange={() => {}} />));
    await act(async () => { const element = ui.host.querySelector('details')!; element.open = true; element.dispatchEvent(new Event('toggle')); });
    await ui.click('查看内容');
    expect(ui.host.textContent).toContain('提交截止日期为六月三日。');
    expect(ui.host.textContent).toContain('已找到可核对的相关资料');
    expect(ui.host.textContent).toContain('证据足以回答');
    expect(ui.host.textContent).toContain('已找到可引用的证据');
    const result = Array.from(ui.host.querySelectorAll('summary')).find(item => item.textContent?.startsWith('回答预期'))!;
    expect(result.textContent).toContain('回答预期与实际状态');
    expect(ui.host.querySelectorAll('.evaluation-result')).toHaveLength(2);
    expect(result.textContent).not.toContain('已找到可引用的证据');
    expect(result.textContent).not.toContain('acceptable_evidence_bundle');
    expect(result.closest('details')?.open).toBe(false);
    expect(result.closest('details')?.textContent).toContain('acceptable_evidence_bundle');
    expect(ui.host.querySelector('form')).toBeNull();
    expect(ui.host.textContent).not.toContain('判定本次评测');
    expect(review).not.toHaveBeenCalled();
    expect(finalize).not.toHaveBeenCalled();
    await act(async () => ui.root.render(<EvaluationReview client={client} spaceRef={ref(1)} runRef={ref(2)} canGovern onChange={() => {}} />));
    if (method === 'agent') {
      await act(async () => {
        const select = ui.host.querySelector('form select')! as HTMLSelectElement;
        select.value = 'agent'; select.dispatchEvent(new Event('change', { bubbles: true }));
      });
      await act(async () => {
        const input = ui.host.querySelector('form input:not([type])')!;
        Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, 'independent_reviewer');
        input.dispatchEvent(new Event('input', { bubbles: true }));
      });
    }
    await act(async () => {
      ui.host.querySelectorAll('input[type="number"]').forEach((input, index) => {
        Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(input, index < 3 ? '1' : '0');
        input.dispatchEvent(new Event('input', { bubbles: true }));
      });
    });
    // 用可控时钟穿过原 60 秒截止，权限续期不改动正在编辑的表单或重复读取答案。
    for (let index = 0; index < 32; index++) await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
    expect((ui.host.querySelector('input[type="number"]') as HTMLInputElement)?.value).toBe('1');
    expect(client.evaluationAxis).toHaveBeenCalledTimes(1);
    expect(client.evaluationAxisAccess).toHaveBeenCalled();
    expect(ui.host.textContent).toContain('提交截止日期为六月三日。');
    await act(async () => ui.host.querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true })));
    expect(ui.host.textContent).toContain('响应丢失');
    expect((ui.host.querySelector('form select') as HTMLSelectElement).disabled).toBe(true);
    await act(async () => ui.host.querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true })));
    expect(review).toHaveBeenCalledTimes(2);
    expect(review.mock.calls[0][4]).toEqual(review.mock.calls[1][4]);
    expect(review.mock.calls[0][4]).toMatchObject({ review_method: method,
      review_agent: method === 'agent' ? 'independent_reviewer' : null });
    await ui.click('判定本次评测');
    expect(finalize).toHaveBeenCalledWith(ref(1), ref(2));
    expect(ui.host.textContent).toContain('还有 1 项生成结果需要评阅');
    await act(async () => ui.root.render(<EvaluationReview client={client} spaceRef={ref(1)} runRef={ref(2)} canGovern={false} onChange={() => {}} />));
    expect(ui.host.textContent).toContain('提交截止日期为六月三日。');
    expect(ui.host.querySelector('form')).toBeNull();
    expect(ui.host.textContent).not.toContain('判定本次评测');
    expect(review).toHaveBeenCalledTimes(2);
    expect(finalize).toHaveBeenCalledTimes(1);
    expect(mutation).not.toHaveBeenCalled();
  } finally { await ui.close(); }
});

it('检索轴的实际充分状态只表示找到相关资料', async () => {
  const ui = harness();
  const client = new BusinessWorkbenchApiClient();
  const axis = 'retrieval_authorization_sufficiency';
  const now = Date.now();
  vi.spyOn(client, 'evaluationAxes').mockResolvedValue({
    run_ref: ref(2), knowledge_version_ref: ref(3), authority_source: 'workbench',
    execution_finished_at: new Date(now).toISOString(), failure_code: null, decision: null,
    items: [{ sample_ref: ref(4), axis_code: axis, review_required: false, review_revision: 0, retired: false }],
    next_after: null
  });
  const detail: EvaluationAxisDetail = {
    sample_ref: ref(4), axis_code: axis, query_text: '实际并网日期是什么？',
    expected_retrieval_status: 'sufficient', expected_retrieval_reason_code: 'acceptable_evidence_bundle',
    expected_answer_status: 'insufficient_evidence', expected_answer_reason_code: 'no_acceptable_evidence_bundle',
    expected_facts: [], expected_numerics: [], actual_status: 'sufficient',
    actual_reason_code: 'acceptable_evidence_bundle', safety_failure_codes: [], required_output_missing: false,
    answer_text: null, answer_claims: [], evidence: [], target: null, target_digest: null,
    review: null, review_revision: 0, access_revision: '1', content_binding_digest: digest,
    checked_at: new Date(now).toISOString(), expires_at: new Date(now + 60000).toISOString()
  };
  vi.spyOn(client, 'evaluationAxis').mockResolvedValue(detail);
  try {
    await act(async () => ui.root.render(<EvaluationReview client={client} spaceRef={ref(1)} runRef={ref(2)} canGovern={false} onChange={() => {}} />));
    await act(async () => { const element = ui.host.querySelector('details')!; element.open = true; element.dispatchEvent(new Event('toggle')); });
    await ui.click('查看内容');
    expect(ui.host.textContent).toContain('已找到可核对的相关资料');
    expect(ui.host.textContent).toContain('相关资料已通过检索与授权检查');
    expect(ui.host.textContent).toContain('没有可用于回答的证据');
    expect(ui.host.textContent).not.toContain('证据足以回答');
    expect(ui.host.textContent).toContain('检索预期与实际状态');
    vi.mocked(client.evaluationAxis).mockResolvedValueOnce({ ...detail, actual_reason_code: null });
    await ui.click('重新核对内容');
    expect(ui.host.querySelectorAll('.evaluation-result')).toHaveLength(3);
    expect(ui.host.textContent).toContain('实际检索');
    expect(ui.host.textContent).not.toContain('检索预期与实际状态');
    expect(document.activeElement).toBe(ui.host.querySelector('.evaluation-content h3'));
    expect(document.activeElement?.textContent).toContain('样本 00000004');
    await ui.click('关闭内容');
    expect(document.activeElement?.textContent).toBe('查看内容');
    expect(ui.host.querySelector('.evaluation-content')).toBeNull();
  } finally { await ui.close(); }
});

it.each(['accept', 'reject'] as const)('%s 结论只说明开发检查，不改变空间活动版本', async decision => {
  const ui = harness();
  const client = new BusinessWorkbenchApiClient();
  vi.spyOn(client, 'evaluationAxes').mockResolvedValue({
    run_ref: ref(2), knowledge_version_ref: ref(3), authority_source: 'workbench',
    execution_finished_at: new Date().toISOString(), failure_code: null, items: [], next_after: null,
    decision: { decision, release_decision: 'reject', result_digest: digest, failure_code: null,
      coverage_gap_count: 0, coverage_gaps: [], quality_failure_count: 0, quality_failures: [],
      safety_failure_codes: [], limitation_codes: [] }
  });
  try {
    await act(async () => ui.root.render(<EvaluationReview client={client} spaceRef={ref(1)} runRef={ref(2)} canGovern={false} onChange={() => {}} />));
    await act(async () => { const element = ui.host.querySelector('details')!; element.open = true; element.dispatchEvent(new Event('toggle')); });
    expect(ui.host.textContent).toContain(decision === 'accept' ? '本次问答质量检查达到检查标准' : '本次问答质量检查未达到检查标准');
    expect(ui.host.textContent).toContain('与此评测结论无关');
    expect(ui.host.textContent).not.toContain('不能启用');
  } finally { await ui.close(); }
});

it('同一运行重新读取被拒绝后清除原判定与选中题目', async () => {
  const ui = harness(), client = new BusinessWorkbenchApiClient();
  vi.spyOn(client, 'evaluationAxes').mockResolvedValueOnce({
    run_ref: ref(2), knowledge_version_ref: ref(3), authority_source: 'workbench',
    execution_finished_at: new Date().toISOString(), failure_code: 'original_result', decision: null,
    items: [{ sample_ref: ref(4), axis_code: 'end_to_end', review_required: false, review_revision: 0, retired: false }], next_after: null,
  }).mockRejectedValue(new BusinessWorkbenchApiError('查看权限已变化', 'evaluation_content_unavailable', '', 403));
  let late!: (value: EvaluationAxisDetail) => void;
  vi.spyOn(client, 'evaluationAxis').mockReturnValue(new Promise(resolve => { late = resolve; }));
  try {
    await act(async () => ui.root.render(<EvaluationReview client={client} spaceRef={ref(1)} runRef={ref(2)} canGovern={false} onChange={() => {}} />));
    await act(async () => { const element = ui.host.querySelector('details')!; element.open = true; element.dispatchEvent(new Event('toggle')); });
    await ui.click('查看内容'); await ui.click('读取首页');
    expect(ui.host.textContent).toContain('查看权限已变化');
    expect(ui.host.textContent).not.toContain('original_result');
    expect(ui.host.textContent).not.toContain(ref(4));
    expect(ui.host.querySelector('[aria-label="评测内容"]')).toBeNull();
    const now = Date.now();
    await act(async () => late({ sample_ref: ref(4), axis_code: 'end_to_end', query_text: '失权前的迟到问题',
      expected_retrieval_status: 'sufficient', expected_retrieval_reason_code: 'acceptable_evidence_bundle',
      expected_answer_status: 'sufficient', expected_answer_reason_code: 'acceptable_evidence_bundle',
      expected_facts: [], expected_numerics: [], actual_status: 'sufficient', actual_reason_code: 'acceptable_evidence_bundle',
      safety_failure_codes: [], required_output_missing: false, answer_text: '失权前的迟到正文', answer_claims: [], evidence: [],
      target: null, target_digest: null, review: null, review_revision: 0, access_revision: '1', content_binding_digest: digest,
      checked_at: new Date(now).toISOString(), expires_at: new Date(now + 60000).toISOString() }));
    expect(ui.host.textContent).not.toContain('失权前的迟到');
    await ui.click('读取首页');
    expect(client.evaluationAxes).toHaveBeenCalledTimes(3);
  } finally { await ui.close(); }
});

it('预览和评阅共用失效处理，撤权后迟到正文与截止时刻都不能保留内容', async () => {
  vi.useFakeTimers();
  const ui = harness();
  const client = new BusinessWorkbenchApiClient();
  let resolve!: (value: SourcePreviewPage) => void;
  const pending = new Promise<SourcePreviewPage>(done => { resolve = done; });
  const now = Date.now();
  const content: SourcePreviewPage = { source_version_ref: ref(8), after_ref: null, content_binding_digest: digest,
    access_revision: '1', checked_at: new Date(now).toISOString(),
    expires_at: new Date(now+3000).toISOString(), items: [{ material_ref: ref(9), material_kind: 'prose', text: '受限原文', truncated: false }], next_after_ref: null };
  vi.spyOn(client, 'sourcePreview').mockReturnValueOnce(pending).mockResolvedValue(content);
  let renewed!: (value: ContentAccess) => void;
  vi.spyOn(client, 'sourcePreviewAccess').mockReturnValue(new Promise(done => { renewed = done; }));
  try {
    await act(async () => ui.root.render(<ContentDistribution client={client} spaceRef={ref(1)} versionRef={ref(8)} />));
    await act(async () => { ui.channels.forEach(channel => channel.onmessage?.()); resolve(content); });
    expect(ui.host.textContent).not.toContain('受限原文');
    await ui.click('重新读取首页');
    expect(ui.host.textContent).toContain('受限原文');
    await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
    expect(ui.host.textContent).not.toContain('受限原文');
    await act(async () => { renewed({ ...content, checked_at: new Date().toISOString(),
      expires_at: new Date(Date.now()+60000).toISOString() }); });
    expect(ui.host.textContent).not.toContain('受限原文');
  } finally { await ui.close(); }
});
