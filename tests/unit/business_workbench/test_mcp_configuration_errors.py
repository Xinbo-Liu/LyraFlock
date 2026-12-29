"""真实策略解析的字段问题经公开错误合同投影，不回显认证值、未知字段或异常上下文。"""

import pytest
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError

from app.schemas.plugin_configuration import PluginConfigurationUpdate, PluginProbeRequest
from app.schemas.response import ErrorCode, ErrorObject
from business_workbench.plugins import mcp_request_error_details


@pytest.mark.parametrize(("configuration", "field", "message"), [
    ({"kind": "mcp", "enabled": True}, "connection", "完整连接和工具"),
    ({"kind": "mcp", "protocol": {"mode": "pinned"}}, "protocol", "一个版本"),
    ({"kind": "mcp", "protocol": {"mode": "legacy", "preferred_versions": ["2025-06-18"]}},
     "protocol", "字段值不符合要求"),
    ({"kind": "mcp", "result": {"allowed_content_types": []}}, "result", "字段值不符合要求"),
    ({"kind": "mcp", "private-password-do-not-echo": "sensitive-input"}, "configuration", "字段值不符合要求"),
])
def test_mcp_schema_failures_have_safe_navigable_fields(
    configuration: dict[str, object], field: str, message: str,
) -> None:
    """集合及模型级错误均可定位；未知输入名和值不会进入公开详情。"""
    with pytest.raises(ValidationError) as failure:
        PluginConfigurationUpdate.model_validate({"expected_revision": 1,
            "configuration": {"admission_profile_ref": "research", **configuration}})
    errors = [{**item, "loc": ("body", *item["loc"])} for item in failure.value.errors()]
    details = mcp_request_error_details(RequestValidationError(errors))
    assert details is not None and message in details[field]
    public = ErrorObject(code=ErrorCode.REQUEST_FIELD_INVALID, message="配置未通过校验", details=details)
    assert "sensitive-input" not in public.model_dump_json()
    assert "private-password" not in public.model_dump_json()


def test_other_request_errors_do_not_publish_raw_context() -> None:
    """非 MCP 请求沿用原脱敏边界，不能借相似字段名开放上下文。"""
    error = RequestValidationError([{"loc": ("body", "password"), "input": "private-value", "msg": "private-value"}])
    assert mcp_request_error_details(error) is None


def test_connection_probe_errors_retain_safe_field_locations() -> None:
    """独立探测请求无需 mcp 判别字段，仍能定位认证与协议错误。"""
    with pytest.raises(ValidationError) as failure:
        PluginProbeRequest.model_validate({"expected_revision": 1, "operation_id": "probe_invalid",
            "configuration": {"connection": {"endpoint": "https://example.com", "auth_profile": "reader",
                "headers": [{"name": "Authorization", "value_template": "private-value"}]},
                "protocol": {"mode": "pinned"}}})
    errors = [{**item, "loc": ("body", *item["loc"])} for item in failure.value.errors()]
    details = mcp_request_error_details(RequestValidationError(errors))
    assert details and "connection" in details and "protocol" in details
    assert "private-value" not in str(details)
