"""只向原始引用绑定的空间、资料及版本查询业务口径。"""

from dataclasses import dataclass
from typing import Protocol

from app.schemas.domain_definitions import DefinitionCommand, DefinitionView, DomainDefinition


@dataclass(frozen=True, slots=True, order=True)
class DefinitionScope:
    space: str
    source: str
    version: str

    @property
    def key(self) -> tuple[str, str, str]:
        return self.space, self.source, self.version


class DefinitionConflict(ValueError):
    """并发修改、过期操作、越权操作或候选不满足发布要求。"""


class DefinitionReader(Protocol):
    async def published(self, scope: DefinitionScope) -> tuple[DomainDefinition, ...]: ...


class DefinitionDirectory(DefinitionReader, Protocol):
    async def manage(
        self, scope: DefinitionScope, *, actor: str, administrator: bool, platform: bool,
        command: DefinitionCommand | None = None,
    ) -> DefinitionView: ...
