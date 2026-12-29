# 十种修改与排障路径

如果要调整内置角色，请从[新增智能体](#新增智能体)开始。要改变任务失败后的处理方式，请看[任务重试](#修改任务重试策略)。第一次改前端，可以先试试[修改菜单文案](first_change.md)。下面十个例子分别列出相关代码、可能受影响的数据以及何时可以恢复。

[技术文档](../README.md) · [请求链路](../architecture/execution_flow.md) · [维护约定](../governance/writing_conventions.md) · [验证选择](../../tests/README.md)

先找到决定当前行为的代码，再看它读写哪些记录、向外提供哪些接口。如果运行环境、接口和用户操作方式都不受影响，请按照[维护约定](../governance/writing_conventions.md)判断哪些说明需要更新。

## 新增智能体

如果只是想多一个可用的智能体，可以直接打开[智能体目录](../../frontend/src/agents/AgentDirectory.tsx)，在自己有管理权限的范围内创建。填写名称、简介、指令和所需能力，选好可用的资料和工具。保存并试用后，确认要发布的版本。成员能否使用它，还取决于所在组织、可见范围和资源权限。

需要随新实例预置时，从[初始配置](../../src/app/application/agents/defaults.py)追到[安装数据](../../src/app/infrastructure/agent_directory_ddl.py)。需要新增配置字段时再改[输入定义](../../src/app/schemas/agents.py)、[受理策略](../../src/app/application/agents/policy.py)和[编辑器](../../frontend/src/agents/AgentEditorPanel.tsx)。确认字段是否进入公开简介、内部版本或受理快照。检查[草稿和发布](../module_design/agent_management.md)、[试用与并发保存](../../tests/integration/tasks/test_agent_directory.py)及[角色权限](../../tests/unit/tasks/test_agent_policy.py)。已受理任务不能被新指令悄悄替换。

## 增加数据库字段

以 `app_core.workspace_agents` 的目录属性为例。先判断字段跟随角色身份还是跟随不可变版本。后者可能属于 `configuration_json`，要按[版本职责](../database_design/agents.md)决定是否需要关系字段。若确需加列，沿以下顺序检查。

1. 从[对象字典](../database_descriptions/conversation.md#workspace_agents)找到[安装定义](../../src/app/infrastructure/agent_directory_ddl.py)、[结构组合](../../src/app/infrastructure/app_schema.py)和[读写仓储](../../src/app/infrastructure/agent_directory.py)。核对类型、空值、默认值、首装预置、明确列清单、约束、索引以及冲突更新。查列名和位置解码两种使用方式。
2. 对照[发布身份](../../release/README.md)与[结构核验](../../src/app/infrastructure/postgres/catalog.py)处理当前域版本、指纹和目录预期。新环境直接创建当前结构。发现已占用的目标时拒绝初始化，不能通过改版本标记、覆盖数据或添加预发布版升级链解决。
3. 在[该域说明资源](../../src/app/infrastructure/conversation_store/descriptions.json)补齐 `table.column` 的语义和定义、读写来源。判断是否会影响权限、日志、删除、备份验证和同版本恢复。若对外可见，再跟踪响应模型、OpenAPI 和界面。
4. 在准备好项目依赖的仓库根运行[字典同步](../database_descriptions/README.md#维护与回滚)的生成与检查命令。表下的 SQL 由安装定义生成。涉及状态、索引访问方式或表间关系时再调整对应设计和图。只增加普通说明无需手工抄写一份 DDL。

[结构测试](../../tests/unit/storage/test_application_schema.py)与[说明资源测试](../../tests/unit/runtime/test_database_descriptions.py)检查不同层次。[实际 PostgreSQL 验证](../../tests/integration/storage/test_application_descriptions.py)用于核对真实环境上的目录及注释。离线生成只证明输入和文档一致。

## 修改任务重试策略

先分清依赖重读、运行时步骤恢复、用户显式继续和协作分支重算。分别沿[依赖故障](../../src/app/application/tasks/recovery.py)、[状态转换](../../src/agent_runtime/transitions.py)、[任务服务](../../src/app/application/tasks/service.py)与[调度器](../../src/app/application/collaboration/scheduler.py)查找所属判断。检查[原轮的截止、额度与回执](../database_design/tasks.md)，确认恢复不会重置预算、补发未知外呼或重复采用。显式继续需要独立请求身份和原轮条件。回归见[恢复分类](../../tests/unit/tasks/test_recovery.py)和[模型中断](../../tests/integration/tasks/test_model_recovery.py)。

## 新增模型提供方

先判断新服务是否属于[已有协议](../module_design/model_gateway.md)。只增加已支持的模型时，登记实际能力和容量即可。新增协议才需要实现[编译器、配置与工厂](../../src/model_gateway/providers/contracts.py)，接入[注册清单](../../src/model_gateway/providers/catalog.py)，核对部署绑定、网络准入、凭据、就绪、关闭及配置管理是否也支持该协议。原生请求、流、工具往返、用量和错误要映射到中立合同。查看[提供方准备](../../tests/unit/model_gateway/test_provider_planning.py)与[工具轮次](../../tests/unit/model_gateway/test_native_tools.py)。上线前另以真实端点验证声明组合，包括不支持的能力能否在派发前被拒绝。

## 增加 MCP 工具

从[宿主准入与试调](../plugins/mcp-operations.md)查目标、认证、只读操作和预算。探测远端目录，在授权范围内选择工具，保存并确认实际生效修订。[输入和输出合同](../../src/app/infrastructure/plugins/mcp/contracts.py)决定可接收的数据，[运行时](../../src/app/infrastructure/plugins/mcp/runtime.py)核对派发边界。验证时分开记录发现、试调、会话调用、历史读取和拒绝。用受控服务侧记录核对调用次数。参见[结果读取](../module_design/tools.md#一次业务调用)、[HTTP 合同](../../tests/integration/plugins/test_mcp_http.py)和[结果授权](../../tests/unit/tasks/test_tool_result_access.py)。

## 修改知识检索策略

先确认[检索工具](../../src/knowledge_base/application/agent_tools/tools.py)是否已发出查询。`invalid_query_correlation` 表示工具在发送前拒绝了请求。请先检查任务是否保留了有效的会话和用户消息标识。

查询已发出时，从[查询核心](../../src/knowledge_base/application/query/core.py)检查路由、授权、[融合排序](../../src/knowledge_base/application/query/retrieval.py)和[证据筛选](../../src/knowledge_base/application/query/packing.py)，再检查[回答核验](../../src/app/application/tasks/runtime_answers.py)。调整召回策略后，仍要核对原文出处、使用权限和证据是否充分。索引格式有变化时还要检查构建、复用和读回，并对照[知识合同](../knowledge_base/README.md)确认是否涉及受控定义。

回归时核对[重号、无证据和权限变化](../module_design/knowledge.md)、[来源绑定](../../tests/unit/knowledge_base/query/test_query_binding_verification.py)与[排序精度](../../tests/unit/knowledge_base/query/test_rrf_decimal_context.py)。离线排序结果无法单独证明现场回答质量。

## 排查协作任务失败

先找组、步骤键和尝试号，按[分支回执](../database_design/collaboration.md)定位任务、轮次和结果修订。没有任务时检查领取、依赖或授权，有任务时再看调用状态与上游结果链。根据[状态裁决](../../src/app/application/collaboration/state.py)和[交接校验](../../src/app/application/collaboration/inputs.py)区分等待补答、依赖失效、已确认缺项与结果未知。沿[选择性重算](../module_design/collaboration.md#选择性重算)找受影响的下游。首次尝试计入四次上限，不能重跑未受影响且仍有效的成果。核对[协作测试](../../tests/integration/business_workbench/test_collaboration.py)和[自动规划](../../tests/integration/business_workbench/test_auto_collaboration.py)。

## 用户调岗或撤权

[账号管理](../../src/business_workbench/account_management.py)和[请求上下文](../../src/business_workbench/context.py)决定当前身份。检查会话撤销、组织分区、权限修订与跨窗通知。已受理任务保留原责任主体，再按当前权限判断能否执行或展示。对照[历史资料重授权](../../src/knowledge_base/application/query/reauthorization.py)核对旧会话、分享、引用、工具结果和下载。以原账号、新组织成员及无关账号分别检查。依据见[账号事务](../../tests/integration/business_workbench/test_account_transactions.py)、[执行身份](../../tests/integration/tasks/test_execution_identity.py)和[会话引用](../../tests/integration/tasks/test_conversation_citations.py)。

## 系统异常重启

先查[进程和就绪检查](../module_design/operations.md#三种互相独立的运行信号)，再查原存储身份、执行租约和消费者状态。按[任务执行器](../../src/app/application/tasks/runner.py)与[步骤日志](../../src/app/application/tasks/runtime_journal.py)判断原轮是否可恢复，有无已完成或结果未知的外呼。前端先读原提交身份和任务状态，不能把 SSE 重连实现成再次发消息。检查[中断分流](../module_design/task_execution.md#中断后选择正确动作)、[执行器回归](../../tests/unit/tasks/test_runner.py)和[前台竞争](../../tests/integration/tasks/test_foreground_control.py)。

## 恢复数据库备份

从[同版本空目标流程](../database_design/operations.md#同版本空目标流程)确认停写范围、来源代次、备份完整性和目标为空。按[受管恢复](../../scripts/postgres_backup/README.md#隔离恢复与演练)核对应用库、登记文件、最新治理账本、凭据撤销和上传清理。另按[知识副本范围](../../deploy/OPERATIONS.md#备份范围)匹配数据库、向量及资料文件。结合[恢复实现](../../scripts/operations/storage_generation/restore_validation.py)、[恢复校验测试](../../tests/unit/storage/test_restore_validation.py)和实际回执判定。演练完成后仍要比对可读与拒绝路径、文件摘要和删除记录。缺少一致性证据时保持隔离。

## 提交前按改动选择检查

文档内部链接、生成参考和正式接口变化按[日常维护](../governance/writing_conventions.md#按改动选择检查)处理。产品行为、数据结构、权限、运行依赖和真实服务的验证按[现有检查入口](../../scripts/validate_local.ps1)及对应专项选择。说明已核对的版本、范围、未执行项与风险。把当次环境记录留在交付材料中，长期设计页只保留可复用的判断方法。
