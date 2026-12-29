"""检索工具模型可见的来源格式与实际执行边界保持一致。"""

import pytest
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from knowledge_base.application.agent_tools.tools import CatalogArguments, ReadArguments, SearchArguments


@pytest.mark.parametrize("model", [SearchArguments, CatalogArguments, ReadArguments])
def test_source_references_require_observed_canonical_ids(
    model: type[SearchArguments | CatalogArguments | ReadArguments],
) -> None:
    """来源可省略，伪造文件名、普通字符串和其他 UUID 版本均不能通过协议或运行时校验。"""
    validator = Draft202012Validator(model.model_json_schema())
    body = {"query": "设备编号"} if model is SearchArguments else {}
    assert validator.is_valid(body)
    assert model.model_validate(body).source_refs == []
    for ref in ("manual_001", "manuals/ZX-17", "0193d344-9a10-4000-8000-000000000001"):
        value = {**body, "source_refs": [ref]}
        assert not validator.is_valid(value)
        with pytest.raises(ValidationError):
            model.model_validate(value)
    verified = {**body, "source_refs": ["0193d344-9a10-7000-8000-000000000001"]}
    assert validator.is_valid(verified)
    model.model_validate(verified)


@pytest.mark.parametrize("value", [None, 1, 20, 0, 21, True, False])
def test_search_source_limit_matches_declared_schema(value: int | None) -> None:
    """每个来源的预览数只接受声明范围的整数或空值。"""
    args = {"query": "设备编号", "per_source_limit": value}
    if Draft202012Validator(SearchArguments.model_json_schema()).is_valid(args):
        assert SearchArguments.model_validate(args).per_source_limit == value
    else:
        with pytest.raises(ValidationError):
            SearchArguments.model_validate(args)


def test_read_position_is_unambiguous_before_dispatch() -> None:
    """引用可以收窄来源，但不能同时按文件名或游标定位。"""
    validator = Draft202012Validator(ReadArguments.model_json_schema())
    reference = {"citation_id": "observed:2", "source_refs": ["0193d344-9a10-7000-8000-000000000001"]}
    for other in ({"names": ["记录"]}, {"reading_ref": "first"}, {"unit_index": 3}, {"character_offset": 2}):
        assert validator.is_valid(other)
        ReadArguments.model_validate(other)
        assert not validator.is_valid({**reference, **other})
        with pytest.raises(ValidationError, match="document_citation_cursor_conflict"):
            ReadArguments.model_validate({**reference, **other})
    assert validator.is_valid(ReadArguments.model_validate(reference).model_dump())
