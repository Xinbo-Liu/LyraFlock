"""持久层向应用边界传播的脱敏失败，不暴露驱动或连接类型。"""


class StorageUnavailableError(RuntimeError):
    """尚未进入提交阶段的依赖失败；不得据此重放外部副作用。"""


class StorageCommitOutcomeUnknown(RuntimeError):
    """提交结果未确定，调用方只能按原幂等标识对账。"""
