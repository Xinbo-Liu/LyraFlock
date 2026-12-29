"""校验补答后的原问题回放。"""

import json
from collections.abc import Iterable

from agent_contracts.tasks.models import TaskUserInput
from app.application.tasks.models import TaskStep
from app.application.tasks.observation_progress import observation_progress_key


def replayed_question(
    text: str, user_inputs: tuple[TaskUserInput, ...], *,
    steps: Iterable[TaskStep] = (), allow_reassessment: bool = False,
) -> TaskUserInput | None:
    """只比较最近一次补答对应的问题，保留内部空白，避免改变字面值与代码缩进。

    取得新事实后可以再次提问。
    作为最终正文提交的原问题仍按原样比较。
    """
    if not user_inputs:
        return None
    current = user_inputs[-1]
    if current.question is None or text.strip() != current.question.strip():
        return None
    if allow_reassessment:
        seen: set[str] = set()
        for step in sorted(steps, key=lambda value: value.sequence):
            if (step.parent_step_ref is not None or step.state != "completed"
                    or step.kind == "model" or step.result_json is None):
                continue
            key = observation_progress_key(json.loads(step.result_json))
            if key is not None:
                if step.round_number > current.round_number and key not in seen:
                    return None
                seen.add(key)
    return current
