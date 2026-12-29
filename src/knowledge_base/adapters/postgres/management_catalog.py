"""按领域目录类型严格解码 PostgreSQL 投影，缺项和类型错误属于完整性失败。"""

from __future__ import annotations

import math
import re
import types
from collections.abc import Mapping
from dataclasses import fields, is_dataclass
from datetime import datetime, timedelta
from enum import Enum
from functools import cache
from typing import (
    Annotated,
    Any,
    Literal,
    TypeAliasType,
    TypeGuard,
    TypeVar,
    Union,
    get_args,
    get_origin,
    get_type_hints,
)
from uuid import UUID

from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    require_scalar_unicode_v1,
    require_uuidv7_v1,
)
from knowledge_base.domain.governance.control import OperationProgressV1
from knowledge_base.domain.governance.management import ManagementQueryV1, ManagementViewV1
from knowledge_base.domain.governance.management_catalog import (
    BuildPreparationCatalogRowV1,
    CatalogJsonV1,
    EvaluationDatasetCatalogRowV1,
    ManagementCatalogV1,
    ManagementCatalogWithSourcesV1,
    ManagementPageV1,
    SourceCatalogRowV1,
    SourceVersionCatalogRowV1,
    SpaceCatalogRowV1,
)
from knowledge_base.domain.governance.outbox import require_sha256_text_v1
from knowledge_base.domain.governance.processing import ProcessingPageV1, ProcessingStagesV1
from knowledge_base.domain.governance.rights import SourceUseTermsV1


def decode_publication_record_v1[T](kind: type[T], value: object) -> T:
    """发布 DTO 复用目录闭集解码；数据库缺字段、额外字段及类型漂移均失败关闭。"""
    result = _decode(kind, value, "publication")
    if not isinstance(result, kind):
        raise _invalid("publication")
    return result


def decode_processing_page_v1(value: object) -> ProcessingPageV1:
    """处理摘要复用目录的严格字段和标量解码，不补造缺失业务状态。"""
    result = _decode(ProcessingPageV1, value, "processing_page")
    if not isinstance(result, ProcessingPageV1):
        raise _invalid("processing_page")
    return result


def decode_processing_stages_v1(value: object) -> ProcessingStagesV1:
    """解码持久阶段页，未知状态或额外字段都属于合同不一致。"""
    result = _decode(ProcessingStagesV1, value, "processing_stages")
    if not isinstance(result, ProcessingStagesV1):
        raise _invalid("processing_stages")
    return result


def _invalid(field: str) -> KnowledgeContractError:
    return KnowledgeContractError("management_catalog_invalid:" + field)


@cache
def _field_types(row: type[Any]) -> dict[str, Any]:
    """字段闭集与嵌套类型从唯一 dataclass 派生，不维护第二份字段清单。"""
    hints = get_type_hints(row, include_extras=True)
    return {item.name: hints[item.name] for item in fields(row)}


@cache
def _view_rows() -> dict[str, Any]:
    """view 与字段族的绑定直接消费同一 page union。"""
    return {get_args(get_args(page)[0])[0]: (
                get_args(page)[1].__bound__ if isinstance(get_args(page)[1], TypeVar) else get_args(page)[1])
            for page in get_args(ManagementCatalogWithSourcesV1.__value__)}


def _is_management_page(page: ManagementPageV1[str, object]) -> TypeGuard[ManagementCatalogV1]:
    """从同一目录 union 核对 view 与行类型的实际绑定关系。"""
    annotation = _view_rows().get(page.view)
    if annotation is None:
        return False
    row_types = get_args(annotation) if get_origin(annotation) in {Union, types.UnionType} else (annotation,)
    return all(isinstance(row, row_types) for row in page.items)


def _json(value: object, field: str) -> object:
    """结构统计可保留任意合法 JSON，有限 float 不属于规范请求的整数限制。"""
    if value is None or type(value) in {bool, int}:
        return value
    if type(value) is float and math.isfinite(value):
        return value
    if type(value) is str:
        require_scalar_unicode_v1(value, field_name=field)
        return value
    if isinstance(value, list):
        return [_json(item, field) for item in value]
    if isinstance(value, dict) and all(type(key) is str for key in value):
        return {_decode(str, key, field): _json(item, field) for key, item in value.items()}
    raise _invalid(field)


def _decode(annotation: Any, value: object, field: str) -> Any:
    """只支持目录实际声明的标准类型；不补默认值或做字符串/数字隐式转换。"""
    if annotation is CatalogJsonV1:
        return _json(value, field)
    if isinstance(annotation, TypeAliasType):
        return _decode(annotation.__value__, value, field)
    origin, arguments = get_origin(annotation), get_args(annotation)
    if origin is Annotated:
        decoded = _decode(arguments[0], value, field)
        for rule in arguments[1:]:
            if rule == "uuid7":
                require_uuidv7_v1(decoded, field_name=field)
            elif rule == "sha256":
                require_sha256_text_v1(decoded, field_name=field)
            elif rule == "revision":
                if (len(decoded) > 19 or re.fullmatch(r"0|[1-9][0-9]*", decoded) is None
                        or int(decoded) >= 2**63):
                    raise _invalid(field)
            elif rule == "nonnegative" and decoded < 0:
                raise _invalid(field)
            elif rule == "timestamp":
                try:
                    instant = datetime.fromisoformat(decoded)
                except ValueError as error:
                    raise _invalid(field) from error
                if instant.utcoffset() != timedelta(0):
                    raise _invalid(field)
        return decoded
    if origin in {Union, types.UnionType}:
        for choice in arguments:
            try:
                return _decode(choice, value, field)
            except KnowledgeContractError:
                continue
        raise _invalid(field)
    if origin is Literal:
        if any(type(value) is type(choice) and value == choice for choice in arguments):
            return value
        raise _invalid(field)
    if annotation is type(None):
        if value is None:
            return None
        raise _invalid(field)
    if annotation is str:
        if type(value) is not str:
            raise _invalid(field)
        require_scalar_unicode_v1(value, field_name=field)
        return value
    if annotation in {bool, int, float}:
        if type(value) is not annotation:
            raise _invalid(field)
        return value
    if origin is tuple:
        if not isinstance(value, list) or len(arguments) != 2 or arguments[1] is not Ellipsis:
            raise _invalid(field)
        return tuple(_decode(arguments[0], item, field) for item in value)
    if origin is dict:
        if not isinstance(value, dict):
            raise _invalid(field)
        return {_decode(arguments[0], key, field): _decode(arguments[1], item, field)
                for key, item in value.items()}
    if isinstance(annotation, type) and issubclass(annotation, Enum):
        if type(value) is not str:
            raise _invalid(field)
        try:
            return annotation(value)
        except ValueError as error:
            raise _invalid(field) from error
    if annotation is SourceUseTermsV1:
        return SourceUseTermsV1.from_object(value)
    if annotation is OperationProgressV1:
        if not isinstance(value, Mapping):
            raise _invalid(field)
        try:
            return OperationProgressV1.from_object(value)
        except (ValueError, TypeError) as error:
            raise _invalid(field) from error
    if isinstance(annotation, type) and is_dataclass(annotation):
        expected = _field_types(annotation)
        if not isinstance(value, dict) or set(value) != set(expected):
            raise _invalid(field)
        return annotation(**{name: _decode(kind, value[name], field + "." + name)
                             for name, kind in expected.items()})
    raise TypeError("unsupported catalog annotation: " + repr(annotation))


def decode_management_row_v1(view: ManagementViewV1, record_ref: object, record: object) -> Any:
    """目录 UUID 与载荷各自核验；JSON 不能覆盖外层排序身份。"""
    if not isinstance(record_ref, str | UUID):
        raise _invalid("ref")
    reference = _decode(_field_types(SpaceCatalogRowV1)["ref"], str(record_ref), "ref")
    if not isinstance(record, dict) or "ref" in record:
        raise _invalid("row")
    row = _decode(_view_rows()[view.value], {"ref": reference, **record}, view.value)
    identity = getattr(type(row), "IDENTITY_FIELD", None)
    if identity is not None and getattr(row, identity) != row.ref:
        raise _invalid("row_reference")
    if isinstance(row, SpaceCatalogRowV1) and (
        view is ManagementViewV1.SPACES and row.needs_refresh is not None
        or view is ManagementViewV1.SPACE and type(row.needs_refresh) is not bool
    ):
        raise _invalid("needs_refresh")
    if isinstance(row, SourceCatalogRowV1) and view is not ManagementViewV1.CONTENT_MATCH:
        recycle = (row.recycled_at, row.purge_after, row.recycle_operation_ref)
        if (view is ManagementViewV1.RECYCLE and any(item is None for item in recycle)
                or view is not ManagementViewV1.RECYCLE and any(item is not None for item in recycle)):
            raise _invalid("recycle")
    if isinstance(row, SourceVersionCatalogRowV1) and row.rights_confirmation is not None:
        confirmation = row.rights_confirmation
        if (confirmation.source_ref != row.source_ref or confirmation.source_version_ref != row.source_version_ref
                or (confirmation.rule_revision is None) != (confirmation.rule_operation_ref is None)):
            raise _invalid("rights_confirmation")
    if isinstance(row, EvaluationDatasetCatalogRowV1) and row.definition_digest is None and row.draft_digest is None:
        raise _invalid("evaluation_definition")
    if isinstance(row, BuildPreparationCatalogRowV1) and (
        (row.build_scope == "document") != (row.source_ref is not None)
        or len(row.source_governance_review) > 1000 or len(row.changes) > 50
    ):
        raise _invalid("build_preparation")
    return row


def decode_management_page_v1(query: ManagementQueryV1, rows: list[tuple[object, object]]) -> ManagementCatalogV1:
    """读取所有 limit+1 行也核验续页项；构建变更的内部游标与外层分别处理。"""
    if len(rows) > query.limit + 1:
        raise _invalid("page_unbounded")
    decoded = tuple(decode_management_row_v1(query.view, reference, record) for reference, record in rows)
    if query.view is ManagementViewV1.BUILD_PREPARATION:
        if len(decoded) > 1 or any(item.ref != query.space_ref for item in decoded):
            raise _invalid("build_preparation_page")
        cursor = None
    else:
        references = [item.ref for item in decoded]
        if references != sorted(set(references), reverse=True):
            raise _invalid("page_order")
        cursor = decoded[query.limit - 1].ref if len(decoded) > query.limit else None
    page = ManagementPageV1(query.view.value, decoded[:query.limit], cursor)
    if not _is_management_page(page):
        raise _invalid("page_view")
    return page
