/** 展示资料使用条件：组织空间管理默认规则与例外，公共资料沿用上传依据。 */
import type { KnowledgeClient } from '../api/knowledgeClient';
import { useEffect, useRef, useState } from 'react';
import { HelpPopover } from '../shared/HelpPopover';
import {
  type CatalogItem, type SourceUseTerms
} from '../api/client';
import { useUsagePreparation, type UsageSubmit } from './useUsagePreparation';
import type { KnowledgeOperations } from '../knowledge/useKnowledgeOperations';
import type { KnowledgeSettlement } from '../knowledge/useKnowledgeMutation';
import { knowledgeState } from '../knowledge/knowledgeViews';
import {
  formatProjectTime, PROJECT_TIME_LABEL, toProjectDateTimeLocal
} from '../shared/projectTime';

const basisNames: Record<SourceUseTerms['basis_kind'], string> = {
  owner_permission: '权利人授权', contract: '合同约定', license: '许可协议', publication_terms: '公开使用条款'
};
export function UseConfirmationDetails({ value: record }: { value: CatalogItem<'source_versions'>['rights_confirmation'] }) {
  if (!record) return null;
  return <details className="use-confirmation"><summary className="disclosure-trigger">查看这次使用确认</summary>
    <p>{record.terms.title}：{record.terms.coverage}</p><p>{record.terms.evidence_text}</p>
    <p>版权人：{record.terms.rights_holder ?? '尚未明确'}；使用截止：{record.terms.expires_at === null ? '长期有效' : formatProjectTime(record.terms.expires_at)}</p>
    <p>确认时间：{formatProjectTime(record.confirmed_at)} · {record.operator_identity_source === 'space_rule'
      ? `空间规则修订 ${record.rule_revision}` : `确认账户：${record.operator_ref}`}</p>
    <p className="reference">原操作：{record.operation_ref}</p>
    {record.upload_operation_ref && <p className="reference">原上传：{record.upload_operation_ref}</p>}
  </details>;
}

/** 编辑用途说明与实际期限；依据内容由操作者提供，系统记录身份并计算证明摘要。 */
export function UseTermsForm({ initial, initialAutoPublish, title, submitLabel, targetLabel, busy, onSubmit, onCancel, onClear, onDirtyChange }: {
  initial?: SourceUseTerms; title: string; submitLabel: string; targetLabel?: string; busy: boolean;
  initialAutoPublish?: boolean;
  onSubmit: (terms: SourceUseTerms, autoPublish: boolean) => Promise<boolean>; onCancel: () => void;
  onClear?: () => Promise<boolean>;
  onDirtyChange?: (dirty: boolean) => void;
}) {
  const [initialTerms] = useState(() => initial ? { ...initial } : undefined);
  const [name, setName] = useState(initialTerms?.title ?? '内部资料参考');
  const [coverage, setCoverage] = useState(initialTerms?.coverage ?? '');
  const [autoPublish, setAutoPublish] = useState(initialAutoPublish ?? false);
  const effectiveCoverage = autoPublish ? '本空间全部独立新来源' : coverage;
  const [kind, setKind] = useState<SourceUseTerms['basis_kind']>(initialTerms?.basis_kind ?? 'owner_permission');
  const [evidence, setEvidence] = useState(initialTerms?.evidence_text ?? '');
  const [owner, setOwner] = useState(initialTerms?.rights_holder ?? '');
  const [from, setFrom] = useState(toProjectDateTimeLocal(initialTerms?.valid_from ?? new Date().toISOString()));
  const [until, setUntil] = useState(initialTerms?.expires_at ? toProjectDateTimeLocal(initialTerms.expires_at) : '');
  const [noExpiry, setNoExpiry] = useState(initialTerms?.expires_at === null);
  const initialValues = useRef({ name, coverage, kind, evidence, owner, from, until, noExpiry, autoPublish });
  const dirty = autoPublish !== initialValues.current.autoPublish || name !== initialValues.current.name || coverage !== initialValues.current.coverage
    || kind !== initialValues.current.kind || evidence !== initialValues.current.evidence
    || owner !== initialValues.current.owner || from !== initialValues.current.from
    || until !== initialValues.current.until || noExpiry !== initialValues.current.noExpiry;
  useEffect(() => { onDirtyChange?.(dirty); }, [dirty, onDirtyChange]);
  useEffect(() => () => onDirtyChange?.(false), [onDirtyChange]);
  const [preparing, setPreparing] = useState(false);
  const preparationInFlight = useRef(false);
  const unavailable = useRef(busy); unavailable.current = busy;
  const mounted = useRef(true);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  const [error, setError] = useState('');

  function submit(action: () => Promise<boolean>) {
    if (unavailable.current || preparationInFlight.current) return;
    preparationInFlight.current = true; setPreparing(true); setError('');
    void (async () => {
      try { await action(); }
      catch (reason) {
        if (!mounted.current) return;
        if (reason instanceof RangeError) {
          setError('开始或截止时间不是有效的上海时间，请避开不存在或重复的夏令时时刻。');
        } else setError(reason instanceof Error ? reason.message : '说明暂未保存，请核对后重试。');
      } finally {
        preparationInFlight.current = false;
        if (mounted.current) setPreparing(false);
      }
    })();
  }

  return <form className="use-terms-form" onSubmit={event => {
    event.preventDefault();
    submit(async () => {
      const { fromProjectDateTimeLocal, projectExpiryAfterStart } = await import('../shared/projectTimeInput');
      if (!mounted.current || unavailable.current) return false;
      const validFrom = initialTerms && from === initialValues.current.from ? initialTerms.valid_from : fromProjectDateTimeLocal(from);
      const expiresAt = noExpiry ? null : initialTerms?.expires_at && until === initialValues.current.until
        ? initialTerms.expires_at : fromProjectDateTimeLocal(until);
      if (expiresAt !== null && !projectExpiryAfterStart(expiresAt, validFrom)) {
        setError('使用截止时间应晚于开始时间。'); return false;
      }
      return onSubmit({ title: name.normalize('NFC').trim(), coverage: effectiveCoverage.normalize('NFC').trim(), basis_kind: kind,
        evidence_text: evidence.normalize('NFC').trim(), rights_holder: owner.trim() ? owner.normalize('NFC').trim() : null,
        valid_from: validFrom, expires_at: expiresAt }, autoPublish);
    });
  }}>
    <div className="help-label">
      <h3>{title}</h3>
      <HelpPopover label="使用条件填写说明">
        <p>资料仅用于当前空间的内部参考与问答，继续遵守文件访问权限。请按实际授权填写使用范围、依据和版权归属，系统会记录当前账号。</p>
        <p>时间按{PROJECT_TIME_LABEL}解释。有期限的授权须填写实际截止时间。长期有效的授权也可以撤销。</p>
      </HelpPopover>
    </div>
    <div className="form-grid">
      <label>说明名称<input required disabled={busy || preparing} maxLength={80} value={name} onChange={event => setName(event.target.value)} /></label>
      <label>使用依据<select disabled={busy || preparing} value={kind} onChange={event => setKind(event.target.value as SourceUseTerms['basis_kind'])}>
        {Object.entries(basisNames).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
      </select></label>
      <label>版权人（已知时填写）<input disabled={busy || preparing} maxLength={256} value={owner} onChange={event => setOwner(event.target.value)} /></label>
    </div>
    {initialAutoPublish !== undefined && <label><input type="checkbox" checked={autoPublish} disabled={busy || preparing}
      onChange={event => setAutoPublish(event.target.checked)} />规则覆盖本空间全部独立新来源，自动发布符合条件的新上传</label>}
    <div className="form-grid">
      <label>适用哪些资料<textarea required disabled={busy || preparing || autoPublish} maxLength={512} value={effectiveCoverage} onChange={event => setCoverage(event.target.value)}
        placeholder="例如，本组织编写的设备手册" /></label>
      <label>授权或条款说明<textarea required disabled={busy || preparing} maxLength={2048} value={evidence} onChange={event => setEvidence(event.target.value)}
        placeholder="写明授权依据、协议位置和使用限制" /></label>
    </div>
    <fieldset>
      <legend>有效期（上海时间）</legend>
      <label><input type="checkbox" checked={noExpiry} disabled={busy || preparing}
        onChange={event => setNoExpiry(event.target.checked)} />长期有效</label>
      <div className="form-grid">
        <label>开始时间<input type="datetime-local" required disabled={busy || preparing} value={from}
          onChange={event => setFrom(event.target.value)} /></label>
        {!noExpiry && <label>截止时间<input type="datetime-local" required disabled={busy || preparing} value={until}
          onChange={event => setUntil(event.target.value)} /></label>}
      </div>
    </fieldset>
    {error && <p role="alert" className="error-banner">{error}</p>}
    <div className="action-row">
      {targetLabel && <span className="terms-target">{targetLabel}</span>}
      <button type="submit" className="control control--primary" disabled={busy || preparing}>{submitLabel}</button>
      <button className="control" type="button" disabled={busy || preparing} onClick={onCancel}>取消</button>
      {onClear && <button className="control" type="button" disabled={busy || preparing}
        onClick={() => submit(onClear)}>停止后续采用此规则</button>}</div>
  </form>;
}

type UseConditionsProps = {
  client: Pick<KnowledgeClient, 'catalog' | 'sessionGeneration'>;
  space: CatalogItem<'space'>; disabled: boolean; available?: boolean; onSubmit: UsageSubmit;
  observer: KnowledgeOperations;
  focusSourceRef?: string; focusSourceLabel?: string; onShowAll?: () => void;
  acceptedOperationRef?: string; onOpenOperation?: (reference: string) => void;
  settlement?: KnowledgeSettlement;
};

export function UseConditions(props: UseConditionsProps) {
  return props.space.audience_kind === 'organization_private'
    ? <OrganizationUseConditions {...props} /> : <PublicUseConditions />;
}

export function PublicUseConditions() {
  return <section className="management-card public-conditions"><h3>公共资料使用条件</h3>
    <dl>
      <div><dt>上传资料</dt><dd>填写使用依据、许可生效时间和本次使用截止时间，确认平台共享许可。</dd></div>
      <div><dt>构建和发布</dt><dd>沿用上传记录中的使用条件。</dd></div>
    </dl>
  </section>;
}

function OrganizationUseConditions(props: UseConditionsProps) {
  const model = useUsagePreparation(props);
  return <UsageConditions model={model} space={props.space} focusSourceLabel={props.focusSourceLabel}
    onShowAll={props.onShowAll} onOpenOperation={props.onOpenOperation} />;
}

export function UsageConditions({ model, space, focusSourceLabel, onShowAll, onOpenOperation, embedded = false }: {
  model: ReturnType<typeof useUsagePreparation>; space: CatalogItem<'space'>; focusSourceLabel?: string;
  onShowAll?: () => void; onOpenOperation?: (reference: string) => void; embedded?: boolean;
}) {
  const storedRule = space.usage_rule;
  const { disabled, items, drafts, loading, preparing, editor } = model;
  const externalDisabled = disabled || Boolean(editor);
  const editorHeading = useRef<HTMLDivElement>(null);
  const opener = useRef<HTMLButtonElement | null>(null);
  useEffect(() => {
    if (editor) {
      editorHeading.current?.focus({ preventScroll: true });
      editorHeading.current?.scrollIntoView?.({ block: 'start' });
    } else {
      opener.current?.focus();
      opener.current = null;
    }
  }, [editor]);
  const targetLabel = editor?.kind === 'exception' ? `${editor.item.source_label} · ${editor.item.version_label}` : undefined;
  const selectedCount = items?.filter(item => drafts[item.source_version_ref] !== null).length ?? 0;
  const missing = !storedRule && items?.some(item => drafts[item.source_version_ref] === undefined);
  const hasExceptions = items?.some(item => drafts[item.source_version_ref]);
  function replaceAll(value: null | undefined) {
    if (!hasExceptions || window.confirm('本次单独填写的说明将被清除，是否继续？')) model.changeAllDrafts(value);
  }
  return <section className="management-card usage-rules">
    <div hidden={Boolean(editor)}>
      <div className="section-title"><h3>空间默认规则</h3>
        <button className={storedRule || embedded ? 'control' : 'control control--primary'} disabled={externalDisabled}
          onClick={event => { if (model.beginEdit({ kind: 'rule' })) opener.current = event.currentTarget; }}>
          {storedRule ? '修改空间规则' : '设置空间规则'}</button></div>
      {focusSourceLabel && <div className="notice"><p>当前资料：{focusSourceLabel}。</p>
        {onShowAll && <button className="control" onClick={onShowAll}>查看全部资料</button>}</div>}
      {storedRule ? <div className="rule-summary">
        <div className="rule-title"><strong>{storedRule.terms.title}</strong></div>
        <dl className="rule-facts"><div><dt>适用范围</dt><dd>{storedRule.terms.coverage}</dd></div>
          <div><dt>有效期</dt><dd>{formatProjectTime(storedRule.terms.valid_from)} 起，{storedRule.terms.expires_at === null
            ? '长期有效' : `至 ${formatProjectTime(storedRule.terms.expires_at)}`}</dd></div></dl>
        <details className="rule-evidence"><summary>查看使用依据与规则说明</summary>
          <p>{storedRule.terms.evidence_text}</p>
          <p>版权人：{storedRule.terms.rights_holder ?? '尚未明确'}；{basisNames[storedRule.terms.basis_kind]}。</p>
          <p>后续资料复用有效的空间规则；有实际差异的版本可单独说明。</p>
          <p>修改空间规则用于后续确认，不改变已经确认资料的依据和期限。</p>
        </details>
      </div> : <p>未设置。仅用于后续确认，可按版本另作说明。</p>}
    </div>
    {editor && <div ref={editorHeading} tabIndex={-1} className="usage-target">
      {editor.kind === 'rule' ? '空间规则用于后续确认，不改动已确认的资料。' :
        <><strong>{targetLabel}</strong> 保留后将勾选此版本。例外刷新后不恢复，也不写入空间发布草稿。</>}
    </div>}
    {editor?.kind === 'rule' && <UseTermsForm key={`${space.space_ref}:${space.usage_rule_revision}`}
      title="空间默认使用规则" submitLabel="保存空间规则" initial={storedRule?.terms} busy={disabled}
      initialAutoPublish={storedRule?.auto_publish_new_sources ?? false}
      onCancel={() => model.cancelEdit(editor.key)} onSubmit={(terms, autoPublish) => model.saveRule(terms, editor.key, autoPublish)}
      onClear={storedRule ? () => model.saveRule(null, editor.key) : undefined} />}
    {editor?.kind === 'exception' && <UseTermsForm key={editor.item.source_version_ref}
      title="本版本使用说明" submitLabel="保留本次例外" targetLabel={targetLabel}
      initial={drafts[editor.item.source_version_ref] ?? storedRule?.terms} busy={disabled}
      onCancel={() => model.cancelEdit(editor.key)} onSubmit={async terms => {
        if (!model.changeDraft(editor.item.source_version_ref, terms, editor.key)) return false;
        model.cancelEdit(editor.key); return true;
      }} />}
    {model.error && <p role="alert" className="error-banner">{model.error}</p>}
    {loading && <p role="status">正在读取资料版本…</p>}
    {preparing && <p role="status">正在按批次应用使用规则…</p>}
    {model.operation && <p role="status">本次使用确认：{knowledgeState(model.operation.state)}</p>}
    {model.operationRef && onOpenOperation && <button className="control"
      onClick={() => onOpenOperation(model.operationRef)}>查看本次使用确认操作</button>}
    <div hidden={Boolean(editor)} className="usage-list">
      <div className="pending-summary"><h3 className="pending-heading">待确认资料</h3>
        {Boolean(items?.length) && <>
          <p className="pending-count" role="status">本次选择 <strong>{selectedCount} / {items?.length}</strong> 个版本</p>
          <HelpPopover label="本次选择如何生效">
            <p>{embedded ? '准备构建时' : '应用使用规则时'}仅确认勾选的版本。{embedded && '构建采用的版本以变更清单为准。'}本次例外和排除选择刷新后不恢复，也不写入空间发布草稿。</p>
          </HelpPopover>
        </>}
        {missing && <span className="usage-missing">请设置空间规则或单独说明使用依据</span>}
      </div>
      {items && !items.length && !loading && <p className="rules-empty">当前没有需要应用使用规则的版本。</p>}
      {items && items.length > 0 && <>
        {items.length > 1 && <div className="action-row usage-batch">
          <button className="control" disabled={externalDisabled || loading || !selectedCount}
            onClick={() => replaceAll(null)}>本次全部暂不采用</button>
          <button className="control" disabled={externalDisabled || loading || !items.some(item => drafts[item.source_version_ref] !== undefined)}
            onClick={() => replaceAll(undefined)}>全部恢复空间默认</button>
        </div>}
        {items.map(item => {
          const ref = item.source_version_ref, draft = drafts[ref], excluded = draft === null;
          return <div className="detail-row" key={ref} data-excluded={excluded || undefined}>
            <label className="usage-choice">
              <input type="checkbox" disabled={externalDisabled} checked={!excluded}
                onChange={event => {
                  if (!draft || window.confirm('取消勾选将清除这份资料的单独说明，是否继续？'))
                    model.changeDraft(ref, event.target.checked ? undefined : null);
                }} />
              <span><span className="visually-hidden">本次确认使用条件 </span><strong>{item.source_label}</strong> <small>{item.version_label}</small></span>
            </label>
            {draft && <p>单独说明：{draft.title}</p>}
            <div className="action-row">
              <button className="control control--quiet" disabled={externalDisabled} aria-description={item.source_label + ' ' + item.version_label}
                onClick={event => { if (model.beginEdit({ kind: 'exception', item })) opener.current = event.currentTarget; }}>单独说明</button>
              {draft && <button className="control control--quiet" disabled={externalDisabled}
                onClick={() => model.changeDraft(ref, undefined)}>恢复空间默认</button>}
            </div>
          </div>;
        })}
      </>}
      <div className="action-row usage-actions"><button className="control" disabled={externalDisabled || loading}
        onClick={() => void model.refresh()}>刷新资料用途</button>
        {!embedded && Boolean(items?.length) && <button className="control control--primary" disabled={externalDisabled || loading || !selectedCount}
          onClick={() => void model.prepare()}>应用使用规则</button>}</div>
    </div>
  </section>;
}
