"""任务观察只能通过受类型约束的展示产物投影业务卡片。"""

from dataclasses import replace

from agent_contracts.tasks.models import DisplayArtifact, TaskObservation
from app.application.tasks.policy import TASK_POLICY
from app.application.tasks.result_cards import observation_result_cards


def test_result_cards_project_successful_typed_artifacts_and_bound_count() -> None:
    """只投影成功工具观察中的类型化卡片，并按合并顺序限制展示数量。"""

    observation = TaskObservation(
        tool_ref="records.list",
        status="success",
        text="识别成功",
        artifacts=(
            DisplayArtifact(
                card_ref="card_one",
                title="识别结果",
                text="请核对明细。",
                rows=({"名称": "示例债"},),
            ),
        ),
    )
    assert observation_result_cards((replace(observation, status="rejected"),)) == ((), ())

    observations = tuple(
        replace(
            observation,
            artifacts=(
                DisplayArtifact(
                    card_ref=f"card_{index}",
                    title="识别结果",
                    text="请核对明细。",
                ),
            ),
        )
        for index in range(TASK_POLICY.result_cards + 1)
    )
    cards, limitations = observation_result_cards(observations)
    assert len(cards) == TASK_POLICY.result_cards
    assert cards[0]["card_ref"] == "card_1"
    assert limitations == (f"仅展示 {TASK_POLICY.result_cards} 张结果卡片。",)
