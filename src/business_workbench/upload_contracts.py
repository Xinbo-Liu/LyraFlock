"""上传事实及公共权利声明映射到共享导入清单；私有资料初始限归属人及所辖管理员读取。"""

from __future__ import annotations

import hashlib
import unicodedata
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import PurePath
from typing import Any, Literal

from pydantic import AwareDatetime, Field, model_validator

from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.knowledge.context import KnowledgeAudienceKind
from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    new_uuidv7_v1,
    require_uuidv7_v1,
)
from agent_contracts.knowledge.purpose import GENERAL_KNOWLEDGE_POLICY_V1
from app.schemas.common import StrictSchema
from business_workbench.http_types import Revision, Uuid7
from business_workbench.management_contracts import OperationRequest
from business_workbench.storage_time import microseconds_timestamp
from knowledge_base.domain.import_processing.imports import (
    IMPORT_MEDIA_BY_SUFFIX,
    MAX_IMPORT_FILE_BYTES,
    ImmutableImportPackageV1,
    ImportMediaTypeV1,
    require_original_filename_v1,
)

MAX_UPLOAD_BYTES = MAX_IMPORT_FILE_BYTES


def upload_source_identity(object_refs: Mapping[str, object]) -> tuple[str, str]:
    """上传始终保留原来源和版本，正文清退后仍据此匹配治理范围。"""
    return (require_uuidv7_v1(object_refs.get("source_ref"), field_name="source_ref"),
            require_uuidv7_v1(object_refs.get("source_version_ref"), field_name="source_version_ref"))


def upload_rule_receipt(
    state: str, object_refs: Mapping[str, object], *, request: UploadRequest, audience_kind: KnowledgeAudienceKind,
) -> Literal["pending", "settled"] | None:
    """已受理的私有初始资料可单独保留规则收件，结算后由到期维护回收。"""
    if state != "accepted" or not request.supports_rule_receipt(audience_kind):
        return None
    if "pending_rule_ref" in object_refs:
        return "pending"
    if "offered_rule_ref" in object_refs:
        return "settled"
    return None


def new_reference() -> str:
    """为暂存及导入对象生成随机 UUIDv7；引用在受理后保持不变。"""
    return new_uuidv7_v1()


def utc_text(value: datetime) -> str:
    """清单中的时间统一写成微秒精度 UTC。"""
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


class PublicUploadRights(StrictSchema):
    """公共资料的明确公开依据；不携带来源身份或客户端 ACL。"""

    basis_kind: Literal["license", "contract", "owner_permission", "publication_terms"]
    evidence_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    evidence_location: str = Field(min_length=1, max_length=512)
    provider_ref: str = Field(min_length=1, max_length=512)
    content_owner_ref: str = Field(min_length=1, max_length=256)
    rights_valid_from: AwareDatetime
    rights_valid_until: AwareDatetime | None
    rights_expires_at: AwareDatetime
    platform_sharing_confirmed: Literal[True]

    @model_validator(mode="after")
    def valid_rights(self) -> PublicUploadRights:
        """明确公开分享意图及有效期，不能以上传动作推定版权许可。"""
        if self.rights_expires_at <= self.rights_valid_from:
            raise ValueError("rights_window_invalid")
        if self.rights_valid_until is not None and self.rights_expires_at > self.rights_valid_until:
            raise ValueError("rights_window_invalid")
        return self


class UploadRequest(OperationRequest):
    """普通上传只提供文件和可选更新对象；公共资料另外提交明确公开依据。"""

    filename: str = Field(min_length=1, max_length=255)
    batch_ref: Uuid7 | None = Field(default=None, exclude_if=lambda value: value is None)
    batch_position: int | None = Field(default=None, ge=0, le=999, exclude_if=lambda value: value is None)
    batch_size: int | None = Field(default=None, ge=1, le=1000, exclude_if=lambda value: value is None)
    size_bytes: int = Field(ge=1, le=MAX_UPLOAD_BYTES)
    public_rights: PublicUploadRights | None = None
    source_ref: Uuid7 | None = None
    previous_source_version_ref: Uuid7 | None = None
    relation_kind: Literal["initial", "replaces", "corrects", "supplements"] = "initial"
    source_label: str | None = Field(default=None, min_length=1, max_length=80)
    source_classification: Literal["public", "internal", "internal_confidential"] | None = None

    @model_validator(mode="after")
    def supported_file(self) -> UploadRequest:
        """用户文件名只用于显示，实际路径由服务端固定生成。"""
        require_original_filename_v1(self.filename)
        if (self.batch_position is not None or self.batch_size is not None) and (
            self.batch_ref is None or self.batch_position is None or self.batch_size is None
            or self.batch_position >= self.batch_size
        ):
            raise ValueError("upload_batch_position_invalid")
        if PurePath(self.filename).suffix.casefold() not in IMPORT_MEDIA_BY_SUFFIX:
            raise ValueError("upload_format_unsupported")
        if self.relation_kind == "initial":
            if (self.source_ref is not None or self.previous_source_version_ref is not None
                or self.source_label is not None or self.source_classification is not None):
                raise ValueError("initial_source_must_be_new")
        elif (self.source_ref is None or self.previous_source_version_ref is None
              or self.source_label is None or self.source_classification is None):
            raise ValueError("source_update_requires_previous_version")
        return self

    @property
    def media_type(self) -> ImportMediaTypeV1:
        """清单与接收校验都采用原登记文件名对应的媒体类型。"""
        return IMPORT_MEDIA_BY_SUFFIX[PurePath(self.filename).suffix.casefold()]

    def supports_rule_receipt(self, audience_kind: KnowledgeAudienceKind) -> bool:
        """规则收件仅适用于私有初始资料。"""
        return audience_kind is KnowledgeAudienceKind.ORGANIZATION_PRIVATE and self.relation_kind == "initial"


class UploadView(StrictSchema):
    """只报告上传交接状态；知识处理状态通过 operation_ref 查询。"""

    upload_ref: str
    space_ref: str
    operation_ref: str
    filename: str
    size_bytes: int
    state: Literal["awaiting_content", "receiving", "ready_to_accept", "queued", "accepted"]
    content_digest: str | None
    created_at: str | None = None
    expires_at: str
    revision: int
    expected_access_revision: str
    failure_code: str | None


class UploadDetails(UploadView):
    """向上传所属账户返回原资料信息，供断线后核对和继续交接。"""

    request: UploadRequest


class UploadReconfirmation(StrictSchema):
    """显式确认刷新后的访问修订，不修改资料的原权利声明和清单。"""

    expected_upload_revision: int = Field(ge=1)
    expected_access_revision: Revision


def parse_upload_manifest(raw: bytes, *, upload_ref: str) -> ImmutableImportPackageV1:
    """读取原登记上传的单文件清单；其他上传或多文件导入包不能代替该记录。"""
    package = ImmutableImportPackageV1.from_canonical_bytes(raw)
    if package.package_ref != upload_ref or len(package.objects) != 1:
        raise ValueError("upload_manifest_binding_invalid")
    return package


class UploadRegistrationError(ValueError):
    """持久请求的规范字节、操作引用或文件大小与登记不符。"""


def read_registered_upload_request(row: Mapping[str, object]) -> UploadRequest:
    """从持久原件读取请求，核对规范编码和登记时固定的操作与大小。"""
    raw = row["request_bytes"]
    if not isinstance(raw, bytes):
        raise UploadRegistrationError("upload_request_bytes_invalid")
    request = UploadRequest.model_validate(loads_strict_json(raw.decode("utf-8")))
    if canonical_json_bytes_v1(request.model_dump(mode="json")) != raw:
        raise UploadRegistrationError("upload_request_bytes_not_canonical")
    if row["operation_ref"] != request.operation_ref:
        raise UploadRegistrationError("upload_request_operation_mismatch")
    if type(row["size_bytes"]) is not int:
        raise UploadRegistrationError("workbench_required_integer_invalid")
    if row["size_bytes"] != request.size_bytes:
        raise UploadRegistrationError("upload_size_mismatch")
    return request


def read_upload_import(row: Mapping[str, Any]) -> tuple[UploadRequest, ImmutableImportPackageV1]:
    """依据同一份登记请求重建导入包，逐字节核对持久清单。"""
    try:
        request = read_registered_upload_request(row)
        refs = loads_strict_json(row["object_refs"])
        if not isinstance(refs, dict):
            raise ValueError("upload_manifest_binding_invalid")
        package = create_import_manifest(
            request,
            space_ref=row["space_ref"], audience_kind=KnowledgeAudienceKind(row["audience_kind"]),
            producer_ref=row["account_ref"], package_ref=row["upload_ref"],
            object_refs=refs, content_digest=row["content_digest"],
            produced_at=datetime.fromtimestamp(microseconds_timestamp(row["created_at"]), UTC),
        )
        raw = row["manifest_bytes"]
    except (KeyError, TypeError, ValueError, OverflowError) as error:
        raise ValueError("upload_manifest_binding_invalid") from error
    if package.manifest_canonical_bytes != raw:
        raise ValueError("upload_manifest_binding_invalid")
    return request, package


def read_upload_manifest(row: Mapping[str, Any]) -> ImmutableImportPackageV1:
    """返回已与上传登记核对的不可变清单。"""
    return read_upload_import(row)[1]


def create_import_manifest(
    request: UploadRequest,
    *,
    space_ref: str,
    audience_kind: KnowledgeAudienceKind,
    producer_ref: str,
    package_ref: str,
    object_refs: dict[str, str],
    content_digest: str,
    produced_at: datetime,
) -> ImmutableImportPackageV1:
    """从服务端空间、生产者和文件摘要构造清单；初始私有 ACL 只允许生产者。"""
    if not isinstance(audience_kind, KnowledgeAudienceKind):
        raise ValueError("upload_audience_invalid")
    rights = request.public_rights
    if (audience_kind is KnowledgeAudienceKind.PLATFORM_PUBLIC) != (rights is not None):
        raise KnowledgeContractError("upload_public_rights_scope_invalid")
    refs = object_refs
    source_ref, version_ref = upload_source_identity(refs)
    if request.source_ref is not None and request.source_ref != source_ref:
        raise KnowledgeContractError("upload_source_identity_invalid")
    effective_at = utc_text(rights.rights_valid_from if rights is not None else produced_at)
    expires_at = utc_text(rights.rights_expires_at) if rights is not None else None
    empty_selector: dict[str, object] = {"department_refs": [], "position_refs": [], "user_account_refs": []}
    policy = {
        "acl_policy_ref": refs["acl_policy_ref"],
        "policy_version": 1,
        "space_ref": space_ref,
        "policy_kind": (
            "space_authenticated" if audience_kind is KnowledgeAudienceKind.PLATFORM_PUBLIC else "restricted"
        ),
        "allow": (empty_selector if audience_kind is KnowledgeAudienceKind.PLATFORM_PUBLIC else
                  {**empty_selector, "user_account_refs": [
                      {"identity_source": "workbench", "ref": producer_ref},
                  ]}),
        "deny": empty_selector,
        "required_scope_refs": [],
        "effective_at": utc_text(produced_at),
        "expires_at": None,
    }
    policy["canonical_digest"] = "sha256:" + hashlib.sha256(canonical_json_bytes_v1(policy)).hexdigest()
    suffix = PurePath(request.filename).suffix.casefold()
    manifest: dict[str, object] = {
        "schema_version": 1,
        "package_ref": package_ref,
        "space_ref": space_ref,
        "producer_ref": producer_ref,
        "producer_identity_source": "workbench",
        "produced_at": utc_text(produced_at),
        "acl_policies": [policy],
        "rights_bases": [] if rights is None else [
            {
                "schema_version": "kb.source-rights-basis/1",
                "basis_ref": refs["basis_ref"],
                "basis_kind": rights.basis_kind,
                "evidence_digest": rights.evidence_digest,
                "evidence_location": rights.evidence_location,
                "provider_ref": rights.provider_ref,
                "permitted_use": [GENERAL_KNOWLEDGE_POLICY_V1.default_use_context],
                "redistribution_mode": "authenticated_platform_sharing_and_demonstration",
                "valid_from": effective_at,
                "valid_until": None if rights.rights_valid_until is None else utc_text(rights.rights_valid_until),
            }
        ],
        "rights_declarations": [] if rights is None else [
            {
                "schema_version": "kb.source-rights-declaration/1",
                "declaration_ref": refs["declaration_ref"],
                "space_ref": space_ref,
                "source_ref": source_ref,
                "source_version_ref": version_ref,
                "basis_ref": refs["basis_ref"],
                "content_owner_ref": rights.content_owner_ref,
                "permitted_use": GENERAL_KNOWLEDGE_POLICY_V1.default_use_context,
                "rights_expires_at": expires_at,
            }
        ],
        "lineage_declarations": [
            {
                "schema_version": "kb.source-lineage/1",
                "space_ref": space_ref,
                "source_lineage_ref": refs["source_lineage_ref"],
                "source_version_ref": version_ref,
                "previous_source_version_ref": request.previous_source_version_ref,
                "relation_kind": request.relation_kind,
                "effective_at": utc_text(produced_at),
            }
        ],
        "objects": [
            {
                "relative_path": "document" + suffix,
                "original_filename": request.filename,
                "media_type": request.media_type.value,
                "source_object_ref": refs["source_object_ref"],
                "source_ref": source_ref,
                "source_version_ref": version_ref,
                "sha256": content_digest,
                "size_bytes": request.size_bytes,
                "rights_basis_ref": refs["basis_ref"] if rights is not None else None,
                "source_lineage_ref": refs["source_lineage_ref"],
                "classification_ref": ("public" if audience_kind is KnowledgeAudienceKind.PLATFORM_PUBLIC
                                       else request.source_classification or "internal"),
                "acl_policy_ref": refs["acl_policy_ref"],
                "acl_policy_version": 1,
                "acl_policy_digest": policy["canonical_digest"],
                "citation_source_label": (request.source_label or unicodedata.normalize("NFC", request.filename)[:80]),
                "citation_version_label": version_ref,
                "citation_as_of_visibility": "hidden",
                "business_effective_at": None,
                "business_timezone": "UTC",
            }
        ],
    }
    manifest["manifest_digest"] = "sha256:" + hashlib.sha256(canonical_json_bytes_v1(manifest)).hexdigest()
    return ImmutableImportPackageV1.from_canonical_bytes(canonical_json_bytes_v1(manifest))
