/** 解析工作台 HTTP 错误回执，保留诊断引用、字段提示及提交状态。 */
import type { components } from './schema.generated';

type BusinessWorkbenchErrorEnvelope = components['schemas']['ErrorEnvelope'];

export class BusinessWorkbenchApiError extends Error {
  constructor(message: string, readonly code = 'BUSINESS_WORKBENCH_REQUEST_FAILED', readonly traceId = '',
    readonly status = 0, readonly fieldErrors: Record<string, string> = {},
    readonly submissionState: 'not_written' | null = null) {
    super(message);
    this.name = 'BusinessWorkbenchApiError';
  }
}

/** 请求未得到可用响应时，页面展示与当前操作相符的恢复指引。 */
export function requestFailureMessage(reason: unknown, fallback: string): string {
  if (!(reason instanceof Error) || reason instanceof TypeError) return fallback;
  if (reason instanceof BusinessWorkbenchApiError && reason.code === 'ocr_policy_unconfigured') {
    return `${reason.message}\n请联系部署管理员核对模型绑定和策略。`;
  }
  return reason.message || fallback;
}

/** 详情中的任务投影也可能返回 404，只有会话域错误才能确认原会话不存在。 */
export function isConversationNotFound(reason: unknown): boolean {
  return reason instanceof BusinessWorkbenchApiError && reason.status === 404 && reason.code === 'CONVERSATION_NOT_FOUND';
}

export const sourceRestoreReasons = {
  available: '当前符合恢复条件，提交时仍会再次核对。',
  management_access_denied: '当前账号无权执行此操作，请核对组织、角色及资料归属。',
  space_access_revision_conflict: '空间状态已改变，请刷新后确认本次操作。',
  space_state_disallows_command: '知识空间当前不接受此操作，请核对空间状态。',
  source_restore_state_changed: '资料回收状态已变化，请刷新列表。',
  source_restore_window_expired: '资料已超过恢复截止时间。',
  source_restore_version_unavailable: '当前资料版本无法核验，请刷新后查看处理记录。',
  source_restore_package_unavailable: '当前版本的导入包不处于已接受状态，暂不能恢复。',
  source_restore_rights_not_effective: '当前版本的使用条件尚未生效，暂不能恢复。',
  source_restore_rights_expired: '当前版本的使用条件已到期；请按有效使用条件重新导入。',
  source_restore_rights_unavailable: '当前版本的使用条件无法核验，暂不能恢复。',
  source_restore_acl_unavailable: '资料当前访问规则不允许恢复，请核对授权。',
  source_permanent_deletion_started: '永久删除已经开始，资料不能恢复。',
} satisfies Record<components['schemas']['SourceRestoreReasonV1'], string>;

export const ocrAvailabilityLabels = {
  ready: '可用',
  ocr_service_access_unbound: '本实例尚无可用的 OCR 服务凭据',
  ocr_service_access_denied: 'OCR 服务未接受本实例的凭据',
  ocr_engine_unavailable: 'OCR 引擎未就绪'
} satisfies Record<components['schemas']['OcrModelOption']['availability'], string>;

const reasonMessages: Readonly<Record<string, string>> = {
  planning_busy: '已有规划正在生成或已达到每分钟限额，请稍后重新尝试。',
  planning_in_progress: '原计划尚在生成，请稍后用相同目标核对结果。',
  planning_result_changed: '原规划调用状态已变化，请先核对协作记录。',
  planning_dispatch_denied: '暂时无法确认本次模型调用，请核对协作记录。',
  collaboration_paused: '当前暂不接受此类新协作，已提交的任务仍可在协作记录中处理。',
  collaboration_unavailable: '当前协作不可用，请刷新会话并核对权限。',
  collaboration_version_changed: '协作进度已更新，请核对最新状态后再操作。',
  collaboration_agent_denied: '智能体未开放此协作模式，请更换智能体或改为手动编排。',
  collaboration_operation_conflict: '本次提交已绑定其他计划，请先核对协作记录。',
  collaboration_attachment_unavailable: '无法读取本会话中的原文件，请重新上传。',
  collaboration_input_unavailable: '前置资料或结果已不可用，请移除引用并重新选择。',
  collaboration_input_changed: '前置任务有新的执行结果，请重新选择版本。',
  collaboration_graph_invalid: '请检查重复步骤、循环依赖和执行深度。',
  collaboration_branch_busy: '相关步骤仍在执行或已达到重试上限，请先核对状态。',
  collaboration_action_invalid: '当前步骤状态已变化，请重新核对可用操作。',
  collaboration_limit: '待执行的协作组已达上限，请先处理正在运行的任务。',
  collaboration_check_required: '请先核实原操作的实际结果。',
  collaboration_source_unavailable: '暂时无法核实前置结果，请稍后重试。',
  parallel_unavailable: '当前环境暂停受理并行任务，请核对服务状态。',
  parallel_conversation_full: '当前对话的活动任务已达上限。请等待一项结束，或在活动任务中单独停止。',
  parallel_account_full: '账号的活动任务已达上限。请在任务中心核对各对话的执行情况。',
  agent_access_denied: '当前账号没有使用权限。',
  agent_scope_denied: '不能在所选范围内创建智能体，请检查组织和角色。',
  agent_unavailable: '智能体已停用或当前账号无权使用，请刷新目录重新选择。',
  agent_personal_sharing_denied: '个人智能体只供本人使用，不能共享给其他账号。',
  agent_authority_changed: '智能体权限发生变化，请重新选择。',
  agent_version_changed: '智能体已有更新，请重新读取版本并确认。',
  agent_selection_changed: '另一个窗口已切换智能体，请重新核对后发送。',
  agent_operation_conflict: '创建请求已经受理，请刷新目录核对原记录。',
  agent_already_disabled: '智能体已停用，请刷新目录。',
  agent_configuration_too_large: '配置内容过长，请减少长文本或绑定数量。',
  agent_directory_unavailable: '智能体目录暂不可用，请稍后重试。',
  agent_knowledge_denied: '当前智能体不允许使用所选资料。请调整资料范围或切换智能体。',
  agent_knowledge_unavailable: '当前智能体需要知识库服务，请检查运行状态。',
  agent_tools_unavailable: '当前没有满足要求的工具，请核对智能体设置或选择可用的服务。',
  agent_vision_unavailable: '当前未装配图像读取能力，请核对附件读取权限和图像服务。',
  agent_documents_unavailable: '当前未开放文档读取，请核对知识范围和附件读取权限。',
  agent_mcp_denied: '当前智能体不允许所选外部服务，请调整工具选择。',
  agent_attachment_denied: '当前智能体未开放附件读取，请更换智能体或移除附件。',
  ocr_service_access_unbound: ocrAvailabilityLabels.ocr_service_access_unbound,
  ocr_service_access_denied: ocrAvailabilityLabels.ocr_service_access_denied,
  ocr_policy_unconfigured: '本实例尚未配置 OCR 模型策略。',
  plugin_configuration_conflict: '插件配置已更新，请刷新后核对并重新提交。',
  conversation_not_recycled: '这条聊天仍在正常列表中，请先移入回收站。',
  conversation_settlement_pending: '原消息的外部派发尚未完成结算，暂不能永久删除。请稍后刷新核对。',
  login_required: '登录已失效，请重新登录。', login_failed: '账户名或密码不正确。',
  login_rate_limited: '登录尝试过多，请一分钟后重试。', account_not_initialized: '请先在服务器初始化管理员账户。',
  csrf_rejected: '会话保护信息已失效，请刷新页面。', origin_rejected: '访问来源与安装配置不一致。',
  password_length_invalid: '新密码须为 15 至 256 个字符。',
  username_invalid: '账号名须为 1 至 64 个可显示字符，首尾不能有空格。',
  username_already_exists: '账号名已存在，请使用其他名称。',
  account_identity_invalid: '组织或部门引用不符合要求，请核对后重试。',
  account_management_forbidden: '当前账号无权执行此管理操作。',
  knowledge_source_unavailable: '资料当前不可用，请刷新列表并核对访问权限。',
  import_operation_not_retryable: '当前不能从这次记录重试，请重新读取处理记录并选择可用操作。',
  import_retry_previous_operation_invalid: '这次原包重试的依据已变化，请重新读取处理记录并核对当前可用操作。',
  sharing_target_unavailable: '分享对象不在当前组织或已停用，请重新选择。',
  account_revision_conflict: '账号身份已被调整，请重新读取后修改。',
  account_unavailable: '账号不存在或已不可用，请刷新列表。',
  last_platform_administrator_required: '必须保留至少一个启用的平台管理员。',
  knowledge_not_configured: '本实例未启用知识库。请联系管理员启用后再试。',
  knowledge_environment_unavailable: '知识环境当前不可用；若刚提交操作，请先核对原操作，再查看诊断。',
  postgres_statement_failed: '数据库语句执行失败，请保留原操作并查看诊断中的错误类别。',
  publication_draft_capacity_exceeded: '草稿的版本选择或例外数量已达上限，请缩小本次范围后重试。',
  evaluation_execution_not_verified: '后台退出结果尚未核定，请先查看原操作的执行与对账状态。',
  evaluation_content_unavailable: '评测资料当前不可读取，请核对回收状态、权利期限和访问规则。',
  evaluation_access_unavailable: '当前账户访问状态已失效，请重新登录后重试。',
  evaluation_definition_missing: '此评测定义不存在，请刷新评测集目录。',
  evaluation_development_source_too_large: '这份文件的材料超过 50 项，请换用较小的开发校准资料。',
  evaluation_development_preparation_timed_out: '开发校准草稿读取资料或准备时超时，请按评测集引用核对是否已保存。',
  evaluation_source_rights_unconfirmed: '这份文件的使用条件尚未确认，请先确认后再准备校准样本。',
  evaluation_preparation_no_candidate: '这份文件没有可用于拟题的正文片段，请检查资料导入和检索内容。',
  evaluation_sample_unavailable: '本次定义中没有所选题目，请重新选择。',
  evaluation_sample_edit_invalid: '题目或标准事实不完整，请保留全部事实并核对填写内容。',
  evaluation_conflict_claims_not_distinct: '同一冲突组中的标准事实内容相同，请写明各方依据之间的差异。',
  evaluation_sample_exclusion_invalid: '待移出的题目无效，或将使草稿没有题目；请读取当前草稿并重新选择。',
  evaluation_sample_exclusion_source_orphaned: '所选题目会使某份已冻结来源没有评测题；请为该来源保留至少一题，或另建开发集。',
  evaluation_definition_revision_conflict: '评测草稿已变化，请读取当前草稿并核对后再提交。',
  evaluation_definition_incomplete: '评测草稿尚未完整保存，请先核对原准备结果。',
  evaluation_review_changed_during_read: '评阅在读取期间发生变化，请刷新当前记录后重新核对。',
  evaluation_review_target_changed: '本页内容与当前评阅对象不一致，请重新核对内容后提交。',
  evaluation_review_inventory_incomplete: '评阅计数遗漏了模型事实或标准数值，请核对完整回答。',
  evaluation_review_revision_conflict: '已有更新的评阅，请重新读取后确认本次修改。',
  evaluation_review_request_conflict: '原请求已用于另一份评阅，请先读取原结果。',
  evaluation_run_already_adopted: '本次评测已形成结论，不能改写已采用的评阅。',
  knowledge_operation_unavailable: '未找到可访问的操作。若先前提交结果未知，请保留原引用继续核对。',
  knowledge_operation_already_finished: '操作已结束，请刷新查看最终结果。',
  knowledge_operation_cannot_continue: '该操作不能直接接续，请按当前结果处理。',
  management_followup_unavailable: '原操作已保留，后台暂时无法启动。修复环境后可继续原操作。',
  space_mapping_conflict: '当前组织和用途已有活动空间，请刷新并使用现有空间。',
  source_access_revision_conflict: '资料状态已改变，请刷新后确认本次操作。',
  knowledge_version_state_conflict: '知识版本状态已改变，请刷新后确认。',
  knowledge_version_activation_precondition_failed: '版本尚不满足启用条件，请核对构建完整性和访问状态。',
  upload_content_already_exists: '所选资料已有相同内容的版本。可在版本详情确认使用条件，或选择新文件更新。',
  upload_requires_private_space: '公共资料上传需要使用依据、期限和平台共享许可，请补全后重新上传。',
  source_update_revision_conflict: '原资料或版本已改变，请刷新后重新选择要更新的资料。',
  source_preview_unavailable: '资料当前不可预览，请核对回收状态、权利期限及访问规则。',
  source_preview_invalid: '资料的解析关系不完整，请查看分析结果和相关操作诊断。',
  source_preview_content_unavailable: '正文读取未完成，请刷新资料状态后重试。',
  source_preview_changed: '资料或权限在读取期间发生变化，请刷新后重新预览。',
  source_preview_busy: '正在读取其他资料，请稍后重试预览。',
  upload_handoff_unavailable: '上传已保留，导入交接暂时不可用。请使用原上传引用重试。',
  source_restore_not_allowed: '资料状态已变化，请刷新恢复资格。',
  ...sourceRestoreReasons,
  usage_rule_revision_conflict: '空间规则已改变，请刷新后核对默认规则和资料例外。',
  usage_rule_confirmation_required: '当前尚未设置空间规则，请设置可复用的规则，或为本次资料版本补充单独说明。',
  source_rights_confirmation_conflict: '所选资料版本状态已不符合确认条件，请刷新资料列表。',
  source_rights_window_unavailable: '使用依据尚未生效或已经到期，请核对实际使用期限。',
  rights_confirmation_order_invalid: '本次确认包含重复资料版本，请刷新后重新选择。',
  knowledge_request_too_large: '本次补充说明过多，请分批确认这些资料。',
  knowledge_request_invalid: '本次提交的资料或修订信息无效，请核对后重新确认。',
  build_preparation_too_large: '资料集合超出单次构建请求的容量，请调整空间内容后重新准备。',
  build_scope_source_invalid: '构建范围与所选文件不一致，请从文件或空间发布入口重新开始。',
  build_preparation_scope_changed: '构建准备范围已变化，请重新打开并核对。',
  build_selected_source_changed: '所选来源资料或授权状态已变化，当前操作无法继续。请核对变化并重新确认相关范围。',
  build_source_set_incomplete: '构建范围不完整，请刷新并重新核对可采用来源。',
  build_document_scope_invalid: '文档构建包含其他文件的来源，请重新选择当前文档。',
  knowledge_document_build_not_publishable: '此版本属于文档诊断构建。请在发布工作区确认空间发布。',
  development_evaluation_target_unavailable: '目标构建已改变或尚未完成，请刷新该文件的构建状态。',
  development_evaluation_definition_unavailable: '所选开发评测样本尚未确认或版本已改变，请刷新评测定义。',
  development_evaluation_document_scope_invalid: '评测样本与所选文件版本不一致，请仅选择该文件的样本。',
  development_evaluation_request_invalid: '评测请求不完整，请刷新文件构建和样本后重试。',
  outbox_dependency_unavailable: '前置任务尚未满足处理条件，请查看关联任务并处理阻断原因。',
  ocr_engine_unavailable: '识别引擎未就绪，原图和历史仍保留。请联系维护人员。',
  ocr_configuration_conflict: 'OCR 配置已更新，请刷新后重新选择模型。',
  ocr_selection_invalid: '所选模型或思考模式不可用，请重新选择。',
  ocr_configuration_invalid: 'OCR 实例配置不完整，请联系管理员。',
  ocr_disabled: '图片 OCR 已停用，历史记录仍可查看。',
  ocr_service_unavailable: 'OCR 服务暂不可用，请稍后重试。',
  ocr_access_revoked: '当前账号或授权分区已改变，不能继续访问这批资料。',
  ocr_not_found: '当前账号在此分区没有可读取的图片或结果。',
  ocr_quota_exceeded: 'OCR 容量不足，回收站和在途预留也计入额度。',
  ocr_image_invalid: '图片无法解码，请重新选择有效图片。',
  ocr_image_too_large: '图片超过允许大小，请减小后重新提交。',
  ocr_recycle_expired: '七天回收期已满，不能恢复。',
  ocr_request_conflict: '此提交引用已用于另一批图片，请重新选择文件。',
  upload_expired: '上传暂存已过期，请重新上传文件。',
  upload_format_unsupported: '请选择 PNG、JPEG、PDF、DOCX 或 XLSX 文件。',
  upload_format_mismatch: '文件内容与扩展名不一致。请选择原始文件，或另存为正确格式后重新上传。',
  upload_quota_exceeded: '上传容量不足，请清理过期暂存或联系维护者。',
  diagnostics_source_unavailable: '运行日志暂时无法读取，请稍后重试；服务不可用时可使用宿主管理命令诊断。',
  knowledge_source_not_active: '所选文件未进入空间活动知识版本。请查看该文件的构建状态与空间活动版本。',
  knowledge_source_rights_unavailable: '所选文件已启用，但当前来源或使用条件不可用。请在文件库核对访问状态、使用条件和有效期。',
  knowledge_version_changed: '知识版本已变化，请刷新文件库并重新选择文件。',
  knowledge_active_sources_unavailable: '无法核对活动清单，请稍后刷新文件库。',
};

function isErrorEnvelope(value: unknown): value is BusinessWorkbenchErrorEnvelope {
  if (
    typeof value !== 'object' ||
    value === null ||
    Reflect.get(value, 'success') !== false ||
    Reflect.get(value, 'data') !== null ||
    typeof Reflect.get(value, 'trace_id') !== 'string' ||
    typeof Reflect.get(value, 'timestamp') !== 'string'
  ) {
    return false;
  }
  const error: unknown = Reflect.get(value, 'error');
  return (
    typeof error === 'object' &&
    error !== null &&
    typeof Reflect.get(error, 'code') === 'string' &&
    typeof Reflect.get(error, 'message') === 'string'
  );
}

export async function responseError(response: Response): Promise<BusinessWorkbenchApiError> {
  try {
    const value: unknown = await response.json();
    if (typeof value === 'object' && value !== null && 'reason' in value) {
      const reason = String(value.reason);
      let message = reasonMessages[reason];
      if (typeof message === 'string' && 'step_number' in value && typeof value.step_number === 'number'
        && Number.isInteger(value.step_number) && value.step_number >= 1 && value.step_number <= 8) {
        message = `第 ${value.step_number} 步未通过校验。${message}`;
      }
      if (reason === 'knowledge_environment_unavailable' && 'next_action' in value
        && value.next_action === 'refresh') {
        message = '知识环境当前不可用，请刷新当前页；若仍不可用，请查看操作与诊断。';
      }
      const traceHeader = response.headers.get('X-Trace-Id') ?? '';
      const traceId = /^trc_[0-9a-f]{32}$/.test(traceHeader) ? traceHeader : '';
      return new BusinessWorkbenchApiError(typeof message === 'string' ? message : '操作未完成，请核对原操作和当前状态。', reason, traceId, response.status, {},
        'submission_state' in value && value.submission_state === 'not_written' ? 'not_written' : null);
    }
    if (isErrorEnvelope(value)) {
      const details = value.error.details;
      const fields = details && typeof details === 'object' && !Array.isArray(details)
        ? Object.fromEntries(Object.entries(details).filter(([key, message]) =>
          /^[A-Za-z][A-Za-z0-9_.\[\]-]{0,127}$/.test(key) && typeof message === 'string' && message.length <= 256).slice(0, 16)) : {};
      return new BusinessWorkbenchApiError(value.error.message, value.error.code, value.trace_id, response.status, fields,
        details?.submission_state === 'not_written' ? 'not_written' : null);
    }
  } catch {
    // 非 JSON 的反向代理或传输失败返回固定错误，不把响应正文带入页面。
  }
  const status = response.status;
  const message = status === 401 ? '登录已失效，请重新登录。'
    : status === 403 ? '当前请求未获授权，请核对登录账号和访问权限。'
    : status === 429 ? '请求过于频繁，请稍后再试。'
    : status >= 500 ? '服务暂时不可用，请稍后刷新并核对操作结果。'
    : '请求失败';
  return new BusinessWorkbenchApiError(`${message}（HTTP ${status}）`, 'REQUEST_FAILED', '', status);
}
