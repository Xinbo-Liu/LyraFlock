"""定义插件策略存储、修订冲突和已保存配置的应用回执。"""

from collections.abc import Callable
from typing import Protocol

from app.schemas.plugin_configuration import PluginConfiguration, PluginConfigurationRevision


class PluginConfigurationConflict(ValueError):
    """策略已经改变，调用方需要重新读取后提交。"""


class PluginConfigurationUnavailable(ValueError):
    """实例策略或资源配置不可用；无法读取时不能用运行时默认值替代。"""


class PluginConfigurationNotFound(PluginConfigurationUnavailable):
    """指定插件尚无策略；显式登记须与数据库损坏或不可用区分。"""


class PluginConfigurationInvalid(ValueError):
    """策略与插件种类或已部署能力不一致。"""

    def __init__(self, message: str, *, details: dict[str, str] | None = None) -> None:
        """仅由明确可公开的配置错误传入字段详情，未知底层错误保持脱敏。"""
        super().__init__(message)
        self.details = details


class PluginPolicyStore(Protocol):
    """在当前实例内读写完整策略修订，数据库生命周期由宿主负责。"""

    async def latest(self, plugin_id: str) -> PluginConfigurationRevision:
        """读取指定插件当前策略，缺失时明确失败。"""

    async def mcp_instances(self) -> tuple[PluginConfigurationRevision, ...]:
        """枚举数据库中已登记的当前 MCP 实例，用于启动恢复。"""

    async def revisions(self, plugin_id: str) -> tuple[PluginConfigurationRevision, ...]:
        """降序返回单个实例的配置历史，用于核对生效和恢复。"""

    async def import_revision(self, modified_by: str) -> PluginConfigurationRevision | None:
        """以原操作和操作主体找回已写入的修订。"""

    async def append(
        self, plugin_id: str, configuration: PluginConfiguration, *, expected_revision: int, modified_by: str
    ) -> PluginConfigurationRevision:
        """比较当前修订后追加；只有显式登记以 expected_revision=0 创建首条。"""


def apply_saved_configuration(
    revision: PluginConfigurationRevision, operation_id: str | None,
    apply: Callable[[PluginConfigurationRevision, str | None], bool] | None,
) -> PluginConfigurationRevision:
    """已保存修订与资源受理分别回执；已知应用失败保留已完成的写入。"""
    if apply is None:
        return revision
    try:
        submitted = apply(revision, operation_id)
    except PluginConfigurationInvalid:
        status = "unavailable"
    else:
        status = "submitted" if submitted else "not_requested"
    return revision.model_copy(update={"application_status": status})
