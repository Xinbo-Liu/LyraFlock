/** 分享事实和资料归属来自知识核心；身份选择器读取空间所属组织，关闭即取消读取。 */
import type { KnowledgeClient } from '../api/knowledgeClient';
import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { HelpPopover } from '../shared/HelpPopover';
import { BusinessWorkbenchApiError, newOperationRef, type CatalogItem, type KnowledgeMutation,
  type SharingTargetPage } from '../api/client';

type Access = CatalogItem<'source_access'>;
type Mode = 'private' | 'selected' | 'organization';

function selectedRefs(access: Access, kind: 'user_account_refs' | 'department_refs') {
  return access.policy?.allow[kind].filter(item => item.identity_source === 'workbench').map(item => item.ref) ?? [];
}

function accessMode(access: Access, owner: CatalogItem<'source'>['owner']): Mode | null {
  const policy = access.policy;
  if (!owner || !policy || policy.expires_at || policy.required_scope_refs.length
      || Object.values(policy.deny).some(values => values.length)
      || policy.allow.position_refs.length
      || policy.allow.department_refs.some(item => item.identity_source !== 'workbench')) return null;
  if (policy.policy_kind === 'space_authenticated') return 'organization';
  const users = policy.allow.user_account_refs;
  const isOwner = (item: typeof owner) => item.identity_source === owner.identity_source && item.ref === owner.ref;
  if (!users.some(isOwner) || users.some(item => !isOwner(item) && item.identity_source !== 'workbench')) return null;
  return users.every(isOwner)
    && !policy.allow.department_refs.length ? 'private' : 'selected';
}

export function SourceSharing({ client, space, source, disabled = false, available = true, onSubmit, onClose }: {
  client: Pick<KnowledgeClient, 'catalog' | 'sharingDirectory' | 'sharingTime'>;
  space: CatalogItem<'space'>; source: CatalogItem<'source'>; disabled?: boolean; available?: boolean;
  onSubmit?: (value: KnowledgeMutation) => Promise<boolean>; onClose?: () => void;
}) {
  const [state, setState] = useState<{ key: string; access?: Access; error?: string; checking?: boolean } | null>(null);
  const [readRevision, setReadRevision] = useState(0);
  const panel = useRef<HTMLElement>(null);
  useLayoutEffect(() => {
    const section = panel.current;
    if (!section) return;
    const trigger = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const back = trigger?.closest('details')?.querySelector('summary') ?? trigger;
    section.focus();
    return () => {
      if (section.contains(document.activeElement) && back?.isConnected) back.focus();
    };
  }, [source.source_ref]);
  const { space_ref: spaceRef, access_revision: revision } = space;
  const sourceRef = source.source_ref;
  const key = `${spaceRef}:${sourceRef}:${revision}`;
  useEffect(() => {
    setState(previous => previous?.key === key ? { ...previous, checking: true } : null);
    if (!available) return;
    const controller = new AbortController();
    void client.catalog('source_access', { space_ref: spaceRef, subject_ref: sourceRef }, controller.signal)
      .then(page => {
        if (!controller.signal.aborted) setState({ key, access: page.items[0],
          error: page.items.length ? undefined : '当前账号不能查看此资料的分享设置。' });
      }).catch(reason => {
        if (controller.signal.aborted) return;
        const denied = reason instanceof BusinessWorkbenchApiError && [401, 403, 404].includes(reason.status);
        setState(previous => ({ key, access: !denied && previous?.key === key ? previous.access : undefined,
          error: reason instanceof Error ? reason.message : '分享范围读取失败。' }));
      });
    return () => controller.abort();
  }, [client, spaceRef, sourceRef, revision, key, available, readRevision]);
  const current = state?.key === key ? state : null;
  const ownerRef = source.owner?.identity_source === 'workbench' ? source.owner.ref : undefined;
  const mode = current?.access ? accessMode(current.access, source.owner) : null;
  return <section className="management-card source-sharing" ref={panel} tabIndex={-1} aria-label="资料分享范围">
    <div className="section-title"><div>
      <div className="help-label"><h2>资料可见范围</h2>
        <HelpPopover label="分享范围说明">归属人和管理员可以调整资料的分享范围。保存后可在处理中心查看进度。</HelpPopover>
      </div>
      <p>{source.source_label}</p></div>
      {onClose && <button className="control" disabled={disabled} onClick={onClose}>关闭</button>}</div>
    {(!current || available && current.checking) && <p role="status">正在读取当前范围…</p>}
    {current?.error && <><p role="alert">{current.error}</p>
      <button className="control" disabled={!available || current.checking} onClick={() => setReadRevision(value => value + 1)}>重新读取分享范围</button></>}
    {current?.access && <>
      <p>可见范围：{mode === 'private' ? '仅归属人和管理员' : mode === 'organization' ? '整个组织及平台管理员'
        : mode === 'selected' ? '归属人、指定成员或部门及管理员' : '资料包含独立的访问规则，管理员在管理范围内可见'}。更新同一资料会沿用当前范围。</p>
      {mode === 'selected' && <p className="reference">
        其他成员：{selectedRefs(current.access, 'user_account_refs').filter(ref => ref !== ownerRef).join('、') || '未指定'}；
        部门：{selectedRefs(current.access, 'department_refs').join('、') || '未分享给部门'}。
      </p>}
      {onSubmit && <SharingEditor key={key} client={client} access={current.access} spaceRef={spaceRef}
        organizationRef={space.organization_context_ref} ownerRef={ownerRef}
        revision={revision} disabled={disabled || !available || Boolean(current.error) || current.checking || !source.owner}
        available={available && !current.error && !current.checking} initialMode={mode} onSubmit={onSubmit} onClose={onClose} />}
    </>}
  </section>;
}

function SharingEditor({ client, access, spaceRef, organizationRef, ownerRef, revision, disabled, available, initialMode, onSubmit, onClose }: {
  client: Pick<KnowledgeClient, 'sharingDirectory' | 'sharingTime'>; access: Access; spaceRef: string; revision: string; disabled: boolean;
  initialMode: Mode | null; available: boolean; onSubmit: (value: KnowledgeMutation) => Promise<boolean>; onClose?: () => void;
  organizationRef: string | null; ownerRef?: string;
}) {
  const [mode, setMode] = useState<Mode | ''>(initialMode ?? '');
  const [users, setUsers] = useState(() => selectedRefs(access, 'user_account_refs').filter(ref => ref !== ownerRef));
  const [departments, setDepartments] = useState(() => selectedRefs(access, 'department_refs'));
  const [saving, setSaving] = useState(false);
  const [timeError, setTimeError] = useState(false);
  const checking = useRef<AbortController | null>(null);
  useLayoutEffect(() => () => checking.current?.abort(), [client, disabled, available, access]);
  async function submit() {
    if (!mode || disabled || saving || checking.current) return;
    const controller = new AbortController();
    checking.current = controller;
    setTimeError(false);
    setSaving(true);
    try {
      const effectiveAt = await client.sharingTime(controller.signal).catch(() => null);
      if (controller.signal.aborted) return;
      if (!effectiveAt) { setTimeError(true); return; }
      if (await onSubmit({ name: 'businessWorkbenchShareSource',
        parameters: { space_ref: spaceRef, source_ref: access.source_ref },
        body: { operation_ref: newOperationRef(), expected_access_revision: revision, mode,
          user_refs: mode === 'selected' ? users : [], department_refs: mode === 'selected' ? departments : [],
          effective_at: effectiveAt } })) onClose?.();
    } finally { checking.current = null; setSaving(false); }
  }
  return <form onSubmit={event => { event.preventDefault(); void submit(); }}>
    <label>新的可见范围（适用于全部版本）<select value={mode} disabled={disabled || saving}
      onChange={event => setMode(event.target.value as Mode)}>
      <option value="" disabled>请选择新的范围</option><option value="private">仅归属人和管理员</option>
      <option value="selected">指定成员或部门</option><option value="organization">整个组织</option>
    </select></label>
    {mode === 'selected' && <div className="sharing-targets">
      <TargetPicker client={client} organizationRef={organizationRef} ownerRef={ownerRef} kind="user"
        selected={users} onChange={setUsers} disabled={disabled || saving} available={available} />
      <TargetPicker client={client} organizationRef={organizationRef} kind="department"
        selected={departments} onChange={setDepartments} disabled={disabled || saving} available={available} />
    </div>}
    {timeError && <p role="alert">无法确认服务器时间。分享范围未提交，请检查连接后重试。</p>}
    <button className="control control--primary" type="submit"
      disabled={disabled || saving || !mode || (mode === 'selected' && !users.length && !departments.length)}>
      {saving ? '正在提交…' : '保存分享范围'}</button>
  </form>;
}

function TargetPicker({ client, organizationRef, ownerRef, kind, selected, onChange, disabled, available }: {
  client: Pick<KnowledgeClient, 'sharingDirectory'>; kind: 'user' | 'department'; selected: string[];
  onChange: (values: string[]) => void; disabled: boolean; available: boolean;
  organizationRef: string | null; ownerRef?: string;
}) {
  const [after, setAfter] = useState<string>();
  const [state, setState] = useState<{ after?: string; page?: SharingTargetPage; error?: string } | null>(null);
  useEffect(() => {
    if (!available) return;
    const controller = new AbortController();
    void client.sharingDirectory(kind, after, controller.signal, organizationRef ?? undefined).then(page => {
      if (!controller.signal.aborted) setState({ after, page });
    }).catch(reason => {
      if (!controller.signal.aborted) setState({ after, error: reason instanceof Error ? reason.message : '目录读取失败。' });
    });
    return () => controller.abort();
  }, [client, kind, after, organizationRef, available]);
  const current = state?.after === after ? state : null;
  return <fieldset disabled={disabled}><legend>{kind === 'user' ? '组织内成员' : '组织内部门'}</legend>
    {!current && <p role="status">正在读取目录…</p>}{current?.error && <p role="alert">{current.error}</p>}
    <div className="sharing-options">{current?.page?.items.filter(item => kind !== 'user' || item.ref !== ownerRef).map(item => <label key={item.ref}><input type="checkbox"
      checked={selected.includes(item.ref)} onChange={event => onChange(event.target.checked
        ? [...selected, item.ref] : selected.filter(ref => ref !== item.ref))} />{item.label}</label>)}</div>
    <p>已选 {selected.length} 项。</p>
    {selected.length > 0 && <button className="control" type="button" onClick={() => onChange([])}>清空已选</button>}
    {after && <button className="control" type="button" onClick={() => setAfter(undefined)}>首页</button>}
    {current?.page?.next_after_ref && <button className="control" type="button"
      onClick={() => setAfter(current.page!.next_after_ref ?? undefined)}>下一页</button>}
  </fieldset>;
}
