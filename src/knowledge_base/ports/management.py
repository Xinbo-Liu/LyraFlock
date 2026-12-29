"""向受信管理入口交付控制、预览与独立评测端口；具体仓储由组合根创建。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from knowledge_base.ports.control import ImportQueuePort, KnowledgeControlApplicationPort
    from knowledge_base.ports.evaluation_preparation import EvaluationPreparationRepositoryPortV1
    from knowledge_base.ports.evaluation_storage import (
        EvaluationDefinitionRepositoryPortV1,
        EvaluationRunRepositoryPortV1,
    )
    from knowledge_base.ports.preview import SourcePreviewCatalogPortV1
    from knowledge_base.ports.processing import ProcessingReaderPortV1
    from knowledge_base.ports.publication import PublicationRepositoryPortV1


@dataclass(frozen=True, slots=True)
class KnowledgeManagementPortsV1:
    """供受信任的管理入口消费的控制、预览与评测数据端口。"""

    control: KnowledgeControlApplicationPort
    import_queue: ImportQueuePort
    preview: SourcePreviewCatalogPortV1
    evaluation_runs: EvaluationRunRepositoryPortV1
    evaluation_definitions: EvaluationDefinitionRepositoryPortV1
    evaluation_preparations: EvaluationPreparationRepositoryPortV1
    processing: ProcessingReaderPortV1
    publications: PublicationRepositoryPortV1
