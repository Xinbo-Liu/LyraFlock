"""登记一次性知识任务与固定容器入口之间的唯一映射。"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final

from knowledge_base.adapters.evaluation.execution_identity import EVALUATION_ENTRYPOINT_V1
from knowledge_base.domain.build.build_broker import ImportBuildOperationKindV1
from knowledge_base.domain.execution.local_launcher import (
    OneShotDirectTaskTypeV1,
    OneShotProducerTaskTypeV1,
)
from knowledge_base.domain.governance.outbox import OutboxTaskTypeV1, QdrantControlActionV1

_SAFE_ID: Final[re.Pattern[str]] = re.compile(r"[a-z0-9][a-z0-9_.-]{0,127}")


@dataclass(frozen=True, slots=True)
class OneShotDockerProducerDriverV1:
    """由对应业务 owner 登记的一项固定容器入口能力。"""

    task_type: OneShotProducerTaskTypeV1
    driver_code: str
    entrypoint: tuple[str, ...]
    allowed_action_codes: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        """禁止空入口、控制字符和动态 shell 片段。"""

        if (
            not isinstance(self.task_type, OutboxTaskTypeV1 | OneShotDirectTaskTypeV1)
            or _SAFE_ID.fullmatch(self.driver_code) is None
            or not self.entrypoint
            or any(
                not isinstance(item, str)
                or not item
                or any(ord(character) < 0x20 or ord(character) == 0x7F for character in item)
                for item in self.entrypoint
            )
            or not isinstance(self.allowed_action_codes, frozenset)
            or any(_SAFE_ID.fullmatch(item) is None for item in self.allowed_action_codes)
        ):
            raise ValueError("one-shot producer driver 无效")


_ONE_SHOT_DOCKER_DRIVERS_V1: Final[Mapping[OneShotProducerTaskTypeV1, OneShotDockerProducerDriverV1]] = (
    MappingProxyType(
        {
            driver.task_type: driver
            for driver in (
                OneShotDockerProducerDriverV1(
                    task_type=OutboxTaskTypeV1.RELEASE_EVALUATION,
                    driver_code="posix-docker-version-evaluation-v1",
                    entrypoint=EVALUATION_ENTRYPOINT_V1,
                ),
                OneShotDockerProducerDriverV1(
                    task_type=OutboxTaskTypeV1.QDRANT_CONTROL,
                    driver_code="posix-docker-qdrant-control-v1",
                    entrypoint=(
                        "/usr/local/libexec/lyraflock-kb/kb-one-shot-runner-v1",
                        OutboxTaskTypeV1.QDRANT_CONTROL.value,
                    ),
                    allowed_action_codes=frozenset({action.value for action in QdrantControlActionV1}),
                ),
                OneShotDockerProducerDriverV1(
                    task_type=OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER,
                    driver_code="posix-docker-import-build-v1",
                    entrypoint=(
                        "/usr/local/libexec/lyraflock-kb/kb-one-shot-runner-v1",
                        OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER.value,
                    ),
                    allowed_action_codes=frozenset(operation.value for operation in ImportBuildOperationKindV1),
                ),
                OneShotDockerProducerDriverV1(
                    task_type=OutboxTaskTypeV1.DELETION,
                    driver_code="posix-docker-local-deletion-v1",
                    entrypoint=(
                        "/usr/local/libexec/lyraflock-kb/kb-one-shot-runner-v1",
                        OutboxTaskTypeV1.DELETION.value,
                    ),
                ),
                OneShotDockerProducerDriverV1(
                    task_type=OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH,
                    driver_code="posix-docker-access-change-publish-v1",
                    entrypoint=(
                        "/usr/local/libexec/lyraflock-kb/kb-one-shot-runner-v1",
                        OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH.value,
                    ),
                ),
            )
        }
    )
)


def registered_one_shot_docker_drivers_v1() -> Mapping[OneShotProducerTaskTypeV1, OneShotDockerProducerDriverV1]:
    """返回已实现 producer 的唯一不可变 Docker driver 注册表。

    返回:
        Mapping[OneShotProducerTaskTypeV1, OneShotDockerProducerDriverV1]: 模块装载时一次构造且不可修改的
            一次性容器驱动登记。
    """

    return _ONE_SHOT_DOCKER_DRIVERS_V1


__all__ = [
    "OneShotDockerProducerDriverV1",
    "registered_one_shot_docker_drivers_v1",
]
