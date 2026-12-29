"""把受管目录与实际模型资源引用绑定为共享许可，不由业务或模型适配器创建锁文件。"""

from pathlib import Path

from agent_contracts.runtime.model_configuration import MAX_MODEL_RESOURCE_SLOTS
from model_gateway.admission import ModelResourceAdmission
from runtime_control.capacity import SwitchableFileCapacity, resource_lock_path, shared_process_capacity


def build_model_resource_admission(
    resource_ref: str | None, lock_directory: str, *, max_concurrency: int = 1,
) -> ModelResourceAdmission:
    """绑定受管槽位约束跨进程容量；资源未配置时仅使用本地容量，已配置资源无目录时只允许单槽。"""
    if type(max_concurrency) is not int or not 1 <= max_concurrency <= MAX_MODEL_RESOURCE_SLOTS:
        raise ValueError("模型资源并发容量超出允许范围")
    if resource_ref and max_concurrency > 1 and not lock_directory:
        raise ValueError("已配置模型的多并发必须提供共享容量目录")
    if not resource_ref:
        return ModelResourceAdmission(max_concurrency=max_concurrency)
    if not lock_directory:
        return ModelResourceAdmission(max_concurrency=1, capacity=shared_process_capacity(resource_ref))
    path = resource_lock_path(Path(lock_directory), resource_ref)
    return ModelResourceAdmission(
        max_concurrency=MAX_MODEL_RESOURCE_SLOTS, capacity=SwitchableFileCapacity(resource_ref, path)
    )
