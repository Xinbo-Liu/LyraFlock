/** 资料导航、状态文案与就绪条件的纯投影；不持有请求或页面状态。 */
import { BusinessWorkbenchApiError, type CatalogItem, type KnowledgeOperation, type ActiveSourcesView, type Publication } from "../api/client";
import { formatProjectTime } from "../shared/projectTime";

/** 状态、阶段与动作只使用已登记的文字，未知代码由所在视图说明。 */
export function registeredLabel(labels: Readonly<Record<string, string>>, code: string): string | undefined {
  return Object.hasOwn(labels, code) ? labels[code] : undefined;
}

export function canUploadToSpace(space: Pick<CatalogItem<'space'>, 'audience_kind'> | null | undefined, platformAdmin: boolean) {
  return Boolean(space && (space.audience_kind === 'organization_private' || platformAdmin));
}

export function knowledgeSpaceLabel(space: Pick<CatalogItem<'space'>, 'audience_kind' | 'organization_context_ref'>): string {
  return space.audience_kind === 'platform_public' ? '平台公共空间' : `组织空间 · ${space.organization_context_ref ?? '归属待核对'}`;
}

export function evaluationRunLabel(latest: CatalogItem<'versions'>['latest_evaluation']): string {
  if (!latest) return '未运行';
  if (latest.phase === 'completed') return latest.result_kind === 'canceled' ? '已取消'
    : latest.failure_code || latest.result_kind === 'failed_infrastructure' ? '执行失败'
    : latest.decision === 'accept' ? '达到标准' : latest.decision === 'reject' ? '未达到标准' : '已结束';
  if (latest.phase === 'blocked' && latest.failure_code) return '执行失败';
  return registeredLabel({
    queued: '等待执行', running: '运行中', cleaning: '正在清理', finalizing: '正在收尾', blocked: '需要处理',
    waiting_receipt: '等待执行回执', waiting_review: '待评阅', waiting_adoption: '等待采用结果',
    waiting_maintenance: '等待后台接续', result_unknown: '执行结果待核对'
  } satisfies Record<typeof latest.phase, string>, latest.phase) ?? '状态待核对';
}

export function evaluationBuildReason(version: CatalogItem<'versions'>): string | null {
  if (version.source_count !== 1) return '请选择当前文件的独立构建。';
  return ['ready', 'active', 'inactive'].includes(version.state) ? null : '目标构建当前不可用于检查，请选择已完成且未删除的构建。';
}

export type ProcessingFilter = { bucket?: 'active' | 'attention' | 'history'; commandType?: string; sourceRef?: string; afterRef?: string };
export type KnowledgeDocument = { spaceRef: string; sourceRef: string; label: string };
export type DocumentSection = 'versions' | 'analysis' | 'build' | 'evaluation';
export type KnowledgeRoute = { page: 'sources' | 'evaluation' } | {
  page: 'use-conditions' | 'release'; source?: KnowledgeDocument; publicationRef?: string;
} | {
  page: 'document'; document: KnowledgeDocument; section: DocumentSection; subjectRef?: string; afterRef?: string;
} | ({ page: 'operations' } & ProcessingFilter) | ({ page: 'operation'; operationRef: string;
  evaluationReturn?: { document: KnowledgeDocument; versionRef: string; afterRef?: string };
} & ProcessingFilter);
export type MainCatalogView = 'sources' | 'recycle' | 'versions';
export type DetailCatalogView = 'source_versions' | 'analysis';
export const knowledgePageTitles: Record<KnowledgeRoute['page'], string> = {
  sources: '资料列表', operations: '处理中心',
  evaluation: '选择质量检查资料', release: '发布空间版本', 'use-conditions': '使用条件', document: '资料详情', operation: '处理中心'
};
const operationStateNames: Record<KnowledgeOperation['state'], string> = {
  accepted: '已受理', running: '处理中', succeeded: '已完成', result_unknown: '结果未知，需对账',
  failed_retryable: '失败，可按原状态处理', failed_terminal: '失败，已终止'
};
const stateNames = {
  'kb-qdrant-control-once': '索引维护', 'kb-deletion-once': '资料清理',
  'kb-release-evaluation-once': '问答质量检查', 'kb-access-change-publish-once': '访问状态发布',
  pending: '等待领取', canceled: '已取消', failed: '失败', rejected: '未接受', readable: '已保存', recycled: '回收中', revoked: '已撤权',
  pending_confirmation: '待确认使用条件', confirmed: '使用条件已确认', expired: '使用条件已到期',
  building: '构建中', ready: '构建完成，空间版本未启用', active: '空间版本已启用', inactive: '空间版本已停用', deleted: '已删除',
  cancelled: '已取消', awaiting_content: '等待文件', receiving: '正在接收', ready_to_accept: '等待交接',
  ...operationStateNames
};
// 空间动作既用于记录文案，也用于处理中心筛选；全局备份与恢复不属于某个空间。
const spaceCommandNames = {
  'space.publication.v1': '空间发布',
  'space.register.v1': '创建知识空间', 'space.usage_rule.set.v1': '设置空间使用规则',
  'source.rights.confirm.v1': '确认资料使用条件', 'space.close.v1': '关闭知识空间',
  'import_package.accept.v1': '导入资料', 'source.revoke.v1': '撤销资料访问',
  'source.recycle.v1': '将资料移入回收站', 'source.restore.v1': '从回收站恢复资料',
  'material_access.assign.v1': '设置材料访问规则', 'knowledge_version.build.v1': '构建知识版本',
  'source_access.assign.v1': '设置资料分享范围',
  'knowledge_version.evaluate.v1': '检查知识版本问答质量', 'knowledge_version.activate.v1': '启用知识版本',
  'knowledge_version.deactivate.v1': '停用知识版本', 'knowledge_version.delete.v1': '删除知识版本',
  'build_attempt.cancel.v1': '取消构建尝试', 'evaluation_dataset.prepare.v1': '准备评测资料',
  'source.rights_expire.internal.v1': '资料使用条件到期',
} satisfies Partial<Record<KnowledgeOperation['command_type'], string>>;
const commandNames: Record<KnowledgeOperation['command_type'], string> = {
  ...spaceCommandNames,
  'backup.create.v1': '创建备份', 'backup.verify.v1': '验证备份',
  'restore.initialize.v1': '开始隔离恢复', 'restore.verify.v1': '验证隔离恢复'
};
export const processingCommandOptions = Object.entries(spaceCommandNames);
export function knowledgeState(value: unknown): string {
  const code = String(value ?? '');
  return registeredLabel(stateNames, code) ?? (code ? `未识别此状态（代码：${code}），请刷新后查看处理记录。` : '尚无结果');
}
export function commandName(value: unknown): string {
  const code = String(value ?? '');
  return registeredLabel(commandNames, code) ?? (code ? '未识别的资料操作' : '尚未登记动作');
}

/** 人工待办继续观察；已确认没有活动发布或流程终结时停止周期读取。 */
export function publicationNeedsRefresh(value: Publication | null | undefined): boolean {
  return value === undefined || value !== null && !['published', 'stopped'].includes(value.phase);
}

/** 格式、受限内容、结构异常和执行故障分开说明；后续动作以权威操作状态为准。 */
export function importFailureGuidance(code: string, state: KnowledgeOperation['state']): string {
  let reason: string;
  if (code === 'visual_backfill_source_changed') {
    return '来源版本或权限已变更，本次补建未采用。请由管理员按当前来源重新选择补建范围。';
  } else if (code === 'visual_backfill_coverage_incomplete') {
    return '图片或扫描页尚未全部识别，本次补建未替换原版本。请由管理员核对识别服务后重新发起补建。';
  } else if (code === 'import_content_cleanup_requires_attention') {
    reason = '同一内容的清理需要核对。请在处理中心查看原清理记录并完成对账。';
  } else if (['unsupported_format', 'declared_detected_mismatch', 'pdf_header_invalid'].includes(code)) {
    reason = '文件格式不受支持或与声明不符。请从原应用导出PNG、JPEG、PDF、DOCX 或 XLSX。';
  } else if (['pdf_encrypted', 'pdf_active_content', 'pdf_embedded_content', 'ooxml_macro_detected',
    'ooxml_activex_detected', 'ooxml_ole_detected', 'ooxml_embedding_detected',
    'ooxml_external_relationship_detected', 'source_link_protocol_restricted'].includes(code)) {
    reason = '文件包含当前不接纳的内容。请核对密码保护、宏、控件、附件及外部数据引用，并从原应用导出普通文档。HTTP、HTTPS 和 mailto 普通链接可以保留。';
  } else if (code === 'archive_limit_exceeded') {
    reason = '文件展开后的结构超过处理上限。请按业务范围拆分原文件后再导入。';
  } else if (['pdf_structure_invalid', 'ooxml_zip_invalid', 'ooxml_path_invalid',
    'ooxml_content_types_invalid', 'ooxml_main_part_invalid', 'polyglot_or_trailing_payload'].includes(code)) {
    reason = '文件结构未通过核验，可能损坏或包含不能安全解析的结构。请从原应用重新完整导出；PDF 请避免增量追加保存。';
  } else if (code === 'operation_authority_unavailable') {
    reason = '本次处理未能核验原提交账号的权限。需要恢复权限核验时，请由管理员检查账号存储与身份核验服务。';
  } else if (code === 'import_content_already_exists') {
    return '本次导入因内容重复未被采用。独立保存文件请从对话或文件库发起新上传；更新所选来源请在版本详情核对使用条件，或选择新内容。原失败记录会保留。';
  } else if (code === 'operation_actor_unavailable') {
    return '原提交账号已停用、变更组织或失去本次操作所需权限，资料未被采用。请核对账号权限后，由有权账号重新提交；重新登录或更换管理员不会改变原操作主体。';
  } else {
    reason = '执行未完成。请结合诊断码和关联日志核对解析环境及原操作状态。';
  }
  if (state === 'failed_retryable') return reason;
  if (state === 'failed_terminal') return `${reason} 此次操作已终止；修正文件后新建导入，已有来源请使用明确的版本更新。原失败记录会保留。`;
  return `${reason} 请先刷新并核对状态，避免重复提交。`;
}
/** 后续尝试由服务端按当前权限沿原包前序关系投影，名称或文件内容不参与关联。 */
export function importRetryNotice(progress: KnowledgeOperation['progress']): string | undefined {
  const successor = progress.retry_successor;
  if (!successor) return;
  if (successor.state === 'succeeded') return '本次失败，后续重试已成功';
  if (successor.state === 'accepted' || successor.state === 'running') return '本次失败，后续重试正在处理';
  if (successor.state === 'result_unknown') return '本次失败，后续重试结果待核对';
  return '本次失败，后续重试仍需处理';
}
export function documentBuildState(value: unknown): string {
  if (value === 'building') return '文档诊断构建中';
  if (value === 'ready') return '文档诊断构建完成';
  return knowledgeState(value);
}
export function time(value: unknown): string { return formatProjectTime(value); }
export function operationTime(value: unknown): string { return formatProjectTime(value, { precision: 'second' }); }
export function size(value: unknown): string {
  if (typeof value !== 'number' || !Number.isSafeInteger(value) || value < 0) return '未知';
  const bytes = value;
  return bytes < 1024 ? `${bytes} B` : bytes < 1024 * 1024 ? `${(bytes / 1024).toFixed(1)} KiB` : `${(bytes / 1024 / 1024).toFixed(2)} MiB`;
}
const retentionNames = {
  retained: '正文仍保留，读取时仍须核对权限与使用条件。',
  pending_deletion: '正文清退中，不能承诺原内容仍可恢复。',
  deleted: '正文已清退，版本治理记录仍保留。',
  unknown: '正文保留状态待核对，尚不能确认已清退。',
} satisfies Record<CatalogItem<'source_versions'>['content_retention_state'], string>;
/** 正文保留状态来自版本治理事实，不能由占用量或来源生命周期推断。 */
export function sourceVersionNotice(item: Pick<CatalogItem<'source_versions'>, 'rights_state' | 'content_retention_state'>): string {
  const retention = registeredLabel(retentionNames, item.content_retention_state) ?? retentionNames.unknown;
  if (item.rights_state !== 'expired') return retention;
  return `${retention} 此版本已到期，不能读取或引用。单独上传同一文件会创建新来源，需独立确认使用条件并发布。修改空间规则不会续期原版本。`;
}
export function failure(reason: unknown): string {
  if (reason instanceof TypeError && /Failed to fetch|NetworkError|Load failed/.test(reason.message))
    return '网络连接暂时中断，请检查网络后重新查询。';
  if (reason instanceof BusinessWorkbenchApiError) {
    return reason.traceId ? `${reason.message}（追踪：${reason.traceId}）` : reason.message;
  }
  return reason instanceof Error ? reason.message : '操作未完成，请核对当前状态。';
}
export type SourceGuidanceKind = 'unavailable' | 'unknown' | 'blocked' | 'older' | 'pending' | 'unpublished' | 'current';
type SourceReadiness = { kind: SourceGuidanceKind;
  label: string; detail: string; usable: boolean; tone: 'ready' | 'waiting' | 'blocked';
  activeVersion?: 'current' | 'older'; retryable?: boolean };
export function sourceReadiness(item: CatalogItem<'sources'>, space: CatalogItem<'space'> | undefined,
  activeSources: ActiveSourcesView | null, activeSourcesError: string | null = null): SourceReadiness {
  if (item.state !== 'readable') return { kind: 'unavailable', label: '当前不可读取', detail: '先核对资料访问状态与权利期限。', usable: false, tone: 'blocked' };
  if (activeSourcesError) return { kind: 'unavailable', label: '活动版本状态暂不可读', detail: activeSourcesError, retryable: true,
    usable: false, tone: 'blocked' };
  if (activeSources === null || (space?.active_knowledge_version_ref ?? '') !== (activeSources.active_knowledge_version_ref ?? '')) {
    return { kind: 'unknown', label: '状态待核对', detail: '活动版本收录情况尚未核实，请刷新后重试。', usable: false, tone: 'blocked' };
  }
  const members = activeSources.sources.filter(source => source.source_ref === item.source_ref);
  const summary = activeSources.selected_sources.find(source => source.source_ref === item.source_ref);
  const usableMembers = members.filter(member => member.rights_valid === true
    && (member.source_version_ref !== item.current_source_version_ref
      || item.rights_state === 'confirmed' && item.content_retention_state === 'retained'));
  if (members.length && (summary && summary.active_rights_valid !== true || !usableMembers.length)) {
    return { kind: 'blocked', label: '已收录 · 当前不可引用', detail: '请核对活动文件版本的访问状态、使用条件及有效期。',
      usable: false, tone: 'blocked' };
  }
  if (usableMembers.length) {
    if (!usableMembers.some(member => member.source_version_ref === item.current_source_version_ref)) {
      return { kind: 'older', label: members.some(member => member.source_version_ref === item.current_source_version_ref)
        ? '活动旧版可用 · 当前版不可用' : '旧版已收录 · 新版未收录',
        detail: '本条对话使用已核实有效的活动旧版；发送时仍会复核访问权限。当前版须满足使用条件并进入可用活动版本后才能引用。',
        usable: true, tone: 'ready', activeVersion: 'older' };
    }
    return { kind: 'current', label: members.length > 1 ? '多个版本已收录' : '当前版已收录',
      detail: members.length > 1 ? '当前版已收录；对话使用其中权限与使用条件有效的版本，发送时仍会复核。'
        : '可以在本条对话中指定此文件；发送时仍会复核访问权限。',
      usable: true, tone: 'ready', activeVersion: 'current' };
  }
  if (item.rights_state === 'expired') return { kind: 'blocked', label: '当前版使用条件已到期', detail: '当前版本不能读取、引用或直接发布。', usable: false, tone: 'blocked' };
  if (item.content_retention_state !== 'retained') return { kind: 'blocked', label: '当前版正文不可确认可用', detail: '请先核对正文保留状态，再处理空间发布。', usable: false, tone: 'blocked' };
  if (item.rights_state === 'pending_confirmation') return { kind: 'pending', label: '待发布准备', detail: '准备空间发布时默认采用有效的空间规则；不适用的版本可先调整说明。', usable: false, tone: 'waiting' };
  if (item.rights_state !== 'confirmed') return { kind: 'blocked', label: '使用条件不可用', detail: '先核对使用条件及有效期，再处理空间发布。', usable: false, tone: 'blocked' };
  return { kind: 'unpublished', label: '尚未启用', detail: '资料已分析，进入空间活动版本后才能用于问答。', usable: false, tone: 'waiting' };
}

export const knowledgeHomePages = {
  materials: 'sources', admin: 'use-conditions', evaluation: 'evaluation', processing: 'operations'
} as const satisfies Record<string, KnowledgeRoute['page']>;
export type KnowledgeWorkspaceKind = keyof typeof knowledgeHomePages;
export function isKnowledgeWorkspace(workspace: string): workspace is KnowledgeWorkspaceKind {
  return Object.hasOwn(knowledgeHomePages, workspace);
}

export function knowledgeRouteWorkspace(route: KnowledgeRoute): KnowledgeWorkspaceKind {
  if (route.page === 'operations' || route.page === 'operation') return 'processing';
  if (route.page === 'use-conditions' || route.page === 'release'
    || route.page === 'document' && route.section === 'build') return 'admin';
  return route.page === 'evaluation' || route.page === 'document' && route.section === 'evaluation'
    ? 'evaluation' : 'materials';
}

export function knowledgeRouteForSpaceChange(route: KnowledgeRoute): KnowledgeRoute {
  if (route.page === 'document') return { page: knowledgeHomePages[knowledgeRouteWorkspace(route)] };
  if (route.page === 'operation' || route.page === 'operations') {
    return { page: 'operations', bucket: route.bucket, commandType: route.commandType };
  }
  if (route.page === 'release' || route.page === 'use-conditions') return { page: route.page };
  return route;
}

/** 列表和详情共用发布动作；使用条件失效时不承诺可发布。 */
export function sourceReleaseLabel(kind: SourceGuidanceKind, rights: unknown,
  retention: CatalogItem<'source'>['content_retention_state'] | undefined): string | null {
  if (retention !== 'retained') return null;
  if (kind === 'unpublished' || kind === 'pending') return '去发布';
  return kind === 'older' && (rights === 'confirmed' || rights === 'pending_confirmation') ? '发布新版' : null;
}

/** 展示控制面记录的同内容冲突，以及宿主观察到的容量等待。 */
export function importResourceWait(progress: { phase: string; reason_code: string | null }) {
  if (progress.phase !== 'queued') return;
  switch (progress.reason_code) {
    case 'import_content_cleanup_pending':
      return { title: '等待同一内容清理', detail: '这份资料与正在清理的内容相同。清理完成后会自动继续，可在处理中心查看清理进度。' };
    case 'knowledge_storage_new_import_paused':
      return { title: '等待存储空间', detail: '数据卷的可用空间或文件数低于导入下限。容量恢复后会自动开始分析。' };
    case 'knowledge_import_gpu_capacity_pending':
      return { title: '等待 GPU 资源', detail: '指定 GPU 的可用显存不足。资源释放后会自动开始分析。' };
    case 'knowledge_import_executor_unavailable':
      return { title: '等待资料执行节点', detail: '资料已受理，工作台尚未连上任务接收端。连接恢复后会自动派发原操作。' };
    case 'knowledge_import_gpu_observation_unavailable':
      return { title: '等待 GPU 检查', detail: '暂时无法读取指定 GPU 的可用显存，后台会自动重查。' };
  }
}
