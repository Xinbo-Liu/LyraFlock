# 工作台前端

用户在工作台前端选择和编辑智能体、发送消息、安排协作、跟踪任务或管理站点。任务由服务端接收和执行。初次使用请看[用户指南](../docs/getting_started.md)，准备开发环境请从[第一次修改](../docs/development/first_change.md)开始。

**智能体与协作界面**　选择智能体时，请查看[广场与版本选择](src/agents/AgentDirectory.tsx)。管理智能体时，请查看[编辑、试用与发布](src/agents/AgentEditorPanel.tsx)。要追踪一次协作，先看[入口与分工](src/collaboration/CollaborationHub.tsx)，再根据用户的选择查看[计划表单](src/collaboration/AutoPlanForm.tsx)或[手动步骤](src/collaboration/StepEditor.tsx)。提交之后，各个分支的操作记录见[协作记录](src/collaboration/GroupBoard.tsx)。

## 按改动找入口

| 想修改什么           | 从哪里看                                                                                     |
|----------------------|----------------------------------------------------------------------------------------------|
| 页面入口与导航       | [应用入口](src/App.tsx)、[工作台框架](src/shell/)、[共享样式](src/styles.css)                |
| 消息、附件与任务进度 | [会话页面](src/chat/ConversationPage.tsx)、[任务组件](src/tasks/)                            |
| 点击引用后的原文定位 | [位置校验](src/knowledge/sourceLocation.ts)、[附件预览](src/materials/AttachmentPreview.tsx) |
| 账号与组织管理       | [管理页面](src/admin/)、[同源接口](src/api/)                                                 |

前端按服务端返回的可用动作显示操作。打开旧引用时仍须核对当前权限。更改接口请同步[工作台契约](../contracts/README.md)，不要直接改生成的类型文件。

## 验证改动

准备好依赖后，在本目录运行相关测试。例如修改原文定位时，先检查位置计算和预览组件。

```sh
npm test -- src/knowledge/sourceLocation.test.ts src/materials/AttachmentPreview.test.tsx
```

交付前执行 `npm test` 和 `npm run build`。构建会检查接口类型和 TypeScript，再生成站点及制品清单。安装材料见[制备工作台安装包](../docs/development/workbench_package.md)。

[项目首页](../README.md) · [工作台操作说明](../src/business_workbench/interaction.md)

<!-- BEGIN GENERATED: scripts.docs.sync_repository_responsibilities -->
<!-- GENERATED BODY: repository-responsibilities/v2; DO NOT EDIT -->
> 目录与职责取自当前仓库文件，链接指向对应实现或说明。

<details>
<summary>展开目录与文件职责</summary>

- **[assets/](assets)**
  - [document-frame.html](assets/document-frame.html) — Word 原文的独立样式容器，由当前账户页面通过专用端口提供原文件。
- **[scripts/](scripts)**
  - [sync-openapi-types.mjs](scripts/sync-openapi-types.mjs) — 从业务工作台 OpenAPI 确定性生成 TypeScript Schema 与运行调用契约，并在 --check 模式拒绝漂移。
  - [write-frontend-build-manifest.mjs](scripts/write-frontend-build-manifest.mjs) — 在 Vite 构建前后核对源码身份，再为静态文件闭包生成清单。
- **[src/](src)**
  - **[admin/](src/admin)**
    - [BuildConfirmation.test.tsx](src/admin/BuildConfirmation.test.tsx) — 构建与开发评测解耦；确认仍携带服务端选定的原来源版本。
    - [BuildConfirmation.tsx](src/admin/BuildConfirmation.tsx) — 按文档诊断范围核对不可变来源版本；整空间发布由发布工作区负责。
    - [publication.test-support.ts](src/admin/publication.test-support.ts) — 发布页面的确定性服务端替身；只模拟 HTTP 数据边界，页面使用实际观察器和工作区。
    - [PublicationProgress.tsx](src/admin/PublicationProgress.tsx) — 发布阶段、已受理子操作和停止边界共用同一业务投影。
    - [SpaceRelease.css](src/admin/SpaceRelease.css) — 空间发布页布局；常规视口在资料区滚动，短视口交由文档滚动。
    - [SpaceRelease.test.tsx](src/admin/SpaceRelease.test.tsx) — 验证发布工作区的版本预览与编辑提交边界。
    - [SpaceRelease.tsx](src/admin/SpaceRelease.tsx) — 发布工作区保留资料上下文，草稿和确认范围由服务端持久化。
    - [UsageBuildPreparation.tsx](src/admin/UsageBuildPreparation.tsx) — 按空间受众组合使用条件与文档诊断构建；正式发布由发布工作区负责。
    - [UseConditions.test.tsx](src/admin/UseConditions.test.tsx) — 使用期限在不同浏览器本地时区下按同一上海时间提交。
    - [UseConditions.tsx](src/admin/UseConditions.tsx) — 展示资料使用条件：组织空间管理默认规则与例外，公共资料沿用上传依据。
    - [usePublicationWorkspace.ts](src/admin/usePublicationWorkspace.ts) — 发布工作区只保存编辑与原请求身份；流程推进和完成判断均由服务端负责。
    - [useUsagePreparation.test.tsx](src/admin/useUsagePreparation.test.tsx) — 文档诊断构建准备时应用默认规则；批次结果、例外和页面生命周期共同决定后续读取。
    - [useUsagePreparation.ts](src/admin/useUsagePreparation.ts) — 文档诊断构建和独立使用规则共用准备逻辑；管理命令身份与未知结果由资料工作台保存。
  - **[agents/](src/agents)**
    - [AgentBindings.tsx](src/agents/AgentBindings.tsx) — 绑定范围只收窄实际使用者的权限。保留目录内已失效的引用，避免编辑时静默扩大范围。
    - [AgentByline.tsx](src/agents/AgentByline.tsx) — 已受理的任务使用历史身份，避免选中下一位助手后误标旧消息。
    - [AgentDirectory.css](src/agents/AgentDirectory.css) — 目录和编辑器沿用首页的内容宽度、图标与色阶。
    - [AgentDirectory.tsx](src/agents/AgentDirectory.tsx) — 首页和广场共用发布目录，预览入口仅出现在管理页。
    - [AgentEditorPanel.tsx](src/agents/AgentEditorPanel.tsx) — 智能体工作区。编辑、试用和发布总是显式指向服务端返回的版本。
    - [useAgentWorkspace.ts](src/agents/useAgentWorkspace.ts) — 账号代际限定目录和选择。未发送的首页选择仅在内存，已创建的对话使用服务端修订。
  - **[api/](src/api)**
    - [attachmentFiles.ts](src/api/attachmentFiles.ts) — 共用文件格式映射，按会话和知识库各自的原名、容量规则核对待上传文件。
    - [client.knowledge.test.ts](src/api/client.knowledge.test.ts) — 知识请求沿真实登录主体分区；取消读取不依赖业务调用方猜测请求路径。
    - [client.test.ts](src/api/client.test.ts) — 验证会话响应隔离、当前错误传播和事件帧解析。
    - [client.ts](src/api/client.ts) — 使用 OpenAPI 合同调用同源 API；成功、失败和会话清理均核对原请求的会话代次。
    - [client.upload.test.ts](src/api/client.upload.test.ts) — 以可控 XHR 事件验证真实字节进度、接收确认与共用的会话及错误保护。
    - [contract.generated.ts](src/api/contract.generated.ts) — 根据工作台 OpenAPI 生成的 TypeScript 接口类型与路径方法定义，供页面编译和接口检查使用。
    - [knowledgeClient.ts](src/api/knowledgeClient.ts) — 资料页面消费的客户端能力；同一工作台客户端继续持有认证会话和请求实现。
    - [responseErrors.ts](src/api/responseErrors.ts) — 解析工作台 HTTP 错误回执，保留诊断引用、字段提示及提交状态。
    - [schema.generated.ts](src/api/schema.generated.ts) — 根据工作台 OpenAPI 生成的 TypeScript 接口类型与路径方法定义，供页面编译和接口检查使用。
  - **[chat/](src/chat)**
    - [ActiveTasks.css](src/chat/ActiveTasks.css) — 列表展开时占用受限的标题区，不覆盖输入框或回答卡片。
    - [ActiveTasks.test.tsx](src/chat/ActiveTasks.test.tsx) — 单个对话多任务时，仅向使用者明确选定的目标发送补充。
    - [ActiveTasks.tsx](src/chat/ActiveTasks.tsx) — 活动任务按会话读取安全摘要。单项操作复用任务卡的修订、幂等和回执核对。
    - [ChatAttachments.tsx](src/chat/ChatAttachments.tsx) — 消息草稿和附件菜单共用本地文件；只有显式入库动作才选择知识空间。
    - [ChatComposer.tsx](src/chat/ChatComposer.tsx) — 管理对话输入区的尺寸和设置浮层，保存用户选择的高度与收起状态。
    - [ChatUploadButton.tsx](src/chat/ChatUploadButton.tsx) — 从当前对话选择有上传权限的空间，文件交给共用上传面板。
    - [conversationErrors.ts](src/chat/conversationErrors.ts) — 保留工作台错误的公开信息和追踪标识，区分历史与附件反馈。
    - [ConversationPage.css](src/chat/ConversationPage.css) — 聊天管理会话目录、连续问答阅读列与可调输入区，并约束短窗口中的应用壳高度。
    - [ConversationPage.details.test.tsx](src/chat/ConversationPage.details.test.tsx) — 会话详情不依赖诊断完成；切换、引用展开及授权变化拒绝过期响应。
    - [ConversationPage.knowledge.test.tsx](src/chat/ConversationPage.knowledge.test.tsx) — 验证首页和各会话的草稿相互独立，协作后返回首页仍按最新选择发送。
    - [ConversationPage.tsx](src/chat/ConversationPage.tsx) — 组织聊天界面、输入选择和工作区导航。
    - [ConversationTaskNotices.tsx](src/chat/ConversationTaskNotices.tsx) — 原消息承载任务操作；消息窗口未覆盖任务时，保留状态与恢复入口。
    - [conversationWindow.ts](src/chat/conversationWindow.ts) — 会话目录按服务端排序边界恢复已读窗口；已删除的末项不能触发全目录扫描。
    - [McpSelection.tsx](src/chat/McpSelection.tsx) — 个人默认与本条选择分别保存；目录读取不握手，发送时仍由任务核验服务准入。
    - [MessageFiles.test.tsx](src/chat/MessageFiles.test.tsx) — 验证文档搜索、选择与撤销、智能体范围提示，以及目录版本和权限变化后的核对。
    - [MessageFiles.tsx](src/chat/MessageFiles.tsx) — 选择聊天资料或配置智能体绑定范围，核对已选文档的可用性并说明空选择的含义。
    - [messageSubmissionRecovery.ts](src/chat/messageSubmissionRecovery.ts) — 当前标签页仅保存未知 Chat 交接的账户、会话和幂等身份，不保存正文或服务端内容。
    - [useConversationHistory.ts](src/chat/useConversationHistory.ts) — 会话目录与选中会话的取消、分页、窗口恢复及跨标签页变更。
    - [useMessageSubmission.ts](src/chat/useMessageSubmission.ts) — 按会话管理输入草稿和资料选择，跟踪附件回执并按原请求键核对未确认的提交。
    - [WebSelection.test.tsx](src/chat/WebSelection.test.tsx) — 每次授权只覆盖原主体、资料和前台目标，站点变化不能提升授权范围。
    - [WebSelection.tsx](src/chat/WebSelection.tsx) — 联网选择只在当前输入区有效，不存为个人偏好，也不跟随会话或预填草稿。
    - [WorkspaceHome.css](src/chat/WorkspaceHome.css) — 首页与目录共用智能体标志。输入与导航的交互由各自组件管理。
    - [WorkspaceHome.tsx](src/chat/WorkspaceHome.tsx) — 空白对话首页。导航切换和身份失效时丢弃尚未返回的任务列表。
  - **[collaboration/](src/collaboration)**
    - [AutoPlanForm.tsx](src/collaboration/AutoPlanForm.tsx) — 设置自动协作候选人、必要输入、手工前置步骤和执行前预览。
    - [Collaboration.css](src/collaboration/Collaboration.css) — 手动分工、自动规划与分支进度共用的对话框布局及小屏控件。
    - [CollaborationHub.test.tsx](src/collaboration/CollaborationHub.test.tsx) — 验证协作组的受理、决策与失效处理，不允许旧状态覆盖当前会话。
    - [CollaborationHub.tsx](src/collaboration/CollaborationHub.tsx) — 按当前账号和会话管理协作草稿、预览、受理和分支操作。
    - [GroupBoard.tsx](src/collaboration/GroupBoard.tsx) — 展示依赖状态、采用的结果和缺项，只向用户提供服务端允许的操作。
    - [plan.ts](src/collaboration/plan.ts) — 将前端协作草稿转换成有界的请求，保存用户明确勾选的材料和依赖。
    - [StepEditor.tsx](src/collaboration/StepEditor.tsx) — 编辑单个协作步骤的分工、原件、能力范围和前置输入。
    - [useGroups.ts](src/collaboration/useGroups.ts) — 按会话订阅协作记录，合并多窗口通知与定时读取，忽略过期回包。
  - **[diagnostics/](src/diagnostics)**
    - [AuthorizationMetrics.tsx](src/diagnostics/AuthorizationMetrics.tsx) — 展示各阶段累计计量；无资料操作成功时只呈现身份核验摘要。
    - [RuntimeCenter.css](src/diagnostics/RuntimeCenter.css) — 运行概况的摘要、日志筛选与时间线布局；输入和按钮外观由共享控件定义。
    - [RuntimeCenter.test.tsx](src/diagnostics/RuntimeCenter.test.tsx) — 隐藏页面中断跟随，恢复沿用游标；回收游标停止重试而不重复扫描历史。
    - [RuntimeCenter.tsx](src/diagnostics/RuntimeCenter.tsx) — 运行概况与安全日志时间线；只在当前可见页面按游标跟随，业务恢复回到原操作详情。
    - [RuntimeComponents.css](src/diagnostics/RuntimeComponents.css) — 服务卡片按行对齐摘要，单列内的明细可随内容换行。
    - [RuntimeComponents.tsx](src/diagnostics/RuntimeComponents.tsx) — 按摘要高度排列容器和宿主任务卡片，展示运行快照与可展开的明细。
  - **[evaluation/](src/evaluation)**
    - [EvaluationDefinitions.test.tsx](src/evaluation/EvaluationDefinitions.test.tsx) — 目录状态变化不能吞掉受理结果，离开文件库后迟到响应不能恢复旧选择。
    - [EvaluationDefinitions.tsx](src/evaluation/EvaluationDefinitions.tsx) — 按题集与修订读取评测标准；已确认版只读，当前草稿可核对并确认。
    - [EvaluationResult.tsx](src/evaluation/EvaluationResult.tsx) — 题目与评阅共用状态和原因说明，展开后可核对原始代码。
    - [EvaluationReview.test.tsx](src/evaluation/EvaluationReview.test.tsx) — 具名评阅的原请求对账，以及正文失效后迟到响应不能重新显示内容。
    - [EvaluationReview.tsx](src/evaluation/EvaluationReview.tsx) — 文件库内按需读取原评测；具名评阅接续持久结果，不重新占用模型或容器。
    - [EvaluationSampleEditor.tsx](src/evaluation/EvaluationSampleEditor.tsx) — 按当前空间能力查看或修改问题、事实和完整数值；正文授权失效由外层清除内容。
  - **[knowledge/](src/knowledge/README.md)** — 知识工作台
  - **[materials/](src/materials)**
    - [AnalysisResult.tsx](src/materials/AnalysisResult.tsx) — 将解析器实际结构计数呈现为可核对的表格，不把缺少数据解释为零遗漏。
    - [AttachmentPreview.css](src/materials/AttachmentPreview.css) — 附件文件卡和原件预览布局，含预览内的引文与切换入口。
    - [AttachmentPreview.test.tsx](src/materials/AttachmentPreview.test.tsx) — 以真实引用入口验证原件共享、撤权清除、迟到响应与键盘返回。
    - [AttachmentPreview.tsx](src/materials/AttachmentPreview.tsx) — 文件卡不预取会话原件；打开后按来源核权，关闭、失权或离开时释放读取对象。
    - [ContentDistribution.tsx](src/materials/ContentDistribution.tsx) — 按节点顺序展示获准的解析结构，展开材料时读取对应构建版本的实际切片。
    - [documentFrame.test.ts](src/materials/documentFrame.test.ts) — Word 嵌图按已解析原件的关系表匹配，跨引用和原件的迟到解析均不可回写。
    - [documentFrame.ts](src/materials/documentFrame.ts) — Word 渲染仅接收父窗口提供的文件；独立 CSP 阻断外部资源及嵌入文档。
    - [DocumentViewport.tsx](src/materials/DocumentViewport.tsx) — 图片和 PDF 共用适宽、缩放与滚动边界，缩放时保留当前阅读位置。
    - [DocxDocument.test.tsx](src/materials/DocxDocument.test.tsx) — 引用切换复用原件解析，只有当前文档和当前引用的定位结果可以显示。
    - [DocxDocument.tsx](src/materials/DocxDocument.tsx) — Word 的排版样式停留在独立文档内，不能影响工作台导航与消息内容。
    - [FilePreview.tsx](src/materials/FilePreview.tsx) — 本地文件与授权原件共用预览器；定位只消费已经核对的原件位置。
    - [ImageDocument.tsx](src/materials/ImageDocument.tsx) — 图片与引用区域共用缩放坐标；区域只接收已经确认属于该图片的位置。
    - [MaterialViewer.css](src/materials/MaterialViewer.css) — 原件保留文件自己的排版。标题、版本信息和切换操作沿用工作台样式。
    - [MaterialViewer.tsx](src/materials/MaterialViewer.tsx) — 独立资料查看页；聊天和文件库只传身份及可靠位置，内容始终按当前账户重新读取。
    - [OriginalDocument.tsx](src/materials/OriginalDocument.tsx) — 首次查看原文时读取文件；切换查看方式保留已读对象供预览与下载使用，失权或卸载时取消读取并释放。
    - [PdfDocument.test.tsx](src/materials/PdfDocument.test.tsx) — PDF 页码只接受有效整数，换页失败不能残留旧页位图或污染下一页状态。
    - [PdfDocument.tsx](src/materials/PdfDocument.tsx) — PDF 按页使用专用 Worker 渲染；页面切换和离开均取消过时渲染。
    - [PreviewReturnBoundary.test.tsx](src/materials/PreviewReturnBoundary.test.tsx) — 原文往返在重新授权后恢复引用入口，兼容页面滚动与工作区内部滚动。
    - [PreviewReturnBoundary.tsx](src/materials/PreviewReturnBoundary.tsx) — 原文查看往返只保留入口身份和屏幕位置；正文仍由各工作区重新核权读取。
    - [PublicUploadRights.test.tsx](src/materials/PublicUploadRights.test.tsx) — 公共使用期限以同一上海墙钟解释，并保留许可截止与本次使用截止的区别。
    - [PublicUploadRights.tsx](src/materials/PublicUploadRights.tsx) — 公共资料在导入前确认公开依据；不借私有空间默认声明推定平台分享权利。
    - [SourceGuidance.tsx](src/materials/SourceGuidance.tsx) — 在资料详情展示活动版本收录情况及实际可行的下一步。
    - [SourceOwnership.tsx](src/materials/SourceOwnership.tsx) — 归属来自核心目录；账户名仅作展示，分享范围不代表当前版本已经发布或可以读取。
    - [SourceSharing.test.tsx](src/materials/SourceSharing.test.tsx) — 分享页面保留既有非本人规则，须显式选择后才能形成新权限命令。
    - [SourceSharing.tsx](src/materials/SourceSharing.tsx) — 分享事实和资料归属来自知识核心；身份选择器读取空间所属组织，关闭即取消读取。
    - [spreadsheet.worker.ts](src/materials/spreadsheet.worker.ts) — 工作簿仅驻留 Worker；按有界窗口返回保存值与公式文本，不执行公式、宏或外部连接。
    - [SpreadsheetDocument.test.tsx](src/materials/SpreadsheetDocument.test.tsx) — 同一工作簿的引用位置变化只请求目标窗口，旧 Worker 的迟到页不得覆盖当前原件。
    - [SpreadsheetDocument.tsx](src/materials/SpreadsheetDocument.tsx) — 表格按工作表、行列窗口浏览；切换资料时释放 Worker 和工作簿。
    - [spreadsheetProtocol.ts](src/materials/spreadsheetProtocol.ts) — Excel Worker 与原文查看器共用的有界页面协议，不向页面传递整个工作簿。
    - [StoredSlices.test.tsx](src/materials/StoredSlices.test.tsx) — 验证切片分页沿用已确认构建版本，重试和资料切换不混用其他版本或迟到正文。
    - [StoredSlices.tsx](src/materials/StoredSlices.tsx) — 按已确认构建分页展示材料切片；重读沿用请求版本，资料或引用目标变化时取消旧请求。
    - [UploadForm.test.tsx](src/materials/UploadForm.test.tsx) — 公共期限转换与上传共用一次提交；真实上传工作区保留原草稿归属。
    - [UploadForm.tsx](src/materials/UploadForm.tsx) — 收集文件、问题和使用依据，将原请求的传输与回执交给上传活动。
    - [viewerRoute.ts](src/materials/viewerRoute.ts) — 资料查看地址只保存资源身份和公开位置；返回地址限于工作台内部路由。
  - **[models/](src/models)**
    - [ChatModelsPage.test.tsx](src/models/ChatModelsPage.test.tsx) — 验证模型注册、OCR 策略与目录返回，覆盖重试、并发修订和默认选择。
    - [ChatModelsPage.tsx](src/models/ChatModelsPage.tsx) — 在模型目录注册对话与 OCR 模型，打开参数配置或切换新任务默认模型。
    - [DeploymentCatalog.test.tsx](src/models/DeploymentCatalog.test.tsx) — 用共享推理服务的样例核对模型目录分组、检查状态和 OCR 策略状态。
    - [DeploymentCatalog.tsx](src/models/DeploymentCatalog.tsx) — 按用途或服务浏览模型绑定，协议结果就地展示，运行参数按需展开。
    - [ModelConfigurationPage.css](src/models/ModelConfigurationPage.css) — 模型目录、注册表单、档位编辑及修订历史的响应式布局。
    - [ModelConfigurationPage.test.tsx](src/models/ModelConfigurationPage.test.tsx) — 管理员保存冲突保留草稿，成功后使用服务端修订；历史恢复显式比较当前修订。
    - [ModelConfigurationPage.tsx](src/models/ModelConfigurationPage.tsx) — 编辑托管对话模型的可用档位参数，按需读取历史，恢复时追加新修订。
    - [ModelRegistrationForm.tsx](src/models/ModelRegistrationForm.tsx) — 从推理服务发现并注册对话模型，发布期间按回执重连工作台。
    - [OcrModelEnrollment.tsx](src/models/OcrModelEnrollment.tsx) — 将已部署的识别模型加入实例 OCR 策略，保留默认模型和总开关。
  - **[ocr/](src/ocr)**
    - [OcrImagePreview.tsx](src/ocr/OcrImagePreview.tsx) — 原图缩放只改变查看比例；源图片和识别输入保持原样。
    - [OcrPage.css](src/ocr/OcrPage.css) — OCR 页面持有上传、批次和双栏复核布局；宽表与原图各自在所属区域滚动。
    - [OcrPage.test.tsx](src/ocr/OcrPage.test.tsx) — 验证批量失败隔离、可见性轮询、历史分页及结构化表格的浏览器边界。
    - [OcrPage.tsx](src/ocr/OcrPage.tsx) — 逐张上传批次图片，根据服务端记录展示单图状态及各图最新尝试的进度汇总。
    - [OcrResult.tsx](src/ocr/OcrResult.tsx) — 按历史尝试对照原图；表格使用已校验结构，单元格只作为 React 文本渲染。
    - [OcrSelectionSummary.tsx](src/ocr/OcrSelectionSummary.tsx) — 批次和尝试共用实际执行摘要，历史展示不读取当前默认配置。
    - [OcrUpload.tsx](src/ocr/OcrUpload.tsx) — 待提交图片只在浏览器预览；追加和移除交给批次页面统一维护提交身份。
    - [recognition.ts](src/ocr/recognition.ts) — 识别内容和思考开关只取自部署或执行时封存的能力。
  - **[plugins/](src/plugins)**
    - [McpConfigurationDiagnostics.tsx](src/plugins/McpConfigurationDiagnostics.tsx) — 校验与协议探测分别绑定草稿和修订；原探测回执的查询不重新连接上游。
    - [McpConfigurationEditor.test.tsx](src/plugins/McpConfigurationEditor.test.tsx) — MCP 表单按部署允许项保存实例策略，认证占位符与冲突后的草稿保持原身份。
    - [McpConfigurationFields.tsx](src/plugins/McpConfigurationFields.tsx) — MCP 实例从部署准入中选择目标、认证和工具；表单只处理非秘密策略。
    - [mcpDraft.ts](src/plugins/mcpDraft.ts) — 编辑期跨字段反馈只帮助修正草稿；部署准入与保存仍由服务端独立核验。
    - [McpInstanceManagement.tsx](src/plugins/McpInstanceManagement.tsx) — 管理操作绑定账号、实例和原操作编号，读取回执不会产生第二次外呼。
    - [McpParameterConstraints.tsx](src/plugins/McpParameterConstraints.tsx) — 按字段编辑实例参数限制；部署限制始终保留，标量值不接受脚本或任意 JSON。
    - [PluginConfigurationEditor.tsx](src/plugins/PluginConfigurationEditor.tsx) — 按插件实例修订保存草稿。OCR 编辑默认模型和模型参数，MCP 编辑部署准入范围内的连接和工具策略。
    - [PluginPage.css](src/plugins/PluginPage.css) — 插件目录将使用方式、工具状态和按需打开的管理内容分层展示。
    - [PluginPage.test.tsx](src/plugins/PluginPage.test.tsx) — 插件目录保持调用边界，同插件的配置编辑和离页保护由单一表单负责。
    - [PluginPage.tsx](src/plugins/PluginPage.tsx) — 插件目录管理实例策略与运行状态；OCR 在此只管理总开关和已保存修订的应用。
  - **[recycle/](src/recycle)**
    - [MaterialTrash.test.tsx](src/recycle/MaterialTrash.test.tsx) — 验证资料回收的确认、恢复、分页及原操作接续；空间与资料使用有界测试目录。
    - [MaterialTrash.tsx](src/recycle/MaterialTrash.tsx) — 读取所选空间的回收资料并接续恢复、永久删除及原操作；不持有文件库页面或上传状态。
    - [RecyclePage.css](src/recycle/RecyclePage.css) — 回收站持有页签、保留提示、空状态与回收目录布局；空间选择和业务操作继续由所属模块提供。
    - [RecyclePage.test.tsx](src/recycle/RecyclePage.test.tsx) — 验证回收目录分页和命令状态隔离；刷新、页面可见性及失败不能提前结算在途修改。
    - [RecyclePage.tsx](src/recycle/RecyclePage.tsx) — 组织聊天与资料回收页签；聊天读取与修改分别维护状态，各领域服务负责权限与结果裁决。
  - **[shared/](src/shared)**
    - [AgentMark.tsx](src/shared/AgentMark.tsx) — 与工作台共用的六类图标。
    - [browser.test-support.ts](src/shared/browser.test-support.ts) — 为页面测试提供频道广播、模态框开合及原生浮层的展开通知。
    - [CopyTextButton.test.tsx](src/shared/CopyTextButton.test.tsx) — 复制按钮只在用户点击后调用浏览器剪贴板接口，失败不能覆盖原文。
    - [CopyTextButton.tsx](src/shared/CopyTextButton.tsx) — 点击后复制调用方提供的已授权文本；呈现文字或区块图标，并管理复制范围和结果反馈。
    - [FeedbackReferenceButton.tsx](src/shared/FeedbackReferenceButton.tsx) — 点击时读取安全引用，读取后与复制前核对请求、登录代次和可见性；更换目标或卸载时取消请求。
    - [FormatActions.tsx](src/shared/FormatActions.tsx) — 多种格式按需展开，只有明确点击格式才开始读取文件。
    - [HelpPopover.tsx](src/shared/HelpPopover.tsx) — 帮助说明紧跟触发按钮展开，为相邻的告警和操作保留阅读位置。
    - [Icon.tsx](src/shared/Icon.tsx) — 操作图标采用统一坐标和线条；可访问名称由外层按钮或链接提供。
    - [MarkdownText.test.tsx](src/shared/MarkdownText.test.tsx) — Markdown 显示验收：结构和复制原文保真、原生 HTML 字面展示与外部媒体阻断。
    - [MarkdownText.tsx](src/shared/MarkdownText.tsx) — 保留 Markdown 区块复制和引用编号；原生 HTML 显示字面文本，生成的 HTML 经净化且禁止外部图片。
    - [MessageActions.tsx](src/shared/MessageActions.tsx) — 按阅读操作与辅助操作分组排列按钮；动作可用性、目标和数据读取由调用方负责。
    - [messageSubmission.ts](src/shared/messageSubmission.ts) — 普通提问和上传提问共用消息长度契约，原提交按会话账本核对。
    - [observatory.svg](src/shared/observatory.svg) — 绘制工作台与登录页共用的星空、群山和天文台线稿。
    - [orbit.svg](src/shared/orbit.svg) — 绘制侧栏品牌标志与星轨。
    - [PageLayout.tsx](src/shared/PageLayout.tsx) — 统一工作台页标题、返回入口和操作区的排版。
    - [projectTime.test.ts](src/shared/projectTime.test.ts) — 同一绝对时间和使用期限不因浏览器所在时区改变含义。
    - [projectTime.ts](src/shared/projectTime.ts) — 项目时间：按上海时间显示；精确比较保留原始小数秒，期限输入仍编辑到分钟。
    - [projectTimeInput.ts](src/shared/projectTimeInput.ts) — 仅在提交使用期限时加载 IANA 墙钟转换，拒绝无法唯一确定的时刻。
    - [reasoning.ts](src/shared/reasoning.ts) — 统一展示模型的思考档位，保留接口中的模式标识和能力限制。
    - [ResultCards.tsx](src/shared/ResultCards.tsx) — 呈现已授权的只读业务卡片及表格；操作选项展示为标签和说明列表。
    - [ResultValue.tsx](src/shared/ResultValue.tsx) — 结果计数按值类型解释；数值表格保留服务端 JSON 字面量。
    - [ToolResultReader.test.tsx](src/shared/ToolResultReader.test.tsx) — 完整结果只有用户展开才读取；换页失败和卸载都不能保留旧正文。
    - [ToolResultReader.tsx](src/shared/ToolResultReader.tsx) — 查询目录与所选来源共用一个阅读入口；每次读取核权，关闭或失权清除正文。
    - [typography.test.ts](src/shared/typography.test.ts) — 只检查工作台自有样式，原文预览仍由文档格式和阅读器排版。
    - [UnsavedChangesGuard.tsx](src/shared/UnsavedChangesGuard.tsx) — 配置页共用未保存修改保护，地址导航和浏览器离开均尊重当前编辑状态。
    - [useAuthorizedContent.test.tsx](src/shared/useAuthorizedContent.test.tsx) — 核对受限内容请求的取消、迟到响应隔离和权限续验，使用受控计时器。
    - [useAuthorizedContent.ts](src/shared/useAuthorizedContent.ts) — 管理授权正文的初次读取、访问续验和失效清除；替换读取或离开时取消请求，续验只更新访问快照。
    - [useZoomViewport.ts](src/shared/useZoomViewport.ts) — 原图与文件预览共用缩放定位，页码或来源变化后从左上角重新阅读。
    - [workbenchChanges.ts](src/shared/workbenchChanges.ts) — 变更通知不携带消息正文或授权结论；接收者仍从服务端读取权威状态。
    - [workspaces.ts](src/shared/workspaces.ts) — 工作区身份、显示名称与会话地址的共享声明；功能模块和应用壳使用同一内部地址边界。
  - **[shell/](src/shell)**
    - [AccountManagement.css](src/shell/AccountManagement.css) — 账号目录、身份编辑和密码重置的局部布局；表单使用共享控件外观。
    - [AccountManagement.test.tsx](src/shell/AccountManagement.test.tsx) — 账号编辑隔离身份与凭据提交，保留分页并阻止重复提交和旧目标的迟到回调。
    - [AccountManagement.tsx](src/shell/AccountManagement.tsx) — 账号管理只维护身份与凭据；正文共享在文件所属空间中处理。
    - [accountRoles.ts](src/shell/accountRoles.ts) — 固定账号职责的展示文案；登录外壳与账号管理共用，不承担授权判断。
    - [AccountShell.test.tsx](src/shell/AccountShell.test.tsx) — 验证活动续期、会话截止和断网重试。
    - [AccountShell.tsx](src/shell/AccountShell.tsx) — 账号登录与会话生命周期；账户失效时卸载私有页面并清理消息与任务补答的恢复身份。
    - [App.test.tsx](src/shell/App.test.tsx) — 验证工作区路由恢复与诊断子页切换，并保留草稿及正文和账户的响应隔离。
    - [lazyPage.test.tsx](src/shell/lazyPage.test.tsx) — 只在进入页面时读取模块。等待和失败均不影响已挂载的相邻工作区。
    - [lazyPage.tsx](src/shell/lazyPage.tsx) — 把入口的加载状态限制在当前页面，导航、对话草稿及已打开的其他页面保持挂载。
    - [router.test.tsx](src/shell/router.test.tsx) — 顶层导航按工作区恢复，资源引用只在所属工作区解释。
    - [router.ts](src/shell/router.ts) — 路由统一保存工作区、空间与资料身份；正文、草稿及文件名不进入地址。
    - [WorkbenchNavigation.css](src/shell/WorkbenchNavigation.css) — 工作台、专业页面和管理端共用一条侧栏。会话控件由聊天页渲染到同一列。
    - [WorkbenchNavigation.test.tsx](src/shell/WorkbenchNavigation.test.tsx) — 分类展开不跳转，折叠与溢出保留同一目标，关闭菜单后恢复键盘位置。
    - [WorkbenchNavigation.tsx](src/shell/WorkbenchNavigation.tsx) — 侧栏只展示应用壳授权的工作区，所有跳转沿用原路由和未保存内容保护。
    - [WorkbenchShell.tasks.test.tsx](src/shell/WorkbenchShell.tasks.test.tsx) — 使用真实应用壳、路由和资源读取验证刷新、导航及登录身份之间的隔离。
    - [WorkbenchShell.tsx](src/shell/WorkbenchShell.tsx) — 应用壳按当前账号能力组织工作区导航，并隔离会话、资料预览与账号管理页面。
  - **[tasks/](src/tasks)**
    - [answerStream.test.ts](src/tasks/answerStream.test.ts) — 验证未结束的网络正文、固定轮次续读与跨组件订阅生命周期。
    - [PublishedOutput.tsx](src/tasks/PublishedOutput.tsx) — 单项轮次输出以发布地址定位，原报告预览和文件操作沿用同一授权读取。
    - [roundEvents.test.ts](src/tasks/roundEvents.test.ts) — 用同一轮的公开步骤回放跨页父项、重复投递和断档后的恢复。
    - [roundEvents.ts](src/tasks/roundEvents.ts) — 同一账户、任务和轮次共用安全步骤。进度版本驱动续读，最后一个读取者离开即释放快照。
    - [TaskActivities.tsx](src/tasks/TaskActivities.tsx) — 聊天中的业务活动沿用同轮步骤身份。展开后显示对象、结果及实际覆盖范围。
    - [TaskBranch.tsx](src/tasks/TaskBranch.tsx) — 补充信息与部分交付标记随任务永久保留，关闭编排面板后仍可读到缺项。
    - [TaskControls.tsx](src/tasks/TaskControls.tsx) — 原消息和任务详情共用停止与幂等重试，页面关闭只中断本处等待。
    - [TaskDetail.css](src/tasks/TaskDetail.css) — 任务列表按可用宽度布局。窄屏一次显示一栏，选择和返回仍由当前任务路由控制。
    - [TaskDetail.tsx](src/tasks/TaskDetail.tsx) — 任务概览以所选轮的结果和下一步为主，执行明细按需展开，切换时保留补答草稿。
    - [taskEvents.ts](src/tasks/taskEvents.ts) — 安全步骤的业务动作和回执；执行状态只描述本次尝试，不决定整轮结论。
    - [TaskExecutionHistory.tsx](src/tasks/TaskExecutionHistory.tsx) — 展示原轮次冻结预算和安全步骤；历史轮只读，计量缺失与真实零值分别呈现。
    - [taskInputRecovery.ts](src/tasks/taskInputRecovery.ts) — 仅在当前标签页恢复未知补答的对账身份，不保存用户输入正文。
    - [taskInputTarget.ts](src/tasks/taskInputTarget.ts) — 补答草稿绑定完整问题身份；轮询只比较身份，不能替草稿换绑下一问题。
    - [TaskMessage.tsx](src/tasks/TaskMessage.tsx) — 最新卡片跟随当前轮，历史卡片保留原轮；首次进入视口后在当前工作区持续保留并续验正文。
    - [TaskPage.test.tsx](src/tasks/TaskPage.test.tsx) — 任务展示验证补答版本、跨刷新原交接核对和授权正文生命周期。
    - [TaskPage.tsx](src/tasks/TaskPage.tsx) — 维护任务列表、分页和选择；删除会话后清理所属任务与补答，详情按当前账户读取。
    - [TaskProgressStatus.tsx](src/tasks/TaskProgressStatus.tsx) — 进度来自受理、当前轮安全事件与正文流；状态不进入回答正文。
    - [TaskQuestionCard.css](src/tasks/TaskQuestionCard.css) — 正文和回答沿同一阅读宽度排列，折叠后只留下可操作的短标题。
    - [TaskQuestionCard.test.tsx](src/tasks/TaskQuestionCard.test.tsx) — 验证结构化卡片补答、原问题绑定与未知提交恢复的用户行为。
    - [TaskQuestionCard.tsx](src/tasks/TaskQuestionCard.tsx) — 追问在原卡片中作答；已受理记录只读，折叠不改变任务状态。
    - [TaskResult.test.tsx](src/tasks/TaskResult.test.tsx) — 验证草稿呈现计时和已发布输出的操作、反馈与读取边界。
    - [TaskResult.tsx](src/tasks/TaskResult.tsx) — 聊天及轮次详情共用已发布输出的预览、复制、下载和来源。
    - [taskRoundReads.ts](src/tasks/taskRoundReads.ts) — 在同一客户端和登录代次内共享进度、授权轮次及正文流，统一管理静默续验、展示截止和订阅失效。
    - [taskStatus.ts](src/tasks/taskStatus.ts) — 状态枚举表达生命周期；安全原因区分待答、恢复与技术暂停，未登记原因使用统一提示。
    - [taskView.test-support.ts](src/tasks/taskView.test-support.ts) — 从任务概览进入执行明细或返回概览，提供当前可读区供页面与路由用例断言。
    - [TaskWebCard.test.tsx](src/tasks/TaskWebCard.test.tsx) — 验证检索词只在内存中编辑，受理与停止分别核账，失效授权只能用原任务继续。
    - [TaskWebCard.tsx](src/tasks/TaskWebCard.tsx) — 任务授权的操作面板。会话存储只保存待核对的请求键，检索词随当前读权撤下。
    - [useQuestionAnswer.ts](src/tasks/useQuestionAnswer.ts) — 会话卡片与任务详情共用补答受理；未知结果只核对原幂等身份，不自动重发。
    - [useTask.ts](src/tasks/useTask.ts) — 当前进度与选中轮正文分别读取；同一客户端与登录代次共享进度轮询及授权正文读取。
    - [useTaskHistory.ts](src/tasks/useTaskHistory.ts) — 轮次目录与指定轮步骤分别分页；查看更早步骤时保留阅读窗口，明确刷新才回到最新页。
  - [App.tsx](src/App.tsx) — 账号认证边界与工作台应用壳的唯一入口。
  - [main.tsx](src/main.tsx) — 在唯一 DOM 根挂载工作台应用。
  - [styles.css](src/styles.css) — 工作台共用字体、颜色、布局与交互状态。字号以浏览器默认字号为基准，原文 iframe 保留自身样式。
  - [vite-env.d.ts](src/vite-env.d.ts) — Vite 静态资源与 Worker 导入类型；运行依赖仍由锁定制品提供。
- [.npmrc](.npmrc) — SheetJS 由根 package.json 显式声明官方 CDN 原件；传递依赖不得引入任意 URL。
- [index.html](index.html) — 提供 LyraFlock的静态页面入口。
- [package-lock.json](package-lock.json) — 锁定 npm 依赖闭包、解析版本与完整性信息，供 npm 锁定安装和供应链一致性检查消费。
- [package.json](package.json) — 声明 npm 包 lyraflock-workbench 的身份、依赖及工具配置，供 npm 安装和对应工具入口消费。
- [tsconfig.json](tsconfig.json) — 声明 TypeScript 编译器、模块解析和源码包含边界，供前端类型检查与构建消费。
- [vite.config.ts](vite.config.ts) — 配置工作台的单页 React 构建；业务 API 使用当前 Origin，不由构建工具转发。

</details>
<!-- END GENERATED: scripts.docs.sync_repository_responsibilities -->
