/** 资料页面消费的客户端能力；同一工作台客户端继续持有认证会话和请求实现。 */
import type { BusinessWorkbenchApiClient } from './client';

export type KnowledgeSessionClient = Pick<BusinessWorkbenchApiClient, 'sessionGeneration'>;

export type KnowledgeOperationClient = KnowledgeSessionClient & Pick<BusinessWorkbenchApiClient,
  'knowledgeOperation' | 'continueKnowledgeOperation'>;

export type KnowledgeUploadClient = KnowledgeSessionClient & Pick<BusinessWorkbenchApiClient,
  'sessionAccount' | 'knowledgeMutation' | 'catalog' | 'uploads' | 'upload' | 'createUpload' | 'receiveUpload'
  | 'submitUpload' | 'confirmUploadRevision' | 'activeSources' | 'createConversation' | 'readConversation' | 'sendUploadQuestion'>;

export type KnowledgeActivityClient = KnowledgeOperationClient & KnowledgeUploadClient;

export type KnowledgeClient = KnowledgeActivityClient & Pick<BusinessWorkbenchApiClient,
  'sessionIdentity' | 'session' | 'bootstrap' | 'activeSources'
  | 'knowledgeDefinitions' | 'changeKnowledgeDefinition'
  | 'processing' | 'processingStages' | 'knowledgeOperationDiagnostics' | 'prepareKnowledgeBuild'
  | 'publication' | 'publicationPreflight' | 'publicationSources' | 'publicationDraft'
  | 'publicationDraftException' | 'savePublicationDraftException' | 'savePublicationDraft'
  | 'publicationPolicy' | 'savePublicationPolicy' | 'startPublication' | 'publicationAction'
  | 'evaluationDefinitions' | 'evaluationDefinition' | 'createInternalDevelopmentDraft'
  | 'addDevelopmentRefusalSample' | 'excludeEvaluationSamples' | 'evaluationPreparation'
  | 'evaluationSample' | 'editEvaluationSample' | 'evaluationSampleEvidence' | 'evaluationSampleAccess'
  | 'confirmEvaluationDefinition' | 'evaluationAxes' | 'evaluationAxis' | 'evaluationAxisAccess'
  | 'reviewEvaluation' | 'finalizeEvaluation' | 'sourcePreview' | 'sourcePreviewAccess'
  | 'sourceFiles' | 'sourceFilesAccess' | 'sourceOriginalUrl' | 'sourceOriginal'
  | 'storedSlices' | 'storedSlicesAccess' | 'sharingDirectory' | 'sharingTime'>;
