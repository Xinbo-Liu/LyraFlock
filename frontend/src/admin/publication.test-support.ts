/** 发布页面的确定性服务端替身；只模拟 HTTP 数据边界，页面使用实际观察器和工作区。 */
import { vi } from 'vitest';
import type { BusinessWorkbenchApiClient, Publication, PublicationDraft, PublicationPolicy,
  PublicationSnapshot, SourceUseTerms } from '../api/client';

export const publicationRef = (value: number) => `01940000-0000-7000-8000-${String(value).padStart(12, '0')}`;
const now = '2026-10-29T00:00:00.000000Z';

export function publicationFixture(client: BusinessWorkbenchApiClient, second = false) {
  let policy: PublicationPolicy = { space_ref: publicationRef(1), revision: '0', require_second_confirmation: second };
  let draft: PublicationDraft = { space_ref: publicationRef(1), revision: '0', updated_at: null,
    selection: { mode: 'all', included_version_refs: [], excluded_version_refs: [], exceptions: [], conflicts: [] } };
  let run: Publication | null = null;
  const exceptionTerms = new Map<string, SourceUseTerms>();
  const sources: PublicationSnapshot['sources'] = [{ source_ref: publicationRef(2), source_version_ref: publicationRef(3),
    source_label: '待发布资料', version_label: 'v2', pending_use: true, scope_digest: `sha256:${'a'.repeat(64)}`,
    rights_digest: null, prior_conflict_group_refs: [], conflict_group_ref: null }];
  const included = (ref: string) => draft.selection.mode === 'selected'
    ? Boolean(draft.selection.included_version_refs?.includes(ref)) : !draft.selection.excluded_version_refs?.includes(ref);
  const snapshot = (): PublicationSnapshot => ({ space_ref: publicationRef(1), access_revision: '2', rule_revision: '1',
    active_knowledge_version_ref: null, policy: structuredClone(policy), draft_revision: draft.revision,
    selection: structuredClone(draft.selection),
    sources: sources.filter(item => included(item.source_version_ref)),
    excluded_sources: sources.filter(item => !included(item.source_version_ref)),
    blockers: [], snapshot_digest: `sha256:${'b'.repeat(64)}`, reusable_candidate: null });
  const read = vi.spyOn(client, 'publication').mockImplementation(async (_space, reference) =>
    structuredClone(!reference && run?.completed_at ? null : run));
  const preflight = vi.spyOn(client, 'publicationPreflight').mockImplementation(async () => ({ snapshot: snapshot(), usage_blockers: [] }));
  vi.spyOn(client, 'publicationSources').mockImplementation(async (_space, after) => {
    const remaining = sources.filter(item => !after || item.source_version_ref > after)
      .sort((left, right) => left.source_version_ref.localeCompare(right.source_version_ref));
    const items = remaining.slice(0, 25);
    return { items: structuredClone(items), total: sources.length,
      next_after_ref: remaining.length > items.length ? items[items.length - 1].source_version_ref : null };
  });
  vi.spyOn(client, 'publicationDraft').mockImplementation(async () => structuredClone(draft));
  vi.spyOn(client, 'publicationDraftException').mockImplementation(async (_space, version) =>
    structuredClone(exceptionTerms.get(version) ?? null));
  vi.spyOn(client, 'publicationPolicy').mockImplementation(async () => structuredClone(policy));
  const saveDraft = vi.spyOn(client, 'savePublicationDraft').mockImplementation(async (_space, body) => {
    for (const ref of body.remove_exception_refs ?? []) exceptionTerms.delete(ref);
    draft = { ...draft, revision: String(Number(draft.revision) + 1), updated_at: now,
      selection: { mode: body.mode ?? 'all', included_version_refs: body.included_version_refs ?? [],
        excluded_version_refs: body.excluded_version_refs ?? [],
        exceptions: (draft.selection.exceptions ?? []).filter(item => exceptionTerms.has(item.source_version_ref)),
        conflicts: body.conflicts ?? [] } };
    return structuredClone(draft);
  });
  const saveException = vi.spyOn(client, 'savePublicationDraftException').mockImplementation(async (_space, ref, body) => {
    if (body.exception_terms) exceptionTerms.set(ref, body.exception_terms); else exceptionTerms.delete(ref);
    draft = { ...draft, revision: String(Number(draft.revision) + 1), updated_at: now,
      selection: { ...draft.selection, exceptions: [...exceptionTerms.keys()].sort().map(source_version_ref =>
        ({ source_version_ref, terms_digest: `sha256:${'c'.repeat(64)}` })) } };
    return structuredClone(draft);
  });
  const savePolicy = vi.spyOn(client, 'savePublicationPolicy').mockImplementation(async (_space, body) => {
    policy = { ...policy, revision: String(Number(policy.revision) + 1), require_second_confirmation: body.require_second_confirmation };
    return structuredClone(policy);
  });
  const start = vi.spyOn(client, 'startPublication').mockImplementation(async (_space, body) => {
    run ??= { publication_ref: body.publication_ref, space_ref: publicationRef(1), revision: '1', confirmation_revision: 1,
      phase: 'confirming_usage', stop_requested: false, require_second_confirmation: policy.require_second_confirmation,
      candidate_version_ref: null, snapshot: snapshot(), steps: [], actions: ['stop'], blocker: null,
      accepted_at: now, completed_at: null, observed_at: now };
    return structuredClone(run);
  });
  const action = vi.spyOn(client, 'publicationAction').mockImplementation(async (_space, _reference, body) => {
    if (!run) throw Error('没有发布流程');
    run = { ...run, revision: String(Number(run.revision) + 1),
      phase: body.action === 'stop' ? 'stopping' : 'activating', stop_requested: body.action === 'stop',
      actions: body.action === 'stop' ? [] : ['stop'] };
    return structuredClone(run);
  });
  function advance(phase: Publication['phase']) {
    if (!run) throw Error('没有发布流程');
    run = { ...run, phase, revision: String(Number(run.revision) + 1),
      candidate_version_ref: ['awaiting_confirmation', 'activating', 'published'].includes(phase) ? publicationRef(40) : null,
      completed_at: ['published', 'stopped'].includes(phase) ? now : null,
      actions: phase === 'awaiting_confirmation' ? ['confirm', 'stop'] : ['published', 'stopped'].includes(phase) ? [] : ['stop'] };
  }
  return { read, preflight, saveDraft, saveException, savePolicy, start, action, sources, snapshot, advance,
    current: () => structuredClone(run) };
}
