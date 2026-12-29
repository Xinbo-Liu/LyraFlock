"""独立测试插件提供两项只读操作和一套有时间戳的报告目录，不进入部署登记。"""

import re
from pathlib import Path

from agent_contracts.runtime.tool_catalog import ToolOperation, ToolSpec, define_tool
from app.infrastructure.storage.managed_artifacts import ManagedTimestampedArtifactPurger
from app.schemas.context import TrustedContext
from tests.identity_access_test_support import build_test_trusted_context


def sample_tool_spec() -> ToolSpec:
    """两个独立权限用来验证目录、当前授权和历史结果复核。"""
    return define_tool(
        tool_ref="records.lookup", owner="records", category="business", description="按编号查看测试工单",
        parameters={"type": "object", "required": ["action"], "additionalProperties": False,
                    "properties": {"action": {"type": "string", "enum": ["read", "list"]}}},
        selector="action",
        operations=tuple(ToolOperation(action, authorization="scoped", authorization_ref="records." + action,
                                       required_scopes=("ai.conversations.write",)) for action in ("read", "list")),
    )


def records_context() -> TrustedContext:
    """为结果读取场景显式授权一项合成操作。"""
    return build_test_trusted_context(visible_tool_refs=("records.read",),
                                      scope_refs=("ai.conversations.write", "ai.conversations.read"))


def sample_report_purger(root: Path, *, retention_days: int) -> ManagedTimestampedArtifactPurger:
    """只治理系统写入的合成报告，验证通用清理器的期限和路径保护。"""
    return ManagedTimestampedArtifactPurger(
        (root / ".tool_artifacts" / "sample_validation" / "smoke_reports",),
        name_pattern=re.compile(r"(\d{8}T\d{6}Z)_[A-Za-z0-9][A-Za-z0-9_.-]{0,199}(?:_[0-9a-f]{16})?\.json\Z"),
        timestamp_format="%Y%m%dT%H%M%SZ", retention_days=retention_days,
    )
