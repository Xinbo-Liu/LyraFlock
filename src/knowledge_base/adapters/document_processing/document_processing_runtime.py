"""稳定读取资料处理父工作器的固定运行制品身份。"""

from __future__ import annotations

from pathlib import Path

from agent_contracts.deployment.runtime_layout import KNOWLEDGE_DOCUMENT_PROCESSING_RUNTIME_BINDING_PATH
from knowledge_base.adapters.filesystem.worker_runtime_binding_file import (
    read_worker_runtime_binding_file_v1,
)
from knowledge_base.domain.build.build_broker import ImportBuildWorkerInputV1
from knowledge_base.domain.import_processing.document_processing_runtime import (
    DocumentProcessingRuntimeBindingV1,
    parse_document_processing_runtime_binding_v1,
)

__all__ = ["read_document_processing_runtime_binding_v1"]


def read_document_processing_runtime_binding_v1(
    task_input: ImportBuildWorkerInputV1,
) -> DocumentProcessingRuntimeBindingV1:
    """从固定 0400 单文件读取，并重新绑定当前密封父任务。

    参数:
        task_input（ImportBuildWorkerInputV1）表示需要与运行制品身份逐项匹配的当前父任务。

    返回:
        DocumentProcessingRuntimeBindingV1: 已稳定读取且重新绑定父任务的解析与扫描制品身份。
    """

    payload = read_worker_runtime_binding_file_v1(Path(KNOWLEDGE_DOCUMENT_PROCESSING_RUNTIME_BINDING_PATH))
    binding = parse_document_processing_runtime_binding_v1(payload)
    binding.require_task_input(task_input)
    return binding
