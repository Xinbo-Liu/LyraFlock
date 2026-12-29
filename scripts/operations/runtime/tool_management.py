"""在当前软件执行环境中只读编译工具目录或核验实际实例样本；不启动业务资源。"""

import argparse
import os
from pathlib import Path
from typing import Literal

from jsonschema.exceptions import SchemaError

from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.release_identity import APPLICATION_RELEASE_IDENTITY_DIGEST
from agent_contracts.runtime.tool_catalog import ToolCatalogError
from agent_runtime import tool_catalog as runtime_catalog
from app.application.tools.management_models import ToolStatusDocument, ToolValidationDocument, ToolValidationIssue
from app.composition.tool_catalog import supported_tool_catalog
from app.infrastructure.tools.instance_snapshot import read_tool_status


def query_tools(operation: str, runtime_root: Path | None = None) -> dict[str, object]:
    """软件定义与实例装配分别复用生产编译和绑定检查，实例工具集合由已核验快照声明。"""
    if operation not in {"validate", "status"}:
        raise ValueError("tool_management_operation_invalid")
    if operation == "status" and runtime_root is None:
        raise ValueError("tool_management_instance_required")
    scope: Literal["software", "instance"] = "instance" if runtime_root is not None else "software"
    try:
        catalog = supported_tool_catalog()
        digest = catalog.definition_hash
    except (ValueError, SchemaError) as exc:
        if operation == "status":
            return ToolStatusDocument(status="unverifiable", reason="definition_invalid", exit_code=1).document()
        return ToolValidationDocument(
            valid=False,
            definition_hash=None,
            tool_count=0,
            operation_count=0,
            authorization_ref_count=0,
            binding_scope=scope,
            exit_code=1,
            issues=(ToolValidationIssue(
                reference=exc.reference if isinstance(exc, ToolCatalogError) else "catalog",
                code=exc.code if isinstance(exc, ToolCatalogError) else "definition_invalid",
            ),),
        ).document()
    issues = []
    if runtime_root is not None:
        status = read_tool_status(
            runtime_root,
            software_definition_hash=digest,
            software_identity=APPLICATION_RELEASE_IDENTITY_DIGEST
            + ":"
            + os.environ.get("LYRAFLOCK_AI_BUILD_COMMIT", "local"),
        )
        if operation == "status":
            return status.document()
        if status.status != "verified" or status.snapshot is None:
            issues.append(ToolValidationIssue(reference="instance", code=status.reason or "snapshot_unverifiable"))
        else:
            enabled = {entry.tool_ref for entry in status.snapshot.tools if entry.enabled}
            supported = {entry.tool_ref for entry in status.snapshot.tools if entry.supported}
            try:
                if unknown := enabled - supported:
                    raise ToolCatalogError(min(unknown), "unknown_configuration_reference", "未知启用工具")
                runtime_catalog.validate_tool_bindings(
                    enabled,
                    (entry.tool_ref for entry in status.snapshot.tools if entry.bound),
                )
            except (ToolCatalogError, runtime_catalog.ToolCatalogError) as exc:
                issues.append(ToolValidationIssue(reference=exc.reference, code=exc.code))
    return ToolValidationDocument(
        valid=not issues,
        definition_hash=digest,
        tool_count=len(catalog.specs),
        operation_count=sum(len(spec.operations) for spec in catalog.specs),
        authorization_ref_count=sum(
            op.authorization_ref is not None for spec in catalog.specs for op in spec.operations
        ),
        binding_scope=scope,
        issues=tuple(issues),
        exit_code=1 if issues else 0,
    ).document()


def main() -> int:
    """供已登记宿主入口调用；公开 CLI 参数与帮助仍由 COMMAND_SPECS 持有。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("validate", "status"))
    parser.add_argument("--runtime-root", type=Path)
    args = parser.parse_args()
    result = query_tools(args.operation, args.runtime_root)
    print(dumps_canonical_json(result))
    code = result.get("exit_code", 0)
    return code if type(code) is int else 2


if __name__ == "__main__":
    raise SystemExit(main())
