"""任务归属的固定 PostgreSQL 表达式，消息读取、前台互斥、清理和索引使用相同路径。"""

# 只允许源码声明的列和别名。实例、账号、会话值始终单独绑定为查询参数。
CONVERSATION_SQL = "payload_json::json #>> '{metadata,conversation_id}'"
USER_MESSAGE_SQL = "payload_json::json #>> '{metadata,user_message_id}'"
TASK_CONVERSATION_SQL = f"t.{CONVERSATION_SQL}"
TASK_USER_MESSAGE_SQL = f"t.{USER_MESSAGE_SQL}"
PARENT_CONVERSATION_SQL = f"parent.{CONVERSATION_SQL}"
