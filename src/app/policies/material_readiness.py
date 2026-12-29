"""从正式包资源严格加载材料策略，并返回冻结的 ``MaterialReadinessRegistry``。

策略随 ``app`` distribution 交付，不依赖仓库根、当前目录或容器应用数据根。
加载时通过严格 JSON 与 Pydantic Schema 校验；应用服务只消费验证后的快照。
"""

from __future__ import annotations

from importlib import resources
from typing import Final

from agent_contracts.foundation.strict_json import StrictJsonError, loads_strict_json
from app.policies import MATERIAL_READINESS_POLICY_RESOURCE
from app.schemas.material_readiness import MaterialReadinessRegistry

MATERIAL_READINESS_POLICY_MAX_BYTES: Final[int] = 16 * 1024


def load_default_material_readiness_registry() -> MaterialReadinessRegistry:
    """从已安装 ``app.policies`` 包读取并严格校验默认材料策略。

    返回:
        MaterialReadinessRegistry: 与正式 wheel 一同发布且通过字段闭集校验的不可变策略快照。

    异常:
        StrictJsonError: 包资源缺失、不可读、超过大小上限、编码或 JSON 结构非法时抛出。
        pydantic.ValidationError: 策略字段或跨字段关系不满足 Schema 时抛出。

    副作用:
        只读取当前 distribution 的包资源，不读取仓库根、进程当前目录或运行数据目录。
    """

    resource = resources.files("app.policies").joinpath(MATERIAL_READINESS_POLICY_RESOURCE)
    try:
        with resource.open("rb") as stream:
            raw = stream.read(MATERIAL_READINESS_POLICY_MAX_BYTES + 1)
    except OSError as exc:
        raise StrictJsonError("材料策略包资源缺失或不可读") from exc
    if len(raw) > MATERIAL_READINESS_POLICY_MAX_BYTES:
        raise StrictJsonError("材料策略包资源超过大小上限")
    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise StrictJsonError("材料策略包资源必须使用 UTF-8") from exc
    return MaterialReadinessRegistry.model_validate(loads_strict_json(text))
