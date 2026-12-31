/** 组织聊天界面、输入选择和工作区导航。 */
import { reasoningLabels } from '../shared/reasoning';
import { createPortal } from 'react-dom';
import { ActiveTasks } from './ActiveTasks';
import { CollaborationHub } from '../collaboration/CollaborationHub';
import { Greeting, HomeSections } from './WorkspaceHome';
import { AgentSelector, AgentWelcome } from '../agents/AgentDirectory';
import type { AgentWorkspace } from '../agents/useAgentWorkspace';
import { AgentByline } from '../agents/AgentByline';
import type { AgentChoice, AgentIdentity } from '../api/client';
import { SourceCitations, revealCitation } from '../knowledge/SourceCitations';
import { answerCopyOptions } from '../knowledge/citationText';
import {
  useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type ClipboardEvent, type Dispatch,
  type DragEvent, type KeyboardEvent, type RefObject, type SetStateAction
} from 'react';
import {
  BusinessWorkbenchApiClient, newMessageKey, type BootstrapData, type ConversationMessage,
  type ConversationCitations, type ConversationSummary, type DisplayCard, type MessageKnowledge,
  type MessageInteraction, type ModelProfileCatalog, type ModelProfileSelection
} from '../api/client';
import { usePreviewReturnTarget } from '../materials/PreviewReturnBoundary';
import { AttachmentFileCard, AttachmentPreview, type AttachmentPreviewSource } from '../materials/AttachmentPreview';
import { prepareAttachmentFile, prepareAttachmentSelection } from '../api/attachmentFiles';
import { MessageFiles } from './MessageFiles';
import { HelpPopover } from '../shared/HelpPopover';
import { ChatComposer, type ComposerIssue } from './ChatComposer';
import { useWebSelection } from './WebSelection';
import { ChatUploadButton } from './ChatUploadButton';
import { McpSelection, resolveMcpSelection, useMcpPreferences } from './McpSelection';
import { attachToMessageLabel, ChatAttachmentActions, ChatDraftAttachments, transferredFiles, type StagedFile } from './ChatAttachments';
import { useKnowledgeRequests } from '../knowledge/useKnowledgeRequests';
import { TaskMessage } from '../tasks/TaskMessage';
import { ConversationTaskNotices } from './ConversationTaskNotices';
import type { TaskControlTarget } from '../tasks/TaskControls';
import { TaskProgressStatus } from '../tasks/TaskProgressStatus';
import { CopyTextButton } from '../shared/CopyTextButton';
import { FeedbackReferenceButton } from '../shared/FeedbackReferenceButton';
import { MessageActions } from '../shared/MessageActions';
import { Icon } from '../shared/Icon';
import { publishWorkbenchChange } from '../shared/workbenchChanges';
import { MarkdownText } from '../shared/MarkdownText';
import { formatChatTime, formatProjectTime } from '../shared/projectTime';
import { messageLengthError } from '../shared/messageSubmission';
import { historyError, publicError, type ConversationError } from './conversationErrors';
import { useConversationHistory } from './useConversationHistory';
import { messageDraftKey, questionTitle, selectionIdentity, useMessageSubmission,
  type InputDraft, type MessageSelection, type PendingMessage } from './useMessageSubmission';
import './ConversationPage.css';

function newTaskInteraction(version: string | undefined, draft?: InputDraft | null): Extract<MessageInteraction, { kind: 'new_task' }> {
  return { kind: 'new_task', expected_control_version: version,
    ...(draft?.selectedTaskRef ? { selected_task_ref: draft.selectedTaskRef } : {}),
    ...(draft?.originTaskRef ? { origin_task_ref: draft.originTaskRef } : {}) };
}
export function ConversationPage({ client, bootstrap, visible, knowledge, setKnowledge, openLibrary,
  onOpenLogs, openTasks, example, onKnowledgeLockChange, requestedConversationId, onConversationChange,
  historyHost, openAgents, agents, openConfiguration }: {
  openConfiguration?: (page: 'models' | 'mcp-tools') => void;
  historyHost?: HTMLElement | null; openAgents?: () => void;
  agents?: AgentWorkspace;
  client: BusinessWorkbenchApiClient; bootstrap: BootstrapData | null; visible: boolean;
  knowledge: MessageKnowledge; setKnowledge: Dispatch<SetStateAction<MessageKnowledge>>;
  openLibrary: (page?: 'sources') => void;
  onOpenLogs?: (traceId: string, messageAt: string) => void;
  openTasks: (taskRef?: string, roundNumber?: number) => void;
  example: { key: number; text: string; conversationId?: string; task?: TaskControlTarget } | null;
  onKnowledgeLockChange?: (locked: boolean) => void;
  requestedConversationId?: string;
  onConversationChange?: (conversationId: string, navigation: 'push' | 'replace') => void;
}) {
  const [error, setError] = useState<ConversationError>('');
  const submission = useMessageSubmission(client, agents, setError);
  const { editDraft, switchDraft, watchRecovery, resetSubmissions, pendingMessage, sendState, recoveredSubmission,
    recoveryStatus, recoveryDeadlineReached, recoveryTaskTarget, recoveryNotice, recoveryReadError,
    clearRecoveredSubmission, originalConversationId } = submission;
  const [knowledgeReady, setKnowledgeReady] = useState(true);
  const [checkingKnowledge, setCheckingKnowledge] = useState(false);
  const knowledgeReadyRef = useRef(true);
  const reportKnowledgeReadiness = useCallback((ready: boolean, checking = false) => {
    setCheckingKnowledge(checking);
    knowledgeReadyRef.current = ready;
    setKnowledgeReady(ready);
  }, []);
  const currentKnowledge = useRef(knowledge);
  currentKnowledge.current = knowledge;
  const onSwitch = useCallback((previous: string | null, next: string, preserveKnowledge = false) => {
    // 协作会话沿用输入区的范围，首页草稿也要保留离开前的选择。
    const saved = switchDraft(previous, next, currentKnowledge.current);
    if (preserveKnowledge) return;
    const selection = saved ?? { mode: 'auto' };
    reportKnowledgeReadiness(!selection.space_ref && !selection.source_refs?.length);
    setKnowledge(selection);
  }, [reportKnowledgeReadiness, setKnowledge, switchDraft]);
  const onAccountChange = useCallback(() => {
    resetSubmissions();
    reportKnowledgeReadiness(true);
    setKnowledge({ mode: 'auto' });
  }, [reportKnowledgeReadiness, resetSubmissions, setKnowledge]);
  const deletionBlocked = useCallback(() => Boolean(originalConversationId()) || sendState !== null,
    [originalConversationId, sendState]);
  const { conversations, conversationCursor, selectedId, detail, historyUnavailable, diagnosticsError, conversationBusy,
    conversationPageBusy, messagePageBusy, contentGeneration, contentRevision, messageViewport, messageContent,
    isSelected, isReading, retainSelection, currentConversation, recoverMissingConversation, invalidateDetail,
    isCurrentAccount, loadConversations, loadMoreConversations, refreshConversation, selectConversation,
    refreshConversations, deleteConversation, inspectMessageDiagnostics, loadOlderMessages,
    submissionTarget, onScroll, focusTaskMessage } = useConversationHistory({
      client, visible, directoryVisible: visible || Boolean(historyHost), requestedConversationId, onConversationChange,
      onOpenLogs, setError, onSwitch, onAccountChange, onRemoved: submission.forgetSubmission,
      receiptFor: submission.receiptFor, recoveryConversation: submission.recoveryConversation,
      pendingKey: pendingMessage?.key, deletionBlocked,
    });
  useEffect(() => {
    if (visible) return watchRecovery({
      selectedId, isCurrent: isCurrentAccount, isReading, refreshConversation, recoverMissingConversation, invalidateDetail,
    });
  }, [watchRecovery, visible, selectedId, isCurrentAccount, isReading, refreshConversation,
    recoverMissingConversation, invalidateDetail]);
  const [mcpReady, setMcpReady] = useState(false);
  const mcpReadyRef = useRef(false);
  const [serviceNames, setServiceNames] = useState('');
  const [servicesPending, setServicesPending] = useState(true);
  const reportMcpReadiness = useCallback((ready: boolean, names: string, pending: boolean) => {
    mcpReadyRef.current = ready; setMcpReady(ready); setServiceNames(names); setServicesPending(pending);
  }, []);
  const [newQuestionFor, setNewQuestionFor] = useState('');
  const [retryIntent, setRetryIntent] = useState(false);
  const parallel = (bootstrap?.parallel_task_limit ?? 0) > 0;
  const collaboration = parallel && agents?.catalog?.collaboration_enabled;
  const [collaborationChat, setCollaborationChat] = useState<string | null>(null);
  const [waitingForUser, setWaitingForUser] = useState(false);
  const currentTarget = parallel ? undefined : detail?.task_control?.current_task;
  const pendingQuestion = currentTarget?.state === 'waiting_input' && currentTarget.question && currentTarget.question_step_ref
    ? currentTarget : null;
  const questionKey = JSON.stringify([client.sessionGeneration, selectedId, currentTarget?.task_ref, currentTarget?.round_number, currentTarget?.question_step_ref]);
  const answering = pendingQuestion !== null && newQuestionFor !== questionKey;
  const rerunRequests = useKnowledgeRequests(client, JSON.stringify([visible, selectedId]));
  type Prefill = { task: TaskControlTarget; unresolved: boolean } | { text: string };
  const [replacement, setReplacement] = useState<{ scope: symbol; key?: string; knowledge: MessageKnowledge; target: Prefill } | null>(null);
  const replaceDialog = useRef<HTMLDialogElement>(null);
  const [rerunRead, setRerunRead] = useState<{ scope: symbol; task: TaskControlTarget; key?: string;
    knowledge: MessageKnowledge; error?: string } | null>(null);
  const rerun = rerunRead?.scope === rerunRequests.key ? rerunRead : null;
  const rerunLoading = rerun !== null && rerun.error === undefined;
  const cancelRerun = useCallback(() => { rerunRequests.cancel('materials'); setRerunRead(null); }, [rerunRequests]);
  useEffect(() => {
    const hidden = () => { if (document.hidden) { cancelRerun(); setReplacement(null); } };
    document.addEventListener('visibilitychange', hidden);
    return () => document.removeEventListener('visibilitychange', hidden);
  }, [cancelRerun]);
  const [attachmentPreview, setAttachmentPreview] = useState<AttachmentPreviewSource | null>(null);
  const draft = submission.draftFor(selectedId);
  const newTarget = newTaskInteraction(parallel && !draft?.selectedTaskRef ? undefined
    : selectedId ? detail?.task_control?.version : 'empty', draft);
  const canAmend = currentTarget && currentTarget.reason_code !== 'web_review_required' && currentTarget.actions?.includes('amend');
  const defaultIntent: PendingMessage['interaction'] = canAmend && !draft?.originTaskRef
    ? { kind: 'amend_task', task_ref: currentTarget.task_ref, round_number: currentTarget.round_number } : newTarget;
  const intent = draft?.intent ?? (draft?.needsWebChoice ? newTarget : defaultIntent);
  const amending = intent.kind === 'amend_task';
  function chooseIntent(next: PendingMessage['interaction'], amendGoal?: string) {
    if (!selectedId) return;
    webSelection.clear();
    editDraft(selectedId, { intent: next, amendGoal });
  }

  function chooseNewGoal() {
    setNewQuestionFor(questionKey); focusNewQuestion.current = true;
    chooseIntent({ ...newTarget, selected_task_ref: currentTarget?.task_ref ?? undefined });
  }
  const mcpPreferences = useMcpPreferences(client, visible);
  const agent = agents?.state(selectedId);
  const allowedMcp = agent?.usage?.allowed_mcp;
  const selectedMcp = resolveMcpSelection(mcpPreferences.ids, draft?.mcp, draft?.mcpOverrides);
  if (allowedMcp != null) selectedMcp.plugin_ids = selectedMcp.plugin_ids.filter(id => allowedMcp.includes(id));
  const knowledgeDisabled = agent?.usage?.knowledge === 'disabled';
  const knowledgeRestricted = agent?.usage?.knowledge === 'restricted';
  const sourceCount = knowledge.source_refs?.length ?? 0;
  const knowledgeLabel = knowledgeDisabled ? '智能体已关闭检索'
    : !bootstrap?.knowledge_configured ? ''
    : knowledge.mode === 'disabled' ? '资料检索已关闭'
    : sourceCount ? `指定文档 ${sourceCount} 份${knowledgeRestricted ? ' · 仅限绑定范围' : ''}`
    : knowledge.space_ref ? (knowledgeRestricted ? '本空间内智能体绑定的可见资料' : '本空间全部可见的已发布资料')
    : knowledgeRestricted ? (knowledge.mode === 'required' ? '需检索智能体绑定的可见资料' : '仅限智能体绑定的可见资料')
    : knowledge.mode === 'required' ? '需检索资料' : '';
  const serviceLabel = selectedMcp.plugin_ids.length
    ? `${draft?.mcp || draft?.mcpOverrides ? '本条服务' : '默认服务'} · ${selectedMcp.plugin_ids.length === 1 && serviceNames
      ? serviceNames : selectedMcp.plugin_ids.length + ' 项'}`
    : (draft?.mcp || draft?.mcpOverrides) && mcpPreferences.ids.length ? '本条不使用外部服务' : '';
  const [modelCatalog, setModelCatalog] = useState<ModelProfileCatalog | undefined>(bootstrap?.model_profiles);
  const textOnly = modelCatalog?.chat === 'text';
  const filesDisabled = !amending && (textOnly || agent?.usage?.allow_attachments === false);
  const usesKnowledge = !knowledgeDisabled && knowledge.mode !== 'disabled'
    && Boolean(knowledge.mode === 'required' || knowledge.space_ref || sourceCount);
  const canConfigure = client.sessionIdentity?.role === 'platform_admin';
  const chatIssue = modelCatalog?.chat === 'not_configured'
    ? canConfigure ? '尚未配置聊天模型。请在“模型配置”中查看接入方式。' : '尚未配置聊天模型。可先编辑问题，请联系平台管理员接入模型。'
    : modelCatalog?.chat === 'not_selected'
    ? canConfigure ? '请在“模型配置”中选择新任务的默认模型。' : '尚未设置默认聊天模型。可先编辑问题，请联系平台管理员选择默认模型。'
    : '';
  const submissionOptions = parallel && !draft?.selectedTaskRef ? { ...agent?.submission, parallel: true }
    : agent?.submission;
  const currentDraftKey = useRef(draft?.key); currentDraftKey.current = draft?.key;
  const input = draft?.text ?? '';
  useEffect(() => { setAttachmentPreview(null); }, [client, client.sessionGeneration, selectedId, visible]);
  useEffect(() => {
    if (visible && agents?.enabled && selectedId && !sendState) void agents.read(selectedId);
  }, [agents?.enabled, agents?.read, selectedId, visible, sendState]);
  function selectAgent(next: AgentChoice | null) {
    if (!agents?.enabled) return;
    void agents.choose(selectedId, next).then(ok => {
      if (ok && isReading(selectedId)) composerInput.current?.focus();
    });
  }
  const attachmentIssue = typeof error === 'object' && error.kind === 'attachment' ? error : null;
  const [historyFilter, setHistoryFilter] = useState<string | null>(null);
  const composerInput = useRef<HTMLTextAreaElement>(null);
  const focusNewQuestion = useRef(false);
  const [choice, setChoice] = useState<Pick<ModelProfileSelection, 'model_ref' | 'mode'> | null>(null);
  const selectedMode = choice?.mode ?? null;
  const [modelReadBusy, setModelReadBusy] = useState(false);
  const [modelReadError, setModelReadError] = useState('');
  const modelReadController = useRef<AbortController | null>(null);
  const preferredMode = agent?.profile?.preferred_mode;
  const effectiveMode = selectedMode ?? (preferredMode && modelCatalog?.profiles?.some(profile =>
    profile.enabled && profile.generation.mode === preferredMode) ? preferredMode : modelCatalog?.default_mode);
  const modelProfile: ModelProfileSelection | undefined = modelCatalog?.available && modelCatalog.model_ref && modelCatalog.revision && modelCatalog.default_mode
    ? { model_ref: modelCatalog.model_ref, mode: effectiveMode ?? modelCatalog.default_mode, revision: modelCatalog.revision } : undefined;
  const modelSelectionUnavailable = selectedMode !== null && (!modelCatalog?.available || choice?.model_ref !== modelCatalog.model_ref
    || !modelCatalog.profiles?.some(profile => profile.generation.mode === selectedMode));
  useEffect(() => { setChoice(null); }, [client, client.sessionGeneration]);
  useEffect(() => {
    // 初始化、账户或会话代际变化使旧刷新失效，旧响应不能再覆盖目录或保持忙状态。
    modelReadController.current?.abort(); modelReadController.current = null;
    setModelReadBusy(false); setModelCatalog(bootstrap?.model_profiles);
    setModelReadError('');
    return () => { modelReadController.current?.abort(); modelReadController.current = null; };
  }, [bootstrap, client, client.sessionGeneration]);
  const appliedExampleKey = useRef<number | null>(null);
  const knowledgeLocked = sendState !== null || pendingMessage !== null || recoveredSubmission !== null;
  const webVersion = selectedId ? detail?.task_control?.version : 'empty';
  const webSelection = useWebSelection({
    owner: JSON.stringify([client.sessionGeneration, selectedId, amending, answering]),
    scope: JSON.stringify([knowledge, agent?.choice, agent?.submission?.agent_revision, modelProfile,
      draft?.files?.map(item => item.key), draft?.originTaskRef, draft?.selectedTaskRef]),
    access: textOnly || agent?.choice?.preview ? 'off' : agent?.choice ? agent.usage?.web_access ?? 'off' : 'auto',
    capabilities: bootstrap?.web, control: detail?.task_control, version: webVersion,
    selectedTask: draft?.selectedTaskRef, disabled: knowledgeLocked || rerunLoading || Boolean(agent?.busy),
    question: input, needsChoice: draft?.needsWebChoice, onToggle: needsWebChoice => editDraft(selectedId, { needsWebChoice })
  });
  useEffect(() => { if (visible) onKnowledgeLockChange?.(knowledgeLocked); }, [visible, knowledgeLocked, onKnowledgeLockChange]);
  function setInput(value: string) {
    if (submission.isRecovering()) return;
    const conversationId = currentConversation();
    editDraft(conversationId, conversationId ? { text: value, intent } : { text: value });
  }

  function showQuestion() {
    if (!pendingQuestion) return;
    if (focusTaskMessage(pendingQuestion, pendingQuestion.question_step_ref)) setNewQuestionFor('');
    else openTasks(pendingQuestion.task_ref, pendingQuestion.round_number);
  }

  function taskControlAccepted() {
    if (retryIntent && input.trim() === '重试') { setInput(''); setRetryIntent(false); }
  }

  useLayoutEffect(() => {
    if (!answering && focusNewQuestion.current) {
      focusNewQuestion.current = false;
      composerInput.current?.focus();
    }
  }, [answering, rerunLoading, draft?.key]);

  useEffect(() => {
    if (rerun?.error && (rerun.key !== draft?.key || rerun.knowledge !== knowledge)) cancelRerun();
  }, [rerun, draft?.key, knowledge, cancelRerun]);

  const replaceTarget = replacement?.scope === rerunRequests.key && replacement.key === draft?.key
    && replacement.knowledge === knowledge && visible && !knowledgeLocked ? replacement.target : null;
  useLayoutEffect(() => {
    if (replaceTarget) {
      if (!replaceDialog.current?.open) replaceDialog.current?.showModal();
    } else if (replacement) setReplacement(null);
  }, [replacement, replaceTarget]);

  function requestPrefill(target: Prefill) {
    if (!isReading(selectedId) || knowledgeLocked || rerunLoading) return;
    const replacesResources = 'task' in target && !target.unresolved;
    const conflict = input.length > 0 || (replacesResources && (draft?.files?.length || draft?.mcp || draft?.mcpOverrides
      || draft?.originTaskRef || draft?.selectedTaskRef || draft?.intent?.kind === 'amend_task'
      || knowledge.mode === 'required' || knowledge.space_ref || (bootstrap?.knowledge_configured && knowledge.mode === 'disabled')));
    if (conflict) setReplacement({ target, scope: rerunRequests.key, key: draft?.key, knowledge });
    else applyPrefill(target);
  }

  function closeReplacement() {
    replaceDialog.current?.close(); setReplacement(null);
    composerInput.current?.focus();
  }

  function applyPrefill(target: Prefill) {
    if (!isReading(selectedId) || originalConversationId() !== undefined) return;
    webSelection.clear();
    if ('task' in target) void selectRelatedGoal(target.task, target.unresolved);
    else { setInput(target.text); composerInput.current?.focus(); }
  }

  async function selectRelatedGoal(task: TaskControlTarget, unresolved = false) {
    if (!selectedId || task.conversation_id !== selectedId || !isReading(selectedId)
      || originalConversationId() !== undefined) return;
    const apply = (files?: StagedFile[], originalKnowledge?: MessageKnowledge) => {
      setNewQuestionFor(questionKey); setRetryIntent(false); focusNewQuestion.current = true;
      if (!unresolved) setError(current => typeof current === 'object' && current.kind === 'attachment' ? '' : current);
      editDraft(selectedId, { text: task.goal, amendGoal: undefined, ...(files ? { files } : {}), originTaskRef: task.task_ref,
        selectedTaskRef: unresolved ? task.task_ref : undefined, intent: undefined, knowledge: originalKnowledge,
        ...(!unresolved && { mcp: task.mcp ?? { plugin_ids: [] }, mcpOverrides: undefined }) });
      if (originalKnowledge) setKnowledge(originalKnowledge);
    };
    if (unresolved) { cancelRerun(); apply(); return; }

    const request = rerunRequests.begin('materials');
    const before = currentDraftKey.current, beforeKnowledge = currentKnowledge.current;
    const reading = { scope: rerunRequests.key, task, key: before, knowledge: beforeKnowledge };
    const current = () => request.current() && isReading(selectedId);
    setRerunRead(reading);
    try {
      const materials = await client.taskRerunMaterials(selectedId, task.task_ref, request.signal);
      if (!current()) return;
      if (materials.conversation_id !== selectedId || materials.task_ref !== task.task_ref) {
        setRerunRead({ ...reading, error: '返回的资料不属于所选任务，请重新读取。' });
        return;
      }
      if (currentDraftKey.current === before && currentKnowledge.current === beforeKnowledge) {
        apply(materials.attachments.map(attachment => ({ key: attachment.attachment_ref, filename: attachment.filename,
          uploaded: { conversationId: selectedId, attachmentRef: attachment.attachment_ref } })), materials.knowledge);
      }
      setRerunRead(null);
    } catch (reason) {
      if (current()) setRerunRead({ ...reading, error: publicError(reason) });
    } finally {
      if (request.current()) rerunRequests.cancel('materials');
    }
  }

  function selectFiles(files: StagedFile[], text?: string) {
    setError(current => typeof current === 'object' && current.kind === 'attachment'
      && !files.some(item => item.key === current.fileKey) ? '' : current);
    editDraft(selectedId, { ...(text !== undefined ? { text } : {}), files, intent });
  }

  function addFiles(files: File[], text?: string) {
    if (!files.length || sendState !== null || pendingMessage !== null || submission.isRecovering()) return;
    const existing = draft?.files ?? [];
    const selection = prepareAttachmentSelection(files, existing.length);
    if (selection.issue) {
      if (text !== undefined) setInput(text);
      setError({ kind: 'attachment', ...selection.issue });
      return;
    }
    selectFiles([...existing, ...selection.files.map(file => ({ file, key: newMessageKey() }))], text);
  }

  function pasteFiles(event: ClipboardEvent<HTMLTextAreaElement>) {
    const { files, unreadable } = transferredFiles(event.clipboardData);
    if (files.length) {
      event.preventDefault();
      const field = event.currentTarget, pasted = event.clipboardData.getData('text/plain');
      const start = field.selectionStart, end = field.selectionEnd;
      addFiles(files, pasted ? input.slice(0, start) + pasted + input.slice(end) : undefined);
      if (pasted) {
        const caret = start + pasted.length;
        requestAnimationFrame(() => { if (field.isConnected) field.setSelectionRange(caret, caret); });
      }
    }
    if (unreadable) setError({ kind: 'attachment', message: `部分文件无法从剪贴板读取，请通过「${attachToMessageLabel}」重新选择。` });
  }

  function dropFiles(event: DragEvent<HTMLDivElement>) {
    const { files, unreadable } = transferredFiles(event.dataTransfer);
    if (!files.length && !unreadable) return;
    event.preventDefault(); addFiles(files);
    if (unreadable) setError({ kind: 'attachment', message: `部分拖放文件无法读取，请通过「${attachToMessageLabel}」重新选择。` });
  }

  function replaceFile(key: string, file: File) {
    try {
      const replacement = { file: prepareAttachmentFile(file), key: newMessageKey() };
      selectFiles((draft?.files ?? []).map(item => item.key === key ? replacement : item));
    } catch (reason) { setError({ kind: 'attachment', filename: file.name,
      message: reason instanceof Error ? reason.message : '无法替换附件，请重新选择文件。' }); }
  }

  function chooseMcp(id: string, selected: boolean) {
    editDraft(selectedId, { mcpOverrides: { ...draft?.mcpOverrides, [id]: selected } });
  }

  function chooseNoMcp() {
    editDraft(selectedId, { mcp: { plugin_ids: [] }, mcpOverrides: undefined });
  }

  function submitOnEnter(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) {
      event.preventDefault(); void sendMessage();
    }
  }

  async function refreshModelProfiles() {
    modelReadController.current?.abort();
    const controller = new AbortController(); modelReadController.current = controller;
    const generation = client.sessionGeneration;
    const isCurrent = () => isCurrentAccount() && !controller.signal.aborted && modelReadController.current === controller
      && generation === client.sessionGeneration;
    setModelReadBusy(true); setModelReadError('');
    try {
      const value = await client.modelProfiles(controller.signal);
      if (isCurrent()) setModelCatalog(value);
    } catch (reason) {
      if (isCurrent()) setModelReadError(reason instanceof Error ? reason.message : '模型档位读取失败');
    } finally {
      if (isCurrent()) { modelReadController.current = null; setModelReadBusy(false); }
    }
  }

  function openBlankConversation() {
    setHistoryFilter(null);
    if (!visible) { onConversationChange?.('', 'push'); return; }
    void selectConversation('');
  }
  const uploadSelection = retainSelection(), uploadAccount = client.sessionGeneration;
  function uploadQuestionSaved(conversationId: string, question: string, submittedFiles: readonly File[]) {
    if (!isCurrentAccount() || client.sessionGeneration !== uploadAccount) return;
    const nextDraft = submission.consumeUpload(selectedId, draft, question, submittedFiles);
    // 原问题与实际提交的文件消费后才进入会话；未提交的附件和另写的草稿留在原位置。
    if (!selectedId && uploadSelection('') && currentDraftKey.current === draft?.key && !nextDraft?.text.trim() && !nextDraft?.files?.length
        && !submission.isSubmitting() && !submission.isRecovering()) {
      void selectConversation(conversationId, { navigation: 'replace' });
    }
    publishWorkbenchChange({ kind: 'tasks_changed', account: client.sessionAccount, conversationId });
  }

  function newTaskIssue(hasFiles: boolean, sourcesReady: boolean, servicesReady: boolean, fromCard = false): ComposerIssue | undefined {
    const useWeb = !fromCard && Boolean(webSelection.web);
    if (!fromCard && webSelection.blocked) return { reason: webSelection.blocked, action: '检查网页检索', setting: 'tools' };
    if (chatIssue) return canConfigure && openConfiguration
      ? { reason: chatIssue, action: '模型配置', adjust: () => openConfiguration('models') }
      : { reason: chatIssue };
    if (agent && !agent.ready) return agent.problem
      ? { reason: agent.problem, action: '重新核对', adjust: () => { void agents?.reload(); void agents?.read(selectedId); } }
      : { reason: '正在核对所选智能体…' };
    if (modelReadBusy) return { reason: '正在刷新思考档位…' };
    if (modelReadError) return { reason: '思考档位读取失败，请刷新后再发送。', action: '检查档位', setting: 'answer' };
    if (modelSelectionUnavailable) return { reason: `所选思考档位 ${reasoningLabels[selectedMode]} 当前不可用。`,
      action: '重选档位', setting: 'answer' };
    if (hasFiles && filesDisabled) return { reason: textOnly
      ? '当前模型仅支持文本对话，请移除附件。' : '当前智能体未开放附件读取，请移除附件或切换智能体。' };
    if (!bootstrap?.knowledge_configured && usesKnowledge) return { reason: '知识库未启用，无法使用草稿中的资料。',
      action: '关闭资料检索', adjust: () => setKnowledge({ mode: 'disabled' }) };
    if (textOnly && usesKnowledge) return { reason: '当前模型仅支持文本对话，请关闭资料检索。', action: '调整资料', setting: 'knowledge' };
    if (!useWeb && textOnly && selectedMcp.plugin_ids.length) return { reason: '当前模型仅支持文本对话，请取消本条外部服务。', action: '调整工具', setting: 'tools' };
    if (bootstrap?.knowledge_configured && !knowledgeDisabled && !sourcesReady) {
      if (checkingKnowledge) return { reason: '正在核对所选资料…' };
      return { reason: bootstrap.knowledge_query_available ? '所选资料已过期或当前状态无法核对。' : '资料查询尚未就绪，可关闭检索后提问。',
        action: '检查资料', setting: 'knowledge' };
    }
    if (!useWeb && (!servicesReady || (!draft?.mcp && (!mcpPreferences.loaded || mcpPreferences.loading)))) {
      if (servicesPending || mcpPreferences.loading) return { reason: '正在核对外部服务…' };
      return { reason: mcpPreferences.error && !draft?.mcp ? '无法读取默认外部服务。'
        : '所选外部数据服务当前不可用。', action: '调整工具', setting: 'tools' };
    }
  }
  const issue = !amending && bootstrap && !knowledgeLocked && !rerun
    ? newTaskIssue(Boolean(draft?.files?.length), knowledgeReady, mcpReady) : undefined;
  const retryCommand = input.trim() === '重试' && !draft?.files?.length;

  async function sendMessage(retry = false, selectedOptionText?: string) {
    if (rerun) return;
    await submission.submit(submissionTarget, retry, original => {
      // 卡片提交独立于输入框，失败恢复也不能消费或覆盖另一条问题的草稿。
      const fromCard = original?.fromCard ?? (selectedOptionText !== undefined);
      const inputDraft = fromCard ? null : draft;
      const message = original?.text ?? selectedOptionText ?? input.trim();
      const conversationId = original?.conversationId ?? currentConversation();
      const files = original?.files ?? inputDraft?.files ?? [];
      if ((!message && !files.length) || bootstrap === null
        || sendState !== null || (!retry && pendingMessage)) return;
      const lengthError = messageLengthError(message);
      if (lengthError) { setError(lengthError); return; }
      if (!original && !fromCard && message === '重试' && files.length === 0) {
        setRetryIntent(true);
        if (currentTarget) focusTaskMessage(currentTarget);
        return;
      }
      const web = !fromCard && !amending ? webSelection.web : undefined;
      const interaction: MessageInteraction = fromCard ? defaultIntent : web
        ? { ...newTaskInteraction(webVersion, draft), selected_task_ref: webSelection.target?.task_ref ?? undefined }
        : intent;
      if (!original && interaction.kind === 'new_task') {
        const blocked = newTaskIssue(files.length > 0, knowledgeReadyRef.current, mcpReadyRef.current, fromCard);
        if (blocked) {
          if (fromCard && !issue) setError(blocked.reason);
          return;
        }
      }
      const selectedKnowledge: MessageKnowledge = knowledgeDisabled || knowledge.mode === 'disabled' ? { mode: 'disabled' } : {
          mode: knowledge.mode ?? 'auto',
          ...(knowledge.space_ref ? { space_ref: knowledge.space_ref } : {}),
          ...(knowledge.source_refs?.length ? { source_refs: [...knowledge.source_refs] } : {})
        };
      const selection: MessageSelection = { knowledge: selectedKnowledge,
        agent: web ? { ...agent?.submission, parallel: false } : interaction.kind === 'new_task' ? submissionOptions : undefined,
        mcp: web ? undefined : selectedMcp, modelProfile, interaction, web };
      if (!web && inputDraft?.submittedSelection
        && selectionIdentity(inputDraft.submittedSelection, false) === selectionIdentity(selection, false)) {
        selection.interaction = inputDraft.submittedSelection.interaction;
      }
      const submitted: PendingMessage = original ?? { conversationId, text: message, ...selection, files, fromCard,
        key: inputDraft ? messageDraftKey(inputDraft, selection) : newMessageKey() };
      if (!fromCard) webSelection.consume();
      return { submitted, inputDraft };
    });
  }
  const materialExamples = bootstrap?.capabilities.items.find(item =>
    item.category === 'material' && item.status === 'available')?.example_messages ?? [];
  useEffect(() => {
    // 预填仅交付指定编辑器一次，不覆盖其后的用户输入或未确认提交。
    if (!visible || !example || appliedExampleKey.current === example.key || submission.isRecovering() || sendState || pendingMessage
      || (example.conversationId && (selectedId !== example.conversationId || detail?.conversation_id !== selectedId))) return;
    appliedExampleKey.current = example.key;
    requestPrefill(example.task ? { task: example.task, unresolved: false } : { text: example.text });
  }, [visible, example?.key, selectedId, detail?.conversation_id, recoveredSubmission, sendState, pendingMessage]);
  // 原提交约束新的写入；只读会话导航不依赖消息执行或回执核对是否完成。
  const navigationUnavailable = bootstrap === null || conversationBusy;
  const mutationUnavailable = bootstrap === null || sendState !== null || pendingMessage !== null
    || conversationBusy || recoveredSubmission !== null;
  const backgroundConversationId = originalConversationId();
  const pendingTitle = pendingMessage ? questionTitle(pendingMessage.text) : '';
  const pendingConversationId = pendingMessage?.conversationId;
  const displayTitle = useCallback((conversation: ConversationSummary) =>
    pendingTitle && pendingConversationId === conversation.conversation_id && conversation.message_count === 0
      && (!conversation.title || conversation.title === '新对话') ? pendingTitle : conversation.title || '新对话',
  [pendingConversationId, pendingTitle]);
  const selectedConversation = conversations.find(item => item.conversation_id === selectedId);
  const chatTitle = selectedConversation ? displayTitle(selectedConversation) : selectedId ? '当前对话' : '开始新对话';
  // 草稿和轮询计时不改变目录；仅复用本次组件内输入未变的元素，当前数据、选择与操作可用状态变化立即更新。
  const conversationRows = useMemo(() => conversations.filter(conversation =>
    !historyFilter?.trim() || (conversation.title || '新对话').toLocaleLowerCase().includes(historyFilter.trim().toLocaleLowerCase())
  ).map(conversation => (
    <div className={`conversation-row ${conversation.conversation_id === selectedId ? 'active' : ''}`}
      key={conversation.conversation_id}>
      <button className="conversation-item" aria-current={conversation.conversation_id === selectedId ? 'true' : undefined}
        disabled={navigationUnavailable} onClick={() => {
          if (!visible) onConversationChange?.(conversation.conversation_id, 'push');
          else void selectConversation(conversation.conversation_id);
        }}>
        <Icon name="chat" /><span className="conversation-copy">
          <strong>{displayTitle(conversation)}</strong>
          <small>{formatTime(conversation.updated_at)} · {conversation.message_count} 条消息</small>
        </span>
      </button>
      <button className="control delete-button control--icon control--quiet" hidden={!visible} disabled={mutationUnavailable}
        aria-label="移入回收站" title="移入回收站，7 天内可恢复"
        onClick={() => void deleteConversation(conversation.conversation_id)}><Icon name="trash" /></button>
    </div>
  )), [conversations, selectedId, navigationUnavailable, mutationUnavailable, displayTitle, selectConversation, deleteConversation, historyFilter, visible, onConversationChange]);
  const recoveryStatusText = recoveryStatus === 'failed'
    ? '原提交已失败或中止，可以结束核对后重新填写。'
    : recoveryStatus === 'completed_pending_history'
      ? '服务端已确认助手消息完成，正在读取原会话中的回答和任务记录。'
      : recoveryStatus === 'unknown'
        ? '原提交状态仍未确认，请稍后重新核对。'
        : '正在核对原提交状态…';

  const welcome = agent?.profile && !input && !knowledgeLocked && <AgentWelcome profile={agent.profile}
    preview={agent.choice?.preview} onFill={text => { webSelection.clear(); setInput(text); composerInput.current?.focus(); }} />;
  const home = !selectedId && !requestedConversationId && !detail && !sendState && !pendingMessage && !recoveredSubmission && !recoveryNotice;
  const emptyConversation = selectedId && detail?.conversation_id === selectedId && !detail.messages?.length
    && !detail.messages_has_more && !currentTarget && !knowledgeLocked && !rerun && !recoveryNotice && !error && !amending;
  const staging = emptyConversation && !!draft?.files?.length;
  const draftAttachments = <ChatDraftAttachments files={draft?.files ?? []} client={client} disabled={knowledgeLocked || rerunLoading}
    conversation={bootstrap?.knowledge_configured ? { id: selectedId || undefined, onSaved: uploadQuestionSaved } : undefined}
    onPreview={item => setAttachmentPreview(item.file ? { kind: 'local', file: item.file } : {
      kind: 'attachment', filename: item.filename, conversationId: item.uploaded.conversationId,
      attachmentRef: item.uploaded.attachmentRef })}
    onRemove={key => { setAttachmentPreview(null); selectFiles((draft?.files ?? []).filter(file => file.key !== key)); }}
    onReplace={(key, file) => { setAttachmentPreview(null); replaceFile(key, file); }} />;
  const history = <aside className="panel conversation-panel">
    <nav className="conversation-navigation" aria-label="对话">
      <button className="control control--primary new-chat-button" disabled={navigationUnavailable}
        aria-label="新建对话" aria-keyshortcuts="Alt+N" onClick={openBlankConversation}><Icon name="add" />新建对话</button>
    </nav>
    <section id="conversation-history" className="conversation-history is-open" aria-label="最近对话"
      onBlur={event => {
        if (historyFilter === '' && event.relatedTarget && !event.currentTarget.contains(event.relatedTarget)) setHistoryFilter(null);
      }}>
      <div className="panel-heading">
        <h2>最近对话</h2>
        <button className={`control control--quiet${historyFilter === null ? ' control--icon' : ''}`}
          aria-label={historyFilter === null ? '搜索对话' : '结束搜索'} title={historyFilter === null ? '搜索对话' : '结束搜索'}
          aria-expanded={historyFilter !== null} onClick={() => setHistoryFilter(historyFilter === null ? '' : null)}>
          {historyFilter === null ? <Icon name="search" /> : '完成'}</button>
      </div>
      {historyFilter !== null && <input type="search" autoFocus aria-label="搜索已加载的对话" placeholder="搜索已加载的对话"
        className="field-control" value={historyFilter} onChange={event => setHistoryFilter(event.target.value)}
        onKeyDown={event => { if (event.key === 'Escape') { event.stopPropagation(); setHistoryFilter(null); } }} />}
      <div className="conversation-list">
        {historyUnavailable ? <button type="button" className="control load-more-button"
          onClick={() => void refreshConversations()}>重试读取对话目录</button>
          : !conversations.length && <p className="empty-state">暂无对话</p>}
        {conversations.length > 0 && !conversationRows.length && <p className="empty-state">没有匹配的对话</p>}
        {conversationRows}
        {conversationCursor && <button className="control load-more-button" disabled={conversationPageBusy}
          onClick={() => void loadMoreConversations()}>加载更早会话</button>}
      </div>
    </section>
  </aside>;
  return <section className="chat-domain" hidden={!visible} aria-label="对话工作区">
      {error && !attachmentIssue && <div className="error-banner" role="alert"><span>{typeof error === 'string' ? error : error.message}</span>
        {typeof error === 'object' && error.kind === 'history' && selectedId && <button className="control" disabled={sendState !== null || conversationBusy}
          onClick={() => void selectConversation(selectedId, { preserveKnowledge: true, navigation: 'replace' })}>
          重新读取本次会话
        </button>}
      </div>}
      {diagnosticsError && <div className="notice" role="status">{diagnosticsError} 可在系统日志的运行概况中重新查询。</div>}
      <div className="conversation-workspace">
        {historyHost ? createPortal(history, historyHost) : history}
        {visible && <main className={`panel chat-panel${home ? ' workspace-home' : ''}`}>
          {collaboration && agents.catalog && <CollaborationHub key={client.sessionGeneration + ':' + selectedId}
            client={client} conversationId={selectedId} cards={agents.catalog.items} input={input} selected={agent?.choice}
              mode={agents.catalog.collaboration_mode}
            resources={{ knowledge: bootstrap?.knowledge_configured ? knowledge : undefined, files: draft?.files ?? [],
              mcp: selectedMcp, model: modelProfile }} open={collaborationChat === selectedId}
            onClose={() => setCollaborationChat(null)} onWaiting={setWaitingForUser}
            onCreated={id => {
              setCollaborationChat(id);
              void selectConversation(id, { preserveKnowledge: true, navigation: 'replace' });
              void loadConversations(false);
            }}
            onChanged={groups => {
              if (!selectedId) return;
              const visibleResults = new Set(detail?.messages?.flatMap(message =>
                message.display?.cards?.map(card => card.task_ref + '/' + card.task_round_number) ?? []));
              if (groups.some(group => group.nodes.some(node => node.task_ref
                  && !visibleResults.has(node.task_ref + '/' + (node.round_number ?? 1))))) {
                // 首次派发后标题才会写入，不能永久保留创建时的空白目录项。
                void loadConversations(false);
                void refreshConversation(selectedId).catch(reason => setError(historyError(reason)));
              }
            }}
            onOpen={(task_ref, round_number, question) => {
              if (!question || !focusTaskMessage({ task_ref, round_number })) openTasks(task_ref, round_number);
            }}/>}
          {home && <Greeting name={client.sessionIdentity?.username} />}
          <div className="chat-heading" hidden={home}>
            <h2 title={chatTitle}>{chatTitle}</h2>
            <div className="chat-heading-actions" role="group" aria-label="对话操作">
              {collaboration && selectedId && <button className="control control--quiet" type="button"
                aria-label={waitingForUser ? '多智能体协作，有待办' : '多智能体协作'} disabled={knowledgeLocked || rerunLoading} onClick={() => setCollaborationChat(selectedId)}>
                <Icon name="steps"/>协作{waitingForUser && <span>待办</span>}
              </button>}
              {parallel && selectedId && <ActiveTasks key={selectedId} client={client} conversationId={selectedId}
                limit={bootstrap?.parallel_task_limit ?? 0} accountLimit={bootstrap?.account_task_limit ?? 0}
                disabled={knowledgeLocked || rerunLoading} length={detail?.messages?.length ?? 0}
                retryRequested={retryIntent && input.trim() === '重试'} onOpen={openTasks} onAccepted={taskControlAccepted}
                onShow={task => { if (!focusTaskMessage(task)) openTasks(task.task_ref, task.round_number); }}
                onAmend={task => {
                  chooseIntent({ kind: 'amend_task', task_ref: task.task_ref, round_number: task.round_number }, task.goal);
                  composerInput.current?.focus();
                }} />}
            </div>
          </div>
          <div className="messages" hidden={home} ref={messageViewport} aria-live="polite"
            onScroll={event => {
              onScroll(event.currentTarget);
            }}>
            <div className="chat-reading-column" ref={messageContent}>
              {!detail && <p className="empty-state">{selectedId ? '正在读取当前对话…' : '输入问题，或上传文件并提问。'}</p>}
              {emptyConversation && (staging
                ? <section className="conversation-files">
                  <h3>已添加 {draft.files?.length} 份附件</h3>
                  {draftAttachments}
                </section>
                : welcome || <div className="conversation-start"><h3>开始对话</h3>
                  <p>{filesDisabled ? '在下方输入问题。' : '输入问题，或上传文件并提问。'}</p></div>)}
              {detail?.messages_has_more && detail.next_before_message_id && (
                <button className="control load-more-button messages-load-more" disabled={messagePageBusy} onClick={() => void loadOlderMessages()}>
                  加载更早消息
                </button>
              )}
              {detail?.messages?.map((message) => <MessageView key={`${contentRevision}:${message.message_id}`} message={message}
                client={client} conversationId={selectedId} visible={visible}
                libraryConversation={visible && bootstrap?.knowledge_configured ? { id: selectedId, onSaved: uploadQuestionSaved } : undefined}
                contentRevision={contentRevision} contentGeneration={contentGeneration}
                onOpenTask={openTasks}
                currentTaskRef={detail?.task_control?.current_task?.task_ref} onAgain={task => requestPrefill({ task, unresolved: false })}
                askingAnotherQuestion={pendingQuestion !== null && !answering} onControlAccepted={taskControlAccepted}
                onOpenLogs={onOpenLogs ? () => void inspectMessageDiagnostics(message) : undefined}
                onChooseOption={text => void sendMessage(false, text)}
                choiceDisabled={sendState !== null || pendingMessage !== null || recoveredSubmission !== null} />)}
              {pendingMessage?.conversationId === selectedId && (!pendingMessage.userMessageId
                || !detail?.messages?.some(message => message.message_id === pendingMessage.userMessageId)) && (
                <div className="message user pending">
                  <div className="message-meta"><span>你</span></div>
                  <p className="message-text">{pendingMessage.text}</p>
                  <MessageActions><CopyTextButton text={pendingMessage.text} label="复制问题" /></MessageActions>
                </div>
              )}
              {sendState && pendingMessage?.conversationId === selectedId && (
                <div className="message assistant pending">
                  <TaskProgressStatus submitting />
                </div>
              )}
              {backgroundConversationId && backgroundConversationId !== selectedId && <div className="notice" role="status">
                <p>{sendState ? '另一对话的消息正在处理，可继续浏览会话。' : '另一对话的原提交尚待核对，可继续浏览会话。'}
                  发送新消息前请等待完成或返回原对话核对。</p>
                <button className="control" onClick={() => void selectConversation(backgroundConversationId)}>返回原对话</button>
              </div>}
              {recoveredSubmission?.conversationId === selectedId && <div className="notice" role="status">
                <p>{recoveryStatusText}</p>
                {recoveryReadError && <p>本次只读核对未完成：{recoveryReadError}</p>}
                {recoveryStatus === 'failed'
                  ? <button className="control" onClick={() => clearRecoveredSubmission(recoveredSubmission.key,
                    '已结束原提交核对，请重新填写。')}>
                    结束原提交核对
                  </button>
                  : <>
                    <button className="control" disabled={recoveryStatus === 'checking'} onClick={() => {
                      submission.restartRecovery();
                    }}>
                      只读重新核对原提交
                    </button>
                    {recoveryStatus === 'unknown' && recoveryDeadlineReached && <button className="control" onClick={() => clearRecoveredSubmission(
                      recoveredSubmission.key,
                      '已结束核对。原提交可能仍在执行，可在任务页查看或取消；另提问题请重新填写。',
                      true
                    )}>结束核对，另提新问题</button>}
                  </>}
              </div>}
              {recoveryNotice && <div className="notice" role="status"><p>{recoveryNotice}</p>
                {recoveryTaskTarget && <button className="control" onClick={() => openTasks(recoveryTaskTarget.taskRef)}>查看或取消原任务</button>}
              </div>}
              {pendingMessage?.conversationId === selectedId && !sendState && recoveredSubmission === null && <div className="notice"><p>
                {pendingMessage.completed ? '消息已完成，正在核对原会话中的结果。' : '原消息结果尚未确认，请读取原提交状态。'}</p>
                <button className="control" onClick={() => void sendMessage(true)}>核对并恢复原提交</button></div>}
              <ConversationTaskNotices client={client} conversationId={selectedId} control={detail?.task_control}
                messages={detail?.messages ?? []} visible={visible} retryRequested={!parallel && retryIntent && input.trim() === '重试'}
                onSelectHistory={task => requestPrefill({ task, unresolved: true })} onAccepted={taskControlAccepted}
                onChanged={() => {
                  if (selectedId) void refreshConversation(selectedId).catch(reason => setError(historyError(reason)));
                }} />
            </div>
          </div>
          <ChatComposer home={home} issue={issue} knowledgeLabel={knowledgeLabel} serviceLabel={webSelection.label || serviceLabel}
            mode={modelProfile?.mode} hidden={answering} hideSettings={amending} onDrop={dropFiles} attachments={<>
          {textOnly && !amending && !answering && !issue && <p className="composer-notice">
            当前模型仅支持文本对话。可粘贴文字提问，智能体也无法读取附件、检索资料或调用工具。
          </p>}
          {filesDisabled && !textOnly && !issue && <div className="composer-notice">当前智能体未开放附件读取。</div>}
          {attachmentIssue && <div className="attachment-issue chat-reading-column" role="alert">
            <strong>{attachmentIssue.filename ? `附件未上传 · ${attachmentIssue.filename}` : '无法添加附件'}</strong>
            <p>{attachmentIssue.message}</p>
            {attachmentIssue.trace && <details><summary>查看追踪号</summary><code>{attachmentIssue.trace}</code></details>}
          </div>}
          {pendingQuestion && <div className="chat-followup-navigation">
            <div className="chat-followup-actions chat-reading-column">
              <button className="control control--quiet" type="button" onClick={showQuestion}>
                {answering ? '查看追问' : '返回追问'}
              </button>
              {answering && <button className="control control--quiet" type="button" onClick={chooseNewGoal}>结束当前任务并另问</button>}
            </div>
          </div>}
          {rerun && <div className="composer-notice rerun-notice">
            <span role={rerun.error ? 'alert' : 'status'}>
              {rerun.error ? `未能读取原任务资料。${rerun.error}` : '正在读取原任务资料…'}</span>
            {rerun.error && <button type="button" className="control control--quiet" onClick={() => void selectRelatedGoal(rerun.task)}>
              重新读取</button>}
            <button type="button" className="control control--quiet" onClick={cancelRerun}>取消</button>
          </div>}
          {!answering && <>
            {!draft?.needsWebChoice && (currentTarget || amending) && <div className="composer-notice chat-reading-column composer-intent">
              {amending && <span><strong>补充到当前任务</strong>{draft?.amendGoal ? ' · ' + draft.amendGoal
                : currentTarget?.task_ref === intent.task_ref && ` · ${currentTarget.goal}`}</span>}
              {intent.kind === 'new_task' && intent.selected_task_ref && <span>发送后将结束所选任务并开始新问题。</span>}
              {(!currentTarget || intent.kind !== 'new_task' || intent.selected_task_ref !== currentTarget.task_ref)
                && <button type="button" className="control control--quiet" onClick={chooseNewGoal}>
                  {currentTarget ? '结束当前任务并另问' : '改为新问题'}</button>}
              {canAmend && (!amending || intent.round_number !== currentTarget.round_number
                || intent.task_ref !== currentTarget.task_ref) && <button type="button" className="control control--quiet"
                  onClick={() => chooseIntent({ kind: 'amend_task', task_ref: currentTarget.task_ref,
                    round_number: currentTarget.round_number })}>补充到当前任务</button>}
            </div>}
            {draft?.originTaskRef && !rerun && <p className="composer-notice">已填入原任务目标。发送前可调整附件、资料和工具。</p>}
            {!staging && draftAttachments}</>}</>}
            answerSettings={<>
              <div className="model-profile-picker">
                {modelCatalog?.available || modelSelectionUnavailable ? <>
                  <label htmlFor="composer-model-profile">新任务思考档位</label>
                  <select id="composer-model-profile" className="field-control" aria-label="新任务思考档位" value={modelSelectionUnavailable ? 'unavailable' : effectiveMode ?? ''}
                    disabled={knowledgeLocked || rerunLoading || modelReadBusy}
                    onChange={event => {
                      if (modelCatalog?.available === false && event.target.value === '') { setChoice(null); return; }
                      const mode = modelCatalog?.profiles?.find(item => item.generation.mode === event.target.value)?.generation.mode;
                      if (mode && modelCatalog?.model_ref) setChoice({ model_ref: modelCatalog.model_ref, mode });
                    }}>{modelSelectionUnavailable && <option value="unavailable" disabled>{reasoningLabels[selectedMode]}（当前不可用）</option>}
                    {modelCatalog?.available === false && <option value="">使用当前模型配置</option>}
                    {modelCatalog?.profiles?.map(profile => <option key={profile.generation.mode} value={profile.generation.mode}>
                      {reasoningLabels[profile.generation.mode]}{profile.generation.mode === modelCatalog?.default_mode ? '（默认）' : ''}
                    </option>)}</select>
                </> : <span>{modelReadBusy ? '正在读取思考档位…' : modelReadError ? '未能读取思考档位' : '暂无可选的思考档位'}</span>}
                <HelpPopover label="思考档位说明">
                  <p>默认模型由平台管理员设置。模型支持时，可为新任务选择思考档位。</p>
                  {modelCatalog?.revision != null && <p>配置修订 {modelCatalog.revision}</p>}
                </HelpPopover>
                <button type="button" className="control control--quiet" disabled={knowledgeLocked || rerunLoading || modelReadBusy}
                  onClick={() => void refreshModelProfiles()}>刷新档位</button>
              </div>
              {modelReadError && <p role="alert">{modelReadError}</p>}
            </>}
            toolSettings={open => <>{webSelection.settings}
              <McpSelection key={selectedId} visible={open && !draft?.needsWebChoice} client={client} allowedIds={allowedMcp} ids={selectedMcp.plugin_ids}
              disabled={knowledgeLocked || rerunLoading || Boolean(draft?.needsWebChoice)} preferences={mcpPreferences} usesDefaults={!draft?.mcp}
              onConfigure={canConfigure && openConfiguration ? () => openConfiguration('mcp-tools') : undefined}
              onChange={chooseMcp} onUseNone={chooseNoMcp} onReady={reportMcpReadiness} /></>}
            knowledgeSettings={open => <>
              {knowledgeDisabled ? <p className="message-files">当前智能体已关闭知识检索。</p>
                : bootstrap?.knowledge_configured
                  ? <MessageFiles key={selectedId} client={client} conversationId={selectedId} settingsOpen={open}
                    value={knowledge} onChange={setKnowledge} restricted={knowledgeRestricted} hasStagedFiles={Boolean(draft?.files?.length)}
                    onSelectionReadinessChange={reportKnowledgeReadiness}
                    queryAvailable={bootstrap.knowledge_query_available === true}
                    disabled={knowledgeLocked || rerunLoading} openLibrary={() => openLibrary('sources')}
                    examples={materialExamples} onFillExample={text => requestPrefill({ text })} />
                  : <><p>知识库未启用。{!filesDisabled && !chatIssue && '可将附件添加到本条消息。'}
                    {canConfigure ? '请在文件库查看启用说明。' : '如需长期保存资料，请联系平台管理员。'}</p>
                    <button type="button" className="control control--quiet" onClick={() => openLibrary('sources')}>文件库</button></>}
            </>}>
            <textarea ref={composerInput} className="field-control composer-text" aria-label="输入问题" value={input}
              onChange={event => setInput(event.target.value)} onKeyDown={submitOnEnter} onPaste={pasteFiles} rows={3}
              placeholder={amending ? "补充要求或添加原件，Enter 发送" : textOnly ? "输入问题，仅支持文本对话…" : filesDisabled || chatIssue ? "输入问题…" : home ? "输入问题，或拖入文件和图片…" : detail?.messages?.length ? "继续追问…" : "输入问题…"}
              title="Enter 发送，Shift + Enter 换行"
              disabled={sendState !== null || pendingMessage !== null || recoveredSubmission !== null || rerunLoading} />
            {agents?.enabled && !amending && <AgentSelector agents={agents} selected={agent?.choice}
              onCollaborate={collaboration && (selectedId || agents.catalog?.collaboration_mode !== 'paused')
                ? () => setCollaborationChat(selectedId) : undefined}
              unavailable={agent?.unavailable} onSelect={selectAgent} disabled={agent?.busy || knowledgeLocked || rerunLoading} />}
            <div className="composer-submit-actions">
              <ChatAttachmentActions key={selectedId} client={client} files={draft?.files ?? []}
                conversation={{ id: selectedId || undefined, options: { ...submissionOptions, model_profile: modelProfile, mcp: selectedMcp,
                  interaction: intent.kind === 'new_task' ? intent : undefined },
                  onSaved: uploadQuestionSaved }} question={input} spaceRef={knowledge.space_ref ?? undefined}
                disabled={filesDisabled || knowledgeLocked || rerunLoading} questionReady={mcpReady && agent?.ready !== false}
                libraryAvailable={Boolean(!draft?.needsWebChoice && !amending && bootstrap?.knowledge_configured)} onAdd={addFiles} />
              <button className="control control--primary send-button" aria-describedby={issue && !answering ? 'chat-send-issue' : undefined}
                title={amending ? "发送补充" : "发送（Enter）"} disabled={bootstrap === null || (!input.trim() && !draft?.files?.length)
                || (Boolean(issue) && !retryCommand)
                || sendState !== null || pendingMessage !== null || recoveredSubmission !== null || Boolean(rerun)} onClick={() => void sendMessage()}>
                <span className={amending ? undefined : 'visually-hidden'}>{amending ? '发送补充' : '发送'}</span><Icon name="send" />
              </button>
            </div>
          </ChatComposer>
          {replaceTarget && <dialog className="confirmation-dialog" ref={replaceDialog} aria-label="替换当前草稿"
            onCancel={event => { event.preventDefault(); closeReplacement(); }}>
            <h2>替换当前草稿？</h2>
            <p>{'task' in replaceTarget && !replaceTarget.unresolved
              ? '将用原任务的目标、附件、资料和外部服务替换这份草稿。确认后仍需手动发送。'
              : '将替换已输入的文字，保留附件、资料和外部服务。确认后仍需手动发送。'}</p>
            <div className="toolbar">
              <button type="button" autoFocus className="control" onClick={closeReplacement}>保留草稿</button>
              <button type="button" className="control control--danger" onClick={() => {
                closeReplacement(); applyPrefill(replaceTarget);
              }}>替换草稿</button>
            </div>
          </dialog>}
          {home && welcome}
          {home && openAgents && <HomeSections textOnly={textOnly} client={client} agents={agents} openAgents={openAgents} openTasks={openTasks}
            disabled={agent?.busy || knowledgeLocked || rerunLoading} onSelect={selectAgent} />}
          {attachmentPreview && <AttachmentPreview client={client} source={attachmentPreview} onClose={() => setAttachmentPreview(null)} />}
        </main>}
      </div>
    </section>;
}
function MessageView({ message, client, conversationId, visible, libraryConversation, onOpenLogs, onChooseOption, onOpenTask,
  choiceDisabled, contentRevision, contentGeneration, currentTaskRef, askingAnotherQuestion, onControlAccepted, onAgain }: {
  message: ConversationMessage; client: BusinessWorkbenchApiClient; conversationId: string; visible: boolean;
  libraryConversation?: import('../knowledge/uploadActivity').UploadConversation;
  contentRevision: number; contentGeneration: RefObject<number>;
  onOpenLogs?: () => void;
  onChooseOption: (text: string) => void;
  choiceDisabled: boolean;
  onOpenTask: (taskRef: string, roundNumber?: number) => void;
  currentTaskRef?: string; askingAnotherQuestion: boolean; onControlAccepted: () => void; onAgain: (task: TaskControlTarget) => void;
}) {
  const [citations, setCitations] = useState<ConversationCitations | null>(null);
  const [citationToOpen, setCitationToOpen] = useState<{ number: number; revision: number; entry?: HTMLElement } | null>(null);
  const [attachmentPreview, setAttachmentPreview] = useState<AttachmentPreviewSource | null>(null);
  const messageElement = useRef<HTMLElement>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const current = useRef(true);
  const revision = useRef(0);
  const citationRead = useRef<number | null>(null);
  const readingKey = `message:${conversationId}:${message.message_id}`;
  const returning = usePreviewReturnTarget(readingKey);
  const text = message.text ?? '';
  const timestamp = formatProjectTime(message.created_at, { fallback: '时间未知', precision: 'second' });
  const copyOptions = useMemo(() => message.role === 'assistant'
    ? answerCopyOptions(text, citations?.citations ?? [], []) : undefined, [message.role, text, citations]);
  const [identity, setIdentity] = useState<AgentIdentity | null>(null);
  const lastTaskCard = message.display?.cards?.filter(card => card.task_ref && card.task_round_number).at(-1);
  const usesTaskResult = Boolean(lastTaskCard);
  const taskRefs = (message.display?.cards ?? []).map(card => card.task_ref ?? '').join('\n');
  // 同一消息的对象重建不关闭已读引用；内容、任务身份变化以及父级授权清理仍使旧读取失效。
  useEffect(() => {
    revision.current += 1;
    current.current = true; setCitations(null); setCitationToOpen(null); setAttachmentPreview(null); setError(''); setBusy(false);
    return () => { current.current = false; revision.current += 1; };
  }, [client, conversationId, message.message_id, message.text, message.citation_count,
    message.finish_reason, message.task_count, taskRefs]);
  async function readCitations(openCitation?: number, entry?: HTMLElement) {
    if (openCitation !== undefined && citationRead.current === revision.current) {
      setCitationToOpen({ number: openCitation, revision: revision.current, entry }); return;
    }
    const selectedRevision = ++revision.current;
    citationRead.current = selectedRevision;
    const isCurrent = () => current.current && selectedRevision === revision.current
      && contentGeneration.current === contentRevision && !document.hidden;
    setBusy(true); setError(''); setCitations(null);
    setCitationToOpen(openCitation === undefined ? null : { number: openCitation, revision: selectedRevision, entry });
    try {
      const result = await client.citations(conversationId, message.message_id);
      if (isCurrent()) setCitations(result);
    } catch (reason) { if (isCurrent()) setError(publicError(reason)); }
    finally {
      if (citationRead.current === selectedRevision) citationRead.current = null;
      if (isCurrent()) setBusy(false);
    }
  }
  useEffect(() => {
    if (citationToOpen === null || !citations) return;
    setCitationToOpen(null);
    if (current.current && citationToOpen.revision === revision.current
      && contentGeneration.current === contentRevision && !document.hidden)
      revealCitation(messageElement.current, citationToOpen.number, citationToOpen.entry);
  }, [citations, citationToOpen, contentGeneration, contentRevision]);
  useEffect(() => {
    if (returning && !usesTaskResult && message.citation_count > 0) void readCitations();
  }, [returning, usesTaskResult, conversationId, message.message_id]);
  if (message.reply_to_question && !message.display?.attachments?.length) return <article className="message question-reply-link" data-reading-key={readingKey}>
    <button className="control" onClick={() => onOpenTask(message.reply_to_question!.task_ref, message.reply_to_question!.round_number)}>
      已回答第 {message.reply_to_question.round_number} 轮追问 · 查看任务
    </button>
  </article>;
  return (
    <article ref={messageElement} data-reading-key={readingKey} className={`message ${message.role}`}>
      <header className="message-meta">
        {message.role === 'assistant' && <span className="message-assistant-icon"><Icon name="workbench" /></span>}
        <span className="message-author">{message.role === 'user' ? '你' : identity
          ? <AgentByline agent={identity}/> : '智能助手'}</span>
        <time dateTime={message.created_at} title={timestamp} aria-label={timestamp}>{formatChatTime(message.created_at)}</time>
      </header>
      {message.reply_to_question && <button className="control" onClick={() =>
        onOpenTask(message.reply_to_question!.task_ref, message.reply_to_question!.round_number)}>
        查看第 {message.reply_to_question.round_number} 轮的补件问题</button>}
      <div className={message.role === 'user' ? 'message-user-content' : undefined}>
      {!usesTaskResult
        && (message.role === 'assistant' ? <MarkdownText text={text}
          citationNumbers={Array.from({ length: citations?.citations.length ?? message.citation_count }, (_, index) => index + 1)}
          wholeTextCopyMatchesSource={Boolean(text)}
          onCitation={(number, entry) => { if (citations) revealCitation(messageElement.current, number, entry);
            else void readCitations(number, entry); }} /> : text && <p className="message-text">{text}</p>)}
      {Boolean(message.display?.attachments?.length) && <div className="message-attachments" aria-label="消息附件">
        {message.display!.attachments!.map(file => <AttachmentFileCard key={file.attachment_ref} filename={file.filename}
          onOpen={() => setAttachmentPreview({ kind: 'attachment', conversationId, attachmentRef: file.attachment_ref, filename: file.filename })}>
          <a className="control control--quiet" download={file.filename} href={client.attachmentDownloadPath(conversationId, file.attachment_ref)}>下载</a>
          {libraryConversation && <ChatUploadButton client={client} conversation={libraryConversation}
            disabled={choiceDisabled} attachment={file} />}
        </AttachmentFileCard>)}
      </div>}
      </div>
      {attachmentPreview && <AttachmentPreview client={client} source={attachmentPreview} onClose={() => setAttachmentPreview(null)} />}
      {message.display?.cards?.map((card) => <CardView key={card.card_ref} card={card}
        messageId={message.message_id}
        client={client} visible={visible} onOpenTask={onOpenTask}
        currentTaskRef={currentTaskRef} askingAnotherQuestion={askingAnotherQuestion} onControlAccepted={onControlAccepted} onAgain={onAgain}
        onAgent={card === lastTaskCard ? setIdentity : undefined}
        onOpenLogs={message.role === 'assistant' && card === lastTaskCard ? onOpenLogs : undefined}
        onChooseOption={onChooseOption}
        choiceDisabled={choiceDisabled} />)}
      {error && <p className="error-banner" role="alert">{error}</p>}
      {!usesTaskResult && citations && <SourceCitations citations={citations.citations} presentations={citations.citation_presentations}
        client={client} conversationId={conversationId} onAccessInvalidated={() => void readCitations()}
        attachmentUrl={ref => client.attachmentDownloadPath(conversationId, ref)} />}
      {!usesTaskResult && <MessageActions secondary={<>
        <FeedbackReferenceButton client={client} conversationId={conversationId} messageId={message.message_id} />
        {message.role === 'assistant' && onOpenLogs && <button className="control" onClick={onOpenLogs}>查看本条诊断</button>}
      </>}>
        {text && <CopyTextButton text={text} label={message.role === 'user' ? '复制问题' : '复制回答'}
          options={copyOptions} />}
        {message.citation_count > 0 && <button className="control" disabled={busy} onClick={() => void readCitations()}>{busy ? '核对阅读权限…' : `查看 ${message.citation_count} 处引用`}</button>}
      </MessageActions>}
    </article>
  );
}

function CardView({ card, client, visible, onAgent, onOpenTask, onChooseOption, choiceDisabled, messageId, onOpenLogs,
  currentTaskRef, askingAnotherQuestion, onControlAccepted, onAgain }: {
  onAgent?: (agent: AgentIdentity | null) => void;
  card: DisplayCard; onChooseOption: (text: string) => void;
  client: BusinessWorkbenchApiClient; visible: boolean; onOpenTask: (taskRef: string, roundNumber?: number) => void;
  choiceDisabled: boolean;
  messageId?: string;
  onOpenLogs?: () => void;
  currentTaskRef?: string; askingAnotherQuestion?: boolean; onControlAccepted?: () => void; onAgain?: (task: TaskControlTarget) => void;
}) {
  const rows = card.rows ?? [];
  const columns = Array.from(new Set(rows.flatMap((row) => Object.keys(row))));
  if (card.task_ref && card.task_round_number) return <TaskMessage onAgent={onAgent} client={client} taskRef={card.task_ref} roundNumber={card.task_round_number}
      messageId={messageId}
      canRetry={currentTaskRef === card.task_ref} replyEnabled={!askingAnotherQuestion || currentTaskRef !== card.task_ref}
      onControlAccepted={onControlAccepted} onAgain={onAgain}
      visible={visible} onOpen={onOpenTask} onOpenLogs={onOpenLogs}>
    {(rows.length > 0 || Boolean(card.actions?.length)) && <CardView card={{ ...card, task_ref: null, task_round_number: null }}
      client={client} visible={visible} onOpenTask={onOpenTask} onChooseOption={onChooseOption}
      choiceDisabled={choiceDisabled} />}
  </TaskMessage>;
  return (
    <section className="result-card">
      <p className="card-label">结果详情</p>
      <h3>{card.title}</h3>
      <p>{card.text}</p>
      {columns.length > 0 && (
        <div className="table-wrap"><table><thead><tr>{columns.map((column) => <th key={column}>{column}</th>)}</tr></thead>
          <tbody>{rows.map((row, index) => <tr key={index}>{columns.map((column) => <td key={column}>{String(row[column] ?? '')}</td>)}</tr>)}</tbody>
        </table></div>
      )}
      {card.actions && card.actions.length > 0 && <div className="result-actions">
        {card.actions.map(action => <button className="control" key={action.action_ref}
          disabled={choiceDisabled}
          title={action.description} onClick={() => onChooseOption(action.submit_text)}>{action.label}</button>)}
      </div>}
    </section>
  );
}
function formatTime(value: string | undefined): string {
  return formatProjectTime(value, { fallback: '时间未知', compact: true });
}
