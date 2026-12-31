# 知识工作台

知识库界面分为资料、管理、问答质量检查和处理中心。路由层记录当前空间、页面以及选中的构建版本，由 `KnowledgeWorkspace` 把这些信息传给相应页面。
`KnowledgeWorkbench` 将目录和管理操作放在一起，负责分页、滚动和返回时的焦点恢复。`SourceCatalog` 展示本页资料的筛选条件和操作，`SourceVersions` 显示版本摘要，用户需要时再展示相应依据。
`KnowledgeActivity` 在登录会话内持有共享操作观察器和上传活动，并分别提供稳定命令、空间变更及活动视图；上传、目录和回收页共用观察器；
上传草稿和管理操作独立于聊天会话选择。

页面、发布组件与资料预览使用 `api/knowledgeClient` 声明的结构化客户端能力。会话代次、操作观察和上传
分别声明所需成员；同一 `BusinessWorkbenchApiClient` 实例直接满足这些合同，持有网络请求和认证状态。
查询缓存和操作观察由 `KnowledgeActivity` 内的共享观察器管理。

阅读资料、发布与处理进度时，先区分资料版本资格、发布草稿/固定快照、已受理操作三类状态。
页面之间的跳转和共享观察关系见[异步操作与页面刷新](../../../src/business_workbench/interaction.md#异步操作与页面刷新)，
后台使用确认、构建清理和启用条件见[知识发布流程](../../../docs/knowledge_base/contract/specifications/control_plane.md#导入构建与启用)。

文件库空间只在尚无选择时采用聊天空间作为初始值，
与回收页的地址空间分别管理；选择规则见[主界面与层级](../../../src/business_workbench/interaction.md#1-主界面与层级)和
[删除、恢复与关联内容](../../../src/business_workbench/interaction.md#7-删除恢复与关联内容)。

## 职责

- `useKnowledgeCatalog` 按明确条件读取空间、资料和评测所需的操作摘要，统一分页、变更通知和前台调度；空闲目录每 30 秒核对当前页，资料页、回收目录与版本列表在持续处理时仍按这一间隔核验，保留当前分页。隐藏时暂停并清除详情，恢复后重新读取。诊断链接经共享观察器核对操作所属空间，再交给处理中心。
- `KnowledgeSpacePicker` 展示有界的可用空间目录。文件库或回收页接收选择，并管理自己的页面路由。
- `useKnowledgeUploads` 持有原空间草稿、传输与恢复身份、分析尝试和授权结果；`materials/UploadForm` 只负责输入及校验。文件库页面样式与上传侧栏样式各自限定根容器，不覆盖其他工作区共享控件。
- `KnowledgeActivity` 的会话侧栏唯一挂载上传输入，关闭保留草稿，取消只丢弃未提交输入；公共声明与校验保持可见。`KnowledgeUploads` 展示活动卡片并按原空间和操作跳转处理中心，`RecentUploads` 独立承担按需分页的近期恢复。`uploadActivity` 将传输事实、操作状态与观察新鲜度投影成卡片。
- `useKnowledgeOperations` 合并同一操作的详情请求，统一并发上限、轮询、退避与撤权；活动卡片、处理记录和回收页共用。
- `useKnowledgeMutation` 保存原命令、回执策略和已受理引用，经共享观察器对账并同步结算。构建、启用、使用条件、回收及上传重试共用此入口。
- `FileProcessingCenter` 是文件库独立工作区，地址保存授权空间、分组、动作、资料、分页和所选操作；列表与详情分别呈现，详情只接受当前空间的记录。普通操作详情由 `OperationProgressDetails` 展示，阶段由 `ProcessingStages` 分页读取。
- `knowledgeResources` 统一查询去重、调度和撤权，无订阅资源在在途请求结束后回收。共享资源按空间采用结果或失效刷新；目录变更广播让可见视图重新核验，目录不扫描活动分页。
- `knowledgeViews` 提供路由类型、状态文案和活动版本就绪条件。`sourceLocation` 提供正文定位展示。

原包重试按服务端持久化的前序关系展示。旧尝试保留失败原因与阶段，并提供当前可见后续尝试的入口；
后续已受理且旧尝试没有独立待办时，旧记录退出“需要处理”。列表分页前由服务端裁决，前端不按文件名或内容摘要合并尝试。
重新分析入口取自进度中的可执行动作，提交绑定所选失败操作；旧窗口先核对当前状态，结果未知时只查询原请求，明确允许接续后才按原身份提交。

构建准备、使用条件及空间发布表单在 `admin`，上传输入在 `materials`，上传生命周期在 `knowledge`，评测定义与评阅在 `evaluation`。
组织私有空间发布默认采用有效空间规则。`admin/usePublicationWorkspace` 管理本地工作副本、集中保存、修订核对及发布命令对账，
`SpaceRelease` 分别展示采用范围和发布阻断，按具体版本的条款来源就近修正规则或例外；保存条款后重读预检并保留未提交的范围选择。
条款表单绑定打开时的修订；后台刷新不改变旧输入的修订基准，冲突保留输入，取消后重开读取最新条款。
`PublicationProgress` 展示父流程及子步骤；后台编排完全属于知识核心。
受理或恢复活动发布后，路由以替换当前历史条目的方式保存发布引用，刷新和前进、后退继续读取同一流程；
准备下一次发布时清除该引用。服务端确认没有活动发布或流程已终结后停止周期读取，重新进入或显式核对仍读取当前事实。
首次确认后无需浏览器继续提交批次或启用。服务端核验实际权限与状态，已确认的版本条件保持不可变。
资料列表和详情分别呈现来源生命周期、当前版本权利与正文保留状态、活动版本可引用性。正文保留状态来自服务端的
版本治理事实，不由对象占用量推断。到期版本不能读取或直接发布；可沿原来源重新导入，以有效的新声明形成新版本，再由管理员发布。
重新导入权限与资料更新一致：私有资料限归属人或管理范围内的管理员，公共资料限平台管理员。清退尚未确认完成时保留更新入口，并提供清退状态核对。
新上传独立建立来源，显式更新才核对所选来源的历史内容。每个版本分别核验权利与实际清退占用。
修改空间规则不续期原版本。没有更新权限时显示联系管理员的指引。
当前版与活动旧版分别采用服务端返回的使用条件核验结果；当前版失效或清退不阻断独立有效的活动旧版。
列表版本数统计当前仍保留的来源版本记录，包括当前版本及仅作治理保留的版本；占用仅统计当前保留对象，未知不显示为零。
`recycle/MaterialTrash` 独立组织资料回收目录、恢复及永久删除，复用目录读取和原操作对账，不嵌入知识工作台页面。

聊天附件与引用使用 `materials/AttachmentPreview` 打开原文对话框；`materials/MaterialViewer` 由应用壳的独立预览路由承载，供文件库版本列表、发布页及引用结构查看使用。两者接收真实文件身份和定位目标，共用格式阅读器。应用壳根据返回路由传递展示参数，文件库采用紧凑阅读器外壳；阅读器不依赖文件库状态。
分析页通过“返回版本列表”选择可预览版本。预览页自行读取原文件、解析结构与构建切片，不依赖知识工作区或聊天的组件状态。
返回入口和阅读位置由 `PreviewReturnBoundary` 管理，具体交互见[授权正文预览](../../../src/business_workbench/interaction.md#授权正文预览)。

## 请求与状态归属

`useKnowledgeRequests` 绑定客户端、登录代次和调用方提供的归属标识；同类请求只采用最新一次结果。
资料目录与详情的归属随空间、查询条件及可见性变化，离开再返回同一页也产生新批次。操作详情按原操作引用
单独读取，选择回执不清空或重读资料目录；空间目录和命令提交也使用独立归属。支持取消的读取传递
`AbortSignal`，成功、失败及后续动作均核对当前归属，而非仅比较空间字符串。

“刷新当前页”同时重读入口配置和资料视图。配置待确认时禁用管理操作，读取失败时显示错误。服务恢复后，页面须收到本次“已配置”的响应才开放操作。目录读取成功只确认资料视图可读。

版本和解析详情的失效与重读由 `useKnowledgeCatalog` 统一处理。收到数据变更或发现权限版本变化时，
先取消旧详情读取并撤下旧内容，再重新读取当前详情；迟到的旧响应不能恢复正文。详情失效使用独立
读取代次，不触发入口配置重读。管理命令直接受理及原操作对账确认受理均由目录层统一刷新当前分页并通知
其他视图；本视图使用自身通道发送，不因接收自己的通知再读一次目录。手动刷新清除旧错误，再呈现当前读取结果。
目录读取错误由目录自身持有，成功重新读取后清除；恢复目录不清除其他管理动作的错误。
详情读取错误与该次详情保持相同归属，重新读取成功后清除，不覆盖管理操作错误。
目录核验失败撤下详情并暂停基于旧授权的操作；临时故障保留列表供定位，不自动清除当前发布、使用条件与分享表单的输入，
这些表单暂停相关读取、编辑和提交。权限否定、空间消失或视图归属改变时撤下对应视图；恢复后重新核验当前事实，再允许操作。
使用条件、发布等没有列表的页面发生目录读取故障时，也按 30 秒间隔重新核对；连续失败只发出一次失效通知，恢复且没有处理活动后停止轮询。
资料当前页、回收目录、活动版本资料集合与版本列表的低频核对不依赖权限修订号变化，能显示版本自身到期等按时间变化的事实。
解析元数据不作周期重读，仍在权限变化、错误恢复或明确刷新时重新核对；正文读取由服务端即时核权。
首次读取期间显示加载状态；目录确认返回空页后才显示空态，活动版本读取确实失败后才提示文件选择暂停。

活动版本查询的临时故障保留本次已授权的资料目录和使用条件，暂停文件选择，并显示固定提示；有请求追踪号时一并显示。
成功的空活动集合按各资料当前状态呈现，查询失败显示活动版本暂不可读。认证失效、权限否定或记录不可查看时，撤下目录与详情。
版本冲突与服务暂不可用沿现有周期核对或“刷新当前页”重新读取两侧快照；取消和旧归属响应不改写当前页面。

账户标识来自客户端成功读取的真实登录主体。`WorkbenchShell` 在客户端或登录代次变化时统一重建工作区，
知识域的选择、草稿和预览随之清除；读取层仍负责即时撤销授权内容及拒绝迟到响应。保护值变化但主体
尚未重新核实时，浏览器不恢复账户暂存。

已经发出的修改请求继续核对原操作，切页不会取消服务端受理。受理回执只记录原操作及原空间，不导航回
发起页面。明确拒绝保留输入并清除原请求的未完成关联；字段或载荷校验拒绝不额外刷新目录，权限与修订冲突仍核对当前状态。
受理后刷新失败不改变已受理事实。未知结果在同一浏览器会话中按已验证账户保存；
重新登录原账户后先查原操作，暂未查到记录时可按原身份重传完全相同的请求。已确认受理后仅保留操作和空间引用，不保存响应正文。另一账户不读取或执行
这些暂存；服务端仍逐次授权。浏览器暂存不包含密码、令牌或 CSRF 值。
同一登录页面中，后台保留的文件库视图与当前回收视图同步该账户的待对账操作和回执，切换页面不会用旧视图覆盖新操作。
受理、拒绝和对账响应只结算仍在等待的同一操作引用；另一页面已完成对账后，迟到响应不能清除后续操作、
替换新回执或解锁新操作重传。未决操作存在时不能提交另一项命令，重传使用保存的原请求。
使用条件确认消费同一结算事件；重传被明确拒绝后解除等待，受理后的终态刷新待确认集合，页面恢复不重放已完成批次。
上传重试只在取得提交资格后登记新旧关联；受理或拒绝的结算同步到活动所有者，换页对账不遗留空尝试。
回执策略随未决命令保存并在结算后移除。上传重试使用活动卡片呈现结果；重新登录或从其他入口接续时保持该策略。

### 上传活动与恢复

上传草稿及已选择文件在普通切页、切空间和收起时保留；异步提交准备完成不改变侧栏的开关状态，会话结束撤销客户端观察。活动以首次操作引用为身份，
浏览器按已验证账户隔离保存批次、空间、上传及操作引用；会话变更使旧请求失去采用资格。恢复时重新核对服务端的当前权限和原上传身份。
文件对象只在页面内存中保留，文件正文和资料内容不写入浏览器存储。
刷新后核对空间授权、原操作与暂存。已知上传引用时直接读取暂存详情；上传引用丢失时按 `operation_ref` 精确找回暂存。
确认未收全才重选原文件整份传输；已收全只交接原上传。
进度浮层按空间合并核对所选文件。只有本次来源版本与当前可读目录及有效活动成员一致才显示“可问”。浮层打开期间，尚待启用的版本按退避间隔复查。关闭浮层停止复查。
分析受理前的输入校验拒绝允许修正后重新上传，重新核对空间与原资料后建立新的操作身份。
正文进度来自实际字节，发送完成仍等待服务端确认；分析阶段不估计百分比。原分析操作读取成功后显示处理详情入口，受理前继续显示上传进度。
核对唯一版本后，文件退出顶栏计数与恢复存储。浮层关闭时释放成功项，历史恢复不重放完成提示。未决问题保留原消息身份，失败文件可从顶栏继续处理。
暂存过期仍先核对原操作；已受理分析及授权结果不依赖暂存寿命。恢复读取结束时按最新操作状态交接结果，不能用旧快照撤销完成后的同步。
撤权同时取消原活动的恢复与结果读取、清除私有元数据和关联草稿；迟到响应没有重新展示资格。
结果读取的网络中断、限流和服务暂不可用按同一退避节奏恢复，多个版本的歧义仍等待人工核对。
活动结果只刷新原空间当前分页；近期暂存按需展开，迟到分页不能覆盖刷新结果。

### 观察与授权内容

操作观察前台约 2 秒、后台约 30 秒，同一操作的在途读取合并为一个请求，最多同时读取两个操作；失败按 4、8、15、30 秒退避。
观察器根据服务端 `needs_refresh`、`next_attempt_at` 和 `result_unknown` 状态安排后续读取。终态及人工阻断
不作定时轮询，指定下次尝试时间的操作按该时间恢复；联网或恢复焦点时只核对仍需更新的被订阅操作，不唤醒历史终态。
普通读取失败保留最后确认状态；授权失效或记录不可查看时清除操作内容。404 使用“记录不存在或当前不可查看”的中性说明，认证失效和禁止访问分别处理。
正文预览由 `useAuthorizedContent` 定期复核权限，在离开预览、隐藏页面、账户切换或权限到期时清除。

## 验证

`KnowledgeWorkbench.test.tsx` 验证资料流程、构建启用和原操作对账；
`recycle/MaterialTrash.test.tsx` 验证回收确认、恢复、目录分页和跨页对账；
`KnowledgeWorkbench.lifecycle.test.tsx` 使用可控异步响应，覆盖离开后返回、账户替换、上传分页竞争、
迟到受理及提交前准备失效。`useKnowledgeUploads.test.tsx` 验证连续进度、恢复、撤权和共享观察；
`api/client.upload.test.ts` 验证 XHR 真实进度与认证、错误和会话代次的统一处理。
客户端身份及只读取消信号由 `api/client.knowledge.test.ts` 验证。

从仓库根按受影响范围选择现有用例，例如资料回收交互：

```sh
npm --prefix frontend run test -- src/recycle/MaterialTrash.test.tsx
```

独立 TypeScript 检查使用 `typecheck`；交付制品使用的 `build` 已包含 API 类型一致性与 TypeScript 检查。
合同、页面行为和纯文档变更的验证范围见[接口与验证](../../../src/business_workbench/README.md#接口与验证)。

[完整验证入口](../../../scripts/validate_local.ps1)设置 `LYRAFLOCK_AGENT_TEST__EVIDENCE_ROOT`，将阶段报告、
构建产物和 Vite 缓存写入对应证据目录；未设置该变量的手动验证使用工具默认路径。

<!-- BEGIN GENERATED: scripts.docs.sync_repository_responsibilities -->
<!-- GENERATED BODY: repository-responsibilities/v2; DO NOT EDIT -->
> 目录与职责取自当前仓库文件，链接指向对应实现或说明。

<details>
<summary>展开目录与文件职责</summary>

- [catalog.test-support.ts](catalog.test-support.ts) — 页面端口替身保留 SQL 目录行的全部字段；默认值仅属于测试 fixture。
- [citationText.ts](citationText.ts) — 按已有引用和回答限制生成整答复制选项，附录只使用当前获准的公开说明。
- [DefinitionEditor.tsx](DefinitionEditor.tsx) — 业务口径候选只在浏览器内整理和预览，确认后仅交付表单字段。
- [FileLibrary.css](FileLibrary.css) — 资料主列表沿用工作台的页头、筛选、表格与状态颜色，移动端将同一行重排为一组。
- [FileProcessingCenter.css](FileProcessingCenter.css) — 处理记录与当前详情使用同一筛选条件。窄屏收起列表，关闭详情后回到原记录。
- [FileProcessingCenter.tsx](FileProcessingCenter.tsx) — 文件处理中心按地址保存筛选和操作身份，列表与详情共用会话观察器。
- [KnowledgeActivity.tsx](KnowledgeActivity.tsx) — 会话持有上传任务；只有活动入口和资料工作区订阅上传变化，应用壳不订阅进度。
- [KnowledgeDefinitions.test.tsx](KnowledgeDefinitions.test.tsx) — 验证活动资料版本、候选预览、确认提交与审批权限的边界。
- [KnowledgeDefinitions.tsx](KnowledgeDefinitions.tsx) — 只为已核权的活动资料版本按需读取口径。草稿和操作回执不跨账号、空间或版本复用。
- [knowledgeResources.test.ts](knowledgeResources.test.ts) — 用延迟响应和真实调度竞争验证共享缓存，替身允许忽略取消信号。
- [knowledgeResources.ts](knowledgeResources.ts) — 会话观察器的查询缓存：资料、处理中心和发布工作区共享同一键的请求及最新确认时间。
- [knowledgeSession.test-support.tsx](knowledgeSession.test-support.tsx) — 为独立页面用例装配真实会话所有者；业务组件不提供测试专用或重复状态回退。
- [KnowledgeSpacePicker.tsx](KnowledgeSpacePicker.tsx) — 选择当前账户可用的知识空间；分页读取由调用方提供，选择结果交回所属页面。
- [KnowledgeUploads.tsx](KnowledgeUploads.tsx) — 上传活动与按需读取的近期暂存分别呈现，输入表单只由会话侧栏挂载。
- [knowledgeViews.ts](knowledgeViews.ts) — 资料导航、状态文案与就绪条件的纯投影；不持有请求或页面状态。
- [KnowledgeWorkbench.lifecycle.test.tsx](KnowledgeWorkbench.lifecycle.test.tsx) — 用实际竞争顺序验证资料页归属、原操作恢复及账户隔离；替身故意不响应 AbortSignal。
- [KnowledgeWorkbench.test.tsx](KnowledgeWorkbench.test.tsx) — 验证管理操作身份、受理结果和页面选择的实际交互，异步边界使用可控响应。
- [KnowledgeWorkbench.tsx](KnowledgeWorkbench.tsx) — 资料工作台组合目录、管理回执和资料操作；路由与空间由外层导航提供。
- [KnowledgeWorkspace.tsx](KnowledgeWorkspace.tsx) — 资料工作区从路由读取页面与空间选择。
- [OperationProgressDetails.tsx](OperationProgressDetails.tsx) — 单项操作的统一进展与结果视图；所有入口共用真实阶段、尝试历史及按需诊断。
- [processingDuration.test.ts](processingDuration.test.ts) — 核对处理时长在毫秒、秒和分钟之间的进位与无效区间。
- [processingDuration.ts](processingDuration.ts) — 用同一条服务端历史的起止时间计算耗时，缺失或时序异常时留空。
- [ProcessingStages.tsx](ProcessingStages.tsx) — 读取一个操作的真实阶段与尝试历史，终态停止周期观察。
- [SourceCatalog.tsx](SourceCatalog.tsx) — 资料目录负责本页筛选与信息层级，分页、授权和操作仍由工作区协调。
- [SourceCitations.tsx](SourceCitations.tsx) — 按原来源与路径分组引用；已采用编号和页内候选分开，原文核对返回实际入口。
- [sourceLocation.test.ts](sourceLocation.test.ts) — 验证检索与分页读取的原定位只展示位置，不把摘要、内部路径或字节区间当作用户标签。
- [sourceLocation.ts](sourceLocation.ts) — 按保存的来源身份解释可读位置，精确核对查询快照的版本、路径与原文字节。
- [SourceVersions.tsx](SourceVersions.tsx) — 版本摘要保留期限与正文状态，完整使用依据按需展开；导航由工作区提供。
- [UploadActivity.css](UploadActivity.css) — 文件选择使用模态侧栏，进度浮层随内容伸缩，保留对话的阅读宽度。
- [uploadActivity.ts](uploadActivity.ts) — 上传身份、传输事实与操作观察的展示投影；业务成功和网络新鲜度互不替代。
- [useDocumentCatalog.ts](useDocumentCatalog.ts) — 为会话选件和上传活动读取当前账户可见的活动版本与目录，按同一观察核对所选资料。
- [useKnowledgeCatalog.ts](useKnowledgeCatalog.ts) — 目录维护分页、资料详情与读取错误；诊断链接定位操作所属空间，目录变更通知可见视图重新核验。
- [useKnowledgeMutation.ts](useKnowledgeMutation.ts) — 管理命令保留原操作身份直到对账；回执属于登录账户，不随资料页面切换而丢失。
- [useKnowledgeOperations.ts](useKnowledgeOperations.ts) — 会话内知识操作的唯一详情观察器；活动卡与历史详情共享请求、退避和授权失效。
- [useKnowledgeRequests.ts](useKnowledgeRequests.ts) — 知识域请求按客户端、登录代次、调用方归属和同类最新请求决定是否采用结果。
- [useKnowledgeUploads.test.tsx](useKnowledgeUploads.test.tsx) — 用受控响应和时钟验证上传全链路、断线恢复及共享观察；不运行真实计时等待。
- [useKnowledgeUploads.ts](useKnowledgeUploads.ts) — 会话持有文件传输与恢复身份；目录、卡片和跨页入口只消费同一活动，不持有副本。
- [useUploadQuestions.ts](useUploadQuestions.ts) — 按原上传操作跟踪文件回执，以同一会话和幂等键核对问题。受理后清空暂存正文。

</details>
<!-- END GENERATED: scripts.docs.sync_repository_responsibilities -->
