/** 使用 OpenAPI 合同调用同源 API；成功、失败和会话清理均核对原请求的会话代次。 */
import { businessWorkbenchOperations } from './contract.generated';
import type { components, operations } from './schema.generated';
import { prepareAttachmentFile, validateAttachmentHeader } from './attachmentFiles';
import { BusinessWorkbenchApiError, responseError } from './responseErrors';

export { BusinessWorkbenchApiError, isConversationNotFound, requestFailureMessage, sourceRestoreReasons } from './responseErrors';

export type PluginDirectory = components['schemas']['PluginDirectory'];
export type McpPreferences = components['schemas']['McpPreferences'];
export type PluginConfigurationRevision = components['schemas']['PluginConfigurationRevision'];
export type TimeCalibrationConfiguration = components['schemas']['TimeCalibrationConfiguration'];
export type PluginConfiguration = PluginConfigurationRevision['configuration'];
export type McpPluginConfiguration = Extract<PluginConfiguration, { kind: 'mcp' }>;
export type McpAdmission = components['schemas']['McpAdmission'];
export type McpImportPreview = components['schemas']['McpImportPreview'];
export type McpImportReceipt = components['schemas']['McpImportReceipt'];
export type McpInstanceStatus = components['schemas']['McpInstanceStatus'];
export type McpTrialReceipt = components['schemas']['McpTrialReceipt'];
export type McpProbeConfiguration = components['schemas']['McpProbeConfiguration'];
export type PluginConfigurationValidation = components['schemas']['PluginConfigurationValidation'];
export type PluginProbeReceipt = components['schemas']['PluginProbeReceipt'];

export type OcrBatch = components['schemas']['BatchView'];
export type OcrBatchPage = components['schemas']['BatchPage'];
export type OcrAttemptPage = components['schemas']['AttemptPage'];
export type OcrDocument = components['schemas']['OcrDocument'];
export type OcrQuota = components['schemas']['QuotaView'];
export type OcrBatchRequest = components['schemas']['BatchRequest'];
export type OcrModelOptions = components['schemas']['OcrModelOptions'];
export type OcrSelectionRequest = components['schemas']['OcrSelectionRequest'];
export type OcrSelection = components['schemas']['OcrExecutionSelection'];
export type OcrPluginConfiguration = components['schemas']['OcrPluginConfiguration'];

export type BootstrapData = components['schemas']['BusinessWorkbenchBootstrapData'];
export type WebCapabilities = NonNullable<BootstrapData['web']>;
export type MessageWeb = NonNullable<components['schemas']['WorkbenchMessageCreate']['web']>;
type TaskWebEnvelope = operations['businessWorkbenchTaskWeb']['responses'][200]['content']['application/json'];
export type TaskWeb = TaskWebEnvelope['data'];
export type TaskWebDecision = operations['businessWorkbenchTaskWebDecision']['requestBody']['content']['application/json'];
export type TaskWebStop = operations['businessWorkbenchTaskWebStop']['requestBody']['content']['application/json'];
export type ConversationSummary = components['schemas']['ConversationSummaryData'];
export type ConversationList = components['schemas']['ConversationListData'];
export type ConversationTrashPage = components['schemas']['ConversationTrashPage'];
export type ConversationDetail = components['schemas']['BusinessWorkbenchConversationDetail'];
export type ConversationMessage = components['schemas']['ConversationMessageHistoryItem'];
export type DisplayCard = components['schemas']['DisplayCard'];
export type TaskAnswerEvent = components['schemas']['TaskAnswerStreamEvent'] | components['schemas']['TaskAnswerStreamError'];
export type ConversationCitations = components['schemas']['WorkbenchConversationCitations'];
export type CitationPresentation = components['schemas']['CitationPresentation'];
export type MessageKnowledge = components['schemas']['ConversationMessageKnowledge'];
export type MessageMcp = components['schemas']['ConversationMessageMcp'];
export type PlanningRequest = components['schemas']['PlanningRequest'];
export type PlanningResult = components['schemas']['PlanningResult'];
export type CollaborationControl = components['schemas']['CollaborationControl'];
export type CollaborationCreate = components['schemas']['CollaborationCreate'];
export type CollaborationNode = components['schemas']['CollaborationNode'];
export type CollaborationPage = components['schemas']['CollaborationPage'];
export type CollaborationPlan = components['schemas']['CollaborationPlan'];
export type CollaborationStep = components['schemas']['CollaborationStep'];
export type CollaborationView = components['schemas']['CollaborationView'];
export type ResultVersion = components['schemas']['ResultVersion'];
export type AgentBudget = components['schemas']['AgentBudget'];
export type AgentCard = components['schemas']['AgentCard'];
export type AgentCatalog = components['schemas']['AgentCatalog'];
export type AgentChange = components['schemas']['AgentChange'];
export type AgentChoice = components['schemas']['AgentChoice'];
export type AgentConfiguration = components['schemas']['AgentConfiguration'];
export type AgentCreate = components['schemas']['AgentCreate'];
export type AgentEditor = components['schemas']['AgentEditor'];
export type AgentIdentity = components['schemas']['AgentIdentity'];
export type AgentKnowledge = components['schemas']['AgentKnowledge'];
export type AgentScope = components['schemas']['AgentScope'];
export type AgentCapability = components['schemas']['AgentCapability'];
export type AgentProfile = components['schemas']['AgentProfile'];
export type ConversationAgent = components['schemas']['ConversationAgent'];
export type AgentSubmission = { parallel?: boolean; agent?: AgentChoice; agent_revision?: number };
export type UploadQuestionOptions = AgentSubmission & { model_profile?: ModelProfileSelection; mcp?: MessageMcp;
  interaction?: Extract<MessageInteraction, { kind: 'new_task' }> };
export type TaskSummary = components['schemas']['WorkbenchTaskSummaryData'];
export type TaskList = components['schemas']['TaskPageData'];
export type TaskResult = components['schemas']['WorkbenchTaskResult'];
export type ToolResultPage = components['schemas']['ToolResultPage'];
export type TaskControl = components['schemas']['TaskControl'];
export type TaskContinue = components['schemas']['TaskContinue'];
export type TaskContinuation = components['schemas']['TaskContinuationData'];
export type ConversationTaskControl = components['schemas']['ConversationTaskControl'];
export type TaskRound = components['schemas']['WorkbenchTaskRound'];
export type TaskProgress = components['schemas']['TaskLinkedProgressData'];
export type TaskRerunMaterials = components['schemas']['TaskRerunMaterialsData'];
export type TaskHistory = components['schemas']['TaskHistoryPage'];
export type TaskHistoryEvents = components['schemas']['TaskHistoryEvents'];
export type FeedbackReference = components['schemas']['FeedbackReference'];
export type MessageInteraction = NonNullable<components['schemas']['WorkbenchMessageCreate']['interaction']>;
export type UploadQuestionSelection = components['schemas']['WorkbenchUploadSelection'];
export function newMessageKey(): string {
  return `idem_business_workbench_${crypto.randomUUID().replaceAll('-', '')}`;
}
export type ModelProfileSelection = components['schemas']['ModelProfileSelection'];
export type ChatModelDirectory = components['schemas']['ChatModelDirectory'];
export type RegisteredChatModel = components['schemas']['RegisteredChatModel'];
export type ModelProfileCatalog = components['schemas']['ModelProfileCatalog'];
export type ModelConfigurationRevision = components['schemas']['ModelConfigurationRevision'];
export type ModelConfiguration = components['schemas']['ModelConfiguration'];
export type ModelGeneration = components['schemas']['ModelGeneration'];

type BootstrapEnvelope = components['schemas']['ResponseEnvelope_BusinessWorkbenchBootstrapData_'];
type ConversationListEnvelope = components['schemas']['ResponseEnvelope_ConversationListData_'];
type ConversationCreateEnvelope = components['schemas']['ResponseEnvelope_ConversationCreateData_'];
type ConversationDetailEnvelope = components['schemas']['ResponseEnvelope_BusinessWorkbenchConversationDetail_'];
type ConversationDeleteEnvelope = components['schemas']['ResponseEnvelope_ConversationDeleteData_'];
type ConversationTrashEnvelope = components['schemas']['ResponseEnvelope_ConversationTrashPage_'];
type ConversationRecycleEnvelope = components['schemas']['ResponseEnvelope_ConversationRecycleResult_'];
type ConversationMessageEnvelope = components['schemas']['ResponseEnvelope_ConversationMessageData_'];
type ConversationCitationsEnvelope = components['schemas']['ResponseEnvelope_WorkbenchConversationCitations_'];
type ToolResultEnvelope = components['schemas']['ResponseEnvelope_ToolResultPage_'];
type TaskListEnvelope = components['schemas']['ResponseEnvelope_TaskPageData_'];
type TaskEnvelope = components['schemas']['ResponseEnvelope_WorkbenchTaskSummaryData_'];
type TaskRoundEnvelope = components['schemas']['ResponseEnvelope_WorkbenchTaskRound_'];
type TaskProgressEnvelope = components['schemas']['ResponseEnvelope_TaskLinkedProgressData_'];
type TaskHistoryEnvelope = components['schemas']['ResponseEnvelope_TaskHistoryPage_'];
type TaskHistoryEventsEnvelope = components['schemas']['ResponseEnvelope_TaskHistoryEvents_'];
type FeedbackReferenceEnvelope = components['schemas']['ResponseEnvelope_FeedbackReference_'];
type BusinessWorkbenchSuccessEnvelope = {
  [Name in keyof components['schemas']]: components['schemas'][Name] extends {
    success: true; error: null; data: unknown; trace_id: string; timestamp: string;
  } ? components['schemas'][Name] : never;
}[keyof components['schemas']];
export type SessionView = components['schemas']['SessionView'];
export type AccountView = components['schemas']['AccountView'];
export type AccountPage = components['schemas']['AccountPage'];
export type AccountAuditEntry = components['schemas']['AccountAuditEntry'];
export type AccountCreate = components['schemas']['AccountCreateRequest'];
export type AccountIdentityUpdate = components['schemas']['AccountIdentityRequest'];
export type SharingTargetPage = components['schemas']['SharingTargetPage'];
export type CatalogView = components['schemas']['ManagementViewV1'];
type CatalogResponse = operations['businessWorkbenchKnowledgeCatalog']['responses'][200]['content']['application/json'];
export type CatalogPage<View extends CatalogView = CatalogView> = Extract<CatalogResponse, { view: View }>;
export type CatalogItem<View extends CatalogView = CatalogView> = CatalogPage<View>['items'][number];
export type ActiveSourcesView = components['schemas']['ActiveSourcesView'];
export type KnowledgeOperation = components['schemas']['OperationView'];
export type OperationTaskPage = components['schemas']['OperationTaskPage'];
export type ProcessingPage = components['schemas']['ProcessingPageV1'];
export type ProcessingStages = components['schemas']['ProcessingStagesV1'];
export type Publication = components['schemas']['PublicationViewV1'];
export type PublicationDraft = components['schemas']['PublicationDraftV1'];
export type PublicationSnapshot = components['schemas']['PublicationSnapshotV1'];
export type PublicationPreflight = components['schemas']['PublicationPreflightV1'];
export type PublicationSourcePage = components['schemas']['PublicationSourcePageV1'];
export type PublicationPolicy = components['schemas']['PublicationPolicyV1'];
export type PublicationDraftInput = components['schemas']['PublicationDraftRequest'];
export type PublicationStartInput = components['schemas']['PublicationStartRequest'];
export type PublicationActionInput = components['schemas']['PublicationActionRequest'];
export type UploadRequest = components['schemas']['UploadRequest'];
export type UploadView = components['schemas']['UploadView'];
export type UploadPage = components['schemas']['UploadPage'];
export type UploadDetails = components['schemas']['UploadDetails'];
export type UploadTransferProgress = { loadedBytes: number; totalBytes: number | null; sent: boolean };
export type SourcePreviewPage = components['schemas']['SourcePreviewPage'];
export type SourceFilesPage = components['schemas']['SourceFilesPage'];
export type StoredSlicePage = components['schemas']['StoredSlicePage'];
export type ContentAccess = components['schemas']['ContentAccess'];
export type SourceUseTerms = components['schemas']['SourceUseTermsV1-Input'];
export type BuildPreparation = components['schemas']['BuildPreparationV1'];
export type BuildRequest = components['schemas']['BuildRequest'];
export type SelectedSourceSummary = components['schemas']['SelectedSourceSummary'];
export type EvaluationDefinitionPage = components['schemas']['EvaluationDefinitionPage'];
export type EvaluationDefinitionState = components['schemas']['EvaluationDefinitionState'];
export type InternalDevelopmentDraftRequest = components['schemas']['InternalDevelopmentDraftRequest'];
export type DevelopmentRefusalSampleRequest = components['schemas']['DevelopmentRefusalSampleRequest'];
export type EvaluationSampleExclusionRequest = components['schemas']['EvaluationSampleExclusionRequest'];
export type EvaluationSampleDetail = components['schemas']['EvaluationSampleDetail'];
export type EvaluationSampleEditRequest = components['schemas']['EvaluationSampleEditRequest'];
export type EvaluationSampleEvidence = components['schemas']['EvaluationSampleEvidence'];
export type EvaluationNumericStandard = EvaluationSampleEditRequest['numeric_tuples'][number];
export type EvaluationPreparationView = components['schemas']['EvaluationPreparationView'];
export type EvaluationAxisPage = components['schemas']['EvaluationAxisPage'];
export type EvaluationAxisDetail = components['schemas']['EvaluationAxisDetail'];
export type EvaluationAxisCursor = components['schemas']['EvaluationAxisCursor'];
export type EvaluationReviewRequest = components['schemas']['EvaluationReviewRequest'];
export type EvaluationReviewSaved = components['schemas']['EvaluationReviewSaved'];
export type EvaluationFinalization = components['schemas']['EvaluationFinalization'];
export type RuntimeOverview = components['schemas']['RuntimeOverviewV1'];
export type RuntimeLogPage = components['schemas']['RuntimeLogPageV1'];
export type RuntimeLogEvent = components['schemas']['RuntimeLogEventV1'];
export type RuntimeDiagnosticExport = components['schemas']['RuntimeDiagnosticExportV1'];
export type RuntimeLogQuery = NonNullable<operations['businessWorkbenchDiagnosticEvents']['parameters']['query']>;
// 操作身份和返回值由 OpenAPI 决定，不手工维护另一份管理路由或请求模型名单。
export type KnowledgeMutationName = {
  [Name in keyof operations]: operations[Name] extends {
    requestBody: { content: { 'application/json': { operation_ref: string } } };
  } ? Extract<operations[Name]['responses'][keyof operations[Name]['responses']], {
    content: { 'application/json': KnowledgeOperation };
  }> extends never ? never : Name : never
}[keyof operations];
type MutationBody<Name extends KnowledgeMutationName> = operations[Name] extends {
  requestBody: { content: { 'application/json': infer Body } };
} ? Body : never;
type MutationParameters<Name extends KnowledgeMutationName> = Name extends KnowledgeMutationName
  ? operations[Name]['parameters']['path'] extends undefined ? Record<string, never>
    : NonNullable<operations[Name]['parameters']['path']> : never;
export type KnowledgeMutation = { [Name in KnowledgeMutationName]: {
  name: Name; parameters: MutationParameters<Name>; body: MutationBody<Name>;
} }[KnowledgeMutationName];

/** SSE 包络包含正文最多六倍的 JSON 转义、事件字段或有界错误详情。 */
const MAX_ANSWER_STREAM_FRAME_CHARACTERS = 32 * 1024;

export class BusinessWorkbenchApiClient {
  #csrfToken = '';
  #csrfHeader = '';
  #generation = 0;
  #sessionAccount: string | null = null;
  #sessionIdentity: SessionView | null = null;
  onUnauthorized: () => void = () => {};
  onSessionChanged: () => void = () => {};

  get sessionGeneration(): number { return this.#generation; }
  /** 仅给浏览器草稿划分账户归属；不能替代服务端权限核验。 */
  get sessionAccount(): string | null { return this.#sessionAccount; }
  get sessionIdentity(): SessionView | null { return this.#sessionIdentity; }

  clearSession(): void {
    this.#sessionAccount = null;
    this.#sessionIdentity = null;
    this.#csrfToken = '';
    this.#csrfHeader = '';
    this.#generation += 1;
  }

  async login(username: string, password: string): Promise<SessionView> {
    const operation = businessWorkbenchOperations.businessWorkbenchLogin;
    const generation = this.#generation;
    const previous = this.#sessionIdentity;
    const response = await this.#json<SessionView>(operation.path, {
      method: operation.method, body: JSON.stringify({ username, password })
    });
    return this.#rememberSession(response, generation, previous);
  }

  async session(): Promise<SessionView> {
    const operation = businessWorkbenchOperations.businessWorkbenchSession;
    const generation = this.#generation;
    const previous = this.#sessionIdentity;
    const response = await this.#json<SessionView>(operation.path, { method: operation.method });
    return this.#rememberSession(response, generation, previous);
  }

  async activity(): Promise<SessionView> {
    const operation = businessWorkbenchOperations.businessWorkbenchActivity;
    const generation = this.#generation;
    const previous = this.#sessionIdentity;
    return this.#rememberSession(await this.#json<SessionView>(operation.path, { method: operation.method }), generation, previous);
  }

  async logout(): Promise<void> {
    const operation = businessWorkbenchOperations.businessWorkbenchLogout;
    const generation = this.#generation;
    try { await this.#fetch(operation.path, { method: operation.method }); }
    finally { if (generation === this.#generation) this.clearSession(); }
  }

  async changePassword(oldPassword: string, newPassword: string): Promise<void> {
    const operation = businessWorkbenchOperations.businessWorkbenchChangePassword;
    const generation = this.#generation;
    await this.#fetch(operation.path, { method: operation.method,
      body: JSON.stringify({ old_password: oldPassword, new_password: newPassword }) });
    this.#requireGeneration(generation);
    this.clearSession();
  }

  async revokeSessions(): Promise<void> {
    const operation = businessWorkbenchOperations.businessWorkbenchRevokeSessions;
    const generation = this.#generation;
    await this.#fetch(operation.path, { method: operation.method });
    this.#requireGeneration(generation);
    this.clearSession();
  }

  #rememberSession(session: SessionView, generation: number, previous: SessionView | null): SessionView {
    this.#requireGeneration(generation);
    const current = this.#sessionIdentity;
    // 同会话已采用的续期不被并发迟到响应回退；顺序请求仍采用服务端截止。
    if (current && current !== previous && current.csrf_token === session.csrf_token
      && current.csrf_header === session.csrf_header && current.account_ref === session.account_ref
      && current.authorization_revision === session.authorization_revision && current.expires_at === session.expires_at
      && session.idle_expires_at < current.idle_expires_at) return current;
    this.#sessionIdentity = session;
    this.#rememberProtection(session.csrf_token, session.csrf_header, `${session.account_ref}:${session.authorization_revision}`);
    return session;
  }

  #rememberProtection(token: string, header: string, account?: string): void {
    const hadSession = this.#csrfToken !== '';
    const changed = this.#csrfToken !== token;
    const accountChanged = account !== undefined && this.#sessionAccount !== account;
    this.#csrfToken = token;
    this.#csrfHeader = header;
    if (account !== undefined) this.#sessionAccount = account;
    else if (changed) { this.#sessionAccount = null; this.#sessionIdentity = null; }
    if (changed || accountChanged) {
      this.#generation += 1;
      // 初次取得保护值也隔离此前的匿名请求；已有会话替换才需要重挂载工作台。
      if (hadSession) this.onSessionChanged();
    }
  }

  #bootstrapEnvelope(signal?: AbortSignal) {
    const operation = businessWorkbenchOperations.businessWorkbenchBootstrap;
    return this.#request<BootstrapEnvelope>(operation.path, { method: operation.method, signal });
  }

  /** 即时分享的策略时间取自提交时的同源响应，重试复用同一命令。此读取不更新会话。 */
  async sharingTime(signal: AbortSignal): Promise<string> {
    const generation = this.#generation;
    const { timestamp } = await this.#bootstrapEnvelope(signal);
    this.#requireGeneration(generation);
    if (!Number.isFinite(Date.parse(timestamp))) throw new BusinessWorkbenchApiError('工作台时间无效。');
    return timestamp;
  }

  async bootstrap(): Promise<BootstrapData> {
    const generation = this.#generation;
    const envelope = await this.#bootstrapEnvelope();
    this.#requireGeneration(generation);
    this.#rememberProtection(envelope.data.csrf_token, envelope.data.csrf_header);
    return envelope.data;
  }

  async modelProfiles(signal?: AbortSignal): Promise<ModelProfileCatalog> {
    const operation = businessWorkbenchOperations.businessWorkbenchModelProfiles;
    return (await this.#request<components['schemas']['ResponseEnvelope_ModelProfileCatalog_']>(operation.path,
      { method: operation.method, signal })).data;
  }

  async collaborations(conversationId: string, before?: string, signal?: AbortSignal): Promise<CollaborationPage> {
    const op = businessWorkbenchOperations.businessWorkbenchCollaborations;
    const path = withQuery(bindOperationPath(op, { conversationId }), { [op.parameters.before.name]: before });
    return (await this.#request<components['schemas']['ResponseEnvelope_CollaborationPage_']>(
      path, { method: op.method, signal })).data;
  }

  async collaboration(conversationId: string, groupRef: string, signal?: AbortSignal): Promise<CollaborationView> {
    const op = businessWorkbenchOperations.businessWorkbenchCollaboration;
    return (await this.#request<components['schemas']['ResponseEnvelope_CollaborationView_']>(
      bindOperationPath(op, { conversationId, groupRef }), { method: op.method, signal })).data;
  }

  async planCollaboration(conversationId: string, command: PlanningRequest, signal?: AbortSignal): Promise<PlanningResult> {
    const op = businessWorkbenchOperations.businessWorkbenchPlanCollaboration;
    return (await this.#request<components['schemas']['ResponseEnvelope_PlanningResult_']>(
      bindOperationPath(op, { conversationId }), { method: op.method, signal, body: JSON.stringify(command) })).data;
  }

  async startCollaboration(conversationId: string, command: CollaborationCreate, signal?: AbortSignal): Promise<CollaborationView> {
    const op = businessWorkbenchOperations.businessWorkbenchStartCollaboration;
    return (await this.#request<components['schemas']['ResponseEnvelope_CollaborationView_']>(
      bindOperationPath(op, { conversationId }), { method: op.method, signal, body: JSON.stringify(command) })).data;
  }

  async controlCollaboration(conversationId: string, groupRef: string, command: CollaborationControl,
    signal?: AbortSignal): Promise<CollaborationView> {
    const op = businessWorkbenchOperations.businessWorkbenchControlCollaboration;
    return (await this.#request<components['schemas']['ResponseEnvelope_CollaborationView_']>(
      bindOperationPath(op, { conversationId, groupRef }), { method: op.method, signal, body: JSON.stringify(command) })).data;
  }

  async agents(signal?: AbortSignal): Promise<AgentCatalog> {
    const op = businessWorkbenchOperations.businessWorkbenchAgents;
    return (await this.#request<components['schemas']['ResponseEnvelope_AgentCatalog_']>(
      op.path, { method: op.method, signal })).data;
  }

  async createAgent(command: AgentCreate, signal?: AbortSignal): Promise<AgentEditor> {
    const op = businessWorkbenchOperations.businessWorkbenchCreateAgent;
    return (await this.#request<components['schemas']['ResponseEnvelope_AgentEditor_']>(
      op.path, { method: op.method, body: JSON.stringify(command), signal })).data;
  }

  async agentEditor(agentId: string, version?: number, signal?: AbortSignal): Promise<AgentEditor> {
    const op = businessWorkbenchOperations.businessWorkbenchAgentEditor;
    const path = withQuery(bindOperationPath(op, { agentId }), { [op.parameters.version.name]: version });
    return (await this.#request<components['schemas']['ResponseEnvelope_AgentEditor_']>(
      path, { method: op.method, signal })).data;
  }

  async changeAgent(agentId: string, command: AgentChange, signal?: AbortSignal): Promise<AgentEditor> {
    const op = businessWorkbenchOperations.businessWorkbenchChangeAgent;
    return (await this.#request<components['schemas']['ResponseEnvelope_AgentEditor_']>(
      bindOperationPath(op, { agentId }), { method: op.method, body: JSON.stringify(command), signal })).data;
  }

  async favoriteAgent(agentId: string, favorite: boolean, signal?: AbortSignal): Promise<AgentCard> {
    const op = businessWorkbenchOperations.businessWorkbenchFavoriteAgent;
    return (await this.#request<components['schemas']['ResponseEnvelope_AgentCard_']>(
      bindOperationPath(op, { agentId }), { method: op.method, body: JSON.stringify({ favorite }), signal })).data;
  }

  async conversationAgent(conversationId: string, signal?: AbortSignal): Promise<ConversationAgent> {
    const op = businessWorkbenchOperations.businessWorkbenchConversationAgent;
    return (await this.#request<components['schemas']['ResponseEnvelope_ConversationAgent_']>(
      bindOperationPath(op, { conversationId }), { method: op.method, signal })).data;
  }

  async selectAgent(conversationId: string, choice: AgentChoice | null, expectedRevision: number,
    signal?: AbortSignal): Promise<ConversationAgent> {
    const op = businessWorkbenchOperations.businessWorkbenchSelectAgent;
    return (await this.#request<components['schemas']['ResponseEnvelope_ConversationAgent_']>(
      bindOperationPath(op, { conversationId }),
      { method: op.method, body: JSON.stringify({ choice, expected_revision: expectedRevision }), signal })).data;
  }

  async plugins(signal?: AbortSignal): Promise<PluginDirectory> {
    const operation = businessWorkbenchOperations.businessWorkbenchPlugins;
    return (await this.#request<components['schemas']['ResponseEnvelope_PluginDirectory_']>(operation.path,
      { method: operation.method, signal })).data;
  }

  async mcpPreferences(signal?: AbortSignal): Promise<McpPreferences> {
    const operation = businessWorkbenchOperations.businessWorkbenchMcpPreferences;
    return (await this.#request<components['schemas']['ResponseEnvelope_McpPreferences_']>(operation.path,
      { method: operation.method, signal })).data;
  }

  async updateMcpPreference(pluginId: string, selected: boolean, signal?: AbortSignal): Promise<McpPreferences> {
    const operation = businessWorkbenchOperations.businessWorkbenchMcpPreferenceUpdate;
    return (await this.#request<components['schemas']['ResponseEnvelope_McpPreferences_']>(
      bindOperationPath(operation, { pluginId }),
      { method: operation.method, body: JSON.stringify({ selected }), signal })).data;
  }

  async mcpProfiles(signal: AbortSignal) {
    const op = businessWorkbenchOperations.businessWorkbenchMcpProfiles;
    return (await this.#request<components['schemas']['ResponseEnvelope_McpAdmissionProfiles_']>(
      op.path, { method: op.method, signal })).data.profiles;
  }

  async previewMcpImport(document: string, signal: AbortSignal): Promise<McpImportPreview> {
    const op = businessWorkbenchOperations.businessWorkbenchMcpImportPreview;
    return (await this.#request<components['schemas']['ResponseEnvelope_McpImportPreview_']>(
      op.path, { method: op.method, body: document, signal })).data;
  }

  async commitMcpImport(document: string, preview: McpImportPreview, operationId: string, signal: AbortSignal): Promise<McpImportReceipt> {
    const op = businessWorkbenchOperations.businessWorkbenchMcpImportCommit;
    const body = jsonWithDocument({ expected_revision: preview.expected_revision,
      preview_digest: preview.preview_digest, operation_id: operationId }, 'document', document);
    return (await this.#request<components['schemas']['ResponseEnvelope_McpImportReceipt_']>(op.path, { method: op.method, body, signal })).data;
  }

  async mcpImportReceipt(pluginId: string, operationId: string, signal: AbortSignal): Promise<McpImportReceipt> {
    const op = businessWorkbenchOperations.businessWorkbenchMcpImportReceipt;
    return (await this.#request<components['schemas']['ResponseEnvelope_McpImportReceipt_']>(
      bindOperationPath(op, { pluginId, operationId }), { method: op.method, signal })).data;
  }

  async mcpInstanceFile(pluginId: string, purpose: 'export' | 'recovery', signal: AbortSignal): Promise<string> {
    const op = purpose === 'export' ? businessWorkbenchOperations.businessWorkbenchMcpExport : businessWorkbenchOperations.businessWorkbenchMcpRecoveryFile;
    const generation = this.#generation;
    const response = await this.#fetch(bindOperationPath(op, { pluginId }), { method: op.method, signal });
    try { return await response.text(); } finally { this.#requireGeneration(generation); }
  }

  async mcpStatus(pluginId: string, signal: AbortSignal): Promise<McpInstanceStatus> {
    const op = businessWorkbenchOperations.businessWorkbenchMcpStatus;
    return (await this.#request<components['schemas']['ResponseEnvelope_McpInstanceStatus_']>(
      bindOperationPath(op, { pluginId }), { method: op.method, signal })).data;
  }

  async mcpTrial(pluginId: string, toolRef: string, revision: number, args: string, operationId: string, signal: AbortSignal): Promise<McpTrialReceipt> {
    const op = businessWorkbenchOperations.businessWorkbenchMcpTrial;
    const body = jsonWithDocument({ operation_id: operationId, expected_revision: revision, tool_ref: toolRef }, 'arguments', args);
    return (await this.#request<components['schemas']['ResponseEnvelope_McpTrialReceipt_']>(
      bindOperationPath(op, { pluginId }), { method: op.method, body, signal })).data;
  }

  async mcpTrialReceipt(pluginId: string, operationId: string, signal: AbortSignal): Promise<McpTrialReceipt> {
    const op = businessWorkbenchOperations.businessWorkbenchMcpTrialReceipt;
    return (await this.#request<components['schemas']['ResponseEnvelope_McpTrialReceipt_']>(
      bindOperationPath(op, { pluginId, operationId }), { method: op.method, signal })).data;
  }

  async pluginConfiguration(pluginId: string, signal?: AbortSignal): Promise<PluginConfigurationRevision> {
    const operation = businessWorkbenchOperations.businessWorkbenchPluginConfiguration;
    return (await this.#request<components['schemas']['ResponseEnvelope_PluginConfigurationRevision_']>(
      bindOperationPath(operation, { pluginId }), { method: operation.method, signal })).data;
  }

  async mcpAdmission(pluginId: string, signal?: AbortSignal): Promise<McpAdmission> {
    const operation = businessWorkbenchOperations.businessWorkbenchMcpAdmission;
    return (await this.#request<components['schemas']['ResponseEnvelope_McpAdmission_']>(
      bindOperationPath(operation, { pluginId }), { method: operation.method, signal })).data;
  }

  async validatePluginConfiguration(pluginId: string, configuration: PluginConfiguration, expectedRevision: number,
    signal?: AbortSignal): Promise<PluginConfigurationValidation> {
    const operation = businessWorkbenchOperations.businessWorkbenchPluginValidateDraft;
    return (await this.#request<components['schemas']['ResponseEnvelope_PluginConfigurationValidation_']>(
      bindOperationPath(operation, { pluginId }), { method: operation.method, signal,
        body: JSON.stringify({ configuration, expected_revision: expectedRevision }) })).data;
  }

  async probePluginConfiguration(pluginId: string, configuration: McpProbeConfiguration, expectedRevision: number,
    operationId: string, signal?: AbortSignal): Promise<PluginProbeReceipt> {
    const operation = businessWorkbenchOperations.businessWorkbenchPluginProbe;
    return (await this.#request<components['schemas']['ResponseEnvelope_PluginProbeReceipt_']>(
      bindOperationPath(operation, { pluginId }), { method: operation.method, signal,
        body: JSON.stringify({ configuration, expected_revision: expectedRevision, operation_id: operationId }) })).data;
  }

  async pluginProbeOperation(pluginId: string, operationId: string, signal?: AbortSignal): Promise<PluginProbeReceipt> {
    const operation = businessWorkbenchOperations.businessWorkbenchPluginProbeOperation;
    return (await this.#request<components['schemas']['ResponseEnvelope_PluginProbeReceipt_']>(
      bindOperationPath(operation, { pluginId, operationId }), { method: operation.method, signal })).data;
  }

  async pluginTimezones(signal?: AbortSignal): Promise<components['schemas']['TimezoneCatalog']> {
    const operation = businessWorkbenchOperations.businessWorkbenchPluginTimezones;
    return (await this.#request<components['schemas']['ResponseEnvelope_TimezoneCatalog_']>(operation.path,
      { method: operation.method, signal })).data;
  }

  async applyPluginConfiguration(pluginId: string, expectedRevision: number): Promise<PluginConfigurationRevision> {
    const operation = businessWorkbenchOperations.businessWorkbenchPluginApply;
    return (await this.#request<components['schemas']['ResponseEnvelope_PluginConfigurationRevision_']>(
      withQuery(bindOperationPath(operation, { pluginId }), {
      [operation.parameters.expectedRevision.name]: String(expectedRevision),
    }), { method: operation.method })).data;
  }

  async updatePluginConfiguration(pluginId: string, configuration: Exclude<PluginConfiguration, OcrPluginConfiguration>,
    expectedRevision: number): Promise<PluginConfigurationRevision> {
    const operation = businessWorkbenchOperations.businessWorkbenchPluginConfigurationUpdate;
    return (await this.#request<components['schemas']['ResponseEnvelope_PluginConfigurationRevision_']>(
      bindOperationPath(operation, { pluginId }), { method: operation.method,
        body: JSON.stringify({ configuration, expected_revision: expectedRevision }) })).data;
  }

  async ocrModelPolicy(signal?: AbortSignal): Promise<components['schemas']['OcrPolicyDetails']> {
    const operation = businessWorkbenchOperations.businessWorkbenchOcrModelPolicy;
    return (await this.#request<components['schemas']['ResponseEnvelope_OcrPolicyDetails_']>(
      operation.path, { method: operation.method, signal })).data;
  }

  async updateOcrModelPolicy(configuration: Pick<OcrPluginConfiguration, 'default_model' | 'models'>,
    expectedRevision: number): Promise<PluginConfigurationRevision> {
    const operation = businessWorkbenchOperations.businessWorkbenchOcrModelPolicyUpdate;
    return (await this.#request<components['schemas']['ResponseEnvelope_PluginConfigurationRevision_']>(
      operation.path, { method: operation.method, body: JSON.stringify({ expected_revision: expectedRevision,
        configuration: { kind: 'ocr_models', default_model: configuration.default_model, models: configuration.models } }) })).data;
  }

  async updateOcrActivation(enabled: boolean, expectedRevision: number): Promise<PluginConfigurationRevision> {
    const operation = businessWorkbenchOperations.businessWorkbenchOcrActivationUpdate;
    return (await this.#request<components['schemas']['ResponseEnvelope_PluginConfigurationRevision_']>(
      operation.path, { method: operation.method, body: JSON.stringify({ expected_revision: expectedRevision,
        configuration: { kind: 'ocr_activation', enabled } }) })).data;
  }

  async chatModels(signal?: AbortSignal): Promise<ChatModelDirectory> {
    const operation = businessWorkbenchOperations.businessWorkbenchChatModels;
    return (await this.#request<components['schemas']['ResponseEnvelope_ChatModelDirectory_']>(operation.path,
      { method: operation.method, signal })).data;
  }

  async checkChatModel(modelRef: string, signal?: AbortSignal) {
    const operation = businessWorkbenchOperations.businessWorkbenchCheckChatModel;
    return (await this.#request<components['schemas']['ResponseEnvelope_TextModelCheck_']>(
      bindOperationPath(operation, { modelRef }), { method: operation.method, signal })).data;
  }

  async modelRegistrationServices(signal?: AbortSignal) {
    const op = businessWorkbenchOperations.businessWorkbenchRegistrationServices;
    return (await this.#request<components['schemas']['ResponseEnvelope_ModelRegistrationServices_']>(
      op.path, { method: op.method, signal })).data;
  }

  async modelRegistrationCandidates(serviceRef: string, generation: string, signal?: AbortSignal) {
    const op = businessWorkbenchOperations.businessWorkbenchRegistrationCandidates;
    return (await this.#request<components['schemas']['ResponseEnvelope_ModelRegistrationCandidates_']>(
      withQuery(bindOperationPath(op, { serviceRef }), { generation }), { method: op.method, signal })).data;
  }

  async registerChatModel(request: components['schemas']['ModelRegistrationRequest'], signal?: AbortSignal) {
    const op = businessWorkbenchOperations.businessWorkbenchRegisterModel;
    return (await this.#request<components['schemas']['ResponseEnvelope_ModelRegistrationReceipt_']>(
      op.path, { method: op.method, body: JSON.stringify(request), signal })).data;
  }

  async modelRegistrationStatus(operationRef: string, signal?: AbortSignal) {
    const op = businessWorkbenchOperations.businessWorkbenchRegistrationStatus;
    return (await this.#request<components['schemas']['ResponseEnvelope_ModelRegistrationReceipt_']>(
      bindOperationPath(op, { operationRef }), { method: op.method, signal })).data;
  }

  async activateChatModel(modelRef: string, expected: string): Promise<ChatModelDirectory> {
    const operation = businessWorkbenchOperations.businessWorkbenchActivateChatModel;
    return (await this.#request<components['schemas']['ResponseEnvelope_ChatModelDirectory_']>(
      bindOperationPath(operation, { modelRef }), { method: operation.method,
        body: JSON.stringify({ expected_model_ref: expected }) })).data;
  }

  async modelConfiguration(modelRef: string, signal?: AbortSignal): Promise<ModelConfigurationRevision> {
    const operation = businessWorkbenchOperations.businessWorkbenchModelConfiguration;
    return (await this.#request<components['schemas']['ResponseEnvelope_ModelConfigurationRevision_']>(bindOperationPath(operation, { modelRef }),
      { method: operation.method, signal })).data;
  }

  async updateModelConfiguration(modelRef: string, configuration: ModelConfiguration, expectedRevision: number): Promise<ModelConfigurationRevision> {
    const operation = businessWorkbenchOperations.businessWorkbenchModelConfigurationUpdate;
    return (await this.#request<components['schemas']['ResponseEnvelope_ModelConfigurationRevision_']>(bindOperationPath(operation, { modelRef }),
      { method: operation.method, body: JSON.stringify({ configuration, expected_revision: expectedRevision }) })).data;
  }

  async modelConfigurationHistory(modelRef: string, before?: number, signal?: AbortSignal): Promise<ModelConfigurationRevision[]> {
    const operation = businessWorkbenchOperations.businessWorkbenchModelConfigurationHistory;
    return (await this.#request<components['schemas']['ResponseEnvelope_ModelConfigurationHistory_']>(
      withQuery(bindOperationPath(operation, { modelRef }), { [operation.parameters.before.name]: before }), { method: operation.method, signal })).data.revisions;
  }

  async restoreModelConfiguration(modelRef: string, targetRevision: number, expectedRevision: number): Promise<ModelConfigurationRevision> {
    const operation = businessWorkbenchOperations.businessWorkbenchModelConfigurationRestore;
    return (await this.#request<components['schemas']['ResponseEnvelope_ModelConfigurationRevision_']>(bindOperationPath(operation, { modelRef }),
      { method: operation.method, body: JSON.stringify({ target_revision: targetRevision, expected_revision: expectedRevision }) })).data;
  }

  async accounts(afterRef?: string, signal?: AbortSignal): Promise<AccountPage> {
    const operation = businessWorkbenchOperations.businessWorkbenchAccounts;
    return this.#json<AccountPage>(withQuery(operation.path, {
      [operation.parameters.afterRef.name]: afterRef
    }), { method: operation.method, signal });
  }

  async accountAudit(traceId?: string, signal?: AbortSignal): Promise<AccountAuditEntry[]> {
    const operation = businessWorkbenchOperations.businessWorkbenchAccountAudit;
    return this.#json<AccountAuditEntry[]>(withQuery(operation.path, {
      [operation.parameters.traceId.name]: traceId
    }), { method: operation.method, signal });
  }

  async sharingDirectory(kind: 'user' | 'department', afterRef?: string, signal?: AbortSignal,
    organizationRef?: string): Promise<SharingTargetPage> {
    const operation = businessWorkbenchOperations.businessWorkbenchSharingDirectory;
    return this.#json<SharingTargetPage>(withQuery(operation.path, {
      [operation.parameters.kind.name]: kind, [operation.parameters.afterRef.name]: afterRef,
      [operation.parameters.organizationContextRef.name]: organizationRef
    }), { method: operation.method, signal });
  }

  async createAccount(body: AccountCreate): Promise<AccountView> {
    const operation = businessWorkbenchOperations.businessWorkbenchAccountCreate;
    return this.#json<AccountView>(operation.path, { method: operation.method, body: JSON.stringify(body) });
  }

  async updateAccount(accountRef: string, body: AccountIdentityUpdate): Promise<AccountView> {
    const operation = businessWorkbenchOperations.businessWorkbenchAccountUpdate;
    return this.#json<AccountView>(bindPath(operation.path, operation.parameters.accountRef.name, accountRef),
      { method: operation.method, body: JSON.stringify(body) });
  }

  async resetAccountPassword(accountRef: string, password: string): Promise<void> {
    const operation = businessWorkbenchOperations.businessWorkbenchAccountResetPassword;
    await this.#fetch(bindPath(operation.path, operation.parameters.accountRef.name, accountRef),
      { method: operation.method, body: JSON.stringify({ password }) });
  }

  async listConversations(beforeConversationId?: string, signal?: AbortSignal, limit?: number): Promise<ConversationList> {
    const operation = businessWorkbenchOperations.businessWorkbenchListConversations;
    const path = withQuery(operation.path, {
      [operation.parameters.limit.name]: limit ?? operation.parameters.limit.default,
      [operation.parameters.beforeConversationId.name]: beforeConversationId
    });
    return (await this.#request<ConversationListEnvelope>(path, { method: operation.method, signal })).data;
  }

  async createConversation(body: components['schemas']['ConversationCreateRequest'] = {}): Promise<components['schemas']['ConversationCreateData']> {
    const operation = businessWorkbenchOperations.businessWorkbenchCreateConversation;
    return (await this.#request<ConversationCreateEnvelope>(operation.path,
      { method: operation.method, body: JSON.stringify(body) })).data;
  }

  async readConversation(conversationId: string, beforeMessageId?: string, pendingIdempotencyKey?: string,
    signal?: AbortSignal, messageLimit?: number): Promise<ConversationDetail> {
    const operation = businessWorkbenchOperations.businessWorkbenchReadConversation;
    const path = withQuery(bindPath(operation.path, operation.parameters.conversationId.name, conversationId), {
      [operation.parameters.messageLimit.name]: messageLimit ?? operation.parameters.messageLimit.default,
      [operation.parameters.beforeMessageId.name]: beforeMessageId,
      [operation.parameters.pendingIdempotencyKeyRef.name]: pendingIdempotencyKey
    });
    return (await this.#request<ConversationDetailEnvelope>(path, { method: operation.method, signal })).data;
  }

  async deleteConversation(conversationId: string): Promise<components['schemas']['ConversationDeleteData']> {
    const operation = businessWorkbenchOperations.businessWorkbenchDeleteConversation;
    const path = bindPath(operation.path, operation.parameters.conversationId.name, conversationId);
    return (await this.#request<ConversationDeleteEnvelope>(path, { method: operation.method })).data;
  }

  attachmentDownloadPath(conversationId: string, ref: string): string {
    const op = businessWorkbenchOperations.businessWorkbenchDownloadAttachment;
    return bindPath(bindPath(op.path, op.parameters.conversationId.name, conversationId), op.parameters.attachmentRef.name, ref);
  }

  async attachmentMetadata(conversationId: string, attachmentRef: string, signal?: AbortSignal): Promise<components['schemas']['AttachmentData']> {
    const operation = businessWorkbenchOperations.businessWorkbenchReadAttachment;
    return (await this.#request<components['schemas']['AttachmentEnvelope']>(bindOperationPath(operation,
      { conversationId, attachmentRef }), { method: operation.method, signal })).data;
  }

  async attachmentFile(conversationId: string, attachmentRef: string,
    metadata: Pick<components['schemas']['AttachmentData'], 'filename' | 'media_type'>, signal: AbortSignal): Promise<File> {
    const generation = this.#generation;
    const response = await this.#fetch(this.attachmentDownloadPath(conversationId, attachmentRef), {
      method: 'GET', signal, headers: { Accept: 'application/octet-stream' }
    });
    const blob = await response.blob();
    this.#requireGeneration(generation);
    return new File([blob], metadata.filename, { type: metadata.media_type });
  }

  async uploadAttachment(conversationId: string, file: File, requestKey: string, signal?: AbortSignal): Promise<string> {
    const generation = this.#generation;
    const prepared = prepareAttachmentFile(file);
    await validateAttachmentHeader(prepared);
    this.#requireGeneration(generation);
    signal?.throwIfAborted();
    const register = businessWorkbenchOperations.businessWorkbenchRegisterAttachment;
    const path = bindPath(register.path, register.parameters.conversationId.name, conversationId);
    type Envelope = components['schemas']['AttachmentEnvelope'];
    const { data } = await this.#request<Envelope>(path, { method: register.method, signal,
      body: JSON.stringify({ filename: prepared.name, media_type: prepared.type, size_bytes: prepared.size, request_key: requestKey }) });
    if (data.state === 'pending') {
      const upload = businessWorkbenchOperations.businessWorkbenchUploadAttachment;
      const url = bindPath(bindPath(upload.path, upload.parameters.conversationId.name, conversationId),
        upload.parameters.attachmentRef.name, data.attachment_ref);
      await this.#request<Envelope>(url, { method: upload.method, headers: { 'Content-Type': 'application/octet-stream' },
        body: prepared, signal });
    }
    return data.attachment_ref;
  }

  async sendMessage(conversationId: string, messageText: string | undefined, idempotencyKey: string,
    knowledge: MessageKnowledge | undefined = { mode: 'auto' },
    interaction: MessageInteraction = { kind: 'new_task' }, signal?: AbortSignal,
    modelProfile?: ModelProfileSelection, mcp?: MessageMcp, attachmentRefs?: string[],
    agent?: AgentSubmission, web?: MessageWeb): Promise<components['schemas']['ConversationMessageData']> {
    if (web && (interaction.kind !== 'new_task' || mcp || agent?.parallel)) {
      throw new Error('网页检索只适用于不使用 MCP 的前台新任务。');
    }
    return this.#postMessage(conversationId, { message_text: interaction.kind === 'answer_task' ? undefined : messageText || undefined,
      ...(interaction.kind === 'new_task' ? agent : {}),
      ...(attachmentRefs?.length ? { attachment_refs: attachmentRefs } : {}),
      idempotency_key_ref: idempotencyKey, knowledge: interaction.kind === 'new_task' ? knowledge : undefined,
      interaction, model_profile: interaction.kind === 'new_task' ? modelProfile : undefined,
      mcp: interaction.kind === 'new_task' ? mcp : undefined, web }, signal);
  }

  async sendUploadQuestion(conversationId: string, text: string, key: string, selection: UploadQuestionSelection,
    signal: AbortSignal, options?: UploadQuestionOptions): Promise<components['schemas']['ConversationMessageData']> {
    return this.#postMessage(conversationId, { ...options, message_text: text, idempotency_key_ref: key, upload_question: selection }, signal);
  }

  async #postMessage(conversationId: string, body: components['schemas']['WorkbenchMessageCreate'], signal?: AbortSignal) {
    const operation = businessWorkbenchOperations.businessWorkbenchSendMessage;
    const path = bindPath(operation.path, operation.parameters.conversationId.name, conversationId);
    return (await this.#request<ConversationMessageEnvelope>(path, {
      method: operation.method,
      body: JSON.stringify(body), signal
    })).data;
  }

  async citations(conversationId: string, messageId: string): Promise<ConversationCitations> {
    const operation = businessWorkbenchOperations.businessWorkbenchReadCitations;
    const path = bindPath(bindPath(operation.path, operation.parameters.conversationId.name, conversationId),
      operation.parameters.messageId.name, messageId);
    return (await this.#request<ConversationCitationsEnvelope>(path, { method: operation.method })).data;
  }

  async toolResult(conversationId: string, resultRef: string, dataPath: (string | number)[],
    start = 0, signal?: AbortSignal, limit = 50): Promise<ToolResultPage> {
    const operation = businessWorkbenchOperations.businessWorkbenchReadToolResult;
    const path = bindPath(bindPath(operation.path, operation.parameters.conversationId.name, conversationId),
      operation.parameters.resultRef.name, resultRef);
    return (await this.#request<ToolResultEnvelope>(path, { method: operation.method, signal,
      body: JSON.stringify({ data_path: dataPath, start, limit }) })).data;
  }

  async tasks(signal?: AbortSignal, conversationId?: string, beforeTaskRef?: string,
    activeOnly = false): Promise<TaskList> {
    const operation = businessWorkbenchOperations.businessWorkbenchListTasks;
    const path = withQuery(operation.path, {
      [operation.parameters.conversationId.name]: conversationId,
      [operation.parameters.beforeTaskRef.name]: beforeTaskRef,
      [operation.parameters.activeOnly.name]: activeOnly ? 'true' : undefined
    });
    return (await this.#request<TaskListEnvelope>(path, { method: operation.method, signal })).data;
  }

  async taskWeb(taskRef: string, signal?: AbortSignal): Promise<TaskWeb> {
    const operation = businessWorkbenchOperations.businessWorkbenchTaskWeb;
    return (await this.#request<TaskWebEnvelope>(bindOperationPath(operation, { taskRef }), {
      method: operation.method, signal })).data;
  }

  async decideTaskWeb(taskRef: string, body: TaskWebDecision, signal?: AbortSignal): Promise<TaskWeb> {
    const operation = businessWorkbenchOperations.businessWorkbenchTaskWebDecision;
    return (await this.#request<TaskWebEnvelope>(bindOperationPath(operation, { taskRef }), {
      method: operation.method, body: JSON.stringify(body), signal })).data;
  }

  async stopTaskWeb(taskRef: string, body: TaskWebStop, signal?: AbortSignal): Promise<TaskWeb> {
    const operation = businessWorkbenchOperations.businessWorkbenchTaskWebStop;
    return (await this.#request<TaskWebEnvelope>(bindOperationPath(operation, { taskRef }), {
      method: operation.method, body: JSON.stringify(body), signal })).data;
  }

  async taskProgress(taskRef: string, signal?: AbortSignal, includeEvents = false): Promise<TaskProgress> {
    const operation = businessWorkbenchOperations.businessWorkbenchReadTaskProgress;
    const path = withQuery(bindPath(operation.path, operation.parameters.taskRef.name, taskRef), {
      [operation.parameters.includeEvents.name]: String(includeEvents)
    });
    return (await this.#request<TaskProgressEnvelope>(path, { method: operation.method, signal })).data;
  }

  async taskRerunMaterials(conversationId: string, taskRef: string, signal?: AbortSignal): Promise<TaskRerunMaterials> {
    const operation = businessWorkbenchOperations.businessWorkbenchReadTaskRerunMaterials;
    const path = bindOperationPath(operation, { conversationId, taskRef });
    type Envelope = components['schemas']['ResponseEnvelope_TaskRerunMaterialsData_'];
    return (await this.#request<Envelope>(path, { method: operation.method, signal })).data;
  }

  async messageFeedback(conversationId: string, messageId: string, signal?: AbortSignal): Promise<FeedbackReference> {
    const operation = businessWorkbenchOperations.businessWorkbenchMessageFeedbackReference;
    const path = bindPath(bindPath(operation.path, operation.parameters.conversationId.name, conversationId),
      operation.parameters.messageId.name, messageId);
    return (await this.#request<FeedbackReferenceEnvelope>(path, { method: operation.method, signal })).data;
  }

  async taskFeedback(taskRef: string, viewedRound?: number, messageId?: string, signal?: AbortSignal): Promise<FeedbackReference> {
    const operation = businessWorkbenchOperations.businessWorkbenchTaskFeedbackReference;
    const path = withQuery(bindPath(operation.path, operation.parameters.taskRef.name, taskRef), {
      [operation.parameters.viewedRound.name]: viewedRound === undefined ? undefined : String(viewedRound),
      [operation.parameters.messageId.name]: messageId
    });
    return (await this.#request<FeedbackReferenceEnvelope>(path, { method: operation.method, signal })).data;
  }

  async taskHistory(taskRef: string, beforeRound?: number, signal?: AbortSignal): Promise<TaskHistory> {
    const operation = businessWorkbenchOperations.businessWorkbenchReadTaskHistory;
    const path = withQuery(bindPath(operation.path, operation.parameters.taskRef.name, taskRef), {
      [operation.parameters.beforeRound.name]: beforeRound === undefined ? undefined : String(beforeRound)
    });
    return (await this.#request<TaskHistoryEnvelope>(path, { method: operation.method, signal })).data;
  }

  async taskHistoryEvents(taskRef: string, roundNumber: number, beforeSequence?: number,
    signal?: AbortSignal, afterSequence?: number): Promise<TaskHistoryEvents> {
    const operation = businessWorkbenchOperations.businessWorkbenchReadTaskRoundEvents;
    const path = withQuery(bindPath(bindPath(operation.path, operation.parameters.taskRef.name, taskRef),
      operation.parameters.roundNumber.name, String(roundNumber)), {
      [operation.parameters.beforeSequence.name]: beforeSequence === undefined ? undefined : String(beforeSequence),
      [operation.parameters.afterSequence.name]: afterSequence === undefined ? undefined : String(afterSequence)
    });
    return (await this.#request<TaskHistoryEventsEnvelope>(path, { method: operation.method, signal })).data;
  }

  async taskOutputFile(taskRef: string, roundNumber: number, outputRef: string, format: string,
    signal?: AbortSignal): Promise<File> {
    const operation = businessWorkbenchOperations.businessWorkbenchDownloadTaskOutput;
    const path = bindOperationPath(operation, { taskRef, roundNumber: String(roundNumber), outputRef });
    const generation = this.#generation;
    const response = await this.#fetch(withQuery(path, { [operation.parameters.format.name]: format }),
      { method: operation.method, signal, headers: { Accept: '*/*' } });
    const disposition = response.headers.get('Content-Disposition');
    const encoded = disposition?.match(/(?:^|;)\s*filename\*=UTF-8''([^;]+)/i)?.[1];
    if (!encoded) throw new BusinessWorkbenchApiError('服务器未返回文件名。');
    const blob = await response.blob();
    this.#requireGeneration(generation);
    return new File([blob], decodeURIComponent(encoded), { type: blob.type });
  }

  async taskRound(taskRef: string, roundNumber: number, signal?: AbortSignal): Promise<TaskRound> {
    const operation = businessWorkbenchOperations.businessWorkbenchReadTaskRound;
    const path = bindPath(bindPath(operation.path, operation.parameters.taskRef.name, taskRef),
      operation.parameters.roundNumber.name, String(roundNumber));
    return (await this.#request<TaskRoundEnvelope>(path, { method: operation.method, signal })).data;
  }

  async controlTask(taskRef: string, action: 'cancel', body: TaskControl, signal?: AbortSignal): Promise<TaskSummary>;
  async controlTask(taskRef: string, action: 'continue', body: TaskContinue, signal?: AbortSignal): Promise<TaskContinuation>;
  async controlTask(taskRef: string, action: 'cancel' | 'continue', body: TaskControl | TaskContinue,
    signal?: AbortSignal): Promise<TaskSummary | TaskContinuation> {
    const operation = action === 'cancel' ? businessWorkbenchOperations.businessWorkbenchCancelTask
      : businessWorkbenchOperations.businessWorkbenchContinueTask;
    const path = bindPath(operation.path, operation.parameters.taskRef.name, taskRef);
    return (await this.#request<TaskEnvelope | components['schemas']['ResponseEnvelope_TaskContinuationData_']>(path,
      { method: operation.method, body: JSON.stringify(body), signal })).data;
  }

  async taskAnswerStream(taskRef: string, roundNumber: number, cursor: string | undefined,
    receive: (event: TaskAnswerEvent) => void, signal: AbortSignal): Promise<void> {
    const operation = businessWorkbenchOperations.businessWorkbenchReadTaskAnswerStream;
    const path = bindPath(bindPath(operation.path, operation.parameters.taskRef.name, taskRef),
      operation.parameters.roundNumber.name, String(roundNumber));
    const generation = this.#generation;
    const headers = new Headers({ Accept: 'text/event-stream' });
    if (cursor) headers.set('Last-Event-ID', cursor);
    const response = await this.#fetch(path, { method: operation.method, headers, signal });
    if (!response.body) throw invalidAnswerStream();
    const reader = response.body.getReader(), decoder = new TextDecoder('utf-8', { fatal: true });
    let pending = '', trailingNewline = '', skipLf = false;
    try {
      // 响应类型校验失败也经 finally 取消正文流并释放 reader。
      if (response.headers.get('Content-Type')?.split(';', 1)[0].trim().toLowerCase() !== 'text/event-stream') {
        throw invalidAnswerStream();
      }
      while (true) {
        const chunk = await reader.read();
        this.#requireGeneration(generation);
        if (signal.aborted) throw new DOMException('读取已取消。', 'AbortError');
        if (chunk.done) break;
        // TextDecoder 的 TypeError 表示内容格式损坏；转换为协议错误，与读取时的网络 TypeError 区分。
        let decoded: string;
        try { decoded = decoder.decode(chunk.value, { stream: true }); }
        catch { throw invalidAnswerStream(); }
        if (!decoded) continue;
        if (skipLf && decoded.startsWith('\n')) decoded = decoded.slice(1);
        skipLf = decoded.endsWith('\r');
        // 只有片尾换行可能与下一片组成空行，已累积的正文无需重新扫描。
        const text = trailingNewline + decoded.replace(/\r\n?/g, '\n');
        let start = 0, end: number;
        while ((end = text.indexOf('\n\n', start)) >= 0) {
          const frame = pending + text.slice(start, end);
          pending = '';
          start = end + 2;
          if (frame.length > MAX_ANSWER_STREAM_FRAME_CHARACTERS) throw invalidAnswerStream();
          const event = parseAnswerFrame(frame);
          if (event) {
            if (event.task_ref !== taskRef || event.round_number !== roundNumber) throw invalidAnswerStream();
            receive(event);
            // 消费回调可同步退出或换会话；继续解析同批帧或等待网络前先结束旧读取。
            this.#requireGeneration(generation);
            if (signal.aborted) throw new DOMException('读取已取消。', 'AbortError');
          }
        }
        const tail = text.slice(start);
        trailingNewline = tail.endsWith('\n') ? '\n' : '';
        pending += trailingNewline ? tail.slice(0, -1) : tail;
        if (pending.length > MAX_ANSWER_STREAM_FRAME_CHARACTERS) throw invalidAnswerStream();
      }
      // 断线留下的未完成帧没有推进游标；下一连接从最后完整事件续读。
    } catch (reason) {
      this.#requireGeneration(generation); throw reason;
    } finally {
      await reader.cancel().catch(() => {}); reader.releaseLock();
    }
  }

  async catalog<View extends CatalogView>(view: View, query: operations['businessWorkbenchKnowledgeCatalog']['parameters']['query'] = {},
    signal?: AbortSignal, onPreviewObserved?: (timestamp: string) => void): Promise<CatalogPage<View>> {
    const operation = businessWorkbenchOperations.businessWorkbenchKnowledgeCatalog;
    const path = bindPath(operation.path, operation.parameters.view.name, view);
    const generation = this.#generation;
    const response = await this.#fetch(withQuery(path, query as Record<string, string | number | undefined>),
      { method: operation.method, signal });
    const page = await this.#readJson<CatalogPage<View>>(response, generation);
    if (page.view !== view) throw new BusinessWorkbenchApiError('目录类型与请求不一致，请刷新。', 'CATALOG_VIEW_CONFLICT');
    const observed = response.headers.get('X-Workbench-Preview-Observed-At');
    if (view === 'analysis' && observed) onPreviewObserved?.(observed);
    return page;
  }

  async activeSources(spaceRef: string, sourceRefs: string[] = [], signal?: AbortSignal): Promise<ActiveSourcesView> {
    const operation = businessWorkbenchOperations.businessWorkbenchKnowledgeActiveSources;
    const path = bindPath(operation.path, operation.parameters.spaceRef.name, spaceRef);
    const query = new URLSearchParams();
    for (const ref of sourceRefs) query.append(operation.parameters.sourceRefs.name, ref);
    return this.#json(query.size ? `${path}?${query}` : path,
      { method: operation.method, signal });
  }

  async knowledgeOperation(operationRef: string, signal?: AbortSignal): Promise<KnowledgeOperation> {
    const operation = businessWorkbenchOperations.businessWorkbenchKnowledgeOperation;
    return this.#json(bindPath(operation.path, operation.parameters.operationRef.name, operationRef), { method: operation.method, signal });
  }

  async processing(spaceRef: string, bucket: 'active' | 'attention' | 'history',
    options: { after_ref?: string; source_ref?: string; command_type?: string } = {}, signal?: AbortSignal): Promise<ProcessingPage> {
    const operation = businessWorkbenchOperations.businessWorkbenchFileProcessing;
    return this.#json(withQuery(bindOperationPath(operation, { spaceRef }), { bucket, ...options }), { method: operation.method, signal });
  }

  async processingStages(operationRef: string, after?: string, signal?: AbortSignal): Promise<ProcessingStages> {
    const operation = businessWorkbenchOperations.businessWorkbenchProcessingStages;
    return this.#json(withQuery(bindOperationPath(operation, { operationRef }), { after_ref: after }), { method: operation.method, signal });
  }

  async knowledgeOperationDiagnostics(operationRef: string, signal?: AbortSignal): Promise<components['schemas']['OperationExecution'][]> {
    const operation = businessWorkbenchOperations.businessWorkbenchKnowledgeOperationDiagnostics;
    return this.#json(bindOperationPath(operation, { operationRef }), { method: operation.method, signal });
  }

  async publication(spaceRef: string, publicationRef?: string, signal?: AbortSignal): Promise<Publication | null> {
    const operation = publicationRef ? businessWorkbenchOperations.businessWorkbenchPublication
      : businessWorkbenchOperations.businessWorkbenchActivePublication;
    return this.#json(bindOperationPath(operation, publicationRef ? { spaceRef, publicationRef } : { spaceRef }),
      { method: operation.method, signal });
  }

  async publicationPreflight(spaceRef: string, signal?: AbortSignal): Promise<PublicationPreflight> {
    const operation = businessWorkbenchOperations.businessWorkbenchPublicationPreflight;
    return this.#json(bindOperationPath(operation, { spaceRef }), { method: operation.method, signal });
  }

  async publicationSources(spaceRef: string, after?: string, signal?: AbortSignal): Promise<PublicationSourcePage> {
    const operation = businessWorkbenchOperations.businessWorkbenchPublicationSources;
    return this.#json(withQuery(bindOperationPath(operation, { spaceRef }), { [operation.parameters.afterRef.name]: after }),
      { method: operation.method, signal });
  }

  async publicationDraft(spaceRef: string, signal?: AbortSignal): Promise<PublicationDraft> {
    const operation = businessWorkbenchOperations.businessWorkbenchPublicationDraft;
    return this.#json(bindOperationPath(operation, { spaceRef }), { method: operation.method, signal });
  }

  async publicationDraftException(spaceRef: string, sourceVersionRef: string,
    signal?: AbortSignal): Promise<SourceUseTerms | null> {
    const operation = businessWorkbenchOperations.businessWorkbenchPublicationDraftException;
    return this.#json(bindOperationPath(operation, { spaceRef, sourceVersionRef }), { method: operation.method, signal });
  }

  async savePublicationDraftException(spaceRef: string, sourceVersionRef: string,
    body: components['schemas']['PublicationExceptionRequest']): Promise<PublicationDraft> {
    const operation = businessWorkbenchOperations.businessWorkbenchSavePublicationDraftException;
    return this.#json(bindOperationPath(operation, { spaceRef, sourceVersionRef }),
      { method: operation.method, body: JSON.stringify(body) });
  }

  async savePublicationDraft(spaceRef: string, body: PublicationDraftInput): Promise<PublicationDraft> {
    const operation = businessWorkbenchOperations.businessWorkbenchSavePublicationDraft;
    return this.#json(bindOperationPath(operation, { spaceRef }), { method: operation.method, body: JSON.stringify(body) });
  }

  async publicationPolicy(spaceRef: string, signal?: AbortSignal): Promise<PublicationPolicy> {
    const operation = businessWorkbenchOperations.businessWorkbenchPublicationPolicy;
    return this.#json(bindOperationPath(operation, { spaceRef }), { method: operation.method, signal });
  }

  async savePublicationPolicy(spaceRef: string, body: components['schemas']['PublicationPolicyRequest']): Promise<PublicationPolicy> {
    const operation = businessWorkbenchOperations.businessWorkbenchSavePublicationPolicy;
    return this.#json(bindOperationPath(operation, { spaceRef }), { method: operation.method, body: JSON.stringify(body) });
  }

  async startPublication(spaceRef: string, body: PublicationStartInput): Promise<Publication> {
    const operation = businessWorkbenchOperations.businessWorkbenchStartPublication;
    return this.#json(bindOperationPath(operation, { spaceRef }), { method: operation.method, body: JSON.stringify(body) });
  }

  async publicationAction(spaceRef: string, publicationRef: string, body: PublicationActionInput): Promise<Publication> {
    const operation = businessWorkbenchOperations.businessWorkbenchPublicationAction;
    return this.#json(bindOperationPath(operation, { spaceRef, publicationRef }), { method: operation.method, body: JSON.stringify(body) });
  }

  async knowledgeOperationTasks(operationRef: string, after?: string, signal?: AbortSignal): Promise<OperationTaskPage> {
    const operation = businessWorkbenchOperations.businessWorkbenchKnowledgeOperationTasks;
    const path = bindPath(operation.path, operation.parameters.operationRef.name, operationRef);
    return this.#json<OperationTaskPage>(withQuery(path, { [operation.parameters.afterRef.name]: after }), { method: operation.method, signal });
  }

  async prepareKnowledgeBuild(spaceRef: string, sourceRef: string | null, afterRef?: string): Promise<BuildPreparation> {
    const operation = businessWorkbenchOperations.businessWorkbenchKnowledgeBuildPreparation;
    const path = bindPath(operation.path, operation.parameters.spaceRef.name, spaceRef);
    return this.#json(withQuery(path, { [operation.parameters.buildScope.name]: sourceRef === null ? 'space' : 'document',
      [operation.parameters.sourceRef.name]: sourceRef ?? undefined,
      [operation.parameters.afterRef.name]: afterRef }), { method: operation.method });
  }

  async evaluationDefinitions(spaceRef: string, sourceRef: string | null, afterRef?: string): Promise<EvaluationDefinitionPage> {
    const operation = businessWorkbenchOperations.businessWorkbenchKnowledgeEvaluationDefinitions;
    const path = bindPath(operation.path, operation.parameters.spaceRef.name, spaceRef);
    return this.#json(withQuery(path, { [operation.parameters.sourceRef.name]: sourceRef ?? undefined,
      [operation.parameters.afterRef.name]: afterRef }), { method: operation.method });
  }

  async evaluationDefinition(spaceRef: string, datasetRef: string, definitionDigest?: string,
    afterRef?: string): Promise<EvaluationDefinitionState> {
    const operation = businessWorkbenchOperations.businessWorkbenchEvaluationDefinition;
    return this.#json(withQuery(bindOperationPath(operation, { spaceRef, datasetRef }), {
      [operation.parameters.definitionDigest.name]: definitionDigest, [operation.parameters.afterRef.name]: afterRef
    }), { method: operation.method });
  }

  async createInternalDevelopmentDraft(spaceRef: string,
    body: InternalDevelopmentDraftRequest): Promise<EvaluationDefinitionState> {
    const operation = businessWorkbenchOperations.businessWorkbenchCreateInternalDevelopmentDraft;
    return this.#json(bindOperationPath(operation, { spaceRef }),
      { method: operation.method, body: JSON.stringify(body) });
  }

  async addDevelopmentRefusalSample(spaceRef: string, datasetRef: string,
    body: DevelopmentRefusalSampleRequest): Promise<EvaluationDefinitionState> {
    const operation = businessWorkbenchOperations.businessWorkbenchAddDevelopmentRefusalSample;
    return this.#json(bindOperationPath(operation, { spaceRef, datasetRef }),
      { method: operation.method, body: JSON.stringify(body) });
  }

  async excludeEvaluationSamples(spaceRef: string, datasetRef: string,
    body: EvaluationSampleExclusionRequest): Promise<EvaluationDefinitionState> {
    const operation = businessWorkbenchOperations.businessWorkbenchExcludeEvaluationSamples;
    return this.#json(bindOperationPath(operation, { spaceRef, datasetRef }),
      { method: operation.method, body: JSON.stringify(body) });
  }

  async evaluationPreparation(spaceRef: string, operationRef: string): Promise<EvaluationPreparationView> {
    const operation = businessWorkbenchOperations.businessWorkbenchEvaluationPreparation;
    return this.#json(bindOperationPath(operation, { spaceRef, operationRef }), { method: operation.method });
  }

  async evaluationSample(spaceRef: string, datasetRef: string, sampleRef: string,
    definitionDigest: string, signal?: AbortSignal): Promise<EvaluationSampleDetail> {
    const operation = businessWorkbenchOperations.businessWorkbenchEvaluationSample;
    return this.#json(withQuery(bindOperationPath(operation, { spaceRef, datasetRef, sampleRef }), {
      [operation.parameters.definitionDigest.name]: definitionDigest
    }), { method: operation.method, signal });
  }

  async editEvaluationSample(spaceRef: string, datasetRef: string, sampleRef: string,
    body: EvaluationSampleEditRequest): Promise<EvaluationDefinitionState> {
    const operation = businessWorkbenchOperations.businessWorkbenchEvaluationSampleEdit;
    return this.#json(bindOperationPath(operation, { spaceRef, datasetRef, sampleRef }),
      { method: operation.method, body: JSON.stringify(body) });
  }

  async evaluationSampleEvidence(spaceRef: string, datasetRef: string, sampleRef: string,
    evidenceAtomRef: string, definitionDigest: string, signal?: AbortSignal): Promise<EvaluationSampleEvidence> {
    const operation = businessWorkbenchOperations.businessWorkbenchEvaluationSampleEvidence;
    return this.#json(withQuery(bindOperationPath(operation, { spaceRef, datasetRef, sampleRef, evidenceAtomRef }), {
      [operation.parameters.definitionDigest.name]: definitionDigest
    }), { method: operation.method, signal });
  }

  async evaluationSampleAccess(spaceRef: string, datasetRef: string, sampleRef: string,
    definitionDigest: string, signal?: AbortSignal): Promise<ContentAccess> {
    const operation = businessWorkbenchOperations.businessWorkbenchEvaluationSampleAccess;
    return this.#json(withQuery(bindOperationPath(operation, { spaceRef, datasetRef, sampleRef }), {
      [operation.parameters.definitionDigest.name]: definitionDigest
    }), { method: operation.method, signal });
  }

  async confirmEvaluationDefinition(spaceRef: string, datasetRef: string,
    definitionDigest: string): Promise<EvaluationDefinitionState> {
    const operation = businessWorkbenchOperations.businessWorkbenchEvaluationDefinitionConfirm;
    return this.#json(bindOperationPath(operation, { spaceRef, datasetRef }),
      { method: operation.method, body: JSON.stringify({ definition_digest: definitionDigest }) });
  }

  async evaluationAxes(spaceRef: string, runRef: string, after?: EvaluationAxisCursor): Promise<EvaluationAxisPage> {
    const operation = businessWorkbenchOperations.businessWorkbenchEvaluationAxes;
    return this.#json(withQuery(bindOperationPath(operation, { spaceRef, runRef }), {
      [operation.parameters.afterSampleRef.name]: after?.sample_ref,
      [operation.parameters.afterAxisCode.name]: after?.axis_code
    }), { method: operation.method });
  }

  async evaluationAxis(spaceRef: string, runRef: string, sampleRef: string, axisCode: string, signal?: AbortSignal): Promise<EvaluationAxisDetail> {
    const operation = businessWorkbenchOperations.businessWorkbenchEvaluationAxis;
    return this.#json(bindOperationPath(operation, { spaceRef, runRef, sampleRef, axisCode }), { method: operation.method, signal });
  }

  async evaluationAxisAccess(spaceRef: string, runRef: string, sampleRef: string, axisCode: string, signal?: AbortSignal): Promise<ContentAccess> {
    const operation = businessWorkbenchOperations.businessWorkbenchEvaluationAxisAccess;
    return this.#json(bindOperationPath(operation, { spaceRef, runRef, sampleRef, axisCode }), { method: operation.method, signal });
  }

  async reviewEvaluation(spaceRef: string, runRef: string, sampleRef: string, axisCode: string,
    body: EvaluationReviewRequest): Promise<EvaluationReviewSaved> {
    const operation = businessWorkbenchOperations.businessWorkbenchEvaluationReview;
    return this.#json(bindOperationPath(operation, { spaceRef, runRef, sampleRef, axisCode }),
      { method: operation.method, body: JSON.stringify(body) });
  }

  async finalizeEvaluation(spaceRef: string, runRef: string): Promise<EvaluationFinalization> {
    const operation = businessWorkbenchOperations.businessWorkbenchEvaluationFinalize;
    return this.#json(bindOperationPath(operation, { spaceRef, runRef }), { method: operation.method });
  }

  async sourcePreview(spaceRef: string, sourceVersionRef: string, afterRef?: string, locateNode?: number, signal?: AbortSignal): Promise<SourcePreviewPage> {
    const operation = businessWorkbenchOperations.businessWorkbenchSourcePreview;
    const path = bindPath(bindPath(operation.path, operation.parameters.spaceRef.name, spaceRef),
      operation.parameters.sourceVersionRef.name, sourceVersionRef);
    return this.#json(withQuery(path, { [operation.parameters.afterRef.name]: afterRef,
      [operation.parameters.locateNode.name]: locateNode }), { method: operation.method, signal });
  }

  async sourcePreviewAccess(spaceRef: string, sourceVersionRef: string, afterRef?: string, locateNode?: number, signal?: AbortSignal): Promise<ContentAccess> {
    const operation = businessWorkbenchOperations.businessWorkbenchSourcePreviewAccess;
    return this.#json(withQuery(bindOperationPath(operation, { spaceRef, sourceVersionRef }), {
      [operation.parameters.afterRef.name]: afterRef, [operation.parameters.locateNode.name]: locateNode
    }), { method: operation.method, signal });
  }

  async conversationTrash(before?: string, signal?: AbortSignal): Promise<ConversationTrashPage> {
    const operation = businessWorkbenchOperations.businessWorkbenchConversationTrash;
    const envelope = await this.#request<ConversationTrashEnvelope>(withQuery(operation.path, {
      [operation.parameters.beforeConversationId.name]: before
    }), { method: operation.method, signal });
    return envelope.data;
  }

  async restoreConversation(conversationId: string): Promise<void> {
    const operation = businessWorkbenchOperations.businessWorkbenchRestoreConversation;
    await this.#request<ConversationRecycleEnvelope>(bindOperationPath(operation, { conversationId }), { method: operation.method });
  }

  async purgeConversation(conversationId: string): Promise<void> {
    const operation = businessWorkbenchOperations.businessWorkbenchPurgeConversation;
    await this.#request<ConversationRecycleEnvelope>(bindOperationPath(operation, { conversationId }), { method: operation.method });
  }

  async sourceFiles(spaceRef: string, sourceVersionRef: string, signal?: AbortSignal): Promise<SourceFilesPage> {
    const operation = businessWorkbenchOperations.businessWorkbenchSourceFiles;
    return this.#json(bindOperationPath(operation, { spaceRef, sourceVersionRef }), { method: operation.method, signal });
  }

  async sourceFilesAccess(spaceRef: string, sourceVersionRef: string, signal?: AbortSignal): Promise<ContentAccess> {
    const operation = businessWorkbenchOperations.businessWorkbenchSourceFilesAccess;
    return this.#json(bindOperationPath(operation, { spaceRef, sourceVersionRef }), { method: operation.method, signal });
  }

  sourceOriginalUrl(spaceRef: string, sourceVersionRef: string, sourceObjectRef: string): string {
    const operation = businessWorkbenchOperations.businessWorkbenchSourceOriginal;
    return withQuery(bindOperationPath(operation, { spaceRef, sourceVersionRef, sourceObjectRef }),
      { [operation.parameters.disposition.name]: 'attachment' });
  }

  async sourceOriginal(spaceRef: string, sourceVersionRef: string, sourceObjectRef: string, signal: AbortSignal): Promise<Blob> {
    const generation = this.#generation;
    const response = await this.#fetch(this.sourceOriginalUrl(spaceRef, sourceVersionRef, sourceObjectRef),
      { method: 'GET', headers: { Accept: 'application/octet-stream' }, signal });
    try { return await response.blob(); }
    finally { this.#requireGeneration(generation); }
  }

  async storedSlices(spaceRef: string, sourceVersionRef: string, materialRef: string,
    knowledgeVersionRef?: string, afterRef?: string, signal?: AbortSignal): Promise<StoredSlicePage> {
    const operation = businessWorkbenchOperations.businessWorkbenchStoredSlices;
    return this.#json(withQuery(bindOperationPath(operation, { spaceRef, sourceVersionRef, materialRef }), {
      [operation.parameters.knowledgeVersionRef.name]: knowledgeVersionRef,
      [operation.parameters.afterRef.name]: afterRef
    }), { method: operation.method, signal });
  }

  async storedSlicesAccess(spaceRef: string, sourceVersionRef: string, materialRef: string,
    knowledgeVersionRef?: string, afterRef?: string, signal?: AbortSignal): Promise<ContentAccess> {
    const operation = businessWorkbenchOperations.businessWorkbenchStoredSlicesAccess;
    return this.#json(withQuery(bindOperationPath(operation, { spaceRef, sourceVersionRef, materialRef }), {
      [operation.parameters.knowledgeVersionRef.name]: knowledgeVersionRef,
      [operation.parameters.afterRef.name]: afterRef
    }), { method: operation.method, signal });
  }

  async continueKnowledgeOperation(operationRef: string): Promise<KnowledgeOperation> {
    const operation = businessWorkbenchOperations.businessWorkbenchKnowledgeContinueOperation;
    return this.#json(bindPath(operation.path, operation.parameters.operationRef.name, operationRef), { method: operation.method });
  }

  async knowledgeMutation<Name extends KnowledgeMutationName>(name: Name,
    parameters: MutationParameters<Name>, body: MutationBody<Name>): Promise<KnowledgeOperation> {
    const operation = businessWorkbenchOperations[name];
    let path: string = operation.path;
    for (const [name, value] of Object.entries(parameters)) path = bindPath(path, name, value);
    return this.#json(path, { method: operation.method, body: JSON.stringify(body) });
  }

  async createUpload(spaceRef: string, body: UploadRequest): Promise<UploadView> {
    const operation = businessWorkbenchOperations.businessWorkbenchCreateUpload;
    return this.#json(bindPath(operation.path, operation.parameters.spaceRef.name, spaceRef), {
      method: operation.method, body: JSON.stringify(body)
    });
  }

  async uploads(query: { afterRef?: string; spaceRef?: string; operationRef?: string } = {}, signal?: AbortSignal): Promise<UploadPage> {
    const operation = businessWorkbenchOperations.businessWorkbenchUploads;
    return this.#json(withQuery(operation.path, { [operation.parameters.afterRef.name]: query.afterRef,
      [operation.parameters.spaceRef.name]: query.spaceRef,
      [operation.parameters.operationRef.name]: query.operationRef }), { method: operation.method, signal });
  }

  async upload(uploadRef: string, signal?: AbortSignal): Promise<components['schemas']['UploadDetails']> {
    const operation = businessWorkbenchOperations.businessWorkbenchUpload;
    return this.#json(bindPath(operation.path, operation.parameters.uploadRef.name, uploadRef), { method: operation.method, signal });
  }

  async receiveUpload(uploadRef: string, file: File, options: {
    onProgress?: (progress: UploadTransferProgress) => void; signal?: AbortSignal;
  } = {}): Promise<UploadView> {
    const operation = businessWorkbenchOperations.businessWorkbenchReceiveUpload;
    const generation = this.#generation;
    const response = await new Promise<Response>((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      const abort = () => { xhr.abort(); finish(new DOMException('上传传输已中断，请核对原上传。', 'AbortError')); };
      const finish = (result: Response | Error) => {
        options.signal?.removeEventListener('abort', abort);
        if (result instanceof Error) reject(result); else resolve(result);
      };
      xhr.open(operation.method, bindPath(operation.path, operation.parameters.uploadRef.name, uploadRef));
      this.#requestHeaders({ method: operation.method, headers: { 'Content-Type': 'application/octet-stream' } })
        .forEach((value, name) => xhr.setRequestHeader(name, value));
      const progress = (event: ProgressEvent, sent: boolean) => {
        if (generation !== this.#generation || options.signal?.aborted) return;
        options.onProgress?.({ loadedBytes: event.loaded,
          totalBytes: event.lengthComputable && event.total > 0 ? event.total : null, sent });
      };
      xhr.upload.onprogress = event => progress(event, false);
      xhr.upload.onload = event => progress(event, true);
      xhr.onload = () => {
        if (xhr.status === 0) { finish(new TypeError('无法确认文件接收结果，请核对原上传。')); return; }
        const headers = new Headers();
        for (const line of xhr.getAllResponseHeaders().trim().split(/[\r\n]+/)) {
          const separator = line.indexOf(':');
          if (separator > 0) headers.append(line.slice(0, separator), line.slice(separator + 1).trim());
        }
        finish(new Response(xhr.responseText, { status: xhr.status, headers }));
      };
      xhr.onerror = () => finish(new TypeError('连接中断，正在核对文件接收结果。'));
      xhr.onabort = () => finish(new DOMException('上传传输已中断，请核对原上传。', 'AbortError'));
      options.signal?.addEventListener('abort', abort, { once: true });
      if (options.signal?.aborted) abort(); else xhr.send(file);
    }).catch(reason => { this.#requireGeneration(generation); throw reason; });
    await this.#acceptResponse(response, generation);
    return this.#readJson<UploadView>(response, generation);
  }

  #requestHeaders(init: RequestInit): Headers {
    const headers = new Headers(init.headers);
    if (!headers.has('Accept')) headers.set('Accept', 'application/json');
    if (init.body !== undefined && !headers.has('Content-Type')) headers.set('Content-Type', 'application/json');
    if (init.method && !['GET', 'HEAD'].includes(init.method) && this.#csrfToken) {
      headers.set(this.#csrfHeader, this.#csrfToken);
    }
    return headers;
  }

  async #acceptResponse(response: Response, generation: number): Promise<void> {
    this.#requireGeneration(generation);
    if (!response.ok) {
      if (response.status === 401) { this.clearSession(); this.onUnauthorized(); }
      // 当前401立即清除会话；其正文只能在这次清理后的代次内继续传播。
      const errorGeneration = this.#generation;
      const error = await responseError(response);
      this.#requireGeneration(errorGeneration);
      throw error;
    }
  }

  async #readJson<T>(response: Response, generation: number): Promise<T> {
    let value: unknown;
    try { value = await response.json(); }
    catch (reason) { this.#requireGeneration(generation); throw reason; }
    this.#requireGeneration(generation);
    return value as T;
  }

  async submitUpload(uploadRef: string): Promise<UploadView> {
    const operation = businessWorkbenchOperations.businessWorkbenchSubmitUpload;
    return this.#json(bindPath(operation.path, operation.parameters.uploadRef.name, uploadRef), { method: operation.method });
  }

  async confirmUploadRevision(uploadRef: string, body: components['schemas']['UploadReconfirmation']): Promise<UploadView> {
    const operation = businessWorkbenchOperations.businessWorkbenchConfirmUploadRevision;
    return this.#json(bindPath(operation.path, operation.parameters.uploadRef.name, uploadRef), {
      method: operation.method, body: JSON.stringify(body)
    });
  }

  async #fetch(path: string, init: RequestInit): Promise<Response> {
    const generation = this.#generation;
    const headers = this.#requestHeaders(init);
    let response: Response;
    try { response = await fetch(path, { ...init, headers, cache: 'no-store', credentials: 'same-origin' }); }
    catch (reason) { this.#requireGeneration(generation); throw reason; }
    await this.#acceptResponse(response, generation);
    return response;
  }

  async ocrQuota(signal?: AbortSignal): Promise<OcrQuota> {
    const operation = businessWorkbenchOperations.businessWorkbenchOcrQuota;
    return this.#json(operation.path, { method: operation.method, signal });
  }

  async ocrModels(signal?: AbortSignal): Promise<OcrModelOptions> {
    const operation = businessWorkbenchOperations.businessWorkbenchOcrModels;
    return this.#json(operation.path, { method: operation.method, signal });
  }

  async ocrRecognize(batchRef: string, imageRef: string, body: OcrSelectionRequest): Promise<OcrBatch> {
    const operation = businessWorkbenchOperations.businessWorkbenchRecognizeOcrImage;
    return this.#json(bindOperationPath(operation, { batchRef, imageRef }), {
      method: operation.method, body: JSON.stringify(body) });
  }

  async ocrCreate(body: OcrBatchRequest): Promise<OcrBatch> {
    const operation = businessWorkbenchOperations.businessWorkbenchCreateOcrBatch;
    return this.#json(operation.path, { method: operation.method, body: JSON.stringify(body) });
  }

  async ocrBatches(recycle: boolean, afterRef?: string, signal?: AbortSignal): Promise<OcrBatchPage> {
    const operation = businessWorkbenchOperations.businessWorkbenchOcrBatches;
    return this.#json(withQuery(operation.path, { [operation.parameters.recycle.name]: String(recycle),
      [operation.parameters.afterRef.name]: afterRef }), { method: operation.method, signal });
  }

  async ocrBatch(batchRef: string, recycle = false, signal?: AbortSignal): Promise<OcrBatch> {
    const operation = businessWorkbenchOperations.businessWorkbenchOcrBatch;
    return this.#json(withQuery(bindOperationPath(operation, { batchRef }),
      { [operation.parameters.recycle.name]: String(recycle) }), { method: operation.method, signal });
  }

  async ocrUpload(batchRef: string, imageRef: string, file: File, signal?: AbortSignal): Promise<void> {
    const operation = businessWorkbenchOperations.businessWorkbenchUploadOcrImage;
    await this.#fetch(bindOperationPath(operation, { batchRef, imageRef }), {
      method: operation.method, headers: { 'Content-Type': 'application/octet-stream' }, body: file, signal });
  }

  async ocrSubmit(batchRef: string): Promise<OcrBatch> {
    const operation = businessWorkbenchOperations.businessWorkbenchSubmitOcrBatch;
    return this.#json(bindOperationPath(operation, { batchRef }), { method: operation.method });
  }

  async ocrRetry(batchRef: string, imageRef: string): Promise<OcrBatch> {
    const operation = businessWorkbenchOperations.businessWorkbenchRetryOcrImage;
    return this.#json(bindOperationPath(operation, { batchRef, imageRef }), { method: operation.method });
  }

  async ocrCancel(batchRef: string): Promise<void> {
    const operation = businessWorkbenchOperations.businessWorkbenchCancelOcrBatch;
    await this.#fetch(bindOperationPath(operation, { batchRef }), { method: operation.method });
  }

  async ocrDelete(batchRef: string): Promise<void> {
    const operation = businessWorkbenchOperations.businessWorkbenchDeleteOcrBatch;
    await this.#fetch(bindOperationPath(operation, { batchRef }), { method: operation.method });
  }

  async ocrRestore(batchRef: string): Promise<OcrBatch> {
    const operation = businessWorkbenchOperations.businessWorkbenchRestoreOcrBatch;
    return this.#json(bindOperationPath(operation, { batchRef }), { method: operation.method });
  }

  async ocrAttempts(batchRef: string, imageRef: string, afterRef?: string, signal?: AbortSignal): Promise<OcrAttemptPage> {
    const operation = businessWorkbenchOperations.businessWorkbenchOcrAttempts;
    return this.#json(withQuery(bindOperationPath(operation, { batchRef, imageRef }),
      { [operation.parameters.afterRef.name]: afterRef }), { method: operation.method, signal });
  }

  async ocrResult(batchRef: string, imageRef: string, attemptRef: string, signal?: AbortSignal): Promise<OcrDocument> {
    const operation = businessWorkbenchOperations.businessWorkbenchOcrResult;
    return this.#json(bindOperationPath(operation, { batchRef, imageRef, attemptRef }), { method: operation.method, signal });
  }

  async ocrOriginal(batchRef: string, imageRef: string, signal?: AbortSignal): Promise<Blob> {
    const operation = businessWorkbenchOperations.businessWorkbenchOcrOriginal;
    const generation = this.#generation;
    const response = await this.#fetch(bindOperationPath(operation, { batchRef, imageRef }), { method: operation.method, signal });
    try { return await response.blob(); }
    finally { this.#requireGeneration(generation); }
  }

  async ocrExport(batchRef: string, imageRef: string, attemptRef: string, format: 'text' | 'html' | 'json', signal?: AbortSignal): Promise<Blob> {
    const operation = businessWorkbenchOperations.businessWorkbenchExportOcrResult;
    const generation = this.#generation;
    const response = await this.#fetch(withQuery(bindOperationPath(operation, { batchRef, imageRef, attemptRef }),
      { [operation.parameters.format.name]: format }), { method: operation.method, signal });
    try { return await response.blob(); }
    finally { this.#requireGeneration(generation); }
  }

  async diagnosticOverview(signal?: AbortSignal): Promise<RuntimeOverview> {
    const operation = businessWorkbenchOperations.businessWorkbenchDiagnosticOverview;
    return this.#json(operation.path, { method: operation.method, signal });
  }

  async diagnosticEvents(query: RuntimeLogQuery, signal?: AbortSignal): Promise<RuntimeLogPage> {
    const operation = businessWorkbenchOperations.businessWorkbenchDiagnosticEvents;
    return this.#json(withQuery(operation.path, query), { method: operation.method, signal });
  }

  async diagnosticExport(query: RuntimeLogQuery, signal?: AbortSignal): Promise<RuntimeDiagnosticExport> {
    const operation = businessWorkbenchOperations.businessWorkbenchDiagnosticExport;
    return this.#json(withQuery(operation.path, query), { method: operation.method, signal });
  }

  #requireGeneration(generation: number): void {
    if (generation !== this.#generation) throw new BusinessWorkbenchApiError('会话已改变，请重新读取。', 'SESSION_CHANGED');
  }

  async #json<T>(path: string, init: RequestInit): Promise<T> {
    const generation = this.#generation;
    const response = await this.#fetch(path, init);
    return this.#readJson<T>(response, generation);
  }

  async #request<EnvelopeType extends BusinessWorkbenchSuccessEnvelope>(path: string, init: RequestInit): Promise<EnvelopeType> {
    const value: unknown = await this.#json(path, init);
    if (!isSuccessEnvelope(value)) {
      throw new BusinessWorkbenchApiError('服务响应不符合工作台接口定义。', 'BUSINESS_WORKBENCH_RESPONSE_INVALID');
    }
    return value as EnvelopeType;
  }
}

/** 已验证的完整对象原文直传，策略边界和试调参数中的大整数保持原值。 */
function jsonWithDocument(fields: Record<string, string | number>, key: 'arguments' | 'document', json: string): string {
  const value: unknown = JSON.parse(json);
  if (value === null || typeof value !== 'object' || Array.isArray(value)) throw new Error('请输入 JSON 对象。');
  return JSON.stringify(fields).slice(0, -1) + ',' + JSON.stringify(key) + ':' + json + '}';
}

function invalidAnswerStream(): BusinessWorkbenchApiError {
  return new BusinessWorkbenchApiError('正文流数据不完整，请重新读取本轮。', 'ANSWER_STREAM_INVALID');
}

function parseAnswerFrame(frame: string): TaskAnswerEvent | null {
  const lines = frame.split('\n');
  const data = lines.filter(line => line.startsWith('data:')).map(line => line.slice(5).trimStart());
  if (!data.length) return null;
  let value: unknown;
  try { value = JSON.parse(data.join('\n')); } catch { throw invalidAnswerStream(); }
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw invalidAnswerStream();
  const event = value as TaskAnswerEvent;
  const kind = lines.find(line => line.startsWith('event:'))?.slice(6).trim();
  if (kind !== event.event_type || typeof event.task_ref !== 'string'
    || !Number.isSafeInteger(event.round_number) || event.round_number < 1) throw invalidAnswerStream();
  if (event.event_type === 'stream.error') {
    if (!event.error || typeof event.error.code !== 'string' || typeof event.error.message !== 'string') throw invalidAnswerStream();
  } else {
    if (!['answer.started', 'answer.delta', 'answer.reset', 'round.finished'].includes(event.event_type)
      || !Number.isSafeInteger(event.sequence) || event.sequence < 1
      || typeof event.event_id !== 'string'
      || lines.find(line => line.startsWith('id:'))?.slice(3).trim() !== event.event_id
      || (event.event_type !== 'round.finished' && typeof event.draft_ref !== 'string')
      || (event.event_type === 'answer.delta' && (typeof event.delta_text !== 'string' || event.delta_text.length > 4096))
      || (event.event_type !== 'answer.delta' && event.delta_text != null)) throw invalidAnswerStream();
  }
  return event;
}

function bindOperationPath(operation: { path: string; parameters: Record<string, { name: string; in: string }> },
  values: Record<string, string>): string {
  let path = operation.path;
  for (const [key, value] of Object.entries(values)) {
    const parameter = operation.parameters[key];
    if (!parameter || parameter.in !== 'path') throw new Error('接口路径参数与当前定义不一致。');
    path = bindPath(path, parameter.name, value);
  }
  return path;
}

function bindPath(template: string, parameterName: string, value: string): string {
  const placeholder = `{${parameterName}}`;
  if (!template.includes(placeholder)) {
    throw new BusinessWorkbenchApiError(`API 路径缺少参数占位符：${parameterName}`, 'BUSINESS_WORKBENCH_API_CONTRACT_INVALID');
  }
  return template.replace(placeholder, encodeURIComponent(value));
}

function withQuery(path: string, values: Record<string, string | number | undefined | null>): string {
  const query = new URLSearchParams();
  for (const [name, value] of Object.entries(values)) {
    if (value !== undefined && value !== null) query.set(name, String(value));
  }
  const suffix = query.toString();
  return suffix ? `${path}?${suffix}` : path;
}

function isSuccessEnvelope(value: unknown): value is BusinessWorkbenchSuccessEnvelope {
  return (
    typeof value === 'object' &&
    value !== null &&
    Reflect.get(value, 'success') === true &&
    Reflect.get(value, 'error') === null &&
    Reflect.has(value, 'data') &&
    typeof Reflect.get(value, 'trace_id') === 'string' &&
    typeof Reflect.get(value, 'timestamp') === 'string'
  );
}

export function newOperationRef(): string {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  let milliseconds = Date.now();
  for (let index = 5; index >= 0; index -= 1) { bytes[index] = milliseconds % 256; milliseconds = Math.floor(milliseconds / 256); }
  bytes[6] = 0x70 | ((bytes[6] ?? 0) & 0x0f);
  bytes[8] = 0x80 | ((bytes[8] ?? 0) & 0x3f);
  const text = Array.from(bytes, value => value.toString(16).padStart(2, '0')).join('');
  return `${text.slice(0, 8)}-${text.slice(8, 12)}-${text.slice(12, 16)}-${text.slice(16, 20)}-${text.slice(20)}`;
}
