# LyraFlock 产品预览

青禾书店的周末读书会只有 **48 个座位**，却有 **56 人报名**。店员林岚用 LyraFlock 安排现场分工，再让三个智能体一起核对名额、起草通知并汇总结果。

![工作台里选中了活动统筹助手。最近任务显示名额复核、读者通知和汇总均已完成。](images/workbench.png)

<sub>截图来自 LyraFlock v1.0.0 的普通成员工作台。书店、人物和报名数据均为虚构，回答由测试模型提供。点击任一截图可查看原图。</sub>

## 为门店创建一个智能体

**智能体广场**　林岚把常用的数据分析助手和写作助手加入收藏。她还创建了一个活动统筹助手，专门处理门店的日常活动。

![智能体广场里的六个预置助手和一个个人智能体，星标标出林岚收藏的三个助手。](images/agent-gallery.png)

**角色与引导**　每次办活动都要核对场地和人数，林岚把这条要求写进角色指令。她还写明，加场和调整预算由店长决定。

![活动统筹助手的角色指令、职责范围、回答风格、开场白和三个推荐问题。](images/agent-editor.png)

## 把现场分工交给一个助手

林岚告诉助手谁负责签到、场地和主持。助手按时间排出分工表，方便值班同事查阅。确认无误后，林岚可以直接复制表格，或把回答保存为 Markdown 文件。

![对话中的分工表列出三位同事在 14:30 签到、15:00 开场和 16:30 散场时的安排。](images/conversation.png)

## 让三个智能体分工协作

**手动编排**　核对名额和起草通知可以同时进行。林岚在第三步选中前两步，要求活动统筹助手等两份结果都到齐后再汇总。

![汇总步骤同时勾选了名额复核和起草读者通知两项前置步骤。](images/workflow.png)

**协作记录**　数据分析助手正在核对名额，写作助手正在拟通知。活动统筹助手还在等这两项结果。林岚可以关闭窗口去做别的事，任务会在后台继续执行。

![协作记录显示前两个助手正在执行任务，第三个助手正在等待前置步骤完成。](images/collaboration.png)

## 在任务中心核对结果

**任务结果**　48 人确认参加，8 人候补。林岚核对通知里的时间和地点，确认读者应在周六 14:30 到青禾书店二楼签到，活动于 15:00 开始。

![任务中心显示三项任务均已完成，汇总结果列出了确认和候补人数以及签到通知。](images/task-result.png)

**执行记录**　想知道汇总花了多长时间，可以打开执行详情，分别查看模型调用和结果核验的耗时。模型服务上报用量时，这里也会显示输入和输出的词元数。

![汇总任务的执行记录，包含模型调用和结果核验两个步骤。](images/execution-log.png)

---

想自己试一试？从[创建自己的智能体](../getting_started.md#创建自己的智能体)开始，或直接了解[如何让多个智能体协作](../getting_started.md#让多个智能体协作)。

<!-- 截图按功能命名。重拍前先确认工作台显示「运行就绪」，再打开所需的页面或弹窗。沿用 images/ 中的原文件名，核对图注和替代文字。项目首页复用 workbench.png。 -->

<!-- BEGIN GENERATED: scripts.docs.sync_repository_responsibilities -->
<!-- GENERATED BODY: repository-responsibilities/v2; DO NOT EDIT -->
> 目录与职责取自当前仓库文件，链接指向对应实现或说明。

<details>
<summary>展开目录与文件职责</summary>

- **[images/](images)**
  - [agent-editor.png](images/agent-editor.png) — 为活动统筹助手设置职责、回答风格、开场白和推荐问题。
  - [agent-gallery.png](images/agent-gallery.png) — 在智能体广场查看平台助手和个人创建的活动统筹助手。
  - [collaboration.png](images/collaboration.png) — 查看两个助手并行执行任务时，活动统筹助手等待前两项结果的状态。
  - [conversation.png](images/conversation.png) — 活动统筹助手按签到、开场和散场的时间列出现场分工。
  - [execution-log.png](images/execution-log.png) — 查看汇总任务的模型调用和结果核验记录，核对各步骤耗时。
  - [task-result.png](images/task-result.png) — 在任务中心核对确认人数、候补人数和读者签到通知。
  - [workbench.png](images/workbench.png) — 在工作台选择智能体、发起对话，查看读书会的三项任务。
  - [workflow.png](images/workflow.png) — 把名额复核和起草通知设为汇总步骤的两项前置任务。

</details>
<!-- END GENERATED: scripts.docs.sync_repository_responsibilities -->
