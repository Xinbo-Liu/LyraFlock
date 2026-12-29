"""评测宿主的最小数据库用途核验；完整凭据解析和服务端身份校验仍由应用驱动拥有。"""

from agent_contracts.foundation.strict_json import loads_strict_json


def require_evaluation_postgres_profile_bytes(raw: bytes) -> None:
    """宿主只交付明确独立的评测职责，禁止把活动应用或知识凭据挂入工作器。"""
    try:
        value = loads_strict_json(raw.decode("utf-8"))
        if (not isinstance(value, dict) or value.get("format") != "lyraflock-application-postgres-v1"
                or value.get("purpose") != "runtime" or value.get("domain") != "app_core"
                or not isinstance(value.get("instance_id"), str)
                or not value["instance_id"].endswith("-evaluation")
                or not isinstance(value.get("database_id"), str)
                or not isinstance(value.get("storage_generation"), str)):
            raise ValueError
    except (ValueError, TypeError):
        raise ValueError("evaluation_postgres_profile_binding_invalid") from None
