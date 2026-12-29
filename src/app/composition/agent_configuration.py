"""把已校验 Settings 的中立 agent 资源配置投影给任务装配，不携带认证或模型细节。"""

from agent_runtime.configuration import RuntimeConfiguration
from agent_runtime.state import RuntimeLimits
from app.settings.models import Settings


def runtime_configuration_from_settings(settings: Settings) -> RuntimeConfiguration:
    """新任务受理冻结该配置；已存任务和子任务继续消费其原共享账本。"""
    return RuntimeConfiguration(timeout_seconds=settings.task_timeout_seconds, limits=RuntimeLimits(
        model_calls=settings.task_model_call_limit, tool_calls=settings.task_tool_call_limit,
        delegations=settings.task_delegation_limit, delegation_depth=settings.task_delegation_depth,
        active_children=settings.task_active_children, input_bytes=settings.task_input_limit_bytes))
