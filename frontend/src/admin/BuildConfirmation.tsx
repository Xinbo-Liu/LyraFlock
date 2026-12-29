/** 按文档诊断范围核对不可变来源版本；整空间发布由发布工作区负责。 */
import type { KnowledgeClient } from '../api/knowledgeClient';
import { useEffect, useRef, useState } from 'react';
import { newOperationRef, type BuildPreparation, type BuildRequest } from '../api/client';

const changeNames = { new: '新增', updated: '更新', kept: '保留', removed: '移除' };
function identity(value: BuildPreparation) {
  return JSON.stringify([value.source_governance_review, value.prior_conflict_groups]);
}

export function BuildConfirmation({ client, spaceRef, sourceRef, disabled, visible, acceptedOperationRef,
  beforePrepare, configurationRevision, onSubmit, onInspect }: {
  client: Pick<KnowledgeClient, 'prepareKnowledgeBuild'>; spaceRef: string; sourceRef: string; disabled: boolean; visible: boolean;
  acceptedOperationRef?: string;
  beforePrepare?: () => Promise<boolean>; configurationRevision?: string;
  onSubmit: (body: BuildRequest) => Promise<boolean>; onInspect: (sourceRef: string, label: string) => void;
}) {
  const [preparation, setPreparation] = useState<BuildPreparation | null>(null);
  const [groups, setGroups] = useState<Record<string, string | null>>({});
  const [reviewedSources, setReviewedSources] = useState<Set<string>>(new Set());
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const generation = useRef(0);
  const preparationInFlight = useRef<number | null>(null);
  const submittedOperation = useRef<string | null>(null);
  const current = useRef(preparation); current.current = preparation;
  useEffect(() => {
    generation.current += 1; setPreparation(null); setGroups({}); setReviewedSources(new Set()); setError(''); setLoading(false);
    submittedOperation.current = null;
    return () => { generation.current += 1; };
  }, [spaceRef, sourceRef, visible, configurationRevision]);
  useEffect(() => {
    // 结果未知后在父级对账成功，只结束原构建确认；其他操作不清空这里的输入。
    if (acceptedOperationRef && acceptedOperationRef === submittedOperation.current) {
      generation.current += 1; submittedOperation.current = null;
      setPreparation(null); setLoading(false);
    }
  }, [acceptedOperationRef]);

  async function prepare(restart = false, afterRef?: string) {
    if (preparationInFlight.current === generation.current) return;
    const request = ++generation.current;
    preparationInFlight.current = request;
    setLoading(true); setError('');
    try {
      if (!afterRef && beforePrepare && !(await beforePrepare())) return;
      if (request !== generation.current) return;
      const value = afterRef === undefined
        ? await client.prepareKnowledgeBuild(spaceRef, sourceRef)
        : await client.prepareKnowledgeBuild(spaceRef, sourceRef, afterRef);
      if (request !== generation.current) return;
      if (value.source_ref !== sourceRef || value.build_scope !== 'document') {
        setError('构建准备与选择的范围不一致，请重新准备。'); return;
      }
      if (!restart && current.current && identity(current.current) !== identity(value)) {
        setPreparation(null); setGroups({});
        setError('构建输入已变化，请重新核对后准备构建。'); return;
      }
      if (restart || !current.current) {
        setGroups(Object.fromEntries(value.source_governance_review.map(item =>
          [item.source_version_ref, item.conflict_group_ref ?? null])));
        setReviewedSources(new Set());
      }
      if (afterRef && value.next_after_ref === afterRef) {
        setError('变更目录没有前进，请重新准备构建。'); return;
      }
      setPreparation(afterRef && current.current ? {
        ...value, changes: [...current.current.changes, ...value.changes]
      } : value);
    } catch (reason) {
      if (request === generation.current) setError(reason instanceof Error ? reason.message : '暂时无法读取构建资料。');
    } finally {
      if (preparationInFlight.current === request) preparationInFlight.current = null;
      if (request === generation.current) setLoading(false);
    }
  }

  const outstanding = preparation
    ? Object.keys(preparation.prior_conflict_groups).filter(ref => !reviewedSources.has(ref)).length : 0;

  function resolve(source: string, versions: string[], group: string | null) {
    setGroups(value => ({ ...value, ...Object.fromEntries(versions.map(ref => [ref, group])) }));
    setReviewedSources(value => new Set(value).add(source));
  }

  async function confirm() {
    if (!preparation || outstanding || disabled || loading) return;
    const review = preparation.source_governance_review.map(item => ({
      source_version_ref: item.source_version_ref, conflict_group_ref: groups[item.source_version_ref] ?? null
    }));
    const request = generation.current;
    const operationRef = newOperationRef(); submittedOperation.current = operationRef;
    const accepted = await onSubmit({ operation_ref: operationRef, expected_access_revision: preparation.expected_access_revision,
      build_scope: 'document', source_governance_review: review });
    if (accepted && request === generation.current) setPreparation(null);
  }

  return <section className="management-card build-confirmation">
    <div className="section-title"><h2>核对当前文档的构建范围</h2>
      <button className={preparation ? 'control' : 'control control--primary'} disabled={disabled || loading} onClick={() => void prepare(!preparation)}>
        {preparation ? '重新核对当前文件' : '准备构建'}</button></div>
    <details><summary>诊断构建说明</summary><p>本次构建覆盖选中文档当前有效且符合使用条件的版本。资料阅读权限保持不变；诊断构建不启用空间版本，正式发布请使用发布工作区。</p>
      <p>只有具备阅读权限才能查看解析结果。构建仅提交已核对的输入。</p></details>
    {error && <p className="error-banner" role="alert">{error}</p>}
    {loading && <p role="status">正在核对资料变更…</p>}
    {preparation && <>
      <p className="build-counts">{Object.entries(changeNames).map(([key, name]) => `${name} ${preparation.counts[key as keyof typeof changeNames] ?? 0} 份`).join(' · ')}</p>
      {preparation.counts.pending > 0 && <p>有尚未采用使用规则的版本，本次构建不自动纳入这些版本。
        原已启用版本仍按其权限独立使用。</p>}
      {outstanding > 0 && <p className="build-pending" role="status">请先处理 {outstanding} 份资料的内容冲突。</p>}
      {preparation.changes.map(item => {
        const prior = preparation.prior_conflict_groups[item.source_ref];
        const selected = item.selected_version_refs;
        const reviewed = reviewedSources.has(item.source_ref);
        return <article key={item.source_ref} className="build-change">
          <div className="action-row"><strong>{item.source_label}</strong>
            <span>{changeNames[item.change]} · {item.active_version_refs.length} → {selected.length} 个资料版本</span>
            <button className="control control--quiet" onClick={() => onInspect(item.source_ref, item.source_label)}>查看版本与分析</button>
          </div>
          {item.pending_update && <p>有版本尚未采用使用规则</p>}
          {selected.length > 0 && prior?.length > 0 && <div className="build-decision" role="group" aria-label={`${item.source_label} 的冲突处理`}>
            <p>旧版本存在内容冲突。保留原分组，或确认冲突已经解决。</p>
            <div className="action-row">{prior.map((id, index) =>
              <button className="control" key={id} disabled={disabled || loading} aria-pressed={reviewed && groups[selected[0]] === id}
                onClick={() => resolve(item.source_ref, selected, id)}>保留已有分组 {index + 1}</button>)}
              <button className="control" disabled={disabled || loading} aria-pressed={reviewed && groups[selected[0]] === null}
                onClick={() => resolve(item.source_ref, selected, null)}>旧冲突已解决</button>
            </div>
          </div>}
        </article>;
      })}
      {preparation.next_after_ref && <button className="control" disabled={disabled || loading}
        onClick={() => void prepare(false, preparation.next_after_ref ?? undefined)}>继续查看变更</button>}
      {preparation.source_governance_review.length ? <>
        {!outstanding && <p role="status">请核对资料版本和变更后再确认。</p>}
        <button className={outstanding ? 'control' : 'control control--primary'} disabled={disabled || loading || outstanding > 0}
          onClick={() => void confirm()}>确认资料并构建索引</button>
      </> : <p>目前没有可构建的资料。请核对上传分析和资料使用条件，再准备构建。</p>}
    </>}
  </section>;
}
