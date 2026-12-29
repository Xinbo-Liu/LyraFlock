# 平台数据契约与工具目录

这里保存了平台领域模型、任务事件、工具管理数据结构和工具目录的快照，便于对照实际实现检查数据格式。工作台的 HTTP 接口说明由同源 FastAPI 路由生成，详见[工作台 OpenAPI](../src/business_workbench/openapi.json)。

要了解一次智能体调用的经过，先查[角色版本](../docs/module_design/agent_management.md)，确定当时允许执行哪些操作。再看[任务步骤](../docs/module_design/task_execution.md)，找到本次调用的输入和执行记录。工具目录列出宿主提供的操作，接口和事件定义则说明如何理解这些记录。

## 职责

- [领域结构](schemas/)描述平台内使用的身份上下文、会话、附件、任务及事件等数据。可用的 HTTP 操作和权限以工作台登记为准。
- [工具目录](tools/model_catalog.json)由内置工具定义生成，配合[工具管理结构](tools/management/schemas/)用于查询与比较。实例中实际可调用的工具还受启用状态、组织、智能体授权和本次选择限制。
- [工作台接口校验](../scripts/contracts/verify_workbench.py)同时检查路由、权限、接口快照和平台数据契约。浏览器只通过工作台的同源接口访问平台。

## 更新与验证

在仓库根目录准备好 Python 和前端依赖。修改模型或路由后从定义重新生成，逐项审查差异。快照只包含公开的数据结构与合成示例，禁止写入账号凭据、私有地址和用户材料。

```sh
uv run --no-sync python -B -m scripts.contracts.export_contracts --write
cd frontend
npm run generate:api-types
npm run check:api-types
cd ..
uv run --no-sync python -B -m scripts.contracts.verify_workbench
```

仅检查数据契约可运行 `uv run --no-sync python -B -m scripts.contracts.export_contracts --check`。生成器、检查和测试在开发或构建时运行，服务启动时不读取本目录中的 HTTP 路由定义。

<!-- BEGIN GENERATED: scripts.docs.sync_repository_responsibilities -->
<!-- GENERATED BODY: repository-responsibilities/v2; DO NOT EDIT -->
> 目录与职责取自当前仓库文件，链接指向对应实现或说明。

<details>
<summary>展开目录与文件职责</summary>

- **[schemas/](schemas)**
  - **[capabilities/](schemas/capabilities)**
    - [capability\_catalog\_data.schema.json](schemas/capabilities/capability_catalog_data.schema.json) — CapabilityCatalogData 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
    - [capability\_item.schema.json](schemas/capabilities/capability_item.schema.json) — CapabilityItem 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
    - [capability\_limitation.schema.json](schemas/capabilities/capability_limitation.schema.json) — CapabilityLimitation 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
  - **[context/](schemas/context)**
    - [trusted\_context.schema.json](schemas/context/trusted_context.schema.json) — TrustedContext 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
  - **[conversation/](schemas/conversation)**
    - [attachment\_create.schema.json](schemas/conversation/attachment_create.schema.json) — AttachmentCreate 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
    - [attachment\_data.schema.json](schemas/conversation/attachment_data.schema.json) — AttachmentData 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
    - [conversation\_citations\_data.schema.json](schemas/conversation/conversation_citations_data.schema.json) — ConversationCitationsData 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
    - [conversation\_create\_data.schema.json](schemas/conversation/conversation_create_data.schema.json) — ConversationCreateData 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
    - [conversation\_delete\_data.schema.json](schemas/conversation/conversation_delete_data.schema.json) — ConversationDeleteData 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
    - [conversation\_detail\_data.schema.json](schemas/conversation/conversation_detail_data.schema.json) — ConversationDetailData 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
    - [conversation\_list\_data.schema.json](schemas/conversation/conversation_list_data.schema.json) — ConversationListData 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
    - [conversation\_message\_create.schema.json](schemas/conversation/conversation_message_create.schema.json) — ConversationMessageCreate 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
    - [conversation\_message\_data.schema.json](schemas/conversation/conversation_message_data.schema.json) — ConversationMessageData 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
    - [conversation\_message\_display.schema.json](schemas/conversation/conversation_message_display.schema.json) — ConversationMessageDisplay 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
    - [conversation\_message\_history\_item.schema.json](schemas/conversation/conversation_message_history_item.schema.json) — ConversationMessageHistoryItem 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
    - [conversation\_message\_knowledge.schema.json](schemas/conversation/conversation_message_knowledge.schema.json) — ConversationMessageKnowledge 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
    - [conversation\_summary\_data.schema.json](schemas/conversation/conversation_summary_data.schema.json) — ConversationSummaryData 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
    - [display\_action.schema.json](schemas/conversation/display_action.schema.json) — DisplayAction 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
    - [display\_card.schema.json](schemas/conversation/display_card.schema.json) — DisplayCard 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
    - [message\_ref\_summary.schema.json](schemas/conversation/message_ref_summary.schema.json) — MessageRefSummary 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
  - **[readiness/](schemas/readiness)**
    - [material\_readiness\_registry.schema.json](schemas/readiness/material_readiness_registry.schema.json) — MaterialReadinessRegistry 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
  - **[runtime/](schemas/runtime)**
    - [error\_envelope.schema.json](schemas/runtime/error_envelope.schema.json) — ErrorEnvelope 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
    - [error\_object.schema.json](schemas/runtime/error_object.schema.json) — ErrorObject 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
    - [health\_data.schema.json](schemas/runtime/health_data.schema.json) — HealthData 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
  - **[tasks/](schemas/tasks)**
    - [task\_answer\_stream\_error.schema.json](schemas/tasks/task_answer_stream_error.schema.json) — TaskAnswerStreamError 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
    - [task\_answer\_stream\_event.schema.json](schemas/tasks/task_answer_stream_event.schema.json) — TaskAnswerStreamEvent 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
    - [task\_continuation\_data.schema.json](schemas/tasks/task_continuation_data.schema.json) — TaskContinuationData 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
    - [task\_continue.schema.json](schemas/tasks/task_continue.schema.json) — TaskContinue 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
    - [task\_control.schema.json](schemas/tasks/task_control.schema.json) — TaskControl 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
    - [task\_create.schema.json](schemas/tasks/task_create.schema.json) — TaskCreate 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
    - [task\_event\_data.schema.json](schemas/tasks/task_event_data.schema.json) — TaskEventData 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
    - [task\_events\_data.schema.json](schemas/tasks/task_events_data.schema.json) — TaskEventsData 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
    - [task\_list\_data.schema.json](schemas/tasks/task_list_data.schema.json) — TaskListData 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
    - [task\_progress\_data.schema.json](schemas/tasks/task_progress_data.schema.json) — TaskProgressData 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
    - [task\_progress\_event\_data.schema.json](schemas/tasks/task_progress_event_data.schema.json) — TaskProgressEventData 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
    - [task\_result\_data.schema.json](schemas/tasks/task_result_data.schema.json) — TaskResultData 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
    - [task\_round\_data.schema.json](schemas/tasks/task_round_data.schema.json) — TaskRoundData 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
    - [task\_summary\_data.schema.json](schemas/tasks/task_summary_data.schema.json) — TaskSummaryData 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
    - [tool\_result\_page.schema.json](schemas/tasks/tool_result_page.schema.json) — ToolResultPage 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
    - [tool\_result\_read.schema.json](schemas/tasks/tool_result_read.schema.json) — ToolResultRead 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
  - **[window/](schemas/window)**
    - [conversation\_create\_request.schema.json](schemas/window/conversation_create_request.schema.json) — ConversationCreateRequest 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
- **[tools/](tools)**
  - **[management/](tools/management)**
    - **[schemas/](tools/management/schemas)**
      - [tool\_catalog\_document.schema.json](tools/management/schemas/tool_catalog_document.schema.json) — ToolCatalogDocument 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
      - [tool\_description\_document.schema.json](tools/management/schemas/tool_description_document.schema.json) — ToolDescriptionDocument 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
      - [tool\_diff\_document.schema.json](tools/management/schemas/tool_diff_document.schema.json) — ToolDiffDocument 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
      - [tool\_instance\_snapshot.schema.json](tools/management/schemas/tool_instance_snapshot.schema.json) — ToolInstanceSnapshot 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
      - [tool\_status\_document.schema.json](tools/management/schemas/tool_status_document.schema.json) — ToolStatusDocument 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
      - [tool\_validation\_document.schema.json](tools/management/schemas/tool_validation_document.schema.json) — ToolValidationDocument 的 JSON Schema，供合同生成、载荷校验和跨端兼容检查消费。
  - [model\_catalog.json](tools/model_catalog.json) — 领域工具定义生成的完整软件目录，供宿主工具查询和语义差异比较消费。

</details>
<!-- END GENERATED: scripts.docs.sync_repository_responsibilities -->
