/** 页面端口替身保留 SQL 目录行的全部字段；默认值仅属于测试 fixture。 */
import type { CatalogItem, CatalogPage, CatalogView } from '../api/client';

export const fixtureRef = (value: number) => `01940000-0000-7000-8000-${String(value).padStart(12, '0')}`;
const at = '2026-09-01T00:00:00Z';
const space = { ref: fixtureRef(1), space_ref: fixtureRef(1), audience_kind: 'organization_private', state: 'active',
  organization_context_ref: 'fixture-organization',
  access_revision: '2', pending_access_revision: null, active_knowledge_version_ref: null,
  use_context: 'general_assistance', usage_rule_revision: '0', usage_rule: null, needs_refresh: false
} satisfies CatalogItem<'space'>;
const source = { ref: fixtureRef(2), source_ref: fixtureRef(2), source_label: '内部资料', classification: 'internal',
  owner: { identity_source: 'workbench', ref: fixtureRef(20) }, owner_display_name: '资料归属人', visibility: 'owner_only',
  owned: true, content_visible: true, restore_reason: null,
  state: 'readable', current_source_version_ref: fixtureRef(3), version_label: 'v1', rights_expires_at: null,
  rights_state: 'confirmed', content_retention_state: 'retained', recycled_at: null, purge_after: null, recycle_operation_ref: null,
  version_count: 1, size_bytes: 128 } satisfies CatalogItem<'sources'>;
const defaults = {
  spaces: { ...space, needs_refresh: null }, space, sources: source, source,
  pending_use: { ref: fixtureRef(3), source_ref: fixtureRef(2), source_version_ref: fixtureRef(3),
    source_label: '内部资料', version_label: 'v1', import_package_ref: fixtureRef(4), created_at: at } satisfies CatalogItem<'pending_use'>,
  recycle: { ...source, state: 'recycled', recycled_at: at, purge_after: at,
    recycle_operation_ref: fixtureRef(4), restore_reason: 'available' },
  content_match: source,
  source_access: { ref: fixtureRef(2), source_ref: fixtureRef(2), policy_count: 2, policy: null } satisfies CatalogItem<'source_access'>,
  source_versions: { ref: fixtureRef(3), source_ref: fixtureRef(2), source_version_ref: fixtureRef(3),
    version_label: 'v1', rights_expires_at: null, rights_state: 'confirmed', import_package_ref: fixtureRef(4),
    created_at: at, rights_confirmation: null, content_retention_state: 'retained' } satisfies CatalogItem<'source_versions'>,
  analysis: { ref: fixtureRef(5), source_ref: fixtureRef(2), source_version_ref: fixtureRef(3), coverage_verified: false,
    source_object_ref: fixtureRef(6), state: 'complete', termination_code: 'completed', structure_counts: {},
    locator_rebuild_failure_count: 0, media_type: 'application/pdf', size_bytes: 128,
    original_filename: null, created_at: at } satisfies CatalogItem<'analysis'>,
  versions: { ref: fixtureRef(7), knowledge_version_ref: fixtureRef(7), state: 'ready', revision: '1',
    built_access_revision: '2', operation_ref: fixtureRef(4), source_count: 1, source_version_ref: fixtureRef(3),
    build_scope: 'document', development_evaluation_count: 0, created_at: at, activated_at: null,
    attempt_ref: null } satisfies CatalogItem<'versions'>,
  source_release_candidates: { ref: fixtureRef(7), knowledge_version_ref: fixtureRef(7), state: 'ready', revision: '1',
    operation_ref: fixtureRef(4), source_count: 1, member_source_version_refs: [], current_source_version_refs: [],
    membership_basis: null, membership: 'unverified' } satisfies CatalogItem<'source_release_candidates'>,
  operations: { ref: fixtureRef(4), operation_ref: fixtureRef(4), command_type: 'import_package.accept.v1',
    state: 'accepted', failure_code: null, accepted_at: at, completed_at: null, progress: {
      phase: 'queued', needs_refresh: true, next_action: 'wait', next_attempt_at: null, reason_code: null,
      evaluation_run_ref: null, task_types: [] } } satisfies CatalogItem<'operations'>,
} satisfies Partial<Record<CatalogView, CatalogItem>>;

type FixtureInput = { items: readonly object[]; next_after_ref?: string | null };
export function catalogFixture<View extends CatalogView>(view: View, input: FixtureInput): CatalogPage<View> {
  const template = defaults[view as keyof typeof defaults];
  if (input.items.length && !template) throw new Error(`No fixture for ${view}`);
  // TypeScript 无法将运行时 view 与泛型参数关联；完整模板逐项由生成类型检查。
  return { view, items: input.items.map(item => ({ ...template, ...item })),
    next_after_ref: input.next_after_ref ?? null } as CatalogPage<View>;
}

export function spaceFixture(input: Partial<CatalogItem<'space'>>): CatalogItem<'space'> {
  return { ...space, ...input };
}
export function sourceFixture(input: Partial<CatalogItem<'sources'>>): CatalogItem<'sources'> {
  return { ...source, ...input };
}
export function versionFixture(input: Partial<CatalogItem<'versions'>>): CatalogItem<'versions'> {
  return { ...defaults.versions, ...input };
}
