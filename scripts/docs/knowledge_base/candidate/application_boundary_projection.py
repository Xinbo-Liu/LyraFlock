"""核对正式说明引用实际 native runtime 与知识端口，不用关键词判定回答语义。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from scripts.docs.knowledge_base.documents.markdown_syntax import markdown_code_references
from scripts.docs.knowledge_base.schema.primitives import (
    KnowledgeContractError,
    require_mapping,
    require_nonempty_string,
)

_RUNTIME_PATH = "specifications/query_and_answers.md"


def validate_application_query_boundary_projection(root: Mapping[str, Any], owner_sources: Mapping[str, str]) -> None:
    """只检查当前入口与所有者有正式说明，职责值由应用边界校验器维护。"""
    source = owner_sources.get(_RUNTIME_PATH)
    if source is None:
        raise KnowledgeContractError(f"{_RUNTIME_PATH} 未纳入应用查询边界一致性检查")
    fixed = require_mapping(root.get("fixed_policies"), label="fixed_policies")
    boundary = require_mapping(fixed.get("application_query_boundary"), label="application_query_boundary")
    required: set[str] = set()
    sections = {
        "knowledge_route": ("port_code", "method_code", "request_code", "result_code", "envelope_code", "basis_code",
                            "content_binding_code", "disambiguation_binding_code", "reader_port_code"),
        "execution_owner": ("conversation_flow_code", "service_code", "runner_code", "model_port_code",
                            "model_method_code", "model_request_code", "model_turn_code", "native_gateway_code",
                            "runtime_engine_code", "tool_factory_code"),
        "result_ownership": ("store_code", "answer_code", "public_use_cases_code", "public_result_code",
                             "message_finalizer_code", "message_commit_method_code"),
        "reauthorization_contract": ("authorizer_code", "method_code", "query_binding_code", "document_binding_code"),
    }
    method_owners = {
        "knowledge_route": ("port_code", "method_code"),
        "execution_owner": ("model_port_code", "model_method_code"),
        "result_ownership": ("message_finalizer_code", "message_commit_method_code"),
        "reauthorization_contract": ("authorizer_code", "method_code"),
    }
    references = set(markdown_code_references(source))
    for section, fields in sections.items():
        values = require_mapping(boundary.get(section), label=section)
        codes = {field: require_nonempty_string(values.get(field), label=f"{section}/{field}") for field in fields}
        required.update(codes.values())
        owner_field, method_field = method_owners[section]
        owner, method = codes[owner_field], codes[method_field]
        # 准确的所有者限定名与分别说明类型、方法等价；其他类型的同名方法不能代替当前引用。
        if f"{owner}.{method}" in references:
            references.update((owner, method))
    missing = required.difference(references)
    if missing:
        raise KnowledgeContractError(f"运行时应用边界缺少当前定义的引用: {sorted(missing)}")
