"""PostgreSQL 管理状态；不保存数据文件名、连接凭据或业务记录。"""

from __future__ import annotations

import hashlib
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from agent_contracts.deployment.storage.generation import (
    SHA256_DIGEST_PATTERN,
    SHA256_HEX_PATTERN,
    STORAGE_GENERATION_STATE_FORMAT_VERSION,
    StorageGenerationStateFormatVersion,
    canonical_storage_generation_json_bytes,
    canonical_storage_generation_state_payload,
)
from agent_contracts.deployment.storage.generation import StoragePhase as StoragePhase
from agent_contracts.foundation.references import MANAGED_STORAGE_REFERENCE_PATTERN_TEXT

SafeReference = Annotated[str, StringConstraints(pattern=MANAGED_STORAGE_REFERENCE_PATTERN_TEXT)]
Sha256Hex = Annotated[str, StringConstraints(pattern=SHA256_HEX_PATTERN)]
Sha256Digest = Annotated[str, StringConstraints(pattern=SHA256_DIGEST_PATTERN)]


class StrictFrozenModel(BaseModel):
    """拒绝未知字段和类型转换的不可变状态模型基类。"""
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class SchemaEvidence(StrictFrozenModel):
    """独立登记持久格式版本、原文 DDL 制品摘要和现场目录摘要；摘要为 64 位小写十六进制。"""
    schema_version: int = Field(ge=1)
    schema_fingerprint: Sha256Hex
    catalog_fingerprint: Sha256Hex


class GenerationBinding(StrictFrozenModel):
    """记录候选或活动 PostgreSQL 实例的谱系及已验证 schema 证据。"""
    generation_ref: SafeReference
    instance_ref: SafeReference
    database_id: SafeReference
    deployment_kind: Literal["production", "workbench"]
    source: Literal["empty", "restored"]
    source_digest: Sha256Digest | None
    schemas: dict[str, SchemaEvidence]


class PreparationIntent(StrictFrozenModel):
    """在数据库安装前冻结操作身份与输入，数据库事务回执绑定其完整摘要。"""

    preparation_ref: Sha256Hex
    generation_ref: SafeReference
    instance_ref: SafeReference
    database_id: SafeReference
    deployment_kind: Literal["production", "workbench"]
    inputs_digest: Sha256Digest
    created_at_us: int = Field(ge=1)

    @property
    def digest(self) -> str:
        """返回准备意图的稳定身份，不输出连接凭据或初始化内容。"""
        payload = canonical_storage_generation_json_bytes(self.model_dump(mode="json"))
        return "sha256:" + hashlib.sha256(payload).hexdigest()


class StorageGenerationState(StrictFrozenModel):
    """以单调修订保存空、准备中、已准备、发布和活动阶段的实例绑定。"""
    format_version: StorageGenerationStateFormatVersion = STORAGE_GENERATION_STATE_FORMAT_VERSION
    revision: int = Field(ge=0)
    phase: StoragePhase
    preparation: PreparationIntent | None = None
    prepared: GenerationBinding | None = None
    active: GenerationBinding | None = None

    @classmethod
    def initial(cls) -> StorageGenerationState:
        """创建无候选、无活动实例的零修订初始状态。"""
        return cls(revision=0, phase=StoragePhase.EMPTY)

    @model_validator(mode="after")
    def validate_phase_invariants(self) -> StorageGenerationState:
        """核验阶段与候选、活动绑定的组合关系，拒绝矛盾状态。"""
        canonical_storage_generation_state_payload(self.model_dump(mode="json"))
        return self
