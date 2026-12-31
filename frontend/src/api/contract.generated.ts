/** 由业务工作台 OpenAPI 生成的运行调用契约；禁止手工编辑。 */
export const businessWorkbenchOperations = {
  "businessWorkbenchAccounts": {
    "method": "GET",
    "path": "/business-workbench-api/v1/account/accounts",
    "parameters": {
      "afterRef": {
        "name": "after_ref",
        "in": "query",
        "required": false
      }
    }
  },
  "businessWorkbenchAccountCreate": {
    "method": "POST",
    "path": "/business-workbench-api/v1/account/accounts",
    "parameters": {}
  },
  "businessWorkbenchAccountAudit": {
    "method": "GET",
    "path": "/business-workbench-api/v1/account/accounts/audit",
    "parameters": {
      "traceId": {
        "name": "trace_id",
        "in": "query",
        "required": false
      },
      "accountRef": {
        "name": "account_ref",
        "in": "query",
        "required": false
      }
    }
  },
  "businessWorkbenchAccountUpdate": {
    "method": "PUT",
    "path": "/business-workbench-api/v1/account/accounts/{account_ref}",
    "parameters": {
      "accountRef": {
        "name": "account_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchAccountResetPassword": {
    "method": "POST",
    "path": "/business-workbench-api/v1/account/accounts/{account_ref}/password",
    "parameters": {
      "accountRef": {
        "name": "account_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchActivity": {
    "method": "POST",
    "path": "/business-workbench-api/v1/account/activity",
    "parameters": {}
  },
  "businessWorkbenchSharingDirectory": {
    "method": "GET",
    "path": "/business-workbench-api/v1/account/directory",
    "parameters": {
      "kind": {
        "name": "kind",
        "in": "query",
        "required": true
      },
      "afterRef": {
        "name": "after_ref",
        "in": "query",
        "required": false
      },
      "organizationContextRef": {
        "name": "organization_context_ref",
        "in": "query",
        "required": false
      }
    }
  },
  "businessWorkbenchLogin": {
    "method": "POST",
    "path": "/business-workbench-api/v1/account/login",
    "parameters": {}
  },
  "businessWorkbenchLogout": {
    "method": "POST",
    "path": "/business-workbench-api/v1/account/logout",
    "parameters": {}
  },
  "businessWorkbenchChangePassword": {
    "method": "POST",
    "path": "/business-workbench-api/v1/account/password",
    "parameters": {}
  },
  "businessWorkbenchRevokeSessions": {
    "method": "POST",
    "path": "/business-workbench-api/v1/account/revoke-sessions",
    "parameters": {}
  },
  "businessWorkbenchSession": {
    "method": "GET",
    "path": "/business-workbench-api/v1/account/session",
    "parameters": {}
  },
  "businessWorkbenchAgents": {
    "method": "GET",
    "path": "/business-workbench-api/v1/agents",
    "parameters": {}
  },
  "businessWorkbenchCreateAgent": {
    "method": "POST",
    "path": "/business-workbench-api/v1/agents",
    "parameters": {}
  },
  "businessWorkbenchAgentEditor": {
    "method": "GET",
    "path": "/business-workbench-api/v1/agents/{agent_id}",
    "parameters": {
      "agentId": {
        "name": "agent_id",
        "in": "path",
        "required": true
      },
      "version": {
        "name": "version",
        "in": "query",
        "required": false
      }
    }
  },
  "businessWorkbenchChangeAgent": {
    "method": "PUT",
    "path": "/business-workbench-api/v1/agents/{agent_id}",
    "parameters": {
      "agentId": {
        "name": "agent_id",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchFavoriteAgent": {
    "method": "PUT",
    "path": "/business-workbench-api/v1/agents/{agent_id}/favorite",
    "parameters": {
      "agentId": {
        "name": "agent_id",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchBootstrap": {
    "method": "GET",
    "path": "/business-workbench-api/v1/bootstrap",
    "parameters": {}
  },
  "businessWorkbenchListConversations": {
    "method": "GET",
    "path": "/business-workbench-api/v1/conversations",
    "parameters": {
      "limit": {
        "name": "limit",
        "in": "query",
        "required": false,
        "default": 50,
        "minimum": 1,
        "maximum": 100
      },
      "beforeConversationId": {
        "name": "before_conversation_id",
        "in": "query",
        "required": false
      }
    }
  },
  "businessWorkbenchCreateConversation": {
    "method": "POST",
    "path": "/business-workbench-api/v1/conversations",
    "parameters": {}
  },
  "businessWorkbenchConversationTrash": {
    "method": "GET",
    "path": "/business-workbench-api/v1/conversations/trash",
    "parameters": {
      "limit": {
        "name": "limit",
        "in": "query",
        "required": false,
        "default": 30,
        "minimum": 1,
        "maximum": 100
      },
      "beforeConversationId": {
        "name": "before_conversation_id",
        "in": "query",
        "required": false
      }
    }
  },
  "businessWorkbenchPurgeConversation": {
    "method": "DELETE",
    "path": "/business-workbench-api/v1/conversations/trash/{conversation_id}",
    "parameters": {
      "conversationId": {
        "name": "conversation_id",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchDeleteConversation": {
    "method": "DELETE",
    "path": "/business-workbench-api/v1/conversations/{conversation_id}",
    "parameters": {
      "conversationId": {
        "name": "conversation_id",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchReadConversation": {
    "method": "GET",
    "path": "/business-workbench-api/v1/conversations/{conversation_id}",
    "parameters": {
      "conversationId": {
        "name": "conversation_id",
        "in": "path",
        "required": true
      },
      "messageLimit": {
        "name": "message_limit",
        "in": "query",
        "required": false,
        "default": 100,
        "minimum": 1,
        "maximum": 200
      },
      "beforeMessageId": {
        "name": "before_message_id",
        "in": "query",
        "required": false
      },
      "pendingIdempotencyKeyRef": {
        "name": "pending_idempotency_key_ref",
        "in": "query",
        "required": false
      }
    }
  },
  "businessWorkbenchConversationAgent": {
    "method": "GET",
    "path": "/business-workbench-api/v1/conversations/{conversation_id}/agent",
    "parameters": {
      "conversationId": {
        "name": "conversation_id",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchSelectAgent": {
    "method": "PUT",
    "path": "/business-workbench-api/v1/conversations/{conversation_id}/agent",
    "parameters": {
      "conversationId": {
        "name": "conversation_id",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchRegisterAttachment": {
    "method": "POST",
    "path": "/business-workbench-api/v1/conversations/{conversation_id}/attachments",
    "parameters": {
      "conversationId": {
        "name": "conversation_id",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchReadAttachment": {
    "method": "GET",
    "path": "/business-workbench-api/v1/conversations/{conversation_id}/attachments/{attachment_ref}",
    "parameters": {
      "conversationId": {
        "name": "conversation_id",
        "in": "path",
        "required": true
      },
      "attachmentRef": {
        "name": "attachment_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchDownloadAttachment": {
    "method": "GET",
    "path": "/business-workbench-api/v1/conversations/{conversation_id}/attachments/{attachment_ref}/content",
    "parameters": {
      "conversationId": {
        "name": "conversation_id",
        "in": "path",
        "required": true
      },
      "attachmentRef": {
        "name": "attachment_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchUploadAttachment": {
    "method": "POST",
    "path": "/business-workbench-api/v1/conversations/{conversation_id}/attachments/{attachment_ref}/content",
    "parameters": {
      "conversationId": {
        "name": "conversation_id",
        "in": "path",
        "required": true
      },
      "attachmentRef": {
        "name": "attachment_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchCollaborations": {
    "method": "GET",
    "path": "/business-workbench-api/v1/conversations/{conversation_id}/collaborations",
    "parameters": {
      "conversationId": {
        "name": "conversation_id",
        "in": "path",
        "required": true
      },
      "before": {
        "name": "before",
        "in": "query",
        "required": false
      }
    }
  },
  "businessWorkbenchStartCollaboration": {
    "method": "POST",
    "path": "/business-workbench-api/v1/conversations/{conversation_id}/collaborations",
    "parameters": {
      "conversationId": {
        "name": "conversation_id",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchPlanCollaboration": {
    "method": "POST",
    "path": "/business-workbench-api/v1/conversations/{conversation_id}/collaborations/plan",
    "parameters": {
      "conversationId": {
        "name": "conversation_id",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchCollaboration": {
    "method": "GET",
    "path": "/business-workbench-api/v1/conversations/{conversation_id}/collaborations/{group_ref}",
    "parameters": {
      "conversationId": {
        "name": "conversation_id",
        "in": "path",
        "required": true
      },
      "groupRef": {
        "name": "group_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchControlCollaboration": {
    "method": "POST",
    "path": "/business-workbench-api/v1/conversations/{conversation_id}/collaborations/{group_ref}/control",
    "parameters": {
      "conversationId": {
        "name": "conversation_id",
        "in": "path",
        "required": true
      },
      "groupRef": {
        "name": "group_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchSendMessage": {
    "method": "POST",
    "path": "/business-workbench-api/v1/conversations/{conversation_id}/messages",
    "parameters": {
      "conversationId": {
        "name": "conversation_id",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchReadCitations": {
    "method": "GET",
    "path": "/business-workbench-api/v1/conversations/{conversation_id}/messages/{message_id}/citations",
    "parameters": {
      "conversationId": {
        "name": "conversation_id",
        "in": "path",
        "required": true
      },
      "messageId": {
        "name": "message_id",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchMessageFeedbackReference": {
    "method": "GET",
    "path": "/business-workbench-api/v1/conversations/{conversation_id}/messages/{message_id}/feedback-reference",
    "parameters": {
      "conversationId": {
        "name": "conversation_id",
        "in": "path",
        "required": true
      },
      "messageId": {
        "name": "message_id",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchRestoreConversation": {
    "method": "POST",
    "path": "/business-workbench-api/v1/conversations/{conversation_id}/restore",
    "parameters": {
      "conversationId": {
        "name": "conversation_id",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchReadTaskRerunMaterials": {
    "method": "GET",
    "path": "/business-workbench-api/v1/conversations/{conversation_id}/tasks/{task_ref}/rerun-materials",
    "parameters": {
      "conversationId": {
        "name": "conversation_id",
        "in": "path",
        "required": true
      },
      "taskRef": {
        "name": "task_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchReadToolResult": {
    "method": "POST",
    "path": "/business-workbench-api/v1/conversations/{conversation_id}/tool-results/{result_ref}/read",
    "parameters": {
      "conversationId": {
        "name": "conversation_id",
        "in": "path",
        "required": true
      },
      "resultRef": {
        "name": "result_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchDiagnosticEvents": {
    "method": "GET",
    "path": "/business-workbench-api/v1/diagnostics/events",
    "parameters": {
      "since": {
        "name": "since",
        "in": "query",
        "required": false
      },
      "until": {
        "name": "until",
        "in": "query",
        "required": false
      },
      "level": {
        "name": "level",
        "in": "query",
        "required": false
      },
      "source": {
        "name": "source",
        "in": "query",
        "required": false
      },
      "traceId": {
        "name": "trace_id",
        "in": "query",
        "required": false
      },
      "state": {
        "name": "state",
        "in": "query",
        "required": false
      },
      "operationRef": {
        "name": "operation_ref",
        "in": "query",
        "required": false
      },
      "taskRef": {
        "name": "task_ref",
        "in": "query",
        "required": false
      },
      "cursor": {
        "name": "cursor",
        "in": "query",
        "required": false
      },
      "direction": {
        "name": "direction",
        "in": "query",
        "required": false,
        "default": "older"
      },
      "limit": {
        "name": "limit",
        "in": "query",
        "required": false,
        "default": 500,
        "minimum": 1,
        "maximum": 1000
      },
      "agentTaskRef": {
        "name": "agent_task_ref",
        "in": "query",
        "required": false
      }
    }
  },
  "businessWorkbenchDiagnosticExport": {
    "method": "GET",
    "path": "/business-workbench-api/v1/diagnostics/export",
    "parameters": {
      "since": {
        "name": "since",
        "in": "query",
        "required": false
      },
      "until": {
        "name": "until",
        "in": "query",
        "required": false
      },
      "level": {
        "name": "level",
        "in": "query",
        "required": false
      },
      "source": {
        "name": "source",
        "in": "query",
        "required": false
      },
      "traceId": {
        "name": "trace_id",
        "in": "query",
        "required": false
      },
      "state": {
        "name": "state",
        "in": "query",
        "required": false
      },
      "operationRef": {
        "name": "operation_ref",
        "in": "query",
        "required": false
      },
      "taskRef": {
        "name": "task_ref",
        "in": "query",
        "required": false
      },
      "cursor": {
        "name": "cursor",
        "in": "query",
        "required": false
      },
      "direction": {
        "name": "direction",
        "in": "query",
        "required": false,
        "default": "older"
      },
      "limit": {
        "name": "limit",
        "in": "query",
        "required": false,
        "default": 500,
        "minimum": 1,
        "maximum": 1000
      },
      "agentTaskRef": {
        "name": "agent_task_ref",
        "in": "query",
        "required": false
      }
    }
  },
  "businessWorkbenchDiagnosticOverview": {
    "method": "GET",
    "path": "/business-workbench-api/v1/diagnostics/overview",
    "parameters": {}
  },
  "businessWorkbenchKnowledgeCatalog": {
    "method": "GET",
    "path": "/business-workbench-api/v1/knowledge/catalog/{view}",
    "parameters": {
      "view": {
        "name": "view",
        "in": "path",
        "required": true
      },
      "spaceRef": {
        "name": "space_ref",
        "in": "query",
        "required": false
      },
      "subjectRef": {
        "name": "subject_ref",
        "in": "query",
        "required": false
      },
      "afterRef": {
        "name": "after_ref",
        "in": "query",
        "required": false
      },
      "limit": {
        "name": "limit",
        "in": "query",
        "required": false,
        "default": 50,
        "minimum": 1,
        "maximum": 50
      },
      "contentDigest": {
        "name": "content_digest",
        "in": "query",
        "required": false
      }
    }
  },
  "businessWorkbenchKnowledgeOperation": {
    "method": "GET",
    "path": "/business-workbench-api/v1/knowledge/operations/{operation_ref}",
    "parameters": {
      "operationRef": {
        "name": "operation_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchKnowledgeContinueOperation": {
    "method": "POST",
    "path": "/business-workbench-api/v1/knowledge/operations/{operation_ref}/continue",
    "parameters": {
      "operationRef": {
        "name": "operation_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchKnowledgeOperationDiagnostics": {
    "method": "GET",
    "path": "/business-workbench-api/v1/knowledge/operations/{operation_ref}/diagnostics",
    "parameters": {
      "operationRef": {
        "name": "operation_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchKnowledgeRetryImport": {
    "method": "POST",
    "path": "/business-workbench-api/v1/knowledge/operations/{operation_ref}/retry-import",
    "parameters": {
      "operationRef": {
        "name": "operation_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchProcessingStages": {
    "method": "GET",
    "path": "/business-workbench-api/v1/knowledge/operations/{operation_ref}/stages",
    "parameters": {
      "operationRef": {
        "name": "operation_ref",
        "in": "path",
        "required": true
      },
      "afterRef": {
        "name": "after_ref",
        "in": "query",
        "required": false
      }
    }
  },
  "businessWorkbenchKnowledgeOperationTasks": {
    "method": "GET",
    "path": "/business-workbench-api/v1/knowledge/operations/{operation_ref}/tasks",
    "parameters": {
      "operationRef": {
        "name": "operation_ref",
        "in": "path",
        "required": true
      },
      "afterRef": {
        "name": "after_ref",
        "in": "query",
        "required": false
      }
    }
  },
  "businessWorkbenchKnowledgeCreateSpace": {
    "method": "POST",
    "path": "/business-workbench-api/v1/knowledge/spaces",
    "parameters": {}
  },
  "businessWorkbenchKnowledgeActiveSources": {
    "method": "GET",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/active-sources",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      },
      "sourceRefs": {
        "name": "source_refs",
        "in": "query",
        "required": false
      }
    }
  },
  "businessWorkbenchKnowledgeBuild": {
    "method": "POST",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/build",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchKnowledgeBuildPreparation": {
    "method": "GET",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/build-preparation",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      },
      "buildScope": {
        "name": "build_scope",
        "in": "query",
        "required": true
      },
      "sourceRef": {
        "name": "source_ref",
        "in": "query",
        "required": false
      },
      "afterRef": {
        "name": "after_ref",
        "in": "query",
        "required": false
      }
    }
  },
  "businessWorkbenchKnowledgeConfirmUse": {
    "method": "POST",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/confirm-use",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchKnowledgeDefinitions": {
    "method": "GET",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/definitions/{source_ref}/{version_ref}",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      },
      "sourceRef": {
        "name": "source_ref",
        "in": "path",
        "required": true
      },
      "versionRef": {
        "name": "version_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchChangeKnowledgeDefinition": {
    "method": "POST",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/definitions/{source_ref}/{version_ref}",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      },
      "sourceRef": {
        "name": "source_ref",
        "in": "path",
        "required": true
      },
      "versionRef": {
        "name": "version_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchKnowledgeEvaluationDefinitions": {
    "method": "GET",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/evaluation-definitions",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      },
      "sourceRef": {
        "name": "source_ref",
        "in": "query",
        "required": false
      },
      "afterRef": {
        "name": "after_ref",
        "in": "query",
        "required": false
      }
    }
  },
  "businessWorkbenchEvaluationDefinition": {
    "method": "GET",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/evaluation-definitions/{dataset_ref}",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      },
      "datasetRef": {
        "name": "dataset_ref",
        "in": "path",
        "required": true
      },
      "definitionDigest": {
        "name": "definition_digest",
        "in": "query",
        "required": false
      },
      "afterRef": {
        "name": "after_ref",
        "in": "query",
        "required": false
      }
    }
  },
  "businessWorkbenchEvaluationDefinitionConfirm": {
    "method": "POST",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/evaluation-definitions/{dataset_ref}/confirm",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      },
      "datasetRef": {
        "name": "dataset_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchAddDevelopmentPositiveSample": {
    "method": "POST",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/evaluation-definitions/{dataset_ref}/development-positive-samples",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      },
      "datasetRef": {
        "name": "dataset_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchAddDevelopmentRefusalSample": {
    "method": "POST",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/evaluation-definitions/{dataset_ref}/development-refusal-samples",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      },
      "datasetRef": {
        "name": "dataset_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchExcludeEvaluationSamples": {
    "method": "POST",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/evaluation-definitions/{dataset_ref}/exclude-samples",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      },
      "datasetRef": {
        "name": "dataset_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchEvaluationSample": {
    "method": "GET",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/evaluation-definitions/{dataset_ref}/samples/{sample_ref}",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      },
      "datasetRef": {
        "name": "dataset_ref",
        "in": "path",
        "required": true
      },
      "sampleRef": {
        "name": "sample_ref",
        "in": "path",
        "required": true
      },
      "definitionDigest": {
        "name": "definition_digest",
        "in": "query",
        "required": true
      }
    }
  },
  "businessWorkbenchEvaluationSampleEdit": {
    "method": "PUT",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/evaluation-definitions/{dataset_ref}/samples/{sample_ref}",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      },
      "datasetRef": {
        "name": "dataset_ref",
        "in": "path",
        "required": true
      },
      "sampleRef": {
        "name": "sample_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchEvaluationSampleAccess": {
    "method": "GET",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/evaluation-definitions/{dataset_ref}/samples/{sample_ref}/access",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      },
      "datasetRef": {
        "name": "dataset_ref",
        "in": "path",
        "required": true
      },
      "sampleRef": {
        "name": "sample_ref",
        "in": "path",
        "required": true
      },
      "definitionDigest": {
        "name": "definition_digest",
        "in": "query",
        "required": true
      }
    }
  },
  "businessWorkbenchEvaluationSampleEvidence": {
    "method": "GET",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/evaluation-definitions/{dataset_ref}/samples/{sample_ref}/evidence/{evidence_atom_ref}",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      },
      "datasetRef": {
        "name": "dataset_ref",
        "in": "path",
        "required": true
      },
      "sampleRef": {
        "name": "sample_ref",
        "in": "path",
        "required": true
      },
      "evidenceAtomRef": {
        "name": "evidence_atom_ref",
        "in": "path",
        "required": true
      },
      "definitionDigest": {
        "name": "definition_digest",
        "in": "query",
        "required": true
      }
    }
  },
  "businessWorkbenchPrepareEvaluation": {
    "method": "POST",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/evaluation-preparations",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchEvaluationPreparation": {
    "method": "GET",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/evaluation-preparations/{operation_ref}",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      },
      "operationRef": {
        "name": "operation_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchEvaluationAxes": {
    "method": "GET",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/evaluations/{run_ref}/axes",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      },
      "runRef": {
        "name": "run_ref",
        "in": "path",
        "required": true
      },
      "afterSampleRef": {
        "name": "after_sample_ref",
        "in": "query",
        "required": false
      },
      "afterAxisCode": {
        "name": "after_axis_code",
        "in": "query",
        "required": false
      }
    }
  },
  "businessWorkbenchEvaluationFinalize": {
    "method": "POST",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/evaluations/{run_ref}/finalize",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      },
      "runRef": {
        "name": "run_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchEvaluationAxis": {
    "method": "GET",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/evaluations/{run_ref}/samples/{sample_ref}/axes/{axis_code}",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      },
      "runRef": {
        "name": "run_ref",
        "in": "path",
        "required": true
      },
      "sampleRef": {
        "name": "sample_ref",
        "in": "path",
        "required": true
      },
      "axisCode": {
        "name": "axis_code",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchEvaluationAxisAccess": {
    "method": "GET",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/evaluations/{run_ref}/samples/{sample_ref}/axes/{axis_code}/access",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      },
      "runRef": {
        "name": "run_ref",
        "in": "path",
        "required": true
      },
      "sampleRef": {
        "name": "sample_ref",
        "in": "path",
        "required": true
      },
      "axisCode": {
        "name": "axis_code",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchEvaluationReview": {
    "method": "PUT",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/evaluations/{run_ref}/samples/{sample_ref}/axes/{axis_code}/review",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      },
      "runRef": {
        "name": "run_ref",
        "in": "path",
        "required": true
      },
      "sampleRef": {
        "name": "sample_ref",
        "in": "path",
        "required": true
      },
      "axisCode": {
        "name": "axis_code",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchCreateInternalDevelopmentDraft": {
    "method": "POST",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/internal-development-drafts",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchFileProcessing": {
    "method": "GET",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/processing",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      },
      "bucket": {
        "name": "bucket",
        "in": "query",
        "required": false,
        "default": "active"
      },
      "commandType": {
        "name": "command_type",
        "in": "query",
        "required": false
      },
      "sourceRef": {
        "name": "source_ref",
        "in": "query",
        "required": false
      },
      "afterRef": {
        "name": "after_ref",
        "in": "query",
        "required": false
      }
    }
  },
  "businessWorkbenchActivePublication": {
    "method": "GET",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/publication/active",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchPublicationDraft": {
    "method": "GET",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/publication/draft",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchSavePublicationDraft": {
    "method": "PUT",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/publication/draft",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchPublicationDraftException": {
    "method": "GET",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/publication/draft/exceptions/{source_version_ref}",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      },
      "sourceVersionRef": {
        "name": "source_version_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchSavePublicationDraftException": {
    "method": "PUT",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/publication/draft/exceptions/{source_version_ref}",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      },
      "sourceVersionRef": {
        "name": "source_version_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchPublicationPolicy": {
    "method": "GET",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/publication/policy",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchSavePublicationPolicy": {
    "method": "PUT",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/publication/policy",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchPublicationPreflight": {
    "method": "GET",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/publication/preflight",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchStartPublication": {
    "method": "POST",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/publication/runs",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchPublication": {
    "method": "GET",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/publication/runs/{publication_ref}",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      },
      "publicationRef": {
        "name": "publication_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchPublicationAction": {
    "method": "POST",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/publication/runs/{publication_ref}/actions",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      },
      "publicationRef": {
        "name": "publication_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchPublicationSources": {
    "method": "GET",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/publication/sources",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      },
      "afterRef": {
        "name": "after_ref",
        "in": "query",
        "required": false
      }
    }
  },
  "businessWorkbenchSourceOriginal": {
    "method": "GET",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/source-versions/{source_version_ref}/originals/{source_object_ref}",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      },
      "sourceVersionRef": {
        "name": "source_version_ref",
        "in": "path",
        "required": true
      },
      "sourceObjectRef": {
        "name": "source_object_ref",
        "in": "path",
        "required": true
      },
      "disposition": {
        "name": "disposition",
        "in": "query",
        "required": false,
        "default": "attachment"
      }
    }
  },
  "businessWorkbenchSourcePreview": {
    "method": "GET",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/source-versions/{source_version_ref}/preview",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      },
      "sourceVersionRef": {
        "name": "source_version_ref",
        "in": "path",
        "required": true
      },
      "afterRef": {
        "name": "after_ref",
        "in": "query",
        "required": false
      },
      "locateNode": {
        "name": "locate_node",
        "in": "query",
        "required": false
      }
    }
  },
  "businessWorkbenchSourcePreviewAccess": {
    "method": "GET",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/source-versions/{source_version_ref}/preview/access",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      },
      "sourceVersionRef": {
        "name": "source_version_ref",
        "in": "path",
        "required": true
      },
      "afterRef": {
        "name": "after_ref",
        "in": "query",
        "required": false
      },
      "locateNode": {
        "name": "locate_node",
        "in": "query",
        "required": false
      }
    }
  },
  "businessWorkbenchSourceFiles": {
    "method": "GET",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/source-versions/{source_version_ref}/preview/files",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      },
      "sourceVersionRef": {
        "name": "source_version_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchSourceFilesAccess": {
    "method": "GET",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/source-versions/{source_version_ref}/preview/files/access",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      },
      "sourceVersionRef": {
        "name": "source_version_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchStoredSlices": {
    "method": "GET",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/source-versions/{source_version_ref}/preview/materials/{material_ref}/slices",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      },
      "sourceVersionRef": {
        "name": "source_version_ref",
        "in": "path",
        "required": true
      },
      "materialRef": {
        "name": "material_ref",
        "in": "path",
        "required": true
      },
      "knowledgeVersionRef": {
        "name": "knowledge_version_ref",
        "in": "query",
        "required": false
      },
      "afterRef": {
        "name": "after_ref",
        "in": "query",
        "required": false
      }
    }
  },
  "businessWorkbenchStoredSlicesAccess": {
    "method": "GET",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/source-versions/{source_version_ref}/preview/materials/{material_ref}/slices/access",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      },
      "sourceVersionRef": {
        "name": "source_version_ref",
        "in": "path",
        "required": true
      },
      "materialRef": {
        "name": "material_ref",
        "in": "path",
        "required": true
      },
      "knowledgeVersionRef": {
        "name": "knowledge_version_ref",
        "in": "query",
        "required": false
      },
      "afterRef": {
        "name": "after_ref",
        "in": "query",
        "required": false
      }
    }
  },
  "businessWorkbenchShareSource": {
    "method": "PUT",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/sources/{source_ref}/access",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      },
      "sourceRef": {
        "name": "source_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchKnowledgeSourceAction": {
    "method": "POST",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/sources/{source_ref}/{action}",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      },
      "sourceRef": {
        "name": "source_ref",
        "in": "path",
        "required": true
      },
      "action": {
        "name": "action",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchCreateUpload": {
    "method": "POST",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/uploads",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchKnowledgeSetUsageRule": {
    "method": "POST",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/usage-rule",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchKnowledgeVersionActivate": {
    "method": "POST",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/versions/{version_ref}/activate",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      },
      "versionRef": {
        "name": "version_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchKnowledgeVersionDeactivate": {
    "method": "POST",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/versions/{version_ref}/deactivate",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      },
      "versionRef": {
        "name": "version_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchKnowledgeVersionEvaluate": {
    "method": "POST",
    "path": "/business-workbench-api/v1/knowledge/spaces/{space_ref}/versions/{version_ref}/evaluate",
    "parameters": {
      "spaceRef": {
        "name": "space_ref",
        "in": "path",
        "required": true
      },
      "versionRef": {
        "name": "version_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchUploads": {
    "method": "GET",
    "path": "/business-workbench-api/v1/knowledge/uploads",
    "parameters": {
      "afterRef": {
        "name": "after_ref",
        "in": "query",
        "required": false
      },
      "spaceRef": {
        "name": "space_ref",
        "in": "query",
        "required": false
      },
      "operationRef": {
        "name": "operation_ref",
        "in": "query",
        "required": false
      }
    }
  },
  "businessWorkbenchUpload": {
    "method": "GET",
    "path": "/business-workbench-api/v1/knowledge/uploads/{upload_ref}",
    "parameters": {
      "uploadRef": {
        "name": "upload_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchConfirmUploadRevision": {
    "method": "POST",
    "path": "/business-workbench-api/v1/knowledge/uploads/{upload_ref}/confirm-revision",
    "parameters": {
      "uploadRef": {
        "name": "upload_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchReceiveUpload": {
    "method": "PUT",
    "path": "/business-workbench-api/v1/knowledge/uploads/{upload_ref}/content",
    "parameters": {
      "uploadRef": {
        "name": "upload_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchSubmitUpload": {
    "method": "POST",
    "path": "/business-workbench-api/v1/knowledge/uploads/{upload_ref}/submit",
    "parameters": {
      "uploadRef": {
        "name": "upload_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchModelProfiles": {
    "method": "GET",
    "path": "/business-workbench-api/v1/model-profiles",
    "parameters": {}
  },
  "businessWorkbenchChatModels": {
    "method": "GET",
    "path": "/business-workbench-api/v1/models",
    "parameters": {}
  },
  "businessWorkbenchRegisterModel": {
    "method": "POST",
    "path": "/business-workbench-api/v1/models",
    "parameters": {}
  },
  "businessWorkbenchOcrModelPolicy": {
    "method": "GET",
    "path": "/business-workbench-api/v1/models/ocr/policy",
    "parameters": {}
  },
  "businessWorkbenchOcrModelPolicyUpdate": {
    "method": "PATCH",
    "path": "/business-workbench-api/v1/models/ocr/policy",
    "parameters": {}
  },
  "businessWorkbenchRegistrationServices": {
    "method": "GET",
    "path": "/business-workbench-api/v1/models/registration-services",
    "parameters": {}
  },
  "businessWorkbenchRegistrationCandidates": {
    "method": "GET",
    "path": "/business-workbench-api/v1/models/registration-services/{service_ref}/models",
    "parameters": {
      "serviceRef": {
        "name": "service_ref",
        "in": "path",
        "required": true
      },
      "generation": {
        "name": "generation",
        "in": "query",
        "required": true
      }
    }
  },
  "businessWorkbenchRegistrationStatus": {
    "method": "GET",
    "path": "/business-workbench-api/v1/models/registrations/{operation_ref}",
    "parameters": {
      "operationRef": {
        "name": "operation_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchActivateChatModel": {
    "method": "PUT",
    "path": "/business-workbench-api/v1/models/{model_ref}/activation",
    "parameters": {
      "modelRef": {
        "name": "model_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchModelConfiguration": {
    "method": "GET",
    "path": "/business-workbench-api/v1/models/{model_ref}/configuration",
    "parameters": {
      "modelRef": {
        "name": "model_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchModelConfigurationUpdate": {
    "method": "PUT",
    "path": "/business-workbench-api/v1/models/{model_ref}/configuration",
    "parameters": {
      "modelRef": {
        "name": "model_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchModelConfigurationHistory": {
    "method": "GET",
    "path": "/business-workbench-api/v1/models/{model_ref}/configuration/history",
    "parameters": {
      "modelRef": {
        "name": "model_ref",
        "in": "path",
        "required": true
      },
      "before": {
        "name": "before",
        "in": "query",
        "required": false
      }
    }
  },
  "businessWorkbenchModelConfigurationRestore": {
    "method": "POST",
    "path": "/business-workbench-api/v1/models/{model_ref}/configuration/restore",
    "parameters": {
      "modelRef": {
        "name": "model_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchCheckChatModel": {
    "method": "POST",
    "path": "/business-workbench-api/v1/models/{model_ref}/text-check",
    "parameters": {
      "modelRef": {
        "name": "model_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchOcrBatches": {
    "method": "GET",
    "path": "/business-workbench-api/v1/ocr/batches",
    "parameters": {
      "recycle": {
        "name": "recycle",
        "in": "query",
        "required": false,
        "default": false
      },
      "afterRef": {
        "name": "after_ref",
        "in": "query",
        "required": false
      }
    }
  },
  "businessWorkbenchCreateOcrBatch": {
    "method": "POST",
    "path": "/business-workbench-api/v1/ocr/batches",
    "parameters": {}
  },
  "businessWorkbenchDeleteOcrBatch": {
    "method": "DELETE",
    "path": "/business-workbench-api/v1/ocr/batches/{batch_ref}",
    "parameters": {
      "batchRef": {
        "name": "batch_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchOcrBatch": {
    "method": "GET",
    "path": "/business-workbench-api/v1/ocr/batches/{batch_ref}",
    "parameters": {
      "batchRef": {
        "name": "batch_ref",
        "in": "path",
        "required": true
      },
      "recycle": {
        "name": "recycle",
        "in": "query",
        "required": false,
        "default": false
      }
    }
  },
  "businessWorkbenchCancelOcrBatch": {
    "method": "POST",
    "path": "/business-workbench-api/v1/ocr/batches/{batch_ref}/cancel",
    "parameters": {
      "batchRef": {
        "name": "batch_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchOcrAttempts": {
    "method": "GET",
    "path": "/business-workbench-api/v1/ocr/batches/{batch_ref}/images/{image_ref}/attempts",
    "parameters": {
      "batchRef": {
        "name": "batch_ref",
        "in": "path",
        "required": true
      },
      "imageRef": {
        "name": "image_ref",
        "in": "path",
        "required": true
      },
      "afterRef": {
        "name": "after_ref",
        "in": "query",
        "required": false
      }
    }
  },
  "businessWorkbenchOcrResult": {
    "method": "GET",
    "path": "/business-workbench-api/v1/ocr/batches/{batch_ref}/images/{image_ref}/attempts/{attempt_ref}/result",
    "parameters": {
      "batchRef": {
        "name": "batch_ref",
        "in": "path",
        "required": true
      },
      "imageRef": {
        "name": "image_ref",
        "in": "path",
        "required": true
      },
      "attemptRef": {
        "name": "attempt_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchExportOcrResult": {
    "method": "GET",
    "path": "/business-workbench-api/v1/ocr/batches/{batch_ref}/images/{image_ref}/attempts/{attempt_ref}/result/export",
    "parameters": {
      "batchRef": {
        "name": "batch_ref",
        "in": "path",
        "required": true
      },
      "imageRef": {
        "name": "image_ref",
        "in": "path",
        "required": true
      },
      "attemptRef": {
        "name": "attempt_ref",
        "in": "path",
        "required": true
      },
      "format": {
        "name": "format",
        "in": "query",
        "required": true
      }
    }
  },
  "businessWorkbenchOcrOriginal": {
    "method": "GET",
    "path": "/business-workbench-api/v1/ocr/batches/{batch_ref}/images/{image_ref}/content",
    "parameters": {
      "batchRef": {
        "name": "batch_ref",
        "in": "path",
        "required": true
      },
      "imageRef": {
        "name": "image_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchUploadOcrImage": {
    "method": "PUT",
    "path": "/business-workbench-api/v1/ocr/batches/{batch_ref}/images/{image_ref}/content",
    "parameters": {
      "batchRef": {
        "name": "batch_ref",
        "in": "path",
        "required": true
      },
      "imageRef": {
        "name": "image_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchRecognizeOcrImage": {
    "method": "POST",
    "path": "/business-workbench-api/v1/ocr/batches/{batch_ref}/images/{image_ref}/recognize",
    "parameters": {
      "batchRef": {
        "name": "batch_ref",
        "in": "path",
        "required": true
      },
      "imageRef": {
        "name": "image_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchRetryOcrImage": {
    "method": "POST",
    "path": "/business-workbench-api/v1/ocr/batches/{batch_ref}/images/{image_ref}/retry",
    "parameters": {
      "batchRef": {
        "name": "batch_ref",
        "in": "path",
        "required": true
      },
      "imageRef": {
        "name": "image_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchRestoreOcrBatch": {
    "method": "POST",
    "path": "/business-workbench-api/v1/ocr/batches/{batch_ref}/restore",
    "parameters": {
      "batchRef": {
        "name": "batch_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchSubmitOcrBatch": {
    "method": "POST",
    "path": "/business-workbench-api/v1/ocr/batches/{batch_ref}/submit",
    "parameters": {
      "batchRef": {
        "name": "batch_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchOcrModels": {
    "method": "GET",
    "path": "/business-workbench-api/v1/ocr/models",
    "parameters": {}
  },
  "businessWorkbenchOcrQuota": {
    "method": "GET",
    "path": "/business-workbench-api/v1/ocr/quota",
    "parameters": {}
  },
  "businessWorkbenchPlugins": {
    "method": "GET",
    "path": "/business-workbench-api/v1/plugins",
    "parameters": {}
  },
  "businessWorkbenchMcpImportCommit": {
    "method": "POST",
    "path": "/business-workbench-api/v1/plugins/mcp-instances/commit",
    "parameters": {}
  },
  "businessWorkbenchMcpImportPreview": {
    "method": "POST",
    "path": "/business-workbench-api/v1/plugins/mcp-instances/preview",
    "parameters": {}
  },
  "businessWorkbenchMcpProfiles": {
    "method": "GET",
    "path": "/business-workbench-api/v1/plugins/mcp-instances/profiles",
    "parameters": {}
  },
  "businessWorkbenchMcpExport": {
    "method": "GET",
    "path": "/business-workbench-api/v1/plugins/mcp-instances/{plugin_id}/export",
    "parameters": {
      "pluginId": {
        "name": "plugin_id",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchMcpImportReceipt": {
    "method": "GET",
    "path": "/business-workbench-api/v1/plugins/mcp-instances/{plugin_id}/imports/{operation_id}",
    "parameters": {
      "pluginId": {
        "name": "plugin_id",
        "in": "path",
        "required": true
      },
      "operationId": {
        "name": "operation_id",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchMcpRecoveryFile": {
    "method": "GET",
    "path": "/business-workbench-api/v1/plugins/mcp-instances/{plugin_id}/recovery",
    "parameters": {
      "pluginId": {
        "name": "plugin_id",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchMcpStatus": {
    "method": "GET",
    "path": "/business-workbench-api/v1/plugins/mcp-instances/{plugin_id}/status",
    "parameters": {
      "pluginId": {
        "name": "plugin_id",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchMcpTrial": {
    "method": "POST",
    "path": "/business-workbench-api/v1/plugins/mcp-instances/{plugin_id}/trial",
    "parameters": {
      "pluginId": {
        "name": "plugin_id",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchMcpTrialReceipt": {
    "method": "GET",
    "path": "/business-workbench-api/v1/plugins/mcp-instances/{plugin_id}/trial/{operation_id}",
    "parameters": {
      "pluginId": {
        "name": "plugin_id",
        "in": "path",
        "required": true
      },
      "operationId": {
        "name": "operation_id",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchMcpPreferences": {
    "method": "GET",
    "path": "/business-workbench-api/v1/plugins/mcp/preferences",
    "parameters": {}
  },
  "businessWorkbenchMcpPreferenceUpdate": {
    "method": "PUT",
    "path": "/business-workbench-api/v1/plugins/mcp/preferences/{plugin_id}",
    "parameters": {
      "pluginId": {
        "name": "plugin_id",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchOcrActivationUpdate": {
    "method": "PATCH",
    "path": "/business-workbench-api/v1/plugins/ocr/activation",
    "parameters": {}
  },
  "businessWorkbenchPluginTimezones": {
    "method": "GET",
    "path": "/business-workbench-api/v1/plugins/timezones",
    "parameters": {}
  },
  "businessWorkbenchPluginApply": {
    "method": "POST",
    "path": "/business-workbench-api/v1/plugins/{plugin_id}/apply",
    "parameters": {
      "pluginId": {
        "name": "plugin_id",
        "in": "path",
        "required": true
      },
      "expectedRevision": {
        "name": "expected_revision",
        "in": "query",
        "required": true,
        "minimum": 1,
        "maximum": 9007199254740991
      }
    }
  },
  "businessWorkbenchPluginConfiguration": {
    "method": "GET",
    "path": "/business-workbench-api/v1/plugins/{plugin_id}/configuration",
    "parameters": {
      "pluginId": {
        "name": "plugin_id",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchPluginConfigurationUpdate": {
    "method": "PUT",
    "path": "/business-workbench-api/v1/plugins/{plugin_id}/configuration",
    "parameters": {
      "pluginId": {
        "name": "plugin_id",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchMcpAdmission": {
    "method": "GET",
    "path": "/business-workbench-api/v1/plugins/{plugin_id}/mcp-admission",
    "parameters": {
      "pluginId": {
        "name": "plugin_id",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchPluginProbe": {
    "method": "POST",
    "path": "/business-workbench-api/v1/plugins/{plugin_id}/probe",
    "parameters": {
      "pluginId": {
        "name": "plugin_id",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchPluginProbeOperation": {
    "method": "GET",
    "path": "/business-workbench-api/v1/plugins/{plugin_id}/probe/{operation_id}",
    "parameters": {
      "pluginId": {
        "name": "plugin_id",
        "in": "path",
        "required": true
      },
      "operationId": {
        "name": "operation_id",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchPluginValidateDraft": {
    "method": "POST",
    "path": "/business-workbench-api/v1/plugins/{plugin_id}/validate",
    "parameters": {
      "pluginId": {
        "name": "plugin_id",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchListTasks": {
    "method": "GET",
    "path": "/business-workbench-api/v1/tasks",
    "parameters": {
      "conversationId": {
        "name": "conversation_id",
        "in": "query",
        "required": false
      },
      "beforeTaskRef": {
        "name": "before_task_ref",
        "in": "query",
        "required": false
      },
      "activeOnly": {
        "name": "active_only",
        "in": "query",
        "required": false,
        "default": false
      }
    }
  },
  "businessWorkbenchReadTask": {
    "method": "GET",
    "path": "/business-workbench-api/v1/tasks/{task_ref}",
    "parameters": {
      "taskRef": {
        "name": "task_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchCancelTask": {
    "method": "POST",
    "path": "/business-workbench-api/v1/tasks/{task_ref}/cancel",
    "parameters": {
      "taskRef": {
        "name": "task_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchContinueTask": {
    "method": "POST",
    "path": "/business-workbench-api/v1/tasks/{task_ref}/continue",
    "parameters": {
      "taskRef": {
        "name": "task_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchTaskFeedbackReference": {
    "method": "GET",
    "path": "/business-workbench-api/v1/tasks/{task_ref}/feedback-reference",
    "parameters": {
      "taskRef": {
        "name": "task_ref",
        "in": "path",
        "required": true
      },
      "viewedRound": {
        "name": "viewed_round",
        "in": "query",
        "required": false
      },
      "messageId": {
        "name": "message_id",
        "in": "query",
        "required": false
      }
    }
  },
  "businessWorkbenchReadTaskProgress": {
    "method": "GET",
    "path": "/business-workbench-api/v1/tasks/{task_ref}/progress",
    "parameters": {
      "taskRef": {
        "name": "task_ref",
        "in": "path",
        "required": true
      },
      "includeEvents": {
        "name": "include_events",
        "in": "query",
        "required": false,
        "default": false
      }
    }
  },
  "businessWorkbenchReadTaskResult": {
    "method": "GET",
    "path": "/business-workbench-api/v1/tasks/{task_ref}/result",
    "parameters": {
      "taskRef": {
        "name": "task_ref",
        "in": "path",
        "required": true
      }
    }
  },
  "businessWorkbenchReadTaskHistory": {
    "method": "GET",
    "path": "/business-workbench-api/v1/tasks/{task_ref}/rounds",
    "parameters": {
      "taskRef": {
        "name": "task_ref",
        "in": "path",
        "required": true
      },
      "beforeRound": {
        "name": "before_round",
        "in": "query",
        "required": false
      }
    }
  },
  "businessWorkbenchReadTaskRound": {
    "method": "GET",
    "path": "/business-workbench-api/v1/tasks/{task_ref}/rounds/{round_number}",
    "parameters": {
      "taskRef": {
        "name": "task_ref",
        "in": "path",
        "required": true
      },
      "roundNumber": {
        "name": "round_number",
        "in": "path",
        "required": true,
        "minimum": 1
      }
    }
  },
  "businessWorkbenchReadTaskRoundEvents": {
    "method": "GET",
    "path": "/business-workbench-api/v1/tasks/{task_ref}/rounds/{round_number}/events",
    "parameters": {
      "taskRef": {
        "name": "task_ref",
        "in": "path",
        "required": true
      },
      "roundNumber": {
        "name": "round_number",
        "in": "path",
        "required": true,
        "minimum": 1
      },
      "beforeSequence": {
        "name": "before_sequence",
        "in": "query",
        "required": false
      },
      "afterSequence": {
        "name": "after_sequence",
        "in": "query",
        "required": false
      }
    }
  },
  "businessWorkbenchDownloadTaskOutput": {
    "method": "GET",
    "path": "/business-workbench-api/v1/tasks/{task_ref}/rounds/{round_number}/outputs/{output_ref}/download",
    "parameters": {
      "taskRef": {
        "name": "task_ref",
        "in": "path",
        "required": true
      },
      "roundNumber": {
        "name": "round_number",
        "in": "path",
        "required": true,
        "minimum": 1
      },
      "outputRef": {
        "name": "output_ref",
        "in": "path",
        "required": true
      },
      "format": {
        "name": "format",
        "in": "query",
        "required": true
      }
    }
  },
  "businessWorkbenchReadTaskAnswerStream": {
    "method": "GET",
    "path": "/business-workbench-api/v1/tasks/{task_ref}/rounds/{round_number}/stream",
    "parameters": {
      "taskRef": {
        "name": "task_ref",
        "in": "path",
        "required": true
      },
      "roundNumber": {
        "name": "round_number",
        "in": "path",
        "required": true,
        "minimum": 1
      },
      "lastEventId": {
        "name": "last-event-id",
        "in": "header",
        "required": false
      }
    }
  }
} as const;
export const workbenchInputLimits = {
  "attachmentBytes": 67108864,
  "attachmentPixels": 80000000,
  "attachmentFiles": 8,
  "attachmentNameCharacters": 240,
  "messageCharacters": 4000,
  "uploadFileBytes": 104857600,
  "uploadNameCharacters": 255,
  "uploadBatchSize": 1000,
  "uploadQuestionSources": 50,
  "selectedSources": 50,
  "publicRightsText": {
    "content_owner_ref": 256,
    "evidence_location": 512,
    "provider_ref": 512
  }
} as const;
