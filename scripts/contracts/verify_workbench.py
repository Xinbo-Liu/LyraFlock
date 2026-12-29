"""核对工作台同源 API、权限映射和平台数据契约。"""

from __future__ import annotations

import json

from openapi_spec_validator import validate

from agent_contracts.workbench_operations import WORKBENCH_OPERATION_SCOPES
from business_workbench.transport import BUSINESS_WORKBENCH_TASKS_PATH
from scripts.common.generated_documents import BUSINESS_WORKBENCH_OPENAPI_PATH
from scripts.common.repository_layout import REPOSITORY_ROOT
from scripts.common.repository_outputs import read_repository_text_file
from scripts.contracts.export_contracts import build_contracts, check_contracts
from scripts.contracts.sync_business_workbench_openapi import create_schema_application
from scripts.governance.check_public_surface import actual_openapi_routes


def main() -> int:
    """在不连接数据库和模型的条件下检查正式应用登记及静态交付契约。"""
    failures = check_contracts(build_contracts())
    document = create_schema_application().openapi()
    frozen = read_repository_text_file(REPOSITORY_ROOT, BUSINESS_WORKBENCH_OPENAPI_PATH)
    if frozen != json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True) + "\n":
        failures.append("工作台 OpenAPI 已变化，请重新生成并审查前端契约")
    if document.get("servers") or document.get("webhooks"):
        failures.append("工作台仅允许同源路由")
    routes = actual_openapi_routes(document)
    ids: set[str] = set()
    for method, path in routes:
        operation = document["paths"][path][method.lower()]
        identifier = operation.get("operationId")
        if not isinstance(identifier, str) or not identifier or identifier in ids:
            failures.append(f"操作标识缺失或重复 {method} {path}")
        else:
            ids.add(identifier)
        if operation.get("servers") or operation.get("callbacks") or document["paths"][path].get("servers"):
            failures.append(f"工作台禁止额外的上游服务器与回调 {method} {path}")
    if not WORKBENCH_OPERATION_SCOPES.keys() <= ids:
        failures.append("权限目录引用了未注册的操作")
    if ("GET", BUSINESS_WORKBENCH_TASKS_PATH + "/{task_ref}/rounds/{round_number}/stream") not in routes:
        failures.append("工作台缺失按任务和轮次读取的回复流")
    if failures:
        raise SystemExit("\n".join(failures))
    validate(document)
    print(f"工作台已验证 {len(ids)} 项 API 和 {len(WORKBENCH_OPERATION_SCOPES)} 条会话权限映射")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
