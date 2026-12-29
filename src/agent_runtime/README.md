# Agent 执行核心

本模块源自 Agent Runtime（版本 `b2445d2`），现随智能体平台一起维护。
如果结构化请求超过上限，执行器会在发送前停止。即使保存过程被中断，系统也会保留取消原因。源码包清单的调整仅用于独立分发。
平台和执行器对消息格式、可用容量、执行预算和流式输出遵循同一套约定。平台目录保存授权策略，
通过 [RuntimeCatalog](../app/application/tasks/runtime_catalog.py) 列出任务可选的操作。每次实际发出请求前，系统都会重新检查权限。
同一任务树只应恢复当前版本的快照，换版前需结束所有旧任务。

**从工作台追踪任务**　在[应用层](../app/README.md)找到任务、输入和执行策略，再按[任务执行流程](../../docs/module_design/task_execution.md)查看每一轮模型调用、工具操作及其结果。[协作服务](../app/application/collaboration/service.py)维护会话中各步骤的依赖关系。单个任务再委派工作时，仍受原任务的权限和预算限制。

本包调度原生模型轮次、完整工具批次和独立子任务，并管理共享资源预算。模型消息、工具与轮次 DTO
定义于 `agent_contracts.runtime.native_model`。任务应用通过注入端口提交目标、保存私有快照、
检查当前授权并投影最终结果；核心不解释知识、会话或模型厂商的业务字段。
`RuntimeJob` 表示执行树中的根任务或子任务；业务成员身份由应用授权端口核验。

- 模型端口返回完整助手轮次，包括全部工具调用及可选私有续接状态。
- 每个返回值都须匹配原工具调用的身份和名称。收齐本批次结果后，执行核心才发起下一次模型调用。
- 模型协议保留提供方的调用 ID。首次派发另行保存独立执行身份，每次尝试由该身份及尝试序号确定，
  不同任务和后续任务轮可复用提供方 ID。恢复沿用已保存的执行身份，尚未派发的调用在首次派发时取得身份。
  `agent.read` 和 `agent.wait` 返回当前调用的 `call_attempt_ref`，应用可用它定位父任务已采用的结果。
- 每次模型请求共用一组已选工具规格。应用端口据此提供业务上下文，可在模型请求中暂缓展示专用工具。实际调用仍按当前授权和原轮合同校验。
  请求按中立 UTF-8 JSON 字节投影。较早正文可折叠为原消息索引，过大的旧工具批次可整批移出。原消息保存在任务快照中。
  工具阶段首次折叠或移出时，请求同时提供回执说明和 `agent.read_context`。回读页按原消息索引返回正文或公开调用信息及分页位置。
  当前任务工具轮附带的文字尚未作为回答交付，不进入后续请求的助手正文；工具调用、结果和私有续接仍按原身份保留。
  授权回读当前助手草稿时，回执明确标记该内容未交付。
  无工具正文阶段由应用端口提供已选依据：可复用当前可见工具返回时，在原位置提供材料视图；
  已折叠、已移出或同任务前轮的材料通过独立宿主观测配对提供，保留旧交换的折叠和移出状态。
  必要依据与当前时钟观测分别计入请求容量，原消息及回读索引保持不变；回执中不列回读入口。
  正文阶段的必要依据不再折叠，实际请求无法容纳时返回容量错误。
  应用端口可指明已被替代的整次交换。核心在计算请求容量前移出其调用和回执，持久消息及索引保留。
  同一回读工具多次返回完全相同的快照页时，可见请求只保留最近一份，较早的回执标明相同结果的消息位置。
  `required_message_indices` 保护当前目标及原追问、补答。较早的会话历史仍可折叠。
  必要正文不按文案识别或截断，具体适配器继续核最终协议请求大小，无法装入的输入仍明确失败。
  提供方精确分词确认超限且尚未生成时，运行器先折叠较早正文；仍超限再使用允许的最小投影。
  容量恢复最多产生两级严格缩小的候选，索引随失败步骤持久保存。每次模型尝试计入原轮额度，
  本地计算候选不派发模型或业务工具。最小投影仍超限时返回容量错误。
- 模型适配器负责具体协议、端点、厂商参数和续接字段。续接状态仅在私有执行路径使用。
- 核心依赖标准库及稳定中立合同，不导入应用、知识实现、模型实现或工作台界面。
- 每轮 assistant 及全部调用先持久保存，再逐个派发。恢复复用已完成结果；工具阶段的模型结果未知时暂停，
  工具外呼只有在所有者明确承诺可安全重试时才重发。重试继续消耗原根预算。
- 工具端口返回 `response_context_json` 后，核心保存该生成上下文并关闭工具与委派。
  成功的单独准备调用明确声明同轮文字为完整答复时，该正文直接进入最终校验；尚未完成的正文由应用保留为本次答复开头，下一次模型调用仅续写其余内容。没有正文时生成完整答复。仅当宿主通过 `prepared_without_text` 确认已登记的单项工具回执支持直接排版时，执行器才会跳过这次生成。
  普通正文增量均交给注入的 `receive_content` 端口，完整轮次由 `finalize` 校验；是否需要声明、
  是否公开增量以及内容安全归应用层负责，执行核心不以生成上下文是否存在决定公开资格。
  无工具正文的响应经提供方确认为无效时，应用撤回草稿，核心沿原声明和修订要求再生成一次。再次无效时以 `model_response_invalid` 暂停根任务。
  对结构化请求，提供方明确返回空响应时，核心只在原结构下重试一次。无法保留结构时按容量限制处理。
  修正只重新请求模型，保留已执行工具的回执。未知结果和其他无效结构化响应不触发空响应修正。
  进程恢复时，未完成的正文生成沿原上下文继续。纠正调用已派发且结果未知时暂停。每次新调用均消耗原轮剩余预算。
  完整正文已保存时直接进入 `finalize`。校验前后均核权，通过后采用。
  正文修正要求和截断通知以宿主调用与结果对随快照保存。当前纠错正文在容量折叠时保持可读，
  模型按原目标和剩余额度生成下一份答复。业务工具账本只累计实际派发。
- 委派先保存独立子任务，再创建异步 worker 并返回引用；当前任务有自己的子任务后，模型才看到 `agent.read` 和 `agent.wait`。
  参数仅为 goal/role；授权范围沿根任务继承，各任务直接回读自己的观察，父采用子结果后获得自己的观察。
  委派深度、活动子任务数和模型、工具、委派次数受原轮共享额度约束。默认值见[运行参数](../../docs/governance/message_execution_recovery.md#默认运行参数)。
- 应用用 `task_*` Settings 构造 `RuntimeConfiguration`，在受理时冻结该轮时长及额度。
  恢复不重新读取当前配置；检索、验证和综合共用原轮调用余额，单模型调用额度也允许受理。
- 根租约和版本校验由 journal 端口原子执行。每个任务结束都关闭其活动后代，迟到结果不能越过已关闭任务。
  应用暂停、失败和取消也在失效 claim 的事务中终止私有快照中的活动任务；启动拒绝脱离活动父任务的子任务。
- 注入端口以 `RuntimeExecutionInterrupted` 派生异常报告根级失权、依赖不可用或原轮截止耗尽。任何任务遇到此中断，
  核心都保留原异常，在下一调度或采用边界中止根执行，包括持久保存返回时；应用拥有者决定撤销或暂停。
  普通子任务失败仍作为局部结果交回父任务。
- 应用校验可返回中立的 `BLOCKED` 结果及原因；核心将收据、任务阻断和活动后代的取消作为一次快照变更持久化。
  根任务的最终状态由应用执行者核权后投影到公开任务；子任务的状态与原因由父任务通过 read/wait 读取。
  输出规则、无效提交的重复比较和公开拒绝解释归应用层，核心不检查答案正文。

## 上游许可

```text
MIT License

Copyright (c) 2026 Agent Runtime contributors

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

<!-- BEGIN GENERATED: scripts.docs.sync_repository_responsibilities -->
<!-- GENERATED BODY: repository-responsibilities/v2; DO NOT EDIT -->
> 目录与职责取自当前仓库文件，链接指向对应实现或说明。

<details>
<summary>展开目录与文件职责</summary>

- [\_\_init\_\_.py](__init__.py) — 可恢复的异步任务执行引擎。模型、工具、授权与快照存储由调用方提供。
- [catalog.py](catalog.py) — 本地工具的扁平参数目录。复杂或嵌套的 Schema 交给宿主实现 ToolCatalogPort。
- [configuration.py](configuration.py) — 新任务在受理时确定截止时间和共享额度，恢复时使用已保存的快照。
- [context.py](context.py) — 按中立请求的 UTF-8 JSON 容量投影消息。保留原消息供授权回读。
- [delegation.py](delegation.py) — 委派参数的取值范围由工具声明与执行端共用。
- [engine.py](engine.py) — 原生模型轮次、完整工具批次和独立子任务调度。所有持久改变经过注入 journal。
- [errors.py](errors.py) — 中立执行中断与模型端口失败。业务拥有者保留失败语义，不公开私有模型状态。
- [execution\_budget.py](execution_budget.py) — 运行时和宿主共享同一套中立合同，包含消息类型和调用上下文。
- [execution\_ports.py](execution_ports.py) — 执行器注入的持久化、业务工具、授权和答案端口。核心不导入具体业务。
- [local.py](local.py) — 显式选用的本地适配器。只处理可信输入，无持久化和访问控制保障。
- [model\_output.py](model_output.py) — 运行时和宿主共享同一套中立合同，包含消息类型和调用上下文。
- [native\_model.py](native_model.py) — 运行时和宿主共享同一套中立合同，包含消息类型和调用上下文。
- [ports.py](ports.py) — 模型轮次端口。模型实现和应用组装依赖此合同，核心不依赖具体提供方。
- [snapshot.py](snapshot.py) — 将受信任的本地任务快照编码为 JSON，恢复时重新核对每层对象的类型与约束。
- [state.py](state.py) — 原生执行的私有耐久快照。每个子任务拥有目标、消息、调用和生命周期。
- [strict\_json.py](strict_json.py) — 解析及稳定编码模型消息、工具参数和快照的 JSON。
- [tool\_catalog.py](tool_catalog.py) — 工具与操作的不可变定义。模型、授权、执行绑定及管理输出共用同一身份。
- [tool\_dispatcher.py](tool_dispatcher.py) — 全部模型工具共用的登记、参数准入及派发。不解释领域权限或持久化数据。
- [tool\_specs.py](tool_specs.py) — Agent 编排工具的唯一规格。不导入业务、Schema 框架或执行资源。
- [transitions.py](transitions.py) — 单次提交中的状态变化。这里只构造新快照，调度、授权和持久化由引擎负责。

</details>
<!-- END GENERATED: scripts.docs.sync_repository_responsibilities -->
