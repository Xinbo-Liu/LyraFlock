# M12 工作台页面、状态与接口

从工作台上的具体操作出发，可以找到对应的前端组件和同源接口。本文说明切换账号后界面如何变化，以及怎样恢复草稿、同时运行的任务和回答正文的订阅。

如果选不到预期的智能体，请对照[智能体目录](../../frontend/src/agents/AgentDirectory.tsx)和[编辑面板](../../frontend/src/agents/AgentEditorPanel.tsx)，检查当前组织、草稿和已发布的版本。排查协作问题时，从[协作入口](../../frontend/src/collaboration/CollaborationHub.tsx)找到[分支操作](../../frontend/src/collaboration/GroupBoard.tsx)，先分清页面上显示的是尚未提交的计划，还是系统已经接收的任务。

[模块导航](../README.md#核心模块) · [交互约定](../../src/business_workbench/interaction.md) · [服务端](../../src/business_workbench/README.md) · [同源 OpenAPI](../../src/business_workbench/openapi.json)

工作台和管理员页面共用一个 React 应用。[App](../../frontend/src/App.tsx)先挂载 [AccountShell](../../frontend/src/shell/AccountShell.tsx)，取得有效会话后才建立 [WorkbenchShell](../../frontend/src/shell/WorkbenchShell.tsx)。排查页面时先定位会话与地址，再判断应由页面、共享读取器还是服务端恢复状态。

## 视觉层级与布局

- [主导航](../../frontend/src/shell/WorkbenchNavigation.tsx)位于左侧。新建、会话历史、工作区、知识库与管理分组和账号操作按权限呈现。顶栏保留当前工作区、折叠入口、状态、指南与上传提示。聊天页用 `createPortal` 把会话列表送到侧栏，列表的数据和选择逻辑仍由聊天页持有。
- [首页](../../frontend/src/chat/WorkspaceHome.tsx)保留星空插图、问候语和输入区。智能体功能启用后，[AgentCards](../../frontend/src/agents/AgentDirectory.tsx)从目录选取 `can_use` 且有 `published_profile` 的前四项。最近任务最多显示三条，失败时提供独立的重新加载入口。卡片数量不能用来推算目录总数或默认角色数。
- 桌面侧栏可折叠，宽度不超过 920 像素时切换为抽屉。打开时约束焦点，关闭时考虑键盘返回。检查长标题、滚动、浮层、键盘退出及输入区高度时对照[导航样式](../../frontend/src/shell/WorkbenchNavigation.css)、[聊天样式](../../frontend/src/chat/ConversationPage.css)和[首页样式](../../frontend/src/chat/WorkspaceHome.css)。共用颜色、字体和布局基础见[全局样式](../../frontend/src/styles.css)。
- 工作台引导失败、能力暂不可用、无权限、尚未选中对象和结果为空分别处理。区分加载占位、空目录、有限功能提示与可重试错误。隐藏管理菜单只是界面选择，同一深链和所有接口都需独立核权。

## 文字与阅读密度

同一条回复里，长文、表格和操作区各用适合内容的排版。页面用 `font: var(--type-reading)` 等公共角色，或继承父元素。字号、字重、行高和字体栈只在[全局样式](../../frontend/src/styles.css)维护。下表以浏览器默认字号 16 像素为例。

| 用途                     | 公共变量                                              | 字号 / 行高               | 常用字重 |
|--------------------------|-------------------------------------------------------|--------------------------:|---------:|
| 页标题、分区标题、小标题 | `--type-title`、`--type-heading`、`--type-subheading` | 24 / 32、18 / 26、16 / 24 |      600 |
| 普通表单与界面正文       | `--type-ui`                                           |                   15 / 24 |      400 |
| 按钮和操作入口           | `--type-action`                                       |                   15 / 24 |      500 |
| 长回复、报告、宽卡片说明 | `--type-reading`                                      |                   16 / 28 |      400 |
| 表格、日志、代码         | `--type-data`、`--type-code`                          |                   14 / 22 |      400 |
| 时间、来源和说明         | `--type-caption`                                      |                   13 / 20 |      400 |

- 界面按系统可用性选择字体。中文优先使用苹方、Noto Sans SC 或微软雅黑系列。数字使用等宽字形，代码和快捷键使用等宽字体。品牌字用 `--type-brand`，首页展示标题用 `--type-display` 随视口调整。技术引用与原始文档的区分见[字体与原文排版](../../src/business_workbench/interaction.md#字体与原文排版)。
- 页头、筛选和主体共用左右边界。通用工作区宽度上限为 1480 像素，水平内边距随视口在 24 至 40 像素间调整，宽度不超过 760 像素时取 16 像素。首页输入框对齐横幅内沿。进入对话后，问题、回答和输入框以 `--reading-width` 限宽。对话标题为右侧的协作和任务入口留出空间，过长时截断显示。正文中的标题、来源或长路径允许换行。表格、代码和附件条各自滚动，避免整页横向滚动。
- 使用 `--ink`、`--muted` 及 `--link` 区分正文、说明和链接。主按钮沿用深蓝色，链接和焦点单独标色。警告、成功和危险操作保留明确文字。普通文字与实际底色的对比度目标为 4.5∶1，大字为 3∶1。叠加插画时检查实际背景。键盘焦点用 `--focus-ring` 标出。
- 每个区域先显示任务或对象名称，再给出状态和可用操作。协作中断时突出可执行的处理步骤。报告和识别结果有多种格式时，用[格式选择](../../frontend/src/shared/FormatActions.tsx)收纳下载操作。空列表用一句话说明，创建入口与有数据时保持在同一位置。图标用于区分对象、指示状态或操作，避免重复标题和按钮文字。
- 辅助说明按需展示。简短解释由[帮助按钮](../../frontend/src/shared/HelpPopover.tsx)在当前内容里展开，给告警和操作留出位置。原文、编号和长说明放进就近的展开区。列表里重复的简介用一个入口统一切换。权限限制、操作后果、失败原因和恢复入口始终在相关操作旁可见。
- 聊天、智能体、协作、任务和模型页共用[思考档位名称](../../frontend/src/shared/reasoning.ts)。界面显示中文名称，提交与读取仍使用接口标识。可选范围以当前模型和操作为准。
- 同一组字段用 `--item-gap`，分组或提交前用较大的 `--section-gap`。容器已经设置间距时，去掉子项的重复外边距。宽屏智能体卡片用分区标题和阅读正文，窄屏首页卡片改用小标题和紧凑说明。
- [登录页样式](../../frontend/src/styles.css)随应用入口加载。用无登录记录的新窗口直接打开首页，在高度超过 560 像素的桌面和窄屏上核对天文台横幅、32 像素的星轨图标和完整的 LyraFlock 字样。登录按钮上下等距，桌面和平板各 34 像素，手机各 28 像素，高度不超过 560 像素时各 22 像素并隐藏横幅。长表单给固定操作栏预留滚动空间，短屏让操作栏随内容滚动。用 Tab 走完表单，确认焦点和错误提示都能看见。
- 通用控件默认高 40 像素，粗指针环境按 44 像素布局。紧凑工具栏可按容器调整按钮宽度，弹层内的表单沿用通用尺寸。弹窗独立滚动，关闭后焦点回到触发处。
- 复制单个区块时，鼠标悬停或键盘聚焦会显示 32 × 32 像素的按钮。触屏上轻点段落、代码或表格，在该区块下方选择复制。长表可横向滚动，复制按钮不遮住正文。整项复制与区块复制的内容和范围完全相同时只显示整项入口。
- 从「正文」按 ↓ 进入区块复制，上下键切换，Home 和 End 跳到首末区块，Enter 或空格复制，Esc 返回正文。验证时分别试键盘聚焦、点击和选择相邻文字。实现见 [MarkdownText](../../frontend/src/shared/MarkdownText.tsx)。

修改后先运行[排版测试](../../frontend/src/shared/typography.test.ts)，再检查桌面和手机上的换行，覆盖窄至 320 像素的屏幕、横屏和放大显示。首页卡片会随内容区宽度自动换列，导航展开和折叠时都要看。分别在 920 和 921 像素宽度下检查资料筛选与近期上传，确保比对资料时能直接看到冲突处理选项。

附件和原文预览共用[缩放控件](../../frontend/src/materials/DocumentViewport.tsx)。在手机上放大 PDF 或图片，查看细节，再依次试试恢复适宽、切换文件和退出预览。打开「知识库」里的「选择文档」，滚动长列表时，选中数量和应用按钮应始终可见。连续两次按 Esc 应依次退出两层界面，并保留草稿。

## 地址与组件如何对应

[工作区声明](../../frontend/src/shared/workspaces.ts)和[路由器](../../frontend/src/shell/router.ts)维护片段地址。未识别的工作区回到聊天。地址只保留定位所需的引用和显示选项，不存文件名、正文、令牌或草稿。例子 `#/tasks?task_ref=task_example&round_number=2` 在重载后从服务器读取相应任务和轮次，轮号必须为正的安全整数。

下表给出定位用的代表操作，路径均相对 `/business-workbench-api/v1`。完整参数、错误和权限以[生成的客户端合同](../../frontend/src/api/contract.generated.ts)、[类型](../../frontend/src/api/schema.generated.ts)和实际服务端为准。

| 工作区或入口                                     | 主要组件与职责                                                                                                                                                                                                            | 代表操作                                                                                                                                |
|--------------------------------------------------|---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|-----------------------------------------------------------------------------------------------------------------------------------------|
| 登录及引导                                       | [AccountShell](../../frontend/src/shell/AccountShell.tsx) 取得身份，应用壳读取能力和状态                                                                                                                                  | `GET /account/session`、`POST /account/login`、`GET /bootstrap`                                                                         |
| `chat`                                           | [ConversationPage](../../frontend/src/chat/ConversationPage.tsx) 组织页面，[历史](../../frontend/src/chat/useConversationHistory.ts)负责切换与翻页，[提交](../../frontend/src/chat/useMessageSubmission.ts)管理重试与恢复 | `POST /conversations`、`POST /conversations/{conversation_id}/messages`                                                                 |
| `agents`                                         | [目录](../../frontend/src/agents/AgentDirectory.tsx)和[编辑面板](../../frontend/src/agents/AgentEditorPanel.tsx)区分选择与管理                                                                                            | `GET /agents`、`PUT /agents/{agent_id}`、`PUT /conversations/{conversation_id}/agent`                                                   |
| 会话内的协作区                                   | [CollaborationHub](../../frontend/src/collaboration/CollaborationHub.tsx)编辑计划，[GroupBoard](../../frontend/src/collaboration/GroupBoard.tsx)显示依赖与分支控制                                                        | `POST /conversations/{conversation_id}/collaborations/plan`、`POST /conversations/{conversation_id}/collaborations/{group_ref}/control` |
| `tasks`                                          | [TaskPage](../../frontend/src/tasks/TaskPage.tsx)管理列表、轮次和原会话链接                                                                                                                                               | `GET /tasks`、`GET /tasks/{task_ref}/rounds/{round_number}`                                                                             |
| `materials`、`admin`、`evaluation`、`processing` | [知识工作区](../../frontend/src/knowledge/KnowledgeWorkspace.tsx)按空间进入资料、管理、评测和处理中心                                                                                                                     | `GET /knowledge/catalog/{view}`、`GET /knowledge/spaces/{space_ref}/publication/draft`                                                  |
| `preview`、`recycle`                             | [资料查看器](../../frontend/src/materials/MaterialViewer.tsx)定位原文，[回收站](../../frontend/src/recycle/RecyclePage.tsx)分开会话与资料                                                                                 | `GET /knowledge/spaces/{space_ref}/source-versions/{source_version_ref}/preview`、`GET /conversations/trash`                            |
| `ocr`                                            | [OcrPage](../../frontend/src/ocr/OcrPage.tsx)组织批次、图片、尝试和结果                                                                                                                                                   | `POST /ocr/batches`、`POST /ocr/batches/{batch_ref}/submit`                                                                             |
| `internal-tools`、`business-tools`、`mcp-tools`  | [PluginPage](../../frontend/src/plugins/PluginPage.tsx)按来源分组，区分保存、启用和试调                                                                                                                                   | `GET /plugins/{plugin_id}/configuration`、`POST /plugins/{plugin_id}/apply`                                                             |
| `accounts`、`models`、`diagnostics`              | [账号](../../frontend/src/shell/AccountManagement.tsx)、[模型](../../frontend/src/models/ChatModelsPage.tsx)与[运行中心](../../frontend/src/diagnostics/RuntimeCenter.tsx)各自读写                                        | `GET /account/accounts`、`GET /models`、`GET /diagnostics/overview`                                                                     |

## 四类状态的归属

1. **身份与保护值**　[客户端](../../frontend/src/api/client.ts)按会话维护请求保护信息和 `sessionGeneration`。读会话与延长活动分开。可见页面定期只读复核，窗口重新聚焦、身份通知和会话到期也会触发核对。明确失效时撤下原页面。账号或授权修订切换后，旧代次的迟到请求不能回填新页面。具体规则见[跨窗切换](../../src/business_workbench/README.md#浏览器身份切换)。
2. **未提交编辑**　首页和每个会话分别保留正文、待发附件、资料选择与本条服务。切回时，[资料面板](../../frontend/src/chat/MessageFiles.tsx)和[服务面板](../../frontend/src/chat/McpSelection.tsx)重新核对可用性。浏览器重载不会恢复未发送正文。模型、知识或角色编辑页通过导航保护处理未保存内容，受权限变化影响时必须重新取数。
3. **待核对的操作**　首发先创建会话再提交消息。[消息恢复记录](../../frontend/src/chat/messageSubmissionRecovery.ts)在 `sessionStorage` 里按账号保存会话、请求键、资料、交互和 MCP 选择等关联信息。[补答恢复](../../frontend/src/tasks/taskInputRecovery.ts)另按任务分区。记录不是离线正文副本。响应不确定时通过原身份查询。会话创建与消息提交分别判断，不能在消息回执丢失时重新建会话。
4. **已受理状态**　[角色选择](../../frontend/src/agents/useAgentWorkspace.ts)在空白页暂存，本次已有会话则先取当前选择修订再提交。只有服务端确认后才采用新选择。切换角色影响后续新任务。历史任务、继续和补答保留原角色。并行任务在[活动区](../../frontend/src/chat/ActiveTasks.tsx)按任务展示，协作依赖由[组状态](../../frontend/src/collaboration/useGroups.ts)管理。一个分支等待不会使其他分支显示为同一条追问。

[会话历史](../../frontend/src/chat/useConversationHistory.ts)负责列表、选择、详情与翻页，请求结束时核对当前选择、账号和删除状态。[工作台](../../frontend/src/shell/WorkbenchShell.tsx)持有输入区当前应用的资料范围。[聊天页](../../frontend/src/chat/ConversationPage.tsx)在切换会话时通过[提交逻辑](../../frontend/src/chat/useMessageSubmission.ts)把最新选择保存到离开的草稿，再恢复目标草稿的选择。

从首页成功创建协作后，新会话输入区沿用当前范围，首页草稿仍保有自己的选择。协作步骤使用哪些资料由计划单独决定。回到首页时，只恢复选择，不沿用先前的权限判断。资料已失效时保留原选择并提示调整。相关检查见[草稿切换与发送](../../frontend/src/chat/ConversationPage.knowledge.test.tsx)和[资料选择与权限](../../frontend/src/chat/MessageFiles.test.tsx)。

原请求键、回执和恢复轮询由提交逻辑管理。页面隐藏时停止轮询，服务端操作仍可继续。重新显示时按原键查收，迟到的响应不能恢复已删除的会话。

## 正文订阅与断线恢复

[共享轮次读取器](../../frontend/src/tasks/taskRoundReads.ts)管理进度、轮次正文与流。聊天和任务中心分别订阅，最后一个订阅者离开时停止对应的读取。[历史事件](../../frontend/src/tasks/roundEvents.ts)独立分页，不能用事件时间线拼接答案正文。

重试后若发现聊天卡片和原消息的引用数不同，先核对轮次。[任务卡片](../../frontend/src/tasks/useTask.ts)仅在消息标识与任务进度中的 `latest_message_id` 一致时跟随当前轮次，否则沿用卡片指定的轮次。[任务结果](../../frontend/src/tasks/TaskResult.tsx)根据该轮各项输出采用的引用编号显示出处。具体接口和撤权后的检查方法见[追问和原页](../module_design/knowledge.md#追问和原页)。

```mermaid
flowchart TD
    A["确定账号、任务和轮次"] --> B["读取授权进度与轮次"]
    B -->|正在生成| C["订阅正文 SSE"]
    C -->|同一草稿和连续序号| D["合并临时正文"]
    D -->|连续成功终帧| E["读取该轮正式结果"]
    B -->|已有交付| E
    E -->|再次核权通过| F["替换正文并开放引用"]
    C -->|网络中断| G["保留最后完整帧的游标"]
    G -->|当前订阅仍有效| C
    C -->|游标过期| H["清除草稿与游标"]
    H --> B
    C -->|撤权或协议错误| I["清除草稿并显示错误"]
    E -->|授权失效| I
```

`taskAnswerStream` 请求 `GET /tasks/{task_ref}/rounds/{round_number}/stream`。续读时携带 `Last-Event-ID`。忽略已消费的序号，增量必须对应正在生成的同一草稿且序号连续。出现撤回、缺口或另一轮结果不能直接沿用先前草稿。连续的成功终帧可保留临时文本等待正式结果替换。重连和刷新都不代表用户要求重跑任务。取消是[显式控制动作](../../frontend/src/tasks/TaskControls.tsx)。

## 修改后如何定位回归

导航与重载看[路由测试](../../frontend/src/shell/router.test.tsx)和[侧栏](../../frontend/src/shell/WorkbenchNavigation.test.tsx)。身份失效看[账号壳](../../frontend/src/shell/AccountShell.test.tsx)。窗口与回执看[聊天详情](../../frontend/src/chat/ConversationPage.details.test.tsx)。跨页共享与并行看[任务切换](../../frontend/src/shell/WorkbenchShell.tasks.test.tsx)、[结果](../../frontend/src/tasks/TaskResult.test.tsx)和[协作](../../frontend/src/collaboration/CollaborationHub.test.tsx)。这些阅读入口不替代桌面、手机、慢网和键盘操作的浏览器验收。
