"""应用租约、内部调用等待与展示容量；模型资源预算由中立 runtime 配置拥有。"""

from dataclasses import dataclass

from agent_runtime.configuration import RuntimeConfiguration


@dataclass(frozen=True, slots=True)
class TaskExecutionPolicy:
    """定义应用执行租约和受控展示容量，不限定回答步骤。"""

    foreground_wait_seconds: int = 35
    foreground_limit_seconds: int = 45
    lease_seconds: int = 45
    heartbeat_seconds: int = 10
    context_payload_bytes: int = 229376
    continuation_payload_bytes: int = 32768
    history_messages: int = 12
    identity_cache_entries: int = 128
    result_cards: int = 20
    progress_events: int = 200
    history_rounds: int = 50
    history_events: int = 100
    recovery_delays_seconds: tuple[float, ...] = (0.5, 1.0)
    repeated_unavailable_limit: int = 3
    unrecovered_unavailable_limit: int = 6


TASK_POLICY = TaskExecutionPolicy()
DEFAULT_RUNTIME_CONFIGURATION = RuntimeConfiguration()
