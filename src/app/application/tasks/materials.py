"""从任务记录还原知识库选材范围和附件读取许可，访问原件时仍需核验当前权限。"""

import json
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Self

from pydantic import JsonValue, TypeAdapter

from agent_contracts.knowledge.context import KnowledgeScopeV1
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from app.domain.message_knowledge import MessageKnowledgeMode
from app.schemas.attachments import MessageAttachment

_REFS = TypeAdapter(list[str])
_VERSIONS = TypeAdapter(dict[str, str])
_CATALOG = TypeAdapter(list[dict[str, JsonValue]])


@dataclass(frozen=True, slots=True)
class KnowledgeSelection:
    """记录知识库使用方式和选材范围，区分用户指定的来源与服务端限定的可选范围。"""

    mode: MessageKnowledgeMode
    space_ref: str | None
    explicit: bool
    upload: bool
    scope_document: dict[str, JsonValue] | None

    @classmethod
    def read(cls, metadata: Mapping[str, JsonValue]) -> Self:
        """从任务记录还原使用方式、空间和选材依据。未指定模式时按自动模式处理。"""
        space = metadata.get("space_ref")
        scope = metadata.get("knowledge_scope")
        mode = metadata.get("knowledge_mode", "auto")
        if not isinstance(mode, str):
            raise ValueError("knowledge_mode_invalid")
        return cls(MessageKnowledgeMode(mode),
                   space if isinstance(space, str) else None, metadata.get("explicit_source_selection") is True,
                   "upload_question" in metadata, scope if isinstance(scope, dict) else None)

    @property
    def scope(self) -> KnowledgeScopeV1 | None:
        """按知识库合同解析已保存的范围，任务未记录范围时返回 None。"""
        if self.scope_document is None:
            return None
        return KnowledgeScopeV1.from_canonical_bytes(canonical_json_bytes_v1(self.scope_document))

    @property
    def enabled(self) -> bool:
        """模式允许使用知识库且已记录范围时返回 True。工具是否可用还取决于空间和权限。"""
        return self.mode != MessageKnowledgeMode.DISABLED and self.scope_document is not None

    @property
    def requires_tools(self) -> bool:
        """要求使用知识库、指定来源或针对上传资料提问时，模型必须支持工具调用。"""
        return self.mode == MessageKnowledgeMode.REQUIRED or self.explicit or self.upload

    @staticmethod
    def requested(mode: MessageKnowledgeMode, scope: KnowledgeScopeV1 | None, space: str | None,
                  *, selected: tuple[str, ...], requested: tuple[str, ...]) -> dict[str, JsonValue]:
        """保存受理时的模式、范围和空间，供任务后续读取。

        将用户请求的来源 requested 排序后，与实际选中的来源 selected 比较。
        只有两者完全相同且非空，才记为用户明确指定的来源。
        """
        values: dict[str, JsonValue] = {"knowledge_mode": mode.value}
        if scope is not None:
            values["knowledge_scope"] = json.loads(scope.canonical_bytes())
        if space is not None:
            values["space_ref"] = space
        if selected and tuple(sorted(requested)) == selected:
            values["explicit_source_selection"] = True
        return values


@dataclass(frozen=True, slots=True)
class AttachmentSelection:
    """保留附件顺序，区分本次随附、近期可选和本轮已获准读取的附件。"""

    approved: tuple[str, ...] = ()
    offered: tuple[str, ...] = ()
    recent: tuple[str, ...] = ()
    catalog: tuple[dict[str, JsonValue], ...] = ()
    versions: tuple[tuple[str, str], ...] = ()
    reset_round: int = 1

    @classmethod
    def read(cls, metadata: Mapping[str, JsonValue]) -> Self:
        """还原附件目录、文件摘要和许可状态。重置轮次必须是正整数，未记录时从第 1 轮算起。"""
        earliest = metadata.get("attachment_reset_round", 1)
        if type(earliest) is not int or earliest < 1:
            raise ValueError("attachment_reset_round_invalid")
        return cls(tuple(_REFS.validate_python(metadata.get("attachment_refs", []), strict=True)),
                   tuple(_REFS.validate_python(metadata.get("offered_attachment_refs", []), strict=True)),
                   tuple(_REFS.validate_python(metadata.get("recent_attachment_refs", []), strict=True)),
                   tuple(_CATALOG.validate_python(metadata.get("attachment_catalog", []), strict=True)),
                   tuple(_VERSIONS.validate_python(metadata.get("attachment_digests", {}), strict=True).items()),
                   earliest)

    @property
    def candidates(self) -> tuple[str, ...]:
        """优先选取本次随附的文件，否则选取近期附件。按原顺序去重后供用户确认。"""
        return tuple(dict.fromkeys(self.offered or self.recent))

    @property
    def selected(self) -> tuple[str, ...]:
        """优先返回已确认的附件，否则返回本次随附的附件。后者仍需用户确认。"""
        return self.approved or self.offered

    @property
    def directory(self) -> tuple[str, ...]:
        """返回供模型查看的目录。本次未选择附件时才列出近期附件。"""
        return self.selected or self.recent

    def confirmed(self, permitted: tuple[str, ...]) -> Self:
        """仅保留用户同意读取的文件及其版本。传入空元组时清空目录和版本信息。"""
        return replace(self, approved=permitted, offered=(), recent=(),
                       catalog=tuple(item for item in self.catalog if item.get("attachment_ref") in permitted),
                       versions=tuple(pair for pair in self.versions if pair[0] in permitted))

    def reset(self, number: int) -> Self:
        """将已获准读取的附件移回待确认列表，记下新轮次 number。没有已获准的附件时保持原状。"""
        if not self.approved:
            return self
        return replace(self, offered=self.approved, approved=(), reset_round=number)

    def with_additions(
        self, messages: tuple[MessageAttachment, ...], versions: tuple[tuple[str, str], ...],
    ) -> Self:
        """补答只扩展本次候选目录。原有编号和类型保留，新增文件仍须单独确认。"""
        entries = {ref: item for item in self.catalog if isinstance(ref := item.get("attachment_ref"), str)}
        for item in messages:
            ref = item.attachment_ref
            entries[ref] = {**entries.get(ref, {}), "attachment_ref": ref,
                            "filename": item.filename, "available": True}
        return replace(self, catalog=tuple(entries.values()),
                       versions=tuple((dict(self.versions) | dict(versions)).items()))

    def store(self, original: Mapping[str, JsonValue]) -> dict[str, JsonValue]:
        """将附件状态写入原元数据的副本，移除已清空的附件列表，保留其他业务字段。"""
        updated = dict(original)
        for key, refs in (("attachment_refs", self.approved), ("offered_attachment_refs", self.offered),
                          ("recent_attachment_refs", self.recent)):
            if refs:
                updated[key] = list(refs)
            else:
                updated.pop(key, None)
        updated["attachment_catalog"] = list(self.catalog)
        updated["attachment_digests"] = dict(self.versions)
        if self.reset_round > 1:
            updated["attachment_reset_round"] = self.reset_round
        return updated
