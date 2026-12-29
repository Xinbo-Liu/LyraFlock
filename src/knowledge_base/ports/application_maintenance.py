"""应用维护交接原任务与有界密封证据，宿主身份解析由注入的适配器负责。"""

from dataclasses import dataclass
from typing import BinaryIO, Protocol

from agent_contracts.knowledge.maintenance import ApplicationPostgresDeletionResultV1
from agent_contracts.knowledge.primitives import KnowledgeContractError
from knowledge_base.domain.execution.local_launcher import OneShotTaskInputV1


@dataclass(frozen=True, slots=True, repr=False)
class ApplicationMaintenanceInputV1:
    """一次 producer 或 observer 的原始证据；观察可为有界 JSON 字节或经宿主文件核验的只读流。"""

    task: OneShotTaskInputV1
    producer_context: bytes
    external_observation: bytes | BinaryIO
    producer_result: bytes | None = None

    def __post_init__(self) -> None:
        """限定各固定文件的原传输上限，不解析宿主布局或授予执行能力。"""
        evidence: tuple[tuple[bytes, int], ...] = (
            (self.producer_context, 65_536),
        )
        if isinstance(self.external_observation, bytes):
            evidence += ((self.external_observation, 4_194_304),)
        elif not callable(getattr(self.external_observation, "readline", None)):
            raise KnowledgeContractError("application_maintenance_evidence_invalid")
        if self.producer_result is not None:
            evidence += ((self.producer_result, 65_536),)
        for raw, maximum in evidence:
            if not isinstance(raw, bytes) or not 0 < len(raw) <= maximum:
                raise KnowledgeContractError("application_maintenance_evidence_invalid")


class ApplicationMaintenanceRunnerPortV1(Protocol):
    """按原任务核验宿主维护或独立观察，保留原身份和不可续期的执行窗口。"""

    def __call__(self, request: ApplicationMaintenanceInputV1) -> ApplicationPostgresDeletionResultV1:
        """核验原安装、存储、进程及生产者/观察者结果，返回同一义务的分阶段清理证明。"""
        ...
