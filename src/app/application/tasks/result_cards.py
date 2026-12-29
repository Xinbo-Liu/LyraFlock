"""投影适配器提供的类型化展示产物；模型动作不具有卡片写入权。"""

from dataclasses import asdict

from pydantic import JsonValue, ValidationError

from agent_contracts.tasks.models import TaskObservation
from app.application.tasks.policy import TASK_POLICY
from app.policies.assistant_output import PublicAssistantOutputError
from app.schemas.conversation import DisplayCard


def observation_result_cards(
    observations: tuple[TaskObservation, ...],
) -> tuple[tuple[dict[str, JsonValue], ...], tuple[str, ...]]:
    """按引用合并本任务成功观察并选取展示窗口，校验后交付实际公开卡片。"""
    artifacts = {artifact.card_ref: (artifact, observation) for observation in observations
                 if observation.status == "success" or (observation.data.get("plugin_id")
                     and observation.data.get("result_status") in ("failed", "unavailable"))
                 for artifact in observation.artifacts}
    selected = tuple(artifacts.values())[-TASK_POLICY.result_cards:]
    cards: list[dict[str, JsonValue]] = []
    for index, (artifact, observation) in enumerate(selected):
        try:
            document = asdict(artifact)
            if observation.data.get("plugin_id"):
                document.update(source_tool=observation.tool_ref, result_status=observation.data.get("result_status"),
                                result_contract_ref=observation.data.get("result_contract_ref"),
                                source_count=observation.data.get("source_count"))
            card = DisplayCard.model_validate(document)
        except ValidationError as error:
            for issue in error.errors(include_input=False, include_url=False):
                cause = issue.get("ctx", {}).get("error")
                if isinstance(cause, PublicAssistantOutputError):
                    # Schema 的安全错误只使用固定字段和数值位置；不读取非法 input 或业务列名。
                    path = issue["loc"]
                    if path and isinstance(path[-1], str):
                        path = path[:-1]
                    location = ".".join((*map(str, path), cause.field_name))
                    group = ".".join((*map(str, path), cause.field_group or cause.field_name))
                    raise PublicAssistantOutputError(f"cards.{index}.{location}", cause.reason,
                        "工具结果卡片包含不能公开的内容。", rule_id=cause.rule_id,
                        match_count=cause.match_count, field_group=f"cards.{index}.{group}",
                        risk_counts=cause.risk_counts, remediation="工具结果卡片不能公开；"
                            "请先修正或更换该工具来源，重写正文不会改变卡片内容。" + cause.remediation) from None
            raise
        cards.append(card.model_dump(mode="json", exclude={"task_ref", "task_round_number"}))
    limits = ((f"仅展示 {TASK_POLICY.result_cards} 张结果卡片。",)
              if len(artifacts) > TASK_POLICY.result_cards else ())
    return tuple(cards), limits
